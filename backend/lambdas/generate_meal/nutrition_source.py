"""
Single nutrition-lookup interface for the generate_meal Lambda.

Replaces the hardcoded NUTRITION_DB dict and the fragile CSV parser with one
`get_nutrition(food_name)` entry point backed by real, free data sources and
validated against the Atwater energy check.

Lookup order (first VALID hit wins, then cached in-memory for warm reuse):
  1. Local validated catalog  -> backend/data/indian_nutrition_dataset.json
  2. USDA FoodData Central API -> needs env USDA_API_KEY
  3. Open Food Facts API       -> free, no key, final fallback

Every candidate is run through `is_valid()` before it is returned, so callers
never receive a record with missing/negative macros or an energy value that is
inconsistent with its macros.

Deliberately dependency-free (stdlib urllib only) so the Lambda deploys with no
extra layers, and network lookups NEVER raise — they log and return None.
"""

import os
import re
import json
import logging
import urllib.parse
import urllib.request

from rapidfuzz import fuzz, process

logger = logging.getLogger(__name__)
if not logging.getLogger().handlers:
    logging.basicConfig(level=logging.INFO)

# ── Configuration ────────────────────────────────────────────────────────────

MACRO_KEYS = ("calories", "protein_g", "carbs_g", "fat_g", "fiber_g")

# Atwater tolerance: |4P + 4C + 9F - kcal| / max(kcal, 1) must be <= this.
ATWATER_TOLERANCE = 0.20

# Short timeout — a slow food API must never hold up a meal-plan request.
HTTP_TIMEOUT_SECONDS = 4

# USDA FoodData Central nutrient IDs.
USDA_NUTRIENT_IDS = {
    "calories": 1008,   # Energy (kcal)
    "protein_g": 1003,  # Protein
    "fat_g": 1004,      # Total lipid (fat)
    "carbs_g": 1005,    # Carbohydrate, by difference
    "fiber_g": 1079,    # Fiber, total dietary
}

_DATA_PATH = os.environ.get(
    "NUTRITION_DATASET_PATH",
    os.path.join(os.path.dirname(__file__), "..", "..", "data", "indian_nutrition_dataset.json"),
)

# ── In-memory caches (persist across warm Lambda invocations) ─────────────────

# food_name (lowercased) -> result dict | None
_result_cache: dict = {}
# lazily built {lower_name: per_100g_record} index over the local catalog
_local_index: dict | None = None
# lazily built {normalized_alias: canonical_display_name} index over the catalog
_canonical_idx: dict | None = None

# Minimum rapidfuzz token_set_ratio to accept a fuzzy canonical match.
FUZZY_MIN_SCORE = 90

# Tokens that materially change a food's nutrition (a preparation/form) or name a
# product our local catalog does not hold. Two uses:
#   1. A fuzzy candidate that DROPS one of these query tokens is rejected — it
#      prevents token_set_ratio's subset trap (query "coconut oil" scoring the
#      flesh entry "coconut" at 100 and returning ~624 kcal instead of ~900).
#   2. A query containing one lets resolve() fall through to USDA/OFF for the
#      specialized form (mustard oil, ghee) instead of returning None.
SPECIALIZING_TOKENS = {
    "oil", "ghee", "powder", "fried", "dried", "raw", "roasted", "juice",
    "paste", "pickle",
}

# Hand aliases: common Indian names -> a catalog/looked-up food. Each target must
# exist in the local catalog or resolve via get_nutrition (USDA/OFF).
HAND_ALIASES = {
    "poha": "rice flakes",
    "atta": "wheat flour",
    "palak": "spinach",
    "dal": "lentil",
    "curd": "yogurt",
    "jeera": "cumin",
    # Common foods absent from the local IFCT catalog -> exact USDA search terms
    # that resolve to a curated (Foundation/SR Legacy) entry. Keys are normalized
    # (singularized) forms: "oats" -> "oat", "blueberries"/"berries" -> berry.
    "oat": "oats dry",          # Cereals, QUAKER, Quick Oats, Dry (~371 kcal)
    "blueberry": "blueberries",  # Blueberries, raw (~57 kcal)
    "berry": "blueberries",      # generic berries -> blueberries
    "buckwheat": "buckwheat",    # Buckwheat grain (~343 kcal)
    "cassava": "cassava",        # Cassava, raw (~160 kcal)
}


# ── Validation ────────────────────────────────────────────────────────────────

def _atwater_deviation(per_100g: dict) -> float:
    """Relative gap between stated calories and Atwater-estimated calories.

    Returns a large sentinel (inf) when a macro needed for the check is
    missing/non-numeric so callers treat it as a failure.
    """
    try:
        calories = float(per_100g["calories"])
        protein = float(per_100g["protein_g"])
        carbs = float(per_100g["carbs_g"])
        fat = float(per_100g["fat_g"])
    except (KeyError, TypeError, ValueError):
        return float("inf")
    estimated = 4 * protein + 4 * carbs + 9 * fat
    return abs(estimated - calories) / max(calories, 1)


def is_valid(per_100g: dict) -> bool:
    """True if a per-100g record is usable.

    Rejects (and logs) records with missing or negative macros, or that fail
    the Atwater energy check (macros inconsistent with stated calories by more
    than ATWATER_TOLERANCE). Fiber is optional but must be non-negative if given.
    """
    if not isinstance(per_100g, dict):
        logger.warning("nutrition reject: not a dict: %r", per_100g)
        return False

    # calories + the three macros must be present and numeric.
    for key in ("calories", "protein_g", "carbs_g", "fat_g"):
        value = per_100g.get(key)
        try:
            numeric = float(value)
        except (TypeError, ValueError):
            logger.warning("nutrition reject: missing/non-numeric %s in %r", key, per_100g)
            return False
        if numeric < 0:
            logger.warning("nutrition reject: negative %s=%s in %r", key, value, per_100g)
            return False

    # Fiber is optional, but a supplied fiber value must not be negative.
    fiber = per_100g.get("fiber_g")
    if fiber is not None:
        try:
            if float(fiber) < 0:
                logger.warning("nutrition reject: negative fiber_g=%s in %r", fiber, per_100g)
                return False
        except (TypeError, ValueError):
            logger.warning("nutrition reject: non-numeric fiber_g=%s in %r", fiber, per_100g)
            return False

    deviation = _atwater_deviation(per_100g)
    if deviation > ATWATER_TOLERANCE:
        logger.warning(
            "nutrition reject: Atwater deviation %.2f > %.2f for %r",
            deviation, ATWATER_TOLERANCE, per_100g,
        )
        return False

    return True


# ── Public entry point ─────────────────────────────────────────────────────────

def get_nutrition(food_name: str) -> dict | None:
    """Return validated per-100g nutrition for a food, or None.

    Consults the local catalog, then USDA, then Open Food Facts, returning the
    first VALID hit. Results (including confirmed misses) are cached in-memory
    keyed by the lowercased name for warm Lambda reuse.

    Returned dict shape:
        {"name": str, "source": "local"|"usda"|"openfoodfacts",
         "calories": float, "protein_g": float, "carbs_g": float,
         "fat_g": float, "fiber_g": float}
    """
    if not food_name or not food_name.strip():
        return None

    key = food_name.strip().lower()
    if key in _result_cache:
        return _result_cache[key]

    for lookup in (_lookup_local, _lookup_usda, _lookup_openfoodfacts):
        result = lookup(food_name)
        if result is not None:
            _result_cache[key] = result
            return result

    _result_cache[key] = None
    return None


# ── Canonical resolver ──────────────────────────────────────────────────────────

def _singularize(token: str) -> str:
    """Very simple singularizer: berries->berry, seeds->seed, grams->gram."""
    if len(token) > 4 and token.endswith("ies"):
        return token[:-3] + "y"
    if len(token) > 3 and token.endswith("s") and not token.endswith("ss"):
        return token[:-1]
    return token


def _normalize(name: str) -> str:
    """Lowercase, strip punctuation, collapse spaces, singularize each token."""
    if not name:
        return ""
    cleaned = re.sub(r"[^a-z0-9\s]", " ", name.lower())
    tokens = [_singularize(t) for t in cleaned.split()]
    return " ".join(tokens).strip()


def _simple_base(name: str) -> str:
    """The common food name = text before the first comma or parenthesis."""
    return re.split(r"[,(]", name)[0].strip()


def _canonical_index() -> dict:
    """Build (once) {normalized_alias: canonical_display_name} from the catalog."""
    global _canonical_idx
    if _canonical_idx is not None:
        return _canonical_idx

    index: dict = {}
    try:
        with open(_DATA_PATH, encoding="utf-8") as fh:
            records = json.load(fh)
    except (OSError, ValueError) as exc:
        logger.error("nutrition: could not load catalog for resolver %s: %s", _DATA_PATH, exc)
        records = []

    for record in records:
        names = [record.get("name_en", "")] + list(record.get("common_dishes", []))
        for name in names:
            base = _simple_base(name)
            key = _normalize(base)
            if key:
                index.setdefault(key, base)  # first occurrence wins (deterministic)

    _canonical_idx = index
    logger.info("nutrition: canonical index built (%d aliases)", len(index))
    return index


def resolve(food_name: str):
    """Map a free-text food name to (canonical_name, per_100g) or None.

    Resolution order: hand alias -> exact canonical match -> rapidfuzz
    token_set_ratio (>= FUZZY_MIN_SCORE) -> direct USDA/OFF lookup. The final
    per-100g always comes from get_nutrition(canonical) so the layered fallback
    and Atwater validation apply uniformly.
    """
    resolved = _resolve_full(food_name)
    if resolved is None:
        return None
    canonical, nutrition = resolved
    per_100g = {macro: nutrition[macro] for macro in MACRO_KEYS}
    return canonical, per_100g


def _resolve_full(food_name: str, _depth: int = 0):
    """Like resolve() but returns (canonical, full get_nutrition dict incl. source).

    `_depth > 0` marks a hand-alias target — a name WE curated, so a direct
    USDA/OFF lookup on it is trustworthy (e.g. curd -> yogurt, absent from the
    local catalog). Arbitrary caller input is never sent to USDA free-text
    search, so a nonsense name resolves to None instead of a spurious product.
    """
    norm = _normalize(food_name)
    if not norm:
        return None

    # 1. Hand alias -> resolve the (trusted) target through the same pipeline.
    if _depth == 0 and norm in HAND_ALIASES:
        return _resolve_full(HAND_ALIASES[norm], _depth=1)

    index = _canonical_index()
    query_tokens = set(norm.split())

    # A USDA/OFF fallback on the raw query is allowed for curated alias targets
    # (_depth > 0) and for specialized forms (e.g. "* oil", "ghee") our catalog
    # does not hold — but never for arbitrary input, so nonsense stays unmatched.
    external_ok = _depth > 0 or bool(query_tokens & SPECIALIZING_TOKENS)

    # 2. Exact canonical match, else 3. fuzzy match (token_set_ratio >= cutoff).
    canonical = index.get(norm)
    if canonical is None:
        match = process.extractOne(
            norm, list(index.keys()),
            scorer=fuzz.token_set_ratio, score_cutoff=FUZZY_MIN_SCORE,
        )
        if match is not None:
            candidate_tokens = set(match[0].split())
            # Reject subset matches that drop a food-changing token (token_set_ratio
            # scores "coconut" == 100 for "coconut oil"). Legitimate specializations
            # like "gram" -> "bengal gram" (candidate is a superset) are kept.
            dropped = (query_tokens - candidate_tokens) & SPECIALIZING_TOKENS
            if dropped:
                external_ok = True   # local match is unsafe — prefer USDA/OFF
            else:
                canonical = index[match[0]]

    if canonical is not None:
        # Route through get_nutrition so USDA/OFF fills a canonical not held locally.
        nutrition = get_nutrition(canonical)
        if nutrition is not None:
            return canonical, nutrition

    if external_ok:
        nutrition = get_nutrition(food_name)
        if nutrition is not None:
            return norm, nutrition

    # 4. No confident match -> None (caller treats it as unmatched).
    return None


# ── Deterministic nutrition engine ──────────────────────────────────────────────

def compute_meal_nutrition(ingredients) -> dict:
    """Compute per-ingredient and total nutrition for a meal, deterministically.

    Each ingredient is {"name": str, "quantity_g": number}. For every ingredient
    that resolves, per-100g values are scaled by quantity_g/100. Ingredients that
    do NOT resolve are listed in `unmatched` and EXCLUDED from totals — never
    given fabricated numbers. Totals are the sum of matched ingredients only.

    Returns:
        {"ingredients": [{"name", "quantity_g", "canonical", "per_serving", "source"}],
         "totals": {calories, protein_g, carbs_g, fat_g, fiber_g},
         "unmatched": [name, ...]}
    """
    matched, unmatched = [], []
    totals = {macro: 0.0 for macro in MACRO_KEYS}

    for ingredient in ingredients or []:
        name = (ingredient.get("name") or "").strip()
        if not name:
            continue

        try:
            quantity_g = float(ingredient.get("quantity_g", 0) or 0)
        except (TypeError, ValueError):
            quantity_g = 0.0

        resolved = _resolve_full(name)
        if resolved is None:
            unmatched.append(name)
            continue

        canonical, nutrition = resolved
        scale = quantity_g / 100.0
        per_serving = {macro: round(nutrition[macro] * scale, 1) for macro in MACRO_KEYS}
        for macro in MACRO_KEYS:
            totals[macro] += nutrition[macro] * scale

        matched.append({
            "name": name,
            "quantity_g": quantity_g,
            "canonical": canonical,
            "per_serving": per_serving,
            "source": nutrition.get("source"),
        })

    totals = {macro: round(value, 1) for macro, value in totals.items()}
    return {"ingredients": matched, "totals": totals, "unmatched": unmatched}


# ── Source 1: local validated catalog ──────────────────────────────────────────

def _load_local_index() -> dict:
    """Build (once) a lowercased-name index over the local dataset."""
    global _local_index
    if _local_index is not None:
        return _local_index

    index: dict = {}
    try:
        with open(_DATA_PATH, encoding="utf-8") as fh:
            records = json.load(fh)
    except (OSError, ValueError) as exc:
        logger.error("nutrition: could not load local catalog %s: %s", _DATA_PATH, exc)
        _local_index = index
        return index

    for record in records:
        per_100g = record.get("per_100g", {})
        names = [record.get("name_en", "")] + list(record.get("common_dishes", []))
        for name in names:
            if not name:
                continue
            index.setdefault(name.strip().lower(), per_100g)

    _local_index = index
    logger.info("nutrition: local catalog indexed (%d names)", len(index))
    return index


def _lookup_local(food_name: str) -> dict | None:
    """Exact match first, then substring match, returning the first valid hit."""
    index = _load_local_index()
    name = food_name.strip().lower()

    per_100g = index.get(name)
    if per_100g is not None and is_valid(per_100g):
        return _shape(food_name, "local", per_100g)

    for cat_name, per_100g in index.items():
        if name in cat_name or cat_name in name:
            if is_valid(per_100g):
                return _shape(food_name, "local", per_100g)
    return None


# ── Source 2: USDA FoodData Central ─────────────────────────────────────────────

def _lookup_usda(food_name: str) -> dict | None:
    # DEMO_KEY is the api.data.gov shared key (rate-limited to ~30 req/hr) — a
    # safe fallback so lookups still work before a real USDA_API_KEY is wired in.
    api_key = os.environ.get("USDA_API_KEY", "").strip() or "DEMO_KEY"

    # Prefer USDA-curated data (Foundation / SR Legacy) over noisy Branded
    # products; only fall back to Branded if the curated search yields nothing.
    for data_types in ("Foundation,SR Legacy", "Branded"):
        result = _usda_search(food_name, api_key, data_types)
        if result is not None:
            return result
    return None


def _usda_search(food_name: str, api_key: str, data_types: str) -> dict | None:
    """One FoodData Central search; return the first result that is_valid, or None."""
    query = urllib.parse.urlencode({
        "query": food_name,
        "dataType": data_types,
        "pageSize": 3,
        "api_key": api_key,
    })
    url = f"https://api.nal.usda.gov/fdc/v1/foods/search?{query}"

    data = _http_get_json(url)
    if not data:
        return None

    for food in data.get("foods") or []:
        by_id = {}
        for nutrient in food.get("foodNutrients", []):
            nid = nutrient.get("nutrientId")
            if nid is not None:
                by_id[nid] = nutrient.get("value")

        # Some search hits omit the energy nutrient; without it every macro would
        # default to 0.0 and trivially pass the Atwater check. Skip such results
        # so we don't return an all-zero record — try the next hit / Branded.
        energy = by_id.get(USDA_NUTRIENT_IDS["calories"])
        if not energy or energy <= 0:
            continue

        per_100g = {
            macro: by_id.get(USDA_NUTRIENT_IDS[macro], 0.0)
            for macro in MACRO_KEYS
        }
        if is_valid(per_100g):
            return _shape(food.get("description", food_name), "usda", per_100g)
    return None


# ── Source 3: Open Food Facts (free, no key) ────────────────────────────────────

def _lookup_openfoodfacts(food_name: str) -> dict | None:
    query = urllib.parse.urlencode({
        "search_terms": food_name,
        "search_simple": 1,
        "action": "process",
        "json": 1,
        "page_size": 5,
    })
    url = f"https://world.openfoodfacts.org/cgi/search.pl?{query}"

    data = _http_get_json(url)
    if not data:
        return None

    for product in data.get("products", []):
        nutriments = product.get("nutriments", {})
        per_100g = {
            "calories": nutriments.get("energy-kcal_100g"),
            "protein_g": nutriments.get("proteins_100g"),
            "carbs_g": nutriments.get("carbohydrates_100g"),
            "fat_g": nutriments.get("fat_100g"),
            "fiber_g": nutriments.get("fiber_100g", 0.0),
        }
        if is_valid(per_100g):
            name = product.get("product_name") or food_name
            return _shape(name, "openfoodfacts", per_100g)
    return None


# ── Helpers ─────────────────────────────────────────────────────────────────────

def _http_get_json(url: str) -> dict | None:
    """GET a URL and parse JSON. Never raises — logs and returns None on error."""
    try:
        req = urllib.request.Request(url, headers={
            "User-Agent": "NutriGenie/1.0 (meal-plan-generator)",
            "Accept": "application/json",
        })
        with urllib.request.urlopen(req, timeout=HTTP_TIMEOUT_SECONDS) as resp:
            return json.loads(resp.read().decode("utf-8"))
    except Exception as exc:  # network, timeout, decode — all non-fatal
        logger.warning("nutrition: HTTP lookup failed for %s: %s", url, exc)
        return None


def _shape(name: str, source: str, per_100g: dict) -> dict:
    """Normalize a validated per-100g record into the public return shape."""
    result = {"name": name, "source": source}
    for macro in MACRO_KEYS:
        result[macro] = round(float(per_100g.get(macro, 0.0) or 0.0), 2)
    return result


def _clear_caches() -> None:
    """Reset in-memory caches. Used by tests."""
    global _local_index, _canonical_idx
    _result_cache.clear()
    _local_index = None
    _canonical_idx = None
