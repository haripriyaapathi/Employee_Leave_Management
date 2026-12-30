"""
SQLAlchemy ORM models and database initialization for the College Employee ERP MVP.
Aligned with ESSL/Biometric Muster Roll annotations:
  - P   = Present (Valid InTime & OutTime on working day)
  - A   = Absent OR Single Punch Missing (InTime without OutTime, or OutTime without InTime -> Total 00:00)
  - WO  = Weekly Off (Sunday)
  - WOP = Work on Weekly Off / Holiday (Comp-Off eligible)
  - H   = Holiday (Marked strictly by HR/Admin)
"""

from __future__ import annotations

import enum
from contextlib import contextmanager
from datetime import date, datetime, time
from pathlib import Path
from typing import Generator, Optional

from sqlalchemy import (
    Boolean,
    Date,
    DateTime,
    Enum,
    Float,
    ForeignKey,
    Integer,
    String,
    Text,
    Time,
    UniqueConstraint,
    create_engine,
    event,
    inspect as sa_inspect,
)
from sqlalchemy.orm import (
    DeclarativeBase,
    Mapped,
    Session,
    mapped_column,
    relationship,
    sessionmaker,
)

BASE_DIR = Path(__file__).resolve().parent
DB_PATH = BASE_DIR / "college_erp_mvp.db"
DATABASE_URL = f"sqlite:///{DB_PATH.as_posix()}"


class Base(DeclarativeBase):
    """Declarative base class for all ERP ORM models."""


# ---------------------------------------------------------------------------
# Domain Enumerations
# ---------------------------------------------------------------------------


class EmployeeCategory(str, enum.Enum):
    TEACHING = "Teaching"
    NON_TEACHING = "Non-Teaching"


class PunchType(str, enum.Enum):
    CHECK_IN = "Check-In"
    CHECK_OUT = "Check-Out"
    AUTO = "Auto"


class AttendanceStatus(str, enum.Enum):
    PRESENT = "P"               # Present (Valid InTime & OutTime)
    HALF_PRESENT = "½P"         # Half-Day Present (Reported by ESSL Biometric)
    ABSENT = "A"                # Absent OR Punch Missing at one time (Total = 00:00)
    WEEKLY_OFF = "WO"           # Weekly Off (Sunday, no work)
    WORK_ON_OFF = "WOP"         # Work on Weekly Off / Holiday (Full Comp-Off = 1.0)
    HALF_WORK_ON_OFF = "WO½P"   # Half-Day Work on Off / Holiday (Half Comp-Off = 0.5)
    HOLIDAY = "H"               # Designated Holiday (Admin marked only)


ATTENDANCE_STATUS_LABELS: dict[str, str] = {
    AttendanceStatus.PRESENT.value: "Present (P)",
    AttendanceStatus.HALF_PRESENT.value: "Half-Day Present (½P)",
    AttendanceStatus.ABSENT.value: "Absent / Single Punch Missing (A)",
    AttendanceStatus.WEEKLY_OFF.value: "Weekly Off (WO)",
    AttendanceStatus.WORK_ON_OFF.value: "Work on Off — Full Comp-Off (WOP)",
    AttendanceStatus.HALF_WORK_ON_OFF.value: "Work on Off — Half Comp-Off (WO½P)",
    AttendanceStatus.HOLIDAY.value: "Holiday — Admin Marked (H)",
}


class CompOffApprovalStatus(str, enum.Enum):
    NOT_APPLICABLE = "Not Applicable"
    PENDING = "Pending Approval"
    APPROVED = "Approved"
    REJECTED = "Rejected"


class LeaveType(str, enum.Enum):
    EL = "EL"  # Earned Leave
    CL = "CL"  # Compensatory Leave (Comp-Off from WOP)


class LedgerTransactionType(str, enum.Enum):
    ACCRUAL = "Accrual"
    DEBIT = "Debit"
    YEAR_END_LAPSE = "Year-End Lapse"
    MANUAL_CREDIT = "Manual Credit"


class LeaveRequestStatus(str, enum.Enum):
    PENDING = "Pending"
    APPROVED = "Approved"
    REJECTED = "Rejected"
    CANCELLED = "Cancelled"


class UserRole(str, enum.Enum):
    ADMIN = "Admin"
    EMPLOYEE = "Employee"


# ---------------------------------------------------------------------------
# ORM Entities
# ---------------------------------------------------------------------------


class Employee(Base):
    """College staff record covering both Teaching and Non-Teaching personnel."""

    __tablename__ = "employees"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    employee_id: Mapped[str] = mapped_column(String(20), unique=True, nullable=False, index=True)
    full_name: Mapped[str] = mapped_column(String(120), nullable=False)
    email: Mapped[str] = mapped_column(String(150), unique=True, nullable=False)
    department: Mapped[str] = mapped_column(String(100), nullable=False, index=True)
    designation: Mapped[str] = mapped_column(String(100), nullable=False)
    category: Mapped[EmployeeCategory] = mapped_column(
        Enum(EmployeeCategory, values_callable=lambda x: [e.value for e in x]),
        nullable=False,
        index=True,
    )
    biometric_template_id: Mapped[str] = mapped_column(
        String(64), unique=True, nullable=False, index=True
    )
    date_of_joining: Mapped[date] = mapped_column(Date, nullable=False)
    is_active: Mapped[bool] = mapped_column(Boolean, default=True, nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=datetime.utcnow, nullable=False)

    # Relationships
    biometric_logs: Mapped[list["BiometricLog"]] = relationship(
        "BiometricLog", back_populates="employee", cascade="all, delete-orphan"
    )
    attendance_records: Mapped[list["Attendance"]] = relationship(
        "Attendance", back_populates="employee", cascade="all, delete-orphan"
    )
    leave_balances: Mapped[list["LeaveBalance"]] = relationship(
        "LeaveBalance", back_populates="employee", cascade="all, delete-orphan"
    )
    leave_ledger_entries: Mapped[list["LeaveLedger"]] = relationship(
        "LeaveLedger", back_populates="employee", cascade="all, delete-orphan"
    )
    leave_requests: Mapped[list["LeaveRequest"]] = relationship(
        "LeaveRequest", back_populates="employee", cascade="all, delete-orphan"
    )
    user_account: Mapped[Optional["UserAccount"]] = relationship(
        "UserAccount", back_populates="employee", uselist=False, cascade="all, delete-orphan"
    )

    def __repr__(self) -> str:
        return f"<Employee {self.employee_id}: {self.full_name} ({self.category.value})>"


class Holiday(Base):
    """
    Designated college holidays marked strictly by HR/Admin.
    Automatically renders as 'H' on the attendance sheet, or 'WOP' if an employee worked.
    """

    __tablename__ = "holidays"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    holiday_date: Mapped[date] = mapped_column(Date, unique=True, nullable=False, index=True)
    name: Mapped[str] = mapped_column(String(120), nullable=False)
    description: Mapped[Optional[str]] = mapped_column(String(255), nullable=True)
    marked_by: Mapped[str] = mapped_column(String(80), default="admin", nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=datetime.utcnow, nullable=False)


class BiometricLog(Base):
    """Raw event stream from fingerprint scanners, CSV uploads, or JSON webhooks."""

    __tablename__ = "biometric_logs"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    employee_id: Mapped[str] = mapped_column(
        String(20), ForeignKey("employees.employee_id", ondelete="CASCADE"), nullable=False, index=True
    )
    biometric_template_id: Mapped[str] = mapped_column(String(64), nullable=False, index=True)
    timestamp: Mapped[datetime] = mapped_column(DateTime, nullable=False, index=True)
    punch_type: Mapped[PunchType] = mapped_column(
        Enum(PunchType, values_callable=lambda x: [e.value for e in x]),
        nullable=False,
    )
    source: Mapped[str] = mapped_column(String(50), default="Biometric Terminal", nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=datetime.utcnow, nullable=False)

    employee: Mapped["Employee"] = relationship("Employee", back_populates="biometric_logs")


class Attendance(Base):
    """
    Daily consolidated biometric attendance record matching ESSL Muster Roll output:
      - Status: P, A, WO, WOP, H
      - InTime, OutTime, Total (HH:MM)
      - Single punch (InTime only or OutTime only) -> punch_missing=True, Total='00:00', Status='A'
    """

    __tablename__ = "attendance"
    __table_args__ = (
        UniqueConstraint("employee_id", "punch_date", name="uq_employee_punch_date"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    employee_id: Mapped[str] = mapped_column(
        String(20), ForeignKey("employees.employee_id", ondelete="CASCADE"), nullable=False, index=True
    )
    biometric_id: Mapped[str] = mapped_column(String(64), nullable=False)
    punch_date: Mapped[date] = mapped_column(Date, nullable=False, index=True)
    check_in_time: Mapped[Optional[time]] = mapped_column(Time, nullable=True)
    check_out_time: Mapped[Optional[time]] = mapped_column(Time, nullable=True)
    total_duration: Mapped[str] = mapped_column(String(10), default="00:00", nullable=False)
    punch_missing: Mapped[bool] = mapped_column(Boolean, default=False, nullable=False)
    raw_biometric_status: Mapped[Optional[str]] = mapped_column(String(12), nullable=True)
    status: Mapped[AttendanceStatus] = mapped_column(
        Enum(AttendanceStatus, values_callable=lambda x: [e.value for e in x]),
        nullable=False,
        default=AttendanceStatus.ABSENT,
    )
    is_holiday_or_weekend: Mapped[bool] = mapped_column(Boolean, default=False, nullable=False)
    holiday_reason: Mapped[Optional[str]] = mapped_column(String(120), nullable=True)
    comp_off_status: Mapped[CompOffApprovalStatus] = mapped_column(
        Enum(CompOffApprovalStatus, values_callable=lambda x: [e.value for e in x]),
        nullable=False,
        default=CompOffApprovalStatus.NOT_APPLICABLE,
    )
    comp_off_ledger_id: Mapped[Optional[int]] = mapped_column(
        Integer, ForeignKey("leave_ledger.id", ondelete="SET NULL"), nullable=True
    )

    employee: Mapped["Employee"] = relationship("Employee", back_populates="attendance_records")


class LeaveBalance(Base):
    """Materialized current leave balance per employee and leave type (EL / CL)."""

    __tablename__ = "leave_balances"
    __table_args__ = (
        UniqueConstraint("employee_id", "leave_type", name="uq_employee_leave_type"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    employee_id: Mapped[str] = mapped_column(
        String(20), ForeignKey("employees.employee_id", ondelete="CASCADE"), nullable=False, index=True
    )
    leave_type: Mapped[LeaveType] = mapped_column(
        Enum(LeaveType, values_callable=lambda x: [e.value for e in x]),
        nullable=False,
    )
    balance: Mapped[float] = mapped_column(Float, default=0.0, nullable=False)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime, default=datetime.utcnow, onupdate=datetime.utcnow, nullable=False
    )

    employee: Mapped["Employee"] = relationship("Employee", back_populates="leave_balances")


class LeaveLedger(Base):
    """Immutable audit ledger of all leave balance mutations (EL & CL)."""

    __tablename__ = "leave_ledger"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    employee_id: Mapped[str] = mapped_column(
        String(20), ForeignKey("employees.employee_id", ondelete="CASCADE"), nullable=False, index=True
    )
    leave_type: Mapped[LeaveType] = mapped_column(
        Enum(LeaveType, values_callable=lambda x: [e.value for e in x]),
        nullable=False,
        index=True,
    )
    transaction_type: Mapped[LedgerTransactionType] = mapped_column(
        Enum(LedgerTransactionType, values_callable=lambda x: [e.value for e in x]),
        nullable=False,
    )
    amount: Mapped[float] = mapped_column(Float, nullable=False)
    balance_after: Mapped[float] = mapped_column(Float, nullable=False)
    effective_date: Mapped[date] = mapped_column(Date, nullable=False, index=True)
    reference_period: Mapped[Optional[str]] = mapped_column(String(20), nullable=True, index=True)
    remarks: Mapped[str] = mapped_column(String(255), nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=datetime.utcnow, nullable=False)

    employee: Mapped["Employee"] = relationship("Employee", back_populates="leave_ledger_entries")


class LeaveRequest(Base):
    """
    Digital Leave Request entity (Phase 2 replacement for manual paper leave forms).
    """

    __tablename__ = "leave_requests"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    employee_id: Mapped[str] = mapped_column(
        String(20), ForeignKey("employees.employee_id", ondelete="CASCADE"), nullable=False, index=True
    )
    leave_type: Mapped[LeaveType] = mapped_column(
        Enum(LeaveType, values_callable=lambda x: [e.value for e in x]),
        nullable=False,
    )
    start_date: Mapped[date] = mapped_column(Date, nullable=False)
    end_date: Mapped[date] = mapped_column(Date, nullable=False)
    num_days: Mapped[float] = mapped_column(Float, nullable=False)
    reason: Mapped[str] = mapped_column(Text, nullable=False)
    status: Mapped[LeaveRequestStatus] = mapped_column(
        Enum(LeaveRequestStatus, values_callable=lambda x: [e.value for e in x]),
        default=LeaveRequestStatus.PENDING,
        nullable=False,
        index=True,
    )
    admin_remarks: Mapped[Optional[str]] = mapped_column(String(255), nullable=True)
    applied_at: Mapped[datetime] = mapped_column(DateTime, default=datetime.utcnow, nullable=False)
    reviewed_at: Mapped[Optional[datetime]] = mapped_column(DateTime, nullable=True)
    ledger_id: Mapped[Optional[int]] = mapped_column(
        Integer, ForeignKey("leave_ledger.id", ondelete="SET NULL"), nullable=True
    )

    employee: Mapped["Employee"] = relationship("Employee", back_populates="leave_requests")


class UserAccount(Base):
    """Role-based authentication account for HR/Admin users and College Employees."""

    __tablename__ = "user_accounts"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    username: Mapped[str] = mapped_column(String(80), unique=True, nullable=False, index=True)
    email: Mapped[str] = mapped_column(String(150), unique=True, nullable=False, index=True)
    display_name: Mapped[str] = mapped_column(String(120), nullable=False)
    password_hash: Mapped[str] = mapped_column(String(255), nullable=False)
    role: Mapped[UserRole] = mapped_column(
        Enum(UserRole, values_callable=lambda x: [e.value for e in x]),
        nullable=False,
        index=True,
    )
    employee_id: Mapped[Optional[str]] = mapped_column(
        String(20),
        ForeignKey("employees.employee_id", ondelete="CASCADE"),
        unique=True,
        nullable=True,
        index=True,
    )
    is_active: Mapped[bool] = mapped_column(Boolean, default=True, nullable=False)
    last_login: Mapped[Optional[datetime]] = mapped_column(DateTime, nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=datetime.utcnow, nullable=False)

    employee: Mapped[Optional["Employee"]] = relationship("Employee", back_populates="user_account")


class ImportedPdfLog(Base):
    """
    Tracks every ESSL Monthly Biometric PDF ingested from `biometric_pdfs/` or Browser upload.
    Enables zero-touch auto-detection whenever a new month's PDF is dropped into `biometric_pdfs/`.
    """

    __tablename__ = "imported_pdf_logs"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    filename: Mapped[str] = mapped_column(String(255), unique=True, nullable=False, index=True)
    file_size: Mapped[int] = mapped_column(Integer, nullable=False)
    file_mtime_ns: Mapped[int] = mapped_column(Integer, nullable=False)
    page_count: Mapped[int] = mapped_column(Integer, nullable=False)
    start_date: Mapped[date] = mapped_column(Date, nullable=False, index=True)
    end_date: Mapped[date] = mapped_column(Date, nullable=False, index=True)
    employees_synced: Mapped[int] = mapped_column(Integer, nullable=False)
    imported_at: Mapped[datetime] = mapped_column(DateTime, default=datetime.utcnow, nullable=False)


# ---------------------------------------------------------------------------
# Engine & Session Management
# ---------------------------------------------------------------------------

engine = create_engine(
    DATABASE_URL,
    connect_args={"check_same_thread": False},
    future=True,
)


@event.listens_for(engine, "connect")
def _set_sqlite_pragma(dbapi_connection, connection_record) -> None:
    cursor = dbapi_connection.cursor()
    cursor.execute("PRAGMA foreign_keys=ON")
    cursor.close()


SessionLocal = sessionmaker(bind=engine, autoflush=False, autocommit=False, expire_on_commit=False)


def schema_needs_upgrade() -> bool:
    """Detect if an older MVP SQLite schema is present so it can be cleanly upgraded."""
    if not DB_PATH.exists():
        return False
    inspector = sa_inspect(engine)
    tables = set(inspector.get_table_names())
    if "attendance" not in tables or "holidays" not in tables:
        return True
    att_cols = {c["name"] for c in inspector.get_columns("attendance")}
    hol_cols = {c["name"] for c in inspector.get_columns("holidays")}
    return (
        ("punch_missing" not in att_cols)
        or ("total_duration" not in att_cols)
        or ("raw_biometric_status" not in att_cols)
        or ("marked_by" not in hol_cols)
    )


def init_db() -> None:
    """Create all database tables if they do not exist."""
    Base.metadata.create_all(bind=engine)


@contextmanager
def get_session() -> Generator[Session, None, None]:
    """Transactional session context manager with automatic commit/rollback."""
    session = SessionLocal()
    try:
        yield session
        session.commit()
    except Exception:
        session.rollback()
        raise
    finally:
        session.close()
