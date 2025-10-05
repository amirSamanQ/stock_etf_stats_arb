# -*- coding: utf-8 -*-
import os, csv, time, json
from typing import Dict, Any, Optional, List
from datetime import datetime
from zoneinfo import ZoneInfo
import requests

# ---------- تنظیمات پایه ----------
TZ_TEHRAN    = ZoneInfo("Asia/Tehran")
BASE_DIR     = os.getcwd()
OUT_DIR      = os.path.join(BASE_DIR, "fund_data")
os.makedirs(OUT_DIR, exist_ok=True)

# زمان‌بندی و تنظیمات HTTP
INTERVAL_SEC = 10
MAX_CYCLES   = 0   # 0 = تا وقتی خودت متوقفش نکنی...
TIMEOUT_HTTP = 8.0
RETRIES_HTTP = 3

# ---------- نقشه صندوق‌ها (جایگزین با insCode واقعی) ----------
FUNDS_MAP = {
    "Shetab":    {"insCode": "64216772923447100"},     # شتاب
    "Moj":       {"insCode": "67141987086032267"},        # موج
    "Tavan": {"insCode": "41927452991671109"},    # توان جهش
    "Ahrom":     {"insCode": "17914401175772326"},
    "Jahesh":    {"insCode":"7681671915916933"},      # اهرم (در صورتی موجود)
}

# ---------- متد درخواست JSON با retries ----------
def http_get_json(url: str, headers: Optional[Dict[str,str]] = None,
                  timeout: float = TIMEOUT_HTTP, max_retries: int = RETRIES_HTTP) -> Optional[Dict[str,Any]]:
    err = None
    for attempt in range(1, max_retries + 1):
        try:
            r = requests.get(url, headers=headers or {}, timeout=timeout)
            if r.status_code != 200:
                err = f"HTTP {r.status_code}"
                time.sleep(min(10, 1.5**attempt))
                continue
            ct = r.headers.get("Content-Type","").lower()
            if "json" not in ct:
                return None
            return r.json()
        except Exception as e:
            err = e
            time.sleep(min(10, 1.5**attempt))
    print(f"[FAIL] GET exhausted: {url} | last_err={err}")
    return None

# ---------- خواندن NAV از API صندوق (ETF) ----------
def read_nav(ins_code: str) -> Optional[Dict[str, Any]]:
    url = f"https://cdn.tsetmc.com/api/Fund/GetETFByInsCode/{ins_code}"
    data = http_get_json(url)
    if not data or "etf" not in data:
        print(f"[WARN] Invalid NAV payload for {ins_code}")
        return None
    etf = data["etf"]
    nav = etf.get("pRedTran")
    deven = etf.get("deven")
    hEven = etf.get("hEven")
    if nav is None or not isinstance(deven, int) or not isinstance(hEven, int):
        print(f"[WARN] Missing NAV or timestamp in ETF data for {ins_code}")
        return None
    ds = f"{deven:08d}"
    ts = f"{hEven:06d}"
    dt = datetime.strptime(ds + ts, "%Y%m%d%H%M%S").replace(tzinfo=TZ_TEHRAN)
    return {"ts_iso": dt.isoformat(timespec="seconds"), "nav": float(nav)}

# ---------- خواندن OrderBook ----------
def read_orderbook(ins_code: str) -> Optional[Dict[str, Any]]:
    url = f"https://cdn.tsetmc.com/api/BestLimits/{ins_code}"
    data = http_get_json(url)
    if not data or "bestLimits" not in data or not isinstance(data["bestLimits"], list):
        print(f"[WARN] Invalid BestLimits payload for {ins_code}")
        return None
    bids, asks = [], []
    for row in data["bestLimits"]:
        try:
            pb = row.get("pMeDem"); qb = row.get("qTitMeDem")
            pa = row.get("pMeOf"); qa = row.get("qTitMeOf")
            if pb is not None and qb is not None:
                bids.append({"p": float(pb), "q": int(qb)})
            if pa is not None and qa is not None:
                asks.append({"p": float(pa), "q": int(qa)})
        except:
            continue
    if not bids and not asks:
        print(f"[WARN] No bids/asks for {ins_code}")
        return None
    now = datetime.now(TZ_TEHRAN).isoformat(timespec="seconds")
    top_bid = bids[0] if bids else {"p":0.0,"q":0}
    top_ask = asks[0] if asks else {"p":0.0,"q":0}
    return {
        "ts_iso": now,
        "bid": top_bid["p"],
        "bid_vol": top_bid["q"],
        "ask": top_ask["p"],
        "ask_vol": top_ask["q"]
    }

# ---------- ذخیره CSV با dedupe بر اساس timestamp ----------
def _ensure_dir(p):
    os.makedirs(p, exist_ok=True)

def _append_row(csv_path: str, header: List[str], row: List[Any], dedup_idx: int = 0):
    need_header = not os.path.exists(csv_path)
    if not need_header:
        try:
            with open(csv_path, "rb") as f:
                f.seek(0, os.SEEK_END)
                pos = f.tell()
                buf = b""
                while pos>0 and b"\n" not in buf:
                    step = min(1024, pos)
                    pos -= step
                    f.seek(pos)
                    buf = f.read(step) + buf
                last = buf.splitlines()[-1].decode("utf-8")
            if last.strip() and not last.startswith(header[0]):
                last_key = last.split(",")[dedup_idx]
                new_key = str(row[dedup_idx])
                if last_key == new_key:
                    # print(f"[SKIP] dup {new_key}")
                    return
        except:
            pass
    with open(csv_path, "a", newline="", encoding="utf-8") as f:
        w = csv.writer(f)
        if need_header:
            w.writerow(header)
        w.writerow(row)

def save_nav(symbol: str, nav: Dict[str,Any]):
    folder = os.path.join(OUT_DIR, symbol)
    _ensure_dir(folder)
    path = os.path.join(folder, "nav.csv")
    hdr = ["ts_iso","nav"]
    row = [nav["ts_iso"], f"{nav['nav']:.0f}"]
    _append_row(path, hdr, row, dedup_idx=0)

def save_ob(symbol: str, ob: Dict[str,Any]):
    folder = os.path.join(OUT_DIR, symbol)
    _ensure_dir(folder)
    path = os.path.join(folder, "ob.csv")
    hdr = ["ts_iso","bid","bid_vol","ask","ask_vol"]
    row = [
        ob["ts_iso"],
        f"{ob['bid']:.0f}", ob["bid_vol"],
        f"{ob['ask']:.0f}", ob["ask_vol"]
    ]
    _append_row(path, hdr, row, dedup_idx=0)

# ---------- حلقه اصلی ----------
def main():
    print("[INFO] Starting fund data logger...")
    symbols = list(FUNDS_MAP.keys())
    print(f"[INFO] Tracking funds: {symbols}")

    cycles = 0
    while True:
        start = time.time()
        for sym in symbols:
            insc = FUNDS_MAP[sym]["insCode"]
            nav = read_nav(insc)
            if nav:
                save_nav(sym, nav)
            ob = read_orderbook(insc)
            if ob:
                save_ob(sym, ob)
        cycles += 1
        if MAX_CYCLES and cycles >= MAX_CYCLES:
            print("[INFO] MAX_CYCLES reached; exiting.")
            break
        elapsed = time.time() - start
        if elapsed < INTERVAL_SEC:
            time.sleep(INTERVAL_SEC - elapsed)

if __name__ == "__main__":
    main()
