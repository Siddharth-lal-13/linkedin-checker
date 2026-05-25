# api.py — FastAPI wrapper for the LinkedIn Profile Checker
# ==========================================================
# Start: uvicorn api:app --host 0.0.0.0 --port 8000 --reload
#
# Endpoints:
#   GET  /check?url=...          → single check (instant)
#   POST /check/batch            → list of URLs → job_id
#   POST /check/csv              → CSV upload → job_id
#   GET  /jobs/{job_id}          → poll progress
#   GET  /jobs/{job_id}/download → fetch results (csv or json)
#   GET  /jobs                   → list recent jobs

import csv
import io
import json
import logging
import os
import sys
import threading
import uuid
from datetime import datetime
from typing import Optional

from fastapi import BackgroundTasks, FastAPI, File, HTTPException, Query, UploadFile, Depends, Security
from fastapi.responses import StreamingResponse
from fastapi.security import APIKeyHeader
from pydantic import BaseModel, field_validator

from checker import check_batch, check_single, extract_slug, ProfileStatus
from checker_config import DEFAULT_OUTPUT_DIR, load_cookies

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s │ %(levelname)-7s │ %(message)s",
    datefmt="%H:%M:%S",
    handlers=[logging.StreamHandler(sys.stdout)],
)
log = logging.getLogger("api")

app = FastAPI(
    title="LinkedIn Profile Checker",
    description=(
        "LinkedIn profile validity checker.\n\n"
        "**Voyager mode** (accurate): loads cookies from `cookies/` dir — "
        "distinguishes VALID from INVALID conclusively.\n\n"
        "**Oembed mode** (fallback): cookieless — cannot distinguish "
        "private profiles from deleted ones (`PRIVATE_OR_NOT_FOUND`)."
    ),
    version="2.0.0",
)

# ─── API Key Authentication ───────────────────────────────────────────────────────
API_KEY = os.environ.get("LINKEDIN_CHECKER_API_KEY", "your-secret-api-key-here")
api_key_header = APIKeyHeader(name="X-API-Key", auto_error=True)

def verify_api_key(api_key: str = Security(api_key_header)):
    if api_key != API_KEY:
        raise HTTPException(
            status_code=403,
            detail="Invalid API Key. Please provide a valid X-API-Key header."
        )
    return api_key

# Apply authentication to all endpoints by default
app.router.dependencies.append(Depends(verify_api_key))


# ─── In-memory job store ─────────────────────────────────────────────────────────

_jobs: dict[str, dict] = {}
_jobs_lock = threading.Lock()


class _JobStatus:
    PENDING = "pending"
    RUNNING = "running"
    DONE    = "done"
    FAILED  = "failed"


def _new_job(total: int, source: str = "") -> str:
    job_id = str(uuid.uuid4())
    with _jobs_lock:
        _jobs[job_id] = {
            "id":          job_id,
            "status":      _JobStatus.PENDING,
            "mode":        None,
            "total":       total,
            "done":        0,
            "results":     [],
            "source":      source,
            "created_at":  datetime.utcnow().isoformat(),
            "finished_at": None,
            "error":       None,
        }
    return job_id


def _get_job(job_id: str) -> dict:
    j = _jobs.get(job_id)
    if not j:
        raise HTTPException(status_code=404, detail=f"Job {job_id!r} not found")
    return j


# ─── Pydantic models ─────────────────────────────────────────────────────────────

class BatchRequest(BaseModel):
    urls: list[str]

    @field_validator("urls")
    @classmethod
    def validate_urls(cls, v):
        if not v:
            raise ValueError("urls cannot be empty")
        if len(v) > 10_000:
            raise ValueError("Max 10,000 URLs per request")
        return v


# ─── Background worker ───────────────────────────────────────────────────────────

def _run_job(job_id: str, urls: list[str]):
    """Runs in a background thread (FastAPI BackgroundTasks)."""
    job = _jobs[job_id]
    job["status"] = _JobStatus.RUNNING

    def on_progress(result):
        with _jobs_lock:
            job["results"].append(result.to_dict())
            job["done"] += 1

    try:
        results, mode = check_batch(urls, on_progress=on_progress)
        with _jobs_lock:
            job["status"]      = _JobStatus.DONE
            job["mode"]        = mode
            job["finished_at"] = datetime.utcnow().isoformat()

        # Persist to disk
        out = os.path.join(DEFAULT_OUTPUT_DIR, f"{job_id}.json")
        with open(out, "w", encoding="utf-8") as f:
            json.dump(job, f, indent=2, ensure_ascii=False)

        log.info(f"Job {job_id} done — {len(results)} profiles, mode={mode}")

    except Exception as exc:
        with _jobs_lock:
            job["status"]      = _JobStatus.FAILED
            job["error"]       = str(exc)
            job["finished_at"] = datetime.utcnow().isoformat()
        log.exception(f"Job {job_id} failed: {exc}")


# ─── Endpoints ───────────────────────────────────────────────────────────────────

@app.get("/health")
def health():
    cookies = load_cookies()
    return {
        "status":      "ok",
        "mode":        "voyager" if cookies else "oembed",
        "cookie_slots": len(cookies),
        "timestamp":   datetime.utcnow().isoformat(),
    }


@app.get("/check", summary="Check a single LinkedIn profile URL")
async def check_one(
    url: str = Query(..., description="LinkedIn profile URL")
):
    """
    Returns immediately.

    Statuses:
    - `VALID` — profile confirmed to exist
    - `INVALID` — profile confirmed deleted/nonexistent *(Voyager mode only)*
    - `PRIVATE_OR_NOT_FOUND` — oembed 404; ambiguous without cookies
    - `UNKNOWN` — network/inconclusive
    - `RATE_LIMITED` — slow down
    """
    result = check_single(url)
    if result.status == ProfileStatus.RATE_LIMITED:
        raise HTTPException(status_code=429, detail=result.to_dict())
    return result.to_dict()


@app.post("/check/batch", summary="Submit a batch of URLs (returns job_id)")
async def batch_check(payload: BatchRequest, background_tasks: BackgroundTasks):
    """
    Queues a batch job. Returns a `job_id` immediately.
    Poll `/jobs/{job_id}` for progress; download from `/jobs/{job_id}/download`.
    """
    job_id = _new_job(total=len(payload.urls), source="json_batch")
    background_tasks.add_task(_run_job, job_id, payload.urls)
    log.info(f"Batch job {job_id} queued — {len(payload.urls)} URLs")
    return {
        "job_id":     job_id,
        "total":      len(payload.urls),
        "status":     _JobStatus.PENDING,
        "poll_url":   f"/jobs/{job_id}",
        "result_url": f"/jobs/{job_id}/download",
    }


@app.post("/check/csv", summary="Upload a CSV and check all LinkedIn URLs in it")
async def csv_check(
    background_tasks: BackgroundTasks,
    file: UploadFile = File(...),
    url_column: str = Query(
        default="person_linkedin_url",
        description="CSV column containing LinkedIn URLs (auto-detected if omitted)",
    ),
):
    """
    Upload a CSV. The checker auto-detects the URL column from common names:
    `person_linkedin_url`, `linkedin_url`, `linkedin`, `url`, `profile_url`.

    Returns a `job_id` — same polling/download flow as `/check/batch`.
    """
    CANDIDATES = [
        url_column,
        "person_linkedin_url", "linkedin_url", "linkedin",
        "url", "profile_url", "linkedin_profile",
    ]

    raw     = await file.read()
    text    = raw.decode("utf-8-sig", errors="replace")
    reader  = csv.DictReader(io.StringIO(text))
    headers = reader.fieldnames or []

    col = next((c for c in CANDIDATES if c in headers), None)
    if not col:
        raise HTTPException(
            status_code=422,
            detail=f"No LinkedIn URL column found. Headers: {headers}. Use ?url_column=<name>.",
        )

    urls = [
        (row.get(col) or "").strip()
        for row in reader
        if extract_slug((row.get(col) or "").strip())
    ]

    if not urls:
        raise HTTPException(status_code=422, detail=f"No valid LinkedIn URLs in column '{col}'")

    job_id = _new_job(total=len(urls), source=file.filename or "upload")
    background_tasks.add_task(_run_job, job_id, urls)
    log.info(f"CSV job {job_id} queued — {len(urls)} URLs from '{file.filename}' col='{col}'")

    return {
        "job_id":      job_id,
        "total":       len(urls),
        "url_column":  col,
        "source_file": file.filename,
        "status":      _JobStatus.PENDING,
        "poll_url":    f"/jobs/{job_id}",
        "result_url":  f"/jobs/{job_id}/download",
    }


@app.get("/jobs/{job_id}", summary="Poll job status")
def job_status(job_id: str):
    job = _get_job(job_id)
    return {
        "id":           job_id,
        "status":       job["status"],
        "mode":         job["mode"],
        "total":        job["total"],
        "done":         job["done"],
        "progress_pct": round(job["done"] / max(job["total"], 1) * 100, 1),
        "source":       job["source"],
        "created_at":   job["created_at"],
        "finished_at":  job["finished_at"],
        "error":        job["error"],
    }


@app.get("/jobs/{job_id}/download", summary="Download results (csv or json)")
def download(job_id: str, format: str = Query(default="csv", pattern="^(csv|json)$")):
    job = _get_job(job_id)
    if job["status"] not in (_JobStatus.DONE, _JobStatus.RUNNING):
        raise HTTPException(
            status_code=409,
            detail=f"Job is '{job['status']}' — not ready. Poll /jobs/{job_id}.",
        )

    results = job["results"]

    if format == "json":
        body = json.dumps(results, indent=2, ensure_ascii=False).encode("utf-8")
        return StreamingResponse(
            io.BytesIO(body), media_type="application/json",
            headers={"Content-Disposition": f'attachment; filename="check_{job_id}.json"'},
        )

    fields = ["url", "slug", "status", "mode", "http_code", "name", "details", "checked_at"]
    buf    = io.StringIO()
    w      = csv.DictWriter(buf, fieldnames=fields, extrasaction="ignore")
    w.writeheader()
    w.writerows(results)

    return StreamingResponse(
        io.BytesIO(buf.getvalue().encode("utf-8")), media_type="text/csv",
        headers={"Content-Disposition": f'attachment; filename="check_{job_id}.csv"'},
    )


@app.get("/jobs", summary="List recent jobs")
def list_jobs():
    with _jobs_lock:
        recent = list(_jobs.items())[-50:]
    return {
        "jobs": [
            {
                "id":           jid,
                "status":       j["status"],
                "mode":         j["mode"],
                "total":        j["total"],
                "done":         j["done"],
                "progress_pct": round(j["done"] / max(j["total"], 1) * 100, 1),
                "source":       j["source"],
                "created_at":   j["created_at"],
                "finished_at":  j["finished_at"],
            }
            for jid, j in reversed(recent)
        ]
    }
