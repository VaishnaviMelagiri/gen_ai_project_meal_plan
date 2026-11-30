"""
Tests for the nutrition lookup interface (backend/.../nutrition_source.py).

HTTP is mocked throughout — no test touches the network.
"""

import json

import pytest

import nutrition_source as ns


# ── Fixtures ────────────────────────────────────────────────────────────────

@pytest.fixture
def local_catalog(tmp_path, monkeypatch):
    """Point the module at a tiny, controlled local catalog and reset caches."""
    dataset = [
        {
            "food_id": "T001",
            "name_en": "Test Rice",
            "common_dishes": ["Plain Rice"],
            "per_100g": {
                "calories": 356.4,
                "protein_g": 7.9,
                "carbs_g": 78.2,
                "fat_g": 0.6,
                "fiber_g": 2.8,
            },
        },
    ]
    path = tmp_path / "dataset.json"
    path.write_text(json.dumps(dataset), encoding="utf-8")
    monkeypatch.setattr(ns, "_DATA_PATH", str(path))
    ns._clear_caches()
    yield
    ns._clear_caches()


@pytest.fixture
def resolver_catalog(tmp_path, monkeypatch):
    """A small multi-food catalog for exercising resolve()/compute_meal_nutrition."""
    dataset = [
        {"food_id": "B001", "name_en": "Bengal gram, dal (Cicer arietinum)",
         "common_dishes": [], "per_100g": {"calories": 329, "protein_g": 21.5,
         "carbs_g": 46.7, "fat_g": 5.3, "fiber_g": 15.1}},
        {"food_id": "B002", "name_en": "Black gram, dal (Phaseolus mungo)",
         "common_dishes": [], "per_100g": {"calories": 324, "protein_g": 23.0,
         "carbs_g": 51.0, "fat_g": 1.7, "fiber_g": 11.9}},
        {"food_id": "B003", "name_en": "Green gram, dal (Vigna radiata)",
         "common_dishes": [], "per_100g": {"calories": 325, "protein_g": 23.9,
         "carbs_g": 52.6, "fat_g": 1.4, "fiber_g": 9.4}},
        {"food_id": "C001", "name_en": "Rice, raw, milled (Oryza sativa )",
         "common_dishes": [], "per_100g": {"calories": 356, "protein_g": 8.0,
         "carbs_g": 78.0, "fat_g": 0.6, "fiber_g": 2.8}},
        {"food_id": "D001", "name_en": "Spinach (Spinacia oleracea)",
         "common_dishes": [], "per_100g": {"calories": 24, "protein_g": 2.0,
         "carbs_g": 2.0, "fat_g": 0.6, "fiber_g": 2.4}},
    ]
    path = tmp_path / "dataset.json"
    path.write_text(json.dumps(dataset), encoding="utf-8")
    monkeypatch.setattr(ns, "_DATA_PATH", str(path))
    ns._clear_caches()
    # No network: every food here is local; a call to urlopen is a bug.
    monkeypatch.setattr(ns.urllib.request, "urlopen",
                        lambda *a, **k: (_ for _ in ()).throw(
                            AssertionError("network must not be touched")))
    yield
    ns._clear_caches()


@pytest.fixture
def oil_catalog(tmp_path, monkeypatch):
    """Catalog with a coconut FLESH entry (and mustard seeds) but no oils, to
    exercise the subset-match guard. USDA is enabled via env; the per-test mock
    supplies the oil results."""
    dataset = [
        {"food_id": "CN1", "name_en": "Coconut (Cocos nucifera)", "common_dishes": [],
         "per_100g": {"calories": 624, "protein_g": 6.9, "carbs_g": 6.2,
                      "fat_g": 62.0, "fiber_g": 10.4}},
        {"food_id": "MS1", "name_en": "Mustard seeds (Brassica juncea)", "common_dishes": [],
         "per_100g": {"calories": 509, "protein_g": 19.5, "carbs_g": 16.8,
                      "fat_g": 37.0, "fiber_g": 14.1}},
    ]
    path = tmp_path / "dataset.json"
    path.write_text(json.dumps(dataset), encoding="utf-8")
    monkeypatch.setattr(ns, "_DATA_PATH", str(path))
    monkeypatch.setenv("USDA_API_KEY", "test-key")
    ns._clear_caches()
    yield
    ns._clear_caches()


def _fake_urlopen(payload: dict):
    """Return a urlopen replacement that yields `payload` as a JSON response."""
    class _Resp:
        def __enter__(self_inner):
            return self_inner

        def __exit__(self_inner, *exc):
            return False

        def read(self_inner):
            return json.dumps(payload).encode("utf-8")

    def _open(req, timeout=None):
        return _Resp()

    return _open


def _fake_urlopen_by_url(routes: dict, calls: list):
    """urlopen replacement that returns a payload chosen by substring-in-URL,
    recording each requested URL in `calls`."""
    def _open(req, timeout=None):
        url = req.full_url if hasattr(req, "full_url") else str(req)
        calls.append(url)
        payload = {}
        for needle, body in routes.items():
            if needle in url:
                payload = body
                break

        class _Resp:
            def __enter__(self_inner):
                return self_inner

            def __exit__(self_inner, *exc):
                return False

            def read(self_inner):
                return json.dumps(payload).encode("utf-8")

        return _Resp()

    return _open


# ── is_valid ──────────────────────────────────────────────────────────────────

def test_is_valid_rejects_almond_low_fat():
    """IFCT-style almond with fat=2.2 is impossible for 609 kcal — must reject."""
    almond = {
        "calories": 609.2,
        "protein_g": 18.4,
        "carbs_g": 3.0,
        "fat_g": 2.2,
        "fiber_g": 13.1,
    }
    assert ns.is_valid(almond) is False


def test_is_valid_accepts_plausible_record():
    rice = {"calories": 356.4, "protein_g": 7.9, "carbs_g": 78.2, "fat_g": 0.6, "fiber_g": 2.8}
    assert ns.is_valid(rice) is True


def test_is_valid_rejects_negative_and_missing_macros():
    assert ns.is_valid({"calories": 100, "protein_g": -1, "carbs_g": 20, "fat_g": 1}) is False
    assert ns.is_valid({"calories": 100, "protein_g": 5, "carbs_g": 20}) is False  # no fat


# ── local catalog hit ──────────────────────────────────────────────────────────

def test_local_hit(local_catalog, monkeypatch):
    """A name present in the local catalog resolves without any HTTP call."""
    def _boom(*args, **kwargs):
        raise AssertionError("network must not be touched on a local hit")

    monkeypatch.setattr(ns.urllib.request, "urlopen", _boom)

    result = ns.get_nutrition("Test Rice")
    assert result is not None
    assert result["source"] == "local"
    assert result["calories"] == pytest.approx(356.4)
    assert result["protein_g"] == pytest.approx(7.9)


def test_local_hit_real_dataset(monkeypatch):
    """A known Indian food (Ragi) resolves from the real bundled catalog.

    Uses the module's default _DATA_PATH (the shipped 1222-row dataset), not a
    synthetic fixture, and asserts no network is needed for a local hit.
    """
    monkeypatch.delenv("USDA_API_KEY", raising=False)

    def _boom(*args, **kwargs):
        raise AssertionError("network must not be touched on a local hit")

    monkeypatch.setattr(ns.urllib.request, "urlopen", _boom)
    ns._clear_caches()

    result = ns.get_nutrition("Ragi")
    assert result is not None
    assert result["source"] == "local"
    # Ragi (finger millet) is ~320 kcal/100g — sanity-bound the real value.
    assert 250 < result["calories"] < 400
    assert result["protein_g"] > 0
    ns._clear_caches()


# ── total miss ─────────────────────────────────────────────────────────────────

def test_clean_none_on_total_miss(local_catalog, monkeypatch):
    """Not in local, USDA + Open Food Facts return nothing -> clean None."""
    monkeypatch.setenv("USDA_API_KEY", "test-key")
    # Both APIs reply with empty result sets.
    monkeypatch.setattr(ns.urllib.request, "urlopen",
                        _fake_urlopen({"foods": [], "products": []}))

    assert ns.get_nutrition("Nonexistent Zzq Food") is None


def _usda_food(desc, energy=None, protein=0, carbs=0, fat=0, fiber=0):
    nutrients = [
        {"nutrientId": 1003, "value": protein},
        {"nutrientId": 1005, "value": carbs},
        {"nutrientId": 1004, "value": fat},
        {"nutrientId": 1079, "value": fiber},
    ]
    if energy is not None:  # omit to simulate a hit that lacks the energy nutrient
        nutrients.append({"nutrientId": 1008, "value": energy})
    return {"description": desc, "foodNutrients": nutrients}


def test_usda_skips_result_missing_energy(local_catalog, monkeypatch):
    """A curated hit with no energy nutrient (would be all-zero) is skipped for
    the next valid hit, instead of returning a bogus 0-kcal record."""
    calls = []
    routes = {"Foundation": {"foods": [
        _usda_food("Oil, sunflower (no energy field)", energy=None, fat=100),
        _usda_food("Oil, sunflower", energy=884, fat=100),
    ]}}
    monkeypatch.setattr(ns.urllib.request, "urlopen",
                        _fake_urlopen_by_url(routes, calls))

    result = ns.get_nutrition("sunflower oil")
    assert result is not None
    assert result["source"] == "usda"
    assert result["name"] == "Oil, sunflower"
    assert result["calories"] == pytest.approx(884)
    # Curated search answered; Branded fallback not needed.
    assert not any("Branded" in u for u in calls)


def test_usda_prefers_curated_then_falls_back_to_branded(local_catalog, monkeypatch):
    """Curated (Foundation/SR Legacy) is queried first; Branded only if empty."""
    calls = []
    routes = {
        "Foundation": {"foods": []},  # curated miss
        "Branded": {"foods": [_usda_food("MUSTARD OIL (brand)", energy=884, fat=100)]},
    }
    monkeypatch.setattr(ns.urllib.request, "urlopen",
                        _fake_urlopen_by_url(routes, calls))

    result = ns.get_nutrition("mustard oil")
    assert result is not None and result["source"] == "usda"
    assert result["calories"] == pytest.approx(884)
    assert len(calls) == 2
    assert "Foundation" in calls[0] and "Branded" in calls[1]


def test_network_errors_never_raise(local_catalog, monkeypatch):
    """A raising urlopen is swallowed; result is a clean None."""
    monkeypatch.setenv("USDA_API_KEY", "test-key")

    def _raise(*args, **kwargs):
        raise OSError("connection reset")

    monkeypatch.setattr(ns.urllib.request, "urlopen", _raise)
    assert ns.get_nutrition("Nonexistent Zzq Food") is None


# ── resolver / deterministic engine ─────────────────────────────────────────────

def test_resolve_gram_single_canonical(resolver_catalog):
    """'gram' resolves to exactly ONE canonical food, not a substring pile-up
    across every '* gram' entry."""
    result = ns.resolve("gram")
    assert result is not None
    canonical, per_100g = result           # a single 2-tuple, never a list of hits
    assert isinstance(canonical, str)
    assert "gram" in canonical.lower()
    assert isinstance(per_100g, dict) and per_100g["calories"] > 0
    # Deterministic: first '* gram' in catalog order wins.
    assert canonical == "Bengal gram"


def test_compute_meal_nutrition_sums_matched_and_lists_unmatched(resolver_catalog):
    """Totals = sum of matched ingredients only; an unresolved ingredient is
    reported in `unmatched` and never given fabricated numbers."""
    meal = [
        {"name": "rice", "quantity_g": 200},
        {"name": "spinach", "quantity_g": 100},
        {"name": "dragonfruit sparkle", "quantity_g": 50},  # not a real food
    ]
    result = ns.compute_meal_nutrition(meal)

    # The nonsense ingredient is unmatched, excluded from ingredients + totals.
    assert result["unmatched"] == ["dragonfruit sparkle"]
    names = [i["name"] for i in result["ingredients"]]
    assert names == ["rice", "spinach"]

    # rice 356 kcal * 2 + spinach 24 kcal * 1 = 736; macros likewise.
    totals = result["totals"]
    assert totals["calories"] == pytest.approx(736.0, abs=0.2)
    assert totals["protein_g"] == pytest.approx(8.0 * 2 + 2.0, abs=0.2)
    assert totals["carbs_g"] == pytest.approx(78.0 * 2 + 2.0, abs=0.2)
    assert totals["fat_g"] == pytest.approx(0.6 * 2 + 0.6, abs=0.2)
    assert totals["fiber_g"] == pytest.approx(2.8 * 2 + 2.4, abs=0.2)

    # per-serving scaling attached, no macro from the nonsense item leaked in.
    rice = result["ingredients"][0]
    assert rice["per_serving"]["calories"] == pytest.approx(712.0, abs=0.2)
    assert rice["source"] == "local"


# ── subset-match guard (coconut oil must not become coconut flesh) ───────────────

def test_coconut_oil_is_oil_not_flesh(oil_catalog, monkeypatch):
    """'coconut oil' must resolve to the ~890 kcal oil (via USDA), never the
    catalog flesh entry (~624 kcal). Plain 'coconut' still maps to the flesh."""
    routes = {"coconut": {"foods": [_usda_food("Oil, coconut", energy=892,
                                               protein=0, carbs=0, fat=99.9, fiber=0)]}}
    monkeypatch.setattr(ns.urllib.request, "urlopen",
                        _fake_urlopen_by_url(routes, []))

    oil = ns.resolve("coconut oil")
    assert oil is not None
    _canon, per = oil
    assert per["calories"] > 800          # USDA oil, not the 624 kcal flesh
    assert per["calories"] != pytest.approx(624, abs=50)
    assert per["fat_g"] > 90

    # Plain coconut is a local hit (the flesh) — the guard only rejects the
    # subset match when the query carries the "oil" specializer.
    flesh = ns.resolve("coconut")
    assert flesh is not None and flesh[0] == "Coconut"
    assert flesh[1]["calories"] == pytest.approx(624, abs=1)


def test_mustard_oil_resolves_to_oil_not_none(oil_catalog, monkeypatch):
    """'mustard oil' has no >=90 local match (mustard seeds score low) and must
    fall through to a USDA oil rather than returning None."""
    routes = {"mustard": {"foods": [_usda_food("Oil, mustard", energy=884,
                                               protein=0, carbs=0, fat=100, fiber=0)]}}
    monkeypatch.setattr(ns.urllib.request, "urlopen",
                        _fake_urlopen_by_url(routes, []))

    result = ns.resolve("mustard oil")
    assert result is not None
    assert result[1]["calories"] > 800


# ── hand-aliased common foods absent from the IFCT catalog ───────────────────────

def test_aliased_common_foods_resolve(oil_catalog, monkeypatch):
    """oats/blueberries are absent from the local catalog but resolve via their
    hand-alias -> curated USDA term (not unmatched). HTTP mocked."""
    routes = {
        "oats": {"foods": [_usda_food("Cereals, QUAKER, Quick Oats, Dry",
                                      energy=371, protein=13.1, carbs=67.7, fat=6.5, fiber=10.1)]},
        "blueberr": {"foods": [_usda_food("Blueberries, raw",
                                          energy=57, protein=0.7, carbs=14.5, fat=0.3, fiber=2.4)]},
    }
    monkeypatch.setattr(ns.urllib.request, "urlopen", _fake_urlopen_by_url(routes, []))

    oats = ns.resolve("oats")
    assert oats is not None                       # not unmatched
    assert oats[1]["calories"] == pytest.approx(371, abs=1)

    blue = ns.resolve("blueberries")
    assert blue is not None                       # not unmatched
    assert blue[1]["calories"] == pytest.approx(57, abs=1)
