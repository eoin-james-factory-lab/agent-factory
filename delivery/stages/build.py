"""Build: a Taken or Sent back ticket gets a builder session (Research: a researcher, _research.py), and its work becomes a pull request.

  Taken, Sent back   (no job type: Blocked, needs-decision) start the session on the claim's branch (a branch GitHub has is continued) -> Building
  Building           done: check the commits, push, open the PR -> Checking
                     blocked -> Blocked with its reason; idea-invalid -> Rethink; a failed session: FAILED below

Code reads the work only as the bundle the runner verified, in the session's own bare repo (delivery/session.py). Before a push it
refuses (Blocked, keeps-failing, nothing pushed) a change to DENIED paths and anything lib/scan.py says must not go public.
The config's protected_paths are not refused here: they stop the merge (Your merge). What a session committed is pushed to the
branch even when it failed or ran out of time, so the next one continues it; only the commits of a session that was killed are lost.
Every step may be done twice: a kill anywhere is safe.
"""

import logging
import re
from http import HTTPStatus

from control import status
from control.contracts import (
    _CLOSING,
    CLAUDE_DOWN,
    IDEA_INVALID,
    REASON,
    SOURCE,
    STATE,
    TARGET_REPO,
    USAGE_LIMIT,
    ContractError,
    block,
    claude_down,
    drop,
    end,
    feedback,
    iso,
    key,
    limited_until,
    parse_ref,
    pr_body,
    read_claim,
    session_failed,
    timers,
    type_missing,
    update_claim,
)
from delivery.runner import poll_session, session_dir, session_of, start_session
from delivery.session import NO_ACCESS, NO_NETWORK, RESULT_REF, git, out, remote
from delivery.stages import _research
from github import issues, pulls
from github.core import GHError
from lib import denypaths, scan

log = logging.getLogger("factory.build")

handles = [STATE.TAKEN, STATE.SENT_BACK, STATE.BUILDING]

# These change what git shows for other paths, so the diff that is checked would not be what lands. `.factory` is an area's own state.
DENIED = (".gitmodules", ".gitattributes", "**/.gitattributes", ".factory")
FAILED = {  # a session's error -> the reason its ticket is Blocked; bad-result is tried once more first, lost waits for the lease
    USAGE_LIMIT: REASON.OUTSIDE_DOWN,
    CLAUDE_DOWN: REASON.OUTSIDE_DOWN,
    "api-error": REASON.OUTSIDE_DOWN,
    "needs-login": REASON.NEEDS_ACCESS,
    "timeout": REASON.KEEPS_FAILING,
    "bad-result": REASON.KEEPS_FAILING,
}


class Refused(Exception):
    """The work must not or cannot be pushed, and trying again will not help."""

    def __init__(self, why, reason=REASON.KEEPS_FAILING):
        super().__init__(why)
        self.reason = reason


def run(ctx, item):
    claim = read_claim(ctx, item)[1]
    if claim is None or claim["outcome"] or (claim["worker"], claim["host"]) != (ctx.worker, ctx.host):
        return  # nobody's or another machine's: the timers and the lease settle it
    state, last = ctx.gh.get_fields(item)[status.STATUS], feedback(ctx, item)
    retry = _retry_key(claim, last)
    n = f"{last['round'] if last else 0}" + ("-1" if claim["counts"].get(retry) else "")
    role = _role(ctx, item, claim, n)
    workdir = session_dir(ctx, claim["run_id"], role, n)
    handle = session_of(claim, workdir)
    if handle is None:
        handle = _start(ctx, item, claim, state, last, role, workdir)
        if handle is None:
            return
    if state != STATE.BUILDING:
        ctx.move(item, STATE.BUILDING, f"{role} session {workdir.name} started")
        return
    got = poll_session(ctx, handle)
    if got is None or got.error == "lost":
        return
    claim = read_claim(ctx, item)[1]
    if got.ok:
        _finish(ctx, item, claim, retry, workdir, got)
    else:
        _keep(ctx, item, claim, workdir, got)
        _failed(ctx, item, claim, retry, got.error, got.why, got.usage, got.retry_at)


def _role(ctx, item, claim, n):
    """Who works this ticket: by its issue type, but a session already started for `n` keeps its role, so a changed type starts no other."""
    role = (claim["session"] or {}).get("role")
    if role and session_of(claim, session_dir(ctx, claim["run_id"], role, n)):
        return role
    return _research.ROLE if _research.is_research(ctx, issues.get(ctx.core, *ctx.issue(item))) else "builder"


def _retry_key(claim, last):
    return f"builder-retry {claim['run_id']} {last['round'] if last else 0}"


def _start(ctx, item, claim, state, last, role, workdir):
    """Start the session (or find the one this workdir has) and put it in the claim. None: not now; the item has moved on, or waits in Sent back while Claude is down."""
    until = limited_until(ctx)
    if until and not workdir.exists():  # one that was started before a kill is only found again
        down = claude_down(ctx)
        error = CLAUDE_DOWN if down else USAGE_LIMIT
        why = (
            f"Claude has not answered since {down.since.astimezone():%H:%M on %A}"
            if down
            else f"the Claude usage limit is reached until {until.astimezone():%H:%M on %A}"
        )
        if down and state == STATE.SENT_BACK:
            return None  # it waits where it is: its timer stands still, and nothing of it has failed
        if state == STATE.TAKEN:  # Taken cannot be Blocked
            end(ctx, item, error, STATE.READY, why, error=error, retry_at=iso(until))
        else:
            block(ctx, item, REASON.OUTSIDE_DOWN, why, error=error, retry_at=iso(until))
        return None
    repo = ctx.fields(item).get(TARGET_REPO)
    if repo not in ctx.cfg["enabled_repos"]:
        raise ContractError(f"{item}: target repo {repo!r} is not in the config's enabled_repos")
    issue = issues.get(ctx.core, *ctx.issue(item))
    try:
        text = prompt(ctx, item, issue, last)
    except Refused as e:
        if state == STATE.TAKEN:  # Taken cannot be Blocked, and back in Ready it would be taken again at once
            ctx.move(item, STATE.BUILDING, "to say why it cannot be built")
        block(ctx, item, e.reason, str(e))
        return None
    branch = claim["branch"] or f"factory/{key(item)[1]}"
    budget = next(seconds for row, seconds in timers(ctx, STATE.BUILDING) if row["to"] == STATE.BLOCKED)
    if state == STATE.BUILDING:
        budget -= int(ctx.awake_since(ctx.entered(item, state)).total_seconds())
    spare = ctx.cfg["poll_seconds"] + ctx.cfg["heartbeat_seconds"]  # it ends a tick before the state's timer: its commits are pushed
    budget -= min(spare, budget // 2)
    files = {"ticket.md": f"# {issue['title']}\n\n{issue['body']}\n"}
    said = [c["body"] for c in issues.comments(ctx.core, *ctx.issue(item)) if not c["body"].startswith("<!--")]  # not the factory's own
    if said:
        files["comments.md"] = "\n\n---\n\n".join(said) + "\n"
    inputs = {
        "files": files,
        "repo": repo,
        "branch": branch,
        "seconds": max(1, budget),
    }
    handle = start_session(ctx, role, text, workdir, inputs)
    update_claim(ctx, item, session=handle, branch=branch, step=f"the {role} is working")
    return handle


def prompt(ctx, item, issue, last):
    """What the builder is told: the kind of ticket with its steps from the ontology, and why it was sent back."""
    name = (issue["type"] or {}).get("name")
    kind, job = next(((k, j) for k, j in ctx.onto.jobtypes.items() if j["github-type"] == name), (None, None))
    if job is None:
        raise Refused(type_missing(ctx, name), REASON.NEEDS_DECISION)
    text = [
        f"Work on ticket {item}. It is in ticket.md.",
        "",
        f"Kind of ticket: {kind}. {job['meaning']}",
        f"Steps: {'; '.join(job['steps'])}.",
        f"Done means: {job['done']} Code opens and merges the pull request and closes the issue.",
        f"The checker will judge: {'; '.join(job['checker-criteria'])}.",
    ]
    if _research.is_research(ctx, issue):
        text += ["", *_research.task(ctx, item)]
    if last:
        text += ["", f"The work so far is on your branch. It was sent back by {last['by']} (round {last['round']}). Fix exactly this:"]
        text += [f"- {r}" for r in last["reasons"]]
        text += ["", "Your summary replaces the one on the pull request: say what the whole change does, not only this fix."]
    return "\n".join(text)


# ---- the session has ended ----


def _finish(ctx, item, claim, retry, workdir, got):
    said = got.result
    _follow_ups(ctx, item, claim, workdir, said)
    if said["verdict"] == "done":
        try:
            pr = _publish(ctx, item, claim, workdir, got)
        except Refused as e:
            block(ctx, item, e.reason, str(e), **got.usage)
            return
        if pr is None:
            _failed(ctx, item, claim, retry, "bad-result", "the session said that it was done, but it saved no work", got.usage)
            return
        update_claim(ctx, item, pr=pr, step="built, waits for the checker")
        ctx.move(item, STATE.CHECKING, f"built: {pr}", **got.usage)
        return
    _keep(ctx, item, claim, workdir, got)
    if said["verdict"] == IDEA_INVALID:
        end(ctx, item, IDEA_INVALID, STATE.RETHINK, f"{IDEA_INVALID}: {said['summary']}", **got.usage)
    else:
        block(ctx, item, said["block_reason"], said["summary"], **got.usage)


def _failed(ctx, item, claim, retry, error, why, usage, retry_at=None):
    if error == "bad-result" and not claim["counts"].get(retry):
        ctx.event(item, "builder-retry", why, **usage)
        update_claim(ctx, item, counts={**claim["counts"], retry: 1})  # the next tick starts another session
        return
    block(ctx, item, FAILED[error], session_failed(error, why), error=error, retry_at=retry_at, **usage)


def _follow_ups(ctx, item, claim, workdir, said):
    ideas, source = said["follow_ups"], SOURCE.AGENT_IN_WORK
    if claim["session"]["role"] == _research.ROLE:
        ideas, source = _research.new_ideas(ctx, item, workdir.name, ideas), SOURCE.RESEARCH_FACTORY
    if ideas:
        ideas = {"kind": "ideas", "org": ctx.org, "source": source, "parent": item, "ideas": ideas}
        drop(ctx.home, workdir.name, ideas)


def _keep(ctx, item, claim, workdir, got):
    """Push what an unfinished session committed, for the next one. Work that may not be pushed is left out."""
    if got.bundle:
        try:
            _push(ctx, ctx.fields(item)[TARGET_REPO], claim, workdir, _checked(item, claim, workdir, RESULT_REF))
        except Refused as e:
            log.warning("%s: the unfinished work is not kept: %s", item, e)


def _publish(ctx, item, claim, workdir, got):
    """Push the work and open its PR, unless it is open already. Returns "org/repo#number"; None when there is no work at all."""
    repo, issue = ctx.fields(item)[TARGET_REPO], issues.get(ctx.core, *ctx.issue(item))
    origin, summary = (
        workdir / "origin.git",
        re.sub(r"/\S*/" + re.escape(workdir.name) + "/?", "", got.result["summary"]).strip() or "Done.",
    )
    title, body = _CLOSING.sub(r"\1 issue\2", issue["title"]), pr_body(ctx, item, issue["title"], issue["body"], summary)
    default = _default(origin)
    if not got.bundle and not _branch_has_work(origin, default, claim["branch"]):
        return None
    made = RESULT_REF if got.bundle else f"refs/heads/{claim['branch']}"
    tip = _checked(item, claim, workdir, made, (("PR title", title), ("PR body", body)))
    left = out(origin, "diff", "--name-only", "--diff-filter=d", f"refs/heads/{default}...{tip}")
    if claim["session"]["role"] == _research.ROLE and not left:  # _checked let through nothing but findings
        raise Refused(f"the work was not published: it has no file with the findings, {_research.findings_file(key(item)[1])}")
    if got.bundle:
        _push(ctx, repo, claim, workdir, tip)
    pr = pulls.get(ctx.core, *parse_ref(claim["pr"])) if claim["pr"] else None
    if not pr or pr["state"] != "open":
        pr = pulls.find_open(ctx.core, repo, claim["branch"])
    if pr and pr["body"] != body:  # the checker holds the change against this text, so it must be the last session's
        pulls.edit_body(ctx.core, repo, pr["number"], body)
    if not pr:
        try:
            pr = pulls.open_pr(ctx.core, repo, claim["branch"], default, title, body)
        except GHError as e:
            if e.status not in (HTTPStatus.FORBIDDEN, HTTPStatus.UNPROCESSABLE_ENTITY) or "rate limit" in e.message.lower():
                raise  # the next tick tries again
            no_access = e.status == HTTPStatus.FORBIDDEN
            why = f"the work is on the branch {claim['branch']}, but GitHub refused to open a pull request for it: {e.message}"
            if no_access:
                why += ". The access it needs is the right to write pull requests"
            raise Refused(why, REASON.NEEDS_ACCESS if no_access else REASON.KEEPS_FAILING) from None
    return f"{repo}#{pr['number']}"


def _default(origin):
    """The target repo's default branch: the runner fetched it and points HEAD at it."""
    return out(origin, "symbolic-ref", "--short", "HEAD")


def _branch_has_work(origin, default, branch):
    """Did GitHub have the branch, with commits of its own (an earlier session's)?"""
    ref = f"refs/heads/{branch}"
    if git(origin, "rev-parse", "--verify", "-q", ref, check=False).returncode != 0:
        return False
    return out(origin, "rev-list", "--count", f"refs/heads/{default}..{ref}") != "0"


def _checked(item, claim, workdir, ref, texts=()):
    """The commit of `ref`, once nothing in it (or in `texts`) is refused. A researcher may change its own findings only."""
    origin = workdir / "origin.git"
    tip, default = out(origin, "rev-parse", ref), f"refs/heads/{_default(origin)}"

    def read(*args, input=None):
        return git(origin, *args, input=input).stdout

    try:
        base = out(origin, "merge-base", default, tip)
        bad = denypaths.problems(read, base, tip, DENIED)
        if claim["session"]["role"] == _research.ROLE:
            bad += _research.problems(read, base, tip, key(item)[1])
        public = out(origin, "for-each-ref", "--format=%(objectname)", "refs/heads").split()
        found = scan.findings(read, tip, public, extra=texts)
    except (denypaths.DenyError, scan.ScanError) as e:
        raise Refused(f"the work was not published, because it cannot be read: {e}") from None
    if bad:
        files = {}
        for path, why in bad:
            files.setdefault(why, []).append(f"{path!a}")
        files = "; ".join(f"{', '.join(paths)} ({why})" for why, paths in files.items())
        raise Refused(
            "the work was not published and will not be used, because it touches files that are off limits to the factory: "
            f"{files}. Say in a comment on this ticket how to do the work without changing those files"
        )
    if found:
        what = (
            "the work was not published and will not be used, because it holds something that must not become public. "
            "If that is a real password or token, switch it off where it was made, and make a new one. Then say in a comment on this ticket what to leave out. "
        )
        raise Refused(f"{what}Found ({len(found)}): {'; '.join(found)}"[:700])
    return tip


def _push(ctx, repo, claim, workdir, tip):
    """Push without force. The same commit again is fine; a branch that moved meanwhile is refused by git."""
    url = remote(ctx.core, repo)
    r = git(workdir / "origin.git", "push", "--porcelain", "--no-verify", url, f"{tip}:refs/heads/{claim['branch']}",
            url=url, token=ctx.core.token(), check=False)  # fmt: skip
    if r.returncode == 0:
        return
    said = (r.stdout + r.stderr).decode("utf-8", "replace")
    needs = f". The access it needs is the right to write to {repo}, its workflow files too"
    refused = re.search(r"^!.*\[(?:remote )?rejected\].*", said, re.MULTILINE)
    if refused:
        access = "permission" in refused[0] or "refusing to allow" in refused[0]
        why = f"GitHub did not take the work: {refused[0].strip()}"[:300]
        raise Refused(why + needs if access else why, REASON.NEEDS_ACCESS if access else REASON.KEEPS_FAILING)
    if NO_ACCESS.search(said):
        raise Refused(f"GitHub did not take the work: {said.strip()[-300:]}{needs}", REASON.NEEDS_ACCESS)
    kind = ConnectionError if NO_NETWORK.search(said) else RuntimeError
    raise kind(f"the push failed, the next tick tries again: {said.strip()[-300:]}")
