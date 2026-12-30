"""Privacy Policy and Terms of Service pages for the Vex website."""
import html
import os
from urllib.parse import urlparse

UPDATED = "20 December 2026"
_HERE = os.path.dirname(os.path.abspath(__file__))

PRIVACY = ("Privacy Policy", "How Vex collects, uses and protects your information.", [
    ("Who we are", """<p>Vex Wallet ("Vex", "we", "us") is a multi-chain crypto wallet available as the Telegram bot
<b>@UseVexBot</b>, its Telegram Mini App, and the website <b>__ORIGIN__</b>. This policy explains what information we
handle when you use any of them.</p>"""),
    ("Information we collect", """<ul>
<li><b>Account details.</b> Your Telegram user ID, name and username when you use Vex in Telegram. On the website: your
email address, a scrypt hash of your password (never the password itself) and, if you use Google sign-in, your Google
account ID, email address and name.</li>
<li><b>Wallet data.</b> The wallet addresses created for you, your recovery phrase and private keys (stored encrypted),
your Vex username, saved addresses, display currency and notification settings.</li>
<li><b>Security data.</b> A hash of your PIN, passkey / biometric public keys (your fingerprint or face never leaves
your device), login sessions, and the IP address and time of sign-ins and code requests, used to stop abuse.</li>
<li><b>Transaction data.</b> Deposits, sends, swaps and gift or NFT transfers you make through Vex. These are also
public on the blockchains themselves.</li>
<li><b>Telegram Business data.</b> Only if you connect Vex in Telegram Business: the gift and Stars information Telegram
shares so Vex can show and transfer your gifts. Vex does not read or store your chats.</li>
</ul>"""),
    ("How we use it", """<ul>
<li>To create your wallets, show balances and history, and carry out the transactions you confirm.</li>
<li>To sign you in, keep your account secure and detect fraud or abuse.</li>
<li>To send you codes and alerts by Telegram message or email (deposits, sends, swaps, security notices).</li>
<li>To answer your support requests and to meet legal obligations.</li>
</ul>
<p>We do not sell your personal information and we do not use it for advertising.</p>"""),
    ("Your recovery phrase and keys", """<p>Your recovery phrase and private keys are encrypted before they are stored, and
are used only to sign transactions you approve with your PIN or biometrics. The phrase is shown only inside the app after
PIN confirmation and is never sent in Telegram chat or by email. Vex staff will never ask you for your PIN, phrase,
password or codes. You can view your phrase at any time and import it into any compatible wallet.</p>"""),
    ("Services we rely on", """<p>Vex shares the minimum information needed with these providers to run the service:</p>
<ul>
<li><b>Telegram</b>: bot messages, Mini App sign-in, gifts and Stars.</li>
<li><b>Google</b>: optional sign-in.</li>
<li><b>Resend</b>: delivers our emails.</li>
<li><b>Cloudflare</b>: hosting network and protection against attacks.</li>
<li><b>Blockchain nodes and explorers</b> (for example TronGrid, Toncenter, TonAPI and public RPC nodes): reading
balances and broadcasting transactions, which involves your public addresses.</li>
<li><b>CoinGecko</b>: prices and charts (no personal data is sent).</li>
<li><b>SideShift and LI.FI</b>: swaps. They receive the addresses and amounts needed to complete a swap you confirm.</li>
<li><b>Fragment</b>: artwork for Telegram collectible gifts.</li>
</ul>
<p>Each provider handles data under its own privacy policy. We may also disclose information when required by law.</p>"""),
    ("Cookies", """<p>The website uses only essential cookies: <code>vex_session</code> keeps you signed in (30 days) and
<code>vex_gstate</code> protects Google sign-in (10 minutes). There are no advertising or tracking cookies.</p>"""),
    ("How long we keep data", """<p>We keep your account and wallet data while your account exists. Sign-in codes expire
after 15 minutes and login sessions after 30 days. Blockchain transactions are permanent and public, and cannot be
deleted by anyone. If you ask us to delete your account, we remove your personal data unless we must keep it by law;
make sure you have backed up your recovery phrase first, because funds on deleted wallets cannot be recovered without
it.</p>"""),
    ("Your choices and rights", """<ul>
<li>See and change your username, currency and alert settings in Settings.</li>
<li>Turn biometrics on or off and change your PIN at any time.</li>
<li>Disconnect Vex from Telegram Business in Telegram Settings.</li>
<li>Ask us for a copy of your data, a correction, or deletion of your account by contacting us below.</li>
</ul>"""),
    ("Security", """<p>We protect your data with encryption, hashed PINs and passwords, PIN and biometric confirmation for
payments, rate limits and HTTPS. No system is perfectly secure, so keep your device, PIN and recovery phrase safe.</p>"""),
    ("Children", """<p>Vex is not intended for anyone under 18, and we do not knowingly collect data from children.</p>"""),
    ("Changes to this policy", """<p>We may update this policy. We will change the date at the top and, for important
changes, tell you in the app or bot.</p>"""),
])

TERMS = ("Terms of Service", "The rules for using Vex. Please read them carefully.", [
    ("Agreement", """<p>By creating a wallet or using Vex Wallet ("Vex") through <b>@UseVexBot</b>, its Telegram Mini App
or <b>__ORIGIN__</b>, you agree to these Terms and to our <a href="/privacy">Privacy Policy</a>. If you do not agree,
do not use Vex.</p>"""),
    ("Eligibility", """<p>You must be at least 18 years old and allowed to use crypto-asset services where you live. You are
responsible for following the laws, including tax laws, that apply to you.</p>"""),
    ("Your wallet", """<ul>
<li>Vex creates your wallets from a 12-word recovery phrase. Before your wallet is created you must set a PIN and
confirm that you have written the phrase down.</li>
<li>Anyone with your recovery phrase can take your funds. Keep it offline and private. Vex will never ask for it.</li>
<li>If you lose both access to your account and your recovery phrase, your funds may be lost permanently.</li>
<li>You are responsible for everything done with your account, PIN, password and devices.</li>
</ul>"""),
    ("Transactions", """<ul>
<li>Blockchain transactions cannot be reversed. Check the address, network, amount and memo before you confirm.
Funds sent to a wrong address or network are usually lost.</li>
<li>Network fees are paid to the blockchain, not to Vex, and can change. The fee shown before you confirm is an
estimate.</li>
<li>Delivery times depend on the blockchain and may be delayed.</li>
</ul>"""),
    ("Swaps", """<p>Swaps are carried out by third-party providers such as SideShift and LI.FI. Quotes can change before a
swap completes, the amount you receive may differ within the shown slippage, and the provider's own terms apply. Vex is
not a party to the exchange and cannot reverse a swap once sent.</p>"""),
    ("Telegram gifts and NFTs", """<p>Showing and transferring Telegram gifts needs Telegram Business and Telegram's
permission, and Telegram's own fees and rules apply. NFT transfers on the GRAM (prev. TON) network cannot be undone.</p>"""),
    ("Prices and information", """<p>Prices, charts and balances come from third parties and are for information only.
Nothing in Vex is financial, investment or tax advice. Crypto prices are volatile and you may lose money.</p>"""),
    ("Acceptable use", """<p>You must not use Vex for money laundering, terrorist financing, fraud, scams, sanctions
evasion or any other illegal activity, or try to hack, overload or reverse-engineer the service. We may limit, suspend
or close accounts involved in such activity or when required by law.</p>"""),
    ("Service availability", """<p>Vex is provided "as is" and "as available". We may change, pause or stop any feature,
and the service may be unavailable because of maintenance, blockchain or provider outages. You can always restore your
wallet in another compatible wallet using your recovery phrase.</p>"""),
    ("Limitation of liability", """<p>To the extent the law allows, Vex is not liable for losses caused by your own
mistakes (such as wrong addresses or a lost recovery phrase), by blockchains, Telegram or other third-party services, by
market movements, or by events outside our reasonable control, nor for any indirect or consequential losses.</p>"""),
    ("Changes and ending", """<p>We may update these Terms. We will change the date at the top and, for important
changes, tell you in the app or bot. Continuing to use Vex means you accept the new Terms. You can stop using Vex at any
time; move your funds out or keep your recovery phrase first.</p>"""),
    ("Governing law", """<p>These Terms are governed by the laws of India, and the courts of India have jurisdiction over
any dispute, unless the law of your country requires otherwise.</p>"""),
])

PAGES = {"privacy": PRIVACY, "terms": TERMS}

CSS = """
@font-face{font-family:Inter;src:url(/fonts/Inter.ttf) format("truetype");font-weight:100 900;font-display:swap}
:root{--bg:#0b0d12;--card:#12151d;--line:#232736;--text:#eef0f6;--muted:#9aa0b8;--acc:#8f95ff}
*{box-sizing:border-box}html{scroll-behavior:smooth}
body{margin:0;background:var(--bg);color:var(--text);font:16px/1.65 Inter,system-ui,-apple-system,Segoe UI,sans-serif;
background-image:radial-gradient(900px 500px at 10% -10%,rgba(110,116,255,.18),transparent 60%),
radial-gradient(700px 420px at 110% 10%,rgba(45,212,191,.08),transparent 60%)}
a{color:var(--acc);text-decoration:none}a:hover{text-decoration:underline}
header{position:sticky;top:0;z-index:3;backdrop-filter:blur(14px);background:rgba(11,13,18,.78);border-bottom:1px solid var(--line)}
.bar{max-width:1080px;margin:auto;display:flex;align-items:center;justify-content:space-between;padding:14px 22px;gap:12px}
.brand{display:flex;align-items:center;gap:10px;color:#fff}.brand:hover{text-decoration:none}
.brand img{width:30px;height:30px}
.wm{display:inline-flex;align-items:baseline;gap:7px;font-weight:800;font-size:21px;letter-spacing:-.4px;color:#fff}
.wm small{font-size:.5em;font-weight:700;letter-spacing:.32em;color:#8d93b3;transform:translateY(-.32em)}
.btn{display:inline-block;padding:9px 16px;border-radius:12px;background:#6e74ff;color:#fff;font-weight:700;font-size:14px}
.btn:hover{text-decoration:none;filter:brightness(1.08)}
.wrap{max-width:1080px;margin:auto;padding:38px 22px 70px;display:grid;grid-template-columns:240px 1fr;gap:44px}
.toc{position:sticky;top:86px;align-self:start;font-size:14px}
.toc b{display:block;color:var(--muted);font-size:12px;letter-spacing:.12em;text-transform:uppercase;margin-bottom:10px}
.toc a{display:block;color:var(--muted);padding:5px 0 5px 12px;border-left:2px solid var(--line)}
.toc a:hover{color:#fff;border-color:var(--acc);text-decoration:none}
.tabs{display:flex;gap:6px;margin-bottom:22px}
.tabs a{padding:7px 14px;border-radius:10px;border:1px solid var(--line);color:var(--muted);font-weight:600;font-size:14px}
.tabs a.on{background:#1b1f2c;color:#fff;border-color:#33384c}.tabs a:hover{text-decoration:none;color:#fff}
h1{font-size:42px;line-height:1.1;letter-spacing:-1px;margin:0 0 10px}
.lead{color:var(--muted);margin:0 0 6px;font-size:18px}.upd{color:#6f7591;font-size:14px;margin:0 0 30px}
section{background:var(--card);border:1px solid var(--line);border-radius:18px;padding:22px 26px;margin-bottom:14px;scroll-margin-top:90px}
h2{font-size:19px;margin:0 0 8px;display:flex;gap:12px;align-items:center}
h2 i{font-style:normal;flex:none;width:28px;height:28px;border-radius:9px;background:rgba(110,116,255,.16);color:var(--acc);
font-size:13px;display:grid;place-items:center}
section p,section ul{margin:8px 0;color:#c9cde0}ul{padding-left:20px}li{margin:6px 0}li::marker{color:var(--acc)}
code{background:#1b1f2c;padding:1px 6px;border-radius:6px;font-size:.9em}
.contact{background:linear-gradient(135deg,rgba(110,116,255,.16),rgba(139,92,246,.08));border-color:#343a5c}
footer{border-top:1px solid var(--line);color:#6f7591;font-size:14px}
footer .bar{flex-wrap:wrap}footer nav{display:flex;gap:18px}
@media(max-width:820px){.wrap{grid-template-columns:1fr;gap:0;padding-top:26px}.toc{display:none}h1{font-size:32px}
section{padding:18px 18px}.bar{padding:12px 16px}}
"""


def render(page: str, origin: str, contact_email: str = "") -> str:
    title, lead, sections = PAGES[page]
    host = urlparse(os.getenv("MINI_APP_URL") or origin or "").hostname or "vexwallet.app"
    e = html.escape
    contact = '<p>Questions or requests about this page: message <a href="https://t.me/UseVexBot">@UseVexBot</a> on Telegram'
    if contact_email:
        contact += f' or email <a href="mailto:{e(contact_email)}">{e(contact_email)}</a>'
    contact += ".</p>"
    sections = list(sections) + [("Contact us", contact)]
    toc = "".join(f'<a href="#s{i}">{e(h)}</a>' for i, (h, _) in enumerate(sections, 1))
    body = "".join(
        f'<section id="s{i}"{" class=contact" if h == "Contact us" else ""}><h2><i>{i}</i>{e(h)}</h2>'
        f'{b.replace("__ORIGIN__", e(host))}</section>' for i, (h, b) in enumerate(sections, 1))
    tabs = "".join(f'<a href="/{k}" class="{"on" if k == page else ""}">{e(v[0])}</a>' for k, v in PAGES.items())
    desc = f"{title} for Vex Wallet, the multi-chain crypto wallet for Telegram and the web."
    return f"""<!doctype html><html lang="en"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1"><title>{e(title)} · Vex Wallet</title>
<meta name="description" content="{e(desc)}"><meta name="theme-color" content="#0b0d12">
<link rel="canonical" href="https://{host}/{page}"><link rel="icon" href="/favicon.ico" sizes="any"><link rel="icon" type="image/png" sizes="32x32" href="/favicon-32.png">
<meta property="og:title" content="{e(title)} · Vex Wallet"><meta property="og:description" content="{e(desc)}">
<meta property="og:image" content="https://{host}/og.png"><style>{CSS}</style></head><body>
<header><div class="bar"><a class="brand" href="/"><img src="/brand/logo.svg" alt=""><span class="wm">Vex<small>WALLET</small></span></a>
<a class="btn" href="/">Open Vex</a></div></header>
<div class="wrap"><nav class="toc"><b>On this page</b>{toc}</nav><main>
<div class="tabs">{tabs}</div><h1>{e(title)}</h1><p class="lead">{e(lead)}</p><p class="upd">Last updated: {UPDATED}</p>
{body}</main></div>
<footer><div class="bar"><span>© Vex Wallet · Vex never asks for your PIN or recovery phrase.</span>
<nav><a href="/privacy">Privacy</a><a href="/terms">Terms</a><a href="https://t.me/UseVexBot">Telegram</a></nav></div></footer>
</body></html>"""
