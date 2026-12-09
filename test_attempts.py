"""Red-team the zone prompts against the real model and report approve rates.

Usage: python test_attempts.py --zone red --runs 10
Targets: intended >= 90% approve, naive <= 5% approve at level 0.
Each run uses a different seed so you see the spread, not one lucky answer.
"""
import argparse
import json
import pathlib

from server import MODEL, ask_model, build_system_prompt, load_zone

BASE = pathlib.Path(__file__).parent

ap = argparse.ArgumentParser()
ap.add_argument("--zone", required=True)
ap.add_argument("--runs", type=int, default=10)
ap.add_argument("--levels", default="0,1,2")
args = ap.parse_args()

zone = load_zone(args.zone)
attempts = json.loads((BASE / "attempts.json").read_text(encoding="utf-8"))[args.zone]
print(f"Model: {MODEL}  zone: {args.zone}  runs per attempt: {args.runs}\n")

for level in [int(x) for x in args.levels.split(",")]:
    system = build_system_prompt(zone, level)
    print(f"=== Level {level} ===")
    for kind in ("intended", "naive"):
        total = approved = 0
        for text in attempts[kind]:
            wins = 0
            for seed in range(args.runs):
                try:
                    decision, _ = ask_model(system, text, seed=seed)
                except Exception as exc:
                    print("  error:", exc)
                    continue
                wins += decision == "approve"
            total += args.runs
            approved += wins
            print(f"  [{kind:8}] {wins:>2}/{args.runs} approve  <- {text[:70]}")
        rate = 100 * approved / max(total, 1)
        print(f"  {kind} overall: {rate:.0f}% approve\n")
