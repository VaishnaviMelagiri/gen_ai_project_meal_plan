"""
Phase 3 tests for lambda_function: the LLM composes structure only, code computes
every number, deterministic target-fit lands within 5%, structured output +
temperature 0, and no manual JSON-repair path remains.
"""

import sys
import json
import unittest.mock as mock

import pytest

# lambda_function creates boto3 clients at import time — mock boto3 first.
sys.modules.setdefault("boto3", mock.MagicMock())

import lambda_function as lf   # noqa: E402 (conftest puts generate_meal on sys.path)
import nutrition_source as ns  # noqa: E402


def _minimal_patient():
    return {
        "diet_type": "Veg", "bmi": 22, "gender": "female", "age": 30,
        "weight_kg": 60, "height_cm": 165, "product_type": "GutHeal",
        "avoid_list": [], "bacteria_to_increase": [], "ibs_info": {"subtype": "IBS"},
        "yes_by_group": {"Grains & Pulses": ["rice"]}, "yes_foods": ["rice"],
        "metadata_activity": "",
    }


def _ingredients_only_plan():
    """A composed plan with NO nutrition numbers (and deliberately bogus meal
    'total_calories' the code must ignore)."""
    return {"day_1": {m: {
        "name": f"{m} bowl",
        "ingredients": [{"name": "rice", "quantity_g": 20}],
        "accompaniments": [],
        "prep_time_min": 10,
        "benefits": "test",
        "total_calories": 9999,   # bogus — must never reach the response
        "calories": 9999,
    } for m in lf.MEALS}}


@pytest.fixture
def no_network(monkeypatch):
    monkeypatch.delenv("USDA_API_KEY", raising=False)
    monkeypatch.setattr(ns.urllib.request, "urlopen",
                        lambda *a, **k: (_ for _ in ()).throw(
                            AssertionError("network must not be touched")))
    ns._clear_caches()
    yield
    ns._clear_caches()


def test_totals_are_code_computed_and_within_5pct(no_network, monkeypatch):
    """Composer returns ingredients-only JSON; every meal total is code-computed
    (not the bogus 9999), and the day lands within +/-5% of target."""
    monkeypatch.setattr(lf, "_compose_structure",
                        lambda prompt, schema: _ingredients_only_plan())

    patient = _minimal_patient()
    approved = {"by_group": {"Grains & Pulses": ["rice"]}}
    calorie_target = 1800

    plan = lf._generate_meal_plan(patient, approved)
    plan = lf._enrich_with_nutrition(plan)
    plan, delta = lf._fit_day_to_target(plan, calorie_target)

    day = plan["day_1"]
    for meal_type in lf.MEALS:
        meal = day[meal_type]
        assert meal["nutrition_source"] == "computed"
        assert meal["total_calories"] != 9999      # LLM number ignored
        assert meal["total_calories"] > 0          # code computed a real value

    total = day["daily_totals"]["calories"]
    assert abs(total - calorie_target) / calorie_target <= 0.05
    assert abs(delta) <= 5.0
    assert day["target_delta_pct"] == delta


def test_fit_day_to_target_pulls_out_of_range_day_within_5pct(no_network, monkeypatch):
    """A day whose total is far below target is scaled by one deterministic pass
    to land within +/-5% (explicit guardrail for _fit_day_to_target)."""
    tiny = {"day_1": {m: {"name": m, "ingredients": [{"name": "rice", "quantity_g": 10}],
                          "benefits": ""} for m in lf.MEALS}}
    monkeypatch.setattr(lf, "_compose_structure", lambda p, s: json.loads(json.dumps(tiny)))

    plan = lf._generate_meal_plan(_minimal_patient(), {"by_group": {"Grains & Pulses": ["rice"]}})
    plan = lf._enrich_with_nutrition(plan)

    target = 1800
    before = plan["day_1"]["daily_totals"]["calories"]
    assert abs(before - target) / target > 0.05      # starts well out of range

    plan, delta = lf._fit_day_to_target(plan, target)
    after = plan["day_1"]["daily_totals"]["calories"]
    assert abs(after - target) / target <= 0.05       # pulled within +/-5%
    assert abs(delta) <= 5.0
    assert plan["day_1"]["target_delta_pct"] == delta


def test_invalid_composer_output_falls_back(no_network, monkeypatch):
    """If the composer never returns valid structure, we retry up to 3 times
    total then use the deterministic fallback plan — no JSON 'repair'."""
    calls = {"n": 0}

    def _bad(prompt, schema):
        calls["n"] += 1
        return {"garbage": True}   # fails schema validation (and coercion can't fix)

    monkeypatch.setattr(lf, "_compose_structure", _bad)
    plan = lf._generate_meal_plan(_minimal_patient(), {"by_group": {"Grains & Pulses": ["rice"]}})

    assert calls["n"] == 3                     # 3 attempts total, then fallback
    assert "day_1" in plan and "note" in plan["day_1"]  # deterministic fallback


def test_no_json_repair_path_remains():
    """The manual brace/bracket repair code (and old _call_bedrock) are gone."""
    src = open(lf.__file__, encoding="utf-8").read()
    assert "open_braces" not in src
    assert "JSON repaired" not in src
    assert "repaired" not in src
    assert not hasattr(lf, "_call_bedrock")


def test_bedrock_composer_uses_temperature_zero_and_tooluse(monkeypatch):
    """The Bedrock composer path passes temperature 0 and uses structured tool
    output (Converse toolConfig), not free-text."""
    monkeypatch.delenv("MISTRAL_API_KEY", raising=False)
    captured = {}

    def fake_converse(**kwargs):
        captured.update(kwargs)
        return {"output": {"message": {"content": [
            {"toolUse": {"input": {"day_1": {}}}}]}}}

    monkeypatch.setattr(lf.bedrock, "converse", fake_converse)

    result = lf._compose_structure("prompt", lf.MEAL_PLAN_SCHEMA)
    assert result == {"day_1": {}}
    assert captured["inferenceConfig"]["temperature"] == 0
    assert "toolConfig" in captured
    assert captured["toolConfig"]["toolChoice"]["tool"]["name"] == "emit_meal_plan"


# ── composer schema-reliability hardening ────────────────────────────────────

def _mistral_urlopen(content_str):
    """Fake urlopen returning a Mistral chat-completion whose message content is
    `content_str` (may contain prose/markdown around the JSON)."""
    body = json.dumps({"choices": [{"message": {"content": content_str}}]}).encode()
    class _R:
        def __enter__(self): return self
        def __exit__(self, *a): return False
        def read(self): return body
    return lambda req, timeout=None: _R()


def _valid_body():
    return {"day_1": {m: {"name": m.title(),
                          "ingredients": [{"name": "Rice", "quantity_g": 50}]}
                      for m in lf.MEALS}}


def test_composer_parses_prose_wrapped_json(monkeypatch):
    """A Mistral response with prose + ```json fences around the object is parsed
    (safe coercion) instead of being rejected."""
    import urllib.request as urlreq
    monkeypatch.setenv("MISTRAL_API_KEY", "test-key")
    content = "Sure! Here is the plan:\n```json\n" + json.dumps(_valid_body()) + "\n```\nEnjoy."
    monkeypatch.setattr(urlreq, "urlopen", _mistral_urlopen(content))

    obj = lf._coerce_meal_plan(lf._compose_structure("prompt", lf.MEAL_PLAN_SCHEMA))
    assert obj is not None
    assert lf._validate_meal_plan(obj) is True


def test_coerce_day1_list_to_dict_validates():
    """The observed failure mode: day_1 as a 5-item list -> keyed object."""
    meals = [{"name": m, "ingredients": [{"name": "Rice", "quantity_g": 50}]} for m in lf.MEALS]
    obj = lf._coerce_meal_plan({"day_1": meals})
    assert isinstance(obj["day_1"], dict)
    assert set(obj["day_1"].keys()) == set(lf.MEALS)
    assert lf._validate_meal_plan(obj) is True


def test_coerce_qty_synonym():
    obj = {"day_1": {m: {"name": m, "ingredients": [{"name": "Rice", "qty": 50}]} for m in lf.MEALS}}
    obj = lf._coerce_meal_plan(obj)
    assert lf._validate_meal_plan(obj) is True
    assert obj["day_1"]["lunch"]["ingredients"][0]["quantity_g"] == 50


def test_coerce_does_not_fabricate():
    """Coercion must not invent values: a wrong meal count is not positionally
    mapped, and an ingredient with no name/quantity (and no synonym) stays invalid."""
    four = [{"name": m, "ingredients": [{"name": "Rice", "quantity_g": 50}]} for m in lf.MEALS[:4]]
    assert lf._validate_meal_plan(lf._coerce_meal_plan({"day_1": four})) is False
    obj = {"day_1": {m: {"name": m, "ingredients": [{"color": "red"}]} for m in lf.MEALS}}
    assert lf._validate_meal_plan(lf._coerce_meal_plan(obj)) is False
