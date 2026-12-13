"""The equity ETFs of the stat-arb universe.

key      a latin name used in file / column names
symbol   the tsetmc symbol (lVal18AFC)
ins_code optional fixed tsetmc insCode; when None it is looked up by symbol
         (GetInstrumentSearch) and the result is saved in data/instruments.json
"""

from __future__ import annotations

from dataclasses import dataclass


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
