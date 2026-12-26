"""`factory update`: replace the copy that the service runs by this program, watch it do real work, and put the previous copy back when it
is not healthy. No person has to be there.

  the command   makes the new copy, tests it on its own (`check`), writes the record and starts the watcher
  the watcher   a launchd job of its own: switches to the new copy, judges its passes, and accepts it or goes back

What holds at every moment, so that a kill or a power cut may come at any of them:
- The launchd file that a login reads names the previous copy until the new one is accepted. Until then the new one is loaded from a file of
  the same content in this module's folder, which no login reads. Accepting is the one rename that puts that file in place.
- The watcher is not in the folder that a login reads either. launchd starts it again when it is killed, and it goes on from the record.
  After a login only the previous copy runs, and `line` says that the update was cut short.
- The record says what is to be done next before it is done, and each step may be done twice.

In <home>/v1/update: update.json (the record of the last update), the two launchd files, and `check`, the home in which the new copy is
tested. The log of all updates is <home>/logs/update.log.
"""

import contextlib
import fcntl
import json
import os
import plistlib
import shutil
import subprocess
import sys
import time
from collections import Counter
from pathlib import Path

if __name__ == "__main__":
    sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from control import config, loop, pipeline, service, site
from control.contracts import Ctx, uptime
from delivery import session
from github.core import outside
from lib import items, lock

LABEL = "com.agent-factory.update"
LOCK = "update"  # held by the command until the watcher is loaded, then by the watcher
LIMITS = {  # seconds this Mac is awake. The one place for them; the record takes a copy, which is what the watcher goes by
    # Without a sign of life. The longest that one stage works is one push and some calls to GitHub, each over after a minute at most.
    "silence": session.GIT_SECONDS + 900,  # lint: ok
    # A whole pass, for one that goes on for ever has signs of life too. As long as four stages that all take the longest.
    "whole_pass": 4 * (session.GIT_SECONDS + 900),  # lint: ok
    # Setting one session up: two git commands and the packages may each take their full time, and there is some room.
    "setup": 4 * session.GIT_SECONDS,  # lint: ok
    "back": 90,  # lint: ok the previous copy is up within seconds; launchd waits 30 between two starts of a job
    "steady": 10,  # lint: ok so long the previous copy must stay up: launchd kills a job that it is still unloading after 5
    "retry": 60,  # lint: ok between two tries to go back
    "wait": 2700,  # lint: ok for the command; the watcher goes on after it. A good copy is through long before that
}
RECORDED, SWITCHING, WATCHING, RETURNING = (
    "recorded",
    "switching",
    "watching",
    "returning",
)  # what the watcher does: switch (or go on with it), judge, go back
ACCEPTED, RETURNED, GIVEN_UP = "accepted", "returned", "given up"
DONE = (ACCEPTED, RETURNED, GIVEN_UP)


def folder():
    return site.home() / "update"


def log_path():
    return site.home().parent / "logs" / "update.log"


def _trial_plist():
    return folder() / f"{service.LABEL}.plist"


# ---- the record ----


def read():
    """The record of the last update, or None."""
    try:
        return json.loads((folder() / "update.json").read_text(encoding="utf-8"))
    except (FileNotFoundError, ValueError):
        return None


def _write(path, data):
    """Whole or not at all, and on the disk before this returns: a power cut leaves the old file or the new one, never an empty one."""
    tmp = path.with_name(f".{path.name}.new")
    with open(tmp, "wb") as f:
        os.fchmod(f.fileno(), 0o644)  # lint: ok launchd takes no file that others can write
        f.write(data)
        f.flush()
        os.fsync(f.fileno())
        if hasattr(fcntl, "F_FULLFSYNC"):  # macOS: fsync alone may leave it in the drive's own memory
            fcntl.fcntl(f, fcntl.F_FULLFSYNC)
    tmp.replace(path)
    at = os.open(path.parent, os.O_RDONLY)
    try:
        os.fsync(at)
    finally:
        os.close(at)


def _save(rec, **changes):
    rec = rec | changes
    _write(folder() / "update.json", json.dumps(rec, indent=1).encode())
    return rec


def _end(rec, state, **changes):
    rec = _save(rec, state=state, **changes)
    items.remove_tree(folder() / "check")
    return rec


def give_way(why):
    """End an update that is under way, because a person has just said what the service is to do."""
    rec = read()
    if not rec or rec["state"] in DONE:
        return
    if not service.unload(LABEL):
        raise site.SiteError(f"launchd did not unload {LABEL}, which watches an update")
    rec = read()
    if rec["state"] not in DONE:
        _end(rec, GIVEN_UP, why=why)


def line():
    """How the last update stands, for `factory status`; None when there was none."""
    rec = read()
    if not rec:
        return None
    new, old, state = rec["new"]["about"], rec["previous"]["about"], rec["state"]
    if state not in DONE and service.job() == rec["new"]["args"]:
        state = ACCEPTED  # that file is what accepts it; the record is written after it
    if state == ACCEPTED:
        said = f"{new} was accepted in the place of {old}"
        if rec.get("paused"):
            said += "; the site was paused, so it had worked on no ticket"
    elif state == RETURNED:
        said = f"{new} was not healthy: {rec['why']}. {old} was put back"
    elif state == GIVEN_UP:
        said = f"the update to {new} was given up: {rec['why']}"
    elif not service.loaded(LABEL):
        said = f"the update to {new} was cut short (by a restart, a logout or a stopped command) before it was accepted. "
        said += f"The service is set up with {old}"
    elif state in (RECORDED, SWITCHING):
        said = f"{new} is about to take the place of {old}"
    elif state == RETURNING:
        said = f"{new} is not healthy: {rec['why']}. {old} is being put back"
        if rec.get("tries"):
            said += f"; that failed {rec['tries']} times and is tried again: {rec['error']}"
    else:
        said = f"{new} runs and is not confirmed yet: {rec.get('waiting') or 'its first pass, and the test after it, are not over'}. "
        said += f"It is accepted by itself after a pass without a fault; until then a login starts {old}"
    return f"{rec['at']}: {said}"


# ---- the test of a copy on its own ----


def check(org, code, limit):
    """Can the program in `code` read this site's settings, find its stages and set a session up? (None, "") when it can, else (loop.OWN
    or loop.OUTSIDE, why). It works in a home of its own, so nothing that the running factory uses is touched; its packages are kept there
    from one check to the next, so the second needs no package server. It gets the environment that the service gives."""
    home = folder() / "check"
    (home / "v1" / "config").mkdir(parents=True, exist_ok=True)
    shutil.copyfile(site.Site(org).copy, home / "v1" / "config" / f"{org}.yaml")
    env = {k: os.environ[k] for k in ("HOME", "USER", "LOGNAME", "TMPDIR") if k in os.environ} | {"PATH": service.search_path()}
    cmd = [*service.python(), str(code / "control" / "update.py"), "check", org, str(home), str(limit)]
    try:
        r = subprocess.run(cmd, check=False, capture_output=True, text=True, env=env, cwd="/", stdin=subprocess.DEVNULL, timeout=2 * limit)
    except subprocess.TimeoutExpired:
        return loop.OWN, f"its test was not over after {2 * limit} seconds"
    if r.returncode == 0:
        return None, ""
    said = (r.stderr.strip().splitlines() or [f"exit code {r.returncode}"])[-1]
    return loop.OUTSIDE if r.returncode == os.EX_TEMPFAIL else loop.OWN, said


def _check_here(org, home, limit):
    os.environ["AGENT_FACTORY_HOME"] = home
    try:
        site_ = site.Site(org)
        config.parse(site_.copy.read_text(encoding="utf-8"))  # Site would go and ask `gh` for better ones
        cfg = site_.read()
        if not pipeline.discover():
            raise site.SiteError("it finds no stage")
        session.rehearse(Ctx(org=org, cfg=cfg, core=site_.core(cfg), read_board=list), int(limit))
        return 0
    except Exception as e:  # noqa: BLE001 (whatever it is, this copy does not work here)
        print(" ".join(f"{type(e).__name__}: {e}".split()), file=sys.stderr)
        return os.EX_TEMPFAIL if outside(e) or getattr(e, "error", None) == session.API_ERROR else 1


# ---- the command ----


def run(org):
    os.umask(0o022)  # lint: ok nobody but the owner writes to what this makes
    previous = service.job()
    if not previous or previous[-1].lower() != org.lower():
        raise site.SiteError(f"no service is set up for {org}, so there is nothing to update: bin/factory service install {org}")
    org = previous[-1]  # as the service writes it
    try:
        held = lock.acquire(site.home(), LOCK)
    except lock.Locked:
        raise site.SiteError(f"an update is under way. {line() or ''}") from None
    with held:
        rec = read()
        if service.loaded(LABEL):
            if rec and rec["state"] not in DONE:
                raise site.SiteError(f"an update is under way. {line()}")
            service.unload(LABEL)
        _must_run(org, previous)
        code = service.code_of()
        plist = service.render_plist(org, code)
        args = plistlib.loads(plist.encode())["ProgramArguments"]
        if args[2] == previous[2]:
            print(f"the service runs this program already: {service.about(code)}")
            return 0
        rec = {
            "org": org,
            "at": loop.now(),
            "state": RECORDED,
            "previous": {"args": previous, "about": service.about(Path(previous[2]).parent.parent)},
            "new": {"args": args, "about": service.about(code)},
            "limits": LIMITS,
            "known": None,
        }
        print(f"testing {rec['new']['about']} in {code}", flush=True)
        items.remove_tree(folder() / "check")
        kind, why = check(org, code, LIMITS["setup"])
        if kind:
            items.remove_tree(folder() / "check")
            raise site.SiteError(f"nothing was changed: {rec['new']['about']} does not work here: {why}")
        _must_run(org, previous)  # the test took a while: somebody may have stopped the service
        log_path().parent.mkdir(parents=True, exist_ok=True)
        _write(_trial_plist(), plist.encode())
        _write(folder() / f"{LABEL}.plist", _watcher_plist(plist, org, code))
        note = loop.running(org) or {}
        if note.get("code") == str(_code(rec["previous"])) and "pass" in note:
            rec["known"] = note["pass"][loop.OWN]  # what fails already
        rec = _save(rec)
        if why := service.bootstrap(folder() / f"{LABEL}.plist"):
            _end(rec, GIVEN_UP, why=why)
            raise site.SiteError(f"nothing was changed: {why}")
    return _follow(LIMITS["wait"])


def _must_run(org, previous):
    """Only a service that runs, and runs what a login would start, is replaced: that is what there is to go back to."""
    seen = service.loaded()
    if not seen or seen.args != previous or service.job() != previous:
        what = "runs another copy than its launchd file names" if seen else "is not loaded"
        raise site.SiteError(f"the service {what}, so nothing was updated: bin/factory service install {org}")


def _watcher_plist(plist, org, code):
    """The loop's launchd file with another program: started again when it does not end by itself, and in no login."""
    job = plistlib.loads(plist.encode())
    job |= {
        "Label": LABEL,
        "ProgramArguments": [*service.python(), str(code / "control" / "update.py"), "watch"],
        "KeepAlive": {"SuccessfulExit": False},
        "StandardOutPath": str(log_path()),
        "StandardErrorPath": str(log_path()),
    }
    job["EnvironmentVariables"] |= {"FACTORY_LAUNCHAGENTS_DIR": str(service.agents_dir())}
    del job["ThrottleInterval"]
    return plistlib.dumps(job)


def _follow(limit):
    """Say how it goes until it is over. The watcher needs nobody to look."""
    end, said = uptime() + limit, None
    with contextlib.suppress(KeyboardInterrupt):
        while True:
            watched = service.loaded(LABEL)  # before the record: the watcher writes the end there, and then goes
            state, now = read()["state"], line()
            if now != said:
                print(now, flush=True)
                said = now
            if state in DONE:
                return 0 if state == ACCEPTED else 1
            if not watched:
                return 1
            if uptime() > end:
                break
            time.sleep(1)
    print("The update is not confirmed. It goes on without this command: `factory status` says how it stands.")
    return 1


# ---- the watcher ----


def watch():
    """What the job runs. Whatever breaks here ends it with an error, and launchd starts it again."""
    while True:
        try:
            held = lock.acquire(site.home(), LOCK)
            break
        except lock.Locked:
            time.sleep(1)  # the command holds it until it has loaded this job
    with held:
        rec, said = read(), None
        while rec and rec["state"] not in DONE:
            rec = _step(rec)
            if (now := line()) != said:
                loop.log(f"update: {now}")
                said = now
        service.launchctl("bootout", f"{service.domain()}/{LABEL}")  # the job has nothing left to do; this ends it
    return 0


# What may be loaded in each state, when nobody but this update has touched the service. None: nothing, between an unload and a load.
MAY_RUN = {
    RECORDED: ("previous",),
    SWITCHING: ("previous", "new", None),
    WATCHING: ("new",),  # launchd keeps a job loaded that ends or fails
    RETURNING: ("previous", "new", None),
}


def _overruled(rec):
    """Has a person stopped or installed the service since, also with an older program that knows nothing of updates? Then this update has
    no say any more. How, or ""."""
    seen, file = service.loaded(), service.job()
    which = next((copy for copy in ("previous", "new") if seen and seen.args == rec[copy]["args"]), "other" if seen else None)
    if service.disabled() or (not seen and None not in MAY_RUN[rec["state"]]):
        return "the service was stopped"
    if file != rec["previous"]["args"] or which not in MAY_RUN[rec["state"]]:
        return "something else was installed as the service"
    return ""


def _step(rec):
    if rec["state"] == WATCHING and service.job() == rec["new"]["args"]:  # stopped between the two writes of _accept
        return _end(rec, ACCEPTED)
    if why := _overruled(rec):
        return _end(rec, GIVEN_UP, why=why)
    return STEPS[rec["state"]](rec)


def _load(rec, plist):
    """Put the job of this file in the place of the one that is loaded. "", or why it did not work."""
    if not service.unload():
        return "launchd did not unload the copy that runs"
    return _overruled(rec) or service.bootstrap(plist)


def _switch(rec):
    if rec["state"] == RECORDED:
        rec = _save(rec, state=SWITCHING)  # from here on it is this update that unloads the service
    seen = service.loaded()
    if not (seen and seen.args == rec["new"]["args"]) and (why := _load(rec, _trial_plist())):
        return _save(rec, state=RETURNING, why=why)
    return _save(rec, state=WATCHING, heard=uptime(), passed=uptime())


def _judge(rec):
    """One look at the new copy: accept it, go back, or look again a second later."""
    code, limits, seen = _code(rec["new"]), rec["limits"], service.loaded()
    if seen and seen.ended:
        return _save(rec, state=RETURNING, why=f"it ended ({seen.ended})")
    note = loop.running(rec["org"]) or {}
    facts = note.get("pass") if note.get("code") == str(code) else None
    if facts and (why := _own_fault(rec, facts)):
        return _save(rec, state=RETURNING, why=f"its pass failed: {why}")
    waiting = facts and next(iter(facts[loop.OUTSIDE]), "")
    if facts and not waiting and not (facts["settings"] and facts["board"] is not False):
        waiting = f"it could not read the settings and the board, and neither could the previous copy: {facts[loop.OWN][0]}"
    if facts and not waiting and rec.get("works"):
        return _accept(rec, facts["paused"])
    if facts and note["at"] != rec.get("last"):
        kind = None
        if not waiting:
            kind, waiting = check(rec["org"], code, limits["setup"])
        if kind == loop.OWN:
            return _save(rec, state=RETURNING, why=f"it cannot set a session up: {waiting}")
        return _save(rec, last=note["at"], waiting=waiting, works=not waiting, heard=uptime(), passed=uptime())
    if (beat := loop.beat_at(rec["org"])) not in (None, rec.get("beat")):
        rec = rec | {"beat": beat, "heard": uptime()}
    now = uptime() - (_pause(rec["org"]) if "last" in rec else 0)
    why = ""
    if now - rec["heard"] > limits["silence"]:
        why = f"it gave no sign of life for {limits['silence']} seconds"
    elif now - rec["passed"] > limits["whole_pass"]:
        why = f"its pass was not over after {limits['whole_pass']} seconds"
    if why:
        if not (down := _github_down(rec["org"])):
            return _save(rec, state=RETURNING, why=why)
        return _save(rec, waiting=down, heard=uptime(), passed=uptime())
    time.sleep(1)
    return rec


def _own_fault(rec, facts):
    """The first failure in this pass that counts against the new copy, or "". One that the previous copy had in its last pass does not, as
    often as it was there."""
    known = rec["known"]
    why = next(iter(Counter(facts[loop.OWN]) - Counter(known or [])), "")
    if why and known is None:
        why += (
            ". The previous copy left no result that says whether it failed there too. If it did, install the new copy without this "
            f"comparison: bin/factory service install {rec['org']}"
        )
    return why


def _code(copy):
    return Path(copy["args"][2]).parent.parent.resolve()  # as the loop names itself


def _pause(org):
    """The seconds between two passes."""
    return config.parse(site.Site(org).copy.read_text(encoding="utf-8"))["poll_seconds"]


def _github_down(org):
    """Why GitHub cannot be reached, or "": a copy that waits for it is silent without a fault of its own."""
    try:
        site.Site(org).fetch()
    except Exception as e:  # noqa: BLE001 (any other fault is not GitHub's)
        return f"{type(e).__name__}: {e}" if outside(e) else ""
    return ""


def _accept(rec, paused):
    os.sync()  # the copy itself reaches the disk before the file that names it
    _write(service.plist_path(), _trial_plist().read_bytes())
    return _end(rec, ACCEPTED, paused=paused)


def _go_back(rec):
    """One look at the return. The launchd file that a login reads still names the previous copy, so that file is loaded; the return is over
    once that copy has stayed up for a while."""
    limits, now, seen = rec["limits"], uptime(), service.loaded()
    if seen and seen.args == rec["previous"]["args"]:
        up = seen.running and loop.running(rec["org"]) is not None
        rec = {"since": now} | rec | {"up": (rec.get("up") or now) if up else None}
        if up and now - rec["up"] >= limits["steady"]:
            return _end(rec, RETURNED)
        why = "" if up or now - rec["since"] <= limits["back"] else f"it does not run ({service.service_state()[1]})"
    elif now >= rec.get("next", 0):
        rec, why = rec | {"since": now, "up": None}, _load(rec, service.plist_path())
    else:
        why = ""
    if why:
        return _save(rec, tries=rec.get("tries", 0) + 1, error=why, since=now, next=now + limits["retry"])
    time.sleep(1)
    return rec


STEPS = {RECORDED: _switch, SWITCHING: _switch, WATCHING: _judge, RETURNING: _go_back}


if __name__ == "__main__":
    sys.exit({"check": _check_here, "watch": watch}[sys.argv[1]](*sys.argv[2:]))
