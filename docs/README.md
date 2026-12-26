# Layout

## The six parts

The code is in six folders at the top of the repository. The three on the left of the picture do the work from the Ready gate to Done; the three on the right feed it, report on it and set it up. The colours only tell the two groups apart.

<picture>
  <source media="(prefers-color-scheme: dark)" srcset="images/parts-dark.svg">
  <img src="images/parts-light.svg" width="640" alt="Six parts. The factory itself: delivery, the Ready gate and then claim, build, check and merge; control, with the loop, time limits, pause and blocked tickets; github, everything that talks to GitHub. Around it: ideas, from raw idea to a ticket for the Ready gate; reports, with Discord messages and daily and weekly results; setup, with the installer and the project board.">
</picture>

"The loop" is the background service, which looks at the board every few minutes and does the next step for each ticket that has one. Discord is optional: without it, messages are only in the factory's log. The weekly results are a page that the factory adds by pull request to a repository of the owner's choice; it is off until one is chosen. The limits and rules are settings in `factory/config.yaml` in the `factory-site` repository, and a change to them takes effect without a restart.

## Folder map

| Folder | What is in it |
|---|---|
| `delivery/` | Ticket to merged code: the Ready gate, claim, build, check, tests, merge |
| `control/` | The loop, pause, time limits, blocked tickets, people's moves, history, settings |
| `github/` | Everything that talks to GitHub |
| `ideas/` | Raw idea to clear ticket: filing, triage, shaping |
| `reports/` | Discord, the daily summary, measurements |
| `setup/` | The installer, and the code that creates the board |
| `bin/` | The commands. `factory` is the program; `factory-bot` sets up the Discord bot, and `factory-login` signs one repository's sessions in when there is no Claude token |
| `lib/` | [Helpers](../lib/README.md) that the six parts share: the sandbox, the Discord messages, locks |
| `core/` | The names the program works by, in `ontology/`: states, allowed moves, ticket types |
| `agents/` | The instructions each Claude session gets |
| `skills/` | Two skills for the owner's own Claude sessions: hand over ideas, rethink a ticket |
| `templates/` | Files the installer fills in |
| `bot/` | The connection to Discord, for messages and buttons |
| `changes/` | What changed since the last release, one [small file](../changes/README.md) per change |
| `docs/` | This documentation |
| `tests/` | The tests, those of the six parts in `tests/factory/`. `tests/run-all.sh` runs them; [ci.md](ci.md) says what runs where |
| `tools/` | Scripts the automatic tests on GitHub use; `release.py` also [prepares a release](releasing.md) |
| `.github/` | The workflows of those tests |
| `.claude-plugin/` | What makes the repository a Claude Code plugin |

`v1` in a path under the factory's home, as in `~/.agent-factory/v1/` and `events/v1.jsonl`, is part of the name of the folder or file, not a release number.

## How the parts fit

`control/` and `delivery/` are the core. They load without `ideas/`, `reports/` and `setup/`, and `tests/factory/test_layout.py` fails when they (or `github/`, which they build on) import from one of those. The loop and the command line find stages and commands by looking in the `stages/` and `cmd/` folders of the six (listed once, in `control/__init__.py`), so no stage or command has to be listed. One job of the core still hangs on `reports/`: the alerts stage calls `end_outage` (`control/blocks.py`), which ends a Claude outage that no session ends. What the core and another folder both need goes in the core: `config.refinement_on`, `contracts.span`, `control/board_fields.py`.

| What | Where | Rule |
|---|---|---|
| Commands | `<folder>/cmd/<name>.py` | One file per command: a `help` line and `run(args) -> int`. `my_cmd.py` is `factory my-cmd`. `factory --help` lists what is there. No two folders may have a command of one name; the same goes for stages. |
| Stages | `<folder>/stages/<name>.py` | One file per stage: `handles = [<Status names>]` and `run(ctx, item)`, and hooks for work that belongs to no state (`on_tick`, `on_start`, `on_event`). Two stages may not handle one state. How they connect: [pipeline.md](pipeline.md). |
| Contracts | `control/contracts.py`, `delivery/runner.py`, stubs in `tests/factory/stubs.py` | What a stage is called with, the data it leaves for the next, and how it runs a Claude session. |
| GitHub areas | `github/<area>.py`, fake in `tests/factory/fakegh/<area>.py` | One module per area. Code reaches GitHub only through `github.client()`. |
| Ontology | `core/ontology/<topic>.yaml`, read by `control/ontology.py` | Names come from here. |
| Status | `control/status.py` | `set_status(item, to, why)` is the only code that writes Status. It checks the move against the ontology, writes Status, `Code status` and Since, and writes one event. An illegal move raises. While it writes, a record of the move is in `$AGENT_FACTORY_HOME/events/v1.moving/<org>/`; the loop finishes a move that a kill cut short from it. |
| Site | `control/site.py` | `Site(org)`: the config in `<org>/factory-site` at `factory/config.yaml`, and `core(cfg)`, the GitHub client signed in as it says. |
| Loop | `control/loop.py`, `control/service.py` | See below. |
| Triage | rules in `ideas/triage.py`, stage in `ideas/stages/triage.py`, prompt in `agents/roles/triager.md` | The model judges and scores; code computes Value and routes. `factory triage --dry-run --from-file ideas.jsonl` shows where the ideas of a file would go and writes nothing; use it to tune the `triage` group of the site config. `refinement: off` in the site config switches triage and shaping off. |
| Tickets by hand | `delivery/cmd/ticket.py` | `factory ticket file <org> --title T --type Fix --priority p2 --size S [<path>]` puts a hand-written ticket through the Ready gate and into Ready. The gate runs first: a refused ticket is not filed. It works with refinement off. |
| Owner's skills | `skills/braindump/`, `skills/rethink/`; `factory idea search`, `factory idea show`, `factory drop` | The session sees what the commands print and hands over one drop file. It never holds a token and never writes to GitHub. |
| Events | `control/events.py` | `write(...)` appends one event per call to `$AGENT_FACTORY_HOME/events/v1.jsonl` in the ontology's event schema. |
| Telemetry | `reports/telemetry.py` | Metrics from the events, for `factory summary --week` and the weekly results page. See [telemetry.md](telemetry.md). |
| Discord | stage in `reports/stages/alerts.py`, digest in `reports/digest.py` | Posts one alert per entry into Blocked or Rethink, a "cleared" when code clears outside-down, one alert when Claude is down and one when it works again, and a digest each day at `digest_time` (on `digest_weekday` also the Ideas that only a person can move to Shaping, the Parked list and the week's metrics); nothing else by itself. It uses the token in the bot's home (`$AGENT_FACTORY_HOME/bot`, which may be a link to it; the launchd job does not pass `FACTORY_BOT_HOME`; see `bot/README.md`) and posts to the site's own channels, which the site config's `discord` names and the bot makes when they are missing (`SiteChannels` in `lib/notify.py`; table in `docs/install.md`). Only `needs_you` mentions the owner. Without a bot, alerts are only in the loop's log. What a person reads on Discord or on a ticket uses plain words and no tables; `tests/factory/words.py` checks every text the tests produce for words of the code's own. |
| Discord buttons | `reports/buttons.py`, stage in `reports/stages/bot.py`, connection in `bot/gateway.py` | Pause, Start and Status on one message in the channel `controls`; Pause and Start run what `factory pause` and `start` run; Status says in a few words what `factory status` tells. Retry (Blocked to Ready) and Drop (closes the issue as not planned) on the alerts, done at the next tick while the item still waits; the result is posted in `controls`. The stage also makes the site's channels and moves old ones into the archive. Only the `owner` of `bot.json` may press. The loop hears them on its own outbound connection, also while paused. A press made while the loop was down is not carried out: the channel says so once the loop is back. |

## The loop

| Command | What it does |
|---|---|
| `factory run [<org>] [--once]` | The loop. Each tick (`poll_seconds`): read the config from the site repo, run one tick of the pipeline ([pipeline.md](pipeline.md)), ping the dead-man URL. One per org; a second one exits 1. |
| `factory pause` / `factory start` | Commit `paused: true` / `false` to the config. The next tick obeys. A paused loop still pings, and only hooks marked `when_paused` run. |
| `factory --version` | The version, from `.claude-plugin/plugin.json`. |
| `factory status` | The version and identity of the copy that runs, and whether it differs from the program that is asked; `paused` as it is on GitHub, the loop's last tick on this Mac, the launchd job, how the last update stands, the board's counts. |
| `factory service install [<org>] [--commit <commit>]`, `status`, `stop` | The launchd job `com.agent-factory.loop` that keeps `factory run` alive. It runs from `$AGENT_FACTORY_HOME/v1/service/agent-factory-<commit>`, a copy of the files of that commit (default: the one checked out) that `install` makes once, so changes in a checkout never reach it. In a folder without git, or inside another repository, the copy is of the program's files, and the start of their sha256 takes the place of the commit; `--commit` needs a checkout. To move to newer code, use `factory update`. Older copies are kept. After `stop` it stays off, also at the next login, until `install`. Log: `$AGENT_FACTORY_HOME/logs/loop-service.log`. |
| `factory update [<org>]` | Replaces the copy that the service runs by the program it is started from, and puts the previous copy back when the new one is not healthy ([install.md](install.md#update)). `control/update.py` says what holds when it is killed half-way. |

`<org>` may be left out once this Mac knows one org.

- **State.** All of it is on GitHub. `$AGENT_FACTORY_HOME/v1/config/<org>.yaml` is a copy of the last good config, needed because the sign-in settings are in the config itself. It is also what gives this Mac a site for the org: without it, no command signs in there, and each says to run `factory install <org>`. If the copy's sign-in stops working, `factory service install <org>` makes it again. The event log, and the record of a Status move while it is being written, are on this Mac only.
- **Claude login.** Sessions use the long-lived Claude token in the keychain ([the install guide](install.md#the-claude-token) says how to store it). `factory install` requires the token: while it is missing, the step stays listed and the exit code is 1. Without one, each repo's area needs a login of its own: `<program>/bin/factory-login ~/.agent-factory/v1/areas/<owner>__<repo>`; the ticket that stops for it names the area's folder, and `<program>` is [the plugin's](install.md#discord-bot).
- **Awake.** While the loop runs and is not paused it holds off the Mac's idle sleep (`caffeinate -i`). A closed lid or an empty battery still puts the Mac to sleep; that time counts towards no time limit ([pipeline.md](pipeline.md)).
- **A kill anywhere is safe if stages are.** The next loop reads the board again and calls the stage again, so a stage must be safe to call twice on one item.
- **Which cards.** Only issues of the site repo. The board may hold other repos' issues; the loop leaves them alone.
- **What a pass leaves.** Beside the text for `factory status`, the loop writes the facts of its last pass (`new_facts` in `control/loop.py`): whether the settings and the board were read, the number of stage calls, and each failure, with those of the program's own apart from those of GitHub or the network. `factory update` judges a new copy by them.
- **When a tick fails.** A config that does not validate, a new sign-in that does not work, or a board that cannot be read: no item is worked and no ping is sent, so the dead-man check raises the alert. (With an unreadable board the `on_tick` hooks still run.) One failing item is logged and the others go on.

Tests: `tests/run-all.sh --noclaude skeleton` (also `ontology`, `contracts`, `loop`).
