# Custom SAM build for the generate_meal worker. `sam build --use-container`
# mounts ONLY this CodeUri, so the IFCT catalog must live here (a build copy of
# backend/data/indian_nutrition_dataset.json, kept in sync by
# scripts/expand_ifct_dataset.py). It is bundled into the artifact so
# nutrition_source loads it at runtime via
# NUTRITION_DATASET_PATH=/var/task/data/indian_nutrition_dataset.json.
build-GenerateMealFunction:
	python -m pip install -r requirements.txt -t "$(ARTIFACTS_DIR)"
	cp *.py "$(ARTIFACTS_DIR)/"
	mkdir -p "$(ARTIFACTS_DIR)/data"
	cp data/indian_nutrition_dataset.json "$(ARTIFACTS_DIR)/data/"
	test -f "$(ARTIFACTS_DIR)/data/indian_nutrition_dataset.json"
