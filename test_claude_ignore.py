#!/usr/bin/env python3
"""Tests for claude-ignore. Run with: python3 test_claude_ignore.py"""

import importlib.util
import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

HERE = Path(__file__).parent.resolve()
SCRIPT = HERE / "claude-ignore.py"

# Load claude-ignore.py as a module (filename has a hyphen, so we use importlib)
spec = importlib.util.spec_from_file_location("claude_ignore", SCRIPT)
ci = importlib.util.module_from_spec(spec)
spec.loader.exec_module(ci)


# ---------------------------------------------------------------------------
# Unit tests: GitignoreMatcher
# ---------------------------------------------------------------------------

class MatcherTests(unittest.TestCase):
    """Unit tests for GitignoreMatcher — pattern translation, matching, negation."""

    def m(self, *lines):
        matcher = ci.GitignoreMatcher()
        matcher.add(lines)
        return matcher

    def test_empty_matcher_matches_nothing(self):
        self.assertFalse(self.m().matches("anything"))
        self.assertFalse(self.m().matches("a/b/c.txt"))

    def test_simple_extension(self):
        m = self.m("*.log")
        self.assertTrue(m.matches("foo.log"))
        self.assertTrue(m.matches("nested/dir/bar.log"))
        self.assertFalse(m.matches("foo.txt"))

    def test_exact_filename(self):
        m = self.m(".env")
        self.assertTrue(m.matches(".env"))
        self.assertTrue(m.matches("sub/.env"))
        self.assertFalse(m.matches(".envfile"))
        self.assertFalse(m.matches("envfile.env.bak"))

    def test_directory_only(self):
        m = self.m("build/")
        # A file named "build" should NOT match a dir-only pattern.
        self.assertFalse(m.matches("build", is_dir=False))
        self.assertTrue(m.matches("build", is_dir=True))

    def test_ancestor_directory_blocks_descendants(self):
        m = self.m("build/")
        # File inside ignored dir is blocked via ancestor match.
        self.assertTrue(m.matches("build/out.js"))
        self.assertTrue(m.matches("build/sub/deep.js"))

    def test_double_star_leading(self):
        m = self.m("**/node_modules/")
        self.assertTrue(m.matches("node_modules", is_dir=True))
        self.assertTrue(m.matches("node_modules/foo.js"))
        self.assertTrue(m.matches("a/b/node_modules/foo.js"))

    def test_double_star_trailing(self):
        m = self.m("logs/**")
        self.assertTrue(m.matches("logs/foo.txt"))
        self.assertTrue(m.matches("logs/a/b/c.txt"))

    def test_double_star_middle(self):
        m = self.m("a/**/b")
        self.assertTrue(m.matches("a/b"))
        self.assertTrue(m.matches("a/x/b"))
        self.assertTrue(m.matches("a/x/y/b"))
        # a/b matches the pattern; therefore a/b/c is ignored via ancestor
        # match (git semantics: everything under an ignored dir is ignored).
        self.assertTrue(m.matches("a/b/c"))
        # But a sibling that doesn't end in `b` is not blocked
        self.assertFalse(m.matches("a/x/c"))

    def test_anchored_pattern(self):
        m = self.m("/foo")
        self.assertTrue(m.matches("foo"))
        self.assertFalse(m.matches("sub/foo"))

    def test_unanchored_pattern(self):
        m = self.m("foo")
        self.assertTrue(m.matches("foo"))
        self.assertTrue(m.matches("sub/foo"))
        self.assertTrue(m.matches("a/b/foo"))

    def test_comments_and_blank_lines(self):
        m = self.m("", "# comment", "  ", "*.log")
        self.assertEqual(len(m.patterns), 1)
        self.assertTrue(m.matches("foo.log"))

    def test_negation_for_sibling_file(self):
        m = self.m("*.log", "!keep.log")
        self.assertTrue(m.matches("foo.log"))
        self.assertFalse(m.matches("keep.log"))

    def test_negation_inside_ignored_dir_does_not_apply(self):
        # Git semantics: a file inside an ignored directory cannot be
        # re-included. We match git here.
        m = self.m("secrets/", "!secrets/public.txt")
        self.assertTrue(m.matches("secrets/public.txt"))

    def test_question_mark(self):
        m = self.m("f?o.txt")
        self.assertTrue(m.matches("foo.txt"))
        self.assertTrue(m.matches("fxo.txt"))
        self.assertFalse(m.matches("foob.txt"))
        # ? doesn't cross /
        self.assertFalse(m.matches("f/o.txt"))

    def test_character_class(self):
        m = self.m("file[12].txt")
        self.assertTrue(m.matches("file1.txt"))
        self.assertTrue(m.matches("file2.txt"))
        self.assertFalse(m.matches("file3.txt"))

    def test_dotted_files(self):
        m = self.m(".env.*")
        self.assertTrue(m.matches(".env.local"))
        self.assertTrue(m.matches(".env.production"))
        self.assertFalse(m.matches(".env"))


# ---------------------------------------------------------------------------
# Unit tests: find_claudeignore_files (hierarchical lookup)
# ---------------------------------------------------------------------------

class FindFilesTests(unittest.TestCase):
    """Walk-up discovery of .claudeignore files."""

    def test_hierarchical_lookup(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()  # resolve macOS /tmp symlink
            (root / ".claudeignore").write_text("a\n")
            sub = root / "sub" / "deep"
            sub.mkdir(parents=True)
            (sub.parent / ".claudeignore").write_text("b\n")
            (sub / ".claudeignore").write_text("c\n")

            files = ci.find_claudeignore_files(sub)
            # Root-most first, leaf-most last — strict ordering.
            expected = [
                root / ".claudeignore",
                root / "sub" / ".claudeignore",
                root / "sub" / "deep" / ".claudeignore",
            ]
            self.assertEqual(files, expected)

    def test_no_files_found(self):
        with tempfile.TemporaryDirectory() as tmp:
            files = ci.find_claudeignore_files(Path(tmp))
            self.assertEqual(files, [])


# ---------------------------------------------------------------------------
# End-to-end: invoke the script as a subprocess
# ---------------------------------------------------------------------------

class HookEndToEndTests(unittest.TestCase):
    """Invoke the script as a subprocess against fixtures on disk."""

    def setUp(self):
        self.tmpdir = tempfile.mkdtemp()
        # Resolve symlinks (macOS /tmp -> /private/tmp) so the cwd we pass
        # to the subprocess matches what Path.resolve() returns inside it.
        self.root = Path(self.tmpdir).resolve()
        (self.root / ".claudeignore").write_text(
            "\n".join(
                [
                    ".env",
                    "*.secret",
                    "secrets/",
                    "build/",
                    "**/node_modules/",
                    "*.log",
                ]
            )
            + "\n"
        )
        # Create the files so .is_dir() etc work
        (self.root / ".env").write_text("")
        (self.root / "app.secret").write_text("")
        (self.root / "ok.txt").write_text("")
        (self.root / "foo.log").write_text("")
        (self.root / "secrets").mkdir()
        (self.root / "secrets" / "private.txt").write_text("")
        (self.root / "build").mkdir()
        (self.root / "build" / "out.js").write_text("")
        (self.root / "node_modules").mkdir()
        (self.root / "node_modules" / "foo.js").write_text("")
        (self.root / "sub" / "node_modules").mkdir(parents=True)
        (self.root / "sub" / "node_modules" / "bar.js").write_text("")
        (self.root / "sub" / "file.txt").write_text("")

    def tearDown(self):
        shutil.rmtree(self.tmpdir, ignore_errors=True)

    def run_hook(self, payload, cwd=None):
        cwd = cwd or self.root
        proc = subprocess.run(
            [sys.executable, str(SCRIPT)],
            input=json.dumps(payload),
            text=True,
            capture_output=True,
            cwd=str(cwd),
        )
        return proc.returncode, proc.stdout, proc.stderr

    def assert_blocked(self, path):
        rc, _, err = self.run_hook({"tool_input": {"file_path": str(path)}})
        self.assertEqual(rc, 2, f"expected block for {path}, stderr: {err}")

    def assert_allowed(self, path):
        rc, _, err = self.run_hook({"tool_input": {"file_path": str(path)}})
        self.assertEqual(rc, 0, f"expected allow for {path}, stderr: {err}")

    def test_blocks_matched_paths(self):
        for p in [
            ".env",
            "app.secret",
            "secrets/private.txt",
            "build/out.js",
            "node_modules/foo.js",
            "sub/node_modules/bar.js",
            "foo.log",
        ]:
            with self.subTest(path=p):
                self.assert_blocked(self.root / p)

    def test_allows_unmatched_paths(self):
        for p in ["ok.txt", "sub/file.txt"]:
            with self.subTest(path=p):
                self.assert_allowed(self.root / p)

    def test_allows_paths_with_no_claudeignore_ancestor(self):
        # /etc/hosts has no .claudeignore in any ancestor → allowed
        self.assert_allowed(Path("/etc/hosts"))

    def test_allows_when_no_file_path_in_payload(self):
        rc, _, _ = self.run_hook({"tool_input": {}})
        self.assertEqual(rc, 0)
        rc, _, _ = self.run_hook({})
        self.assertEqual(rc, 0)

    def test_allows_when_stdin_is_not_json(self):
        proc = subprocess.run(
            [sys.executable, str(SCRIPT)],
            input="not json at all",
            text=True,
            capture_output=True,
            cwd=str(self.root),
        )
        self.assertEqual(proc.returncode, 0)

    def test_accepts_path_field_alias(self):
        # Some tool calls use `path` instead of `file_path`
        rc, _, _ = self.run_hook({"tool_input": {"path": str(self.root / ".env")}})
        self.assertEqual(rc, 2)

    def test_hierarchical_merge_picks_up_sub_claudeignore(self):
        # A .claudeignore deeper than cwd should still apply, because the
        # lookup walks up from the FILE's parent, not from cwd.
        sub = self.root / "sub"
        (sub / ".claudeignore").write_text("file.txt\n")
        # cwd is still self.root; file is sub/file.txt
        self.assert_blocked(sub / "file.txt")
        # ok.txt at root is still allowed (no matching pattern anywhere)
        self.assert_allowed(self.root / "ok.txt")

    def test_anchored_pattern_relative_to_claudeignore_dir(self):
        # Anchored pattern "/foo" in sub/.claudeignore should match only
        # sub/foo, not sub/x/foo (anchored to sub, not to the project root).
        sub = self.root / "sub"
        (sub / "anchored").mkdir()
        (sub / "anchored" / "foo").write_text("")
        (sub / ".claudeignore").write_text("/foo\n")
        (sub / "foo").write_text("")
        self.assert_blocked(sub / "foo")
        self.assert_allowed(sub / "anchored" / "foo")

    def test_symlink_inside_cwd_is_blocked(self):
        # safe.txt -> .env should still be blocked: resolve() follows the
        # symlink, so the matcher sees the real (ignored) target path.
        link = self.root / "safe.txt"
        os.symlink(self.root / ".env", link)
        self.assert_blocked(link)

    def test_relative_dotdot_path_is_resolved(self):
        # A "../foo" payload from a subdir should resolve to root/foo and
        # be matched normally — paths are resolved before lookup.
        sub = self.root / "sub"
        rc, _, err = self.run_hook(
            {"tool_input": {"file_path": "../.env"}}, cwd=sub
        )
        self.assertEqual(rc, 2, f"expected block, stderr: {err}")

    def test_invalid_utf8_in_claudeignore_fails_closed(self):
        # Corrupt the .claudeignore — hook must block (exit 2) rather than
        # silently dropping that file's rules. A security tool can't safely
        # treat unreadable rule files as "no rules".
        (self.root / ".claudeignore").write_bytes(b"*.log\n\xff\xfe\n")
        rc, _, err = self.run_hook(
            {"tool_input": {"file_path": str(self.root / "ok.txt")}}
        )
        self.assertEqual(rc, 2)
        self.assertIn("cannot read", err)

    def test_walk_up_works_independent_of_cwd(self):
        # Run hook from a completely unrelated cwd; should still apply
        # the .claudeignore that lives above the target file.
        with tempfile.TemporaryDirectory() as other_cwd:
            rc, _, err = self.run_hook(
                {"tool_input": {"file_path": str(self.root / ".env")}},
                cwd=Path(other_cwd),
            )
            self.assertEqual(rc, 2, f"expected block, stderr: {err}")


# ---------------------------------------------------------------------------
# End-to-end: PostToolUse hook for Grep
# ---------------------------------------------------------------------------

class PostHookTests(unittest.TestCase):
    """PostToolUse hook filters Grep responses that reference ignored paths."""

    def setUp(self):
        self.tmpdir = tempfile.mkdtemp()
        self.root = Path(self.tmpdir).resolve()
        (self.root / ".claudeignore").write_text(
            ".env\nsecrets/\n*.pem\n"
        )
        (self.root / ".env").write_text("API_KEY=sk-123\n")
        (self.root / "ok.py").write_text("x = 1\n")
        (self.root / "other.py").write_text("y = 2\n")
        (self.root / "key.pem").write_text("---PRIV---\n")
        (self.root / "secrets").mkdir()
        (self.root / "secrets" / "tok.txt").write_text("hush\n")

    def tearDown(self):
        shutil.rmtree(self.tmpdir, ignore_errors=True)

    def run_post(self, response, *, tool_name="Grep", search_path=None, extra_input=None):
        tool_input = {"path": str(search_path or self.root)}
        if extra_input:
            tool_input.update(extra_input)
        payload = {
            "hook_event_name": "PostToolUse",
            "tool_name": tool_name,
            "tool_input": tool_input,
            "tool_response": response,
        }
        proc = subprocess.run(
            [sys.executable, str(SCRIPT)],
            input=json.dumps(payload),
            text=True, capture_output=True, cwd=str(self.root),
        )
        return proc.returncode, proc.stdout, proc.stderr

    def _assert_blocked(self, stdout, *, must_mention=None):
        decision = json.loads(stdout)
        self.assertEqual(decision.get("decision"), "block")
        self.assertIn("claude-ignore", decision.get("reason", ""))
        if must_mention:
            self.assertIn(must_mention, decision["reason"])

    def test_ignores_non_grep_tools(self):
        # PostToolUse for Read shouldn't do anything — pre-hook already gates.
        rc, stdout, _ = self.run_post("anything", tool_name="Read")
        self.assertEqual(rc, 0)
        self.assertEqual(stdout, "")

    def test_blocks_content_mode_when_response_mentions_ignored_file(self):
        response = ".env:1:API_KEY=sk-123\nok.py:1:x = 1\n"
        rc, stdout, _ = self.run_post(response)
        self.assertEqual(rc, 0)
        self._assert_blocked(stdout, must_mention=".env")

    def test_allows_when_response_only_references_safe_files(self):
        response = "ok.py:1:x = 1\nother.py:1:y = 2\n"
        rc, stdout, _ = self.run_post(response)
        self.assertEqual(rc, 0)
        self.assertEqual(stdout, "")

    def test_blocks_match_inside_ignored_directory(self):
        response = "secrets/tok.txt:1:hush\n"
        rc, stdout, _ = self.run_post(response)
        self.assertEqual(rc, 0)
        self._assert_blocked(stdout, must_mention="secrets/tok.txt")

    def test_blocks_files_with_matches_mode(self):
        # files_with_matches mode: one path per line, no `:N:` suffix
        response = ".env\nok.py\n"
        rc, stdout, _ = self.run_post(response)
        self.assertEqual(rc, 0)
        self._assert_blocked(stdout, must_mention=".env")

    def test_blocks_count_mode(self):
        response = ".env:5\nok.py:2\n"
        rc, stdout, _ = self.run_post(response)
        self.assertEqual(rc, 0)
        self._assert_blocked(stdout, must_mention=".env")

    def test_blocks_context_mode_with_dash_separator(self):
        # Context lines use `path-N-content`
        response = "key.pem-1-PRIVATE\nok.py-2-x = 1\n"
        rc, stdout, _ = self.run_post(response)
        self.assertEqual(rc, 0)
        self._assert_blocked(stdout, must_mention="key.pem")

    def test_blocks_absolute_paths(self):
        response = f"{self.root}/.env:1:secret\n"
        rc, stdout, _ = self.run_post(response)
        self.assertEqual(rc, 0)
        self._assert_blocked(stdout, must_mention=".env")

    def test_allows_when_no_claudeignore_in_scope(self):
        (self.root / ".claudeignore").unlink()
        response = ".env:1:foo\n"
        rc, stdout, _ = self.run_post(response)
        self.assertEqual(rc, 0)
        self.assertEqual(stdout, "")

    def test_handles_dict_tool_response(self):
        # Some hosts wrap the tool response as a dict — serialize and scan.
        payload = {
            "hook_event_name": "PostToolUse",
            "tool_name": "Grep",
            "tool_input": {"path": str(self.root)},
            "tool_response": {"output": ".env:1:API=x\n", "mode": "content"},
        }
        proc = subprocess.run(
            [sys.executable, str(SCRIPT)],
            input=json.dumps(payload),
            text=True, capture_output=True, cwd=str(self.root),
        )
        self.assertEqual(proc.returncode, 0)
        self._assert_blocked(proc.stdout, must_mention=".env")

    def test_falls_back_to_cwd_when_path_missing(self):
        # No `path` in tool_input → use cwd (we run from self.root).
        payload = {
            "hook_event_name": "PostToolUse",
            "tool_name": "Grep",
            "tool_input": {"pattern": "API"},
            "tool_response": ".env:1:API_KEY=x\n",
        }
        proc = subprocess.run(
            [sys.executable, str(SCRIPT)],
            input=json.dumps(payload),
            text=True, capture_output=True, cwd=str(self.root),
        )
        self.assertEqual(proc.returncode, 0)
        self._assert_blocked(proc.stdout, must_mention=".env")

    def test_allows_when_ignored_basename_appears_only_in_content(self):
        # `.env` as substring of a match line shouldn't trip the filter when
        # no real file path resolves to an ignored target. Here we grep a
        # source file that mentions ".env" as a string literal — extractor
        # would consider the first token before `:N:` which IS the source
        # file (ok.py), not `.env`, so we should allow.
        response = 'ok.py:1:loader.load(".env")\n'
        rc, stdout, _ = self.run_post(response)
        self.assertEqual(rc, 0)
        self.assertEqual(stdout, "")


# ---------------------------------------------------------------------------
# End-to-end: subcommands
# ---------------------------------------------------------------------------

class SubcommandTests(unittest.TestCase):
    """init / upgrade / uninstall / --version / --help via subprocess."""

    def test_help(self):
        proc = subprocess.run(
            [sys.executable, str(SCRIPT), "--help"],
            capture_output=True, text=True,
        )
        self.assertEqual(proc.returncode, 0)
        self.assertIn("claude-ignore", proc.stdout)
        self.assertIn("init", proc.stdout)
        self.assertIn("upgrade", proc.stdout)
        self.assertIn("uninstall", proc.stdout)

    def test_unknown_command_exits_nonzero(self):
        proc = subprocess.run(
            [sys.executable, str(SCRIPT), "bogus"],
            capture_output=True, text=True,
        )
        self.assertEqual(proc.returncode, 1)
        self.assertIn("unknown command", proc.stderr)

    def test_init_creates_claudeignore_with_starter_patterns(self):
        with tempfile.TemporaryDirectory() as tmp:
            proc = subprocess.run(
                [sys.executable, str(SCRIPT), "init"],
                capture_output=True, text=True, cwd=tmp,
            )
            self.assertEqual(proc.returncode, 0)
            created = Path(tmp) / ".claudeignore"
            self.assertTrue(created.exists())
            content = created.read_text()
            for expected in (".env", ".env.*", "*.pem", "*.key", "secrets/"):
                self.assertIn(expected, content)

    def test_init_does_not_overwrite(self):
        with tempfile.TemporaryDirectory() as tmp:
            existing = Path(tmp) / ".claudeignore"
            existing.write_text("my-custom-pattern\n")
            proc = subprocess.run(
                [sys.executable, str(SCRIPT), "init"],
                capture_output=True, text=True, cwd=tmp,
            )
            self.assertEqual(proc.returncode, 0)
            self.assertEqual(existing.read_text(), "my-custom-pattern\n")
            self.assertIn("already exists", proc.stdout)

    def _env_with_overrides(self, tmp: Path) -> dict:
        env = dict(os.environ)
        env["CLAUDE_IGNORE_SETTINGS_PATH"] = str(tmp / "settings.json")
        env["CLAUDE_IGNORE_VERSION_FILE"] = str(tmp / "VERSION")
        env["CLAUDE_IGNORE_BIN_PATH"] = str(tmp / "claude-ignore")
        return env

    def test_version_reads_version_file(self):
        with tempfile.TemporaryDirectory() as tmp:
            tmp_p = Path(tmp)
            (tmp_p / "VERSION").write_text("abc1234\n")
            proc = subprocess.run(
                [sys.executable, str(SCRIPT), "--version"],
                capture_output=True, text=True,
                env=self._env_with_overrides(tmp_p),
            )
            self.assertEqual(proc.returncode, 0)
            self.assertEqual(proc.stdout.strip(), "abc1234")

    def test_version_when_file_missing(self):
        with tempfile.TemporaryDirectory() as tmp:
            proc = subprocess.run(
                [sys.executable, str(SCRIPT), "--version"],
                capture_output=True, text=True,
                env=self._env_with_overrides(Path(tmp)),
            )
            self.assertEqual(proc.returncode, 0)
            self.assertIn("unknown", proc.stdout)

    def test_uninstall_removes_hook_and_files(self):
        with tempfile.TemporaryDirectory() as tmp:
            tmp_p = Path(tmp)
            settings = {
                "hooks": {
                    "PreToolUse": [
                        {
                            "matcher": "Read|Edit|Write",
                            "hooks": [
                                {"type": "command", "command": "claude-ignore"},
                                {"type": "command", "command": "other-hook"},
                            ],
                        }
                    ]
                },
                "otherKey": {"keep": "me"},
            }
            (tmp_p / "settings.json").write_text(json.dumps(settings))
            (tmp_p / "VERSION").write_text("v1\n")
            (tmp_p / "claude-ignore").write_text("#!/bin/sh\n")

            proc = subprocess.run(
                [sys.executable, str(SCRIPT), "uninstall"],
                capture_output=True, text=True,
                env=self._env_with_overrides(tmp_p),
            )
            self.assertEqual(proc.returncode, 0, proc.stderr)

            # Other hook preserved, claude-ignore entry gone
            new_settings = json.loads((tmp_p / "settings.json").read_text())
            entries = new_settings["hooks"]["PreToolUse"][0]["hooks"]
            commands = [h["command"] for h in entries]
            self.assertNotIn("claude-ignore", commands)
            self.assertIn("other-hook", commands)
            self.assertEqual(new_settings["otherKey"], {"keep": "me"})

            # Binary + VERSION gone
            self.assertFalse((tmp_p / "claude-ignore").exists())
            self.assertFalse((tmp_p / "VERSION").exists())

    def test_uninstall_removes_post_tool_use_entry(self):
        # Uninstall must clean BOTH PreToolUse and PostToolUse entries.
        # Preserves unrelated hooks under either event.
        with tempfile.TemporaryDirectory() as tmp:
            tmp_p = Path(tmp)
            settings = {
                "hooks": {
                    "PreToolUse": [
                        {"matcher": "Read", "hooks": [
                            {"type": "command", "command": "claude-ignore"},
                        ]},
                    ],
                    "PostToolUse": [
                        {"matcher": "Grep", "hooks": [
                            {"type": "command", "command": "claude-ignore"},
                            {"type": "command", "command": "other-hook"},
                        ]},
                    ],
                },
            }
            (tmp_p / "settings.json").write_text(json.dumps(settings))
            proc = subprocess.run(
                [sys.executable, str(SCRIPT), "uninstall"],
                capture_output=True, text=True,
                env=self._env_with_overrides(tmp_p),
            )
            self.assertEqual(proc.returncode, 0, proc.stderr)
            new_settings = json.loads((tmp_p / "settings.json").read_text())
            # PreToolUse: only had claude-ignore → whole event key gone
            self.assertNotIn("PreToolUse", new_settings.get("hooks", {}))
            # PostToolUse: claude-ignore removed, other-hook preserved
            post = new_settings["hooks"]["PostToolUse"]
            commands = [h["command"] for h in post[0]["hooks"]]
            self.assertEqual(commands, ["other-hook"])

    def test_uninstall_clears_empty_hooks_section(self):
        with tempfile.TemporaryDirectory() as tmp:
            tmp_p = Path(tmp)
            settings = {
                "hooks": {
                    "PreToolUse": [
                        {
                            "matcher": "Read",
                            "hooks": [
                                {"type": "command", "command": "claude-ignore"}
                            ],
                        }
                    ]
                }
            }
            (tmp_p / "settings.json").write_text(json.dumps(settings))

            proc = subprocess.run(
                [sys.executable, str(SCRIPT), "uninstall"],
                capture_output=True, text=True,
                env=self._env_with_overrides(tmp_p),
            )
            self.assertEqual(proc.returncode, 0, proc.stderr)
            new_settings = json.loads((tmp_p / "settings.json").read_text())
            # hooks key removed entirely when nothing remains
            self.assertNotIn("hooks", new_settings)

    def test_uninstall_removes_every_form_the_installer_wrote(self):
        # The home-relative path of today, plus the absolute path and the
        # bare name of older installers.
        with tempfile.TemporaryDirectory() as tmp:
            tmp_p = Path(tmp)
            settings = {
                "hooks": {
                    "PreToolUse": [
                        {"matcher": "Read", "hooks": [
                            {"type": "command", "command": "~/.local/bin/claude-ignore"},
                            {"type": "command", "command": str(tmp_p / "claude-ignore")},
                            {"type": "command", "command": "claude-ignore"},
                            {"type": "command", "command": "other-hook"},
                        ]},
                    ],
                },
            }
            (tmp_p / "settings.json").write_text(json.dumps(settings))
            proc = subprocess.run(
                [sys.executable, str(SCRIPT), "uninstall"],
                capture_output=True, text=True,
                env=self._env_with_overrides(tmp_p),
            )
            self.assertEqual(proc.returncode, 0, proc.stderr)
            new_settings = json.loads((tmp_p / "settings.json").read_text())
            commands = [
                h["command"] for h in new_settings["hooks"]["PreToolUse"][0]["hooks"]
            ]
            self.assertEqual(commands, ["other-hook"])


# ---------------------------------------------------------------------------
# End-to-end: install.sh
# ---------------------------------------------------------------------------

HOOK = "~/.local/bin/claude-ignore"

# Stands in for curl: serves the claude-ignore.py of this checkout, and fails
# every other request (the lookup of the version, which then is "unknown").
FAKE_CURL = """#!/bin/sh
out=""
url=""
while [ $# -gt 0 ]; do
  case "$1" in
    -o) out="$2"; shift 2 ;;
    -*) shift ;;
    *) url="$1"; shift ;;
  esac
done
case "$url" in
  */claude-ignore.py) cp "$CLAUDE_IGNORE_TEST_SCRIPT" "$out" ;;
  *) exit 22 ;;
esac
"""


@unittest.skipUnless(shutil.which("bash"), "install.sh needs bash")
class InstallerTests(unittest.TestCase):
    """install.sh in a temporary home, with no network."""

    def setUp(self):
        self.home = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.home)
        fake_bin = self.home / "fake-bin"
        fake_bin.mkdir()
        (fake_bin / "curl").write_text(FAKE_CURL)
        (fake_bin / "curl").chmod(0o755)
        self.env = dict(os.environ)
        self.env.update(
            HOME=str(self.home),
            PATH=f"{fake_bin}{os.pathsep}{self.env['PATH']}",
            CLAUDE_IGNORE_TEST_SCRIPT=str(SCRIPT),
            # The hash in install.sh is brought in line at commit time (see
            # .githooks/pre-commit), so it lags behind while developing.
            CLAUDE_IGNORE_SKIP_SHA="1",
        )
        self.settings = self.home / ".claude" / "settings.json"

    def install(self):
        proc = subprocess.run(
            ["bash", str(HERE / "install.sh")],
            capture_output=True, text=True, env=self.env, cwd=self.home,
        )
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        return proc.stdout

    def write_settings(self, pre_commands, post_commands):
        self.settings.parent.mkdir(parents=True, exist_ok=True)
        self.settings.write_text(json.dumps({
            "hooks": {
                "PreToolUse": [{
                    "matcher": "Read|Edit|Write|Glob|Grep|MultiEdit",
                    "hooks": [{"type": "command", "command": c} for c in pre_commands],
                }],
                "PostToolUse": [{
                    "matcher": "Grep",
                    "hooks": [{"type": "command", "command": c} for c in post_commands],
                }],
            },
            "otherKey": {"keep": "me"},
        }))

    def commands(self):
        data = json.loads(self.settings.read_text())
        return {
            event: [h["command"] for h in data["hooks"][event][0]["hooks"]]
            for event in ("PreToolUse", "PostToolUse")
        }

    def test_fresh_install_writes_a_home_relative_hook(self):
        self.install()
        self.assertTrue(os.access(self.home / ".local/bin/claude-ignore", os.X_OK))
        self.assertEqual(
            self.commands(), {"PreToolUse": [HOOK], "PostToolUse": [HOOK]}
        )
        # No path of this machine ends up in a file that other homes may share.
        self.assertNotIn(str(self.home), self.settings.read_text())

    def test_hook_command_resolves_in_the_home_of_whoever_runs_it(self):
        # The same settings.json, read from two homes (the host and a
        # container that mounts ~/.claude): the shell that runs the hook
        # expands "~" to the home it runs in.
        self.install()
        other_home = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, other_home)
        (other_home / ".local/bin").mkdir(parents=True)
        shutil.copy(self.home / ".local/bin/claude-ignore",
                    other_home / ".local/bin/claude-ignore")
        command = self.commands()["PreToolUse"][0]
        for home in (self.home, other_home):
            proc = subprocess.run(
                ["/bin/sh", "-c", f"{command} --help"],
                capture_output=True, text=True, env={**self.env, "HOME": str(home)},
            )
            self.assertEqual(proc.returncode, 0, proc.stderr)

    def test_migrates_what_older_installers_wrote(self):
        own_absolute = str(self.home / ".local/bin/claude-ignore")
        self.write_settings(
            pre_commands=["other-hook", own_absolute],
            post_commands=["claude-ignore"],
        )
        out = self.install()
        self.assertIn("migrated to home-relative path", out)
        self.assertEqual(
            self.commands(),
            {"PreToolUse": ["other-hook", HOOK], "PostToolUse": [HOOK]},
        )
        data = json.loads(self.settings.read_text())
        self.assertEqual(data["otherKey"], {"keep": "me"})

    def test_replaces_the_absolute_path_of_another_home(self):
        # Left by an older installer that ran in a devcontainer mounting
        # this ~/.claude (or on the host, seen from the container).
        self.write_settings(
            pre_commands=[HOOK, "/home/node/.local/bin/claude-ignore"],
            post_commands=["/Users/someone/.local/bin/claude-ignore", "other-hook"],
        )
        self.install()
        self.assertEqual(
            self.commands(),
            {"PreToolUse": [HOOK], "PostToolUse": ["other-hook", HOOK]},
        )

    def test_keeps_commands_that_only_mention_the_script(self):
        wrapped = "timeout 5 /home/node/.local/bin/claude-ignore"
        self.write_settings(pre_commands=[wrapped], post_commands=[])
        self.install()
        self.assertEqual(self.commands()["PreToolUse"], [wrapped, HOOK])

    def test_second_run_changes_nothing(self):
        self.install()
        before = self.settings.read_text()
        out = self.install()
        self.assertIn("already configured", out)
        self.assertEqual(self.settings.read_text(), before)
        self.assertEqual(list(self.settings.parent.glob("settings.json.bak.*")), [])


if __name__ == "__main__":
    unittest.main(verbosity=2)
