#!/usr/bin/env python3
"""
Test whether full daily price history can be downloaded from Kibot for free.

Uses only Kibot's documented free "guest" account (api-access.html: "The free
guest account is open to anyone and returns daily (end-of-day) data for US
stocks and ETFs"). No paid subscription, no signup.

API docs: http://www.kibot.com/api/history-request.html
"""

import csv
import io
import sys
import time
import urllib.parse
import urllib.request
from datetime import datetime

# ---------------------------------------------------------------- config ---
TICKERS = ["AAPL", "MSFT", "SPY", "QQQ"]

FIRST_TRADE = {
    "AAPL": "1980-12-12",
    "MSFT": "1986-03-13",
    "SPY": "1993-01-29",
    "QQQ": "1999-03-10",
}

API = "https://api.kibot.com/"
USER = "guest"
PASSWORD = "guest"
START = "01/01/1900"          # earliest date available per guest authorizations
REQUEST_PAUSE = 2.0           # docs advise 100-500ms; be well above that
TIMEOUT = 120
OUT_DIR = "data"


# ------------------------------------------------------------------ http ---
def api_get(**params):
    """GET the Kibot API. Kibot returns errors as HTTP 200 with the error in
    the body, so the caller must inspect the text."""
    url = API + "?" + urllib.parse.urlencode(params)
    req = urllib.request.Request(url, headers={"User-Agent": "kibot-daily-test/1.0"})
    with urllib.request.urlopen(req, timeout=TIMEOUT) as resp:
        return resp.read().decode("utf-8", errors="replace")


def is_error(text):
    """Kibot error bodies start with a 3-digit status code and a message."""
    head = text.lstrip()[:4]
    return len(head) >= 3 and head[:3].isdigit() and not head[:3].startswith("20")


def login():
    body = api_get(action="login", user=USER, password=PASSWORD)
    if not body.lstrip().startswith("200"):
        raise SystemExit(f"Kibot login failed. Exact response:\n{body}")
    return body


def fetch_daily(symbol, unadjusted=False):
    params = {
        "action": "history",
        "symbol": symbol,
        "interval": "daily",
        "startdate": START,
        "user": USER,
        "password": PASSWORD,
    }
    if unadjusted:
        params["unadjusted"] = "1"
    body = api_get(**params)
    if is_error(body):
        raise RuntimeError(f"{symbol}: Kibot returned: {body.strip()[:200]}")
    return body


# ------------------------------------------------------------------ parse ---
def parse(body):
    """Kibot daily CSV has no header: date,open,high,low,close,volume."""
    rows = []
    for rec in csv.reader(io.StringIO(body)):
        if len(rec) < 6:
            continue
        try:
            d = datetime.strptime(rec[0], "%m/%d/%Y").date()
        except ValueError:
            continue
        try:
            o, h, l, c = (float(rec[1]), float(rec[2]), float(rec[3]), float(rec[4]))
            v = float(rec[5] or 0)
        except ValueError:
            o = h = l = c = v = None
        rows.append({"date": d, "open": o, "high": h, "low": l, "close": c, "volume": v})
    return rows


def check(symbol, rows):
    """Data-quality checks: duplicates, zero/missing prices, start-date gap."""
    issues = []

    dates = [r["date"] for r in rows]
    dupes = {d for d in dates if dates.count(d) > 1} if len(dates) < 20000 else set()
    if dupes:
        issues.append(f"{len(dupes)} duplicate date(s), e.g. {sorted(dupes)[0]}")

    if dates != sorted(dates):
        issues.append("dates not in ascending order")

    bad = [r for r in rows if None in (r["open"], r["high"], r["low"], r["close"])]
    if bad:
        issues.append(f"{len(bad)} row(s) with unparseable prices, e.g. {bad[0]['date']}")

    zero = [r for r in rows
            if r["close"] is not None and min(r["open"], r["high"], r["low"], r["close"]) <= 0]
    if zero:
        issues.append(f"{len(zero)} row(s) with zero/negative price, e.g. {zero[0]['date']}")

    zvol = [r for r in rows if r["volume"] == 0]
    if zvol:
        issues.append(f"{len(zvol)} row(s) with zero volume, e.g. {zvol[0]['date']}")

    # Largest calendar gap between consecutive bars (weekends/holidays are normal).
    worst, worst_at = 0, None
    for a, b in zip(dates, dates[1:]):
        gap = (b - a).days
        if gap > worst:
            worst, worst_at = gap, a
    if worst > 10:
        issues.append(f"largest gap {worst} calendar days after {worst_at}")

    expected = datetime.strptime(FIRST_TRADE[symbol], "%Y-%m-%d").date()
    delta = (dates[0] - expected).days
    if delta > 0:
        issues.append(f"starts {delta} day(s) after first trading day {expected}")
    elif delta < 0:
        issues.append(f"starts {-delta} day(s) BEFORE first trading day {expected}")

    return issues, delta


def adjusted_flag(symbol, adj_rows):
    """Compare default output against &unadjusted=1 to see if default is adjusted."""
    try:
        raw_rows = parse(fetch_daily(symbol, unadjusted=True))
    except Exception as e:
        return f"unknown ({e})"
    if not raw_rows:
        return "unknown (no unadjusted data)"
    raw = {r["date"]: r["close"] for r in raw_rows}
    diffs = [abs(r["close"] - raw[r["date"]])
             for r in adj_rows
             if r["date"] in raw and r["close"] is not None and raw[r["date"]] is not None]
    if not diffs:
        return "unknown (no overlap)"
    if max(diffs) > 0.01:
        return "yes (differs from unadjusted)"
    return "no (identical to unadjusted)"


# ------------------------------------------------------------------- main ---
def main():
    import os
    os.makedirs(OUT_DIR, exist_ok=True)

    print("Logging in to Kibot as the documented free guest account...")
    print(login().strip())
    print()

    results, failures = [], []

    for i, symbol in enumerate(TICKERS):
        if i:
            time.sleep(REQUEST_PAUSE)
        print(f"Downloading {symbol} daily history from {START}...", flush=True)
        try:
            rows = parse(fetch_daily(symbol))
        except Exception as e:
            print(f"  FAILED: {e}")
            failures.append((symbol, str(e)))
            continue

        if not rows:
            failures.append((symbol, "empty response"))
            print("  FAILED: empty response")
            continue

        path = os.path.join(OUT_DIR, f"{symbol}.csv")
        with open(path, "w", newline="") as f:
            w = csv.writer(f)
            w.writerow(["date", "open", "high", "low", "close", "volume"])
            for r in rows:
                w.writerow([r["date"].isoformat(), r["open"], r["high"],
                            r["low"], r["close"], r["volume"]])
        print(f"  {len(rows)} rows -> {path}")

        time.sleep(REQUEST_PAUSE)
        adj = adjusted_flag(symbol, rows)
        issues, delta = check(symbol, rows)
        results.append({
            "ticker": symbol, "first": rows[0]["date"], "last": rows[-1]["date"],
            "rows": len(rows), "adjusted": adj, "issues": issues, "delta": delta,
        })

    if not results:
        print("\nNo data downloaded.")
        for s, e in failures:
            print(f"  {s}: {e}")
        return 1

    print("\n" + "=" * 100)
    print(f"{'TICKER':<8}{'FIRST DATE':<13}{'LAST DATE':<13}{'ROWS':>8}  {'SPLIT/DIV ADJUSTED':<30}")
    print("=" * 100)
    for r in results:
        print(f"{r['ticker']:<8}{str(r['first']):<13}{str(r['last']):<13}{r['rows']:>8}  {r['adjusted']:<30}")
    print("=" * 100)

    print("\nFIRST DATE vs FIRST TRADING DAY")
    print("-" * 100)
    for r in results:
        exp = FIRST_TRADE[r["ticker"]]
        mark = "OK (exact match)" if r["delta"] == 0 else f"GAP: {r['delta']:+d} days"
        print(f"{r['ticker']:<8}got {str(r['first']):<13}expected {exp:<13}{mark}")

    print("\nDATA-QUALITY FLAGS")
    print("-" * 100)
    for r in results:
        if r["issues"]:
            print(f"{r['ticker']}:")
            for it in r["issues"]:
                print(f"    - {it}")
        else:
            print(f"{r['ticker']}: no duplicates, no zero/missing prices, no unexpected gaps")

    if failures:
        print("\nFAILURES")
        for s, e in failures:
            print(f"  {s}: {e}")

    api_get(action="logout")
    return 0


if __name__ == "__main__":
    sys.exit(main())
