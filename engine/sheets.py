"""Optional output: upsert rows into a Google Sheet, keyed on linkedin_url.

Needs `pip install gspread` and GOOGLE_SHEETS_CREDS (path to a service-account JSON file that
the Sheet is shared with). Returns {"ok": False, "reason": ...} instead of raising.
"""

from __future__ import annotations


def push(rows: list[dict], columns: list[str], sheet_id: str, creds_path: str,
         worksheet: str = "leads", key: str = "linkedin_url") -> dict:
    """Upsert `rows` (flattened dicts keyed by `columns`) into the Sheet. Returns a summary."""
    if not sheet_id:
        return {"ok": False, "reason": "no sheet id (pass --sheet <SHEET_ID>)"}
    if not creds_path:
        return {"ok": False, "reason": "GOOGLE_SHEETS_CREDS not set (service-account JSON path)"}
    try:
        import gspread  # lazy: keeps the dependency optional
    except ImportError:
        return {"ok": False, "reason": "gspread not installed (`pip install gspread`)"}

    try:
        gc = gspread.service_account(filename=creds_path)
        sh = gc.open_by_key(sheet_id)
        try:
            ws = sh.worksheet(worksheet)
        except gspread.WorksheetNotFound:
            ws = sh.add_worksheet(title=worksheet, rows=max(2, len(rows) + 1), cols=len(columns))

        values = ws.get_all_values()
        header = values[0] if values else []
        if header != columns:
            if any(any(r) for r in values):     # someone else's columns: rewriting them would mislabel the rows
                return {"ok": False, "reason": f"worksheet '{worksheet}' has different columns; empty or rename it"}
            ws.update(range_name="A1", values=[columns])
            header = columns

        col = header.index(key)
        existing = {r[col]: i + 2 for i, r in enumerate(values[1:]) if len(r) > col and r[col]}

        updates, appends = [], []
        for row in rows:
            line = [("" if row.get(c) is None else str(row.get(c))) for c in columns]
            k = str(row.get(key) or "")
            if k and k in existing:
                updates.append({"range": f"A{existing[k]}", "values": [line]})
            else:
                appends.append(line)

        for batch in (updates[i:i + 100] for i in range(0, len(updates), 100)):
            ws.batch_update([{"range": u["range"], "values": u["values"]} for u in batch])
        if appends:
            ws.append_rows(appends, value_input_option="RAW")

        return {"ok": True, "updated": len(updates), "appended": len(appends), "worksheet": worksheet}
    except Exception as exc:  # network / auth / API — never crash the CLI run
        return {"ok": False, "reason": f"{type(exc).__name__}: {exc}"}
