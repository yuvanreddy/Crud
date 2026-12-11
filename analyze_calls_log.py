"""
analyze_calls_log.py -- Summarizes calls_log.jsonl to inspect call distribution,
stand-aside reasons, score breakdowns, and core-input alignment patterns.

Run:
    python analyze_calls_log.py [path/to/calls_log.jsonl]
"""

import json
import sys
from collections import Counter
from pathlib import Path


def analyze_log(log_path: Path):
    if not log_path.exists():
        print(f"Log file not found: {log_path}")
        print("Run the volume watcher across trading slots to generate calls_log.jsonl first.")
        return

    records = []
    with log_path.open("r", encoding="utf-8") as fh:
        for line in fh:
            line = line.strip()
            if line:
                try:
                    records.append(json.loads(line))
                except Exception:
                    continue

    total_calls = len(records)
    print("==================================================")
    print(f"         CALL LOG SUMMARY ({total_calls} Total Calls)")
    print("==================================================\n")

    if total_calls == 0:
        print("No valid log entries found.")
        return

    # 1. Action Breakdown
    actions = Counter(r.get("action", "UNKNOWN") for r in records)
    print("--- 1. Action Distribution ---")
    for act, count in actions.most_common():
        pct = (count / total_calls) * 100
        print(f"  {act:<20}: {count:3d} ({pct:5.1f}%)")
    print()

    # 2. Stand Aside Reasons
    stand_aside_reasons = []
    for r in records:
        if r.get("action") == "STAND ASIDE":
            reason = r.get("reason", "No reason recorded")
            if "below the" in reason:
                category = "Score below threshold (Chop/No conviction)"
            elif "core inputs" in reason:
                category = "Core inputs disagreed (OI / Vol / RSI conflict)"
            elif "0 DTE late session" in reason or "avoid new buyer" in reason:
                category = "Expiry theta guard (0 DTE late entry block)"
            elif "liquid enough" in reason or "volume >=" in reason:
                category = "Liquidity / volume filter rejected strike"
            else:
                category = reason
            stand_aside_reasons.append(category)

    if stand_aside_reasons:
        print("--- 2. Stand-Aside Reason Breakdown ---")
        reason_counts = Counter(stand_aside_reasons)
        for cat, count in reason_counts.most_common():
            pct = (count / len(stand_aside_reasons)) * 100
            print(f"  {cat:<48}: {count:3d} ({pct:5.1f}%)")
        print()

    # 3. Score Distribution
    scores = [r.get("score", 0) for r in records]
    print("--- 3. Combined Score Summary ---")
    print(f"  Min Score : {min(scores):+d}")
    print(f"  Max Score : {max(scores):+d}")
    print(f"  Avg Score : {sum(scores)/len(scores):+.2f}")
    score_counts = Counter(scores)
    print("  Score Spread:")
    for sc in sorted(score_counts.keys()):
        bar = "#" * score_counts[sc]
        print(f"    {sc:+2d} | {score_counts[sc]:2d} {bar}")
    print()

    # 4. Slot Breakdown
    slots = Counter(r.get("slot", "N/A") for r in records)
    print("--- 4. Calls by Scheduled Slot ---")
    for slot in sorted(slots.keys()):
        slot_records = [r for r in records if r.get("slot") == slot]
        trade_count = sum(1 for r in slot_records if r.get("action") != "STAND ASIDE")
        print(f"  Slot {slot} | Total: {len(slot_records):2d} | Active Trades: {trade_count:2d} | Stand Aside: {len(slot_records)-trade_count:2d}")
    print()


if __name__ == "__main__":
    path = Path(sys.argv[1]) if len(sys.argv) > 1 else Path(__file__).parent / "calls_log.jsonl"
    analyze_log(path)