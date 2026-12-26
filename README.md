# Agent Factory

[![tests](https://github.com/agent-factory-dev/agent-factory/actions/workflows/tests.yml/badge.svg?branch=main)](https://github.com/agent-factory-dev/agent-factory/actions/workflows/tests.yml?query=branch%3Amain)

Agent Factory is a fixed process that moves clear tickets from left to right and uses Claude for parts of the work.

A ticket is a written request for one change to a GitHub repository, with a way to check the result. The factory's own program, not Claude, takes every ticket through the steps in the picture and decides when the ticket moves on. Claude does the parts that need judgement: one session writes the change, another runs it and checks it.

[One ticket in detail](docs/how-a-ticket-moves.md) · [Folder map and the program's six parts](docs/README.md) · [Set it up](docs/try-it.md) · [Evidence and limits](docs/evidence.md)

**Use it when** the changes a project needs can be written down clearly, and tests can show whether they work. The factory can install packages only for Python projects managed with [uv](https://docs.astral.sh/uv/). Other projects work only if their tests need nothing installed.

## Diagram

<picture>
  <source media="(prefers-color-scheme: dark)" srcset="docs/images/left-to-right-dark.svg">
  <img src="docs/images/left-to-right-light.svg" width="640" alt="Optional first part: a person's idea is scored and shaped into a ticket by Claude. The factory starts at the Ready gate, where the program lets only complete tickets through. Then: Ready, Build by Claude, Check by a second Claude session that runs the code, tests on GitHub, Merge by the program, Done. A failed check or test, or a clash with newer code, goes back to Build. A stuck ticket waits in Blocked.">
</picture>

The factory **begins at the Ready gate**, which hand-written tickets pass too. It **ends at Done**: the change is merged into the main branch of the ticket's repository and the ticket is closed. It does not release or deploy.

## One ticket's journey

A ticket from a trial run on the test project, [linkcheck](https://github.com/agent-factory-dev/linkcheck), a small public tool that lists a file's links:

1. **Idea:** an idea written by Claude to test the factory said that `linkcheck big.md | head -1` ends in an error.
2. **Ready gate:** Claude rewrote it as a ticket whose "Done when" lines can be checked, and the program let it in.
3. **Build:** a Claude session wrote the fix, and the program opened [pull request 15](https://github.com/agent-factory-dev/linkcheck/pull/15), which contains the ticket.
4. **Check:** a second session ran the code, found a case that lost output and sent it back. The builder [fixed it](https://github.com/agent-factory-dev/linkcheck/pull/15/commits/415d1f0d0dcb8a313f67872f81d1425b9175fce2), and the second check passed.
5. **Done:** [the tests](https://github.com/agent-factory-dev/linkcheck/actions/runs/51203952862) passed and the program merged the change, 30 minutes after the factory took the ticket for building (the trial's median was 19; both times are from the private event log).

## The board

Tickets live on one GitHub project board, and each column is a state of a ticket. The Ready gate is a check, not a column. The board of the trial is private.

| Column | The ticket |
| --- | --- |
| Ready | has passed the gate and waits its turn |
| Taken, Building | is being built by Claude |
| Checking | is being checked by a second Claude session |
| Sent back | returns to the builder with reasons |
| CI, Merging | waits for the tests on GitHub, then the program merges |
| Your merge | waits for a person to merge |
| Blocked | waits for access or a decision, or has failed more often than the settings allow |
| Done | is merged and closed |

Ideas wait in their own view of the board to become tickets. The program moves the cards. A person can make a few moves, such as unblocking a ticket; any other move is put back with a comment.

## Who merges

- **The program merges by itself** when the change has passed the Check step and the tests that the repository requires on GitHub Actions.
- **A person must merge** when the repository requires no tests, when the factory's settings keep its merges for a person, or when the change touches protected files: `.github/` and, by default, the top-level `CLAUDE.md`, `AGENTS.md` and `factory/`.
- A **private repository on GitHub's free plan** cannot require tests, so there a person always merges.

## Install

Agent Factory is a plugin of [Claude Code](https://code.claude.com/docs/en/overview), and needs a Mac with Python 3.11.4 or newer as `python3` (the one macOS ships is older).

1. In a terminal, add this repository as a marketplace, which is a list that Claude Code installs plugins from, and install the plugin:

   ```sh
   claude plugin marketplace add agent-factory-dev/agent-factory
   claude plugin install agent-factory@agent-factory-dev
   ```

2. Claude Code keeps each version of a plugin in a folder of its own, which the terminal does not search for commands. This line, run once, adds a `factory` command to `~/.zshrc`, the settings of the Mac's standard shell; it always starts the newest installed version, also after an update:

   ```sh
   echo 'factory() { "$(command ls ~/.claude/plugins/cache/agent-factory-dev/agent-factory/*/bin/factory | sort -V | tail -1)" "$@"; }' >> ~/.zshrc
   ```

   For bash, end the line with `~/.bash_profile`. When `CLAUDE_CONFIG_DIR` is set, put that folder in place of `~/.claude`.

3. Open a new terminal window. This prints the version:

   ```sh
   factory --version
   ```

Then [set it up on a GitHub organization and file a first ticket](docs/try-it.md). That needs a Mac that stays on, and uses a Claude login's allowance. Later: [updating](docs/install.md#update) and [removing it](docs/uninstall.md).

### A test that needs no login

This runs the factory's own test and installs nothing. It needs a Mac with Python 3.12 or newer and Xcode's command line tools:

```sh
git clone https://github.com/agent-factory-dev/agent-factory.git
cd agent-factory
tests/run-all.sh --noclaude research
```

This test takes a research ticket (a question to answer in a report) through the factory's steps to Done, with stand-ins for GitHub and Claude. It prints a `PASS` line and a total; `FAIL  0` means that nothing failed.

## Proof

In the trial, on 22 and 23 December 2026, 20 test ideas were filed and 17 became merged code: linkcheck pull requests [15](https://github.com/agent-factory-dev/linkcheck/pull/15) to [31](https://github.com/agent-factory-dev/linkcheck/pull/31). The other 3 ideas scored too low to be taken up. The checker sent 5 of the 17 back once, and one of the 17 needed a decision from a person. [Numbers, limits and how to check the main claims](docs/evidence.md)

## Early version

This is v0.2.0. It fits small changes in small projects, on a Mac, with a person who supplies or picks the ideas. Commands, settings and names may still change between versions. It becomes version 1 after it has done real work in projects that were not made to test it.

Not shown yet:

- work in a large or older codebase: the trial used one small test project and ideas drafted by Claude;
- an installation in an organization that already uses GitHub's project boards and issue fields for other work;
- more than one ticket at a time;
- the installer going on after a real fault of GitHub, which only tests with a stand-in for GitHub cover.

## Read more

[Install reference](docs/install.md) · [Removing it](docs/uninstall.md) · [The steps in the code](docs/pipeline.md) · [What is measured](docs/telemetry.md) · [Changelog](CHANGELOG.md) · [MIT license](LICENSE)
