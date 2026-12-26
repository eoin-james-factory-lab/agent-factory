"""Merge stage. Merging: code rebases the PR when it is behind its base, squash-merges it and closes the ticket. Your merge: a human
merges the PR and code closes the ticket; until then code says on the ticket, once per commit, that the PR holds one no checker passed.
Each tick: a split parent, which is never built, closes when its children are done.

A rebase makes a new commit, so its checks run again: the item stays in Merging, and the merge happens at the tick that finds the branch
up to date and its last commit green. What decides who merges is asked again right before the merge, since the PR, the config or the
required checks may have changed after CI: a PR that is a human's by now goes to Your merge. The ticket is read again too: a person who
closes it stops the work, so its PR is not merged, and control/stages/moves.py makes the card Dropped at the next tick.

Only what a checker passed is merged: a branch that holds anything else goes back to Checking (`_pr.unchecked`), and the squash-merge
names the commit that was looked at, so GitHub refuses it when another one arrived since."""

from http import HTTPStatus

from control.contracts import STATE, end, own_comments, send_back, split_is_done
from control.status import STATUS
from delivery.stages import _pr
from github import changes, issues, pulls
from github.core import GHError

handles = [STATE.MERGING, STATE.YOUR_MERGE]


def run(ctx, item):
    repo, pr = _pr.of(ctx, item)
    yours = ctx.gh.get_fields(item)[STATUS] == STATE.YOUR_MERGE
    if pr["merged"]:  # by the human, or by code that was killed before it could close the ticket
        if yours:  # a commit may have been pushed and merged since the last tick
            _say_unchecked(ctx, item, repo, pr)
        _done(ctx, item, pr, "a human merged" if yours else "merged")
    elif yours:
        if pr["state"] == "open":
            _say_unchecked(ctx, item, repo, pr)
    elif pr["state"] != "open":
        _pr.block_closed(ctx, item, pr)
    else:
        _merge(ctx, item, repo, pr)


def _say_unchecked(ctx, item, repo, pr):
    """The card is not moved: the commit may have been pushed on purpose, and the merge is the person's."""
    if why := _pr.unchecked(ctx, item, repo, pr, merges=True):
        head = pr["head"]["sha"]
        mark = f'<!-- factory:unchecked-merge {{"commit": "{head}"}} -->'
        if not any(c["body"].startswith(mark) for c in own_comments(ctx, item)):
            unknown = why == _pr.NO_RECORD
            what = f"No record says that commit {head[:10]} was checked" if unknown else f"Commit {head[:10]} was not checked"
            then = "It is merged now: look at what changed" if pr["merged"] else "Look at what changed before you merge"
            text = f"**{what}.** {why}. {then}: {pr['html_url']}"
            issues.comment(ctx.core, *ctx.issue(item), f"{mark}\n{text}")


def _merge(ctx, item, repo, pr):
    if why := _pr.unchecked(ctx, item, repo, pr):  # before a rebase too, which would carry a new commit along
        _pr.check_again(ctx, item, pr, why)
        return
    if changes.behind(ctx.core, repo, pr["base"]["ref"], pr["head"]["sha"]):
        _rebase(ctx, item, repo, pr)
        return
    names = _pr.required(ctx, repo, pr)
    state, reasons = _pr.ci(ctx, repo, pr, names)
    if state == "failure":
        send_back(ctx, item, "ci", reasons)  # lint: ok who sent it back, not the timer
    elif state == "pending":
        return
    elif why := _pr.human_only(ctx, repo, pr, names):
        ctx.move(item, STATE.YOUR_MERGE, f"code may not merge it any more; {why}")
    elif issues.get(ctx.core, *ctx.issue(item))["state"] == "open":
        pulls.squash_merge(ctx.core, repo, pr["number"], *_pr.merge_message(ctx, item, pr), sha=pr["head"]["sha"])
        _done(ctx, item, pr, "squash-merged")


def _rebase(ctx, item, repo, pr):
    try:
        pulls.rebase_update(ctx.core, repo, pr["number"])
    except GHError as e:
        if "conflict" not in e.message.lower() and pr.get("mergeable") is not False:
            raise
        send_back(ctx, item, "merge", [_pr.conflict(pr)])


def _close(ctx, item):
    """The PR's "Closes" line makes GitHub close the ticket too. When both come at the same moment ours is refused (seen live)."""
    try:
        issues.close(ctx.core, *ctx.issue(item), "completed")
    except GHError as e:
        if e.status != HTTPStatus.UNPROCESSABLE_ENTITY or issues.get(ctx.core, *ctx.issue(item))["state"] != "closed":
            raise


def _done(ctx, item, pr, how):
    _close(ctx, item)
    end(ctx, item, "done", STATE.DONE, f"{how} {pr['html_url']}")


# ---- split parents ----


def on_tick(ctx):
    """A split parent closes as Done when every child is. A child closed any other way, or deleted, leaves it in Ready, for the owner."""
    failed = []
    for card in list(ctx.board()):
        if card.status != STATE.READY or card.human_moved:
            continue
        try:
            if split_is_done(ctx, card.name):
                issues.close(ctx.core, *ctx.issue(card.name), "completed")
                ctx.move(card.name, STATE.DONE, "all its children are done")
        except Exception as e:  # noqa: BLE001 one bad card must not stop the others
            e.add_note(card.name)
            failed.append(e)
    if failed:
        raise ExceptionGroup("split parents", failed)
