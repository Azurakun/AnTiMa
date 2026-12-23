# cogs/rpg_system/player_input.py
"""Splitting a player's message into what their character does and what they say to the game master
out of character (OOC), and turning an OOC note into a rule the game master keeps for the whole story."""
import re

# "username: " the cog puts in front of every message.
_PREFIX_RE = re.compile(r"^([^\s:]{1,40}): ")
# An OOC note inside brackets anywhere in the message: "((...))", "(OOC: ...)", "[OOC ...]".
_INLINE_RE = re.compile(r"\(\((.+?)\)\)|[(\[]\s*ooc\b\s*[:\-–—]?\s*(.+?)\s*[)\]]", re.I | re.S)
# A line that starts an OOC note running to the end of the message: "OOC: ...", "(OOC) ...", "// ...".
_MARK_RE = re.compile(r"^\s*(?:\(\(|\[|\()?\s*(?:ooc\b|//)\s*[:\-–—)\]]*\s*", re.I)

MAX_RULES = 12  # standing OOC rules kept per story; the oldest go first


def split_ooc(text: str) -> tuple[str, str]:
    """(in-character action, OOC note). The "username: " prefix stays on the action. Either part may be ""."""
    text = str(text or "")
    prefix = ""
    m = _PREFIX_RE.match(text)
    if m:
        prefix, text = m.group(0), text[m.end():]
    notes = []

    def take(match):
        notes.append((match.group(1) or match.group(2) or "").strip())
        return " "

    text = _INLINE_RE.sub(take, text)
    lines = text.split("\n")
    for i, line in enumerate(lines):
        mark = _MARK_RE.match(line)
        if mark:
            tail = "\n".join([line[mark.end():]] + lines[i + 1:]).strip()
            notes.append(re.sub(r"\s*(?:\)\)|[)\]])\s*$", "", tail))
            lines = lines[:i]
            break
    action = re.sub(r"[ \t]{2,}", " ", "\n".join(lines)).strip()
    note = "\n".join(n for n in notes if n).strip()
    return (prefix + action if action else ""), note


_SILENT_RE = re.compile(
    r"(?:i |he |she |they )?(?:just |only |simply |quietly )?(?:waits?|listens?|stares?|blinks?|watch(?:es)?|silence|hm+|nothing|"
    r"stays? (?:silent|quiet|still)|(?:says?|do|does) nothing)")


def without_name(action: str) -> str:
    """The action without the "username: " the cog puts in front of it."""
    return _PREFIX_RE.sub("", str(action or ""), count=1).strip()


def is_silent(action: str) -> bool:
    """Did the player deliberately do nothing ("...", "wait", "I say nothing")? A message with only an OOC note
    is not silence."""
    bare = without_name(action)
    words = re.sub(r"[^\w\s]|_", " ", bare.lower())
    return bool(bare) and (not words.strip() or bool(_SILENT_RE.fullmatch(" ".join(words.split()))))


def count_steps(action: str) -> int:
    """Roughly how many things the player's character does in this message, spoken lines aside."""
    told = re.sub(r"[\"“][^\"“”]*[\"”]", " ", without_name(action))
    return len([p for p in re.split(r"[,.;!?\n]+|\b(?:and|then)\b", told) if len(re.findall(r"\w+", p)) >= 2])


RULE_PROMPT = """A player in a role-playing story left this out-of-character note for the game master:
"{note}"

The player character is {name}.
If the note asks for something that should hold for the rest of the story (how to write it, what to show,
translate, avoid or remember, or a fact about the world or a character), rewrite it as ONE short standing
instruction to the game master, in plain English, keeping every detail the player gave. Example: "Russian lines
are followed by their English meaning in brackets, because Azura secretly understands Russian."
If the note is only about this one reply, or it is a question, answer NONE.
Answer with the instruction alone, or NONE."""


def parse_rule(reply: str) -> str:
    """The standing rule from the model's answer to RULE_PROMPT, or "" when there is none."""
    rule = str(reply or "").strip().strip('"“”').strip()
    if not rule or rule.upper().startswith("NONE") or len(rule) < 8:
        return ""
    return rule.splitlines()[0][:300].strip()


def add_rule(rules: list, rule: str, turn_id: int) -> list:
    """The rule list with a new rule added (skipping one already there), at most MAX_RULES long."""
    rules = [r for r in (rules or []) if isinstance(r, dict) and r.get("rule")]
    if not rule or any(r["rule"].lower() == rule.lower() for r in rules):
        return rules
    return (rules + [{"rule": rule, "turn_id": turn_id}])[-MAX_RULES:]


def ooc_block(note: str, name: str) -> str:
    """The OOC note as it goes into this turn's instructions to the game master."""
    if not note:
        return ""
    who = name or "the player character"
    return (f"\n**🗨️ PLAYER'S OUT-OF-CHARACTER NOTE (to you, the Game Master):** \"{note}\"\n"
            f"This is the player talking to you, not something {who} says, does or thinks, and nobody in the "
            "story hears it. Do what it asks in this reply, and if it is about how to tell the story (what to "
            "show, translate, avoid or remember), keep doing it in every reply from now on. Do not mention or "
            "acknowledge the note in the story: just follow it. Only if it asks you a question, answer it in one "
            "short line in brackets at the very start of the narrative, \"(OOC: ...)\", then go on with the "
            "story.\n")
