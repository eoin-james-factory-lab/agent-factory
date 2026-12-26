"""What `factory pause|start|status|service` do. The Discord buttons call the same functions."""

import argparse
import io
import json
import os
import plistlib
import re
import subprocess
import sys
import tarfile
import tempfile
import time
from collections import Counter
from dataclasses import dataclass
from pathlib import Path
from xml.parsers.expat import ExpatError
from xml.sax.saxutils import escape

from control import config, loop, site
from control.contracts import soon
from github import core
from lib import program

ROOT = Path(__file__).resolve().parent.parent
LABEL = "com.agent-factory.loop"
TEMPLATE = ROOT / "templates" / "launchd" / f"{LABEL}.plist"
PROGRAM = "bin/factory"  # always started with -I
PATHS = ("~/.local/bin", "/opt/homebrew/bin", "/usr/local/bin", "/usr/bin", "/bin")


def command(name, fn, args, *flags, values=()):
    """Run fn(org, options) for `factory <name> [<org>] [flags]`; `values` are the flags that take one. An unknown flag or --help
    runs nothing; a problem is one line on stderr and exit 1, not a traceback."""
    p = argparse.ArgumentParser(prog=f"factory {name}", allow_abbrev=False)
    p.add_argument("org", nargs="?", help="the GitHub org; may be left out when this Mac knows only one")
    for f in flags:
        p.add_argument(f, action="store_true")
    for f in values:
        p.add_argument(f)
    options = p.parse_args(args)
    try:
        return fn(site.org_from(options.org), options)
    except (site.SiteError, config.ConfigError, core.GHError, core.ConfigError, OSError) as e:
        print(f"factory: {e}", file=sys.stderr)
        return 1


def set_paused(org, value, site_=None):
    """Pause or start the factory: a commit to the site config. Returns the line to show."""
    site_ = site_ or site.Site(org)
    if not site_.set_paused(value):
        return "It was paused already." if value else "It was started already."
    at = soon(site_.last_good()["poll_seconds"])
    if value:
        return f"Paused. It stops {at}. A Claude session that is running finishes, and its result waits until the next start."
    return f"Started. It picks up work {at}."


def status(org, site_=None):
    """The lines of `factory status`: the config on GitHub, the loop on this Mac, launchd, the board."""
    site_ = site_ or site.Site(org)
    note = loop.running(org)
    if note is None:
        ran = "not running on this Mac"
    else:
        ran = f"running; last tick {note['at']}: {note['did']}" if note else "running"
    paused = board = "unknown"
    try:
        cfg = config.parse(site_.fetch()[0])
        paused = f"paused: {str(cfg['paused']).lower()}, a tick every {cfg['poll_seconds']} s"
        board = loop.counts(loop.board(site_, cfg))
    except (site.SiteError, config.ConfigError, core.GHError, core.ConfigError) as e:
        if paused == "unknown":
            paused = f"cannot be read: {e}"
        else:
            board = str(e)
    from control import update  # here, for it is built on this module

    updated, others = update.line(), _left_for_others(org)
    return [
        f"site     {org}",
        f"program  {_program(note)}",
        f"config   {paused}",
        f"loop     {ran}",
        f"service  {service_state()[1]}",
        *([f"update   {updated}"] if updated else []),
        f"board    {board}",
        *([f"drop     waiting for the loop of another org: {others}"] if others else []),
    ]


def about(root):
    return f"{program.version(root)} ({program.identity(root)[:12]})"


def _program(note):
    """The version and identity of the copy that the loop runs or, when it does not run, that the service is set up with; and those
    of this program when they are not the same. `note` is the loop's (loop.running)."""
    try:
        if note and "code" in note:
            code, how = Path(note["code"]), "the loop runs"
        elif args := job():
            code, how = Path(args[2]).parent.parent, "the service is set up with"
        elif plist_path().exists():
            return f"cannot be read: {plist_path()} does not start the loop; `factory service install` writes it again"
        else:
            return f"no copy is installed as the service; this program is {about(ROOT)}"
        line = f"{how} {about(code)}"
        same = program.identity(code)[:12] == program.identity(ROOT)[:12] or program.content(code) == program.content(ROOT)
        return line if same else f"{line}, which differs from the program asked, {about(ROOT)}"
    except OSError as e:
        return f"cannot be read: {e}"


def _left_for_others(org):
    """ "other-org 2": the files in the drop folder that this org's loop leaves alone, by the org they name."""
    found = Counter()
    for path in (site.home().parent / "drop").glob("*.json"):
        try:
            theirs = json.loads(path.read_text(encoding="utf-8")).get("org")
        except (OSError, ValueError, AttributeError):  # the loop deals with a file it cannot read
            continue
        if isinstance(theirs, str) and theirs.lower() != org.lower():
            found[theirs] += 1
    return ", ".join(f"{name} {n}" for name, n in sorted(found.items()))


# ---- the launchd job ----


def agents_dir():
    return Path(os.environ.get("FACTORY_LAUNCHAGENTS_DIR") or Path.home() / "Library" / "LaunchAgents")


def plist_path():
    return agents_dir() / f"{LABEL}.plist"


def log_path():
    return site.home().parent / "logs" / "loop-service.log"


def code_home():
    return site.home() / "service"


def job():
    """The command line in the launchd file: python, -I, the program, "run", the org (render_plist writes it). None when there is no file,
    or one that holds no such command line."""
    try:
        found = plistlib.loads(plist_path().read_bytes())["ProgramArguments"]
    except (FileNotFoundError, KeyError, ValueError, TypeError, ExpatError):
        return None
    whole = isinstance(found, list) and len(found) == 5 and all(isinstance(x, str) for x in found)  # lint: ok the five named above
    return found if whole else None


def _git(*args):
    try:
        return program.git(ROOT, *args)
    except program.ProgramError as e:
        raise site.SiteError(str(e)) from e


def code_of(commit=None):
    """The folder the service runs from: the files of one commit (default: the one checked out here), under the factory's home, or this
    program's own files where it has no git (an installed plugin). It is made once and never changed, so nothing done in a checkout or
    a worktree reaches the running loop. Older ones are kept."""
    if commit is None and ROOT.parent == code_home().resolve():
        return ROOT  # this is such a folder
    checkout = program.is_checkout(ROOT)
    if commit is not None and not checkout:
        raise site.SiteError(f"--commit needs a git checkout of the program, and {ROOT} is not one")
    if checkout:
        sha = _git("rev-parse", "--verify", "--end-of-options", f"{commit or 'HEAD'}^{{commit}}").decode().split()[-1]
    else:
        sha = program.content(ROOT)
    folder = code_home() / f"agent-factory-{sha[:12]}"  # lib/program.py reads the identity from the name
    if not folder.exists():
        code_home().mkdir(parents=True, exist_ok=True)
        with tempfile.TemporaryDirectory(prefix=".new-", dir=code_home()) as tmp:
            new = Path(tmp) / folder.name
            if checkout:
                with tarfile.open(fileobj=io.BytesIO(_git("archive", "--format=tar", sha))) as tar:
                    tar.extractall(new, filter="data")
            else:
                program.copy(ROOT, new)
                if program.content(new) != sha:
                    raise site.SiteError(f"{ROOT} changed while it was copied: run this again")
            if not (new / PROGRAM).is_file():
                raise site.SiteError(f"{f'commit {sha[:12]}' if checkout else ROOT} has no bin/factory")
            for path in (new, *new.rglob("*")):
                if path.is_dir():
                    path.chmod(0o755)  # lint: ok whatever the umask is, only the owner can add a file
            new.rename(folder)  # whole or not at all
    return folder


def python():
    """This Python, with -I; from inside a virtual environment the one it was made from, for it may be a worktree's and go away with it."""
    return [sys.executable if sys.prefix == sys.base_prefix else sys._base_executable, "-I"]


def search_path():
    """The PATH of the loop service, and so of the sessions it starts."""
    return os.pathsep.join(os.path.expanduser(p) for p in PATHS)


def render_plist(org, code):
    command = [*python(), str(code / PROGRAM), "run", org]
    values = {
        "LABEL": LABEL,
        "USER_HOME": str(Path.home()),
        "HOME_DIR": str(site.home().parent),
        "PATH": search_path(),
        "LOG": str(log_path()),
    }
    text = TEMPLATE.read_text(encoding="utf-8")
    for k, v in values.items():
        text = text.replace("{{" + k + "}}", escape(v))
    return text.replace("{{ARGUMENTS}}", "\n    ".join(f"<string>{escape(x)}</string>" for x in command))


def launchctl(*args):
    return subprocess.run(["launchctl", *args], check=False, capture_output=True, text=True)


def domain():
    return f"gui/{os.getuid()}"


@dataclass
class Loaded:
    """What launchd holds under a label."""

    args: list  # the command line
    running: bool
    ended: str  # how its process ended, if it has since the job was loaded; else ""


def loaded(label=LABEL):
    """The job as launchd has it, whatever its file says by now; None when it is not loaded."""
    r = launchctl("print", f"{domain()}/{label}")
    if r.returncode != 0:
        return None
    args = re.search(r"^\targuments = \{\n(.*?)^\t\}", r.stdout, re.MULTILINE | re.DOTALL)
    ends = re.findall(r"^\t(last exit code = \d.*|last terminating signal = .*|runs = (?:[2-9]|\d\d+))$", r.stdout, re.MULTILINE)
    return Loaded([line.strip() for line in args[1].splitlines()] if args else [], "\tstate = running\n" in r.stdout, ", ".join(ends))


def disabled():
    """Was the job switched off, as `stop` does? launchd then keeps it off at every login too."""
    return re.search(rf'"{re.escape(LABEL)}" => (?:disabled|true)', launchctl("print-disabled", domain()).stdout) is not None


def service_state():
    """(is it running, one line)."""
    r = launchctl("print", f"{domain()}/{LABEL}")
    if r.returncode != 0:
        return False, "not loaded"
    shown = re.findall(r"^\t((?:state|pid|runs|last exit code) = .*?)\s*$", r.stdout, re.MULTILINE)
    return "state = running" in shown, "loaded: " + ", ".join(shown)


def bootstrap(plist):
    """Load the job of this file. "", or why it did not work."""
    r = launchctl("bootstrap", domain(), str(plist))
    return "" if r.returncode == 0 else f"launchctl bootstrap failed: {r.stderr.strip()}"


def install(org, load=True, commit=None):
    site_ = site.Site(org)
    try:
        site_.fetch()  # stops here when this Mac has no site for the org
    except (core.GHError, core.ConfigError, config.ConfigError):
        site_.reseed()  # the copy's sign-in no longer works: read it again while a person's gh login is at hand
        site_.fetch()  # still broken: stop here, before a job that could never work is loaded
    code = code_of(commit)
    _end_update("`factory service install` was run")
    print(f"the service runs from {code}")
    agents_dir().mkdir(parents=True, exist_ok=True)
    log_path().parent.mkdir(parents=True, exist_ok=True)
    plist_path().write_text(render_plist(org, code), encoding="utf-8")
    print(f"wrote {plist_path()}")
    if not load:
        return 0
    launchctl("enable", f"{domain()}/{LABEL}")  # undoes an earlier `service stop`
    unload()
    if why := bootstrap(plist_path()):
        raise site.SiteError(why)
    print(f"loaded {LABEL}")
    return 0


def _end_update(why):
    """A person decides what runs from here on: an update that is under way must not put its own choice in its place."""
    from control import update  # here, for it is built on this module

    update.give_way(why)


def unload(label=LABEL):
    """Unload the job and wait until it is gone (launchd answers before it has finished). False when it is still there."""
    launchctl("bootout", f"{domain()}/{label}")
    for _ in range(100):  # lint: ok 10 s, then give up
        if launchctl("print", f"{domain()}/{label}").returncode != 0:
            return True
        time.sleep(0.1)  # lint: ok
    return False


def stop():
    """Unload the job and keep it off at the next login too; `service install` turns it on again."""
    _end_update("`factory service stop` was run")
    launchctl("disable", f"{domain()}/{LABEL}")
    if not unload():
        print(f"factory: launchd did not unload {LABEL}: {service_state()[1]}", file=sys.stderr)
        return 1
    print("stopped (it stays off until `factory service install`)")
    return 0
