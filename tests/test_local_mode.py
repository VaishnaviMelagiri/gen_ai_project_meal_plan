import json

import lambda_function as generator


def test_local_mode_loads_report_from_configured_directory(monkeypatch, tmp_path):
    report = {
        "metadata": {"Name": "Demo Patient", "Which best describes your usual diet": "Veg"},
        "food_list": [{"Food Item": "Rice", "Food Group": "Grains & Pulses", "final_call": "take"}],
    }
    (tmp_path / "DEMO.json").write_text(json.dumps(report), encoding="utf-8")
    monkeypatch.setattr(generator, "LOCAL_MODE", True)
    monkeypatch.setattr(generator, "LOCAL_PATIENT_DIR", str(tmp_path))

    patient = generator._load_patient_data("DEMO")

    assert patient["name"] == "Demo Patient"
    assert patient["yes_by_group"] == {"Grains & Pulses": ["Rice"]}


def test_local_mode_does_not_fall_back_to_bedrock(monkeypatch):
    class ForbiddenBedrock:
        def converse(self, **_kwargs):
            raise AssertionError("Bedrock must not be called in local mode")

    monkeypatch.setattr(generator, "LOCAL_MODE", True)
    monkeypatch.delenv("MISTRAL_API_KEY", raising=False)
    monkeypatch.setattr(generator, "bedrock", ForbiddenBedrock())

    assert generator._compose_structure("prompt", {}) is None
