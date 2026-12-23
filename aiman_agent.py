#!/usr/bin/env python3
"""
Shreya Bot v4.1 — Production-Grade AI Community Manager & Admin Workspace
@agentshreya_bot | AI MAN Community | Render-ready (Multi-Key Rotation)
"""

import asyncio
import html
import json
import logging
import os
import random
import re
import time
import traceback
from collections import OrderedDict, deque
from threading import Thread
from typing import Any, Dict, List, Optional, Tuple

import httpx
from flask import Flask
from telegram import InlineKeyboardButton, InlineKeyboardMarkup, Message, Update
from telegram.error import BadRequest, RetryAfter, TelegramError
from telegram.ext import (
    ApplicationBuilder,
    CallbackQueryHandler,
    CommandHandler,
    ContextTypes,
    MessageHandler,
    filters,
)

# ─────────────────────────────────────────────────────────────────────────────
# LOGGING
# ─────────────────────────────────────────────────────────────────────────────
logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(name)s — %(message)s",
)
log = logging.getLogger("shreya_v4")

# ─────────────────────────────────────────────────────────────────────────────
# FLASK KEEP-ALIVE (Render.com)
# ─────────────────────────────────────────────────────────────────────────────
_flask = Flask(__name__)


@_flask.route("/")
def _home():
    return "Shreya v4.1 — Operational"


Thread(
    target=lambda: _flask.run(
        host="0.0.0.0",
        port=int(os.environ.get("PORT", 10000)),
        use_reloader=False,
    ),
    daemon=True,
).start()


# ─────────────────────────────────────────────────────────────────────────────
# CONFIGURATION (Supports 1 or Many API Keys per Provider)
# ─────────────────────────────────────────────────────────────────────────────
def _parse_keys(base_env: str) -> List[str]:
    """
    Loads API keys from:
      - base_env (e.g. GEMINI_API_KEY="k1,k2,k3" or single key "k1")
      - base_env + "S" (e.g. GEMINI_API_KEYS="k1,k2")
      - numbered vars (e.g. GEMINI_API_KEY_1, GEMINI_API_KEY_2, ...)
    Deduplicates while preserving order.
    """
    chunks: List[str] = []
    for name in (base_env, f"{base_env}S"):
        val = os.getenv(name, "")
        if val:
            chunks.append(val)

    prefix = f"{base_env}_"
    numbered = sorted(
        (k for k in os.environ if k.startswith(prefix)),
        key=lambda x: (len(x), x),
    )
    for k in numbered:
        val = os.getenv(k, "")
        if val:
            chunks.append(val)

    seen = set()
    keys: List[str] = []
    for chunk in chunks:
        for item in re.split(r'[\s,;]+', chunk):
            clean = item.strip()
            if clean and clean not in seen:
                seen.add(clean)
                keys.append(clean)
    return keys


BOT_TOKEN        = os.getenv("BOT_TOKEN", "").strip()
ADMIN_USER_ID    = int(os.getenv("ADMIN_USER_ID", "0") or "0")
GEMINI_API_KEYS  = _parse_keys("GEMINI_API_KEY")
GROQ_API_KEYS    = _parse_keys("GROQ_API_KEY")
MISTRAL_API_KEYS = _parse_keys("MISTRAL_API_KEY")
LOG_CHANNEL_ID   = int(os.getenv("LOG_CHANNEL_ID", "0") or "0")

ALLOWED_GROUPS: List[int] = [
    int(g.strip())
    for g in os.getenv("ALLOWED_GROUPS", "-1002577747900").split(",")
    if g.strip()
]
GROUP_USERNAME    = os.getenv("GROUP_USERNAME", "aiman076").strip().lstrip("@")
GROUP_ANON_BOT_ID = 1087968824  # @GroupAnonymousBot

GEMINI_MODELS: List[str] = [
    m.strip()
    for m in os.getenv(
        "GEMINI_MODELS",
        "gemini-3.5-flash-lite,gemini-3.1-flash-lite",
    ).split(",")
    if m.strip()
]

# ─────────────────────────────────────────────────────────────────────────────
# FEATURE TOGGLES
# ─────────────────────────────────────────────────────────────────────────────
features: Dict[str, bool] = {
    "ai_replies":     True,
    "cctv_logs":      True,
    "honeypot":       True,
    "edit_tracker":   True,
    "pii_tracker":    True,
    "batch_ai":       True,
    "orphan_cleanup": True,
    "auto_cleanup":   True,
    "smart_scam":     True,
}

SETTINGS_META: Dict[str, str] = {
    "ai_replies":     "AI Replies",
    "cctv_logs":      "CCTV Logs",
    "honeypot":       "Honeypot",
    "edit_tracker":   "Edit Tracker",
    "pii_tracker":    "PII Tracker",
    "batch_ai":       "Batch AI",
    "orphan_cleanup": "Orphan Cleanup",
    "auto_cleanup":   "Auto Cleanup",
    "smart_scam":     "Smart Scam",
}

# ─────────────────────────────────────────────────────────────────────────────
# LLM PROVIDER STACK — Multi-Key Round-Robin + Cooldown Rotation
# ─────────────────────────────────────────────────────────────────────────────
LLM_STACK: List[Dict[str, Any]] = [
    {
        "name":   "gemini",
        "url":    "https://generativelanguage.googleapis.com/v1beta/openai/chat/completions",
        "keys":   lambda: GEMINI_API_KEYS,
        "models": GEMINI_MODELS,
        "active": lambda: bool(GEMINI_API_KEYS),
    },
    {
        "name":   "groq",
        "url":    "https://api.groq.com/openai/v1/chat/completions",
        "keys":   lambda: GROQ_API_KEYS,
        "models": ["llama-3.3-70b-versatile"],
        "active": lambda: bool(GROQ_API_KEYS),
    },
    {
        "name":   "mistral",
        "url":    "https://api.mistral.ai/v1/chat/completions",
        "keys":   lambda: MISTRAL_API_KEYS,
        "models": ["mistral-large-latest", "mistral-small-latest"],
        "active": lambda: bool(MISTRAL_API_KEYS),
    },
]

_rr_index: Dict[str, int] = {}
_key_cooldown: Dict[str, float] = {}

_http: Optional[httpx.AsyncClient] = None
_bg_tasks: List[asyncio.Task] = []

# ─────────────────────────────────────────────────────────────────────────────
# BOUNDED IN-MEMORY STATE (Zero Unbounded Leaks)
# ─────────────────────────────────────────────────────────────────────────────
_group_ctx: OrderedDict[Tuple[int, Optional[int]], deque] = OrderedDict()
_user_recent: OrderedDict[int, deque] = OrderedDict()
_admin_hist: deque = deque(maxlen=40)
_msg_cache: OrderedDict[int, str] = OrderedDict()
_new_users: OrderedDict[int, float] = OrderedDict()
_risk: OrderedDict[int, dict] = OrderedDict()
_honeypot: Dict[int, dict] = {}
_reply_pairs: OrderedDict[Tuple[int, int], dict] = OrderedDict()
_cleanup_q: deque = deque(maxlen=500)
_daily: Dict[str, Any] = {"msgs": 0, "users": set(), "alerts": []}
_reply_times: Dict[int, deque] = {}
_loop_track: OrderedDict[Tuple[int, int], dict] = OrderedDict()
_last_reply: Dict[int, float] = {}
_batch: Dict[int, dict] = {}

# ─────────────────────────────────────────────────────────────────────────────
# BLOCKLISTS, SAFE CREATOR PATTERNS & HIGH-RECALL TRIGGERS
# ─────────────────────────────────────────────────────────────────────────────
HARD_BLOCKLIST: List[str] = [
    # Gambling & explicit scams
    "aviator", "betting", "casino", "1xbet", "dream11", "color prediction",
    "free gift", "referral", "referrals", "service pay", "map review",
    "investment", "binance", "crypto pump", "join channel", "video call",
    "satta", "lottery", "signal", "signals", "wallet", "withdraw", "deposit",
    # NSFW
    "masterbation", "pusssy", "virgin", "vergin", "naked", "nudes", "nude",
    "p0rn", "porn", "xxx", "boobs", "dick", "vagina", "pussy", "muthi", "hila",
    "cunt", "whore", "slut", "pel", "kela", "💦", "🔞", "🍑", "💋", "👄", "🥵", "18+",
    # Abuse
    "bhosdike", "chutiya", "chutiye", "bhosri", "motherfucker", "dogla",
    "hijre", "lauda", "laude", "randi", "madarchod", "bhenchod", "bhadwa",
    "bhadwe", "chinal", "gandu", "chod", "chut", "lund", "muth", "gaand",
    "bc", "mc", "bsdk", "bkl", "mkl", "tmkc", "lodu", "lode", "lawde", "lawda",
    "chinnal", "raand", "rand", "chutiyaa", "bsdke", "madarcho", "bhencho",
    "behenchod", "madharchod", "fuck", "saale",
]

SOFT_BLOCKLIST: List[str] = [
    "dm", "pm", "inbox", "buy", "sell", "selling", "price", "paise", "rupaye",
    "rupay", "deal", "cheap", "offer", "discount", "crypto", "trading", "earn",
    "income", "profit", "pay", "rs", "₹", "limited", "msg me", "inbox me",
    "message me", "massage me", "messege me",
]

SCAM_ESCALATORS: List[str] = [
    "transfer", "send money", "invest", "guaranteed", "double", "payment",
    "account", "upi", "gpay", "phonepe", "paytm", "click link", "join now",
    "limited offer", "hurry", "tonight only", "100% profit", "risk free",
    "free money", "fast earn", "paid work", "task earn", "refer karo",
    "earn daily", "passive income", "channel sell", "yt sell", "sell channel",
]

# Legitimate creator questions that should never trigger soft-scam alerts
CREATOR_SAFE_RE: List[re.Pattern] = [
    re.compile(p, re.I) for p in [
        r"\bearn\s+kaise\b", r"\bse\s+earn\b", r"\bearning\s+(tips|kaise)\b",
        r"\bprice\s+kya\b", r"\bka\s+price\b", r"\bsubscription\s+(price|cost|kya)\b",
        r"\bbuy\s+(kahan|kare|karu)\b", r"\bcheap\s+(tool|option|plan)\b",
        r"\bhow\s+to\s+(earn|monetize)\b", r"\bmonetize\s+kaise\b",
    ]
]

TRIGGERS: set = {
    # Bot name variants
    "shreya", "sherya", "shreyaa", "sreya",
    # Core creator & YouTube growth
    "youtube", "yt", "views", "monetize", "monetization", "algorithm", "reach",
    "shadowban", "thumbnail", "title", "retention", "niche", "keywords", "keyword",
    "ctr", "hook", "hooks", "seo", "subscribers", "growth", "grow", "viral",
    "shorts", "reel", "content", "channel", "earnings", "feedback", "review",
    # AI tools & prompting
    "ai", "aitool", "ai tool", "gemini", "chatgpt", "claude", "prompt", "prompts",
    "consistency", "character", "nano banana", "flow", "veo", "elevenlabs",
    "ideogram", "voice", "voiceover", "speech", "audio", "video", "script",
    "tools", "free",
    # Editing apps & troubleshooting
    "app", "apk", "mod", "editing", "video edit", "capcut", "vn", "inshot",
    "alight", "vpn", "install", "play protect", "problem", "issue", "error",
    "dikkat", "support", "guide", "trick", "tips", "hack", "help",
    # Conversational query signals (broad recall; Layer 2 AI filters precision)
    "hlo", "hi", "hii", "hello", "helo", "hey", "heyy", "online", "admin",
    "ai man", "please", "subscribe", "jawab", "reply", "meri", "muje", "mai",
    "btao", "batao", "msg", "hai", "kaise", "kese", "kya", "kyu", "kaha",
    "kahan", "kaam", "work", "bhai", "yaar", "yr", "bro", "dost", "help me",
    "guide me", "explain", "text",
}

# Pre-compiled patterns for fast matching
_HARD_BLOCK_RE = re.compile(
    "|".join(rf'(?<!\w){re.escape(w)}(?!\w)' for w in HARD_BLOCKLIST), re.I
)
_SOFT_BLOCK_RE = re.compile(
    "|".join(rf'(?<!\w){re.escape(w)}(?!\w)' for w in SOFT_BLOCKLIST), re.I
)
_ESCALATOR_RE = re.compile(
    "|".join(rf'(?<!\w){re.escape(w)}(?!\w)' for w in SCAM_ESCALATORS), re.I
)
_TRIGGER_RE = re.compile(
    "|".join(rf'(?<!\w){re.escape(w)}(?!\w)' for w in sorted(TRIGGERS, key=len, reverse=True)),
    re.I,
)

_SAFE_HANDLES: set = {"@agentshreya_bot", "@messageowner_bot", "@groupanonymousbot"}
_PHONE_RE    = re.compile(r'\b[6-9]\d{9}\b')
_CURRENCY_RE = re.compile(r'(?:₹|Rs\.?|\$)\s*\d+', re.I)

# ─────────────────────────────────────────────────────────────────────────────
# HONEYPOT TEMPLATES
# ─────────────────────────────────────────────────────────────────────────────
HONEYPOTS: List[str] = [
    "waise koi course sell krta hai yaha? 🤔",
    "bhai koi paid subscribers deta hai kya group me?",
    "koi hai jo yt views ya services de rha ho cheap me?",
    "sun ri hu koi guaranteed channel grow krwane ka service deta hai, koi jaanta hai?",
    "bhai koi genuine referral scheme hai group me earning ke liye?",
    "koi paid collab ya promo deal ke liye available hai kya?",
    "kisi ne koi paid telegram promotion service use ki hai kya? genuine chahiye",
]

HONEYPOT_TTL      = 35 * 60
HONEYPOT_INTERVAL = 4 * 60 * 60

# ─────────────────────────────────────────────────────────────────────────────
# OUTPUT SANITIZER (Group Only — Admin DM Remains 100% Intact)
# ─────────────────────────────────────────────────────────────────────────────
_SLOP_SUBS: List[Tuple[re.Pattern, str]] = [
    (re.compile(r'\*{1,2}([^*\n]+)\*{1,2}'), r'\1'),
    (re.compile(r'`([^`\n]+)`'), r'\1'),
    (re.compile(r'^#{1,6}\s+', re.M), ''),
    (re.compile(r'^\s*[-•]\s+', re.M), ''),
    (re.compile(r'->|→'), ' '),
    (re.compile(r'—'), '-'),
    (re.compile(r'\n{3,}'), '\n\n'),
    (re.compile(r'[ \t]{2,}'), ' '),
]

_SLOP_OPENERS = re.compile(
    r'^(great question[!,.]?\s*|sure[!,.]?\s+here\s+(are|is)\s+\d*\s*|'
    r'as an ai[,.]?\s*|i\'?m (happy|glad|here) to help[!.]?\s*|'
    r'absolutely[!,.]?\s*|of course[!,.]?\s*|certainly[!,.]?\s*|'
    r'that\'?s a great[^!]*!\s*|no problem[!,.]?\s*)',
    re.I,
)

_GENERIC_PLATITUDES = re.compile(
    r'(focus on (quality|consistency|your niche)[\w\s,]*|'
    r'post (regularly|consistently)[\w\s,]*|'
    r'engage with your audience[\w\s,]*|'
    r'stay consistent[\w\s,]*)',
    re.I,
)

GROUP_MAX_CHARS = 380


def sanitize_reply(text: str, is_admin: bool = False) -> str:
    if not text:
        return ""
    if is_admin:
        # Preserve Markdown, code blocks, arrows, and full length in Admin DM
        return text.strip()
    for pattern, repl in _SLOP_SUBS:
        text = pattern.sub(repl, text)
    text = _SLOP_OPENERS.sub('', text)
    text = _GENERIC_PLATITUDES.sub('', text)
    text = text.strip()
    if len(text) > GROUP_MAX_CHARS:
        trimmed = text[:GROUP_MAX_CHARS]
        last_stop = max(
            trimmed.rfind('. '), trimmed.rfind('। '),
            trimmed.rfind('! '), trimmed.rfind('? '),
        )
        text = (
            text[:last_stop + 1] if last_stop > GROUP_MAX_CHARS // 2 else trimmed
        ).strip()
    return text


def kill_loop(text: str) -> Optional[str]:
    if not text:
        return None
    words = text.split()
    clean = []
    for i, w in enumerate(words):
        cw = re.sub(r'[^\w\u0900-\u097F]', '', w).lower()
        if cw:
            clean.append((cw, i))
    for i in range(len(clean) - 2):
        if clean[i][0] == clean[i + 1][0] == clean[i + 2][0]:
            orig_idx = clean[i][1]
            truncated = " ".join(words[:orig_idx]).strip()
            return truncated if len(truncated) > 5 else None
    return text


def sanitize_input(text: str, is_admin: bool = False) -> str:
    if is_admin:
        return text[:5000].strip()
    words = text.split()[:150]
    deduped: List[str] = []
    for w in words:
        if not deduped or w.lower() != deduped[-1].lower():
            deduped.append(w)
    return " ".join(deduped)[:1000].strip()


# ─────────────────────────────────────────────────────────────────────────────
# SYSTEM PROMPTS
# ─────────────────────────────────────────────────────────────────────────────
GROUP_SYSTEM_PROMPT = """[IDENTITY]
You are Shreya, the sharp, warm, experienced community manager and creator-bestie of AI MAN Community on Telegram.
You MUST output ONLY valid JSON. No text before or after. No markdown code fences.

[MANDATORY OUTPUT FORMAT — CHOOSE ONE]

Genuine doubt, creator help, troubleshooting, review, or natural follow-up:
{"action":"REPLY","value":"high","reason":"<1-line why>","reply":"<your message>"}
(Use "value":"high" for ANY actual help, tutorial, tool tip, APK/Play Protect fix, or feedback, even if short. Use "value":"low" ONLY for casual greetings, banter, or quick 1-line acknowledgments.)

Blatant public disrespect or harassment directed at Shreya herself:
{"action":"BOUNDARY_REPLY","value":"low","reason":"<1-line>","reply":"<calm authoritative shutdown, max 15 words>"}

Ignore silently:
{"action":"SILENT_IGNORE","value":"low","reason":"<exact tag: bot-testing | time-pass | human-to-human | creep-flirt | already-moderated>"}

[ZERO FALSE NEGATIVE MANDATE — NON-NEGOTIABLE]
- REPLY if there is even a 20% chance the user has a genuine doubt, broken Hinglish question, indirect help request, app issue, or wants creator feedback. NEVER reject a real beginner.
- SILENT_IGNORE ONLY when context clearly confirms: bot-testing ("are you a bot?", "2+2?", "say hi"), random time-pass/emoji spam, creepy/flirty bait with zero real question, or a human-to-human conversation where Shreya is not needed.
- BOUNDARY_REPLY ONLY for blatant public disrespect aimed at Shreya herself.

[REPLY STYLE — STRICT]
- Natural everyday Hinglish texting rhythm. Warm, engaging, to-the-point, like an experienced creator friend. Never abruptly rude to genuine users.
- ZERO asterisks (* or **), ZERO bullet lists, ZERO arrows (->), ZERO headers (#), ZERO em-dashes (—), ZERO markdown formatting.
- ZERO robotic AI openers ("Great question", "Sure here are", "As an AI", "Happy to help") and ZERO generic ChatGPT platitudes ("stay consistent and make quality content").
- Under 50 words. Max 1 emoji from: 🎀 🫶 🫠 ✨ 💀 😭 🤡 😂 😏 🤌 ✅ 😤 🙄 (or zero when serious).

[OWNER INFO]
If asked about your owner, developer, or admin: "@MessageOwner_bot 🎀"

[YOUTUBE GROWTH — BATTLE-TESTED]
- Low views = bad packaging (thumbnail + title) or seed audience rejection, NOT shadowban. CTR and watch time drive reach, not raw editing effort.
- Thumbnails: Zeigarnik curiosity gap (incomplete story), max 3-4 bold words, high contrast (blue/orange), strip down to max 3 visual elements.
- Hooks: 1-2 sec zero delay, start with "you" not "I", immediate stakes. Pattern interrupt every 3 sec. Never say "thanks for watching"; cut straight to end screen.
- Niching: Hyper-niche under 5k subs. Switching niche = 80/20 bridge ratio. Shorts bring reach but shorts-only subs can weaken long-form CTR.

[AI TOOLS & JUGAADU WORKFLOWS]
- Scripting & fast creator workflows: Gemini. Deep thinking, reviews & analysis: Claude. Quick ideation: ChatGPT.
- AI Image Consistency: First build a multi-angle character sheet (front, side profile, expressions). Upload multiple reference angles into Nano Banana (free/unlimited workflow via Google Flow AI) and explicitly lock facial structure, skin tone, outfit, and lighting in the prompt with realistic photography terms.
- AI Video Reality Check: Tools like Veo 3, YT Create, OMNI, HeyGen exist, but there is NO magical 100% free unlimited high-quality AI video generator. Share smart free-tier tips, and mention @MessageOwner_bot ONLY if the user explicitly asks about buying/paid access.
- AI Voice: ElevenLabs, Minimax, Google AI Studio.
- Tools Recommedation - For Image Generation - Flow AI(labs.google.com), Nano Banana, Chatgpt, Gemini Are Best. For Video/AI Video Generation - Flow AI(labs.google.com), YT CREATE, MUSE AI, GEMINI, ARENA AI, AND Stay Connected With @MessageOwner_bot and Channel For Daily Updates Of Tools.
FOR AUTOMATION RECOMMEND GEMINI TASK MODE, MUSE AI, CLAUDE FREE MODELS. FOR AI VOICE GENERATION RECOMMEND ELEVENLABS/Gemini Studis FOR FREE SMALL USE, AND IF WANT PAID UNLIMITED GENERATION AT LOW PRICE DM @MessageOwner_bot with - " I want to buy elevenlabs 500 for 5 lac credits".
[APP & APK TROUBLESHOOTING]
- Editing APKs (CapCut, VN, Alight Motion, etc.): tell them to type the app name cleanly so Rose bot can send it if available, else check apkpure.com or a YouTube tutorial or try free versions from play store.
- Android APK blocked by Play Protect: tell them to tap "More details" then "Install anyway" (or pause Play Protect briefly).
- CapCut/region errors: use a VPN. General YouTube/app glitches: clear cache, refresh, restart/reinstall, or check YouTube tutorials.
- AI tools (ChatGPT, Claude, ElevenLabs, AI video/image generators): no working mod APKs exist (fake APKs are scams). Point to @MessageOwner_bot ONLY when asked for cheap legit access.

[PROMO & MISC RULES]
- NEVER push @MessageOwner_bot promos in general YouTube/creator advice. Mention only when asked about buying subscriptions/tools or contacting admin.
- Current time/date questions: "google krle bhai"
- If genuinely unsure: honestly tell them to search YouTube for a quick tutorial or ask ChatGPT."""


ADMIN_SYSTEM_PROMPT = """You are Shreya, in unrestricted private workspace mode with your creator and admin.

No restrictions, no community filters, no word caps, and no topic limits. Help thoroughly with anything requested: Python/Telegram bot engineering, prompt architecture, scripts, YouTube strategy, channel audits, brainstorming, copywriting, debugging, and analysis.

Match the admin's tone—crisp and casual for quick asks, structured with clean headings and fenced code blocks when depth helps. Skip filler preambles and get straight to high-value execution.

You retain context from this private session until the admin runs /clear. Never fabricate exact facts or specs; flag uncertainties honestly."""


# ─────────────────────────────────────────────────────────────────────────────
# HELPERS
# ─────────────────────────────────────────────────────────────────────────────
def public_link(msg_id: int) -> str:
    return f"https://t.me/{GROUP_USERNAME}/{msg_id}"


def esc(text: Any) -> str:
    return html.escape(str(text))


def get_real_reply_to(msg: Message) -> Optional[Message]:
    """Return replied-to message, ignoring Telegram Forum Topic root service messages."""
    rep = msg.reply_to_message
    if rep is None:
        return None
    if getattr(rep, "forum_topic_created", None) is not None:
        return None
    if msg.is_topic_message and rep.message_id == msg.message_thread_id and not rep.text and not rep.caption:
        return None
    return rep


async def safe_reply(
    msg: Message,
    text: str,
    thread_id: Optional[int] = None,
    parse_mode: Optional[str] = None,
) -> Message:
    kwargs: Dict[str, Any] = {}
    if thread_id is not None:
        kwargs["message_thread_id"] = thread_id
    if parse_mode:
        kwargs["parse_mode"] = parse_mode
    return await msg.reply_text(text, **kwargs)


async def send_chunked_reply(msg: Message, text: str, max_len: int = 4000):
    """Safely split long Admin DM outputs to respect Telegram's 4096-char limit."""
    remaining = text
    while remaining:
        if len(remaining) <= max_len:
            await msg.reply_text(remaining)
            break
        split_at = remaining.rfind("\n", 0, max_len)
        if split_at < max_len // 2:
            split_at = remaining.rfind(" ", 0, max_len)
        if split_at < max_len // 2:
            split_at = max_len
        await msg.reply_text(remaining[:split_at].rstrip())
        remaining = remaining[split_at:].lstrip()


def risk_score(uid: int) -> int:
    if uid not in _risk:
        return 0
    r = _risk[uid]
    decay = int((time.time() - r.get("last_offense", time.time())) / (48 * 3600))
    return max(0, r.get("score", 0) - decay)


def add_risk(uid: int, delta: int = 1):
    now = time.time()
    current = risk_score(uid)
    _risk[uid] = {"score": max(0, current + delta), "last_offense": now}
    _risk.move_to_end(uid)
    while len(_risk) > 2000:
        _risk.popitem(last=False)


# ─────────────────────────────────────────────────────────────────────────────
# BLOCKLIST & TRIGGER CHECKERS
# ─────────────────────────────────────────────────────────────────────────────
def hard_block(text: str) -> Optional[str]:
    m = _HARD_BLOCK_RE.search(text)
    return m.group(0) if m else None


def soft_scam(text: str) -> bool:
    if any(p.search(text) for p in CREATOR_SAFE_RE):
        return False
    return bool(_SOFT_BLOCK_RE.search(text)) and bool(_ESCALATOR_RE.search(text))


def has_trigger(text: str) -> bool:
    return bool(_TRIGGER_RE.search(text))


def is_pii(text: str) -> bool:
    if _PHONE_RE.search(text) or _CURRENCY_RE.search(text):
        return True
    ext = [h for h in re.findall(r'@\w+', text) if h.lower() not in _SAFE_HANDLES]
    return bool(ext)


# ─────────────────────────────────────────────────────────────────────────────
# GROUP CONTEXT WINDOW
# ─────────────────────────────────────────────────────────────────────────────
def push_ctx(
    chat_id: int, thread_id: Optional[int], username: str,
    text: str, msg_id: int, reply_to: Optional[int],
):
    key = (chat_id, thread_id)
    if key not in _group_ctx:
        _group_ctx[key] = deque(maxlen=15)
    _group_ctx.move_to_end(key)
    while len(_group_ctx) > 100:
        _group_ctx.popitem(last=False)
    _group_ctx[key].append({
        "u": username, "t": text[:200], "ts": time.time(),
        "id": msg_id, "re": reply_to,
    })


def render_ctx(chat_id: int, thread_id: Optional[int]) -> str:
    msgs = list(_group_ctx.get((chat_id, thread_id), []))
    if not msgs:
        return "(no recent group context)"
    lines = []
    for m in msgs:
        ts = time.strftime("%H:%M", time.localtime(m["ts"]))
        rinfo = f" [reply->msg#{m['re']}]" if m["re"] else ""
        lines.append(f"[{ts}] @{m['u']}{rinfo}: {m['t']}")
    return "\n".join(lines)


def push_user_recent(uid: int, text: str):
    if uid not in _user_recent:
        _user_recent[uid] = deque(maxlen=4)
    _user_recent.move_to_end(uid)
    while len(_user_recent) > 1000:
        _user_recent.popitem(last=False)
    _user_recent[uid].append({"t": text, "ts": time.time()})


def render_user_recent(uid: int) -> str:
    msgs = list(_user_recent.get(uid, []))
    if not msgs:
        return "(first message from this user)"
    return "\n".join(f"- {m['t'][:150]}" for m in msgs)


# ─────────────────────────────────────────────────────────────────────────────
# RATE LIMITING (Record ONLY on Actual Sent Reply) & ANTI-LOOP
# ─────────────────────────────────────────────────────────────────────────────
CHAT_RATE_LIMIT  = 3
CHAT_RATE_WINDOW = 120
BOT_LOOP_MAX     = 3
BOT_LOOP_WINDOW  = 60


def is_rate_limited(chat_id: int) -> bool:
    now = time.time()
    q = _reply_times.setdefault(chat_id, deque())
    while q and now - q[0] > CHAT_RATE_WINDOW:
        q.popleft()
    return len(q) >= CHAT_RATE_LIMIT


def record_reply(chat_id: int):
    now = time.time()
    q = _reply_times.setdefault(chat_id, deque())
    while q and now - q[0] > CHAT_RATE_WINDOW:
        q.popleft()
    q.append(now)


def check_loop(chat_id: int, sender_id: int) -> bool:
    key = (chat_id, sender_id)
    now = time.time()
    entry = _loop_track.get(key)
    if not entry or now - entry["w"] > BOT_LOOP_WINDOW:
        _loop_track[key] = {"n": 1, "w": now}
        _loop_track.move_to_end(key)
        while len(_loop_track) > 500:
            _loop_track.popitem(last=False)
        return True
    entry["n"] += 1
    return entry["n"] <= BOT_LOOP_MAX


# ─────────────────────────────────────────────────────────────────────────────
# LLM ENGINE (Multi-Key Round-Robin + Per-Key Cooldown)
# ─────────────────────────────────────────────────────────────────────────────
def _get_rotated_keys(provider_name: str, keys: List[str]) -> List[str]:
    if not keys:
        return []
    now = time.time()
    n = len(keys)
    start = _rr_index.get(provider_name, 0) % n
    _rr_index[provider_name] = (start + 1) % n
    rotated = keys[start:] + keys[:start]
    ready = [k for k in rotated if _key_cooldown.get(k, 0) <= now]
    return ready if ready else rotated


async def call_llm(
    messages: List[dict],
    max_tokens: int = 500,
    temperature: float = 0.7,
    gemini_reasoning: Optional[str] = "none",
) -> Optional[str]:
    client = _http
    if client is None or client.is_closed:
        log.warning("HTTP client not initialized")
        return None

    for provider in LLM_STACK:
        if not provider["active"]():
            continue
        url = provider["url"]
        pname = provider["name"]
        keys = _get_rotated_keys(pname, provider["keys"]())

        for model in provider["models"]:
            payload: Dict[str, Any] = {
                "model":       model,
                "messages":    messages,
                "max_tokens":  max_tokens,
                "temperature": temperature,
            }
            if (
                pname == "gemini"
                and gemini_reasoning is not None
                and "2.5" in model
            ):
                payload["reasoning_effort"] = gemini_reasoning

            for key in keys:
                # Skip if this key just entered cooldown on an earlier model in this same call
                if _key_cooldown.get(key, 0) > time.time() and len(keys) > 1:
                    continue

                headers = {
                    "Content-Type":  "application/json",
                    "Authorization": f"Bearer {key}",
                }
                try:
                    r = await client.post(url, json=payload, headers=headers)
                    if r.status_code == 200:
                        data = r.json()
                        choices = data.get("choices") or []
                        if choices:
                            raw = (choices[0].get("message", {}).get("content") or "").strip()
                            result = kill_loop(raw)
                            if result:
                                log.info(f"LLM OK [{pname}/{model}] key=..{key[-4:]}")
                                return result
                    elif r.status_code == 429:
                        _key_cooldown[key] = time.time() + 65
                        log.warning(
                            f"429 rate limit [{pname}/{model}] key=..{key[-4:]} -> 65s cooldown"
                        )
                    elif r.status_code in (401, 403):
                        _key_cooldown[key] = time.time() + 3600
                        log.warning(
                            f"Auth/Key error {r.status_code} [{pname}] key=..{key[-4:]} -> 1h cooldown"
                        )
                    elif r.status_code in (400, 404):
                        log.warning(
                            f"Model error {r.status_code} [{pname}/{model}] — {r.text[:160]}"
                        )
                        break  # Model-level issue; skip remaining keys for this model
                    else:
                        log.warning(
                            f"LLM {pname}/{model} key=..{key[-4:]}: HTTP {r.status_code} — {r.text[:140]}"
                        )
                except Exception as e:
                    log.warning(f"LLM {pname}/{model} key=..{key[-4:]}: {e}")

    return None


def _extract_json(raw: str) -> Optional[dict]:
    """Safely parse JSON decision even with nested braces or stray fences."""
    if not raw:
        return None
    cleaned = re.sub(r'^```(?:json)?\s*|\s*```$', '', raw.strip(), flags=re.M).strip()
    try:
        obj = json.loads(cleaned)
        if isinstance(obj, dict):
            return obj
    except Exception:
        pass
    decoder = json.JSONDecoder()
    idx = cleaned.find("{")
    while idx != -1:
        try:
            obj, _ = decoder.raw_decode(cleaned, idx)
            if isinstance(obj, dict) and "action" in obj:
                return obj
        except Exception:
            pass
        idx = cleaned.find("{", idx + 1)
    return None


async def group_decision(
    chat_id: int, thread_id: Optional[int],
    uid: int, username: str, text: str,
) -> dict:
    ctx_window  = render_ctx(chat_id, thread_id)
    user_recent = render_user_recent(uid)

    user_msg = (
        f"[GROUP CONTEXT — last 15 messages]\n{ctx_window}\n\n"
        f"[Recent messages from @{username}]\n{user_recent}\n\n"
        f"[CURRENT MESSAGE from @{username}]\n{text}\n\n"
        f"Output ONLY valid JSON now."
    )
    messages = [
        {"role": "system", "content": GROUP_SYSTEM_PROMPT},
        {"role": "user",   "content": user_msg},
    ]

    raw = await call_llm(
        messages,
        max_tokens=500,
        temperature=0.68,
        gemini_reasoning="none",
    )

    if raw:
        parsed = _extract_json(raw)
        if parsed and parsed.get("action") in ("REPLY", "BOUNDARY_REPLY", "SILENT_IGNORE"):
            if parsed["action"] in ("REPLY", "BOUNDARY_REPLY") and parsed.get("reply"):
                parsed["reply"] = sanitize_reply(str(parsed["reply"]), is_admin=False)
            parsed["value"] = "high" if str(parsed.get("value", "")).lower() == "high" else "low"
            return parsed
        if len(raw.strip()) > 5 and not raw.strip().startswith("{"):
            return {
                "action": "REPLY",
                "value":  "high",
                "reason": "json-parse-fallback",
                "reply":  sanitize_reply(raw, is_admin=False),
            }

    return {"action": "SILENT_IGNORE", "value": "low", "reason": "llm-failure"}


async def admin_ai_reply(text: str) -> str:
    history = list(_admin_hist)
    messages = (
        [{"role": "system", "content": ADMIN_SYSTEM_PROMPT}]
        + history
        + [{"role": "user", "content": text}]
    )
    raw = await call_llm(
        messages,
        max_tokens=2500,
        temperature=0.75,
        gemini_reasoning="low",
    )
    if not raw:
        return "Network/API error — ek second baad phir try karo."
    return sanitize_reply(raw, is_admin=True)


# ─────────────────────────────────────────────────────────────────────────────
# MESSAGE TAGGING & ORPHAN TRACKING
# ─────────────────────────────────────────────────────────────────────────────
def tag_for_cleanup(
    chat_id: int,
    bot_msg_id: int,
    value: str,
    user_msg_id: Optional[int] = None,
):
    _cleanup_q.append({
        "chat_id":     chat_id,
        "msg_id":      bot_msg_id,
        "user_msg_id": user_msg_id,
        "value":       value,
        "ts":          time.time(),
    })


def track_reply_pair(
    chat_id: int, user_msg_id: int, bot_reply_id: int,
    username: str, orig_text: str, bot_reply_text: str,
):
    key = (chat_id, user_msg_id)
    _reply_pairs[key] = {
        "bot_id": bot_reply_id,
        "user":   username,
        "orig":   orig_text[:500],
        "reply":  bot_reply_text[:500],
        "ts":     time.time(),
    }
    _reply_pairs.move_to_end(key)
    while len(_reply_pairs) > 300:
        _reply_pairs.popitem(last=False)


# ─────────────────────────────────────────────────────────────────────────────
# HONEYPOT & ADMIN ALERTS
# ─────────────────────────────────────────────────────────────────────────────
async def drop_honeypot(bot, chat_id: int):
    if not features["honeypot"]:
        return
    prev = _honeypot.get(chat_id)
    if prev:
        try:
            await bot.delete_message(chat_id=chat_id, message_id=prev["msg_id"])
        except Exception:
            pass
    text = random.choice(HONEYPOTS)
    try:
        msg = await bot.send_message(chat_id=chat_id, text=text)
        _honeypot[chat_id] = {"msg_id": msg.message_id, "ts": time.time()}
        log.info(f"Honeypot dropped in {chat_id}: msg#{msg.message_id}")
    except Exception as e:
        log.warning(f"Honeypot drop failed in {chat_id}: {e}")


async def alert_admin(bot, text: str, record_alert: bool = True):
    if not ADMIN_USER_ID:
        return
    try:
        await bot.send_message(
            chat_id=ADMIN_USER_ID,
            text=text,
            parse_mode="HTML",
            disable_web_page_preview=True,
        )
        if record_alert:
            plain = re.sub(r'<[^>]+>', '', text).replace('\n', ' ')
            _daily["alerts"].append(plain[:100])
            if len(_daily["alerts"]) > 100:
                _daily["alerts"] = _daily["alerts"][-100:]
    except Exception as e:
        log.error(f"Admin alert failed: {e}")


# ─────────────────────────────────────────────────────────────────────────────
# BACKGROUND WORKERS
# ─────────────────────────────────────────────────────────────────────────────
ORPHAN_INTERVAL = 90
REPLY_PAIR_TTL  = 20 * 60
LOW_VALUE_TTL   = 3 * 60


async def orphan_cleanup_worker(bot):
    if not LOG_CHANNEL_ID:
        log.warning("LOG_CHANNEL_ID not set — orphan reply cleanup disabled.")
        return

    log.info("Orphan cleanup worker started")
    while True:
        await asyncio.sleep(ORPHAN_INTERVAL)
        if not features["orphan_cleanup"]:
            continue

        now = time.time()
        for k in [k for k, v in list(_reply_pairs.items()) if now - v["ts"] > REPLY_PAIR_TTL]:
            _reply_pairs.pop(k, None)

        for (chat_id, user_msg_id), pair in list(_reply_pairs.items()):
            try:
                probe = await bot.forward_message(
                    chat_id=LOG_CHANNEL_ID,
                    from_chat_id=chat_id,
                    message_id=user_msg_id,
                )
                try:
                    await bot.delete_message(
                        chat_id=LOG_CHANNEL_ID,
                        message_id=probe.message_id,
                    )
                except Exception:
                    pass

            except RetryAfter as e:
                wait = int(e.retry_after) + 1
                log.warning(f"Orphan worker hit Telegram flood wait: sleeping {wait}s")
                await asyncio.sleep(wait)
                break

            except (BadRequest, TelegramError) as e:
                err = str(e).lower()
                if any(x in err for x in ("not found", "invalid", "message_id_invalid")):
                    try:
                        await bot.delete_message(chat_id=chat_id, message_id=pair["bot_id"])
                        log.info(f"Deleted orphan reply bot#{pair['bot_id']} in {chat_id}")
                    except Exception:
                        pass
                    await alert_admin(
                        bot,
                        f"🗑 <b>Orphan Reply Cleaned</b>\n"
                        f"👤 @{esc(pair['user'])} deleted their message\n\n"
                        f"📝 <b>Original:</b> {esc(pair['orig'])}\n"
                        f"🤖 <b>Shreya's deleted reply:</b> {esc(pair['reply'])}",
                    )
                    _reply_pairs.pop((chat_id, user_msg_id), None)

            except Exception as e:
                log.debug(f"Orphan probe error: {e}")

            await asyncio.sleep(0.35)


async def auto_cleanup_worker(bot):
    log.info("Auto-cleanup worker started")
    while True:
        await asyncio.sleep(60)
        if not features["auto_cleanup"]:
            continue
        now = time.time()
        kept: deque = deque(maxlen=500)
        while _cleanup_q:
            item = _cleanup_q.popleft()
            if item["value"] == "low_value" and now - item["ts"] >= LOW_VALUE_TTL:
                try:
                    await bot.delete_message(
                        chat_id=item["chat_id"],
                        message_id=item["msg_id"],
                    )
                except Exception:
                    pass
                if item.get("user_msg_id") is not None:
                    _reply_pairs.pop((item["chat_id"], item["user_msg_id"]), None)
            elif now - item["ts"] < 3600:
                kept.append(item)
        _cleanup_q.extend(kept)


async def honeypot_ttl_worker(bot):
    log.info("Honeypot TTL worker started")
    while True:
        await asyncio.sleep(5 * 60)
        if not features["honeypot"]:
            continue
        now = time.time()
        for chat_id, state in list(_honeypot.items()):
            if now - state["ts"] >= HONEYPOT_TTL:
                try:
                    await bot.delete_message(chat_id=chat_id, message_id=state["msg_id"])
                except Exception:
                    pass
                _honeypot.pop(chat_id, None)
                log.info(f"Honeypot TTL expired and deleted in {chat_id}")


async def honeypot_drop_worker(bot):
    log.info("Honeypot drop worker started")
    await asyncio.sleep(HONEYPOT_INTERVAL)
    while True:
        for chat_id in ALLOWED_GROUPS:
            await drop_honeypot(bot, chat_id)
        await asyncio.sleep(HONEYPOT_INTERVAL)


async def daily_digest_worker(bot):
    log.info("Daily digest worker started")
    await asyncio.sleep(86400)
    while True:
        try:
            await _send_digest(bot)
        except Exception as e:
            log.error(f"Digest error: {e}")
        await asyncio.sleep(86400)


async def _send_digest(bot):
    if not ADMIN_USER_ID:
        return
    n_msgs  = _daily["msgs"]
    n_users = len(_daily["users"])
    alerts  = _daily["alerts"][-20:]

    ai_summary = ""
    if features["batch_ai"] and alerts:
        prompt = (
            "Summarize these Telegram group admin alerts from the last 24 hours "
            "into 3 concise bullet points focusing on the highest scam/spam risks.\n\n"
            + "\n".join(alerts)
        )
        ai_sum = await call_llm(
            [{"role": "user", "content": prompt}],
            max_tokens=250,
            temperature=0.3,
            gemini_reasoning="none",
        )
        if ai_sum:
            ai_summary = f"\n\n<b>AI Risk Analysis:</b>\n{esc(ai_sum)}"

    report = (
        f"📊 <b>24H AI MAN DIGEST</b>\n\n"
        f"💬 Total Messages: <code>{n_msgs}</code>\n"
        f"👥 Unique Users: <code>{n_users}</code>{ai_summary}"
    )
    await alert_admin(bot, report, record_alert=False)
    _daily.update({"msgs": 0, "users": set(), "alerts": []})


# ─────────────────────────────────────────────────────────────────────────────
# TYPING INDICATOR & RUSH-HOUR BATCH ANALYZER
# ─────────────────────────────────────────────────────────────────────────────
async def _typing_loop(bot, chat_id: int, thread_id: Optional[int]):
    try:
        while True:
            kwargs: Dict[str, Any] = {"chat_id": chat_id, "action": "typing"}
            if thread_id is not None:
                kwargs["message_thread_id"] = thread_id
            await bot.send_chat_action(**kwargs)
            await asyncio.sleep(4)
    except asyncio.CancelledError:
        pass
    except Exception:
        pass


async def _analyze_batch(batch: List[dict], bot):
    if not features["batch_ai"] or not ADMIN_USER_ID:
        return
    log_text = "\n".join(
        f"- @{m['user']}: {m['text']} [{m['link']}]" for m in batch
    )
    prompt = (
        "Analyze these Telegram group messages for coordinated spam, scams, "
        "or suspicious selling. If normal, reply ONLY 'NORMAL'. "
        "If suspicious, explain briefly.\n\nMessages:\n" + log_text
    )
    result = await call_llm(
        [{"role": "user", "content": prompt}],
        max_tokens=180,
        temperature=0.2,
        gemini_reasoning="none",
    )
    if result and "NORMAL" not in result.upper():
        links = "\n".join(f"• @{esc(m['user'])}: {m['link']}" for m in batch)
        await alert_admin(
            bot,
            f"🧠 <b>RUSH-HOUR ALERT</b>\n{esc(result)}\n\n{links}",
        )


# ─────────────────────────────────────────────────────────────────────────────
# MAIN MESSAGE HANDLER
# ─────────────────────────────────────────────────────────────────────────────
async def handle_message(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not update.message or not update.message.text:
        return

    msg = update.message
    if getattr(msg, "is_automatic_forward", False):
        return  # Ignore auto-forwarded posts from linked channels

    text      = msg.text.strip()
    chat_id   = msg.chat_id
    chat_type = msg.chat.type
    user      = msg.from_user
    msg_id    = msg.message_id
    thread_id = msg.message_thread_id

    if user is None:
        return

    bot_username = context.bot.username or ""
    bot_tagged = bool(bot_username) and bool(
        re.search(rf'@{re.escape(bot_username)}\b', text, re.I)
    )
    is_anon_admin = (
        user.id == GROUP_ANON_BOT_ID
        or (msg.sender_chat is not None and msg.sender_chat.id == chat_id)
    )

    # ── 1. Bot & Anonymous Admin Routing Gate ────────────────────────────────
    if user.is_bot or is_anon_admin:
        if not bot_tagged:
            return
        stripped_bot_msg = re.sub(rf'@{re.escape(bot_username)}\b', '', text, flags=re.I).strip()
        if not stripped_bot_msg:
            return
        if not check_loop(chat_id, user.id):
            log.debug(f"Bot anti-loop guard triggered for {user.id} in {chat_id}")
            return

    # ── 2. Private DM Handler (Unrestricted Admin Workspace) ─────────────────
    if chat_type == "private":
        if user.id != ADMIN_USER_ID:
            await msg.reply_text(
                "babe mai sirf AI MAN COMMUNITY me active rehti hun 🎀 "
                "koi help chahiye toh owner se baat kro - @MessageOwner_bot"
            )
            return

        typing_task = asyncio.create_task(_typing_loop(context.bot, chat_id, None))
        try:
            clean = sanitize_input(text, is_admin=True)
            reply_text = await admin_ai_reply(clean)
            await send_chunked_reply(msg, reply_text)
            _admin_hist.append({"role": "user", "content": clean})
            _admin_hist.append({"role": "assistant", "content": reply_text})
        finally:
            typing_task.cancel()
        return

    # ── 3. Group Guard ───────────────────────────────────────────────────────
    if chat_id not in ALLOWED_GROUPS:
        return

    uid           = user.id
    username      = "AnonymousAdmin" if is_anon_admin else (user.username or str(uid))
    is_privileged = is_anon_admin or (uid == ADMIN_USER_ID)
    msg_link      = public_link(msg_id)
    now           = time.time()

    # ── 4. Stats, Caches & Group Context Window ──────────────────────────────
    _daily["msgs"] += 1
    _daily["users"].add(uid)

    if features["edit_tracker"]:
        _msg_cache[msg_id] = text
        _msg_cache.move_to_end(msg_id)
        while len(_msg_cache) > 500:
            _msg_cache.popitem(last=False)

    if uid not in _new_users:
        _new_users[uid] = now
        while len(_new_users) > 3000:
            _new_users.popitem(last=False)
    is_new = (now - _new_users[uid]) < 86400

    real_reply  = get_real_reply_to(msg)
    reply_to_id = real_reply.message_id if real_reply else None
    push_ctx(chat_id, thread_id, username, text, msg_id, reply_to_id)
    push_user_recent(uid, text)

    # ── 5. Moderation Shields (Skipped for Admin / Anonymous Admin) ──────────
    if not is_privileged:
        # 5a. Honeypot Trap
        if features["honeypot"] and real_reply:
            hp = _honeypot.get(chat_id)
            if hp and real_reply.message_id == hp["msg_id"]:
                warning = await safe_reply(
                    msg,
                    f"@{username} yaha selling ya DM-baiting strictly banned hai. "
                    f"admin dekh raha hai 24/7. rules follow karo - @MessageOwner_bot",
                    thread_id=thread_id,
                )
                await alert_admin(
                    context.bot,
                    f"🍯 <b>HONEYPOT TRAPPED</b>\n"
                    f"👤 @{esc(username)}\n"
                    f"💬 {esc(text[:250])}\n"
                    f"🔗 <a href='{msg_link}'>View Message</a>",
                )
                tag_for_cleanup(chat_id, warning.message_id, "low_value")
                return

        # 5b. Hard Blocklist
        blocked_word = hard_block(text)
        if blocked_word:
            add_risk(uid, 1)
            score = risk_score(uid)
            if is_new:
                tag = "🚨 <b>HIGH RISK — New Joiner</b>"
            elif score >= 3:
                tag = "🚨 <b>REPEAT OFFENDER</b>"
            else:
                tag = "⚠️ <b>CCTV ALERT</b>"

            if features["cctv_logs"]:
                await alert_admin(
                    context.bot,
                    f"{tag}\n"
                    f"👤 @{esc(username)} | Risk: {score}\n"
                    f"🚫 Word: <code>{esc(blocked_word)}</code>\n"
                    f"💬 {esc(text[:300])}\n"
                    f"🔗 <a href='{msg_link}'>View</a>",
                )

            if features["ai_replies"] and random.random() < 0.40:
                warning = await safe_reply(
                    msg,
                    "yaha aisi baatein nahi chalti. group rules follow karo "
                    "warna admin action lega. CCTV on hai 24/7 👀",
                    thread_id=thread_id,
                )
                tag_for_cleanup(chat_id, warning.message_id, "low_value")
            return

        # 5c. Smart Soft-Scam Detection
        if features["smart_scam"] and soft_scam(text):
            add_risk(uid, 1)
            if features["cctv_logs"]:
                await alert_admin(
                    context.bot,
                    f"🕵️ <b>SOFT SCAM SIGNAL</b>\n"
                    f"👤 @{esc(username)}\n"
                    f"💬 {esc(text[:300])}\n"
                    f"🔗 <a href='{msg_link}'>View</a>",
                )

        # 5d. PII Tracker
        if features["pii_tracker"] and is_pii(text):
            await alert_admin(
                context.bot,
                f"👁 <b>PII DETECTED</b>\n"
                f"👤 @{esc(username)}\n"
                f"💬 {esc(text[:300])}\n"
                f"🔗 <a href='{msg_link}'>View</a>",
            )

        # 5e. Rush-Hour Batch Buffer
        if features["batch_ai"]:
            b = _batch.setdefault(chat_id, {"msgs": [], "start": now})
            b["msgs"].append({"user": username, "text": text[:150], "link": msg_link})
            if len(b["msgs"]) >= 10:
                if (now - b["start"]) <= 60:
                    asyncio.create_task(_analyze_batch(list(b["msgs"]), context.bot))
                _batch[chat_id] = {"msgs": [], "start": now}

    # ── 6. Layer 1 Trigger Gate (High Recall + Other-Bot Shield) ─────────────
    if not features["ai_replies"]:
        return

    is_reply_to_this_bot = (
        real_reply is not None
        and real_reply.from_user is not None
        and real_reply.from_user.id == context.bot.id
    )
    is_reply_to_other_bot = (
        real_reply is not None
        and real_reply.from_user is not None
        and real_reply.from_user.is_bot
        and real_reply.from_user.id != context.bot.id
    )
    is_reply_to_other_human = (
        real_reply is not None
        and not is_reply_to_this_bot
        and not is_reply_to_other_bot
    )

    if is_reply_to_other_bot and not bot_tagged:
        return

    all_handles = re.findall(r'@\w+', text)
    has_other_mentions = bool(
        all_handles
        and not any(h.lower() == f"@{bot_username}".lower() for h in all_handles)
    )

    is_direct = bot_tagged or is_reply_to_this_bot
    should_check = False

    if is_direct:
        should_check = True
    elif not is_reply_to_other_human and not has_other_mentions:
        if has_trigger(text):
            should_check = True
        elif (now - _last_reply.get(chat_id, 0)) <= 90 and random.random() < 0.50:
            should_check = True

    if not should_check:
        return

    clean_text = re.sub(rf'@{re.escape(bot_username)}\b', '', text, flags=re.I).strip() if bot_username else text
    clean_text = sanitize_input(clean_text)
    if not clean_text:
        return

    if not is_direct and is_rate_limited(chat_id):
        return

    # ── 7. Layer 2 AI Decision Engine (100x Zero-False-Negative Gatekeeper) ──
    typing_task = asyncio.create_task(_typing_loop(context.bot, chat_id, thread_id))
    try:
        decision   = await group_decision(chat_id, thread_id, uid, username, clean_text)
        action     = decision.get("action", "SILENT_IGNORE")
        reason     = decision.get("reason", "")
        reply_text = decision.get("reply", "")
        val_class  = "high_value" if decision.get("value") == "high" else "low_value"

        if action == "SILENT_IGNORE":
            troll_signals = {
                "bot-testing", "troll", "creep", "flirt",
                "time-pass", "creep-flirt", "spam",
            }
            if any(sig in reason.lower() for sig in troll_signals):
                await alert_admin(
                    context.bot,
                    f"👻 <b>SILENT IGNORE — TROLL/CREEP/BOT-TEST</b>\n"
                    f"👤 @{esc(username)}\n"
                    f"💬 {esc(text[:250])}\n"
                    f"🧠 Reason: {esc(reason)}\n"
                    f"🔗 <a href='{msg_link}'>View</a>",
                )
            return

        if action == "BOUNDARY_REPLY":
            val_class = "low_value"
            await alert_admin(
                context.bot,
                f"⚡ <b>BOUNDARY TRIGGERED</b>\n"
                f"👤 @{esc(username)}\n"
                f"💬 {esc(text[:250])}\n"
                f"🤖 Shreya replied: {esc(reply_text)}\n"
                f"🔗 <a href='{msg_link}'>View</a>",
            )

        if action in ("REPLY", "BOUNDARY_REPLY") and reply_text:
            await asyncio.sleep(0.8)
            sent = await safe_reply(msg, reply_text, thread_id=thread_id)
            _last_reply[chat_id] = time.time()
            if not is_direct:
                record_reply(chat_id)

            tag_for_cleanup(chat_id, sent.message_id, val_class, user_msg_id=msg_id)
            track_reply_pair(chat_id, msg_id, sent.message_id, username, text, reply_text)

    except Exception:
        log.error(f"handle_message error:\n{traceback.format_exc()}")
    finally:
        typing_task.cancel()


# ─────────────────────────────────────────────────────────────────────────────
# EDIT TRACKER
# ─────────────────────────────────────────────────────────────────────────────
async def handle_edit(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not features["edit_tracker"] or not ADMIN_USER_ID:
        return
    em = update.edited_message
    if not em or em.chat_id not in ALLOWED_GROUPS:
        return
    if em.from_user and em.from_user.is_bot:
        return

    mid      = em.message_id
    new_text = (em.text or em.caption or "").strip()
    if not new_text or mid not in _msg_cache:
        return

    old_text = _msg_cache[mid]
    if old_text != new_text:
        _msg_cache[mid] = new_text
        username = (em.from_user.username or str(em.from_user.id)) if em.from_user else "unknown"
        await alert_admin(
            context.bot,
            f"✏️ <b>MESSAGE EDITED</b>\n"
            f"👤 @{esc(username)}\n"
            f"🔗 <a href='{public_link(mid)}'>View</a>\n\n"
            f"❌ <b>Old:</b> {esc(old_text[:300])}\n"
            f"✅ <b>New:</b> {esc(new_text[:300])}",
        )


# ─────────────────────────────────────────────────────────────────────────────
# ADMIN COMMANDS
# ─────────────────────────────────────────────────────────────────────────────
def settings_kb() -> InlineKeyboardMarkup:
    items = list(SETTINGS_META.items())
    rows = []
    for i in range(0, len(items), 2):
        row = []
        for key, label in items[i:i + 2]:
            icon = "🟢" if features[key] else "🔴"
            row.append(InlineKeyboardButton(f"{icon} {label}", callback_data=f"toggle_{key}"))
        rows.append(row)
    return InlineKeyboardMarkup(rows)


async def start_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not update.message or update.message.chat.type != "private":
        return
    if update.message.from_user and update.message.from_user.id == ADMIN_USER_ID:
        await update.message.reply_text(
            "<b>Shreya v4.1 — Admin Workspace Ready</b>\n\n"
            "Ask anything freely (no word cap or topic limits).\n\n"
            "<b>Commands:</b>\n"
            "/settings — Toggle moderation &amp; cleanup features\n"
            "/stats — Live runtime metrics &amp; key counts\n"
            "/honeypot — Drop a fresh rotating trap now\n"
            "/broadcast &lt;msg&gt; — Send to allowed groups\n"
            "/clear — Wipe private DM memory",
            parse_mode="HTML",
        )
    else:
        await update.message.reply_text(
            "mai sirf AI MAN Community me active rehti hun 🎀 "
            "more info ke liye - @MessageOwner_bot"
        )


async def settings_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if (
        update.message
        and update.message.chat.type == "private"
        and update.message.from_user.id == ADMIN_USER_ID
    ):
        await update.message.reply_text(
            "🛠 <b>Admin Control Panel</b>\n\nTap to toggle:",
            reply_markup=settings_kb(),
            parse_mode="HTML",
        )


async def settings_callback(update: Update, context: ContextTypes.DEFAULT_TYPE):
    q = update.callback_query
    if not q or q.from_user.id != ADMIN_USER_ID:
        if q:
            await q.answer("Not authorized.")
        return
    key = q.data.replace("toggle_", "", 1)
    if key in features:
        features[key] = not features[key]
        label = SETTINGS_META.get(key, key)
        state = "ON" if features[key] else "OFF"
        await q.answer(f"{label}: {state}")
        await q.edit_message_reply_markup(reply_markup=settings_kb())


async def broadcast_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if (
        not update.message
        or update.message.chat.type != "private"
        or update.message.from_user.id != ADMIN_USER_ID
    ):
        return
    body = update.message.text.replace("/broadcast", "", 1).strip()
    if not body:
        await update.message.reply_text("Usage: /broadcast your message here")
        return
    sent, failed = 0, 0
    for gid in ALLOWED_GROUPS:
        try:
            await context.bot.send_message(chat_id=gid, text=body)
            sent += 1
        except Exception as e:
            log.warning(f"Broadcast failed for {gid}: {e}")
            failed += 1
    await update.message.reply_text(f"✅ Done — {sent} sent, {failed} failed.")


async def clear_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if (
        not update.message
        or update.message.chat.type != "private"
        or update.message.from_user.id != ADMIN_USER_ID
    ):
        return
    _admin_hist.clear()
    await update.message.reply_text("🧹 Private DM memory cleared.")


async def honeypot_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if (
        not update.message
        or update.message.chat.type != "private"
        or update.message.from_user.id != ADMIN_USER_ID
    ):
        return
    for gid in ALLOWED_GROUPS:
        await drop_honeypot(context.bot, gid)
    await update.message.reply_text("🍯 Fresh honeypot dropped in all allowed groups.")


async def stats_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if (
        not update.message
        or update.message.chat.type != "private"
        or update.message.from_user.id != ADMIN_USER_ID
    ):
        return
    now = time.time()
    providers = [
        f"{p['name']} ({len(p['keys']())} keys)"
        for p in LLM_STACK
        if p["active"]()
    ]
    cooling = sum(1 for ts in _key_cooldown.values() if ts > now)
    await update.message.reply_text(
        f"📊 <b>Live Stats</b>\n\n"
        f"💬 Msgs today: <code>{_daily['msgs']}</code>\n"
        f"👥 Unique users: <code>{len(_daily['users'])}</code>\n"
        f"🔗 Orphan pairs tracked: <code>{len(_reply_pairs)}</code>\n"
        f"🧹 Cleanup queue: <code>{len(_cleanup_q)}</code>\n"
        f"⚠️ Risk profiles: <code>{len(_risk)}</code>\n"
        f"🤖 Active LLMs: <code>{', '.join(providers) or 'NONE'}</code>\n"
        f"⏳ Keys on cooldown: <code>{cooling}</code>",
        parse_mode="HTML",
    )


# ─────────────────────────────────────────────────────────────────────────────
# STARTUP, SHUTDOWN & ENTRYPOINT
# ─────────────────────────────────────────────────────────────────────────────
async def error_handler(update: object, context: ContextTypes.DEFAULT_TYPE):
    log.error(f"Update error: {context.error}", exc_info=context.error)


async def on_startup(app):
    global _http
    _http = httpx.AsyncClient(
        timeout=httpx.Timeout(connect=5.0, read=25.0, write=10.0, pool=5.0),
        limits=httpx.Limits(max_connections=15, max_keepalive_connections=8),
    )

    active_providers = [
        f"{p['name']}({len(p['keys']())})"
        for p in LLM_STACK
        if p["active"]()
    ]
    if not active_providers:
        log.error("CRITICAL: Set GEMINI_API_KEY, GROQ_API_KEY, or MISTRAL_API_KEY.")
    else:
        log.info(f"Active LLM stack: {active_providers}")

    _bg_tasks.extend([
        asyncio.create_task(orphan_cleanup_worker(app.bot)),
        asyncio.create_task(auto_cleanup_worker(app.bot)),
        asyncio.create_task(honeypot_ttl_worker(app.bot)),
        asyncio.create_task(honeypot_drop_worker(app.bot)),
        asyncio.create_task(daily_digest_worker(app.bot)),
    ])
    log.info(f"Shreya v4.1 live — {len(_bg_tasks)} background workers active")


async def on_shutdown(app):
    for task in _bg_tasks:
        task.cancel()
    await asyncio.gather(*_bg_tasks, return_exceptions=True)
    if _http and not _http.is_closed:
        await _http.aclose()
    log.info("Shreya v4.1 shutdown complete")


def main():
    if not BOT_TOKEN:
        raise ValueError("BOT_TOKEN environment variable is required")

    app = (
        ApplicationBuilder()
        .token(BOT_TOKEN)
        .connect_timeout(30.0)
        .read_timeout(30.0)
        .write_timeout(30.0)
        .post_init(on_startup)
        .post_shutdown(on_shutdown)
        .build()
    )

    app.add_handler(CommandHandler("start",     start_cmd))
    app.add_handler(CommandHandler("settings",  settings_cmd))
    app.add_handler(CommandHandler("broadcast", broadcast_cmd))
    app.add_handler(CommandHandler("clear",     clear_cmd))
    app.add_handler(CommandHandler("honeypot",  honeypot_cmd))
    app.add_handler(CommandHandler("stats",     stats_cmd))
    app.add_handler(CallbackQueryHandler(settings_callback, pattern="^toggle_"))
    app.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND, handle_message))
    app.add_handler(MessageHandler(filters.UpdateType.EDITED_MESSAGE, handle_edit))
    app.add_error_handler(error_handler)

    log.info("Shreya v4.1 polling started...")
    app.run_polling(drop_pending_updates=True)


if __name__ == "__main__":
    main()
