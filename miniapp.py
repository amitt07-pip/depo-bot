"""Vex Mini App: a small HTTPS-fronted web server (run behind nginx or a Cloudflare Tunnel)
that shows a user's balances, deposit addresses and history inside Telegram.

Every API call carries Telegram's signed initData, checked against the bot token."""
import hashlib
import hmac
import json
import os
import re
import secrets
import time
from urllib.parse import parse_qsl

from aiohttp import web

SESSION_COOKIE = "vex_session"

_HERE = os.path.dirname(os.path.abspath(__file__))
_STATIC = os.path.join(_HERE, "miniapp")
_TOKENS = os.path.join(_HERE, "assets", "tokens")
_LOGO_ALIASES = {"POL": "matic", "TON": "gram", "TONCOIN": "gram", "WBNB": "bnb"}
MAX_AGE = 24 * 3600


# Changes not allowed while acting as the shared account.
VEX_BLOCKED = {"/api/pin/set", "/api/pin/reset", "/api/wallets/generate", "/api/wallets/reset", "/api/username",
               "/api/backup/verify", "/api/bio/challenge", "/api/bio/enable", "/api/bio/disable",
               "/api/gifts/transfer", "/api/gifts/convert", "/api/auth/link"}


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


def create_app(bot_token: str, api, auth=None) -> web.Application:
    """`api` provides: allowed(uid), balances(uid), deposit(uid), history(uid) (all but allowed async).
    `auth` (webauth.WebAuth) adds website sign-in with a session cookie."""

    def deny(status, msg):
        cls = web.HTTPUnauthorized if status == 401 else web.HTTPForbidden
        raise cls(text=json.dumps({"error": msg}), content_type="application/json")

    def web_session(request):
        if auth is None:
            return None
        # A custom header can't be sent cross-site without CORS, which we never allow: blocks CSRF.
        if request.headers.get("X-Vex") != "1":
            return None
        return auth.session(request.cookies.get(SESSION_COOKIE, ""))

    def user_of(request):
        user = verify_init_data(request.headers.get("X-Init-Data", ""), bot_token)
        if user is None:
            sess = web_session(request)
            if sess is None:
                deny(401, "Please log in." if auth else "Open the app from the Vex bot.")
            user = {"id": sess["user_id"]}
        if not api.allowed(user["id"]):
            raise web.HTTPForbidden(text=json.dumps({"error": "You are not authorised to use the bot."}),
                                    content_type="application/json")
        if request.headers.get("X-Act") and getattr(api, "owner", lambda _u: False)(user["id"]):
            if request.method == "POST" and request.path in VEX_BLOCKED:
                deny(403, "Not available.")
            return {"id": getattr(api, "VEX_ID", 0), "owner": user["id"]}
        return user

    def handler(fn):
        async def wrapped(request):
            user = user_of(request)
            kwargs = {"fresh": True} if request.query.get("fresh") == "1" else {}
            if request.query.get("wait") == "1":
                kwargs["wait"] = True
            data = await fn(user["id"], **kwargs)
            return web.json_response(data, headers={"Cache-Control": "no-store"})
        return wrapped

    def origin(request):
        proto = request.headers.get("X-Forwarded-Proto") or request.scheme
        return f"{'https' if proto == 'https' else proto}://{request.host}"

    def _asset_ver(name):
        path = os.path.join(_HERE, "assets", "brand", name)
        try:
            st = os.stat(path)
        except OSError:
            return "0"
        key = (path, st.st_mtime_ns, st.st_size)
        if _VER.get(name, (None,))[0] != key:
            with open(path, "rb") as f:
                _VER[name] = (key, hashlib.sha1(f.read()).hexdigest()[:10])
        return _VER[name][1]

    _VER = {}

    async def index(request):
        with open(os.path.join(_STATIC, "index.html"), encoding="utf-8") as f:
            page = f.read().replace("__ORIGIN__", origin(request))
        for name in ("demo.mp4", "demo.jpg"):
            page = page.replace(f'"/{name}"', f'"/{name}?v={_asset_ver(name)}"')
        for url, name in (("og.png", "og.png"), ("favicon.png", "icon.png"), ("favicon.ico", "favicon.ico"),
                          ("favicon-32.png", "favicon-32.png"), ("favicon-192.png", "favicon-192.png"),
                          ("apple-touch-icon.png", "icon-180.png"), ("brand/icon.png", "icon.png")):
            v = _asset_ver(name)
            page = page.replace(f'/{url}"', f'/{url}?v={v}"').replace(f'/{url})', f'/{url}?v={v})')
        return web.Response(text=page, content_type="text/html", headers={"Cache-Control": "no-cache"})

    _BRAND = os.path.join(_HERE, "assets", "brand")
    _FILES = {"/og.png": (_BRAND, "og.png"), "/favicon.png": (_BRAND, "icon.png"),
              "/apple-touch-icon.png": (_BRAND, "icon-180.png"), "/icon-512.png": (_BRAND, "icon-512.png"),
              "/brand/icon.png": (_BRAND, "icon.png"),
              "/brand/logo.svg": (_BRAND, "logo-transparent.svg"),
              "/favicon.ico": (_BRAND, "favicon.ico"), "/favicon-32.png": (_BRAND, "favicon-32.png"),
              "/favicon-192.png": (_BRAND, "favicon-192.png"),
              "/brand/email-hero.jpg": (_BRAND, "email-hero.jpg"), "/brand/email-bg.png": (_BRAND, "email-bg.png"),
              "/demo.mp4": (_BRAND, "demo.mp4"), "/lottie.js": (os.path.join(_HERE, "assets", "js"), "lottie_light.min.js"), "/demo.jpg": (_BRAND, "demo.jpg"),
              "/fonts/Inter.ttf": (os.path.join(_HERE, "assets", "fonts"), "Inter.ttf"),
              "/fonts/JetBrainsMono.ttf": (os.path.join(_HERE, "assets", "fonts"), "JetBrainsMono.ttf")}

    async def legal_page(request):
        import legal
        page = legal.render(request.path.strip("/"), origin(request), os.getenv("SUPPORT_EMAIL", "").strip())
        return web.Response(text=page, content_type="text/html", headers={"Cache-Control": "public, max-age=3600"})

    async def static_file(request):
        folder, name = _FILES[request.path]
        return web.FileResponse(os.path.join(folder, name), headers={"Cache-Control": "public, max-age=86400"})

    async def manifest(request):
        return web.json_response({
            "name": "Vex Wallet", "short_name": "Vex", "start_url": "/", "display": "standalone",
            "background_color": "#0b0d12", "theme_color": "#0b0d12",
            "description": "Multi-chain crypto wallet for Telegram and the web.",
            "icons": [{"src": f"/favicon-192.png?v={_asset_ver('favicon-192.png')}", "sizes": "192x192", "type": "image/png"},
                      {"src": f"/icon-512.png?v={_asset_ver('icon-512.png')}", "sizes": "512x512", "type": "image/png", "purpose": "any maskable"}]},
            content_type="application/manifest+json", headers={"Cache-Control": "public, max-age=86400"})

    async def logo(request):
        sym = request.match_info["sym"].upper()
        name = _LOGO_ALIASES.get(sym, sym.lower())
        path = os.path.join(_TOKENS, f"{name}.png")
        if not name.replace("_", "").isalnum() or not os.path.exists(path):
            raise web.HTTPNotFound()
        return web.FileResponse(path, headers={"Cache-Control": "public, max-age=86400"})

    async def gift_image(request):
        name = request.match_info["name"]
        folder = api.gift_dir() if hasattr(api, "gift_dir") else None
        path = os.path.join(folder, name) if folder and re.fullmatch(r"[A-Za-z0-9_-]{4,80}", name) else None
        if not path or not os.path.exists(path):
            raise web.HTTPNotFound()
        with open(path, "rb") as fh:
            head = fh.read(12)
        ctype = ("application/json" if name.endswith("-a") else "video/webm" if name.endswith("-v")
                 else "image/webp" if head[8:12] == b"WEBP" else "image/png" if head.startswith(b"\x89PNG")
                 else "image/jpeg")
        return web.FileResponse(path, headers={"Content-Type": ctype, "Cache-Control": "public, max-age=604800"})

    @web.middleware
    async def security_headers(request, handler):
        resp = await handler(request)
        resp.headers.setdefault("X-Content-Type-Options", "nosniff")
        resp.headers.setdefault("Referrer-Policy", "no-referrer")
        return resp

    async def _body(request):
        try:
            body = await request.json()
        except Exception:
            body = {}
        return body if isinstance(body, dict) else {}

    def respond(data):
        status = 400 if isinstance(data, dict) and data.get("error") else 200
        return web.json_response(data, status=status, headers={"Cache-Control": "no-store"})

    def jpost(fn):
        async def wrapped(request):
            user = user_of(request)
            body = await _body(request)
            if isinstance(body, dict):
                body["_origin"] = origin(request)
                body["_ip"] = client_ip(request)
            return respond(await fn(user["id"], body))
        return wrapped

    def jget(fn):
        async def wrapped(request):
            user = user_of(request)
            return respond(await fn(user["id"], dict(request.query)))
        return wrapped

    def client_ip(request):
        return (request.headers.get("CF-Connecting-IP") or request.headers.get("X-Forwarded-For", "").split(",")[0]
                or request.remote or "?").strip()

    def with_cookie(data, token=None, clear=False, request=None):
        resp = respond(data)
        secure = request is None or request.secure or request.headers.get("X-Forwarded-Proto", "") == "https"
        if token:
            resp.set_cookie(SESSION_COOKIE, token, max_age=30 * 86400, httponly=True, secure=secure,
                            samesite="Lax", path="/")
        if clear:
            resp.del_cookie(SESSION_COOKIE, path="/")
        return resp

    def auth_post(name, sets_cookie=False):
        async def wrapped(request):
            if request.headers.get("X-Vex") != "1":
                deny(403, "Bad request.")
            body = await _body(request)
            fn = getattr(auth, name)
            if sets_cookie:
                res = fn(body) if name == "telegram_login" else await fn(client_ip(request), body)
                data, token = res
                if token and data.get("ok"):
                    uid = auth.session(token)["user_id"]
                    if not api.allowed(uid):
                        auth.end_session(token)
                        return respond({"error": "You are not authorised to use the bot."})
                return with_cookie(data, token, request=request)
            return respond(await fn(client_ip(request), body))
        return wrapped

    async def auth_config(request):
        bot = getattr(api, "bot_username", None)
        return respond({"telegram_bot": bot() if callable(bot) else "", "email": True,
                        "google": bool(auth.google_config())})

    G_STATE = "vex_gstate"

    def google_redirect(request):
        return f"{(os.getenv('MINI_APP_URL') or origin(request)).rstrip('/')}/api/auth/google/callback"

    async def google_start(request):
        if not auth.google_config():
            raise web.HTTPFound("/login")
        state, nonce = secrets.token_urlsafe(24), secrets.token_urlsafe(24)
        mode = "signup" if request.query.get("mode") == "signup" else "login"
        resp = web.HTTPFound(auth.google_auth_url(google_redirect(request), state, nonce))
        secure = request.secure or request.headers.get("X-Forwarded-Proto", "") == "https"
        resp.set_cookie(G_STATE, f"{state}.{nonce}.{mode}", max_age=600, httponly=True, secure=secure,
                        samesite="Lax", path="/api/auth/google")
        raise resp

    async def google_callback(request):
        saved = request.cookies.get(G_STATE, "").split(".")
        mode = saved[2] if len(saved) == 3 else "login"

        def back(err=None, token=None):
            resp = web.HTTPFound(f"/{mode}?err=google_{err}" if err else "/")
            resp.del_cookie(G_STATE, path="/api/auth/google")
            if token:
                secure = request.secure or request.headers.get("X-Forwarded-Proto", "") == "https"
                resp.set_cookie(SESSION_COOKIE, token, max_age=30 * 86400, httponly=True, secure=secure,
                                samesite="Lax", path="/")
            return resp

        state, code = request.query.get("state", ""), request.query.get("code", "")
        if not auth.google_config() or len(saved) != 3 or not code or not hmac.compare_digest(saved[0], state):
            raise back("cancelled" if request.query.get("error") else "failed")
        if not auth.limits.allow(f"google:{client_ip(request)}", 20, 900):
            raise back("busy")
        claims = await auth.google_exchange(code, google_redirect(request), saved[1])
        if not claims:
            raise back("failed")
        data, token = await auth.google_login(claims)
        if not token:
            raise back("linked")
        if not api.allowed(auth.session(token)["user_id"]):
            auth.end_session(token)
            raise back("denied")
        raise back(token=token)

    async def auth_whoami(request):
        sess = web_session(request)
        if sess is None:
            deny(401, "Please log in.")
        return respond(auth.whoami(sess))

    async def auth_link(request):
        if request.headers.get("X-Vex") != "1":
            deny(403, "Bad request.")
        sess = web_session(request)
        if sess is None:
            deny(401, "Please log in.")
        return respond(await auth.link_telegram(sess, await _body(request)))

    async def auth_logout(request):
        if request.headers.get("X-Vex") == "1":
            auth.end_session(request.cookies.get(SESSION_COOKIE, ""))
        return with_cookie({"ok": True}, clear=True, request=request)

    app = web.Application(middlewares=[security_headers], client_max_size=4096)
    if auth is not None:
        app.router.add_get("/api/auth/config", auth_config)
        app.router.add_get("/api/auth/whoami", auth_whoami)
        app.router.add_post("/api/auth/link", auth_link)
        app.router.add_post("/api/auth/logout", auth_logout)
        app.router.add_get("/api/auth/google/start", google_start)
        app.router.add_get("/api/auth/google/callback", google_callback)
        for name, cookie in (("signup", False), ("verify", True), ("login", True), ("forgot", False),
                             ("reset", True), ("resend", False), ("telegram_login", True)):
            app.router.add_post(f"/api/auth/{name.replace('telegram_login', 'telegram')}", auth_post(name, cookie))
    app.router.add_get("/", index)
    app.router.add_get("/logo/{sym}.png", logo)

    async def provider_logo(request):
        name = request.match_info["name"]
        path = os.path.join(_HERE, "assets", "providers", f"{name}.png")
        if not name.isalnum() or not os.path.exists(path):
            raise web.HTTPNotFound()
        return web.FileResponse(path, headers={"Cache-Control": "public, max-age=86400"})
    app.router.add_get("/provider/{name}.png", provider_logo)
    app.router.add_get("/gift/{name}", gift_image)
    for path in _FILES:
        app.router.add_get(path, static_file)
    app.router.add_get("/manifest.webmanifest", manifest)
    async def ext_js(request):
        user = user_of(request)
        if not getattr(api, "owner", lambda _u: False)(user.get("owner", user["id"])):
            raise web.HTTPNotFound()
        with open(os.path.join(_HERE, "owner_ui.js"), encoding="utf-8") as f:
            return web.Response(text=f.read(), content_type="application/javascript",
                                headers={"Cache-Control": "no-store"})

    app.router.add_get("/api/ext", ext_js)
    app.router.add_get("/privacy", legal_page)
    app.router.add_get("/terms", legal_page)
    app.router.add_get(r"/{page:(send|swap|activity|gifts|receive|settings|token|tokens|login|signup|setup|verify|buy|market)(/[^?#]*)?}", index)
    app.router.add_get("/api/balances", handler(api.balances))
    app.router.add_get("/api/deposit", handler(api.deposit))
    app.router.add_get("/api/history", handler(api.history))
    for path, name in (("me", "me"), ("wallets", "wallets"), ("send/assets", "send_assets"),
                       ("addresses", "addresses"), ("swap/options", "swap_options"),
                       ("chart", "chart"), ("gifts", "gifts"), ("nfts", "nfts"),
                       ("tx/status", "tx_status"), ("swap/status", "swap_status"), ("tokens", "tokens"),
                       ("send/resolve", "send_resolve"), ("withdraw/pending", "wd_pending"), ("buy/options", "buy_options"), ("market", "market"), ("buy/quotes", "buy_quotes")):
        if hasattr(api, name):
            app.router.add_get(f"/api/{path}", jget(getattr(api, name)))
    for path, name in (("settings", "settings"), ("wallets/generate", "generate"), ("send/review", "send_review"),
                       ("send/confirm", "send_confirm"), ("swap/quote", "swap_quote"),
                       ("swap/confirm", "swap_confirm"), ("addressbook", "addressbook"), ("pin/set", "pin_set"),
                       ("pin/reset", "pin_reset"), ("phrase", "phrase"), ("backup/verify", "backup_verify"),
                       ("wallets/reset", "wallets_reset"), ("username", "username"),
                       ("bio/challenge", "bio_challenge"), ("bio/enable", "bio_enable"),
                       ("bio/disable", "bio_disable"), ("gifts/transfer", "gift_transfer"),
                       ("gifts/convert", "gift_convert"), ("nfts/send", "nft_send"),
                       ("tokens/manage", "tokens_manage"), ("withdraw/verify", "wd_verify"), ("buy/url", "buy_url")):
        if hasattr(api, name):
            app.router.add_post(f"/api/{path}", jpost(getattr(api, name)))
    return app


async def start(bot_token: str, api, host: str, port: int, auth=None) -> web.AppRunner:
    runner = web.AppRunner(create_app(bot_token, api, auth), access_log=None)
    await runner.setup()
    await web.TCPSite(runner, host, port).start()
    return runner
