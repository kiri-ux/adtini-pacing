"""Partners that changed their name, so the orders, My Day and the reports all
say the new one. A partner renamed in RZ or adtini gets a row in
data/partner_renames.csv (old,new) and a migration like 0049 for what is
already saved."""
from __future__ import annotations

import csv
from functools import lru_cache
from pathlib import Path

RENAMES = Path(__file__).parent / "data" / "partner_renames.csv"


def _key(name: str | None) -> str:
    return " ".join((name or "").lower().split())


@lru_cache(maxsize=1)
def renames() -> dict[str, str]:
    with RENAMES.open(newline="", encoding="utf-8") as f:
        return {_key(r["old"]): r["new"].strip() for r in csv.DictReader(f)}


def current(name: str | None) -> str | None:
    """The partner's name today; a name that never changed comes back as is."""
    return renames().get(_key(name), name)
