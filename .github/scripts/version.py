#!/usr/bin/env python3
"""Work out the next semantic version from Conventional Commits.

The version lives only in git tags.  This script is stdlib-only so it can run
on a bare GitHub Actions runner without installing project dependencies.

Rules (CI-02):
- No previous vX.Y.Z tag: start at 0.1.0.
- A commit with `!` after the type/scope or a `BREAKING CHANGE:` /
  `BREAKING-CHANGE:` footer bumps the major version.
- A `feat` commit bumps the minor version.
- Everything else (fix, docs, chore, merge, ...) bumps the patch version.
"""

from __future__ import annotations

import os
import re
import subprocess
import sys
from typing import Iterable, Optional, Sequence, Tuple

Version = Tuple[int, int, int]

SUBJECT_RE = re.compile(
    r"^(?P<type>[A-Za-z]+)(?:\((?P<scope>[^)]*)\))?(?P<bang>!)?:"
)
BREAKING_FOOTER_RE = re.compile(r"^BREAKING[ -]CHANGE:\s*", re.MULTILINE)
SEMVER_TAG_RE = re.compile(
    r"v(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)"
)


def parse_tag(tag: str) -> Optional[Version]:
    if not tag.isascii():
        return None
    match = SEMVER_TAG_RE.fullmatch(tag)
    if not match:
        return None
    return (int(match.group(1)), int(match.group(2)), int(match.group(3)))


def format_tag(version: Version) -> str:
    return "v{}.{}.{}".format(*version)


def latest_version(tags: Iterable[str]) -> Optional[Version]:
    versions = [v for v in (parse_tag(tag) for tag in tags) if v is not None]
    return max(versions) if versions else None


def commit_increment(message: str) -> str:
    """Classify one commit message as major, minor or patch."""
    message = message.strip()
    if not message:
        return "patch"

    first_line, _, body = message.partition("\n")
    first_line = first_line.strip()

    subject = SUBJECT_RE.match(first_line)
    if subject:
        if subject.group("bang"):
            return "major"
        commit_type = subject.group("type").lower()
    else:
        commit_type = ""

    if BREAKING_FOOTER_RE.search(body):
        return "major"
    if commit_type == "feat":
        return "minor"
    return "patch"


def bump(version: Version, increment: str) -> Version:
    major, minor, patch = version
    if increment == "major":
        return (major + 1, 0, 0)
    if increment == "minor":
        return (major, minor + 1, 0)
    return (major, minor, patch + 1)


def next_version(current: Optional[Version], messages: Sequence[str]) -> Version:
    if current is None:
        return (0, 1, 0)

    increments = {commit_increment(message) for message in messages}
    if "major" in increments:
        return bump(current, "major")
    if "minor" in increments:
        return bump(current, "minor")
    return bump(current, "patch")


def _run_git(args: Sequence[str]) -> str:
    return subprocess.run(
        ["git", *args],
        check=True,
        capture_output=True,
        text=True,
    ).stdout


def read_commits(tag: Optional[str], repo: str = ".") -> list[str]:
    revision = "HEAD" if tag is None else "{tag}..HEAD".format(tag=tag)
    raw = _run_git(["-C", repo, "log", "--format=%x1e%B", revision])
    return [entry.strip() for entry in raw.split("\x1e") if entry.strip()]


def read_tags(repo: str = ".") -> list[str]:
    raw = _run_git(["-C", repo, "tag", "--list", "v*", "--merged", "HEAD"])
    return [line.strip() for line in raw.splitlines() if line.strip()]


def _resolve_commit(revision: str, repo: str) -> str:
    return _run_git(
        ["-C", repo, "rev-parse", "--verify", revision]
    ).strip()


def tag_target_commit(tag: str, repo: str = ".") -> str:
    """Resolve a tag (annotated or lightweight) to the commit it points at."""
    return _resolve_commit(
        "refs/tags/{tag}^{{commit}}".format(tag=tag), repo
    )


def head_commit(repo: str = ".") -> str:
    return _resolve_commit("HEAD", repo)


def compute(repo: str = ".") -> Tuple[Version, Optional[str]]:
    tags = read_tags(repo)
    canonical: list[Tuple[Version, str]] = []
    for tag in tags:
        parsed = parse_tag(tag)
        if parsed is not None:
            canonical.append((parsed, tag))

    if not canonical:
        return (0, 1, 0), None

    # Idempotent reruns: if a canonical tag already points exactly at HEAD
    # (including annotated tags), reuse the highest such version.
    head = head_commit(repo)
    at_head = [
        parsed
        for parsed, tag in canonical
        if tag_target_commit(tag, repo) == head
    ]
    if at_head:
        reused = max(at_head)
        return reused, format_tag(reused)

    current, current_tag = max(canonical)
    messages = read_commits(current_tag, repo)
    return next_version(current, messages), current_tag


def main() -> int:
    version, current_tag = compute()
    version_text = "{}.{}.{}".format(*version)
    tag = format_tag(version)
    major_minor = "{}.{}".format(version[0], version[1])

    print(
        "current={current} next={tag}".format(
            current=current_tag or "(none)", tag=tag
        )
    )

    output_path = os.environ.get("GITHUB_OUTPUT")
    if output_path:
        with open(output_path, "a", encoding="utf-8") as output:
            output.write("version={}\n".format(version_text))
            output.write("major_minor={}\n".format(major_minor))
            output.write("tag={}\n".format(tag))
            output.write("previous_tag={}\n".format(current_tag or ""))
    return 0


if __name__ == "__main__":
    sys.exit(main())
