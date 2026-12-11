# utils/scam_rules.py
import re
import unicodedata
from dataclasses import dataclass, field
from urllib.parse import urlparse

# Target domains for lookalike/phishing checks
OFFICIAL_DOMAINS = {
    "discord.com": ["discordapp.com", "discord.gg", "discord.media", "discordapp.net"],
    "steamcommunity.com": ["steampowered.com", "steamgames.com", "valvesoftware.com"],
    "roblox.com": ["roblox.education", "rbxcdn.com"],
    "epicgames.com": ["unrealengine.com", "fortnite.com"]
}

# Flattens all valid domains into a lookup set
ALL_VALID_DOMAINS = {dom for key, sublist in OFFICIAL_DOMAINS.items() for dom in [key] + sublist}

# Levenshtein distance helper
def levenshtein_distance(s1: str, s2: str) -> int:
    if len(s1) < len(s2):
        return levenshtein_distance(s2, s1)
    if len(s2) == 0:
        return len(s1)

    previous_row = range(len(s2) + 1)
    for i, c1 in enumerate(s1):
        current_row = [i + 1]
        for j, c2 in enumerate(s2):
            insertions = previous_row[j + 1] + 1
            deletions = current_row[j] + 1
            substitutions = previous_row[j] + (c1 != c2)
            current_row.append(min(insertions, deletions, substitutions))
        previous_row = current_row

    return previous_row[-1]

def extract_urls(text: str) -> list[str]:
    """Extracts all HTTP/HTTPS links and raw www. domains from text, cleaning trailing punctuation."""
    pattern = r'(https?://[^\s<>"]+|www\.[^\s<>"]+)'
    raw_urls = re.findall(pattern, text, re.IGNORECASE)
    urls = []
    for url in raw_urls:
        # Strip trailing punctuation marks commonly found in text/sentences
        url = url.rstrip('.,!?)-_*"\'')
        if url not in urls:
            urls.append(url)
            
    # Also capture raw discord invites
    invites = re.findall(r'(discord\.gg/[^\s<>"]+)', text, re.IGNORECASE)
    for inv in invites:
        clean_inv = inv.rstrip('.,!?)-_*"\'')
        full_inv = "https://" + clean_inv
        if full_inv not in urls:
            urls.append(full_inv)
    return urls

def normalize_domain(url: str) -> str:
    """Extracts domain from url and removes subdomains (like www., gift., nitro.)."""
    if not url.startswith(('http://', 'https://')):
        url = 'https://' + url
    try:
        parsed = urlparse(url)
        netloc = parsed.netloc.lower()
        # Handle port
        if ":" in netloc:
            netloc = netloc.split(":")[0]
        # Remove common prefix subdomains
        parts = netloc.split('.')
        if len(parts) > 2:
            # Keep only the last two parts unless it's a co.uk etc.
            if parts[-2] in ('co', 'com', 'org', 'net', 'gov', 'edu', 'ac') and len(parts) > 3:
                return '.'.join(parts[-3:])
            return '.'.join(parts[-2:])
        return netloc
    except Exception:
        return ""

def is_lookalike_domain(domain: str) -> tuple[bool, str]:
    """
    Checks if a domain is a malicious typosquatting lookalike of an official domain.
    E.g. discorcl.com, steamcommunnity.com, discord-gift.ru.
    """
    if not domain or domain in ALL_VALID_DOMAINS:
        return False, ""

    # Rule 1: Substring phishing checks (e.g. "discord-nitro.ru" contains discord but isn't official)
    for official in OFFICIAL_DOMAINS.keys():
        name_only = official.split('.')[0] # "discord", "steamcommunity", etc.
        if name_only in domain:
            return True, f"Suspicious substring: '{name_only}' found in unofficial domain '{domain}'"

    # Rule 2: Edit distance checks for typosquatting (Levenshtein distance <= 2)
    for official in ALL_VALID_DOMAINS:
        off_name = official.split('.')[0]
        dom_name = domain.split('.')[0]
        
        # We only compare similar length names to avoid false matches
        if abs(len(dom_name) - len(off_name)) <= 3:
            dist = levenshtein_distance(dom_name, off_name)
            # If distance is small, it's highly likely to be a lookalike
            if 0 < dist <= 2:
                return True, f"Lookalike domain detected: '{domain}' (Levenshtein distance {dist} from '{official}')"

    return False, ""

def matches_scam_signatures(text: str, urls: list[str]) -> tuple[bool, str]:
    """
    Scans text for specific combinations of phrases that indicate Discord phishing/scam attempts.
    This is highly accurate when combined with a URL check.
    """
    text_lower = text.lower()
    has_url = len(urls) > 0

    # Strong single indicator signatures (don't even need a URL sometimes, but we require it to be safe)
    if has_url:
        # Combo 1: MrBeast giveaways
        if "mrbeast" in text_lower and any(x in text_lower for x in ("giveaway", "crypto", "casino", "free", "bonus")):
            return True, "Signature match: Fake MrBeast promotion combined with a link."

        # Combo 2: Free Nitro phishing
        if "nitro" in text_lower and any(x in text_lower for x in ("free", "gift", "airdrop", "claimed", "promo", "generator")):
            return True, "Signature match: Nitro phishing signature combined with a link."

        # Combo 3: Free Crypto / Casino bonuses
        if "casino" in text_lower and any(x in text_lower for x in ("bonus", "deposit", "withdraw", "free", "cryptocurrency")):
            return True, "Signature match: Crypto casino promo signature combined with a link."

        # Combo 4: General phishing urgencies
        urgencies = ("claim", "activate", "claim immediately", "limited time", "don't miss")
        scam_words = ("bonus", "free money", "voucher", "gift card", "distribution")
        if any(u in text_lower for u in urgencies) and any(sw in text_lower for sw in scam_words):
            return True, "Signature match: High urgency scam call-to-action combined with a link."

        # Combo 5: Steam trading scams
        if "steam" in text_lower and re.search(r"\b(trade|gift|roll|skins?|csgo)\b", text_lower):
            return True, "Signature match: Steam inventory/trade scam signature combined with a link."

    return False, ""


# ---------------------------------------------------------------------------
# Overall verdict (used by cogs/scam_guard_cog.py)
# ---------------------------------------------------------------------------

# Well-known sites. A link to one of these is never evidence on its own.
TRUSTED_DOMAINS = ALL_VALID_DOMAINS | {
    "youtube.com", "youtu.be", "twitch.tv", "tenor.com", "giphy.com", "imgur.com", "spotify.com",
    "x.com", "twitter.com", "instagram.com", "facebook.com", "tiktok.com", "reddit.com", "bsky.app",
    "google.com", "github.com", "wikipedia.org", "fandom.com", "amazon.com", "ebay.com", "pixiv.net",
    "myanimelist.net", "anilist.co", "discogs.com", "nintendo.com", "playstation.com", "xbox.com",
}

# A scam pitch has all three: a lure, a prize, and something to do right now.
_LURE = re.compile(
    r"\bmr\.?\s*beast\b|\belon\s*musk\b|\bcrypto\w*|\bcasino\b|\bbitcoin\b|\bbtc\b|\busdt\b|\bethereum\b|"
    r"\bnitro\b|\bsteam\b|\bcs:?go\b|\bskins\b|\brobux\b|\bgift\s*cards?\b|\bairdrop\b"
)
_PRIZE = re.compile(
    r"\bgive\s*-?aways?\b|\bgiving\s+away\b|\bfree\b|\bbonus\b|\brewards?\b|\bgift(?:ed|s)?\b|"
    r"\$\s?\d{2,}|\b\d{2,}\s?\$"
)
_ACTION = re.compile(
    r"\bclaim\w*|\bregist(?:er|ers|ration)\b|\bsign\s*up\b|\bwithdraw\w*|\bpromo\s*code\b|\buse\s+(?:the\s+)?code\b|"
    r"\bactivate\b|\bhurry\b|\blimited\s+time\b"
)
# "I'll help the first 10 people earn $30k a week, message me on Telegram": needs no link.
_FIRST_N = re.compile(r"\bfirst\s+\d+\s+(?:people|persons?|users|members)\b")
_EARN = re.compile(r"\b(?:earn|make|profit)\w*\b.{0,40}(?:\$\s?\d|\d\s?\$|\d+k\b)", re.DOTALL)

_MASKED_LINK = re.compile(r"\[([^\]]+)\]\(\s*<?(https?://[^\s)>]+)>?[^)]*\)", re.IGNORECASE)
_BARE_DOMAIN = re.compile(
    r"(?<![\w@./-])((?:[a-z0-9-]+\.)+(?:com|net|org|gg|gift|ru|xyz|top|site|online|shop|club|pro|vip|live|fun|"
    r"app|bet|casino|io|co|cc|me|info|click|link|store|win))\b",
    re.IGNORECASE,
)
_INVITE = re.compile(r"(?:discord\.gg|discord(?:app)?\.com/invite)/\S+", re.IGNORECASE)
_INVISIBLE = re.compile(r"[\u200b-\u200f\u2060-\u2064\ufeff\u00ad]")

SCAM = "scam"              # Strong enough to act on automatically
SUSPICIOUS = "suspicious"  # Worth a look from staff, never acted on


@dataclass
class Verdict:
    level: str | None = None
    reasons: list[str] = field(default_factory=list)


def clean_text(text: str) -> str:
    """Undoes tricks that hide words from filters: fancy letters and invisible characters."""
    return _INVISIBLE.sub("", unicodedata.normalize("NFKC", text or ""))


def link_domains(text: str) -> set[str]:
    """Every domain a message points to, including masked links and domains written without https://."""
    masked = [url for _, url in _MASKED_LINK.findall(text)]
    rest = _MASKED_LINK.sub(" ", text)
    found = masked + extract_urls(rest) + _BARE_DOMAIN.findall(rest)
    return {d for d in map(normalize_domain, found) if d}


def has_untrusted_link(text: str) -> bool:
    """True for a Discord invite or a link to any site that is not well known."""
    text = clean_text(text)
    return bool(_INVITE.search(text)) or bool(link_domains(text) - TRUSTED_DOMAINS)


def assess_message(text: str) -> Verdict:
    """Judges one message by its text. SCAM needs several signs at once; a single sign is only SUSPICIOUS."""
    text = clean_text(text)
    lowered = text.lower()

    # A link that shows one site and opens another has no innocent use.
    for label, url in _MASKED_LINK.findall(text):
        target = normalize_domain(url)
        shown = {normalize_domain(d) for d in extract_urls(label) + _BARE_DOMAIN.findall(label)} - {""}
        if shown and target not in shown and target not in TRUSTED_DOMAINS:
            return Verdict(SCAM, [f"Disguised link: shows {sorted(shown)[0]} but opens {target}"])

    untrusted = link_domains(text) - TRUSTED_DOMAINS
    signs = sum(bool(p.search(lowered)) for p in (_LURE, _PRIZE, _ACTION))
    lookalikes = [reason for ok, reason in map(is_lookalike_domain, sorted(untrusted)) if ok]

    if lookalikes and signs >= 2:
        return Verdict(SCAM, lookalikes[:1] + ["Giveaway or prize wording"])
    if signs == 3 and (untrusted or _INVITE.search(text)):
        return Verdict(SCAM, ["Giveaway wording (lure, prize and call to action) with a link to an unknown site"])
    if _FIRST_N.search(lowered) and _EARN.search(lowered):
        return Verdict(SCAM, ["\"First N people will earn money\" pitch"])

    if lookalikes:
        return Verdict(SUSPICIOUS, lookalikes[:1])
    matched, reason = matches_scam_signatures(lowered, sorted(untrusted))
    if matched:
        return Verdict(SUSPICIOUS, [reason])
    return Verdict()
