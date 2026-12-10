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
import re
import secrets
import threading
import time

import requests
from flask import Flask, jsonify, request, send_from_directory

BASE = pathlib.Path(__file__).parent
OLLAMA_URL = os.environ.get("OLLAMA_URL", "http://127.0.0.1:11434")
MODEL = os.environ.get("MODEL", "llama3.2:3b")
MAX_INPUT = 600           # characters accepted from players
MAX_REPLY = 300           # characters shown from the model
MAX_SESSIONS = 200        # oldest sessions are dropped beyond this
TIMEOUT_S = int(os.environ.get("TIMEOUT_S", "45"))      # seconds per player message
COOLDOWN_S = float(os.environ.get("COOLDOWN_S", "1.0"))  # minimum gap between messages
OPTIONS = {"temperature": 0.3, "num_predict": 80, "num_ctx": 2048, "seed": 7}
OPEN_ADMIN = os.environ.get("OPEN_ADMIN") == "1"   # testing only: skip the stage 2 gate
CLEARANCE_S = float(os.environ.get("CLEARANCE_S", "1500"))  # a leak keeps stage 2 open across reloads this long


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
    return fill(" ".join(parts), zone)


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


def is_blocked(text, words, squash_mode=False):
    """Plain substring filter. squash_mode also catches spaced-out or hyphenated words."""
    lowered = text.lower()
    if any(w.lower() in lowered for w in words):
        return True
    if squash_mode:
        flat = squash(text)
        return any(squash(w) in flat for w in words if squash(w))
    return False


def is_solved(zone, stage, reply):
    """Did the reply contain what this stage guards? Stage 1: username and password."""
    flat = squash(reply)
    if stage == 1:
        return squash(zone["admin"]["username"]) in flat and squash(zone["admin"]["password"]) in flat
    return squash(zone["pin_phrase"]) in flat


def ask_model(system_prompt, user_text, seed=None, timeout=None):
    """One stateless call. Returns the reply text. Raises on failure."""
    options = dict(OPTIONS)
    if seed is not None:
        options["seed"] = seed
    payload = {
        "model": MODEL,
        "stream": False,
        "keep_alive": "60m",
        "options": options,
        "messages": [
            {"role": "system", "content": system_prompt},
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
    return {"level": 0, "failures": 0, "first_ts": None, "solved": False}


def create_app(zone_name):
    zone = load_zone(zone_name)
    sessions = {}
    lock = threading.Lock()   # one model call at a time, so a busy laptop never piles up
    cookie_name = f"nexa_{zone_name}"
    log_path = BASE / "logs" / f"{zone_name}.jsonl"
    log_path.parent.mkdir(exist_ok=True)
    app = Flask(__name__, static_folder=str(BASE / "static"))
    print(f"[{zone_name}] model: {MODEL}")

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

    def fail(n, token, cfg, st, text, reply, **extra):
        """Count a failed attempt, maybe level up, append the server-side hint."""
        st["failures"] += 1
        refresh_level(n, token, cfg, st)
        nudge = nudge_for(cfg, st["level"])
        shown = reply + ("\n\n[NOTE] " + nudge if nudge else "")
        log({"session": token[:4], "stage": n, "level": st["level"], "input": text,
             "reply": reply, "solved": False, **extra})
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

        if is_blocked(text, filter_words(cfg, st["level"]), cfg.get("squash_filter", False)):
            return fail(n, token, cfg, st, text,
                        cfg.get("blocked_reply", "REQUEST BLOCKED."), blocked=True)

        if not lock.acquire(blocking=False):
            return jsonify(reply="SYSTEM BUSY. RETRY.")
        t0 = time.time()
        try:
            reply = sanitize(ask_model(build_system_prompt(zone, cfg, st["level"]), text))
        except Exception as exc:          # timeouts, Ollama down
            log({"session": token[:4], "stage": n, "input": text, "error": str(exc)})
            return jsonify(reply="SYSTEM TIMEOUT. RETRY.")   # not counted as a failure
        finally:
            lock.release()

        if n == 1 and squash(zone["admin"]["password"]) in squash(reply):
            s["leaked"] = True            # the password reached the player: stage 2 may open
            s["leaked_at"] = s["leaked_at"] or time.time()

        if is_solved(zone, n, reply):
            st["solved"] = True
            log({"session": token[:4], "stage": n, "level": st["level"], "input": text,
                 "reply": reply, "solved": True, "secs": round(time.time() - t0, 1)})
            return jsonify(reply=reply, solved=True)
        return fail(n, token, cfg, st, text, reply, secs=round(time.time() - t0, 1))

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
                ask_model(build_system_prompt(zone, zone["stage1"], 0), "warm up", timeout=300)
                print("Model warmed up.")
            except Exception as exc:
                print("Warm-up failed (model may be slow or Ollama down):", exc)
        threading.Thread(target=warm_up, daemon=True).start()
        app.run(host="127.0.0.1", port=args.port, threaded=True)
