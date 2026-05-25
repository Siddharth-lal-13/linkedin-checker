# LinkedIn Profile Checker

A tool to verify the validity of LinkedIn profile URLs without requiring authentication or cookies. It uses LinkedIn's public oembed endpoint and fallback strategies to check if a profile exists.

## Features
- **Cookieless**: Doesn't require a LinkedIn account, Voyager API, or cookies.
- **Single Check**: Quickly check one URL and view the JSON/human-readable result.
- **Bulk CSV Check**: Process thousands of profiles asynchronously.
- **Auto-detection**: Automatically finds the LinkedIn URL column in your CSV.
- **Adjustable Concurrency**: Set max parallel requests to manage rate limits (default: 15).

## Getting Started

### 1. Prerequisites
- Python 3.10+ (Recommended)

### 2. Setup
Create a virtual environment and install the dependencies:
```powershell
python -m venv venv
.\venv\Scripts\Activate
pip install -r requirements.txt
```
*(On macOS/Linux use `source venv/bin/activate`)*

## Usage

You can use the standalone command-line interface (`cli.py`).

### Single Profile Check
Check a single profile and display human-readable output in the terminal:
```bash
python cli.py --url https://www.linkedin.com/in/williamhgates
```

Output as JSON instead:
```bash
python cli.py --url https://www.linkedin.com/in/williamhgates --json
```

### Bulk CSV Check
You can check multiple profiles by providing a CSV file. The results will be exported to a new CSV file by default.

```bash
# Auto-detect URL column and save results
python cli.py --csv profiles.csv

# Custom output path and higher concurrency
python cli.py --csv profiles.csv --output results/checked.csv --concurrency 20

# Save output as JSON instead of CSV
python cli.py --csv profiles.csv --format json

# Quiet mode (only show summary at the end)
python cli.py --csv profiles.csv --quiet
```

### CSV Format Requirements
For bulk processing, your CSV file **must** contain a column with LinkedIn URLs. The script will attempt to automatically detect the column by looking for any of the following headers (case-insensitive):
- `person_linkedin_url`
- `linkedin_url`
- `linkedin`
- `url`
- `profile_url`
- `linkedin_profile`

If none of those exact matches are found, it will look for **any column header that contains the word "linkedin"**.

**Example of a valid CSV (`profiles.csv`):**
```csv
id,name,linkedin_url,company
1,Bill Gates,https://www.linkedin.com/in/williamhgates,Microsoft
2,Invalid Profile,https://www.linkedin.com/in/this-definitely-doesnt-exist-12345,Unknown
```

## How It Works
The checker looks for:
- `200` or `401`: Valid profile (even if restricted, the slug exists)
- `404`: Invalid profile
- `429`: Rate limited
- `999`: Blocked by LinkedIn anti-bot (marked as Unknown)

## REST API Server (`api.py`)

While `cli.py` is perfect for local script execution and one-off terminal usage, `api.py` provides a **FastAPI-based REST API wrapper**.

**When to use `api.py`:**
- You want to integrate the checker into another web application, microservice, or frontend UI.
- You want to host the checker on a remote server (like AWS, Render, or a VPS) and access it via HTTP.
- You need a background job system where you submit large CSVs remotely and poll for completion status.

### Starting the Server
Start the API server locally using `uvicorn`:
```bash
uvicorn api:app --host 0.0.0.0 --port 8000 --reload
```
Once running, you can view the interactive API documentation (Swagger UI) at: [http://localhost:8000/docs](http://localhost:8000/docs).

### API Endpoints Overview
- `GET /check?url=<URL>`: Instantly check a single URL and return JSON.
- `POST /check/batch`: Submit a JSON list of URLs for background processing.
- `POST /check/csv`: Upload a CSV file directly via HTTP multipart form data.
- `GET /jobs/{job_id}`: Poll the status and progress of a batch/CSV job.
- `GET /jobs/{job_id}/download`: Download the results of a completed job as JSON or CSV.
