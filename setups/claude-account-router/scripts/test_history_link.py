#!/usr/bin/env python3
"""claude-history-link tests: fake HOME, fake account store; nothing live is touched.

The linker runs as Claude Code runs it (`python3 -I <bin> hook`, JSON on stdin), so these
are subprocess tests. Stdlib unittest only.
Run: python3 setups/claude-account-router/scripts/test_history_link.py
"""
import json
import os
import shutil
import sqlite3
import stat
import subprocess
import tempfile
import unittest
from pathlib import Path

HERE = Path(__file__).resolve().parent.parent          # setups/claude-account-router
BIN = HERE / "bin" / "claude-history-link"

SID = "9764b2af-b1cb-4912-bf6c-a385d018d8ef"
SID2 = "1cc0009e-1bd2-4ff3-bb2d-3b10f83dac87"
FOLDER = "-Users-x-orca-projects-management-personal"
MARKERS = ("ORCA_STRUCTURED_SESSION", "ORCA_AGENT_SESSION_ID", "ORCA_USER_DATA_PATH",
           "ORCA_PANE_KEY", "ORCA_WORKTREE_ID")


def scrubbed_env():
    """The caller's env without anything that could steer the linker.

    These tests often run inside an Orca terminal, which already carries ORCA_* and
    CLAUDE_* variables; left in, the "no Orca marker" tests would test nothing."""
    return {k: v for k, v in os.environ.items()
            if not k.startswith(("ORCA_", "CLAUDE_", "XDG_"))}


class HistoryLinkCase(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="history-link-test-")).resolve()
        self.home = self.tmp / "home"
        self.store = self.home / ".claude-accounts"
        for acct in ("harrison", "personal", "minimal", "terradev"):
            (self.store / acct / "projects").mkdir(parents=True)
            (self.store / acct / "settings.json").write_text("{}\n")
        (self.store / ".default").write_text("harrison\n")
        self.log = self.home / ".local/state/claude-router/history-links.log"

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    # --- helpers ---------------------------------------------------------------
    def base_env(self):
        return {**scrubbed_env(), "HOME": str(self.home), "CLAUDE_ACCOUNT_STORE": str(self.store)}

    def run_hook(self, payload, **env):
        stdin = payload if isinstance(payload, str) else json.dumps(payload)
        p = subprocess.run(["python3", "-I", str(BIN), "hook"], input=stdin, text=True,
                           capture_output=True, env={**self.base_env(), **env}, timeout=30)
        self.assertEqual(p.returncode, 0)
        self.assertEqual(p.stdout, "")
        self.assertEqual(p.stderr, "")
        return p

    def transcript(self, acct, folder=FOLDER, sid=SID):
        path = self.store / acct / "projects" / folder / f"{sid}.jsonl"
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text('{"type":"user"}\n')
        return path

    def payload(self, path, sid=SID):
        return {"session_id": sid, "transcript_path": str(path), "cwd": "/x",
                "hook_event_name": "Stop"}

    def target(self, folder=FOLDER, sid=SID):
        return self.store / "harrison" / "projects" / folder / f"{sid}.jsonl"

    def personal_env(self, **extra):
        return {"ORCA_STRUCTURED_SESSION": "1", "CLAUDE_CONFIG_DIR": str(self.store / "personal"),
                **extra}

    def log_lines(self, action=None):
        if not self.log.exists():
            return []
        lines = self.log.read_text().splitlines()
        return [l for l in lines if action is None or l.split(" ")[1] == action]

    def all_named(self, sid=SID):
        return sorted(p for p in self.tmp.rglob(f"{sid}.jsonl"))


class Hook(HistoryLinkCase):
    def test_env_is_scrubbed(self):
        env = self.base_env()
        self.assertFalse([k for k in env if k.startswith(("ORCA_", "CLAUDE_"))
                          and k != "CLAUDE_ACCOUNT_STORE"])

    def test_links_chat_view_chat(self):
        src = self.transcript("personal")
        self.run_hook(self.payload(src), **self.personal_env())
        self.assertTrue(os.path.samefile(self.target(), src))
        self.assertEqual(src.stat().st_nlink, 2)
        linked = self.log_lines("linked")
        self.assertEqual(len(linked), 1)
        self.assertIn(f"session={SID}", linked[0])
        self.assertIn("account=personal", linked[0])
        self.assertIn(f"folder={FOLDER}", linked[0])

    def test_each_marker_alone_links(self):
        for i, marker in enumerate(MARKERS):
            with self.subTest(marker=marker):
                sid = f"0000000{i}-0000-4000-8000-000000000000"
                src = self.transcript("personal", sid=sid)
                self.run_hook(self.payload(src, sid), **{
                    marker: "x", "CLAUDE_CONFIG_DIR": str(self.store / "personal")})
                self.assertTrue(os.path.samefile(self.target(sid=sid), src))

    def test_second_run_is_silent_noop(self):
        src = self.transcript("personal")
        self.run_hook(self.payload(src), **self.personal_env())
        self.run_hook(self.payload(src), **self.personal_env())
        self.assertEqual(len(self.log_lines("linked")), 1)
        self.assertEqual(len(self.log_lines()), 1)

    def test_skips_without_orca_marker(self):
        src = self.transcript("personal")
        self.run_hook(self.payload(src), CLAUDE_CONFIG_DIR=str(self.store / "personal"))
        self.assertFalse(self.target().exists())

    def test_skips_default_account(self):
        src = self.transcript("harrison")
        self.run_hook(self.payload(src), ORCA_STRUCTURED_SESSION="1",
                      CLAUDE_CONFIG_DIR=str(self.store / "harrison"))
        self.assertEqual(self.all_named(), [src])
        self.assertEqual(src.stat().st_nlink, 1)

    def test_skips_config_dir_outside_store(self):
        outside = self.home / ".claude"
        src = outside / "projects" / FOLDER / f"{SID}.jsonl"
        src.parent.mkdir(parents=True)
        src.write_text("{}\n")
        self.run_hook(self.payload(src), ORCA_STRUCTURED_SESSION="1", CLAUDE_CONFIG_DIR=str(outside))
        self.run_hook(self.payload(src), ORCA_STRUCTURED_SESSION="1")      # unset
        self.assertFalse(self.target().exists())
        self.assertEqual(self.log_lines(), [])

    def test_trailing_slash_config_dir_links(self):
        src = self.transcript("personal")
        self.run_hook(self.payload(src), **self.personal_env(
            CLAUDE_CONFIG_DIR=str(self.store / "personal") + "/"))
        self.assertTrue(os.path.samefile(self.target(), src))

    def test_symlinked_config_dir_and_store_link(self):
        # Claude Code reports transcript_path under CLAUDE_CONFIG_DIR as given, symlink and all.
        src = self.transcript("personal")
        via = self.home / "personal-link"
        via.symlink_to(self.store / "personal")
        self.run_hook(self.payload(via / "projects" / FOLDER / f"{SID}.jsonl"),
                      **self.personal_env(CLAUDE_CONFIG_DIR=str(via)))
        self.assertTrue(os.path.samefile(self.target(), src))

        src2 = self.transcript("personal", sid=SID2)
        store_via = self.home / "store-link"
        store_via.symlink_to(self.store)
        self.run_hook(self.payload(store_via / "personal" / "projects" / FOLDER / f"{SID2}.jsonl", SID2),
                      **self.personal_env(CLAUDE_CONFIG_DIR=str(store_via / "personal"),
                                          CLAUDE_ACCOUNT_STORE=str(store_via)))
        self.assertTrue(os.path.samefile(self.target(sid=SID2), src2))
        self.assertFalse(os.path.islink(self.target(sid=SID2)))

    def test_skips_bad_session_id(self):
        for sid in ("abc", "../../x", SID.upper()):
            with self.subTest(sid=sid):
                src = self.transcript("personal", sid=sid if "/" not in sid else "abc")
                self.run_hook(self.payload(src, sid), **self.personal_env())
        self.assertEqual(list((self.store / "harrison" / "projects").iterdir()), [])

    def test_skips_path_outside_projects(self):
        other = self.store / "personal" / "other" / f"{SID}.jsonl"
        other.parent.mkdir(parents=True)
        other.write_text("{}\n")
        self.run_hook(self.payload(other), **self.personal_env())
        wrong_name = self.transcript("personal", sid=SID2)
        self.run_hook(self.payload(wrong_name, SID), **self.personal_env())
        real = self.tmp / "elsewhere.jsonl"
        real.write_text("{}\n")
        link = self.store / "personal" / "projects" / FOLDER / f"{SID}.jsonl"
        link.parent.mkdir(parents=True, exist_ok=True)
        link.symlink_to(real)
        self.run_hook(self.payload(link), **self.personal_env())
        self.assertEqual(list((self.store / "harrison" / "projects").iterdir()), [])

    def test_bad_stdin(self):
        for stdin in ("", "not json", "[]", json.dumps({"session_id": 5})):
            with self.subTest(stdin=stdin):
                self.run_hook(stdin, **self.personal_env())
        self.assertEqual(self.log_lines(), [])

    def test_creates_missing_folder_0700(self):
        src = self.transcript("personal")
        self.run_hook(self.payload(src), **self.personal_env())
        st = os.lstat(self.target().parent)
        self.assertTrue(stat.S_ISDIR(st.st_mode))
        self.assertEqual(st.st_mode & 0o777, 0o700)

    def test_symlink_in_folder_place_skips(self):
        src = self.transcript("personal")
        aside = self.tmp / "aside"
        aside.mkdir()
        (self.store / "harrison" / "projects" / FOLDER).symlink_to(aside)
        self.run_hook(self.payload(src), **self.personal_env())
        self.assertEqual(list(aside.iterdir()), [])
        self.assertEqual(len(self.log_lines("skip-folder")), 1)

    def test_conflict_left_alone(self):
        src = self.transcript("personal")
        tgt = self.target()
        tgt.parent.mkdir(parents=True)
        tgt.write_text("different\n")
        self.run_hook(self.payload(src), **self.personal_env())
        self.assertEqual(tgt.read_text(), "different\n")
        self.assertFalse(os.path.samefile(tgt, src))
        self.assertEqual(len(self.log_lines("conflict")), 1)

    def test_repeated_problem_logged_once_until_it_changes(self):
        src = self.transcript("personal")
        tgt = self.target()
        tgt.parent.mkdir(parents=True)
        tgt.write_text("different\n")
        for _ in range(3):                   # every turn of the chat meets the same conflict
            self.run_hook(self.payload(src), **self.personal_env())
        self.assertEqual(len(self.log_lines("conflict")), 1)
        tgt.unlink()                         # cleared: the next turn links
        self.run_hook(self.payload(src), **self.personal_env())
        tgt.unlink()
        tgt.write_text("different again\n")  # a new conflict after the link is a change too
        self.run_hook(self.payload(src), **self.personal_env())
        self.run_hook(self.payload(src), **self.personal_env())
        self.assertEqual([l.split(" ")[1] for l in self.log_lines()],
                         ["conflict", "linked", "conflict"])

    def test_bad_byte_in_log_keeps_dedupe(self):
        self.log.parent.mkdir(parents=True)
        self.log.write_bytes(b"2026-01-01T00:00:00+0000 linked account=x session=\xff folder=y\n")
        src = self.transcript("personal")
        tgt = self.target()
        tgt.parent.mkdir(parents=True)
        tgt.write_text("different\n")
        for _ in range(3):
            self.run_hook(self.payload(src), **self.personal_env())
        self.assertEqual(self.log.read_bytes().count(b" conflict "), 1)

    def test_same_problem_in_another_chat_still_logged(self):
        for sid in (SID, SID2):
            src = self.transcript("personal", sid=sid)
            tgt = self.target(sid=sid)
            tgt.parent.mkdir(parents=True, exist_ok=True)
            tgt.write_text("different\n")
            self.run_hook(self.payload(src, sid=sid), **self.personal_env())
        self.assertEqual(len(self.log_lines("conflict")), 2)

    def test_every_new_link_logged(self):
        src = self.transcript("personal")
        self.run_hook(self.payload(src), **self.personal_env())
        self.target().unlink()               # the harrison copy went away: linking again is news
        self.run_hook(self.payload(src), **self.personal_env())
        self.assertEqual(len(self.log_lines("linked")), 2)

    def test_symlink_at_target_is_conflict(self):
        # Orca's lstat test rejects a symlinked file, so it doesn't count as linked.
        src = self.transcript("personal")
        tgt = self.target()
        tgt.parent.mkdir(parents=True)
        tgt.symlink_to(src)
        self.run_hook(self.payload(src), **self.personal_env())
        self.assertTrue(tgt.is_symlink())
        self.assertEqual(len(self.log_lines("conflict")), 1)

    def test_default_file_variants(self):
        src = self.transcript("personal")
        (self.store / ".default").write_text("harrison  \n")
        self.run_hook(self.payload(src), **self.personal_env())
        self.assertTrue(os.path.samefile(self.target(), src))

        src2 = self.transcript("personal", sid=SID2)
        (self.store / ".default").unlink()
        self.run_hook(self.payload(src2, SID2), **self.personal_env())
        (self.store / ".default").write_text("../evil\n")
        (self.store.parent / "evil" / "projects").mkdir(parents=True)
        self.run_hook(self.payload(src2, SID2), **self.personal_env())
        self.assertEqual(self.all_named(SID2), [src2])


class Check(HistoryLinkCase):
    """`check` against a small copy of Orca's session DB."""
    A, B, C, D, E = (f"{c * 8}-0000-4000-8000-000000000000" for c in "abcde")

    def setUp(self):
        super().setUp()
        self.db = self.home / "Library/Application Support/orca/agent-session-domain.db"
        self.db.parent.mkdir(parents=True)
        con = sqlite3.connect(self.db)
        con.execute("create table agent_session_records "
                    "(session_id text primary key, adopted_native_id text, record_json text)")
        chain = lambda sid: json.dumps({"providerHandleChain": [{"handle": {"sessionId": sid}}]})
        con.executemany("insert into agent_session_records values (?, ?, ?)", [
            ("orca-a", self.A, "{}"),
            ("orca-b", None, chain(self.B)),
            ("orca-c", self.C, "{}"),
            ("orca-d", self.D, "{}"),
            ("orca-e", self.E, chain(self.E)),
            ("orca-f", None, chain("codex-1")),
            ("orca-g", None, "{}"),
        ])
        con.commit()
        con.close()
        self.a = self.transcript("personal", sid=self.A)
        self.b = self.transcript("personal", sid=self.B)
        self.target().parent.mkdir(mode=0o700)
        os.link(self.b, self.target(sid=self.B))
        self.c = self.transcript("harrison", folder="-Users-x-work", sid=self.C)
        self.e = self.transcript("personal", sid=self.E)
        self.target(sid=self.E).write_text("different\n")

    def run_check(self, *args):
        return subprocess.run(["python3", "-I", str(BIN), "check", *args], text=True,
                              capture_output=True, env=self.base_env(), timeout=30)

    def line_for(self, out, sid):
        lines = [l for l in out.splitlines() if sid in l]
        self.assertEqual(len(lines), 1, out)
        return lines[0]

    def test_reports_each_status(self):
        before = self.db.read_bytes()
        p = self.run_check()
        self.assertEqual(p.returncode, 0, p.stderr)
        for sid, status in ((self.A, "needs link"), (self.B, "linked"), (self.C, "default only"),
                            (self.D, "not found"), (self.E, "conflict")):
            self.assertTrue(self.line_for(p.stdout, sid).startswith(status), p.stdout)
        self.assertNotIn("codex-1", p.stdout)
        self.assertEqual(p.stdout.splitlines()[-1],
                         "summary: 1 linked, 1 needs link, 1 conflict, 1 default only, 1 not found")
        self.assertEqual(self.db.read_bytes(), before)

    def test_only_claude_chats_listed(self):
        F, G, H, K = (f"{c * 8}-0000-4000-8000-000000000000" for c in "f987")   # hex: valid ids
        con = sqlite3.connect(self.db)
        con.executemany("insert into agent_session_records values (?, ?, ?)", [
            ("orca-h", F, json.dumps({"provider": "codex"})),
            ("orca-i", None, json.dumps({"provider": "devin", "providerHandleChain":
                                         [{"handle": {"sessionId": G}}]})),
            ("orca-j", None, json.dumps({"provider": "claude", "providerHandleChain":
                                         [{"handle": {"sessionId": H}}]})),
            ("orca-k", K, json.dumps({"provider": None})),     # no agent named: kept
        ])
        con.commit()
        con.close()
        p = self.run_check()
        self.assertEqual(p.returncode, 0, p.stderr)
        self.assertNotIn(F, p.stdout)
        self.assertNotIn(G, p.stdout)
        self.assertTrue(self.line_for(p.stdout, H).startswith("not found"), p.stdout)
        self.assertTrue(self.line_for(p.stdout, K).startswith("not found"), p.stdout)
        self.assertEqual(p.stdout.splitlines()[-1],
                         "summary: 1 linked, 1 needs link, 1 conflict, 1 default only, 3 not found")

    def test_apply_links_only_needs_link(self):
        p = self.run_check("--apply")
        self.assertEqual(p.returncode, 0, p.stderr)
        self.assertTrue(os.path.samefile(self.target(sid=self.A), self.a))
        self.assertEqual(self.target(sid=self.E).read_text(), "different\n")
        self.assertTrue(self.line_for(self.run_check().stdout, self.A).startswith("linked"))
        self.assertEqual(len(self.log_lines("linked")), 1)

    def test_remove_links_removes_twins_only(self):
        self.run_check("--apply")
        p = self.run_check("--remove-links")
        self.assertEqual(p.returncode, 0, p.stderr)
        self.assertFalse(self.target(sid=self.A).exists())
        self.assertFalse(self.target(sid=self.B).exists())
        self.assertTrue(self.c.exists())
        self.assertEqual(self.target(sid=self.E).read_text(), "different\n")
        self.assertEqual(self.a.stat().st_nlink, 1)
        self.assertEqual(self.b.stat().st_nlink, 1)
        self.assertEqual(len(self.log_lines("unlinked")), 2)

    def test_missing_db_errors(self):
        self.db.unlink()
        p = self.run_check()
        self.assertEqual(p.returncode, 2)
        self.assertIn("Orca session DB not found", p.stderr)

    def test_changed_layout_errors(self):
        con = sqlite3.connect(self.db)
        con.execute("drop table agent_session_records")
        con.commit()
        con.close()
        p = self.run_check()
        self.assertEqual(p.returncode, 2)
        self.assertIn("layout not recognised", p.stderr)

    def test_apply_with_remove_rejected(self):
        p = self.run_check("--apply", "--remove-links")
        self.assertEqual(p.returncode, 2)
        self.assertIn("not allowed with", p.stderr)
        self.assertTrue(self.target(sid=self.B).exists())


class Installer(HistoryLinkCase):
    """scripts/install.sh into the fake HOME: the Stop hook entry in each target account."""
    TIDE = {"type": "command", "command": "tide hook"}

    def setUp(self):
        super().setUp()
        (self.store / "personal2" / "projects").mkdir(parents=True)
        (self.store / "personal2" / "settings.json").write_text("{}\n")
        self.want = {"type": "command",
                     "command": f"python3 -I {self.home}/.local/share/claude-router/bin/"
                                "claude-history-link hook",
                     "timeout": 10, "async": True}

    def install(self, *args, ok=True, **env):
        p = subprocess.run(["bash", str(HERE / "scripts/install.sh"), *args], text=True,
                           capture_output=True, env={**self.base_env(), **env}, timeout=60)
        if ok:
            self.assertEqual(p.returncode, 0, p.stdout + p.stderr)
        return p

    def settings(self, acct):
        return self.store / acct / "settings.json"

    def write_personal(self, text):
        # terradev mirrors personal, so in real use the two start in parity.
        self.settings("personal").write_text(text)
        self.settings("terradev").write_text(text)

    def doc(self, acct):
        return json.loads(self.settings(acct).read_text())

    def entries(self, acct):
        stop = self.doc(acct).get("hooks", {}).get("Stop", [])
        return [h for g in stop for h in g.get("hooks", [])
                if "claude-history-link" in h.get("command", "")]

    def snapshot(self):
        return {p: p.read_bytes() for p in sorted(self.store.rglob("settings.json*"))}

    def test_installs_linker_bin(self):
        self.install()
        installed = self.home / ".local/share/claude-router/bin/claude-history-link"
        self.assertEqual(installed.stat().st_mode & 0o777, 0o755)
        self.assertEqual(installed.read_bytes(), BIN.read_bytes())

    def test_adds_entry_once_to_each_target(self):
        out = self.install().stdout
        self.assertEqual(self.entries("personal"), [self.want])
        self.assertEqual(self.entries("personal2"), [self.want])
        self.assertEqual(self.settings("harrison").read_text(), "{}\n")
        self.assertEqual(self.settings("minimal").read_text(), "{}\n")
        self.assertIn("personal: hook added", out)
        self.assertIn("personal2: hook added", out)

    def test_rerun_changes_nothing(self):
        self.install()
        before = self.snapshot()
        out = self.install().stdout
        self.assertEqual(self.snapshot(), before)
        self.assertIn("personal: hook current", out)

    def test_keeps_other_hooks_and_keys(self):
        doc = {"cleanupPeriodDays": 3650,
               "hooks": {"PreToolUse": [{"matcher": "Bash", "hooks": [{"type": "command",
                                                                       "command": "guard"}]}],
                         "Stop": [{"hooks": [self.TIDE]}]},
               "model": "opus"}
        self.write_personal(json.dumps(doc, indent=2) + "\n")
        self.install()
        after = self.doc("personal")
        self.assertEqual(list(after), ["cleanupPeriodDays", "hooks", "model"])
        self.assertEqual(after["hooks"]["PreToolUse"], doc["hooks"]["PreToolUse"])
        self.assertEqual(after["hooks"]["Stop"], [{"hooks": [self.TIDE]}, {"hooks": [self.want]}])
        self.assertEqual(after["model"], "opus")

    def test_updates_stale_entry_and_collapses_duplicates(self):
        old = {"type": "command", "command": "python3 /old/claude-history-link hook"}
        dup = {"type": "command", "command": "/x/claude-history-link hook"}
        self.write_personal(json.dumps(
            {"hooks": {"Stop": [{"hooks": [old, self.TIDE]}, {"hooks": [dup]}]}}))
        out = self.install().stdout
        self.assertEqual(self.doc("personal")["hooks"]["Stop"], [{"hooks": [self.want, self.TIDE]}])
        self.assertIn("personal: hook updated", out)

    def test_backup_written(self):
        before = self.settings("personal").read_bytes()
        self.install()
        backups = list((self.store / "personal").glob("settings.json.bak-*"))
        self.assertEqual(len(backups), 1)
        self.assertEqual(backups[0].read_bytes(), before)

    def test_settings_swapped_in_whole(self):
        path = self.settings("personal2")
        path.chmod(0o640)
        inode = path.stat().st_ino
        self.install()
        self.assertNotEqual(path.stat().st_ino, inode)       # a new file, not rewritten in place
        self.assertEqual(path.stat().st_mode & 0o777, 0o640)
        self.assertEqual(self.entries("personal2"), [self.want])
        self.assertEqual(sorted(p.name for p in path.parent.iterdir()
                                if not p.name.startswith("settings.json.bak-")),
                         ["projects", "settings.json"])      # no temp file left behind

    def test_symlinked_settings_stays_symlink(self):
        real = self.tmp / "shared" / "settings.json"
        real.parent.mkdir()
        real.write_text("{}\n")
        path = self.settings("personal2")
        path.unlink()
        path.symlink_to(real)
        self.install()
        self.assertTrue(path.is_symlink())
        self.assertEqual(os.readlink(path), str(real))
        self.assertEqual(self.entries("personal2"), [self.want])
        self.assertEqual(sorted(p.name for p in real.parent.iterdir()), ["settings.json"])

    def test_hard_linked_settings_left_alone(self):
        path = self.settings("personal2")
        os.link(path, self.tmp / "twin.json")    # swapping in a new file would split the two
        p = self.install(ok=False)
        self.assertNotEqual(p.returncode, 0)
        self.assertEqual(path.read_text(), "{}\n")
        self.assertEqual(path.stat().st_nlink, 2)
        self.assertIn("personal2: error", p.stdout)
        self.assertIn("hard link", p.stdout)
        self.assertEqual(self.entries("personal"), [self.want])

    def test_failed_write_leaves_settings_unchanged(self):
        # The real file sits in a folder that can't be written, so no temp file can go beside it.
        locked = self.tmp / "locked"
        locked.mkdir()
        real = locked / "settings.json"
        real.write_text("{}\n")
        path = self.settings("personal2")
        path.unlink()
        path.symlink_to(real)
        locked.chmod(0o555)
        try:
            p = self.install(ok=False)
        finally:
            locked.chmod(0o755)
        self.assertNotEqual(p.returncode, 0)
        self.assertEqual(real.read_text(), "{}\n")
        self.assertIn("personal2: error", p.stdout)
        self.assertEqual(self.entries("personal"), [self.want])

    def test_unwritable_content_reported_and_run_goes_on(self):
        # Valid JSON that can't be written back as UTF-8 (a lone surrogate) fails mid-write.
        bad = '{"x": "\\ud800"}\n'
        path = self.settings("personal2")
        path.write_text(bad)
        p = self.install(ok=False)
        self.assertNotEqual(p.returncode, 0)
        self.assertEqual(path.read_text(), bad)
        self.assertIn("personal2: error", p.stdout)
        self.assertNotIn("Traceback", p.stderr)
        self.assertIn("terradev: via mirror of personal", p.stdout)   # later steps still ran
        self.assertEqual(sorted(q.name for q in path.parent.iterdir()
                                if not q.name.startswith("settings.json.bak-")),
                         ["projects", "settings.json"])               # temp file cleaned up

    def test_invalid_json_untouched(self):
        self.settings("personal2").write_text("{not json")
        p = self.install(ok=False)
        self.assertNotEqual(p.returncode, 0)
        self.assertEqual(self.settings("personal2").read_text(), "{not json")
        self.assertIn("personal2: error", p.stdout)
        self.assertEqual(self.entries("personal"), [self.want])

    def test_mirror_synced_from_source(self):
        out = self.install().stdout
        self.assertEqual(self.entries("terradev"), [self.want])
        self.assertIn("terradev: via mirror of personal", out)

    def test_mirror_never_edited_directly(self):
        p = self.install(ok=False, CLAUDE_ACS_MIRROR_SCRIPT=str(self.tmp / "nonexistent.py"))
        self.assertNotEqual(p.returncode, 0)
        self.assertEqual(self.settings("terradev").read_text(), "{}\n")
        self.assertIn("run: claude-acs mirror terradev", p.stdout)

    def test_mirror_not_synced_when_it_would_change_more(self):
        # A sync would also move terradev's own memory folder into personal: don't, say so.
        mem = self.store / "terradev" / "projects" / "-x" / "memory"
        mem.mkdir(parents=True)
        (mem / "MEMORY.md").write_text("- fact\n")
        p = self.install(ok=False)
        self.assertNotEqual(p.returncode, 0)
        self.assertEqual(self.settings("terradev").read_text(), "{}\n")
        self.assertTrue(mem.is_dir() and not mem.is_symlink())
        self.assertFalse((self.store / "personal" / "projects" / "-x").exists())
        self.assertIn("terradev: not synced", p.stdout)
        self.assertIn("adopt terradev projects/-x/memory into personal", p.stdout)
        self.assertIn("run: claude-acs mirror terradev", p.stdout)
        self.assertEqual(self.entries("personal"), [self.want])

    def test_mirror_conflicts_do_not_block_sync(self):
        # A memory folder that is real on both accounts is left alone by a sync: report it,
        # but sync the hook.
        both = [self.store / a / "projects" / "-y" / "memory" for a in ("personal", "terradev")]
        for mem in both:
            mem.mkdir(parents=True)
            (mem / "MEMORY.md").write_text(f"- {mem.parts[-4]}\n")
        out = self.install().stdout
        self.assertEqual(self.entries("terradev"), [self.want])
        self.assertIn("projects/-y/memory is a real dir on both accounts", out)
        for mem in both:
            self.assertTrue(mem.is_dir() and not mem.is_symlink())

    def test_mirror_not_synced_when_settings_differ_besides_hook(self):
        self.settings("terradev").write_text('{\n  "theme": "dark"\n}\n')
        p = self.install(ok=False)
        self.assertNotEqual(p.returncode, 0)
        self.assertEqual(self.settings("terradev").read_text(), '{\n  "theme": "dark"\n}\n')
        self.assertIn("terradev: not synced", p.stdout)
        self.assertIn("settings.json keys besides the hook: theme", p.stdout)

    def test_failing_mirror_sync_reported(self):
        broken = self.tmp / "broken_mirror.py"
        broken.write_text("import sys\nprint('boom')\nsys.exit(1)\n")
        p = self.install(ok=False, CLAUDE_ACS_MIRROR_SCRIPT=str(broken))
        self.assertNotEqual(p.returncode, 0)
        self.assertIn("terradev: error: mirror sync failed (boom); run: claude-acs mirror terradev",
                      p.stdout)
        self.assertEqual(self.settings("terradev").read_text(), "{}\n")

    def test_undo_removes_only_this_entry(self):
        self.write_personal(json.dumps({"hooks": {"Stop": [{"hooks": [self.TIDE]}]}}))
        self.install()
        out = self.install("--remove-history-link").stdout
        for acct in ("personal", "personal2", "terradev"):
            self.assertEqual(self.entries(acct), [], acct)
        self.assertEqual(self.doc("personal")["hooks"]["Stop"], [{"hooks": [self.TIDE]}])
        self.assertEqual(self.doc("terradev")["hooks"]["Stop"], [{"hooks": [self.TIDE]}])
        self.assertNotIn("Stop", self.doc("personal2")["hooks"])
        self.assertIn("personal: hook removed", out)
        self.assertNotIn("installed:", out)          # undo touches only settings


if __name__ == "__main__":
    unittest.main()
