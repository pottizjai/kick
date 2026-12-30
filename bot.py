"""pottizjai - Kick chat bot, hosted on Render.
Log in once at https://YOUR-APP.onrender.com/login?key=YOUR_ADMIN_KEY
"""
import base64, faulthandler, hashlib, json, os, random, secrets, threading, time
from urllib.parse import urlencode

import requests
from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import padding
from flask import Flask, abort, redirect, request

CLIENT_ID = os.getenv("KICK_CLIENT_ID", "")
CLIENT_SECRET = os.getenv("KICK_CLIENT_SECRET", "")
CHANNEL = os.getenv("KICK_CHANNEL", "whatisjaii")
BOT_NAME = os.getenv("BOT_NAME", "pottizjai")

API = "https://api.kick.com/public/v1"
TOKEN_URL = "https://id.kick.com/oauth/token"
# RENDER_EXTERNAL_URL is set by Render automatically
BASE_URL = os.getenv("RENDER_EXTERNAL_URL", "http://localhost:8000").rstrip("/")
REDIRECT_URI = f"{BASE_URL}/callback"
ADMIN_KEY = os.getenv("ADMIN_KEY", "")
REDIS_URL = os.getenv("UPSTASH_REDIS_REST_URL", "").rstrip("/")
REDIS_TOKEN = os.getenv("UPSTASH_REDIS_REST_TOKEN", "")

http = requests.Session()
http.headers["User-Agent"] = f"{BOT_NAME}-bot/1.0"

# ---------- EDIT YOUR COMMANDS HERE ----------
COMMANDS = {
    "!hello": "Hey {user}! Welcome to the stream",
    "!discord": "Join the Discord: https://discord.gg/YOUR-LINK",
    "!socials": "Follow whatisjaii: YOUR-LINKS-HERE",
    "!lurk": "{user} is now lurking. Enjoy!",
}
COOLDOWN = 5  # seconds before the same command can fire again

# fun commands (points are pretend and have no money value)
GAMES = ("!points", "!gamble", "!slots", "!dice", "!flip", "!8ball", "!love", "!rps")
START_POINTS = 100


def check(r):
    if not r.ok:
        raise RuntimeError(f"Kick API {r.status_code} for {r.url}: {r.text[:300]}")
    return r.json()


# ---------- token storage (Upstash, survives restarts) ----------
def redis(*command):
    r = http.post(REDIS_URL, json=list(command), timeout=10,
                  headers={"Authorization": f"Bearer {REDIS_TOKEN}"})
    return check(r).get("result")


def load_token():
    raw = redis("GET", "kick_token")
    return json.loads(raw) if raw else None


def save_token(data):
    data["expires_at"] = time.time() + int(data["expires_in"]) - 60
    redis("SET", "kick_token", json.dumps(data))


token_lock = threading.Lock()


def bot_token():
    with token_lock:
        t = load_token()
        if not t:
            raise RuntimeError("Bot is not logged in yet: open /login")
        if time.time() >= t["expires_at"]:
            t = check(http.post(TOKEN_URL, data={
                "grant_type": "refresh_token", "client_id": CLIENT_ID,
                "client_secret": CLIENT_SECRET,
                "refresh_token": t["refresh_token"]}, timeout=15))
            save_token(t)
        return t["access_token"]


def bearer(token):
    return {"Authorization": f"Bearer {token}"}


# ---------- setup ----------
broadcaster_id = None
bot_user_id = None
public_key = None
setup_lock = threading.Lock()


def setup():
    """Find the channel, fetch Kick's signing key, subscribe to its chat."""
    global broadcaster_id, public_key
    pem = check(http.get(f"{API}/public-key", timeout=15))["data"]["public_key"]
    public_key = serialization.load_pem_public_key(pem.encode())
    app_token = check(http.post(TOKEN_URL, data={
        "grant_type": "client_credentials", "client_id": CLIENT_ID,
        "client_secret": CLIENT_SECRET}, timeout=15))["access_token"]
    channel = check(http.get(f"{API}/channels", params={"slug": CHANNEL},
                             headers=bearer(app_token), timeout=15))["data"]
    if not channel:
        raise RuntimeError(f"Channel '{CHANNEL}' not found")
    broadcaster_id = channel[0]["broadcaster_user_id"]
    out = check(http.post(f"{API}/events/subscriptions", headers=bearer(app_token), json={
        "broadcaster_user_id": broadcaster_id, "method": "webhook",
        "events": [{"name": "chat.message.sent", "version": 1}]}, timeout=15))
    print("Subscribed to", CHANNEL, out.get("data"), flush=True)


def load_bot_user():
    global bot_user_id
    me = check(http.get(f"{API}/users", headers=bearer(bot_token()), timeout=15))["data"][0]
    bot_user_id = me["user_id"]
    print("Logged in as", me["name"], flush=True)


def start():
    for step in (setup, load_bot_user):
        try:
            step()
        except Exception as e:
            print(f"{step.__name__} failed:", e, flush=True)


# ---------- chat ----------
def send(text):
    # if still running after 20s, print where every thread is stuck
    faulthandler.dump_traceback_later(20)
    try:
        print("Sending:", text, flush=True)
        token = bot_token()
        print("Got token, posting to Kick", flush=True)
        r = http.post(f"{API}/chat", headers=bearer(token), json={
            "type": "user", "broadcaster_user_id": broadcaster_id,
            "content": text[:500]}, timeout=15)
        print("Kick replied:", r.status_code, r.text[:500], flush=True)
    except Exception as e:
        print("Send failed:", repr(e), flush=True)
    finally:
        faulthandler.cancel_dump_traceback_later()


last_used = {}
seen = {}
points_lock = threading.Lock()


def get_points(uid):
    redis("HSETNX", "kick_points", uid, START_POINTS)
    pts = int(redis("HGET", "kick_points", uid))
    if pts <= 0:  # free refill when broke
        pts = START_POINTS
        redis("HSET", "kick_points", uid, pts)
    return pts


def play(cmd, args, sender):
    name, uid = sender["username"], sender["user_id"]
    if cmd == "!dice":
        return f"{name} rolled a {random.randint(1, 6)}"
    if cmd == "!flip":
        return f"{name} flipped {random.choice(['heads', 'tails'])}"
    if cmd == "!8ball":
        return f"{name}: " + random.choice(["Yes", "No", "Maybe", "Ask again later",
                                            "Definitely", "Not a chance"])
    if cmd == "!love":
        target = " ".join(args) or "chess"
        return f"{name} + {target} = {random.randint(0, 100)}% love"
    if cmd == "!rps":
        if not args or args[0] not in ("rock", "paper", "scissors"):
            return f"{name}, use !rps rock, paper or scissors"
        mine = random.choice(["rock", "paper", "scissors"])
        beats = {"rock": "scissors", "paper": "rock", "scissors": "paper"}
        result = "Draw" if mine == args[0] else "You win" if beats[args[0]] == mine else "I win"
        return f"{name}: I picked {mine}. {result}!"

    with points_lock:
        pts = get_points(uid)
        if cmd == "!points":
            return f"{name} has {pts} points"
        word = args[0] if args else "10"
        bet = pts if word == "all" else int(word) if word.isdecimal() else 0
        if not 0 < bet <= pts:
            return f"{name}, bet between 1 and {pts} points (or all)"
        if cmd == "!gamble":
            change = bet if random.random() < 0.45 else -bet
            shown = "won" if change > 0 else "lost"
        else:  # !slots
            reels = [random.choice("🍒🍋⭐💎") for _ in range(3)]
            same = len(set(reels))
            change = bet * 5 if same == 1 else 0 if same == 2 else -bet
            outcome = "won" if change > 0 else "kept your bet" if change == 0 else "lost"
            shown = " ".join(reels) + " " + outcome
        total = redis("HINCRBY", "kick_points", uid, change)
        amount = f" {abs(change)}" if change else ""
        return f"{name}: {shown}{amount}. Balance: {total}"


def reply_for(msg):
    """Return the text to send for a chat message, or None."""
    sender = msg["sender"]
    if sender["user_id"] == bot_user_id:
        return None
    if msg["broadcaster"]["user_id"] != broadcaster_id:
        return None
    words = msg.get("content", "").strip().lower().split()
    if not words:
        return None
    cmd, now = words[0], time.time()
    if cmd in GAMES:  # cooldown is per viewer for games
        key = (cmd, sender["user_id"])
        if now - last_used.get(key, 0) < COOLDOWN:
            return None
        last_used[key] = now
        try:
            return play(cmd, words[1:], sender)
        except Exception as e:
            print("Game failed:", repr(e), flush=True)
            return None
    if cmd == "!commands":
        text = "Commands: " + " ".join([*COMMANDS, *GAMES])
    elif cmd in COMMANDS:
        text = COMMANDS[cmd].format(user=sender["username"])
    else:
        return None
    if now - last_used.get(cmd, 0) < COOLDOWN:
        return None
    last_used[cmd] = now
    return text


app = Flask(__name__)


pending = {}  # login state -> PKCE verifier


@app.get("/")
@app.get("/health")
def health():
    return "ok"


@app.get("/login")
def login():
    if not ADMIN_KEY or not secrets.compare_digest(
            request.args.get("key", "").encode(), ADMIN_KEY.encode()):
        abort(403)
    verifier = secrets.token_urlsafe(64)
    state = secrets.token_urlsafe(16)
    pending[state] = verifier
    challenge = base64.urlsafe_b64encode(
        hashlib.sha256(verifier.encode()).digest()).decode().rstrip("=")
    return redirect("https://id.kick.com/oauth/authorize?" + urlencode({
        "response_type": "code", "client_id": CLIENT_ID,
        "redirect_uri": REDIRECT_URI, "scope": "user:read channel:read chat:write",
        "code_challenge": challenge, "code_challenge_method": "S256", "state": state}))


@app.get("/callback")
def callback():
    verifier = pending.pop(request.args.get("state", ""), None)
    code = request.args.get("code")
    if not verifier or not code:
        abort(400)
    save_token(check(http.post(TOKEN_URL, data={
        "grant_type": "authorization_code", "client_id": CLIENT_ID,
        "client_secret": CLIENT_SECRET, "redirect_uri": REDIRECT_URI,
        "code_verifier": verifier, "code": code}, timeout=15)))
    start()
    return "Logged in. Check the Render logs to confirm the account name."


@app.post("/webhook")
def webhook():
    mid = request.headers.get("Kick-Event-Message-Id", "")
    ts = request.headers.get("Kick-Event-Message-Timestamp", "")
    body = request.get_data()
    if public_key is None or bot_user_id is None:
        with setup_lock:
            if public_key is None or bot_user_id is None:
                print("Running setup from webhook", flush=True)
                start()
        if public_key is None:
            abort(503)
    try:
        public_key.verify(
            base64.b64decode(request.headers.get("Kick-Event-Signature", "")),
            f"{mid}.{ts}.".encode() + body, padding.PKCS1v15(), hashes.SHA256())
    except (InvalidSignature, ValueError):
        abort(401)
    if mid in seen:
        return "", 200
    seen[mid] = True
    if len(seen) > 1000:
        seen.pop(next(iter(seen)))
    if request.headers.get("Kick-Event-Type") == "chat.message.sent":
        msg = json.loads(body)
        content = msg.get("content") or ""
        print(f"{msg['sender']['username']}: {content}", flush=True)
        text = reply_for(msg)
        if content.startswith("!"):
            print("reply:", text, "| sender:", msg["sender"]["user_id"],
                  "bot:", bot_user_id, "| channel:", msg["broadcaster"]["user_id"],
                  "expected:", broadcaster_id, flush=True)
        if text:
            threading.Thread(target=send, args=(text,), daemon=True).start()
    return "", 200


if CLIENT_ID and REDIS_URL:
    threading.Thread(target=start, daemon=True).start()
