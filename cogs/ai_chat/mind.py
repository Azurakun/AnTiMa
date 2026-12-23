# cogs/ai_chat/mind.py
"""AnTiMa's inner life: her moods, how she feels about each person, her opinions, who doesn't want to be
recognised where, and how much energy she has left for someone today.

Documents
- antima_mind: "mood:<place>" (one per server, one per DM) and "self" (opinions and facts about herself)
- antima_people: one per member (_id = Discord id): closeness, trust, feelings per place, replies used today
"""
import asyncio
import logging
import re
import uuid
from datetime import datetime, timedelta, timezone

from utils.ai_client import FAST_MODEL, get_client, throttled_create
from utils.db import antima_mind_collection, antima_people_collection
from utils.timezone_manager import get_local_datetime
from cogs.rpg_system.quickstart import parse_setup_json

from . import memory_handler as memory, prompts
from .memory_handler import Place

logger = logging.getLogger(__name__)

# --- Numbers to tune -------------------------------------------------------
DAILY_REPLIES = ((60, 100), (25, 50), (0, 20))  # (closeness from, replies a day): close friends, friends, new people
SLEEPY_FROM = 4            # yawning starts when this many replies are left; the last one is the goodnight
WAKE_HOUR = 8              # a new day starts at this hour, in the member's timezone
TROUBLE_CHECKS = 5         # messages after the goodnight that are still checked for an emergency
BATCH_WAIT, BATCH_MAX = 4, 20       # seconds she waits for someone to finish typing, and at most
REFLECT_AFTER, REFLECT_LINES = 30, 24  # quiet seconds, or lines, before a conversation is written up
QUIET_FROM, QUIET_TO = 23, 8        # she doesn't start chats between these hours
MOOD_HALF_LIFE = 3.0       # hours until a feeling is half as strong
CLOSENESS_PER_DAY = 8      # so nobody becomes a close friend in an afternoon
LINK_CHECKS, LINK_HOURS = 3, 24     # how long she watches whether being recognised was welcome

GOOD = ("happy", "excited", "playful", "content", "touched", "proud", "grateful")
NEUTRAL = ("calm", "curious", "thoughtful", "bored", "tired", "embarrassed", "nervous")
BAD = ("sad", "worried", "lonely", "jealous", "disappointed", "annoyed", "angry", "hurt")
FEELINGS = GOOD + NEUTRAL + BAD


def utcnow() -> datetime:
    return datetime.now(timezone.utc)


def _aware(ts):
    return ts.replace(tzinfo=timezone.utc) if ts and ts.tzinfo is None else ts


def _num(value, low, high, default=0):
    try:
        return max(low, min(high, int(float(value))))
    except (TypeError, ValueError):
        return default


def _text(value, limit=160) -> str:
    return " ".join(str(value or "").split())[:limit]


async def ask_json(prompt: str, max_tokens: int = 60) -> dict:
    """A small question to the fast model. {} when it fails, so callers fall back to doing nothing."""
    try:
        response = await throttled_create(lambda: get_client().chat.completions.create(
            model=FAST_MODEL, messages=[{"role": "user", "content": prompt}], max_tokens=max_tokens, temperature=0.2))
        return parse_setup_json(response.choices[0].message.content or "") or {}
    except Exception as e:
        logger.warning(f"Small AI check failed: {e}")
        return {}


# --- Feelings --------------------------------------------------------------

def strength_now(doc: dict | None, now=None) -> int:
    """How strong a feeling still is: it halves every MOOD_HALF_LIFE hours."""
    if not doc or not doc.get("feeling") or not doc.get("at"):
        return 0
    hours = max(0.0, ((now or utcnow()) - _aware(doc["at"])).total_seconds() / 3600)
    return round(doc.get("strength", 0) * 0.5 ** (hours / MOOD_HALF_LIFE))


def next_feeling(old: dict | None, new: dict, now=None) -> dict | None:
    """The feeling after a conversation. A strong bad feeling doesn't flip into a good one at once:
    it only gets weaker first. None when nothing changed."""
    now = now or utcnow()
    feeling = str((new or {}).get("feeling") or "").strip().lower()
    if feeling not in FEELINGS:
        return None
    left = strength_now(old, now)
    strength, reason = _num(new.get("strength"), 0, 100, 30), _text(new.get("reason"))
    if old and old.get("feeling") in BAD and feeling not in BAD and left >= 50:
        return {"feeling": old["feeling"], "strength": left - 30, "reason": old.get("reason", ""), "at": now}
    return {"feeling": feeling, "strength": strength, "reason": reason, "at": now}


def describe(doc: dict | None, now=None) -> str:
    left = strength_now(doc, now)
    if left < 15:
        return ""
    degree = "a little " if left < 35 else "" if left < 65 else "very "
    return f"{degree}{doc['feeling']}" + (f" ({doc['reason']})" if doc.get("reason") else "")


async def get_mood(place: Place) -> dict | None:
    return await asyncio.to_thread(antima_mind_collection.find_one, {"_id": f"mood:{place.mood_key}"})


async def set_mood(place: Place, mood: dict) -> None:
    entry = {k: mood[k] for k in ("feeling", "strength", "reason", "at")}
    await asyncio.to_thread(
        antima_mind_collection.update_one, {"_id": f"mood:{place.mood_key}"},
        {"$set": {**entry, "kind": "mood", "place_id": place.id, "name": place.name},
         "$push": {"log": {"$each": [entry], "$slice": -200}}}, upsert=True)


# --- Herself ---------------------------------------------------------------

async def get_self() -> dict:
    doc = await asyncio.to_thread(antima_mind_collection.find_one, {"_id": "self"}) or {}
    return {"facts": doc.get("facts") or [], "opinions": doc.get("opinions") or []}


async def _save_self(doc: dict) -> None:
    await asyncio.to_thread(antima_mind_collection.update_one, {"_id": "self"},
                            {"$set": {"facts": doc["facts"][-40:], "opinions": doc["opinions"][-60:]}}, upsert=True)


def relevant_opinions(opinions: list[dict], text: str, limit: int = 4) -> list[dict]:
    """Opinions on something being talked about, then the newest ones."""
    words = set(re.findall(r"\w{4,}", text.lower()))
    about = [o for o in opinions if words & set(re.findall(r"\w{4,}", f"{o.get('topic')} {o.get('view')}".lower()))]
    return (about[-limit:] + [o for o in reversed(opinions) if o not in about])[:limit]


# --- People ----------------------------------------------------------------

async def get_person(user_id: int, name: str = "") -> dict:
    """Her notes on a member; made on first contact. Someone she already has memories of starts closer."""
    doc = await asyncio.to_thread(antima_people_collection.find_one, {"_id": user_id})
    if doc is None:
        places = {}
        for m in await asyncio.to_thread(memory._all_memories, user_id):
            places.setdefault(str(m.get("guild_id")), {"n": 0})["n"] += 1
        known = sum(p["n"] for p in places.values())
        doc = {"_id": user_id, "name": name, "closeness": min(40, 10 + 3 * known), "trust": 50, "feelings": {},
               "places": places, "hidden": [], "links": [], "ignored": 0}
        await asyncio.to_thread(antima_people_collection.update_one, {"_id": user_id},
                                {"$setOnInsert": {k: v for k, v in doc.items() if k != "_id"}}, upsert=True)
    return doc


def forget_person(user_id: int) -> None:
    """Everything she knows about how they get along. Today's reply count stays, or forgetting would refill it."""
    old = antima_people_collection.find_one({"_id": user_id}, {"replies": 1})
    if old:
        antima_people_collection.replace_one({"_id": user_id}, {k: old[k] for k in ("_id", "replies") if k in old})


def hidden_from(person: dict, place_id: int) -> set[int]:
    """Places this member doesn't want connected with this one."""
    return {b if a == place_id else a for a, b in person.get("hidden") or [] if place_id in (a, b)}


def times_here(person: dict, place: Place) -> int:
    return ((person.get("places") or {}).get(str(place.id)) or {}).get("n", 0)


def known_elsewhere(person: dict, place: Place) -> set[int]:
    """Other places she knows this member from and may show it."""
    return {int(p) for p in person.get("places") or {}} - {place.id, memory.WEB} - hidden_from(person, place.id)


def closeness_word(person: dict, place: Place) -> str:
    c = person.get("closeness", 10)
    if hidden_from(person, place.id):  # here they only met here
        c = min(c, 10 + times_here(person, place))
    return "a close friend" if c >= 60 else "a friend you're getting to know" if c >= 25 else "someone new to you"


async def met(person: dict, name: str, place: Place) -> None:
    """She talked with this member here, so they are not ignoring her."""
    now = utcnow()
    await asyncio.to_thread(antima_people_collection.update_one, {"_id": person["_id"]}, {
        "$set": {"name": name, "last_chat": now, "ignored": 0, f"places.{place.id}.at": now,
                 f"places.{place.id}.name": place.name, f"places.{place.id}.channel_id": place.channel_id},
        "$inc": {f"places.{place.id}.n": 1}})


# --- Energy: replies a day -------------------------------------------------

def _today(user_id: int, now=None) -> str:
    local = now or get_local_datetime(user_id)
    return (local - timedelta(hours=WAKE_HOUR)).strftime("%Y-%m-%d")


def replies_left(person: dict, now=None) -> int:
    used = person.get("replies") or {}
    if used.get("day") != _today(person["_id"], now):
        return daily_limit(person)
    return used.get("limit", daily_limit(person)) - used.get("count", 0)


def daily_limit(person: dict) -> int:
    return next(n for c, n in DAILY_REPLIES if person.get("closeness", 0) >= c)


def awake_for(person: dict, now=None) -> bool:
    until = _aware(person.get("awake_until"))
    return replies_left(person, now) > 0 or bool(until and until > utcnow())


async def use_reply(person: dict, now=None, goodnight: str | None = None) -> None:
    day, used = _today(person["_id"], now), person.get("replies") or {}
    if used.get("day") == day:
        update = {"$inc": {"replies.count": 1}}
    else:  # the limit is fixed for the day, so she doesn't wake up again halfway through
        update = {"$set": {"replies": {"day": day, "count": 1, "limit": daily_limit(person), "checks": 0}}}
    if goodnight:
        update.setdefault("$set", {})["goodnight"] = goodnight
    await asyncio.to_thread(antima_people_collection.update_one, {"_id": person["_id"]}, update)


async def in_trouble(person: dict, text: str) -> bool:
    """After the goodnight: is this an emergency? Then she's awake for them for an hour."""
    if (person.get("replies") or {}).get("checks", 0) >= TROUBLE_CHECKS:
        return False
    await asyncio.to_thread(antima_people_collection.update_one, {"_id": person["_id"]}, {"$inc": {"replies.checks": 1}})
    if (await ask_json(prompts.TROUBLE_CHECK.format(text=text[:800]))).get("trouble") is not True:
        return False
    person["awake_until"] = utcnow() + timedelta(hours=1)
    await asyncio.to_thread(antima_people_collection.update_one, {"_id": person["_id"]},
                            {"$set": {"awake_until": person["awake_until"]}})
    return True


# --- "Please don't know me here" -------------------------------------------

async def add_link(person: dict, place: Place, others: set[int], messages: list) -> None:
    """She may just have shown that she knows this member from other places. Kept until it's clear that's fine."""
    if others and messages:
        await asyncio.to_thread(antima_people_collection.update_one, {"_id": person["_id"]}, {"$push": {"links": {
            "place": place.id, "channel": place.channel_id, "ids": [m.id for m in messages], "others": sorted(others),
            "text": " / ".join(m.content for m in messages)[:600], "at": utcnow(), "checks": 0}}})


async def drop_links(bot, person: dict, name: str, place: Place, text: str) -> bool:
    """Did they show they'd rather not be recognised here? Then it's marked, and what she wrote about it is deleted.
    True when something was deleted, so she can say sorry."""
    fresh = utcnow() - timedelta(hours=LINK_HOURS)
    links = [k for k in person.get("links") or [] if _aware(k["at"]) > fresh]
    here = [k for k in links if k["place"] == place.id]
    if not here:
        return False
    rest = [k for k in links if k["place"] != place.id]
    answer = await ask_json(prompts.DROP_CHECK.format(name=name, hers="\n".join(f"{i}. {k['text']}" for i, k in enumerate(here, 1)), theirs=text[:800]))
    if answer.get("unwanted") is not True:
        for k in here:
            k["checks"] += 1
        person["links"] = rest + [k for k in here if k["checks"] < LINK_CHECKS]
        await asyncio.to_thread(antima_people_collection.update_one, {"_id": person["_id"]}, {"$set": {"links": person["links"]}})
        return False

    pairs = {tuple(p) for p in person.get("hidden") or []}
    pairs |= {tuple(sorted((place.id, other))) for k in here for other in k["others"]}
    person["links"], person["hidden"] = rest, [list(p) for p in sorted(pairs)]
    # The mark first: if deleting fails, she still won't mention it again.
    await asyncio.to_thread(antima_people_collection.update_one, {"_id": person["_id"]},
                            {"$set": {"links": rest, "hidden": person["hidden"]}})
    numbers = answer.get("shown") if isinstance(answer.get("shown"), list) else []
    shown = [k for i, k in enumerate(here, 1) if i in numbers]
    for k in shown:
        channel = bot.get_channel(k["channel"])
        for mid in k["ids"]:
            try:
                await channel.get_partial_message(mid).delete()
            except Exception as e:  # already gone, or the channel is
                logger.info(f"Could not delete message {mid}: {e}")
    return bool(shown)


# --- Starting chats --------------------------------------------------------

def is_quiet_hour(hour: int) -> bool:
    return hour >= QUIET_FROM or hour < QUIET_TO


def may_start_with(person: dict, now=None) -> bool:
    """At most once a day; three days' break after one unanswered try; after two she waits for them."""
    last, ignored = _aware(person.get("started_at")), person.get("ignored", 0)
    if ignored >= 2:
        return False
    return not last or (now or utcnow()) - last >= timedelta(days=3 if ignored else 1)


async def started_with(user_id: int, given_up: bool = False) -> None:
    """Counts as ignored until they talk to her again (see `met`)."""
    await asyncio.to_thread(antima_people_collection.update_one, {"_id": user_id},
                            {"$set": {"started_at": utcnow()}, "$inc": {"ignored": 2 if given_up else 1}}, upsert=True)


# --- After a conversation --------------------------------------------------

async def reflect(place: Place, lines: list[dict], public: bool = True) -> None:
    """Writes up a conversation: her mood, her feelings about the people in it, memories, opinions.
    lines: [{"user_id" (None = her), "name", "text", "id"}]. public: could the whole server read it?"""
    names = {}
    for line in lines:
        if line["user_id"] is not None:
            names[line["user_id"]] = line["name"]
    if not names:
        return
    ids = list(names)
    labels = {uid: f"P{i}" for i, uid in enumerate(ids, 1)}
    people = [await get_person(uid, names[uid]) for uid in ids]
    mood, me = await get_mood(place), await get_self()
    key = str(place.id)
    known = [d["memory"] for uid in ids for d in (await asyncio.to_thread(memory._all_memories, uid))[:40]
             if d.get("guild_id") == place.id][:40]

    out = await ask_json(prompts.REFLECT.format(
        self=prompts.SHORT_SELF, mood=describe(mood) or "ordinary",
        today=f"{(await asyncio.to_thread(get_local_datetime, ids[0])):%A %d %B %Y}",
        people="\n".join(f"- {labels[p['_id']]} ({names[p['_id']]}): closeness {p.get('closeness', 10)}/100, trust "
                         f"{p.get('trust', 50)}/100, {describe((p.get('feelings') or {}).get(key)) or 'nothing special'}" for p in people),
        known="\n".join(f"- {m}" for m in known) or "- nothing yet",
        opinions="; ".join(f"{o['topic']}: {o['view']} ({o['sure']}% sure)" for o in me["opinions"][-15:]) or "none yet",
        facts="; ".join(f["text"] for f in me["facts"][-20:]) or "nothing yet",
        feelings=", ".join(FEELINGS),
        chat="\n".join(f"{i}. {'AnTiMa' if x['user_id'] is None else labels[x['user_id']] + ' (' + x['name'] + ')'}: {x['text'][:500]}"
                       for i, x in enumerate(lines, 1))), max_tokens=900)
    if not out:
        return

    by_label = {v: k for k, v in labels.items()}
    listed = lambda k: [x for x in (out.get(k) or []) if x] if isinstance(out.get(k), list) else []  # noqa: E731
    memories = [m for m in listed("memories") if isinstance(m, dict) and m.get("who") in by_label][:4]
    # Reasons are shown to her when she talks to others here, so they stay out when the talk was private.
    discreet = not public or any(m.get("secret") for m in memories)

    changed = next_feeling(mood, out.get("mood") if isinstance(out.get("mood"), dict) else {})
    if changed:
        if discreet and not place.one_to_one:
            changed["reason"] = ""
        await set_mood(place, changed)

    for item in listed("people"):
        if not isinstance(item, dict) or item.get("who") not in by_label:
            continue
        person = next(p for p in people if p["_id"] == by_label[item["who"]])
        day = await asyncio.to_thread(_today, person["_id"])
        gained = person.get("gained") or {}
        today = gained.get("n", 0) if gained.get("day") == day else 0
        step = min(_num(item.get("closeness"), -5, 5), CLOSENESS_PER_DAY - today)
        update = {"closeness": _num(person.get("closeness", 10) + step, 0, 100),
                  "trust": _num(person.get("trust", 50) + _num(item.get("trust"), -5, 5), 0, 100),
                  "gained": {"day": day, "n": today + max(0, step)}}
        feeling = next_feeling((person.get("feelings") or {}).get(key), item)
        if feeling:
            if discreet and not place.one_to_one:
                feeling["reason"] = ""
            update[f"feelings.{key}"] = feeling
        await asyncio.to_thread(antima_people_collection.update_one, {"_id": person["_id"]}, {"$set": update})

    for m in memories:
        numbers = m.get("lines") if isinstance(m.get("lines"), list) else []
        sources = [lines[n - 1]["id"] for n in numbers if isinstance(n, int) and 0 < n <= len(lines) and lines[n - 1].get("id")]
        await memory.remember(by_label[m["who"]], place, m.get("text"), m.get("secret") is True, sources)

    if public and not place.one_to_one and not discreet:
        for fact in listed("server_facts")[:2]:
            await memory.remember_about_server(place.id, fact)

    me = await get_self()  # again: the dashboard may have changed it while the AI was thinking
    before = {"facts": list(me["facts"]), "opinions": list(me["opinions"])}
    for o in listed("opinions")[:2]:
        topic, view = (_text(o.get("topic"), 60), _text(o.get("view"))) if isinstance(o, dict) else ("", "")
        if topic and view:
            me["opinions"] = [x for x in me["opinions"] if x["topic"].lower() != topic.lower()]
            me["opinions"].append({"id": uuid.uuid4().hex[:8], "topic": topic, "view": view, "sure": _num(o.get("sure"), 0, 100, 60),
                                   "why": "" if discreet else _text(o.get("why")), "at": utcnow()})
    for fact in listed("self")[:2]:
        fact = _text(fact)
        if fact and not any(memory._same(fact, f["text"]) for f in me["facts"]):
            me["facts"].append({"id": uuid.uuid4().hex[:8], "text": fact, "at": utcnow()})
    if me != before:
        await _save_self(me)
