"""The Discord messages: the loop's HTTP call to Discord, the bot's home folder, and the channels of a site. Standard library only.

discord_call() is the loop's only HTTP call to Discord; the connection on which button presses arrive is in bot/gateway.py.
SiteChannels finds or makes a site's channels and posts to them. A failure is raised with a code or a class name only, never with
the token or the address. The settings (bot.json) are read by bot/core.py.
"""

import contextlib
import hashlib
import json
import os
import re
import threading
import urllib.error
import urllib.request
from pathlib import Path

from lib import network

BOT_API = "https://discord.com/api/v10"
TEXT_CHANNEL, CATEGORY = 0, 4  # Discord's channel types
NO_ACCESS = "code 50001"  # Discord: the bot cannot see that channel
CHANNELS = ("needs_you", "daily", "controls")  # a site's kinds of messages, as its config's `discord` names them
TIMEOUT = 5


def home():
    return Path(os.environ.get("AGENT_FACTORY_HOME") or Path.home() / ".agent-factory")


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *args, **kwargs):
        return None  # a redirect is a failure, never a second host


def discord_call(method, url, payload, timeout=TIMEOUT, token=None):
    """One HTTP call to Discord's API, signed in as the bot with `token`. A JSON body (None: no body), no redirects.
    Returns the response body (bytes). Raises OSError("discord push failed: <HTTP code, and Discord's, or error class>") on anything but 2xx,
    as a ConnectionError when Discord or the network is down; neither the URL nor the token is in the error."""
    body = None if payload is None else json.dumps(payload).encode("utf-8")
    headers = {"Content-Type": "application/json", "User-Agent": "agent-factory"}
    if token:
        headers |= {"Authorization": f"Bot {token}", "User-Agent": "DiscordBot (agent-factory, 1.0)"}
    req = urllib.request.Request(url, data=body, method=method, headers=headers)
    data, kind = b"", OSError
    try:
        with urllib.request.build_opener(_NoRedirect).open(req, timeout=timeout) as r:
            why = None if 200 <= r.status < 300 else f"HTTP {r.status}"
            data = r.read(1_000_000) if not why else b""
    except urllib.error.HTTPError as e:
        why, kind = f"HTTP {e.code}", ConnectionError if e.code >= 500 or e.code == 429 else OSError
        with contextlib.suppress(OSError, ValueError, KeyError, TypeError):
            why += f", code {int(json.loads(e.read(1_000_000))['code'])}"  # Discord's own number for the reason
    except Exception as e:  # noqa: BLE001  the text of a URL error could hold the URL: keep only the class
        why, kind = type(e).__name__, ConnectionError if network.down(e) else OSError
    if why:
        raise kind(f"discord push failed: {why}") from None
    return data


def bot_home():
    """The Discord bot's home, with bot.json: FACTORY_BOT_HOME, else <factory home>/bot."""
    return Path(os.environ.get("FACTORY_BOT_HOME") or home() / "bot")


def bot_ready():
    """True when a bot has been set up (bot.json exists; it is never read here)."""
    return (bot_home() / "bot.json").is_file()


def bot_channel_name(org):
    """The one channel of a site whose config names none: its org's name, lowercase, letters, digits and dashes."""
    return re.sub(r"[^a-z0-9]+", "-", Path(org).name.lower()).strip("-")[:100] or "area"


def _plain(name):
    return re.sub(r"[-_\s]+", "", name).lower()


class SiteChannels:
    """The channels of one site on the bot's Discord server, reached over HTTPS with the bot's token (bot/core.py load_config): no bot
    process has to run. `names` is the site config's `discord`: a category with one channel per kind of message (CHANNELS). Without it one
    channel, named after the org, gets them all. A channel is found by its name, whatever the case and dashes, and made when there is
    none. An old one is only ever moved. Make a new object for each tick: it asks Discord for the channels once."""

    _changing = threading.Lock()  # or two threads could both find a channel missing and make it

    def __init__(self, token, guild, org, names):
        self.token, self.guild, self.settings = token, guild, names or {}
        self.category = (names["category"] or org) if names else None
        self.names = {kind: names[kind] if names else bot_channel_name(org) for kind in CHANNELS}
        self._have = None  # the server's channels
        self.lacks = None  # what the bot was not allowed to do, and the permission it needs for that

    def _call(self, method, path, payload=None):
        return json.loads(discord_call(method, f"{BOT_API}{path}", payload, token=self.token))

    def _find(self, have, kind, name, category=None):
        """`category` None: anywhere. Else in it, or in none at all: a person dragged it out, and a second one would only confuse."""
        named = [c for c in have if c["type"] == kind and _plain(c["name"]) == _plain(name)]
        inside = [c for c in named if category in (None, c.get("parent_id"))]
        return next(iter(inside or [c for c in named if not c.get("parent_id")]), None)

    def _found_or_made(self, have, kind, name, category=None):
        found = self._find(have, kind, name, category)
        if not found:
            found = self._call("POST", f"/guilds/{self.guild}/channels", {"name": name, "type": kind, "parent_id": category})
            have.append(found)
            if kind == CATEGORY and name == self.category:  # to the top of the list, once: from then on people may arrange it
                rest = sorted(
                    (c for c in have if c["type"] == CATEGORY and c is not found), key=lambda c: (c.get("position", 0), int(c["id"]))
                )
                order = [{"id": c["id"], "position": i} for i, c in enumerate([found, *rest])]
                with contextlib.suppress(OSError):  # only its place in the list: no message waits for that, or goes elsewhere
                    discord_call("PATCH", f"{BOT_API}/guilds/{self.guild}/channels", order, token=self.token)
        return found["id"]

    def _refused(self, e, what):
        """Go on when Discord does not let the bot do this; any other error is raised."""
        if "HTTP 403" not in str(e):
            raise e
        permission = "View Channels" if NO_ACCESS in str(e) else "Manage Channels"
        self.lacks = f"The bot may not {what}. Give its role the permission {permission} (Server settings, Roles)."

    def _places(self, have, kind):
        """The ids to post to, the best first: the channel for this kind of message, or any other when the bot may not make that one."""
        name, category = self.names[kind], None
        try:
            category = self.category and self._found_or_made(have, CATEGORY, self.category)
            return [self._found_or_made(have, TEXT_CHANNEL, name, category)]
        except OSError as e:
            if not any(c["type"] == TEXT_CHANNEL for c in have):
                raise
            self._refused(e, "make its channels")
        others = sorted(
            (c for c in have if c["type"] == TEXT_CHANNEL),
            key=lambda c: (_plain(c["name"]) != _plain(name), c.get("parent_id") != category, c.get("position", 0)),
        )
        return [c["id"] for c in others]

    def places(self, kind):
        with self._changing:
            return self._places(self._list(), kind)

    def _list(self):
        if self._have is None:
            self._have = self._call("GET", f"/guilds/{self.guild}/channels")  # Discord answers this 10 times in a short while, then 429
        return self._have

    def tidy(self):
        """Make the channels that are missing, and move the old ones that the settings name into the archive."""
        with self._changing:
            have = self._list()
            ours = [self._places(have, kind)[0] for kind in CHANNELS]
            names = [_plain(n) for n in self.settings.get("archive") or []]
            old = [c for c in have if c["type"] != CATEGORY and _plain(c["name"]) in names and c["id"] not in ours]
            for c in old:
                try:
                    archive = self._found_or_made(have, CATEGORY, self.settings["archive_category"])
                    if c.get("parent_id") != archive:
                        self._call("PATCH", f"/channels/{c['id']}", {"parent_id": archive})
                except OSError as e:
                    self._refused(e, f"move the channel {c['name']} into the archive")

    def send(self, kind, text, key, ping=None, components=None):
        """Post `text`, with buttons when `components` has them, and return the message. `key` names the message: Discord drops a second one with the same key within a few minutes, so a retry
        after a lost answer is not seen twice. `ping`: the id of the user to mention; nothing in the text can ping anyone."""
        message = {
            "content": f"<@{ping}> {text}" if ping else text,
            "allowed_mentions": {"users": [str(ping)]} if ping else {"parse": []},
            "nonce": hashlib.sha256(key.encode("utf-8")).hexdigest()[:24],
            "enforce_nonce": True,
            "components": components or [],
        }
        *others, last = self.places(kind)
        for place in others:
            try:
                return self._call("POST", f"/channels/{place}/messages", message)
            except OSError as e:
                if "HTTP 403" not in str(e):
                    raise
        return self._call("POST", f"/channels/{last}/messages", message)
