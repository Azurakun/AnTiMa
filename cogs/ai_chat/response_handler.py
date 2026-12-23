# cogs/ai_chat/response_handler.py
"""How AnTiMa answers: one path for one or several people, in servers, DMs, and when she starts a chat herself."""
import asyncio
import base64
import json
import logging
import random
import re
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import discord

from utils.ai_client import get_client, MAIN_MODEL, throttled_create
from utils.db import ai_config_collection
from utils.interactions import tracker
from utils.timezone_manager import get_local_datetime

from . import memory_handler as memory, mind, prompts
from .server_context_learner import get_server_lore
from .utils import AI_CHAT_TOOLS, _find_member, get_gif_url, identify_visual_content, perform_web_search

logger = logging.getLogger(__name__)

MAX_HISTORY = 18
MAX_MESSAGES = 3      # messages in one reply
MAX_PICTURES = 4
GIF_CHANCE = 0.3
TYPING_SECONDS = 0.03  # per character, at most 4 seconds
NEW_HERE = 3          # replies in a place during which she may show she knows someone from elsewhere


# --- Reading the chat ------------------------------------------------------

def _ago(ts: datetime) -> str:
    minutes = int((datetime.now(timezone.utc) - ts).total_seconds() // 60)
    if minutes < 2:
        return "just now"
    if minutes < 60:
        return f"{minutes} min ago"
    return f"{minutes // 60} h ago" if minutes < 48 * 60 else f"{minutes // 1440} days ago"


def _content(m, bot_user) -> str:
    """What a message says, with a word for the things that aren't text."""
    text = re.sub(rf"@{re.escape(bot_user.name)}\b", "", m.clean_content).strip()
    extras = []
    for a in m.attachments:
        kind = (a.content_type or "file").split("/")[0]
        extras.append({"image": "[picture]", "video": "[video, which you can't watch]", "audio": "[audio, which you can't hear]"}
                      .get(kind, f"[file: {a.filename}]"))
    extras += [f"[sticker: {s.name}]" for s in getattr(m, "stickers", None) or []]
    return " ".join([text, *extras]).strip() or "[only pinged you]"


def _line(m, bot_user) -> str:
    target = getattr(getattr(m.reference, "resolved", None), "author", None) if m.reference else None
    to = f", replying to {'you' if target == bot_user else target.display_name}" if target else ""
    return f"{m.author.display_name} ({_ago(m.created_at)}{to}): {_content(m, bot_user)}"


async def _encode_attachment(attachment: discord.Attachment) -> dict | None:
    if not (attachment.content_type or "").startswith("image/"):
        return None
    data = base64.b64encode(await attachment.read()).decode("utf-8")
    return {"type": "image_url", "image_url": {"url": f"data:{attachment.content_type.split(';')[0]};base64,{data}"}}


# --- The AI call -----------------------------------------------------------

async def _execute_tool(tool_name: str, args: dict) -> str:
    if tool_name == "perform_web_search":
        return await perform_web_search(args.get("query", ""))
    if tool_name == "identify_visual_content":
        return await identify_visual_content(args.get("visual_description", ""))
    return f"Unknown tool: {tool_name}"


async def _send_and_handle_tool_loop(messages: list[dict], max_loops: int = 5) -> str:
    client = get_client()
    for _ in range(max_loops):
        response = await throttled_create(lambda: client.chat.completions.create(
            model=MAIN_MODEL, messages=messages, tools=AI_CHAT_TOOLS, tool_choice="auto"))
        msg = response.choices[0].message
        if not msg.tool_calls:
            return msg.content or ""
        messages.append(msg.model_dump(exclude_none=True))

        def arguments(tc):
            try:
                return json.loads(tc.function.arguments)
            except Exception:
                return {}
        results = await asyncio.gather(*(_execute_tool(tc.function.name, arguments(tc)) for tc in msg.tool_calls))
        for tc, result in zip(msg.tool_calls, results):
            messages.append({"role": "tool", "tool_call_id": tc.id, "content": str(result)})

    response = await throttled_create(lambda: client.chat.completions.create(model=MAIN_MODEL, messages=messages))
    return response.choices[0].message.content or ""


def split_reply(text: str) -> tuple[list[str], str | None]:
    """(messages to send, GIF search words). At most MAX_MESSAGES; code and lists stay in one piece."""
    gif = re.search(r"\[GIF: (.+?)\]", text)
    text = re.sub(r"\[GIF: .+?\]", "", text)
    if "```" in text or re.search(r"^\s*(?:[-*•]|\d+[.)])\s", text, re.MULTILINE):
        parts = [re.sub(r"\s*\|\|\|\s*", "\n", text)]
    else:
        parts = re.split(r"\|\|\||\n\s*\n", text)
    parts = [re.sub(r"^\s*(?:AnTiMa|Ilune)(?: \([^)]*\))?:\s*", "", p, flags=re.IGNORECASE).strip() for p in parts]
    parts = [p for p in parts if p]
    if len(parts) > MAX_MESSAGES:
        parts = parts[:MAX_MESSAGES - 1] + [" ".join(parts[MAX_MESSAGES - 1:])]
    # shortcut: code longer than one Discord message is cut mid-block, send it as a file if people hit this
    return [p[i:i + 1990] for p in parts for i in range(0, len(p), 1990)], gif.group(1).strip() if gif else None


# --- What she knows right now ----------------------------------------------

def person_notes(s, place) -> list[str]:
    """What the notes say about one person she's talking to. s: name, person, mem, extra."""
    feeling = mind.describe((s.person.get("feelings") or {}).get(str(place.id)))
    lines = [f"- {s.name} is {mind.closeness_word(s.person, place)}."
             + (f" You feel {feeling} about them." if feeling else "")
             + (" You don't really trust them." if s.person.get("trust", 50) < 30 else "")]
    if s.mem["known"]:
        lines.append(f"  You remember: {'; '.join(s.mem['known'])}")
    if s.mem["brought_up"]:
        lines.append(f"  They just touched on something they told you before: {'; '.join(s.mem['brought_up'])}. You can talk about it "
                     "with them" + ("." if place.one_to_one else ", but others here may not know: don't say more than they just did, or where you heard it."))
    if s.mem["keeps"] and not place.one_to_one:
        lines.append(f"  You're keeping something private for them. Others read this channel: don't hint at it, and don't tell {s.name} that anyone has been asking about them.")
    if mind.known_elsewhere(s.person, place) and mind.times_here(s.person, place) < NEW_HERE:
        lines.append("  You already know them from another place. You may let it show that you know each other, but don't say where from, or anything you know from there.")
    return lines + [f"  {x}" for x in s.extra]


def build_notes(place, now, mood, me, speakers, *, text="", secrets=False, direction=()) -> str:
    where = (f"private messages with {speakers[0].name}. Only the two of you read this. Adventures (/rpg) only work in a server, not here"
             if place.id == memory.DM and speakers else "your web page, a private chat with one person" if place.id == memory.WEB
             else f"the server \"{place.name}\", in a channel others read too")
    lines = [f"It's {now:%A} {now.day} {now:%B}, {now:%H:%M}. You're in {where}.",
             f"Your mood: {mind.describe(mood) or 'ordinary'}."]
    if speakers:
        lines += ["People you're talking to:", *(x for s in speakers for x in person_notes(s, place))]
    if me["facts"]:
        lines.append("Things you've said about yourself before: " + " ".join(f["text"] for f in me["facts"][-12:]))
    opinions = mind.relevant_opinions(me["opinions"], text)
    if opinions:
        lines.append("Opinions you hold: " + "; ".join(f"{o['topic']}: {o['view']}" for o in opinions))
    if secrets:
        lines.append("You're keeping something for someone. If anyone fishes for it, you don't say what it is or whose.")
    return "[YOUR NOTES, only you see these]\n" + "\n".join(lines + [f"Right now: {d}" for d in direction]) + "\n[END OF NOTES]"


async def _about_server(place) -> str:
    if place.one_to_one:
        return ""
    lore, facts = await asyncio.gather(asyncio.to_thread(get_server_lore, place.id), memory.server_facts(place.id))
    lines = [f"From its admins: {lore['manual']}" if lore["manual"] else "",
             f"Your impression of it: {lore['learned']}" if lore["learned"] else "",
             "Things everyone here knows: " + "; ".join(facts) if facts else ""]
    lines = [x for x in lines if x]
    return "\n\n### THIS SERVER\n" + "\n".join(lines) if lines else ""


async def _chat_channels(bot, place, user_id, config):
    """guild -> its chat channel, for deciding which channels the whole server can read."""
    if place.id != memory.DM:
        ids = {str(place.id): config.get("channel")}
    else:
        shared = [str(g.id) for g in bot.guilds if g.get_member(user_id)]
        docs = await asyncio.to_thread(lambda: list(ai_config_collection.find({"_id": {"$in": shared}}, {"channel": 1})))
        ids = {d["_id"]: d.get("channel") for d in docs}
    return lambda guild: guild.get_channel(int(ids.get(str(guild.id)) or 0))


# --- Speaking --------------------------------------------------------------

async def speaker(user, extra=()) -> SimpleNamespace:
    person, now = await asyncio.gather(mind.get_person(user.id, user.display_name), asyncio.to_thread(get_local_datetime, user.id))
    return SimpleNamespace(user=user, name=user.display_name, person=person, now=now, extra=list(extra), mem=None, text="")


async def _history(channel, bot_user, new, hidden_ids) -> list:
    """Messages before the new ones, oldest first, without other people's secrets."""
    skip, last = {m.id for m in new} | hidden_ids, max((m.id for m in new), default=None)
    found = [m async for m in channel.history(limit=MAX_HISTORY + len(new))]
    return [m for m in reversed(found) if m.id not in skip and (last is None or m.id < last)][-MAX_HISTORY:]


async def speak(cog, channel, place, config, speakers, new, *, task="", direction=(), must_ping=None):
    """Writes and sends one reply (or opening). Returns (sent messages, her text)."""
    bot_user = cog.bot.user
    ids = [s.user.id for s in speakers]
    chat_channel_of = await _chat_channels(cog.bot, place, ids[0] if ids else 0, config)
    hidden_ids = await memory.secret_message_ids(place, ids)
    mems, history, mood, me, secrets, server = await asyncio.gather(
        asyncio.gather(*(memory.recall(s.user.id, place, channel, s.text, bot=cog.bot, chat_channel_of=chat_channel_of,
                                       hidden_places=mind.hidden_from(s.person, place.id)) for s in speakers)),
        _history(channel, bot_user, new, hidden_ids), mind.get_mood(place), mind.get_self(),
        memory.keeps_secrets(place, ids), _about_server(place))
    for s, mem in zip(speakers, mems):
        s.mem = mem

    hers = [m for m in history if m.author == bot_user]
    direction = list(direction)
    if hers and hers[-1].clean_content.rstrip().endswith("?"):
        direction.append("your last message was a question, so don't ask one this time.")
    now = speakers[0].now if speakers else await asyncio.to_thread(get_local_datetime, 0)
    notes = build_notes(place, now, mood, me, speakers, text="\n".join(s.text for s in speakers), secrets=secrets, direction=direction)
    body = task or "New messages:\n" + "\n".join(_line(m, bot_user) for m in new) + "\n\nWrite what you send now, only the message itself."

    pictures = [a for m in new for a in m.attachments if (a.content_type or "").startswith("image/")][:MAX_PICTURES]
    messages = [{"role": "system", "content": prompts.SYSTEM_PROMPT + server}]
    messages += [{"role": "assistant", "content": m.clean_content} if m.author == bot_user
                 else {"role": "user", "content": _line(m, bot_user)} for m in history if m.clean_content or m.attachments]
    messages.append({"role": "user", "content": [{"type": "text", "text": f"{notes}\n\n{body}"},
                                                 *[p for p in await asyncio.gather(*map(_encode_attachment, pictures)) if p]]})

    async with channel.typing():
        parts, gif = split_reply(await _send_and_handle_tool_loop(messages))

    def ping(match):
        member = _find_member(channel.guild, match.group(1).strip()) if place.id != memory.DM else None
        return member.mention if member else match.group(1).strip()
    parts = [re.sub(r"\[MENTION: (.+?)\]", ping, p) for p in parts]
    if parts and must_ping and must_ping.mention not in " ".join(parts):
        parts[0] = f"{must_ping.mention} {parts[0]}"

    sent = []
    for part in parts:
        async with channel.typing():
            await asyncio.sleep(min(len(part) * TYPING_SECONDS, 4))
            sent.append(await channel.send(part, allowed_mentions=discord.AllowedMentions(everyone=False, roles=False)))
    if sent and gif and random.random() < GIF_CHANCE:
        url = await get_gif_url(cog.http_session, gif)
        if url:
            await channel.send(url)

    for s in speakers:
        if s.mem["from_elsewhere"] or mind.times_here(s.person, place) < NEW_HERE:
            others = mind.known_elsewhere(s.person, place)
            if sent and others:
                await mind.add_link(s.person, place, others, sent)
                cog.linked.add(s.user.id)
    return sent, " / ".join(parts)


async def _react(message, emoji) -> None:
    try:
        await message.add_reaction(emoji)
    except discord.HTTPException:  # not a usable emoji, no permission, or the message is gone
        pass


def _talk_lines(messages, bot_user, sent=()) -> list[dict]:
    return ([{"user_id": m.author.id, "name": m.author.display_name, "text": _content(m, bot_user), "id": m.id} for m in messages]
            + [{"user_id": None, "name": "AnTiMa", "text": m.content, "id": m.id} for m in sent])


async def _join_check(cog, channel, place, messages) -> dict:
    authors = {m.author.id for m in messages}
    history, mood, me = await asyncio.gather(
        _history(channel, cog.bot.user, messages, await memory.secret_message_ids(place, authors)), mind.get_mood(place), mind.get_self())
    text = "\n".join(m.clean_content for m in messages)
    return await mind.ask_json(prompts.JOIN_CHECK.format(
        self=prompts.SHORT_SELF, mood=mind.describe(mood) or "ordinary",
        opinions="; ".join(f"{o['topic']}: {o['view']}" for o in mind.relevant_opinions(me["opinions"], text)) or "nothing special",
        chat="\n".join(f"{m.author.display_name}: {_content(m, cog.bot.user)}" for m in history[-8:]) or "(nothing)",
        new="\n".join(_line(m, cog.bot.user) for m in messages)))


def _energy(s) -> str | None:
    """A line for the notes when she's nearly out of energy for someone today."""
    left = mind.replies_left(s.person, s.now)
    if left == 1:
        last = s.person.get("goodnight")
        return (f"You can barely keep your eyes open: this is your last message to {s.name} for today. Say you're off to sleep (or to rest, if "
                f"it's daytime) and will talk tomorrow, in your own words." + (f" Last time you said \"{last}\", so say it differently." if last else ""))
    if 1 < left <= mind.SLEEPY_FROM:
        return "You're getting sleepy, and it shows in this message: you yawn, or lose the thread, or type sloppily. Keep it short. Don't say goodnight yet."
    return None


async def answer_batch(cog, channel, messages, direct: set[int]) -> None:
    """Answers what was just said in a channel, if there's a reason to.
    direct: ids of the messages that were meant for her (ping, reply, DM, her name)."""
    try:
        place = memory.place_of(channel, messages[-1].author)
        config = {} if place.id == memory.DM else await asyncio.to_thread(ai_config_collection.find_one, {"_id": str(place.id)}) or {}
        speakers = {m.author.id: m.author for m in messages}
        speakers = {uid: await speaker(user) for uid, user in speakers.items()}
        for s in speakers.values():
            s.text = "\n".join(_content(m, cog.bot.user) for m in messages if m.author.id == s.user.id)
        meant = {m.author.id for m in messages if m.id in direct}
        direction, must_answer = [], set()

        for uid, s in list(speakers.items()):
            if uid in cog.linked and await mind.drop_links(cog.bot, s.person, s.name, place, s.text):
                must_answer.add(uid)
                direction.append(f"you just acted as if you knew {s.name}, they didn't like it, and you deleted what you wrote. Say a short, casual sorry to them, "
                                 "without saying what for or explaining. From now on they're someone you only know from here.")
            if not s.person.get("links"):
                cog.linked.discard(uid)
            if uid in must_answer or mind.awake_for(s.person, s.now):
                continue
            if uid in meant and await mind.in_trouble(s.person, s.text):
                direction.append(f"you were asleep, but {s.name} may be in real danger. You're wide awake now. Tell them first what to do right away.")
                continue
            if uid in meant:
                await _react([m for m in messages if m.author.id == uid][-1], random.choice("😴💤🌙"))
            del speakers[uid]

        messages = [m for m in messages if m.author.id in speakers]
        meant &= set(speakers)
        if not messages:
            return
        if not meant and not must_answer:
            if channel.id != config.get("channel") or not config.get("group_chat_enabled", True):
                return
            verdict = await _join_check(cog, channel, place, messages)
            if verdict.get("do") == "react" and verdict.get("emoji"):
                await _react(messages[-1], str(verdict["emoji"]))
            if verdict.get("do") != "reply":
                return
            direction.append("nobody asked you; you're joining in because you want to. One short message.")

        goodnight = set()
        for uid in meant - must_answer:
            tired = _energy(speakers[uid])
            if tired:
                speakers[uid].extra.append(tired)
                if mind.replies_left(speakers[uid].person, speakers[uid].now) == 1:
                    goodnight.add(uid)

        tracker.begin(channel, [(s.user, sum(m.author.id == uid for m in messages)) for uid, s in speakers.items()],
                      "chat_group" if len(speakers) > 1 else "chat", "direct" if meant else "joined")
        sent, text = await speak(cog, channel, place, config, list(speakers.values()), messages, direction=direction)
        if not sent:
            return
        for uid, s in speakers.items():
            await mind.met(s.person, s.name, place)
            if uid in meant:
                await mind.use_reply(s.person, s.now, goodnight=text[:200] if uid in goodnight else None)
        cog.note_talk(channel, place, _talk_lines(messages, cog.bot.user, sent),
                      memory.is_open(channel, channel.guild.get_channel(int(config.get("channel") or 0))) if place.id != memory.DM else False)
    except Exception:
        logger.exception("Could not answer")
