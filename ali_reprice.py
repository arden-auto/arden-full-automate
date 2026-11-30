"""One-off (2026-11-30): put the SEPARATE AliExpress sheet (CSV-upload listings) on the store's profit schedule.

The user's AliExpress products live on their own spreadsheet (SHEET_KEY) and reach OnBuy through CSV uploads,
so even_margins/audit never touch them. This tool:
  MODE=probe  - open the sheet, print tabs, headers and a few sample rows (no writes).
  MODE=dry    - compute each row's schedule price from its Cost Price (no writes); prints aggregates + samples.
  MODE=apply  - back the old values up to a new tab, write the new Selling Price (and Profit % when the column
                exists), then PUT the new price onto the live OnBuy listing by SKU (batches of 500, price only,
                stock untouched). SKUs OnBuy refuses land in out/onbuy_price_update.csv for the user's own
                CSV upload, together with every repriced row.

Pricing: the SAME rule as the main sheet - pricing.profit_percent_for(total_cost) under the repo's
PROFIT_SCHEDULE (20% everywhere, 120% when the base-schedule price lands under GBP 20), priced with the
sheet's own Fee % column when present, else the store's default fee model.
"""
import csv
import json
import os

import gspread
from oauth2client.service_account import ServiceAccountCredentials

import pricing
from onbuy_client import BASE_URL, OnBuyClient
from retry_utils import with_retry

MODE = (os.getenv("MODE") or "probe").strip().lower()
SHEET_KEY = (os.getenv("SHEET_KEY") or "").strip()
TAB = (os.getenv("TAB") or "").strip()
COST_COL = (os.getenv("COST_COL") or "Cost Price (£)").strip()
MAX_CHANGES = int(os.getenv("MAX_CHANGES") or "0")


def open_book():
    creds = ServiceAccountCredentials.from_json_keyfile_dict(
        json.loads(os.environ["GOOGLE_CREDENTIALS"]),
        ["https://spreadsheets.google.com/feeds", "https://www.googleapis.com/auth/drive"])
    return with_retry(lambda: gspread.authorize(creds).open_by_key(SHEET_KEY), what="sheet open", max_attempts=3)


def to_float(v):
    try:
        return float(str(v).replace(",", "").replace("£", "").strip() or 0)
    except (TypeError, ValueError):
        return 0.0


def main():
    book = open_book()
    tabs = book.worksheets()
    print(f"sheet '{book.title}': {len(tabs)} tab(s): {[w.title for w in tabs]}", flush=True)
    ws = book.worksheet(TAB) if TAB else tabs[0]
    values = ws.get_all_values()
    if not values:
        raise SystemExit("empty tab")
    header = [h.strip() for h in values[0]]
    print(f"tab '{ws.title}': {len(values) - 1} data row(s)")
    print(f"headers: {header}")
    if MODE == "probe":
        for row in values[1:4]:
            print("sample:", row[: min(len(row), 12)])
        return

    ix = {h: i for i, h in enumerate(header) if h}
    sku_col = next((h for h in header if h.lower() in ("sku", "seller sku", "product sku")), None)
    price_col = next((h for h in header if "selling price" in h.lower()), None)
    fee_col = next((h for h in header if h.lower().startswith("fee")), None)
    ship_col = next((h for h in header if "shipping cost" in h.lower()), None)
    if not sku_col or COST_COL not in ix or not price_col:
        raise SystemExit(f"columns not found: sku={sku_col} cost={COST_COL in ix} price={price_col}")
    print(f"using: SKU='{sku_col}' cost='{COST_COL}' + shipping='{ship_col}' price='{price_col}' fee='{fee_col}'")

    if MODE == "profitcol":
        # user 2026-11-30: "show profit percentages for all in a new column named Profit %" - the percent the
        # schedule gives each row's cost (what the reprice applied); rows with no SKU or no cost stay blank.
        col_name = "Profit %"
        if col_name in ix:
            pcol = ix[col_name] + 1
            print(f"column '{col_name}' already at position {pcol} - refreshing its values")
        else:
            pcol = len(header) + 1
            if pcol > ws.col_count:
                with_retry(lambda: ws.add_cols(1), what="add column", max_attempts=3)
            with_retry(lambda: ws.update_cell(1, pcol, col_name), what="profit header", max_attempts=3)
            print(f"column '{col_name}' created at position {pcol}")
        cells, filled = [], 0
        for rix, row in enumerate(values[1:], start=2):
            def cell(col):
                i = ix.get(col)
                return row[i] if i is not None and i < len(row) else ""
            sku = str(cell(sku_col)).strip()
            base = to_float(cell(COST_COL))
            ship = to_float(cell(ship_col)) if ship_col else 0.0
            val = ""
            if sku and base > 0:
                val = pricing.profit_percent_for(base + ship)
                filled += 1
            cells.append({"range": gspread.utils.rowcol_to_a1(rix, pcol), "values": [[val]]})
        for i in range(0, len(cells), 400):
            part = cells[i:i + 400]
            with_retry(lambda part=part: ws.batch_update(part, value_input_option="RAW"),
                       what="profit column write", max_attempts=5)
        print(f"Profit % written for {filled} row(s), blank on {len(cells) - filled} (no SKU / no cost)")
        return

    plan = []        # (row index 1-based, sku, cost, old price, new price, profit pct)
    skipped = 0
    for rix, row in enumerate(values[1:], start=2):
        def cell(col):
            i = ix.get(col)
            return row[i] if i is not None and i < len(row) else ""
        sku = str(cell(sku_col)).strip()
        base = to_float(cell(COST_COL))
        ship = to_float(cell(ship_col)) if ship_col else 0.0
        cost = base + ship           # the schedule's margin is on cost + shipping, like the main sheet
        old = to_float(cell(price_col))
        if not sku or base <= 0:
            skipped += 1
            continue
        pct = pricing.profit_percent_for(cost)
        fee = to_float(cell(fee_col)) if fee_col else 0.0
        if fee > 0:
            new = round(cost * (1 + pct / 100.0) / (1 - fee / 100.0), 2)
        else:
            new = pricing.price_for_profit(cost, pct)
        if new <= 0:
            skipped += 1
            continue
        if abs(new - old) >= 0.01:
            plan.append((rix, sku, cost, old, new, pct))
    lower = [p for p in plan if p[4] < p[3]]
    raise_ = [p for p in plan if p[4] > p[3]]
    print(f"rows to change: {len(plan)} (lower {len(lower)}, raise {len(raise_)}) | unchanged/skipped: {len(values) - 1 - len(plan)}")
    for p in plan[:8]:
        print(f"  e.g. row {p[0]} {p[1]}: {p[3]:.2f} -> {p[4]:.2f} (cost {p[2]:.2f}, {p[5]:.0f}%)")
    if MODE == "dry":
        print("DRY RUN - nothing written.")
        return
    if MAX_CHANGES and len(plan) > MAX_CHANGES:
        raise SystemExit(f"{len(plan)} changes > MAX_CHANGES {MAX_CHANGES} - stopping, nothing written")

    # --- backup tab, then write the new prices
    import datetime
    stamp = datetime.date.today().isoformat()
    bk_title = f"Repriced {stamp}"
    n = 1
    titles = {w.title for w in tabs}
    while bk_title in titles:
        n += 1
        bk_title = f"Repriced {stamp} ({n})"
    bk = book.add_worksheet(title=bk_title, rows=len(plan) + 1, cols=5)
    with_retry(lambda: bk.update("A1", [["Row", "SKU", "Old price", "New price", "Profit %"]] +
                                 [[p[0], p[1], p[3], p[4], p[5]] for p in plan], value_input_option="RAW"),
               what="backup tab", max_attempts=3)
    print(f"backup tab '{bk_title}': {len(plan)} row(s)")
    pcol = ix[price_col] + 1
    updates = [{"range": gspread.utils.rowcol_to_a1(p[0], pcol), "values": [[p[4]]]} for p in plan]
    for i in range(0, len(updates), 400):
        part = updates[i:i + 400]
        with_retry(lambda part=part: ws.batch_update(part, value_input_option="USER_ENTERED"),
                   what="price write", max_attempts=5)
    print(f"wrote {len(updates)} price cell(s) to '{ws.title}'")

    # --- push to OnBuy by SKU (price only)
    onbuy = OnBuyClient()
    if not onbuy.authenticate():
        raise SystemExit("OnBuy auth failed")
    ok, refused = 0, []
    items = [{"sku": p[1], "price": f"{p[4]:.2f}", "boost_marketing_commission": 0} for p in plan]
    for i in range(0, len(items), 500):
        chunk = items[i:i + 500]
        resp = onbuy._send("PUT", f"{BASE_URL}/listings/by-sku",
                           what=f"ali reprice ({len(chunk)} SKUs)",
                           json={"site_id": onbuy.site_id, "seller_id": onbuy.seller_id, "listings": chunk},
                           timeout=180)
        body = resp.json() if resp.status_code == 200 else {}
        results = body.get("results") if isinstance(body, dict) else None
        if not isinstance(results, list):
            print(f"chunk {i // 500 + 1}: HTTP {resp.status_code} - counting all {len(chunk)} as refused")
            refused.extend(c["sku"] for c in chunk)
            continue
        for r in results:
            if isinstance(r, dict) and r.get("error"):
                refused.append(str(r.get("sku")))
            else:
                ok += 1
    print(f"OnBuy push: {ok} updated, {len(refused)} refused by SKU")

    os.makedirs("out", exist_ok=True)
    refused_set = set(refused)
    with open("out/onbuy_price_update.csv", "w", newline="", encoding="utf-8") as fh:
        w = csv.writer(fh)
        w.writerow(["sku", "price", "updated_via_api"])
        for p in plan:
            w.writerow([p[1], f"{p[4]:.2f}", "no" if p[1] in refused_set else "yes"])
    with open("out/refused_skus.txt", "w", encoding="utf-8") as fh:
        fh.write("\n".join(refused))
    print(f"out/onbuy_price_update.csv: {len(plan)} row(s) | out/refused_skus.txt: {len(refused)}")


if __name__ == "__main__":
    main()
