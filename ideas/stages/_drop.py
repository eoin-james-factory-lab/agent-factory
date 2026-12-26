"""One walk through the drop folder for one kind of drop file. dropfolder.py files `ideas`, rethink.py applies `rethink`.

A file that can never be used goes to `drop/bad/` with an event, one that was used to `drop/done/`. Any other failure leaves it
where it is, and the next tick tries again.
"""

from control.contracts import ContractError
from ideas import filing


class Refused(Exception):
    """This file can never be used. Raise it before anything of the file is written."""


def take(ctx, kind, use, last_first=False):
    """Call `use(ctx, path, data)` for each waiting file of this kind, with its checked contents, in the order of their names."""
    folder, failed = ctx.home / "drop", []
    for path in sorted(folder.glob("*.json"), reverse=last_first):
        if path.name.startswith("."):
            continue
        try:
            _take(ctx, folder, path, kind, use)
        except Exception as e:  # noqa: BLE001 one file must not stop the others
            e.add_note(path.name)
            failed.append(e)
    if failed:
        said = "; ".join(f"{e.__notes__[-1]}: {type(e).__name__}: {e}" for e in failed)
        raise RuntimeError(f"not filed yet, next tick tries again: {said}") from ExceptionGroup("files", failed)


def _take(ctx, folder, path, kind, use):
    try:
        data = _read(ctx, folder, path, kind)
        if data is None:
            return
        use(ctx, path, data)
    except Refused as e:
        ctx.event(f"site.drop.{path.name}", "drop-file-refused", f"moved to drop/bad: {e}")  # first: a kill here repeats it, never loses it
        _archive(path, folder / "bad")
        return
    _archive(path, folder / "done")


def _read(ctx, folder, path, kind):
    if (folder / "done" / path.name).exists():
        raise Refused("a file of this name was filed before; give it a new name")
    try:
        return filing.read_drop(ctx, path, kind)
    except ContractError as e:
        raise Refused(str(e)) from e


def _archive(path, to):
    """Move the file into a folder without replacing one that is there."""
    to.mkdir(exist_ok=True)
    target, n = to / path.name, 0
    while target.exists():
        n += 1
        target = to / f"{path.stem}-{n}.json"
    path.rename(target)
