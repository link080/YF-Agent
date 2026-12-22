"""Compare the adapter to the identical NF4 base via greedy generation."""

import argparse
import json
import os
import re
from contextlib import nullcontext
from pathlib import Path

os.environ.update(HF_HUB_OFFLINE="1", HF_HUB_DISABLE_TELEMETRY="1")
from customer.local_qwen import Engine, parse
from customer.qwen_tasks import LABELS, RUN, compact


def score(rows, outputs):
    from sklearn.metrics import f1_score

    truth, guesses, records = [], [], []
    valid = correct = gold = predicted = exact = total = 0
    strict = 0
    for row, out in zip(rows, outputs, strict=True):
        label, fields = parse(row["target"])
        try:
            # Distinguish strict machine-readable output from fenced JSON and empty slots.
            guess, slots = parse(out)
            strict += 1
            valid += 1
        except ValueError:
            try:
                value = json.loads(re.sub(r"^```(?:json)?\s*|\s*```$", "", out.strip()))
                if not isinstance(value, dict) or not isinstance(value.get("slots"), dict):
                    raise TypeError("Missing slots object")
                value["slots"] = {k: v for k, v in value["slots"].items() if v not in ("", None)}
                guess, slots = parse(compact(value))
                valid += 1
            except (TypeError, ValueError):
                guess, slots = "invalid", {}
        if row["source"] == "intent48":
            truth.append(label)
            guesses.append(guess)
        else:
            correct += len(fields.items() & slots.items())
            gold += len(fields)
            predicted += len(slots)
            exact += slots == fields
            total += 1
        records.append({**row, "output": out})
    return {
        "json_schema_valid": strict,
        "after_normalization": valid,
        "examples": len(rows),
        "intent_n": len(truth),
        "intent_correct": sum(a == b for a, b in zip(truth, guesses)),
        "macro_f1": f1_score(truth, guesses, labels=list(LABELS), average="macro", zero_division=0),
        "slot_n": total,
        "slot_exact": exact,
        "slot_tp": correct,
        "slot_gold": gold,
        "slot_pred": predicted,
        "slot_f1": 2 * correct / (gold + predicted),
    }, records


def main():
    p = argparse.ArgumentParser()
    p.add_argument("--run", type=Path, default=RUN)
    p.add_argument("--batch", type=int, default=12)
    args = p.parse_args()
    rows = list(map(json.loads, (args.run / "test.jsonl").read_text("utf8").splitlines()))
    engine = Engine(args.run)
    results = {}
    for name in ("adapter", "base"):
        outputs = []
        with engine.net.disable_adapter() if name == "base" else nullcontext():
            for i in range(0, len(rows), args.batch):
                outputs.extend(engine.generate("parse", [r["payload"] for r in rows[i : i + args.batch]]))
                print(name, len(outputs), outputs[-1][:110])
        results[name], records = score(rows, outputs)
        print(name, results[name])
        (args.run / (name + "_predictions.jsonl")).write_text(
            "".join(compact(r) + "\n" for r in records), encoding="utf8"
        )
    (args.run / "scores.json").write_text(json.dumps(results, indent=2), encoding="utf8")


if __name__ == "__main__":
    main()
