"""
Lambda: meal_api (API-facing, fast)

Fronts the async meal-plan flow so requests return well within the API Gateway
29s limit:

  POST /meal            -> create a Jobs record (status=pending), invoke the
                           generate_meal worker asynchronously, return 202 {job_id}
  GET  /meal/{job_id}   -> return the job's status and, when done, its result

Both routes require an API key (configured in template.yaml). The heavy pipeline
runs in the worker Lambda; this function only touches the Jobs table + Lambda invoke.
"""

import os
import json
import uuid
import logging
from datetime import datetime, timezone

import boto3

logger = logging.getLogger()
logger.setLevel(logging.INFO)

dynamodb = boto3.resource("dynamodb")
lambda_client = boto3.client("lambda")

JOBS_TABLE = os.environ.get("JOBS_TABLE", "NutriGenieJobs")
WORKER_FUNCTION_NAME = os.environ.get("WORKER_FUNCTION_NAME", "nutrigenie-generate-meal")


def lambda_handler(event, context):
    method = (event.get("httpMethod") or "").upper()
    try:
        if method == "POST":
            return _create_job(event)
        if method == "GET":
            return _get_job(event)
        return _response(405, {"error": f"method {method} not allowed"})
    except Exception as e:
        logger.error(f"meal_api error: {e}", exc_info=True)
        return _response(500, {"error": str(e)})


def _create_job(event):
    raw = event.get("body") or "{}"
    body = json.loads(raw) if isinstance(raw, str) else raw
    kit_id = (body.get("kit_id") or "").strip()
    if not kit_id:
        return _response(400, {"error": "kit_id is required"})

    job_id = str(uuid.uuid4())
    dynamodb.Table(JOBS_TABLE).put_item(Item={
        "job_id": job_id,
        "status": "pending",
        "kit_id": kit_id,
        "created_at": datetime.now(timezone.utc).isoformat(),
    })

    # Fire-and-forget: the worker records its own outcome on the Jobs table.
    lambda_client.invoke(
        FunctionName=WORKER_FUNCTION_NAME,
        InvocationType="Event",
        Payload=json.dumps({"job_id": job_id, "kit_id": kit_id}).encode("utf-8"),
    )
    logger.info(f"Created job {job_id} for kit_id={kit_id}, worker invoked async")

    return _response(202, {"job_id": job_id, "status": "pending"})


def _get_job(event):
    job_id = (event.get("pathParameters") or {}).get("job_id")
    if not job_id:
        return _response(400, {"error": "job_id is required"})

    item = dynamodb.Table(JOBS_TABLE).get_item(Key={"job_id": job_id}).get("Item")
    if not item:
        return _response(404, {"error": f"job {job_id} not found"})

    status = item.get("status")
    resp = {"job_id": job_id, "status": status}
    if status == "done":
        resp["result"] = item.get("result")
    elif status == "error":
        resp["error"] = item.get("error_msg", "generation failed")
    return _response(200, resp)


def _response(status_code, body):
    return {
        "statusCode": status_code,
        "headers": {
            "Content-Type": "application/json",
            "Access-Control-Allow-Origin": "*",
            "Access-Control-Allow-Headers": "Content-Type,x-api-key",
            "Access-Control-Allow-Methods": "GET, POST, OPTIONS",
        },
        "body": json.dumps(body, default=str),
    }
