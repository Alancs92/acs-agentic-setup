# gh-router

Runs each `gh` call as the GitHub account that owns the repo the call is about, so two logged-in
accounts (work and personal) work side by side without `gh auth switch`.

## Why

`gh` can hold several accounts for github.com, but only one is active, and every caller uses it:
terminals, scripts, Claude agents, and Orca (PR status, checks and GitHub Projects all come from the
local `gh` login). With the personal account active, every `harrison-ai` / `annaliseai` repo returns
404 in Orca; with the work account active, the personal repos do. gh-router picks per call.

It is the `gh` counterpart of [claude-account-router](../claude-account-router/README.md), which picks
the Claude account per folder.

## How it decides

**One rule: everything must agree, or the call is left alone.** "Left alone" means the real `gh`
runs untouched, as the active account (`gh auth switch`), exactly as without the router.

1. **Commands that act on a repo** (`pr`, `issue`, `run`, `workflow`, `release`, `label`,
   `cache`, `ruleset`, `browse`, `secret`, `variable`, `repo view|edit|sync|delete|archive|rename`,
   `api` with `{owner}`/`{repo}` placeholders): gh's target is `-R/--repo`, else `GH_REPO` (where
   gh honours it), else the folder's repo, picked the way gh picks it (`gh repo set-default`, then
   `upstream`, `github`, `origin`). **Every repo the command line names anywhere** (a github.com
   URL or `OWNER/REPO`, in any position, flag values included) joins that target, and all of
   them must map to one account. So `gh pr view <work URL>` routes from a work folder or from no
   repo, and is left alone from a personal folder.
2. **Commands that name an owner in one known place**: `gh api` (the endpoint `repos/OWNER/...`,
   `orgs/OWNER`, `users/OWNER`, and the `owner=`, `org=`, GraphQL `repository(owner: "X")` and
   search `q=` fields), `gh search` (qualifiers `repo:` `org:` `owner:` `user:`, `--repo`,
   `--owner`), `gh project` (a literal `--owner` only), `gh repo clone|create|list` (the
   positional right after the verb).
3. **Left alone**: commands about your own account rather than a repo (`gist`, `repo fork`,
   `repo create`/`list` without an owner, `search` without qualifiers, `api user`, `ssh-key`,
   `status`, `project` without `--owner`, `secret --user`), a bare repo name (`gh repo delete
   palette` means your own account's repo), `secret`/`variable` in a folder with several remotes
   (gh asks which), a GitHub host other than github.com, `gh auth|config|alias|extension`, a
   `GH_TOKEN`/`GITHUB_TOKEN` something else set, `GH_ROUTER_DISABLE=1`, owners no rule names,
   an account that is not logged in, a folder whose repo it cannot read (an unusual remote, two
   remotes gh would have to choose between), `gh api` with `--input`, `@file` fields, a GraphQL
   mutation, bundled short flags or more than one endpoint, and an unreadable `-R`/`--owner`.
4. The owner is looked up in `~/.config/gh-router/rules`. One account: the real `gh` runs with
   `GH_TOKEN` set to its token, read with `gh auth token --user <login>`.

The token goes only into the real `gh`'s environment. It is never printed, logged or stored.
Like any `GH_TOKEN`, it is inherited by what `gh` starts (git and its hooks during
`gh pr checkout`/`gh repo clone`, aliases, extensions). A nested `gh` call decides again
(`GH_ROUTER_SET=<login>` marks the token as the router's; a token anything else set is kept;
an inner call that cannot decide drops the outer token and runs as the active account).

A malformed rule never matches and never stops `gh`. An unwritable log is skipped silently.

## Install

```bash
setups/gh-account-router/scripts/install.sh            # copy to ~/.local/share/gh-router, link ~/.local/bin/gh
setups/gh-account-router/scripts/install.sh --uninstall
```

`~/.local/bin` must come before Homebrew on `PATH`, in shells and in Orca (it does on this Mac).
Restart Orca after installing. Both accounts must be logged in: `gh auth status` lists them.

## Check it

```bash
gh-route which ~/repos/kronos/main          # account, reason, owner, whether the token is there
gh-route explain api repos/Alancs92/palette # what a command would do, without running it
gh-route log 20                             # recent decisions: time, caller, folder, subcommand, owner, account
gh-route rules
```

The log holds only subcommand words, never argument values or tokens.

## Optional: git pushes over HTTPS

`git` asks `gh auth git-credential` for HTTPS credentials. The global git config points at
`/opt/homebrew/bin/gh` by full path, so pushes still use the active account. gh-router can route
those too, by the request's `path=OWNER/REPO`. git only sends `path=` with `useHttpPath` on;
without it the request is left alone (git may be talking to any remote):

```bash
git config --global credential.https://github.com.helper ''
git config --global --add credential.https://github.com.helper "!$HOME/.local/bin/gh auth git-credential"
git config --global credential.https://github.com.useHttpPath true   # send path=OWNER/REPO, so
                                                                      # `git push upstream` uses upstream's owner
```

## Tests

```bash
python3 setups/gh-account-router/scripts/test_gh_router.py
```

Fake `HOME`, fake rules and a fake `gh`; nothing live is touched.
