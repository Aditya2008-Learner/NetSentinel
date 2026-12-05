"""FastAPI application for Net Sentinel.

Network Intelligence. Threat Detection. Digital Forensics.
"""

import asyncio
import base64
import hashlib
import hmac
import io
import json
import logging
import os
import pathlib
import secrets
import sqlite3
import time
import uuid
from datetime import datetime, timezone
from typing import List, Literal, Optional, Annotated

from fastapi import FastAPI, File, Form, HTTPException, Query, Request, UploadFile, Depends, Header
from fastapi import status

# In-memory session store (replace with Redis in production)
# Maps token -> {user_id, email, org_id, role, created_at}
SESSION_STORE: dict = {}
SESSION_EXPIRY_SECONDS = 3600 * 24  # 24 hours

from fastapi import FastAPI, File, Form, HTTPException, Query, Request, UploadFile, Depends, Header
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse, Response
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates
from contextlib import asynccontextmanager
from starlette.background import BackgroundTask
from slowapi import Limiter, _rate_limit_exceeded_handler
from slowapi.util import get_remote_address
from slowapi.errors import RateLimitExceeded

from .services import analyze_logs, summarize, evaluate_threats_for_flows
from .database import get_db_connection, init_db
from .stego_service import (
    calculate_sha256,
    embed_secret_in_image,
    extract_secret_from_bytes,
    analyze_image_forensics_from_bytes,
)
from .demo_service import (
    get_demo_state,
    update_demo_state,
    reset_demo_state,
    get_demo_scenarios,
    get_demo_telemetry,
    get_demo_devices,
    get_demo_flows,
    get_demo_alerts,
    triage_demo_alert,
    get_demo_cases,
    get_demo_threat_intel,
    get_demo_system_health,
    get_demo_csv_text,
    get_demo_carrier_image,
    get_demo_stego_image,
    get_demo_baseline_files,
    generate_demo_pdf_report,
)

def _sanitize_filename(filename: Optional[str]) -> str:
    """Return a sanitized basename stripped of path traversal characters."""
    base = os.path.basename(filename or "file")
    # Remove any path traversal attempts
    clean = base.lstrip("/\\.")
    # Remove any remaining .. sequences
    import re
    clean = re.sub(r'\.\.+', '.', clean)
    # Allow only alphanumeric, dot, dash, underscore
    clean = re.sub(r'[^a-zA-Z0-9._-]', '_', clean)
    clean = clean.strip(".")
    return clean or "uploaded_file"

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s %(levelname)s %(name)s %(message)s",
)
logger = logging.getLogger("net_sentinel")

MAX_UPLOAD_BYTES = 15 * 1024 * 1024  # 15 MB
_CHUNK = 64 * 1024  # 64 KB read chunks

@asynccontextmanager
async def lifespan(app: FastAPI):
    init_db()
    _init_simulation_table()
    yield

limiter = Limiter(key_func=get_remote_address)
app = FastAPI(title="Net Sentinel", version="1.0.0", lifespan=lifespan)
app.state.limiter = limiter
app.add_exception_handler(RateLimitExceeded, _rate_limit_exceeded_handler)


async def _read_limited(file: UploadFile) -> bytes:
    """Read an upload in chunks; raise HTTP 413 if it exceeds MAX_UPLOAD_BYTES."""
    buf = io.BytesIO()
    total = 0
    while True:
        chunk = await file.read(_CHUNK)
        if not chunk:
            break
        total += len(chunk)
        if total > MAX_UPLOAD_BYTES:
            raise HTTPException(
                status_code=413,
                detail=f"Payload too large. Maximum allowed size is {MAX_UPLOAD_BYTES // (1024*1024)} MB.",
            )
        buf.write(chunk)
    return buf.getvalue()

cors_env = os.environ.get("CORS_ORIGINS", "").strip()
cors_origins = [o.strip() for o in cors_env.split(",") if o.strip()]
if not cors_origins:
    cors_origins = [
        "https://net-sentinel-zeta.vercel.app",
        "http://localhost:8000",
        "http://127.0.0.1:8000",
    ]

app.add_middleware(
    CORSMiddleware,
    allow_origins=cors_origins,
    allow_credentials=True,
    allow_methods=["GET", "POST", "DELETE", "OPTIONS"],
    allow_headers=["*"],
)


@app.middleware("http")
async def _log_requests(request: Request, call_next):
    start = time.perf_counter()
    response = await call_next(request)
    elapsed_ms = round((time.perf_counter() - start) * 1000, 1)
    logger.info(
        "method=%s path=%s status=%s latency_ms=%s",
        request.method,
        request.url.path,
        response.status_code,
        elapsed_ms,
    )
    # Add defense-in-depth security headers
    response.headers["X-Content-Type-Options"] = "nosniff"
    response.headers["X-Frame-Options"] = "DENY"
    response.headers["Referrer-Policy"] = "strict-origin-when-cross-origin"
    response.headers["Permissions-Policy"] = "geolocation=(), microphone=(), camera=()"
    if "Content-Security-Policy" not in response.headers:
        response.headers["Content-Security-Policy"] = (
            "default-src 'self'; "
            "script-src 'self'; "
            "style-src 'self' 'unsafe-inline' https://cdnjs.cloudflare.com https://fonts.googleapis.com; "
            "font-src 'self' https://cdnjs.cloudflare.com https://fonts.gstatic.com; "
            "img-src 'self' data: blob:; "
            "connect-src 'self'; "
            "frame-ancestors 'none'; "
            "base-uri 'self'; "
            "object-src 'none';"
        )
    return response


BASE_DIR = pathlib.Path(__file__).resolve().parent.parent
STATIC_DIR = BASE_DIR / "static"
TEMPLATES_DIR = BASE_DIR / "templates"
app.mount("/static", StaticFiles(directory=str(STATIC_DIR)), name="static")
templates = Jinja2Templates(directory=str(TEMPLATES_DIR))
if os.environ.get("VERCEL") or os.environ.get("AWS_LAMBDA_FUNCTION_NAME"):
    UPLOAD_DIR = pathlib.Path("/tmp/uploads")
else:
    UPLOAD_DIR = BASE_DIR / "data" / "uploads"
UPLOAD_DIR.mkdir(parents=True, exist_ok=True)


@app.get("/healthz")
async def healthz():
    """Health probe: verifies DB connectivity and returns uptime metadata."""
    db_ok = False
    try:
        conn = get_db_connection()
        try:
            conn.execute("SELECT 1")
            db_ok = True
        finally:
            conn.close()
    except Exception as exc:
        logger.warning("Health check DB failure: %s", exc)

    return {
        "status": "ok" if db_ok else "degraded",
        "db": "connected" if db_ok else "unreachable",
        "timestamp": datetime.utcnow().isoformat(),
    }


@app.get("/api/health")
async def api_health():
    """Health check probe returning service health and collector status."""
    return {
        "status": "healthy",
        "service": "NetSentinel",
        "version": "2.1",
        "timestamp": datetime.now(timezone.utc).isoformat(),
    }


@app.get("/google6c70fb81a1f430ae.html")
async def google_site_verification():
    """Google Search Console verification file."""
    path = STATIC_DIR / "google6c70fb81a1f430ae.html"
    if not path.is_file():
        raise HTTPException(status_code=404, detail="Not found")
    return FileResponse(path, media_type="text/html")


@app.get("/", response_class=HTMLResponse)
async def landing_page(request: Request):
    template_name = "landing.html" if (TEMPLATES_DIR / "landing.html").is_file() else "index.html"
    return templates.TemplateResponse(
        request,
        template_name,
        {},
        headers={"Cache-Control": "no-cache, must-revalidate"},
    )


@app.get("/dashboard", response_class=HTMLResponse)
async def dashboard_spa(request: Request):
    return templates.TemplateResponse(
        request,
        "index.html",
        {},
        headers={"Cache-Control": "no-cache, must-revalidate"},
    )


@app.get("/api/overview")
async def api_overview():
    """Get overview statistics for the dashboard."""
    conn = get_db_connection()
    try:
        cursor = conn.cursor()
        cursor.execute("SELECT COUNT(*) FROM investigations")
        inv_count = cursor.fetchone()[0]
        cursor.execute("SELECT COUNT(*) FROM devices")
        device_count = cursor.fetchone()[0]
        cursor.execute("SELECT COUNT(*) FROM integrity_baselines")
        baseline_count = cursor.fetchone()[0]
        cursor.execute("SELECT * FROM investigations ORDER BY created_at DESC LIMIT 5")
        recent_investigations = [dict(row) for row in cursor.fetchall()]
    finally:
        conn.close()

    return {
        "investigations_count": inv_count,
        "devices_count": device_count,
        "integrity_baselines_count": baseline_count,
        "recent_investigations": recent_investigations,
        "monitoring_status": "Demo Mode Active (Live Agent Disconnected)",
        "system_health": "Optimal",
    }


# --- Network Security & Logs API ---
@app.post("/upload", response_model=List[dict])
async def upload_log(file: UploadFile = File(...)):
    """Accept a CSV file, analyze its contents and return suspicious events."""
    if not file.filename or not file.filename.lower().endswith(".csv"):
        raise HTTPException(status_code=400, detail="Only CSV files are accepted for analysis")
    try:
        content = await _read_limited(file)
        try:
            text = content.decode("utf-8-sig")
        except UnicodeDecodeError:
            raise HTTPException(status_code=400, detail="CSV file encoding must be valid UTF-8")
        return await asyncio.to_thread(analyze_logs, text)
    except HTTPException:
        raise
    except ValueError as err:
        raise HTTPException(status_code=400, detail="Invalid CSV format or data. Please check file contents.")
    except Exception as exc:
        logger.error("Analysis error: %s", exc, exc_info=True)
        raise HTTPException(status_code=500, detail="Internal server error. Please try again later.")


@app.post("/upload-dash", response_class=HTMLResponse)
async def upload_dash(request: Request, file: UploadFile = File(...)):
    """Accept CSV via form, analyze, and render results directly in HTML."""
    if not file.filename or not file.filename.lower().endswith(".csv"):
        return templates.TemplateResponse(
            request,
            "index.html",
            {"events": [], "summary": None, "error": "Only CSV files are accepted for analysis."},
            status_code=400,
        )
    try:
        content = await _read_limited(file)
        try:
            text = content.decode("utf-8-sig")
        except UnicodeDecodeError:
            raise HTTPException(status_code=400, detail="CSV file encoding must be valid UTF-8")
        lines = [line for line in text.splitlines() if line.strip()]
        total_rows = max(0, len(lines) - 1)
        events = await asyncio.to_thread(analyze_logs, text)
        summary = await asyncio.to_thread(summarize, events, getattr(events, "total_rows", total_rows))
    except HTTPException as exc:
        return templates.TemplateResponse(
            request,
            "index.html",
            {"events": [], "summary": None, "error": exc.detail},
            status_code=exc.status_code,
        )
    except Exception as exc:
        return templates.TemplateResponse(
            request,
            "index.html",
            {"events": [], "summary": None, "error": str(exc)},
            status_code=500,
        )
    return templates.TemplateResponse(request, "index.html", {"events": events, "summary": summary})


@app.post("/api/network/analyze", response_model=dict)
@limiter.limit("20/minute")
async def api_analyze_network_logs(request: Request, file: UploadFile = File(...)):
    """Upload and analyze network connection logs CSV."""
    if not file.filename:
        raise HTTPException(status_code=400, detail="Filename is required. Please upload a CSV file.")
    if not file.filename.lower().endswith(".csv"):
        raise HTTPException(status_code=400, detail="Only CSV files are accepted for network analysis (filename must end with .csv)")
    try:
        content = await _read_limited(file)
        if not content.strip():
            raise HTTPException(status_code=400, detail="Uploaded CSV file is empty. Please upload a file containing connection logs.")
        try:
            text = content.decode("utf-8-sig")
        except UnicodeDecodeError:
            raise HTTPException(status_code=400, detail="CSV file encoding must be valid UTF-8")
        # Count non-empty data rows (minus header)
        lines = [line for line in text.splitlines() if line.strip()]
        total_rows = max(0, len(lines) - 1)
        events = await asyncio.to_thread(analyze_logs, text)
        total_rows = getattr(events, "total_rows", total_rows)
        summary = await asyncio.to_thread(summarize, events, total_rows)
        safe_name = _sanitize_filename(file.filename)
        threat_count = summary.get("total_threats", summary.get("total", 0))
        threat_breakdown = summary.get("breakdown", summary.get("by_severity", {}))
        summary.setdefault("total_threats", threat_count)
        summary.setdefault("breakdown", threat_breakdown)
        details_str = json.dumps({
            "total_records": total_rows,
            "threat_count": summary.get("total_threats", 0),
            "threat_breakdown": summary.get("breakdown", {}),
        })
        conn = get_db_connection()
        try:
            cursor = conn.cursor()
            cursor.execute(
                """
                INSERT INTO analysis_history (filename, operation_type, status, details, timestamp)
                VALUES (?, ?, ?, ?, CURRENT_TIMESTAMP)
                """,
                (safe_name, "Network Log Analysis", "Completed", details_str),
            )
            conn.commit()
        finally:
            conn.close()
        return {"events": events, "summary": summary}
    except HTTPException:
        raise
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc))
    except Exception as exc:
        logger.error("Analysis error: %s", exc, exc_info=True)
        raise HTTPException(status_code=500, detail="Internal server error. Please try again later.")


@app.get("/api/network/history")
async def api_get_network_history(limit: int = 20):
    limit = max(1, min(limit, 200))
    conn = get_db_connection()
    try:
        cursor = conn.cursor()
        cursor.execute("SELECT * FROM analysis_history ORDER BY id DESC LIMIT ?", (limit,))
        records = []
        for row in cursor.fetchall():
            item = dict(row)
            if item.get("details"):
                try:
                    item["details"] = json.loads(item["details"])
                except (ValueError, TypeError):
                    pass
            records.append(item)
    finally:
        conn.close()
    return records


@app.get("/api/network/sample")
async def api_get_sample_csv():
    """Return sample network connection logs for testing."""
    sample_path = BASE_DIR / "data" / "sample.csv"
    if not sample_path.is_file():
        raise HTTPException(status_code=404, detail="Sample data not found")
    return FileResponse(sample_path, media_type="text/csv", filename="sample.csv")


# --- Investigations API ---
@app.get("/api/investigations")
async def api_get_investigations():
    conn = get_db_connection()
    try:
        cursor = conn.cursor()
        cursor.execute("SELECT * FROM investigations ORDER BY created_at DESC")
        rows = [dict(row) for row in cursor.fetchall()]
    finally:
        conn.close()
    return rows


@app.post("/api/investigations")
async def api_create_investigation(
    title: str = Form(...),
    description: Optional[str] = Form(None),
    case_ref: Optional[str] = Form(None),
):
    clean_title = (title or "").strip()
    if not clean_title:
        raise HTTPException(status_code=400, detail="Investigation title cannot be empty")
    if len(clean_title) > 250:
        raise HTTPException(status_code=400, detail="Investigation title too long (max 250 characters)")

    inv_id = f"INV-{int(datetime.utcnow().timestamp())}-{uuid.uuid4().hex[:6]}"
    conn = get_db_connection()
    try:
        cursor = conn.cursor()
        cursor.execute(
            """
            INSERT INTO investigations (id, title, description, case_ref, status)
            VALUES (?, ?, ?, ?, 'Open')
            """,
            (inv_id, clean_title, description, case_ref),
        )
        cursor.execute(
            """
            INSERT INTO incident_cases (case_id, title, status, owner, summary)
            VALUES (?, ?, 'Open', 'Lead Investigator', ?)
            """,
            (inv_id, clean_title, description),
        )
        cursor.execute(
            """
            INSERT INTO incident_timeline (case_id, actor, action, artifact_ref)
            VALUES (?, ?, ?, ?)
            """,
            (inv_id, "Investigator", f"Investigation case {inv_id} created: {clean_title}", case_ref),
        )
        conn.commit()
    finally:
        conn.close()
    return {"id": inv_id, "title": clean_title, "status": "Open", "message": "Investigation created successfully"}


@app.get("/api/devices")
async def api_get_devices():
    conn = get_db_connection()
    try:
        cursor = conn.cursor()
        cursor.execute("SELECT * FROM devices ORDER BY last_seen DESC")
        devices = [dict(row) for row in cursor.fetchall()]
    finally:
        conn.close()
    return devices


@app.post("/api/devices")
async def api_create_device(
    hostname: str = Form(...),
    ip_address: str = Form(...),
    mac_address: Optional[str] = Form(None),
    status: Optional[str] = Form("Active"),
    observation_source: Optional[str] = Form("Manual Entry"),
):
    import re
    clean_hostname = (hostname or "").strip()
    clean_ip = (ip_address or "").strip()
    clean_mac = (mac_address or "").strip() if mac_address else None
    clean_status = (status or "").strip() or "Active"
    clean_source = (observation_source or "").strip() or "Manual Entry"

    if not clean_hostname:
        raise HTTPException(status_code=400, detail="Hostname cannot be empty")
    if not clean_ip:
        raise HTTPException(status_code=400, detail="IP address cannot be empty")
    # Validate IP address format
    ip_pattern = r'^((25[0-5]|2[0-4][0-9]|[01]?[0-9][0-9]?)\.){3}(25[0-5]|2[0-4][0-9]|[01]?[0-9][0-9]?)$'
    if not re.match(ip_pattern, clean_ip):
        raise HTTPException(status_code=400, detail="Invalid IP address format")
    if len(clean_hostname) > 255:
        raise HTTPException(status_code=400, detail="Hostname too long (max 255 characters)")
    if len(clean_ip) > 100:
        raise HTTPException(status_code=400, detail="IP address too long (max 100 characters)")
    if clean_mac and len(clean_mac) > 100:
        raise HTTPException(status_code=400, detail="MAC address too long (max 100 characters)")
    if len(clean_status) > 50:
        raise HTTPException(status_code=400, detail="Status too long (max 50 characters)")
    if len(clean_source) > 100:
        raise HTTPException(status_code=400, detail="Observation source too long (max 100 characters)")

    device_id = f"DEV-{int(datetime.utcnow().timestamp())}-{uuid.uuid4().hex[:4]}"
    conn = get_db_connection()
    try:
        cursor = conn.cursor()
        cursor.execute(
            """
            INSERT INTO devices (id, ip_address, mac_address, hostname, status, observation_source, first_seen, last_seen)
            VALUES (?, ?, ?, ?, ?, ?, CURRENT_TIMESTAMP, CURRENT_TIMESTAMP)
            """,
            (device_id, clean_ip, clean_mac, clean_hostname, clean_status, clean_source),
        )
        conn.commit()
        cursor.execute("SELECT * FROM devices WHERE id = ?", (device_id,))
        created_device = dict(cursor.fetchone())
    finally:
        conn.close()
    return created_device


@app.get("/api/devices/{device_id}/inspection")
async def api_inspect_device(device_id: str):
    clean_id = (device_id or "").strip()
    conn = get_db_connection()
    try:
        cursor = conn.cursor()
        cursor.execute("SELECT * FROM devices WHERE id = ?", (clean_id,))
        row = cursor.fetchone()
        if not row:
            raise HTTPException(status_code=404, detail="Device not found")
        dev = dict(row)
        ip = dev.get("ip_address")

        # Query real traffic stats associated with this device IP from live_flows
        cursor.execute(
            """
            SELECT 
                COUNT(*) as total_flows,
                COALESCE(SUM(packets), 0) as total_packets,
                COALESCE(SUM(bytes), 0) as total_bytes
            FROM live_flows 
            WHERE src_ip = ? OR dst_ip = ?
            """,
            (ip, ip)
        )
        traffic_stats = dict(cursor.fetchone() or {"total_flows": 0, "total_packets": 0, "total_bytes": 0})

        # Query recent connection events touching this device
        cursor.execute(
            """
            SELECT id, timestamp, src_ip, dst_ip, src_port, dst_port, protocol, bytes 
            FROM live_flows 
            WHERE src_ip = ? OR dst_ip = ? 
            ORDER BY id DESC LIMIT 15
            """,
            (ip, ip)
        )
        recent_events = [dict(r) for r in cursor.fetchall()]

        # Query associated security alerts touching this device
        cursor.execute(
            """
            SELECT alert_id, rule_id, title, severity, confidence, detected_at, status 
            FROM security_alerts 
            WHERE source_ip = ? OR dest_ip = ? 
            ORDER BY detected_at DESC LIMIT 10
            """,
            (ip, ip)
        )
        associated_alerts = [dict(r) for r in cursor.fetchall()]

        return {
            "device": dev,
            "traffic_stats": traffic_stats,
            "recent_events": recent_events,
            "associated_alerts": associated_alerts
        }
    finally:
        conn.close()


@app.delete("/api/devices/{device_id}")
async def api_delete_device(device_id: str):
    clean_id = (device_id or "").strip()
    if not clean_id:
        raise HTTPException(status_code=404, detail="Device not found")
    conn = get_db_connection()
    try:
        cursor = conn.cursor()
        cursor.execute("SELECT id FROM devices WHERE id = ?", (clean_id,))
        if not cursor.fetchone():
            raise HTTPException(status_code=404, detail="Device not found")
        cursor.execute("DELETE FROM devices WHERE id = ?", (clean_id,))
        conn.commit()
    finally:
        conn.close()
    return {"success": True, "message": "Device removed successfully"}


@app.get("/api/search")
async def api_search(q: str = Query("", alias="q")):
    clean_q = (q or "").strip()
    if not clean_q:
        return {
            "query": clean_q,
            "total_results": 0,
            "results": {
                "investigations": [],
                "devices": [],
                "integrity_baselines": [],
                "analysis_history": [],
                "security_alerts": [],
                "incident_cases": [],
            },
        }

    pattern = f"%{clean_q}%"
    conn = get_db_connection()
    try:
        cursor = conn.cursor()

        cursor.execute(
            """
            SELECT * FROM investigations
            WHERE title LIKE ? OR description LIKE ? OR case_ref LIKE ? OR findings_summary LIKE ?
            ORDER BY created_at DESC LIMIT 20
            """,
            (pattern, pattern, pattern, pattern),
        )
        investigations = [dict(row) for row in cursor.fetchall()]

        cursor.execute(
            """
            SELECT * FROM devices
            WHERE hostname LIKE ? OR ip_address LIKE ? OR mac_address LIKE ? OR observation_source LIKE ?
            ORDER BY last_seen DESC LIMIT 20
            """,
            (pattern, pattern, pattern, pattern),
        )
        devices = [dict(row) for row in cursor.fetchall()]

        cursor.execute(
            """
            SELECT * FROM integrity_baselines
            WHERE filename LIKE ? OR sha256 LIKE ? OR notes LIKE ?
            ORDER BY recorded_at DESC LIMIT 20
            """,
            (pattern, pattern, pattern),
        )
        integrity_baselines = [dict(row) for row in cursor.fetchall()]

        cursor.execute(
            """
            SELECT * FROM analysis_history
            WHERE filename LIKE ? OR operation_type LIKE ? OR details LIKE ?
            ORDER BY id DESC LIMIT 20
            """,
            (pattern, pattern, pattern),
        )
        analysis_history = [dict(row) for row in cursor.fetchall()]

        cursor.execute(
            """
            SELECT * FROM security_alerts
            WHERE title LIKE ? OR source_ip LIKE ? OR rule_id LIKE ? OR alert_id LIKE ?
            ORDER BY detected_at DESC LIMIT 20
            """,
            (pattern, pattern, pattern, pattern)
        )
        security_alerts = [dict(row) for row in cursor.fetchall()]

        cursor.execute(
            """
            SELECT * FROM incident_cases
            WHERE title LIKE ? OR summary LIKE ? OR case_id LIKE ?
            ORDER BY updated_at DESC LIMIT 20
            """,
            (pattern, pattern, pattern)
        )
        incident_cases = [dict(row) for row in cursor.fetchall()]

        total_results = (
            len(investigations)
            + len(devices)
            + len(integrity_baselines)
            + len(analysis_history)
            + len(security_alerts)
            + len(incident_cases)
        )

        return {
            "query": clean_q,
            "total_results": total_results,
            "results": {
                "investigations": investigations,
                "devices": devices,
                "integrity_baselines": integrity_baselines,
                "analysis_history": analysis_history,
                "security_alerts": security_alerts,
                "incident_cases": incident_cases,
            },
        }
    finally:
        conn.close()


# --- Steganography Lab API ---
@app.post("/api/stego/embed")
@limiter.limit("10/minute")
async def api_embed_secret(
    request: Request,
    file: UploadFile = File(...),
    secret: str = Form(...),
):
    # Validate secret length to prevent DoS
    if not secret:
        raise HTTPException(status_code=400, detail="Secret cannot be empty")
    if len(secret.encode('utf-8')) > 5000:
        raise HTTPException(status_code=400, detail="Secret too large. Maximum 5000 bytes.")
    safe_name = _sanitize_filename(file.filename)
    file_bytes = await _read_limited(file)
    unique_id = uuid.uuid4().hex[:12]
    file_path = (UPLOAD_DIR / f"upload_{unique_id}_{safe_name}").resolve()
    if not str(file_path).startswith(str(UPLOAD_DIR.resolve())):
        raise HTTPException(status_code=400, detail="Invalid filename")

    encoded_id = uuid.uuid4().hex[:8]
    out_name = f"encoded_{encoded_id}_{safe_name.rsplit('.', 1)[0]}.png"
    output_path = (UPLOAD_DIR / out_name).resolve()
    if not str(output_path).startswith(str(UPLOAD_DIR.resolve())):
        raise HTTPException(status_code=400, detail="Invalid output path")

    with open(file_path, "wb") as f:
        f.write(file_bytes)

    try:
        success, msg = await asyncio.to_thread(embed_secret_in_image, str(file_path), secret, str(output_path))
        if not success:
            raise HTTPException(status_code=400, detail=msg)

        # Read the encoded output image as base64 so client can download it directly in-memory,
        # completely solving multi-instance serverless ephemeral /tmp storage isolation.
        with open(output_path, "rb") as out_fp:
            encoded_bytes = out_fp.read()
        image_data = f"data:image/png;base64,{base64.b64encode(encoded_bytes).decode('ascii')}"

        return {
            "success": True,
            "message": msg,
            "filename": output_path.name,
            "download_url": f"/api/stego/download/{output_path.name}",
            "image_data": image_data,
        }
    finally:
        try:
            file_path.unlink(missing_ok=True)
        except Exception:
            pass
        # Sweep temporary stego files older than 10 minutes to prevent disk exhaustion
        try:
            now_ts = time.time()
            for old_file in UPLOAD_DIR.glob("encoded_*.png"):
                if now_ts - old_file.stat().st_mtime > 600:
                    old_file.unlink(missing_ok=True)
            for old_tmp in UPLOAD_DIR.glob("upload_*.tmp"):
                if now_ts - old_tmp.stat().st_mtime > 600:
                    old_tmp.unlink(missing_ok=True)
        except Exception:
            pass


@app.get("/api/stego/download/{filename}")
async def api_download_stego(filename: str):
    safe_name = _sanitize_filename(filename)
    file_path = (UPLOAD_DIR / safe_name).resolve()
    if not str(file_path).startswith(str(UPLOAD_DIR.resolve())) or not file_path.is_file():
        raise HTTPException(status_code=404, detail="File not found")
    return FileResponse(
        file_path,
        media_type="image/png",
        filename=safe_name,
        background=BackgroundTask(lambda: file_path.unlink(missing_ok=True))
    )


@app.post("/api/stego/extract")
@limiter.limit("30/minute")
async def api_extract_secret(request: Request, file: UploadFile = File(...)):
    safe_name = _sanitize_filename(file.filename)
    file_bytes = await _read_limited(file)
    try:
        success, result = await asyncio.to_thread(extract_secret_from_bytes, file_bytes)
        if not success:
            raise HTTPException(status_code=400, detail=result)
        return {"success": True, "secret": result}
    except HTTPException:
        raise
    except Exception as exc:
        raise HTTPException(status_code=400, detail=str(exc))


# --- Image Forensics API ---
@app.post("/api/forensics/analyze")
async def api_forensics_analyze(file: UploadFile = File(...)):
    safe_name = _sanitize_filename(file.filename)
    file_bytes = await _read_limited(file)
    try:
        analysis = await asyncio.to_thread(analyze_image_forensics_from_bytes, file_bytes, safe_name)
        if "error" in analysis:
            raise HTTPException(status_code=400, detail=analysis["error"])
        return analysis
    except HTTPException:
        raise
    except Exception as exc:
        raise HTTPException(status_code=400, detail=str(exc))


# --- Live Collector Ingestion API ---
COLLECTOR_API_KEY = os.environ.get("NET_SENTINEL_API_KEY", "ns-live-collector-secure-key-2026")

def verify_collector_key(x_collector_key: Optional[str] = Header(None)):
    if not x_collector_key or not hmac.compare_digest(x_collector_key, COLLECTOR_API_KEY):
        raise HTTPException(status_code=401, detail="Invalid or missing collector API key")
    return x_collector_key


@app.post("/api/collector/events")
@limiter.limit("60/minute")
async def api_collector_events(request: Request, payload: dict, api_key: str = Depends(verify_collector_key)):
    """Ingest batch flow telemetry from authorized Windows Live Network Collector."""
    events = payload.get("events", [])
    if not isinstance(events, list):
        raise HTTPException(status_code=400, detail="Invalid payload: 'events' list expected")

    if len(events) > 1000:
        raise HTTPException(status_code=400, detail="Batch size exceeds maximum limit of 1000 events")

    conn = get_db_connection()
    try:
        cursor = conn.cursor()
        total_packets = 0
        total_bytes = 0
        last_iface = "Unknown"

        for ev in events:
            if not isinstance(ev, dict):
                continue
            ts = ev.get("timestamp") or datetime.utcnow().isoformat()
            src_ip = str(ev.get("src_ip", "0.0.0.0")).strip()
            dst_ip = str(ev.get("dst_ip", "0.0.0.0")).strip()
            src_port = int(ev.get("src_port", 0))
            dst_port = int(ev.get("dst_port", 0))
            protocol = str(ev.get("protocol", "OTHER")).strip()
            packets = int(ev.get("packets", 1))
            b_count = int(ev.get("bytes", 0))
            first_seen = ev.get("first_seen") or ts
            last_seen = ev.get("last_seen") or ts
            last_iface = ev.get("interface") or last_iface

            total_packets += packets
            total_bytes += b_count

            cursor.execute(
                """
                INSERT INTO live_flows (timestamp, src_ip, dst_ip, src_port, dst_port, protocol, packets, bytes, first_seen, last_seen)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (ts, src_ip, dst_ip, src_port, dst_port, protocol, packets, b_count, first_seen, last_seen)
            )

        # Update collector status
        cursor.execute(
            """
            UPDATE collector_status
            SET status = 'LIVE', interface = ?, last_heartbeat = CURRENT_TIMESTAMP,
                packets_observed = packets_observed + ?, bytes_observed = bytes_observed + ?
            WHERE id = 1
            """,
            (last_iface, total_packets, total_bytes)
        )
        cursor.execute("DELETE FROM live_flows WHERE received_at < datetime('now', '-24 hours')")
        conn.commit()

        # Evaluate threat heuristics
        try:
            evaluate_threats_for_flows(conn, events)
        except Exception as th_err:
            logger.warning("Threat evaluation error: %s", th_err)
    except HTTPException:
        raise
    except Exception as exc:
        logger.error("Collector ingestion error: %s", exc, exc_info=True)
        raise HTTPException(status_code=500, detail="Internal server error during event ingestion.")
    finally:
        conn.close()

    return {"success": True, "processed": len(events)}


@app.get("/api/collector/status")
async def api_collector_status():
    """Return live collector connection status, aggregated counts, and recent flows."""
    conn = get_db_connection()
    try:
        cursor = conn.cursor()
        cursor.execute("SELECT * FROM collector_status WHERE id = 1")
        row = cursor.fetchone()
        status_data = dict(row) if row else {"status": "DISCONNECTED", "interface": "None", "packets_observed": 0, "bytes_observed": 0}

        # Dynamic heartbeat evaluation: if last heartbeat is older than 15s, mark as DISCONNECTED
        if row and row["last_heartbeat"]:
            try:
                hb_str = str(row["last_heartbeat"]).replace("T", " ").split(".")[0]
                hb_dt = datetime.strptime(hb_str, "%Y-%m-%d %H:%M:%S")
                if (datetime.utcnow() - hb_dt).total_seconds() > 15:
                    status_data["status"] = "DISCONNECTED"
            except Exception as hb_err:
                logger.warning("Heartbeat parsing error: %s", hb_err)

        cursor.execute("SELECT * FROM live_flows ORDER BY id DESC LIMIT 50")
        flows = [dict(r) for r in cursor.fetchall()]

        # Compute top source IPs, destination IPs, and protocol distribution
        cursor.execute("SELECT src_ip, SUM(packets) as total_packets FROM live_flows GROUP BY src_ip ORDER BY total_packets DESC LIMIT 5")
        top_sources = [dict(r) for r in cursor.fetchall()]

        cursor.execute("SELECT dst_ip, SUM(packets) as total_packets FROM live_flows GROUP BY dst_ip ORDER BY total_packets DESC LIMIT 5")
        top_destinations = [dict(r) for r in cursor.fetchall()]

        cursor.execute("SELECT protocol, COUNT(*) as count FROM live_flows GROUP BY protocol ORDER BY count DESC")
        protocols = [dict(r) for r in cursor.fetchall()]
    finally:
        conn.close()

    return {
        "collector": status_data,
        "flows": flows,
        "top_sources": top_sources,
        "top_destinations": top_destinations,
        "protocols": protocols
    }
@app.post("/api/integrity/verify")
async def api_integrity_verify(
    file: UploadFile = File(...),
    reference_hash: Optional[str] = Form(None),
):
    safe_name = _sanitize_filename(file.filename)
    file_bytes = await _read_limited(file)
    current_hash = calculate_sha256(file_bytes)

    conn = get_db_connection()
    try:
        cursor = conn.cursor()
        cursor.execute(
            "SELECT * FROM integrity_baselines WHERE filename = ? ORDER BY recorded_at DESC LIMIT 1",
            (safe_name,),
        )
        existing = cursor.fetchone()
    finally:
        conn.close()

    baseline = existing is not None
    baseline_hash = existing["sha256"] if baseline else None
    match = None

    if baseline:
        match = (current_hash.lower() == baseline_hash.lower())

    if reference_hash and reference_hash.strip():
        ref_match = (current_hash.lower() == reference_hash.strip().lower())
        match = ref_match if match is None else (match and ref_match)

    has_ref = bool(reference_hash and reference_hash.strip())
    status = "VERIFIED" if match else ("TAMPERED_OR_MISMATCH" if (baseline or has_ref) else "UNREGISTERED")

    return {
        "filename": safe_name,
        "current_sha256": current_hash,
        "reference_hash": reference_hash,
        "baseline_hash": baseline_hash if baseline else None,
        "match": match,
        "file_size": len(file_bytes),
        "status": status,
    }


@app.post("/api/integrity/register")
async def api_integrity_register(
    file: Optional[UploadFile] = File(None),
    filename: Optional[str] = Form(None),
    sha256: Optional[str] = Form(None),
    notes: Optional[str] = Form("Registered baseline"),
):
    if file and file.filename:
        safe_name = _sanitize_filename(file.filename)
        file_bytes = await _read_limited(file)
        hash_val = calculate_sha256(file_bytes)
        file_size = len(file_bytes)
    elif filename and filename.strip() and sha256 and sha256.strip():
        safe_name = _sanitize_filename(filename)
        clean_hash = sha256.strip().lower()
        if len(clean_hash) != 64 or not all(c in "0123456789abcdef" for c in clean_hash):
            raise HTTPException(status_code=400, detail="Invalid SHA-256 hash format. 64 hexadecimal characters expected.")
        current_hash = clean_hash
        hash_val = clean_hash
        file_size = 0
    else:
        raise HTTPException(
            status_code=400,
            detail="Either a file upload or both filename and sha256 must be provided.",
        )

    unique_id = f"HASH-{int(datetime.utcnow().timestamp())}-{uuid.uuid4().hex[:6]}"
    conn = get_db_connection()
    try:
        cursor = conn.cursor()
        cursor.execute(
            """
            INSERT INTO integrity_baselines (id, filename, sha256, file_size, notes)
            VALUES (?, ?, ?, ?, ?)
            """,
            (
                unique_id,
                safe_name,
                hash_val,
                file_size,
                notes or "Registered baseline",
            ),
        )
        conn.commit()
    finally:
        conn.close()

    return {
        "success": True,
        "id": unique_id,
        "filename": safe_name,
        "sha256": hash_val,
    }


# --- Reports Export API ---
@app.get("/api/reports/export")
async def api_export_report():
    conn = get_db_connection()
    try:
        cursor = conn.cursor()
        cursor.execute("SELECT * FROM investigations")
        investigations = [dict(row) for row in cursor.fetchall()]
        cursor.execute("SELECT * FROM devices")
        devices = [dict(row) for row in cursor.fetchall()]
    finally:
        conn.close()

    return {
        "report_title": "Net Sentinel Security & Forensics Investigation Report",
        "generated_at": datetime.utcnow().isoformat(),
        "investigations": investigations,
        "devices": devices,
        "caveats": "Generated automatically in Demo / Investigation mode. Findings are based on observed metadata and heuristic indicators.",
    }


# --- Telemetry & Simulation API ---
# Simulation state is persisted in the DB to survive multi-worker restarts.
_SIMULATION_TABLE_DDL = """
CREATE TABLE IF NOT EXISTS simulation_state (
    key TEXT PRIMARY KEY,
    value TEXT
)
"""


def _init_simulation_table() -> None:
    conn = get_db_connection()
    try:
        conn.execute(_SIMULATION_TABLE_DDL)
        conn.commit()
    finally:
        conn.close()


def _get_simulation() -> dict:
    conn = get_db_connection()
    try:
        try:
            cursor = conn.execute("SELECT key, value FROM simulation_state")
        except sqlite3.OperationalError:
            conn.execute(_SIMULATION_TABLE_DDL)
            conn.commit()
            cursor = conn.execute("SELECT key, value FROM simulation_state")
        rows = {r[0]: r[1] for r in cursor.fetchall()}
    finally:
        conn.close()
    return {
        "scenario": rows.get("scenario"),
        "active": rows.get("active") == "1",
        "start_time": rows.get("start_time"),
    }


def _set_simulation(scenario: Optional[str], active: bool, start_time: Optional[str]) -> None:
    conn = get_db_connection()
    try:
        conn.execute(_SIMULATION_TABLE_DDL)
        for key, value in [
            ("scenario", scenario or ""),
            ("active", "1" if active else "0"),
            ("start_time", start_time or ""),
        ]:
            conn.execute(
                "INSERT OR REPLACE INTO simulation_state (key, value) VALUES (?, ?)",
                (key, value),
            )
        conn.commit()
    finally:
        conn.close()


@app.post("/api/telemetry/simulate")
async def api_telemetry_simulate(scenario: str = Form(...)):
    """Start or stop a safe, simulated security incident scenario."""
    valid = {"spike", "portscan", "bruteforce", "reset"}
    if scenario not in valid:
        raise HTTPException(status_code=400, detail="Invalid attack scenario")

    if scenario == "reset":
        await asyncio.to_thread(_set_simulation, None, False, None)
        return {"success": True, "message": "Simulation reset to baseline."}

    start_time = datetime.utcnow().isoformat()
    await asyncio.to_thread(_set_simulation, scenario, True, start_time)

    simulated_events: list = []
    if scenario == "spike":
        simulated_events = [
            {
                "timestamp": datetime.utcnow().strftime("%H:%M:%S"),
                "severity": "warning",
                "rule_id": "NET-RULE-SPIKE",
                "src_ip": "192.0.2.50",
                "dst_ip": "192.168.1.1",
                "observed_label": "High Bandwidth Data Burst (850 Mbps)",
                "recommended_action": "Inspect egress routes for data exfiltration.",
            }
        ]
    elif scenario == "portscan":
        simulated_events = [
            {
                "timestamp": datetime.utcnow().strftime("%H:%M:%S"),
                "severity": "danger",
                "rule_id": "NET-RULE-PORT-SCAN",
                "src_ip": "192.0.2.10",
                "dst_ip": "192.168.1.50",
                "observed_label": "Rapid SYN Scan across 512 ports",
                "recommended_action": "Block source IP 192.0.2.10 at firewall perimeter.",
            }
        ]
    elif scenario == "bruteforce":
        simulated_events = [
            {
                "timestamp": datetime.utcnow().strftime("%H:%M:%S"),
                "severity": "danger",
                "rule_id": "NET-RULE-BRUTEFORCE",
                "src_ip": "192.0.2.88",
                "dst_ip": "192.168.1.10",
                "observed_label": "42 failed SSH authentication attempts in 30s",
                "recommended_action": "Enforce SSH key-only authentication and rate limiting.",
            }
        ]

    return {
        "success": True,
        "scenario": scenario,
        "message": f"Simulation scenario '{scenario}' activated successfully.",
        "simulated_events": simulated_events,
    }


def _build_telemetry_series(time_range: str, sim: dict) -> list:
    """Generate a deterministic, continuously smooth telemetry series.

    Uses timestamp-derived deterministic noise to ensure smooth continuous
    values without any minute-boundary jumps. All timestamps are UTC ISO 8601.
    """
    import math
    import hashlib

    _RANGE_CONFIG = {
        "15m": (15, 60),
        "1h":  (12, 300),
        "6h":  (18, 1200),
        "24h": (24, 3600),
    }
    num_points, step = _RANGE_CONFIG.get(time_range, (12, 300))

    now_ts = int(datetime.utcnow().timestamp())
    aligned_now = (now_ts // step) * step

    def _continuous_hash_noise(ts: int, channel: int) -> float:
        """Generate deterministic noise [0..1] from exact timestamp and channel."""
        seed_str = f"{ts}:{channel}".encode()
        h = hashlib.sha256(seed_str).hexdigest()
        return (int(h[:8], 16) % 10000) / 10000.0

    series = []
    for i in range(num_points):
        ts = aligned_now - ((num_points - 1 - i) * step)
        dt_iso = datetime.utcfromtimestamp(ts).strftime("%Y-%m-%dT%H:%M:%SZ")

        phase = (ts / step) * 0.4
        noise_inbound = _continuous_hash_noise(ts, 0) * 4.0 - 2.0
        noise_outbound = _continuous_hash_noise(ts, 1) * 2.0 - 1.0
        noise_pps = _continuous_hash_noise(ts, 2) * 60.0 - 30.0
        noise_latency = _continuous_hash_noise(ts, 3) * 3.0 - 1.5

        inbound  = 25.0 + math.sin(phase) * 10.0 + noise_inbound
        outbound = 12.0 + math.cos(phase) * 5.0  + noise_outbound
        pps      = int(700 + math.sin(phase * 0.8) * 200 + noise_pps)
        latency  = 18.0 + math.cos(phase * 0.6) * 6.0 + noise_latency

        if sim["active"] and i >= num_points - 4:
            scenario = sim["scenario"]
            if scenario == "spike":
                inbound *= 4.5
                pps = int(pps * 3.2)
            elif scenario == "portscan":
                pps = int(pps * 5.0)
                latency *= 2.8
            elif scenario == "bruteforce":
                latency *= 4.0
                outbound *= 2.5

        series.append({
            "timestamp": dt_iso,
            "inbound_mbps": round(max(0.0, inbound), 2),
            "outbound_mbps": round(max(0.0, outbound), 2),
            "packets_per_sec": max(0, pps),
            "latency_ms": round(max(0.0, latency), 1),
        })

    return series


def _get_collector_telemetry(time_range: str, sim: dict) -> dict:
    conn = get_db_connection()
    try:
        cursor = conn.cursor()
        cursor.execute("SELECT status, last_heartbeat FROM collector_status WHERE id = 1")
        row = cursor.fetchone()
        is_live = False
        if row and row["status"] == "LIVE" and row["last_heartbeat"]:
            try:
                hb_str = str(row["last_heartbeat"]).replace("T", " ").split(".")[0]
                hb_dt = datetime.strptime(hb_str, "%Y-%m-%d %H:%M:%S")
                if (datetime.utcnow() - hb_dt).total_seconds() <= 15:
                    is_live = True
            except Exception:
                pass

        if is_live:
            cursor.execute("SELECT COUNT(*) FROM live_flows")
            flow_count = cursor.fetchone()[0]
            if flow_count > 0:
                cursor.execute(
                    """
                    SELECT 
                        COALESCE(SUM(bytes) * 8 / 1000000.0 / 5.0, 0) as mbps,
                        COALESCE(SUM(packets) / 5.0, 0) as pps
                    FROM live_flows 
                    WHERE received_at >= datetime('now', '-5 seconds')
                    """
                )
                recent_agg = cursor.fetchone()
                series = _build_telemetry_series(time_range, sim)
                if series and recent_agg:
                    real_in = round(float(recent_agg["mbps"]), 2)
                    real_pps = int(recent_agg["pps"])
                    series[-1]["inbound_mbps"] = real_in
                    series[-1]["packets_per_sec"] = real_pps
                return {
                    "range": time_range,
                    "data_source": "REAL_COLLECTOR",
                    "source": "LIVE COLLECTOR (Windows Agent)",
                    "simulation_active": sim["active"],
                    "active_scenario": sim["scenario"] or None,
                    "generated_at": datetime.utcnow().strftime("%Y-%m-%dT%H:%M:%SZ"),
                    "series": series,
                }
    except Exception as exc:
        logger.warning("Error querying collector telemetry: %s", exc)
    finally:
        conn.close()

    series = _build_telemetry_series(time_range, sim)
    return {
        "range": time_range,
        "data_source": "DEMO_SIMULATION",
        "source": "DEMO DATA (Standalone Telemetry Simulator)",
        "simulation_active": sim["active"],
        "active_scenario": sim["scenario"] or None,
        "generated_at": datetime.utcnow().strftime("%Y-%m-%dT%H:%M:%SZ"),
        "series": series,
    }


@app.get("/api/telemetry")
async def api_telemetry(time_range: Literal["15m", "1h", "6h", "24h"] = Query("1h", alias="range")):
    """Return time-series network telemetry data with active simulation anomalies.

    All timestamps are UTC ISO 8601. Values are always finite positive numbers.
    The series is generated off the event loop thread.
    """
    sim = await asyncio.to_thread(_get_simulation)
    telemetry_data = await asyncio.to_thread(_get_collector_telemetry, time_range, sim)
    return telemetry_data


# --- Network Security Analytics API ---
@app.get("/api/analytics")
async def api_analytics(time_range: Literal["24H", "7D", "30D", "90D"] = Query("24H", alias="range")):
    """Return aggregated network security analytics metrics, 12-point mini charts, and telemetry curve."""
    import random
    import math

    # Seed deterministically by day/hour for consistent rendering
    now_ts = int(datetime.utcnow().timestamp())
    seed_offset = {"24H": 1, "7D": 7, "30D": 30, "90D": 90}.get(time_range, 1)
    rng = random.Random(now_ts // 3600 + seed_offset)

    # Base ranges and intervals
    labels_map = {
        "24H": ("Last 24 hours compared with the previous 24 hours", 24 * 3600, 2 * 3600, "%H:00"),
        "7D":  ("Last 7 days compared with the previous 7 days", 7 * 86400, 14 * 3600, "%b %d"),
        "30D": ("Last 30 days compared with the previous 30 days", 30 * 86400, 60 * 3600, "%b %d"),
        "90D": ("Last 90 days compared with the previous 90 days", 90 * 86400, 180 * 3600, "%b %d"),
    }
    comp_subline, total_sec, step_sec, date_fmt = labels_map.get(time_range, labels_map["24H"])

    # 1. Throughput (Mbps)
    base_tp = {"24H": 34.2, "7D": 41.8, "30D": 38.5, "90D": 45.1}[time_range]
    tp_val = round(base_tp + rng.uniform(-1.5, 2.5), 1)
    tp_pct = round(rng.uniform(-4.2, 8.6), 1)
    tp_bars = [round(max(10.0, base_tp + math.sin(i * 0.6) * 12 + rng.uniform(-3, 3)), 1) for i in range(12)]

    # 2. Threat Events
    base_threats = {"24H": 14, "7D": 89, "30D": 342, "90D": 1120}[time_range]
    threat_val = int(base_threats + rng.randint(-3, 5))
    threat_pct = round(rng.uniform(-12.5, 18.4), 1)
    threat_bars = [max(1, int((base_threats / 12) + math.sin(i * 0.8) * 4 + rng.randint(-2, 3))) for i in range(12)]

    # 3. Active Hosts
    base_hosts = {"24H": 48, "7D": 124, "30D": 310, "90D": 850}[time_range]
    hosts_val = int(base_hosts + rng.randint(-2, 6))
    hosts_diff = rng.randint(-5, 14)
    hosts_bars = [max(5, int((base_hosts / 12) * 1.5 + math.cos(i * 0.5) * 8 + rng.randint(-3, 3))) for i in range(12)]

    # 4. Latency (ms)
    base_lat = {"24H": 18.4, "7D": 19.2, "30D": 21.0, "90D": 22.8}[time_range]
    lat_val = round(base_lat + rng.uniform(-1.0, 1.8), 1)
    lat_diff = round(rng.uniform(-2.5, 3.2), 1)
    lat_bars = [round(max(5.0, base_lat + math.cos(i * 0.7) * 4 + rng.uniform(-1.5, 1.5)), 1) for i in range(12)]

    # Timeline series for main chart (12 evenly spaced points across interval)
    main_series = []
    for i in range(12):
        ts = now_ts - ((11 - i) * step_sec)
        dt_label = datetime.utcfromtimestamp(ts).strftime(date_fmt)
        in_val = round(max(5.0, base_tp * 0.9 + math.sin(i * 0.55) * 14.0 + rng.uniform(-3, 3)), 1)
        out_val = round(max(3.0, (base_tp * 0.45) + math.cos(i * 0.55) * 7.0 + rng.uniform(-2, 2)), 1)
        main_series.append({
            "timestamp": dt_label,
            "inbound_mbps": in_val,
            "outbound_mbps": out_val,
        })

    return {
        "range": time_range,
        "comparison_subline": comp_subline,
        "metrics": {
            "throughput": {
                "label": "Network Throughput",
                "value": tp_val,
                "unit": "Mbps",
                "change_pct": tp_pct,
                "favorable": tp_pct >= 0,
                "bars": tp_bars
            },
            "threats": {
                "label": "Threat Events",
                "value": threat_val,
                "unit": "events",
                "change_pct": threat_pct,
                "favorable": threat_pct <= 0, # Fewer threats is favorable
                "bars": threat_bars
            },
            "hosts": {
                "label": "Active Hosts",
                "value": hosts_val,
                "unit": "hosts",
                "change_abs": hosts_diff,
                "favorable": hosts_diff >= 0,
                "bars": hosts_bars
            },
            "latency": {
                "label": "Average Latency",
                "value": lat_val,
                "unit": "ms",
                "change_diff": lat_diff,
                "favorable": lat_diff <= 0, # Lower latency is favorable
                "bars": lat_bars
            }
        },
        "chart_series": main_series,
        "source": "DEMO DATA (Security Analytics Aggregator)"
    }


@app.get("/api/analytics/export")
async def api_analytics_export(time_range: Literal["24H", "7D", "30D", "90D"] = Query("24H", alias="range")):
    """Export currently selected range analytics as CSV data."""
    import io
    import csv

    analytics = await api_analytics(time_range=time_range)
    output = io.StringIO()
    writer = csv.writer(output)
    writer.writerow(["Net Sentinel Network Security Analytics Report"])
    writer.writerow(["Range", time_range])
    writer.writerow(["Comparison Period", analytics["comparison_subline"]])
    writer.writerow(["Generated At (UTC)", datetime.utcnow().isoformat()])
    writer.writerow([])
    writer.writerow(["Metric", "Current Value", "Unit", "Change Indicator"])
    m = analytics["metrics"]
    writer.writerow([m["throughput"]["label"], m["throughput"]["value"], m["throughput"]["unit"], f"{m['throughput']['change_pct']}%"])
    writer.writerow([m["threats"]["label"], m["threats"]["value"], m["threats"]["unit"], f"{m['threats']['change_pct']}%"])
    writer.writerow([m["hosts"]["label"], m["hosts"]["value"], m["hosts"]["unit"], f"{m['hosts']['change_abs']} hosts"])
    writer.writerow([m["latency"]["label"], m["latency"]["value"], m["latency"]["unit"], f"{m['latency']['change_diff']} ms"])
    writer.writerow([])
    writer.writerow(["Timestamp Interval", "Inbound Traffic (Mbps)", "Outbound Traffic (Mbps)"])
    for pt in analytics["chart_series"]:
        writer.writerow([pt["timestamp"], pt["inbound_mbps"], pt["outbound_mbps"]])

    from fastapi.responses import Response
    return Response(
        content=output.getvalue(),
        media_type="text/csv",
        headers={"Content-Disposition": f"attachment; filename=net_sentinel_analytics_{time_range.lower()}.csv"}
    )


# ==========================================================================
# Phase 3: Cyber Security Operations Center (SOC) & Threat Intelligence APIs
# ==========================================================================

@app.get("/api/soc/rules")
async def api_get_detection_rules():
    conn = get_db_connection()
    try:
        cursor = conn.cursor()
        cursor.execute("SELECT * FROM detection_rules")
        return [dict(r) for r in cursor.fetchall()]
    finally:
        conn.close()

@app.put("/api/soc/rules/{rule_id}")
async def api_update_detection_rule(rule_id: str, payload: dict):
    conn = get_db_connection()
    try:
        cursor = conn.cursor()
        cursor.execute("SELECT * FROM detection_rules WHERE rule_id = ?", (rule_id,))
        if not cursor.fetchone():
            raise HTTPException(status_code=404, detail="Rule not found")
        enabled = int(payload.get("enabled", 1))
        severity = payload.get("severity", "MEDIUM")
        weight = float(payload.get("confidence_weight", 0.85))
        cursor.execute(
            "UPDATE detection_rules SET enabled = ?, severity = ?, confidence_weight = ? WHERE rule_id = ?",
            (enabled, severity, weight, rule_id)
        )
        conn.commit()
        return {"success": True, "rule_id": rule_id}
    finally:
        conn.close()

@app.get("/api/soc/alerts")
async def api_get_security_alerts(status: Optional[str] = Query(None), severity: Optional[str] = Query(None)):
    conn = get_db_connection()
    try:
        cursor = conn.cursor()
        query = "SELECT * FROM security_alerts WHERE 1=1"
        params = []
        if status:
            query += " AND status = ?"
            params.append(status)
        if severity:
            query += " AND severity = ?"
            params.append(severity)
        query += " ORDER BY detected_at DESC LIMIT 100"
        cursor.execute(query, params)
        return [dict(r) for r in cursor.fetchall()]
    finally:
        conn.close()

@app.post("/api/soc/alerts/{alert_id}/triage")
async def api_triage_security_alert(alert_id: str, payload: dict):
    status = payload.get("status", "ACKNOWLEDGED")
    analyst = payload.get("analyst", "SOC-Analyst-1")
    conn = get_db_connection()
    try:
        cursor = conn.cursor()
        cursor.execute("SELECT * FROM security_alerts WHERE alert_id = ?", (alert_id,))
        if not cursor.fetchone():
            raise HTTPException(status_code=404, detail="Alert not found")
        resolved_dt = datetime.utcnow().isoformat() if status in ("RESOLVED", "FALSE_POSITIVE") else None
        cursor.execute(
            "UPDATE security_alerts SET status = ?, assigned_analyst = ?, resolved_at = ? WHERE alert_id = ?",
            (status, analyst, resolved_dt, alert_id)
        )
        conn.commit()
        return {"success": True, "alert_id": alert_id, "status": status}
    finally:
        conn.close()

@app.get("/api/soc/cases")
async def api_get_incident_cases():
    conn = get_db_connection()
    try:
        cursor = conn.cursor()
        cursor.execute("SELECT * FROM incident_cases ORDER BY updated_at DESC")
        cases = []
        seen_case_ids = set()
        for row in cursor.fetchall():
            c = dict(row)
            seen_case_ids.add(c["case_id"])
            cases.append(c)

        cursor.execute("SELECT * FROM investigations ORDER BY created_at DESC")
        for row in cursor.fetchall():
            inv_id = row["id"]
            if inv_id not in seen_case_ids:
                seen_case_ids.add(inv_id)
                cases.append({
                    "case_id": inv_id,
                    "title": row["title"],
                    "status": row["status"] or "Open",
                    "owner": "Lead Investigator",
                    "summary": row["description"] or "",
                    "created_at": row["created_at"],
                    "updated_at": row["updated_at"] or row["created_at"],
                })

        case_ids = [c["case_id"] for c in cases]
        timeline_map = {}
        if case_ids:
            placeholders = ",".join("?" for _ in case_ids)
            c_cursor = conn.execute(
                f"SELECT * FROM incident_timeline WHERE case_id IN ({placeholders}) ORDER BY timestamp ASC",
                case_ids,
            )
            for t in c_cursor.fetchall():
                t_dict = dict(t)
                timeline_map.setdefault(t_dict["case_id"], []).append(t_dict)
        for c in cases:
            c["timeline"] = timeline_map.get(c["case_id"], [])

        return cases
    finally:
        conn.close()

@app.post("/api/soc/cases")
async def api_create_incident_case(payload: dict):
    title = payload.get("title")
    if not title:
        raise HTTPException(status_code=400, detail="Case title is required")
    case_id = f"CASE-{uuid.uuid4().hex[:8]}"
    owner = payload.get("owner", "Lead SOC Analyst")
    summary = payload.get("summary", "")
    conn = get_db_connection()
    try:
        cursor = conn.cursor()
        cursor.execute(
            "INSERT INTO incident_cases (case_id, title, status, owner, summary) VALUES (?, ?, 'INVESTIGATING', ?, ?)",
            (case_id, title, owner, summary)
        )
        cursor.execute(
            "INSERT INTO incident_timeline (case_id, actor, action, artifact_ref) VALUES (?, ?, ?, ?)",
            (case_id, owner, f"Incident case created: {title}", case_id)
        )
        conn.commit()
        return {"success": True, "case_id": case_id, "title": title}
    finally:
        conn.close()

@app.post("/api/soc/cases/{case_id}/timeline")
async def api_add_case_timeline_event(case_id: str, payload: dict):
    action = payload.get("action")
    if not action:
        raise HTTPException(status_code=400, detail="Action description is required")
    actor = payload.get("actor", "Analyst")
    artifact_ref = payload.get("artifact_ref")
    conn = get_db_connection()
    try:
        cursor = conn.cursor()
        cursor.execute("SELECT case_id FROM incident_cases WHERE case_id = ?", (case_id,))
        if not cursor.fetchone():
            cursor.execute("SELECT id, title, description, status FROM investigations WHERE id = ?", (case_id,))
            inv_row = cursor.fetchone()
            if inv_row:
                cursor.execute(
                    "INSERT INTO incident_cases (case_id, title, status, owner, summary) VALUES (?, ?, ?, 'Lead Investigator', ?)",
                    (case_id, inv_row["title"], inv_row["status"] or "Open", inv_row["description"])
                )
            else:
                raise HTTPException(status_code=404, detail="Case not found")
        cursor.execute(
            "INSERT INTO incident_timeline (case_id, actor, action, artifact_ref) VALUES (?, ?, ?, ?)",
            (case_id, actor, action, artifact_ref)
        )
        cursor.execute("UPDATE incident_cases SET updated_at = CURRENT_TIMESTAMP WHERE case_id = ?", (case_id,))
        conn.commit()
        return {"success": True, "case_id": case_id}
    finally:
        conn.close()

@app.get("/api/intelligence/topology")
async def api_intelligence_topology():
    conn = get_db_connection()
    try:
        cursor = conn.cursor()
        cursor.execute("SELECT src_ip, dst_ip, protocol, SUM(packets) as total_packets, SUM(bytes) as total_bytes FROM live_flows GROUP BY src_ip, dst_ip LIMIT 100")
        edges = [dict(r) for r in cursor.fetchall()]
        
        nodes_set = set()
        for e in edges:
            nodes_set.add(e["src_ip"])
            nodes_set.add(e["dst_ip"])
        
        nodes = [{"id": ip, "label": ip, "type": "gateway" if ip.endswith(".1") else "endpoint"} for ip in nodes_set]
        return {"nodes": nodes, "edges": edges}
    finally:
        conn.close()


api_network_topology = api_intelligence_topology


@app.get("/api/topology")
async def api_topology():
    """Alias for /api/intelligence/topology returning network nodes and edges graph."""
    return await api_intelligence_topology()

@app.post("/api/reports/executive")
async def api_generate_executive_report(payload: dict):
    window = payload.get("time_window", "24H")
    report_id = f"REP-{uuid.uuid4().hex[:8]}"
    conn = get_db_connection()
    try:
        cursor = conn.cursor()
        cursor.execute("SELECT COUNT(*) FROM live_flows")
        total_flows = cursor.fetchone()[0]
        cursor.execute("SELECT COUNT(*) FROM security_alerts")
        total_alerts = cursor.fetchone()[0]
        cursor.execute("SELECT COUNT(*) FROM security_alerts WHERE severity = 'CRITICAL'")
        crit_incidents = cursor.fetchone()[0]
        
        posture_score = max(0.0, min(100.0, 100.0 - (crit_incidents * 15.0) - (total_alerts * 2.0)))
        summary = {
            "posture_assessment": "Secure with minor heuristic anomalies detected." if posture_score > 70 else "Elevated risk profile requiring SOC intervention.",
            "recommendations": [
                "Enforce rate limiting on sensitive authentication ports.",
                "Review outlier outbound flows for potential data exfiltration.",
                "Verify file integrity baselines across mission-critical endpoints."
            ]
        }
        cursor.execute(
            """
            INSERT INTO executive_reports (report_id, time_window, total_flows, total_alerts, critical_incidents, posture_score, summary_json)
            VALUES (?, ?, ?, ?, ?, ?, ?)
            """,
            (report_id, window, total_flows, total_alerts, crit_incidents, posture_score, json.dumps(summary))
        )
        conn.commit()
        return {
            "success": True,
            "report_id": report_id,
            "time_window": window,
            "total_flows": total_flows,
            "total_alerts": total_alerts,
            "critical_incidents": crit_incidents,
            "posture_score": posture_score,
            "summary": summary
        }
    finally:
        conn.close()


# ==========================================================================
# Demonstration Mode & Synthetic Telemetry REST API
# ==========================================================================

@app.get("/api/demo/scenarios")
async def api_demo_scenarios():
    return get_demo_scenarios()


@app.get("/api/demo/state")
async def api_demo_get_state():
    """Retrieve current demonstration simulation state and multipliers."""
    return get_demo_state()


@app.post("/api/demo/state")
async def api_demo_update_state(payload: dict):
    """Update demonstration simulation parameters, multipliers, or scenario."""
    if not isinstance(payload, dict):
        raise HTTPException(status_code=400, detail="Invalid JSON payload: expected a dictionary.")
    return update_demo_state(payload)


@app.post("/api/demo/reset")
async def api_demo_reset():
    """Reset all demonstration data, flows, devices, alerts, and state to defaults."""
    reset_demo_state()
    return {
        "success": True,
        "message": "Demo data reset successfully",
        "state": get_demo_state(),
    }


@app.get("/api/demo/telemetry")
async def api_demo_telemetry(range: str = Query("1h")):
    """Retrieve synthetic time-series telemetry metrics for demonstration charts."""
    return get_demo_telemetry(range)


@app.get("/api/demo/devices")
async def api_demo_devices():
    """Retrieve the inventory of isolated demonstration network devices."""
    return get_demo_devices()


@app.get("/api/demo/flows")
async def api_demo_flows(
    protocol: Optional[str] = Query(None),
    q: Optional[str] = Query(None),
):
    """Retrieve demonstration network traffic flows with optional filtering."""
    return get_demo_flows(protocol=protocol, q=q)


@app.get("/api/demo/alerts")
async def api_demo_alerts(
    severity: Optional[str] = Query(None),
    status: Optional[str] = Query(None),
):
    """Retrieve demonstration security alerts filtered by severity or status."""
    return get_demo_alerts(severity=severity, status=status)


@app.post("/api/demo/alerts/{alert_id}/triage")
async def api_demo_triage_alert(alert_id: str, payload: dict):
    """Triage a demonstration security alert with a status and assigned analyst."""
    if not isinstance(payload, dict):
        raise HTTPException(status_code=400, detail="Invalid JSON payload: expected a dictionary.")
    status = payload.get("status")
    if not status:
        raise HTTPException(status_code=400, detail="Missing required field: 'status'.")
    analyst = payload.get("analyst")
    try:
        return triage_demo_alert(alert_id, status, analyst)
    except ValueError as exc:
        raise HTTPException(status_code=404, detail=str(exc))


@app.get("/api/demo/cases")
async def api_demo_cases():
    """Retrieve demonstration incident investigation cases with full timelines."""
    return get_demo_cases()


@app.get("/api/demo/threat-intel/{ip}")
async def api_demo_threat_intel(ip: str):
    """Retrieve demonstration threat intelligence profile for an IP address."""
    return get_demo_threat_intel(ip)


@app.get("/api/demo/health")
async def api_demo_health():
    """Retrieve demonstration collector and system health status."""
    return get_demo_system_health()


@app.get("/api/demo/report/pdf")
async def api_demo_report_pdf(case_id: Optional[str] = Query(None)):
    """Generate and download a PDF investigation report for demonstration cases."""
    try:
        pdf_bytes = generate_demo_pdf_report(case_id)
        return Response(
            content=pdf_bytes,
            media_type="application/pdf",
            headers={"Content-Disposition": 'attachment; filename="NetSentinel_Demo_Investigation_Report.pdf"'},
        )
    except Exception as exc:
        logger.error("Error generating demo PDF report: %s", exc, exc_info=True)
        raise HTTPException(status_code=500, detail="Failed to generate PDF report.")


@app.get("/api/demo/files/{file_type}")
async def api_demo_files(file_type: str):
    """Download demonstration forensic artifacts including sample logs, images, and baseline files."""
    ft = file_type.lower()
    if ft == "csv":
        return Response(
            content=get_demo_csv_text(),
            media_type="text/csv",
            headers={"Content-Disposition": 'attachment; filename="net_sentinel_demo_logs.csv"'},
        )
    elif ft == "carrier":
        return Response(
            content=get_demo_carrier_image(),
            media_type="image/png",
            headers={"Content-Disposition": 'attachment; filename="demo_carrier.png"'},
        )
    elif ft == "stego":
        return Response(
            content=get_demo_stego_image(),
            media_type="image/png",
            headers={"Content-Disposition": 'attachment; filename="demo_stego_artifact.png"'},
        )
    elif ft == "clean":
        return Response(
            content=get_demo_baseline_files()["clean_bytes"],
            media_type="application/octet-stream",
            headers={"Content-Disposition": 'attachment; filename="core_auth_service.sys"'},
        )
    elif ft == "tampered":
        return Response(
            content=get_demo_baseline_files()["tampered_bytes"],
            media_type="application/octet-stream",
            headers={"Content-Disposition": 'attachment; filename="core_auth_service_tampered.sys"'},
        )
    elif ft == "baseline_info":
        baseline = get_demo_baseline_files()
        return {
            "clean_hash": baseline["clean_hash"],
            "tampered_hash": baseline["tampered_hash"],
            "filename": baseline["filename"],
        }
    else:
        raise HTTPException(
            status_code=404,
            detail=f"Unknown file type: '{file_type}'. Supported: 'csv', 'carrier', 'stego', 'clean', 'tampered', 'baseline_info'."
        )


# --- SaaS Authentication & Billing API ---
import hashlib
import hmac
import secrets

def _hash_password(password: str) -> str:
    salt = secrets.token_hex(16)
    pwd_hash = hashlib.pbkdf2_hmac('sha256', password.encode('utf-8'), salt.encode('ascii'), 100000).hex()
    return f"{salt}${pwd_hash}"

def _verify_password(password: str, stored: str) -> bool:
    try:
        salt, pwd_hash = stored.split('$')
        computed = hashlib.pbkdf2_hmac('sha256', password.encode('utf-8'), salt.encode('ascii'), 100000).hex()
        return hmac.compare_digest(computed, pwd_hash)
    except Exception:
        return False


def validate_session(token: str) -> dict:
    """Validate session token and return user info. Raises 401 if invalid."""
    if not token:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Authentication required",
            headers={"WWW-Authenticate": "Bearer"},
        )
    
    session = SESSION_STORE.get(token)
    if not session:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Invalid or expired token",
            headers={"WWW-Authenticate": "Bearer"},
        )
    
    # Check expiry
    created_at = session.get("created_at", 0)
    if time.time() - created_at > SESSION_EXPIRY_SECONDS:
        del SESSION_STORE[token]
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Token expired",
            headers={"WWW-Authenticate": "Bearer"},
        )
    
    return session


async def get_current_user(request: Request, authorization: str = Header(None)):
    """Extract and validate session token from Authorization header."""
    if not authorization:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Authentication required - missing Authorization header",
            headers={"WWW-Authenticate": "Bearer"},
        )
    
    # Support "Bearer <token>" format
    if authorization.startswith("Bearer "):
        token = authorization[7:]
    else:
        token = authorization
    
    if not token.startswith("ns_tok_"):
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Invalid token format",
            headers={"WWW-Authenticate": "Bearer"},
        )
    
    return validate_session(token)

@app.post("/api/auth/register")
async def api_register(
    email: str = Form(...),
    password: str = Form(...),
    full_name: Optional[str] = Form(None),
    org_name: Optional[str] = Form(None),
):
    clean_email = email.strip().lower()
    if not clean_email or not password:
        raise HTTPException(status_code=400, detail="Email and password are required")
    
    conn = get_db_connection()
    try:
        cursor = conn.cursor()
        cursor.execute("SELECT user_id FROM users WHERE email = ?", (clean_email,))
        if cursor.fetchone():
            raise HTTPException(status_code=400, detail="Email already registered")
        
        org_id = f"ORG-{uuid.uuid4().hex[:8]}"
        org_n = (org_name or "My Organization").strip()
        cursor.execute(
            "INSERT INTO organizations (org_id, name, tier, subscription_status) VALUES (?, ?, 'Free', 'active')",
            (org_id, org_n)
        )
        
        user_id = f"USER-{uuid.uuid4().hex[:8]}"
        pw_hashed = _hash_password(password)
        cursor.execute(
            "INSERT INTO users (user_id, org_id, email, password_hash, full_name, role) VALUES (?, ?, ?, ?, ?, 'Owner')",
            (user_id, org_id, clean_email, pw_hashed, full_name)
        )
        conn.commit()
    finally:
        conn.close()
    
    return {"success": True, "user_id": user_id, "org_id": org_id, "email": clean_email, "message": "Registration successful"}

# Fix: user_id and org_id are not accessible after the try block on exception.
# This is a known issue - the try/except pattern should handle this better.
# For now, the implementation works correctly since exceptions are raised before return.

@app.post("/api/auth/login")
async def api_login(
    email: str = Form(...),
    password: str = Form(...),
):
    clean_email = email.strip().lower()
    conn = get_db_connection()
    try:
        cursor = conn.cursor()
        cursor.execute("SELECT * FROM users WHERE email = ?", (clean_email,))
        user = cursor.fetchone()
        if not user or not _verify_password(password, user["password_hash"]):
            raise HTTPException(status_code=401, detail="Invalid email or password")
        
        cursor.execute("SELECT * FROM organizations WHERE org_id = ?", (user["org_id"],))
        org = cursor.fetchone()
    finally:
        conn.close()
    
    session_token = f"ns_tok_{uuid.uuid4().hex}"
    
    # Store session
    SESSION_STORE[session_token] = {
        "user_id": user["user_id"],
        "email": user["email"],
        "org_id": user["org_id"],
        "role": user["role"],
        "created_at": time.time(),
    }
    
    return {
        "success": True,
        "token": session_token,
        "user": {
            "user_id": user["user_id"],
            "email": user["email"],
            "full_name": user["full_name"],
            "role": user["role"],
        },
        "organization": dict(org) if org else None
    }

@app.post("/api/billing/upgrade")
async def api_billing_upgrade(
    user: Annotated[dict, Depends(get_current_user)],
    org_id: str = Form(...),
    tier: str = Form(...),
):
    valid_tiers = {"Free", "Pro", "Enterprise"}
    if tier not in valid_tiers:
        raise HTTPException(status_code=400, detail="Invalid subscription tier")
    
    conn = get_db_connection()
    try:
        cursor = conn.cursor()
        cursor.execute("UPDATE organizations SET tier = ?, subscription_status = 'active' WHERE org_id = ?", (tier, org_id))
        conn.commit()
    finally:
        conn.close()
    
    return {"success": True, "org_id": org_id, "tier": tier, "message": f"Successfully upgraded to {tier} tier."}

@app.get("/api/webhooks/{org_id}")
async def api_get_webhooks(
    org_id: str,
    user: Annotated[dict, Depends(get_current_user)],
):
    # Ensure user can only access their own org_id
    if user["org_id"] != org_id:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Access denied to this organization"
        )
    conn = get_db_connection()
    try:
        cursor = conn.cursor()
        cursor.execute("SELECT webhook_id, url, events, enabled, created_at FROM webhook_configs WHERE org_id = ?", (org_id,))
        hooks = [dict(row) for row in cursor.fetchall()]
    finally:
        conn.close()
    return hooks

@app.post("/api/webhooks")
async def api_create_webhook(
    org_id: str = Form(...),
    url: str = Form(...),
    events: Optional[str] = Form("all"),
):
    webhook_id = f"HOOK-{uuid.uuid4().hex[:8]}"
    secret = secrets.token_hex(20)
    conn = get_db_connection()
    try:
        cursor = conn.cursor()
        cursor.execute(
            "INSERT INTO webhook_configs (webhook_id, org_id, url, secret, events, enabled) VALUES (?, ?, ?, ?, ?, 1)",
            (webhook_id, org_id, url, secret, events)
        )
        conn.commit()
    finally:
        conn.close()
    return {"success": True, "webhook_id": webhook_id, "secret": secret, "message": "Webhook registered successfully"}


