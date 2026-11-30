#!/usr/bin/env python3
"""
Run the entire local nutrition catalog through nutrition_source.is_valid() and
report how many records pass, how many fail, and the worst offenders by Atwater
energy deviation.

Usage:
    python3 scripts/validate_local_dataset.py [path/to/dataset.json]

Exit status is 0 always — this is a reporting tool, not a gate.
"""

import os
import sys
import json

# Make the Lambda's nutrition_source importable when run from the repo root.
_REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(_REPO_ROOT, "backend", "lambdas", "generate_meal"))

import nutrition_source as ns  # noqa: E402

DEFAULT_DATASET = os.path.join(_REPO_ROOT, "backend", "data", "indian_nutrition_dataset.json")


def main(dataset_path: str) -> int:
    with open(dataset_path, encoding="utf-8") as fh:
        records = json.load(fh)

    passed = 0
    failed = []  # (deviation, food_id, name, per_100g)

    for record in records:
        per_100g = record.get("per_100g", {})
        name = record.get("name_en", "?")
        food_id = record.get("food_id", "?")
        if ns.is_valid(per_100g):
            passed += 1
        else:
            deviation = ns._atwater_deviation(per_100g)
            failed.append((deviation, food_id, name, per_100g))

    total = len(records)
    fail_count = len(failed)
    print(f"Dataset: {dataset_path}")
    print(f"Total records: {total}")
    print(f"  PASS: {passed} ({passed / total:.1%})" if total else "  PASS: 0")
    print(f"  FAIL: {fail_count} ({fail_count / total:.1%})" if total else "  FAIL: 0")

    if failed:
        # Sort worst first; inf (missing-macro) deviations bubble to the top.
        failed.sort(key=lambda row: row[0], reverse=True)
        print("\nWorst offenders (by Atwater deviation):")
        print(f"  {'dev':>8}  {'food_id':<10} name / per_100g")
        for deviation, food_id, name, per_100g in failed[:20]:
            dev_str = "inf" if deviation == float("inf") else f"{deviation:.2f}"
            print(f"  {dev_str:>8}  {food_id:<10} {name}")
            print(
                f"           kcal={per_100g.get('calories')} "
                f"P={per_100g.get('protein_g')} "
                f"C={per_100g.get('carbs_g')} "
                f"F={per_100g.get('fat_g')} "
                f"fiber={per_100g.get('fiber_g')}"
            )

    return 0


if __name__ == "__main__":
    path = sys.argv[1] if len(sys.argv) > 1 else DEFAULT_DATASET
    sys.exit(main(path))
