"""
Pure Python business logic for the College ERP Leave Management System.

Strict Business Rules:
1. Only 2 Leave Types exist: Earned Leave (EL) and Compensatory Leave (CL).
2. Earned Leave (EL):
   - Starts at 0.0 on January 1st of the calendar year.
   - Accrues +1.5 days/month from January through December (max 18.0 days/year).
   - On January 1st of the next calendar year, ALL unused EL lapses immediately
     and resets to 0.0 (recorded via a 'Year-End Lapse' ledger entry) before any
     new January accrual is credited.
3. Compensatory Leave (CL):
   - Starts at 0.0.
   - Earned (+1.0) when working on a Sunday/Holiday (verified via biometric
     attendance and approved by HR/Admin) or manually credited by Admin.
4. Every balance change writes an immutable LeaveLedger row within the same
   database transaction.
"""

from __future__ import annotations

import calendar
from datetime import date, datetime
from typing import Any, Optional

from sqlalchemy import and_, func, select
from sqlalchemy.orm import Session

from models import (
    Attendance,
    AttendanceStatus,
    CompOffApprovalStatus,
    Employee,
    EmployeeCategory,
    LeaveBalance,
    LeaveLedger,
    LeaveRequest,
    LeaveRequestStatus,
    LeaveType,
    LedgerTransactionType,
)
from services.auth_service import sync_employee_account

MONTHLY_EL_ACCRUAL: float = 1.5
MAX_ANNUAL_EL_ACCRUAL: float = 18.0
COMP_OFF_HOLIDAY_CREDIT: float = 1.0


def ensure_employee_balances(session: Session, employee_id: str) -> dict[LeaveType, LeaveBalance]:
    """Ensure both EL and CL LeaveBalance rows exist for an employee."""
    existing = {
        lb.leave_type: lb
        for lb in session.scalars(
            select(LeaveBalance).where(LeaveBalance.employee_id == employee_id)
        ).all()
    }
    for lt in (LeaveType.EL, LeaveType.CL):
        if lt not in existing:
            lb = LeaveBalance(employee_id=employee_id, leave_type=lt, balance=0.0)
            session.add(lb)
            session.flush()
            existing[lt] = lb
    return existing


def get_employee_balances(session: Session, employee_id: str) -> dict[str, float]:
    """Return current EL and CL balances for a given employee_id."""
    balances = ensure_employee_balances(session, employee_id)
    return {
        LeaveType.EL.value: round(balances[LeaveType.EL].balance, 2),
        LeaveType.CL.value: round(balances[LeaveType.CL].balance, 2),
    }


def get_pending_reserved_days(
    session: Session, employee_id: str, leave_type: LeaveType
) -> float:
    """Sum of days currently tied up in Pending leave applications for an employee."""
    total = session.scalar(
        select(func.coalesce(func.sum(LeaveRequest.num_days), 0.0)).where(
            and_(
                LeaveRequest.employee_id == employee_id,
                LeaveRequest.leave_type == leave_type,
                LeaveRequest.status == LeaveRequestStatus.PENDING,
            )
        )
    )
    return round(float(total or 0.0), 2)


def get_annual_el_accrued(session: Session, employee_id: str, year: int) -> float:
    """Calculate total Earned Leave accrued by an employee within a specific calendar year."""
    year_prefix = f"{year:04d}-"
    total = session.scalar(
        select(func.coalesce(func.sum(LeaveLedger.amount), 0.0)).where(
            and_(
                LeaveLedger.employee_id == employee_id,
                LeaveLedger.leave_type == LeaveType.EL,
                LeaveLedger.transaction_type == LedgerTransactionType.ACCRUAL,
                LeaveLedger.reference_period.like(f"{year_prefix}%"),
            )
        )
    )
    return round(float(total or 0.0), 2)


def accrue_monthly_earned_leave(
    session: Session,
    year: int,
    month: int,
    effective_date: Optional[date] = None,
) -> dict[str, Any]:
    """
    Run the monthly +1.5 Earned Leave accrual batch job for all active employees.
    Idempotent per (employee_id, year, month) and strictly enforces the 18.0-day/year cap.
    """
    if not 1 <= month <= 12:
        raise ValueError("Month must be between 1 (January) and 12 (December).")

    month_name = calendar.month_name[month]
    period_key = f"{year:04d}-{month:02d}"
    last_day = calendar.monthrange(year, month)[1]
    eff_date = effective_date or date(year, month, last_day)

    active_employees = session.scalars(
        select(Employee)
        .where(Employee.is_active.is_(True))
        .order_by(Employee.employee_id)
    ).all()

    credited_count = 0
    skipped_duplicate = 0
    skipped_cap = 0
    total_credited_days = 0.0

    for emp in active_employees:
        # Check idempotency: has this exact year-month already been accrued for this employee?
        already_accrued = session.scalar(
            select(LeaveLedger.id).where(
                and_(
                    LeaveLedger.employee_id == emp.employee_id,
                    LeaveLedger.leave_type == LeaveType.EL,
                    LeaveLedger.transaction_type == LedgerTransactionType.ACCRUAL,
                    LeaveLedger.reference_period == period_key,
                )
            )
        )
        if already_accrued is not None:
            skipped_duplicate += 1
            continue

        accrued_this_year = get_annual_el_accrued(session, emp.employee_id, year)
        remaining_cap = round(MAX_ANNUAL_EL_ACCRUAL - accrued_this_year, 2)
        if remaining_cap <= 0.0:
            skipped_cap += 1
            continue

        credit_amount = min(MONTHLY_EL_ACCRUAL, remaining_cap)
        balances = ensure_employee_balances(session, emp.employee_id)
        el_balance = balances[LeaveType.EL]
        new_balance = round(el_balance.balance + credit_amount, 2)
        el_balance.balance = new_balance

        ledger_entry = LeaveLedger(
            employee_id=emp.employee_id,
            leave_type=LeaveType.EL,
            transaction_type=LedgerTransactionType.ACCRUAL,
            amount=credit_amount,
            balance_after=new_balance,
            effective_date=eff_date,
            reference_period=period_key,
            remarks=f"Monthly EL Accrual for {month_name} {year} (+{credit_amount:.1f} days)",
        )
        session.add(ledger_entry)
        credited_count += 1
        total_credited_days += credit_amount

    session.flush()
    return {
        "period": period_key,
        "month_label": f"{month_name} {year}",
        "active_employees": len(active_employees),
        "credited_count": credited_count,
        "skipped_duplicate": skipped_duplicate,
        "skipped_cap": skipped_cap,
        "total_credited_days": round(total_credited_days, 2),
    }


def trigger_year_end_el_lapse(
    session: Session,
    new_year: int,
) -> dict[str, Any]:
    """
    Execute the mandatory January 1st Year-End Earned Leave Lapse & Reset.
    All unused Earned Leaves immediately lapse to 0.0 with an auditable
    'Year-End Lapse' ledger entry dated January 1st of `new_year`.
    Compensatory Leave (CL) balances remain untouched.
    """
    reset_date = date(new_year, 1, 1)
    reset_period = f"{new_year:04d}-LAPSE"

    employees = session.scalars(select(Employee).order_by(Employee.employee_id)).all()

    lapsed_employees = 0
    zero_balance_employees = 0
    total_lapsed_days = 0.0

    for emp in employees:
        balances = ensure_employee_balances(session, emp.employee_id)
        el_balance = balances[LeaveType.EL]
        current_el = round(el_balance.balance, 2)

        if current_el > 0.0:
            lapse_delta = -current_el
            el_balance.balance = 0.0
            ledger_entry = LeaveLedger(
                employee_id=emp.employee_id,
                leave_type=LeaveType.EL,
                transaction_type=LedgerTransactionType.YEAR_END_LAPSE,
                amount=lapse_delta,
                balance_after=0.0,
                effective_date=reset_date,
                reference_period=reset_period,
                remarks=(
                    f"Jan 1, {new_year} Year-End Lapse: {current_el:.1f} unused EL days "
                    f"lapsed and balance reset to 0.0"
                ),
            )
            session.add(ledger_entry)
            lapsed_employees += 1
            total_lapsed_days += current_el
        else:
            # Record a 0.0 reset checkpoint if not already logged for this new_year
            existing_zero_marker = session.scalar(
                select(LeaveLedger.id).where(
                    and_(
                        LeaveLedger.employee_id == emp.employee_id,
                        LeaveLedger.leave_type == LeaveType.EL,
                        LeaveLedger.transaction_type == LedgerTransactionType.YEAR_END_LAPSE,
                        LeaveLedger.reference_period == reset_period,
                    )
                )
            )
            el_balance.balance = 0.0
            if existing_zero_marker is None:
                session.add(
                    LeaveLedger(
                        employee_id=emp.employee_id,
                        leave_type=LeaveType.EL,
                        transaction_type=LedgerTransactionType.YEAR_END_LAPSE,
                        amount=0.0,
                        balance_after=0.0,
                        effective_date=reset_date,
                        reference_period=reset_period,
                        remarks=f"Jan 1, {new_year} Year-End Reset verified (0.0 unused EL)",
                    )
                )
            zero_balance_employees += 1

    session.flush()
    return {
        "new_year": new_year,
        "effective_date": reset_date.isoformat(),
        "lapsed_employees": lapsed_employees,
        "zero_balance_employees": zero_balance_employees,
        "total_lapsed_days": round(total_lapsed_days, 2),
    }


def approve_holiday_comp_off(
    session: Session,
    attendance_id: int,
    admin_remarks: Optional[str] = None,
) -> LeaveLedger:
    """
    Approve 1.0 Compensatory Leave (CL) credit for an employee who worked on a
    designated Sunday or Holiday (verified via biometric attendance).
    """
    attendance = session.get(Attendance, attendance_id)
    if attendance is None:
        raise ValueError(f"Attendance record #{attendance_id} not found.")
    if (
        attendance.status not in (AttendanceStatus.WORK_ON_OFF, AttendanceStatus.HALF_WORK_ON_OFF)
        or attendance.punch_missing
    ):
        raise ValueError(
            "Only valid WOP / WO½P (Work on Off / Holiday with both InTime and OutTime) records qualify for Comp-Off."
        )
    if attendance.comp_off_status == CompOffApprovalStatus.APPROVED:
        raise ValueError("Comp-Off credit has already been approved for this attendance record.")

    credit_amt = (
        0.5
        if attendance.status == AttendanceStatus.HALF_WORK_ON_OFF
        else COMP_OFF_HOLIDAY_CREDIT
    )
    balances = ensure_employee_balances(session, attendance.employee_id)
    cl_balance = balances[LeaveType.CL]
    new_balance = round(cl_balance.balance + credit_amt, 2)
    cl_balance.balance = new_balance

    occasion = attendance.holiday_reason or "Sunday/Holiday"
    note = (
        f"Comp-Off (+{credit_amt:.1f}) earned for {attendance.status.value} on "
        f"{attendance.punch_date.isoformat()} ({occasion})"
    )
    if admin_remarks and admin_remarks.strip():
        note = f"{note} | HR Note: {admin_remarks.strip()}"

    ledger_entry = LeaveLedger(
        employee_id=attendance.employee_id,
        leave_type=LeaveType.CL,
        transaction_type=LedgerTransactionType.ACCRUAL,
        amount=credit_amt,
        balance_after=new_balance,
        effective_date=attendance.punch_date,
        reference_period=f"ATT-{attendance.id}",
        remarks=note,
    )
    session.add(ledger_entry)
    session.flush()

    attendance.comp_off_status = CompOffApprovalStatus.APPROVED
    attendance.comp_off_ledger_id = ledger_entry.id
    session.flush()
    return ledger_entry


def reject_holiday_comp_off(
    session: Session,
    attendance_id: int,
    admin_remarks: Optional[str] = None,
) -> Attendance:
    """Reject a pending Sunday/Holiday Comp-Off claim without altering leave balances."""
    attendance = session.get(Attendance, attendance_id)
    if attendance is None:
        raise ValueError(f"Attendance record #{attendance_id} not found.")
    if attendance.comp_off_status != CompOffApprovalStatus.PENDING:
        raise ValueError("Only Pending Comp-Off claims can be rejected.")

    attendance.comp_off_status = CompOffApprovalStatus.REJECTED
    if admin_remarks and admin_remarks.strip():
        base_reason = attendance.holiday_reason or "Holiday/Weekend"
        attendance.holiday_reason = f"{base_reason} (Rejected: {admin_remarks.strip()})"
    session.flush()
    return attendance


def grant_manual_comp_off(
    session: Session,
    employee_id: str,
    amount: float,
    effective_date: date,
    remarks: str,
) -> LeaveLedger:
    """Manually grant Compensatory Leave (CL) credit to an active employee by HR/Admin."""
    if amount <= 0:
        raise ValueError("Manual Comp-Off credit amount must be greater than 0.")
    if not remarks or not remarks.strip():
        raise ValueError("Remarks/justification are required for a Manual Comp-Off credit.")

    emp = session.scalar(select(Employee).where(Employee.employee_id == employee_id))
    if emp is None:
        raise ValueError(f"Employee '{employee_id}' does not exist.")
    if not emp.is_active:
        raise ValueError(f"Cannot credit leave to inactive employee '{employee_id}'.")

    balances = ensure_employee_balances(session, employee_id)
    cl_balance = balances[LeaveType.CL]
    new_balance = round(cl_balance.balance + amount, 2)
    cl_balance.balance = new_balance

    ledger_entry = LeaveLedger(
        employee_id=employee_id,
        leave_type=LeaveType.CL,
        transaction_type=LedgerTransactionType.MANUAL_CREDIT,
        amount=round(amount, 2),
        balance_after=new_balance,
        effective_date=effective_date,
        reference_period="MANUAL",
        remarks=f"Admin Manual Comp-Off Credit: {remarks.strip()}",
    )
    session.add(ledger_entry)
    session.flush()
    return ledger_entry


def calculate_requested_days(
    start_date: date, end_date: date, is_half_day: bool = False
) -> float:
    """Calculate requested leave duration in days."""
    if end_date < start_date:
        raise ValueError("End Date cannot be earlier than Start Date.")
    if is_half_day:
        if start_date != end_date:
            raise ValueError("Half-day leave (0.5) can only be applied for a single date.")
        return 0.5
    return float((end_date - start_date).days + 1)


def validate_leave_application(
    session: Session,
    employee_id: str,
    leave_type: LeaveType,
    start_date: date,
    end_date: date,
    is_half_day: bool = False,
) -> tuple[bool, str, float]:
    """
    Validate a leave request against employee status, date overlaps, and available balance.
    Returns `(is_valid, message, requested_days)`.
    """
    emp = session.scalar(select(Employee).where(Employee.employee_id == employee_id))
    if emp is None:
        return False, f"Employee '{employee_id}' not found.", 0.0
    if not emp.is_active:
        return False, f"Employee '{emp.full_name}' is inactive and cannot apply for leave.", 0.0

    try:
        requested_days = calculate_requested_days(start_date, end_date, is_half_day=is_half_day)
    except ValueError as exc:
        return False, str(exc), 0.0

    # Prevent cross-year EL span because unused EL lapses on Jan 1st
    if leave_type == LeaveType.EL and start_date.year != end_date.year:
        return (
            False,
            "Earned Leave applications cannot span across calendar years because all unused "
            "EL balances lapse to 0.0 on January 1st. Submit separate requests per calendar year.",
            requested_days,
        )

    # Check overlapping Pending or Approved requests
    overlapping = session.scalar(
        select(LeaveRequest).where(
            and_(
                LeaveRequest.employee_id == employee_id,
                LeaveRequest.status.in_([LeaveRequestStatus.PENDING, LeaveRequestStatus.APPROVED]),
                LeaveRequest.start_date <= end_date,
                LeaveRequest.end_date >= start_date,
            )
        )
    )
    if overlapping is not None:
        return (
            False,
            f"Overlapping {overlapping.status.value} leave request (#{overlapping.id}) already "
            f"exists from {overlapping.start_date} to {overlapping.end_date}.",
            requested_days,
        )

    balances = get_employee_balances(session, employee_id)
    current_balance = balances[leave_type.value]
    reserved_pending = get_pending_reserved_days(session, employee_id, leave_type)
    effective_available = round(current_balance - reserved_pending, 2)

    if requested_days > effective_available:
        pending_note = (
            f" ({reserved_pending:.1f} days reserved in pending requests)"
            if reserved_pending > 0
            else ""
        )
        return (
            False,
            f"Insufficient {leave_type.value} balance. Requested: {requested_days:.1f} days, "
            f"Available: {effective_available:.1f} days "
            f"(Ledger Balance: {current_balance:.1f}{pending_note}).",
            requested_days,
        )

    return True, "Leave request validated successfully.", requested_days


def submit_leave_request(
    session: Session,
    employee_id: str,
    leave_type: LeaveType,
    start_date: date,
    end_date: date,
    reason: str,
    is_half_day: bool = False,
) -> LeaveRequest:
    """Validate and create a new Pending LeaveRequest."""
    if not reason or not reason.strip():
        raise ValueError("Please provide a valid reason for the leave application.")

    is_valid, message, requested_days = validate_leave_application(
        session=session,
        employee_id=employee_id,
        leave_type=leave_type,
        start_date=start_date,
        end_date=end_date,
        is_half_day=is_half_day,
    )
    if not is_valid:
        raise ValueError(message)

    leave_req = LeaveRequest(
        employee_id=employee_id,
        leave_type=leave_type,
        start_date=start_date,
        end_date=end_date,
        num_days=requested_days,
        reason=reason.strip(),
        status=LeaveRequestStatus.PENDING,
    )
    session.add(leave_req)
    session.flush()
    return leave_req


def approve_leave_request(
    session: Session,
    request_id: int,
    admin_remarks: Optional[str] = None,
) -> LeaveRequest:
    """
    Approve a Pending LeaveRequest, re-verifying current balance at approval time
    (protects against post-lapse balance exhaustion) and recording a Debit in LeaveLedger.
    """
    leave_req = session.get(LeaveRequest, request_id)
    if leave_req is None:
        raise ValueError(f"Leave request #{request_id} not found.")
    if leave_req.status != LeaveRequestStatus.PENDING:
        raise ValueError(f"Leave request #{request_id} is already {leave_req.status.value}.")

    balances = ensure_employee_balances(session, leave_req.employee_id)
    target_balance = balances[leave_req.leave_type]

    if round(target_balance.balance, 2) < round(leave_req.num_days, 2):
        raise ValueError(
            f"Cannot approve request #{request_id}: current {leave_req.leave_type.value} "
            f"balance is {target_balance.balance:.1f} days, but {leave_req.num_days:.1f} "
            f"days are required (balance may have lapsed or been used)."
        )

    new_balance = round(target_balance.balance - leave_req.num_days, 2)
    target_balance.balance = new_balance

    ledger_entry = LeaveLedger(
        employee_id=leave_req.employee_id,
        leave_type=leave_req.leave_type,
        transaction_type=LedgerTransactionType.DEBIT,
        amount=-round(leave_req.num_days, 2),
        balance_after=new_balance,
        effective_date=leave_req.start_date,
        reference_period=f"REQ-{leave_req.id}",
        remarks=(
            f"Leave Approved (#{leave_req.id}: {leave_req.start_date} to {leave_req.end_date}, "
            f"{leave_req.num_days:.1f}d) - {leave_req.reason}"
        ),
    )
    session.add(ledger_entry)
    session.flush()

    leave_req.status = LeaveRequestStatus.APPROVED
    leave_req.admin_remarks = admin_remarks.strip() if admin_remarks else "Approved by Admin"
    leave_req.reviewed_at = datetime.utcnow()
    leave_req.ledger_id = ledger_entry.id
    session.flush()
    return leave_req


def reject_leave_request(
    session: Session,
    request_id: int,
    admin_remarks: Optional[str] = None,
) -> LeaveRequest:
    """Reject a Pending LeaveRequest without deducting from employee balances."""
    leave_req = session.get(LeaveRequest, request_id)
    if leave_req is None:
        raise ValueError(f"Leave request #{request_id} not found.")
    if leave_req.status != LeaveRequestStatus.PENDING:
        raise ValueError(f"Leave request #{request_id} is already {leave_req.status.value}.")

    leave_req.status = LeaveRequestStatus.REJECTED
    leave_req.admin_remarks = admin_remarks.strip() if admin_remarks else "Rejected by Admin"
    leave_req.reviewed_at = datetime.utcnow()
    session.flush()
    return leave_req


def cancel_own_leave_request(
    session: Session,
    request_id: int,
    employee_id: str,
) -> LeaveRequest:
    """Allow a logged-in employee to withdraw their own Pending leave application."""
    leave_req = session.get(LeaveRequest, request_id)
    if leave_req is None:
        raise ValueError(f"Leave request #{request_id} not found.")
    if leave_req.employee_id != employee_id:
        raise ValueError("Unauthorized: you can only cancel your own leave applications.")
    if leave_req.status != LeaveRequestStatus.PENDING:
        raise ValueError(
            f"Only Pending requests can be cancelled (current status: {leave_req.status.value})."
        )

    leave_req.status = LeaveRequestStatus.CANCELLED
    leave_req.admin_remarks = "Cancelled by Employee"
    leave_req.reviewed_at = datetime.utcnow()
    session.flush()
    return leave_req


def upsert_employee(
    session: Session,
    employee_id: str,
    full_name: str,
    email: str,
    department: str,
    designation: str,
    category: EmployeeCategory,
    biometric_template_id: str,
    date_of_joining: date,
    is_active: bool = True,
    existing_db_id: Optional[int] = None,
    login_password: Optional[str] = None,
) -> Employee:
    """Create or update an Employee, initialize 0.0 EL/CL balances, and sync UserAccount."""
    emp_code = employee_id.strip().upper()
    bio_id = biometric_template_id.strip().upper()
    clean_email = email.strip().lower()
    clean_name = full_name.strip()

    if not emp_code or not clean_name or not clean_email or not bio_id:
        raise ValueError("Employee ID, Full Name, Email, and Biometric Template ID are required.")

    if existing_db_id is not None:
        emp = session.get(Employee, existing_db_id)
        if emp is None:
            raise ValueError(f"Employee record #{existing_db_id} not found.")
        emp.employee_id = emp_code
        emp.full_name = clean_name
        emp.email = clean_email
        emp.department = department.strip()
        emp.designation = designation.strip()
        emp.category = category
        emp.biometric_template_id = bio_id
        emp.date_of_joining = date_of_joining
        emp.is_active = is_active
        session.flush()
        ensure_employee_balances(session, emp.employee_id)
        sync_employee_account(session, emp, initial_password=login_password)
        return emp

    emp = Employee(
        employee_id=emp_code,
        full_name=clean_name,
        email=clean_email,
        department=department.strip(),
        designation=designation.strip(),
        category=category,
        biometric_template_id=bio_id,
        date_of_joining=date_of_joining,
        is_active=is_active,
    )
    session.add(emp)
    session.flush()
    ensure_employee_balances(session, emp.employee_id)
    sync_employee_account(session, emp, initial_password=login_password)
    return emp
