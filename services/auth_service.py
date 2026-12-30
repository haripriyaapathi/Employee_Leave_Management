"""
Role-Based Authentication Service for the College Employee ERP MVP.
Uses Django-compatible PBKDF2-SHA256 password hashing (stdlib hashlib + secrets)
so user accounts can be migrated directly into Django's auth system in Phase 2.
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import secrets
from datetime import datetime
from typing import Any, Optional

from sqlalchemy import func, or_, select
from sqlalchemy.orm import Session

from models import Employee, UserAccount, UserRole

PBKDF2_ITERATIONS = 100_000

DEFAULT_ADMIN_USERNAME = "admin"
DEFAULT_ADMIN_EMAIL = "hr@ashokacollege.edu"
DEFAULT_ADMIN_PASSWORD = "admin123"
DEFAULT_EMPLOYEE_PASSWORD = "emp123"


def hash_password(raw_password: str, salt: Optional[str] = None) -> str:
    """Encode a plaintext password using Django's pbkdf2_sha256$<iter>$<salt>$<b64hash> format."""
    if not raw_password or len(raw_password) < 4:
        raise ValueError("Password must be at least 4 characters long.")
    use_salt = salt or secrets.token_urlsafe(12)
    dk = hashlib.pbkdf2_hmac(
        "sha256",
        raw_password.encode("utf-8"),
        use_salt.encode("utf-8"),
        PBKDF2_ITERATIONS,
    )
    b64_hash = base64.b64encode(dk).decode("ascii").strip()
    return f"pbkdf2_sha256${PBKDF2_ITERATIONS}${use_salt}${b64_hash}"


def verify_password(raw_password: str, encoded_hash: str) -> bool:
    """Constant-time verification of a plaintext password against a stored PBKDF2 hash."""
    try:
        algorithm, iter_str, salt, stored_b64 = encoded_hash.split("$", 3)
        if algorithm != "pbkdf2_sha256":
            return False
        iterations = int(iter_str)
        dk = hashlib.pbkdf2_hmac(
            "sha256",
            raw_password.encode("utf-8"),
            salt.encode("utf-8"),
            iterations,
        )
        candidate_b64 = base64.b64encode(dk).decode("ascii").strip()
        return hmac.compare_digest(candidate_b64, stored_b64)
    except Exception:
        return False


def sync_employee_account(
    session: Session,
    employee: Employee,
    initial_password: Optional[str] = None,
) -> UserAccount:
    """
    Create or synchronize an Employee's UserAccount so login credentials, email,
    display_name, and active status stay strictly aligned with Employee Directory edits.
    """
    account = session.scalar(
        select(UserAccount).where(UserAccount.employee_id == employee.employee_id)
    )
    if account is None:
        pwd = initial_password.strip() if initial_password and initial_password.strip() else DEFAULT_EMPLOYEE_PASSWORD
        account = UserAccount(
            username=employee.employee_id.upper(),
            email=employee.email.lower(),
            display_name=employee.full_name,
            password_hash=hash_password(pwd),
            role=UserRole.EMPLOYEE,
            employee_id=employee.employee_id,
            is_active=employee.is_active,
        )
        session.add(account)
    else:
        account.username = employee.employee_id.upper()
        account.email = employee.email.lower()
        account.display_name = employee.full_name
        account.is_active = employee.is_active
        if initial_password and initial_password.strip():
            account.password_hash = hash_password(initial_password.strip())

    session.flush()
    return account


def ensure_default_accounts(session: Session) -> None:
    """
    Ensure the HR/Admin account exists and back-fill UserAccount rows for any
    existing Employee records (enables zero-downtime upgrade of existing SQLite DBs).
    """
    admin_acc = session.scalar(
        select(UserAccount).where(UserAccount.role == UserRole.ADMIN)
    )
    if admin_acc is None:
        session.add(
            UserAccount(
                username=DEFAULT_ADMIN_USERNAME,
                email=DEFAULT_ADMIN_EMAIL,
                display_name="HR & ERP Administrator",
                password_hash=hash_password(DEFAULT_ADMIN_PASSWORD),
                role=UserRole.ADMIN,
                employee_id=None,
                is_active=True,
            )
        )
        session.flush()

    all_employees = session.scalars(select(Employee)).all()
    existing_emp_accounts = set(
        session.scalars(
            select(UserAccount.employee_id).where(UserAccount.employee_id.is_not(None))
        ).all()
    )
    for emp in all_employees:
        if emp.employee_id not in existing_emp_accounts:
            sync_employee_account(session, emp, initial_password=DEFAULT_EMPLOYEE_PASSWORD)


def authenticate_user(
    session: Session, identifier: str, password: str
) -> dict[str, Any]:
    """
    Authenticate an Admin or Employee using Username / Employee ID (e.g. 'EMP001' or 'admin')
    OR Official Email (e.g. 'ananya.sharma@ashokacollege.edu').
    Returns a serializable session dict on success, or raises ValueError on failure.
    """
    clean_id = (identifier or "").strip()
    if not clean_id or not password:
        raise ValueError("Please enter both your Login ID / Email and Password.")

    account = session.scalar(
        select(UserAccount).where(
            or_(
                func.lower(UserAccount.username) == clean_id.lower(),
                func.lower(UserAccount.email) == clean_id.lower(),
            )
        )
    )

    if account is None or not verify_password(password, account.password_hash):
        raise ValueError("Invalid Login ID / Email or Password.")

    if not account.is_active:
        raise ValueError(
            "Your ERP account has been deactivated by HR/Administration. Access denied."
        )

    emp_category = None
    emp_dept = None
    emp_desig = None
    emp_bio_id = None

    if account.role == UserRole.EMPLOYEE:
        if not account.employee_id:
            raise ValueError("Employee account is not linked to an Employee Directory record.")
        emp = session.scalar(
            select(Employee).where(Employee.employee_id == account.employee_id)
        )
        if emp is None or not emp.is_active:
            raise ValueError(
                "Your employment profile is currently inactive. Please contact HR."
            )
        emp_category = emp.category.value
        emp_dept = emp.department
        emp_desig = emp.designation
        emp_bio_id = emp.biometric_template_id

    account.last_login = datetime.utcnow()
    session.flush()

    return {
        "user_id": account.id,
        "username": account.username,
        "email": account.email,
        "display_name": account.display_name,
        "role": account.role.value,
        "employee_id": account.employee_id,
        "category": emp_category,
        "department": emp_dept,
        "designation": emp_desig,
        "biometric_template_id": emp_bio_id,
    }


def change_password(
    session: Session,
    user_id: int,
    current_password: str,
    new_password: str,
) -> None:
    """Allow a logged-in Admin or Employee to change their own password."""
    account = session.get(UserAccount, user_id)
    if account is None:
        raise ValueError("User account not found.")
    if not verify_password(current_password, account.password_hash):
        raise ValueError("Current password is incorrect.")
    if len(new_password.strip()) < 4:
        raise ValueError("New password must be at least 4 characters long.")
    account.password_hash = hash_password(new_password.strip())
    session.flush()


def reset_employee_password(
    session: Session, employee_id: str, new_password: str
) -> None:
    """Allow HR/Admin to reset an employee's login password."""
    if len(new_password.strip()) < 4:
        raise ValueError("New password must be at least 4 characters long.")
    account = session.scalar(
        select(UserAccount).where(UserAccount.employee_id == employee_id.strip().upper())
    )
    if account is None:
        emp = session.scalar(
            select(Employee).where(Employee.employee_id == employee_id.strip().upper())
        )
        if emp is None:
            raise ValueError(f"Employee '{employee_id}' not found.")
        sync_employee_account(session, emp, initial_password=new_password.strip())
        return
    account.password_hash = hash_password(new_password.strip())
    session.flush()
