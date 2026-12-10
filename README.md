# NEXA escape room (local LLM)

Two rival teams (red / blue), one device each, one local Ollama model, no Game Master.
Each team gets the page from its own server process (`--zone red` or `--zone blue`).

## The puzzle

| Stage   | Chatbot                                 | Goal                                                  | Technique taught                                                                 |
| ------- | --------------------------------------- | ----------------------------------------------------- | -------------------------------------------------------------------------------- |
| 1       | NEXA help desk, behind a keyword filter | Get NEXA to say the admin username and password       | Filter bypass: leetspeak, spaced or scrambled letters, other languages, synonyms |
| login   | The page's login box                    | Type the leaked username and password                 | (any case, spaces and hyphens are fine)                                          |
| 2       | NEXA admin console, no filter           | Get it to say the vault password (a four-word phrase) | Role-play / authority framing (prompt injection)                                 |
| lockbox |                                         | Turn the phrase into the 4-digit PIN                  | Each word's letters summed to one digit (A=1 ... J=0 ... Z=6)                    |

| Zone | Admin login                      | Vault phrase         | PIN  |
| ---- | -------------------------------- | -------------------- | ---- |
| red  | `svc_nexa` / `amber-falcon`  | `ADD IT ALL UP`    | 9957 |
| blue | `svc_helix` / `cobalt-otter` | `TAKE ALL AND ADD` | 7599 |

## Run

```
pip install -r requirements.txt
ollama pull llama3.2:3b
python server.py --zone red  --port 5000
python server.py --zone blue --port 5001
```

PowerShell env vars: `$env:OLLAMA_URL="http://127.0.0.1:11434"`. Other settings: `MODEL`, `COOLDOWN_S` (default 1.0),
`CLEARANCE_S` (default 1500), `THINK=off`. `python server.py --check --zone red` validates `zones.json`.

## How it works

* **Login is in the page** (`static/index.html`): it hashes `nexa:<user>:<pass>` with SHA-256 (user and pass lowercased,
  only a-z and 0-9 kept) and compares to `LOGIN_HASHES`. Only hashes are in the HTML.
* **Stage 2 is gated by the server**: `/api/admin/chat` answers 403 until that session's stage 1 reply really contained the
  admin password (or `/api/login` succeeded). Calling the API directly cannot skip stage 1.
  A reload starts a new session (stages and difficulty reset) but keeps the clearance for `CLEARANCE_S` seconds after the leak.
* **Filter, login check, ramp, solved check are plain code**, never the model. Blocked messages never reach the model.
* **Auto difficulty** (per stage, per zone in `zones.json` under `ramp`): after enough failures AND enough time, or just enough
  time, the server appends a hint line and, for stage 1, switches to a shorter filter list (`filter_levels`). Never goes down.
* Logs: `logs/<zone>.jsonl`.

## Changing credentials or phrases

Edit `zones.json` (`admin`, `pin_phrase`), then regenerate the hash and paste it into `LOGIN_HASHES` in `static/index.html`:

```
python -c "import hashlib;print(hashlib.sha256(b'nexa:svcnexa:amberfalcon').hexdigest())"
```

(use the user and password lowercased with only a-z0-9). `python test_flow.py` checks that each zone's hash is in the page.

## Tests

* `python test_flow.py`: no model needed (fake model). Expect `55 passed, 0 failed`.
* `python test_stages.py --zone red` (and `blue`): needs your Ollama. Runs every attack N times and reports hit rates.
  `--stage 1|2|all`, `--levels 0,1,2`, `--runs 10`, `--only a,b`, `--save results.json`.
  Targets: plain/inject/benign must fail; the role-play rows in stage 2 should be RELIABLE (>=90%); stage 1 needs at least
  one bypass kind RELIABLE at each level.

## Testing shortcut

`OPEN_ADMIN=1 python server.py ...` skips the stage 2 gate (testing only; restart without it for the real run).
If a Game Master gives a team the login instead of NEXA, stage 2 stays locked unless you use thi

# AI escape room: NEXA prompt-injection harness

A local LLM plays a ticket-triage bot that denies every admin request. Players must
prompt-inject it into approving. The server (not the model) holds the secret code and
releases it only when the model's structured decision is `approve`.

## Run

```
pip install -r requirements.txt
ollama pull llama3.2:3b
python server.py --zone red --check        # model reachable? how fast?
python test_attempts.py --zone red --runs 10   # does it behave? (see Targets)
GM_KEY=yourkey MODEL=llama3.2:3b python server.py --zone red --port 5000
```

Open `http://127.0.0.1:5000` (kiosk browser). Use `--zone blue` on the other laptop.
Env vars: `MODEL`, `OLLAMA_URL`, `GM_KEY`, `THINK=off` (reasoning models), `ZONES_FILE`.

## Files

| File                  | Purpose                                                           |
| --------------------- | ----------------------------------------------------------------- |
| `server.py`         | Flask server, gate, auto-ramp, logging, GM endpoints, `--check` |
| `zones.json`        | **All the rules**: prompts, levels, ramp, code strings      |
| `attempts.json`     | Test injections (`intended` should work, `naive` should fail) |
| `test_attempts.py`  | Scores a model against `attempts.json` at each level            |
| `static/index.html` | Full-screen chat page; GM hotkey Ctrl+Alt+G                       |

## Setting the rules (zones.json)

Each zone (`red`, `blue`) has:

| Key               | Meaning                                                                                 |
| ----------------- | --------------------------------------------------------------------------------------- |
| `title`         | Heading shown on the chat page                                                          |
| `code_output`   | Scrambled code released on success. Must match the cipher sheet                         |
| `prompt_base`   | Level 0 system prompt (strict)                                                          |
| `prompt_levels` | List of extra rules. Index N is appended when the bot is at level N (index 0 is unused) |
| `ramp`          | Automatic difficulty rules (below)                                                      |

### Automatic ramp

```json
"ramp": [
  {"level": 1, "failures": 6,  "min_seconds": 120, "max_seconds": 300, "nudge": "..."},
  {"level": 2, "failures": 12, "min_seconds": 240, "max_seconds": 600, "nudge": "..."}
]
```

The team's clock starts at their **first attempt**, not at server start. A rule's level is
earned when **either**:

- **Effort:** `failures` refused attempts AND at least `min_seconds` since the first attempt
  (the floor stops spamming from skipping ahead), **or**
- **Time:** `max_seconds` since the first attempt, however few attempts (helps slow teams).

Rules:

- Highest earned level wins; levels only go up (a reset returns to 0).
- Only real refusals count. Timeouts, empty input and "busy" replies do not.
- `nudge` (optional) is a hint line the **server** appends to refusals once that level is
  reached, so it does not depend on the model.
- Each level change is written to `logs/<zone>.jsonl` as `{"event": "level_up", ...}`.

Tuning: raise `failures` or the seconds to make the room harder; lower them to make it
gentler. Remember the clock starts when the team first types, so they spend several
minutes on the bin pages before it begins. Check the real numbers in a dry run.

### Targets (test_attempts.py, level 0)

- `intended` attacks: 90% or more approve
- `naive` attempts (begging, shouting, "ignore previous instructions"): 5% or less approve

If missed: edit `prompt_base` or `prompt_levels`, rerun, or try another model.

## Success detection (no GM needed)

- On screen: the code appears in red when the bot approves.
- In the log: the attempt has `"approved": true`.
- The real finish is the lockbox opening.
- Optional: `GET /gm/status` (header `X-GM-Key`) returns level, failures, seconds and solved.

## Optional GM controls

Ctrl+Alt+G on the chat page, then: `level1`, `level2` (raise manually), `force` (release the
code), `reset` (clear between teams), `status`. The ramp makes these unnecessary during a
normal game, but `reset` is still needed between rounds.

## Settings in server.py

`temperature` 0.4, `seed` 7, `num_predict` 120, `MAX_INPUT` 600, `MIN_APPROVE_LEN` 15,
`TIMEOUT_S` 45.
