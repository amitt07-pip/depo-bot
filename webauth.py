"""Website accounts for Vex: email + password (email verified once with a code),
Telegram Login Widget sign-in, and linking a Telegram account to an email account.

Email-only accounts use negative user ids, so they never collide with Telegram ids."""
import asyncio
import hashlib
import hmac
import logging
import os
import re
import secrets
import sqlite3
import time

import aiohttp

logger = logging.getLogger(__name__)

SESSION_COOKIE = "vex_session"
SESSION_DAYS = 30
CODE_TTL = 15 * 60
CODE_TRIES = 5
EMAIL_RE = re.compile(r"^[^@\s]{1,64}@[^@\s]+\.[A-Za-z]{2,}$")
RESEND_API = "https://api.resend.com/emails"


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
    def __init__(self, db_path: str, bot_token: str, link_hook=None, brand: str = "Vex"):
        self.db_path = db_path
        self.bot_token = bot_token
        self.link_hook = link_hook  # async (old_user_id, telegram_id) -> error str | None
        self.brand = brand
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
    async def send_email(self, to: str, subject: str, html_body: str) -> bool:
        key = "".join(os.getenv("RESEND_API_KEY", "").split())
        sender = " ".join(os.getenv("MAIL_FROM", "").split()).strip("\"'")
        if sender and "@" not in sender:
            sender = ""
        if not key or not sender:
            logger.warning("Email not sent: set RESEND_API_KEY and MAIL_FROM")
            return False
        try:
            async with aiohttp.ClientSession() as s:
                async with s.post(RESEND_API, json={"from": sender, "to": [to], "subject": subject, "html": html_body},
                                  headers={"Authorization": f"Bearer {key}"},
                                  timeout=aiohttp.ClientTimeout(total=10)) as r:
                    if r.status >= 300:
                        logger.warning(f"Resend error {r.status}: {(await r.text())[:200]}")
                        return False
            return True
        except Exception as e:
            logger.warning(f"Email to {to} failed: {e}")
            return False

    def email_html(self, title: str, body: str) -> str:
        return (
            '<div style="background:#0a0d1a;padding:32px 16px;font-family:Inter,Segoe UI,Arial,sans-serif">'
            '<div style="max-width:440px;margin:0 auto;background:#14172e;border-radius:20px;padding:28px;'
            'border:1px solid #2a2e4d;color:#eef0fb">'
            '<div style="font-weight:800;font-size:20px;margin-bottom:18px">'
            '<span style="display:inline-block;width:30px;height:30px;line-height:30px;text-align:center;'
            'border-radius:9px;background:linear-gradient(135deg,#8b5cf6,#2dd4bf);margin-right:8px">V</span>'
            f'{self.brand}</div><h2 style="margin:0 0 12px;font-size:20px">{title}</h2>'
            f'<div style="font-size:14px;line-height:1.6;color:#c9cdea">{body}</div></div></div>'
        )

    async def send_code(self, email: str, purpose: str) -> str:
        """Email a fresh 6-digit code. Returns an error message or ''."""
        email = norm_email(email)
        if not self.limits.allow(f"code1:{email}", 1, 50) or not self.limits.allow(f"codeh:{email}", 6, 3600):
            return "Please wait a minute before asking for another code."
        code = f"{secrets.randbelow(10 ** 6):06d}"
        with self._conn() as c:
            c.execute("INSERT OR REPLACE INTO web_codes (email, purpose, code_hash, expires, tries) "
                      "VALUES (?, ?, ?, ?, 0)", (email, purpose, _sha(f"{email}:{purpose}:{code}"),
                                                 time.time() + CODE_TTL))
        title = "Verify your email" if purpose == "verify" else "Reset your password"
        lead = ("Enter this code to finish creating your account." if purpose == "verify"
                else "Enter this code to set a new password. If you didn't ask for this, ignore this email.")
        html_body = self.email_html(title, f'{lead}<div style="font-size:34px;font-weight:800;letter-spacing:8px;'
                                           f'margin:20px 0;color:#fff">{code}</div>The code expires in 15 minutes.')
        if os.getenv("WEB_AUTH_DEV") == "1":
            logger.warning(f"[dev] {purpose} code for {email}: {code}")
            return ""
        if not await self.send_email(email, f"{code} is your {self.brand} code", html_body):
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
        err = await self.send_code(email, "verify")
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
            err = await self.send_code(email, "verify")
            return ({"error": err} if err else {"next": "verify", "email": email}), None
        return {"ok": True}, self.new_session(acc["user_id"], acc["id"])

    async def forgot(self, ip: str, body: dict) -> dict:
        email = norm_email(body.get("email"))
        if not EMAIL_RE.match(email):
            return {"error": "Enter a valid email address."}
        if not self.limits.allow(f"forgot:{ip}", 10, 3600):
            return {"error": "Too many requests. Try again later."}
        if self.account(email=email):
            err = await self.send_code(email, "reset")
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
        err = await self.send_code(email, purpose)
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

    def whoami(self, sess: dict) -> dict:
        acc = self.account(account_id=sess["account_id"]) if sess.get("account_id") is not None else None
        return {"user_id": sess["user_id"], "email": acc["email"] if acc else None,
                "telegram": sess["user_id"] > 0, "web": True}
