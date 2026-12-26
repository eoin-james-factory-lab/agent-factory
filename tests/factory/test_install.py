"""`factory install` against the fake GitHub, launchd and keychain. Run: `tests/run-all.sh --noclaude test_install`."""

import base64
import contextlib
import io
import json
import os
import plistlib
import re
import sys
import tempfile
import types
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent.parent
sys.path.insert(0, str(ROOT))
from control import cli, config, service, site
from delivery import session
from github.core import ConfigError, Core
from lib import sandbox
from setup import install
from tests.factory.fakegh import core as fake

ORG, WORK, DEMO, PATH = "lab", "lab/factory-site", "lab/demo", site.CONFIG_PATH
DOC = (ROOT / "docs" / "install.md").read_text(encoding="utf-8")
APP = ("--app-id", fake.APP_ID, "--installation-id", fake.INSTALLATION_ID, "--repo", DEMO)
MACHINE = ("--identity", "machine-user", "--repo", DEMO)
GET_UV = "`brew install uv`"
GET_CLAUDE = "`curl -fsSL https://claude.ai/install.sh | bash`"
GET_PYTHON = "`brew install python`"
GET_GIT = "`sudo xcode-select --switch /Library/Developer/CommandLineTools`"


class World:
    """A bare org `lab` with a demo repo that requires CI, this Mac's keychain, launchd and factory home, and the owner's login."""

    def __init__(self, home):
        self.home = home
        self.owner, self.server, self.clock, made = fake.make_core(min_mutation_spacing_s=0, retries=0)
        self.keychain = {
            "agent-factory-app-key-lab": made[fake.KEYCHAIN_KEY],
            "agent-factory-machine-user-lab": "fake-machine-token-of-the-factory",
            "agent-factory-healthchecks-lab": "https://hc.test/x",
            session.CLAUDE_ITEM: "fake-claude-token-never-to-be-shown",
        }
        self.server.minted[self.keychain["agent-factory-machine-user-lab"]] = self.clock.time() + 10**9
        self.discord(token="t", guild=1, owner=2)
        self.private, self.member, self.push, self.hidden = {DEMO: False}, True, True, set()
        self.permissions = {**dict.fromkeys(install.WRITE, "write"), **dict.fromkeys(install.READ, "read")}
        self.board_write = True
        self.role = {"role": "admin", "state": "active"}  # the owner's login in the org
        self.locked = True  # the demo repo has a uv.lock
        self.bin = home / "programs"  # where the loop service of this Mac looks for a build's programs
        self.bin.mkdir()
        for name in ("uv", "claude"):
            self.program(name)
        self.launchd = []  # the verbs that change something
        self.loaded = False
        del self.server.repos[WORK]
        self.routes()

    def program(self, name, content=b"\0"):
        """A program that is installed; a `content` that starts `#!` makes it a script."""
        (self.bin / name).write_bytes(content)
        (self.bin / name).chmod(0o755)

    def discord(self, **data):
        (self.home / "bot").mkdir(exist_ok=True)
        (self.home / "bot" / "bot.json").write_text(json.dumps(data))
        (self.home / "bot" / "bot.json").chmod(0o600)

    def routes(self):
        s, missing = self.server, (404, {"message": "Not Found"})

        def repo(srv, m, body, query, headers):
            mine = headers["Authorization"] == f"Bearer {fake.MACHINE_BEARER}"  # the owner's login
            name = m[1].lower()
            if name not in self.private or (name in self.hidden and self.private[name] and not mine):  # anyone may read a public repo
                return missing
            role = {"push": mine or self.push}
            found = {"full_name": name, "private": self.private[name], "default_branch": "main", "permissions": role}
            return 200, found

        def installed(srv, m, body, query, headers):
            size, page = (int(x.partition("=")[2]) for x in query.split("&"))
            names = [f"{ORG}/old-{n}" for n in range(size)] + [r for r in self.private if r not in self.hidden]  # so there are two pages
            return 200, {"repositories": [{"full_name": n} for n in names[(page - 1) * size : page * size]]}

        def create(srv, m, body, query, headers):
            assert body["auto_init"] is True
            self.private[f"{m[1]}/{body['name']}"], srv.repos[f"{m[1]}/{body['name']}"] = body["private"], {}
            return 201, {}

        def read(srv, m, body, query, headers):
            text = srv.repos.get(m[1], {}).get(PATH)
            return missing if text is None else (200, {"content": base64.b64encode(text.encode()).decode(), "sha": "x"})

        checks = {"type": "required_status_checks", "parameters": {"required_status_checks": [{"context": "ci"}]}}

        def top(*_):
            return 200, [{"type": "file", "name": n} for n in ["pyproject.toml", *(["uv.lock"] if self.locked else [])]]

        s.route("GET", r"/repos/([\w.-]+/[\w.-]+)", repo)
        s.route("GET", f"/repos/{DEMO}/contents", top)
        s.route("GET", "/installation/repositories", installed)
        s.route("GET", f"/user/memberships/orgs/{ORG}", lambda *_: missing if self.role is None else (200, self.role))
        app = {"id": int(fake.INSTALLATION_ID), "permissions": self.permissions}
        s.route("GET", f"/orgs/{ORG}/installations", lambda *_: (200, {"installations": [{"id": 5, "permissions": {}}, app]}))
        s.route("GET", r"/orgs/([Ll]ab)", lambda *_: (200, {"login": ORG}))
        s.graphql_handlers.append(("BoardRole", lambda srv, v: {"node": {"viewerCanUpdate": self.board_write}}))
        s.route("POST", r"/orgs/([\w-]+)/repos", create)
        s.route("GET", rf"/repos/([\w.-]+/[\w.-]+)/contents/{PATH}", read)
        s.route("GET", f"/repos/{DEMO}/contents/.github/workflows", lambda *_: (200, [{"type": "file", "name": "ci.yml"}]))
        s.route("GET", f"/repos/{DEMO}/rules/branches/main", lambda *_: (200, [checks]))
        s.route("GET", f"/repos/{DEMO}/branches/main", lambda *_: (200, {}))
        s.route("GET", "/user", lambda *_: (200, {"login": "factory-user"}))
        s.route("GET", f"/orgs/{ORG}/members/factory-user", lambda *_: (204, {}) if self.member else missing)

    def read_key(self, item):
        if item not in self.keychain:
            raise ConfigError(f"keychain item {item!r} not found")
        return self.keychain[item]

    def sign_in(self, settings):
        settings = {**settings, "api_url": fake.API, "min_mutation_spacing_s": 0, "retries": 0}
        clock = {"sleep": self.clock.sleep, "clock": self.clock.time, "mono": self.clock.time}
        return Core(settings, transport=self.server, keychain=self.read_key, **clock)

    def launchctl(self, verb, *_):
        if verb != "print":
            self.launchd.append(verb)
            self.loaded = {"bootstrap": True, "bootout": False}.get(verb, self.loaded)
        return types.SimpleNamespace(returncode=int(verb == "print" and not self.loaded), stdout="\tstate = running\n", stderr="")

    def install(self, *args, org=ORG):
        """(exit code, output, errors) of one `factory install lab`."""
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = cli.discover()["install"].run([org, *args], owner=self.owner, keychain=self.read_key, sleep=self.clock.sleep)
        return code, out.getvalue(), err.getvalue()

    def writes(self):
        """Everything a run can change: GitHub, launchd, this Mac's launchd file."""
        s, plist = self.server, service.plist_path()
        return json.dumps([
            s.projects, s.repos, s.issue_fields, s.issue_types, len(s.commits), self.private, self.launchd,
            plist.read_text() if plist.exists() else None,
        ], default=str)  # fmt: skip

    def workflows_off(self):
        for p in self.server.projects.values():
            for w in p["workflows"]:
                w["enabled"] = False


@contextlib.contextmanager
def world():
    names = ("AGENT_FACTORY_HOME", "FACTORY_LAUNCHAGENTS_DIR")
    env, launchctl, defaults = {k: os.environ.get(k) for k in names}, service.launchctl, site.Site.__init__.__defaults__
    paths = service.PATHS
    with tempfile.TemporaryDirectory() as d:
        os.environ.update({names[0]: d, names[1]: f"{d}/agents"})
        w = World(Path(d))
        service.launchctl, service.PATHS = w.launchctl, (str(w.bin),)
        site.Site.__init__.__defaults__ = (w.sign_in, lambda org: w.server.repos[WORK][PATH], None)
        try:
            yield w
        finally:
            service.launchctl, service.PATHS, site.Site.__init__.__defaults__ = launchctl, paths, defaults
            for k, v in env.items():
                os.environ.pop(k) if v is None else os.environ.update({k: v})


def test_a_bare_org_gets_the_full_setup_and_a_rerun_changes_nothing():
    for options, identity in ((APP, "app"), (MACHINE, "machine-user")):
        with world() as w:
            code, out, err = w.install(*options)
            assert code == 1 and not err and out.count("turn it off") == 2 and "\n3. " not in out, out + err  # only GitHub's own workflows
            assert w.private[WORK] is True
            cfg = config.parse(w.server.repos[WORK][PATH])
            assert (cfg["paused"], cfg["identity"], cfg["enabled_repos"], cfg["results_repo"]) == (True, identity, [DEMO], None)
            assert cfg["app_id"] == (int(fake.APP_ID) if identity == "app" else None)
            assert [p["title"] for p in w.server.projects.values()] == [
                "Factory Site"
            ] and ".github/ISSUE_TEMPLATE/idea.yml" in w.server.repos[WORK]
            assert f"readiness of {DEMO}: 1, CI is required on main: ci" in out
            args = plistlib.loads(service.plist_path().read_bytes())["ProgramArguments"]
            assert args[-2:] == ["run", ORG] and w.launchd == ["enable", "bootout", "bootstrap"]

            w.workflows_off()
            before = w.writes()
            code, out, err = w.install(*options)
            assert code == 0 and not err and "no changes" in out and "done:" not in out, out + err
            assert f"factory start {ORG}" in out
            assert w.install()[0] == 0  # the options are needed once only
            assert w.writes() == before


def test_every_missing_owner_step_is_listed_and_without_an_identity_nothing_changes():
    with world() as w:
        w.keychain.clear()
        w.discord()
        before = w.writes()
        code, out, _ = w.install()
        assert code == 1 and "no changes" in out and w.writes() == before and WORK not in w.private
        for says in ("settings/apps/new", "--app-id <App ID>", "-s agent-factory-app-key-lab", "healthchecks.io", "factory-bot setup"):
            assert says in out, says
        for says in ("`claude setup-token`", f"-s {session.CLAUDE_ITEM}", "`--repo <owner>/<name>`"):
            assert says in out, says
        assert "\n7. " not in out and "\n6. " in out
        code, out, _ = w.install("--identity", "machine-user")
        assert code == 1 and "personal-access-tokens/new" in out and "-s agent-factory-machine-user-lab" in out and w.writes() == before


def test_a_sign_in_github_refuses_is_a_step():
    with world() as w:
        before = w.writes()
        code, out, _ = w.install("--app-id", "7", "--installation-id", "8")
        assert code == 1 and "refuses the App's sign-in" in out and w.writes() == before
        w.keychain["agent-factory-machine-user-lab"] = "expired"
        code, out, err = w.install(*MACHINE)
        assert code == 1 and "refuses the machine user's token" in out and "expired" not in out + err and w.writes() == before
        w.keychain["agent-factory-machine-user-lab"] = fake.MACHINE_BEARER
        w.member = False
        code, out, _ = w.install(*MACHINE)
        assert code == 1 and "Invite factory-user" in out and w.writes() == before


def test_an_install_goes_on_by_itself_after_github_fails():
    """Each write of the first install fails once, as a 502 or as GraphQL's error in a 200, before or after GitHub has done it."""
    with world() as w:
        real, failed, left = w.owner.graphql, set(), [2]

        def graphql(query, variables=None):
            name = query.split("(")[0]
            if name.startswith("mutation") and name not in failed:
                failed.add(name)
                if len(failed) % 2:
                    real(query, variables)
                raise install.GHError(0, "gh: Something went wrong while executing your query on 2026-01-01. Please include `x`", "graphql")
            return real(query, variables)

        rest = w.owner.rest

        def down(method, path, body=None):
            if method == "POST" and path.endswith("/repos") and left[0]:
                left[0] -= 1
                raise install.GHError(502, "bad gateway")
            return rest(method, path, body)

        w.owner.graphql, w.owner.rest = graphql, down
        code, out, err = w.install(*APP)
        assert left == [0] and "mutation CreateProject" in failed, failed
        assert not err and out.count("trying again in") >= 3 and "no changes" not in out, out + err
        assert out.count("left to do by hand") == 1 and [p["title"] for p in w.server.projects.values()] == ["Factory Site"], out
        w.owner.graphql, w.owner.rest = real, rest
        w.workflows_off()
        before = w.writes()
        code, out, err = w.install(*APP)
        assert code == 0 and "no changes" in out and w.writes() == before, out + err


def test_lists_that_lag_behind_make_an_install_wait_and_create_nothing_twice():
    """GitHub's lists show a new project, view or field only after some reads; the project's create fails although it was done."""
    with world() as w:
        real, rest, hidden, failed = w.owner.graphql, w.owner.rest, {}, []

        def lags(name, there):
            """Is `name` still missing from the list on this read? Each new name is, for two reads."""
            if there:
                hidden[name] = hidden.get(name, 0) + 1
            return hidden.get(name, 0) <= 2

        def graphql(query, variables=None):
            got = real(query, variables)
            if query.startswith("mutation CreateProject(") and not failed:
                failed.append(1)
                raise install.GHError(502, "bad gateway")
            if query.startswith("query OrgProjects"):
                page = got["organization"]["projectsV2"]
                page["nodes"] = [p for p in page["nodes"] if not lags(p["title"], True)]
            return got

        def listing(method, path, body=None):
            got = rest(method, path, body)
            if method == "GET" and "/projectsV2/" in path and "/fields" in path:
                return [f for f in got if not (f["name"] == "Value" and lags("field Value", True))]
            return got

        views, seen = install.board.views.projects.views, []

        def lagging_views(core, project):
            got = views(core, project)
            seen.append(len(got))
            return got if len([n for n in seen if n]) > 3 else []

        w.owner.graphql, w.owner.rest, install.board.views.projects.views = graphql, listing, lagging_views
        try:
            code, out, err = w.install(*APP)
        finally:
            install.board.views.projects.views = views
        assert failed and not err and code == 1 and out.count("left to do by hand") == 1, out + err
        assert [p["title"] for p in w.server.projects.values()] == ["Factory Site"], out
        names = [v["name"] for p in w.server.projects.values() for v in p["views"]]
        assert len(names) == len(set(names)) and "Funnel" in names, names
        done = [line for line in out.splitlines() if line.startswith(("done:", "readiness"))]
        assert len(done) == len(set(done)), done


def test_github_being_down_is_an_error_not_a_step():
    with world() as w:
        w.server._mint = lambda *_: (502, {}, {"message": "bad gateway"})
        code, out, err = w.install(*APP)
        assert code == 1 and "502" in err and "by hand" not in out


def test_missing_alerts_are_listed_but_do_not_stop_the_setup():
    with world() as w:
        del w.keychain["agent-factory-healthchecks-lab"]
        w.discord(token="t")
        code, out, _ = w.install(*APP)
        assert code == 1 and w.loaded and "healthchecks.io that alerts you" in out and "factory-bot setup" in out
        text = w.server.repos[WORK][PATH]
        w.server.repos[WORK][PATH] = re.sub(r"(dead_man_keychain_item: )\S+", r"\1null", text)
        assert "healthchecks.io" not in w.install()[1]  # null: the owner wants none


def test_a_missing_claude_token_is_a_step_and_the_token_is_never_shown():
    with world() as w:
        # made here: the source, which the service's own copy of the code holds, must not contain it
        token = w.keychain[session.CLAUDE_ITEM] = f"fake-claude-token-{os.urandom(8).hex()}"
        code, out, err = w.install(*APP)
        w.workflows_off()
        assert "claude setup-token" not in out, out
        shown = out + err + "".join(w.install()[1:]) + w.writes()
        shown += "".join(f.read_text(errors="replace") for f in w.home.rglob("*") if f.is_file())
        assert token not in shown, "the token was shown or written"
        del w.keychain[session.CLAUDE_ITEM]
        code, out, _ = w.install()
        assert code == 1 and "run `claude setup-token`" in out
        assert f"`security add-generic-password -U -s {session.CLAUDE_ITEM} -a claude -w`" in out
        w.server._mint = lambda *_: (502, {}, {"message": "bad gateway"})  # the sign-in check fails with an error
        code, out, err = w.install()
        assert code == 1 and "502" in err and "claude setup-token" in out, out + err


def test_a_mac_without_uv_is_a_step_for_a_repo_with_a_lock():
    with world() as w:
        (w.bin / "uv").unlink()
        code, out, err = w.install(*APP)
        assert code == 1 and not err and GET_UV in out and f"packages of {DEMO} with it" in out, out + err
        w.workflows_off()
        code, out, _ = w.install()
        assert code == 1 and GET_UV in out and "\n2. " not in out and f"factory start {ORG}" not in out, out
        w.locked = False
        code, out, err = w.install()
        assert code == 0 and not err and "left to do by hand" not in out, out + err


def test_a_mac_without_claude_code_is_a_step_with_or_without_the_token():
    with world() as w:
        w.install(*APP)
        w.workflows_off()
        (w.bin / "claude").unlink()
        code, out, err = w.install()
        assert code == 1 and not err and GET_CLAUDE in out and f"factory start {ORG}" not in out, out + err
        assert "\n2. " not in out and "claude setup-token" not in out, out
        del w.keychain[session.CLAUDE_ITEM]
        out = w.install()[1]
        assert out.index(GET_CLAUDE) < out.index("`claude setup-token`"), out  # the program first: the token is made with it


def test_only_a_claude_the_service_can_run_counts():
    old = os.environ.get("FACTORY_CLAUDE")
    with world() as w:
        os.environ["FACTORY_CLAUDE"] = str(w.bin / "claude")  # this shell's: launchd does not pass it to the loop
        try:
            w.program("claude", b"#!/bin/sh\n")  # a wrapper, which the session runner refuses
            code, out, _ = w.install(*APP)
            assert code == 1 and GET_CLAUDE in out, out
        finally:
            os.environ.pop("FACTORY_CLAUDE") if old is None else os.environ.update(FACTORY_CLAUDE=old)


@contextlib.contextmanager
def own_home(w):
    """A home folder of the test's own, with a python3 and a git under it, each reached through a link outside it."""
    home, links = w.home / "user", w.home / "links"
    (home / "versions").mkdir(parents=True)
    links.mkdir()
    for name in ("python3", "git"):
        (home / "versions" / name).write_bytes(b"\0")
        (home / "versions" / name).chmod(0o755)
        (links / name).symlink_to(home / "versions" / name)
    old, git_binary = os.environ.get("HOME"), sandbox.git_binary
    os.environ["HOME"] = str(home)
    try:
        yield types.SimpleNamespace(links=links, real={n: str((links / n).resolve()) for n in ("python3", "git")})
    finally:
        sandbox.git_binary = git_binary  # a test stands in for Apple's choice of git, which no PATH changes
        os.environ.pop("HOME") if old is None else os.environ.update(HOME=old)


def test_a_python3_or_git_under_the_home_folder_is_a_step():
    with world() as w, own_home(w) as h:
        w.install(*APP)
        w.workflows_off()
        service.PATHS = (str(h.links), str(w.bin))
        code, out, err = w.install()
        assert code == 1 and not err and f"factory start {ORG}" not in out, out + err
        assert f"{h.links}/python3, which is {h.real['python3']}" in out and GET_PYTHON in out, out
        assert "\n2. " not in out, out  # the git of this Mac is elsewhere
        sandbox.git_binary = lambda: str(h.links / "git")
        service.PATHS = (str(w.bin),)
        code, out, err = w.install()
        assert code == 1 and not err and f"factory start {ORG}" not in out, out + err
        assert f"git is {h.real['git']}" in out and GET_GIT in out and "\n2. " not in out, out


def test_python3_is_looked_for_where_the_loop_service_looks():
    path = os.environ.get("PATH", "")
    with world() as w, own_home(w) as h:
        w.install(*APP)
        w.workflows_off()
        try:
            os.environ["PATH"] = f"{h.links}{os.pathsep}{path}"  # this shell's, not the service's
            code, out, err = w.install()
            assert code == 0 and not err and "left to do by hand" not in out, out + err
            os.environ["PATH"] = path  # this shell finds another python3
            service.PATHS = (str(h.links), str(w.bin))
            code, out, _ = w.install()
            assert code == 1 and h.real["python3"] in out, out
        finally:
            os.environ["PATH"] = path


def test_the_alarm_step_names_the_config_only_once_it_exists():
    with world() as w:
        del w.keychain["agent-factory-healthchecks-lab"]
        key = w.keychain.pop("agent-factory-app-key-lab")
        out = w.install(*APP)[1]  # no identity: nothing is written
        assert "healthchecks.io" in out and WORK not in w.private and "config" not in out, out
        w.keychain["agent-factory-app-key-lab"] = key
        out = w.install(*APP)[1]
        assert PATH in w.server.repos[WORK]
        assert f"`dead_man_keychain_item: null` in https://github.com/{WORK}/blob/HEAD/{PATH}" in out, out


def test_with_only_optional_steps_left_it_says_how_to_start_and_exits_0():
    with world() as w:
        del w.keychain["agent-factory-healthchecks-lab"]
        w.discord(token="t")
        code, out, _ = w.install(*APP)  # GitHub's own workflows are still on: required steps
        assert code == 1 and f"factory start {ORG}" not in out, out
        assert out.index("turn it off") < out.index("optional,") < out.index("healthchecks.io"), out
        w.workflows_off()
        code, out, err = w.install()
        assert code == 0 and not err and "left to do by hand" not in out, out + err
        assert out.index("optional,") < out.index("1. Make a check at https://healthchecks.io") < out.index("factory-bot setup"), out
        assert f"To start the work: factory start {ORG}" in out


def test_what_the_identity_cannot_reach_is_a_step():
    with world() as w:
        w.hidden = {DEMO}
        code, out, _ = w.install(*APP)
        assert code == 1 and f"The App is not installed on {DEMO}" in out and w.loaded
    with world() as w:
        w.hidden = {WORK}
        code, out, _ = w.install(*APP)
        assert (
            code == 1 and f"The App is not installed on {WORK}" in out and not w.loaded
        )  # a loop that cannot read its config is not started
        w.hidden = set()
        assert "install the loop service" in w.install()[1] and w.loaded
    with world() as w:
        w.push = False
        code, out, _ = w.install(*MACHINE)
        assert code == 1 and all(f"cannot write to {r}" in out for r in (WORK, DEMO))


def test_an_existing_config_is_never_edited():
    with world() as w:
        w.install(*APP)
        w.workflows_off()
        w.server.repos[WORK][PATH] += "# tuned by the owner\n"
        before = w.writes()
        code, out, _ = w.install("--app-id", "7", "--repo", "lab/other")
        assert code == 1 and "differ from it: app_id, enabled_repos" in out and w.writes() == before
        w.server.repos[WORK][PATH] = ""
        assert w.install(*APP)[0] == 1 and w.server.repos[WORK][PATH] == ""  # empty is still the owner's
        w.server.repos[WORK][PATH] = "paused: maybe\n"
        code, _, err = w.install()
        assert code == 1 and "paused" in err and w.server.repos[WORK][PATH] == "paused: maybe\n"


def test_what_the_identity_may_not_change_is_a_step():
    with world() as w:
        w.permissions["issues"] = "read"
        del w.permissions["checks"]
        code, out, _ = w.install(*APP)
        assert code == 1 and "The App lacks permissions: issues: write, checks: read." in out and w.loaded
    with world() as w:
        w.board_write = False
        code, out, _ = w.install(*MACHINE)
        assert code == 1 and "cannot change the board" in out


def test_one_refused_read_or_a_rate_limit():
    with world() as w:
        w.server.route("GET", f"/repos/{DEMO}/rules/branches/main", lambda *_: (403, {"message": "Resource not accessible"}))
        code, out, _ = w.install(*APP)
        assert code == 1 and f"refuses to show the CI set-up of {DEMO}" in out and "turn it off" in out and w.loaded
    with world() as w:
        w.server.route("GET", "/user", lambda *_: (403, {"message": "API rate limit exceeded"}))
        code, out, err = w.install(*MACHINE)
        assert code == 1 and "rate limit" in err and "token" not in out


def test_a_private_repo_on_a_free_plan_is_told_that_a_person_merges():
    with world() as w:
        refused = {"message": "Upgrade to GitHub Pro or make this repository public to enable this feature."}
        w.server.route("GET", f"/repos/{DEMO}/rules/branches/main", lambda *_: (403, refused))
        out = w.install(*APP)[1]
        assert f"readiness of {DEMO}: 0, a person merges each change" in out and "require the check" not in out, out


def test_a_typing_mistake_stops_before_any_change():
    with world() as w:
        before = w.writes()
        for args, org in ((("--repo", "lab/dmeo"), ORG), (("--results-repo", "lab/dmeo"), ORG), ((), "lba")):
            code, _, err = w.install(*APP, *args, org=org)
            assert code == 1 and "GitHub has no" in err and w.writes() == before, err


def test_only_repos_of_the_org_and_as_github_writes_them():
    with world() as w:
        w.private["other/repo"] = False
        before = w.writes()
        code, _, err = w.install(*APP, "--repo", "other/repo")
        assert code == 1 and "other/repo is not in lab" in err and w.writes() == before
        w.install(*APP[:4], "--repo", "Lab/Demo")
        assert config.parse(w.server.repos[WORK][PATH])["enabled_repos"] == [DEMO]


def test_an_error_does_not_hide_the_steps_found_before_it():
    with world() as w:
        w.permissions["contents"] = "read"
        w.server.route("GET", f"/repos/{WORK}/contents/{PATH}", lambda *_: (403, {"message": "Resource not accessible by integration"}))
        code, out, err = w.install(*APP)
        assert code == 1 and "not accessible" in err and "The App lacks permissions: contents: write" in out and not w.loaded


def test_a_passing_error_on_the_board_is_not_a_missing_permission():
    for message, is_step in (("Something went wrong while executing your query", False), ("Resource not accessible by integration", True)):
        with world() as w:

            def items(srv, v, message=message):
                raise LookupError(message)

            w.server.graphql_handlers.insert(0, ("ProjectItems", items))
            code, out, err = w.install(*APP)
            assert code == 1 and ("cannot read the board" in out) is is_step and (message in err) is not is_step, out + err


def test_the_results_repo_must_be_reachable_too():
    with world() as w:
        w.private["lab/results"], w.hidden = False, {"lab/results"}
        code, out, _ = w.install(*APP, "--results-repo", "lab/results")
        assert code == 1 and "The App is not installed on lab/results" in out and "readiness of lab/results" not in out


def test_names_ignore_case_and_the_results_repo_is_kept():
    with world() as w:
        w.install(*APP, "--results-repo", DEMO)
        w.workflows_off()
        assert config.parse(w.server.repos[WORK][PATH])["results_repo"] == DEMO
        assert w.install("--repo", DEMO.upper(), "--results-repo", DEMO.upper(), org="Lab")[0] == 0


def test_bot_settings_others_can_read_are_a_step():
    with world() as w:
        w.install(*APP)
        w.workflows_off()
        (w.home / "bot" / "bot.json").chmod(0o644)
        code, out, _ = w.install()
        assert code == 1 and "chmod 600" in out and "\n2. " not in out


def test_no_repo_named_is_a_step():
    with world() as w:
        code, out, _ = w.install(*APP[:4])
        assert code == 1 and "`enabled_repos`" in out and config.parse(w.server.repos[WORK][PATH])["enabled_repos"] == []


def test_a_public_work_repo_stops_the_install():
    with world() as w:
        w.private[WORK], w.server.repos[WORK] = False, {}
        before = w.writes()
        code, _, err = w.install(*APP)
        assert code == 1 and "make it private" in err and w.writes() == before


def test_a_run_cut_short_after_the_repo_goes_on_from_there():
    with world() as w:
        handlers = w.server.graphql_handlers
        w.server.graphql_handlers = [(q, h) for q, h in handlers if q != "CommitFiles"]
        assert w.install(*APP)[0] == 1 and w.private[WORK] and not w.server.projects
        w.server.graphql_handlers = handlers
        _, out, err = w.install(*APP)
        assert not err and "create private repo" not in out and f"write {PATH}" in out and w.loaded


def test_the_service_of_another_org_or_commit_is_left_alone():
    with world() as w:
        w.install(*APP)
        w.workflows_off()
        path, mine = service.plist_path(), service.plist_path().read_text()
        path.write_text(mine.replace(f"<string>{ORG}</string>", "<string>other-org</string>"))
        before = w.writes()
        code, out, _ = w.install()
        assert code == 1 and "is set up for other-org" in out and w.writes() == before
        w.loaded = False  # the other org's owner stopped it: still not this install's to take
        assert "is set up for other-org" in w.install()[1] and w.writes() == before
        w.loaded = True
        path.write_text(mine.replace(sys.executable, str(w.home / "old-python")))
        assert "install the loop service" in w.install()[1] and path.read_text() == mine
        code = str(service.code_of() / "bin" / "factory")
        assert code in mine and not code.startswith(str(ROOT))
        other = service.code_home() / "agent-factory-0000000" / "bin" / "factory"  # another commit's copy
        other.parent.mkdir(parents=True)
        other.write_text("")
        path.write_text(mine.replace(code, str(other)))
        assert w.install()[0] == 0 and str(other) in path.read_text()
        other.unlink()  # that copy is gone: the job cannot run
        assert "install the loop service" in w.install()[1] and path.read_text() == mine
        path.write_text(mine.replace(code, str(ROOT / "bin" / "factory")))  # a checkout, which anyone may change
        assert "install the loop service" in w.install()[1] and path.read_text() == mine
        path.write_text(mine[: len(mine) // 2])
        assert "install the loop service" in w.install()[1] and path.read_text() == mine
        w.loaded = False  # `factory service stop`
        assert "install the loop service" in w.install()[1] and w.loaded


def test_a_program_that_cannot_be_copied_stops_the_install_before_any_change():
    with world() as w:
        before, real = w.writes(), service.code_of

        def fails():
            raise OSError("no copy")

        service.code_of = fails
        try:
            code, out, err = w.install(*APP)
            assert code == 1 and "no copy" in err and "done:" not in out and w.writes() == before and WORK not in w.private, out + err
            service.code_of = real
            w.install(*APP)
            w.workflows_off()
            service.code_of = fails
            assert w.install()[0] == 0  # the service that is loaded stays: no copy is needed
        finally:
            service.code_of = real


def test_a_config_that_is_there_already_is_used_only_from_an_org_the_owner_owns():
    with world() as w:
        w.install(*MACHINE)
        copy = site.Site(ORG).copy
        copy.unlink()  # a Mac without a site for this org
        w.workflows_off()
        read, w.read_key = [], lambda item, key=w.read_key: read.append(item) or key(item)
        before = w.writes()
        for role in ({"role": "member", "state": "active"}, {"role": "admin", "state": "pending"}, None):
            w.role = role
            code, _, err = w.install()
            assert code == 1 and ORG in err and read == [] and w.writes() == before and not copy.exists(), (role, err)
        w.role = {"role": "admin", "state": "active"}
        good = w.server.repos[WORK][PATH]
        w.server.repos[WORK][PATH] = good.replace("https://api.github.com", "https://api.invalid")
        before = w.writes()
        code, _, err = w.install()
        assert code == 1 and "another address" in err and read == [] and w.writes() == before and not copy.exists(), err
        w.server.repos[WORK][PATH] = good
        assert w.install()[0] == 0 and copy.read_text() == good
        w.role = None  # not asked again: this Mac has the site
        assert w.install()[0] == 0


def test_a_sign_in_that_cannot_read_the_work_repo_is_not_kept():
    """It would replace the copy that works, and the loop could then not read the commit that repairs the config."""
    with world() as w:
        w.install(*MACHINE)
        copy = site.Site(ORG).copy
        good = copy.read_text()
        w.server.repos[WORK][PATH] = good.replace("agent-factory-machine-user", "other-item")
        w.keychain["other-item-lab"] = w.keychain["agent-factory-machine-user-lab"]
        w.hidden = {WORK}  # the new sign-in gets in, and does not see the site repo
        code, out, _ = w.install()
        assert code == 1 and f"cannot write to {WORK}" in out and copy.read_text() == good, out
        copy.unlink()
        assert w.install()[0] == 1 and not copy.exists()


def test_an_org_whose_service_step_is_left_has_a_site_all_the_same():
    """`factory service install <org>`, which the step names, needs one."""
    with world() as w:
        w.install(*APP)
        path = service.plist_path()
        path.write_text(path.read_text().replace(f"<string>{ORG}</string>", "<string>other-org</string>"))
        site.Site(ORG).copy.unlink()
        assert "is set up for other-org" in w.install()[1] and site.Site(ORG).copy.is_file()


def test_the_document_has_every_command_and_address_of_the_steps():
    text = " ".join(DOC.split())
    for name, step in install.STEPS.items():
        for part in re.findall(r"`[^`]+`|https://[^\s`]*[^\s`.,;:]", step):
            assert re.sub(r"\{(\w+)\}", r"<\1>", part) in text, f"{name}: {part}"
    assert install.PERMISSIONS in text


if __name__ == "__main__":
    bad = 0
    for name, fn in sorted(globals().items()):
        if name.startswith("test_") and callable(fn):
            try:
                fn()
                print(f"ok   {name}")
            except Exception as e:  # noqa: BLE001
                bad = 1
                print(f"FAIL {name}: {type(e).__name__}: {e}")
    sys.exit(bad)
