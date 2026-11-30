# NutriGenie — Architecture & Data Flow (v2)

This describes the system **as deployed in `template.yaml`**. `template.yaml` is the
source of truth; if this document and the template ever disagree, the template wins.

---

## 1. Storage

- **Amazon S3** (`nutrigenie-data-*`): `patients/{kit_id}.json` — patient profile +
  approved/avoided `food_list`. (The nutrition catalog ships **inside the worker Lambda**
  at `backend/data/indian_nutrition_dataset.json`, not S3.)
- **Amazon DynamoDB**:
  - `NutriGenieJobs-*` — async job records, keyed by `job_id` (`status`, `result`,
    `error_msg`, `created_at`).
  - `NutriGenieMealPlans-*` — generated plans, keyed by `kit_id` + `created_at` (read by
    `/history`).
  - `NutriGenieCustomRecipes-*` — individual meals, keyed by `recipe_id`.

---

## 2. Request flow (asynchronous job model)

```
Browser (static frontend)
   │  HTTPS, x-api-key on protected routes
   ▼
Amazon API Gateway
   ├─ POST /meal            ─▶ meal_api ── create Jobs(pending) ── invoke worker (async) ── 202 {job_id}
   ├─ GET  /meal/{job_id}   ─▶ meal_api ── read Jobs ── {status, result|error}
   ├─ GET  /patient/{kit_id}─▶ load_patient ── reads S3            (open)
   ├─ POST /recipe          ─▶ save_recipe  ── writes DynamoDB     (open)
   └─ GET  /history/{kit_id}─▶ history      ── reads DynamoDB      (API key)

generate_meal (WORKER, async, no API event)
   ── reads S3, composes via LLM, computes nutrition, writes MealPlans/Recipes,
      writes outcome to Jobs
```

`POST /meal` returns immediately with a `job_id`; the browser polls `GET /meal/{job_id}`
until `status` is `done` or `error`. This keeps every synchronous request well under the
API Gateway 29s limit while the worker runs up to 300s.

---

## 3. The worker pipeline: `generate_meal` → `run_generation(kit_id)`

1. **Load & parse** the patient JSON from S3 (`_load_patient_data`, `_parse_iom_data`).
2. **Filter foods deterministically** into "take"/"avoid" groups (`_get_approved_foods`) —
   pure grouping + allergen filtering, no network I/O. Only approved foods reach the prompt.
3. **Compute targets** with **Mifflin–St Jeor** (gender/age/height/weight + activity from
   the report), falling back to BMI buckets when fields are missing
   (`_calculate_calorie_target`).
4. **Compose (structure only)** at `temperature 0` (`_generate_meal_plan` → `_compose_structure`):
   - **Mistral Small** JSON mode when `MISTRAL_API_KEY` is set (primary), otherwise
   - **Amazon Bedrock Nova Micro** via `Converse` **tool use** with a JSON schema.
   The result is schema-validated (`_validate_meal_plan`); on failure it retries once, then
   builds a deterministic **fallback plan** from approved foods (`_generate_fallback_plan`).
   The model returns **no nutrition numbers** — and any it volunteers are ignored.
5. **Compute nutrition deterministically** (`_enrich_with_nutrition` →
   `nutrition_source.compute_meal_nutrition`): each ingredient is resolved and scaled by
   `quantity_g`; unresolved ingredients are excluded from totals and reported.
6. **Target-fit** (`_fit_day_to_target`): one pass rescales portions if the day is outside
   ±5% of target; reports `target_delta_pct`.
7. **Persist** plan + recipes (`_save_*_to_db`, which return success/failure →
   `result.persisted`), then write the result to the Jobs table.

Single day, five meals: breakfast, mid-morning snack, lunch, evening snack, dinner.
There is **no retrieval/RAG** — just deterministic filtering, structured composition, and
a code-owned nutrition engine.

### Nutrition source (`nutrition_source.py`)

`get_nutrition` → local IFCT catalog → USDA FoodData Central (curated first) → Open Food
Facts, first record passing the **Atwater validator** (`is_valid`), cached in-memory.
`resolve` maps free-text names to canonical entries (normalize → hand-alias → exact →
rapidfuzz `token_set_ratio ≥ 90`, with a specializing-token guard). See the README for
detail. **This module owns every number the user sees.**

---

## 4. Security posture

- **API-key auth + usage plan** (rate 10 / burst 20 / quota 1000-day) on `/meal`,
  `/meal/{job_id}`, `/history`. `/patient` and `/recipe` are open.
- **Least-privilege IAM:** Bedrock scoped to the `nova-micro` foundation-model ARN;
  DynamoDB per-table; `meal_api` limited to invoking the worker + Jobs CRUD.
- **Secrets** via `NoEcho` SAM parameters (`MistralApiKey`, `UsdaApiKey`).

**Not claimed:** the API key is not per-user authentication (Cognito/JWT is the next step),
CORS is `*`, and the frontend/data buckets are public. This is a demo, not a
compliance-grade deployment — **no medical/HIPAA claims** — do not put real patient data in it.

---

## 5. Why serverless

Lambda + API Gateway + S3 + DynamoDB: no servers, cost scales toward zero when idle, and
concurrency scales with load rather than a fixed fleet. The async worker split also
decouples slow LLM/nutrition work from the user-facing request.
