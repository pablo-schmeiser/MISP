#!/usr/bin/env python3
"""Add the API contract diff to a GitHub release's notes, keeping the existing text."""

import json
import re
import subprocess
import sys
import tempfile
from pathlib import Path

LIMIT = 125_000
START = "<!-- api-contract:start -->"
END = "<!-- api-contract:end -->"


def merge_notes(body: str, content: str) -> str:
    section = f"{START}\n{content.strip()}\n{END}"
    # A stray start marker must not swallow the hand-written text after it.
    pattern = f"{START}(?:(?!{START}).)*?{END}"
    merged, found = re.subn(pattern, lambda _: section, body, count=1, flags=re.DOTALL)
    if found:
        return merged
    return f"{body}\n\n{section}" if body else section


def gh_release(*args: str) -> str:
    return subprocess.run(
        ["gh", "release", *args], check=True, stdout=subprocess.PIPE, encoding="utf-8"
    ).stdout


def publish(tag: str, diff_path: Path, repo_url: str) -> None:
    body = json.loads(gh_release("view", tag, "--json", "body"))["body"] or ""
    notes = merge_notes(body, diff_path.read_text(encoding="utf-8"))
    if len(notes) > LIMIT:
        gh_release("upload", tag, str(diff_path), "--clobber")
        url = f"{repo_url}/releases/download/{tag}/{diff_path.name}"
        notes = merge_notes(body, f"## API Contract Changes\n\nToo long for these notes: [download the full list]({url}).")
        if len(notes) > LIMIT:
            print(f"::warning::Release notes are full; see the {diff_path.name} asset.")
            return
    with tempfile.TemporaryDirectory() as tmp:
        notes_path = Path(tmp) / "notes.md"
        notes_path.write_bytes(notes.encode("utf-8"))
        gh_release("edit", tag, "--notes-file", str(notes_path))


if __name__ == "__main__":
    publish(sys.argv[1], Path(sys.argv[2]), sys.argv[3])
