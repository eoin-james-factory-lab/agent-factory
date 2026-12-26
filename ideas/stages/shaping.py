"""Shaping stage: an Idea becomes a Ready ticket.

  on_tick   the Shaping timer; claims waiting items, highest Value first, `workers` at a time
  run       for a claimed item: starts the shaper session, takes its result, writes it to the issue, runs the Ready gate

One claim is one try. A try fails when the gate refuses the ticket, or the session timed out, was lost or gave no valid result.
The first failure since the item came into Shaping gets one more try, the second goes to Rethink. Why a try failed is in its claim's
`outcome`, which the next session reads. A Claude limit or outage is not a try: the item waits in Shaping. A write that GitHub refuses
is a failed try; one that fails for another reason is made again each tick, for at most one Shaping limit.

The title and text an issue had before are kept in a comment, not in the body: the body goes into a public PR, the site repo is private.

A split: the same session shapes the children. Code files all of them as sub-issues, then runs the gate on each; one the gate refuses
stays in Shaping and is shaped again by itself. The parent waits in Ready, blocked by its children (the "split" note), and
delivery/stages/merge.py closes it. A split into more than `max_split_children` is refused like a ticket that fails the gate.
Killed between two writes, the next tick goes on from the session's result.
With `refinement: off` in the site config nothing here runs: items stay in Shaping, and a session's result waits.
"""

from datetime import UTC, datetime
from http import HTTPStatus
from pathlib import Path

from control import config, ontology, status
from control.contracts import BEFORE_SHAPING as BEFORE
from control.contracts import (
    CLAUDE_DOWN,
    CONFIDENCE,
    FORM_CHECK,
    IDEA_INVALID,
    IMPACT,
    JOB,
    NOTHING,
    PRIORITY,
    SHAPER_PRIORITIES,
    SIZE,
    SIZES,
    SOURCE_FIELD,
    STATE,
    TARGET_REPO,
    USAGE_LIMIT,
    VALUE,
    WORKER,
    add_note,
    end,
    is_split_parent,
    iso,
    key,
    limited_until,
    notes,
    own_comments,
    parse_note,
    read_claim,
    session_failed,
    take_claim,
    timers,
    update_claim,
    when,
)
from delivery import gate
from delivery.runner import poll_session, session_dir, session_of, start_session, stop_session
from github import hierarchy, issues
from github.core import GHError

handles = [STATE.SHAPING]

ROLE = "shaper"
PROMPT = Path(__file__).resolve().parents[2] / "agents" / "roles" / "shaper.md"  # lint: ok the repo's root
AT_WORK, GATE_ONLY = "being shaped", "at the Ready gate"  # claim steps
NOT_A_TRY = (USAGE_LIMIT, CLAUDE_DOWN, "needs-login", "api-error")  # nothing is wrong with the item
PASSED = "passed the Ready gate"
KEPT = "**The factory rewrote this issue as a ticket.** This is what it said before, the title first:"
ERROR_AT = "shaping-error-at"  # in the claim's counts: when a step first failed (epoch seconds)
TITLE_MAX = 256  # lint: ok GitHub's limit


def on_tick(ctx):
    if not config.refinement_on(ctx.cfg):
        return
    failed = []
    _claim_waiting(ctx, failed)
    if failed:
        raise ExceptionGroup("cards that failed", failed)


def run(ctx, item):
    if not config.refinement_on(ctx.cfg):
        return
    claim = read_claim(ctx, item)[1]
    if claim is None or claim["outcome"] or not _ours(ctx, claim):
        return  # waiting for its turn, or another machine's
    try:
        _step(ctx, item, claim)
    except Exception as e:
        claim = read_claim(ctx, item)[1]
        if claim["outcome"]:
            raise  # the ending is recorded, and finished at the start of the next tick
        if not (isinstance(e, GHError) and e.status == HTTPStatus.UNPROCESSABLE_ENTITY):  # else: it is refused for good
            now, first = int(ctx.now().timestamp()), claim["counts"].get(ERROR_AT, 0)
            if first < int(when(claim["claimed_at"]).timestamp()):  # none yet in this claim
                update_claim(ctx, item, counts={**claim["counts"], ERROR_AT: now})
                raise
            if ctx.awake_since(datetime.fromtimestamp(first, UTC)).total_seconds() <= _limit(ctx):
                raise  # it may work next tick
        got = poll_session(ctx, claim["session"]) if claim["session"] else None
        _failed(ctx, item, f"{type(e).__name__}: {e}", error="bad-result", **(got.usage if got else {}))


def _step(ctx, item, claim):
    workdir = session_dir(ctx, claim["run_id"], ROLE, 0)
    handle = session_of(claim, workdir)
    if handle is None:
        split = notes(ctx, item, "split")
        if split:  # a kill or a failed write cut it short, or a person sent it back: its children are the work
            _enter_children(ctx, item, split[-1][1]["children"])
        if split or claim["step"] == GATE_ONLY:  # shaped already
            _gate(ctx, item, PASSED)
        elif not limited_until(ctx):
            update_claim(ctx, item, session=start_session(ctx, ROLE, PROMPT.read_text(encoding="utf-8"), workdir, _inputs(ctx, item)))
        return
    got = poll_session(ctx, handle)
    if got is None:
        return
    if got.error in NOT_A_TRY:
        why = session_failed(got.error, got.why)
        if got.usage:
            ctx.event(item, got.error, why, **got.usage)
        end(ctx, item, why, error=got.error, retry_at=got.retry_at)
    elif not got.ok:
        _failed(ctx, item, session_failed(got.error, got.why), error=got.error, **got.usage)
    elif got.verdict == IDEA_INVALID:
        why = f"{IDEA_INVALID}: {got.result['summary']}"
        end(ctx, item, why, STATE.RETHINK, why, **got.usage)
    else:
        passed, found = _apply(ctx, item, got.result)
        _gate(ctx, item, passed, found, **got.usage)


def _limit(ctx):
    return timers(ctx, STATE.SHAPING)[0][1]


# ---- the queue ----


def _ours(ctx, claim):
    return (claim["worker"], claim["host"]) == (ctx.worker, ctx.host)


def _held(ctx, card):
    """The claim of whoever works on it, or None. Another machine's counts until its lease runs out."""
    claim = read_claim(ctx, card.name)[1] if card.fields.get(WORKER) else None
    return claim if claim and not claim["outcome"] and (_ours(ctx, claim) or when(claim["lease_until"]) > ctx.now()) else None


def _check_timer(ctx, item, claim):
    """Our session ran too long: stop it. A result that is waiting is for `run`."""
    handle = claim["session"]
    if not handle or not _ours(ctx, claim) or ctx.awake_since(when(handle["started_at"])).total_seconds() <= _limit(ctx):
        return
    if poll_session(ctx, handle) is None:
        stop_session(ctx, handle)
        _failed(ctx, item, session_failed("timeout", f"no result after {_limit(ctx)} seconds"), error="timeout")


def _claim_waiting(ctx, failed):
    waiting, free = [], ctx.cfg["workers"]
    for card in ctx.board():
        if card.status == STATE.SHAPING and not card.human_moved:
            try:
                if claim := _held(ctx, card):
                    free -= 1
                    _check_timer(ctx, card.name, claim)
                else:
                    waiting.append((-(ctx.fields(card.name).get(VALUE) or 0), key(card.name)[1], card.name))
            except Exception as e:  # noqa: BLE001 one bad card must not stop the queue
                e.add_note(card.name)
                failed.append(e)
    if free <= 0 or limited_until(ctx):
        return
    for *_, item in sorted(waiting):
        try:
            if free > 0 and take_claim(ctx, item, AT_WORK):  # None: it waits after a Claude limit, or another loop was first
                free -= 1
        except Exception as e:  # noqa: BLE001
            e.add_note(item)
            failed.append(e)


# ---- one try ----


def _failures(ctx, item):
    """The outcomes of the failed tries since the item came into Shaping, latest first."""
    found = []
    for _, claim in reversed(notes(ctx, item, "claim")):
        ending = claim["ending"] or {"from": STATE.SHAPING, "to": None}  # none: its lease ran out
        if ending["from"] != STATE.SHAPING or ending["to"] not in (None, STATE.SHAPING):
            break  # triage's claim, or the one that took it out of Shaping before
        if ending["to"] or (claim["error"] and claim["error"] not in NOT_A_TRY):
            found.append(claim["outcome"])
    return found


def _failed(ctx, item, why, error=None, via=None, **usage):
    """One more try, or Rethink when this was the second failure."""
    if _failures(ctx, item):
        if not via:
            usage["what"] = str(timers(ctx, STATE.SHAPING)[0][0]["transition"])  # not idea-invalid's row, which has the same ends
        end(
            ctx,
            item,
            f"failed twice, {why}",
            STATE.RETHINK,
            f"the factory tried twice to make a ticket of it, and failed. The last time: {why}",
            via=via,
            **usage,
        )
    elif via:
        end(ctx, item, why, STATE.SHAPING, why, via=via, **usage)
    else:
        ctx.event(item, error, why, **usage)  # no Status change, so the session's cost is recorded here
        end(ctx, item, why, error=error, retry_at=iso(ctx.now()))


def _gate(ctx, item, passed, found=None, **usage):
    """Through the Ready gate: Ready, or a failed try. `found`: problems known already."""
    found = found or gate.problems(ctx, item)
    if found:
        _failed(ctx, item, f"the ticket is not complete yet: {'; '.join(found)}", via=gate.STEP, **usage)
    else:
        end(ctx, item, passed, STATE.READY, passed, via=gate.STEP, **usage)


def _inputs(ctx, item):
    """What the session gets: files beside it, and a clone of the target repo to read."""
    repo, number = ctx.issue(item)
    issue, have = issues.get(ctx.core, repo, number), ctx.fields(item).get(TARGET_REPO)
    comments, now = [c["body"] for c in issues.comments(ctx.core, repo, number)], gate.text_of(issue["body"])
    mine = [c["body"] for c in own_comments(ctx, item)]
    kept = [c.removeprefix(BEFORE).strip().removeprefix(KEPT).strip() for c in mine if c.startswith(BEFORE)]
    if gate.is_shaped(issue["body"]) and kept:
        idea = [kept[-1], "# The ticket made of it before, as it is now", f"Title: {issue['title']}", now]
    else:  # an Idea, a body the owner wrote anew, or a split's child
        idea = [f"# {issue['title']}", now or "No text."]
    if have:
        idea.append(f"Target repo, set already: {have}")
    said = [c for c in comments if not c.startswith((BEFORE, FORM_CHECK)) and not parse_note(c)]
    if said:
        idea += ["# Comments", "\n\n---\n\n".join(said)]
    files = {"idea.md": "\n\n".join(idea) + "\n", "shapes.md": _shapes(ctx), "related.md": _related(ctx, issue, repo)}
    failures = _failures(ctx, item)
    if failures:
        files["last-try.md"] = f"{failures[0]}\n"
    return {"files": files, "repo": _target(ctx, have), "seconds": _limit(ctx)}


def _target(ctx, repo):
    """The enabled repo an item is for: the one it names, or the only one there is."""
    enabled = ctx.cfg["enabled_repos"]
    return repo if repo in enabled else enabled[0] if not repo and len(enabled) == 1 else None


def _shapes(ctx):
    """The job types and the words a ticket may use, from the ontology and the config."""
    out = [
        f"Priorities: {', '.join(SHAPER_PRIORITIES)}. Sizes: {', '.join(SIZES)}.",
        f"Ways to verify a Done-when line: {', '.join(gate.VERIFY)}. It must work as written: {gate.NO_ORIGIN}. And {gate.NO_VARIABLE}.",
        f"Target repos: {', '.join(ctx.cfg['enabled_repos'])}.",
        f"Children of a split: at most {_most_children(ctx)}.",
    ]
    for name in ctx.cfg["job_types"]:
        job = ctx.onto.jobtypes[name]
        wanted = ", ".join(s for s in job["required-sections"] if s != gate.DONE_WHEN)
        out.append(
            f"## {name}\n\n{job['meaning']}\n\n- Sections: {wanted}\n- Steps of the work: {', '.join(job['steps'])}\n"
            f"- Done means: {job['done']}\n- The checker asks: {', '.join(job['checker-criteria'])}"
        )
    return "\n\n".join(out) + "\n"


def _words(issue):
    return {w for w in f"{issue['title']} {issue['body'] or ''}".lower().split()}


def _open_issues(ctx, repo):
    return hierarchy.paged(ctx.core, f"/repos/{repo}/issues")  # GitHub lists the open ones


def _related(ctx, me, repo):
    """Every open ticket and Idea, the nearest first (by shared words), one line each."""
    mine = _words(me)
    dump = ctx.onto.jobtypes[JOB.DUMP]["github-type"]
    rows = []
    for i in _open_issues(ctx, repo):
        kind = (i.get("type") or {}).get("name")
        if i["number"] != me["number"] and kind != dump and "pull_request" not in i:
            words = _words(i)
            near = len(mine & words) / (len(mine | words) or 1)
            rows.append((-near, i["number"], f"- #{i['number']} ({kind}) {i['title']}: {' '.join((i['body'] or '').split())[:200]}"))
    return "\n".join(line for *_, line in sorted(rows)) or "No other open items."


# ---- the result ----


def _apply(ctx, item, result):
    """Write the result to GitHub: (what to say when the gate passes, the problems found on the way or None)."""
    tickets = [{**t, "title": " ".join(t["title"].split())} for t in (result["ticket"], *result["children"])]
    found = _plan_problems(ctx, item, tickets)
    if found:
        return "", found
    (repo, number), have, ticket = ctx.issue(item), ctx.fields(item), tickets[0]
    _keep_before(ctx, item)
    change = {"title": ticket["title"], "body": gate.render(ctx.onto, ticket), "type": ctx.onto.jobtypes[ticket["job_type"]]["github-type"]}
    ctx.core.rest("PATCH", f"/repos/{repo}/issues/{number}", change)  # one write, so the issue is never half a ticket
    _write_fields(ctx, item, ticket, have.get(PRIORITY), have.get(TARGET_REPO) or ticket["target_repo"] or _target(ctx, None))
    found = gate.problems(ctx, item)
    if found:  # a parent that is refused files no children
        return "", found
    blockers = [issues.get(ctx.core, repo, n)["id"] for n in ticket["blocked_by"]]
    passed = PASSED
    if tickets[1:]:
        first = have.get(PRIORITY) if have.get(PRIORITY) not in SHAPER_PRIORITIES else None  # p0, which only the owner sets
        made = _file_children(ctx, item, tickets[1:], first, blockers)
        blockers += [i["id"] for i in made]
        numbers = [i["number"] for i in made]
        passed = f"split into {', '.join(f'#{n}' for n in numbers)}"
    _wait_for(ctx, item, blockers)
    if tickets[1:]:  # only now is the split complete on GitHub, so from here on it is finished, never made again
        if not is_split_parent(ctx, item):
            text = (
                f"**This work is {passed}.** Those are built instead of this ticket, which closes by itself when they are done. {NOTHING}"
            )
            add_note(ctx, item, "split", {"children": numbers}, text)
        _enter_children(ctx, item, numbers)
    return passed, None


def _keep_before(ctx, item):
    """Save the title and text the shaper worked from, once, before they are replaced."""
    repo, number = ctx.issue(item)
    issue = issues.get(ctx.core, repo, number)
    text = f"{BEFORE}\n{KEPT}\n\n# {issue['title']}\n\n{gate.text_of(issue['body']) or '(It had a title only.)'}"
    if not gate.is_shaped(issue["body"]) and text not in [c["body"] for c in own_comments(ctx, item)]:
        issues.comment(ctx.core, repo, number, text)


def _most_children(ctx):
    return ctx.cfg["max_split_children"] or 0


def _plan_problems(ctx, item, tickets):
    """What would stop the writes half-way, checked for the ticket and its children before the first one."""
    found = [f"the title is longer than {TITLE_MAX} characters: {t['title']}" for t in tickets if len(t["title"]) > TITLE_MAX]
    if len(tickets) - 1 > _most_children(ctx):
        found.append(f"it is split into {len(tickets) - 1} parts, and the most allowed is {_most_children(ctx)}")
    titles = [t["title"] for t in tickets]
    found += [f"the split gives two tickets the title '{t}'" for t in dict.fromkeys(titles) if titles.count(t) > 1]
    repos = {t["target_repo"] for t in tickets} - {None, *ctx.cfg["enabled_repos"]}
    found += [f"the factory does not work on {r}, only on {', '.join(ctx.cfg['enabled_repos'])}" for r in sorted(repos)]
    return found + gate.link_problems(ctx, item, list(dict.fromkeys(n for t in tickets for n in t["blocked_by"])))


def _write_fields(ctx, item, ticket, priority, repo):
    """`priority`: the one it has, which stays, since the owner may have set it. Size was triage's guess; shaping decides it."""
    ctx.write_fields(item, {PRIORITY: priority or ticket["priority"], SIZE: ticket["size"], TARGET_REPO: repo})


def _wait_for(ctx, item, ids):
    """Native blocked-by links to these issues (database ids)."""
    repo, number = ctx.issue(item)
    have = {i["id"] for i in hierarchy.blocked_by(ctx.core, repo, number)}
    for i in dict.fromkeys(ids):
        if i not in have:
            hierarchy.add_blocked_by(ctx.core, repo, number, i)


def _file_children(ctx, parent, tickets, priority, blockers):
    """The children's issues, in order, complete but with no Status yet. One that is there already is not made again: a sub-issue
    with its title, or the same issue that was made but not linked yet. What the parent waits for, each child waits for."""
    repo, number = ctx.issue(parent)
    linked = {i["title"]: i for i in hierarchy.sub_issues(ctx.core, repo, number)}
    loose = {(i["title"], i["body"]): i for i in _open_issues(ctx, repo)}
    have = ctx.fields(parent)
    scores = {f: v for f, v in have.items() if f in (SOURCE_FIELD, IMPACT, CONFIDENCE, VALUE)}
    made = []
    for t in tickets:
        issue, body = linked.get(t["title"]), gate.render(ctx.onto, t)
        if issue is None:
            issue = loose.get((t["title"], body))
            if issue is None or ctx.fields(_ticket(parent, issue["number"])).get(status.STATUS):  # another parent's
                issue = issues.create(ctx.core, repo, t["title"], body, ctx.onto.jobtypes[t["job_type"]]["github-type"])
            hierarchy.add_sub_issue(ctx.core, repo, number, issue["id"])
        made.append(issue)
        child = _ticket(parent, issue["number"])
        if ctx.fields(child).get(status.STATUS):
            continue  # filed before a kill; from here on it is an item of its own
        ctx.write_fields(child, scores)
        _write_fields(ctx, child, t, priority, t["target_repo"] or have.get(TARGET_REPO))
        after = [made[n]["id"] for n in t["after"]] + [issues.get(ctx.core, repo, n)["id"] for n in t["blocked_by"]]
        _wait_for(ctx, child, blockers + after)
    return made


def _enter_children(ctx, parent, numbers):
    """Put the children that have no Status yet through the gate."""
    for n in numbers:
        child = _ticket(parent, n)
        if not ctx.fields(child).get(status.STATUS):
            take_claim(ctx, child, GATE_ONLY)
            ctx.move(child, STATE.SHAPING, f"split from #{key(parent)[1]}")
            _gate(ctx, child, PASSED)


def _ticket(parent, number):
    """The full name of a child: it is in its parent's repo."""
    return ontology.full_name(key(parent)[0], "ticket", number)
