"""
Ashoka College — Biometric Attendance & Employee Portal
Runs strictly on real ESSL Biometric Attendance PDF exports placed in `biometric_pdfs/`
or uploaded via the Admin Console. Zero dummy employees, holidays, or leave records.

Biometric Status Annotations:
  - P     = Present (Valid InTime & OutTime)
  - ½P    = Half-Day Present
  - A     = Absent OR Single Punch Missing at one time (Total = 00:00)
  - WO    = Weekly Off (Sunday)
  - WOP   = Work on Weekly Off / Holiday (Full Comp-Off = 1.0)
  - WO½P  = Half-Day Work on Off / Holiday (Half Comp-Off = 0.5)
  - H     = Official Holiday (Marked strictly by HR/Admin ONLY)

Run with:
    streamlit run app.py
"""

from __future__ import annotations

import calendar
import html
import inspect
import math
from datetime import date
from typing import Any

import pandas as pd
import streamlit as st
from sqlalchemy import desc, func, select

from models import (
    ATTENDANCE_STATUS_LABELS,
    BASE_DIR,
    DB_PATH,
    Attendance,
    AttendanceStatus,
    CompOffApprovalStatus,
    Employee,
    EmployeeCategory,
    Holiday,
    ImportedPdfLog,
    LeaveLedger,
    LeaveRequest,
    LeaveRequestStatus,
    LeaveType,
    LedgerTransactionType,
    UserRole,
    get_session,
    init_db,
    schema_needs_upgrade,
)
from seed_data import (
    auto_sync_pdf_folder,
    initialize_from_real_pdfs,
    record_pdf_manifest_entry,
)
from services.auth_service import (
    DEFAULT_EMPLOYEE_PASSWORD,
    authenticate_user,
    change_password,
    ensure_default_accounts,
    reset_employee_password,
)
from services.biometric_service import (
    build_employee_muster_roll,
    delete_holiday_by_admin,
    get_biometric_cycle_dates,
    mark_holiday_by_admin,
)
from services.leave_engine import (
    MAX_ANNUAL_EL_ACCRUAL,
    accrue_monthly_earned_leave,
    approve_holiday_comp_off,
    approve_leave_request,
    cancel_own_leave_request,
    get_annual_el_accrued,
    get_employee_balances,
    get_pending_reserved_days,
    reject_holiday_comp_off,
    reject_leave_request,
    submit_leave_request,
    trigger_year_end_el_lapse,
    upsert_employee,
)
from services.pdf_biometric_parser import (
    commit_parsed_pdf_to_db,
    parse_essl_biometric_pdf,
)

# ---------------------------------------------------------------------------
# Page Configuration & CSS Styling
# ---------------------------------------------------------------------------

st.set_page_config(
    page_title="Ashoka College — Biometric Attendance Portal",
    page_icon="🎓",
    layout="wide",
    initial_sidebar_state="expanded",
)

_STRETCH_BTN = (
    {"width": "stretch"}
    if "width" in inspect.signature(st.button).parameters
    else {"use_container_width": True}
)
_STRETCH_DF = (
    {"width": "stretch"}
    if "width" in inspect.signature(st.dataframe).parameters
    else {"use_container_width": True}
)
_STRETCH_DL = (
    {"width": "stretch"}
    if "width" in inspect.signature(st.download_button).parameters
    else {"use_container_width": True}
)

st.markdown(
    """
    <style>
    .erp-header {
        background: linear-gradient(135deg, #0f172a 0%, #1e3a8a 100%);
        color: #ffffff;
        padding: 1.2rem 1.5rem;
        border-radius: 12px;
        margin-bottom: 1rem;
        box-shadow: 0 4px 14px rgba(15, 23, 42, 0.14);
    }
    .erp-header-emp {
        background: linear-gradient(135deg, #064e3b 0%, #0f766e 100%);
        color: #ffffff;
        padding: 1.2rem 1.5rem;
        border-radius: 12px;
        margin-bottom: 1rem;
        box-shadow: 0 4px 14px rgba(6, 78, 59, 0.14);
    }
    .erp-header h1, .erp-header-emp h1 {
        margin: 0;
        font-size: 1.55rem;
        font-weight: 700;
        color: #ffffff;
    }
    .erp-header p, .erp-header-emp p {
        margin: 0.28rem 0 0 0;
        font-size: 0.9rem;
        color: #e2e8f0;
    }
    div[data-testid="stMetric"] {
        background-color: #f8fafc;
        border: 1px solid #e2e8f0;
        padding: 0.85rem 1rem;
        border-radius: 10px;
    }
    .role-badge-admin {
        display: inline-block;
        background: #dbeafe;
        color: #1e40af;
        font-weight: 700;
        font-size: 0.78rem;
        padding: 0.2rem 0.65rem;
        border-radius: 999px;
        margin-bottom: 0.35rem;
    }
    .role-badge-emp {
        display: inline-block;
        background: #ccfbf1;
        color: #115e59;
        font-weight: 700;
        font-size: 0.78rem;
        padding: 0.2rem 0.65rem;
        border-radius: 999px;
        margin-bottom: 0.35rem;
    }

    /* --- ESSL Horizontal Biometric Muster Roll Styling --- */
    .essl-legend {
        display: flex;
        flex-wrap: wrap;
        gap: 0.6rem;
        background: #f8fafc;
        border: 1px solid #cbd5e1;
        border-radius: 8px;
        padding: 0.55rem 0.9rem;
        margin-bottom: 0.9rem;
        font-size: 0.82rem;
    }
    .essl-pill {
        padding: 0.15rem 0.5rem;
        border-radius: 5px;
        font-weight: 700;
        font-size: 0.77rem;
    }
    .essl-card {
        border: 1.5px solid #334155;
        border-radius: 6px;
        background: #ffffff;
        margin-bottom: 1.1rem;
        overflow: hidden;
    }
    .essl-card-meta {
        display: flex;
        flex-wrap: wrap;
        justify-content: space-between;
        align-items: center;
        background: #f1f5f9;
        border-bottom: 1.5px solid #334155;
        padding: 0.45rem 0.8rem;
        font-size: 0.84rem;
        color: #0f172a;
    }
    .essl-table-wrap {
        overflow-x: auto;
        width: 100%;
    }
    table.essl-grid {
        border-collapse: collapse;
        width: 100%;
        min-width: 980px;
        font-family: "Consolas", "SFMono-Regular", monospace;
        font-size: 0.75rem;
    }
    table.essl-grid th, table.essl-grid td {
        border: 1px solid #64748b;
        padding: 3px 4px;
        text-align: center;
        white-space: nowrap;
    }
    table.essl-grid th {
        background: #e2e8f0;
        color: #0f172a;
        font-weight: 700;
    }
    table.essl-grid td.row-lbl, table.essl-grid th.row-lbl {
        background: #f8fafc;
        font-weight: 700;
        text-align: left;
        padding-left: 7px;
        min-width: 62px;
        position: sticky;
        left: 0;
        z-index: 1;
    }
    .st-P    { background: #dcfce7; color: #166534; font-weight: 700; }
    .st-HP   { background: #ecfccb; color: #3f6212; font-weight: 700; }
    .st-A    { background: #fee2e2; color: #991b1b; font-weight: 700; }
    .st-AM   { background: #fef3c7; color: #b45309; font-weight: 800; border: 1.5px dashed #d97706 !important; }
    .st-WO   { background: #f1f5f9; color: #475569; font-weight: 700; }
    .st-WOP  { background: #dbeafe; color: #1d4ed8; font-weight: 800; }
    .st-HWOP { background: #e0f2fe; color: #0369a1; font-weight: 800; }
    .st-H    { background: #f3e8ff; color: #6b21a8; font-weight: 700; }
    .miss-time { background: #fffbeb; color: #b45309; font-weight: 700; }
    </style>
    """,
    unsafe_allow_html=True,
)


# ---------------------------------------------------------------------------
# Database Bootstrap & Helpers (Zero Dummy Data)
# ---------------------------------------------------------------------------


def bootstrap_database() -> None:
    """
    Initialize SQLite schema and automatically ingest any new or modified `.pdf` files
    dropped into `biometric_pdfs/` (zero-click multi-month support!).
    """
    first_boot = not DB_PATH.exists()
    needs_upgrade = schema_needs_upgrade()
    if first_boot or needs_upgrade:
        initialize_from_real_pdfs(reset_existing=True)
    else:
        newly_loaded = auto_sync_pdf_folder(force_reimport_all=False)
        if newly_loaded:
            latest = max(newly_loaded, key=lambda x: x["end_date"])
            end_d = latest["end_date"]
            st.session_state["active_cycle_ym"] = (end_d.year, end_d.month)
            files_lbl = ", ".join(
                f"{item['filename']} ({item['start_date']} → {item['end_date']})"
                for item in newly_loaded
            )
            st.session_state["flash_msg"] = (
                "success",
                f"📥 Auto-imported new biometric PDF sheet(s) from folder: {files_lbl}",
            )


def get_latest_imported_cycle_ym() -> tuple[int, int]:
    """Default the cycle selector to the latest real attendance period present in SQLite."""
    with get_session() as session:
        max_dt = session.scalar(select(func.max(Attendance.punch_date)))
    if max_dt is not None:
        return max_dt.year, max_dt.month
    today = date.today()
    return today.year, today.month


def get_effective_as_of_date() -> date:
    """Return the latest recorded biometric punch date in SQLite (or today if empty)."""
    with get_session() as session:
        max_dt = session.scalar(select(func.max(Attendance.punch_date)))
    return max_dt if max_dt is not None else date.today()


def set_flash(level: str, message: str) -> None:
    st.session_state["flash_msg"] = (level, message)


def render_flash() -> None:
    flash = st.session_state.pop("flash_msg", None)
    if not flash:
        return
    level, msg = flash
    if level == "success":
        st.success(msg)
    elif level == "warning":
        st.warning(msg)
    elif level == "error":
        st.error(msg)
    else:
        st.info(msg)


def render_annotation_legend() -> None:
    st.markdown(
        """
        <div class="essl-legend">
            <span><strong>Biometric Annotations:</strong></span>
            <span><span class="essl-pill st-P">P</span> Present</span>
            <span><span class="essl-pill st-HP">&frac12;P</span> Half-Day Present</span>
            <span><span class="essl-pill st-A">A</span> Absent</span>
            <span><span class="essl-pill st-AM">A*</span> Single Punch Missing (00:00)</span>
            <span><span class="essl-pill st-WO">WO</span> Weekly Off</span>
            <span><span class="essl-pill st-WOP">WOP</span> Work on Off (Comp-Off)</span>
            <span><span class="essl-pill st-HWOP">WO&frac12;P</span> Half Work on Off</span>
            <span><span class="essl-pill st-H">H</span> Holiday (Admin Marked)</span>
        </div>
        """,
        unsafe_allow_html=True,
    )


def _status_css_class(st_code: str, is_miss: bool) -> tuple[str, str]:
    if st_code == "A" and is_miss:
        return "st-AM", "A*"
    if st_code == "½P":
        return "st-HP", "½P"
    if st_code == "WO½P":
        return "st-HWOP", "WO½P"
    if st_code in ("P", "A", "WO", "WOP", "H"):
        return f"st-{st_code}", st_code
    return "", st_code


def render_muster_roll_cards_html(cards: list[dict[str, Any]]) -> None:
    """Render ESSL horizontal 4-row Biometric Attendance Cards (`Status / InTime / OutTime / Total`)."""
    if not cards:
        st.info("No biometric records found for the selected filter and period.")
        return

    html_parts: list[str] = []
    for card in cards:
        s = card["summary"]
        emp_code = html.escape(card["employee_id"])
        emp_name = html.escape(card["full_name"])
        dept = html.escape(card["department"])

        day_headers = []
        status_cells = []
        in_cells = []
        out_cells = []
        tot_cells = []

        for c in card["cells"]:
            d_lbl = html.escape(c["day_label"])
            st_code = c["status"]
            is_miss = c["punch_missing"]
            hol_name = c["holiday_name"]

            tooltip_bits = [c["date"].isoformat()]
            if hol_name:
                tooltip_bits.append(f"Holiday: {hol_name}")
            if is_miss:
                tooltip_bits.append("Single Punch Missing -> Marked A (00:00)")
            elif st_code in ("WOP", "WO½P"):
                tooltip_bits.append(f"Work on Off (Comp-Off: {c['comp_off_status']})")
            title_attr = html.escape(" | ".join(tooltip_bits))

            st_cls, disp_st = _status_css_class(st_code, is_miss)
            in_cls = ' class="miss-time"' if is_miss and c["in_time"] else ""
            out_cls = ' class="miss-time"' if is_miss and c["out_time"] else ""

            day_headers.append(f'<th title="{title_attr}">{d_lbl}</th>')
            status_cells.append(
                f'<td class="{st_cls}" title="{title_attr}">{html.escape(disp_st)}</td>'
            )
            in_cells.append(f"<td{in_cls}>{html.escape(c['in_time'])}</td>")
            out_cells.append(f"<td{out_cls}>{html.escape(c['out_time'])}</td>")
            tot_cells.append(f"<td>{html.escape(c['total'])}</td>")

        hp_badge = f" • <strong>½P:</strong> {s['HalfP']}" if s.get("HalfP", 0) > 0 else ""
        miss_badge = (
            f" (<strong>A*:</strong> {s['PunchMissing']})" if s["PunchMissing"] > 0 else ""
        )
        hwop_badge = (
            f" • <strong>WO½P:</strong> {s['HalfWOP']}" if s.get("HalfWOP", 0) > 0 else ""
        )
        card_html = (
            f'<div class="essl-card">'
            f'  <div class="essl-card-meta">'
            f'    <div>'
            f'      <strong>Department:</strong> {dept} &nbsp;|&nbsp; '
            f'      <strong>Emp. Code:</strong> {emp_code} &nbsp;|&nbsp; '
            f'      <strong>Emp. Name:</strong> {emp_name}'
            f'    </div>'
            f'    <div>'
            f'      <strong>P:</strong> {s["P"]}{hp_badge} &nbsp;|&nbsp; '
            f'      <strong>A:</strong> {s["A"]}{miss_badge} &nbsp;|&nbsp; '
            f'      <strong>WO:</strong> {s["WO"]} &nbsp;|&nbsp; '
            f'      <strong>WOP:</strong> {s["WOP"]}{hwop_badge} &nbsp;|&nbsp; '
            f'      <strong>H:</strong> {s["H"]} &nbsp;|&nbsp; '
            f'      <strong>Total Hrs:</strong> {s["TotalHours"]}'
            f'    </div>'
            f'  </div>'
            f'  <div class="essl-table-wrap">'
            f'    <table class="essl-grid">'
            f'      <thead><tr><th class="row-lbl">Days</th>{"".join(day_headers)}</tr></thead>'
            f'      <tbody>'
            f'        <tr><td class="row-lbl">Status</td>{"".join(status_cells)}</tr>'
            f'        <tr><td class="row-lbl">InTime</td>{"".join(in_cells)}</tr>'
            f'        <tr><td class="row-lbl">OutTime</td>{"".join(out_cells)}</tr>'
            f'        <tr><td class="row-lbl">Total</td>{"".join(tot_cells)}</tr>'
            f'      </tbody>'
            f'    </table>'
            f'  </div>'
            f'</div>'
        )
        html_parts.append(card_html)

    st.markdown("\n".join(html_parts), unsafe_allow_html=True)


def render_cycle_picker(prefix: str) -> tuple[int, int, str, date, date, list[date]]:
    """
    Cycle selector with a 1-click dropdown of all imported monthly PDFs (ordered newest first),
    plus a Custom Year/Month option for inspecting any arbitrary period.
    """
    with get_session() as session:
        imported_logs = session.scalars(
            select(ImportedPdfLog).order_by(desc(ImportedPdfLog.end_date))
        ).all()

    default_yr, default_mo = st.session_state.get("active_cycle_ym") or get_latest_imported_cycle_ym()

    if imported_logs:
        options: list[tuple[str, int | None, int | None, date | None, date | None]] = []
        seen_periods: set[tuple[date, date]] = set()
        for lg in imported_logs:
            key_pair = (lg.start_date, lg.end_date)
            if key_pair in seen_periods:
                continue
            seen_periods.add(key_pair)
            lbl = (
                f"{calendar.month_abbr[lg.end_date.month]} {lg.end_date.year} "
                f"({lg.start_date.isoformat()} → {lg.end_date.isoformat()}) — {lg.filename}"
            )
            options.append((lbl, lg.end_date.year, lg.end_date.month, lg.start_date, lg.end_date))
        options.append(("Custom Year / Month...", None, None, None, None))

        default_idx = next(
            (
                i
                for i, opt in enumerate(options)
                if opt[1] == int(default_yr) and opt[2] == int(default_mo)
            ),
            0,
        )
        p_col1, p_col2 = st.columns([2.6, 1.4])
        chosen_idx = p_col1.selectbox(
            "Select Imported Monthly Attendance Sheet",
            options=list(range(len(options))),
            index=default_idx,
            format_func=lambda i: options[i][0],
            key=f"{prefix}_imp_sel",
        )
        _, sel_yr, sel_mo, sel_start, sel_end = options[chosen_idx]
        if sel_yr is not None and sel_mo is not None and sel_start is not None and sel_end is not None:
            cycle_mode = "calendar" if sel_start.day == 1 else "26_to_25"
            start_d, end_d, cycle_days = get_biometric_cycle_dates(sel_yr, sel_mo, cycle_mode=cycle_mode)
            p_col2.info(f"📅 **Period:** `{start_d.isoformat()}` → `{end_d.isoformat()}` ({len(cycle_days)}d)")
            return sel_yr, sel_mo, cycle_mode, start_d, end_d, cycle_days

    c1, c2, c3, c4 = st.columns([0.9, 1.35, 1.25, 1.5])
    yr = int(
        c1.number_input(
            "Report Year",
            min_value=2023,
            max_value=2035,
            value=int(default_yr),
            step=1,
            key=f"{prefix}_yr",
        )
    )
    mo = int(
        c2.selectbox(
            "Report Month",
            options=list(range(1, 13)),
            index=int(default_mo) - 1,
            format_func=lambda m: f"{m:02d} - {calendar.month_name[m]}",
            key=f"{prefix}_mo",
        )
    )
    cycle_mode = c3.selectbox(
        "Cycle Boundary",
        options=["26_to_25", "calendar"],
        format_func=lambda m: (
            "26th – 25th (Biometric Cycle)" if m == "26_to_25" else "1st – End of Month"
        ),
        key=f"{prefix}_cycle_mode",
    )
    start_d, end_d, cycle_days = get_biometric_cycle_dates(yr, mo, cycle_mode=cycle_mode)
    c4.info(f"📅 **Period:** `{start_d.isoformat()}` → `{end_d.isoformat()}` ({len(cycle_days)}d)")
    return yr, mo, cycle_mode, start_d, end_d, cycle_days


bootstrap_database()
if "active_cycle_ym" not in st.session_state:
    st.session_state["active_cycle_ym"] = get_latest_imported_cycle_ym()
st.session_state.setdefault("sim_year", st.session_state["active_cycle_ym"][0])
st.session_state.setdefault("auth_user", None)
st.session_state.setdefault("digital_leave_enabled", False)


# ===========================================================================
# SIGN-IN PORTAL (Clean Production Login — No Dummy Accounts)
# ===========================================================================


def render_login_portal() -> None:
    st.markdown(
        """
        <div class="erp-header" style="text-align: center; padding: 1.6rem 1.5rem;">
            <h1>🎓 Ashoka College — Biometric Attendance &amp; Staff Portal</h1>
            <p>Sign in with your Employee Code to view your Biometric Attendance &amp; Official Holidays</p>
        </div>
        """,
        unsafe_allow_html=True,
    )

    render_flash()

    _, center_col, _ = st.columns([0.95, 1.35, 0.95])
    with center_col:
        with st.container(border=True):
            st.markdown("### 🔐 Portal Sign In")
            st.caption(
                "Employees: Enter your **Emp. Code** (from the Biometric Attendance Sheet) "
                "and your portal password (initial default: `emp123`).  \n"
                "HR / Administration: Sign in with your Admin credentials."
            )
            with st.form("erp_login_form"):
                login_identifier = st.text_input(
                    "Emp. Code / Official Email / Admin Username",
                    placeholder="Enter your Emp. Code (e.g., 1208) or admin",
                )
                login_password = st.text_input(
                    "Password",
                    type="password",
                    placeholder="Enter your password",
                )
                if st.form_submit_button("Sign In", type="primary"):
                    try:
                        with get_session() as session:
                            user_info = authenticate_user(
                                session=session,
                                identifier=login_identifier,
                                password=login_password,
                            )
                        st.session_state["auth_user"] = user_info
                        set_flash(
                            "success",
                            f"Welcome, {user_info['display_name']}!",
                        )
                        st.rerun()
                    except ValueError as exc:
                        st.error(str(exc))


# ===========================================================================
# SHARED SIDEBAR IDENTITY & PASSWORD CHANGE
# ===========================================================================


def render_sidebar_account_box(auth_user: dict[str, Any]) -> None:
    is_admin = auth_user["role"] == UserRole.ADMIN.value
    badge_cls = "role-badge-admin" if is_admin else "role-badge-emp"
    badge_lbl = "🛡️ HR / Admin Console" if is_admin else "👤 Employee Attendance Portal"

    st.sidebar.markdown(f'<div class="{badge_cls}">{badge_lbl}</div>', unsafe_allow_html=True)
    st.sidebar.markdown(f"**{auth_user['display_name']}**")
    if is_admin:
        st.sidebar.caption(f"Username: `{auth_user['username']}` • Holiday & Biometric Authority")
    else:
        st.sidebar.caption(
            f"Emp. Code: `{auth_user['employee_id']}` • Dept: `{auth_user['department']}`\n\n"
            f"{auth_user['designation']} ({auth_user['category']})"
        )

    if st.sidebar.button("🚪 Sign Out", **_STRETCH_BTN):
        st.session_state["auth_user"] = None
        set_flash("info", "Signed out successfully.")
        st.rerun()

    with st.sidebar.expander("🔑 Change My Password"):
        with st.form("change_pwd_form", clear_on_submit=True):
            curr_p = st.text_input("Current Password", type="password")
            new_p = st.text_input("New Password (min 4 chars)", type="password")
            conf_p = st.text_input("Confirm New Password", type="password")
            if st.form_submit_button("Update Password"):
                if new_p != conf_p:
                    st.error("New password and confirmation do not match.")
                else:
                    try:
                        with get_session() as session:
                            change_password(
                                session=session,
                                user_id=int(auth_user["user_id"]),
                                current_password=curr_p,
                                new_password=new_p,
                            )
                        st.success("Password updated!")
                    except ValueError as exc:
                        st.error(str(exc))


# ===========================================================================
# EMPLOYEE SELF-SERVICE PORTAL (Strictly Logged-In Employee's Real Data)
# ===========================================================================


def render_employee_portal(auth_user: dict[str, Any]) -> None:
    emp_id = str(auth_user["employee_id"])
    digital_leave_on = bool(st.session_state.get("digital_leave_enabled", False))

    with get_session() as session:
        emp = session.scalar(select(Employee).where(Employee.employee_id == emp_id))
        if emp is None or not emp.is_active:
            st.session_state["auth_user"] = None
            set_flash("error", "Your employee account is inactive. Please contact Administration.")
            st.rerun()
            return

        holidays_list = session.scalars(select(Holiday).order_by(Holiday.holiday_date)).all()
        my_attendance_all = session.scalars(
            select(Attendance)
            .where(Attendance.employee_id == emp_id)
            .order_by(desc(Attendance.punch_date))
        ).all()
        bals = get_employee_balances(session, emp_id)
        pend_el = get_pending_reserved_days(session, emp_id, LeaveType.EL)
        pend_cl = get_pending_reserved_days(session, emp_id, LeaveType.CL)
        my_requests = session.scalars(
            select(LeaveRequest)
            .where(LeaveRequest.employee_id == emp_id)
            .order_by(desc(LeaveRequest.id))
        ).all()

    with st.sidebar:
        render_sidebar_account_box(auth_user)
        st.divider()
        st.markdown("### 🪪 Employee Details")
        st.markdown(
            f"- **Emp. Code:** `{emp.employee_id}`\n"
            f"- **Department:** `{emp.department}`\n"
            f"- **Category:** `{emp.category.value}`"
        )
        st.divider()
        st.caption("Biometric Status Codes:")
        st.markdown(
            "- **`P` / `½P`** = Present / Half-Day\n"
            "- **`A`** = Absent **or** Single Punch Missing (`00:00`)\n"
            "- **`WO`** = Weekly Off (Sunday)\n"
            "- **`WOP` / `WO½P`** = Work on Off (Comp-Off)\n"
            "- **`H`** = Official Holiday *(Admin Marked)*"
        )

    st.markdown(
        f"""
        <div class="erp-header-emp">
            <h1>👋 {emp.full_name} (Emp. Code: {emp.employee_id})</h1>
            <p>Department: {emp.department} • {emp.category.value} • Personal Biometric Attendance Portal</p>
        </div>
        """,
        unsafe_allow_html=True,
    )

    render_flash()

    emp_tab1, emp_tab2, emp_tab3 = st.tabs(
        [
            "📊 My Biometric Attendance Sheet",
            "🏖️ Official Holiday Calendar",
            "📝 Leave Management (Future Digital Module)",
        ]
    )

    with emp_tab1:
        _, _, _, start_d, end_d, cycle_days = render_cycle_picker(prefix="emp_att")

        with get_session() as session:
            emp_fresh = session.scalar(select(Employee).where(Employee.employee_id == emp_id))
            my_cards = build_employee_muster_roll(
                session=session,
                employees=[emp_fresh] if emp_fresh else [],
                cycle_dates=cycle_days,
                as_of_date=get_effective_as_of_date(),
            )

        if my_cards:
            s = my_cards[0]["summary"]
            m1, m2, m3, m4, m5 = st.columns(5)
            hp_note = f" + {s['HalfP']} Half-Day (½P)" if s.get("HalfP", 0) else ""
            m1.metric("Present (P)", f"{s['P']} Days{hp_note}", f"Total Hrs: {s['TotalHours']}")
            m2.metric(
                "Absent / Missing Punch (A)",
                f"{s['A']} Days",
                f"{s['PunchMissing']} Single-Punch Missing",
                delta_color="inverse",
            )
            m3.metric("Weekly Off (WO)", f"{s['WO']} Days", "Sundays")
            wop_sub = f"+ {s['HalfWOP']} WO½P" if s.get("HalfWOP", 0) else "Comp-Off Eligible"
            m4.metric("Work on Off (WOP)", f"{s['WOP']} Days", wop_sub)
            m5.metric("Holidays (H)", f"{s['H']} Days", "Marked by Admin")

            render_annotation_legend()
            render_muster_roll_cards_html(my_cards)

            missing_days = [c for c in my_cards[0]["cells"] if c["punch_missing"]]
            if missing_days:
                miss_list_str = ", ".join(
                    f"`{c['date'].isoformat()} ({c['day_label']})`" for c in missing_days
                )
                st.warning(
                    f"⚠️ **Single Punch Missing Notice:** You have **{len(missing_days)} day(s)** "
                    f"({miss_list_str}) where either `InTime` or `OutTime` was missed on the "
                    f"biometric scanner (`Total = 00:00`, `Status = A`)."
                )

            st.markdown("##### 📋 Day-by-Day Attendance Breakdown")
            df_emp_cycle = pd.DataFrame(
                [
                    {
                        "Date": c["date"].isoformat(),
                        "Day": c["day_label"],
                        "Status": "A (Punch Missing)"
                        if (c["status"] == "A" and c["punch_missing"])
                        else c["status"],
                        "InTime": c["in_time"] or "—",
                        "OutTime": c["out_time"] or "—",
                        "Total": c["total"] or "—",
                        "Remarks / Annotation": (
                            "Punch missing at one time -> Marked A (00:00)"
                            if c["punch_missing"]
                            else (
                                f"Work on Off / Comp-Off ({c['comp_off_status']})"
                                if c["status"] in ("WOP", "WO½P")
                                else (
                                    f"Holiday: {c['holiday_name']}"
                                    if c["holiday_name"]
                                    else ATTENDANCE_STATUS_LABELS.get(c["status"], "—")
                                )
                            )
                        ),
                    }
                    for c in my_cards[0]["cells"]
                ]
            )
            st.dataframe(df_emp_cycle, **_STRETCH_DF, hide_index=True)
            st.download_button(
                "⬇️ Download My Biometric Attendance Sheet (CSV)",
                data=df_emp_cycle.to_csv(index=False),
                file_name=f"biometric_attendance_{emp.employee_id}_{start_d}_{end_d}.csv",
                mime="text/csv",
            )

    with emp_tab2:
        st.subheader("🏖️ Official Institutional Holiday Calendar")
        st.info(
            "🔒 **View Only:** Official college holidays (`H`) are marked exclusively by HR/Admin."
        )
        if holidays_list:
            st.dataframe(
                pd.DataFrame(
                    [
                        {
                            "Holiday Date": h.holiday_date.isoformat(),
                            "Day": h.holiday_date.strftime("%A"),
                            "Holiday Name": h.name,
                            "Description": h.description or "—",
                            "Marked By": h.marked_by,
                        }
                        for h in holidays_list
                    ]
                ),
                **_STRETCH_DF,
                hide_index=True,
            )
        else:
            st.info("No official holidays have been marked by HR/Admin yet.")

    with emp_tab3:
        st.subheader("📝 Leave Management & WOP Comp-Off Summary")
        total_wop_days = sum(
            1.0 if a.status == AttendanceStatus.WORK_ON_OFF else 0.5
            for a in my_attendance_all
            if a.status in (AttendanceStatus.WORK_ON_OFF, AttendanceStatus.HALF_WORK_ON_OFF)
        )
        lc1, lc2, lc3 = st.columns(3)
        lc1.metric("Biometric WOP Earned", f"{total_wop_days:.1f} Day(s)", "From WOP / WO½P Shifts")
        lc2.metric("Verified Comp-Off (CL) Balance", f"{bals['CL']:.1f} Days", "HR Verified")
        lc3.metric("Earned Leave (EL) Balance", f"{bals['EL']:.1f} Days", "+1.5/mo • Jan 1st Lapse")

        if not digital_leave_on:
            st.warning(
                "📄 **Current Leave Process — Manual Paperwork:**  \n"
                "Leave applications are currently submitted via physical paper forms at the "
                "Administrative Office. Online leave submission through this portal will be "
                "activated in Phase 2."
            )
        else:
            avail_el = round(bals["EL"] - pend_el, 2)
            avail_cl = round(bals["CL"] - pend_cl, 2)
            ap_col1, ap_col2 = st.columns([1.05, 1.25])
            with ap_col1:
                st.markdown("#### Apply for Leave Digitally")
                emp_lt = st.radio(
                    "Leave Type",
                    options=[LeaveType.EL.value, LeaveType.CL.value],
                    format_func=lambda x: (
                        f"Earned Leave (EL — {avail_el:.1f}d available)"
                        if x == "EL"
                        else f"Comp-Off against WOP (CL — {avail_cl:.1f}d available)"
                    ),
                )
                d1, d2 = st.columns(2)
                r_start = d1.date_input("Start Date", value=date.today(), key="emp_l_s")
                r_end = d2.date_input("End Date", value=date.today(), key="emp_l_e")
                r_half = st.checkbox("Half-Day (0.5d — single date)", value=False)
                r_reason = st.text_area("Reason *", placeholder="Enter reason for leave...")

                if st.button("📨 Submit Leave Application", type="primary", **_STRETCH_BTN):
                    try:
                        with get_session() as session:
                            req = submit_leave_request(
                                session=session,
                                employee_id=emp.employee_id,
                                leave_type=LeaveType(emp_lt),
                                start_date=r_start,
                                end_date=r_end,
                                reason=r_reason,
                                is_half_day=r_half,
                            )
                            rid = req.id
                        set_flash("success", f"Leave Request #{rid} submitted to HR!")
                        st.rerun()
                    except Exception as exc:
                        st.error(str(exc))

            with ap_col2:
                st.markdown("#### My Leave Applications")
                for pr in [r for r in my_requests if r.status == LeaveRequestStatus.PENDING]:
                    with st.container(border=True):
                        c_a, c_b = st.columns([2.5, 1.0])
                        c_a.markdown(
                            f"**Req #{pr.id}** • `{pr.leave_type.value}` • "
                            f"`{pr.start_date}` → `{pr.end_date}` (**{pr.num_days:.1f}d**)"
                        )
                        if c_b.button("Withdraw", key=f"wd_{pr.id}", **_STRETCH_BTN):
                            with get_session() as session:
                                cancel_own_leave_request(session, pr.id, emp.employee_id)
                            set_flash("info", f"Withdrew Request #{pr.id}.")
                            st.rerun()

                if my_requests:
                    st.dataframe(
                        pd.DataFrame(
                            [
                                {
                                    "Req #": r.id,
                                    "Type": r.leave_type.value,
                                    "From": r.start_date.isoformat(),
                                    "To": r.end_date.isoformat(),
                                    "Days": r.num_days,
                                    "Status": r.status.value,
                                    "HR Remarks": r.admin_remarks or "—",
                                }
                                for r in my_requests
                            ]
                        ),
                        **_STRETCH_DF,
                        hide_index=True,
                    )


# ===========================================================================
# HR / ADMIN CONSOLE (Real Biometric Sheet, Month-End PDF Sync, Admin Holidays)
# ===========================================================================


def render_admin_portal(auth_user: dict[str, Any]) -> None:
    with st.sidebar:
        render_sidebar_account_box(auth_user)
        st.divider()
        st.markdown("## ⚙️ System Controls")

        if st.button("🔄 Sync `biometric_pdfs/` Folder", **_STRETCH_BTN):
            reimported = auto_sync_pdf_folder(force_reimport_all=True)
            if not reimported:
                set_flash("warning", "No PDF files found in `biometric_pdfs/`.")
            else:
                latest_item = max(reimported, key=lambda x: x["end_date"])
                st.session_state["active_cycle_ym"] = (
                    latest_item["end_date"].year,
                    latest_item["end_date"].month,
                )
                set_flash(
                    "success",
                    f"Synchronized {len(reimported)} PDF file(s) from `biometric_pdfs/`.",
                )
            st.rerun()

        st.divider()
        digital_toggle = st.toggle(
            "🚀 Enable Phase-2 Online Leave Module",
            value=bool(st.session_state.get("digital_leave_enabled", False)),
            help="OFF = Current mode (Attendance + Admin Holidays live; Leave via manual paperwork). "
                 "ON = Unlock online Leave Applications & EL Accruals.",
        )
        st.session_state["digital_leave_enabled"] = digital_toggle

        if digital_toggle:
            st.markdown("### 📅 Phase-2 Leave Controls")
            sb_year = int(
                st.number_input(
                    "Leave Calendar Year",
                    min_value=2024,
                    max_value=2035,
                    value=int(st.session_state["sim_year"]),
                    step=1,
                )
            )
            st.session_state["sim_year"] = sb_year
            sb_month = st.selectbox(
                "Month",
                options=list(range(1, 13)),
                format_func=lambda m: f"{m:02d} - {calendar.month_name[m]}",
            )
            if st.button("➕ Run Monthly EL Accrual (+1.5)", **_STRETCH_BTN):
                with get_session() as session:
                    res = accrue_monthly_earned_leave(session, sb_year, int(sb_month))
                set_flash("success", f"{res['month_label']}: Credited {res['credited_count']} staff.")
                st.rerun()

            next_yr = sb_year + 1
            if st.button(f"🚨 Run Jan 1st ({next_yr}) EL Lapse", **_STRETCH_BTN):
                with get_session() as session:
                    lr = trigger_year_end_el_lapse(session, new_year=next_yr)
                st.session_state["sim_year"] = next_yr
                set_flash(
                    "warning",
                    f"Jan 1, {next_yr}: {lr['total_lapsed_days']:.1f} unused EL days lapsed to 0.0.",
                )
                st.rerun()

    st.markdown(
        """
        <div class="erp-header">
            <h1>🎓 Ashoka College — HR &amp; Biometric Attendance Console</h1>
            <p>Official ESSL Biometric Attendance Sheet • Month-End PDF Reader • Admin-Only Holiday Management</p>
        </div>
        """,
        unsafe_allow_html=True,
    )

    render_flash()

    with get_session() as session:
        all_emps = session.scalars(select(Employee).order_by(Employee.employee_id)).all()
        active_emps = [e for e in all_emps if e.is_active]
        teaching_cnt = sum(1 for e in active_emps if e.category == EmployeeCategory.TEACHING)
        non_teaching_cnt = sum(
            1 for e in active_emps if e.category == EmployeeCategory.NON_TEACHING
        )
        depts_count = len({e.department for e in active_emps})
        holidays_cnt = session.scalar(select(func.count(Holiday.id))) or 0
        wop_pending_cnt = (
            session.scalar(
                select(func.count(Attendance.id)).where(
                    Attendance.status.in_(
                        [AttendanceStatus.WORK_ON_OFF, AttendanceStatus.HALF_WORK_ON_OFF]
                    ),
                    Attendance.comp_off_status == CompOffApprovalStatus.PENDING,
                )
            )
            or 0
        )
        missing_punch_cnt = (
            session.scalar(
                select(func.count(Attendance.id)).where(Attendance.punch_missing.is_(True))
            )
            or 0
        )

    k1, k2, k3, k4 = st.columns(4)
    k1.metric(
        "Active College Staff",
        f"{len(active_emps)} Staff",
        f"{depts_count} Depts ({teaching_cnt} Teaching • {non_teaching_cnt} Non-Teaching)",
    )
    k2.metric(
        "Single-Punch Missing ('A*')",
        f"{missing_punch_cnt} Shifts",
        "Auto-marked 'A' (00:00)",
        delta_color="inverse",
    )
    k3.metric(
        "WOP / WO½P Shifts Recorded",
        f"{wop_pending_cnt} Pending Review",
        "Work on Weekly Off / Holiday",
    )
    k4.metric(
        "Admin-Marked Holidays (H)",
        f"{holidays_cnt} Dates",
        "Admin Exclusive Control",
    )

    tab_muster, tab_pdf_upload, tab_holidays, tab_wop, tab_staff, tab_leave_roadmap = st.tabs(
        [
            "📊 Biometric Attendance Sheet",
            "📄 Month-End PDF Upload",
            "🏖️ Mark Holidays (Admin Only)",
            "🏅 WOP Comp-Off Queue",
            "👥 Staff Directory & Logins",
            "📝 Leave System (Future / Phase-2)",
        ]
    )

    # -----------------------------------------------------------------------
    # ADMIN TAB 1: ESSL HORIZONTAL BIOMETRIC MUSTER ROLL (WITH PAGINATION)
    # -----------------------------------------------------------------------
    with tab_muster:
        st.subheader("Institutional Biometric Attendance Sheet (ESSL Muster Roll View)")

        _, _, _, start_d, end_d, cycle_days = render_cycle_picker(prefix="adm_muster")

        depts = sorted({e.department for e in all_emps})
        fc1, fc2, fc3, fc4 = st.columns([1.3, 1.1, 1.3, 1.5])
        m_dept = fc1.selectbox("Department", options=["All Departments"] + depts)
        m_cat = fc2.selectbox(
            "Category",
            options=["All", EmployeeCategory.TEACHING.value, EmployeeCategory.NON_TEACHING.value],
        )
        m_special = fc3.selectbox(
            "Attendance Filter",
            options=[
                "All Staff",
                "Active Punches Only (P > 0)",
                "Has Work on Off (WOP / WO½P)",
                "Has Single-Punch Missing (A*)",
            ],
        )
        m_search = fc4.text_input(
            "Search Emp. Code or Name",
            placeholder="e.g., 1208, 1849, Ramesh Naik...",
        )

        q = m_search.strip().lower()
        target_emps = [
            e
            for e in active_emps
            if (m_dept == "All Departments" or e.department == m_dept)
            and (m_cat == "All" or e.category.value == m_cat)
            and (not q or q in e.employee_id.lower() or q in e.full_name.lower())
        ]

        with get_session() as session:
            emp_ids_ordered = [e.employee_id for e in target_emps]
            db_emps = (
                session.scalars(
                    select(Employee)
                    .where(Employee.employee_id.in_(emp_ids_ordered))
                    .order_by(Employee.department, Employee.employee_id)
                ).all()
                if emp_ids_ordered
                else []
            )
            all_cards = build_employee_muster_roll(
                session=session,
                employees=db_emps,
                cycle_dates=cycle_days,
                as_of_date=get_effective_as_of_date(),
            )

        if m_special == "Active Punches Only (P > 0)":
            all_cards = [
                c
                for c in all_cards
                if (c["summary"]["P"] + c["summary"].get("HalfP", 0) + c["summary"]["WOP"]) > 0
            ]
        elif m_special == "Has Work on Off (WOP / WO½P)":
            all_cards = [
                c
                for c in all_cards
                if (c["summary"]["WOP"] + c["summary"].get("HalfWOP", 0)) > 0
            ]
        elif m_special == "Has Single-Punch Missing (A*)":
            all_cards = [c for c in all_cards if c["summary"]["PunchMissing"] > 0]

        render_annotation_legend()

        # Paginate HTML cards cleanly so 300+ staff render instantaneously
        page_size = 25
        total_cards = len(all_cards)
        total_pages = max(1, math.ceil(total_cards / page_size))

        pg_c1, pg_c2, pg_c3 = st.columns([1.8, 1.2, 2.0])
        pg_c1.caption(f"Showing **{total_cards}** matching staff across selected filters.")
        if total_pages > 1:
            curr_pg = int(
                pg_c2.number_input(
                    f"Page (1 – {total_pages})",
                    min_value=1,
                    max_value=total_pages,
                    value=1,
                    step=1,
                )
            )
        else:
            curr_pg = 1

        summary_export_rows = [
            {
                "Department": c["department"],
                "Emp. Code": c["employee_id"],
                "Emp. Name": c["full_name"],
                "Category": c["category"],
                "Present (P)": c["summary"]["P"],
                "Half-Day (½P)": c["summary"].get("HalfP", 0),
                "Absent (A)": c["summary"]["A"],
                "Single-Punch Missing (A*)": c["summary"]["PunchMissing"],
                "Weekly Off (WO)": c["summary"]["WO"],
                "Work on Off (WOP)": c["summary"]["WOP"],
                "Half WOP (WO½P)": c["summary"].get("HalfWOP", 0),
                "Holiday (H)": c["summary"]["H"],
                "Total Worked Hours": c["summary"]["TotalHours"],
            }
            for c in all_cards
        ]
        if summary_export_rows:
            df_sum_all = pd.DataFrame(summary_export_rows)
            pg_c3.download_button(
                f"⬇️ Export All {total_cards} Matching Staff Summary (CSV)",
                data=df_sum_all.to_csv(index=False),
                file_name=f"ashoka_biometric_summary_{start_d}_{end_d}.csv",
                mime="text/csv",
                **_STRETCH_DL,
            )

        start_idx = (curr_pg - 1) * page_size
        render_muster_roll_cards_html(all_cards[start_idx : start_idx + page_size])

        if summary_export_rows:
            with st.expander("📋 View Full Tabular Summary Table"):
                st.dataframe(df_sum_all, **_STRETCH_DF, hide_index=True)

    # -----------------------------------------------------------------------
    # ADMIN TAB 2: MONTH-END BIOMETRIC PDF UPLOAD & FOLDER READER
    # -----------------------------------------------------------------------
    with tab_pdf_upload:
        pdf_inbox_dir = BASE_DIR / "biometric_pdfs"
        pdf_inbox_dir.mkdir(parents=True, exist_ok=True)
        folder_pdfs = sorted(
            pdf_inbox_dir.glob("*.pdf"), key=lambda p: p.stat().st_mtime, reverse=True
        )

        st.subheader("📄 Month-End Biometric PDF Sheet Reader & Publisher")
        st.markdown(
            "Import your complete multi-page **ESSL Monthly Status Report PDF** either by "
            f"**placing the `.pdf` in `{pdf_inbox_dir}`** or **uploading directly from your computer**."
        )

        selected_pdf_bytes: bytes | None = None
        selected_pdf_name: str = ""

        with st.container(border=True):
            src_mode = st.radio(
                "Select PDF Input Method",
                options=[
                    "Select from `biometric_pdfs/` Folder",
                    "Upload from Computer (Browser)",
                ],
                horizontal=True,
            )
            fb1, fb2, fb3 = st.columns([1.0, 1.3, 1.7])
            fb_yr = int(
                fb1.number_input(
                    "Fallback Year",
                    min_value=2023,
                    max_value=2035,
                    value=2026,
                    step=1,
                )
            )
            fb_mo = int(
                fb2.selectbox(
                    "Fallback Month",
                    options=list(range(1, 13)),
                    index=8,
                    format_func=lambda m: f"{m:02d} - {calendar.month_name[m]}",
                )
            )
            auto_onboard_pdf = fb3.checkbox(
                "Auto-onboard new `Emp. Code` staff & activate Employee Login (`emp123`)",
                value=True,
            )

            if src_mode == "Select from `biometric_pdfs/` Folder":
                if not folder_pdfs:
                    st.info(f"No `.pdf` files currently in `{pdf_inbox_dir}`.")
                else:
                    chosen_path = st.selectbox(
                        "Available PDF Files in `biometric_pdfs/`",
                        options=folder_pdfs,
                        format_func=lambda p: f"{p.name} ({p.stat().st_size // 1024:,} KB)",
                    )
                    if st.button("🔍 Parse & Preview Selected PDF", type="primary"):
                        st.session_state["preview_pdf_path"] = str(chosen_path)
                    if st.session_state.get("preview_pdf_path") == str(chosen_path):
                        selected_pdf_bytes = chosen_path.read_bytes()
                        selected_pdf_name = chosen_path.name
            else:
                uploaded_pdf = st.file_uploader(
                    "Browse or Drag-and-Drop ESSL Biometric PDF",
                    type=["pdf"],
                    key="month_end_pdf_uploader",
                )
                if uploaded_pdf is not None:
                    selected_pdf_bytes = uploaded_pdf.getvalue()
                    selected_pdf_name = uploaded_pdf.name

        if selected_pdf_bytes is not None:
            st.divider()
            try:
                with st.spinner(f"Reading all pages of {selected_pdf_name}..."):
                    parsed_data = parse_essl_biometric_pdf(
                        pdf_bytes=selected_pdf_bytes,
                        fallback_year=fb_yr,
                        fallback_month=fb_mo,
                    )
                existing_codes = {e.employee_id for e in all_emps}
                extracted_emps = parsed_data["employees"]
                new_codes_cnt = sum(
                    1 for item in extracted_emps if item["emp_code"] not in existing_codes
                )

                st.markdown(f"#### Extracted PDF Preview — `{selected_pdf_name}`")
                pk1, pk2, pk3, pk4 = st.columns(4)
                pk1.metric("PDF Pages Read", f"{parsed_data['page_count']} Pages")
                pk2.metric(
                    "Detected Report Period",
                    f"{parsed_data['start_date']} → {parsed_data['end_date']}",
                    f"{len(parsed_data['cycle_dates'])} Days",
                )
                pk3.metric("Employees Extracted", f"{len(extracted_emps)} Staff")
                pk4.metric(
                    "New Staff Codes",
                    f"{new_codes_cnt} New",
                    "Will auto-onboard" if auto_onboard_pdf else "Will skip unknown",
                )

                preview_rows = [
                    {
                        "Page": item["page"],
                        "Department": item["department"],
                        "Emp. Code": item["emp_code"],
                        "Emp. Name": item["emp_name"],
                        "P": item["pdf_summary"]["P"],
                        "½P": item["pdf_summary"].get("HalfP", 0),
                        "A": item["pdf_summary"]["A"],
                        "Single-Punch A*": item["pdf_summary"]["PunchMissing"],
                        "WO": item["pdf_summary"]["WO"],
                        "WOP": item["pdf_summary"]["WOP"],
                        "WO½P": item["pdf_summary"].get("HalfWOP", 0),
                        "Directory Status": (
                            "✅ Existing"
                            if item["emp_code"] in existing_codes
                            else ("🆕 New (Will Onboard)" if auto_onboard_pdf else "⚠️ Skip")
                        ),
                    }
                    for item in extracted_emps
                ]
                st.dataframe(pd.DataFrame(preview_rows), **_STRETCH_DF, hide_index=True)

                if st.button(
                    f"✅ Confirm & Publish Month-End Attendance ({len(extracted_emps)} Staff) to Portal",
                    type="primary",
                    **_STRETCH_BTN,
                ):
                    archive_path = pdf_inbox_dir / selected_pdf_name
                    archive_path.write_bytes(selected_pdf_bytes)
                    st_stat = archive_path.stat()

                    with st.spinner("Saving attendance records to database..."):
                        with get_session() as session:
                            commit_summary = commit_parsed_pdf_to_db(
                                session=session,
                                parsed_pdf=parsed_data,
                                auto_create_missing_employees=auto_onboard_pdf,
                                source_label=f"Biometric PDF ({selected_pdf_name})",
                            )
                            record_pdf_manifest_entry(
                                session=session,
                                filename=selected_pdf_name,
                                file_size=st_stat.st_size,
                                file_mtime_ns=st_stat.st_mtime_ns,
                                page_count=parsed_data["page_count"],
                                start_date=parsed_data["start_date"],
                                end_date=parsed_data["end_date"],
                                employees_synced=commit_summary["total_employees_synced"],
                            )
                    end_dt_obj: date = parsed_data["end_date"]
                    st.session_state["active_cycle_ym"] = (end_dt_obj.year, end_dt_obj.month)
                    set_flash(
                        "success",
                        f"Published `{selected_pdf_name}` ({commit_summary['start_date']} to "
                        f"{commit_summary['end_date']}): {commit_summary['total_employees_synced']} "
                        f"staff synced ({commit_summary['new_employees_created']} newly onboarded), "
                        f"{commit_summary['wop_flagged']} WOP/WO½P shifts recorded, "
                        f"{commit_summary['missing_punches_logged']} single-punch missing shifts marked 'A'.",
                    )
                    st.rerun()
            except Exception as exc:
                st.error(f"PDF Parsing Error: {exc}")

        st.divider()
        st.markdown("#### 📚 Imported Monthly PDF Sheets History")
        with get_session() as session:
            pdf_history = session.scalars(
                select(ImportedPdfLog).order_by(desc(ImportedPdfLog.end_date))
            ).all()
        if pdf_history:
            st.dataframe(
                pd.DataFrame(
                    [
                        {
                            "PDF Filename": h.filename,
                            "Cycle Start": h.start_date.isoformat(),
                            "Cycle End": h.end_date.isoformat(),
                            "Pages": h.page_count,
                            "Employees Synced": h.employees_synced,
                            "File Size": f"{h.file_size // 1024:,} KB",
                            "Last Imported (UTC)": h.imported_at.strftime("%Y-%m-%d %H:%M:%S"),
                        }
                        for h in pdf_history
                    ]
                ),
                **_STRETCH_DF,
                hide_index=True,
            )
        else:
            st.caption("No monthly PDF sheets recorded yet.")

    # -----------------------------------------------------------------------
    # ADMIN TAB 3: MARK HOLIDAYS (STRICTLY ADMIN ONLY)
    # -----------------------------------------------------------------------
    with tab_holidays:
        st.subheader("🏖️ Institutional Holiday Management (HR / Admin Exclusive)")
        st.caption(
            "Only HR/Admin can mark or remove official holidays. Marking a date as a Holiday "
            "automatically displays **`H`** on the Biometric Attendance Sheet, and upgrades any "
            "employee who worked both punches on that date to **`WOP` / `WO½P`**."
        )

        default_hol_dt = get_effective_as_of_date()
        h_col1, h_col2 = st.columns([1.05, 1.35])
        with h_col1:
            with st.container(border=True):
                st.markdown("#### ➕ Mark Official College Holiday")
                with st.form("admin_mark_holiday_form", clear_on_submit=True):
                    hd1, hd2 = st.columns(2)
                    h_start = hd1.date_input("Start Date *", value=default_hol_dt)
                    h_end = hd2.date_input("End Date *", value=default_hol_dt)
                    h_title = st.text_input(
                        "Holiday Name *", placeholder="e.g., Ganesh Chaturthi / Dussehra"
                    )
                    h_desc = st.text_input(
                        "Circular / Remarks",
                        value="Official College Holiday",
                    )
                    if st.form_submit_button("🏖️ Mark Official Holiday(s)", type="primary"):
                        try:
                            with get_session() as session:
                                created_hols = mark_holiday_by_admin(
                                    session=session,
                                    actor_role=auth_user["role"],
                                    start_date=h_start,
                                    end_date=h_end,
                                    name=h_title,
                                    description=h_desc,
                                    marked_by=auth_user["username"],
                                )
                                n_days = len(created_hols)
                            set_flash(
                                "success",
                                f"Marked {n_days} holiday date(s) for '{h_title.strip()}'. "
                                f"Attendance sheet updated automatically!",
                            )
                            st.rerun()
                        except Exception as exc:
                            st.error(str(exc))

        with h_col2:
            st.markdown("#### 📅 Published Official Holidays")
            with get_session() as session:
                all_holidays = session.scalars(
                    select(Holiday).order_by(Holiday.holiday_date)
                ).all()

            if not all_holidays:
                st.info("No official holidays marked yet. Use the form on the left to mark college holidays.")
            else:
                for hol in all_holidays:
                    with st.container(border=True):
                        hc_a, hc_b = st.columns([3.0, 1.0])
                        hc_a.markdown(
                            f"**{hol.holiday_date.isoformat()} ({hol.holiday_date.strftime('%A')})** — "
                            f"**{hol.name}**  \n"
                            f"<span style='font-size:0.82rem;color:#475569;'>"
                            f"{hol.description or ''} • Marked by `{hol.marked_by}`</span>",
                            unsafe_allow_html=True,
                        )
                        if hc_b.button("🗑️ Remove", key=f"del_hol_{hol.id}", **_STRETCH_BTN):
                            try:
                                with get_session() as session:
                                    removed_dt = delete_holiday_by_admin(
                                        session=session,
                                        actor_role=auth_user["role"],
                                        holiday_id=hol.id,
                                    )
                                set_flash("info", f"Removed holiday on {removed_dt.isoformat()}.")
                                st.rerun()
                            except Exception as exc:
                                st.error(str(exc))

    # -----------------------------------------------------------------------
    # ADMIN TAB 4: WOP / WO½P COMP-OFF VERIFICATION QUEUE
    # -----------------------------------------------------------------------
    with tab_wop:
        st.subheader("🏅 Work on Off (`WOP` / `WO½P`) — Comp-Off Verification Queue")
        with get_session() as session:
            pending_wop = session.scalars(
                select(Attendance)
                .where(
                    Attendance.status.in_(
                        [AttendanceStatus.WORK_ON_OFF, AttendanceStatus.HALF_WORK_ON_OFF]
                    ),
                    Attendance.comp_off_status == CompOffApprovalStatus.PENDING,
                )
                .order_by(desc(Attendance.punch_date), Attendance.employee_id)
            ).all()
            emp_map = {e.employee_id: e for e in all_emps}

        if not pending_wop:
            st.success("✅ All WOP / WO½P shifts have been reviewed.")
        else:
            st.caption(f"Total pending WOP / WO½P shifts from real biometric data: **{len(pending_wop)}**")
            wop_df = pd.DataFrame(
                [
                    {
                        "Att ID": a.id,
                        "Date": a.punch_date.isoformat(),
                        "Emp. Code": a.employee_id,
                        "Emp. Name": emp_map[a.employee_id].full_name if a.employee_id in emp_map else a.employee_id,
                        "Department": emp_map[a.employee_id].department if a.employee_id in emp_map else "—",
                        "Status": a.status.value,
                        "InTime": a.check_in_time.strftime("%H:%M") if a.check_in_time else "—",
                        "OutTime": a.check_out_time.strftime("%H:%M") if a.check_out_time else "—",
                        "Total": a.total_duration,
                        "Comp-Off Credit": "+0.5 CL" if a.status == AttendanceStatus.HALF_WORK_ON_OFF else "+1.0 CL",
                    }
                    for a in pending_wop
                ]
            )
            st.dataframe(wop_df, **_STRETCH_DF, hide_index=True)

            st.markdown("##### Quick Verify / Reject WOP Shift")
            wc1, wc2, wc3 = st.columns([2.5, 1.2, 1.2])
            sel_att = wc1.selectbox(
                "Select WOP Shift",
                options=pending_wop,
                format_func=lambda a: (
                    f"{a.punch_date} | Emp {a.employee_id} "
                    f"({emp_map[a.employee_id].full_name if a.employee_id in emp_map else ''}) "
                    f"| {a.status.value} ({a.total_duration})"
                ),
            )
            wc2.write("")
            wc3.write("")
            if wc2.button("✅ Approve Comp-Off", type="primary", **_STRETCH_BTN):
                with get_session() as session:
                    led = approve_holiday_comp_off(session, sel_att.id)
                    amt = led.amount
                set_flash("success", f"Approved +{amt:.1f} CL Comp-Off for Emp {sel_att.employee_id}!")
                st.rerun()
            if wc3.button("✖️ Reject", **_STRETCH_BTN):
                with get_session() as session:
                    reject_holiday_comp_off(session, sel_att.id)
                set_flash("info", f"Rejected WOP claim for Emp {sel_att.employee_id}.")
                st.rerun()

    # -----------------------------------------------------------------------
    # ADMIN TAB 5: STAFF DIRECTORY & LOGINS
    # -----------------------------------------------------------------------
    with tab_staff:
        st.subheader(f"Staff Directory ({len(all_emps)} Employees Imported from Biometric Sheet)")

        depts_dir = sorted({e.department for e in all_emps})
        sd1, sd2, sd3 = st.columns([1.3, 1.2, 1.8])
        d_dept = sd1.selectbox("Filter Dept", options=["All Departments"] + depts_dir)
        d_cat = sd2.selectbox(
            "Filter Category",
            options=["All", EmployeeCategory.TEACHING.value, EmployeeCategory.NON_TEACHING.value],
            key="dir_cat_f",
        )
        d_q = sd3.text_input("Search Staff", placeholder="Search Emp. Code or Name...")

        dq_low = d_q.strip().lower()
        dir_filtered = [
            e
            for e in all_emps
            if (d_dept == "All Departments" or e.department == d_dept)
            and (d_cat == "All" or e.category.value == d_cat)
            and (not dq_low or dq_low in e.employee_id.lower() or dq_low in e.full_name.lower())
        ]

        if dir_filtered:
            st.dataframe(
                pd.DataFrame(
                    [
                        {
                            "Emp. Code (Login ID)": e.employee_id,
                            "Emp. Name": e.full_name,
                            "Department": e.department,
                            "Category": e.category.value,
                            "Designation": e.designation,
                            "Email": e.email,
                            "Status": "Active" if e.is_active else "Inactive",
                        }
                        for e in dir_filtered
                    ]
                ),
                **_STRETCH_DF,
                hide_index=True,
            )

        st.divider()
        st_c1, st_c2 = st.columns(2)
        all_dept_opts = sorted(set(depts_dir) | {"A.O", "CSE", "ECE", "EEE", "H & S", "MBA", "MCA", "CE"})

        with st_c1:
            st.markdown("#### ➕ Add Staff Manually")
            with st.form("add_emp_form", clear_on_submit=True):
                a1, a2 = st.columns(2)
                n_code = a1.text_input("Emp. Code *")
                n_bio = a2.text_input("Biometric ID *", placeholder="e.g., BIO-2001")
                n_name = st.text_input("Emp. Name *")
                n_mail = st.text_input("Official Email *")
                a3, a4 = st.columns(2)
                n_cat = a3.selectbox(
                    "Category *",
                    options=[EmployeeCategory.TEACHING.value, EmployeeCategory.NON_TEACHING.value],
                )
                n_dept = a4.selectbox("Department *", options=all_dept_opts)
                a5, a6 = st.columns(2)
                n_desig = a5.text_input("Designation *", value="Faculty")
                n_doj = a6.date_input("Date of Joining *", value=date(2026, 8, 26))
                n_pwd = st.text_input("Initial Login Password *", value=DEFAULT_EMPLOYEE_PASSWORD)

                if st.form_submit_button("Add Staff & Provision Login", type="primary"):
                    try:
                        with get_session() as session:
                            upsert_employee(
                                session=session,
                                employee_id=n_code,
                                full_name=n_name,
                                email=n_mail,
                                department=n_dept,
                                designation=n_desig,
                                category=EmployeeCategory(n_cat),
                                biometric_template_id=n_bio or f"BIO-{n_code.strip()}",
                                date_of_joining=n_doj,
                                is_active=True,
                                login_password=n_pwd,
                            )
                        set_flash("success", f"Added Emp. Code {n_code} ({n_name}).")
                        st.rerun()
                    except Exception as exc:
                        st.error(str(exc))

        with st_c2:
            st.markdown("#### ✏️ Edit Staff / Deactivate / Reset Password")
            if all_emps:
                sel_code = st.selectbox(
                    "Select Staff Member",
                    options=[e.employee_id for e in all_emps],
                    format_func=lambda c: next(
                        f"{e.employee_id} — {e.full_name} ({e.department})"
                        for e in all_emps
                        if e.employee_id == c
                    ),
                )
                t_emp = next(e for e in all_emps if e.employee_id == sel_code)
                with st.form("edit_emp_form"):
                    e1, e2 = st.columns(2)
                    u_code = e1.text_input("Emp. Code *", value=t_emp.employee_id)
                    u_bio = e2.text_input("Biometric ID *", value=t_emp.biometric_template_id)
                    u_name = st.text_input("Emp. Name *", value=t_emp.full_name)
                    u_mail = st.text_input("Email *", value=t_emp.email)
                    e3, e4 = st.columns(2)
                    u_cat = e3.selectbox(
                        "Category *",
                        options=[EmployeeCategory.TEACHING.value, EmployeeCategory.NON_TEACHING.value],
                        index=0 if t_emp.category == EmployeeCategory.TEACHING else 1,
                    )
                    u_dept = e4.selectbox(
                        "Department *",
                        options=all_dept_opts,
                        index=all_dept_opts.index(t_emp.department)
                        if t_emp.department in all_dept_opts
                        else 0,
                    )
                    e5, e6 = st.columns(2)
                    u_desig = e5.text_input("Designation *", value=t_emp.designation)
                    u_doj = e6.date_input("Date of Joining *", value=t_emp.date_of_joining)
                    u_pwd = st.text_input("Reset Password (leave blank to keep current)")
                    u_act = st.checkbox("Active Employee", value=t_emp.is_active)

                    if st.form_submit_button("Save Changes"):
                        try:
                            with get_session() as session:
                                upsert_employee(
                                    session=session,
                                    existing_db_id=t_emp.id,
                                    employee_id=u_code,
                                    full_name=u_name,
                                    email=u_mail,
                                    department=u_dept,
                                    designation=u_desig,
                                    category=EmployeeCategory(u_cat),
                                    biometric_template_id=u_bio,
                                    date_of_joining=u_doj,
                                    is_active=u_act,
                                    login_password=u_pwd if u_pwd.strip() else None,
                                )
                                if u_pwd.strip():
                                    reset_employee_password(session, u_code, u_pwd.strip())
                            set_flash("success", f"Updated Emp. Code {u_code}.")
                            st.rerun()
                        except Exception as exc:
                            st.error(str(exc))

    # -----------------------------------------------------------------------
    # ADMIN TAB 6: FUTURE LEAVE SYSTEM (PAPERWORK -> PHASE 2)
    # -----------------------------------------------------------------------
    with tab_leave_roadmap:
        st.subheader("📝 Leave Management System (Future Digital Rollout)")
        if not st.session_state["digital_leave_enabled"]:
            st.info(
                "📌 **Current Live Operations:**  \n"
                "- **Biometric Attendance & Employee Login:** Active on real month-end PDF data.  \n"
                "- **Official Holidays (`H`):** Marked exclusively by HR/Admin.  \n"
                "- **Leave Applications:** Currently processed via manual HR paper forms. "
                "Toggle **'🚀 Enable Phase-2 Online Leave Module'** in the left sidebar when ready "
                "to activate digital leave applications."
            )
        else:
            with get_session() as session:
                reqs = session.scalars(select(LeaveRequest).order_by(desc(LeaveRequest.id))).all()
                ledgers = session.scalars(
                    select(LeaveLedger).order_by(desc(LeaveLedger.id)).limit(50)
                ).all()
                emp_d = {e.employee_id: e for e in all_emps}

            pend_reqs = [r for r in reqs if r.status == LeaveRequestStatus.PENDING]
            st.markdown("##### Pending Online Leave Applications")
            if not pend_reqs:
                st.caption("No pending online leave applications.")
            else:
                for r in pend_reqs:
                    ename = emp_d[r.employee_id].full_name if r.employee_id in emp_d else r.employee_id
                    with st.container(border=True):
                        rc1, rc2, rc3 = st.columns([2.8, 1.2, 1.2])
                        rc1.markdown(
                            f"**Req #{r.id}** • **{r.employee_id} ({ename})** • `{r.leave_type.value}`  \n"
                            f"`{r.start_date}` → `{r.end_date}` (**{r.num_days:.1f}d**) — *{r.reason}*"
                        )
                        if rc2.button("✅ Approve", key=f"ap_l_{r.id}", type="primary", **_STRETCH_BTN):
                            try:
                                with get_session() as session:
                                    approve_leave_request(session, r.id)
                                set_flash("success", f"Approved Leave Request #{r.id}.")
                                st.rerun()
                            except Exception as exc:
                                st.error(str(exc))
                        if rc3.button("✖️ Reject", key=f"rj_l_{r.id}", **_STRETCH_BTN):
                            with get_session() as session:
                                reject_leave_request(session, r.id)
                            set_flash("info", f"Rejected Leave Request #{r.id}.")
                            st.rerun()

            st.markdown("##### Leave Ledger Audit Trail")
            if ledgers:
                st.dataframe(
                    pd.DataFrame(
                        [
                            {
                                "ID": l.id,
                                "Date": l.effective_date.isoformat(),
                                "Emp. Code": l.employee_id,
                                "Type": l.leave_type.value,
                                "Event": l.transaction_type.value,
                                "Delta": f"{l.amount:+.1f}",
                                "Bal After": f"{l.balance_after:.1f}",
                                "Remarks": l.remarks,
                            }
                            for l in ledgers
                        ]
                    ),
                    **_STRETCH_DF,
                    hide_index=True,
                )
            else:
                st.caption("No leave ledger transactions recorded yet.")


# ===========================================================================
# ENTRYPOINT ROUTER
# ===========================================================================

active_user = st.session_state.get("auth_user")

if active_user is None:
    render_login_portal()
elif active_user.get("role") == UserRole.ADMIN.value:
    render_admin_portal(active_user)
else:
    render_employee_portal(active_user)
