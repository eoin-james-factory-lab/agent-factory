"""The site: one GitHub org, its config in `<org>/factory-site` at factory/config.yaml, and the sign-in that config describes.

GitHub holds the truth. `<home>/v1/config/<org>.yaml` is only a copy of the last good config: the loop needs the
sign-in settings before it can read the config that holds them, and a restarted loop can tell that the config changed.
The copy is also what makes this Mac have a site for the org: the sign-in settings name a secret and the address it goes
to, so without a copy nothing signs in there. `factory install` makes it.
"""

import base64
import hashlib
import os
import re
import subprocess
from pathlib import Path

from control import config, events, ontology
from github.core import Core, GHError

SITE_REPO = ontology.parse((ontology.DIR / "fields.yaml").read_text(encoding="utf-8"))["site-repo"]["name"]
CONFIG_PATH = "factory/config.yaml"
_ORG = re.compile(r"[A-Za-z0-9](?:[A-Za-z0-9-]*[A-Za-z0-9])?")
_PAUSED = re.compile(r"^(paused:[ \t]+)(true|false)\b", re.MULTILINE)
_CONFLICT = 409  # lint: ok the HTTP status for "the file changed since you read it"


class SiteError(Exception):
    pass


def home():
    """$AGENT_FACTORY_HOME/v1 (default ~/.agent-factory/v1)."""
    return Path(os.environ.get("AGENT_FACTORY_HOME") or Path.home() / ".agent-factory") / "v1"


def org_from(name=None):
    """The org named on the command line, or the only one this Mac has a config copy for."""
    names = [name] if name else sorted(p.stem for p in (home() / "config").glob("*.yaml"))
    if len(names) != 1:
        raise SiteError(f"name one org (known on this Mac: {', '.join(names) or 'none'})")
    if not _ORG.fullmatch(names[0]):
        raise SiteError(f"{names[0]!r} is not a GitHub org name")
    return names[0]


def gh_read(org):
    """The config text, read with the `gh` login (only when the local copy is not usable)."""
    path = f"repos/{org}/{SITE_REPO}/contents/{CONFIG_PATH}"
    cmd = ["gh", "api", path, "-H", "Accept: application/vnd.github.raw+json"]
    try:
        r = subprocess.run(cmd, check=False, capture_output=True, text=True, timeout=60)  # lint: ok a hung gh
    except (OSError, subprocess.SubprocessError) as e:
        raise SiteError(f"could not run gh to read {path}: {type(e).__name__}") from e
    if r.returncode != 0:
        raise SiteError(f"gh could not read {path}: {r.stderr.strip()}")
    return r.stdout


class Site:
    def __init__(self, org, make_core=Core, seed=gh_read, events_file=None):
        self.org, self.make_core, self.seed, self.events_file = org, make_core, seed, events_file
        self.copy = home() / "config" / f"{org}.yaml"
        self.url = f"/repos/{org}/{SITE_REPO}/contents/{CONFIG_PATH}"
        self._settings = self._core = None

    def last_good(self):
        """The config from the local copy, made again from a `gh` read when it is not valid or without a usable sign-in."""
        if not _ORG.fullmatch(self.org) or not self.copy.is_file():
            raise SiteError(f"this Mac has no site for {self.org}. To set one up, as an owner of the org: factory install {self.org}")
        try:
            cfg = self._load()
            self._sign_in(cfg)
            return cfg
        except config.ConfigError:
            return self.reseed()

    def reseed(self):
        """Make the local copy again with the `gh` login (also the way out when the copy's sign-in no longer works)."""
        return self.keep(self.seed(self.org))

    def keep(self, text):
        """Make `text` the local copy."""
        config.parse(text, self.url)  # a config that does not validate never replaces the last good copy
        self.copy.parent.mkdir(parents=True, exist_ok=True)
        old = self.copy.read_text(encoding="utf-8") if self.copy.is_file() else None
        if text != old:
            if old is not None:
                # before the copy: a kill in between repeats this event at the next start, the other way round loses it
                was, now = (hashlib.sha256(t.encode("utf-8")).hexdigest()[:12] for t in (old, text))
                why = f"content of {CONFIG_PATH} changed"
                events.write(f"site.config.{now}", "code", config.EVENT_WHAT, was, now, why, file=self.events_file)
            tmp = self.copy.with_suffix(".tmp")
            tmp.write_text(text, encoding="utf-8")
            tmp.replace(self.copy)
        return self._load()

    def _load(self):
        return config.load(self.copy, events_file=os.devnull)  # keep has written the event

    def _sign_in(self, cfg):
        settings = {**cfg["github"], **{k: cfg[k] for k in ("identity", "app_id", "installation_id")}}
        if settings["identity"] == "app" and None in (settings["app_id"], settings["installation_id"]):
            raise config.ConfigError("identity app needs app_id and installation_id")
        return settings

    def core(self, cfg=None):
        """The GitHub client signed in as `cfg` says; the same one (and its token) while the settings stay the same."""
        settings = self._sign_in(cfg or self.last_good())
        if settings != self._settings:
            self._core, self._settings = self.make_core(settings), settings
        return self._core

    def fetch(self):
        """(config text, blob sha) as they are on GitHub now. Changes nothing here."""
        got = self.core().rest("GET", self.url)
        return base64.b64decode(got["content"]).decode("utf-8"), got["sha"]

    def read(self):
        """The loop's read: the config on GitHub now, kept as the last good copy. A change writes one config-changed event."""
        old = self.last_good()  # what this Mac knew before, so a change made while the loop was down is seen too
        text = self.fetch()[0]
        settings = self._sign_in(config.parse(text, self.url))
        if settings != self._sign_in(old):
            # a new sign-in must work once before it is kept, or the loop could never read the commit that repairs it
            self.make_core(settings).rest("GET", self.url)
        return self.keep(text)

    def set_paused(self, value):
        """Commit `paused: <value>` to the config on GitHub. False when it already says so."""
        want = str(value).lower()
        again = True
        while True:
            text, sha = self.fetch()
            found = _PAUSED.search(text)
            if not found:
                raise SiteError(f"{self.org}/{SITE_REPO}/{CONFIG_PATH} has no `paused: true|false` line")
            if found[2] == want:
                return False
            new = _PAUSED.sub(rf"\g<1>{want}", text, count=1)
            body = {
                "message": f"factory {'pause' if value else 'start'}",
                "content": base64.b64encode(new.encode("utf-8")).decode("ascii"),
                "sha": sha,
            }
            try:
                self.core().rest("PUT", self.url, body)
                return True
            except GHError as e:
                if e.status != _CONFLICT or not again:
                    raise
                again = False  # someone committed in between: read the new file and try once more
