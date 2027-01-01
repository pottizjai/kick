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
BASE_URL = os.getenv("RENDER_EXTERNAL_URL", "http://localhost:8000").rstrip("/")
REDIRECT_URI = f"{BASE_URL}/callback"
ADMIN_KEY = os.getenv("ADMIN_KEY", "")
REDIS_URL = os.getenv("UPSTASH_REDIS_REST_URL", "").rstrip("/")
REDIS_TOKEN = os.getenv("UPSTASH_REDIS_REST_TOKEN", "")

http = requests.Session()
http.headers["User-Agent"] = f"{BOT_NAME}-bot/1.0"
http.trust_env = False  # skip .netrc lookup (fixes Python 3.14 import-lock deadlock)

# ---------- EDIT YOUR COMMANDS HERE ----------
COMMANDS = {
    "!discord": "Join the Discord: https://discord.gg/jai",
    "!socials": "Instagram : https://instagram.com/whatisjai",
    "!lurk": "{user} is now lurking. Enjoy!",
}
COOLDOWN = 5

GAMES = (
    "!points", "!gamble", "!slots", "!dice", "!flip", "!8ball", "!love", "!rps",
    "!hug", "!highfive", "!cookie",
    "!rizz", "!risk", "!braincells", "!shrimp",
    "!dadjoke", "!jumble", "!coinflip",
    "!cancel", "!1v1",
)
START_POINTS = 100

# ============================================================
# ADMIN COMMANDS
# !addcmd / !delcmd / !gambling / !on / !off / !give / !take
# ============================================================
ADMIN_USER_IDS = {"1990810", "105020398"}  # these users get the admin commands
CUSTOM_CMDS_KEY = "kick_custom_commands"
custom_cmds_cache = {"ts": 0.0, "data": {}}

GAMBLING_OFF_KEY = "kick_gambling_off"
MAX_GRANT = 1_000_000

DISABLED_CMDS_KEY = "kick_disabled_commands"
disabled_cache = {"ts": 0.0, "data": set()}

# ============================================================
# STREAMER QUOTES — ADD YOUR QUOTES HERE
# ============================================================
STREAMER_QUOTES = [
    "BAN THAT GUY",
    # add more below, one per line:
    # "another quote here",
]
chat_quotes = []

DAD_JOKES = [
    "Why don't scientists trust atoms? Because they make up everything!",
    "I'm reading a book about anti-gravity. It's impossible to put down!",
    "Why did the scarecrow win an award? He was outstanding in his field!",
    "What do you call a fake noodle? An impasta!",
    "Why don't eggs tell jokes? They'd crack each other up!",
    "I used to hate facial hair, but then it grew on me.",
    "What do you call a bear with no teeth? A gummy bear!",
    "Why did the math book look sad? It had too many problems.",
    "I'm on a seafood diet. I see food and I eat it.",
    "What do you call cheese that isn't yours? Nacho cheese!",
]

JUMBLE_WORDS = [
    "stream", "chat", "kick", "pizza", "gaming", "victory", "banana",
    "rocket", "wizard", "dragon", "coffee", "monster", "legend",
]

CANCEL_LINES = [
    "you can't cancel the stream, you can only cancel yourself",
    "cancel denied, -100 aura",
    "the cancel button broke, try again never",
    "you're cancelled? bold of you to think you had status",
    "cancel culture strikes again -50 aura",
]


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

# ---------- in-memory state (NO Redis here — avoids the deadlock) ----------
user_ids = {}
usernames = {}
recent_chatters = {}
pending_duels = {}
duels_lock = threading.Lock()


def track_user(sender):
    uid = sender["user_id"]
    uname = sender["username"]
    user_ids[uname.lower()] = uid
    usernames[uid] = uname
    recent_chatters.pop(uid, None)
    recent_chatters[uid] = uname
    if len(recent_chatters) > 200:
        oldest_uid = next(iter(recent_chatters))
        oldest_name = recent_chatters.pop(oldest_uid)
        user_ids.pop(oldest_name.lower(), None)
        usernames.pop(oldest_uid, None)


def get_points(uid):
    redis("HSETNX", "kick_points", uid, START_POINTS)
    pts = int(redis("HGET", "kick_points", uid))
    if pts <= 0:
        pts = START_POINTS
        redis("HSET", "kick_points", uid, pts)
    return pts


# ---------- custom command persistence ----------
def load_custom_cmds(force=False):
    """Fetch the custom-command hash from Redis, cached 10s."""
    now = time.time()
    if not force and now - custom_cmds_cache["ts"] < 10:
        return custom_cmds_cache["data"]
    raw = redis("HGETALL", CUSTOM_CMDS_KEY) or []
    data = {}
    for i in range(0, len(raw) - 1, 2):
        data[raw[i]] = raw[i + 1]
    custom_cmds_cache.update(ts=now, data=data)
    return data


def save_custom_cmd(cmd, output):
    redis("HSET", CUSTOM_CMDS_KEY, cmd, output)
    custom_cmds_cache["ts"] = 0.0


def delete_custom_cmd(cmd):
    redis("HDEL", CUSTOM_CMDS_KEY, cmd)
    custom_cmds_cache["ts"] = 0.0


def is_admin(sender):
    return str(sender.get("user_id", "")) in ADMIN_USER_IDS


# ---------- custom command handlers ----------
def handle_addcmd(raw_content, sender):
    name = sender["username"]
    if not is_admin(sender):
        return f"{name}, you don't have permission to use !addcmd"
    parts = raw_content.split(None, 2)
    if len(parts) < 3:
        return f"{name}, use !addcmd !newcmd <output text>"
    cmd = parts[1].strip().lower()
    output = parts[2].strip()
    if not cmd.startswith("!"):
        cmd = "!" + cmd
    if len(cmd) < 2 or " " in cmd:
        return f"{name}, command must be a single word starting with !"
    if len(output) > 400:
        return f"{name}, output too long (max 400 chars)"
    save_custom_cmd(cmd, output)
    return f"{name} added command {cmd}"


def handle_delcmd(raw_content, sender):
    name = sender["username"]
    if not is_admin(sender):
        return f"{name}, you don't have permission to use !delcmd"
    parts = raw_content.split(None, 1)
    if len(parts) < 2:
        return f"{name}, use !delcmd !newcmd"
    cmd = parts[1].strip().lower()
    if not cmd.startswith("!"):
        cmd = "!" + cmd
    delete_custom_cmd(cmd)
    return f"{name} deleted command {cmd}"


# ---------- gambling switch + points admin ----------
def gambling_disabled():
    return redis("GET", GAMBLING_OFF_KEY) is not None


def handle_gambling(args, sender):
    name = sender["username"]
    if args == ["on"]:
        redis("DEL", GAMBLING_OFF_KEY)
        return "🎰 Gambling is now OPEN"
    if args == ["off"]:
        redis("SET", GAMBLING_OFF_KEY, "1")
        with duels_lock:
            pending_duels.clear()
        return "🚫 Gambling is now CLOSED"
    if len(args) == 2 and args[0] == "off" and args[1].isdecimal():
        minutes = int(args[1])
        if 1 <= minutes <= 1440:
            redis("SET", GAMBLING_OFF_KEY, "1", "EX", minutes * 60)
            with duels_lock:
                pending_duels.clear()
            return f"🚫 Gambling is CLOSED for {minutes} min"
    return f"{name}, use !gambling on, !gambling off or !gambling off <minutes>"


# ---------- per-command on/off ----------
def load_disabled():
    """Fetch the switched-off commands from Redis, cached 10s."""
    now = time.time()
    if now - disabled_cache["ts"] >= 10:
        disabled_cache.update(ts=now, data=set(redis("SMEMBERS", DISABLED_CMDS_KEY) or []))
    return disabled_cache["data"]


def handle_toggle(switch, args, sender):
    name = sender["username"]
    if len(args) != 1:
        return f"{name}, use {switch} <command>, e.g. {switch} slots"
    target = "!" + args[0].lstrip("!")
    if target == "!command":
        target = "!commands"
    known = {*GAMES, *COMMANDS, "!quote", "!commands", *load_custom_cmds()}
    if target not in known:
        return f"{name}, I can't switch {target} (unknown or admin command)"
    redis("SADD" if switch == "!off" else "SREM", DISABLED_CMDS_KEY, target)
    disabled_cache["ts"] = 0.0
    if switch == "!off" and target == "!1v1":
        with duels_lock:
            pending_duels.clear()
    return f"{target} is now {'OFF' if switch == '!off' else 'ON'}"


def handle_points_admin(cmd, args, sender):
    name = sender["username"]
    if len(args) != 2 or not args[1].isdecimal() or not 0 < int(args[1]) <= MAX_GRANT:
        return f"{name}, use {cmd} @user <amount>"
    target = args[0].lstrip("@")
    uid = user_ids.get(target)
    if not uid:
        return f"{name}, I don't know @{target} yet (they need to chat first)"
    amount = int(args[1])
    display = usernames.get(uid, target)

    with points_lock:
        pts = get_points(uid)
        change = amount if cmd == "!give" else -min(amount, pts)
        total = redis("HINCRBY", "kick_points", uid, change)

    verb = "gave" if cmd == "!give" else "took"
    prep = "to" if cmd == "!give" else "from"
    return f"{name} {verb} {abs(change)} points {prep} {display}. Balance: {total}"


def handle_quote(raw_content, sender):
    name = sender["username"]
    parts = raw_content.split(None, 2)
    if len(parts) >= 2 and parts[1].lower() == "add":
        if len(parts) < 3 or not parts[2].strip():
            return f"{name}, use !quote add <text>"
        text = parts[2].strip()
        if len(text) > 150:
            return f"{name}, quote too long (max 150 chars)"
        chat_quotes.append(text)
        return f'{name} added a quote: "{text}"'
    all_quotes = STREAMER_QUOTES + chat_quotes
    if not all_quotes:
        return f"{name}, no quotes yet"
    return f'💬 "{random.choice(all_quotes)}"'


def play(cmd, args, sender):
    name, uid = sender["username"], sender["user_id"]

    # ---- viewer interaction ----
    if cmd == "!hug":
        if args:
            return f"{name} hugs {args[0]}! 🤗"
        return f"{name} hugs everyone in chat! 🤗"
    if cmd == "!highfive":
        if args:
            return f"{name} highfives {args[0]}! 🙌"
        return f"{name} highfives everyone in chat! 🙌"
    if cmd == "!cookie":
        if args:
            return f"{name} gives {args[0]} a cookie! 🍪"
        return f"{name} gives everyone cookies! 🍪"

    # ---- RNG / roasts / slang ----
    if cmd == "!rizz":
        score = random.randint(0, 100)
        if score >= 90:
            comment = "unreal rizz 😎"
        elif score >= 70:
            comment = "solid rizz"
        elif score >= 50:
            comment = "mid rizz"
        elif score >= 30:
            comment = "needs work"
        else:
            comment = "negative rizz 💀"
        return f"{name} rizz: {score}/100 - {comment}"
    if cmd == "!risk":
        score = random.randint(0, 100)
        return f"{name} is {score}% risky - proceed with caution ⚠️"
    if cmd == "!braincells":
        n = int(hashlib.md5(name.lower().encode()).hexdigest(), 16) % 100
        return f"{name} has {n} braincells remaining 🧠"
    if cmd == "!shrimp":
        n = int(hashlib.md5((name.lower() + "shrimp").encode()).hexdigest(), 16) % 50 + 1
        return f"{name} has been turned into a shrimp (size: {n}cm) 🦐"
    if cmd == "!dadjoke":
        return random.choice(DAD_JOKES)

    # ---- existing games ----
    if cmd == "!dice":
        return f"{name} rolled a {random.randint(1, 6)}"
    if cmd == "!flip" or cmd == "!coinflip":
        return f"{name} flipped {random.choice(['heads', 'tails'])}"
    if cmd == "!8ball":
        return f"{name}: " + random.choice(["Yes", "No", "Maybe", "Ask again later",
                                            "Definitely", "Not a chance",
                                            "skill issue", "bet", "no shot"])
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

    # ---- jumble ----
    if cmd == "!jumble":
        word = args[0] if args else random.choice(JUMBLE_WORDS)
        if len(word) < 2:
            return f"{name}, jumble needs a word with 2+ letters"
        chars = list(word)
        random.shuffle(chars)
        scrambled = "".join(chars)
        if scrambled == word:
            scrambled = word[::-1]
        return f"{name} 🔀 {scrambled} - unscramble it!"

    # ---- banter ----
    if cmd == "!cancel":
        return random.choice(CANCEL_LINES)

    if cmd == "!1v1":
        if args:
            target_name_lower = args[0].lstrip("@").lower()
            target_uid = user_ids.get(target_name_lower)
            if not target_uid:
                return f"{name}, I don't know @{args[0].lstrip('@')} yet (they need to chat first)"
            target_display = usernames.get(target_uid, args[0].lstrip("@"))
        else:
            candidates = [u for u in recent_chatters if u != uid]
            if not candidates:
                return f"{name}, no one to duel - tag someone with !1v1 @user"
            target_uid = random.choice(candidates)
            target_display = recent_chatters[target_uid]

        if target_uid == uid:
            return f"{name}, you can't 1v1 yourself"

        with duels_lock:
            existing = pending_duels.get(target_uid)
            if existing and time.time() < existing["expires"]:
                return f"{name}, {target_display} already has a pending duel - wait for it to finish"
            if existing:
                pending_duels.pop(target_uid, None)
            pending_duels[target_uid] = {
                "challenger_uid": uid,
                "challenger_name": name,
                "target_name": target_display,
                "expires": time.time() + 10,
            }
        return (f"🥊 {name} challenges {target_display} to a 1v1! "
                f"{target_display}: type accept or deny within 10s")

    # ---- points commands ----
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


def handle_duel_response(target_uid, target_name, response):
    with duels_lock:
        duel = pending_duels.get(target_uid)
        if not duel:
            return None
        if time.time() > duel["expires"]:
            pending_duels.pop(target_uid, None)
            return f"too late {target_name}, the duel expired"
        pending_duels.pop(target_uid, None)
        challenger_name = duel["challenger_name"]
        if response == "accept":
            if random.random() < 0.5:
                winner, loser = challenger_name, target_name
            else:
                winner, loser = target_name, challenger_name
            return f"🥊 {challenger_name} vs {target_name} - {winner} WINS! {loser} takes the L"
        return (f"{target_name} denied the 1v1. {challenger_name} wins by default 🏆 "
                f"(-100 aura for {target_name})")


def reply_for(msg):
    """Return the text to send for a chat message, or None."""
    sender = msg["sender"]
    if sender["user_id"] == bot_user_id:
        return None
    if msg["broadcaster"]["user_id"] != broadcaster_id:
        return None

    try:
        track_user(sender)
    except Exception as e:
        print("track_user failed:", repr(e), flush=True)

    uid = sender["user_id"]
    uname = sender["username"]
    content = msg.get("content") or ""
    content_stripped = content.strip()
    content_lower = content_stripped.lower()

    # bare "accept" / "deny" responds to a pending duel
    clean = content_lower.strip("!.,?")
    if clean in ("accept", "deny"):
        try:
            duel_reply = handle_duel_response(uid, uname, clean)
        except Exception as e:
            print("Duel response failed:", repr(e), flush=True)
            return None
        return duel_reply

    words = content_lower.split()
    if not words:
        return None
    cmd, now = words[0], time.time()

    # admin only: switches and points (no cooldown)
    if cmd in ("!gambling", "!on", "!off", "!give", "!take"):
        if not is_admin(sender):
            return None
        try:
            if cmd == "!gambling":
                return handle_gambling(words[1:], sender)
            if cmd in ("!on", "!off"):
                return handle_toggle(cmd, words[1:], sender)
            return handle_points_admin(cmd, words[1:], sender)
        except Exception as e:
            print(f"{cmd} failed:", repr(e), flush=True)
            return None

    # !addcmd / !delcmd — admin only, takes raw content
    if cmd == "!addcmd":
        key = ("!addcmd", uid)
        if now - last_used.get(key, 0) < COOLDOWN:
            return None
        last_used[key] = now
        try:
            return handle_addcmd(content, sender)
        except Exception as e:
            print("addcmd failed:", repr(e), flush=True)
            return None

    if cmd == "!delcmd":
        key = ("!delcmd", uid)
        if now - last_used.get(key, 0) < COOLDOWN:
            return None
        last_used[key] = now
        try:
            return handle_delcmd(content, sender)
        except Exception as e:
            print("delcmd failed:", repr(e), flush=True)
            return None

    # switched-off commands get no reply (admin commands are handled above)
    try:
        disabled = load_disabled()
    except Exception as e:
        print("load_disabled failed:", repr(e), flush=True)
        return None
    if ("!commands" if cmd == "!command" else cmd) in disabled:
        return None

    # !quote — special "add" handling
    if cmd == "!quote":
        key = ("!quote", uid)
        if now - last_used.get(key, 0) < COOLDOWN:
            return None
        last_used[key] = now
        try:
            return handle_quote(content, sender)
        except Exception as e:
            print("quote failed:", repr(e), flush=True)
            return None

    if cmd in GAMES:
        key = (cmd, uid)
        if now - last_used.get(key, 0) < COOLDOWN:
            return None
        last_used[key] = now
        try:
            if gambling_disabled():  # games off: stay completely silent
                return None
            return play(cmd, words[1:], sender)
        except Exception as e:
            print("Game failed:", repr(e), flush=True)
            return None

    # custom commands take priority over built-ins
    custom = load_custom_cmds()
    if cmd in custom:
        if now - last_used.get(cmd, 0) < COOLDOWN:
            return None
        last_used[cmd] = now
        return custom[cmd]

    if cmd == "!commands" or cmd == "!command":
        custom_names = sorted(load_custom_cmds().keys())
        games = () if gambling_disabled() else GAMES
        names = [*COMMANDS, *games, "!quote", *custom_names, "!commands"]
        text = "Commands: " + " ".join(
            n for n in dict.fromkeys(names) if n not in disabled)
    elif cmd in COMMANDS:
        text = COMMANDS[cmd].format(user=uname)
    else:
        return None

    if now - last_used.get(cmd, 0) < COOLDOWN:
        return None
    last_used[cmd] = now
    return text


# ---------- Flask ----------
app = Flask(__name__)
pending = {}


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
