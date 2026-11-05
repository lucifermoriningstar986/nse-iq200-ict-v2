"""
Cloud Run HTTP wrapper for the continuously-running Angel One bridge.
Cloud Run service settings must keep one instance warm and allocate CPU
outside request processing for the background worker to keep running.
"""
import os
import threading
import time
from datetime import datetime, timezone

from flask import Flask, jsonify
from angel_ict_google_sheets_bridge_v2 import run_bridge

app = Flask(__name__)
worker_state = {
    "started": False,
    "last_error": None,
    "started_at": None,
}

def worker():
    worker_state["started"] = True
    worker_state["started_at"] = datetime.now(timezone.utc).isoformat()
    try:
        run_bridge()
    except Exception as exc:
        worker_state["last_error"] = repr(exc)
        app.logger.exception("ICT bridge worker stopped unexpectedly")

@app.get("/")
@app.get("/health")
def health():
    return jsonify({
        "service": "nse-iq200-ict-v2",
        "status": "worker_started" if worker_state["started"] and not worker_state["last_error"] else "starting_or_error",
        "worker_started": worker_state["started"],
        "started_at": worker_state["started_at"],
        "last_error": worker_state["last_error"],
        "time_utc": datetime.now(timezone.utc).isoformat(),
    }), 200

if os.environ.get("START_BRIDGE", "true").lower() == "true":
    thread = threading.Thread(target=worker, name="angel-ict-bridge", daemon=True)
    thread.start()
