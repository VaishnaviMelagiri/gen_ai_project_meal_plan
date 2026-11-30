#!/usr/bin/env python3
"""Run NutriGenie locally with local patient files and the Mistral API."""

import json
import os
import re
import sys
import threading
import uuid
from datetime import datetime, timezone
from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import unquote, urlsplit


ROOT = Path(__file__).resolve().parent
FRONTEND_DIR = ROOT / "frontend"
LOCAL_DATA_DIR = ROOT / "local_data"
PATIENT_DIR = Path(os.environ.get("LOCAL_PATIENT_DIR", ROOT / "samples")).resolve()
KIT_ID_PATTERN = re.compile(r"^[A-Za-z0-9_-]+$")
jobs = {}
jobs_lock = threading.Lock()


def load_local_env():
    env_file = ROOT / ".env"
    if not env_file.is_file():
        return
    for line in env_file.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, value = line.split("=", 1)
        if key.strip() == "MISTRAL_API_KEY":
            os.environ.setdefault(key.strip(), value.strip().strip("\"'"))


load_local_env()
if not os.environ.get("MISTRAL_API_KEY"):
    raise SystemExit("Set MISTRAL_API_KEY in .env or your environment before starting local_server.py.")

os.environ["LOCAL_MODE"] = "1"
os.environ.setdefault("AWS_DEFAULT_REGION", "us-east-1")
os.environ["LOCAL_PATIENT_DIR"] = str(PATIENT_DIR)
sys.path.insert(0, str(ROOT / "backend" / "lambdas" / "generate_meal"))
import lambda_function as generator  # noqa: E402


def read_json(path, default):
    try:
        with path.open(encoding="utf-8") as file:
            return json.load(file)
    except FileNotFoundError:
        return default


def write_json(path, value):
    path.parent.mkdir(parents=True, exist_ok=True)
    temp_path = path.with_suffix(path.suffix + ".tmp")
    with temp_path.open("w", encoding="utf-8") as file:
        json.dump(value, file, ensure_ascii=False, indent=2)
    temp_path.replace(path)


def valid_kit_id(kit_id):
    return bool(KIT_ID_PATTERN.fullmatch(kit_id))


def run_job(job_id, kit_id):
    try:
        result = generator.run_generation(kit_id)
        result["persisted"] = False
        plan = {
            "kit_id": kit_id,
            "created_at": result["generated_at"],
            "generated_at": result["generated_at"],
            "diet_type": result["patient_summary"].get("diet_type", ""),
            "calorie_target": result["calorie_target"],
            "macro_targets": result["macro_targets"],
            "patient_summary": result["patient_summary"],
            "meal_plan": result["meal_plan"],
        }
        history_file = LOCAL_DATA_DIR / "history" / f"{kit_id}.json"
        with jobs_lock:
            history = read_json(history_file, [])
            history.insert(0, plan)
            write_json(history_file, history[:5])
            result["persisted"] = True
            jobs[job_id] = {"status": "done", "result": result}
    except Exception as error:
        with jobs_lock:
            jobs[job_id] = {"status": "error", "error": str(error)}


class LocalHandler(SimpleHTTPRequestHandler):
    def __init__(self, *args, **kwargs):
        super().__init__(*args, directory=str(FRONTEND_DIR), **kwargs)

    def send_json(self, status, value):
        body = json.dumps(value, ensure_ascii=False).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        path = unquote(urlsplit(self.path).path)
        parts = path.strip("/").split("/")

        if len(parts) == 2 and parts[0] == "patient":
            kit_id = parts[1]
            if not valid_kit_id(kit_id):
                return self.send_json(400, {"error": "Invalid kit_id"})
            profile = generator._load_patient_data(kit_id)
            if profile is None:
                return self.send_json(404, {"error": f"No local patient report found for {kit_id}"})
            return self.send_json(200, profile)

        if len(parts) == 2 and parts[0] == "meal":
            with jobs_lock:
                job = jobs.get(parts[1])
            if job is None:
                return self.send_json(404, {"error": "Job not found"})
            return self.send_json(200, {"job_id": parts[1], **job})

        if len(parts) == 2 and parts[0] == "history":
            kit_id = parts[1]
            if not valid_kit_id(kit_id):
                return self.send_json(400, {"error": "Invalid kit_id"})
            plans = read_json(LOCAL_DATA_DIR / "history" / f"{kit_id}.json", [])
            return self.send_json(200, {"kit_id": kit_id, "plans": plans})

        return super().do_GET()

    def do_POST(self):
        path = unquote(urlsplit(self.path).path)
        try:
            content_length = int(self.headers.get("Content-Length", "0"))
            if content_length <= 0 or content_length > 1_000_000:
                return self.send_json(400, {"error": "Request body must be between 1 byte and 1 MB"})
            body = json.loads(self.rfile.read(content_length))
            if not isinstance(body, dict):
                return self.send_json(400, {"error": "Request body must be a JSON object"})
        except (ValueError, json.JSONDecodeError):
            return self.send_json(400, {"error": "Invalid JSON request body"})

        if path == "/meal":
            kit_id = str(body.get("kit_id") or "").strip()
            if not valid_kit_id(kit_id):
                return self.send_json(400, {"error": "A valid kit_id is required"})
            if generator._load_patient_data(kit_id) is None:
                return self.send_json(404, {"error": f"No local patient report found for {kit_id}"})
            job_id = str(uuid.uuid4())
            with jobs_lock:
                jobs[job_id] = {"status": "pending"}
            threading.Thread(target=run_job, args=(job_id, kit_id), daemon=True).start()
            return self.send_json(202, {"job_id": job_id, "status": "pending"})

        if path == "/recipe":
            name = str(body.get("name") or "").strip()
            if not name:
                return self.send_json(400, {"error": "Recipe name is required"})
            recipe_id = "RECIPE#" + str(uuid.uuid4())
            recipe = {
                **body,
                "recipe_id": recipe_id,
                "created_at": datetime.now(timezone.utc).isoformat(),
            }
            recipe_file = LOCAL_DATA_DIR / "recipes.json"
            with jobs_lock:
                recipes = read_json(recipe_file, [])
                recipes.insert(0, recipe)
                write_json(recipe_file, recipes)
            return self.send_json(200, {
                "message": "Recipe saved locally",
                "recipe_id": recipe_id,
                "data": recipe,
            })

        return self.send_json(404, {"error": "Route not found"})


if __name__ == "__main__":
    server = ThreadingHTTPServer(("127.0.0.1", 8000), LocalHandler)
    print("NutriGenie local server: http://127.0.0.1:8000")
    print(f"Local patient reports: {PATIENT_DIR}")
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print("\nStopping NutriGenie.")
    finally:
        server.server_close()
