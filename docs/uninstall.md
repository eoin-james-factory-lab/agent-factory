# Remove a site

This page takes the factory out of a GitHub org and off a Mac. There is no uninstall command: the steps are done by hand.
It lists what [`factory install`](install.md), the owner's steps of that page and the running loop make or change.

- `<org>` is the GitHub org. `<home>` is the factory's home on the Mac: `~/.agent-factory`, or `$AGENT_FACTORY_HOME`.
- The commands need the [`factory` command](../README.md#install) and the `gh` login of an owner of the org.
- Work from the top. Section 1 alone stops all work and leaves GitHub and Discord as they are.
- Deleting on GitHub or in Discord is permanent.
- The install reuses a repo, project, issue type, issue field or channel that already has one of its names. Delete only what the factory
  made. Keep what existed before, and put it back from the files saved before the install ([install guide](install.md)).

Before anything is removed, note the keychain item names in `factory/config.yaml` of the site repo (also in `<home>/v1/config/<org>.yaml`),
and `enabled_repos` and `results_repo` there.

## 1. Stop the factory

A Mac has one loop service. To see which org it works for:

```sh
plutil -extract ProgramArguments.4 raw ~/Library/LaunchAgents/com.agent-factory.loop.plist
```

If it prints another org, do steps 1, 2 and 4 only, and follow the part of section 7 for a Mac that keeps another site.

1. `factory pause <org>`. No new work starts.
2. Wait until `pgrep -fl delivery/session.py` prints nothing. A running Claude session finishes first.
3. `factory service stop`, then move the plist out of `~/Library/LaunchAgents`.
4. Straight after, remove the check on https://healthchecks.io, or pause it. It raises an alarm once pings stop. Pausing it while the
   loop still runs does not last: the next ping resumes it, and a paused factory still pings.

| What | Take it out | If it is left |
|---|---|---|
| `com.agent-factory.loop`, the launchd job | `factory service stop` | It keeps the loop running, also after a login or a crash |
| `com.agent-factory.update`, the launchd job that watches an update | It removes itself when the update is over, and `factory service stop` ends an update that is not | It ends at the next logout |
| `com.agent-factory.loop.plist` in `~/Library/LaunchAgents` | Move it elsewhere after the job is stopped | Nothing runs: `service stop` marks the job disabled. launchd keeps that mark, which `factory service install` clears |
| `healthchecks.io check` | Remove it on https://healthchecks.io | It alerts that the factory is down |
| `Discord integration` of the check | In the healthchecks.io project, Integrations: remove the Discord entry, unless other checks of the project use it | Other checks of that project keep posting to the channel |

## 2. The repos the factory worked in

The running loop adds these to the enabled repos and the results repo.

| What | Take it out | If it is left |
|---|---|---|
| `factory/<number>` branches and their pull requests | An open pull request: `gh pr close <pr> --repo <org>/<repo> --delete-branch`. Every other such branch, merged ones too: delete it on the repo's Branches page | Open pull requests stay open and nothing works on them. Merged work stays in the history; `git revert` undoes a commit |
| `factory/results-<date>` branches and their pull requests, in the results repo | The same | The same |
| `RESULTS.md` in the results repo | In a pull request, remove the sections the factory added. Delete the file only if the factory created it | It stays as a page that is no longer updated |

## 3. The org

| What | Take it out | If it is left |
|---|---|---|
| `factory-site`, the site repo | `gh repo archive <org>/factory-site` keeps every ticket, read-only, and stops its workflow. To delete: the repo's Settings, Danger Zone. A site repo that existed before the install is not deleted: keep it and use the next three rows | Tickets stay. The form check still runs on each new or edited issue and uses Actions minutes |
| `factory/config.yaml` in the site repo | Goes with the repo. In a repo that stays in use, delete the file | Nothing reads it once the loop is stopped. It holds no secret |
| `.github/ISSUE_TEMPLATE/dump.yml`, `.github/ISSUE_TEMPLATE/idea.yml`, `.github/ISSUE_TEMPLATE/research.yml`, `.github/ISSUE_TEMPLATE/fix.yml`, `.github/ISSUE_TEMPLATE/feature.yml` | Go with the repo. In a repo that stays in use, delete the files the factory added, and restore from git history a file it overwrote | New issues are still offered these forms |
| `.github/workflows/issue-form-check.yml` | The same | It comments on issues that leave a section of their form empty |
| `Factory Site`, the project | `gh project list --owner <org>`, then `gh project close <number> --owner <org>` (it can be opened again) or `gh project delete <number> --owner <org>`. A project that existed before the install: keep it and use the rows below for a project that is kept | A board that nothing moves. A later install stops at a closed project of this name until it is reopened or renamed |
| `Status` options, on a project that is kept | In the project's settings, set the options saved before the install. Move items off an option before removing it | The factory's columns stay |
| `Since`, `Rounds`, `Code status`, `Worker`, `Target repo`, project fields | Go with the project. On a project that is kept: project settings, the field, Delete field, only for a field the factory added | Unused fields with their last values |
| `Funnel`, `Refine`, `Factory`, `Waiting on you`, `Stuck`, `Done this week`, `Queue`, views | Go with the project. On a project that is kept: the view's tab menu, Delete view. A view of one of these names that existed before: keep it and set its layout, filter, fields, sort, grouping and columns back | Views with the factory's filters |
| `Built-in workflows` of the project, turned off by hand during the install | Only on a project that is kept: its Workflows page, turn them on again | GitHub no longer closes or moves items on that board by itself |
| `Items` and shown issue fields on a project that is kept | Archive or remove the site repo's items from the project. In the project's settings, remove issue fields the factory added to it | The factory's tickets and columns stay on the board |
| `Dump`, `Idea`, `Research`, issue types | Org Settings, Planning, Issue types: Disable hides a type and can be undone; Delete is permanent. A type that existed before the install: keep it and set the saved description back | Every repo of the org offers them on new issues |
| `Bug`, `Feature`, GitHub's own issue types | Do not delete. Edit each and set the saved description back; disable one that was disabled before the install | The factory's descriptions stay |
| `Size`, `Block reason`, `Source`, `Impact`, `Confidence`, `Value`, issue fields | Org Settings, Planning, Issue fields, Delete. This removes their values from every issue for good. A field that existed before the install: keep it, remove the added options, and set the saved option order and description back | Every issue of the org offers them |
| `Priority`, an issue field GitHub makes by itself | Do not delete one that existed before. Edit it: rename `p0`, `p1`, `p2`, `p3` back to Urgent, High, Medium, Low (values on issues are kept) and set the saved option order and description back. One the factory created: delete it as above | Priorities are shown as p0 to p3, with the factory's description |

Issue types and fields can also be deleted from the command line, and an issue type or `Priority` set back. Run these where the files saved
before the install are, and check each id against its name first:

```sh
gh api orgs/<org>/issue-types --jq '.[] | [.id, .name] | @tsv'
gh api orgs/<org>/issue-fields --jq '.[] | [.id, .name] | @tsv'
gh api -X DELETE orgs/<org>/issue-types/<id>
gh api -X DELETE orgs/<org>/issue-fields/<id>
# Set back an issue type that existed before, such as Bug
jq '.[] | select(.name == "<name>") | {name, description, color, is_enabled}' issue-types-before.json |
  gh api -X PUT orgs/<org>/issue-types/<id> --input -
# Set back Priority: its description, and the names, colours and order of its options
jq '.[] | select(.name == "Priority") | {description, options: [.options[] | {id, name, color, priority} + (if .description then {description} else {} end)] | sort_by(.priority)}' issue-fields-before.json |
  gh api -X PATCH orgs/<org>/issue-fields/<id> --input -
```

Comments, assignees, sub-issue links, blocked-by links and field values that the factory wrote are on the site repo's issues and go or stay with that repo.

## 4. The factory's identity

A site has an App or a machine user, named by `identity` in the config. Remove every one that was set up, also one the config no longer names.

| What | Take it out | If it is left |
|---|---|---|
| `App installation` | `https://github.com/organizations/<org>/settings/installations`, Configure beside the App, Uninstall | The App keeps write access to the repos for whoever holds its private key |
| `GitHub App` and its private keys | `https://github.com/organizations/<org>/settings/apps`, the App, Advanced, Delete GitHub App | The registration and its keys stay and the App can be installed again |
| `machine user` membership | `https://github.com/orgs/<org>/people`, remove it from the org | It keeps its access to the repos and the board |
| `machine user token` | Signed in as the machine user: `https://github.com/settings/personal-access-tokens`, delete it. An org owner can revoke it at `https://github.com/organizations/<org>/settings/personal-access-tokens/active` | It works until it expires |
| `Write role` of the machine user, on repos and the board | Goes with the membership. A role given without membership: the repo's Settings, Collaborators; the project's Settings, Manage access | The machine user can still write there |
| `machine user` GitHub account, if it was made for this site alone | Signed in as it: Settings, Account, Delete account. Keep it if another org uses it | A GitHub account that nothing uses |

## 5. Discord

| What | Take it out | If it is left |
|---|---|---|
| `needs-you`, `daily`, `controls`, channels, or the one channel `<org>` of a config without `discord` | In Discord, Delete Channel, for a channel the factory made. The messages and buttons go with it | History stays. The buttons get no answer |
| `<org>` category, moved to the top of the server's list | Delete Category, once it is empty, if the factory made it | An empty or unused group at the top |
| `Archive` category, with the old channels listed under `discord.archive` | Drag each channel back to where it was, then delete the category if the factory made it | The old channels stay in it |
| `Discord bot` in the server | Member list, the bot, Kick, unless another site uses the same bot | It stays with the permission to manage channels |
| `Discord application` and its token | https://discord.com/developers/applications , the application, Delete App | The token keeps working |

A bot and application that other sites or tools use stay. The names of channels and categories are those of `discord` in the site config.
Sites that share a server have `needs-you`, `daily` and `controls` channels of the same names. Delete only this site's: those in the category
named by `discord.category` (after the org when that is `null`). One that was dragged out of every category is still used, so delete it
too if it was this site's. The one channel `<org>` of a config without `discord` is found by its name, wherever it is.

## 6. Keychain

Use the item names noted from the config. The commands below have the names the installer writes.

| What | Take it out | If it is left |
|---|---|---|
| `.pem` file of the App's private key, downloaded during the install | Delete it, if it is still there | A usable key lies on the disk |
| `agent-factory-app-key-<org>` | `security delete-generic-password -s agent-factory-app-key-<org> -a <org>` | The App's private key stays on the Mac |
| `agent-factory-machine-user-<org>` | `security delete-generic-password -s agent-factory-machine-user-<org> -a <org>` | The token stays on the Mac |
| `agent-factory-healthchecks-<org>` | `security delete-generic-password -s agent-factory-healthchecks-<org> -a <org>` | The ping address stays on the Mac |
| `agent-factory-claude-token`, the Claude token | `security delete-generic-password -s agent-factory-claude-token -a claude`, only when no other site uses it | A long-lived Claude token stays usable on this Mac |

## 7. The Mac

First, for each area that `factory-login` signed in: `CLAUDE_CONFIG_DIR=<area>/.factory/config claude auth logout`. It does not work
once the folder has moved. Then, when no other site uses `<home>`, move the whole folder elsewhere.

On a Mac that keeps another site, move only `v1/config/<org>.yaml`, `v1/discord/<org>.json`, `v1/locks/loop-<org>.lock`, the folders
`v1/areas/<org>__*` and the session folders that `grep -l '<org>/' <home>/v1/sessions/*/job.json` lists, each with the file
`<folder>.shown.json` beside it, if there is one. If another org's name ends in this one's, check that each folder listed is this site's.
A session whose text names no repo of the org is not listed, which can happen to the scoring of an Idea: its folder stays, with the text
it read. `events`, `logs`, `drop`, `v1/service` and `v1/update` are shared by the sites and stay. A file in `drop` names its org.

| What | Take it out | If it is left |
|---|---|---|
| `Claude Code`, if installed for the factory | Only when nothing else uses it: https://code.claude.com/docs/en/setup#uninstall-claude-code . Sign areas out first (above) | The program stays on the Mac |
| `Homebrew Python`, if installed for the factory | Only when nothing else uses it: `brew uninstall python`. Put back a `python3` that was moved out of the way for it | Python stays on the Mac |
| `Command Line Tools`, if installed or selected for the factory | Select the developer tools used before: `sudo xcode-select --switch <folder>`, or `sudo xcode-select --reset` for the default | The Mac keeps using their git |
| `uv`, if installed for the factory | Only when nothing else uses it: `brew uninstall uv` | The program and its cache stay on the Mac |
| `v1/config`, a copy of each site's config | Move `<org>.yaml` | `factory` commands with no org named still take it into account |
| `v1/service`, the copies of the code that the loop ran | Move the folder | Disk space |
| `v1/update`, the record and the launchd files of the last update | Move the folder | Nothing |
| `v1/areas`, one folder per repo with Claude's settings, clones and a package cache | For an area that `factory-login` signed in, first `CLAUDE_CONFIG_DIR=<area>/.factory/config claude auth logout`. Then move the folders | Copies of the repos, and any such sign-in, stay on the Mac |
| `v1/sessions`, one folder per Claude session with ticket text, output and a copy of the repo | Move the folder | Copies of private code stay on the Mac |
| `v1/discord`, what the bot remembers per org | Move `<org>.json` | Nothing |
| `v1/locks`, `v1/machine` | Move them | Nothing |
| `events`, the history of every move | Move it, or keep it as the record | Nothing |
| `logs` | Move it | Nothing |
| `drop`, Ideas that sessions handed over | Move it | Ideas not yet filed stay unfiled |
| `bot`, the folder with `bot.json` | Move it. A link: remove the link. Move the folder it leads to only if nothing else uses that bot | The bot's token stays on the Mac |
| `factory-prepare-*` folders in the per-user temp folder | Removed after each use. macOS clears one that a crash left | Disk space |
| `af-*` folders in `/private/tmp`, the temp folder of a checker session | Removed after each session. macOS clears one that a crash left | Disk space |
| `agent-factory`, the Claude Code plugin, when no other site uses it | After section 1: `claude plugin uninstall agent-factory@agent-factory-dev`, then `claude plugin marketplace remove agent-factory-dev`. Then move the folder `~/.claude/plugins/cache/agent-factory-dev`, which Claude Code may leave | Its two skills stay in Claude Code. Nothing runs by itself |
| `factory`, the line in `~/.zshrc` | Delete the line that begins with `factory()` | The command stays in new terminals and fails once the plugin's folder is gone |
| `admin:org`, `project`, `workflow`, scopes of the `gh` login | Last of all: `gh auth refresh --remove-scopes admin:org,project,workflow`, naming only those added for the factory | The login keeps these rights |
