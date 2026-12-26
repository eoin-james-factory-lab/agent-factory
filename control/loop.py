"""The loop: `factory run`. Code, not a Claude session.

Each tick re-reads the site config from the site repo, makes a fresh `ctx`, runs one pass of the stages
(control/pipeline.py) and pings the dead-man URL. While `paused: true` only hooks marked `when_paused` run, but the
ping goes on: a paused factory is not a dead one.
The loop keeps nothing between ticks, so killing it anywhere and starting it again just reads the board again; a stage
must be safe to call again on an item it was half-way through. One loop per org: an OS file lock, freed when it dies.
Between ticks it keeps the Mac from idle sleep, except while paused (`KeepAwake`).
"""

import fcntl
import json
import os
import subprocess
import time
from collections import Counter
from datetime import UTC, datetime
from pathlib import Path

import github
from control import board_fields, ontology, pipeline, site
from control.contracts import BoardItem, Ctx
from github import projects
from github.core import keychain_read, outside, roots, urllib_transport
from lib import lock, program

CAFFEINATE = "/usr/bin/caffeinate"  # part of macOS; elsewhere nothing is held


def now():
    return datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


def log(msg):
    print(f"{now()} loop: {msg}", flush=True)


def lock_name(org):
    return f"loop-{org}"


def item_name(issue):
    """repo.type.id of a board item: its issue type when that is an object type (Idea, Dump), else a ticket."""
    kind = (issue["type"] or "").lower()
    return ontology.full_name(issue["repo"].split("/")[1], kind if kind in ontology.default().objects else "ticket", issue["number"])


def board(site_, cfg):
    """The issues of the org's site repo on its board, with their project fields. The board may hold other repos' issues; the
    factory's items all live in the site repo, and a name (factory-site.ticket.7) could not tell two repos apart."""
    core, title = site_.core(cfg), board_fields.spec()["title"]
    found = next((p for p in projects.list_projects(core, site_.org) if p["title"] == title and not p["closed"]), None)
    if not found:
        raise site.SiteError(f"{site_.org} has no open project titled {title!r} (make it with `factory board build {site_.org}`)")
    rows = projects.items(core, found["id"])
    return [BoardItem(item_name(r["issue"]), r["values"]) for r in rows if r["issue"]["repo"] == f"{site_.org}/{site.SITE_REPO}"]


def ping(cfg, keychain=keychain_read, transport=urllib_transport):
    """Tell the dead-man service the loop is alive. The URL is a secret, so a failure logs only the kind of error."""
    item = cfg["dead_man_keychain_item"]
    if not item:
        return
    try:
        status = transport("GET", keychain(item), {}, None)[0]
        if status >= 300:  # lint: ok not an HTTP success
            log(f"dead-man ping answered {status}")
    except Exception as e:  # noqa: BLE001 (a failed ping must not stop the work)
        log(f"dead-man ping failed: {type(e).__name__}")


def new_facts():
    """What one pass did, for a program to judge (control/update.py does). `tick` fills it in as it goes, so a pass that raised has them too."""
    return {
        "settings": False,  # were they read
        "board": False,  # was it read; None on a paused site, where no pass reads it
        "paused": None,
        "calls": 0,  # stage calls made
        "failed": 0,  # of those and of the hooks
        OWN: [],  # each failure of the program's own, in words
        OUTSIDE: [],  # each one of GitHub's or the network's
    }


OWN, OUTSIDE = "own", "outside"


def _blame(facts, what, error):
    """Add this failure to the facts: each exception of a group by itself, after its notes, which name the card it is about."""
    for e, notes in roots(error):
        text = ": ".join([what, *dict.fromkeys(notes), type(e).__name__, str(e)])
        facts[OUTSIDE if outside(e) else OWN].append(text[:500])


def tick(site_, found, ping=ping, todo=(), facts=None, beat=lambda: None):
    """One pass. Returns a line saying what it did. Raises when the config or the board cannot be read (then no ping).
    `todo` is what is left to do once per run: a list holding pipeline.start, taken out as it is called. `facts`: new_facts(), to fill in.
    `beat` is called before each stage and hook."""
    facts = new_facts() if facts is None else facts
    cfg = site_.read()
    facts |= {"settings": True, "paused": cfg["paused"], "board": None if cfg["paused"] else False}
    core = site_.core(cfg)
    github.connect(core, site_.org, board_fields.spec()["title"])  # what set_status writes through
    ctx = Ctx(org=site_.org, cfg=cfg, core=core, read_board=lambda: board(site_, cfg), beat=beat)
    failed = todo.pop()(ctx, found).failed if todo else []
    report = pipeline.tick(ctx, found)
    failed += report.failed
    for what, e in failed:
        log(f"{what}: {type(e).__name__}: {e}")
    facts |= {"calls": len(report.called), "failed": len(failed)}
    if not cfg["paused"]:
        facts["board"] = pipeline.BOARD not in [what for what, _ in failed]
    for what, e in failed:
        if what != pipeline.BOARD:  # that one ends the pass, and `run` adds what ends it
            _blame(facts, what, e)
    for what, e in failed:
        if what == pipeline.BOARD:
            raise e
    ping(cfg)
    if cfg["paused"]:
        return f"paused, no work done, {len(failed)} failed"
    return f"{len(ctx.board())} items on the board, {len(report.called)} stage calls, {len(failed)} failed"


def _note(held, what, facts=None):
    """Say in the lock file what the loop did last and which code it runs: in words for `factory status`, and the facts of its last pass
    for `factory update`. The loop itself decides nothing on it."""
    held.seek(0)
    held.truncate()
    held.write(json.dumps({"at": now(), "did": what, "code": str(program.ROOT)} | ({"pass": facts} if facts else {})))
    held.flush()


def running(org):
    """None when no loop runs for this org, else its last note ({} before the first tick)."""
    try:
        f = (site.home() / "locks" / f"{lock_name(org)}.lock").open(encoding="utf-8")
    except FileNotFoundError:
        return None  # never ran here
    with f:
        try:
            fcntl.flock(f, fcntl.LOCK_SH | fcntl.LOCK_NB)  # shared, so two of these at once do not see each other
            return None
        except BlockingIOError:
            pass
        try:
            return json.loads(f.read())
        except ValueError:
            return {}


def beat_at(org):
    """When the loop last gave a sign of life: each note, and each stage or hook that a pass calls, sets the time of the lock file.
    None: there is no such file."""
    try:
        return (site.home() / "locks" / f"{lock_name(org)}.lock").stat().st_mtime_ns
    except FileNotFoundError:
        return None


class KeepAwake:
    """Call it with True to keep the Mac from idle sleep, with False to let it. A process of macOS's own does it, and ends when this
    one does, however that dies. A closed lid or an empty battery still puts the Mac to sleep."""

    def __init__(self):
        self.held = None

    def __call__(self, on):
        holding = self.held is not None and self.held.poll() is None
        if on and not holding and Path(CAFFEINATE).exists():
            self.held = subprocess.Popen([CAFFEINATE, "-i", "-w", str(os.getpid())], stdin=subprocess.DEVNULL)
        elif holding and not on:
            self.held.terminate()
            self.held.wait()


def run(org, once=False, site_=None, found=None, ping=ping, sleep=time.sleep, awake=None):
    """Tick for ever (or once). 1 at once when another loop runs for this org."""
    site.home().mkdir(parents=True, exist_ok=True)
    try:
        held = lock.acquire(site.home(), lock_name(org))
    except lock.Locked:
        time.sleep(1)  # `factory status` holds the lock for a moment to test it
        try:
            held = lock.acquire(site.home(), lock_name(org))
        except lock.Locked:
            log(f"another loop is running for {org}")
            return 1
    with held:
        _note(held, "starting")
        site_ = site_ or site.Site(org)
        found = pipeline.discover() if found is None else found
        log(f"started for {org}; stages: {', '.join(found) or 'none yet'}")
        wait, todo, awake = None, [pipeline.start], awake or KeepAwake()
        while True:
            rc, facts = 0, new_facts()
            try:
                did = tick(site_, found, ping, todo, facts, lambda: os.utime(held.fileno()))
            except Exception as e:  # noqa: BLE001 (GitHub down or a bad config: say so, try again next tick)
                did, rc = f"tick failed: {type(e).__name__}: {e}", 1
                _blame(facts, "the pass", e)
            log(did)
            _note(held, did, facts)
            if once:
                return rc
            try:
                cfg = site_.last_good()
                wait = cfg["poll_seconds"]
                awake(not cfg["paused"])
            except Exception as e:  # noqa: BLE001 (keep the last known wait)
                if wait is None:
                    log(f"no config has ever been read, so there is nothing to run on: {e}")
                    return 1
                log(f"after the tick: {type(e).__name__}: {e}")
            sleep(wait)


def counts(items):
    return ", ".join(f"{s} {n}" for s, n in Counter(card.status or "no Status" for card in items).most_common()) or "empty"
