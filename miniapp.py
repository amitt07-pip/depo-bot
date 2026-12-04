"""Vex Mini App: a small HTTPS-fronted web server (run behind nginx or a Cloudflare Tunnel)
that shows a user's balances, deposit addresses and history inside Telegram.

Every API call carries Telegram's signed initData, checked against the bot token."""
import hashlib
import hmac
import json
import os
import time
from urllib.parse import parse_qsl

from aiohttp import web

_HERE = os.path.dirname(os.path.abspath(__file__))
_STATIC = os.path.join(_HERE, "miniapp")
_TOKENS = os.path.join(_HERE, "assets", "tokens")
_LOGO_ALIASES = {"POL": "matic", "TON": "gram", "TONCOIN": "gram", "WBNB": "bnb"}
MAX_AGE = 24 * 3600


def verify_init_data(init_data: str, bot_token: str, max_age: int = MAX_AGE):
    """Telegram user dict if `init_data` is validly signed for this bot, else None."""
    if not init_data or not bot_token:
        return None
    fields = dict(parse_qsl(init_data, keep_blank_values=True))
    received = fields.pop("hash", "")
    check = "\n".join(f"{k}={v}" for k, v in sorted(fields.items()))
    secret = hmac.new(b"WebAppData", bot_token.encode(), hashlib.sha256).digest()
    expected = hmac.new(secret, check.encode(), hashlib.sha256).hexdigest()
    if not received or not hmac.compare_digest(expected, received):
        return None
    try:
        if max_age and time.time() - int(fields.get("auth_date", "0")) > max_age:
            return None
        user = json.loads(fields.get("user", "{}"))
    except (ValueError, TypeError):
        return None
    return user if isinstance(user.get("id"), int) else None


def create_app(bot_token: str, api) -> web.Application:
    """`api` provides: allowed(uid), balances(uid), deposit(uid), history(uid) (all but allowed async)."""

    def user_of(request):
        user = verify_init_data(request.headers.get("X-Init-Data", ""), bot_token)
        if user is None:
            raise web.HTTPUnauthorized(text=json.dumps({"error": "Open the app from the Vex bot."}),
                                       content_type="application/json")
        if not api.allowed(user["id"]):
            raise web.HTTPForbidden(text=json.dumps({"error": "You are not authorised to use the bot."}),
                                    content_type="application/json")
        return user

    def handler(fn):
        async def wrapped(request):
            user = user_of(request)
            kwargs = {"fresh": True} if request.query.get("fresh") == "1" else {}
            data = await fn(user["id"], **kwargs)
            return web.json_response(data, headers={"Cache-Control": "no-store"})
        return wrapped

    async def index(request):
        return web.FileResponse(os.path.join(_STATIC, "index.html"),
                                headers={"Cache-Control": "no-cache"})

    async def logo(request):
        sym = request.match_info["sym"].upper()
        name = _LOGO_ALIASES.get(sym, sym.lower())
        path = os.path.join(_TOKENS, f"{name}.png")
        if not name.replace("_", "").isalnum() or not os.path.exists(path):
            raise web.HTTPNotFound()
        return web.FileResponse(path, headers={"Cache-Control": "public, max-age=86400"})

    @web.middleware
    async def security_headers(request, handler):
        resp = await handler(request)
        resp.headers.setdefault("X-Content-Type-Options", "nosniff")
        resp.headers.setdefault("Referrer-Policy", "no-referrer")
        return resp

    async def settings(request):
        user = user_of(request)
        try:
            body = await request.json()
        except Exception:
            body = {}
        currency = body.get("currency") if isinstance(body, dict) else None
        data = await api.settings(user["id"], currency=currency if isinstance(currency, str) else None)
        return web.json_response(data, headers={"Cache-Control": "no-store"})

    app = web.Application(middlewares=[security_headers], client_max_size=4096)
    app.router.add_get("/", index)
    app.router.add_get("/logo/{sym}.png", logo)
    app.router.add_get("/api/balances", handler(api.balances))
    app.router.add_get("/api/deposit", handler(api.deposit))
    app.router.add_get("/api/history", handler(api.history))
    app.router.add_post("/api/settings", settings)
    return app


async def start(bot_token: str, api, host: str, port: int) -> web.AppRunner:
    runner = web.AppRunner(create_app(bot_token, api), access_log=None)
    await runner.setup()
    await web.TCPSite(runner, host, port).start()
    return runner
