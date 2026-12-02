"""Writing an audit result to Excel (or CSV files if openpyxl isn't installed)."""
from __future__ import annotations

import csv
import os
import uuid
from datetime import datetime

from parse import stem_name
from results import AuditResult

MAX_COL_WIDTH = 90


def _longest_line(value) -> int:
    """Width a cell needs when wrapped: its longest line, not the length of the whole multi-line text."""
    if value is None:
        return 0
    return max((len(line) for line in str(value).splitlines()), default=0)


def _unique_stamp(out_dir: str) -> str:
    """Date, time to the second and a short random suffix; re-rolled if a file with that stamp already exists, so
    two exports in the same second never overwrite each other."""
    while True:
        stamp = f"{datetime.now():%Y%m%d_%H%M%S}_{uuid.uuid4().hex[:4]}"
        if not any(n.startswith(f"Netops_Pool_{stamp}") for n in os.listdir(out_dir)):
            return stamp


def export_report(result: AuditResult, pattern: str, out_dir: str, source_note: str = "") -> list[str]:
    """Excel report (falls back to CSV per tab if openpyxl isn't installed)."""
    os.makedirs(out_dir, exist_ok=True)
    stamp = _unique_stamp(out_dir)
    c = result.counts()
    sheets = {
        "Summary": [("Item", "Value"), ("Pattern", pattern), ("Source", source_note),
                    ("Devices audited", c["audited"]), ("With line", c["with_line"]),
                    ("Missing line", c["missing_line"]), ("Empty files", c["empty"]),
                    ("Skipped files", c["skipped"]), ("Read errors", c["errors"])],
        "Matched": [("Hostname", "Loopback IP", "Device Type", "Model", "Serial", "# Lines", "Lines", "File")]
                   + [(*result.info_for(f), result.type_for(f), result.model_for(f), result.serial_for(f), len(h),
                       "\n".join(f"L{n}: {l}" for n, l in h), f)
                      for f, h in result.matched],
        "Missing": [("Hostname", "Loopback IP", "Device Type", "Model", "Serial", "File")]
                   + [(*result.info_for(f), result.type_for(f), result.model_for(f), result.serial_for(f), f)
                      for f in result.missing],
        "Empty": [("Hostname", "File")] + [(stem_name(f), f) for f in result.empty],
        "Skipped": [("Hostname", "Reason", "File")] + [(stem_name(f), r, f) for f, r in result.skipped],
        "Errors": [("Hostname", "Error", "File")] + [(stem_name(f), e, f) for f, e in result.errors],
    }
    try:
        from openpyxl import Workbook
        from openpyxl.styles import Font, Alignment
        from openpyxl.cell.cell import ILLEGAL_CHARACTERS_RE

        def clean(v):
            """Strip control characters openpyxl rejects and stay under Excel's 32,767-character cell limit."""
            if not isinstance(v, str):
                return v
            v = ILLEGAL_CHARACTERS_RE.sub("", v)
            return v if len(v) <= 32000 else v[:31980] + "\n...[truncated]"

        wb = Workbook()
        wb.remove(wb.active)
        for title, rows in sheets.items():
            ws = wb.create_sheet(title)
            for row in rows:
                ws.append([clean(v) for v in row])
                for cell in ws[ws.max_row]:  # openpyxl turns '=...' into a formula; keep user text as text
                    if isinstance(cell.value, str) and cell.value.startswith("="):
                        cell.data_type = "s"
            for cell in ws[1]:
                cell.font = Font(bold=True)
            for ws_row in ws.iter_rows(min_row=2):  # wrap multi-line cells (several matched lines per device)
                for cell in ws_row:
                    cell.alignment = Alignment(wrap_text=True, vertical="top")
            for col in ws.columns:
                width = max(_longest_line(x.value) for x in col)  # wrapped cells only need their longest line
                ws.column_dimensions[col[0].column_letter].width = min(width + 2, MAX_COL_WIDTH)
        path = os.path.join(out_dir, f"Netops_Pool_{stamp}.xlsx")
        wb.save(path)
        return [path]
    except ImportError:
        paths = []
        for title, rows in sheets.items():
            path = os.path.join(out_dir, f"Netops_Pool_{stamp}_{title}.csv")
            with open(path, "w", newline="", encoding="utf-8-sig") as f:  # BOM so Excel reads non-ASCII text
                csv.writer(f).writerows(rows)
            paths.append(path)
        return paths
