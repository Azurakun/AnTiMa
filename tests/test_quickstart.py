"""Freeform game setup: request detection, setup drafts, the confirm rule, and the thread conversation."""
import asyncio
import json
from contextlib import asynccontextmanager
from types import SimpleNamespace

import pytest

from cogs.rpg_system import prompts
from cogs.rpg_system import quickstart as qs

REQUEST = (
    "Let's play roleplaying games. We'll play as Azura, a high school student from Japan who suddenly got "
    "teleported to a medieval world full of magic and swords, carrying a military backpack and a custom USP "
    "with a silencer. Write it like a novel in third person, with dialogue. Do not overdo the story, I will "
    "decide what's next."
)


# --- Detection --------------------------------------------------------------------

def test_detects_freeform_game_requests_but_not_chat():
    assert qs.looks_like_rpg_setup(REQUEST)
    assert not qs.looks_like_rpg_setup("let's play later?")  # too short to be a setup
    assert not qs.looks_like_rpg_setup("What did everyone think of the new episode? " * 4)


# --- Drafts -----------------------------------------------------------------------

def test_parses_json_inside_fences_and_rejects_garbage():
    assert qs.parse_setup_json('```json\n{"title": "X"}\n```') == {"title": "X"}
    assert qs.parse_setup_json("Sure! {\"title\": \"Y\"} Hope that helps") == {"title": "Y"}
    assert qs.parse_setup_json("no json here") is None
    assert qs.parse_setup_json("[1, 2]") is None


def test_normalize_fills_defaults_and_caps_questions():
    s = qs.normalize_setup({"questions": ["a", "b", "c", "d"], "starting_gear": ["Rations", {"name": "USP"}],
                            "character": {"hp": "9999"}})
    assert s["questions"] == ["a", "b", "c"]
    assert s["starting_gear"] == [{"name": "Rations", "description": ""}, {"name": "USP", "description": ""}]
    assert s["character"]["hp"] == 999
    assert s["character"]["pronouns"] == "They/Them"
    assert s["user_confirmed"] is False


def test_starts_only_after_approving_a_seen_draft_with_no_questions():
    ready = qs.normalize_setup({"title": "Ready"})
    asking = qs.normalize_setup({"questions": ["He or she?"]})
    approval = qs.normalize_setup({"user_confirmed": True})
    assert qs.should_start(ready, approval)
    assert not qs.should_start(asking, approval)       # open questions must be answered first
    assert not qs.should_start(None, approval)         # nothing has been shown yet
    assert not qs.should_start(ready, qs.normalize_setup({}))


def test_profile_keeps_gear_on_the_character():
    s = qs.normalize_setup({"character": {"name": "Azura", "class": "Gunslinger", "hp": 110},
                            "starting_gear": [{"name": "Custom USP", "description": "Silenced pistol"}]})
    p = qs.build_profile(s)
    assert p["name"] == "Azura" and p["hp"] == p["max_hp"] == 110
    assert p["starting_gear"] == [{"name": "Custom USP", "description": "Silenced pistol"}]
    assert p["stats"]  # falls back to Freelancer stats for a custom class


def test_style_rules_reach_the_system_prompt_before_the_turn_context():
    text = prompts.build_system_prompt({"style_rules": ["Narrate in third person."]}, "TURN CONTEXT")
    assert "Narrate in third person." in text
    assert text.index("PLAYER'S STORY PREFERENCES") < text.index("TURN CONTEXT")
    assert "PLAYER'S STORY PREFERENCES" not in prompts.build_system_prompt({}, "TURN CONTEXT")


def test_opening_prompt_includes_protagonist_and_situation():
    s = qs.normalize_setup({"character": {"name": "Azura", "pronouns": "He/Him"}, "opening": "A forest clearing."})
    text = qs.build_opening_prompt(s)
    assert "Azura (He/Him)" in text and "A forest clearing." in text


# --- Thread conversation ------------------------------------------------------------

class FakeMessage:
    _next = 100

    def __init__(self, content=None, embed=None, view=None):
        FakeMessage._next += 1
        self.id = FakeMessage._next
        self.content, self.embed, self.view = content, embed, view

    async def edit(self, **kwargs):
        self.view = kwargs.get("view", self.view)


class FakeThread:
    id = 777
    mention = "<#777>"

    def __init__(self):
        self.sent = []
        self.name = None

    async def send(self, content=None, embed=None, view=None):
        msg = FakeMessage(content, embed, view)
        self.sent.append(msg)
        return msg

    async def fetch_message(self, mid):
        return next(m for m in self.sent if m.id == mid)

    async def add_user(self, user):
        pass

    async def edit(self, name=None, **kwargs):
        self.name = name

    @asynccontextmanager
    async def typing(self):
        yield


class FakeSessions:
    def __init__(self):
        self.docs = {}

    def insert_one(self, doc):
        self.docs[doc["thread_id"]] = dict(doc)

    def find_one(self, query, *args, **kwargs):
        doc = self.docs.get(query["thread_id"])
        return json.loads(json.dumps(doc, default=str)) if doc else None

    def update_one(self, query, update):
        self.docs[query["thread_id"]].update(update["$set"])


@pytest.fixture
def rig(monkeypatch):
    thread = FakeThread()
    channel = SimpleNamespace(create_thread=None)

    async def create_thread(**kwargs):
        return thread

    channel.create_thread = create_thread
    sessions = FakeSessions()
    drafts = []  # model replies, in order
    started = []

    monkeypatch.setattr(qs, "rpg_sessions_collection", sessions)
    monkeypatch.setattr(qs, "ai_config_collection", SimpleNamespace(find_one=lambda q: {"rpg_channel_id": 1}))

    async def fake_analyze(conversation):
        return qs.normalize_setup(drafts.pop(0))

    monkeypatch.setattr(qs, "analyze", fake_analyze)

    async def process_turn(thread_, prompt, **kwargs):
        started.append(prompt)

    from cogs.rpg_system.engine import RPGEngine
    engine = SimpleNamespace(bot=SimpleNamespace(get_channel=lambda cid: channel), process_turn=process_turn,
                             new_session_doc=RPGEngine.new_session_doc)
    manager = qs.QuickstartManager(engine)
    owner = SimpleNamespace(id=42, name="azura_player", mention="<@42>")
    guild = SimpleNamespace(id=9)
    return manager, thread, sessions, drafts, started, owner, guild


def reply(thread, content, author_id=42):
    return SimpleNamespace(content=content, author=SimpleNamespace(id=author_id), channel=thread)


def test_asks_then_assumes_then_starts_only_on_approval(rig):
    manager, thread, sessions, drafts, started, owner, guild = rig

    # 1. First draft has a question (mixed pronouns in the request).
    drafts.append({"title": "Azura Abroad", "character": {"name": "Azura"},
                   "assumptions": ["Azura is 17."], "questions": ["Is Azura he or she?"]})
    asyncio.run(manager.begin(guild, owner, REQUEST))
    session = sessions.docs[thread.id]
    assert session["status"] == qs.SETUP_STATUS
    assert asyncio.run(manager.confirm(thread)).startswith("There are still open questions")
    assert not started

    # 2. The player answers; the redraft has no questions, so it is shown and waits for approval.
    drafts.append({"title": "Azura Abroad", "character": {"name": "Azura", "pronouns": "He/Him"},
                   "style_rules": ["Narrate in third person."], "assumptions": ["Azura is 17."]})
    asyncio.run(manager.handle_message(reply(thread, "He"), sessions.find_one({"thread_id": thread.id})))
    assert not started
    last = thread.sent[-1]
    assert last.embed is not None and "What I assumed" in [f.name.split(" ", 1)[1] for f in last.embed.fields]

    # 3. Approval by text starts the game with the draft the player saw.
    drafts.append({"user_confirmed": True})
    asyncio.run(manager.handle_message(reply(thread, "looks good, start"), sessions.find_one({"thread_id": thread.id})))
    session = sessions.docs[thread.id]
    assert session["status"] == "active"
    assert session["style_rules"] == ["Narrate in third person."]
    assert session["player_stats"]["42"]["pronouns"] == "He/Him"
    assert thread.name == "Azura Abroad"
    assert len(started) == 1 and "PROTAGONIST:** Azura (He/Him)" in started[0]


def test_other_people_cannot_steer_the_setup(rig):
    manager, thread, sessions, drafts, started, owner, guild = rig
    drafts.append({"title": "T"})
    asyncio.run(manager.begin(guild, owner, REQUEST))
    before = len(thread.sent)
    asyncio.run(manager.handle_message(reply(thread, "make it a romance", author_id=99), sessions.find_one({"thread_id": thread.id})))
    assert len(thread.sent) == before  # ignored: no new draft, no model call
    assert not started


def test_without_rpg_channel_it_explains_instead_of_failing(rig, monkeypatch):
    manager, thread, sessions, drafts, started, owner, guild = rig
    manager.bot = SimpleNamespace(get_channel=lambda cid: None)
    result_thread, error = asyncio.run(manager.begin(guild, owner, REQUEST))
    assert result_thread is None and "/config rpg" in error
