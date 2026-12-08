import time
from datetime import timedelta

import pytest

from pr_dash import db, derive, github, mergebot, query, render, runbot, runbot_cache, sync, tab
from pr_dash.config import Config
from pr_dash.sync import Sync
from tests.fakes import (
    T0,
    FakeClock,
    FakeGitHub,
    FakeMergebot,
    FakeReviewer,
    FakeRunbotHttp,
    insert_pr,
)
from tests.test_runbot import PA_BUNDLE, _json, _seed_bundles

ODOO, ENT = "odoo/odoo#1", "odoo/enterprise#2"
# The call that shows each refresh phase ran, the Tracked one being its nodes view.
QUEUE, TRACKED, MINE = "review_requested", "tracked", "authored_open"


def _difffile(path, body):
    return f"diff --git a/{path} b/{path}\n--- a/{path}\n+++ b/{path}\n@@ -0,0 +1 @@\n{body}"


CODE = _difffile("m/models/x.py", "+code\n")


class World:
    """A cache, the fake GitHub, Mergebot and reviewer behind it, and one clock for all."""

    def __init__(self, tmp_path):
        self.cfg = Config(github_login="me", cache_dir=tmp_path)
        self.conn = db.connect(self.cfg.db_path)
        self.clock = FakeClock()
        self.gh = FakeGitHub(self.clock)
        self.mergebot = FakeMergebot()
        self.reviewer = FakeReviewer()
        self.runbot = FakeRunbotHttp()
        self.sync = Sync(self.conn, self.cfg, self.gh, read_mergebot=self.mergebot,
                         read_queue=self.mergebot.read_queue,
                         reviewer=self.reviewer, clock=self.clock, runbot_http=self.runbot)

    def refresh(self, *, force=False, cron=False):
        return self.sync.refresh(force=force, cron=cron)

    def mine(self, *, include_dismissed=False):
        sets, _ = render.build_mine_payload(self.conn, "me", include_dismissed=include_dismissed,
                                            now=self.clock().isoformat())
        return sets

    def row(self, pr_id):
        return db.get_cached_pr(self.conn, pr_id)

    def reviewed(self):
        return [r.head_sha for r in self.reviewer.requests]


@pytest.fixture
def w(tmp_path):
    return World(tmp_path)


# --- gates and failures ------------------------------------------------------

def test_timer_ticks_search_the_queue_hourly_and_each_tab_when_stale(w):
    w.gh.add("odoo/odoo", 1, author="me")
    w.gh.add("odoo/odoo", 2, subscribed=True)

    def tick(*, cron=True, force=False):
        w.gh.calls.clear()
        w.refresh(cron=cron, force=force)
        return {c[2] if c[0] == "nodes" else c[0] for c in w.gh.calls} & {QUEUE, TRACKED, MINE}

    assert tick() == {QUEUE, TRACKED, MINE}
    assert tick() == set()
    assert tick(cron=False) == {QUEUE, TRACKED, MINE}
    # Each gate keeps a minute of slack but the tracked one, a tick lands seconds short.
    w.clock.advance(minutes=14)
    assert tick() == {MINE}
    # A one-PR refresh stamps the row without searching, so it leaves the Mine gate alone.
    w.clock.advance(minutes=10)
    w.sync.refresh_prs([("odoo/odoo", 1)])
    w.clock.advance(minutes=5)
    assert tick() == {MINE}
    w.clock.advance(minutes=30)
    assert tick() == {QUEUE, MINE}
    w.clock.advance(hours=6)
    assert tick() == {QUEUE, TRACKED, MINE}
    assert tick(force=True) == {QUEUE, TRACKED, MINE}


def test_a_tab_failure_is_a_warning_and_a_queue_failure_skips_the_tabs(w):
    w.gh.fail("manual_subscriptions")
    w.gh.fail("authored_open")
    report = w.refresh()
    assert report.warnings == ["Could not read subscriptions: manual_subscriptions: HTTP 502",
                               "Authored PR refresh failed: authored_open: HTTP 502"]
    assert report.mine_refreshed is None

    stamped = db.get_meta(w.conn, "last_refresh")
    w.gh.fail("review_requested")
    w.gh.calls.clear()
    w.clock.advance(hours=1)
    with pytest.raises(github.GithubError):
        w.refresh(force=True)
    assert [c[0] for c in w.gh.calls] == ["review_requested"]
    assert db.get_meta(w.conn, "last_refresh") == stamped


# --- archived rows -----------------------------------------------------------

def test_a_re_request_keeps_the_first_request_for_ordering(w):
    w.gh.add("odoo/odoo", 1)
    w.gh.request(ODOO, "me")
    first = w.gh.prs[ODOO].updated_at
    w.refresh()
    w.clock.advance(days=2)
    w.gh.review(ODOO, "me", state="CHANGES_REQUESTED")
    w.clock.advance(days=1)
    w.gh.request(ODOO, "me")
    w.refresh()
    row = w.row(ODOO)
    assert (row["first_review_requested_at"], row["review_requested_at"]) == (
        first, w.gh.prs[ODOO].updated_at)
    [item], _seen = render.build_payload(w.conn, "me", 30)
    assert (item["first_req_age_days"] - item["req_age_days"], item["first_review_requested_at"]) == (3, first)


def test_an_archived_row_follows_its_pr_on_github(w):
    w.gh.add("odoo/odoo", 1, requested=["me"])
    w.refresh()
    w.clock.advance(hours=1)
    w.gh.review(ODOO, "me")
    w.refresh()
    archived_at = w.row(ODOO)["archived_at"]
    assert archived_at and w.row(ODOO)["previously_reviewed"] == 1

    # Nothing moved on GitHub, so nothing is fetched beyond the activity check.
    w.gh.calls.clear()
    assert w.refresh().refreshed == 0
    assert not [c for c in w.gh.calls if c[0] == "nodes" and c[2] == "queue"]

    # A comment alone bumps updatedAt, which refetches the row in place without a push marker.
    w.clock.advance(hours=1)
    w.gh.comment(ODOO, "alice", "done, ready for r+")
    report = w.refresh()
    row = w.row(ODOO)
    assert (report.pinged, report.refreshed, report.pushed) == (1, 1, 0)
    assert (row["ping_author"], row["push_at"]) == ("alice", None)
    assert row["ping_at"] == row["updated_at"] == "2026-07-01T02:00:00Z"
    assert "ready" in row["ping_snippet"]
    assert ODOO in db.list_discussions(w.conn, "pr")

    w.clock.advance(hours=1)
    w.gh.push(ODOO, "sha2")
    w.refresh()
    row = w.row(ODOO)
    assert (row["push_at"], row["push_sha"]) == ("2026-07-01T03:00:00Z", "sha2")
    # The moved head pulls in the whole row, its diff and complexity, and it stays archived.
    assert row["head_sha"] == "sha2"
    assert db.get_diff(w.conn, "sha2") is not None
    assert db.get_complexity(w.conn, "sha2") is not None
    assert (row["archived_at"], row["previously_reviewed"]) == (archived_at, 1)

    w.clock.advance(hours=1)
    w.gh.review(ODOO, "me")
    w.refresh()
    assert (w.row(ODOO)["push_at"], w.row(ODOO)["ping_at"]) == (None, None)

    w.clock.advance(hours=1)
    w.gh.comment(ODOO, "alice", "again?")
    w.refresh()
    assert w.row(ODOO)["ping_at"]
    w.gh.close(ODOO, "MERGED")
    assert w.refresh().closed == 1
    assert (w.row(ODOO)["state"], w.row(ODOO)["ping_at"]) == ("MERGED", None)


def test_an_answer_to_my_review_reopens_the_archived_pr(w):
    w.gh.add("odoo/odoo", 1, requested=["me"])
    w.refresh()
    w.clock.advance(hours=1)
    w.gh.review(ODOO, "me")
    w.clock.advance(hours=1)
    w.gh.push(ODOO, "sha2")
    w.refresh()
    [item], _seen = render.build_payload(w.conn, "me", 30)
    # A push after my approval is not mine to act on.
    assert item["is_archived"] and "PUSH" in item["flags"]

    w.clock.advance(hours=1)
    w.gh.review(ODOO, "me", state="CHANGES_REQUESTED")
    w.clock.advance(hours=1)
    w.gh.push(ODOO, "sha3")
    w.refresh()
    [item], _seen = render.build_payload(w.conn, "me", 30)
    assert not item["is_archived"] and "PUSH" in item["flags"]

    w.clock.advance(hours=1)
    w.gh.review(ODOO, "me")
    w.clock.advance(hours=1)
    w.gh.comment(ODOO, "alice", "done, ready for r+")
    w.refresh()
    [item], _seen = render.build_payload(w.conn, "me", 30)
    assert not item["is_archived"] and "PING" in item["flags"]


def test_a_hidden_archived_pr_is_never_pinged_until_a_push_ends_the_hide(w):
    w.gh.add("odoo/odoo", 1, requested=["me"])
    w.refresh()
    w.clock.advance(hours=1)
    w.gh.review(ODOO, "me")
    w.refresh()
    db.set_mark(w.conn, "hide", ODOO, "sha1", "t")
    w.clock.advance(hours=1)
    w.gh.comment(ODOO, "alice", "done, ready for r+")
    assert w.refresh().pinged == 0
    assert w.row(ODOO)["ping_at"] is None
    assert list(db.marks(w.conn, "hide")) == [ODOO]

    w.clock.advance(hours=1)
    w.gh.push(ODOO, "sha2")
    w.refresh()
    assert db.marks(w.conn, "hide") == {}


# --- reviewed Branch set halves ----------------------------------------------

def test_a_reviewed_half_of_an_active_set_is_kept_and_primed(w):
    w.gh.add("odoo/odoo", 1, requested=["me"])
    w.gh.add("odoo/enterprise", 2, requested=["me"])
    w.refresh()
    w.clock.advance(hours=1)
    w.gh.review(ENT, "me")
    w.gh.comment(ENT, "someone", "why?")
    assert w.refresh().primed == 1
    assert w.row(ENT)["archived_at"] is None
    assert ENT in db.list_discussions(w.conn, "pr")

    # Unchanged with its comments cached, the half is kept without being re-persisted.
    assert w.refresh().primed == 0
    assert w.row(ENT)["archived_at"] is None
    assert w.refresh(force=True).primed == 1

    # The node's timeline window can lose my review, which must not make the row deletable.
    w.gh.prs[ENT].reviews.clear()
    w.gh.push(ENT, "sha2")
    assert w.refresh().primed == 1
    assert (w.row(ENT)["head_sha"], w.row(ENT)["previously_reviewed"]) == ("sha2", 1)


def test_priming_an_archived_half_keeps_it_archived(w):
    w.gh.add("odoo/enterprise", 2, requested=["me"])
    w.refresh()
    w.clock.advance(hours=1)
    w.gh.review(ENT, "me")
    w.refresh()
    archived_at = w.row(ENT)["archived_at"]
    assert archived_at

    # Its partner reaches the queue, so the half joins an active set and is primed.
    w.gh.add("odoo/odoo", 1, requested=["me"])
    w.clock.advance(hours=1)
    w.gh.comment(ENT, "someone", "why?")
    assert w.refresh().primed == 1
    assert w.row(ENT)["archived_at"] == archived_at


def test_a_half_the_migration_left_unfetched_is_primed_once(w):
    insert_pr(w.conn, ENT, fetched_at=db.UNFETCHED)
    w.gh.add("odoo/enterprise", 2, comments=[{"author": "x", "at": T0, "body": "b"}],
             commits=["[FIX] m: fix"])
    w.gh.add("odoo/odoo", 1, requested=["me"])
    assert w.refresh().primed == 1
    assert (w.row(ENT)["commits"], w.row(ENT)["commit_count"]) == (
        '[{"sha": "00000000", "headline": "[FIX] m: fix", "body": ""}]', 1)
    assert w.refresh().primed == 0


def test_the_queue_orders_requests_by_time_and_a_pair_by_its_earliest_half(w):
    insert_pr(w.conn, "odoo/odoo#1", head_branch="a", requested="2026-07-01T20:00:00Z")
    insert_pr(w.conn, "odoo/odoo#2", head_branch="b", requested="2026-07-01T08:00:00Z")
    insert_pr(w.conn, "odoo/odoo#3", head_branch="p", requested="2026-07-01T22:00:00Z")
    insert_pr(w.conn, "odoo/enterprise#4", head_branch="p", requested="2026-07-01T06:00:00Z")
    items, _seen = render.build_payload(w.conn, "me", 30)
    assert [(i["id"], i["review_requested_at"]) for i in items] == [
        ("odoo/odoo#3", "2026-07-01T06:00:00Z"),
        ("odoo/odoo#2", "2026-07-01T08:00:00Z"),
        ("odoo/odoo#1", "2026-07-01T20:00:00Z"),
    ]


def test_a_queue_rows_thread_signals_follow_its_discussion(w):
    w.gh.add("odoo/odoo", 1, requested=["me"],
             comments=[{"author": "robodoo", "at": T0, "body": "staged"}],
             reviews=[{"id": "RJ", "author": "jov", "state": "COMMENTED", "at": T0, "commit": "s"},
                      {"author": "clbr", "state": "APPROVED", "at": T0, "commit": "s"},
                      {"author": "me", "state": "PENDING", "at": T0, "commit": "s"}],
             threads=[{"id": "T1", "path": "a.py", "comments": [
                 {"author": "jov", "at": T0, "body": "why?", "review": "RJ"},
                 {"author": "me", "at": T0, "body": "because"}]}])

    def look():
        w.clock.advance(minutes=1)
        w.refresh()
        items[:], seen = render.build_payload(w.conn, "me", 30)
        render.commit_seen_baseline(w.conn, seen, w.clock().isoformat())
        row = w.row(ODOO)
        return (row["unresolved_threads"], row["awaiting_my_reply"], row["my_pending_review"],
                items[0]["since_last_look"])

    items = []

    assert look() == (1, 0, 1, [])
    w.gh.reply(ODOO, "T1", "jov", "still why?")
    assert look() == (1, 1, 1, ["reply"])
    w.gh.react(ODOO, "T1", "me")
    assert look()[:2] == (1, 0)
    assert tab.get_comments(w.cfg, "odoo#1")["discussion"][-1]["threads"][0]["comments"][-1][
        "reactions"] == [{"content": "THUMBS_UP", "users": ["me"]}]
    w.gh.reply(ODOO, "T1", "jov", "and now?")
    assert look()[:2] == (1, 1)
    w.gh.reply(ODOO, "T1", "me", "fixed")
    assert look()[:2] == (1, 0)
    w.gh.resolve(ODOO, "T1")
    assert look()[:2] == (0, 0)

    # The envelope review is dropped, the bodiless approval kept, the bot flagged.
    discussion = tab.get_comments(w.cfg, "odoo#1", include_bots=True)["discussion"]
    assert discussion == items[0]["discussion"]
    assert discussion[0]["entry"]["member"] == "odoo"
    assert [(g["kind"], g["entry"] and (g["entry"]["author"], g["entry"]["is_bot"],
                                        g["entry"]["is_pending"]))
            for g in discussion] == [
        ("issue", ("robodoo", True, False)), ("review", ("clbr", False, False)),
        ("review", ("me", False, True)), ("orphan", None)]


# --- Companions --------------------------------------------------------------

def test_a_companion_attaches_to_every_half_on_its_branch(w):
    for repo, number, branch in (("odoo/odoo", 1, "feat-x"), ("odoo/enterprise", 2, "feat-x"),
                                 ("odoo/odoo", 3, "other")):
        w.gh.add(repo, number, author="jdoe", head_branch=branch, requested=["me"])
    # Its author is not part of the match, migrations are often written by someone else.
    w.gh.add("odoo/upgrade", 900, head_branch="feat-x", head_sha="usha", author="someone-else")

    assert w.refresh().companions == 2
    for pr_id in (ODOO, ENT):
        row = db.get_companion(w.conn, pr_id)
        assert (row["repo"], row["number"], row["state"]) == ("odoo/upgrade", 900, "OPEN")
    assert db.get_companion(w.conn, "odoo/odoo#3") is None
    assert {r["id"] for r in db.list_prs(w.conn)} == {ODOO, ENT, "odoo/odoo#3"}


def test_an_unreachable_or_disabled_companion_repo_is_reported_as_unsearched(w):
    w.gh.add("odoo/odoo", 1, requested=["me"], head_branch="feat-x", patch=CODE)
    w.gh.add("odoo/upgrade", 900, head_branch="feat-x")
    w.gh.fail("open_prs_by_head_branch")
    w.refresh()
    # The prompt may only call a migration absent when one was actually looked for.
    assert w.reviewer.requests[0].companion_repo == ""
    assert db.get_companion(w.conn, ODOO) is None

    w.cfg.companion.enabled = False
    w.gh.calls.clear()
    w.refresh()
    assert "open_prs_by_head_branch" not in [c[0] for c in w.gh.calls]


def test_an_archived_prs_stored_migration_is_rechecked_not_searched(w):
    w.gh.add("odoo/odoo", 1, requested=["me"], head_branch="feat-x")
    w.gh.add("odoo/enterprise", 9, requested=["me"], head_branch="old-feat")
    w.gh.add("odoo/upgrade", 800, head_branch="old-feat", head_sha="osha")
    w.refresh()
    w.clock.advance(hours=1)
    w.gh.review("odoo/enterprise#9", "me")
    w.refresh()
    w.gh.close("odoo/upgrade#800", "MERGED")
    w.gh.calls.clear()
    w.refresh()

    assert [c[2] for c in w.gh.calls if c[0] == "open_prs_by_head_branch"] == [["feat-x"]]
    row = db.get_companion(w.conn, "odoo/enterprise#9")
    assert (row["number"], row["state"]) == (800, "MERGED")


# --- Mine and the history import ---------------------------------------------

def test_mine_keeps_resolved_members_and_stops_reading_their_final_page(w):
    for repo, number in (("odoo/odoo", 10), ("odoo/upgrade", 20)):
        w.gh.add(repo, number, author="me", head_branch="master-x-6396725-andg")
    w.mergebot.pages = {"odoo/odoo#10": "blocked"}
    w.refresh(cron=True)
    w.refresh(cron=True)
    assert sorted(w.mergebot.reads) == ["odoo/odoo#10", "odoo/upgrade#20"]

    # Both left the open search and closed, the Mergebot telling Merged from closed.
    w.gh.close("odoo/odoo#10")
    w.gh.close("odoo/upgrade#20")
    w.mergebot.pages = {"odoo/odoo#10": "merged", "odoo/upgrade#20": "closed"}
    w.refresh(force=True)
    w.refresh(force=True)
    assert sorted(w.mergebot.reads) == ["odoo/odoo#10"] * 2 + ["odoo/upgrade#20"] * 2
    assert [(s["key"], s["band"], [(m["num"], m["state"]) for m in s["members"]])
            for s in w.mine()] == [
        ("master-x-6396725-andg", "done", [(10, "MERGED"), (20, "CLOSED")])]


def test_mine_stores_each_open_prs_commits_behind_base(w):
    for repo, number, behind in (("odoo/odoo", 10, 12), ("odoo/enterprise", 20, None)):
        w.gh.add(repo, number, author="me", head_branch="master-x-andg", behind=behind)
    w.gh.add("odoo/upgrade", 30, author="me", head_branch="master-x-andg", behind=5)
    w.refresh()
    w.gh.close("odoo/upgrade#30", "MERGED")
    w.refresh(force=True)
    # The merged PR is not compared, and the failed compare stores no count.
    assert w.gh.calls[-1] == ("behind_by", [("odoo/odoo", "18.0", "sha1"),
                                            ("odoo/enterprise", "18.0", "sha1")])
    assert dict(w.conn.execute("SELECT id, behind FROM mine").fetchall()) == {
        "odoo/odoo#10": 12, "odoo/enterprise#20": None, "odoo/upgrade#30": None}
    assert [m.get("behind") for m in query.mine_compact(w.mine()[0])["members"]] == [12, None, None]


def test_queued_members_get_their_dashboard_spot_and_a_mergebot_link(w):
    for repo, number in (("odoo/odoo", 10), ("odoo/enterprise", 20), ("odoo/upgrade", 30)):
        w.gh.add(repo, number, author="me", head_branch="master-x-6396725-andg")
    w.mergebot.pages = {"odoo/odoo#10": "blocked", "odoo/upgrade#30": "unmanaged"}
    w.refresh(cron=True)
    assert w.mergebot.queue_reads == 0

    batch = "https://runbot.odoo.com/runbot/batch/1"
    w.mergebot.pages = {"odoo/odoo#10": "ready", "odoo/enterprise#20": "staged"}
    w.mergebot.queue = {
        "odoo/odoo#10": mergebot.QueueSpot("master", position=3, awaiting=5, split_prs=2,
                                           running=True),
        "odoo/enterprise#20": mergebot.QueueSpot("master", staging_url=batch,
                                                 staged="Staged at 12:00Z", running=True),
    }
    w.clock.advance(hours=1)
    w.refresh(cron=True)
    members = {m["id"]: m for m in w.mine()[0]["members"]}
    assert [members[i]["staging_url"] for i in members] == [None, batch, None]
    assert members["odoo/odoo#10"]["staging_hint"].startswith(
        "master: #3 of 5 awaiting, after 2 PRs in splits, a staging is running (as of ")
    assert [members[i]["mergebot_url"] for i in members] == [
        "https://mergebot.odoo.com/odoo/odoo/pull/10",
        "https://mergebot.odoo.com/odoo/enterprise/pull/20", None]

    # A dashboard read disagreeing with the PR page shows no spot rather than a wrong one.
    w.mergebot.pages["odoo/odoo#10"] = "staged"
    w.clock.advance(hours=1)
    w.refresh(cron=True)
    assert w.mine()[0]["members"][0]["staging_hint"] is None


def test_a_manual_refresh_picks_up_a_review_submitted_after_the_timer_tick(w):
    w.gh.add("odoo/odoo", 1, author="me")
    w.refresh(cron=True)
    drafted = w.clock().strftime("%Y-%m-%dT%H:%M:%SZ")
    w.clock.advance(minutes=3)
    # The draft comment keeps its earlier stamp once the review is submitted.
    w.gh.prs[ODOO].threads.append({"id": "T1", "path": "a.py", "comments": [
        {"author": "clbr", "at": drafted, "body": "why?", "review": "R1"}]})
    w.gh.review(ODOO, "clbr", state="COMMENTED", body="Pretty solid")
    w.clock.advance(minutes=5)
    w.refresh()
    assert {c["author"] for c in db.list_discussions(w.conn, "mine")[ODOO]} == {"clbr"}


def test_mine_hangs_confirmed_forward_ports_under_their_source(w):
    src_id = "odoo/odoo#290657"
    source = w.gh.add("odoo/odoo", 290657, author="me",
                      head_branch="saas-19.1-l10n_ar-company-arca-6470810-andg")
    w.refresh()
    w.gh.close(src_id)
    source.cross_refs = [("odoo/odoo", 291857, "fw-bot"), ("odoo/enterprise", 133776, "me"),
                         ("odoo/odoo", 291981, "fw-bot"), ("odoo/odoo", 291000, "fw-bot")]
    body = "The new company now gets the contact's responsibility.\r\n\r\ntask-6470810\n\n"
    w.gh.add("odoo/odoo", 291857, state="CLOSED", base="20.0",
             body=body + "Forward-Port-Of: odoo/odoo#290657")
    w.gh.add("odoo/odoo", 291981, base="master",
             body=body + "Forward-Port-Of: odoo/odoo#291857\nForward-Port-Of: odoo/odoo#290657")
    w.gh.add("odoo/odoo", 291000, body="Forward-Port-Of: odoo/odoo#280000")
    w.mergebot.pages = {src_id: "merged", "odoo/odoo#291857": "merged",
                        "odoo/odoo#291981": "blocked"}

    def fetched():
        return [sorted(n for _, n in c[1]) for c in w.gh.calls
                if c[0] == "nodes" and c[2] == "mine"]

    w.gh.calls.clear()
    w.refresh(force=True)
    # Only bot cross-references are candidates, and only a matching Forward-Port-Of line joins.
    assert fetched() == [[290657], [291000, 291857, 291981]]
    [s] = w.mine()
    [member] = s["members"]
    assert (s["band"], s["fyi"], [(f["base"], f["ref"], f["state"]) for f in member["fw"]]) == (
        "open", ["source merged", "fw 1/2 merged"],
        [("20.0", "odoo#291857", "MERGED"), ("master", "odoo#291981", "OPEN")])

    # Linked Forward-ports ride in the members' batch from then on.
    w.gh.calls.clear()
    w.refresh(force=True)
    assert fetched()[0] == [290657, 291857, 291981]


def test_the_history_import_dismisses_resolved_sets_once(w):
    w.gh.add("odoo/odoo", 100, author="me", head_branch="master-live")
    w.gh.add("odoo/odoo", 10, author="me", state="CLOSED", head_branch="19.0-old")
    w.gh.add("odoo/odoo", 290657, author="me", state="CLOSED", head_branch="saas-19.1-arca",
             cross_refs=[("odoo/odoo", 291981, "fw-bot")])
    w.gh.add("odoo/odoo", 291981, base="master", body="Forward-Port-Of: odoo/odoo#290657")
    w.mergebot.pages = {"odoo/odoo#100": "blocked", "odoo/odoo#10": "merged",
                        "odoo/odoo#290657": "merged", "odoo/odoo#291981": "blocked"}
    w.refresh()

    w.gh.calls.clear()
    report = w.sync.import_history()
    assert (report.closed, report.forward_ports, report.dismissed, report.left_open,
            report.unread) == (2, 1, 1, 1, 0)
    # Closed PRs are fetched through the narrow history batches, never the Mine ones.
    assert {c[2] for c in w.gh.calls if c[0] == "nodes"} == {"history"}
    # The Chain with an open Forward-port stays visible, the pre-existing open set is untouched.
    assert [(s["key"], s["band"]) for s in w.mine()] == [
        ("master-live", "needs"), ("saas-19.1-arca", "open")]
    assert [(s["key"], s["band"]) for s in w.mine(include_dismissed=True)] == [
        ("master-live", "needs"), ("saas-19.1-arca", "open"), ("19.0-old", "done")]

    before = [tuple(r) for r in w.conn.execute("SELECT * FROM mine ORDER BY id")]
    w.gh.calls.clear()
    assert w.sync.import_history() is None
    assert [tuple(r) for r in w.conn.execute("SELECT * FROM mine ORDER BY id")] == before
    assert w.gh.calls == []


def test_a_failed_history_import_stores_nothing_and_can_rerun(w):
    w.gh.add("odoo/odoo", 10, author="me", state="CLOSED", cross_refs=[("odoo/odoo", 11, "fw-bot")])
    w.gh.add("odoo/odoo", 11, state="CLOSED", body="Forward-Port-Of: odoo/odoo#10")
    w.mergebot.pages = {"odoo/odoo#10": "merged", "odoo/odoo#11": "merged"}
    # The source batch succeeds and the Forward-port batch fails, so a partial write would show.
    w.gh.fail("nodes", lambda refs, view: refs == [("odoo/odoo", 11)])
    with pytest.raises(github.GithubError):
        w.sync.import_history()
    assert (db.list_mine(w.conn, include_dismissed=True),
            db.get_meta(w.conn, "mine_history_imported")) == ([], None)

    w.gh.fail("nodes", lambda *args: False)
    w.sync.import_history()
    assert [(r["id"], r["source_id"], r["dismissed_at"] is not None)
            for r in db.list_mine(w.conn, include_dismissed=True)] == [
        ("odoo/odoo#10", None, True), ("odoo/odoo#11", "odoo/odoo#10", False)]


# --- backfill and tracking by hand ------------------------------------------

def test_backfill_archives_past_reviews_and_leaves_live_rows_to_the_refresh(w):
    def reviewed(state, at="2026-06-01T00:00:00Z"):
        return [{"author": "me", "state": state, "at": at, "commit": "sha1"}]

    w.gh.add("odoo/odoo", 1, reviews=reviewed("COMMENTED") + reviewed("APPROVED", T0))
    w.gh.add("odoo/odoo", 2, author="me", reviews=reviewed("COMMENTED"))
    w.gh.add("odoo/odoo", 3, requested=["me"])
    w.gh.add("odoo/odoo", 4, state="MERGED", reviews=reviewed("CHANGES_REQUESTED"))
    w.refresh()
    w.gh.review("odoo/odoo#3", "me")
    insert_pr(w.conn, "odoo/odoo#4", archived_at=T0)

    report = w.sync.backfill(since=None, limit=1000)
    assert (report.added, report.updated, report.skipped, report.self_authored,
            report.no_review) == (1, 1, 1, 1, 0)
    # Keyed by my latest review, which stands for when the PR left my queue.
    row = w.row("odoo/odoo#1")
    assert (row["archived_at"], row["previously_reviewed"], row["state"]) == (T0, 1, "OPEN")
    assert (w.row("odoo/odoo#3")["archived_at"], w.row("odoo/odoo#4")["state"]) == (None, "MERGED")
    assert {pr_id: [r["state"] for r in rows if r["name"] == "me"]
            for pr_id, rows in db.list_reviewers(w.conn).items()} == {
        "odoo/odoo#1": ["APPROVED"], "odoo/odoo#3": ["PENDING"],
        "odoo/odoo#4": ["CHANGES_REQUESTED"]}
    assert w.row("odoo/odoo#2") is None


def test_backfilled_rows_fetch_their_discussion_a_batch_a_refresh(w, monkeypatch):
    monkeypatch.setattr(sync, "_PRIME_BATCH", 2)
    for n in (1, 2, 3):
        w.gh.add("odoo/odoo", n, state="MERGED",
                 reviews=[{"author": "me", "state": "APPROVED", "at": T0, "commit": "sha1"}])
        w.gh.comment(f"odoo/odoo#{n}", "alice", "thanks")
    assert w.sync.backfill(since=None, limit=1000).added == 3
    # Gone from GitHub, so it is tried once and never holds a batch slot again.
    insert_pr(w.conn, "odoo/odoo#9", archived_at=T0, fetched_at=db.UNFETCHED)

    assert sum(w.refresh().refreshed for _ in range(3)) == 3
    assert w.refresh().refreshed == 0
    assert sorted(db.list_discussions(w.conn, "pr")) == ["odoo/odoo#1", "odoo/odoo#2", "odoo/odoo#3"]
    assert w.row("odoo/odoo#9")["fetched_at"] != db.UNFETCHED
    assert all(w.row(f"odoo/odoo#{n}")["archived_at"] == T0 for n in (1, 2, 3))


def test_tracking_by_hand_fills_rows_at_once_and_outlives_a_github_failure(w):
    w.gh.add("odoo/odoo", 1, title="[FIX] x")
    refs = [("odoo/odoo", 1), ("odoo/odoo", 9)]
    assert w.sync.track(refs) == ["odoo/odoo#1", "odoo/odoo#9"]
    assert w.sync.fetch_tracked(refs) == ["odoo/odoo#1"]
    assert db.get_tracked(w.conn, "odoo/odoo#1")["title"] == "[FIX] x"

    db.set_mark(w.conn, "dismiss_tracked", "odoo/odoo#1", None, T0)
    w.gh.fail("nodes")
    assert w.sync.track([("odoo/odoo", 1)]) == []
    with pytest.raises(github.GithubError):
        w.sync.fetch_tracked([("odoo/odoo", 1)])
    assert db.marks(w.conn, "dismiss_tracked") == {}


def test_a_pr_in_two_tabs_shares_one_discussion_swept_once_it_leaves_them_all(w):
    mine = w.gh.add("odoo/odoo", 1, author="me", subscribed=True, requested=["me"])
    other = w.gh.add("odoo/odoo", 2, subscribed=True)
    for pr in (mine, other):
        w.gh.comment(pr.id, "jov-odoo", "Why here?")
    w.refresh()

    def stored():
        return sorted(r["pr_id"] for r in w.conn.execute("SELECT pr_id FROM comment"))

    tracked = {t["id"]: t for t in render.build_tracked_payload(w.conn)[0]}
    [s] = w.mine()
    assert stored() == [ODOO, "odoo/odoo#2"]
    assert [g["entry"]["body"] for g in tracked[ODOO]["discussion"]] == [
        g["entry"]["body"] for g in s["discussion"]] == ["Why here?"]

    # Untracked, #2 is in no tab and #1 stays for Mine.
    for pr in (mine, other):
        pr.subscribed = False
        db.remove_tracked(w.conn, pr.id)
    w.refresh()
    assert stored() == [ODOO]


def test_refreshing_one_pr_refetches_its_branch_set_in_each_tab_holding_it(w):
    w.gh.add("odoo/odoo", 1, requested=["me"])
    w.gh.add("odoo/enterprise", 2, requested=["me"])
    for repo, number in (("odoo/odoo", 10), ("odoo/upgrade", 20)):
        w.gh.add(repo, number, author="me", head_branch="master-x-andg")
    w.gh.add("odoo/odoo", 40, subscribed=True)
    w.refresh()
    w.clock.advance(minutes=4)
    w.gh.review(ENT, "clbr", state="COMMENTED", body="Why here?")
    w.gh.calls.clear()
    w.mergebot.reads.clear()

    report = w.sync.refresh_prs([("odoo/odoo", 1), ("odoo/odoo", 10), ("odoo/odoo", 9)])
    assert (report.refreshed, report.unknown, report.warnings) == (
        {"queue": [ODOO, ENT], "mine": ["odoo/odoo#10", "odoo/upgrade#20"]}, ["odoo/odoo#9"], [])
    # No search or sweep, and the unchanged heads keep their cached diffs.
    assert w.gh.calls == [("nodes", [("odoo/odoo", 1), ("odoo/enterprise", 2)], "queue"),
                          ("nodes", [("odoo/odoo", 10), ("odoo/upgrade", 20)], "mine"),
                          ("behind_by", [("odoo/odoo", "18.0", "sha1"),
                                         ("odoo/upgrade", "18.0", "sha1")])]
    assert sorted(w.mergebot.reads) == ["odoo/odoo#10", "odoo/upgrade#20"]
    assert [(c["author"], c["body"]) for c in db.list_discussions(w.conn, "pr")[ENT]] == [
        ("clbr", "Why here?")]

    # A tab failure or a PR GitHub no longer serves is a warning, the other tabs still refetched.
    w.gh.fail("nodes", lambda refs, view: view == "tracked")
    del w.gh.prs[ENT]
    report = w.sync.refresh_prs([("odoo/odoo", 40), ("odoo/odoo", 1)])
    assert (report.refreshed, report.warnings) == ({"queue": [ODOO]}, [
        "GitHub returned no Review queue state for odoo/enterprise#2",
        "Tracked refresh failed: nodes: HTTP 502"])


# --- diffs and the AI pass ---------------------------------------------------

def test_an_oversized_file_is_stubbed_and_the_code_around_it_kept(w):
    # The odoo#277589 shape, one data file over diff_max_lines on its own.
    w.gh.add("odoo/odoo", 277589, requested=["me"], files=["a", "b"],
             patch=_difffile("m/data/res.city.csv", "+row\n" * 12_000) + CODE)
    w.refresh()
    row = db.get_diff(w.conn, "sha1")
    assert CODE in row["patch_text"]
    assert "+row" not in row["patch_text"]
    assert "pull/277589/files#diff-" in row["patch_text"]
    assert row["truncated"] == 1


def test_the_ai_pass_gates_on_the_compacted_diff_and_skips_manual_reviews(w):
    w.cfg.ai.review_max_diff_chars = 1500
    w.gh.add("odoo/odoo", 1, requested=["me"], head_branch="one", head_sha="sha1",
             patch=_difffile("m/i18n/fr.po", "+msgid\n" * 400) + CODE)
    w.gh.add("odoo/odoo", 2, requested=["me"], head_branch="two", head_sha="sha2",
             patch=_difffile("m/models/y.py", "+code\n" * 400))
    w.gh.add("odoo/odoo", 3, requested=["me"], head_branch="three", head_sha="sha3", patch=CODE)
    # A hand-written review counts whatever context it was stored against.
    db.upsert_ai_review(w.conn, "sha3", "other-sha", "Read it myself.", "[]", "major", "t",
                        source="manual")
    w.refresh()
    # #1 is over budget on translations alone, which the prompt never sees, #2 genuinely is.
    assert w.reviewed() == ["sha1"]
    assert "fr.po" in w.reviewer.requests[0].diff


def test_a_failing_review_backs_off_then_gives_up(w):
    w.gh.add("odoo/odoo", 1, requested=["me"], patch=CODE)
    w.reviewer.failures["sha1"] = "cli-missing"
    w.refresh()
    # An absent CLI is the batch's problem, not the PR's, so no attempt is charged.
    assert db.get_ai_attempt(w.conn, "sha1", "", "") is None

    w.reviewer.failures["sha1"] = "timeout"
    asked = []
    for minutes in (0, 0, 61, 180, 62, 60_000):
        w.clock.advance(minutes=minutes)
        w.refresh()
        asked.append(len(w.reviewer.requests))
    # One hour after the first failure, four after the second, never after the third.
    assert asked == [2, 2, 3, 3, 4, 4]
    row = db.get_ai_attempt(w.conn, "sha1", "", "")
    assert (row["attempts"], row["last_error"]) == (3, "timeout")


def test_a_review_that_succeeds_after_a_failure_clears_it(w):
    w.gh.add("odoo/odoo", 1, requested=["me"], patch=CODE)
    w.reviewer.failures["sha1"] = "nonzero"
    w.refresh()
    del w.reviewer.failures["sha1"]
    w.clock.advance(minutes=61)
    w.refresh()
    assert db.get_ai_attempt(w.conn, "sha1", "", "") is None
    assert db.get_ai_review(w.conn, "sha1")["verdict"] == "looks-good"


def test_the_cron_cap_takes_the_cheapest_first_and_the_rest_next_tick(w):
    w.cfg.ai.cron_max_reviews = 1
    w.gh.add("odoo/odoo", 1, requested=["me"], head_branch="one", head_sha="big",
             patch=_difffile("m/models/x.py", "+code\n" * 200))
    w.gh.add("odoo/odoo", 2, requested=["me"], head_branch="two", head_sha="small", patch=CODE)
    w.refresh(cron=True)
    assert w.reviewed() == ["small"]
    w.clock.advance(hours=1)
    w.refresh(cron=True)
    assert w.reviewed() == ["small", "big"]


def test_a_new_companion_rekeys_the_review_and_rides_in_the_prompt(w):
    w.gh.add("odoo/odoo", 1, requested=["me"], head_branch="feat-x", patch=CODE)
    w.refresh()
    assert w.reviewer.requests[0].companion is None

    # The first review was told nothing carried the data across, so it no longer satisfies.
    w.gh.add("odoo/upgrade", 900, head_branch="feat-x", head_sha="usha",
             patch=_difffile("migrations/m/pre-migrate.py", "+util.merge_module\n"))
    w.refresh()
    req = w.reviewer.requests[1]
    assert (req.companion.number, req.companion_repo) == (900, "odoo/upgrade")
    assert "pre-migrate.py" in req.companion.diff
    assert db.get_ai_review(w.conn, "sha1", "", "usha") is not None
    w.refresh()
    assert len(w.reviewer.requests) == 2


def test_each_half_is_reviewed_against_the_others_and_the_sets_companion(w):
    for pr_id, sha in ((ODOO, "sha1"), (ENT, "sha2"), ("odoo/design-themes#3", "sha3")):
        insert_pr(w.conn, pr_id, head_branch="feat-x", head_sha=sha)
        db.upsert_diff(w.conn, sha, _difffile("m/models/x.py", f"+{sha}\n"), False, "t")
    # Stored on one half only, the Companion still belongs to the whole set.
    db.upsert_companion(w.conn, "odoo/design-themes#3", {
        "repo": "odoo/upgrade", "number": 900, "url": "u", "title": "mig",
        "author": "x", "state": "OPEN", "is_draft": 0, "head_branch": "feat-x",
        "head_sha": "usha", "fetched_at": "t",
    })

    reqs, ctx = w.sync._build_review_queue({ODOO, ENT, "odoo/design-themes#3"})
    assert ctx == {"sha1": ("sha2+sha3", "usha"), "sha2": ("sha1+sha3", "usha"),
                   "sha3": ("sha1+sha2", "usha")}
    odoo = next(r for r in reqs if r.head_sha == "sha1")
    assert [(h.number, h.diff.splitlines()[-1]) for h in odoo.context] == [
        (2, "+sha2"), (3, "+sha3")]


# --- runbot snapshots ---------------------------------------------------------

def _red(build_id: int) -> dict:
    return {"id": build_id, "parent_id": False, "trigger": "Enterprise Tests",
            "description": False, "log_files": [], "logs": [], "children": [], "build_time": 0,
            "local_state": "done", "local_result": "ko", "global_state": "done",
            "global_result": "ko"}


def _child(build_id: int, **values) -> dict:
    return {"id": build_id, "relation": "child", "orphan_result": False, "local_state": "done",
            "children": [], "logs": [], "log_files": [], **values}


def _runbot_check(pr, name: str, state: str, build_id: int) -> None:
    pr.checks[name] = state
    pr.check_urls[name] = f"https://runbot.odoo.com/runbot/batch/7/build/{build_id}"


def _runbot(w) -> dict[str, list[dict]]:
    rows = db.list_mine(w.conn)
    batches = derive.runbot_batches(rows, db.list_mine_mergebot(w.conn),
                                    db.get_runbot_snapshots(w.conn))
    return {r["id"]: [t for b in batches for t in b["triggers"] if r["id"] in t["prs"]]
            for r in rows}


def test_red_runbot_checks_are_snapshotted_once_per_build(w):
    odoo, ent = (w.gh.add(repo, n, author="me", head_branch="master-x-andg")
                 for repo, n in (("odoo/odoo", 1), ("odoo/enterprise", 2)))
    closed = w.gh.add("odoo/odoo", 3, author="me")
    for pr in (odoo, ent):
        _runbot_check(pr, "ci/runbot", "FAILURE", 100)
    _runbot_check(odoo, "ci/style", "FAILURE", 101)
    # GitHub's error state is a red check too.
    _runbot_check(ent, "ci/l10n", "ERROR", 102)
    _runbot_check(ent, "ci/upgrade", "SUCCESS", 105)
    # The page lists the runbot checks it requires, `ci/runbot` failing, the style one overridden.
    w.mergebot.pages[odoo.id] = mergebot.MergebotState("blocked", checks=[
        mergebot.Check("ci/runbot", "fail", "", overridden=False, overridden_by=None),
        mergebot.Check("ci/style", "ok", "Overridden by @me", overridden=True, overridden_by="me")])
    still_testing = _child(1031, description="Test post install", local_state="testing",
                           local_result="ok")
    failed = _child(1032, description="Test at install", local_result="ko",
                    logs=next(b["logs"] for b in _json("builds.json") if b["id"] == 128064843))
    w.runbot.builds = {100: _red(100), 102: _red(102), 103: _red(103) | {
        "local_result": "ok", "children": [still_testing, failed]}}
    # A snapshot no check names any more is dropped once it is a few days old.
    db.upsert_runbot_snapshot(w.conn, "build:555", "", "2026-06-20T00:00:00+00:00", [], None,
                              retry=False)

    w.refresh()
    assert "build:555" not in db.get_runbot_snapshots(w.conn)
    w.gh.close(closed.id)
    _runbot_check(closed, "ci/runbot", "FAILURE", 104)
    w.refresh(force=True)

    # Shared by both members and read once, the overridden, green and closed checks cost nothing.
    assert w.runbot.calls == ["api build/100", "api build/102"]
    assert [(t["name"], t["verdict"], t["previous"]) for t in _runbot(w)[odoo.id]] == [
        ("ci/runbot", "red", None)]
    # The Mine payload draws each build once per runbot batch, the overridden style check left out.
    [branch_set] = [s for s in w.mine() if s["key"] == "master-x-andg"]
    assert [(b["batch_id"], [(t["name"], t["prs"]) for t in b["triggers"]])
            for b in branch_set["runbot"]] == [
        (7, [("ci/runbot", [odoo.id, ent.id]), ("ci/l10n", [ent.id])])]

    w.gh.push(odoo.id, "sha2")
    _runbot_check(odoo, "ci/runbot", "FAILURE", 103)
    w.refresh(force=True)
    assert [(t["build_id"], t["previous"]) for t in _runbot(w)[odoo.id]] == [(103, "red")]
    assert [t["build_id"] for t in _runbot(w)[ent.id]] == [100, 102]

    # A tree with a child still testing is read again each tick until it is done.
    w.runbot.calls = []
    w.refresh(force=True)
    still_testing["local_state"] = "done"
    w.refresh(force=True)
    w.refresh(force=True)
    assert w.runbot.calls == ["api build/103"] * 2
    [tests] = _runbot(w)[odoo.id][0]["failures"]
    assert tests["test"].startswith("l10n_account_edi_ubl_cii_tests: TestUBLBE")


def test_runbot_outcomes_are_recorded_and_never_abort_the_refresh(w):
    pr = w.gh.add("odoo/odoo", 1, author="me")
    _runbot_check(pr, "ci/runbot", "FAILURE", 100)
    w.runbot.builds = {100: _red(100)}

    def tick() -> tuple[list[str | None], list[str]]:
        w.runbot.calls = []
        report = w.refresh(force=True)
        assert report.mine_refreshed == 1
        return [t["error"] for t in _runbot(w)[pr.id]], w.runbot.calls

    for _ in range(runbot.REQUESTS_PER_HOUR):
        db.claim_runbot_request(w.conn, w.clock(), runbot.REQUESTS_PER_HOUR,
                                runbot.REQUESTS_PER_DAY)
    assert tick() == (["deferred"], [])
    w.clock.advance(hours=1)
    assert tick() == ([None], ["api build/100"])

    # A missing build and a payload the client cannot read are final, they are not fetched again.
    _runbot_check(pr, "ci/missing", "FAILURE", 999)
    _runbot_check(pr, "ci/broken", "FAILURE", 998)
    w.runbot.builds[998] = _red(998) | {"trigger": False}
    assert tick() == ([None, "build not found", "'bool' object has no attribute 'replace'"],
                      ["api build/999", "api build/998"])
    assert tick()[1] == []

    # An unreachable runbot is tried again after 15, 30 then 60 minutes, and that try is final.
    _runbot_check(pr, "ci/down", "FAILURE", 997)
    w.runbot.down = True
    calls = []
    for wait in (0, 0, 15, 30, 60, 240):
        w.clock.advance(minutes=wait)
        errors, made = tick()
        calls.append(len(made))
    assert (calls, errors[-1]) == ([1, 0, 1, 1, 1, 0], "fetch failed: Connection refused")


def test_get_runbot_serves_a_branch_set_and_a_bundle(w):
    odoo, ent = (w.gh.add(repo, n, author="me", head_branch="master-x-andg")
                 for repo, n in (("odoo/odoo", 1), ("odoo/enterprise", 2)))
    for pr in (odoo, ent):
        _runbot_check(pr, "ci/runbot", "FAILURE", 100)
    _runbot_check(ent, "ci/l10n", "FAILURE", 102)
    w.runbot.builds = {100: _red(100), 102: _red(102)}
    for _ in range(runbot.REQUESTS_PER_HOUR):
        db.claim_runbot_request(w.conn, w.clock(), runbot.REQUESTS_PER_HOUR,
                                runbot.REQUESTS_PER_DAY)
    w.refresh()

    def get(ref):
        return runbot_cache.get_runbot(w.cfg, ref, http=w.runbot, clock=w.clock)

    # The deferred snapshots are fetched once the cap allows, the build shared once.
    w.clock.advance(hours=1)
    by_pr = get("enterprise#2")
    assert (by_pr["ref"], by_pr["requests"]) == ("master-x-andg", 2)
    [batch] = by_pr["batches"]
    assert (batch["batch_id"], batch["prs"]) == (7, [odoo.id, ent.id])
    assert [(t["name"], t["build_id"], t["prs"], t["error"]) for t in batch["triggers"]] == [
        ("ci/runbot", 100, [odoo.id, ent.id], None), ("ci/l10n", 102, [ent.id], None)]
    assert get("odoo#1")["requests"] == 0
    # A PR ref Mine does not hold is a miss, never a bundle name.
    w.runbot.calls = []
    with pytest.raises(tab.NoMatch, match="No Authored PR matches 'odoo#999'"):
        get("odoo#999")
    assert w.runbot.calls == []

    _seed_bundles(w.runbot)
    walk = get(PA_BUNDLE)
    # The bundle, its batches, the tree, and the ruff output of the red style check.
    assert (walk["requests"], [b["bundle"] for b in walk["batches"]]) == (4, [PA_BUNDLE])
    assert len(walk["batches"][0]["triggers"]) == 16
    assert get(PA_BUNDLE)["requests"] == 0
    # Past the Mine staleness the batch is checked, and an unchanged one reads no tree.
    w.clock.advance(minutes=w.cfg.thresholds.mine_staleness_minutes)
    assert get(PA_BUNDLE)["requests"] == 2
    assert (get("l10n_pa_edi")["count"], get("l10n_pa_edi")["candidates"]) == (0, [])
    w.clock.advance(minutes=w.cfg.thresholds.mine_staleness_minutes)
    # A walk starts only when the cap leaves room for all of its fixed requests.
    w.clock.advance(hours=1)
    for _ in range(runbot.REQUESTS_PER_HOUR - runbot.BUNDLE_WALK_REQUESTS + 1):
        db.claim_runbot_request(w.conn, w.clock(), runbot.REQUESTS_PER_HOUR,
                                runbot.REQUESTS_PER_DAY)
    deferred = get(PA_BUNDLE)
    assert (deferred["error"], deferred["requests"], len(deferred["batches"])) == ("deferred", 0, 1)


def test_get_pr_carries_each_halfs_commits_and_its_runbot_batch_tally(w, monkeypatch):
    from pr_dash import mcp_server

    w.gh.add("odoo/odoo", 1, requested=["me"], commits=[f"[FIX] m: step {i}" for i in range(21)])
    ent = w.gh.add("odoo/enterprise", 2, requested=["me"],
                   commits=["[FIX] m: fix\n\nWhy it broke.", "fixup! [FIX] m: fix"])
    ent.checks["ci/runbot"] = "FAILURE"
    ent.check_urls["ci/runbot"] = "https://runbot.odoo.com/runbot/batch/2869143/build/1"
    builds = _seed_bundles(w.runbot)
    builds[2869143, "Enterprise Tests"]["children"] = [
        _child(9001, description="Test at install", local_result="ok"),
        _child(9002, description="Test post install", local_result="ko")]
    w.refresh()
    monkeypatch.setattr(mcp_server, "_cfg", w.cfg)
    monkeypatch.setattr(runbot, "UrllibHttp", lambda: w.runbot)

    odoo_half, ent_half = mcp_server.get_pr("enterprise#2")["members"]
    # Twenty commits of the 21, oldest first, with the fixup that needs squashing listed.
    assert (odoo_half["commit_count"], [c["headline"] for c in odoo_half["commits"]]) == (
        21, [f"[FIX] m: step {i}" for i in range(20)])
    assert [(c["headline"], c["body"]) for c in ent_half["commits"]] == [
        ("[FIX] m: fix", "Why it broke."), ("fixup! [FIX] m: fix", "")]
    assert odoo_half["runbot"] == {"error": "no runbot check on the PR's head"}
    # One batch read with its trees, the failing child named without reading its failures.
    assert w.runbot.calls == ["api batch/2869143"]
    tally = {t["name"]: t for t in ent_half["runbot"]["triggers"]}
    assert (len(tally), tally["Enterprise Tests"]["result"], tally["Enterprise Tests"]["children"],
            tally["Enterprise Tests"]["failed"]) == (16, "red", "1/2 sub-builds ok",
                                                     ["Test post install"])
    mcp_server.get_pr("enterprise#2")
    assert len(w.runbot.calls) == 1

    # Unread, a batch the cap keeps from runbot is an explicit error.
    for _ in range(runbot.REQUESTS_PER_HOUR):
        db.claim_runbot_request(w.conn, w.clock(), runbot.REQUESTS_PER_HOUR,
                                runbot.REQUESTS_PER_DAY)
    assert runbot_cache.batch_runbot(
        w.conn, "https://runbot.odoo.com/runbot/batch/2866696/build/1", timedelta(minutes=15),
        http=w.runbot, clock=w.clock) == {"error": "runbot cap of 30/hour or 150/day reached"}


def test_staging_hint_reads_in_local_time(monkeypatch):
    monkeypatch.setenv("TZ", "America/Los_Angeles")
    time.tzset()
    try:
        queue = {"fetched_at": "2026-10-30T23:09:00Z", "spots": {"odoo/odoo#1": {
            "branch": "master", "staging_url": "https://runbot.odoo.com/runbot/batch/1",
            "staged": "Staged at 2026-10-30 22:28:53Z for 2455s"}}}
        spot = render._queue_spot({"id": "odoo/odoo#1", "staging": "staged"}, queue)
    finally:
        monkeypatch.undo()
        time.tzset()
    assert spot["staging_hint"] == "master: Staged at 3:28pm for 40m55s (as of 4:09pm)"
    assert [render._duration(s) for s in (42, 2455, 5322)] == ["42s", "40m55s", "1h28m42s"]
