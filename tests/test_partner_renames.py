"""A renamed partner shows its new name, and a later load can't bring the old one back."""
import importlib.util
from pathlib import Path

import partners
import schedule
import team


def test_the_old_name_reads_as_the_new_one():
    assert partners.current("Cape Cod Broadcasting") == "Salt Air Broadcasting"
    assert partners.current("cape cod  broadcasting") == "Salt Air Broadcasting"
    assert partners.current("Curtis Media Coastal") == "Curtis Media Coastal"
    assert partners.current(None) is None


def test_the_schedule_sheet_loads_with_the_new_name():
    names = {e.market for e in schedule.parse(schedule.SNAPSHOT.read_text(encoding="utf-8"))}
    assert "Salt Air Broadcasting" in names and "Cape Cod Broadcasting" not in names


def test_the_renamed_partner_keeps_its_buyers():
    old, new = team.team_for("Cape Cod Broadcasting"), team.team_for("Salt Air Broadcasting")
    assert (new.buyer, new.paid_media) == (old.buyer, old.paid_media)


def test_the_migration_renames_to_the_same_name():
    path = Path(__file__).parent.parent / "migrations" / "versions" / "0049_salt_air.py"
    spec = importlib.util.spec_from_file_location("m0049", path)
    m = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(m)
    assert partners.current(m.OLD) == m.NEW
