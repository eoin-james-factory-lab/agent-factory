"""Filing: the drop folder, `factory idea file` and `factory dump file`, on the fake GitHub. Run: `tests/run-all.sh --noclaude filing`."""

import contextlib
import io
import json
import os
import sys
import tempfile
from contextlib import redirect_stderr
from datetime import datetime
from pathlib import Path
from types import SimpleNamespace

ROOT = Path(__file__).resolve().parent.parent.parent
sys.path.insert(0, str(ROOT))
import github
from control import board_fields, cli, contracts, ontology, pipeline, site
from control.contracts import CONFIDENCE, IMPACT, SIZE, SOURCE, SOURCE_FIELD, STATE, TARGET_REPO
from delivery.cmd import ticket as ticket_cmd
from github import fields, hierarchy, issues, projects
from github.core import Core, GHError
from ideas import filing
from ideas.cmd import dump as dump_cmd
from ideas.cmd import idea as idea_cmd
from ideas.stages import dropfolder
from tests.factory.fakegh.hierarchy import page
from tests.factory.stubs import GOOD, ORG, TARGET, WORK, World

IDEA = GOOD["idea"]
SECOND = {"title": "Check anchors", "what": "Follow #links inside a file.", "why": "They break unseen.", "target_repo": TARGET}
SECOND["scores"] = {"impact": 4, "confidence": "high", "size": "M"}
DROP = {**GOOD["drop-file"], "ideas": [IDEA, SECOND]}


def world(**cfg):
    """A World whose fake server also lists issues (GET /repos/<repo>/issues) and notes when each was changed last."""
    w = World(**cfg)
    w.lists, w.changed = [], {}

    def listing(srv, m, body, query, headers):
        w.lists.append(query)
        since = dict(kv.split("=") for kv in query.split("&"))["since"]
        rows = [i for (repo, n), i in srv.issues.items() if repo == m[1] and w.changed.get(n, "9999") >= since]
        return 200, page(rows, query)

    w.server.route("GET", r"/repos/([\w.-]+/[\w.-]+)/issues", listing)
    return w


def tick(w):
    return pipeline.tick(w.ctx(filing=None), {"dropfolder": dropfolder})


def names(w, folder=""):
    at = w.ctx().home / "drop" / folder
    return sorted(p.name for p in at.iterdir() if p.is_file()) if at.exists() else []


def write(w, name, text):
    """A file put in the folder by hand, whatever is in it."""
    folder = w.ctx().home / "drop"
    folder.mkdir(exist_ok=True)
    (folder / name).write_text(text if isinstance(text, str) else json.dumps(text))


def opened(w):
    return [i for (repo, _), i in w.server.issues.items() if repo == WORK]


def children(w, number):
    return [i["number"] for i in hierarchy.sub_issues(w.core, WORK, number)]


def check_drop_filed(w):
    """DROP is on GitHub once: a Dump off the board, its two Ideas under it in Inbox, in order."""
    dump, first, second = opened(w)
    assert [i["type"]["name"] for i in (dump, first, second)] == ["Dump", "Idea", "Idea"]
    assert (dump["title"], first["title"], second["title"]) == ("Braindump", IDEA["title"], SECOND["title"])
    assert dump["body"].startswith("### Raw text\n\nline numbers would help\n")
    assert first["body"].startswith(f"### What\n\n{IDEA['what']}\n\n### Why\n\n{IDEA['why']}\n")
    assert children(w, 1) == [2, 3]
    assert github.client().get_fields("factory-site.dump.1") == {}, "the Dump is off the board"
    assert w.ctx().fields("factory-site.dump.1") == {SOURCE_FIELD: SOURCE.YOU}
    a, b = w.fields("factory-site.idea.2"), w.fields("factory-site.idea.3")
    assert a["Status"] == b["Status"] == a["Code status"] == STATE.INBOX and a[SOURCE_FIELD] == b[SOURCE_FIELD] == SOURCE.YOU
    assert IMPACT not in a and TARGET_REPO not in a
    assert (b[IMPACT], b[CONFIDENCE], b[SIZE], b[TARGET_REPO]) == (4, "high", "M", TARGET)


def test_a_drop_file_becomes_a_dump_with_its_ideas():
    with world() as w:
        contracts.drop(w.ctx().home, "talk-1", DROP)
        assert not tick(w).failed
        check_drop_filed(w)
        assert names(w) == [] and names(w, "done") == ["talk-1.json"] and names(w, "bad") == []
        assert json.loads((w.ctx().home / "drop/done/talk-1.json").read_text())["ideas"][0]["title"] == IDEA["title"]
        assert [(e["item"], e["from"], e["to"]) for e in w.events()] == [(f"factory-site.idea.{n}", "New", "Inbox") for n in (2, 3)]
        assert not tick(w).failed and len(opened(w)) == 3


def test_a_file_for_another_org_is_left_for_its_own_site():
    with world() as w:
        contracts.drop(w.ctx().home, "theirs", {**DROP, "org": "another-org"})
        contracts.drop(w.ctx().home, "ours", {**DROP, "org": w.ctx().org.upper()})
        assert not tick(w).failed
        check_drop_filed(w)
        assert names(w) == ["theirs.json"] and names(w, "done") == ["ours.json"] and names(w, "bad") == []


def test_follow_ups_go_under_their_ticket_without_the_agents_scores():
    with world() as w:
        ticket = w.put(STATE.BUILDING)
        contracts.drop(w.ctx().home, "r1", {"kind": "ideas", "source": SOURCE.AGENT_IN_WORK, "parent": ticket, "ideas": [SECOND]})
        assert not tick(w).failed
        got = w.fields("factory-site.idea.2")
        assert children(w, 1) == [2] and got["Status"] == STATE.INBOX and got[SOURCE_FIELD] == SOURCE.AGENT_IN_WORK
        assert IMPACT not in got and got[TARGET_REPO] == TARGET
        assert w.status(ticket) == STATE.BUILDING


def test_a_parent_takes_a_hundred_ideas_and_no_more():
    with world() as w:
        ticket = w.put(STATE.BUILDING)
        for n in range(99):
            child = issues.create(w.core, WORK, f"child {n}", "text")
            hierarchy.add_sub_issue(w.core, WORK, 1, child["id"])
        follow_ups = {"kind": "ideas", "source": SOURCE.AGENT_IN_WORK, "parent": ticket}
        contracts.drop(w.ctx().home, "a-two", {**follow_ups, "ideas": [IDEA, SECOND]})
        assert not tick(w).failed and names(w, "bad") == ["a-two.json"] and len(opened(w)) == 100
        contracts.drop(w.ctx().home, "b-one", {**follow_ups, "ideas": [IDEA]})
        w.gh.set_fields, real = None, w.gh.set_fields  # linked, but not in Inbox yet
        assert tick(w).failed and len(children(w, 1)) == 100
        w.gh.set_fields = real
        assert not tick(w).failed and names(w, "done") == ["b-one.json"], "its own Idea does not count against it"
        assert w.status("factory-site.idea.101") == STATE.INBOX and len(opened(w)) == 101
        code, _, err = run(idea_cmd, w, "--title", "T", "--what", "W", "--why", "Y", "--parent", ticket)
        assert code == 1 and "limit of 100" in err and len(opened(w)) == 101


def test_an_answer_from_github_that_makes_no_sense_does_not_condemn_the_file():
    with world() as w:
        ticket = w.put(STATE.BUILDING)
        contracts.drop(w.ctx().home, "r1", {"kind": "ideas", "source": SOURCE.AGENT_IN_WORK, "parent": ticket, "ideas": [IDEA]})
        real, issues.get = issues.get, lambda *a: json.loads("<html>")
        try:
            assert tick(w).failed
        finally:
            issues.get = real
        assert names(w) == ["r1.json"] and names(w, "bad") == [] and not tick(w).failed and names(w, "done") == ["r1.json"]


def test_a_dump_alone_is_filed():
    with world() as w:
        contracts.drop(w.ctx().home, "talk-1", {**DROP, "ideas": []})
        assert not tick(w).failed
        assert [i["title"] for i in opened(w)] == ["Braindump"] and names(w, "done") == ["talk-1.json"]


def test_a_malformed_file_is_kept_in_bad_with_an_event():
    bad = {
        "half.json": '{"kind": "ideas", ',
        "shape.json": {**DROP, "source": "stranger"},
        "list.json": [1],
        "parent.json": {"kind": "ideas", "source": "agent-in-work", "parent": "factory-site.ticket.99", "ideas": [IDEA]},
        "elsewhere.json": {"kind": "ideas", "source": "agent-in-work", "parent": "linkcheck.ticket.1", "ideas": [IDEA]},
        "title.json": {**DROP, "ideas": [IDEA, {**IDEA, "title": "x" * 257}]},
        "text.json": {**DROP, "dump": {"title": "t", "text": "x" * 65536}},
        "many.json": {**DROP, "ideas": [IDEA] * 101},
        "deep.json": "[" * 200000,
        "deep-closed.json": "[" * 100000 + "]" * 100000,
        "x.idea.7.json": "not json",
    }
    with world() as w:
        for name, text in bad.items():
            write(w, name, text)
        (w.ctx().home / "drop" / "bytes.json").write_bytes(b"\xff\xfe")
        contracts.drop(w.ctx().home, "good", DROP)
        assert not tick(w).failed
        check_drop_filed(w)  # the good file, and nothing of the others
        assert names(w) == [] and names(w, "bad") == sorted([*bad, "bytes.json"]) and names(w, "done") == ["good.json"]
        refused = [e for e in w.events() if e["what"] == "drop-file-refused"]
        assert sorted(e["item"] for e in refused) == sorted(f"site.drop.{n}" for n in [*bad, "bytes.json"])
        assert not any(contracts.about_item(e) for e in refused) and all("moved to drop/bad" in e["why"] for e in refused)
        assert "source" in next(e["why"] for e in refused if e["item"] == "site.drop.shape.json")


def test_nothing_in_the_archive_is_replaced():
    with world() as w:
        contracts.drop(w.ctx().home, "talk", DROP)
        tick(w)
        write(w, "talk.json", {**DROP, "ideas": [IDEA]})  # another file under a name that is used
        tick(w)
        write(w, "talk.json", "{")
        assert not tick(w).failed
        assert names(w, "done") == ["talk.json"] and names(w, "bad") == ["talk-1.json", "talk.json"] and len(opened(w)) == 3


def test_a_rethink_file_and_a_file_being_written_wait():
    with world() as w:
        item = w.put(STATE.RETHINK)
        contracts.drop(w.ctx().home, "think", {"kind": "rethink", "item": item, "verdict": "drop", "why": "no longer needed"})
        write(w, ".talk.json", "{")
        assert not tick(w).failed
        assert names(w) == [".talk.json", "think.json"] and w.status(item) == STATE.RETHINK and w.events() == []


def test_a_kill_after_any_write_files_nothing_twice():
    """On the real field client: the process dies after its 1st, 2nd, ... write to GitHub (no undo either), then ticks again."""
    stopped, n = True, 0
    while stopped:
        n += 1
        with world() as w:
            built(w)
            github.connect(w.core, ORG, board_fields.spec()["title"])
            contracts.drop(w.ctx().home, "talk-1", DROP)
            left, send = [n], w.core._send

            def dying(*args, _left=left, _send=send, mutation=False, **kw):
                if not mutation:
                    return _send(*args, mutation=mutation, **kw)
                _left[0] -= 1
                if _left[0] >= 0:
                    done = _send(*args, mutation=mutation, **kw)
                    if _left[0] > 0:
                        return done
                raise KeyboardInterrupt  # GitHub has the last one, its answer is lost

            w.core._send = dying
            try:
                tick(w)
                stopped = False
            except KeyboardInterrupt:
                pass
            w.core._send = send
            assert not tick(w).failed, n
            check_drop_filed(w)
            assert names(w, "done") == ["talk-1.json"], n
    assert n > 15, "the writes were not counted"


def test_a_github_failure_leaves_the_file_for_the_next_tick():
    with world() as w:
        contracts.drop(w.ctx().home, "a", DROP)
        contracts.drop(w.ctx().home, "b", {**DROP, "ideas": []})
        real, refuse = hierarchy.add_sub_issue, [True]

        def flaky(*args):
            if refuse:
                refuse.pop()
                raise GHError(502, "down")
            return real(*args)

        hierarchy.add_sub_issue = flaky
        try:
            what, error = tick(w).failed[0]
        finally:
            hierarchy.add_sub_issue = real
        assert what == "dropfolder.on_tick" and "a.json: GHError" in str(error)
        assert names(w) == ["a.json"] and names(w, "done") == ["b.json"], "one file does not stop the others"
        assert w.gh.items == {}, "no Idea is in Inbox before all of them are ready"
        assert not tick(w).failed and names(w) == []
        assert sorted(i["title"] for i in opened(w)) == sorted(["Braindump", "Braindump", IDEA["title"], SECOND["title"]])


def test_an_earlier_try_is_found_past_the_first_page():
    with world() as w:
        contracts.drop(w.ctx().home, "talk-1", DROP)
        w.gh.set_fields, real = None, w.gh.set_fields  # every move to Inbox fails
        assert tick(w).failed
        w.gh.set_fields = real
        rows = list(w.server.issues.items())
        w.server.issues.clear()
        for n in range(100, 230):
            w.server.issues[(WORK, n)] = {**rows[0][1], "number": n, "id": n, "body": None}
        w.server.issues.update(rows)
        w.lists.clear()
        assert not tick(w).failed
        assert len(w.server.issues) == 133 and w.status("factory-site.idea.3") == STATE.INBOX and len(w.lists) == 2


def test_only_issues_changed_since_the_file_was_written_are_read():
    with world() as w:
        old = issues.create(w.core, WORK, "old", "text")["number"]
        w.changed[old] = "2020-01-01T00:00:00Z"
        contracts.drop(w.ctx().home, "talk-1", DROP)
        written = datetime.fromisoformat("2026-12-21T12:00:00+00:00").timestamp()
        os.utime(w.ctx().home / "drop" / "talk-1.json", (written, written))
        assert not tick(w).failed
        assert w.lists == ["state=all&since=2026-12-20T12:00:00Z&per_page=100&page=1"]


def plant(w, name, place):
    """An issue that somebody else opened, with the mark of a drop file as its last line."""
    number = issues.create(w.core, WORK, "planted", f"text\n\n{filing._mark(name, place)}")["number"]
    w.server.issues[(WORK, number)]["user"] = {"login": "someone", "id": 9001, "type": "User"}
    return number


def test_a_mark_in_somebody_elses_issue_does_not_stop_a_file():
    """And the factory still knows its own issues, which GitHub does not show as the App's, after a cut-short run."""
    for identity in ("machine-user", "app"):
        with world(identity=identity) as w:
            for place in range(3):
                plant(w, "talk-1", place)
            contracts.drop(w.ctx().home, "talk-1", DROP)
            w.gh.set_fields, real = None, w.gh.set_fields  # cut short: no move to Inbox
            assert tick(w).failed
            w.gh.set_fields = real
            assert not tick(w).failed and names(w, "done") == ["talk-1.json"], identity
            ours = opened(w)[3:]
            assert [i["title"] for i in ours] == ["Braindump", IDEA["title"], SECOND["title"]], identity
            assert children(w, 4) == [5, 6] and w.status("factory-site.idea.5") == w.status("factory-site.idea.6") == STATE.INBOX
            assert children(w, 1) == []


def test_a_command_takes_no_text_that_ends_in_a_drop_files_mark():
    """The factory would open that issue, and take the drop file's item for filed."""
    with world() as w:
        built(w)
        mark = filing._mark("talk-1", 1)
        code, _, err = run(idea_cmd, w, "--title", "T", "--what", "W", "--why", f"Y\n{mark}")
        assert code == 1 and "mark" in err, err
        code, _, err = run(dump_cmd, w, "--title", "T", stdin=io.StringIO(f"text\n{mark}\n"))
        assert code == 1 and "mark" in err and opened(w) == [], err


def test_a_mark_in_somebody_elses_sub_issue_takes_up_room():
    with world() as w:
        ticket = w.put(STATE.BUILDING)
        for n in range(99):
            child = issues.create(w.core, WORK, f"child {n}", "text")
            hierarchy.add_sub_issue(w.core, WORK, 1, child["id"])
        number = plant(w, "one", 1)
        hierarchy.add_sub_issue(w.core, WORK, 1, w.server.issues[(WORK, number)]["id"])
        contracts.drop(w.ctx().home, "one", {"kind": "ideas", "source": SOURCE.AGENT_IN_WORK, "parent": ticket, "ideas": [IDEA]})
        assert not tick(w).failed and names(w, "bad") == ["one.json"] and len(opened(w)) == 101


def test_the_folder_waits_while_paused():
    with world(paused=True) as w:
        contracts.drop(w.ctx().home, "talk-1", DROP)
        tick(w)
        assert opened(w) == [] and names(w) == ["talk-1.json"]


# ---- the commands, on the real field client and a board made as `factory board build` makes it ----


def built(w):
    project = projects.create(w.core, ORG, board_fields.spec()["title"])["id"]
    status = next(f for f in fields.list_project_fields(w.core, project) if f["name"] == "Status")
    fields.set_options(w.core, project, status["id"], list(ontology.default().states))
    for name, f in board_fields.spec()["project-fields"].items():
        fields.create_project_field(w.core, project, name, f["type"].upper())
    for f in w.server.issue_fields[ORG]:
        fields.show_issue_field(w.core, project, f["node_id"])


def run(cmd, w, *args, **kw):
    """(exit code, what it printed, what it said on stderr)"""
    out, err = io.StringIO(), io.StringIO()
    with redirect_stderr(err):
        code = cmd.run(["file", ORG, *args], core=w.core, out=out, **kw)
    return code, out.getvalue().strip(), err.getvalue()


def test_the_commands_file_a_dump_and_an_idea_under_it():
    with world() as w:
        built(w)
        assert run(dump_cmd, w, "--title", "Braindump", stdin=io.StringIO("line numbers would help")) == (0, "factory-site.dump.1", "")
        args = ["--title", SECOND["title"], "--what", SECOND["what"], "--why", SECOND["why"], "--parent", "factory-site.dump.1"]
        args += ["--target-repo", TARGET, "--impact", "4", "--confidence", "high", "--size", "M"]
        assert run(idea_cmd, w, *args) == (0, "factory-site.idea.2", "")
        assert [i["type"]["name"] for i in opened(w)] == ["Dump", "Idea"] and children(w, 1) == [2]
        ctx = w.ctx()
        assert ctx.fields("factory-site.dump.1") == {SOURCE_FIELD: SOURCE.YOU} and github.client().get_fields("factory-site.dump.1") == {}
        got = ctx.fields("factory-site.idea.2")
        assert got["Status"] == got["Code status"] == STATE.INBOX and got[TARGET_REPO] == TARGET and got[SOURCE_FIELD] == SOURCE.YOU
        assert (got[IMPACT], got[CONFIDENCE], got[SIZE]) == (4, "high", "M")
        path = w.ctx().home / "talk.txt"
        path.write_text("more")
        assert run(dump_cmd, w, str(path), "--title", "Second")[:2] == (0, "factory-site.dump.3")


def test_the_commands_refuse_before_they_open_anything():
    text = ["--title", "T", "--what", "W", "--why", "Y"]
    with world() as w:
        built(w)
        for args in ([*text[:-1], " "], [*text, "--parent", "factory-site.dump.9"], [*text, "--parent", "9"], [*text, "--impact", "6"]):
            code, out, err = run(idea_cmd, w, *args)
            assert code == 1 and out == "" and err.startswith("factory idea: "), args
        assert run(dump_cmd, w, "--title", "T", stdin=io.StringIO(" "))[0] == 1
        assert run(dump_cmd, w, "--title", "T", str(w.ctx().home / "missing.txt"))[0] == 1
        assert opened(w) == []


def test_a_command_opens_nothing_when_the_board_cannot_take_it():
    with world() as w:  # no board
        code, _, err = run(idea_cmd, w, "--title", "T", "--what", "W", "--why", "Y")
        assert code == 1 and "no open project" in err and opened(w) == []
    with world() as w:
        built(w)
        real, lists = w.core.rest, []

        def rest(method, path, *args, **kw):
            rows = real(method, path, *args, **kw)
            if method == "GET" and "/projectsV2/" in path:
                lists.append(path)
                if len(lists) in short:  # GitHub's list lacks a field that the board has
                    return [f for f in rows if f["name"] != "Source"]
            return rows

        w.core.rest, short = rest, range(100)
        code, _, err = run(idea_cmd, w, "--title", "T", "--what", "W", "--why", "Y")
        assert code == 1 and "no issue field 'Source'" in err and opened(w) == []
        lists.clear()
        short = (1, 2)
        code, out, err = run(idea_cmd, w, "--title", "T", "--what", "W", "--why", "Y")
        assert code == 0 and len(lists) == 3 and out.strip() == "factory-site.idea.1", out + err


def test_a_command_that_fails_half_way_names_the_issue():
    with world() as w:
        built(w)
        real = w.core.graphql

        def graphql(query, variables=None):
            if query.startswith("mutation"):
                raise GHError(502, "down")
            return real(query, variables)

        w.core.graphql = graphql
        code, _, err = run(idea_cmd, w, "--title", "T", "--what", "W", "--why", "Y")
        assert code == 1 and "down" in err and f"https://github.com/{WORK}/issues/1" in err


def test_the_commands_sign_in_as_the_factory():
    """Issues are filed by the App of the site config, not by whoever is logged in to `gh`."""
    with world() as w:
        built(w)
        asked, real = [], site.Site
        site.Site = lambda org: SimpleNamespace(core=lambda: asked.append(org) or w.core)
        try:
            for cmd, args in ((dump_cmd, ()), (idea_cmd, ("--what", "W", "--why", "Y"))):
                code = cmd.run(
                    ["file", ORG, "--title", "T", *args], out=io.StringIO(), **({"stdin": io.StringIO("x")} if cmd is dump_cmd else {})
                )
                assert code == 0 and asked.pop() == ORG
        finally:
            site.Site = real


@contextlib.contextmanager
def real_site(token, copy=None):
    """The real `Site` and `Core` in an empty factory home, with a fake keychain and a fake `gh` read of the org's config.
    Gives (what was read, from `gh` and the keychain; the home). `copy` is the local copy of ORG's config, when there is one."""
    text = (ROOT / "templates" / "site-config.yaml").read_text().replace("https://api.github.com", "https://api.invalid")
    reads = []

    def seed(org):
        reads.append(f"gh: {org}")
        return text

    def keychain(item):
        reads.append(f"keychain: {item}")
        return token

    defaults, old = site.Site.__init__.__defaults__, os.environ.get("AGENT_FACTORY_HOME")
    with tempfile.TemporaryDirectory() as d:
        os.environ["AGENT_FACTORY_HOME"] = d
        site.Site.__init__.__defaults__ = (lambda settings: Core(settings, keychain=keychain), seed, None)
        try:
            if copy:
                site.Site(ORG).keep(text)
            yield reads, Path(d)
        finally:
            site.Site.__init__.__defaults__ = defaults
            os.environ.pop("AGENT_FACTORY_HOME")
            if old is not None:
                os.environ["AGENT_FACTORY_HOME"] = old


def commands(org):
    """(exit code, stderr) of each command that signs in as the factory, run for `org`."""
    idea = ["--title", "T", "--what", "W", "--why", "Y"]
    ticket = ["--title", "T", "--type", "Fix", "--priority", "p2", "--size", "S"]
    for cmd, args in ((idea_cmd, idea), (dump_cmd, ["--title", "T"]), (ticket_cmd, ticket)):
        kw = {} if cmd is idea_cmd else {"stdin": io.StringIO("text")}
        with redirect_stderr(io.StringIO()) as err:
            code = cmd.run(["file", org, *args], out=io.StringIO(), **kw)
        yield code, err.getvalue()


def test_the_commands_read_and_send_no_secret_for_an_org_without_a_site():
    """The transport is the real one: api.invalid never resolves, so a request that was tried fails with a network error."""
    with real_site("fake-secret-token") as (reads, home):
        (home / "v1").mkdir()
        (home / "v1" / "planted.yaml").write_text((ROOT / "templates" / "site-config.yaml").read_text())
        for org in ("someone-else", "../planted"):  # the second is no org name, though `config/../planted.yaml` is a file
            for code, err in commands(org):
                assert code == 1 and f"no site for {org}" in err and f"factory install {org}" in err, err
        assert reads == [] and not (home / "v1" / "config").exists()


def test_a_sign_in_error_never_holds_the_secret():
    for token in ("fake-secret-first\nfake-secret-second", "fake-secret-first\r\nfake-secret-second", "fake-secret\u2026"):
        with real_site(token, copy=True) as (reads, _):
            for code, err in commands(ORG):
                assert code == 1 and "does not hold a token" in err and "fake-secret" not in err and "\u2026" not in err, err
            assert reads and all(r.startswith("keychain: ") for r in reads)


def test_factory_lists_the_commands_and_the_stage_is_found():
    out = io.StringIO()
    assert cli.main([], out=out) == 0
    assert "\n  idea " in out.getvalue() and "\n  dump " in out.getvalue()
    assert "dropfolder" in pipeline.discover()


if __name__ == "__main__":
    bad = 0
    for name, fn in sorted(globals().items()):
        if name.startswith("test_") and callable(fn):
            try:
                fn()
                print(f"ok   {name}")
            except Exception as e:  # noqa: BLE001
                bad = 1
                print(f"FAIL {name}: {type(e).__name__}: {e} {getattr(e, '__notes__', '')}")
    sys.exit(bad)
