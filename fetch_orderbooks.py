#!/usr/bin/env python3
"""Standalone, single file (needs only: pip install pandas numpy requests).

Step 1: download the intraday order books of the equity ETFs from tsetmc and
merge them on one 5-minute grid.

    python fetch_orderbooks.py                          # the last 120 days
    python fetch_orderbooks.py --start 2025-06-01 --end 2025-12-10
    python fetch_orderbooks.py --offline                # rebuild from the cache only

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
import threading
import time
from dataclasses import dataclass
from pathlib import Path
from urllib.parse import quote
from zoneinfo import ZoneInfo

import numpy as np
import pandas as pd
import requests


# ======================================================================
# funds
# ======================================================================


@dataclass(frozen=True)
class Fund:
    key: str
    symbol: str
    ins_code: str | None = None


FUNDS: list[Fund] = [
    Fund("atlas", "اطلس"),
    Fund("agas", "آگاس"),
    Fund("tekpad", "تکپاد"),
    Fund("hamoon", "هامون"),
    Fund("anar", "انار"),
    Fund("firouzeh", "فیروزه"),
]

_MAP = str.maketrans({"ي": "ی", "ى": "ی", "ك": "ک", "ۀ": "ه", "ة": "ه",
                      "‌": "", "‏": "", "‎": "", " ": ""})


def normalize(s: str) -> str:
    """tsetmc mixes Arabic (ي ك) and Persian (ی ک) letters and spacing."""
    return (s or "").translate(_MAP).strip()


def by_key(key: str) -> Fund:
    for f in FUNDS:
        if f.key == key or normalize(f.symbol) == normalize(key):
            return f
    raise KeyError(key)


# ======================================================================
# tsetmc client
# ======================================================================


log = logging.getLogger("fetch_orderbooks")

BASE_URL = "https://cdn.tsetmc.com/api"
TEHRAN = ZoneInfo("Asia/Tehran")

HEADERS = {
    "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64; rv:156.0) "
                  "Gecko/20100101 Firefox/156.0",
    "Accept": "application/json, text/plain, */*",
    "Accept-Language": "en-US,en;q=0.9",
    "Origin": "https://www.tsetmc.com",
    "Referer": "https://www.tsetmc.com/",
}


class TsetmcError(Exception):
    pass


class _RateLimiter:
    def __init__(self, per_sec: float):
        self.min_gap = 1.0 / per_sec
        self.lock = threading.Lock()
        self.last = 0.0

    def wait(self):
        with self.lock:
            gap = time.monotonic() - self.last
            if gap < self.min_gap:
                time.sleep(self.min_gap - gap)
            self.last = time.monotonic()


def today_tehran() -> dt.date:
    return dt.datetime.now(TEHRAN).date()


class Tsetmc:
    def __init__(self, cache_dir: str | Path | None = "data/raw", calls_per_sec: float = 2.0,
                 timeout: float = 20.0, attempts: int = 5):
        self.cache_dir = Path(cache_dir) if cache_dir else None
        self.http = requests.Session()
        self.limiter = _RateLimiter(calls_per_sec)
        self.timeout = timeout
        self.attempts = attempts

    # ------------------------------------------------------------ http
    def get(self, path: str):
        url = f"{BASE_URL}/{path.lstrip('/')}"
        err = None
        for i in range(self.attempts):
            self.limiter.wait()
            try:
                r = self.http.get(url, headers=HEADERS, timeout=self.timeout)
                if r.status_code == 200:
                    return r.json() if r.content.strip() else None
                err = f"HTTP {r.status_code}"
                if r.status_code not in (429, 500, 502, 503, 504):
                    break
            except (requests.RequestException, ValueError) as e:
                err = e
            time.sleep(min(30.0, 1.5 * 2 ** i))
        raise TsetmcError(f"GET {url} failed: {err}")

    # ------------------------------------------------------------ instruments
    def search(self, name: str) -> list[dict]:
        data = self.get(f"Instrument/GetInstrumentSearch/{quote(name)}")
        return (data or {}).get("instrumentSearch") or []

    def ins_code(self, symbol: str) -> str:
        """insCode of the instrument whose symbol equals `symbol` exactly. When several
        match (an old, delisted instrument with the same symbol), the active one
        (newest lastDate, if the API returns it) wins."""
        hits = [i for i in self.search(symbol)
                if normalize(i.get("lVal18AFC", "")) == normalize(symbol)]
        if not hits:
            raise TsetmcError(f"no tsetmc instrument with symbol {symbol!r}")
        hits.sort(key=lambda i: int(i.get("lastDate") or 0), reverse=True)
        if len(hits) > 1:
            log.warning("%s: %d instruments match, using %s (%s)", symbol, len(hits),
                        hits[0]["insCode"], hits[0].get("lVal30"))
        return str(hits[0]["insCode"])

    # ------------------------------------------------------------ calendar
    def trading_days(self, ins_code: str) -> list[dt.date]:
        """Dates of the instrument's daily records (ClosingPriceDailyList)."""
        data = self.get(f"ClosingPrice/GetClosingPriceDailyList/{ins_code}/0")
        out = set()
        for r in (data or {}).get("closingPriceDaily") or []:
            try:
                out.add(dt.datetime.strptime(str(int(r["dEven"])), "%Y%m%d").date())
            except (KeyError, TypeError, ValueError):
                continue
        return sorted(out)

    # ------------------------------------------------------------ order book
    def best_limits_raw(self, ins_code: str, day: dt.date, refresh: bool = False) -> dict:
        """BestLimits history of one day. Past days are cached as JSON (an empty day
        too, so it is not fetched again); today's partial book is never cached."""
        f = self.cache_dir / ins_code / f"{day:%Y%m%d}.json" if self.cache_dir else None
        if f is not None and f.exists() and not refresh:
            return json.loads(f.read_text(encoding="utf-8"))
        data = self.get(f"BestLimits/{ins_code}/{day:%Y%m%d}") or {}
        if f is not None and day < today_tehran():
            f.parent.mkdir(parents=True, exist_ok=True)
            f.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")
        return data


# ======================================================================
# order book
# ======================================================================


UPDATE_COLUMNS = ["ts", "level", "bid", "bid_vol", "ask", "ask_vol", "ref_id"]


def heven_to_seconds(h) -> np.ndarray:
    h = np.asarray(h, dtype="int64")
    return (h // 10000) * 3600 + (h // 100 % 100) * 60 + h % 100


def parse_best_limits(payload, day: dt.date) -> pd.DataFrame:
    """BestLimits JSON -> one row per level update, sorted by (ts, ref_id)."""
    recs = payload.get("bestLimitsHistory") if isinstance(payload, dict) else payload
    if not recs:
        return pd.DataFrame(columns=UPDATE_COLUMNS)
    df = pd.DataFrame(recs)
    base = pd.Timestamp(day)
    out = pd.DataFrame({
        "ts": (base + pd.to_timedelta(heven_to_seconds(df["hEven"]), unit="s")).as_unit("ns"),
        "level": df["number"].astype(int),
        "bid": df["pMeDem"].astype(float),
        "bid_vol": df["qTitMeDem"].astype(float),
        "ask": df["pMeOf"].astype(float),
        "ask_vol": df["qTitMeOf"].astype(float),
        "ref_id": df["refID"].astype("int64") if "refID" in df else 0,
    })
    for side in ("bid", "ask"):
        empty = ~(out[side] > 0)
        out.loc[empty, [side, f"{side}_vol"]] = np.nan
    return out.sort_values(["ts", "ref_id", "level"], kind="stable").reset_index(drop=True)


def day_grid(day: dt.date, start: str = "09:05", end: str = "12:30",
             freq: str = "5min") -> pd.DatetimeIndex:
    d = pd.Timestamp(day)
    return pd.date_range(d + pd.Timedelta(f"{start}:00"), d + pd.Timedelta(f"{end}:00"),
                         freq=freq, name="ts").as_unit("ns")


def snapshot_columns(levels: int) -> list[str]:
    cols = []
    for i in range(1, levels + 1):
        cols += [f"bid_{i}", f"bid_vol_{i}", f"ask_{i}", f"ask_vol_{i}"]
    return cols + ["mid", "spread_pct", "age_s"]


def snapshots(updates: pd.DataFrame, grid: pd.DatetimeIndex, levels: int = 5) -> pd.DataFrame:
    """The book at every grid time. Columns:
        bid_i, bid_vol_i, ask_i, ask_vol_i   i = 1..levels
        mid          (bid_1 + ask_1) / 2 when both sides are present, else NaN
        spread_pct   (ask_1 - bid_1) / mid * 100
        age_s        seconds since the last book update (any level) at or before t
    A grid time with no update at or before it (or a day without data) is all NaN."""
    out = pd.DataFrame(index=grid, columns=snapshot_columns(levels), dtype=float)
    if updates is None or len(updates) == 0:
        return out
    grid = pd.DatetimeIndex(grid).as_unit("ns")
    updates = updates.assign(ts=pd.to_datetime(updates["ts"]).dt.as_unit("ns"))
    left = pd.DataFrame({"ts": grid})
    for i in range(1, levels + 1):
        r = updates.loc[updates["level"] == i, ["ts", "bid", "bid_vol", "ask", "ask_vol"]]
        r = r.drop_duplicates("ts", keep="last")          # last refID of the same second
        m = pd.merge_asof(left, r, on="ts", direction="backward")
        for c in ("bid", "bid_vol", "ask", "ask_vol"):
            out[f"{c}_{i}"] = m[c].to_numpy(float)
    last = pd.merge_asof(left, updates[["ts"]].drop_duplicates().assign(upd=lambda x: x["ts"]),
                         on="ts", direction="backward")["upd"]
    out["age_s"] = (grid.to_series().reset_index(drop=True) - last).dt.total_seconds().to_numpy()
    two_sided = out["bid_1"].notna() & out["ask_1"].notna()
    out["mid"] = ((out["bid_1"] + out["ask_1"]) / 2).where(two_sided)
    out["spread_pct"] = ((out["ask_1"] - out["bid_1"]) / out["mid"] * 100).where(two_sided)
    return out


# ======================================================================
# fetch + merge
# ======================================================================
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
