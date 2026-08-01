"""Price tracker for datacenter GPU candidates, built around the existing
gpu-candidates-r740xd-v2.xlsx valuation workbook (Assumptions -> Candidates
formula chain, see the workbook's own Legend tab for methodology).

The original workbook is READ-ONLY as far as this script is concerned - it is
never saved back. openpyxl cannot evaluate formulas, and re-saving a workbook
loaded through it strips the *cached* values of formula cells (Turn Latency
sec, $ x Latency, etc. would all read back as blank next time). So all new
pricing goes into a separate price_history.csv instead, and every report is
computed fresh by joining that CSV against the untouched workbook.

Ranking uses the cheapest known price across all sources per card, which is a
deliberate change from the original $ x Latency formula (that formula only
ever read the eBay column, even on rows where Facebook Marketplace/Amazon
were cheaper).
"""
import argparse
import csv
import datetime as dt
import json
from pathlib import Path

import openpyxl

BASE_DIR = Path(__file__).parent
WORKBOOK_PATH = BASE_DIR / "data" / "gpu-candidates-r740xd-v2.xlsx"
HISTORY_CSV = BASE_DIR / "data" / "price_history.csv"
HISTORY_HEADERS = ["timestamp", "card", "source", "price_usd", "note"]
CONFIG_PATH = BASE_DIR / "config.json"

SEED_SOURCES = {
    "Price USD E-Bay": "eBay",
    "Price USD Facebook Marketplace": "Facebook Marketplace",
    "Price USD Amazon": "Amazon",
}
SEED_TIMESTAMP = "2026-07 (seed)"


def load_candidates():
    """Read-only load of the original workbook - never saved, so cached formula values stay intact."""
    wb = openpyxl.load_workbook(WORKBOOK_PATH, data_only=True)
    ws = wb["Candidates"]
    header = [c.value for c in ws[1]]
    col_idx = {name: i for i, name in enumerate(header)}
    rows = []
    for row in ws.iter_rows(min_row=2, values_only=True):
        card = row[col_idx["Card"]]
        if card and not str(card).startswith("---"):
            rows.append((card, row))
    return col_idx, rows


def ensure_seeded():
    if HISTORY_CSV.exists():
        return
    col_idx, rows = load_candidates()
    skipped = []
    with HISTORY_CSV.open("w", newline="", encoding="utf-8") as f:
        writer = csv.writer(f)
        writer.writerow(HISTORY_HEADERS)
        for card, row in rows:
            for col_name, source_name in SEED_SOURCES.items():
                price = row[col_idx[col_name]]
                if price is None:
                    continue
                if not isinstance(price, (int, float)):
                    skipped.append((card, source_name, price))
                    continue
                writer.writerow([SEED_TIMESTAMP, card, source_name, price, "seeded from original workbook"])
    if skipped:
        print("Skipped non-numeric price cells while seeding (fix these in the source workbook if they matter):")
        for card, source_name, price in skipped:
            print(f"  {card} | {source_name} | {price!r}")


def read_history():
    ensure_seeded()
    with HISTORY_CSV.open(newline="", encoding="utf-8") as f:
        return list(csv.DictReader(f))


def load_config():
    """Optional - the tracker works fine standalone with no config.json at all."""
    if not CONFIG_PATH.exists():
        return {}
    return json.loads(CONFIG_PATH.read_text())


def send_ntfy(topic, title, message, url=None):
    import urllib.request

    headers = {"Title": title.encode("utf-8")}
    if url:
        headers["Click"] = url
    req = urllib.request.Request(
        f"https://ntfy.sh/{topic}", data=message.encode("utf-8"), headers=headers, method="POST"
    )
    urllib.request.urlopen(req, timeout=10)


def cmd_add(args):
    ensure_seeded()
    prior = latest_prices().get(args.card, {})
    prior_best = min((price for price, _ in prior.values()), default=None)

    timestamp = dt.datetime.now().strftime("%Y-%m-%d %H:%M")
    with HISTORY_CSV.open("a", newline="", encoding="utf-8") as f:
        writer = csv.writer(f)
        writer.writerow([timestamp, args.card, args.source, args.price, args.note or ""])
    print(f"Logged: {args.card} | {args.source} | ${args.price:.2f} @ {timestamp}")

    is_new_low = prior_best is None or args.price < prior_best
    topic = load_config().get("ntfy_topic")
    if is_new_low and topic:
        detail = f"was ${prior_best:.2f}" if prior_best is not None else "first price logged"
        send_ntfy(topic, f"New low: {args.card}", f"${args.price:.2f} on {args.source} ({detail})")


def latest_prices():
    """{card: {source: (price, timestamp)}} - last row per (card, source) wins,
    since rows are always appended in chronological order."""
    latest = {}
    for row in read_history():
        try:
            price = float(row["price_usd"])
        except (TypeError, ValueError):
            continue
        card = row["card"]
        if not card:
            continue
        latest.setdefault(card, {})[row["source"]] = (price, row["timestamp"])
    return latest


def cmd_report(args):
    col_idx, rows_data = load_candidates()
    prices = latest_prices()

    rows = []
    unpriced = []
    for card, row in rows_data:
        card_prices = prices.get(card, {})
        if not card_prices:
            unpriced.append(card)
            continue
        source, (price, as_of) = min(card_prices.items(), key=lambda kv: kv[1][0])
        latency = row[col_idx["Turn Latency sec"]]
        value = price * latency if isinstance(latency, (int, float)) else None
        rows.append({
            "card": card,
            "vram": row[col_idx["VRAM GB"]],
            "fits": row[col_idx["Fits R740xd 2U"]],
            "price": price,
            "source": source,
            "as_of": as_of,
            "latency": latency,
            "value": value,
        })

    if args.fits_only:
        rows = [r for r in rows if r["fits"] == "Yes"]

    rows.sort(key=lambda r: r["value"] if r["value"] is not None else float("inf"))

    print(f"{'Card':32} {'VRAM':>5} {'Fits':>6} {'Best $':>8}  {'Source':22} {'Latency s':>10} {'$ x Latency':>12}  As of")
    for r in rows[: args.top]:
        latency_str = f"{r['latency']:.2f}" if isinstance(r["latency"], (int, float)) else "n/a"
        value_str = f"{r['value']:.1f}" if r["value"] is not None else "n/a"
        print(f"{str(r['card'])[:32]:32} {str(r['vram']):>5} {str(r['fits']):>6} "
              f"{r['price']:>8.2f}  {r['source']:22} {latency_str:>10} {value_str:>12}  {r['as_of']}")

    if unpriced and not args.fits_only:
        shown = ", ".join(unpriced[:10])
        more = " ..." if len(unpriced) > 10 else ""
        print(f"\n{len(unpriced)} candidates with no price data yet (excluded from ranking): {shown}{more}")


def cmd_history(args):
    print(f"{'Timestamp':20} {'Source':22} {'Price':>10}  Note")
    found = False
    for row in read_history():
        if row["card"] == args.card:
            found = True
            print(f"{row['timestamp']:20} {row['source']:22} {float(row['price_usd']):>10.2f}  {row['note']}")
    if not found:
        print(f"No price history for {args.card!r}. Check the exact 'Card' spelling in the Candidates sheet.")


def main():
    parser = argparse.ArgumentParser(description="Track and re-rank GPU candidate prices")
    sub = parser.add_subparsers(dest="command", required=True)

    p_add = sub.add_parser("add", help="Log a new observed price")
    p_add.add_argument("card", help="Card name, must match the 'Card' column exactly")
    p_add.add_argument("source", help="e.g. eBay, Facebook Marketplace, Amazon, Reddit")
    p_add.add_argument("price", type=float)
    p_add.add_argument("--note", default="")
    p_add.set_defaults(func=cmd_add)

    p_report = sub.add_parser("report", help="Show current ranking by $ x Latency (cheapest known price per card)")
    p_report.add_argument("--top", type=int, default=15)
    p_report.add_argument("--fits-only", action="store_true", help="Only show cards that fit the R740xd 2U chassis")
    p_report.set_defaults(func=cmd_report)

    p_hist = sub.add_parser("history", help="Show price history for one card")
    p_hist.add_argument("card")
    p_hist.set_defaults(func=cmd_history)

    args = parser.parse_args()
    args.func(args)


if __name__ == "__main__":
    main()
