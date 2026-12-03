"""Authenticated bridge between a Cinder extension, Prowlarr and SABnzbd.

Standard library only. Only completed files from a dedicated SABnzbd category
are exposed. Provider and indexer credentials never reach the Cinder client.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import secrets
import shutil
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid
from collections import OrderedDict
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from bridge_core import choose_file_index, detect_release_format, inspect_completed_folder

HOST = "0.0.0.0"
PORT = int(os.environ.get("PORT", "8787"))
PROWLARR_URL = os.environ.get("PROWLARR_URL", "http://prowlarr:9696").rstrip("/")
SABNZBD_URL = os.environ.get("SABNZBD_URL", "http://sabnzbd:8080").rstrip("/")
PROWLARR_API_KEY = os.environ.get("PROWLARR_API_KEY", "")
SABNZBD_API_KEY = os.environ.get("SABNZBD_API_KEY", "")
BRIDGE_API_KEY = os.environ.get("BRIDGE_API_KEY", "")
DOWNLOADS_BASE = Path(os.environ.get("DOWNLOADS_BASE", "/downloads")).resolve()
CATEGORY = os.environ.get("SAB_CATEGORY", "cinder")
CLEANUP_ENABLED = os.environ.get("CLEANUP_ENABLED", "false").lower() in {"1", "true", "yes", "on"}
CLEANUP_AFTER_DAYS = float(os.environ.get("CLEANUP_AFTER_DAYS", "0")) if CLEANUP_ENABLED else 0.0
DELETE_AFTER_DOWNLOAD = CLEANUP_ENABLED and os.environ.get("DELETE_AFTER_DOWNLOAD", "false").lower() in {"1", "true", "yes", "on"}
DOWNLOAD_ROOT = DOWNLOADS_BASE / CATEGORY
STATE_FILE = Path(os.environ.get("STATE_FILE", "/app/data/state.json"))
MAX_WAIT_SECONDS = max(60, min(int(os.environ.get("MAX_WAIT_SECONDS", "5400")), 86400))
PAGE_SIZE = 40

CATEGORIES = {
    "all": [3000, 3030, 7000, 7010, 7020, 7030, 7040, 7050, 7060],
    "audiobook": [3030],
    "ebook": [7000, 7020, 7040, 7050, 7060],
    "magazine": [7010],
    "comic": [7030],
    "manga": [7030],
}


class BridgeError(Exception):
    def __init__(self, message: str, status: int = 500):
        super().__init__(message)
        self.message = message
        self.status = status


class ExpiringCache:
    def __init__(self, size=50, ttl=45):
        self.size = size
        self.ttl = ttl
        self.rows = OrderedDict()
        self.lock = threading.Lock()

    def get(self, key):
        now = time.monotonic()
        with self.lock:
            value = self.rows.get(key)
            if not value:
                return None
            timestamp, result = value
            if timestamp + self.ttl < now:
                del self.rows[key]
                return None
            self.rows.move_to_end(key)
            return result

    def set(self, key, value):
        with self.lock:
            self.rows[key] = (time.monotonic(), value)
            self.rows.move_to_end(key)
            while len(self.rows) > self.size:
                self.rows.popitem(last=False)


search_cache = ExpiringCache()
state_lock = threading.RLock()
jobs_lock = threading.Lock()
jobs = {}
download_tokens = {}
tokens_lock = threading.Lock()


def text(value, limit=2000):
    if not isinstance(value, str):
        return ""
    return re.sub(r"\s+", " ", value).strip()[:limit]


def integer(value, default=0):
    try:
        number = int(value)
        return number if number >= 0 else default
    except (ValueError, TypeError, OverflowError):
        return default


def require_bridge_config():
    if len(BRIDGE_API_KEY) < 24:
        raise BridgeError("Set BRIDGE_API_KEY to a random value of at least 24 characters in .env.", 503)
    if not PROWLARR_API_KEY or not SABNZBD_API_KEY:
        raise BridgeError("Set PROWLARR_API_KEY and SABNZBD_API_KEY in .env and restart the stack.", 503)


def api_json(url, api_key=None, timeout=30, method="GET", payload=None):
    headers = {"Accept": "application/json", "User-Agent": "Cinder-Usenet-Bridge/1.0"}
    if api_key:
        headers["X-Api-Key"] = api_key
    body = None
    if payload is not None:
        body = json.dumps(payload, separators=(",", ":")).encode()
        headers["Content-Type"] = "application/json"
    request = urllib.request.Request(url, data=body, headers=headers, method=method)
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:
            raw = response.read(8_000_001)
            if len(raw) > 8_000_000:
                raise BridgeError("The service returned too much data.", 502)
            try:
                return json.loads(raw)
            except (json.JSONDecodeError, UnicodeDecodeError) as exc:
                raise BridgeError("The service returned invalid JSON.", 502) from exc
    except urllib.error.HTTPError as exc:
        detail = ""
        try:
            raw = exc.read(2000).decode("utf-8", "replace")
            parsed = json.loads(raw)
            detail = text(parsed.get("message") or parsed.get("error") or raw, 300)
        except (ValueError, json.JSONDecodeError):
            pass
        if exc.code in (401, 403):
            raise BridgeError("Service authentication failed. Check its API key.", 502) from exc
        raise BridgeError(f"Service returned HTTP {exc.code}" + (f": {detail}" if detail else "."), 502) from exc
    except (urllib.error.URLError, TimeoutError, OSError) as exc:
        raise BridgeError("Could not reach Prowlarr or SABnzbd. Check that the containers are running.", 502) from exc


def prowlarr(endpoint, params=None, timeout=30):
    query = urllib.parse.urlencode(params or [], doseq=True)
    return api_json(PROWLARR_URL + endpoint + ("?" + query if query else ""), PROWLARR_API_KEY, timeout)


def sab(params, timeout=30):
    query = urllib.parse.urlencode({**params, "output": "json", "apikey": SABNZBD_API_KEY})
    data = api_json(SABNZBD_URL + "/api?" + query, timeout=timeout)
    if isinstance(data, dict) and data.get("error"):
        raise BridgeError("SABnzbd: " + text(data["error"], 400), 502)
    return data


def configured_download_root():
    """Discover SABnzbd's complete/category path without duplicate env config."""
    categories = sab({"mode": "get_config", "section": "categories"}, timeout=15).get("config", {}).get("categories", [])
    status = sab({"mode": "status", "skip_dashboard": 1}, timeout=15).get("status", {})
    # LinuxServer's SABnzbd uses /downloads/<complete_dir>/<category_dir>.
    # Its absolute /downloads mount is the same host path mapped by Compose.
    complete = Path(text(status.get("completedir"), 1000) or "/downloads/complete")
    base = complete if complete.is_absolute() else DOWNLOADS_BASE / complete
    for row in categories:
        if row.get("name") == CATEGORY:
            directory = text(row.get("dir"), 1000).strip("/\\")
            return base if not directory or directory == "*" else base.joinpath(*directory.replace("\\", "/").split("/"))
    return base / CATEGORY


DOWNLOAD_ROOT = configured_download_root()


def category_ids(row):
    result = set()
    for category in row.get("categories") or []:
        if isinstance(category, dict):
            result.add(integer(category.get("id"), -1))
        elif isinstance(category, (int, str)):
            result.add(integer(category, -1))
    return result


def classify(row):
    ids = category_ids(row)
    if any(6000 <= value < 7000 for value in ids):
        return ""
    label = text(row.get("title"), 1000)
    if 3030 in ids or (3000 in ids and "audiobook" in label.lower()):
        return "audiobook"
    if 7010 in ids:
        return "magazine"
    if 7030 in ids:
        return "manga" if re.search(r"\b(?:manga|manhwa|manhua)\b", label, re.I) else "comic"
    if ids.intersection({7000, 7020, 7040, 7050, 7060}):
        return "ebook"
    return ""


def release_id(row):
    raw = text(row.get("guid"), 1000)
    if not raw:
        raise BridgeError("A release has no identifier; search again.", 422)
    return hashlib.sha256(raw.encode()).hexdigest()[:40]


def map_release(row, requested_kind="all"):
    if not isinstance(row, dict) or row.get("protocol") != "usenet":
        return None
    kind = classify(row)
    if not kind or (requested_kind != "all" and kind != requested_kind):
        return None
    if not text(row.get("downloadUrl"), 8000):
        return None
    title = text(row.get("title"), 1000)
    if not title:
        return None
    size = integer(row.get("size"), 0)
    detected_format = detect_release_format(title, kind)
    result = {
        "id": release_id(row),
        "title": title,
        "url": "usenet:" + release_id(row),
        "source": text(row.get("indexer"), 200) or "Prowlarr",
        "format": detected_format,
        "formatLabel": detected_format.upper(),
        "formatSource": "release-title" if detected_format != kind else "content-type",
        "size": size or None,
        "date": text(row.get("publishDate"), 100) or None,
        "contentType": kind,
        "contentTypes": [kind],
        "extra": {
            "mediaKind": kind,
            "sizeBytes": size or None,
            "protocol": "usenet",
            "debridRequired": False,
        },
    }
    grabs = row.get("grabs")
    if isinstance(grabs, int) and grabs >= 0:
        result["availability"] = grabs
        result["availabilityLabel"] = "Grabs"
    # Rebuild download identity server-side; arbitrary search-result URLs never
    # become persisted Cinder download links or get sent to another service.
    with state_lock:
        state = load_state()
        state["releases"][result["id"]] = {
            "guid": text(row.get("guid"), 1000),
            "indexerId": integer(row.get("indexerId"), -1),
            "kind": kind,
            "title": title,
            "downloadUrl": text(row.get("downloadUrl"), 8000),
            "size": size,
        }
        trim_releases(state)
        save_state(state)
    return result


def load_state():
    if STATE_FILE.exists():
        try:
            value = json.loads(STATE_FILE.read_text())
            if isinstance(value, dict):
                value.setdefault("releases", {})
                value.setdefault("jobs", {})
                return value
        except (OSError, json.JSONDecodeError):
            pass
    return {"releases": {}, "jobs": {}}


def save_state(state):
    STATE_FILE.parent.mkdir(parents=True, exist_ok=True)
    temporary = STATE_FILE.with_suffix(".tmp")
    temporary.write_text(json.dumps(state, separators=(",", ":")))
    temporary.replace(STATE_FILE)


def trim_releases(state):
    releases = state["releases"]
    while len(releases) > 1000:
        releases.pop(next(iter(releases)))


def search_releases(query, page=1, kind="all"):
    if kind not in CATEGORIES:
        raise BridgeError("Unknown content category.", 400)
    query = text(query, 200)
    page = max(1, min(integer(page, 1), 100))
    key = (query.lower(), page, kind)
    cached = search_cache.get(key)
    if cached is not None:
        return cached
    data = prowlarr("/api/v1/search", {
        "query": query,
        "type": "search",
        "categories": CATEGORIES[kind],
        "limit": 200,
        "offset": (page - 1) * PAGE_SIZE,
    }, timeout=65)
    if not isinstance(data, list):
        raise BridgeError("Prowlarr returned an unsupported search response.", 502)
    items, seen = [], set()
    for row in data:
        item = map_release(row, kind)
        if item and item["id"] not in seen:
            seen.add(item["id"])
            items.append(item)
    search_cache.set(key, items)
    return items


def release_record(release_key):
    if not re.fullmatch(r"[a-f0-9]{40}", release_key or ""):
        raise BridgeError("Invalid release. Search again.", 400)
    with state_lock:
        record = load_state()["releases"].get(release_key)
    if not record:
        raise BridgeError("This release has expired. Search again and select it within 30 minutes.", 410)
    if integer(record.get("indexerId"), -1) < 0 or not record.get("guid"):
        raise BridgeError("Invalid release. Search again.", 422)
    return record


def grab_and_queue(release_key, selected_file=None):
    record = release_record(release_key)
    if not record.get("downloadUrl", "").startswith(("http://", "https://")):
        raise BridgeError("The release has no valid NZB URL. Search again.", 422)
    with jobs_lock:
        for job_id, job in jobs.items():
            if job.get("releaseKey") == release_key and job.get("status") not in {"failed", "expired"}:
                job["deadline"] = time.time() + MAX_WAIT_SECONDS
                if selected_file not in (None, ""):
                    job["selectedFile"] = integer(selected_file, -1)
                    if job["selectedFile"] < 0:
                        raise BridgeError("File index must be a nonnegative integer.", 400)
                track_job(job_id)
                return job_status(job_id)
    # Prowlarr's proxy URL lets SABnzbd retrieve the authenticated NZB without
    # putting indexer credentials in the extension or Cinder's saved result.
    job_id = uuid.uuid4().hex
    job_name = "Cinder-" + release_key
    added = sab({"mode": "addurl", "name": record["downloadUrl"], "nzbname": job_name, "cat": CATEGORY, "pp": 3}, timeout=60)
    ids = added.get("nzo_ids") or added.get("nzo_id") or []
    nzo_id = text(ids[0] if isinstance(ids, list) and ids else ids, 100)
    jobs[job_id] = {
        "releaseKey": release_key,
        "title": job_name,
        "releaseTitle": record["title"],
        "kind": record["kind"],
        "status": "queued",
        "progress": 0,
        "createdAt": time.time(),
        "id": job_id,
        "deadline": time.time() + MAX_WAIT_SECONDS,
        "nzoId": nzo_id,
    }
    with jobs_lock:
        duplicate = next((other for key, other in jobs.items() if key != job_id and other.get("releaseKey") == release_key and other.get("status") not in {"failed", "expired"}), None)
        if duplicate:
            del jobs[job_id]
            return job_status(duplicate["id"])
    with state_lock:
        state = load_state()
        state["jobs"][job_id] = jobs[job_id].copy()
        save_state(state)
    track_job(job_id)
    return job_status(job_id)


def find_nzo_id(job):
    wanted = job["title"]
    for mode in ("queue", "history"):
        data = sab({"mode": mode, "limit": 100, "search": wanted})
        slots = (data.get(mode) or {}).get("slots") or []
        for slot in slots:
            if text(slot.get("filename") or slot.get("name"), 2000) == wanted:
                return text(slot.get("nzo_id"), 100)
    return ""


def normalize_storage(slot, nzo_id):
    # The nzo_id is generated by SABnzbd, not a user path. Restrict access to a
    # dedicated category so unrelated complete downloads cannot be read.
    if text(slot.get("category"), 200) != CATEGORY:
        raise BridgeError("The job was added without the dedicated cinder category.", 409)
    if text(slot.get("name"), 2000) != "Cinder-" + release_id_from_job(nzo_id):
        raise BridgeError("The completed job is not owned by this bridge.", 403)
    raw = text(slot.get("storage"), 4000)
    if not raw:
        raise BridgeError("SABnzbd completed the job but did not provide its output folder.", 502)
    candidate = Path(raw)
    if candidate.is_file():
        candidate = candidate.parent
    try:
        resolved = candidate.resolve(strict=True)
        resolved.relative_to(DOWNLOAD_ROOT)
    except (OSError, ValueError) as exc:
        raise BridgeError("SABnzbd's completed folder is outside the Cinder download directory.", 409) from exc
    if resolved == DOWNLOAD_ROOT:
        expected = DOWNLOAD_ROOT / ("Cinder-" + release_id_from_job(nzo_id))
        if expected.is_dir():
            resolved = expected.resolve(strict=True)
        else:
            raise BridgeError("SABnzbd returned the category root instead of a completed job folder.", 409)
    elif resolved.parent == DOWNLOAD_ROOT and resolved.name != "Cinder-" + release_id_from_job(nzo_id):
        raise BridgeError("SABnzbd returned a different job's folder.", 409)
    return resolved


def release_id_from_job(nzo_id):
    for job in jobs.values():
        if job.get("nzoId") == nzo_id:
            return job["releaseKey"]
    raise BridgeError("The completed job does not belong to this bridge.", 403)


def collect_files(folder, kind):
    try:
        files = inspect_completed_folder(folder, kind, root=DOWNLOAD_ROOT)
    except (OSError, ValueError) as exc:
        raise BridgeError(str(exc), 422) from exc
    for record in files:
        record["path"] = Path(record["path"])
    return files


def status_file_url(job_id, index=0):
    with tokens_lock:
        token = secrets.token_urlsafe(32)
        download_tokens[token] = {"jobId": job_id, "index": index, "expires": time.time() + 1800}
        for key, value in list(download_tokens.items()):
            if value["expires"] < time.time():
                del download_tokens[key]
    return f"/v1/file/{token}"


def job_status(job_id):
    job = jobs.get(job_id)
    if not job:
        raise BridgeError("Download job not found. Search and select the release again.", 404)
    result = {key: value for key, value in job.items() if key not in {"folder", "files"}}
    result["id"] = job_id
    result["files"] = public_job_files(job)
    if job.get("status") == "ready":
        selected = selected_job_index(job)
        result["selectedFile"] = selected
        result["format"] = job["files"][selected]["format"]
        result["formatLabel"] = job["files"][selected]["format"].upper()
        if job["kind"] == "audiobook":
            result["audioFiles"] = [
                {"url": status_file_url(job_id, index), "name": file["name"], "title": file["name"], "size": file["size"]}
                for index, file in enumerate(job["files"])
            ]
        else:
            result["url"] = status_file_url(job_id, selected)
            result["fileName"] = job["files"][selected]["name"]
            result["fileSize"] = job["files"][selected]["size"]
    return result


def public_job_files(job):
    return [
        {"index": index, "name": record["name"], "format": record["format"], "size": record["size"],
         "path": record.get("relativePath", record["name"])}
        for index, record in enumerate(job.get("files", []))
    ]


def selected_job_index(job):
    try:
        return choose_file_index(job["files"], job["kind"], job.get("selectedFile"))
    except ValueError as exc:
        raise BridgeError(str(exc), 409) from exc


def track_job(job_id):
    job = jobs.get(job_id)
    if not job:
        return
    if job.get("status") == "ready":
        return
    if job.get("status") in {"failed", "expired"} and job.get("nzoId"):
        job["status"] = "queued"
        job["error"] = ""
        job["deadline"] = time.time() + MAX_WAIT_SECONDS
    elif job.get("status") in {"failed", "expired"}:
        return
    deadline = job.get("deadline", time.time() + MAX_WAIT_SECONDS)
    job["deadline"] = deadline
    if time.time() >= deadline:
        job["status"] = "expired"
        job["error"] = "Tracking expired. Select the release again to resume."
        return
    try:
        if not job.get("nzoId"):
            job["nzoId"] = find_nzo_id(job)
        if not job.get("nzoId"):
            return
        data = sab({"mode": "history", "nzo_ids": job["nzoId"], "limit": 10})
        slots = (data.get("history") or {}).get("slots") or []
        if not slots:
            queue = sab({"mode": "queue", "nzo_ids": job["nzoId"], "limit": 10})
            entries = (queue.get("queue") or {}).get("slots") or []
            if entries:
                slot = entries[0]
                job["status"] = text(slot.get("status"), 100).lower() or "downloading"
                job["progress"] = integer(slot.get("percentage"), 0)
            return
        slot = slots[0]
        state = text(slot.get("status"), 100).lower()
        job["status"] = state
        job["progress"] = 100 if state == "completed" else 99
        if state == "completed":
            folder = normalize_storage(slot, job["nzoId"])
            job["files"] = collect_files(folder, job["kind"])
            job["folder"] = str(folder)
            job["status"] = "ready"
            with state_lock:
                state_data = load_state()
                state_data["jobs"][job_id] = {key: value for key, value in job.items() if key != "files"}
                save_state(state_data)
            return
        if state in {"failed", "aborted"} or "fail" in state:
            raise BridgeError("SABnzbd could not complete this release: " + (text(slot.get("fail_message"), 400) or state), 409)
    except BridgeError as exc:
        job["status"] = "failed"
        job["error"] = exc.message
    except Exception as exc:
        job["status"] = "failed"
        job["error"] = "Unexpected bridge error: " + text(str(exc), 400)


def restore_jobs():
    with state_lock:
        saved = load_state()["jobs"]
    for job_id, saved_job in saved.items():
        if not isinstance(saved_job, dict):
            continue
        job = saved_job.copy()
        job["id"] = job_id
        job["createdAt"] = time.time()
        jobs[job_id] = job
        if job.get("status") == "ready":
            folder = Path(job.get("folder", ""))
            try:
                job["files"] = collect_files(folder, job["kind"])
            except (BridgeError, OSError, ValueError):
                job["status"] = "failed"
                job["error"] = "Completed files are no longer available. Search and download again."
        elif job.get("status") not in {"failed", "expired"}:
            track_job(job_id)


restore_jobs()


def retention_worker():
    while True:
        try:
            cleanup_expired_jobs()
        except Exception as exc:
            print("Retention cleanup skipped:", str(exc))
        time.sleep(3600)


if CLEANUP_AFTER_DAYS > 0:
    threading.Thread(target=retention_worker, daemon=True).start()


def cleanup_job(job_id, reason):
    """Delete only the exact bridge-owned completed job folder."""
    job = jobs.get(job_id)
    if not job or job.get("status") != "ready" or not job.get("folder"):
        return False
    with jobs_lock:
        folder = Path(job["folder"])
        if folder.name != "Cinder-" + job["releaseKey"] or not re.fullmatch(r"Cinder-[a-f0-9]{40}", folder.name):
            raise BridgeError("Cleanup refused: job folder is not owned by this bridge.", 409)
        try:
            resolved = folder.resolve(strict=True)
            resolved.relative_to(DOWNLOAD_ROOT)
            if resolved == DOWNLOAD_ROOT or not resolved.is_dir():
                raise ValueError("Invalid cleanup directory")
        except (OSError, ValueError) as exc:
            raise BridgeError("Cleanup refused: completed job folder is invalid.", 409) from exc
        shutil.rmtree(resolved)
        job["status"] = "deleted"
        job["deletedAt"] = time.time()
        job["deleteReason"] = reason
        job["files"] = []
        with state_lock:
            state = load_state()
            state["jobs"][job_id] = {key: value for key, value in job.items() if key != "files"}
            save_state(state)
        with tokens_lock:
            for token, grant in list(download_tokens.items()):
                if grant["jobId"] == job_id:
                    del download_tokens[token]
    return True


def cleanup_expired_jobs():
    if CLEANUP_AFTER_DAYS <= 0:
        return
    cutoff = time.time() - CLEANUP_AFTER_DAYS * 86400
    for job_id, job in list(jobs.items()):
        if job.get("status") == "ready" and job.get("createdAt", 0) <= cutoff:
            cleanup_job(job_id, "retention")


def ready_job(job_id):
    job = jobs.get(job_id)
    if not job or job.get("status") != "ready":
        raise BridgeError("This file is no longer ready. Resolve the release again.", 410)
    return job


def validate_download(token):
    with tokens_lock:
        grant = download_tokens.get(token)
        if not grant or grant["expires"] < time.time():
            raise BridgeError("Download link expired. Resolve the completed release again.", 403)
    job = ready_job(grant["jobId"])
    index = grant["index"]
    if index >= len(job["files"]):
        raise BridgeError("File not found.", 404)
    record = job["files"][index]
    try:
        path = Path(record["path"]).resolve(strict=True)
        path.relative_to(DOWNLOAD_ROOT)
        path.relative_to(Path(job["folder"]).resolve(strict=True))
    except (OSError, ValueError) as exc:
        raise BridgeError("File is outside its completed job folder or unavailable.", 403) from exc
    return record | {"path": path}


class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    server_version = "CinderUsenetBridge/1.1"

    def log_message(self, fmt, *args):
        # Never log query strings, API keys, or signed download URLs.
        print(f"{self.address_string()} {self.command} {self.path.split('?')[0]}")

    def send_json(self, data, status=200):
        raw = json.dumps(data, separators=(",", ":")).encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(raw)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.end_headers()
        self.wfile.write(raw)

    def authorized(self):
        header = self.headers.get("Authorization", "")
        query = urllib.parse.parse_qs(urllib.parse.urlsplit(self.path).query)
        supplied = header.removeprefix("Bearer ").strip() if header else query.get("key", [""])[0]
        return secrets.compare_digest(supplied, BRIDGE_API_KEY)

    def require_auth(self):
        require_bridge_config()
        if not self.authorized():
            self.send_response(401)
            self.send_header("WWW-Authenticate", "Bearer")
            self.send_header("Content-Length", "0")
            self.end_headers()
            return False
        return True

    def do_GET(self):
        try:
            parsed = urllib.parse.urlsplit(self.path)
            if parsed.path == "/health":
                self.send_json({"ok": True, "configured": bool(PROWLARR_API_KEY and SABNZBD_API_KEY and len(BRIDGE_API_KEY) >= 24)})
                return
            if parsed.path.startswith("/v1/file/"):
                self.serve_file(validate_download(parsed.path.removeprefix("/v1/file/")))
                return
            if not self.require_auth():
                return
            self.do_authenticated_get(parsed)
        except BridgeError as exc:
            self.send_json({"error": exc.message, "statusCode": exc.status}, exc.status)
        except (BrokenPipeError, ConnectionResetError):
            pass
        except Exception:
            self.send_json({"error": "Unexpected bridge error."}, 500)

    def do_authenticated_get(self, parsed):
        path = parsed.path
        params = urllib.parse.parse_qs(parsed.query)
        if path == "/v1/ping":
            self.send_json({"ok": True, "service": "usenet-bridge", "version": "1.2.2"})
            return
        if path == "/v1/status":
            self.send_json({"ok": True, "prowlarr": prowlarr("/api/v1/system/status", timeout=10), "sabnzbd": sab({"mode": "version"}, timeout=10)})
            return
        if path == "/v1/search":
            items = search_releases(params.get("query", [""])[0], params.get("page", [1])[0], params.get("kind", ["all"])[0])
            for item in items:
                item["url"] = "/v1/releases/" + item["id"] + "/download"
            self.send_json(items)
            return
        match = re.fullmatch(r"/v1/releases/([a-f0-9]{40})/download", path)
        if match:
            result = grab_and_queue(match.group(1), params.get("file", [None])[0])
            self.send_json(result, 202 if result["status"] != "ready" else 200)
            return
        match = re.fullmatch(r"/v1/jobs/([a-f0-9]{32})", path)
        if match:
            track_job(match.group(1))
            self.send_json(job_status(match.group(1)))
            return
        self.send_json({"error": "Not found"}, 404)

    def do_POST(self):
        try:
            if not self.require_auth():
                return
            match = re.fullmatch(r"/v1/jobs/([a-f0-9]{32})/acknowledge", urllib.parse.urlsplit(self.path).path)
            if not match:
                self.send_json({"error": "Not found"}, 404)
                return
            length = int(self.headers.get("Content-Length", "0"))
            if length > 1024:
                raise BridgeError("Acknowledgment body is too large.", 400)
            if length:
                self.rfile.read(length)
            job = jobs.get(match.group(1))
            if not job or job.get("status") not in {"ready", "deleted"}:
                raise BridgeError("Only completed downloads can be acknowledged.", 409)
            job["acknowledgedAt"] = time.time()
            deleted = cleanup_job(match.group(1), "download-acknowledged") if DELETE_AFTER_DOWNLOAD else False
            with state_lock:
                state = load_state()
                state["jobs"][match.group(1)] = {key: value for key, value in job.items() if key != "files"}
                save_state(state)
            self.send_json({"ok": True, "deleted": deleted})
        except BridgeError as exc:
            self.send_json({"error": exc.message, "statusCode": exc.status}, exc.status)
        except (BrokenPipeError, ConnectionResetError):
            pass
        except Exception:
            self.send_json({"error": "Unexpected bridge error."}, 500)

    def serve_file(self, record):
        self.send_response(200)
        self.send_header("Content-Type", record["mime"])
        self.send_header("Content-Length", str(record["size"]))
        self.send_header("Content-Disposition", "attachment; filename*=UTF-8''" + urllib.parse.quote(record["name"]))
        self.send_header("Cache-Control", "private, no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.end_headers()
        source = record["path"].open("rb")
        try:
            while chunk := source.read(1024 * 1024):
                self.wfile.write(chunk)
        finally:
            source.close()


if __name__ == "__main__":
    print(f"Cinder Usenet bridge listening on {HOST}:{PORT}")
    ThreadingHTTPServer((HOST, PORT), Handler).serve_forever()
