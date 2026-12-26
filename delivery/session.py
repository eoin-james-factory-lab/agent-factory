"""The one session runner: a Claude session in a sandbox, its files, its result JSON and its commits. Stages call it through
delivery/runner.py (`start_session`, `poll_session`, `stop_session`); every role uses it (ROLES).

`start` writes the job and starts this file as a process of its own, the keeper, which outlives the loop:

  the target repo -> origin.git (bare, fetched by code, HEAD on its default branch) -> a clone in the area's work folder, made inside sandbox-exec
  -> `uv sync --frozen` when the repo has a uv.lock (lib/prepare.py), on the default branch only
  -> the session's branch, continued when GitHub has it -> one `claude -p`
  -> its commits as a git bundle, made inside sandbox-exec, copied out, verified and fetched into origin.git (RESULT_REF); of a role
     that does not edit (the checker runs the change, and may write in its clone) only the result JSON is taken
  -> result.json, the last thing written; the clone is removed

Where things are, under the factory home ($AGENT_FACTORY_HOME):
  v1/sessions/<session>/       job.json, handle.json, claude.json and claude.err (what claude printed), keeper.log, prepare.log,
                               origin.git, result.bundle, result.json. No session can read it. `lock` is held while the keeper lives;
                               `mark` is held open by everything it started, so what a kill left running is found and stopped.
  v1/areas/<owner>__<repo>/    the repo's area (lib/area.py): .factory/config is its own Claude config
                               folder, .factory/plugin its pinned plugin copy (agents/roles of the code that runs, checked against
                               its lock before each session), .factory/work the clones. NO_REPO is for sessions without a repo or an area.

What a session holds: an env built from an allowlist (lib/wall.py), and for the login the long-lived Claude token from the
keychain when there is one (docs/install.md), else the area's own login (`factory-login <area>`). Claude Code keeps that
token from the commands the session runs (SCRUB). The GitHub token never comes near it: the keeper gets it on stdin, uses it for
the fetch and writes it nowhere.
"""

import base64
import contextlib
import fcntl
import json
import os
import re
import shlex
import shutil
import signal
import subprocess
import sys
import tempfile
import time
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
if __name__ == "__main__":
    sys.path.insert(0, str(ROOT))

from control.contracts import CLAUDE_DOWN, LOG_IN, USAGE_LIMIT, ContractError, iso, validate
from delivery import models
from delivery.runner import RESULT_SHAPE, SessionResult
from lib import area, claude_result, items, plugincopy, prepare, program, sandbox, wall

API_ERROR = "api-error"  # GitHub did not give the code; in a rehearsal also: no package server could be reached
GITHUB = "https://github.com"  # the github config may name another place (`git_url`)
NO_REPO = "_none"  # GitHub names have no leading underscore
RESULT_REF = "refs/factory/result"
PREPARE = ("uv", "sync", "--frozen")
KEEPER_ENV = ("PATH", "LANG", "TERM", "HOME", "USER", "LOGNAME", "TMPDIR", "FACTORY_CLAUDE", "UV_PYTHON_INSTALL_DIR")
LOGIN, SCRUB = "CLAUDE_CODE_OAUTH_TOKEN", "CLAUDE_CODE_SUBPROCESS_ENV_SCRUB"
CLAUDE_ITEM = "agent-factory-claude-token"  # the keychain item with the long-lived Claude token; tests name one that does not exist
START_WAIT = 20  # seconds `start` waits for the keeper's handle  # lint: ok
GIT_SECONDS = 600  # the longest one git command may take  # lint: ok
NO_ACCESS = re.compile(r"not found|authentication failed|could not read username|error: 40[13]", re.IGNORECASE)  # git: GitHub said no
NO_NETWORK = re.compile(
    r"unable to access|could not resolve|failed to connect|timed out|hung up|early eof|rpc failed|connection", re.IGNORECASE
)
NO_SERVER = re.compile(r"^proxy: (?:failed CONNECT|refused CONNECT \S+ cannot resolve)", re.MULTILINE)  # lib/egress.py, in prepare.log
MERGE_RULE = "Bash(git merge *)"  # a builder merges the default branch into its own to settle a conflict; it cannot push


@dataclass(frozen=True)
class Role:
    tools: tuple
    edits: bool = False  # its commits come back as a bundle
    prepared: bool = False  # it runs the repo's tests, so the repo's packages are installed

    @property
    def own_temp(self):
        """It runs commands and gives no commits back: its temp files go into a folder of its own (wall.session_temp)."""
        return "Bash" in self.tools and not self.edits


_READ, _EDIT = ("Read", "Grep", "Glob"), ("Read", "Write", "Edit", "Bash", "Grep", "Glob")
ROLES = {
    "builder": Role(_EDIT, edits=True, prepared=True),
    "researcher": Role((*_EDIT, "WebSearch", "WebFetch"), edits=True),
    "checker": Role(_EDIT, prepared=True),  # it runs the change and may write tests of its own, but nothing it writes is taken out
    "shaper": Role(_READ),
    "triager": Role(("Read",)),
}


class Fault(Exception):
    """The session cannot give a result: one of contracts.ERRORS, and one line for a person."""

    def __init__(self, error, why, retry_at=None):
        super().__init__(why)
        self.error, self.retry_at = error, retry_at


# ---- what delivery/runner.py calls, in the loop's process ----


def start(ctx, role, prompt, workdir, inputs, rehearsal=False):
    """`rehearsal`: set everything up, and stop where Claude would be called."""
    if found := _read(workdir / "handle.json"):
        return found
    if bad := [n for n in inputs["files"] if n != Path(n).name or n.startswith(".")]:
        raise ContractError(f"session file name {bad[0]!r}: a plain file name only")
    token = ctx.core.token() if inputs["repo"] else ""  # first: when it cannot be read there is no session at all
    workdir.mkdir(parents=True, exist_ok=True, mode=0o700)  # lint: ok
    job = {
        "role": role, "host": ctx.host, "started_at": iso(ctx.now()), "prompt": str(prompt), "inputs": inputs,
        "model_args": models.session_args(ctx.cfg, inputs["model_of"] or role), "url": remote(ctx.core, inputs["repo"]), "claude_item": CLAUDE_ITEM,
        "rehearsal": rehearsal,
    }  # fmt: skip
    _write(workdir / "job.json", job)
    env = {k: os.environ[k] for k in KEEPER_ENV if k in os.environ} | {"AGENT_FACTORY_HOME": str(ctx.home)}
    with open(workdir / "keeper.log", "ab") as out:
        keeper = subprocess.Popen(
            [sys.executable, "-I", str(Path(__file__).resolve()), str(workdir)],
            stdin=subprocess.PIPE, stdout=out, stderr=subprocess.STDOUT, env=env, cwd="/", start_new_session=True,
        )  # fmt: skip
    with contextlib.suppress(BrokenPipeError), keeper.stdin as pipe:
        pipe.write(token.encode())
    end = time.monotonic() + START_WAIT
    while time.monotonic() < end:
        if found := _read(workdir / "handle.json"):
            return found
        time.sleep(0.05)  # lint: ok
    raise RuntimeError(f"the session of {workdir.name} did not start; see {workdir / 'keeper.log'}")


def poll(ctx, handle):
    workdir = _workdir(ctx, handle)
    saved = _read(workdir / "result.json")
    if saved is None:
        if _alive(workdir):
            return None
        saved = _read(workdir / "result.json") or _lost(ctx, workdir, "the process is gone and left no result")
    bundle = saved.pop("bundle")
    return SessionResult(bundle=workdir / "result.bundle" if bundle else None, **saved)


def stop(ctx, handle):
    workdir = _workdir(ctx, handle)
    if _alive(workdir) and (local := _read(workdir / "handle.json")):  # this machine's own record of the pid, never the comment's
        below = _below(local["pid"])
        with contextlib.suppress(ProcessLookupError):
            os.killpg(local["pid"], signal.SIGKILL)
        _kill(below)
        for _ in range(100):  # lint: ok a killed process lets go of the lock within moments
            if not _alive(workdir):
                break
            time.sleep(0.05)  # lint: ok
    if _read(workdir / "result.json") is None:
        _lost(ctx, workdir, "stopped by the factory")


def rehearse(ctx, seconds):
    """Set a builder's session up, by the way every session goes, and stop where Claude would be called: no call is made and nothing is
    pushed. It works in ctx.home, so give it one that no loop uses. One enabled repo that works is enough: a repo whose own packages do
    not install is no fault of this program. Raises the Fault of the first that did not; an API_ERROR at once, for the next repo would
    wait for the same network. The session has no time limit, but each of its steps that uses the network has its own (GIT_SECONDS):
    one that takes longer than `seconds` hangs by itself. After that time no other repo is tried, so this ends within twice `seconds`."""
    faults, begun = [], time.monotonic()
    for repo in ctx.cfg["enabled_repos"] or [None]:
        workdir = ctx.home / "v1" / "sessions" / f"rehearsal-{os.urandom(4).hex()}"  # lint: ok
        inputs = validate("session-inputs", {"files": {"ticket.md": "a rehearsal"}, "repo": repo, "branch": "factory/rehearsal"})
        handle = start(ctx, "builder", "a rehearsal", workdir, inputs, rehearsal=True)
        end = time.monotonic() + seconds
        while (got := poll(ctx, handle)) is None:
            if time.monotonic() > end:
                stop(ctx, handle)
                raise Fault("timeout", f"the set-up of a session was not over after {seconds} seconds")
            time.sleep(0.2)  # lint: ok
        if got.ok:
            return
        faults.append(Fault(got.error, f"{repo or 'a session without a repo'}: {got.why}"))
        if got.error == API_ERROR:
            raise faults[-1]
        if time.monotonic() - begun > seconds:
            break
    raise faults[0]


def _workdir(ctx, handle):
    """The session's folder. The handle comes from a comment, so only a folder in our own sessions folder counts."""
    path, top = Path(handle["workdir"]), ctx.home / "v1" / "sessions"
    if path.parent != top or path.name.startswith("."):
        raise ContractError(f"{path} is not a session folder of this factory ({top})")
    return path


def _alive(workdir):
    try:
        with open(workdir / "lock", "rb") as f:
            fcntl.flock(f, fcntl.LOCK_EX | fcntl.LOCK_NB)
            return False
    except FileNotFoundError:
        return False
    except BlockingIOError:
        return True


def _lost(ctx, workdir, why):
    """The keeper ended with no result: stop what it left running, and say so the same way each time."""
    out = _result(error="lost", why=why)
    if not workdir.is_dir():
        return out
    made = [w / n for w in (ctx.home / "v1" / "areas").glob(f"*/{area.STATE}/work") for n in (workdir.name, f"{workdir.name}-files")] + [
        wall.session_temp(workdir)
    ]
    if (workdir / "mark").exists():
        _sweep(workdir / "mark", made)
    for folder in made:
        items.remove_tree(folder)
    _write(workdir / "result.json", out)
    return out


# ---- what a session leaves running ----


def _below(pid):
    """Every process started by `pid`, by those, and so on. Ask before killing `pid`: afterwards they have another parent."""
    return sandbox._descendants(pid, sandbox._ps_table() or {})


def _kill(pids):
    for pid in pids:
        with contextlib.suppress(ProcessLookupError, PermissionError):
            os.kill(pid, signal.SIGKILL)


def _sweep(mark, folders):
    """Kill what a session left running: what holds its marker file, and what runs in one of its own throwaway folders (a child
    started with its files closed does not hold the marker). A process with a terminal is a person's shell in that folder, not the
    session's: it is left alone. Returns why that could not be checked, or ""."""
    cmd = ["/usr/sbin/lsof", "-n", "-w", "-a", "-u", str(os.getuid()), "-d", "cwd", "-F", "pn"]
    for _ in range(START_WAIT):
        r = subprocess.run(cmd, check=False, capture_output=True, text=True, env=sandbox.TOOL_ENV)
        pids, pid = set(), 0
        for line in r.stdout.splitlines():
            if line.startswith("p"):
                pid = int(line[1:])
            elif line.startswith("n") and any(Path(line[1:]).is_relative_to(f) for f in folders):
                pids.add(pid)
        pids -= {os.getpid()}
        if pids:
            ps = ["/bin/ps", "-o", "pid=,tty=", "-p", ",".join(map(str, pids))]
            rows = subprocess.run(ps, check=False, capture_output=True, text=True, env=sandbox.TOOL_ENV).stdout.split()
            pids = {int(pid) for pid, tty in zip(rows[::2], rows[1::2], strict=True) if tty == "??"}
        if not pids:
            break
        _kill(pids)
        time.sleep(0.05)  # lint: ok
    return sandbox.leftovers(mark, [])[1]


# ---- files ----


def _read(path):
    try:
        return json.loads(Path(path).read_text(encoding="utf-8"))
    except FileNotFoundError:
        return None


def _write(path, data):
    """Whole or not at all."""
    tmp = Path(path).with_suffix(".tmp")
    tmp.write_text(json.dumps(data, indent=1), encoding="utf-8")
    tmp.replace(path)


def _result(ok=False, result=None, bundle=False, usage=None, error=None, why="", retry_at=None, repo=None, commit=None):
    return {
        "ok": ok, "result": result, "bundle": bundle, "usage": usage or {}, "error": error, "why": why, "retry_at": retry_at, "repo": repo,
        "commit": commit,
    }  # fmt: skip


# ---- git outside the sandbox: only in origin.git, which no session can reach ----


def remote(core, repo):
    return f"{core.cfg.get('git_url', GITHUB)}/{repo}.git" if repo else None


def git(repo, *args, url=None, token="", check=True, input=None):
    """git in a bare repo of the factory's own: no hooks, no config from anywhere else. The token goes in through git's
    environment, for `url` only, never on a command line. check: a failure raises RuntimeError with git's own words."""
    env = wall.git_env(repo, caller={k: os.environ[k] for k in ("PATH", "HOME", "TMPDIR") if k in os.environ})
    env["GIT_CONFIG_GLOBAL"] = "/dev/null"
    if url and token:
        basic = base64.b64encode(f"x-access-token:{token}".encode()).decode()
        env |= {
            "GIT_CONFIG_COUNT": "1",
            "GIT_CONFIG_KEY_0": f"http.{url}.extraHeader",
            "GIT_CONFIG_VALUE_0": f"Authorization: Basic {basic}",
        }
    cmd = ["git", "-C", str(repo), *wall.GIT_SAFE, *args]
    feed = {"input": input} if input is not None else {"stdin": subprocess.DEVNULL}
    try:
        r = subprocess.run(cmd, env=env, check=False, capture_output=True, timeout=GIT_SECONDS, **feed)
    except subprocess.TimeoutExpired:
        r = subprocess.CompletedProcess(cmd, 1, b"", b"timed out")
    if check and r.returncode != 0:
        raise RuntimeError(f"git {args[0]}: {_text(r.stderr).strip()[-300:]}")
    return r


def out(repo, *args):
    return _text(git(repo, *args).stdout).strip()


def _text(raw):
    return raw.decode("utf-8", "replace")


# ---- the keeper ----


class Keeper:
    """One session, from the job to the result."""

    def __init__(self, workdir, token):
        self.dir, self.token, self.job = workdir, token, _read(workdir / "job.json")
        self.role, self.inputs = ROLES[self.job["role"]], self.job["inputs"]
        self.home, self.repo, self.branch = workdir.parent.parent.parent, self.inputs["repo"], self.inputs["branch"]
        self.end = time.monotonic() + self.inputs["seconds"] if self.inputs["seconds"] else None
        self.login_of = self.repo or self.inputs["area"]
        self.state = area.state(self.home / "v1" / "areas" / (self.login_of.replace("/", "__") if self.login_of else NO_REPO))
        self.files = self.state / "work" / f"{workdir.name}-files"
        self.clone = self.state / "work" / workdir.name if self.repo else self.files
        self.scratch = wall.session_temp(workdir)  # made only for a role with its own_temp
        self.origin, self.tmp = workdir / "origin.git", workdir / "tmp"
        self.default = self.base = self.start_at = None  # the default branch, its commit, the commit the session starts from
        self.first = None  # start_at, once the clone is ready: from then on there may be commits to bring back

    def left(self, most=None):
        """Seconds until the session's time is up, at most `most`; None: no limit."""
        if self.end is None:
            return most
        left = self.end - time.monotonic()
        if left <= 0:
            raise Fault("timeout", "its time was up")
        return left if most is None else min(left, most)

    def run(self):
        usage, fault, answer = {}, None, None
        try:
            self.set_up()
            answer, usage = self.claude()
        except Fault as e:
            fault, usage = e, getattr(e, "usage", usage)
        except Exception as e:  # noqa: BLE001 (whatever broke, the stage must hear of it)
            fault = Fault("bad-result", f"{type(e).__name__}: {e}"[:500])
        bundle = False
        try:  # after a failed session too: what it committed is kept for the next one
            bundle = self.role.edits and self.first is not None and self.collect()
        except Exception as e:  # noqa: BLE001
            fault = fault or Fault("bad-result", f"its commits cannot be used: {e}"[:500])
        for folder in (self.clone, self.files, self.scratch, self.tmp):
            items.remove_tree(folder)
        if fault:
            return _result(bundle=bundle, usage=usage, error=fault.error, why=str(fault), retry_at=fault.retry_at, repo=self.login_of)
        return _result(ok=True, result=answer, bundle=bundle, usage=usage, commit=self.start_at)

    # the area and the clone

    def set_up(self):
        self.tmp.mkdir(exist_ok=True)
        if self.repo:
            self.fetch()
        with self.area_lock():
            set_up_area(self.state)
        for folder in (self.clone, self.files):
            items.remove_tree(folder)
            folder.mkdir(parents=True, exist_ok=True)
        if self.role.own_temp:
            items.remove_tree(self.scratch)
            self.scratch.mkdir(mode=0o700)  # lint: ok (in /private/tmp: this user's only, and never one that was there already)
        for name, text in self.inputs["files"].items():
            (self.files / name).write_text(text, encoding="utf-8")
        if self.repo:
            self.make_clone()

    @contextlib.contextmanager
    def area_lock(self):
        (self.state / "locks").mkdir(parents=True, exist_ok=True)
        with open(self.state / "locks" / ".set-up.lock", "w") as f:
            fcntl.flock(f, fcntl.LOCK_EX)
            yield

    def fetch(self):
        """origin.git: the default branch and, when GitHub has it, the session's own branch."""
        self.origin.mkdir()
        git(self.origin, "init", "-q", "--bare", "--template=")
        listed = _text(self.github("ls-remote", "--symref", self.job["url"]))
        head = re.search(r"^ref: refs/heads/(\S+)\tHEAD$", listed, re.MULTILINE)
        if not head:
            raise Fault("bad-result", f"{self.repo} has no commits yet")
        self.default = head[1]
        kept = self.branch and f"\trefs/heads/{self.branch}\n" in listed
        into = self.inputs["base"] or self.default  # the branch the change is to be merged into
        refs = [f"+refs/heads/{b}:refs/heads/{b}" for b in sorted({self.default, into, self.branch if kept else into})]
        self.github("fetch", "-q", "--no-tags", self.job["url"], *refs)
        git(self.origin, "symbolic-ref", "HEAD", f"refs/heads/{self.default}")
        self.base = out(self.origin, "rev-parse", f"refs/heads/{self.default}")
        self.start_at = out(self.origin, "rev-parse", f"refs/heads/{self.branch}") if kept else self.base
        if given := self.inputs["commit"]:
            if self.start_at != given:
                raise Fault("bad-result", f"{self.branch} is no longer at {given[:10]}, the commit it was to be checked at")
            # made here from the commit itself: a diff read from the PR may be of another one that was pushed for a moment.
            # In this bare repo no .gitattributes of the change can hide a file's lines.
            diff = _text(git(self.origin, "diff", f"refs/heads/{into}...{given}").stdout).strip()
            self.inputs["files"]["diff.patch"] = diff or "(this PR changes no file)"

    def github(self, *args):
        self.left()
        r = git(self.origin, *args, url=self.job["url"], token=self.token, check=False)
        if r.returncode == 0:
            return r.stdout
        said = _text(r.stderr).strip()[-300:]
        raise Fault("needs-login" if NO_ACCESS.search(said) else API_ERROR, f"GitHub did not give the code of {self.repo}: {said}")

    def sgit(self, cwd, *args, write=(), read=()):
        """git inside sandbox-exec: the only way git runs in a clone."""
        shell = self.state / "shell"
        env = wall.git_env(self.state, caller={}) | {
            "PATH": sandbox.path_value(), "HOME": str(shell), "TMPDIR": str(self.tmp), "GIT_CONFIG_GLOBAL": "/dev/null",
        }  # fmt: skip
        code, said = sandbox.run(
            [sandbox.git_binary(), *wall.GIT_SAFE, *args], write=[cwd, *write], read=[shell, *read], hidden=self.hidden(), cwd=cwd,
            env=env, timeout=GIT_SECONDS, work=self.tmp,
        )  # fmt: skip
        if code != 0:
            raise RuntimeError(f"git {args[0]} in the clone: {'timed out' if code is None else _text(said).strip()[-300:]}")
        return _text(said).strip()

    def hidden(self):
        return [Path.home(), self.home, self.state.parent]

    def make_clone(self):
        copy = ("clone", "-q", "--no-local", "--no-hardlinks", "--template=", "-b", self.default, str(self.origin), ".")
        self.sgit(self.clone, *copy, read=[self.origin])
        if self.role.prepared and (self.clone / "uv.lock").is_file():
            self.prepare(copy)
        if self.branch:
            if self.start_at != self.base:
                self.sgit(self.clone, "fetch", "-q", "--no-tags", str(self.origin), f"refs/heads/{self.branch}", read=[self.origin])
            self.sgit(self.clone, "checkout", "-q", "-B", self.branch, self.start_at)
        self.sgit(self.clone, "remote", "remove", "origin")
        self.first = self.start_at

    def prepare(self, copy):
        """Install the repo's locked packages, from the default branch and before any session has touched the clone."""
        top = prepare.staging_root()
        if not top:
            raise RuntimeError("no per-user temp folder to install the repo's packages from")
        staging = Path(tempfile.mkdtemp(prefix="factory-prepare-", dir=top)).resolve()
        try:
            src = staging / "src"
            src.mkdir()
            self.sgit(src, *copy, read=[self.origin])
            why = prepare.install(
                PREPARE, self.clone, src, sandbox=sandbox, shell=self.state / "shell", cache=prepare.cache_dir(self.state),
                tmp=self.tmp / "prepare", log=self.dir / "prepare.log", hidden=self.hidden(), timeout=int(self.left(GIT_SECONDS)) or 1,
                pydir=wall.python_dir(self.state), what=f"a clone of {self.default}",
            )  # fmt: skip
        finally:
            shutil.rmtree(staging, ignore_errors=True)
        if why:
            log, failed = self.dir / "prepare.log", f"`{' '.join(PREPARE)}` failed: {why}"
            if not self.job["rehearsal"]:
                raise Fault("bad-result", f"{failed}; log: {log}")
            said = (
                log.read_text(encoding="utf-8", errors="replace") if log.is_file() else ""
            )  # it goes with the rehearsal, so say what is in it
            if NO_SERVER.search(said):
                raise Fault(API_ERROR, f"{failed}: no package server could be reached")
            useful = [x.strip() for x in said.splitlines() if re.search(r"[a-z]{3}", x) and not x.startswith(("$ ", "(", "proxy: "))]
            raise Fault("bad-result", ": ".join([failed, *useful[-1:]])[:500])

    # the session

    def command(self, binary):
        """(argv, env) of the session. The env is an allowlist: nothing the factory holds gets in by default."""
        role, name = self.role, self.job["role"]
        plugin = plugincopy.verify(self.state)[0]
        rules = [r for t in role.tools if t in ("Read", "Write", "Edit") for r in wall.scoped_rules(t, self.clone)]
        rules += [*wall.scoped_rules("Read", self.files), *(t for t in role.tools if t not in ("Read", "Write", "Edit", "Bash"))]
        if "Bash" in role.tools:
            rules += [r for r in wall.builder_allowed(self.clone).split(",") if r.startswith("Bash(")] + [MERGE_RULE, "Bash(uv run *)"]
        fs = {"allowRead": [str(self.clone), str(self.files)], "allowWrite": [str(self.clone)]}
        own = {"sandbox": {"filesystem": fs}}
        if role.own_temp:  # its temp files go with the clone, not into the folder later sessions use
            tmp = str(self.scratch)
            fs |= {
                "allowRead": [*fs["allowRead"], tmp],
                "allowWrite": [*fs["allowWrite"], tmp],
                "denyWrite": [
                    *wall.path_variants(self.files),  # what it is given: --add-dir would open it to writes
                    *wall.path_variants(self.state / "shell" / "tmp"),
                    *wall.tool_scratch(),
                    *map(os.path.expanduser, wall.DEFAULT_WRITE),
                ],
            }
            own["env"] = {"TMPDIR": tmp, "CLAUDE_CODE_TMPDIR": tmp, "UV_CACHE_DIR": f"{tmp}/uv-cache"}
        agent = ["--agent", f"agent-factory:{name}"] if (plugin / "agents" / f"{name}.md").is_file() else []
        cmd = [
            binary, "-p", self.prompt(), "--output-format", "json", "--no-session-persistence", "--plugin-dir", str(plugin),
            "--permission-mode", "dontAsk", "--setting-sources", "user", "--settings", json.dumps(own), *wall.MCP_ARGS,
            "--add-dir", str(self.files), *agent, "--tools", ",".join(role.tools), "--allowedTools", ",".join(rules), *self.job["model_args"],
        ]  # fmt: skip
        env = wall.session_env(self.state, binary) | {SCRUB: "1"}
        if "env" in own:  # the Bash tool takes its own folder from the process env: a settings' env comes too late for it
            env["CLAUDE_CODE_TMPDIR"] = own["env"]["CLAUDE_CODE_TMPDIR"]
        if login := claude_login(self.job["claude_item"]):
            env[LOGIN] = login
        return cmd, env

    def prompt(self):
        text = [self.job["prompt"], ""]
        if self.inputs["files"]:
            text.append(f"Your files, in {self.files}: {', '.join(sorted(self.inputs['files']))}")
        if self.repo:
            text.append(f"The repo {self.repo}, your working folder: {self.clone}. Its default branch: {self.default}.")
        if self.branch:
            text.append(
                f"Checked out: branch {self.branch}. "
                + ("Commit your work on it." if self.role.edits else "Nothing you change in it is kept.")
            )
        text.append("Your last message is your result: one JSON object and nothing else.")
        return "\n".join(text)

    def claude(self):
        """(the result JSON, usage). Raises Fault for everything that is not a good result."""
        try:
            binary = wall.claude_binary()
        except wall.NoClaude as e:
            raise Fault(CLAUDE_DOWN, str(e)) from None
        cmd, env = self.command(binary)
        if self.job["rehearsal"]:
            return None, {}
        late, said = False, (self.dir / "claude.json", self.dir / "claude.err")
        with open(said[0], "wb") as o, open(said[1], "wb") as e:  # files, not pipes: what it leaves running may hold a pipe open
            p = sandbox.spawn(cmd, None, env=env, cwd=self.clone, stdin=subprocess.DEVNULL, stdout=o, stderr=e)
            try:
                p.wait(timeout=self.left())
            except subprocess.TimeoutExpired:
                late = True
            finally:
                below = _below(p.pid)
                with contextlib.suppress(ProcessLookupError, PermissionError):
                    os.killpg(p.pid, signal.SIGKILL)
                p.wait()
                _kill(below)
        why = _sweep(sandbox.MARK, [self.clone, self.files, self.scratch])
        if late:
            raise Fault("timeout", f"it ran longer than its {self.inputs['seconds']} seconds")
        if why:
            raise RuntimeError(why)
        return self.answer(claude_result.parse(*(_text(f.read_bytes()) for f in said), p.returncode))

    def answer(self, res):
        usage = {"tokens": res.tokens, "cost": res.raw.get("total_cost_usd") or 0}
        kind = {"usage-limit": USAGE_LIMIT, "needs-login": CLAUDE_DOWN, "api-error": CLAUDE_DOWN}.get(res.kind, "bad-result")
        try:
            if res.kind != "ok":
                login = f"; {LOG_IN}factory-login {self.state.parent}" if res.kind == "needs-login" else ""
                raise Fault(kind, res.why + login, iso(datetime.fromtimestamp(res.reset, UTC)) if res.reset else None)
            try:
                return validate(RESULT_SHAPE[self.job["role"]], last_json(res.text)), usage
            except ContractError as e:
                raise Fault("bad-result", str(e)) from None
        except Fault as e:
            e.usage = usage
            raise

    def collect(self):
        """Bring the session's commits out of the clone: a bundle made inside the sandbox, copied to where no session can
        write, and only that copy verified and fetched. False: it made none."""
        ref = f"refs/heads/{self.branch or self.default}"
        tip = self.sgit(self.clone, "rev-parse", "--verify", f"{ref}^{{commit}}").split()[-1]
        if tip == self.first:
            return False
        made = self.tmp / "out"
        made.mkdir()
        self.sgit(self.clone, "bundle", "create", "-q", str(made / "b"), f"^{self.base}", f"^{self.first}", ref, write=[made])
        copy = sandbox.safe_copy(made / "b", self.dir / "result.bundle")
        git(self.origin, "bundle", "verify", str(copy))
        git(self.origin, "fetch", "-q", "--no-tags", str(copy), f"+{ref}:{RESULT_REF}")
        got = out(self.origin, "rev-parse", RESULT_REF)
        if got != tip:
            raise RuntimeError(f"the bundle holds {got[:10]}, not {tip[:10]}")
        if git(self.origin, "merge-base", "--is-ancestor", self.first, got, check=False).returncode != 0:
            raise RuntimeError(f"the branch no longer holds the commit it started from ({self.first[:10]}): history was rewritten")
        return True


def last_json(text):
    """The last JSON object in a session's answer: alone, in a code fence or after some words. {} when there is none."""
    found, at, decoder = {}, text.find("{"), json.JSONDecoder()
    while at != -1:
        try:
            value, end = decoder.raw_decode(text, at)
            found = value if isinstance(value, dict) else found
        except ValueError:
            end = at + 1
        at = text.find("{", end)
    return found


def claude_login(item):
    """The long-lived Claude token from the keychain, read now; "" when there is none (then the area's own login counts)."""
    cmd = ["security", "find-generic-password", "-s", item, "-w"]
    try:
        r = subprocess.run(cmd, check=False, capture_output=True, text=True, timeout=START_WAIT)
    except (OSError, subprocess.TimeoutExpired):
        return ""
    return r.stdout.strip() if r.returncode == 0 else ""


# ---- the area ----


def set_up_area(state):
    """Make the area, or bring it up to date with the code that runs. The factory owns every file here but the login."""
    if why := wall.uncovered(state.parent):
        raise RuntimeError(why)
    for d in area.DIRS:
        (state / d).mkdir(parents=True, exist_ok=True)
    fixed = {
        "path": f"{state.parent}\n",
        "gitconfig": "[user]\n\tname = Agent Factory\n\temail = factory@localhost\n[commit]\n\tgpgsign = false\n",
        # SCRUB drops this name from the settings' env, and git then stops at the home gitconfig, which the sandbox closes
        "shell/.zshenv": f"export GIT_CONFIG_GLOBAL={shlex.quote(str(state / 'gitconfig'))}\n",
        "shell/.zshrc": "",
        "work/pyproject.toml": wall.STOP_FILE,
    }
    if not (state / "id").exists():
        fixed["id"] = f"{os.urandom(16).hex()}\n"  # lint: ok
    installer = Path.home() / ".claude"
    wall.save_python_dir(state, installer)
    settings = wall.wall_settings(state, installer)
    settings["permissions"]["deny"].remove(MERGE_RULE)
    files = settings["sandbox"]["filesystem"]
    for key in ("allowRead", "allowWrite"):  # each session opens its own clone only (Keeper.command)
        files[key].remove(str(state / "work"))
    files["allowRead"].append(str(wall.stop_file(state)))  # `uv run` in a clone looks in the folder above it and must read this file
    fixed["config/settings.json"] = json.dumps(settings, indent=1) + "\n"
    for name, text in fixed.items():
        path = state / name
        if not path.is_file() or path.read_text(encoding="utf-8") != text:
            tmp = path.with_name(f".{path.name}.factory-tmp")
            tmp.write_text(text, encoding="utf-8")
            tmp.replace(path)
    pin_plugin(state)


def pin_plugin(state):
    """The area's plugin copy: the agents of the code that runs, with a lock that names their hash. Another release replaces
    it (the old copy is archived); a copy that was changed by hand is replaced too."""
    commit = program.identity(ROOT)  # first: a failure here must not leave a copy without a lock
    new = state / f".plugin-new-{os.getpid()}"
    items.remove_tree(new)
    shutil.copytree(ROOT / "agents" / "roles", new / "agents")
    (new / ".claude-plugin").mkdir()
    about = json.loads((ROOT / ".claude-plugin" / "plugin.json").read_text(encoding="utf-8"))
    manifest = {k: about[k] for k in ("name", "version", "description")}
    (new / ".claude-plugin" / "plugin.json").write_text(json.dumps(manifest), encoding="utf-8")
    tree, copy, lock = plugincopy.tree_hash(new), plugincopy.copy_dir(state), plugincopy.lock_path(state)
    with contextlib.suppress(plugincopy.PluginCopyError):
        if plugincopy.verify(state)[1]["tree"] == tree:
            items.remove_tree(new)
            return
    for old in (copy, lock):
        if os.path.lexists(old):
            old.rename(state / "archive" / f"{old.name}-{datetime.now(UTC):%Y%m%dT%H%M%S%f}")
    new.rename(copy)
    plugincopy.write_lock(lock, about["version"], commit, tree)


def main(workdir):
    lock = open(workdir / "lock", "wb")  # noqa: SIM115 (held until this process ends)
    try:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        return  # started twice: the other one goes on
    if (workdir / "handle.json").exists():
        return  # an earlier keeper of this session died: it is lost, not started again
    token, job = sys.stdin.read().strip(), _read(workdir / "job.json")
    mark = os.open(workdir / "mark", os.O_RDONLY | os.O_CREAT | os.O_CLOEXEC, 0o600)  # lint: ok
    sandbox.INHERIT, sandbox.MARK = (mark,), workdir / "mark"
    handle = {"role": job["role"], "host": job["host"], "pid": os.getpid(), "workdir": str(workdir), "started_at": job["started_at"]}
    _write(workdir / "handle.json", handle)
    _write(workdir / "result.json", Keeper(workdir, token).run())


if __name__ == "__main__":
    main(Path(sys.argv[1]))
