"""Tests for scripts/rebuild_conflicts.py.

It pushes to contributors' branches and what it pushes merges by itself, so what
is pinned is that only a pull request's own new rows go in, that main's lines
stay as they are, and that anything else is left for a person.
"""

from __future__ import annotations

import pytest

import rebuild_conflicts as rc
import validate

HEAD_ROW = "| Server | Description | Language |"
RULE = "| " + " | ".join("-" * w for w in validate.COLUMN_WIDTHS) + " |"


def _row(name: str, desc: str = "A widget API", url: str = "") -> str:
    return f"| [{name}]({url or f'https://x.dev/{name}'}) | {desc} | Go |"


def _readme(*rows: str) -> str:
    return "\n".join(["## Servers", "", "### Security", "", HEAD_ROW, RULE, *rows, ""])


BASE = _readme(_row("Bravo"), _row("Yankee"))
NO_HISTORY = rc.History()


def test_only_the_authors_new_row_is_taken():
    """A branch cut before main dropped an entry must not bring it back."""
    main = _readme(_row("Bravo"), _row("Kilo"), _row("Yankee"))
    head = _readme(_row("Bravo"), _row("Gone"), _row("Mike"), _row("Yankee"))
    seen = rc.read_history(f"-{_row('Gone')}\n+{_row('Kilo')}\n")

    rows, why = rc.added_rows(BASE, head, main, seen)

    assert rows == [("Security", _row("Mike"))]
    assert why == ""


def test_padding_alone_is_not_a_change():
    head = _readme(rc.pad(_row("Bravo")), _row("Yankee"), _row("Zulu"))

    rows, _ = rc.added_rows(BASE, head, BASE, NO_HISTORY)

    assert rows == [("Security", _row("Zulu"))]


@pytest.mark.parametrize(
    ("head", "reason"),
    [
        (_readme(_row("Bravo", "Another text"), _row("Yankee")), "edits an entry"),
        (_readme(_row("Bravo")), "removes or replaces"),
        (BASE + "\nBuy my thing.\n", "outside the entries"),
        (BASE, "already listed"),
    ],
)
def test_anything_but_a_new_entry_is_left_for_a_person(head, reason):
    rows, why = rc.added_rows(BASE, head, BASE, NO_HISTORY)

    assert rows == []
    assert reason in why


def test_the_row_goes_in_alphabetical_place_and_no_other_line_changes():
    text, _ = rc.add_to(BASE, [("Security", _row("Mike"))])

    before, after = BASE.split("\n"), text.split("\n")
    assert [line for line in after if "Mike" not in line] == before
    names = [line.split("[")[1].split("]")[0] for line in after if "| [" in line]
    assert names == ["Bravo", "Mike", "Yankee"]


def test_a_row_the_format_check_rejects_is_reported():
    _, problem = rc.add_to(BASE, [("Security", _row("Mike", "x" * 90))])

    assert "max 80" in problem


def test_an_unknown_section_is_reported():
    _, problem = rc.add_to(BASE, [("Blockchain", _row("Mike"))])

    assert "not on main" in problem


def test_without_push_nothing_is_written(monkeypatch):
    calls = []
    monkeypatch.setattr(rc, "api", lambda *args: calls.append(args) or ({}, None))
    form = {"number": 9, "head": {"ref": "submission/issue-41"}}

    assert "#41" in rc.rebuild_form(form, push=False)
    assert calls == []


def test_the_commit_has_both_parents_and_changes_only_the_readme(git_repo, monkeypatch):
    from conftest import commit_readme

    commit_readme(git_repo, BASE)
    sha = rc.git(git_repo, "rev-parse", "HEAD").strip()
    (git_repo / "other.txt").write_text("main only", encoding="utf-8")
    rc.git(git_repo, "add", "other.txt")
    rc.git(git_repo, "-c", "commit.gpgsign=false", "commit", "-q", "-m", "main moves")
    main = rc.git(git_repo, "rev-parse", "HEAD").strip()
    real = rc.git
    monkeypatch.setattr(  # no signing key in CI
        rc, "git", lambda r, *a, **k: real(r, *[x for x in a if x != "-S"], **k)
    )

    commit = rc.merge_commit(git_repo, sha, main, BASE + "more\n")

    assert real(git_repo, "log", "-1", "--format=%P", commit).split() == [sha, main]
    assert real(git_repo, "diff", "--name-only", main, commit).split() == ["README.md"]
    assert real(git_repo, "show", f"{commit}:README.md") == BASE + "more\n"
