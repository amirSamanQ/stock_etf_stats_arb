"""Minimal cdn.tsetmc.com client (adapted from iranmarket.tsetmc in fixed-income-hft).

    c = Tsetmc(cache_dir="data/raw")
    code = c.ins_code("اطلس")
    days = c.trading_days(code)                 # dates with a daily record
    raw  = c.best_limits_raw(code, date(2025, 11, 2))   # cached on disk

tsetmc only answers from Iranian IP addresses: run this from inside Iran.
"""

from __future__ import annotations

import datetime as dt
import json
import logging
import threading
import time
from pathlib import Path
from urllib.parse import quote
from zoneinfo import ZoneInfo

import requests

from arb.funds import normalize

log = logging.getLogger("arb.tsetmc")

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
