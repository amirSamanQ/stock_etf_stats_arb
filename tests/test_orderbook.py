import datetime as dt
import json
import sys
from pathlib import Path

import numpy as np
import pandas as pd

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from arb.funds import FUNDS, by_key, normalize  # noqa: E402
from arb.orderbook import day_grid, parse_best_limits, snapshots  # noqa: E402

DAY = dt.date(2025, 11, 2)


def rec(h, level, bid, bq, ask, aq, ref=0):
    return {"hEven": h, "number": level, "pMeDem": bid, "qTitMeDem": bq,
            "pMeOf": ask, "qTitMeOf": aq, "refID": ref}


def test_fixture_parses():
    raw = json.loads((ROOT / "tests/fixtures/best_limits.json").read_text())
    u = parse_best_limits(raw, DAY)
    assert len(u) == 8
    assert u["ts"].iloc[0] == pd.Timestamp("2025-11-02 06:01:28")
    snap = snapshots(u, day_grid(DAY), levels=5)
    # the 08:45:01 update (pre-opening, locked book 1480/1480) is the book in force
    assert snap["bid_1"].iloc[0] == 1480 and snap["ask_1"].iloc[0] == 1480
    assert snap["bid_2"].iloc[0] == 1465 and snap["ask_2"].iloc[0] == 1487
    assert snap["bid_4"].iloc[0] == 1450                      # level 4 unchanged since 06:01
    assert snap["spread_pct"].iloc[0] == 0


def test_latest_update_at_or_before_grid_time():
    raw = {"bestLimitsHistory": [
        rec(84500, 1, 100, 10, 110, 5, ref=1),
        rec(90300, 1, 101, 10, 109, 5, ref=2),
        rec(90500, 1, 102, 10, 108, 5, ref=3),      # exactly on 09:05 -> used
        rec(90500, 1, 103, 10, 108, 5, ref=4),      # same second, later refID wins
        rec(90501, 1, 999, 10, 1000, 5, ref=5),     # after 09:05 -> not used at 09:05
    ]}
    snap = snapshots(parse_best_limits(raw, DAY), day_grid(DAY, "09:00", "09:10"), levels=1)
    assert list(snap["bid_1"]) == [100, 103, 999]
    assert snap["age_s"].tolist() == [15 * 60, 0, 299]


def test_empty_side_and_empty_day_are_nan():
    raw = {"bestLimitsHistory": [rec(90000, 1, 0, 0, 110, 5)]}   # no bids
    snap = snapshots(parse_best_limits(raw, DAY), day_grid(DAY), levels=1)
    assert snap["bid_1"].isna().all() and (snap["ask_1"] == 110).all()
    assert snap["mid"].isna().all()
    empty = snapshots(parse_best_limits({}, DAY), day_grid(DAY), levels=2)
    assert len(empty) == 42 and empty.isna().all().all()


def test_grid_is_09_05_to_12_30():
    g = day_grid(DAY)
    assert g[0] == pd.Timestamp("2025-11-02 09:05") and g[-1] == pd.Timestamp("2025-11-02 12:30")
    assert len(g) == 42


def test_symbols():
    assert normalize("آگاس") == normalize("آگاس")
    assert by_key("انار").key == "anar" and by_key("تكپاد").key == "tekpad"   # Arabic ك
    assert len(FUNDS) == 6


def test_pipeline_offline(tmp_path):
    """Full step 1 from a synthetic cache: a missing fund-day becomes NaN rows."""
    from scripts_import import fetch_orderbooks as fo
    out = tmp_path / "data"
    codes = {f.key: str(1000 + i) for i, f in enumerate(FUNDS)}
    days = [dt.date(2025, 11, 1), dt.date(2025, 11, 2), dt.date(2025, 11, 3)]
    rng = np.random.default_rng(0)
    for f in FUNDS:
        for d in days:
            if f.key == "anar" and d == days[1]:
                continue                                    # anar: no data on day 2
            recs = []
            for k, m in enumerate(range(9 * 60, 12 * 60 + 30, 7)):
                h = (m // 60) * 10000 + (m % 60) * 100
                p = int(1000 + rng.integers(-5, 5))
                for lvl in range(1, 6):
                    recs.append(rec(h, lvl, p - lvl, 100, p + lvl, 100, ref=k * 10 + lvl))
            p_ = out / "raw" / codes[f.key] / f"{d:%Y%m%d}.json"
            p_.parent.mkdir(parents=True, exist_ok=True)
            p_.write_text(json.dumps({"bestLimitsHistory": recs}))
    args = ["--offline", "--out-dir", str(out), "--start", "2025-11-01", "--end", "2025-11-03"]
    for f in FUNDS:
        args += ["--ins-code", f"{f.key}={codes[f.key]}"]
    fo.main(args)
    wide = pd.read_csv(out / "orderbook_5min_wide.csv")
    assert len(wide) == 3 * 42
    assert "atlas_bid_1" in wide and "firouzeh_ask_vol_5" in wide
    day2 = wide["date"] == "2025-11-02"
    assert wide.loc[day2, "anar_mid"].isna().all()
    assert wide.loc[~day2, "anar_mid"].notna().all()
    assert wide["atlas_mid"].notna().all()
