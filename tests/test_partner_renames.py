"""A renamed partner shows its new name, and a later load can't bring the old one back."""
import importlib.util
import subprocess
from pathlib import Path

import pytest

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


def test_the_renamed_partners_have_their_buyers():
    for name, buyer, paid in (("Salt Air Broadcasting", "Alyssa", "Stacy"), ("Impactful Solutions", "Jacob", "Hana")):
        got = team.team_for(name)
        assert (got.buyer.short, got.paid_media.short) == (buyer, paid)


@pytest.mark.parametrize("name", ["0049_salt_air", "0050_impactful"])
def test_the_migration_renames_to_the_same_name(name):
    path = Path(__file__).parent.parent / "migrations" / "versions" / f"{name}.py"
    spec = importlib.util.spec_from_file_location(name, path)
    m = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(m)
    assert partners.current(m.OLD) == m.NEW


def test_the_rename_list_ships_with_the_code():
    # 1/1: git ignored it, so the live app didn't have it while every test here passed
    root = Path(__file__).parent.parent
    got = subprocess.run(["git", "check-ignore", "-q", "--no-index", str(partners.RENAMES)], cwd=root)
    assert got.returncode == 1
