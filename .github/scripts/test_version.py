#!/usr/bin/env python3
"""Unit tests for the Conventional Commit version calculator (CI-02)."""

from __future__ import annotations

import os
import subprocess
import sys
import tempfile
import unittest

SCRIPT_DIR = os.path.dirname(os.path.abspath(__file__))
if SCRIPT_DIR not in sys.path:
    sys.path.insert(0, SCRIPT_DIR)

import version  # noqa: E402


class ParseTagTests(unittest.TestCase):
    def test_parses_semver_tag(self) -> None:
        self.assertEqual(version.parse_tag("v1.2.3"), (1, 2, 3))

    def test_rejects_non_semver_tags(self) -> None:
        for tag in (
            "1.2.3",
            "v1.2",
            "v1.2.3.4",
            "v1.2.3-rc.1",
            "v01.2.3",
            "v1.02.3",
            "v1.2.03",
            "v1.2.3 ",
            "v1.2.\u0663",
            "v\uff11.2.3",
            "v1.2.3\u00e9",
            "",
        ):
            self.assertIsNone(version.parse_tag(tag), tag)

    def test_accepts_zero_components(self) -> None:
        self.assertEqual(version.parse_tag("v0.0.0"), (0, 0, 0))
        self.assertEqual(version.parse_tag("v0.1.0"), (0, 1, 0))
        self.assertEqual(version.parse_tag("v10.20.30"), (10, 20, 30))

    def test_latest_version_picks_highest_semver_not_last(self) -> None:
        tags = ["v0.2.0", "v0.10.0", "v0.9.9", "junk", "v0.1.0"]
        self.assertEqual(version.latest_version(tags), (0, 10, 0))

    def test_latest_version_none(self) -> None:
        self.assertIsNone(version.latest_version([]))
        self.assertIsNone(version.latest_version(["not-a-tag"]))


class CommitIncrementTests(unittest.TestCase):
    def test_feat_is_minor(self) -> None:
        self.assertEqual(
            version.commit_increment("feat: add discovery feed"), "minor"
        )
        self.assertEqual(
            version.commit_increment("feat(api): add route"), "minor"
        )

    def test_fix_is_patch(self) -> None:
        self.assertEqual(version.commit_increment("fix: handle empty list"), "patch")

    def test_other_types_are_patch(self) -> None:
        for message in (
            "docs: update readme",
            "chore(deps): bump",
            "refactor: tidy",
            "test: add case",
            "Merge branch 'main'",
            "plain message without type",
        ):
            self.assertEqual(version.commit_increment(message), "patch", message)

    def test_bang_after_type_is_major(self) -> None:
        self.assertEqual(version.commit_increment("feat!: drop v1 API"), "major")
        self.assertEqual(version.commit_increment("fix(core)!: change"), "major")

    def test_breaking_change_footer_is_major(self) -> None:
        message = (
            "feat: change schema\n\n"
            "Some explanation.\n\n"
            "BREAKING CHANGE: config moved\n"
        )
        self.assertEqual(version.commit_increment(message), "major")

    def test_breaking_change_hyphen_footer_is_major(self) -> None:
        message = "fix: change\n\nBREAKING-CHANGE: renamed flag"
        self.assertEqual(version.commit_increment(message), "major")

    def test_breaking_footer_beats_feat(self) -> None:
        message = "feat: thing\n\nBREAKING CHANGE: yes"
        self.assertEqual(version.commit_increment(message), "major")

    def test_breaking_word_must_be_footer_style(self) -> None:
        message = "docs: mention BREAKING CHANGE: in prose\n\nnot a footer"
        self.assertEqual(version.commit_increment(message), "patch")

    def test_empty_message_is_patch(self) -> None:
        self.assertEqual(version.commit_increment(""), "patch")


class NextVersionTests(unittest.TestCase):
    def test_starts_at_0_1_0_without_tags(self) -> None:
        self.assertEqual(version.next_version(None, []), (0, 1, 0))
        self.assertEqual(
            version.next_version(None, ["feat!: initial"]), (0, 1, 0)
        )

    def test_no_commits_bumps_patch(self) -> None:
        self.assertEqual(version.next_version((1, 2, 3), []), (1, 2, 4))

    def test_patch_from_fixes_and_others(self) -> None:
        messages = ["fix: a", "chore: b", "docs: c"]
        self.assertEqual(version.next_version((0, 2, 1), messages), (0, 2, 2))

    def test_minor_beats_patch(self) -> None:
        messages = ["fix: a", "feat: b", "docs: c"]
        self.assertEqual(version.next_version((0, 2, 1), messages), (0, 3, 0))

    def test_major_beats_minor_and_resets(self) -> None:
        messages = [
            "feat: a",
            "feat!: b",
            "fix: c\n\nBREAKING CHANGE: gone",
        ]
        self.assertEqual(version.next_version((1, 2, 3), messages), (2, 0, 0))

    def test_bump_helpers(self) -> None:
        self.assertEqual(version.bump((1, 2, 3), "major"), (2, 0, 0))
        self.assertEqual(version.bump((1, 2, 3), "minor"), (1, 3, 0))
        self.assertEqual(version.bump((1, 2, 3), "patch"), (1, 2, 4))


class GitHistoryTests(unittest.TestCase):
    def _git(self, repo: str, *args: str) -> None:
        env = dict(os.environ)
        env.update(
            {
                "GIT_AUTHOR_NAME": "Test",
                "GIT_AUTHOR_EMAIL": "test@example.com",
                "GIT_COMMITTER_NAME": "Test",
                "GIT_COMMITTER_EMAIL": "test@example.com",
            }
        )
        subprocess.run(
            ["git", "-C", repo, *args],
            check=True,
            capture_output=True,
            text=True,
            env=env,
        )

    def _commit(self, repo: str, message: str, filename: str) -> None:
        with open(os.path.join(repo, filename), "w", encoding="utf-8") as handle:
            handle.write(message)
        self._git(repo, "add", filename)
        self._git(repo, "commit", "-m", message)

    def test_compute_repository_history(self) -> None:
        with tempfile.TemporaryDirectory() as repo:
            self._git(repo, "init")
            self._commit(repo, "chore: initial scaffold", "a.txt")
            self.assertEqual(version.compute(repo), ((0, 1, 0), None))

            self._git(repo, "tag", "v0.1.0")
            self._commit(repo, "fix: bug", "b.txt")
            self.assertEqual(version.compute(repo), ((0, 1, 1), "v0.1.0"))

            self._git(repo, "tag", "v0.1.1")
            self._commit(repo, "feat: new thing", "c.txt")
            self.assertEqual(version.compute(repo), ((0, 2, 0), "v0.1.1"))

            self._git(repo, "tag", "v0.2.0")
            self._commit(
                repo,
                "feat(api): rename endpoint\n\nBREAKING CHANGE: removed old route",
                "d.txt",
            )
            self.assertEqual(version.compute(repo), ((1, 0, 0), "v0.2.0"))

    def test_uses_highest_semver_tag_reachable(self) -> None:
        with tempfile.TemporaryDirectory() as repo:
            self._git(repo, "init")
            self._commit(repo, "chore: initial", "a.txt")
            self._git(repo, "tag", "v0.9.0")
            self._git(repo, "tag", "v0.10.0")
            self._commit(repo, "fix: after", "b.txt")
            self.assertEqual(version.compute(repo), ((0, 10, 1), "v0.10.0"))

    def test_rerun_reuses_tag_at_head(self) -> None:
        with tempfile.TemporaryDirectory() as repo:
            self._git(repo, "init")
            self._commit(repo, "feat: initial", "a.txt")
            self._git(repo, "tag", "v0.1.0")
            self.assertEqual(version.compute(repo), ((0, 1, 0), "v0.1.0"))
            self.assertEqual(version.compute(repo), ((0, 1, 0), "v0.1.0"))

    def test_rerun_reuses_annotated_tag_at_head(self) -> None:
        with tempfile.TemporaryDirectory() as repo:
            self._git(repo, "init")
            self._commit(repo, "feat: initial", "a.txt")
            self._git(repo, "tag", "-a", "v0.2.0", "-m", "release")
            self.assertEqual(version.compute(repo), ((0, 2, 0), "v0.2.0"))

    def test_rerun_reuses_highest_tag_at_head(self) -> None:
        with tempfile.TemporaryDirectory() as repo:
            self._git(repo, "init")
            self._commit(repo, "feat: initial", "a.txt")
            self._git(repo, "tag", "-a", "v0.1.0", "-m", "one")
            self._git(repo, "tag", "v0.3.0")
            self._git(repo, "tag", "-a", "v0.2.0", "-m", "two")
            self.assertEqual(version.compute(repo), ((0, 3, 0), "v0.3.0"))

    def test_rerun_at_head_ignores_non_canonical_tags(self) -> None:
        with tempfile.TemporaryDirectory() as repo:
            self._git(repo, "init")
            self._commit(repo, "feat: initial", "a.txt")
            self._git(repo, "tag", "v0.5.0")
            self._git(repo, "tag", "v01.9.0")
            self._git(repo, "tag", "v1.0.0-rc.1")
            self.assertEqual(version.compute(repo), ((0, 5, 0), "v0.5.0"))


if __name__ == "__main__":
    unittest.main()
