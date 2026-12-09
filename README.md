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
