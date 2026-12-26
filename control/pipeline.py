"""The pipeline: finds the stages and runs one tick of them. A stage is one module in the `stages` folder of any of
the six folders (control.FOLDERS). Files starting with `_` are not stages. Adding a file adds a stage.

A stage module has any of these (docs/pipeline.md says which module has which):
  handles = [Status, ...] and run(ctx, item)   called each tick for each item in those states. One module per state.
  on_start(ctx)                                once, before the first tick
  on_tick(ctx)                                 every tick, before any `run`: work that belongs to no state
  on_event(ctx, event)                         once per event about an item in the event log, after the `run` calls
  when_paused = True                           its hooks also run while the factory is paused
`ctx` is a `Ctx` (control/contracts.py), `item` a full name (factory-site.ticket.7). No call may wait: start a session, return, and look again next
tick (delivery/runner.py). A call that raises is reported and the rest of the tick goes on; the next tick tries again.
"""

import importlib.util
import sys
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path

from control import FOLDERS, events, ontology
from control.contracts import WORKER, about_item, read_events, settle

ROOT = Path(__file__).resolve().parent.parent
HOOKS = ("on_start", "on_tick", "on_event")
# Hooks run in this order, then any other module by name:
#   readiness  the levels the merge stages act on
#   moves      a human's move is accepted or undone before anything acts on the Status it left
#   timeouts   the 4 h Building budget (-> Blocked) is checked before claim, whose expired lease would send the item to Ready
#   claim      heartbeat, then lease expiry
#   merge      closes a split parent whose children are done
#   shaping    claims waiting Ideas
HOOK_ORDER = ("readiness", "moves", "timeouts", "claim", "merge", "shaping")  # lint: ok module names
BOARD = "the board"


@dataclass
class Report:
    """What one tick did."""

    called: list = field(default_factory=list)  # (stage name, item), in order
    failed: list = field(default_factory=list)  # (what was called, the exception)
    beat: Callable = lambda: None

    def attempt(self, what, fn, *args):
        """True when it worked. One bad item or hook must not stop the others."""
        self.beat()
        try:
            fn(*args)
            return True
        except Exception as e:  # noqa: BLE001
            self.failed.append((what, e))
            return False


def discover(stage_dir=None):
    """{stage name: module}; every `handles` name is checked against the ontology."""
    onto = ontology.default()
    found, owner = {}, {}
    files = Path(stage_dir).glob("*.py") if stage_dir else (f for d in FOLDERS for f in (ROOT / d / "stages").glob("*.py"))
    for f in sorted(files, key=lambda f: f.name):
        if f.name.startswith("_"):
            continue
        spec = importlib.util.spec_from_file_location(f"factory_stage_{f.stem}", f)
        mod = importlib.util.module_from_spec(spec)
        sys.modules[spec.name] = mod  # so a @dataclass in the file works
        spec.loader.exec_module(mod)
        handles = getattr(mod, "handles", [])
        if handles and not hasattr(mod, "run"):
            raise ontology.OntologyError(f"{f}: a stage module with `handles` needs `run`")
        if not handles and not any(hasattr(mod, h) for h in HOOKS):
            raise ontology.OntologyError(f"{f}: a stage module needs `handles` and `run`, or a hook ({', '.join(HOOKS)})")
        for state in handles:
            onto.state(state)
            if state in owner:
                raise ontology.OntologyError(f"state {state} is handled by both {owner[state]} and {f.stem}")
            owner[state] = f.stem
        found[f.stem] = mod
    return found


def hooks(stages, hook, paused=False):
    """[(stage name, function)] of the modules that have this hook, in the order they run."""
    rank = {name: i for i, name in enumerate(HOOK_ORDER)}
    names = sorted(stages, key=lambda n: (rank.get(n, len(rank)), n))
    return [
        (n, getattr(stages[n], hook))
        for n in names
        if hasattr(stages[n], hook) and (not paused or getattr(stages[n], "when_paused", False))
    ]


def dispatch(ctx, stages, report=None):
    """Call the owning stage's run(ctx, item) for each card on the board. A card whose Status a human set and control/stages/moves.py
    has not settled is left alone: a drag to Merging must never merge."""
    report = report or Report()
    owner = {state: (name, mod) for name, mod in stages.items() for state in getattr(mod, "handles", [])}
    for card in list(ctx.board()):
        if card.status not in owner or card.human_moved:
            continue
        name, mod = owner[card.status]
        report.called.append((name, card.name))
        report.attempt(f"{name}.run {card.name} ({card.status})", mod.run, ctx, card.name)
    return report


def _cursor(name):
    return events.path().with_name(f"{events.path().stem}.{name}.cursor")


def _save(cursor, at):
    cursor.parent.mkdir(parents=True, exist_ok=True)
    tmp = cursor.with_suffix(".tmp")
    tmp.write_text(str(at))
    tmp.replace(cursor)  # whole or not at all: an empty cursor would send every old alert again


def _deliver(ctx, name, fn, report):
    """Give a module the events it has not had yet. Its place in the log is a file beside the log (both are local, and are lost
    together). It moves on after each event that worked: a call that raises gets the same event next tick, so none is lost."""
    cursor = _cursor(name)
    if not cursor.exists():  # a module's first tick: old events are not news
        _save(cursor, read_events(events.path())[1])
        return
    at, end = int(cursor.read_text()), 0
    while True:
        batch, end = read_events(events.path(), at, limit=1)
        if batch and about_item(batch[0]) and not report.attempt(f"{name}.on_event {batch[0]['item']}", fn, ctx, batch[0]):
            return
        if end == at:
            return
        at = end
        _save(cursor, at)


def start(ctx, stages):
    """Before the first tick: every on_start hook. A module new to the event log starts at its end."""
    report = Report(beat=ctx.beat)
    for name, fn in hooks(stages, "on_start"):
        report.attempt(f"{name}.on_start", fn, ctx)
    for name, fn in hooks(stages, "on_event"):
        if not _cursor(name).exists():
            _deliver(ctx, name, fn, report)
    return report


def tick(ctx, stages):
    """One pass: endings a kill cut short, the on_tick hooks, a fresh look at the board, one `run` per item, then the events. While the config says
    `paused`, only hooks of modules with `when_paused`: running sessions keep their lease, nothing new starts.
    A board that cannot be read is in `failed` under the name BOARD."""
    report, paused = Report(beat=ctx.beat), ctx.cfg["paused"]
    readable = not paused and report.attempt(BOARD, ctx.board)
    if readable:
        for card in list(ctx.board()):
            if card.fields.get(WORKER) and not card.human_moved:
                report.attempt(f"settle {card.name}", settle, ctx, card.name)
        ctx.forget_board()
    for name, fn in hooks(stages, "on_tick", paused):
        report.attempt(f"{name}.on_tick", fn, ctx)
        ctx.forget_board()  # a hook may move items
    if readable and report.attempt(BOARD, ctx.board):
        dispatch(ctx, stages, report)
    for name, fn in hooks(stages, "on_event", paused):
        _deliver(ctx, name, fn, report)
    return report
