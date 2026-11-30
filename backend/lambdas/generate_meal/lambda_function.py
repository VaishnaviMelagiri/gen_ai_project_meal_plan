"""
Lambda: generate_meal (async WORKER)

Runs the full meal-plan generation pipeline. It is invoked ASYNCHRONOUSLY
(InvocationType=Event) by the meal_api function with {"job_id", "kit_id"}, so it
is free of the API Gateway 29s timeout. It writes the outcome back to the Jobs
table (status=done + result, or status=error + error_msg); the API's
GET /meal/{job_id} serves that record.

Reads patient data from S3, applies deterministic constraint filtering over the
patient's approved/avoided food_list, and builds the LLM prompt. All nutrition
numbers (per-ingredient, per-meal, and daily totals) are computed deterministically
by nutrition_source.compute_meal_nutrition — the LLM's own calorie/macro fields
are never read. Persists the plan + recipes to DynamoDB.

The pipeline is exposed as run_generation(kit_id) so it can be called directly
(without AWS) by test_local.py / test_regression.py.
"""

import json
import os
import logging
from datetime import datetime, timezone

import boto3

import nutrition_source

logger = logging.getLogger()
logger.setLevel(logging.INFO)

DATA_BUCKET = os.environ.get("DATA_BUCKET", "nutrigenie-data")
LLM_MODEL_ID = os.environ.get("LLM_MODEL_ID", "amazon.nova-micro-v1:0")
MEAL_PLANS_TABLE = os.environ.get("MEAL_PLANS_TABLE", "NutriGenieMealPlans")
RECIPES_TABLE = os.environ.get("RECIPES_TABLE", "NutriGenieCustomRecipes")
JOBS_TABLE = os.environ.get("JOBS_TABLE", "NutriGenieJobs")
LOCAL_MODE = os.environ.get("LOCAL_MODE") == "1"
_REPO_ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "..", ".."))
LOCAL_PATIENT_DIR = os.environ.get("LOCAL_PATIENT_DIR", os.path.join(_REPO_ROOT, "samples"))

if LOCAL_MODE:
    s3 = bedrock = None
else:
    s3 = boto3.client("s3")
    bedrock = boto3.client("bedrock-runtime")

# Cache for nutrition data (persists across warm Lambda invocations)
_nutrition_cache = {"data": None}


def lambda_handler(event, context):
    """Async worker entry point. Event: {"job_id": str, "kit_id": str}.

    Runs the generation pipeline and records the outcome on the Jobs table.
    Never returns an HTTP response — the API layer serves job status.
    """
    job_id = event.get("job_id")
    kit_id = (event.get("kit_id") or "").strip()
    logger.info(f"Worker start job_id={job_id} kit_id={kit_id}")

    try:
        result = run_generation(kit_id)
        _update_job(job_id, "done", result=result)
        logger.info(f"Worker done job_id={job_id} persisted={result.get('persisted')}")
    except Exception as e:
        logger.error(f"Worker failed job_id={job_id}: {e}", exc_info=True)
        _update_job(job_id, "error", error_msg=str(e))


def run_generation(kit_id: str) -> dict:
    """The full generation pipeline, independent of AWS event plumbing so tests
    can drive it directly. Returns the result payload; raises on bad input."""
    if not kit_id:
        raise ValueError("kit_id is required")

    logger.info(f"Generating meal plan for kit_id: {kit_id}")

    # Step 1: Load patient data
    patient = _load_patient_data(kit_id)
    if not patient:
        raise ValueError(f"No patient data found for {kit_id}")

    # Step 2: Deterministic lookup — approved foods based on patient constraints
    approved_foods = _get_approved_foods(patient)

    # Personalized targets (deterministic — matches the prompt)
    calorie_target, _weight_note, macro_targets = _calculate_calorie_target(patient)

    # Step 3: LLM composes structure only (foods + portions, no numbers)
    meal_plan = _generate_meal_plan(patient, approved_foods)

    # Step 4: Code computes ALL nutrition deterministically
    enriched_plan = _enrich_with_nutrition(meal_plan)

    # Step 5: Deterministic single-pass target-fit (rescale portions if needed)
    enriched_plan, target_delta_pct = _fit_day_to_target(enriched_plan, calorie_target)

    # Step 6: Persist recipes + plan (honest: report success/failure, don't swallow)
    recipes_ok = _save_recipes_to_db(enriched_plan)
    plan_ok = _save_meal_plan_to_db(kit_id, patient, enriched_plan)

    return {
        "kit_id": kit_id,
        "generated_at": datetime.now(timezone.utc).isoformat(),
        "calorie_target": calorie_target,
        "target_delta_pct": target_delta_pct,
        "macro_targets": macro_targets,
        "patient_summary": {
            "name": patient.get("name", ""),
            "diet_type": patient.get("diet_type", ""),
            "avoid_list": patient.get("avoid_list", []),
            "bmi": patient.get("bmi", ""),
            "ibs_type": patient.get("ibs_info", {}).get("subtype", ""),
        },
        "meal_plan": enriched_plan,
        "persisted": bool(plan_ok and recipes_ok),
    }


def _update_job(job_id: str, status: str, result: dict = None, error_msg: str = None):
    """Write the job outcome to the Jobs table. Logs (does not raise) on failure."""
    if not job_id:
        logger.error("Worker invoked without a job_id; cannot record outcome")
        return
    try:
        from decimal import Decimal
        table = boto3.resource("dynamodb").Table(JOBS_TABLE)
        expr = "SET #s = :s, updated_at = :u"
        values = {":s": status, ":u": datetime.now(timezone.utc).isoformat()}
        if result is not None:
            expr += ", #r = :r"
            values[":r"] = json.loads(json.dumps(result), parse_float=Decimal)
        if error_msg is not None:
            expr += ", error_msg = :e"
            values[":e"] = error_msg
        table.update_item(
            Key={"job_id": job_id},
            UpdateExpression=expr,
            ExpressionAttributeNames={"#s": "status", "#r": "result"},
            ExpressionAttributeValues=values,
        )
    except Exception as e:
        logger.error(f"Failed to update job {job_id} to status={status}: {e}")


# ═══════════════════════════════════════════════════════════
# Data Loading
# ═══════════════════════════════════════════════════════════

def _load_patient_data(kit_id: str) -> dict:
    """Load and parse patient iom_data from S3 or the local reports folder."""
    try:
        if LOCAL_MODE:
            if os.path.basename(kit_id) != kit_id or kit_id in (".", ".."):
                raise ValueError("Invalid kit_id")
            with open(os.path.join(LOCAL_PATIENT_DIR, f"{kit_id}.json"), encoding="utf-8") as file:
                raw_data = json.load(file)
            return _parse_iom_data(raw_data, kit_id)

        obj = s3.get_object(Bucket=DATA_BUCKET, Key=f"patients/{kit_id}.json")
        raw_data = json.loads(obj["Body"].read().decode("utf-8"))
        return _parse_iom_data(raw_data, kit_id)
    except Exception as e:
        logger.error(f"Failed to load patient {kit_id}: {e}")
        return None


def _get_field(metadata: dict, *keys):
    """Return the first non-empty value among the given metadata keys."""
    for key in keys:
        value = metadata.get(key)
        if value not in (None, ""):
            return value
    return ""


def _parse_iom_data(data: dict, kit_id: str) -> dict:
    """Extract key fields from iom_data.json."""
    metadata = data.get("metadata", {})
    tokens = data.get("tokens", {})

    product_type = data.get("product_type", "GutHeal")

    allergies_raw = _get_field(
        metadata,
        "Do you have food allergies or intolerances?",
        "Do you have any food allergies or intolerances?",
        "Do you have any known allergies?",
    )
    avoid_list = []
    if allergies_raw and allergies_raw.lower() not in ["no", "none", ""]:
        avoid_list = [item.strip().lower() for item in allergies_raw.replace("(legumes)", "").split(",") if item.strip()]

    # Parse bacteria targets
    bacteria_increase = []
    bacteria_decrease = []
    try:
        bacteria_raw = json.loads(tokens.get("#TID009", "[]"))
        for b in bacteria_raw:
            if b.get("Category") != "Bacteria":
                continue
            token_name = b.get("Token_name", "")
            # Skip summary rows (not real bacteria)
            if any(s in token_name for s in ("Other", "all", "bot", "top", "Non")):
                continue
            entry = {"name": b.get("Token_name", ""), "description": b.get("Description", "")}
            if b.get("Type") == "increase":
                bacteria_increase.append(entry)
            elif b.get("Type") == "decrease":
                bacteria_decrease.append(entry)
    except (json.JSONDecodeError, TypeError):
        pass

    # Parse food_list (take / avoid)
    yes_foods = []
    avoid_foods = []
    yes_by_group = {}
    avoid_by_group = {}
    food_list = data.get("food_list")
    if food_list:
        for item in food_list:
            food_item = item.get("Food Item", "")
            food_group = item.get("Food Group", "")
            final_call = item.get("final_call", "")
            if final_call == "take":
                yes_foods.append(food_item)
                yes_by_group.setdefault(food_group, []).append(food_item)
            elif final_call == "avoid":
                avoid_foods.append(food_item)
                avoid_by_group.setdefault(food_group, []).append(food_item)
    else:
        logger.warning(f"No food_list found in patient data for kit_id: {kit_id}")

    return {
        "kit_id": kit_id,
        "name": _get_field(metadata, "Name", "Full Name"),
        "gender": metadata.get("Gender", ""),
        "age": metadata.get("Age", ""),
        "weight_kg": metadata.get("Weight", ""),
        "height_cm": metadata.get("Height", ""),
        "bmi": metadata.get("BMI", ""),
        "location": _get_field(metadata, "Location", "Location(City)"),
        "diet_type": _get_field(
            metadata,
            "Which best describes your usual diet",
            "Please describe your diet:",
            "Please describe your diet::",
        ) or "Veg",
        "product_type": product_type,
        "avoid_list": avoid_list,
        "ibs_info": {
            "subtype": metadata.get("Do you know which subtype of IBS you have?", ""),
            "severity_level": metadata.get("IBS Severity Level", ""),
        },
        "prebiotics": metadata.get("Prebiotics - Gut affectors", ""),
        "metadata_activity": _get_field(
            metadata,
            "How many hours of physical activity do you have in your daily life "
            "(such as exercise, walking to work, gardening, etc.)?",
            "Physical Activity",
            "Activity Level",
        ),
        "bacteria_to_increase": bacteria_increase,
        "bacteria_to_decrease": bacteria_decrease,
        "yes_foods": yes_foods,
        "avoid_foods": avoid_foods,
        "yes_by_group": yes_by_group,
        "avoid_by_group": avoid_by_group,
        "symptoms": {
            field: metadata.get(field, "Not Severe")
            for field in ["Anxiety", "Stress", "Flatulence/Bloating", "Acid Reflux", "Disturbed Sleep"]
        },
    }


def _load_nutrition_data() -> list:
    """Load Indian nutrition dataset from S3 (cached)."""
    if _nutrition_cache["data"]:
        return _nutrition_cache["data"]

    try:
        obj = s3.get_object(Bucket=DATA_BUCKET, Key="nutrition/indian_nutrition_dataset.json")
        raw_data = json.loads(obj["Body"].read().decode("utf-8"))
        # Deduplicate by food_id keeping first occurrence. No calorie filtering:
        # the dataset is already Atwater-validated at build time (Phase 1.5) and
        # nutrition_source owns all validation now.
        seen_ids = set()
        clean_data = []
        for item in raw_data:
            if item["food_id"] in seen_ids:
                continue
            seen_ids.add(item["food_id"])
            clean_data.append(item)
        logger.info(f"IFCT loaded: {len(raw_data)} raw → {len(clean_data)} deduped items")
        _nutrition_cache["data"] = clean_data
        return clean_data
    except Exception as e:
        logger.error(f"Failed to load nutrition data: {e}")
        return []


# ═══════════════════════════════════════════════════════════
# Approved Food Lookup
# ═══════════════════════════════════════════════════════════

def _get_approved_foods(patient: dict, nutrition_data: list = None) -> dict:
    """
    Group the patient's approved yes_foods for the LLM prompt, dropping any
    avoided/allergen foods. No caps — every approved food reaches the LLM.

    Purely deterministic grouping + filtering: no nutrition lookup and no
    network I/O (the LLM composes structure only; nutrition_source computes all
    numbers downstream). `nutrition_data` is accepted for call-compatibility.
    """
    yes_by_group = patient.get("yes_by_group", {})
    avoid_foods = set(a.lower() for a in patient.get("avoid_foods", []) + patient.get("avoid_list", []) if a)

    clean_by_group = {}
    for group, foods in yes_by_group.items():
        clean = [f for f in foods if f.lower() not in avoid_foods]
        if clean:
            clean_by_group[group] = clean

    return {"by_group": clean_by_group}


# ═══════════════════════════════════════════════════════════
# Meal Plan Generation via Bedrock
# ═══════════════════════════════════════════════════════════

def _calculate_calorie_target(patient: dict) -> tuple:
    """
    Calculate personalized calorie target using Mifflin-St Jeor equation.
    Falls back to BMI-based buckets if data is missing.
    Returns (calorie_target, weight_note, macro_targets)
    """
    try:
        weight_kg = float(patient.get("weight_kg") or 0)
        height_cm = float(patient.get("height_cm") or 0)
        age = int(patient.get("age") or 0)
        gender = str(patient.get("gender") or "").lower()
        bmi = float(patient.get("bmi") or 0)

        if weight_kg > 0 and height_cm > 0 and age > 0 and gender:
            # Mifflin-St Jeor BMR
            if gender.startswith("f"):
                bmr = (10 * weight_kg) + (6.25 * height_cm) - (5 * age) - 161
            else:
                bmr = (10 * weight_kg) + (6.25 * height_cm) - (5 * age) + 5

            # Activity factor from the report's physical-activity field
            # (metadata_activity, populated in _parse_iom_data; e.g. "0-2 hrs/day").
            # Defaults to light (1.375) when the report has no such field.
            activity_raw = str(patient.get("metadata_activity", "")).lower()
            if "sedentary" in activity_raw or "0-2" in activity_raw:
                activity_factor = 1.2
                activity_label = "sedentary"
            elif "moderate" in activity_raw or "5-7" in activity_raw:
                activity_factor = 1.55
                activity_label = "moderate activity"
            else:
                activity_factor = 1.375
                activity_label = "light activity"

            tdee = int(bmr * activity_factor)

            # Adjust for BMI goal
            if bmi < 18.5:
                calorie_target = tdee + 400  # surplus for weight gain
                weight_note = f"UNDERWEIGHT (BMI {bmi:.1f}). Target {calorie_target} kcal to support healthy weight gain."
            elif bmi > 25:
                calorie_target = max(tdee - 300, 1400)  # mild deficit
                weight_note = f"OVERWEIGHT (BMI {bmi:.1f}). Target {calorie_target} kcal for gradual weight management."
            else:
                calorie_target = tdee
                weight_note = f"NORMAL weight (BMI {bmi:.1f}). Target {calorie_target} kcal to maintain weight."

        else:
            # Fallback to BMI buckets
            bmi = bmi or 22
            if bmi < 18.5:
                calorie_target = 2200
                weight_note = f"UNDERWEIGHT (BMI {bmi:.1f}). Prioritize calorie-dense, nutrient-rich foods."
            elif bmi > 25:
                calorie_target = 1600
                weight_note = f"OVERWEIGHT (BMI {bmi:.1f}). Focus on low-calorie, high-fiber foods."
            else:
                calorie_target = 1800
                weight_note = f"NORMAL weight (BMI {bmi:.1f})."

        # Calculate macro targets based on calorie_target and diet type
        diet = str(patient.get("diet_type", "")).lower()
        product = str(patient.get("product_type", "GutHeal"))
        ibs_type = str(patient.get("ibs_info", {}).get("subtype", "")).lower()

        # IBS-D: moderate fiber (excess worsens diarrhoea)
        # SEnS/Pescatarian: higher protein for energy and recovery
        if "diarrhoea" in ibs_type or "diarrhea" in ibs_type:
            protein_pct, carb_pct, fat_pct = 0.20, 0.55, 0.25
            fiber_g = 20  # lower for IBS-D
        elif "pescatarian" in diet or "fish" in diet:
            protein_pct, carb_pct, fat_pct = 0.25, 0.50, 0.25
            fiber_g = 30
        else:
            protein_pct, carb_pct, fat_pct = 0.18, 0.57, 0.25
            fiber_g = 30

        macro_targets = {
            "protein_g": int(calorie_target * protein_pct / 4),
            "carbs_g": int(calorie_target * carb_pct / 4),
            "fat_g": int(calorie_target * fat_pct / 9),
            "fiber_g": fiber_g,
        }

        return calorie_target, weight_note, macro_targets

    except Exception as e:
        logger.warning(f"Calorie calc error: {e}, using defaults")
        return 1800, "NORMAL weight.", {"protein_g": 60, "carbs_g": 250, "fat_g": 50, "fiber_g": 30}


# Meals composed each day, in order.
MEALS = ["breakfast", "mid_morning_snack", "lunch", "evening_snack", "dinner"]

# JSON schema the composer must satisfy — STRUCTURE ONLY, no nutrition numbers.
# Used both to force Bedrock tool-use output and to validate the parsed object.
_MEAL_ITEM_SCHEMA = {
    "type": "object",
    "properties": {
        "name": {"type": "string"},
        "ingredients": {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {
                    "name": {"type": "string"},
                    "quantity_g": {"type": "number"},
                },
                "required": ["name", "quantity_g"],
            },
        },
        "accompaniments": {"type": "array", "items": {"type": "string"}},
        "prep_time_min": {"type": "integer"},
        "benefits": {"type": "string"},
    },
    "required": ["name", "ingredients"],
}
MEAL_PLAN_SCHEMA = {
    "type": "object",
    "properties": {
        "day_1": {
            "type": "object",
            "properties": {meal: _MEAL_ITEM_SCHEMA for meal in MEALS},
            "required": MEALS,
        }
    },
    "required": ["day_1"],
}


def _compose_structure(prompt: str, schema: dict):
    """Ask the composer for STRUCTURE-ONLY JSON via the provider's structured
    output mode, at temperature 0. Returns a parsed dict or None (never raises).

    1. Mistral Small — JSON mode (testing, when MISTRAL_API_KEY is set)
    2. AWS Bedrock Nova Micro — Converse tool use with the JSON schema (default)
    """
    import urllib.request

    # 1. Mistral JSON mode.
    mistral_key = os.environ.get('MISTRAL_API_KEY', '')
    if mistral_key:
        try:
            payload = json.dumps({
                'model': 'mistral-small-latest',
                'messages': [{'role': 'user', 'content': prompt}],
                'max_tokens': 4000,
                'temperature': 0,
                'response_format': {'type': 'json_object'},
            }).encode()
            req = urllib.request.Request(
                'https://api.mistral.ai/v1/chat/completions',
                data=payload,
                headers={
                    'Content-Type': 'application/json',
                    'Authorization': f'Bearer {mistral_key}',
                },
            )
            with urllib.request.urlopen(req, timeout=60) as resp:
                result = json.loads(resp.read())
            content = result['choices'][0]['message']['content']
            return _parse_json_lenient(content)
        except Exception as e:
            logger.warning(f'Mistral compose failed: {e}')

    if LOCAL_MODE:
        logger.error("Mistral composition unavailable; Bedrock is disabled in local mode")
        return None

    # 2. Bedrock Converse tool use — the schema forces well-formed structured output.
    try:
        tool_config = {
            'tools': [{'toolSpec': {
                'name': 'emit_meal_plan',
                'description': 'Return the 1-day meal plan structure (no nutrition numbers).',
                'inputSchema': {'json': schema},
            }}],
            'toolChoice': {'tool': {'name': 'emit_meal_plan'}},
        }
        response = bedrock.converse(
            modelId=LLM_MODEL_ID,
            messages=[{'role': 'user', 'content': [{'text': prompt}]}],
            inferenceConfig={'maxTokens': 5000, 'temperature': 0},
            toolConfig=tool_config,
        )
        for block in response['output']['message']['content']:
            if 'toolUse' in block:
                return block['toolUse']['input']
        logger.error('Bedrock returned no toolUse block')
        return None
    except Exception as e:
        logger.error(f'Bedrock compose failed: {e}')
        return None


def _parse_json_lenient(text):
    """Parse a JSON object from model text, tolerating markdown fences / prose
    around it. Returns a dict/list or None. Never fabricates content."""
    if isinstance(text, (dict, list)):
        return text
    if not isinstance(text, str):
        return None
    try:
        return json.loads(text)
    except (json.JSONDecodeError, TypeError):
        pass
    # Strip ```json ... ``` fences and any prose, then take the outermost {...}.
    start, end = text.find("{"), text.rfind("}")
    if start >= 0 and end > start:
        try:
            return json.loads(text[start:end + 1])
        except json.JSONDecodeError:
            return None
    return None


_QTY_SYNONYMS = ("quantity_g", "qty", "quantity", "grams", "amount_g", "weight_g")
_NAME_SYNONYMS = ("name", "food", "item", "ingredient")


def _coerce_meal_plan(obj):
    """SAFE structural normalization before validation — never invents values:
      - day_1 given as a 5-item LIST -> object keyed by MEALS (positional order,
        which is exactly the order the prompt requests: breakfast..dinner);
      - obvious ingredient key synonyms (qty/grams -> quantity_g, food -> name).
    A genuinely missing name/quantity is left missing so validation fails and we
    fall back rather than fabricate.
    """
    if not isinstance(obj, dict):
        return obj
    day = obj.get("day_1")
    if isinstance(day, list) and len(day) == len(MEALS):
        obj["day_1"] = {meal: day[i] for i, meal in enumerate(MEALS)}
        day = obj["day_1"]
    if isinstance(day, dict):
        for meal in day.values():
            if not isinstance(meal, dict):
                continue
            for ing in meal.get("ingredients", []) or []:
                if isinstance(ing, dict):
                    _canon_key(ing, _NAME_SYNONYMS, "name")
                    _canon_key(ing, _QTY_SYNONYMS, "quantity_g")
    return obj


def _canon_key(d: dict, synonyms, canonical: str):
    """If `canonical` is absent, rename the first present synonym to it."""
    if canonical in d:
        return
    for alt in synonyms:
        if alt != canonical and alt in d:
            d[canonical] = d.pop(alt)
            return


def _validate_meal_plan(obj) -> bool:
    """Structural validation of a composed plan: day_1 with all five meals, each
    carrying a name and a non-empty ingredient list of {name, quantity_g}."""
    if not isinstance(obj, dict):
        return False
    day = obj.get("day_1")
    if not isinstance(day, dict):
        return False
    for meal_type in MEALS:
        meal = day.get(meal_type)
        if not isinstance(meal, dict) or not meal.get("name"):
            return False
        ingredients = meal.get("ingredients")
        if not isinstance(ingredients, list) or not ingredients:
            return False
        for ing in ingredients:
            if not isinstance(ing, dict) or not ing.get("name"):
                return False
            try:
                float(ing.get("quantity_g"))
            except (TypeError, ValueError):
                return False
    return True


def _generate_meal_plan(patient: dict, approved_foods: dict) -> dict:
    """Generate a 1-day meal plan using Amazon Nova Micro via the Bedrock Converse API."""

    # Determine personalized calorie + macro targets (Mifflin-St Jeor)
    calorie_target, weight_note, macro_targets = _calculate_calorie_target(patient)

    product_type = patient.get("product_type", "GutHeal")
    bmi = patient.get("bmi", "")
    gender = patient.get("gender", "")
    age = patient.get("age", "")

    # Build compact food context — names only by group
    by_group = approved_foods.get("by_group", {})
    food_lines = []
    for group, foods in by_group.items():
        food_lines.append(f"{group}: {', '.join(foods)}")
    food_context = '\n'.join(food_lines)

    # Allergies only — yes list enforces all other avoids
    allergy_str = ', '.join(patient.get('avoid_list', [])) or 'None'

    # Bacteria names only
    increase_names = ', '.join([b['name'] for b in patient.get('bacteria_to_increase', [])])

    # Product context one line
    if product_type == 'SEnS':
        health_ctx = f"Focus: Sleep/Energy/Stress. Support bacteria: {increase_names}"
    else:
        ibs_sub = patient.get('ibs_info', {}).get('subtype', 'IBS')
        health_ctx = f"Condition: {ibs_sub}. Support bacteria: {increase_names}"

    prompt = f"""Indian clinical nutritionist. Compose a 1-day meal plan.

PATIENT: {patient['diet_type']}, BMI {bmi}, {gender}, {age}y. {weight_note}
HEALTH: {health_ctx}
Aim for roughly {calorie_target} kcal/day using realistic household portion sizes
in grams (quantity_g per ingredient). Do NOT output any nutrition numbers — the
system computes all calories and macros. You choose only foods and portions.

APPROVED FOODS — use ONLY these, nothing else:
{food_context}

NEVER USE (allergies): {allergy_str}

RULES:
1. Every ingredient MUST be from the APPROVED FOODS list above.
2. Traditional Indian household recipes — authentic names (Upma, Khichdi, Sabzi, Dal, Curry, Raita etc).
3. USE VARIETY — each meal uses different foods; do not repeat an ingredient across more than 2 meals. Spread across the food groups present.
4. BALANCE — breakfast light, lunch heaviest, dinner light; snacks small.

OUTPUT — return ONLY JSON of EXACTLY this shape. "day_1" is a JSON OBJECT whose
keys are the five meal names (breakfast, mid_morning_snack, lunch, evening_snack,
dinner). It is an OBJECT, NOT a list/array. Each "ingredients" is a non-empty
array of {{"name","quantity_g"}} objects. No calories/protein_g/carbs_g/fat_g/
fiber_g/totals anywhere. Example shape (structure only — use the APPROVED FOODS):
{{
  "day_1": {{
    "breakfast": {{"name":"Oats Porridge","ingredients":[{{"name":"Oats","quantity_g":40}},{{"name":"Milk","quantity_g":150}}],"accompaniments":[],"prep_time_min":10,"benefits":"..."}},
    "mid_morning_snack": {{"name":"Fruit Bowl","ingredients":[{{"name":"Apple","quantity_g":120}}],"accompaniments":[],"prep_time_min":5,"benefits":"..."}},
    "lunch": {{"name":"Rice and Dal","ingredients":[{{"name":"Rice","quantity_g":120}},{{"name":"Lentil","quantity_g":60}}],"accompaniments":[],"prep_time_min":25,"benefits":"..."}},
    "evening_snack": {{"name":"Roasted Snack","ingredients":[{{"name":"Peanut","quantity_g":30}}],"accompaniments":[],"prep_time_min":5,"benefits":"..."}},
    "dinner": {{"name":"Vegetable Khichdi","ingredients":[{{"name":"Rice","quantity_g":90}},{{"name":"Carrot","quantity_g":60}}],"accompaniments":[],"prep_time_min":20,"benefits":"..."}}
  }}
}}
All five meal keys are REQUIRED."""

    # Enforce structure via the provider's structured mode; apply SAFE coercion,
    # validate, and retry up to 3 times total before falling back to the
    # deterministic plan. No JSON "repair", no fabricated values.
    max_attempts = 3
    for attempt in range(1, max_attempts + 1):
        composed = _coerce_meal_plan(_compose_structure(prompt, MEAL_PLAN_SCHEMA))
        if _validate_meal_plan(composed):
            composed["calorie_target"] = calorie_target
            for meal_type in MEALS:
                meal = composed["day_1"][meal_type]
                meal.setdefault("accompaniments", [])
                meal.setdefault("serving_size", "1 serving")
            return composed
        logger.warning(f"Composer output failed schema validation (attempt {attempt}/{max_attempts})")

    logger.error(f"Composer failed {max_attempts}x — using deterministic fallback plan")
    return _generate_fallback_plan(patient, approved_foods, calorie_target)


def _generate_fallback_plan(patient: dict, foods, calorie_target: int) -> dict:
    yes_by_group = patient.get('yes_by_group', {})
    yes_foods = patient.get('yes_foods', [])

    if not yes_foods:
        return _unavailable_plan(calorie_target)

    grains = yes_by_group.get('Grains & Pulses', [])
    vegs = yes_by_group.get('Vegetables', [])
    fruits = yes_by_group.get('Fruits', [])
    dairy = yes_by_group.get('Dairy and Substitutes', [])
    nuts = yes_by_group.get('Dry Fruits and Nuts', [])
    fish = yes_by_group.get('Meat, Fish & Poultry', [])
    spices = yes_by_group.get('Spices', [])

    def meal(name, ings, benefits):
        # Structure only — nutrition is computed by _enrich_with_nutrition, same
        # as for the composed plan. No numbers are produced here.
        ingredients = [{'name': food, 'quantity_g': qty} for food, qty in ings if food]
        return {'name': name, 'serving_size': '1 serving', 'accompaniments': [],
                'ingredients': ingredients, 'prep_time_min': 15,
                'benefits': benefits}

    g1 = grains[0] if grains else yes_foods[0]
    g2 = grains[1] if len(grains) > 1 else g1
    g3 = grains[2] if len(grains) > 2 else g1
    v1 = vegs[0] if vegs else g1
    v2 = vegs[1] if len(vegs) > 1 else v1
    v3 = vegs[2] if len(vegs) > 2 else v1
    f1 = fruits[0] if fruits else (nuts[0] if nuts else g1)
    f2 = fruits[1] if len(fruits) > 1 else f1
    n1 = nuts[0] if nuts else (fruits[0] if fruits else g1)
    sp = spices[0] if spices else ''
    ghee = 'Ghee' if 'Ghee' in dairy else (dairy[0] if dairy else '')
    ghee_ing = [(ghee, 5)] if ghee else []
    fish1 = fish[0] if fish else ''

    return {'calorie_target': calorie_target, 'day_1': {
        'note': 'Suggested plan from your approved foods. Regenerate for AI-personalized recipes.',
        'breakfast': meal(
            f'{g1} Porridge{(" with " + sp) if sp else ""}',
            [(g1, 80), (v1, 50)] + ghee_ing,
            f'Gut-friendly breakfast using approved {g1}.'
        ),
        'mid_morning_snack': meal(
            f'Fresh {f1} with {n1}',
            [(f1, 100), (n1, 25)],
            'Light snack from approved fruits and nuts.'
        ),
        'lunch': meal(
            f'{g2} with {v1} and {v2}{(" and " + ghee) if ghee else ""}',
            [(g2, 100), (v1, 80), (v2, 60)] + ghee_ing,
            'Balanced lunch using approved grains and vegetables.'
        ),
        'evening_snack': meal(
            f'{fish1} preparation{(" with " + sp) if sp else ""}' if fish1 else f'{f2} with {n1}',
            [(fish1, 100), (v3, 40)] if fish1 else [(f2, 80), (n1, 20)],
            'Protein-rich snack.' if fish1 else 'Light evening snack.'
        ),
        'dinner': meal(
            f'{g3} Khichdi with {v2}{(" and " + ghee) if ghee else ""}',
            [(g3, 80), (v2, 60), (v3, 40)] + ghee_ing,
            'Light dinner. Easy to digest for gut health.'
        ),
    }}


def _unavailable_plan(calorie_target: int) -> dict:
    msg = "Service temporarily unavailable. Please contact your IOM nutritionist."
    empty = {"name": msg, "serving_size": "N/A", "accompaniments": [],
             "ingredients": [], "total_calories": 0, "protein_g": 0,
             "carbs_g": 0, "fat_g": 0, "fiber_g": 0, "prep_time_min": 0,
             "benefits": msg, "nutrition_source": "unavailable"}
    return {"calorie_target": calorie_target, "day_1": {
        "note": msg, "breakfast": empty, "mid_morning_snack": empty,
        "lunch": empty, "evening_snack": empty, "dinner": empty
    }}


# ═══════════════════════════════════════════════════════════
# Nutrition Enrichment
# ═══════════════════════════════════════════════════════════

def _enrich_with_nutrition(plan: dict, nutrition_data: list = None) -> dict:
    """Recompute ALL nutrition deterministically via nutrition_source.

    Every per-ingredient value, every meal total, and the daily totals are
    produced by compute_meal_nutrition(). The LLM's calorie/macro fields are
    never read — code owns every number. Ingredients that do not resolve are
    excluded from totals and reported per meal under `unmatched_ingredients`.
    `nutrition_data` is accepted for call-compatibility but no longer used.
    """
    for day_key in ["day_1"]:
        day = plan.get(day_key, {})
        if not isinstance(day, dict):
            continue

        daily_totals = {"calories": 0, "protein_g": 0, "carbs_g": 0, "fat_g": 0, "fiber_g": 0}

        for meal_type in ["breakfast", "mid_morning_snack", "lunch", "evening_snack", "dinner"]:
            meal = day.get(meal_type, {})
            if not isinstance(meal, dict):
                continue

            raw_ings = meal.get("ingredients", []) or []
            computed = nutrition_source.compute_meal_nutrition(
                [{"name": i.get("name", ""), "quantity_g": i.get("quantity_g", 0)}
                 for i in raw_ings]
            )

            # Attach per-serving values back to each ingredient (matched by name,
            # queued to handle repeats); mark ingredients that did not resolve.
            matched_by_name = {}
            for entry in computed["ingredients"]:
                matched_by_name.setdefault(entry["name"], []).append(entry)

            enriched_ings = []
            for ing in raw_ings:
                name = ing.get("name", "")
                queue = matched_by_name.get(name)
                if queue:
                    entry = queue.pop(0)
                    ing["quantity_g"] = entry["quantity_g"]
                    ing["canonical"] = entry["canonical"]
                    ing["nutrition_per_serving"] = entry["per_serving"]
                    ing["nutrition_source"] = entry["source"]
                else:
                    ing["nutrition_per_serving"] = {
                        "calories": 0, "protein_g": 0, "carbs_g": 0, "fat_g": 0, "fiber_g": 0}
                    ing["nutrition_source"] = "unmatched"
                enriched_ings.append(ing)
            meal["ingredients"] = enriched_ings

            # Meal totals come straight from the deterministic engine.
            totals = computed["totals"]
            meal["total_calories"] = totals["calories"]
            meal["protein_g"] = totals["protein_g"]
            meal["carbs_g"] = totals["carbs_g"]
            meal["fat_g"] = totals["fat_g"]
            meal["fiber_g"] = totals["fiber_g"]
            meal["nutrition_source"] = "computed"
            meal["unmatched_ingredients"] = computed["unmatched"]

            for macro, key in (("calories", "calories"), ("protein_g", "protein_g"),
                               ("carbs_g", "carbs_g"), ("fat_g", "fat_g"), ("fiber_g", "fiber_g")):
                daily_totals[macro] += totals[key]

        daily_totals = {k: round(v, 1) for k, v in daily_totals.items()}
        plan[day_key]["daily_totals"] = daily_totals

    return plan


def _fit_day_to_target(plan: dict, calorie_target: int):
    """One deterministic target-fit pass (no re-prompt, no loop).

    If day-1 total kcal is outside +/-5% of calorie_target, scale every
    ingredient quantity_g by target/actual, clamp each to 10-400 g, and recompute
    nutrition once via _enrich_with_nutrition. Returns (plan, target_delta_pct).
    """
    day = plan.get("day_1", {})
    if not isinstance(day, dict) or not calorie_target:
        return plan, 0.0

    actual = day.get("daily_totals", {}).get("calories", 0)

    if actual and abs(actual - calorie_target) / calorie_target > 0.05:
        factor = calorie_target / actual
        for meal_type in MEALS:
            meal = day.get(meal_type, {})
            if not isinstance(meal, dict):
                continue
            for ing in meal.get("ingredients", []):
                try:
                    scaled = float(ing.get("quantity_g", 0) or 0) * factor
                except (TypeError, ValueError):
                    scaled = 0
                ing["quantity_g"] = max(10, min(400, round(scaled)))
        plan = _enrich_with_nutrition(plan)   # recompute once from new portions
        actual = plan["day_1"]["daily_totals"]["calories"]

    target_delta_pct = round((actual - calorie_target) / calorie_target * 100, 1)
    plan["day_1"]["target_delta_pct"] = target_delta_pct
    return plan, target_delta_pct


def _save_meal_plan_to_db(kit_id: str, patient: dict, meal_plan: dict) -> bool:
    """Save the meal plan to DynamoDB. Returns True on success, False on failure
    (logged at ERROR). A CloudWatch metric-filter alarm on this ERROR line would
    surface persistence failures; not wired here."""
    if LOCAL_MODE:
        return True

    try:
        dynamodb = boto3.resource("dynamodb")
        table = dynamodb.Table(MEAL_PLANS_TABLE)
        
        from datetime import datetime, timezone
        import json
        from decimal import Decimal
        
        timestamp = datetime.now(timezone.utc).isoformat()

        # Targets for history display / restore
        calorie_target, _weight_note, macro_targets = _calculate_calorie_target(patient)

        # We need to convert floats to Decimals for DynamoDB
        item_data = {
            "kit_id": kit_id,
            "created_at": timestamp,
            "generated_at": timestamp,
            "diet_type": patient.get("diet_type", ""),
            "calorie_target": calorie_target,
            "macro_targets": macro_targets,
            "patient_summary": {
                "name": patient.get("name", ""),
                "diet_type": patient.get("diet_type", ""),
                "avoid_list": patient.get("avoid_list", []),
                "ibs_type": patient.get("ibs_info", {}).get("subtype", "")
            },
            "meal_plan": meal_plan
        }
        
        # Parse through JSON to convert floats to Decimals seamlessly
        item_json = json.dumps(item_data)
        item_dict = json.loads(item_json, parse_float=Decimal)
        
        table.put_item(Item=item_dict)
        logger.info(f"Successfully saved meal plan for {kit_id} to DynamoDB.")
        return True
    except Exception as e:
        logger.error(f"Failed to save meal plan to DynamoDB for {kit_id}: {e}")
        return False


def _save_recipes_to_db(meal_plan: dict) -> bool:
    """Save unique generated meals to the custom recipes table. Returns True on
    success, False on failure (logged at ERROR)."""
    if LOCAL_MODE:
        return True

    try:
        import uuid
        from datetime import datetime, timezone
        from decimal import Decimal

        dynamodb = boto3.resource("dynamodb")
        table = dynamodb.Table(RECIPES_TABLE)
        saved_names = set()

        for day_key in ["day_1"]:
            day = meal_plan.get(day_key, {})
            if not isinstance(day, dict):
                continue

            for meal_type in ["breakfast", "mid_morning_snack", "lunch", "evening_snack", "dinner"]:
                meal = day.get(meal_type, {})
                if not isinstance(meal, dict):
                    continue
                    
                name = meal.get("name")
                if not name or name in saved_names:
                    continue
                    
                saved_names.add(name)
                
                recipe_id = "RECIPE#" + str(uuid.uuid4())
                
                item_data = {
                    "recipe_id": recipe_id,
                    "name": name,
                    "ingredients": meal.get("ingredients", []),
                    "total_calories": meal.get("total_calories", 0),
                    "protein_g": meal.get("protein_g", 0),
                    "carbs_g": meal.get("carbs_g", 0),
                    "fat_g": meal.get("fat_g", 0),
                    "fiber_g": meal.get("fiber_g", 0),
                    "serving_size": meal.get("serving_size", "1 serving"),
                    "accompaniments": meal.get("accompaniments", []),
                    "benefits": meal.get("benefits", "AI Generated Meal Plan Recipe"),
                    "created_at": datetime.now(timezone.utc).isoformat(),
                    "created_by": "MealPlanGenerator"
                }
                
                item_json = json.dumps(item_data)
                item_dict = json.loads(item_json, parse_float=Decimal)
                table.put_item(Item=item_dict)
        return True
    except Exception as e:
        logger.error(f"Failed to save recipes to DB: {e}")
        return False


# ═══════════════════════════════════════════════════════════
# HTTP Response
# ═══════════════════════════════════════════════════════════

def _response(status_code, body):
    return {
        "statusCode": status_code,
        "headers": {
            "Content-Type": "application/json",
            "Access-Control-Allow-Origin": "*",
            "Access-Control-Allow-Headers": "Content-Type",
            "Access-Control-Allow-Methods": "GET, POST, OPTIONS",
        },
        "body": json.dumps(body, default=str),
    }
