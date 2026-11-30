#!/usr/bin/env python3
"""
Convert the official IFCT 2017 export (scripts/index.csv) into the NutriGenie
nutrition JSON (backend/data/indian_nutrition_dataset.json).

Root cause of the old dataset's 81% failure rate
-------------------------------------------------
index.csv holds ~17 physical rows per food — one per IFCT nutrient sub-table
(proximates, minerals, vitamins, amino acids, fatty acids, ...). The previous
parser walked EVERY row and emitted a record from every table that happened to
have >=10 numbers, so each food produced several bogus rows (e.g. a mineral
table's iron in mg landing in "fat_g", energy near 0). It also swapped fat/ash
and lost names on rows that begin with the sample count.

Correct layout (verified against known foods)
----------------------------------------------
Only the FIRST row per food code is the proximate composition. Its tokens are:
    idx0 = number of samples
    idx1 = moisture (g)
    idx2 = protein (g)
    idx3 = ash (g)
    idx4 = fat (g)              <-- previously mis-read as idx3
    (fibre block + carbohydrate appear only when the food has them)
    last = energy (kJ)          --> kcal = kJ / 4.184
Three proximate layouts occur, distinguished by token count:
    10 -> ...fat, fibre_total, fibre_insol, fibre_sol, carb, energy
     7 -> ...fat, carb, energy                    (dairy/juice, no fibre)
     6 -> ...fat, energy                           (egg/meat/fish, carb~=0)
Shorter rows (oils) carry no energy column and are dropped.

Rows are DROPPED (never synthesized) when the name is not a real food, a macro
is missing/negative, or the Atwater relative error exceeds 0.20 — enforced by
nutrition_source.is_valid so the output passes scripts/validate_local_dataset.py.
"""

import os
import re
import sys
import json
import shutil
import logging
from collections import Counter

import pandas as pd

# Reuse the single validation source of truth.
_SCRIPT_DIR = os.path.dirname(os.path.abspath(__file__))
_REPO_ROOT = os.path.dirname(_SCRIPT_DIR)
sys.path.insert(0, os.path.join(_REPO_ROOT, "backend", "lambdas", "generate_meal"))
import nutrition_source as ns  # noqa: E402

# is_valid logs every reject at WARNING; during a full rebuild that is just noise.
logging.getLogger("nutrition_source").setLevel(logging.ERROR)

DEFAULT_CSV = os.path.join(_SCRIPT_DIR, "index.csv")
DEFAULT_OUT = os.path.join(_REPO_ROOT, "backend", "data", "indian_nutrition_dataset.json")
# Build copy bundled into the worker Lambda artifact (backend/data/ is outside
# the function CodeUri, so a copy must live inside it for `sam build`). Kept in
# sync here so regenerating the catalog updates both.
WORKER_COPY = os.path.join(_REPO_ROOT, "backend", "lambdas", "generate_meal",
                           "data", "indian_nutrition_dataset.json")

KJ_PER_KCAL = 4.184

_NUM_RE = re.compile(r"^[-+]?\d*\.?\d+(±[-+]?\d*\.?\d+)?$")


def _numbers(raw: str) -> list:
    """Numeric tokens of a raw row, stripping ±stddev; order preserved."""
    return [float(t.split("±")[0]) for t in str(raw).split() if _NUM_RE.match(t)]


def _leading_name(raw: str) -> str:
    """Tokens before the first numeric token (the sample count) = the food name."""
    name_toks = []
    for tok in str(raw).split():
        if _NUM_RE.match(tok):
            break
        name_toks.append(tok)
    return " ".join(name_toks).strip()


def _pick_name(rows: list) -> str:
    """Most common non-empty leading name across a food's rows (longest breaks ties)."""
    names = [n for n in (_leading_name(r) for r in rows) if n]
    if not names:
        return ""
    counts = Counter(names)
    top = max(counts.values())
    return max((n for n, c in counts.items() if c == top), key=len)


def _is_real_food_name(name: str) -> bool:
    """Reject junk names like '6', '1', '' — need real alphabetic content."""
    return len(re.sub(r"[^A-Za-z]", "", name)) >= 3


def _proximate_per_100g(nums: list) -> dict | None:
    """Map a proximate row's numbers to per-100g macros, or None if unmappable."""
    n = len(nums)
    if n == 10:
        protein, ash, fat, fibre, carb, energy_kj = (
            nums[2], nums[3], nums[4], nums[5], nums[8], nums[9])
    elif n == 7:
        protein, ash, fat, fibre, carb, energy_kj = (
            nums[2], nums[3], nums[4], 0.0, nums[5], nums[6])
    elif n == 6:
        protein, ash, fat, fibre, carb, energy_kj = (
            nums[2], nums[3], nums[4], 0.0, 0.0, nums[5])
    else:
        return None  # oils / malformed rows carry no usable energy column

    moisture = nums[1]
    if not (0 <= moisture <= 100) or energy_kj <= 0:
        return None  # first row is not a proximate composition

    return {
        "calories": round(energy_kj / KJ_PER_KCAL, 2),
        "protein_g": round(protein, 2),
        "carbs_g": round(carb, 2),
        "fat_g": round(fat, 2),
        "fiber_g": round(fibre, 2),
    }


def process_ifct_csv_to_json(csv_path: str = DEFAULT_CSV, output_path: str = DEFAULT_OUT) -> None:
    print(f"Loading IFCT dataset from {csv_path}...")
    df = pd.read_csv(csv_path)

    output, stats = [], Counter()
    for code, grp in df.groupby("Food_Code", sort=False):
        rows = list(grp["Raw_Data"])
        stats["codes"] += 1

        name = _pick_name(rows)
        if not _is_real_food_name(name):
            stats["dropped_bad_name"] += 1
            continue

        per_100g = _proximate_per_100g(_numbers(rows[0]))
        if per_100g is None:
            stats["dropped_unmappable"] += 1
            continue

        if not ns.is_valid(per_100g):  # missing/negative macros or Atwater > 0.20
            stats["dropped_invalid"] += 1
            continue

        output.append({
            "food_id": str(code),
            "category": "General",
            "name_en": name,
            "name_hi": "",
            "name_regional": {},
            "per_100g": per_100g,
            "micronutrients": {"iron_mg": 0.0, "calcium_mg": 0.0, "zinc_mg": 0.0},
            "common_dishes": [name],
            "allergen_tags": [],
            "season": "year-round",
        })
        stats["kept"] += 1

    with open(output_path, "w", encoding="utf-8") as fh:
        json.dump(output, fh, indent=4, ensure_ascii=False)

    # Keep the worker's bundled build copy in sync (unless a custom out path was given).
    if os.path.abspath(output_path) == os.path.abspath(DEFAULT_OUT):
        os.makedirs(os.path.dirname(WORKER_COPY), exist_ok=True)
        shutil.copyfile(output_path, WORKER_COPY)
        print(f"Synced worker build copy: {WORKER_COPY}")

    print(f"Food codes seen:        {stats['codes']}")
    print(f"  kept (valid):         {stats['kept']}")
    print(f"  dropped (bad name):   {stats['dropped_bad_name']}")
    print(f"  dropped (unmappable): {stats['dropped_unmappable']}")
    print(f"  dropped (invalid):    {stats['dropped_invalid']}")
    print(f"Wrote {len(output)} records to {output_path}")


if __name__ == "__main__":
    csv_path = sys.argv[1] if len(sys.argv) > 1 else DEFAULT_CSV
    out_path = sys.argv[2] if len(sys.argv) > 2 else DEFAULT_OUT
    process_ifct_csv_to_json(csv_path, out_path)
