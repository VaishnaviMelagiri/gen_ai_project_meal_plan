# CLEANUP.md — align repo to deployed reality

Branch: `cleanup/align-to-deployed`. Goal: make the repo honestly match what
`template.yaml` actually deploys, with no new features and no behavior change to
the deployed endpoints. Every deletion was evidence-backed (grep) and is
reversible (each is an isolated commit).

## Ground truth (from `template.yaml`)

Deployed functions and their triggers:

| Function | Endpoint |
| :--- | :--- |
| `load_patient` | `GET /patient/{kit_id}` |
| `generate_meal` | `POST /meal` (core: 1-day plan) |
| `save_recipe` | `POST /recipe` |
| `history` | `GET /history/{kit_id}` |
| `upload_report` | deployed, **no API event** (uses PyPdfLayer) |

The kept lambdas import only stdlib + boto3 (+ pypdf in `upload_report`). None
import `backend/utils`, `numpy`, or any removed lambda.

## Removed (with reason)

| Removed | Why (grep evidence) |
| :--- | :--- |
| `backend/lambdas/generate_embeddings/` | Not in template; imported only by `get_alternatives` + `generate_meal_plan` (both removed). |
| `backend/lambdas/get_alternatives/` | Not in template; referenced only in docs; had an import bug. |
| `backend/lambdas/swap_meal/` | Not in template; referenced only in README (no swap feature wanted). |
| `backend/lambdas/generate_meal_plan/` | Not in template; a parallel 7-day Claude-Haiku generator. The `_generate_meal_plan` symbol used by tests is a **local function in `generate_meal`**, not this dir. |
| `backend/lambdas/get_plan/` | Not in template; zero references outside its own dir. |
| `backend/lambdas/get_profile/` | Not in template; zero references outside its own dir. |
| `backend/lambdas/extract_report/` | Not in template; referenced only in docs. **[judgment call]** additional orphan beyond the requested list. |
| `backend/layers/numpy/` | Not in template; `numpy` imported only by the removed lambdas. |
| `backend/utils/` (all files) | `nutrition_validator` imported only by removed lambdas; `prompt_templates`/`config` had zero references from kept code. |
| `test_output.txt` | Committed program output (a captured stack trace). |
| `parse_test.py` | Scratch REPL; zero references. |
| `iom_data.json` | Redundant, incomplete sample (no `food_list`); superseded by `samples/IOM_KIT001.json`. |
| `SYSTEM_ARCHITECTURE.md`, `CODEBASE_FLOW.md`, `HANDOVER.md`, `README_TESTING.md` | Described an undeployed system (RAG, 7-day, swap-meal, HIPAA, removed functions). Consolidated into README + ARCHITECTURE. |

## Relocated / added

| Change | Reason |
| :--- | :--- |
| `expand_ifct_dataset.py` → `scripts/` | Real, documented IFCT data-prep. |
| `index.csv` → `scripts/` | Raw IFCT source for the data-prep script. |
| `samples/IOM_KIT001.json` (new) | The **working** demo fixture (113-item `food_list`), copied from the untracked `patients/IOM_KIT001.json` with the one stray identifier (phone) scrubbed. |
| `samples/README.md` (new) | How to upload the fixture and run the demo. |

## Kept deliberately

- **`upload_report` + `backend/layers/pypdf/`** — **[judgment call]** In `template.yaml`
  (part of the deployed stack) though it has no API event and no frontend caller. Default
  per the task is to keep; documented in README as "defined but not wired to an endpoint."
  Kept as-is; not removed. (If it is ever confirmed out of scope, remove the function, the
  `PyPdfLayer` resource, and the layer dir in one separate commit.)
- `backend/data/indian_nutrition_dataset.json`, `scripts/seed_nutrition.py` — the real
  nutrition dataset and its S3 seeder, used by `generate_meal`.
- `test_local.py`, `test_regression.py` — they import `generate_meal` (kept); left intact.

## Config / frontend / docs changes (no endpoint behavior change)

- `template.yaml`: `MISTRAL_API_KEY` is now a `NoEcho` CloudFormation `Parameter`
  (`MistralApiKey`, default empty) wired via `!Ref`, instead of an empty literal. No key
  committed. `generate_meal` already prefers Mistral when the key is set and falls back to
  Nova Micro — logic unchanged.
- `generate_meal` docstring: corrected stale "RAG-based / Titan Text Express / 7-day" to
  the real 1-day Mistral-primary / Nova-Micro-fallback flow. Docstring only.
- `frontend/app.js`: `API_URL` → `REPLACE_WITH_YOUR_API_URL` placeholder; removed the dead
  `POST /save_plan` call (no such endpoint). localStorage remains the sole edit persistence.
- `.gitignore`: dropped stale entries (numpy layer, bare `index.csv`, `iom_data.json`),
  de-duplicated, added explicit secret ignores.
- README + ARCHITECTURE: rewritten to describe the 4 endpoints, the 1-day flow, the
  Mifflin–St Jeor calc, IFCT/USDA enrichment + fallback, DynamoDB persistence, and
  JSON-repair + rule-based fallback. All RAG/embeddings/FAISS/vector, HIPAA, 7-day,
  swap-meal, "thousands of users", and "Claude 3 Haiku" claims removed.
- `scripts/deploy.sh`, `scripts/seed_nutrition.py`: removed the numpy-layer build step and
  the embeddings-indexer hint; fixed the sample path and API_URL sed.

## Verification results

- **`python -m py_compile`** on every tracked `.py`: **PASS**.
- **Per-lambda import check** (boto3 mocked): `load_patient`, `generate_meal`,
  `save_recipe`, `upload_report` import cleanly with `lambda_handler` present. `history`
  imports only stdlib + `boto3` + `boto3.dynamodb.conditions` (no deleted module) — its
  isolated-mock "failure" was purely the MagicMock not providing the real
  `boto3.dynamodb` submodule.
- **`test_local.py`**: exit 0. **`test_regression.py`**: 86 ✅ PASS, 0 real ❌ FAIL, exit 0
  (the printed traceback is an intentional forced-Bedrock-failure exercising the fallback).
- **`sam validate`**: **not run — SAM CLI is not installed in this environment.** Manually
  verified every `CodeUri`/`ContentUri`/`Handler` path in `template.yaml` still exists.
- **Final grep sweep**: no remaining references to `embeddings`, `get_alternatives`,
  `swap_meal`, `generate_meal_plan/`, `get_plan`, `get_profile`, `extract_report`,
  `/save_plan`, `numpy`, `FAISS`, `Titan`, `Claude 3`, `HIPAA`, or `7-day` — except
  intentional *negations* in README/ARCHITECTURE ("there is **no** RAG… not
  HIPAA-compliant"). Internal code comments still use "iom_data" as the name of the patient
  JSON *format* (the parser is `_parse_iom_data`); this is not a deleted reference.

## Honest limits

A full end-to-end LLM run was **not** exercised here: it needs AWS S3/DynamoDB/Bedrock or
outbound network to Mistral, none of which are available in this environment (boto3 isn't
even installed). Validation was static + unit tests + manual template path checks. No
end-to-end pass is claimed.
