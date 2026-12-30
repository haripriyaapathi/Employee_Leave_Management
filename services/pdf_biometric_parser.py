"""
ESSL / eTimeTrackLite Month-End Biometric PDF Sheet Parser.

Tuned and verified against Ashoka College's real multi-page ESSL Monthly Status Report PDFs:
  - Parses explicit text banners (`Aug 26 2026 To Sep 25 2026` or `DD/MM/YYYY To DD/MM/YYYY`)
    and `Days` column headers (`26 W | 27 Th | ... | 25 F`).
  - Uses exact left-edge `x0` coordinate alignment (`41.6 + 25.2 * k`) so blank cells,
    single-punch missing shifts, and mid-cycle joiners (fewer than 31 cells) snap to their
    exact calendar date column with zero drift.
  - Reassembles Crystal Reports multi-line wrapped status codes (e.g., `WO½` + `P` -> `WO½P`).
  - Seamlessly stitches employee blocks split across page breaks (`Page N` -> `Page N+1`).
  - Preserves exact ESSL `Total` (`HH:MM`) and `Status` (`P`, `½P`, `A`, `WO`, `WOP`, `WO½P`)
    while respecting Admin-marked official Holidays (`H`).
"""

from __future__ import annotations

import calendar
import io
import re
from datetime import date, datetime, time
from typing import Any, Optional

from sqlalchemy import and_, select
from sqlalchemy.orm import Session

from models import (
    Attendance,
    AttendanceStatus,
    CompOffApprovalStatus,
    Employee,
    EmployeeCategory,
    Holiday,
    LeaveBalance,
    LeaveType,
    UserAccount,
    UserRole,
)
from services.auth_service import DEFAULT_EMPLOYEE_PASSWORD, hash_password
from services.biometric_service import get_biometric_cycle_dates, parse_optional_time_str

WEEKDAY_TOKEN_TO_INT: dict[str, int] = {
    "m": 0, "mon": 0,
    "t": 1, "tu": 1, "tue": 1,
    "w": 2, "wed": 2,
    "th": 3, "thu": 3,
    "f": 4, "fri": 4,
    "st": 5, "sa": 5, "sat": 5,
    "s": 6, "su": 6, "sun": 6,
}

TEACHING_DEPARTMENTS: set[str] = {
    "CSE",
    "ECE",
    "EEE",
    "CE",
    "ME",
    "MECH",
    "IT",
    "AI & DS",
    "AIML",
    "CSM",
    "CSD",
    "H & S",
    "H&S",
    "MBA",
    "MCA",
    "COMPUTER SCIENCE",
    "PHYSICS",
    "MATHEMATICS",
    "CHEMISTRY",
    "ENGLISH",
    "ECONOMICS",
}

TIME_TOKEN_RE = re.compile(r"^\d{1,2}:\d{2}$")
COMBINED_DAY_RE = re.compile(r"^(\d{1,2})\s*([A-Za-z]{1,3})$")
NUMERIC_RANGE_RE = re.compile(
    r"(\d{1,2})[/-](\d{1,2})[/-](\d{4})\s*(?:to|-|–)\s*(\d{1,2})[/-](\d{1,2})[/-](\d{4})",
    re.IGNORECASE,
)
TEXT_MONTH_RANGE_RE = re.compile(
    r"\b([A-Za-z]{3,9})\s+(\d{1,2}),?\s+(\d{4})\s+(?:To|-|–)\s+([A-Za-z]{3,9})\s+(\d{1,2}),?\s+(\d{4})\b",
    re.IGNORECASE,
)
STATUS_CONT_TOKENS: set[str] = {"P", "A", "WO", "WOP", "½P", "WO½", "WO½P", "H", "HP"}


def classify_department_category(dept_name: str, emp_name: str = "") -> EmployeeCategory:
    """Classify real college departments into Teaching vs Non-Teaching."""
    norm_dept = dept_name.strip().upper()
    if norm_dept in TEACHING_DEPARTMENTS:
        return EmployeeCategory.TEACHING
    if any(t in emp_name.lower() for t in ("dr.", "dr ", "prof.", "professor")):
        return EmployeeCategory.TEACHING
    return EmployeeCategory.NON_TEACHING


def _split_tight_cell_word(
    raw_text: str, x0: float, x1: float, top: float
) -> list[dict[str, Any]]:
    """Unpack tightly-spaced ESSL words while keeping HH:MM and label colons intact."""
    n = len(raw_text)
    if n == 0:
        return []
    width = max(x1 - x0, 1.0)

    time_matches = list(re.finditer(r"\d{1,2}:\d{2}", raw_text))
    if time_matches and (len(time_matches) > 1 or raw_text.strip("|:;") == time_matches[0].group(0)):
        out: list[dict[str, Any]] = []
        for m in time_matches:
            sx0 = x0 + (m.start() / n) * width
            sx1 = x0 + (m.end() / n) * width
            out.append({"text": m.group(0), "x0": sx0, "x1": sx1, "xc": (sx0 + sx1) / 2.0, "top": top})
        return out

    stripped = raw_text.lstrip("|:;").rstrip("|;")
    if not stripped or stripped == ":":
        return []
    if stripped.endswith(":") or (":" not in stripped[:-1] and "|" not in stripped):
        return [{"text": stripped, "x0": x0, "x1": x1, "xc": (x0 + x1) / 2.0, "top": top}]

    out = []
    for m in re.finditer(r"[^|:;]+", raw_text):
        tok = m.group(0).strip()
        if not tok:
            continue
        sx0 = x0 + (m.start() / n) * width
        sx1 = x0 + (m.end() / n) * width
        out.append({"text": tok, "x0": sx0, "x1": sx1, "xc": (sx0 + sx1) / 2.0, "top": top})
    return out


def _extract_positioned_words_per_page(pdf_bytes: bytes) -> list[list[dict[str, Any]]]:
    """Extract positioned words `(text, x0, x1, xc, top)` across all pages of the PDF."""
    try:
        import pdfplumber

        pages_words: list[list[dict[str, Any]]] = []
        with pdfplumber.open(io.BytesIO(pdf_bytes)) as pdf:
            for page in pdf.pages:
                raw_words = page.extract_words(
                    x_tolerance=1.3,
                    y_tolerance=3.0,
                    keep_blank_chars=False,
                )
                cleaned: list[dict[str, Any]] = []
                for w in raw_words:
                    cleaned.extend(
                        _split_tight_cell_word(
                            w["text"], float(w["x0"]), float(w["x1"]), float(w["top"])
                        )
                    )
                pages_words.append(cleaned)
        if any(pages_words):
            return pages_words
    except ImportError:
        pass

    import pypdf

    reader = pypdf.PdfReader(io.BytesIO(pdf_bytes))
    pages_words = []
    for page in reader.pages:
        page_height = float(page.mediabox.height)
        spans: list[dict[str, Any]] = []

        def _visitor(text: str, cm: Any, tm: Any, font_dict: Any, font_size: float) -> None:
            if not text or not text.strip():
                return
            x_base = float(tm[4])
            y_pdf = float(tm[5])
            top_y = page_height - y_pdf
            char_w = max((font_size or 8.0) * 0.52, 3.5)
            for m in re.finditer(r"\S+", text):
                tok = m.group(0).strip("|;")
                if not tok or tok == ":":
                    continue
                wx0 = x_base + m.start() * char_w
                wx1 = x_base + m.end() * char_w
                spans.append(
                    {"text": tok, "x0": wx0, "x1": wx1, "xc": (wx0 + wx1) / 2.0, "top": top_y}
                )

        page.extract_text(visitor_text=_visitor)
        pages_words.append(spans)
    return pages_words


def _group_words_into_lines(
    words: list[dict[str, Any]], y_tolerance: float = 3.6
) -> list[list[dict[str, Any]]]:
    """Cluster words into horizontal lines ordered top-to-bottom and left-to-right."""
    if not words:
        return []
    sorted_by_y = sorted(words, key=lambda w: (w["top"], w["x0"]))
    lines: list[list[dict[str, Any]]] = []
    current_line: list[dict[str, Any]] = [sorted_by_y[0]]
    current_y = sorted_by_y[0]["top"]

    for w in sorted_by_y[1:]:
        if abs(w["top"] - current_y) <= y_tolerance:
            current_line.append(w)
            current_y = sum(item["top"] for item in current_line) / len(current_line)
        else:
            lines.append(sorted(current_line, key=lambda item: item["x0"]))
            current_line = [w]
            current_y = w["top"]

    if current_line:
        lines.append(sorted(current_line, key=lambda item: item["x0"]))
    return lines


def _parse_days_header_line(line_words: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Parse `Days | 26 W | 27 Th | ... | 25 F` into ordered day column descriptors with `x0`."""
    cols: list[dict[str, Any]] = []
    idx = 0
    while idx < len(line_words) and line_words[idx]["text"].lower() in {"days", "day", "date"}:
        idx += 1

    while idx < len(line_words):
        tok = line_words[idx]["text"]
        m_comb = COMBINED_DAY_RE.match(tok)
        if m_comb and m_comb.group(2).lower() in WEEKDAY_TOKEN_TO_INT:
            d_num = int(m_comb.group(1))
            wk = m_comb.group(2)
            if 1 <= d_num <= 31:
                cols.append(
                    {
                        "day": d_num,
                        "wk_str": wk,
                        "wk_int": WEEKDAY_TOKEN_TO_INT[wk.lower()],
                        "x0": line_words[idx]["x0"],
                        "xc": line_words[idx]["xc"],
                    }
                )
            idx += 1
            continue

        if tok.isdigit() and 1 <= int(tok) <= 31:
            d_num = int(tok)
            x0 = line_words[idx]["x0"]
            x1 = line_words[idx]["x1"]
            wk_str = ""
            wk_int: Optional[int] = None
            if idx + 1 < len(line_words):
                nxt = line_words[idx + 1]["text"]
                if nxt.lower() in WEEKDAY_TOKEN_TO_INT:
                    wk_str = nxt
                    wk_int = WEEKDAY_TOKEN_TO_INT[nxt.lower()]
                    x1 = line_words[idx + 1]["x1"]
                    idx += 1
            cols.append(
                {
                    "day": d_num,
                    "wk_str": wk_str,
                    "wk_int": wk_int,
                    "x0": x0,
                    "xc": (x0 + x1) / 2.0,
                }
            )
        idx += 1

    return cols


def _parse_banner_date_range(line_text: str) -> Optional[tuple[date, date]]:
    """Parse explicit ESSL date banners such as `Aug 26 2026 To Sep 25 2026` or `26/08/2026 To 25/09/2026`."""
    m_txt = TEXT_MONTH_RANGE_RE.search(line_text)
    if m_txt:
        for fmt in ("%b %d %Y", "%B %d %Y"):
            try:
                d1 = datetime.strptime(f"{m_txt.group(1)} {m_txt.group(2)} {m_txt.group(3)}", fmt).date()
                d2 = datetime.strptime(f"{m_txt.group(4)} {m_txt.group(5)} {m_txt.group(6)}", fmt).date()
                return d1, d2
            except ValueError:
                continue

    m_num = NUMERIC_RANGE_RE.search(line_text)
    if m_num:
        try:
            d1 = date(int(m_num.group(3)), int(m_num.group(2)), int(m_num.group(1)))
            d2 = date(int(m_num.group(6)), int(m_num.group(5)), int(m_num.group(4)))
            return d1, d2
        except ValueError:
            pass
    return None


def resolve_calendar_dates_for_columns(
    day_cols: list[dict[str, Any]],
    fallback_year: int,
    fallback_month: int,
    explicit_start_date: Optional[date] = None,
) -> list[date]:
    """Map `Days` columns (`26 W .. 25 F`) to exact Python `date` objects."""
    if not day_cols:
        return []

    first_day = day_cols[0]["day"]
    is_26_cycle = first_day >= 20 and any(c["day"] == 1 for c in day_cols[1:])

    def _build_candidate_dates(yr: int, mo: int) -> Optional[list[date]]:
        prev_yr, prev_mo = ((yr - 1, 12) if mo == 1 else (yr, mo - 1)) if is_26_cycle else (yr, mo)
        curr_yr, curr_mo = prev_yr, prev_mo
        built: list[date] = []
        prev_d_num: Optional[int] = None

        for c in day_cols:
            d_num = c["day"]
            if prev_d_num is not None and d_num < prev_d_num:
                curr_yr, curr_mo = (curr_yr + 1, 1) if curr_mo == 12 else (curr_yr, curr_mo + 1)
            max_day = calendar.monthrange(curr_yr, curr_mo)[1]
            if d_num > max_day:
                return None
            built.append(date(curr_yr, curr_mo, d_num))
            prev_d_num = d_num
        return built

    def _matches_weekdays(cand_dates: list[date]) -> bool:
        checked = 0
        for d_obj, col in zip(cand_dates, day_cols):
            if col["wk_int"] is not None:
                checked += 1
                if d_obj.weekday() != col["wk_int"]:
                    return False
        return checked > 0

    if explicit_start_date is not None:
        if is_26_cycle:
            t_yr, t_mo = (
                (explicit_start_date.year + 1, 1)
                if explicit_start_date.month == 12
                else (explicit_start_date.year, explicit_start_date.month + 1)
            )
        else:
            t_yr, t_mo = explicit_start_date.year, explicit_start_date.month
        cand = _build_candidate_dates(t_yr, t_mo)
        if cand:
            return cand

    primary_cand = _build_candidate_dates(fallback_year, fallback_month)
    if primary_cand and (_matches_weekdays(primary_cand) or all(c["wk_int"] is None for c in day_cols)):
        return primary_cand

    for yr in (fallback_year, fallback_year - 1, fallback_year + 1, fallback_year - 2):
        for mo in range(1, 13):
            cand = _build_candidate_dates(yr, mo)
            if cand and _matches_weekdays(cand):
                return cand

    if primary_cand:
        return primary_cand
    raise ValueError("Could not align PDF 'Days' columns with valid calendar dates.")


def _extract_emp_header(line_text: str) -> Optional[tuple[str, str]]:
    """Extract `(emp_code, emp_name)` from `Emp. Code: 1208 Emp. Name: Mr.Nenavath Ramesh Naik`."""
    m = re.search(
        r"Emp\.?\s*Code\s*:?\s*([A-Za-z0-9_-]+)\s+Emp\.?\s*Name\s*:?\s*(.+)$",
        line_text,
        re.IGNORECASE,
    )
    if not m:
        return None
    code = m.group(1).strip().upper()
    raw_name = m.group(2).strip()
    raw_name = re.split(
        r"\s+(?:Card\s*No|Designation|Shift|Category)\s*:?", raw_name, flags=re.IGNORECASE
    )[0]
    return code, raw_name.strip()


def _normalize_essl_status_code(raw_status: str) -> str:
    """Normalize ESSL status strings (including wrapped `WO½P` and `½P`)."""
    s = raw_status.strip().upper().replace(" ", "")
    if s in {"WO½P", "WO1/2P", "HP½"}:
        return AttendanceStatus.HALF_WORK_ON_OFF.value
    if s in {"WOP", "HP", "WO-P"}:
        return AttendanceStatus.WORK_ON_OFF.value
    if s in {"½P", "1/2P", "P/2", "HD"}:
        return AttendanceStatus.HALF_PRESENT.value
    if s == "P":
        return AttendanceStatus.PRESENT.value
    if s == "WO":
        return AttendanceStatus.WEEKLY_OFF.value
    if s == "H":
        return AttendanceStatus.HOLIDAY.value
    if s == "A":
        return AttendanceStatus.ABSENT.value
    return s or AttendanceStatus.ABSENT.value


def parse_essl_biometric_pdf(
    pdf_bytes: bytes,
    fallback_year: int = 2026,
    fallback_month: int = 9,
) -> dict[str, Any]:
    """
    Parse a complete multi-page ESSL Month-End Biometric Attendance PDF into structured
    employee records across all pages.
    """
    pages_words = _extract_positioned_words_per_page(pdf_bytes)
    if not pages_words or not any(pages_words):
        raise ValueError("No extractable text found in the uploaded PDF.")

    day_cols: list[dict[str, Any]] = []
    explicit_start: Optional[date] = None
    explicit_end: Optional[date] = None
    current_dept = "General"

    raw_employees: list[dict[str, Any]] = []
    active_emp: Optional[dict[str, Any]] = None
    last_row_kind: Optional[str] = None

    for page_idx, p_words in enumerate(pages_words, start=1):
        lines = _group_words_into_lines(p_words)
        for line in lines:
            if not line:
                continue
            line_text = " ".join(w["text"] for w in line).strip()
            low_line = line_text.lower()

            # Skip page footers / report title headers (preserving open cross-page active_emp!)
            if low_line.startswith(("page no", "generated by", "monthly status report", "company:")):
                continue

            # 0. Check explicit date banner (e.g., 'Aug 26 2026 To Sep 25 2026')
            if explicit_start is None:
                rng = _parse_banner_date_range(line_text)
                if rng is not None:
                    explicit_start, explicit_end = rng
                    continue
            elif _parse_banner_date_range(line_text) is not None:
                continue

            first_word_low = line[0]["text"].lower().rstrip(":")

            # 1. Check `Days` header row
            if first_word_low in {"days", "day"} and len(line) >= 10:
                parsed_cols = _parse_days_header_line(line)
                if len(parsed_cols) >= 15:
                    day_cols = parsed_cols
                continue

            # 2. Check `Department:` header (applies to subsequent `Emp. Code:` blocks)
            m_dept = re.search(r"^Department\s*:?\s*(.+)$", line_text, re.IGNORECASE)
            if m_dept:
                dept_val = re.split(
                    r"\s+(?:Company|Branch|Location)\s*:?", m_dept.group(1), flags=re.IGNORECASE
                )[0].strip()
                if dept_val:
                    current_dept = dept_val
                continue

            # 3. Check `Emp. Code: ... Emp. Name: ...`
            emp_hdr = _extract_emp_header(line_text)
            if emp_hdr is not None:
                if active_emp is not None:
                    raw_employees.append(active_emp)
                emp_code, emp_name = emp_hdr
                active_emp = {
                    "emp_code": emp_code,
                    "emp_name": emp_name,
                    "department": current_dept,
                    "page": page_idx,
                    "status_words": [],
                    "status_cont_words": [],
                    "in_words": [],
                    "out_words": [],
                    "total_words": [],
                }
                last_row_kind = "header"
                continue

            if active_emp is None:
                continue

            # 4. Collect Status (plus any wrapped status line like 'WO½' + 'P'), InTime, OutTime, Total
            joined_prefix2 = "".join(w["text"].lower() for w in line[:2]).rstrip(":")
            if first_word_low == "status":
                active_emp["status_words"].extend(line[1:])
                last_row_kind = "status"
            elif first_word_low in {"intime", "in"} or joined_prefix2 == "intime":
                skip = (
                    2
                    if (
                        first_word_low == "in"
                        and len(line) > 1
                        and line[1]["text"].lower().startswith("time")
                    )
                    else 1
                )
                active_emp["in_words"].extend(
                    w for w in line[skip:] if TIME_TOKEN_RE.match(w["text"]) and w["text"] != "00:00"
                )
                last_row_kind = "intime"
            elif first_word_low in {"outtime", "out"} or joined_prefix2 == "outtime":
                skip = (
                    2
                    if (
                        first_word_low == "out"
                        and len(line) > 1
                        and line[1]["text"].lower().startswith("time")
                    )
                    else 1
                )
                active_emp["out_words"].extend(
                    w for w in line[skip:] if TIME_TOKEN_RE.match(w["text"]) and w["text"] != "00:00"
                )
                last_row_kind = "outtime"
            elif first_word_low in {"total", "workdur", "tot.dur", "duration"}:
                active_emp["total_words"].extend(
                    w for w in line[1:] if TIME_TOKEN_RE.match(w["text"])
                )
                raw_employees.append(active_emp)
                active_emp = None
                last_row_kind = None
            elif (
                last_row_kind == "status"
                and line[0]["x0"] >= 35.0
                and all(w["text"].upper() in STATUS_CONT_TOKENS for w in line)
            ):
                # Crystal Reports cell wrap on Status row (e.g., 'WO½' wrapped 'P' onto next line!)
                active_emp["status_cont_words"].extend(line)

    if active_emp is not None:
        raw_employees.append(active_emp)

    if not raw_employees:
        raise ValueError("No `Emp. Code:` attendance blocks were detected in the PDF.")

    if not day_cols:
        sample_full = next(
            (e for e in raw_employees if len(e["total_words"]) >= 28), raw_employees[0]
        )
        n_cols = len(sample_full["total_words"]) or len(sample_full["status_words"])
        _, _, cycle_dates = get_biometric_cycle_dates(fallback_year, fallback_month, "26_to_25")
        if len(cycle_dates) != n_cols:
            _, _, cycle_dates = get_biometric_cycle_dates(fallback_year, fallback_month, "calendar")
        base_col_x0 = [
            w["x0"]
            for w in (
                sample_full["total_words"]
                if len(sample_full["total_words"]) == n_cols
                else sample_full["status_words"]
            )
        ]
    else:
        cycle_dates = resolve_calendar_dates_for_columns(
            day_cols=day_cols,
            fallback_year=fallback_year,
            fallback_month=fallback_month,
            explicit_start_date=explicit_start,
        )
        # Prefer exact x0 from the first full 31-column employee's Total row (exact 41.6 + 25.2*k),
        # falling back to Days header x0 (+1.0 pt border offset)
        full_emp = next(
            (e for e in raw_employees if len(e["total_words"]) == len(cycle_dates)), None
        )
        if full_emp is not None:
            base_col_x0 = [w["x0"] for w in full_emp["total_words"]]
        else:
            base_col_x0 = [c["x0"] + 1.0 for c in day_cols]

    num_days = len(cycle_dates)
    avg_pitch = (
        (base_col_x0[-1] - base_col_x0[0]) / max(num_days - 1, 1)
        if num_days >= 2
        else 25.2
    )
    max_snap_dist = avg_pitch * 0.55

    # Deduplicate if an employee code appears more than once (keep latest/most complete block)
    parsed_by_code: dict[str, dict[str, Any]] = {}

    for emp in raw_employees:
        # Use employee's own Total x0 ONLY when all `num_days` columns are present;
        # for mid-cycle joiners (fewer columns, e.g. 19 cols starting Sep 7), `base_col_x0`
        # snaps their cells to their exact calendar join date!
        col_x0 = (
            [w["x0"] for w in emp["total_words"]]
            if len(emp["total_words"]) == num_days
            else base_col_x0
        )

        day_present_in_pdf = [False] * num_days
        day_status_raw = [""] * num_days
        for w in emp["status_words"]:
            k = min(range(num_days), key=lambda i: abs(w["x0"] - col_x0[i]))
            if abs(w["x0"] - col_x0[k]) <= max_snap_dist:
                day_status_raw[k] = w["text"].upper()
                day_present_in_pdf[k] = True

        # Append any wrapped status continuation characters (e.g. 'WO½' + 'P' -> 'WO½P')
        for w in emp["status_cont_words"]:
            k = min(range(num_days), key=lambda i: abs(w["x0"] - col_x0[i]))
            if abs(w["x0"] - col_x0[k]) <= max_snap_dist:
                day_status_raw[k] = f"{day_status_raw[k]}{w['text'].upper()}"

        day_in_raw: list[Optional[str]] = [None] * num_days
        for w in emp["in_words"]:
            k = min(range(num_days), key=lambda i: abs(w["x0"] - col_x0[i]))
            if abs(w["x0"] - col_x0[k]) <= max_snap_dist:
                day_in_raw[k] = w["text"]

        day_out_raw: list[Optional[str]] = [None] * num_days
        for w in emp["out_words"]:
            k = min(range(num_days), key=lambda i: abs(w["x0"] - col_x0[i]))
            if abs(w["x0"] - col_x0[k]) <= max_snap_dist:
                day_out_raw[k] = w["text"]

        day_tot_raw = ["00:00"] * num_days
        for w in emp["total_words"]:
            k = min(range(num_days), key=lambda i: abs(w["x0"] - col_x0[i]))
            if abs(w["x0"] - col_x0[k]) <= max_snap_dist:
                day_tot_raw[k] = w["text"]
                day_present_in_pdf[k] = True

        # Infer join date inside cycle if mid-month joiner (first column present in PDF)
        first_active_idx = next((i for i, flag in enumerate(day_present_in_pdf) if flag), 0)
        inferred_join_date = cycle_dates[first_active_idx]

        records: list[dict[str, Any]] = []
        cnt_p = cnt_hp = cnt_a = cnt_miss = cnt_wo = cnt_wop = cnt_hwop = 0

        for k, d_obj in enumerate(cycle_dates):
            if not day_present_in_pdf[k]:
                # Pre-joining blank column for mid-month joiner
                continue

            norm_st = _normalize_essl_status_code(day_status_raw[k])
            cin = day_in_raw[k]
            cout = day_out_raw[k]
            is_missing = (cin is not None) != (cout is not None)

            if norm_st == "P":
                cnt_p += 1
            elif norm_st == "½P":
                cnt_hp += 1
            elif norm_st == "WOP":
                cnt_wop += 1
            elif norm_st == "WO½P":
                cnt_hwop += 1
            elif norm_st == "WO":
                cnt_wo += 1
            else:
                cnt_a += 1
                if is_missing:
                    cnt_miss += 1

            records.append(
                {
                    "date": d_obj,
                    "pdf_status": norm_st,
                    "in_time": cin,
                    "out_time": cout,
                    "pdf_total": day_tot_raw[k],
                    "punch_missing": is_missing,
                }
            )

        parsed_by_code[emp["emp_code"]] = {
            "emp_code": emp["emp_code"],
            "emp_name": emp["emp_name"],
            "department": emp["department"],
            "page": emp["page"],
            "inferred_join_date": inferred_join_date,
            "days": records,
            "pdf_summary": {
                "P": cnt_p,
                "HalfP": cnt_hp,
                "A": cnt_a,
                "PunchMissing": cnt_miss,
                "WO": cnt_wo,
                "WOP": cnt_wop,
                "HalfWOP": cnt_hwop,
            },
        }

    return {
        "page_count": len(pages_words),
        "start_date": cycle_dates[0],
        "end_date": explicit_end or cycle_dates[-1],
        "cycle_dates": cycle_dates,
        "employees": list(parsed_by_code.values()),
    }


def commit_parsed_pdf_to_db(
    session: Session,
    parsed_pdf: dict[str, Any],
    auto_create_missing_employees: bool = True,
    source_label: str = "Biometric PDF Sheet",
) -> dict[str, Any]:
    """
    High-speed batch sync of all parsed PDF employees & attendance records into SQLite.
    Handles 300+ employees and 10,000+ daily attendance records in a single clean transaction.
    """
    start_d: date = parsed_pdf["start_date"]
    end_d: date = parsed_pdf["end_date"]

    existing_emps: dict[str, Employee] = {
        e.employee_id: e for e in session.scalars(select(Employee)).all()
    }
    existing_accounts: dict[str, UserAccount] = {
        u.employee_id: u
        for u in session.scalars(
            select(UserAccount).where(UserAccount.employee_id.is_not(None))
        ).all()
        if u.employee_id
    }
    existing_balances: set[tuple[str, LeaveType]] = {
        (b.employee_id, b.leave_type)
        for b in session.scalars(select(LeaveBalance)).all()
    }
    holidays_map: dict[date, Holiday] = {
        h.holiday_date: h
        for h in session.scalars(
            select(Holiday).where(and_(Holiday.holiday_date >= start_d, Holiday.holiday_date <= end_d))
        ).all()
    }
    existing_att: dict[tuple[str, date], Attendance] = {
        (a.employee_id, a.punch_date): a
        for a in session.scalars(
            select(Attendance).where(
                and_(Attendance.punch_date >= start_d, Attendance.punch_date <= end_d)
            )
        ).all()
    }

    # Pre-compute one PBKDF2 hash template? No, fast unique salt per new employee (100k iter ~12ms)
    new_employees_created = 0
    employees_updated = 0
    days_synced = 0
    wop_flagged = 0
    missing_punches_logged = 0
    skipped_unknown: list[str] = []

    used_emails: set[str] = {
        e.email.lower() for e in existing_emps.values()
    } | {
        u.email.lower() for u in session.scalars(select(UserAccount)).all()
    }

    for emp_block in parsed_pdf["employees"]:
        code = emp_block["emp_code"]
        name = emp_block["emp_name"]
        dept = emp_block["department"] or "General"
        inferred_join: date = emp_block["inferred_join_date"]

        emp_obj = existing_emps.get(code)
        if emp_obj is None:
            if not auto_create_missing_employees:
                skipped_unknown.append(f"{code} ({name})")
                continue
            cat = classify_department_category(dept, name)
            slug = re.sub(r"[^a-z0-9]+", ".", name.lower()).strip(".") or "staff"
            candidate_email = f"{slug}.{code.lower()}@ashokacollege.edu"
            if candidate_email in used_emails:
                candidate_email = f"emp.{code.lower()}@ashokacollege.edu"
            used_emails.add(candidate_email)

            emp_obj = Employee(
                employee_id=code,
                full_name=name,
                email=candidate_email,
                department=dept,
                designation="Faculty" if cat == EmployeeCategory.TEACHING else "Staff",
                category=cat,
                biometric_template_id=f"BIO-{code}",
                date_of_joining=inferred_join,
                is_active=True,
            )
            session.add(emp_obj)
            existing_emps[code] = emp_obj
            new_employees_created += 1
        else:
            emp_obj.full_name = name
            emp_obj.department = dept
            if inferred_join < emp_obj.date_of_joining:
                emp_obj.date_of_joining = inferred_join
            employees_updated += 1

        if not emp_obj.is_active:
            skipped_unknown.append(f"{code} ({name} - Inactive)")
            continue

        # Ensure LeaveBalance rows (0.0 initial)
        for lt in (LeaveType.EL, LeaveType.CL):
            if (code, lt) not in existing_balances:
                session.add(LeaveBalance(employee_id=code, leave_type=lt, balance=0.0))
                existing_balances.add((code, lt))

        # Ensure Employee Portal UserAccount
        if code not in existing_accounts:
            acc = UserAccount(
                username=code,
                email=emp_obj.email,
                display_name=name,
                password_hash=hash_password(DEFAULT_EMPLOYEE_PASSWORD),
                role=UserRole.EMPLOYEE,
                employee_id=code,
                is_active=True,
            )
            session.add(acc)
            existing_accounts[code] = acc
        else:
            existing_accounts[code].display_name = name

        # Upsert all daily attendance cells for this employee
        for d_rec in emp_block["days"]:
            d_obj: date = d_rec["date"]
            cin: Optional[time] = parse_optional_time_str(d_rec["in_time"])
            cout: Optional[time] = parse_optional_time_str(d_rec["out_time"])
            pdf_st: str = d_rec["pdf_status"]
            pdf_tot: str = d_rec["pdf_total"]
            is_miss: bool = d_rec["punch_missing"]

            hol = holidays_map.get(d_obj)
            is_sun = d_obj.weekday() == 6
            is_hol = hol is not None
            is_off = is_sun or is_hol

            if is_hol and is_sun:
                hol_reason = f"Sunday (WO) & Holiday: {hol.name}"
            elif is_hol:
                hol_reason = f"Holiday: {hol.name}"
            elif is_sun:
                hol_reason = "Weekly Off (Sunday)"
            else:
                hol_reason = None

            # Determine final status: preserve exact ESSL status (`P`, `½P`, `A`, `WO`, `WOP`, `WO½P`),
            # while dynamically applying any Admin-marked Holiday (`H` if unworked, `WOP`/`WO½P` if worked!)
            if is_hol:
                if cin is not None and cout is not None and not is_miss:
                    final_status = (
                        AttendanceStatus.HALF_WORK_ON_OFF
                        if pdf_st == AttendanceStatus.HALF_PRESENT.value
                        else AttendanceStatus.WORK_ON_OFF
                    )
                else:
                    final_status = AttendanceStatus.HOLIDAY
            else:
                try:
                    final_status = AttendanceStatus(pdf_st)
                except ValueError:
                    final_status = AttendanceStatus.ABSENT

            is_wop_type = final_status in (
                AttendanceStatus.WORK_ON_OFF,
                AttendanceStatus.HALF_WORK_ON_OFF,
            )

            att = existing_att.get((code, d_obj))
            if att is None:
                att = Attendance(
                    employee_id=code,
                    biometric_id=emp_obj.biometric_template_id,
                    punch_date=d_obj,
                    check_in_time=cin,
                    check_out_time=cout,
                    total_duration="00:00" if is_miss else pdf_tot,
                    punch_missing=is_miss,
                    raw_biometric_status=pdf_st,
                    status=final_status,
                    is_holiday_or_weekend=is_off or is_wop_type,
                    holiday_reason=hol_reason,
                    comp_off_status=(
                        CompOffApprovalStatus.PENDING
                        if is_wop_type
                        else CompOffApprovalStatus.NOT_APPLICABLE
                    ),
                )
                session.add(att)
                existing_att[(code, d_obj)] = att
            else:
                att.check_in_time = cin
                att.check_out_time = cout
                att.total_duration = "00:00" if is_miss else pdf_tot
                att.punch_missing = is_miss
                att.raw_biometric_status = pdf_st
                att.status = final_status
                att.is_holiday_or_weekend = is_off or is_wop_type
                att.holiday_reason = hol_reason
                if is_wop_type and att.comp_off_status == CompOffApprovalStatus.NOT_APPLICABLE:
                    att.comp_off_status = CompOffApprovalStatus.PENDING

            days_synced += 1
            if is_wop_type:
                wop_flagged += 1
            if is_miss:
                missing_punches_logged += 1

    session.flush()
    return {
        "start_date": start_d.isoformat(),
        "end_date": end_d.isoformat(),
        "total_employees_synced": new_employees_created + employees_updated,
        "new_employees_created": new_employees_created,
        "existing_employees_updated": employees_updated,
        "days_synced": days_synced,
        "wop_flagged": wop_flagged,
        "missing_punches_logged": missing_punches_logged,
        "skipped_employees": skipped_unknown,
    }
