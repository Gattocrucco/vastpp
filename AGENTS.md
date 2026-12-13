# AGENTS.md

Guidance for coding agents working in this repository.

## Project

vastpp is a CLI for renting and using GPU machines on vast.ai. Read
[README.md](README.md) for what it does, its configuration and the files it
keeps; this file only adds what the README doesn't say.

- `src/vastpp/`: one module per subcommand (`dashboard`, `sync`, `push`,
  `lease`, `config`, `skill`), plus `api.py` (the vast.ai SDK) and
  `blocklist.py`. Each subcommand's module docstring is its `--help` text.
- `src/vastpp/claude_skill/SKILL.md`: the skill that teaches Claude Code to use
  vastpp, shipped in the package. When behaviour changes, update both it and
  the README.

## Commands

All development commands are make targets (`make help`), on top of uv.

- `make lint`: every hook on all files (ruff, ty, actionlint, zizmor, ...).
  Stage new files first: the hooks only see files tracked by git.
- `uv run pytest ...` for focused tests, `make tests` for all of them with
  coverage.

## Workflow

- Changes go through pull requests: the hooks refuse commits to main.
- Tests never reach vast.ai or a real host: patch `vastpp.api` and the
  subprocess calls, as the existing tests do.
- Trying vastpp for real rents machines, which costs money: follow the cost
  rules in the skill, and destroy only the instances you rented.
- Never print the vast.ai API key, nor an instance's secrets: its own key
  (`CONTAINER_API_KEY` on it, `instance_api_key` when creating it) and its
  portal token (`jupyter_token`).
- Releases are the maintainer's: see `make help`.

## VCS style

- **Commit messages**
    - conventional commits, title at most 50 characters, body lines at most 72
      (gitlint checks this)
- **PR description**
    - study the diff, don't just trust the commit messages (since stuff may
      have been reverted or altered over the course of development)
    - open with the main purpose of the PR; don't list all changes mechanically
    - keep it short
    - no hard wrap, each paragraph on one physical line
    - no "test plan"
    - the PR title is a conventional commit title too: the release notes list
      the PRs by title
- **PR labels**
    - the release notes group the PRs by label (`.github/release.yml`): give
      `breaking` to a title with a `!`, else `bug` to a `fix` and
      `enhancement` to a `feat`; others stay unlabelled, under "Other
      changes", or get `no-changelog` to leave them out of the notes
    - `gh pr create --label <name>`, or later
      `gh pr edit <number> --add-label <name>`
