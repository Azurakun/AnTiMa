"""Command Center statistics on an in-memory database (skipped without mongomock)."""
from datetime import datetime, timedelta

import pytest

mongomock = pytest.importorskip("mongomock")

from utils import dashboard_stats as ds  # noqa: E402


@pytest.fixture
def db(monkeypatch):
    now = datetime(2026, 12, 13, 12, 0)
    monkeypatch.setattr(ds, "utcnow", lambda: now)
    d = mongomock.MongoClient()["antima_test"]

    def ev(uid, ts, feature="chat", um=1, bm=1, guild="1", reply=2000):
        d["interaction_events"].insert_one({
            "ts": ts, "user_id": uid, "display_name": uid.title(), "guild_id": guild, "guild_name": "Cafe",
            "channel_id": "10", "channel_name": "general", "feature": feature, "source": "server",
            "user_msgs": um, "bot_msgs": bm, "actions": 0, "first_reply_ms": reply if bm else None, "command": None})

    ev("alice", now - timedelta(days=1))
    ev("alice", now - timedelta(days=3))
    ev("bob", now - timedelta(hours=2), bm=0)           # AnTiMa never replied
    ev("bob", now - timedelta(days=40))                 # earlier period
    ev("cara", now - timedelta(hours=1), guild="2")
    # 23:30 UTC on Dec 12 is Dec 13 06:30 in UTC+07:00
    ev("dan", datetime(2026, 12, 12, 23, 30))
    d["interaction_users"].insert_one({"_id": "alice", "first_seen": now - timedelta(days=3), "locale": "id",
                                       "guilds": {"1": {"name": "Cafe"}}})
    return d


def test_overview_counts_and_compares(db):
    o = ds.overview(db, 30, "+00:00")
    h = o["headline"]
    assert (h["exchanges"], h["members"], h["user_msgs"], h["bot_msgs"], h["unanswered"]) == (5, 4, 5, 4, 1)
    assert h["answer_rate"] == 80.0 and h["median_reply_ms"] == 2000
    assert h["change"]["exchanges"] == 400.0  # 5 now vs 1 in the previous 30 days
    assert h["new_members"] == 1
    assert o["retention"] == {"members": 4, "returning": 1}  # only alice came back on another day
    assert [f["feature"] for f in o["features"]] == ["chat"]


def test_days_and_hours_follow_the_viewers_time_zone(db):
    utc = {r["day"]: r["exchanges"] for r in ds.overview(db, 30, "+00:00")["daily"]}
    jakarta = ds.overview(db, 30, "+07:00")
    local = {r["day"]: r["exchanges"] for r in jakarta["daily"]}
    assert utc["2026-12-12"] == 2 and local["2026-12-12"] == 1  # dan's message moves to the 13th
    assert jakarta["heatmap"][6][6] == 2  # Sunday 06:00 local: 1 message + 1 reply


def test_server_filter_and_bad_time_zone(db):
    assert ds.overview(db, 30, "+00:00", guild_id="2")["headline"]["members"] == 1
    assert ds.clean_tz("+07:00; drop") == "+00:00"
