
<div align="center">
  <h1>NutriGenie by IOM Bioworks</h1>
  <p><b>A serverless, kit-ID-based personalized Indian meal-plan generator</b></p>
</div>

<br/>

NutriGenie generates a **single-day**, personalized Indian meal plan from a patient's
IOM gut-health report. A patient enters their kit ID; the backend loads their profile
and approved/avoided food list, computes a calorie and macro target, asks an LLM to
**compose** the day's meals from the allowed foods, and then **computes every nutrition
number in code** from a validated nutrition source. The model never supplies the numbers.

---

## 🛡️ Core idea: the LLM composes, code computes

The model is fenced in by deterministic logic on both sides, and it is never trusted for
a single calorie:

1. **Deterministic constraint filtering (input).** The patient's `food_list` is parsed
   into "take" and "avoid" groups; only approved foods (minus allergens) reach the prompt.
2. **Structure-only composition.** The LLM is asked, at `temperature 0` via the provider's
   **structured output** (Bedrock Converse tool use / Mistral JSON mode), to return only
   `{name, ingredients:[{name, quantity_g}], accompaniments, prep_time_min, benefits}` per
   meal — **no calorie/macro fields**. The output is schema-validated (one retry, else a
   deterministic fallback plan). There is no fragile "JSON repair".
3. **Deterministic nutrition (output).** For every ingredient, `compute_meal_nutrition`
   resolves the food to a validated per-100g record and scales it by `quantity_g`. Meal
   totals and daily totals are the sum of matched ingredients only. An ingredient that
   cannot be resolved is **excluded from totals and reported** under `unmatched_ingredients`
   — never given fabricated numbers.
4. **Deterministic target-fit.** If the day's calories fall outside ±5% of the target, one
   pass rescales every `quantity_g` by `target/actual` (clamped 10–400 g) and recomputes.
   The response reports `target_delta_pct`.

### The layered nutrition source

`nutrition_source.get_nutrition(food)` returns the first **validated** per-100g hit from:

1. **Local IFCT catalog** — `backend/data/indian_nutrition_dataset.json`, rebuilt by
   `scripts/expand_ifct_dataset.py` from the raw IFCT 2017 export and Atwater-validated at
   build time (see `scripts/validate_local_dataset.py`).
2. **USDA FoodData Central** — curated tiers (`Foundation`, `SR Legacy`) preferred over
   Branded; short timeout; never raises.
3. **Open Food Facts** — free, no key, final fallback.

Results (hits and misses) are cached in-memory for warm-Lambda reuse. `resolve()` maps a
free-text food name to a canonical catalog entry via normalization, a small hand-alias map
(e.g. `poha`→rice flakes, `atta`→wheat flour), exact match, then rapidfuzz
`token_set_ratio ≥ 90` — with a guard so a specialized form (`coconut oil`) never collapses
to the wrong catalog entry (`coconut` flesh).

**Every record must pass the Atwater check** (`is_valid`): macros present and non-negative,
and `|4·protein + 4·carbs + 9·fat − kcal| / kcal ≤ 0.20`. This is what rejects corrupted
rows (e.g. an "almond" row with `fat = 2.2 g` at 609 kcal).

---

## 🔀 Request flow (asynchronous)

Generation can take longer than the API Gateway 29s limit, so it runs as a background job:

```
POST /meal {kit_id}
   → meal_api creates a Jobs record (status=pending),
     invokes the generate_meal worker asynchronously (InvocationType=Event),
     returns 202 {job_id}

worker (generate_meal): load patient → targets → compose → compute → target-fit
     → persist → write result to Jobs (status=done | error)

GET /meal/{job_id}
   → { status: "pending" }                        (keep polling)
   → { status: "done",  result: {...meal_plan} }  (render)
   → { status: "error", error: "..." }            (show message)
```

The frontend polls `GET /meal/{job_id}` on an interval with a timeout and a loading state.

---

## 🔐 Auth & least privilege

- **API-key auth + usage plan** on API Gateway: `/meal`, `/meal/{job_id}`, and `/history`
  require an `x-api-key` header. Rate 10 rps, burst 20, quota 1000/day.
- **Least-privilege IAM:** Bedrock is scoped to the specific `nova-micro` foundation-model
  ARN (not `*`); DynamoDB access is per-table; `meal_api` may only invoke the worker and
  read/write the Jobs table.
- **Secrets** (`MistralApiKey`, `UsdaApiKey`) are `NoEcho` SAM parameters supplied at deploy
  time — never committed.

---

## 📦 Layout

```
backend/lambdas/
  meal_api/         POST /meal (create job + async invoke), GET /meal/{job_id}
  generate_meal/    async worker: full pipeline + nutrition_source.py
  load_patient/     GET /patient/{kit_id}
  save_recipe/      POST /recipe
  history/          GET /history/{kit_id}
backend/data/       indian_nutrition_dataset.json (validated IFCT catalog)
scripts/            expand_ifct_dataset.py, validate_local_dataset.py
tests/              pytest suite (nutrition source, resolver, meal pipeline)
frontend/           vanilla-JS single page (polls the async job)
template.yaml       SAM template
```

---

## 🧪 Tests & CI

```bash
pip install -r requirements.txt           # boto3, rapidfuzz
python -m pytest tests/                    # unit tests (HTTP mocked)
python3 test_regression.py                 # end-to-end parsing/pipeline checks (no AWS)
python3 scripts/validate_local_dataset.py  # Atwater pass/fail over the catalog
cfn-lint template.yaml                      # SAM template lint
```

CI (GitHub Actions, `.github/workflows/ci.yml`) runs pytest + cfn-lint on every push/PR.

---

## 💻 Run locally (no AWS)

The local server serves the frontend and API on your computer. It reads a patient
report from `samples/<kit-id>.json`, stores plans and custom recipes under the
gitignored `local_data/` folder, and uses Mistral for meal composition. It does
not call AWS or Bedrock.

**Privacy:** meal composition sends report details—including IBS subtype,
age/BMI, allergies, approved foods, and related profile information—to the
external Mistral API. Use real patient reports only if you are authorized to
send that information to Mistral; otherwise, do not use this online-model mode.

1. Put your Mistral API key in a root `.env` file:

   ```text
   MISTRAL_API_KEY=your-key
   ```

2. Put a patient report at `samples/IOM_KIT001.json`. Patient reports may contain
   sensitive health data; keep this file local and do not commit or share it.
3. Start the server:

   ```bash
   source .venv/bin/activate
   python local_server.py
   ```

4. Open <http://127.0.0.1:8000> and enter `IOM_KIT001`.

If Mistral is unavailable, the generator uses its deterministic fallback plan.
Press Ctrl+C to stop the local server.

---

## 🚀 Deploy

```bash
sam build
sam deploy --guided \
  --parameter-overrides MistralApiKey=<optional> UsdaApiKey=<your-usda-key>
```

Then set `API_URL` and `API_KEY` in `frontend/app.js` (retrieve the key value with
`aws apigateway get-api-key --api-key <ApiKeyId> --include-value`) and upload the frontend.

---

## ⚠️ Known limitations / next steps

- **API key is not per-user auth.** It gates and throttles access but does not identify
  users. **Next step:** Amazon Cognito + JWT authorizer for real per-user authentication.
- **Persistence alarms are noted, not wired.** DynamoDB write failures are logged at ERROR
  and surfaced as `result.persisted = false`; a CloudWatch metric-filter alarm on that log
  line is left as a follow-up.
- **Nutrition coverage depends on external APIs.** Foods absent from the local catalog rely
  on USDA/Open Food Facts; when those miss, ingredients are honestly reported as unmatched
  rather than guessed.
- **Only total calories are fit to target.** The engine fits total calories to target (±5%) and validates every macro against real data, but does not yet constrain secondary macro targets — e.g. fiber can run well above target, which matters for conditions like IBS-Diarrhoea. **Next step:** multi-macro-constrained fitting.
- **Single day, single region.** One-day plans; on-demand Bedrock model in the deploy region.
- This is a demo/educational project — **no medical, HIPAA, or clinical-compliance claims.**
