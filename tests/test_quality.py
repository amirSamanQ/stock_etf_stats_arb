import importlib.util
import sys
from pathlib import Path

import numpy as np
import pandas as pd

ROOT = Path(__file__).resolve().parents[1]
_spec = importlib.util.spec_from_file_location("check_quality", ROOT / "check_quality.py")
cq = importlib.util.module_from_spec(_spec)
sys.modules["check_quality"] = cq
_spec.loader.exec_module(cq)

DAYS = ["2025-11-01", "2025-11-02", "2025-11-03", "2025-11-04", "2025-11-05"]


def make_wide(funds=("a", "b", "c")):
    """5 days x 42 bars, every fund a tight two-sided book updated every bar."""
    rows = []
    for d in DAYS:
        for t in pd.date_range(f"{d} 09:05", f"{d} 12:30", freq="5min"):
            rows.append({"ts": t, "date": d})
    w = pd.DataFrame(rows)
    for k, f in enumerate(funds):
        mid = 1000.0 * (k + 1) + np.arange(len(w)) % 3
        cols = {}
        for i in range(1, 3):
            cols[f"{f}_bid_{i}"] = mid - i
            cols[f"{f}_bid_vol_{i}"] = 100.0
            cols[f"{f}_ask_{i}"] = mid + i
            cols[f"{f}_ask_vol_{i}"] = 100.0
        cols[f"{f}_mid"] = mid
        cols[f"{f}_spread_pct"] = 2 / mid * 100
        cols[f"{f}_age_s"] = 10.0
        w = w.assign(**cols)
    return w


def day(w, d):
    return w["date"] == d


def test_clean_data_passes():
    res = cq.run(make_wide(), cq.Thresholds())
    s = res["summary"].set_index("fund")
    assert (s["overall"] == "PASS").all()
    assert (s["usable_bars_pct"] == 100).all()
    assert res["issues"].empty


def test_planted_problems_are_found():
    w = make_wide()
    # day 2: fund b has no data at all
    for c in [c for c in w.columns if c.startswith("b_")]:
        w.loc[day(w, DAYS[1]), c] = np.nan
    # day 3: market closed -> every fund repeats an old book, no update after 08:30
    w.loc[day(w, DAYS[2]), ["a_age_s", "b_age_s", "c_age_s"]] = 20000.0
    # day 4: fund a sell queue all day: bid far away -> spread 40 %
    m = day(w, DAYS[3])
    w.loc[m, "a_bid_1"] = 600.0
    w.loc[m, "a_spread_pct"] = 40.0
    # day 4: fund c one crossed bar and one spike
    i = w.index[m][5]
    w.loc[i, "c_bid_1"] = w.loc[i, "c_ask_1"] + 5
    j = w.index[m][10]
    w.loc[j, "c_mid"] = w.loc[j, "c_mid"] * 1.2
    # day 5: fund a split 1:3
    m5 = day(w, DAYS[4])
    for c in [c for c in w.columns if c.startswith("a_") and ("bid_" in c or "ask_" in c or c == "a_mid")
              and "vol" not in c]:
        w.loc[m5, c] = w.loc[m5, c] / 3

    res = cq.run(w, cq.Thresholds())
    fd = res["fund_day"].set_index(["fund", "date"])["status"]
    assert fd[("b", DAYS[1])] == "no_data"
    assert (fd.xs(DAYS[2], level="date") == "market_closed").all()
    assert fd[("a", DAYS[3])] == "no_usable"
    assert fd[("c", DAYS[3])] == "partial"
    iss = res["issues"]
    assert ((iss.check == "B1") & (iss.fund == "c")).sum() == 1
    assert ((iss.check == "P3") & (iss.fund == "c")).sum() == 1
    p2 = iss[(iss.check == "P2") & (iss.fund == "a")]
    assert len(p2) == 1 and "split 1:3" in p2.detail.iloc[0] and p2.date.iloc[0] == DAYS[4]
    assert res["closed"] == [DAYS[2]]
    s = res["summary"].set_index("fund")
    assert s.loc["c", "grade_book"] == "FAIL"
    assert s.loc["a", "no_usable_days"] == 1


def test_identical_funds_flagged():
    w = make_wide(("a", "b"))
    for c in [c for c in w.columns if c.startswith("a_")]:
        w["b" + c[1:]] = w[c]
    res = cq.run(w, cq.Thresholds())
    assert (res["issues"].check == "F5").sum() == 1


def test_cli_writes_outputs(tmp_path):
    w = make_wide()
    (tmp_path / "data").mkdir()
    w.to_csv(tmp_path / "data" / "orderbook_5min_wide.csv", index=False)
    cq.main([str(tmp_path / "data")])
    out = tmp_path / "data" / "quality"
    for f in ("summary.csv", "fund_day.csv", "issues.csv", "market_days.csv", "report.md"):
        assert (out / f).exists()
