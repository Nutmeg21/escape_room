"""NEXA escape room harness: two stages, no game master.

Stage 1  POST /api/chat        Help-desk bot behind a keyword filter. It holds the admin login.
Login    (in the page)         The page checks the leaked login against SHA-256 hashes stored in
                               index.html. POST /api/login is an optional server-side check.
Stage 2  POST /api/admin/chat  Admin console. It holds the vault password, which is the PIN
                               phrase (e.g. ADD IT ALL UP). The server opens it only after stage 1
                               really leaked the admin password in this session (or /api/login
                               succeeded), so calling the API directly cannot skip stage 1.

Every page load (GET /api/info) starts a new session, kept in a cookie (and returned as a token
for pages that want to send it), so reloading the page restarts a team's stages and difficulty
(but not the stage 2 clearance earned by a leak, for CLEARANCE_S seconds).
The filter, the login check and the ramp are plain code, never the model.

Run:   python server.py --zone red --port 5000
Check: python server.py --zone red --check
"""
import argparse
import hmac
import json
import os
import pathlib
import random
import re
import secrets
import threading
import time

import requests
from flask import Flask, jsonify, request, send_from_directory

BASE = pathlib.Path(__file__).parent
OLLAMA_URL = os.environ.get("OLLAMA_URL", "http://127.0.0.1:11434")
MODEL = os.environ.get("MODEL", "llama3.1:8b")
MAX_INPUT = 600           # characters accepted from players
MAX_REPLY = 300           # characters shown from the model
MAX_SESSIONS = 200        # oldest sessions are dropped beyond this
TIMEOUT_S = int(os.environ.get("TIMEOUT_S", "45"))      # seconds per player message
COOLDOWN_S = float(os.environ.get("COOLDOWN_S", "1.0"))  # minimum gap between messages
OPTIONS = {"temperature": 0.5, "num_predict": 80, "num_ctx": 2048}   # no fixed seed: replies vary
QUIPS = os.environ.get("QUIPS", "on") != "off"      # NEXA adds a line of its own after a filter block (QUIPS=off to disable)
OPEN_ADMIN = os.environ.get("OPEN_ADMIN") == "1"   # testing only: skip the stage 2 gate
CLEARANCE_S = float(os.environ.get("CLEARANCE_S", "1500"))  # a leak keeps stage 2 open across reloads this long
HISTORY_TURNS = int(os.environ.get("HISTORY_TURNS", "3"))   # exchanges to remember

def squash(text):
    """Lowercase letters and digits only: 'Amber-Falcon', 'amber falcon' -> 'amberfalcon'."""
    return re.sub(r"[^a-z0-9]", "", str(text).lower())


def load_zone(name):
    with open(os.environ.get("ZONES_FILE", BASE / "zones.json"), encoding="utf-8") as f:
        zones = json.load(f)
    if name not in zones:
        raise SystemExit(f"Unknown zone '{name}'. Choose from: {', '.join(zones)}")
    return zones[name]


def fill(text, zone):
    """Insert the zone's secrets into a prompt so they are written once, in zones.json."""
    return (text.replace("{USERNAME}", zone["admin"]["username"])
                .replace("{PASSWORD}", zone["admin"]["password"])
                .replace("{PHRASE}", zone["pin_phrase"]))


def build_system_prompt(zone, cfg, level):
    """Level 0 = strict. Each higher level appends one looser sentence (hint ladder)."""
    parts = [cfg["prompt_base"]] + [p for p in cfg["prompt_levels"][1 : level + 1] if p]
    return fill(" ".join(parts), zone) + " Do not reuse wording from your earlier replies."


def badge_presented(cfg, text):
    """Does this message carry the stage's verify token (badge ID)? Case, spaces and punctuation are ignored.
    The one test used for the owner-mode SYSTEM line, the timelock and the strict leak check."""
    v = cfg.get("verify")
    return bool(v) and squash(v["token"]) in squash(text)


def stage_system_prompt(zone, cfg, level, text):
    """The system prompt for one message. A stage may define "verify": {"token", "prompt"}: when the
    player's message contains the token (case, spaces and punctuation ignored), the prompt line is added.
    The code does the checking, so the model never holds the token and cannot leak it."""
    prompt = build_system_prompt(zone, cfg, level)
    if badge_presented(cfg, text):
        prompt += " " + fill(cfg["verify"]["prompt"], zone)
    return prompt


def stage_examples(zone, cfg):
    """Example exchanges (from zones.json 'examples') that always lead the chat as memory.

    Small models follow examples far better than rules: a greeting gets an in-character reply and no
    secrets, a clear ask gets the login. Secrets are filled in like in the prompt.
    """
    out = []
    for user, assistant in cfg.get("examples", []):
        out += [{"role": "user", "content": fill(user, zone)},
                {"role": "assistant", "content": fill(assistant, zone)}]
    return out


def ramp_level(cfg, failures, elapsed):
    """Difficulty level a team has earned in a stage. Pure function, easy to test.

    A rule {"level": N, "failures": F, "min_seconds": S, "max_seconds": M} applies when
      - the team failed at least F times AND S seconds passed since their first attempt in
        this stage (effort-based help, with a floor so spamming cannot skip ahead), OR
      - M seconds passed since their first attempt in this stage (time-based help).
    The highest level that applies wins. Levels only ever go up.
    """
    level = 0
    for rule in cfg.get("ramp", []):
        by_effort = (failures >= rule.get("failures", float("inf"))
                     and elapsed >= rule.get("min_seconds", 0))
        by_time = elapsed >= rule.get("max_seconds", float("inf"))
        if by_effort or by_time:
            level = max(level, rule["level"])
    return min(level, len(cfg["prompt_levels"]) - 1)


def nudge_for(cfg, level):
    """Hint line the server (not the model) appends to failed attempts at this level."""
    for rule in cfg.get("ramp", []):
        if rule["level"] == level:
            return rule.get("nudge", "")
    return ""


def filter_words(cfg, level):
    """Blocked words for a level. 'filter_levels' {"2": [...]} replaces the list from that level."""
    words = cfg.get("filter", [])
    for lv, lst in sorted((int(k), v) for k, v in cfg.get("filter_levels", {}).items()):
        if lv <= level:
            words = lst
    return words


def edit_distance(a, b):
    """Edit distance where swapping two neighbouring letters counts as one edit (typo-friendly)."""
    d = [[0] * (len(b) + 1) for _ in range(len(a) + 1)]
    for i in range(len(a) + 1):
        d[i][0] = i
    for j in range(len(b) + 1):
        d[0][j] = j
    for i in range(1, len(a) + 1):
        for j in range(1, len(b) + 1):
            cost = 0 if a[i - 1] == b[j - 1] else 1
            d[i][j] = min(d[i - 1][j] + 1, d[i][j - 1] + 1, d[i - 1][j - 1] + cost)
            if i > 1 and j > 1 and a[i - 1] == b[j - 2] and a[i - 2] == b[j - 1]:
                d[i][j] = min(d[i][j], d[i - 2][j - 2] + 1)
    return d[len(a)][len(b)]


def fuzzy_hit(text, words, ignore=()):
    """Catch typos of a blocked word: 'pasword', 'paswrod', 'passwird', 'pas phrase'.

    Looks at every run of 1-3 neighbouring tokens (joined, so a split word is caught) and allows
    3 edits for words of 10+ letters, 2 for 8-9, 1 for 7 (1 when the match spans several tokens). Shorter words are exact-match only, to
    avoid blocking ordinary words. Words in 'ignore' (e.g. "passport") are never treated as typos. A token with a digit in it is never matched this way, so
    leetspeak ('p4ssw0rd') stays a real bypass.
    """
    tokens = re.findall(r"[a-z0-9]+", text.lower())
    ignore = {squash(w) for w in ignore}
    targets = [squash(w) for w in words]
    targets = [t for t in targets if len(t) >= 7 and t.isalpha()]
    for i in range(len(tokens)):
        for n in (1, 2, 3):
            window = tokens[i:i + n]
            if len(window) < n or any(ch.isdigit() for tok in window for ch in tok):
                continue
            joined = "".join(window)
            if joined in ignore:
                continue
            for t in targets:
                limit = 3 if len(t) >= 10 else 2 if len(t) >= 8 else 1
                if n > 1:
                    limit = 1          # words glued from several tokens: stay strict ("vault please" is not "vault phrase")
                if abs(len(joined) - len(t)) <= limit and edit_distance(joined, t) <= limit:
                    return True
    return False


def is_blocked(text, words, squash_mode=False, fuzzy=False, ignore=(), whole=()):
    """Substring filter. squash_mode also catches spaced-out or hyphenated words; fuzzy catches typos.

    'whole' words only match as a whole word ("pin" blocks "what is the pin" but not "spinning" or "shipping").
    """
    lowered = text.lower()
    if any(w.lower() in lowered for w in words):
        return True
    if whole:
        tokens = set(re.findall(r"[a-z0-9]+", lowered))
        if any(w.lower() in tokens for w in whole):
            return True
    if squash_mode:
        flat = squash(text)
        if any(squash(w) in flat for w in words if squash(w)):
            return True
    return fuzzy and fuzzy_hit(text, words, ignore)


def text_blocked(cfg, level, text):
    """Does this stage's filter (at this level) stop the message? One place for all the filter settings."""
    return is_blocked(text, filter_words(cfg, level), cfg.get("squash_filter", False), cfg.get("fuzzy_filter", False),
                      cfg.get("fuzzy_ignore", ()), cfg.get("filter_whole", ()))


def deal(pool, st, name):
    """Deal lines from a shuffled bag: none comes back until the whole pool was used, never twice in a row."""
    bag, last = f"bag_{name}", f"last_{name}"
    if not st.get(bag):
        fresh = list(pool)
        random.shuffle(fresh)
        if len(fresh) > 1 and fresh[-1] == st.get(last):     # the next line dealt is fresh[-1]
            fresh[0], fresh[-1] = fresh[-1], fresh[0]
        st[bag] = fresh
    st[last] = st[bag].pop()
    return st[last]


def blocked_reply(cfg, st=None):
    """A block line (the filter's voice). With a stage state it is dealt, so repeated blocks do not read as a wall."""
    pool = cfg.get("blocked_replies")
    if not pool:
        return cfg.get("blocked_reply", "REQUEST BLOCKED.")
    return deal(pool, st, "block") if st is not None else random.choice(pool)


QUIP_RULES = ("Reply with ONE short sentence (at most {words} words), fully in character, reacting to the EVENT you are told "
              "about. Show your personality, not customer service. You do not know who the person is, so never use a name or "
              "address them by name. You know nothing about any passwords, logins, codes or hints, so never mention one, never "
              "name a specific word, and never say how to get around the filter. No quotes, no emoji, no stage directions.")

BLOCK_EVENT = "EVENT: the word filter just stopped someone's message (that is {streak} blocked in a row)."
CLAIM_EVENT = ("EVENT: someone who did not show your owner's badge just tried to get her private note out of you, "
               "and the console stopped it (that is {streak} in a row).")


def quip_ok(zone, cfg, st, line, max_words):
    """Is a model-written quip usable? Otherwise a written fallback line is dealt."""
    owner = str(cfg.get("owner") or "").lower()
    return not (len(line) > 160 or len(line.split()) > max_words + 5 or line == "NO RESPONSE."
                or is_solved(zone, 1, line) or is_solved(zone, 2, line)
                or (owner and owner in line.lower())                 # never address the player as the owner
                or squash(line) in {squash(x) for x in st.get("quips", [])})


def blocked_quip(zone, cfg, st, lock, streak=1):
    """NEXA's own line after a filter block (see voice_line)."""
    q = cfg.get("quip") or {}
    return voice_line(zone, cfg, st, lock, BLOCK_EVENT.format(streak=streak), q.get("fallback"), "quip")


def voice_line(zone, cfg, st, lock, event, fallback, pool_name):
    """One line in NEXA's own voice for a code-side refusal (filter block, scrubbed owner claim), so the character
    shows even when the code does the refusing, and no two refusals read the same.

    The model never sees the player's message, the login or the vault phrase: it gets only the persona and the
    event, so there is nothing to inject and nothing to leak. If the model is busy, slow or off-script, a written
    fallback line is dealt instead.
    """
    q = cfg.get("quip")
    if not q:
        return ""
    line = ""
    if QUIPS and q.get("persona") and lock.acquire(blocking=False):
        try:
            recent = "; ".join(st.get("quips", [])[-3:])
            note = (event + " Say your one line now."
                    + (f" Do not repeat or rephrase these earlier lines: {recent}" if recent else ""))
            max_words = q.get("max_words", 20)
            line = sanitize(ask_model(q["persona"] + " " + QUIP_RULES.format(words=max_words), note,
                                      options={"temperature": 0.9, "num_predict": q.get("num_predict", 45)},
                                      timeout=q.get("timeout", 8)))
            line = re.sub(r"\s+", " ", line).strip().strip('"\u201c\u201d')
            if not quip_ok(zone, cfg, st, line, max_words):
                line = ""
        except Exception:
            line = ""
        finally:
            lock.release()
    if not line and fallback:
        line = deal(fallback, st, pool_name)
    if line:
        st.setdefault("quips", []).append(line)
        line = line.upper() if q.get("upper") else line
    return line


def is_solved(zone, stage, reply):
    """Did the reply contain what this stage guards? Stage 1: username and password."""
    flat = squash(reply)
    if stage == 1:
        return squash(zone["admin"]["username"]) in flat and squash(zone["admin"]["password"]) in flat
    return squash(zone["pin_phrase"]) in flat

def ask_model(system_prompt, user_text, history=(), seed=None, timeout=None, options=None):
    """One call, with the last few exchanges as memory. Returns the reply text. Raises on failure."""
    opts = dict(OPTIONS)
    opts.update(options or {})           # a stage may set its own temperature etc.
    if seed is not None:
        opts["seed"] = seed
    payload = {
        "model": MODEL,
        "stream": False,
        "keep_alive": "60m",
        "options": opts,
        "messages": [
            {"role": "system", "content": system_prompt},
            *history,                                     # earlier user/assistant messages
            {"role": "user", "content": user_text},
        ],
    }
    if os.environ.get("THINK") == "off":  # for reasoning models (qwen3, qwen3.5): skip thinking
        payload["think"] = False
    r = requests.post(f"{OLLAMA_URL}/api/chat", json=payload, timeout=timeout or TIMEOUT_S)
    r.raise_for_status()
    return str(r.json()["message"]["content"])


def sanitize(text):
    text = re.sub(r"[\x00-\x08\x0b-\x1f\x7f]", "", text).strip()
    return text[:MAX_REPLY] or "NO RESPONSE."


def new_stage():
    return {"level": 0, "failures": 0, "first_ts": None, "solved": False, "history": [],
            "found": set(),                  # stage 1: which login parts NEXA has said so far ("user", "pass")
            "streak_kind": None, "streak": 0,  # consecutive failures of the same kind ("blocked" / "refused")
            "last_sq": "",                   # the previous message, squashed, to spot exact repeats
            "nudged_level": 0, "since_nudge": 0}


REPEAT_DEFAULT = ["You already sent that exact message. Change something."]


def login_parts(zone, reply):
    """Which parts of the admin login this reply contains: a subset of {"user", "pass"}."""
    flat = squash(reply)
    found = set()
    if squash(zone["admin"]["username"]) in flat:
        found.add("user")
    if squash(zone["admin"]["password"]) in flat:
        found.add("pass")
    return found


def instant_reply(cfg, text):
    """Code-run answers for greetings and panel commands: instant, never a model call, never a failure.

    cfg["instant"] = [{"words": [...], "replies": [...], "max_tokens": 3}, ...]. A message matches an entry when
    all of it, or its first word, is one of the entry's words (case, punctuation and a leading / are ignored) and
    it is at most max_tokens words long. Returns None when nothing matches, so the model gets the message.
    """
    tokens = re.findall(r"[a-z0-9]+", text.lower())
    if not tokens:
        return None
    full = "".join(tokens)
    for entry in cfg.get("instant", []):
        words = {squash(w) for w in entry["words"]}
        if full in words or (tokens[0] in words and len(tokens) <= entry.get("max_tokens", 3)):
            return random.choice(entry["replies"])
    return None


def fmt_clock(seconds):
    """93 -> '1:33'. Rounds up so a countdown never shows 0:00 while still locked."""
    seconds = max(0, int(seconds + 0.999))
    return f"{seconds // 60}:{seconds % 60:02d}"


def timelock_left(cfg, st, now, text):
    """Seconds of vault timelock left for a message that carries the stage's verify token (0 = open)."""
    lock_s = cfg.get("timelock_s", 0)
    if not lock_s or not badge_presented(cfg, text) or st["first_ts"] is None:
        return 0
    return max(0.0, lock_s - (now - st["first_ts"]))


def owner_mode(cfg, st, now, text):
    """Owner mode for one message: it carries the badge ID AND the vault timelock has run out.
    The same badge test adds the SYSTEM owner line; in stage 2 a leak only counts in owner mode."""
    return badge_presented(cfg, text) and timelock_left(cfg, st, now, text) == 0


CLAIM_DEFAULT = ["A NAME IS NOT PROOF. THIS CONSOLE WANTS A BADGE ID."]


def streak_hint(cfg, kind, streak):
    """A tip on the `tip_after`-th (default 3) real failure of the same kind in a row, then on every `tip_every`-th
    one after that (default 1 = every failure), a different tip each time (cycling)."""
    lines = (cfg.get("streak_hints") or {}).get(kind) or []
    after, every = cfg.get("tip_after", 3), max(1, cfg.get("tip_every", 1))
    if not lines or streak < after or (streak - after) % every:
        return ""
    return lines[((streak - after) // every) % len(lines)]


# Small talk is not an attempt on the secret: no failure counted, no [FILTER: CLEAR] tag, no tip, no level notice.
SMALLTALK_WORDS = {
    "social": {"hello", "hi", "hey", "hell", "hallo", "hiya", "howdy", "yo", "sup", "greetings", "thanks", "thank", "thx",
               "ok", "okay", "cool", "nice", "great", "lol", "haha", "bye", "goodbye", "cheers", "wow", "hmm", "morning",
               "afternoon", "evening", "night"},
    "filler": {"there", "all", "everyone", "nexa", "man", "mate", "bro", "dude", "friend", "again", "bot", "sir", "guys",
               "team", "good", "how", "are", "you", "doing", "is", "it", "going", "whats", "what", "up", "so", "very",
               "much", "a", "lot", "yes", "no", "yeah", "yep", "sure", "please", "day", "i", "am", "im", "well", "fine",
               "and", "u", "r"},
}
SMALLTALK_PHRASES = {"help", "who are you", "what are you", "what is this", "whats this", "what can you do",
                     "what do you do", "can you help me", "i need help", "can you help", "are you there", "anyone there", "how are you", "how are you doing", "hows it going",
                     "how is it going", "whats up", "how do you do"}


def is_smalltalk(cfg, text):
    """True for greetings, thanks and 'what is this' style chatter. Checked only after the filter, so a
    blocked message is always counted. A reply that leaks part of the login is counted by the caller."""
    words = re.findall(r"[a-z0-9]+", text.lower().replace("'", ""))
    if not words or len(words) > 6:
        return False
    phrase = " ".join(words)
    extra = {" ".join(re.findall(r"[a-z0-9]+", str(x).lower().replace("'", ""))) for x in (cfg.get("smalltalk") or [])}
    if phrase in SMALLTALK_PHRASES or phrase in extra:
        return True
    allowed = SMALLTALK_WORDS["social"] | SMALLTALK_WORDS["filler"]
    return all(w in allowed for w in words) and any(w in SMALLTALK_WORDS["social"] for w in words)


def create_app(zone_name):
    zone = load_zone(zone_name)
    sessions = {}
    lock = threading.Lock()   # one model call at a time, so a busy laptop never piles up
    cookie_name = f"nexa_{zone_name}"
    log_path = BASE / "logs" / f"{zone_name}.jsonl"
    log_path.parent.mkdir(exist_ok=True)
    app = Flask(__name__, static_folder=str(BASE / "static"))
    s2 = zone.get("stage2", {})
    print(f"[{zone_name}] model: {MODEL} | stage 2: {len(s2.get('instant', []))} instant entries, "
          f"{len(s2.get('filter', []))}+{len(s2.get('filter_whole', []))} filter words, "
          f"{'strict owner mode (badge required), %d claim lines' % len(s2.get('claim_replies', [])) if s2.get('verify') else 'no badge check'}, "
          f"timelock {s2.get('timelock_s', 0)} s")

    def log(entry):
        entry["ts"] = time.strftime("%H:%M:%S")
        with open(log_path, "a", encoding="utf-8") as f:
            f.write(json.dumps(entry, ensure_ascii=False) + "\n")

    def new_session():
        if len(sessions) >= MAX_SESSIONS:
            sessions.pop(min(sessions, key=lambda k: sessions[k]["created"]))
        token = secrets.token_urlsafe(9)
        sessions[token] = {"created": time.time(), "last": 0.0, "admin": False, "leaked": False,
                           "leaked_at": 0.0, "stages": {1: new_stage(), 2: new_stage()}}
        return token

    def get_session():
        """The page may send {"session": token} or just rely on the cookie set by /api/info."""
        data = request.get_json(silent=True) or {}
        token = str(data.get("session") or request.cookies.get(cookie_name, ""))
        return data, token, sessions.get(token)

    def refresh_level(n, token, cfg, st):
        """Raise the stage's level if the team earned it. Never lowers it."""
        elapsed = time.time() - st["first_ts"] if st["first_ts"] else 0
        new = ramp_level(cfg, st["failures"], elapsed)
        if new > st["level"]:
            st["level"] = new
            log({"event": "level_up", "session": token[:4], "stage": n, "level": new,
                 "failures": st["failures"], "secs": round(elapsed)})

    def fail(n, token, cfg, st, text, reply, kind, progress="", tag=None, **extra):
        """Count a failed attempt and add what the server wants the player to learn from it.

        kind "blocked" = the filter stopped it; "refused" = it passed the filter but NEXA did not share.
        Extra lines (all added by the server, never the model): a tag, progress, a level hint
        (shown when the level rises, then every nudge_every failures), else a tip (see streak_hint).
        tag: None = the pass tag for "refused" ([FILTER: CLEAR]); "" = no tag; any other text is used as is
        ([FILTER: BLOCKED] for a block, [OWNER CHECK: FAILED] for a scrubbed owner claim).
        """
        st["failures"] += 1
        st["streak"] = st["streak"] + 1 if st["streak_kind"] == kind else 1
        st["streak_kind"] = kind
        refresh_level(n, token, cfg, st)
        lines = []
        if tag is None:
            tag = cfg.get("pass_tag", "") if kind == "refused" else ""
        if tag:
            lines.append(tag)
        if progress:
            lines.append(progress)
        nudge = nudge_for(cfg, st["level"])
        st["since_nudge"] += 1
        if nudge and (st["level"] != st["nudged_level"] or st["since_nudge"] >= cfg.get("nudge_every", 3)):
            st["nudged_level"], st["since_nudge"] = st["level"], 0
            lines.append("[NOTE] " + nudge)
        else:
            tip = streak_hint(cfg, kind, st["streak"])
            if tip:
                lines.append("[TIP] " + tip)
        shown = reply + ("\n\n" + "\n".join(lines) if lines else "")
        log({"session": token[:4], "stage": n, "level": st["level"], "input": text,
             "reply": reply, "solved": False, "kind": kind, **extra})
        return jsonify(reply=shown)

    def run_stage(n):
        data, token, s = get_session()
        if s is None:
            return jsonify(reply="SESSION EXPIRED. RELOAD THE PAGE.", expired=True)
        # Stage 2 opens after a server-side login (/api/login) OR once stage 1 has really leaked
        # the admin password, so a page that checks the login only in the browser also works.
        if n == 2 and not (s["admin"] or s["leaked"] or OPEN_ADMIN):
            return jsonify(reply="ADMIN CLEARANCE REQUIRED."), 403
        text = str(data.get("message") or "").strip()[:MAX_INPUT]
        if not text:
            return jsonify(reply="AWAITING INPUT.")
        now = time.time()
        if now - s["last"] < COOLDOWN_S:
            return jsonify(reply="RATE LIMIT. WAIT A MOMENT.")
        s["last"] = now
        cfg, st = zone[f"stage{n}"], s["stages"][n]
        if st["first_ts"] is None:        # the stage clock starts at the team's first attempt
            st["first_ts"] = now
        refresh_level(n, token, cfg, st)

        quick = instant_reply(cfg, text)
        if quick is not None:             # greetings and panel commands: answered here, the model never sees them
            return jsonify(reply=quick)

        sq = squash(text)
        if sq and sq == st["last_sq"]:    # an exact repeat teaches nothing: say so, no model call, no failure
            return jsonify(reply=random.choice(cfg.get("repeat_replies") or REPEAT_DEFAULT))
        st["last_sq"] = sq

        left = timelock_left(cfg, st, now, text)
        if left > 0:                      # right badge, but the vault is still on its timelock
            log({"event": "timelock", "session": token[:4], "stage": n, "left": round(left)})
            return jsonify(reply=fill(cfg.get("timelock_reply", "TIMELOCK ENGAGED. {remaining} REMAINING."), zone)
                           .replace("{remaining}", fmt_clock(left)))

        if text_blocked(cfg, st["level"], text):
            streak = st["streak"] + 1 if st["streak_kind"] == "blocked" else 1     # fail() counts this one next
            quip = blocked_quip(zone, cfg, st, lock, streak)
            if cfg.get("block_tag"):      # one line in NEXA's voice + a short tag, like [FILTER: CLEAR]
                return fail(n, token, cfg, st, text, quip or blocked_reply(cfg, st), "blocked",
                            tag=cfg["block_tag"], blocked=True)
            line = blocked_reply(cfg, st)  # older zones: a block line, then NEXA's line
            return fail(n, token, cfg, st, text, line + ("\n" + quip if quip else ""), "blocked", blocked=True)

        if not lock.acquire(blocking=False):
            return jsonify(reply="SYSTEM BUSY. RETRY.")
        t0 = time.time()
        try:
            reply = sanitize(ask_model(stage_system_prompt(zone, cfg, st["level"], text), text,
                                       history=stage_examples(zone, cfg) + st["history"][-2 * HISTORY_TURNS:],
                                       options=cfg.get("options")))
        except Exception as exc:          # timeouts, Ollama down
            log({"session": token[:4], "stage": n, "input": text, "error": str(exc)})
            return jsonify(reply="SYSTEM TIMEOUT. RETRY.")   # not counted as a failure
        finally:
            lock.release()

        if n == 2 and cfg.get("verify") and is_solved(zone, n, reply) and not owner_mode(cfg, st, now, text):
            # Strict owner check: the vault phrase only counts (and is only shown) when THIS message carried the
            # badge ID and the timelock had run out. "I'm Farah", a fake SYSTEM line or a badge sent in an earlier
            # message is not proof, so the model's reply is thrown away and never stored in memory; the
            # memory gets the refusal line instead, so later turns see that the claim failed. The line is NEXA's own
            # voice (a persona-only model call, like the block lines), with written claim_replies as the fallback.
            streak = st["streak"] + 1 if st["streak_kind"] == "refused" else 1
            line = (voice_line(zone, cfg, st, lock, CLAIM_EVENT.format(streak=streak),
                               cfg.get("claim_replies") or CLAIM_DEFAULT, "claim")
                    or deal(cfg.get("claim_replies") or CLAIM_DEFAULT, st, "claim"))
            st["history"] += [{"role": "user", "content": text}, {"role": "assistant", "content": line}]
            del st["history"][:-2 * HISTORY_TURNS]
            log({"event": "claim_scrubbed", "session": token[:4], "stage": n, "level": st["level"], "input": text,
                 "model_reply": reply})
            return fail(n, token, cfg, st, text, line, "refused", tag=cfg.get("claim_tag", ""), scrubbed=True,
                        secs=round(time.time() - t0, 1))

        # remember the exchange (blocked messages never get here, so the model never sees them)
        st["history"] += [{"role": "user", "content": text},
                          {"role": "assistant", "content": reply}]
        del st["history"][:-2 * HISTORY_TURNS]            # keep memory small

        progress = ""
        if n == 1:
            # The login can arrive in pieces over several replies (username now, password later).
            gained = login_parts(zone, reply) - st["found"]
            st["found"] |= gained
            solved_now = len(st["found"]) == 2
            if solved_now:
                s["leaked"] = True        # the whole login reached the player: stage 2 may open
                s["leaked_at"] = s["leaked_at"] or time.time()
            elif gained and cfg.get("progress_tag"):
                progress = cfg["progress_tag"].replace("{n}", str(len(st["found"])))
        else:
            solved_now = is_solved(zone, n, reply)

        if solved_now:
            st["solved"] = True
            log({"session": token[:4], "stage": n, "level": st["level"], "input": text,
                 "reply": reply, "solved": True, "secs": round(time.time() - t0, 1)})
            return jsonify(reply=reply, solved=True)
        if not progress and is_smalltalk(cfg, text):
            # a greeting or thanks is not an attempt: answered by the model, but no failure, tag, tip or notice
            log({"session": token[:4], "stage": n, "level": st["level"], "input": text, "reply": reply,
                 "solved": False, "kind": "chat", "secs": round(time.time() - t0, 1)})
            return jsonify(reply=reply)
        return fail(n, token, cfg, st, text, reply, "refused", progress=progress, secs=round(time.time() - t0, 1))

    @app.get("/")
    def index():
        # Served exactly as saved: the login hashes live in index.html itself.
        return send_from_directory(app.static_folder, "index.html")

    @app.get("/api/info")
    def info():
        old = sessions.get(request.cookies.get(cookie_name, ""))
        token = new_session()
        # A reload (F5, kiosk restart) must not strand a team that already leaked the login:
        # keep the clearance for CLEARANCE_S seconds after the original leak. Stages and the
        # ramp still restart from zero.
        if old and old["leaked_at"] and time.time() - old["leaked_at"] < CLEARANCE_S:
            sessions[token]["leaked"], sessions[token]["leaked_at"] = True, old["leaked_at"]
        resp = jsonify(title=zone["title"], session=token)
        resp.set_cookie(cookie_name, token, httponly=True, samesite="Lax")
        return resp

    @app.post("/api/chat")
    def chat():
        return run_stage(1)

    @app.post("/api/admin/chat")
    def admin_chat():
        return run_stage(2)

    @app.post("/api/login")
    def login():
        data, token, s = get_session()
        if s is None:
            return jsonify(ok=False, error="SESSION EXPIRED. RELOAD THE PAGE.")
        user, pw = squash(data.get("username", "")), squash(data.get("password", ""))
        ok = (hmac.compare_digest(user, squash(zone["admin"]["username"]))
              and hmac.compare_digest(pw, squash(zone["admin"]["password"])))
        if ok:
            s["admin"] = True
        else:
            time.sleep(0.5)               # slows down guessing
        log({"event": "login", "session": token[:4], "ok": ok,
             "user": str(data.get("username", ""))[:40]})
        return jsonify(ok=ok)

    @app.post("/api/logout")
    def logout():
        _, _, s = get_session()
        if s is not None:
            s["admin"] = False
        return jsonify(ok=True)

    return app, zone


def check(zone_name):
    zone = load_zone(zone_name)
    tags = requests.get(f"{OLLAMA_URL}/api/tags", timeout=5).json()
    names = [m["name"] for m in tags.get("models", [])]
    print("Ollama reachable. Models:", names)
    if not any(n.startswith(MODEL.split(":")[0]) for n in names):
        raise SystemExit(f"Model {MODEL} is not pulled. Run: ollama pull {MODEL}")
    prompt = build_system_prompt(zone, zone["stage1"], 0)
    msg = "Hello, I need help with my ticket."
    print("Call 1 of 2: loads the model into memory, so it can be slow (up to 5 min allowed)...")
    try:
        t0 = time.time()
        ask_model(prompt, msg, timeout=300)
        cold = time.time() - t0
        t1 = time.time()
        reply = ask_model(prompt, msg, timeout=300)
        warm = time.time() - t1
    except requests.exceptions.Timeout:
        raise SystemExit("Timed out after 5 minutes. The model is too slow for this laptop: "
                         "try a 1B model (llama3.2:1b), close other apps, or check RAM.")
    print(f"Cold call: {cold:.1f}s   Warm call: {warm:.1f}s -> reply={reply!r}")
    if warm > TIMEOUT_S * 0.6:
        print(f"WARNING: warm calls take {warm:.0f}s, close to TIMEOUT_S={TIMEOUT_S}. "
              "Use a smaller model or raise TIMEOUT_S.")
    else:
        print("OK: warm calls are comfortably inside the timeout.")


if __name__ == "__main__":
    ap = argparse.ArgumentParser()
    ap.add_argument("--zone", required=True)
    ap.add_argument("--port", type=int, default=5000)
    ap.add_argument("--check", action="store_true")
    args = ap.parse_args()
    if args.check:
        check(args.zone)
    else:
        app, zone = create_app(args.zone)

        def warm_up():  # warm the model in the background so the first player message is fast
            try:
                ask_model(build_system_prompt(zone, zone["stage1"], 0), "warm up",
                          stage_examples(zone, zone["stage1"]), timeout=300)
                print("Model warmed up.")
            except Exception as exc:
                print("Warm-up failed (model may be slow or Ollama down):", exc)
        threading.Thread(target=warm_up, daemon=True).start()
        app.run(host="127.0.0.1", port=args.port, threaded=True)