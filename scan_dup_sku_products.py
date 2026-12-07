"""The products frozen by 'Failed: SKU appears on N sheet rows' (user 2026-12-07: delete them all).

Counts SKUs across the PRODUCT tabs exactly as the sync's uniqueness guard does (generate_xml, 2026-09-17: comma-stripped,
Sheet1 + Amazon, system tabs never counted) and lists every SKU on more than one row - those are the frozen products,
whether or not the error text has been written yet. A row whose status still carries the error but whose SKU is unique
again is listed separately: it self-heals on its next visit and must NOT be deleted. Protected SKUs are flagged and kept
out of the DUPSKU lines (the lines feed the cleanup list for delete_listings_batch / bulk_remove_rows).

Read-only by default. BACKUP=yes also copies every affected row to a fresh backup tab (header + rows, values only) so the
removal that follows can be undone by hand - the only write this tool ever does.
"""
import datetime
import json
import os

import gspread
from oauth2client.service_account import ServiceAccountCredentials

import held_skus
import sheet_tabs
from retry_utils import with_retry

SHEET_NAME = "Arden_Full_Feed_Master"
HERE = os.path.dirname(os.path.abspath(__file__))
BACKUP = (os.getenv("BACKUP") or "").strip().lower() in ("1", "yes", "true")
ERROR_MARK = "sku appears on"


def main():
    creds = ServiceAccountCredentials.from_json_keyfile_dict(
        json.loads(os.environ["GOOGLE_CREDENTIALS"]),
        ["https://spreadsheets.google.com/feeds", "https://www.googleapis.com/auth/drive"])
    book = with_retry(lambda: gspread.authorize(creds).open(SHEET_NAME), what="sheet open", max_attempts=3)
    tabs = [sheet_tabs.product_sheet(book)]
    try:
        amz = book.worksheet(sheet_tabs.AMAZON_TAB)
        if amz.title != tabs[0].title:
            tabs.append(amz)
    except gspread.exceptions.WorksheetNotFound:
        pass

    rows_by_sku, headers, raw = {}, {}, {}
    for ws in tabs:
        values = with_retry(ws.get_all_values, what=f"read {ws.title}", max_attempts=3)
        head = [str(h).strip() for h in values[0]]
        headers[ws.title], raw[ws.title] = head, values
        ix = {k: head.index(k) for k in ("SKU", "Title", "Sync Status", "OnBuy Product Created") if k in head}

        def cell(r, k):
            i = ix.get(k)
            return str(r[i]).strip() if i is not None and i < len(r) else ""

        for n, r in enumerate(values[1:], start=2):
            sku = cell(r, "SKU").replace(",", "").strip()
            if sku:
                rows_by_sku.setdefault(sku, []).append(
                    (ws.title, n, cell(r, "Title")[:45], cell(r, "Sync Status"), cell(r, "OnBuy Product Created").upper() == "TRUE"))

    protected = held_skus.load_skus(os.path.join(HERE, "protected_skus.txt"))
    dups = {s: rs for s, rs in sorted(rows_by_sku.items()) if len(rs) > 1}
    stale = [(s, rs[0]) for s, rs in sorted(rows_by_sku.items()) if len(rs) == 1 and ERROR_MARK in rs[0][3].lower()]

    live = sum(1 for rs in dups.values() if any(r[4] for r in rs))
    held_n = sum(1 for s in dups if held_skus.is_held(s, protected))
    print(f"DUP-SKU PRODUCTS: {len(dups)} SKU(s) on {sum(len(rs) for rs in dups.values())} row(s); "
          f"{live} with a live listing; {held_n} protected (kept)")
    for sku, rs in dups.items():
        flagged = sum(1 for r in rs if ERROR_MARK in r[3].lower())
        held = held_skus.is_held(sku, protected)
        print(f"SKU {sku} x{len(rs)} rows, {flagged} flagged{' PROTECTED' if held else ''}")
        for tab, n, title, status, created in rs:
            print(f"    {tab} row {n} created={'Y' if created else 'n'} {title!r} | {status[:70]}")
        if not held:
            print(f"DUPSKU {sku}")

    print(f"\nSTALE ERROR, SKU unique again (self-heals on its next visit, NOT deleted): {len(stale)}")
    for sku, (tab, n, title, status, _c) in stale[:40]:
        print(f"    {tab} row {n} SKU {sku} {title!r} | {status[:70]}")

    if not BACKUP:
        return
    name = f"Removed {datetime.date.today().isoformat()} dup-SKU"
    to_back = [(t, n) for rs in dups.values() for (t, n, *_rest) in rs]
    widest = max((len(headers[t]) for t, _n in to_back), default=0)
    lines = [["Tab", "Row"] + ["" for _ in range(widest)]]
    for t, n in to_back:
        r = raw[t][n - 1]
        lines.append([t, str(n)] + [str(x) for x in r] + ["" for _ in range(widest - len(r))])
    try:
        bk = book.worksheet(name)
    except gspread.exceptions.WorksheetNotFound:
        bk = book.add_worksheet(title=name, rows=len(lines) + 10, cols=widest + 2)
    with_retry(lambda: bk.update("A1", lines, value_input_option="RAW"), what="backup write", max_attempts=3)
    print(f"\nBACKUP: {len(lines) - 1} row(s) copied to tab {name!r} (headers of each tab are on the tabs themselves)")


if __name__ == "__main__":
    main()
