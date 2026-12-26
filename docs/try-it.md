# Set up the factory on a GitHub organization

This page goes from the installed `factory` command to a first ticket. Install the command first, as the [README](../README.md#install) says.

## Two things to know first

- **A private repository on GitHub's free plan never merges by itself.** GitHub cannot require a check there, so the factory opens the pull request and a person merges it. A public repository, or a paid plan, can require the tests.
- **A Python project must list its build tool in its lock file.** A project that is itself a package names a build backend (for example `hatchling`) under `[build-system]` in `pyproject.toml`. That backend, and `editables` for hatchling, must also be in `uv.lock`, for example as a development dependency. Without it every build stops and the ticket ends in Blocked.

## Which projects it fits

A ticket is a fix, a feature or a question to research, in a repository of a GitHub organization. It has to say how its result is checked. The factory can install packages only for Python projects that use the package manager [uv](https://docs.astral.sh/uv/); other projects work only if their tests need nothing installed. Before a build starts, the program installs what the project's `uv.lock` file lists, and nothing else. Each package must be available ready-built (as a wheel).

## Set it up

Needed: the programs, the sign-in and the repository under [Before the first run](install.md#before-the-first-run). Whether the factory can merge in that repository by itself depends on its tests: see [Who merges](../README.md#who-merges).

1. Give the factory [a Claude token of its own](install.md#the-claude-token), because its sessions do not use the normal login. Their usage counts towards the login that made the token. The installer requires it.

2. Make a GitHub App, as [the install guide](install.md#github-identity-an-app-first-choice) describes, and store its private key in the keychain under the name `agent-factory-app-key-<org>`. The App is a robot identity that the factory uses on GitHub instead of a person's GitHub account. It has two numbers that the installer needs.

3. Run the installer. It creates a private repository called `factory-site` for ideas and tickets, a project board, and a background service on the Mac. An organization that is already in use may have issue types, fields or a project that the installer changes and cannot put back: save them first, as [What cannot be put back](install.md#what-cannot-be-put-back) says.

   ```sh
   factory install <org> --app-id <App ID> --installation-id <installation ID> --repo <org>/<repo>
   ```

   The first run usually ends with a list of steps that only a person can do, and with exit code 1. That is not an error, unless the output names one. After those steps, run it again until only the optional steps are left; the exit code is then 0. Two steps are optional, and each stays listed until it is done: an alarm at [healthchecks.io](https://healthchecks.io) for when the factory stops, and a Discord bot for messages. The factory can start without either. To stop the alarm step being listed, set `dead_man_keychain_item: null` in `factory/config.yaml` of the `factory-site` repository.

4. Write a ticket in a file. This example, `ticket.md`, is for a command-line tool called `mytool`:

   ```markdown
   ### Goal

   `mytool --version` prints the version.

   ### Done when

   - [ ] It prints the name and the version (verify: command: mytool --version)
   - [ ] A test covers it (verify: test: tests/test_version.py)

   ### Not in scope

   Other options.
   ```

5. File it and start the factory. The headings above are those of a `Feature`. A `Fix` needs Problem, How to reproduce and Done when; a `Research` ticket needs Question, Done when and Where to look. Each "Done when" line has the form `- [ ] <what is true> (verify: <kind>: <how>)`, where the kind is `test`, `command`, `file`, `url` or `review`. A `Fix` needs at least one line of the kind `test` or `command`. The type is one of these three, the priority `p0` (first) to `p3`, and the size `S`, `M` or `L`:

   ```sh
   factory ticket file <org> --title "Add --version" --type Feature --priority p2 --size S ticket.md
   factory start <org>
   factory status <org>   # what it is doing
   ```

   To stop it taking new work later:

   ```sh
   factory pause <org>
   ```

To hand in rough ideas instead, type `/agent-factory:braindump` in an ordinary Claude Code session, one started by a person and not by the factory. It splits loose notes into separate ideas and asks which to keep.
