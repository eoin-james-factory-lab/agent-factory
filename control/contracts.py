"""What the stages agree on: the `ctx` a stage is called with, and the exact data one stage leaves for the next.

docs/pipeline.md is the map (who owns which state, who writes what). In this file:
  names       STATE.READY, REASON.KEEPS_FAILING, ...: ontology names without quoting them (tools/lint_hardcoded.py)
  Ctx         one per tick: config, GitHub, board, clock, events, and the only ways to change an item
  validate    one checked shape per kind of data; returns a clean copy, raises ContractError
  notes       data kept on GitHub as a comment on the issue: the claim, the checker's verdict, a send-back. A comment
              counts as one only when the factory's own GitHub identity wrote it (`own_comments`)
  words       what a person reads: the visible part of a comment, and an event's `why` without the code words
  moves       send_back, block, release: the steps several stages share, in the order that survives a crash
Everything here is safe to repeat: the loop may be killed between any two lines and starts again from GitHub.
"""

import importlib
import json
import logging
import os
import re
import secrets
import socket
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from http import HTTPStatus
from pathlib import Path

import github
from control import board_fields, events, ontology, status
from github import fields as gh_fields
from github import issues
from github.core import GHError

log = logging.getLogger("factory.contracts")


class ContractError(ValueError):
    pass


# ---- names ----


class Names:
    """Ontology names as attributes: `STATE.SENT_BACK` is "Sent back". A name the ontology does not have is an error."""

    def __init__(self, kind, names):
        self._kind, self._names = kind, {re.sub(r"\W+", "_", n).upper(): n for n in names}

    def __getattr__(self, key):
        try:
            return self.__dict__["_names"][key]
        except KeyError:
            raise AttributeError(
                f"unknown {self.__dict__.get('_kind')} {key}; known: {', '.join(self.__dict__.get('_names', ()))}"
            ) from None


_ont = ontology.default()
STATE = Names("state", _ont.states)
REASON = Names("block reason", _ont.block_reasons)
SOURCE = Names("source", _ont.sources)
JOB = Names("job type", _ont.jobtypes)
LIMIT = Names("limit", {t["limit"] for t in _ont.timeouts})
IDEA_INVALID = _ont.data["blocks"]["rethink-reason"]

# fields, as they are called on the board (Status, Since and Code status belong to control/status.py)
ROUNDS, WORKER, TARGET_REPO, BLOCK_REASON = "Rounds", "Worker", "Target repo", "Block reason"
PRIORITY, SIZE, IMPACT, CONFIDENCE, VALUE, SOURCE_FIELD = "Priority", "Size", "Impact", "Confidence", "Value", "Source"
_issue_fields = board_fields.spec(_ont)["issue-fields"]  # core/ontology/fields.yaml
ISSUE_FIELDS = tuple(_issue_fields)  # on the issue; the others are on the project
STATUS_FIELDS = (status.STATUS, status.SINCE, status.CODE_STATUS)
FIELD_WAITS = (2, 4, 8)  # lint: ok seconds; GitHub's list of a board's fields can lag behind the board


ASLEEP = "asleep"  # the event of this machine's sleep, written when it is awake again; its duration is how long
REVERT = "revert"  # the event of an undone human move (control/status.py): the item never left its state

# ---- ctx ----


def utcnow():
    return datetime.now(UTC)


def uptime():
    """Seconds this machine has been awake since it was started: this clock stands still while it sleeps."""
    return time.clock_gettime(getattr(time, "CLOCK_UPTIME_RAW", time.CLOCK_MONOTONIC))


def iso(t):
    return t.astimezone(UTC).isoformat(timespec="seconds")


def when(text):
    """An ISO time with a zone, as a datetime."""
    t = datetime.fromisoformat(text)
    if t.tzinfo is None:
        raise ValueError(f"{text!r} has no time zone")
    return t


def about_item(event):
    """Is this event about an item (factory-site.ticket.7), not about the site (site.config..., site.login...)?"""
    parts = str(event["item"]).rsplit(".", 2)
    return len(parts) == 3 and parts[1] in _ont.objects and parts[2].isdigit()  # lint: ok repo.type.number


def key(item):
    """(repo, number) of a full name. An Idea shaped into a ticket keeps its issue, so compare items by this, not by name."""
    repo, _, number = item.rsplit(".", 2)
    return repo, int(number)


def factory_home():
    return Path(os.environ.get("AGENT_FACTORY_HOME") or Path.home() / ".agent-factory")


def machine_id(home):
    """This machine's name in a claim, made once and kept in a file: a Mac's network name can change while a session runs.
    Losing the file is like moving to a new machine: running sessions are left to their lease."""
    path = Path(home) / "v1" / "machine"
    path.parent.mkdir(parents=True, exist_ok=True)
    if not path.exists():
        tmp = path.with_name(f".machine-{secrets.token_hex(2)}")
        tmp.write_text(f"{socket.gethostname()}-{secrets.token_hex(2)}", encoding="utf-8")
        try:
            os.link(tmp, path)  # whole, and only if nobody else made it first
        except FileExistsError:
            pass
        tmp.unlink()
    return path.read_text(encoding="utf-8")


@dataclass
class BoardItem:
    """One card: its full name and its project fields, as the board said when it was read."""

    name: str
    fields: dict

    @property
    def status(self):
        return self.fields.get(status.STATUS)

    @property
    def human_moved(self):
        """Someone other than code set the Status, and control/stages/moves.py has not settled it yet."""
        return self.status != self.fields.get(status.CODE_STATUS)


@dataclass
class Ctx:
    """What every stage call gets. The loop makes a new one each tick, so `cfg` is never older than the tick."""

    org: str
    cfg: dict  # the site config, validated (control/config.py)
    core: object  # github/core.Core: issues, comments, PRs (`issues.comment(ctx.core, ...)`)
    read_board: Callable  # () -> [BoardItem], from GitHub
    worker: str = "factory"  # the name in the Worker field and the claim
    host: str = None  # this machine; None: machine_id(home)
    home: Path = field(default_factory=factory_home)
    clock: Callable = utcnow
    uptime: Callable = uptime
    beat: Callable = lambda: None  # called before each stage and hook: a sign of life from a pass that takes long
    sessions: object = None  # the session runner; None: delivery/session.py. See delivery/runner.py
    filing: object = None  # what files an Idea; None: ideas/filing.py
    levels: Callable = None  # (repo, cfg) -> readiness level; None: delivery/readiness.py
    onto: ontology.Ontology = field(default_factory=ontology.default)
    _board: list = None
    _issue_fields: dict = None
    _entered: dict = None
    _slept: list = None

    def __post_init__(self):
        self.host = self.host or machine_id(self.home)

    @property
    def gh(self):
        """The project field client: the same one control/status.py writes through."""
        return github.client()

    def now(self):
        return self.clock()

    def board(self):
        """The cards with their project fields, read once and kept until `forget_board()`; `move` and `write_fields` keep it up to date."""
        if self._board is None:
            self._board = self.read_board()
        return self._board

    def forget_board(self):
        self._board = None

    def fields(self, item):
        """The item's fields as GitHub has them now: project fields and issue fields, by name. One that is not set is absent."""
        out = {k: v for k, v in self.gh.get_fields(item).items() if v is not None and k not in ISSUE_FIELDS}
        return out | gh_fields.by_name(gh_fields.get_issue_field_values(self.core, *self.issue(item)), self.issue_field_defs().values())

    def issue_field_defs(self):
        """{name: {id, name}} of the issue fields on the board."""
        if self._issue_fields is None:
            self._issue_fields = {f["name"]: f for f in self.gh.issue_fields()}
        return self._issue_fields

    def need_issue_fields(self, fields, waits=FIELD_WAITS):
        """issue_field_defs(), with every issue field of `fields` in it, else ContractError. Call it before opening an issue that
        gets them. GitHub's list can lack fields for some minutes after they were added, so it is read again before giving up."""
        need = [f for f in fields if f in ISSUE_FIELDS]
        for wait in (*waits, None):
            missing = [f for f in need if f not in self.issue_field_defs()]
            if not missing:
                return self._issue_fields
            self._issue_fields = None
            if wait is not None:
                self.core.sleep(wait)
        raise ContractError(f"the board of {self.org} has no issue field {missing[0]!r} (`factory board build` makes it)")

    def issue(self, item):
        """("org/repo", number), what the functions in github/ take."""
        repo, number = key(item)
        return f"{self.org}/{repo}", number

    def _on_card(self, item, fields):
        for card in self._board or []:
            if key(card.name) == key(item):
                card.fields.update(fields)

    def move(self, item, to, why, **usage):
        """Set the Status. The one way a stage does it: checked against the ontology, one event. usage: tokens and cost of the
        session that led to it. The event's duration is the time spent in the state it leaves."""
        frm = self.gh.get_fields(item).get(status.STATUS)
        if frm:
            usage["duration"] = max(0, int((self.now() - self.entered(item, frm)).total_seconds()))
        event = status.set_status(item, to, why, **usage)
        self._on_card(item, {status.STATUS: to, status.CODE_STATUS: to})
        if self._entered is not None:
            self._entered[key(item)] = (to, when(event["ts"]))
        return event

    def write_fields(self, item, fields):
        """Write any other field, on the project (Rounds, Worker, Target repo) or on the issue (ISSUE_FIELDS); None clears one."""
        taken = [f for f in fields if f in STATUS_FIELDS]
        if taken:
            raise ContractError(f"{taken[0]} is written by ctx.move only")
        on_issue = {f: v for f, v in fields.items() if f in ISSUE_FIELDS}
        on_project = {f: v for f, v in fields.items() if f not in ISSUE_FIELDS}
        if on_issue:
            self._write_issue_fields(item, on_issue)
        if on_project:
            self.gh.set_fields(item, on_project)
            self._on_card(item, on_project)

    def _write_issue_fields(self, item, fields):
        known, (repo, number) = self.need_issue_fields(fields, ()), self.issue(item)  # no wait: it would hold up the loop
        values = {known[f]["id"]: v for f, v in fields.items() if v is not None}
        if values:
            gh_fields.set_issue_field_values(self.core, repo, number, values)
        clear = {known[f]["id"] for f, v in fields.items() if v is None}
        if clear:
            for v in gh_fields.get_issue_field_values(self.core, repo, number):
                if v["issue_field_id"] in clear:  # clearing an empty one is a 404
                    gh_fields.clear_issue_field_value(self.core, repo, number, v["issue_field_id"])

    def event(self, item, what, why, frm="", to="", **usage):
        """One event for something that is not a Status change (those write their own)."""
        return events.write(item, self.worker, what, frm, to, why, **usage)

    def entered(self, item, state):
        """When the item entered `state`, its Status now. The board's Since is only a day, so the event log is asked first.
        Without an event (a new machine) it is the end of the Since day, or now: a timer may run late, never early."""
        if self._entered is None:
            self._entered = {}
            for e in read_events(events.path())[0]:
                if about_item(e) and e["to"] in self.onto.states and e["from"] != e["to"] and e.get("what") != REVERT:
                    self._entered[key(e["item"])] = (e["to"], when(e["ts"]))
        last = self._entered.get(key(item))
        if last and last[0] == state:
            return last[1]
        since = self.gh.get_fields(item).get(status.SINCE)
        if not since:
            return self.now()
        if "T" in since:
            return when(since)
        return min(self.now(), datetime.fromisoformat(since).replace(tzinfo=UTC) + timedelta(days=1))

    def awake_since(self, start):
        """The time from `start` to now, without what this machine slept (control/stages/timeouts.py writes that down). For a time limit."""
        if self._slept is None:
            log = read_events(events.path())[0]
            self._slept = [(when(e["ts"]), timedelta(seconds=e["duration"])) for e in log if e.get("what") == ASLEEP]
        # no more of a sleep than fits between `start` and its end: a start in the middle of one is possible (a card moved on another device)
        asleep = sum((min(slept, at - start) for at, slept in self._slept if at > start), timedelta(0))
        return max(timedelta(0), self.now() - start - asleep)


def read_events(path, offset=0, limit=None):
    """(events, offset after them) from byte `offset` of the event log, at most `limit`. A line that is not an event is skipped;
    one still being written (no newline yet) waits for the next read."""
    found = []
    try:
        f = Path(path).open("rb")  # noqa: SIM115 closed below; a missing log is an empty one
    except FileNotFoundError:
        return [], 0
    with f:
        f.seek(offset)
        for line in f:
            if not line.endswith(b"\n") or (limit is not None and len(found) >= limit):
                break
            offset += len(line)
            try:
                e = json.loads(line)
                if when(e["ts"]) and {"item", "from", "to"} <= set(e):
                    found.append(e)
                    continue
            except (ValueError, KeyError, TypeError):
                pass
            log.warning("event log: skipped a line that is not an event: %r", line[:200])
    return found, offset


def timers(ctx, state):
    """[(row of timeouts.yaml, seconds)] for a state, the one that wins first (Building: the budget before the lease)."""
    rows = [t for t in ctx.onto.timeouts if t["state"] == state]
    rows.sort(key=lambda t: "wins-over" not in t)
    return [(t, ctx.cfg["limits_seconds"][t["limit"]]) for t in rows]


# ---- shapes ----
# A check takes (value, where) and returns the clean value or raises. Keys nobody asked for are dropped, not refused:
# a model that adds a key has still answered.


def _fail(where, want, v):
    raise ContractError(f"{where}: expected {want}, got {v!r}"[:300])


def _is(want, ok):
    return lambda v, where: v if ok(v) else _fail(where, want, v)


def _int(v):
    return isinstance(v, int) and not isinstance(v, bool)


def _one_of(*names):
    return _is(f"one of {', '.join(map(str, names))}", lambda v: isinstance(v, str) and v in names)


def _many(check, least=0):
    def run(v, where):
        if not isinstance(v, list) or len(v) < least:
            _fail(where, f"a list of at least {least}", v)
        return [check(x, f"{where}[{i}]") for i, x in enumerate(v)]

    return run


def _map(check):
    def run(v, where):
        if not isinstance(v, dict) or not all(isinstance(k, str) and k for k in v):
            _fail(where, "a map", v)
        return {k: check(x, f"{where}.{k}") for k, x in v.items()}

    return run


def _shape(rule=None, **keys):
    """A map with these keys. A key written `name=(check, default)` may be left out or null."""

    def run(v, where):
        if not isinstance(v, dict):
            _fail(where, "a map", v)
        out = {}
        for k, check in keys.items():
            if isinstance(check, tuple):
                out[k] = check[1]() if v.get(k) is None else check[0](v[k], f"{where}.{k}")
            elif v.get(k) is None:
                raise ContractError(f"{where}.{k}: required")
            else:
                out[k] = check(v[k], f"{where}.{k}")
        if rule and (problem := rule(out)):
            raise ContractError(f"{where}: {problem}")
        return out

    return run


def _none():
    return None


def _is_time(v):
    try:
        return bool(when(v))
    except (TypeError, ValueError):
        return False


_REF = re.compile(r"([\w.-]+/[\w.-]+)#(\d+)")
_any = _is("anything", lambda v: True)
_text = _is("text", lambda v: isinstance(v, str) and v.strip() != "")
_bool = _is("true or false", lambda v: isinstance(v, bool))
_count = _is("a number from 0", lambda v: _int(v) and v >= 0)
_number = _is("an issue number", lambda v: _int(v) and v > 0)
_time = _is("an ISO time with a zone", _is_time)
_repo = _is("org/name", lambda v: isinstance(v, str) and re.fullmatch(r"[\w.-]+/[\w.-]+", v))
_pr = _is("org/repo#number", lambda v: isinstance(v, str) and _REF.fullmatch(v))
_item = _is("a full name repo.type.number", lambda v: isinstance(v, str) and re.fullmatch(r"[\w.-]+\.[\w-]+\.\d+", v))

SIZES, CONFIDENCES = _issue_fields[SIZE]["options"], _issue_fields[CONFIDENCE]["options"]
SHAPER_PRIORITIES = _issue_fields[PRIORITY]["options"][1:]  # only the owner sets the first, p0
_impact = _is("1 to 5", lambda v: _int(v) and 1 <= v <= 5)  # lint: ok the Impact scale

USAGE_LIMIT = "usage-limit"
CLAUDE_DOWN = "claude-down"  # Claude's own failure (an outage, an API error, a dead login): any other session would meet it too
# needs-login and api-error are GitHub's: it did not give the code of the session's repo
ERRORS = (USAGE_LIMIT, CLAUDE_DOWN, "needs-login", "api-error", "timeout", "bad-result", "lost")
SEND_BACK_BY = ("checker", "ci", "merge")  # lint: ok who sent it back, not the timers

_scores = _shape(impact=(_impact, _none), confidence=(_one_of(*CONFIDENCES), _none), size=(_one_of(*SIZES), _none))
_idea = _shape(title=_text, what=_text, why=_text, target_repo=(_repo, _none), scores=(_scores, lambda: _scores({}, "scores")))
_session = _shape(role=_text, host=_text, pid=_number, workdir=_text, started_at=_time)
_ending = _shape(
    **{"from": (_text, _none), "to": (_text, _none), "why": (_is("text", lambda v: isinstance(v, str)), str)},
    fields=(_map(_any), dict),
    via=(_text, _none),
)
_claim = _shape(
    run_id=_text,
    worker=_text,
    host=_text,
    claimed_at=_time,
    lease_until=_time,
    step=_text,  # what it is doing, for a person
    branch=(_text, _none),  # kept when the claim ends: the next run continues it
    pr=(_pr, _none),
    session=(_session, _none),  # the session running now, or whose result is not used yet (delivery/runner.py)
    counts=(_map(_count), dict),  # per item, for ever: auto-clears, retries (each stage names its own)
    error=(_one_of(*ERRORS), _none),  # why the last session failed
    retry_at=(_time, _none),  # start no session before this (a usage limit's reset)
    assignee=(_text, _none),  # to take off again
    ending=(_ending, _none),  # what `end` was doing, for `settle`
    outcome=(_text, _none),  # set: nobody holds the item any more, and this is how it ended
)


def _builder_rule(r):
    if (r["verdict"] == "blocked") != (r["block_reason"] is not None):
        return "block_reason goes with verdict blocked, and only with it"
    return None


def _checker_rule(r):
    unmet = [x["line"] for x in r["lines"] if not x["met"]]
    broken = [x for x in r["cases"] if not x["passed"]] + [x for x in r["claims"] if not x["holds"]]
    if r["verdict"] == "PASS" and (unmet or r["reasons"] or broken):
        return "PASS with a line not met, a case that failed, a claim that does not hold, or reasons to send it back"
    if r["verdict"] == "FAIL" and not (r["reasons"] or broken):
        return "FAIL needs at least one reason, failed case or claim that does not hold"
    return None


def _shaper_rule(r):
    if (r["verdict"] == IDEA_INVALID) != (r["ticket"] is None):
        return f"ticket goes with every verdict but {IDEA_INVALID}"
    if (r["verdict"] == "split") != bool(r["children"]):
        return "children go with verdict split, and only with it"
    for i, child in enumerate(r["children"]):
        if any(n >= i for n in child["after"]):
            return f"children[{i}].after may name only earlier children"
    return None


def _drop_rule(d):
    if d["kind"] == "ideas":
        if d["source"] != SOURCE.YOU:
            for idea in d["ideas"]:
                idea["scores"] = _scores({}, "scores")  # only the owner's scores count; an agent does not rate its own Idea
        if (d["dump"] is None) == (d["parent"] is None):
            return "ideas need a dump or a parent, not both"
        if d["source"] is None or not (d["ideas"] or d["dump"]):
            return "ideas need a source and at least one Idea or a dump"
    elif d["item"] is None or d["verdict"] is None or d["why"] is None:
        return "rethink needs item, verdict and why"
    elif d["verdict"] == "shape" and d["body"] is None:
        return "verdict shape needs the rewritten body"
    return None


_ticket = {
    "title": _text,
    "job_type": _one_of(*(j for j in _ont.jobtypes if j not in (JOB.DUMP, JOB.IDEA))),
    "sections": _map(_text),  # every required section of the job type but "Done when"; the Ready gate checks that
    "done_when": _many(_shape(line=_text, verify=_text), 1),
    "priority": _one_of(*SHAPER_PRIORITIES),
    "size": _one_of(*SIZES),
    "target_repo": (_repo, _none),
    "blocked_by": (_many(_number), list),  # issues that exist already
}

SHAPES = {
    "claim": _claim,
    "session": _session,
    "send-back": _shape(round=_number, by=_one_of(*SEND_BACK_BY), reasons=_many(_text, 1)),
    "split": _shape(children=_many(_number, 1)),  # on a split parent: its children's issue numbers
    "builder-result": _shape(
        _builder_rule,
        verdict=_one_of("done", "blocked", IDEA_INVALID),
        summary=_text,
        block_reason=(_one_of(*_ont.block_reasons), _none),
        follow_ups=(_many(_idea), list),
    ),
    "checker-verdict": _shape(
        _checker_rule,
        verdict=_one_of("PASS", "FAIL"),
        summary=_text,
        # one per Done-when line; what the checker ran to see it, and what came out. delivery/stages/check.py refuses a PASS without them
        lines=_many(_shape(line=_text, met=_bool, why=_text, command=(_text, _none), result=(_text, _none)), 1),
        # what the checker tried beyond the builder's tests
        cases=(_many(_shape(case=_text, command=_text, expected=_text, actual=_text, passed=_bool)), list),
        claims=(_many(_shape(claim=_text, holds=_bool, why=_text)), list),  # what the builder or the repo's texts say the change does
        reasons=(_many(_text), list),  # what else the builder must fix
        commit=(_any, _none),  # the commit that was judged; code writes it over a session's. Null on an older comment
    ),
    "shaper-result": _shape(
        _shaper_rule,
        verdict=_one_of("shaped", "split", IDEA_INVALID),
        summary=_text,
        ticket=(_shape(**_ticket), _none),  # split: the parent
        children=(_many(_shape(**_ticket, after=(_many(_count), list))), list),  # after: places in this list, from 0
    ),
    "triage-result": _shape(
        matches=(_many(_shape(number=_number, judgement=_one_of("duplicate", "related", "distinct"), why=_text)), list),
        impact=_impact,
        confidence=_one_of(*CONFIDENCES),
        size=_one_of(*SIZES),
        why=_text,
    ),
    "scores": _shape(  # on an Idea: the scores triage writes, saved before the fields. A field with another value was set by the owner
        impact=(_impact, _none),  # null: triage did not write it (the owner had)
        confidence=(_one_of(*CONFIDENCES), _none),
        size=(_one_of(*SIZES), _none),
        duplicates=(_many(_number), list),  # issues merged into this one; each raises Confidence one step
    ),
    "session-inputs": _shape(
        files=(_map(_text), dict),  # name -> text, put beside the session for it to read (ticket.md, diff.patch, ...)
        repo=(_repo, _none),  # clone this repo for the session
        area=(_repo, _none),  # without `repo`: run with the login of this repo's area, but without its code
        model_of=(_text, _none),  # use this role's model
        branch=(_text, _none),  # work on this branch: continued when it exists, else made from the default branch
        commit=(_text, _none),  # run only while the branch is at it (else "bad-result"); diff.patch is then made from it
        base=(_text, _none),  # the branch `commit` is to be merged into, for diff.patch; null: the default branch
        seconds=(_number, _none),  # the runner ends the session after this long (error "timeout")
    ),
    "idea": _idea,
    "drop-file": _shape(
        _drop_rule,
        kind=_one_of("ideas", "rethink"),
        org=(_text, _none),  # whose site files it: the folder is shared by the sites of a Mac; null: the one that runs
        source=(_one_of(*_ont.sources), _none),
        dump=(_shape(title=_text, text=_text), _none),  # a braindump: becomes the Ideas' parent
        parent=(_item, _none),  # follow-ups: the ticket they came from
        ideas=(_many(_idea), list),
        item=(_item, _none),  # rethink: the item it is about
        verdict=(_one_of("shape", "drop"), _none),
        body=(_text, _none),
        why=(_text, _none),
    ),
}


def validate(kind, data):
    """The clean copy of `data` (known keys only, every key present). Raises ContractError saying where it is wrong."""
    if kind not in SHAPES:
        raise ontology.UnknownName("shape", kind, SHAPES)
    return SHAPES[kind](data, kind)


# ---- the PR body ----

_CLOSING = re.compile(
    r"\b(close[sd]?|fix(?:e[sd])?|resolve[sd]?)(\s*:\s*|\s+)(?=(?:[\w.-]+/[\w.-]+)?#\d|GH-\d|https://github\.com/)", re.IGNORECASE
)
_FIRST = re.compile(r"Closes ([\w.-]+/[\w.-]+#\d+)")


def pr_body(ctx, item, title, ticket, summary):
    """The text of the PR for `item`: closes the ticket, says what was done, carries the ticket's own text."""
    repo, number = ctx.issue(item)
    # GitHub acts on "fixes #3" anywhere in a PR, so inside the texts the word and the number are kept apart
    title, ticket, summary = (_CLOSING.sub(r"\1 issue\2", t.strip()) for t in (title, ticket, summary))
    body = f"Closes {repo}#{number}\n\n## What changed\n\n{summary}\n\n## Ticket: {title}\n\n{ticket}\n"
    check_pr_body(body)
    return body


def check_pr_body(body):
    """The "org/repo#number" this PR closes. Raises unless the first line closes one ticket and nothing else is closed."""
    first = _FIRST.fullmatch(body.partition("\n")[0].strip())
    if not first:
        raise ContractError("PR body: the first line must be 'Closes org/repo#number'")
    if len(_CLOSING.findall(body)) != 1:
        raise ContractError("PR body: closes more than its own ticket")
    for heading in ("## What changed", "## Ticket: "):
        if f"\n{heading}" not in body:
            raise ContractError(f"PR body: no '{heading.strip()}' part")
    return first[1]


def parse_ref(ref):
    """("org/repo", number) of "org/repo#number", as in claim["pr"]."""
    m = _REF.fullmatch(ref)
    if not m:
        raise ContractError(f"{ref!r} is not org/repo#number")
    return m[1], int(m[2])


# ---- notes: data on GitHub, as a comment a person can read ----

_NOTE = re.compile(r"<!-- factory:([a-z-]+) (\{.*\}) -->")
SHAPED = "<!-- shaped -->"  # the last line of a body that delivery/gate.py made
BEFORE_SHAPING = "<!-- the issue before shaping -->"  # starts the comment that keeps the title and text of before
FORM_CHECK = "<!-- issue-form-check -->"  # starts the comment of templates/workflows/issue-form-check.yml
# The factory's marks, each alone on its line. Any other `<!--` is the author's text, and may never be closed.
_MARK = re.compile(rf"^(?:<!-- factory:[a-z-]+ \{{.*\}} -->|{SHAPED}|{BEFORE_SHAPING}|{FORM_CHECK})[ \t\r]*(?:\n|\Z)", re.MULTILINE)


def without_marks(text):
    """An issue's body or comment as its author wrote it, without the hidden marks that code left in it."""
    return _MARK.sub("", text or "").strip()


def render_note(kind, data, text):
    blob = json.dumps(validate(kind, data), sort_keys=True).replace("<", "\\u003c").replace(">", "\\u003e")
    return f"<!-- factory:{kind} {blob} -->\n{text}"


def parse_note(body):
    """(kind, data) of a text in the form of a note, or None. Only the first line counts, so quoting a note does not make one.
    The text does not say who wrote it: before a note is believed, take its comment from `own_comments`."""
    m = _NOTE.fullmatch((body or "").partition("\n")[0].strip())
    if not m or m[1] not in SHAPES:
        return None
    try:
        return m[1], validate(m[1], json.loads(m[2]))
    except ValueError as e:
        log.warning("a factory:%s comment cannot be read: %s", m[1], e)
        return None


def own_comments(ctx, item):
    """The item's comments that the factory's own GitHub identity wrote, oldest first. In anybody else's, a mark is only text."""
    return ctx.core.own(issues.comments(ctx.core, *ctx.issue(item)))


def notes(ctx, item, kind):
    """[(comment id, data)] of the item's notes of one kind, oldest first."""
    found = []
    for c in own_comments(ctx, item):
        note = parse_note(c["body"])
        if note and note[0] == kind:
            found.append((c["id"], note[1]))
    return found


def add_note(ctx, item, kind, data, text):
    return issues.comment(ctx.core, *ctx.issue(item), render_note(kind, data, text))["id"]


# ---- words for people ----
# Names of the code (a claim's step or outcome, a session error) stay in the data. What a person reads is made from them here.

NOTHING = "You have nothing to do."
LOG_IN = "log in with: "  # and a command: delivery/session.py says it when the Claude login has ended
RUN_LOGIN = "Run the command that the lines above name in a terminal, on the Mac that runs the factory. Then the factory goes on by itself."
LET_IT_READ = "Give the factory's own GitHub login (its GitHub App or machine user) the right to read the code of that repository."
STEPS = {  # a claim's `step`; another one is shown as it is
    "claimed": "the work starts soon",
    "the builder is working": "a Claude session is building it",
    "the researcher is working": "a Claude session is doing the research",
    "built, waits for the checker": "it is built, and a second Claude session checks it next",
    "checker": "it is built, and is being checked, tested and merged",
    "triage": "the idea is being scored",
    "being shaped": "the idea is being made into a ticket",
    "at the Ready gate": "the factory is checking that the ticket is complete",
    "taken over": "the work goes on after an interruption",
}
SESSION_FAILED = {
    USAGE_LIMIT: "the Claude usage limit is reached",
    CLAUDE_DOWN: "Claude did not answer",
    "needs-login": "the factory has no access to the code on GitHub",
    "api-error": "GitHub did not give the code",
    "timeout": "the try ran out of time",
    "bad-result": "the try gave no result that can be used",
    "lost": "the try ended without a result",
}
FOUND_BY = {
    "checker": "The check of the work found this:",
    "ci": "The automatic tests found this:",  # lint: ok who sent it back, not the timer
    "merge": "The work could not be merged:",
}
SCORED = {  # where a scored Idea went
    STATE.SHAPING: f"It scored high enough, so the factory makes a ticket of it next. {NOTHING}",
    STATE.BACKLOG: "It waits in Backlog. To have the factory build it, drag it to Shaping on the board.",
    STATE.PARKED: "It scored low, so it is set aside in Parked. To have the factory build it anyway, drag it to Shaping on the board.",
}


def session_failed(error, why):
    return f"{SESSION_FAILED[error]}. The error: {brief(why)}"


def brief(why):
    """A session error without the raw output that lib/claude_result.py puts last, and with ~ for the home folder, whose name is a person's."""
    head, ended, _ = why.partition("): ")
    if ended and "(exit " in head:
        why = f"{head})"
    return why.replace(str(Path.home()), "~")


def type_missing(ctx, name):
    kinds = ", ".join(ctx.onto.jobtypes[j]["github-type"] for j in ctx.cfg["job_types"])
    return f"the factory cannot build an issue {f'of the type {name}' if name else 'without a type'}. Set its type to one of: {kinds}"


def soon(seconds):
    """When something happens that waits for the loop, which looks every `seconds`."""
    minutes = max(1, round(timedelta(seconds=seconds) / timedelta(minutes=1)))
    return "within about a minute" if minutes == 1 else f"within about {minutes} minutes"


def span(seconds):
    hours, minutes = divmod(timedelta(seconds=seconds) // timedelta(minutes=1), 60)  # lint: ok minutes in an hour
    return f"{hours} h {minutes} min" if hours else f"{minutes} min"


def _fixes(n):
    return "1 fix" if n == 1 else f"{n} fixes"


def _step_after(error, why):
    """What the owner does when a session failed and the item waits for the next try."""
    if LOG_IN in why:
        return f"Your step: {RUN_LOGIN}"
    return f"Your step: {LET_IT_READ}" if error == "needs-login" else NOTHING


def reason_words(reason):
    return _ont.block_reasons.get(reason, {}).get("in-words", "no reason is set")


def owner_step(reason, then, why=""):
    """What the owner does about a Blocked ticket. `then`: how to send it on from where they read this."""
    if LOG_IN in why:
        return RUN_LOGIN
    known = _ont.block_reasons.get(reason, {})
    step = known.get("owner-step", "Read the ticket.")
    return step if known.get("code-may-clear") else f"{step} {then}"


def plain(why):
    """An event's `why` without the code words that `block` and the stages put in front."""
    first, _, rest = why.partition(": ")
    if first == IDEA_INVALID:
        return f"the idea does not work as it is written: {rest}"
    return rest.removeprefix(f"{CLAUDE_DOWN}: ") if first in _ont.block_reasons else why


def claim_text(item, claim):
    """The part of a claim comment that a person reads."""
    if claim.get("outcome"):
        text = _ended(item, claim)
    else:
        worker = f"\n\nThe copy of the factory that works on it (its Worker): `{claim['worker']}`"
        text = f"**The factory is working on this.** Now: {STEPS.get(claim['step'], claim['step'])}. {NOTHING}"
        if claim["step"] == "checker" and claim.get("pr"):  # the last step: the claim does not say if the card is in Your merge now
            text = f"{text[:-1]}, unless its card is in the column {STATE.YOUR_MERGE}: then merge its pull request {claim['pr']}."
        text += worker
    branch = (
        f"\n\nBranch with its code: `{claim['branch']}`" if claim.get("branch") and claim.get("pr") else ""
    )  # else it may not be on GitHub
    return text + branch


def _ended(item, claim):
    ending, (repo, number) = claim.get("ending") or {}, key(item)
    frm, to, why = ending.get("from"), ending.get("to"), quiet(plain(" ".join((ending.get("why") or "").split())))
    outcome = quiet(claim["outcome"])
    if to == STATE.BLOCKED:
        reason = ending["fields"].get(BLOCK_REASON)
        then = "Then drag this ticket to Ready on the board, or press Retry in Discord. To give it up, close this issue as not planned."
        return f"**Blocked: {reason_words(reason)}.**\n\nWhy: {why}\n\nYour step: {owner_step(reason, then, why)}"
    if to == STATE.RETHINK:
        step = f"in Claude Code, run `/rethink {repo}#{number}` and decide what to do. To give it up, close this issue as not planned."
        return f"**The factory needs you to rethink this.**\n\nWhy: {why}\n\nYour step: {step}"
    if to == STATE.DONE:
        return "**Done.** " + (f"Its pull request {claim['pr']} is merged. " if claim.get("pr") else "") + NOTHING
    if to == STATE.MERGED:
        by = claim["outcome"].removeprefix(COVERED_BY)
        if by == claim["outcome"]:  # a person closed it on GitHub
            return f"**Closed as a duplicate, by a person.** {NOTHING}"
        return f"**Closed, because {by} covers this.** Follow {by} instead."
    if to == STATE.READY and frm == STATE.SHAPING:
        if claim["outcome"].startswith("split"):
            return f"**This work is {claim['outcome']}.** This ticket closes by itself when they are done. {NOTHING}"
        return f"**This ticket is ready to build.** The factory builds it when its turn comes. {NOTHING}"
    if to == STATE.READY:
        cause = f" Why it stopped: {why}." if claim.get("error") and frm != STATE.BLOCKED else ""
        return f"**The factory stopped before this was finished, and tries again when its turn comes.**{cause} {NOTHING}"
    if to == STATE.SHAPING and frm == STATE.SHAPING:
        return f"**The first try to make a ticket of this failed.** The factory tries once more by itself, and takes the reason below into account. {NOTHING}\n\nWhy: {why}"
    if to in SCORED:
        return f"**The factory scored this idea.** {SCORED[to]}"
    if claim["outcome"] == NOT_BEGUN:
        return f"**The factory was interrupted before the work began.** It starts again by itself when its turn comes. {NOTHING}"
    if claim["outcome"] == LOST_RACE:
        return f"**Another copy of the factory is working on this already.** This one leaves it alone. {NOTHING}"
    tried = f"**The last try ended without a result.** It had come to this point: {STEPS.get(claim['step'], claim['step'])}."
    if claim["outcome"] == CUT_SHORT:
        return f"{tried} The factory tries again by itself now, and writes a new comment below. {NOTHING}"
    if claim.get("error"):
        return f"{tried} The factory waits, then tries again by itself.\n\nWhy: {outcome}\n\n{_step_after(claim['error'], outcome)}"
    return f"**The factory stopped working on this:** {outcome}."


def quiet(text):
    """Text that a session or a tool wrote, for a comment: an @name in it calls nobody, and GitHub does not take <this> for HTML."""
    return text.replace("@", "@\u200b").replace("<", "<\u200b")


# ---- the claim ----


def new_claim(ctx, item, step, last=None):
    """A claim for this worker, not saved yet. Each one has a new run id and gets a new comment. `last`: the item's claim that is
    over, whose branch, PR and counts go on."""
    now = ctx.now()
    return {
        **{k: (last or {}).get(k) for k in ("branch", "pr", "counts")},
        "run_id": f"r{key(item)[1]}-{now:%Y%m%d%H%M%S}-{secrets.token_hex(8)}",  # lint: ok bytes, so that no two claims share an id
        "worker": ctx.worker,
        "host": ctx.host,
        "claimed_at": iso(now),
        "lease_until": lease_end(ctx),
        "step": step,
    }


def lease_end(ctx):
    return iso(ctx.now() + timedelta(seconds=ctx.cfg["limits_seconds"][LIMIT.LEASE]))


NOT_BEGUN = "it was interrupted before the work began"
LOST_RACE = "another loop had it first"
CUT_SHORT = "the last try ended without a result"
COVERED_BY = "merged into "  # and the issue that covers it


def read_claim(ctx, item):
    """(comment id, claim), or (None, None). Each claim is one comment, edited while it lasts. The one without an `outcome` holds
    the item; when two loops race there are two for a moment, and the oldest wins (`take_claim`).
    When every claim is over, this is the last one: nobody holds the item, but its branch, PR and counts still count."""
    found = [(i, c) for i, c in notes(ctx, item, "claim") if c["outcome"] != LOST_RACE]
    held = [(i, c) for i, c in found if not c["outcome"]]
    return held[0] if held else found[-1] if found else (None, None)


def _ours(ctx, claim):
    return (claim["worker"], claim["host"]) == (ctx.worker, ctx.host)


def take_claim(ctx, item, step, assignee=None):
    """Hold the item: Worker, assignee (when GitHub allows it), claim comment. Returns the claim, or None: another loop holds it,
    or its last session failed and `retry_at` is not reached. The Status is the caller's next step. Safe to call again: a claim of ours
    that a crash left open goes on, and one whose lease ran out is ended first."""
    comment_id, last = read_claim(ctx, item)
    if last and not last["outcome"]:
        if _ours(ctx, last):
            ctx.write_fields(item, {WORKER: ctx.worker})
            return update_claim(ctx, item, step=step, lease_until=lease_end(ctx))
        if when(last["lease_until"]) > ctx.now():
            return None
        last["outcome"] = CUT_SHORT
        save_claim(ctx, item, last, comment_id)
    if last and last["retry_at"] and when(last["retry_at"]) > ctx.now():
        return None
    ctx.write_fields(item, {WORKER: ctx.worker})
    claim = new_claim(ctx, item, step, last) | {"assignee": _assign(ctx, item, assignee)}
    mine = save_claim(ctx, item, claim)
    winner_id, winner = read_claim(ctx, item)
    if winner_id != mine:
        save_claim(ctx, item, claim | {"outcome": LOST_RACE}, mine)
        ctx.write_fields(item, {WORKER: winner["worker"]})
        return None
    return winner


def _assign(ctx, item, login):
    """The login when GitHub took it as the assignee, else None (an App cannot be one)."""
    if not login:
        return None
    try:
        got = issues.assign(ctx.core, *ctx.issue(item), [login])
    except GHError as e:
        log.info("%s: %s cannot be assigned: %s", item, login, e)
        return None
    return login if login in [a["login"] for a in got["assignees"]] else None


def save_claim(ctx, item, claim, comment_id=None):
    """Write the claim: into its comment, or as a new comment. Returns the comment id."""
    text = claim_text(item, claim)
    if comment_id is None:
        return add_note(ctx, item, "claim", claim, text)
    issues.edit_comment(ctx.core, ctx.issue(item)[0], comment_id, render_note("claim", claim, text))
    return comment_id


def update_claim(ctx, item, **changes):
    """Change some keys of the item's claim (session=, pr=, branch=, step=, ...). Returns the claim. Another worker's is refused
    while its lease lasts."""
    comment_id, claim = read_claim(ctx, item)
    if claim is None:
        raise ContractError(f"{item} has no claim")
    if not claim["outcome"] and not _ours(ctx, claim) and when(claim["lease_until"]) > ctx.now():
        raise ContractError(f"{item} is held by {claim['worker']} on {claim['host']}")
    claim = validate("claim", {**claim, **changes})
    save_claim(ctx, item, claim, comment_id)
    return claim


def end(ctx, item, outcome, to=None, why="", fields=None, error=None, retry_at=None, via=None, **usage):
    """Stop holding the item, and move it to `to` (None: it stays in its state). Branch, PR and counts stay in the claim.

    The claim records the whole ending before anything else is written, so a kill at any later point is put right by `settle`
    at the start of the next tick. `via="Gate"`: the Ready gate ran (control/status.py). An `error` without `retry_at` gets a back-off: `take_claim` waits for it."""
    frm = ctx.gh.get_fields(item).get(status.STATUS)
    if to and not ctx.onto.move(frm, to, "code", via):
        raise status.IllegalTransition(f"{item}: {frm} -> {to}{f' via {via}' if via else ''} is not a transition code may make")
    if error and not retry_at:
        retry_at = back_off(ctx)
    ending = {"from": frm, "to": to, "why": why, "fields": fields or {}, "via": via}
    update_claim(ctx, item, outcome=outcome, session=None, error=error, retry_at=retry_at, ending=ending)
    settle(ctx, item, **usage)


def settle(ctx, item, **usage):
    """Finish an ending that a kill cut short; does nothing for an item that is held. The Worker field goes last: while it is
    set, the start of each tick looks at the item here (control/pipeline.py)."""
    claim = read_claim(ctx, item)[1]
    if claim and not claim["outcome"]:
        return
    ending = claim and claim["ending"]
    if ending and ending["to"] and ending["from"] == ctx.gh.get_fields(item).get(status.STATUS):
        if ending["fields"]:
            ctx.write_fields(item, ending["fields"])
        ctx.move(item, ending["to"], ending["why"] or claim["outcome"], via=ending["via"], **usage)
    if claim and claim["assignee"]:
        issues.unassign(ctx.core, *ctx.issue(item), [claim["assignee"]])
    ctx.write_fields(item, {WORKER: None})


def back_off(ctx):
    """When to try again after a failure that names no time: one lease from now."""
    return lease_end(ctx)


# ---- moves several stages make ----


def send_back(ctx, item, by, reasons, **usage):
    """The builder has to fix something: Sent back, Rounds + 1. Past max_rounds: Blocked (keeps-failing) instead.

    The reasons are saved first and Rounds last. Killed after the note: the next try finds it one ahead of Rounds and uses it.
    Killed after the move: `feedback`, which the builder reads, puts Rounds right."""
    rounds = int(ctx.fields(item).get(ROUNDS) or 0)
    last = feedback(ctx, item, heal=False)
    if last and last["round"] > rounds:
        n = last["round"]
    else:
        n = rounds + 1
        note = {"round": n, "by": by, "reasons": list(reasons)}
        most = ctx.cfg["max_rounds"]
        if n > most:
            then = f"It has now needed {_fixes(n)}, and the most allowed is {most}. The factory stops here. The comment on this ticket that says Blocked tells you what to do."
        else:
            then = f"The factory fixes this by itself. This is fix {n} of at most {most}. {NOTHING}"
        found = "\n".join(f"- {quiet(r)}" for r in reasons)
        add_note(ctx, item, "send-back", note, f"**This needs a fix.** {FOUND_BY[by]}\n{found}\n\n{then}")
    if n > ctx.cfg["max_rounds"]:
        why = f"it needed {_fixes(n)}, and the most allowed is {ctx.cfg['max_rounds']}. The last one: {reasons[0]}"
        block(ctx, item, REASON.KEEPS_FAILING, why, fields={ROUNDS: n}, **usage)
        return
    ctx.move(item, STATE.SENT_BACK, f"{by}: {reasons[0]}", **usage)
    ctx.write_fields(item, {ROUNDS: n})


def feedback(ctx, item, heal=True):
    """The last send-back ({round, by, reasons}) or None: what the builder must fix. Corrects Rounds if a crash left it behind."""
    found = notes(ctx, item, "send-back")
    if not found:
        return None
    last = found[-1][1]
    if heal and (ctx.fields(item).get(ROUNDS) or 0) < last["round"]:
        ctx.write_fields(item, {ROUNDS: last["round"]})
    return last


def block(ctx, item, reason, why, fields=None, error=None, retry_at=None, **usage):
    """Stop the item for one of the ontology's reasons. The event's `why` starts with the reason, for the alert.
    A usage limit is `REASON.OUTSIDE_DOWN` with error="usage-limit" and retry_at (its reset, when known); while Claude is down it is
    the same reason with error="claude-down", which the `why` names too: the outage has its own alert, so the item gets none.
    From a state that code may not block (Inbox, Shaping) it raises and writes nothing."""
    ctx.onto.block_reason(reason)
    fields = {**(fields or {}), BLOCK_REASON: reason}
    if error == CLAUDE_DOWN:
        why = f"{CLAUDE_DOWN}: {why}"
    end(ctx, item, f"blocked, {reason}", STATE.BLOCKED, f"{reason}: {why}", fields, error, retry_at, **usage)


def stop_waiting(ctx, item):
    """A person says a Blocked ticket is ready: the wait after its last failure is over. A usage limit's reset is not a person's to end."""
    claim = read_claim(ctx, item)[1]
    if claim and claim["retry_at"] and claim["error"] != USAGE_LIMIT:
        update_claim(ctx, item, retry_at=None)


def is_split_parent(ctx, item):
    """Shaping split this ticket: it waits in Ready for its children and is never claimed. Shaping leaves the "split" note
    before it moves the parent to Ready."""
    return bool(notes(ctx, item, "split"))


GONE = (HTTPStatus.NOT_FOUND, HTTPStatus.GONE)


def split_is_done(ctx, item):
    """Is this a split parent whose children are all done? A child closed any other way, or deleted, is not."""
    split = notes(ctx, item, "split")
    return bool(split) and all(_is_done(ctx, item, n) for n in split[-1][1]["children"])


def _is_done(ctx, parent, number):
    """Status Done, which only a merge gives. The issue being closed is not enough: a person may close it with the work not done."""
    child = ontology.full_name(key(parent)[0], "ticket", number)
    try:
        issues.get(ctx.core, *ctx.issue(child))
        return ctx.fields(child).get(status.STATUS) == STATE.DONE
    except GHError as e:
        if e.status in GONE:
            return False
        raise


def limits_seen(ctx):
    """[(when it was written, when the limit ends)] of the usage limits in the event log."""
    return [
        (when(e["ts"]), when(e["why"])) for e in read_events(events.path())[0] if e.get("what") == USAGE_LIMIT and _is_time(e.get("why"))
    ]


def limited_until(ctx):
    """When Claude may be used again, or None: now. Until then nothing new may start: check it before a claim or a session.
    delivery/runner.py writes the event when a session reports a usage limit or that Claude is down; a new machine learns it from its
    own first session. A limit ends at its reset. Claude being down ends only when it answers (control/blocks.py ask_claude): the time
    given for it is the earliest it can be over."""
    ends, down = [end for _, end in limits_seen(ctx)], claude_down(ctx)
    if down:
        ends.append(max(ask_again_at(ctx, down), ctx.now() + timedelta(seconds=ctx.cfg["poll_seconds"])))
    last = max(ends, default=None)
    return last if last and last > ctx.now() else None


# ---- Claude is down: an outage, an API error or a dead login ----

LOGIN = "site.login.claude"  # the item of the events about Claude itself
CLAUDE_ANSWERS, CLAUDE_WORKS = "claude-answers", "claude-works"
TOLD_DOWN, TOLD_WORKS = "claude-down-alert", "claude-works-alert"  # what reports/stages/alerts.py has sent


@dataclass
class Outage:
    """From the first session that failed because of Claude until one of the same role has worked. A small question may be answered while
    real sessions still fail, so an answer only lets the next one try (`over`), and a failure after it is the same outage. When nothing
    is left that would try, it ends a while after the answer (control/blocks.py end_outage)."""

    since: datetime
    seen: datetime = None  # the last time Claude did not answer
    why: str = ""
    repo: str = ""  # of the last session that failed: each repo's area may have its own login. "": a session without a repo
    role: str = ""  # of that session: another role may have another model
    roles: set = field(default_factory=set)  # of all sessions that failed
    asked: int = 0  # how many questions it left unanswered
    met_by: set = field(default_factory=set)  # the items whose sessions failed
    over: datetime = None
    works: bool = False
    told: set = field(default_factory=set)

    @property
    def confirmed(self):
        """Claude left a question unanswered too, or failed on two items. Until then it may be the ticket's own fault (a prompt too long)."""
        return self.asked > 0 or len(self.met_by) > 1


def session_name(handle):
    """How the events name a session: "<role>:<its folder>"."""
    return f"{handle['role']}:{Path(handle['workdir']).name}"


def last_outage(ctx):
    """The last Outage in the event log, or None."""
    return next(reversed(outages(ctx)), None)


def outages(ctx):
    """Every Outage in the event log, oldest first. A `claude-down` event with a `to` is a session that failed (`from`: its repo), one
    without is a question without an answer. The `to` of an alert's event is the `since` of its outage; without one it is the last."""
    found, last = [], None
    for e in read_events(events.path())[0]:
        if e["item"] != LOGIN:
            continue
        what, at = e.get("what"), when(e["ts"])
        if what == CLAUDE_DOWN and e["to"]:
            if last is None or last.works:
                last = Outage(since=at)
                found.append(last)
            role, _, name = e["to"].partition(":")
            last.roles.add(role)
            last.met_by.add(name.partition("-")[0])  # a run id starts with the item's number (`new_claim`)
            if last.over or not last.seen:
                last.over, last.seen, last.why, last.repo, last.role = None, at, e["why"], e["from"], role
        elif last and what == CLAUDE_DOWN:
            last.seen, last.why, last.asked = at, e["why"], last.asked + 1
        elif last and what == CLAUDE_ANSWERS:
            last.over = at
        elif last and what == CLAUDE_WORKS:
            last.works = True
        elif last and what in (TOLD_DOWN, TOLD_WORKS):
            next((o for o in found if iso(o.since) == e["to"]), last).told.add(what)
    return found


def claude_down(ctx):
    """The Outage that is going on, or None."""
    last = last_outage(ctx)
    return last if last and not last.over else None


def ask_again_at(ctx, down):
    """When Claude is asked: at once while it is not confirmed, else `outage_wait` after the last time it did not answer."""
    return down.seen + outage_wait(ctx) if down.confirmed else down.seen


def outage_wait(ctx):
    """`outage_retry_seconds`; not set: one lease."""
    return timedelta(seconds=ctx.cfg["outage_retry_seconds"] or ctx.cfg["limits_seconds"][LIMIT.LEASE])


# ---- what other modules provide ----


def backend(given, module):
    """`given` (a test's stub), or the module delivery/<module>.py."""
    return given or importlib.import_module(f"delivery.{module}")


def level(ctx, repo):
    """The readiness level to act on for "org/name": 1 = code may merge on green, 0 = a human merges."""
    got = ctx.levels(repo, ctx.cfg) if ctx.levels else backend(None, "readiness").current(repo, ctx.cfg).level
    if got not in (0, 1) or isinstance(got, bool):
        raise ContractError(f"readiness level of {repo}: expected 0 or 1, got {got!r}")
    return got


def drop(home, name, data):
    """Put one file in the drop folder, whole or not at all, and return its path. The next tick files it.
    Use a name that is the same on a second try and new for the next session (the session's workdir name): a file already waiting is replaced, one already taken is not filed twice."""
    if not re.fullmatch(r"[\w.-]+", name) or name.startswith("."):
        raise ContractError(f"drop file name {name!r}: letters, digits, dots and dashes only")
    folder = Path(home) / "drop"
    path = folder / f"{name}.json"
    for taken in ("done", "bad"):
        if (folder / taken / path.name).exists():
            return folder / taken / path.name
    folder.mkdir(parents=True, exist_ok=True)
    tmp = folder / f".{name}.tmp"
    tmp.write_text(json.dumps(validate("drop-file", data), indent=1), encoding="utf-8")
    tmp.replace(path)
    return path
