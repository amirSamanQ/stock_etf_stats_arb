#!/usr/bin/env python3
"""Standard data-quality check for the merged 5-minute order-book table
(orderbook_<freq>_wide.csv written by fetch_orderbooks.py).

    python check_quality.py data                         # a folder with orderbook_5min_wide.csv
    python check_quality.py data.zip                     # or the zip of that folder
    python check_quality.py data/orderbook_5min_wide.csv --out quality --spread-max 3

Needs only pandas + numpy. Every check has a code; the thresholds are arguments.

  S  structure   S1 required columns   S2 duplicate timestamps   S3 bars per day
                 S4 weekend (Thu/Fri) days   S5 dates with no data for any fund
  M  missing     M1 bars with an empty book   M2 days without data   M3 longest run of
                 missing days (market-closed days excluded)   M4 one-sided bars (bid only = buy queue / ask only)
  B  book        B1 crossed (bid_1 > ask_1)   B2 locked (bid_1 == ask_1)
                 B3 level order (bid_1 > bid_2 > ..., ask_1 < ask_2 < ...)
                 B4 non-positive price / volume   B5 wide spread (> --spread-max %)
  F  freshness   F1 no-session day: no book update after --session-open the whole day
                    (tsetmc repeats the previous book on days the fund / market did not
                    trade); a day on which >= --closed-share of funds has no session is
                    a market-closed day
                 F2 stale bars (age_s > --stale-min minutes on an active day)
                 F3 bar identical to the previous bar (all levels)  F4 day whose last
                 book equals the previous day's   F5 two funds with identical books
  P  price       P1 intraday jump |dlog mid| > --jump-intraday   P2 overnight jump
                 |log(open/prev close)| > --jump-overnight (split / adjustment suspect)
                 P3 spike: a jump reversed by the next valid bar

A bar is USABLE when the session is active, both sides are present, the book is not
crossed and the spread is <= --spread-max. The mid of other bars is not a price.

Output (in --out, default <input folder>/quality/):
  summary.csv     one row per fund: every metric + PASS / WARN / FAIL per check
  fund_day.csv    one row per fund and day: status (ok / partial / no_usable [a book
                  but no usable bar: queue all day] / no_data / no_session /
                  market_closed) and the bar counts
  issues.csv      every flagged event: fund, date, ts, check, value, detail
  market_days.csv one row per date: funds with data / with a session, market_closed
  report.md       readable summary (Persian)
"""

from __future__ import annotations

import argparse
import io
import re
import zipfile
from dataclasses import dataclass, field
from pathlib import Path

import numpy as np
import pandas as pd

LEVELS_MAX = 5


@dataclass
class Thresholds:
    spread_max: float = 3.0           # % ; wider spread -> mid is not a price
    stale_min: float = 30.0           # minutes without a book update on an active day
    session_open: str = "08:30"       # an update after this time = the fund traded that day
    closed_share: float = 0.8         # share of funds without a session -> market closed
    jump_intraday: float = 0.03       # |log return| between consecutive usable bars
    jump_overnight: float = 0.10      # |log(open / previous close)|
    usable_pass: float = 95.0         # % usable bars on market days -> PASS
    usable_warn: float = 85.0         # -> WARN below PASS, FAIL below this
    extra: dict = field(default_factory=dict)


# ---------------------------------------------------------------- loading
def load_wide(path: str | Path) -> tuple[pd.DataFrame, Path]:
    """The wide table from a csv, a folder holding orderbook_*_wide.csv, or a zip."""
    p = Path(path)
    if p.suffix.lower() == ".zip":
        with zipfile.ZipFile(p) as z:
            names = [n for n in z.namelist() if re.search(r"orderbook_.*_wide\.csv$", n)]
            if not names:
                raise SystemExit(f"{p}: no orderbook_*_wide.csv inside")
            df = pd.read_csv(io.BytesIO(z.read(names[0])), encoding="utf-8-sig")
        return df, p.parent
    if p.is_dir():
        found = sorted(p.glob("orderbook_*_wide.csv"))
        if not found:
            raise SystemExit(f"{p}: no orderbook_*_wide.csv")
        p = found[0]
    return pd.read_csv(p, encoding="utf-8-sig"), p.parent


def funds_of(df: pd.DataFrame) -> list[str]:
    return [c[: -len("_bid_1")] for c in df.columns if c.endswith("_bid_1")]


def levels_of(df: pd.DataFrame, fund: str) -> int:
    return max(i for i in range(1, LEVELS_MAX + 1) if f"{fund}_bid_{i}" in df.columns)


# ---------------------------------------------------------------- checks
def structure(df: pd.DataFrame, issues: list) -> dict:
    out = {}
    missing = [c for c in ("ts", "date") if c not in df.columns]
    funds = funds_of(df)
    for f in funds:
        for c in ("ask_1", "mid", "age_s"):
            if f"{f}_{c}" not in df.columns:
                missing.append(f"{f}_{c}")
    out["S1_missing_columns"] = len(missing)
    for c in missing:
        issues.append(("*", "", "", "S1", np.nan, f"missing column {c}"))
    dup = df["ts"].duplicated(keep=False)
    out["S2_duplicate_ts"] = int(dup.sum())
    for t in df.loc[dup, "ts"].unique()[:200]:
        issues.append(("*", str(t)[:10], str(t), "S2", np.nan, "duplicate timestamp"))
    per_day = df.groupby("date").size()
    mode = int(per_day.mode().iloc[0]) if len(per_day) else 0
    odd = per_day[per_day != mode]
    out["S3_bars_per_day"] = mode
    out["S3_days_with_other_bar_count"] = len(odd)
    for d, n in odd.items():
        issues.append(("*", d, "", "S3", n, f"{n} bars instead of {mode}"))
    wd = pd.to_datetime(per_day.index).dayofweek
    weekend = per_day.index[(wd == 3) | (wd == 4)]
    out["S4_weekend_days"] = len(weekend)
    for d in weekend:
        issues.append(("*", d, "", "S4", np.nan, "Thursday/Friday in the data"))
    return out


def book_frame(df: pd.DataFrame, f: str) -> dict:
    L = levels_of(df, f)
    g = {k: df[f"{f}_{k}"].to_numpy(float) for k in ("bid_1", "ask_1", "mid", "spread_pct", "age_s")}
    g["levels"] = L
    g["book"] = df[[f"{f}_{x}_{i}" for i in range(1, L + 1)
                    for x in ("bid", "bid_vol", "ask", "ask_vol")]].to_numpy(float)
    return g


def runs(mask: np.ndarray) -> int:
    """Longest run of True."""
    best = cur = 0
    for v in mask:
        cur = cur + 1 if v else 0
        best = max(best, cur)
    return best


def check_fund(df: pd.DataFrame, f: str, th: Thresholds, issues: list) -> tuple[dict, pd.DataFrame]:
    g = book_frame(df, f)
    ts = df["ts"]
    date = df["date"].to_numpy()
    bid, ask, mid, spr, age = g["bid_1"], g["ask_1"], g["mid"], g["spread_pct"], g["age_s"]
    hb, ha = np.isfinite(bid), np.isfinite(ask)
    empty = ~hb & ~ha
    new_day = np.r_[True, date[1:] != date[:-1]]

    # F1 session activity: last update time = ts - age_s
    last_upd = ts - pd.to_timedelta(np.nan_to_num(age, nan=0.0), unit="s")
    open_t = pd.to_datetime(df["date"] + " " + th.session_open)
    updated_in_session = (np.isfinite(age) & (last_upd >= open_t)).to_numpy()
    day = pd.DataFrame({"date": date, "empty": empty, "upd": updated_in_session})
    per_day = day.groupby("date", sort=True).agg(bars=("empty", "size"),
                                                  empty=("empty", "sum"), upd=("upd", "any"))
    no_data = per_day["empty"] == per_day["bars"]
    no_session = ~no_data & ~per_day["upd"]
    active = pd.Series(date).map(~no_data & ~no_session).to_numpy(bool)

    crossed = hb & ha & (bid > ask)
    locked = hb & ha & (bid == ask)
    wide = np.isfinite(spr) & (spr > th.spread_max)
    usable = active & hb & ha & ~crossed & ~wide
    bid_only, ask_only = hb & ~ha, ha & ~hb
    stale = active & np.isfinite(age) & (age > th.stale_min * 60)

    # B3 level order, B4 non-positive
    L, book = g["levels"], g["book"]
    order_bad = np.zeros(len(df), bool)
    for i in range(L - 1):
        b1, b2 = book[:, 4 * i], book[:, 4 * (i + 1)]
        a1, a2 = book[:, 4 * i + 2], book[:, 4 * (i + 1) + 2]
        order_bad |= (np.isfinite(b1) & np.isfinite(b2) & (b1 <= b2)) | \
                     (np.isfinite(a1) & np.isfinite(a2) & (a1 >= a2))
    nonpos = (np.nan_to_num(book, nan=1.0) <= 0).any(axis=1)

    # F3 identical to the previous bar (same day, book present)
    filled = np.nan_to_num(book, nan=-1.0)
    same_prev = np.r_[False, (filled[1:] == filled[:-1]).all(axis=1)] & ~new_day & ~empty

    # F4 last book of the day equal to the previous day's last book
    last_idx = np.r_[np.nonzero(new_day[1:])[0], len(df) - 1]        # last bar of each day
    last_rows = filled[last_idx]
    same_day_book = np.r_[False, (last_rows[1:] == last_rows[:-1]).all(axis=1)] & \
        ~empty[last_idx]

    # P1 / P3 intraday jumps between consecutive usable bars of the same day
    lm = np.where(usable, np.log(np.where(mid > 0, mid, np.nan)), np.nan)
    s = pd.Series(lm)
    prev = s.groupby(date).ffill().shift(1)
    prev[new_day] = np.nan
    r = (s - prev).to_numpy()
    jump = np.isfinite(r) & (np.abs(r) > th.jump_intraday)
    nxt = pd.Series(r).where(np.isfinite(r)).groupby(date).bfill().shift(-1).to_numpy()
    spike = jump & np.isfinite(nxt) & (np.abs(nxt) > th.jump_intraday) & (np.sign(nxt) != np.sign(r))

    # P2 overnight: first usable mid of the day vs last usable mid of the previous active day
    u = pd.DataFrame({"date": date, "lm": lm}).dropna()
    daily = u.groupby("date")["lm"].agg(["first", "last"])
    on = daily["first"] - daily["last"].shift(1)
    on_jump = on[on.abs() > th.jump_overnight]
    pos = pd.Series(np.arange(len(per_day)), index=per_day.index)
    skipped = (pos.reindex(daily.index) - pos.reindex(daily.index).shift(1) - 1).reindex(on_jump.index)

    # issues
    def add(mask, code, detail, value=None):
        for i in np.nonzero(mask)[0]:
            issues.append((f, date[i], ts.iloc[i].strftime("%Y-%m-%d %H:%M"), code,
                           np.nan if value is None else round(float(value[i]), 6), detail))

    for d in per_day.index[no_data]:
        issues.append((f, d, "", "M2", np.nan, "no data the whole day"))
    for d in per_day.index[no_session]:
        issues.append((f, d, "", "F1", np.nan, "no book update in session (previous book repeated)"))
    add(crossed, "B1", "bid_1 > ask_1", bid - ask)
    add(order_bad, "B3", "level order broken")
    add(nonpos, "B4", "price or volume <= 0")
    add(jump, "P1", "intraday jump (log return)", r)
    add(spike, "P3", "spike: jump reversed by the next bar", r)
    for d, v in on_jump.items():
        ratio = float(np.exp(-v))
        guess = min((2, 3, 4, 5, 10), key=lambda k: abs(ratio - k))
        hint = f"; prev/open = {ratio:.3f} ~ split 1:{guess}?" if abs(ratio - guess) / guess < 0.05 else ""
        gap = int(skipped.get(d, 0) or 0)
        note = f" after {gap} day(s) without a usable price" if gap else ""
        issues.append((f, d, "", "P2", round(float(v), 6), f"overnight jump{note}{hint}"))

    # fund-day table
    fd = pd.DataFrame({"date": date, "usable": usable, "empty": empty, "bid_only": bid_only,
                       "ask_only": ask_only, "wide": wide & active, "stale": stale,
                       "same_prev": same_prev, "spr": np.where(usable, spr, np.nan)})
    fd = fd.groupby("date").agg(bars=("usable", "size"), usable=("usable", "sum"),
                                empty=("empty", "sum"), bid_only=("bid_only", "sum"),
                                ask_only=("ask_only", "sum"), wide_spread=("wide", "sum"),
                                stale=("stale", "sum"), repeated=("same_prev", "sum"),
                                median_spread_pct=("spr", "median")).reset_index()
    fd.insert(0, "fund", f)
    fd["status"] = np.where(no_data.reindex(fd["date"]).to_numpy(), "no_data",
                   np.where(no_session.reindex(fd["date"]).to_numpy(), "no_session",
                   np.where(fd["usable"] == fd["bars"], "ok",
                   np.where(fd["usable"] == 0, "no_usable", "partial"))))

    m = {
        "fund": f,
        "first_day": per_day.index[~no_data.to_numpy()].min() if (~no_data).any() else None,
        "last_day": per_day.index[~no_data.to_numpy()].max() if (~no_data).any() else None,
        "M1_empty_bars_pct": 100 * empty.mean(),
        "M2_no_data_days": int(no_data.sum()),
        "F1_no_session_days": int(no_session.sum()),
        "M4_bid_only_bars": int(bid_only.sum()),
        "M4_ask_only_bars": int(ask_only.sum()),
        "B1_crossed": int(crossed.sum()),
        "B2_locked": int(locked.sum()),
        "B3_level_order": int(order_bad.sum()),
        "B4_nonpositive": int(nonpos.sum()),
        "B5_wide_spread_bars": int((wide & active).sum()),
        "median_spread_pct": float(np.nanmedian(np.where(usable, spr, np.nan))) if usable.any() else np.nan,
        "F2_stale_bars_pct": 100 * stale.sum() / max(active.sum(), 1),
        "F3_repeated_bars_pct": 100 * same_prev.sum() / max((~empty).sum(), 1),
        "F4_day_book_equals_prev": int(same_day_book.sum()),
        "P1_intraday_jumps": int(jump.sum()),
        "P2_overnight_jumps": len(on_jump),
        "P3_spikes": int(spike.sum()),
        "_usable": int(usable.sum()),
        "_active_mask": active,
    }
    return m, fd


def identical_funds(df: pd.DataFrame, funds: list[str], issues: list) -> None:
    """F5: two funds whose whole level-1 book is identical on >= 50% of the bars."""
    for i, a in enumerate(funds):
        for b in funds[i + 1:]:
            x = df[[f"{a}_bid_1", f"{a}_ask_1"]].to_numpy(float)
            y = df[[f"{b}_bid_1", f"{b}_ask_1"]].to_numpy(float)
            ok = np.isfinite(x).all(axis=1) & np.isfinite(y).all(axis=1)
            if ok.sum() and (x[ok] == y[ok]).all(axis=1).mean() >= 0.5:
                issues.append((f"{a}|{b}", "", "", "F5", np.nan, "identical books: same insCode?"))


def grade(v: float, pass_at: float, warn_at: float, higher_better=True) -> str:
    if not np.isfinite(v):
        return "FAIL"
    if not higher_better:
        v, pass_at, warn_at = -v, -pass_at, -warn_at
    return "PASS" if v >= pass_at else "WARN" if v >= warn_at else "FAIL"


# ---------------------------------------------------------------- run
def run(df: pd.DataFrame, th: Thresholds) -> dict:
    df = df.copy()
    df["ts"] = pd.to_datetime(df["ts"])
    df["date"] = df["date"].astype(str)
    df = df.sort_values("ts", kind="stable").reset_index(drop=True)
    issues: list = []
    struct = structure(df, issues)
    funds = funds_of(df)

    metrics, fdays = [], []
    for f in funds:
        m, fd = check_fund(df, f, th, issues)
        metrics.append(m)
        fdays.append(fd)
    identical_funds(df, funds, issues)
    fund_day = pd.concat(fdays, ignore_index=True)

    # market calendar: closed days and days without any data
    st = fund_day.pivot(index="date", columns="fund", values="status")
    market = pd.DataFrame({
        "funds_with_data": (st != "no_data").sum(axis=1),
        "funds_in_session": st.isin(["ok", "partial", "no_usable"]).sum(axis=1),
    })
    market["no_data_any_fund"] = market["funds_with_data"] == 0
    market["market_closed"] = ~market["no_data_any_fund"] & \
        (1 - market["funds_in_session"] / len(funds) >= th.closed_share)
    for d in market.index[market["no_data_any_fund"]]:
        issues.append(("*", d, "", "S5", np.nan, "no data for any fund (holiday / run before the session)"))
    for d in market.index[market["market_closed"]]:
        issues.append(("*", d, "", "F1", np.nan,
                       f"market closed: {market.loc[d, 'funds_in_session']} of {len(funds)} funds traded"))
    closed = set(market.index[market["market_closed"] | market["no_data_any_fund"]])
    fund_day.loc[fund_day["date"].isin(closed), "status"] = "market_closed"
    market_days = len(market) - len(closed)

    rows = []
    for m in metrics:
        f = m["fund"]
        fd = fund_day[(fund_day["fund"] == f) & ~fund_day["date"].isin(closed)]
        bars = fd["bars"].sum()
        usable_pct = 100 * fd["usable"].sum() / bars if bars else np.nan
        miss = fd.sort_values("date")["status"].isin(["no_data", "no_session"]).to_numpy()
        no_price = fd.sort_values("date")["status"].isin(["no_data", "no_session", "no_usable"]).to_numpy()
        own_missing = int(miss.sum())
        m = {k: v for k, v in m.items() if not k.startswith("_")}
        m.update({
            "market_days": market_days,
            "fund_missing_days": own_missing,
            "M3_longest_missing_days": runs(miss),
            "no_usable_days": int((fd["status"] == "no_usable").sum()),
            "longest_no_price_days": runs(no_price),
            "usable_bars_pct": usable_pct,
            "grade_usable": grade(usable_pct, th.usable_pass, th.usable_warn),
            "grade_missing_days": grade(100 * int(no_price.sum()) / max(market_days, 1), 2, 10, False),
            "grade_spread": grade(m["median_spread_pct"], 0.5, 1.5, False),
            "grade_jumps": "PASS" if m["P2_overnight_jumps"] == 0 and m["P3_spikes"] == 0 else "WARN",
            "grade_book": "PASS" if m["B1_crossed"] + m["B3_level_order"] + m["B4_nonpositive"] == 0 else "FAIL",
        })
        g = [m[k] for k in m if k.startswith("grade_")]
        m["overall"] = "FAIL" if "FAIL" in g else "WARN" if "WARN" in g else "PASS"
        rows.append(m)
    summary = pd.DataFrame(rows)
    issues_df = pd.DataFrame(issues, columns=["fund", "date", "ts", "check", "value", "detail"])
    return {"structure": struct, "summary": summary, "fund_day": fund_day,
            "market": market.reset_index(), "issues": issues_df, "funds": funds,
            "market_days": market_days, "closed": sorted(closed)}


# ---------------------------------------------------------------- report
def _md_table(df: pd.DataFrame) -> str:
    cols = list(df.columns)
    lines = ["| " + " | ".join(map(str, cols)) + " |", "|" + "---|" * len(cols)]
    for _, r in df.iterrows():
        lines.append("| " + " | ".join("" if pd.isna(v) else
                                       (f"{v:.2f}" if isinstance(v, float) else str(v)) for v in r) + " |")
    return "\n".join(lines)


def report_md(res: dict, th: Thresholds, src: str) -> str:
    s, fd, iss, mk = res["summary"], res["fund_day"], res["issues"], res["market"]
    st = res["structure"]
    out = [f"# گزارش کیفیت داده — `{src}`", "",
           f"- بازه: {mk['date'].min()} تا {mk['date'].max()} — {len(mk)} روز در فایل، "
           f"{res['market_days']} روز بازار باز",
           f"- روزهای بسته‌ی بازار (≥{th.closed_share:.0%} صندوق‌ها بدون جلسه): "
           f"{int(mk['market_closed'].sum())} — روزهای بدون هیچ داده: {int(mk['no_data_any_fund'].sum())}",
           f"- ساختار: ستون گم‌شده {st['S1_missing_columns']}، timestamp تکراری {st['S2_duplicate_ts']}، "
           f"بار در روز {st['S3_bars_per_day']} (روزهای متفاوت {st['S3_days_with_other_bar_count']})، "
           f"پنجشنبه/جمعه {st['S4_weekend_days']}",
           f"- آستانه‌ها: اسپرد {th.spread_max}%، کهنگی {th.stale_min:.0f} دقیقه، "
           f"پرش درون‌روزی {th.jump_intraday:.0%}، پرش شبانه {th.jump_overnight:.0%}", "",
           "## نمره‌ی هر صندوق", ""]
    out.append(_md_table(s[["fund", "overall", "usable_bars_pct", "grade_usable",
                            "fund_missing_days", "M3_longest_missing_days", "no_usable_days",
                            "longest_no_price_days", "grade_missing_days",
                            "median_spread_pct", "grade_spread", "P2_overnight_jumps", "P3_spikes",
                            "grade_jumps", "grade_book"]]))
    out += ["", "## جزئیات", ""]
    out.append(_md_table(s[["fund", "first_day", "last_day", "M1_empty_bars_pct", "M2_no_data_days",
                            "F1_no_session_days", "M4_bid_only_bars", "M4_ask_only_bars",
                            "B1_crossed", "B2_locked", "B3_level_order", "B5_wide_spread_bars",
                            "F2_stale_bars_pct", "F3_repeated_bars_pct", "P1_intraday_jumps"]]))
    # monthly usable %
    m = fd[fd["status"] != "market_closed"].assign(month=lambda x: x["date"].str[:7])
    agg = m.groupby(["month", "fund"])[["usable", "bars"]].sum()
    piv = (100 * agg["usable"] / agg["bars"]).unstack()
    piv = piv.reindex(columns=res["funds"]).round(0)
    out += ["", "## درصد بارهای قابل‌استفاده در هر ماه (روزهای بازار باز)", "",
            _md_table(piv.reset_index())]
    closed = mk[mk["market_closed"]]["date"].tolist()
    if closed:
        out += ["", "## روزهای بسته‌ی بازار", "", ", ".join(closed)]
    p2 = iss[iss["check"] == "P2"]
    if len(p2):
        out += ["", "## پرش‌های شبانه (مشکوک به تجزیه/تعدیل یا قیمت غلط)", "",
                _md_table(p2[["fund", "date", "value", "detail"]])]
    md = iss[iss["check"].isin(["M2", "F1"]) & (iss["fund"] != "*") & ~iss["date"].isin(res["closed"])]
    if len(md):
        g = md.groupby("fund")["date"].apply(lambda x: ", ".join(sorted(x)))
        out += ["", "## روزهای بدون داده/جلسه‌ی هر صندوق (جدا از روزهای بسته‌ی بازار)", ""]
        out += [f"- **{f}**: {d}" for f, d in g.items()]
    return "\n".join(out) + "\n"


def parse_args(argv=None):
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("input", help="orderbook_*_wide.csv, its folder, or a zip of it")
    ap.add_argument("--out", help="output folder (default <input folder>/quality)")
    d = Thresholds()
    ap.add_argument("--spread-max", type=float, default=d.spread_max)
    ap.add_argument("--stale-min", type=float, default=d.stale_min)
    ap.add_argument("--session-open", default=d.session_open)
    ap.add_argument("--closed-share", type=float, default=d.closed_share)
    ap.add_argument("--jump-intraday", type=float, default=d.jump_intraday)
    ap.add_argument("--jump-overnight", type=float, default=d.jump_overnight)
    ap.add_argument("--usable-pass", type=float, default=d.usable_pass)
    ap.add_argument("--usable-warn", type=float, default=d.usable_warn)
    return ap.parse_args(argv)


def main(argv=None):
    a = parse_args(argv)
    th = Thresholds(a.spread_max, a.stale_min, a.session_open, a.closed_share,
                    a.jump_intraday, a.jump_overnight, a.usable_pass, a.usable_warn)
    df, base = load_wide(a.input)
    res = run(df, th)
    out = Path(a.out) if a.out else base / "quality"
    out.mkdir(parents=True, exist_ok=True)
    res["summary"].to_csv(out / "summary.csv", index=False, encoding="utf-8-sig")
    res["fund_day"].to_csv(out / "fund_day.csv", index=False, encoding="utf-8-sig")
    res["issues"].to_csv(out / "issues.csv", index=False, encoding="utf-8-sig")
    res["market"].to_csv(out / "market_days.csv", index=False, encoding="utf-8-sig")
    (out / "report.md").write_text(report_md(res, th, Path(a.input).name), encoding="utf-8")
    cols = ["fund", "overall", "usable_bars_pct", "fund_missing_days", "median_spread_pct",
            "P2_overnight_jumps", "P3_spikes"]
    print(res["summary"][cols].round(2).to_string(index=False))
    print(f"\n{res['market_days']} market days, {len(res['closed'])} closed / empty days, "
          f"{len(res['issues'])} issues -> {out}")
    return res


if __name__ == "__main__":
    main()
