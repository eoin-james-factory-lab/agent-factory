"""`factory update` with real launchd jobs, real copies of the program and real sessions up to a stand-in for Claude. Only GitHub is not
real: a server in this process, over the fakes of tests/factory/fakegh. macOS only. Run: `tests/run-all.sh --noclaude test_update`.

Each test has a Mac of its own: labels, home and folder of launchd files (`Mac`). Its programs are copies of this one in which the
labels, the address of GitHub, the keychain and the time limits are the test's, and in which one place is broken for the test (`program`).
"""

import base64
import contextlib
import itertools
import json
import os
import plistlib
import re
import shutil
import socket
import subprocess
import sys
import tempfile
import threading
import time
import traceback
from concurrent.futures import ThreadPoolExecutor
from functools import partial
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from types import SimpleNamespace

ROOT = Path(__file__).resolve().parent.parent.parent
sys.path.insert(0, str(ROOT))
from control.board_fields import spec
from github import fields, projects
from lib import program
from tests.factory.fakegh.core import API, MACHINE_BEARER, make_core
from tests.factory.test_filing import built
from tests.factory.test_ticket import ARGS, BODY

ORG, TARGET = "lab", "lab/linkcheck"
JOBS = os.environ.get("FACTORY_TEST_JOBS", "com.agent-factory.test-by-hand-")
DOMAIN = f"gui/{os.getuid()}"
SOON = 240  # seconds any one thing may take, on a slow machine too
LIMITS = {
    "silence": 900,
    "whole_pass": 6000,
    "back": 90,
    "steady": 10,
    "retry": 60,
    "wait": 2700,
}  # as in control/update.py; a test shortens those it waits for

CONFIG = (ROOT / "templates" / "site-config.yaml").read_text()
for old, new in {
    "api_url: https://api.github.com": f"api_url: {API}",
    "retries: 3 ": "retries: 0 ",
    "  retries: 3\n": "  retries: 0\n",
    "dead_man_keychain_item: agent-factory-healthchecks ": "dead_man_keychain_item: null ",
    "poll_seconds: 300 ": "poll_seconds: 1 ",
    "  - example-org/demo-repo ": f"  - {TARGET} ",
    "results_repo: example-org/demo-repo ": "results_repo: null ",
}.items():
    CONFIG = CONFIG.replace(old, new)

# Code for a broken copy: it kills its own process, once per home.
DIE = 'if not (dead := Path(os.environ["AGENT_FACTORY_HOME"]) / "died").exists(): dead.touch(); os.kill(os.getpid(), 9)'


DOES_NOT_START = ("control/cmd/run.py", "def run(args):", 'def run(args):\n    raise SystemExit("broken")')


WAITS = (
    "control/update.py",
    "def _switch(rec):\n",
    "def _switch(rec):\n    while not (site.home() / 'go').exists(): time.sleep(0.1)\n",
)
# A program from before `factory update`: its commands know nothing of an update that is under way.
KNOWS_NO_UPDATE = ("control/service.py", "def _end_update(why):\n", "def _end_update(why):\n    return\n")


def looks_after(seconds):
    """A watcher that is this slow at each look, so that the test can do something in between."""
    return "control/update.py", "def _judge(rec):\n", f"def _judge(rec):\n    time.sleep({seconds})\n"


def launchctl(*args):
    return subprocess.run(["launchctl", *args], check=False, capture_output=True, text=True)


def git(folder, *args):
    who = {"GIT_AUTHOR_NAME": "a", "GIT_AUTHOR_EMAIL": "a@b", "GIT_COMMITTER_NAME": "a", "GIT_COMMITTER_EMAIL": "a@b"}
    env = {"PATH": os.environ["PATH"], "GIT_CONFIG_GLOBAL": "/dev/null", "GIT_CONFIG_NOSYSTEM": "1", **who}
    subprocess.run(["git", "-C", str(folder), *args], check=True, capture_output=True, env=env)


def until(what, fn, seconds=SOON):
    end = time.monotonic() + seconds
    while time.monotonic() < end:
        if got := fn():
            return got
        time.sleep(0.2)
    raise AssertionError(f"not within {seconds} s: {what}")


class GitHub:
    """The fakes behind an HTTP address, so that the loop, the watcher and the test see one board."""

    def __init__(self, config):
        self.core, self.fake, *_ = make_core()
        self.config, self.down, self.lock = config, False, threading.Lock()  # down: False, or fn(method, path) -> is this call answered 502
        self.broken = lambda method, path: False  # the calls that are answered 404
        self.failed = []  # the paths that were answered 502
        path = f"/repos/{ORG}/factory-site/contents/factory/config.yaml"
        self.fake.route("GET", path, lambda *a: (200, {"content": base64.b64encode(self.config.encode()).decode(), "sha": "1"}))
        self.fake.as_app = True
        for name, f in spec()["issue-fields"].items():
            fields.create_issue_field(self.core, ORG, name, f["type"], f["options"])
        built(SimpleNamespace(core=self.core, server=self.fake))  # the board
        outer = self

        class Handler(BaseHTTPRequestHandler):
            def answer(self):
                body = self.rfile.read(int(self.headers.get("Content-Length") or 0)) or None
                with outer.lock:
                    status, _, data = outer.fake(self.command, API + self.path, self.headers, body)
                if outer.down is True or (outer.down and outer.down(self.command, self.path)):
                    status, data = 502, b'{"message": "Bad gateway"}'
                    outer.failed.append(self.path)
                elif outer.broken(self.command, self.path):
                    status, data = 404, b'{"message": "Not Found"}'
                self.send_response(status)
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)

            do_GET = do_POST = do_PUT = do_PATCH = do_DELETE = answer

            def log_message(self, *args):
                pass

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.server.handle_error = lambda *args: None  # a program that was killed in the middle of a request
        threading.Thread(target=self.server.serve_forever, daemon=True).start()
        self.address = f"http://127.0.0.1:{self.server.server_port}"


class Mac:
    """A home, a folder of launchd files and two labels, with the service installed from one good copy."""

    made = itertools.count()

    def __init__(self, config=CONFIG, first="items on the board", old=(), **limits):
        self.jobs = f"{JOBS}{next(self.made)}"
        self.label, self.watcher = f"{self.jobs}.loop", f"{self.jobs}.update"
        self.github, self.first, self.broken, self.limits = GitHub(config), first, old, LIMITS | {"steady": 2} | limits

    def __enter__(self):
        self.dir = tempfile.TemporaryDirectory()
        self.home = Path(self.dir.name).resolve() / "home"
        self.login_file = self.home / "agents" / f"{self.label}.plist"
        (self.home / "v1" / "config").mkdir(parents=True)
        (self.home / "v1" / "config" / f"{ORG}.yaml").write_text(self.github.config)
        (self.home / "bin").mkdir()
        self.claude()
        self.repo()
        self.old = self.program("old", *self.broken)
        r = self.factory(self.old, "service", "install", ORG)
        assert r.returncode == 0, r.stderr
        self.good = self.runs()
        until("a pass of the old copy", lambda: self.first in self.log())
        return self

    def __exit__(self, *exc):
        if any(exc):
            print("\n".join(f"  | {x}" for x in [*self.log("update").splitlines()[-20:], *self.log().splitlines()[-10:]]))
        for label in (self.watcher, self.label):
            launchctl("bootout", f"{DOMAIN}/{label}")
            until(f"{label} is unloaded", lambda label=label: launchctl("print", f"{DOMAIN}/{label}").returncode)
        self.github.server.shutdown()
        self.github.server.server_close()
        subprocess.run(["chmod", "-R", "u+w", self.dir.name], check=False)
        self.dir.cleanup()

    # what is on this Mac

    def claude(self):
        """It answers once the file `answer` is there."""
        script = self.home / "claude.py"
        done = {"type": "result", "subtype": "success", "is_error": False, "result": "", "usage": {"input_tokens": 1, "output_tokens": 1}}
        said = {"verdict": "idea-invalid", "summary": "It already names the line."}
        script.write_text(
            f"#!{sys.executable} -I\nimport json, os, time\nfrom pathlib import Path\nhome = Path({str(self.home)!r})\n"
            "with open(home / 'called', 'a') as f: f.write(f'{os.getpid()}\\n')\n"
            "while not (home / 'answer').exists(): time.sleep(0.1)\n"
            f"print(json.dumps({done!r} | {{'result': json.dumps({said!r})}}))\n"
        )
        script.chmod(0o755)
        made = subprocess.run(
            ["bash", str(ROOT / "tests" / "make-stub-claude.sh"), str(self.home / "bin" / "claude"), str(script)], check=False
        )
        assert made.returncode == 0, "no C compiler"

    def repo(self):
        bare, src = self.home / "github" / f"{TARGET}.git", self.home / "src"
        bare.mkdir(parents=True)
        src.mkdir()
        git(bare, "init", "-q", "--bare", "-b", "trunk")
        git(src, "init", "-q", "-b", "trunk")
        (src / "README.md").write_text("start")
        git(src, "add", "-A")
        git(src, "commit", "-q", "-m", "start")
        git(src, "push", "-q", str(bare), "trunk")

    def program(self, name, *broken):
        """This program without git, set up for this Mac. `broken`: (file, text, text put in its place)."""
        folder = self.home.parent / name
        for rel in program.files(ROOT):
            (folder / rel).parent.mkdir(parents=True, exist_ok=True)
            shutil.copy(ROOT / rel, folder / rel)
        paths = f"PATHS = ({str(self.home / 'bin')!r}, '/usr/bin', '/bin', '/usr/sbin', '/sbin')"
        lines = {k: re.search(rf'^    "{k}": .*?,', (ROOT / "control/update.py").read_text(), re.MULTILINE)[0] for k in LIMITS}
        limits = [("control/update.py", lines[k], f'    "{k}": {v},') for k, v in self.limits.items() if LIMITS[k] != v]
        for file, old, new in (
            ("control/service.py", 'LABEL = "com.agent-factory.loop"', f'LABEL = "{self.label}"'),
            ("control/service.py", 'f"{LABEL}.plist"\nPROGRAM', '"com.agent-factory.loop.plist"\nPROGRAM'),
            ("control/service.py", re.search(r"^PATHS = .*$", (ROOT / "control/service.py").read_text(), re.MULTILINE)[0], paths),
            ("control/service.py", "def launchctl(*args):\n", f"def launchctl(*args):\n{self.marks()}"),
            ("control/update.py", 'LABEL = "com.agent-factory.update"', f'LABEL = "{self.watcher}"'),
            ("github/core.py", "    req = urllib.request.Request(url,", f"    req = urllib.request.Request(url.replace({API!r}, {self.github.address!r}),"),
            ("github/core.py", "def keychain_read(service):", f"def keychain_read(service):\n    return {MACHINE_BEARER!r}\n\n\ndef _unused(service):"),
            ("delivery/session.py", 'GITHUB = "https://github.com"', f'GITHUB = "file://{self.home}/github"'),
            ("delivery/session.py", 'CLAUDE_ITEM = "agent-factory-claude-token"', 'CLAUDE_ITEM = "agent-factory-test-no-such-item"'),
            ("README.md", "# ", f"# {name} "),
            *limits,
            *broken,
        ):  # fmt: skip
            text = (folder / file).read_text()
            assert old in text, f"{file} no longer holds {old!r}"
            (folder / file).write_text(text.replace(old, new, 1))
        return folder

    def marks(self):
        """launchd never forgets a label that was once enabled or disabled, so here a file has that mark. A disabled job is not loaded."""
        return f"""    off, done = Path({str(self.home / "disabled")!r}), lambda code, said="": subprocess.CompletedProcess(args, code, said, "")
    if args[0] == "disable":
        return off.touch() or done(0)
    if args[0] == "enable":
        return off.unlink(missing_ok=True) or done(0)
    if args[0] == "print-disabled":
        return done(0, f'\\t\\t"{{LABEL}}" => {{"disabled" if off.exists() else "enabled"}}\\n')
    if args[0] == "bootstrap" and off.exists() and not args[2].endswith({self.watcher + ".plist"!r}):
        return done(5)
"""

    def factory(self, folder, *args):
        return self.start(folder, *args, wait=True)

    def start(self, folder, *args, wait=False):
        env = {k: os.environ[k] for k in ("PATH", "HOME", "USER", "TMPDIR") if k in os.environ}
        env |= {"AGENT_FACTORY_HOME": str(self.home), "FACTORY_LAUNCHAGENTS_DIR": str(self.home / "agents")}
        cmd = [sys.executable, "-I", str(folder / "bin" / "factory"), *args]
        if wait:
            return subprocess.run(cmd, check=False, capture_output=True, text=True, env=env, timeout=SOON)
        return subprocess.Popen(cmd, env=env, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, start_new_session=True)

    def login(self):
        """What a logout or a restart, and the next login, do: every job is gone, and launchd loads what is in its folder."""
        for label in (self.watcher, self.label):
            launchctl("bootout", f"{DOMAIN}/{label}")
            until(f"{label} is unloaded", lambda label=label: launchctl("print", f"{DOMAIN}/{label}").returncode)
        for file in self.login_file.parent.glob("*.plist"):
            r = launchctl("bootstrap", DOMAIN, str(file))
            assert r.returncode == 0, r.stderr

    # what the test looks at

    def log(self, name="loop-service"):
        file = self.home / "logs" / f"{name}.log"
        return file.read_text() if file.exists() else ""

    def record(self):
        file = self.home / "v1" / "update" / "update.json"
        return json.loads(file.read_text()) if file.exists() else {"state": None}

    def loaded(self, label=None):
        r = launchctl("print", f"{DOMAIN}/{label or self.label}")
        return r.stdout if r.returncode == 0 else ""

    def runs(self):
        """The folder of the copy whose loop is up now."""

        def look():
            found = re.search(r"^\t\t(\S+)/bin/factory$", self.loaded(), re.MULTILINE)
            note = self.home / "v1" / "locks" / f"loop-{ORG}.lock"
            with contextlib.suppress(OSError, ValueError, KeyError):
                if (
                    found
                    and "\tstate = running\n" in self.loaded()
                    and json.loads(note.read_text())["code"] == str(Path(found[1]).resolve())
                ):
                    return Path(found[1]).resolve()
            return None

        return until("a loop runs", look)

    def next_login(self):
        """The folder of the copy that the next login would start. There is one file, and it is whole."""
        (file,) = self.login_file.parent.glob("*")
        assert file == self.login_file
        return Path(plistlib.loads(file.read_bytes())["ProgramArguments"][2]).parent.parent.resolve()

    def building(self):
        """File a ticket and wait until its session runs. Returns the pid of the stand-in for Claude."""
        body, called = self.home / "ticket.md", self.home / "called"
        body.write_text(BODY)
        r = self.factory(self.old, "ticket", "file", ORG, *ARGS, str(body))
        assert r.returncode == 0, r.stderr
        until("the session runs", lambda: called.exists() and called.read_text())
        until("the ticket is in Building", lambda: self.ticket() == "Building")
        return int(called.read_text())

    def ticket(self):
        """The Status of the one ticket."""
        with self.github.lock:
            (project,) = projects.list_projects(self.github.core, ORG)
            (card,) = projects.items(self.github.core, project["id"])
            return card["values"].get("Status")

    def status(self):
        r = self.factory(self.old, "status", ORG)
        assert r.returncode == 0, r.stderr
        return r.stdout

    def over(self, state):
        until(f"the update is {state}", lambda: self.record()["state"] == state)
        until("the watcher is gone", lambda: not self.loaded(self.watcher))

    def went_back(self, reason):
        """The old copy runs, a login starts it, and the reason is kept."""
        self.over("returned")
        assert self.runs() == self.good == self.next_login()
        assert reason in self.record()["why"], self.record()["why"]
        said = self.status()
        assert "was put back" in said and reason in said, said
        assert not (self.home / "v1" / "update" / "check").exists()

    def took(self, folder):
        self.over("accepted")
        name = f"agent-factory-{program.content(folder)[:12]}"
        assert self.runs().name == self.next_login().name == name, (self.runs(), self.next_login())


def test_a_good_copy_is_accepted_and_the_next_login_starts_it():
    with Mac() as m:
        new = m.program("new")
        r = m.factory(new, "update", ORG)
        assert r.returncode == 0 and "was accepted" in r.stdout, r.stdout + r.stderr
        m.took(new)
        m.login()
        m.took(new)
        r = m.factory(new, "update", ORG)
        assert r.returncode == 0 and "runs this program already" in r.stdout, r.stdout + r.stderr


# ---- a copy that is not healthy ----


def test_a_copy_that_does_not_start_is_taken_back():
    with Mac() as m:
        new = m.program("new", DOES_NOT_START)
        r = m.factory(new, "update", ORG)
        assert r.returncode == 1 and "was put back" in r.stdout, r.stdout + r.stderr
        m.went_back("it ended (last exit code = 1)")


def test_a_copy_whose_first_pass_fails_is_taken_back():
    with Mac() as m:
        new = m.program("new", ("delivery/stages/claim.py", "    claim.tend(ctx)", '    raise ValueError("a broken stage")'))
        assert m.factory(new, "update", ORG).returncode == 1
        m.went_back("its pass failed: claim.on_tick: ValueError: a broken stage")


def test_a_copy_that_hangs_is_taken_back():
    with Mac(silence=5) as m:
        new = m.program("new", ("delivery/stages/claim.py", "    claim.tend(ctx)", "    __import__('time').sleep(1000)"))
        assert m.factory(new, "update", ORG).returncode == 1
        m.went_back("no sign of life for 5 seconds")


def test_a_pass_that_never_ends_is_taken_back():
    """A stage that answers each event with an event, so there are signs of life all the time."""
    again = "    __import__('time').sleep(0.2)\n    ctx.event('factory-site.ticket.1', 'again', 'x')\n"
    with Mac(whole_pass=15) as m:
        stage = f"def on_event(ctx, event):\n{again}\n\ndef on_tick(ctx):\n{again}"
        new = m.program("new", ("delivery/stages/claim.py", "def on_tick(ctx):\n", stage))
        assert m.factory(new, "update", ORG).returncode == 1
        m.went_back("its pass was not over after 15 seconds")


def test_a_long_pass_that_goes_on_is_not_taken_for_silence():
    slow = "    __import__('time').sleep(5)\n"
    with Mac(silence=8) as m:
        new = m.program(
            "new",
            ("delivery/stages/claim.py", "def on_tick(ctx):\n", f"def on_tick(ctx):\n{slow}"),
            ("control/stages/timeouts.py", "def on_tick(ctx):\n", f"def on_tick(ctx):\n{slow}"),
        )
        r = m.factory(new, "update", ORG)
        assert r.returncode == 0, r.stdout + r.stderr
        m.took(new)


def test_a_copy_that_ticks_but_cannot_set_a_session_up_is_taken_back():
    with Mac() as m:
        # it can when it is tested before the switch: the folder of the watcher's launchd file is not there yet
        broken = f'if Path({str(m.home / "logs" / "update.log")!r}).exists(): raise RuntimeError("no session here")'
        new = m.program(
            "new",
            (
                "delivery/session.py",
                "        self.tmp.mkdir(exist_ok=True)\n",
                f"        self.tmp.mkdir(exist_ok=True)\n        {broken}\n",
            ),
        )
        assert m.factory(new, "update", ORG).returncode == 1
        m.went_back("it cannot set a session up")
        assert "no session here" in m.record()["why"]
        assert "items on the board" in m.log()


def test_a_return_that_fails_is_reported_and_tried_again():
    with Mac(back=3, retry=1) as m:
        away = m.good.with_name("away")
        gone = f"    if not Path({str(away)!r}).exists() and 'tries' not in rec: Path({str(m.good)!r}).rename({str(away)!r})\n"
        new = m.program("new", DOES_NOT_START, ("control/update.py", "def _go_back(rec):\n", f"def _go_back(rec):\n{gone}"))
        m.start(new, "update", ORG)
        until("a return has failed", lambda: m.record().get("tries", 0) >= 2)
        assert "it does not run" in m.record()["error"]
        said = m.status()
        assert "is being put back; that failed" in said and "is tried again" in said, said
        away.rename(m.good)
        m.went_back("it ended")


def test_an_old_copy_that_is_unloaded_too_late_is_started_again():
    with Mac(steady=5, retry=1) as m:
        late = f"""    if label == LABEL and not (dead := Path({str(m.home)!r}) / "died").exists():
        dead.touch()
        subprocess.Popen(["/bin/sh", "-c", f"sleep 2; launchctl bootout {{domain()}}/{{label}}"])
        return False
"""
        new = m.program("new", ("control/service.py", '    launchctl("bootout", f"{domain()}/{label}")\n', late + '    launchctl("bootout", f"{domain()}/{label}")\n'))  # fmt: skip
        assert m.factory(new, "update", ORG).returncode == 1
        m.went_back("launchd did not unload the copy that runs")
        time.sleep(3)
        assert m.runs() == m.good  # and it stays


# ---- a switch that is cut short ----


def test_the_command_killed_right_after_the_record_leaves_the_old_copy():
    with Mac() as m:
        new = m.program(
            "new", ("control/update.py", "        rec = _save(rec)\n", "        rec = _save(rec)\n        os.kill(os.getpid(), 9)\n")
        )
        assert m.factory(new, "update", ORG).returncode == -9
        assert m.record()["state"] == "recorded" and not m.loaded(m.watcher)
        assert m.runs() == m.good == m.next_login()
        assert "was cut short" in m.status(), m.status()
        good = m.program("good")
        assert m.factory(good, "update", ORG).returncode == 0  # nothing has to be cleared away first
        m.took(good)


KILLED = {  # when: (the line in control/update.py, the line with the kill)
    "before_the_switch": ("def _switch(rec):\n", f"def _switch(rec):\n    {DIE}\n"),
    "with_no_loop_at_all": ("    return _overruled(rec) or", f"    {DIE}\n    return _overruled(rec) or"),
    "after_the_switch": ("    return _save(rec, state=WATCHING", f"    {DIE}\n    return _save(rec, state=WATCHING"),
    "during_the_watch": ("        kind = None\n", f"        {DIE}\n        kind = None\n"),
    "before_the_end": ("    os.sync()", f"    {DIE}\n    os.sync()"),
    "between_the_two_writes_of_the_end": ("    return _end(rec, ACCEPTED, paused", f"    {DIE}\n    return _end(rec, ACCEPTED, paused"),
}


def goes_on(when, old, put):
    with Mac() as m:
        new = m.program("new", ("control/update.py", old, put))
        m.start(new, "update", ORG)
        until(f"killed {when}", (m.home / "died").exists)
        assert m.next_login() == m.good or when.startswith("between"), when
        m.took(new)


def goes_back(old):
    with Mac() as m:
        new = m.program("new", DOES_NOT_START, ("control/update.py", old, f"        {DIE}\n{old}"))
        m.start(new, "update", ORG)
        until("it was killed", (m.home / "died").exists)
        m.went_back("it ended")


for _when, _change in KILLED.items():
    globals()[f"test_the_watcher_killed_{_when}_goes_on"] = partial(goes_on, _when, *_change)
test_the_watcher_killed_before_it_goes_back_goes_on = partial(goes_back, "        rec, why = rec | {")
test_the_watcher_killed_after_it_went_back_goes_on = partial(goes_back, "        up = seen.running")


def test_the_terminal_that_closes_and_a_login_during_the_watch():
    with Mac() as m:
        new = m.program(
            "new",
            looks_after(3),
        )
        command = m.start(new, "update", ORG)
        until("the new copy is watched", lambda: m.record()["state"] == "watching")
        os.killpg(command.pid, 9)
        assert m.next_login() == m.good
        m.login()
        assert m.runs() == m.good == m.next_login() and not m.loaded(m.watcher)
        assert "was cut short" in m.status()
        m.start(new, "update", ORG)
        until("the new copy is watched again", lambda: m.record()["state"] == "watching")
        m.took(new)


# ---- what is no fault of the copy ----


def test_github_down_during_the_watch_causes_no_return():
    with Mac(wait=6, silence=4) as m:
        new = m.program("new", WAITS)
        command = m.start(new, "update", ORG)
        until("the switch is next", lambda: m.record()["state"] == "recorded" and m.loaded(m.watcher))
        m.github.down = True
        (m.home / "v1" / "go").touch()
        assert command.wait(SOON) == 1  # at its limit
        time.sleep(6)  # well past the time after which a silent copy is taken back
        assert m.record()["state"] == "watching" and "502" in m.record()["waiting"], m.record()
        assert m.next_login() == m.good
        said = m.status()
        assert "is not confirmed yet" in said and "502" in said and "It is accepted by itself" in said, said
        r = m.factory(new, "update", ORG)
        assert r.returncode == 1 and "an update is under way" in r.stderr, r.stderr
        m.github.down = False
        m.took(new)


def test_github_that_fails_on_some_calls_only_causes_no_return():
    with Mac() as m:
        m.building()
        new = m.program("new", WAITS)
        m.start(new, "update", ORG)
        until("the switch is next", lambda: m.record()["state"] == "recorded" and m.loaded(m.watcher))
        m.github.down = lambda method, path: "/issues/" in path  # the settings and the board are answered, the ticket is not
        (m.home / "v1" / "go").touch()
        until("a pass of the new copy", lambda: m.record().get("last") or m.record()["state"] == "returned")
        time.sleep(3)
        assert m.record()["state"] == "watching" and "502" in m.record()["waiting"] and m.github.failed, m.record()
        m.github.down = False
        m.took(new)


def test_a_git_connection_that_hangs_causes_no_return():
    """With more repos than fit into the time of the test, each at its limit."""
    config = CONFIG.replace(f"  - {TARGET} ", f"  - {TARGET}\n  - lab/b\n  - lab/c ")
    with Mac(config) as m, socket.create_server(("127.0.0.1", 0)) as silent:
        port, hang = silent.getsockname()[1], m.home / "hang"
        new = m.program(
            "new",
            ("delivery/session.py", "GIT_SECONDS = 600", "GIT_SECONDS = 3"),
            ("delivery/session.py", "def remote(core, repo):\n", f"def remote(core, repo):\n    if repo and Path({str(hang)!r}).exists():\n        return f'http://127.0.0.1:{port}/{{repo}}.git'\n"),
            ("control/update.py", "def _switch(rec):\n", f"def _switch(rec):\n    Path({str(hang)!r}).touch()\n"),
        )  # fmt: skip
        m.start(new, "update", ORG)
        until("a test is over", lambda: m.record().get("last") or m.record()["state"] == "returned")
        assert m.record()["state"] == "watching" and "did not give the code" in m.record()["waiting"], m.record()
        hang.unlink()
        m.took(new)


def fails_on_the_ticket(m):
    """Every pass fails on the one ticket from now on, whatever copy runs."""
    m.building()
    m.github.broken = lambda method, path: method == "GET" and re.search(r"/issues/\d+", path)
    until("a pass that fails", lambda: re.search(r"[1-9] failed", m.log().splitlines()[-1]))


def test_what_failed_in_the_old_copy_too_does_not_count_against_the_new_one():
    with Mac() as m:
        fails_on_the_ticket(m)
        new = m.program("new")
        r = m.factory(new, "update", ORG)
        assert r.returncode == 0, r.stdout + r.stderr
        m.took(new)
        worse = m.program("worse", ("delivery/stages/claim.py", "    claim.tend(ctx)", '    raise ValueError("a broken stage")'))
        good, m.good = m.good, m.runs()
        assert good != m.good and m.factory(worse, "update", ORG).returncode == 1
        m.went_back("its pass failed: claim.on_tick: ValueError: a broken stage")


def test_a_new_fault_is_seen_beside_one_that_the_old_copy_had():
    with Mac() as m:
        fails_on_the_ticket(m)
        new = m.program("new", ("control/loop.py", "    ping(cfg)\n", '    raise RuntimeError("the end of a pass is broken")\n'))
        assert m.factory(new, "update", ORG).returncode == 1
        m.went_back("its pass failed: the pass: RuntimeError: the end of a pass is broken")


def test_an_old_copy_without_results_leaves_nothing_to_compare_with():
    with Mac(old=[("control/loop.py", "_note(held, did, facts)", "_note(held, did)")]) as m:
        fails_on_the_ticket(m)
        r = m.factory(m.program("new"), "update", ORG)
        assert r.returncode == 1 and "bin/factory service install" in r.stdout, r.stdout + r.stderr
        m.went_back("its pass failed")


def test_a_session_that_runs_during_the_switch_is_finished_and_its_result_used():
    with Mac() as m:
        called, pid = m.home / "called", m.building()
        new = m.program("new")
        assert m.factory(new, "update", ORG).returncode == 0
        m.took(new)
        os.kill(pid, 0)  # it still runs
        assert m.ticket() == "Building"
        (m.home / "answer").touch()
        until("its result is used", lambda: m.ticket() == "Rethink")
        assert called.read_text() == f"{pid}\n", "Claude was called once"


def test_a_paused_site_is_accepted_and_the_output_says_that_no_ticket_was_worked_on():
    with Mac(CONFIG.replace("paused: false", "paused: true"), first="paused, no work done") as m:
        new = m.program("new")
        r = m.factory(new, "update", ORG)
        assert r.returncode == 0 and "it had worked on no ticket" in r.stdout, r.stdout + r.stderr
        m.took(new)


# ---- before the switch ----


def refused(m, folder, why):
    before, started = m.loaded(), m.log().count("loop: started")
    pid = re.search(r"\tpid = (\d+)", before)[1]
    r = m.factory(folder, "update", ORG)
    assert r.returncode == 1 and why in r.stderr and r.stderr.count("\n") == 1, r.stdout + r.stderr
    assert re.search(r"\tpid = (\d+)", m.loaded())[1] == pid and m.log().count("loop: started") == started
    assert m.record()["state"] is None and m.runs() == m.good == m.next_login()
    assert not (m.home / "v1" / "sessions").exists() and not (m.home / "v1" / "areas").exists()


def test_what_the_new_copy_cannot_do_is_found_before_the_switch():
    with Mac() as m:
        schema = "core/ontology/config-schema.yaml"
        refused(m, m.program("new", (schema, "  workers:\n", "  crew:\n")), "unknown key 'workers'")
        refused(m, m.program("bad", ("delivery/stages/claim.py", "handles = [STATE.READY]", "handles = ['Nowhere']")), "Nowhere")
        refused(
            m,
            m.program(
                "worse",
                ("agents/roles/builder.md", "", ""),
                ("delivery/session.py", "def set_up_area(state):", "def set_up_area(state, more):"),
            ),
            "set_up_area",
        )
        m.github.down = True
        refused(m, m.program("good"), "502")


def test_a_person_who_stops_or_installs_the_service_ends_the_update():
    with Mac() as m:
        new = m.program("new", looks_after(1000))
        m.start(new, "update", ORG)
        until("the new copy is watched", lambda: m.record()["state"] == "watching")
        r = m.factory(new, "service", "stop")
        assert r.returncode == 0 and not m.loaded() and not m.loaded(m.watcher), r.stderr
        assert m.record()["state"] == "given up" and m.next_login() == m.good
        r = m.factory(new, "update", ORG)
        assert r.returncode == 1 and "is not loaded" in r.stderr, r.stderr
        assert m.factory(m.old, "service", "install", ORG).returncode == 0
        m.start(new, "update", ORG)
        until("the new copy is watched again", lambda: m.record()["state"] == "watching")
        assert m.factory(m.old, "service", "install", ORG).returncode == 0
        assert m.runs() == m.good and m.record()["state"] == "given up" and not m.loaded(m.watcher)


def test_an_older_program_that_stops_or_installs_the_service_ends_the_update():
    with Mac(old=[KNOWS_NO_UPDATE]) as m:
        new = m.program("new", looks_after(2))
        third = m.program("third", KNOWS_NO_UPDATE)
        for command, why in (((m.old, "service", "stop"), "stopped"), ((third, "service", "install", ORG), "installed")):
            m.factory(m.old, "service", "install", ORG)
            m.start(new, "update", ORG)
            until("the new copy is watched", lambda: m.record()["state"] == "watching")
            assert m.factory(*command).returncode == 0
            m.over("given up")
            assert why in m.record()["why"], m.record()
            assert bool(m.loaded()) == (why == "installed")
        assert m.runs() == m.next_login() != m.good


def test_an_older_program_that_stops_or_installs_the_service_during_a_return_ends_the_update():
    for command in ("stop", "install"):
        with Mac(old=[KNOWS_NO_UPDATE], back=3, retry=1) as m:
            away = m.good.with_name("away")
            gone = f"    if 'tries' not in rec and not Path({str(away)!r}).exists(): Path({str(m.good)!r}).rename({str(away)!r})\n"
            new = m.program("new", DOES_NOT_START, ("control/update.py", "def _go_back(rec):\n", f"def _go_back(rec):\n{gone}"))
            third = m.program("third", KNOWS_NO_UPDATE)
            m.start(new, "update", ORG)
            until("a return has failed", lambda: m.record().get("tries"))
            r = m.factory(third, "service", command, *([ORG] if command == "install" else []))
            assert r.returncode == 0, r.stderr
            m.over("given up")
            time.sleep(3)
            if command == "stop":
                assert not m.loaded()
            else:
                assert m.runs() == m.next_login() and m.log().count("loop: started") == 2  # the first copy's and the third's


def test_a_service_stopped_just_before_the_switch_stays_stopped():
    with Mac() as m:
        new = m.program("new", ("control/update.py", "        rec = _save(rec)\n", "        time.sleep(4)\n        rec = _save(rec)\n"))
        m.start(new, "update", ORG)
        until("the record is next", (m.home / "v1" / "update" / f"{m.watcher}.plist").exists)
        assert m.factory(m.old, "service", "stop").returncode == 0
        m.over("given up")
        assert not m.loaded() and "stopped" in m.record()["why"]


TESTS = [(name, fn) for name, fn in sorted(globals().items()) if name.startswith("test_")]


def main():
    if launchctl("print", DOMAIN).returncode:
        print("SKIP update: nobody is logged in at this Mac's screen, so launchd has no place for a user's jobs")
        return 0

    def one(test):
        name, fn = test
        begun = time.monotonic()
        try:
            fn()
            return name, f"{time.monotonic() - begun:.0f} s", ""
        except Exception:  # noqa: BLE001
            return name, "", traceback.format_exc()

    bad, wanted = 0, [t for t in TESTS if not sys.argv[1:] or any(x in t[0] for x in sys.argv[1:])]
    with ThreadPoolExecutor(4) as pool:  # they mostly wait
        for name, took, failed in pool.map(one, wanted):
            print(f"FAIL {name}: {failed}" if failed else f"ok   {name} ({took})", flush=True)
            bad |= bool(failed)
    return bad


if __name__ == "__main__":
    sys.exit(main())
