# lib/: shared helpers

Small modules used by more than one part of the program: by the six folders of the factory (`control/`, `delivery/` and the rest), the bot and the commands in `bin/`. Nothing here is a part of its own.

| File | What it does |
|---|---|
| `area.py` | Where the state of a repository's working folder on this Mac is kept |
| `claude_result.py` | Reads what a Claude session printed |
| `denypaths.py` | Finds the changed files that match a list of paths a session may not change |
| `egress.py` | The one way to the network while a repository's packages are installed |
| `items.py` | Safe removal of a folder that a session wrote in |
| `lock.py` | A file lock, so that one process at a time works on a thing |
| `network.py` | Tells a failed connection from a fault of the program |
| `notify.py` | Discord messages |
| `plugincopy.py` | The check of the pinned plugin copy, with the agents' instructions, that a session loads |
| `prepare.py` | Installs a repository's packages before a session |
| `program.py` | Which files the program has, its version and its identity, with git or without |
| `sandbox.py` | Runs a command inside the macOS sandbox |
| `scan.py` | Checks what would become public before anything is pushed |
| `wall.py` | What a session may read and write: its settings and environment, and which `claude` runs |
