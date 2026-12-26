# Install a site

A site is one GitHub org: a private `factory-site` repo that holds every idea and ticket, one project board, and a loop service on a Mac.
`factory install` sets all of it up and lists what only a person can do. It is safe to repeat: it looks first and changes only what is missing. When GitHub fails on its side, it waits and goes on by itself.

This page is the reference. The commands in their order, from the installer to a first ticket, are in [Set up the factory](try-it.md).

## Before the first run

- macOS with Python 3.11.4 or newer as `python3` (the one macOS ships is older, and `factory` then stops with `ImportError`), `git`,
  `gh`, `uv` and [Claude Code](https://claude.com/claude-code). The service looks for them in `~/.local/bin`, `/opt/homebrew/bin`,
  `/usr/local/bin` and `/usr/bin`. `python3` and `git` must come from the system or Homebrew, not from a folder under the home folder.
  Of these tools the installer reports a missing `gh`, a missing Claude Code, a `python3` or `git` under the home folder and, when an
  enabled repo has a `uv.lock`, a missing `uv` ([Programs a build needs](#programs-a-build-needs)). It does not check the version of
  `python3`.
- A Claude token of the factory's own in the keychain ([how to make it](#the-claude-token)). The installer lists it while it is missing.
- A repo in the org for the factory to work in: [what it needs](#a-repo-the-factory-can-work-in).
- The `gh` command signed in as an owner of the org, and a login that may do this: `gh auth refresh -s admin:org,project,workflow`.
- The plugin and its `factory` command: [Install](../README.md#install). The service runs from its own copy of the program, in `~/.agent-factory/v1/service/`, so the plugin's folder may change or go afterwards.
- A Mac that stays on power with its lid open: the service holds off idle sleep, not the sleep of a closed lid.
- A `factory-site` repo that exists already must be private and have at least one commit. A config that is there already is used on a Mac without a
  site for the org only when the `gh` login is an owner of the org and its `github.api_url` is the template's.

## A repo the factory can work in

Name it with `--repo <org>/<repo>`. It must be in the org.

- **CI and a required check, for merging without a person.** A workflow in `.github/workflows/` runs on pull requests, and the default branch
  requires its check (a ruleset or branch protection). Without both, each ticket ends in `Your merge`, where a person merges the pull request.
  A private repo on a free GitHub plan cannot require a check. The installer and `factory readiness` report readiness 0 and say that a
  person merges each change there. The installer lists no step for it.
- **The build backend in `uv.lock`.** With a `uv.lock`, the factory runs `uv sync --frozen` before a session and builds the repo's own
  package with a backend from that file. If the backend is not locked, every build stops at this step and the ticket ends in `Blocked`.
  Some versions of `uv init` set up `uv_build` without locking it (0.14.0 does): run `uv add --dev uv_build`, or for hatchling
  `uv add --dev hatchling editables`. Other packages need wheels, because the factory builds none from source.
- **Its Python on the Mac.** The factory never downloads one: `uv python install <version>` for the version the repo asks for.

## What cannot be put back

The factory changes some things an org may already have, and keeps no record of what they were:

- the descriptions of the issue types it uses under an existing name, such as GitHub's `Bug` and `Feature` (a disabled one is also enabled);
- the description of an issue field it finds under one of its names, such as GitHub's `Priority`, and the names and order of that field's options;
- in an empty project already called `Factory Site`: its Status options, and the layout, filter, fields, sort, grouping and columns of views that have the
  factory's view names (the last three are changed by hand, as the installer asks);
- where Discord channels listed under `discord.archive` were before they were moved.

A project called `Factory Site` that holds items and that the factory did not make stops the install, because the loop clears the Status of
cards it did not file. Rename that project first. The factory's own board needs no such care on a rerun.

Save them before the first run, and keep the files. [Removing a site](uninstall.md) puts them back by hand.

```sh
gh api orgs/<org>/issue-types > issue-types-before.json
gh api orgs/<org>/issue-fields > issue-fields-before.json
gh project list --owner <org>
gh project field-list <number> --owner <org> --format json > project-fields-before.json
```

The last command is only for an existing `Factory Site` project. Note its views by hand. Note also which repos, project, issue types, fields and
Discord channels with the factory's names exist already, and the category of each channel before it is listed under `discord.archive`.

## What it does, in order

| Part | What it does | Again, on a rerun |
|---|---|---|
| 1. Owner steps | Checks that the org exists, that the repos named for a new config are in it, and the GitHub identity (below). Without a working identity it stops here and has changed nothing | the same, without the named repos |
| 2. Site repo | Creates `<org>/factory-site`, private. A public one stops the install | leaves it |
| 3. Site config | Writes `factory/config.yaml` there from `templates/site-config.yaml`, with the options below, `paused: true` and keychain item names that end in the org | never edits it, and names the options that differ from it |
| 4. Board | `factory board build`, then `factory board check`: the project, its fields and views, the issue types and the issue forms | repairs what differs from the ontology |
| 5. Access and readiness | With the factory's own identity: checks that it reaches the site repo, the board, each enabled repo and the results repo, and prints the readiness level of each enabled repo | the same |
| 6. Loop service | `factory service install`, once the identity can read the config and the board | leaves a loaded one, also when it runs another commit. One that is not loaded, whose program is gone, or that runs from a checkout is installed again |
| 7. Alerts | Checks the dead-man check and the Discord bot (below). Also when part 1 stopped the run | the same |

The exit code is 0 when nothing but optional steps is left, and 1 when a required step is left or something failed.

| Option | Meaning |
|---|---|
| `--identity app` or `machine-user` | How the factory signs in to GitHub. Default: `app` |
| `--app-id`, `--installation-id` | The App's two numbers. They are not secrets |
| `--repo <owner>/<name>` | A repo the factory may work in. May be repeated |
| `--results-repo <owner>/<name>` | A repo that gets the public weekly results page, `RESULTS.md`. Default: none, nothing is published |

The options fill in a new config. Afterwards the config is the place to change them.

## The owner's steps

The installer prints only the ones that are missing, with the names filled in. Secrets go into the macOS keychain; only factory code reads them.
`<item>` is the keychain item named in the site config. A new config names them after the org: `agent-factory-app-key-<org>`,
`agent-factory-machine-user-<org>` and `agent-factory-healthchecks-<org>`. The config is at
`https://github.com/<org>/factory-site/blob/HEAD/factory/config.yaml`.

A ticket's records (who holds it, the check's verdict, its split, its scores) count only when the identity named in the config wrote them.
After a change to another App, to another machine user or to the other kind of identity, the factory does not read what the one
before wrote, and does not know the issues the one before opened from a drop file. Change it only while no
ticket is between Taken and Done (Sent back and Blocked included), no split ticket waits for its children and no file waits in the drop
folder. Ideas scored before the change keep their scores, but a later duplicate no longer raises their Confidence, a match with an Idea
merged before the change is not followed to where it went, and a ticket made before it is reshaped from its own text.

### GitHub identity: an App (first choice)

1. Make it at `https://github.com/organizations/<org>/settings/apps/new` with:
   - a name that no other App has, and any Homepage URL, such as the org's address;
   - webhook off;
   - repository permissions Contents, Issues and Pull requests: read and write, Checks and Commit statuses: read;
   - organization permission Projects: read and write;
   - installable only in this org.

   This address fills the form in; add a name in place of `<name>`:
   `https://github.com/organizations/<org>/settings/apps/new?name=<name>&url=https://github.com/<org>&public=false&webhook_active=false&contents=write&issues=write&pull_requests=write&checks=read&statuses=read&organization_projects=write`
2. Install App, All repositories. Later changes, such as accepting new permissions: `https://github.com/organizations/<org>/settings/installations`
3. Generate a private key on the App's settings page (Credentials, Key pairs, New key), store it and delete the file: `security add-generic-password -U -s <item> -a <org> -w "$(cat <file>.pem)"`
4. Run the installer with both numbers: `--app-id <App ID> --installation-id <installation ID>`.
   The App ID is on the App's settings page; the installation ID is the number that ends the installation page's address (in the list at the address in step 2, Configure beside the App opens that page). When the config exists already, write them there as `app_id` and `installation_id`.

### GitHub identity: a machine user (fallback)

1. Make a GitHub account for the factory, invite it at `https://github.com/orgs/<org>/people` and accept the invitation.
2. Signed in as it, make a fine-grained token at https://github.com/settings/personal-access-tokens/new with the org as resource owner, all repositories,
   repository permissions Contents, Issues and Pull requests: read and write, and organization permission Projects: read and write.
3. Store it; the command asks for it: `security add-generic-password -U -s <item> -a <org> -w`
4. Give it the Write role in the site repo, in each enabled repo and in the results repo, if one is named: `https://github.com/<repo>/settings/access`.
5. Give it the Write role on the board: the project's Settings, Manage access (`<url>/settings/access`).

The installer checks this account's role in the repos and on the board. It cannot check the token's own permissions.
Not tried on a live org: whether such a token may read the checks of a private repo. An App may.

### The Claude token

The login of an ordinary Claude Code session expires (`claude auth status` shows `loginExpiresAt`), and sessions started on it then
stop. The factory's sessions therefore use a long-lived token of their own:

1. Run `claude setup-token` in a terminal and sign in. It prints the token.
2. Store it; the command asks for it: `security add-generic-password -U -s agent-factory-claude-token -a claude -w`. Never put it in a file or a chat.

At the start of each session the factory reads the token from the keychain and passes it on as `CLAUDE_CODE_OAUTH_TOKEN`. It never logs
the token or writes it to a file. All sites on this Mac use the same one.

### When GitHub refuses the identity

- **The sign-in is refused.** For an App, check `app_id`, `installation_id` and the stored key. For a machine user, make a new token and store it.
- **The CI set-up of a repo is not shown.** Check the identity's repository permissions against the list above.

### Programs a build needs

The installer looks for them where the loop service looks: `~/.local/bin`, `/opt/homebrew/bin`, `/usr/local/bin`, `/usr/bin` and
`/bin`, except `git`, which `xcode-select` names (below). The shell's `PATH` does not count.

- **`python3` outside the home folder**, always: the factory's sandbox does not read one that resolves under it (`uv python install`,
  pyenv and asdf put theirs there). The installer names the path the service finds (`<found>`) and what it resolves to (`<real>`). Move `<found>`
  out of the way and install Python with Homebrew (https://brew.sh): `brew install python`
- **`git` outside the home folder**, always. The factory uses the git of the developer tools that `xcode-select` names, so a git from
  Homebrew does not replace one under the home folder. Install Apple's Command Line Tools if they are not there,
  `xcode-select --install`, then select them: `sudo xcode-select --switch /Library/Developer/CommandLineTools`
- **Claude Code**, always. A wrapper script named `claude` does not count. Install: `curl -fsSL https://claude.ai/install.sh | bash`
- **uv**, when an enabled repo has a `uv.lock`. Install it with Homebrew (https://brew.sh): `brew install uv`. A session's sandbox can
  also find this one by name, which it cannot do for a `uv` under the home folder.

### Dead-man check

It alerts when the loop stops. The installer does not ping it, so it stays "new" until the loop runs.

1. Make a check at https://healthchecks.io with a period longer than `poll_seconds` (twice that leaves room for one slow tick), and choose where it alerts (for Discord, see below).
2. Store its ping URL; the command asks for it: `security add-generic-password -U -s <item> -a <org> -w`

To go without: `dead_man_keychain_item: null` in the config.

For a second site, make its check in a healthchecks.io project of its own: a project's Discord connection covers all its checks, so the
alarm would otherwise arrive in the first site's channel.

To get this alarm in the Discord channel `needs-you`, which exists once the loop has run with the bot:

1. On https://healthchecks.io open the project, then Integrations. Under "Add More", at Discord, press "Add Integration", then "Connect Discord".
2. Discord asks for the server and the channel: choose the bot's server and `needs-you`, then Authorize. The new integration is switched on for every check of the project.
3. If the alarm went to another channel before, remove that older Discord integration from the same list. An integration keeps the channel it was made with.

### Discord bot

Alerts, the daily digest and the buttons. Without it, alerts are only lines in the loop's log. `<home>` is `bot` in the factory's home, `~/.agent-factory/bot` by default.
`<program>` is the folder of the installed plugin, `~/.claude/plugins/cache/agent-factory-dev/agent-factory/<version>`; `factory --version` prints the version. The installer prints this command with both filled in.

- New bot; do the clicks it prints: `FACTORY_BOT_HOME=<home> <program>/bin/factory-bot setup --replace --guild <server ID> --owner <your user ID>`
- A bot that has its home elsewhere, with no folder at `<home>` yet; `<parent>` is the folder above it: `mkdir -p <parent> && ln -s <bot home> <home>`
- The loop refuses settings that other users can read: `chmod 600 <file>`, where `<file>` is `bot.json` in `<home>`.

The bot makes the site's channels on its server, in one category. The site config's `discord` holds the names; with `category: null` the category has the org's name:

| Channel | What is posted there | Mentions the owner |
|---|---|---|
| `needs-you` | A ticket that is Blocked or needs a Rethink, and when the factory cleared it by itself; Claude does not answer, and works again | yes, when something waits for them |
| `daily` | The daily digest | no |
| `controls` | The buttons Pause, Start and Status, the replies to every button, "the factory is back" | no |

- **Place.** The category goes to the top of the list when it is made. After that it stays where people put it.
- **"The factory is back"** is posted only when it was off for at least `back_after_seconds`. A press that Discord kept gets its own reply after any gap.
- **Old channels.** The bot moves every channel whose name is listed under `archive`, text or voice, except the site's own, into the category `archive_category`. It never deletes one. To take a channel out again, remove its name from the list first.
- **Dragged out.** A channel of the site that is in no category at all is still used. In another category it is not, and a new one is made.
- **Permission.** The bot needs Manage Channels, which its invite link asks for. Without it, it says so on the message with the buttons and in the loop's log, and posts to the channels it finds.
- **A config without `discord`** still works: one channel, named after the org, gets everything.

### Board, repos and service

- **GitHub's own project workflows** and a few view settings cannot be changed through the API. The installer prints the address and the setting of each.
- **Repos.** Name at least one under `enabled_repos` in the config.
- **One service per Mac.** When the service is set up for another org, loaded or not, the installer leaves it. To switch it: `factory service install <org>`. The other site's loop then stops: its tickets wait, and its alarm, if it has one, goes off.
  Sites that have run on one Mac also share its event log, which does not name the org. The week summary, the daily digest and the results page (which may be public) of one site then count the other's work too, two tickets with the same number are counted as one, and a site sends no digest on a day when another one already did.
  `factory status <org>` reports the Mac's one service, also when it runs another org; its `loop` line is about `<org>` alone.
- **Newer code.** `factory status <org>` says when the service runs another version than the program it is asked of. The service keeps its copy until it is [updated](#update).

## Update

In a terminal, get the newest version of the plugin, then make the service run it:

```sh
claude plugin update agent-factory@agent-factory-dev
factory update <org>
```

The first command changes nothing for the running service. When it says that the plugin is at the latest version already, there is nothing newer.
Claude Code sessions that are open use the new version of the two skills after a restart. A factory that was set up from a clone, without the plugin, is
updated in the same way once the [plugin is installed](../README.md#install).

The second command replaces the program that the service runs, and puts the previous one back when the new one is not healthy.
It needs a service that runs. The first installation, and a service that was stopped, need `factory service install <org>`.

1. **Test.** It makes the new copy and tests it while the old one works: the copy reads the site's settings, finds its stages and sets up a
   Claude session for an enabled repo, up to the point where Claude would be called. When this fails, the command says why and nothing has changed.
2. **Switch.** The service runs the new copy. A Claude session that is running goes on, and the new copy takes its result.
3. **Watch.** The new copy is accepted after a pass of the loop in which the settings and the board were read and nothing failed, and after a
   second test of the session set-up. On a paused site such a pass works on no ticket, and the output says so.

The command shows this until it is over, which takes minutes at most when all is well. It exits with 0
when the new copy is accepted. The watch does not need the command or the terminal: it is a launchd job of its own,
`com.agent-factory.update`, which is started again when it is killed and removes itself at the end.
`factory status <org>` says in its line `update` how the last update stands.

| What happens | What the factory does |
|---|---|
| The new copy does not start, ends, or gives no sign of life for 25 minutes, longer than any one step of a pass takes, or a pass of it is not over after 100 minutes | The previous copy runs again. `factory status` and `~/.agent-factory/logs/update.log` say why |
| A pass of the new copy fails, or it cannot set up a session | The same. A failure that the previous copy had too, in its last pass before the switch, does not count |
| GitHub, Discord, a package server or the network is down | No return: the new copy stays and the watch goes on. After 45 minutes the command ends with "not confirmed" and exit code 1. The new copy is still accepted by itself after its first good pass |
| The Mac restarts or the user logs out before the new copy is accepted | The next login starts the previous copy, and `factory status` says that the update was cut short. Run the update again |
| The previous copy cannot be put back | `factory status` says so with the reason, and it is tried again every minute |
| `factory service install` or `factory service stop` is run during the watch, also from an older version | The update ends, and that command decides what runs |

After a return, the `factory` command is the new version and the service runs the previous one, as `factory status <org>` says. Run `factory update <org>` again
when the reason it gave is gone, or after the next version of the plugin.

A version without the command `factory update` leaves no result of its passes, so an update from it has nothing to compare with: each failure counts, also one
that the old version had too, such as a ticket that fails at every pass. The message says so. The way round is `factory service install <org>`, which has neither the test nor the watch.

The watch has a limit: the new copy's own code tests and judges the new copy, so a fault in just that code can go unseen. Until the
acceptance, a logout or restart still brings the previous copy back; after it, a fault that shows up later is not noticed here.

Until the new copy is accepted, a login always starts the previous one. The update itself changes nothing in the settings on GitHub, on the board or in the
event log; the new copy works on tickets as usual while it is watched. To go back by hand later, run the update from an earlier copy: `~/.agent-factory/v1/service/<copy>/bin/factory update <org>`, where `<copy>` is
one of the folders there whose version has this command.

## The first ticket

After `factory start`, file an Idea. The factory scores it, turns it into a ticket with checks, and builds it:

```sh
factory idea file <org> --title "<what changes>" --what "<the behaviour wanted>" --why "<who needs it>" \
  --target-repo <org>/<repo> --impact 3 --confidence high --size S
```

With these scores the Idea goes straight on to be shaped. With lower ones it waits in Backlog, is parked, or is added to the repo's
`Chores` ticket. A ticket that is already written in full can [go to Ready instead](try-it.md#set-it-up). `factory status <org>` shows where the work is. A move can take up to `poll_seconds`, 5 minutes in a
new config.

## Working on the factory itself

Only a change to the factory's own code needs a clone. There the commands are `bin/factory`, `bin/factory-bot` and `bin/factory-login`. `bin/factory update <org>` and
`bin/factory service install <org>` take the commit that is checked out; `bin/factory service install <org> --commit <commit>` takes another one, without the test and the watch.

Tests: `tests/run-all.sh --noclaude test_install`.
