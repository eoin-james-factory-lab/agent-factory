"""Set up a site: `factory install <org>` (docs/install.md). Runs as the org's owner, with their own `gh` login.

Order: owner steps, site repo, site config, board, access and readiness, loop service. Each part looks first and changes only what
is missing, so a run that was cut short or left steps by hand is simply run again. Without a working GitHub identity nothing is
changed. The Discord bot and the dead-man check are optional: the loop runs without them, but tells nobody, so they do not fail a run.
A new config is `paused: true`, so nothing is worked before `factory start`. An existing config is never edited.
"""

import re
import shlex
import shutil
import stat
from pathlib import Path

from bot.core import read_json
from control import board_fields, config, loop, service, site
from delivery import readiness, session
from github import core, files, projects
from github.core import GHError
from github.owner import OwnerCore
from lib import sandbox, wall
from setup.boardbuild.fields import Creates, Unsettled
from setup.cmd import board

TEMPLATE = service.ROOT / "templates" / "site-config.yaml"
APP = "app"  # config `identity`; the other is a machine user
MISSING = 404  # lint: ok HTTP not found
GRAPHQL, SERVER_ERROR, TOO_MANY = 200, 500, 429  # lint: ok HTTP
PAGE = 100  # lint: ok GitHub's largest page

# What only a person can do. docs/install.md holds the same commands and addresses
# (tests/factory/test_install.py compares them).
PERMISSIONS = "Contents, Issues and Pull requests: read and write"
WRITE = ("contents", "issues", "pull_requests", "organization_projects")  # GitHub's names of the App permissions in the first step
READ = ("checks", "statuses")
STEPS = {
    "app": (
        "Make the factory's GitHub App at https://github.com/organizations/{org}/settings/apps/new : any free name and Homepage URL; webhook off; repository permissions "
        + PERMISSIONS
        + ", Checks and Commit statuses: read; organization permission Projects: read and write; installable only in this org. Then Install App, "
        "All repositories. Its App ID is on its settings page, the installation ID is the number that ends the installation page's "
        "address. {ids}"
    ),
    "app-ids-new": "Give both when you run this again: `--app-id <App ID> --installation-id <installation ID>`.",
    "app-ids-old": "Write both as `app_id` and `installation_id` in {config}",
    "app-key": (
        "On the App's settings page (Credentials, Key pairs, New key), generate a private key and store it: "
        '`security add-generic-password -U -s {item} -a {org} -w "$(cat <file>.pem)"`. Then delete the file.'
    ),
    "app-refused": "GitHub refuses the App's sign-in ({why}). Check `app_id`, `installation_id` and the key in the keychain item {item}.",
    "claude-program": (
        "Install Claude Code, which runs the factory's sessions: the loop service finds no `claude` program in {places} "
        "(a wrapper script does not count). Run `curl -fsSL https://claude.ai/install.sh | bash`"
    ),
    "home-python3": (
        "python3 is under the home folder, which the factory's sandbox does not read: the loop service finds {found}, which is {real}. Move that "
        "first path out of the way and install Python with Homebrew (https://brew.sh): `brew install python`"
    ),
    "home-git": (
        "git is {real}, under the home folder, which the factory's sandbox does not read. Use the git of Apple's Command Line Tools: install them with "
        "`xcode-select --install` if they are not there, then select them: `sudo xcode-select --switch /Library/Developer/CommandLineTools`"
    ),
    "uv": (
        "Install uv: a build installs the packages of {repos} with it (there is a uv.lock), and the loop service finds no uv in "
        "{places}. With Homebrew (https://brew.sh), run `brew install uv`"
    ),
    "claude": (
        "Give the factory's sessions a Claude login of their own: run `claude setup-token` and sign in, then store the token it prints "
        "(the command asks for it): `security add-generic-password -U -s " + session.CLAUDE_ITEM + " -a claude -w`"
    ),
    "token": (
        "Make a GitHub account for the factory, invite it at https://github.com/orgs/{org}/people and accept the invitation signed in as it. "
        "Then, still as it, make a fine-grained token at "
        "https://github.com/settings/personal-access-tokens/new : resource owner {org}, all repositories, repository permissions "
        + PERMISSIONS
        + "; organization permission Projects: read and write. Store it (the command asks for it): "
        "`security add-generic-password -U -s {item} -a {org} -w`"
    ),
    "token-refused": (
        "GitHub refuses the machine user's token ({why}). Make a new one and store it: "
        "`security add-generic-password -U -s {item} -a {org} -w`"
    ),
    "member": "Invite {login} to the org at https://github.com/orgs/{org}/people , and accept the invitation signed in as {login}.",
    "app-permissions": (
        "The App lacks permissions: {missing}. Add them in its settings, then accept the change at "
        "https://github.com/organizations/{org}/settings/installations"
    ),
    "app-repo": "The App is not installed on {repo}. Give it all repositories at https://github.com/organizations/{org}/settings/installations",
    "user-repo": "The machine user cannot write to {repo}. Give it the Write role at https://github.com/{repo}/settings/access",
    "board": (
        "The factory's identity cannot read the board ({why}). Give it the organization permission Projects: read and write; "
        "a machine user also needs the Write role in the project's settings."
    ),
    "board-role": "The machine user cannot change the board: give it the Write role at {url}/settings/access",
    "readiness": "GitHub refuses to show the CI set-up of {repo} ({why}). Check the identity's repository permissions.",
    "repos-new": "Name a repo the factory may work in: add `--repo <owner>/<name>` when you run this again.",
    "repos": "Name at least one repo the factory may work in, under `enabled_repos` in {config}",
    "differs": "The site config exists and is not changed here, but these options differ from it: {keys}. Change them in {config}",
    "dead-man": (
        "Make a check at https://healthchecks.io that alerts you when the factory stops. The loop pings it every {poll} seconds, so choose a "
        "longer period (twice that leaves room for one slow tick). Store its "
        "ping URL (the command asks for it): `security add-generic-password -U -s {item} -a {org} -w`{without}"
    ),
    "dead-man-without": ". To go without: `dead_man_keychain_item: null` in {config}",
    "discord": (
        "Set up the Discord bot and do the clicks this prints: `FACTORY_BOT_HOME={home} {program}/bin/factory-bot setup --replace --guild <server ID> "
        "--owner <your user ID>`. If the bot already has a home elsewhere, link it instead, with no folder in that place: "
        "`mkdir -p {parent} && ln -s <bot home> {home}`"
    ),
    "discord-mode": "The Discord bot's settings may be read by other users, so the loop refuses them: `chmod 600 {file}`",
    "service": (
        "This Mac's loop service is set up for {other}, and there is one service per Mac. To give it to {org}: `factory service install {org}`"
    ),
}
OPTIONAL = ("dead-man", "discord")  # steps a site may leave: the loop runs without them
PLACES = ", ".join(service.PATHS)  # where the loop service looks for programs, whatever this shell's PATH says


def _refused(e):
    """GitHub answered no (as opposed to: it could not be reached, it is broken, or it wants fewer calls)."""
    if e.status == GRAPHQL:  # GraphQL answers 200 for every error, a passing one too
        return "not accessible" in e.message or "Could not resolve" in e.message
    return 0 < e.status < SERVER_ERROR and e.status != TOO_MANY and "rate limit" not in e.message.lower()


def new_config(org, o):
    """The template with this site's identity and repos. Paused, and with no public results page unless the owner named a repo for it.
    The keychain items get the org's name: a second org on this Mac must not find the first one's secrets."""
    app = (o.identity or APP) == APP
    values = {"paused": "true", "identity": o.identity or APP, "results_repo": o.results_repo or "null"}
    values |= {"app_id": o.app_id, "installation_id": o.installation_id} if app else {}
    text = TEMPLATE.read_text(encoding="utf-8")
    for key, value in values.items():
        if value is not None:
            text = re.sub(rf"^({key}: +)\S+", rf"\g<1>{value}", text, count=1, flags=re.MULTILINE)
    text = re.sub(
        r"^( *(?:keychain_app_key|keychain_token|dead_man_keychain_item): +)(\S+)", rf"\g<1>\g<2>-{org}", text, flags=re.MULTILINE
    )
    repos = "".join(f"\n  - {r}" for r in o.repo) or " []"
    return re.sub(r"^enabled_repos:(\n  - .*)+", f"enabled_repos:{repos}", text, count=1, flags=re.MULTILINE)


class Install:
    def __init__(self, org, options, owner=None, keychain=core.keychain_read, changes=None, creates=None, told=None):
        self.o, self.owner, self.keychain = options, owner or OwnerCore(), keychain
        self.org = self._exists(f"/orgs/{org}", f"org {org}")["login"]  # as GitHub writes it: other code compares it letter by letter
        self.work = f"{self.org}/{site.SITE_REPO}"
        self.config_url = f"https://github.com/{self.work}/blob/HEAD/{site.CONFIG_PATH}"
        self.written = False  # is there a site config that a step may point at
        self.site = site.Site(self.org)
        self.changes, self.steps, self.optional = [] if changes is None else changes, [], []
        self.creates, self.told = (
            creates or Creates(self.changes),
            set() if told is None else told,
        )  # both are kept over the tries of one run

    def _exists(self, path, what):
        """The owner's view of something that must be there before anything is written: a typing mistake must not reach the config."""
        try:
            return self.owner.rest("GET", path)
        except GHError as e:
            if e.status == MISSING:
                raise site.SiteError(f"GitHub has no {what}, or your gh login cannot see it") from e
            raise

    def _trusted(self, text):
        """A config that is there already names the secret to read and where it goes. On a Mac without a site for the org it is used
        only from an org of the owner's, and only to sign in at the template's address."""
        mine = self._exists(f"/user/memberships/orgs/{self.org}", f"membership of yours in {self.org}")
        if (mine["role"], mine["state"]) != ("admin", "active"):
            raise site.SiteError(f"your gh login is not an owner of {self.org}, so this Mac does not use the config there")
        theirs, ours = (config.parse(t, site.CONFIG_PATH)["github"]["api_url"] for t in (text, TEMPLATE.read_text(encoding="utf-8")))
        if theirs != ours:
            raise site.SiteError(f"the config of {self.org} signs in at another address than {ours}, so this Mac does not use it")

    def _repo_name(self, repo):
        """As GitHub writes it."""
        name = self._exists(f"/repos/{repo}", f"repo {repo}")["full_name"]
        if name.split("/")[0] != self.org:
            raise site.SiteError(f"{name} is not in {self.org}: a site works in its own org's repos")
        return name

    def done(self, line):
        self.changes.append(line)
        print("done:", line, flush=True)

    def step(self, name, **values):
        text = STEPS[name].format(org=self.org, config=self.config_url, **values)
        (self.optional if name in OPTIONAL else self.steps).append(text)

    def run(self):
        """0 when nothing but optional steps is left, else 1. After an error, list_steps() still shows the steps found before it."""
        there = self._work_repo()
        text = files.read(self.owner, self.work, [site.CONFIG_PATH])[2][site.CONFIG_PATH] if there else None
        new = text is None
        self.written = not new
        if new:
            self.o.repo = [self._repo_name(r) for r in self.o.repo]
            self.o.results_repo = self.o.results_repo and self._repo_name(self.o.results_repo)
            text = new_config(self.org, self.o)
        elif not self.site.copy.is_file():
            self._trusted(text)
        self.cfg = config.parse(text, site.CONFIG_PATH)
        self.app = self.cfg["identity"] == APP
        if not new:
            self._differences()
        self._home_tools()  # these three first: an error in the sign-in check must not hide them
        self._claude()
        self._uv()
        if not self._identity(new):
            if new and not self.o.repo:
                self.step("repos-new")
            self._alerts()
            print("stopped before any change: the factory has no working GitHub identity yet")
            return self._end()
        if self._job()[0]:
            service.code_of()  # a program that cannot be copied stops here, before GitHub is changed
        if not there:
            self.creates.before(f"create private repo {self.work}")
            body = {"name": site.SITE_REPO, "private": True, "auto_init": True, "description": "Tickets and settings for Agent Factory"}
            self.owner.rest("POST", f"/orgs/{self.org}/repos", body)
            self.done(f"create private repo {self.work}")
        if new:
            branch, head, _ = files.read(self.owner, self.work, [])
            files.commit(self.owner, self.work, branch, head, {site.CONFIG_PATH: text}, "Site config, from the factory's template")
            self.written = True
            self.done(f"write {site.CONFIG_PATH} in {self.work}")
        self._board()
        if self._access():
            self.site.keep(text)  # this Mac's site for the org: kept only once the sign-in reaches the site repo and its board
            self._service()
        self._alerts()
        return self._end()

    def _end(self):
        if not self.changes:
            print("no changes")
        self.list_steps()
        if self.steps:
            return 1
        if self.cfg["paused"]:
            print(f"{self.org} is set up and paused. To start the work: factory start {self.org}")
        return 0

    def list_steps(self):
        if self.steps:
            print("left to do by hand, then run this again with the same options and any that a step names:")
        for i, step in enumerate(self.steps, 1):
            print(f"{i}. {step}")
        if self.optional:
            print("optional, the factory runs without these (the alarm says when it has stopped, Discord when it waits for a person):")
        for i, step in enumerate(self.optional, len(self.steps) + 1):
            print(f"{i}. {step}")

    def _work_repo(self):
        """Is it there? A public one stops the install: it would show every raw idea."""
        try:
            repo = self.owner.rest("GET", f"/repos/{self.work}")
        except GHError as e:
            if e.status == MISSING:
                return False
            raise
        if not repo["private"]:
            raise site.SiteError(
                f"{self.work} is public, and it holds raw ideas: make it private first (https://github.com/{self.work}/settings)"
            )
        return True

    def _differences(self):
        def plain(v):
            return v.lower() if isinstance(v, str) else v  # GitHub's names ignore case

        asked = {k: getattr(self.o, k) for k in ("identity", "app_id", "installation_id", "results_repo")}
        keys = [k for k, v in asked.items() if v is not None and plain(v) != plain(self.cfg[k])]
        keys += ["enabled_repos"] * bool({plain(r) for r in self.o.repo} - {plain(r) for r in self.cfg["enabled_repos"]})
        if keys:
            self.step("differs", keys=", ".join(keys))

    def _stored(self, item):
        try:
            return bool(self.keychain(item))
        except core.ConfigError:
            return False

    def _home_tools(self):
        """The factory's sandbox does not read a python3 or git under the home folder: looked for as the loop service finds them."""
        for name, found, real in sandbox.home_tool_paths(service.search_path()):
            self.step(f"home-{name}", found=found, real=real)

    def _claude(self):
        """The Claude Code program the sessions run, found as the session runner finds it, and the token they sign in with (only
        whether it is there is looked at). A FACTORY_CLAUDE of this shell does not count: the loop service does not get it."""
        try:
            wall.claude_binary(service.search_path(), pinned="")
        except wall.NoClaude:
            self.step("claude-program", places=PLACES)
        if not self._stored(session.CLAUDE_ITEM):
            self.step("claude")

    def _uv(self):
        """A build of a repo with a uv.lock installs its packages with uv (delivery/session.py)."""
        if shutil.which("uv", path=service.search_path()):
            return
        if locked := [r for r in self.cfg["enabled_repos"] if self._locked(r)]:
            self.step("uv", repos=", ".join(locked), places=PLACES)

    def _locked(self, repo):
        """Has its default branch a uv.lock? Read from the folder's list: GitHub does not give a large file's content."""
        try:
            top = self.owner.rest("GET", f"/repos/{repo}/contents")
        except GHError as e:
            if e.status != MISSING:  # missing: an empty repo, or one the access check names
                raise
            return False
        return any(f["name"] == "uv.lock" for f in top)

    def _identity(self, new):
        """Can the factory sign in to GitHub? Notes a step for each thing that is missing."""
        before = len(self.steps)
        item = self.cfg["github"]["keychain_app_key" if self.app else "keychain_token"]
        if self.app and None in (self.cfg["app_id"], self.cfg["installation_id"]):
            self.step("app", ids=STEPS["app-ids-new"] if new else STEPS["app-ids-old"].format(config=f"{self.work}/{site.CONFIG_PATH}"))
        if not self._stored(item):
            self.step("app-key" if self.app else "token", item=item)
        if len(self.steps) > before:
            return False
        signed_in = self.site.core(self.cfg)
        try:
            login = None if signed_in.token() and self.app else signed_in.rest("GET", "/user")["login"]
        except (GHError, core.ConfigError) as e:
            if isinstance(e, GHError) and not _refused(e):
                raise
            self.step("app-refused" if self.app else "token-refused", item=item, why=e)
            return False
        if self.app:
            self._app_permissions()
        if login:
            try:
                self.owner.rest("GET", f"/orgs/{self.org}/members/{login}")
            except GHError as e:
                if e.status != MISSING:
                    raise
                self.step("member", login=login)
                return False
        return True

    def _app_permissions(self):
        """Noted, not a stop: the owner sees them beside the other steps."""
        rows = self.owner.rest("GET", f"/orgs/{self.org}/installations?per_page={PAGE}")["installations"]
        have = next((r["permissions"] for r in rows if r["id"] == self.cfg["installation_id"]), None)
        if have is None:
            raise site.SiteError(f"installation {self.cfg['installation_id']} is not in {self.org}: check installation_id")
        missing = [f"{p}: write" for p in WRITE if have.get(p) != "write"] + [f"{p}: read" for p in READ if p not in have]
        if missing:
            self.step("app-permissions", missing=", ".join(missing))

    def _board(self):
        board._run(self.owner, self.org, True, self.done, self.creates)
        left, steps = board._run(self.owner, self.org, False, lambda line: None)
        if left:
            raise Unsettled(f"the board still differs after the build, run this again: {'; '.join(left)}")
        self.steps += steps

    def _installed_on(self):
        """The repos the App is installed on. It can read any public repo, so reading one proves nothing."""
        found, page = set(), 0
        while True:
            page += 1
            got = self.site.core(self.cfg).rest("GET", f"/installation/repositories?per_page={PAGE}&page={page}")["repositories"]
            found |= {r["full_name"].lower() for r in got}
            if len(got) < PAGE:
                return found

    def _role(self, repo):
        """(can the machine user read the repo, can it write to it)."""
        try:
            return True, self.site.core(self.cfg).rest("GET", f"/repos/{repo}")["permissions"]["push"]
        except GHError as e:
            if not _refused(e):
                raise
            return False, False

    def _access(self):
        """What the factory's own identity reaches: the repos (with their readiness) and the board. True when the loop can run."""
        signed_in, installed, seen = self.site.core(self.cfg), self._installed_on() if self.app else None, {}
        enabled, results = self.cfg["enabled_repos"], self.cfg["results_repo"]
        for repo in dict.fromkeys([self.work, *enabled, *([results] if results else [])]):
            seen[repo], writes = (repo.lower() in installed,) * 2 if self.app else self._role(repo)
            if not writes:
                self.step("app-repo" if self.app else "user-repo", repo=repo)
            if repo in enabled and seen[repo]:
                self._readiness(signed_in, repo)
        if not enabled:
            self.step("repos")
        if not seen[self.work]:
            return False
        try:
            loop.board(self.site, self.cfg)
        except (GHError, site.SiteError) as e:
            if isinstance(e, GHError) and not _refused(e):
                raise
            self.step("board", why=e)
            return False
        if not self.app:  # an App's right to change it is one of its permissions
            title = board_fields.spec()["title"]
            project = next(p for p in projects.list_projects(signed_in, self.org) if p["title"] == title and not p["closed"])
            query = "query BoardRole($id: ID!) { node(id: $id) { ... on ProjectV2 { viewerCanUpdate } } }"
            if not signed_in.graphql(query, {"id": project["id"]})["node"]["viewerCanUpdate"]:
                self.step("board-role", url=project["url"])
        return True

    def _readiness(self, signed_in, repo):
        try:
            level = readiness.limit(readiness.measure(signed_in, repo), repo, self.cfg)
        except GHError as e:
            if not _refused(e):
                raise
            self.step("readiness", repo=repo, why=e)
        else:
            line = f"readiness of {repo}: {level.level}, {level.why}"
            if line not in self.told:
                self.told.add(line)
                print(line)

    def _job(self):
        """(is the loop service to be installed, the other org that has it). A job of another org stays as it is, loaded or not. So does
        this org's while it is loaded and its files are there, also when they are of another commit than this one. One that runs from a checkout, not from the service's own copy, is replaced."""
        if job := service.job():
            python, _, program, _, org = job
            if org.lower() != self.org.lower():
                return False, org
            fixed = Path(program).is_file() and Path(program).resolve().is_relative_to(service.code_home().resolve())
            if fixed and service.service_state()[1].startswith("loaded") and Path(python).exists():
                return False, None
        return True, None

    def _service(self):
        wanted, other = self._job()
        if other:
            self.step("service", other=other)
        if wanted:
            service.install(self.org)
            self.done("install the loop service")

    def _alerts(self):
        item, home = self.cfg["dead_man_keychain_item"], site.home().parent / "bot"  # where the service looks, whatever this shell says
        if item and not self._stored(item):
            without = STEPS["dead-man-without"].format(config=self.config_url) if self.written else ""
            self.step("dead-man", item=item, poll=self.cfg["poll_seconds"], without=without)
        file = home / "bot.json"
        found = read_json(file) or {}
        if not all(found.get(k) for k in ("token", "guild", "owner")):
            self.step("discord", home=shlex.quote(str(home)), parent=shlex.quote(str(home.parent)), program=shlex.quote(str(service.ROOT)))
        elif file.stat().st_mode & (stat.S_IRWXG | stat.S_IRWXO):
            self.step("discord-mode", file=shlex.quote(str(file)))
