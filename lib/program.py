"""Which program this is: its files, its version and its identity. Standard library only.

In a git checkout the identity is the commit. An installed plugin has no git, or lies inside somebody else's repository: there it is
the sha256 of the program's files, so the same files have the same identity everywhere. The service's copies carry it in their name.
"""

import hashlib
import json
import os
import re
import shutil
import stat
import subprocess
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
# Only these are the program. What Claude Code, macOS or a tool puts beside them, under any name, is not.
PARTS = (
    ".claude-plugin", ".github", ".gitignore", "CHANGELOG.md", "CLAUDE.md", "LICENSE", "README.md", "agents", "bin", "bot", "changes", "control",
    "core", "delivery", "docs", "github", "ideas", "lib", "pyproject.toml", "reports", "setup", "skills", "templates", "tests", "tools", "uv.lock",
)  # fmt: skip
COPY = re.compile(r"agent-factory-([0-9a-f]{12})")  # a folder that code_of in control/service.py made, in a folder `service`
GIT_PLACE = ("GIT_DIR", "GIT_WORK_TREE", "GIT_COMMON_DIR")  # they would point git at another repository


class ProgramError(OSError):
    """The program's files or its identity cannot be read, in one line. An OSError, so that commands show it as they show those."""


def git(root, *args):
    env = {k: v for k, v in os.environ.items() if k not in GIT_PLACE}
    r = subprocess.run(["git", "-C", str(root), *args], check=False, capture_output=True, env=env)
    if r.returncode != 0:
        raise ProgramError(f"git {args[0]} in {root}: {r.stderr.decode('utf-8', 'replace').strip()}")
    return r.stdout


def is_checkout(root):
    """Is `root` the top level of a git repository? A repository further up is not the program's."""
    if not (root / ".git").exists():
        return False
    return os.path.samefile(os.fsdecode(git(root, "rev-parse", "--show-toplevel").removesuffix(b"\n")), root)


def _walk(root, rel):
    path = root / rel
    mode = path.lstat().st_mode
    if stat.S_ISDIR(mode):
        for name in sorted(os.listdir(path)):
            if not (name.startswith(".") or name == "__pycache__" or name.endswith(".pyc")):
                yield from _walk(root, f"{rel}/{name}")
    elif stat.S_ISREG(mode):
        yield rel
    else:
        raise ProgramError(f"{path} is a link or not a plain file")


def files(root):
    """The program's files, as paths relative to `root`, always in the same order."""
    return [rel for part in PARTS if os.path.lexists(root / part) for rel in _walk(root, part)]


def content(root):
    """sha256 (hex) over the path, the exec bit and the bytes of each of the program's files."""
    rows = [
        (rel, bool((root / rel).stat().st_mode & stat.S_IXUSR), hashlib.sha256((root / rel).read_bytes()).hexdigest())
        for rel in files(root)
    ]
    return hashlib.sha256(json.dumps(rows).encode()).hexdigest()


def copy(root, to):
    """The program's files, and nothing else, into the new folder `to`: 0755 for a program, 0644 for any other file, whatever the
    source's modes are, so that nobody but the owner can write to the copy."""
    for rel in files(root):
        (to / rel).parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(root / rel, to / rel)
        (to / rel).chmod(0o755 if (root / rel).stat().st_mode & stat.S_IXUSR else 0o644)


def identity(root):
    """The commit of a checkout, what the name of a copy of the service says, else the hash of the files."""
    if is_checkout(root):
        return git(root, "rev-parse", "HEAD").decode().strip()
    if root.parent.name == "service" and (m := COPY.fullmatch(root.name)):
        return m[1]
    return content(root)


def version(root):
    file = root / ".claude-plugin" / "plugin.json"
    try:
        return json.loads(file.read_text(encoding="utf-8"))["version"]
    except (ValueError, KeyError) as e:
        raise ProgramError(f"{file} has no version") from e
