# Agent Factory

A program that moves tickets from Ready to merged code and starts Claude sessions for the parts that need judgement: `bin/factory`, code in the six folders `ideas/`, `delivery/`, `control/`, `reports/`, `setup/` and `github/`. It works in the repos of one GitHub organization, from a Mac.

## Names
Never a bare "account". Say the full name: GitHub account, AWS account, Discord server, Claude login. The names of states, moves, fields and ticket types come from `core/ontology/`.

## Read first
- `docs/README.md`: the folders of the code, the loop and its commands. `docs/pipeline.md`: the steps of a ticket. `docs/install.md`: setting it up.

## Run
- Test: CI runs the whole suite. Locally, run the touched tests: `tests/run-all.sh --noclaude <pattern>` (outside Claude's sandbox). What runs where: `docs/ci.md`.
- uv: 0.10.7 on the Mac and in CI (`.github/workflows/tests.yml` pins it; change both together). CI runs 5 shards (`tests/run-all.sh --shard I/5`).
- Lint: `uvx ruff@0.17.8 check .` and `format --check`, plus the Python scripts in `bin/`; `python3 tools/lint_hardcoded.py`: values belong in the site config, not in the code.
- The loop service runs from an installed copy, never from a checkout: a change here reaches it only through `factory update` (or, the first time, `factory service install`).

## Rules
- The repo is public: no secret, personal name, home path or account data goes into a file, commit or PR. A branch is pushed only after the maintainers' scan reports 0 findings (instructions, where present: `.claude/worktrees/workshop/CLAUDE.md` under the main checkout, not under a session's worktree).
- Agents may file Ideas, never Ready tickets: only shaping makes one, from a triaged Idea.
- A pull request that changes the program adds a file to `changes/` (`changes/README.md`).
- No item caps. Claude Code only.
- Ask before spending money or using anything paid.
- Never print or read secrets (webhooks, bot tokens).
- Archive, never delete.

## Done means
- CI green on the PR; touched tests rerun.
