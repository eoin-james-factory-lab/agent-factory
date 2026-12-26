"""Claim, lease and heartbeat: which Ready ticket is taken next, and how a dead worker's ticket comes back.

A claim is written in this order: Worker field, assignee, claim comment, Status (control/contracts.py take_claim, then the move).
Status is last, so a Taken ticket always has a claim. A claim that a kill cut short goes on, in the same comment, when the ticket is
next at the top; it is taken off when the ticket leaves the queue or the lease ends. All of it is on GitHub; nothing is kept between ticks.
"""

from control import board_fields, contracts, events, ontology, status
from control.contracts import JOB, PRIORITY, REASON, STATE, TARGET_REPO, WORKER, key, when
from delivery.runner import beating
from github import hierarchy, issues
from github.core import GHError

PRIORITIES = board_fields.spec()["issue-fields"][PRIORITY]["options"]  # p0 first
RETAKE = (STATE.TAKEN, STATE.BUILDING)  # an expired lease sends these back to Ready
LATER = (STATE.SENT_BACK, STATE.CHECKING, STATE.CI, STATE.MERGING)
BUSY = RETAKE + LATER  # a worker has it; in Your merge it waits for a person, so the worker is free
CLAIMED = (*BUSY, STATE.YOUR_MERGE)  # always has a claim
CLOSED_UNDONE = ("not_planned", "duplicate")  # GitHub's reasons for closing an issue without its work
LEASE_OVER = "the lease ran out"  # how the claim of a dead worker ends
STAGE_CLAIMS = (STATE.INBOX, STATE.SHAPING)  # triage and shaping hold a claim while their session runs, and replace a dead one


def _each(items, fn, failed):
    """fn(name, item) for each (name, item). One that fails is added to `failed` and does not stop the others."""
    for name, item in items:
        try:
            fn(name, item)
        except Exception as e:  # noqa: BLE001
            e.add_note(name)
            failed.append((name, e))


def _report(failed):
    if failed:
        raise RuntimeError("; ".join(f"{name}: {type(e).__name__}: {e}" for name, e in failed)) from ExceptionGroup(
            "cards", [e for _, e in failed]
        )


# ---- the queue ----


def is_first_ready(ctx, item):
    """Is this the first Ready card on the board? The loop calls the stage for each Ready card; one call per tick does the claiming."""
    ready = (c.name for c in ctx.board() if c.status == STATE.READY and not c.human_moved)
    return item == next(ready, None)


def claim_top(ctx):
    """Claim from the top of the queue (p0 first, then the oldest issue) until every worker has a ticket. A ticket that cannot be
    claimed now is passed over: closed, blocked (`holds`), a split parent, or waiting after a failure. One that another loop is
    claiming uses up a worker: it is about to be Taken."""
    free = ctx.cfg["workers"] - sum(c.fields.get(status.CODE_STATUS) in BUSY for c in ctx.board())
    if free <= 0 or contracts.limited_until(ctx):
        return
    queue, taken, failed = [], [], []

    def rank(name, card):
        got = ctx.fields(name)
        if got.get(status.STATUS) == got.get(status.CODE_STATUS) == STATE.READY:  # as GitHub has it now, not when the board was read
            priority = got.get(PRIORITY)
            place = PRIORITIES.index(priority) if priority in PRIORITIES else len(PRIORITIES)
            queue.append((place, key(name)[1], name, priority or "no priority"))

    def take(name, why):
        if len(taken) == free or not claimable(ctx, name):
            return
        claim = contracts.take_claim(ctx, name, "claimed", assignee=_login(ctx))
        if claim or not contracts.read_claim(ctx, name)[1]["outcome"]:
            taken.append(name)  # by this loop, also when the rest fails, or by another one: a worker has it
        if claim:
            if not claim["branch"]:  # a ticket that came back keeps the branch it had
                contracts.update_claim(ctx, name, branch=f"factory/{key(name)[1]}")
            ctx.move(name, STATE.TAKEN, why)

    ready = [c for c in ctx.board() if c.status == STATE.READY and not c.human_moved]
    _each([(c.name, c) for c in ready if c.fields.get(TARGET_REPO) in ctx.cfg["enabled_repos"]], rank, failed)
    _each([(name, f"top of the queue ({priority})") for _, _, name, priority in sorted(queue)], take, failed)
    _report(failed)


def claimable(ctx, item):
    """Can this Ready ticket be taken, as far as GitHub knows? The queue also asks that its repo is enabled."""
    if issues.get(ctx.core, *ctx.issue(item))["state"] != "open":
        return False
    waits = any(holds(ctx, item, b) for b in hierarchy.blocked_by(ctx.core, *ctx.issue(item)))
    return not waits and not contracts.is_split_parent(ctx, item)


def holds(ctx, item, blocker):
    """Does this blocked-by issue keep `item` from being taken? An open one does, and so does one closed without its work being done.
    A closed one the factory knows (`_code_state`) holds until it is Done: GitHub's default close button says "completed" even for a
    ticket a person gives up. For one it does not know, and for an Idea that never left the funnel, the close reason says it."""
    if blocker["state"] == "open":
        return True
    idea = (blocker.get("type") or {}).get("name") == ctx.onto.jobtypes[JOB.IDEA]["github-type"]
    state = _code_state(ctx, item, blocker["html_url"], blocker["number"], "idea" if idea else "ticket")
    if state == STATE.DONE:
        return False
    if state is None or (idea and ctx.onto.states[state]["side"] == "funnel"):
        return blocker["state_reason"] in CLOSED_UNDONE
    return True


def _code_state(ctx, item, url, number, kind):
    """The last Status code wrote for the issue, or None. It is the `Code status` of its card as GitHub has it now (a close may have
    been mirrored in this tick; an archived card still has its fields), and for a card without one (taken off the board, say), what
    the event log of this machine says. Only an issue of the ticket's own repo, the site repo, has one."""
    if url != f"https://github.com/{ctx.issue(item)[0]}/issues/{number}":
        return None
    name = ontology.full_name(key(item)[0], kind, number)
    if state := ctx.gh.get_fields(name).get(status.CODE_STATUS):
        return state
    log = reversed(contracts.read_events(events.path())[0])
    seen = (e.get("to") for e in log if contracts.about_item(e) and key(e["item"]) == key(name))
    return next((to for to in seen if to in ctx.onto.states), None)


def _login(ctx):
    """The GitHub login the factory acts as, to try as the assignee. None for an App: GitHub gives it no user."""
    try:
        return ctx.core.rest("GET", "/user")["login"]
    except GHError:
        return None


# ---- the lease ----


def tend(ctx):
    """Each tick: extend the lease of every claim whose work goes on, then deal with the claims nobody extends (not while paused)."""
    cards = [c for c in ctx.board() if c.fields.get(WORKER) or c.fields.get(status.CODE_STATUS) in CLAIMED]
    failed = []
    _each([(c.name, c) for c in cards], lambda name, card: _tend(ctx, name, card), failed)
    _report(failed)


def _tend(ctx, item, card):
    state = card.fields.get(status.CODE_STATUS)  # not the Status: a card a human dragged is still being worked on
    claim = contracts.read_claim(ctx, item)[1]
    held = claim is not None and not claim["outcome"]
    if held and state in (*CLAIMED, *STAGE_CLAIMS) and beating(ctx, claim):
        _beat(ctx, item, claim)
        return
    if ctx.cfg["paused"] or card.human_moved or _is_ending(claim, state, card):
        return
    ours = held and (claim["worker"], claim["host"]) == (ctx.worker, ctx.host)
    expired = held and when(claim["lease_until"]) <= ctx.now()
    if state in RETAKE and not held:
        ctx.move(item, STATE.READY, "no claim holds it")
    elif state in RETAKE and expired:
        why = f"no heartbeat from {claim['worker']}, lease ended {claim['lease_until']}; branch {claim['branch'] or 'none yet'} kept"
        died = _deaths(ctx, item) + 1 if state == STATE.BUILDING else 0
        if died > _max_retakes(ctx):
            contracts.block(
                ctx, item, REASON.KEEPS_FAILING, f"the Claude session that builds it ended without a result {died} times in a row"
            )
        else:
            contracts.end(ctx, item, LEASE_OVER, STATE.READY, why)
    elif state in CLAIMED and (not held or (expired and not ours)):  # not back to Ready from here: this loop goes on with it
        contracts.take_claim(ctx, item, claim["step"] if claim else "taken over", assignee=_login(ctx))
    elif held and state not in (*CLAIMED, *STAGE_CLAIMS) and (expired or (ours and state != STATE.READY)):
        since = "" if state == STATE.READY else f". The card has been moved to {state} since, so the factory leaves it there"
        contracts.end(ctx, item, f"{contracts.NOT_BEGUN}{since}")


def _deaths(ctx, item):
    """How many claims before this one ended in Building because the session died, in a row: any other ending starts the count again,
    so a ticket that a person unblocks has all its tries. One that ended before the work began (Ready, Taken) says nothing."""
    died = 0
    for _, claim in reversed(contracts.notes(ctx, item, "claim")):
        frm = (claim["ending"] or {}).get("from")
        if claim["outcome"] in (None, contracts.LOST_RACE) or frm in (STATE.READY, STATE.TAKEN):
            continue
        if claim["outcome"] != LEASE_OVER:
            break
        died += 1
    return died


def _max_retakes(ctx):
    most = ctx.cfg["max_retakes"]
    return ctx.cfg["max_auto_clears"] if most is None else most


def _is_ending(claim, state, card):
    """The claim is over, but its move (to Blocked, say) failed so far: `contracts.settle` tries again at the start of each tick."""
    ending = claim and claim["outcome"] and claim["ending"]
    return bool(ending and ending["to"] and ending["from"] == state and card.fields.get(WORKER))


def _beat(ctx, item, claim):
    """The heartbeat: the claim comment gets a new lease end, once per `heartbeat_seconds`."""
    lease = contracts.lease_end(ctx)
    if (when(lease) - when(claim["lease_until"])).total_seconds() >= ctx.cfg["heartbeat_seconds"]:
        contracts.update_claim(ctx, item, lease_until=lease)
