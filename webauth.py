"""Website accounts for Vex: email + password (email verified once with a code),
Telegram Login Widget sign-in, and linking a Telegram account to an email account.

Email-only accounts use negative user ids, so they never collide with Telegram ids."""
import asyncio
import base64
import hashlib
import hmac
import html
import json
import logging
import os
import re
import secrets
import sqlite3
import time
from urllib.parse import urlencode

import aiohttp

logger = logging.getLogger(__name__)

SESSION_COOKIE = "vex_session"
SESSION_DAYS = 30
CODE_TTL = 15 * 60
CODE_TRIES = 5
EMAIL_RE = re.compile(r"^[^@\s]{1,64}@[^@\s]+\.[A-Za-z]{2,}$")
RESEND_API = "https://api.resend.com/emails"
GOOGLE_AUTH = "https://accounts.google.com/o/oauth2/v2/auth"
GOOGLE_TOKEN = "https://oauth2.googleapis.com/token"


def _esc(value) -> str:
    return html.escape(str(value or ""), quote=True)


def _hash_secret(value: str, salt: bytes) -> str:
    return hashlib.scrypt(value.encode(), salt=salt, n=2 ** 14, r=8, p=1, dklen=32).hex()


def _sha(value: str) -> str:
    return hashlib.sha256(value.encode()).hexdigest()


def norm_email(email) -> str:
    return str(email or "").strip().lower()


def verify_login_widget(data: dict, bot_token: str, max_age: int = 24 * 3600):
    """Telegram user dict if `data` came from the Telegram Login Widget for this bot, else None."""
    if not isinstance(data, dict) or not bot_token:
        return None
    fields = {k: str(v) for k, v in data.items() if k != "hash" and v is not None}
    received = str(data.get("hash", ""))
    check = "\n".join(f"{k}={v}" for k, v in sorted(fields.items()))
    expected = hmac.new(hashlib.sha256(bot_token.encode()).digest(), check.encode(), hashlib.sha256).hexdigest()
    if not received or not hmac.compare_digest(expected, received):
        return None
    try:
        if time.time() - int(fields.get("auth_date", "0")) > max_age:
            return None
        uid = int(fields["id"])
    except (KeyError, ValueError):
        return None
    return {"id": uid, "first_name": fields.get("first_name", ""), "username": fields.get("username", "")}


class RateLimiter:
    def __init__(self):
        self._hits = {}

    def allow(self, key: str, limit: int, window: float) -> bool:
        now = time.time()
        hits = [t for t in self._hits.get(key, []) if now - t < window]
        if len(hits) >= limit:
            self._hits[key] = hits
            return False
        hits.append(now)
        self._hits[key] = hits
        if len(self._hits) > 50000:
            self._hits = {k: v for k, v in self._hits.items() if v and now - v[-1] < 3600}
        return True


class WebAuth:
    def __init__(self, db_path: str, bot_token: str, link_hook=None, brand: str = "Vex", on_verified=None):
        self.db_path = db_path
        self.bot_token = bot_token
        self.link_hook = link_hook  # async (old_user_id, telegram_id) -> error str | None
        self.brand = brand
        self.on_verified = on_verified  # async (user_id): runs once the email is verified
        self.limits = RateLimiter()
        self._init_db()

    # ------------------------------------------------------------------ storage
    def _conn(self):
        conn = sqlite3.connect(self.db_path, timeout=10)
        conn.row_factory = sqlite3.Row
        return conn

    def _init_db(self):
        with self._conn() as c:
            c.execute("CREATE TABLE IF NOT EXISTS web_accounts (id INTEGER PRIMARY KEY AUTOINCREMENT, "
                      "email TEXT UNIQUE NOT NULL, pw_hash TEXT NOT NULL, salt TEXT NOT NULL, "
                      "verified INTEGER NOT NULL DEFAULT 0, user_id INTEGER NOT NULL DEFAULT 0, "
                      "telegram_id INTEGER, created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP)")
            c.execute("CREATE TABLE IF NOT EXISTS web_sessions (token_hash TEXT PRIMARY KEY, "
                      "user_id INTEGER NOT NULL, account_id INTEGER, expires REAL NOT NULL)")
            c.execute("CREATE TABLE IF NOT EXISTS web_codes (email TEXT NOT NULL, purpose TEXT NOT NULL, "
                      "code_hash TEXT NOT NULL, expires REAL NOT NULL, tries INTEGER NOT NULL DEFAULT 0, "
                      "PRIMARY KEY (email, purpose))")
            try:
                c.execute("ALTER TABLE web_accounts ADD COLUMN google_sub TEXT")
            except sqlite3.OperationalError:
                pass

    def account(self, email: str = None, account_id: int = None, user_id: int = None):
        with self._conn() as c:
            if email is not None:
                row = c.execute("SELECT * FROM web_accounts WHERE email = ?", (norm_email(email),)).fetchone()
            elif account_id is not None:
                row = c.execute("SELECT * FROM web_accounts WHERE id = ?", (account_id,)).fetchone()
            else:
                row = c.execute("SELECT * FROM web_accounts WHERE user_id = ? AND verified = 1",
                                (user_id,)).fetchone()
        return dict(row) if row else None

    def email_for_user(self, user_id: int):
        acc = self.account(user_id=user_id)
        return acc["email"] if acc else None

    # ------------------------------------------------------------------ sessions
    def new_session(self, user_id: int, account_id: int = None) -> str:
        token = secrets.token_urlsafe(32)
        with self._conn() as c:
            c.execute("DELETE FROM web_sessions WHERE expires < ?", (time.time(),))
            c.execute("INSERT INTO web_sessions (token_hash, user_id, account_id, expires) VALUES (?, ?, ?, ?)",
                      (_sha(token), user_id, account_id, time.time() + SESSION_DAYS * 86400))
        return token

    def session(self, token: str):
        """{'user_id', 'account_id'} for a live session token, else None."""
        if not token:
            return None
        with self._conn() as c:
            row = c.execute("SELECT * FROM web_sessions WHERE token_hash = ?", (_sha(token),)).fetchone()
            if not row or row["expires"] < time.time():
                return None
            user_id = row["user_id"]
            if row["account_id"] is not None:
                acc = c.execute("SELECT user_id FROM web_accounts WHERE id = ?", (row["account_id"],)).fetchone()
                if not acc:
                    return None
                user_id = acc["user_id"]
        return {"user_id": user_id, "account_id": row["account_id"]}

    def end_session(self, token: str):
        with self._conn() as c:
            c.execute("DELETE FROM web_sessions WHERE token_hash = ?", (_sha(token or ""),))

    # ------------------------------------------------------------------ email
    async def send_email(self, to: str, subject: str, html_body: str, text: str = "") -> bool:
        key = "".join(os.getenv("RESEND_API_KEY", "").split())
        sender = " ".join(os.getenv("MAIL_FROM", "").split()).strip("\"'")
        if sender and "@" not in sender:
            sender = ""
        if not key or not sender:
            logger.warning("Email not sent: set RESEND_API_KEY and MAIL_FROM")
            return False
        try:
            async with aiohttp.ClientSession() as s:
                async with s.post(RESEND_API, json={"from": sender, "to": [to], "subject": subject, "html": html_body,
                                                  **({"text": text} if text else {})},
                                  headers={"Authorization": f"Bearer {key}"},
                                  timeout=aiohttp.ClientTimeout(total=10)) as r:
                    if r.status >= 300:
                        logger.warning(f"Resend error {r.status}: {(await r.text())[:200]}")
                        return False
            return True
        except Exception as e:
            logger.warning(f"Email to {to} failed: {e}")
            return False

    @staticmethod
    def app_url() -> str:
        return os.getenv("MINI_APP_URL", "").strip().rstrip("/")

    @staticmethod
    def _asset(name: str) -> str:
        """Absolute, cache-busted URL of a brand image (only when the site is public over https)."""
        url = WebAuth.app_url()
        if not url.startswith("https://"):
            return ""
        path = os.path.join(os.path.dirname(os.path.abspath(__file__)), "assets", "brand", name)
        try:
            with open(path, "rb") as f:
                ver = hashlib.sha1(f.read()).hexdigest()[:8]
        except OSError:
            ver = "1"
        return f"{url}/brand/{name}?v={ver}"

    @staticmethod
    def email_button(label: str, href: str, primary: bool = True) -> str:
        """Bulletproof (table based) button that renders in Gmail, Apple Mail and Outlook."""
        bg, fg, border = ("#6e74ff", "#ffffff", "#6e74ff") if primary else ("#171b38", "#e6e8f5", "#2e3463")
        return (f'<table role="presentation" cellpadding="0" cellspacing="0" style="display:inline-table;margin:6px 4px 0">'
                f'<tr><td bgcolor="{bg}" style="border-radius:12px;border:1px solid {border};background:{bg};'
                + ('background-image:linear-gradient(135deg,#8b5cf6,#6e74ff 55%,#4f8cff);' if primary else '')
                + f'mso-padding-alt:13px 22px"><a href="{_esc(href)}" target="_blank" style="display:inline-block;'
                f'padding:13px 22px;color:{fg};font-size:14px;font-weight:700;text-decoration:none;border-radius:12px;'
                f'letter-spacing:.1px">{_esc(label)}</a></td></tr></table>')

    def email_html(self, title: str, body: str, preheader: str = "", footer: str = "",
                   badge: str = "", buttons=None) -> str:
        """Vex-branded, email-client-safe (tables + inline styles) layout with a logo hero."""
        url = self.app_url()
        hero, bg, mark = self._asset("email-hero.jpg"), self._asset("email-bg.png"), self._asset("icon.png")
        font = "Inter,-apple-system,BlinkMacSystemFont,'Segoe UI',Roboto,Helvetica,Arial,sans-serif"
        head = (f'<img src="{hero}" width="560" alt="Vex Wallet" style="display:block;width:100%;max-width:560px;'
                f'height:auto;border:0;border-radius:24px 24px 0 0">' if hero else
                f'<div style="padding:34px 0 30px;text-align:center;border-radius:24px 24px 0 0;background:#141737;'
                f'background-image:radial-gradient(circle at 50% 60%,#3b3f99,#141737 70%)">'
                f'<div style="color:#ffffff;font-size:30px;font-weight:800;letter-spacing:-.5px">{self.brand}'
                f'<span style="color:#8d93b3;font-size:13px;letter-spacing:4px;font-weight:700">&nbsp;&nbsp;WALLET</span></div></div>')
        btns = "".join(self.email_button(*b) for b in (buttons or []))
        btns = f'<div style="margin-top:26px;text-align:center">{btns}</div>' if btns else ""
        badge = (f'<div style="margin:0 0 14px">{badge}</div>' if badge else "")
        logo = (f'<img src="{mark}" width="26" height="26" alt="" style="display:inline-block;vertical-align:middle;'
                f'border:0;border-radius:8px">&nbsp;&nbsp;' if mark else "")
        host = url.replace("https://", "").replace("http://", "")
        links = []
        if url:
            links.append(f'<a href="{_esc(url)}" style="color:#9aa0ff;text-decoration:none;font-weight:600">Open Vex</a>')
        bot = os.getenv("BOT_USERNAME", "UseVexBot").lstrip("@")
        links.append(f'<a href="https://t.me/{_esc(bot)}" style="color:#9aa0ff;text-decoration:none;font-weight:600">Telegram</a>')
        if url:
            links.append(f'<a href="{_esc(url)}/settings" style="color:#9aa0ff;text-decoration:none;font-weight:600">Security</a>')
        sep = '&nbsp;&nbsp;<span style="color:#3a3f66">&bull;</span>&nbsp;&nbsp;'
        footer = footer or "You're receiving this because this email is linked to a Vex account."
        year = time.gmtime().tm_year
        bg_attr = f' background="{bg}"' if bg else ""
        bg_css = f"background-image:url('{bg}');background-repeat:repeat;" if bg else ""
        return f"""<!DOCTYPE html><html lang="en"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<meta name="color-scheme" content="dark light"><meta name="supported-color-schemes" content="dark light"><title>{title}</title>
<style>@media (max-width:600px){{.vx-pad{{padding:26px 20px 24px!important}}.vx-h1{{font-size:22px!important}}}}a{{text-decoration:none}}</style></head>
<body style="margin:0;padding:0;background:#070914;-webkit-text-size-adjust:100%">
<div style="display:none;max-height:0;overflow:hidden;opacity:0;color:#070914">{preheader}{'&#8203;&nbsp;' * 40}</div>
<table role="presentation" width="100%" cellpadding="0" cellspacing="0" bgcolor="#070914"{bg_attr} style="background-color:#070914;{bg_css}font-family:{font}">
<tr><td align="center" style="padding:36px 12px 28px">
<table role="presentation" width="100%" cellpadding="0" cellspacing="0" style="max-width:560px">
<tr><td bgcolor="#10132b" style="background:#10132b;border:1px solid #23284d;border-radius:24px;box-shadow:0 30px 80px rgba(0,0,0,.45)">
{head}
<div style="height:3px;background:#6e74ff;background-image:linear-gradient(90deg,#8b5cf6,#6e74ff,#3ee6c4)"></div>
<div class="vx-pad" style="padding:34px 34px 32px">{badge}
<h1 class="vx-h1" style="margin:0 0 12px;color:#ffffff;font-size:25px;line-height:1.25;font-weight:800;letter-spacing:-.3px">{title}</h1>
<div style="color:#b8bddc;font-size:15px;line-height:1.65">{body}</div>{btns}
</div></td></tr>
<tr><td style="padding:16px 6px 0">
<table role="presentation" width="100%" cellpadding="0" cellspacing="0" style="background:#0d1024;border:1px solid #1d2142;border-radius:16px">
<tr><td style="padding:13px 16px;color:#8d93b3;font-size:12.5px;line-height:1.55">
<b style="color:#e6e8f5">&#128737;&#65039; Vex will never ask</b> for your PIN, recovery phrase, password or codes &mdash; by email, chat or phone.</td></tr></table></td></tr>
<tr><td style="padding:24px 8px 0;text-align:center;color:#6b7194;font-size:12px;line-height:1.8">
<div style="color:#ffffff;font-size:14px;font-weight:800;margin-bottom:6px">{logo}{self.brand} Wallet</div>
<div style="margin-bottom:8px">{sep.join(links)}</div>
{footer}<br>&copy; {year} Vex Wallet{(' &middot; ' + host) if host else ''}</td></tr>
</table></td></tr></table></body></html>"""

    @staticmethod
    def email_pill(text: str, tone: str = "info") -> str:
        fg, bg = {"ok": ("#34d399", "#10322a"), "bad": ("#f87171", "#3a1620"), "wait": ("#fbbf24", "#3a2d10"),
                  "info": ("#a5b4fc", "#1e2150")}.get(tone, ("#a5b4fc", "#1e2150"))
        return (f'<span style="display:inline-block;padding:5px 11px;border-radius:999px;background:{bg};color:{fg};'
                f'font-size:11.5px;font-weight:800;letter-spacing:.6px;text-transform:uppercase">{_esc(text)}</span>')

    @staticmethod
    def email_rows(rows) -> str:
        """Label / value details table (values that look like hashes or addresses wrap in monospace)."""
        out = []
        for i, (k, v) in enumerate(rows):
            mono = bool(re.fullmatch(r"[0-9A-Za-z:_\-]{20,}", str(v).replace(" ", "")))
            vs = ("font-family:'JetBrains Mono',SFMono-Regular,Menlo,Consolas,monospace;font-size:12.5px;word-break:break-all"
                  if mono else "font-size:14px")
            line = "" if i == len(rows) - 1 else "border-bottom:1px solid #1f2447;"
            out.append(f'<tr><td style="{line}padding:12px 16px;color:#8d93b3;font-size:13px;white-space:nowrap;vertical-align:top">'
                       f'{_esc(k)}</td><td align="right" style="{line}padding:12px 16px;color:#f1f2fa;font-weight:600;{vs}">'
                       f'{_esc(v)}</td></tr>')
        return ('<table role="presentation" width="100%" cellpadding="0" cellspacing="0" style="margin-top:22px;'
                f'background:#0b0e22;border:1px solid #23284d;border-radius:16px;border-collapse:separate">{"".join(out)}</table>')

    def tx_email(self, title: str, amount: str = "", symbol: str = "", rows=(), notes=(), tone: str = "info",
                 status: str = "", buttons=None, preheader: str = "", sub: str = "") -> str:
        """Transaction / account notice: status pill, big amount with coin logo, details and buttons."""
        url = self.app_url()
        coin = (f'<img src="{url}/logo/{_esc(symbol.upper())}.png" width="56" height="56" alt="{_esc(symbol)}" '
                f'style="display:block;margin:0 auto 12px;border:0;border-radius:50%">'
                if symbol and url.startswith("https://") else "")
        color = {"ok": "#34d399", "bad": "#f87171"}.get(tone, "#ffffff")
        hero = (f'<div style="margin:22px 0 4px;padding:24px 16px;text-align:center;background:#0b0e22;'
                f'background-image:radial-gradient(circle at 50% 0%,#1e2257,#0b0e22 70%);border:1px solid #23284d;'
                f'border-radius:18px">{coin}<div style="color:{color};font-size:30px;font-weight:800;letter-spacing:-.5px;'
                f'line-height:1.2;word-break:break-word">{_esc(amount)}</div>'
                + (f'<div style="margin-top:6px;color:#8d93b3;font-size:14px;font-weight:600">{_esc(sub)}</div>' if sub else "")
                + '</div>' if amount else "")
        note = "".join(f'<div style="margin-top:14px;color:#8d93b3;font-size:13px">{_esc(n)}</div>' for n in notes)
        body = hero + (self.email_rows(rows) if rows else "") + note
        return self.email_html(_esc(title), body, preheader=preheader or title,
                               badge=self.email_pill(status, tone) if status else "", buttons=buttons)

    def code_email(self, code: str, purpose: str, ip: str = "") -> tuple:
        """(subject, html, text) for a verification / password-reset code."""
        verify = purpose == "verify"
        title = "Confirm your email" if verify else "Reset your password"
        lead = ("Welcome to Vex! Enter this code on the sign-up screen to finish creating your account."
                if verify else "Use this code to set a new password for your Vex account.")
        cells = "".join(
            f'<td style="padding:0 3px"><div style="width:46px;height:60px;line-height:60px;text-align:center;'
            f'background:#0b0e22;background-image:linear-gradient(180deg,#171b3d,#0b0e22);border:1px solid #3a4180;'
            f'border-radius:13px;color:#ffffff;font-size:30px;font-weight:800;'
            f'font-family:\'JetBrains Mono\',SFMono-Regular,Menlo,Consolas,monospace">{c}</div></td>'
            for c in code)
        now = time.gmtime(time.time() + 19800)
        when = time.strftime("%d %b %Y, %I:%M %p IST", now)
        rows = [("Requested", when)] + ([("IP address", ip)] if ip and ip != "?" else []) + [("Expires", "In 15 minutes")]
        body = f"""{lead}
<div style="margin:26px 0 6px;padding:22px 10px 18px;background:#0b0e22;background-image:radial-gradient(circle at 50% 0%,#1e2257,#0b0e22 75%);border:1px solid #23284d;border-radius:18px;text-align:center">
<div style="color:#8d93b3;font-size:11.5px;font-weight:800;letter-spacing:1.6px;margin-bottom:14px">YOUR {'VERIFICATION' if verify else 'RESET'} CODE</div>
<table role="presentation" cellpadding="0" cellspacing="0" align="center" style="margin:0 auto"><tr>{cells}</tr></table>
<div style="margin-top:14px;color:#6b7194;font-size:12px">Tip: on your phone, press and hold to copy <b style="color:#c7cbe8;font-family:'JetBrains Mono',Menlo,monospace;letter-spacing:2px">{code}</b></div></div>
{self.email_rows(rows)}
<table role="presentation" width="100%" cellpadding="0" cellspacing="0" style="margin-top:16px;background:#2a2110;border:1px solid #4a3a16;border-radius:14px">
<tr><td style="padding:13px 16px;font-size:13px;line-height:1.6;color:#e9d9b0">
<b style="color:#fbbf24">&#128274; Keep this code private.</b> Anyone with it can {'use your email on Vex' if verify else 'change your password'}.
{'' if verify else '<br>Changing your password logs you out on other devices.'}</td></tr></table>
<div style="margin-top:16px;font-size:12.5px;color:#6b7194">Didn't request this? You can safely ignore this email &mdash; nothing changes without the code.</div>"""
        subject = f"{code} is your {self.brand} {'verification' if verify else 'reset'} code"
        text = (f"{title}\n\n{lead}\n\nYour code: {code}\nIt expires in 15 minutes.\n\n"
                f"Never share this code. Didn't request it? Ignore this email.\n\n{self.app_url()}")
        badge = self.email_pill("Verification" if verify else "Password reset", "info")
        return subject, self.email_html(title, body, preheader=f"Your {self.brand} code is {code}", badge=badge), text

    async def send_code(self, email: str, purpose: str, ip: str = "") -> str:
        """Email a fresh 6-digit code. Returns an error message or ''."""
        email = norm_email(email)
        if not self.limits.allow(f"code1:{email}", 1, 50) or not self.limits.allow(f"codeh:{email}", 6, 3600):
            return "Please wait a minute before asking for another code."
        code = f"{secrets.randbelow(10 ** 6):06d}"
        with self._conn() as c:
            c.execute("INSERT OR REPLACE INTO web_codes (email, purpose, code_hash, expires, tries) "
                      "VALUES (?, ?, ?, ?, 0)", (email, purpose, _sha(f"{email}:{purpose}:{code}"),
                                                 time.time() + CODE_TTL))
        subject, html_body, text = self.code_email(code, purpose, ip)
        if os.getenv("WEB_AUTH_DEV") == "1":
            logger.warning(f"[dev] {purpose} code for {email}: {code}")
            return ""
        if not await self.send_email(email, subject, html_body, text):
            return "Couldn't send the email. Try again later."
        return ""

    def check_code(self, email: str, purpose: str, code) -> str:
        email = norm_email(email)
        code = re.sub(r"\D", "", str(code or ""))
        with self._conn() as c:
            row = c.execute("SELECT * FROM web_codes WHERE email = ? AND purpose = ?", (email, purpose)).fetchone()
            if not row or row["expires"] < time.time() or row["tries"] >= CODE_TRIES:
                return "This code has expired. Ask for a new one."
            if not hmac.compare_digest(row["code_hash"], _sha(f"{email}:{purpose}:{code}")):
                c.execute("UPDATE web_codes SET tries = tries + 1 WHERE email = ? AND purpose = ?", (email, purpose))
                left = CODE_TRIES - row["tries"] - 1
                return f"Wrong code. {left} tr{'y' if left == 1 else 'ies'} left." if left else \
                    "Too many wrong codes. Ask for a new one."
            c.execute("DELETE FROM web_codes WHERE email = ? AND purpose = ?", (email, purpose))
        return ""

    # ------------------------------------------------------------------ flows
    @staticmethod
    def _check_password(password) -> str:
        if not isinstance(password, str) or len(password) < 8:
            return "Use at least 8 characters for your password."
        if len(password) > 128:
            return "That password is too long."
        return ""

    async def _set_password(self, account_id: int, password: str):
        salt = secrets.token_bytes(16)
        pw = await asyncio.to_thread(_hash_secret, password, salt)
        with self._conn() as c:
            c.execute("UPDATE web_accounts SET pw_hash = ?, salt = ? WHERE id = ?", (pw, salt.hex(), account_id))

    async def signup(self, ip: str, body: dict) -> dict:
        email, password = norm_email(body.get("email")), body.get("password")
        if not EMAIL_RE.match(email):
            return {"error": "Enter a valid email address."}
        err = self._check_password(password)
        if err:
            return {"error": err}
        if not self.limits.allow(f"signup:{ip}", 10, 3600):
            return {"error": "Too many sign-ups from here. Try again later."}
        acc = self.account(email=email)
        if acc and acc["verified"]:
            return {"error": "This email already has an account. Log in instead."}
        if not acc:
            with self._conn() as c:
                cur = c.execute("INSERT INTO web_accounts (email, pw_hash, salt) VALUES (?, '', '')", (email,))
                c.execute("UPDATE web_accounts SET user_id = ? WHERE id = ?", (-cur.lastrowid, cur.lastrowid))
            acc = self.account(email=email)
        await self._set_password(acc["id"], password)
        err = await self.send_code(email, "verify", ip)
        return {"error": err} if err else {"next": "verify", "email": email}

    async def verify(self, ip: str, body: dict):
        email = norm_email(body.get("email"))
        acc = self.account(email=email)
        if not acc:
            return {"error": "No account for this email."}, None
        err = self.check_code(email, "verify", body.get("code"))
        if err:
            return {"error": err}, None
        with self._conn() as c:
            c.execute("UPDATE web_accounts SET verified = 1 WHERE id = ?", (acc["id"],))
        if self.on_verified:
            try:
                await self.on_verified(acc["user_id"])
            except Exception as e:
                logger.warning(f"Post-verification setup failed for {acc['user_id']}: {e}")
        return {"ok": True}, self.new_session(acc["user_id"], acc["id"])

    async def login(self, ip: str, body: dict):
        email, password = norm_email(body.get("email")), str(body.get("password") or "")
        if not self.limits.allow(f"login:{ip}", 20, 900) or not self.limits.allow(f"loginm:{email}", 8, 900):
            return {"error": "Too many tries. Wait 15 minutes and try again."}, None
        acc = self.account(email=email)
        salt = bytes.fromhex(acc["salt"]) if acc and acc["salt"] else secrets.token_bytes(16)
        given = await asyncio.to_thread(_hash_secret, password, salt)
        if not acc or not acc["pw_hash"] or not hmac.compare_digest(given, acc["pw_hash"]):
            return {"error": "Wrong email or password."}, None
        if not acc["verified"]:
            err = await self.send_code(email, "verify", ip)
            return ({"error": err} if err else {"next": "verify", "email": email}), None
        return {"ok": True}, self.new_session(acc["user_id"], acc["id"])

    async def forgot(self, ip: str, body: dict) -> dict:
        email = norm_email(body.get("email"))
        if not EMAIL_RE.match(email):
            return {"error": "Enter a valid email address."}
        if not self.limits.allow(f"forgot:{ip}", 10, 3600):
            return {"error": "Too many requests. Try again later."}
        if self.account(email=email):
            err = await self.send_code(email, "reset", ip)
            if err:
                return {"error": err}
        return {"next": "reset", "email": email}

    async def reset(self, ip: str, body: dict):
        email, password = norm_email(body.get("email")), body.get("password")
        err = self._check_password(password)
        if err:
            return {"error": err}, None
        acc = self.account(email=email)
        if not acc:
            return {"error": "This code has expired. Ask for a new one."}, None
        err = self.check_code(email, "reset", body.get("code"))
        if err:
            return {"error": err}, None
        await self._set_password(acc["id"], password)
        with self._conn() as c:
            c.execute("UPDATE web_accounts SET verified = 1 WHERE id = ?", (acc["id"],))
            c.execute("DELETE FROM web_sessions WHERE account_id = ?", (acc["id"],))
        return {"ok": True}, self.new_session(acc["user_id"], acc["id"])

    async def resend(self, ip: str, body: dict) -> dict:
        email, purpose = norm_email(body.get("email")), body.get("purpose")
        if purpose not in ("verify", "reset") or not self.account(email=email):
            return {"ok": True}
        err = await self.send_code(email, purpose, ip)
        return {"error": err} if err else {"ok": True}

    def telegram_login(self, body: dict):
        user = verify_login_widget(body, self.bot_token)
        if not user:
            return {"error": "Telegram login failed. Try again."}, None
        with self._conn() as c:
            row = c.execute("SELECT id FROM web_accounts WHERE telegram_id = ? AND verified = 1",
                            (user["id"],)).fetchone()
        return {"ok": True}, self.new_session(user["id"], row["id"] if row else None)

    async def link_telegram(self, sess: dict, body: dict) -> dict:
        if not sess or sess.get("account_id") is None:
            return {"error": "Log in with your email first."}
        acc = self.account(account_id=sess["account_id"])
        if acc["telegram_id"]:
            return {"error": "A Telegram account is already connected."}
        user = verify_login_widget(body, self.bot_token)
        if not user:
            return {"error": "Telegram login failed. Try again."}
        with self._conn() as c:
            if c.execute("SELECT 1 FROM web_accounts WHERE telegram_id = ?", (user["id"],)).fetchone():
                return {"error": "That Telegram account is already connected to another email."}
        if self.link_hook:
            err = await self.link_hook(acc["user_id"], user["id"])
            if err:
                return {"error": err}
        with self._conn() as c:
            c.execute("UPDATE web_accounts SET telegram_id = ?, user_id = ? WHERE id = ?",
                      (user["id"], user["id"], acc["id"]))
            c.execute("UPDATE web_sessions SET user_id = ? WHERE account_id = ?", (user["id"], acc["id"]))
        return {"ok": True, "telegram": user.get("username") or user.get("first_name")}

    # ------------------------------------------------------------------ Google
    @staticmethod
    def google_config():
        cid, secret = os.getenv("GOOGLE_CLIENT_ID", "").strip(), os.getenv("GOOGLE_CLIENT_SECRET", "").strip()
        return (cid, secret) if cid and secret else None

    def google_auth_url(self, redirect_uri: str, state: str, nonce: str) -> str:
        cid, _ = self.google_config()
        q = {"client_id": cid, "redirect_uri": redirect_uri, "response_type": "code", "scope": "openid email profile",
             "state": state, "nonce": nonce, "prompt": "select_account"}
        return GOOGLE_AUTH + "?" + urlencode(q)

    async def google_exchange(self, code: str, redirect_uri: str, nonce: str):
        """Swap the authorisation code for Google's ID token and return its verified claims (or None)."""
        cid, secret = self.google_config()
        try:
            async with aiohttp.ClientSession() as http:
                async with http.post(GOOGLE_TOKEN, data={
                        "code": code, "client_id": cid, "client_secret": secret, "redirect_uri": redirect_uri,
                        "grant_type": "authorization_code"}, timeout=aiohttp.ClientTimeout(total=15)) as r:
                    data = await r.json(content_type=None)
            payload = data["id_token"].split(".")[1]
            claims = json.loads(base64.urlsafe_b64decode(payload + "=" * (-len(payload) % 4)))
        except Exception as e:
            logger.warning(f"Google token exchange failed: {type(e).__name__}")
            return None
        # Received straight from Google's token endpoint over TLS, so the signature check is not needed.
        if (claims.get("aud") != cid or claims.get("iss") not in ("https://accounts.google.com", "accounts.google.com")
                or float(claims.get("exp", 0)) < time.time() or not hmac.compare_digest(str(claims.get("nonce", "")), nonce)
                or not claims.get("sub") or not claims.get("email") or claims.get("email_verified") not in (True, "true")):
            return None
        return claims

    async def google_login(self, claims: dict):
        """Sign in (or sign up) with a verified Google identity; returns (data, session token)."""
        sub, email = str(claims["sub"]), norm_email(claims["email"])
        if not EMAIL_RE.match(email):
            return {"error": "This Google account has no usable email."}, None
        with self._conn() as c:
            row = c.execute("SELECT * FROM web_accounts WHERE google_sub = ?", (sub,)).fetchone()
        acc = dict(row) if row else self.account(email=email)
        created = False
        if acc is None:
            with self._conn() as c:
                cur = c.execute("INSERT INTO web_accounts (email, pw_hash, salt, verified, google_sub) "
                                "VALUES (?, '', '', 1, ?)", (email, sub))
                c.execute("UPDATE web_accounts SET user_id = ? WHERE id = ?", (-cur.lastrowid, cur.lastrowid))
            acc, created = self.account(email=email), True
        elif acc.get("google_sub") != sub:
            if acc.get("google_sub"):
                return {"error": "This email is already linked to a different Google account."}, None
            with self._conn() as c:
                if acc["verified"]:
                    c.execute("UPDATE web_accounts SET google_sub = ? WHERE id = ?", (sub, acc["id"]))
                else:
                    # Unverified sign-up: Google proves the inbox owner, so drop any password set by someone else.
                    c.execute("UPDATE web_accounts SET google_sub = ?, verified = 1, pw_hash = '', salt = '' "
                              "WHERE id = ?", (sub, acc["id"]))
                    created = True
            acc = self.account(account_id=acc["id"])
        if created and self.on_verified:
            try:
                await self.on_verified(acc["user_id"])
            except Exception as e:
                logger.warning(f"Post-signup setup failed for {acc['user_id']}: {e}")
        return {"ok": True, "new": created}, self.new_session(acc["user_id"], acc["id"])

    def whoami(self, sess: dict) -> dict:
        acc = self.account(account_id=sess["account_id"]) if sess.get("account_id") is not None else None
        return {"user_id": sess["user_id"], "email": acc["email"] if acc else None,
                "telegram": sess["user_id"] > 0, "web": True}
