"""Build stage and session runner, with a stand-in for `claude` (stub_session.py). The runner, its sandboxed git and the pushes to a
local folder that plays GitHub are real. macOS only. Run: `tests/run-all.sh --noclaude build`."""

import json
import os
import pty
import re
import signal
import subprocess
import sys
import threading
import time
from datetime import datetime, timedelta
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from types import SimpleNamespace

ROOT = Path(__file__).resolve().parent.parent.parent
sys.path.insert(0, str(ROOT))
from control import contracts, events
from control.contracts import BLOCK_REASON, REASON, STATE, send_back
from control.stages import timeouts
from delivery import session
from delivery.runner import poll_session, session_dir, start_session, stop_session
from delivery.stages import build
from github import issues
from github.core import outside
from lib import wall
from tests.factory.fakegh.core import MACHINE_BEARER
from tests.factory.stubs import STAGES, TARGET, World

STUB = Path(__file__).resolve().parent / "stub_session.py"
FOUND = {"claim": STAGES["claim"], "build": build}
SECRETS = {"GITHUB_TOKEN": "env-secret-1", "GH_TOKEN": "env-secret-2", "SSH_AUTH_SOCK": "/env-secret-3", "AWS_PROFILE": "env-secret-4"}
ENV_ALLOWED = {
    "PATH",
    "LANG",
    "TERM",
    "HOME",
    "USER",
    "LOGNAME",
    "AGENT_FACTORY_HOME",
    "CLAUDE_CONFIG_DIR",
    session.SCRUB,
    session.LOGIN,
    "__CF_USER_TEXT_ENCODING",
    "LC_CTYPE",
    "PWD",
    "SHLVL",
    "_",
}  # fmt: skip (the last row is what macOS, python and sh add to any process)
session.CLAUDE_ITEM = "agent-factory-test-no-such-item"  # never the real login


def git(folder, *args):
    who = {"GIT_AUTHOR_NAME": "a", "GIT_AUTHOR_EMAIL": "a@b", "GIT_COMMITTER_NAME": "a", "GIT_COMMITTER_EMAIL": "a@b"}
    env = {"PATH": os.environ["PATH"], "GIT_CONFIG_GLOBAL": "/dev/null", "GIT_CONFIG_NOSYSTEM": "1", **who}
    return subprocess.run(["git", "-C", str(folder), *args], check=True, capture_output=True, text=True, env=env).stdout.strip()


class Site(World):
    """A World whose sessions are run by the real runner, and whose target repo is a bare repo in a local folder."""

    def __enter__(self):
        super().__enter__()
        self.home = Path(self._tmp.name).resolve()
        os.environ["AGENT_FACTORY_HOME"] = str(self.home)
        self.old = {k: os.environ.get(k) for k in (*SECRETS, "FACTORY_CLAUDE", "PATH")}
        os.environ.update(SECRETS, FACTORY_CLAUDE=str(STUB))
        self.runner = session
        self.core.cfg["git_url"] = f"file://{self.home}/github"
        self.bare, self.src = self.home / "github" / f"{TARGET}.git", self.home / "src"
        self.src.mkdir()
        self.bare.mkdir(parents=True)
        git(self.bare, "init", "-q", "--bare", "-b", "trunk")
        git(self.src, "init", "-q", "-b", "trunk")
        self.commit("README.md", "start")
        return self

    def __exit__(self, *exc):
        for k, v in self.old.items():
            os.environ.pop(k) if v is None else os.environ.update({k: v})
        super().__exit__(*exc)

    def commit(self, name, text, branch="trunk"):
        git(self.src, "checkout", "-q", "-B", branch)
        (self.src / name).write_text(text, encoding="utf-8")
        git(self.src, "add", name)
        git(self.src, "commit", "-q", "-m", f"source: {name}")
        git(self.src, "push", "-q", str(self.bare), branch)

    def ticket(self, state, mode=""):
        item = self.put(state)
        self.server.issues[("lab/factory-site", contracts.key(item)[1])]["body"] += f"\n\nstub: {mode}\n"
        return item

    def once(self):
        report = self.tick(FOUND)
        assert not report.failed, report.failed

    def until(self, item, *states):
        """Tick until the item is in one of these states."""
        end = time.monotonic() + 90
        while self.status(item) not in states:
            assert time.monotonic() < end, f"still {self.status(item)}; {self.logs()}"
            self.once()
            time.sleep(0.1)
        return self.status(item)

    def logs(self):
        return [p.read_text() for p in (self.home / "v1" / "sessions").glob("*/keeper.log")]

    def saw(self, n=0):
        return json.loads((self.home / f"saw-{n}.json").read_text())

    def branches(self):
        return git(self.bare, "for-each-ref", "--format=%(refname:short)", "refs/heads").split()


def test_ready_ticket_becomes_a_pr():
    with Site() as w:
        item = w.ticket(STATE.READY, "ideas")
        w.until(item, STATE.CHECKING)
        assert [e["to"] for e in w.events()] == [STATE.TAKEN, STATE.BUILDING, STATE.CHECKING]
        assert w.events()[-1]["tokens"] == 100
        (key, pr), claim = next(iter(w.server.pulls.items())), w.claim(item)
        assert key[0] == TARGET and claim["pr"] == f"{TARGET}#1" and (pr["head"]["ref"], pr["base"]["ref"]) == ("factory/1", "trunk")
        assert contracts.check_pr_body(pr["body"]) == "lab/factory-site#1"
        assert (
            "Built it in src and tested it." in pr["body"] and "The output names the line" in pr["body"] and str(w.home) not in pr["body"]
        )
        assert git(w.bare, "log", "--format=%s", "factory/1").split("\n") == ["stub: work-0.txt", "source: README.md"]
        job = json.loads(next((w.home / "v1" / "sessions").glob("*/job.json")).read_text())
        cfg, spare = w.ctx().cfg, timedelta(seconds=job["inputs"]["seconds"])  # it ends before the state's timer would stop it
        assert spare == timedelta(seconds=cfg["limits_seconds"]["building-budget"] - cfg["poll_seconds"] - cfg["heartbeat_seconds"])
        dropped = [json.loads(p.read_text()) for p in (w.home / "drop").glob("*.json")]
        assert [(d["source"], d["parent"], d["ideas"][0]["title"]) for d in dropped] == [("agent-in-work", item, "Colour the output")]


def test_session_gets_an_allowlisted_env_and_no_token():
    with Site() as w:
        item = w.ticket(STATE.TAKEN)
        w.until(item, STATE.CHECKING)
        saw, area = w.saw(), w.home / "v1" / "areas" / TARGET.replace("/", "__") / ".factory"
        assert set(saw["env"]) <= ENV_ALLOWED, set(saw["env"]) - ENV_ALLOWED
        assert session.LOGIN not in saw["env"] and saw["env"][session.SCRUB] == "1"
        assert saw["env"]["CLAUDE_CONFIG_DIR"] == str(area / "config")
        # the session's shell: Claude Code drops GIT_CONFIG_GLOBAL from it, so the area's start file sets it
        shell = {"ZDOTDIR": str(area / "shell"), "PATH": os.environ["PATH"], "HOME": "/var/empty"}
        r = subprocess.run(["zsh", "-c", "git config --global user.name"], env=shell, capture_output=True, text=True, check=False)
        assert r.stdout.strip() == "Agent Factory", r.stderr
        opened = json.loads((area / "config" / "settings.json").read_text())["sandbox"]["filesystem"]
        assert str(area / "work" / "pyproject.toml") in opened["allowRead"], "uv run in a clone stops at a file it may not read"
        assert str(area / "work") not in opened["allowRead"] + opened["allowWrite"], "a session reads no other session's clone"
        for secret in (MACHINE_BEARER, *SECRETS.values()):
            assert secret not in json.dumps(saw), secret
            files = [p for p in (w.home / "v1").rglob("*") if p.is_file()]
            assert len(files) > 20 and not [p for p in files if secret.encode() in p.read_bytes()], secret
        args = saw["args"]
        assert "agent-factory:builder" in args and "claude-opus-5-6" in args and saw["remotes"] == ""
        assert Path(args[args.index("--plugin-dir") + 1]) == area / "plugin" and (area / "plugin.lock").is_file()
        assert not (area / "work" / Path(saw["cwd"]).name).exists()  # the clone is gone


def test_kept_branch_is_continued():
    with Site() as w:
        w.commit("half.txt", "an earlier session's work", "factory/1")
        item = w.ticket(STATE.TAKEN)
        w.until(item, STATE.CHECKING)
        assert "source: half.txt" in w.saw()["log"]
        assert git(w.bare, "log", "--format=%s", "factory/1").split("\n") == ["stub: work-0.txt", "source: half.txt", "source: README.md"]
        send_back(w.ctx(), item, "checker", ["No test covers the bug."])
        pr = next(iter(w.server.pulls.values()))
        body, pr["body"] = pr["body"], "what an earlier session said"
        w.until(item, STATE.CHECKING)
        assert pr["body"] == body and len(w.server.pulls) == 1  # the checker reads there what the builder says now
        assert "Your summary replaces the one on the pull request" in w.saw(1)["args"][1]
        assert "- No test covers the bug." in w.saw(1)["args"][1] and "stub: work-0.txt" in w.saw(1)["log"]
        assert len(w.server.pulls) == 1 and git(w.bare, "log", "-1", "--format=%s", "factory/1") == "stub: work-1.txt"


def test_idea_invalid_goes_to_rethink():
    with Site() as w:
        item = w.ticket(STATE.TAKEN, "invalid")
        assert w.until(item, STATE.CHECKING, STATE.BLOCKED, STATE.RETHINK) == STATE.RETHINK
        assert not w.server.pulls and w.claim(item)["outcome"] == contracts.IDEA_INVALID


def blocked(w, item, reason):
    got = w.until(item, STATE.CHECKING, STATE.BLOCKED, STATE.RETHINK)
    fields = w.fields(item)
    assert (got, fields.get(BLOCK_REASON)) == (STATE.BLOCKED, reason), (got, fields, w.events()[-1])
    assert not w.server.pulls
    return w.events()[-1]["why"]


def test_work_that_may_not_be_pushed_blocks():
    for mode, why in (("denied", ".gitattributes"), ("secret", "github token")):
        with Site() as w:
            said = blocked(w, w.ticket(STATE.TAKEN, mode), REASON.KEEPS_FAILING)
            assert why in said and "ghp_" not in said and w.branches() == ["trunk"], said
    with Site() as w:  # nothing new was committed, but the summary goes into the PR
        w.commit("half.txt", "an earlier session's work", "factory/1")
        said = blocked(w, w.ticket(STATE.TAKEN, "leak"), REASON.KEEPS_FAILING)
        assert "github token" in said and "ghp_" not in said, said


def test_a_ticket_without_a_job_type_blocks():
    for state in (STATE.TAKEN, STATE.SENT_BACK):  # not back to Ready, where it would be taken again for ever
        with Site() as w:
            item = w.ticket(state)
            w.server.issues[("lab/factory-site", contracts.key(item)[1])]["type"] = None
            w.once()
            assert (w.status(item), w.fields(item)[BLOCK_REASON]) == (STATE.BLOCKED, REASON.NEEDS_DECISION)
            assert "cannot build an issue without a type" in w.events()[-1]["why"] and not (w.home / "v1" / "sessions").exists()


def test_a_pr_that_github_refuses_blocks():
    for status, reason in ((403, REASON.NEEDS_ACCESS), (422, REASON.KEEPS_FAILING)):
        with Site() as w:
            w.server.routes.insert(0, ("POST", re.compile(rf"/repos/{TARGET}/pulls"), lambda *_, s=status: (s, {"message": "no"})))
            assert "refused to open a pull request" in blocked(w, w.ticket(STATE.TAKEN, "ideas"), reason) and "factory/1" in w.branches()
            assert list((w.home / "drop").glob("*.json"))  # its follow-ups are kept


def test_no_token_no_session():
    with Site() as w:
        item = w.ticket(STATE.TAKEN)
        w.core.token = lambda: 1 / 0
        w.tick(FOUND)
        assert w.status(item) == STATE.TAKEN and not (w.home / "v1" / "sessions").exists()


def test_the_builder_reads_what_people_said_on_the_ticket():
    with Site() as w:
        item, ctx = w.ticket(STATE.TAKEN), w.ctx()
        issues.comment(ctx.core, *ctx.issue(item), "Use JSON.")
        w.until(item, STATE.CHECKING)
        assert w.saw()["files"]["comments.md"] == "Use JSON.\n"  # and not the factory's own claim comment


def push_answered(code):
    """What `_push` raises when GitHub answers this HTTP status to git."""

    class Answers(BaseHTTPRequestHandler):
        def do_GET(self):
            self.send_error(code)

        def log_message(self, *a):
            pass

    server = HTTPServer(("127.0.0.1", 0), Answers)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    try:
        with Site() as w:
            git(w.home, "clone", "-q", "--bare", str(w.bare), "s/origin.git")
            w.core.cfg["git_url"] = f"http://127.0.0.1:{server.server_port}"
            build._push(w.ctx(), TARGET, {"branch": "factory/1"}, w.home / "s", git(w.bare, "rev-parse", "trunk"))
    except Exception as e:  # noqa: BLE001
        return e
    finally:
        server.shutdown()
    raise AssertionError("pushed")


def test_a_push_that_github_forbids_needs_access():
    e = push_answered(403)
    assert isinstance(e, build.Refused) and e.reason == REASON.NEEDS_ACCESS and "403" in str(e), e


def test_a_push_that_the_network_fails_is_no_fault_of_the_program():
    e = push_answered(502)
    assert outside(e) and "the next tick tries again" in str(e), e
    with Site() as w:
        git(w.home, "clone", "-q", "--bare", str(w.bare), "s/origin.git")
        try:
            build._push(w.ctx(), TARGET, {"branch": "factory/1"}, w.home / "s", "no-such-ref")  # git's own error, not the network's
            raise AssertionError("pushed")
        except RuntimeError as e:
            assert not outside(e), e


def test_invalid_bundle_blocks_after_one_retry():
    with Site() as w:
        w.commit("half.txt", "an earlier session's work", "factory/1")
        old = git(w.bare, "rev-parse", "factory/1")
        said = blocked(w, w.ticket(STATE.TAKEN, "rewrite"), REASON.KEEPS_FAILING)
        assert "history was rewritten" in said and git(w.bare, "rev-parse", "factory/1") == old
        assert (w.home / "saw-1.json").exists() and not (w.home / "saw-2.json").exists()


def test_bad_answer_is_tried_once_more_on_the_same_branch():
    with Site() as w:
        item = w.ticket(STATE.TAKEN, "bad-once")
        w.until(item, STATE.CHECKING)
        assert "stub: work-0.txt" in w.saw(1)["log"] and "builder-retry" in [e["what"] for e in w.events()]
    with Site() as w:
        assert "saved no work" in blocked(w, w.ticket(STATE.TAKEN, "nothing"), REASON.KEEPS_FAILING)


def test_blocked_and_usage_limit_keep_the_branch():
    with Site() as w:
        assert "Which format?" in blocked(w, w.ticket(STATE.TAKEN, "blocked"), REASON.NEEDS_DECISION)
        assert w.branches() == ["factory/1", "trunk"]
    with Site() as w:
        item = w.ticket(STATE.TAKEN, "limit")
        blocked(w, item, REASON.OUTSIDE_DOWN)
        claim = w.claim(item)
        assert claim["error"] == contracts.USAGE_LIMIT and contracts.when(claim["retry_at"]) > w.ctx().now()
        assert w.branches() == ["factory/1", "trunk"] and claim["branch"] == "factory/1"
        taken, back = w.ticket(STATE.TAKEN), w.ticket(STATE.SENT_BACK)  # nothing new starts before the reset
        w.once()
        assert (w.status(taken), w.status(back)) == (STATE.READY, STATE.BLOCKED) and not (w.home / "saw-1.json").exists()
    with Site() as w:  # a second try is a new session too
        item = w.ticket(STATE.TAKEN, "bad-once")
        while "builder-retry" not in [e["what"] for e in w.events()]:
            w.once()
            time.sleep(0.1)
        ctx = w.ctx()
        ctx.event("site.login.claude", contracts.USAGE_LIMIT, contracts.iso(ctx.now() + timedelta(hours=1)))
        blocked(w, item, REASON.OUTSIDE_DOWN)
        assert not (w.home / "saw-1.json").exists()


def test_a_dead_claude_is_asked_again_with_the_login_that_was_dead():
    for said in ("Not logged in · Please run /login", "API Error: 529 Overloaded"):
        with Site() as w:
            real, events.datetime = events.datetime, SimpleNamespace(now=lambda tz, w=w: datetime.now(tz) + w.offset)
            try:
                (w.home / "down").write_text(said)
                item = w.ticket(STATE.TAKEN)
                why = blocked(w, item, REASON.OUTSIDE_DOWN)
                assert w.claim(item)["error"] == contracts.CLAUDE_DOWN and ("factory-login" in why) == ("login" in said), why

                def ask(n, w=w):
                    """Wait for the next question, and for what came of it."""
                    w.advance(w.cfg["outage_retry_seconds"] + 1)
                    end = time.monotonic() + 60
                    while len(found := [e["what"] for e in w.events() if e["item"] == contracts.LOGIN]) < n:
                        assert time.monotonic() < end, w.logs()
                        assert not w.tick({"timeouts": timeouts}).failed
                        time.sleep(0.1)
                    return found[-1]

                assert ask(2) == contracts.CLAUDE_DOWN and w.status(item) == STATE.BLOCKED
                (w.home / "down").unlink()
                assert ask(3) == contracts.CLAUDE_ANSWERS and w.status(item) == STATE.READY
                first, *tries = (w.saw(n) for n in range(3))
                assert [t["env"]["CLAUDE_CONFIG_DIR"] for t in tries] == [first["env"]["CLAUDE_CONFIG_DIR"]] * 2
                args = [s["args"] for s in (first, *tries)]
                assert len({a[a.index("--model") + 1] for a in args}) == 1 and args[1][args[1].index("--tools") + 1] == "Read"
                assert not list((w.home / "v1" / "sessions").glob("claude-question-*/origin.git"))  # GitHub is not needed for it
            finally:
                events.datetime = real


def test_a_kill_after_the_push_opens_one_pr():
    with Site() as w:
        item, real = w.ticket(STATE.TAKEN), build.update_claim

        def killed(ctx, item, **changes):
            if "pr" in changes:
                raise KeyboardInterrupt
            return real(ctx, item, **changes)

        build.update_claim = killed
        try:
            w.until(item, STATE.CHECKING)
            raise AssertionError("not killed")
        except KeyboardInterrupt:
            pass
        finally:
            build.update_claim = real
        assert len(w.server.pulls) == 1 and w.claim(item)["pr"] is None
        w.until(item, STATE.CHECKING)
        assert len(w.server.pulls) == 1 and w.claim(item)["pr"] == f"{TARGET}#1"


def wait(ctx, handle):
    end = time.monotonic() + 60
    while (got := poll_session(ctx, handle)) is None:
        assert time.monotonic() < end
        time.sleep(0.1)
    return got


def gone(pid):
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return True
    return False


def test_runner_stops_loses_and_times_out():
    with Site() as w:
        ctx, inputs = w.ctx(), {"files": {"ticket.md": "stub: hang"}, "repo": TARGET, "branch": "factory/1"}
        workdir = session_dir(ctx, "r1", "builder", 0)
        handle = start_session(ctx, "builder", "build", workdir, inputs)
        assert start_session(ctx, "builder", "build", workdir, inputs) == handle  # one folder is one session
        while not (w.home / "left-0").exists():
            assert poll_session(ctx, handle) is None
            time.sleep(0.1)
        assert not wall.session_temp(workdir).exists()  # a builder gets no temp folder of its own
        stop_session(ctx, handle)
        assert poll_session(ctx, handle).error == "lost" and gone(w.saw()["pid"]) and gone(int((w.home / "left-0").read_text()))
        assert start_session(ctx, "builder", "build", workdir, inputs) == handle and poll_session(ctx, handle).error == "lost"
        late = start_session(ctx, "builder", "build", session_dir(ctx, "r1", "builder", "0-1"), {**inputs, "seconds": 8})
        got = wait(ctx, late)
        assert got.error == "timeout" and gone(w.saw(1)["pid"]) and gone(int((w.home / "left-1").read_text())), got
        try:
            poll_session(ctx, {**handle, "workdir": "/tmp/elsewhere"})
            raise AssertionError("a folder outside the factory was accepted")
        except contracts.ContractError:
            pass


def test_the_sweep_leaves_a_persons_shell_alone():
    with Site() as w:
        mark = w.home / "mark"
        mark.touch()
        left = subprocess.Popen(["sleep", "300"], cwd=w.src, start_new_session=True)
        shell, _ = pty.fork()
        if not shell:
            os.chdir(w.src)
            os.execvp("sleep", ["sleep", "300"])
        time.sleep(0.5)
        assert session._sweep(mark, [w.src]) == "" and left.wait(timeout=5) == -signal.SIGKILL
        assert os.waitpid(shell, os.WNOHANG) == (0, 0)  # it still runs
        os.kill(shell, signal.SIGKILL)
        os.waitpid(shell, 0)


def test_the_same_runner_serves_other_roles_with_and_without_a_repo():
    with Site() as w:
        ctx, files = w.ctx(), {"ticket.md": "stub: check"}
        for n, (role, repo) in enumerate((("shaper", TARGET), ("shaper", None), ("checker", None))):
            handle = start_session(ctx, role, "look", session_dir(ctx, "r1", role, n), {"files": files, "repo": repo})
            got, args = wait(ctx, handle), w.saw(n)["args"]
            if role == "checker":  # the weekly results page is checked without a clone
                assert got.ok and got.verdict == "PASS" and got.bundle is None, got
            else:
                assert args[args.index("--tools") + 1] == "Read,Grep,Glob" and "Bash" not in args[args.index("--allowedTools") + 1]


def test_a_session_does_not_run_when_its_branch_left_the_commit_it_was_given():
    with Site() as w:
        w.commit("work.txt", "built", "factory/1")
        given = git(w.bare, "rev-parse", "factory/1")
        ctx, files = w.ctx(), {"ticket.md": "stub: check", "diff.patch": "+x"}
        inputs = {"files": files, "repo": TARGET, "branch": "factory/1", "commit": given}
        got = wait(ctx, start_session(ctx, "checker", "check it", session_dir(ctx, "r1", "checker", 0), inputs))
        assert got.ok and got.commit == given, got
        diff = w.saw()["files"]["diff.patch"]  # made from the commit itself, whatever the stage read from the PR
        assert "+++ b/work.txt" in diff and "+built" in diff and "+x" not in diff.splitlines(), diff
        w.commit("more.txt", "pushed after the diff was read", "factory/1")
        got = wait(ctx, start_session(ctx, "checker", "check it", session_dir(ctx, "r1", "checker", 1), inputs))
        assert got.error == "bad-result" and f"is no longer at {given[:10]}" in got.why, got
        assert len(list(w.home.glob("saw-*"))) == 1  # Claude was not asked


def test_the_diff_is_against_the_branch_the_change_goes_into():
    with Site() as w:
        git(w.src, "push", "-q", str(w.bare), "trunk:release")
        w.commit("newer.txt", "on the default branch only")
        w.commit("work.txt", "built", "factory/1")
        given = git(w.bare, "rev-parse", "factory/1")
        ctx, files = w.ctx(), {"ticket.md": "stub: check", "diff.patch": "+x"}
        inputs = {"files": files, "repo": TARGET, "branch": "factory/1", "commit": given}
        for n, (base, newer) in enumerate(((None, False), ("release", True))):
            run = session_dir(ctx, "r1", "checker", n)
            got = wait(ctx, start_session(ctx, "checker", "check it", run, {**inputs, "base": base}))
            diff = w.saw(n)["files"]["diff.patch"]
            assert got.ok and "+++ b/work.txt" in diff and ("+++ b/newer.txt" in diff) == newer, (base, got, diff)


def check(w, mode):
    """One checker session on the branch factory/1; (its result, its folder, the settings it was given)."""
    ctx, workdir = w.ctx(), session_dir(w.ctx(), "r1", "checker", 0)
    files = {"ticket.md": f"stub: {mode}", "diff.patch": "+x"}
    got = wait(ctx, start_session(ctx, "checker", "check it", workdir, {"files": files, "repo": TARGET, "branch": "factory/1"}))
    args = w.saw()["args"]
    return got, workdir, args, json.loads(args[args.index("--settings") + 1])


def test_a_checker_runs_code_in_the_builders_sandbox_and_leaves_nothing_behind():
    with Site() as w:
        w.commit("work.txt", "built", "factory/1")
        got, workdir, args, own = check(w, "check")
        assert got.ok and got.verdict == "PASS", got
        assert (
            args[args.index("--tools") + 1] == "Read,Write,Edit,Bash,Grep,Glob"
            and "Bash(uv run *)" in args[args.index("--allowedTools") + 1]
        )
        work = w.home / "v1" / "areas" / TARGET.replace("/", "__") / ".factory" / "work"
        clone, temp, fs = str(work / workdir.name), str(wall.session_temp(workdir)), own["sandbox"]["filesystem"]
        assert w.saw()["cwd"] == clone and w.saw()["remotes"] == "" and session.LOGIN not in w.saw()["env"]
        assert fs["allowWrite"] == [clone, temp] and set(fs["denyWrite"]) >= {str(work.parent / "shell" / "tmp"), *wall.tool_scratch()}
        assert own["env"]["TMPDIR"] == own["env"]["CLAUDE_CODE_TMPDIR"] == temp
        assert not list(work.glob(f"{workdir.name}*")) and not Path(temp).exists()  # the clone, its files and its temp folder are gone


def test_a_checker_sees_exit_statuses_and_writes_no_shared_folder():
    with Site() as w:
        w.commit("work.txt", "built", "factory/1")
        got, _, args, own = check(w, "check")
        assert got.ok, got
        fs, temp = own["sandbox"]["filesystem"], w.saw()["env"].get("CLAUDE_CODE_TMPDIR")
        # the Bash tool's files, and so each exit status: a folder named in the process env (a settings' env comes too late),
        # short (a long path falls back to the shared folder) and writable
        assert temp and len(temp) <= 24 and temp in fs["allowWrite"], temp
        assert not [d for d in fs["denyWrite"] if Path(temp).is_relative_to(d)], temp
        shared = [*wall.tool_scratch(), *wall.path_variants(args[args.index("--add-dir") + 1])]
        assert set(shared) <= set(fs["denyWrite"]), fs["denyWrite"]
        assert not [a for a in fs["allowWrite"] for d in shared if Path(a).is_relative_to(d)], fs["allowWrite"]
        ctx, stopped = w.ctx(), session_dir(w.ctx(), "r1", "checker", 1)
        inputs = {"files": {"ticket.md": "stub: hang"}, "repo": TARGET, "branch": "factory/1"}
        handle = start_session(ctx, "checker", "check it", stopped, inputs)
        while not (w.home / "left-1").exists():
            assert poll_session(ctx, handle) is None
            time.sleep(0.1)
        assert wall.session_temp(stopped).is_dir()
        stop_session(ctx, handle)
        assert not wall.session_temp(stopped).exists()  # a stopped checker leaves no temp folder


def test_nothing_a_checker_writes_reaches_the_pull_request():
    with Site() as w:
        w.commit("work.txt", "built", "factory/1")
        before = git(w.bare, "for-each-ref")
        got, workdir, *_ = check(w, "meddle")  # it edits a file, adds one and commits
        assert (
            got.ok
            and got.commit == git(w.bare, "rev-parse", "factory/1")
            and got.bundle is None
            and not (workdir / "result.bundle").exists()
        ), got
        assert git(w.bare, "for-each-ref") == before
        r = subprocess.run(["grep", "-rl", "from the checker", str(w.home / "v1" / "areas")], capture_output=True, text=True, check=False)
        assert r.stdout == "", r.stdout


def test_locked_packages_are_installed_before_the_session():
    with Site() as w:
        tools = w.home / "tools"
        tools.mkdir()
        uv = '#!/bin/sh\n[ "$1" = sync ] || exit 1\necho "$@"\nmkdir -p "$UV_PROJECT_ENVIRONMENT" && : > "$UV_PROJECT_ENVIRONMENT/installed"\n'
        (tools / "uv").write_text(uv)
        (tools / "uv").chmod(0o755)
        os.environ["PATH"] = f"{tools}:{os.environ['PATH']}"
        w.commit("uv.lock", "version = 1\n")
        item = w.ticket(STATE.TAKEN)
        w.until(item, STATE.CHECKING)
        log = next((w.home / "v1" / "sessions").glob("*/prepare.log")).read_text()
        assert w.saw()["venv"] and "sync --frozen --no-install-workspace" in log, log


def test_a_package_server_that_cannot_be_reached_is_no_fault_of_a_rehearsal():
    """A rehearsal tests this program. A real session keeps its own error, which decides what happens to its ticket."""
    for script, error, why in (
        ("/usr/bin/curl -s https://packages.invalid/a.whl\nexit 1\n", session.API_ERROR, "no package server could be reached"),
        ("echo 'error: the lock is broken'\necho '  |  ^'\nexit 1\n", "bad-result", "error: the lock is broken"),
    ):
        with Site() as w:
            tools = w.home / "tools"
            tools.mkdir()
            (tools / "uv").write_text(f"#!/bin/sh\n{script}")
            (tools / "uv").chmod(0o755)
            os.environ["PATH"] = f"{tools}:{os.environ['PATH']}"
            w.commit("uv.lock", 'version = 1\n[[package]]\nname = "a"\nurl = "https://packages.invalid/a.whl"\n')
            try:
                session.rehearse(w.ctx(), 60)
                raise AssertionError("it was set up")
            except session.Fault as e:
                logs = [p.read_text() for p in (w.home / "v1" / "sessions").glob("*/prepare.log")]
                assert e.error == error and "uv sync" in str(e) and why in str(e), (e.error, e, logs)
                assert "prepare.log" not in str(e)  # it is removed with the rehearsal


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
