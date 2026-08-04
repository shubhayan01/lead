"""
Novus Lead Engine — API server
==============================
The entire UI lives in index.html (open http://127.0.0.1:5000).
The entire database is leads_enriched.csv (the "sheet") — every lead's
contacts, audit, and pitch are stored there and nowhere else.

Run:
    python app.py
"""

import csv
import json
import os
import shutil
import threading
from pathlib import Path

from flask import Flask, jsonify, request, send_file

import lead_agent

BASE_DIR = Path(__file__).parent
INDEX_HTML = BASE_DIR / "index.html"

# Writable data location. Defaults to the project folder for local runs; set
# DATA_DIR (e.g. to a mounted Render disk at /data) to persist leads across
# deploys. The upload CSV and the enriched "database" both live here.
DATA_DIR = Path(os.environ.get("DATA_DIR", BASE_DIR))
DATA_DIR.mkdir(parents=True, exist_ok=True)
UPLOAD_CSV = DATA_DIR / "leads.csv"
DB_CSV = DATA_DIR / "leads_enriched.csv"

# Seed the database from the copy shipped in the repo the first time we run
# against an empty persistent disk, so existing leads aren't lost.
_SEED_DB = BASE_DIR / "leads_enriched.csv"
if DB_CSV != _SEED_DB and not DB_CSV.exists() and _SEED_DB.exists():
    shutil.copy(_SEED_DB, DB_CSV)

app = Flask(__name__)

RUN = {"running": False, "current": 0, "total": 0, "url": "", "log": [], "error": ""}
_lock = threading.Lock()


# ------------------------------------------------------------- helpers ---

def load_leads():
    """Read every lead from the CSV database. Rows with full_data become
    rich records; rows without (site errors) become stub records."""
    _, rows = lead_agent.db_load(DB_CSV)
    leads = []
    for r in rows:
        fd = (r.get("full_data") or "").strip()
        if fd:
            try:
                leads.append(json.loads(fd))
                continue
            except json.JSONDecodeError:
                pass
        url = (r.get("final_url") or r.get("website") or r.get("url") or "").strip()
        if url:
            leads.append({"slug": None, "url": url,
                          "status": (r.get("status") or "no data").strip(),
                          "processed_at": r.get("processed_at") or ""})
    leads.sort(key=lambda l: l.get("processed_at") or "", reverse=True)
    return leads


def _progress(i, total, url, status):
    with _lock:
        RUN["current"] = i
        RUN["total"] = total
        RUN["url"] = url
        RUN["log"].append({"url": url, "status": status})


def _run_thread(csv_path):
    try:
        lead_agent.run_pipeline(csv_path, progress_cb=_progress)
    except Exception as e:
        with _lock:
            RUN["error"] = str(e)
    finally:
        with _lock:
            RUN["running"] = False


# --------------------------------------------------------------- routes ---

@app.route("/")
def index():
    return send_file(INDEX_HTML, max_age=0)


@app.route("/api/leads")
def api_leads():
    with _lock:
        running = RUN["running"]
    return jsonify({"running": running, "leads": load_leads()})


@app.route("/api/progress")
def api_progress():
    with _lock:
        return jsonify(RUN)


@app.route("/run", methods=["POST"])
def run():
    with _lock:
        if RUN["running"]:
            return jsonify({"ok": False, "error": "A run is already in progress."}), 409
        RUN.update({"running": True, "current": 0, "total": 0,
                    "url": "", "log": [], "error": ""})

    urls_text = (request.form.get("urls") or "").strip()
    file = request.files.get("csvfile")

    if file and file.filename:
        UPLOAD_CSV.write_bytes(file.read())
    elif urls_text:
        urls = [u.strip() for u in urls_text.splitlines() if u.strip()]
        with open(UPLOAD_CSV, "w", newline="", encoding="utf-8") as f:
            w = csv.writer(f)
            w.writerow(["website"])
            for u in urls:
                w.writerow([u])
    else:
        with _lock:
            RUN["running"] = False
        return jsonify({"ok": False, "error": "Paste URLs or upload a CSV first."}), 400

    threading.Thread(target=_run_thread, args=(UPLOAD_CSV,), daemon=True).start()
    return jsonify({"ok": True})


# Runs on import too, so production servers (gunicorn on Render) pick it up.
lead_agent.load_env()
lead_agent.migrate_pitches_to_db(DB_CSV)   # fold legacy pitches/ into the sheet


if __name__ == "__main__":
    port = int(os.environ.get("PORT", 5000))
    host = os.environ.get("HOST", "127.0.0.1")
    print(f"\n  Novus Lead Engine -> http://{host}:{port}\n")
    app.run(host=host, port=port, debug=False)
