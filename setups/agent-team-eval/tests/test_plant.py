"""R6: a planted bug is one squashed commit on a local branch with no upstream."""

from __future__ import annotations

import pytest

from fixture_repo import add_pull_request, clone_work_repo, commit_files, git, git_ok, isolated_git, make_upstream  # noqa: F401
from harness.plant import PlantError, plant

PR_CHANGE = "def add(a, b):\n    return a + b\n\n\ndef ratio(a, b):\n    if b == 0:\n        return 0.0\n    return a / b\n"

BUG = """\
--- a/src/app.py
+++ b/src/app.py
@@ -4,5 +4,5 @@

 def ratio(a, b):
-    if b == 0:
+    if b == 1:
         return 0.0
     return a / b
"""


@pytest.fixture
def work(tmp_path, isolated_git):
    """A work repo with one pull request, and a main that moved on after the PR branched."""
    upstream = make_upstream(tmp_path / "upstream")
    _, head = add_pull_request(upstream, 7, {"src/app.py": PR_CHANGE})
    later_main = commit_files(upstream, {"docs/notes.txt": "later work on main\n"}, "Later work")
    repo = clone_work_repo(upstream, tmp_path / "work.git")
    git(repo, "fetch", "-q", "origin", "refs/pull/7/head:refs/keep/pr7")
    return repo, later_main, head


def test_planting_makes_one_commit_on_the_merge_base_with_the_change_and_the_bug(work):
    repo, base, head = work
    merge_base = git(repo, "merge-base", base, head)

    planted = plant(repo, base_ref=base, head_ref=head, bug_patch=BUG, opaque_id="t-1")

    assert planted.branch == "eval/t-1"
    assert planted.base == merge_base
    assert git(repo, "rev-parse", "refs/heads/eval/t-1") == planted.commit
    assert git(repo, "rev-parse", f"{planted.commit}^") == merge_base
    assert git(repo, "rev-list", "--count", f"{merge_base}..eval/t-1") == "1"
    # The commit holds the PR change plus the bug, and nothing from main after the branch point.
    assert git(repo, "diff", "--name-only", merge_base, "eval/t-1") == "src/app.py"
    bug_only = git(repo, "diff", head, "eval/t-1")
    assert "-    if b == 0:" in bug_only and "+    if b == 1:" in bug_only


def test_the_planted_commit_carries_the_pr_heads_author_dates_and_subject(work):
    """So a planted head cannot be told from a real one by who made it, when, or its message."""
    repo, base, head = work
    fields = "%an|%ae|%aI|%cn|%ce|%cI|%s"

    plant(repo, base_ref=base, head_ref=head, bug_patch=BUG, opaque_id="t-1")

    assert git(repo, "log", "-1", f"--format={fields}", "eval/t-1") == git(repo, "log", "-1", f"--format={fields}", head)
    assert git(repo, "log", "-1", "--format=%an|%ae|%s", "eval/t-1") == "Pat Example|pat@example.invalid|Change 7"


def test_a_planted_branch_has_no_upstream(work):
    repo, base, head = work

    plant(repo, base_ref=base, head_ref=head, bug_patch=BUG, opaque_id="t-1")

    assert not git_ok(repo, "rev-parse", "--abbrev-ref", "eval/t-1@{upstream}")
    assert not git_ok(repo, "config", "--get-regexp", r"^branch\.eval/t-1\.")


def test_planting_refuses_a_branch_that_would_get_an_upstream(work):
    repo, base, head = work
    git(repo, "config", "branch.eval/t-1.remote", "origin")
    git(repo, "config", "branch.eval/t-1.merge", "refs/heads/eval/t-1")

    with pytest.raises(PlantError, match="upstream"):
        plant(repo, base_ref=base, head_ref=head, bug_patch=BUG, opaque_id="t-1")

    assert not git_ok(repo, "rev-parse", "--verify", "-q", "refs/heads/eval/t-1")


def test_a_patch_that_does_not_apply_is_refused_and_leaves_no_branch(work):
    repo, base, head = work
    wrong = BUG.replace("if b == 0:", "if b is None:")

    with pytest.raises(PlantError, match="does not apply"):
        plant(repo, base_ref=base, head_ref=head, bug_patch=wrong, opaque_id="t-1")

    assert not git_ok(repo, "rev-parse", "--verify", "-q", "refs/heads/eval/t-1")


def test_an_existing_branch_is_never_overwritten(work):
    repo, base, head = work
    git(repo, "update-ref", "refs/heads/eval/t-1", head)

    with pytest.raises(PlantError, match="already exists"):
        plant(repo, base_ref=base, head_ref=head, bug_patch=BUG, opaque_id="t-1")

    assert git(repo, "rev-parse", "refs/heads/eval/t-1") == head


def test_the_opaque_id_must_be_a_plain_word(work):
    repo, base, head = work

    with pytest.raises(PlantError, match="opaque id"):
        plant(repo, base_ref=base, head_ref=head, bug_patch=BUG, opaque_id="../main")
