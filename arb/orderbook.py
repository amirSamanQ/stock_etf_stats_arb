"""tsetmc BestLimits history -> order-book snapshots on a time grid.

`GET cdn.tsetmc.com/api/BestLimits/{insCode}/{YYYYMMDD}` returns
{"bestLimitsHistory": [{hEven, refID, number, pMeDem, qTitMeDem, zOrdMeDem,
                        pMeOf, qTitMeOf, zOrdMeOf, ...}, ...]}

Each record is the NEW STATE of one book row (`number`, 1 = best) at time `hEven`
(hhmmss, Tehran time). The book at an instant is, per row, the latest record at or
before that instant (ties broken by refID). A price of 0 means that side of the row
is empty -> NaN.
"""

from __future__ import annotations

import datetime as dt

import numpy as np
import pandas as pd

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
