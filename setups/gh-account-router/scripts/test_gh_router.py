#!/usr/bin/env python3
"""gh-router tests: fake HOME, fake rules, fake `gh`; nothing live is touched.

The fake gh answers `auth token --user X` with "tok-X" (or fails for logins in
FAKE_LOGGED_OUT) and otherwise reports, as JSON, the args, GH_TOKEN and stdin it got.
Stdlib unittest + zsh + git.
Run: python3 setups/gh-account-router/scripts/test_gh_router.py
"""
import json
import os
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path

HERE = Path(__file__).resolve().parent.parent          # setups/gh-account-router
ROUTER = HERE / "bin" / "gh"

FAKE_GH = r"""#!/bin/sh
if [ "$1" = auth ] && [ "$2" = token ]; then
  user=""
  while [ $# -gt 0 ]; do [ "$1" = --user ] && user="$2"; shift; done
  case " $FAKE_LOGGED_OUT " in *" $user "*) exit 1 ;; esac
  [ -n "$GH_TOKEN" ] && { echo "token lookup saw GH_TOKEN" >&2; exit 3; }
  printf 'tok-%s\n' "$user"
  exit 0
fi
python3 -I -c '
import json, os, sys
stdin = sys.stdin.read() if os.environ.get("FAKE_STDIN") else None
print(json.dumps({"args": sys.argv[1:], "GH_TOKEN": os.environ.get("GH_TOKEN"), "stdin": stdin}))
' "$@"
exit "${FAKE_EXIT:-0}"
"""

RULES = """\
# test rules
alan-soewargo-hai   harrison-ai  annaliseai
Alancs92            Alancs92     # personal
ghost               ghost-org
wild                wild-*
"""

WORK, PERSONAL = "tok-alan-soewargo-hai", "tok-Alancs92"


class GhRouterTest(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="gh-router-test-"))
        self.home = self.tmp / "home"
        (self.home / ".config/gh-router").mkdir(parents=True)
        (self.home / ".config/gh-router/rules").write_text(RULES)
        self.bin = self.tmp / "bin"          # router links, first on PATH (like ~/.local/bin)
        self.fake = self.tmp / "fakebin"     # the "real" gh
        self.bin.mkdir()
        self.fake.mkdir()
        (self.bin / "gh").symlink_to(ROUTER)
        (self.bin / "gh-route").symlink_to(ROUTER)
        fake = self.fake / "gh"
        fake.write_text(FAKE_GH)
        fake.chmod(0o755)
        self.plain = self.tmp / "plain"
        self.plain.mkdir()

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def repo(self, name, remote):
        d = self.tmp / name
        d.mkdir()
        subprocess.run(["git", "init", "-q", str(d)], check=True, env=self.env())
        if remote:
            subprocess.run(["git", "-C", str(d), "remote", "add", "origin", remote], check=True, env=self.env())
        return d

    def env(self, **extra):
        e = {
            "HOME": str(self.home),
            "PATH": f"{self.bin}:{self.fake}:/usr/bin:/bin",
            "GIT_CONFIG_NOSYSTEM": "1",
            "LANG": "C",
            "GH_ROUTER_FALLBACK": "",   # never reach the real gh in /opt/homebrew/bin
        }
        e.update({k: v for k, v in extra.items() if v is not None})
        return e

    def run_gh(self, *args, cwd=None, name="gh", stdin=None, **extra):
        p = subprocess.run([str(self.bin / name), *args], cwd=str(cwd or self.plain),
                           env=self.env(**extra), input=stdin, capture_output=True, text=True)
        return p

    def gh(self, *args, **kw):
        p = self.run_gh(*args, **kw)
        self.assertEqual(p.returncode, int(kw.get("FAKE_EXIT", 0) or 0), p.stderr)
        return json.loads(p.stdout)

    def log(self):
        f = self.home / ".local/state/gh-router/log"
        return f.read_text() if f.exists() else ""

    # --- picking the account from the folder ---------------------------------------------

    def test_cwd_https_work_remote(self):
        d = self.repo("kronos", "https://github.com/harrison-ai/kronos.git")
        self.assertEqual(self.gh("pr", "list", cwd=d)["GH_TOKEN"], WORK)

    def test_cwd_ssh_alias_personal_remote(self):
        d = self.repo("prayer", "git@github-personal:Alancs92/personal-prayer.git")
        self.assertEqual(self.gh("pr", "list", cwd=d)["GH_TOKEN"], PERSONAL)

    def test_cwd_ssh_url_remote_and_subfolder(self):
        d = self.repo("orch", "ssh://git@github.com/annaliseai/orchestrator.git")
        sub = d / "src" / "deep"
        sub.mkdir(parents=True)
        self.assertEqual(self.gh("pr", "status", cwd=sub)["GH_TOKEN"], WORK)

    def test_owner_match_is_case_insensitive(self):
        d = self.repo("k2", "https://github.com/Harrison-AI/kronos")
        self.assertEqual(self.gh("pr", "list", cwd=d)["GH_TOKEN"], WORK)

    def test_glob_rule(self):
        d = self.repo("w", "https://github.com/wild-west/x.git")
        self.assertEqual(self.gh("pr", "list", cwd=d)["GH_TOKEN"], "tok-wild")

    # --- picking the account from the arguments (beats the folder) ------------------------

    def test_repo_flag_beats_cwd(self):
        d = self.repo("p", "git@github-personal:Alancs92/palette.git")
        self.assertEqual(self.gh("pr", "list", "-R", "annaliseai/orchestrator", cwd=d)["GH_TOKEN"], WORK)
        self.assertEqual(self.gh("pr", "list", "--repo=harrison-ai/kronos", cwd=d)["GH_TOKEN"], WORK)
        self.assertEqual(self.gh("pr", "list", "-Rharrison-ai/kronos", cwd=d)["GH_TOKEN"], WORK)

    def test_repo_flag_with_host(self):
        d = self.repo("k", "https://github.com/harrison-ai/kronos.git")
        self.assertEqual(self.gh("issue", "list", "--repo", "github.com/Alancs92/palette", cwd=d)["GH_TOKEN"], PERSONAL)

    def test_api_repos_path(self):
        self.assertEqual(self.gh("api", "repos/harrison-ai/kronos/pulls")["GH_TOKEN"], WORK)
        self.assertEqual(self.gh("api", "/repos/Alancs92/palette")["GH_TOKEN"], PERSONAL)
        self.assertEqual(self.gh("api", "orgs/annaliseai/teams")["GH_TOKEN"], WORK)

    def test_api_placeholder_path_uses_cwd(self):
        d = self.repo("k", "https://github.com/harrison-ai/kronos.git")
        self.assertEqual(self.gh("api", "repos/{owner}/{repo}/pulls", cwd=d)["GH_TOKEN"], WORK)

    def test_api_owner_field(self):
        self.assertEqual(self.gh("api", "graphql", "-F", "owner=Alancs92", "-f", "query=q")["GH_TOKEN"], PERSONAL)

    def test_graphql_query_text(self):
        q = 'query=query { repository(owner: "harrison-ai", name: "kronos") { id } }'
        self.assertEqual(self.gh("api", "graphql", "-f", q)["GH_TOKEN"], WORK)

    def test_search_qualifier(self):
        self.assertEqual(self.gh("api", "search/issues", "-f", "q=repo:annaliseai/orchestrator is:pr")["GH_TOKEN"], WORK)

    def test_owner_flag(self):
        self.assertEqual(self.gh("project", "list", "--owner", "harrison-ai")["GH_TOKEN"], WORK)
        self.assertEqual(self.gh("search", "prs", "--owner=Alancs92")["GH_TOKEN"], PERSONAL)

    def test_url_argument(self):
        url = "https://github.com/harrison-ai/kronos/pull/12"
        self.assertEqual(self.gh("pr", "view", url)["GH_TOKEN"], WORK)                     # no repo folder
        self.assertEqual(self.gh("pr", "view", url, cwd=self.work())["GH_TOKEN"], WORK)    # folder agrees
        self.assertIsNone(self.gh("pr", "view", url, cwd=self.personal())["GH_TOKEN"])    # folder disagrees

    def test_url_inside_free_text_does_not_route(self):
        d = self.repo("p", "git@github-personal:Alancs92/palette.git")
        out = self.gh("pr", "create", "--body", "see https://github.com/harrison-ai/kronos/pull/1", cwd=d)
        self.assertEqual(out["GH_TOKEN"], PERSONAL)

    # --- left alone ----------------------------------------------------------------------

    def test_unknown_owner_left_alone(self):
        d = self.repo("b", "https://github.com/bitcollective/praying-people.git")
        self.assertIsNone(self.gh("pr", "list", cwd=d)["GH_TOKEN"])
        self.assertIn("folder:no-rule", self.log())

    def test_no_repo_no_hint_left_alone(self):
        self.assertIsNone(self.gh("pr", "list")["GH_TOKEN"])
        self.assertIn("no-owner", self.log())

    def test_mixed_accounts_left_alone(self):
        out = self.gh("api", "graphql", "-F", "owner=harrison-ai", "-F", "org=Alancs92")
        self.assertIsNone(out["GH_TOKEN"])
        self.assertIn("mixed-accounts", self.log())

    def test_known_plus_unknown_owner_left_alone(self):
        out = self.gh("api", "graphql", "-F", "owner=harrison-ai", "-F", "org=cli")
        self.assertIsNone(out["GH_TOKEN"])
        out = self.gh("pr", "create", "-b", "https://github.com/cli/cli", cwd=self.personal())
        self.assertIsNone(out["GH_TOKEN"])

    def test_explicit_token_wins(self):
        d = self.repo("k", "https://github.com/harrison-ai/kronos.git")
        self.assertEqual(self.gh("pr", "list", cwd=d, GH_TOKEN="mine")["GH_TOKEN"], "mine")
        out = self.gh("pr", "list", cwd=d, GITHUB_TOKEN="theirs")
        self.assertIsNone(out["GH_TOKEN"])

    def test_auth_commands_left_alone(self):
        d = self.repo("k", "https://github.com/harrison-ai/kronos.git")
        self.assertIsNone(self.gh("auth", "status", cwd=d)["GH_TOKEN"])
        self.assertIsNone(self.gh("config", "get", "git_protocol", cwd=d)["GH_TOKEN"])

    def test_disable(self):
        d = self.repo("k", "https://github.com/harrison-ai/kronos.git")
        self.assertIsNone(self.gh("pr", "list", cwd=d, GH_ROUTER_DISABLE="1")["GH_TOKEN"])

    def test_other_host_left_alone(self):
        d = self.repo("k", "https://github.com/harrison-ai/kronos.git")
        self.assertIsNone(self.gh("pr", "list", cwd=d, GH_HOST="ghe.example.com")["GH_TOKEN"])

    def test_logged_out_account_falls_back(self):
        d = self.repo("g", "https://github.com/ghost-org/x.git")
        self.assertIsNone(self.gh("pr", "list", cwd=d, FAKE_LOGGED_OUT="ghost")["GH_TOKEN"])
        self.assertIn("no-token", self.log())

    def test_missing_rules_file_left_alone(self):
        (self.home / ".config/gh-router/rules").unlink()
        d = self.repo("k", "https://github.com/harrison-ai/kronos.git")
        self.assertIsNone(self.gh("pr", "list", cwd=d)["GH_TOKEN"])

    # --- plumbing ------------------------------------------------------------------------

    def test_args_exit_code_and_stdin_pass_through(self):
        d = self.repo("k", "https://github.com/harrison-ai/kronos.git")
        args = ["api", "--input", "-", "repos/{owner}/{repo}/issues", "-f", "title=a b  c", ""]
        p = self.run_gh(*args, cwd=d, stdin='{"x": 1}', FAKE_STDIN="1", FAKE_EXIT="4")
        self.assertEqual(p.returncode, 4)
        out = json.loads(p.stdout)
        self.assertEqual(out["args"], args)
        self.assertEqual(out["stdin"], '{"x": 1}')
        self.assertIsNone(out["GH_TOKEN"])            # --input: the body may name another target
        args = ["issue", "comment", "5", "--body-file", "-", "", "a  b"]
        p = self.run_gh(*args, cwd=d, stdin="hello\n", FAKE_STDIN="1", FAKE_EXIT="3")
        self.assertEqual(p.returncode, 3)
        out = json.loads(p.stdout)
        self.assertEqual((out["args"], out["stdin"], out["GH_TOKEN"]), (args, "hello\n", WORK))

    def test_finds_real_gh_past_itself(self):
        # a second router link later on PATH must be skipped too
        extra = self.tmp / "bin2"
        extra.mkdir()
        (extra / "gh").symlink_to(ROUTER)
        p = subprocess.run([str(self.bin / "gh"), "pr", "list"], cwd=str(self.plain), capture_output=True, text=True,
                           env=self.env(PATH=f"{self.bin}:{extra}:{self.fake}:/usr/bin:/bin"))
        self.assertEqual(p.returncode, 0, p.stderr)
        self.assertIn('"args"', p.stdout)

    def test_no_real_gh(self):
        p = subprocess.run([str(self.bin / "gh"), "pr", "list"], cwd=str(self.plain), capture_output=True, text=True,
                           env=self.env(PATH=f"{self.bin}:/usr/bin:/bin"))
        self.assertEqual(p.returncode, 127)
        self.assertIn("no real gh", p.stderr)

    def test_token_never_logged_or_printed(self):
        d = self.repo("k", "https://github.com/harrison-ai/kronos.git")
        p = self.run_gh("pr", "list", cwd=d, GH_ROUTER_VERBOSE="1")
        self.assertNotIn("tok-", p.stderr)
        log = self.log()
        self.assertIn("account=alan-soewargo-hai", log)
        self.assertNotIn("tok-", log)

    def test_log_keeps_only_subcommand_words(self):
        d = self.repo("k", "https://github.com/harrison-ai/kronos.git")
        self.gh("issue", "create", "--title", "SECRET-TITLE", cwd=d)
        self.gh("secret", "set", "NAME", "--body", "s3cr3t", cwd=d)
        log = self.log()
        self.assertIn("\tissue create\t", log)
        self.assertNotIn("SECRET-TITLE", log)
        self.assertNotIn("s3cr3t", log)
        self.assertNotIn("NAME", log)

    # --- git credential helper -----------------------------------------------------------

    def test_git_credential_by_path(self):
        req = "protocol=https\nhost=github.com\npath=harrison-ai/kronos.git\n\n"
        out = self.gh("auth", "git-credential", "get", stdin=req, FAKE_STDIN="1")
        self.assertEqual(out["GH_TOKEN"], WORK)
        self.assertEqual(out["stdin"], req)

    def test_git_credential_by_cwd(self):
        d = self.repo("p", "https://github.com/Alancs92/palette.git")
        req = "protocol=https\nhost=github.com\n\n"
        out = self.gh("auth", "git-credential", "get", cwd=d, stdin=req, FAKE_STDIN="1")
        self.assertIsNone(out["GH_TOKEN"])            # no path=: git may push to any remote
        self.assertEqual(out["stdin"], req)

    def test_git_credential_other_host(self):
        d = self.repo("k", "https://github.com/harrison-ai/kronos.git")
        req = "protocol=https\nhost=gist.github.com\n\n"
        out = self.gh("auth", "git-credential", "get", cwd=d, stdin=req, FAKE_STDIN="1")
        self.assertIsNone(out["GH_TOKEN"])

    # --- review round 1: free text never picks the account ------------------------------

    def personal(self):
        d = self.tmp / "pal"
        return d if d.exists() else self.repo("pal", "git@github-personal:Alancs92/palette.git")

    def work(self):
        d = self.tmp / "kro"
        return d if d.exists() else self.repo("kro", "https://github.com/harrison-ai/kronos.git")

    def test_free_text_values_never_route(self):
        d = self.personal()
        # a body that IS a work URL, in a personal folder: the two disagree, so left alone
        out = self.gh("pr", "comment", "5", "--body", "https://github.com/harrison-ai/kronos/pull/12", cwd=d)
        self.assertIsNone(out["GH_TOKEN"])
        cases = [
            ("issue", "create", "--title", "org=annaliseai"),
            ("issue", "create", "--title", "orgs/annaliseai/teams cleanup"),
            ("release", "create", "v1", "--notes", "owner=harrison-ai"),
            ("api", "repos/{owner}/{repo}/issues", "-f", "body=https://github.com/harrison-ai/x", "-f", "title=org=annaliseai"),
        ]
        for args in cases:
            with self.subTest(args=args):
                self.assertEqual(self.gh(*args, cwd=d)["GH_TOKEN"], PERSONAL)

    def test_positional_url_after_flags_routes(self):
        d = self.personal()
        out = self.gh("pr", "comment", "--body", "hi", "https://github.com/harrison-ai/kronos/pull/1", cwd=d)
        self.assertIsNone(out["GH_TOKEN"])     # URL and folder disagree: left alone

    # --- review round 1: positional and user-scoped commands ----------------------------

    def test_repo_positional(self):
        p, w = self.personal(), self.work()
        self.assertEqual(self.gh("repo", "clone", "harrison-ai/kronos", cwd=p)["GH_TOKEN"], WORK)
        self.assertIsNone(self.gh("repo", "view", "https://github.com/Alancs92/palette", cwd=w)["GH_TOKEN"])
        self.assertEqual(self.gh("repo", "view", "https://github.com/Alancs92/palette")["GH_TOKEN"], PERSONAL)
        self.assertEqual(self.gh("repo", "list", "Alancs92", cwd=w)["GH_TOKEN"], PERSONAL)
        self.assertEqual(self.gh("repo", "create", "harrison-ai/new", "--private", cwd=p)["GH_TOKEN"], WORK)
        self.assertEqual(self.gh("repo", "view", cwd=w)["GH_TOKEN"], WORK)   # no positional: the folder's repo

    def test_user_scoped_commands_left_alone(self):
        w = self.work()
        cases = [("repo", "clone", "kronos"), ("repo", "view", "palette"), ("repo", "list"),
                 ("repo", "create", "new"), ("gist", "create", "f.txt"), ("search", "prs", "foo"),
                 ("api", "user"), ("api", "graphql", "-f", "query=query { viewer { login } }"),
                 ("ssh-key", "list"), ("status",), ("project", "list"), ("secret", "list", "--user")]
        for args in cases:
            with self.subTest(args=args):
                self.assertIsNone(self.gh(*args, cwd=w)["GH_TOKEN"])

    def test_search_qualifiers_in_query(self):
        self.assertEqual(self.gh("search", "code", "repo:harrison-ai/kronos foo", cwd=self.personal())["GH_TOKEN"], WORK)
        self.assertEqual(self.gh("search", "issues", "org:Alancs92", "is:open", cwd=self.work())["GH_TOKEN"], PERSONAL)

    def test_org_flags(self):
        p = self.personal()
        self.assertEqual(self.gh("secret", "list", "--org", "harrison-ai", cwd=p)["GH_TOKEN"], WORK)
        self.assertEqual(self.gh("variable", "list", "-o", "annaliseai", cwd=p)["GH_TOKEN"], WORK)

    def test_project_only_literal_owner(self):
        self.assertIsNone(self.gh("project", "view", "https://github.com/orgs/harrison-ai/projects/3")["GH_TOKEN"])
        self.assertEqual(self.gh("project", "view", "3", "--owner", "harrison-ai")["GH_TOKEN"], WORK)
        url = "https://github.com/Alancs92/pub/issues/1"
        self.assertIsNone(self.gh("project", "item-add", "1", "--owner", "@me", "--url", url)["GH_TOKEN"])

    def test_orgs_segment_in_url(self):
        out = self.gh("issue", "view", "https://github.com/orgs/harrison-ai/x")
        self.assertEqual(out["GH_TOKEN"], WORK)

    def test_other_host_repo_spec_never_falls_back_to_cwd(self):
        w = self.work()
        self.assertIsNone(self.gh("pr", "list", "-R", "acme.ghe.com/harrison-ai/x", cwd=w)["GH_TOKEN"])
        self.assertIsNone(self.gh("pr", "view", "https://acme.ghe.com/harrison-ai/x/pull/1", cwd=w)["GH_TOKEN"])

    # --- review round 1: which repo the folder means -------------------------------------

    def test_gh_repo_env(self):
        out = self.gh("pr", "list", cwd=self.personal(), GH_REPO="harrison-ai/kronos")
        self.assertEqual(out["GH_TOKEN"], WORK)

    def test_upstream_remote_beats_origin(self):
        d = self.repo("fork", "https://github.com/Alancs92/kronos.git")
        subprocess.run(["git", "-C", str(d), "remote", "add", "upstream", "https://github.com/harrison-ai/kronos.git"],
                       check=True, env=self.env())
        self.assertEqual(self.gh("pr", "list", cwd=d)["GH_TOKEN"], WORK)

    def test_set_default_beats_upstream(self):
        d = self.repo("fork2", "https://github.com/Alancs92/kronos.git")
        g = lambda *a: subprocess.run(["git", "-C", str(d), *a], check=True, env=self.env())
        g("remote", "add", "upstream", "https://github.com/harrison-ai/kronos.git")
        g("config", "remote.origin.gh-resolved", "base")
        self.assertEqual(self.gh("pr", "list", cwd=d)["GH_TOKEN"], PERSONAL)

    # --- review round 1: robustness -------------------------------------------------------

    def test_bad_glob_rule_never_stops_gh(self):
        (self.home / ".config/gh-router/rules").write_text("wild harrison-(ai\n" + RULES)
        p = self.run_gh("pr", "list", cwd=self.work())
        self.assertEqual(p.returncode, 0)
        self.assertEqual(p.stderr, "")
        self.assertEqual(json.loads(p.stdout)["GH_TOKEN"], WORK)

    def test_unwritable_log_is_silent(self):
        state = self.home / ".local/state/gh-router"
        state.mkdir(parents=True)
        (state / "log").write_text("")
        (state / "log").chmod(0o444)
        state.chmod(0o555)
        try:
            p = self.run_gh("pr", "list", cwd=self.work())
        finally:
            state.chmod(0o755)
        self.assertEqual(p.returncode, 0)
        self.assertEqual(p.stderr, "")

    def test_nested_call_redecides(self):
        w = self.work()
        out = self.gh("pr", "list", cwd=w, GH_TOKEN=PERSONAL, GH_ROUTER_SET="Alancs92")
        self.assertEqual(out["GH_TOKEN"], WORK)
        b = self.repo("bc", "https://github.com/bitcollective/x.git")
        out = self.gh("pr", "list", cwd=b, GH_TOKEN=PERSONAL, GH_ROUTER_SET="Alancs92")
        self.assertIsNone(out["GH_TOKEN"])               # undecided: the outer token is dropped

    def test_invalid_utf8_is_quiet(self):
        args = [str(self.bin / "gh"), "api", "graphql", "-f", b'query=\xff repository(owner: "harrison-ai") {}']
        p = subprocess.run(args, cwd=str(self.plain), env=self.env(LANG="en_US.UTF-8", LC_ALL="en_US.UTF-8"),
                           capture_output=True)
        self.assertEqual(p.returncode, 0, p.stderr)
        self.assertEqual(p.stderr, b"")
        self.assertEqual(json.loads(p.stdout)["GH_TOKEN"], WORK)

    def test_fallback_dirs_used_when_path_is_short(self):
        p = self.run_gh("pr", "list", PATH=f"{self.bin}:/usr/bin:/bin", GH_ROUTER_FALLBACK=str(self.fake))
        self.assertEqual(p.returncode, 0, p.stderr)
        self.assertIn('"args"', p.stdout)

    def test_real_pointing_at_router_refused(self):
        p = self.run_gh("pr", "list", GH_ROUTER_REAL=str(self.bin / "gh"))
        self.assertEqual(p.returncode, 127)

    def test_skips_a_second_copy_of_router(self):
        extra = self.tmp / "bin2"
        extra.mkdir()
        shutil.copy(ROUTER, extra / "gh")
        (extra / "gh").chmod(0o755)
        p = subprocess.run([str(self.bin / "gh"), "pr", "list"], cwd=str(self.plain), capture_output=True, text=True,
                           env=self.env(PATH=f"{self.bin}:{extra}:{self.fake}:/usr/bin:/bin"))
        self.assertEqual(p.returncode, 0, p.stderr)
        self.assertIn('"args"', p.stdout)

    def test_depth_guard(self):
        p = self.run_gh("pr", "list", GH_ROUTER_DEPTH="8")
        self.assertEqual(p.returncode, 1)
        self.assertIn("levels deep", p.stderr)

    def test_git_credential_no_token_passes_input(self):
        d = self.repo("g", "https://github.com/ghost-org/x.git")
        req = "protocol=https\nhost=github.com\n\n"
        out = self.gh("auth", "git-credential", "get", cwd=d, stdin=req, FAKE_STDIN="1", FAKE_LOGGED_OUT="ghost")
        self.assertIsNone(out["GH_TOKEN"])
        self.assertEqual(out["stdin"], req)

    # --- review round 2 -------------------------------------------------------------------

    def test_no_value_flags_never_route_to_folder(self):
        w = self.work()
        url = "https://github.com/Alancs92/pub/pull/2"
        for args in [("pr", "review", "-c", url, "-b", "lgtm"), ("pr", "review", "--comment", url, "-b", "x"),
                     ("pr", "merge", "-m", url)]:
            with self.subTest(args=args):
                self.assertNotEqual(self.gh(*args, cwd=w)["GH_TOKEN"], WORK)
        for args in [("pr", "merge", "-d", "-R", "Alancs92/pub", "2"),
                     ("pr", "create", "-d", "-R", "Alancs92/pub", "--head", "x"),
                     ("release", "create", "v1", "-d", "-R", "Alancs92/pub")]:
            with self.subTest(args=args):
                self.assertEqual(self.gh(*args, cwd=w)["GH_TOKEN"], PERSONAL)

    def test_homepage_url_never_routes(self):
        p = self.personal()
        work_url = "https://github.com/harrison-ai/kronos"
        self.assertIsNone(self.gh("repo", "create", "new", "-h", work_url, cwd=p)["GH_TOKEN"])
        self.assertNotEqual(self.gh("repo", "edit", "--homepage", work_url, cwd=p)["GH_TOKEN"], WORK)

    def test_repo_positional_after_flags(self):
        w = self.work()
        for args in [("repo", "delete", "--yes", "Alancs92/palette"),
                     ("repo", "sync", "--force", "Alancs92/kronos"), ("repo", "view", "-w", "Alancs92/palette")]:
            with self.subTest(args=args):
                self.assertEqual(self.gh(*args)["GH_TOKEN"], PERSONAL)       # no repo folder
                self.assertIsNone(self.gh(*args, cwd=w)["GH_TOKEN"])         # folder disagrees
        # a flag value that is a bare word could be a repo name: left alone
        self.assertIsNone(self.gh("repo", "edit", "--visibility", "public", "Alancs92/palette")["GH_TOKEN"])

    def test_repo_bare_name_left_alone(self):
        w = self.work()
        self.assertIsNone(self.gh("repo", "delete", "palette", "--yes", cwd=w)["GH_TOKEN"])
        self.assertIsNone(self.gh("repo", "edit", "--description", "x", cwd=w)["GH_TOKEN"])

    def test_repo_subverb_commands_use_folder(self):
        w = self.work()
        self.assertEqual(self.gh("repo", "deploy-key", "list", cwd=w)["GH_TOKEN"], WORK)
        self.assertEqual(self.gh("repo", "autolink", "list", cwd=w)["GH_TOKEN"], WORK)

    def test_issue_transfer_needs_both_repos(self):
        out = self.gh("issue", "transfer", "5", "https://github.com/Alancs92/palette", cwd=self.work())
        self.assertIsNone(out["GH_TOKEN"])

    def test_credential_without_path_uses_origin_only(self):
        d = self.repo("fork3", "https://github.com/Alancs92/kronos.git")
        subprocess.run(["git", "-C", str(d), "remote", "add", "upstream", "https://github.com/harrison-ai/kronos.git"],
                       check=True, env=self.env())
        req = "protocol=https\nhost=github.com\n\n"
        out = self.gh("auth", "git-credential", "get", cwd=d, stdin=req, FAKE_STDIN="1")
        self.assertIsNone(out["GH_TOKEN"])
        out = self.gh("auth", "git-credential", "get", cwd=self.work(), stdin=req, FAKE_STDIN="1",
                      GH_REPO="Alancs92/palette")
        self.assertIsNone(out["GH_TOKEN"])

    def test_api_other_hosts_left_alone(self):
        self.assertIsNone(self.gh("api", "--hostname", "acme.ghe.com", "repos/harrison-ai/kronos")["GH_TOKEN"])
        self.assertIsNone(self.gh("api", "https://acme.ghe.com/api/v3/repos/harrison-ai/x")["GH_TOKEN"])
        self.assertEqual(self.gh("api", "https://api.github.com/repos/harrison-ai/kronos")["GH_TOKEN"], WORK)
        self.assertEqual(self.gh("api", "--hostname", "github.com", "repos/harrison-ai/kronos")["GH_TOKEN"], WORK)

    def test_raw_field_placeholder_does_not_use_folder(self):
        out = self.gh("api", "-X", "POST", "user/repos", "-f", "name=x", "-f", "description={repo} copy", cwd=self.personal())
        self.assertIsNone(out["GH_TOKEN"])
        out = self.gh("api", "graphql", "-F", "owner={owner}", "-f", "query=q", cwd=self.personal())
        self.assertEqual(out["GH_TOKEN"], PERSONAL)

    def test_graphql_owner_inside_string_literal_ignored(self):
        q = 'query=mutation { addComment(input: {body: "owner: \\"harrison-ai\\""}) { clientMutationId } }'
        self.assertIsNone(self.gh("api", "graphql", "-f", q)["GH_TOKEN"])

    def test_foreign_token_with_router_marker_kept(self):
        out = self.gh("pr", "list", cwd=self.work(), GH_TOKEN="my-app-token", GH_ROUTER_SET="Alancs92")
        self.assertEqual(out["GH_TOKEN"], "my-app-token")

    def test_router_marks_token_with_login(self):
        # the fake gh echoes only GH_TOKEN; check the marker through a nested decision instead
        out = self.gh("pr", "list", cwd=self.work(), GH_TOKEN=WORK, GH_ROUTER_SET="alan-soewargo-hai")
        self.assertEqual(out["GH_TOKEN"], WORK)

    def test_stale_rotation_lock_is_cleared(self):
        state = self.home / ".local/state/gh-router"
        state.mkdir(parents=True)
        log = state / "log"
        log.write_text("x\n" * 600000)          # ~1.2 MB
        lock = state / "log.lock"
        lock.mkdir()
        os.utime(lock, (1, 1))
        self.gh("pr", "list", cwd=self.work())
        self.assertLess(log.stat().st_size, 100000)
        self.assertFalse(lock.exists())

    # --- review round 3: one agreement rule ----------------------------------------------

    def test_gh_repo_not_used_for_repo_verbs(self):
        p = self.personal()
        self.assertIsNone(self.gh("repo", "fork", cwd=p, GH_REPO="harrison-ai/kronos")["GH_TOKEN"])
        self.assertEqual(self.gh("repo", "delete", "--yes", cwd=p, GH_REPO="harrison-ai/kronos")["GH_TOKEN"], PERSONAL)
        self.assertEqual(self.gh("api", "repos/{owner}/{repo}", cwd=p, GH_REPO="harrison-ai/kronos")["GH_TOKEN"], WORK)

    def test_nested_undecided_drops_outer_token(self):
        out = self.gh("pr", "list", "-R", "Alancs92/palette", cwd=self.work(), GH_TOKEN=WORK,
                      GH_ROUTER_SET="alan-soewargo-hai", FAKE_LOGGED_OUT="Alancs92")
        self.assertIsNone(out["GH_TOKEN"])

    def test_autolink_template_url_ignored(self):
        w = self.work()
        out = self.gh("repo", "autolink", "create", "TICK-", "https://github.com/Alancs92/tracker/issues/<num>", cwd=w)
        self.assertEqual(out["GH_TOKEN"], WORK)

    def test_two_repo_commands_need_agreement(self):
        w = self.work()
        self.assertIsNone(self.gh("issue", "develop", "5", "--branch-repo", "Alancs92/palette", cwd=w)["GH_TOKEN"])
        self.assertIsNone(self.gh("issue", "transfer", "5", "Alancs92/palette", cwd=w)["GH_TOKEN"])
        self.assertEqual(self.gh("issue", "transfer", "5", "harrison-ai/other", cwd=w)["GH_TOKEN"], WORK)

    def test_secret_with_several_remotes_left_alone(self):
        d = self.repo("fork4", "https://github.com/Alancs92/kronos.git")
        subprocess.run(["git", "-C", str(d), "remote", "add", "upstream", "https://github.com/harrison-ai/kronos.git"],
                       check=True, env=self.env())
        self.assertIsNone(self.gh("secret", "set", "FOO", "--body", "x", cwd=d)["GH_TOKEN"])
        self.assertEqual(self.gh("pr", "list", cwd=d)["GH_TOKEN"], WORK)          # pr follows gh's remote order

    def test_search_flag_url_needs_agreement(self):
        out = self.gh("issue", "list", "--search", "https://github.com/harrison-ai/kronos/pull/1", cwd=self.personal())
        self.assertIsNone(out["GH_TOKEN"])

    def test_repo_view_json_routes(self):
        self.assertEqual(self.gh("repo", "view", "--json", "name,url", cwd=self.work())["GH_TOKEN"], WORK)
        self.assertEqual(self.gh("repo", "view", "--json", "name", "-q", ".name", cwd=self.work())["GH_TOKEN"], WORK)

    def test_fork_and_create_without_owner_left_alone(self):
        w = self.work()
        self.assertIsNone(self.gh("repo", "fork", cwd=w)["GH_TOKEN"])
        self.assertIsNone(self.gh("repo", "fork", "Alancs92/palette", cwd=w)["GH_TOKEN"])
        self.assertIsNone(self.gh("repo", "create", "--template", "harrison-ai/tpl", "new", cwd=w)["GH_TOKEN"])

    # --- review round 4: back off whenever gh's target is not pinned ----------------------

    def test_unreadable_folder_remote_never_routes_on_named_repos(self):
        url = "https://github.com/harrison-ai/kronos/issues/9"
        for remote in ["https://gitlab.example.com/Alancs92/x.git", "git@github.com-personal:Alancs92/x.git"]:
            with self.subTest(remote=remote):
                d = self.repo("odd" + str(abs(hash(remote)) % 1000), remote)
                self.assertIsNone(self.gh("issue", "comment", "3", "--body", url, cwd=d)["GH_TOKEN"])
        self.assertIsNone(self.gh("issue", "comment", "3", "--body", url, GH_REPO="ghe.example.com/Alancs92/x")["GH_TOKEN"])

    def test_ssh_github_com_443_and_uppercase_host(self):
        d = self.repo("s443", "ssh://git@ssh.github.com:443/Alancs92/x.git")
        self.assertEqual(self.gh("pr", "list", cwd=d)["GH_TOKEN"], PERSONAL)
        self.assertIsNone(self.gh("issue", "comment", "3", "--body", "https://github.com/harrison-ai/kronos/issues/9",
                                  cwd=d)["GH_TOKEN"])
        u = self.repo("upper", "https://GitHub.com/harrison-ai/kronos.git")
        self.assertEqual(self.gh("pr", "list", cwd=u)["GH_TOKEN"], WORK)

    def test_two_unusual_remotes_left_alone(self):
        d = self.repo("two", "")
        g = lambda *a: subprocess.run(["git", "-C", str(d), *a], check=True, env=self.env())
        g("remote", "add", "mine", "https://github.com/Alancs92/x.git")
        g("remote", "add", "work", "https://github.com/harrison-ai/x.git")
        self.assertIsNone(self.gh("pr", "list", cwd=d)["GH_TOKEN"])

    def test_remote_names_case_insensitive(self):
        d = self.repo("caps", "https://github.com/Alancs92/kronos.git")
        subprocess.run(["git", "-C", str(d), "remote", "add", "Upstream", "https://github.com/harrison-ai/kronos.git"],
                       check=True, env=self.env())
        self.assertEqual(self.gh("pr", "merge", "5", "--squash", cwd=d)["GH_TOKEN"], WORK)

    def test_unknown_owner_folder_blocks_named_repos(self):
        d = self.repo("clicli", "https://github.com/cli/cli.git")
        out = self.gh("issue", "comment", "12", "--body", "https://github.com/harrison-ai/kronos/pull/3", cwd=d)
        self.assertIsNone(out["GH_TOKEN"])

    def test_equals_forms_of_short_flags(self):
        w = self.work()
        self.assertEqual(self.gh("pr", "list", "-R=Alancs92/x", cwd=w)["GH_TOKEN"], PERSONAL)
        self.assertEqual(self.gh("secret", "list", "-o=harrison-ai", cwd=self.personal())["GH_TOKEN"], WORK)
        self.assertIsNone(self.gh("issue", "comment", "3", "-R=", "--body", "https://github.com/harrison-ai/k/issues/1",
                                  cwd=w)["GH_TOKEN"])

    def test_api_unsafe_forms_left_alone(self):
        cases = [("api", "-X", "POST", "repos/harrison-ai/tpl/generate", "--input", "body.json"),
                 ("api", "repos/harrison-ai/tpl/generate", "-F", "owner=@owner.txt"),
                 ("api", "graphql", "-F", "owner=harrison-ai", "-f", "query=mutation{addComment(input:{subjectId:\"I_x\"}){clientMutationId}}"),
                 ("api", "-iX", "GET", "https://tenant.ghe.com/api/v3/x", "-f", "owner=harrison-ai"),
                 ("api", "repos/harrison-ai/a", "repos/Alancs92/b")]
        for args in cases:
            with self.subTest(args=args):
                self.assertIsNone(self.gh(*args)["GH_TOKEN"])

    def test_ruleset_org_flag(self):
        p = self.personal()
        self.assertEqual(self.gh("ruleset", "list", "--org", "harrison-ai", cwd=p)["GH_TOKEN"], WORK)
        self.assertEqual(self.gh("ruleset", "view", "-o", "harrison-ai", cwd=p)["GH_TOKEN"], WORK)

    def test_repo_create_template_must_agree(self):
        self.assertIsNone(self.gh("repo", "create", "harrison-ai/new", "--template", "Alancs92/tpl")["GH_TOKEN"])
        self.assertEqual(self.gh("repo", "create", "harrison-ai/new", "--template", "harrison-ai/tpl")["GH_TOKEN"], WORK)

    def test_branch_values_are_not_repos(self):
        w = self.work()
        self.assertEqual(self.gh("pr", "create", "--head", "feat/x", "--base", "main", cwd=w)["GH_TOKEN"], WORK)
        self.assertEqual(self.gh("pr", "create", "-H", "alan/fix", "-B", "release/1.2", cwd=w)["GH_TOKEN"], WORK)

    # --- gh-route ------------------------------------------------------------------------

    def test_gh_route_which(self):
        d = self.repo("k", "https://github.com/harrison-ai/kronos.git")
        p = self.run_gh("which", str(d), name="gh-route")
        self.assertEqual(p.returncode, 0, p.stderr)
        self.assertIn("account: alan-soewargo-hai", p.stdout)
        self.assertIn("owner:   harrison-ai", p.stdout)
        self.assertIn("token:   yes", p.stdout)
        self.assertNotIn("tok-", p.stdout)

    def test_gh_route_explain(self):
        p = self.run_gh("explain", "--", "api", "repos/Alancs92/palette", name="gh-route")
        self.assertIn("account: Alancs92", p.stdout)
        self.assertIn("reason:  args", p.stdout)
        self.assertEqual(self.log(), "")    # explaining runs nothing and logs nothing


if __name__ == "__main__":
    unittest.main(verbosity=1)
