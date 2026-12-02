"""Offline evaluation of classification + priority against hand-labelled examples.

  python -m eval.run_eval                 # uses the configured LLM_PROVIDER
  python -m eval.run_eval --file eval/golden_set.jsonl --min-accuracy 0.9

Exits non-zero when category accuracy is below --min-accuracy, so it can gate CI when
you change prompts, models or config/triage.yaml. Grow the golden set with real tickets
(300-500 is a good target) and add every override agents make in the UI.
"""

import argparse
import json
import sys
from collections import Counter, defaultdict
from pathlib import Path

from app.config import get_settings
from app.llm.prompts import CLASSIFY_VERSION
from app.pipeline.classify import classify
from app.pipeline.prefilter import redact
from app.pipeline.priority import score_ticket


def main(argv=None) -> int:
    p = argparse.ArgumentParser()
    p.add_argument("--file", default=str(Path(__file__).parent / "golden_set.jsonl"))
    p.add_argument("--min-accuracy", type=float, default=0.0)
    p.add_argument("--show-errors", action="store_true")
    args = p.parse_args(argv)

    rows = [json.loads(l) for l in Path(args.file).read_text(encoding="utf-8").splitlines() if l.strip()]
    s = get_settings()
    print(f"Evaluating {len(rows)} examples with {s.llm_provider}/{s.llm_model or 'heuristic'} ({CLASSIFY_VERSION})\n")

    correct = pri_correct = failed = 0
    per_cat: dict[str, Counter] = defaultdict(Counter)
    confusion: Counter = Counter()
    errors = []
    for r in rows:
        out, _ = classify(r["subject"], redact(r["body"]), [])
        gold = r["category"]
        if out is None:
            failed += 1
            per_cat[gold]["fn"] += 1
            errors.append((r["subject"], gold, "FAILED", r.get("priority"), "-"))
            continue
        pr = score_ticket(out.category, out.urgency_signals, out.sentiment, r.get("tier"), False).priority
        if out.category == gold:
            correct += 1
            per_cat[gold]["tp"] += 1
        else:
            per_cat[gold]["fn"] += 1
            per_cat[out.category]["fp"] += 1
            confusion[(gold, out.category)] += 1
        if "priority" in r:
            pri_correct += pr == r["priority"]
        if out.category != gold or ("priority" in r and pr != r["priority"]):
            errors.append((r["subject"], gold, out.category, r.get("priority"), pr))

    n = len(rows)
    acc = correct / n if n else 0
    print(f"Category accuracy: {acc:.1%} ({correct}/{n}), invalid outputs: {failed}")
    with_pri = sum(1 for r in rows if "priority" in r)
    if with_pri:
        print(f"Priority accuracy: {pri_correct / with_pri:.1%} ({pri_correct}/{with_pri})")
    print(f"\n{'category':<18}{'precision':>10}{'recall':>10}{'support':>9}")
    for cat in sorted(per_cat):
        c = per_cat[cat]
        prec = c["tp"] / (c["tp"] + c["fp"]) if c["tp"] + c["fp"] else 0
        rec = c["tp"] / (c["tp"] + c["fn"]) if c["tp"] + c["fn"] else 0
        print(f"{cat:<18}{prec:>10.0%}{rec:>10.0%}{c['tp'] + c['fn']:>9}")
    if confusion:
        print("\nMost common confusions (gold -> predicted):")
        for (g, pred), k in confusion.most_common(5):
            print(f"  {g} -> {pred}: {k}")
    if args.show_errors and errors:
        print("\nErrors (subject | gold cat | predicted | gold pri | predicted pri):")
        for e in errors:
            print("  " + " | ".join(str(x) for x in e))
    return 0 if acc >= args.min_accuracy else 1


if __name__ == "__main__":
    sys.exit(main())
