"""Constant-speed step validation and dependency-free XLSX import/template."""
import math
import os
from pathlib import Path
import posixpath
import re
from uuid import uuid4
import zipfile
import xml.etree.ElementTree as ET

from easymotor.i18n import (
    SPEED_STEP_DURATION_HEADERS, SPEED_STEP_HELP_SHEET, SPEED_STEP_INDEX_HEADERS,
    SPEED_STEP_SPEED_HEADERS, SPEED_STEP_TEMPLATE_HELP,
)

SPEED_STEP = "speed_steps"
MAX_STEPS = 200
MIN_STEP_DURATION = 0.1
MAX_STEP_DURATION = 3600.0
MAX_STEP_TOTAL = 3600.0
MIN_STEP_DWELL = 0.2
MAX_XML_BYTES = 8 * 1024 * 1024

TEMPLATE_STEPS = ((60, 3.0), (90, 3.0), (30, 3.0), (0, 3.0))

_MAIN_NS = "http://schemas.openxmlformats.org/spreadsheetml/2006/main"
_REL_NS = "http://schemas.openxmlformats.org/officeDocument/2006/relationships"
_PKG_REL_NS = "http://schemas.openxmlformats.org/package/2006/relationships"


class SpeedStepError(ValueError):
    """Carries an i18n key plus optional formatting values for the UI."""

    def __init__(self, key, **params):
        self.key = key
        self.params = params
        super().__init__(key)


def _clean_token(value):
    text = str(value).strip().lower()
    for token in (" ", "\t", "\r", "\n", "_", "-", ":", "：", "（", "）", "/", "\\"):
        text = text.replace(token, "")
    return text.replace("(", "").replace(")", "").replace("[", "").replace("]", "")


_SPEED_HEADERS = {_clean_token(value) for value in SPEED_STEP_SPEED_HEADERS}
_DURATION_HEADERS = {_clean_token(value) for value in SPEED_STEP_DURATION_HEADERS}
_STEP_HEADERS = {_clean_token(value) for value in SPEED_STEP_INDEX_HEADERS}


def normalize_steps(steps):
    normalized = []
    if not hasattr(steps, "__iter__") or isinstance(steps, (str, bytes, dict)):
        raise SpeedStepError("speed_step_format")
    for index, step in enumerate(steps, 1):
        if index > MAX_STEPS:
            raise SpeedStepError("speed_step_limit", limit=MAX_STEPS)
        if isinstance(step, (str, bytes, dict)):
            raise SpeedStepError("speed_step_format")
        try:
            rpm, duration = step
        except (TypeError, ValueError):
            raise SpeedStepError("speed_step_format") from None
        if isinstance(rpm, bool) or isinstance(duration, bool):
            raise SpeedStepError("speed_step_format")
        try:
            rpm_value = float(rpm)
            duration_value = float(duration)
        except (TypeError, ValueError, OverflowError):
            raise SpeedStepError("speed_step_format") from None
        if not math.isfinite(rpm_value) or int(rpm_value) != rpm_value:
            raise SpeedStepError("speed_step_integer")
        if not math.isfinite(duration_value):
            raise SpeedStepError("speed_step_duration_range")
        normalized.append((int(rpm_value), duration_value))
    return normalized


def validate_speed_steps(steps, motor, acceleration=None):
    """Return normalized steps after checking limits and optional ramp timing."""
    normalized = normalize_steps(steps)
    if not normalized:
        raise SpeedStepError("speed_step_empty")
    total = 0.0
    for rpm, duration in normalized:
        if abs(rpm) > motor.max_rpm:
            raise SpeedStepError("speed_step_speed_range", limit=motor.max_rpm)
        if not MIN_STEP_DURATION <= duration <= MAX_STEP_DURATION:
            raise SpeedStepError("speed_step_duration_range")
        total += duration
        if total > MAX_STEP_TOTAL + 1e-9:
            raise SpeedStepError("speed_step_total", limit=int(MAX_STEP_TOTAL))
    if acceleration is not None:
        if (not isinstance(acceleration, (int, float)) or isinstance(acceleration, bool)
                or not math.isfinite(acceleration) or int(acceleration) != acceleration
                or not 1 <= acceleration <= motor.max_acceleration):
            raise SpeedStepError("speed_step_acceleration", limit=motor.max_acceleration)
        previous = 0
        for index, (rpm, duration) in enumerate(normalized, 1):
            ramp = abs(rpm - previous) / acceleration
            if duration + 1e-9 < ramp + MIN_STEP_DWELL:
                raise SpeedStepError("speed_step_ramp_time", step=index,
                                     minimum=math.ceil((ramp + MIN_STEP_DWELL - 1e-9) * 1000) / 1000)
            previous = rpm
    return tuple(normalized)


def _local(tag):
    return tag.rsplit("}", 1)[-1]


_MISSING = object()


def _read_xml(archive, name, default=_MISSING):
    try:
        info = archive.getinfo(name)
    except KeyError:
        if default is not _MISSING:
            return default
        raise SpeedStepError("step_excel_format") from None
    if info.file_size > MAX_XML_BYTES:
        raise SpeedStepError("step_excel_format")
    try:
        return ET.fromstring(archive.read(info))
    except (ET.ParseError, KeyError, RuntimeError, zipfile.BadZipFile, OSError, ValueError):
        raise SpeedStepError("step_excel_format") from None


def _first_child(element, name):
    for child in element:
        if _local(child.tag) == name:
            return child
    return None


def _shared_strings(archive):
    root = _read_xml(archive, "xl/sharedStrings.xml", default=None)
    if root is None:
        return []
    strings = []
    for item in root:
        if _local(item.tag) != "si":
            continue
        strings.append("".join(node.text or "" for node in item.iter() if _local(node.tag) == "t"))
        if len(strings) > 1_000_000:
            raise SpeedStepError("step_excel_format")
    return strings


def _first_sheet_path(archive):
    workbook = _read_xml(archive, "xl/workbook.xml", default=None)
    rels = _read_xml(archive, "xl/_rels/workbook.xml.rels", default=None)
    if workbook is not None and rels is not None:
        sheets = _first_child(workbook, "sheets")
        sheet = None
        if sheets is not None:
            sheet = next((child for child in sheets if _local(child.tag) == "sheet"), None)
        if sheet is not None:
            rel_id = sheet.get(f"{{{_REL_NS}}}id") or sheet.get("r:id")
            target = None
            for rel in rels:
                if _local(rel.tag) == "Relationship" and rel.get("Id") == rel_id:
                    target = rel.get("Target")
                    break
            if target:
                target = target.replace("\\", "/")
                if target.startswith("/"):
                    candidate = target.lstrip("/")
                else:
                    candidate = posixpath.normpath(posixpath.join("xl", target))
                try:
                    archive.getinfo(candidate)
                    return candidate
                except KeyError:
                    pass
    return "xl/worksheets/sheet1.xml"


def _column_index(reference):
    match = re.match(r"([A-Za-z]+)", str(reference))
    if not match or len(match.group(1)) > 3:
        raise SpeedStepError("step_excel_format")
    index = 0
    for char in match.group(1).upper():
        index = index * 26 + ord(char) - ord("A") + 1
    return index - 1


def _cell_text(cell, shared):
    # Excel stores cached formula results which may be stale after edits.
    if _first_child(cell, "f") is not None:
        raise SpeedStepError("step_excel_format")
    cell_type = cell.get("t", "")
    if cell_type not in ("", "n", "inlineStr", "s", "str"):
        raise SpeedStepError("step_excel_format")
    if cell_type == "inlineStr":
        inline = _first_child(cell, "is")
        if inline is None:
            return ""
        return "".join(node.text or "" for node in inline.iter() if _local(node.tag) == "t")
    value = _first_child(cell, "v")
    if value is None or value.text is None:
        return ""
    raw = value.text
    if cell_type == "s":
        try:
            index = int(raw)
            if index < 0:
                raise IndexError
            return shared[index]
        except (ValueError, IndexError):
            raise SpeedStepError("step_excel_format") from None
    return raw


def _sheet_rows(archive, path, shared):
    root = _read_xml(archive, path)
    data = _first_child(root, "sheetData")
    if data is None:
        return []
    rows = []
    next_row = 1
    for row in data:
        if _local(row.tag) != "row":
            continue
        try:
            row_number = int(row.get("r")) if row.get("r") else next_row
        except ValueError:
            raise SpeedStepError("step_excel_format") from None
        if row_number < next_row:
            raise SpeedStepError("step_excel_format")
        next_row = row_number + 1
        cells = {}
        next_col = 0
        for cell in row:
            if _local(cell.tag) != "c":
                continue
            reference = cell.get("r")
            col = _column_index(reference) if reference else next_col
            if col in cells:
                raise SpeedStepError("step_excel_format")
            next_col = col + 1
            text = _cell_text(cell, shared).strip()
            if text:
                cells[col] = text
        if cells:
            rows.append((row_number, cells))
    return rows


def _number(text, row, column):
    try:
        value = float(str(text).strip())
    except (ValueError, OverflowError):
        raise SpeedStepError("step_excel_number", row=row, column=column) from None
    if not math.isfinite(value):
        raise SpeedStepError("step_excel_number", row=row, column=column)
    return value


def read_speed_steps(path, motor=None):
    """Read step pairs from the first worksheet, rejecting malformed or unsafe input."""
    path = Path(path)
    try:
        if path.stat().st_size > 32 * 1024 * 1024:
            raise SpeedStepError("step_excel_format")
        with zipfile.ZipFile(path) as archive:
            shared = _shared_strings(archive)
            rows = _sheet_rows(archive, _first_sheet_path(archive), shared)
    except SpeedStepError:
        raise
    except (zipfile.BadZipFile, OSError, EOFError, RuntimeError, ValueError):
        raise SpeedStepError("step_excel_format") from None
    if not rows:
        raise SpeedStepError("step_excel_empty")
    header_row, header = rows[0]
    speed_col = duration_col = None
    for col in sorted(header):
        text = header[col]
        token = _clean_token(text)
        if token in _SPEED_HEADERS:
            if speed_col is not None:
                raise SpeedStepError("step_excel_duplicate", column=text, row=header_row)
            speed_col = col
        elif token in _DURATION_HEADERS:
            if duration_col is not None:
                raise SpeedStepError("step_excel_duplicate", column=text, row=header_row)
            duration_col = col
        elif token in _STEP_HEADERS:
            continue
        else:
            raise SpeedStepError("step_excel_unknown_column", column=text, row=header_row)
    if speed_col is None or duration_col is None:
        raise SpeedStepError("step_excel_headers")
    steps = []
    for row_number, cells in rows[1:]:
        raw_speed = cells.get(speed_col, "")
        raw_duration = cells.get(duration_col, "")
        if not raw_speed or not raw_duration:
            raise SpeedStepError("step_excel_row_missing", row=row_number)
        speed = _number(raw_speed, row_number, "speed_rpm")
        if int(speed) != speed:
            raise SpeedStepError("step_excel_integer", row=row_number)
        rpm = int(speed)
        if motor is not None and abs(rpm) > motor.max_rpm:
            raise SpeedStepError("step_excel_speed_range", row=row_number, limit=motor.max_rpm)
        duration = _number(raw_duration, row_number, "duration_s")
        if duration <= 0:
            raise SpeedStepError("step_excel_duration", row=row_number)
        steps.append((rpm, duration))
        if len(steps) > MAX_STEPS:
            raise SpeedStepError("speed_step_limit", limit=MAX_STEPS)
    if not steps:
        raise SpeedStepError("step_excel_empty")
    if motor is not None:
        return validate_speed_steps(steps, motor)
    return tuple((int(rpm), float(duration)) for rpm, duration in steps)


def _esc(text):
    return (str(text).replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")
            .replace('"', "&quot;"))


def _inline(cell_ref, text, style=0):
    style_attr = f' s="{style}"' if style else ""
    return f'<c r="{cell_ref}" t="inlineStr"{style_attr}><is><t>{_esc(text)}</t></is></c>'


def _number_cell(cell_ref, value):
    if isinstance(value, int) or (isinstance(value, float) and value.is_integer()):
        rendered = str(int(value))
    else:
        rendered = f"{value:g}"
    return f'<c r="{cell_ref}"><v>{rendered}</v></c>'


def _worksheet(rows_xml, dimension, widths):
    cols = "".join(
        f'<col min="{i}" max="{i}" width="{width}" customWidth="1"/>'
        for i, width in enumerate(widths, 1)
    )
    return (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
        f'<worksheet xmlns="{_MAIN_NS}">'
        f'<dimension ref="{dimension}"/>'
        '<sheetViews><sheetView workbookViewId="0">'
        '<pane ySplit="1" topLeftCell="A2" activePane="bottomLeft" state="frozen"/>'
        '</sheetView></sheetViews>'
        f'<cols>{cols}</cols>'
        f'<sheetData>{rows_xml}</sheetData>'
        '</worksheet>'
    )


def _template_parts(steps):
    steps = tuple(steps)
    if not steps:
        raise ValueError("template requires at least one step")
    step_rows = [
        f'<row r="1">{_inline("A1", "speed_rpm", 1)}{_inline("B1", "duration_s", 1)}</row>'
    ]
    for index, (rpm, duration) in enumerate(steps, 2):
        step_rows.append(
            f'<row r="{index}">{_number_cell(f"A{index}", rpm)}'
            f'{_number_cell(f"B{index}", duration)}</row>'
        )
    last_row = len(steps) + 1
    sheet1 = _worksheet("".join(step_rows), f"A1:B{last_row}", (16, 16))

    help_lines = (
        *SPEED_STEP_TEMPLATE_HELP,
        f"Replace the {len(steps)} example steps ({sum(duration for _, duration in steps):g} s total) with your test schedule.",
    )
    help_rows = []
    for index, line in enumerate(help_lines, 1):
        style = 1 if index == 1 else 0
        help_rows.append(f'<row r="{index}">{_inline(f"A{index}", line, style)}</row>')
    sheet2 = _worksheet("".join(help_rows), f"A1:A{len(help_lines)}", (118,))

    styles = (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
        f'<styleSheet xmlns="{_MAIN_NS}">'
        '<fonts count="2">'
        '<font><sz val="11"/><name val="Calibri"/><family val="2"/></font>'
        '<font><b/><sz val="11"/><name val="Calibri"/><family val="2"/></font>'
        '</fonts>'
        '<fills count="2"><fill><patternFill patternType="none"/></fill>'
        '<fill><patternFill patternType="gray125"/></fill></fills>'
        '<borders count="1"><border><left/><right/><top/><bottom/><diagonal/></border></borders>'
        '<cellStyleXfs count="1"><xf numFmtId="0" fontId="0" fillId="0" borderId="0"/></cellStyleXfs>'
        '<cellXfs count="2"><xf numFmtId="0" fontId="0" fillId="0" borderId="0" xfId="0"/>'
        '<xf numFmtId="0" fontId="1" fillId="0" borderId="0" xfId="0" applyFont="1"/></cellXfs>'
        '<cellStyles count="1"><cellStyle name="Normal" xfId="0" builtinId="0"/></cellStyles>'
        '</styleSheet>'
    )
    workbook = (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
        f'<workbook xmlns="{_MAIN_NS}" xmlns:r="{_REL_NS}">'
        '<sheets>'
        '<sheet name="SpeedSteps" sheetId="1" r:id="rId1"/>'
        f'<sheet name="{SPEED_STEP_HELP_SHEET}" sheetId="2" r:id="rId2"/>'
        '</sheets></workbook>'
    )
    workbook_rels = (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
        f'<Relationships xmlns="{_PKG_REL_NS}">'
        f'<Relationship Id="rId1" Type="{_REL_NS}/worksheet" Target="worksheets/sheet1.xml"/>'
        f'<Relationship Id="rId2" Type="{_REL_NS}/worksheet" Target="worksheets/sheet2.xml"/>'
        f'<Relationship Id="rId3" Type="{_REL_NS}/styles" Target="styles.xml"/>'
        '</Relationships>'
    )
    package_rels = (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
        f'<Relationships xmlns="{_PKG_REL_NS}">'
        f'<Relationship Id="rId1" Type="{_REL_NS}/officeDocument" Target="xl/workbook.xml"/>'
        '</Relationships>'
    )
    content_types = (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
        '<Types xmlns="http://schemas.openxmlformats.org/package/2006/content-types">'
        '<Default Extension="rels" ContentType="application/vnd.openxmlformats-package.relationships+xml"/>'
        '<Default Extension="xml" ContentType="application/xml"/>'
        '<Override PartName="/xl/workbook.xml" '
        'ContentType="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet.main+xml"/>'
        '<Override PartName="/xl/worksheets/sheet1.xml" '
        'ContentType="application/vnd.openxmlformats-officedocument.spreadsheetml.worksheet+xml"/>'
        '<Override PartName="/xl/worksheets/sheet2.xml" '
        'ContentType="application/vnd.openxmlformats-officedocument.spreadsheetml.worksheet+xml"/>'
        '<Override PartName="/xl/styles.xml" '
        'ContentType="application/vnd.openxmlformats-officedocument.spreadsheetml.styles+xml"/>'
        '</Types>'
    )
    return {
        "[Content_Types].xml": content_types,
        "_rels/.rels": package_rels,
        "xl/workbook.xml": workbook,
        "xl/_rels/workbook.xml.rels": workbook_rels,
        "xl/styles.xml": styles,
        "xl/worksheets/sheet1.xml": sheet1,
        "xl/worksheets/sheet2.xml": sheet2,
    }


def write_speed_steps_template(dest, steps=TEMPLATE_STEPS):
    """Write a small, Excel-compatible XLSX template atomically."""
    parts = _template_parts(steps)
    dest = Path(dest)
    temporary = dest.parent / f".speed-steps-{uuid4().hex}.tmp"
    handle = temporary.open("xb")
    try:
        with handle, zipfile.ZipFile(handle, "w", compression=zipfile.ZIP_DEFLATED) as archive:
            for name, content in parts.items():
                archive.writestr(name, content.encode("utf-8"))
        os.replace(temporary, dest)
    finally:
        temporary.unlink(missing_ok=True)
