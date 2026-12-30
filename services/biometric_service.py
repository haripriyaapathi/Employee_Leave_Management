"""
Biometric Attendance Engine, Admin-Only Holiday Management, CSV/JSON Parsers,
and ESSL-style Horizontal Muster Roll Builder for the College Employee ERP MVP.

Biometric Status Annotations (matching campus ESSL output):
  - P   = Present (Valid InTime AND OutTime on a regular working day)
  - A   = Absent OR Single Punch Missing (No punch, OR only 1 punch recorded -> Total = 00:00)
  - WO  = Weekly Off (Sunday with no complete work shift)
  - WOP = Work on Off / Holiday (Valid InTime & OutTime on Sunday or Admin Holiday -> Comp-Off)
  - H   = Holiday (Marked strictly by HR/Admin, no work shift)
"""

from __future__ import annotations

import calendar
import csv
import io
import json
from datetime import date, datetime, time, timedelta
from typing import Any, Optional, Union

from sqlalchemy import and_, select
from sqlalchemy.orm import Session

from models import (
    Attendance,
    AttendanceStatus,
    BiometricLog,
    CompOffApprovalStatus,
    Employee,
    Holiday,
    PunchType,
    UserRole,
)

# Exact day-of-week abbreviations used in ESSL Biometric Muster Roll headers
ESSL_WEEKDAY_ABBR: dict[int, str] = {
    0: "M",
    1: "T",
    2: "W",
    3: "Th",
    4: "F",
    5: "St",
    6: "S",
}

SUPPORTED_TIMESTAMP_FORMATS: tuple[str, ...] = (
    "%Y-%m-%d %H:%M:%S",
    "%Y-%m-%d %H:%M",
    "%Y-%m-%dT%H:%M:%S",
    "%Y-%m-%dT%H:%M",
    "%d-%m-%Y %H:%M:%S",
    "%d-%m-%Y %H:%M",
    "%d/%m/%Y %H:%M:%S",
    "%d/%m/%Y %H:%M",
    "%Y/%m/%d %H:%M:%S",
)

SUPPORTED_DATE_FORMATS: tuple[str, ...] = (
    "%Y-%m-%d",
    "%d-%m-%Y",
    "%d/%m/%Y",
    "%Y/%m/%d",
)

SUPPORTED_TIME_FORMATS: tuple[str, ...] = (
    "%H:%M:%S",
    "%H:%M",
)


def parse_timestamp(raw_value: Union[str, datetime]) -> datetime:
    """Parse flexible biometric device timestamp strings into a Python datetime."""
    if isinstance(raw_value, datetime):
        return raw_value
    cleaned = str(raw_value).strip()
    if not cleaned:
        raise ValueError("Empty timestamp value.")

    try:
        dt = datetime.fromisoformat(cleaned.replace("Z", "+00:00"))
        return dt.replace(tzinfo=None)
    except ValueError:
        pass

    for fmt in SUPPORTED_TIMESTAMP_FORMATS:
        try:
            return datetime.strptime(cleaned, fmt)
        except ValueError:
            continue

    raise ValueError(
        f"Unrecognized timestamp '{cleaned}'. Expected 'YYYY-MM-DD HH:MM:SS' or ISO-8601."
    )


def parse_date_str(raw_value: Union[str, date]) -> date:
    if isinstance(raw_value, date) and not isinstance(raw_value, datetime):
        return raw_value
    cleaned = str(raw_value).strip()
    for fmt in SUPPORTED_DATE_FORMATS:
        try:
            return datetime.strptime(cleaned, fmt).date()
        except ValueError:
            continue
    raise ValueError(f"Unrecognized date '{cleaned}'. Expected YYYY-MM-DD.")


def parse_optional_time_str(raw_value: Optional[Union[str, time]]) -> Optional[time]:
    if raw_value is None:
        return None
    if isinstance(raw_value, time):
        return raw_value.replace(second=0, microsecond=0)
    cleaned = str(raw_value).strip()
    if not cleaned or cleaned in {"—", "-", "00:00", "None", "null"}:
        return None
    for fmt in SUPPORTED_TIME_FORMATS:
        try:
            return datetime.strptime(cleaned, fmt).time().replace(second=0, microsecond=0)
        except ValueError:
            continue
    raise ValueError(f"Unrecognized time '{cleaned}'. Expected HH:MM.")


def normalize_punch_type(raw_value: Union[str, PunchType]) -> PunchType:
    """Normalize hardware punch type codes/labels to PunchType enum."""
    if isinstance(raw_value, PunchType):
        return raw_value
    val = str(raw_value).strip().lower().replace("_", "-")
    if val in {"check-in", "checkin", "in", "0", "punch-in", "entry"}:
        return PunchType.CHECK_IN
    if val in {"check-out", "checkout", "out", "1", "punch-out", "exit"}:
        return PunchType.CHECK_OUT
    if val in {"auto", "scan", "finger", "biometric", ""}:
        return PunchType.AUTO
    raise ValueError(
        f"Invalid punch_type '{raw_value}'. Expected 'Check-In', 'Check-Out', or 'Auto'."
    )


def check_non_working_day(
    session: Session, target_date: date
) -> tuple[bool, bool, bool, Optional[str]]:
    """
    Inspect `target_date` against Sundays (WO) and Admin-marked Holidays (H).
    Returns `(is_off_day, is_sunday, is_admin_holiday, descriptive_reason)`.
    """
    holiday = session.scalar(select(Holiday).where(Holiday.holiday_date == target_date))
    is_sunday = target_date.weekday() == 6
    is_admin_holiday = holiday is not None

    if is_admin_holiday and is_sunday:
        return True, True, True, f"Sunday (WO) & Holiday: {holiday.name}"
    if is_admin_holiday:
        return True, False, True, f"Holiday: {holiday.name}"
    if is_sunday:
        return True, True, False, "Weekly Off (Sunday)"
    return False, False, False, None


def evaluate_attendance_state(
    check_in: Optional[time],
    check_out: Optional[time],
    is_sunday: bool,
    is_admin_holiday: bool,
) -> tuple[AttendanceStatus, str, bool]:
    """
    Compute exact ESSL Biometric Status, Total HH:MM, and punch_missing flag:
      1. Both InTime & OutTime present (with OutTime > InTime):
         - Total = HH:MM
         - Sunday or Admin Holiday -> WOP (Work on Off / Comp-Off)
         - Working day             -> P   (Present)
      2. Only ONE punch present (InTime without OutTime, OR OutTime without InTime):
         - Total = 00:00, punch_missing = True
         - Working day   -> A  (Absent due to punch missing at one time!)
         - Admin Holiday -> H  (Single punch flagged, not WOP)
         - Sunday        -> WO (Single punch flagged, not WOP)
      3. Zero punches:
         - Total = 00:00, punch_missing = False
         - Admin Holiday -> H
         - Sunday        -> WO
         - Working day   -> A
    """
    has_in = check_in is not None
    has_out = check_out is not None

    if has_in and has_out:
        in_mins = check_in.hour * 60 + check_in.minute
        out_mins = check_out.hour * 60 + check_out.minute
        diff_mins = out_mins - in_mins
        if diff_mins > 0:
            total_hhmm = f"{diff_mins // 60}:{diff_mins % 60:02d}"
            if is_sunday or is_admin_holiday:
                return AttendanceStatus.WORK_ON_OFF, total_hhmm, False
            return AttendanceStatus.PRESENT, total_hhmm, False
        # Duplicate scan at identical minute -> second punch still missing
        if is_admin_holiday:
            return AttendanceStatus.HOLIDAY, "00:00", True
        if is_sunday:
            return AttendanceStatus.WEEKLY_OFF, "00:00", True
        return AttendanceStatus.ABSENT, "00:00", True

    if has_in != has_out:
        # Single punch missing at one time -> Total is strictly 00:00 and Status is A on working days
        if is_admin_holiday:
            return AttendanceStatus.HOLIDAY, "00:00", True
        if is_sunday:
            return AttendanceStatus.WEEKLY_OFF, "00:00", True
        return AttendanceStatus.ABSENT, "00:00", True

    # Neither punch present
    if is_admin_holiday:
        return AttendanceStatus.HOLIDAY, "00:00", False
    if is_sunday:
        return AttendanceStatus.WEEKLY_OFF, "00:00", False
    return AttendanceStatus.ABSENT, "00:00", False


def _sync_attendance_row_flags(
    session: Session,
    attendance: Attendance,
) -> None:
    """Recalculate status, total_duration, punch_missing, and WOP Comp-Off trigger on an Attendance row."""
    is_off, is_sun, is_hol, reason = check_non_working_day(session, attendance.punch_date)

    if attendance.raw_biometric_status:
        # Preserve exact ESSL PDF status & duration unless overridden by an Admin-marked Holiday
        missing = (attendance.check_in_time is not None) != (attendance.check_out_time is not None)
        attendance.punch_missing = missing
        if is_hol:
            if attendance.check_in_time and attendance.check_out_time and not missing:
                status = (
                    AttendanceStatus.HALF_WORK_ON_OFF
                    if attendance.raw_biometric_status in ("½P", "WO½P")
                    else AttendanceStatus.WORK_ON_OFF
                )
            else:
                status = AttendanceStatus.HOLIDAY
        else:
            try:
                status = AttendanceStatus(attendance.raw_biometric_status)
            except ValueError:
                status = AttendanceStatus.ABSENT
        attendance.status = status
    else:
        status, total_hhmm, missing = evaluate_attendance_state(
            check_in=attendance.check_in_time,
            check_out=attendance.check_out_time,
            is_sunday=is_sun,
            is_admin_holiday=is_hol,
        )
        attendance.status = status
        attendance.total_duration = total_hhmm
        attendance.punch_missing = missing

    is_wop_type = attendance.status in (
        AttendanceStatus.WORK_ON_OFF,
        AttendanceStatus.HALF_WORK_ON_OFF,
    )
    attendance.is_holiday_or_weekend = is_off or is_wop_type
    attendance.holiday_reason = reason

    if is_wop_type:
        if attendance.comp_off_status == CompOffApprovalStatus.NOT_APPLICABLE:
            attendance.comp_off_status = CompOffApprovalStatus.PENDING
    else:
        if attendance.comp_off_status == CompOffApprovalStatus.PENDING:
            attendance.comp_off_status = CompOffApprovalStatus.NOT_APPLICABLE


# ---------------------------------------------------------------------------
# Admin-Only Holiday Management (Strict Role Enforcement)
# ---------------------------------------------------------------------------


def mark_holiday_by_admin(
    session: Session,
    actor_role: str,
    start_date: date,
    end_date: date,
    name: str,
    description: Optional[str] = None,
    marked_by: str = "admin",
) -> list[Holiday]:
    """
    Strictly allow ONLY HR/Admin to mark College Holidays (single date or range).
    Automatically updates any existing biometric punches on those dates (`P` -> `WOP`).
    """
    if actor_role != UserRole.ADMIN.value:
        raise PermissionError("Access Denied: Only HR/Admin can mark or modify college holidays.")
    if not name or not name.strip():
        raise ValueError("Holiday name is required.")
    if end_date < start_date:
        raise ValueError("Holiday end date cannot be earlier than start date.")

    saved_holidays: list[Holiday] = []
    cur = start_date
    while cur <= end_date:
        existing = session.scalar(select(Holiday).where(Holiday.holiday_date == cur))
        if existing is None:
            hol = Holiday(
                holiday_date=cur,
                name=name.strip(),
                description=description.strip() if description and description.strip() else "Institutional Holiday",
                marked_by=marked_by,
            )
            session.add(hol)
            saved_holidays.append(hol)
        else:
            existing.name = name.strip()
            if description and description.strip():
                existing.description = description.strip()
            existing.marked_by = marked_by
            saved_holidays.append(existing)

        session.flush()
        # Re-evaluate any attendance records on this date (e.g., upgrade P -> WOP!)
        affected_att = session.scalars(
            select(Attendance).where(Attendance.punch_date == cur)
        ).all()
        for att in affected_att:
            _sync_attendance_row_flags(session, att)

        cur += timedelta(days=1)

    session.flush()
    return saved_holidays


def delete_holiday_by_admin(
    session: Session,
    actor_role: str,
    holiday_id: int,
) -> date:
    """Strictly allow ONLY HR/Admin to delete a marked Holiday and recalculate that day's attendance."""
    if actor_role != UserRole.ADMIN.value:
        raise PermissionError("Access Denied: Only HR/Admin can delete college holidays.")

    hol = session.get(Holiday, holiday_id)
    if hol is None:
        raise ValueError(f"Holiday #{holiday_id} not found.")

    removed_date = hol.holiday_date
    session.delete(hol)
    session.flush()

    affected_att = session.scalars(
        select(Attendance).where(Attendance.punch_date == removed_date)
    ).all()
    for att in affected_att:
        _sync_attendance_row_flags(session, att)

    session.flush()
    return removed_date


# ---------------------------------------------------------------------------
# Biometric Punch & Daily Sheet Ingestion
# ---------------------------------------------------------------------------


def _resolve_active_employee(
    session: Session,
    biometric_template_id: Optional[str] = None,
    employee_id: Optional[str] = None,
) -> Employee:
    if biometric_template_id:
        key = biometric_template_id.strip().upper()
        emp = session.scalar(
            select(Employee).where(Employee.biometric_template_id == key)
        )
        if emp is None:
            # Also support matching directly by Emp. Code if device exports Emp. Code
            emp = session.scalar(select(Employee).where(Employee.employee_id == key))
    elif employee_id:
        key = employee_id.strip().upper()
        emp = session.scalar(select(Employee).where(Employee.employee_id == key))
    else:
        raise ValueError("Either biometric_template_id or employee_id must be provided.")

    if emp is None:
        raise ValueError(f"No employee mapped to identifier '{biometric_template_id or employee_id}'.")
    if not emp.is_active:
        raise ValueError(
            f"Employee {emp.employee_id} ({emp.full_name}) is deactivated; punch rejected."
        )
    return emp


def upsert_daily_biometric_times(
    session: Session,
    punch_date: date,
    in_time: Optional[time],
    out_time: Optional[time],
    employee_id: Optional[str] = None,
    biometric_template_id: Optional[str] = None,
    source: str = "Biometric Sync",
) -> Attendance:
    """
    Directly set or update an employee's daily InTime and OutTime (matches ESSL daily
    attendance sheet rows, including single-punch missing cases like InTime=17:47, OutTime=None -> A).
    """
    emp = _resolve_active_employee(
        session, biometric_template_id=biometric_template_id, employee_id=employee_id
    )
    cin = in_time.replace(second=0, microsecond=0) if in_time else None
    cout = out_time.replace(second=0, microsecond=0) if out_time else None

    attendance = session.scalar(
        select(Attendance).where(
            and_(
                Attendance.employee_id == emp.employee_id,
                Attendance.punch_date == punch_date,
            )
        )
    )
    if attendance is None:
        attendance = Attendance(
            employee_id=emp.employee_id,
            biometric_id=emp.biometric_template_id,
            punch_date=punch_date,
            check_in_time=cin,
            check_out_time=cout,
        )
        session.add(attendance)
    else:
        attendance.check_in_time = cin
        attendance.check_out_time = cout

    if cin is not None:
        session.add(
            BiometricLog(
                employee_id=emp.employee_id,
                biometric_template_id=emp.biometric_template_id,
                timestamp=datetime.combine(punch_date, cin),
                punch_type=PunchType.CHECK_IN,
                source=source,
            )
        )
    if cout is not None:
        session.add(
            BiometricLog(
                employee_id=emp.employee_id,
                biometric_template_id=emp.biometric_template_id,
                timestamp=datetime.combine(punch_date, cout),
                punch_type=PunchType.CHECK_OUT,
                source=source,
            )
        )

    _sync_attendance_row_flags(session, attendance)
    session.flush()
    return attendance


def record_biometric_punch(
    session: Session,
    timestamp: Union[datetime, str],
    punch_type: Union[PunchType, str] = PunchType.AUTO,
    biometric_template_id: Optional[str] = None,
    employee_id: Optional[str] = None,
    source: str = "Live Simulator",
) -> dict[str, Any]:
    """
    Ingest a single fingerprint punch event:
      - If only 1 scan exists for the day -> Status is 'A' (Punch Missing at one time, Total = 00:00).
      - Once both InTime and OutTime exist -> Status becomes 'P' (working day) or 'WOP' (Sunday/Holiday).
    """
    parsed_ts = parse_timestamp(timestamp)
    parsed_punch = normalize_punch_type(punch_type)
    emp = _resolve_active_employee(
        session, biometric_template_id=biometric_template_id, employee_id=employee_id
    )

    punch_date = parsed_ts.date()
    punch_time = parsed_ts.time().replace(second=0, microsecond=0)

    raw_log = BiometricLog(
        employee_id=emp.employee_id,
        biometric_template_id=emp.biometric_template_id,
        timestamp=parsed_ts,
        punch_type=parsed_punch,
        source=source,
    )
    session.add(raw_log)

    attendance = session.scalar(
        select(Attendance).where(
            and_(
                Attendance.employee_id == emp.employee_id,
                Attendance.punch_date == punch_date,
            )
        )
    )

    if attendance is None:
        # Notice: Even if an employee only scans once late in the afternoon (like 17:47 on 25 F
        # in the ESSL report), a single scan sits in InTime with OutTime=None -> Status='A', Total='00:00'
        # if AUTO/CHECK_IN, or in OutTime with InTime=None -> Status='A', Total='00:00' if CHECK_OUT!
        cin = punch_time if parsed_punch in (PunchType.CHECK_IN, PunchType.AUTO) else None
        cout = punch_time if parsed_punch == PunchType.CHECK_OUT else None
        attendance = Attendance(
            employee_id=emp.employee_id,
            biometric_id=emp.biometric_template_id,
            punch_date=punch_date,
            check_in_time=cin,
            check_out_time=cout,
        )
        session.add(attendance)
    else:
        if parsed_punch == PunchType.AUTO:
            # Hardware Auto mode: earliest scan of day = InTime, latest scan of day = OutTime
            existing_times = [
                t for t in (attendance.check_in_time, attendance.check_out_time) if t is not None
            ]
            all_times = sorted(set(existing_times + [punch_time]))
            attendance.check_in_time = all_times[0]
            attendance.check_out_time = all_times[-1] if len(all_times) > 1 else None
        elif parsed_punch == PunchType.CHECK_IN:
            if attendance.check_in_time is None or punch_time < attendance.check_in_time:
                attendance.check_in_time = punch_time
        elif parsed_punch == PunchType.CHECK_OUT:
            if attendance.check_out_time is None or punch_time > attendance.check_out_time:
                attendance.check_out_time = punch_time

    _sync_attendance_row_flags(session, attendance)
    session.flush()

    return {
        "log_id": raw_log.id,
        "attendance_id": attendance.id,
        "employee_id": emp.employee_id,
        "full_name": emp.full_name,
        "punch_date": punch_date.isoformat(),
        "punch_type": parsed_punch.value,
        "punch_time": punch_time.strftime("%H:%M"),
        "in_time": attendance.check_in_time.strftime("%H:%M") if attendance.check_in_time else "",
        "out_time": attendance.check_out_time.strftime("%H:%M") if attendance.check_out_time else "",
        "total_duration": attendance.total_duration,
        "punch_missing": attendance.punch_missing,
        "status": attendance.status.value,
        "is_wop": attendance.status == AttendanceStatus.WORK_ON_OFF,
        "is_holiday_or_weekend": attendance.is_holiday_or_weekend,
        "holiday_reason": attendance.holiday_reason,
        "comp_off_status": attendance.comp_off_status.value,
    }


def ingest_biometric_csv(
    session: Session,
    csv_content: Union[str, bytes],
    source: str = "CSV Batch Upload",
) -> dict[str, Any]:
    """
    Parse and ingest biometric CSV files in EITHER format:
      Format A (Raw Event Stream): `biometric_template_id, timestamp, punch_type`
      Format B (ESSL Daily Sheet): `emp_code, punch_date, in_time, out_time`
    """
    text = csv_content.decode("utf-8-sig") if isinstance(csv_content, bytes) else csv_content
    reader = csv.DictReader(io.StringIO(text.strip()))
    if not reader.fieldnames:
        raise ValueError("Uploaded CSV is empty or missing headers.")

    headers = {h.strip().lower(): h for h in reader.fieldnames if h}
    ingested_count = 0
    wop_flagged = 0
    missing_punch_count = 0
    errors: list[str] = []

    is_daily_sheet = ("in_time" in headers or "intime" in headers) and (
        "punch_date" in headers or "date" in headers
    )
    is_event_stream = {"biometric_template_id", "timestamp"}.issubset(headers.keys()) or {
        "emp_code",
        "timestamp",
    }.issubset(headers.keys())

    if not is_daily_sheet and not is_event_stream:
        raise ValueError(
            "Unrecognized CSV columns. Supported formats:\n"
            "1) ESSL Daily Summary: emp_code, punch_date, in_time, out_time\n"
            "2) Raw Event Logs: biometric_template_id, timestamp, punch_type"
        )

    for row_idx, row in enumerate(reader, start=2):
        try:
            if is_daily_sheet:
                emp_col = headers.get("emp_code") or headers.get("employee_id") or headers.get("biometric_template_id")
                if not emp_col:
                    raise ValueError("Missing emp_code / employee_id column.")
                date_col = headers.get("punch_date") or headers.get("date")
                in_col = headers.get("in_time") or headers.get("intime")
                out_col = headers.get("out_time") or headers.get("outtime")

                emp_val = (row.get(emp_col) or "").strip()
                dt_val = (row.get(date_col) or "").strip()
                if not emp_val and not dt_val:
                    continue

                p_date = parse_date_str(dt_val)
                cin = parse_optional_time_str(row.get(in_col) if in_col else None)
                cout = parse_optional_time_str(row.get(out_col) if out_col else None)
                att = upsert_daily_biometric_times(
                    session=session,
                    punch_date=p_date,
                    in_time=cin,
                    out_time=cout,
                    biometric_template_id=emp_val,
                    source=source,
                )
                ingested_count += 1
                if att.status == AttendanceStatus.WORK_ON_OFF:
                    wop_flagged += 1
                if att.punch_missing:
                    missing_punch_count += 1
            else:
                id_col = headers.get("biometric_template_id") or headers.get("emp_code")
                bio_id = (row.get(id_col) or "").strip()
                ts_val = (row.get(headers["timestamp"]) or "").strip()
                pt_col = headers.get("punch_type")
                pt_val = (row.get(pt_col) if pt_col else "Auto") or "Auto"

                if not bio_id and not ts_val:
                    continue

                res = record_biometric_punch(
                    session=session,
                    biometric_template_id=bio_id,
                    timestamp=ts_val,
                    punch_type=pt_val,
                    source=source,
                )
                ingested_count += 1
                if res["is_wop"]:
                    wop_flagged += 1
                if res["punch_missing"]:
                    missing_punch_count += 1
        except ValueError as exc:
            errors.append(f"Row {row_idx}: {exc}")

    session.flush()
    return {
        "ingested_count": ingested_count,
        "comp_off_flagged": wop_flagged,
        "missing_punch_count": missing_punch_count,
        "errors": errors,
    }


def ingest_biometric_json(
    session: Session,
    json_payload: str,
    source: str = "JSON Webhook",
) -> dict[str, Any]:
    """Parse and ingest a JSON webhook payload from a networked biometric terminal."""
    try:
        parsed = json.loads(json_payload)
    except json.JSONDecodeError as exc:
        raise ValueError(f"Invalid JSON payload: {exc}") from exc

    records = parsed if isinstance(parsed, list) else [parsed]
    if not records:
        raise ValueError("JSON webhook payload contained 0 punch events.")

    ingested_count = 0
    wop_flagged = 0
    errors: list[str] = []

    for idx, item in enumerate(records, start=1):
        if not isinstance(item, dict):
            errors.append(f"Event #{idx}: Expected JSON object.")
            continue
        try:
            identifier = str(
                item.get("biometric_template_id") or item.get("emp_code") or ""
            ).strip()
            res = record_biometric_punch(
                session=session,
                biometric_template_id=identifier,
                timestamp=str(item.get("timestamp", "")).strip(),
                punch_type=str(item.get("punch_type", "Auto")).strip(),
                source=source,
            )
            ingested_count += 1
            if res["is_wop"]:
                wop_flagged += 1
        except ValueError as exc:
            errors.append(f"Event #{idx}: {exc}")

    session.flush()
    return {
        "ingested_count": ingested_count,
        "comp_off_flagged": wop_flagged,
        "errors": errors,
    }


# ---------------------------------------------------------------------------
# ESSL Horizontal Biometric Muster Roll Builder (26th -> 25th or 1st -> End)
# ---------------------------------------------------------------------------


def get_biometric_cycle_dates(
    year: int, month: int, cycle_mode: str = "26_to_25"
) -> tuple[date, date, list[date]]:
    """
    Generate ordered list of dates for a biometric report period:
      - `26_to_25`: 26th of previous month through 25th of `(year, month)`
                    (exact ESSL layout shown in the screenshots!)
      - `calendar`: 1st through last day of `(year, month)`
    """
    if cycle_mode == "calendar":
        start_d = date(year, month, 1)
        last_day = calendar.monthrange(year, month)[1]
        end_d = date(year, month, last_day)
    else:
        if month == 1:
            start_d = date(year - 1, 12, 26)
        else:
            start_d = date(year, month - 1, 26)
        end_d = date(year, month, 25)

    days: list[date] = []
    cur = start_d
    while cur <= end_d:
        days.append(cur)
        cur += timedelta(days=1)
    return start_d, end_d, days


def format_essl_day_header(d: date) -> str:
    """Format date header identically to ESSL output: '26 W', '27 Th', '29 St', '30 S'."""
    return f"{d.day} {ESSL_WEEKDAY_ABBR[d.weekday()]}"


def build_employee_muster_roll(
    session: Session,
    employees: list[Employee],
    cycle_dates: list[date],
    as_of_date: Optional[date] = None,
) -> list[dict[str, Any]]:
    """
    Construct the ESSL horizontal biometric grid (Status, InTime, OutTime, Total)
    and summary KPIs for each employee across `cycle_dates`.
    """
    if not cycle_dates or not employees:
        return []

    cutoff = as_of_date or date(2026, 12, 31)
    start_d, end_d = cycle_dates[0], cycle_dates[-1]
    emp_ids = [e.employee_id for e in employees]

    holidays_map: dict[date, Holiday] = {
        h.holiday_date: h
        for h in session.scalars(
            select(Holiday).where(
                and_(Holiday.holiday_date >= start_d, Holiday.holiday_date <= end_d)
            )
        ).all()
    }

    att_records = session.scalars(
        select(Attendance).where(
            and_(
                Attendance.employee_id.in_(emp_ids),
                Attendance.punch_date >= start_d,
                Attendance.punch_date <= end_d,
            )
        )
    ).all()
    att_map: dict[tuple[str, date], Attendance] = {
        (a.employee_id, a.punch_date): a for a in att_records
    }

    cards: list[dict[str, Any]] = []

    for emp in employees:
        day_cells: list[dict[str, Any]] = []
        cnt_p = 0
        cnt_hp = 0
        cnt_a = 0
        cnt_missing = 0
        cnt_wo = 0
        cnt_wop = 0
        cnt_hwop = 0
        cnt_h = 0
        total_worked_minutes = 0

        for d in cycle_dates:
            att = att_map.get((emp.employee_id, d))
            hol = holidays_map.get(d)
            is_sun = d.weekday() == 6
            is_hol = hol is not None

            if att is not None:
                in_str = att.check_in_time.strftime("%H:%M") if att.check_in_time else ""
                out_str = att.check_out_time.strftime("%H:%M") if att.check_out_time else ""
                is_missing = att.punch_missing

                if att.raw_biometric_status:
                    if is_hol:
                        if att.check_in_time and att.check_out_time and not is_missing:
                            status_code = (
                                AttendanceStatus.HALF_WORK_ON_OFF.value
                                if att.raw_biometric_status in ("½P", "WO½P")
                                else AttendanceStatus.WORK_ON_OFF.value
                            )
                            tot_str = att.total_duration
                        else:
                            status_code = AttendanceStatus.HOLIDAY.value
                            tot_str = "00:00"
                    else:
                        status_code = att.status.value
                        tot_str = att.total_duration
                else:
                    st_enum, tot_str, is_missing = evaluate_attendance_state(
                        check_in=att.check_in_time,
                        check_out=att.check_out_time,
                        is_sunday=is_sun,
                        is_admin_holiday=is_hol,
                    )
                    status_code = st_enum.value
            else:
                in_str = ""
                out_str = ""
                tot_str = "00:00"
                is_missing = False
                if d < emp.date_of_joining or d > cutoff:
                    status_code = "—"
                    tot_str = ""
                elif is_hol:
                    status_code = AttendanceStatus.HOLIDAY.value
                elif is_sun:
                    status_code = AttendanceStatus.WEEKLY_OFF.value
                else:
                    status_code = AttendanceStatus.ABSENT.value

            if status_code == "P":
                cnt_p += 1
            elif status_code == "½P":
                cnt_hp += 1
            elif status_code == "A":
                cnt_a += 1
                if is_missing:
                    cnt_missing += 1
            elif status_code == "WO":
                cnt_wo += 1
                if is_missing:
                    cnt_missing += 1
            elif status_code == "WOP":
                cnt_wop += 1
            elif status_code == "WO½P":
                cnt_hwop += 1
            elif status_code == "H":
                cnt_h += 1
                if is_missing:
                    cnt_missing += 1

            if tot_str and tot_str != "00:00" and ":" in tot_str:
                hh, mm = tot_str.split(":", 1)
                total_worked_minutes += int(hh) * 60 + int(mm)

            day_cells.append(
                {
                    "date": d,
                    "day_label": format_essl_day_header(d),
                    "status": status_code,
                    "in_time": in_str,
                    "out_time": out_str,
                    "total": tot_str,
                    "punch_missing": is_missing,
                    "holiday_name": hol.name if hol else None,
                    "comp_off_status": att.comp_off_status.value if att else "Not Applicable",
                }
            )

        tot_hrs_str = f"{total_worked_minutes // 60}:{total_worked_minutes % 60:02d}"
        cards.append(
            {
                "employee_id": emp.employee_id,
                "full_name": emp.full_name,
                "department": emp.department,
                "designation": emp.designation,
                "category": emp.category.value,
                "biometric_template_id": emp.biometric_template_id,
                "cells": day_cells,
                "summary": {
                    "P": cnt_p,
                    "HalfP": cnt_hp,
                    "A": cnt_a,
                    "PunchMissing": cnt_missing,
                    "WO": cnt_wo,
                    "WOP": cnt_wop,
                    "HalfWOP": cnt_hwop,
                    "H": cnt_h,
                    "TotalHours": tot_hrs_str,
                },
            }
        )

    return cards


def generate_sample_biometric_csv(session: Session) -> str:
    """
    Generate a ready-to-upload ESSL Daily Biometric CSV covering:
      - Normal Present shift (P)
      - Single-punch missing shift -> marked A with Total 00:00
      - Sunday work shift -> marked WOP (Comp-Off trigger)
    """
    employees = session.scalars(
        select(Employee).where(Employee.is_active.is_(True)).order_by(Employee.employee_id).limit(4)
    ).all()

    output = io.StringIO()
    writer = csv.writer(output)
    writer.writerow(["emp_code", "punch_date", "in_time", "out_time"])

    codes = [e.employee_id for e in employees] if employees else ["1208", "1198", "1200", "1209"]

    # Regular Present (P)
    writer.writerow([codes[0], "2026-12-11", "09:05", "17:45"])
    # Single Punch Missing (OutTime blank -> Status = A, Total = 00:00!)
    if len(codes) > 1:
        writer.writerow([codes[1], "2026-12-11", "08:48", ""])
    # Work on Sunday Weekly Off (2026-12-06 is Sunday -> Status = WOP, flags Comp-Off!)
    if len(codes) > 2:
        writer.writerow([codes[2], "2026-12-06", "10:15", "16:50"])
    # Work on Admin Holiday (2026-12-10 Founder's Day -> Status = WOP, flags Comp-Off!)
    if len(codes) > 3:
        writer.writerow([codes[3], "2026-12-10", "09:30", "16:20"])

    return output.getvalue()
