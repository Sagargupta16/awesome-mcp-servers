#!/usr/bin/env python3
"""Rebuild starred pull requests that only a merge conflict holds back.

Two entries added in the same spot conflict, and GitHub cannot merge either side
by itself. For a pull request whose author has starred, this writes main plus the
rows that pull request adds, commits it as a merge on the contributor's branch
and pushes it. Auto-merge is already on, so it lands once the checks pass.

    python scripts/rebuild_conflicts.py            # say what it would do
    python scripts/rebuild_conflicts.py --push     # do it

It runs on a maintainer's machine, not in Actions: pushing to a contributor's
fork needs a maintainer's own login, which GITHUB_TOKEN is not. It never forces a
push, never changes a contributor's text, and leaves for a person anything but
plain new entries: an edit, a removal, more than a few rows at once, or a row the
format check would reject.

Needs GITHUB_TOKEN, a full clone, and git set up to sign and push.
"""

from __future__ import annotations

import argparse
import os
import re
import subprocess
import sys
import tempfile
import time
from dataclasses import dataclass, field
from pathlib import Path

import validate
from star_check import BOT, LABEL, has_starred, labels_of, may_auto_merge, open_prs, seg
from thank_contributors import OWNER, REPO, api

ROOT = Path(__file__).resolve().parent.parent
MESSAGE = "chore: merge main to resolve the README conflict"
# A starred pull request merges by itself once it is clean, so a large batch from
# one author waits until a person has read it.
MAX_ROWS = 5
# Every push starts about 25 to 30 API requests of the 1,000 an hour Actions gets.
MAX_PUSHES = 15
LINK_RE = re.compile(r"\]\((https?://[^)\s]+)\)")


@dataclass
class History:
    """Every row main has ever had, so a stale branch's old rows are recognised."""

    rows: set[str] = field(default_factory=set)
    urls: set[str] = field(default_factory=set)


def squash(line: str) -> str:
    """A line with its padding removed, to compare text and not spacing."""
    return re.sub(r"\s+", " ", re.sub(r"-{3,}", "---", line)).strip()


def is_entry(line: str) -> bool:
    return line.startswith(("| [", "- ["))


def url_of(line: str) -> str:
    m = LINK_RE.search(line)
    return m.group(1) if m else ""


def read_history(log: str) -> History:
    """Build a History from `git log -p` of README.md."""
    seen = History()
    for line in log.splitlines():
        if line[:1] in "+-" and is_entry(line[1:]):
            seen.rows.add(squash(line[1:]))
            seen.urls.add(url_of(line[1:]))
    return seen


def added_rows(
    base: str, head: str, main: str, seen: History
) -> tuple[list[tuple[str, str]], str]:
    """((section, row) for each entry a pull request adds, why a person must look).

    `base` is README.md where the branch left main. A row main has, or once had,
    came with the branch and is not the author's.
    """
    known = {squash(line) for line in base.split("\n")}
    on_main = {url_of(line) for line in main.split("\n") if is_entry(line)}
    in_head = {url_of(line) for line in head.split("\n") if is_entry(line)}
    for line in base.split("\n"):
        if is_entry(line) and url_of(line) not in in_head and url_of(line) in on_main:
            return [], "it removes or replaces an entry"
    rows, section = [], ""
    for line in head.split("\n"):
        if heading := validate.HEADING_RE.match(line):
            section = heading.group(2).strip()
        text = squash(line)
        if not text or text in known or text in seen.rows:
            continue
        if not is_entry(line):
            if set(text) <= set("|-: "):
                continue
            return [], "it changes text outside the entries"
        if url_of(line) in on_main:
            return [], "it edits an entry that is already listed"
        if url_of(line) not in seen.urls:
            rows.append((section, line.rstrip()))
    return rows, "" if rows else "everything it adds is already listed"


def pad(row: str) -> str:
    cells = validate._cells(row)
    if not row.startswith("|") or len(cells) != len(validate.COLUMN_WIDTHS):
        return row
    padded = [
        validate._pad(cell, width, "left")
        for cell, width in zip(cells, validate.COLUMN_WIDTHS)
    ]
    return "| " + " | ".join(padded) + " |"


def name_of(row: str) -> str:
    return validate.sort_key(row.split("[", 1)[1].split("](", 1)[0])


def add_to(main: str, rows: list[tuple[str, str]]) -> tuple[str, str]:
    """(main with the rows in alphabetical place, the first format problem)."""
    lines = main.split("\n")
    for section, row in rows:
        starts = [
            i for i, line in enumerate(lines) if line.lstrip("#").strip() == section
        ]
        starts = [i for i in starts if lines[i].startswith("#")]
        if not starts:
            return main, f"section '{section}' is not on main"
        end = starts[0] + 1
        while end < len(lines) and not lines[end].startswith("#"):
            end += 1
        entries = [i for i in range(starts[0], end) if is_entry(lines[i])]
        if not entries:
            return main, f"section '{section}' has no entries to sort into"
        at = entries[-1] + 1
        if row.startswith("|"):
            at = next((i for i in entries if name_of(lines[i]) > name_of(row)), at)
        lines.insert(at, pad(row))
    text = "\n".join(lines)
    old, _, _ = validate.run_checks(main.splitlines(keepends=True))
    known = {validate.problem_key(e) for e in old}
    new, _, _ = validate.run_checks(text.splitlines(keepends=True))
    problems = [e for e in new if validate.problem_key(e) not in known]
    return text, problems[0].split(": ", 1)[-1] if problems else ""


def git(repo: Path, *args: str, env: dict | None = None) -> str:
    done = subprocess.run(
        ["git", "-C", str(repo), *args],
        capture_output=True,
        env={**os.environ, **(env or {})},
    )
    if done.returncode:
        error = done.stderr.decode("utf-8", "replace").strip().splitlines()
        raise RuntimeError(f"git {args[0]}: {error[0][:160] if error else 'failed'}")
    return done.stdout.decode("utf-8")


def merge_commit(repo: Path, head: str, main_sha: str, readme: str) -> str:
    """Commit main's tree with this README.md, on top of the branch and of main."""
    with tempfile.TemporaryDirectory() as tmp:
        path = Path(tmp) / "README.md"
        path.write_bytes(readme.encode("utf-8"))
        blob = git(repo, "hash-object", "-w", "--no-filters", str(path)).strip()
        index = {"GIT_INDEX_FILE": str(Path(tmp) / "index")}
        git(repo, "read-tree", main_sha, env=index)
        entry = f"100644,{blob},README.md"
        git(repo, "update-index", "--cacheinfo", entry, env=index)
        tree = git(repo, "write-tree", env=index).strip()
    body = (
        "Maintainer edit: brings the branch up to date with main so it can merge.\n"
        "The entry text is unchanged."
    )
    parents = ("-p", head, "-p", main_sha)
    return git(
        repo, "commit-tree", "-S", tree, *parents, "-m", MESSAGE, "-m", body
    ).strip()


def failed_after_rebuild(repo: Path, ref: str, sha: str) -> list[str]:
    """Checks that failed on a branch this script already rebuilt.

    Its problem is not the conflict then, and pushing again would not help.
    """
    if not git(repo, "log", "-1", "--format=%s", ref).startswith(MESSAGE):
        return []
    data, err = api("GET", f"repos/{REPO}/commits/{seg(sha)}/check-runs?per_page=100")
    runs = [] if err else data.get("check_runs", [])
    return sorted({r["name"] for r in runs if r.get("conclusion") == "failure"})


def in_conflict(number: int) -> dict | None:
    """The pull request in full when it conflicts with main, else None."""
    for _ in range(5):
        pr, err = api("GET", f"repos/{REPO}/pulls/{seg(number)}")
        if err or pr.get("state") != "open":
            return None
        if pr.get("mergeable") is not None:
            return None if pr["mergeable"] else pr
        time.sleep(3)  # GitHub works mergeability out after the first request
    return None


def rebuild(repo: Path, pr: dict, main_sha: str, seen: History, push: bool) -> str:
    """Rebuild one pull request. Returns what happened, starting "rebuilt" if it did."""
    number, head = pr["number"], pr["head"]
    if not may_auto_merge(pr):
        return "left: draft, a stop label, or files other than the list"
    if not pr.get("maintainer_can_modify") or not head.get("repo"):
        return "left: its fork does not allow maintainer edits"
    ref = f"refs/rebuild/{number}"
    git(repo, "fetch", "-q", "--no-tags", "origin", f"+pull/{number}/head:{ref}")
    try:
        if git(repo, "rev-parse", ref).strip() != head["sha"]:
            return "left: the branch moved while it was read"
        if failed := failed_after_rebuild(repo, ref, head["sha"]):
            return f"left: rebuilt before, and still fails {', '.join(failed)}"
        base = git(repo, "merge-base", main_sha, ref).strip()
        base_text, head_text, main_text = (
            git(repo, "show", f"{sha}:README.md") for sha in (base, ref, main_sha)
        )
        rows, why = added_rows(base_text, head_text, main_text, seen)
        if why:
            return f"left: {why}"
        if len(rows) > MAX_ROWS:
            return f"left: adds {len(rows)} entries, more than {MAX_ROWS} at once"
        text, problem = add_to(main_text, rows)
        if problem:
            return f"left: {problem}"
        names = ", ".join(r.split("[", 1)[1].split("](", 1)[0] for _, r in rows)
        if not push:
            return f"would rebuild with {names}"
        commit = merge_commit(repo, head["sha"], main_sha, text)
        url = f"https://github.com/{head['repo']['full_name']}.git"
        git(repo, "push", "-q", url, f"{commit}:refs/heads/{head['ref']}")
        return f"rebuilt with {names}"
    finally:
        git(repo, "update-ref", "-d", ref)


def rebuild_form(pr: dict, push: bool) -> str:
    """Have issue-to-pr.yml rebuild its own pull request, by re-adding its label."""
    issue = pr["head"]["ref"].rsplit("-", 1)[-1]
    if not push:
        return f"would have the bot rebuild it from issue #{issue}"
    path = f"repos/{REPO}/issues/{seg(issue)}/labels"
    api("DELETE", f"{path}/addition")
    _, err = api("POST", path, {"labels": ["addition"]})
    if err:
        return f"left: could not put the label back on issue #{issue} ({err})"
    return f"rebuilt by the bot from issue #{issue}; approve its held checks"


def main() -> int:
    ap = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter
    )
    ap.add_argument("--push", action="store_true", help="push; without it, only say")
    ap.add_argument("--repo", type=Path, default=ROOT, help="the clone to work in")
    args = ap.parse_args()

    git(args.repo, "fetch", "-q", "--no-tags", "origin", "main")
    main_sha = git(args.repo, "rev-parse", "FETCH_HEAD").strip()
    if git(args.repo, "rev-parse", "--is-shallow-repository").strip() == "true":
        print("this needs a full clone: run git fetch --unshallow", file=sys.stderr)
        return 1
    log = git(args.repo, "log", "-p", "--format=", main_sha, "--", "README.md")
    seen = read_history(log)
    done = failed = 0
    for listed in open_prs():
        login = listed["user"]["login"]
        form = login == BOT and listed["head"]["ref"].startswith("submission/issue-")
        if login == OWNER or (login == BOT and not form):
            continue
        if not (LABEL not in labels_of(listed) if form else has_starred(login)):
            continue
        pr = in_conflict(listed["number"])
        if pr is None:
            continue
        if done >= MAX_PUSHES:
            print(f"stopped at {MAX_PUSHES}; the rest wait for the next run")
            break
        try:
            if form:
                result = rebuild_form(pr, args.push)
            else:
                result = rebuild(args.repo, pr, main_sha, seen, args.push)
        except RuntimeError as exc:
            result, failed = f"failed: {exc}", failed + 1
        done += not result.startswith(("left", "failed"))
        print(f"#{pr['number']} {login}: {result}")
    print(f"{done} {'rebuilt' if args.push else 'to rebuild'}, {failed} failed")
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
