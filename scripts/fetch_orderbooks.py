#!/usr/bin/env python3
"""Step 1: download the intraday order books of the equity ETFs from tsetmc and
merge them on one 5-minute grid.

    python scripts/fetch_orderbooks.py                          # the last 120 days
    python scripts/fetch_orderbooks.py --start 2025-06-01 --end 2025-12-10
    python scripts/fetch_orderbooks.py --offline                # rebuild from the cache only

For every market day and every grid time (default 09:05, 09:10, ..., 12:30 Tehran)
it takes the order book in force at that moment (the latest update at or before it).
A fund without data at that time (no trading that day, halted, not yet listed,
request failed, no book update yet) gets NaN.

Output (in --out-dir, default data/):
  raw/<insCode>/<YYYYMMDD>.json    the tsetmc answers (cache; past days only)
  instruments.json                 symbol -> insCode used
  orderbook_5min_long.csv          ts, date, fund, symbol, bid_1.., ask_1.., mid, spread_pct, age_s
  orderbook_5min_wide.csv          ts, date, <fund>_<column> for every fund (the merged table)
  coverage_5min.csv                per fund and day: bars with a two-sided book

tsetmc only answers from Iranian IP addresses.
"""

from __future__ import annotations

import argparse
import datetime as dt
import json
import logging
import sys
from pathlib import Path

import pandas as pd

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from arb.funds import FUNDS, Fund, by_key  # noqa: E402
from arb.orderbook import day_grid, parse_best_limits, snapshot_columns, snapshots  # noqa: E402
from arb.tsetmc import Tsetmc, TsetmcError, today_tehran  # noqa: E402

log = logging.getLogger("fetch_orderbooks")


def parse_args(argv=None):
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--start", type=dt.date.fromisoformat, help="first day (YYYY-MM-DD, Gregorian)")
    ap.add_argument("--end", type=dt.date.fromisoformat, help="last day (default: today, Tehran)")
    ap.add_argument("--days", type=int, default=120, help="calendar days back when --start is not given")
    ap.add_argument("--funds", default=",".join(f.key for f in FUNDS),
                    help="comma-separated fund keys or symbols")
    ap.add_argument("--ins-code", action="append", default=[], metavar="FUND=CODE",
                    help="fix a fund's insCode instead of looking it up (repeatable)")
    ap.add_argument("--freq", default="5min")
    ap.add_argument("--grid-start", default="09:05", help="first grid time (HH:MM)")
    ap.add_argument("--grid-end", default="12:30", help="last grid time (HH:MM)")
    ap.add_argument("--levels", type=int, default=5, choices=range(1, 6))
    ap.add_argument("--out-dir", default="data")
    ap.add_argument("--offline", action="store_true", help="no network: use the cached JSON only")
    ap.add_argument("--refresh", action="store_true", help="re-download cached days")
    ap.add_argument("--rate", type=float, default=2.0, help="requests per second")
    return ap.parse_args(argv)


# ---------------------------------------------------------------- instruments
def resolve_codes(client: Tsetmc, funds: list[Fund], overrides: dict, path: Path,
                  offline: bool) -> dict[str, str]:
    saved = json.loads(path.read_text(encoding="utf-8")) if path.exists() else {}
    codes = {}
    for f in funds:
        code = overrides.get(f.key) or f.ins_code or saved.get(f.key, {}).get("ins_code")
        if not code and not offline:
            code = client.ins_code(f.symbol)
        if not code:
            raise SystemExit(f"no insCode for {f.key} ({f.symbol}): pass --ins-code {f.key}=CODE")
        codes[f.key] = str(code)
        saved[f.key] = {"symbol": f.symbol, "ins_code": str(code)}
        log.info("%-9s %-7s insCode %s", f.key, f.symbol, code)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(saved, ensure_ascii=False, indent=1), encoding="utf-8")
    return codes


# ---------------------------------------------------------------- calendar
def market_days(client: Tsetmc, codes: dict, start: dt.date, end: dt.date, raw_dir: Path,
                offline: bool) -> list[dt.date]:
    """Union of the days on which any of the funds has a daily record. Offline: the
    days in the cache. Fallback: Saturday..Wednesday."""
    days: set[dt.date] = set()
    for key, code in codes.items():
        if offline:
            for p in (raw_dir / code).glob("*.json"):
                days.add(dt.datetime.strptime(p.stem, "%Y%m%d").date())
            continue
        try:
            days.update(client.trading_days(code))
        except TsetmcError as e:
            log.warning("calendar of %s failed: %s", key, e)
    days = {d for d in days if start <= d <= end}
    if days and not offline and end == today_tehran() and end.weekday() not in (3, 4):
        days.add(end)                       # today's session may have no daily record yet
    if not days:
        log.warning("no calendar from tsetmc; using Saturday..Wednesday")
        days = {start + dt.timedelta(n) for n in range((end - start).days + 1)}
        days = {d for d in days if d.weekday() not in (3, 4)}      # Thu, Fri
    return sorted(days)


# ---------------------------------------------------------------- build
def build(client: Tsetmc, codes: dict, funds: list[Fund], days: list[dt.date], a,
          offline: bool) -> tuple[pd.DataFrame, list[tuple]]:
    parts, failures = [], []
    raw_dir = Path(a.out_dir) / "raw"
    for n, day in enumerate(days, 1):
        grid = day_grid(day, a.grid_start, a.grid_end, a.freq)
        for f in funds:
            code = codes[f.key]
            try:
                if offline:
                    p = raw_dir / code / f"{day:%Y%m%d}.json"
                    raw = json.loads(p.read_text(encoding="utf-8")) if p.exists() else {}
                else:
                    raw = client.best_limits_raw(code, day, refresh=a.refresh)
                snap = snapshots(parse_best_limits(raw, day), grid, a.levels)
            except Exception as e:                   # noqa: BLE001 — one day must not stop all
                failures.append((f.key, day.isoformat(), str(e)))
                log.error("%s %s: %s", f.key, day, e)
                snap = snapshots(None, grid, a.levels)
            parts.append(snap.reset_index().assign(date=day.isoformat(), fund=f.key,
                                                   symbol=f.symbol))
        n_ok = sum(p["mid"].notna().any() for p in parts[-len(funds):])
        log.info("[%d/%d] %s: %d/%d funds with a two-sided book", n, len(days), day, n_ok,
                 len(funds))
    cols = ["ts", "date", "fund", "symbol"] + snapshot_columns(a.levels)
    long = pd.concat(parts, ignore_index=True)[cols] if parts else pd.DataFrame(columns=cols)
    return long, failures


def to_wide(long: pd.DataFrame, funds: list[Fund], levels: int) -> pd.DataFrame:
    """One row per grid time, `<fund>_<column>` for every fund (NaN where missing)."""
    values = snapshot_columns(levels)
    w = long.pivot(index=["ts", "date"], columns="fund", values=values)
    w = w.reindex(columns=pd.MultiIndex.from_product([values, [f.key for f in funds]]))
    w.columns = [f"{fund}_{col}" for col, fund in w.columns]
    order = [f"{f.key}_{c}" for f in funds for c in values]
    return w[order].sort_index().reset_index()


def coverage(long: pd.DataFrame) -> pd.DataFrame:
    g = long.assign(two_sided=long["mid"].notna(), any_book=long["bid_1"].notna() | long["ask_1"].notna())
    return (g.groupby(["fund", "date"])
             .agg(bars=("ts", "size"), any_book=("any_book", "sum"), two_sided=("two_sided", "sum"),
                  median_spread_pct=("spread_pct", "median"))
             .reset_index())


def main(argv=None):
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s",
                        datefmt="%H:%M:%S")
    a = parse_args(argv)
    end = a.end or today_tehran()
    start = a.start or end - dt.timedelta(days=a.days)
    funds = [by_key(k.strip()) for k in a.funds.split(",") if k.strip()]
    overrides = dict(s.split("=", 1) for s in a.ins_code)
    overrides = {by_key(k).key: v for k, v in overrides.items()}
    out = Path(a.out_dir)
    client = Tsetmc(cache_dir=out / "raw", calls_per_sec=a.rate)

    codes = resolve_codes(client, funds, overrides, out / "instruments.json", a.offline)
    days = market_days(client, codes, start, end, out / "raw", a.offline)
    log.info("%d market days %s .. %s, %d funds, grid %s-%s every %s", len(days),
             days[0] if days else "-", days[-1] if days else "-", len(funds),
             a.grid_start, a.grid_end, a.freq)

    long, failures = build(client, codes, funds, days, a, a.offline)
    wide = to_wide(long, funds, a.levels)
    cov = coverage(long)

    tag = a.freq
    long.to_csv(out / f"orderbook_{tag}_long.csv", index=False, encoding="utf-8-sig")
    wide.to_csv(out / f"orderbook_{tag}_wide.csv", index=False, encoding="utf-8-sig")
    cov.to_csv(out / f"coverage_{tag}.csv", index=False, encoding="utf-8-sig")
    if failures:
        pd.DataFrame(failures, columns=["fund", "date", "error"]).to_csv(
            out / f"failures_{tag}.csv", index=False, encoding="utf-8-sig")

    summary = (cov.groupby("fund")[["bars", "two_sided"]].sum()
                  .assign(two_sided_pct=lambda x: (100 * x.two_sided / x.bars).round(1)))
    print(f"\n{len(wide)} grid rows x {len(funds)} funds -> {out / f'orderbook_{tag}_wide.csv'}")
    print(summary.reindex([f.key for f in funds]).to_string())
    if failures:
        print(f"{len(failures)} fund-days failed -> {out / f'failures_{tag}.csv'}")


if __name__ == "__main__":
    try:
        main()
    except TsetmcError as e:
        sys.exit(f"tsetmc request failed: {e}\n(tsetmc answers only from Iranian IP addresses; "
                 f"with a VPN on, turn it off)")
