# cogs/rpg_system/style_check.py
"""
Finds the sentence patterns that make a story read as machine-written, so a reply can be sent back
for a rewrite of just those lines before the player sees it.

Based on writing-craft research on AI prose tells: negative parallelism ("It wasn't X. It was Y."),
mirrored reversals ("He's scared. He's never scared."), countdowns ("Not a bark. Not a growl."),
repeated sentence frames, question-then-answer beats and a set of stock phrases. Each is fine once in
a while in human writing; models use them constantly, so the checks look for the shapes models
overuse rather than for single words.
"""
import re
from difflib import SequenceMatcher

_BE = r"(?:'s|'re| is| was| are| were)"

# (name, compiled pattern, what to do instead). Patterns run on the whole text.
_REST = r"[^.!?\n]*[.!?]*[\"”]?"  # runs a match on to the end of its sentence
# Between two spoken halves: closing quote, an optional tag ("she whispered."), opening quote.
_GAP = r"[.,!?]?[\"”]?(?:\s+[^\"“”.!?\n]{1,40}[.,])?\s+[\"“]?"
_PATTERNS = [
    ("mirrored reversal",
     re.compile(rf"\b(\w+){_BE} (\w+){_GAP}\1{_BE}(?: (?:never|not)|n't) (?:\w+ )?\2\b{_REST}", re.I),
     "a character or the narration states a fact and then its reversal ('He's scared. He's never scared.')"),
    ("negative parallelism",
     re.compile(r"\b(?:it|that|this|he|she|they)(?: wasn't| was not| isn't| is not| weren't)\b[^.!?\n]{0,60}[.!?]\s+"
                r"(?:it|that|this|he|she|they)(?: was| is| were)\b" + _REST, re.I),
     "'It wasn't X. It was Y.': say what it is, once"),
    ("countdown",
     re.compile(r"(?:^|[.!?]\s+|\n)(?:Not|No) (?:a |an |the |just |even |one )?[\w' -]{1,30}[.!]\s+(?:Not|No)\b" + _REST
                + r"(?:\s+[^.!?\n]*[.!?])?"),
     "'Not X. Not Y. Z.' / 'No bark. No growl.': just state what happened"),
    ("not X, just Y",
     re.compile(r"(?:^|[.!?]\s+|\n)Not (?:a |an |the |just |quite |even )?[\w' -]{1,30}?(?: exactly)?[.,]\s+"
                r"(?:\w+\s+){0,2}?(?:Just|just|Only|only|More like|More|It was|Rather)\b" + _REST),
     "'Not X. Just Y.' / 'Not X exactly. More like Y.': say what it is, once"),
    ("not X, just Y",
     re.compile(r"(?:\bnot|n't) (?:a|an|the) [\w-]+(?: [\w-]+)?\s*[,;—–]+\s*(?:just|only|but|more like) (?:a |an |the )?[\w-]+"
                + _REST, re.I),
     "'not a spring, just a lean': say what it is, once"),
    ("question then answer",
     re.compile(r"\b(?:Why|What|How|Who)\b[^?\n\"]{0,60}\?\s+(?:Because|Simple|Easy)\b"),
     "the narration asks a question and answers it"),
]

# Stock phrases models reach for. One is a flag; they are the first thing readers notice.
_STOCK = [
    r"breath (?:I|he|she|they|you) didn'?t know",
    r"something (?:shifted|moved|changed|flickered|broke) (?:in|behind|inside|across)",
    r"(?:the )?silence (?:stretched|hung|settled|thickened)",
    r"for the first time(?: in| since| that| all)?",
    r"(?:world|forest|room|clearing|air|wind)(?: itself)? (?:seemed to )?(?:held|hold|holding) (?:its|their) breath",
    r"(?:hung|hanging|hangs) in the air",
    r"the kind of \w+ that",
    r"(?:didn'?t|did not) reach (?:his|her|their) eyes",
    r"a testament to",
    r"tapestry",
    r"(?:jaw|jaws) (?:tightened|clenched|worked|set)",
    r"knuckles (?:went |turning |turned )?(?:white|pale)",
    r"let out a (?:long |slow |shaky |deep )?breath",
    r"like a (?:wire|string|bowstring) (?:pulled|drawn) taut",
    r"which was worse than",
    # A gesture measured against what it "needed": "stirred her miso with more attention than it needed".
    r"(?:more|longer|harder|slower|tighter|louder)(?: \w+)? than (?:(?:it|the \w+|she|he|they|anyone|anything)"
    r" (?:strictly )?(?:needed|required|deserved|called for|had to)|(?:was )?(?:strictly )?necessary)",
    r"(?:carefully|deliberately|studiously|perfectly|pointedly) (?:blank|neutral|casual|even|expressionless|empty)",
    # The voice and body phrases models use hundreds of times more often than people (Antislop, 2026).
    r"voice (?:was )?(?:barely|hardly) (?:above )?a whisper",
    r"heart (?:hammered|pounded|thudded|thundered|slammed)",
    r"a (?:mix|mixture) of \w+ and \w+",
    r"the weight of (?:it all|everything|what|those words|that|his words|her words|the moment|the silence|the day)",
    r"unspoken",
]
_STOCK_RE = re.compile(r"\b(?:" + "|".join(_STOCK) + r")", re.I)

_SENTENCE_RE = re.compile(r"[^.!?\n]+[.!?]+[\"”']?")


def _sentence_around(text: str, start: int, end: int) -> str:
    """The sentence(s) containing text[start:end]."""
    left = max(text.rfind(c, 0, start) for c in ".!?\n")
    # Include the previous sentence too when the match starts right after a sentence end.
    right_candidates = [i for i in (text.find(c, end) for c in ".!?\n") if i != -1]
    right = min(right_candidates) + 1 if right_candidates else len(text)
    return text[left + 1:right].strip()


def _repeated_frames(text: str) -> list[str]:
    """Two narration sentences in a row starting with the same three words ('That was the threat. That was the promise.')."""
    found = []
    for para in text.split("\n"):
        if '"' in para or "“" in para:  # dialogue may repeat naturally
            continue
        sentences = [s.strip() for s in _SENTENCE_RE.findall(para) if s.strip()]
        for a, b in zip(sentences, sentences[1:]):
            wa, wb = a.lower().split()[:3], b.lower().split()[:3]
            if len(wa) == 3 and wa == wb:
                found.append(f"{a} {b}")
    return found


_NEVER_RE = re.compile(r"\b(?:he|she|they|it|you|i|we)(?:'s| is| was| has| had| does| did)? never (\w+)", re.I)


def _never_echoes(text: str) -> list[str]:
    """A sentence followed by 'he never <same word>' ('He don't walk away. He never walks away.'), the softer
    form of the mirrored reversal. The previous sentence may sit in the same spoken line."""
    sentences = [s.strip() for s in _SENTENCE_RE.findall(text) if s.strip()]
    found = []
    for a, b in zip(sentences, sentences[1:]):
        m = _NEVER_RE.search(b)
        if m and len(m.group(1)) >= 3:
            stem = m.group(1).lower()[:4]
            if re.search(rf"\b{re.escape(stem)}", a.lower()):
                found.append(f"{a} {b}")
    return found


_QUOTE_RE = re.compile(r"[\"“][^\"“”\n]+[\"”]")
# Marks of broken speech inside a spoken line: a stammer ("H-Hello", "Wh-what"), a dash cut-off or
# self-interruption ("They—they", "at the—"), or trailing off ("I just...").
_BREAK_RE = re.compile(r"\b([a-z]{1,3})-\1|[—–]|\.\.\.|…", re.I)
MAX_BROKEN_LINES = 3  # more than this many broken spoken lines in one reply reads as a tic


def _broken_speech(text: str) -> list[tuple[str, int]]:
    """Spoken lines broken by stammers, dashes or trailing off, when a reply has too many of them or one
    line stacks several ('They—they take people... at the—at the—'). Fear does not break every line."""
    broken = [(m.group(0), m.start(), len(_BREAK_RE.findall(m.group(0)))) for m in _QUOTE_RE.finditer(text)]
    broken = [b for b in broken if b[2]]
    if len(broken) > MAX_BROKEN_LINES:
        return [(s, pos) for s, pos, _ in broken]
    return [(s, pos) for s, pos, n in broken if n >= 3]


_ITALIC_RE = re.compile(r"(?<![*\w])\*(?!\*)([^*\n]+?)\*(?![*\w])")
# A person (pronoun or name) thinking: "Azura thought", "he realized". Not "the thought of it".
_THOUGHT_VERB_RE = re.compile(
    r"\b(?:I|[Hh]e|[Ss]he|[Yy]ou|[Tt]hey|[Ww]e|(?!(?:The|A|An|That|This|One|Second)\b)[A-Z][a-z]+) "
    r"(?:thought|wondered|realized|realised|figured|decided|told (?:him|her|my|your|them)sel(?:f|ves))\b")
_WORDS_RE = re.compile(r"[a-z']+")


def _words(s: str) -> str:
    return " ".join(_WORDS_RE.findall(s.lower()))


def _invented_thoughts(text: str, player_text: str = "") -> list[tuple[str, int]]:
    """Inner monologue the player did not write: italic thought lines ('*Oh. Right. She's never seen
    anything like this.*') and narration like 'Azura thought' / 'he realized'. Sound effects (*clink
    clink*) and single emphasised words are left alone, and so is anything taken from the player's input."""
    player = _words(player_text)
    found = []
    for m in _ITALIC_RE.finditer(text):
        inner = m.group(1).strip()
        words = _words(inner).split()
        n = len(words)
        if len(set(words)) <= 1:  # a repeated sound ("*Thk. Thk.*")
            continue
        if n >= 4 or (n >= 2 and re.search(r"[.?!]", inner)):
            if not (player and _words(inner) in player):
                found.append((m.group(0), m.start()))
    # Narration only: blank out spoken lines so "I thought you were dead" in dialogue is fine.
    narration = _QUOTE_RE.sub(lambda q: " " * len(q.group(0)), text)
    for m in _THOUGHT_VERB_RE.finditer(narration):
        sentence = _sentence_around(text, m.start(), m.end())
        if not (player and _words(sentence) in player):
            found.append((sentence, m.start()))
    return found


_UNHEARD_RE = re.compile(
    r"\b(?:said|whispered|muttered|murmured|added|called out)\s+something\b[^.!?\n\"“”]{0,40}?"
    r"\b(?:that|which|and)\s+(?:\w+\s+){0,3}?(?:made|set|sent|got|had)\b", re.I)
_TOO_FAR_RE = re.compile(r"\b(?:hear|heard|catch|caught|lost|drowned|too far|out of earshot)\b", re.I)


def _unheard_lines(text: str) -> list[tuple[str, int]]:
    """'She said something that made Chiyo snort': a reaction to words the reader never hears."""
    out = []
    for m in _UNHEARD_RE.finditer(text):
        sentence = _sentence_around(text, m.start(), m.end())
        if not _TOO_FAR_RE.search(sentence):
            out.append((sentence, m.start()))
    return out


# The narrator ruling on what a spoken line meant or who it was for ("like she was telling Azura, not them",
# "it came out friendly enough, but", "which was the tell that she was thinking"). Narration only.
_GLOSS_RE = re.compile(
    r"\b(?:like|as if|as though) (?:she|he|they|I) (?:was|were|had been) (?:telling|talking to|saying it to|speaking to|"
    r"asking|really|making sure|checking|testing|trying out)\b"
    r"|\bit came out (?:\w+ ){0,2}?(?:enough|sounding|the way)\b"
    r"|\bwhich (?:was what )?(?:she|he|they) (?:always |usually |only )?(?:did|does|do) when\b"
    r"|\bthe way (?:you'?d|you would|one would|people do|people use|people look)\b"
    r"|\b(?:people|someone|anyone|you) (?:use|uses|do|does|give|gives|make|makes) when (?:they|he|she|you)\b"
    r"|\b(?:which|that) was (?:the|her|his|their) (?:tell|sign|way of)\b"
    r"|\b(?:the|her|his|their) tell that\b"
    r"|\bthe way (?:she|he|they|people|someone|a person) (?:always |only |usually )?(?:did|does|do|looked|looks|got|gets)"
    r" (?:when|whenever|before)\b"
    r"|\b(?:she|he|they) (?:meant|didn't mean|did not mean) (?:it|that|him|her|them)\b"
    r"|\band not (?:at|to) (?:the \w+|her|him|them|me|us)\b"
    r"|\b(?:said|says|asked|added),? (?:mostly|half|more|partly) to (?:him|her|them|herself|himself|\w+)\b"
    r"|\b(?:of|like) (?:a|an|someone|somebody) (?:\w+ )?who'?d (?:already |just )?(?:decided|realised|realized|known)\b"
    r"|\b(?:expression|look|face|smile|glance|grin) that said\b"
    r"|\bthe closest thing to (?:a |an )?\w+ (?:he|she|they) (?:ever|had|would)\b"
    r"|\bwithout (?:her|him|them) (?:deciding|meaning|noticing|wanting) to\b"
    r"|\b(?:she|he|they) changed (?:her|his|their) mind\b"
    r"|\bdidn't notice or\b"
    r"|\bas if (?:she|he|they) (?:were|was) (?:confirming|checking|deciding|making sure)\b"
    r"|\bthe way (?:of )?(?:someone|a person|people|a man|a woman|a girl|a boy|anyone)\b(?: \w+){0,3}? "
    r"(?:when|whenever|whether|who)\b"
    r"|\bwhose name \w+ knew\b"
    r"|\b(?:sound|look|gesture|nod|noise|smile|shrug|glance) that meant\b"
    # habit verdicts: "the way it did when she'd decided", "the look she got when a sum wouldn't work"
    r"|\bthe way it (?:always |usually )?(?:did|does|got|gets|went|goes) when (?:she|he|they|I|you)\b"
    r"|\bthe (?:look|face|voice|tone|smile) (?:she|he|they) (?:always |usually )?(?:got|gets|had|has|used|uses|made|makes)"
    r" when\b"
    r"|\blike (?:she|he|they|I) (?:was|were) setting the words? down\b"
    r"|\bwhich (?:meant|told me|told him|told her|was how I knew) (?:it|she|he|they|that)\b"
    r"|\b(?:like|as if|as though) (?:she|he|they|I)(?:'d| had)? (?:practi[cs]ed|rehearsed|planned) (?:it|that|this)\b"
    r"|\bit came out (?:\w+ ){0,2}?(?:too|a little|a bit|more|less) \w+", re.I)
# A gesture counted out ("tapped it once against his palm", "looked back once", "knocked, once, then again").
_COUNTED_RE = re.compile(r"\b[a-z]+ed\b(?: [a-z]+){0,3},? (?:once|twice|three times)(?: more| again)?\b", re.I)
MAX_COUNTED = 1  # one counted gesture can be deliberate; two in a reply is the tic
# Script-style delivery notes before a line: 'Then, louder, to the group: "Fine."'
_DIRECTION_RE = re.compile(r"(?:^|[.!?]\s+|\n)(?:Then,? )?(?:louder|quieter|softer|lower|brighter|flatter|without looking|"
                           r"to (?:the|her|him|them)\b)[^.\n\"“]{0,40}:\s*[\"“]|(?:^|[.!?]\s+|\n)Then,[^.\n\"“]{0,40}:\s*[\"“]",
                           re.I)
# One-word echo lines that are statements: '"Luck." She said it flatly.' Short replies people give all the time
# are left alone.
_ECHO_OK = set("okay ok yes yeah no fine sure what hey right sorry really oh huh wait thanks hi hello".split())


# "That was not a laugh, that was..." / "It's not a slot machine, it's a skill." in one breath.
_FLIP_RE = re.compile(r"\b(it|that|this)(?:'s| is| was)(?: not|n't) (?:a |an |the )?[^.,;!?\"”\n]{1,40}[,;—–]\s*"
                      r"(?:it|that|this|that's|it's)(?:'s| is| was)?\b[^.!?\"”\n]*", re.I)
_FLIP2_RE = re.compile(r"\b(?:it|that|this)'s not (?:a |an |the )?[^.!?\"”\n]{1,40}\.\s+(?:It|That|This)'s\b[^.!?\"”\n]*", re.I)
# A question said flat, with a full stop: "What did you decide." Once is an effect; more is a tic.
_FLAT_Q_RE = re.compile(r"(?:^|[.!?]\s+|[\"“])((?:What|Why|Where|Who|Which|When|How) (?!a\b|an\b|nice|cute|good|bad)"
                        r"[^.!?\"”\n]{0,50}\.)(?=\s|[\"”])")
MAX_FLAT_Q = 1
MAX_SELF_REPEATS = 1  # repeating your own word for effect, once a reply
_SKIP_START = {"and", "but", "so", "then", "the", "a"}


def _first_words(sentence: str, n: int) -> list[str]:
    return _WORDS_RE.findall(sentence.lower().replace("*", ""))[:n]


def _self_repeats(text: str) -> list[tuple[str, int]]:
    """Speech built as a routine: one speaker's sentences starting the same way ("Mom. Mom, did you hear?",
    "I told you this morning. I told you at the gate."), or three in a row on the same opening word (a list of
    three: "She feeds you. She washes your dishes. She tells you...")."""
    repeats, lists = [], []
    for para in text.split("\n"):
        speech = " ".join(q.group(0)[1:-1] for q in _QUOTE_RE.finditer(para))
        sentences = [x.strip() for x in re.findall(r"[^.!?]+[.!?]+", speech) if x.strip()]
        for a, b in zip(sentences, sentences[1:]):
            wa, wb = _first_words(a, 2), _first_words(b, 2)
            if not wa or not wb:
                continue
            single = len(_WORDS_RE.findall(a)) <= 2 and wb[0] == wa[0] and wa[0] not in _SKIP_START
            if (len(wa) == 2 and wa == wb and wa[0] not in _SKIP_START) or single:
                repeats.append((f"{a} {b}", text.find(a)))
        for a, b, c in zip(sentences, sentences[1:], sentences[2:]):
            f = [_first_words(x, 1) for x in (a, b, c)]
            if f[0] and f[0] == f[1] == f[2] and f[0][0] not in _SKIP_START:
                lists.append((f"{a} {b} {c}", text.find(a)))
    repeats = [r for r in repeats if not any(r[0] in li[0] for li in lists)]  # already part of a list
    return lists + (repeats if len(repeats) > MAX_SELF_REPEATS else [])


def _flipped_lines(text: str) -> list[tuple[str, int]]:
    return [(m.group(0), m.start()) for rx in (_FLIP_RE, _FLIP2_RE) for m in rx.finditer(text)]


def _flat_questions(text: str) -> list[tuple[str, int]]:
    speech = " ".join(q.group(0) for q in _QUOTE_RE.finditer(text))
    hits = [(m.group(1), text.find(m.group(1))) for m in _FLAT_Q_RE.finditer(speech)]
    return hits if len(hits) > MAX_FLAT_Q else []


def _and_chains(text: str) -> list[tuple[str, int]]:
    """Narration sentences strung together with ", and ... , and ... , and" (four clauses or more)."""
    narration = _narration_only(text)
    out = []
    for m in _SENTENCE_RE.finditer(narration):
        if m.group(0).count(", and ") >= 3:
            out.append((text[m.start():m.end()].strip(), m.start()))
    return out


def _narration_only(text: str) -> str:
    return _QUOTE_RE.sub(lambda q: " " * len(q.group(0)), text)


def _glosses(text: str) -> list[tuple[str, int]]:
    narration = _narration_only(text)
    return [(_sentence_around(text, m.start(), m.end()), m.start()) for m in _GLOSS_RE.finditer(narration)]


def _counted_gestures(text: str) -> list[tuple[str, int]]:
    narration = _narration_only(text)
    hits = [(_sentence_around(text, m.start(), m.end()), m.start()) for m in _COUNTED_RE.finditer(narration)]
    return hits if len(hits) > MAX_COUNTED else []


def _directions(text: str) -> list[tuple[str, int]]:
    return [(_sentence_around(text, m.start(), m.end()), m.start()) for m in _DIRECTION_RE.finditer(text)]


def _echo_lines(text: str) -> list[tuple[str, int]]:
    """A spoken line that opens with one or two words taken from the line before it, said as a flat statement."""
    quotes = list(_QUOTE_RE.finditer(text))
    out = []
    for prev, cur in zip(quotes, quotes[1:]):
        if "\n" not in text[prev.end():cur.start()]:
            continue  # same paragraph: the same speaker going on after a tag
        inner = cur.group(0)[1:-1].strip()
        first = re.match(r"([^.!?,—–]+)([.!?,—–]|$)", inner)
        if not first or first.group(2) in ("?", "!"):
            continue  # a surprised question or exclamation is a natural echo
        words = _WORDS_RE.findall(first.group(1).lower())
        content = [w for w in words if w not in ("the", "a", "an", "my", "your")]
        if not 1 <= len(words) <= 3 or not content or any(w in _ECHO_OK for w in content):
            continue
        before = set(_WORDS_RE.findall(prev.group(0).lower()))
        if all(w in before for w in content):
            out.append((_sentence_around(text, cur.start() + 1, cur.end() - 1), cur.start()))
    return out


# --- The shape of a reply: how it opens and ends -----------------------------------------------
# A reply that follows one template every turn reads as programmed: it opens on the setting carrying on,
# and ends on a countdown, a ticking clock, or someone telling the player he does not have to answer.
_LETOFF_RE = re.compile(
    r"\byou don'?t (?:have|need) to (?:say|answer|tell|talk|explain|decide)\b"
    r"|\b(?:we|you) don'?t (?:have|need) to talk about (?:it|this|that)\b"
    r"|\bonly if you want(?: to)?\b|\bno pressure\b|\buntil you(?:'re| are)? (?:ready|want to)\b"
    r"|\bI(?:'ll| will| can) drop it\b", re.I)
# Announcing a question instead of asking it ("There's something I want to ask you", "I just want to know one thing").
_TEASER_RE = re.compile(
    r"\b(?:there'?s|I have|I've got) (?:something|one thing|a thing|a question)\b[^\"”]{0,30}\b(?:ask|tell|know)\b"
    r"|\bI (?:just )?(?:want|wanted|need|needed) to (?:ask|know|tell) (?:you )?(?:something|one thing|a thing)\b", re.I)
_TAKEBACK_RE = re.compile(r"\b(?:never ?mind|forget (?:I|it|what I)|that came out (?:weird|wrong)|I didn'?t mean (?:it|that))\b",
                          re.I)
_COUNTDOWN_RE = re.compile(
    r"\b(?:one|two|three|four|five|\d+) more stops?\b|\bnext stop\b|\bcount(?:ing|ed|s)? down\b|\blast few seconds\b"
    r"|\bwarning chime\b|\bdoors? (?:began|started|were starting) to (?:slide|close|shut)\b"
    r"|\b(?:minutes?|seconds?) (?:left|to go)\b", re.I)
_SCENERY_RE = re.compile(
    r"^(?:from )?(?:somewhere|outside|overhead|in the distance|far off)\b"
    r"|\b(?:clock|rain|train|wind|traffic|signal|kettle|cicadas?|crows?|engine|heater|fridge)\b[^.!?\"]{0,40}?"
    r"\b(?:ticked|tapped|rattled|hissed|hummed|dripped|droned|whistled|slid|rumbled|ticking|kept|rocked|swayed|"
    r"lurched|leaned|creaked|chimed|pinged)\b", re.I)
_SETTING_OPEN_RE = re.compile(
    r"^(?:outside, )?the (?:\w+ ){0,3}?(?:rain|train|carriage|wind|snow|countdown|signal|clock|traffic)\b", re.I)
ENDING_KINDS = {
    "countdown": "time running out (stops left, doors closing, a countdown)",
    "scenery": "background scenery (a clock ticking, a train going by)",
    "let-off": "someone telling the player character he doesn't have to answer",
    "take-back": "someone taking back what they asked",
    "teaser": "someone announcing a question instead of asking it",
    "waiting": "people waiting for or watching the player character",
}
# A closing line where nothing happens: people wait, watch, stare or stay quiet.
_WAITING_RE = re.compile(
    r"\b(?:waited|waiting|watched|watching|stared|staring)\b"
    r"|\b(?:look|looked|looking|gazed|glanced|peered|blinked) (?:up |back |over |down )?at (?:me|him|her|us|[A-Z]\w+)\b"
    r"|\beyes (?:stayed|were|remained|fixed|locked|never left|flicked|moved|went|came|on|did(?:n't| not) leave)\b"
    r"|\b(?:didn't|did not) (?:look away|answer|move|speak|say (?:anything|a word)|blink)\b"
    r"|\b(?:gone|went|stayed|remained|sat|stood|held|hung|lay) (?:very |quite |completely |perfectly |suddenly )?"
    r"(?:still|rigid|quiet|silent|motionless)\b|\b(?:hadn't|had not) moved\b"
    r"|\bsaid nothing\b|\b(?:held|holding) (?:my|his|her) (?:gaze|breath)\b|\b(?:nobody|no one) (?:spoke|moved|answered)\b")
MAX_WAITING_WORDS = 25  # a longer sentence probably does something else too: the line edit handles it


def _last_narration(text: str) -> tuple[str, int] | None:
    """The reply's closing sentence and its position, when it is narration standing on its own: not a spoken
    line, and not the tag of one ('"Go," she said, watching me.')."""
    body = text.rstrip()
    start = max(body.rfind("\n"), max((q.end() - 1 for q in _QUOTE_RE.finditer(body)), default=-1)) + 1
    tail = body[start:]
    ends = [m.end() for m in re.finditer(r"[.!?…]+[*\"”']?\s+", tail)]
    pos = start + (ends[-1] if ends else 0)
    while pos < len(body) and body[pos].isspace():
        pos += 1
    sentence = body[pos:]
    return (sentence, pos) if sentence and sentence.lstrip("*")[:1].isupper() else None


def trim_waiting_ending(text: str) -> str:
    """Drops closing sentences where people only wait or watch, so the reply ends on the last thing that was
    said or done. Leaves the reply alone when little of it would be left."""
    out = str(text or "")
    for _ in range(3):
        last = _last_narration(out)
        if not last or len(last[0].split()) > MAX_WAITING_WORDS or not _WAITING_RE.search(last[0]):
            break
        shorter = out[:last[1]].rstrip()
        if len(shorter.split()) < 40:
            break
        out = shorter
    return out


def _paragraphs(text: str) -> list[str]:
    return [p.strip() for p in str(text or "").split("\n\n") if p.strip()]


def ending_kinds(text: str) -> set[str]:
    """Which stock devices the reply's last paragraph ends on (see ENDING_KINDS)."""
    paras = _paragraphs(text)
    if not paras:
        return set()
    last = paras[-1]
    speech = " ".join(m.group(0) for m in _QUOTE_RE.finditer(last))
    narration = _QUOTE_RE.sub(" ", last)
    kinds = set()
    if _COUNTDOWN_RE.search(last):
        kinds.add("countdown")
    if not speech:
        sentences = _SENTENCE_RE.findall(narration) or [narration]
        if _SCENERY_RE.search(sentences[-1].strip()):
            kinds.add("scenery")
    closing = _last_narration(str(text))
    if closing and _WAITING_RE.search(closing[0]):
        kinds.add("waiting")
    if _LETOFF_RE.search(speech):
        kinds.add("let-off")
    if _TAKEBACK_RE.search(speech):
        kinds.add("take-back")
    if _TEASER_RE.search(speech) and "?" not in speech:
        kinds.add("teaser")
    return kinds


def opens_on_setting(text: str) -> bool:
    """Does the reply open on the setting carrying on ("The rain kept...", "The train rocked...")?"""
    paras = _paragraphs(text)
    return bool(paras) and not paras[0].startswith(("\"", "“")) and bool(_SETTING_OPEN_RE.match(paras[0]))


def shape_hint(previous: list[str]) -> str:
    """A note for the game master on how the last replies opened and ended, so this one goes another way."""
    recent = [p for p in (previous or [])[-2:] if p]
    if not recent:
        return ""
    kinds = set().union(*(ending_kinds(p) for p in recent))
    parts = []
    if kinds:
        parts.append("The last replies ended on " + " and ".join(ENDING_KINDS[k] for k in sorted(kinds)) + ".")
    if len(recent) == 2 and all(opens_on_setting(p) for p in recent):
        parts.append("They both opened on the setting carrying on (the rain, the ride): open this one on a person.")
    if not parts:
        return ""
    return " ".join(parts) + " Shape this reply differently (NO TEMPLATE)."


def _let_offs(text: str) -> list[tuple[str, int]]:
    out = []
    for q in _QUOTE_RE.finditer(text):
        m = _LETOFF_RE.search(q.group(0))
        if m:
            pos = q.start() + m.start()
            out.append((_sentence_around(text, pos, pos + len(m.group(0))), pos))
    return out


def _last_lines(text: str) -> tuple[str, int]:
    last = _paragraphs(text)[-1]
    sentences = _SENTENCE_RE.findall(last)
    snippet = "".join(sentences[-2:]).strip() if len(last.split()) > 60 and sentences else last
    return snippet, max(text.rfind(snippet[:40]), 0)


def _repeated_shape(text: str, previous) -> list[tuple[str, str, int]]:
    """(kind, snippet, pos) when this reply ends, or opens, the way one of the last two did."""
    recent = [p for p in (previous or [])[-2:] if p]
    if not recent or not _paragraphs(text):
        return []
    out = []
    same = ending_kinds(text) & set().union(*(ending_kinds(p) for p in recent))
    same -= {"let-off", "waiting"}  # flagged on their own, every time
    if same:
        snippet, pos = _last_lines(text)
        out.append(("same ending", snippet, pos, ", ".join(ENDING_KINDS[k] for k in sorted(same))))
    if opens_on_setting(text) and opens_on_setting(recent[-1]):
        first = (_SENTENCE_RE.findall(_paragraphs(text)[0]) or [_paragraphs(text)[0]])[0].strip()
        out.append(("same opening", first, 0, ""))
    return out


# --- Point of view, and lines the player never gave their character --------------------------------
_FIRST_RE = re.compile(r"\b(?:I|[Mm]e|[Mm]y|[Mm]yself|[Mm]ine)\b|\bI'(?:m|d|ve|ll)\b")


def _name_list(names) -> list[str]:
    return [n for n in (names or ()) if n and len(n) > 1 and n[0].isupper()]


def narration_person(text: str, names=()) -> str | None:
    """'first' when the narration is told by the player character ('I sat down'), 'third' when it names them
    from outside ('Azura sat down'), None when the reply does not make it clear. Spoken lines don't count."""
    narration = _ITALIC_RE.sub(" ", _narration_only(str(text or "")))
    first = len(_FIRST_RE.findall(narration))
    third = sum(len(re.findall(rf"\b{re.escape(n)}\b", narration)) for n in _name_list(names))
    if first >= 2 and first > third:
        return "first"
    if third >= 2 and first == 0:
        return "third"
    return None


def perspective_from_rules(rules) -> str | None:
    """The point of view the player asked for in their story preferences, if they named one. The newest rule wins."""
    for rule in reversed(rules or []):
        found = re.search(r"\b(first|third)[- ]person\b", str(rule).lower())
        if found:
            return found[1]
    return None


def _wrong_person(text: str, perspective, names) -> tuple[str, int] | None:
    got = narration_person(text, names)
    if not perspective or not got or got == perspective:
        return None
    narration = _narration_only(text)
    rx = (re.compile(r"\b(?:" + "|".join(re.escape(n) for n in _name_list(names)) + r")\b")
          if perspective == "first" else _FIRST_RE)
    m = rx.search(narration)
    return (_sentence_around(text, m.start(), m.end()), m.start()) if m else None


_SAY = (r"(?:said|says|asked|asks|replied|answered|muttered|mumbled|murmured|whispered|called|added|admitted|"
        r"managed|offered|snapped|grumbled|sighed|laughed|agreed|lied|repeated|told|blurted|croaked|shot back)")
_SPEAKER_STOP = set("""I The A An My His Her Their Our Your Then But And So When While Down Up From By Outside Inside
It That This There These Those In On At Of For With Without After Before Behind Somewhere Still Just Even Only Now
Yes No Oh Well Someone Something Nobody Everyone""".split())


def _said_by_player(line: str, player_text: str) -> bool:
    """Is this spoken line taken from what the player wrote? Works in any alphabet, and still counts when the
    storyteller fixed a typo or the punctuation ("highschool" -> "high school")."""
    def words(s):
        return " ".join(re.findall(r"\w+", re.sub(r"['’]", "", str(s or "").lower())))
    said, player = words(line), words(player_text)
    if not said or not player:
        return False
    if f" {said} " in f" {player} ":
        return True
    a, b = said.replace(" ", ""), player.replace(" ", "")
    if not a.isascii() and a in b:  # Japanese and Chinese have no spaces between words
        return True
    if len(a) < 8:
        return False
    blocks = SequenceMatcher(None, a, b, autojunk=False).get_matching_blocks()
    return sum(m.size for m in blocks if m.size >= 3) >= 0.85 * len(a)


def _speaker(para: str, names) -> str | None:
    """Who seems to speak in a paragraph with a spoken line: the first person the narration names, or 'she'/
    'he'. None when there is no spoken line or no one is named."""
    if not _QUOTE_RE.search(para):
        return None
    tag = re.search(rf"\b(she|he)\s+(?:\w+ly\s+)?{_SAY}\b", _narration_only(para))
    if tag:
        return tag.group(1)
    for w in re.findall(r"\b[A-Z][\w'-]+", _narration_only(para)):
        if w in ("She", "He"):
            return w.lower()
        if w not in _SPEAKER_STOP and w not in names:
            return w
    return None


_NOT_A_NAME = set("""Well Hey Oh Okay Ok Fine Look Wait Seriously Come No Yes Sorry Thanks Morning
Listen Right So Um Uh Ah Huh What Why How Who Really Please Good Great Sure Yeah Nope Never Mind Here There""".split())
_HIS_TITLES = {"brother", "big", "onii-chan", "oniichan", "onii-san", "nii-chan", "nii-san", "onii"}


def _addresses_someone_else(para: str, names) -> bool:
    """Does a spoken line call someone by a name that is not the player character's ("Yuki." / ", Yuki,")?
    Then the next line is that person's answer, not the player character's."""
    for q in _QUOTE_RE.finditer(para):
        for m in re.finditer(r"(?:^|[,.!?]\s+|[\"“])([A-Z][\w'-]+)(?=[,.!?])", q.group(0)):
            w = m.group(1)
            if w in names or w in _NOT_A_NAME or w in _SPEAKER_STOP or w.lower() in _HIS_TITLES:
                continue
            return True
    return False


def _paragraph_spans(text: str) -> list[tuple[str, int]]:
    return [(m.group(0), m.start()) for m in re.finditer(r"\S[^\n]*(?:\n(?!\s*\n)[^\n]*)*", text)]


def _player_lines(text: str, player_text: str = "", names=()) -> list[tuple[str, int, bool]]:
    """Spoken lines the narration gives the player character that the player never wrote: (line, position,
    tagged). Tagged: '"Morning," I said' / 'Azura said, "It's good."'. Untagged: a bare line between two lines
    by the same other speaker, which reads as the player character answering."""
    names = _name_list(names)
    subj = r"(?:" + "|".join(["I"] + [re.escape(n) for n in names]) + r")"
    after = re.compile(rf"^[,.!?]?\s*{subj}\s+(?:\w+ly\s+)?{_SAY}\b(?!\s+nothing)")
    before = re.compile(rf"\b{subj}\s+(?:\w+ly\s+)?{_SAY}\b[^\"“”\n.!?]{{0,40}}[,:]\s*$")
    player = player_text
    found = []
    for q in _QUOTE_RE.finditer(text):
        tagged = after.match(text[q.end():q.end() + 60]) or before.search(text[max(0, q.start() - 80):q.start()])
        if tagged and not _said_by_player(q.group(0), player):
            found.append((q.group(0), q.start(), True))
    if not names:
        return found  # bare lines are only judged when we know who the player character is
    paras = _paragraph_spans(text)
    bare = [bool(_QUOTE_RE.search(p)) and not _narration_only(p).strip(" \t\n.,!?—–-…'\"“”*") for p, _ in paras]
    i = 1
    while i < len(paras):
        if not bare[i]:
            i += 1
            continue
        j = i
        while j < len(paras) and bare[j]:
            j += 1
        run, prev = paras[i:j], paras[i - 1][0]
        if len(run) == 1:
            # One bare line between two lines by the same other person.
            a = _speaker(prev, names)
            b = _speaker(paras[j][0], names) if j < len(paras) else None
            mine = run if a and b and (a == b or a in ("she", "he") or b in ("she", "he")) else []
        else:
            # Bare lines going back and forth: the ones that are not the other speaker's are the player's.
            if _QUOTE_RE.search(prev):
                mine = run[0::2] if _speaker(prev, names) else []
            else:
                named = [w for w in re.findall(r"\b[A-Z][\w'-]+", prev) if w not in _SPEAKER_STOP and w not in names]
                mine = run[1::2] if named or re.search(r"\b(?:She|He|she|he)\b", prev) else []
        for para, pos in mine:
            k = paras.index((para, pos))
            if _addresses_someone_else(paras[k - 1][0], names):
                continue  # an answer to someone who was just called by name
            if not _said_by_player(para, player):
                found.append((para.strip(), pos, False))
        i = j
    return found


def strip_player_lines(text: str, player_text: str = "", names=(), min_words: int = 60) -> str:
    """Fallback for when the line edit did not remove a tagged line the player character never said: end the
    reply just before it, where the player's turn is, if at least min_words of story come first; otherwise
    delete only that line and its tag. Returns the text unchanged when there is nothing to remove."""
    for _ in range(3):
        hits = [(q, pos) for q, pos, tagged in _player_lines(text, player_text, names) if tagged]
        if not hits:
            break
        q, pos = hits[0]
        para_start = text.rfind("\n\n", 0, pos)
        para_start = 0 if para_start < 0 else para_start + 2
        ends = list(re.finditer(r"[.!?][\"”]?\s+", text[para_start:pos]))
        cut = para_start + ends[-1].end() if ends else para_start
        head = text[:cut].rstrip()
        if len(head.split()) >= min_words:
            return head
        end = pos + len(q)
        tag = re.match(r"[^\"“\n.!?]*[.!?]", text[end:])
        if tag and not q.rstrip("\"”").endswith((".", "!", "?")):
            end += tag.end()
        text = (text[:cut] + text[end:].lstrip(" ")).strip()
        text = re.sub(r"\n{3,}", "\n\n", text)
    return text


def strip_echo_opening(text: str, player_text: str = "", names=()) -> str:
    """Drops an opening paragraph that only prints the player's own line again ('"Release her," I said.'): their
    message already stands right above the reply. Kept when it tells the reader anything else."""
    paras = _paragraphs(text)
    known = set(_WORDS_RE.findall(str(player_text or "").lower())) | {n.lower() for n in names or ()}
    for i, para in enumerate(paras[:2]):
        quotes = [q.group(0) for q in _QUOTE_RE.finditer(para)]
        if not quotes or not all(_said_by_player(q, player_text) for q in quotes):
            continue
        if _speaker(para, names) not in (None, "he", "she") or _player_echoes(para, player_text, names):
            continue
        new = [w for w in _WORDS_RE.findall(re.sub(rf"\b{_SAY}\b", " ", _narration_only(para)).lower())
               if len(w) > 3 and w not in known]
        if len(new) <= 4 and len(" ".join(paras[:i] + paras[i + 1:]).split()) >= 40:
            return "\n\n".join(paras[:i] + paras[i + 1:])
    return text


def _player_echoes(text: str, player_text: str, names=(), statements=False) -> list[tuple[str, int]]:
    """Someone throwing the player's words back ('"Release her?" he repeated.') near the top of a reply. One
    surprised word before a real answer is left alone. statements: also without a question mark ('"By force." He
    rolled the word around.'), which the player's own line looks like too, so only when that one is gone."""
    raw = str(player_text or "")
    speech = " ".join(q.group(0) for q in _QUOTE_RE.finditer(raw)) or raw
    known = set(_WORDS_RE.findall(speech.lower()))
    asked = {s.strip().lower() for s in re.findall(r"[^.!?\"“”]+\?", speech)}
    out = []
    for para, start in _paragraph_spans(text)[:4]:
        for q in _QUOTE_RE.finditer(para):
            inner = q.group(0)[1:-1].strip()
            first = re.match(r"[^.!?]+[.!?,]" if statements else r"[^.!?]+\?", inner)
            if statements and re.search(rf"\b(?:I|{'|'.join(map(re.escape, names)) or 'I'})\b", _narration_only(para)[:60]):
                continue
            if not first or first.group(0).strip().lower() in asked:
                continue
            words = [w for w in _WORDS_RE.findall(first.group(0).lower()) if w not in ("the", "a", "an")]
            if words and len(words) <= 8 and all(w in known for w in words) and (len(words) > 1 or first.group(0) == inner):
                out.append((q.group(0), start + q.start()))
    return out


# The textbook lines of a character type, said instead of anything this person would say.
_TROPE_RE = re.compile(
    r"\b(?:it'?s |it is )?not (?:like|that) (?:I|you) (?:\w+ ){0,2}?(?:care|cared|worried|was worried|wanted to|"
    r"did (?:it|this|that) for you|like you|made (?:it|this|extra) for you)\b|\bdon'?t get the wrong idea\b|"
    r"\bb-?baka\b", re.I)


def _trope_lines(text: str) -> list[tuple[str, int]]:
    out = []
    for q in _QUOTE_RE.finditer(text):
        if _TROPE_RE.search(q.group(0)):
            out.append((q.group(0), q.start()))
    return out


def find_tells(text: str, player_text: str = "", previous=None, perspective=None, player_names=()) -> list[dict]:
    """[{kind, text, fix}] for each machine-sounding line in the reply, in order of appearance.
    player_text is the player's own input this turn: thoughts and lines they wrote may be narrated. previous: the
    game master's earlier replies, oldest first, so a reply that opens or ends the way the last ones did is
    caught. perspective ('first'/'third') and player_names: the story's point of view and the player
    character's names, so a switch of point of view and lines the player never gave them are caught."""
    text = str(text or "")
    out, seen = [], set()

    def add(kind, snippet, fix, pos):
        snippet = snippet.strip()
        if snippet and snippet not in seen:
            seen.add(snippet)
            out.append({"kind": kind, "text": snippet, "fix": fix, "pos": pos})

    wrong = _wrong_person(text, perspective, player_names)
    if wrong:
        who = (_name_list(player_names) or ["the player character"])[0]
        add("wrong perspective", wrong[0],
            (f"the story is told in the first person by {who} ('I'), but this reply narrates {who} from outside: "
             f"turn every narration sentence about {who} into 'I', 'me' and 'my'") if perspective == "first" else
            (f"the story is told in the third person, but this reply narrates as 'I': turn every narration "
             f"sentence about the narrator into '{who}' or 'he'/'she'"), wrong[1])
    for line, pos, tagged in _player_lines(text, player_text, player_names):
        add("player line", line,
            "the player character says words the player never wrote: delete the line and its tag. If the player's "
            "action said he speaks but gave no words, tell it in a few words without quotes ('I told her it was "
            "good'). If someone answers the deleted line, end the passage before that answer, so the player can "
            "speak for himself" if tagged else
            "a line with no speaker between two lines by the same person reads as the player character answering, "
            "which only the player may do: if it is his, delete it (and end the passage before anyone answers "
            "it); if it is someone else's, say who speaks", pos)

    for kind, rx, fix in _PATTERNS:
        for m in rx.finditer(text):
            s, e = m.start(), m.end()
            add(kind, text[s:e].lstrip(".!? \n"), fix, s)
    for m in _STOCK_RE.finditer(text):
        add("stock phrase", _sentence_around(text, m.start(), m.end()),
            f"'{m.group(0)}' is a stock phrase: use a plain, specific detail from this scene", m.start())
    for snippet, pos in _trope_lines(text):
        add("trope line", snippet,
            "the textbook line of a character type ('It's not like I did it for you'): have her show the same "
            "feeling her own way, through something specific she does or says about this moment", pos)
    for snippet in _never_echoes(text):
        add("mirrored reversal", snippet,
            "a line followed by 'he never ...' about the same thing ('He don't walk away. He never walks away.')",
            text.find(snippet.split(" ")[0]))
    for snippet in _repeated_frames(text):
        add("repeated frame", snippet, "two sentences in a row start the same way: merge or rewrite one",
            text.find(snippet.split(". ")[0]))
    for snippet, pos in _broken_speech(text):
        add("broken speech", snippet,
            "too many stammered, cut-off or trailing lines: keep a break only at the sharpest moment, at most one "
            "per line, and make the others whole, plain sentences in the speaker's own voice", pos)
    for snippet, pos in _invented_thoughts(text, player_text):
        add("invented thought", snippet,
            "the narration writes thoughts the player never gave (the player character's, or anyone's): delete "
            "it, or keep only what can be seen or heard", pos)
    for snippet, pos in _unheard_lines(text):
        add("unheard line", snippet,
            "someone reacts to words the reader never hears: write what they said, or the part heard before "
            "someone cuts them off", pos)
    for snippet, pos in _glosses(text):
        add("narrator verdict", snippet,
            "the narration explains what a line meant, who it was for or what it was a sign of: delete that clause "
            "and keep only what can be seen or heard", pos)
    for snippet, pos in _counted_gestures(text):
        add("counted gesture", snippet,
            "small movements are counted out ('tapped it once', 'looked back twice'): drop the count, or the whole "
            "gesture if it adds nothing", pos)
    for snippet, pos in _directions(text):
        add("stage direction", snippet,
            "a script-style delivery note before a line ('Then, louder, to the group:'): write who they turn to and "
            "what they say, as ordinary prose", pos)
    for snippet, pos in _self_repeats(text):
        add("speech routine", snippet,
            "the speaker repeats her own opening or lists three things in a row like a comedy routine: say it "
            "once, the way a person would actually blurt it", pos)
    for snippet, pos in _flipped_lines(text):
        add("flipped line", snippet, "'That's not X, that's Y': say the one thing they mean", pos)
    for snippet, pos in _flat_questions(text):
        add("flat question", snippet, "questions said flat with a full stop: give them a question mark", pos)
    for snippet, pos in _and_chains(text):
        add("and-chain", snippet, "one sentence strung on with ', and ... , and ...': split it, or cut the "
            "small moves", pos)
    for snippet, pos in _echo_lines(text):
        add("echo line", snippet,
            "the reply is just the other person's word repeated as a flat sentence: answer the line instead, or make "
            "the echo a surprised question that leads into more talk", pos)
    for snippet, pos in _let_offs(text):
        add("let-off line", snippet,
            "someone tells the player character he doesn't have to answer: cut it. They wait for his answer, or "
            "cover their nerves another way, in their own voice", pos)
    for kind, snippet, pos, what in _repeated_shape(text, previous):
        if kind == "same ending":
            add(kind, snippet,
                f"the reply ends the way the last ones did ({what}): end it another way, on a line or action that "
                "changes the situation, an arrival, an offer, or a line that needs an answer", pos)
        else:
            add(kind, snippet,
                "the reply opens on the setting carrying on, like the last one: open on a person's reaction or "
                "words instead, and keep the setting for later or drop it", pos)
    closing = _last_narration(text)
    if closing and _WAITING_RE.search(closing[0]):
        add("waiting ending", closing[0],
            "the reply ends on people waiting or watching: cut it, so it ends on the last thing said or done, or "
            "have that person do something that changes the situation", closing[1])
    for snippet, pos in _player_echoes(text, player_text, player_names, statements=True):
        add("echoed player", snippet,
            "someone repeats the player character's words back: have them answer what he meant", pos)
    out.sort(key=lambda t: t["pos"])
    for t in out:
        t.pop("pos")
    return out


def revision_prompt(text: str, tells: list[dict]) -> str:
    """Instructions for rewriting only the flagged lines of a reply."""
    listed = "\n".join(f"{i}. [{t['kind']}] \"{t['text']}\"\n   Problem: {t['fix']}" for i, t in enumerate(tells, 1))
    return f"""You are the line editor of a light novel. The passage below is good, but some lines sound machine-written.
Rewrite ONLY the flagged lines. Keep everything else exactly as it is, word for word: the events, who says what,
the point of view, the tense, the length and the paragraph breaks. (Only a [wrong perspective] flag changes the
point of view, and then in every narration sentence.)

How to fix a flagged line:
- Say plainly what happens or what is true, once. No reversals ("not X, it's Y"), no mirrored pairs, no
  countdowns, no two sentences built the same way.
- Swap stock phrases for a concrete detail that only fits this scene (an object, a sound, a small action).
- Spoken lines: people do not announce what a moment means. A character never sums up someone's feelings or the
  point of the scene ("He's scared. He's never scared."). Replace it with something they would really say in the
  moment (a practical worry, a question, a half-sentence), or with an action and no words.
- [broken speech]: keep the speaker and what they mean, but say it in whole, plain sentences that fit their
  voice and feeling. Leave at most one stammer, dash cut-off or trailing "..." in the line, and only if it is
  the sharpest moment of the scene.
- [invented thought]: delete the thought. If the sentence also says something that can be seen or heard, keep
  only that part.
- [unheard line]: write the actual words in that person's voice, as dialogue in quotes, short and fitting
  what the others react to. If someone cuts them off, end the line with a dash and give the interruption.
- [narrator verdict]: delete the explaining clause ("like she was telling him", "it came out friendly enough,
  but", "which was her tell"). Keep the spoken line and at most one plain, visible action.
- [counted gesture] / [stage direction]: say the movement plainly, without counting it, or cut it. Write a
  delivery note as ordinary prose ("She turned to the boys.").
- [speech routine]: keep what the speaker means, but say it once, plainly, the way it would come out of a
  real person: no list of three, no repeated openings, no punchline fragment at the end.
- [flipped line]: keep only the true half ("It's a skill.") or rephrase it as the speaker would.
- [flat question]: end the question with a question mark.
- [and-chain]: split the sentence and drop small moves that add nothing.
- [echo line]: replace the one-word echo with what that person would really answer, in their own voice.
- [let-off line]: delete the reassurance; leave the question standing, or replace it with something else that
  person would do while waiting (a small action, a different, smaller remark in their voice).
- [waiting ending]: delete the sentence, or replace it with one plain action that changes the situation.
- [echoed player]: delete the repeated words and the bit telling how they were said, so the paragraph starts with
  that person's next words, their real answer. Do not rephrase the echo.
- [same ending]: rewrite only the last lines so the reply ends another way: on what someone says or does that
  hands the turn to the player character. No countdown, no clock or train, no reassurance, no "I want to ask
  you something" without the question itself.
- [same opening]: rewrite only the first sentence so it opens on a person (a reaction, a line), not the setting.
- [trope line]: replace the stock line with something this person would say about this exact moment, or with
  a small thing she does instead. Keep any foreign-language words and their translation together.
- [player line]: the player character may only say what the player wrote. Delete the line and its speech tag
  (and any action in that sentence the player did not write). If someone answers or reacts to the deleted line,
  end the passage before that answer: the player speaks next. Never put new words in his mouth.
- [wrong perspective]: rewrite the narration of the whole passage in the story's point of view, as the flag
  says. Change nothing else: same events, same spoken lines, same paragraphs.
- If a line adds nothing, delete it.

FLAGGED LINES:
{listed}

Return the whole passage with the fixes, inside <narrative></narrative> tags, and nothing else.

<passage>
{text}
</passage>"""


# --- Threads the story keeps returning to -------------------------------------------------------
# Words too common in any story to mean a repeated gag.
_COMMON = set("""
about above after again against almost along already also although always among another anything around
asked away back because been before behind being below beside between both bring brought came cannot
could didn does doing done down during each either else enough even ever every everything face felt few
first found from front gave give going gone good got great had hand hands hard have having head held
her here hers herself him himself his hold into its itself just keep kept know knew last left less let
like little long look looked looking looks made make many might more most much must myself never next
nothing now once only onto open other others over own part past people place put quick quiet quite rather
really right said same saw say says see seemed shoulder side since small some something still such sure
take taken than that their them then there these they thing things think this those though thought three
through time told took toward towards turn turned under until upon very voice wait walk walked want wanted
was way well went were what when where whether which while who whole why will with without word words
would yeah yes yet you your yours yourself again eyes back mouth room door step steps first second
girl girls boy boys man woman mother father mom dad morning stood reach reached reaching moment minute
""".split())
_WORD_RE = re.compile(r"[A-Za-z][a-z']{3,}")


def _stem(w: str) -> str:
    w = w.lower().strip("'")
    for suf in ("'s", "ing", "ed", "es", "s"):
        if w.endswith(suf) and len(w) - len(suf) >= 4:
            return w[: -len(suf)]
    return w


def worn_threads(previous: list[str], player_text: str = "", limit: int = 5) -> list[str]:
    """Words the last replies keep returning to (a gag, an object, a detail), most repeated first.
    previous: the game master's earlier replies, oldest first. Only the last three are scanned, against the
    rest as a baseline, so words that are simply common in this story are not flagged. Names, common words and
    anything the player mentions now are skipped."""
    recent, earlier = previous[-3:], previous[:-3]
    if len(recent) < 3 or len(earlier) < 2:
        return []  # too little story to tell a gag from the setting
    names = {m.group(0).lower() for t in previous for m in re.finditer(r"(?<=[a-z,;] )[A-Z][a-z]+", t)}
    player = {_stem(w) for w in _WORD_RE.findall(player_text or "")}

    def counts(texts):
        c, seen_in = {}, {}
        for i, t in enumerate(texts):
            for w in _WORD_RE.findall(t):
                lw = w.lower()
                if "'" in lw or lw in _COMMON or lw in names:
                    continue
                k = _stem(lw)
                c[k] = c.get(k, 0) + 1
                seen_in.setdefault(k, set()).add(i)
        return c, seen_in

    rc, rin = counts(recent)
    ec, _ = counts(earlier)
    r_len = sum(len(t.split()) for t in recent) or 1
    e_len = sum(len(t.split()) for t in earlier) or 1
    out = []
    for k, n in rc.items():
        if n < 4 or len(rin[k]) < 2 or k in player or k in _COMMON:
            continue
        if earlier and n / r_len < 3 * (ec.get(k, 0) + 1) / e_len:
            continue  # just a word this story uses a lot
        out.append((n, k))
    out.sort(reverse=True)
    return [k for _, k in out[:limit]]


# --- A question to the player ends the reply ----------------------------------------------------
_YOU_RE = re.compile(r"\b(?:you|your|you're|you've|you'll|you'd|ya)\b", re.I)
_VOCATIVE_RE = re.compile(r"^[\"“]\s*([A-Z][\w'-]*)[,.!]\s")
_OTHER_ADDRESS = {"mom", "mum", "dad", "mother", "father", "sir", "ma'am", "grandma", "grandpa", "sensei"}
_OPENERS = {"hey", "so", "okay", "ok", "well", "oh", "look", "listen", "wait", "and", "but", "um", "uh", "right"}
MIN_BEFORE_QUESTION = 60  # words that must come first, so a question in the first lines does not eat the reply
MAX_AFTER_QUESTION = 60  # words the story may run on after a question to the player before it is cut back


def _asks_player(quote: str, player_text: str, player_names) -> bool:
    if _said_by_player(quote, player_text):
        return False  # the player's own line, quoted back
    inner = quote[1:-1].strip()
    if not inner.endswith("?"):
        return False
    last = re.split(r"(?<=[.!?])\s+", inner)[-1]
    if not _YOU_RE.search(last) and not re.match(r"(?:Can|Could|May|Will|Would|Should|Do|Did|Are|Is) I\b", last):
        return False
    v = _VOCATIVE_RE.match(quote)
    if v:
        name = v.group(1).lower()
        if name in _OTHER_ADDRESS:
            return False
        if player_names and name not in _OPENERS and name not in {n.lower() for n in player_names}:
            return False  # said to someone else by name
    return True


# Signs that someone besides the player character and one other person is in the scene.
_OTHER_PEOPLE_RE = re.compile(
    r"\b(?:her|his|my|the|a|an|their|two|three|some|other) (?:\w+ )?(?:mother|father|mom|dad|sister|brother|"
    r"friends?|girls?|boys?|teachers?|man|men|woman|women|students?|kids?|classmates?|guards?|crowd|stranger|"
    r"third-years?|first-years?)\b|\b(?:Mr|Mrs|Ms)\.", re.I)


def _to_player(para: str, before: str, player_names) -> bool:
    """Is a 'you' question in this paragraph aimed at the player character? Yes when the paragraph names him
    or turns to him, or when nobody but him and the speaker has appeared so far."""
    narration = _narration_only(para)
    names = [n for n in player_names if n]
    if any(re.search(rf"\b{re.escape(n)}\b", narration) for n in names):
        return True
    if re.search(r"\b(?:to|at|toward|towards) (?:him|me)\b", narration):
        return True
    return not _OTHER_PEOPLE_RE.search(_narration_only(before))


def cut_after_question(text: str, player_text: str = "", player_names=()) -> str:
    """When someone asks the player character a question and the reply then runs on (the asker changes the
    subject, someone answers for him, the scene moves somewhere else), end the reply at that question, keeping
    at most one short beat of narration after it. The player answers it next turn. Returns the text unchanged
    when there is nothing to cut."""
    paras = [p for p in re.split(r"\n\s*\n", str(text or "").strip())]
    for i, para in enumerate(paras):
        if not any(_asks_player(q.group(0), player_text, player_names) for q in _QUOTE_RE.finditer(para)):
            continue
        if not _to_player(para, "\n\n".join(paras[:i + 1]), player_names):
            continue
        rest = paras[i + 1:]
        if sum(len(p.split()) for p in rest) <= MAX_AFTER_QUESTION:
            return text
        keep = paras[:i + 1]
        if sum(len(p.split()) for p in keep) < MIN_BEFORE_QUESTION:
            continue
        if rest and len(rest[0].split()) <= 30 and not _QUOTE_RE.search(rest[0]):
            keep.append(rest[0])
        return "\n\n".join(keep)
    return text
