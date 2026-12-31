import os
import io
import json
import functools
import html
import unicodedata
import sqlite3
import logging
import hashlib
import hmac
import base64
import gzip
import asyncio
import time
import aiohttp
import requests
import re
import secrets
import inspect
import contextvars
import warnings
from typing import Optional
from decimal import Decimal, ROUND_DOWN
from datetime import datetime, timezone, timedelta
from urllib.parse import urlparse, unquote, parse_qs, urlencode, quote as urlquote

try:
    import qrcode
    QR_AVAILABLE = True
except ImportError:
    QR_AVAILABLE = False

from telegram import (
    Update, InlineKeyboardButton, InlineKeyboardMarkup, InputMediaPhoto, MessageEntity,
    CopyTextButton, Message, Chat, MenuButtonWebApp, WebAppInfo, CallbackQuery, User
)
from telegram.warnings import PTBUserWarning
warnings.filterwarnings("ignore", message=r".*per_message=False", category=PTBUserWarning)
from telegram.error import BadRequest, NetworkError, TelegramError, TimedOut
from telegram.ext import (
    Application,
    ApplicationHandlerStop,
    CommandHandler,
    CallbackQueryHandler,
    ContextTypes,
    CallbackContext,
    BusinessConnectionHandler,
    ConversationHandler,
    Defaults,
    MessageHandler,
    TypeHandler,
    filters,
)

try:
    from telegram.ext import BaseUpdateProcessor
except ImportError:  # python-telegram-bot < 20.4
    BaseUpdateProcessor = None


class PerUserUpdateProcessor(BaseUpdateProcessor or object):
    """Run different users' updates in parallel; keep one user's updates in arrival order."""

    def __init__(self, max_concurrent_updates: int = 256):
        super().__init__(max_concurrent_updates)
        self._locks = {}

    async def do_process_update(self, update, coroutine) -> None:
        user = getattr(update, "effective_user", None)
        chat = getattr(update, "effective_chat", None)
        key = user.id if user else (chat.id if chat else None)
        if key is None:
            await coroutine
            return
        entry = self._locks.setdefault(key, [asyncio.Lock(), 0])
        entry[1] += 1
        try:
            async with entry[0]:
                await coroutine
        finally:
            entry[1] -= 1
            if entry[1] == 0 and self._locks.get(key) is entry:
                del self._locks[key]

    async def initialize(self) -> None:
        pass

    async def shutdown(self) -> None:
        pass


class InlineKeyboardMarkup(InlineKeyboardMarkup):
    """Turn main-menu buttons into a single Back button (dropped if the screen already has Back)."""

    _MAIN_MENU_LABELS = {"main menu", "home", "back to menu"}

    def __init__(self, inline_keyboard, *args, **kwargs):
        cleaned = []
        emoji_re = re.compile(r"^[\U0001F300-\U0001FAFF\u2190-\u21FF\u2B05\s]+")
        has_back = any(
            emoji_re.sub("", (b.text or "")).strip().lower().startswith("back")
            for row in inline_keyboard for b in row
        )
        for row in inline_keyboard:
            new_row = []
            for button in row:
                text = (button.text or "").strip()
                label = emoji_re.sub("", text).strip().lower()
                if label in self._MAIN_MENU_LABELS and getattr(button, "callback_data", None) == "main_menu":
                    if has_back:
                        continue
                    button = InlineKeyboardButton("Back", callback_data="main_menu")
                    has_back = True
                new_row.append(button)
            if new_row:
                cleaned.append(new_row)
        super().__init__(inline_keyboard=cleaned, *args, **kwargs)


from eth_account import Account
from web3 import Web3
from solders.keypair import Keypair
from tronpy.keys import PrivateKey as TronPrivateKey

from Crypto.Cipher import AES
from Crypto.Util.Padding import pad, unpad

# Configure logging - cleaner output
logging.basicConfig(
    format="%(asctime)s | %(levelname)s | %(message)s",
    datefmt="%H:%M:%S",
    level=logging.INFO
)
logger = logging.getLogger(__name__)


class _ShutdownNoiseFilter(logging.Filter):
    def filter(self, record):
        return "Task was destroyed but it is pending" not in record.getMessage()


logging.getLogger("asyncio").addFilter(_ShutdownNoiseFilter())
import traceback

from address_card import (render_address_card, render_deposit_card, render_withdraw_card, render_dashboard_card, render_portfolio_card,
                          render_transaction_card, render_breakdown_card, network_tag, BANNER_ACCENTS)

# Suppress noisy HTTP request logs from httpx and telegram
logging.getLogger("httpx").setLevel(logging.WARNING)
logging.getLogger("telegram").setLevel(logging.WARNING)
logging.getLogger("telegram.ext").setLevel(logging.WARNING)

ASSETS_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), "assets")


# ---------------------------------------------------------------------------
# UI styling helpers
# ---------------------------------------------------------------------------
# Map plain ASCII to Unicode "Mathematical Sans-Serif" glyphs so headings get a
# modern, premium look without relying on dash/line separators.
_BOLD_UPPER = 0x1D5D4   # 𝗔
_BOLD_LOWER = 0x1D5EE   # 𝗮
_BOLD_DIGIT = 0x1D7EC   # 𝟬


def fancy(text: str) -> str:
    """Render text in a modern sans-serif bold Unicode font for headings."""
    out = []
    for ch in text:
        if "A" <= ch <= "Z":
            out.append(chr(_BOLD_UPPER + (ord(ch) - 65)))
        elif "a" <= ch <= "z":
            out.append(chr(_BOLD_LOWER + (ord(ch) - 97)))
        elif "0" <= ch <= "9":
            out.append(chr(_BOLD_DIGIT + (ord(ch) - 48)))
        else:
            out.append(ch)
    return "".join(out)


def heading(emoji: str, title: str) -> str:
    """Build a styled section heading: emoji + fancy font title."""
    title = fancy(title)
    return f"{emoji}  {title}" if emoji else title


# Soft dot divider used sparingly instead of heavy dash/line separators.
SOFT_DIVIDER = "·  ·  ·"


# ---------------------------------------------------------------------------
# Premium custom emoji (Telegram Premium) — rendered via HTML <tg-emoji> tags.
# UI icons come from the "Telegram Android Icons" pack, keyed by the standard
# emoji they fall back to. Token icons come from the "KkPay" pack.
# ---------------------------------------------------------------------------
# name -> (custom_emoji_id or None, fallback standard emoji)
UI_EMOJI = {
    "home": ("5967822972931542886", "\U0001F3E0"),       # 🏠
    "search": ("5874960879434338403", "\U0001F50E"),     # 🔎
    "deposit": ("5877307202888273539", "\U0001F4E5"),    # 📥
    "withdraw": ("5877540355187937244", "\U0001F4E4"),   # 📤
    "money": ("5811989245761426317", "\U0001F4B0"),      # 💰
    "wallet": ("5769403330761593044", "\U0001F45B"),     # 👛
    "portfolio": ("5967389567781703494", "\U0001F4BC"),  # 💼
    "settings": ("5877260593903177342", "\u2699\ufe0f"),  # ⚙️
    "convert": ("5839200986022812209", "\U0001F504"),    # 🔄
    "refresh": ("6005843436479975944", "\U0001F501"),    # 🔁
    "help": ("5897850551156084824", "\U0001F4D6"),       # 📖
    "success": ("5776375003280838798", "\u2705"),         # ✅
    "check": ("5825794181183836432", "\u2714\ufe0f"),     # ✔️
    "error": ("5778527486270770928", "\u274c"),           # ❌
    "time": ("5778605968208170641", "\U0001F552"),       # 🕒
    "link": ("5877465816030515018", "\U0001F517"),       # 🔗
    "explorer": ("5879585266426973039", "\U0001F310"),   # 🌐
    "address": ("5944940516754853337", "\U0001F4CD"),    # 📍
    "warning": ("5881702736843511327", "\u26a0\ufe0f"),   # ⚠️
    "new": ("5886306834410640699", "\U0001F195"),        # 🆕
    "cash": ("5967390100357648692", "\U0001F4B5"),       # 💵
    "card": ("5967548335542767952", "\U0001F4B3"),       # 💳
    "coin": ("5992430854909989581", "\U0001FA99"),       # 🪙
    "chart": ("5877485980901971030", "\U0001F4CA"),      # 📊
    "balance": ("5778546461436284629", "\U0001F50B"),    # 🔋
    "user": ("5771887475421090729", "\U0001F464"),       # 👤
    "note": ("5886330010054168711", "\U0001F4DD"),       # 📝
    "gem": ("5963312935148195483", "\U0001F48E"),        # 💎
    "bell": ("5909201569898827582", "\U0001F514"),       # 🔔
    "idea": (None, "\U0001F4A1"),                          # 💡 (no custom icon)
    # No clipboard icon in the pack; reuses the note icon. Override with COPY_EMOJI_ID.
    "copy": (os.getenv("COPY_EMOJI_ID") or "5886330010054168711", "\U0001F4CB"),  # 📋
}

TOKEN_EMOJI = {
    "USDT": "6213220344614882714",
    "USDC": "6255735869395702119",
    "ETH": "6314132993531187956",
    "BNB": "6253755610299372930",
    "MATIC": "6253279916901535974",
    "SOL": "6255864821493796954",
    "TRX": "6314155632303804943",
    "LTC": "6253341983473931070",
    "BTC": "5388637433246003258",  # IconsEmoji_JABA Bitcoin icon
    "BTCB": "5388637433246003258",
    "WETH": "6314132993531187956",
    "TON": "5264781253718090745",      # GRAMPJ (new Gram badge; TON was renamed GRAM)
    "GRAM": "5264781253718090745",
    # CryptoTop100 pack
    "XRP": "5951883705050992306",
    "ADA": "5951806636157832305",
    "SHIB": "5951774935004220672",
    "DOGE": "5951673015430286526",
    "DAI": "5949332593261416520",
    "WBTC": "5949401935508409471",
    "LINK": "5949396184547200275",
    "UNI": "5949337970560470497",
    # CryptoBotAssets pack
    "WIF": "5406931687529552683",
    "BONK": "5406571674780863226",
    "PEPE": "5406867920150108987",
    # CryptoPJ pack
    "AAVE": "5832686985218626355",
    "CAKE": "5830115502399166320",
    "JUP": "5447637167062938087",      # cryptomojinon
    "FDUSD": "5967390100357648692",    # no FDUSD logo found; generic dollar icon
}

# Which token icon represents each network.
NETWORK_TOKEN_ICON = {
    "ETH": "ETH",
    "BSC": "BNB",
    "OPBNB": "BNB",
    "POLYGON": "MATIC",
    "SOLANA": "SOL",
    "TRON": "TRX",
    "LTC": "LTC",
    "BTC": "BTC",
    "TON": "TON",
}

# Vex's own custom emoji pack (made with /emojipack); its ids replace the third-party token icons.
EMOJI_PACK_FILE = os.getenv("EMOJI_PACK_FILE") or os.path.join(os.path.dirname(os.path.abspath(__file__)),
                                                                 "emoji_pack.json")
EMOJI_PACK_ICONS = os.path.join(os.path.dirname(os.path.abspath(__file__)), "assets", "tokens")
_PACK_ALIASES = {"MATIC": ("POL",), "WETH": (), "GRAM": ("TON",)}


def load_emoji_pack() -> dict:
    try:
        with open(EMOJI_PACK_FILE) as f:
            data = json.load(f)
    except (OSError, ValueError):
        return {}
    ids = {str(k).upper(): str(v) for k, v in (data.get("tokens") or {}).items() if v}
    for sym, alts in _PACK_ALIASES.items():
        for alt in alts:
            if sym in ids and (alt not in ids or sym == "GRAM"):
                ids[alt] = ids[sym]
    TOKEN_EMOJI.update(ids)
    return data


EMOJI_PACK = load_emoji_pack()

# Tracks owner /send reply-prompt messages so we can forward replies.
REPLY_PROMPTS = {}


class ReplyToOwnerFilter(filters.MessageFilter):
    """Match private replies to an active owner /send prompt."""

    def filter(self, message):
        if not message or not message.reply_to_message:
            return False
        if message.chat.type != "private":
            return False
        reply_to = message.reply_to_message
        key = (reply_to.chat_id, reply_to.message_id)
        if key not in REPLY_PROMPTS:
            return False
        prompt_text = reply_to.text or ""
        return "Now reply to this message with your text" in prompt_text


REPLY_TO_OWNER_FILTER = ReplyToOwnerFilter()


def ce(emoji_id: str, fallback: str) -> str:
    """Build a custom-emoji HTML tag with a standard-emoji fallback."""
    return f'<tg-emoji emoji-id="{emoji_id}">{fallback}</tg-emoji>'


def ui(name: str) -> str:
    """Return the premium UI icon for a named slot (HTML), else its fallback emoji."""
    entry = UI_EMOJI.get(name)
    if not entry:
        return ""
    eid, fallback = entry
    return ce(eid, fallback) if eid else fallback


def tok(symbol: str, fallback: str = "\U0001FA99") -> str:
    """Return the premium token icon for a symbol (HTML), else a coin emoji."""
    eid = TOKEN_EMOJI.get((symbol or "").upper())
    return ce(eid, fallback) if eid else fallback


def net_icon(network: str) -> str:
    """Premium token icon representing a network."""
    sym = NETWORK_TOKEN_ICON.get(network)
    return tok(sym) if sym else ui("explorer")


def esc(value) -> str:
    """HTML-escape a dynamic value for safe interpolation."""
    return html.escape(str(value), quote=False)


def h_html(name: str, title: str) -> str:
    """HTML section heading: premium icon + fancy-font title."""
    return f"{ui(name)}  {fancy(title)}"


# Reverse lookup: standard emoji char -> premium custom emoji id.
_EMOJI_TO_ID = {fb: eid for eid, fb in UI_EMOJI.values() if eid}

_MD_CODE_RE = re.compile(r"`([^`]*)`")
_MD_BOLD_RE = re.compile(r"\*(.+?)\*", re.S)
_MD_ITALIC_RE = re.compile(r"_(.+?)_", re.S)


def _emojify(text: str) -> str:
    """Swap standard emoji for their premium custom-emoji HTML tags."""
    for ch, eid in _EMOJI_TO_ID.items():
        if ch in text:
            text = text.replace(ch, ce(eid, ch))
    return text


def tg_html(text: str) -> str:
    """Convert the bot's Markdown subset (*bold*, _italic_, `code`) to HTML and
    upgrade standard emoji to premium custom emoji. Safe for already-plain text."""
    codes = []

    def _stash(m):
        codes.append(m.group(1))
        return f"\x00C{len(codes) - 1}\x00"

    t = _MD_CODE_RE.sub(_stash, text)
    t = html.escape(t, quote=False)
    t = _MD_BOLD_RE.sub(r"<b>\1</b>", t)
    t = _MD_ITALIC_RE.sub(r"<i>\1</i>", t)
    t = _emojify(t)

    def _unstash(m):
        return f"<code>{html.escape(codes[int(m.group(1))], quote=False)}</code>"

    return re.sub(r"\x00C(\d+)\x00", _unstash, t)


# Whether the installed python-telegram-bot supports custom emoji on buttons
# (Bot API 9.4, Feb 2026). Falls back to a standard-emoji prefix otherwise.
_IKB_SUPPORTS_ICON = "icon_custom_emoji_id" in inspect.signature(
    InlineKeyboardButton.__init__
).parameters


def net_emoji_id(network: str):
    """Premium custom-emoji id representing a network (for buttons)."""
    sym = NETWORK_TOKEN_ICON.get(network)
    return TOKEN_EMOJI.get(sym) if sym else None


def ikb(text, callback_data=None, url=None, ui_name=None, token=None,
        emoji_id=None, emoji_fallback="", **kwargs):
    """Build an InlineKeyboardButton with a premium custom emoji icon when the
    Bot API/library supports it, otherwise prefix a standard emoji to the label."""
    if ui_name:
        entry = UI_EMOJI.get(ui_name)
        if entry:
            emoji_id = emoji_id or entry[0]
            emoji_fallback = emoji_fallback or entry[1]
    if token:
        emoji_id = emoji_id or TOKEN_EMOJI.get(token.upper())
        emoji_fallback = emoji_fallback or "\U0001FA99"
    if callback_data is not None:
        kwargs["callback_data"] = callback_data
    if url is not None:
        kwargs["url"] = url
    if emoji_id and _IKB_SUPPORTS_ICON:
        return InlineKeyboardButton(text, icon_custom_emoji_id=emoji_id, **kwargs)
    label = f"{emoji_fallback} {text}".strip() if emoji_fallback else text
    return InlineKeyboardButton(label, **kwargs)


def _install_markdown_to_html_bridge():
    """Globally route legacy `parse_mode="Markdown"` messages through tg_html() so
    every screen renders as modern HTML with premium custom emoji, without having to
    touch each of the ~120 call sites. PTB shortcut methods (reply_text, edit_caption,
    reply_photo, edit_message_text, ...) all delegate to these Bot methods, so wrapping
    them here covers all of them. Calls that already pass parse_mode="HTML" are left
    untouched."""
    from telegram import Bot

    def _wrap(method_name, text_kw):
        orig = getattr(Bot, method_name)

        async def wrapper(self, *args, **kwargs):
            value = kwargs.get(text_kw)
            if kwargs.get("parse_mode") == "Markdown":
                if isinstance(value, str):
                    kwargs[text_kw] = tg_html(value)
                    kwargs["parse_mode"] = "HTML"
            elif (kwargs.get("parse_mode") is None and isinstance(value, str) and not kwargs.get("entities")
                  and not kwargs.get("caption_entities") and any(ch in value for ch in _EMOJI_TO_ID)):
                kwargs[text_kw] = _emojify(html.escape(value, quote=False))
                kwargs["parse_mode"] = "HTML"
            return await orig(self, *args, **kwargs)

        wrapper.__name__ = getattr(orig, "__name__", method_name)
        wrapper.__doc__ = getattr(orig, "__doc__", None)
        setattr(Bot, method_name, wrapper)

    _wrap("send_message", "text")
    _wrap("send_photo", "caption")
    _wrap("send_animation", "caption")
    _wrap("send_document", "caption")
    _wrap("edit_message_text", "text")
    _wrap("edit_message_caption", "caption")


_install_markdown_to_html_bridge()


# Per-user ownership of interactive bot messages: (chat_id, message_id) -> user_id.
# Only the user who triggered a menu may press its buttons.
CURRENT_USER_ID = contextvars.ContextVar("current_user_id", default=None)
MESSAGE_OWNERS = {}
_MESSAGE_OWNERS_MAX = 5000


def _remember_owner(message, owner_id):
    if owner_id is None or message is None or not hasattr(message, "message_id"):
        return
    if len(MESSAGE_OWNERS) >= _MESSAGE_OWNERS_MAX:
        for key in list(MESSAGE_OWNERS)[: _MESSAGE_OWNERS_MAX // 5]:
            MESSAGE_OWNERS.pop(key, None)
    MESSAGE_OWNERS[(message.chat_id, message.message_id)] = owner_id


def _install_message_owner_tracking():
    """Record which user each keyboard-bearing bot message belongs to."""
    from telegram import Bot

    def _wrap(method_name):
        orig = getattr(Bot, method_name)

        async def wrapper(self, *args, **kwargs):
            result = await orig(self, *args, **kwargs)
            if kwargs.get("reply_markup") is not None:
                _remember_owner(result, CURRENT_USER_ID.get())
            return result

        wrapper.__name__ = getattr(orig, "__name__", method_name)
        wrapper.__doc__ = getattr(orig, "__doc__", None)
        setattr(Bot, method_name, wrapper)

    for name in ("send_message", "send_photo", "send_document", "send_animation",
                 "edit_message_text", "edit_message_caption", "edit_message_media",
                 "edit_message_reply_markup"):
        _wrap(name)


_install_message_owner_tracking()


def _install_safe_callback_answer():
    """Expired callback queries must not abort the handler that answers them."""
    from telegram import CallbackQuery
    from telegram.error import BadRequest

    orig = CallbackQuery.answer

    async def answer(self, *args, **kwargs):
        try:
            return await orig(self, *args, **kwargs)
        except BadRequest as e:
            msg = str(e).lower()
            if "query is too old" in msg or "query id is invalid" in msg:
                logger.debug(f"Ignoring expired callback query: {e}")
                return False
            raise

    answer.__doc__ = orig.__doc__
    CallbackQuery.answer = answer


_install_safe_callback_answer()


# ---------------------------------------------------------------------------
# Coloured buttons (InlineKeyboardButton.style) and rich messages
# (sendRichMessage: buttons inside the text, collapsible blocks).
# ---------------------------------------------------------------------------
_IKB_SUPPORTS_STYLE = "style" in inspect.signature(InlineKeyboardButton.__init__).parameters
_BASE_MARKUP = InlineKeyboardMarkup.__mro__[1]  # telegram.InlineKeyboardMarkup

_STOP_RE = re.compile(r"\b(cancel|delete|remove|revoke|reject|stop)\b", re.I)
_CONFIRM_RE = re.compile(r"\b(confirm|yes|approve|resume)\b", re.I)
_OUT_RE = re.compile(r"\b(withdraw|send|rescue)\b", re.I)
_IN_RE = re.compile(r"\b(deposit|refresh|generate|create|add wallet|copy)\b", re.I)
_PRIMARY_RE = re.compile(r"\b(convert|swap|explorer|balance|wallets?|tokens|portfolio)\b", re.I)


def auto_button_style(text: str, data=None):
    """Colour a button by what it does. Red: cancel/stop and money out (withdraw,
    send). Green: confirm and money in / positive (deposit, refresh, create, copy).
    Blue: convert, explorer, balance, wallets."""
    label = text or ""
    data = data if isinstance(data, str) else ""
    if data.startswith(("cancel", "rescue:no:", "recover:no:", "notif_stop")) or _STOP_RE.search(label):
        return "danger"
    if data.startswith(("confirm", "exec_withdraw", "rescue:ok:", "recover:ok:", "notif_resume")) or _CONFIRM_RE.search(label):
        return "success"
    if data.startswith(("menu_withdraw", "withdraw_", "qp_wd_")) or _OUT_RE.search(label):
        return "danger"
    if data.startswith(("menu_deposit", "menu_generate", "gen_", "refresh_", "qp_dep_")) or _IN_RE.search(label):
        return "success"
    if data.startswith(("menu_convert", "menu_balance", "menu_wallets", "menu_tokens")) \
            or _PRIMARY_RE.search(label):
        return "primary"
    return None


def style_keyboard(markup):
    if not _IKB_SUPPORTS_STYLE or not isinstance(markup, _BASE_MARKUP):
        return markup
    rows, changed = [], False
    for row in markup.inline_keyboard:
        new_row = []
        for btn in row:
            style = None if btn.style else auto_button_style(btn.text, btn.callback_data)
            icon = None
            if _IKB_SUPPORTS_ICON and not btn.icon_custom_emoji_id and not btn.pay and not btn.callback_game:
                eid, _fallback, label = auto_button_icon(btn.text)
                if eid and label.strip():
                    icon = (eid, label.strip())
            if style or icon:
                data = btn.to_dict()
                if style:
                    data["style"] = style
                if icon:
                    data["icon_custom_emoji_id"], data["text"] = icon
                btn = InlineKeyboardButton.de_json(data, None)
                changed = True
            new_row.append(btn)
        rows.append(new_row)
    return InlineKeyboardMarkup(rows) if changed else markup


def copy_address_button(address: str):
    return ikb("Copy Address", ui_name="copy", copy_text=CopyTextButton(address), style="success")


def _install_button_styles():
    from telegram import Bot

    def _wrap(method_name):
        orig = getattr(Bot, method_name)

        async def wrapper(self, *args, **kwargs):
            if "reply_markup" in kwargs:
                kwargs["reply_markup"] = style_keyboard(kwargs["reply_markup"])
            return await orig(self, *args, **kwargs)

        wrapper.__name__ = getattr(orig, "__name__", method_name)
        wrapper.__doc__ = getattr(orig, "__doc__", None)
        setattr(Bot, method_name, wrapper)

    for name in ("send_message", "send_photo", "send_document", "send_animation",
                 "edit_message_text", "edit_message_caption", "edit_message_media",
                 "edit_message_reply_markup"):
        _wrap(name)


_install_button_styles()


RICH_MESSAGES_ENABLED = os.getenv("RICH_MESSAGES", "1") != "0"
_RICH_STATE = {"retry_after": 0.0}
RICH_MESSAGE_IDS = set()     # (chat_id, message_id) sent via sendRichMessage
RICH_TEXT_TARGETS = set()    # captionless messages: caption edits become text edits
RICH_REPLACED = {}           # rich message that had to be re-sent -> replacement id
_RICH_BANNER_FILE_IDS = {}
_EMOJI_ID_FALLBACK = {eid: fb for eid, fb in UI_EMOJI.values() if eid}


def _rich_attr(value) -> str:
    return html.escape(str(value), quote=True)


_FALLBACK_TO_UI = {fb.replace("\ufe0f", ""): name for name, (eid, fb) in UI_EMOJI.items() if eid}
_LEADING_EMOJI_RE = re.compile(r"^([\U0001F000-\U0001FAFF\u2600-\u27BF\u2B00-\u2BFF\u2190-\u21FF][\uFE0F\u20E3]?)\s*")
_ICON_KEYWORDS = (
    (r"\b(cancel|delete|remove|stop|reject)\b", "error"),
    (r"\b(confirm|yes|approve)\b", "success"),
    (r"\b(resume|notifications?|alerts?)\b", "bell"),
    (r"\brefresh\b", "refresh"),
    (r"\b(back|main menu|home|menu)\b", "home"),
    (r"\bcopy\b", "copy"),
    (r"\b(explorer|view on)\b", "explorer"),
    (r"\b(withdraw|send|rescue)\b", "withdraw"),
    (r"\bdeposit\b", "deposit"),
    (r"\b(convert|swap)\b", "convert"),
    (r"\b(generate|create|new wallet|add wallet)\b", "new"),
    (r"\bwallets?\b", "wallet"),
    (r"\bbalances?\b", "balance"),
    (r"\bportfolio\b", "portfolio"),
    (r"\b(tokens?|coins?)\b", "coin"),
    (r"\b(qr|address)\b", "address"),
    (r"\b(hash|transaction|history)\b", "link"),
    (r"\b(help|guide)\b", "help"),
    (r"\bsettings?\b", "settings"),
    (r"\b(sync|check)\b", "check"),
)
_ICON_KEYWORDS = tuple((re.compile(rx, re.I), name) for rx, name in _ICON_KEYWORDS)


def auto_button_icon(text: str):
    """Pick a premium emoji for a button that has none: a leading standard emoji is
    swapped for its premium twin, a coin/network name gets its logo, else a keyword icon.
    Returns (emoji_id, fallback, label_without_leading_emoji) or (None, None, text)."""
    label = text or ""
    lead = _LEADING_EMOJI_RE.match(label)
    rest = label[lead.end():] if lead else label
    first = rest.split()[0].upper() if rest.split() else ""
    if first in TOKEN_EMOJI:
        return TOKEN_EMOJI[first], "\U0001FA99", rest
    for key, info in NETWORKS.items():
        if rest.strip().lower() == info["name"].lower() and net_emoji_id(key):
            return net_emoji_id(key), "\U0001FA99", rest
    if lead:
        name = _FALLBACK_TO_UI.get(lead.group(1).replace("\ufe0f", ""))
        if name:
            return UI_EMOJI[name][0], UI_EMOJI[name][1], rest
        return None, None, label
    for rx, name in _ICON_KEYWORDS:
        if rx.search(label):
            return UI_EMOJI[name][0], UI_EMOJI[name][1], label
    return None, None, label


def _rich_button(btn):
    if getattr(btn, "icon_custom_emoji_id", None):
        label = html.escape(btn.text, quote=False)
        fallback = _EMOJI_ID_FALLBACK.get(btn.icon_custom_emoji_id, "\U0001FA99")
        label = f"{ce(btn.icon_custom_emoji_id, fallback)} {label}"
    else:
        eid, fallback, text = auto_button_icon(btn.text)
        label = html.escape(text, quote=False)
        if eid:
            label = f"{ce(eid, fallback)} {label}"
    style = getattr(btn, "style", None) or auto_button_style(btn.text, btn.callback_data)
    style_attr = f' style="{style}"' if style else ""
    if btn.copy_text:
        return f'<tg-button type="copy_text" text="{_rich_attr(btn.copy_text.text)}"{style_attr}>{label}</tg-button>'
    if btn.url:
        style_attr = "" if style == "link" else style_attr
        return f'<tg-button type="url" url="{_rich_attr(btn.url)}"{style_attr}>{label}</tg-button>'
    if isinstance(btn.callback_data, str):
        return f'<tg-button type="callback_data" data="{_rich_attr(btn.callback_data)}"{style_attr}>{label}</tg-button>'
    return None


_RICH_SKIP_TAG = re.compile(r"<(/?)(code|pre|a|tg-emoji|tg-button|tg-time)\b")
_RICH_CENTS = re.compile(r"([$\u20b9\u20ac\u00a3]\s?\d[\d,]*)\.(\d{2})(?![\d.])")


def _rich_style(caption_html: str) -> str:
    """Typographic polish that only rich messages can show: cents in superscript ($908<sup>.51</sup>)
    and "(prev. TON)" in subscript. Addresses, links, code and buttons are left as they are."""
    out, skip = [], 0
    for tok in re.split(r"(<[^>]+>)", caption_html):
        if tok.startswith("<"):
            m = _RICH_SKIP_TAG.match(tok)
            if m and not tok.endswith("/>"):
                skip = max(0, skip - 1) if m.group(1) else skip + 1
        elif not skip:
            tok = _RICH_CENTS.sub(r"\1<sup>.\2</sup>", tok).replace("(prev. TON)", "<sub>prev. TON</sub>")
        out.append(tok)
    return "".join(out)


def _rich_paragraphs(caption_html: str) -> str:
    caption_html = _rich_style(caption_html)
    if re.search(r"<(blockquote|pre)\b", caption_html):
        return f"<p>{caption_html.strip().replace(chr(10), '<br>')}</p>"
    paras = [p.strip("\n") for p in re.split(r"\n{2,}", caption_html.strip()) if p.strip()]
    return "".join(f"<p>{p.replace(chr(10), '<br>')}</p>" for p in paras)


def build_rich_html(caption_html: str, keyboard, banner: bool = False, qr: bool = False):
    """Rich HTML: optional banner, text, optional collapsible QR, then in-text button rows."""
    rows = keyboard.inline_keyboard if isinstance(keyboard, _BASE_MARKUP) else (keyboard or [])
    parts = ['<img src="tg://photo?id=banner"/>'] if banner else []
    parts.append(_rich_paragraphs(caption_html))
    if qr:
        parts.append(
            '<details><summary>View QR code</summary>'
            '<img src="tg://photo?id=qr"/></details>'
        )
    for row in rows:
        buttons = [_rich_button(b) for b in row]
        if any(b is None for b in buttons):
            return None
        parts.append(f"<tg-button-row>{' '.join(buttons)}</tg-button-row>")
    return "".join(parts)


def _photo_file_ids(obj, found):
    if isinstance(obj, dict):
        if "file_id" in obj and "width" in obj:
            found.append(obj)
        for v in obj.values():
            _photo_file_ids(v, found)
    elif isinstance(obj, list):
        for v in obj:
            _photo_file_ids(v, found)


def username_tip(user_id) -> str:
    """Caption line telling a user that Vex users can send to their @username instead of an address."""
    if user_id is None or user_id == VEX_WALLET_ID:
        return ""
    name = db.get_username(user_id)
    if name:
        return (f"{ui('idea')} <i>Vex users can also send to you as <b>@{esc(name)}</b>, "
                f"no address needed.</i>")
    return (f"{ui('idea')} <i>Set a Vex username in the app (Settings \u2192 Username) so Vex users "
            f"can send to you without this address.</i>")


def address_card_spec(symbol, network_name, address, balance=None, title="DEPOSIT", user_id=None):
    """Card image that replaces the banner and the address details on rich screens."""
    if balance is not None:
        balance = (str(balance).replace("`", "").split() or ["0"])[0]
    caption = f"{ui('deposit')}  <b>{esc(title.title())} {esc(symbol)}</b> \u00b7 {esc(network_name)}"
    tip = username_tip(user_id) if title == "DEPOSIT" else ""
    return {"symbol": symbol, "network": network_name, "address": address,
            "balance": balance, "title": title,
            "caption": caption + (f"\n\n{tip}" if tip else "")}


async def send_rich_screen(bot, chat_id, banner_name, caption, keyboard,
                           parse_mode: str = "HTML", qr: str = None, card: dict = None,
                           image: bytes = None, edit_message_id: int = None):
    """Send a screen as a rich message, or turn message `edit_message_id` into it in place
    (editMessageText with rich_message). Returns the Message, or None so the caller falls
    back to the classic photo + inline keyboard."""
    if WITHDRAW_CARD.get() is not None and image is None and card is None and caption:
        return await withdraw_card_message(bot, chat_id, caption, parse_mode, keyboard)
    reuse = SCREEN_REUSE.get()
    if reuse is not None and edit_message_id is None and WITHDRAW_CARD.get() is None:
        key = _take_reuse(reuse, chat_id)
        if key is not None:
            msg = await send_rich_screen(bot, chat_id, banner_name, caption, keyboard, parse_mode, qr,
                                         card, image, edit_message_id=key[1])
            if msg is not None:
                reuse["used"].add(key)
                return msg
    if not RICH_MESSAGES_ENABLED or time.time() < _RICH_STATE["retry_after"]:
        return None
    caption_html = tg_html(caption) if parse_mode == "Markdown" else caption
    banner_path = get_banner_path(banner_name) if banner_name else None
    card_png = image
    if card and not card_png:
        try:
            brand = f"@{bot.username}" if getattr(bot, "username", None) else None
        except Exception:
            brand = None
        try:
            card_png = await asyncio.to_thread(
                render_address_card, card["symbol"], card["network"], card["address"],
                card.get("balance"), brand, card.get("title", "DEPOSIT")
            )
            caption_html = card["caption"]
        except Exception as e:
            logger.warning(f"Address card render failed: {e}")
    use_banner = bool(card_png) or bool(banner_path and os.path.exists(banner_path))
    qr_png = None
    if qr:
        buf = generate_qr_code(qr, box_size=QR_RICH_BOX_SIZE, strip=False)
        qr_png = buf.getvalue() if buf else None
    body = build_rich_html(caption_html, keyboard, banner=use_banner, qr=bool(qr_png))
    if body is None:
        return None

    form = aiohttp.FormData()
    media = []
    if card_png:
        media.append({"id": "banner", "media": {"type": "photo", "media": "attach://banner"}})
        form.add_field("banner", card_png, filename="card.png", content_type="image/png")
    elif use_banner:
        cached = _RICH_BANNER_FILE_IDS.get(banner_name)
        media.append({"id": "banner", "media": {"type": "photo", "media": cached or "attach://banner"}})
        if not cached:
            with open(banner_path, "rb") as f:
                form.add_field("banner", f.read(), filename=f"{banner_name}.png", content_type="image/png")
    if qr_png:
        media.append({"id": "qr", "media": {"type": "photo", "media": "attach://qr"}})
        form.add_field("qr", qr_png, filename="deposit_qr.png", content_type="image/png")
    rich = {"html": body}
    if media:
        rich["media"] = media
    form.add_field("chat_id", str(chat_id))
    form.add_field("rich_message", json.dumps(rich))
    method = "sendRichMessage"
    if edit_message_id is not None:
        method = "editMessageText"
        form.add_field("message_id", str(edit_message_id))
    elif PROTECT_CONTENT:
        form.add_field("protect_content", "true")

    try:
        async with aiohttp.ClientSession() as session:
            async with session.post(f"{bot.base_url}/{method}", data=form, timeout=30) as resp:
                data = await resp.json(content_type=None)
    except Exception as e:
        logger.warning(f"{method} (rich) failed, using classic layout: {e}")
        return None
    if not data.get("ok"):
        desc = str(data.get("description", data))
        if edit_message_id is not None:
            if "not modified" in desc.lower():
                return Message(edit_message_id, datetime.now(), Chat(chat_id, "private"))
            logger.debug(f"Rich edit in place refused: {desc}")
            return None
        logger.warning(f"sendRichMessage rejected, using classic layout: {desc}")
        if data.get("error_code") == 404 or "not found" in desc.lower():
            _RICH_STATE["retry_after"] = time.time() + 600
        return None

    result = data["result"]
    if not isinstance(result, dict):
        result = Message(edit_message_id, datetime.now(), Chat(chat_id, "private")).to_dict()
    if use_banner and not card_png and not qr_png and banner_name not in _RICH_BANNER_FILE_IDS:
        photos = []
        _photo_file_ids(result, photos)
        if photos:
            _RICH_BANNER_FILE_IDS[banner_name] = max(photos, key=lambda p: p.get("width", 0))["file_id"]
    msg = Message.de_json(result, bot)
    key = (msg.chat_id, msg.message_id)
    RICH_MESSAGE_IDS.add(key)
    RICH_TEXT_TARGETS.add(key)
    _remember_owner(msg, CURRENT_USER_ID.get())
    return msg


def _is_classic_photo(message, key) -> bool:
    return (bool(getattr(message, "photo", None)) and key not in RICH_MESSAGE_IDS
            and "rich_message" not in (getattr(message, "api_kwargs", None) or {}))


def _edit_note(data) -> str:
    """Short status line for a card edited in place, picked from the tapped button."""
    d = (data or "").lower()
    if "breakdown" in d:
        return "Breakdown"
    if "refresh" in d:
        return "Refreshed"
    if d.startswith("balance"):
        return "Balance updated"
    return "Updated"


def _with_edit_note(caption_html: str, note: str) -> str:
    line = f"{ui('time')} <i>{ist_clock()}</i>"
    return f"{caption_html}\n\n{line}" if caption_html else line


async def edit_photo_in_place(bot, message, png, markup, caption_html: str = "",
                              banner: str = None, qr: str = None, note: str = "Updated") -> bool:
    """Show the picture screen by editing the message already on screen instead of deleting
    it and sending a new one: as a rich message (in-text buttons) when Telegram allows it,
    else by swapping the photo of a classic photo message (editMessageMedia)."""
    key = _msg_key(message)
    if key is None or not png:
        return False
    if note:
        caption_html = _with_edit_note(caption_html or "", note)

    async def as_rich():
        return bool(await send_rich_screen(bot, key[0], banner, caption_html or "", markup,
                                           qr=qr, image=png, edit_message_id=key[1]))

    async def as_photo():
        if key in RICH_TEXT_TARGETS or (getattr(message, "text", None) and key not in RICH_MESSAGE_IDS):
            return False
        if len(html.unescape(re.sub(r"<[^>]+>", "", caption_html or ""))) > 1024:
            return False
        media = InputMediaPhoto(png, caption=caption_html or None,
                                parse_mode="HTML" if caption_html else None)
        try:
            await bot.edit_message_media(chat_id=key[0], message_id=key[1], media=media, reply_markup=markup)
            return True
        except Exception as e:
            if "not modified" in str(e).lower():
                return True
            logger.debug(f"Picture edit in place failed: {e}")
            return False

    order = (as_photo, as_rich) if _is_classic_photo(message, key) else (as_rich, as_photo)
    for attempt in order:
        if await attempt():
            return True
    return False


async def _chat_action(bot, chat_id):
    try:
        await bot.send_chat_action(chat_id=chat_id, action="upload_photo")
    except Exception:
        pass


async def _render_card_png(bot, card: dict):
    brand = f"@{bot.username}" if getattr(bot, "username", None) else None
    return await asyncio.to_thread(
        render_address_card, card["symbol"], card["network"], card["address"],
        card.get("balance"), brand, card.get("title", "DEPOSIT")
    )


async def replace_with_card_photo(query, card: dict, keyboard):
    """Classic fallback for refreshes: show the address card as a photo (no text)."""
    try:
        bot = query.get_bot()
        png = await _render_card_png(bot, card)
        if await edit_photo_in_place(bot, query.message, png, keyboard, card.get("caption", ""),
                                     note=_edit_note(query.data)):
            return True
        msg = await bot.send_photo(chat_id=query.message.chat_id, photo=png, reply_markup=keyboard)
    except Exception as e:
        logger.warning(f"Card photo refresh failed: {e}")
        return None
    try:
        await query.message.delete()
    except Exception:
        pass
    return msg


async def replace_with_rich(query, banner_name, caption, keyboard,
                            parse_mode: str = "HTML", qr: str = None, card: dict = None,
                            image: bytes = None):
    """Show an image screen by editing the tapped message in place; text screens are
    sent as a new rich message and the old one is removed."""
    if (card or image) and WITHDRAW_CARD.get() is None:
        bot = query.get_bot()
        try:
            png = image or await _render_card_png(bot, card)
        except Exception as e:
            logger.warning(f"Card render failed: {e}")
            png = None
        cap = card["caption"] if card and not image else (
            tg_html(caption) if parse_mode == "Markdown" else caption)
        if png and await edit_photo_in_place(bot, query.message, png, keyboard, cap, banner_name, qr,
                                             note=_edit_note(getattr(query, "data", None))):
            return True
    msg = await send_rich_screen(
        query.get_bot(), query.message.chat_id, banner_name, caption, keyboard, parse_mode, qr, card,
        image
    )
    if msg:
        try:
            await query.message.delete()
        except Exception:
            pass
    return msg


def _install_rich_edit_redirects():
    """Rich messages have no caption and may not accept every edit: route caption
    edits to text edits and re-send the message when Telegram refuses an edit."""
    from telegram import Bot
    from telegram.error import BadRequest

    orig_text = Bot.edit_message_text
    orig_caption = Bot.edit_message_caption
    orig_markup = Bot.edit_message_reply_markup
    orig_media = Bot.edit_message_media
    orig_delete = Bot.delete_message

    def _remap(kwargs):
        key = (kwargs.get("chat_id"), kwargs.get("message_id"))
        seen = 0
        while key in RICH_REPLACED and seen < 10:
            key = (key[0], RICH_REPLACED[key])
            seen += 1
        if seen:
            kwargs["message_id"] = key[1]
        return key

    async def _replace(self, key, send):
        try:
            await orig_delete(self, key[0], key[1])
        except Exception:
            pass
        new = await send()
        RICH_REPLACED[key] = new.message_id
        RICH_TEXT_TARGETS.add((new.chat_id, new.message_id))
        return new

    async def edit_message_text(self, *args, **kwargs):
        key = _remap(kwargs)
        if key not in RICH_MESSAGE_IDS:
            return await orig_text(self, *args, **kwargs)
        try:
            return await orig_text(self, *args, **kwargs)
        except BadRequest as e:
            if "not modified" in str(e).lower():
                raise
            text = kwargs.get("text", args[0] if args else "")
            return await _replace(self, key, lambda: self.send_message(
                chat_id=key[0], text=text, parse_mode=kwargs.get("parse_mode"),
                reply_markup=kwargs.get("reply_markup")
            ))

    async def edit_message_caption(self, *args, **kwargs):
        key = _remap(kwargs)
        if key in RICH_TEXT_TARGETS:
            return await self.edit_message_text(
                text=kwargs.get("caption") or "\u200b", chat_id=key[0], message_id=key[1],
                parse_mode=kwargs.get("parse_mode"), reply_markup=kwargs.get("reply_markup")
            )
        return await orig_caption(self, *args, **kwargs)

    async def edit_message_reply_markup(self, *args, **kwargs):
        _remap(kwargs)
        return await orig_markup(self, *args, **kwargs)

    async def edit_message_media(self, *args, **kwargs):
        key = _remap(kwargs)
        if key not in RICH_TEXT_TARGETS:
            return await orig_media(self, *args, **kwargs)
        try:
            return await orig_media(self, *args, **kwargs)
        except BadRequest as e:
            if "not modified" in str(e).lower():
                raise
            media = kwargs.get("media")
            return await _replace(self, key, lambda: self.send_photo(
                chat_id=key[0], photo=media.media, caption=media.caption,
                parse_mode=media.parse_mode, reply_markup=kwargs.get("reply_markup")
            ))

    async def delete_message(self, chat_id, message_id, *args, **kwargs):
        key = (chat_id, message_id)
        while key in RICH_REPLACED:
            key = (chat_id, RICH_REPLACED[key])
        return await orig_delete(self, key[0], key[1], *args, **kwargs)

    for fn in (edit_message_text, edit_message_caption, edit_message_reply_markup,
               edit_message_media, delete_message):
        orig = getattr(Bot, fn.__name__)
        fn.__doc__ = orig.__doc__
        setattr(Bot, fn.__name__, fn)


_install_rich_edit_redirects()


# Withdrawal screens are image-only: while a withdraw handler runs, every message it
# sends or edits is drawn as a withdraw card (see render_withdraw_card) with its buttons.
WITHDRAW_CARD = contextvars.ContextVar("withdraw_card", default=None)
SCREEN_REUSE = contextvars.ContextVar("screen_reuse", default=None)
_EMOJI_RE = re.compile("[\U0001F000-\U0001FAFF\u2600-\u27BF\u2B00-\u2BFF\uFE0F\u200B\u200D\u20E3]")
_CARD_ERROR_WORDS = ("not recognized", "not enough", "invalid", "insufficient", "not found", "not available",
                     "unavailable", "no wallet", "not supported", "too low", "too small", "minimum",
                     "exceeds", "unknown", "missing", "wrong")


LAST_CARD = {}       # chat_id -> message_id of the newest withdraw/convert card
FINAL_CARDS = set()  # (chat_id, message_id) cards that show a finished result (kept as receipts)


def _msg_key(message):
    chat_id, message_id = getattr(message, "chat_id", None), getattr(message, "message_id", None)
    return (chat_id, message_id) if chat_id is not None and message_id is not None else None


def _card_mode(kind: str, step: int):
    """Run a withdraw/convert handler with card mode on. Every screen it sends or edits is
    drawn as a step card, and the card already on screen is edited in place."""
    def deco(fn):
        @functools.wraps(fn)
        async def wrapper(update, context, *args, **kwargs):
            query = getattr(update, "callback_query", None)
            if query is not None and (query.data or "").startswith("qp_dep_"):
                return await fn(update, context, *args, **kwargs)
            state = WITHDRAW_CARD.get()
            if state is not None:
                state["step"] = step
                return await fn(update, context, *args, **kwargs)
            ud = context.user_data
            message = getattr(update, "message", None)
            state = {
                "kind": kind, "step": step, "ud": ud,
                "snapshot": {k: v for k, v in (ud or {}).items()
                             if k.startswith("withdraw_") or k == "swap"},
                "deferred": [], "reused": set(),
                "user_msg": None if (getattr(message, "text", None) or "").startswith("/") else _msg_key(message),
                "tapped": _msg_key(getattr(query, "message", None)) if query is not None else None,
            }
            token = WITHDRAW_CARD.set(state)
            try:
                return await fn(update, context, *args, **kwargs)
            finally:
                WITHDRAW_CARD.reset(token)
                for key in state["deferred"]:
                    if key not in state["reused"]:
                        try:
                            await context.bot.delete_message(key[0], key[1])
                        except Exception:
                            pass
        return wrapper
    return deco


def reuse_screens(fn):
    """Run a handler so the screen it deletes is edited into the next screen it sends
    (rich edit in place) instead of being deleted and sent again."""
    @functools.wraps(fn)
    async def wrapper(update, context, *args, **kwargs):
        if SCREEN_REUSE.get() is not None or WITHDRAW_CARD.get() is not None:
            return await fn(update, context, *args, **kwargs)
        state = {"deferred": [], "used": set(), "tried": set(),
                 "user_msg": _msg_key(getattr(update, "message", None))}
        token = SCREEN_REUSE.set(state)
        try:
            return await fn(update, context, *args, **kwargs)
        finally:
            SCREEN_REUSE.reset(token)
            for key in state["deferred"]:
                if key not in state["used"]:
                    try:
                        await context.bot.delete_message(key[0], key[1])
                    except Exception:
                        pass
    return wrapper


def _take_reuse(state: dict, chat_id):
    for key in reversed(state["deferred"]):
        if key[0] == chat_id and key not in state["used"] and key not in state["tried"]:
            state["tried"].add(key)
            return key
    return None


def withdraw_cards(step: int):
    """Run a withdraw handler with card mode on; `step` is its place in the 5-step bar."""
    return _card_mode("withdraw", step)


convert_cards = _card_mode("convert", 0)


def _plain_lines(text: str, parse_mode) -> list:
    if parse_mode == "Markdown":
        text = tg_html(text)
    if parse_mode in ("Markdown", "HTML"):
        text = re.sub(r"<br\s*/?>", "\n", text)
        text = html.unescape(re.sub(r"<[^>]+>", "", text))
    lines = []
    for raw in (text or "").split("\n"):
        line = re.sub(r"\s+", " ", _EMOJI_RE.sub("", unicodedata.normalize("NFKC", raw))).strip(" _*`")
        line = re.sub(r"^step \d+\s*/\s*\d+\s*:\s*", "", line, flags=re.I).strip()
        if line and not set(line) <= set("=-_\u2500\u2501\u2014 ."):
            lines.append(line)
    return lines


def withdraw_card_spec(text: str, parse_mode, state: dict) -> dict:
    """Turn a withdraw screen's text into the fields of its card."""
    lines = _plain_lines(text, parse_mode)
    title = lines[0].rstrip(":") if lines else "Withdraw"
    rows, notes, warnings, i = [], [], [], 1
    while i < len(lines):
        line = lines[i]
        amt = re.match(r"^([\d.,]+)\s+([A-Za-z0-9]+)\s*\[(.+)\]$", line)
        if amt:
            rows.append(("Amount", f"{amt.group(1)} {amt.group(2)}"))
            i += 1
            continue
        if line.lower() in ("confirmed", "confirmation pending"):
            i += 1
            continue
        if " " not in line and len(line) >= 10 and ("\u2026" in line or "..." in line):
            rows.append(("To", line))
            i += 1
            continue
        m = re.match(r"^([A-Za-z][A-Za-z0-9 ./()]{0,22}):\s*(.*)$", line)
        if m and len(m.group(1).split()) <= 4:
            label, value = m.group(1).strip(), m.group(2).strip()
            if not value and i + 1 < len(lines):
                i += 1
                value = lines[i]
            if label.lower() in ("example", "tip"):
                notes.append(f"{label}: {value}")
            elif label.lower() in ("warning", "note", "error"):
                (warnings if label.lower() == "warning" else notes).append(
                    f"Warning: {value}" if label.lower() == "warning" else value)
            elif value:
                rows.append((label, value))
            else:
                notes.append(line)
        else:
            notes.append(line)
        i += 1

    if warnings:
        warnings[-1] = " ".join([warnings[-1]] + [n for n in notes if n.lower().startswith("please verify")])
        notes = warnings + [n for n in notes if not n.lower().startswith(("please verify", "please review"))]
    ud = state.get("ud") or {}
    network = ud.get("withdraw_network")
    symbol = ud.get("withdraw_token") or (NETWORKS.get(network, {}).get("symbol") if network else None)
    if symbol and symbol in TOKENS:
        symbol = TOKENS[symbol].get("symbol", symbol)
    step = state.get("step", 1)
    low, everything = title.lower(), " ".join(lines).lower()
    status = label = None
    if "withdrawal confirmation" in low or "review" in low:
        step = 4
    elif "destination address" in everything and step < 3:
        step = 3
    if "cancel" in low:
        status, label = "muted", "Cancelled"
    elif "processing" in low or "sending" in low:
        step, status, label = 5, "pending", "Sending"
    elif low.startswith("sent") or "successful" in low:
        step = 5
        status, label = ("pending", "Pending") if "pending" in everything else ("success", "Confirmed")
    elif "failed" in low or low.startswith("error"):
        status, label = ("failed", "Failed") if step == 5 else ("error", "Error")
    elif any(w in low for w in _CARD_ERROR_WORDS) or low.startswith("no ") or "\u26a0" in (text or "")[:4]:
        status, label = "error", "Check this"
    shown = {(symbol or "").upper(), (NETWORKS.get(network, {}).get("name") or "").lower()}
    rows = [(k, v) for k, v in rows
            if not (k.lower() in ("token", "asset") and v.upper() in shown)
            and not (k.lower() == "network" and v.lower() in shown)]
    if not rows and not notes:
        notes = {"pending": ["Sending your withdrawal\u2026", "This can take a few seconds."],
                 "muted": ["Withdrawal cancelled.", "Nothing was sent."]}.get(status, [])
    return {"title": title, "step": step, "rows": rows, "notes": notes, "symbol": symbol,
            "network_name": NETWORKS.get(network, {}).get("name") if network else None,
            "status": status, "status_label": label}


def _pair_text(asset, network) -> str:
    if not asset:
        return ""
    name = network_tag(swap_network_name(network)) if network else ""
    shown = TOKENS.get(asset, {}).get("symbol", asset) if asset in TOKENS else (
        NETWORKS.get(network, {}).get("symbol", asset) if asset == network else asset)
    return f"{shown} \u00b7 {name}" if name and name != shown else shown


def _short_addr(address) -> str:
    address = str(address or "")
    return address if len(address) <= 14 else f"{address[:6]}\u2026{address[-4:]}"


def _card_data(state: dict) -> dict:
    """User data for the card, falling back to what the flow held when the handler started."""
    data = dict(state.get("snapshot") or {})
    data.update({k: v for k, v in (state.get("ud") or {}).items() if v is not None})
    return data


def withdraw_trail(state: dict) -> list:
    """What the user picked so far, one value per withdraw step."""
    data = _card_data(state)
    network, token = data.get("withdraw_network"), data.get("withdraw_token")
    symbol = (TOKENS.get(token, {}).get("symbol", token) if token
              else NETWORKS.get(network, {}).get("symbol")) if network else None
    amount = data.get("withdraw_amount")
    memo = data.get("withdraw_memo")
    return [
        _pair_text(symbol, network) if symbol else "",
        f"{_fmt_amount(amount)} {symbol or ''}".strip() if amount is not None else "",
        _short_addr(data.get("withdraw_address")) if data.get("withdraw_address") else "",
        f"Memo: {memo}"[:24] if memo else "",
        "",
    ]


CONVERT_STEPS = ("Provider", "From", "To", "Amount", "Send to", "Review")


def convert_trail(swap: dict) -> list:
    dest = ""
    if swap.get("dest_address"):
        dest = _short_addr(swap["dest_address"]) if swap.get("dest_custom") else "Bot wallet"
    return [
        SWAP_PROVIDERS.get(swap.get("provider"), "") if swap.get("provider") else "",
        _pair_text(swap.get("from_asset"), swap.get("from_network")),
        _pair_text(swap.get("to_asset"), swap.get("to_network")),
        f"{_fmt_amount(swap['amount'])} {swap.get('from_asset', '')}".strip() if swap.get("amount") else "",
        dest,
        "",
    ]


def convert_card_spec(text: str, parse_mode, state: dict) -> dict:
    """Turn a convert screen's text into a convert step card."""
    lines = _plain_lines(text, parse_mode)
    swap = (state.get("ud") or {}).get("swap") or (state.get("snapshot") or {}).get("swap") or {}
    head = lines[0].rstrip(":") if lines else "Convert"
    body = lines[1:] if head.lower() in ("convert", "confirm swap", "swap submitted", "swap failed",
                                         "swap status", "swap cancelled") else lines
    rows, notes, i = [], [], 0
    while i < len(body):
        line = body[i]
        m = re.match(r"^([A-Za-z][A-Za-z0-9 ./()]{0,30}?):\s*(.*)$", line)
        if m and len(m.group(1).split()) <= 4 and not line.lower().startswith("http"):
            label, value = m.group(1).strip(), m.group(2).strip()
            if not value and i + 1 < len(body):
                i += 1
                value = body[i]
            if label.lower() in ("from", "to") and swap:
                pass
            elif label.lower().startswith("min") and " Max:" in value:
                lo, hi = value.split(" Max:", 1)
                unit = hi.split()[-1] if len(hi.split()) > 1 else ""
                rows += [("Min", f"{lo.strip()} {unit}".strip()), ("Max", hi.strip())]
            elif value and len(value) <= 70:
                rows.append((label, value))
            else:
                notes.append(line)
        else:
            notes.append(line)
        i += 1

    low, everything = head.lower(), " ".join(lines).lower()
    if not swap.get("provider"):
        step, title = 1, "Choose Provider"
    elif not swap.get("from_asset"):
        step, title = 2, "Swap From"
    elif not swap.get("to_asset"):
        step, title = 3, "Swap To"
    elif not swap.get("amount"):
        step, title = 4, "Enter Amount"
    elif not swap.get("dest_address") or (swap_memo_label(swap.get("to_network")) and "dest_memo" not in swap):
        step, title = 5, "Send To"
    else:
        step, title = 6, "Review Swap"
    status = label = None
    if "cancel" in everything and len(lines) <= 2:
        title, status, label = "Swap Cancelled", "muted", "Cancelled"
    elif low == "swap failed" or "expired" in everything and len(lines) <= 2:
        title, status, label = ("Swap Failed", "failed", "Failed") if low == "swap failed" \
            else ("Swap Expired", "error", "Expired")
    elif low == "swap submitted":
        step, title, status, label = 6, "Swap Submitted", "pending", "Submitted"
    elif low == "swap status":
        step, title = 6, "Swap Status"
        if any(w in everything for w in ("completed", "settled", "done")):
            status, label = "success", "Completed"
        elif any(w in everything for w in ("failed", "refund", "invalid", "expired")):
            status, label = "failed", "Not completed"
        else:
            status, label = "pending", "In progress"
    elif low == "confirm swap":
        step, title = 6, "Review Swap"
    elif notes and len(notes) == 1 and not rows and notes[0].endswith(("...", "\u2026")):
        status, label = "pending", "Working"
    elif any(w in everything for w in _CARD_ERROR_WORDS + ("no route", "no assets", "no destination",
                                                            "could not", "please enter")):
        status, label = "error", "Check this"
    symbol = swap.get("from_asset")
    network = swap.get("from_network")
    return {"title": title, "step": step, "rows": rows, "notes": notes,
            "symbol": TOKENS.get(symbol, {}).get("symbol", symbol) if symbol else None,
            "network_name": NETWORKS.get(network, {}).get("name") if network else None,
            "status": status, "status_label": label, "kicker": "CONVERT", "steps": CONVERT_STEPS,
            "trail": convert_trail(swap), "accent": BANNER_ACCENTS["convert"]}


_AMOUNT_ERROR_TITLES = ("not enough balance", "invalid amount", "price unavailable")


def _amount_unit_toggle(text, parse_mode, spec, ud):
    """Amount pages get a button to switch between typing the coin amount and a USD amount."""
    if ud is None:
        return None
    low = " ".join(_plain_lines(text, parse_mode)).lower()
    coin_prompt = re.search(r"\benter (the )?amount", low) is not None
    usd_prompt = "dollar amount" in low
    if coin_prompt and not usd_prompt:
        ud.pop("withdraw_usd_mode", None)
    if not (coin_prompt or usd_prompt or spec["title"].lower() in _AMOUNT_ERROR_TITLES):
        return None
    symbol = spec.get("symbol") or "coin"
    if ud.get("withdraw_usd_mode"):
        return ikb(f"Enter in {symbol}", callback_data="wd_amt_coin", token=symbol, style="primary")
    return ikb("Enter in USD", callback_data="wd_amt_usd", ui_name="money", style="primary")


async def live_usd_price(symbol: str):
    """USD price only when it is live (not the hard-coded fallback)."""
    if symbol in ("USDT", "USDC"):
        return Decimal("1")
    try:
        price = await PriceFetcher.get_price(symbol)
    except Exception:
        return None
    cached = PriceFetcher._price_cache.get(symbol)
    if price and price > 0 and cached and cached[0] == price:
        return price
    return None


def _withdraw_unit(network: str, token: str):
    if token and token in TOKENS:
        decimals = TOKENS[token].get("networks", {}).get(network, {}).get("decimals") or 8
        return TOKENS[token]["symbol"], min(int(decimals), 8)
    return NETWORKS[network]["symbol"], 8


def _card_reuse_target(state: dict, chat_id):
    """The card on screen that this handler should edit instead of sending a new message."""
    for key in reversed(state.get("deferred") or []):
        if key[0] == chat_id and key not in state.get("reused", ()):
            return key[1]
    last = LAST_CARD.get(chat_id)
    if last is None or (chat_id, last) in FINAL_CARDS:
        return None
    if state.get("user_msg") and state["user_msg"][0] == chat_id:
        return last
    if state.get("tapped") == (chat_id, last):
        return last
    return None


def card_caption(spec: dict, state: dict) -> str:
    """Caption under a withdraw/convert card: its title and everything picked so far."""
    data = _card_data(state)
    lines = [f"<b>{esc(spec.get('title') or 'Withdraw')}</b>"]
    used = set()

    def add(label, value, code=False):
        if value in (None, ""):
            return
        used.add(label.lower())
        value = esc(str(value))
        lines.append(f"{esc(label)}:  " + (f"<code>{value}</code>" if code else f"<b>{value}</b>"))

    if state.get("kind") == "convert":
        swap = data.get("swap") or {}
        add("Provider", SWAP_PROVIDERS.get(swap.get("provider")) if swap.get("provider") else None)
        if swap.get("from_asset"):
            add("From", _pair_text(swap.get("from_asset"), swap.get("from_network")))
        if swap.get("to_asset"):
            add("To", _pair_text(swap.get("to_asset"), swap.get("to_network")))
        if swap.get("amount"):
            add("Amount", f"{_fmt_amount(swap['amount'])} {swap.get('from_asset', '')}".strip())
        if swap.get("dest_address"):
            custom = bool(swap.get("dest_custom"))
            add("Send to", swap["dest_address"] if custom else "Bot wallet", code=custom)
        add("Memo", swap.get("dest_memo"), code=True)
    else:
        trail = withdraw_trail(state)
        add("Asset", trail[0])
        add("Amount", trail[1])
        named = data.get("withdraw_to_name")
        if named and data.get("withdraw_address") and named[0] == data.get("withdraw_address"):
            add("To", "@" + named[1])
            add("Address", short5(named[0]), code=True)
        else:
            add("Address", data.get("withdraw_address"), code=True)
        add("Memo", data.get("withdraw_memo"), code=True)
    alias = {"token": "asset", "network": "asset", "to": "address", "destination": "address",
             "comment": "memo", "send to": "address"}
    for label, value in spec.get("rows") or []:
        low = label.lower()
        key = alias.get(low, low)
        if key in used or (key == "address" and "send to" in used) or len(lines) >= 12:
            continue
        add(key.title() if key != low else label, value,
            code="hash" in low or key in ("address", "memo"))
    if spec.get("tip"):
        lines += ["", f"{ui('idea')} <i>{esc(spec['tip'])}</i>"]
    return "\n".join(lines)


async def withdraw_card_message(bot, chat_id, text, parse_mode, reply_markup, target=None):
    """Draw the screen as a withdraw/convert card and show it by editing the card already on
    screen in place (editMessageMedia). Only sends a new photo when there is nothing to edit."""
    state = WITHDRAW_CARD.get() or {}
    if state.get("kind") == "convert":
        spec = convert_card_spec(text, parse_mode, state)
    else:
        spec = withdraw_card_spec(text, parse_mode, state)
        spec["trail"] = withdraw_trail(state)
    tips = [n[5:] for n in spec["notes"] if n.startswith("Tip: ")]
    spec["notes"] = [n for n in spec["notes"] if not n.startswith("Tip: ")]
    try:
        brand = f"@{bot.username}" if getattr(bot, "username", None) else None
    except Exception:
        brand = None
    png = await asyncio.to_thread(render_withdraw_card, brand=brand, **spec)
    if tips:
        spec["tip"] = tips[0]
    rows = list(reply_markup.inline_keyboard) if isinstance(reply_markup, InlineKeyboardMarkup) else []
    for label, value in spec["rows"]:
        if "hash" in label.lower() and len(value) > 20 and " " not in value:
            rows.insert(0, [ikb("Copy Hash", ui_name="copy", copy_text=CopyTextButton(value), style="success")])
            break
    if not rows and spec["step"] < 5 and spec["status"] != "muted":
        rows = [[InlineKeyboardButton("Cancel", callback_data="cancel_withdraw")]]
    unit_toggle = _amount_unit_toggle(text, parse_mode, spec, state.get("ud"))
    if unit_toggle:
        rows.insert(0, [unit_toggle, ikb("Max", callback_data="wd_amt_max", ui_name="money", style="success")])
    markup = InlineKeyboardMarkup(rows) if rows else None
    if target is None and state:
        target = _card_reuse_target(state, chat_id)
    final = spec["status"] in ("success", "failed", "muted") or spec["status_label"] in ("Submitted", "Pending")
    caption = card_caption(spec, state)
    token = WITHDRAW_CARD.set(None)
    try:
        msg = None
        if target is not None:
            target_msg = Message(target, datetime.now(), Chat(chat_id, "private"))
            if await edit_photo_in_place(bot, target_msg, png, markup, caption,
                                         note=spec.get("status_label") or "Updated"):
                msg = target_msg
        if msg is None:
            msg = await send_rich_screen(bot, chat_id, None, caption, markup, image=png)
            if msg is None:
                msg = await bot.send_photo(chat_id=chat_id, photo=png, caption=caption,
                                           parse_mode="HTML", reply_markup=markup)
            if target is not None:
                try:
                    await bot.delete_message(chat_id, target)
                except Exception:
                    pass
                RICH_REPLACED[(chat_id, target)] = msg.message_id
        if not hasattr(msg, "message_id"):
            return msg
        reused = state.get("reused")
        if reused is not None:
            if target is not None:
                reused.add((chat_id, target))
            reused.add((chat_id, msg.message_id))
        LAST_CARD[chat_id] = msg.message_id
        key = (chat_id, msg.message_id)
        FINAL_CARDS.add(key) if final else FINAL_CARDS.discard(key)
        _remember_owner(msg, CURRENT_USER_ID.get())
        return msg
    finally:
        WITHDRAW_CARD.reset(token)


def _install_withdraw_cards():
    from telegram import Bot

    orig_send = Bot.send_message
    orig_photo = Bot.send_photo
    edits = {name: getattr(Bot, name) for name in
             ("edit_message_text", "edit_message_caption", "edit_message_media")}

    async def send_message(self, *args, **kwargs):
        if WITHDRAW_CARD.get() is None:
            return await orig_send(self, *args, **kwargs)
        chat_id = kwargs.get("chat_id", args[0] if args else None)
        text = kwargs.get("text", args[1] if len(args) > 1 else "")
        return await withdraw_card_message(self, chat_id, text, kwargs.get("parse_mode"),
                                           kwargs.get("reply_markup"))

    async def send_photo(self, *args, **kwargs):
        if WITHDRAW_CARD.get() is None or not kwargs.get("caption"):
            return await orig_photo(self, *args, **kwargs)
        chat_id = kwargs.get("chat_id", args[0] if args else None)
        photo = kwargs.get("photo")
        if hasattr(photo, "close"):
            photo.close()
        return await withdraw_card_message(self, chat_id, kwargs["caption"], kwargs.get("parse_mode"),
                                           kwargs.get("reply_markup"))

    def _edit(name, text_of):
        orig = edits[name]

        async def wrapper(self, *args, **kwargs):
            if WITHDRAW_CARD.get() is None or kwargs.get("inline_message_id") or kwargs.get("chat_id") is None:
                return await orig(self, *args, **kwargs)
            text, parse_mode = text_of(args, kwargs)
            if not text:
                return await orig(self, *args, **kwargs)
            key = (kwargs["chat_id"], kwargs.get("message_id"))
            seen = 0
            while key in RICH_REPLACED and seen < 10:
                key, seen = (key[0], RICH_REPLACED[key]), seen + 1
            new = await withdraw_card_message(self, key[0], text, parse_mode, kwargs.get("reply_markup"),
                                              target=key[1])
            if new.message_id != key[1]:
                RICH_REPLACED[key] = new.message_id
            return new

        wrapper.__name__ = name
        wrapper.__doc__ = orig.__doc__
        setattr(Bot, name, wrapper)

    _edit("edit_message_text",
          lambda a, k: (k.get("text", a[0] if a else None), k.get("parse_mode")))
    _edit("edit_message_caption", lambda a, k: (k.get("caption"), k.get("parse_mode")))
    _edit("edit_message_media", lambda a, k: (getattr(k.get("media"), "caption", None),
                                              getattr(k.get("media"), "parse_mode", None)))
    orig_delete = Bot.delete_message

    async def delete_message(self, *args, **kwargs):
        state = WITHDRAW_CARD.get()
        chat_id = kwargs.get("chat_id", args[0] if args else None)
        message_id = kwargs.get("message_id", args[1] if len(args) > 1 else None)
        key = (chat_id, message_id)
        if state is None or key == state.get("user_msg"):
            return await orig_delete(self, *args, **kwargs)
        if "deferred" not in state:
            return await orig_delete(self, *args, **kwargs)
        if key in state["reused"]:
            return True
        # Keep the screen until the handler shows its next card: that card edits it in place.
        state["deferred"].append(key)
        return True

    send_message.__doc__, send_photo.__doc__ = orig_send.__doc__, orig_photo.__doc__
    delete_message.__doc__ = orig_delete.__doc__
    Bot.send_message, Bot.send_photo, Bot.delete_message = send_message, send_photo, delete_message


_install_withdraw_cards()


def _install_screen_reuse():
    from telegram import Bot

    orig_delete, orig_photo = Bot.delete_message, Bot.send_photo

    async def delete_message(self, *args, **kwargs):
        state = SCREEN_REUSE.get()
        if state is None or WITHDRAW_CARD.get() is not None:
            return await orig_delete(self, *args, **kwargs)
        key = (kwargs.get("chat_id", args[0] if args else None),
               kwargs.get("message_id", args[1] if len(args) > 1 else None))
        if key == state["user_msg"]:
            return await orig_delete(self, *args, **kwargs)
        if key in state["used"]:
            return True
        if key not in state["deferred"]:
            state["deferred"].append(key)
        return True

    async def send_photo(self, *args, **kwargs):
        state = SCREEN_REUSE.get()
        if state is None or WITHDRAW_CARD.get() is not None or kwargs.get("photo") is None:
            return await orig_photo(self, *args, **kwargs)
        key = _take_reuse(state, kwargs.get("chat_id", args[0] if args else None))
        if key is not None and key not in RICH_TEXT_TARGETS:
            photo = kwargs["photo"]
            media = InputMediaPhoto(photo, caption=kwargs.get("caption"), parse_mode=kwargs.get("parse_mode"))
            try:
                msg = await self.edit_message_media(chat_id=key[0], message_id=key[1], media=media,
                                                    reply_markup=kwargs.get("reply_markup"))
                if hasattr(msg, "message_id"):
                    state["used"].add(key)
                    return msg
            except Exception as e:
                logger.debug(f"Screen edit in place failed, sending a new one: {e}")
            if hasattr(photo, "seek"):
                photo.seek(0)
        return await orig_photo(self, *args, **kwargs)

    delete_message.__doc__, send_photo.__doc__ = orig_delete.__doc__, orig_photo.__doc__
    Bot.delete_message, Bot.send_photo = delete_message, send_photo


_install_screen_reuse()


_KNOWN_BOT_CHATS = {}


def _remember_bot_chat(update: Update):
    """Keep a persistent list of groups/channels the bot is in (for /get_link)."""
    chat = update.effective_chat
    if not chat or chat.type not in ("group", "supergroup", "channel"):
        return
    try:
        member_update = update.my_chat_member
        if member_update and member_update.new_chat_member.status in ("left", "kicked"):
            _KNOWN_BOT_CHATS.pop(chat.id, None)
            db.remove_bot_chat(chat.id)
            return
        title = chat.title or str(chat.id)
        if _KNOWN_BOT_CHATS.get(chat.id) != title or member_update:
            _KNOWN_BOT_CHATS[chat.id] = title
            db.save_bot_chat(chat.id, title, chat.type)
    except Exception as e:
        logger.debug(f"Could not record chat {chat.id}: {e}")


async def track_update_user(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Runs before every handler: bind the acting user and reject button
    presses on menus that belong to somebody else."""
    user = update.effective_user
    CURRENT_USER_ID.set(user.id if user else None)

    _remember_bot_chat(update)

    query = update.callback_query
    if not query or not query.message or not user:
        return
    if (query.data or "").startswith("reply_to_owner:"):
        return
    owner = MESSAGE_OWNERS.get((query.message.chat_id, query.message.message_id))
    if owner is not None and owner != user.id:
        try:
            await query.answer("This menu belongs to another user.", show_alert=True)
        except Exception:
            pass
        raise ApplicationHandlerStop


def get_banner_path(name: str) -> str:
    """Get the path to a banner image."""
    return os.path.join(ASSETS_DIR, f"{name}.png")


QR_STRIP_COLOR = (23, 33, 43)  # Telegram dark theme background
QR_RICH_BOX_SIZE = int(os.getenv("QR_RICH_BOX_SIZE", "7"))  # px per QR square in rich messages


_QR_LOGO = {}


def _qr_logo(size: int):
    """Vex 'V' tile cut from the brand picture, rounded, at `size` px (cached)."""
    if size not in _QR_LOGO:
        from PIL import Image, ImageDraw
        src = Image.open(os.path.join(os.path.dirname(os.path.abspath(__file__)), "assets", "brand",
                                      "profile.png")).convert("RGB")
        w = src.width
        tile = src.crop((int(w * 0.25), int(w * 0.25), int(w * 0.75), int(w * 0.75))).resize(
            (size, size), Image.LANCZOS)
        mask = Image.new("L", (size * 4, size * 4), 0)
        ImageDraw.Draw(mask).rounded_rectangle([0, 0, size * 4 - 1, size * 4 - 1], radius=size, fill=255)
        _QR_LOGO[size] = (tile, mask.resize((size, size), Image.LANCZOS))
    return _QR_LOGO[size]


def _stamp_qr_logo(img, box_size: int):
    """Vex logo on a white pad in the QR centre, sized to stay well inside H-level correction."""
    try:
        from PIL import ImageDraw
        modules = img.width // box_size
        side = max(3, int(modules * 0.2)) * box_size
        pad = box_size
        x, y = (img.width - side) // 2, (img.height - side) // 2
        ImageDraw.Draw(img).rounded_rectangle([x - pad, y - pad, x + side + pad - 1, y + side + pad - 1],
                                              radius=pad * 2, fill="white")
        tile, mask = _qr_logo(side)
        img.paste(tile, (x, y), mask)
    except Exception as e:
        logger.debug(f"QR logo skipped: {e}")


def generate_qr_code(data: str, box_size: int = 10, strip: bool = True) -> io.BytesIO:
    """Generate a QR code image for the given data and return as BytesIO."""
    if not QR_AVAILABLE:
        return None
    try:
        qr = qrcode.QRCode(
            version=1,
            # High correction (~30% recoverable) leaves room for the centre logo.
            error_correction=qrcode.constants.ERROR_CORRECT_H,
            box_size=box_size,
            border=1,  # thinnest edge that still scans on Telegram's dark theme
        )
        qr.add_data(data)
        qr.make(fit=True)
        img = qr.make_image(fill_color="black", back_color="white").convert("RGB")
        _stamp_qr_logo(img, box_size)
        if strip:
            # Photo messages are stretched to the bubble width: centre the QR on a
            # wide dark strip so it renders small.
            from PIL import Image
            pad = img.height // 12
            canvas = Image.new("RGB", (int(img.width * 2.6), img.height + 2 * pad), QR_STRIP_COLOR)
            canvas.paste(img, ((canvas.width - img.width) // 2, pad))
            img = canvas
        bio = io.BytesIO()
        img.save(bio, format="PNG")
        bio.seek(0)
        return bio
    except Exception as e:
        logger.warning(f"QR code generation failed: {e}")
        return None


async def edit_message_caption(query, caption: str, reply_markup):
    """Edit only the message caption and keyboard (keeps same image). For menu navigation within same section."""
    try:
        if query.message.photo:
            await query.message.edit_caption(
                caption=caption,
                parse_mode="Markdown",
                reply_markup=reply_markup
            )
        else:
            await query.message.edit_text(
                text=caption,
                parse_mode="Markdown",
                reply_markup=reply_markup
            )
    except Exception:
        pass


async def send_new_message_with_banner(query, banner_name: str, caption: str, reply_markup,
                                       parse_mode: str = "Markdown", rich: bool = False):
    """Delete current message and send new one with banner image. For changing sections or returning to main menu."""
    if rich and await replace_with_rich(query, banner_name, caption, reply_markup, parse_mode):
        return
    chat_id = query.message.chat_id
    try:
        await query.message.delete()
    except Exception:
        pass
    
    banner_path = get_banner_path(banner_name)
    if os.path.exists(banner_path):
        with open(banner_path, "rb") as photo:
            await query.get_bot().send_photo(
                chat_id=chat_id,
                photo=photo,
                caption=caption,
                parse_mode=parse_mode,
                reply_markup=reply_markup
            )
    else:
        await query.get_bot().send_message(
            chat_id=chat_id,
            text=caption,
            parse_mode=parse_mode,
            reply_markup=reply_markup
        )


async def send_screen(bot, chat_id, banner, caption, parse_mode: str = "Markdown", reply_markup=None):
    """Rich message with in-text buttons, or the classic banner photo if rich fails."""
    return await send_rich_screen(bot, chat_id, banner, caption, reply_markup, parse_mode) or \
        await bot.send_photo(chat_id=chat_id, photo=open(get_banner_path(banner), "rb"),
                             caption=caption, parse_mode=parse_mode, reply_markup=reply_markup)


async def edit_message_with_banner(
    query, banner_name: str, caption: str, reply_markup, parse_mode: str = "Markdown",
    rich: bool = False
):
    """Edit the message caption and keyboard. Falls back to delete/send if needed."""
    if rich and await replace_with_rich(query, banner_name, caption, reply_markup, parse_mode):
        return
    try:
        if query.message.photo:
            await query.message.edit_caption(
                caption=caption,
                parse_mode=parse_mode,
                reply_markup=reply_markup
            )
        else:
            await query.message.edit_text(
                text=caption,
                parse_mode=parse_mode,
                reply_markup=reply_markup
            )
    except Exception:
        await send_new_message_with_banner(query, banner_name, caption, reply_markup, parse_mode)


BOT_TOKEN = os.getenv("TELEGRAM_BOT_TOKEN")
ALLOWED_USER_ID = 6643621069
ALLOWED_CHAT_ID = -1002215462357

USER_ACCESS = {
    6643621069: [1, 2],
    7103743713: [2],
}
# Anyone can use the bot; set PUBLIC_BOT=0 to allow only USER_ACCESS and /add-ed users.
def dec_str(value) -> str:
    """Decimal as plain fixed-point text (never 8.05E-10 style)."""
    d = Decimal(str(value))
    return f"{d.normalize():f}" if d else "0"


# Messages (cards, QR codes) can be forwarded and saved; set PROTECT_CONTENT=1 to block that.
PROTECT_CONTENT = os.getenv("PROTECT_CONTENT", "0").strip().lower() in ("1", "true", "yes", "on")
PUBLIC_BOT = os.getenv("PUBLIC_BOT", "1").strip().lower() not in ("0", "false", "no", "off")
ENCRYPTION_KEY = os.getenv("ENCRYPTION_KEY", "default_key_change_me_32bytes!")
TRONGRID_API_KEY = os.getenv("TRONGRID_API_KEY", "")

# SideShift.ai instant exchange (used by /convert for real on-chain swaps)
SIDESHIFT_API = "https://sideshift.ai/api/v2"
SIDESHIFT_AFFILIATE_ID = os.getenv("SIDESHIFT_AFFILIATE_ID", "")
SIDESHIFT_SECRET = os.getenv("SIDESHIFT_SECRET", "")

# LI.FI DEX/bridge aggregator (EVM chains incl. opBNB; API key optional)
LIFI_API = "https://li.quest/v1"
LIFI_API_KEY = os.getenv("LIFI_API_KEY", "")

wallet_balances_cache = {}
wallet_cache_initialized = False  # Flag to track if cache has been initialized on first run
notification_cooldowns = {}  # Track last notification time per user/token to prevent spam
last_notified_balances = {}  # Track highest balance already notified per wallet/token

NETWORKS = {
    "ETH": {
        "name": "Ethereum",
        "rpc": "https://ethereum.publicnode.com",
        "rpc_fallbacks": [
            "https://1rpc.io/eth",
            "https://eth.drpc.org",
            "https://rpc.builder0x69.io"
        ],
        "chain_id": 1,
        "symbol": "ETH",
        "explorer": "https://etherscan.io",
        "type": "evm",
        "icon": "\u26aa"
    },
    "BSC": {
        "name": "BNB Chain",
        "rpc": "https://bsc-dataseed.binance.org",
        "rpc_fallbacks": [
            "https://bsc-dataseed1.defibit.io",
            "https://bsc-dataseed1.ninicoin.io",
            "https://bsc-rpc.publicnode.com"
        ],
        "chain_id": 56,
        "symbol": "BNB",
        "explorer": "https://bscscan.com",
        "type": "evm",
        "icon": "\U0001F7E1"
    },
    "OPBNB": {
        "name": "opBNB",
        "rpc": "https://opbnb-mainnet-rpc.bnbchain.org",
        "rpc_fallbacks": [
            "https://opbnb.drpc.org",
            "https://opbnb-rpc.publicnode.com",
            "https://1rpc.io/opbnb"
        ],
        "chain_id": 204,
        "symbol": "BNB",
        "explorer": "https://opbnb.bscscan.com",
        "type": "evm",
        "icon": "\U0001F7E1"
    },
    "POLYGON": {
        "name": "Polygon",
        "rpc": "https://polygon-bor-rpc.publicnode.com",
        "rpc_fallbacks": [
            "https://polygon.drpc.org",
            "https://polygon.publicnode.com",
            "https://rpc-mainnet.matic.quiknode.pro"
        ],
        "chain_id": 137,
        "symbol": "MATIC",
        "explorer": "https://polygonscan.com",
        "type": "evm",
        "icon": "\U0001F7E3"
    },
    "SOLANA": {
        "name": "Solana",
        "rpc": "https://api.mainnet-beta.solana.com",
        "rpc_fallbacks": [
            "https://api.mainnet.solana.com",
            "https://solana-rpc.publicnode.com",
            "https://solana.publicnode.com"
        ],
        "symbol": "SOL",
        "explorer": "https://solscan.io",
        "type": "solana",
        "icon": "\U0001F7E2"
    },
    "TRON": {
        "name": "Tron",
        "rpc": "https://api.trongrid.io",
        "rpc_fallbacks": [],
        "symbol": "TRX",
        "explorer": "https://tronscan.org",
        "type": "tron",
        "icon": "\U0001F534"
    },
    "LTC": {
        "name": "Litecoin",
        "rpc": "https://ltc.getblock.io/mainnet/",
        "rpc_fallbacks": [],
        "symbol": "LTC",
        "explorer": "https://blockchair.com/litecoin",
        "type": "ltc",
        "icon": "\U0001F315"
    },
    "BTC": {
        "name": "Bitcoin",
        "rpc": "",
        "rpc_fallbacks": [],
        "symbol": "BTC",
        "explorer": "https://blockchair.com/bitcoin",
        "type": "btc",
        "icon": "\U0001F7E0"
    },
    "TON": {
        "name": "GRAM (prev. TON)",
        "rpc": "https://toncenter.com/api/v2",
        "rpc_fallbacks": [],
        "symbol": "GRAM",
        "explorer": "https://tonviewer.com",
        "type": "ton",
        "icon": "\U0001F48E"
    }
}

_WEB3_CLIENTS = {}
_WEB3_PREFERRED = {}
_RPC_COOLDOWN = {}
_RPC_COOLDOWN_SECONDS = 300


def _web3_for(rpc: str) -> Web3:
    w3 = _WEB3_CLIENTS.get(rpc)
    if w3 is None:
        w3 = Web3(Web3.HTTPProvider(rpc, request_kwargs={"timeout": 8}))
        _WEB3_CLIENTS[rpc] = w3
    return w3


def _mark_rpc_failed(network: str, rpc: str, error: Exception):
    if rpc not in _RPC_COOLDOWN:
        logger.warning(f"RPC {rpc} failed ({error}); skipping it for {_RPC_COOLDOWN_SECONDS // 60} min")
    _RPC_COOLDOWN[rpc] = time.time() + _RPC_COOLDOWN_SECONDS
    if _WEB3_PREFERRED.get(network) == rpc:
        _WEB3_PREFERRED.pop(network, None)


def evm_rpc_order(network: str) -> list:
    """RPC URLs for a network: last known-good first, cooling-down ones last."""
    network_info = NETWORKS.get(network) or {}
    rpcs = [network_info.get("rpc")] + network_info.get("rpc_fallbacks", [])
    rpcs = [r for r in rpcs if r]
    now = time.time()
    for rpc in [r for r, until in _RPC_COOLDOWN.items() if until <= now]:
        _RPC_COOLDOWN.pop(rpc, None)
    healthy = [r for r in rpcs if r not in _RPC_COOLDOWN]
    cooling = [r for r in rpcs if r in _RPC_COOLDOWN]
    preferred = _WEB3_PREFERRED.get(network)
    if preferred in healthy:
        healthy.remove(preferred)
        healthy.insert(0, preferred)
    return healthy + cooling


def evm_call(network: str, fn):
    """Run fn(w3) against each RPC until one succeeds (blocking)."""
    last_error = None
    for rpc in evm_rpc_order(network):
        try:
            result = fn(_web3_for(rpc))
            _WEB3_PREFERRED[network] = rpc
            _RPC_COOLDOWN.pop(rpc, None)
            return result
        except Exception as e:
            last_error = e
            _mark_rpc_failed(network, rpc, e)
    raise last_error or RuntimeError(f"No RPC available for {network}")


def evm_send_raw(network: str, raw_tx, tx_hash) -> str:
    """Broadcast a signed tx, trying each RPC until one accepts it."""
    tx_hash = Web3.to_hex(tx_hash)
    last_error = None
    for rpc in evm_rpc_order(network):
        try:
            _web3_for(rpc).eth.send_raw_transaction(raw_tx)
            _WEB3_PREFERRED[network] = rpc
            return tx_hash
        except Exception as e:
            message = str(e).lower()
            if "already known" in message or "known transaction" in message:
                return tx_hash
            last_error = e
            if not isinstance(e, (requests.exceptions.RequestException, OSError)):
                raise
            _mark_rpc_failed(network, rpc, e)
    raise last_error or RuntimeError(f"No RPC available for {network}")


def get_web3_with_retry(network: str, max_retries: int = 3):
    """Get a Web3 instance for a network, preferring the last working RPC."""
    if network not in NETWORKS:
        return None
    for rpc in evm_rpc_order(network):
        w3 = _web3_for(rpc)
        try:
            w3.eth.block_number
            _WEB3_PREFERRED[network] = rpc
            _RPC_COOLDOWN.pop(rpc, None)
            return w3
        except Exception as e:
            _mark_rpc_failed(network, rpc, e)
    return _web3_for(NETWORKS[network]["rpc"])

TOKENS = {
    "ETH": {
        "name": "Ethereum",
        "symbol": "ETH",
        "icon": "\u26aa",
        "native": True,
        "networks": {
            "ETH": {"native": True, "decimals": 18}
        }
    },
    "BNB": {
        "name": "BNB",
        "symbol": "BNB",
        "icon": "\U0001F7E1",
        "native": True,
        "networks": {
            "BSC": {"native": True, "decimals": 18},
            "OPBNB": {"native": True, "decimals": 18}
        }
    },
    "MATIC": {
        "name": "Polygon",
        "symbol": "MATIC",
        "icon": "\U0001F7E3",
        "native": True,
        "networks": {
            "POLYGON": {"native": True, "decimals": 18}
        }
    },
    "SOL": {
        "name": "Solana",
        "symbol": "SOL",
        "icon": "\U0001F7E2",
        "native": True,
        "networks": {
            "SOLANA": {"native": True, "decimals": 9}
        }
    },
    "TRX": {
        "name": "Tron",
        "symbol": "TRX",
        "icon": "\U0001F534",
        "native": True,
        "networks": {
            "TRON": {"native": True, "decimals": 6}
        }
    },
    "USDT": {
        "name": "Tether USD",
        "symbol": "USDT",
        "icon": "\U0001F4B5",
        "networks": {
            "ETH": {
                "address": "0xdAC17F958D2ee523a2206206994597C13D831ec7",
                "decimals": 6
            },
            "BSC": {
                "address": "0x55d398326f99059fF775485246999027B3197955",
                "decimals": 18
            },
            "OPBNB": {
                "address": "0x9e5AAC1Ba1a2e6aEd6b32689DFcF62A509Ca96f3",
                "decimals": 18
            },
            "POLYGON": {
                "address": "0xc2132D05D31c914a87C6611C10748AEb04B58e8F",
                "decimals": 6
            },
            "TRON": {
                "address": "TR7NHqjeKQxGTCi8q8ZY4pL8otSzgjLj6t",
                "decimals": 6
            },
            "SOLANA": {
                "address": "Es9vMFrzaCERmJfrF4H2FYD4KCoNkY11McCe8BenwNYB",
                "decimals": 6
            }
        }
    },
    "USDC": {
        "name": "USD Coin",
        "symbol": "USDC",
        "icon": "\U0001F4B2",
        "networks": {
            "ETH": {
                "address": "0xA0b86991c6218b36c1d19D4a2e9Eb0cE3606eB48",
                "decimals": 6
            },
            "BSC": {
                "address": "0x8AC76a51cc950d9822D68b83fE1Ad97B32Cd580d",
                "decimals": 18
            },
            "POLYGON": {
                "address": "0x3c499c542cEF5E3811e1192ce70d8cC03d5c3359",
                "decimals": 6
            },
            "SOLANA": {
                "address": "EPjFWdd5AufqSSqeM2qN1xzybapC8G4wEGGkZwyTDt1v",
                "decimals": 6
            }
        }
    },
    "DAI": {
        "name": "Dai",
        "symbol": "DAI",
        "icon": "\U0001FA99",
        "networks": {
            "ETH": {"address": "0x6B175474E89094C44Da98b954EedeAC495271d0F", "decimals": 18},
            "BSC": {"address": "0x1AF3F329e8BE154074D8769D1FFa4eE058B1DBc3", "decimals": 18},
            "POLYGON": {"address": "0x8f3Cf7ad23Cd3CaDbD9735AFf958023239c6A063", "decimals": 18}
        }
    },
    "WBTC": {
        "name": "Wrapped Bitcoin",
        "symbol": "WBTC",
        "icon": "\U0001FA99",
        "networks": {
            "ETH": {"address": "0x2260FAC5E5542a773Aa44fBCfeDf7C193bc2C599", "decimals": 8},
            "POLYGON": {"address": "0x1BFD67037B42Cf73acF2047067bd4F2C47D9BfD6", "decimals": 8}
        }
    },
    "BTCB": {
        "name": "Bitcoin BEP20",
        "symbol": "BTCB",
        "icon": "\U0001FA99",
        "networks": {
            "BSC": {"address": "0x7130d2A12B9BCbFAe4f2634d864A1Ee1Ce3Ead9c", "decimals": 18}
        }
    },
    "WETH": {
        "name": "Wrapped Ether",
        "symbol": "WETH",
        "icon": "\U0001FA99",
        "networks": {
            "ETH": {"address": "0xC02aaA39b223FE8D0A0e5C4F27eAD9083C756Cc2", "decimals": 18},
            "POLYGON": {"address": "0x7ceB23fD6bC0adD59E62ac25578270cFf1b9f619", "decimals": 18}
        }
    },
    "LINK": {
        "name": "Chainlink",
        "symbol": "LINK",
        "icon": "\U0001FA99",
        "networks": {
            "ETH": {"address": "0x514910771AF9Ca656af840dff83E8264EcF986CA", "decimals": 18},
            "BSC": {"address": "0xF8A0BF9cF54Bb92F17374d9e9A321E6a111a51bD", "decimals": 18},
            "POLYGON": {"address": "0x53E0bca35eC356BD5ddDFebbD1Fc0fD03FaBad39", "decimals": 18}
        }
    },
    "UNI": {
        "name": "Uniswap",
        "symbol": "UNI",
        "icon": "\U0001FA99",
        "networks": {
            "ETH": {"address": "0x1f9840a85d5aF5bf1D1762F925BDADdC4201F984", "decimals": 18},
            "BSC": {"address": "0xBf5140A22578168FD562DCcF235E5D43A02ce9B1", "decimals": 18},
            "POLYGON": {"address": "0xb33EaAd8d922B1083446DC23f610c2567fB5180f", "decimals": 18}
        }
    },
    "AAVE": {
        "name": "Aave",
        "symbol": "AAVE",
        "icon": "\U0001FA99",
        "networks": {
            "ETH": {"address": "0x7Fc66500c84A76Ad7e9c93437bFc5Ac33E2DDaE9", "decimals": 18},
            "POLYGON": {"address": "0xD6DF932A45C0f255f85145f286eA0b292B21C90B", "decimals": 18}
        }
    },
    "SHIB": {
        "name": "Shiba Inu",
        "symbol": "SHIB",
        "icon": "\U0001FA99",
        "networks": {
            "ETH": {"address": "0x95aD61b0a150d79219dCF64E1E6Cc01f0B64C4cE", "decimals": 18},
            "BSC": {"address": "0x2859e4544C4bB03966803b044A93563Bd2D0DD4D", "decimals": 18}
        }
    },
    "PEPE": {
        "name": "Pepe",
        "symbol": "PEPE",
        "icon": "\U0001FA99",
        "networks": {
            "ETH": {"address": "0x6982508145454Ce325dDbE47a25d4ec3d2311933", "decimals": 18},
            "BSC": {"address": "0x25d887Ce7a35172C62FeBFD67a1856F20FaEbB00", "decimals": 18}
        }
    },
    "DOGE": {
        "name": "Dogecoin BEP20",
        "symbol": "DOGE",
        "icon": "\U0001FA99",
        "networks": {
            "BSC": {"address": "0x4206931337dc273a630d328dA6441786BfaD668f", "decimals": 8}
        }
    },
    "XRP": {
        "name": "XRP BEP20",
        "symbol": "XRP",
        "icon": "\U0001FA99",
        "networks": {
            "BSC": {"address": "0x1D2F0da169ceB9fC7B3144628dB156f3F6c60dBE", "decimals": 18}
        }
    },
    "ADA": {
        "name": "Cardano BEP20",
        "symbol": "ADA",
        "icon": "\U0001FA99",
        "networks": {
            "BSC": {"address": "0x3EE2200Efb3400fAbB9AacF31297cBdD1d435D47", "decimals": 18}
        }
    },
    "CAKE": {
        "name": "PancakeSwap",
        "symbol": "CAKE",
        "icon": "\U0001FA99",
        "networks": {
            "BSC": {"address": "0x0E09FaBB73Bd3Ade0a17ECC321fD13a19e81cE82", "decimals": 18}
        }
    },
    "FDUSD": {
        "name": "First Digital USD",
        "symbol": "FDUSD",
        "icon": "\U0001FA99",
        "networks": {
            "BSC": {"address": "0xc5f0f7b66764F6ec8C8Dff7BA683102295E16409", "decimals": 18}
        }
    },
    "BONK": {
        "name": "Bonk",
        "symbol": "BONK",
        "icon": "\U0001FA99",
        "networks": {
            "SOLANA": {"address": "DezXAZ8z7PnrnRJjz3wXBoRgixCa6xjnB7YaB1pPB263", "decimals": 5}
        }
    },
    "JUP": {
        "name": "Jupiter",
        "symbol": "JUP",
        "icon": "\U0001FA99",
        "networks": {
            "SOLANA": {"address": "JUPyiwrYJFskUPiHa7hkeR8VUtAeFoSYbKedZNsDvCN", "decimals": 6}
        }
    },
    "WIF": {
        "name": "dogwifhat",
        "symbol": "WIF",
        "icon": "\U0001FA99",
        "networks": {
            "SOLANA": {"address": "EKpQGSJtjMFqKZ9KQanSqYXRcF8fBopzLHYxdM65zcjm", "decimals": 6}
        }
    },
    "BTC": {
        "name": "Bitcoin",
        "symbol": "BTC",
        "icon": "\U0001F7E0",
        "native": True,
        "networks": {
            "BTC": {"native": True, "decimals": 8}
        }
    },
    "LTC": {
        "name": "Litecoin",
        "symbol": "LTC",
        "icon": "\U0001F315",
        "native": True,
        "networks": {
            "LTC": {"native": True, "decimals": 8}
        }
    },
    "TON": {
        "name": "GRAM (prev. TON)",
        "symbol": "GRAM",
        "icon": "\U0001F48E",
        "native": True,
        "networks": {
            "TON": {"native": True, "decimals": 9}
        }
    }
}

ERC20_ABI = [
    {
        "constant": True,
        "inputs": [{"name": "_owner", "type": "address"}],
        "name": "balanceOf",
        "outputs": [{"name": "balance", "type": "uint256"}],
        "type": "function"
    },
    {
        "constant": True,
        "inputs": [],
        "name": "decimals",
        "outputs": [{"name": "", "type": "uint8"}],
        "type": "function"
    },
    {
        "constant": True,
        "inputs": [],
        "name": "symbol",
        "outputs": [{"name": "", "type": "string"}],
        "type": "function"
    },
    {
        "constant": False,
        "inputs": [
            {"name": "_to", "type": "address"},
            {"name": "_value", "type": "uint256"}
        ],
        "name": "transfer",
        "outputs": [{"name": "", "type": "bool"}],
        "type": "function"
    }
]

WITHDRAW_TOKEN, WITHDRAW_NETWORK, WITHDRAW_CONFIRM_SELECTION, WITHDRAW_AMOUNT, WITHDRAW_ADDRESS, WITHDRAW_CONFIRM = range(6)
DEPOSIT_TOKEN, DEPOSIT_NETWORK, DEPOSIT_CONFIRM_SELECTION = range(6, 9)
GENERATE_NETWORK, GENERATE_CONFIRM = range(9, 11)
BALANCE_NETWORK = 11
CONVERT_FROM_ASSET, CONVERT_TO_ASSET, CONVERT_AMOUNT_AI = range(12, 15)
WITHDRAW_QUICK_NETWORK = 15
CONVERT_PROVIDER = 16
CONVERT_DEST, CONVERT_DEST_ADDRESS = range(17, 19)
CONVERT_DEST_MEMO = 41
WITHDRAW_MEMO = 19
IMPORT_PHRASE, IMPORT_CONFIRM = range(20, 22)
WITHDRAW_QUICK_ASSET = 22
TON_MEMO_MAX_BYTES = 120

pending_withdrawals = {}


def clear_withdrawal_state(user_id, context):
    """Remove stale withdrawal data so the next withdrawal starts fresh."""
    for key in list(context.user_data.keys()):
        if key.startswith("withdraw_") and key != "withdraw_msg_id":
            del context.user_data[key]
    if user_id in pending_withdrawals:
        del pending_withdrawals[user_id]


TOKEN_ALIASES = {
    "usdt": "USDT", "tether": "USDT", "usd tether": "USDT", "ut": "USDT",
    "tether usd": "USDT", "usdt trc20": "USDT", "usdt bep20": "USDT", "usdterc20": "USDT",
    "usdc": "USDC", "usd coin": "USDC", "circle": "USDC", "uc": "USDC",
    "usd": "USDT", "dollar": "USDT", "dollars": "USDT",
    "eth": "ETH", "ethereum": "ETH", "ether": "ETH", "etherium": "ETH", "etherem": "ETH",
    "bnb": "BNB", "binance": "BNB", "binance coin": "BNB", "bsc": "BNB",
    "matic": "MATIC", "polygon": "MATIC", "pol": "MATIC", "poly": "MATIC",
    "sol": "SOL", "solana": "SOL", "solan": "SOL",
    "trx": "TRX", "tron": "TRX", "tronix": "TRX", "trn": "TRX",
    "ltc": "LTC", "litecoin": "LTC", "lite coin": "LTC", "lite": "LTC", "lc": "LTC",
    "ton": "TON", "toncoin": "TON",
    "btc": "BTC", "bitcoin": "BTC", "bit coin": "BTC", "xbt": "BTC",
    "dai": "DAI", "wbtc": "WBTC", "wrapped bitcoin": "WBTC", "btcb": "BTCB", "btc bep20": "BTCB",
    "weth": "WETH", "wrapped ether": "WETH", "link": "LINK", "chainlink": "LINK",
    "uni": "UNI", "uniswap": "UNI", "aave": "AAVE", "shib": "SHIB", "shiba": "SHIB", "shiba inu": "SHIB",
    "pepe": "PEPE", "doge": "DOGE", "dogecoin": "DOGE", "xrp": "XRP", "ripple": "XRP",
    "ada": "ADA", "cardano": "ADA", "cake": "CAKE", "pancakeswap": "CAKE",
    "fdusd": "FDUSD", "first digital usd": "FDUSD", "bonk": "BONK",
    "jup": "JUP", "jupiter": "JUP", "wif": "WIF", "dogwifhat": "WIF",
}

NETWORK_ALIASES = {
    "eth": "ETH", "ethereum": "ETH", "eth mainnet": "ETH", "ethereum mainnet": "ETH",
    "erc20": "ETH", "erc-20": "ETH", "etherium": "ETH", "etherem": "ETH", "ether": "ETH",
    "bsc": "BSC", "binance": "BSC", "binance smart chain": "BSC", "bnb chain": "BSC", "bnb": "BSC",
    "bep20": "BSC", "bep-20": "BSC", "bnb smart chain": "BSC", "smartchain": "BSC", "binance chain": "BSC",
    "opbnb": "OPBNB", "op bnb": "OPBNB", "opbnb chain": "OPBNB", "op-bnb": "OPBNB",
    "polygon": "POLYGON", "matic": "POLYGON", "poly": "POLYGON", "pol": "POLYGON",
    "matic network": "POLYGON", "polygon mainnet": "POLYGON", "polyg": "POLYGON",
    "solana": "SOLANA", "sol": "SOLANA", "solan": "SOLANA",
    "tron": "TRON", "trx": "TRON", "trc20": "TRON", "trc-20": "TRON", "tronix": "TRON", "trn": "TRON",
    "ltc": "LTC", "litecoin": "LTC", "lite": "LTC", "lite coin": "LTC",
    "btc": "BTC", "bitcoin": "BTC", "bit coin": "BTC", "bit": "BTC",
    "ton": "TON", "toncoin": "TON", "gram": "TON", "the open network": "TON",
}

def detect_token_from_text(text: str):
    """Detect token from user input with fuzzy matching."""
    text_lower = text.lower().strip()
    if text_lower in TOKEN_ALIASES:
        return TOKEN_ALIASES[text_lower]
    for token in TOKENS.keys():
        if token.lower() == text_lower:
            return token
    for alias, token in TOKEN_ALIASES.items():
        if alias in text_lower or text_lower in alias:
            return token
    return None

def detect_network_from_text(text: str):
    """Detect network from user input with fuzzy matching."""
    text_lower = text.lower().strip()
    if text_lower in NETWORK_ALIASES:
        return NETWORK_ALIASES[text_lower]
    for network in NETWORKS.keys():
        if network.lower() == text_lower:
            return network
    for alias, network in NETWORK_ALIASES.items():
        if alias in text_lower or text_lower in alias:
            return network
    return None

def get_available_networks_for_token(token: str):
    """Get list of networks that support a given token."""
    token_info = TOKENS.get(token) or custom_token(token)
    if not token_info:
        return []
    return list(token_info.get("networks", {}).keys())


def is_contract_token(token: str, network: str) -> bool:
    net = TOKENS.get(token, {}).get("networks", {}).get(network) or {}
    return bool(net.get("address")) and not net.get("native")


def contract_tokens(network: str) -> list:
    """Token keys that live on ``network`` as a contract / SPL mint (not the native coin)."""
    return [k for k in TOKENS if is_contract_token(k, network)]

def detect_network_from_address(address: str):
    """Detect network type from wallet address format.
    
    Returns:
        - Single network key (e.g., 'TRON', 'SOLANA', 'LTC') if uniquely identifiable
        - List of possible networks (e.g., ['ETH', 'BSC', 'OPBNB', 'POLYGON']) for EVM addresses
        - None if address format is not recognized
    """
    address = address.strip()
    
    if address.startswith('T') and len(address) == 34:
        return 'TRON'
    
    if address.startswith('L') or address.startswith('M') or address.startswith('ltc1'):
        if len(address) >= 26 and len(address) <= 62:
            return 'LTC'

    if address.startswith('bc1q') or address.startswith('bc1p'):
        if 42 <= len(address) <= 62:
            return 'BTC'
    if address.startswith('1') or address.startswith('3'):
        if 25 <= len(address) <= 34 and re.match(r'^[1-9A-HJ-NP-Za-km-z]+$', address):
            return 'BTC'

    if len(address) >= 32 and len(address) <= 44:
        if re.match(r'^[1-9A-HJ-NP-Za-km-z]+$', address):
            if not address.startswith('0x') and not address.startswith('T'):
                return 'SOLANA'
    
    if re.match(r'^(EQ|UQ|kQ|0Q)[A-Za-z0-9_-]{46}$', address):
        return 'TON'
    if re.match(r'^-?\d:[0-9a-fA-F]{64}$', address):
        return 'TON'

    if address.startswith('0x') and len(address) == 42:
        return ['ETH', 'BSC', 'OPBNB', 'POLYGON']
    
    return None

def is_valid_address(address: str, network: str) -> bool:
    """Validate if address format is correct for the given network."""
    address = address.strip()
    
    if network in ['ETH', 'BSC', 'OPBNB', 'POLYGON']:
        return address.startswith('0x') and len(address) == 42
    elif network == 'TRON':
        return address.startswith('T') and len(address) == 34
    elif network == 'SOLANA':
        return len(address) >= 32 and len(address) <= 44 and re.match(r'^[1-9A-HJ-NP-Za-km-z]+$', address)
    elif network == 'LTC':
        return (address.startswith('L') or address.startswith('M') or address.startswith('ltc1')) and len(address) >= 26
    elif network == 'BTC':
        if address.startswith('bc1q') or address.startswith('bc1p'):
            return 42 <= len(address) <= 62
        return (address.startswith('1') or address.startswith('3')) and 25 <= len(address) <= 34
    elif network == 'TON':
        return (re.match(r'^(EQ|UQ|kQ|0Q)[A-Za-z0-9_-]{46}$', address) is not None or
                re.match(r'^-?\d:[0-9a-fA-F]{64}$', address) is not None)

    return False


EXPLORER_DOMAIN_NETWORK = {
    "etherscan.io": "ETH",
    "opbnb.bscscan.com": "OPBNB",
    "opbnbscan.com": "OPBNB",
    "bscscan.com": "BSC",
    "polygonscan.com": "POLYGON",
    "solscan.io": "SOLANA",
    "tronscan.org": "TRON",
    "blockchair.com": None,  # resolved by path: /bitcoin or /litecoin
    "blockcypher.com": "BTC",
    "blockchain.com": "BTC",
    "mempool.space": "BTC",
    "tonviewer.com": "TON",
    "tonscan.org": "TON",
    "tonscan.com": "TON",
    "dton.io": "TON",
    "tonwhales.com": "TON",
    "explorer.toncoin.org": "TON",
}

TX_PATH_KEYWORDS = {"tx", "transaction", "transactions"}
ADDRESS_PATH_KEYWORDS = {"address", "account", "accounts", "addresses"}


def parse_explorer_link(text: str):
    """Parse a block explorer URL.

    Returns a tuple (kind, network, value) where kind is 'tx' or 'address',
    or None if the text is not a recognised explorer link.
    """
    text = text.strip()
    if "." not in text:
        return None

    url = text if "://" in text else "https://" + text
    try:
        parsed = urlparse(url)
    except Exception:
        return None

    host = (parsed.netloc or "").lower()
    if host.startswith("www."):
        host = host[4:]
    host = host.split(":")[0]

    network = None
    for domain, net in EXPLORER_DOMAIN_NETWORK.items():
        if host == domain or host.endswith("." + domain):
            network = net
            break
    else:
        return None

    # blockchair.com serves multiple chains — resolve from path
    if network is None and host in ("blockchair.com",):
        path_lower = (parsed.path or "").lower()
        if "/bitcoin" in path_lower:
            network = "BTC"
        elif "/litecoin" in path_lower:
            network = "LTC"
        else:
            return None

    if network == "TON":
        tx_value = None
        path = unquote(parsed.path or "")
        m = re.search(r"/(?:tx|transaction|transactions)/(.+?)/?$", path, re.I)
        if m:
            tx_value = m.group(1)
        else:
            query = parse_qs(parsed.query or "")
            if query.get("hash"):
                tx_value = query["hash"][0].replace(" ", "+")
        if tx_value:
            parts = tx_value.split(":")
            return ("tx", network, next((p for p in parts if is_ton_tx_hash(p)), parts[-1]))

    combined = (parsed.path or "") + "/" + (parsed.fragment or "")
    segments = [s for s in re.split(r"[/#?&=]", combined) if s]

    for i, seg in enumerate(segments):
        low = seg.lower()
        if low in TX_PATH_KEYWORDS and i + 1 < len(segments):
            return ("tx", network, segments[i + 1])
        if low in ADDRESS_PATH_KEYWORDS and i + 1 < len(segments):
            return ("address", network, segments[i + 1])

    # Some explorers (e.g. tonviewer.com) put the address directly in the path root
    if network == "TON":
        for seg in segments:
            if re.match(r'^(EQ|UQ|kQ|0Q)[A-Za-z0-9_-]{46}$', seg) or re.match(r'^-?\d:[0-9a-fA-F]{64}$', seg):
                return ("address", network, seg)

    return None


def is_ton_tx_hash(value: str) -> bool:
    """64-char hex or base64/base64url of 32 bytes (the forms TON explorers use)."""
    v = (value or "").strip()
    if re.fullmatch(r"[0-9a-fA-F]{64}", v):
        return True
    if not re.fullmatch(r"[A-Za-z0-9+/_-]{43}=?", v):
        return False
    try:
        return len(base64.urlsafe_b64decode(v.replace("+", "-").replace("/", "_") + "=" * (-len(v) % 4))) == 32
    except Exception:
        return False


def detect_tx_hash(text: str):
    """Detect a raw transaction hash/signature.

    Returns (network_or_list, normalized_hash) or None.
    """
    t = text.strip()

    if re.fullmatch(r"0x[0-9a-fA-F]{64}", t):
        return (["ETH", "BSC", "OPBNB", "POLYGON"], t)
    if re.fullmatch(r"[0-9a-fA-F]{64}", t):
        return (["TRON", "LTC", "BTC", "TON"], t)
    # Base64 TON hash; 43-44 char strings that are pure base58 stay Solana addresses.
    if is_ton_tx_hash(t) and (t.endswith("=") or re.search(r"[+/_\-0OIl]", t)):
        return ("TON", t)
    if re.fullmatch(r"[1-9A-HJ-NP-Za-km-z]{64,90}", t):
        return ("SOLANA", t)
    return None


def lookup_token_by_address(network: str, token_address: str):
    """Find a configured token (symbol + decimals) by its contract address."""
    if not token_address:
        return None
    ta = token_address.lower()
    for symbol, info in TOKENS.items():
        net = info.get("networks", {}).get(network)
        if net and net.get("address") and net["address"].lower() == ta:
            return {"symbol": symbol, "decimals": net.get("decimals", 18)}
    return None


def ist_clock() -> str:
    """Current time in IST for the "Updated" footer on cards, e.g. 09:51 PM IST."""
    return (datetime.now(timezone.utc) + timedelta(hours=5, minutes=30)).strftime("%I:%M %p IST")


def format_ist(ts) -> str:
    """Format a unix timestamp (seconds) as Indian Standard Time."""
    if not ts:
        return "Unknown"
    try:
        dt = datetime.fromtimestamp(int(ts), tz=timezone.utc) + timedelta(hours=5, minutes=30)
        return dt.strftime("%d %b %Y, %I:%M:%S %p") + " IST"
    except Exception:
        return "Unknown"


def tx_explorer_url(network: str, tx_hash: str) -> str:
    """Build the explorer URL for a transaction on a given network."""
    external = SWAP_EXTERNAL_NETWORKS.get(network)
    if external:
        return external["explorer"].format(tx_hash)
    explorer = NETWORKS.get(network, {}).get("explorer", "")
    if network == "TRON":
        return f"{explorer}/#/transaction/{tx_hash}"
    if network in ("LTC", "BTC"):
        return f"{explorer}/transaction/{tx_hash}"
    if network == "TON":
        return f"{explorer}/transaction/{tx_hash}"
    return f"{explorer}/tx/{tx_hash}"


def address_explorer_url(network: str, address: str) -> str:
    """Build the explorer URL for an address on a given network."""
    explorer = NETWORKS.get(network, {}).get("explorer", "")
    if network == "TRON":
        return f"{explorer}/#/address/{address}"
    if network == "LTC":
        return f"{explorer}/address/{address}"
    if network == "TON":
        return f"{explorer}/{address}"
    return f"{explorer}/address/{address}"


COINGECKO_IDS = {
    "ETH": "ethereum",
    "BNB": "binancecoin",
    "MATIC": "polygon-ecosystem-token",
    "POL": "polygon-ecosystem-token",
    "SOL": "solana",
    "TRX": "tron",
    "LTC": "litecoin",
    "BTC": "bitcoin",
    "TON": "the-open-network",
    "GRAM": "the-open-network",
    "USDT": "tether",
    "USDC": "usd-coin",
    "DAI": "dai", "WBTC": "wrapped-bitcoin", "BTCB": "binance-bitcoin", "WETH": "weth",
    "LINK": "chainlink", "UNI": "uniswap", "AAVE": "aave", "SHIB": "shiba-inu", "PEPE": "pepe",
    "DOGE": "dogecoin", "XRP": "ripple", "ADA": "cardano", "CAKE": "pancakeswap-token",
    "FDUSD": "first-digital-usd", "BONK": "bonk", "JUP": "jupiter-exchange-solana", "WIF": "dogwifcoin",
}


class PriceFetcher:
    # Cache for prices with timestamp
    _price_cache = {}
    _change_cache = {}
    _cache_ttl = 300  # 5 minutes cache
    
    # Fallback prices (approximate, updated periodically)
    FALLBACK_PRICES = {
        "ETH": Decimal("3200"),
        "BNB": Decimal("600"),
        "MATIC": Decimal("0.5"),
        "SOL": Decimal("180"),
        "TRX": Decimal("0.12"),
        "LTC": Decimal("100"),
        "BTC": Decimal("95000"),
        "TON": Decimal("5"),
        "GRAM": Decimal("5"),
        "USDT": Decimal("1.0"),
        "USDC": Decimal("1.0"),
    }
    
    @staticmethod
    async def get_price(asset: str) -> Decimal:
        if asset in ["USDT", "USDC"]:
            return Decimal("1.0")
        
        # Check cache first
        import time
        cache_key = asset
        if cache_key in PriceFetcher._price_cache:
            cached_price, cached_time = PriceFetcher._price_cache[cache_key]
            if time.time() - cached_time < PriceFetcher._cache_ttl:
                return cached_price
        
        cg_id = COINGECKO_IDS.get(asset)
        if not cg_id:
            return PriceFetcher.FALLBACK_PRICES.get(asset, Decimal("0"))
        
        try:
            url = f"https://api.coingecko.com/api/v3/simple/price?ids={cg_id}&vs_currencies=usd"
            async with aiohttp.ClientSession() as session:
                async with session.get(url, timeout=10) as resp:
                    if resp.status == 200:
                        data = await resp.json()
                        price = data.get(cg_id, {}).get("usd", 0)
                        if price > 0:
                            price_decimal = Decimal(str(price))
                            # Cache the price
                            PriceFetcher._price_cache[cache_key] = (price_decimal, time.time())
                            return price_decimal
        except Exception as e:
            logger.warning(f"CoinGecko API error for {asset}: {e}")
        
        # Return fallback price if API fails
        return PriceFetcher.FALLBACK_PRICES.get(asset, Decimal("0"))

    @staticmethod
    async def get_prices(assets) -> dict:
        """USD prices for several assets with one CoinGecko request (cached)."""
        now = time.time()
        prices, missing = {}, []
        for asset in set(assets):
            cached = PriceFetcher._price_cache.get(asset)
            if asset in ("USDT", "USDC"):
                prices[asset] = Decimal("1.0")
            elif cached and now - cached[1] < PriceFetcher._cache_ttl:
                prices[asset] = cached[0]
            elif COINGECKO_IDS.get(asset):
                missing.append(asset)
            else:
                prices[asset] = PriceFetcher.FALLBACK_PRICES.get(asset, Decimal("0"))
        if missing:
            ids = ",".join(COINGECKO_IDS[a] for a in missing)
            data = {}
            try:
                async with aiohttp.ClientSession() as session:
                    async with session.get(
                        "https://api.coingecko.com/api/v3/simple/price",
                        params={"ids": ids, "vs_currencies": "usd", "include_24hr_change": "true"},
                        timeout=aiohttp.ClientTimeout(total=6)
                    ) as resp:
                        if resp.status == 200:
                            data = await resp.json()
            except Exception as e:
                logger.warning(f"CoinGecko batch price error: {e}")
            for asset in missing:
                price = data.get(COINGECKO_IDS[asset], {}).get("usd") or 0
                change = data.get(COINGECKO_IDS[asset], {}).get("usd_24h_change")
                if change is not None:
                    PriceFetcher._change_cache[asset] = (float(change), now)
                if price > 0:
                    prices[asset] = Decimal(str(price))
                    PriceFetcher._price_cache[asset] = (prices[asset], now)
                else:
                    prices[asset] = PriceFetcher.FALLBACK_PRICES.get(asset, Decimal("0"))
        return prices

    @staticmethod
    def last_prices(assets) -> dict:
        """Last fetched USD prices at any age, else the fallback table (never hits the network)."""
        out = {}
        for asset in set(assets):
            cached = PriceFetcher._price_cache.get(asset)
            out[asset] = (Decimal("1.0") if asset in ("USDT", "USDC")
                          else cached[0] if cached else PriceFetcher.FALLBACK_PRICES.get(asset, Decimal("0")))
        return out

    @staticmethod
    def change_24h(asset: str):
        """Last fetched 24h price change in percent (None for stablecoins or unknown)."""
        cached = PriceFetcher._change_cache.get(asset)
        return cached[0] if cached and time.time() - cached[1] < 3600 else None

    @staticmethod
    async def get_conversion_rate(from_asset: str, to_asset: str) -> Decimal:
        if from_asset == to_asset:
            return Decimal("1.0")
        if from_asset in ["USDT", "USDC"] and to_asset in ["USDT", "USDC"]:
            return Decimal("1.0")
        from_price = await PriceFetcher.get_price(from_asset)
        to_price = await PriceFetcher.get_price(to_asset)
        if to_price == 0:
            return Decimal("0")
        return from_price / to_price

    @staticmethod
    async def calculate_conversion(from_asset: str, to_asset: str,
                                   amount: Decimal) -> tuple:
        rate = await PriceFetcher.get_conversion_rate(from_asset, to_asset)
        if rate == 0:
            return Decimal("0"), "0"
        to_amount = amount * rate
        to_amount = to_amount.quantize(Decimal("0.000001"))
        return to_amount, str(rate)


CURRENCIES = {"USD": "$", "INR": "\u20b9", "EUR": "\u20ac"}
_FX_FALLBACK = {"USD": Decimal("1"), "INR": Decimal("84"), "EUR": Decimal("0.92")}
_FX_CACHE = {}


async def fx_rate(code: str) -> Decimal:
    """How many units of `code` one US dollar buys (live via USDT, cached 30 min)."""
    if code not in CURRENCIES or code == "USD":
        return Decimal("1")
    hit = _FX_CACHE.get(code)
    if hit and time.time() - hit[1] < 1800:
        return hit[0]
    try:
        async with aiohttp.ClientSession() as session:
            async with session.get(
                "https://api.coingecko.com/api/v3/simple/price",
                params={"ids": "tether", "vs_currencies": "inr,eur"}, timeout=aiohttp.ClientTimeout(total=6)
            ) as resp:
                data = await resp.json() if resp.status == 200 else {}
        for c in ("INR", "EUR"):
            v = (data.get("tether") or {}).get(c.lower())
            if v:
                _FX_CACHE[c] = (Decimal(str(v)), time.time())
    except Exception as e:
        logger.warning(f"FX rate lookup failed: {e}")
    hit = _FX_CACHE.get(code)
    return hit[0] if hit else _FX_FALLBACK[code]


def last_fx_rate(code: str) -> Decimal:
    if code not in CURRENCIES or code == "USD":
        return Decimal("1")
    hit = _FX_CACHE.get(code)
    return hit[0] if hit else _FX_FALLBACK[code]


async def user_money(user_id) -> tuple:
    """(code, symbol, rate from USD) for the user's display currency."""
    code = db.get_currency(user_id) if user_id else "USD"
    return code, CURRENCIES[code], await fx_rate(code)


CHART_RANGES = {"1d": (1, 120), "7d": (7, 600), "30d": (30, 1800), "365d": (365, 3600)}
_CHART_CACHE: dict = {}
_CHART_INFLIGHT: dict = {}


_MARKET_CACHE: dict = {}
_MARKET_LOCK = asyncio.Lock()


async def market_list() -> list:
    """Top 100 coins by market cap from CoinGecko (USD), with a 7-day sparkline; cached 90 s, stale on errors."""
    hit = _MARKET_CACHE.get("top")
    if hit and time.time() - hit[1] < 90:
        return hit[0]
    async with _MARKET_LOCK:
        hit = _MARKET_CACHE.get("top")
        if hit and time.time() - hit[1] < 90:
            return hit[0]
        try:
            async with aiohttp.ClientSession() as session:
                async with session.get("https://api.coingecko.com/api/v3/coins/markets",
                                       params={"vs_currency": "usd", "order": "market_cap_desc", "per_page": "100",
                                               "page": "1", "sparkline": "true", "price_change_percentage": "24h"},
                                       timeout=aiohttp.ClientTimeout(total=10)) as resp:
                    if resp.status != 200:
                        raise RuntimeError(f"CoinGecko markets HTTP {resp.status}")
                    data = await resp.json()
            out = []
            for c in data:
                if not c.get("id") or not c.get("current_price"):
                    continue
                sp = [v for v in ((c.get("sparkline_in_7d") or {}).get("price") or []) if v]
                sp = sp[::max(1, len(sp) // 42)]
                sym, name = (c.get("symbol") or "").upper(), c.get("name") or ""
                if c["id"] == "the-open-network":
                    sym, name = "GRAM", "GRAM (prev. TON)"
                out.append({"id": c["id"], "symbol": sym, "name": name, "image": c.get("image") or "",
                            "rank": c.get("market_cap_rank"), "price": c["current_price"],
                            "change_24h": c.get("price_change_percentage_24h"),
                            "market_cap": c.get("market_cap"), "volume": c.get("total_volume"),
                            "high_24h": c.get("high_24h"), "low_24h": c.get("low_24h"), "ath": c.get("ath"),
                            "ath_change": c.get("ath_change_percentage"),
                            "circulating": c.get("circulating_supply"), "max_supply": c.get("max_supply"),
                            "spark": [round(v, 10) for v in sp]})
            if out:
                _MARKET_CACHE["top"] = (out, time.time())
            return out or (hit[0] if hit else [])
        except Exception as e:
            logger.warning(f"Market list: {e}")
            return hit[0] if hit else []


async def market_chart(asset: str, rng: str, cg_id: str = None) -> list:
    """[[ms, usd], ...] for an asset (or CoinGecko id) over a range, cached; stale data if the API fails."""
    asset = "TON" if str(asset).upper() in ("GRAM", "TONCOIN") else str(asset).upper()
    cg_id = cg_id if cg_id and re.fullmatch(r"[a-z0-9-]{1,80}", cg_id) else COINGECKO_IDS.get(asset)
    if not cg_id or rng not in CHART_RANGES:
        return []
    days, ttl = CHART_RANGES[rng]
    key = (cg_id, days)
    hit = _CHART_CACHE.get(key)
    if hit and time.time() - hit[1] < ttl:
        return hit[0]
    if key not in _CHART_INFLIGHT:
        async def fetch():
            async with aiohttp.ClientSession() as session:
                async with session.get(f"https://api.coingecko.com/api/v3/coins/{cg_id}/market_chart",
                                       params={"vs_currency": "usd", "days": str(days)},
                                       timeout=aiohttp.ClientTimeout(total=8)) as resp:
                    if resp.status != 200:
                        raise RuntimeError(f"CoinGecko chart HTTP {resp.status}")
                    pts = [(int(t), float(v)) for t, v in (await resp.json()).get("prices", []) if v]
            step = max(1, -(-len(pts) // 160))
            pts = pts[::step] + ([pts[-1]] if pts and (len(pts) - 1) % step else [])
            _CHART_CACHE[key] = (pts, time.time())
            return pts
        _CHART_INFLIGHT[key] = asyncio.ensure_future(fetch())
    task = _CHART_INFLIGHT[key]
    try:
        return await asyncio.shield(task)
    except Exception as e:
        logger.warning(f"Market chart {asset} {rng}: {e}")
        return hit[0] if hit else []
    finally:
        if task.done():
            _CHART_INFLIGHT.pop(key, None)


def fmt_money(value, symbol: str = "$") -> str:
    return f"{symbol}{Decimal(str(value)):,.2f}"


class WalletDatabase:
    def __init__(self, db_path: str = None):
        if db_path is None:
            db_path = os.path.join(os.path.dirname(os.path.abspath(__file__)), "wallets.db")
        self.db_path = db_path
        self.init_db()

    def init_db(self):
        conn = sqlite3.connect(self.db_path)
        try:
            conn.execute("PRAGMA journal_mode=WAL")
        except sqlite3.Error as e:
            logger.warning(f"WAL mode unavailable: {e}")
        cursor = conn.cursor()
        cursor.execute("""
            CREATE TABLE IF NOT EXISTS wallets (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                user_id INTEGER NOT NULL,
                network TEXT NOT NULL,
                address TEXT NOT NULL,
                encrypted_private_key TEXT NOT NULL,
                interface_id INTEGER NOT NULL DEFAULT 1,
                created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                UNIQUE(user_id, network, interface_id)
            )
        """)
        cursor.execute("""
            CREATE TABLE IF NOT EXISTS user_settings (
                user_id INTEGER PRIMARY KEY,
                current_interface INTEGER NOT NULL DEFAULT 1,
                notifications_enabled INTEGER NOT NULL DEFAULT 1,
                updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
            )
        """)
        cursor.execute("PRAGMA table_info(wallets)")
        columns = [col[1] for col in cursor.fetchall()]
        if "interface_id" not in columns:
            cursor.execute("ALTER TABLE wallets ADD COLUMN interface_id INTEGER NOT NULL DEFAULT 1")
        cursor.execute("PRAGMA table_info(user_settings)")
        user_columns = [col[1] for col in cursor.fetchall()]
        if "notifications_enabled" not in user_columns:
            cursor.execute("ALTER TABLE user_settings ADD COLUMN notifications_enabled INTEGER NOT NULL DEFAULT 1")
        if "currency" not in user_columns:
            cursor.execute("ALTER TABLE user_settings ADD COLUMN currency TEXT NOT NULL DEFAULT 'USD'")
        cursor.execute(
            "CREATE TABLE IF NOT EXISTS address_book (id INTEGER PRIMARY KEY AUTOINCREMENT, "
            "user_id INTEGER NOT NULL, network TEXT NOT NULL, address TEXT NOT NULL, label TEXT NOT NULL, "
            "created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP, UNIQUE(user_id, network, address))"
        )
        cursor.execute(
            "CREATE TABLE IF NOT EXISTS user_pins (user_id INTEGER PRIMARY KEY, pin_hash TEXT NOT NULL, "
            "salt TEXT NOT NULL, failed INTEGER NOT NULL DEFAULT 0, locked_until REAL NOT NULL DEFAULT 0, "
            "backup_verified INTEGER NOT NULL DEFAULT 0, updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP)"
        )
        cursor.execute(
            "CREATE TABLE IF NOT EXISTS business_links (user_id INTEGER PRIMARY KEY, conn_id TEXT NOT NULL, "
            "enabled INTEGER NOT NULL DEFAULT 0, can_view INTEGER NOT NULL DEFAULT 0, "
            "can_transfer INTEGER NOT NULL DEFAULT 0, can_convert INTEGER NOT NULL DEFAULT 0, "
            "updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP)"
        )
        cursor.execute(
            "CREATE TABLE IF NOT EXISTS bio_creds (user_id INTEGER NOT NULL, cred_id TEXT NOT NULL, "
            "kind TEXT NOT NULL, secret TEXT NOT NULL, alg INTEGER NOT NULL DEFAULT 0, "
            "sign_count INTEGER NOT NULL DEFAULT 0, created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP, "
            "PRIMARY KEY (user_id, cred_id))"
        )
        cursor.execute(
            "CREATE TABLE IF NOT EXISTS phrase_messages (user_id INTEGER NOT NULL, message_id INTEGER NOT NULL, "
            "PRIMARY KEY (user_id, message_id))"
        )
        cursor.execute(
            "CREATE TABLE IF NOT EXISTS user_tokens (user_id INTEGER NOT NULL, network TEXT NOT NULL, "
            "token_key TEXT NOT NULL, contract TEXT NOT NULL DEFAULT '', symbol TEXT NOT NULL DEFAULT '', "
            "name TEXT NOT NULL DEFAULT '', decimals INTEGER NOT NULL DEFAULT 0, logo TEXT NOT NULL DEFAULT '', "
            "hidden INTEGER NOT NULL DEFAULT 0, added_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP, "
            "PRIMARY KEY (user_id, network, token_key))"
        )
        cursor.execute("""
            CREATE TABLE IF NOT EXISTS transactions (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                user_id INTEGER NOT NULL,
                network TEXT NOT NULL,
                tx_type TEXT NOT NULL,
                amount TEXT NOT NULL,
                tx_hash TEXT,
                destination TEXT,
                token_address TEXT,
                status TEXT DEFAULT 'pending',
                created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
            )
        """)
        cursor.execute("""
            CREATE TABLE IF NOT EXISTS internal_balances (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                user_id INTEGER NOT NULL,
                asset TEXT NOT NULL,
                balance TEXT NOT NULL DEFAULT '0',
                updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                UNIQUE(user_id, asset)
            )
        """)
        cursor.execute("""
            CREATE TABLE IF NOT EXISTS ledger (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                user_id INTEGER NOT NULL,
                asset TEXT NOT NULL,
                tx_type TEXT NOT NULL,
                amount TEXT NOT NULL,
                network TEXT,
                tx_hash TEXT,
                from_asset TEXT,
                to_asset TEXT,
                rate TEXT,
                status TEXT DEFAULT 'completed',
                created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
            )
        """)
        cursor.execute("""
            CREATE TABLE IF NOT EXISTS master_wallets (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                network TEXT NOT NULL UNIQUE,
                address TEXT NOT NULL,
                encrypted_private_key TEXT NOT NULL,
                created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
            )
        """)
        cursor.execute("""
            CREATE TABLE IF NOT EXISTS authorized_users (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                user_id INTEGER UNIQUE,
                username TEXT UNIQUE,
                added_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
            )
        """)
        cursor.execute("""
            CREATE TABLE IF NOT EXISTS bot_chats (
                chat_id INTEGER PRIMARY KEY,
                title TEXT,
                chat_type TEXT,
                updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
            )
        """)
        cursor.execute("""
            CREATE TABLE IF NOT EXISTS swaps (
                shift_id TEXT PRIMARY KEY,
                user_id INTEGER NOT NULL,
                from_asset TEXT NOT NULL,
                from_network TEXT NOT NULL,
                to_asset TEXT NOT NULL,
                to_network TEXT NOT NULL,
                amount TEXT NOT NULL,
                deposit_address TEXT,
                deposit_tx_hash TEXT,
                status TEXT DEFAULT 'waiting',
                created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
            )
        """)
        self._link_evm_wallets(cursor)
        conn.commit()
        conn.close()

    EVM_PRIORITY = ("BSC", "ETH", "POLYGON", "OPBNB")

    @staticmethod
    def _link_evm_wallets(cursor, user_id: int = None):
        """One EVM key per user: give every EVM network the user is missing the
        address of their existing EVM wallet (BSC first, then ETH, Polygon, opBNB)."""
        evm = [n for n, i in NETWORKS.items() if i.get("type") == "evm"]
        sources = [n for n in WalletDatabase.EVM_PRIORITY if n in evm] + [n for n in evm if n not in WalletDatabase.EVM_PRIORITY]
        for target in evm:
            for source in sources:
                if source == target:
                    continue
                cursor.execute(
                    "INSERT OR IGNORE INTO wallets "
                    "(user_id, network, address, encrypted_private_key, interface_id) "
                    "SELECT user_id, ?, address, encrypted_private_key, interface_id "
                    "FROM wallets w WHERE w.network = ? AND (? IS NULL OR w.user_id = ?) "
                    "AND NOT EXISTS (SELECT 1 FROM wallets o "
                    "WHERE o.user_id = w.user_id AND o.network = ?)",
                    (target, source, user_id, user_id, target)
                )

    def get_evm_wallet(self, user_id: int) -> Optional[dict]:
        """The user's EVM wallet (any EVM network, BSC preferred), or None."""
        for network in self.EVM_PRIORITY + tuple(n for n, i in NETWORKS.items() if i.get("type") == "evm"):
            wallet = self.get_wallet(user_id, network)
            if wallet:
                return wallet
        return None

    def save_swap(self, shift_id: str, user_id: int, from_asset: str,
                  from_network: str, to_asset: str, to_network: str,
                  amount: str, deposit_address: str, deposit_tx_hash: str):
        conn = sqlite3.connect(self.db_path)
        cursor = conn.cursor()
        cursor.execute(
            "INSERT OR REPLACE INTO swaps (shift_id, user_id, from_asset, "
            "from_network, to_asset, to_network, amount, deposit_address, "
            "deposit_tx_hash) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (shift_id, user_id, from_asset, from_network, to_asset,
             to_network, amount, deposit_address, deposit_tx_hash)
        )
        conn.commit()
        conn.close()

    def get_swap(self, shift_id: str) -> Optional[dict]:
        conn = sqlite3.connect(self.db_path)
        cursor = conn.cursor()
        cursor.execute(
            "SELECT shift_id, user_id, from_asset, from_network, to_asset, "
            "to_network, amount, deposit_address, deposit_tx_hash, status "
            "FROM swaps WHERE shift_id = ?",
            (shift_id,)
        )
        row = cursor.fetchone()
        conn.close()
        if not row:
            return None
        keys = ["shift_id", "user_id", "from_asset", "from_network",
                "to_asset", "to_network", "amount", "deposit_address",
                "deposit_tx_hash", "status"]
        return dict(zip(keys, row))

    def update_swap_status(self, shift_id: str, status: str):
        conn = sqlite3.connect(self.db_path)
        cursor = conn.cursor()
        cursor.execute(
            "UPDATE swaps SET status = ? WHERE shift_id = ?",
            (status, shift_id)
        )
        conn.commit()
        conn.close()

    def _pair_usage_table(self, cursor):
        cursor.execute(
            "CREATE TABLE IF NOT EXISTS pair_usage ("
            "user_id INTEGER NOT NULL, action TEXT NOT NULL, token TEXT NOT NULL, "
            "network TEXT NOT NULL, uses INTEGER NOT NULL DEFAULT 0, "
            "last_used TIMESTAMP DEFAULT CURRENT_TIMESTAMP, "
            "PRIMARY KEY (user_id, action, token, network))"
        )

    def record_pair_use(self, user_id: int, action: str, token: str, network: str):
        conn = sqlite3.connect(self.db_path)
        cursor = conn.cursor()
        self._pair_usage_table(cursor)
        cursor.execute(
            "INSERT INTO pair_usage (user_id, action, token, network, uses) VALUES (?, ?, ?, ?, 1) "
            "ON CONFLICT(user_id, action, token, network) "
            "DO UPDATE SET uses = uses + 1, last_used = CURRENT_TIMESTAMP",
            (user_id, action, token, network)
        )
        conn.commit()
        conn.close()

    def get_top_pairs(self, user_id: int, action: str, token: str = None, limit: int = 4) -> list:
        conn = sqlite3.connect(self.db_path)
        cursor = conn.cursor()
        self._pair_usage_table(cursor)
        query = "SELECT token, network FROM pair_usage WHERE user_id = ? AND action = ?"
        args = [user_id, action]
        if token:
            query += " AND token = ?"
            args.append(token)
        query += " ORDER BY uses DESC, last_used DESC LIMIT ?"
        args.append(limit)
        cursor.execute(query, args)
        rows = [tuple(r) for r in cursor.fetchall()]
        if len(rows) < limit:
            # Fill in from past deposits/withdrawals recorded in the ledger
            query = (
                "SELECT asset, network FROM ledger WHERE user_id = ? AND tx_type = ? "
                "AND network IS NOT NULL AND network != 'ALL'"
            )
            args = [user_id, {"dep": "deposit", "wd": "withdraw"}.get(action, action)]
            if token:
                query += " AND asset = ?"
                args.append(token)
            query += " GROUP BY asset, network ORDER BY COUNT(*) DESC, MAX(id) DESC"
            try:
                cursor.execute(query, args)
                history = cursor.fetchall()
            except sqlite3.OperationalError:
                history = []
            for row in history:
                if len(rows) >= limit:
                    break
                if tuple(row) not in rows:
                    rows.append(tuple(row))
        conn.close()
        return rows

    def get_wallet(self, user_id: int, network: str) -> Optional[dict]:
        conn = sqlite3.connect(self.db_path)
        cursor = conn.cursor()
        cursor.execute(
            "SELECT address, encrypted_private_key FROM wallets "
            "WHERE user_id = ? AND network = ?",
            (user_id, network)
        )
        row = cursor.fetchone()
        conn.close()
        if row:
            return {"network": network, "address": row[0], "encrypted_private_key": row[1]}
        return None

    def save_wallet(
        self,
        user_id: int,
        network: str,
        address: str,
        encrypted_private_key: str
    ):
        is_evm = NETWORKS.get(network, {}).get("type") == "evm"
        old = self.get_wallet(user_id, network) if is_evm else None
        conn = sqlite3.connect(self.db_path)
        cursor = conn.cursor()
        self._retire_replaced(cursor, user_id, network, address, is_evm)
        cursor.execute(
            "INSERT OR REPLACE INTO wallets "
            "(user_id, network, address, encrypted_private_key) "
            "VALUES (?, ?, ?, ?)",
            (user_id, network, address, encrypted_private_key)
        )
        if is_evm:
            if old and old["address"].lower() != address.lower():
                # Replacing the shared EVM address: move the linked networks along with it.
                evm = [n for n, i in NETWORKS.items() if i.get("type") == "evm"]
                cursor.execute(
                    "UPDATE wallets SET address = ?, encrypted_private_key = ? "
                    f"WHERE user_id = ? AND LOWER(address) = LOWER(?) AND network IN ({','.join('?' for _ in evm)})",
                    (address, encrypted_private_key, user_id, old["address"], *evm)
                )
            self._link_evm_wallets(cursor, user_id)
        conn.commit()
        conn.close()

    def move_user(self, old_id: int, new_id: int):
        """Hand every row of `old_id` to `new_id` (which has no wallets). The old account's
        phrase and PIN replace any the new one had; other clashing rows keep the new one's."""
        conn = sqlite3.connect(self.db_path)
        cur = conn.cursor()
        skip = {"web_accounts", "web_sessions", "web_codes", "bot_chats", "retired_wallets"}
        tables = [r[0] for r in cur.execute("SELECT name FROM sqlite_master WHERE type='table'")]
        for t in ("user_phrases", "user_pins"):
            if t in tables:
                cur.execute(f"DELETE FROM {t} WHERE user_id = ?", (new_id,))
        for t in tables:
            if t in skip or not any(c[1] == "user_id" for c in cur.execute(f"PRAGMA table_info({t})")):
                continue
            cur.execute(f"UPDATE OR IGNORE {t} SET user_id = ? WHERE user_id = ?", (new_id, old_id))
            cur.execute(f"DELETE FROM {t} WHERE user_id = ?", (old_id,))
        conn.commit()
        conn.close()

    def drop_user_wallets(self, user_id: int):
        """Remove an (empty) account's wallets, keeping their keys in retired_wallets."""
        conn = sqlite3.connect(self.db_path)
        cur = conn.cursor()
        self._retired_table(cur)
        cur.execute("INSERT INTO retired_wallets (user_id, network, address, encrypted_private_key) "
                    "SELECT user_id, network, address, encrypted_private_key FROM wallets WHERE user_id = ?",
                    (user_id,))
        for t in ("wallets", "user_phrases", "user_pins", "user_settings", "address_book"):
            try:
                cur.execute(f"DELETE FROM {t} WHERE user_id = ?", (user_id,))
            except sqlite3.OperationalError:
                pass
        conn.commit()
        conn.close()

    def get_all_wallets(self, user_id: int) -> list:
        conn = sqlite3.connect(self.db_path)
        cursor = conn.cursor()
        cursor.execute(
            "SELECT network, address FROM wallets WHERE user_id = ?",
            (user_id,)
        )
        rows = cursor.fetchall()
        conn.close()
        return [{"network": row[0], "address": row[1]} for row in rows]

    @staticmethod
    def _retired_table(cursor):
        cursor.execute(
            "CREATE TABLE IF NOT EXISTS retired_wallets ("
            "id INTEGER PRIMARY KEY AUTOINCREMENT, user_id INTEGER NOT NULL, "
            "network TEXT NOT NULL, address TEXT NOT NULL, encrypted_private_key TEXT NOT NULL, "
            "retired_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP)"
        )

    def _retire_replaced(self, cursor, user_id: int, network: str, address: str, is_evm: bool):
        """Keep the key of a wallet that is being replaced, so funds sent to the old
        address later can still be recovered (scripts/recover_wallet.py)."""
        cursor.execute("SELECT network, address, encrypted_private_key FROM wallets "
                       "WHERE user_id = ? AND network = ?", (user_id, network))
        rows = cursor.fetchall()
        if is_evm and rows:
            evm = [n for n, i in NETWORKS.items() if i.get("type") == "evm"]
            cursor.execute(
                "SELECT network, address, encrypted_private_key FROM wallets WHERE user_id = ? "
                f"AND LOWER(address) = LOWER(?) AND network IN ({','.join('?' for _ in evm)})",
                (user_id, rows[0][1], *evm))
            rows = cursor.fetchall()
        rows = [r for r in rows if r[1].lower() != address.lower()]
        if rows:
            self._retired_table(cursor)
            cursor.executemany(
                "INSERT INTO retired_wallets (user_id, network, address, encrypted_private_key) "
                "VALUES (?, ?, ?, ?)", [(user_id, *r) for r in rows])

    def old_account_keys(self, user_id: int) -> list:
        """Every key an account ever had: current wallets plus retired ones.
        [(network, address, encrypted_private_key)]"""
        conn = sqlite3.connect(self.db_path)
        cursor = conn.cursor()
        self._retired_table(cursor)
        cursor.execute("SELECT network, address, encrypted_private_key FROM wallets WHERE user_id = ?", (user_id,))
        rows = cursor.fetchall()
        cursor.execute("SELECT network, address, encrypted_private_key FROM retired_wallets "
                       "WHERE user_id = ? ORDER BY id DESC", (user_id,))
        rows += cursor.fetchall()
        conn.close()
        return rows

    def delete_all_wallets(self, user_id: int) -> int:
        conn = sqlite3.connect(self.db_path)
        cursor = conn.cursor()
        cursor.execute("DELETE FROM wallets WHERE user_id = ?", (user_id,))
        count = cursor.rowcount
        self._phrase_table(cursor)
        cursor.execute("DELETE FROM user_phrases WHERE user_id = ?", (user_id,))
        conn.commit()
        conn.close()
        return count

    @staticmethod
    def _phrase_table(cursor):
        cursor.execute(
            "CREATE TABLE IF NOT EXISTS user_phrases (user_id INTEGER PRIMARY KEY, "
            "encrypted_phrase TEXT NOT NULL, created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP)"
        )

    def get_phrase(self, user_id: int) -> Optional[str]:
        conn = sqlite3.connect(self.db_path)
        cursor = conn.cursor()
        self._phrase_table(cursor)
        cursor.execute("SELECT encrypted_phrase FROM user_phrases WHERE user_id = ?", (user_id,))
        row = cursor.fetchone()
        conn.commit()
        conn.close()
        if not row:
            return None
        try:
            return CryptoUtils.decrypt_private_key(row[0])
        except Exception as e:
            logger.error(f"Could not decrypt recovery phrase of user {user_id}: {e}")
            return None

    def _pending_conn(self):
        conn = sqlite3.connect(self.db_path)
        conn.execute("CREATE TABLE IF NOT EXISTS pending_phrases (user_id INTEGER PRIMARY KEY, "
                     "encrypted_phrase TEXT NOT NULL, created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP)")
        return conn

    def get_pending_phrase(self, user_id: int) -> Optional[str]:
        conn = self._pending_conn()
        row = conn.execute("SELECT encrypted_phrase FROM pending_phrases WHERE user_id = ?", (user_id,)).fetchone()
        conn.commit()
        conn.close()
        try:
            return CryptoUtils.decrypt_private_key(row[0]) if row else None
        except Exception as e:
            logger.error(f"Could not decrypt pending phrase of user {user_id}: {e}")
            return None

    def set_pending_phrase(self, user_id: int, phrase: str):
        conn = self._pending_conn()
        conn.execute("INSERT OR REPLACE INTO pending_phrases (user_id, encrypted_phrase) VALUES (?, ?)",
                     (user_id, CryptoUtils.encrypt_private_key(phrase)))
        conn.commit()
        conn.close()

    def delete_pending_phrase(self, user_id: int):
        conn = self._pending_conn()
        conn.execute("DELETE FROM pending_phrases WHERE user_id = ?", (user_id,))
        conn.commit()
        conn.close()

    def phrase_user_ids(self) -> set:
        conn = sqlite3.connect(self.db_path)
        cursor = conn.cursor()
        self._phrase_table(cursor)
        cursor.execute("SELECT user_id FROM user_phrases")
        ids = {r[0] for r in cursor.fetchall()}
        conn.commit()
        conn.close()
        return ids

    def apply_phrase(self, user_id: int, phrase: str, wallets: dict) -> list:
        """Make the phrase's wallets ({network: (address, key)}) the user's wallets.
        Replaced keys go to retired_wallets. Another account holding the same
        wallets loses them (the phrase moved). Returns those accounts' ids."""
        addrs = sorted({a.lower() for a, _ in wallets.values()})
        marks = ",".join("?" for _ in addrs)
        conn = sqlite3.connect(self.db_path)
        cursor = conn.cursor()
        self._phrase_table(cursor)
        cursor.execute(
            f"SELECT DISTINCT user_id FROM wallets WHERE user_id != ? AND LOWER(address) IN ({marks})",
            (user_id, *addrs))
        others = [r[0] for r in cursor.fetchall()]
        if 0 in others:
            conn.close()
            raise ValueError("That recovery phrase can't be imported.")
        for other in others:
            cursor.execute(f"DELETE FROM wallets WHERE user_id = ? AND LOWER(address) IN ({marks})", (other, *addrs))
            cursor.execute("DELETE FROM user_phrases WHERE user_id = ?", (other,))
        conn.commit()
        conn.close()
        for network, (address, key) in wallets.items():
            self.save_wallet(user_id, network, address, CryptoUtils.encrypt_private_key(key))
        conn = sqlite3.connect(self.db_path)
        cursor = conn.cursor()
        cursor.execute(
            "INSERT OR REPLACE INTO user_phrases (user_id, encrypted_phrase) VALUES (?, ?)",
            (user_id, CryptoUtils.encrypt_private_key(phrase)))
        conn.commit()
        conn.close()
        return others

    def get_all_wallets_with_users(self) -> list:
        conn = sqlite3.connect(self.db_path)
        cursor = conn.cursor()
        cursor.execute(
            "SELECT user_id, network, address FROM wallets"
        )
        rows = cursor.fetchall()
        conn.close()
        return [{"user_id": row[0], "network": row[1], "address": row[2]} for row in rows]

    def get_user_notification_setting(self, user_id: int) -> bool:
        conn = sqlite3.connect(self.db_path)
        cursor = conn.cursor()
        cursor.execute(
            "INSERT OR IGNORE INTO user_settings (user_id, notifications_enabled) VALUES (?, 1)",
            (user_id,)
        )
        cursor.execute(
            "SELECT notifications_enabled FROM user_settings WHERE user_id = ?",
            (user_id,)
        )
        row = cursor.fetchone()
        conn.commit()
        conn.close()
        return bool(row[0]) if row else True

    def set_user_notification_setting(self, user_id: int, enabled: bool):
        conn = sqlite3.connect(self.db_path)
        cursor = conn.cursor()
        cursor.execute("INSERT OR IGNORE INTO user_settings (user_id) VALUES (?)", (user_id,))
        cursor.execute(
            "UPDATE user_settings SET notifications_enabled = ?, updated_at = CURRENT_TIMESTAMP WHERE user_id = ?",
            (1 if enabled else 0, user_id)
        )
        conn.commit()
        conn.close()

    def get_currency(self, user_id: int) -> str:
        conn = sqlite3.connect(self.db_path)
        try:
            row = conn.execute("SELECT currency FROM user_settings WHERE user_id = ?", (user_id,)).fetchone()
        finally:
            conn.close()
        return row[0] if row and row[0] in CURRENCIES else "USD"

    def _profile_table(self, conn):
        conn.execute("CREATE TABLE IF NOT EXISTS user_profiles (user_id INTEGER PRIMARY KEY, "
                     "username TEXT UNIQUE COLLATE NOCASE, updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP)")

    def get_username(self, user_id: int):
        conn = sqlite3.connect(self.db_path)
        try:
            self._profile_table(conn)
            row = conn.execute("SELECT username FROM user_profiles WHERE user_id = ?", (user_id,)).fetchone()
        finally:
            conn.close()
        return row[0] if row else None

    def set_username(self, user_id: int, username: str) -> bool:
        """False if another account already uses it."""
        conn = sqlite3.connect(self.db_path)
        try:
            self._profile_table(conn)
            row = conn.execute("SELECT user_id FROM user_profiles WHERE username = ? COLLATE NOCASE", (username,)).fetchone()
            if row and row[0] != user_id:
                return False
            conn.execute("INSERT INTO user_profiles (user_id, username) VALUES (?, ?) ON CONFLICT(user_id) DO UPDATE "
                         "SET username = excluded.username, updated_at = CURRENT_TIMESTAMP", (user_id, username))
            conn.commit()
            return True
        except sqlite3.IntegrityError:
            return False
        finally:
            conn.close()

    def set_currency(self, user_id: int, code: str):
        conn = sqlite3.connect(self.db_path)
        conn.execute("INSERT OR IGNORE INTO user_settings (user_id) VALUES (?)", (user_id,))
        conn.execute("UPDATE user_settings SET currency = ?, updated_at = CURRENT_TIMESTAMP WHERE user_id = ?",
                     (code, user_id))
        conn.commit()
        conn.close()

    def get_pin(self, user_id: int):
        if user_id == 0:
            user_id = ALLOWED_USER_ID
        conn = sqlite3.connect(self.db_path)
        try:
            row = conn.execute("SELECT pin_hash, salt, failed, locked_until, backup_verified FROM user_pins "
                               "WHERE user_id = ?", (user_id,)).fetchone()
        finally:
            conn.close()
        return {"hash": row[0], "salt": row[1], "failed": row[2], "locked_until": row[3],
                "backup_verified": row[4]} if row else None

    def set_pin(self, user_id: int, pin_hash: str, salt: str):
        conn = sqlite3.connect(self.db_path)
        conn.execute(
            "INSERT INTO user_pins (user_id, pin_hash, salt) VALUES (?, ?, ?) ON CONFLICT(user_id) DO UPDATE SET "
            "pin_hash = excluded.pin_hash, salt = excluded.salt, failed = 0, locked_until = 0, "
            "updated_at = CURRENT_TIMESTAMP", (user_id, pin_hash, salt))
        conn.commit()
        conn.close()

    def pin_failed(self, user_id: int, failed: int, locked_until: float):
        conn = sqlite3.connect(self.db_path)
        conn.execute("UPDATE user_pins SET failed = ?, locked_until = ? WHERE user_id = ?",
                     (failed, locked_until, user_id))
        conn.commit()
        conn.close()

    def set_business(self, user_id: int, conn_id: str, enabled: bool, can_view: bool, can_transfer: bool,
                     can_convert: bool):
        conn = sqlite3.connect(self.db_path)
        conn.execute("INSERT OR REPLACE INTO business_links (user_id, conn_id, enabled, can_view, can_transfer, "
                     "can_convert) VALUES (?, ?, ?, ?, ?, ?)",
                     (user_id, conn_id, int(enabled), int(can_view), int(can_transfer), int(can_convert)))
        conn.commit()
        conn.close()

    def get_business(self, user_id: int):
        conn = sqlite3.connect(self.db_path)
        try:
            row = conn.execute("SELECT conn_id, enabled, can_view, can_transfer, can_convert FROM business_links "
                               "WHERE user_id = ?", (user_id,)).fetchone()
        finally:
            conn.close()
        return dict(zip(("conn_id", "enabled", "can_view", "can_transfer", "can_convert"), row)) if row else None

    def user_by_username(self, username: str):
        conn = sqlite3.connect(self.db_path)
        try:
            self._profile_table(conn)
            row = conn.execute("SELECT user_id FROM user_profiles WHERE username = ? COLLATE NOCASE",
                               (username,)).fetchone()
        finally:
            conn.close()
        return row[0] if row else None

    def add_bio(self, user_id: int, cred_id: str, kind: str, secret: str, alg: int = 0):
        conn = sqlite3.connect(self.db_path)
        conn.execute("INSERT OR REPLACE INTO bio_creds (user_id, cred_id, kind, secret, alg) VALUES (?, ?, ?, ?, ?)",
                     (user_id, cred_id, kind, secret, alg))
        conn.commit()
        conn.close()

    def get_bio(self, user_id: int, cred_id: str):
        conn = sqlite3.connect(self.db_path)
        try:
            row = conn.execute("SELECT kind, secret, alg, sign_count FROM bio_creds WHERE user_id = ? AND cred_id = ?",
                               (user_id, cred_id)).fetchone()
        finally:
            conn.close()
        return {"kind": row[0], "secret": row[1], "alg": row[2], "sign_count": row[3]} if row else None

    def bio_ids(self, user_id: int) -> list:
        conn = sqlite3.connect(self.db_path)
        try:
            return [r[0] for r in conn.execute("SELECT cred_id FROM bio_creds WHERE user_id = ?", (user_id,))]
        finally:
            conn.close()

    def bio_sign_count(self, user_id: int, cred_id: str, count: int):
        conn = sqlite3.connect(self.db_path)
        conn.execute("UPDATE bio_creds SET sign_count = ? WHERE user_id = ? AND cred_id = ?", (count, user_id, cred_id))
        conn.commit()
        conn.close()

    def delete_bio(self, user_id: int, cred_id: str = None):
        conn = sqlite3.connect(self.db_path)
        if cred_id is None:
            conn.execute("DELETE FROM bio_creds WHERE user_id = ?", (user_id,))
        else:
            conn.execute("DELETE FROM bio_creds WHERE user_id = ? AND cred_id = ?", (user_id, cred_id))
        conn.commit()
        conn.close()

    def set_backup_verified(self, user_id: int, value: bool = True):
        conn = sqlite3.connect(self.db_path)
        conn.execute("UPDATE user_pins SET backup_verified = ? WHERE user_id = ?", (1 if value else 0, user_id))
        conn.commit()
        conn.close()

    def clear_pin(self, user_id: int):
        conn = sqlite3.connect(self.db_path)
        conn.execute("DELETE FROM user_pins WHERE user_id = ?", (user_id,))
        conn.commit()
        conn.close()

    def add_phrase_message(self, user_id: int, message_id: int):
        conn = sqlite3.connect(self.db_path)
        conn.execute("INSERT OR IGNORE INTO phrase_messages (user_id, message_id) VALUES (?, ?)",
                     (user_id, message_id))
        conn.commit()
        conn.close()

    def pop_phrase_messages(self, user_id: int) -> list:
        conn = sqlite3.connect(self.db_path)
        try:
            ids = [r[0] for r in conn.execute("SELECT message_id FROM phrase_messages WHERE user_id = ?",
                                              (user_id,)).fetchall()]
            conn.execute("DELETE FROM phrase_messages WHERE user_id = ?", (user_id,))
            conn.commit()
        finally:
            conn.close()
        return ids

    _UT_COLS = "user_id, network, token_key, contract, symbol, name, decimals, logo, hidden"

    def _ut_row(self, r) -> dict:
        return dict(zip([c.strip() for c in self._UT_COLS.split(",")], r))

    def list_user_tokens(self, user_id: int) -> list:
        conn = sqlite3.connect(self.db_path)
        try:
            rows = conn.execute(f"SELECT {self._UT_COLS} FROM user_tokens WHERE user_id = ? ORDER BY added_at",
                                (user_id,)).fetchall()
        finally:
            conn.close()
        return [self._ut_row(r) for r in rows]

    def get_user_token(self, user_id: int, network: str, key: str):
        conn = sqlite3.connect(self.db_path)
        try:
            r = conn.execute(f"SELECT {self._UT_COLS} FROM user_tokens WHERE user_id = ? AND network = ? "
                             "AND token_key = ?", (user_id, network, key)).fetchone()
        finally:
            conn.close()
        return self._ut_row(r) if r else None

    def custom_token_meta(self, key: str):
        conn = sqlite3.connect(self.db_path)
        try:
            r = conn.execute(f"SELECT {self._UT_COLS} FROM user_tokens WHERE token_key = ? LIMIT 1",
                             (key,)).fetchone()
        finally:
            conn.close()
        return self._ut_row(r) if r else None

    def count_custom_tokens(self, user_id: int) -> int:
        conn = sqlite3.connect(self.db_path)
        try:
            return conn.execute("SELECT COUNT(*) FROM user_tokens WHERE user_id = ? AND token_key LIKE 'c:%'",
                                (user_id,)).fetchone()[0]
        finally:
            conn.close()

    def save_user_token(self, user_id: int, network: str, key: str, contract: str = "", symbol: str = "",
                        name: str = "", decimals: int = 0, logo: str = "", hidden: int = 0):
        conn = sqlite3.connect(self.db_path)
        try:
            conn.execute(
                "INSERT INTO user_tokens (user_id, network, token_key, contract, symbol, name, decimals, logo, hidden) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?) ON CONFLICT(user_id, network, token_key) "
                "DO UPDATE SET hidden = excluded.hidden",
                (user_id, network, key, contract, symbol, name, int(decimals), logo, int(hidden)))
            conn.commit()
        finally:
            conn.close()

    def delete_user_token(self, user_id: int, network: str, key: str):
        conn = sqlite3.connect(self.db_path)
        try:
            conn.execute("DELETE FROM user_tokens WHERE user_id = ? AND network = ? AND token_key = ?",
                         (user_id, network, key))
            conn.commit()
        finally:
            conn.close()

    ADDRESS_BOOK_LIMIT = 20

    def save_address(self, user_id: int, network: str, address: str, label: str) -> bool:
        conn = sqlite3.connect(self.db_path)
        try:
            exists = conn.execute("SELECT 1 FROM address_book WHERE user_id = ? AND network = ? AND address = ?",
                                  (user_id, network, address)).fetchone()
            count = conn.execute("SELECT COUNT(*) FROM address_book WHERE user_id = ?", (user_id,)).fetchone()[0]
            if not exists and count >= self.ADDRESS_BOOK_LIMIT:
                return False
            conn.execute(
                "INSERT INTO address_book (user_id, network, address, label) VALUES (?, ?, ?, ?) "
                "ON CONFLICT(user_id, network, address) DO UPDATE SET label = excluded.label",
                (user_id, network, address, label)
            )
            conn.commit()
            return True
        finally:
            conn.close()

    def list_addresses(self, user_id: int) -> list:
        conn = sqlite3.connect(self.db_path)
        try:
            rows = conn.execute("SELECT id, network, address, label FROM address_book WHERE user_id = ? "
                                "ORDER BY id DESC", (user_id,)).fetchall()
        finally:
            conn.close()
        return [{"id": r[0], "network": r[1], "address": r[2], "label": r[3]} for r in rows]

    def delete_address(self, user_id: int, entry_id: int) -> bool:
        conn = sqlite3.connect(self.db_path)
        try:
            cur = conn.execute("DELETE FROM address_book WHERE user_id = ? AND id = ?", (user_id, entry_id))
            conn.commit()
            return cur.rowcount > 0
        finally:
            conn.close()

    def recent_withdraw_addresses(self, user_id: int, network: str, limit: int = 3) -> list:
        conn = sqlite3.connect(self.db_path)
        try:
            rows = conn.execute(
                "SELECT destination, MAX(rowid) AS last FROM transactions WHERE user_id = ? AND network = ? "
                "AND tx_type = 'withdraw' AND destination IS NOT NULL AND destination != '' "
                "GROUP BY destination ORDER BY last DESC LIMIT ?", (user_id, network, limit)
            ).fetchall()
        finally:
            conn.close()
        return [r[0] for r in rows]

    def log_transaction(
        self,
        user_id: int,
        network: str,
        tx_type: str,
        amount: str,
        tx_hash: str = None,
        destination: str = None,
        token_address: str = None,
        status: str = "pending"
    ):
        conn = sqlite3.connect(self.db_path)
        cursor = conn.cursor()
        cursor.execute(
            "INSERT INTO transactions "
            "(user_id, network, tx_type, amount, tx_hash, destination, "
            "token_address, status) VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
            (user_id, network, tx_type, amount, tx_hash, destination,
             token_address, status)
        )
        conn.commit()
        conn.close()

    def get_internal_balance(self, user_id: int, asset: str) -> Decimal:
        conn = sqlite3.connect(self.db_path)
        cursor = conn.cursor()
        cursor.execute(
            "SELECT balance FROM internal_balances WHERE user_id = ? AND asset = ?",
            (user_id, asset)
        )
        row = cursor.fetchone()
        conn.close()
        if row:
            return Decimal(row[0])
        return Decimal("0")

    def get_all_internal_balances(self, user_id: int) -> dict:
        conn = sqlite3.connect(self.db_path)
        cursor = conn.cursor()
        cursor.execute(
            "SELECT asset, balance FROM internal_balances WHERE user_id = ?",
            (user_id,)
        )
        rows = cursor.fetchall()
        conn.close()
        return {row[0]: Decimal(row[1]) for row in rows}

    def update_internal_balance(self, user_id: int, asset: str, new_balance: Decimal):
        conn = sqlite3.connect(self.db_path)
        cursor = conn.cursor()
        cursor.execute(
            "INSERT OR REPLACE INTO internal_balances (user_id, asset, balance, updated_at) "
            "VALUES (?, ?, ?, CURRENT_TIMESTAMP)",
            (user_id, asset, str(new_balance))
        )
        conn.commit()
        conn.close()

    def credit_balance(self, user_id: int, asset: str, amount: Decimal,
                       tx_type: str, network: str = None, tx_hash: str = None):
        current = self.get_internal_balance(user_id, asset)
        new_balance = current + amount
        self.update_internal_balance(user_id, asset, new_balance)
        forget_holdings(self.get_all_wallets(user_id), network)
        self.log_ledger(user_id, asset, tx_type, str(amount), network, tx_hash)
        return new_balance

    def debit_balance(self, user_id: int, asset: str, amount: Decimal,
                      tx_type: str, network: str = None, tx_hash: str = None) -> bool:
        forget_holdings(self.get_all_wallets(user_id), network)
        current = self.get_internal_balance(user_id, asset)
        if current < amount:
            return False
        new_balance = current - amount
        self.update_internal_balance(user_id, asset, new_balance)
        self.log_ledger(user_id, asset, tx_type, str(-amount), network, tx_hash)
        return True

    def log_ledger(self, user_id: int, asset: str, tx_type: str, amount: str,
                   network: str = None, tx_hash: str = None,
                   from_asset: str = None, to_asset: str = None, rate: str = None):
        conn = sqlite3.connect(self.db_path)
        cursor = conn.cursor()
        cursor.execute(
            "INSERT INTO ledger (user_id, asset, tx_type, amount, network, tx_hash, "
            "from_asset, to_asset, rate) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (user_id, asset, tx_type, amount, network, tx_hash, from_asset, to_asset, rate)
        )
        conn.commit()
        conn.close()

    def convert_balance(self, user_id: int, from_asset: str, to_asset: str,
                        from_amount: Decimal, to_amount: Decimal, rate: str) -> bool:
        current_from = self.get_internal_balance(user_id, from_asset)
        if current_from < from_amount:
            return False
        new_from = current_from - from_amount
        self.update_internal_balance(user_id, from_asset, new_from)
        current_to = self.get_internal_balance(user_id, to_asset)
        new_to = current_to + to_amount
        self.update_internal_balance(user_id, to_asset, new_to)
        conn = sqlite3.connect(self.db_path)
        cursor = conn.cursor()
        cursor.execute(
            "INSERT INTO ledger (user_id, asset, tx_type, amount, from_asset, to_asset, rate) "
            "VALUES (?, ?, 'convert', ?, ?, ?, ?)",
            (user_id, to_asset, str(to_amount), from_asset, to_asset, rate)
        )
        conn.commit()
        conn.close()
        return True

    def get_master_wallet(self, network: str) -> Optional[dict]:
        conn = sqlite3.connect(self.db_path)
        cursor = conn.cursor()
        cursor.execute(
            "SELECT address, encrypted_private_key FROM master_wallets WHERE network = ?",
            (network,)
        )
        row = cursor.fetchone()
        conn.close()
        if row:
            return {"address": row[0], "encrypted_private_key": row[1]}
        return None

    def save_master_wallet(self, network: str, address: str, encrypted_private_key: str):
        conn = sqlite3.connect(self.db_path)
        cursor = conn.cursor()
        cursor.execute(
            "INSERT OR REPLACE INTO master_wallets (network, address, encrypted_private_key) "
            "VALUES (?, ?, ?)",
            (network, address, encrypted_private_key)
        )
        conn.commit()
        conn.close()

    def get_all_master_wallets(self) -> list:
        conn = sqlite3.connect(self.db_path)
        cursor = conn.cursor()
        cursor.execute("SELECT network, address FROM master_wallets")
        rows = cursor.fetchall()
        conn.close()
        return [{"network": row[0], "address": row[1]} for row in rows]

    def add_authorized_user(self, user_id: int = None, username: str = None):
        if not user_id and not username:
            return
        norm_username = username.lower().lstrip("@") if username else None
        conn = sqlite3.connect(self.db_path)
        cursor = conn.cursor()
        cursor.execute(
            "INSERT OR REPLACE INTO authorized_users (user_id, username) VALUES (?, ?)",
            (user_id, norm_username)
        )
        conn.commit()
        conn.close()

    def save_bot_chat(self, chat_id: int, title: str, chat_type: str):
        conn = sqlite3.connect(self.db_path)
        conn.execute(
            "INSERT OR REPLACE INTO bot_chats (chat_id, title, chat_type, updated_at) "
            "VALUES (?, ?, ?, CURRENT_TIMESTAMP)",
            (chat_id, title, chat_type)
        )
        conn.commit()
        conn.close()

    def remove_bot_chat(self, chat_id: int):
        conn = sqlite3.connect(self.db_path)
        conn.execute("DELETE FROM bot_chats WHERE chat_id = ?", (chat_id,))
        conn.commit()
        conn.close()

    def get_bot_chats(self) -> list:
        conn = sqlite3.connect(self.db_path)
        rows = conn.execute(
            "SELECT chat_id, title, chat_type FROM bot_chats ORDER BY title"
        ).fetchall()
        conn.close()
        return [{"chat_id": r[0], "title": r[1], "chat_type": r[2]} for r in rows]

    def get_authorized_users(self) -> list:
        conn = sqlite3.connect(self.db_path)
        cursor = conn.cursor()
        cursor.execute("SELECT user_id, username FROM authorized_users")
        rows = cursor.fetchall()
        conn.close()
        return [{"user_id": row[0], "username": row[1]} for row in rows]

    def remove_authorized_user(self, user_id: int = None, username: str = None):
        if not user_id and not username:
            return
        norm_username = username.lower().lstrip("@") if username else None
        conn = sqlite3.connect(self.db_path)
        cursor = conn.cursor()
        cursor.execute(
            "DELETE FROM authorized_users WHERE user_id = ? OR username = ?",
            (user_id, norm_username)
        )
        conn.commit()
        conn.close()


class CryptoUtils:
    @staticmethod
    def get_encryption_key() -> bytes:
        key = ENCRYPTION_KEY.encode()
        return hashlib.sha256(key).digest()

    @staticmethod
    def encrypt_private_key(private_key: str) -> str:
        key = CryptoUtils.get_encryption_key()
        cipher = AES.new(key, AES.MODE_CBC)
        ct_bytes = cipher.encrypt(pad(private_key.encode(), AES.block_size))
        iv = base64.b64encode(cipher.iv).decode()
        ct = base64.b64encode(ct_bytes).decode()
        return json.dumps({"iv": iv, "ciphertext": ct})

    @staticmethod
    def decrypt_private_key(encrypted_data: str) -> str:
        key = CryptoUtils.get_encryption_key()
        data = json.loads(encrypted_data)
        iv = base64.b64decode(data["iv"])
        ct = base64.b64decode(data["ciphertext"])
        cipher = AES.new(key, AES.MODE_CBC, iv)
        pt = unpad(cipher.decrypt(ct), AES.block_size)
        return pt.decode()


TONCENTER_API_KEY = os.getenv("TONCENTER_API_KEY", "")
TON_FEE_RESERVE = Decimal("0.01")
_toncenter_lock = asyncio.Lock()
_toncenter_last_call = 0.0


async def toncenter_call(method: str, params: dict = None, payload: dict = None):
    """Call the Toncenter v2 API, spacing requests to stay under its rate limit."""
    global _toncenter_last_call
    url = f"{NETWORKS['TON']['rpc']}/{method}"
    headers = {"X-API-Key": TONCENTER_API_KEY} if TONCENTER_API_KEY else {}
    min_gap = 0.15 if TONCENTER_API_KEY else 1.1
    last_error = "unknown error"
    for attempt in range(4):
        async with _toncenter_lock:
            wait = min_gap - (time.monotonic() - _toncenter_last_call)
            if wait > 0:
                await asyncio.sleep(wait)
            _toncenter_last_call = time.monotonic()
        try:
            timeout = aiohttp.ClientTimeout(total=15)
            async with aiohttp.ClientSession(timeout=timeout) as session:
                if payload is None:
                    req = session.get(url, params=params, headers=headers)
                else:
                    req = session.post(url, json=payload, headers=headers)
                async with req as resp:
                    status = resp.status
                    data = await resp.json(content_type=None)
            if isinstance(data, dict) and data.get("ok"):
                return data.get("result")
            last_error = (data or {}).get("error") if isinstance(data, dict) else None
            last_error = last_error or f"HTTP {status}"
            if status == 429 or (isinstance(data, dict) and data.get("code") == 429):
                await asyncio.sleep(1.5 * (attempt + 1))
                continue
            break
        except Exception as e:
            last_error = str(e)
            await asyncio.sleep(1)
    raise RuntimeError(f"Toncenter {method} failed: {last_error}")


def ton_raw_address(address: str) -> str:
    """Normalize any TON address form to lowercase raw ``wc:hex``."""
    from tonsdk.utils import Address
    return Address(address).to_string(False).lower()


TON_SEED_PREFIX = "ed25519:"
PHRASE_WORDS = 12


def ton_wallet_from_mnemonic(mnemonic: str):
    from tonsdk.contract.wallet import Wallets, WalletVersionEnum
    if mnemonic.startswith(TON_SEED_PREFIX):
        import nacl.signing
        sk = nacl.signing.SigningKey(bytes.fromhex(mnemonic[len(TON_SEED_PREFIX):]))
        pub = bytes(sk.verify_key)
        return Wallets.ALL[WalletVersionEnum.v4r2](public_key=pub, private_key=bytes(sk) + pub, wc=0)
    _m, _pub, _priv, wallet = Wallets.from_mnemonics(
        mnemonic.split(), WalletVersionEnum.v4r2, 0
    )
    return wallet


def _slip10_ed25519(seed: bytes, path: list) -> bytes:
    import hmac
    digest = hmac.new(b"ed25519 seed", seed, hashlib.sha512).digest()
    key, chain = digest[:32], digest[32:]
    for index in path:
        digest = hmac.new(chain, b"\x00" + key + (index | 0x80000000).to_bytes(4, "big"), hashlib.sha512).digest()
        key, chain = digest[:32], digest[32:]
    return key


def _bip39():
    from eth_account.hdaccount.mnemonic import Mnemonic, Language
    return Mnemonic(Language.ENGLISH)


def new_recovery_phrase() -> str:
    return _bip39().generate(PHRASE_WORDS)


def normalize_phrase(text: str) -> str:
    return " ".join(re.findall(r"[a-z]+", (text or "").lower()))


def is_valid_phrase(phrase: str) -> bool:
    try:
        return len(phrase.split()) in (12, 15, 18, 21, 24) and _bip39().is_mnemonic_valid(phrase)
    except Exception:
        return False


def derive_phrase_wallets(phrase: str) -> dict:
    """{network: (address, private_key)} for every network, from a BIP39 phrase.
    EVM, Tron and Solana use the standard paths (MetaMask/Trust/Phantom/TronLink)."""
    from eth_account.hdaccount import seed_from_mnemonic, key_from_seed
    seed = seed_from_mnemonic(phrase, "")
    out = {}
    for network, info in NETWORKS.items():
        kind = info["type"]
        if kind == "evm":
            acct = Account.from_key(key_from_seed(seed, "m/44'/60'/0'/0/0"))
            out[network] = (acct.address, acct.key.hex())
        elif kind == "tron":
            pk = TronPrivateKey(key_from_seed(seed, "m/44'/195'/0'/0/0"))
            out[network] = (pk.public_key.to_base58check_address(), pk.hex())
        elif kind == "btc":
            key = key_from_seed(seed, "m/44'/0'/0'/0/0").hex()
            out[network] = (WalletGenerator.btc_address_from_private_key(key), key)
        elif kind == "ltc":
            key = key_from_seed(seed, "m/44'/2'/0'/0/0").hex()
            out[network] = (WalletGenerator.ltc_address_from_private_key(key), key)
        elif kind == "solana":
            kp = Keypair.from_seed(_slip10_ed25519(seed, [44, 501, 0, 0]))
            out[network] = (str(kp.pubkey()), base64.b64encode(bytes(kp)).decode())
        elif kind == "ton":
            key = TON_SEED_PREFIX + _slip10_ed25519(seed, [44, 607, 0]).hex()
            out[network] = (ton_wallet_from_mnemonic(key).address.to_string(True, True, False), key)
    return out


def ton_hash_to_hex(value: str) -> str:
    """Toncenter returns hashes as base64; explorers use hex."""
    if not value:
        return ""
    if re.fullmatch(r"[0-9a-fA-F]{64}", value):
        return value.lower()
    padded = value.replace("-", "+").replace("_", "/") + "=" * (-len(value) % 4)
    return base64.b64decode(padded).hex()


def ton_friendly(address: str, wallet: bool = True) -> str:
    """Raw ``0:hex`` -> user-friendly form (UQ... for wallets, EQ... for contracts)."""
    try:
        from tonsdk.utils import Address
        return Address(address).to_string(True, True, not wallet)
    except Exception:
        return address


def ton_jetton_symbol(symbol: str) -> str:
    return (symbol or "TOKEN").replace("\u20ae", "T").strip().upper()


TONAPI_KEY = os.getenv("TONAPI_KEY", "")
_tonapi_lock = asyncio.Lock()
_tonapi_last_call = 0.0


async def tonapi_get(path: str, params: dict = None):
    """GET tonapi.io v2 (parsed events, jettons). Returns None when the object doesn't exist."""
    global _tonapi_last_call
    headers = {"Authorization": f"Bearer {TONAPI_KEY}"} if TONAPI_KEY else {}
    min_gap = 0.15 if TONAPI_KEY else 1.05
    timeout = aiohttp.ClientTimeout(total=15)
    last_error = None
    for attempt in range(3):
        async with _tonapi_lock:
            wait = min_gap - (time.monotonic() - _tonapi_last_call)
            if wait > 0:
                await asyncio.sleep(wait)
            _tonapi_last_call = time.monotonic()
        try:
            async with aiohttp.ClientSession(timeout=timeout) as session:
                async with session.get(f"https://tonapi.io/v2/{path}", params=params, headers=headers) as resp:
                    if resp.status in (400, 404):
                        return None
                    if resp.status >= 400:
                        last_error = f"HTTP {resp.status}"
                        await asyncio.sleep(1.5 * (attempt + 1))
                        continue
                    return await resp.json()
        except Exception as e:
            last_error = str(e)
    raise RuntimeError(f"tonapi {path} failed: {last_error}")


async def ton_jetton_holdings(address: str) -> list:
    """Verified jettons (USDT, NOT, ...) held by a TON address, with USD value."""
    data = await tonapi_get(f"accounts/{address}/jettons", {"currencies": "usd"})
    holdings = []
    for item in (data or {}).get("balances", []):
        jetton = item.get("jetton") or {}
        raw = int(item.get("balance") or 0)
        if raw <= 0 or jetton.get("verification") != "whitelist":
            continue
        balance = Decimal(raw) / Decimal(10 ** int(jetton.get("decimals", 9)))
        price = ((item.get("price") or {}).get("prices") or {}).get("USD")
        holdings.append({
            "symbol": ton_jetton_symbol(jetton.get("symbol")),
            "balance": balance,
            "usd_value": balance * Decimal(str(price)) if price else Decimal("0"),
        })
    holdings.sort(key=lambda h: h["usd_value"], reverse=True)
    return holdings


class WalletGenerator:
    @staticmethod
    def _uncompressed_public_key(private_key_hex: str) -> bytes:
        from ecdsa import SigningKey, SECP256k1
        sk = SigningKey.from_string(bytes.fromhex(private_key_hex), curve=SECP256k1)
        vk = sk.get_verifying_key()
        return b'\x04' + vk.to_string()

    @staticmethod
    def _p2pkh_address(public_key: bytes, version_byte: bytes) -> str:
        import hashlib
        from Crypto.Hash import RIPEMD160
        sha256_hash = hashlib.sha256(public_key).digest()
        ripemd160 = RIPEMD160.new()
        ripemd160.update(sha256_hash)
        pubkey_hash = ripemd160.digest()
        versioned_payload = version_byte + pubkey_hash
        checksum = hashlib.sha256(
            hashlib.sha256(versioned_payload).digest()
        ).digest()[:4]
        address_bytes = versioned_payload + checksum
        alphabet = '123456789ABCDEFGHJKLMNPQRSTUVWXYZabcdefghijkmnopqrstuvwxyz'
        num = int.from_bytes(address_bytes, 'big')
        address = ''
        while num:
            num, rem = divmod(num, 58)
            address = alphabet[rem] + address
        for byte in address_bytes:
            if byte == 0:
                address = '1' + address
            else:
                break
        return address

    @staticmethod
    def generate_evm_wallet() -> tuple:
        Account.enable_unaudited_hdwallet_features()
        account = Account.create()
        return account.address, account.key.hex()

    @staticmethod
    def generate_solana_wallet() -> tuple:
        keypair = Keypair()
        address = str(keypair.pubkey())
        private_key = base64.b64encode(bytes(keypair)).decode()
        return address, private_key

    @staticmethod
    def generate_tron_wallet() -> tuple:
        priv_key = TronPrivateKey.random()
        address = priv_key.public_key.to_base58check_address()
        return address, priv_key.hex()

    @staticmethod
    def generate_ltc_wallet() -> tuple:
        import secrets
        private_key = secrets.token_bytes(32)
        public_key = WalletGenerator._uncompressed_public_key(private_key.hex())
        address = WalletGenerator._p2pkh_address(public_key, b'\x30')
        return address, private_key.hex()

    @staticmethod
    def generate_btc_wallet() -> tuple:
        import secrets
        private_key = secrets.token_bytes(32)
        public_key = WalletGenerator._uncompressed_public_key(private_key.hex())
        address = WalletGenerator._p2pkh_address(public_key, b'\x00')
        return address, private_key.hex()

    @staticmethod
    def generate_ton_wallet() -> tuple:
        from tonsdk.crypto import mnemonic_new
        mnemonic = " ".join(mnemonic_new())
        wallet = ton_wallet_from_mnemonic(mnemonic)
        address = wallet.address.to_string(True, True, False)
        return address, mnemonic

    @staticmethod
    def ltc_address_from_private_key(private_key_hex: str) -> str:
        public_key = WalletGenerator._uncompressed_public_key(private_key_hex)
        return WalletGenerator._p2pkh_address(public_key, b'\x30')

    @staticmethod
    def btc_address_from_private_key(private_key_hex: str) -> str:
        public_key = WalletGenerator._uncompressed_public_key(private_key_hex)
        return WalletGenerator._p2pkh_address(public_key, b'\x00')

    @staticmethod
    def wallet_for_user(user_id: int, network: str) -> tuple:
        """(address, private_key or None). A user's EVM networks share one key, so a
        new EVM network reuses their existing EVM wallet (private_key None = already stored)."""
        if NETWORKS.get(network, {}).get("type") == "evm" and not db.get_wallet(user_id, network):
            shared = db.get_evm_wallet(user_id)
            if shared:
                return shared["address"], None
        return WalletGenerator.generate_wallet(network)

    @staticmethod
    def generate_wallet(network: str) -> tuple:
        network_info = NETWORKS.get(network.upper())
        if not network_info:
            raise ValueError(f"Unsupported network: {network}")

        if network_info["type"] == "evm":
            return WalletGenerator.generate_evm_wallet()
        elif network_info["type"] == "solana":
            return WalletGenerator.generate_solana_wallet()
        elif network_info["type"] == "tron":
            return WalletGenerator.generate_tron_wallet()
        elif network_info["type"] == "ltc":
            return WalletGenerator.generate_ltc_wallet()
        elif network_info["type"] == "btc":
            return WalletGenerator.generate_btc_wallet()
        elif network_info["type"] == "ton":
            return WalletGenerator.generate_ton_wallet()
        else:
            raise ValueError(f"Unknown network type: {network_info['type']}")


_TOKEN_META_CACHE = {}


SOL_TX_FEE_LAMPORTS = 5000
SOL_RENT_EXEMPT_LAMPORTS = 890880
SOL_TOKEN_ACCOUNT_RENT_LAMPORTS = 2039280
SPL_TOKEN_PROGRAM_ID = "TokenkegQfeZyiNwAJbNbGKPFXCWuBvf9Ss623VQ5DA"
SPL_TOKEN_2022_PROGRAM_ID = "TokenzQdBNbLqP5VEhdkAS6EPFLC1PHnBqCXEpPxuEb"
SPL_ASSOCIATED_TOKEN_PROGRAM_ID = "ATokenGPvbdGVxr1b2hvZbsiqW5xWH25efTNsLJA8knL"
_SOL_TOKEN_META_CACHE = {}


def _solana_rpcs() -> list:
    rpcs = [os.getenv("SOLANA_RPC_URL", ""), NETWORKS["SOLANA"]["rpc"]]
    rpcs += NETWORKS["SOLANA"].get("rpc_fallbacks", [])
    seen = []
    for rpc in rpcs:
        if rpc and rpc not in seen:
            seen.append(rpc)
    return seen


async def solana_rpc(method: str, params: list) -> dict:
    """Call Solana JSON-RPC, retrying rate limits and failing over to the next RPC.

    Returns the raw JSON-RPC response (with "result" or "error").
    """
    payload = {"jsonrpc": "2.0", "id": 1, "method": method, "params": params}
    first_rpc_error = None
    transport_error = None
    timeout = aiohttp.ClientTimeout(total=20)
    async with aiohttp.ClientSession(timeout=timeout) as session:
        for rpc in _solana_rpcs():
            for attempt in range(3):
                try:
                    async with session.post(rpc, json=payload) as resp:
                        status = resp.status
                        try:
                            data = await resp.json(content_type=None)
                        except Exception:
                            data = None
                except Exception as e:
                    transport_error = {"error": {"message": f"{type(e).__name__} from {rpc}: {e}"}}
                    break
                err = data.get("error") if isinstance(data, dict) else None
                code = err.get("code") if isinstance(err, dict) else None
                if status == 429 or code == 429:
                    transport_error = {"error": {"message": f"Rate limited by {rpc}"}}
                    await asyncio.sleep(0.7 * (attempt + 1))
                    continue
                if not isinstance(data, dict) or status >= 500:
                    transport_error = {"error": {"message": f"HTTP {status} from {rpc}"}}
                    break
                if "result" in data:
                    return data
                # Simulation/preflight errors are deterministic; other RPCs would say the same.
                if code == -32002:
                    return data
                if first_rpc_error is None and status < 400:
                    first_rpc_error = data
                break
    return first_rpc_error or transport_error or {"error": {"message": "No Solana RPC available"}}


def solana_error_text(data) -> str:
    """Turn a Solana RPC error (including simulation logs) into a readable message."""
    err = data.get("error") if isinstance(data, dict) else data
    if not isinstance(err, dict):
        return str(err)
    msg = str(err.get("message", err))
    details = err.get("data") or {}
    logs = details.get("logs") or [] if isinstance(details, dict) else []
    inner = details.get("err") if isinstance(details, dict) else None
    haystack = (msg + " " + json.dumps(inner) + " " + " ".join(logs)).lower()
    if "insufficientfundsforrent" in haystack or "insufficient funds for rent" in haystack:
        return (
            "Not enough SOL left for Solana's rent minimum. A Solana wallet must keep at "
            f"least {Decimal(SOL_RENT_EXEMPT_LAMPORTS) / Decimal(10 ** 9)} SOL, or be emptied fully. "
            "Send a smaller amount, or use 'all'."
        )
    if "accountnotfound" in haystack or "no record of a prior credit" in haystack:
        return "This wallet has no SOL to pay the network fee. Deposit a little SOL first."
    if "insufficient lamports" in haystack:
        return "Not enough SOL to cover the amount plus network fee / token account rent."
    if "insufficient funds" in haystack:
        return "Not enough token balance for this amount."
    if "blockhash not found" in haystack:
        return "Solana network is busy (blockhash expired). Please try again."
    tail = next((l for l in reversed(logs) if "failed" in l.lower() or "error" in l.lower()), "")
    return f"{msg}\n{tail}".strip() if tail else msg


async def solana_token_accounts(owner: str, mint: str = None) -> dict:
    """List SPL token accounts (Token and Token-2022) owned by ``owner``.

    Returns {"accounts": [...]} or {"error": str}. Each account has
    pubkey, mint, amount (raw int), decimals and program.
    """
    filters = [{"mint": mint}] if mint else [
        {"programId": SPL_TOKEN_PROGRAM_ID},
        {"programId": SPL_TOKEN_2022_PROGRAM_ID},
    ]
    accounts = []
    for flt in filters:
        data = await solana_rpc(
            "getTokenAccountsByOwner",
            [owner, flt, {"encoding": "jsonParsed", "commitment": "confirmed"}],
        )
        if "result" not in data:
            return {"error": solana_error_text(data)}
        for item in data["result"].get("value", []):
            try:
                info = item["account"]["data"]["parsed"]["info"]
                accounts.append({
                    "pubkey": item["pubkey"],
                    "mint": info["mint"],
                    "amount": int(info["tokenAmount"]["amount"]),
                    "decimals": int(info["tokenAmount"]["decimals"]),
                    "program": item["account"].get("owner", SPL_TOKEN_PROGRAM_ID),
                })
            except (KeyError, TypeError, ValueError):
                continue
    return {"accounts": accounts}


def solana_known_symbol(mint: str) -> Optional[str]:
    for symbol, info in TOKENS.items():
        if info.get("networks", {}).get("SOLANA", {}).get("address") == mint:
            return symbol
    return None


async def solana_tokens_meta(mints: list) -> dict:
    """Symbol and USD price for SPL mints (one batched Jupiter call, cached 10 min)."""
    now = time.time()
    result = {}
    missing = []
    for mint in mints:
        cached = _SOL_TOKEN_META_CACHE.get(mint)
        if cached and now - cached["ts"] < 600:
            result[mint] = cached
        else:
            result[mint] = {
                "symbol": solana_known_symbol(mint) or f"{mint[:4]}…{mint[-4:]}",
                "price": None, "ts": now,
            }
            missing.append(mint)
    if missing:
        try:
            timeout = aiohttp.ClientTimeout(total=8)
            async with aiohttp.ClientSession(timeout=timeout) as session:
                async with session.get(
                    "https://lite-api.jup.ag/tokens/v2/search", params={"query": ",".join(missing)}
                ) as resp:
                    data = await resp.json(content_type=None)
            for item in data if isinstance(data, list) else []:
                meta = result.get(item.get("id"))
                if not meta:
                    continue
                if not solana_known_symbol(item["id"]) and item.get("symbol"):
                    meta["symbol"] = item["symbol"]
                if item.get("usdPrice") is not None:
                    meta["price"] = Decimal(str(item["usdPrice"]))
            for mint in missing:
                _SOL_TOKEN_META_CACHE[mint] = result[mint]
        except Exception as e:
            logger.debug(f"Jupiter token lookup failed: {e}")
    return result

def _lamports_to_sol(lamports: int) -> str:
    return f"{(Decimal(lamports) / Decimal(10 ** 9)).normalize():f}"


async def solana_send_transaction(tx) -> dict:
    tx_base64 = base64.b64encode(bytes(tx)).decode()
    data = await solana_rpc(
        "sendTransaction",
        [tx_base64, {"encoding": "base64", "preflightCommitment": "confirmed", "maxRetries": 5}],
    )
    if "result" in data:
        return {
            "success": True,
            "tx_hash": data["result"],
            "explorer_url": f"{NETWORKS['SOLANA']['explorer']}/tx/{data['result']}",
        }
    logger.error(f"Solana sendTransaction failed: {json.dumps(data.get('error', data), default=str)[:3000]}")
    return {"success": False, "error": f"Solana: {solana_error_text(data)}"}


async def solana_extra_holdings(address: str) -> list:
    """Non-zero SPL holdings other than the bot's built-in tokens (USDT/USDC)."""
    held = await solana_token_accounts(address)
    if "error" in held:
        return []
    totals = {}
    for acct in held["accounts"]:
        if acct["amount"] <= 0 or solana_known_symbol(acct["mint"]):
            continue
        raw, dec = totals.get(acct["mint"], (0, acct["decimals"]))
        totals[acct["mint"]] = (raw + acct["amount"], dec)
    # Cap lookups so wallets holding thousands of spam tokens stay fast.
    mints = list(totals.items())[:25]
    metas = await solana_tokens_meta([mint for mint, _ in mints])
    holdings = []
    for mint, (raw, dec) in mints:
        meta = metas[mint]
        balance = Decimal(raw) / Decimal(10 ** dec)
        holdings.append({
            "mint": mint,
            "symbol": meta["symbol"],
            "balance": balance,
            "usd_value": balance * meta["price"] if meta["price"] is not None else Decimal("0"),
        })
    holdings.sort(key=lambda h: h["usd_value"], reverse=True)
    return holdings


async def solana_extra_tokens_md(address: str) -> str:
    try:
        holdings = await solana_extra_holdings(address)
    except Exception as e:
        logger.warning(f"Solana token list failed for {address}: {e}")
        return ""
    symbol_safe = lambda v: re.sub(r"[`*_\[\]]", "", str(v))
    return "".join(
        f"\U0001FA99 {symbol_safe(h['symbol'])}: `{h['balance'].normalize():f}`\n" for h in holdings
    )


TRON_PUBLIC_RPCS = ["https://tron-rpc.publicnode.com"]


async def tron_wallet_call(method: str, body: dict) -> dict:
    """POST a TRON full-node /wallet/<method> call. TronGrid first (rate limited without
    TRONGRID_API_KEY, answering 429), then public nodes; raises when every node fails."""
    nodes = [NETWORKS["TRON"]["rpc"]] + TRON_PUBLIC_RPCS
    last = "no node answered"
    async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=10)) as session:
        for attempt in range(2):
            for base in nodes:
                headers = {"Content-Type": "application/json"}
                if TRONGRID_API_KEY and "trongrid" in base:
                    headers["TRON-PRO-API-KEY"] = TRONGRID_API_KEY
                try:
                    async with session.post(f"{base}/wallet/{method}", json=body, headers=headers) as resp:
                        if resp.status != 200:
                            last = f"{base} HTTP {resp.status}"
                            continue
                        data = await resp.json(content_type=None)
                        if not isinstance(data, dict) or data.get("Error"):
                            last = f"{base}: {str(data)[:120]}"
                            continue
                        return data
                except Exception as e:
                    last = f"{base}: {e}"
            await asyncio.sleep(1)
    raise RuntimeError(last)


async def tron_trc20_balance(address: str, contract: str) -> int:
    """Raw TRC-20 balanceOf(address) read from the contract itself."""
    from tronpy.keys import to_hex_address
    param = to_hex_address(address)[2:].rjust(64, "0")
    data = await tron_wallet_call("triggerconstantcontract", {
        "owner_address": address, "contract_address": contract,
        "function_selector": "balanceOf(address)", "parameter": param, "visible": True,
    })
    result = (data.get("constant_result") or [None])[0]
    if not data.get("result", {}).get("result") or result is None:
        raise RuntimeError(f"balanceOf failed: {str(data)[:120]}")
    return int(result or "0", 16) if result.strip("0") else 0


class BalanceChecker:
    @staticmethod
    async def get_evm_balance(
        network: str,
        address: str,
        token_address: str = None
    ) -> dict:
        network_info = NETWORKS[network]
        owner = Web3.to_checksum_address(address)

        if token_address:
            token = Web3.to_checksum_address(token_address)
            cache_key = (network, token)

            def fetch(w3):
                contract = w3.eth.contract(address=token, abi=ERC20_ABI)
                raw = contract.functions.balanceOf(owner).call()
                meta = _TOKEN_META_CACHE.get(cache_key)
                if meta is None:
                    meta = (
                        contract.functions.decimals().call(),
                        contract.functions.symbol().call(),
                    )
                    _TOKEN_META_CACHE[cache_key] = meta
                return raw, meta

            try:
                raw, (decimals, symbol) = await asyncio.to_thread(evm_call, network, fetch)
                return {
                    "balance": dec_str(Decimal(raw) / Decimal(10 ** decimals)),
                    "symbol": symbol,
                    "raw_balance": raw
                }
            except Exception as e:
                logger.error(f"Error getting token balance on {network}: {e}")
                return {"balance": "0", "symbol": "TOKEN", "error": str(e)}

        try:
            raw = await asyncio.to_thread(
                evm_call, network, lambda w3: w3.eth.get_balance(owner)
            )
        except Exception as e:
            logger.error(f"Error getting {network} native balance: {e}")
            return {"balance": "0", "symbol": network_info["symbol"], "error": str(e)}
        return {
            "balance": dec_str(Web3.from_wei(raw, "ether")),
            "symbol": network_info["symbol"],
            "raw_balance": raw
        }

    @staticmethod
    async def get_solana_balance(address: str) -> dict:
        data = await solana_rpc("getBalance", [address, {"commitment": "confirmed"}])
        if "result" in data:
            lamports = data["result"]["value"]
            return {
                "balance": dec_str(Decimal(lamports) / Decimal(10 ** 9)),
                "symbol": "SOL",
                "raw_balance": lamports
            }
        logger.warning(f"Solana balance lookup failed for {address}: {solana_error_text(data)}")
        return {"balance": "0", "symbol": "SOL", "error": solana_error_text(data)}

    @staticmethod
    async def get_tron_balance(address: str) -> dict:
        try:
            acct = await tron_wallet_call("getaccount", {"address": address, "visible": True})
            balance = int(acct.get("balance") or 0)
            return {"balance": dec_str(Decimal(balance) / Decimal(10 ** 6)), "symbol": "TRX", "raw_balance": balance}
        except Exception as e:
            logger.warning(f"TRX balance lookup failed for {address}: {e}")
            return {"balance": "0", "symbol": "TRX", "error": str(e)}

    @staticmethod
    async def get_ltc_balance(address: str) -> dict:
        import aiohttp
        endpoints = [
            f"https://litecoinspace.org/api/address/{address}",
            f"https://api.blockcypher.com/v1/ltc/main/addrs/{address}/balance",
        ]
        try:
            async with aiohttp.ClientSession() as session:
                for url in endpoints:
                    try:
                        async with session.get(
                            url,
                            timeout=aiohttp.ClientTimeout(total=15)
                        ) as resp:
                            if resp.status != 200:
                                continue
                            data = await resp.json()
                            if isinstance(data, dict) and "chain_stats" in data:
                                chain = data.get("chain_stats", {})
                                balance_sat = chain.get("funded_txo_sum", 0) - chain.get("spent_txo_sum", 0)
                                return {
                                    "balance": dec_str(Decimal(balance_sat) / Decimal(10 ** 8)),
                                    "symbol": "LTC",
                                    "raw_balance": balance_sat
                                }
                            if isinstance(data, dict) and "balance" in data:
                                balance_satoshi = data.get("balance", 0)
                                return {
                                    "balance": dec_str(Decimal(balance_satoshi) / Decimal(10 ** 8)),
                                    "symbol": "LTC",
                                    "raw_balance": balance_satoshi
                                }
                    except Exception as e:
                        logger.warning(f"LTC balance endpoint {url} failed: {e}")
                        continue
            return {"balance": "0", "symbol": "LTC", "error": "All LTC balance endpoints failed"}
        except Exception as e:
            logger.error(f"Error getting LTC balance: {e}")
            return {"balance": "0", "symbol": "LTC", "error": str(e)}

    @staticmethod
    async def get_btc_balance(address: str) -> dict:
        try:
            async with aiohttp.ClientSession() as session:
                url = f"https://mempool.space/api/address/{address}"
                async with session.get(url) as resp:
                    if resp.status == 200:
                        data = await resp.json()
                        chain = data.get("chain_stats", {})
                        balance_sat = chain.get("funded_txo_sum", 0) - chain.get("spent_txo_sum", 0)
                        return {
                            "balance": dec_str(Decimal(balance_sat) / Decimal(10 ** 8)),
                            "symbol": "BTC",
                            "raw_balance": balance_sat
                        }
                    return {"balance": "0", "symbol": "BTC", "error": "API error"}
        except Exception as e:
            logger.error(f"Error getting BTC balance: {e}")
            return {"balance": "0", "symbol": "BTC", "error": str(e)}

    @staticmethod
    async def get_ton_balance(address: str) -> dict:
        try:
            result = await toncenter_call("getAddressBalance", {"address": address})
            balance = int(result or 0)
            return {
                "balance": dec_str(Decimal(balance) / Decimal(10 ** 9)),
                "symbol": "GRAM",
                "raw_balance": balance
            }
        except Exception as e:
            logger.error(f"Error getting TON balance: {e}")
            return {"balance": "0", "symbol": "GRAM", "error": str(e)}

    @staticmethod
    async def get_solana_token_balance(address: str, token_mint: str) -> dict:
        symbol = solana_known_symbol(token_mint) or "TOKEN"
        try:
            result = await solana_token_accounts(address, token_mint)
            if "error" in result:
                logger.warning(f"Solana {symbol} balance lookup failed for {address}: {result['error']}")
                return {"balance": "0", "symbol": symbol, "error": result["error"]}
            accounts = result["accounts"]
            raw = sum(a["amount"] for a in accounts)
            decimals = accounts[0]["decimals"] if accounts else (
                TOKENS.get(symbol, {}).get("networks", {}).get("SOLANA", {}).get("decimals", 6)
            )
            return {
                "balance": dec_str(Decimal(raw) / Decimal(10 ** decimals)),
                "symbol": symbol,
                "raw_balance": raw
            }
        except Exception as e:
            logger.error(f"Error getting Solana token balance: {e}")
            return {"balance": "0", "symbol": symbol, "error": str(e)}

    @staticmethod
    async def get_tron_token_balance(address: str, token_address: str) -> dict:
        meta = lookup_token_by_address("TRON", token_address) or next(
            ({"symbol": t["symbol"], "decimals": t["networks"]["TRON"]["decimals"]} for t in CUSTOM_TOKENS.values()
             if t["networks"].get("TRON", {}).get("address") == token_address), {"symbol": "TOKEN", "decimals": 6})
        symbol, decimals = meta["symbol"], meta["decimals"]
        try:
            raw = await tron_trc20_balance(address, token_address)
            return {"balance": dec_str(Decimal(raw) / Decimal(10 ** decimals)), "symbol": symbol, "raw_balance": raw}
        except Exception as e:
            logger.warning(f"Tron {symbol} balance lookup failed for {address}: {e}")
            return {"balance": "0", "symbol": symbol, "error": str(e)}

    @staticmethod
    async def get_token_balance(
        token: str,
        network: str,
        address: str
    ) -> dict:
        custom = custom_token(token)
        token = token if custom else token.upper()
        network = network.upper()

        if token not in TOKENS and not custom:
            return {"error": f"Unsupported token: {token}"}

        token_info = custom or TOKENS[token]
        if network not in token_info["networks"]:
            return {"error": f"{token} not available on {network}"}

        network_token = token_info["networks"][network]
        network_info = NETWORKS.get(network)

        try:
            if network_token.get("native"):
                return await BalanceChecker.get_balance(network, address)

            if network_info["type"] == "evm":
                return await BalanceChecker.get_evm_balance(
                    network, address, network_token["address"]
                )
            elif network_info["type"] == "solana":
                return await BalanceChecker.get_solana_token_balance(
                    address, network_token["address"]
                )
            elif network_info["type"] == "tron":
                return await BalanceChecker.get_tron_token_balance(
                    address, network_token["address"]
                )
        except Exception as e:
            logger.error(f"Error getting {token} balance on {network}: {e}")
            return {"error": str(e)}

    @staticmethod
    async def get_balance(
        network: str,
        address: str,
        token_address: str = None
    ) -> dict:
        network = network.upper()
        network_info = NETWORKS.get(network)
        if not network_info:
            return {"error": f"Unsupported network: {network}"}

        try:
            if network_info["type"] == "evm":
                return await BalanceChecker.get_evm_balance(
                    network, address, token_address
                )
            elif network_info["type"] == "solana":
                return await BalanceChecker.get_solana_balance(address)
            elif network_info["type"] == "tron":
                return await BalanceChecker.get_tron_balance(address)
            elif network_info["type"] == "ltc":
                return await BalanceChecker.get_ltc_balance(address)
            elif network_info["type"] == "btc":
                return await BalanceChecker.get_btc_balance(address)
            elif network_info["type"] == "ton":
                return await BalanceChecker.get_ton_balance(address)
        except Exception as e:
            logger.error(f"Error getting balance for {network}: {e}")
            return {"error": str(e)}


class TransactionChecker:
    """Fetch transaction details (sender, receiver, amount, time) by hash."""

    TRANSFER_TOPIC = (
        "0xddf252ad1be2c89b69c2b068fc378daa952ba7f163c4a11628f55a4df523b3ef"
    )

    @staticmethod
    async def get_transaction(network: str, tx_hash: str) -> dict:
        network_info = NETWORKS.get(network)
        if not network_info:
            return {"error": f"Unsupported network: {network}"}
        try:
            net_type = network_info["type"]
            if net_type == "evm":
                return await TransactionChecker.get_evm_tx(network, tx_hash)
            elif net_type == "solana":
                return await TransactionChecker.get_solana_tx(tx_hash)
            elif net_type == "tron":
                return await TransactionChecker.get_tron_tx(tx_hash)
            elif net_type == "ltc":
                return await TransactionChecker.get_ltc_tx(tx_hash)
            elif net_type == "btc":
                return await TransactionChecker.get_btc_tx(tx_hash)
            elif net_type == "ton":
                return await TransactionChecker.get_ton_tx(tx_hash)
            return {"error": f"Unsupported network type for {network}"}
        except Exception as e:
            logger.error(f"Error getting {network} tx {tx_hash}: {e}")
            return {"error": str(e)}

    @staticmethod
    async def _evm_block_timestamp(network: str, block_number):
        """Fetch a block timestamp via raw JSON-RPC (avoids POA extraData errors)."""
        network_info = NETWORKS.get(network, {})
        rpcs = [network_info.get("rpc")] + network_info.get("rpc_fallbacks", [])
        payload = {
            "jsonrpc": "2.0",
            "id": 1,
            "method": "eth_getBlockByNumber",
            "params": [hex(int(block_number)), False],
        }
        timeout = aiohttp.ClientTimeout(total=10)
        async with aiohttp.ClientSession(timeout=timeout) as session:
            for rpc in rpcs:
                if not rpc:
                    continue
                try:
                    async with session.post(rpc, json=payload) as resp:
                        data = await resp.json()
                        result = data.get("result") or {}
                        ts = result.get("timestamp")
                        if ts:
                            return int(ts, 16)
                except Exception:
                    continue
        return None

    @staticmethod
    async def get_ton_tx(tx_hash: str) -> dict:
        """TON transaction (or message) hash, hex or base64 -> parsed transfer via tonapi."""
        try:
            h = ton_hash_to_hex(tx_hash)
        except Exception:
            return {"error": "not_found"}
        event = await tonapi_get(f"events/{h}")
        if event is None:
            tx = await tonapi_get(f"blockchain/messages/{h}/transaction")
            if tx and tx.get("hash"):
                h = tx["hash"]
                event = await tonapi_get(f"events/{h}")
        if not event:
            return {"error": "not_found"}

        actions = event.get("actions") or []
        action = next((a for a in actions if a.get("type") in ("TonTransfer", "JettonTransfer")),
                      actions[0] if actions else {})
        kind = action.get("type")
        body = action.get(kind) or {}

        def who(account):
            if not account or not account.get("address"):
                return None
            return ton_friendly(account["address"], account.get("is_wallet", True))

        sender, receiver = who(body.get("sender")), who(body.get("recipient"))
        amount, asset = None, "GRAM"
        if kind == "TonTransfer":
            amount = Decimal(int(body.get("amount") or 0)) / Decimal(10 ** 9)
        elif kind == "JettonTransfer":
            jetton = body.get("jetton") or {}
            amount = Decimal(int(body.get("amount") or 0)) / Decimal(10 ** int(jetton.get("decimals", 9)))
            asset = ton_jetton_symbol(jetton.get("symbol"))
        else:
            preview = action.get("simple_preview") or {}
            m = re.match(r"^\s*([\d.,]+)\s*(.*)$", preview.get("value") or "")
            if m:
                amount = Decimal(m.group(1).replace(",", ""))
                asset = ton_jetton_symbol(m.group(2) or "GRAM")
            accounts = [who(a) for a in preview.get("accounts") or []]
            sender = sender or (accounts[0] if accounts else None)
            receiver = receiver or (accounts[1] if len(accounts) > 1 else None)

        if event.get("in_progress"):
            status = "Pending"
        else:
            status = "Success" if action.get("status", "ok") == "ok" else "Failed"
        return {
            "network": "TON",
            "hash": h,
            "from": sender,
            "to": receiver,
            "amount": f"{amount.normalize():f}" if amount is not None else None,
            "asset": asset,
            "timestamp": event.get("timestamp"),
            "status": status,
            "explorer_url": tx_explorer_url("TON", h),
        }

    @staticmethod
    async def get_evm_tx(network: str, tx_hash: str) -> dict:
        w3 = await asyncio.to_thread(get_web3_with_retry, network)
        if not w3:
            return {"error": "RPC unavailable"}

        tx_hash = tx_hash if tx_hash.startswith("0x") else "0x" + tx_hash
        try:
            tx = await asyncio.to_thread(w3.eth.get_transaction, tx_hash)
        except Exception:
            return {"error": "not_found"}
        if not tx:
            return {"error": "not_found"}

        try:
            receipt = await asyncio.to_thread(w3.eth.get_transaction_receipt, tx_hash)
        except Exception:
            receipt = None

        timestamp = None
        block_number = tx.get("blockNumber")
        if block_number is not None:
            timestamp = await TransactionChecker._evm_block_timestamp(
                network, block_number
            )

        sender = tx.get("from")
        receiver = tx.get("to")
        symbol = NETWORKS[network]["symbol"]
        value = tx.get("value", 0) or 0
        amount = str(Web3.from_wei(value, "ether"))
        asset = symbol

        if receipt is not None:
            for log in receipt.get("logs", []):
                topics = log.get("topics", [])
                if len(topics) < 3:
                    continue
                topic0 = topics[0]
                topic0_hex = topic0.hex() if hasattr(topic0, "hex") else str(topic0)
                if not topic0_hex.startswith("0x"):
                    topic0_hex = "0x" + topic0_hex
                if topic0_hex.lower() != TransactionChecker.TRANSFER_TOPIC:
                    continue

                token_meta = lookup_token_by_address(network, log["address"])

                def topic_to_addr(topic):
                    h = topic.hex() if hasattr(topic, "hex") else str(topic)
                    h = h[2:] if h.startswith("0x") else h
                    return Web3.to_checksum_address("0x" + h[-40:])

                data = log.get("data")
                if hasattr(data, "hex"):
                    raw = int(data.hex(), 16)
                elif isinstance(data, str):
                    raw = int(data, 16) if data not in ("", "0x") else 0
                else:
                    raw = int.from_bytes(data, "big") if data else 0

                decimals = token_meta["decimals"] if token_meta else 18
                sender = topic_to_addr(topics[1])
                receiver = topic_to_addr(topics[2])
                amount = str(Decimal(raw) / Decimal(10 ** decimals))
                asset = token_meta["symbol"] if token_meta else "Token"
                break

        status = None
        fee = None
        confirmations = 0
        if receipt is not None:
            status = "Success" if receipt.get("status", 1) == 1 else "Failed"
            gas_price = receipt.get("effectiveGasPrice") or tx.get("gasPrice") or 0
            fee = str(Decimal(int(receipt.get("gasUsed") or 0) * int(gas_price)) / Decimal(10 ** 18))
            if block_number is not None:
                try:
                    latest = await asyncio.to_thread(lambda: w3.eth.block_number)
                    confirmations = max(int(latest) - int(block_number) + 1, 1)
                except Exception:
                    confirmations = 1

        return {
            "network": network,
            "hash": tx_hash,
            "from": sender,
            "to": receiver,
            "amount": amount,
            "asset": asset,
            "timestamp": timestamp,
            "status": status,
            "fee": fee,
            "fee_symbol": symbol,
            "block": int(block_number) if block_number is not None else None,
            "confirmations": confirmations,
            "explorer_url": tx_explorer_url(network, tx_hash),
        }

    @staticmethod
    async def get_tron_tx(tx_hash: str) -> dict:
        from tronpy.keys import to_base58check_address

        tx, info = await asyncio.gather(
            tron_wallet_call("gettransactionbyid", {"value": tx_hash}),
            tron_wallet_call("gettransactioninfobyid", {"value": tx_hash}),
        )

        if not tx or "raw_data" not in tx:
            return {"error": "not_found"}

        timestamp = None
        if info and info.get("blockTimeStamp"):
            timestamp = int(info["blockTimeStamp"]) // 1000
        elif tx.get("raw_data", {}).get("timestamp"):
            timestamp = int(tx["raw_data"]["timestamp"]) // 1000

        contract_ret = None
        ret = tx.get("ret")
        if isinstance(ret, list) and ret:
            contract_ret = ret[0].get("contractRet")

        contract = tx["raw_data"]["contract"][0]
        ctype = contract.get("type")
        val = contract["parameter"]["value"]

        sender = receiver = amount = None
        asset = "TRX"

        def to_b58(hex_addr):
            try:
                if not hex_addr.startswith("41"):
                    hex_addr = "41" + hex_addr[-40:]
                return to_base58check_address(hex_addr)
            except Exception:
                return hex_addr

        if ctype == "TransferContract":
            sender = to_b58(val["owner_address"])
            receiver = to_b58(val["to_address"])
            amount = str(Decimal(val.get("amount", 0)) / Decimal(10 ** 6))
            asset = "TRX"
        elif ctype == "TriggerSmartContract":
            sender = to_b58(val["owner_address"])
            token_contract = to_b58(val.get("contract_address", ""))
            data = val.get("data", "")
            token_meta = lookup_token_by_address("TRON", token_contract)
            decimals = token_meta["decimals"] if token_meta else 6
            asset = token_meta["symbol"] if token_meta else "TRC20"
            if len(data) >= 136:
                to_hex = data[32:72]
                amt_hex = data[72:136]
                receiver = to_b58("41" + to_hex[-40:])
                amount = str(Decimal(int(amt_hex, 16)) / Decimal(10 ** decimals))

        return {
            "network": "TRON",
            "hash": tx_hash,
            "from": sender,
            "to": receiver,
            "amount": amount,
            "asset": asset,
            "timestamp": timestamp,
            "status": (
                "Success" if contract_ret == "SUCCESS"
                else contract_ret
                or ("Success" if (info and info.get("receipt")) else None)
            ),
            "fee": str(Decimal(int((info or {}).get("fee") or 0)) / Decimal(10 ** 6)) if info else None,
            "fee_symbol": "TRX", "block": (info or {}).get("blockNumber"),
            "explorer_url": tx_explorer_url("TRON", tx_hash),
        }

    @staticmethod
    async def get_solana_tx(tx_hash: str) -> dict:
        payload = {
            "jsonrpc": "2.0",
            "id": 1,
            "method": "getTransaction",
            "params": [
                tx_hash,
                {
                    "encoding": "jsonParsed",
                    "maxSupportedTransactionVersion": 0,
                    "commitment": "confirmed",
                },
            ],
        }
        data = await solana_rpc(payload["method"], payload["params"])

        result = data.get("result")
        if not result:
            return {"error": "not_found"}

        timestamp = result.get("blockTime")
        message = result.get("transaction", {}).get("message", {})
        instructions = list(message.get("instructions", []))
        for inner in result.get("meta", {}).get("innerInstructions", []):
            instructions.extend(inner.get("instructions", []))

        sender = receiver = amount = None
        asset = "SOL"

        for instr in instructions:
            parsed = instr.get("parsed")
            if not isinstance(parsed, dict):
                continue
            itype = parsed.get("type")
            program = instr.get("program")
            info = parsed.get("info", {})

            if program == "system" and itype == "transfer":
                sender = info.get("source")
                receiver = info.get("destination")
                lamports = info.get("lamports", 0)
                amount = str(Decimal(lamports) / Decimal(10 ** 9))
                asset = "SOL"
                break
            if program in ("spl-token", "spl-token-2022") and itype in ("transfer", "transferChecked"):
                sender = info.get("authority") or info.get("source")
                receiver = info.get("destination")
                dest_owner = next(
                    (b.get("owner") for b in result.get("meta", {}).get("postTokenBalances", [])
                     if b.get("owner") and message.get("accountKeys", [{}])[b.get("accountIndex", 0)].get("pubkey") == receiver),
                    None
                ) if isinstance(message.get("accountKeys", [None])[0], dict) else None
                receiver = dest_owner or receiver
                mint = info.get("mint") or next(
                    (b.get("mint") for b in result.get("meta", {}).get("postTokenBalances", [])), None
                )
                token_amount = info.get("tokenAmount")
                if token_amount:
                    amount = token_amount.get("uiAmountString") or str(
                        token_amount.get("uiAmount", "")
                    )
                elif "amount" in info:
                    decimals = next(
                        (b.get("uiTokenAmount", {}).get("decimals") for b in result.get("meta", {}).get("postTokenBalances", [])
                         if b.get("mint") == mint), 6
                    )
                    amount = str(Decimal(info["amount"]) / Decimal(10 ** int(decimals)))
                asset = (solana_known_symbol(mint) if mint else None) or "SPL Token"
                break

        return {
            "network": "SOLANA",
            "hash": tx_hash,
            "from": sender,
            "to": receiver,
            "amount": amount,
            "asset": asset,
            "timestamp": timestamp,
            "status": "Failed" if result.get("meta", {}).get("err") else "Success",
            "fee": str(Decimal(int(result.get("meta", {}).get("fee") or 0)) / Decimal(10 ** 9)),
            "fee_symbol": "SOL", "block": result.get("slot"),
            "explorer_url": tx_explorer_url("SOLANA", tx_hash),
        }

    @staticmethod
    async def get_ltc_tx(tx_hash: str) -> dict:
        import aiohttp
        url = f"https://litecoinspace.org/api/tx/{tx_hash}"
        timeout = aiohttp.ClientTimeout(total=15)
        try:
            async with aiohttp.ClientSession(timeout=timeout) as session:
                async with session.get(url) as resp:
                    if resp.status != 200:
                        return {"error": "not_found"}
                    tx_data = await resp.json()
        except Exception as e:
            logger.error(f"Error getting LTC tx: {e}")
            return {"error": "not_found"}

        if not tx_data or not isinstance(tx_data, dict):
            return {"error": "not_found"}

        vin = tx_data.get("vin", [])
        vout = tx_data.get("vout", [])

        sender = None
        if vin:
            prevout = vin[0].get("prevout") or {}
            sender = prevout.get("scriptpubkey_address")

        receiver = None
        amount = None
        if vout:
            primary = max(vout, key=lambda o: o.get("value", 0))
            receiver = primary.get("scriptpubkey_address")
            amount = str(Decimal(primary.get("value", 0)) / Decimal(10 ** 8))

        status = tx_data.get("status", {})
        timestamp = status.get("block_time")

        return {
            "network": "LTC",
            "hash": tx_hash,
            "from": sender,
            "to": receiver,
            "amount": amount,
            "asset": "LTC",
            "timestamp": timestamp,
            "status": "Success" if status.get("confirmed") else "Pending",
            "fee": str(Decimal(int(tx_data["fee"])) / Decimal(10 ** 8)) if tx_data.get("fee") is not None else None,
            "fee_symbol": "LTC", "block": status.get("block_height"),
            "explorer_url": tx_explorer_url("LTC", tx_hash),
        }

    @staticmethod
    async def get_btc_tx(tx_hash: str) -> dict:
        url = f"https://mempool.space/api/tx/{tx_hash}"
        async with aiohttp.ClientSession() as session:
            async with session.get(url) as resp:
                if resp.status != 200:
                    return {"error": "not_found"}
                tx_data = await resp.json()

        if not tx_data or not isinstance(tx_data, dict):
            return {"error": "not_found"}

        vin = tx_data.get("vin", [])
        vout = tx_data.get("vout", [])

        sender = None
        if vin:
            prevout = vin[0].get("prevout") or {}
            sender = prevout.get("scriptpubkey_address")

        receiver = None
        amount = None
        # pick the largest non-change output as the primary recipient
        if vout:
            primary = max(vout, key=lambda o: o.get("value", 0))
            receiver = primary.get("scriptpubkey_address")
            amount = str(Decimal(primary.get("value", 0)) / Decimal(10 ** 8))

        status = tx_data.get("status", {})
        timestamp = status.get("block_time")

        return {
            "network": "BTC",
            "hash": tx_hash,
            "from": sender,
            "to": receiver,
            "amount": amount,
            "asset": "BTC",
            "timestamp": timestamp,
            "status": "Success" if status.get("confirmed") else "Pending",
            "fee": str(Decimal(int(tx_data["fee"])) / Decimal(10 ** 8)) if tx_data.get("fee") is not None else None,
            "fee_symbol": "BTC", "block": status.get("block_height"),
            "explorer_url": tx_explorer_url("BTC", tx_hash),
        }

    @staticmethod
    async def find_deposit_tx(network: str, address: str, token: str = None) -> dict:
        """Try to find the most recent incoming transaction for an address.

        Returns a dict with ``tx_hash``, ``explorer_url``, ``amount`` (Decimal) and
        ``timestamp`` (unix seconds, None if unconfirmed) keys, or an empty dict
        when no transaction can be located.
        """
        network_info = NETWORKS.get(network)
        if not network_info or not address:
            return {}

        token_address = None
        token_decimals = 18
        if token and token in TOKENS and network in TOKENS[token].get("networks", {}):
            token_data = TOKENS[token]["networks"][network]
            if not token_data.get("native"):
                token_address = token_data.get("address")
                token_decimals = token_data.get("decimals", 18)

        try:
            net_type = network_info["type"]
            if net_type == "evm":
                return await TransactionChecker._find_evm_deposit_tx(
                    network, address, token_address, token_decimals
                )
            if net_type == "solana":
                return await TransactionChecker._find_solana_deposit_tx(address, token_address)
            if net_type == "tron":
                return await TransactionChecker._find_tron_deposit_tx(address, token_address)
            if net_type == "btc":
                return await TransactionChecker._find_btc_deposit_tx(address)
            if net_type == "ltc":
                return await TransactionChecker._find_ltc_deposit_tx(address)
            if net_type == "ton":
                return await TransactionChecker._find_ton_deposit_tx(address)
        except Exception as e:
            logger.error(f"Error finding deposit tx for {network} {address}: {e}")

        return {}

    @staticmethod
    async def _find_evm_deposit_tx(
        network: str, address: str, token_address: str = None, token_decimals: int = 18
    ) -> dict:
        def _hex(h) -> str:
            h = h.hex() if hasattr(h, "hex") else str(h)
            return h if h.startswith("0x") else "0x" + h

        def _token(w3):
            latest = w3.eth.block_number
            addr_topic = "0x" + address[2:].lower().rjust(64, "0")
            logs = w3.eth.get_logs({
                "fromBlock": max(0, latest - 200),
                "toBlock": "latest",
                "address": Web3.to_checksum_address(token_address),
                "topics": [TransactionChecker.TRANSFER_TOPIC, None, [addr_topic]],
            })
            def _value(lg):
                data = lg.data
                return int.from_bytes(bytes(data), "big") if not isinstance(data, str) else int(data, 16)

            # Ignore zero-value "address poisoning" transfers
            logs = [lg for lg in logs if _value(lg) > 0]
            if not logs:
                return {}
            log = max(logs, key=lambda lg: (lg.blockNumber, lg.logIndex))
            tx_hash = _hex(log.transactionHash)
            block = w3.provider.make_request("eth_getBlockByNumber", [hex(log.blockNumber), False])
            return {
                "tx_hash": tx_hash,
                "explorer_url": tx_explorer_url(network, tx_hash),
                "amount": Decimal(_value(log)) / Decimal(10 ** token_decimals),
                "timestamp": int((block.get("result") or {}).get("timestamp", "0x0"), 16) or None,
            }

        def _native(w3):
            # Raw JSON-RPC: web3's block formatter rejects POA chains (BSC, opBNB, Polygon)
            latest = w3.eth.block_number
            target = address.lower()
            for block_num in range(latest, max(-1, latest - 50), -1):
                resp = w3.provider.make_request("eth_getBlockByNumber", [hex(block_num), True])
                if resp.get("error"):
                    raise RuntimeError(resp["error"])
                block = resp.get("result") or {}
                for tx in block.get("transactions") or []:
                    value = int(tx.get("value") or "0x0", 16)
                    if value and (tx.get("to") or "").lower() == target:
                        tx_hash = _hex(tx["hash"])
                        return {
                            "tx_hash": tx_hash,
                            "explorer_url": tx_explorer_url(network, tx_hash),
                            "amount": Decimal(value) / Decimal(10 ** 18),
                            "timestamp": int(block.get("timestamp", "0x0"), 16) or None,
                        }
            return {}

        def _search():
            # Log/block scans hit stricter RPC limits than balance reads, so a failure
            # here must not put the RPC into the shared failover cooldown.
            last_error = None
            for rpc in evm_rpc_order(network):
                try:
                    return (_token if token_address else _native)(_web3_for(rpc))
                except Exception as e:
                    last_error = e
            raise last_error or RuntimeError(f"No RPC available for {network}")

        try:
            return await asyncio.to_thread(_search)
        except Exception as e:
            logger.error(f"Error finding EVM deposit tx on {network}: {e}")
            return {}

    @staticmethod
    async def _find_solana_deposit_tx(address: str, token_mint: str = None) -> dict:
        async def _rpc(method: str, params: list):
            return (await solana_rpc(method, params)).get("result")

        search_addresses = [address]
        if token_mint:
            held = await solana_token_accounts(address, token_mint)
            if held.get("accounts"):
                search_addresses = [a["pubkey"] for a in held["accounts"]]

        candidates = []
        for search_address in search_addresses[:3]:
            sigs = await _rpc(
                "getSignaturesForAddress",
                [search_address, {"limit": 10, "commitment": "confirmed"}],
            ) or []
            candidates.extend(sigs)
        candidates.sort(key=lambda x: x.get("blockTime") or 0, reverse=True)

        seen = set()
        for sig_info in candidates:
            signature = sig_info.get("signature")
            if not signature or signature in seen or sig_info.get("err"):
                continue
            seen.add(signature)
            tx_result = await _rpc(
                "getTransaction",
                [signature, {"encoding": "jsonParsed", "maxSupportedTransactionVersion": 0, "commitment": "confirmed"}],
            )
            if not tx_result:
                continue

            meta = tx_result.get("meta") or {}
            message = tx_result.get("transaction", {}).get("message", {})
            account_keys = [
                k.get("pubkey") if isinstance(k, dict) else k
                for k in message.get("accountKeys", [])
            ]

            if token_mint:
                def _owned(balances):
                    total = Decimal("0")
                    for b in balances or []:
                        if b.get("mint") == token_mint and b.get("owner") == address:
                            total += Decimal(str(b.get("uiTokenAmount", {}).get("uiAmountString") or "0"))
                    return total
                pre_amount = _owned(meta.get("preTokenBalances"))
                post_amount = _owned(meta.get("postTokenBalances"))
                if post_amount > pre_amount:
                    return {
                        "tx_hash": signature,
                        "explorer_url": tx_explorer_url("SOLANA", signature),
                        "amount": post_amount - pre_amount,
                        "timestamp": sig_info.get("blockTime"),
                    }
            else:
                if address not in account_keys:
                    continue
                idx = account_keys.index(address)
                pre_balances = meta.get("preBalances", [])
                post_balances = meta.get("postBalances", [])
                if idx < len(pre_balances) and idx < len(post_balances):
                    pre_sol = Decimal(pre_balances[idx]) / Decimal(10 ** 9)
                    post_sol = Decimal(post_balances[idx]) / Decimal(10 ** 9)
                    if post_sol > pre_sol:
                        return {
                            "tx_hash": signature,
                            "explorer_url": tx_explorer_url("SOLANA", signature),
                            "amount": post_sol - pre_sol,
                            "timestamp": sig_info.get("blockTime"),
                        }

        return {}

        for sig_info in signatures:
            signature = sig_info.get("signature")
            if not signature:
                continue
            tx_result = await _rpc(
                "getTransaction",
                [signature, {"encoding": "jsonParsed", "maxSupportedTransactionVersion": 0, "commitment": "confirmed"}],
            )
            if not tx_result:
                continue

            meta = tx_result.get("meta", {})
            message = tx_result.get("transaction", {}).get("message", {})
            account_keys = message.get("accountKeys", [])

            try:
                idx = account_keys.index(search_address)
            except ValueError:
                continue

            if token_mint:
                pre = {
                    b.get("accountIndex"): b
                    for b in meta.get("preTokenBalances", [])
                    if b.get("mint") == token_mint
                }
                post = {
                    b.get("accountIndex"): b
                    for b in meta.get("postTokenBalances", [])
                    if b.get("mint") == token_mint
                }
                pre_amount = Decimal(str(pre.get(idx, {}).get("uiTokenAmount", {}).get("uiAmount", 0) or 0))
                post_amount = Decimal(str(post.get(idx, {}).get("uiTokenAmount", {}).get("uiAmount", 0) or 0))
                if post_amount > pre_amount:
                    return {
                        "tx_hash": signature,
                        "explorer_url": tx_explorer_url("SOLANA", signature),
                        "amount": post_amount - pre_amount,
                        "timestamp": sig_info.get("blockTime"),
                    }
            else:
                pre_balances = meta.get("preBalances", [])
                post_balances = meta.get("postBalances", [])
                if idx < len(pre_balances) and idx < len(post_balances):
                    pre_sol = Decimal(pre_balances[idx]) / Decimal(10 ** 9)
                    post_sol = Decimal(post_balances[idx]) / Decimal(10 ** 9)
                    if post_sol > pre_sol:
                        return {
                            "tx_hash": signature,
                            "explorer_url": tx_explorer_url("SOLANA", signature),
                            "amount": post_sol - pre_sol,
                            "timestamp": sig_info.get("blockTime"),
                        }

        return {}

    @staticmethod
    async def _find_tron_deposit_tx(address: str, token_address: str = None) -> dict:
        base = NETWORKS["TRON"]["rpc"]
        headers = {}
        if TRONGRID_API_KEY:
            headers["TRON-PRO-API-KEY"] = TRONGRID_API_KEY

        async def _get(endpoint: str):
            timeout = aiohttp.ClientTimeout(total=10)
            async with aiohttp.ClientSession(timeout=timeout) as session:
                for attempt in range(3):
                    try:
                        async with session.get(f"{base}{endpoint}", headers=headers) as resp:
                            if resp.status == 200:
                                return await resp.json()
                            if resp.status != 429:
                                break
                    except Exception as e:
                        logger.error(f"Tron tx search error: {e}")
                        break
                    await asyncio.sleep(1.5 * (attempt + 1))
            return {}

        if token_address:
            data = await _get(f"/v1/accounts/{address}/transactions/trc20?limit=20&order=blockNum,desc")
            for tr in data.get("data", []):
                contract = tr.get("token_address") or (tr.get("token_info") or {}).get("address")
                if tr.get("to") == address and contract == token_address and int(tr.get("value") or 0) > 0:
                    tx_id = tr.get("transaction_id")
                    if tx_id:
                        decimals = int((tr.get("token_info") or {}).get("decimals") or 6)
                        return {
                            "tx_hash": tx_id,
                            "explorer_url": tx_explorer_url("TRON", tx_id),
                            "amount": Decimal(str(tr.get("value") or 0)) / Decimal(10 ** decimals),
                            "timestamp": int(tr.get("block_timestamp") or 0) // 1000 or None,
                        }
        else:
            data = await _get(f"/v1/accounts/{address}/transactions?limit=20&order=blockNum,desc")
            for tx in data.get("data", []):
                raw = tx.get("raw_data", {})
                contract = raw.get("contract", [{}])[0]
                value = contract.get("parameter", {}).get("value", {})
                to_hex = value.get("to_address")
                amount = value.get("amount", 0)
                if to_hex and amount and int(amount) >= 10000:  # skip dust spam
                    try:
                        from tronpy.keys import to_base58check_address
                        to_addr = to_base58check_address(to_hex)
                        if to_addr == address:
                            tx_id = tx.get("txID")
                            if tx_id:
                                return {
                                    "tx_hash": tx_id,
                                    "explorer_url": tx_explorer_url("TRON", tx_id),
                                    "amount": Decimal(amount) / Decimal(10 ** 6),
                                    "timestamp": int(tx.get("block_timestamp") or 0) // 1000 or None,
                                }
                    except Exception:
                        continue

        return {}

    @staticmethod
    def _esplora_deposit(network: str, address: str, txs: list) -> dict:
        for tx in txs:
            if any((vin.get("prevout") or {}).get("scriptpubkey_address") == address
                   for vin in tx.get("vin", [])):
                continue  # our own send (change output)
            sats = sum(out.get("value", 0) for out in tx.get("vout", [])
                       if out.get("scriptpubkey_address") == address)
            if sats > 0:
                tx_hash = tx.get("txid")
                status = tx.get("status") or {}
                return {
                    "tx_hash": tx_hash,
                    "explorer_url": tx_explorer_url(network, tx_hash),
                    "amount": Decimal(sats) / Decimal(10 ** 8),
                    "timestamp": status.get("block_time") if status.get("confirmed") else None,
                }
        return {}

    @staticmethod
    async def _find_btc_deposit_tx(address: str) -> dict:
        url = f"https://mempool.space/api/address/{address}/txs"
        timeout = aiohttp.ClientTimeout(total=10)
        try:
            async with aiohttp.ClientSession(timeout=timeout) as session:
                async with session.get(url) as resp:
                    if resp.status == 200:
                        return TransactionChecker._esplora_deposit("BTC", address, await resp.json())
        except Exception as e:
            logger.error(f"BTC tx search error: {e}")
        return {}

    @staticmethod
    async def _find_ltc_deposit_tx(address: str) -> dict:
        endpoints = [
            f"https://litecoinspace.org/api/address/{address}/txs",
            f"https://api.blockcypher.com/v1/ltc/main/addrs/{address}/full?limit=5",
        ]
        timeout = aiohttp.ClientTimeout(total=15)
        try:
            async with aiohttp.ClientSession(timeout=timeout) as session:
                for url in endpoints:
                    try:
                        async with session.get(url) as resp:
                            if resp.status != 200:
                                continue
                            data = await resp.json()
                        if isinstance(data, list):
                            return TransactionChecker._esplora_deposit("LTC", address, data)
                        for tx in (data or {}).get("txs", []):
                            if any(address in (i.get("addresses") or []) for i in tx.get("inputs", [])):
                                continue
                            sats = sum(o.get("value", 0) for o in tx.get("outputs", [])
                                       if address in (o.get("addresses") or []))
                            if sats > 0:
                                tx_hash = tx.get("hash")
                                confirmed = tx.get("confirmed")
                                ts = None
                                if confirmed:
                                    try:
                                        ts = int(datetime.fromisoformat(confirmed.replace("Z", "+00:00")).timestamp())
                                    except Exception:
                                        ts = None
                                return {
                                    "tx_hash": tx_hash,
                                    "explorer_url": tx_explorer_url("LTC", tx_hash),
                                    "amount": Decimal(sats) / Decimal(10 ** 8),
                                    "timestamp": ts,
                                }
                        return {}
                    except Exception as e:
                        logger.warning(f"LTC deposit tx endpoint {url} failed: {e}")
                        continue
        except Exception as e:
            logger.error(f"LTC tx search error: {e}")
        return {}

    @staticmethod
    async def _find_ton_deposit_tx(address: str) -> dict:
        try:
            txs = await toncenter_call("getTransactions", {"address": address, "limit": 10})
        except Exception as e:
            logger.error(f"TON tx search error: {e}")
            return {}
        for tx in txs or []:
            in_msg = tx.get("in_msg") or {}
            value = int(in_msg.get("value") or 0)
            if in_msg.get("source") and value > 0:
                tx_hash = ton_hash_to_hex(tx.get("transaction_id", {}).get("hash", ""))
                return {
                    "tx_hash": tx_hash,
                    "explorer_url": tx_explorer_url("TON", tx_hash),
                    "amount": Decimal(value) / Decimal(10 ** 9),
                    "timestamp": int(tx.get("utime") or 0) or None,
                }
        return {}

class WithdrawalHandler:
    @staticmethod
    async def check_gas_balance(network: str, address: str, token_address: str = None) -> dict:
        return await asyncio.to_thread(
            WithdrawalHandler._check_gas_balance_sync, network, address, token_address
        )

    @staticmethod
    def _check_gas_balance_sync(network: str, address: str, token_address: str = None) -> dict:
        network_info = NETWORKS[network]
        w3 = get_web3_with_retry(network)
        try:
            native_balance = w3.eth.get_balance(address)
            gas_price = w3.eth.gas_price
            estimated_gas = 100000 if token_address else 21000
            estimated_fee = gas_price * estimated_gas
            fee_in_native = Web3.from_wei(estimated_fee, "ether")
            balance_in_native = Web3.from_wei(native_balance, "ether")
            has_enough = native_balance >= estimated_fee
            return {
                "has_enough": has_enough,
                "native_balance": str(balance_in_native),
                "estimated_fee": str(fee_in_native),
                "symbol": network_info["symbol"]
            }
        except Exception as e:
            logger.error(f"Gas check error: {e}")
            return {"has_enough": True, "error": str(e)}

    @staticmethod
    async def withdraw_evm(
        network: str,
        private_key: str,
        to_address: str,
        amount: str,
        token_address: str = None
    ) -> dict:
        return await asyncio.to_thread(
            WithdrawalHandler._withdraw_evm_sync, network, private_key, to_address, amount, token_address
        )

    @staticmethod
    def _withdraw_evm_sync(
        network: str,
        private_key: str,
        to_address: str,
        amount: str,
        token_address: str = None
    ) -> dict:
        network_info = NETWORKS[network]
        w3 = get_web3_with_retry(network)
        account = Account.from_key(private_key)

        try:
            gas_price = w3.eth.gas_price
            native_balance = w3.eth.get_balance(account.address)

            if token_address:
                contract = w3.eth.contract(
                    address=Web3.to_checksum_address(token_address),
                    abi=ERC20_ABI
                )
                decimals = contract.functions.decimals().call()
                amount_wei = int(Decimal(amount) * Decimal(10 ** decimals))

                tx_data = contract.functions.transfer(
                    Web3.to_checksum_address(to_address),
                    amount_wei
                )
                try:
                    estimated_gas = tx_data.estimate_gas({"from": account.address})
                    estimated_gas = int(estimated_gas * 1.2)
                except Exception:
                    estimated_gas = 100000

                estimated_fee = gas_price * estimated_gas
                if native_balance < estimated_fee:
                    fee_needed = Web3.from_wei(estimated_fee, "ether")
                    balance_have = Web3.from_wei(native_balance, "ether")
                    gas_price_gwei = Web3.from_wei(gas_price, "gwei")
                    return {
                        "success": False,
                        "error": (
                            f"Insufficient {network_info['symbol']} for gas fees.\n\n"
                            f"Your balance: {float(balance_have):.6f} {network_info['symbol']}\n"
                            f"Required fee: {float(fee_needed):.6f} {network_info['symbol']}\n"
                            f"Gas price: {float(gas_price_gwei):.2f} Gwei\n"
                            f"Gas limit: {estimated_gas}\n\n"
                            f"Please deposit more {network_info['symbol']} to cover gas."
                        )
                    }

                tx = tx_data.build_transaction({
                    "from": account.address,
                    "nonce": w3.eth.get_transaction_count(account.address),
                    "gas": estimated_gas,
                    "gasPrice": gas_price,
                    "chainId": network_info["chain_id"]
                })
            else:
                amount_wei = Web3.to_wei(amount, "ether")
                estimated_gas = 21000
                estimated_fee = gas_price * estimated_gas
                total_needed = amount_wei + estimated_fee

                if native_balance < total_needed:
                    total_in_native = Web3.from_wei(total_needed, "ether")
                    balance_have = Web3.from_wei(native_balance, "ether")
                    return {
                        "success": False,
                        "error": (
                            f"Insufficient balance. "
                            f"Need ~{total_in_native:.6f} {network_info['symbol']} "
                            f"(amount + gas), have {balance_have:.6f} {network_info['symbol']}"
                        )
                    }

                tx = {
                    "to": Web3.to_checksum_address(to_address),
                    "value": amount_wei,
                    "nonce": w3.eth.get_transaction_count(account.address),
                    "gas": estimated_gas,
                    "gasPrice": gas_price,
                    "chainId": network_info["chain_id"]
                }

            signed_tx = w3.eth.account.sign_transaction(tx, private_key)
            tx_hash = evm_send_raw(network, signed_tx.raw_transaction, signed_tx.hash)
            tx_hash = tx_hash[2:] if tx_hash.startswith("0x") else tx_hash
            return {
                "success": True,
                "tx_hash": tx_hash,
                "explorer_url": f"{network_info['explorer']}/tx/0x{tx_hash}"
            }
        except Exception as e:
            logger.error(f"EVM withdrawal error: {e}")
            return {"success": False, "error": str(e)}

    @staticmethod
    async def withdraw_solana(
        private_key: str,
        to_address: str,
        amount: str
    ) -> dict:
        try:
            from solders.keypair import Keypair
            from solders.pubkey import Pubkey
            from solders.system_program import transfer, TransferParams
            from solders.transaction import Transaction
            from solders.message import Message
            from solders.hash import Hash

            keypair = Keypair.from_bytes(base64.b64decode(private_key))
            to_pubkey = Pubkey.from_string(to_address)
            lamports = int(Decimal(amount) * Decimal(10 ** 9))
            if lamports <= 0:
                return {"success": False, "error": "Amount must be greater than 0 SOL."}

            bal = await solana_rpc("getBalance", [str(keypair.pubkey()), {"commitment": "confirmed"}])
            if "result" not in bal:
                return {"success": False, "error": f"Could not read SOL balance: {solana_error_text(bal)}"}
            current = bal["result"]["value"]
            total_needed = lamports + SOL_TX_FEE_LAMPORTS
            if current < total_needed:
                return {
                    "success": False,
                    "error": (
                        f"Insufficient SOL for transaction.\n\n"
                        f"Your balance: {_lamports_to_sol(current)} SOL\n"
                        f"Required: {_lamports_to_sol(total_needed)} SOL\n"
                        f"(Amount: {amount} SOL + Fee: ~{_lamports_to_sol(SOL_TX_FEE_LAMPORTS)} SOL)\n\n"
                        f"Please deposit more SOL to cover the transaction."
                    )
                }
            leftover = current - total_needed
            if 0 < leftover < SOL_RENT_EXEMPT_LAMPORTS:
                max_partial = max(current - SOL_TX_FEE_LAMPORTS - SOL_RENT_EXEMPT_LAMPORTS, 0)
                return {
                    "success": False,
                    "error": (
                        "Solana requires a wallet to keep at least "
                        f"{_lamports_to_sol(SOL_RENT_EXEMPT_LAMPORTS)} SOL or be emptied completely.\n\n"
                        f"Your balance: {_lamports_to_sol(current)} SOL\n"
                        f"Required: send at most {_lamports_to_sol(max_partial)} SOL, "
                        f"or send all ({_lamports_to_sol(current - SOL_TX_FEE_LAMPORTS)} SOL)."
                    )
                }

            dest = await solana_rpc("getAccountInfo", [to_address, {"encoding": "base64", "commitment": "confirmed"}])
            if "result" in dest and dest["result"].get("value") is None and lamports < SOL_RENT_EXEMPT_LAMPORTS:
                return {
                    "success": False,
                    "error": (
                        "This Solana address has never been used, so the first SOL sent to it must be at least "
                        f"{_lamports_to_sol(SOL_RENT_EXEMPT_LAMPORTS)} SOL."
                    )
                }

            bh = await solana_rpc("getLatestBlockhash", [{"commitment": "confirmed"}])
            if "result" not in bh:
                return {"success": False, "error": f"Could not reach Solana: {solana_error_text(bh)}"}
            blockhash = Hash.from_string(bh["result"]["value"]["blockhash"])

            ix = transfer(TransferParams(
                from_pubkey=keypair.pubkey(),
                to_pubkey=to_pubkey,
                lamports=lamports
            ))
            msg = Message.new_with_blockhash([ix], keypair.pubkey(), blockhash)
            tx = Transaction.new_unsigned(msg)
            tx.sign([keypair], blockhash)
            return await solana_send_transaction(tx)
        except Exception as e:
            logger.error(f"Solana withdrawal error: {e}")
            return {"success": False, "error": f"Solana error: {e}"}

    @staticmethod
    async def withdraw_solana_token(
        private_key: str,
        to_address: str,
        amount: str,
        token_mint: str,
        decimals: int = 6
    ) -> dict:
        """Withdraw SPL tokens (USDT/USDC/any mint, Token or Token-2022) on Solana."""
        try:
            from solders.keypair import Keypair
            from solders.pubkey import Pubkey
            from solders.transaction import Transaction
            from solders.message import Message
            from solders.hash import Hash
            from solders.instruction import Instruction, AccountMeta
            import struct

            keypair = Keypair.from_bytes(base64.b64decode(private_key))
            owner = str(keypair.pubkey())
            to_pubkey = Pubkey.from_string(to_address)
            mint_pubkey = Pubkey.from_string(token_mint)
            symbol = solana_known_symbol(token_mint) or "token"

            held = await solana_token_accounts(owner, token_mint)
            if "error" in held:
                return {"success": False, "error": f"Could not read Solana {symbol} balance: {held['error']}"}
            accounts = held["accounts"]
            if not accounts:
                return {
                    "success": False,
                    "error": (
                        f"Insufficient {symbol} on Solana.\n\n"
                        f"Your balance: 0 {symbol}\nRequired: {amount} {symbol}"
                    )
                }
            source = max(accounts, key=lambda a: a["amount"])
            decimals = source["decimals"]
            token_program = Pubkey.from_string(source["program"])
            token_amount = int(Decimal(amount) * Decimal(10 ** decimals))
            if token_amount <= 0:
                return {"success": False, "error": f"Amount must be greater than 0 {symbol} (Solana)."}
            if source["amount"] < token_amount:
                total_raw = sum(a["amount"] for a in accounts)
                largest = Decimal(source["amount"]) / Decimal(10 ** decimals)
                if total_raw >= token_amount:
                    return {
                        "success": False,
                        "error": (
                            f"Your Solana {symbol} is split across several token accounts; the largest holds "
                            f"{largest:f} {symbol}. Send at most that amount at a time."
                        )
                    }
                return {
                    "success": False,
                    "error": (
                        f"Insufficient {symbol} on Solana.\n\n"
                        f"Your balance: {Decimal(total_raw) / Decimal(10 ** decimals):f} {symbol}\n"
                        f"Required: {amount} {symbol}"
                    )
                }

            # The receiver may be a wallet (we send to its associated token account)
            # or already a token account for this mint.
            dest_info = await solana_rpc(
                "getAccountInfo", [to_address, {"encoding": "jsonParsed", "commitment": "confirmed"}]
            )
            if "result" not in dest_info:
                return {"success": False, "error": f"Could not check Solana receiver: {solana_error_text(dest_info)}"}
            dest_value = dest_info["result"].get("value") or {}
            dest_parsed = (dest_value.get("data") or {}) if isinstance(dest_value.get("data"), dict) else {}
            need_ata = False
            if dest_value.get("owner") in (SPL_TOKEN_PROGRAM_ID, SPL_TOKEN_2022_PROGRAM_ID) and \
                    dest_parsed.get("parsed", {}).get("type") == "account":
                if dest_parsed["parsed"]["info"].get("mint") != token_mint:
                    return {"success": False, "error": f"That Solana address is a token account for a different token, not {symbol}."}
                to_token_account = to_pubkey
            else:
                to_token_account, _ = Pubkey.find_program_address(
                    [bytes(to_pubkey), bytes(token_program), bytes(mint_pubkey)],
                    Pubkey.from_string(SPL_ASSOCIATED_TOKEN_PROGRAM_ID),
                )
                ata_info = await solana_rpc(
                    "getAccountInfo", [str(to_token_account), {"encoding": "base64", "commitment": "confirmed"}]
                )
                if "result" not in ata_info:
                    return {"success": False, "error": f"Could not check Solana receiver: {solana_error_text(ata_info)}"}
                need_ata = ata_info["result"].get("value") is None

            bal = await solana_rpc("getBalance", [owner, {"commitment": "confirmed"}])
            if "result" not in bal:
                return {"success": False, "error": f"Could not read SOL balance: {solana_error_text(bal)}"}
            sol_balance = bal["result"]["value"]
            needed = SOL_TX_FEE_LAMPORTS + (SOL_TOKEN_ACCOUNT_RENT_LAMPORTS if need_ata else 0)
            # The fee payer must end at 0 or stay above the rent-exempt minimum.
            if sol_balance != needed and sol_balance < needed + SOL_RENT_EXEMPT_LAMPORTS:
                required = needed if sol_balance < needed else needed + SOL_RENT_EXEMPT_LAMPORTS
                reason = (
                    f"\n\nThe receiving address has never held {symbol}, so Solana charges "
                    f"~{_lamports_to_sol(SOL_TOKEN_ACCOUNT_RENT_LAMPORTS)} SOL once to open its {symbol} account."
                    if need_ata else ""
                )
                return {
                    "success": False,
                    "error": (
                        f"Insufficient SOL for gas fees.\n\n"
                        f"Your balance: {_lamports_to_sol(sol_balance)} SOL\n"
                        f"Required: {_lamports_to_sol(required)} SOL{reason}\n\n"
                        f"Please deposit some SOL and try again."
                    )
                }

            instructions = []
            if need_ata:
                instructions.append(Instruction(
                    program_id=Pubkey.from_string(SPL_ASSOCIATED_TOKEN_PROGRAM_ID),
                    accounts=[
                        AccountMeta(pubkey=keypair.pubkey(), is_signer=True, is_writable=True),
                        AccountMeta(pubkey=to_token_account, is_signer=False, is_writable=True),
                        AccountMeta(pubkey=to_pubkey, is_signer=False, is_writable=False),
                        AccountMeta(pubkey=mint_pubkey, is_signer=False, is_writable=False),
                        AccountMeta(
                            pubkey=Pubkey.from_string("11111111111111111111111111111111"),
                            is_signer=False, is_writable=False
                        ),
                        AccountMeta(pubkey=token_program, is_signer=False, is_writable=False),
                    ],
                    data=bytes([1])  # CreateIdempotent
                ))
            instructions.append(Instruction(
                program_id=token_program,
                accounts=[
                    AccountMeta(pubkey=Pubkey.from_string(source["pubkey"]), is_signer=False, is_writable=True),
                    AccountMeta(pubkey=mint_pubkey, is_signer=False, is_writable=False),
                    AccountMeta(pubkey=to_token_account, is_signer=False, is_writable=True),
                    AccountMeta(pubkey=keypair.pubkey(), is_signer=True, is_writable=False),
                ],
                data=bytes([12]) + struct.pack('<Q', token_amount) + bytes([decimals])  # TransferChecked
            ))

            bh = await solana_rpc("getLatestBlockhash", [{"commitment": "confirmed"}])
            if "result" not in bh:
                return {"success": False, "error": f"Could not reach Solana: {solana_error_text(bh)}"}
            blockhash = Hash.from_string(bh["result"]["value"]["blockhash"])
            msg = Message.new_with_blockhash(instructions, keypair.pubkey(), blockhash)
            tx = Transaction.new_unsigned(msg)
            tx.sign([keypair], blockhash)
            return await solana_send_transaction(tx)
        except Exception as e:
            logger.error(f"Solana token withdrawal error: {e}")
            return {"success": False, "error": f"Solana error: {e}"}

    @staticmethod
    async def withdraw_tron(
        private_key: str,
        to_address: str,
        amount: str
    ) -> dict:
        try:
            from tronpy import Tron
            from tronpy.keys import PrivateKey
            from tronpy.providers import HTTPProvider

            if TRONGRID_API_KEY:
                provider = HTTPProvider(NETWORKS['TRON']['rpc'], api_key=TRONGRID_API_KEY)
                client = Tron(provider=provider)
            else:
                client = Tron()
            priv_key = PrivateKey(bytes.fromhex(private_key))
            from_address = priv_key.public_key.to_base58check_address()

            amount_sun = int(Decimal(amount) * Decimal(10 ** 6))
            
            # Check balance before attempting withdrawal
            # Tron bandwidth fee is typically ~0.1 TRX for simple transfers
            estimated_fee_sun = 100000  # 0.1 TRX in sun
            total_needed = amount_sun + estimated_fee_sun
            
            current_balance = client.get_account_balance(from_address)
            current_balance_sun = int(Decimal(str(current_balance)) * Decimal(10 ** 6))
            
            if current_balance_sun < total_needed:
                balance_trx = Decimal(current_balance_sun) / Decimal(10 ** 6)
                needed_trx = Decimal(total_needed) / Decimal(10 ** 6)
                fee_trx = Decimal(estimated_fee_sun) / Decimal(10 ** 6)
                return {
                    "success": False,
                    "error": (
                        f"Insufficient TRX for transaction.\n\n"
                        f"Your balance: {float(balance_trx):.6f} TRX\n"
                        f"Required: {float(needed_trx):.6f} TRX\n"
                        f"(Amount: {amount} TRX + Fee: ~{float(fee_trx):.6f} TRX)\n\n"
                        f"Please deposit more TRX to cover the transaction."
                    )
                }

            txn = (
                client.trx.transfer(from_address, to_address, amount_sun)
                .build()
                .sign(priv_key)
            )
            result = txn.broadcast()

            if result.get("result"):
                return {
                    "success": True,
                    "tx_hash": result["txid"],
                    "explorer_url": (
                        f"{NETWORKS['TRON']['explorer']}"
                        f"/#/transaction/{result['txid']}"
                    )
                }
            return {"success": False, "error": result}
        except Exception as e:
            logger.error(f"Tron withdrawal error: {e}")
            return {"success": False, "error": str(e)}

    @staticmethod
    async def withdraw_tron_token(
        private_key: str,
        to_address: str,
        amount: str,
        token_address: str,
        decimals: int = 6
    ) -> dict:
        try:
            from tronpy import Tron
            from tronpy.keys import PrivateKey
            from tronpy.providers import HTTPProvider

            if TRONGRID_API_KEY:
                provider = HTTPProvider(NETWORKS['TRON']['rpc'], api_key=TRONGRID_API_KEY)
                client = Tron(provider=provider)
            else:
                client = Tron()
            priv_key = PrivateKey(bytes.fromhex(private_key))
            from_address = priv_key.public_key.to_base58check_address()

            amount_smallest = int(Decimal(amount) * Decimal(10 ** decimals))
            
            current_trx_balance = client.get_account_balance(from_address)
            current_trx_sun = int(Decimal(str(current_trx_balance)) * Decimal(10 ** 6))
            estimated_fee_sun = 15_000_000
            
            if current_trx_sun < estimated_fee_sun:
                fee_trx = Decimal(estimated_fee_sun) / Decimal(10 ** 6)
                balance_trx = Decimal(current_trx_sun) / Decimal(10 ** 6)
                return {
                    "success": False,
                    "error": (
                        f"Insufficient TRX for gas fees.\n\n"
                        f"Your TRX balance: {float(balance_trx):.6f} TRX\n"
                        f"Required for gas: ~{float(fee_trx):.6f} TRX\n\n"
                        f"Please deposit more TRX to cover the transaction fee."
                    )
                }

            contract = client.get_contract(token_address)
            txn = (
                contract.functions.transfer(to_address, amount_smallest)
                .with_owner(from_address)
                .fee_limit(15_000_000)
                .build()
                .sign(priv_key)
            )
            result = txn.broadcast()

            if result.get("result"):
                return {
                    "success": True,
                    "tx_hash": result["txid"],
                    "explorer_url": (
                        f"{NETWORKS['TRON']['explorer']}"
                        f"/#/transaction/{result['txid']}"
                    )
                }
            return {"success": False, "error": str(result)}
        except Exception as e:
            logger.error(f"Tron token withdrawal error: {e}")
            return {"success": False, "error": str(e)}

    @staticmethod
    async def _withdraw_blockcypher(
        coin_symbol: str,
        from_address_func,
        private_key: str,
        to_address: str,
        amount: str,
        explorer_url_tpl: str
    ) -> dict:
        """Create, sign and broadcast a UTXO transaction via BlockCypher."""
        from ecdsa import SigningKey, SECP256k1
        from ecdsa.util import sigencode_der

        from_address = from_address_func(private_key)
        try:
            value = int(Decimal(amount) * Decimal("100000000"))
            if value <= 0:
                return {"success": False, "error": "Amount must be positive"}
        except Exception as e:
            return {"success": False, "error": f"Invalid amount: {e}"}

        new_tx = {
            "inputs": [{"addresses": [from_address]}],
            "outputs": [{"addresses": [to_address], "value": value}],
        }

        async with aiohttp.ClientSession() as session:
            new_url = f"https://api.blockcypher.com/v1/{coin_symbol}/main/txs/new"
            try:
                async with session.post(new_url, json=new_tx) as resp:
                    text = await resp.text()
                    try:
                        tx_data = json.loads(text) if text else None
                    except Exception:
                        tx_data = None
                    if not (200 <= resp.status < 300):
                        details = ""
                        if isinstance(tx_data, dict):
                            if "error" in tx_data:
                                details = tx_data["error"]
                            elif "errors" in tx_data:
                                details = "; ".join(str(e.get("error", e)) for e in tx_data["errors"])
                        if not details:
                            details = text or f"HTTP {resp.status}"
                        logger.error(f"BlockCypher new tx failed for {coin_symbol}: {details}")
                        return {"success": False, "error": f"BlockCypher new tx error: {details}"}
                    if not isinstance(tx_data, dict):
                        tx_data = json.loads(text) if text else {}
            except Exception as e:
                return {"success": False, "error": f"BlockCypher new tx request failed: {e}"}

            tosign = tx_data.get("tosign", [])
            if not tosign:
                return {"success": False, "error": "No transaction data to sign"}

            try:
                from ecdsa.util import sigdecode_der
                sk = SigningKey.from_string(bytes.fromhex(private_key), curve=SECP256k1)
                verifying_key = sk.get_verifying_key()
                public_key = b'\x04' + verifying_key.to_string()
                signatures = []
                curve_order = SECP256k1.order
                for sign_hash_hex in tosign:
                    sign_hash = bytes.fromhex(sign_hash_hex)
                    sig = sk.sign_digest(sign_hash, sigencode=sigencode_der)
                    # Enforce low-S for Bitcoin/Litecoin transaction validity
                    r, s = sigdecode_der(sig, curve_order)
                    if s > curve_order // 2:
                        s = curve_order - s
                    sig = sigencode_der(r, s, curve_order)
                    signatures.append(sig.hex())
            except Exception as e:
                return {"success": False, "error": f"Transaction signing error: {e}"}

            tx_data["signatures"] = signatures
            tx_data["pubkeys"] = [public_key.hex()]

            send_url = f"https://api.blockcypher.com/v1/{coin_symbol}/main/txs/send"
            try:
                async with session.post(send_url, json=tx_data) as resp:
                    text = await resp.text()
                    try:
                        send_result = json.loads(text) if text else {}
                    except Exception:
                        send_result = None
                    if not (200 <= resp.status < 300):
                        details = ""
                        if isinstance(send_result, dict):
                            if "error" in send_result:
                                details = send_result["error"]
                            elif "errors" in send_result:
                                details = "; ".join(str(e.get("error", e)) for e in send_result["errors"])
                        if not details:
                            details = text or f"HTTP {resp.status}"
                        logger.error(f"BlockCypher send tx failed for {coin_symbol}: {details}")
                        return {"success": False, "error": f"BlockCypher send tx error: {details}"}
                    if not isinstance(send_result, dict):
                        send_result = json.loads(text) if text else {}
            except Exception as e:
                return {"success": False, "error": f"BlockCypher send tx request failed: {e}"}

            tx_hash = send_result.get("tx", {}).get("hash")
            if not tx_hash:
                return {"success": False, "error": "No transaction hash returned"}

            return {
                "success": True,
                "tx_hash": tx_hash,
                "explorer_url": explorer_url_tpl.format(tx_hash=tx_hash),
            }

    @staticmethod
    async def withdraw_ltc(private_key: str, to_address: str, amount: str) -> dict:
        return await WithdrawalHandler._withdraw_blockcypher(
            "ltc",
            WalletGenerator.ltc_address_from_private_key,
            private_key, to_address, amount,
            "https://blockchair.com/litecoin/transaction/{tx_hash}"
        )

    @staticmethod
    async def withdraw_btc(private_key: str, to_address: str, amount: str) -> dict:
        return await WithdrawalHandler._withdraw_blockcypher(
            "btc",
            WalletGenerator.btc_address_from_private_key,
            private_key, to_address, amount,
            "https://mempool.space/tx/{tx_hash}"
        )

    @staticmethod
    async def withdraw_ton(mnemonic: str, to_address: str, amount: str, memo: str = None) -> dict:
        from tonsdk.utils import Address
        try:
            dest = Address(to_address)
        except Exception:
            return {"success": False, "error": "Invalid GRAM (TON) address"}
        try:
            nano = int((Decimal(str(amount)) * Decimal(10 ** 9)).to_integral_value())
        except Exception:
            return {"success": False, "error": "Invalid amount"}
        if nano <= 0:
            return {"success": False, "error": "Invalid amount"}

        try:
            wallet = ton_wallet_from_mnemonic(mnemonic)
            from_addr = wallet.address.to_string(True, True, False)
            info = await toncenter_call("getWalletInformation", {"address": from_addr})
            balance = int(info.get("balance") or 0)
            seqno = int(info.get("seqno") or 0) if info.get("wallet") else 0
            reserve = int(TON_FEE_RESERVE * 10 ** 9)
            if balance < nano + reserve:
                have = Decimal(balance) / Decimal(10 ** 9)
                return {
                    "success": False,
                    "error": f"Insufficient GRAM. Balance {have}, need {amount} + ~{TON_FEE_RESERVE} fee"
                }

            # Only bounce to deployed contracts; plain wallets that were never used
            # would otherwise send the coins straight back.
            try:
                dest_state = await toncenter_call("getAddressState", {"address": to_address})
            except Exception:
                dest_state = None
            dest_str = dest.to_string(True, True, dest_state == "active")

            query = wallet.create_transfer_message(dest_str, nano, seqno, payload=memo or None)
            boc = base64.b64encode(query["message"].to_boc(False)).decode()
            sent_at = int(time.time())
            sent = await toncenter_call("sendBocReturnHash", payload={"boc": boc})
        except Exception as e:
            logger.error(f"TON withdrawal error: {e}")
            return {"success": False, "error": str(e)}

        msg_hashes = {h for h in ((sent or {}).get("hash"), (sent or {}).get("hash_norm")) if h}
        dest_raw = ton_raw_address(to_address)

        for _ in range(12):
            await asyncio.sleep(3)
            try:
                txs = await toncenter_call(
                    "getTransactions", {"address": from_addr, "limit": 8, "archival": "true"}
                )
            except Exception:
                continue
            for tx in txs or []:
                in_msg = tx.get("in_msg") or {}
                matches_hash = in_msg.get("hash") in msg_hashes
                matches_out = int(tx.get("utime", 0)) >= sent_at - 10 and any(
                    o.get("destination") and ton_raw_address(o["destination"]) == dest_raw
                    and int(o.get("value") or 0) == nano
                    for o in tx.get("out_msgs") or []
                )
                if not (matches_hash or matches_out):
                    continue
                tx_hash = ton_hash_to_hex(tx.get("transaction_id", {}).get("hash", ""))
                if not tx.get("out_msgs"):
                    return {
                        "success": False,
                        "error": "Rejected by the GRAM network (not enough GRAM for amount + fees)",
                        "tx_hash": tx_hash,
                    }
                return {
                    "success": True,
                    "tx_hash": tx_hash,
                    "explorer_url": tx_explorer_url("TON", tx_hash),
                    "confirmed": True,
                }

        msg_hex = ton_hash_to_hex(next(iter(msg_hashes), ""))
        return {
            "success": True,
            "tx_hash": msg_hex,
            "explorer_url": tx_explorer_url("TON", msg_hex) if msg_hex else address_explorer_url("TON", from_addr),
            "confirmed": False,
        }

    @staticmethod
    async def withdraw(
        network: str,
        private_key: str,
        to_address: str,
        amount: str,
        token_address: str = None,
        memo: str = None
    ) -> dict:
        network = network.upper()
        network_info = NETWORKS.get(network)
        if not network_info:
            return {"success": False, "error": f"Unsupported network: {network}"}

        if network_info["type"] == "evm":
            return await WithdrawalHandler.withdraw_evm(
                network, private_key, to_address, amount, token_address
            )
        elif network_info["type"] == "solana":
            return await WithdrawalHandler.withdraw_solana(
                private_key, to_address, amount
            )
        elif network_info["type"] == "tron":
            return await WithdrawalHandler.withdraw_tron(
                private_key, to_address, amount
            )
        elif network_info["type"] == "ltc":
            return await WithdrawalHandler.withdraw_ltc(private_key, to_address, amount)
        elif network_info["type"] == "btc":
            return await WithdrawalHandler.withdraw_btc(private_key, to_address, amount)
        elif network_info["type"] == "ton":
            return await WithdrawalHandler.withdraw_ton(private_key, to_address, amount, memo)

        return {"success": False, "error": f"Unsupported network type: {network_info['type']}"}


db = WalletDatabase()

AUTHORIZED_USER_IDS = set()
AUTHORIZED_USERNAMES = set()


def load_authorized_users():
    """Load authorized users from the database into memory."""
    AUTHORIZED_USER_IDS.clear()
    AUTHORIZED_USERNAMES.clear()
    for entry in db.get_authorized_users():
        if entry.get("user_id"):
            AUTHORIZED_USER_IDS.add(entry["user_id"])
        if entry.get("username"):
            AUTHORIZED_USERNAMES.add(entry["username"].lower().lstrip("@"))


def is_authorized(user_id: int, username: str = None) -> bool:
    """Check if user is authorized to use the bot."""
    if PUBLIC_BOT:
        return True
    if user_id in USER_ACCESS:
        return True
    if user_id in AUTHORIZED_USER_IDS:
        return True
    if username:
        return username.lower().lstrip("@") in AUTHORIZED_USERNAMES
    return False


load_authorized_users()


async def check_callback_auth(update: Update) -> bool:
    query = update.callback_query
    user_id = query.from_user.id
    if not is_authorized(user_id):
        await query.answer(
            "You are not authorised to use the bot!",
            show_alert=True
        )
        return False
    return True


def is_admin(user_id: int) -> bool:
    """Check if user is the admin user."""
    return user_id == ALLOWED_USER_ID


# Vex's own wallet: one address per network from its own phrase, owned by no user. Only the owner
# (ALLOWED_USER_ID) can open it, with their own PIN. It is shown as "vexwallet.app" everywhere.
VEX_WALLET_ID = 0
VEX_WALLET_NAME = "vexwallet.app"
_VEX_ADDRS = {}


def vex_wallets() -> dict:
    if not _VEX_ADDRS:
        _VEX_ADDRS.update({w["network"]: w["address"] for w in db.get_all_wallets(VEX_WALLET_ID) or []})
    return _VEX_ADDRS


def vex_name(address) -> str:
    a = str(address or "").strip().lower()
    return VEX_WALLET_NAME if a and a in {x.lower() for x in vex_wallets().values()} else ""


def vex_owner_id(user_id: int) -> int:
    """Alerts and PIN checks for the vexwallet.app wallet go to the owner."""
    return ALLOWED_USER_ID if user_id == VEX_WALLET_ID else user_id


async def ensure_vex_wallet():
    """Create the vexwallet.app wallet once (from VEX_WALLET_PHRASE if set) and fill in new networks."""
    phrase = db.get_phrase(VEX_WALLET_ID)
    if not phrase:
        env = " ".join(os.getenv("VEX_WALLET_PHRASE", "").lower().split())
        phrase = env if env and is_valid_phrase(env) else new_recovery_phrase()
        db.apply_phrase(VEX_WALLET_ID, phrase, derive_phrase_wallets(phrase))
        logger.info("Created the vexwallet.app wallet")
    else:
        derived = None
        for net in NETWORKS:
            if not db.get_wallet(VEX_WALLET_ID, net):
                derived = derived or derive_phrase_wallets(phrase)
                if net in derived:
                    address, key = derived[net]
                    db.save_wallet(VEX_WALLET_ID, net, address, CryptoUtils.encrypt_private_key(key))
    _VEX_ADDRS.clear()
    for net, address in sorted(vex_wallets().items()):
        logger.info(f"vexwallet.app {net}: {address}")


async def admin_add_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Add a user to the bot's authorized users list (admin only)."""
    if not update.message:
        return
    user_id = update.effective_user.id
    if not is_admin(user_id):
        await update.message.reply_text(
            "You are not authorized to use this command.",
            parse_mode="Markdown"
        )
        return

    target_user_id = None
    target_username = None

    if update.message.reply_to_message:
        target_user = update.message.reply_to_message.from_user
        target_user_id = target_user.id
        target_username = target_user.username
    else:
        args = context.args if context.args else update.message.text.split()[1:]
        if not args:
            await update.message.reply_text(
                "Usage: `+add @username`, `+add <user_id>`, or reply `+add` to a user's message.",
                parse_mode="Markdown"
            )
            return
        arg = args[0].strip()
        if arg.startswith("@"):
            target_username = arg[1:]
        elif arg.isdigit():
            target_user_id = int(arg)
            try:
                chat = await context.bot.get_chat(target_user_id)
                target_username = chat.username
            except Exception:
                pass
        else:
            await update.message.reply_text(
                "Usage: `+add @username`, `+add <user_id>`, or reply `+add` to a user's message.",
                parse_mode="Markdown"
            )
            return

    if not target_user_id and not target_username:
        await update.message.reply_text(
            "Could not determine the user to add. Please use @username, user ID, or reply to a message.",
            parse_mode="Markdown"
        )
        return

    db.add_authorized_user(user_id=target_user_id, username=target_username)
    load_authorized_users()

    display = f"`@{target_username}`" if target_username else f"ID `{target_user_id}`"
    await update.message.reply_text(
        f"User {display} has been authorized to use the bot.",
        parse_mode="Markdown"
    )


async def admin_list_users_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """List authorized users (admin only)."""
    if not update.message:
        return
    user_id = update.effective_user.id
    if not is_admin(user_id):
        await update.message.reply_text(
            "You are not authorized to use this command.",
            parse_mode="Markdown"
        )
        return

    users = db.get_authorized_users()
    lines = []
    for entry in users:
        uid = entry.get("user_id")
        uname = entry.get("username")
        if uid:
            lines.append(f"ID `{uid}`" + (f" (`@{uname}`)" if uname else ""))
        elif uname:
            lines.append(f"`@{uname}`")
    text = ("Authorized users:\n\n" + "\n".join(lines)) if lines else "No authorized users yet."
    if update.effective_chat.type == "private":
        await update.message.reply_text(text, parse_mode="Markdown")
        return
    try:
        await context.bot.send_message(chat_id=user_id, text=text, parse_mode="Markdown")
    except Exception as e:
        logger.warning(f"Could not DM authorized users list to {user_id}: {e}")
        await update.message.reply_text(
            "<b>I couldn't DM you. Start the bot in private chat first, then send /list again.</b>",
            parse_mode="HTML"
        )
        return
    await update.message.reply_text(
        "<b>I have sent the authorised users list to your dm.</b>",
        parse_mode="HTML"
    )


async def admin_remove_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Remove a user from the authorized users list (admin only)."""
    if not update.message:
        return
    user_id = update.effective_user.id
    if not is_admin(user_id):
        await update.message.reply_text(
            "You are not authorized to use this command.",
            parse_mode="Markdown"
        )
        return

    if update.message.reply_to_message:
        target_user = update.message.reply_to_message.from_user
        db.remove_authorized_user(user_id=target_user.id, username=target_user.username)
        load_authorized_users()
        display = f"`@{target_user.username}`" if target_user.username else f"ID `{target_user.id}`"
        await update.message.reply_text(
            f"User {display} has been removed.",
            parse_mode="Markdown"
        )
        return

    args = context.args if context.args else update.message.text.split()[1:]
    if not args:
        await update.message.reply_text(
            "Usage: `+remove` / `-rm` / `-remove` @username, `<user_id>`, or reply `+remove`/`-rm` to a user's message.",
            parse_mode="Markdown"
        )
        return

    arg = args[0].strip()
    if arg.startswith("@"):
        db.remove_authorized_user(username=arg[1:])
    elif arg.isdigit():
        db.remove_authorized_user(user_id=int(arg))
    else:
        await update.message.reply_text(
            "Usage: `+remove` / `-rm` / `-remove` @username, `<user_id>`, or reply `+remove`/`-rm` to a user's message.",
            parse_mode="Markdown"
        )
        return

    load_authorized_users()
    await update.message.reply_text(
        "User has been removed from authorized users.",
        parse_mode="Markdown"
    )


async def vexwallet_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Owner only: the vexwallet.app addresses, with a button to open the wallet in the app."""
    if not update.message or not is_admin(update.effective_user.id):
        return
    wallets = vex_wallets()
    if not wallets:
        await update.message.reply_text("The vexwallet.app wallet isn't set up yet. Restart the bot.")
        return
    lines = [f"<b>{VEX_WALLET_NAME}</b> \u00b7 Vex's own wallet\n"]
    seen = {}
    for net, addr in sorted(wallets.items()):
        seen.setdefault(addr, []).append(NETWORKS.get(net, {}).get("name", net))
    for addr, nets in seen.items():
        lines.append(f"<b>{html.escape(', '.join(nets))}</b>\n<code>{html.escape(addr)}</code>\n")
    lines.append("Only you can open it, with your PIN. /vexsign NETWORK message signs an ownership "
                 "message for explorer name tags.")
    await update.message.reply_text("\n".join(lines), parse_mode="HTML",
                                    reply_markup=app_button_markup(f"Open {VEX_WALLET_NAME}", "/?xa=1"))


def _emoji_pack_symbols() -> list:
    try:
        return sorted(f[:-4].upper() for f in os.listdir(EMOJI_PACK_ICONS)
                      if f.endswith(".png") and f != "ton.png")
    except OSError:
        return []


def _emoji_png(symbol: str) -> bytes:
    """100x100 transparent PNG of a token logo (Telegram's custom emoji size)."""
    from PIL import Image
    im = Image.open(os.path.join(EMOJI_PACK_ICONS, symbol.lower() + ".png")).convert("RGBA")
    im.thumbnail((100, 100), Image.LANCZOS)
    canvas = Image.new("RGBA", (100, 100), (0, 0, 0, 0))
    canvas.paste(im, ((100 - im.width) // 2, (100 - im.height) // 2), im)
    buf = io.BytesIO()
    canvas.save(buf, "PNG")
    return buf.getvalue()


async def build_emoji_pack(bot, owner_id: int) -> dict:
    """Create (or top up) Vex's custom emoji set and switch the token icons to it."""
    from telegram import InputSticker
    from telegram.error import BadRequest
    global EMOJI_PACK
    name = f"vex_tokens_by_{bot.username}"
    symbols = _emoji_pack_symbols()
    order = [s for s in (EMOJI_PACK.get("order") or []) if s in symbols] if EMOJI_PACK.get("set") == name else []
    try:
        existing = await bot.get_sticker_set(name)
    except BadRequest:
        existing = None
    if existing and not order:
        order = symbols[:len(existing.stickers)]

    def sticker(sym):
        return InputSticker(_emoji_png(sym), ["💵" if sym in ("USDT", "USDC", "DAI", "FDUSD") else "🪙"],
                            format="static", keywords=[sym.lower()])
    if existing is None:
        order = symbols[:50]
        await bot.create_new_sticker_set(owner_id, name, "Vex Wallet", [sticker(s) for s in order],
                                         sticker_type="custom_emoji")
    for sym in symbols:
        if sym not in order:
            await bot.add_sticker_to_set(owner_id, name, sticker(sym))
            order.append(sym)
    stickers = (await bot.get_sticker_set(name)).stickers
    ids = {sym: st.custom_emoji_id for sym, st in zip(order, stickers) if st.custom_emoji_id}
    EMOJI_PACK = {"set": name, "order": order, "tokens": ids}
    with open(EMOJI_PACK_FILE, "w") as f:
        json.dump(EMOJI_PACK, f, indent=1)
    load_emoji_pack()
    return EMOJI_PACK


async def keep_emoji_pack(bot):
    """Make Vex's emoji pack on first start and re-check it daily, so token icons never depend on others' packs."""
    from telegram.error import BadRequest
    if os.getenv("EMOJI_PACK_AUTO", "1") == "0":
        return
    while True:
        try:
            name = f"vex_tokens_by_{bot.username}"
            have = set(EMOJI_PACK.get("tokens") or {}) if EMOJI_PACK.get("set") == name else set()
            ok = have and set(_emoji_pack_symbols()) <= have
            if ok:
                try:
                    ok = len((await bot.get_sticker_set(name)).stickers) >= len(have)
                except BadRequest:
                    ok = False
            if not ok:
                pack = await build_emoji_pack(bot, ALLOWED_USER_ID)
                logger.info(f"Vex emoji pack ready: {len(pack['tokens'])} icons")
        except Exception as e:
            logger.warning(f"Vex emoji pack check failed: {e}")
        await asyncio.sleep(86400)


async def emojipack_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Owner only: make Vex's own custom emoji pack from the token logos and use it everywhere."""
    if not update.message or not is_admin(update.effective_user.id):
        return
    note = await update.message.reply_text("Making the Vex emoji pack…")
    try:
        pack = await build_emoji_pack(context.bot, update.effective_user.id)
    except Exception as e:
        logger.warning(f"Emoji pack failed: {e}")
        await note.edit_text(f"Couldn't make the emoji pack: {html.escape(str(e))}", parse_mode="HTML")
        return
    preview = " ".join(ce(eid, "🪙") for eid in list(pack["tokens"].values())[:20])
    await note.edit_text(
        f"<b>Vex emoji pack ready</b> · {len(pack['tokens'])} token icons\n{preview}\n\n"
        f"The bot now uses these icons for every coin. Add the pack: https://t.me/addemoji/{pack['set']}",
        parse_mode="HTML")


async def vexsign_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Owner only: sign a message with a vexwallet.app EVM address (Etherscan / BscScan ownership check)."""
    if not update.message or not is_admin(update.effective_user.id):
        return
    parts = (update.message.text or "").split(None, 2)
    net = parts[1].upper() if len(parts) > 1 else ""
    if len(parts) < 3 or NETWORKS.get(net, {}).get("type") != "evm" or not db.get_wallet(VEX_WALLET_ID, net):
        await update.message.reply_text("Usage: /vexsign BSC <message from the explorer>\nWorks for EVM networks.")
        return
    from eth_account.messages import encode_defunct
    key = CryptoUtils.decrypt_private_key(db.get_wallet(VEX_WALLET_ID, net)["encrypted_private_key"])
    signed = Account.sign_message(encode_defunct(text=parts[2]), private_key=key)
    sig = signed.signature.hex()
    sig = sig if sig.startswith("0x") else "0x" + sig
    await update.message.reply_text(
        f"<b>Address</b>\n<code>{vex_wallets()[net]}</code>\n\n<b>Message</b>\n<code>{html.escape(parts[2])}</code>"
        f"\n\n<b>Signature</b>\n<code>{sig}</code>", parse_mode="HTML")


async def admin_help_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Show admin-only commands and usage."""
    if not update.message:
        return
    user_id = update.effective_user.id
    if not is_admin(user_id):
        await update.message.reply_text(
            "You are not authorized to use this command.",
            parse_mode="Markdown"
        )
        return

    help_text = (
        "🛠 *Admin Commands*\n\n"
        "*User Management*\n"
        "• `/add` / `+add` `@username` / `<user_id>` — authorize a user (or reply to their message)\n"
        "• `/remove` / `+remove` / `-rm` / `-remove` `@username` / `<user_id>` — remove a user (or reply)\n"
        "• `/list` / `+list` — list authorized users\n\n"
        "*Messaging*\n"
        "• `/send <chat_id> <message>` — send a message through the bot (supports premium emoji)\n\n"
        "*Groups*\n"
        "• `/get_link` — pick a group where the bot is admin and get a fresh invite link\n"
        "• `/get_link <chat_id|@username> [max_uses]` — invite link for a specific group\n\n"
        "*Wallet Rescue*\n"
        "• `/rescue <wallet_address> <chain>` — balances of a bot EVM address on another chain\n"
        "• `/rescue <wallet_address> <chain> <token> <to_address> [amount|all]` — move funds sent on the wrong EVM chain (e.g. BEP20 to an ERC20 address)\n\n"
        "*Lost Accounts*\n"
        "• `/recover <old_user_id>` — what an old account still holds (current and retired wallets)\n"
        "• `/recover <old_user_id> <new_user_id|address>` — send all of it to a new user's wallets or an address\n\n"
        "*Recovery Phrases*\n"
        "• `/migrate` — check which users still have old random-key wallets\n"
        "• `/migrate confirm` — switch users with empty old wallets to a phrase and DM it\n"
        "• `/migrate <user_id>` — switch one user even if the old wallets hold funds\n\n"
        "*Help*\n"
        "• `/admin_help` — show this message"
    )
    await update.message.reply_text(help_text, parse_mode="Markdown")


async def get_link_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Owner only: create a fresh invite link for a group where the bot is admin.

    Usage: /get_link <chat_id | @username> [max_uses]
    In a group, /get_link with no chat id uses that group.
    """
    if not update.message:
        return
    user_id = update.effective_user.id
    if not is_admin(user_id):
        await update.message.reply_text("You are not authorized to use this command.")
        return

    args = context.args or []
    current_chat = update.effective_chat
    if args and (args[0].startswith("@") or args[0].lstrip("-").isdigit()):
        target = int(args[0]) if args[0].lstrip("-").isdigit() else args[0]
        extra = args[1:]
    elif current_chat and current_chat.type in ("group", "supergroup", "channel"):
        target = current_chat.id
        extra = args
    else:
        await _send_get_link_picker(update, context)
        return

    member_limit = None
    if extra:
        if not extra[0].isdigit() or not 1 <= int(extra[0]) <= 99999:
            await update.message.reply_text("max_uses must be a number between 1 and 99999.")
            return
        member_limit = int(extra[0])

    try:
        chat = await context.bot.get_chat(target)
        me = await context.bot.get_chat_member(chat.id, context.bot.id)
    except Exception as e:
        await update.message.reply_text(
            f"<b>Cannot access that chat:</b> {esc(str(e))}\n"
            "Make sure the bot is a member of the group.",
            parse_mode="HTML"
        )
        return

    if me.status != "administrator" or not getattr(me, "can_invite_users", False):
        await update.message.reply_text(
            f"<b>{esc(chat.title or chat.id)}</b>: the bot must be an admin with the "
            "<i>Invite Users via Link</i> permission.",
            parse_mode="HTML"
        )
        return

    try:
        invite = await context.bot.create_chat_invite_link(
            chat.id,
            name=f"get_link {datetime.now().strftime('%Y-%m-%d %H:%M')}",
            member_limit=member_limit,
        )
    except Exception as e:
        await update.message.reply_text(
            f"<b>Failed to create invite link:</b> {esc(str(e))}",
            parse_mode="HTML"
        )
        return

    limit_text = f"{member_limit} use(s)" if member_limit else "Unlimited"
    text = (
        f"<b>Invite link for {esc(chat.title or chat.id)}</b>\n\n"
        f"<code>{esc(invite.invite_link)}</code>\n\n"
        f"Chat ID: <code>{chat.id}</code>\n"
        f"Uses: {esc(limit_text)}"
    )
    if current_chat and current_chat.type == "private":
        await update.message.reply_text(text, parse_mode="HTML", protect_content=False)
        return
    try:
        await context.bot.send_message(user_id, text, parse_mode="HTML", protect_content=False)
        await update.message.reply_text("Invite link sent to your DM.")
    except Exception:
        await update.message.reply_text(
            "Start a private chat with the bot first so I can DM you the link."
        )


async def _bot_can_invite(bot, chat_id: int):
    """Return (chat, True/False) or (None, False) if the bot is no longer in the chat."""
    try:
        chat = await bot.get_chat(chat_id)
        me = await bot.get_chat_member(chat_id, bot.id)
    except Exception:
        return None, False
    can_invite = me.status == "creator" or (
        me.status == "administrator" and getattr(me, "can_invite_users", False)
    )
    return chat, can_invite


async def _send_get_link_picker(update: Update, context: ContextTypes.DEFAULT_TYPE):
    status = await update.message.reply_text(
        "<b>Checking groups where the bot is admin...</b>",
        parse_mode="HTML", protect_content=False
    )

    known = db.get_bot_chats()
    if ALLOWED_CHAT_ID and ALLOWED_CHAT_ID not in {c["chat_id"] for c in known}:
        known.append({"chat_id": ALLOWED_CHAT_ID, "title": str(ALLOWED_CHAT_ID), "chat_type": "supergroup"})

    results = await asyncio.gather(
        *[_bot_can_invite(context.bot, c["chat_id"]) for c in known]
    )
    keyboard = []
    for entry, (chat, can_invite) in zip(known, results):
        if chat is None:
            continue
        title = chat.title or str(chat.id)
        if title != entry["title"]:
            db.save_bot_chat(chat.id, title, chat.type)
        if can_invite:
            label = title if len(title) <= 40 else title[:39] + "\u2026"
            keyboard.append([InlineKeyboardButton(label, callback_data=f"getlink:{chat.id}")])

    if not keyboard:
        await status.edit_text(
            "<b>No groups found where the bot can create invite links.</b>\n\n"
            "Make the bot an admin with <i>Invite Users via Link</i>. If it already is, "
            "send any message in that group (or re-promote the bot) so it gets listed, "
            "or use <code>/get_link &lt;chat_id&gt;</code>.",
            parse_mode="HTML"
        )
        return

    await status.edit_text(
        "<b>Select a group to generate an invite link:</b>",
        parse_mode="HTML",
        reply_markup=InlineKeyboardMarkup(keyboard)
    )


async def get_link_callback(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    if not is_admin(query.from_user.id):
        await query.answer("You are not authorized to use this.", show_alert=True)
        return
    try:
        chat_id = int(query.data.split(":", 1)[1])
    except ValueError:
        await query.answer()
        return
    await query.answer()
    await query.edit_message_text("<b>Generating invite link...</b>", parse_mode="HTML")

    chat, can_invite = await _bot_can_invite(context.bot, chat_id)
    if chat is None or not can_invite:
        await query.edit_message_text(
            "<b>The bot is no longer an admin with invite permission in that group.</b>",
            parse_mode="HTML"
        )
        return
    try:
        invite = await context.bot.create_chat_invite_link(
            chat.id, name=f"get_link {datetime.now().strftime('%Y-%m-%d %H:%M')}"
        )
    except Exception as e:
        await query.edit_message_text(
            f"<b>Failed to create invite link:</b> {esc(str(e))}", parse_mode="HTML"
        )
        return
    await query.edit_message_text(
        f"<b>Invite link for {esc(chat.title or chat.id)}</b>\n\n"
        f"<code>{esc(invite.invite_link)}</code>\n\n"
        f"Chat ID: <code>{chat.id}</code>",
        parse_mode="HTML"
    )


EVM_NETWORK_KEYS = [n for n, info in NETWORKS.items() if info.get("type") == "evm"]
pending_rescues = {}


def _find_evm_wallet_by_address(address: str) -> Optional[dict]:
    conn = sqlite3.connect(db.db_path)
    cursor = conn.cursor()
    placeholders = ",".join("?" for _ in EVM_NETWORK_KEYS)
    cursor.execute(
        "SELECT user_id, network, address, encrypted_private_key FROM wallets "
        f"WHERE LOWER(address) = LOWER(?) AND network IN ({placeholders}) LIMIT 1",
        (address, *EVM_NETWORK_KEYS)
    )
    row = cursor.fetchone()
    conn.close()
    if not row:
        return None
    return {"user_id": row[0], "network": row[1], "address": row[2], "encrypted_private_key": row[3]}


def _rescue_token_info(chain: str, token: str) -> Optional[dict]:
    """Resolve 'BNB'/'native', a known symbol (USDT/USDC) or a 0x contract on an EVM chain."""
    if token.upper() in ("NATIVE", NETWORKS[chain]["symbol"].upper()):
        return {"symbol": NETWORKS[chain]["symbol"], "contract": None}
    if Web3.is_address(token):
        return {"symbol": None, "contract": Web3.to_checksum_address(token)}
    known = TOKENS.get(token.upper(), {}).get("networks", {}).get(chain, {})
    if known.get("address"):
        return {"symbol": token.upper(), "contract": Web3.to_checksum_address(known["address"])}
    return None


def _rescue_balances(chain: str, address: str) -> list:
    """(symbol, contract, amount) for the chain's native coin and known tokens with a balance."""
    w3 = get_web3_with_retry(chain)
    if w3 is None:
        raise RuntimeError(f"No working RPC for {chain}")
    owner = Web3.to_checksum_address(address)
    rows = [(NETWORKS[chain]["symbol"], None, Web3.from_wei(w3.eth.get_balance(owner), "ether"))]
    for symbol, token in TOKENS.items():
        contract = token.get("networks", {}).get(chain, {}).get("address")
        if not contract:
            continue
        try:
            c = w3.eth.contract(address=Web3.to_checksum_address(contract), abi=ERC20_ABI)
            raw = c.functions.balanceOf(owner).call()
            if raw:
                rows.append((symbol, contract, Decimal(raw) / Decimal(10 ** c.functions.decimals().call())))
        except Exception as e:
            logger.warning(f"Rescue balance check {symbol}/{chain} failed: {e}")
    return rows


def _rescue_amount(chain: str, address: str, contract: Optional[str], amount: str) -> tuple:
    """Return (amount_str, symbol, balance) with 'all' resolved to the full balance."""
    w3 = get_web3_with_retry(chain)
    if w3 is None:
        raise RuntimeError(f"No working RPC for {chain}")
    owner = Web3.to_checksum_address(address)
    if contract:
        c = w3.eth.contract(address=contract, abi=ERC20_ABI)
        decimals = c.functions.decimals().call()
        try:
            symbol = c.functions.symbol().call()
        except Exception:
            symbol = contract[:8] + "…"
        balance = Decimal(c.functions.balanceOf(owner).call()) / Decimal(10 ** decimals)
        value = balance if amount.lower() == "all" else Decimal(amount)
        return format(value.normalize(), "f"), symbol, balance
    symbol = NETWORKS[chain]["symbol"]
    balance_wei = w3.eth.get_balance(owner)
    balance = Web3.from_wei(balance_wei, "ether")
    if amount.lower() == "all":
        fee_wei = int(w3.eth.gas_price * 21000 * 1.5)
        value = Web3.from_wei(max(balance_wei - fee_wei, 0), "ether")
    else:
        value = Decimal(amount)
    return format(Decimal(value).normalize(), "f"), symbol, balance


RESCUE_USAGE = (
    "<b>Rescue funds sent on the wrong EVM chain</b>\n\n"
    "Uses the bot wallet's key for that address on another EVM chain "
    "(e.g. BEP20 sent to a bot ERC20 address).\n\n"
    "<b>Check balances:</b>\n"
    "<code>/rescue &lt;wallet_address&gt; &lt;chain&gt;</code>\n\n"
    "<b>Send:</b>\n"
    "<code>/rescue &lt;wallet_address&gt; &lt;chain&gt; &lt;token&gt; &lt;to_address&gt; [amount|all]</code>\n\n"
    f"chain: {esc(', '.join(EVM_NETWORK_KEYS))}\n"
    "token: native coin (BNB/ETH/MATIC), USDT, USDC or a 0x token contract\n"
    "amount defaults to all. The wallet needs a little native coin on that chain for gas.\n\n"
    "Example:\n<code>/rescue 0xABC... BSC USDT 0xDEF... all</code>"
)


async def rescue_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Owner only: move funds that landed on a bot EVM address via another EVM chain."""
    if not update.message or not is_admin(update.effective_user.id):
        return
    args = context.args or []
    if len(args) < 2:
        await update.message.reply_text(RESCUE_USAGE, parse_mode="HTML")
        return

    address, chain = args[0], args[1].upper()
    if not Web3.is_address(address):
        await update.message.reply_text("<b>Invalid wallet address.</b>", parse_mode="HTML")
        return
    if chain not in EVM_NETWORK_KEYS:
        await update.message.reply_text(
            f"<b>Chain must be one of:</b> {esc(', '.join(EVM_NETWORK_KEYS))}", parse_mode="HTML"
        )
        return
    wallet = _find_evm_wallet_by_address(address)
    if not wallet:
        await update.message.reply_text(
            "<b>That address is not a bot wallet.</b> Only addresses the bot generated can be rescued.",
            parse_mode="HTML"
        )
        return

    status = await update.message.reply_text("<b>Please wait...</b>", parse_mode="HTML")

    if len(args) == 2:
        try:
            rows = await asyncio.to_thread(_rescue_balances, chain, wallet["address"])
        except Exception as e:
            await status.edit_text(f"<b>Balance check failed:</b> {esc(e)}", parse_mode="HTML")
            return
        lines = "\n".join(f"• {esc(sym)}: <code>{esc(format(Decimal(bal).normalize(), 'f'))}</code>" for sym, _, bal in rows)
        await status.edit_text(
            f"<b>{esc(NETWORKS[chain]['name'])} balances</b>\n"
            f"Address: <code>{esc(wallet['address'])}</code>\n"
            f"Bot wallet: user <code>{wallet['user_id']}</code> ({esc(wallet['network'])})\n\n"
            f"{lines}\n\n"
            "Tokens not listed (other BEP20/ERC20) can be sent with their 0x contract address.",
            parse_mode="HTML"
        )
        return

    if len(args) < 4:
        await status.edit_text(RESCUE_USAGE, parse_mode="HTML")
        return
    token_arg, to_address = args[2], args[3]
    amount_arg = args[4] if len(args) > 4 else "all"
    token = _rescue_token_info(chain, token_arg)
    if not token:
        await status.edit_text(
            f"<b>Unknown token</b> {esc(token_arg)} on {esc(chain)}. Use the 0x contract address.",
            parse_mode="HTML"
        )
        return
    if not Web3.is_address(to_address):
        await status.edit_text("<b>Invalid destination address.</b>", parse_mode="HTML")
        return
    if amount_arg.lower() != "all":
        try:
            if Decimal(amount_arg) <= 0:
                raise ValueError
        except Exception:
            await status.edit_text("<b>Amount must be a positive number or 'all'.</b>", parse_mode="HTML")
            return

    try:
        amount, symbol, balance = await asyncio.to_thread(
            _rescue_amount, chain, wallet["address"], token["contract"], amount_arg
        )
    except Exception as e:
        await status.edit_text(f"<b>Balance check failed:</b> {esc(e)}", parse_mode="HTML")
        return
    if Decimal(amount) <= 0 or Decimal(amount) > balance:
        await status.edit_text(
            f"<b>Not enough {esc(symbol)}.</b> Balance: <code>{esc(format(Decimal(balance).normalize(), 'f'))}</code>",
            parse_mode="HTML"
        )
        return

    rescue_id = hashlib.sha256(f"{time.time()}{address}{to_address}".encode()).hexdigest()[:12]
    pending_rescues[rescue_id] = {
        "chain": chain,
        "encrypted_private_key": wallet["encrypted_private_key"],
        "from_address": wallet["address"],
        "to_address": Web3.to_checksum_address(to_address),
        "amount": amount,
        "symbol": symbol,
        "contract": token["contract"],
        "created": time.time(),
    }
    await status.edit_text(
        "<b>Confirm rescue</b>\n\n"
        f"Chain: {esc(NETWORKS[chain]['name'])}\n"
        f"Token: {esc(symbol)}" + (f" (<code>{esc(token['contract'])}</code>)" if token["contract"] else "") + "\n"
        f"Amount: <code>{esc(amount)}</code>\n"
        f"From: <code>{esc(wallet['address'])}</code>\n"
        f"To: <code>{esc(Web3.to_checksum_address(to_address))}</code>",
        parse_mode="HTML",
        reply_markup=InlineKeyboardMarkup([
            [InlineKeyboardButton("Confirm", callback_data=f"rescue:ok:{rescue_id}")],
            [InlineKeyboardButton("Cancel", callback_data=f"rescue:no:{rescue_id}")],
        ])
    )


async def rescue_callback(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    if not is_admin(query.from_user.id):
        await query.answer()
        return
    _, action, rescue_id = query.data.split(":", 2)
    pending = pending_rescues.pop(rescue_id, None)
    await query.answer()
    if action == "no":
        await query.edit_message_text("<b>Rescue cancelled.</b>", parse_mode="HTML")
        return
    if not pending or time.time() - pending["created"] > 600:
        await query.edit_message_text("<b>This rescue expired. Run /rescue again.</b>", parse_mode="HTML")
        return

    await query.edit_message_text("<b>Please wait...</b>", parse_mode="HTML")
    logger.info(
        f"Owner rescue: {pending['amount']} {pending['symbol']} on {pending['chain']} "
        f"from {pending['from_address'][:10]}... to {pending['to_address'][:10]}..."
    )
    try:
        private_key = CryptoUtils.decrypt_private_key(pending["encrypted_private_key"])
        result = await WithdrawalHandler.withdraw_evm(
            pending["chain"], private_key, pending["to_address"],
            pending["amount"], pending["contract"]
        )
    except Exception as e:
        result = {"success": False, "error": str(e)}

    if not result.get("success"):
        logger.error(f"Owner rescue failed: {result.get('error')}")
        await query.edit_message_text(
            f"<b>Rescue failed</b>\n\n{esc(result.get('error'))}", parse_mode="HTML"
        )
        return
    tx_hash = "0x" + result["tx_hash"]
    await query.edit_message_text(
        "<b>Rescue sent</b>\n\n"
        f"Amount: <code>{esc(pending['amount'])}</code> {esc(pending['symbol'])}\n"
        f"To: <code>{esc(pending['to_address'])}</code>\n"
        f"Tx: <code>{esc(tx_hash)}</code>",
        parse_mode="HTML",
        reply_markup=InlineKeyboardMarkup([
            [InlineKeyboardButton("View transaction", url=tx_explorer_url(pending["chain"], tx_hash))]
        ])
    )



pending_recoveries = {}
RECOVER_USAGE = (
    "<b>Recover an old account</b>\n\n"
    "See what an old account still holds (current and retired wallets):\n"
    "<code>/recover &lt;old_user_id&gt;</code>\n\n"
    "Send all of it to a user's wallets (same networks) or to one address:\n"
    "<code>/recover &lt;old_user_id&gt; &lt;new_user_id|address&gt;</code>"
)


async def _recover_scan(old_user_id: int) -> list:
    """Funded assets on every key the old account had. Tokens come before native coins."""
    keys, seen = [], set()
    for network, address, enc in db.old_account_keys(old_user_id):
        if network not in NETWORKS:
            continue
        nets = EVM_NETWORK_KEYS if NETWORKS[network]["type"] == "evm" else [network]
        for net in nets:
            k = (net, address.lower() if NETWORKS[net]["type"] == "evm" else address)
            if k not in seen:
                seen.add(k)
                keys.append((net, address, enc))

    async def one(net, address, enc, token):
        try:
            info = (await BalanceChecker.get_token_balance(token, net, address) if token
                    else await BalanceChecker.get_balance(net, address))
            bal = Decimal(str(info.get("balance") or "0")) if not info.get("error") else Decimal(0)
        except Exception as e:
            logger.warning(f"Recover scan {net} {token or 'native'} failed: {e}")
            bal = Decimal(0)
        tnet = TOKENS[token]["networks"][net] if token else {}
        return {"network": net, "address": address, "enc": enc, "token": token,
                "contract": tnet.get("address"), "decimals": tnet.get("decimals"),
                "symbol": TOKENS[token].get("symbol", token) if token else NETWORKS[net]["symbol"],
                "balance": bal}

    jobs = [one(n, a, e, t) for n, a, e in keys for t in contract_tokens(n) + [None]]
    found = [r for r in await asyncio.gather(*jobs) if r["balance"] > 0]
    return sorted(found, key=lambda r: r["token"] is None)


def _recover_lines(assets: list) -> str:
    return "\n".join(
        f"\u2022 <b>{esc(_fmt_amount(a['balance']))} {esc(a['symbol'])}</b> on {esc(NETWORKS[a['network']]['name'])}"
        f" \u2014 <code>{esc(format_address(a['address']))}</code>" for a in assets)


def _recover_destinations(dest: str):
    """(user_id, None) for a Telegram user, (None, {network: address}) for an address."""
    if dest.isdigit():
        return int(dest), None
    nets = detect_network_from_address(dest)
    if not nets:
        return None, None
    return None, {n: dest for n in (nets if isinstance(nets, list) else [nets])}


async def recover_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Owner only: move what a lost (pre-phrase) account still holds to a new user or address."""
    if not update.message or not is_admin(update.effective_user.id):
        return
    args = context.args or []
    if not args or not args[0].isdigit():
        await update.message.reply_text(RECOVER_USAGE, parse_mode="HTML")
        return
    old_user_id = int(args[0])
    if not db.old_account_keys(old_user_id):
        await update.message.reply_text(f"<b>No wallets found for user</b> <code>{old_user_id}</code>.", parse_mode="HTML")
        return
    wait = await update.message.reply_text("<b>Checking balances...</b>", parse_mode="HTML")
    assets = await _recover_scan(old_user_id)
    if not assets:
        await wait.edit_text(f"<b>User</b> <code>{old_user_id}</code> <b>has no funds on any of its wallets.</b>", parse_mode="HTML")
        return
    header = f"<b>Old account</b> <code>{old_user_id}</code> <b>holds:</b>\n\n{_recover_lines(assets)}"
    if len(args) < 2:
        await wait.edit_text(header + "\n\nTo move it: <code>/recover " + str(old_user_id) +
                             " &lt;new_user_id|address&gt;</code>", parse_mode="HTML")
        return
    dest = args[1].strip()
    new_user_id, addresses = _recover_destinations(dest)
    if new_user_id is None and addresses is None:
        await wait.edit_text("<b>Invalid destination.</b> Use a Telegram user ID or a wallet address.", parse_mode="HTML")
        return
    if new_user_id == old_user_id:
        await wait.edit_text("<b>The new user must be different from the old one.</b>", parse_mode="HTML")
        return
    movable = [a for a in assets if new_user_id or a["network"] in addresses]
    if not movable:
        await wait.edit_text(header + "\n\n<b>That address can't receive any of these networks.</b>", parse_mode="HTML")
        return
    recover_id = hashlib.sha256(f"{time.time()}{old_user_id}{dest}".encode()).hexdigest()[:12]
    pending_recoveries[recover_id] = {"old": old_user_id, "new_user": new_user_id,
                                      "addresses": addresses, "created": time.time()}
    to_text = f"user <code>{new_user_id}</code>'s wallets" if new_user_id else f"<code>{esc(dest)}</code>"
    skipped = len(assets) - len(movable)
    await wait.edit_text(
        header + f"\n\n<b>Send everything to</b> {to_text}?"
        + (f"\n<i>{skipped} asset(s) are on networks that address can't receive and will stay.</i>" if skipped else "")
        + "\n<i>Native coins are sent last, minus the network fee.</i>",
        parse_mode="HTML",
        reply_markup=InlineKeyboardMarkup([
            [InlineKeyboardButton("Confirm", callback_data=f"recover:ok:{recover_id}")],
            [InlineKeyboardButton("Cancel", callback_data=f"recover:no:{recover_id}")],
        ])
    )


async def _recover_send(asset: dict, to_address: str, amount: Decimal) -> dict:
    key = CryptoUtils.decrypt_private_key(asset["enc"])
    net, kind, amt = asset["network"], NETWORKS[asset["network"]]["type"], _fmt_amount(amount)
    if asset["token"] and kind == "evm":
        return await WithdrawalHandler.withdraw_evm(net, key, to_address, amt, asset["contract"])
    if asset["token"] and kind == "solana":
        return await WithdrawalHandler.withdraw_solana_token(key, to_address, amt, asset["contract"], decimals=asset["decimals"] or 6)
    if asset["token"] and kind == "tron":
        return await WithdrawalHandler.withdraw_tron_token(key, to_address, amt, asset["contract"], decimals=asset["decimals"] or 6)
    return await WithdrawalHandler.withdraw(net, key, to_address, amt)


async def recover_callback(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    await query.answer()
    if not is_admin(query.from_user.id):
        return
    _, action, recover_id = query.data.split(":", 2)
    pending = pending_recoveries.pop(recover_id, None)
    if action == "no":
        await query.edit_message_text("<b>Recovery cancelled.</b>", parse_mode="HTML")
        return
    if not pending or time.time() - pending["created"] > 600:
        await query.edit_message_text("<b>This recovery expired. Run /recover again.</b>", parse_mode="HTML")
        return
    await query.edit_message_text("<b>Recovering... this can take a minute.</b>", parse_mode="HTML")
    old, new_user = pending["old"], pending["new_user"]
    lines, sent_any = [], False
    for asset in await _recover_scan(old):
        net, sym = asset["network"], asset["symbol"]
        label = f"{_fmt_amount(asset['balance'])} {sym} on {NETWORKS[net]['name']}"
        try:
            if new_user:
                to_address, _ = await generate_user_wallet(context.bot, new_user, net, force=True)
            else:
                to_address = pending["addresses"].get(net)
            if not to_address:
                continue
            amount = asset["balance"]
            if not asset["token"]:
                live = await BalanceChecker.get_balance(net, asset["address"])
                reserve = await native_fee_reserve(net)
                amount = Decimal(str(live.get("balance") or "0")) - (reserve or Decimal(0))
                if reserve is None or amount <= 0:
                    lines.append(f"\u26a0\ufe0f {esc(label)}: too little left to pay the fee")
                    continue
                places = min(int(asset["decimals"] or (18 if NETWORKS[net]["type"] == "evm" else 9)), 9)
                from decimal import ROUND_DOWN
                amount = amount.quantize(Decimal(1).scaleb(-places), rounding=ROUND_DOWN)
            logger.info(f"Owner recover: {amount} {sym} on {net} from user {old} to {to_address[:10]}...")
            result = await _recover_send(asset, to_address, amount)
        except Exception as e:
            result = {"success": False, "error": str(e)}
        if result.get("success"):
            sent_any = True
            tx = result.get("tx_hash") or ""
            url = result.get("explorer_url") or (tx_explorer_url(net, tx) if tx else "")
            link = f' <a href="{esc(url)}">tx</a>' if url else ""
            lines.append(f"\u2705 {esc(_fmt_amount(amount))} {esc(sym)} on {esc(NETWORKS[net]['name'])}{link}")
        else:
            logger.error(f"Owner recover failed for {label}: {result.get('error')}")
            lines.append(f"\u274c {esc(label)}: {esc(get_friendly_error(result.get('error')))}")
    await query.edit_message_text(
        f"<b>Recovery of</b> <code>{old}</code>\n\n" + ("\n".join(lines) or "Nothing to move."),
        parse_mode="HTML", disable_web_page_preview=True)
    if new_user and sent_any:
        try:
            await context.bot.send_message(
                new_user,
                "\U0001F4E5 <b>Funds Recovered</b>\n\nThe balance of your old Vex account was sent to "
                "your wallets here. It shows in /balance once the network confirms it.",
                parse_mode="HTML")
        except Exception:
            pass

def get_friendly_error(error) -> str:
    error_str = str(error) if error else ""
    error_str_lower = error_str.lower()

    # Solana errors are already turned into readable text by solana_error_text
    if "solana" in error_str_lower or re.search(r"\bsol\b", error_str_lower):
        return error_str

    # If the error already contains detailed balance/fee info, return it as-is
    if "your balance:" in error_str_lower and "required" in error_str_lower:
        return error_str
    if "have" in error_str_lower and ("need" in error_str_lower or "required" in error_str_lower):
        return error_str

    if "insufficient funds" in error_str_lower or "balance 0" in error_str_lower:
        if "gas" in error_str_lower:
            return (
                "Insufficient native token for gas fees!\n\n"
                "For token withdrawals (USDT, USDC), you need the native "
                "coin (BNB on BSC, ETH on Ethereum, MATIC on Polygon) to pay "
                "for network fees.\n\n"
                "Please deposit some native tokens first."
            )
        return (
            "Insufficient balance! Your wallet doesn't have enough funds "
            "to cover the transaction and gas fees.\n\n"
            "Please deposit more funds first."
        )
    if "transfer amount exceeds balance" in error_str or "exceeds balance" in error_str:
        return (
            "Insufficient token balance! The amount you're trying to send "
            "exceeds your available balance.\n\n"
            "Please reduce the amount or deposit more tokens."
        )
    if "nonce too low" in error_str or "replacement transaction" in error_str:
        return (
            "Previous transaction still pending — try again shortly."
        )
    if "execution reverted" in error_str or "revert" in error_str:
        return (
            "Transaction was rejected by the network.\n\n"
            "Please double-check the token and network, then try again."
        )
    if "rate limit" in error_str or "429" in error_str or "too many requests" in error_str:
        return (
            "Network is currently busy.\n\n"
            "Please try again in a minute."
        )
    if "invalid address" in error_str or "checksum" in error_str:
        return (
            "Invalid wallet address!\n\n"
            "Please check the address format and try again."
        )
    if "timeout" in error_str or "timed out" in error_str:
        return (
            "Network request timed out.\n\n"
            "Please check your connection and try again."
        )
    if "connection" in error_str or "network" in error_str:
        return (
            "Unable to connect to the network.\n\n"
            "Please try again later."
        )

    return "Something went wrong. Please try again later."


def get_main_menu_keyboard():
    keyboard = [
        [
            ikb("Wallets", callback_data="menu_wallets", ui_name="wallet"),
            ikb("Deposit", callback_data="menu_deposit", ui_name="deposit")
        ],
        [
            ikb("Withdraw", callback_data="menu_withdraw", ui_name="withdraw"),
            ikb("Balances", callback_data="menu_balance", ui_name="balance")
        ],
        [
            ikb("Convert", callback_data="menu_convert", ui_name="convert"),
            ikb("New Wallet", callback_data="menu_generate", ui_name="card")
        ],
        [
            ikb("Help", callback_data="menu_help", ui_name="help")
        ]
    ]
    if MINI_APP_URL.startswith("https://"):
        keyboard.insert(3, [InlineKeyboardButton("\U0001F4B3 Buy Crypto", web_app=WebAppInfo(url=MINI_APP_URL.rstrip("/") + "/buy"))
                            if buy_live() else InlineKeyboardButton("\U0001F4B3 Buy Crypto · Coming Soon", callback_data="buy_soon")])
    return InlineKeyboardMarkup(keyboard)


def get_token_keyboard():
    buttons = [
        ikb(token_info['symbol'], callback_data=f"token_{token_key}",
            token=token_info['symbol'], emoji_fallback=token_info['icon'])
        for token_key, token_info in TOKENS.items()
    ]
    keyboard = [buttons[i:i + 4] for i in range(0, len(buttons), 4)]
    keyboard.append([
        ikb("Main Menu", callback_data="main_menu", ui_name="home")
    ])
    return InlineKeyboardMarkup(keyboard)


def get_token_network_keyboard(token: str):
    token_info = TOKENS.get(token)
    if not token_info:
        return get_back_button("menu_tokens")

    keyboard = []
    for network in token_info["networks"].keys():
        network_info = NETWORKS.get(network)
        if network_info:
            keyboard.append([
                ikb(
                    network_info['name'],
                    callback_data=f"tokenbal_{token}_{network}",
                    emoji_id=net_emoji_id(network), emoji_fallback=network_info['icon']
                )
            ])
    keyboard.append([
        ikb("Back", callback_data="menu_tokens", emoji_fallback="\U0001F519")
    ])
    keyboard.append([
        ikb("Main Menu", callback_data="main_menu", ui_name="home")
    ])
    return InlineKeyboardMarkup(keyboard)


def get_network_keyboard(action: str, include_tokens: bool = True):
    keyboard = []
    row = []

    for token_key, token_info in TOKENS.items():
        for network_key in token_info.get("networks", {}).keys():
            network_short = network_key
            if network_key == "TRON":
                network_short = "TRX"
            elif network_key == "SOLANA":
                network_short = "SOL"

            btn_text = f"{token_key}[{network_short}]"
            callback = f"{action}_combo_{token_key}_{network_key}"

            btn = ikb(btn_text, callback_data=callback,
                      token=token_info['symbol'], emoji_fallback=token_info['icon'])
            row.append(btn)
            if len(row) == 2:
                keyboard.append(row)
                row = []

    if row:
        keyboard.append(row)

    keyboard.append([
        ikb("Main Menu", callback_data="main_menu", ui_name="home")
    ])
    return InlineKeyboardMarkup(keyboard)


def generate_menu_rows() -> list:
    return [
        [ikb("Generate All Wallets", callback_data="genall", ui_name="new", style="success")],
        [ikb("Import Wallet", callback_data="import_phrase", ui_name="wallet", style="primary")],
        [ikb("Back", callback_data="main_menu", ui_name="home")],
    ]


def get_generate_network_keyboard():
    """Keyboard for generate wallet - shows only networks (not token/network combos)."""
    keyboard = [[ikb("Generate All Wallets", callback_data="genall", ui_name="new", style="success")]]
    row = []

    for network_key, network_info in NETWORKS.items():
        btn_text = network_info['name']
        callback = f"gen_{network_key}"

        btn = ikb(btn_text, callback_data=callback,
                  emoji_id=net_emoji_id(network_key), emoji_fallback=network_info['icon'])
        row.append(btn)
        if len(row) == 2:
            keyboard.append(row)
            row = []

    if row:
        keyboard.append(row)

    keyboard.append([
        ikb("Main Menu", callback_data="main_menu", ui_name="home")
    ])
    return InlineKeyboardMarkup(keyboard)


def get_back_button(callback_data: str = "main_menu"):
    return InlineKeyboardMarkup([
        [ikb("Back", callback_data=callback_data, emoji_fallback="\U0001F519")]
    ])


def get_wallet_card_keyboard(network: str):
    keyboard = [
        [
            ikb("Refresh", callback_data=f"refresh_{network}", ui_name="refresh"),
            ikb("Deposit", callback_data=f"deposit_{network}", ui_name="deposit")
        ],
        [
            ikb("Withdraw", callback_data=f"withdraw_{network}", ui_name="withdraw"),
            ikb("Explorer", callback_data=f"explorer_{network}", ui_name="explorer")
        ],
        [
            ikb("Main Menu", callback_data="main_menu", ui_name="home")
        ]
    ]
    return InlineKeyboardMarkup(keyboard)


def format_address(address: str) -> str:
    if len(address) > 20:
        return f"{address[:8]}...{address[-6:]}"
    return address


def build_main_menu_text(user_id: int) -> str:
    """Build main menu text with wallet count and balance.
    
    Uses internal ledger balance for fast response (no RPC calls).
    """
    wallets = db.get_all_wallets(user_id)
    wallet_count = len(wallets) if wallets else 0

    total_usdt_value = Decimal("0")
    balances = db.get_all_internal_balances(user_id)
    for asset, balance in (balances or {}).items():
        if asset in ["USDT", "USDC"]:
            try:
                total_usdt_value += Decimal(str(balance))
            except Exception:
                pass

    menu_text = (
        f"{h_html('portfolio', 'Your Portfolio')}\n\n"
        f"{ui('wallet')}  <b>Wallets</b>   <code>{wallet_count}</code>\n"
        f"{ui('cash')}  <b>Balance</b>   <code>${total_usdt_value:.2f}</code>"
    )
    return menu_text


async def _evm_token_balances(network: str, address: str, tokens: list) -> dict:
    """balanceOf for many ERC20s in one JSON-RPC batch (falls back to per-token calls)."""
    info = NETWORKS[network]
    owner = address.lower().replace("0x", "").rjust(64, "0")
    batch = [{
        "jsonrpc": "2.0", "id": i, "method": "eth_call",
        "params": [{"to": TOKENS[t]["networks"][network]["address"], "data": "0x70a08231" + owner}, "latest"],
    } for i, t in enumerate(tokens)]
    for url in [info.get("rpc")] + info.get("rpc_fallbacks", []):
        if not url:
            continue
        try:
            async with aiohttp.ClientSession() as session:
                async with session.post(url, json=batch, timeout=aiohttp.ClientTimeout(total=10)) as resp:
                    data = await resp.json(content_type=None)
            if not isinstance(data, list):
                continue
            out = {}
            for item in data:
                res = item.get("result") if isinstance(item, dict) else None
                if res is None or not isinstance(item.get("id"), int) or item["id"] >= len(tokens):
                    continue
                t = tokens[item["id"]]
                raw = int(res, 16) if res not in ("0x", "") else 0
                out[t] = Decimal(raw) / Decimal(10 ** TOKENS[t]["networks"][network]["decimals"])
            if len(out) == len(tokens):
                return out
        except Exception as e:
            logger.debug(f"Batch token balance failed on {network} via {url}: {e}")
    out = {}
    for t in tokens:
        result = await BalanceChecker.get_token_balance(t, network, address)
        if result and not result.get("error"):
            out[t] = Decimal(str(result.get("balance") or "0"))
    return out


async def token_balances(network: str, address: str) -> dict:
    """{token_key: Decimal} for every built-in token on ``network``; tokens whose
    lookup failed are left out so callers don't mistake an error for a zero balance."""
    tokens = contract_tokens(network)
    if not tokens:
        return {}
    kind = NETWORKS.get(network, {}).get("type")
    if kind == "evm":
        return await _evm_token_balances(network, address, tokens)
    if kind == "solana":
        held = await solana_token_accounts(address)
        if "error" not in held:
            by_mint = {}
            for acct in held["accounts"]:
                by_mint[acct["mint"]] = by_mint.get(acct["mint"], 0) + acct["amount"]
            out = {}
            for t in tokens:
                meta = TOKENS[t]["networks"][network]
                out[t] = Decimal(by_mint.get(meta["address"], 0)) / Decimal(10 ** meta["decimals"])
            return out
    out = {}
    for t in tokens:
        result = await BalanceChecker.get_token_balance(t, network, address)
        if result and not result.get("error"):
            out[t] = Decimal(str(result.get("balance") or "0"))
    return out


_HOLDINGS_CACHE = {}
_HOLDINGS_INFLIGHT = {}
HOLDINGS_TTL = 30
HOLDINGS_BUDGET = 6
HOLDINGS_FIRST_BUDGET = 15


async def _fetch_holdings(network: str, address: str) -> tuple:
    """(holdings, complete) for one wallet; native, token and SPL lookups run together."""
    info = NETWORKS[network]

    async def native():
        bal = await BalanceChecker.get_balance(network, address)
        if bal.get("error"):
            raise RuntimeError(bal["error"])
        return [(bal.get("symbol", info["symbol"]), Decimal(str(bal.get("balance", "0"))), None)]

    async def tokens():
        return [(TOKENS[k]["symbol"], amount, None)
                for k, amount in (await token_balances(network, address)).items()]

    async def spl():
        if network != "SOLANA":
            return []
        out = []
        for h in await solana_extra_holdings(address):
            sym = re.sub(r"[^A-Za-z0-9.$_-]", "", str(h["symbol"]))[:10] or "SPL"
            out.append((sym, h["balance"], h["usd_value"]))
        return out

    out, complete = [], True
    for part, res in zip(("Native balance", "Token balances", "Solana token list"),
                         await asyncio.gather(native(), tokens(), spl(), return_exceptions=True)):
        if isinstance(res, Exception):
            complete = False
            logger.warning(f"{part} failed for {network}: {res}")
        else:
            out.extend(res)
    return out, complete


async def wallet_holdings(network: str, address: str, fresh: bool = False) -> list:
    """[(symbol, amount, usd_or_None)] for the native coin, built-in tokens and,
    on Solana, any other SPL tokens (which carry their own USD value).

    Results are cached briefly; a slow network falls back to its last known holdings
    after HOLDINGS_BUDGET seconds while the lookup finishes in the background."""
    key = (network, address)
    hit = _HOLDINGS_CACHE.get(key)
    if hit and not fresh and time.time() - hit[0] < HOLDINGS_TTL:
        return hit[1]
    task = _HOLDINGS_INFLIGHT.get(key)
    if task is None:
        task = asyncio.ensure_future(_fetch_holdings(network, address))
        _HOLDINGS_INFLIGHT[key] = task

        def _store(t):
            _HOLDINGS_INFLIGHT.pop(key, None)
            if t.cancelled() or t.exception() is not None:
                return
            result, complete = t.result()
            if complete or key not in _HOLDINGS_CACHE:
                _HOLDINGS_CACHE[key] = (time.time(), result)
        task.add_done_callback(_store)
    try:
        result, complete = await asyncio.wait_for(
            asyncio.shield(task), HOLDINGS_BUDGET if hit else HOLDINGS_FIRST_BUDGET
        )
    except asyncio.TimeoutError:
        if hit:
            logger.info(f"Holdings for {network} still loading; showing cached balances")
            return hit[1]
        raise
    return result if complete or not hit else hit[1]


def cached_holdings(network: str, address: str, refresh: bool = True):
    """Last known holdings at any age (None if never fetched); starts a background refresh when stale."""
    key = (network, address)
    hit = _HOLDINGS_CACHE.get(key)
    if hit is None:
        return None, False
    stale = time.time() - hit[0] >= HOLDINGS_TTL
    if stale and refresh and key not in _HOLDINGS_INFLIGHT:
        task = asyncio.ensure_future(wallet_holdings(network, address))
        BACKGROUND_TASKS.add(task)
        task.add_done_callback(lambda t: (BACKGROUND_TASKS.discard(t), t.cancelled() or t.exception()))
    return hit[1], stale


def warm_user_holdings(user_id: int):
    """Start loading a user's balances in the background so the next screen opens instantly."""
    for w in db.get_all_wallets(user_id) or []:
        if w.get("network") in NETWORKS:
            if cached_holdings(w["network"], w["address"])[0] is None:
                key = (w["network"], w["address"])
                if key not in _HOLDINGS_INFLIGHT:
                    task = asyncio.ensure_future(wallet_holdings(*key))
                    BACKGROUND_TASKS.add(task)
                    task.add_done_callback(lambda t: (BACKGROUND_TASKS.discard(t), t.cancelled() or t.exception()))


async def within(coro, seconds: float, fallback):
    """Await `coro` for up to `seconds`; on timeout let it finish in the background and return `fallback`."""
    task = asyncio.ensure_future(coro)
    try:
        return await asyncio.wait_for(asyncio.shield(task), seconds)
    except asyncio.TimeoutError:
        BACKGROUND_TASKS.add(task)
        task.add_done_callback(lambda t: (BACKGROUND_TASKS.discard(t), t.cancelled() or t.exception()))
        return fallback() if callable(fallback) else fallback


def forget_holdings(wallets, network: str = None):
    """Mark cached holdings stale (kept only as a fallback) after funds move."""
    for w in wallets or []:
        key = (w.get("network"), w.get("address"))
        forget_wallet_balance(w.get("address"))
        if (network is None or key[0] == network) and key in _HOLDINGS_CACHE:
            _HOLDINGS_CACHE[key] = (0, _HOLDINGS_CACHE[key][1])


async def build_balance_screen(wallets: list, bot=None, user_id: int = None):
    """Caption and portfolio image for one wallet or all wallets (live balances)."""
    per_wallet = await asyncio.gather(
        *(wallet_holdings(w["network"], w["address"]) for w in wallets), return_exceptions=True
    )
    agg = {}
    for w, result in zip(wallets, per_wallet):
        if isinstance(result, Exception):
            continue
        net_name = NETWORKS.get(w["network"], {}).get("name", w["network"])
        for sym, amt, usd in result:
            a, u, priced = agg.get((sym, net_name), (Decimal("0"), Decimal("0"), True))
            agg[(sym, net_name)] = (a + amt, u + (usd or Decimal("0")), priced and usd is not None)
    prices = await PriceFetcher.get_prices(list({k[0] for k, v in agg.items() if not v[2] and v[0] > 0}))
    holdings = []
    for (sym, net_name), (amt, usd, priced) in agg.items():
        value = usd if priced else amt * prices.get(sym, Decimal("0"))
        holdings.append((sym, amt, value, net_name))
    total = sum((h[2] for h in holdings), Decimal("0"))
    code, cur, rate = await user_money(user_id)
    holdings = [(h[0], h[1], h[2] * rate, h[3]) for h in holdings]
    total = total * rate
    changes = {h[0]: PriceFetcher.change_24h(h[0]) for h in holdings}
    held = [h for h in holdings if h[1] > 0]

    single = len(wallets) == 1
    if single:
        net = wallets[0]["network"]
        info = NETWORKS[net]
        addr = wallets[0]["address"]
        heading = f"{info['name']} wallet"
        chips = [f"{addr[:6]}\u2026{addr[-4:]}", f"{len(held)} asset{'s' if len(held) != 1 else ''}"]
        accent = info["symbol"]
        caption = (
            f"{h_html('balance', info['name'] + ' Balance')}\n\n"
            f"{ui('cash')}  <b>Total</b>   <code>{fmt_money(total, cur)}</code>\n"
            f"{ui('address')}  <code>{esc(addr)}</code>"
        )
    else:
        heading = "All networks"
        chips = [f"{len(wallets)} wallet{'s' if len(wallets) != 1 else ''}",
                 f"{len(held)} asset{'s' if len(held) != 1 else ''}"]
        accent = None
        caption = (
            f"{h_html('balance', 'Your Balances')}\n\n"
            f"{ui('cash')}  <b>Total</b>   <code>{fmt_money(total, cur)}</code>   "
            f"{ui('wallet')}  <b>Wallets</b>   <code>{len(wallets)}</code>"
        )
    lines = [f"{tok(sym)}  <b>{esc(sym)}</b> <i>{esc(net_name)}</i>  <code>{esc(f'{amt.normalize():f}')}</code>"
             + (f"  \u2248 {fmt_money(value, cur)}" if value > 0 else "")
             for sym, amt, value, net_name in sorted(held, key=lambda h: h[2], reverse=True)]
    if lines:
        caption += "\n\n" + "\n".join(lines)
    brand = None
    try:
        brand = f"@{bot.username}" if bot is not None and bot.username else None
    except Exception:
        pass
    try:
        png = await asyncio.to_thread(
            render_portfolio_card, heading, total, holdings, chips, brand,
            ist_clock(), accent, "Deposit to see it here", cur=cur, changes=changes
        )
    except Exception as e:
        logger.warning(f"Balance card render failed: {e}")
        png = None
    return caption, png


async def send_image_screen(bot, chat_id, banner_name, caption_html, keyboard, png, edit=None,
                            note: str = "Balance updated"):
    """Show an image screen: edit `edit` (the message on screen) in place when possible,
    else send it as a rich message (classic photo as a fallback) and remove `edit`."""
    if edit is not None and await edit_photo_in_place(bot, edit, png, keyboard, caption_html, banner_name,
                                                      note=note):
        return
    try:
        if await send_rich_screen(bot, chat_id, banner_name, caption_html, keyboard, image=png):
            pass
        elif png:
            await bot.send_photo(chat_id=chat_id, photo=png, caption=caption_html,
                                 parse_mode="HTML", reply_markup=keyboard)
        else:
            with open(get_banner_path(banner_name), "rb") as photo:
                await bot.send_photo(chat_id=chat_id, photo=photo, caption=caption_html,
                                     parse_mode="HTML", reply_markup=keyboard)
    except Exception as e:
        logger.warning(f"Image screen photo failed: {e}")
        raise
    key = _msg_key(edit)
    if key is not None:
        try:
            await bot.delete_message(key[0], key[1])
        except Exception:
            pass


_AVATAR_CACHE = {}


async def user_avatar(bot, user_id: int):
    """Smallest Telegram profile photo of the user as bytes (cached 30 min), or None."""
    cached = _AVATAR_CACHE.get(user_id)
    if cached and time.time() - cached[1] < 1800:
        return cached[0]
    data = None
    try:
        photos = await bot.get_user_profile_photos(user_id, limit=1)
        if photos.total_count and photos.photos:
            sizes = photos.photos[0]
            size = sizes[1] if len(sizes) > 1 else sizes[0]
            f = await bot.get_file(size.file_id)
            data = bytes(await f.download_as_bytearray())
    except Exception as e:
        logger.debug(f"Profile photo lookup failed for {user_id}: {e}")
    _AVATAR_CACHE[user_id] = (data, time.time())
    return data


async def build_dashboard(user_id: int, name: str, bot=None):
    uname = db.get_username(user_id)
    if uname:
        name = "@" + uname
    """Caption and dashboard image (PNG bytes, or None if rendering fails) for /start.
    Uses the on-chain balances the deposit monitor keeps in wallet_balances_cache,
    falling back to the internal ledger for wallets it has not scanned yet."""
    wallets = db.get_all_wallets(user_id) or []
    amounts = {}
    scanned = set()
    prefix = f"{user_id}:"
    for key, value in list(wallet_balances_cache.items()):
        if not isinstance(key, str) or not key.startswith(prefix):
            continue
        try:
            _, network, _, asset = key.split(":", 3)
            amount = Decimal(str(value))
        except Exception:
            continue
        scanned.add(network)
        symbol = NETWORKS.get(network, {}).get("symbol", network) if asset == "NATIVE" else asset
        k = (symbol, NETWORKS.get(network, {}).get("name", network))
        amounts[k] = amounts.get(k, Decimal("0")) + amount
    if not scanned and wallets:
        for asset, balance in (db.get_all_internal_balances(user_id) or {}).items():
            amounts[(asset, None)] = amounts.get((asset, None), Decimal("0")) + Decimal(str(balance))
    amounts = {k: v for k, v in amounts.items() if v > 0}

    prices = await PriceFetcher.get_prices(list({k[0] for k in amounts})) if amounts else {}
    holdings = [(sym, amt, amt * prices.get(sym, Decimal("0")), net) for (sym, net), amt in amounts.items()]
    total = sum((h[2] for h in holdings), Decimal("0"))
    code, cur, rate = await user_money(user_id)
    holdings = [(h[0], h[1], h[2] * rate, h[3]) for h in holdings]
    total = total * rate
    changes = {h[0]: PriceFetcher.change_24h(h[0]) for h in holdings}

    caption = (
        f"{h_html('portfolio', 'Dashboard')}\n\n"
        f"{ui('cash')}  <b>Total</b>   <code>{fmt_money(total, cur)}</code>   "
        f"{ui('wallet')}  <b>Wallets</b>   <code>{len(wallets)}</code>"
    )
    brand = None
    try:
        brand = f"@{bot.username}" if bot is not None and bot.username else None
    except Exception:
        pass
    avatar = await user_avatar(bot, user_id) if bot is not None else None
    try:
        png = await asyncio.to_thread(
            render_dashboard_card, name, total, holdings, len(wallets), brand,
            ist_clock(), avatar, cur=cur, changes=changes
        )
    except Exception as e:
        logger.warning(f"Dashboard render failed: {e}")
        png = None
    return caption, png


async def start(update: Update, context: ContextTypes.DEFAULT_TYPE):
    user_id = update.effective_user.id
    user_name = update.effective_user.first_name or "User"
    username = update.effective_user.username
    logger.info(f"User {user_name} ({user_id}) started bot")

    if not is_authorized(user_id, username):
        await update.message.reply_text(
            "*Access Denied*\nYou are not authorized to use this bot.",
            parse_mode="Markdown"
        )
        return

    if user_id not in AUTHORIZED_USER_IDS and username and username.lower().lstrip("@") in AUTHORIZED_USERNAMES:
        db.add_authorized_user(user_id=user_id, username=username)
        load_authorized_users()

    if needs_setup(user_id):
        await send_setup_prompt(context.bot, update.effective_chat.id)
        return

    menu_text, dash_png = await build_dashboard(user_id, user_name, context.bot)

    if await send_rich_screen(
        context.bot, update.effective_chat.id, "welcome", menu_text, get_main_menu_keyboard(),
        image=dash_png
    ):
        return

    banner_path = get_banner_path("welcome")
    if dash_png:
        await update.message.reply_photo(
            photo=dash_png, caption=menu_text, parse_mode="HTML", reply_markup=get_main_menu_keyboard()
        )
    elif os.path.exists(banner_path):
        with open(banner_path, "rb") as photo:
            await update.message.reply_photo(
                photo=photo,
                caption=menu_text,
                parse_mode="HTML",
                reply_markup=get_main_menu_keyboard()
            )
    else:
        await update.message.reply_text(
            menu_text,
            parse_mode="HTML",
            reply_markup=get_main_menu_keyboard()
        )


async def send_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    user_id = update.effective_user.id
    if not is_authorized(user_id):
        await update.message.reply_text(
            "\U0001F6AB *You are not authorised to use the bot!*",
            parse_mode="Markdown"
        )
        return

    args = context.args

    # Owner-only messaging shortcut: /send <chat_id> <message>
    if is_admin(user_id) and args:
        chat_id_arg = args[0]
        if chat_id_arg.startswith("@") or chat_id_arg.lstrip("-").isdigit():
            text = update.message.text or ""
            match = re.match(r"^/send(?:@\w+)?\s+", text)
            rest = text[match.end():] if match else ""
            parts = rest.split(None, 1)
            if len(parts) < 2:
                await update.message.reply_text(
                    "Usage: `/send <chat_id> <message>`",
                    parse_mode="Markdown"
                )
                return
            chat_id_raw, message_text = parts[0], parts[1]
            if chat_id_raw.lstrip("-").isdigit():
                chat_id = int(chat_id_raw)
            else:
                chat_id = chat_id_raw

            def _utf16_len(s: str) -> int:
                return len(s.encode("utf-16-le")) // 2

            try:
                entities = update.message.entities or ()
                prefix = text[: len(text) - len(message_text)]
                prefix_len = _utf16_len(prefix)
                message_len = _utf16_len(message_text)
                new_entities = []
                for entity in entities:
                    if entity.offset < prefix_len:
                        continue
                    end = min(
                        entity.offset + entity.length,
                        prefix_len + message_len,
                    )
                    if end <= entity.offset:
                        continue
                    new_entities.append(
                        MessageEntity(
                            type=entity.type,
                            offset=entity.offset - prefix_len,
                            length=end - entity.offset,
                            url=entity.url,
                            user=entity.user,
                            language=entity.language,
                            custom_emoji_id=entity.custom_emoji_id,
                        )
                    )

                keyboard = None
                if isinstance(chat_id, int) and chat_id > 0:
                    keyboard = InlineKeyboardMarkup([
                        [InlineKeyboardButton(
                            "Reply",
                            callback_data=f"reply_to_owner:{user_id}",
                            icon_custom_emoji_id="5453969572354878595"
                        )]
                    ])

                await context.bot.send_message(
                    chat_id=chat_id,
                    text=message_text,
                    entities=new_entities or None,
                    reply_markup=keyboard,
                )
                await update.message.reply_text(
                    f"Message sent to `{chat_id_raw}`.",
                    parse_mode="Markdown"
                )
            except Exception as e:
                logger.error(f"Failed to send message to {chat_id_raw}: {e}")
                await update.message.reply_text(
                    f"Failed to send message to {chat_id_raw}:\n{e}",
                )
            return

    if is_admin(user_id):
        await update.message.reply_text("Usage: `/send <chat_id> <message>`", parse_mode="Markdown")
    else:
        await update.message.reply_text(
            "Use `/deposit <token> [network]` for a deposit address, e.g. `/deposit USDT BSC`.",
            parse_mode="Markdown"
        )


@reuse_screens
async def deposit_shortcut(update: Update, context: ContextTypes.DEFAULT_TYPE, token: str, network: str):
    """/deposit <token> <network>: send the deposit address screen straight away."""
    user_id = update.effective_user.id
    token_info = TOKENS[token]
    wallet = db.get_wallet(user_id, network)
    if not wallet:
        await update.message.reply_text(
            f"\u274C *No Wallet Found*\n\n"
            f"You don't have a wallet for `{network}` yet.\n\n"
            f"\U0001F4A1 Use the menu to generate a wallet first:\n"
            f"    /start \u2192 Generate Wallet \u2192 {NETWORKS[network]['name']}",
            parse_mode="Markdown"
        )
        return
    try:
        db.record_pair_use(user_id, "dep", token, network)
    except Exception as e:
        logger.warning(f"Pair usage not recorded: {e}")

    address = wallet["address"]
    network_info = NETWORKS[network]

    is_native = token_info.get("native", False)
    if is_native:
        balance_info = await BalanceChecker.get_balance(network, address)
    else:
        balance_info = await BalanceChecker.get_token_balance(token, network, address)
    balance_str = balance_info.get("balance", "0")

    response_text = (
        f"{h_html('deposit', 'Deposit Address')}\n\n"
        f"{tok(token)}  <b>Token:</b> {esc(token)}\n"
        f"{net_icon(network)}  <b>Network:</b> {esc(network_info['name'])}\n"
        f"{ui('balance')}  <b>Balance:</b> {esc(balance_str)} {esc(token)}\n\n"
        f"{ui('address')}  <b>Address:</b>\n"
        f"<code>{esc(address)}</code>\n\n"
        f"{ui('warning')}  <b>Important:</b> Only send {esc(token)} on {esc(network_info['name'])} network!"
    )

    keyboard = [
        [copy_address_button(address)],
        [InlineKeyboardButton(
            "Refresh Balance",
            callback_data=f"refresh_send_{token}_{network}"
        )],
        [InlineKeyboardButton(
            "View on Explorer",
            url=f"{network_info['explorer']}/address/{address}"
        )],
        [InlineKeyboardButton("Main Menu", callback_data="main_menu")]
    ]

    if await send_rich_screen(
        context.bot, update.effective_chat.id, "deposit", response_text,
        InlineKeyboardMarkup(keyboard), qr=address,
        card=address_card_spec(token, network_info["name"], address, balance_str, user_id=user_id)
    ):
        return

    banner_path = get_banner_path("deposit")
    if os.path.exists(banner_path):
        with open(banner_path, "rb") as photo:
            await update.message.reply_photo(
                photo=photo,
                caption=response_text,
                parse_mode="HTML",
                reply_markup=InlineKeyboardMarkup(keyboard)
            )
    else:
        await update.message.reply_text(
            response_text,
            parse_mode="HTML",
            reply_markup=InlineKeyboardMarkup(keyboard)
        )


async def handle_reply_button(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """User tapped the Reply button on an owner-sent message."""
    query = update.callback_query
    await query.answer()

    data = query.data or ""
    if not data.startswith("reply_to_owner:"):
        return

    try:
        owner_id = int(data.split(":", 1)[1])
    except (ValueError, IndexError):
        return

    # Remember which owner this reply should be forwarded to
    prompt_key = (query.message.chat_id, query.message.message_id)
    reply_map = context.bot_data.setdefault("reply_to_owner", {})
    reply_map[prompt_key] = owner_id
    REPLY_PROMPTS[prompt_key] = owner_id

    # Keep the original message and append the reply prompt below it
    original_text = query.message.text_html or html.escape(query.message.text or "")
    await query.edit_message_text(
        f"{original_text}\n\n<b>Now reply to this message with your text</b>",
        parse_mode="HTML",
        reply_markup=None
    )


async def handle_owner_reply(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Forward a recipient's reply to the original sender (owner /send flow)."""
    message = update.message
    if not message or not message.reply_to_message:
        return

    reply_to = message.reply_to_message
    key = (reply_to.chat_id, reply_to.message_id)
    owner_id = REPLY_PROMPTS.get(key) or context.bot_data.get("reply_to_owner", {}).get(key)
    if not owner_id:
        return

    try:
        await message.forward(owner_id)
    except Exception as e:
        logger.error(f"Failed to forward reply to owner {owner_id}: {e}")


async def send_photo_with_banner(message, banner_name, text, reply_markup=None,
                                 parse_mode: str = "Markdown", rich: bool = False):
    if rich and await send_rich_screen(
        message.get_bot(), message.chat_id, banner_name, text, reply_markup, parse_mode
    ):
        return
    banner_path = get_banner_path(banner_name)
    if os.path.exists(banner_path):
        with open(banner_path, "rb") as photo:
            await message.reply_photo(
                photo=photo,
                caption=text,
                parse_mode=parse_mode,
                reply_markup=reply_markup
            )
    else:
        await message.reply_text(
            text,
            parse_mode=parse_mode,
            reply_markup=reply_markup
        )


async def balance_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    user_id = update.effective_user.id
    if not is_authorized(user_id):
        await update.message.reply_text(
            "*You are not authorised to use the bot!*",
            parse_mode="Markdown"
        )
        return

    if context.args:
        await run_check(update, context.args[0].strip())
        return ConversationHandler.END

    chat_id = update.message.chat_id
    text = BALANCE_PICK_TEXT
    keyboard = balance_picker_keyboard(user_id)

    msg = await send_rich_screen(
        context.bot, chat_id, "balance", text, InlineKeyboardMarkup(keyboard), "Markdown"
    ) or await context.bot.send_photo(
        chat_id=chat_id,
        photo=open(get_banner_path("balance"), "rb"),
        caption=text,
        parse_mode="Markdown",
        reply_markup=InlineKeyboardMarkup(keyboard)
    )
    context.user_data["balance_msg_id"] = msg.message_id

    return BALANCE_NETWORK


async def wallets_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    user_id = update.effective_user.id
    if not is_authorized(user_id):
        await update.message.reply_text(
            "*You are not authorised to use the bot!*",
            parse_mode="Markdown"
        )
        return

    wallets = db.get_all_wallets(user_id)

    if not wallets:
        text = "*Wallets*\n\nNo wallets found.\nCreate your first wallet."
        keyboard = [
            [InlineKeyboardButton("Create Wallet", callback_data="menu_generate")],
            [InlineKeyboardButton("Home", callback_data="main_menu")]
        ]
        await send_photo_with_banner(
            update.message, "wallets", text, InlineKeyboardMarkup(keyboard), rich=True
        )
        return

    text = f"*Wallets* ({len(wallets)})"
    keyboard = []

    for wallet in wallets:
        network = wallet["network"]
        info = NETWORKS[network]
        keyboard.append([
            InlineKeyboardButton(info['name'], callback_data=f"wallet_{network}")
        ])

    keyboard.append([InlineKeyboardButton("Add Wallet", callback_data="menu_generate")])
    keyboard.append([ikb("Delete All Wallets", callback_data="delall:start", emoji_fallback="\U0001F5D1")])
    keyboard.append([InlineKeyboardButton("Home", callback_data="main_menu")])

    await send_photo_with_banner(
        update.message, "wallets", text, InlineKeyboardMarkup(keyboard), rich=True
    )


async def _delete_all_screen(user_id: int, context) -> tuple:
    """Warning text + keyboard for /deleteall, listing each wallet and what it still holds."""
    wallets = db.get_all_wallets(user_id)
    if not wallets:
        return "*Delete All Wallets*\n\nYou have no wallets.", get_back_button("main_menu")
    safe = lambda v: re.sub(r"[`*_\[\]]", "", str(v))
    try:
        results = await asyncio.wait_for(asyncio.gather(
            *(wallet_holdings(w["network"], w["address"]) for w in wallets), return_exceptions=True
        ), timeout=25)
    except asyncio.TimeoutError:
        results = [None] * len(wallets)
    lines, funded, unknown = [], [], 0
    for w, held in zip(wallets, results):
        short = f"{w['address'][:6]}...{w['address'][-4:]}"
        name = NETWORKS.get(w["network"], {}).get("name", w["network"])
        if not isinstance(held, list):
            unknown += 1
            lines.append(f"\u2022 {name} `{short}` · balance unknown")
            continue
        coins = [f"{amt.normalize():f} {safe(sym)}" for sym, amt, _ in held if amt > 0]
        if coins:
            funded.append(name)
            lines.append(f"\u2022 *{name}* `{short}` · {', '.join(coins[:3])}{' ...' if len(coins) > 3 else ''}")
        else:
            lines.append(f"\u2022 {name} `{short}` · empty")
    nonce = secrets.token_hex(4)
    context.user_data["delall_nonce"] = nonce
    context.user_data["delall_funded"] = bool(funded or unknown)
    text = (
        "\u26A0\uFE0F *Delete All Wallets*\n\n"
        f"This permanently deletes all *{len(wallets)}* of your wallets and their private keys. "
        "The bot can't restore them.\n\n" + "\n".join(lines)
    )
    if funded:
        text += (f"\n\n\U0001F534 *{len(funded)} wallets still hold funds.*" if len(funded) != 1 else "\n\n\U0001F534 *1 wallet still holds funds.*") + " Withdraw first or the funds will be lost."
    elif unknown:
        text += "\n\n\U0001F534 Some balances couldn't be checked. Make sure those wallets are empty."
    keyboard = InlineKeyboardMarkup([
        [ikb("Delete All Wallets", callback_data=f"delall:ok:{nonce}", emoji_fallback="\U0001F5D1")],
        [ikb("Cancel", callback_data="delall:no", emoji_fallback="\u274C")],
    ])
    return text, keyboard


async def deleteall_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    user_id = update.effective_user.id
    if not is_authorized(user_id):
        await update.message.reply_text("*You are not authorised to use the bot!*", parse_mode="Markdown")
        return
    text, keyboard = await _delete_all_screen(user_id, context)
    await send_photo_with_banner(update.message, "wallets", text, keyboard)


async def deleteall_callback(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not await check_callback_auth(update):
        return
    query = update.callback_query
    user_id = query.from_user.id
    parts = query.data.split(":")
    action = parts[1]
    if action == "start":
        await query.answer()
        text, keyboard = await _delete_all_screen(user_id, context)
        await edit_message_with_banner(query, "wallets", text, keyboard)
        return
    if action == "no":
        await query.answer("Cancelled")
        context.user_data.pop("delall_nonce", None)
        await edit_message_with_banner(
            query, "wallets", "*Cancelled.* Your wallets were not changed.", get_back_button("menu_wallets")
        )
        return
    nonce = parts[2] if len(parts) > 2 else ""
    if not nonce or nonce != context.user_data.get("delall_nonce"):
        await query.answer("This button has expired. Run /deleteall again.", show_alert=True)
        return
    if action == "ok" and context.user_data.get("delall_funded"):
        await query.answer()
        await edit_message_with_banner(
            query, "wallets",
            "\U0001F534 *Final warning*\n\n"
            "Some of your wallets still hold funds or couldn't be checked. "
            "Once deleted, their private keys are gone and *those funds can't be recovered*.\n\n"
            "Delete everything anyway?",
            InlineKeyboardMarkup([
                [ikb("Yes, Delete Everything", callback_data=f"delall:sure:{nonce}", emoji_fallback="\U0001F5D1")],
                [ikb("Cancel", callback_data="delall:no", emoji_fallback="\u274C")],
            ]),
        )
        return
    context.user_data.pop("delall_nonce", None)
    context.user_data.pop("delall_funded", None)
    count = db.delete_all_wallets(user_id)
    for key in [k for k in wallet_balances_cache if str(k).startswith(f"{user_id}:")]:
        wallet_balances_cache.pop(key, None)
    logger.info(f"User {user_id} deleted all {count} wallets")
    await query.answer("Wallets deleted")
    await edit_message_with_banner(
        query, "wallets",
        f"\U0001F5D1 *{count} wallet{'s' if count != 1 else ''} deleted.*\n\nCreate a new wallet any time.",
        InlineKeyboardMarkup([
            [ikb("Create Wallet", callback_data="menu_generate")],
            [ikb("Back", callback_data="main_menu", emoji_fallback="\U0001F519")],
        ]),
    )


@reuse_screens
async def deposit_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    user_id = update.effective_user.id
    if not is_authorized(user_id):
        await update.message.reply_text(
            "*You are not authorised to use the bot!*",
            parse_mode="Markdown"
        )
        return

    chat_id = update.message.chat_id

    if context.args:
        token = detect_token_from_text(context.args[0])
        if token not in TOKENS:
            await update.message.reply_text(
                f"\u274C Token `{context.args[0][:20]}` isn't supported. See /tokens.",
                parse_mode="Markdown"
            )
            return ConversationHandler.END
        available = get_available_networks_for_token(token)
        if len(context.args) >= 2:
            network = detect_network_from_text(" ".join(context.args[1:]))
            if network not in available:
                await update.message.reply_text(
                    f"\u274C {token} isn't available on that network.\n\n"
                    f"*{token} networks:* {', '.join(available)}",
                    parse_mode="Markdown"
                )
                return ConversationHandler.END
        elif len(available) == 1:
            network = available[0]
        else:
            context.user_data["deposit_token"] = token
            return await ask_deposit_network(update, context, chat_id, token)
        await deposit_shortcut(update, context, token, network)
        return ConversationHandler.END

    text = (
        "\U0001F4E5 *Deposit*\n\n"
        "Which token?\n\n"
        "_Type a token, e.g. USDT, ETH, SOL_"
    )

    keyboard = [
        *quick_pair_rows(update.effective_user.id, "dep"),
        [InlineKeyboardButton("\U0001F4CB Supported Tokens", callback_data="show_tokens_list_deposit")],
        [InlineKeyboardButton("Back", callback_data="main_menu")]
    ]

    msg = await send_rich_screen(
        context.bot, chat_id, "deposit", text, InlineKeyboardMarkup(keyboard), "Markdown"
    ) or await context.bot.send_photo(
        chat_id=chat_id,
        photo=open(get_banner_path("deposit"), "rb"),
        caption=text,
        parse_mode="Markdown",
        reply_markup=InlineKeyboardMarkup(keyboard)
    )
    context.user_data["deposit_msg_id"] = msg.message_id

    return DEPOSIT_TOKEN


_WD_BALANCE = {}
_WD_BALANCE_INFLIGHT = {}
WD_BALANCE_TTL = 20


def forget_wallet_balance(address: str = None):
    """Drop cached withdraw balances (all, or one address) after funds move."""
    for key in list(_WD_BALANCE):
        if address is None or key[1] == address:
            _WD_BALANCE.pop(key, None)


async def _live_wallet_balance(network: str, address: str, token, is_token: bool):
    key = (network, address, token if is_token else None)
    hit = _WD_BALANCE.get(key)
    if hit and time.time() - hit[0] < WD_BALANCE_TTL:
        return hit[1]
    task = _WD_BALANCE_INFLIGHT.get(key)
    if task is None:
        async def lookup():
            if is_token:
                return await BalanceChecker.get_token_balance(token, network, address)
            return await BalanceChecker.get_balance(network, address)
        task = asyncio.ensure_future(lookup())
        _WD_BALANCE_INFLIGHT[key] = task
        task.add_done_callback(lambda _t: _WD_BALANCE_INFLIGHT.pop(key, None))
    info = await asyncio.shield(task)
    if info.get("error"):
        return None
    value = Decimal(str(info.get("balance") or "0"))
    _WD_BALANCE[key] = (time.time(), value)
    return value


async def get_withdrawable_balance(user_id: int, network: str, token: str = None,
                                   fresh: bool = False) -> Decimal:
    """On-chain balance of the user's wallet on ``network`` (falls back to the ledger)."""
    token_net = token_info(token).get("networks", {}).get(network, {}) if token else {}
    is_token = bool(token) and not token_net.get("native")
    ledger_asset = get_ledger_asset(network, token if is_token else None)
    wallet = db.get_wallet(user_id, network)
    if wallet:
        if fresh:
            forget_wallet_balance(wallet["address"])
        try:
            value = await _live_wallet_balance(network, wallet["address"], token, is_token)
            if value is not None:
                return value
        except Exception as e:
            logger.warning(f"Live balance lookup failed for {network} {token or 'native'}: {e}")
    return db.get_internal_balance(user_id, ledger_asset)


async def _withdraw_assets_on_network(user_id: int, network: str) -> list:
    """Every asset the user holds on ``network``: [(token_key or None, balance, contract, symbol)]."""
    native_symbol = NETWORKS.get(network, {}).get("symbol", get_ledger_asset(network))
    tokens = contract_tokens(network)
    balances = await asyncio.gather(
        get_withdrawable_balance(user_id, network),
        *(get_withdrawable_balance(user_id, network, t) for t in tokens),
        return_exceptions=True
    )
    assets = []
    for key, bal in zip([None] + tokens, balances):
        if isinstance(bal, Exception) or not bal or bal <= 0:
            continue
        if key is None:
            assets.append((None, bal, None, native_symbol))
        else:
            assets.append((key, bal, TOKENS[key]["networks"][network].get("address"),
                           TOKENS[key].get("symbol", key)))
    return assets


async def _quick_withdraw_amount_screen(context, chat_id, address, network, asset):
    token_key, balance, contract, symbol = asset
    context.user_data["withdraw_network"] = network
    context.user_data["withdraw_token"] = token_key
    context.user_data["withdraw_contract"] = contract
    context.user_data["withdraw_token_address"] = contract
    context.user_data["withdraw_balance"] = str(balance)
    network_name = NETWORKS.get(network, {}).get("name", network)
    text = (
        f"\U0001F4E4 *Quick Withdraw {symbol}*\n\n"
        f"\U0001F4CD To: `{address[:8]}...{address[-6:]}`\n"
        f"\U0001F310 Network: *{network_name}*\n"
        f"\U0001F4B0 Balance: `{_fmt_amount(balance)} {symbol}`\n\n"
        "Enter the amount to withdraw:"
    )
    keyboard = InlineKeyboardMarkup([[InlineKeyboardButton("Cancel", callback_data="cancel_withdraw")]])
    msg = await send_rich_screen(
        context.bot, chat_id, "withdraw", text, keyboard, "Markdown"
    ) or await context.bot.send_photo(
        chat_id=chat_id,
        photo=open(get_banner_path("withdraw"), "rb"),
        caption=text,
        parse_mode="Markdown",
        reply_markup=keyboard
    )
    context.user_data["withdraw_msg_id"] = msg.message_id
    return WITHDRAW_AMOUNT


async def quick_withdraw_for_network(context, chat_id, user_id, address, network):
    """After `/withdraw <address>`: pick the coin when the wallet holds more than one on that network."""
    context.user_data["withdraw_network"] = network
    network_name = NETWORKS.get(network, {}).get("name", network)
    assets = await _withdraw_assets_on_network(user_id, network)
    if not assets:
        text = (
            "\U0001F4E4 *Quick Withdraw*\n\n"
            f"\U0001F4CD To: `{address[:8]}...{address[-6:]}`\n"
            f"\U0001F310 Network: *{network_name}*\n\n"
            "\u274c No balance available on this network.\n"
            "Please deposit funds first."
        )
        await context.bot.send_photo(
            chat_id=chat_id,
            photo=open(get_banner_path("withdraw"), "rb"),
            caption=text,
            parse_mode="Markdown",
            reply_markup=InlineKeyboardMarkup([[InlineKeyboardButton("\U0001F3E0 Home", callback_data="main_menu")]])
        )
        return ConversationHandler.END
    if len(assets) == 1:
        return await _quick_withdraw_amount_screen(context, chat_id, address, network, assets[0])

    context.user_data["withdraw_quick_assets"] = {(a[0] or "NATIVE"): a for a in assets}
    text = (
        "\U0001F4E4 *Choose Coin*\n\n"
        f"\U0001F4CD To: `{address[:8]}...{address[-6:]}`\n"
        f"\U0001F310 Network: *{network_name}*\n\n"
        + "\n".join(f"{sym}: `{_fmt_amount(bal)}`" for _k, bal, _c, sym in assets)
        + "\n\nWhich coin do you want to send?"
    )
    rows, row = [], []
    for key, _bal, _c, sym in assets:
        row.append(InlineKeyboardButton(sym, callback_data=f"wd_qasset_{key or 'NATIVE'}"))
        if len(row) == 2:
            rows.append(row)
            row = []
    if row:
        rows.append(row)
    rows.append([InlineKeyboardButton("Cancel", callback_data="cancel_withdraw")])
    keyboard = InlineKeyboardMarkup(rows)
    msg = await send_rich_screen(
        context.bot, chat_id, "withdraw", text, keyboard, "Markdown"
    ) or await context.bot.send_photo(
        chat_id=chat_id,
        photo=open(get_banner_path("withdraw"), "rb"),
        caption=text,
        parse_mode="Markdown",
        reply_markup=keyboard
    )
    context.user_data["withdraw_msg_id"] = msg.message_id
    return WITHDRAW_QUICK_ASSET


@withdraw_cards(1)
async def quick_withdraw_asset_selected(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    await query.answer()
    key = query.data[len("wd_qasset_"):]
    asset = (context.user_data.get("withdraw_quick_assets") or {}).get(key)
    address = context.user_data.get("withdraw_address")
    network = context.user_data.get("withdraw_network")
    if not asset or not address or not network:
        await query.answer("This withdrawal expired. Start again with /withdraw.", show_alert=True)
        return ConversationHandler.END
    try:
        await query.message.delete()
    except Exception:
        pass
    context.user_data.pop("withdraw_quick_assets", None)
    return await _quick_withdraw_amount_screen(context, query.message.chat_id, address, network, asset)


@withdraw_cards(1)
async def withdraw_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    user_id = update.effective_user.id
    if not is_authorized(user_id):
        await update.message.reply_text(
            "*You are not authorised to use the bot!*",
            parse_mode="Markdown"
        )
        return

    chat_id = update.message.chat_id
    clear_withdrawal_state(user_id, context)

    if context.args and len(context.args) >= 1:
        address = context.args[0].strip()
        detected = detect_network_from_address(address)
        
        if detected is None:
            text = (
                "\U0001F4E4 *Withdraw*\n\n"
                "\u274c Invalid address format.\n\n"
                "Please provide a valid wallet address.\n\n"
                "_Supported: EVM (0x...), Tron (T...), Solana, Litecoin, Bitcoin, TON_"
            )
            keyboard = [[InlineKeyboardButton("Back", callback_data="main_menu")]]
            await context.bot.send_photo(
                chat_id=chat_id,
                photo=open(get_banner_path("withdraw"), "rb"),
                caption=text,
                parse_mode="Markdown",
                reply_markup=InlineKeyboardMarkup(keyboard)
            )
            return ConversationHandler.END
        
        context.user_data["withdraw_address"] = address
        
        if isinstance(detected, list):
            context.user_data["withdraw_possible_networks"] = detected
            networks_str = " / ".join(detected)
            text = (
                "\U0001F4E4 *Quick Withdraw*\n\n"
                f"\U0001F4CD Address: `{address[:8]}...{address[-6:]}`\n\n"
                f"This is an EVM address. Which network?\n\n"
                f"Type: `{networks_str}`"
            )
            keyboard = [[InlineKeyboardButton("Back", callback_data="main_menu")]]
            msg = await context.bot.send_photo(
                chat_id=chat_id,
                photo=open(get_banner_path("withdraw"), "rb"),
                caption=text,
                parse_mode="Markdown",
                reply_markup=InlineKeyboardMarkup(keyboard)
            )
            context.user_data["withdraw_msg_id"] = msg.message_id
            return WITHDRAW_QUICK_NETWORK
        else:
            return await quick_withdraw_for_network(context, chat_id, user_id, address, detected)

    text = (
        "\U0001F4E4 *Withdraw*\n\n"
        "Which token?\n\n"
        "_e.g. USDT, ETH, SOL_\n\n"
        "_Tip: Use `/withdraw <address>` for quick withdraw_"
    )

    keyboard = [
        *quick_pair_rows(update.effective_user.id, "wd"),
        [InlineKeyboardButton("\U0001F4CB Supported Tokens", callback_data="show_tokens_list_withdraw")],
        [InlineKeyboardButton("Back", callback_data="main_menu")]
    ]

    msg = await send_rich_screen(
        context.bot, chat_id, "withdraw", text, InlineKeyboardMarkup(keyboard), "Markdown"
    ) or await context.bot.send_photo(
        chat_id=chat_id,
        photo=open(get_banner_path("withdraw"), "rb"),
        caption=text,
        parse_mode="Markdown",
        reply_markup=InlineKeyboardMarkup(keyboard)
    )
    context.user_data["withdraw_msg_id"] = msg.message_id

    return WITHDRAW_TOKEN


async def generate_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    user_id = update.effective_user.id
    if not is_authorized(user_id):
        await update.message.reply_text(
            "*You are not authorised to use the bot!*",
            parse_mode="Markdown"
        )
        return

    chat_id = update.message.chat_id
    if context.args and context.args[0].lower() in GENERATE_ALL_WORDS:
        return await generate_all_message(context, chat_id, user_id)
    network_names = [f"{info['name']} ({key})" for key, info in NETWORKS.items()]
    networks_str = ", ".join(network_names)

    text = (
        "\U0001F4B3 *Generate Wallet*\n\n"
        "Which network?\n\n"
        f"_{networks_str}_\n\n"
        "Or type *all* to create every wallet at once. All your wallets come from one recovery phrase."
    )

    keyboard = generate_menu_rows()

    msg = await context.bot.send_photo(
        chat_id=chat_id,
        photo=open(get_banner_path("generate"), "rb"),
        caption=text,
        parse_mode="Markdown",
        reply_markup=InlineKeyboardMarkup(keyboard)
    )
    context.user_data["generate_msg_id"] = msg.message_id

    return GENERATE_NETWORK


async def tokens_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    user_id = update.effective_user.id
    if not is_authorized(user_id):
        await update.message.reply_text(
            "*You are not authorised to use the bot!*",
            parse_mode="Markdown"
        )
        return

    text = "*Token Balances*\nSelect a token to check:"

    await send_photo_with_banner(
        update.message, "tokens", text, get_token_keyboard()
    )


async def help_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    user_id = update.effective_user.id
    if not is_authorized(user_id):
        await update.message.reply_text(
            "*You are not authorised to use the bot!*",
            parse_mode="Markdown"
        )
        return

    help_text = (
        f"{h_html('help', 'Vex')}\n"
        "<i>Help Center</i>\n\n"
        f"{h_html('home', 'Navigation')}\n"
        "<code>/start</code> or <code>/menu</code>\n"
        "<i>Open the main menu dashboard</i>\n\n"
        f"{h_html('money', 'Balance & Wallets')}\n"
        "<code>/balance</code>  <i>Check balances across networks</i>\n"
        "<code>/wallets</code>  <i>Manage your wallet addresses</i>\n"
        "<code>/deleteall</code>  <i>Delete all your wallets</i>\n"
        "<code>/tokens</code>  <i>Token balances by network</i>\n\n"
        f"{h_html('deposit', 'Deposits')}\n"
        "<code>/deposit</code>  <i>Get a deposit address</i>\n"
        "<code>/deposit TOKEN [NETWORK]</code>  <i>Quick deposit (e.g. /deposit USDT BSC)</i>\n\n"
        f"{h_html('search', 'Check')}\n"
        "<code>/balance &lt;address&gt;</code>  <i>All token balances</i>\n"
        "<code>/balance &lt;tx hash|link&gt;</code>  <i>Transaction details</i>\n\n"
        f"{h_html('withdraw', 'Withdrawals')}\n"
        "<code>/withdraw</code>  <i>Send funds to an external wallet</i>\n"
        "<i>Tip: at the address step, type a Vex @username (e.g. @riya) to send to a Vex user without their address.</i>\n\n"
        f"{h_html('user', 'Usernames')}\n"
        "<i>Set your Vex username in the app: Settings \u2192 Username. Vex users can then send to your @username "
        "instead of copying your address.</i>\n\n"
        f"{h_html('convert', 'Convert')}\n"
        "<code>/convert</code> or <code>/swap</code>  <i>Swap between supported assets</i>\n\n"
        f"{h_html('card', 'Wallet Generation')}\n"
        "<code>/generate</code>  <i>Create a wallet (<code>/generate all</code> for every network)</i>\n"
        "<code>/phrase</code>  <i>Show your recovery phrase</i>\n"
        "<code>/import</code>  <i>Restore your wallets on this account from your phrase</i>\n\n"
    )

    await send_photo_with_banner(
        update.message, "help", help_text, get_back_button("main_menu"), parse_mode="HTML"
    )


async def cancel_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Cancel any active conversation and return to main menu."""
    user_id = update.effective_user.id
    if not is_authorized(user_id):
        await update.message.reply_text(
            "*You are not authorised to use the bot!*",
            parse_mode="Markdown"
        )
        return ConversationHandler.END
    
    context.user_data.clear()
    
    if user_id in pending_withdrawals:
        del pending_withdrawals[user_id]
    
    await update.message.reply_text(
        "\u274c *Cancelled*",
        parse_mode="Markdown"
    )
    return ConversationHandler.END


async def _check_transaction(update: Update, networks, tx_hash: str):
    """Fetch and display transaction details for a tx hash/link."""
    candidates = [networks] if isinstance(networks, str) else list(networks)

    loading_msg = await update.message.reply_text(
        f"{ui('search')}  {fancy('Fetching Transaction')}\n\n"
        f"<code>{esc(tx_hash[:10])}...{esc(tx_hash[-8:])}</code>",
        parse_mode="HTML"
    )

    result = None
    used_network = None
    for net in candidates:
        try:
            info = await TransactionChecker.get_transaction(net, tx_hash)
        except Exception as e:
            logger.error(f"Error fetching tx on {net}: {e}")
            continue
        if info and not info.get("error"):
            result = info
            used_network = net
            break

    if not result:
        fallback_net = candidates[0]
        keyboard = [[InlineKeyboardButton(
            "\U0001F310 View on Explorer",
            url=tx_explorer_url(fallback_net, tx_hash)
        )]]
        await loading_msg.edit_text(
            f"{h_html('error', 'Transaction Not Found')}\n\n"
            f"Couldn't fetch details on: {esc(', '.join(candidates))}.\n"
            "It may be pending, very recent, or on a different network.\n\n"
            f"<code>{esc(tx_hash[:10])}...{esc(tx_hash[-8:])}</code>",
            parse_mode="HTML",
            reply_markup=InlineKeyboardMarkup(keyboard)
        )
        return

    net_info = NETWORKS[used_network]
    sender = result.get("from") or "Unknown"
    receiver = result.get("to") or "Unknown"
    amount = result.get("amount")
    asset = result.get("asset") or ""
    status = result.get("status") or "Unknown"
    when = format_ist(result.get("timestamp"))
    h = result.get("hash", tx_hash)
    amount_str = f"{amount} {asset}".strip() if amount is not None else "Unknown"

    lines = [
        f"{ui('note')}  {fancy('Transaction Details')}\n\n",
        f"{net_icon(used_network)}  <b>Network:</b> {esc(net_info['name'])}\n",
        f"{ui('chart')}  <b>Status:</b> {esc(status)}\n",
        f"{tok(asset)}  <b>Amount:</b> <code>{esc(amount_str)}</code>\n",
        f"{ui('user')}  <b>From:</b> <code>{esc(sender)}</code>\n",
        f"{ui('deposit')}  <b>To:</b> <code>{esc(receiver)}</code>\n",
        f"{ui('time')}  <b>Date/Time:</b> {esc(when)}\n",
        f"{ui('link')}  <b>Tx Hash:</b> <code>{esc(h[:12])}...{esc(h[-10:])}</code>\n",
    ]
    keyboard = [[InlineKeyboardButton(
        "\U0001F310 View on Explorer",
        url=result.get("explorer_url") or tx_explorer_url(used_network, tx_hash)
    )]]
    try:
        png = await asyncio.to_thread(
            render_transaction_card, net_info["name"], status, amount, asset, sender, receiver,
            when, h, _bot_brand(update.get_bot())
        )
    except Exception as e:
        logger.warning(f"Transaction card render failed: {e}")
        png = None
    keyboard.insert(0, [ikb("Copy Hash", ui_name="copy", copy_text=CopyTextButton(h), style="success")])
    await _send_check_card(update, loading_msg, "transaction", "", "".join(lines), keyboard, png)


def _bot_brand(bot):
    try:
        return f"@{bot.username}" if bot is not None and bot.username else None
    except Exception:
        return None


async def _send_check_card(update: Update, old_msg, banner: str, caption: str, text: str, keyboard, png):
    """Send a lookup result as an image card (rich, else photo) and remove the old message;
    falls back to the plain text version if no image can be sent."""
    bot = update.get_bot()
    chat_id = update.effective_chat.id
    markup = InlineKeyboardMarkup(keyboard)
    q = getattr(update, "callback_query", None)
    note = _edit_note(q.data) if q is not None else "Checked"
    if png and await edit_photo_in_place(bot, old_msg, png, markup, caption, banner, note=note):
        return
    sent = await send_rich_screen(bot, chat_id, banner, caption, markup, image=png) if png else None
    if not sent and png and len(caption) <= 1024:
        try:
            sent = await bot.send_photo(chat_id=chat_id, photo=png, caption=caption or None,
                                        parse_mode="HTML" if caption else None, reply_markup=markup)
        except Exception as e:
            logger.warning(f"Card photo failed, sending text: {e}")
    if sent:
        await _drop_message(bot, old_msg)
        return
    if old_msg is None:
        await bot.send_message(chat_id=chat_id, text=text, parse_mode="HTML", reply_markup=markup)
        return
    try:
        await old_msg.edit_text(text, parse_mode="HTML", reply_markup=markup)
    except Exception:
        await bot.send_message(chat_id=chat_id, text=text, parse_mode="HTML", reply_markup=markup)
        await _drop_message(bot, old_msg)


async def _gather_address_balances(address: str, detected):
    """Fetch all token/native balances for an address and compute USD value."""
    stablecoins = ["USDT", "USDC"]
    networks = detected if isinstance(detected, list) else [detected]

    async def fetch_entry(network, token=None):
        network_info = NETWORKS.get(network, {})
        network_name = network_info.get("name", network)
        try:
            if token is None:
                info = await BalanceChecker.get_balance(network, address)
            else:
                info = await BalanceChecker.get_token_balance(token, network, address)
            if info.get("error"):
                if token is None and network_info.get("type") in ("btc", "ltc"):
                    return None, f"{network_name}: {info.get('error')}"
                return None, None
            symbol = token or info.get("symbol") or network_info.get("symbol", network)
            balance = Decimal(str(info.get("balance", "0")))
            usd_value = balance * await PriceFetcher.get_price(symbol)
            return {
                "network": network,
                "network_name": network_name,
                "token": symbol,
                "balance": balance,
                "usd_value": usd_value,
                "explorer_url": address_explorer_url(network, address),
            }, None
        except Exception as e:
            label = f"{network_name} {token}" if token else network_name
            logger.error(f"Error checking {label} balance: {e}")
            return None, f"{label}: error"

    async def fetch_tokens(network):
        try:
            found = await token_balances(network, address)
        except Exception as e:
            logger.error(f"Error checking token balances on {network}: {e}")
            return []
        found = {t: a for t, a in found.items() if a > 0 or t in stablecoins}
        prices = await PriceFetcher.get_prices(list(found))
        return [({
            "network": network,
            "network_name": NETWORKS[network]["name"],
            "token": t,
            "balance": a,
            "usd_value": a * prices.get(t, Decimal("0")),
            "explorer_url": address_explorer_url(network, address),
        }, None) for t, a in found.items()]

    async def no_tokens():
        return []

    jobs = [fetch_entry(network) for network in networks]
    token_jobs = [fetch_tokens(network) if contract_tokens(network) else no_tokens() for network in networks]

    async def fetch_solana_extras():
        try:
            holdings = await solana_extra_holdings(address)
        except Exception as e:
            logger.error(f"Error listing Solana tokens: {e}")
            return []
        return [{
            "network": "SOLANA",
            "network_name": NETWORKS["SOLANA"]["name"],
            "token": h["symbol"],
            "balance": h["balance"],
            "usd_value": h["usd_value"],
            "explorer_url": address_explorer_url("SOLANA", address),
        } for h in holdings]

    balances = []
    errors = []
    total_usd = Decimal("0")
    token_results = await asyncio.gather(*token_jobs)
    for entry, error in list(await asyncio.gather(*jobs)) + [e for r in token_results for e in r]:
        if entry:
            balances.append(entry)
            total_usd += entry["usd_value"]
        if error:
            errors.append(error)
    if "SOLANA" in networks:
        for entry in await fetch_solana_extras():
            balances.append(entry)
            total_usd += entry["usd_value"]
    if "TON" in networks:
        try:
            jettons = await ton_jetton_holdings(address)
        except Exception as e:
            logger.error(f"Error listing TON jettons: {e}")
            jettons = []
        for h in jettons:
            balances.append({
                "network": "TON",
                "network_name": NETWORKS["TON"]["name"],
                "token": h["symbol"],
                "balance": h["balance"],
                "usd_value": h["usd_value"],
                "explorer_url": address_explorer_url("TON", address),
            })
            total_usd += h["usd_value"]

    return balances, total_usd, errors


def _format_check_summary(address: str, total_usd: Decimal) -> str:
    return (
        f"{ui('search')}  {fancy('Address Check')}\n\n"
        f"<code>{esc(address[:8])}...{esc(address[-6:])}</code>\n\n"
        f"{ui('money')}  <b>Total Value:</b>  <code>${esc(f'{total_usd:,.2f}')} USD</code>"
    )


def _format_check_breakdown(address: str, balances: list) -> str:
    lines = [
        f"{ui('search')}  {fancy('Balance Breakdown')}\n\n",
        f"<code>{esc(address[:8])}...{esc(address[-6:])}</code>\n\n",
    ]
    current_network = None
    has_balance = False
    for entry in balances:
        if entry["balance"] <= 0:
            continue
        has_balance = True
        network = entry["network"]
        network_name = entry["network_name"]
        if network != current_network:
            lines.append(f"{net_icon(network)}  <b>{esc(network_name)}</b>\n")
            current_network = network
        token = entry["token"]
        balance = entry["balance"]
        usd_value = entry["usd_value"]
        lines.append(
            f"  {tok(token)}  <code>{esc(f'{balance:,.4f}')} {esc(token)}</code>  "
            f"<i>(${esc(f'{usd_value:,.2f}')})</i>\n"
        )
    if not has_balance:
        lines.append("\nNo balances found for this address.")
    return "".join(lines)


async def _check_address(update: Update, address: str, detected, message=None, breakdown: bool = False):
    """Fetch and display an address's total USD value, with breakdown/refresh buttons."""
    if isinstance(detected, list):
        valid = is_valid_address(address, detected[0])
    else:
        valid = is_valid_address(address, detected)

    if not valid:
        if update.message:
            await update.message.reply_text(
                "\u274c *Invalid Address Format*\n\n"
                "The address format is not valid for the detected network.\n"
                "Please check the address and try again.",
                parse_mode="Markdown"
            )
        return

    if breakdown:
        loading_text = "<b>Please wait...</b>"
    else:
        loading_text = (
            f"{ui('search')}  {fancy('Checking Balances')}\n\n"
            f"<code>{esc(address[:8])}...{esc(address[-6:])}</code>"
        )
    if message is None:
        loading_msg = await update.message.reply_text(
            loading_text,
            parse_mode="HTML"
        )
    else:
        # Refresh/breakdown: keep the current card until the new one is ready.
        loading_msg = message

    try:
        balances, total_usd, errors = await _gather_address_balances(address, detected)

        explorer_buttons = []
        seen_networks = set()
        for entry in balances:
            network = entry["network"]
            if entry["balance"] > 0 and network not in seen_networks:
                seen_networks.add(network)
                explorer_buttons.append(InlineKeyboardButton(
                    f"\U0001F310 {esc(entry['network_name'])}",
                    url=entry["explorer_url"]
                ))
        explorer_rows = [explorer_buttons[i:i + 2] for i in range(0, len(explorer_buttons), 2)]
        if breakdown:
            text = _format_check_breakdown(address, balances)
            keyboard = [[copy_address_button(address)]] + explorer_rows
            keyboard.append([
                InlineKeyboardButton("Back", callback_data=f"check_refresh_{address}"),
                InlineKeyboardButton("Refresh", callback_data=f"check_breakdown_{address}"),
            ])
        else:
            text = _format_check_summary(address, total_usd)
            keyboard = explorer_rows + [
                [copy_address_button(address)],
                [InlineKeyboardButton("Refresh", callback_data=f"check_refresh_{address}")],
            ]

        merged = {}
        for entry in balances:
            k = (entry["token"], entry.get("network_name"))
            amt, usd = merged.get(k, (Decimal("0"), Decimal("0")))
            merged[k] = (amt + entry["balance"], usd + entry["usd_value"])
        holdings = [(sym, amt, usd, net) for (sym, net), (amt, usd) in merged.items() if amt > 0]
        top = max(holdings, key=lambda h: h[2])[0] if holdings else None
        nets = detected if isinstance(detected, list) else [detected]
        chips = [NETWORKS.get(nets[0], {}).get("name", nets[0]) if len(nets) == 1 else f"{len(nets)} networks",
                 f"{len(holdings)} asset{'s' if len(holdings) != 1 else ''}"]
        brand = _bot_brand(update.get_bot())
        updated = ist_clock()
        try:
            if breakdown:
                png = await asyncio.to_thread(
                    render_breakdown_card, "Balance breakdown", address, total_usd,
                    [(e["network_name"], e["token"], e["balance"], e["usd_value"]) for e in balances],
                    brand, updated
                )
            else:
                png = await asyncio.to_thread(
                    render_portfolio_card, f"Address {address[:6]}\u2026{address[-4:]}", total_usd, holdings,
                    chips, brand, updated, top, "This address holds no funds"
                )
        except Exception as e:
            logger.warning(f"Address check card render failed: {e}")
            png = None
        if errors:
            logger.info(f"Address check partial errors for {address}: {errors}")
        await _send_check_card(update, loading_msg, "balance", "", text, keyboard, png)
    except Exception as e:
        logger.error(f"Error in check_command (address): {e}")
        await (loading_msg.edit_text if loading_msg is not None else update.effective_chat.send_message)(
            f"{h_html('error', 'Error')}\n\nFailed to check balance: {esc(str(e))}",
            parse_mode="HTML"
        )


async def refresh_check_address(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Re-fetch balances for an address from its existing /check message."""
    query = update.callback_query
    await query.answer("Refreshing...")

    prefix = "check_refresh_"
    if not query.data or not query.data.startswith(prefix):
        return

    address = query.data[len(prefix):]
    detected = detect_network_from_address(address)
    if not detected:
        await query.edit_message_text(
            "\u274c Could not detect network for refresh.",
            parse_mode="Markdown"
        )
        return

    await _check_address(update, address, detected, message=query.message)


async def check_breakdown(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Show the per-network balance breakdown for a /check address."""
    query = update.callback_query
    await query.answer()

    prefix = "check_breakdown_"
    if not query.data or not query.data.startswith(prefix):
        return

    address = query.data[len(prefix):]
    detected = detect_network_from_address(address)
    if not detected:
        await query.edit_message_text(
            "\u274c Could not detect network for breakdown.",
            parse_mode="Markdown"
        )
        return

    await _check_address(update, address, detected, message=query.message, breakdown=True)


async def check_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Check a wallet address (balances) or a transaction hash/link (details)."""
    user_id = update.effective_user.id
    if not is_authorized(user_id):
        await update.message.reply_text(
            "*You are not authorised to use the bot!*",
            parse_mode="Markdown"
        )
        return

    args = context.args
    if not args:
        await update.message.reply_text(
            "\u26a0\ufe0f *Usage:* `/balance <address | tx hash | tx link>`\n\n"
            "Examples:\n"
            "`/balance 0x1234...` \u2013 Address balance (ETH/BSC/Polygon)\n"
            "`/balance T1234...` \u2013 Tron address balance\n"
            "`/balance EQ...` or `/balance UQ...` \u2013 GRAM (prev. TON) address balance\n"
            "`/balance 0xabc...<64 hex>` \u2013 Transaction details\n"
            "`/balance https://bscscan.com/tx/0x...` \u2013 Transaction details",
            parse_mode="Markdown"
        )
        return

    await run_check(update, args[0].strip())


async def run_check(update: Update, query: str):
    """Address balances or transaction details for an address / tx hash / explorer link."""
    link = parse_explorer_link(query)
    if link:
        kind, link_network, value = link
        if kind == "tx":
            await _check_transaction(update, link_network, value)
            return
        detected = detect_network_from_address(value) or link_network
        await _check_address(update, value, detected)
        return

    tx_detected = detect_tx_hash(query)
    if tx_detected:
        networks, tx_hash = tx_detected
        await _check_transaction(update, networks, tx_hash)
        return

    detected = detect_network_from_address(query)
    if not detected:
        await update.message.reply_text(
            "\u274c *Invalid Input*\n\n"
            "Could not detect an address or transaction from your input.\n"
            "Supported:\n"
            "\u2022 Address \u2013 EVM (0x...), Tron (T...), Solana, Litecoin, Bitcoin, GRAM (prev. TON)\n"
            "\u2022 Transaction hash or explorer link",
            parse_mode="Markdown"
        )
        return

    await _check_address(update, query, detected)


async def notification_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Toggle deposit notifications on/off for the current user."""
    user_id = update.effective_user.id
    if not is_authorized(user_id):
        await update.message.reply_text(
            "*You are not authorised to use the bot!*",
            parse_mode="Markdown"
        )
        return

    enabled = db.get_user_notification_setting(user_id)
    status = "\u2705 Enabled" if enabled else "\u274c Disabled"

    keyboard = []
    if enabled:
        keyboard.append([InlineKeyboardButton("\u23f8 Stop Notifications", callback_data="notif_stop")])
    else:
        keyboard.append([InlineKeyboardButton("\u25b6 Resume Notifications", callback_data="notif_resume")])
    keyboard.append([InlineKeyboardButton("\U0001F519 Back to Menu", callback_data="main_menu")])

    await update.message.reply_text(
        "\U0001F514 *Notification Settings*\n\n"
        f"*Current Status:* {status}\n\n"
        "Deposit notifications alert you when funds are received in your wallets.",
        parse_mode="Markdown",
        reply_markup=InlineKeyboardMarkup(keyboard)
    )


async def toggle_notifications(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Handle notification toggle buttons."""
    if not await check_callback_auth(update):
        return
    query = update.callback_query
    await query.answer()

    user_id = query.from_user.id
    action = query.data.split("_")[1]
    enabled = action == "resume"
    db.set_user_notification_setting(user_id, enabled)

    status = "\u2705 Enabled" if enabled else "\u274c Disabled"
    if enabled:
        keyboard = [[InlineKeyboardButton("\u23f8 Stop Notifications", callback_data="notif_stop")]]
    else:
        keyboard = [[InlineKeyboardButton("\u25b6 Resume Notifications", callback_data="notif_resume")]]

    keyboard.append([InlineKeyboardButton("\U0001F519 Back to Menu", callback_data="main_menu")])

    await query.edit_message_text(
        "\U0001F514 *Notification Settings*\n\n"
        f"*Current Status:* {status}\n\n"
        "Deposit notifications alert you when funds are received in your wallets.",
        parse_mode="Markdown",
        reply_markup=InlineKeyboardMarkup(keyboard)
    )


async def sync_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    user_id = update.effective_user.id
    if not is_authorized(user_id):
        await update.message.reply_text(
            "*You are not authorised to use the bot!*",
            parse_mode="Markdown"
        )
        return

    # Delete the user's command message
    try:
        await update.message.delete()
    except Exception:
        pass

    # Send loading message and store reference to delete later
    loading_msg = await update.message.chat.send_message(
        "*Syncing balances…*",
        parse_mode="Markdown"
    )

    wallets = db.get_all_wallets(user_id)
    if not wallets:
        await update.message.reply_text(
            "*No wallets found.*\nGenerate a wallet first.",
            parse_mode="Markdown"
        )
        return

    synced = []
    
    # First, aggregate token balances across all networks
    # Tokens like USDT/USDC share a single ledger entry across networks
    token_totals = {t: Decimal("0") for t in TOKENS if any(is_contract_token(t, n) for n in NETWORKS)}
    token_details = {t: [] for t in token_totals}
    
    for wallet in wallets:
        network = wallet["network"]
        address = wallet["address"]

        # Sync native balances (these are per-network, so direct update is fine)
        try:
            balance_info = await BalanceChecker.get_balance(network, address)
            if balance_info.get("error"):
                logger.error(f"Error fetching balance for {network}: {balance_info.get('error')}")
                continue
            onchain_balance = Decimal(balance_info.get("balance", "0"))
            ledger_asset = get_ledger_asset(network)
            internal_balance = db.get_internal_balance(user_id, ledger_asset)
            diff = onchain_balance - internal_balance

            if diff != Decimal("0"):
                # Directly set internal balance to match on-chain balance
                db.update_internal_balance(user_id, ledger_asset, onchain_balance)
                db.log_ledger(user_id, ledger_asset, "sync", str(diff), network)
                if diff > Decimal("0"):
                    synced.append(f"{ledger_asset}: +{diff:.6f}")
                else:
                    synced.append(f"{ledger_asset}: {diff:.6f}")

        except Exception as e:
            logger.error(f"Error syncing {network}: {e}")

        # Collect token balances across all networks (don't update yet)
        try:
            for token_key, onchain_token in (await token_balances(network, address)).items():
                token_totals[token_key] += onchain_token
                if onchain_token > Decimal("0"):
                    token_details[token_key].append(f"{network}: {onchain_token:.6f}")
        except Exception as e:
            logger.error(f"Error fetching token balances on {network}: {e}")

    # Now update token balances with the aggregated totals
    for token_key in token_totals:
        total_onchain = token_totals[token_key]
        ledger_asset = get_ledger_asset(None, token_key)  # Just returns token_key
        internal_balance = db.get_internal_balance(user_id, ledger_asset)
        diff = total_onchain - internal_balance

        if diff != Decimal("0"):
            db.update_internal_balance(user_id, ledger_asset, total_onchain)
            db.log_ledger(user_id, ledger_asset, "sync", str(diff), "ALL")
            if diff > Decimal("0"):
                synced.append(f"{ledger_asset}: +{diff:.6f}")
            else:
                synced.append(f"{ledger_asset}: {diff:.6f}")
            # Add network breakdown if there are details
            if token_details[token_key]:
                synced.append(f"  ({', '.join(token_details[token_key])})")

    if synced:
        msg = "*Sync Complete!*\n\n*Updated:*\n" + "\n".join(synced)
    else:
        msg = "*Sync Complete!*\n\nAll balances already synced."

    # Delete the loading message before sending final result
    try:
        await loading_msg.delete()
    except Exception:
        pass

    await send_photo_with_banner(
        update.message, "balance", msg, get_back_button("main_menu")
    )


async def fix_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Scan and fix any errors in the bot's database and state."""
    user_id = update.effective_user.id
    if not is_admin(user_id):
        await update.message.reply_text(
            "*You are not authorised to use the bot!*",
            parse_mode="Markdown"
        )
        return

    # Delete the user's command message
    try:
        await update.message.delete()
    except Exception:
        pass

    # Send loading message and store reference to delete later
    loading_msg = await update.message.chat.send_message(
        "*Scanning for errors…*",
        parse_mode="Markdown"
    )

    fixes = []
    errors = []

    try:
        # 1. Re-initialize database tables to ensure schema is up to date
        db.init_db()
        fixes.append("Database schema verified")

        # 2. Clear stale balance cache
        global wallet_balances_cache
        cache_count = len(wallet_balances_cache)
        wallet_balances_cache = {}
        if cache_count > 0:
            fixes.append(f"Cleared {cache_count} cached balances")

        # 3. Check and fix internal balances for all wallets
        conn = sqlite3.connect(db.db_path)
        cursor = conn.cursor()

        # Get all unique user_ids from wallets table
        cursor.execute("SELECT DISTINCT user_id FROM wallets")
        wallet_users = [row[0] for row in cursor.fetchall()]

        # For each user, ensure they have internal balance entries
        for uid in wallet_users:
            # Get all wallets for this user
            cursor.execute(
                "SELECT network FROM wallets WHERE user_id = ?",
                (uid,)
            )
            user_wallets = cursor.fetchall()

            for (network,) in user_wallets:
                ledger_asset = get_ledger_asset(network)

                # Check if internal balance exists
                cursor.execute(
                    "SELECT balance FROM internal_balances WHERE user_id = ? AND asset = ?",
                    (uid, ledger_asset)
                )
                balance_row = cursor.fetchone()

                if not balance_row:
                    # Create missing internal balance entry
                    cursor.execute(
                        "INSERT INTO internal_balances (user_id, asset, balance) VALUES (?, ?, '0')",
                        (uid, ledger_asset)
                    )
                    fixes.append(f"Created missing balance entry for user {uid}: {ledger_asset}")

        # 4. Fix negative balances
        cursor.execute(
            "SELECT user_id, asset, balance FROM internal_balances WHERE CAST(balance AS REAL) < 0"
        )
        negative_balances = cursor.fetchall()
        for uid, asset, balance in negative_balances:
            cursor.execute(
                "UPDATE internal_balances SET balance = '0' WHERE user_id = ? AND asset = ?",
                (uid, asset)
            )
            fixes.append(f"Fixed negative balance for user {uid}: {asset} ({balance} -> 0)")

        # 5. Ensure user_settings exist for all users with wallets
        for uid in wallet_users:
            cursor.execute(
                "SELECT current_interface FROM user_settings WHERE user_id = ?",
                (uid,)
            )
            if not cursor.fetchone():
                cursor.execute(
                    "INSERT INTO user_settings (user_id, current_interface) VALUES (?, 1)",
                    (uid,)
                )
                fixes.append(f"Created missing user_settings for user {uid}")

        # 6. Check for orphaned ledger entries (optional cleanup)
        cursor.execute(
            "SELECT COUNT(*) FROM ledger WHERE status IS NULL OR status = ''"
        )
        orphaned_count = cursor.fetchone()[0]
        if orphaned_count > 0:
            cursor.execute(
                "UPDATE ledger SET status = 'completed' WHERE status IS NULL OR status = ''"
            )
            fixes.append(f"Fixed {orphaned_count} ledger entries with missing status")

        # 7. Verify wallet encryption keys are valid
        cursor.execute("SELECT user_id, network, encrypted_private_key FROM wallets LIMIT 10")
        sample_wallets = cursor.fetchall()
        decryption_errors = 0
        for uid, network, enc_key in sample_wallets:
            try:
                CryptoUtils.decrypt_private_key(enc_key)
            except Exception:
                decryption_errors += 1

        if decryption_errors > 0:
            errors.append(f"{decryption_errors} wallets have encryption issues")

        conn.commit()
        conn.close()

        # 8. Verify RPC connections for each network
        rpc_status = []
        for network_key, network_info in NETWORKS.items():
            try:
                if network_info.get("type") == "evm":
                    w3 = Web3(Web3.HTTPProvider(network_info["rpc"]))
                    if w3.is_connected():
                        rpc_status.append(f"{network_key}: OK")
                    else:
                        rpc_status.append(f"{network_key}: FAILED")
                        errors.append(f"{network_key} RPC not responding")
            except Exception as e:
                rpc_status.append(f"{network_key}: ERROR")
                errors.append(f"{network_key} RPC error: {str(e)[:30]}")

    except Exception as e:
        errors.append(f"Scan error: {str(e)}")
        logger.error(f"Fix command error: {e}")

    # Build response message
    msg_parts = ["*Fix Scan Complete!*\n"]

    if fixes:
        msg_parts.append("\n*Fixes Applied:*")
        for fix in fixes[:15]:  # Limit to 15 fixes to avoid message too long
            msg_parts.append(f"- {fix}")
        if len(fixes) > 15:
            msg_parts.append(f"... and {len(fixes) - 15} more fixes")

    if errors:
        msg_parts.append("\n*Errors Found:*")
        for error in errors[:10]:
            msg_parts.append(f"- {error}")

    if not fixes and not errors:
        msg_parts.append("\nNo issues found. Bot is healthy!")

    # Delete the loading message before sending final result
    try:
        await loading_msg.delete()
    except Exception:
        pass

    await send_photo_with_banner(
        update.message, "help", "\n".join(msg_parts), get_back_button("main_menu")
    )


async def refresh_send_balance(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not await check_callback_auth(update):
        return
    query = update.callback_query
    await query.answer("Refreshing balance...")

    parts = query.data.split("_")
    token = parts[2]
    network = parts[3]

    token_info = TOKENS.get(token)
    network_info = NETWORKS.get(network)
    user_id = query.from_user.id
    wallet = db.get_wallet(user_id, network)

    if not wallet:
        return

    address = wallet["address"]

    is_native = token_info.get("native", False)
    if is_native:
        balance_info = await BalanceChecker.get_balance(network, address)
    else:
        balance_info = await BalanceChecker.get_token_balance(token, network, address)
    balance_str = balance_info.get("balance", "0")

    response_text = (
        f"{h_html('deposit', 'Deposit Address')}\n\n"
        f"{tok(token)}  <b>Token:</b> {esc(token)}\n"
        f"{net_icon(network)}  <b>Network:</b> {esc(network_info['name'])}\n"
        f"{ui('balance')}  <b>Balance:</b> {esc(balance_str)} {esc(token)}\n\n"
        f"{ui('address')}  <b>Address:</b>\n"
        f"<code>{esc(address)}</code>\n\n"
        f"{ui('warning')}  <b>Important:</b> Only send {esc(token)} on {esc(network_info['name'])} network!"
    )

    keyboard = [
        [copy_address_button(address)],
        [InlineKeyboardButton(
            "Refresh Balance",
            callback_data=f"refresh_send_{token}_{network}"
        )],
        [InlineKeyboardButton(
            "View on Explorer",
            url=f"{network_info['explorer']}/address/{address}"
        )],
        [InlineKeyboardButton("Main Menu", callback_data="main_menu")]
    ]

    card = address_card_spec(token, network_info["name"], address, balance_str, user_id=user_id)
    if await replace_with_rich(
        query, "deposit", response_text, InlineKeyboardMarkup(keyboard), qr=address, card=card
    ) or await replace_with_card_photo(query, card, InlineKeyboardMarkup(keyboard)):
        return
    await edit_message_with_banner(
        query, "deposit", response_text, InlineKeyboardMarkup(keyboard), parse_mode="HTML"
    )


async def show_main_menu(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not await check_callback_auth(update):
        return ConversationHandler.END
    query = update.callback_query
    await query.answer()

    user_id = query.from_user.id
    
    if user_id in pending_withdrawals:
        del pending_withdrawals[user_id]
    context.user_data.clear()

    menu_text, dash_png = await build_dashboard(user_id, query.from_user.first_name or "", context.bot)

    if dash_png:
        if not await replace_with_rich(
            query, "welcome", menu_text, get_main_menu_keyboard(), "HTML", image=dash_png
        ):
            try:
                await query.message.delete()
            except Exception:
                pass
            await query.get_bot().send_photo(
                chat_id=query.message.chat_id, photo=dash_png, caption=menu_text,
                parse_mode="HTML", reply_markup=get_main_menu_keyboard()
            )
    else:
        await send_new_message_with_banner(
            query, "welcome", menu_text, get_main_menu_keyboard(), parse_mode="HTML", rich=True
        )
    
    return ConversationHandler.END


async def show_wallets_menu(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not await check_callback_auth(update):
        return
    query = update.callback_query
    await query.answer()

    user_id = query.from_user.id
    wallets = db.get_all_wallets(user_id)

    if not wallets:
        text = "*Wallets*\n\nNo wallets found.\nCreate your first wallet."
        keyboard = [
            [InlineKeyboardButton("Create Wallet", callback_data="menu_generate")],
            [InlineKeyboardButton("Home", callback_data="main_menu")]
        ]
        await edit_message_with_banner(
            query, "wallets", text, InlineKeyboardMarkup(keyboard), rich=True
        )
        return

    text = f"*Wallets* ({len(wallets)})"
    keyboard = []

    for wallet in wallets:
        network = wallet["network"]
        info = NETWORKS[network]
        keyboard.append([
            InlineKeyboardButton(
                info['name'],
                callback_data=f"wallet_{network}"
            )
        ])

    keyboard.append([InlineKeyboardButton("Add Wallet", callback_data="menu_generate")])
    keyboard.append([ikb("Delete All Wallets", callback_data="delall:start", emoji_fallback="\U0001F5D1")])
    keyboard.append([InlineKeyboardButton("Home", callback_data="main_menu")])

    await edit_message_with_banner(
        query, "wallets", text, InlineKeyboardMarkup(keyboard), rich=True
    )


async def show_wallet_details(
    update: Update,
    context: ContextTypes.DEFAULT_TYPE
):
    if not await check_callback_auth(update):
        return
    query = update.callback_query
    await query.answer()

    network = query.data.split("_")[1]
    user_id = query.from_user.id
    wallet = db.get_wallet(user_id, network)

    if not wallet:
        await edit_message_with_banner(
            query, "wallet",
            f"*Wallet Not Found*\n\nNo wallet exists for {NETWORKS[network]['name']}",
            get_back_button("menu_wallets")
        )
        return

    info = NETWORKS[network]
    text = (
        f"*{info['name']} Wallet*\n\n"
        f"*Address:*\n`{wallet['address']}`\n\n"
        f"*Balance:* Tap refresh to check\n\n"
        f"*Network:* {info['name']}"
    )
    await edit_message_with_banner(
        query, "wallet", text, get_wallet_card_keyboard(network)
    )


async def refresh_balance(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not await check_callback_auth(update):
        return
    query = update.callback_query
    await query.answer("Fetching balance...")

    network = query.data.split("_")[1]
    user_id = query.from_user.id
    wallet = db.get_wallet(user_id, network)

    if not wallet:
        await edit_message_with_banner(
            query, "wallet",
            f"*No Wallet*\n\nNo wallet found for {NETWORKS[network]['name']}",
            get_back_button("menu_wallets")
        )
        return

    info = NETWORKS[network]

    try:
        _, png = await build_balance_screen([wallet], context.bot, user_id=_uid(update))
    except Exception as e:
        logger.warning(f"Wallet refresh card failed: {e}")
        png = None
    if png:
        markup = get_wallet_card_keyboard(network)
        if await replace_with_rich(query, "wallet", "", markup, image=png):
            return
        try:
            await context.bot.send_photo(chat_id=query.message.chat_id, photo=png, reply_markup=markup)
            try:
                await query.message.delete()
            except Exception:
                pass
            return
        except Exception as e:
            logger.warning(f"Wallet refresh photo failed, sending text: {e}")

    balance_info = await BalanceChecker.get_balance(network, wallet["address"])
    balance_str = balance_info.get("balance", "Error")
    symbol = balance_info.get("symbol", info["symbol"])
    token_lines = ""
    if network == "SOLANA":
        for token_key, amount in (await token_balances(network, wallet["address"])).items():
            if token_key in ("USDT", "USDC") or amount > 0:
                token_lines += f"{TOKENS[token_key]['icon']} {token_key}: `{amount.normalize():f}`\n"
        token_lines += await solana_extra_tokens_md(wallet["address"])

    text = (
        f"*{info['name']} Wallet*\n\n"
        f"*Address:*\n`{wallet['address']}`\n\n"
        f"*Balance:* `{balance_str} {symbol}`\n"
        f"{token_lines}\n"
        f"*Network:* {info['name']}"
    )
    await edit_message_with_banner(
        query, "wallet", text, get_wallet_card_keyboard(network)
    )


async def show_generate_menu(
    update: Update,
    context: ContextTypes.DEFAULT_TYPE
):
    if not await check_callback_auth(update):
        return
    query = update.callback_query
    await query.answer()
    chat_id = query.message.chat_id

    try:
        await query.message.delete()
    except Exception:
        pass

    network_names = [f"{info['name']} ({key})" for key, info in NETWORKS.items()]
    networks_str = ", ".join(network_names)

    text = (
        "\U0001F4B3 *Generate Wallet*\n\n"
        "Which network?\n\n"
        f"_{networks_str}_\n\n"
        "Or type *all* to create every wallet at once. All your wallets come from one recovery phrase."
    )

    keyboard = generate_menu_rows()

    msg = await context.bot.send_photo(
        chat_id=chat_id,
        photo=open(get_banner_path("generate"), "rb"),
        caption=text,
        parse_mode="Markdown",
        reply_markup=InlineKeyboardMarkup(keyboard)
    )
    context.user_data["generate_msg_id"] = msg.message_id

    return GENERATE_NETWORK


async def receive_generate_network(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Receive and parse network from user's input for wallet generation."""
    text = update.message.text.strip()
    chat_id = update.message.chat_id
    user_id = update.effective_user.id

    try:
        await update.message.delete()
    except Exception:
        pass

    if "generate_msg_id" in context.user_data:
        try:
            await context.bot.delete_message(chat_id, context.user_data["generate_msg_id"])
        except Exception:
            pass

    if text.lower().strip(" .!") in GENERATE_ALL_WORDS:
        return await generate_all_message(context, chat_id, user_id)

    network = detect_network_from_text(text)

    if not network:
        network_names = [f"{info['name']} ({key})" for key, info in NETWORKS.items()]
        networks_str = ", ".join(network_names)
        
        msg = await context.bot.send_photo(
            chat_id=chat_id,
            photo=open(get_banner_path("generate"), "rb"),
            caption=(
                "\u26a0\ufe0f *Network Not Recognized*\n\n"
                f"I couldn't understand which network you want.\n\n"
                f"_Available networks: {networks_str}_\n\n"
                "Please try again (e.g., 'Ethereum', 'BSC', 'Polygon')"
            ),
            parse_mode="Markdown",
            reply_markup=InlineKeyboardMarkup([[InlineKeyboardButton("Back", callback_data="main_menu")]])
        )
        context.user_data["generate_msg_id"] = msg.message_id
        return GENERATE_NETWORK

    context.user_data["generate_network"] = network
    info = NETWORKS[network]

    existing = db.get_wallet(user_id, network)
    if existing:
        keyboard = [
            [
                InlineKeyboardButton("Yes, Replace", callback_data="confirm_generate_ai"),
                InlineKeyboardButton("Cancel", callback_data="main_menu")
            ]
        ]
        msg = await context.bot.send_photo(
            chat_id=chat_id,
            photo=open(get_banner_path("generate"), "rb"),
            caption=(
                f"\u26a0\ufe0f *Warning*\n\n"
                f"You already have a {info['name']} wallet.\n"
                f"{REPLACE_ALL_NOTE}\n\n"
                f"Do you want to proceed?"
            ),
            parse_mode="Markdown",
            reply_markup=InlineKeyboardMarkup(keyboard)
        )
        context.user_data["generate_msg_id"] = msg.message_id
        return GENERATE_CONFIRM

    return await do_generate_wallet_ai(update, context, chat_id, network, user_id)


async def confirm_generate_ai(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Confirm wallet generation after warning."""
    query = update.callback_query
    await query.answer()
    
    chat_id = query.message.chat_id
    user_id = query.from_user.id
    network = context.user_data.get("generate_network")
    
    if not network:
        await query.message.delete()
        return ConversationHandler.END
    
    try:
        await query.message.delete()
    except Exception:
        pass
    
    return await do_generate_wallet_ai(update, context, chat_id, network, user_id, replace=True)


GENERATE_ALL_WORDS = ("all", "all wallets", "all networks", "every", "everything")
REPLACE_ALL_NOTE = (
    "All your wallets come from one recovery phrase, so a new wallet means a new phrase "
    "and new addresses on every network. Move your funds off the old addresses first."
)
PHRASE_SENT_NOTE = "\n\n\U0001F510 _Your recovery phrase is in the Vex app (Settings \u2192 Backup), protected by your PIN. It is never sent in chat._"
PHRASE_TITLES = {
    "new": "Your Recovery Phrase",
    "migrate": "Your Wallet Was Upgraded",
    "import": "Wallet Imported",
    "show": "Your Recovery Phrase",
}
PHRASE_INTRO = {
    "new": "Your wallets on every network come from these 12 words. Write them down and keep them somewhere safe.",
    "migrate": (
        "Vex wallets now come from a recovery phrase, so you can restore them on any Telegram account. "
        "Your wallets moved to new addresses made from the words below. "
        "Don't send funds to your old addresses any more."
    ),
    "import": "Your wallets were restored from this phrase.",
    "show": "These words are the key to all your Vex wallets.",
}


async def send_phrase_message(bot, user_id: int, phrase: str, reason: str = "show"):
    """The phrase is never sent in chat: point the user to the app, where it's shown behind a PIN."""
    return await send_phrase_app_notice(bot, user_id, reason)


_WALLET_INIT_LOCKS = {}


class WalletSetupRequired(Exception):
    """A new user must set a PIN and confirm their recovery phrase before any wallet is made."""


def needs_setup(user_id: int) -> bool:
    return not db.get_phrase(user_id) and not db.get_all_wallets(user_id)


def setup_phrase(user_id: int) -> str:
    """The not-yet-active phrase a new user backs up; their wallets are derived from it once confirmed."""
    phrase = db.get_pending_phrase(user_id)
    if not phrase:
        phrase = new_recovery_phrase()
        db.set_pending_phrase(user_id, phrase)
    return phrase


async def ensure_user_wallets(bot, user_id: int) -> bool:
    """New accounts no longer get wallets automatically: they're made after the PIN + phrase check."""
    return False


SETUP_TEXT = ("\U0001F510 <b>Create your Vex wallet</b>\n\n"
              "1. Set a 6-digit PIN\n2. Write down your 12-word recovery phrase\n3. Confirm 3 of the words\n\n"
              "Your wallet is created as soon as you finish. The phrase is shown only in the app, never in chat.")


async def send_setup_prompt(bot, chat_id: int):
    markup = app_button_markup("Create my wallet", "/setup")
    try:
        banner = get_banner_path("welcome")
        if markup and os.path.exists(banner):
            with open(banner, "rb") as photo:
                return await bot.send_photo(chat_id, photo=photo, caption=SETUP_TEXT, parse_mode="HTML",
                                            reply_markup=markup)
        return await bot.send_message(chat_id, SETUP_TEXT if markup else SETUP_TEXT.replace(
            "Your wallet is created", "Open the Vex app to start. Your wallet is created"), parse_mode="HTML",
            reply_markup=markup)
    except Exception as e:
        logger.warning(f"Setup prompt to {chat_id} failed: {e}")


async def create_phrase_wallets(bot, user_id: int, reason: str = "new", phrase: str = None):
    """Give the user wallets on every network from a (new) recovery phrase and DM it."""
    phrase = phrase or new_recovery_phrase()
    others = db.apply_phrase(user_id, phrase, derive_phrase_wallets(phrase))
    if db.get_pin(user_id) and reason != "import":
        db.set_backup_verified(user_id, False)
    logger.info(f"User {user_id} wallets set from a recovery phrase ({reason})")
    msg = await send_phrase_message(bot, user_id, phrase, reason) if bot else None
    for other in others:
        logger.info(f"Phrase wallets of user {other} moved to user {user_id}")
        try:
            await bot.send_message(
                other,
                "\U0001F510 *Wallets Moved*\n\n"
                "Your Vex wallets were imported into another Telegram account with your recovery "
                "phrase, so they were removed from this account.\n\n"
                "If this wasn't you, someone has your phrase: send /import here with it and move "
                "your funds to a new wallet right away.",
                parse_mode="Markdown")
        except Exception:
            pass
    return phrase, msg, others


async def generate_user_wallet(bot, user_id: int, network: str, replace: bool = False, force: bool = False) -> tuple:
    """(address, new_phrase_created). New users and replacements get a new phrase for
    every network; phrase users get the network derived from their phrase."""
    phrase = db.get_phrase(user_id)
    if not force and not phrase and not db.get_all_wallets(user_id):
        raise WalletSetupRequired()
    if replace or (not phrase and not db.get_all_wallets(user_id)):
        await create_phrase_wallets(bot, user_id, "new")
        return db.get_wallet(user_id, network)["address"], True
    if not db.get_wallet(user_id, network):
        if phrase:
            address, key = derive_phrase_wallets(phrase)[network]
            db.save_wallet(user_id, network, address, CryptoUtils.encrypt_private_key(key))
        else:
            address, key = WalletGenerator.wallet_for_user(user_id, network)
            enc = db.get_evm_wallet(user_id)["encrypted_private_key"] if key is None else CryptoUtils.encrypt_private_key(key)
            db.save_wallet(user_id, network, address, enc)
    return db.get_wallet(user_id, network)["address"], False


def wallets_md(user_id: int) -> str:
    groups = {}
    for network, info in NETWORKS.items():
        wallet = db.get_wallet(user_id, network)
        if wallet:
            groups.setdefault(wallet["address"], []).append(info["name"])
    return "\n\n".join(f"*{', '.join(names)}*\n`{addr}`" for addr, names in groups.items())


def wallets_ready_keyboard():
    return InlineKeyboardMarkup([
        [ikb("Deposit", callback_data="menu_deposit", ui_name="deposit"),
         ikb("Wallets", callback_data="menu_wallets", ui_name="wallet")],
        [ikb("Home", callback_data="main_menu", ui_name="home")],
    ])


async def generate_all_caption(bot, user_id: int) -> str:
    if needs_setup(user_id):
        raise WalletSetupRequired()
    new_phrase = False
    if False:
        pass
    else:
        new_phrase = False
        for network in NETWORKS:
            if not db.get_wallet(user_id, network):
                await generate_user_wallet(bot, user_id, network)
    return "\u2705 *All Wallets Ready*\n\n" + wallets_md(user_id) + (PHRASE_SENT_NOTE if new_phrase else "")


async def generate_all_callback(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not await check_callback_auth(update):
        return ConversationHandler.END
    query = update.callback_query
    await query.answer()
    await edit_message_with_banner(query, "generate", "*Generating all wallets...*", None)
    try:
        caption = await generate_all_caption(context.bot, query.from_user.id)
        await edit_message_with_banner(query, "generate", caption, wallets_ready_keyboard())
    except WalletSetupRequired:
        await send_setup_prompt(context.bot, query.message.chat_id)
    except Exception as e:
        logger.error(f"Error generating all wallets: {e}")
        await edit_message_with_banner(query, "generate", "*Error*\n\nCould not create your wallets. Try again.",
                                       get_back_button("menu_generate"))
    return ConversationHandler.END


async def generate_all_message(context, chat_id: int, user_id: int):
    msg = await context.bot.send_photo(
        chat_id=chat_id, photo=open(get_banner_path("generate"), "rb"),
        caption="*Generating all wallets...*", parse_mode="Markdown")
    try:
        caption = await generate_all_caption(context.bot, user_id)
        await msg.edit_caption(caption=caption, parse_mode="Markdown", reply_markup=wallets_ready_keyboard())
    except WalletSetupRequired:
        await send_setup_prompt(context.bot, chat_id)
    except Exception as e:
        logger.error(f"Error generating all wallets: {e}")
        await msg.edit_caption(caption="\u274c *Error*\n\nCould not create your wallets. Try again.",
                               parse_mode="Markdown", reply_markup=get_back_button("menu_generate"))
    return ConversationHandler.END


async def send_import_prompt(bot, chat_id: int, context, error: str = None):
    caption = (
        "\U0001F511 *Import Wallet*\n\n"
        "Send your 12-word (or 24-word) Vex recovery phrase.\n\n"
        "_Your message is deleted right away. The phrase's wallets replace the ones on this account._"
    )
    if error:
        caption = f"\u26a0\ufe0f *Invalid Phrase*\n\n{error}\n\n" + caption
    msg = await bot.send_photo(
        chat_id=chat_id, photo=open(get_banner_path("generate"), "rb"), caption=caption,
        parse_mode="Markdown",
        reply_markup=InlineKeyboardMarkup([[ikb("Cancel", callback_data="main_menu", ui_name="error", style="danger")]]))
    context.user_data["import_msg_id"] = msg.message_id


async def import_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    user_id = update.effective_user.id
    if not is_authorized(user_id):
        await update.message.reply_text("*You are not authorised to use the bot!*", parse_mode="Markdown")
        return ConversationHandler.END
    chat_id = update.message.chat_id
    if context.args:
        try:
            await update.message.delete()
        except Exception:
            pass
        return await handle_import_text(context.bot, chat_id, user_id, " ".join(context.args), context)
    await send_import_prompt(context.bot, chat_id, context)
    return IMPORT_PHRASE


async def import_menu_callback(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not await check_callback_auth(update):
        return ConversationHandler.END
    query = update.callback_query
    await query.answer()
    try:
        await query.message.delete()
    except Exception:
        pass
    await send_import_prompt(context.bot, query.message.chat_id, context)
    return IMPORT_PHRASE


async def receive_import_phrase(update: Update, context: ContextTypes.DEFAULT_TYPE):
    chat_id = update.message.chat_id
    text = update.message.text or ""
    try:
        await update.message.delete()
    except Exception:
        pass
    if "import_msg_id" in context.user_data:
        try:
            await context.bot.delete_message(chat_id, context.user_data.pop("import_msg_id"))
        except Exception:
            pass
    return await handle_import_text(context.bot, chat_id, update.effective_user.id, text, context)


async def handle_import_text(bot, chat_id: int, user_id: int, text: str, context):
    phrase = normalize_phrase(text)
    if not is_valid_phrase(phrase):
        await send_import_prompt(bot, chat_id, context,
                                 "That isn't a valid recovery phrase. Check the words and their order, then send it again.")
        return IMPORT_PHRASE
    current = {w["address"].lower() for w in db.get_all_wallets(user_id)}
    incoming = {a.lower() for a, _ in derive_phrase_wallets(phrase).values()}
    if current and not current <= incoming:
        context.user_data["import_phrase_enc"] = CryptoUtils.encrypt_private_key(phrase)
        await bot.send_photo(
            chat_id=chat_id, photo=open(get_banner_path("generate"), "rb"),
            caption=(
                "\u26a0\ufe0f *Replace Your Wallets?*\n\n"
                "Importing replaces the wallets on this account with the ones from the phrase.\n\n"
                "Move your funds off your current addresses first, unless you have their phrase."
            ),
            parse_mode="Markdown",
            reply_markup=InlineKeyboardMarkup([[
                ikb("Yes, Import", callback_data="import_ok", ui_name="success", style="success"),
                ikb("Cancel", callback_data="main_menu", ui_name="error", style="danger"),
            ]]))
        return IMPORT_CONFIRM
    return await finish_import(bot, chat_id, user_id, phrase)


async def import_confirm_callback(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not await check_callback_auth(update):
        return ConversationHandler.END
    query = update.callback_query
    await query.answer()
    enc = context.user_data.pop("import_phrase_enc", None)
    try:
        await query.message.delete()
    except Exception:
        pass
    if not enc:
        return ConversationHandler.END
    return await finish_import(context.bot, query.message.chat_id, query.from_user.id,
                               CryptoUtils.decrypt_private_key(enc))


async def finish_import(bot, chat_id: int, user_id: int, phrase: str):
    await create_phrase_wallets(bot, user_id, "import", phrase)
    await bot.send_photo(
        chat_id=chat_id, photo=open(get_banner_path("generate"), "rb"),
        caption="\u2705 *Wallet Imported*\n\n" + wallets_md(user_id),
        parse_mode="Markdown", reply_markup=wallets_ready_keyboard())
    return ConversationHandler.END


async def phrase_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    user_id = update.effective_user.id
    if not is_authorized(user_id):
        await update.message.reply_text("*You are not authorised to use the bot!*", parse_mode="Markdown")
        return
    phrase = db.get_phrase(user_id)
    if not phrase:
        await update.message.reply_text(
            "*No Recovery Phrase*\n\nYour wallets were made before recovery phrases. "
            "Use /generate to create phrase wallets, or /import to restore them from a phrase.",
            parse_mode="Markdown")
        return
    await send_phrase_message(context.bot, user_id, phrase, "show")
    if update.effective_chat.type != "private":
        await update.message.reply_text("Sent to your private chat with the bot.")


async def legacy_funds(user_id: int) -> list:
    """What each of the user's wallets still holds; a failed check counts as funded."""
    found = []
    for wallet in db.get_all_wallets(user_id):
        network, address = wallet["network"], wallet["address"]
        name = NETWORKS.get(network, {}).get("name", network)
        try:
            bal = await asyncio.wait_for(BalanceChecker.get_balance(network, address), 45)
            if bal.get("error"):
                found.append(f"{name}: balance check failed")
            elif Decimal(str(bal.get("balance") or "0")) >= Decimal("0.00000001"):
                found.append(f"{dec_str(Decimal(str(bal['balance'])))} {bal.get('symbol', '')} on {name}")
            for token_key, amount in (await asyncio.wait_for(token_balances(network, address), 45)).items():
                if amount >= Decimal("0.00000001"):
                    found.append(f"{dec_str(amount)} {TOKENS[token_key]['symbol']} on {name}")
        except Exception as e:
            found.append(f"{name}: balance check failed ({type(e).__name__})")
    return found


async def migrate_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Owner only: move users with old random-key wallets to recovery-phrase wallets."""
    if not is_admin(update.effective_user.id):
        return
    arg = (context.args[0] if context.args else "").lower()
    legacy = sorted({w["user_id"] for w in db.get_all_wallets_with_users()} - db.phrase_user_ids())
    if arg.lstrip("-").isdigit():
        target = int(arg)
        if target not in legacy:
            await update.message.reply_text(f"User {target} has no old wallets to switch.")
            return
        _, msg, _ = await create_phrase_wallets(context.bot, target, "migrate")
        await update.message.reply_text(
            f"User {target} switched to a recovery phrase. Old keys are in retired_wallets. "
            + ("Phrase delivered and pinned." if msg else "Phrase not delivered; they can get it with /phrase."))
        return
    if not legacy:
        await update.message.reply_text("Every user already has a recovery phrase.")
        return
    await update.message.reply_text(f"Checking the old wallets of {len(legacy)} users for funds...")
    funded = {}
    for uid in legacy:
        holdings = await legacy_funds(uid)
        if holdings:
            funded[uid] = holdings
    ready = [u for u in legacy if u not in funded]
    skipped = "".join(f"\n- {uid}: {', '.join(h)}" for uid, h in funded.items())
    if arg != "confirm":
        text = (f"Migration check\n\nReady to switch (empty old wallets): {len(ready)}\n"
                f"Skipped (funds on old wallets): {len(funded)}{skipped}\n\n"
                f"/migrate confirm switches the {len(ready)} ready users and DMs each their pinned phrase.\n"
                "/migrate <user_id> switches one skipped user anyway (old keys stay in retired_wallets).")
    else:
        delivered, undelivered = [], []
        for uid in ready:
            try:
                _, msg, _ = await create_phrase_wallets(context.bot, uid, "migrate")
                (delivered if msg else undelivered).append(uid)
            except Exception as e:
                logger.error(f"Migration failed for {uid}: {e}")
                undelivered.append(uid)
        text = (f"Migration done\n\nSwitched and phrase pinned: {len(delivered)}\n"
                f"Not delivered: {len(undelivered)}"
                + (f" ({', '.join(map(str, undelivered))}); they can get it with /phrase" if undelivered else "")
                + f"\nSkipped (funds on old wallets): {len(funded)}{skipped}")
    await update.message.reply_text(text[:4000])


def evm_network_names() -> str:
    names = [i["name"] for i in NETWORKS.values() if i.get("type") == "evm"]
    return ", ".join(names[:-1]) + " and " + names[-1] if len(names) > 1 else "".join(names)


def evm_shared_note(network: str) -> str:
    if NETWORKS.get(network, {}).get("type") != "evm":
        return ""
    return f"\n\n_Same address on {evm_network_names()}._"


async def do_generate_wallet_ai(update, context, chat_id: int, network: str, user_id: int,
                                replace: bool = False):
    """Generate wallet using AI conversational flow."""
    info = NETWORKS[network]
    bot = context.bot
    logger.info(f"User {user_id} generating {network} wallet via AI flow")

    msg = await context.bot.send_photo(
        chat_id=chat_id,
        photo=open(get_banner_path("generate"), "rb"),
        caption=f"*Generating {info['name']} wallet...*",
        parse_mode="Markdown"
    )

    try:
        address, new_phrase = await generate_user_wallet(bot, user_id, network, replace)
        logger.info(f"User {user_id} generated {network} wallet: {address[:10]}...")
        shared_note = evm_shared_note(network) + (PHRASE_SENT_NOTE if new_phrase else "")

        keyboard = [
            [
                InlineKeyboardButton("Check Balance", callback_data=f"refresh_{network}"),
                InlineKeyboardButton("Deposit", callback_data=f"deposit_{network}")
            ],
            [InlineKeyboardButton("Generate Another", callback_data="menu_generate")],
            [InlineKeyboardButton("Home", callback_data="main_menu")]
        ]

        await msg.edit_caption(
            caption=(
                f"\u2705 *Wallet Generated!*\n\n"
                f"*Network:* {info['name']}\n"
                f"*Address:*\n`{address}`{shared_note}"
            ),
            parse_mode="Markdown",
            reply_markup=InlineKeyboardMarkup(keyboard)
        )
    except WalletSetupRequired:
        await send_setup_prompt(bot, chat_id)
    except Exception as e:
        logger.error(f"Error generating wallet: {e}")
        await msg.edit_caption(
            caption=f"\u274c *Error*\n\n{str(e)}",
            parse_mode="Markdown",
            reply_markup=InlineKeyboardMarkup([[InlineKeyboardButton("Back", callback_data="menu_generate")]])
        )

    return ConversationHandler.END


async def generate_wallet(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not await check_callback_auth(update):
        return
    query = update.callback_query
    await query.answer()

    network = query.data.split("_")[1]
    user_id = query.from_user.id
    info = NETWORKS[network]

    existing = db.get_wallet(user_id, network)
    if existing:
        keyboard = [
            [
                InlineKeyboardButton(
                    "Yes, Replace",
                    callback_data=f"confirmgen_{network}"
                ),
                InlineKeyboardButton(
                    "Cancel",
                    callback_data="menu_generate"
                )
            ]
        ]
        text = (
            f"*Warning*\n\n"
            f"You already have a {info['name']} wallet.\n\n"
            f"{REPLACE_ALL_NOTE}"
        )
        await edit_message_with_banner(
            query, "generate", text, InlineKeyboardMarkup(keyboard)
        )
        return

    await do_generate_wallet(query, network, user_id)


async def confirm_generate_wallet(
    update: Update,
    context: ContextTypes.DEFAULT_TYPE
):
    if not await check_callback_auth(update):
        return
    query = update.callback_query
    await query.answer()

    network = query.data.split("_")[1]
    user_id = query.from_user.id

    await do_generate_wallet(query, network, user_id, replace=True)


async def do_generate_wallet(query, network: str, user_id: int, replace: bool = False):
    info = NETWORKS[network]
    bot = query.get_bot()
    logger.info(f"User {user_id} generating {network} wallet")

    await edit_message_with_banner(
        query, "generate", f"*Generating {info['name']} wallet...*", None
    )

    try:
        address, new_phrase = await generate_user_wallet(bot, user_id, network, replace)
        logger.info(f"User {user_id} generated {network} wallet: {address[:10]}...")
        shared_note = evm_shared_note(network) + (PHRASE_SENT_NOTE if new_phrase else "")

        keyboard = [
            [
                InlineKeyboardButton(
                    "Check Balance", callback_data=f"refresh_{network}"
                ),
                InlineKeyboardButton(
                    "Deposit", callback_data=f"deposit_{network}"
                )
            ],
            [InlineKeyboardButton("Generate Another", callback_data="menu_generate")],
            [InlineKeyboardButton("Home", callback_data="main_menu")]
        ]

        text = (
            f"*Wallet Generated!*\n\n"
            f"*Network:* {info['name']}\n"
            f"*Address:*\n`{address}`{shared_note}"
        )
        await edit_message_with_banner(
            query, "generate", text, InlineKeyboardMarkup(keyboard)
        )
    except WalletSetupRequired:
        await send_setup_prompt(bot, query.message.chat_id)
    except Exception as e:
        logger.error(f"Error generating wallet: {e}")
        await edit_message_with_banner(
            query, "generate", f"*Error*\n\n{str(e)}", get_back_button("menu_generate")
        )


def quick_pair_rows(user_id: int, action: str, token: str = None) -> list:
    """Buttons for the user's most-used token/network pairs, two per row."""
    try:
        pairs = db.get_top_pairs(user_id, action, token)
    except Exception as e:
        logger.warning(f"Quick pairs lookup failed: {e}")
        return []
    buttons = [
        ikb(f"{tk} {net}", callback_data=f"qp_{action}_{tk}_{net}", token=TOKENS[tk]["symbol"])
        for tk, net in pairs
        if tk in TOKENS and net in get_available_networks_for_token(tk)
    ]
    return [buttons[i:i + 2] for i in range(0, len(buttons), 2)]


@reuse_screens
@withdraw_cards(1)
async def quick_pair_selected(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Jump straight to the deposit address / withdraw amount step for a saved pair."""
    if not await check_callback_auth(update):
        return ConversationHandler.END
    query = update.callback_query
    _, action, token, network = query.data.split("_", 3)
    if token not in TOKENS or network not in get_available_networks_for_token(token):
        await query.answer("This pair is no longer available.", show_alert=True)
        return None
    if action == "dep":
        context.user_data["deposit_token"] = token
        context.user_data["deposit_network"] = network
        return await confirm_deposit_selection(update, context)
    clear_withdrawal_state(query.from_user.id, context)
    context.user_data["withdraw_token"] = token
    context.user_data["withdraw_network"] = network
    return await confirm_withdraw_selection(update, context)


@reuse_screens
async def show_deposit_menu(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not await check_callback_auth(update):
        return
    query = update.callback_query
    await query.answer()
    chat_id = query.message.chat_id

    try:
        await query.message.delete()
    except Exception:
        pass

    text = (
        "\U0001F4E5 *Deposit*\n\n"
        "Which token?\n\n"
        "_Type a token, e.g. USDT, ETH, SOL_"
    )

    keyboard = [
        *quick_pair_rows(update.effective_user.id, "dep"),
        [InlineKeyboardButton("\U0001F4CB Supported Tokens", callback_data="show_tokens_list_deposit")],
        [InlineKeyboardButton("Back", callback_data="main_menu")]
    ]

    msg = await send_rich_screen(
        context.bot, chat_id, "deposit", text, InlineKeyboardMarkup(keyboard), "Markdown"
    ) or await context.bot.send_photo(
        chat_id=chat_id,
        photo=open(get_banner_path("deposit"), "rb"),
        caption=text,
        parse_mode="Markdown",
        reply_markup=InlineKeyboardMarkup(keyboard)
    )
    context.user_data["deposit_msg_id"] = msg.message_id

    return DEPOSIT_TOKEN


@reuse_screens
async def receive_deposit_token(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Receive and parse token from user's natural language input for deposit."""
    text = update.message.text.strip()
    chat_id = update.message.chat_id
    user_id = update.effective_user.id

    try:
        await update.message.delete()
    except Exception:
        pass

    if "deposit_msg_id" in context.user_data:
        try:
            await context.bot.delete_message(chat_id, context.user_data["deposit_msg_id"])
        except Exception:
            pass

    token = detect_token_from_text(text)

    if not token:
        msg = await send_screen(
            context.bot, chat_id, "deposit",
            caption=(
                "\u26a0\ufe0f *Token Not Recognized*\n\n"
                f"I couldn't understand which token you want to deposit.\n\n"
                "Please try again (e.g., 'USDT', 'ETH', 'solana')\n\n"
                "_Tap Supported Tokens for the list_"
            ),
            parse_mode="Markdown",
            reply_markup=InlineKeyboardMarkup([
                *quick_pair_rows(update.effective_user.id, "dep"),
                [InlineKeyboardButton("\U0001F4CB Supported Tokens", callback_data="show_tokens_list_deposit")],
                [InlineKeyboardButton("Back", callback_data="main_menu")]
            ])
        )
        context.user_data["deposit_msg_id"] = msg.message_id
        return DEPOSIT_TOKEN

    context.user_data["deposit_token"] = token
    available_networks = get_available_networks_for_token(token)

    if len(available_networks) == 1:
        context.user_data["deposit_network"] = available_networks[0]
        return await ask_deposit_confirmation(update, context, chat_id)

    return await ask_deposit_network(update, context, chat_id, token)


async def ask_deposit_network(update, context, chat_id: int, token: str):
    networks_str = ", ".join(
        f"{NETWORKS.get(n, {}).get('name', n)} ({n})" for n in get_available_networks_for_token(token)
    )
    msg = await send_screen(
        context.bot, chat_id, "deposit",
        caption=(
            f"\U0001F4E5 *Deposit {token}*\n\n"
            f"Which network?\n\n"
            f"_{networks_str}_"
        ),
        parse_mode="Markdown",
        reply_markup=InlineKeyboardMarkup([
            *quick_pair_rows(update.effective_user.id, "dep", token),
            [InlineKeyboardButton("Back", callback_data="menu_deposit")]
        ])
    )
    context.user_data["deposit_msg_id"] = msg.message_id

    return DEPOSIT_NETWORK


@reuse_screens
async def receive_deposit_network(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Receive and parse network from user's natural language input for deposit."""
    text = update.message.text.strip()
    chat_id = update.message.chat_id

    try:
        await update.message.delete()
    except Exception:
        pass

    if "deposit_msg_id" in context.user_data:
        try:
            await context.bot.delete_message(chat_id, context.user_data["deposit_msg_id"])
        except Exception:
            pass

    token = context.user_data.get("deposit_token")
    available_networks = get_available_networks_for_token(token)

    network = detect_network_from_text(text)

    if not network or network not in available_networks:
        network_names = [f"{NETWORKS.get(n, {}).get('name', n)} ({n})" for n in available_networks]
        networks_str = ", ".join(network_names)
        msg = await send_screen(
            context.bot, chat_id, "deposit",
            caption=(
                f"\u26a0\ufe0f *Network Not Recognized*\n\n"
                f"I couldn't understand which network you want to use for {token}.\n\n"
                f"_Available networks: {networks_str}_\n\n"
                "Please try again (e.g., 'Polygon', 'BSC', 'Ethereum')"
            ),
            parse_mode="Markdown",
            reply_markup=InlineKeyboardMarkup([
            *quick_pair_rows(update.effective_user.id, "dep", token),
            [InlineKeyboardButton("Back", callback_data="menu_deposit")]
        ])
        )
        context.user_data["deposit_msg_id"] = msg.message_id
        return DEPOSIT_NETWORK

    context.user_data["deposit_network"] = network
    return await ask_deposit_confirmation(update, context, chat_id)


async def ask_deposit_confirmation(update: Update, context: ContextTypes.DEFAULT_TYPE, chat_id: int):
    """Ask user to confirm their token and network selection for deposit."""
    token = context.user_data.get("deposit_token")
    network = context.user_data.get("deposit_network")

    token_info = TOKENS.get(token, {})
    network_info = NETWORKS.get(network, {})

    keyboard = [
        [
            InlineKeyboardButton("\u2705 Yes, proceed", callback_data="confirm_deposit_selection"),
            InlineKeyboardButton("\u274c No, restart", callback_data="menu_deposit")
        ]
    ]

    msg = await send_screen(
        context.bot, chat_id, "deposit",
        caption=(
            f"\U0001F4E5 *Confirm Deposit*\n\n"
            f"{token_info.get('icon', '')} *Token:* {token_info.get('name', token)} ({token})\n"
            f"{network_info.get('icon', '')} *Network:* {network_info.get('name', network)}\n\n"
            "Is this correct?"
        ),
        parse_mode="Markdown",
        reply_markup=InlineKeyboardMarkup(keyboard)
    )
    context.user_data["deposit_msg_id"] = msg.message_id

    return DEPOSIT_CONFIRM_SELECTION


@reuse_screens
async def confirm_deposit_selection(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """User confirmed their token/network selection, show deposit address."""
    query = update.callback_query
    await query.answer()
    chat_id = query.message.chat_id
    user_id = query.from_user.id

    try:
        await query.message.delete()
    except Exception:
        pass

    token = context.user_data.get("deposit_token")
    network = context.user_data.get("deposit_network")
    if token in TOKENS and network:
        try:
            db.record_pair_use(user_id, "dep", token, network)
        except Exception as e:
            logger.warning(f"Pair usage record failed: {e}")

    token_info = TOKENS.get(token, {})
    network_info = NETWORKS.get(network, {})

    wallet = db.get_wallet(user_id, network)
    if not wallet:
        keyboard = [
            [InlineKeyboardButton(f"\u2795 Generate {network_info['name']} Wallet", callback_data=f"gen_{network}")],
            [InlineKeyboardButton("\U0001F519 Back", callback_data="menu_deposit")]
        ]
        await context.bot.send_message(
            chat_id=chat_id,
            text=f"\u26a0\ufe0f *No {network_info['name']} Wallet*\n\nGenerate a wallet first to deposit.",
            parse_mode="Markdown",
            reply_markup=InlineKeyboardMarkup(keyboard)
        )
        return ConversationHandler.END

    address = wallet["address"]
    qr_buffer = generate_qr_code(address)

    if is_contract_token(token, network):
        token_balance_result = await BalanceChecker.get_token_balance(token, network, address)
        if "error" in token_balance_result:
            balance_display = f"`0` {token}"
        else:
            balance_display = f"`{token_balance_result.get('balance', '0')}` {token}"
    else:
        if network == "SOLANA":
            balance_result = await BalanceChecker.get_solana_balance(address)
        elif network == "TRON":
            balance_result = await BalanceChecker.get_tron_balance(address)
        elif network == "LTC":
            balance_result = await BalanceChecker.get_ltc_balance(address)
        elif network == "BTC":
            balance_result = await BalanceChecker.get_btc_balance(address)
        elif network == "TON":
            balance_result = await BalanceChecker.get_balance(network, address)
        else:
            balance_result = await BalanceChecker.get_evm_balance(network, address)
        
        if isinstance(balance_result, dict):
            if "error" in balance_result:
                balance_display = f"`0` {token}"
            else:
                balance_display = f"`{balance_result.get('balance', '0')}` {token}"
        else:
            balance_display = f"`{balance_result}` {token}"

    keyboard = [
        [copy_address_button(address)],
        [InlineKeyboardButton("\U0001F504 Refresh Balance", callback_data=f"refresh_dep_{token}_{network}")],
        [InlineKeyboardButton("\U0001F3E0 Main Menu", callback_data="main_menu")]
    ]

    caption_text = (
        f"\U0001F4E5 *Deposit {token}*\n\n"
        f"{token_info.get('icon', '')} *Token:* {token}\n"
        f"{network_info.get('icon', '')} *Network:* {network_info.get('name', network)}\n\n"
        f"\U0001F4CD *Deposit Address:*\n`{address}`\n\n"
        f"\U0001F4B0 *Current Balance:* {balance_display}\n\n"
        f"\u26a0\ufe0f _Only send {token} on {network_info.get('name', network)} network!_"
    )

    if await send_rich_screen(
        context.bot, chat_id, "deposit", caption_text, InlineKeyboardMarkup(keyboard), "Markdown", qr=address,
        card=address_card_spec(token, network_info.get("name", network), address, balance_display, user_id=user_id)
    ):
        return ConversationHandler.END

    if qr_buffer:
        await context.bot.send_photo(
            chat_id=chat_id,
            photo=qr_buffer,
            caption=caption_text,
            parse_mode="Markdown",
            reply_markup=InlineKeyboardMarkup(keyboard)
        )
    else:
        await context.bot.send_message(
            chat_id=chat_id,
            text=caption_text,
            parse_mode="Markdown",
            reply_markup=InlineKeyboardMarkup(keyboard)
        )

    return ConversationHandler.END


@reuse_screens
async def show_deposit_address(
    update: Update,
    context: ContextTypes.DEFAULT_TYPE
):
    if not await check_callback_auth(update):
        return
    query = update.callback_query
    await query.answer()
    chat_id = query.message.chat_id

    network = query.data.split("_")[1]
    user_id = query.from_user.id
    wallet = db.get_wallet(user_id, network)
    info = NETWORKS[network]

    if not wallet:
        keyboard = [
            [InlineKeyboardButton(
                f"Generate {info['name']} Wallet",
                callback_data=f"gen_{network}"
            )],
            [InlineKeyboardButton("Back", callback_data="menu_deposit")]
        ]
        await edit_message_with_banner(
            query, "deposit",
            f"*No Wallet Found*\n\nYou don't have a {info['name']} wallet yet.\n"
            f"Generate one first to get a deposit address.",
            InlineKeyboardMarkup(keyboard)
        )
        return

    if network == "SOLANA":
        explorer_url = f"{info['explorer']}/account/{wallet['address']}"
    elif network == "TRON":
        explorer_url = f"{info['explorer']}/#/address/{wallet['address']}"
    else:
        explorer_url = f"{info['explorer']}/address/{wallet['address']}"

    keyboard = [
        [copy_address_button(wallet["address"])],
        [InlineKeyboardButton(
            "\U0001F310 View on Explorer",
            url=explorer_url
        )],
        [
            InlineKeyboardButton(
                "\U0001F504 Refresh Balance",
                callback_data=f"refresh_dep_{info['symbol']}_{network}"
            ),
            InlineKeyboardButton(
                "\U0001F4E4 Withdraw",
                callback_data=f"withdraw_{network}"
            )
        ],
        [InlineKeyboardButton(
            "\U0001F519 Back",
            callback_data="menu_deposit"
        )],
        [InlineKeyboardButton(
            "\U0001F3E0 Main Menu",
            callback_data="main_menu"
        )]
    ]

    text = (
        f"*Deposit {info['symbol']}*\n\n"
        f"*Network:* {info['name']}\n\n"
        f"*Your Deposit Address:*\n`{wallet['address']}`\n\n"
        f"Tap the address to copy it.\n\n"
        f"*Important:* Only send {info['symbol']} and {info['name']} tokens to this address!"
    )

    if await replace_with_rich(
        query, "deposit", text, InlineKeyboardMarkup(keyboard), "Markdown", qr=wallet["address"],
        card=address_card_spec(info["symbol"], info["name"], wallet["address"], user_id=user_id)
    ):
        return

    # Try to edit the message first, fall back to delete/send for QR code
    try:
        if query.message.photo:
            await query.message.edit_caption(
                caption=text,
                parse_mode="Markdown",
                reply_markup=InlineKeyboardMarkup(keyboard)
            )
            return
    except Exception:
        pass

    # Need to send new message with QR code
    try:
        await query.message.delete()
    except Exception:
        pass

    qr_image = generate_qr_code(wallet['address'])
    if qr_image:
        from telegram import InputFile
        await context.bot.send_photo(
            chat_id=chat_id,
            photo=InputFile(qr_image, filename="deposit_qr.png"),
            caption=text,
            parse_mode="Markdown",
            reply_markup=InlineKeyboardMarkup(keyboard)
        )
    else:
        await context.bot.send_message(
            chat_id=chat_id,
            text=text,
            parse_mode="Markdown",
            reply_markup=InlineKeyboardMarkup(keyboard)
        )


@reuse_screens
async def show_token_deposit_networks(
    update: Update,
    context: ContextTypes.DEFAULT_TYPE
):
    if not await check_callback_auth(update):
        return
    query = update.callback_query
    await query.answer()

    token = query.data.split("_")[2]
    token_info = TOKENS.get(token)

    if not token_info:
        await edit_message_with_banner(
            query, "deposit", "*Token not found.*", get_back_button("menu_deposit")
        )
        return

    keyboard = []
    for network_key in token_info["networks"].keys():
        network_info = NETWORKS.get(network_key, {})
        btn = InlineKeyboardButton(
            f"{network_info.get('name', network_key)}",
            callback_data=f"tokendep_{token}_{network_key}"
        )
        keyboard.append([btn])

    keyboard.append([InlineKeyboardButton("Back", callback_data="menu_deposit")])

    text = f"*Deposit {token_info['symbol']}*\n\nSelect the network to deposit:"
    await edit_message_with_banner(
        query, "deposit", text, InlineKeyboardMarkup(keyboard)
    )


@reuse_screens
async def show_token_deposit_address(
    update: Update,
    context: ContextTypes.DEFAULT_TYPE
):
    if not await check_callback_auth(update):
        return
    query = update.callback_query
    await query.answer()
    chat_id = query.message.chat_id

    parts = query.data.split("_")
    token = parts[1]
    network = parts[2]

    token_info = TOKENS.get(token)
    network_info = NETWORKS.get(network)
    user_id = query.from_user.id
    wallet = db.get_wallet(user_id, network)

    if not wallet:
        keyboard = [
            [InlineKeyboardButton(
                f"Generate {network_info['name']} Wallet",
                callback_data=f"gen_{network}"
            )],
            [InlineKeyboardButton("Back", callback_data=f"deposit_token_{token}")]
        ]
        await edit_message_with_banner(
            query, "deposit",
            f"*No Wallet Found*\n\nYou need a {network_info['name']} wallet to receive "
            f"{token_info['symbol']}.\nGenerate one first.",
            InlineKeyboardMarkup(keyboard)
        )
        return

    if network == "SOLANA":
        explorer_url = f"{network_info['explorer']}/account/{wallet['address']}"
    elif network == "TRON":
        explorer_url = f"{network_info['explorer']}/#/address/{wallet['address']}"
    else:
        explorer_url = f"{network_info['explorer']}/address/{wallet['address']}"

    keyboard = [
        [copy_address_button(wallet["address"])],
        [InlineKeyboardButton(
            "\U0001F310 View on Explorer",
            url=explorer_url
        )],
        [InlineKeyboardButton(
            "\U0001F519 Back",
            callback_data=f"deposit_token_{token}"
        )],
        [InlineKeyboardButton(
            "\U0001F3E0 Main Menu",
            callback_data="main_menu"
        )]
    ]

    text = (
        f"*Deposit {token_info['symbol']}*\n\n"
        f"*Network:* {network_info['name']}\n\n"
        f"*Your Deposit Address:*\n`{wallet['address']}`\n\n"
        f"Tap the address to copy it.\n\n"
        f"*Important:* Only send {token_info['symbol']} ({network_info['name']} network) "
        f"to this address!"
    )

    if await replace_with_rich(
        query, "deposit", text, InlineKeyboardMarkup(keyboard), "Markdown", qr=wallet["address"],
        card=address_card_spec(token_info["symbol"], network_info["name"], wallet["address"], user_id=user_id)
    ):
        return

    # Try to edit the message first, fall back to delete/send for QR code
    try:
        if query.message.photo:
            await query.message.edit_caption(
                caption=text,
                parse_mode="Markdown",
                reply_markup=InlineKeyboardMarkup(keyboard)
            )
            return
    except Exception:
        pass

    # Need to send new message with QR code
    try:
        await query.message.delete()
    except Exception:
        pass

    qr_image = generate_qr_code(wallet['address'])
    if qr_image:
        from telegram import InputFile
        await context.bot.send_photo(
            chat_id=chat_id,
            photo=InputFile(qr_image, filename="deposit_qr.png"),
            caption=text,
            parse_mode="Markdown",
            reply_markup=InlineKeyboardMarkup(keyboard)
        )
    else:
        await context.bot.send_message(
            chat_id=chat_id,
            text=text,
            parse_mode="Markdown",
            reply_markup=InlineKeyboardMarkup(keyboard)
        )


@reuse_screens
async def show_combo_deposit(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not await check_callback_auth(update):
        return
    query = update.callback_query
    await query.answer("Loading...")
    chat_id = query.message.chat_id

    parts = query.data.split("_")
    token = parts[2]
    network = parts[3]

    token_info = TOKENS.get(token)
    network_info = NETWORKS.get(network)
    user_id = query.from_user.id
    wallet = db.get_wallet(user_id, network)

    network_short = network
    if network == "TRON":
        network_short = "TRX"
    elif network == "SOLANA":
        network_short = "SOL"

    if not wallet:
        keyboard = [
            [InlineKeyboardButton(
                f"Create {network_info['name']} Wallet",
                callback_data=f"gen_{network}"
            )],
            [InlineKeyboardButton("Back", callback_data="menu_deposit")]
        ]
        text = f"*No Wallet*\nCreate a {network_info['name']} wallet first."
        await edit_message_with_banner(
            query, "deposit", text, InlineKeyboardMarkup(keyboard)
        )
        return

    is_native = token_info.get("native", False)
    if is_native:
        balance_info = await BalanceChecker.get_balance(network, wallet["address"])
    else:
        balance_info = await BalanceChecker.get_token_balance(token, network, wallet["address"])
    balance_str = balance_info.get("balance", "0")

    if network == "SOLANA":
        explorer_url = f"{network_info['explorer']}/account/{wallet['address']}"
    elif network == "TRON":
        explorer_url = f"{network_info['explorer']}/#/address/{wallet['address']}"
    else:
        explorer_url = f"{network_info['explorer']}/address/{wallet['address']}"

    keyboard = [
        [copy_address_button(wallet["address"])],
        [InlineKeyboardButton("Refresh", callback_data=f"refresh_dep_{token}_{network}")],
        [InlineKeyboardButton("Explorer", url=explorer_url)],
        [InlineKeyboardButton("Back", callback_data="menu_deposit")],
        [InlineKeyboardButton("Home", callback_data="main_menu")]
    ]

    text = (
        f"*Deposit {token}[{network_short}]*\n\n"
        f"Balance: {balance_str} {token}\n\n"
        f"*Address:*\n`{wallet['address']}`"
    )

    if await replace_with_rich(
        query, "deposit", text, InlineKeyboardMarkup(keyboard), "Markdown", qr=wallet["address"],
        card=address_card_spec(token, network_info["name"], wallet["address"], balance_str, user_id=user_id)
    ):
        return

    # Try to edit the message first, fall back to delete/send for QR code
    try:
        if query.message.photo:
            await query.message.edit_caption(
                caption=text,
                parse_mode="Markdown",
                reply_markup=InlineKeyboardMarkup(keyboard)
            )
            return
    except Exception:
        pass

    # Need to send new message with QR code
    try:
        await query.message.delete()
    except Exception:
        pass

    qr_image = generate_qr_code(wallet['address'])
    if qr_image:
        from telegram import InputFile
        await context.bot.send_photo(
            chat_id=chat_id,
            photo=InputFile(qr_image, filename="deposit_qr.png"),
            caption=text,
            parse_mode="Markdown",
            reply_markup=InlineKeyboardMarkup(keyboard)
        )
    else:
        await context.bot.send_message(
            chat_id=chat_id,
            text=text,
            parse_mode="Markdown",
            reply_markup=InlineKeyboardMarkup(keyboard)
        )


async def refresh_deposit_balance(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not await check_callback_auth(update):
        return
    query = update.callback_query
    await query.answer("Refreshing...")

    parts = query.data.split("_")
    token = parts[2]
    network = parts[3]

    token_info = TOKENS.get(token)
    network_info = NETWORKS.get(network)
    user_id = query.from_user.id
    wallet = db.get_wallet(user_id, network)

    network_short = network
    if network == "TRON":
        network_short = "TRX"
    elif network == "SOLANA":
        network_short = "SOL"

    if not wallet:
        return

    is_native = token_info.get("native", False)
    if is_native:
        balance_info = await BalanceChecker.get_balance(network, wallet["address"])
    else:
        balance_info = await BalanceChecker.get_token_balance(token, network, wallet["address"])
    balance_str = balance_info.get("balance", "0")

    if network == "SOLANA":
        explorer_url = f"{network_info['explorer']}/account/{wallet['address']}"
    elif network == "TRON":
        explorer_url = f"{network_info['explorer']}/#/address/{wallet['address']}"
    else:
        explorer_url = f"{network_info['explorer']}/address/{wallet['address']}"

    keyboard = [
        [copy_address_button(wallet["address"])],
        [InlineKeyboardButton("Refresh", callback_data=f"refresh_dep_{token}_{network}")],
        [InlineKeyboardButton("Explorer", url=explorer_url)],
        [InlineKeyboardButton("Back", callback_data="menu_deposit")],
        [InlineKeyboardButton("Home", callback_data="main_menu")]
    ]

    text = (
        f"*Deposit {token}[{network_short}]*\n\n"
        f"Balance: {balance_str} {token}\n\n"
        f"*Address:*\n`{wallet['address']}`"
    )
    card = address_card_spec(token, network_info["name"], wallet["address"], balance_str, user_id=user_id)
    if await replace_with_rich(
        query, "deposit", text, InlineKeyboardMarkup(keyboard), "Markdown", qr=wallet["address"], card=card
    ) or await replace_with_card_photo(query, card, InlineKeyboardMarkup(keyboard)):
        return
    await edit_message_with_banner(
        query, "deposit", text, InlineKeyboardMarkup(keyboard)
    )


@withdraw_cards(2)
async def show_combo_withdraw(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not await check_callback_auth(update):
        return ConversationHandler.END
    query = update.callback_query
    await query.answer("Loading...")

    parts = query.data.split("_")
    token = parts[2]
    network = parts[3]

    token_info = TOKENS.get(token)
    network_info = NETWORKS.get(network)
    user_id = query.from_user.id
    clear_withdrawal_state(user_id, context)
    wallet = db.get_wallet(user_id, network)

    network_short = network
    if network == "TRON":
        network_short = "TRX"
    elif network == "SOLANA":
        network_short = "SOL"

    if not wallet:
        keyboard = [
            [InlineKeyboardButton(
                f"Create {network_info['name']} Wallet",
                callback_data=f"gen_{network}"
            )],
            [InlineKeyboardButton("Back", callback_data="menu_withdraw")]
        ]
        await edit_message_with_banner(
            query, "withdraw",
            f"*No Wallet*\nCreate a {network_info['name']} wallet first.",
            InlineKeyboardMarkup(keyboard)
        )
        return ConversationHandler.END

    # Use internal ledger balance instead of on-chain balance
    # This allows cross-network withdrawals
    is_native = token_info.get("native", False)
    if is_native:
        ledger_asset = get_ledger_asset(network)
    else:
        ledger_asset = get_ledger_asset(network, token)
    internal_balance = await get_withdrawable_balance(user_id, network, None if is_native else token)
    balance_str = str(internal_balance)

    context.user_data["withdraw_network"] = network
    context.user_data["withdraw_token"] = token
    context.user_data["withdraw_balance"] = balance_str
    context.user_data["withdraw_is_native"] = is_native
    if not is_native and token_info and network in token_info.get("networks", {}):
        network_data = token_info["networks"][network]
        if isinstance(network_data, dict) and "address" in network_data:
            context.user_data["withdraw_token_address"] = network_data["address"]
        else:
            context.user_data["withdraw_token_address"] = None
    else:
        context.user_data["withdraw_token_address"] = None

    keyboard = [[InlineKeyboardButton("Cancel", callback_data="cancel_withdraw")]]

    text = (
        f"*Withdraw {token}[{network_short}]*\n\n"
        f"Network: {network_info['name']}\n"
        f"Available: {balance_str} {token}\n\n"
        f"Step 1/3: Enter amount\nReply with the amount (e.g., 0.1)"
    )
    await edit_message_with_banner(
        query, "withdraw", text, InlineKeyboardMarkup(keyboard)
    )

    return WITHDRAW_AMOUNT


@withdraw_cards(1)
async def show_token_withdraw_networks(
    update: Update,
    context: ContextTypes.DEFAULT_TYPE
):
    if not await check_callback_auth(update):
        return
    query = update.callback_query
    await query.answer()
    user_id = query.from_user.id
    clear_withdrawal_state(user_id, context)

    token = query.data.split("_")[2]
    token_info = TOKENS.get(token)

    if not token_info:
        await edit_message_with_banner(
            query, "withdraw", "*Token not found.*", get_back_button("menu_withdraw")
        )
        return

    keyboard = []
    for network_key in token_info["networks"].keys():
        network_info = NETWORKS.get(network_key, {})
        btn = InlineKeyboardButton(
            f"{network_info.get('name', network_key)}",
            callback_data=f"tokenwd_{token}_{network_key}"
        )
        keyboard.append([btn])

    keyboard.append([InlineKeyboardButton("Back", callback_data="menu_withdraw")])

    text = f"*Withdraw {token_info['symbol']}*\n\nSelect the network to withdraw:"
    await edit_message_with_banner(
        query, "withdraw", text, InlineKeyboardMarkup(keyboard)
    )


@withdraw_cards(2)
async def show_token_withdraw_info(
    update: Update,
    context: ContextTypes.DEFAULT_TYPE
):
    if not await check_callback_auth(update):
        return
    query = update.callback_query
    await query.answer("Checking token balance...")

    parts = query.data.split("_")
    token = parts[1]
    network = parts[2]

    token_info = TOKENS.get(token)
    network_info = NETWORKS.get(network)
    user_id = query.from_user.id
    clear_withdrawal_state(user_id, context)
    wallet = db.get_wallet(user_id, network)

    if not wallet:
        keyboard = [
            [InlineKeyboardButton(
                f"Generate {network_info['name']} Wallet",
                callback_data=f"gen_{network}"
            )],
            [InlineKeyboardButton("Back", callback_data=f"withdraw_token_{token}")]
        ]
        await edit_message_with_banner(
            query, "withdraw",
            f"*No Wallet Found*\n\nYou need a {network_info['name']} wallet to withdraw "
            f"{token_info['symbol']}.",
            InlineKeyboardMarkup(keyboard)
        )
        return ConversationHandler.END

    # Use internal ledger balance instead of on-chain balance
    # This allows cross-network withdrawals (e.g., deposit on BSC, withdraw on TRC20)
    ledger_asset = get_ledger_asset(network, token)
    internal_balance = await get_withdrawable_balance(user_id, network, token)
    balance_str = str(internal_balance)

    network_token = token_info["networks"][network]
    is_native = network_token.get("native", False)

    context.user_data["withdraw_network"] = network
    context.user_data["withdraw_balance"] = balance_str
    context.user_data["withdraw_token"] = token
    context.user_data["withdraw_token_address"] = None if is_native else network_token["address"]

    keyboard = [[InlineKeyboardButton("Cancel", callback_data="cancel_withdraw")]]

    text = (
        f"*Withdraw {token_info['symbol']}*\n\n"
        f"*Network:* {network_info['name']}\n"
        f"*Available:* `{balance_str} {token_info['symbol']}`\n\n"
        f"*Step 1/3:* Enter the amount to withdraw:\n\n"
        f"Reply with the amount (e.g., 10)"
    )
    await edit_message_with_banner(
        query, "withdraw", text, InlineKeyboardMarkup(keyboard)
    )

    return WITHDRAW_AMOUNT


BALANCE_PICK_TEXT = "\U0001F4B0 *Check Balance*\n\nChoose a network, or tap *All networks*."


def balance_picker_keyboard(user_id: int) -> list:
    """Network buttons for the balance check: All networks first, then each network the user has."""
    have = {w["network"] for w in (db.get_all_wallets(user_id) or [])}
    nets = [k for k in NETWORKS if k in have] or list(NETWORKS)
    buttons = [ikb(NETWORKS[k]["name"], callback_data=f"balance_{k}", token=NETWORKS[k]["symbol"]) for k in nets]
    rows = [[ikb("All networks", callback_data="balance_all", ui_name="explorer", style="primary")]]
    rows += [buttons[i:i + 2] for i in range(0, len(buttons), 2)]
    rows.append([InlineKeyboardButton("Back", callback_data="main_menu")])
    return rows


async def show_balance_menu(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not await check_callback_auth(update):
        return
    query = update.callback_query
    await query.answer()
    chat_id = query.message.chat_id
    user_id = query.from_user.id

    try:
        await query.message.delete()
    except Exception:
        pass

    text = BALANCE_PICK_TEXT
    keyboard = balance_picker_keyboard(user_id)

    msg = await send_rich_screen(
        context.bot, chat_id, "balance", text, InlineKeyboardMarkup(keyboard), "Markdown"
    ) or await context.bot.send_photo(
        chat_id=chat_id,
        photo=open(get_banner_path("balance"), "rb"),
        caption=text,
        parse_mode="Markdown",
        reply_markup=InlineKeyboardMarkup(keyboard)
    )
    context.user_data["balance_msg_id"] = msg.message_id

    return BALANCE_NETWORK


async def receive_balance_network(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Receive and parse network from user's input for balance check."""
    text = update.message.text.strip().lower()
    chat_id = update.message.chat_id
    user_id = update.effective_user.id

    try:
        await update.message.delete()
    except Exception:
        pass

    prompt_id = context.user_data.pop("balance_msg_id", None)
    prompt = Message(prompt_id, datetime.now(), Chat(chat_id, "private")) if prompt_id else None

    if text == "all":
        return await do_check_balance_all(update, context, chat_id, user_id, edit=prompt)

    network = detect_network_from_text(text)

    if not network:
        network_names = [f"{info['name']} ({key})" for key, info in NETWORKS.items()]
        networks_str = ", ".join(network_names)
        if prompt is not None:
            try:
                await context.bot.delete_message(chat_id, prompt_id)
            except Exception:
                pass

        msg = await context.bot.send_photo(
            chat_id=chat_id,
            photo=open(get_banner_path("balance"), "rb"),
            caption=(
                "\u26a0\ufe0f *Network Not Recognized*\n\n"
                f"I couldn't understand which network you want.\n\n"
                f"_Available networks: {networks_str}_\n\n"
                "Type 'all' for all balances, or a network name (e.g., 'Ethereum', 'BSC')"
            ),
            parse_mode="Markdown",
            reply_markup=InlineKeyboardMarkup([[InlineKeyboardButton("Back", callback_data="main_menu")]])
        )
        context.user_data["balance_msg_id"] = msg.message_id
        return BALANCE_NETWORK

    return await do_check_balance_network(update, context, chat_id, user_id, network, edit=prompt)


async def _drop_message(bot, message):
    key = _msg_key(message)
    if key is not None:
        try:
            await bot.delete_message(key[0], key[1])
        except Exception:
            pass


async def do_check_balance_all(update, context, chat_id: int, user_id: int, edit=None):
    """Check all balances using AI conversational flow."""
    wallets = db.get_all_wallets(user_id)
    if not wallets:
        await _drop_message(context.bot, edit)
        keyboard = [[InlineKeyboardButton("Home", callback_data="main_menu")]]
        await context.bot.send_photo(
            chat_id=chat_id,
            photo=open(get_banner_path("balance"), "rb"),
            caption="*No Wallets*\nGenerate a wallet first.",
            parse_mode="Markdown",
            reply_markup=InlineKeyboardMarkup(keyboard)
        )
        return ConversationHandler.END

    await _chat_action(context.bot, chat_id)
    caption, png = await build_balance_screen(wallets, context.bot, user_id=user_id)
    keyboard = InlineKeyboardMarkup([
        [InlineKeyboardButton("Refresh", callback_data="balance_all"),
         InlineKeyboardButton("Check Another", callback_data="menu_balance")],
        [InlineKeyboardButton("Back", callback_data="menu_balance")]
    ])
    await send_image_screen(context.bot, chat_id, "balance", caption, keyboard, png, edit=edit)
    return ConversationHandler.END


async def do_check_balance_network(update, context, chat_id: int, user_id: int, network: str, edit=None):
    """Check balance for a specific network using AI conversational flow."""
    wallet = db.get_wallet(user_id, network)
    info = NETWORKS[network]

    if not wallet:
        await _drop_message(context.bot, edit)
        keyboard = [
            [InlineKeyboardButton(f"Generate {info['name']} Wallet", callback_data=f"gen_{network}")],
            [InlineKeyboardButton("Home", callback_data="main_menu")]
        ]
        await context.bot.send_photo(
            chat_id=chat_id,
            photo=open(get_banner_path("balance"), "rb"),
            caption=f"*No {info['name']} Wallet*\nGenerate one first.",
            parse_mode="Markdown",
            reply_markup=InlineKeyboardMarkup(keyboard)
        )
        return ConversationHandler.END

    await _chat_action(context.bot, chat_id)
    caption, png = await build_balance_screen([wallet], context.bot, user_id=user_id)
    keyboard = InlineKeyboardMarkup([
        [InlineKeyboardButton("Refresh", callback_data=f"balance_{network}"),
         InlineKeyboardButton("Withdraw", callback_data=f"withdraw_{network}")],
        [copy_address_button(wallet["address"])],
        [InlineKeyboardButton("Back", callback_data="menu_balance")]
    ])
    await send_image_screen(context.bot, chat_id, "balance", caption, keyboard, png, edit=edit)
    return ConversationHandler.END


async def check_balance_pick(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Network button on the balance picker: show that balance and end the typed-network prompt."""
    context.user_data.pop("balance_msg_id", None)
    await check_balance(update, context)
    return ConversationHandler.END


async def check_balance(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not await check_callback_auth(update):
        return
    query = update.callback_query
    await query.answer("Fetching...")

    network = query.data.split("_")[1]
    user_id = query.from_user.id

    if network == "all":
        wallets = db.get_all_wallets(user_id)
        if not wallets:
            await edit_message_with_banner(
                query, "balance", "*No Wallets*\nGenerate a wallet first.",
                get_back_button("menu_balance")
            )
            return

        caption, png = await build_balance_screen(wallets, context.bot, user_id=_uid(update))
        keyboard = InlineKeyboardMarkup([
            [InlineKeyboardButton("Refresh", callback_data="balance_all"),
             InlineKeyboardButton("Check Another", callback_data="menu_balance")],
            [InlineKeyboardButton("Back", callback_data="menu_balance")]
        ])
        await send_image_screen(context.bot, query.message.chat_id, "balance", caption, keyboard, png,
                                edit=query.message, note=_edit_note(query.data))
    else:
        wallet = db.get_wallet(user_id, network)
        info = NETWORKS[network]

        if not wallet:
            keyboard = [
                [InlineKeyboardButton(
                    f"Generate {info['name']} Wallet", callback_data=f"gen_{network}"
                )],
                [InlineKeyboardButton("Back", callback_data="menu_balance")]
            ]
            await edit_message_with_banner(
                query, "balance", f"*No {info['name']} Wallet*\nGenerate one first.",
                InlineKeyboardMarkup(keyboard)
            )
            return

        caption, png = await build_balance_screen([wallet], context.bot, user_id=_uid(update))
        keyboard = InlineKeyboardMarkup([
            [InlineKeyboardButton("Refresh", callback_data=f"balance_{network}"),
             InlineKeyboardButton("Withdraw", callback_data=f"withdraw_{network}")],
            [copy_address_button(wallet["address"])],
            [InlineKeyboardButton("Back", callback_data="menu_balance")]
        ])
        await send_image_screen(context.bot, query.message.chat_id, "balance", caption, keyboard, png,
                                edit=query.message, note=_edit_note(query.data))


@withdraw_cards(1)
async def show_withdraw_menu(
    update: Update,
    context: ContextTypes.DEFAULT_TYPE
):
    if not await check_callback_auth(update):
        return
    query = update.callback_query
    await query.answer()
    chat_id = query.message.chat_id
    user_id = query.from_user.id
    clear_withdrawal_state(user_id, context)

    try:
        await query.message.delete()
    except Exception:
        pass

    text = (
        "\U0001F4E4 *Withdraw*\n\n"
        "Which token?\n\n"
        "_Type a token, e.g. USDT, ETH, SOL_"
    )

    keyboard = [
        *quick_pair_rows(update.effective_user.id, "wd"),
        [InlineKeyboardButton("\U0001F4CB Supported Tokens", callback_data="show_tokens_list_withdraw")],
        [InlineKeyboardButton("Back", callback_data="main_menu")]
    ]

    msg = await send_rich_screen(
        context.bot, chat_id, "withdraw", text, InlineKeyboardMarkup(keyboard), "Markdown"
    ) or await context.bot.send_photo(
        chat_id=chat_id,
        photo=open(get_banner_path("withdraw"), "rb"),
        caption=text,
        parse_mode="Markdown",
        reply_markup=InlineKeyboardMarkup(keyboard)
    )
    context.user_data["withdraw_msg_id"] = msg.message_id

    return WITHDRAW_TOKEN


async def show_tokens_list_popup(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Show all supported tokens in a Telegram pop-up alert."""
    query = update.callback_query
    action = query.data.split("_")[-1]
    names = " \u00b7 ".join(TOKENS.keys())
    await query.answer(
        f"{len(TOKENS)} tokens supported\n\n{names}"[:200],
        show_alert=True,
    )
    if action == "withdraw":
        return WITHDRAW_TOKEN
    elif action == "deposit":
        return DEPOSIT_TOKEN
    return None


@withdraw_cards(1)
async def receive_withdraw_token(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Receive and parse token from user's natural language input."""
    text = update.message.text.strip()
    chat_id = update.message.chat_id
    user_id = update.effective_user.id

    try:
        await update.message.delete()
    except Exception:
        pass

    if "withdraw_msg_id" in context.user_data:
        try:
            await context.bot.delete_message(chat_id, context.user_data["withdraw_msg_id"])
        except Exception:
            pass

    token = detect_token_from_text(text)

    if not token:
        msg = await send_screen(
            context.bot, chat_id, "withdraw",
            caption=(
                "\u26a0\ufe0f *Token Not Recognized*\n\n"
                f"I couldn't understand which token you want to withdraw.\n\n"
                "Please try again (e.g., 'USDT', 'ETH', 'solana')"
            ),
            parse_mode="Markdown",
            reply_markup=InlineKeyboardMarkup([
            *quick_pair_rows(update.effective_user.id, "wd", token),
            [InlineKeyboardButton("Back", callback_data="menu_withdraw")]
        ])
        )
        context.user_data["withdraw_msg_id"] = msg.message_id
        return WITHDRAW_TOKEN

    context.user_data["withdraw_token"] = token
    token_info = TOKENS.get(token, {})
    available_networks = get_available_networks_for_token(token)

    if len(available_networks) == 1:
        context.user_data["withdraw_network"] = available_networks[0]
        return await ask_withdraw_confirmation(update, context, chat_id)

    network_names = [f"{NETWORKS.get(n, {}).get('name', n)} ({n})" for n in available_networks]
    networks_str = ", ".join(network_names)

    msg = await send_screen(
        context.bot, chat_id, "withdraw",
        caption=(
            f"\U0001F4E4 *Withdraw {token}*\n\n"
            f"Which network?\n\n"
            f"_{networks_str}_"
        ),
        parse_mode="Markdown",
        reply_markup=InlineKeyboardMarkup([
            *quick_pair_rows(update.effective_user.id, "wd", token),
            [InlineKeyboardButton("Back", callback_data="menu_withdraw")]
        ])
    )
    context.user_data["withdraw_msg_id"] = msg.message_id

    return WITHDRAW_NETWORK


@withdraw_cards(1)
async def receive_withdraw_network(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Receive and parse network from user's natural language input."""
    text = update.message.text.strip()
    chat_id = update.message.chat_id

    try:
        await update.message.delete()
    except Exception:
        pass

    if "withdraw_msg_id" in context.user_data:
        try:
            await context.bot.delete_message(chat_id, context.user_data["withdraw_msg_id"])
        except Exception:
            pass

    token = context.user_data.get("withdraw_token")
    available_networks = get_available_networks_for_token(token)

    network = detect_network_from_text(text)

    if not network or network not in available_networks:
        network_names = [f"{NETWORKS.get(n, {}).get('name', n)} ({n})" for n in available_networks]
        networks_str = ", ".join(network_names)
        msg = await send_screen(
            context.bot, chat_id, "withdraw",
            caption=(
                f"\u26a0\ufe0f *Network Not Recognized*\n\n"
                f"I couldn't understand which network you want to use for {token}.\n\n"
                f"_Available networks: {networks_str}_\n\n"
                "Please try again (e.g., 'Polygon', 'BSC', 'Ethereum')"
            ),
            parse_mode="Markdown",
            reply_markup=InlineKeyboardMarkup([
            *quick_pair_rows(update.effective_user.id, "wd", token),
            [InlineKeyboardButton("Back", callback_data="menu_withdraw")]
        ])
        )
        context.user_data["withdraw_msg_id"] = msg.message_id
        return WITHDRAW_NETWORK

    context.user_data["withdraw_network"] = network
    return await ask_withdraw_confirmation(update, context, chat_id)


async def ask_withdraw_confirmation(update: Update, context: ContextTypes.DEFAULT_TYPE, chat_id: int):
    """Ask user to confirm their token and network selection."""
    token = context.user_data.get("withdraw_token")
    network = context.user_data.get("withdraw_network")

    token_info = TOKENS.get(token, {})
    network_info = NETWORKS.get(network, {})

    keyboard = [
        [
            InlineKeyboardButton("\u2705 Yes, proceed", callback_data="confirm_withdraw_selection"),
            InlineKeyboardButton("\u274c No, restart", callback_data="menu_withdraw")
        ]
    ]

    msg = await context.bot.send_photo(
        chat_id=chat_id,
        photo=open(get_banner_path("withdraw"), "rb"),
        caption=(
            f"\U0001F4E4 *Confirm Withdrawal*\n\n"
            f"{token_info.get('icon', '')} *Token:* {token_info.get('name', token)} ({token})\n"
            f"{network_info.get('icon', '')} *Network:* {network_info.get('name', network)}\n\n"
            "Is this correct?"
        ),
        parse_mode="Markdown",
        reply_markup=InlineKeyboardMarkup(keyboard)
    )
    context.user_data["withdraw_msg_id"] = msg.message_id

    return WITHDRAW_CONFIRM_SELECTION


@withdraw_cards(2)
async def confirm_withdraw_selection(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """User confirmed their token/network selection, proceed to amount entry."""
    query = update.callback_query
    await query.answer()
    chat_id = query.message.chat_id
    user_id = query.from_user.id

    try:
        await query.message.delete()
    except Exception:
        pass

    token = context.user_data.get("withdraw_token")
    network = context.user_data.get("withdraw_network")
    if token in TOKENS and network:
        try:
            db.record_pair_use(user_id, "wd", token, network)
        except Exception as e:
            logger.warning(f"Pair usage record failed: {e}")

    token_info = TOKENS.get(token, {})
    network_info = NETWORKS.get(network, {})
    
    # Set the token contract address for non-native tokens
    token_network_info = token_info.get("networks", {}).get(network, {})
    if not token_info.get("native") and token_network_info.get("address"):
        context.user_data["withdraw_token_address"] = token_network_info["address"]
    else:
        context.user_data["withdraw_token_address"] = None

    wallet = db.get_wallet(user_id, network)
    if not wallet:
        keyboard = [
            [InlineKeyboardButton(f"\u2795 Generate {network_info['name']} Wallet", callback_data=f"gen_{network}")],
            [InlineKeyboardButton("\U0001F519 Back", callback_data="menu_withdraw")]
        ]
        await context.bot.send_message(
            chat_id=chat_id,
            text=f"\u26a0\ufe0f *No {network_info['name']} Wallet*\n\nGenerate a wallet first to withdraw.",
            parse_mode="Markdown",
            reply_markup=InlineKeyboardMarkup(keyboard)
        )
        return ConversationHandler.END

    is_token = is_contract_token(token, network)
    ledger_asset = token if is_token else get_ledger_asset(network)
    internal_balance = await get_withdrawable_balance(user_id, network, token if is_token else None)
    balance_str = str(internal_balance)

    context.user_data["withdraw_balance"] = balance_str

    keyboard = [[InlineKeyboardButton("\u274c Cancel", callback_data="cancel_withdraw")]]

    msg = await context.bot.send_message(
        chat_id=chat_id,
        text=(
            f"\U0001F4E4 *Withdraw {token}*\n\n"
            f"{token_info.get('icon', '')} *Token:* {token}\n"
            f"{network_info.get('icon', '')} *Network:* {network_info.get('name', network)}\n"
            f"\U0001F4B0 *Available:* `{balance_str} {token}`\n\n"
            f"\U0001F4DD *Step 1/3:* Enter the amount to withdraw:\n\n"
            f"_Reply with the amount (e.g., 0.1)_"
        ),
        parse_mode="Markdown",
        reply_markup=InlineKeyboardMarkup(keyboard)
    )
    context.user_data["withdraw_msg_id"] = msg.message_id

    return WITHDRAW_AMOUNT


@withdraw_cards(2)
async def start_withdraw(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not await check_callback_auth(update):
        return ConversationHandler.END
    query = update.callback_query
    await query.answer()
    chat_id = query.message.chat_id

    # Delete the old message first
    try:
        await query.message.delete()
    except Exception:
        pass

    network = query.data.split("_")[1]
    user_id = query.from_user.id
    clear_withdrawal_state(user_id, context)
    wallet = db.get_wallet(user_id, network)
    info = NETWORKS[network]

    if not wallet:
        keyboard = [
            [InlineKeyboardButton(
                f"\u2795 Generate {info['name']} Wallet",
                callback_data=f"gen_{network}"
            )],
            [InlineKeyboardButton(
                "\U0001F519 Back",
                callback_data="menu_withdraw"
            )]
        ]
        msg = await context.bot.send_message(
            chat_id=chat_id,
            text=f"\u26a0\ufe0f *No {info['name']} Wallet*\n\n"
            f"Generate a wallet first to withdraw.",
            parse_mode="Markdown",
            reply_markup=InlineKeyboardMarkup(keyboard)
        )
        return ConversationHandler.END

    # Use internal ledger balance instead of on-chain balance
    # This allows cross-network withdrawals
    ledger_asset = get_ledger_asset(network)
    internal_balance = await get_withdrawable_balance(user_id, network)
    balance_str = str(internal_balance)

    context.user_data["withdraw_network"] = network
    context.user_data["withdraw_balance"] = balance_str

    keyboard = [
        [InlineKeyboardButton(
            "\u274c Cancel",
            callback_data="cancel_withdraw"
        )]
    ]

    msg = await context.bot.send_message(
        chat_id=chat_id,
        text=f"\U0001F4E4 *Withdraw {info['symbol']}*\n\n"
        f"{info['icon']} *Network:* {info['name']}\n"
        f"\U0001F4B0 *Available:* `{balance_str} {info['symbol']}`\n\n"
        f"\U0001F4DD *Step 1/3:* Enter the amount to withdraw:\n\n"
        f"_Reply with the amount (e.g., 0.1)_",
        parse_mode="Markdown",
        reply_markup=InlineKeyboardMarkup(keyboard)
    )
    # Store the new message ID so we can delete it later
    context.user_data["withdraw_msg_id"] = msg.message_id

    return WITHDRAW_AMOUNT


@withdraw_cards(1)
async def receive_withdraw_quick_network(
    update: Update,
    context: ContextTypes.DEFAULT_TYPE
):
    """Handle network selection for quick withdraw with EVM address."""
    user_input = update.message.text.strip().upper()
    chat_id = update.message.chat_id
    user_id = update.effective_user.id
    
    try:
        await update.message.delete()
    except Exception:
        pass
    
    prev_msg_id = context.user_data.get("withdraw_msg_id")
    if prev_msg_id:
        try:
            await context.bot.delete_message(chat_id=chat_id, message_id=prev_msg_id)
        except Exception:
            pass
    
    possible_networks = context.user_data.get("withdraw_possible_networks", [])
    address = context.user_data.get("withdraw_address")
    
    network = detect_network_from_text(user_input)
    if not network or network not in possible_networks:
        networks_str = " / ".join(possible_networks)
        text = (
            "\U0001F4E4 *Quick Withdraw*\n\n"
            f"\u274c Invalid network. Please type one of:\n`{networks_str}`"
        )
        keyboard = [[InlineKeyboardButton("Back", callback_data="main_menu")]]
        msg = await context.bot.send_photo(
            chat_id=chat_id,
            photo=open(get_banner_path("withdraw"), "rb"),
            caption=text,
            parse_mode="Markdown",
            reply_markup=InlineKeyboardMarkup(keyboard)
        )
        context.user_data["withdraw_msg_id"] = msg.message_id
        return WITHDRAW_QUICK_NETWORK
    
    return await quick_withdraw_for_network(context, chat_id, user_id, address, network)


NATIVE_FEE_RESERVE = {
    "solana": Decimal("0.000005"),
    "tron": Decimal("1.5"),
    "btc": Decimal("0.0002"),
    "ltc": Decimal("0.001"),
    "ton": TON_FEE_RESERVE,
}


_GAS_PRICE = {}


async def cached_gas_price(network: str) -> int:
    hit = _GAS_PRICE.get(network)
    if hit and time.time() - hit[0] < 15:
        return hit[1]
    price = await asyncio.to_thread(evm_call, network, lambda w3: w3.eth.gas_price)
    _GAS_PRICE[network] = (time.time(), price)
    return price


async def native_fee_reserve(network: str):
    """Native coin to keep aside for the network fee (None if the gas price can't be read)."""
    if NETWORKS[network]["type"] == "evm":
        try:
            gas_price = await cached_gas_price(network)
            return Decimal(gas_price * 21000) * Decimal("1.5") / Decimal(10 ** 18)
        except Exception:
            return None
    return NATIVE_FEE_RESERVE.get(NETWORKS[network]["type"], Decimal("0"))


async def estimate_withdraw_fee(network: str, is_token: bool):
    """Approximate network fee in the native coin (None if the gas price can't be read)."""
    kind = NETWORKS.get(network, {}).get("type")
    if kind == "evm":
        try:
            gas_price = await cached_gas_price(network)
        except Exception:
            return None
        fee = Decimal(gas_price * (65000 if is_token else 21000)) / Decimal(10 ** 18)
        return fee.quantize(Decimal("0.00000001")) if fee >= Decimal("0.00000001") else fee
    if kind == "tron" and is_token:
        return Decimal("14")
    if kind == "solana" and is_token:
        return Decimal("0.00001")
    return NATIVE_FEE_RESERVE.get(kind)


async def resolve_withdraw_keyword_amount(user_id: int, network: str, token: str, keyword: str):
    """Turn ``all``/``half`` into an amount, keeping native coins' network fee aside."""
    if not network or network not in NETWORKS:
        return None
    info = NETWORKS[network]
    token_net = TOKENS.get(token, {}).get("networks", {}).get(network, {}) if token else {}
    is_native = not token or token_net.get("native", False)
    balance = await get_withdrawable_balance(user_id, network, None if is_native else token)
    decimals = token_net.get("decimals") or (18 if info["type"] == "evm" else 9)

    if is_native:
        reserve = await native_fee_reserve(network)
        if reserve is None:
            return None
        spendable = balance - reserve
    else:
        spendable = balance

    amount = spendable if keyword in ("all", "max") else min(balance / 2, spendable)
    step = Decimal(1).scaleb(-min(int(decimals), 9))
    from decimal import ROUND_DOWN
    amount = amount.quantize(step, rounding=ROUND_DOWN)
    return amount if amount > 0 else None


@withdraw_cards(2)
async def receive_withdraw_amount(
    update: Update,
    context: ContextTypes.DEFAULT_TYPE
):
    amount = update.message.text.strip()
    chat_id = update.message.chat_id  # Get chat_id before any deletions

    # Delete the user's input message
    try:
        await update.message.delete()
    except Exception:
        pass

    return await _process_withdraw_amount(update, context, chat_id, amount)


@withdraw_cards(2)
async def withdraw_amount_max(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Max button on the amount page: everything spendable, keeping the network fee aside."""
    if not await check_callback_auth(update):
        return ConversationHandler.END
    query = update.callback_query
    if context.user_data.get("withdraw_network") not in NETWORKS:
        await query.answer("Start the withdrawal again.", show_alert=True)
        return ConversationHandler.END
    await query.answer()
    context.user_data.pop("withdraw_usd_mode", None)
    return await _process_withdraw_amount(update, context, query.message.chat_id, "max")


async def _process_withdraw_amount(update, context, chat_id: int, amount: str):
    # Delete the previous bot message if stored
    prev_msg_id = context.user_data.get("withdraw_msg_id")
    if prev_msg_id:
        try:
            await context.bot.delete_message(chat_id=chat_id, message_id=prev_msg_id)
        except Exception:
            pass

    if amount.lower() in ("all", "max", "half"):
        resolved = await resolve_withdraw_keyword_amount(
            update.effective_user.id,
            context.user_data.get("withdraw_network"),
            context.user_data.get("withdraw_token"),
            amount.lower(),
        )
        if resolved is None or resolved <= 0:
            msg = await context.bot.send_message(
                chat_id=chat_id,
                text="\u274c *Not Enough Balance*\n\n"
                "Your available balance is too low to cover this withdrawal and network fees.",
                parse_mode="Markdown"
            )
            context.user_data["withdraw_msg_id"] = msg.message_id
            return WITHDRAW_AMOUNT
        amount = _fmt_amount(resolved)
    elif context.user_data.get("withdraw_usd_mode"):
        w_network = context.user_data.get("withdraw_network")
        unit, places = _withdraw_unit(w_network, context.user_data.get("withdraw_token"))
        try:
            usd = Decimal(amount.replace("$", "").replace(",", "").strip())
            if usd <= 0:
                raise ValueError
        except Exception:
            msg = await context.bot.send_message(
                chat_id=chat_id,
                text="\u274c *Invalid Amount*\n\nReply with a dollar amount, e.g. `25`",
                parse_mode="Markdown"
            )
            context.user_data["withdraw_msg_id"] = msg.message_id
            return WITHDRAW_AMOUNT
        price = await live_usd_price(unit)
        if not price:
            msg = await context.bot.send_message(
                chat_id=chat_id,
                text=f"\u26a0\ufe0f *Price Unavailable*\n\n"
                f"Couldn't get a live {unit} price. Enter the amount in {unit} instead.",
                parse_mode="Markdown"
            )
            context.user_data["withdraw_msg_id"] = msg.message_id
            return WITHDRAW_AMOUNT
        coin = (usd / price).quantize(Decimal(1).scaleb(-places), rounding=ROUND_DOWN)
        if coin <= 0:
            msg = await context.bot.send_message(
                chat_id=chat_id,
                text=f"\u274c *Invalid Amount*\n\n${usd} is less than the smallest {unit} amount.",
                parse_mode="Markdown"
            )
            context.user_data["withdraw_msg_id"] = msg.message_id
            return WITHDRAW_AMOUNT
        amount = _fmt_amount(coin)

    try:
        amount_decimal = Decimal(amount)
        if amount_decimal <= 0:
            raise ValueError("Amount must be positive")
    except Exception:
        msg = await context.bot.send_message(
            chat_id=chat_id,
            text="\u274c *Invalid Amount*\n\n"
            "Please enter a valid positive number, `all` or `half`.\n"
            "Example: `0.1` or `100`",
            parse_mode="Markdown"
        )
        context.user_data["withdraw_msg_id"] = msg.message_id
        return WITHDRAW_AMOUNT

    network = context.user_data.get("withdraw_network")
    token = context.user_data.get("withdraw_token")
    if network in NETWORKS:
        token_net = TOKENS.get(token, {}).get("networks", {}).get(network, {}) if token else {}
        is_native = not token or token_net.get("native", False)
        unit = TOKENS[token]["symbol"] if token in TOKENS else NETWORKS[network]["symbol"]
        balance = await get_withdrawable_balance(update.effective_user.id, network, None if is_native else token)
        spendable = balance
        if is_native:
            spendable = await resolve_withdraw_keyword_amount(
                update.effective_user.id, network, token, "max") or Decimal("0")
            spendable = min(spendable, balance) if balance > 0 else Decimal("0")
        if amount_decimal > spendable:
            fee_note = " Part is kept for the network fee." if is_native and spendable < balance else ""
            msg = await context.bot.send_message(
                chat_id=chat_id,
                text="\u274c *Not Enough Balance*\n\n"
                f"*Available:* `{_fmt_amount(spendable)} {unit}`\n"
                f"*Entered:* `{_fmt_amount(amount_decimal)} {unit}`\n\n"
                f"Reply with a smaller amount, or `max`.{fee_note}",
                parse_mode="Markdown"
            )
            context.user_data["withdraw_msg_id"] = msg.message_id
            return WITHDRAW_AMOUNT

    context.user_data["withdraw_amount"] = amount
    context.user_data.pop("withdraw_usd_mode", None)
    address = context.user_data.get("withdraw_address")
    token_address = context.user_data.get("withdraw_contract") or context.user_data.get("withdraw_token_address")
    info = NETWORKS[network]

    if token:
        token_info = TOKENS[token]
        symbol = token_info["symbol"]
        icon = token_info["icon"]
    else:
        symbol = info["symbol"]
        icon = info["icon"]

    if address:
        if info["type"] == "ton":
            context.user_data.pop("withdraw_memo", None)
            return await _send_withdraw_memo_prompt(context, chat_id, address)
        return await _send_withdraw_review(context, chat_id, update.effective_user.id, token_address)

    msg = await context.bot.send_message(
        chat_id=chat_id,
        text=f"{icon} *Withdraw {symbol}*\n\n"
        f"\U0001F4B0 *Amount:* `{amount} {symbol}`\n\n"
        f"\U0001F4DD *Step 2/3:* Enter the destination address:\n\n"
        f"_Reply with the {info['name']} address or a Vex @username_\n\n"
        f"\U0001F4A1 Tip: Sending to a Vex user? Type their @username, no address needed.",
        parse_mode="Markdown",
        reply_markup=withdraw_address_choices(context, update.effective_user.id, network)
    )
    context.user_data["withdraw_msg_id"] = msg.message_id

    return WITHDRAW_ADDRESS


@withdraw_cards(3)
async def receive_withdraw_address(
    update: Update,
    context: ContextTypes.DEFAULT_TYPE
):
    address = update.message.text.strip()
    chat_id = update.message.chat_id  # Get chat_id before any deletions
    try:
        await update.message.delete()
    except Exception:
        pass
    return await _process_withdraw_address(update, context, chat_id, address)


@withdraw_cards(3)
async def withdraw_address_pick(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """A saved or recent address button on the address page."""
    if not await check_callback_auth(update):
        return ConversationHandler.END
    query = update.callback_query
    choices = context.user_data.get("wd_addr_choices") or []
    try:
        address = choices[int(query.data.rsplit("_", 1)[1])]
    except (ValueError, IndexError):
        await query.answer("Reply with the address instead.", show_alert=True)
        return WITHDRAW_ADDRESS
    if context.user_data.get("withdraw_network") not in NETWORKS:
        await query.answer("Start the withdrawal again.", show_alert=True)
        return ConversationHandler.END
    await query.answer()
    return await _process_withdraw_address(update, context, query.message.chat_id, address)


def _uid(update):
    user = getattr(update, "effective_user", None)
    return user.id if user else None


def _book_matches(entry_network: str, network: str) -> bool:
    return entry_network == network or (
        entry_network == "EVM" and NETWORKS.get(network, {}).get("type") == "evm")


def withdraw_address_choices(context, user_id: int, network: str):
    """Buttons for saved (address book) and recently used addresses on this network."""
    own = {w["address"].lower() for w in db.get_all_wallets(user_id) or []}
    picks, seen = [], set()
    for e in db.list_addresses(user_id):
        if _book_matches(e["network"], network) and e["address"].lower() not in seen:
            picks.append((f"\u2b50 {e['label']} \u00b7 {_short_addr(e['address'])}", e["address"]))
            seen.add(e["address"].lower())
    for addr in db.recent_withdraw_addresses(user_id, network):
        if addr.lower() not in seen and addr.lower() not in own:
            picks.append((f"Recent \u00b7 {_short_addr(addr)}", addr))
            seen.add(addr.lower())
    picks = picks[:5]
    context.user_data["wd_addr_choices"] = [a for _, a in picks]
    rows = [[InlineKeyboardButton(label, callback_data=f"wd_addr_{i}")] for i, (label, _) in enumerate(picks)]
    rows.append([InlineKeyboardButton("Cancel", callback_data="cancel_withdraw")])
    return InlineKeyboardMarkup(rows)


async def _process_withdraw_address(update, context, chat_id: int, address: str):
    network = context.user_data.get("withdraw_network")
    amount = context.user_data.get("withdraw_amount")
    token = context.user_data.get("withdraw_token")
    token_address = context.user_data.get("withdraw_token_address")
    info = NETWORKS[network]

    # Delete the previous bot message if stored
    prev_msg_id = context.user_data.get("withdraw_msg_id")
    if prev_msg_id:
        try:
            await context.bot.delete_message(chat_id=chat_id, message_id=prev_msg_id)
        except Exception:
            pass

    resolved, to_name, uerr = resolve_vex_recipient(update.effective_user.id, network, address)
    if uerr:
        msg = await context.bot.send_message(
            chat_id=chat_id,
            text=f"\u274c <b>Can't send to @{html.escape(to_name)}</b>\n\n{html.escape(uerr)}\n\n"
            f"<i>Reply with another Vex @username or a {html.escape(info['name'])} address.</i>",
            parse_mode="HTML",
            reply_markup=InlineKeyboardMarkup([[InlineKeyboardButton("\u274c Cancel", callback_data="cancel_withdraw")]])
        )
        context.user_data["withdraw_msg_id"] = msg.message_id
        return WITHDRAW_ADDRESS
    if resolved:
        address = resolved

    if info["type"] == "evm":
        if not address.startswith("0x") or len(address) != 42:
            msg = await context.bot.send_message(
                chat_id=chat_id,
                text="\u274c *Invalid Address*\n\n"
                "Please enter a valid EVM address starting with `0x`",
                parse_mode="Markdown"
            )
            context.user_data["withdraw_msg_id"] = msg.message_id
            return WITHDRAW_ADDRESS
    elif info["type"] == "solana":
        if len(address) < 32 or len(address) > 44:
            msg = await context.bot.send_message(
                chat_id=chat_id,
                text="\u274c *Invalid Address*\n\n"
                "Please enter a valid Solana address",
                parse_mode="Markdown"
            )
            context.user_data["withdraw_msg_id"] = msg.message_id
            return WITHDRAW_ADDRESS
    elif info["type"] == "tron":
        if not address.startswith("T") or len(address) != 34:
            msg = await context.bot.send_message(
                chat_id=chat_id,
                text="\u274c *Invalid Address*\n\n"
                "Please enter a valid Tron address starting with `T`",
                parse_mode="Markdown"
            )
            context.user_data["withdraw_msg_id"] = msg.message_id
            return WITHDRAW_ADDRESS
    elif info["type"] in ("ltc", "btc"):
        if not is_valid_btc_like_address(address, info["type"]):
            msg = await context.bot.send_message(
                chat_id=chat_id,
                text=f"\u274c *Invalid Address*\n\n"
                f"Please enter a valid {info['name']} address",
                parse_mode="Markdown"
            )
            context.user_data["withdraw_msg_id"] = msg.message_id
            return WITHDRAW_ADDRESS
    elif info["type"] == "ton":
        try:
            ton_raw_address(address)
            valid_ton = True
        except Exception:
            valid_ton = False
        if not valid_ton:
            msg = await context.bot.send_message(
                chat_id=chat_id,
                text="\u274c *Invalid Address*\n\n"
                "Please enter a valid GRAM (TON) address",
                parse_mode="Markdown"
            )
            context.user_data["withdraw_msg_id"] = msg.message_id
            return WITHDRAW_ADDRESS

    context.user_data["withdraw_address"] = address
    context.user_data["withdraw_to_name"] = (address, to_name) if resolved else None
    context.user_data.pop("withdraw_memo", None)
    if info["type"] == "ton":
        return await _send_withdraw_memo_prompt(context, chat_id, address)
    return await _send_withdraw_review(context, chat_id, update.effective_user.id, token_address)


async def _send_withdraw_review(context, chat_id: int, user_id: int, token_address=None):
    """Review card (step 4) for the withdrawal in user_data, with Confirm / Cancel."""
    ud = context.user_data
    network, amount, address, token = (ud.get("withdraw_network"), ud.get("withdraw_amount"),
                                       ud.get("withdraw_address"), ud.get("withdraw_token"))
    info = NETWORKS[network]
    memo = ud.get("withdraw_memo")
    pending_withdrawals[user_id] = {
        "network": network,
        "amount": amount,
        "address": address,
        "token": token,
        "token_address": token_address,
        "memo": memo,
        "vid": secrets.token_urlsafe(12),
        "created": time.time(),
        "chat_id": chat_id,
    }
    if token:
        symbol, icon = TOKENS[token]["symbol"], TOKENS[token]["icon"]
    else:
        symbol, icon = info["symbol"], info["icon"]
    value_line = ""
    is_native = not token or TOKENS.get(token, {}).get("networks", {}).get(network, {}).get("native", False)
    price, fee, native_price = await asyncio.gather(
        live_usd_price(symbol), estimate_withdraw_fee(network, not is_native), live_usd_price(info["symbol"])
    )
    if price:
        value_line = f"\U0001F4B5 *Value:* `\u2248 ${Decimal(str(amount)) * price:,.2f}`\n"
    memo_line = ""
    if info["type"] == "ton":
        shown = (memo or "None").replace("`", "'")
        memo_line = f"\U0001F4AC *Memo:* `{shown}`\n"
    fee_lines = ""
    if fee is not None:
        fee_value = f" (\u2248 ${fee * native_price:,.2f})" if native_price else ""
        fee_lines += f"\u26fd *Network fee:* `\u2248 {_fmt_amount(fee)} {info['symbol']}{fee_value}`\n"
    fee_lines += f"\U0001F4E5 *You receive:* `{amount} {symbol}`\n"
    if fee is not None and is_native:
        fee_lines += f"\U0001F4B3 *Total cost:* `\u2248 {_fmt_amount(Decimal(str(amount)) + fee)} {symbol}`\n"
    named = ud.get("withdraw_to_name")
    wallet = db.get_wallet(user_id, network)
    pending_withdrawals[user_id]["summary"] = {
        "symbol": symbol, "network": network, "network_name": info["name"], "network_symbol": info["symbol"],
        "native": bool(is_native), "amount": str(amount),
        "value_usd": f"{Decimal(str(amount)) * price:,.2f}" if price else "",
        "fee": _fmt_amount(fee) if fee is not None else "", "fee_symbol": info["symbol"],
        "fee_usd": f"{fee * native_price:,.2f}" if fee is not None and native_price else "",
        "total": _fmt_amount(Decimal(str(amount)) + fee) if fee is not None and is_native else "",
        "address": address, "to_username": named[1] if named and named[0] == address else "",
        "memo": memo or "", "is_ton": info["type"] == "ton",
        "from_address": wallet["address"] if wallet else "", "from_name": db.get_username(user_id) or "",
    }
    verify_url = withdraw_verify_url(pending_withdrawals[user_id]["vid"])
    confirm = (InlineKeyboardButton("\U0001F510 Verify & Send", web_app=WebAppInfo(url=verify_url)) if verify_url
               else InlineKeyboardButton("\u2705 Confirm Withdrawal", callback_data="exec_withdraw"))
    keyboard = [
        [confirm],
        [InlineKeyboardButton("\u274c Cancel", callback_data="cancel_withdraw")]
    ]
    msg = await context.bot.send_message(
        chat_id=chat_id,
        text=f"\U0001F4E4 *Withdrawal Confirmation*\n\n"
        f"\U0001F4DD *Step 3/3:* Please review and confirm:\n\n"
        f"{'='*30}\n"
        f"{info['icon']} *Network:* {info['name']}\n"
        f"{icon} *Asset:* {symbol}\n"
        f"\U0001F4B0 *Amount:* `{amount} {symbol}`\n"
        f"{value_line}"
        f"{fee_lines}"
        f"{_withdraw_to_lines(ud, address)}"
        f"{memo_line}"
        f"{'='*30}\n\n"
        f"\u26a0\ufe0f *Warning:* This action cannot be undone!\n"
        f"Please verify the address carefully.",
        parse_mode="Markdown",
        reply_markup=InlineKeyboardMarkup(keyboard)
    )
    ud["withdraw_msg_id"] = msg.message_id
    if user_id in pending_withdrawals:
        pending_withdrawals[user_id]["msg_id"] = msg.message_id
    return WITHDRAW_CONFIRM


WITHDRAW_VERIFY_TTL = 600


def withdraw_verify_url(vid: str):
    """Mini App page where the user confirms a bot withdrawal with biometrics or PIN (None without HTTPS)."""
    if os.getenv("WITHDRAW_VERIFY", "1") == "0" or not MINI_APP_URL.startswith("https://"):
        return None
    return f"{MINI_APP_URL.rstrip('/')}/verify/{vid}"


def _verify_pending(user_id: int, vid):
    """(owner id, pending withdrawal) for verification id `vid`, if it belongs to this user and hasn't expired."""
    for uid in dict.fromkeys((user_id, vex_owner_id(user_id))):
        p = pending_withdrawals.get(uid)
        if (p and vid and secrets.compare_digest(str(p.get("vid") or ""), str(vid))
                and time.time() - p.get("created", 0) < WITHDRAW_VERIFY_TTL and p.get("msg_id")):
            return uid, p
    return None, None


class _VerifiedQuery(CallbackQuery):
    """The Confirm tap the bot makes for itself once the user has verified in the Mini App."""
    async def answer(self, *args, **kwargs):
        return True


async def _run_verified_withdraw(user_id: int, p: dict):
    app = MINI_APP.get("application")
    if app is None:
        return
    chat = Chat(p["chat_id"], "private")
    msg = Message(p["msg_id"], datetime.now(), chat)
    msg.set_bot(app.bot)
    q = _VerifiedQuery(id=f"vex-verified-{p['vid']}", from_user=User(user_id, "Vex", False),
                       chat_instance="vex-verify", message=msg, data="exec_withdraw")
    q.set_bot(app.bot)
    upd = Update(update_id=0, callback_query=q)
    try:
        await app.process_update(upd)
        if pending_withdrawals.get(user_id) is p:
            await execute_withdraw(upd, CallbackContext.from_update(upd, app))
    except Exception as e:
        logger.error(f"Verified withdrawal for {user_id} failed: {e}")


async def app_wd_pending(user_id: int, query: dict) -> dict:
    uid, p = _verify_pending(user_id, query.get("id"))
    if not p:
        return {"error": "This withdrawal has expired or was already sent. Start a new one in the chat."}
    return {**p["summary"], "verified": bool(p.get("verified"))}


async def app_wd_verify(user_id: int, body: dict) -> dict:
    uid, p = _verify_pending(user_id, body.get("id"))
    if not p:
        return {"error": "This withdrawal has expired or was already sent. Start a new one in the chat."}
    if p.get("verified"):
        return {"ok": True}
    err = await check_auth(uid, body)
    if err:
        return {"error": err, "pin_error": True}
    p["verified"] = True
    asyncio.create_task(_run_verified_withdraw(uid, p))
    return {"ok": True}


def _withdraw_to_lines(ud, address: str) -> str:
    """Review lines for the recipient: a Vex @username shows its looked-up address (first and last 5)."""
    named = ud.get("withdraw_to_name")
    if named and named[0] == address:
        return f"\U0001F464 *To:* `@{named[1]}`\n\U0001F4CD *Address:* `{short5(address)}`\n"
    return f"\U0001F4CD *To:*\n`{address}`\n"


async def _send_withdraw_memo_prompt(context, chat_id: int, address: str, error: str = None):
    keyboard = [
        [ikb("No Memo - Skip", callback_data="wd_memo_skip", style="primary")],
        [InlineKeyboardButton("\u274c Cancel", callback_data="cancel_withdraw")]
    ]
    head = f"\u26a0\ufe0f *{error}*" if error else "\U0001F4AC *Memo / Comment*"
    msg = await context.bot.send_message(
        chat_id=chat_id,
        text=f"{head}\n\n"
        f"{_withdraw_to_lines(context.user_data, address) if context.user_data.get('withdraw_to_name') else f'*To:* `{format_address(address)}`' + chr(10)}"
        f"*Max length:* `{TON_MEMO_MAX_BYTES} characters`\n\n"
        "_Exchanges need a memo or funds are lost. Reply with it, or tap No Memo._",
        parse_mode="Markdown",
        reply_markup=InlineKeyboardMarkup(keyboard)
    )
    context.user_data["withdraw_msg_id"] = msg.message_id
    return WITHDRAW_MEMO


@withdraw_cards(3)
async def receive_withdraw_memo(update: Update, context: ContextTypes.DEFAULT_TYPE):
    memo = update.message.text.strip()
    chat_id = update.message.chat_id
    try:
        await update.message.delete()
    except Exception:
        pass
    prev_msg_id = context.user_data.get("withdraw_msg_id")
    if prev_msg_id:
        try:
            await context.bot.delete_message(chat_id=chat_id, message_id=prev_msg_id)
        except Exception:
            pass
    address = context.user_data.get("withdraw_address")
    if not address or not context.user_data.get("withdraw_amount"):
        return ConversationHandler.END
    if len(memo.encode("utf-8")) > TON_MEMO_MAX_BYTES:
        return await _send_withdraw_memo_prompt(context, chat_id, address, error="Memo Too Long")
    context.user_data["withdraw_memo"] = memo
    return await _send_withdraw_review(context, chat_id, update.effective_user.id,
                                       context.user_data.get("withdraw_token_address"))


@withdraw_cards(3)
async def skip_withdraw_memo(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not await check_callback_auth(update):
        return ConversationHandler.END
    query = update.callback_query
    await query.answer()
    if not context.user_data.get("withdraw_address") or not context.user_data.get("withdraw_amount"):
        return ConversationHandler.END
    try:
        await query.message.delete()
    except Exception:
        pass
    context.user_data.pop("withdraw_memo", None)
    return await _send_withdraw_review(context, query.message.chat_id, query.from_user.id,
                                       context.user_data.get("withdraw_token_address"))


@withdraw_cards(2)
async def toggle_withdraw_amount_unit(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Switch the amount page between typing the coin amount and a USD amount."""
    if not await check_callback_auth(update):
        return ConversationHandler.END
    query = update.callback_query
    ud = context.user_data
    network, token = ud.get("withdraw_network"), ud.get("withdraw_token")
    if network not in NETWORKS:
        await query.answer("Start the withdrawal again.", show_alert=True)
        return ConversationHandler.END
    unit, _ = _withdraw_unit(network, token)
    token_net = TOKENS.get(token, {}).get("networks", {}).get(network, {}) if token else {}
    is_native = not token or token_net.get("native", False)
    balance = await get_withdrawable_balance(query.from_user.id, network, None if is_native else token)
    if query.data == "wd_amt_usd":
        price = await live_usd_price(unit)
        if not price:
            await query.answer(f"Live {unit} price unavailable right now. Enter the amount in {unit}.",
                               show_alert=True)
            return WITHDRAW_AMOUNT
        await query.answer()
        ud["withdraw_usd_mode"] = True
        text = (
            f"\U0001F4B5 *Amount in USD*\n\n"
            f"*Price:* `1 {unit} = ${price:,.4f}`\n"
            f"*Available:* `{_fmt_amount(balance)} {unit} (\u2248 ${balance * price:,.2f})`\n\n"
            f"_Reply with the dollar amount (e.g., 25). It is converted to {unit} at the live price._"
        )
    else:
        await query.answer()
        ud.pop("withdraw_usd_mode", None)
        text = (
            f"\U0001F4E4 *Withdraw {unit}*\n\n"
            f"*Available:* `{_fmt_amount(balance)} {unit}`\n\n"
            f"\U0001F4DD *Step 1/3:* Enter the amount to withdraw:\n\n"
            f"_Reply with the amount (e.g., 0.1), `max` or `half`_"
        )
    try:
        await query.message.delete()
    except Exception:
        pass
    msg = await context.bot.send_message(
        chat_id=query.message.chat_id, text=text, parse_mode="Markdown",
        reply_markup=InlineKeyboardMarkup([[InlineKeyboardButton("\u274c Cancel", callback_data="cancel_withdraw")]])
    )
    ud["withdraw_msg_id"] = msg.message_id
    return WITHDRAW_AMOUNT


@withdraw_cards(5)
async def execute_withdraw(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    pending = pending_withdrawals.get(query.from_user.id)
    if pending and pending.get("vid") and withdraw_verify_url(pending["vid"]) and not pending.get("verified"):
        await query.answer("Tap Verify & Send and confirm with Face ID, fingerprint or your PIN.", show_alert=True)
        return WITHDRAW_CONFIRM
    await query.answer()

    user_id = query.from_user.id
    withdrawal = pending_withdrawals.get(user_id)
    if withdrawal:
        logger.info(f"User {user_id} withdrawing {withdrawal.get('amount')} {withdrawal.get('token') or withdrawal.get('network')} to {withdrawal.get('address')[:10]}...")

    if not withdrawal:
        await query.edit_message_text(
            "\u274c *Withdrawal Expired*\n\n"
            "Please start a new withdrawal.",
            parse_mode="Markdown",
            reply_markup=get_back_button("menu_withdraw")
        )
        return ConversationHandler.END

    network = withdrawal["network"]
    amount = withdrawal["amount"]
    address = withdrawal["address"]
    token = withdrawal.get("token")
    token_address = withdrawal.get("token_address")
    info = NETWORKS[network]

    if token:
        token_info = TOKENS[token]
        symbol = token_info["symbol"]
        icon = token_info["icon"]
    else:
        symbol = info["symbol"]
        icon = info["icon"]

    wallet = db.get_wallet(user_id, network)
    if not wallet:
        await query.edit_message_text(
            "\u274c *Wallet Not Found*",
            parse_mode="Markdown",
            reply_markup=get_back_button("main_menu")
        )
        return ConversationHandler.END

    await query.edit_message_text(
        f"{h_html('time', 'Processing')}",
        parse_mode="HTML"
    )

    try:
        private_key = CryptoUtils.decrypt_private_key(
            wallet["encrypted_private_key"]
        )

        if token_address and info["type"] == "evm":
            result = await WithdrawalHandler.withdraw_evm(
                network, private_key, address, amount, token_address
            )
        elif token_address and info["type"] == "solana":
            result = await WithdrawalHandler.withdraw_solana_token(
                private_key, address, amount, token_address, decimals=6
            )
        elif token_address and info["type"] == "tron":
            result = await WithdrawalHandler.withdraw_tron_token(
                private_key, address, amount, token_address, decimals=6
            )
        else:
            result = await WithdrawalHandler.withdraw(
                network, private_key, address, amount, memo=withdrawal.get("memo")
            )

        if result.get("success"):
            tx_hash = result.get("tx_hash") or ""
            explorer_url = result.get("explorer_url") or ""

            # Always display the exact hash used in the explorer link
            display_hash = tx_hash
            if explorer_url:
                parsed = urlparse(explorer_url)
                combined = (parsed.path or "") + "/" + (parsed.fragment or "")
                display_hash = combined.rstrip("/").split("/")[-1] or display_hash

            pending_keyboard = [
                [ikb("View on Explorer", ui_name="explorer", url=explorer_url)]
            ]

            max_seconds = 60

            await query.edit_message_text(
                f"{h_html('withdraw', 'Sent')}\n\n"
                f"{tok(symbol)}  <b>{esc(amount)} {esc(symbol)}</b>  "
                f"[{esc(info['name'])}]\n"
                f"{ui('address')}  <code>{esc(format_address(address))}</code>\n"
                f"{ui('time')}  <b>Confirming\u2026</b>  <code>0/{max_seconds}s</code>\n\n"
                f"<b>Tx Hash:</b>\n"
                f"<code>{esc(display_hash)}</code>",
                parse_mode="HTML",
                reply_markup=InlineKeyboardMarkup(pending_keyboard)
            )

            confirmed = False
            max_attempts = 30
            attempt = 0
            if info["type"] == "ton":
                confirmed = bool(result.get("confirmed"))
                max_attempts = 0

            while not confirmed and attempt < max_attempts:
                attempt += 1
                await asyncio.sleep(2)

                try:
                    if info["type"] == "evm":
                        w3 = await asyncio.to_thread(get_web3_with_retry, network)
                        receipt = await asyncio.to_thread(w3.eth.get_transaction_receipt, display_hash)
                        if receipt:
                            confirmed = receipt.status == 1
                            if not confirmed:
                                await query.edit_message_text(
                                    f"{h_html('error', 'Failed')}\n\n"
                                    f"{tok(symbol)}  <b>{esc(amount)} {esc(symbol)}</b>  "
                                    f"[{esc(info['name'])}]\n"
                                    f"{ui('address')}  <code>{esc(format_address(address))}</code>\n"
                                    f"<i>Rejected by the blockchain.</i>\n\n"
                                    f"<b>Tx Hash:</b>\n"
                                    f"<code>{esc(display_hash)}</code>",
                                    parse_mode="HTML",
                                    reply_markup=InlineKeyboardMarkup(pending_keyboard)
                                )
                                return ConversationHandler.END
                    elif info["type"] == "solana":
                        data = await solana_rpc(
                            "getSignatureStatuses",
                            [[display_hash], {"searchTransactionHistory": True}]
                        )
                        status = ((data.get("result") or {}).get("value") or [None])[0]
                        if status and not status.get("err") and \
                                status.get("confirmationStatus") in ["confirmed", "finalized"]:
                            confirmed = True
                    elif info["type"] == "tron":
                        from tronpy import Tron
                        client = Tron(network="mainnet")
                        tx_info = client.get_transaction_info(display_hash)
                        if tx_info and tx_info.get("receipt"):
                            confirmed = True
                    else:
                        # For other networks, assume confirmed after submission
                        confirmed = True

                    elapsed_seconds = attempt * 2
                    if not confirmed and attempt % 3 == 0:
                        await query.edit_message_text(
                            f"{h_html('withdraw', 'Sent')}\n\n"
                            f"{tok(symbol)}  <b>{esc(amount)} {esc(symbol)}</b>  "
                            f"[{esc(info['name'])}]\n"
                            f"{ui('address')}  <code>{esc(format_address(address))}</code>\n"
                            f"{ui('time')}  <b>Confirming\u2026</b>  "
                            f"<code>{elapsed_seconds}/{max_seconds}s</code>\n\n"
                            f"<b>Tx Hash:</b>\n"
                            f"<code>{esc(display_hash)}</code>",
                            parse_mode="HTML",
                            reply_markup=InlineKeyboardMarkup(pending_keyboard)
                        )
                except Exception as e:
                    logger.warning(f"Error checking tx confirmation: {e}")
                    continue

            # Log transaction and debit balance
            db.log_transaction(
                user_id, network, "withdraw", amount,
                display_hash, address, None, "completed"
            )

            if token:
                ledger_asset = token
            else:
                ledger_asset = get_ledger_asset(network)
            withdraw_amount = Decimal(amount)
            db.debit_balance(user_id, ledger_asset, withdraw_amount, "withdraw", network, display_hash)
            remaining_balance = await get_withdrawable_balance(user_id, network, token, fresh=True)

            keyboard = [
                [ikb("View on Explorer", ui_name="explorer", url=explorer_url)],
                [ikb("Balance", ui_name="chart", callback_data=f"balance_{network}")],
            ]

            if confirmed:
                await query.edit_message_text(
                    f"{h_html('success', 'Sent')}\n\n"
                    f"{tok(symbol)}  <b>{esc(amount)} {esc(symbol)}</b>  "
                    f"[{esc(info['name'])}]\n"
                    f"{ui('address')}  <code>{esc(format_address(address))}</code>\n"
                    f"{ui('check')}  <b>Confirmed</b>\n"
                    f"{ui('money')}  <b>Balance:</b>  <code>{esc(remaining_balance)} {esc(ledger_asset)}</code>\n\n"
                    f"<b>Tx Hash:</b>\n"
                    f"<code>{esc(display_hash)}</code>",
                    parse_mode="HTML",
                    reply_markup=InlineKeyboardMarkup(keyboard)
                )
            else:
                await query.edit_message_text(
                    f"{h_html('withdraw', 'Sent')}\n\n"
                    f"{tok(symbol)}  <b>{esc(amount)} {esc(symbol)}</b>  "
                    f"[{esc(info['name'])}]\n"
                    f"{ui('address')}  <code>{esc(format_address(address))}</code>\n"
                    f"{ui('time')}  <b>Confirmation pending</b>\n"
                    f"{ui('money')}  <b>Balance:</b>  <code>{esc(remaining_balance)} {esc(ledger_asset)}</code>\n\n"
                    f"<b>Tx Hash:</b>\n"
                    f"<code>{esc(display_hash)}</code>",
                    parse_mode="HTML",
                    reply_markup=InlineKeyboardMarkup(keyboard)
                )
        else:
            db.log_transaction(
                user_id, network, "withdraw", amount,
                None, address, None, "failed"
            )

            raw_error = result.get('error', 'Unknown error')
            logger.error(f"Withdrawal failed: {raw_error}")
            friendly_msg = get_friendly_error(raw_error)
            await query.edit_message_text(
                f"{h_html('error', 'Failed')}\n\n"
                f"{tok(symbol)}  <b>{esc(amount)} {esc(symbol)}</b>  "
                f"[{esc(info['name'])}]\n"
                f"{ui('address')}  <code>{esc(format_address(address))}</code>\n\n"
                f"<b>Error:</b>  <i>{esc(friendly_msg)}</i>",
                parse_mode="HTML",
                reply_markup=get_back_button("menu_withdraw")
            )
    except Exception as e:
        logger.error(f"Withdrawal error: {e}")
        friendly_msg = get_friendly_error(e)
        await query.edit_message_text(
            f"{h_html('error', 'Error')}\n\n"
            f"{ui('withdraw')}  <b>Withdrawal could not be completed</b>\n\n"
            f"<i>{esc(friendly_msg)}</i>",
            parse_mode="HTML",
            reply_markup=get_back_button("menu_withdraw")
        )

    clear_withdrawal_state(user_id, context)
    return ConversationHandler.END


@withdraw_cards(1)
async def cancel_withdraw(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not await check_callback_auth(update):
        return ConversationHandler.END
    query = update.callback_query
    await query.answer()

    user_id = query.from_user.id
    if user_id in pending_withdrawals:
        del pending_withdrawals[user_id]

    context.user_data.clear()

    await edit_message_with_banner(
        query, "withdraw", "*Withdrawal Cancelled*", get_back_button("main_menu")
    )

    return ConversationHandler.END


async def show_explorer(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not await check_callback_auth(update):
        return
    query = update.callback_query
    await query.answer()

    network = query.data.split("_")[1]
    user_id = query.from_user.id
    wallet = db.get_wallet(user_id, network)
    info = NETWORKS[network]

    if not wallet:
        await edit_message_with_banner(
            query, "wallet",
            f"*No wallet found for {info['name']}*",
            get_back_button("menu_wallets")
        )
        return

    if network == "SOLANA":
        explorer_url = f"{info['explorer']}/account/{wallet['address']}"
    elif network == "TRON":
        explorer_url = f"{info['explorer']}/#/address/{wallet['address']}"
    else:
        explorer_url = f"{info['explorer']}/address/{wallet['address']}"

    keyboard = [
        [InlineKeyboardButton("Open Explorer", url=explorer_url)],
        [InlineKeyboardButton("Back", callback_data=f"wallet_{network}")]
    ]

    text = (
        f"*{info['name']} Explorer*\n\n"
        f"*Address:*\n`{wallet['address']}`\n\n"
        f"Tap the button below to view on explorer:"
    )
    await edit_message_with_banner(
        query, "wallet", text, InlineKeyboardMarkup(keyboard)
    )


async def show_help(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not await check_callback_auth(update):
        return
    query = update.callback_query
    await query.answer()

    help_text = (
        f"{h_html('help', 'Vex')}\n"
        "<i>Help Center</i>\n\n"
        f"{h_html('home', 'Navigation')}\n"
        "<code>/start</code> or <code>/menu</code>\n"
        "<i>Open the main menu dashboard</i>\n\n"
        f"{h_html('money', 'Balance & Wallets')}\n"
        "<code>/balance</code>  <i>Check balances across networks</i>\n"
        "<code>/wallets</code>  <i>Manage your wallet addresses</i>\n"
        "<code>/deleteall</code>  <i>Delete all your wallets</i>\n"
        "<code>/tokens</code>  <i>Token balances by network</i>\n\n"
        f"{h_html('deposit', 'Deposits')}\n"
        "<code>/deposit</code>  <i>Get a deposit address</i>\n"
        "<code>/deposit TOKEN [NETWORK]</code>  <i>Quick deposit (e.g. /deposit USDT BSC)</i>\n\n"
        f"{h_html('search', 'Check')}\n"
        "<code>/balance &lt;address&gt;</code>  <i>All token balances</i>\n"
        "<code>/balance &lt;tx hash|link&gt;</code>  <i>Transaction details</i>\n\n"
        f"{h_html('withdraw', 'Withdrawals')}\n"
        "<code>/withdraw</code>  <i>Send funds to an external wallet</i>\n"
        "<i>Tip: at the address step, type a Vex @username (e.g. @riya) to send to a Vex user without their address.</i>\n\n"
        f"{h_html('user', 'Usernames')}\n"
        "<i>Set your Vex username in the app: Settings \u2192 Username. Vex users can then send to your @username "
        "instead of copying your address.</i>\n\n"
        f"{h_html('convert', 'Convert')}\n"
        "<code>/convert</code> or <code>/swap</code>  <i>Swap between supported assets</i>\n\n"
        f"{h_html('card', 'Wallet Generation')}\n"
        "<code>/generate</code>  <i>Create a wallet (<code>/generate all</code> for every network)</i>\n"
        "<code>/phrase</code>  <i>Show your recovery phrase</i>\n"
        "<code>/import</code>  <i>Restore your wallets on this account from your phrase</i>\n\n"
    )

    await edit_message_with_banner(
        query, "help", help_text, get_back_button("main_menu"), parse_mode="HTML"
    )


# (bot token, bot network) -> (SideShift coin, SideShift network)
SIDESHIFT_PAIRS = {
    ("ETH", "ETH"): ("ETH", "ethereum"),
    ("BNB", "BSC"): ("BNB", "bsc"),
    ("MATIC", "POLYGON"): ("POL", "polygon"),
    ("SOL", "SOLANA"): ("SOL", "solana"),
    ("TRX", "TRON"): ("TRX", "tron"),
    ("LTC", "LTC"): ("LTC", "litecoin"),
    ("BTC", "BTC"): ("BTC", "bitcoin"),
    ("USDT", "ETH"): ("USDT", "ethereum"),
    ("USDT", "BSC"): ("USDT", "bsc"),
    ("USDT", "TRON"): ("USDT", "tron"),
    ("USDT", "SOLANA"): ("USDT", "solana"),
    ("USDC", "ETH"): ("USDC", "ethereum"),
    ("USDC", "BSC"): ("USDC", "bsc"),
    ("USDC", "POLYGON"): ("USDC", "polygon"),
    ("USDC", "SOLANA"): ("USDC", "solana"),
    ("GRAM", "TON"): ("GRAM", "ton"),
    ("DAI", "ETH"): ("DAI", "ethereum"),
    ("DAI", "POLYGON"): ("DAI", "polygon"),
    ("WBTC", "ETH"): ("WBTC", "ethereum"),
    ("WBTC", "POLYGON"): ("WBTC", "polygon"),
    ("WETH", "ETH"): ("WETH", "ethereum"),
    ("WETH", "POLYGON"): ("WETH", "polygon"),
    ("LINK", "ETH"): ("LINK", "ethereum"),
    ("LINK", "BSC"): ("LINK", "bsc"),
    ("LINK", "POLYGON"): ("LINK", "polygon"),
    ("UNI", "ETH"): ("UNI", "ethereum"),
    ("UNI", "BSC"): ("UNI", "bsc"),
    ("UNI", "POLYGON"): ("UNI", "polygon"),
    ("AAVE", "ETH"): ("AAVE", "ethereum"),
    ("AAVE", "POLYGON"): ("AAVE", "polygon"),
    ("SHIB", "ETH"): ("SHIB", "ethereum"),
    ("PEPE", "ETH"): ("PEPE", "ethereum"),
    ("CAKE", "BSC"): ("CAKE", "bsc"),
    ("FDUSD", "BSC"): ("FDUSD", "bsc"),
    ("BONK", "SOLANA"): ("BONK", "solana"),
    ("JUP", "SOLANA"): ("JUP", "solana"),
    ("WIF", "SOLANA"): ("WIF", "solana"),
}

# Chains the bot has no wallet on: swaps can still deliver these coins to the user's own address.
_B58 = "1-9A-HJ-NP-Za-km-z"
SWAP_EXTERNAL_NETWORKS = {
    "XRPL": {"name": "XRP Ledger", "symbol": "XRP", "re": rf"^r[{_B58}]{{24,34}}$",
             "memo": "Destination Tag", "explorer": "https://livenet.xrpl.org/transactions/{}"},
    "DOGECOIN": {"name": "Dogecoin", "symbol": "DOGE", "re": rf"^[DA9][{_B58}]{{25,34}}$",
                 "explorer": "https://blockchair.com/dogecoin/transaction/{}"},
    "CARDANO": {"name": "Cardano", "symbol": "ADA", "re": rf"^(addr1[0-9a-z]{{50,120}}|(Ae2|DdzFF)[{_B58}]{{50,120}})$",
                "explorer": "https://cardanoscan.io/transaction/{}"},
    "AVAX": {"name": "Avalanche C-Chain", "symbol": "AVAX", "evm": True,
             "explorer": "https://snowtrace.io/tx/{}"},
    "POLKADOT": {"name": "Polkadot", "symbol": "DOT", "re": rf"^1[{_B58}]{{45,47}}$",
                 "explorer": "https://polkadot.subscan.io/extrinsic/{}"},
    "BCH": {"name": "Bitcoin Cash", "symbol": "BCH",
            "re": rf"^((bitcoincash:)?[qp][02-9ac-hj-np-z]{{41}}|[13][{_B58}]{{25,34}})$",
            "explorer": "https://blockchair.com/bitcoin-cash/transaction/{}"},
    "STELLAR": {"name": "Stellar", "symbol": "XLM", "re": r"^G[A-Z2-7]{55}$", "memo": "Memo",
                "explorer": "https://stellar.expert/explorer/public/tx/{}"},
    "NEAR": {"name": "NEAR", "symbol": "NEAR", "re": r"^([0-9a-f]{64}|([a-z0-9_-]+\.)+near)$",
             "explorer": "https://nearblocks.io/txns/{}"},
    "APTOS": {"name": "Aptos", "symbol": "APT", "re": r"^0x[0-9a-fA-F]{1,64}$",
              "explorer": "https://explorer.aptoslabs.com/txn/{}?network=mainnet"},
    "SUI": {"name": "Sui", "symbol": "SUI", "re": r"^0x[0-9a-fA-F]{64}$",
            "explorer": "https://suivision.xyz/txblock/{}"},
    "COSMOS": {"name": "Cosmos Hub", "symbol": "ATOM", "re": r"^cosmos1[02-9ac-hj-np-z]{38}$", "memo": "Memo",
               "explorer": "https://www.mintscan.io/cosmos/tx/{}"},
    "HEDERA": {"name": "Hedera", "symbol": "HBAR", "re": r"^0\.0\.\d{1,12}$", "memo": "Memo",
               "explorer": "https://hashscan.io/mainnet/transaction/{}"},
    "ALGORAND": {"name": "Algorand", "symbol": "ALGO", "re": r"^[A-Z2-7]{58}$", "memo": "Note",
                 "explorer": "https://allo.info/tx/{}"},
    "ARBITRUM": {"name": "Arbitrum", "symbol": "ETH", "evm": True, "explorer": "https://arbiscan.io/tx/{}"},
    "BASE": {"name": "Base", "symbol": "ETH", "evm": True, "explorer": "https://basescan.org/tx/{}"},
    "OPTIMISM": {"name": "Optimism", "symbol": "ETH", "evm": True,
                 "explorer": "https://optimistic.etherscan.io/tx/{}"},
}
SWAP_EXTERNAL_PAIRS = {
    ("XRP", "XRPL"): ("XRP", "ripple"),
    ("DOGE", "DOGECOIN"): ("DOGE", "doge"),
    ("ADA", "CARDANO"): ("ADA", "cardano"),
    ("AVAX", "AVAX"): ("AVAX", "avax"),
    ("USDT", "AVAX"): ("USDT", "avax"),
    ("USDC", "AVAX"): ("USDC", "avax"),
    ("DOT", "POLKADOT"): ("DOT", "polkadot"),
    ("BCH", "BCH"): ("BCH", "bitcoincash"),
    ("XLM", "STELLAR"): ("XLM", "stellar"),
    ("NEAR", "NEAR"): ("NEAR", "near"),
    ("APT", "APTOS"): ("APT", "aptos"),
    ("SUI", "SUI"): ("SUI", "sui"),
    ("ATOM", "COSMOS"): ("ATOM", "cosmos"),
    ("HBAR", "HEDERA"): ("HBAR", "hedera"),
    ("ALGO", "ALGORAND"): ("ALGO", "algorand"),
    ("ETH", "ARBITRUM"): ("ETH", "arbitrum"),
    ("ARB", "ARBITRUM"): ("ARB", "arbitrum"),
    ("USDC", "ARBITRUM"): ("USDC", "arbitrum"),
    ("ETH", "BASE"): ("ETH", "base"),
    ("USDC", "BASE"): ("USDC", "base"),
    ("ETH", "OPTIMISM"): ("ETH", "optimism"),
    ("OP", "OPTIMISM"): ("OP", "optimism"),
}
SIDESHIFT_PAIRS.update(SWAP_EXTERNAL_PAIRS)


def swap_network_name(network: str) -> str:
    return (NETWORKS.get(network) or SWAP_EXTERNAL_NETWORKS.get(network) or {}).get("name", network)


def swap_memo_label(network: str):
    """Name of the memo/tag field the destination chain may need, or None."""
    return SWAP_EXTERNAL_NETWORKS.get(network, {}).get("memo")

SWAP_FINAL_STATUSES = {"settled", "refunded", "expired"}

LIFI_NATIVE_TOKEN = "0x0000000000000000000000000000000000000000"
LIFI_FINAL_STATUSES = {"DONE", "FAILED", "INVALID"}
LIFI_SLIPPAGE = "0.005"

ERC20_APPROVE_ABI = [
    {
        "constant": True,
        "inputs": [{"name": "_owner", "type": "address"},
                   {"name": "_spender", "type": "address"}],
        "name": "allowance",
        "outputs": [{"name": "", "type": "uint256"}],
        "type": "function"
    },
    {
        "constant": False,
        "inputs": [{"name": "_spender", "type": "address"},
                   {"name": "_value", "type": "uint256"}],
        "name": "approve",
        "outputs": [{"name": "", "type": "bool"}],
        "type": "function"
    },
]


def _build_lifi_pairs() -> dict:
    """(bot token, bot network) -> (chain id, token address, decimals) for EVM chains."""
    pairs = {}
    for network, info in NETWORKS.items():
        if info.get("type") != "evm":
            continue
        pairs[(info["symbol"], network)] = (info["chain_id"], LIFI_NATIVE_TOKEN, 18)
        for token in contract_tokens(network):
            meta = TOKENS[token]["networks"][network]
            if meta and meta.get("address"):
                pairs[(token, network)] = (info["chain_id"], meta["address"], meta["decimals"])
    return pairs


LIFI_PAIRS = _build_lifi_pairs()

SWAP_PROVIDERS = {
    "sideshift": "SideShift.ai",
    "lifi": "LI.FI",
}


def provider_pairs(provider: str) -> dict:
    return LIFI_PAIRS if provider == "lifi" else SIDESHIFT_PAIRS


def _hex_int(value) -> int:
    if value is None:
        return 0
    if isinstance(value, int):
        return value
    value = str(value)
    return int(value, 16) if value.startswith("0x") else int(value)


class LiFi:
    """Minimal LI.FI client: quotes plus a signed transaction from the user's wallet."""

    @staticmethod
    def _headers() -> dict:
        return {"x-lifi-api-key": LIFI_API_KEY} if LIFI_API_KEY else {}

    @staticmethod
    async def get_quote(from_key, to_key, amount: Decimal,
                        from_address: str, to_address: str) -> dict:
        from_chain, from_token, from_decimals = LIFI_PAIRS[from_key]
        to_chain, to_token, to_decimals = LIFI_PAIRS[to_key]
        raw_amount = int(Decimal(amount) * Decimal(10 ** from_decimals))
        if raw_amount <= 0:
            return {"error": "Amount too small"}
        params = {
            "fromChain": str(from_chain),
            "toChain": str(to_chain),
            "fromToken": from_token,
            "toToken": to_token,
            "fromAmount": str(raw_amount),
            "fromAddress": from_address,
            "toAddress": to_address,
            "slippage": LIFI_SLIPPAGE,
        }
        try:
            async with aiohttp.ClientSession() as session:
                async with session.get(
                    f"{LIFI_API}/quote", params=params,
                    headers=LiFi._headers(), timeout=30
                ) as resp:
                    data = await resp.json(content_type=None)
        except Exception as e:
            return {"error": str(e)}
        estimate = (data or {}).get("estimate")
        tx_request = (data or {}).get("transactionRequest")
        if not estimate or not tx_request:
            return {"error": (data or {}).get("message") or "No route available"}
        scale = Decimal(10 ** to_decimals)
        to_amount = Decimal(estimate.get("toAmount") or 0) / scale
        return {
            "from_amount_raw": raw_amount,
            "from_token": from_token,
            "from_chain": from_chain,
            "to_chain": to_chain,
            "to_amount": to_amount,
            "to_amount_min": Decimal(estimate.get("toAmountMin") or 0) / scale,
            "rate": to_amount / Decimal(amount),
            "approval_address": estimate.get("approvalAddress"),
            "tool": (data.get("toolDetails") or {}).get("name") or data.get("tool", ""),
            "duration": estimate.get("executionDuration"),
            "transaction_request": tx_request,
        }

    @staticmethod
    def _execute_sync(network: str, private_key: str, quote: dict) -> str:
        account = Account.from_key(private_key)
        chain_id = NETWORKS[network]["chain_id"]
        tx_request = quote["transaction_request"]
        nonce = evm_call(network, lambda w3: w3.eth.get_transaction_count(account.address))
        gas_price = max(
            _hex_int(tx_request.get("gasPrice")),
            evm_call(network, lambda w3: w3.eth.gas_price)
        )

        token = quote["from_token"]
        spender = quote.get("approval_address")
        if token.lower() != LIFI_NATIVE_TOKEN and spender:
            token_address = Web3.to_checksum_address(token)
            spender = Web3.to_checksum_address(spender)

            def contract(w3):
                return w3.eth.contract(address=token_address, abi=ERC20_APPROVE_ABI)

            allowance = evm_call(
                network,
                lambda w3: contract(w3).functions.allowance(account.address, spender).call()
            )
            if allowance < quote["from_amount_raw"]:
                approve_tx = evm_call(
                    network,
                    lambda w3: contract(w3).functions.approve(
                        spender, quote["from_amount_raw"]
                    ).build_transaction({
                        "from": account.address,
                        "nonce": nonce,
                        "gasPrice": gas_price,
                        "chainId": chain_id,
                    })
                )
                signed = account.sign_transaction(approve_tx)
                approve_hash = evm_send_raw(network, signed.raw_transaction, signed.hash)
                receipt = evm_call(
                    network,
                    lambda w3: w3.eth.wait_for_transaction_receipt(approve_hash, timeout=180)
                )
                if receipt.status != 1:
                    raise RuntimeError("Token approval transaction failed")
                nonce += 1

        tx = {
            "to": Web3.to_checksum_address(tx_request["to"]),
            "data": tx_request["data"],
            "value": _hex_int(tx_request.get("value")),
            "gas": _hex_int(tx_request.get("gasLimit")) or 500000,
            "gasPrice": gas_price,
            "nonce": nonce,
            "chainId": chain_id,
        }
        symbol = NETWORKS[network]["symbol"]
        needed = tx["value"] + tx["gas"] * gas_price
        have = evm_call(network, lambda w3: w3.eth.get_balance(account.address))
        if have < needed:
            raise ValueError(
                f"Insufficient {symbol} for amount + gas. Need ~"
                f"{Web3.from_wei(needed, 'ether'):.6f} {symbol}, have "
                f"{Web3.from_wei(have, 'ether'):.6f} {symbol}"
            )
        signed = account.sign_transaction(tx)
        return evm_send_raw(network, signed.raw_transaction, signed.hash)

    @staticmethod
    async def execute(network: str, private_key: str, quote: dict) -> dict:
        try:
            tx_hash = await asyncio.to_thread(
                LiFi._execute_sync, network, private_key, quote
            )
            return {"success": True, "tx_hash": tx_hash}
        except Exception as e:
            logger.error(f"LI.FI swap send error: {e}")
            return {"success": False, "error": str(e)}

    @staticmethod
    async def get_status(tx_hash: str, from_chain: int, to_chain: int) -> dict:
        params = {"txHash": tx_hash, "fromChain": str(from_chain), "toChain": str(to_chain)}
        try:
            async with aiohttp.ClientSession() as session:
                async with session.get(
                    f"{LIFI_API}/status", params=params,
                    headers=LiFi._headers(), timeout=20
                ) as resp:
                    data = await resp.json(content_type=None)
        except Exception as e:
            return {"error": str(e)}
        if not isinstance(data, dict) or "status" not in data:
            return {"error": (data or {}).get("message", "Status unavailable")}
        return data


def swap_pair_key(asset: str, network: str) -> str:
    return f"{asset}:{network}"


def swap_pair_label(asset: str, network: str) -> str:
    net_name = swap_network_name(network)
    if asset == (NETWORKS.get(network) or SWAP_EXTERNAL_NETWORKS.get(network) or {}).get("symbol"):
        if network == "OPBNB":
            return f"{asset} ({net_name} native)"
        return f"{asset} ({net_name})"
    return f"{asset} on {net_name}"


class SideShift:
    """Minimal SideShift.ai v2 client for variable-rate cross-chain swaps."""

    @staticmethod
    def _headers() -> dict:
        headers = {"Content-Type": "application/json"}
        if SIDESHIFT_SECRET:
            headers["x-sideshift-secret"] = SIDESHIFT_SECRET
        return headers

    @staticmethod
    def configured() -> bool:
        return bool(SIDESHIFT_AFFILIATE_ID)

    @staticmethod
    async def get_pair(from_pair, to_pair) -> dict:
        d_coin, d_net = from_pair
        s_coin, s_net = to_pair
        url = (
            f"{SIDESHIFT_API}/pair/{d_coin.lower()}-{d_net}/"
            f"{s_coin.lower()}-{s_net}"
        )
        try:
            async with aiohttp.ClientSession() as session:
                async with session.get(url, timeout=15) as resp:
                    data = await resp.json()
        except Exception as e:
            return {"error": str(e)}
        if "error" in data:
            return {"error": data["error"].get("message", "Pair unavailable")}
        return data

    @staticmethod
    async def create_variable_shift(
        from_pair, to_pair, settle_address: str, refund_address: str, settle_memo: str = None
    ) -> dict:
        d_coin, d_net = from_pair
        s_coin, s_net = to_pair
        payload = {
            "settleAddress": settle_address,
            "refundAddress": refund_address,
            "affiliateId": SIDESHIFT_AFFILIATE_ID,
            "depositCoin": d_coin.lower(),
            "settleCoin": s_coin.lower(),
            "depositNetwork": d_net,
            "settleNetwork": s_net,
        }
        if settle_memo:
            payload["settleMemo"] = settle_memo
        try:
            async with aiohttp.ClientSession() as session:
                async with session.post(
                    f"{SIDESHIFT_API}/shifts/variable",
                    json=payload,
                    headers=SideShift._headers(),
                    timeout=20
                ) as resp:
                    data = await resp.json()
        except Exception as e:
            return {"error": str(e)}
        if "error" in data:
            return {"error": data["error"].get("message", "Shift creation failed")}
        return data

    @staticmethod
    async def get_shift(shift_id: str) -> dict:
        try:
            async with aiohttp.ClientSession() as session:
                async with session.get(
                    f"{SIDESHIFT_API}/shifts/{shift_id}", timeout=15
                ) as resp:
                    data = await resp.json()
        except Exception as e:
            return {"error": str(e)}
        if "error" in data:
            return {"error": data["error"].get("message", "Shift not found")}
        return data


async def get_swap_holdings(user_id: int, pairs: dict) -> list:
    """On-chain balances for every (asset, network) pair the provider can swap."""
    wallets = {w["network"]: w["address"] for w in db.get_all_wallets(user_id)}
    solana_accounts = None

    async def solana_spl_balance(asset, address):
        # One token-account listing for all SPL pairs; parallel per-mint calls get rate-limited.
        nonlocal solana_accounts
        if solana_accounts is None:
            solana_accounts = asyncio.ensure_future(solana_token_accounts(address))
        held = await solana_accounts
        if "error" in held:
            return await BalanceChecker.get_token_balance(asset, "SOLANA", address)
        mint = TOKENS[asset]["networks"]["SOLANA"]["address"]
        accounts = [a for a in held["accounts"] if a["mint"] == mint]
        raw = sum(a["amount"] for a in accounts)
        decimals = accounts[0]["decimals"] if accounts else TOKENS[asset]["networks"]["SOLANA"]["decimals"]
        return {"balance": dec_str(Decimal(raw) / Decimal(10 ** decimals))}

    async def fetch(asset, network, address):
        if asset == NETWORKS[network]["symbol"]:
            result = await BalanceChecker.get_balance(network, address)
        elif network == "SOLANA" and TOKENS.get(asset, {}).get("networks", {}).get("SOLANA"):
            result = await solana_spl_balance(asset, address)
        else:
            result = await BalanceChecker.get_token_balance(asset, network, address)
        try:
            balance = Decimal(str((result or {}).get("balance") or "0"))
        except Exception:
            balance = Decimal("0")
        return asset, network, balance

    tasks = [
        fetch(asset, network, wallets[network])
        for (asset, network) in pairs
        if network in wallets
    ]
    results = await asyncio.gather(*tasks, return_exceptions=True)
    holdings = []
    for item in results:
        if isinstance(item, Exception):
            continue
        asset, network, balance = item
        if balance > 0:
            holdings.append({"asset": asset, "network": network, "balance": balance})
    return holdings


def swap_targets(user_id: int, from_asset: str, from_network: str, pairs: dict) -> list:
    """Destination pairs; without a bot wallet there the user enters their own address."""
    return [
        (asset, network) for (asset, network) in pairs
        if (asset, network) != (from_asset, from_network)
    ]


def _swap_cancel_row(back: str = None):
    row = [ikb("Cancel", callback_data="cancel_convert", emoji_fallback="\u274c")]
    if back:
        row.insert(0, ikb("Back", callback_data=f"swap_back:{back}", emoji_fallback="\U0001F519"))
    return row


async def _swap_edit(query, caption: str, keyboard: list):
    markup = InlineKeyboardMarkup(keyboard) if keyboard else None
    if query.message.photo:
        await query.edit_message_caption(caption=caption, parse_mode="HTML", reply_markup=markup)
    else:
        await query.edit_message_text(caption, parse_mode="HTML", reply_markup=markup)


def _convert_provider_view():
    keyboard = [
        [ikb("SideShift.ai", callback_data="swap_prov:sideshift", ui_name="convert")],
        [ikb("LI.FI", callback_data="swap_prov:lifi", ui_name="convert")],
        [ikb("Back", callback_data="main_menu", emoji_fallback="\U0001F519"),
         ikb("Cancel", callback_data="cancel_convert", emoji_fallback="\u274c")],
    ]
    sideshift_note = "" if SideShift.configured() else " <i>(not configured)</i>"
    caption = (
        f"{h_html('convert', 'Convert')}\n\n"
        f"<b>SideShift.ai</b>{sideshift_note}\n"
        "Cross-chain: BTC, LTC, SOL, USDT/USDC on Solana, TRON, ETH, BSC, Polygon\n\n"
        "<b>LI.FI</b>\n"
        "DEX + bridges: ETH, BSC, opBNB, Polygon\n\n"
        "<b>Choose a swap provider:</b>"
    )
    return caption, keyboard


def _convert_from_view(swap: dict):
    keyboard = []
    for key, balance in swap["holdings"].items():
        asset, network = key.split(":")
        keyboard.append([
            ikb(f"{swap_pair_label(asset, network)}  {_fmt_amount(balance)}",
                callback_data=f"swap_from:{key}", token=asset)
        ])
    keyboard.append(_swap_cancel_row("prov"))
    caption = (
        f"{h_html('convert', 'Convert')}\n\n"
        f"Real-time swap powered by {esc(SWAP_PROVIDERS[swap['provider']])}\n\n"
        "<b>Which asset do you want to swap from?</b>"
    )
    return caption, keyboard


def _convert_to_view(targets: list, swap: dict):
    buttons = [ikb(swap_pair_label(a, n), callback_data=f"swap_to:{swap_pair_key(a, n)}", token=a)
               for (a, n) in targets]
    keyboard = [buttons[i:i + 2] for i in range(0, len(buttons), 2)]
    keyboard.append(_swap_cancel_row("from"))
    caption = (
        f"{h_html('convert', 'Convert')}\n\n"
        f"From: <b>{esc(swap_pair_label(swap['from_asset'], swap['from_network']))}</b>\n"
        f"Available: <code>{esc(_fmt_amount(swap['balance']))} {esc(swap['from_asset'])}</code>\n\n"
        "<b>Swap to which asset?</b>"
    )
    return caption, keyboard


def _convert_amount_caption(swap: dict) -> str:
    return (
        f"{h_html('convert', 'Convert')}\n\n"
        f"From: <b>{esc(swap_pair_label(swap['from_asset'], swap['from_network']))}</b>\n"
        f"To: <b>{esc(swap_pair_label(swap['to_asset'], swap['to_network']))}</b>\n\n"
        f"Live rate: <code>1 {esc(swap['from_asset'])} \u2248 "
        f"{esc(_fmt_amount(swap['rate']))} {esc(swap['to_asset'])}</code>\n"
        + (
            f"Min: <code>{esc(_fmt_amount(swap['min']))}</code>  "
            f"Max: <code>{esc(_fmt_amount(swap['max']))}</code> {esc(swap['from_asset'])}\n"
            if swap.get("min") and swap.get("max") else ""
        ) +
        f"Available: <code>{esc(_fmt_amount(swap['balance']))} {esc(swap['from_asset'])}</code>\n\n"
        f"<b>Enter the amount of {esc(swap['from_asset'])} to swap:</b>"
    )


@convert_cards
async def convert_back(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not await check_callback_auth(update):
        return ConversationHandler.END
    query = update.callback_query
    await query.answer()
    target = query.data.split(":", 1)[1]
    swap = context.user_data.get("swap") or {}

    if target == "prov" or not swap.get("holdings"):
        context.user_data.pop("swap", None)
        caption, keyboard = _convert_provider_view()
        state = CONVERT_PROVIDER
    elif target == "from" or "from_asset" not in swap:
        swap = {"provider": swap["provider"], "holdings": swap["holdings"]}
        context.user_data["swap"] = swap
        caption, keyboard = _convert_from_view(swap)
        state = CONVERT_FROM_ASSET
    elif target == "to" or "to_asset" not in swap:
        for k in ("to_asset", "to_network", "rate", "min", "max", "amount", "dest_address"):
            swap.pop(k, None)
        targets = swap_targets(
            query.from_user.id, swap["from_asset"], swap["from_network"],
            provider_pairs(swap["provider"])
        )
        caption, keyboard = _convert_to_view(targets, swap)
        state = CONVERT_TO_ASSET
    elif target == "dest" and "amount" in swap and swap.get("to_network") in SWAP_EXTERNAL_NETWORKS:
        swap.pop("dest_address", None)
        swap.pop("dest_memo", None)
        caption, keyboard = _convert_dest_address_caption(swap), [_swap_cancel_row("amount")]
        state = CONVERT_DEST_ADDRESS
    elif target == "dest" and "amount" in swap:
        swap.pop("dest_address", None)
        swap.pop("dest_memo", None)
        caption, keyboard = _convert_dest_view(query.from_user.id, swap)
        state = CONVERT_DEST
    else:
        swap.pop("amount", None)
        swap.pop("dest_address", None)
        caption = _convert_amount_caption(swap)
        keyboard = [_swap_cancel_row("to")]
        state = CONVERT_AMOUNT_AI

    try:
        await _swap_edit(query, caption, keyboard)
    except Exception as e:
        logger.warning(f"Convert back navigation failed: {e}")
    return state


def _fmt_amount(value) -> str:
    try:
        d = Decimal(str(value))
    except Exception:
        return str(value)
    return f"{d.normalize():f}"


async def _start_convert(bot, chat_id: int, user_id: int, context):
    context.user_data.pop("swap", None)

    caption, keyboard = _convert_provider_view()
    if await send_rich_screen(bot, chat_id, "convert", caption, InlineKeyboardMarkup(keyboard)):
        return CONVERT_PROVIDER
    await bot.send_photo(
        chat_id=chat_id,
        photo=open(get_banner_path("convert"), "rb"),
        caption=caption,
        parse_mode="HTML",
        reply_markup=InlineKeyboardMarkup(keyboard)
    )
    return CONVERT_PROVIDER


@convert_cards
async def receive_convert_provider(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not await check_callback_auth(update):
        return ConversationHandler.END
    query = update.callback_query
    provider = query.data.split(":", 1)[1]
    if provider not in SWAP_PROVIDERS:
        await query.answer()
        return CONVERT_PROVIDER
    if provider == "sideshift" and not SideShift.configured():
        await query.answer(
            "SideShift is not configured. Set SIDESHIFT_AFFILIATE_ID on the server, or choose LI.FI.",
            show_alert=True
        )
        return CONVERT_PROVIDER
    await query.answer()

    provider_name = SWAP_PROVIDERS[provider]
    await query.edit_message_caption(
        caption=f"{h_html('convert', 'Convert')}\n\n<b>Loading your balances...</b>",
        parse_mode="HTML"
    )

    holdings = await get_swap_holdings(query.from_user.id, provider_pairs(provider))
    if not holdings:
        await query.edit_message_caption(
            caption=(
                f"{h_html('convert', 'Convert')}\n\n"
                f"No assets swappable via {esc(provider_name)} found in your wallets.\n"
                "Deposit funds first."
            ),
            parse_mode="HTML",
            reply_markup=InlineKeyboardMarkup([_swap_cancel_row("prov")])
        )
        return CONVERT_PROVIDER

    swap = {
        "provider": provider,
        "holdings": {
            swap_pair_key(h["asset"], h["network"]): str(h["balance"]) for h in holdings
        }
    }
    context.user_data["swap"] = swap

    caption, keyboard = _convert_from_view(swap)
    await query.edit_message_caption(
        caption=caption,
        parse_mode="HTML",
        reply_markup=InlineKeyboardMarkup(keyboard)
    )
    return CONVERT_FROM_ASSET


@convert_cards
async def convert_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    user_id = update.effective_user.id
    if not is_authorized(user_id):
        await update.message.reply_text(
            "*You are not authorised to use the bot!*",
            parse_mode="Markdown"
        )
        return ConversationHandler.END
    return await _start_convert(
        context.bot, update.message.chat_id, user_id, context
    )


@convert_cards
async def show_convert_menu(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not await check_callback_auth(update):
        return ConversationHandler.END
    query = update.callback_query
    await query.answer()
    try:
        await query.message.delete()
    except Exception:
        pass
    return await _start_convert(
        context.bot, query.message.chat_id, query.from_user.id, context
    )


@convert_cards
async def receive_convert_from_asset(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not await check_callback_auth(update):
        return ConversationHandler.END
    query = update.callback_query
    await query.answer()

    swap = context.user_data.get("swap") or {}
    key = query.data.split(":", 1)[1]
    if key not in swap.get("holdings", {}):
        await query.answer("Selection expired, run /convert again", show_alert=True)
        return ConversationHandler.END

    from_asset, from_network = key.split(":")
    swap.update({
        "from_asset": from_asset,
        "from_network": from_network,
        "balance": swap["holdings"][key],
    })
    context.user_data["swap"] = swap

    targets = swap_targets(
        query.from_user.id, from_asset, from_network,
        provider_pairs(swap.get("provider", "sideshift"))
    )
    if not targets:
        await query.edit_message_caption(
            caption=(
                f"{h_html('convert', 'Convert')}\n\n"
                "No destination wallet available. Generate a wallet on the "
                "target network first."
            ),
            parse_mode="HTML",
            reply_markup=InlineKeyboardMarkup([_swap_cancel_row("from")])
        )
        return CONVERT_FROM_ASSET

    caption, keyboard = _convert_to_view(targets, swap)
    await query.edit_message_caption(
        caption=caption,
        parse_mode="HTML",
        reply_markup=InlineKeyboardMarkup(keyboard)
    )
    return CONVERT_TO_ASSET


@convert_cards
async def receive_convert_to_asset(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not await check_callback_auth(update):
        return ConversationHandler.END
    query = update.callback_query
    await query.answer()

    swap = context.user_data.get("swap") or {}
    if "from_asset" not in swap:
        return ConversationHandler.END

    provider = swap.get("provider", "sideshift")
    pairs = provider_pairs(provider)
    to_asset, to_network = query.data.split(":", 1)[1].split(":")
    if (to_asset, to_network) not in pairs:
        return CONVERT_TO_ASSET

    await query.edit_message_caption(
        caption=f"{h_html('convert', 'Convert')}\n\n<b>Fetching live rate...</b>",
        parse_mode="HTML"
    )

    if provider == "lifi":
        user_id = query.from_user.id
        source_wallet = db.get_wallet(user_id, swap["from_network"])
        dest_wallet = db.get_wallet(user_id, to_network)
        quote = await LiFi.get_quote(
            (swap["from_asset"], swap["from_network"]), (to_asset, to_network),
            Decimal(swap["balance"]), source_wallet["address"],
            (dest_wallet or source_wallet)["address"]
        )
        pair = quote if "error" in quote else {"rate": quote["rate"], "min": None, "max": None}
    else:
        pair = await SideShift.get_pair(
            pairs[(swap["from_asset"], swap["from_network"])], pairs[(to_asset, to_network)]
        )
    if "error" in pair:
        await query.edit_message_caption(
            caption=(
                f"{h_html('convert', 'Convert')}\n\n"
                f"<b>Pair unavailable:</b> {esc(pair['error'])}"
            ),
            parse_mode="HTML",
            reply_markup=InlineKeyboardMarkup([_swap_cancel_row("to")])
        )
        return CONVERT_TO_ASSET

    swap.update({
        "to_asset": to_asset,
        "to_network": to_network,
        "rate": pair.get("rate"),
        "min": pair.get("min"),
        "max": pair.get("max"),
    })
    context.user_data["swap"] = swap

    caption = _convert_amount_caption(swap)
    await query.edit_message_caption(
        caption=caption,
        parse_mode="HTML",
        reply_markup=InlineKeyboardMarkup([_swap_cancel_row("to")])
    )
    return CONVERT_AMOUNT_AI


@convert_cards
async def receive_convert_amount_ai(update: Update, context: ContextTypes.DEFAULT_TYPE):
    user_id = update.effective_user.id
    if not is_authorized(user_id):
        return ConversationHandler.END

    swap = context.user_data.get("swap") or {}
    if "to_asset" not in swap:
        return ConversationHandler.END

    try:
        await update.message.delete()
    except Exception:
        pass

    try:
        amount = Decimal(update.message.text.strip().replace(",", ""))
    except Exception:
        amount = Decimal("0")

    balance = Decimal(swap["balance"])
    from_asset = swap["from_asset"]

    error = None
    if amount <= 0:
        error = "Please enter a valid positive number."
    elif amount > balance:
        error = f"Insufficient balance. Available: {_fmt_amount(balance)} {from_asset}"
    elif swap.get("min") and amount < Decimal(str(swap["min"])):
        error = f"Minimum is {_fmt_amount(swap['min'])} {from_asset}"
    elif swap.get("max") and amount > Decimal(str(swap["max"])):
        error = f"Maximum is {_fmt_amount(swap['max'])} {from_asset}"

    if error:
        await context.bot.send_message(
            chat_id=update.message.chat_id,
            text=f"<b>{esc(error)}</b>\n\nEnter the amount again:",
            parse_mode="HTML",
            reply_markup=InlineKeyboardMarkup([_swap_cancel_row("to")])
        )
        return CONVERT_AMOUNT_AI

    swap["amount"] = str(amount)
    swap.pop("dest_address", None)
    swap.pop("dest_memo", None)
    context.user_data["swap"] = swap

    if swap["to_network"] in SWAP_EXTERNAL_NETWORKS:
        swap["dest_custom"] = True
        await context.bot.send_message(
            chat_id=update.message.chat_id, text=_convert_dest_address_caption(swap),
            parse_mode="HTML", reply_markup=InlineKeyboardMarkup([_swap_cancel_row("amount")])
        )
        return CONVERT_DEST_ADDRESS

    caption, keyboard = _convert_dest_view(user_id, swap)
    await context.bot.send_photo(
        chat_id=update.message.chat_id,
        photo=open(get_banner_path("convert"), "rb"),
        caption=caption,
        parse_mode="HTML",
        reply_markup=InlineKeyboardMarkup(keyboard)
    )
    return CONVERT_DEST


def _convert_dest_view(user_id: int, swap: dict):
    to_asset, to_network = swap["to_asset"], swap["to_network"]
    keyboard = []
    bot_wallet = db.get_wallet(user_id, to_network)
    if bot_wallet:
        keyboard.append([ikb(
            f"My bot wallet ({format_address(bot_wallet['address'])})",
            callback_data="swap_dest:bot", ui_name="wallets"
        )])
    keyboard.append([ikb("Another address", callback_data="swap_dest:custom", emoji_fallback="\u270f\ufe0f")])
    keyboard.append(_swap_cancel_row("amount"))
    caption = (
        f"{h_html('convert', 'Convert')}\n\n"
        f"You send: <code>{esc(_fmt_amount(swap['amount']))} {esc(swap['from_asset'])}</code> "
        f"({esc(NETWORKS[swap['from_network']]['name'])})\n"
        f"You receive: <b>{esc(to_asset)}</b> ({esc(swap_network_name(to_network))})\n\n"
        f"<b>Where do you want to receive the {esc(to_asset)}?</b>"
    )
    return caption, keyboard


def _convert_dest_address_caption(swap: dict, error: str = None) -> str:
    network_name = swap_network_name(swap["to_network"])
    memo = swap_memo_label(swap["to_network"])
    return (
        f"{h_html('convert', 'Convert')}\n\n"
        + (f"<b>{esc(error)}</b>\n\n" if error else "")
        + f"<b>Send the {esc(swap['to_asset'])} address on {esc(network_name)} "
        f"where you want to receive the swapped funds:</b>\n\n"
        + (f"<i>You can add a {esc(memo)} in the next step.</i>\n" if memo else "")
        + "<i>Double-check the address and network. Funds sent to a wrong address cannot be recovered.</i>"
    )


def _is_valid_swap_dest(address: str, network: str) -> bool:
    external = SWAP_EXTERNAL_NETWORKS.get(network)
    if external:
        if external.get("evm"):
            return Web3.is_address(address)
        return bool(re.match(external["re"], address))
    if NETWORKS.get(network, {}).get("type") == "evm":
        return Web3.is_address(address)
    return bool(is_valid_address(address, network))


@convert_cards
async def receive_convert_dest(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not await check_callback_auth(update):
        return ConversationHandler.END
    query = update.callback_query
    await query.answer()
    user_id = query.from_user.id
    swap = context.user_data.get("swap") or {}
    if "amount" not in swap:
        await _swap_edit(query, "<b>This swap has expired. Run /convert or /swap again.</b>", None)
        return ConversationHandler.END

    if query.data.split(":", 1)[1] == "custom":
        swap.pop("dest_address", None)
        await _swap_edit(query, _convert_dest_address_caption(swap), [_swap_cancel_row("dest")])
        return CONVERT_DEST_ADDRESS

    bot_wallet = db.get_wallet(user_id, swap["to_network"])
    if not bot_wallet:
        await query.answer("You don't have a bot wallet on this network.", show_alert=True)
        return CONVERT_DEST
    swap["dest_address"] = bot_wallet["address"]
    swap["dest_custom"] = False
    return await _show_convert_confirm(context, query.message.chat_id, user_id, swap, query=query)


@convert_cards
async def receive_convert_dest_address(update: Update, context: ContextTypes.DEFAULT_TYPE):
    user_id = update.effective_user.id
    if not is_authorized(user_id):
        return ConversationHandler.END
    swap = context.user_data.get("swap") or {}
    if "amount" not in swap:
        return ConversationHandler.END

    address = (update.message.text or "").strip()
    try:
        await update.message.delete()
    except Exception:
        pass

    if not _is_valid_swap_dest(address, swap["to_network"]):
        await context.bot.send_message(
            chat_id=update.message.chat_id,
            text=_convert_dest_address_caption(
                swap, f"That is not a valid {swap_network_name(swap['to_network'])} address."
            ),
            parse_mode="HTML",
            reply_markup=InlineKeyboardMarkup([_swap_cancel_row("dest")])
        )
        return CONVERT_DEST_ADDRESS

    if NETWORKS.get(swap["to_network"], {}).get("type") == "evm" or \
            SWAP_EXTERNAL_NETWORKS.get(swap["to_network"], {}).get("evm"):
        address = Web3.to_checksum_address(address)
    bot_wallet = db.get_wallet(user_id, swap["to_network"])
    swap["dest_address"] = address
    swap["dest_custom"] = not (bot_wallet and bot_wallet["address"].lower() == address.lower())
    swap.pop("dest_memo", None)
    memo = swap_memo_label(swap["to_network"])
    if memo:
        context.user_data["swap"] = swap
        await context.bot.send_message(
            chat_id=update.message.chat_id, text=_convert_dest_memo_caption(swap), parse_mode="HTML",
            reply_markup=InlineKeyboardMarkup(_convert_dest_memo_keyboard(swap))
        )
        return CONVERT_DEST_MEMO
    return await _show_convert_confirm(context, update.message.chat_id, user_id, swap)


def _convert_dest_memo_caption(swap: dict, error: str = None) -> str:
    memo = swap_memo_label(swap["to_network"])
    return (
        f"{h_html('convert', 'Convert')}\n\n"
        + (f"<b>{esc(error)}</b>\n\n" if error else "")
        + f"<b>{esc(memo)}:</b> reply with the {esc(memo.lower())} for this address.\n\n"
        f"<i>Exchanges usually need one, or the funds are lost. "
        f"If it's your own wallet, tap No {esc(memo)}.</i>"
    )


def _convert_dest_memo_keyboard(swap: dict) -> list:
    memo = swap_memo_label(swap["to_network"])
    return [[ikb(f"No {memo} - Skip", callback_data="swap_memo_skip", emoji_fallback="\u23ed")],
            _swap_cancel_row("dest")]


@convert_cards
async def receive_convert_dest_memo(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Optional memo / destination tag for coins sent to an outside address."""
    query = update.callback_query
    if query:
        if not await check_callback_auth(update):
            return ConversationHandler.END
        await query.answer()
        user_id, chat_id = query.from_user.id, query.message.chat_id
    else:
        user_id, chat_id = update.effective_user.id, update.message.chat_id
        if not is_authorized(user_id):
            return ConversationHandler.END
    swap = context.user_data.get("swap") or {}
    if "dest_address" not in swap:
        return ConversationHandler.END
    if query:
        swap["dest_memo"] = ""
        return await _show_convert_confirm(context, chat_id, user_id, swap, query=query)

    memo = (update.message.text or "").strip()
    try:
        await update.message.delete()
    except Exception:
        pass
    label = swap_memo_label(swap["to_network"])
    error = None
    if swap["to_network"] == "XRPL" and not (memo.isdigit() and int(memo) <= 4294967295):
        error = "A destination tag is a number, e.g. 123456."
    elif len(memo.encode()) > 100:
        error = f"That {label.lower()} is too long."
    if error:
        await context.bot.send_message(
            chat_id=chat_id, text=_convert_dest_memo_caption(swap, error), parse_mode="HTML",
            reply_markup=InlineKeyboardMarkup(_convert_dest_memo_keyboard(swap))
        )
        return CONVERT_DEST_MEMO
    swap["dest_memo"] = memo
    return await _show_convert_confirm(context, chat_id, user_id, swap)


async def _show_convert_confirm(context, chat_id: int, user_id: int, swap: dict, query=None):
    """Quote the swap to the chosen destination and show the Confirm Swap screen."""
    from_asset = swap["from_asset"]
    amount = Decimal(swap["amount"])
    dest_address = swap["dest_address"]

    async def show(caption, keyboard):
        if query:
            await _swap_edit(query, caption, keyboard)
        else:
            await context.bot.send_photo(
                chat_id=chat_id,
                photo=open(get_banner_path("convert"), "rb"),
                caption=caption,
                parse_mode="HTML",
                reply_markup=InlineKeyboardMarkup(keyboard)
            )

    provider = swap.get("provider", "sideshift")
    if provider == "lifi":
        source_wallet = db.get_wallet(user_id, swap["from_network"])
        quote = await LiFi.get_quote(
            (from_asset, swap["from_network"]), (swap["to_asset"], swap["to_network"]),
            amount, source_wallet["address"], dest_address
        )
        if "error" in quote:
            swap.pop("amount", None)
            swap.pop("dest_address", None)
            context.user_data["swap"] = swap
            await show(
                f"<b>No route for this amount:</b> {esc(quote['error'])}\n\nEnter the amount again:",
                [_swap_cancel_row("to")]
            )
            return CONVERT_AMOUNT_AI
        rate = quote["rate"]
        estimated = quote["to_amount"]
        footer = (
            f"<i>Route: {esc(quote['tool'])}. Minimum received after slippage: "
            f"{esc(_fmt_amount(quote['to_amount_min'].quantize(Decimal('0.00000001'))))} "
            f"{esc(swap['to_asset'])}. Gas is paid from your source wallet.</i>"
        )
    else:
        pairs = provider_pairs(provider)
        pair = await SideShift.get_pair(
            pairs[(from_asset, swap["from_network"])],
            pairs[(swap["to_asset"], swap["to_network"])]
        )
        rate = Decimal(str(pair.get("rate") or swap.get("rate") or "0"))
        estimated = amount * rate
        footer = (
            "<i>Final amount is fixed by SideShift when your deposit confirms on-chain. "
            "Network fees are deducted from your source wallet.</i>"
        )

    swap["rate"] = str(rate)
    context.user_data["swap"] = swap

    dest_label = "your address" if swap.get("dest_custom") else "your bot wallet"
    keyboard = [
        [ikb("Confirm Swap", callback_data="confirm_convert_ai", emoji_fallback="\u2705")],
        _swap_cancel_row("dest"),
    ]
    caption = (
        f"{h_html('convert', 'Confirm Swap')}\n\n"
        f"You send: <code>{esc(_fmt_amount(amount))} {esc(from_asset)}</code> "
        f"({esc(NETWORKS[swap['from_network']]['name'])})\n"
        f"You receive: <code>\u2248 {esc(_fmt_amount(estimated.quantize(Decimal('0.00000001'))))} "
        f"{esc(swap['to_asset'])}</code> ({esc(swap_network_name(swap['to_network']))})\n"
        f"Live rate: <code>1 {esc(from_asset)} \u2248 {esc(_fmt_amount(rate))} {esc(swap['to_asset'])}</code>\n\n"
        f"Receive at ({dest_label}):\n<code>{esc(dest_address)}</code>\n"
        + (f"{esc(swap_memo_label(swap['to_network']))}: <code>{esc(swap['dest_memo'])}</code>\n"
           if swap.get("dest_memo") else "")
        + "\n"
        f"{footer}"
    )
    await show(caption, keyboard)
    return ConversationHandler.END

def _swap_status_text(shift: dict, swap_row: dict = None) -> str:
    status = shift.get("status", "unknown")
    status_labels = {
        "waiting": "Waiting for your deposit to arrive",
        "pending": "Deposit detected, awaiting confirmations",
        "processing": "Deposit confirmed, exchanging",
        "review": "Under review by SideShift",
        "settling": "Sending funds to your wallet",
        "settled": "Completed - funds delivered",
        "refund": "Refund initiated",
        "refunding": "Refund in progress",
        "refunded": "Refunded to your wallet",
        "expired": "Expired - no deposit received",
        "multiple": "Multiple deposits detected",
    }
    lines = [
        f"{h_html('convert', 'Swap Status')}\n",
        f"Status: <b>{esc(status_labels.get(status, status.title()))}</b>",
        f"Shift ID: <code>{esc(shift.get('id', ''))}</code>",
    ]
    d_coin = shift.get("depositCoin", "")
    s_coin = shift.get("settleCoin", "")
    if shift.get("depositAmount"):
        lines.append(f"Deposited: <code>{esc(_fmt_amount(shift['depositAmount']))} {esc(d_coin)}</code>")
    elif swap_row:
        lines.append(f"Sent: <code>{esc(_fmt_amount(swap_row['amount']))} {esc(swap_row['from_asset'])}</code>")
    if shift.get("settleAmount"):
        lines.append(f"Received: <code>{esc(_fmt_amount(shift['settleAmount']))} {esc(s_coin)}</code>")
    if shift.get("settleHash"):
        lines.append(f"Settle TX: <code>{esc(shift['settleHash'])}</code>")
    return "\n".join(lines)


def _swap_status_keyboard(shift_id: str, swap_row: dict, shift: dict) -> InlineKeyboardMarkup:
    rows = []
    if swap_row and swap_row.get("deposit_tx_hash"):
        rows.append([
            ikb("Deposit TX", url=tx_explorer_url(swap_row["from_network"], swap_row["deposit_tx_hash"]),
                ui_name="explorer")
        ])
    if shift.get("settleHash") and swap_row:
        rows.append([
            ikb("Settle TX", url=tx_explorer_url(swap_row["to_network"], shift["settleHash"]),
                ui_name="explorer")
        ])
    rows.append([ikb("Track on SideShift", url=f"https://sideshift.ai/orders/{shift_id}", ui_name="explorer")])
    if shift.get("status") not in SWAP_FINAL_STATUSES:
        rows.append([ikb("Refresh Status", callback_data=f"swap_status:{shift_id}", emoji_fallback="\U0001F504")])
    return InlineKeyboardMarkup(rows)


def _lifi_swap_id(tx_hash: str) -> str:
    return "lf-" + tx_hash.lower().removeprefix("0x")[:24]


def _lifi_status_text(status: dict, swap_row: dict) -> str:
    state = status.get("status", "NOT_FOUND")
    labels = {
        "NOT_FOUND": "Waiting for the transaction to be indexed",
        "PENDING": "In progress",
        "DONE": "Completed - funds delivered",
        "FAILED": "Failed",
        "INVALID": "Invalid transaction",
    }
    lines = [
        f"{h_html('convert', 'Swap Status')}\n",
        f"Status: <b>{esc(labels.get(state, state.title()))}</b>",
    ]
    if status.get("substatusMessage"):
        lines.append(f"<i>{esc(status['substatusMessage'])}</i>")
    lines.append(
        f"Sent: <code>{esc(_fmt_amount(swap_row['amount']))} {esc(swap_row['from_asset'])}</code> "
        f"({esc(NETWORKS.get(swap_row['from_network'], {}).get('name', swap_row['from_network']))})"
    )
    receiving = status.get("receiving") or {}
    token = receiving.get("token") or {}
    if receiving.get("amount") and token.get("decimals") is not None:
        received = Decimal(receiving["amount"]) / Decimal(10 ** int(token["decimals"]))
        lines.append(f"Received: <code>{esc(_fmt_amount(received))} {esc(token.get('symbol', swap_row['to_asset']))}</code>")
    lines.append(f"TX: <code>{esc(swap_row['deposit_tx_hash'])}</code>")
    return "\n".join(lines)


def _lifi_status_keyboard(swap_row: dict, status: dict) -> InlineKeyboardMarkup:
    tx_hash = swap_row["deposit_tx_hash"]
    rows = [[ikb("Source TX", url=tx_explorer_url(swap_row["from_network"], tx_hash), ui_name="explorer")]]
    receiving = status.get("receiving") or {}
    if receiving.get("txLink") and receiving.get("txHash") != tx_hash:
        rows.append([ikb("Destination TX", url=receiving["txLink"], ui_name="explorer")])
    rows.append([ikb("Track on LI.FI", url=f"https://scan.li.fi/tx/{tx_hash}", ui_name="explorer")])
    if status.get("status") not in LIFI_FINAL_STATUSES:
        rows.append([ikb("Refresh Status", callback_data=f"swap_status:{swap_row['shift_id']}",
                         emoji_fallback="\U0001F504")])
    return InlineKeyboardMarkup(rows)


async def _confirm_lifi_swap(query, swap: dict, user_id: int):
    from_asset, from_network = swap["from_asset"], swap["from_network"]
    to_asset, to_network = swap["to_asset"], swap["to_network"]
    amount = swap["amount"]

    source_wallet = db.get_wallet(user_id, from_network)
    dest_address = swap.get("dest_address") or (db.get_wallet(user_id, to_network) or {}).get("address")
    if not source_wallet or not dest_address:
        await query.edit_message_caption(caption="<b>Wallet not found.</b>", parse_mode="HTML")
        return

    await query.edit_message_caption(
        caption=f"{h_html('convert', 'Convert')}\n\n<b>Getting a fresh LI.FI route...</b>",
        parse_mode="HTML"
    )
    quote = await LiFi.get_quote(
        (from_asset, from_network), (to_asset, to_network),
        Decimal(amount), source_wallet["address"], dest_address
    )
    if "error" in quote:
        await query.edit_message_caption(
            caption=(
                f"{h_html('convert', 'Swap Failed')}\n\n"
                f"<b>Could not get a route:</b> {esc(quote['error'])}"
            ),
            parse_mode="HTML"
        )
        return

    await query.edit_message_caption(
        caption=(
            f"{h_html('convert', 'Convert')}\n\n"
            f"<b>Sending {esc(_fmt_amount(amount))} {esc(from_asset)} via {esc(quote['tool'])}...</b>"
        ),
        parse_mode="HTML"
    )

    try:
        private_key = CryptoUtils.decrypt_private_key(source_wallet["encrypted_private_key"])
        logger.info(f"User {user_id} swapping {amount} {from_asset}/{from_network} -> {to_asset}/{to_network} via LI.FI")
        result = await LiFi.execute(from_network, private_key, quote)
    finally:
        private_key = None

    if not result.get("success"):
        await query.edit_message_caption(
            caption=(
                f"{h_html('convert', 'Swap Failed')}\n\n"
                f"<b>{esc(result.get('error', 'Unknown error'))}</b>"
            ),
            parse_mode="HTML"
        )
        return

    tx_hash = result["tx_hash"]
    swap_id = _lifi_swap_id(tx_hash)
    db.save_swap(
        swap_id, user_id, from_asset, from_network, to_asset, to_network,
        amount, "lifi", tx_hash
    )
    swap_row = db.get_swap(swap_id)
    await query.edit_message_caption(
        caption=(
            f"{h_html('convert', 'Swap Submitted')}\n\n"
            f"Sent <code>{esc(_fmt_amount(amount))} {esc(from_asset)}</code> via {esc(quote['tool'])}.\n"
            f"You will receive \u2248 <b>{esc(_fmt_amount(quote['to_amount'].quantize(Decimal('0.00000001'))))} "
            f"{esc(to_asset)}</b> at <code>{esc(dest_address)}</code>.\n\n"
            f"TX: <code>{esc(tx_hash)}</code>\n\n"
            "Tap <b>Refresh Status</b> to track progress."
        ),
        parse_mode="HTML",
        reply_markup=_lifi_status_keyboard(swap_row, {"status": "PENDING"})
    )


@convert_cards
async def confirm_convert_ai(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Create the swap order and send the source asset from the user's wallet."""
    if not await check_callback_auth(update):
        return
    query = update.callback_query
    await query.answer()

    chat_id = query.message.chat_id
    user_id = query.from_user.id

    swap = context.user_data.pop("swap", None)
    if not swap or "amount" not in swap:
        await query.edit_message_caption(
            caption="<b>This swap has expired. Run /convert or /swap again.</b>",
            parse_mode="HTML"
        )
        return

    if swap.get("provider") == "lifi":
        await _confirm_lifi_swap(query, swap, user_id)
        return

    from_asset, from_network = swap["from_asset"], swap["from_network"]
    to_asset, to_network = swap["to_asset"], swap["to_network"]
    amount = swap["amount"]

    await query.edit_message_caption(
        caption=f"{h_html('convert', 'Convert')}\n\n<b>Creating swap order...</b>",
        parse_mode="HTML"
    )

    source_wallet = db.get_wallet(user_id, from_network)
    dest_address = swap.get("dest_address") or (db.get_wallet(user_id, to_network) or {}).get("address")
    if not source_wallet or not dest_address:
        await query.edit_message_caption(
            caption="<b>Wallet not found.</b>", parse_mode="HTML"
        )
        return

    if (from_asset, from_network) not in SIDESHIFT_PAIRS or (to_asset, to_network) not in SIDESHIFT_PAIRS:
        await query.edit_message_caption(
            caption="<b>This pair is not supported by SideShift.</b>", parse_mode="HTML"
        )
        return

    shift = await SideShift.create_variable_shift(
        SIDESHIFT_PAIRS[(from_asset, from_network)],
        SIDESHIFT_PAIRS[(to_asset, to_network)],
        settle_address=dest_address,
        refund_address=source_wallet["address"],
        settle_memo=swap.get("dest_memo") or None,
    )
    if "error" in shift:
        await query.edit_message_caption(
            caption=(
                f"{h_html('convert', 'Swap Failed')}\n\n"
                f"<b>Could not create order:</b> {esc(shift['error'])}"
            ),
            parse_mode="HTML"
        )
        return

    shift_id = shift.get("id", "")
    deposit_address = shift.get("depositAddress", "")
    deposit_memo = shift.get("depositMemo") or None
    if deposit_memo and from_network != "TON":
        await query.edit_message_caption(
            caption=f"{h_html('convert', 'Swap Failed')}\n\n<b>Provider asked for a deposit memo the bot can't send on this network.</b>",
            parse_mode="HTML"
        )
        return
    if not deposit_address:
        await query.edit_message_caption(
            caption=f"{h_html('convert', 'Swap Failed')}\n\n<b>Provider returned no deposit address.</b>",
            parse_mode="HTML"
        )
        return

    await query.edit_message_caption(
        caption=(
            f"{h_html('convert', 'Convert')}\n\n"
            f"Order <code>{esc(shift_id)}</code> created.\n"
            f"<b>Sending {esc(_fmt_amount(amount))} {esc(from_asset)} to the exchange...</b>"
        ),
        parse_mode="HTML"
    )

    net_info = NETWORKS[from_network]
    token_meta = TOKENS.get(from_asset, {}).get("networks", {}).get(from_network, {})
    token_address = None if token_meta.get("native") or from_asset == net_info["symbol"] else token_meta.get("address")

    try:
        private_key = CryptoUtils.decrypt_private_key(source_wallet["encrypted_private_key"])
        logger.info(f"User {user_id} swapping {amount} {from_asset}/{from_network} -> {to_asset}/{to_network} via shift {shift_id}")

        if token_address and net_info["type"] == "evm":
            result = await WithdrawalHandler.withdraw_evm(
                from_network, private_key, deposit_address, amount, token_address
            )
        elif token_address and net_info["type"] == "solana":
            result = await WithdrawalHandler.withdraw_solana_token(
                private_key, deposit_address, amount, token_address,
                decimals=token_meta.get("decimals", 6)
            )
        elif token_address and net_info["type"] == "tron":
            result = await WithdrawalHandler.withdraw_tron_token(
                private_key, deposit_address, amount, token_address,
                decimals=token_meta.get("decimals", 6)
            )
        else:
            result = await WithdrawalHandler.withdraw(
                from_network, private_key, deposit_address, amount, memo=deposit_memo
            )
    except Exception as e:
        logger.error(f"Swap deposit send error: {e}")
        result = {"success": False, "error": str(e)}
    finally:
        private_key = None

    if not result.get("success"):
        await query.edit_message_caption(
            caption=(
                f"{h_html('convert', 'Swap Failed')}\n\n"
                f"Order <code>{esc(shift_id)}</code> was created but the deposit "
                f"could not be sent:\n<b>{esc(result.get('error', 'Unknown error'))}</b>\n\n"
                "No funds left your wallet. The order will expire automatically."
            ),
            parse_mode="HTML"
        )
        return

    tx_hash = result.get("tx_hash") or ""
    explorer_url = result.get("explorer_url") or ""
    if explorer_url:
        tx_hash = explorer_url.rstrip("/").split("/")[-1] or tx_hash

    db.save_swap(
        shift_id, user_id, from_asset, from_network, to_asset, to_network,
        amount, deposit_address, tx_hash
    )
    swap_row = db.get_swap(shift_id)

    caption = (
        f"{h_html('convert', 'Swap Submitted')}\n\n"
        f"Sent <code>{esc(_fmt_amount(amount))} {esc(from_asset)}</code> to the exchange.\n"
        f"You will receive <b>{esc(to_asset)}</b> at "
        f"<code>{esc(dest_address)}</code> once the deposit confirms.\n\n"
        f"Shift ID: <code>{esc(shift_id)}</code>\n"
        f"Deposit TX: <code>{esc(tx_hash)}</code>\n\n"
        "Tap <b>Refresh Status</b> to track progress."
    )
    await query.edit_message_caption(
        caption=caption,
        parse_mode="HTML",
        reply_markup=_swap_status_keyboard(shift_id, swap_row, {"status": "waiting"})
    )


@convert_cards
async def swap_status_callback(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Refresh a swap's status from SideShift."""
    if not await check_callback_auth(update):
        return
    query = update.callback_query
    await query.answer("Checking status...")

    shift_id = query.data.split(":", 1)[1]
    swap_row = db.get_swap(shift_id)
    if swap_row and swap_row["user_id"] != query.from_user.id:
        return

    if shift_id.startswith("lf-"):
        if not swap_row:
            return
        status = await LiFi.get_status(
            swap_row["deposit_tx_hash"],
            NETWORKS[swap_row["from_network"]]["chain_id"],
            NETWORKS[swap_row["to_network"]]["chain_id"],
        )
        if "error" in status:
            await query.answer(f"Could not fetch status: {status['error']}", show_alert=True)
            return
        db.update_swap_status(shift_id, status.get("status", "UNKNOWN").lower())
        try:
            await query.edit_message_caption(
                caption=_lifi_status_text(status, swap_row),
                parse_mode="HTML",
                reply_markup=_lifi_status_keyboard(swap_row, status)
            )
        except Exception as e:
            if "not modified" not in str(e).lower():
                logger.error(f"Swap status edit failed: {e}")
        return

    shift = await SideShift.get_shift(shift_id)
    if "error" in shift:
        await query.answer(f"Could not fetch status: {shift['error']}", show_alert=True)
        return

    if swap_row:
        db.update_swap_status(shift_id, shift.get("status", "unknown"))

    try:
        await query.edit_message_caption(
            caption=_swap_status_text(shift, swap_row),
            parse_mode="HTML",
            reply_markup=_swap_status_keyboard(shift_id, swap_row, shift)
        )
    except Exception as e:
        if "not modified" not in str(e).lower():
            logger.error(f"Swap status edit failed: {e}")


@convert_cards
async def cancel_convert(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not await check_callback_auth(update):
        return ConversationHandler.END
    query = update.callback_query
    await query.answer()

    context.user_data.pop("swap", None)

    try:
        if query.message.photo:
            await query.edit_message_caption(
                caption="<b>Swap Cancelled</b>", parse_mode="HTML"
            )
        else:
            await query.edit_message_text(
                "<b>Swap Cancelled</b>", parse_mode="HTML"
            )
    except Exception:
        pass

    return ConversationHandler.END


async def show_tokens_menu(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not await check_callback_auth(update):
        return
    query = update.callback_query
    await query.answer()

    text = "*Token Balances*\nSelect a token to check:"

    await edit_message_with_banner(
        query, "tokens", text, get_token_keyboard()
    )


async def show_token_networks(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not await check_callback_auth(update):
        return
    query = update.callback_query
    await query.answer()

    token = query.data.split("_")[1]
    token_info = TOKENS.get(token)

    if not token_info:
        await edit_message_with_banner(
            query, "tokens", "*Token not found*", get_back_button("menu_tokens")
        )
        return

    text = (
        f"*{token_info['name']}*\n\n"
        f"Select a network to check your {token_info['symbol']} balance:"
    )

    await edit_message_with_banner(
        query, "tokens", text, get_token_network_keyboard(token)
    )


async def show_token_balance_networks(
    update: Update,
    context: ContextTypes.DEFAULT_TYPE
):
    if not await check_callback_auth(update):
        return
    query = update.callback_query
    await query.answer()

    token = query.data.split("_")[2]
    token_info = TOKENS.get(token)

    if not token_info:
        await edit_message_with_banner(
            query, "balance", "*Token not found*", get_back_button("menu_balance")
        )
        return

    keyboard = []
    for network in token_info.get("networks", {}).keys():
        net_info = NETWORKS.get(network)
        if net_info:
            keyboard.append([
                InlineKeyboardButton(
                    f"{net_info['name']}",
                    callback_data=f"tokenbal_{token}_{network}"
                )
            ])

    keyboard.append([InlineKeyboardButton("Back", callback_data="menu_balance")])

    text = (
        f"*{token_info['name']}*\n\n"
        f"Select a network to check your {token_info['symbol']} balance:"
    )

    await edit_message_with_banner(
        query, "balance", text, InlineKeyboardMarkup(keyboard)
    )


async def check_token_balance(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not await check_callback_auth(update):
        return
    query = update.callback_query
    await query.answer("Fetching token balance...")

    parts = query.data.split("_")
    token = parts[1]
    network = parts[2]

    user_id = query.from_user.id
    token_info = TOKENS.get(token)
    network_info = NETWORKS.get(network)

    if not token_info or not network_info:
        await edit_message_with_banner(
            query, "tokens", "*Invalid token or network*", get_back_button("menu_tokens")
        )
        return

    wallet = db.get_wallet(user_id, network)

    if not wallet:
        keyboard = [
            [InlineKeyboardButton(
                f"Generate {network_info['name']} Wallet",
                callback_data=f"gen_{network}"
            )],
            [InlineKeyboardButton("Back", callback_data=f"token_{token}")]
        ]
        await edit_message_with_banner(
            query, "tokens",
            f"*No {network_info['name']} Wallet*\n\n"
            f"You need a {network_info['name']} wallet to check "
            f"{token_info['symbol']} balance.",
            InlineKeyboardMarkup(keyboard)
        )
        return

    await edit_message_with_banner(
        query, "tokens",
        f"*Fetching {token_info['symbol']} balance on {network_info['name']}...*",
        None
    )

    balance_info = await BalanceChecker.get_token_balance(
        token, network, wallet["address"]
    )
    balance_str = balance_info.get("balance", "0")

    keyboard = [
        [InlineKeyboardButton("Refresh", callback_data=f"tokenbal_{token}_{network}")],
        [InlineKeyboardButton("Back", callback_data=f"token_{token}")],
        [InlineKeyboardButton("Main Menu", callback_data="main_menu")]
    ]

    text = (
        f"*{token_info['symbol']} Balance*\n\n"
        f"*Network:* {network_info['name']}\n"
        f"*Balance:* `{balance_str} {token_info['symbol']}`\n\n"
        f"*Wallet:*\n`{wallet['address']}`"
    )
    await edit_message_with_banner(
        query, "tokens", text, InlineKeyboardMarkup(keyboard)
    )


async def handle_text_commands(
    update: Update,
    context: ContextTypes.DEFAULT_TYPE
):
    if update.message is None:
        return

    user_id = update.effective_user.id
    if not is_authorized(user_id):
        return

    text = update.message.text.lower().strip()

    if text in ["/menu", "/start", "menu", "home"]:
        await start(update, context)

def is_valid_btc_like_address(address: str, network_type: str) -> bool:
    """Basic validation for legacy/segwit Bitcoin-like addresses."""
    if not address:
        return False
    lower = address.lower()
    if network_type == "btc":
        if lower.startswith("bc1") and len(address) >= 39:
            return True
        if address[0] in ("1", "3") and 25 <= len(address) <= 35:
            return True
        return False
    if network_type == "ltc":
        if lower.startswith("ltc1") and len(address) >= 39:
            return True
        if address[0] in ("L", "M") and 25 <= len(address) <= 35:
            return True
        return False
    return False


def get_ledger_asset(network: str, token_key: str = None) -> str:
    if token_key:
        return token_key
    network_to_asset = {
        "ETH": "ETH",
        "BSC": "BNB",
        "OPBNB": "BNB",
        "POLYGON": "MATIC",
        "SOLANA": "SOL",
        "TRON": "TRX",
        "LTC": "LTC",
        "BTC": "BTC",
        "TON": "TON",
    }
    return network_to_asset.get(network, network)


DEPOSIT_POLL_INTERVAL = 15
DEPOSIT_POLL_GAP = {"btc": 1.0, "ltc": 1.0, "ton": 0.0}
monitor_started_at = time.time()
notified_deposit_txs = set()
_notification_tasks = set()


def _spawn_background(coro):
    task = asyncio.create_task(coro)
    _notification_tasks.add(task)
    task.add_done_callback(_notification_tasks.discard)


async def send_deposit_alert(bot, chat_ids, network, address, symbol, amount, new_balance,
                             tx_hash, explorer_url, timestamp=None):
    """Deposit notification as an image card + buttons (rich, else photo, else text)."""
    network_name = NETWORKS.get(network, {}).get("name", network)
    try:
        usd_value = Decimal(str(amount)) * await PriceFetcher.get_price(symbol)
    except Exception:
        usd_value = None
    when = format_ist(timestamp or time.time())
    rows = [[ikb("View on Explorer", ui_name="explorer", url=explorer_url, style="primary")]]
    if tx_hash:
        rows[0].append(ikb("Copy Hash", ui_name="copy", copy_text=CopyTextButton(tx_hash), style="success"))
    rows.append([ikb("Balance", callback_data="menu_balance", ui_name="balance", style="primary")])
    keyboard = InlineKeyboardMarkup(rows)
    try:
        png = await asyncio.to_thread(
            render_deposit_card, symbol, amount, network_name, usd_value, new_balance, address,
            tx_hash, when, _bot_brand(bot)
        )
    except Exception as e:
        logger.warning(f"Deposit card render failed: {e}")
        png = None
    text = (
        f"{h_html('deposit', 'Deposit Received' + (' · ' + VEX_WALLET_NAME if vex_name(address) else ''))}\n\n"
        f"{tok(symbol)}  <b>+{esc(_fmt_amount(amount))} {esc(symbol)}</b>  [{esc(network_name)}]\n"
        f"{ui('money')}  <b>Balance:</b>  <code>{esc(new_balance)} {esc(symbol)}</code>"
    )
    for chat_id in chat_ids:
        if chat_id < 0 and MINI_APP.get("auth") and MINI_APP["auth"].email_for_user(chat_id):
            await email_notify(chat_id, f"Deposit received: +{_fmt_amount(amount)} {symbol}", text, explorer_url)
            continue
        try:
            sent = await send_rich_screen(bot, chat_id, None, "", keyboard, image=png) if png else None
            if not sent and png:
                try:
                    sent = await bot.send_photo(chat_id=chat_id, photo=png, reply_markup=keyboard)
                except Exception as e:
                    logger.warning(f"Deposit card photo failed, sending text: {e}")
            if not sent:
                await bot.send_message(chat_id=chat_id, text=text, parse_mode="HTML", reply_markup=keyboard)
        except Exception as e:
            logger.error(f"Error sending deposit notification to {chat_id}: {e}")


async def _resolve_new_deposit(network: str, address: str, token_name: str, since: float, attempts: int):
    """Find the latest incoming tx that hasn't been notified yet (retries while indexers catch up)."""
    for i in range(attempts):
        try:
            info = await TransactionChecker.find_deposit_tx(network, address, token_name)
        except Exception as e:
            logger.error(f"Deposit lookup failed for {network} {address}: {e}")
            info = {}
        tx_hash = info.get("tx_hash")
        ts = info.get("timestamp")
        if tx_hash and tx_hash not in notified_deposit_txs and (ts is None or ts >= since):
            return info
        if i + 1 < attempts:
            await asyncio.sleep(4)
    return None


async def check_wallet_transactions(application):
    global wallet_cache_initialized

    wallets = db.get_all_wallets_with_users()
    if not wallets:
        return

    # On first run, just initialize the cache without sending notifications
    # This prevents spam notifications for existing balances when bot starts
    is_first_run = not wallet_cache_initialized

    async def notify_deposit(
        user_id, network, address, symbol, old_balance, new_balance, token_name=None
    ):
        old_val = Decimal(old_balance) if old_balance else Decimal("0")
        new_val = Decimal(new_balance) if new_balance else Decimal("0")
        diff = new_val - old_val
        min_threshold = Decimal("0.0001") if token_name is None else Decimal("0.5")
        if abs(diff) < min_threshold:
            return
        if not db.get_user_notification_setting(user_id):
            return

        cooldown_key = f"{user_id}:{network}:{address}:{token_name or 'NATIVE'}"
        network_info = NETWORKS.get(network, {})
        since = max(monitor_started_at, time.time() - 900)

        # The amount comes from the deposit tx itself, so a withdrawal made before
        # this poll doesn't shrink the reported deposit.
        tx_info = await _resolve_new_deposit(
            network, address, token_name, since, attempts=4 if diff > 0 else 1
        )
        if tx_info:
            notified_deposit_txs.add(tx_info["tx_hash"])
            amount = tx_info.get("amount")
            if amount is None or amount <= 0:
                if diff <= 0:
                    return
                amount = diff
            if amount < min_threshold:
                return
            explorer_url = tx_info["explorer_url"]
        else:
            if diff <= 0:
                if new_val < last_notified_balances.get(cooldown_key, new_val + 1):
                    last_notified_balances[cooldown_key] = new_val
                return
            if new_val <= last_notified_balances.get(cooldown_key, old_val) + min_threshold:
                return
            now = time.time()
            if now - notification_cooldowns.get(cooldown_key, 0) < 300:
                return
            notification_cooldowns[cooldown_key] = now
            amount = diff
            explorer_url = address_explorer_url(network, address)
        last_notified_balances[cooldown_key] = new_val

        chats = [vex_owner_id(user_id)]
        if user_id == ALLOWED_USER_ID and ALLOWED_CHAT_ID:
            # Also send owner notifications to the configured group chat
            chats.append(ALLOWED_CHAT_ID)
        await send_deposit_alert(
            application.bot, chats, network, address, symbol, amount, new_balance,
            tx_info.get("tx_hash") if tx_info else None, explorer_url,
            tx_info.get("timestamp") if tx_info else None,
        )

    def handle_change(cache_key, user_id, network, address, symbol, current, token_key=None):
        old = wallet_balances_cache.get(cache_key)
        wallet_balances_cache[cache_key] = current
        if old is None or is_first_run:
            return
        old_val = Decimal(old) if old else Decimal("0")
        new_val = Decimal(current) if current else Decimal("0")
        if new_val == old_val:
            return
        if new_val - old_val > Decimal("0.0001"):
            ledger_asset = get_ledger_asset(network, token_key)
            db.credit_balance(user_id, ledger_asset, new_val - old_val, "deposit", network)
            logger.info(f"Credited {new_val - old_val} {ledger_asset} to internal balance for user {user_id}")
        _spawn_background(
            notify_deposit(user_id, network, address, symbol, old, current, token_key)
        )

    async def check_wallet(wallet, gap):
        user_id = wallet["user_id"]
        network = wallet["network"]
        address = wallet["address"]

        try:
            balance_info = await BalanceChecker.get_balance(network, address)
            if balance_info.get("error"):
                logger.warning(
                    f"Balance check error for {network} {address}: {balance_info.get('error')}"
                )
            else:
                handle_change(
                    f"{user_id}:{network}:{address}:NATIVE", user_id, network, address,
                    balance_info.get("symbol", network), balance_info.get("balance", "0")
                )
        except Exception as e:
            logger.error(f"Error checking native balance for {network}: {e}")

        if not contract_tokens(network):
            return
        if gap:
            await asyncio.sleep(gap)
        try:
            balances = await token_balances(network, address)
        except Exception as e:
            logger.error(f"Error checking token balances on {network}: {e}")
            return
        for token_key, amount in balances.items():
            handle_change(
                f"{user_id}:{network}:{address}:{token_key}", user_id, network, address,
                TOKENS[token_key]["symbol"], f"{amount.normalize():f}", token_key
            )

    async def scan_network(network, network_wallets):
        gap = DEPOSIT_POLL_GAP.get(NETWORKS.get(network, {}).get("type"), 0.2)
        for wallet in network_wallets:
            await check_wallet(wallet, gap)
            if gap:
                await asyncio.sleep(gap)

    by_network = {}
    for wallet in wallets:
        by_network.setdefault(wallet["network"], []).append(wallet)
    await asyncio.gather(
        *(scan_network(n, ws) for n, ws in by_network.items()), return_exceptions=True
    )

    # Mark cache as initialized after first run completes
    if is_first_run:
        wallet_cache_initialized = True
        logger.info("Wallet balance cache initialized - notifications will start from next check")


async def transaction_monitor_loop(application):
    logger.info(f"Transaction monitor started - checking every {DEPOSIT_POLL_INTERVAL} seconds")
    await asyncio.sleep(10)
    while True:
        started = time.monotonic()
        try:
            await check_wallet_transactions(application)
        except Exception as e:
            logger.error(f"Transaction monitor error: {e}")
        elapsed = time.monotonic() - started
        await asyncio.sleep(max(3, DEPOSIT_POLL_INTERVAL - elapsed))


async def background_sync_balances():
    """Background task to sync balances every 300 seconds (5 minutes)."""
    import asyncio
    logger.info("Background balance sync started - syncing every 300 seconds")
    await asyncio.sleep(60)  # Offset from transaction monitor
    
    while True:
        try:
            # Sync balances for all authorized users
            users = set(USER_ACCESS.keys()) | AUTHORIZED_USER_IDS
            if PUBLIC_BOT:
                users |= {w["user_id"] for w in db.get_all_wallets_with_users()}
            for user_id in list(users):
                wallets = db.get_all_wallets(user_id)
                if not wallets:
                    continue
                
                # Aggregate token balances across all networks
                token_totals = {t: Decimal("0") for t in TOKENS
                                if any(is_contract_token(t, n) for n in NETWORKS)}
                
                for wallet in wallets:
                    network = wallet["network"]
                    address = wallet["address"]
                    
                    # Sync native balances
                    try:
                        balance_info = await BalanceChecker.get_balance(network, address)
                        if not balance_info.get("error"):
                            onchain_balance = Decimal(balance_info.get("balance", "0"))
                            ledger_asset = get_ledger_asset(network)
                            internal_balance = db.get_internal_balance(user_id, ledger_asset)
                            
                            # Only log significant changes (> 0.01)
                            diff = abs(onchain_balance - internal_balance)
                            if diff > Decimal("0.01"):
                                db.update_internal_balance(user_id, ledger_asset, onchain_balance)
                                logger.info(f"Background sync: {user_id} {ledger_asset} {internal_balance} -> {onchain_balance}")
                            elif onchain_balance != internal_balance:
                                # Still update but don't log small changes
                                db.update_internal_balance(user_id, ledger_asset, onchain_balance)
                    except Exception as e:
                        logger.debug(f"Background sync error for {network}: {e}")
                    
                    # Add delay between RPC calls to avoid rate limiting
                    await asyncio.sleep(2)
                    
                    # Collect token balances
                    if contract_tokens(network):
                        try:
                            for token_key, onchain_token in (await token_balances(network, address)).items():
                                token_totals[token_key] += onchain_token
                        except Exception as e:
                            logger.debug(f"Background sync token error on {network}: {e}")
                        await asyncio.sleep(2)
                
                # Update aggregated token balances
                for token_key in token_totals:
                    total_onchain = token_totals[token_key]
                    ledger_asset = get_ledger_asset(None, token_key)
                    internal_balance = db.get_internal_balance(user_id, ledger_asset)
                    
                    # Only log significant changes (> 0.01)
                    diff = abs(total_onchain - internal_balance)
                    if diff > Decimal("0.01"):
                        db.update_internal_balance(user_id, ledger_asset, total_onchain)
                        logger.info(f"Background sync: {user_id} {ledger_asset} {internal_balance} -> {total_onchain}")
                    elif total_onchain != internal_balance:
                        # Still update but don't log small changes
                        db.update_internal_balance(user_id, ledger_asset, total_onchain)
                
        except Exception as e:
            logger.error(f"Background sync error: {e}")
        
        await asyncio.sleep(300)  # 5 minutes between syncs to reduce RPC calls



# ---------------------------------------------------------------- Mini App (view-only)
MINI_APP_URL = os.getenv("MINI_APP_URL", "").strip()
MINI_APP_HOST = os.getenv("MINI_APP_HOST", "127.0.0.1")
MINI_APP_PORT = int(os.getenv("MINI_APP_PORT", "8080") or 8080)
MINI_APP = {"runner": None}
_MINI_QR_CACHE = {}


def _utc_to_ist(ts) -> str:
    try:
        dt = datetime.strptime(str(ts)[:19], "%Y-%m-%d %H:%M:%S")
    except (TypeError, ValueError):
        return str(ts or "")
    return (dt + timedelta(hours=5, minutes=30)).strftime("%d %b %Y, %I:%M %p IST")


def _utc_iso(ts) -> str:
    return str(ts)[:19].replace(" ", "T") + "Z" if ts else ""


MINI_PINNED_NETWORKS = ("BSC", "BTC", "TRON", "POLYGON", "SOLANA", "LTC", "TON")


def _mini_asset(asset) -> str:
    if str(asset or "").startswith("c:"):
        return (custom_token(asset) or {}).get("symbol") or "TOKEN"
    return "GRAM" if str(asset or "").upper() in ("TON", "TONCOIN") else str(asset or "")


def _mini_net(net) -> dict:
    info = NETWORKS.get(net or "", {})
    return {"network": net or "", "network_name": info.get("name", net or ""),
            "network_symbol": info.get("symbol", net or "")}


def _mini_history(user_id: int, limit: int = 60) -> dict:
    items = []
    conn = sqlite3.connect(db.db_path)
    try:
        cur = conn.cursor()
        cur.execute(
            "SELECT l.asset, l.tx_type, l.amount, l.network, l.tx_hash, l.status, l.created_at, "
            "(SELECT t.destination FROM transactions t WHERE t.user_id = l.user_id AND t.tx_hash = l.tx_hash "
            "AND l.tx_hash IS NOT NULL AND l.tx_hash != '' LIMIT 1) FROM ledger l "
            "WHERE l.user_id = ? AND l.tx_type != 'sync' ORDER BY l.id DESC LIMIT ?", (user_id, limit)
        )
        own = {w["network"]: w["address"] for w in db.get_all_wallets(user_id) or []}
        for asset, kind, amount, net, tx_hash, status, ts, dest in cur.fetchall():
            url = tx_explorer_url(net, tx_hash) if net in NETWORKS and tx_hash else ""
            mine = own.get(net, "")
            items.append({"kind": kind or "", "asset": _mini_asset(asset), "amount": str(amount),
                          **_mini_net(net), "url": url, "status": status or "completed",
                          "hash": tx_hash or "", "to": dest or (mine if kind in ("deposit", "recover") else ""),
                          "from": mine if kind == "withdraw" else "",
                          "time": _utc_to_ist(ts), "ts": str(ts or ""), "iso": _utc_iso(ts)})
        try:
            cur.execute(
                "SELECT shift_id, from_asset, from_network, to_asset, amount, status, created_at "
                "FROM swaps WHERE user_id = ? ORDER BY created_at DESC LIMIT ?", (user_id, limit)
            )
            for sid, fa, fn, ta, amount, status, ts in cur.fetchall():
                items.append({"kind": "swap", "asset": f"{_mini_asset(fa)} \u2192 {_mini_asset(ta)}",
                              "amount": f"{amount} {_mini_asset(fa)}", **_mini_net(fn),
                              "url": f"https://sideshift.ai/orders/{sid}" if sid else "",
                              "status": status or "pending", "time": _utc_to_ist(ts), "ts": str(ts or ""),
                              "iso": _utc_iso(ts)})
        except sqlite3.Error:
            pass
    finally:
        conn.close()
    items.sort(key=lambda i: i["ts"], reverse=True)
    return {"items": items[:limit]}


# ---------------------------------------------------------------- Custom tokens (added by the user)
CUSTOM_TOKEN_CHAINS = {"ETH": "ethereum", "BSC": "bsc", "OPBNB": "opbnb", "POLYGON": "polygon",
                       "SOLANA": "solana", "TRON": "tron"}
_TW_CHAINS = {"ETH": "ethereum", "BSC": "smartchain", "POLYGON": "polygon", "SOLANA": "solana", "TRON": "tron"}
CUSTOM_TOKEN_LIMIT = 50
CUSTOM_TOKENS = {}
_DEX_CACHE = {}
_CT_BALANCES = {}
DEX_TTL = 120
CT_BALANCE_TTL = 30
_EVM_RX = re.compile(r"0x[0-9a-fA-F]{40}")
_TRON_RX = re.compile(r"T[1-9A-HJ-NP-Za-km-z]{33}")
_SOL_RX = re.compile(r"[1-9A-HJ-NP-Za-km-z]{32,44}")


def custom_key(network: str, contract: str) -> str:
    c = contract.lower() if NETWORKS[network]["type"] == "evm" else contract
    return f"c:{network}:{c}"


def _register_custom(row: dict) -> dict:
    entry = {"name": row["name"] or row["symbol"], "symbol": row["symbol"], "custom": True,
             "logo": row.get("logo") or "",
             "networks": {row["network"]: {"address": row["contract"], "decimals": int(row["decimals"])}}}
    CUSTOM_TOKENS[row["token_key"]] = entry
    return entry


def custom_token(key):
    """TOKENS-style entry for a user-added token key (c:NETWORK:contract), else None."""
    if not isinstance(key, str) or not key.startswith("c:"):
        return None
    hit = CUSTOM_TOKENS.get(key)
    if hit is None:
        row = db.custom_token_meta(key)
        hit = _register_custom(row) if row else None
    return hit


def token_info(token) -> dict:
    if not token:
        return {}
    return TOKENS.get(token) or custom_token(token) or {}


def contract_address_networks(text: str) -> list:
    """Networks a pasted contract / mint address could be on."""
    t = text.strip()
    if _EVM_RX.fullmatch(t):
        return [n for n in CUSTOM_TOKEN_CHAINS if NETWORKS.get(n, {}).get("type") == "evm"]
    if _TRON_RX.fullmatch(t):
        return ["TRON"]
    if _SOL_RX.fullmatch(t) and not t.startswith("0x"):
        return ["SOLANA"]
    return []


def token_logo_fallback(network: str, contract: str) -> str:
    chain = _TW_CHAINS.get(network)
    if not chain:
        return ""
    if NETWORKS[network]["type"] == "evm":
        try:
            contract = Web3.to_checksum_address(contract)
        except Exception:
            return ""
    return f"https://raw.githubusercontent.com/trustwallet/assets/master/blockchains/{chain}/assets/{contract}/logo.png"


def _clean_symbol(text) -> str:
    return re.sub(r"[^A-Za-z0-9.$+_\-\u20ae]", "", str(text or ""))[:12]


def _clean_name(text) -> str:
    return re.sub(r"[\x00-\x1f<>`*_\[\]]", "", str(text or "")).strip()[:40]


def _abi_string(hexdata) -> str:
    try:
        b = bytes.fromhex(str(hexdata or "")[2:] if str(hexdata or "").startswith("0x") else str(hexdata or ""))
    except ValueError:
        return ""
    if len(b) >= 64:
        off = int.from_bytes(b[:32], "big")
        if off + 32 <= len(b):
            ln = int.from_bytes(b[off:off + 32], "big")
            if ln <= 256 and off + 32 + ln <= len(b):
                return b[off + 32:off + 32 + ln].decode("utf-8", "ignore").strip("\x00 ")
    return b[:32].rstrip(b"\x00").decode("utf-8", "ignore").strip()


async def evm_token_meta(network: str, contract: str):
    """{symbol, name, decimals} read from an ERC-20 contract; None if it isn't one; raises if no RPC answers."""
    info = NETWORKS[network]
    batch = [{"jsonrpc": "2.0", "id": i, "method": "eth_call", "params": [{"to": contract, "data": d}, "latest"]}
             for i, d in enumerate(("0x95d89b41", "0x06fdde03", "0x313ce567"))]
    last = "no RPC answered"
    async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=8)) as session:
        for url in [info.get("rpc")] + info.get("rpc_fallbacks", []):
            if not url:
                continue
            try:
                async with session.post(url, json=batch) as resp:
                    data = await resp.json(content_type=None)
            except Exception as e:
                last = str(e)
                continue
            if not isinstance(data, list):
                last = str(data)[:120]
                continue
            res = {item.get("id"): item.get("result") for item in data if isinstance(item, dict)}
            dec = res.get(2)
            if not dec or dec == "0x":
                return None
            try:
                decimals = int(dec, 16)
            except ValueError:
                return None
            if decimals > 36:
                return None
            return {"symbol": _abi_string(res.get(0)), "name": _abi_string(res.get(1)), "decimals": decimals}
    raise RuntimeError(last)


async def tron_token_meta(contract: str):
    async def call(sel):
        data = await tron_wallet_call("triggerconstantcontract", {
            "owner_address": contract, "contract_address": contract,
            "function_selector": sel, "parameter": "", "visible": True})
        out = (data.get("constant_result") or [None])[0]
        return out if data.get("result", {}).get("result") and out else None
    sym, name, dec = await asyncio.gather(call("symbol()"), call("name()"), call("decimals()"))
    if not dec:
        return None
    decimals = int(dec, 16)
    if decimals > 36:
        return None
    return {"symbol": _abi_string(sym), "name": _abi_string(name), "decimals": decimals}


async def _jupiter_lookup(query: str) -> list:
    async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=8)) as session:
        async with session.get("https://lite-api.jup.ag/tokens/v2/search", params={"query": query}) as resp:
            data = await resp.json(content_type=None)
    return data if isinstance(data, list) else []


async def solana_token_meta(mint: str):
    try:
        for item in await _jupiter_lookup(mint):
            if item.get("id") == mint and item.get("decimals") is not None:
                return {"symbol": item.get("symbol") or "", "name": item.get("name") or "",
                        "decimals": int(item["decimals"]), "logo": item.get("icon") or "",
                        "verified": bool(item.get("isVerified"))}
    except Exception as e:
        logger.debug(f"Jupiter lookup failed for {mint}: {e}")
    data = await solana_rpc("getAccountInfo", [mint, {"encoding": "jsonParsed"}])
    if "result" not in data:
        raise RuntimeError(solana_error_text(data))
    parsed = ((data["result"] or {}).get("value") or {}).get("data") or {}
    parsed = parsed.get("parsed") if isinstance(parsed, dict) else None
    if not parsed or parsed.get("type") != "mint":
        return None
    return {"symbol": "", "name": "", "decimals": int(parsed["info"]["decimals"])}


async def token_meta(network: str, contract: str):
    kind = NETWORKS[network]["type"]
    if kind == "evm":
        return await evm_token_meta(network, contract)
    if kind == "tron":
        return await tron_token_meta(contract)
    if kind == "solana":
        return await solana_token_meta(contract)
    return None


def _same_contract(network: str, a: str, b: str) -> bool:
    return a.lower() == b.lower() if NETWORKS[network]["type"] == "evm" else a == b


async def dex_tokens(network: str, contracts: list) -> dict:
    """{contract: {price, change, logo, liquidity, symbol, name}} from DexScreener (USD, cached)."""
    chain = CUSTOM_TOKEN_CHAINS.get(network)
    now, out, missing = time.time(), {}, []
    for c in dict.fromkeys(contracts):
        hit = _DEX_CACHE.get((network, c.lower()))
        if hit and now - hit[0] < DEX_TTL:
            out[c] = hit[1]
        else:
            missing.append(c)
    for i in range(0, len(missing) if chain else 0, 30):
        part = missing[i:i + 30]
        try:
            async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=6)) as session:
                async with session.get(f"https://api.dexscreener.com/tokens/v1/{chain}/{','.join(part)}") as resp:
                    pairs = await resp.json(content_type=None) if resp.status == 200 else []
        except Exception as e:
            logger.debug(f"DexScreener lookup failed on {network}: {e}")
            for c in part:
                hit = _DEX_CACHE.get((network, c.lower()))
                if hit:
                    out[c] = hit[1]
            continue
        for c in part:
            best = None
            for p in pairs if isinstance(pairs, list) else []:
                base = p.get("baseToken") or {}
                if not _same_contract(network, str(base.get("address") or ""), c):
                    continue
                liq = float((p.get("liquidity") or {}).get("usd") or 0)
                if best is None or liq > best["liquidity"]:
                    try:
                        price = Decimal(str(p.get("priceUsd"))) if p.get("priceUsd") else None
                    except Exception:
                        price = None
                    best = {"price": price, "change": (p.get("priceChange") or {}).get("h24"),
                            "logo": (p.get("info") or {}).get("imageUrl") or "", "liquidity": liq,
                            "symbol": base.get("symbol") or "", "name": base.get("name") or ""}
            info = best or {"price": None, "change": None, "logo": "", "liquidity": 0, "symbol": "", "name": ""}
            _DEX_CACHE[(network, c.lower())] = (now, info)
            out[c] = info
    return out


async def dex_search(query: str) -> list:
    """Tokens on Vex's networks matching a name or symbol, most liquid first."""
    chains = {v: k for k, v in CUSTOM_TOKEN_CHAINS.items() if k in NETWORKS}
    try:
        async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=6)) as session:
            async with session.get("https://api.dexscreener.com/latest/dex/search", params={"q": query}) as resp:
                data = await resp.json(content_type=None) if resp.status == 200 else {}
    except Exception as e:
        logger.debug(f"DexScreener search failed: {e}")
        return []
    seen, out = {}, []
    for p in (data or {}).get("pairs") or []:
        net = chains.get(p.get("chainId"))
        base = p.get("baseToken") or {}
        addr = str(base.get("address") or "")
        if not net or not addr:
            continue
        liq = float((p.get("liquidity") or {}).get("usd") or 0)
        k = (net, addr.lower())
        if k in seen and seen[k]["liquidity"] >= liq:
            continue
        try:
            price = Decimal(str(p.get("priceUsd"))) if p.get("priceUsd") else None
        except Exception:
            price = None
        seen[k] = {"network": net, "contract": addr, "symbol": base.get("symbol") or "", "name": base.get("name") or "",
                   "price": price, "change": (p.get("priceChange") or {}).get("h24"),
                   "logo": (p.get("info") or {}).get("imageUrl") or "", "liquidity": liq}
    out = sorted(seen.values(), key=lambda x: x["liquidity"], reverse=True)
    return [x for x in out if x["liquidity"] >= 1000][:20]


async def _evm_contract_balances(network: str, address: str, contracts: list) -> dict:
    info = NETWORKS[network]
    owner = address.lower().replace("0x", "").rjust(64, "0")
    batch = [{"jsonrpc": "2.0", "id": i, "method": "eth_call",
              "params": [{"to": c, "data": "0x70a08231" + owner}, "latest"]} for i, c in enumerate(contracts)]
    async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=8)) as session:
        for url in [info.get("rpc")] + info.get("rpc_fallbacks", []):
            if not url:
                continue
            try:
                async with session.post(url, json=batch) as resp:
                    data = await resp.json(content_type=None)
            except Exception:
                continue
            if not isinstance(data, list):
                continue
            out = {}
            for item in data:
                if not isinstance(item, dict) or not isinstance(item.get("id"), int) or item["id"] >= len(contracts):
                    continue
                res = item.get("result")
                if res is None:
                    continue
                out[contracts[item["id"]]] = int(res, 16) if res not in ("0x", "") else 0
            if out:
                return out
    return {}


async def _custom_raw_balances(network: str, address: str, contracts: list) -> dict:
    kind = NETWORKS[network]["type"]
    if kind == "evm":
        return await _evm_contract_balances(network, address, contracts)
    if kind == "tron":
        res = await asyncio.gather(*(tron_trc20_balance(address, c) for c in contracts), return_exceptions=True)
        return {c: r for c, r in zip(contracts, res) if not isinstance(r, Exception)}
    if kind == "solana":
        held = await solana_token_accounts(address)
        if "error" in held:
            return {}
        by_mint = {}
        for acct in held["accounts"]:
            by_mint[acct["mint"]] = by_mint.get(acct["mint"], 0) + acct["amount"]
        return {c: by_mint.get(c, 0) for c in contracts}
    return {}


async def custom_token_balances(user_id: int, rows: list, quick: bool = False) -> dict:
    """{token_key: Decimal} for the user's added tokens (last known value if a lookup fails or is slow)."""
    wallets = {w["network"]: w["address"] for w in db.get_all_wallets(user_id) or []}
    by_net = {}
    for r in rows:
        if r["network"] in wallets:
            by_net.setdefault(r["network"], []).append(r)
    out, now = {}, time.time()

    async def one(net, items):
        addr = wallets[net]
        todo = []
        for r in items:
            hit = _CT_BALANCES.get((net, addr, r["contract"]))
            if hit and (quick or now - hit[0] < CT_BALANCE_TTL):
                out[r["token_key"]] = hit[1]
            else:
                todo.append(r)
        if not todo:
            return
        raw = await _custom_raw_balances(net, addr, [r["contract"] for r in todo])
        for r in todo:
            if r["contract"] in raw:
                amount = Decimal(raw[r["contract"]]) / Decimal(10 ** int(r["decimals"]))
                _CT_BALANCES[(net, addr, r["contract"])] = (time.time(), amount)
                out[r["token_key"]] = amount
            else:
                hit = _CT_BALANCES.get((net, addr, r["contract"]))
                if hit:
                    out[r["token_key"]] = hit[1]

    await within(asyncio.gather(*(one(n, i) for n, i in by_net.items()), return_exceptions=True),
                 3 if quick else 9, None)
    return out


def forget_custom_balances(address: str):
    for k in [k for k in _CT_BALANCES if k[1] == address]:
        _CT_BALANCES.pop(k, None)


def _builtin_token_rows(have: set) -> list:
    out = []
    for k, t in TOKENS.items():
        for net, meta in t.get("networks", {}).items():
            if net in have and meta.get("address") and not meta.get("native") and net in NETWORKS:
                out.append((k, net, meta["address"]))
    return out


def _token_item(network, symbol, name, contract, logo, price, change, rate, **extra) -> dict:
    info = _mini_net(network)
    return {**info, "network_symbol": _mini_asset(info["network_symbol"]), "symbol": _mini_asset(symbol),
            "name": name or symbol, "contract": contract or "", "logo": logo or "",
            "price": f"{price * rate:.10f}" if price is not None else None,
            "change_24h": round(float(change), 2) if change is not None else None, **extra}


async def app_tokens(user_id: int, query: dict = None) -> dict:
    """Token manager: the user's tokens and popular ones, or search results for a name or contract."""
    query = query or {}
    q = str(query.get("q") or "").strip()[:80]
    only = str(query.get("network") or "").upper()
    only = only if only in NETWORKS else ""
    code, sym, rate = await user_money(user_id)
    have = {w["network"] for w in db.get_all_wallets(user_id) or [] if w["network"] in NETWORKS}
    prefs = {(r["network"], r["token_key"]): r for r in db.list_user_tokens(user_id)}
    held = set()
    for w in db.get_all_wallets(user_id) or []:
        if w["network"] in NETWORKS:
            hold, _ = cached_holdings(w["network"], w["address"], refresh=False)
            held |= {(w["network"], _mini_asset(s)) for s, a, _v in hold or [] if a and a > 0}

    def builtin(k, net, contract):
        t = TOKENS[k]
        p = prefs.get((net, k))
        on = not p["hidden"] if p else (net, _mini_asset(t["symbol"])) in held
        change = PriceFetcher.change_24h(t["symbol"])
        price = PriceFetcher.last_prices([t["symbol"]]).get(t["symbol"]) if COINGECKO_IDS.get(t["symbol"]) else None
        return _token_item(net, t["symbol"], t["name"], contract, f"/logo/{_mini_asset(t['symbol'])}.png",
                           price if price else None, change, rate, key=k, on=on, builtin=True, custom=False,
                           held=(net, _mini_asset(t["symbol"])) in held, verified=True)

    customs = [r for r in prefs.values() if r["token_key"].startswith("c:") and r["network"] in have]
    dex = {}
    for net in {r["network"] for r in customs}:
        dex.update({(net, c): v for c, v in (await dex_tokens(net, [r["contract"] for r in customs
                                                                    if r["network"] == net])).items()})

    def custom(r):
        d = dex.get((r["network"], r["contract"]), {})
        return _token_item(r["network"], r["symbol"], r["name"], r["contract"],
                           r["logo"] or d.get("logo") or token_logo_fallback(r["network"], r["contract"]),
                           d.get("price"), d.get("change"), rate, key=r["token_key"], on=not r["hidden"],
                           builtin=False, custom=True, held=False, verified=False, decimals=r["decimals"])

    base = {"currency": code, "symbol": sym, "limit": CUSTOM_TOKEN_LIMIT,
            "networks": [{**_mini_net(n), "network_symbol": _mini_asset(NETWORKS[n]["symbol"])}
                         for n in CUSTOM_TOKEN_CHAINS if n in have]}
    rows = _builtin_token_rows(have)
    if not q:
        mine = [custom(r) for r in customs if not only or r["network"] == only]
        popular = [builtin(k, n, c) for k, n, c in rows if not only or n == only]
        popular.sort(key=lambda x: (not x["on"], not x["held"]))
        return {**base, "mode": "list", "mine": mine, "popular": popular}

    nets = [n for n in contract_address_networks(q) if n in have]
    nets = [n for n in nets if n == only] or nets
    if nets:
        found = []
        for k, n, c in rows:
            if n in nets and _same_contract(n, c, q):
                found.append(builtin(k, n, c))
        for r in customs:
            if r["network"] in nets and _same_contract(r["network"], r["contract"], q):
                found.append(custom(r))
        known = {x["network"] for x in found}
        todo = [n for n in nets if n not in known]
        metas = await asyncio.gather(*(token_meta(n, q) for n in todo), return_exceptions=True)
        dexs = await asyncio.gather(*(dex_tokens(n, [q]) for n in todo), return_exceptions=True)
        errors = 0
        for n, m, d in zip(todo, metas, dexs):
            if isinstance(m, Exception):
                errors += 1
                continue
            if not m:
                continue
            d = (d if isinstance(d, dict) else {}).get(q, {})
            symbol = _clean_symbol(m.get("symbol") or d.get("symbol")) or "TOKEN"
            found.append(_token_item(n, symbol, _clean_name(m.get("name") or d.get("name")) or symbol, q,
                                     m.get("logo") or d.get("logo") or token_logo_fallback(n, q),
                                     d.get("price"), d.get("change"), rate, key="", on=False, builtin=False,
                                     custom=True, held=False, verified=bool(m.get("verified")),
                                     decimals=m["decimals"], liquidity=round(d.get("liquidity") or 0)))
        note = ""
        if not found:
            note = ("Couldn't reach the network. Check the address and try again." if errors
                    else "No token found at this address on " + ", ".join(NETWORKS[n]["name"] for n in nets) + ".")
        return {**base, "mode": "address", "results": found, "note": note}

    ql = q.lower()
    results = [builtin(k, n, c) for k, n, c in rows if (not only or n == only) and
               (ql in TOKENS[k]["symbol"].lower() or ql in TOKENS[k]["name"].lower())]
    results += [custom(r) for r in customs if (not only or r["network"] == only) and
                (ql in r["symbol"].lower() or ql in (r["name"] or "").lower())]
    taken = {(x["network"], x["contract"].lower()) for x in results}
    if len(ql) >= 2:
        for x in await dex_search(q):
            if x["network"] not in have or (only and x["network"] != only):
                continue
            if (x["network"], x["contract"].lower()) in taken:
                continue
            if lookup_token_by_address(x["network"], x["contract"]):
                continue
            taken.add((x["network"], x["contract"].lower()))
            results.append(_token_item(x["network"], _clean_symbol(x["symbol"]) or "TOKEN",
                                       _clean_name(x["name"]), x["contract"],
                                       x["logo"] or token_logo_fallback(x["network"], x["contract"]),
                                       x["price"], x["change"], rate, key="", on=False, builtin=False,
                                       custom=True, held=False, verified=False,
                                       liquidity=round(x["liquidity"])))
    return {**base, "mode": "search", "results": results[:30],
            "note": "" if results else f"No tokens match “{q}”. Try pasting the contract address."}


async def app_tokens_manage(user_id: int, body: dict) -> dict:
    """add / show / hide / remove a token on the user's dashboard."""
    action = str(body.get("action") or "")
    network = str(body.get("network") or "").upper()
    if network not in NETWORKS or not db.get_wallet(user_id, network):
        return {"error": "Pick a network you have a wallet on."}
    key = str(body.get("key") or "")
    contract = str(body.get("contract") or "").strip()
    if action == "add" and contract and not key:
        if network not in CUSTOM_TOKEN_CHAINS:
            return {"error": f"Custom tokens aren't supported on {NETWORKS[network]['name']} yet."}
        if network not in contract_address_networks(contract):
            return {"error": "That isn't a valid contract address for " + NETWORKS[network]["name"] + "."}
        if NETWORKS[network]["type"] == "evm":
            contract = Web3.to_checksum_address(contract)
        known = lookup_token_by_address(network, contract)
        if known:
            key = known["symbol"]
        else:
            key = custom_key(network, contract)
            if not db.get_user_token(user_id, network, key):
                if db.count_custom_tokens(user_id) >= CUSTOM_TOKEN_LIMIT:
                    return {"error": f"You can add up to {CUSTOM_TOKEN_LIMIT} tokens."}
                try:
                    meta = await token_meta(network, contract)
                except Exception as e:
                    logger.warning(f"Token lookup failed on {network} {contract}: {e}")
                    return {"error": f"Couldn't reach {NETWORKS[network]['name']}. Try again."}
                if not meta:
                    return {"error": f"No token found at this address on {NETWORKS[network]['name']}."}
                d = (await dex_tokens(network, [contract])).get(contract, {})
                symbol = _clean_symbol(meta.get("symbol") or d.get("symbol")) or "TOKEN"
                logo = meta.get("logo") or d.get("logo") or ""
                db.save_user_token(user_id, network, key, contract=contract, symbol=symbol,
                                   name=_clean_name(meta.get("name") or d.get("name")) or symbol,
                                   decimals=int(meta["decimals"]),
                                   logo=logo if logo.startswith("https://") else "")
                custom_token(key)
                return {"ok": True, "key": key}
    if key in TOKENS:
        meta = TOKENS[key].get("networks", {}).get(network) or {}
        if not meta.get("address") or meta.get("native"):
            return {"error": "That token isn't available on this network."}
        if action in ("add", "show"):
            db.save_user_token(user_id, network, key, hidden=0)
        elif action in ("hide", "remove"):
            db.save_user_token(user_id, network, key, hidden=1)
        else:
            return {"error": "Unknown action."}
        return {"ok": True, "key": key}
    if not key.startswith("c:") or not db.get_user_token(user_id, network, key):
        return {"error": "Unknown token."}
    if action in ("add", "show"):
        db.save_user_token(user_id, network, key, hidden=0)
    elif action == "hide":
        db.save_user_token(user_id, network, key, hidden=1)
    elif action == "remove":
        db.delete_user_token(user_id, network, key)
    else:
        return {"error": "Unknown action."}
    return {"ok": True, "key": key}


class MiniAppAPI:
    """Read-only data for the Mini App, always scoped to the signed-in Telegram user."""

    VEX_ID = VEX_WALLET_ID

    @staticmethod
    def allowed(user_id: int) -> bool:
        return is_authorized(user_id)

    @staticmethod
    def owner(user_id: int) -> bool:
        return is_admin(user_id) and bool(vex_wallets())

    @staticmethod
    def bot_username() -> str:
        bot = MINI_APP.get("bot")
        return getattr(bot, "username", "") or "" if bot is not None else ""

    @staticmethod
    async def balances(user_id: int, fresh: bool = False, wait: bool = False) -> dict:
        """Opens instantly from cached balances (`stale` set while a refresh runs in the background);
        `wait` waits for that refresh, `fresh` forces a live lookup."""
        try:
            await ensure_user_wallets(MINI_APP.get("bot"), user_id)
        except Exception as e:
            logger.error(f"Automatic wallet creation failed for {user_id}: {e}")
        wallets = [w for w in (db.get_all_wallets(user_id) or []) if w.get("network") in NETWORKS]
        quick = not fresh and not wait
        stale_any = False

        async def one(w):
            nonlocal stale_any
            if quick:
                held, stale = cached_holdings(w["network"], w["address"])
                if held is not None:
                    stale_any = stale_any or stale
                    return held
            return await wallet_holdings(w["network"], w["address"], fresh)

        results = await asyncio.gather(*(one(w) for w in wallets), return_exceptions=True)
        rows = []
        for w, res in zip(wallets, results):
            if isinstance(res, Exception):
                continue
            for sym, amount, value in res:
                if amount and amount > 0:
                    rows.append((w["network"], sym, Decimal(str(amount)), value))
        prefs = [p for p in db.list_user_tokens(user_id) if p["network"] in NETWORKS]
        customs = [p for p in prefs if p["token_key"].startswith("c:") and not p["hidden"]]
        hidden = {(p["network"], _mini_asset((TOKENS.get(p["token_key"]) or p)["symbol"]))
                  for p in prefs if p["hidden"]}
        custom_sol = {p["symbol"].lower() for p in customs if p["network"] == "SOLANA"}
        rows = [r for r in rows if r[1] == NETWORKS[r[0]]["symbol"] or (
            (r[0], _mini_asset(r[1])) not in hidden and not (r[0] == "SOLANA" and r[3] is not None
                                                             and r[1].lower() in custom_sol))]
        held = {(net, _mini_asset(sym)) for net, sym, _, _ in rows}
        loaded = {w["network"] for w, res in zip(wallets, results) if not isinstance(res, Exception)}
        for net in MINI_PINNED_NETWORKS:
            sym = NETWORKS.get(net, {}).get("symbol")
            if sym and net in loaded and (net, _mini_asset(sym)) not in held:
                rows.append((net, sym, Decimal(0), None))
        for p in prefs:
            t = TOKENS.get(p["token_key"])
            if t and not p["hidden"] and p["network"] in loaded and (p["network"], _mini_asset(t["symbol"])) not in held:
                rows.append((p["network"], t["symbol"], Decimal(0), None))
                held.add((p["network"], _mini_asset(t["symbol"])))
        custom_amounts = await custom_token_balances(user_id, customs, quick) if customs else {}
        if customs and len(custom_amounts) < len([p for p in customs if p["network"] in loaded]):
            stale_any = True
        need = sorted({sym for _, sym, _, value in rows if value is None})
        code = db.get_currency(user_id)
        symbol = CURRENCIES[code]
        budget = 1.5 if quick else 6
        prices, rate = await asyncio.gather(
            within(PriceFetcher.get_prices(need), budget, lambda: PriceFetcher.last_prices(need)) if need
            else asyncio.sleep(0, {}),
            within(fx_rate(code), budget, lambda: last_fx_rate(code)),
        )
        holdings, total = [], Decimal(0)
        for net, sym, amount, value in rows:
            if value is not None:
                value = Decimal(str(value))
                unit = value / amount if amount else Decimal(0)
            else:
                unit = Decimal(str(prices.get(sym, 0) or 0))
                value = amount * unit
            value *= rate
            unit *= rate
            total += value
            info = _mini_net(net)
            change = PriceFetcher.change_24h(sym)
            holdings.append({"symbol": _mini_asset(sym), **info, "amount": dec_str(amount),
                             "value": f"{value:.2f}", "price": f"{unit:.8f}",
                             "change_24h": round(change, 2) if change is not None else None,
                             "native": _mini_asset(sym) == _mini_asset(info["network_symbol"])})
        dex = {}
        for net in {p["network"] for p in customs}:
            got = await within(dex_tokens(net, [p["contract"] for p in customs if p["network"] == net]),
                               budget, {})
            dex.update({(net, c): v for c, v in got.items()})
        for p in customs:
            amount = custom_amounts.get(p["token_key"])
            if amount is None:
                continue
            d = dex.get((p["network"], p["contract"]), {})
            unit = Decimal(str(d["price"])) * rate if d.get("price") is not None else Decimal(0)
            value = amount * unit
            total += value
            holdings.append({"symbol": p["symbol"], **_mini_net(p["network"]), "amount": dec_str(amount),
                             "value": f"{value:.2f}", "price": f"{unit:.10f}",
                             "change_24h": round(float(d["change"]), 2) if d.get("change") is not None else None,
                             "native": False, "custom": True, "key": p["token_key"], "contract": p["contract"],
                             "name": p["name"], "priced": d.get("price") is not None,
                             "logo": p["logo"] or d.get("logo") or token_logo_fallback(p["network"], p["contract"])})
        holdings.sort(key=lambda h: Decimal(h["value"]), reverse=True)
        data = {"total": f"{total:.2f}", "currency": code, "symbol": symbol, "wallets": len(wallets),
                "holdings": holdings, "updated": ist_clock(), "stale": stale_any}
        return data

    @staticmethod
    async def deposit(user_id: int) -> dict:
        out = []
        order = list(NETWORKS)
        for w in db.get_all_wallets(user_id) or []:
            net = w.get("network")
            info = NETWORKS.get(net)
            if not info:
                continue
            assets = [info["symbol"]] + [TOKENS[k]["symbol"] for k in contract_tokens(net) if k in TOKENS]
            qr = _MINI_QR_CACHE.get(w["address"])
            if qr is None:
                buf = await asyncio.to_thread(generate_qr_code, w["address"], 8, False)
                qr = "data:image/png;base64," + base64.b64encode(buf.getvalue()).decode() if buf else ""
                _MINI_QR_CACHE[w["address"]] = qr
            out.append({"network": net, "network_name": info["name"], "symbol": info["symbol"],
                        "address": w["address"], "assets": list(dict.fromkeys(assets)), "qr": qr,
                        "note": "No memo or comment needed for this address" if net == "TON" else ""})
        out.sort(key=lambda d: order.index(d["network"]))
        return {"wallets": out}

    @staticmethod
    async def history(user_id: int) -> dict:
        return await asyncio.to_thread(_mini_history, user_id)

    @staticmethod
    async def chart(user_id: int, query: dict) -> dict:
        rng = query.get("range") if query.get("range") in CHART_RANGES else "1d"
        code, symbol, rate = await user_money(user_id)
        pts = await market_chart(query.get("symbol", ""), rng, query.get("id"))
        r = float(rate or 1)
        out = [[t, round(v * r, 10)] for t, v in pts]
        vals = [v for _, v in out]
        return {"range": rng, "currency": code, "symbol": symbol, "points": out,
                "high": max(vals) if vals else None, "low": min(vals) if vals else None,
                "change": round((vals[-1] / vals[0] - 1) * 100, 2) if len(vals) > 1 and vals[0] else None}

    @staticmethod
    async def market(user_id: int, query: dict) -> dict:
        code, symbol, rate = await user_money(user_id)
        r = float(rate or 1)
        money = ("price", "market_cap", "volume", "high_24h", "low_24h", "ath")
        coins = [{**c, **{k: c[k] * r for k in money if c.get(k) is not None}, "spark": [v * r for v in c["spark"]]}
                 for c in await market_list()]
        buy = sorted({s for coins_ in BUY_ASSETS.values() for s in coins_}) if any(
            _buy_enabled(p["id"]) for p in BUY_PROVIDERS) else []
        held = sorted(set(COINGECKO_IDS.values()))
        return {"currency": code, "symbol": symbol, "coins": coins, "buy": buy, "wallet": held}

    @staticmethod
    async def tokens(user_id: int, query: dict) -> dict:
        return await app_tokens(user_id, query)

    @staticmethod
    async def tokens_manage(user_id: int, body: dict) -> dict:
        return await app_tokens_manage(user_id, body)

    @staticmethod
    async def settings(user_id: int, body: dict) -> dict:
        if body.get("currency") in CURRENCIES:
            db.set_currency(user_id, body["currency"])
        if isinstance(body.get("alerts"), bool):
            db.set_user_notification_setting(user_id, body["alerts"])
        return await app_me(user_id)



# ---------------------------------------------------------------- Mini App: PIN, phrase backup, send, swap
PIN_MAX_TRIES = 5
PIN_LOCK_SECONDS = 15 * 60
_APP_LOCKS = {}


def _pin_hash(pin: str, salt: bytes) -> str:
    return hashlib.scrypt(pin.encode(), salt=salt, n=2 ** 14, r=8, p=1, dklen=32).hex()


def _valid_pin(pin) -> bool:
    return isinstance(pin, str) and re.fullmatch(r"\d{6}", pin) is not None


def _norm_phrase(text) -> str:
    return " ".join(str(text or "").lower().split())


def pin_status(user_id: int) -> dict:
    row = db.get_pin(user_id)
    return {
        "has_pin": bool(row),
        "backup_verified": bool(row and row["backup_verified"]),
        "has_phrase": bool(db.get_phrase(user_id)),
        "locked_for": max(0, int(row["locked_until"] - time.time())) if row else 0,
        "bio": db.bio_ids(user_id) if row else [],
    }


_BIO_CHALLENGES: dict = {}


def _b64u(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode()


def _unb64u(text) -> bytes:
    text = str(text or "")
    return base64.urlsafe_b64decode(text + "=" * (-len(text) % 4))


def _take_challenge(user_id: int, purpose: str, client_data: bytes, ctype: str, origin: str) -> dict:
    """Parsed clientDataJSON if it answers this user's latest `purpose` challenge from `origin`; else None."""
    entry = _BIO_CHALLENGES.pop(user_id, None)
    try:
        cd = json.loads(client_data)
    except Exception:
        return None
    if not entry or entry[1] != purpose or entry[2] < time.time() or not origin:
        return None
    if cd.get("type") != ctype or cd.get("origin") != origin:
        return None
    if not secrets.compare_digest(_unb64u(cd.get("challenge")), entry[0]):
        return None
    return cd


def _webauthn_verify(public_key: bytes, alg: int, signature: bytes, message: bytes) -> bool:
    from Crypto.Hash import SHA256
    from Crypto.PublicKey import ECC, RSA
    from Crypto.Signature import DSS, eddsa, pkcs1_15
    try:
        if alg == -7:
            DSS.new(ECC.import_key(public_key), "fips-186-3", encoding="der").verify(SHA256.new(message), signature)
        elif alg == -257:
            pkcs1_15.new(RSA.import_key(public_key)).verify(SHA256.new(message), signature)
        elif alg == -8:
            eddsa.new(ECC.import_key(public_key), "rfc8032").verify(message, signature)
        else:
            return False
        return True
    except (ValueError, TypeError):
        return False


def _bio_check(user_id: int, bio: dict, origin: str) -> bool:
    cred = db.get_bio(user_id, str(bio.get("id") or "")[:200])
    if not cred or cred["kind"] != bio.get("kind"):
        return False
    try:
        if cred["kind"] == "tg":
            token = str(bio.get("token") or "")
            return bool(token) and secrets.compare_digest(hashlib.sha256(token.encode()).hexdigest(), cred["secret"])
        client_data, auth_data = _unb64u(bio.get("client_data")), _unb64u(bio.get("auth_data"))
        if not _take_challenge(user_id, "pay", client_data, "webauthn.get", origin) or len(auth_data) < 37:
            return False
        if auth_data[:32] != hashlib.sha256(urlparse(origin).hostname.encode()).digest() or (auth_data[32] & 5) != 5:
            return False
        if not _webauthn_verify(_unb64u(cred["secret"]), cred["alg"], _unb64u(bio.get("signature")),
                                auth_data + hashlib.sha256(client_data).digest()):
            return False
        count = int.from_bytes(auth_data[33:37], "big")
        if count and count <= cred["sign_count"]:
            return False
        if count:
            db.bio_sign_count(user_id, bio["id"], count)
        return True
    except Exception as e:
        logger.warning(f"Biometric check for {user_id} failed: {e}")
        return False


async def check_auth(user_id: int, body: dict) -> str:
    """Like check_pin, but also accepts a biometric/passkey proof in body["bio"]."""
    bio = body.get("bio")
    if not isinstance(bio, dict):
        return await check_pin(user_id, body.get("pin"))
    row = db.get_pin(user_id)
    if not row:
        return "Set a PIN first."
    if row["locked_until"] > time.time():
        return f"Too many wrong tries. Try again in {int((row['locked_until'] - time.time()) // 60) + 1} min."
    if _bio_check(user_id, bio, body.get("_origin", "")):
        return None
    return "Biometric check failed. Enter your PIN."


def _pin_failure(user_id: int, row: dict) -> str:
    failed = row["failed"] + 1
    if failed >= PIN_MAX_TRIES:
        db.pin_failed(user_id, 0, time.time() + PIN_LOCK_SECONDS)
        return "Too many wrong tries. Locked for 15 minutes."
    db.pin_failed(user_id, failed, 0)
    left = PIN_MAX_TRIES - failed
    return f"Wrong PIN. {left} {'try' if left == 1 else 'tries'} left."


async def check_pin(user_id: int, pin) -> str:
    """None when `pin` is right; otherwise the error to show (wrong tries lock the PIN)."""
    user_id = vex_owner_id(user_id)
    row = db.get_pin(user_id)
    if not row:
        return "Set a PIN first."
    now = time.time()
    if row["locked_until"] > now:
        return f"Too many wrong tries. Try again in {int((row['locked_until'] - now) // 60) + 1} min."
    if not _valid_pin(pin):
        return _pin_failure(user_id, row)
    digest = await asyncio.to_thread(_pin_hash, pin, bytes.fromhex(row["salt"]))
    if not secrets.compare_digest(digest, row["hash"]):
        return _pin_failure(user_id, row)
    if row["failed"]:
        db.pin_failed(user_id, 0, 0)
    return None


async def store_pin(user_id: int, pin: str):
    salt = os.urandom(16)
    db.set_pin(user_id, await asyncio.to_thread(_pin_hash, pin, salt), salt.hex())


def app_button_markup(label: str = "Open Vex App", path: str = ""):
    if MINI_APP_URL.startswith("https://"):
        url = MINI_APP_URL.rstrip("/") + path if path else MINI_APP_URL
        return InlineKeyboardMarkup([[InlineKeyboardButton(label, web_app=WebAppInfo(url=url))]])
    return None


PHRASE_MOVED_NOTE = (
    "\U0001F510 <b>Recovery phrase moved</b>\n\n"
    "Your phrase is now kept in the Vex app behind your PIN. Open the app, then Settings \u2192 Backup."
)


async def send_phrase_app_notice(bot, user_id: int, reason: str = "show"):
    """For PIN users: point to the app instead of sending the phrase in chat."""
    lead = {
        "new": "Your wallets now come from a new recovery phrase.\n\n",
        "migrate": "Your wallets moved to new addresses made from a recovery phrase. "
                   "Don't send funds to your old addresses any more.\n\n",
        "import": "Your wallets were restored from your phrase.\n\n",
    }.get(reason, "")
    try:
        return await bot.send_message(
            user_id,
            f"\U0001F510 <b>{PHRASE_TITLES.get(reason, 'Your Recovery Phrase')}</b>\n\n{lead}"
            "For your safety the phrase is never sent in chat. Open the Vex app \u2192 Settings \u2192 Backup "
            + ("and enter your PIN to see it." if db.get_pin(user_id) else
               "and set a 6-digit PIN to see it. Write the 12 words down on paper and keep them offline."),
            parse_mode="HTML", reply_markup=app_button_markup("View in Vex App", "/settings/backup")
        )
    except Exception as e:
        logger.warning(f"Phrase notice to {user_id} failed: {e}")
        return None


async def retire_phrase_messages(bot, user_id: int):
    """After a PIN is set, take the phrase out of the chat: unpin, then delete (or blank) it."""
    if bot is None:
        return

    async def scrub(message_id):
        try:
            await bot.unpin_chat_message(chat_id=user_id, message_id=message_id)
        except Exception:
            pass
        try:
            await bot.delete_message(user_id, message_id)
        except Exception:
            try:
                await bot.edit_message_text(PHRASE_MOVED_NOTE, chat_id=user_id, message_id=message_id,
                                            parse_mode="HTML")
            except Exception as e:
                logger.info(f"Could not remove phrase message {message_id} for {user_id}: {e}")

    for message_id in db.pop_phrase_messages(user_id):
        await scrub(message_id)
    phrase = db.get_phrase(user_id)
    for _ in range(5):
        try:
            pinned = (await bot.get_chat(user_id)).pinned_message
        except Exception:
            break
        if not pinned or not phrase or phrase not in _norm_phrase(pinned.text or pinned.caption or ""):
            break
        await scrub(pinned.message_id)


async def retire_all_phrase_messages(bot):
    """Remove recovery phrases the bot sent or pinned in chat before phrases moved into the app."""
    conn = sqlite3.connect(db.db_path)
    try:
        conn.execute("CREATE TABLE IF NOT EXISTS phrase_scrubbed (user_id INTEGER PRIMARY KEY)")
        done = {r[0] for r in conn.execute("SELECT user_id FROM phrase_scrubbed")}
        listed = {r[0] for r in conn.execute("SELECT DISTINCT user_id FROM phrase_messages")}
    finally:
        conn.close()
    users = listed | (db.phrase_user_ids() - done)
    for user_id in users:
        if user_id <= 0:
            continue
        try:
            await retire_phrase_messages(bot, user_id)
        except Exception as e:
            logger.info(f"Phrase cleanup for {user_id} failed: {e}")
        conn = sqlite3.connect(db.db_path)
        try:
            conn.execute("INSERT OR IGNORE INTO phrase_scrubbed (user_id) VALUES (?)", (user_id,))
            conn.commit()
        finally:
            conn.close()
        await asyncio.sleep(0.2)
    if users:
        logger.info(f"Phrase cleanup checked {len(users)} chats")


async def _holds_funds(user_id: int):
    """True/False whether any of the user's wallets holds a balance; None if a lookup failed."""
    wallets = [w for w in (db.get_all_wallets(user_id) or []) if w.get("network") in NETWORKS]
    results = await asyncio.gather(*(wallet_holdings(w["network"], w["address"], True) for w in wallets),
                                   return_exceptions=True)
    if any(isinstance(r, Exception) for r in results):
        return None
    return any(amount and amount > 0 for r in results for _, amount, _ in r)


async def link_web_account(old_id: int, telegram_id: int):
    """Connect an email account to a Telegram account. The Telegram account's wallets win unless
    only the email account holds funds; connecting is blocked when both do. Returns an error or None."""
    if not is_authorized(telegram_id):
        return "That Telegram account isn't allowed to use the bot."
    if not db.get_all_wallets(telegram_id):
        db.move_user(old_id, telegram_id)
        return None
    if not db.get_all_wallets(old_id):
        db.drop_user_wallets(old_id)
        db.move_user(old_id, telegram_id)
        return None
    tg_funds, mine = await asyncio.gather(_holds_funds(telegram_id), _holds_funds(old_id))
    if tg_funds is None or mine is None:
        return "Couldn't check your balances right now. Try again in a minute."
    if tg_funds and mine:
        return ("Both accounts hold funds. Move the funds out of this email account first, "
                "then connect Telegram.")
    if mine:
        db.drop_user_wallets(telegram_id)
    else:
        db.drop_user_wallets(old_id)
    db.move_user(old_id, telegram_id)
    return None


def _plain(text: str) -> str:
    text = re.sub(r"<br\s*/?>", "\n", text or "")
    return html.unescape(re.sub(r"<[^>]+>", "", text))


def _email_clean(line: str) -> str:
    """Plain email text: fancy-font letters back to ASCII, leading emoji/icons dropped."""
    line = re.sub(r"[\U0001F000-\U0001FAFF\u2600-\u27BF\uFE0F\u200d]", "", unicodedata.normalize("NFKC", line or ""))
    return re.sub(r"\s{2,}", " ", re.sub(r"^[^\w+\-−$≈]+", "", line)).strip()


def _email_parts(text: str) -> dict:
    """Split a Telegram notice into title, headline amount, label/value rows and notes."""
    lines = [_email_clean(l) for l in _plain(text).split("\n")]
    lines = [l for l in lines if l]
    title = lines[0] if lines else "Vex"
    amount, rows, notes = "", [], []
    for line in lines[1:]:
        m = re.match(r"^([A-Za-z][A-Za-z .]{0,18}):\s*(.+)$", line)
        if m:
            rows.append((m.group(1).strip(), m.group(2).strip()))
        elif not amount and re.match(r"^[+\-−≈]?\s?[\d.,]+", line):
            net = re.match(r"^(.*?)\s*\[(.+)\]$", line)
            amount = net.group(1) if net else line
            if net:
                rows.insert(0, ("Network", net.group(2)))
        elif "Sent from the Vex app" not in line:
            notes.append(line)
    low = title.lower()
    if "fail" in low or "reject" in low:
        tone, status = "bad", "Failed"
    elif any(w in low for w in ("confirmed", "received", "completed", "delivered")):
        tone, status = "ok", "Completed" if "received" not in low else "Received"
    elif any(w in low for w in ("sent", "submitted", "processing")):
        tone, status = "wait", "Processing"
    else:
        tone, status = "info", ""
    usd = ""
    if " ≈ " in amount:
        amount, usd = (x.strip() for x in amount.split(" ≈ ", 1))
        usd = "≈ " + usd
    sym = re.search(r"\b([A-Z][A-Z0-9]{1,9})\b", amount)
    return {"title": title, "amount": amount, "usd": usd, "rows": rows, "notes": notes, "tone": tone, "status": status,
            "symbol": sym.group(1) if sym else ""}


async def email_notify(user_id: int, subject: str, text: str, url: str = "", button: str = "View on Explorer"):
    """Alert for website-only accounts (no Telegram chat): send it by email."""
    auth = MINI_APP.get("auth")
    email = auth.email_for_user(user_id) if auth else None
    if not email:
        return False
    parts = _email_parts(text)
    subject = _email_clean(subject) or parts["title"]
    if parts["amount"] and parts["amount"] not in subject and len(subject) < 40:
        subject = f"{subject}: {parts['amount']}"
    buttons = []
    if url:
        buttons.append(("Track swap" if "sideshift.ai/orders" in url else button, url, True))
    if MINI_APP_URL:
        buttons.append(("Open Vex", MINI_APP_URL, not url))
    body = auth.tx_email(parts["title"], parts["amount"], parts["symbol"], parts["rows"], parts["notes"],
                         parts["tone"], parts["status"], buttons, preheader=subject, sub=parts["usd"])
    plain = "\n".join([parts["title"], parts["amount"]] + [f"{k}: {v}" for k, v in parts["rows"]] + parts["notes"]
                      + ([url] if url else []))
    return await auth.send_email(email, subject, body, plain)


async def _app_notify(user_id: int, text: str, url: str = "", markup=None):
    if user_id == VEX_WALLET_ID:
        user_id, text = ALLOWED_USER_ID, f"<b>{VEX_WALLET_NAME}</b>\n{text}"
    if user_id < 0:
        await email_notify(user_id, _plain(text).strip().split("\n")[0].strip() or "Vex", text, url)
        return None
    bot = MINI_APP.get("bot")
    if bot is None:
        return None
    if markup is None and url:
        markup = InlineKeyboardMarkup([[ikb("View on Explorer", ui_name="explorer", url=url)]])
    try:
        return await bot.send_message(user_id, text, parse_mode="HTML", reply_markup=markup,
                                      disable_web_page_preview=True)
    except Exception as e:
        logger.info(f"App notice to {user_id} failed: {e}")
        return None


_APP_WATCHERS = set()


def _app_buttons(url: str = "", url_label: str = "View on Explorer", network: str = None):
    rows = []
    if url:
        rows.append([ikb(url_label, ui_name="explorer", url=url)])
    row = []
    if network:
        row.append(ikb("Balance", ui_name="chart", callback_data=f"balance_{network}"))
    if MINI_APP_URL.startswith("https://"):
        row.append(InlineKeyboardButton("Open Vex App", web_app=WebAppInfo(url=MINI_APP_URL)))
    if row:
        rows.append(row)
    return InlineKeyboardMarkup(rows) if rows else None


def app_send_notice(review: dict, tx: str, status: str = "submitted") -> str:
    """Chat receipt for a send made in the Mini App."""
    sym = review["symbol"]
    head = {
        "submitted": h_html("withdraw", "Withdrawal Sent"),
        "confirmed": h_html("success", "Withdrawal Confirmed"),
        "failed": h_html("error", "Withdrawal Failed"),
    }[status]
    value = f"  <i>≈ ${esc(review['value_usd'])}</i>" if review.get("value_usd") else ""
    lines = [
        head, "",
        f"{tok(sym)} <b>−{esc(review['amount'])} {esc(sym)}</b>{value}",
        f"{net_icon(review['network'])} <b>Network:</b> {esc(review['network_name'])}",
        f"{ui('address')} <b>To:</b> <code>{esc(review['address'])}</code>",
    ]
    if review.get("memo"):
        lines.append(f"{ui('note')} <b>Memo:</b> <code>{esc(review['memo'])}</code>")
    if review.get("fee"):
        fee_usd = f" (≈ ${esc(review['fee_usd'])})" if review.get("fee_usd") else ""
        lines.append(f"{ui('coin')} <b>Fee:</b> ≈ {esc(review['fee'])} {esc(review['fee_symbol'])}{fee_usd}")
    if tx:
        lines.append(f"{ui('link')} <b>Tx:</b> <code>{esc(tx)}</code>")
    lines.append("")
    lines.append({
        "submitted": f"{ui('time')} <i>Waiting for network confirmation…</i>",
        "confirmed": f"{ui('check')} <i>Confirmed on-chain · {esc(ist_clock())}</i>",
        "failed": f"{ui('warning')} <i>The network rejected this transaction · {esc(ist_clock())}</i>",
    }[status])
    lines.append(f"{ui('gem')} <i>Sent from the Vex app</i>")
    return "\n".join(lines)


async def _watch_app_send(msg, review: dict, tx: str, markup):
    """Edit the receipt to Confirmed / Failed once an EVM transaction lands."""
    network = review["network"]
    tx_hex = tx if tx.startswith("0x") else "0x" + tx
    for _ in range(45):
        await asyncio.sleep(2)
        try:
            w3 = await asyncio.to_thread(get_web3_with_retry, network)
            receipt = await asyncio.to_thread(w3.eth.get_transaction_receipt, tx_hex)
        except Exception:
            continue
        if receipt:
            status = "confirmed" if receipt.get("status") == 1 else "failed"
            try:
                await msg.edit_text(app_send_notice(review, tx, status), parse_mode="HTML",
                                    reply_markup=markup, disable_web_page_preview=True)
            except Exception as e:
                logger.info(f"App receipt edit failed: {e}")
            return


def app_swap_notice(amount: str, src, dst, dest: str, provider: str, swap_id: str) -> str:
    """Chat receipt for a swap started in the Mini App."""
    a, b = _mini_asset(src[0]), _mini_asset(dst[0])
    lines = [
        h_html("convert", "Swap Submitted"), "",
        f"{tok(a)} <b>{esc(amount)} {esc(a)}</b>  →  {tok(b)} <b>{esc(b)}</b>",
        f"{ui('withdraw')} <b>From:</b> {esc(swap_network_name(src[1]))}",
        f"{ui('deposit')} <b>To:</b> {esc(swap_network_name(dst[1]))}",
    ]
    if dest:
        lines.append(f"{ui('address')} <b>Receive at:</b> <code>{esc(dest)}</code>")
    lines.append(f"{ui('explorer')} <b>Via:</b> {esc(SWAP_PROVIDERS.get(provider, provider))}")
    if swap_id:
        lines.append(f"{ui('note')} <b>Order:</b> <code>{esc(swap_id)}</code>")
    lines += ["", f"{ui('time')} <i>Processing · usually a few minutes · {esc(ist_clock())}</i>",
              f"{ui('gem')} <i>Sent from the Vex app</i>"]
    return "\n".join(lines)


VEX_USER_RE = re.compile(r"^@?([A-Za-z][A-Za-z0-9_]{2,19})$")


def short5(address) -> str:
    a = str(address or "")
    return a if len(a) <= 12 else f"{a[:5]}\u2026{a[-5:]}"


def resolve_vex_recipient(user_id: int, network: str, text):
    """(address, username, error) for a Vex @username typed as the recipient; (None, None, None) if it isn't one."""
    m = VEX_USER_RE.match(str(text or "").strip())
    if not m or network not in NETWORKS:
        return None, None, None
    name = m.group(1).lower()
    target = db.user_by_username(name)
    if target is None or target == VEX_WALLET_ID:
        return None, name, f"No Vex user is called @{name}."
    if target == user_id:
        return None, name, "That's your own username."
    wallet = db.get_wallet(target, network)
    if not wallet:
        return None, name, f"@{name} doesn't have a {NETWORKS[network]['name']} wallet yet."
    return wallet["address"], name, None


# ---------- Buy crypto through outside providers; the crypto lands on the user's own Vex address
BUY_ASSETS = {  # network -> coins offered
    "ETH": ("ETH", "USDT", "USDC"), "BSC": ("BNB", "USDT", "USDC"), "POLYGON": ("POL", "USDT", "USDC"),
    "SOLANA": ("SOL", "USDT", "USDC"), "TRON": ("TRX", "USDT"), "BTC": ("BTC",), "LTC": ("LTC",), "TON": ("GRAM",),
}
_ONRAMP_NET = {"ETH": "erc20", "BSC": "bep20", "POLYGON": "matic20", "SOLANA": "spl", "TRON": "trc20", "BTC": "btc", "LTC": "ltc"}
_RAMP_CHAIN = {"ETH": "ETH", "BSC": "BSC", "POLYGON": "MATIC", "SOLANA": "SOLANA", "TRON": "TRON", "BTC": "BTC", "LTC": "LTC", "TON": "TON"}
_TRANSAK_NET = {"ETH": "ethereum", "BSC": "bsc", "POLYGON": "polygon", "SOLANA": "solana", "TRON": "tron",
                "BTC": "mainnet", "LTC": "mainnet", "TON": "ton"}
BUY_PROVIDERS = (
    {"id": "onramp", "name": "Onramp.money", "methods": "UPI · IMPS · bank transfer", "fiat": "INR", "upi": True,
     "logo": "https://onramp.money/favicon.ico"},
    {"id": "transak", "name": "Transak", "methods": "UPI · card · bank transfer", "fiat": "INR, USD, EUR and more", "upi": True,
     "logo": "https://transak.com/favicon.ico"},
    {"id": "ramp", "name": "Ramp Network", "methods": "Card · Apple Pay · Google Pay · bank", "fiat": "USD, EUR, GBP and more",
     "upi": False, "logo": "https://ramp.network/favicon.ico"},
    {"id": "moonpay", "name": "MoonPay", "methods": "Card · Apple Pay · Google Pay", "fiat": "USD", "upi": False,
     "logo": "https://www.moonpay.com/favicon.ico"},
    {"id": "alchemy", "name": "Alchemy Pay", "methods": "Card · Apple Pay · Google Pay · bank", "fiat": "INR, USD and more",
     "upi": False, "logo": "https://alchemypay.org/favicon.ico"},
)
_MOONPAY_CODE = {("ETH", "ETH"): "eth", ("ETH", "USDT"): "usdt", ("ETH", "USDC"): "usdc", ("BSC", "BNB"): "bnb_bsc",
                 ("BSC", "USDT"): "usdt_bsc", ("POLYGON", "POL"): "pol_polygon", ("POLYGON", "USDT"): "usdt_polygon",
                 ("POLYGON", "USDC"): "usdc_polygon", ("SOLANA", "SOL"): "sol", ("SOLANA", "USDT"): "usdt_sol",
                 ("SOLANA", "USDC"): "usdc_sol", ("TRON", "TRX"): "trx", ("TRON", "USDT"): "usdt_trx",
                 ("BTC", "BTC"): "btc", ("LTC", "LTC"): "ltc"}
_ALCHEMY_NET = {"ETH": "ETH", "BSC": "BSC", "POLYGON": "MATIC", "SOLANA": "SOL", "TRON": "TRX", "BTC": "BTC", "LTC": "LTC"}


def buy_live() -> bool:
    return os.getenv("BUY_CRYPTO_LIVE", "0") == "1"


def _buy_enabled(pid: str) -> bool:
    if pid == "onramp":
        return os.getenv("ONRAMP_APP_ID", "1") != "0"
    if pid == "transak":
        return bool(os.getenv("TRANSAK_API_KEY") and os.getenv("TRANSAK_API_SECRET"))
    if pid == "ramp":
        return bool(os.getenv("RAMP_API_KEY"))
    if pid == "moonpay":
        return bool(os.getenv("MOONPAY_API_KEY") and os.getenv("MOONPAY_SECRET_KEY"))
    if pid == "alchemy":
        return bool(os.getenv("ALCHEMY_APP_ID") and os.getenv("ALCHEMY_APP_SECRET"))
    return False


def _buy_supports(pid: str, network: str, coin: str) -> bool:
    if pid == "onramp":
        return network in _ONRAMP_NET and coin != "GRAM"
    if pid == "moonpay":
        return (network, coin) in _MOONPAY_CODE
    if pid == "alchemy":
        return network in _ALCHEMY_NET
    return network in (_RAMP_CHAIN if pid == "ramp" else _TRANSAK_NET)


def _buy_code(network: str, coin: str) -> str:
    return {"GRAM": "TON"}.get(coin, coin)


async def app_buy_options(user_id: int, query: dict) -> dict:
    if not buy_live():
        return {"soon": True, "providers": [], "assets": []}
    providers = [dict(p) for p in BUY_PROVIDERS if _buy_enabled(p["id"])]
    assets = []
    for net, coins in BUY_ASSETS.items():
        info, wallet = NETWORKS.get(net), db.get_wallet(user_id, net)
        if not info or not wallet:
            continue
        for coin in coins:
            ids = [p["id"] for p in providers if _buy_supports(p["id"], net, coin)]
            if ids:
                assets.append({"symbol": coin, "network": net, "network_name": info["name"],
                               "network_symbol": info["symbol"], "native": coin in (info["symbol"], "POL"),
                               "address": wallet["address"], "providers": ids})
    return {"providers": providers, "assets": assets}


_BUY_QUOTES: dict = {}


async def _onramp_quote(s, net: str, code: str, amount: float):
    key, secret = os.getenv("ONRAMP_API_KEY"), os.getenv("ONRAMP_API_SECRET")
    if not key or not secret:
        return None
    body = {"type": 1, "coinCode": "matic" if code == "POL" else code.lower(), "network": _ONRAMP_NET[net],
            "fiatType": 1, "fiatAmount": amount}
    payload = base64.b64encode(json.dumps({"body": body, "timestamp": str(int(time.time() * 1000))}).encode()).decode()
    sig = hmac.new(secret.encode(), payload.encode(), hashlib.sha512).hexdigest()
    async with s.post("https://api.onramp.money/onramp/api/v2/common/transaction/quotes", json=body,
                      headers={"X-ONRAMP-APIKEY": key, "X-ONRAMP-PAYLOAD": payload, "X-ONRAMP-SIGNATURE": sig}) as r:
        d = (await r.json(content_type=None)).get("data") or {}
    qty = float(d.get("quantity") or 0)
    return {"amount": qty, "rate": float(d.get("rate") or 0) or amount / qty} if qty > 0 else None


async def _transak_quote(s, net: str, code: str, amount: float):
    key = os.getenv("TRANSAK_API_KEY")
    if not key:
        return None
    async with s.get(f"{_transak_hosts()[0]}/api/v1/pricing/public/quotes", headers={"x-api-key": key, "accept": "application/json"},
                     params={"partnerApiKey": key, "fiatCurrency": "INR", "cryptoCurrency": code, "isBuyOrSell": "BUY",
                             "network": _TRANSAK_NET[net], "fiatAmount": str(amount), "quoteCountryCode": "IN"}) as r:
        d = (await _transak_json(r, "quote")).get("response") or {}
    qty = float(d.get("cryptoAmount") or 0)
    return {"amount": qty, "rate": amount / qty} if qty > 0 else None


async def _ramp_quote(s, net: str, code: str, amount: float):
    key = os.getenv("RAMP_API_KEY")
    if not key:
        return None
    async with s.post("https://api.ramp.network/api/host-api/v3/onramp/quote/all", params={"hostApiKey": key},
                      json={"cryptoAssetSymbol": f"{_RAMP_CHAIN[net]}_{code}", "fiatCurrency": "INR", "fiatValue": amount}) as r:
        d = await r.json(content_type=None)
    dec = int(((d.get("asset") or {}).get("decimals")) or 0)
    qty = max((int(v["cryptoAmount"]) / 10 ** dec for v in d.values()
               if isinstance(v, dict) and str(v.get("cryptoAmount") or "").isdigit()), default=0)
    return {"amount": qty, "rate": amount / qty} if qty > 0 else None


_INR_PRICES: dict = {}


async def _inr_price(cg_id: str) -> float:
    hit = _INR_PRICES.get(cg_id)
    if hit and time.time() - hit[1] < 60:
        return hit[0]
    async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=8)) as s:
        async with s.get("https://api.coingecko.com/api/v3/simple/price", params={"ids": cg_id, "vs_currencies": "inr"}) as r:
            price = float(((await r.json(content_type=None)).get(cg_id) or {}).get("inr") or 0)
    if price > 0:
        _INR_PRICES[cg_id] = (price, time.time())
    return price


async def _moonpay_quote(s, net: str, code: str, amount: float):
    key = os.getenv("MOONPAY_API_KEY")
    usd_inr = await _inr_price("tether")
    if not key or not usd_inr:
        return None
    cur = _MOONPAY_CODE[(net, "POL" if code == "POL" else code)]
    async with s.get(f"https://api.moonpay.com/v3/currencies/{cur}/buy_quote",
                     params={"apiKey": key, "baseCurrencyCode": "usd", "baseCurrencyAmount": f"{amount / usd_inr:.2f}",
                             "areFeesIncluded": "true"}) as r:
        d = await r.json(content_type=None)
    qty = float(d.get("quoteCurrencyAmount") or 0)
    return {"amount": qty, "rate": amount / qty} if qty > 0 else None


def _alchemy_sign(ts: str, method: str, path: str, body: str = "") -> str:
    return base64.b64encode(hmac.new(os.getenv("ALCHEMY_APP_SECRET", "").encode(), (ts + method + path + body).encode(),
                                     hashlib.sha256).digest()).decode()


async def _alchemy_quote(s, net: str, code: str, amount: float):
    app_id = os.getenv("ALCHEMY_APP_ID")
    if not app_id or not os.getenv("ALCHEMY_APP_SECRET"):
        return None
    path = "/open/api/v4/merchant/order/quoted/result"
    body = json.dumps({"cryptoCurrency": "POL" if code == "POL" else code, "fiatAmount": str(int(amount)), "fiatCurrency": "INR",
                       "network": _ALCHEMY_NET[net], "side": "BUY"}, sort_keys=True, separators=(",", ":"))
    ts = str(int(time.time() * 1000))
    async with s.post(f"https://openapi.alchemypay.org{path}", data=body,
                      headers={"appid": app_id, "timestamp": ts, "sign": _alchemy_sign(ts, "POST", path, body),
                               "Content-Type": "application/json"}) as r:
        d = (await r.json(content_type=None)).get("data") or {}
    qty = float(d.get("cryptoQuantity") or 0)
    return {"amount": qty, "rate": amount / qty} if qty > 0 else None


_QUOTE_FN = {"onramp": _onramp_quote, "transak": _transak_quote, "ramp": _ramp_quote, "moonpay": _moonpay_quote,
             "alchemy": _alchemy_quote}


async def app_buy_quotes(user_id: int, query: dict) -> dict:
    if not buy_live():
        return {"error": "Buy Crypto is coming soon."}
    """Live INR quotes from each provider for this coin; `best` is the one that gives the most crypto."""
    net, coin = str(query.get("network", "")).upper(), str(query.get("symbol", "")).upper()
    amt = str(query.get("amount") or "")
    amount = float(amt) if re.fullmatch(r"\d{1,7}(\.\d{1,2})?", amt) and float(amt) >= 1 else 0
    if coin not in BUY_ASSETS.get(net, ()):
        return {"error": "Pick a coin first."}
    code = _buy_code(net, coin)
    ids = [p for p in BUY_PROVIDERS if _buy_enabled(p["id"]) and _buy_supports(p["id"], net, coin)]

    async def one(s, p):
        key = (p["id"], net, coin, amount)
        hit = _BUY_QUOTES.get(key)
        if hit and time.time() - hit[1] < 30:
            return hit[0]
        q = None
        if amount:
            try:
                q = await _QUOTE_FN[p["id"]](s, net, code, amount)
            except Exception as e:
                logger.warning(f"{p['name']} quote {coin}/{net}: {e}")
        _BUY_QUOTES[key] = (q, time.time())
        return q
    async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=8)) as s:
        quotes = await asyncio.gather(*(one(s, p) for p in ids))
    out = [{"id": p["id"], "name": p["name"], "methods": p["methods"], "upi": p["upi"], "logo": f"/provider/{p['id']}.png",
            "amount": q and round(q["amount"], 8), "rate": q and round(q["rate"], 4)} for p, q in zip(ids, quotes)]
    out.sort(key=lambda x: -(x["amount"] or 0))
    best = out[0]["id"] if out and out[0]["amount"] else None
    market = None
    try:
        price = await _inr_price(COINGECKO_IDS.get(code, ""))
        if price and amount:
            market = {"rate": round(price, 4), "amount": round(amount / price, 8)}
    except Exception as e:
        logger.warning(f"Buy market price {coin}: {e}")
    return {"symbol": coin, "fiat": "INR", "amount": amount, "providers": out, "best": best, "market": market}


def _transak_hosts() -> tuple:
    if os.getenv("TRANSAK_ENV", "PRODUCTION").upper() == "PRODUCTION":
        return "https://api.transak.com", "https://api-gateway.transak.com"
    return "https://api-stg.transak.com", "https://api-gateway-stg.transak.com"


async def _transak_json(r, what: str) -> dict:
    """Transak answers blocked calls (e.g. server IP not allowlisted) with HTML; log the real status instead of a JSON error."""
    text = await r.text()
    try:
        d = json.loads(text)
    except ValueError:
        d = None
    if r.status >= 400 or not isinstance(d, dict):
        msg = ((d or {}).get("error") or {}).get("message") if isinstance(d, dict) and isinstance(d.get("error"), dict) else None
        body = " ".join(re.sub(r"<[^>]+>", " ", text).split())[:160]
        raise RuntimeError(f"{what} HTTP {r.status}: {msg or body or 'empty reply'}")
    return d


_TRANSAK_TOKEN: dict = {}


async def _transak_token(s, key: str, secret: str) -> str:
    hit = _TRANSAK_TOKEN.get(key)
    if hit and hit[1] > time.time() + 3600:
        return hit[0]
    async with s.post(f"{_transak_hosts()[0]}/partners/api/v2/refresh-token", json={"apiKey": key},
                      headers={"x-api-key": key, "api-secret": secret, "accept": "application/json"}) as r:
        d = (await _transak_json(r, "access token")).get("data") or {}
    if not d.get("accessToken"):
        raise RuntimeError("access token missing in reply")
    exp = float(d.get("expiresAt") or 0)
    exp = exp / 1000 if exp > 1e11 else exp
    _TRANSAK_TOKEN[key] = (d["accessToken"], exp or time.time() + 6 * 86400)
    return d["accessToken"]


async def _transak_url(params: dict, ip: str) -> str:
    key, secret = os.getenv("TRANSAK_API_KEY"), os.getenv("TRANSAK_API_SECRET")
    referrer = urlparse(MINI_APP_URL).hostname if MINI_APP_URL.startswith("https://") else "app.vexwallet.app"
    async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=20)) as s:
        token = await _transak_token(s, key, secret)
        headers = {"access-token": token, "x-api-key": key, "accept": "application/json"}
        if ip and ip != "?":
            headers["x-user-ip"] = ip
        async with s.post(f"{_transak_hosts()[1]}/api/v2/auth/session", headers=headers,
                          json={"widgetParams": {"apiKey": key, "referrerDomain": referrer, **params}}) as r:
            d = await _transak_json(r, "widget session")
            if r.status == 401:
                _TRANSAK_TOKEN.pop(key, None)
    url = (d.get("data") or {}).get("widgetUrl")
    if not url:
        raise RuntimeError("widget URL missing in reply")
    return url


async def app_buy_url(user_id: int, body: dict) -> dict:
    if not buy_live():
        return {"error": "Buy Crypto is coming soon."}
    pid, net, coin = str(body.get("provider", "")), str(body.get("network", "")).upper(), str(body.get("symbol", "")).upper()
    if coin not in BUY_ASSETS.get(net, ()) or not _buy_enabled(pid) or not _buy_supports(pid, net, coin):
        return {"error": "This provider doesn't sell that coin."}
    wallet = db.get_wallet(user_id, net)
    if not wallet:
        return {"error": f"Create your {NETWORKS[net]['name']} wallet first."}
    addr, code = wallet["address"], _buy_code(net, coin)
    back = MINI_APP_URL.rstrip("/") if MINI_APP_URL.startswith("https://") else ""
    amount = str(body.get("amount") or "").strip()
    amount = amount if re.fullmatch(r"\d{1,7}(\.\d{1,2})?", amount) else ""
    if pid == "onramp":
        q = {"appId": os.getenv("ONRAMP_APP_ID", "1"), "walletAddress": addr, "coinCode": "matic" if code == "POL" else code.lower(),
             "network": _ONRAMP_NET[net], "fiatType": 1, "paymentMethod": 1}
        if amount:
            q["fiatAmount"] = amount
        if back:
            q["redirectUrl"] = back
        return {"url": "https://onramp.money/main/buy/?" + urlencode(q)}
    if pid == "moonpay":
        q = {"apiKey": os.getenv("MOONPAY_API_KEY"), "currencyCode": _MOONPAY_CODE[(net, coin)], "walletAddress": addr,
             "colorCode": "#7c5cff", "theme": "dark"}
        if amount:
            usd_inr = await _inr_price("tether")
            if usd_inr:
                q.update(baseCurrencyCode="usd", baseCurrencyAmount=f"{float(amount) / usd_inr:.2f}")
        if back:
            q["redirectURL"] = back
        query = "?" + urlencode(q, quote_via=urlquote)
        sig = base64.b64encode(hmac.new(os.getenv("MOONPAY_SECRET_KEY", "").encode(), query.encode(), hashlib.sha256).digest()).decode()
        return {"url": f"https://buy.moonpay.com/{query}&signature={urlquote(sig, safe='')}"}
    if pid == "alchemy":
        ts = str(int(time.time() * 1000))
        q = {"appId": os.getenv("ALCHEMY_APP_ID"), "crypto": "POL" if code == "POL" else code, "network": _ALCHEMY_NET[net],
             "address": addr, "fiat": "INR", "timestamp": ts, "merchantOrderNo": f"vex{user_id}{ts}"}
        if amount:
            q["fiatAmount"] = str(int(float(amount)))
        raw = "&".join(f"{k}={q[k]}" for k in sorted(q) if q[k])
        sig = _alchemy_sign(ts, "GET", "/index/rampPageBuy?" + raw)
        return {"url": "https://ramp.alchemypay.org?" + raw + "&sign=" + urlquote(sig, safe="")}
    if pid == "ramp":
        logo = (back or "https://app.vexwallet.app") + "/icon-512.png"
        q = {"hostApiKey": os.getenv("RAMP_API_KEY"), "hostAppName": "Vex Wallet", "hostLogoUrl": logo,
             "enabledCryptoAssets": f"{_RAMP_CHAIN[net]}_{code}", "userAddress": addr, "defaultFlow": "ONRAMP"}
        if back:
            q["finalUrl"] = back
        return {"url": "https://app.rampnetwork.com/?" + urlencode(q)}
    params = {"referrerDomain": urlparse(back or "https://app.vexwallet.app").hostname, "productsAvailed": "BUY",
              "cryptoCurrencyCode": code, "network": _TRANSAK_NET[net], "walletAddress": addr,
              "disableWalletAddressForm": True, "themeColor": "7B6CFF", "colorMode": "DARK"}
    if amount:
        params.update(defaultFiatAmount=float(amount), defaultFiatCurrency="INR")
    if back:
        params["redirectURL"] = back
    try:
        return {"url": await _transak_url(params, str(body.get("_ip") or ""))}
    except Exception as e:
        logger.warning(f"Transak session failed: {e}")
        return {"error": "Transak isn't available right now. Try another provider."}


async def buy_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    user = update.effective_user
    if not user or not is_authorized(user.id, user.username) or update.effective_chat.type != "private":
        return
    if not buy_live():
        await update.message.reply_text("\U0001F4B3 Buy Crypto is coming soon.")
        return
    markup = app_button_markup("\U0001F4B3 Buy crypto", "/buy")
    await update.message.reply_text(
        "Buy crypto with UPI, card or bank transfer through our partners. It arrives straight in your Vex wallet."
        if markup else "Buying crypto needs the Vex app, which isn't available yet.", reply_markup=markup)


async def buy_soon_alert(update: Update, context: ContextTypes.DEFAULT_TYPE):
    await update.callback_query.answer("Buy Crypto is coming soon.", show_alert=True)


async def app_send_resolve(user_id: int, query: dict) -> dict:
    network = str(query.get("network") or "").upper()
    address, name, err = resolve_vex_recipient(user_id, network, query.get("to"))
    if err:
        return {"error": err}
    if not address:
        return {"error": "Enter a Vex @username."}
    return {"username": name, "address": address, "short": short5(address)}


def withdraw_address_error(network: str, address: str):
    kind = NETWORKS[network]["type"]
    if kind == "evm" and not (address.startswith("0x") and len(address) == 42):
        return "Enter a valid address starting with 0x."
    if kind == "solana" and not (32 <= len(address) <= 44):
        return "Enter a valid Solana address."
    if kind == "tron" and not (address.startswith("T") and len(address) == 34):
        return "Enter a valid Tron address starting with T."
    if kind in ("ltc", "btc") and not is_valid_btc_like_address(address, kind):
        return f"Enter a valid {NETWORKS[network]['name']} address."
    if kind == "ton":
        try:
            ton_raw_address(address)
        except Exception:
            return "Enter a valid GRAM (TON) address."
    return None


async def send_from_wallet(network: str, encrypted_key: str, to_address: str, amount: str,
                           token: str = None, memo: str = None) -> dict:
    """Send native coin or a built-in token from a stored wallet (key decrypted only here)."""
    info = NETWORKS[network]
    meta = token_info(token).get("networks", {}).get(network, {}) if token else {}
    contract = None if not token or meta.get("native") else meta.get("address")
    key = CryptoUtils.decrypt_private_key(encrypted_key)
    try:
        if contract and info["type"] == "evm":
            return await WithdrawalHandler.withdraw_evm(network, key, to_address, amount, contract)
        if contract and info["type"] == "solana":
            return await WithdrawalHandler.withdraw_solana_token(key, to_address, amount, contract,
                                                                 decimals=meta.get("decimals", 6))
        if contract and info["type"] == "tron":
            return await WithdrawalHandler.withdraw_tron_token(key, to_address, amount, contract,
                                                               decimals=meta.get("decimals", 6))
        if contract:
            return {"success": False, "error": "This token can't be sent yet."}
        return await WithdrawalHandler.withdraw(network, key, to_address, amount, memo=memo)
    finally:
        key = None


def _tx_from_result(result: dict, network: str) -> tuple:
    tx = result.get("tx_hash") or ""
    url = result.get("explorer_url") or ""
    if url:
        parsed = urlparse(url)
        tx = ((parsed.path or "") + "/" + (parsed.fragment or "")).rstrip("/").split("/")[-1] or tx
    elif tx and network in NETWORKS:
        url = tx_explorer_url(network, tx)
    return tx, url


def _token_symbol(token, network) -> str:
    return token_info(token).get("symbol") or NETWORKS[network]["symbol"]


SEND_ETA = {
    "ETH": "≈ 1 min", "BSC": "≈ 10 sec", "OPBNB": "≈ 5 sec", "POLYGON": "≈ 10 sec", "SOLANA": "≈ 5 sec",
    "TRON": "≈ 1 min", "TON": "≈ 15 sec", "LTC": "≈ 5–15 min", "BTC": "≈ 10–60 min", "evm": "≈ 1 min",
}
TX_FINAL_CONFIRMATIONS = {"ETH": 12, "BSC": 15, "OPBNB": 15, "POLYGON": 64}


async def app_tx_status(user_id: int, query: dict) -> dict:
    """Live on-chain status of one of the user's own transactions (sends, deposits) for the receipt screens."""
    network = str(query.get("network") or "").upper()
    tx_hash = str(query.get("hash") or "").strip()
    if network not in NETWORKS or not tx_hash or len(tx_hash) > 200:
        return {"error": "Unknown transaction."}
    conn = sqlite3.connect(db.db_path)
    try:
        own = conn.execute("SELECT 1 FROM ledger WHERE user_id = ? AND tx_hash = ? UNION "
                           "SELECT 1 FROM transactions WHERE user_id = ? AND tx_hash = ? LIMIT 1",
                           (user_id, tx_hash, user_id, tx_hash)).fetchone()
    finally:
        conn.close()
    if not own:
        return {"error": "Unknown transaction."}
    key = (network, tx_hash)
    hit = _TX_STATUS_CACHE.get(key)
    if hit and time.time() - hit[0] < (300 if hit[1].get("state") in ("confirmed", "failed") else 4):
        return hit[1]
    try:
        tx = await asyncio.wait_for(TransactionChecker.get_transaction(network, tx_hash), 12)
    except Exception as e:
        tx = {"error": str(e)}
    if tx.get("error"):
        out = {"state": "pending", "confirmations": 0, "required": TX_FINAL_CONFIRMATIONS.get(network, 1)}
    else:
        st = str(tx.get("status") or "").lower()
        state = ("pending" if not st or st in ("pending", "unconfirmed")
                 else "confirmed" if "success" in st or st in ("confirmed", "completed", "finalized", "ok")
                 else "failed")
        conf = int(tx.get("confirmations") or (1 if state == "confirmed" else 0))
        out = {"state": state,
               "confirmations": conf, "required": TX_FINAL_CONFIRMATIONS.get(network, 1),
               "block": tx.get("block"), "from": tx.get("from") or "", "to": tx.get("to") or "",
               "fee": _fmt_amount(tx["fee"]) if tx.get("fee") not in (None, "") else None,
               "fee_symbol": _mini_asset(tx.get("fee_symbol") or NETWORKS[network]["symbol"]),
               "time": format_ist(tx.get("timestamp")) if tx.get("timestamp") else ""}
    _TX_STATUS_CACHE[key] = (time.time(), out)
    return out


_TX_STATUS_CACHE: dict = {}


async def app_send_review(user_id: int, body: dict) -> dict:
    network = str(body.get("network") or "").upper()
    token = body.get("token") or None
    if network not in NETWORKS or not db.get_wallet(user_id, network):
        return {"error": "Pick a network you have a wallet on."}
    if token and (not token_info(token) or network not in get_available_networks_for_token(token)):
        return {"error": "That token isn't available on this network."}
    custom = custom_token(token)
    address = str(body.get("address") or "").strip()
    owner = user_id in (ALLOWED_USER_ID, VEX_WALLET_ID)
    if owner and address.lower().lstrip("@") == VEX_WALLET_NAME and vex_wallets().get(network):
        address = vex_wallets()[network]
    resolved, to_user, uerr = resolve_vex_recipient(user_id, network, address)
    if uerr:
        return {"error": uerr}
    if resolved:
        expected = str(body.get("expected_address") or "")
        if expected and expected != resolved:
            return {"error": f"@{to_user}'s address has changed. Go back and check it."}
        address = resolved
    err = withdraw_address_error(network, address)
    if err:
        return {"error": err}
    info = NETWORKS[network]
    meta = token_info(token).get("networks", {}).get(network, {}) if token else {}
    is_native = not token or meta.get("native", False)
    symbol = _token_symbol(token, network)

    async def token_price():
        if custom:
            return (await dex_tokens(network, [meta["address"]])).get(meta["address"], {}).get("price")
        return await live_usd_price(symbol)
    balance, max_native, fee, native_price, price = await asyncio.gather(
        get_withdrawable_balance(user_id, network, None if is_native else token),
        resolve_withdraw_keyword_amount(user_id, network, token, "max") if is_native else asyncio.sleep(0),
        estimate_withdraw_fee(network, not is_native),
        live_usd_price(info["symbol"]),
        token_price(),
    )
    price = Decimal(str(price)) if price else None
    native_price = Decimal(str(native_price)) if native_price else None
    spendable = (max_native or Decimal("0")) if is_native else balance
    raw = str(body.get("amount") or "").strip().lower()
    if raw in ("max", "all"):
        amount = spendable
    else:
        try:
            amount = Decimal(raw)
        except Exception:
            return {"error": "Enter a valid amount."}
    if not amount or amount <= 0:
        return {"error": "Not enough balance to cover the network fee." if raw in ("max", "all")
                else "Enter a valid amount."}
    if amount > spendable:
        fee_note = " Part is kept for the network fee." if is_native and spendable < balance else ""
        return {"error": f"Not enough balance. Available: {_fmt_amount(spendable)} {_mini_asset(symbol)}.{fee_note}"}
    memo = str(body.get("memo") or "").strip() or None
    if info["type"] != "ton":
        memo = None
    elif memo and len(memo.encode("utf-8")) > TON_MEMO_MAX_BYTES:
        return {"error": "Memo is too long."}
    wallet = db.get_wallet(user_id, network)
    book = next((e["label"] for e in db.list_addresses(user_id)
                 if e["address"].lower() == address.lower() and _book_matches(e["network"], network)), "")
    book = book or (vex_name(address) if owner else "")
    known = book or address.lower() in {a.lower() for a in db.recent_withdraw_addresses(user_id, network, 50)}
    book = book or (f"@{to_user}" if resolved else "")
    native_total = amount + fee if fee is not None and is_native else None
    return {
        "network": network, "network_name": info["name"], "token": token,
        "network_symbol": _mini_asset(info["symbol"]), "native": is_native,
        "from_address": wallet["address"] if wallet else "", "from_name": VEX_WALLET_NAME if user_id == VEX_WALLET_ID else db.get_username(user_id) or "",
        "book_name": book, "first_time": not known, "to_username": to_user if resolved else "",
        "address_short": short5(address), "eta": SEND_ETA.get(network, SEND_ETA.get(info["type"], "")),
        "price_usd": f"{price}" if price else None,
        "total_usd": (f"{amount * price + fee * native_price:.2f}" if price and fee is not None and native_price
                      else (f"{amount * price:.2f}" if price else None)),
        "balance_after": _fmt_amount(max(balance - (native_total or amount), Decimal(0))),
        "symbol": _mini_asset(symbol), "amount": _fmt_amount(amount), "address": address,
        "memo": memo or "", "memo_supported": info["type"] == "ton",
        "value_usd": f"{amount * price:.2f}" if price else None,
        "fee": _fmt_amount(fee) if fee is not None else None, "fee_symbol": _mini_asset(info["symbol"]),
        "fee_usd": f"{fee * native_price:.2f}" if fee is not None and native_price else None,
        "total": _fmt_amount(amount + fee) if fee is not None and is_native else None,
        "balance": _fmt_amount(balance), "spendable": _fmt_amount(spendable),
    }


async def app_send_confirm(user_id: int, body: dict) -> dict:
    err = await check_auth(user_id, body)
    if err:
        return {"error": err, "pin_error": True}
    lock = _APP_LOCKS.setdefault(user_id, asyncio.Lock())
    if lock.locked():
        return {"error": "Another transfer is still running."}
    async with lock:
        review = await app_send_review(user_id, body)
        if review.get("error"):
            return review
        network = review["network"]
        wallet = db.get_wallet(user_id, network)
        logger.info(f"User {user_id} app send {review['amount']} {review['symbol']} on {network} "
                    f"to {review['address'][:10]}...")
        try:
            result = await send_from_wallet(network, wallet["encrypted_private_key"], review["address"],
                                            review["amount"], review["token"], review["memo"] or None)
        except Exception as e:
            logger.error(f"App send failed for {user_id}: {e}")
            result = {"success": False, "error": str(e)}
        if not result.get("success"):
            db.log_transaction(user_id, network, "withdraw", review["amount"], None, review["address"],
                               None, "failed")
            return {"error": str(result.get("error") or "Send failed.")[:300]}
        tx, url = _tx_from_result(result, network)
        db.log_transaction(user_id, network, "withdraw", review["amount"], tx, review["address"],
                           None, "completed")
        ledger_asset = review["token"] or get_ledger_asset(network)
        db.debit_balance(user_id, ledger_asset, Decimal(review["amount"]), "withdraw", network, tx)
        forget_wallet_balance(wallet["address"])
        forget_custom_balances(wallet["address"])
        markup = _app_buttons(url, network=network)
        msg = await _app_notify(user_id, app_send_notice(review, tx), url, markup)
        if msg is not None and tx and NETWORKS[network]["type"] == "evm":
            task = asyncio.create_task(_watch_app_send(msg, review, tx, markup))
            _APP_WATCHERS.add(task)
            task.add_done_callback(_APP_WATCHERS.discard)
        return {**review, "tx_hash": tx, "url": url, "status": "submitted",
                "time": format_ist(int(time.time())), "iso": datetime.now(timezone.utc).isoformat()}


def _app_pair(raw, pairs: dict):
    try:
        key = (str(raw[0]), str(raw[1]).upper())
    except Exception:
        return None
    return key if key in pairs else None


def _pair_json(asset: str, network: str) -> dict:
    return {"asset": asset, "network": network, "symbol": _mini_asset(asset),
            "network_name": swap_network_name(network), "label": swap_pair_label(_mini_asset(asset), network),
            "logo": _mini_asset((NETWORKS.get(network) or SWAP_EXTERNAL_NETWORKS.get(network) or {}).get("symbol", "")),
            "external": network not in NETWORKS, "memo": swap_memo_label(network)}


def _swap_is_native(asset: str, network: str) -> bool:
    meta = TOKENS.get(asset, {}).get("networks", {}).get(network, {})
    return asset == NETWORKS[network]["symbol"] or bool(meta.get("native"))


async def _swap_spendable(user_id: int, asset: str, network: str) -> Decimal:
    if _swap_is_native(asset, network):
        return await resolve_withdraw_keyword_amount(user_id, network, None, "max") or Decimal("0")
    return await get_withdrawable_balance(user_id, network, asset)


async def app_swap_options(user_id: int, query: dict) -> dict:
    own = {w["network"] for w in db.get_all_wallets(user_id) or []}
    out = []
    for pid, name in SWAP_PROVIDERS.items():
        pairs = provider_pairs(pid)
        out.append({
            "id": pid, "name": name,
            "available": SideShift.configured() if pid == "sideshift" else True,
            "from": [_pair_json(a, n) for (a, n) in pairs if n in NETWORKS and n in own],
            "to": [_pair_json(a, n) for (a, n) in pairs],
        })
    return {"providers": out}


async def _swap_inputs(user_id: int, body: dict):
    provider = body.get("provider")
    if provider not in SWAP_PROVIDERS:
        return None, {"error": "Pick a swap provider."}
    pairs = provider_pairs(provider)
    src, dst = _app_pair(body.get("from") or [], pairs), _app_pair(body.get("to") or [], pairs)
    if not src or not dst or src == dst:
        return None, {"error": "Pick two different assets."}
    source = db.get_wallet(user_id, src[1])
    if not source:
        return None, {"error": "You have no wallet on that network."}
    amount = None
    raw = str(body.get("amount") or "").strip().lower()
    spendable = await _swap_spendable(user_id, *src)
    if raw in ("max", "all"):
        amount = spendable
    elif raw:
        try:
            amount = Decimal(raw)
        except Exception:
            return None, {"error": "Enter a valid amount."}
        if amount <= 0:
            return None, {"error": "Enter a valid amount."}
    return {"provider": provider, "src": src, "dst": dst, "source": source, "amount": amount,
            "spendable": spendable}, None


async def _usd(symbol: str):
    try:
        p = await live_usd_price(symbol)
    except Exception:
        return None
    return Decimal(str(p)) if p else None


def _eta_text(seconds) -> str:
    try:
        sec = int(seconds or 0)
    except (TypeError, ValueError):
        return ""
    if sec <= 0:
        return ""
    return f"≈ {sec} sec" if sec < 60 else f"≈ {round(sec / 60)} min"


async def app_swap_quote(user_id: int, body: dict) -> dict:
    s, err = await _swap_inputs(user_id, body)
    if err:
        return err
    src, dst, amount = s["src"], s["dst"], s["amount"]
    native = _swap_is_native(*src)
    fsym = NETWORKS[src[1]]["symbol"]
    pf, pt, pn, fee = await asyncio.gather(_usd(src[0]), _usd(dst[0]), _usd(fsym),
                                           estimate_withdraw_fee(src[1], not native))
    out = {"spendable": _fmt_amount(s["spendable"]), "from": _pair_json(*src), "to": _pair_json(*dst),
           "provider": s["provider"], "provider_name": SWAP_PROVIDERS[s["provider"]],
           "from_price_usd": str(pf) if pf else None, "to_price_usd": str(pt) if pt else None,
           "fee_symbol": _mini_asset(fsym)}
    if s["provider"] == "lifi":
        out.update({"slippage": str(Decimal(LIFI_SLIPPAGE) * 100), "kind": "dex"})
        if not amount:
            return {**out, "rate": None, "to_amount": None, "min": None, "max": None}
        dest = db.get_wallet(user_id, dst[1]) or s["source"]
        quote = await LiFi.get_quote(src, dst, amount, s["source"]["address"], dest["address"])
        if "error" in quote:
            return {"error": quote["error"]}
        to_amount = Decimal(str(quote["to_amount"]))
        tx_req = quote.get("transaction_request") or {}
        gas = _hex_int(tx_req.get("gasLimit")) * _hex_int(tx_req.get("gasPrice"))
        if gas:
            fee = Decimal(gas) / Decimal(10 ** 18)
        out.update({"rate": str(quote["rate"]), "tool": quote.get("tool"), "min": None, "max": None,
                    "to_amount": _fmt_amount(to_amount.quantize(Decimal("0.00000001"))),
                    "min_receive": _fmt_amount(Decimal(str(quote.get("to_amount_min") or 0)).quantize(
                        Decimal("0.00000001"))) if quote.get("to_amount_min") else None,
                    "eta": _eta_text(quote.get("duration")) or "≈ 1 min"})
    else:
        pair = await SideShift.get_pair(SIDESHIFT_PAIRS[src], SIDESHIFT_PAIRS[dst])
        if "error" in pair:
            return {"error": pair["error"]}
        rate = Decimal(str(pair.get("rate") or 0))
        out.update({"rate": str(rate), "min": pair.get("min"), "max": pair.get("max"), "tool": "SideShift.ai",
                    "kind": "bridge", "eta": "≈ 5–30 min"})
        to_amount = amount * rate if amount else None
        if to_amount:
            out["to_amount"] = _fmt_amount(to_amount.quantize(Decimal("0.00000001")))
    if fee is not None:
        out["fee"] = _fmt_amount(Decimal(str(fee)))
        out["fee_usd"] = f"{Decimal(str(fee)) * pn:.2f}" if pn else None
    if amount and pf:
        out["value_usd"] = f"{amount * pf:.2f}"
    if out.get("to_amount") and pt:
        recv = Decimal(out["to_amount"]) * pt
        out["receive_usd"] = f"{recv:.2f}"
        if amount and pf and amount * pf > 0:
            out["impact"] = f"{(recv / (amount * pf) - 1) * 100:.2f}"
    return out


async def app_swap_confirm(user_id: int, body: dict) -> dict:
    err = await check_auth(user_id, body)
    if err:
        return {"error": err, "pin_error": True}
    lock = _APP_LOCKS.setdefault(user_id, asyncio.Lock())
    if lock.locked():
        return {"error": "Another transfer is still running."}
    async with lock:
        s, err = await _swap_inputs(user_id, body)
        if err:
            return err
        src, dst, amount, source = s["src"], s["dst"], s["amount"], s["source"]
        if not amount:
            return {"error": "Enter an amount."}
        if amount > s["spendable"]:
            return {"error": f"Not enough balance. Available: {_fmt_amount(s['spendable'])} {_mini_asset(src[0])}."}
        custom = str(body.get("dest_address") or "").strip()
        own_dest = (db.get_wallet(user_id, dst[1]) or {}).get("address") if dst[1] in NETWORKS else None
        dest = custom or own_dest
        if not dest:
            return {"error": f"Enter your {swap_network_name(dst[1])} address to receive {_mini_asset(dst[0])}."}
        if custom:
            bad = withdraw_address_error(dst[1], custom) if dst[1] in NETWORKS else (
                None if _is_valid_swap_dest(custom, dst[1]) else f"Enter a valid {swap_network_name(dst[1])} address.")
            if bad:
                return {"error": bad}
        memo = str(body.get("dest_memo") or "").strip() or None
        if memo and swap_memo_label(dst[1]) == "Destination Tag" and not memo.isdigit():
            return {"error": "A destination tag must be a number."}
        amount_s = _fmt_amount(amount)
        if s["provider"] == "lifi":
            quote = await LiFi.get_quote(src, dst, amount, source["address"], dest)
            if "error" in quote:
                return {"error": quote["error"]}
            key = CryptoUtils.decrypt_private_key(source["encrypted_private_key"])
            try:
                logger.info(f"User {user_id} app swap {amount_s} {src} -> {dst} via LI.FI")
                result = await LiFi.execute(src[1], key, quote)
            finally:
                key = None
            if not result.get("success"):
                return {"error": str(result.get("error") or "Swap failed.")[:300]}
            tx = result["tx_hash"]
            swap_id = _lifi_swap_id(tx)
            db.save_swap(swap_id, user_id, src[0], src[1], dst[0], dst[1], amount_s, "lifi", tx)
            url = tx_explorer_url(src[1], tx)
        else:
            shift = await SideShift.create_variable_shift(
                SIDESHIFT_PAIRS[src], SIDESHIFT_PAIRS[dst], settle_address=dest,
                refund_address=source["address"], settle_memo=memo)
            if "error" in shift:
                return {"error": f"Could not create the order: {shift['error']}"}
            swap_id, deposit = shift.get("id", ""), shift.get("depositAddress", "")
            deposit_memo = shift.get("depositMemo") or None
            if not deposit or (deposit_memo and src[1] != "TON"):
                return {"error": "The provider returned a deposit the bot can't pay. Nothing was sent."}
            logger.info(f"User {user_id} app swap {amount_s} {src} -> {dst} via shift {swap_id}")
            try:
                result = await send_from_wallet(src[1], source["encrypted_private_key"], deposit, amount_s,
                                                None if _swap_is_native(*src) else src[0], deposit_memo)
            except Exception as e:
                result = {"success": False, "error": str(e)}
            if not result.get("success"):
                return {"error": f"Order created but the deposit wasn't sent: {str(result.get('error'))[:200]}. "
                                 "No funds left your wallet."}
            tx, _ = _tx_from_result(result, src[1])
            db.save_swap(swap_id, user_id, src[0], src[1], dst[0], dst[1], amount_s, deposit, tx)
            url = f"https://sideshift.ai/orders/{swap_id}"
        forget_wallet_balance(source["address"])
        await _app_notify(
            user_id, app_swap_notice(amount_s, src, dst, dest, s["provider"], swap_id), url,
            _app_buttons(url, "Track Swap", network=src[1])
        )
        return {"status": "submitted", "id": swap_id, "url": url, "amount": amount_s, "tx_hash": tx or "",
                "provider": s["provider"], "provider_name": SWAP_PROVIDERS[s["provider"]],
                "tx_url": tx_explorer_url(src[1], tx) if tx else "", "time": format_ist(time.time()),
                "from": _pair_json(*src), "to": _pair_json(*dst), "dest": dest}


_SWAP_STATUS_CACHE = {}
SWAP_DONE = {"settled", "done"}
SWAP_BAD = {"refund", "refunding", "refunded", "expired", "failed", "invalid"}


async def app_swap_status(user_id: int, query: dict) -> dict:
    """Progress of one of the user's swaps: deposit sent -> exchanging -> delivered (or refunded)."""
    swap_id = str(query.get("id") or "").strip()
    row = db.get_swap(swap_id) if swap_id and len(swap_id) < 120 else None
    if not row or row["user_id"] != user_id:
        return {"error": "Unknown swap."}
    hit = _SWAP_STATUS_CACHE.get(swap_id)
    if hit and time.time() - hit[0] < (300 if hit[1]["state"] != "wait" else 5):
        return hit[1]
    out = {"state": "wait", "step": 1, "status": row.get("status") or "waiting", "settle_hash": "", "to_amount": None}
    try:
        if swap_id.startswith("lf-"):
            st = await asyncio.wait_for(LiFi.get_status(
                row["deposit_tx_hash"], NETWORKS[row["from_network"]]["chain_id"],
                NETWORKS.get(row["to_network"], {}).get("chain_id")), 15)
            if "error" not in st:
                raw = str(st.get("status") or "").lower()
                recv = st.get("receiving") or {}
                out.update({"status": raw, "settle_hash": recv.get("txHash") or ""})
                if recv.get("amount") and (recv.get("token") or {}).get("decimals") is not None:
                    out["to_amount"] = _fmt_amount(Decimal(str(recv["amount"])) / Decimal(10 ** int(recv["token"]["decimals"])))
        else:
            st = await asyncio.wait_for(SideShift.get_shift(swap_id), 15)
            if "error" not in st:
                out.update({"status": str(st.get("status") or "").lower(), "settle_hash": st.get("settleHash") or "",
                            "to_amount": _fmt_amount(Decimal(str(st["settleAmount"]))) if st.get("settleAmount") else None})
    except Exception as e:
        logger.info(f"Swap status {swap_id} failed: {e}")
    raw = out["status"]
    if raw in SWAP_DONE:
        out.update({"state": "ok", "step": 3})
    elif raw in SWAP_BAD:
        out.update({"state": "bad", "step": 2})
    elif raw not in ("waiting", "not_found", ""):
        out["step"] = 2
    if raw and raw != (row.get("status") or ""):
        db.update_swap_status(swap_id, raw)
    if out["settle_hash"] and row["to_network"] in NETWORKS:
        out["settle_url"] = tx_explorer_url(row["to_network"], out["settle_hash"])
    _SWAP_STATUS_CACHE[swap_id] = (time.time(), out)
    return out


async def app_send_assets(user_id: int, query: dict) -> dict:
    nets = [w["network"] for w in db.get_all_wallets(user_id) or [] if w["network"] in NETWORKS]
    results = await asyncio.gather(*(_withdraw_assets_on_network(user_id, n) for n in nets),
                                   return_exceptions=True)
    rows = []
    for net, res in zip(nets, results):
        if isinstance(res, Exception):
            continue
        for token, balance, _contract, symbol in res:
            if balance and balance > 0:
                rows.append((net, token, Decimal(str(balance)), symbol))
    prices = await PriceFetcher.get_prices(list({r[3] for r in rows})) if rows else {}
    code, sym, rate = await user_money(user_id)
    items = []
    for net, token, balance, symbol in rows:
        value = balance * Decimal(str(prices.get(symbol, 0) or 0))
        items.append({"network": net, "network_name": NETWORKS[net]["name"], "token": token,
                      "symbol": _mini_asset(symbol), "network_symbol": _mini_asset(NETWORKS[net]["symbol"]),
                      "native": token is None or TOKENS.get(token, {}).get("networks", {}).get(net, {}).get("native", False),
                      "balance": _fmt_amount(balance), "value": f"{value * rate:.2f}",
                      "usd_price": str(prices.get(symbol) or ""), "memo": NETWORKS[net]["type"] == "ton"})
    customs = [r for r in db.list_user_tokens(user_id) if r["token_key"].startswith("c:") and not r["hidden"]
               and r["network"] in nets]
    if customs:
        amounts = await custom_token_balances(user_id, customs)
        for r in customs:
            amount = amounts.get(r["token_key"])
            if not amount or amount <= 0:
                continue
            d = (await dex_tokens(r["network"], [r["contract"]])).get(r["contract"], {})
            usd = d.get("price")
            items.append({"network": r["network"], "network_name": NETWORKS[r["network"]]["name"],
                          "token": r["token_key"], "symbol": r["symbol"], "custom": True,
                          "logo": r["logo"] or d.get("logo") or token_logo_fallback(r["network"], r["contract"]),
                          "network_symbol": _mini_asset(NETWORKS[r["network"]]["symbol"]), "native": False,
                          "balance": _fmt_amount(amount), "value": f"{amount * (usd or 0) * rate:.2f}",
                          "usd_price": str(usd or ""), "memo": False})
    items.sort(key=lambda i: Decimal(i["value"]), reverse=True)
    return {"items": items, "currency": code, "symbol": sym}


async def app_addresses(user_id: int, query: dict) -> dict:
    network = str(query.get("network") or "").upper()
    saved = db.list_addresses(user_id)
    out = {"saved": [{**e, "network_name": "EVM chains" if e["network"] == "EVM" else
                      NETWORKS.get(e["network"], {}).get("name", e["network"])} for e in saved]}
    if network in NETWORKS:
        own = {w["address"].lower() for w in db.get_all_wallets(user_id) or []}
        out["saved"] = [e for e in out["saved"] if _book_matches(e["network"], network)]
        out["recent"] = [a for a in db.recent_withdraw_addresses(user_id, network)
                         if a.lower() not in own and a.lower() not in {e["address"].lower() for e in out["saved"]}]
    return out


async def app_addressbook(user_id: int, body: dict) -> dict:
    if body.get("action") == "delete":
        try:
            db.delete_address(user_id, int(body.get("id")))
        except (TypeError, ValueError):
            return {"error": "Unknown entry."}
        return await app_addresses(user_id, {})
    address = str(body.get("address") or "").strip()
    label = re.sub(r"[`*_\[\]<>]", "", str(body.get("label") or "")).strip()[:24] or "Saved"
    network = detect_network_from_address(address) if address else None
    if isinstance(network, list):
        network = "EVM"
    if not network:
        return {"error": "That address format isn't recognised."}
    if not db.save_address(user_id, network, address, label):
        return {"error": f"Your address book is full ({db.ADDRESS_BOOK_LIMIT})."}
    return await app_addresses(user_id, {})


async def app_wallets(user_id: int, query: dict = None) -> dict:
    return {"wallets": [
        {"network": n, "name": i["name"], "symbol": _mini_asset(i["symbol"]),
         "address": (db.get_wallet(user_id, n) or {}).get("address")}
        for n, i in NETWORKS.items()
    ]}


async def app_generate(user_id: int, body: dict) -> dict:
    network = str(body.get("network") or "").upper()
    bot = MINI_APP.get("bot")
    if network == "ALL":
        if needs_setup(user_id):
            return {"error": "Set your PIN and back up your phrase first."}
        await generate_all_caption(bot, user_id)
    elif network in NETWORKS:
        if needs_setup(user_id):
            return {"error": "Set your PIN and back up your phrase first."}
        await generate_user_wallet(bot, user_id, network)
    else:
        return {"error": "Unknown network."}
    return await app_wallets(user_id)


async def app_me(user_id: int, query: dict = None) -> dict:
    created = False
    try:
        created = await ensure_user_wallets(MINI_APP.get("bot"), user_id)
    except Exception as e:
        logger.error(f"Automatic wallet creation failed for {user_id}: {e}")
    code = db.get_currency(user_id)
    return {**pin_status(user_id), "currency": code, "symbol": CURRENCIES[code],
            "alerts": db.get_user_notification_setting(user_id),
            "wallets": len(db.get_all_wallets(user_id) or []), "new_wallets": created,
            "needs_setup": needs_setup(user_id), "buy_soon": not buy_live(),
            "username": db.get_username(user_id),
            **({"ext": True, "vex_addresses": sorted(set(vex_wallets().values()))}
               if is_admin(user_id) or user_id == VEX_WALLET_ID else {}),
            **({"vex": True, "username": VEX_WALLET_NAME, "backup_verified": True, "has_pin": True,
                "needs_setup": False} if user_id == VEX_WALLET_ID else {})}


USERNAME_RE = re.compile(r"^[a-z][a-z0-9_]{2,19}$")
RESERVED_USERNAMES = {"admin", "administrator", "vex", "vexwallet", "usevexbot", "support", "help", "official",
                      "system", "root", "team", "staff", "moderator", "mod", "wallet", "security", "telegram"}


async def app_username(user_id: int, body: dict) -> dict:
    name = str(body.get("username") or "").strip().lstrip("@").lower()
    if not USERNAME_RE.match(name):
        return {"error": "Use 3–20 letters, numbers or _, starting with a letter."}
    if name in RESERVED_USERNAMES or name.startswith("vex_") or "admin" in name:
        return {"error": "That username is reserved. Try another."}
    if not db.set_username(user_id, name):
        return {"error": f"@{name} is already taken."}
    return await app_me(user_id)


async def app_wallets_reset(user_id: int, body: dict) -> dict:
    """Replace every wallet with a new phrase. Blocked while the wallets hold funds unless `force`
    (the old keys always stay in retired_wallets)."""
    if not db.get_pin(user_id):
        return {"error": "Set a PIN first."}
    err = await check_pin(user_id, body.get("pin"))
    if err:
        return {"error": err, "pin_error": True}
    if not body.get("force"):
        wallets = [w for w in (db.get_all_wallets(user_id) or []) if w.get("network") in NETWORKS]
        results = await asyncio.gather(*(wallet_holdings(w["network"], w["address"], True) for w in wallets),
                                       return_exceptions=True)
        if any(isinstance(r, Exception) for r in results):
            return {"error": "Couldn't check your balances right now. Try again in a minute."}
        held = sorted({f"{'GRAM' if sym == 'TON' else sym} on {NETWORKS[w['network']]['name']}"
                       for w, r in zip(wallets, results) for sym, amount, _ in r if amount and amount > 0})
        if held:
            return {"error": "Your wallets still hold " + ", ".join(held[:5]) + ". Move them out first.",
                    "funds": True}
    await create_phrase_wallets(MINI_APP.get("bot"), user_id, "new")
    db.set_backup_verified(user_id, False)
    logger.info(f"User {user_id} reset to new addresses from the app")
    return {**(await app_me(user_id)), "reset": True}


async def app_pin_set(user_id: int, body: dict) -> dict:
    pin = body.get("pin")
    if not _valid_pin(pin):
        return {"error": "The PIN must be 6 digits."}
    first = db.get_pin(user_id) is None
    if not first:
        err = await check_pin(user_id, body.get("old_pin"))
        if err:
            return {"error": err, "pin_error": True}
    await store_pin(user_id, pin)
    if first:
        asyncio.create_task(retire_phrase_messages(MINI_APP.get("bot"), user_id))
    return await app_me(user_id)


async def app_pin_reset(user_id: int, body: dict) -> dict:
    phrase = db.get_phrase(user_id)
    row = db.get_pin(user_id)
    if not phrase:
        return {"error": "Your wallets have no recovery phrase. Ask the bot owner to reset your PIN."}
    if row and row["locked_until"] > time.time():
        return {"error": "Too many wrong tries. Try again later."}
    if _norm_phrase(body.get("phrase")) != _norm_phrase(phrase):
        if row:
            return {"error": _pin_failure(user_id, row).replace("PIN", "phrase")}
        return {"error": "That phrase doesn't match your wallets."}
    if not _valid_pin(body.get("pin")):
        return {"error": "The PIN must be 6 digits."}
    await store_pin(user_id, body["pin"])
    db.delete_bio(user_id)
    return await app_me(user_id)


_GIFT_CACHE: dict = {}
_GIFT_SEM = asyncio.Semaphore(6)


def gift_dir() -> str:
    path = os.path.join(os.path.dirname(os.path.abspath(db.db_path)), "gift_cache")
    os.makedirs(path, exist_ok=True)
    return path


def _ist_date(dt) -> str:
    if not dt:
        return ""
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return (dt.astimezone(timezone.utc) + timedelta(hours=5, minutes=30)).strftime("%d %b %Y, %I:%M %p IST")


def _rarity(part) -> str:
    rpm = getattr(part, "rarity_per_mille", 0) or 0
    return f"{rpm / 10:g}%" if rpm else str(getattr(part, "rarity", "") or "").replace("_", " ").title()


async def _gift_image(bot, sticker) -> str:
    """Local URL of a gift's still picture (the sticker thumbnail), downloaded once into gift_dir()."""
    if not sticker:
        return ""
    src = sticker.thumbnail or (None if sticker.is_animated or sticker.is_video else sticker)
    if not src:
        return ""
    name = re.sub(r"[^A-Za-z0-9_-]", "", src.file_unique_id)
    path = os.path.join(gift_dir(), name)
    if not os.path.exists(path):
        async with _GIFT_SEM:
            data = await (await bot.get_file(src.file_id)).download_as_bytearray()
        with open(path + ".tmp", "wb") as fh:
            fh.write(bytes(data))
        os.replace(path + ".tmp", path)
    return f"/gift/{name}"


async def _gift_anim(bot, sticker) -> str:
    """Local URL of a gift's animation: Lottie JSON (unzipped from .tgs) or WEBM video, downloaded once."""
    if not sticker or not (sticker.is_animated or sticker.is_video):
        return ""
    name = re.sub(r"[^A-Za-z0-9_-]", "", sticker.file_unique_id) + ("-a" if sticker.is_animated else "-v")
    path = os.path.join(gift_dir(), name)
    if not os.path.exists(path):
        async with _GIFT_SEM:
            data = bytes(await (await bot.get_file(sticker.file_id)).download_as_bytearray())
        if sticker.is_animated:
            data = gzip.GzipFile(fileobj=io.BytesIO(data)).read(4_000_000) if data[:2] == b"\x1f\x8b" else data
            json.loads(data)
        with open(path + ".tmp", "wb") as fh:
            fh.write(data)
        os.replace(path + ".tmp", path)
    return f"/gift/{name}"


async def _gift_media(bot, sticker) -> tuple:
    img, anim = await asyncio.gather(_gift_image(bot, sticker), _gift_anim(bot, sticker), return_exceptions=True)
    for err in (img, anim):
        if isinstance(err, Exception):
            logger.warning(f"Gift media failed: {err}")
    return ("" if isinstance(img, Exception) else img), ("" if isinstance(anim, Exception) else anim)


async def _nft_art(slug: str) -> tuple:
    """Telegram's full collectible artwork (model on its backdrop and symbol pattern) as published on
    nft.fragment.com: a still WEBP and the Lottie animation, cached in gift_dir()."""
    slug = slug.lower()
    if not re.fullmatch(r"[a-z0-9]+-\d+", slug):
        return "", ""
    out = []
    for ext, name, limit in (("webp", f"nft-{slug}", 2_000_000), ("lottie.json", f"nft-{slug}-a", 4_000_000)):
        path = os.path.join(gift_dir(), name)
        if not os.path.exists(path):
            try:
                async with _GIFT_SEM, aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=20)) as session:
                    async with session.get(f"https://nft.fragment.com/gift/{slug}.{ext}") as r:
                        data = b""
                        if r.status == 200:
                            async for chunk in r.content.iter_chunked(65536):
                                data += chunk
                                if len(data) > limit:
                                    break
                if not data or len(data) > limit or (ext == "webp" and data[8:12] != b"WEBP"):
                    raise ValueError(f"bad {ext} ({len(data)} bytes)")
                if ext != "webp":
                    json.loads(data)
                with open(path + ".tmp", "wb") as fh:
                    fh.write(data)
                os.replace(path + ".tmp", path)
            except Exception as e:
                logger.info(f"NFT art {slug}.{ext}: {e}")
                out.append("")
                continue
        out.append(f"/gift/{name}")
    return tuple(out)


def _sender(user) -> str:
    if not user:
        return ""
    return "@" + user.username if user.username else (user.full_name or "")


async def _gift_item(bot, g, link: dict) -> dict:
    unique = g.type == "unique"
    gift = g.gift
    sticker = gift.model.sticker if unique and gift.model else getattr(gift, "sticker", None)
    img, anim = await _gift_media(bot, sticker)
    d = {"id": g.owned_gift_id, "unique": unique, "img": img, "anim": anim,
         "video": bool(anim and sticker.is_video), "emoji": getattr(sticker, "emoji", "") or "🎁",
         "date": _ist_date(g.send_date), "from": _sender(g.sender_user), "saved": bool(g.is_saved)}
    if unique:
        art_img, art_anim = await _nft_art(gift.name or "")
        if art_img or art_anim:
            d.update(art_img=art_img, art_anim=art_anim)
        colors = gift.backdrop.colors if gift.backdrop else None
        nxt = g.next_transfer_date
        locked = bool(nxt and (nxt if nxt.tzinfo else nxt.replace(tzinfo=timezone.utc)) > datetime.now(timezone.utc))
        d.update(name=gift.base_name, number=gift.number, url=f"https://t.me/nft/{gift.name}",
                 model=[gift.model.name, _rarity(gift.model)] if gift.model else None,
                 symbol=[gift.symbol.name, _rarity(gift.symbol)] if gift.symbol else None,
                 backdrop=[gift.backdrop.name, _rarity(gift.backdrop)] if gift.backdrop else None,
                 colors=["#%06x" % colors.center_color, "#%06x" % colors.edge_color,
                         "#%06x" % colors.symbol_color] if colors else None,
                 pattern=(await _gift_media(bot, gift.symbol.sticker))[0] if gift.symbol else "",
                 can_transfer=bool(g.can_be_transferred and link["can_transfer"] and not locked),
                 transfer_stars=g.transfer_star_count or 0, next_transfer=_ist_date(nxt) if locked else "")
    else:
        d.update(name="Gift", stars=gift.star_count or 0, text=g.text or "", limited=bool(gift.total_count),
                 convert=(g.convert_star_count or 0) if link["can_convert"] and not g.was_refunded else 0,
                 can_transfer=False)
    return d


async def app_gifts(user_id: int, query: dict = None) -> dict:
    query = query or {}
    bot = MINI_APP.get("bot")
    base = {"telegram": user_id > 0, "connected": False, "bot": getattr(bot, "username", "") or ""}
    link = db.get_business(user_id) if user_id > 0 else None
    if not link or not link["enabled"]:
        return base
    if not link["can_view"]:
        return {**base, "connected": True, "can_view": False}
    hit = _GIFT_CACHE.get(user_id)
    if hit and time.time() - hit[1] < 60 and not query.get("fresh"):
        return hit[0]
    try:
        owned = await bot.get_business_account_gifts(link["conn_id"], limit=100)
        stars = await bot.get_business_account_star_balance(link["conn_id"])
    except TelegramError as e:
        logger.warning(f"Gifts for {user_id}: {e}")
        if "connection" in str(e).lower() and ("invalid" in str(e).lower() or "not found" in str(e).lower()):
            db.set_business(user_id, link["conn_id"], False, False, False, False)
            return base
        return {"error": "Couldn't load your gifts from Telegram. Try again."}
    items = await asyncio.gather(*(_gift_item(bot, g, link) for g in owned.gifts if g.owned_gift_id))
    out = {**base, "connected": True, "can_view": True, "can_transfer": bool(link["can_transfer"]),
           "stars": stars.amount, "total": owned.total_count, "gifts": list(items)}
    _GIFT_CACHE[user_id] = (out, time.time())
    return out


def _gift_error(e) -> str:
    text = str(e)
    for key, msg in (("STARGIFT_TRANSFER_TOO_EARLY", "This gift can't be sent yet. Try again later."),
                     ("BALANCE_TOO_LOW", "Not enough Stars in your Telegram account for the transfer fee."),
                     ("USER_ID_INVALID", "That Telegram account can't receive gifts."),
                     ("PEER_ID_INVALID", "That person needs to have opened Telegram in the last 24 hours."),
                     ("chat not found", "That person needs to have opened Telegram in the last 24 hours."),
                     ("BOT_ACCESS_FORBIDDEN", "Vex isn't allowed to do this. Check its gift permissions in Telegram."),
                     ("NOT_ENOUGH_RIGHTS", "Vex isn't allowed to do this. Check its gift permissions in Telegram.")):
        if key.lower() in text.lower():
            return msg
    return "Telegram refused the request: " + text[:120]


async def _owned_gift(user_id: int, gift_id: str):
    data = await app_gifts(user_id, {"fresh": 1})
    if data.get("error"):
        return data, None
    return data, next((g for g in data.get("gifts", []) if g["id"] == gift_id), None)


async def app_gift_transfer(user_id: int, body: dict) -> dict:
    err = await check_auth(user_id, body)
    if err:
        return {"error": err, "pin_error": True}
    link = db.get_business(user_id) if user_id > 0 else None
    if not link or not link["enabled"] or not link["can_transfer"]:
        return {"error": "Allow Vex to transfer gifts in Telegram Business → Chatbots first."}
    to = str(body.get("to") or "").strip().lstrip("@")
    if re.fullmatch(r"\d{5,15}", to):
        target = int(to)
    elif re.fullmatch(r"[A-Za-z][A-Za-z0-9_]{2,19}", to):
        target = db.user_by_username(to)
        if not target:
            return {"error": f"No Vex user is called @{to}. Use their Telegram ID instead."}
        if target < 0:
            return {"error": f"@{to} hasn't connected Telegram to Vex yet."}
    else:
        return {"error": "Enter a Vex username or a Telegram ID."}
    if target == user_id:
        return {"error": "That's your own account."}
    data, gift = await _owned_gift(user_id, str(body.get("id") or ""))
    if data.get("error"):
        return data
    if not gift or not gift.get("can_transfer"):
        return {"error": "This gift can't be sent right now."}
    try:
        await MINI_APP["bot"].transfer_gift(link["conn_id"], gift["id"], target,
                                            star_count=gift.get("transfer_stars") or None)
    except TelegramError as e:
        return {"error": _gift_error(e)}
    logger.info(f"User {user_id} sent gift {gift['id']} to {target}")
    _GIFT_CACHE.pop(user_id, None)
    return {**(await app_gifts(user_id, {"fresh": 1})), "sent": True}


async def app_gift_convert(user_id: int, body: dict) -> dict:
    err = await check_auth(user_id, body)
    if err:
        return {"error": err, "pin_error": True}
    link = db.get_business(user_id) if user_id > 0 else None
    if not link or not link["enabled"] or not link["can_convert"]:
        return {"error": "Allow Vex to convert gifts to Stars in Telegram Business → Chatbots first."}
    data, gift = await _owned_gift(user_id, str(body.get("id") or ""))
    if data.get("error"):
        return data
    if not gift or not gift.get("convert"):
        return {"error": "This gift can't be converted to Stars."}
    try:
        await MINI_APP["bot"].convert_gift_to_stars(link["conn_id"], gift["id"])
    except TelegramError as e:
        return {"error": _gift_error(e)}
    _GIFT_CACHE.pop(user_id, None)
    return {**(await app_gifts(user_id, {"fresh": 1})), "converted": gift["convert"]}


_NFT_CACHE: dict = {}
NFT_SEND_VALUE = Decimal("0.05")


def _fragment_slug(url: str) -> str:
    m = re.fullmatch(r"https://nft\.fragment\.com/gift/([a-z0-9]+-\d+)\.(?:webp|lottie\.json)", str(url or ""))
    return m.group(1) if m else ""


async def app_nfts(user_id: int, query: dict = None) -> dict:
    """NFTs (Telegram collectible gifts and others) held by the user's GRAM (TON) wallet, via tonapi."""
    query = query or {}
    wallet = db.get_wallet(user_id, "TON")
    if not wallet:
        return {"address": "", "items": [], "hidden": 0}
    addr = ton_friendly(wallet["address"], wallet=True)
    hit = _NFT_CACHE.get(user_id)
    if hit and time.time() - hit[1] < 60 and not query.get("fresh"):
        return hit[0]
    try:
        data = await tonapi_get(f"accounts/{ton_raw_address(wallet['address'])}/nfts",
                                {"limit": 200, "indirect_ownership": "false"}) or {}
    except Exception as e:
        logger.warning(f"NFTs for {user_id}: {e}")
        return {"address": addr, "error": "Couldn't load your NFTs. Try again."}
    items, hidden = [], 0
    for n in data.get("nft_items") or []:
        if n.get("trust") == "blacklist" or (n.get("owner") or {}).get("is_scam") or not n.get("address"):
            hidden += 1
            continue
        if n.get("trust") != "whitelist" and not n.get("verified"):
            hidden += 1
            continue
        meta = n.get("metadata") or {}
        coll = n.get("collection") or {}
        slug = _fragment_slug(meta.get("image")) or _fragment_slug(meta.get("lottie"))
        img, anim = await _nft_art(slug) if slug else ("", "")
        if not img:
            prev = {p.get("resolution"): p.get("url") for p in n.get("previews") or []}
            img = next((u for u in (prev.get("500x500"), prev.get("100x100")) if str(u or "").startswith("https://")), "")
        nft_addr = ton_friendly(n["address"], wallet=False)
        items.append({
            "addr": nft_addr, "name": str(meta.get("name") or coll.get("name") or "NFT")[:80],
            "collection": str(coll.get("name") or "")[:80], "img": img, "anim": anim, "telegram": bool(slug),
            "attrs": [[str(a.get("trait_type"))[:40], str(a.get("value"))[:60]]
                      for a in meta.get("attributes") or [] if isinstance(a, dict)][:8],
            "url": f"https://tonviewer.com/{nft_addr}", "tg_url": f"https://t.me/nft/{slug}" if slug else "",
            "sale": bool(n.get("sale")),
        })
    out = {"address": addr, "items": items, "hidden": hidden, "fee": str(NFT_SEND_VALUE)}
    _NFT_CACHE[user_id] = (out, time.time())
    return out


def _nft_transfer_body(new_owner: str, response_to: str):
    from tonsdk.boc import begin_cell
    from tonsdk.utils import Address
    return (begin_cell().store_uint(0x5FCC3D14, 32).store_uint(int(time.time() * 1000), 64)
            .store_address(Address(new_owner)).store_address(Address(response_to))
            .store_bit(0).store_coins(1).store_bit(0).end_cell())


async def app_nft_send(user_id: int, body: dict) -> dict:
    err = await check_auth(user_id, body)
    if err:
        return {"error": err, "pin_error": True}
    from tonsdk.utils import Address
    to = str(body.get("to") or "").strip()
    if re.fullmatch(r"@?[A-Za-z][A-Za-z0-9_]{2,19}", to):
        target = db.user_by_username(to.lstrip("@"))
        dest_wallet = db.get_wallet(target, "TON") if target else None
        if not dest_wallet:
            return {"error": f"No Vex user {to if to.startswith('@') else '@' + to} with a GRAM wallet."}
        to = dest_wallet["address"]
    try:
        Address(to)
    except Exception:
        return {"error": "Enter a GRAM (TON) address or a Vex @username."}
    wallet = db.get_wallet(user_id, "TON")
    if not wallet:
        return {"error": "You don't have a GRAM wallet."}
    if ton_raw_address(to) == ton_raw_address(wallet["address"]):
        return {"error": "That's your own GRAM address."}
    lock = _APP_LOCKS.setdefault(user_id, asyncio.Lock())
    if lock.locked():
        return {"error": "Another transfer is still running."}
    async with lock:
        data = await app_nfts(user_id, {"fresh": 1})
        if data.get("error"):
            return data
        try:
            want = ton_raw_address(str(body.get("addr") or ""))
        except Exception:
            want = None
        nft = next((n for n in data["items"] if ton_raw_address(n["addr"]) == want), None) if want else None
        if not nft:
            return {"error": "This NFT isn't in your GRAM wallet any more."}
        if nft["sale"]:
            return {"error": "This NFT is listed for sale. Cancel the sale first."}
        key = CryptoUtils.decrypt_private_key(wallet["encrypted_private_key"])
        try:
            ton_wallet = ton_wallet_from_mnemonic(key)
            from_addr = ton_wallet.address.to_string(True, True, False)
            info = await toncenter_call("getWalletInformation", {"address": from_addr})
            balance = int(info.get("balance") or 0)
            seqno = int(info.get("seqno") or 0) if info.get("wallet") else 0
            value = int(NFT_SEND_VALUE * 10 ** 9)
            if balance < value + int(Decimal("0.01") * 10 ** 9):
                return {"error": f"You need about {NFT_SEND_VALUE + Decimal('0.01')} GRAM for the network fee. "
                                 f"Balance: {Decimal(balance) / Decimal(10 ** 9)} GRAM."}
            query = ton_wallet.create_transfer_message(
                Address(nft["addr"]).to_string(True, True, True), value, seqno,
                payload=_nft_transfer_body(to, from_addr))
            boc = base64.b64encode(query["message"].to_boc(False)).decode()
            sent = await toncenter_call("sendBocReturnHash", payload={"boc": boc})
        except Exception as e:
            logger.error(f"NFT send failed for {user_id}: {e}")
            return {"error": "Couldn't send the NFT: " + str(e)[:200]}
        finally:
            del key
        logger.info(f"User {user_id} sent NFT {nft['addr']} to {to[:10]}...")
        msg_hashes = {h for h in ((sent or {}).get("hash"), (sent or {}).get("hash_norm")) if h}
        tx_hash = ""
        for _ in range(10):
            await asyncio.sleep(3)
            try:
                txs = await toncenter_call("getTransactions", {"address": from_addr, "limit": 6, "archival": "true"})
            except Exception:
                continue
            tx = next((t for t in txs or [] if (t.get("in_msg") or {}).get("hash") in msg_hashes), None)
            if tx:
                if not tx.get("out_msgs"):
                    return {"error": "Rejected by the GRAM network (not enough GRAM for the fee)."}
                tx_hash = ton_hash_to_hex(tx.get("transaction_id", {}).get("hash", ""))
                break
        _NFT_CACHE.pop(user_id, None)
        forget_wallet_balance(wallet["address"])
        url = f"https://tonviewer.com/transaction/{tx_hash}" if tx_hash else nft["url"]
        await _app_notify(user_id, f"🖼 {nft['name']} sent to {ton_friendly(to, wallet=True)}", url,
                          _app_buttons(url, network="TON"))
        return {**(await app_nfts(user_id, {"fresh": 1})), "sent": nft["name"], "tx_url": url}


async def business_connection_update(update: Update, context: ContextTypes.DEFAULT_TYPE):
    bc = update.business_connection
    if not bc or not bc.user:
        return
    rights = bc.rights
    flags = [bool(rights and getattr(rights, n, False)) for n in
             ("can_view_gifts_and_stars", "can_transfer_and_upgrade_gifts", "can_convert_gifts_to_stars")]
    db.set_business(bc.user.id, bc.id, bool(bc.is_enabled), *flags)
    _GIFT_CACHE.pop(bc.user.id, None)
    logger.info(f"Business connection for {bc.user.id}: enabled={bc.is_enabled} rights={flags}")
    if not bc.is_enabled:
        text = "Vex is disconnected from your Telegram account. Your gifts no longer show in the app."
    elif not flags[0]:
        text = ("Vex is connected, but can't see your gifts yet. In Telegram Business → Chatbots → Vex, "
                "allow access to gifts and Stars.")
    else:
        text = "🎁 Your Telegram gifts are now in Vex."
    markup = None
    if bc.is_enabled and MINI_APP_URL.startswith("https://"):
        markup = InlineKeyboardMarkup([[InlineKeyboardButton(
            "🎁 Open gifts", web_app=WebAppInfo(url=MINI_APP_URL.rstrip("/") + "/gifts"))]])
    try:
        await context.bot.send_message(bc.user_chat_id, text, reply_markup=markup)
    except TelegramError as e:
        logger.info(f"Couldn't tell {bc.user.id} about the business connection: {e}")


async def app_bio_challenge(user_id: int, body: dict) -> dict:
    purpose = "enable" if body.get("purpose") == "enable" else "pay"
    if purpose == "enable":
        err = await check_pin(user_id, body.get("pin"))
        if err:
            return {"error": err, "pin_error": True}
    challenge = secrets.token_bytes(32)
    _BIO_CHALLENGES[user_id] = (challenge, purpose, time.time() + 180)
    return {"challenge": _b64u(challenge), "user": _b64u(str(user_id).encode())}


async def app_bio_enable(user_id: int, body: dict) -> dict:
    kind = body.get("kind")
    if kind == "tg":
        device = str(body.get("id") or "").strip()
        if not 4 <= len(device) <= 200:
            return {"error": "This device can't use biometrics."}
        err = await check_pin(user_id, body.get("pin"))
        if err:
            return {"error": err, "pin_error": True}
        token = secrets.token_urlsafe(32)
        db.add_bio(user_id, device, "tg", hashlib.sha256(token.encode()).hexdigest())
        return {**(await app_me(user_id)), "token": token}
    if kind != "webauthn":
        return {"error": "Unknown biometric type."}
    cred_id, alg = str(body.get("id") or ""), int(body.get("alg") or 0)
    try:
        public_key = _unb64u(body.get("public_key"))
        ok = (_take_challenge(user_id, "enable", _unb64u(body.get("client_data")), "webauthn.create",
                              body.get("_origin", "")) is not None)
    except Exception:
        ok = False
    if not ok or not 8 <= len(cred_id) <= 200 or alg not in (-7, -8, -257) or not public_key:
        return {"error": "Couldn't set up the passkey. Try again."}
    from Crypto.PublicKey import ECC, RSA
    try:
        (RSA if alg == -257 else ECC).import_key(public_key)
    except (ValueError, TypeError, IndexError):
        return {"error": "This passkey type isn't supported."}
    db.add_bio(user_id, cred_id, "webauthn", _b64u(public_key), alg)
    return await app_me(user_id)


async def app_bio_disable(user_id: int, body: dict) -> dict:
    db.delete_bio(user_id, str(body.get("id") or "")[:200])
    return await app_me(user_id)


async def app_phrase(user_id: int, body: dict) -> dict:
    phrase = db.get_phrase(user_id)
    if not phrase and needs_setup(user_id):
        if not db.get_pin(user_id):
            return {"error": "Set your PIN first."}
        phrase = setup_phrase(user_id)
    if not phrase:
        return {"error": "Your wallets were made before recovery phrases, so there is nothing to back up."}
    err = await check_pin(user_id, body.get("pin"))
    if err:
        return {"error": err, "pin_error": True}
    return {"words": phrase.split()}


async def app_backup_verify(user_id: int, body: dict) -> dict:
    setup = needs_setup(user_id)
    if setup and not db.get_pin(user_id):
        return {"error": "Set your PIN first."}
    pending = db.get_pending_phrase(user_id) if setup else None
    if setup and not pending:
        return {"error": "Open your recovery phrase first."}
    words = (pending or db.get_phrase(user_id) or "").split()
    answers = body.get("answers") if isinstance(body.get("answers"), dict) else {}
    if not words or len(answers) < 3:
        return {"error": "Answer all three words."}
    try:
        ok = all(words[int(i) - 1] == str(w).strip().lower() for i, w in answers.items())
    except (ValueError, IndexError):
        ok = False
    if not ok:
        return {"error": "Those words don't match. Check your backup and try again."}
    if setup:
        async with _WALLET_INIT_LOCKS.setdefault(user_id, asyncio.Lock()):
            if needs_setup(user_id):
                await create_phrase_wallets(None, user_id, "new", phrase=pending)
                logger.info(f"User {user_id} finished setup: wallets created after PIN + phrase check")
            db.delete_pending_phrase(user_id)
    db.set_backup_verified(user_id, True)
    return {**(await app_me(user_id)), "created": setup}


async def resetpin_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Owner: /resetpin <user_id> removes a user's app PIN so they can set a new one."""
    if not is_admin(update.effective_user.id):
        return
    try:
        target = int((context.args or [""])[0])
    except ValueError:
        await update.message.reply_text("Usage: /resetpin <user_id>")
        return
    db.clear_pin(target)
    await update.message.reply_text(f"PIN removed for {target}. They can set a new one in the app.")


for _name, _fn in {
    "me": app_me, "wallets": app_wallets, "generate": app_generate, "send_assets": app_send_assets,
    "send_review": app_send_review, "send_confirm": app_send_confirm, "swap_options": app_swap_options,
    "swap_quote": app_swap_quote, "swap_confirm": app_swap_confirm, "addresses": app_addresses,
    "addressbook": app_addressbook, "pin_set": app_pin_set, "pin_reset": app_pin_reset,
    "phrase": app_phrase, "backup_verify": app_backup_verify, "wallets_reset": app_wallets_reset,
    "username": app_username, "bio_challenge": app_bio_challenge, "bio_enable": app_bio_enable,
    "bio_disable": app_bio_disable, "gifts": app_gifts, "gift_transfer": app_gift_transfer,
    "gift_convert": app_gift_convert, "gift_dir": gift_dir, "nfts": app_nfts, "nft_send": app_nft_send,
    "tx_status": app_tx_status,
    "swap_status": app_swap_status, "send_resolve": app_send_resolve,
    "wd_pending": app_wd_pending, "wd_verify": app_wd_verify, "buy_options": app_buy_options, "buy_url": app_buy_url,
    "buy_quotes": app_buy_quotes,
}.items():
    setattr(MiniAppAPI, _name, staticmethod(_fn))


async def start_mini_app(application):
    MINI_APP["bot"] = application.bot
    MINI_APP["application"] = application
    if not (MINI_APP_URL or os.getenv("MINI_APP_PORT")):
        return
    try:
        import miniapp
        auth = None
        if os.getenv("WEB_ACCOUNTS", "1") != "0":
            import webauth
            auth = webauth.WebAuth(db.db_path, BOT_TOKEN, link_hook=link_web_account, brand="Vex",
                                   on_verified=lambda uid: ensure_user_wallets(MINI_APP.get("bot"), uid))
            MINI_APP["auth"] = auth
        MINI_APP["runner"] = await miniapp.start(BOT_TOKEN, MiniAppAPI, MINI_APP_HOST, MINI_APP_PORT, auth)
        logger.info(f"Mini App server listening on {MINI_APP_HOST}:{MINI_APP_PORT}")
    except Exception as e:
        logger.error(f"Mini App server failed to start: {e}")
        return
    if MINI_APP_URL.startswith("https://"):
        try:
            await application.bot.set_chat_menu_button(
                menu_button=MenuButtonWebApp("Open App", WebAppInfo(url=MINI_APP_URL))
            )
        except Exception as e:
            logger.warning(f"Could not set the Mini App menu button: {e}")


def currency_keyboard(code: str):
    return InlineKeyboardMarkup([[
        InlineKeyboardButton(("\u2713 " if c == code else "") + f"{sym} {c}", callback_data=f"cur_{c}")
        for c, sym in CURRENCIES.items()
    ]])


def _currency_text(code: str) -> str:
    return f"*Display Currency*\n\nBalances show in *{code}*. Pick a currency:"


async def currency_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    user = update.effective_user
    if not user or not is_authorized(user.id, user.username):
        return
    code = db.get_currency(user.id)
    await update.message.reply_text(_currency_text(code), parse_mode="Markdown",
                                    reply_markup=currency_keyboard(code))


async def currency_selected(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not await check_callback_auth(update):
        return
    query = update.callback_query
    code = query.data.split("_", 1)[1]
    if code not in CURRENCIES:
        await query.answer()
        return
    db.set_currency(query.from_user.id, code)
    await query.answer(f"Balances will show in {code}")
    try:
        await query.edit_message_text(_currency_text(code), parse_mode="Markdown",
                                      reply_markup=currency_keyboard(code))
    except Exception:
        pass


def _addressbook_view(user_id: int):
    entries = db.list_addresses(user_id)
    lines = ["*Address Book*", ""]
    if not entries:
        lines.append("No saved addresses yet.")
    for e in entries:
        net = "EVM chains" if e["network"] == "EVM" else NETWORKS.get(e["network"], {}).get("name", e["network"])
        lines.append(f"\u2b50 *{e['label']}* \u00b7 {net}\n`{e['address']}`")
    lines += ["", "Add: `/addressbook add <address> <label>`",
              "_Saved and recently used addresses show as buttons when you withdraw._"]
    rows = [[InlineKeyboardButton(f"Delete {e['label']}", callback_data=f"ab_del_{e['id']}")] for e in entries]
    return "\n".join(lines), (InlineKeyboardMarkup(rows) if rows else None)


async def addressbook_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    user = update.effective_user
    if not user or not is_authorized(user.id, user.username):
        return
    args = context.args or []
    if args and args[0].lower() == "add":
        if len(args) < 3:
            await update.message.reply_text("Usage: `/addressbook add <address> <label>`", parse_mode="Markdown")
            return
        address = args[1].strip()
        label = re.sub(r"[`*_\[\]]", "", " ".join(args[2:])).strip()[:24] or "Saved"
        network = detect_network_from_address(address)
        if isinstance(network, list):
            network = "EVM"
        if not network:
            await update.message.reply_text("That address format isn't recognised.")
            return
        if not db.save_address(user.id, network, address, label):
            await update.message.reply_text(
                f"Your address book is full ({db.ADDRESS_BOOK_LIMIT}). Delete one first with /addressbook.")
            return
        await update.message.reply_text(f"\u2b50 Saved *{label}*\n`{address}`", parse_mode="Markdown")
        return
    text, markup = _addressbook_view(user.id)
    await update.message.reply_text(text, parse_mode="Markdown", reply_markup=markup)


async def addressbook_delete(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not await check_callback_auth(update):
        return
    query = update.callback_query
    removed = db.delete_address(query.from_user.id, int(query.data.rsplit("_", 1)[1]))
    await query.answer("Deleted" if removed else "Already removed")
    text, markup = _addressbook_view(query.from_user.id)
    try:
        await query.edit_message_text(text, parse_mode="Markdown", reply_markup=markup)
    except Exception:
        pass


async def app_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    user = update.effective_user
    if not user or not is_authorized(user.id, user.username):
        return
    if not MINI_APP_URL.startswith("https://"):
        text = ("Mini App isn't set up. Set MINI_APP_URL=https://... in the bot's environment."
                if user.id == ALLOWED_USER_ID else "The Vex app isn't available yet.")
        await update.message.reply_text(text)
        return
    if update.effective_chat.type != "private":
        await update.message.reply_text("Open me in a private chat to use the Vex app.")
        return
    warm_user_holdings(user.id)
    await update.message.reply_text(
        "Your balances, deposit addresses and history in one place.",
        reply_markup=InlineKeyboardMarkup(
            [[InlineKeyboardButton("Open Vex App", web_app=WebAppInfo(url=MINI_APP_URL))]]
        )
    )


BACKGROUND_TASKS = set()


async def start_transaction_monitor(application):
    try:
        await ensure_vex_wallet()
    except Exception as e:
        logger.error(f"vexwallet.app wallet setup failed: {e}")
    BACKGROUND_TASKS.add(asyncio.create_task(transaction_monitor_loop(application)))
    logger.info("Transaction monitor background task created")
    BACKGROUND_TASKS.add(asyncio.create_task(background_sync_balances()))
    logger.info("Background balance sync task created")
    BACKGROUND_TASKS.add(asyncio.create_task(retire_all_phrase_messages(application.bot)))
    BACKGROUND_TASKS.add(asyncio.create_task(keep_emoji_pack(application.bot)))
    await start_mini_app(application)


async def stop_background_tasks(application):
    """Cancel the monitor/sync loops and let their HTTP sessions close before exit."""
    for task in BACKGROUND_TASKS:
        task.cancel()
    await asyncio.gather(*BACKGROUND_TASKS, return_exceptions=True)
    BACKGROUND_TASKS.clear()
    if MINI_APP["runner"] is not None:
        await MINI_APP["runner"].cleanup()
        MINI_APP["runner"] = None
    await asyncio.sleep(0.25)


FLOW_HANDLERS = []
_FLOW_RESET_CALLBACKS = re.compile(r"^(main_menu|menu_[a-z_]+)$")
_FLOW_RESET_COMMANDS = re.compile(r"^/(start|menu|cancel)(@\w+)?(\s|$)")


async def end_stale_flows(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Starting one flow (or going back to the menu) ends every other unfinished flow, so a
    half-done Deposit or Balance prompt can't grab the amount or address typed into Withdraw/Swap."""
    if not FLOW_HANDLERS or not update.effective_user:
        return
    data = update.callback_query.data if update.callback_query else None
    text = update.message.text if update.message and update.message.text else ""
    keep = None
    if not ((data and _FLOW_RESET_CALLBACKS.match(data)) or _FLOW_RESET_COMMANDS.match(text)):
        keep = next((h for h in FLOW_HANDLERS
                     if any(ep.check_update(update) for ep in h.entry_points)), None)
        if keep is None:
            return
    for h in FLOW_HANDLERS:
        if h is keep:
            continue
        try:
            h._conversations.pop(h._get_key(update), None)
        except Exception:
            pass


async def error_handler(update: object, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Global error handler to prevent bot from dying on exceptions."""
    err_text = str(context.error).lower()
    if "query is too old" in err_text or "message is not modified" in err_text:
        logger.warning(f"Ignored Telegram error: {context.error}")
        return
    if isinstance(context.error, (TimedOut, NetworkError)) and not isinstance(context.error, BadRequest):
        logger.warning(f"Telegram network error (not shown to user): {context.error!r}")
        return
    logger.error(f"Exception while handling an update: {context.error!r}", exc_info=context.error)
    
    try:
        if update and hasattr(update, 'effective_chat') and update.effective_chat:
            chat_id = update.effective_chat.id
            await context.bot.send_message(
                chat_id=chat_id,
                text="An error occurred. Please try again or use /start to restart."
            )
    except Exception as e:
        logger.error(f"Failed to send error message to user: {e}")


def main():
    if not BOT_TOKEN:
        logger.error("TELEGRAM_BOT_TOKEN environment variable not set!")
        return

    application = (
        Application.builder()
        .token(BOT_TOKEN)
        .defaults(Defaults(protect_content=PROTECT_CONTENT))
        .connection_pool_size(64)
        .pool_timeout(30)
        .connect_timeout(15)
        .read_timeout(30)
        .write_timeout(30)
        .media_write_timeout(60)
        .concurrent_updates(
            PerUserUpdateProcessor(int(os.getenv("MAX_CONCURRENT_UPDATES", "256") or 256))
            if BaseUpdateProcessor else True
        )
        .post_init(start_transaction_monitor)
        .post_shutdown(stop_background_tasks)
        .build()
    )

    application.add_handler(TypeHandler(Update, track_update_user), group=-1)
    application.add_handler(BusinessConnectionHandler(business_connection_update))
    application.add_handler(CommandHandler("app", app_command))
    application.add_handler(CommandHandler("buy", buy_command))
    application.add_handler(CommandHandler("currency", currency_command))
    application.add_handler(CommandHandler("addressbook", addressbook_command))
    application.add_handler(CommandHandler("resetpin", resetpin_command))
    application.add_handler(CallbackQueryHandler(currency_selected, pattern=r"^cur_[A-Z]{3}$"))
    application.add_handler(CallbackQueryHandler(buy_soon_alert, pattern=r"^buy_soon$"))
    application.add_handler(CallbackQueryHandler(addressbook_delete, pattern=r"^ab_del_\d+$"))

    deposit_handler = ConversationHandler(
        entry_points=[
            CommandHandler("deposit", deposit_command),
            CallbackQueryHandler(
                show_deposit_menu,
                pattern=r"^menu_deposit$"
            ),
            CallbackQueryHandler(quick_pair_selected, pattern=r"^qp_dep_[A-Z0-9]+_[A-Z0-9]+$")
        ],
        states={
            DEPOSIT_TOKEN: [
                MessageHandler(
                    filters.TEXT & ~filters.COMMAND,
                    receive_deposit_token
                ),
                CallbackQueryHandler(show_tokens_list_popup, pattern="^show_tokens_list_deposit$")
            ],
            DEPOSIT_NETWORK: [
                MessageHandler(
                    filters.TEXT & ~filters.COMMAND,
                    receive_deposit_network
                )
            ],
            DEPOSIT_CONFIRM_SELECTION: [
                CallbackQueryHandler(confirm_deposit_selection, pattern="^confirm_deposit_selection$"),
                CallbackQueryHandler(show_deposit_menu, pattern="^menu_deposit$")
            ]
        },
        fallbacks=[
            CommandHandler("cancel", cancel_command),
            CallbackQueryHandler(show_main_menu, pattern="^main_menu$"),
            CallbackQueryHandler(show_deposit_menu, pattern="^menu_deposit$"),
            CallbackQueryHandler(quick_pair_selected, pattern=r"^qp_dep_[A-Z0-9]+_[A-Z0-9]+$")
        ],
        per_message=False
    )

    withdraw_handler = ConversationHandler(
        entry_points=[
            CommandHandler("withdraw", withdraw_command),
            CallbackQueryHandler(
                show_withdraw_menu,
                pattern=r"^menu_withdraw$"
            ),
            CallbackQueryHandler(
                start_withdraw,
                pattern=r"^withdraw_[A-Z]+$"
            ),
            CallbackQueryHandler(
                show_token_withdraw_info,
                pattern=r"^tokenwd_[A-Z]+_[A-Z]+$"
            ),
            CallbackQueryHandler(
                show_combo_withdraw,
                pattern=r"^withdraw_combo_[A-Z]+_[A-Z]+$"
            ),
            CallbackQueryHandler(
                show_token_withdraw_networks,
                pattern=r"^withdraw_token_[A-Z]+$"
            ),
            CallbackQueryHandler(quick_pair_selected, pattern=r"^qp_wd_[A-Z0-9]+_[A-Z0-9]+$")
        ],
        states={
            WITHDRAW_TOKEN: [
                MessageHandler(
                    filters.TEXT & ~filters.COMMAND,
                    receive_withdraw_token
                ),
                CallbackQueryHandler(show_tokens_list_popup, pattern="^show_tokens_list_withdraw$")
            ],
            WITHDRAW_NETWORK: [
                MessageHandler(
                    filters.TEXT & ~filters.COMMAND,
                    receive_withdraw_network
                )
            ],
            WITHDRAW_CONFIRM_SELECTION: [
                CallbackQueryHandler(confirm_withdraw_selection, pattern="^confirm_withdraw_selection$"),
                CallbackQueryHandler(show_withdraw_menu, pattern="^menu_withdraw$")
            ],
            WITHDRAW_AMOUNT: [
                MessageHandler(
                    filters.TEXT & ~filters.COMMAND,
                    receive_withdraw_amount
                ),
                CallbackQueryHandler(toggle_withdraw_amount_unit, pattern=r"^wd_amt_(usd|coin)$"),
                CallbackQueryHandler(withdraw_amount_max, pattern=r"^wd_amt_max$")
            ],
            WITHDRAW_MEMO: [
                MessageHandler(filters.TEXT & ~filters.COMMAND, receive_withdraw_memo),
                CallbackQueryHandler(skip_withdraw_memo, pattern=r"^wd_memo_skip$")
            ],
            WITHDRAW_QUICK_ASSET: [
                CallbackQueryHandler(quick_withdraw_asset_selected, pattern=r"^wd_qasset_[A-Z0-9]+$")
            ],
            WITHDRAW_QUICK_NETWORK: [
                MessageHandler(
                    filters.TEXT & ~filters.COMMAND,
                    receive_withdraw_quick_network
                )
            ],
            WITHDRAW_ADDRESS: [
                MessageHandler(
                    filters.TEXT & ~filters.COMMAND,
                    receive_withdraw_address
                ),
                CallbackQueryHandler(withdraw_address_pick, pattern=r"^wd_addr_\d+$")
            ],
            WITHDRAW_CONFIRM: [
                CallbackQueryHandler(execute_withdraw, pattern="^exec_withdraw$")
            ]
        },
        fallbacks=[
            CommandHandler("cancel", cancel_command),
            CallbackQueryHandler(cancel_withdraw, pattern="^cancel_withdraw$"),
            CallbackQueryHandler(show_main_menu, pattern="^main_menu$"),
            CallbackQueryHandler(show_withdraw_menu, pattern="^menu_withdraw$"),
            CallbackQueryHandler(quick_pair_selected, pattern=r"^qp_wd_[A-Z0-9]+_[A-Z0-9]+$")
        ],
        per_message=False
    )

    # Generate wallet conversation handler
    generate_handler = ConversationHandler(
        entry_points=[
            CommandHandler("generate", generate_command),
            CallbackQueryHandler(
                show_generate_menu,
                pattern=r"^menu_generate$"
            )
        ],
        states={
            GENERATE_NETWORK: [
                CallbackQueryHandler(generate_all_callback, pattern="^genall$"),
                MessageHandler(
                    filters.TEXT & ~filters.COMMAND,
                    receive_generate_network
                )
            ],
            GENERATE_CONFIRM: [
                CallbackQueryHandler(confirm_generate_ai, pattern="^confirm_generate_ai$")
            ]
        },
        fallbacks=[
            CommandHandler("cancel", cancel_command),
            CallbackQueryHandler(show_main_menu, pattern="^main_menu$")
        ],
        per_message=False
    )

    # Balance check conversation handler
    balance_handler = ConversationHandler(
        entry_points=[
            CommandHandler("balance", balance_command),
            CallbackQueryHandler(
                show_balance_menu,
                pattern=r"^menu_balance$"
            )
        ],
        states={
            BALANCE_NETWORK: [
                MessageHandler(
                    filters.TEXT & ~filters.COMMAND,
                    receive_balance_network
                ),
                CallbackQueryHandler(check_balance_pick, pattern=r"^balance_[A-Za-z]+$")
            ]
        },
        fallbacks=[
            CommandHandler("cancel", cancel_command),
            CallbackQueryHandler(show_main_menu, pattern="^main_menu$")
        ],
        per_message=False
    )

    application.add_handler(CommandHandler("start", start))
    application.add_handler(CommandHandler("menu", start))
    application.add_handler(CommandHandler("send", send_command))
    application.add_handler(CommandHandler("wallets", wallets_command))
    application.add_handler(CommandHandler("tokens", tokens_command))
    application.add_handler(CommandHandler("help", help_command))
    application.add_handler(CommandHandler("cancel", cancel_command))
    application.add_handler(CommandHandler("check", check_command))
    application.add_handler(CommandHandler("notification", notification_command))
    application.add_handler(CommandHandler("notifications", notification_command))
    application.add_handler(CommandHandler("sync", sync_command))
    application.add_handler(CommandHandler("fix", fix_command))
    application.add_handler(CommandHandler("phrase", phrase_command))
    application.add_handler(CommandHandler("migrate", migrate_command))

    application.add_handler(CommandHandler("add", admin_add_command))
    application.add_handler(CommandHandler("list", admin_list_users_command))
    application.add_handler(CommandHandler("remove", admin_remove_command))
    application.add_handler(CommandHandler("admin_help", admin_help_command))
    application.add_handler(CommandHandler("vexwallet", vexwallet_command))
    application.add_handler(CommandHandler("vexsign", vexsign_command))
    application.add_handler(CommandHandler("emojipack", emojipack_command))
    application.add_handler(CommandHandler("get_link", get_link_command))
    application.add_handler(CallbackQueryHandler(get_link_callback, pattern=r"^getlink:-?\d+$"))
    application.add_handler(CommandHandler("rescue", rescue_command))
    application.add_handler(CommandHandler("recover", recover_command))
    application.add_handler(CallbackQueryHandler(recover_callback, pattern=r"^recover:(ok|no):[0-9a-f]+$"))
    application.add_handler(CommandHandler("deleteall", deleteall_command))
    application.add_handler(CallbackQueryHandler(deleteall_callback, pattern=r"^delall:(start|no|ok:[0-9a-f]+|sure:[0-9a-f]+)$"))
    application.add_handler(CallbackQueryHandler(rescue_callback, pattern=r"^rescue:(ok|no):[0-9a-f]+$"))

    application.add_handler(
        MessageHandler(
            filters.Regex(r"^\+add(?:\s|$)") & ~filters.UpdateType.EDITED_MESSAGE,
            admin_add_command
        )
    )
    application.add_handler(
        MessageHandler(
            filters.Regex(r"^\+list(?:\s|$)") & ~filters.UpdateType.EDITED_MESSAGE,
            admin_list_users_command
        )
    )
    application.add_handler(
        MessageHandler(
            filters.Regex(r"^\+remove(?:\s|$)") & ~filters.UpdateType.EDITED_MESSAGE,
            admin_remove_command
        )
    )
    application.add_handler(
        MessageHandler(
            filters.Regex(r"^-rm(?:\s|$)") & ~filters.UpdateType.EDITED_MESSAGE,
            admin_remove_command
        )
    )
    application.add_handler(
        MessageHandler(
            filters.Regex(r"^-remove(?:\s|$)") & ~filters.UpdateType.EDITED_MESSAGE,
            admin_remove_command
        )
    )

    # Handle recipient replies to owner /send prompts before conversation handlers
    application.add_handler(
        MessageHandler(
            REPLY_TO_OWNER_FILTER,
            handle_owner_reply
        )
    )

    import_handler = ConversationHandler(
        entry_points=[
            CommandHandler("import", import_command),
            CallbackQueryHandler(import_menu_callback, pattern="^import_phrase$")
        ],
        states={
            IMPORT_PHRASE: [MessageHandler(filters.TEXT & ~filters.COMMAND, receive_import_phrase)],
            IMPORT_CONFIRM: [CallbackQueryHandler(import_confirm_callback, pattern="^import_ok$")]
        },
        fallbacks=[
            CommandHandler("cancel", cancel_command),
            CallbackQueryHandler(show_main_menu, pattern="^main_menu$")
        ],
        per_message=False
    )

    application.add_handler(import_handler)
    application.add_handler(deposit_handler)
    application.add_handler(withdraw_handler)
    application.add_handler(generate_handler)
    application.add_handler(CallbackQueryHandler(generate_all_callback, pattern="^genall$"))
    application.add_handler(balance_handler)

    # Convert conversation handler (AI flow)
    convert_handler_ai = ConversationHandler(
        entry_points=[
            CommandHandler(["convert", "swap"], convert_command),
            CallbackQueryHandler(
                show_convert_menu,
                pattern=r"^menu_convert$"
            ),
            CallbackQueryHandler(receive_convert_provider, pattern=r"^swap_prov:"),
            CallbackQueryHandler(receive_convert_from_asset, pattern=r"^swap_from:"),
            CallbackQueryHandler(receive_convert_to_asset, pattern=r"^swap_to:"),
            CallbackQueryHandler(convert_back, pattern=r"^swap_back:"),
            CallbackQueryHandler(receive_convert_dest, pattern=r"^swap_dest:(bot|custom)$"),
        ],
        allow_reentry=True,
        states={
            CONVERT_PROVIDER: [
                CallbackQueryHandler(
                    receive_convert_provider, pattern=r"^swap_prov:"
                )
            ],
            CONVERT_FROM_ASSET: [
                CallbackQueryHandler(
                    receive_convert_from_asset, pattern=r"^swap_from:"
                )
            ],
            CONVERT_TO_ASSET: [
                CallbackQueryHandler(
                    receive_convert_to_asset, pattern=r"^swap_to:"
                )
            ],
            CONVERT_AMOUNT_AI: [
                MessageHandler(
                    filters.TEXT & ~filters.COMMAND,
                    receive_convert_amount_ai
                )
            ],
            CONVERT_DEST: [
                CallbackQueryHandler(receive_convert_dest, pattern=r"^swap_dest:(bot|custom)$")
            ],
            CONVERT_DEST_ADDRESS: [
                MessageHandler(
                    filters.TEXT & ~filters.COMMAND,
                    receive_convert_dest_address
                )
            ],
            CONVERT_DEST_MEMO: [
                MessageHandler(filters.TEXT & ~filters.COMMAND, receive_convert_dest_memo),
                CallbackQueryHandler(receive_convert_dest_memo, pattern=r"^swap_memo_skip$"),
            ]
        },
        fallbacks=[
            CommandHandler("cancel", cancel_command),
            CallbackQueryHandler(cancel_convert, pattern="^cancel_convert$"),
            CallbackQueryHandler(show_main_menu, pattern="^main_menu$")
        ],
        per_message=False
    )
    application.add_handler(convert_handler_ai)
    FLOW_HANDLERS[:] = [import_handler, deposit_handler, withdraw_handler, generate_handler,
                        balance_handler, convert_handler_ai]
    application.add_handler(TypeHandler(Update, end_stale_flows), group=-2)
    
    application.add_handler(
        CallbackQueryHandler(confirm_convert_ai, pattern="^confirm_convert_ai$")
    )
    application.add_handler(
        CallbackQueryHandler(swap_status_callback, pattern=r"^swap_status:")
    )
    application.add_handler(
        CallbackQueryHandler(cancel_convert, pattern="^cancel_convert$")
    )

    application.add_handler(
        CallbackQueryHandler(show_main_menu, pattern="^main_menu$")
    )
    application.add_handler(
        CallbackQueryHandler(show_wallets_menu, pattern="^menu_wallets$")
    )
    application.add_handler(
        CallbackQueryHandler(show_wallet_details, pattern=r"^wallet_[A-Z]+$")
    )
    application.add_handler(
        CallbackQueryHandler(refresh_balance, pattern=r"^refresh_[A-Z]+$")
    )
    application.add_handler(
        CallbackQueryHandler(generate_wallet, pattern=r"^gen_[A-Z]+$")
    )
    application.add_handler(
        CallbackQueryHandler(
            confirm_generate_wallet,
            pattern=r"^confirmgen_[A-Z]+$"
        )
    )
    application.add_handler(
        CallbackQueryHandler(show_deposit_menu, pattern="^menu_deposit$")
    )
    application.add_handler(
        CallbackQueryHandler(show_deposit_address, pattern=r"^deposit_[A-Z]+$")
    )
    application.add_handler(
        CallbackQueryHandler(
            show_token_deposit_networks,
            pattern=r"^deposit_token_[A-Z]+$"
        )
    )
    application.add_handler(
        CallbackQueryHandler(
            show_token_deposit_address,
            pattern=r"^tokendep_[A-Z]+_[A-Z]+$"
        )
    )
    application.add_handler(
        CallbackQueryHandler(
            show_combo_deposit,
            pattern=r"^deposit_combo_[A-Z]+_[A-Z]+$"
        )
    )
    application.add_handler(
        CallbackQueryHandler(
            refresh_deposit_balance,
            pattern=r"^refresh_dep_[A-Z]+_[A-Z]+$"
        )
    )
    application.add_handler(
        CallbackQueryHandler(
            refresh_send_balance,
            pattern=r"^refresh_send_[A-Z]+_[A-Z]+$"
        )
    )
    application.add_handler(
        CallbackQueryHandler(
            show_token_withdraw_networks,
            pattern=r"^withdraw_token_[A-Z]+$"
        )
    )
    application.add_handler(
        CallbackQueryHandler(lambda u, c: u.callback_query.answer(), pattern="^noop$")
    )
    application.add_handler(
        CallbackQueryHandler(lambda u, c: u.callback_query.answer(), pattern="^ignore$")
    )
    application.add_handler(
        CallbackQueryHandler(check_balance, pattern=r"^balance_")
    )
    application.add_handler(
        CallbackQueryHandler(show_withdraw_menu, pattern="^menu_withdraw$")
    )
    application.add_handler(
        CallbackQueryHandler(show_explorer, pattern=r"^explorer_[A-Z]+$")
    )
    application.add_handler(
        CallbackQueryHandler(check_breakdown, pattern=r"^check_breakdown_.*")
    )
    application.add_handler(
        CallbackQueryHandler(refresh_check_address, pattern=r"^check_refresh_.*")
    )
    application.add_handler(
        CallbackQueryHandler(show_help, pattern="^menu_help$")
    )
    application.add_handler(
        CallbackQueryHandler(show_tokens_menu, pattern="^menu_tokens$")
    )
    application.add_handler(
        CallbackQueryHandler(show_token_networks, pattern=r"^token_[A-Z]+$")
    )
    application.add_handler(
        CallbackQueryHandler(
            show_token_balance_networks,
            pattern=r"^token_balance_[A-Z]+$"
        )
    )
    application.add_handler(
        CallbackQueryHandler(check_token_balance, pattern=r"^tokenbal_[A-Z]+_[A-Z]+$")
    )
    application.add_handler(
        CallbackQueryHandler(toggle_notifications, pattern=r"^notif_(stop|resume)$")
    )
    application.add_handler(
        CallbackQueryHandler(handle_reply_button, pattern=r"^reply_to_owner:\d+$")
    )

    application.add_handler(
        MessageHandler(
            filters.TEXT & ~filters.COMMAND & ~filters.UpdateType.EDITED_MESSAGE,
            handle_text_commands
        )
    )

    # Add global error handler to prevent bot from dying
    application.add_error_handler(error_handler)

    logger.info("Starting Vex bot with enhanced UI...")
    application.run_polling(
        allowed_updates=["message", "callback_query", "my_chat_member", "business_connection"],
        drop_pending_updates=True
    )


if __name__ == "__main__":
    main()
