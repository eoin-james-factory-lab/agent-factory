"""The Discord buttons, against a fake Discord: its HTTP API and its gateway, a real websocket on localhost.
Run: `tests/run-all.sh --noclaude test_bot`."""

import base64
import contextlib
import hashlib
import json
import os
import re
import socket
import struct
import sys
import threading
import time
from datetime import datetime
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from socketserver import TCPServer
from types import SimpleNamespace

ROOT = Path(__file__).resolve().parent.parent.parent
sys.path.insert(0, str(ROOT))
os.environ.pop("FACTORY_BOT_HOME", None)  # never a real bot's home
from bot import gateway
from control import contracts, pipeline, service, site
from control.contracts import BLOCK_REASON, REASON, STATE
from github import issues
from github.core import outside
from lib import notify
from reports import buttons
from reports.stages import bot
from tests.factory import words
from tests.factory.stubs import ORG
from tests.factory.test_blocks import Site
from tests.factory.test_loop import Work

FOUND = pipeline.discover()
BOT, ALERTS, MOVES = ({name: FOUND[name]} for name in ("bot", "alerts", "moves"))
TOKEN, OWNER, GUILD = "not-a-real-token", 42, 7
PAUSED = "Paused. It stops within about 5 minutes. A Claude session that is running finishes, and its result waits until the next start."
gateway.FIRST_WAIT = 0.02


def until(check, what):
    end = time.monotonic() + 10
    while time.monotonic() < end:
        got = check()
        if got:
            return got
        time.sleep(0.01)
    raise AssertionError(f"never happened: {what}")


class Api(BaseHTTPRequestHandler):
    """The calls of Discord's HTTP API the bot makes."""

    def do_GET(self):
        d = self.server.discord
        if self.path == "/gateway/bot":
            return self._answer(200, {"url": d.url, "session_start_limit": {"remaining": d.starts_left}})
        d.listed += 1
        return self._answer(200, d.channels)

    def do_POST(self):
        d, body, parts = self.server.discord, self._body(), self.path.split("/")
        if parts[1] == "interactions":
            return self._answer(204 if d.acknowledge(parts[2], body) else 404, None)
        if parts[1] == "guilds":
            if "make" in d.may_not:
                return self._answer(403, {"code": 50013})
            d.made += 1
            d.channels.append({"id": str(100 + d.made), **body})
            return self._answer(201, d.channels[-1])
        if d.down:
            return self._answer(500, {})
        if parts[2] in d.may_not:
            return self._answer(403, {"code": 50001})
        if body["nonce"] not in [m["nonce"] for m in d.posts]:
            words.heard("discord", body["content"])
            d.posts.append({"id": str(500 + len(d.posts)), "channel_id": parts[2], **body})
        return self._answer(200, d.posts[-1])

    def do_PATCH(self):
        d, body, parts = self.server.discord, self._body(), self.path.split("/")
        if parts[1] == "guilds":  # the order of the channels
            if "order" in d.may_not:
                return self._answer(403, {"code": 50013})
            for c in d.channels:
                c |= next((b for b in body if b["id"] == c["id"]), {})
            return self._answer(204, None)
        if parts[1] == "webhooks":
            if d.down:
                return self._answer(500, {})
            words.heard("discord", body["content"])
            d.answers[parts[3].removeprefix("token-")] = body["content"]
            return self._answer(200, {})
        if len(parts) == 3:
            if d.may_not & {"move", parts[2]}:
                return self._answer(403, {"code": 50001 if parts[2] in d.may_not else 50013})
            next(c for c in d.channels if c["id"] == parts[2]).update(body)
            return self._answer(200, {})
        found = [m for m in d.posts if m["id"] == parts[4]]
        for m in found:
            m.update(body)
        return self._answer(200 if found else 404, {})

    def _body(self):
        return json.loads(self.rfile.read(int(self.headers["Content-Length"])))

    def _answer(self, code, data):
        self.send_response(code if self.headers["Authorization"] == f"Bot {TOKEN}" else 401)
        self.end_headers()
        if data is not None:
            self.wfile.write(json.dumps(data).encode())

    def log_message(self, *args):
        pass


class HttpServer(ThreadingHTTPServer):
    server_bind = TCPServer.server_bind  # HTTPServer's own also looks up this machine's name, which can take 5 s


class Discord:
    """One bot's session. It lasts when the connection is lost, and what happens then is sent after a resume (unless `forget`)."""

    def __init__(self):
        self.channels, self.posts, self.answers, self.replies, self.down, self.starts_left = [], [], {}, {}, False, 1000
        self.events, self.session, self.sessions, self.hellos, self.live, self.beats = [], None, 0, [], None, 0
        self.every, self.answers_beats, self.close_with, self.fresh, self.pongs = 60_000, True, None, set(), []
        self.lock = threading.Lock()
        self.made = self.listed = 0  # channels and categories made; times the list of them was asked for
        self.may_not = set()  # what Discord refuses: "make", "move" or "order" channels, or anything in the channel of this id
        self.slow = 0  # seconds before a new session is ready
        self.before_beat_answer = []  # called once, between a heartbeat and its answer
        self.api = HttpServer(("127.0.0.1", 0), Api)
        self.api.discord = self
        self.door = socket.create_server(("127.0.0.1", 0))
        self.url = f"ws://127.0.0.1:{self.door.getsockname()[1]}"
        threading.Thread(target=self.api.serve_forever, args=(0.02,), daemon=True).start()
        threading.Thread(target=self._accept, daemon=True).start()

    def close(self):
        self.api.shutdown()
        self.api.server_close()
        self.door.close()

    def _accept(self):
        with contextlib.suppress(OSError):
            while True:
                conn = self.door.accept()[0]
                threading.Thread(target=self._talk, args=(conn,), daemon=True).start()

    def _talk(self, conn):
        with contextlib.suppress(OSError, ValueError, struct.error), conn:
            f = conn.makefile("rb")
            path, head = f.readline().split()[1], {}
            while (line := f.readline().strip()) != b"":
                k, _, v = line.decode().partition(": ")
                head[k.lower()] = v
            assert path == b"/?v=10&encoding=json", path
            accept = base64.b64encode(hashlib.sha1((head["sec-websocket-key"] + gateway.MAGIC).encode()).digest()).decode()
            hello = self.frame({"op": 10, "d": {"heartbeat_interval": self.every}})
            shake = f"HTTP/1.1 101 Switching Protocols\r\nUpgrade: websocket\r\nSec-WebSocket-Accept: {accept}\r\n\r\n"
            conn.sendall(shake.encode() + hello)  # in one piece: the hello comes right behind the handshake
            while True:
                self._heard(conn, self.read(f))
        with self.lock:
            if self.live is conn:
                self.live = None

    def _heard(self, conn, message):
        if isinstance(message, bytes):
            self.pongs.append(message)
            return
        op, d = message["op"], message["d"]
        if op == 1:
            self.beats += 1
            if self.live and self.before_beat_answer:
                self.before_beat_answer.pop()()
            if self.answers_beats:
                conn.sendall(self.frame({"op": 11}))
            return
        assert d["token"] == TOKEN
        self.hellos.append("identify" if op == 2 else "resume")
        if self.close_with:
            conn.sendall(bytes([0x88, 2]) + struct.pack(">H", self.close_with))
            self.close_with = None
        elif op == 2:
            assert d["intents"] == 0
            threading.Timer(self.slow, self._start, (conn,)).start() if self.slow else self._start(conn)
        elif d["session_id"] != self.session:
            conn.sendall(self.frame({"op": 9, "d": False}))
        else:
            for e in self.events[d["seq"] :]:
                conn.sendall(self.frame(e))
            self.live = conn
            self.happens("RESUMED", {})

    def _start(self, conn):
        with self.lock:
            if conn.fileno() < 0:
                return  # the client left before its session was ready
            self.sessions += 1
            self.session, self.events, self.live = f"s{self.sessions}", [], conn
        self.happens("READY", {"session_id": self.session, "resume_gateway_url": self.url})

    def happens(self, kind, data):
        self.events.append({"op": 0, "t": kind, "s": len(self.events) + 1, "d": data})
        if self.live:
            self.live.sendall(self.frame(self.events[-1]))

    @staticmethod
    def frame(message, op=1, last=True):
        data = message if isinstance(message, bytes) else json.dumps(message).encode()
        n = len(data)
        size = bytes([n]) if n < 126 else bytes([126]) + struct.pack(">H", n) if n < 1 << 16 else bytes([127]) + struct.pack(">Q", n)
        return bytes([(0x80 if last else 0) | op]) + size + data

    @staticmethod
    def read(f):
        a, b = f.read(2)
        assert a in (0x81, 0x8A) and b & 0x80, "the client sends whole, masked frames: text or a pong"
        n = b & 0x7F
        if n == 126:
            n = struct.unpack(">H", f.read(2))[0]
        mask = f.read(4)
        data = bytes(x ^ mask[i % 4] for i, x in enumerate(f.read(n)))
        return data if a == 0x8A else json.loads(data)

    def press(self, custom_id, user=OWNER, guild=GUILD, ago=0):
        """The user presses a button. Returns the press's id. Like Discord, an answer is taken only while the press is fresh."""
        made = int((time.time() - ago) * 1000) - 1420070400000
        press_id = str((made << 22) + len(self.events))
        if self.live:
            self.fresh.add(press_id)
        who = {"member": {"user": {"id": str(user)}}, "guild_id": str(guild), "application_id": "99"}
        self.happens("INTERACTION_CREATE", {"id": press_id, "token": f"token-{press_id}", "data": {"custom_id": custom_id}, **who})
        return press_id

    def acknowledge(self, press_id, body):
        if press_id not in self.fresh:
            return False
        self.fresh.remove(press_id)
        self.replies[press_id] = body
        if "data" in body:
            words.heard("discord", body["data"]["content"])
        return True


class Buttons(Site):
    """A site with a fake Discord, its config on a fake GitHub, and a bot that is connected."""

    def __enter__(self):
        super().__enter__()
        self._real, self.discord = (notify.BOT_API, site.Site, service.launchctl), Discord()
        try:
            return self._set_up()
        except BaseException:
            self.__exit__()  # or the next test would find these fakes
            raise

    def _set_up(self):
        self.work = Work(Path(self._tmp.name))
        site.Site = lambda org: self.work.site
        service.launchctl = lambda *a: SimpleNamespace(returncode=1, stdout="", stderr="")
        notify.BOT_API = f"http://127.0.0.1:{self.discord.api.server_address[1]}"
        self.setup({"token": TOKEN, "guild": GUILD, "owner": OWNER})
        self.go(found=ALERTS)
        self.up()
        return self

    def __exit__(self, *exc):
        try:
            self.kill()
        finally:
            notify.BOT_API, site.Site, service.launchctl = self._real
            self.discord.close()
            super().__exit__(*exc)

    def setup(self, data):
        home = notify.bot_home()
        home.mkdir(exist_ok=True)
        (home / "bot.json").write_text(json.dumps(data))
        (home / "bot.json").chmod(0o600)

    @property
    def bot(self):
        return BOT["bot"]._bots[ORG]

    def up(self):
        """The loop's process starts: nothing is in memory."""
        self.go(found=BOT)
        until(lambda: self.discord.live and self.bot.memory.get("seq") == len(self.discord.events), "the bot is connected")

    def kill(self):
        """The loop's process is gone, with all it had in memory."""
        bot = BOT["bot"]._bots.pop(ORG, None)
        if bot:
            bot.gateway.stop()
            bot.thread.join(5)
            bot.worker.shutdown()
        until(lambda: self.discord.live is None, "the connection is gone")

    def press(self, name, item="", **who):
        """Press a button of the running loop and return the answer."""
        press_id = self.discord.press(custom_id(name, item), **who)
        if item:
            self.queued(1)
            reply, n = self.discord.replies[press_id], len(self.discord.posts)
            assert (reply["type"], reply["data"]["flags"]) == (4, 64), reply  # only the owner sees it
            assert "within about 5 minutes, and the result then shows in #controls." in reply["data"]["content"], reply
            self.go(found=BOT)
            (post,) = self.discord.posts[n:]
            assert self.named(post) == "controls" and post["allowed_mentions"] == {"parse": []} and not self.bot.memory.get("owed")
            return post["content"]
        until(lambda: press_id in self.discord.answers and not self.bot.memory.get("owed"), f"an answer to {name}")
        assert self.discord.replies[press_id] == {"type": 5}
        return self.discord.answers[press_id]

    def named(self, post):
        """The name of the channel a message is in."""
        return next(c["name"] for c in self.discord.channels if c["id"] == post["channel_id"])

    def queued(self, n):
        until(lambda: len(self.bot.waiting) == n, "the press waits for the tick")

    def blocked(self):
        item = self.put(STATE.CHECKING)
        contracts.block(self.ctx(), item, REASON.NEEDS_DECISION, "A or B?")
        return item

    def said(self):
        """What was posted, without the message with the controls."""
        return [m["content"] for m in self.discord.posts if not m["content"].startswith("**Factory controls**")]


def custom_id(name, item="", org=ORG):
    return buttons.row(org, [name], item)[0]["components"][0]["custom_id"]


def pressable(message):
    return [b["label"] for r in message["components"] for b in r["components"]]


# ---- the buttons ----


def test_pause_does_what_the_command_does():
    with Buttons() as w:
        assert w.press("pause") == PAUSED
        assert "paused: true" in w.work.text and w.work.commits == ["factory pause"]
        assert w.press("pause") == service.set_paused(ORG, True) == "It was paused already." and len(w.work.commits) == 1


def test_start_works_while_paused():
    with Buttons() as w:
        service.set_paused(ORG, True)
        w.cfg["paused"] = True
        w.kill()
        w.up()  # a loop that starts paused hears the button too
        assert w.press("start") == "Started. It picks up work within about 5 minutes."
        assert "paused: false" in w.work.text


def test_status_says_in_words_what_is_going_on():
    with Buttons() as w:
        assert "cannot read its settings or its board" in w.press("status")  # there is no board yet
        w.work.make_board(("Fix", STATE.DONE), ("Fix", STATE.DONE), ("Fix", STATE.CI), ("Idea", STATE.PARKED), ("Fix", STATE.DROPPED))
        assert w.press("status") == "**Running.**\nTickets and ideas: 2 done, 1 being tested, 1 kept for later.\nWaiting for you: nothing."
        service.set_paused(ORG, True)
        assert w.press("status").startswith("**Paused.** When you press Start, work goes on where it stopped.\n")
    with Buttons() as w:
        w.work.make_board(("Fix", STATE.BLOCKED), ("Idea", STATE.RETHINK), ("Fix", STATE.YOUR_MERGE))
        text = re.sub(r"\[(factory-site#\d+)\]\(<https://github.com/lab/factory-site/issues/\d+>\)", r"\1", w.press("status"))
        assert text.endswith(
            "**Running.**\nWaiting for you: 1 to rethink (factory-site#2), 1 with a pull request to merge (factory-site#3).\n"
            "Blocked: 1 (factory-site#1).\nThe comments on each ticket say what to do."
        ), text


def test_status_says_when_claude_cannot_be_used():
    with Buttons() as w:
        w.work.make_board(("Fix", STATE.READY))
        ctx = w.ctx()
        ctx.event(contracts.LOGIN, contracts.USAGE_LIMIT, contracts.iso(ctx.now() + contracts.timedelta(hours=2)))
        assert "usage limit is reached.** Nothing new starts until " in w.press("status")
        ctx.event(contracts.LOGIN, contracts.CLAUDE_DOWN, "x", to="builder:r1-s")
        assert "Claude does not answer.** Nothing new starts" in w.press("status")


def test_every_state_is_counted_for_the_status_button_or_is_over():
    counted = [s for _, states in buttons.COUNTED for s in states] + [*buttons.YOURS, STATE.BLOCKED]
    assert sorted(counted) == sorted({*contracts.ontology.default().states} - {STATE.MERGED, STATE.DROPPED})


def test_retry_unblocks_as_a_person_does():
    with Buttons() as w:
        item = w.blocked()
        assert "went from Blocked to Ready" in w.press("retry", item)
        assert w.status(item) == STATE.READY and BLOCK_REASON not in w.fields(item)
        event = w.events()[-1]
        assert (event["who"], event["what"], event["from"], event["to"]) == ("human", "43", STATE.BLOCKED, STATE.READY), event
        w.go(found=MOVES)
        assert w.status(item) == STATE.READY
        w.discord.posts.clear()
        w.go(found=ALERTS)
        assert not any("Cleared" in text for text in w.said())  # that alert is for what code cleared
        assert "is not Blocked any more (it is in Ready)" in w.press("retry", item) and len(w.events()) == w.events().index(event) + 1


def test_a_ticket_that_retry_unblocks_is_taken_at_once():
    with Buttons() as w:
        item = w.put(STATE.BUILDING)
        contracts.block(w.ctx(), item, REASON.NEEDS_DECISION, "A or B?", error="timeout")  # the claim says to wait
        w.press("retry", item)
        w.go(found=MOVES | {"claim": FOUND["claim"]})
        assert w.status(item) == STATE.TAKEN


def test_retry_is_done_by_the_tick_alone():
    """In the bot's own thread, a stage could see the new Status before its marker and take it for a person's drag: two events."""
    with Buttons() as w:
        item = w.blocked()
        n = len(w.events())
        w.discord.press(custom_id("retry", item))
        w.queued(1)
        w.go(found=MOVES)
        assert w.status(item) == STATE.BLOCKED and len(w.events()) == n
        w.go(found=BOT | MOVES)
        assert w.status(item) == STATE.READY and len(w.events()) == n + 1


def test_a_retry_that_fails_keeps_the_block_reason():
    with Buttons() as w:
        item = w.blocked()
        real = w.gh.set_fields

        def refuses(name, fields):
            if "Status" in fields:
                raise OSError("GitHub is down")
            real(name, fields)

        w.gh.set_fields = refuses
        assert "did not work. Press it again in a minute.\nThe error: OSError: GitHub is down" in w.press("retry", item)
        assert w.status(item) == STATE.BLOCKED and w.fields(item)[BLOCK_REASON] == REASON.NEEDS_DECISION


def test_a_retry_the_loop_died_before_is_answered_and_not_done():
    with Buttons() as w:
        item = w.blocked()
        w.discord.press(custom_id("retry", item))
        w.queued(1)
        w.kill()
        w.up()
        (text,) = until(w.said, "a reply")
        assert "did not answer **Retry** on factory-site#" in text and w.status(item) == STATE.BLOCKED


def test_drop_closes_the_issue_and_the_next_tick_drops_the_card():
    for state in (STATE.BLOCKED, STATE.RETHINK):
        with Buttons() as w:
            item = w.put(state)
            assert "closed as not planned" in w.press("drop", item)
            issue = issues.get(w.core, *w.ctx().issue(item))
            assert (issue["state"], issue["state_reason"]) == ("closed", "not_planned")
            w.go(found=MOVES)
            assert w.status(item) == STATE.DROPPED
            assert "is closed already" in w.press("drop", item)


def test_an_old_alert_s_buttons_leave_running_work_alone():
    with Buttons() as w:
        item = w.put(STATE.BUILDING)
        assert "nothing to retry" in w.press("retry", item) and "left alone" in w.press("drop", item)
        assert w.status(item) == STATE.BUILDING and issues.get(w.core, *w.ctx().issue(item))["state"] == "open"


def test_a_closed_or_dragged_item_is_not_retried():
    with Buttons() as w:
        w.cfg["paused"] = True  # so the card of a dropped item stays Blocked for a while
        item = w.blocked()
        w.press("drop", item)
        assert w.status(item) == STATE.BLOCKED
        assert "is closed already" in w.press("retry", item) and w.status(item) == STATE.BLOCKED
        item = w.blocked()
        w.drag(item, STATE.PARKED)
        assert "has just moved" in w.press("retry", item) and "has just moved" in w.press("drop", item)
        assert w.status(item) == STATE.PARKED and issues.get(w.core, *w.ctx().issue(item))["state"] == "open"


def test_a_button_that_fails_says_so():
    with Buttons() as w:
        w.work.make_core_error = OSError("no network")
        w.work.site._settings = None
        got = w.press("pause")
        assert (
            got.startswith("**Pause** did not work. Press it again in a minute.\nThe error: OSError: no network")
            and "paused: false" in w.work.text
        ), got


def test_alerts_carry_the_buttons_that_fit():
    with Buttons() as w:
        item = w.blocked()
        w.go(found=ALERTS)
        assert pressable(w.discord.posts[-1]) == ["Retry", "Drop"]
        assert [buttons.parse(ORG, b["custom_id"]) for b in w.discord.posts[-1]["components"][0]["components"]] == [
            ("retry", item),
            ("drop", item),
        ]
        w.ctx().move(w.put(STATE.BUILDING), STATE.RETHINK, "the idea does not work")
        w.go(found=ALERTS)
        assert pressable(w.discord.posts[-1]) == ["Drop"]


def test_only_the_owner_may_press_and_only_this_site_s_buttons():
    with Buttons() as w:
        press_id = w.discord.press(custom_id("pause"), user=43)
        said = until(lambda: w.discord.replies.get(press_id), "a refusal")
        assert said["data"] == {"content": "Only the owner can use these buttons.", "flags": 64}
        others = [w.discord.press(custom_id("pause", org="other")), w.discord.press(custom_id("pause"), guild=8), w.discord.press("fa:x:0")]
        w.press("status")  # one after the other, so those were heard
        assert not set(others) & set(w.discord.replies) and "paused: false" in w.work.text and w.said() == []


def test_the_controls_are_posted_once():
    with Buttons() as w:
        (controls,) = w.discord.posts
        assert pressable(controls) == ["Pause", "Start", "Status"] and controls["allowed_mentions"] == {"parse": []}
        w.kill()
        w.up()
        assert w.discord.posts == [controls]
        w.kill()
        w.discord.posts.clear()  # someone deleted it
        w.up()
        assert len(w.discord.posts) == 1


# ---- the channels ----


def tree(w):
    """{name of a text channel: name of its category or None}."""
    names = {c["id"]: c["name"] for c in w.discord.channels}
    return {c["name"]: names.get(c.get("parent_id")) for c in w.discord.channels if c["type"] == 0}


def test_a_site_s_channels_are_made_once():
    with Buttons() as w:
        ours = {"needs-you": "lab", "daily": "lab", "controls": "lab"}
        assert tree(w) == ours and w.named(w.discord.posts[0]) == "controls"
        n = w.discord.listed
        w.go(found=BOT)
        assert tree(w) == ours and len(w.discord.channels) == 4 and w.discord.listed == n + 1
        w.discord.channels[:] = [c for c in w.discord.channels if c["name"] != "daily"]  # a person deleted it
        w.go(found=BOT)
        assert tree(w) == ours and len(w.discord.channels) == 4
        w.discord.channels[-1]["parent_id"] = None  # a person dragged it out of the category
        w.go(found=BOT)
        assert tree(w) == ours | {"daily": None} and len(w.discord.channels) == 4


def test_old_channels_move_into_the_archive_and_none_is_deleted():
    with Buttons() as w:
        old = [{"id": "1", "name": "Voice", "type": 4}, {"id": "2", "name": "general", "type": 2, "parent_id": "1"}]
        old += [{"id": "3", "name": "general", "type": 0, "parent_id": None}, {"id": "4", "name": "test", "type": 0, "parent_id": "1"}]
        old += [{"id": "5", "name": "daily", "type": 0, "parent_id": "1"}, {"id": "6", "name": "mine", "type": 0, "parent_id": None}]
        w.discord.channels += old
        w.cfg["discord"] = w.cfg["discord"] | {"archive": ["general", "test", "daily", "not-there"]}
        w.go(found=BOT)
        archive = next(c["id"] for c in w.discord.channels if c["name"] == "Archive")
        now = {c["id"]: c.get("parent_id") for c in w.discord.channels}
        assert [now[str(i)] for i in range(1, 7)] == [None, archive, archive, archive, archive, None]  # the voice channel too
        ours = next(c["id"] for c in w.discord.channels if c["name"] == "lab")
        assert [c["name"] for c in w.discord.channels if c.get("parent_id") == ours] == ["needs-you", "daily", "controls"]
        w.go(found=BOT)
        assert len(w.discord.channels) == len(now) == 11


def test_the_category_goes_to_the_top_when_it_is_made_and_stays_where_it_is_put():
    with Buttons() as w:
        w.discord.channels[:] = [{"id": str(i), "name": f"c{i}", "type": 4, "position": p} for i, p in ((7, 1), (8, 0), (9, 1))]

        def order():
            found = [c for c in w.discord.channels if c["type"] == 4]
            return [c["name"] for c in sorted(found, key=lambda c: (c["position"], int(c["id"])))]

        w.go(found=BOT)
        assert order() == ["lab", "c8", "c7", "c9"], order()
        w.discord.channels[-4]["position"] = 9
        w.go(found=BOT)
        assert order()[-1] == "lab", order()
        w.discord.channels[:], w.discord.may_not = [{"id": "3", "name": "general", "type": 0}], {"order"}
        w.blocked()
        w.go(found=ALERTS)
        assert w.named(w.discord.posts[-1]) == "needs-you"  # a place in the list that is refused changes nothing else


def test_the_controls_move_when_the_settings_name_another_channel():
    with Buttons() as w:
        w.cfg["discord"] = w.cfg["discord"] | {"controls": "buttons"}
        w.go(found=BOT)
        old, new = w.discord.posts
        assert (w.named(old), old["content"], old["components"]) == ("controls", "The buttons are now in the channel buttons.", [])
        assert w.named(new) == "buttons" and pressable(new) == ["Pause", "Start", "Status"]
        w.go(found=BOT)
        assert len(w.discord.posts) == 2


def test_a_bot_that_may_not_make_channels_says_so_and_posts_where_it_can():
    with Buttons() as w:
        w.kill()
        d = w.discord
        d.posts.clear()
        d.channels[:] = [{"id": "7", "name": "secret", "type": 0, "position": 0}, {"id": "8", "name": "general", "type": 0, "position": 1}]
        d.may_not = {"make", "7"}
        w.up()
        item = w.blocked()
        w.go(found=ALERTS)
        controls, alert = d.posts
        assert w.named(controls) == w.named(alert) == "general" and "**Blocked**" in alert["content"]
        line = "**The bot may not make its channels. Give its role the permission Manage Channels (Server settings, Roles).**"
        assert controls["content"].endswith(line), controls
        d.may_not = set()
        w.go(found=BOT)
        assert d.posts[0]["content"].startswith("The buttons are now in") and w.named(d.posts[-1]) == "controls"
        assert "may not" not in d.posts[-1]["content"] and "went from Blocked to Ready" in w.press("retry", item)


def test_a_bot_that_may_not_move_a_channel_says_so():
    for refused, permission in (("move", "Manage Channels"), ("5", "View Channels")):
        with Buttons() as w:
            d = w.discord
            d.channels.append({"id": "5", "name": "test", "type": 0, "parent_id": None})
            d.channels.append({"id": "6", "name": "old", "type": 0, "parent_id": None})
            w.cfg["discord"] = w.cfg["discord"] | {"archive": ["test", "old"]}
            d.may_not = {refused}
            w.go(found=BOT)
            (controls,) = d.posts
            assert (
                f"The bot may not move the channel {'old' if refused == 'move' else 'test'} into the archive. Give its role the permission {permission} "
                in controls["content"]
            ), controls
            assert w.press("status") and tree(w)["test"] is None
            assert tree(w)["old"] == ("Archive" if refused == "5" else None)
            d.may_not = set()
            w.go(found=BOT)
            assert tree(w)["test"] == "Archive" and "may not" not in d.posts[0]["content"]


# ---- presses the loop could not answer ----


def test_a_press_while_the_loop_is_down_is_answered_at_the_next_start_and_not_done():
    with Buttons() as w:
        item = w.blocked()
        w.kill()
        w.discord.press(custom_id("pause"), ago=20)
        w.discord.press(custom_id("retry", item), ago=10)
        w.up()
        until(lambda: len(w.said()) == 2, "two replies")
        assert w.discord.hellos == ["identify", "resume"]
        for text, what in zip(w.said(), ("**Pause**", f"**Retry** on factory-site#{contracts.key(item)[1]}"), strict=True):
            assert text.startswith(f"The factory did not answer {what}, which you pressed <t:") and "press it again" in text
        assert "paused: false" in w.work.text and w.status(item) == STATE.BLOCKED
        assert abs(int(w.said()[0].split("<t:")[1].split(":")[0]) - (time.time() - 20)) < 5
        w.kill()
        w.up()
        assert len(w.said()) == 2 and w.press("pause") == PAUSED


def test_down_so_long_that_discord_forgot_says_from_when_to_when():
    with Buttons() as w:
        for gap, n in ((590, 0), (610, 1)):  # the settings say 600
            kept, w.discord.session = w.bot.memory.path, None
            w.kill()
            kept.write_text(json.dumps(json.loads(kept.read_text()) | {"alive": int(time.time()) - gap}))
            w.up()
            until(lambda n=n: len(w.said()) == n, "a line only about the longer gap")
    with Buttons() as w:
        w.cfg["discord"] = w.cfg["discord"] | {"back_after_seconds": None}
        w.kill()
        w.discord.press(custom_id("pause"))
        w.discord.session = None
        w.up()
        (text,) = until(w.said, "a line about the time it was down")
        assert text.startswith("The factory is back. It was off, or not connected to Discord, from <t:") and "press it again" in text
        assert w.named(w.discord.posts[-1]) == "controls"
        assert w.discord.hellos == ["identify", "resume", "identify"] and "paused: false" in w.work.text


def test_a_heartbeat_before_the_session_is_ready_does_not_hide_the_gap():
    with Buttons() as w:
        kept, w.discord.session = w.bot.memory.path, None
        w.kill()
        kept.write_text(json.dumps(json.loads(kept.read_text()) | {"alive": 1_700_000_000}))
        w.discord.slow, w.discord.every, beats = 0.7, 200, w.discord.beats
        w.up()
        assert w.discord.beats > beats
        (text,) = until(w.said, "a line about the time it was down")
        assert "from <t:1700000000:f> to" in text, text


def test_the_time_it_was_off_has_a_date_only_when_it_began_on_another_day():
    noon = int(datetime(2026, 1, 12, 12, 17).timestamp())
    assert f"from <t:{noon}:t> to <t:{noon + 28 * 60}:t> (28 min)." in bot.back(noon, noon + 28 * 60)
    assert f"from <t:{noon}:f> to <t:{noon + 24 * 3600}:f> (24 h 0 min)." in bot.back(noon, noon + 24 * 3600)


def test_a_first_start_says_nothing():
    with Buttons() as w:
        assert w.said() == []


def test_a_result_that_comes_while_replies_are_posted_is_the_one_posted():
    with Buttons() as w:
        w.bot.busy.add("1")
        w.bot.memory.owe("0", "first")
        w.bot.memory.owe("1", "press it again")
        channels = w.bot._channels()

        def send(kind, text, *args):
            if text == "first":  # now the answer to the other press cannot be sent
                w.bot.memory.owe("1", "it is done")
                w.bot.busy.discard("1")
            return real(kind, text, *args)

        real, channels.send, w.bot._channels = channels.send, send, lambda: channels
        w.bot.post_owed()
        assert w.said() == ["first", "it is done"] and w.bot.memory.get("owed") == {}


def test_killed_while_answering_still_gets_a_reply():
    with Buttons() as w:
        real, stuck, go_on = buttons.press, threading.Event(), threading.Event()

        def hangs(*args):
            stuck.set()
            go_on.wait(10)
            raise SystemExit  # the process dies here: nothing after this line runs

        buttons.press = hangs
        try:
            w.discord.press(custom_id("pause"))
            assert stuck.wait(10)
            kept = json.loads(w.bot.memory.path.read_text())
            w.go(found=BOT)
            assert w.said() == []  # it is being answered: no reply yet
            go_on.set()
            w.kill()
        finally:
            buttons.press = real
        assert len(kept["owed"]) == 1
        w.up()
        (text,) = until(w.said, "a reply")
        assert "did not answer **Pause**" in text


def test_an_answer_that_cannot_be_sent_is_posted_later():
    with Buttons() as w:
        w.discord.down = True
        w.discord.press(custom_id("pause"))
        until(lambda: "paused: true" in w.work.text and not w.bot.busy, "the pause")
        r = w.tick(BOT)
        assert [str(e) for _, e in r.failed] == ["discord push failed: HTTP 500"] and w.said() == []
        assert outside(r.failed[0][1])  # Discord's own fault, and no reason to take an update back
        w.discord.down = False
        w.go(found=BOT)
        w.go(found=BOT)
        assert w.said() == [PAUSED]  # it was done, so not "press it again"


# ---- the connection ----


def test_a_lost_connection_is_made_again_in_the_same_session():
    with Buttons() as w:
        for ending in (lambda: w.discord.live.shutdown(socket.SHUT_RDWR), lambda: w.discord.live.sendall(w.discord.frame({"op": 7}))):
            n = len(w.discord.hellos)
            ending()
            until(lambda n=n: len(w.discord.hellos) > n and w.discord.live, "connected again")
            assert w.discord.hellos[-1] == "resume" and "running" not in w.said()
            assert w.press("status")


def test_a_resume_address_that_refuses_is_given_up():
    with Buttons() as w, socket.create_server(("127.0.0.1", 0)) as door:

        def refuse():
            with contextlib.suppress(OSError):
                while True:
                    conn = door.accept()[0]
                    conn.recv(4096)
                    conn.sendall(b"HTTP/1.1 503 Service Unavailable\r\n\r\n")
                    conn.close()

        threading.Thread(target=refuse, daemon=True).start()
        w.bot.memory.update(resume_url=f"ws://127.0.0.1:{door.getsockname()[1]}")
        w.discord.live.shutdown(socket.SHUT_RDWR)
        until(lambda: w.discord.hellos == ["identify", "resume"], "the session goes on at the usual address")


def test_a_new_owner_or_no_bot_counts_from_the_next_tick():
    with Buttons() as w:
        w.setup({"token": TOKEN, "guild": GUILD, "owner": 43})
        w.go(found=BOT)
        until(lambda: w.discord.hellos == ["identify", "resume"] and w.discord.live, "connected again")
        press_id = w.discord.press(custom_id("pause"))
        assert "Only the owner" in until(lambda: w.discord.replies.get(press_id), "a refusal")["data"]["content"]
        assert w.press("pause", user=43) == PAUSED
        (notify.bot_home() / "bot.json").rename(notify.bot_home() / "off.json")
        w.go(found=BOT)
        until(lambda: w.discord.live is None, "the connection is closed")


def test_heartbeats_and_a_dead_line():
    with Buttons() as w:
        w.kill()
        w.discord.every = 30
        w.up()
        until(lambda: w.discord.beats > 3, "heartbeats")
        n, w.discord.every, w.discord.answers_beats = len(w.discord.hellos), 60_000, False  # `every` counts from the next connection
        until(lambda: len(w.discord.hellos) > n and w.discord.live, "a new connection when nothing answers")
        assert w.press("status")


def test_a_slow_press_is_not_taken_for_a_dead_line():
    """While a press is dealt with nothing is read, so the answer to a heartbeat may wait longer than the time between two."""
    with Buttons() as w:
        w.kill()
        w.discord.every = 300
        w.up()
        n, call, presses = len(w.discord.hellos), w.bot._call, []
        w.bot._call = lambda method, path, payload=None: (time.sleep(0.7 if "interactions" in path else 0), call(method, path, payload))[1]
        w.discord.before_beat_answer.append(lambda: presses.append(w.discord.press(custom_id("status"))))
        until(lambda: presses and presses[0] in w.discord.answers, "an answer")
        beats = w.discord.beats
        until(lambda: w.discord.beats > beats + 1, "more heartbeats")
        assert len(w.discord.hellos) == n


def test_messages_in_pieces_pings_and_long_ones():
    with Buttons() as w:
        d = w.discord
        d.live.sendall(d.frame(b'{"op": 0, "t": "X", ', last=False) + d.frame(b"hi", op=9) + d.frame(b'"s": 9, "d": {}}', op=0))
        until(lambda: w.bot.memory.get("seq") == 9 and d.pongs == [b"hi"], "the message in pieces, and a pong")
        for size in (200, 70_000):
            a, b = socket.socketpair()
            ws = gateway.WebSocket.__new__(gateway.WebSocket)
            ws.sock, ws.buf, ws.parts = a, bytearray(), b""
            threading.Thread(target=b.sendall, args=(d.frame({"x": "y" * size}),), daemon=True).start()
            assert ws.receive(5) == {"x": "y" * size} and ws.receive(0.01) is None
            a.close()
            b.close()


def test_a_bot_discord_refuses_is_in_the_tick_s_report():
    connect = BOT["bot"].Bot._connect

    def slowly(self, cfg):
        """On a slow machine the connection may have ended before the tick goes on."""
        connect(self, cfg)
        self.thread.join(1)

    for how in (connect, slowly):
        with Buttons() as w:
            w.kill()
            w.discord.close_with = 4004
            BOT["bot"].Bot._connect = how
            try:
                w.go(found=BOT)
            finally:
                BOT["bot"].Bot._connect = connect
            until(lambda w=w: not w.bot.thread.is_alive(), "the end of the connection")
            ((what, e),) = w.tick(BOT).failed
            assert what == "bot.on_tick" and "the token is wrong" in str(e) and TOKEN not in repr(e)
            until(lambda w=w: w.discord.live, "it tried again with the next tick")


def test_no_session_is_started_when_none_is_left():
    with Buttons() as w:
        w.kill()
        w.discord.session, w.discord.starts_left = None, 0
        w.go(found=BOT)
        time.sleep(0.3)
        assert "identify" not in w.discord.hellos[1:]
        w.discord.starts_left = 5
        until(lambda: w.discord.hellos[-1] == "identify", "a session once there are some")


def test_without_a_bot_or_an_owner():
    with Buttons() as w:
        w.kill()
        w.setup({"token": TOKEN, "guild": GUILD})
        ((_, e),) = w.tick(BOT).failed
        assert "no owner: run factory-bot setup --replace" in str(e)
        BOT["bot"]._bots.clear()
        (notify.bot_home() / "bot.json").rename(notify.bot_home() / "off.json")
        w.go(found=BOT)
        assert BOT["bot"]._bots == {}


def test_the_token_is_not_kept_and_goes_only_over_tls():
    with Buttons() as w:
        kept = w.bot.memory.path
        assert TOKEN not in kept.read_text() and kept.stat().st_mode & 0o777 == 0o600
    try:
        gateway.WebSocket("ws://gateway.example")
    except ValueError as e:
        assert "wss" in str(e)
    else:
        raise AssertionError("connected without TLS")


if __name__ == "__main__":
    bad = 0
    for name, fn in sorted(globals().items()):
        if name.startswith("test_") and callable(fn):
            try:
                fn()
                print(f"ok   {name}")
            except Exception as e:  # noqa: BLE001
                bad = 1
                print(f"FAIL {name}: {type(e).__name__}: {e}")
    sys.exit(bad)
