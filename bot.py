"""
Kick chat bot — hosted on Render.

Uses Kick's official public API (api.kick.com/public/v1) with the OAuth token
obtained via /login. Commands:
  - !uptime      -> real data from GET /public/v1/channels (stream.is_live/start_time)
  - !followage   -> APPROXIMATION: first time the bot saw the user chat
  - !watchtime   -> APPROXIMATION: minutes of chat activity tracked locally
  - !give        -> local points transfer (Redis)
  - !commands    -> auto-generated command list
"""
import os
import time
import hmac
import json
import hashlib
import base64
import random
import secrets
import threading
import faulthandler
from datetime import datetime, timezone
from urllib.parse import urlencode

import requests
from flask import Flask, request, redirect

from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import padding

faulthandler.enable()

# ---------- Config ----------
CLIENT_ID = os.environ.get("KICK_CLIENT_ID", "")
CLIENT_SECRET = os.environ.get("KICK_CLIENT_SECRET", "")
CHANNEL = os.environ.get("KICK_CHANNEL", "whatisjaii")
BOT_NAME = os.environ.get("BOT_NAME", "pottizjai")
ADMIN_KEY = os.environ.get("ADMIN_KEY", "")
REDIS_URL = os.environ.get("UPSTASH_REDIS_REST_URL", "")
REDIS_TOKEN = os.environ.get("UPSTASH_REDIS_REST_TOKEN", "")
BASE_URL = os.environ.get("RENDER_EXTERNAL_URL", "")
KICK_PUBLIC_KEY_PEM = os.environ.get("KICK_PUBLIC_KEY", "")

START_POINTS = 100
COOLDOWN = 5

# ---------- Static commands ----------
COMMANDS = {
    "!discord": "Join the Discord: https://discord.gg/jai",
    "!socials": "Instagram : https://instagram.com/whatisjai",
    "!lurk": "Enjoy your lurk! 👀",
}

GAMES = (
    "!points", "!gamble", "!slots",
    "!dice", "!flip", "!8ball", "!love", "!rps",
)

# ---------- Redis helpers ----------
def redis(command, *args):
    r = requests.post(
        REDIS_URL,
        headers={"Authorization": f"Bearer {REDIS_TOKEN}"},
        json=[command, *args],
        timeout=10,
    )
    r.raise_for_status()
    return r.json().get("result")

def get_points(user):
    key = user.lower()
    val = redis("HGET", "kick_points", key)
    if val is None:
        redis("HSET", "kick_points", key, START_POINTS)
        return START_POINTS
    return int(val)

def set_points(user, points):
    key = user.lower()
    if points <= 0:
        points = START_POINTS
    redis("HSET", "kick_points", key, points)
    return points

def cooldown_ok(user, cmd, seconds=COOLDOWN):
    key = f"cooldown:{user.lower()}:{cmd}"
    if redis("GET", key):
        return False
    redis("SET", key, "1", "EX", seconds)
    return True

# ---------- Activity tracking (feeds !followage / !watchtime) ----------
def track_activity(user):
    """Called for every chat message. Best-effort proxy for followage/watchtime."""
    key = user.lower()
    now = int(time.time())
    # First time we ever saw this user -> "followage" proxy
    redis("HSETNX", "kick_first_seen", key, now)
    # Watchtime proxy: credit 1 minute if user chatted <5 min ago
    # and hasn't been credited in the last 60 seconds.
    last_active = redis("HGET", "kick_last_active", key)
    last_credit = redis("HGET", "kick_last_watch_credit", key)
    redis("HSET", "kick_last_active", key, now)
    if last_active and now - int(last_active) < 300:
        if not last_credit or now - int(last_credit) >= 60:
            redis("HINCRBY", "kick_watch_minutes", key, 1)
            redis("HSET", "kick_last_watch_credit", key, now)

def format_duration(seconds):
    days, rem = divmod(int(seconds), 86400)
    hours, rem = divmod(rem, 3600)
    minutes = rem // 60
    parts = []
    if days:
        parts.append(f"{days}d")
    if hours:
        parts.append(f"{hours}h")
    parts.append(f"{minutes}m")
    return " ".join(parts)

# ---------- Kick channel info (for !uptime) ----------
_channel_cache = {"ts": 0.0, "data": None}

def get_channel_info():
    """GET /public/v1/channels?slug=...  (cached ~15s)."""
    if _channel_cache["data"] and time.time() - _channel_cache["ts"] < 15:
        return _channel_cache["data"]
    token = access_token()
    if not token:
        return None
    r = requests.get(
        "https://api.kick.com/public/v1/channels",
        params={"slug": CHANNEL},
        headers={"Authorization": f"Bearer {token}"},
        timeout=10,
    )
    if not r.ok:
        print("channel info failed:", r.status_code, r.text)
        return None
    data = (r.json().get("data") or [])
    info = data[0] if data else None
    _channel_cache.update(ts=time.time(), data=info)
    return info

# ---------- Token handling ----------
_token_lock = threading.Lock()
_access_token = None

def get_tokens():
    raw = redis("GET", "kick_token")
    return json.loads(raw) if raw else None

def save_tokens(data):
    redis("SET", "kick_token", json.dumps(data))

def refresh_access_token():
    global _access_token
    with _token_lock:
        tokens = get_tokens()
        if not tokens:
            return None
        r = requests.post(
            "https://id.kick.com/oauth/token",
            data={
                "grant_type": "refresh_token",
                "refresh_token": tokens["refresh_token"],
                "client_id": CLIENT_ID,
                "client_secret": CLIENT_SECRET,
            },
            timeout=10,
        )
        if r.ok:
            data = r.json()
            data["expires_at"] = time.time() + data.get("expires_in", 3600)
            save_tokens(data)
            _access_token = data["access_token"]
            return _access_token
        return None

def access_token():
    global _access_token
    if _access_token:
        return _access_token
    tokens = get_tokens()
    if not tokens:
        return None
    if tokens.get("expires_at", 0) < time.time() + 60:
        return refresh_access_token()
    _access_token = tokens["access_token"]
    return _access_token

# ---------- Game logic ----------
def parse_bet(parts, user):
    if len(parts) < 2:
        return None
    try:
        bet = int(parts[1])
    except ValueError:
        return None
    return bet if bet > 0 else None

def handle_game(user, cmd, parts):
    if not cooldown_ok(user, cmd):
        return None

    if cmd == "!points":
        return f"@{user} you have {get_points(user)} points."

    if cmd == "!gamble":
        bet = parse_bet(parts, user)
        if bet is None:
            return f"@{user} usage: !gamble <amount>"
        pts = get_points(user)
        if bet > pts:
            return f"@{user} you only have {pts} points."
        if random.random() < 0.45:
            pts = set_points(user, pts + bet)
            return f"@{user} won {bet}! You now have {pts} points."
        pts = set_points(user, pts - bet)
        return f"@{user} lost {bet}. You now have {pts} points."

    if cmd == "!slots":
        bet = parse_bet(parts, user)
        if bet is None:
            return f"@{user} usage: !slots <amount>"
        pts = get_points(user)
        if bet > pts:
            return f"@{user} you only have {pts} points."
        reels = ["🍒", "🍋", "🍊", "🍇", "💎", "7️⃣"]
        line = [random.choice(reels) for _ in range(3)]
        shown = " ".join(line)
        if line[0] == line[1] == line[2]:
            pts = set_points(user, pts + bet * 5)
            return f"@{user} 🎰 {shown} — JACKPOT! +{bet*5}. Balance: {pts}"
        pts = set_points(user, pts - bet)
        return f"@{user} 🎰 {shown} — no win. Balance: {pts}"

    if cmd == "!dice":
        return f"@{user} 🎲 rolled {random.randint(1, 6)}"

    if cmd == "!flip":
        return f"@{user} 🪙 {random.choice(['Heads', 'Tails'])}"

    if cmd == "!8ball":
        answers = [
            "Yes.", "No.", "Maybe...", "Ask again later.",
            "Definitely!", "Absolutely not.", "Outlook good.",
        ]
        return f"@{user} 🎱 {random.choice(answers)}"

    if cmd == "!love":
        return f"@{user} 💕 love score: {random.randint(0, 100)}%"

    if cmd == "!rps":
        choices = ["rock", "paper", "scissors"]
        if len(parts) < 2 or parts[1] not in choices:
            return f"@{user} usage: !rps rock|paper|scissors"
        player = parts[1]
        bot = random.choice(choices)
        if player == bot:
            return f"@{user} both chose {bot} — tie!"
        wins = {("rock", "scissors"), ("paper", "rock"), ("scissors", "paper")}
        if (player, bot) in wins:
            return f"@{user} {player} beats {bot} — you win!"
        return f"@{user} {bot} beats {player} — you lose!"

    return None

# ---------- New info/economy commands ----------
def handle_uptime(user):
    if not cooldown_ok(user, "!uptime", 10):
        return None
    info = get_channel_info()
    if not info:
        return f"@{user} couldn't fetch channel info right now."
    stream = info.get("stream") or {}
    if not stream.get("is_live"):
        return f"@{user} {CHANNEL} is currently offline."
    start = stream.get("start_time")
    try:
        dt = datetime.fromisoformat(start.replace("Z", "+00:00"))
        elapsed = (datetime.now(timezone.utc) - dt).total_seconds()
        return f"@{user} {CHANNEL} has been live for {format_duration(elapsed)}."
    except Exception:
        return f"@{user} {CHANNEL} is live, but the start time was unreadable."

def handle_followage(user, parts):
    if not cooldown_ok(user, "!followage", 10):
        return None
    target = parts[1].lstrip("@").lower() if len(parts) > 1 else user.lower()
    ts = redis("HGET", "kick_first_seen", target)
    if not ts:
        return f"@{user} I haven't seen @{target} in chat yet — no history to report."
    elapsed = time.time() - int(ts)
    return (
        f"@{user} @{target} has been around for about {format_duration(elapsed)} "
        f"(first seen in chat — Kick doesn't expose exact follow dates)."
    )

def handle_watchtime(user, parts):
    if not cooldown_ok(user, "!watchtime", 10):
        return None
    target = parts[1].lstrip("@").lower() if len(parts) > 1 else user.lower()
    mins = int(redis("HGET", "kick_watch_minutes", target) or 0)
    hours, rem = divmod(mins, 60)
    pretty = f"{hours}h {rem}m" if hours else f"{rem}m"
    return (
        f"@{user} @{target} has roughly {pretty} of tracked chat activity "
        f"(activity-based estimate — Kick has no watchtime API)."
    )

def handle_give(user, parts):
    if len(parts) < 3:
        return f"@{user} usage: !give <user> <amount>"
    target = parts[1].lstrip("@")
    try:
        amount = int(parts[2])
    except ValueError:
        return f"@{user} amount must be a number."
    if amount <= 0:
        return f"@{user} amount must be positive."
    if target.lower() == user.lower():
        return f"@{user} you can't give points to yourself."
    if not cooldown_ok(user, "!give", 15):
        return None
    sender_pts = get_points(user)
    if amount > sender_pts:
        return f"@{user} you only have {sender_pts} points."
    set_points(user, sender_pts - amount)
    target_pts = get_points(target) + amount
    set_points(target, target_pts)
    return f"@{user} gave {amount} points to @{target}. You now have {sender_pts - amount}."

def list_commands():
    names = (
        sorted(COMMANDS.keys())
        + sorted(GAMES)
        + ["!commands", "!help", "!uptime", "!followage", "!watchtime", "!give"]
    )
    return "Commands: " + " ".join(names)

# ---------- Message dispatch ----------
def reply_for(user, content):
    if not user or user == BOT_NAME:
        return None
    text = (content or "").strip()
    lower = text.lower()
    if not lower:
        return None

    track_activity(user)

    if lower in COMMANDS:
        return COMMANDS[lower]
    if lower in ("!commands", "!help"):
        return list_commands()

    parts = lower.split()
    cmd = parts[0]

    if cmd in GAMES:
        return handle_game(user, cmd, parts)
    if cmd == "!uptime":
        return handle_uptime(user)
    if cmd == "!followage":
        return handle_followage(user, parts)
    if cmd == "!watchtime":
        return handle_watchtime(user, parts)
    if cmd == "!give":
        return handle_give(user, parts)
    return None

# ---------- Kick API ----------
def send_chat(message):
    token = access_token()
    broadcaster_id = redis("GET", "broadcaster_id")
    if not token or not broadcaster_id:
        return
    requests.post(
        "https://api.kick.com/public/v1/chat",
        headers={
            "Authorization": f"Bearer {token}",
            "Content-Type": "application/json",
        },
        json={
            "content": message[:500],
            "type": "bot",
            "broadcaster_user_id": int(broadcaster_id),
        },
        timeout=10,
    )

def verify_signature(body: bytes, signature_b64: str) -> bool:
    if not KICK_PUBLIC_KEY_PEM or not signature_b64:
        return False
    try:
        pub = serialization.load_pem_public_key(KICK_PUBLIC_KEY_PEM.encode())
        sig = base64.b64decode(signature_b64)
        pub.verify(sig, body, padding.PKCS1v15(), hashes.SHA256())
        return True
    except Exception:
        return False

def setup():
    token = access_token()
    if not token:
        print("setup: no access token")
        return
    r = requests.get(
        "https://api.kick.com/public/v1/channels",
        params={"slug": CHANNEL},
        headers={"Authorization": f"Bearer {token}"},
        timeout=10,
    )
    if not r.ok:
        print("setup: channel lookup failed:", r.text)
        return
    data = r.json().get("data") or []
    if not data:
        print("setup: channel not found")
        return
    broadcaster_id = data[0]["broadcaster_user_id"]
    redis("SET", "broadcaster_id", broadcaster_id)
    r = requests.post(
        "https://api.kick.com/public/v1/events/subscriptions",
        headers={
            "Authorization": f"Bearer {token}",
            "Content-Type": "application/json",
        },
        json={
            "broadcaster_user_id": broadcaster_id,
            "events": [{"name": "chat.message.sent", "version": 1}],
            "method": "webhook",
            "callback": f"{BASE_URL}/webhook",
        },
        timeout=10,
    )
    print("setup subscribe:", r.status_code, r.text)

# ---------- Flask ----------
app = Flask(__name__)

@app.route("/")
def index():
    return "Kick bot running."

@app.route("/login")
def login():
    key = request.args.get("key", "")
    if not ADMIN_KEY or not hmac.compare_digest(key, ADMIN_KEY):
        return "unauthorized", 401
    verifier = base64.urlsafe_b64encode(
        secrets.token_bytes(32)
    ).rstrip(b"=").decode()
    challenge = base64.urlsafe_b64encode(
        hashlib.sha256(verifier.encode()).digest()
    ).rstrip(b"=").decode()
    redis("SET", "pkce_verifier", verifier, "EX", 600)
    params = {
        "response_type": "code",
        "client_id": CLIENT_ID,
        "redirect_uri": f"{BASE_URL}/callback",
        # channel:read is what /public/v1/channels (used by !uptime) requires
        "scope": "user:read channel:read chat:write",
        "code_challenge": challenge,
        "code_challenge_method": "S256",
        "state": secrets.token_urlsafe(16),
    }
    return redirect("https://id.kick.com/oauth/authorize?" + urlencode(params))

@app.route("/callback")
def callback():
    code = request.args.get("code")
    if not code:
        return "missing code", 400
    verifier = redis("GET", "pkce_verifier")
    r = requests.post(
        "https://id.kick.com/oauth/token",
        data={
            "grant_type": "authorization_code",
            "code": code,
            "redirect_uri": f"{BASE_URL}/callback",
            "client_id": CLIENT_ID,
            "client_secret": CLIENT_SECRET,
            "code_verifier": verifier,
        },
        timeout=10,
    )
    if not r.ok:
        return f"token error: {r.text}", 400
    data = r.json()
    data["expires_at"] = time.time() + data.get("expires_in", 3600)
    save_tokens(data)
    setup()
    return "ok"

@app.route("/webhook", methods=["POST"])
def webhook():
    body = request.get_data()
    sig = request.headers.get("Kick-Signature", "")
    if not verify_signature(body, sig):
        return "invalid signature", 401
    payload = request.get_json(force=True, silent=True) or {}
    if payload.get("name") == "chat.message.sent":
        data = payload.get("data", {})
        user = (data.get("sender") or {}).get("username", "")
        content = data.get("content", "")
        broadcaster = (data.get("broadcaster") or {}).get("username", CHANNEL)
        if broadcaster.lower() != CHANNEL.lower():
            return "ignored", 200
        reply = reply_for(user, content)
        if reply:
            send_chat(reply)
    return "ok", 200

if __name__ == "__main__":
    app.run(host="0.0.0.0", port=int(os.environ.get("PORT", 5000)))
