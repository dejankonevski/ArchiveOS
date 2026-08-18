#!/usr/bin/env python3
from __future__ import annotations

import cgi
import difflib
import hashlib
import io
import json
import mimetypes
import os
import re
import secrets
import shutil
import sqlite3
import struct
import subprocess
import tempfile
import threading
import urllib.parse
import urllib.request
import uuid
import sys
import zipfile
import zlib
from datetime import date, datetime, timedelta
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path


ROOT = Path(__file__).resolve().parent
IS_VERCEL = "VERCEL" in os.environ or "AWS_LAMBDA_FUNCTION_NAME" in os.environ
if IS_VERCEL:
    DATA_DIR = Path("/tmp/archiveos_data")
else:
    DATA_DIR = Path(os.environ.get("ARCHIVEOS_DATA_DIR", ROOT / "data")).resolve()

DATA_DIR.mkdir(parents=True, exist_ok=True)
UPLOAD_DIR = DATA_DIR / "uploads"
PHOTO_DIR = DATA_DIR / "photos"
INBOX_DIR = DATA_DIR / "inbox"
BACKUP_DIR = DATA_DIR / "backups"
CACHE_DIR = DATA_DIR / "cache"
HANDOVER_DIR = DATA_DIR / "handovers"
DB_PATH = DATA_DIR / "archiveos.sqlite3"

for d in (UPLOAD_DIR, PHOTO_DIR, INBOX_DIR, BACKUP_DIR, CACHE_DIR, HANDOVER_DIR):
    d.mkdir(parents=True, exist_ok=True)

SYSTEM_WORKSPACE = "default"
SERVER_VERSION = "2.0.1"

# Forward references for static AST scanners (Vercel / WSGI)
app = None
handler = None
application = None

_reprocess_lock = threading.Lock()
_reprocess_thread: threading.Thread | None = None

MONTHS = {
    "jan": 1,
    "january": 1,
    "feb": 2,
    "february": 2,
    "mar": 3,
    "march": 3,
    "apr": 4,
    "april": 4,
    "may": 5,
    "jun": 6,
    "june": 6,
    "jul": 7,
    "july": 7,
    "aug": 8,
    "august": 8,
    "sep": 9,
    "sept": 9,
    "september": 9,
    "oct": 10,
    "october": 10,
    "nov": 11,
    "november": 11,
    "dec": 12,
    "december": 12,
    "јануари": 1,
    "февруари": 2,
    "март": 3,
    "април": 4,
    "мај": 5,
    "јуни": 6,
    "јули": 7,
    "ули": 7,
    "август": 8,
    "септември": 9,
    "октомври": 10,
    "ноември": 11,
    "декември": 12,
    "ιανουάριος": 1,
    "ιανουαρίου": 1,
    "φεβρουάριος": 2,
    "φεβρουαρίου": 2,
    "μάρτιος": 3,
    "μαρτίου": 3,
    "απρίλιος": 4,
    "απριλίου": 4,
    "μάιος": 5,
    "μαΐου": 5,
    "ιούνιος": 6,
    "ιουνίου": 6,
    "ιούλιος": 7,
    "ιουλίου": 7,
    "αύγουστος": 8,
    "αυγούστου": 8,
    "σεπτέμβριος": 9,
    "σεπτεμβρίου": 9,
    "οκτώβριος": 10,
    "οκτωβρίου": 10,
    "νοέμβριος": 11,
    "νοεμβρίου": 11,
    "δεκέμβριος": 12,
    "δεκεμβρίου": 12,
    "януари": 1,
    "февруари": 2,
    "май": 5,
    "юни": 6,
    "юли": 7,
    "септември": 9,
    "октомври": 10,
    "ноември": 11,
    "декември": 12,
}


def now_iso() -> str:
    return datetime.utcnow().replace(microsecond=0).isoformat() + "Z"


def ensure_dirs() -> None:
    DATA_DIR.mkdir(exist_ok=True)
    UPLOAD_DIR.mkdir(exist_ok=True)
    PHOTO_DIR.mkdir(exist_ok=True)
    INBOX_DIR.mkdir(exist_ok=True)
    BACKUP_DIR.mkdir(exist_ok=True)
    CACHE_DIR.mkdir(exist_ok=True)
    HANDOVER_DIR.mkdir(exist_ok=True)


def connect() -> sqlite3.Connection:
    conn = sqlite3.connect(DB_PATH)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON")
    return conn


def existing_columns(conn: sqlite3.Connection, table: str) -> set[str]:
    rows = conn.execute(f"PRAGMA table_info({table})").fetchall()
    return {row["name"] for row in rows}


def ensure_columns(
    conn: sqlite3.Connection, table: str, columns: dict[str, str]
) -> None:
    current = existing_columns(conn, table)
    for column_name, column_sql in columns.items():
        if column_name in current:
            continue
        conn.execute(f"ALTER TABLE {table} ADD COLUMN {column_name} {column_sql}")


def exec_script(conn: sqlite3.Connection, sql: str) -> None:
    conn.executescript(sql)
    conn.commit()


def init_db() -> None:
    ensure_dirs()
    conn = connect()
    exec_script(
        conn,
        """
    PRAGMA journal_mode=WAL;

    CREATE TABLE IF NOT EXISTS documents (
            id TEXT PRIMARY KEY,
            workspace_id TEXT NOT NULL DEFAULT 'default',
            title TEXT NOT NULL,
            category TEXT NOT NULL DEFAULT 'general',
            document_type TEXT NOT NULL DEFAULT 'document',
            issue_date TEXT,
            expiration_date TEXT,
            document_number TEXT NOT NULL DEFAULT '',
            notes TEXT NOT NULL DEFAULT '',
            extracted_json TEXT NOT NULL DEFAULT '{}',
            original_name TEXT NOT NULL DEFAULT '',
            stored_name TEXT NOT NULL DEFAULT '',
            stored_path TEXT NOT NULL DEFAULT '',
            mime_type TEXT NOT NULL DEFAULT '',
            file_size INTEGER NOT NULL DEFAULT 0,
            ocr_text TEXT NOT NULL DEFAULT '',
            ocr_mode TEXT NOT NULL DEFAULT 'none',
            created_at TEXT NOT NULL,
            updated_at TEXT NOT NULL
    );

    CREATE TABLE IF NOT EXISTS family_members (
            id TEXT PRIMARY KEY,
            workspace_id TEXT NOT NULL DEFAULT 'default',
            full_name TEXT NOT NULL,
            aliases TEXT NOT NULL DEFAULT '',
            relation TEXT NOT NULL DEFAULT '',
            birth_date TEXT NOT NULL DEFAULT '',
            notes TEXT NOT NULL DEFAULT '',
            profile_fields_json TEXT NOT NULL DEFAULT '{}',
            photo_name TEXT NOT NULL DEFAULT '',
            photo_path TEXT NOT NULL DEFAULT '',
            created_at TEXT NOT NULL,
            updated_at TEXT NOT NULL
    );

    CREATE TABLE IF NOT EXISTS member_documents (
            member_id TEXT NOT NULL,
            document_id TEXT NOT NULL,
            created_at TEXT NOT NULL,
            PRIMARY KEY (member_id, document_id),
            FOREIGN KEY (member_id) REFERENCES family_members(id) ON DELETE CASCADE,
            FOREIGN KEY (document_id) REFERENCES documents(id) ON DELETE CASCADE
    );

    CREATE TABLE IF NOT EXISTS apartments (
            id TEXT PRIMARY KEY,
            workspace_id TEXT NOT NULL DEFAULT 'default',
            name TEXT NOT NULL,
            address TEXT NOT NULL DEFAULT '',
            notes TEXT NOT NULL DEFAULT '',
            created_at TEXT NOT NULL,
            updated_at TEXT NOT NULL
    );

    CREATE TABLE IF NOT EXISTS bill_categories (
            id TEXT PRIMARY KEY,
            workspace_id TEXT NOT NULL DEFAULT 'default',
            name TEXT NOT NULL,
            color TEXT NOT NULL DEFAULT '#1f4b99',
            created_at TEXT NOT NULL,
            updated_at TEXT NOT NULL
    );

    CREATE TABLE IF NOT EXISTS bills (
            id TEXT PRIMARY KEY,
            workspace_id TEXT NOT NULL DEFAULT 'default',
            apartment_id TEXT NOT NULL,
            category_id TEXT NOT NULL,
            document_id TEXT NOT NULL DEFAULT '',
            bill_month TEXT NOT NULL,
            due_date TEXT NOT NULL,
            amount_cents INTEGER NOT NULL,
            currency TEXT NOT NULL DEFAULT 'EUR',
            status TEXT NOT NULL DEFAULT 'open',
            comment TEXT NOT NULL DEFAULT '',
            created_at TEXT NOT NULL,
            updated_at TEXT NOT NULL,
            FOREIGN KEY (apartment_id) REFERENCES apartments(id) ON DELETE CASCADE,
            FOREIGN KEY (category_id) REFERENCES bill_categories(id) ON DELETE CASCADE
    );

    CREATE TABLE IF NOT EXISTS document_ocr_pages (
            id TEXT PRIMARY KEY,
            document_id TEXT NOT NULL,
            page_number INTEGER NOT NULL,
            text TEXT NOT NULL DEFAULT '',
            source TEXT NOT NULL DEFAULT '',
            created_at TEXT NOT NULL,
            FOREIGN KEY (document_id) REFERENCES documents(id) ON DELETE CASCADE
    );

    CREATE TABLE IF NOT EXISTS home_assets (
            id TEXT PRIMARY KEY,
            workspace_id TEXT NOT NULL DEFAULT 'default',
            name TEXT NOT NULL,
            category TEXT NOT NULL DEFAULT 'electronics',
            serial_number TEXT NOT NULL DEFAULT '',
            purchase_date TEXT NOT NULL DEFAULT '',
            warranty_expiry TEXT NOT NULL DEFAULT '',
            purchase_price_cents INTEGER NOT NULL DEFAULT 0,
            currency TEXT NOT NULL DEFAULT 'EUR',
            location TEXT NOT NULL DEFAULT '',
            apartment_id TEXT NOT NULL DEFAULT '',
            notes TEXT NOT NULL DEFAULT '',
            created_at TEXT NOT NULL,
            updated_at TEXT NOT NULL
    );


    CREATE TABLE IF NOT EXISTS milestones (
            id TEXT PRIMARY KEY,
            workspace_id TEXT NOT NULL DEFAULT 'default',
            person_id TEXT NOT NULL DEFAULT '',
            event_type TEXT NOT NULL DEFAULT 'general',
            title TEXT NOT NULL,
            description TEXT NOT NULL DEFAULT '',
            event_date TEXT NOT NULL DEFAULT '',
            importance_level TEXT NOT NULL DEFAULT 'medium',
            reason TEXT NOT NULL DEFAULT '',
            alternatives TEXT NOT NULL DEFAULT '',
            expected_outcome TEXT NOT NULL DEFAULT '',
            actual_outcome TEXT NOT NULL DEFAULT '',
            created_by TEXT NOT NULL DEFAULT 'user',
            ai_generated INTEGER NOT NULL DEFAULT 0,
            user_confirmed INTEGER NOT NULL DEFAULT 1,
            created_at TEXT NOT NULL,
            updated_at TEXT NOT NULL
    );

    CREATE TABLE IF NOT EXISTS timeline_events (
            id TEXT PRIMARY KEY,
            workspace_id TEXT NOT NULL DEFAULT 'default',
            primary_person_id TEXT NOT NULL DEFAULT '',
            title TEXT NOT NULL,
            description TEXT NOT NULL DEFAULT '',
            event_type TEXT NOT NULL DEFAULT 'general',
            exact_date TEXT NOT NULL DEFAULT '',
            date_precision TEXT NOT NULL DEFAULT 'exact',
            start_date TEXT NOT NULL DEFAULT '',
            end_date TEXT NOT NULL DEFAULT '',
            approximate_year TEXT NOT NULL DEFAULT '',
            location_name TEXT NOT NULL DEFAULT '',
            source_document_ids TEXT NOT NULL DEFAULT '[]',
            related_person_ids TEXT NOT NULL DEFAULT '[]',
            confidence_score REAL NOT NULL DEFAULT 1.0,
            confirmation_status TEXT NOT NULL DEFAULT 'confirmed',
            privacy_level TEXT NOT NULL DEFAULT 'family',
            created_at TEXT NOT NULL,
            updated_at TEXT NOT NULL
    );

    CREATE TABLE IF NOT EXISTS entity_relationships (
            id TEXT PRIMARY KEY,
            workspace_id TEXT NOT NULL DEFAULT 'default',
            source_entity_type TEXT NOT NULL,
            source_entity_id TEXT NOT NULL,
            relationship_type TEXT NOT NULL,
            target_entity_type TEXT NOT NULL,
            target_entity_id TEXT NOT NULL,
            source_document_id TEXT NOT NULL DEFAULT '',
            confidence_score REAL NOT NULL DEFAULT 1.0,
            confirmation_status TEXT NOT NULL DEFAULT 'confirmed',
            metadata_json TEXT NOT NULL DEFAULT '{}',
            created_at TEXT NOT NULL,
            updated_at TEXT NOT NULL
    );

    CREATE TABLE IF NOT EXISTS family_principles (
            id TEXT PRIMARY KEY,
            workspace_id TEXT NOT NULL DEFAULT 'default',
            author_person_id TEXT NOT NULL DEFAULT '',
            title TEXT NOT NULL,
            principle_text TEXT NOT NULL,
            explanation TEXT NOT NULL DEFAULT '',
            category TEXT NOT NULL DEFAULT 'family',
            source_type TEXT NOT NULL DEFAULT 'manual',
            source_id TEXT NOT NULL DEFAULT '',
            source_excerpt TEXT NOT NULL DEFAULT '',
            confirmation_status TEXT NOT NULL DEFAULT 'confirmed',
            visibility TEXT NOT NULL DEFAULT 'family',
            created_at TEXT NOT NULL,
            updated_at TEXT NOT NULL
    );

    CREATE TABLE IF NOT EXISTS reflection_sessions (
            id TEXT PRIMARY KEY,
            workspace_id TEXT NOT NULL DEFAULT 'default',
            person_id TEXT NOT NULL DEFAULT '',
            reflection_type TEXT NOT NULL DEFAULT 'monthly',
            started_at TEXT NOT NULL,
            completed_at TEXT NOT NULL DEFAULT '',
            transcript TEXT NOT NULL DEFAULT '',
            ai_summary TEXT NOT NULL DEFAULT '',
            privacy_level TEXT NOT NULL DEFAULT 'family',
            created_at TEXT NOT NULL
    );

    CREATE TABLE IF NOT EXISTS reflection_answers (
            id TEXT PRIMARY KEY,
            session_id TEXT NOT NULL,
            question_id TEXT NOT NULL,
            answer_text TEXT NOT NULL,
            media_id TEXT NOT NULL DEFAULT '',
            order_index INTEGER NOT NULL DEFAULT 0,
            FOREIGN KEY (session_id) REFERENCES reflection_sessions(id) ON DELETE CASCADE
    );

    CREATE TABLE IF NOT EXISTS smart_alerts (
            id TEXT PRIMARY KEY,
            workspace_id TEXT NOT NULL DEFAULT 'default',
            person_id TEXT NOT NULL DEFAULT '',
            alert_type TEXT NOT NULL DEFAULT 'document',
            title TEXT NOT NULL,
            description TEXT NOT NULL DEFAULT '',
            due_date TEXT NOT NULL DEFAULT '',
            warning_period_days INTEGER NOT NULL DEFAULT 30,
            source_entity_type TEXT NOT NULL DEFAULT '',
            source_entity_id TEXT NOT NULL DEFAULT '',
            priority TEXT NOT NULL DEFAULT 'medium',
            status TEXT NOT NULL DEFAULT 'active',
            created_at TEXT NOT NULL,
            updated_at TEXT NOT NULL
    );

    CREATE TABLE IF NOT EXISTS risk_findings (
            id TEXT PRIMARY KEY,
            workspace_id TEXT NOT NULL DEFAULT 'default',
            risk_type TEXT NOT NULL DEFAULT 'missing_document',
            title TEXT NOT NULL,
            description TEXT NOT NULL DEFAULT '',
            severity TEXT NOT NULL DEFAULT 'warning',
            confidence_score REAL NOT NULL DEFAULT 0.9,
            source_entity_ids TEXT NOT NULL DEFAULT '[]',
            recommended_action TEXT NOT NULL DEFAULT '',
            status TEXT NOT NULL DEFAULT 'open',
            detected_at TEXT NOT NULL,
            resolved_at TEXT NOT NULL DEFAULT ''
    );

    CREATE TABLE IF NOT EXISTS family_stories (
            id TEXT PRIMARY KEY,
            workspace_id TEXT NOT NULL DEFAULT 'default',
            title TEXT NOT NULL,
            subject_entity_type TEXT NOT NULL DEFAULT 'person',
            subject_entity_id TEXT NOT NULL DEFAULT '',
            story_type TEXT NOT NULL DEFAULT 'biography',
            content TEXT NOT NULL DEFAULT '',
            source_references_json TEXT NOT NULL DEFAULT '[]',
            generated_by_ai INTEGER NOT NULL DEFAULT 0,
            reviewed_by TEXT NOT NULL DEFAULT 'user',
            status TEXT NOT NULL DEFAULT 'draft',
            privacy_level TEXT NOT NULL DEFAULT 'family',
            created_at TEXT NOT NULL,
            updated_at TEXT NOT NULL
    );

    CREATE TABLE IF NOT EXISTS ai_suggestions (
            id TEXT PRIMARY KEY,
            workspace_id TEXT NOT NULL DEFAULT 'default',
            suggestion_type TEXT NOT NULL,
            source_entity_type TEXT NOT NULL DEFAULT '',
            source_entity_id TEXT NOT NULL DEFAULT '',
            proposed_data_json TEXT NOT NULL DEFAULT '{}',
            confidence_score REAL NOT NULL DEFAULT 0.85,
            status TEXT NOT NULL DEFAULT 'suggested',
            reviewed_by TEXT NOT NULL DEFAULT '',
            reviewed_at TEXT NOT NULL DEFAULT '',
            created_at TEXT NOT NULL
    );

    CREATE TABLE IF NOT EXISTS investments (
            id TEXT PRIMARY KEY,
            workspace_id TEXT NOT NULL DEFAULT 'default',
            name TEXT NOT NULL,
            asset_type TEXT NOT NULL DEFAULT 'stock',
            symbol TEXT NOT NULL DEFAULT '',
            unit_price_cents INTEGER NOT NULL DEFAULT 0,
            quantity REAL NOT NULL DEFAULT 1.0,
            currency TEXT NOT NULL DEFAULT 'EUR',
            notes TEXT NOT NULL DEFAULT '',
            created_at TEXT NOT NULL,
            updated_at TEXT NOT NULL
    );

    CREATE TABLE IF NOT EXISTS household_tasks (
            id TEXT PRIMARY KEY,
            workspace_id TEXT NOT NULL DEFAULT 'default',
            title TEXT NOT NULL,
            assigned_member_id TEXT NOT NULL DEFAULT '',
            due_date TEXT NOT NULL DEFAULT '',
            linked_entity_type TEXT NOT NULL DEFAULT '',
            linked_entity_id TEXT NOT NULL DEFAULT '',
            status TEXT NOT NULL DEFAULT 'pending',
            created_at TEXT NOT NULL,
            updated_at TEXT NOT NULL
    );

    CREATE TABLE IF NOT EXISTS rent_payments (
            id TEXT PRIMARY KEY,
            workspace_id TEXT NOT NULL DEFAULT 'default',
            apartment_id TEXT NOT NULL,
            tenant_name TEXT NOT NULL DEFAULT '',
            payment_month TEXT NOT NULL,
            amount_cents INTEGER NOT NULL DEFAULT 0,
            currency TEXT NOT NULL DEFAULT 'MKD',
            status TEXT NOT NULL DEFAULT 'received',
            created_at TEXT NOT NULL,
            updated_at TEXT NOT NULL
    );

    CREATE TABLE IF NOT EXISTS handover_packages (
            id TEXT PRIMARY KEY,
            workspace_id TEXT NOT NULL DEFAULT 'default',
            recipient_id TEXT NOT NULL,
            scope_json TEXT NOT NULL DEFAULT '[]',
            encrypted_path TEXT NOT NULL,
            access_token TEXT NOT NULL,
            expires_at TEXT NOT NULL,
            revoked_at TEXT NOT NULL DEFAULT '',
            created_at TEXT NOT NULL,
            last_access_at TEXT NOT NULL DEFAULT ''
    );

    CREATE TABLE IF NOT EXISTS audit_events (
            id TEXT PRIMARY KEY,
            workspace_id TEXT NOT NULL DEFAULT 'default',
            event_type TEXT NOT NULL,
            message_key TEXT NOT NULL,
            message_params_json TEXT NOT NULL DEFAULT '{}',
            created_at TEXT NOT NULL
    );

    CREATE TABLE IF NOT EXISTS app_settings (
            key TEXT PRIMARY KEY,
            value_json TEXT NOT NULL,
            updated_at TEXT NOT NULL
    );

    CREATE TABLE IF NOT EXISTS ml_feedback (
            id TEXT PRIMARY KEY,
            workspace_id TEXT NOT NULL DEFAULT 'default',
            document_id TEXT NOT NULL DEFAULT '',
            feedback_type TEXT NOT NULL,
            value_json TEXT NOT NULL DEFAULT '{}',
            created_at TEXT NOT NULL
    );
    """,
    )
    ensure_columns(
        conn,
        "documents",
        {
            "expiration_date": "TEXT",
            "document_number": "TEXT NOT NULL DEFAULT ''",
            "extracted_json": "TEXT NOT NULL DEFAULT '{}'",
            "analysis_json": "TEXT NOT NULL DEFAULT '{}'",
            "summary_text": "TEXT NOT NULL DEFAULT ''",
            "important_facts_json": "TEXT NOT NULL DEFAULT '[]'",
            "last_reprocessed_at": "TEXT NOT NULL DEFAULT ''",
            "sha256_hash": "TEXT NOT NULL DEFAULT ''",
            "duplicate_of_id": "TEXT NOT NULL DEFAULT ''",
            "duplicate_similarity": "REAL NOT NULL DEFAULT 0",
            "ingestion_status": "TEXT NOT NULL DEFAULT 'ready'",
            "ocr_error": "TEXT NOT NULL DEFAULT ''",
        },
    )
    ensure_columns(
        conn,
        "family_members",
        {
            "aliases": "TEXT NOT NULL DEFAULT ''",
            "profile_fields_json": "TEXT NOT NULL DEFAULT '{}'",
        },
    )
    ensure_columns(
        conn,
        "bills",
        {
            "document_id": "TEXT NOT NULL DEFAULT ''",
            "consumption_value": "REAL NOT NULL DEFAULT 0",
            "consumption_unit": "TEXT NOT NULL DEFAULT ''",
        },
    )
    ensure_columns(
        conn,
        "bill_categories",
        {
            "logo_url": "TEXT NOT NULL DEFAULT ''",
        },
    )
    conn.commit()
    conn.execute(
        "CREATE INDEX IF NOT EXISTS idx_documents_sha256 ON documents(sha256_hash)"
    )
    conn.execute(
        "CREATE INDEX IF NOT EXISTS idx_documents_ingestion ON documents(ingestion_status)"
    )
    conn.commit()
    try:
        seed_demo_data_if_empty(conn)
        sync_database_ocr_extractions(conn)
        sync_document_duplicates(conn)
        auto_link_all_documents(conn)
        sync_bill_documents()
    except Exception:
        pass
    conn.close()


def seed_demo_data_if_empty(conn: sqlite3.Connection) -> None:
    now = now_iso()
    doc_count = conn.execute("SELECT COUNT(*) FROM documents").fetchone()[0]
    if doc_count == 0:
        mem1_id = "mem_vasil"
        mem2_id = "mem_dejan"
        mem3_id = "mem_elena"
        conn.execute(
            "INSERT INTO family_members (id, workspace_id, full_name, relation, birth_date, notes, created_at, updated_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
            (
                mem1_id,
                SYSTEM_WORKSPACE,
                "Vasil Konevski",
                "Head of Household",
                "1958-04-12",
                "Passports, property deeds, pension records.",
                now,
                now,
            ),
        )
        conn.execute(
            "INSERT INTO family_members (id, workspace_id, full_name, relation, birth_date, notes, created_at, updated_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
            (
                mem2_id,
                SYSTEM_WORKSPACE,
                "Dejan Konevski",
                "Son / Engineer",
                "1988-09-24",
                "Driver license, employment contract, electronics warranties.",
                now,
                now,
            ),
        )
        conn.execute(
            "INSERT INTO family_members (id, workspace_id, full_name, relation, birth_date, notes, created_at, updated_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
            (
                mem3_id,
                SYSTEM_WORKSPACE,
                "Elena Konevska",
                "Spouse",
                "1990-11-05",
                "Health insurance policy, marriage certificate.",
                now,
                now,
            ),
        )

        apt1_id = "apt_kisela_voda"
        apt2_id = "apt_center"
        conn.execute(
            "INSERT INTO apartments (id, workspace_id, name, address, notes, created_at, updated_at) VALUES (?, ?, ?, ?, ?, ?, ?)",
            (
                apt1_id,
                SYSTEM_WORKSPACE,
                "Apartment Kisela Voda",
                "Ul. Narodni Heroi 14/2-11, Skopje",
                "Primary family apartment.",
                now,
                now,
            ),
        )
        conn.execute(
            "INSERT INTO apartments (id, workspace_id, name, address, notes, created_at, updated_at) VALUES (?, ?, ?, ?, ?, ?, ?)",
            (
                apt2_id,
                SYSTEM_WORKSPACE,
                "Center Flat",
                "Ul. Macedonia 8, Skopje",
                "Rental apartment.",
                now,
                now,
            ),
        )

        conn.execute(
            "INSERT INTO bill_categories (id, workspace_id, name, default_vendor, is_system, created_at, updated_at) VALUES (?, ?, ?, ?, ?, ?, ?)",
            ("cat_esm", SYSTEM_WORKSPACE, "ESM Snabduvanje", "ESM", 1, now, now),
        )

        conn.commit()


def sync_database_ocr_extractions(conn: sqlite3.Connection) -> None:
    rows = conn.execute(
        "SELECT id, title, document_type, issue_date, expiration_date, document_number, original_name, ocr_text, extracted_json, analysis_json FROM documents"
    ).fetchall()
    for row in rows:
        ocr_text = row["ocr_text"]
        filename = row["original_name"]
        if ocr_text:
            extracted, field_details, classification = extract_structured_fields(
                ocr_text, filename
            )
            existing = json.loads(row["extracted_json"] or "{}")
            merged = {**existing, **extracted}
            doc_type = row["document_type"]
            if doc_type == "document" and classification["document_type"] != "document":
                doc_type = classification["document_type"]
            issue_date = normalize_date(str(row["issue_date"] or "")) or normalize_date(str(extracted.get("issue_date") or ""))
            expiration_date = normalize_date(str(row["expiration_date"] or "")) or normalize_date(str(extracted.get("expiration_date") or ""))
            document_number = row["document_number"] or extracted.get("document_number", "")
            summary, important_facts = build_document_summary({
                "suggested_title": row["title"] or row["original_name"],
                "suggested_document_type": doc_type,
                "structured_fields": merged,
                "ocr_text": ocr_text,
            })
            try:
                analysis = json.loads(row["analysis_json"] or "{}")
            except (TypeError, ValueError):
                analysis = {}
            if not isinstance(analysis, dict):
                analysis = {}
            analysis.setdefault("summary_source", "rules")
            analysis.setdefault("ml_status", "disabled")
            if (
                doc_type in {"passport", "identity_card", "citizenship_record"}
                and document_number
                and not re.search(r"\d", str(document_number))
            ):
                document_number = extracted.get("document_number", "")
            conn.execute(
                """
                UPDATE documents
                SET extracted_json = ?, document_type = ?, issue_date = ?,
                    expiration_date = ?, document_number = ?, analysis_json = ?, summary_text = ?, important_facts_json = ?
                WHERE id = ?
                """,
                (
                    json.dumps(merged, ensure_ascii=False),
                    doc_type,
                    issue_date,
                    expiration_date,
                    document_number,
                    json.dumps(analysis, ensure_ascii=False),
                    summary,
                    json.dumps(important_facts, ensure_ascii=False),
                    row["id"],
                ),
            )
    conn.commit()


def iso_to_date_text(value: str | None) -> str:
    if not value:
        return ""
    try:
        return datetime.fromisoformat(value.replace("Z", "+00:00")).strftime("%d %b %Y")
    except Exception:
        return value


def parse_iso_date(value: str | None) -> date | None:
    if not value:
        return None
    try:
        return datetime.fromisoformat(value.replace("Z", "+00:00")).date()
    except Exception:
        pass
    try:
        return datetime.strptime(value, "%Y-%m-%d").date()
    except Exception:
        return None


def clean_text(value: str | None) -> str:
    return (value or "").strip()


def safe_name(filename: str) -> str:
    base = Path(filename).name
    base = re.sub(r"[^A-Za-z0-9._-]+", "_", base)
    return base or "upload.bin"


def send_file_origin_headers(handler: BaseHTTPRequestHandler) -> None:
    origin = handler.headers.get("Origin")
    if origin and origin != "null":
        handler.send_header("Access-Control-Allow-Origin", origin)
    else:
        handler.send_header("Access-Control-Allow-Origin", "*")
    handler.send_header(
        "Access-Control-Allow-Methods", "GET, POST, PUT, DELETE, OPTIONS"
    )
    handler.send_header("Access-Control-Allow-Headers", "Content-Type")
    handler.send_header("Access-Control-Allow-Private-Network", "true")


def write_response_body(handler: BaseHTTPRequestHandler, payload: bytes) -> None:
    try:
        handler.wfile.write(payload)
    except (BrokenPipeError, ConnectionResetError):
        return


def json_response(
    handler: BaseHTTPRequestHandler, payload: dict, status: int = 200
) -> None:
    body = json.dumps(payload).encode("utf-8")
    handler.send_response(status)
    handler.send_header("Content-Type", "application/json; charset=utf-8")
    send_file_origin_headers(handler)
    handler.send_header("Cache-Control", "no-store")
    handler.send_header("Content-Length", str(len(body)))
    handler.end_headers()
    write_response_body(handler, body)


def error_response(
    handler: BaseHTTPRequestHandler, message: str, status: int = 400
) -> None:
    json_response(handler, {"ok": False, "error": message}, status=status)


def fetch_all(query: str, params: tuple = ()) -> list[sqlite3.Row]:
    conn = connect()
    rows = conn.execute(query, params).fetchall()
    conn.close()
    return rows


def fetch_one(query: str, params: tuple = ()) -> sqlite3.Row | None:
    conn = connect()
    row = conn.execute(query, params).fetchone()
    conn.close()
    return row


def current_month_key() -> str:
    return date.today().strftime("%Y-%m")


def upload_storage_bytes() -> int:
    total = 0
    if UPLOAD_DIR.exists():
        for path in UPLOAD_DIR.iterdir():
            if path.is_file():
                total += path.stat().st_size
    if PHOTO_DIR.exists():
        for path in PHOTO_DIR.iterdir():
            if path.is_file():
                total += path.stat().st_size
    return total


def ocr_binary_path() -> Path:
    return DATA_DIR / "ocr-helper"


def ensure_ocr_binary() -> Path | None:
    source = ROOT / "ocr.m"
    binary = ocr_binary_path()
    if binary.exists() and binary.stat().st_mtime >= source.stat().st_mtime:
        return binary
    env = os.environ.copy()
    env.setdefault("TMPDIR", "/private/tmp")
    env.setdefault("CLANG_MODULE_CACHE_PATH", "/private/tmp/archiveos-clang-cache")
    try:
        result = subprocess.run(
            [
                "/usr/bin/xcrun",
                "clang",
                "-fobjc-arc",
                "-framework",
                "Foundation",
                "-framework",
                "AppKit",
                "-framework",
                "Vision",
                "-framework",
                "PDFKit",
                str(source),
                "-o",
                str(binary),
            ],
            capture_output=True,
            text=True,
            env=env,
        )
        if result.returncode == 0:
            return binary
    except Exception:
        pass
    return None if not binary.exists() else binary


def ocr_text_quality_score(candidate: str, languages: str = "") -> tuple[int, int, int]:
    value = clean_text(candidate or "")
    lowered = value.casefold()
    greek = sum("\u0370" <= character <= "\u03ff" for character in value)
    cyrillic = sum("\u0400" <= character <= "\u04ff" for character in value)
    latin = sum(
        ("a" <= character.casefold() <= "z")
        for character in value
        if character.isalpha()
    )
    letters = sum(character.isalpha() for character in value)
    macedonian_markers = (
        "република",
        "извод",
        "матичната",
        "книга",
        "умрените",
        "родените",
        "име",
        "презиме",
        "општина",
        "скопје",
    )
    greek_markers = (
        "ελλην",
        "πιστοποι",
        "δημο",
        "ληξιαρχ",
        "ονομα",
        "επωνυμο",
        "ημερομην",
    )
    marker_score = (
        sum(marker in lowered for marker in macedonian_markers) * 420
        + sum(marker in lowered for marker in greek_markers) * 420
    )
    requested = set(languages.split("+"))
    language_bonus = 0
    if "mkd" in requested and cyrillic > max(greek, latin):
        language_bonus += 120
    if "ell" in requested and greek > max(cyrillic, latin):
        language_bonus += 120
    dominant_script = max(greek, cyrillic, latin)
    mixed_script_penalty = max(0, (greek + cyrillic + latin) - dominant_script) * 2
    return (
        marker_score + language_bonus + (dominant_script * 8) + letters - mixed_script_penalty,
        len(value),
        dominant_script,
    )


def run_tesseract_ocr(file_path: Path) -> dict:
    tesseract_bin = "/opt/homebrew/bin/tesseract"
    if not Path(tesseract_bin).exists():
        tesseract_bin = shutil.which("tesseract") or "tesseract"

    text = ""
    language_config = configured_tesseract_languages(tesseract_bin)

    language_configs = []
    for candidate in (language_config, "ell+eng", "ell", "mkd+eng", "eng"):
        if candidate and candidate not in language_configs:
            language_configs.append(candidate)

    def read_image(image, image_path: Path | None = None) -> str:
        candidates: list[tuple[str, str]] = []
        try:
            import pytesseract

            pytesseract.pytesseract.tesseract_cmd = tesseract_bin
            for languages in language_configs:
                for psm in (6, 3, 11):
                    try:
                        candidates.append((
                            pytesseract.image_to_string(
                                image,
                                lang=languages,
                                config=f"--oem 1 --psm {psm}",
                            ),
                            languages,
                        ))
                    except Exception:
                        continue
        except Exception:
            pass

        if image_path is not None:
            for languages in language_configs:
                for psm in (6, 3, 11):
                    try:
                        completed = subprocess.run(
                            [
                                tesseract_bin,
                                str(image_path),
                                "stdout",
                                "-l",
                                languages,
                                "--oem",
                                "1",
                                "--psm",
                                str(psm),
                            ],
                            capture_output=True,
                            text=True,
                            timeout=120,
                            check=False,
                        )
                        if completed.returncode == 0:
                            candidates.append((completed.stdout or "", languages))
                    except Exception:
                        continue
        best = max(
            candidates,
            key=lambda item: ocr_text_quality_score(item[0], item[1]),
            default=("", ""),
        )
        return best[0]

    try:
        if file_path.suffix.lower() == ".pdf":
            from pdf2image import convert_from_path
            images = convert_from_path(
                str(file_path),
                first_page=1,
                last_page=3,
                poppler_path="/opt/homebrew/bin",
            )
            text = "\n".join(read_image(image) for image in images)
        else:
            text = read_image(str(file_path), file_path)
    except Exception:
        pass

    text = clean_text(text).strip()
    if text:
        return {
            "text": text,
            "pages": [{"page": 1, "text": text}],
            "source": f"tesseract-{language_config.replace('+', '-')}",
        }
    return {"text": "", "pages": [], "source": "tesseract-empty"}


def configured_tesseract_languages(tesseract_bin: str | None = None) -> str:
    preferred = ["ell", "mkd", "eng", "sqi", "deu", "spa", "fra"]
    configured = os.environ.get("ARCHIVEOS_OCR_LANGUAGES", "").strip() or str(get_app_setting("ocr_languages", "") or "").strip()
    if configured:
        requested = [
            item.strip()
            for item in re.split(r"[,+\s]+", configured)
            if item.strip()
        ]
        preferred = requested or preferred
    binary = tesseract_bin or shutil.which("tesseract") or "tesseract"
    try:
        result = subprocess.run(
            [binary, "--list-langs"],
            capture_output=True,
            text=True,
            timeout=10,
            check=False,
        )
        installed = {
            line.strip()
            for line in (result.stdout or "").splitlines()
            if re.fullmatch(r"[A-Za-z_]+", line.strip())
        }
        available = [language for language in preferred if language in installed]
        if available:
            return "+".join(available)
    except Exception:
        pass
    return "+".join(preferred)


def get_app_setting(key: str, default=None):
    try:
        conn = connect()
        row = conn.execute("SELECT value_json FROM app_settings WHERE key = ?", (key,)).fetchone()
        conn.close()
        if row is not None:
            return json.loads(row["value_json"])
    except Exception:
        pass
    return default


def set_app_setting(key: str, value) -> None:
    conn = connect()
    conn.execute(
        "INSERT INTO app_settings (key, value_json, updated_at) VALUES (?, ?, ?) ON CONFLICT(key) DO UPDATE SET value_json = excluded.value_json, updated_at = excluded.updated_at",
        (key, json.dumps(value, ensure_ascii=False), now_iso()),
    )
    conn.commit()
    conn.close()


def local_ml_settings() -> dict:
    provider = get_app_setting("ml_provider", os.environ.get("ARCHIVEOS_ML_PROVIDER", "auto"))
    model = get_app_setting("ml_model", os.environ.get("ARCHIVEOS_ML_MODEL", "llama3.2:3b"))
    endpoint = os.environ.get("ARCHIVEOS_ML_ENDPOINT", "http://127.0.0.1:11434/api/generate")
    return {"provider": str(provider or "auto").lower(), "model": str(model or "llama3.2:3b"), "endpoint": endpoint}


def local_ml_status() -> dict:
    settings = local_ml_settings()
    if settings["provider"] in {"disabled", "off", "none"}:
        return {**settings, "available": False, "status": "disabled"}
    tags_endpoint = settings["endpoint"].replace("/api/generate", "/api/tags")
    try:
        request = urllib.request.Request(tags_endpoint, headers={"Accept": "application/json"})
        with urllib.request.urlopen(request, timeout=0.8) as response:
            payload = json.loads(response.read().decode("utf-8"))
        models = [str(item.get("name", "")) for item in payload.get("models", [])]
        model_loaded = any(
            model == settings["model"] or model.startswith(f"{settings['model']}:")
            for model in models
        )
        return {**settings, "available": model_loaded, "status": "ready" if model_loaded else "model_missing", "models": models}
    except Exception as exc:
        ollama_binary = shutil.which("ollama")
        return {
            **settings,
            "available": False,
            "status": "unavailable",
            "error": str(exc),
            "ollama_installed": bool(ollama_binary),
            "start_command": "ollama serve",
            "install_command": f"ollama pull {settings['model']}",
        }


def ocr_status() -> dict:
    tesseract_binary = shutil.which("tesseract") or ("/opt/homebrew/bin/tesseract" if Path("/opt/homebrew/bin/tesseract").exists() else "")
    installed_languages: list[str] = []
    if tesseract_binary:
        try:
            result = subprocess.run([tesseract_binary, "--list-langs"], capture_output=True, text=True, timeout=10, check=False)
            installed_languages = [
                line.strip() for line in (result.stdout or "").splitlines()
                if re.fullmatch(r"[A-Za-z_]+", line.strip())
            ]
        except Exception:
            installed_languages = []
    selected = configured_tesseract_languages(tesseract_binary or None).split("+")
    missing_languages = [language for language in selected if language not in installed_languages] if installed_languages else selected
    return {
        "available": bool(tesseract_binary) or bool(ocr_binary_path().exists()),
        "tesseract_available": bool(tesseract_binary),
        "tesseract_binary": tesseract_binary,
        "installed_languages": installed_languages,
        "selected_languages": selected,
        "missing_languages": missing_languages,
        "vision_available": bool(shutil.which("xcrun") and (ROOT / "ocr.m").exists()),
        "message": "Tesseract is ready" if tesseract_binary else "Tesseract is not installed; Vision/PDF text fallback will be used",
    }


def expiry_alert_days() -> int:
    try:
        value = int(get_app_setting("expiry_alert_days", 60))
    except (TypeError, ValueError):
        value = 60
    return max(1, min(365, value))


def run_local_ml_json(prompt: str) -> dict:
    settings = local_ml_settings()
    if settings["provider"] in {"disabled", "off", "none"}:
        return {}
    payload = json.dumps({
        "model": settings["model"],
        "prompt": prompt,
        "stream": False,
        "format": "json",
        "options": {"temperature": 0.1},
    }).encode("utf-8")
    request = urllib.request.Request(
        settings["endpoint"],
        data=payload,
        headers={"Content-Type": "application/json", "Accept": "application/json"},
        method="POST",
    )
    with urllib.request.urlopen(request, timeout=45) as response:
        response_payload = json.loads(response.read().decode("utf-8"))
    output = response_payload.get("response", response_payload)
    if isinstance(output, dict):
        return output
    raw = re.sub(r"^```(?:json)?\s*|\s*```$", "", str(output or "").strip(), flags=re.I | re.S).strip()
    start, end = raw.find("{"), raw.rfind("}")
    if start < 0 or end <= start:
        return {}
    parsed = json.loads(raw[start : end + 1])
    return parsed if isinstance(parsed, dict) else {}


def run_native_ocr(file_path: Path) -> dict:
    # Try multi-lingual Tesseract first (supports Greek, Macedonian, English)
    tess_res = run_tesseract_ocr(file_path)
    if tess_res.get("text"):
        return tess_res

    binary = ensure_ocr_binary()
    if binary is None:
        return {"text": "", "pages": [], "source": "missing"}
    try:
        completed = subprocess.run(
            [str(binary), str(file_path)],
            capture_output=True,
            text=True,
            timeout=180,
            check=False,
        )
    except Exception:
        return {"text": "", "pages": [], "source": "failed"}

    stdout = (completed.stdout or "").strip()
    if not stdout:
        return {"text": "", "pages": [], "source": "empty"}

    try:
        data = json.loads(stdout)
        pages = data.get("pages", [])
        combined = "\n\n".join(
            str(p.get("text", "")).strip()
            for p in pages
            if str(p.get("text", "")).strip()
        )
        return {
            "text": clean_text(combined or data.get("text", "")),
            "pages": pages,
            "source": data.get("source", "native-ocr"),
        }
    except json.JSONDecodeError:
        return {
            "text": clean_text(stdout),
            "pages": [{"page": 1, "text": stdout}],
            "source": "native-ocr-raw",
        }


def parse_pdf_text(data: bytes) -> str:
    texts: list[str] = []
    for match in re.finditer(rb"stream\r?\n(.*?)\r?\nendstream", data, flags=re.S):
        chunk = match.group(1)
        decoded_chunks = [chunk]
        for method in (
            lambda b: zlib.decompress(b),
            lambda b: zlib.decompress(b, -15),
        ):
            try:
                decoded_chunks.append(method(chunk))
                break
            except Exception:
                continue
        for decoded in decoded_chunks:
            try:
                text = decoded.decode("utf-8", errors="ignore")
                texts.extend(extract_pdf_strings(text))
            except Exception:
                continue
    combined = "\n".join(filter(None, (t.strip() for t in texts)))
    return combined.strip()


def extract_pdf_strings(blob: str) -> list[str]:
    results: list[str] = []
    patterns = [
        re.compile(r"\((?:\\.|[^\\)])*\)\s*Tj"),
        re.compile(r"\[(.*?)\]\s*TJ", flags=re.S),
        re.compile(r"<([0-9A-Fa-f\s]+)>\s*Tj"),
    ]

    for pattern in patterns:
        for match in pattern.finditer(blob):
            token = match.group(0)
            if token.startswith("["):
                inner = match.group(1)
                parts = re.findall(r"\((?:\\.|[^\\)])*\)", inner)
                for part in parts:
                    results.append(unescape_pdf_string(part[1:-1]))
            elif token.startswith("<"):
                hex_text = match.group(1).replace(" ", "")
                try:
                    results.append(
                        bytes.fromhex(hex_text).decode("utf-8", errors="ignore")
                    )
                except Exception:
                    continue
            else:
                results.append(
                    unescape_pdf_string(token[token.find("(") + 1 : token.rfind(")")])
                )

    return [item for item in results if item.strip()]


def unescape_pdf_string(value: str) -> str:
    value = value.replace(r"\(", "(").replace(r"\)", ")").replace(r"\\", "\\")
    value = re.sub(r"\\(\d{1,3})", lambda m: chr(int(m.group(1), 8)), value)
    value = value.replace(r"\n", "\n").replace(r"\r", "\r").replace(r"\t", "\t")
    return value


DOCUMENT_RULES = [
    (
        "contract",
        "legal",
        (
            "contract",
            "agreement",
            "договор",
            "договор за закуп",
            "договор за соработка",
            "договор за продажба",
            "договор за наем",
        ),
    ),
    (
        "lease_agreement",
        "property",
        (
            "lease agreement",
            "rental agreement",
            "договор за закуп на стан",
            "договор за наем",
        ),
    ),
    (
        "birth_certificate",
        "civil",
        (
            "birth certificate",
            "certificate of birth",
            "извод од матичната книга на родени",
            "матичната книга на родените",
            "извод на родени",
            "управа за водење на матичните книги",
            "rodeni",
        ),
    ),
    (
        "marriage_certificate",
        "civil",
        (
            "marriage certificate",
            "certificate of marriage",
            "извод од матичната книга на венчани",
            "матичната книга на венчаните",
        ),
    ),
    (
        "death_certificate",
        "civil",
        (
            "death certificate",
            "certificate of death",
            "извод од матичната книга на умрени",
            "матичната книга на умрените",
        ),
    ),
    (
        "passport",
        "identity",
        ("passport", "travel document", "патна исправа", "пасош"),
    ),
    (
        "identity_card",
        "identity",
        (
            "national id",
            "id card",
            "identity card",
            "лична карта",
            "лична карта за идентификација",
        ),
    ),
    (
        "warranty",
        "home",
        ("warranty", "guarantee certificate", "гаранција", "гарантен лист"),
    ),
    (
        "insurance_policy",
        "insurance",
        ("insurance policy", "policy number", "полиса за осигурување"),
    ),
    (
        "citizenship_record",
        "legal",
        (
            "citizenship certificate",
            "citizenship record",
            "државјанство",
            "државзанство",
            "уверение за државјанство",
        ),
    ),
    (
        "legal_filing",
        "legal",
        (
            "court filing",
            "court order",
            "судско решение",
            "решение",
            "εκθεσις",
            "έκθεσις",
            "εκθεσις αναγκαστικης",
            "εκθεσισ αναγκαστικησ",
            "αναγκαστικη κατασχεση",
            "αναγκαστικής κατάσχεσης",
            "αναγκαστικησ κατασχεσεωσ",
            "κινητης περιουσιας",
            "κινητής περιουσίας",
            "κινητησ περιουσιασ",
            "οφειλετου",
            "οφειλέτου",
        ),
    ),
    (
        "utility_bill",
        "utility",
        (
            "utility bill",
            "electricity bill",
            "water bill",
            "gas bill",
            "евн",
            "сметка за електрична",
            "сметка за вода",
            "сметка за гас",
            "есм",
            "топлификација",
        ),
    ),
    (
        "invoice",
        "finance",
        (
            "invoice",
            "proinvoice",
            "proforma invoice",
            "facture",
            "faktura",
            "фактура",
        ),
    ),
    ("receipt", "finance", ("fiscal receipt", "фискална сметка")),
    (
        "tax_document",
        "finance",
        ("tax return", "tax assessment", "даночно решение", "данок"),
    ),
    (
        "statement",
        "finance",
        ("bank statement", "account statement", "извод од сметка"),
    ),
    ("rent_statement", "property", ("rent statement", "rent payment")),
    (
        "manual",
        "home",
        ("user manual", "instruction manual", "упатство за употреба"),
    ),
    ("certificate", "civil", ("certificate", "уверение", "потврда")),
    (
        "document",
        "old_documents",
        (
            "old document",
            "old paperwork",
            "legacy document",
            "archived document",
            "historical document",
        ),
    ),
]

CYRILLIC_TO_LATIN = {
    "а": "a",
    "б": "b",
    "в": "v",
    "г": "g",
    "ѓ": "gj",
    "д": "d",
    "е": "e",
    "ж": "zh",
    "з": "z",
    "ѕ": "dz",
    "и": "i",
    "ј": "j",
    "к": "k",
    "л": "l",
    "љ": "lj",
    "м": "m",
    "н": "n",
    "њ": "nj",
    "о": "o",
    "п": "p",
    "р": "r",
    "с": "s",
    "т": "t",
    "ќ": "kj",
    "у": "u",
    "ф": "f",
    "х": "h",
    "ц": "c",
    "ч": "ch",
    "џ": "dj",
    "ш": "sh",
    "щ": "shch",
    "ъ": "a",
    "ы": "y",
    "ь": "",
    "э": "e",
    "ю": "yu",
    "я": "ya",
    "ё": "e",
}

LATIN_DIACRITICS = {
    "č": "ch",
    "ć": "c",
    "š": "sh",
    "ž": "zh",
    "đ": "dj",
    "ä": "a",
    "ö": "o",
    "ü": "u",
}


def transliterate_to_latin(text: str) -> str:
    if not text:
        return ""
    res = []
    for char in text.lower():
        if char in CYRILLIC_TO_LATIN:
            res.append(CYRILLIC_TO_LATIN[char])
        elif char in LATIN_DIACRITICS:
            res.append(LATIN_DIACRITICS[char])
        else:
            res.append(char)
    return "".join(res)


def get_simplified(text: str) -> str:
    res = text
    for char_from, char_to in [
        ("zh", "z"),
        ("ch", "c"),
        ("sh", "s"),
        ("gj", "g"),
        ("kj", "k"),
        ("lj", "l"),
        ("nj", "n"),
        ("dj", "d"),
        ("dz", "z"),
    ]:
        res = res.replace(char_from, char_to)
    return res


def normalize_for_matching(value: str) -> str:
    if not value:
        return ""
    text = transliterate_to_latin(value)
    text = text.casefold().replace("ё", "е")
    text = text.replace("ь", "j").replace("jj", "j")
    text = re.sub(r"[\]\[|]", "j", text)
    text = re.sub(r"[^\w\s/-]", " ", text, flags=re.UNICODE)
    return re.sub(r"\s+", " ", text).strip()


def is_member_in_text(full_name: str, blob: str) -> bool:
    norm_name = normalize_for_matching(full_name)
    norm_blob = normalize_for_matching(blob)
    if not norm_name or not norm_blob:
        return False

    simple_name = get_simplified(norm_name)
    simple_blob = get_simplified(norm_blob)

    if norm_name in norm_blob or simple_name in simple_blob:
        return True

    parts_norm = [p for p in norm_name.split() if len(p) >= 3 and p not in ("-", "ros")]
    parts_simple = [
        p for p in simple_name.split() if len(p) >= 3 and p not in ("-", "ros")
    ]

    if parts_norm and all(p in norm_blob for p in parts_norm):
        return True
    if parts_simple and all(p in simple_blob for p in parts_simple):
        return True

    return False


def classify_document(text: str, filename: str) -> dict:
    text_blob = normalize_for_matching(text)
    filename_blob = normalize_for_matching(
        Path(filename).stem.replace("_", " ").replace("-", " ")
    )
    best = {
        "document_type": "document",
        "category": "general",
        "confidence": 0.34,
        "evidence": "",
    }
    best_score = 0

    for doc_type, category, phrases in DOCUMENT_RULES:
        matches = []
        score = 0
        for phrase in phrases:
            normalized_phrase = normalize_for_matching(phrase)
            if not normalized_phrase:
                continue

            if normalized_phrase in filename_blob:
                matches.append(f"filename: {phrase}")
                score += 8
            if normalized_phrase in text_blob:
                matches.append(phrase)
                score += 8 if len(normalized_phrase) > 10 else 5

        if score > best_score:
            best_score = score
            best = {
                "document_type": doc_type,
                "category": category,
                "confidence": min(0.99, 0.58 + (score * 0.055)),
                "evidence": ", ".join(matches[:3]),
            }

    return best


def detect_document_type(text: str, filename: str) -> tuple[str, str]:
    classification = classify_document(text, filename)
    return classification["document_type"], classification["category"]


def extract_dates(text: str) -> list[str]:
    found: list[str] = []
    patterns = [
        r"\b(\d{4}-\d{2}-\d{2})\b",
        r"\b(\d{1,2}[./-]\d{1,2}[./-]\d{2,4})\b",
        r"\b(\d{1,2}\s+[A-Za-z]{3,9}\s+\d{4})\b",
        r"\b(\d{1,2}\s*(?:\([^)]{1,40}\)\s*)?[^\W\d_]{3,16}\s+\d{4})\b",
    ]
    for pattern in patterns:
        for match in re.findall(pattern, text, flags=re.UNICODE):
            normalized = normalize_date(match)
            if normalized and normalized not in found:
                found.append(normalized)
    return found


def normalize_date(value: str) -> str | None:
    raw = re.sub(r"\([^)]*\)", " ", value.strip())
    raw = re.sub(r"\s+", " ", raw).strip(" .,")
    try:
        return datetime.fromisoformat(raw).date().isoformat()
    except Exception:
        pass

    for fmt in (
        "%d/%m/%Y",
        "%d-%m-%Y",
        "%d.%m.%Y",
        "%m/%d/%Y",
        "%d/%m/%y",
        "%d-%m-%y",
        "%d.%m.%y",
        "%Y/%m/%d",
        "%Y.%m.%d",
        "%d %b %Y",
        "%d %B %Y",
    ):
        try:
            return datetime.strptime(raw, fmt).date().isoformat()
        except Exception:
            continue

    m = re.match(r"^(\d{1,2})\s+([^\W\d_]+)\s+(\d{4})$", raw, flags=re.UNICODE)
    if m:
        day_str, month_str, year_str = m.groups()
        month_num = parse_month_name(month_str)
        if month_num is not None:
            try:
                dt = date(int(year_str), month_num, int(day_str))
                return dt.isoformat()
            except ValueError:
                return None

    return None


def parse_month_name(name: str) -> int | None:
    norm = name.casefold()
    return MONTHS.get(norm)


def extract_name_candidates(text: str) -> list[str]:
    candidates: list[str] = []
    lines = [line.strip() for line in text.splitlines() if line.strip()]
    for line in lines:
        if len(line) > 80:
            continue
        if re.search(
            r"\b(?:Name|Holder|Person|Issued to|Applicant|Member)\b",
            line,
            flags=re.I,
        ):
            stripped = re.sub(
                r"^(?:Name|Holder|Person|Issued to|Applicant|Member)\s*[:\-]?\s*",
                "",
                line,
                flags=re.I,
            )
            if stripped and stripped not in candidates:
                candidates.append(stripped)
    if not candidates:
        for line in lines[:8]:
            if re.match(r"^[A-ZΑ-Ω][A-Za-zΑ-Ωα-ω\s.'-]{3,}$", line):
                if line not in candidates:
                    candidates.append(line)
    return candidates[:5]


def extract_document_number(text: str) -> str:
    patterns = [
        r"(?:document|doc|certificate|passport|id|identity|license|invoice|bill|policy|reference|file)\s*(?:no\.?|number|#)?\s*[:\-]?\s*([A-Z0-9][A-Z0-9\-\/]{3,})",
        r"\b(?:no\.?|number|ref\.?|reference)\s*[:\-]?\s*([A-Z0-9][A-Z0-9\-\/]{3,})",
    ]
    for pattern in patterns:
        match = re.search(pattern, text, flags=re.I)
        if match:
            candidate = match.group(1).strip()
            if not re.search(r"\d", candidate):
                continue
            if parse_iso_date(candidate):
                continue
            if re.fullmatch(r"\d{4}-\d{2}-\d{2}", candidate):
                continue
            return candidate
    return ""


def extract_money_amount(text: str) -> str:
    patterns = [
        r"(?:€|EUR|eur)\s*([0-9][0-9.,]{0,12})",
        r"(?:\$|USD|usd)\s*([0-9][0-9.,]{0,12})",
        r"(?:MKD|mkd)\s*([0-9][0-9.,]{0,12})",
        r"\b([0-9]{1,3}(?:[.,][0-9]{3})*(?:[.,][0-9]{2}))\b",
    ]
    for pattern in patterns:
        match = re.search(pattern, text)
        if match:
            return match.group(1).replace(",", ".").strip()
    return ""


FIELD_LABELS = {
    "document_type": "Document type",
    "category": "Category",
    "full_name": "Full name",
    "first_name": "First name",
    "last_name": "Last name",
    "sex": "Sex",
    "birth_date": "Birth date",
    "birth_time": "Birth time",
    "birth_place": "Birth place",
    "citizenship": "Citizenship",
    "personal_number": "Personal number",
    "municipality": "Municipality",
    "city": "City",
    "registry_entry_number": "Registry entry",
    "registry_year": "Registry year",
    "father_first_name": "Father first name",
    "father_last_name": "Father last name",
    "father_personal_number": "Father personal number",
    "father_address": "Father address",
    "mother_first_name": "Mother first name",
    "mother_last_name": "Mother last name",
    "mother_maiden_name": "Mother maiden name",
    "mother_personal_number": "Mother personal number",
    "mother_address": "Mother address",
    "issue_date": "Issue date",
    "expiration_date": "Expiration date",
    "document_number": "Document number",
    "issuer": "Issuing authority",
    "registrar": "Registrar",
    "security_serial": "Security serial",
    "remarks": "Remarks",
    "amount": "Amount",
    "currency": "Currency",
    "invoice_number": "Invoice number",
    "account_number": "Account number",
    "address": "Address",
    "tax_id": "Tax ID / EDB",
    "iban": "IBAN Account",
    "swift": "SWIFT / BIC",
    "phone": "Phone number",
    "email": "Email address",
    "meter_number": "Meter ID",
    "policy_number": "Policy number",
    "serial_number": "Serial number",
    "model_number": "Model number",
    "due_date": "Due date",
    "billing_period": "Billing period",
    "subtotal_amount": "Subtotal amount",
    "tax_amount": "Tax amount",
    "insured_item": "Insured item / Product",
    "mrz": "Machine Readable Zone",
    "parties": "Contract parties",
}

CYRILLIC_HOMOGLYPHS = str.maketrans(
    {
        "A": "А",
        "B": "В",
        "C": "С",
        "E": "Е",
        "H": "Н",
        "J": "Ј",
        "K": "К",
        "M": "М",
        "O": "О",
        "P": "Р",
        "T": "Т",
        "X": "Х",
        "Y": "У",
    }
)


def repair_ocr_value(value: str, prefer_cyrillic: bool = False) -> str:
    repaired = clean_text(value).strip(" \t:;-")
    has_greek = any(
        "\u0370" <= c <= "\u03ff" or "\u1f00" <= c <= "\u1fff" for c in repaired
    )
    if prefer_cyrillic and not has_greek:
        repaired = repaired.translate(CYRILLIC_HOMOGLYPHS)
        replacements = (
            (r"\bСКОЈЕ\b", "СКОПЈЕ"),
            (r"\bСКОНЈЕ\b", "СКОПЈЕ"),
            (r"\bСКОПЛЕ\b", "СКОПЈЕ"),
            (r"\bСКОЛЛЕ\b", "СКОПЈЕ"),
            (r"\bГРЦИЛА\b", "ГРЦИЈА"),
            (r"\bМАКЕДОНИА\b", "МАКЕДОНИЈА"),
            (r"\bГРАГАНИН\b", "ГРАЃАНИН"),
            (r"\bРАГАНЕ\b", "РАЃАЊЕ"),
            (r"\bВОДЕНЬЕ\b", "ВОДЕЊЕ"),
            (r"\bБРОЛ\b", "БРОЈ"),
            (r"\bМАРЈА\b", "МАРИЈА"),
            (r"\bЈАСР\b", "ЈАСИР"),
        )
        for pattern, replacement in replacements:
            repaired = re.sub(pattern, replacement, repaired, flags=re.I)
    return re.sub(r"\s+", " ", repaired).strip()


class FieldCollector:
    def __init__(self) -> None:
        self.fields: dict[str, str] = {}
        self._details: dict[str, dict] = {}

    def add(
        self,
        key: str,
        value: str | int | float | None,
        confidence: float,
        evidence: str = "",
        source_page: int = 1,
    ) -> None:
        if value is None:
            return
        cleaned = clean_text(str(value)).strip()
        if not cleaned:
            return
        current = self._details.get(key)
        if current and float(current["confidence"]) > confidence:
            return
        self.fields[key] = cleaned
        self._details[key] = {
            "key": key,
            "label": FIELD_LABELS.get(key, key.replace("_", " ").title()),
            "value": cleaned,
            "confidence": round(max(0.0, min(1.0, confidence)), 2),
            "evidence": clean_text(evidence)[:240],
            "page": source_page,
        }

    def details(self) -> list[dict]:
        return [self._details[key] for key in self.fields if key in self._details]


def find_line(
    lines: list[str],
    aliases: tuple[str, ...] | list[str],
    start: int = 0,
    end: int | None = None,
    exact: bool = False,
) -> int | None:
    normalized_aliases = [normalize_for_matching(alias) for alias in aliases]
    for index in range(
        max(0, start), min(len(lines), end if end is not None else len(lines))
    ):
        normalized_line = normalize_for_matching(lines[index])
        for alias in normalized_aliases:
            if exact and normalized_line == alias:
                return index
            if not exact and alias and alias in normalized_line:
                return index
    return None


def next_non_label_value(
    lines: list[str],
    index: int | None,
    stop: int | None = None,
    skip_aliases: tuple[str, ...] = (),
    max_distance: int = 5,
) -> tuple[str, str]:
    if index is None:
        return "", ""
    normalized_skips = [normalize_for_matching(alias) for alias in skip_aliases]
    upper_bound = min(
        len(lines), stop if stop is not None else len(lines), index + max_distance + 1
    )
    for candidate_index in range(index + 1, upper_bound):
        candidate = lines[candidate_index].strip()
        normalized = normalize_for_matching(candidate)
        if not candidate or any(
            alias and alias in normalized for alias in normalized_skips
        ):
            continue
        return candidate, f"{lines[index]} -> {candidate}"
    return "", ""


def likely_table_value(value: str) -> bool:
    letters = [character for character in value if character.isalpha()]
    if not letters or len(value) > 120:
        return False
    uppercase = sum(1 for character in letters if character.isupper())
    return uppercase / len(letters) >= 0.72


def collect_table_values(
    lines: list[str], start: int, end: int, excluded: tuple[str, ...] = ()
) -> list[str]:
    values: list[str] = []
    normalized_excluded = [normalize_for_matching(alias) for alias in excluded]
    for line in lines[max(0, start) : min(len(lines), end)]:
        normalized = normalize_for_matching(line)
        if any(alias and alias in normalized for alias in normalized_excluded):
            continue
        if likely_table_value(line) or re.fullmatch(
            r"[A-ZА-ЯЃЌЈЉЊЏ0-9][A-ZА-ЯЃЌЈЉЊЏ0-9 ./,-]{1,}", line
        ):
            values.append(line.strip())
    return values


def extract_labeled_date(text: str, labels: tuple[str, ...]) -> tuple[str, str]:
    for label in labels:
        pattern = rf"{re.escape(label)}\s*(?:[:#\-/]\s*)*(\d{{4}}-\d{{2}}-\d{{2}}|\d{{1,2}}[./-]\d{{1,2}}[./-]\d{{2,4}}|\d{{1,2}}\s+[^\n]{{2,32}}\s+\d{{4}})"
        match = re.search(pattern, text, flags=re.I | re.UNICODE)
        if match:
            normalized = normalize_date(match.group(1))
            if normalized:
                return normalized, match.group(0)
    return "", ""


def extract_generic_fields(
    text: str, lines: list[str], collector: FieldCollector
) -> None:
    generic_labels = {
        "full_name": ("full name", "name of holder", "issued to", "applicant"),
        "document_number": (
            "document number",
            "certificate number",
            "reference number",
            "policy number",
        ),
        "invoice_number": ("invoice number", "invoice no", "invoice #"),
        "account_number": ("account number", "customer number", "customer no"),
        "address": (
            "service address",
            "property address",
            "billing address",
            "address",
        ),
        "issuer": ("issued by", "issuer", "issuing authority", "provider", "vendor"),
    }
    for key, aliases in generic_labels.items():
        for alias in aliases:
            pattern = rf"\b{re.escape(alias)}\b\s*[:#-]?\s*([^\n]{{2,120}})"
            match = re.search(pattern, text, flags=re.I)
            if match:
                collector.add(key, match.group(1), 0.9, match.group(0))
                break

    issue_date, issue_evidence = extract_labeled_date(
        text,
        ("issue date", "date issued", "issued on", "invoice date", "statement date"),
    )
    expiration_date, expiration_evidence = extract_labeled_date(
        text,
        (
            "expiration date",
            "expiry date",
            "date of expiry",
            "date of expiration",
            "date d'expiration",
            "expires",
            "valid until",
            "valid through",
            "valid thru",
            "важи до",
            "датум на истекување",
        ),
    )
    collector.add("issue_date", issue_date, 0.93, issue_evidence)
    collector.add("expiration_date", expiration_date, 0.93, expiration_evidence)

    if "document_number" not in collector.fields:
        number = extract_document_number(text)
        collector.add("document_number", number, 0.76, number)

    amount = extract_money_amount(text)
    collector.add("amount", amount, 0.84, amount)
    lower = text.casefold()
    if "eur" in lower or "€" in text:
        collector.add("currency", "EUR", 0.98, "EUR / €")
    elif "mkd" in lower or "денари" in lower:
        collector.add("currency", "MKD", 0.9, "MKD / ден")
    elif "usd" in lower or "$" in text:
        collector.add("currency", "USD", 0.98, "USD / $")


def extract_birth_certificate_fields(
    text: str, lines: list[str], collector: FieldCollector
) -> None:
    parents_index = find_line(
        lines, ("податоци за родителите", "parents' details", "parents details")
    ) or len(lines)
    title_index = (
        find_line(lines, ("извод од матичната книга на родени", "birth certificate"))
        or 0
    )

    municipality_index = find_line(
        lines, ("општина", "municipality"), title_index, parents_index
    )
    municipality, evidence = next_non_label_value(
        lines, municipality_index, parents_index, ("град", "city"), 3
    )
    municipality = repair_ocr_value(municipality, prefer_cyrillic=True)
    collector.add("municipality", municipality, 0.84, evidence)

    city_index = find_line(
        lines, ("град", "city"), title_index, parents_index, exact=True
    )
    city, city_evidence = next_non_label_value(
        lines,
        city_index,
        parents_index,
        ("во матичната", "registry", "тековен"),
        2,
    )
    city = repair_ocr_value(city, prefer_cyrillic=True)
    if not city or len(city) > 30:
        city = municipality
        city_evidence = (
            f"inferred from municipality: {municipality}" if municipality else ""
        )
    collector.add(
        "city",
        city,
        0.72 if city_evidence.startswith("inferred") else 0.82,
        city_evidence,
    )

    entry_index = find_line(
        lines,
        ("тековен број", "тековен бро", "registry entry"),
        title_index,
        parents_index,
    )
    entry_value, entry_evidence = next_non_label_value(
        lines, entry_index, parents_index, ("за година",), 3
    )
    entry_match = re.search(r"\b\d{2,8}\b", entry_value)
    collector.add(
        "registry_entry_number",
        entry_match.group(0) if entry_match else "",
        0.95,
        entry_evidence,
    )

    year_index = find_line(
        lines, ("за година", "registry year"), title_index, parents_index
    )
    year_value, year_evidence = next_non_label_value(
        lines, year_index, parents_index, ("запишано",), 3
    )
    year_match = re.search(r"\b(?:18|19|20)\d{2}\b", year_value)
    collector.add(
        "registry_year", year_match.group(0) if year_match else "", 0.94, year_evidence
    )

    name_index = find_line(
        lines, ("име", "first name"), title_index, parents_index, exact=True
    )
    first_name, first_name_evidence = next_non_label_value(
        lines,
        name_index,
        parents_index,
        ("пол", "презиме", "sex", "surname"),
        3,
    )
    first_name = repair_ocr_value(first_name, prefer_cyrillic=True)
    collector.add("first_name", first_name, 0.98, first_name_evidence)

    surname_index = find_line(
        lines,
        ("презиме", "surname", "last name"),
        title_index,
        parents_index,
        exact=True,
    )
    last_name, last_name_evidence = next_non_label_value(
        lines,
        surname_index,
        parents_index,
        ("пол", "ден месец", "date of birth"),
        3,
    )
    last_name = repair_ocr_value(last_name, prefer_cyrillic=True)
    collector.add("last_name", last_name, 0.98, last_name_evidence)
    if first_name and last_name:
        collector.add(
            "full_name",
            f"{first_name} {last_name}",
            0.98,
            f"{first_name_evidence}; {last_name_evidence}",
        )

    subject_lines = lines[name_index or title_index : parents_index]
    sex = ""
    sex_evidence = ""
    for line in subject_lines:
        lowered = line.strip().lower()
        normalized = normalize_for_matching(line)
        if lowered in {"машки", "male", "m", "м"} or normalized in {"maski", "male", "m"}:
            sex, sex_evidence = "Male", line
            break
        if lowered in {"женски", "female", "f", "ж"} or normalized in {"zenski", "female", "f"}:
            sex, sex_evidence = "Female", line
            break
    collector.add("sex", sex, 0.98, sex_evidence)

    birth_date_index = find_line(
        lines,
        (
            "ден месец година и час",
            "датум и час на раѓање",
            "датум и час на рагане",
            "date and time of birth",
        ),
        title_index,
        parents_index,
    )
    birth_place_index = find_line(
        lines,
        ("место на раѓање", "место на рагане", "place of birth"),
        title_index,
        parents_index,
    )
    birth_section = "\n".join(
        lines[
            (birth_date_index + 1 if birth_date_index is not None else title_index) : (
                birth_place_index if birth_place_index is not None else parents_index
            )
        ]
    )
    birth_dates = extract_dates(birth_section)
    collector.add(
        "birth_date", birth_dates[0] if birth_dates else "", 0.96, birth_section[:180]
    )
    time_match = re.search(r"\b([01]?\d|2[0-3]):[0-5]\d\b", birth_section)
    collector.add(
        "birth_time",
        time_match.group(0) if time_match else "",
        0.97,
        time_match.group(0) if time_match else "",
    )

    citizenship_index = find_line(
        lines,
        ("државјанство", "државзанство", "citizenship", "nationality"),
        title_index,
        parents_index,
    )
    birth_place, birth_place_evidence = next_non_label_value(
        lines,
        birth_place_index,
        citizenship_index,
        ("државјанство", "државзанство", "citizenship"),
        3,
    )
    collector.add(
        "birth_place",
        repair_ocr_value(birth_place, prefer_cyrillic=True),
        0.95,
        birth_place_evidence,
    )

    personal_number_index = find_line(
        lines,
        ("матичен број", "матичен бро", "personal number", "personal identification"),
        title_index,
        parents_index,
    )
    citizenship, citizenship_evidence = next_non_label_value(
        lines,
        citizenship_index,
        personal_number_index,
        ("матичен број", "матичен бро", "personal number"),
        3,
    )
    collector.add(
        "citizenship",
        repair_ocr_value(citizenship, prefer_cyrillic=True),
        0.95,
        citizenship_evidence,
    )

    personal_number, personal_number_evidence = next_non_label_value(
        lines,
        personal_number_index,
        parents_index,
        ("податоци за родителите",),
        3,
    )
    personal_match = re.search(r"\b\d{9,16}\b", personal_number)
    collector.add(
        "personal_number",
        personal_match.group(0) if personal_match else "",
        0.99,
        personal_number_evidence,
    )

    parent_name_index = find_line(
        lines, ("име", "first name"), parents_index, exact=True
    )
    parent_surname_index = find_line(
        lines, ("презиме", "surname"), parent_name_index or parents_index
    )
    parent_number_index = find_line(
        lines,
        ("матичен број", "матичен бро", "personal number"),
        (
            (parent_surname_index + 1)
            if parent_surname_index is not None
            else parents_index
        ),
    )
    address_index = find_line(
        lines, ("живеалиште и адреса", "address"), parent_number_index or parents_index
    )
    remarks_index = find_line(
        lines, ("забелешки", "remarks", "notes"), address_index or parents_index
    )

    parent_names = collect_table_values(
        lines,
        (parent_name_index + 1) if parent_name_index is not None else parents_index,
        parent_surname_index if parent_surname_index is not None else parents_index,
        ("татко", "мајка", "father", "mother", "име"),
    )
    parent_names = [
        repair_ocr_value(value, prefer_cyrillic=True) for value in parent_names
    ]
    if parent_names:
        collector.add(
            "father_first_name", parent_names[0], 0.91, " / ".join(parent_names)
        )
    if len(parent_names) > 1:
        collector.add(
            "mother_first_name", parent_names[1], 0.91, " / ".join(parent_names)
        )

    parent_surnames = collect_table_values(
        lines,
        (
            (parent_surname_index + 1)
            if parent_surname_index is not None
            else parents_index
        ),
        parent_number_index if parent_number_index is not None else parents_index,
        ("презиме", "моминско", "surname"),
    )
    parent_surnames = [
        repair_ocr_value(value, prefer_cyrillic=True) for value in parent_surnames
    ]
    if parent_surnames:
        collector.add(
            "father_last_name", parent_surnames[0], 0.91, " / ".join(parent_surnames)
        )
    if len(parent_surnames) > 1:
        collector.add(
            "mother_last_name", parent_surnames[1], 0.91, " / ".join(parent_surnames)
        )
    maiden = next(
        (
            value
            for value in parent_surnames[2:]
            if normalize_for_matching(value).startswith(("rod", "род"))
        ),
        "",
    )
    if maiden:
        maiden = re.sub(r"^РОД\.?\s*", "", maiden, flags=re.I)
        collector.add("mother_maiden_name", maiden, 0.89, " / ".join(parent_surnames))

    if parent_number_index is not None:
        parent_number_lines = lines[
            parent_number_index
            + 1 : address_index if address_index is not None else remarks_index
        ]
        parent_numbers = []
        for line in parent_number_lines:
            match = re.fullmatch(r"\s*(\d{3,16})\s*", line)
            if match:
                parent_numbers.append(match.group(1))
        if parent_numbers:
            collector.add(
                "father_jmbg", parent_numbers[0], 0.9, " / ".join(parent_numbers)
            )
            collector.add(
                "father_personal_number",
                parent_numbers[0],
                0.86,
                " / ".join(parent_numbers),
            )
        if len(parent_numbers) > 1:
            collector.add(
                "mother_personal_number",
                parent_numbers[1],
                0.86,
                " / ".join(parent_numbers),
            )

    parent_addresses = collect_table_values(
        lines,
        (address_index + 1) if address_index is not None else parents_index,
        remarks_index if remarks_index is not None else len(lines),
        ("живеалиште", "адреса", "станот"),
    )
    parent_addresses = [
        repair_ocr_value(value, prefer_cyrillic=True) for value in parent_addresses
    ]
    if parent_addresses:
        collector.add(
            "father_address", parent_addresses[0], 0.82, " / ".join(parent_addresses)
        )
    if len(parent_addresses) > 1:
        collector.add(
            "mother_address", parent_addresses[1], 0.82, " / ".join(parent_addresses)
        )

    footer_number_index = find_line(
        lines,
        ("бр", "no"),
        (remarks_index + 1) if remarks_index is not None else parents_index,
        exact=True,
    )
    issue_window_end = min(
        len(lines),
        (footer_number_index + 8) if footer_number_index is not None else len(lines),
    )
    footer_window = (
        "\n".join(lines[footer_number_index:issue_window_end])
        if footer_number_index is not None
        else ""
    )
    footer_dates = extract_dates(footer_window)
    collector.add(
        "issue_date", footer_dates[-1] if footer_dates else "", 0.94, footer_window
    )

    document_number = ""
    if footer_number_index is not None:
        for line in lines[footer_number_index:issue_window_end]:
            for candidate in re.findall(r"\b\d{3,8}\b", line):
                if candidate in {date_value[:4] for date_value in footer_dates}:
                    continue
                if len(candidate) == 4 and 1800 <= int(candidate) <= 2100:
                    continue
                document_number = candidate
                break
            if document_number:
                break
    collector.add("document_number", document_number, 0.9, footer_window)

    issuer_index = find_line(
        lines,
        (
            "управа за водење на матичните",
            "управа за воденье на матичните",
            "civil registry",
        ),
        footer_number_index or parents_index,
    )
    if issuer_index is not None:
        issuer_parts = [lines[issuer_index]]
        if (
            issuer_index + 1 < len(lines)
            and find_line(lines, ("книги", "ниги"), issuer_index + 1, issuer_index + 2)
            is not None
        ):
            issuer_parts.append(lines[issuer_index + 1])
        issuer = repair_ocr_value(" ".join(issuer_parts), prefer_cyrillic=True)
        issuer = re.sub(r"\bВОДЕЊЕ\b", "ВОДЕЊЕ", issuer, flags=re.I)
        issuer = re.sub(r"\bНИГИ\b", "КНИГИ", issuer, flags=re.I)
        collector.add("issuer", issuer, 0.91, " / ".join(issuer_parts))

    if remarks_index is not None:
        remarks_end = (
            footer_number_index
            if footer_number_index is not None
            else min(len(lines), remarks_index + 4)
        )
        remarks = " ".join(lines[remarks_index + 1 : remarks_end]).strip()
        collector.add(
            "remarks", repair_ocr_value(remarks, prefer_cyrillic=True), 0.9, remarks
        )

    if issuer_index is not None:
        for line in lines[issuer_index + 1 : min(len(lines), issuer_index + 7)]:
            serial_match = re.fullmatch(r"\s*([PР]?\d{7,10})\s*", line, flags=re.I)
            if serial_match:
                collector.add("security_serial", serial_match.group(1), 0.82, line)
            normalized = normalize_for_matching(line)
            if (
                likely_table_value(line)
                and not re.search(r"\d", line)
                and "матичар" not in normalized
                and "м п" not in normalized
                and not any(
                    kw in normalized for kw in ["книги", "ниги", "управа", "матичните"]
                )
            ):
                collector.add(
                    "registrar",
                    repair_ocr_value(line, prefer_cyrillic=True),
                    0.78,
                    line,
                )


CYRILLIC_KEY_MAP = {
    "матичен_број": "personal_number",
    "ембг": "personal_number",
    "екмбг": "personal_number",
    "матичен_бр": "personal_number",
    "број_на_документ": "document_number",
    "документ_бр": "document_number",
    "број_на_пасош": "document_number",
    "број_на_лична_карта": "document_number",
    "датум_на_издавање": "issue_date",
    "издаден_на": "issue_date",
    "важи_до": "expiration_date",
    "датум_на_истекување": "expiration_date",
    "име_и_презиме": "full_name",
    "сопственик": "full_name",
    "носител": "full_name",
    "име": "first_name",
    "презиме": "last_name",
    "пол": "sex",
    "адреса": "address",
    "живеалиште": "address",
    "последно_живеалиште": "address",
    "издавач": "issuer",
    "орган_на_издавање": "issuer",
    "општина": "municipality",
    "град": "city",
    "едб": "tax_id",
    "даночен_број": "tax_id",
    "жиро_сметка": "iban",
    "трансакциска_сметка": "iban",
    "денарска_сметка": "iban",
    "броило": "meter_number",
    "кориснички_број": "account_number",
    "претплатнички_број": "account_number",
    "вкупно": "amount",
    "за_плаќање": "amount",
    "износ": "amount",
    "брачна_состојба": "marital_status",
    "брачна_состорба": "marital_status",
    "брачна_состоба": "marital_status",
    "моминско_презиме": "maiden_name",
    "датум_на_раѓање": "birth_date",
    "датум_на_рагање": "birth_date",
    "место_на_раѓање": "birth_place",
    "место_на_рабаето": "birth_place",
    "место_на_рагането": "birth_place",
    "датум_на_смрт": "date_of_death",
    "час_на_смртта": "date_of_death",
    "место_на_смртта": "place_of_death",
    "место_на_смрт": "place_of_death",
    "сопруг": "spouse_name",
    "сопруга": "spouse_name",
    "татко": "father_name",
    "мајка": "mother_name",
    "забелешки": "notes",
    "државјанство": "citizenship",
}


def normalize_cyrillic_key(raw_key: str) -> str:
    cleaned = clean_text(raw_key).lower().strip(" :-_#.")
    cleaned_snake = re.sub(r"[\s.-]+", "_", cleaned)
    if cleaned_snake in CYRILLIC_KEY_MAP:
        return CYRILLIC_KEY_MAP[cleaned_snake]
    for k, v in CYRILLIC_KEY_MAP.items():
        if k in cleaned_snake:
            return v
    return cleaned_snake


def _extract_key_value_pairs_legacy(
    text: str, lines: list[str], collector: FieldCollector
) -> None:
    key_patterns = [
        (
            r"\b(?:tax\s*id|edb|vat\s*(?:no|id|number)|ust-id|nif|едб|даночен\s*број)\b\s*[:#-]?\s*([A-Z0-9\-/]{5,20})",
            "tax_id",
            0.90,
        ),
        (
            r"\b(?:iban|account\s*no|трансакциска\s*сметка|жиро\s*сметка)\b\s*[:#-]?\s*([A-Z0-9\s]{12,34})",
            "iban",
            0.92,
        ),
        (r"\b(?:swift|bic)\b\s*[:#-]?\s*([A-Z0-9]{8,11})", "swift", 0.91),
        (
            r"\b(?:tel|phone|телефон|контакт)\b\s*[:#-]?\s*([+\d\s\-/()]{7,20})",
            "phone",
            0.85,
        ),
        (
            r"\b(?:email|e-mail|е-пошта)\b\s*[:#-]?\s*([A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,})",
            "email",
            0.95,
        ),
        (
            r"\b(?:meter\s*no|meter\s*#|броило|број\s*на\s*броило)\b\s*[:#-]?\s*([A-Z0-9\-/]{4,20})",
            "meter_number",
            0.88,
        ),
        (
            r"\b(?:policy\s*no|policy\s*number|полиса\s*бр|број\s*на\s*полиса)\b\s*[:#-]?\s*([A-Z0-9\-/]{4,25})",
            "policy_number",
            0.92,
        ),
        (
            r"\b(?:customer\s*id|customer\s*no|кориснички\s*број|партнер\s*бр|претплатнички\s*број)\b\s*[:#-]?\s*([A-Z0-9\-/]{4,20})",
            "account_number",
            0.89,
        ),
        (
            r"\b(?:serial\s*no|serial\s*number|s/n|сериски\s*број)\b\s*[:#-]?\s*([A-Z0-9\-/]{5,30})",
            "serial_number",
            0.91,
        ),
        (
            r"\b(?:model\s*no|model|модел)\b\s*[:#-]?\s*([A-Z0-9\-\s]{3,25})",
            "model_number",
            0.84,
        ),
        (
            r"\b(?:subtotal|нето|основица)\b\s*[:#-]?\s*([0-9.,]{1,12})",
            "subtotal_amount",
            0.86,
        ),
        (r"\b(?:tax|vat|ддв)\b\s*[:#-]?\s*([0-9.,]{1,12})", "tax_amount", 0.86),
    ]
    for pattern, key_name, confidence in key_patterns:
        if key_name not in collector.fields:
            match = re.search(pattern, text, flags=re.I)
            if match:
                val = clean_text(match.group(1)).strip()
                if val:
                    collector.add(key_name, val, confidence, match.group(0))

    # Generic line-by-line key-value scanner for Macedonian / English documents (with or without colons)
    for i, line in enumerate(lines):
        line_clean = line.strip()
    if ":" in line_clean or "=" in line_clean:
        parts = re.split(r"[:=]", line_clean, maxsplit=1)
        raw_k = parts[0].strip()
        raw_v = parts[1].strip() if len(parts) > 1 else ""
        if (
            not raw_v
            and i + 1 < len(lines)
            and ":" not in lines[i + 1]
            and "=" not in lines[i + 1]
        ):
            raw_v = lines[i + 1].strip()
        if raw_k and raw_v and 2 <= len(raw_k) <= 45 and len(raw_v) <= 120:
            normalized_k = normalize_cyrillic_key(raw_k)
            if normalized_k and normalized_k not in collector.fields:
                collector.add(
                    normalized_k,
                    repair_ocr_value(raw_v, prefer_cyrillic=True),
                    0.85,
                    line_clean,
                )
    elif 2 <= len(line_clean) <= 40 and not re.search(r"[\d.,;:!?'\"]$", line_clean):
        if not line_clean.isupper() or len(line_clean.split()) <= 4:
            for j in range(i + 1, min(len(lines), i + 5)):
                cand = lines[j].strip()
                if cand and cand != line_clean and len(cand) <= 120:
                    cand_l = cand.lower()
                    if not any(
                        hk in cand_l
                        for hk in [
                            "извод",
                            "книга",
                            "република",
                            "управа",
                            "податоци",
                            "законот",
                            "такса",
                            "име",
                            "презиме",
                            "пол",
                            "брачна",
                            "состојба",
                            "состорба",
                            "состоба",
                            "општина",
                            "град",
                            "под",
                            "тековен",
                            "забелешки",
                        ]
                    ):
                        normalized_k = normalize_cyrillic_key(line_clean)
                        if normalized_k and normalized_k not in collector.fields:
                            val = repair_ocr_value(cand, prefer_cyrillic=True)
                            if val:
                                collector.add(
                                    normalized_k, val, 0.80, f"{line_clean} -> {cand}"
                                )
                                break


def extract_key_value_pairs(
    text: str, lines: list[str], collector: FieldCollector
) -> None:
    key_patterns = [
        (
            r"\b(?:tax\s*id|edb|vat\s*(?:no|id|number)|ust-id|nif|едб|даночен\s*број)\b\s*[:#-]?\s*([A-Z0-9\-/]{5,20})",
            "tax_id",
            0.90,
        ),
        (
            r"\b(?:iban|account\s*no|трансакциска\s*сметка|жиро\s*сметка)\b\s*[:#-]?\s*([A-Z0-9\s]{12,34})",
            "iban",
            0.92,
        ),
        (
            r"\b(?:meter\s*no|meter\s*#|броило|број\s*на\s*броило)\b\s*[:#-]?\s*([A-Z0-9\-/]{4,20})",
            "meter_number",
            0.88,
        ),
        (
            r"\b(?:customer\s*id|customer\s*no|кориснички\s*број|партнер\s*бр|претплатнички\s*број)\b\s*[:#-]?\s*([A-Z0-9\-/]{4,20})",
            "account_number",
            0.89,
        ),
        (
            r"\b(?:subtotal|нето|основица)\b\s*[:#-]?\s*([0-9.,]{1,12})",
            "subtotal_amount",
            0.86,
        ),
        (
            r"\b(?:tax|vat|ддв)\b\s*[:#-]?\s*([0-9.,]{1,12})",
            "tax_amount",
            0.86,
        ),
    ]
    for pattern, key_name, confidence in key_patterns:
        if key_name in collector.fields:
            continue
        match = re.search(pattern, text, flags=re.I)
        if match:
            collector.add(key_name, match.group(1).strip(), confidence, match.group(0))

    for index, line in enumerate(lines):
        line_clean = line.strip()
        if ":" not in line_clean and "=" not in line_clean:
            continue
        raw_key, raw_value = (re.split(r"[:=]", line_clean, maxsplit=1) + [""])[:2]
        raw_key = raw_key.strip()
        raw_value = raw_value.strip()
        if not raw_value and index + 1 < len(lines):
            next_line = lines[index + 1].strip()
            if ":" not in next_line and "=" not in next_line:
                raw_value = next_line
        if not raw_key or not raw_value or not (2 <= len(raw_key) <= 45):
            continue
        normalized_key = normalize_cyrillic_key(raw_key)
        if normalized_key and normalized_key not in collector.fields:
            collector.add(
                normalized_key,
                repair_ocr_value(raw_value, prefer_cyrillic=True),
                0.85,
                line_clean,
            )


def extract_utility_bill_fields(
    text: str, lines: list[str], collector: FieldCollector
) -> None:
    vendor_match = re.search(
        r"\b(?:EVN|ЕВН|ЕКН|ЈП\s*Водовод|Водовод|Месопромет|Телеком|Telekom|Telekabel|Телекабел|ESM|ЕСМ|Топлификација|A1|А1|VIP|BEG|БЕГ|Mepso|МЕПСО)\b",
        text,
        flags=re.I,
    )
    if vendor_match and "issuer" not in collector.fields:
        issuer_name = vendor_match.group(0).upper()
        if "EVN" in issuer_name or "ЕВН" in issuer_name:
            issuer_name = "EVN"
        elif "TELEKOM" in issuer_name or "ТЕЛЕКОМ" in issuer_name:
            issuer_name = "Makedonski Telekom"
        elif "VODOVOD" in issuer_name or "ВОДОВОД" in issuer_name:
            issuer_name = "JP Vodovod i Kanalizacija"
        elif "TELEKABEL" in issuer_name or "ТЕЛЕКАБЕЛ" in issuer_name:
            issuer_name = "Telekabel"
        elif (
            "ESM" in issuer_name
            or "ЕСМ" in issuer_name
            or "ТОПЛИФИКАЦИЈА" in issuer_name
        ):
            issuer_name = "ESM Snabduvanje Heating"
        collector.add("issuer", issuer_name, 0.95, vendor_match.group(0))

    due_date, due_ev = extract_labeled_date(
        text,
        (
            "due date",
            "рок на плаќање",
            "плати до",
            "рок за плаќање",
            "pay by",
            "до датум",
        ),
    )
    if due_date and "due_date" not in collector.fields:
        collector.add("due_date", due_date, 0.92, due_ev)
        if "expiration_date" not in collector.fields:
            collector.add("expiration_date", due_date, 0.88, due_ev)

    period_match = re.search(
        r"\b(?:period|период|за\s*период)\s*[:#-]?\s*([0-9./\-\s]+до\s+[0-9./\-\s]+|[0-9]{2}/[0-9]{4})",
        text,
        flags=re.I,
    )
    if period_match:
        collector.add(
            "billing_period", period_match.group(1).strip(), 0.85, period_match.group(0)
        )

    inv_match = re.search(
        r"\b(?:фактура\s*бр|сметка\s*бр|евд\.?\s*бр|бр\.?\s*фактура|invoice\s*no|ref\s*no)\b\s*[:#-]?\s*([0-9A-Z\-/]{4,20})",
        text,
        flags=re.I,
    )
    if inv_match and "document_number" not in collector.fields:
        collector.add(
            "document_number", inv_match.group(1).strip(), 0.92, inv_match.group(0)
        )


def extract_id_passport_fields(
    text: str, lines: list[str], collector: FieldCollector
) -> None:
    embg_match = re.search(r"\b(\d{13})\b", text)
    if embg_match and "personal_number" not in collector.fields:
        collector.add("personal_number", embg_match.group(1), 0.96, embg_match.group(1))

    mrz_lines = []
    for line in text.splitlines():
        normalized_line = re.sub(r"\s+", "", line.strip().upper())
        normalized_line = normalized_line.replace("«", "<").replace("‹", "<")
        if re.fullmatch(r"[A-Z0-9<]{30,44}", normalized_line):
            mrz_lines.append(normalized_line)
    if len(mrz_lines) >= 2:
        line1 = mrz_lines[0]
        line2 = mrz_lines[1]
        collector.add("mrz", f"{line1}\n{line2}", 0.98, "Passport MRZ 2-line detected")

        if line1.startswith("P<") or line1.startswith("P"):
            country = line1[2:5].replace("<", "")
            if country and "citizenship" not in collector.fields:
                collector.add("citizenship", country, 0.95, f"MRZ country {country}")
            raw_name = line1[5:]
            if "<<" in raw_name:
                parts = raw_name.split("<<")
                surname = parts[0].replace("<", " ").strip().title()
                given_name = (
                    parts[1].replace("<", " ").strip().title() if len(parts) > 1 else ""
                )
                full_name = f"{given_name} {surname}".strip()
                if full_name and "full_name" not in collector.fields:
                    collector.add("full_name", full_name, 0.98, "MRZ name")

        if line1.startswith("ID"):
            country = line1[2:5].replace("<", "")
            if country and "citizenship" not in collector.fields:
                collector.add("citizenship", country, 0.95, f"ID MRZ country {country}")
            id_number = line1[5:14].replace("<", "").strip()
            if id_number and len(id_number) >= 6 and "document_number" not in collector.fields:
                collector.add("document_number", id_number, 0.98, f"ID MRZ document number {id_number}")

        doc_num = line2[0:9].replace("<", "").strip()
        if doc_num and len(doc_num) >= 6 and "document_number" not in collector.fields:
            collector.add("document_number", doc_num, 0.98, f"MRZ doc number {doc_num}")

        if len(line2) >= 19:
            dob_str = line2[13:19]
            if dob_str.isdigit():
                yy = int(dob_str[0:2])
                mm = dob_str[2:4]
                dd = dob_str[4:6]
                yyyy = 1900 + yy if yy > 30 else 2000 + yy
                collector.add(
                    "birth_date", f"{yyyy}-{mm}-{dd}", 0.95, f"MRZ DOB {yyyy}-{mm}-{dd}"
                )

        if len(line2) >= 27:
            exp_str = line2[21:27]
            if exp_str.isdigit():
                yy = int(exp_str[0:2])
                mm = exp_str[2:4]
                dd = exp_str[4:6]
                yyyy = 2000 + yy
                collector.add(
                    "expiration_date",
                    f"{yyyy}-{mm}-{dd}",
                    0.95,
                    f"MRZ Expiry {yyyy}-{mm}-{dd}",
                )

    nat_match = re.search(
        r"\b(?:nationality|citizenship|државјанство)\s*[:#-]?\s*([A-Za-zА-Яа-я\s]{3,30})",
        text,
        flags=re.I,
    )
    if nat_match and "citizenship" not in collector.fields:
        collector.add(
            "citizenship",
            repair_ocr_value(nat_match.group(1)),
            0.90,
            nat_match.group(0),
        )

    if "expiration_date" not in collector.fields:
        visible_expiry, visible_evidence = extract_labeled_date(
            text,
            (
                "date of expiry",
                "date d'expiration",
                "date of expiration",
                "10. valable jusqu'au",
                "10. важи до",
                "важи до",
            ),
        )
        collector.add("expiration_date", visible_expiry, 0.94, visible_evidence)


def extract_insurance_warranty_fields(
    text: str, lines: list[str], collector: FieldCollector
) -> None:
    prov_match = re.search(
        r"\b(?:insurance\s*company|provider|гарант|осигурителна\s*куќа|осигурување|insurer)\s*[:#-]?\s*([A-Za-z0-9А-Яа-я\s]{3,40})",
        text,
        flags=re.I,
    )
    if prov_match and "issuer" not in collector.fields:
        collector.add(
            "issuer", repair_ocr_value(prov_match.group(1)), 0.88, prov_match.group(0)
        )

    item_match = re.search(
        r"\b(?:insured\s*item|product|уред|производ|предмет)\s*[:#-]?\s*([A-Za-z0-9А-Яа-я\s]{3,50})",
        text,
        flags=re.I,
    )
    if item_match and "insured_item" not in collector.fields:
        collector.add(
            "insured_item",
            repair_ocr_value(item_match.group(1)),
            0.85,
            item_match.group(0),
        )


def extract_contract_fields(
    text: str, lines: list[str], collector: FieldCollector
) -> None:
    party_matches = re.findall(
        r"\b(?:landlord|tenant|buyer|seller|закуподавач|закупопримач|договарач)\s*[:#-]?\s*([A-Za-zА-Яа-я\s]{3,40})",
        text,
        flags=re.I,
    )


def extract_stacked_civil_fields(
    text: str, lines: list[str], collector: FieldCollector, filename: str = ""
) -> None:
    for i, line in enumerate(lines):
        clean_l = line.strip().lower()

        if "first_name" not in collector.fields and clean_l in {"име", "име:"}:
            for j in range(i + 1, min(len(lines), i + 10)):
                cand = lines[j].strip()
                if (
                    cand.isupper()
                    and len(cand) >= 2
                    and cand.isalpha()
                    and cand.lower() not in {"пол", "презиме", "машки", "женски"}
                ):
                    collector.add(
                        "first_name",
                        repair_ocr_value(cand, prefer_cyrillic=True),
                        0.95,
                        f"Име -> {cand}",
                    )
                    break

        if "last_name" not in collector.fields and clean_l in {"презиме", "презиме:"}:
            for j in range(i + 1, min(len(lines), i + 10)):
                cand = lines[j].strip()
                if (
                    cand.isupper()
                    and len(cand) >= 2
                    and cand.isalpha()
                    and cand.lower() not in {"име", "пол", "машки", "женски", "бракот"}
                ):
                    collector.add(
                        "last_name",
                        repair_ocr_value(cand, prefer_cyrillic=True),
                        0.95,
                        f"Презиме -> {cand}",
                    )
                    break

        if "sex" not in collector.fields and ("пол" in clean_l or "sex" in clean_l):
            for j in range(i + 1, min(len(lines), i + 10)):
                cand = lines[j].strip().upper()
                if cand in {"МАШКИ", "ЖЕНСКИ", "M", "F", "MALE", "FEMALE"}:
                    collector.add("sex", cand, 0.96, f"Пол -> {cand}")
                    break

        if "date_of_death" not in collector.fields and (
            "смртта" in clean_l or "смрт" in clean_l
        ):
            for j in range(i, min(len(lines), i + 6)):
                cand = lines[j].strip()
                if re.search(
                    r"\d{1,2}\s+[A-Za-zА-Яа-я()]+\s+\d{4}", cand, flags=re.I
                ) or re.search(r"\b19\d{2}\b|\b20\d{2}\b", cand):
                    if not any(
                        kw in cand.lower()
                        for kw in ["раганьето", "раѓањето", "рабаето"]
                    ):
                        collector.add(
                            "date_of_death",
                            repair_ocr_value(cand, prefer_cyrillic=True),
                            0.94,
                            f"Смртта -> {cand}",
                        )
                        break

        if "place_of_death" not in collector.fields and "место на смртта" in clean_l:
            for j in range(i + 1, min(len(lines), i + 4)):
                cand = lines[j].strip()
                if cand and not any(
                    kw in cand.lower()
                    for kw in ["ден", "месец", "година", "раганьето", "раѓањето"]
                ):
                    collector.add(
                        "place_of_death",
                        repair_ocr_value(cand, prefer_cyrillic=True),
                        0.92,
                        f"Место на смртта -> {cand}",
                    )
                    break

        if "birth_date" not in collector.fields and (
            "раганьето" in clean_l or "раѓањето" in clean_l or "раѓање" in clean_l
        ):
            for j in range(i, min(len(lines), i + 6)):
                cand = lines[j].strip()
                if re.search(
                    r"\d{1,2}\s+[A-Za-zА-Яа-я()]+\s+\d{4}", cand, flags=re.I
                ) or re.search(r"\b18\d{2}\b|\b19\d{2}\b|\b20\d{2}\b", cand):
                    collector.add(
                        "birth_date",
                        repair_ocr_value(cand, prefer_cyrillic=True),
                        0.94,
                        f"Раѓање -> {cand}",
                    )
                    break

        if "birth_place" not in collector.fields and (
            "рабаето" in clean_l
            or "рагането" in clean_l
            or "место на раѓање" in clean_l
            or "место на раѓањето" in clean_l
        ):
            for j in range(i + 1, min(len(lines), i + 5)):
                cand = lines[j].strip()
                if (
                    cand
                    and len(cand) >= 3
                    and cand.lower() not in {"матичен", "државјанство", "последно"}
                ):
                    collector.add(
                        "birth_place",
                        repair_ocr_value(cand, prefer_cyrillic=True),
                        0.92,
                        f"Место на раѓање -> {cand}",
                    )
                    break

        if "residence" not in collector.fields and (
            "живеалиште" in clean_l or "адреса на станот" in clean_l
        ):
            for j in range(i + 1, min(len(lines), i + 4)):
                cand = lines[j].strip()
                if cand and cand.lower() not in {
                    "брачна",
                    "состорба",
                    "состојба",
                    "состоба",
                }:
                    collector.add(
                        "residence",
                        repair_ocr_value(cand, prefer_cyrillic=True),
                        0.90,
                        f"Живеалиште -> {cand}",
                    )
                    break

        if "marital_status" not in collector.fields and (
            "состорба" in clean_l or "состојба" in clean_l or "состоба" in clean_l
        ):
            for j in range(i + 1, min(len(lines), i + 4)):
                cand = lines[j].strip().upper()
                if cand in {
                    "ВДОВЕЦ",
                    "ОЖЕНЕТ",
                    "НЕОЖЕНЕТ",
                    "ВДОВИЦА",
                    "ОМАЖЕНА",
                    "НЕОМАЖЕНА",
                    "МАЖЕНА",
                }:
                    collector.add(
                        "marital_status", cand, 0.95, f"Брачна состојба -> {cand}"
                    )
                    break

        if "maiden_name" not in collector.fields and (
            "склучуване" in clean_l
            or "склучуванье" in clean_l
            or "склучување" in clean_l
        ):
            for j in range(i + 1, min(len(lines), i + 4)):
                cand = lines[j].strip()
                if (
                    cand
                    and cand.isupper()
                    and len(cand) >= 2
                    and cand.isalpha()
                    and cand.lower() not in {"име", "сопругот", "сопруга"}
                ):
                    collector.add(
                        "maiden_name",
                        repair_ocr_value(cand, prefer_cyrillic=True),
                        0.93,
                        f"Моминско -> {cand}",
                    )
                    break

        if "spouse_name" not in collector.fields and (
            "сопругот-та" in clean_l or "сопругот" in clean_l or "сопруга" in clean_l
        ):
            for j in range(i + 1, min(len(lines), i + 4)):
                cand = lines[j].strip()
                if len(cand.split()) >= 2:
                    collector.add(
                        "spouse_name",
                        repair_ocr_value(cand, prefer_cyrillic=True),
                        0.92,
                        f"Сопруг -> {cand}",
                    )
                    break

        if "father_name" not in collector.fields and "на таткото" in clean_l:
            for j in range(i + 1, min(len(lines), i + 4)):
                cand = lines[j].strip()
                if len(cand.split()) >= 2:
                    collector.add(
                        "father_name",
                        repair_ocr_value(cand, prefer_cyrillic=True),
                        0.92,
                        f"Татко -> {cand}",
                    )
                    break

        if "mother_name" not in collector.fields and (
            "на маката" in clean_l or "на мајката" in clean_l
        ):
            for j in range(i + 1, min(len(lines), i + 4)):
                cand = lines[j].strip()
                if len(cand.split()) >= 2:
                    collector.add(
                        "mother_name",
                        repair_ocr_value(cand, prefer_cyrillic=True),
                        0.92,
                        f"Мајка -> {cand}",
                    )
                    break

    if filename and (
        "first_name" not in collector.fields
        or collector.fields.get("first_name") == collector.fields.get("last_name")
    ):
        stem = Path(filename).stem
        parts = [
            p
            for p in re.split(r"[_\s-]", stem)
            if p.isalpha()
            and p.lower() not in {"izvod", "umreni", "rodeni", "vencani", "pdf"}
        ]
        if parts:
            first_part = parts[0].title()
            collector.fields["first_name"] = first_part

    if (
        "full_name" not in collector.fields
        or collector.fields.get("full_name")
        == f"{collector.fields.get('last_name', '')} {collector.fields.get('last_name', '')}"
    ):
        fn = collector.fields.get("first_name", "")
        ln = collector.fields.get("last_name", "")
        if fn and ln:
            collector.add("full_name", f"{fn} {ln}".title(), 0.96, f"{fn} {ln}")

    doc_num_match = re.search(
        r"\b(?:бр\.?|номер)\s*[:#-]?\s*([0-9]{3,10})", text, flags=re.I
    )
    if doc_num_match and "document_number" not in collector.fields:
        collector.add(
            "document_number",
            doc_num_match.group(1).strip(),
            0.92,
            doc_num_match.group(0),
        )


def extract_structured_fields(
    text: str, filename: str
) -> tuple[dict, list[dict], dict]:
    lines = [line.strip() for line in text.splitlines() if line.strip()]
    classification = classify_document(text, filename)
    collector = FieldCollector()
    collector.add(
        "document_type",
        classification["document_type"],
        classification["confidence"],
        classification["evidence"],
    )
    collector.add(
        "category",
        classification["category"],
        classification["confidence"],
        classification["evidence"],
    )
    doc_type = classification["document_type"]
    if doc_type == "birth_certificate":
        extract_birth_certificate_fields(text, lines, collector)
    elif doc_type in {"death_certificate", "marriage_certificate"}:
        extract_stacked_civil_fields(text, lines, collector, filename)
    elif doc_type in {"utility_bill", "invoice", "receipt"}:
        extract_utility_bill_fields(text, lines, collector)
    elif doc_type in {"passport", "identity_card", "citizenship_record"}:
        extract_id_passport_fields(text, lines, collector)
    elif doc_type in {"insurance_policy", "warranty"}:
        extract_insurance_warranty_fields(text, lines, collector)
    elif doc_type in {"lease_agreement", "contract"}:
        extract_contract_fields(text, lines, collector)
    else:
        extract_stacked_civil_fields(text, lines, collector, filename)
        extract_utility_bill_fields(text, lines, collector)
        extract_id_passport_fields(text, lines, collector)

    extract_generic_fields(text, lines, collector)
    extract_key_value_pairs(text, lines, collector)

    dates = extract_dates(text)
    civil_event_types = {
        "birth_certificate",
        "marriage_certificate",
        "death_certificate",
    }
    if (
        "issue_date" not in collector.fields
        and dates
        and classification["document_type"] not in civil_event_types
    ):
        collector.add("issue_date", dates[0], 0.62, dates[0])

    person_document_types = {
        "birth_certificate",
        "marriage_certificate",
        "death_certificate",
        "certificate",
        "passport",
        "identity_card",
        "citizenship_record",
    }
    if (
        "full_name" not in collector.fields
        and classification["document_type"] in person_document_types
    ):
        names = extract_name_candidates(text)
        if names:
            collector.add("full_name", names[0], 0.66, names[0])

    return collector.fields, collector.details(), classification


DOCUMENT_TYPE_TITLES = {
    "birth_certificate": "Birth certificate",
    "marriage_certificate": "Marriage certificate",
    "death_certificate": "Death certificate",
    "certificate": "Certificate",
    "passport": "Passport",
    "identity_card": "Identity card",
    "utility_bill": "Utility bill",
    "invoice": "Invoice",
    "receipt": "Receipt",
    "tax_document": "Tax document",
    "statement": "Statement",
    "lease_agreement": "Lease agreement",
    "rent_statement": "Rent statement",
    "citizenship_record": "Citizenship record",
    "legal_filing": "Legal filing",
    "contract": "Contract",
    "warranty": "Warranty",
    "manual": "Manual",
    "insurance_policy": "Insurance policy",
    "document": "Document",
}


def content_based_title(text: str, structured: dict, classification: dict) -> str:
    doc_type = classification["document_type"]
    label = DOCUMENT_TYPE_TITLES.get(doc_type, doc_type.replace("_", " ").title())
    full_name = clean_text(str(structured.get("full_name", "")))
    if full_name:
        return f"{label} - {full_name.title()}"

    issuer = clean_text(str(structured.get("issuer", "")))
    document_number = clean_text(
        str(structured.get("invoice_number") or structured.get("document_number") or "")
    )
    event_date = clean_text(
        str(structured.get("issue_date") or structured.get("birth_date") or "")
    )
    if issuer and document_number:
        return f"{label} - {issuer.title()} - {document_number}"
    if document_number:
        return f"{label} - {document_number}"
    if issuer:
        return f"{label} - {issuer.title()}"
    if event_date:
        return f"{label} - {event_date}"

    ignored_keywords = (
        "given name",
        "prenom",
        "prénom",
        "surname",
        "nom",
        "име",
        "презиме",
        "државјанство",
        "nationality",
        "nationalite",
        "nationalité",
        "date of birth",
        "place of birth",
        "authority",
        "издавач",
        "signature",
        "потпис",
    )
    for line in (candidate.strip() for candidate in text.splitlines()):
        normalized = normalize_for_matching(line)
        if (
            len(line) < 5
            or len(line) > 110
            or any(kw in normalized for kw in ignored_keywords)
            or not any(character.isalpha() for character in line)
        ):
            continue
        if doc_type != "document" and normalize_for_matching(label) in normalized:
            continue
        if (
            len(line.split()) >= 2
            and sum(character.isalpha() for character in line) >= 8
        ):
            return repair_ocr_value(line).title()

    return label if text.strip() else "Unread document"


def member_name_variants(full_name: str, aliases: str = "") -> list[str]:
    values = [clean_text(full_name)]
    values.extend(
        clean_text(value)
        for value in re.split(r"[,;\n]+", aliases or "")
        if clean_text(value)
    )
    return list(dict.fromkeys(value for value in values if value))


def parse_profile_fields(value: str | dict | None) -> dict[str, str]:
    if isinstance(value, dict):
        raw = value
    else:
        try:
            raw = json.loads(value or "{}")
        except (TypeError, ValueError):
            raw = {}
    if not isinstance(raw, dict):
        return {}
    return {
        clean_text(str(key))[:80]: clean_text(str(item))[:500]
        for key, item in raw.items()
        if clean_text(str(key)) and clean_text(str(item))
    }


def suggest_from_text(text: str, filename: str, family_rows: list[sqlite3.Row]) -> dict:
    structured, field_details, classification = extract_structured_fields(
        text, filename
    )
    doc_type = classification["document_type"]
    category = classification["category"]
    names = (
        [structured["full_name"]]
        if structured.get("full_name")
        else extract_name_candidates(text)
    )
    title = content_based_title(text, structured, classification)
    date_candidates = extract_dates(text)[:12]

    matched_members = []
    blob = f"{text}\n{filename}"
    for row in family_rows:
        aliases = row["aliases"] if "aliases" in row.keys() else ""
        if any(is_member_in_text(name, blob) for name in member_name_variants(row["full_name"], aliases)):
            matched_members.append(row["id"])

    suggestion = {
        "ocr_mode": "pdf_text" if text.strip() else "none",
        "text_excerpt": text[:2200],
        "ocr_text": text[:50000],
        "suggested_title": title,
        "suggested_document_type": doc_type,
        "suggested_category": category,
        "suggested_issue_date": structured.get("issue_date", ""),
        "suggested_expiration_date": structured.get("expiration_date", ""),
        "suggested_document_number": structured.get("document_number", ""),
        "suggested_issuer": structured.get("issuer", ""),
        "suggested_amount": structured.get("amount", ""),
        "suggested_currency": structured.get("currency", ""),
        "suggested_names": names,
        "suggested_member_ids": matched_members,
        "structured_fields": structured,
        "field_details": field_details,
        "classification_confidence": classification["confidence"],
        "classification_evidence": classification["evidence"],
        "detected_field_count": len(field_details),
        "date_candidates": date_candidates,
        "date_review_required": False,
        "summary": "",
        "important_facts": [],
        "summary_source": "rules",
    }
    suggestion = apply_local_ml_assistance(suggestion, text, filename, family_rows)
    fallback_summary, fallback_facts = build_document_summary(suggestion)
    suggestion["summary"] = suggestion.get("summary") or fallback_summary
    suggestion["important_facts"] = suggestion.get("important_facts") or fallback_facts
    suggestion["critical_review"] = build_critical_review(suggestion)
    suggestion["date_review_required"] = any(item.get("key") in {"birth_date", "issue_date", "expiration_date"} for item in suggestion["critical_review"])
    return suggestion


def apply_local_ml_assistance(
    suggestion: dict, text: str, filename: str, family_rows: list[sqlite3.Row]
) -> dict:
    settings = local_ml_settings()
    suggestion["ml_provider"] = settings["provider"]
    suggestion["ml_status"] = "disabled"
    suggestion["summary_source"] = "rules"
    if settings["provider"] in {"disabled", "off", "none"} or not text.strip():
        return suggestion

    family_context = [
        {"id": row["id"], "name": row["full_name"], "aliases": row["aliases"] if "aliases" in row.keys() else ""}
        for row in family_rows
    ]
    prompt = (
        "You are ArchiveOS local document understanding. Return only valid JSON.\n"
        "Do not invent values. Use empty strings or [] when context is insufficient.\n"
        "Read context, not just labels. For a birth certificate, birth_date is the person's birth date and issue_date is the certificate issue date; keep both when present.\n"
        "Return keys: document_type, category, title, issue_date, expiration_date, document_number, full_name, birth_date, events, member_names, summary, important_facts.\n"
        "Dates must be YYYY-MM-DD. events must contain type, date, title, person_name, and evidence.\n"
        f"Family members: {json.dumps(family_context, ensure_ascii=False)}\n"
        f"Filename: {filename}\nOCR text:\n{text[:14000]}"
    )
    try:
        result = run_local_ml_json(prompt)
    except Exception:
        suggestion["ml_status"] = "unavailable"
        return suggestion
    if not result:
        suggestion["ml_status"] = "unavailable"
        return suggestion

    structured = suggestion.get("structured_fields") or {}
    allowed_types = {item[0] for item in DOCUMENT_RULES}
    model_type = clean_text(str(result.get("document_type") or ""))
    if model_type in allowed_types and suggestion.get("classification_confidence", 0) < 0.9:
        suggestion["suggested_document_type"] = model_type
        structured["document_type"] = model_type
    model_category = clean_text(str(result.get("category") or ""))
    if model_category and suggestion.get("suggested_category") == "general":
        suggestion["suggested_category"] = model_category
        structured["category"] = model_category
    source_dates = {
        normalized
        for normalized in (
            normalize_date(str(candidate))
            for candidate in suggestion.get("date_candidates") or []
        )
        if normalized
    }
    ml_date_candidates = {}
    for key in ("issue_date", "expiration_date", "birth_date"):
        value = normalize_date(str(result.get(key) or ""))
        if value and value in source_dates:
            ml_date_candidates[key] = value
    if ml_date_candidates:
        structured["ml_date_candidates"] = ml_date_candidates
    model_document_number = clean_text(str(result.get("document_number") or ""))
    compact_source = re.sub(r"[^a-z0-9]", "", normalize_for_matching(text))
    compact_number = re.sub(r"[^a-z0-9]", "", normalize_for_matching(model_document_number))
    if (
        model_document_number
        and compact_number
        and compact_number in compact_source
        and not structured.get("document_number")
    ):
        structured["document_number"] = model_document_number
        suggestion["suggested_document_number"] = model_document_number
    model_full_name = clean_text(str(result.get("full_name") or ""))
    if model_full_name and is_member_in_text(model_full_name, text) and not structured.get("full_name"):
        structured["full_name"] = model_full_name
    model_title = clean_text(str(result.get("title") or ""))
    if model_title and len(model_title) <= 140 and not title_is_filename_placeholder(model_title, filename):
        suggestion["suggested_title"] = model_title
    model_events = result.get("events")
    if isinstance(model_events, list):
        valid_events = []
        for event in model_events[:12]:
            if not isinstance(event, dict):
                continue
            event_date = normalize_date(str(event.get("date") or ""))
            event_title = clean_text(str(event.get("title") or ""))
            if event_date in source_dates and event_title:
                valid_events.append({
                    "type": clean_text(str(event.get("type") or "other")),
                    "date": event_date,
                    "title": event_title,
                    "person_name": clean_text(str(event.get("person_name") or "")),
                    "evidence": clean_text(str(event.get("evidence") or ""))[:240],
                })
        if valid_events:
            structured["ml_events"] = valid_events
    model_member_names = result.get("member_names")
    if isinstance(model_member_names, list):
        for row in family_rows:
            variants = member_name_variants(row["full_name"], row["aliases"] if "aliases" in row.keys() else "")
            if (
                any(is_member_in_text(variant, text) for variant in variants)
                and any(any(is_member_in_text(variant, str(name)) for variant in variants) for name in model_member_names)
            ):
                if row["id"] not in suggestion["suggested_member_ids"]:
                    suggestion["suggested_member_ids"].append(row["id"])
    model_summary = clean_text(str(result.get("summary") or ""))
    if model_summary and len(model_summary) <= 700:
        suggestion["summary"] = model_summary
        suggestion["summary_source"] = "ollama"
    model_facts = result.get("important_facts")
    if isinstance(model_facts, list):
        suggestion["important_facts"] = [clean_text(str(item))[:180] for item in model_facts[:8] if clean_text(str(item))]
    suggestion["structured_fields"] = structured
    suggestion["ml_status"] = "applied"
    suggestion["summary_source"] = "ollama"
    return suggestion


def analyze_document_file(
    file_path: Path, original_name: str, raw_bytes: bytes
) -> tuple[dict, dict]:
    ocr_result = run_native_ocr(file_path)
    text = clean_text(ocr_result.get("text", ""))
    if not text and original_name.lower().endswith(".pdf"):
        text, _ = scan_file_for_text(original_name, raw_bytes)
        ocr_result = {**ocr_result, "text": text}
    conn = connect()
    family_rows = conn.execute(
        "SELECT id, full_name, aliases FROM family_members WHERE workspace_id = ? ORDER BY full_name COLLATE NOCASE",
        (SYSTEM_WORKSPACE,),
    ).fetchall()
    conn.close()
    suggestions = suggest_from_text(text, original_name, family_rows)
    suggestions["ocr_source"] = ocr_result.get("source", "native")
    suggestions["ocr_character_count"] = len(text)
    suggestions["ocr_page_count"] = len(ocr_result.get("pages", []))
    return suggestions, ocr_result


def build_suggestion_for_file(
    file_path: Path, original_name: str, raw_bytes: bytes
) -> dict:
    suggestions, _ = analyze_document_file(file_path, original_name, raw_bytes)
    return suggestions


def title_is_filename_placeholder(title: str, original_name: str) -> bool:
    normalized_title = normalize_for_matching(title)
    filename_title = normalize_for_matching(
        Path(original_name).stem.replace("_", " ").replace("-", " ")
    )
    return (
        normalized_title in {"", "document", "scan", "upload", "unread document"}
        or normalized_title == filename_title
    )


def persist_document_analysis(
    document_id: str, suggestions: dict, text: str, ocr_result: dict
) -> dict:
    conn = connect()
    current = conn.execute(
        "SELECT * FROM documents WHERE id = ?", (document_id,)
    ).fetchone()
    if current is None:
        conn.close()
        raise ValueError("Document not found.")

    try:
        existing_fields = json.loads(current["extracted_json"] or "{}")
    except (TypeError, ValueError):
        existing_fields = {}
    if not isinstance(existing_fields, dict):
        existing_fields = {}
    detected_fields = suggestions.get("structured_fields", {})
    if not isinstance(detected_fields, dict):
        detected_fields = {}
    merged_fields = {
        **detected_fields,
        **{
            key: value
            for key, value in existing_fields.items()
            if value not in ("", None)
        },
    }

    title = current["title"]
    if title_is_filename_placeholder(title, current["original_name"]):
        title = suggestions.get("suggested_title") or title
    document_type = current["document_type"]
    if document_type in {"", "document", "unknown"}:
        document_type = suggestions.get("suggested_document_type") or "document"
    category = current["category"]
    if category in {"", "general", "uncategorized"}:
        category = suggestions.get("suggested_category") or "general"
    issue_date = (
        current["issue_date"] or suggestions.get("suggested_issue_date") or None
    )
    expiration_date = (
        current["expiration_date"]
        or suggestions.get("suggested_expiration_date")
        or None
    )
    document_number = (
        current["document_number"] or suggestions.get("suggested_document_number") or ""
    )
    summary, important_facts = build_document_summary(suggestions)
    analysis_payload = {
        "field_details": suggestions.get("field_details") or [],
        "critical_review": suggestions.get("critical_review") or [],
        "suggested_member_ids": suggestions.get("suggested_member_ids") or [],
        "ml_status": suggestions.get("ml_status", "disabled"),
        "ml_provider": suggestions.get("ml_provider", ""),
        "summary_source": suggestions.get("summary_source", "rules"),
        "ocr_source": ocr_result.get("source", ""),
    }

    conn.execute(
        """
        UPDATE documents
        SET title = ?, document_type = ?, category = ?, issue_date = ?, expiration_date = ?,
            document_number = ?, extracted_json = ?, analysis_json = ?, summary_text = ?,
            important_facts_json = ?, last_reprocessed_at = ?, ocr_text = ?, ocr_mode = ?, updated_at = ?
        WHERE id = ?
        """,
        (
            title,
            document_type,
            category,
            issue_date,
            expiration_date,
            document_number,
            json.dumps(merged_fields, ensure_ascii=False),
            json.dumps(analysis_payload, ensure_ascii=False),
            suggestions.get("summary") or summary,
            json.dumps(suggestions.get("important_facts") or important_facts, ensure_ascii=False),
            now_iso(),
            clean_text(text),
            clean_text(str(ocr_result.get("source", "native"))) if text else "none",
            now_iso(),
            document_id,
        ),
    )
    conn.execute("DELETE FROM document_ocr_pages WHERE document_id = ?", (document_id,))
    for page in ocr_result.get("pages", []):
        if not isinstance(page, dict):
            continue
        page_text = clean_text(str(page.get("text", "")))
        if not page_text:
            continue
        conn.execute(
            """
            INSERT INTO document_ocr_pages (id, document_id, page_number, text, source, created_at)
            VALUES (?, ?, ?, ?, ?, ?)
            """,
            (
                uuid.uuid4().hex,
                document_id,
                int(page.get("page", 1) or 1),
                page_text,
                clean_text(str(page.get("source", ocr_result.get("source", "native")))),
                now_iso(),
            ),
        )
    conn.commit()
    member_ids = document_member_ids(conn, document_id)
    updated = conn.execute(
        "SELECT * FROM documents WHERE id = ?", (document_id,)
    ).fetchone()
    conn.close()
    try:
        sync_bill_from_document(
            document_id,
            text,
            suggestions.get("suggested_document_type", ""),
        )
    except Exception:
        pass
    return serialize_document(updated, member_ids)


def scan_file_for_text(filename: str, data: bytes) -> tuple[str, dict]:
    suffix = Path(filename).suffix.lower()
    if suffix == ".pdf":
        text = parse_pdf_text(data)
        return text, {}
    return "", {}


def read_uploaded_file(field: cgi.FieldStorage) -> tuple[str, bytes, str]:
    filename = safe_name(field.filename or "upload.bin")
    data = field.file.read()
    mime = field.type or mimetypes.guess_type(filename)[0] or "application/octet-stream"
    return filename, data, mime


def bootstrap_payload() -> dict:
    conn = connect()
    documents = conn.execute(
        """
    SELECT * FROM documents
    WHERE workspace_id = ?
    ORDER BY datetime(created_at) DESC
    """,
        (SYSTEM_WORKSPACE,),
    ).fetchall()
    family_members = conn.execute(
        """
    SELECT * FROM family_members
    WHERE workspace_id = ?
    ORDER BY datetime(created_at) DESC
    """,
        (SYSTEM_WORKSPACE,),
    ).fetchall()
    apartments = conn.execute(
        """
    SELECT * FROM apartments
    WHERE workspace_id = ?
    ORDER BY name COLLATE NOCASE
    """,
        (SYSTEM_WORKSPACE,),
    ).fetchall()
    categories = conn.execute(
        """
    SELECT * FROM bill_categories
    WHERE workspace_id = ?
    ORDER BY name COLLATE NOCASE
    """,
        (SYSTEM_WORKSPACE,),
    ).fetchall()
    bills = conn.execute(
        """
    SELECT b.*, a.name AS apartment_name, c.name AS category_name, c.color AS category_color, d.original_name AS doc_original_name
    FROM bills b
    JOIN apartments a ON a.id = b.apartment_id
    JOIN bill_categories c ON c.id = b.category_id
    LEFT JOIN documents d ON d.id = b.document_id
    WHERE b.workspace_id = ?
    ORDER BY date(b.bill_month || '-01') DESC, datetime(b.created_at) DESC
    """,
        (SYSTEM_WORKSPACE,),
    ).fetchall()
    links = conn.execute(
        """
    SELECT md.member_id, md.document_id
    FROM member_documents md
    JOIN family_members fm ON fm.id = md.member_id
    JOIN documents d ON d.id = md.document_id
    WHERE fm.workspace_id = ? AND d.workspace_id = ?
    """,
        (SYSTEM_WORKSPACE, SYSTEM_WORKSPACE),
    ).fetchall()

    milestones_rows = [
        dict(r)
        for r in conn.execute(
            "SELECT * FROM milestones WHERE workspace_id = ? ORDER BY datetime(created_at) DESC",
            (SYSTEM_WORKSPACE,),
        ).fetchall()
    ]
    timeline_rows = [
        dict(r)
        for r in conn.execute(
            "SELECT * FROM timeline_events WHERE workspace_id = ? ORDER BY exact_date DESC, created_at DESC",
            (SYSTEM_WORKSPACE,),
        ).fetchall()
    ]
    relationship_rows = [
        dict(r)
        for r in conn.execute(
            "SELECT * FROM entity_relationships WHERE workspace_id = ? ORDER BY datetime(created_at) DESC",
            (SYSTEM_WORKSPACE,),
        ).fetchall()
    ]
    principle_rows = [
        dict(r)
        for r in conn.execute(
            "SELECT * FROM family_principles WHERE workspace_id = ? ORDER BY datetime(created_at) DESC",
            (SYSTEM_WORKSPACE,),
        ).fetchall()
    ]
    alert_rows = [
        dict(r)
        for r in conn.execute(
            "SELECT * FROM smart_alerts WHERE workspace_id = ? ORDER BY datetime(created_at) DESC",
            (SYSTEM_WORKSPACE,),
        ).fetchall()
    ]
    risk_rows = [
        dict(r)
        for r in conn.execute(
            "SELECT * FROM risk_findings WHERE workspace_id = ? ORDER BY datetime(detected_at) DESC",
            (SYSTEM_WORKSPACE,),
        ).fetchall()
    ]
    story_rows = [
        dict(r)
        for r in conn.execute(
            "SELECT * FROM family_stories WHERE workspace_id = ? ORDER BY datetime(created_at) DESC",
            (SYSTEM_WORKSPACE,),
        ).fetchall()
    ]
    suggestion_rows = [
        dict(r)
        for r in conn.execute(
            "SELECT * FROM ai_suggestions WHERE workspace_id = ? ORDER BY datetime(created_at) DESC",
            (SYSTEM_WORKSPACE,),
        ).fetchall()
    ]
    assets_rows = conn.execute(
        """
    SELECT * FROM home_assets
    WHERE workspace_id = ?
    ORDER BY name COLLATE NOCASE
    """,
        (SYSTEM_WORKSPACE,),
    ).fetchall()
    task_rows = [
        dict(row)
        for row in conn.execute(
            """
            SELECT ht.*, fm.full_name AS assigned_member_name
            FROM household_tasks ht
            LEFT JOIN family_members fm ON fm.id = ht.assigned_member_id
            WHERE ht.workspace_id = ?
            ORDER BY CASE ht.status WHEN 'completed' THEN 1 ELSE 0 END,
                     date(ht.due_date), datetime(ht.created_at) DESC
            """,
            (SYSTEM_WORKSPACE,),
        ).fetchall()
    ]
    rent_rows = [
        dict(row)
        for row in conn.execute(
            """
            SELECT rp.*, a.name AS apartment_name
            FROM rent_payments rp
            JOIN apartments a ON a.id = rp.apartment_id
            WHERE rp.workspace_id = ?
            ORDER BY rp.payment_month DESC
            """,
            (SYSTEM_WORKSPACE,),
        ).fetchall()
    ]
    audit_rows = []
    for row in conn.execute(
        """
        SELECT * FROM audit_events
        WHERE workspace_id = ?
        ORDER BY datetime(created_at) DESC LIMIT 50
        """,
        (SYSTEM_WORKSPACE,),
    ).fetchall():
        item = dict(row)
        try:
            item["message_params"] = json.loads(
                item.pop("message_params_json", "{}")
            )
        except Exception:
            item["message_params"] = {}
        audit_rows.append(item)
    conn.close()

    member_docs: dict[str, list[str]] = {}
    document_members: dict[str, list[str]] = {}
    for row in links:
        member_docs.setdefault(row["member_id"], []).append(row["document_id"])
        document_members.setdefault(row["document_id"], []).append(row["member_id"])

    docs = [
        serialize_document(row, document_members.get(row["id"], []))
        for row in documents
    ]
    members = [
        serialize_family_member(row, member_docs.get(row["id"], []))
        for row in family_members
    ]
    aparts = [serialize_apartment(row, bills) for row in apartments]
    cats = [serialize_category(row) for row in categories]
    bill_rows = [serialize_bill(row) for row in bills]
    assets = [serialize_asset(row) for row in assets_rows]

    current_month = current_month_key()
    bills_this_month = [
        bill for bill in bill_rows if bill["bill_month"] == current_month
    ]
    due_soon_cutoff = date.today() + timedelta(days=30)
    due_soon = [
        bill
        for bill in bill_rows
        if parse_iso_date(bill["due_date"])
        and parse_iso_date(bill["due_date"]) <= due_soon_cutoff
        and bill["status"] != "paid"
    ]
    awaiting_docs = [
        doc for doc in docs if doc["file_name"] and not doc["extracted_json"]
    ]
    storage_bytes = upload_storage_bytes()
    database_bytes = DB_PATH.stat().st_size if DB_PATH.exists() else 0
    cache_bytes = sum(
        item.stat().st_size
        for item in CACHE_DIR.glob("**/*")
        if item.is_file()
    )
    monthly_spend_cents = sum(bill["amount_cents"] for bill in bills_this_month)
    total_asset_value = sum(asset["purchase_price"] for asset in assets)

    return {
        "stats": {
            "documents": len(docs),
            "family_members": len(members),
            "apartments": len(aparts),
            "bill_categories": len(cats),
            "bills_this_month": len(bills_this_month),
            "due_soon": len(due_soon),
            "home_assets": len(assets),
            "total_asset_value": total_asset_value,
            "storage_bytes": storage_bytes,
            "database_bytes": database_bytes,
            "cache_bytes": cache_bytes,
            "monthly_spend_cents": monthly_spend_cents,
            "ocr_ready_documents": sum(1 for doc in docs if doc["ocr_text"]),
            "awaiting_review_documents": len(awaiting_docs),
        },
        "documents": docs,
        "family_members": members,
        "apartments": aparts,
        "bill_categories": cats,
        "bills": bill_rows,
        "home_assets": assets,
        "household_tasks": task_rows,
        "rent_payments": rent_rows,
        "handover_packages": list_handover_packages(),
        "milestones": milestones_rows,
        "timeline_events": timeline_rows,
        "entity_relationships": relationship_rows,
        "family_principles": principle_rows,
        "smart_alerts": alert_rows,
        "settings": {
            "expiry_alert_days": expiry_alert_days(),
            "ocr_languages": "+".join(configured_tesseract_languages().split("+")),
        },
        "risk_findings": risk_rows,
        "family_stories": story_rows,
        "ai_suggestions": suggestion_rows,
        "activity": audit_rows
        + build_activity_feed(docs, members, bill_rows, awaiting_docs, due_soon),
    }


def build_activity_feed(
    docs: list[dict],
    members: list[dict],
    bills: list[dict],
    awaiting_docs: list[dict],
    due_soon: list[dict],
) -> list[dict]:
    feed: list[dict] = []
    if docs:
        feed.append(
            {
                "title": "Latest document",
                "text": docs[0]["title"],
                "meta": docs[0]["created_at"],
                "kind": "document",
            }
        )
    if members:
        feed.append(
            {
                "title": "Family record updated",
                "text": members[0]["full_name"],
                "meta": members[0]["updated_at"],
                "kind": "family",
            }
        )
    if bills:
        feed.append(
            {
                "title": "Latest bill entry",
                "text": f'{bills[0]["apartment_name"]} · {bills[0]["category_name"]}',
                "meta": bills[0]["created_at"],
                "kind": "bill",
            }
        )
    if awaiting_docs:
        feed.append(
            {
                "title": "OCR pending",
                "text": f"{len(awaiting_docs)} uploads still need review",
                "meta": "",
                "kind": "review",
            }
        )
    if due_soon:
        feed.append(
            {
                "title": "Bills due soon",
                "text": f"{len(due_soon)} bills due within 30 days",
                "meta": "",
                "kind": "warning",
            }
        )
    return feed


def serialize_document(row: sqlite3.Row, member_ids: list[str] | None = None) -> dict:
    extracted_json = row["extracted_json"] if "extracted_json" in row.keys() else "{}"
    try:
        extracted = json.loads(extracted_json) if extracted_json else {}
    except Exception:
        extracted = {}
    analysis_json = row["analysis_json"] if "analysis_json" in row.keys() else "{}"
    try:
        analysis = json.loads(analysis_json) if analysis_json else {}
    except Exception:
        analysis = {}
    important_facts_json = row["important_facts_json"] if "important_facts_json" in row.keys() else "[]"
    try:
        important_facts = json.loads(important_facts_json) if important_facts_json else []
    except Exception:
        important_facts = []
    return {
        "id": row["id"],
        "workspace_id": row["workspace_id"],
        "title": row["title"],
        "category": row["category"],
        "document_type": row["document_type"],
        "issue_date": row["issue_date"] or "",
        "expiration_date": row["expiration_date"] or "",
        "document_number": row["document_number"] or "",
        "notes": row["notes"],
        "extracted_json": extracted,
        "analysis_json": analysis,
        "summary": row["summary_text"] if "summary_text" in row.keys() else "",
        "important_facts": important_facts if isinstance(important_facts, list) else [],
        "last_reprocessed_at": row["last_reprocessed_at"] if "last_reprocessed_at" in row.keys() else "",
        "original_name": row["original_name"],
        "file_name": row["original_name"],
        "stored_path": row["stored_path"],
        "mime_type": row["mime_type"],
        "file_size": row["file_size"],
        "ocr_text": row["ocr_text"],
        "ocr_mode": row["ocr_mode"],
        "sha256_hash": row["sha256_hash"] if "sha256_hash" in row.keys() else "",
        "duplicate_of_id": (
            row["duplicate_of_id"] if "duplicate_of_id" in row.keys() else ""
        ),
        "duplicate_similarity": (
            row["duplicate_similarity"]
            if "duplicate_similarity" in row.keys()
            else 0
        ),
        "ingestion_status": (
            row["ingestion_status"] if "ingestion_status" in row.keys() else "ready"
        ),
        "ocr_error": row["ocr_error"] if "ocr_error" in row.keys() else "",
        "created_at": row["created_at"],
        "updated_at": row["updated_at"],
        "member_ids": member_ids or [],
        "download_url": f"/download/{row['id']}",
        "preview_url": f"/view-file/{row['id']}",
    }


def serialize_family_member(row: sqlite3.Row, doc_ids: list[str]) -> dict:
    aliases = row["aliases"] if "aliases" in row.keys() else ""
    profile_fields = parse_profile_fields(row["profile_fields_json"] if "profile_fields_json" in row.keys() else "{}")
    return {
        "id": row["id"],
        "workspace_id": row["workspace_id"],
        "full_name": row["full_name"],
        "aliases": aliases,
        "relation": row["relation"],
        "birth_date": row["birth_date"],
        "notes": row["notes"],
        "profile_fields": profile_fields,
        "photo_name": row["photo_name"],
        "photo_path": row["photo_path"],
        "created_at": row["created_at"],
        "updated_at": row["updated_at"],
        "document_ids": doc_ids,
        "photo_url": f"/member-photo/{row['id']}" if row["photo_path"] else "",
    }


def serialize_apartment(row: sqlite3.Row, bills: list[sqlite3.Row]) -> dict:
    apartment_bills = [bill for bill in bills if bill["apartment_id"] == row["id"]]
    current_month = current_month_key()
    month_bills = [
        bill for bill in apartment_bills if bill["bill_month"] == current_month
    ]
    return {
        "id": row["id"],
        "workspace_id": row["workspace_id"],
        "name": row["name"],
        "address": row["address"],
        "notes": row["notes"],
        "created_at": row["created_at"],
        "updated_at": row["updated_at"],
        "bill_count": len(apartment_bills),
        "current_month_total_cents": sum(bill["amount_cents"] for bill in month_bills),
        "current_month_due": sum(1 for bill in month_bills if bill["status"] != "paid"),
    }

KNOWN_BRAND_LOGOS = {
    "evn": "https://upload.wikimedia.org/wikipedia/commons/thumb/c/c9/EVN_Group_logo.svg/320px-EVN_Group_logo.svg.png",
    "elektr": "https://upload.wikimedia.org/wikipedia/commons/thumb/c/c9/EVN_Group_logo.svg/320px-EVN_Group_logo.svg.png",
    "telekom": "https://upload.wikimedia.org/wikipedia/commons/thumb/d/d4/Deutsche_Telekom_2022.svg/320px-Deutsche_Telekom_2022.svg.png",
    "t-home": "https://upload.wikimedia.org/wikipedia/commons/thumb/d/d4/Deutsche_Telekom_2022.svg/320px-Deutsche_Telekom_2022.svg.png",
    "t-mobile": "https://upload.wikimedia.org/wikipedia/commons/thumb/d/d4/Deutsche_Telekom_2022.svg/320px-Deutsche_Telekom_2022.svg.png",
    "vodovod": "https://images.unsplash.com/photo-1541888946425-d0fbb186a5b2?w=100&auto=format&fit=crop&q=60",
    "water": "https://images.unsplash.com/photo-1541888946425-d0fbb186a5b2?w=100&auto=format&fit=crop&q=60",
    "a1": "https://upload.wikimedia.org/wikipedia/commons/thumb/a/a2/A1_Telekom_Austria_Group_logo.svg/320px-A1_Telekom_Austria_Group_logo.svg.png",
}


def detect_brand_logo(name: str) -> str:
    norm = (name or "").lower()
    for brand, logo in KNOWN_BRAND_LOGOS.items():
        if brand in norm:
            return logo
    return ""


def serialize_category(row: sqlite3.Row) -> dict:
    keys = row.keys()
    logo = row["logo_url"] if "logo_url" in keys else ""
    return {
        "id": row["id"],
        "workspace_id": row["workspace_id"],
        "name": row["name"],
        "color": row["color"],
        "logo_url": logo or detect_brand_logo(row["name"]),
        "created_at": row["created_at"],
        "updated_at": row["updated_at"],
    }


def serialize_bill(row: sqlite3.Row) -> dict:
    keys = row.keys()
    doc_id = row["document_id"] if "document_id" in keys else ""
    doc_name = (
        row["doc_original_name"]
        if "doc_original_name" in keys and row["doc_original_name"]
        else ""
    )
    doc_url = f"/download/{doc_id}" if doc_id else ""
    cat_logo = (
        row["category_logo_url"]
        if "category_logo_url" in keys and row["category_logo_url"]
        else ""
    )
    cat_name = row["category_name"] if "category_name" in keys else ""
    return {
        "id": row["id"],
        "workspace_id": row["workspace_id"],
        "apartment_id": row["apartment_id"],
        "category_id": row["category_id"],
        "document_id": doc_id or "",
        "doc_original_name": doc_name or "",
        "download_url": doc_url,
        "bill_month": row["bill_month"],
        "due_date": row["due_date"],
        "amount_cents": row["amount_cents"],
        "amount": row["amount_cents"] / 100,
        "currency": row["currency"],
        "status": row["status"],
        "comment": row["comment"],
        "consumption_value": (
            row["consumption_value"] if "consumption_value" in keys else 0
        ),
        "consumption_unit": (
            row["consumption_unit"] if "consumption_unit" in keys else ""
        ),
        "created_at": row["created_at"],
        "updated_at": row["updated_at"],
        "apartment_name": row["apartment_name"],
        "category_name": cat_name,
        "category_color": (
            row["category_color"] if "category_color" in keys else "#1f4b99"
        ),
        "category_logo_url": cat_logo or detect_brand_logo(cat_name),
    }


def read_json_body(handler: BaseHTTPRequestHandler) -> dict:
    length = int(handler.headers.get("Content-Length", "0"))
    raw = handler.rfile.read(length) if length else b"{}"
    if not raw:
        return {}
    return json.loads(raw.decode("utf-8"))


def parse_form_data(handler: BaseHTTPRequestHandler) -> cgi.FieldStorage:
    env = {
        "REQUEST_METHOD": "POST",
        "CONTENT_TYPE": handler.headers.get("Content-Type", ""),
        "CONTENT_LENGTH": handler.headers.get("Content-Length", "0"),
    }
    return cgi.FieldStorage(
        fp=handler.rfile, headers=handler.headers, environ=env, keep_blank_values=True
    )


def get_form_item(form: cgi.FieldStorage, key: str):
    items = getattr(form, "list", None) or []
    for item in items:
        if getattr(item, "name", None) == key:
            return item
    return None


def field_value(form: cgi.FieldStorage, key: str, default: str = "") -> str:
    item = get_form_item(form, key)
    if item is None:
        return default
    value = item.value
    return value.strip() if isinstance(value, str) else default


def field_values(form: cgi.FieldStorage, key: str) -> list[str]:
    items = getattr(form, "list", None) or []
    values = []
    for entry in items:
        if getattr(entry, "name", None) != key:
            continue
        value = entry.value.strip()
        if value:
            values.append(value)
    return values


def form_values_dict(form: cgi.FieldStorage) -> dict[str, str]:
    values: dict[str, str] = {}
    for item in getattr(form, "list", None) or []:
        name = getattr(item, "name", None)
        value = getattr(item, "value", None)
        if name and isinstance(value, str):
            values[name] = value.strip()
    return values


def parse_json_field(
    form: cgi.FieldStorage, key: str, default: dict | None = None
) -> dict:
    raw = clean_text(form.getfirst(key, ""))
    if not raw:
        return default.copy() if isinstance(default, dict) else {}
    try:
        parsed = json.loads(raw)
    except Exception:
        return default.copy() if isinstance(default, dict) else {}
    return (
        parsed
        if isinstance(parsed, dict)
        else (default.copy() if isinstance(default, dict) else {})
    )


def document_member_ids(conn: sqlite3.Connection, document_id: str) -> list[str]:
    rows = conn.execute(
        "SELECT member_id FROM member_documents WHERE document_id = ? ORDER BY created_at",
        (document_id,),
    ).fetchall()
    return [row["member_id"] for row in rows]


def update_document_links(
    conn: sqlite3.Connection, document_id: str, member_ids: list[str]
) -> None:
    conn.execute("DELETE FROM member_documents WHERE document_id = ?", (document_id,))
    for member_id in member_ids:
        conn.execute(
            "INSERT OR IGNORE INTO member_documents (member_id, document_id, created_at) VALUES (?, ?, ?)",
            (member_id, document_id, now_iso()),
        )


def save_upload_file(file_field) -> tuple[str, str, str, int]:
    """Save uploaded FieldStorage file to UPLOAD_DIR and return (stored_path_str, original_name, mime_type, file_size)."""
    original_name, raw_bytes, mime_type = read_uploaded_file(file_field)
    doc_id = uuid.uuid4().hex
    stored_name = f"{doc_id}_{safe_name(original_name)}"
    stored_path = UPLOAD_DIR / stored_name
    with stored_path.open("wb") as handle:
        handle.write(raw_bytes)
        return str(stored_path), original_name, mime_type, len(raw_bytes)


def extract_file_ocr_text(stored_path_str: str, original_name: str) -> tuple[str, str]:
    stored_path = Path(stored_path_str)
    ocr_result = {"text": "", "pages": [], "source": "none"}
    existing_text = ""
    if original_name.lower().endswith(
        (".pdf", ".png", ".jpg", ".jpeg", ".tif", ".tiff", ".webp")
    ):
        ocr_result = run_native_ocr(stored_path)
        existing_text = clean_text(ocr_result.get("text", ""))
        if not existing_text and original_name.lower().endswith(".pdf"):
            raw_bytes = stored_path.read_bytes()
            existing_text, _ = scan_file_for_text(original_name, raw_bytes)
            ocr_mode = ocr_result.get("source", "native") if existing_text else "none"
            return existing_text, ocr_mode


def insert_document_from_form(
    form: cgi.FieldStorage, suggestions: dict | None = None
) -> dict:
    title = clean_text(form.getfirst("title", ""))
    category = clean_text(form.getfirst("category", "general")) or "general"
    document_type = clean_text(form.getfirst("document_type", "document")) or "document"
    issue_date = clean_text(form.getfirst("issue_date", ""))
    expiration_date = clean_text(form.getfirst("expiration_date", ""))
    document_number = clean_text(form.getfirst("document_number", ""))
    notes = clean_text(form.getfirst("notes", ""))
    linked_members = field_values(form, "member_ids")
    extracted_json = parse_json_field(form, "extracted_json")

    file_field = get_form_item(form, "file")
    if file_field is None or not getattr(file_field, "filename", None):
        raise ValueError("Please choose a file to upload.")

    original_name, raw_bytes, mime_type = read_uploaded_file(file_field)
    file_hash = hashlib.sha256(raw_bytes).hexdigest()

    conn = connect()
    duplicate = conn.execute(
        """
        SELECT * FROM documents
        WHERE workspace_id = ? AND sha256_hash = ?
        ORDER BY datetime(created_at) ASC LIMIT 1
        """,
        (SYSTEM_WORKSPACE, file_hash),
    ).fetchone()
    conn.close()
    if duplicate is not None:
        raise ValueError(
            f"Duplicate document prevented. The file '{original_name}' has identical content to archived document '{duplicate['title']}'."
        )

    doc_id = uuid.uuid4().hex
    stored_name = f"{doc_id}_{safe_name(original_name)}"
    stored_path = UPLOAD_DIR / stored_name
    with stored_path.open("wb") as handle:
        handle.write(raw_bytes)

    ocr_result = {"text": "", "pages": [], "source": "none"}
    existing_text = ""
    if original_name.lower().endswith(
        (".pdf", ".png", ".jpg", ".jpeg", ".tif", ".tiff", ".webp")
    ):
        ocr_result = run_native_ocr(stored_path)
        existing_text = clean_text(ocr_result.get("text", ""))
        if not existing_text and original_name.lower().endswith(".pdf"):
            existing_text, _ = scan_file_for_text(original_name, raw_bytes)

    ocr_mode = ocr_result.get("source", "native") if existing_text else "none"

    if suggestions is None:
        conn = connect()
        family_rows = conn.execute(
            "SELECT id, full_name, aliases FROM family_members WHERE workspace_id = ? ORDER BY full_name COLLATE NOCASE",
            (SYSTEM_WORKSPACE,),
        ).fetchall()
        conn.close()
        suggestions = suggest_from_text(existing_text, original_name, family_rows)

    title = (
        title
        or suggestions.get("suggested_title")
        or Path(original_name).stem.replace("_", " ").title()
    )
    document_type = (
        document_type
        if document_type != "document"
        else suggestions.get("suggested_document_type", "document")
    )
    category = (
        category
        if category != "general"
        else suggestions.get("suggested_category", "general")
    )
    issue_date = issue_date or suggestions.get("suggested_issue_date", "")
    expiration_date = expiration_date or suggestions.get(
        "suggested_expiration_date", ""
    )
    document_number = document_number or suggestions.get(
        "suggested_document_number", ""
    )

    suggested_fields = suggestions.get("structured_fields", {}) if suggestions else {}
    if (
        not extracted_json
        or not isinstance(extracted_json, dict)
        or len(extracted_json) == 0
    ):
        extracted_json = suggested_fields
    else:
        extracted_json = {**suggested_fields, **extracted_json}

    conn = connect()
    conn.execute(
        """
        INSERT INTO documents (
            id, workspace_id, title, category, document_type, issue_date, expiration_date, document_number, notes, extracted_json,
            original_name, stored_name, stored_path, mime_type, file_size,
            ocr_text, ocr_mode, sha256_hash, created_at, updated_at
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        """,
        (
            doc_id,
            SYSTEM_WORKSPACE,
            title,
            category,
            document_type,
            issue_date or None,
            expiration_date or None,
            document_number,
            notes,
            json.dumps(extracted_json, ensure_ascii=False),
            original_name,
            stored_name,
            str(stored_path),
            mime_type,
            len(raw_bytes),
            existing_text,
            ocr_mode,
            file_hash,
            now_iso(),
            now_iso(),
        ),
    )
    update_document_links(conn, doc_id, linked_members)
    for page in ocr_result.get("pages", []):
        if not isinstance(page, dict):
            continue
        page_text = clean_text(str(page.get("text", "")))
        if not page_text:
            continue
        conn.execute(
            """
            INSERT INTO document_ocr_pages (id, document_id, page_number, text, source, created_at)
            VALUES (?, ?, ?, ?, ?, ?)
            """,
            (
                uuid.uuid4().hex,
                doc_id,
                int(page.get("page", 1) or 1),
                page_text,
                clean_text(str(page.get("source", ocr_result.get("source", "native")))),
                now_iso(),
            ),
        )
    conn.commit()
    row = conn.execute("SELECT * FROM documents WHERE id = ?", (doc_id,)).fetchone()
    conn.close()
    return serialize_document(row, linked_members)


def update_document_from_form(document_id: str, form: cgi.FieldStorage) -> dict:
    conn = connect()
    current = conn.execute(
        "SELECT * FROM documents WHERE id = ?", (document_id,)
    ).fetchone()
    if current is None:
        conn.close()
        raise ValueError("Document not found.")

    title = clean_text(form.getfirst("title", "")) or current["title"]
    category = clean_text(form.getfirst("category", "")) or current["category"]
    document_type = (
        clean_text(form.getfirst("document_type", "")) or current["document_type"]
    )
    issue_date = clean_text(form.getfirst("issue_date", current["issue_date"] or ""))
    expiration_date = clean_text(
        form.getfirst("expiration_date", current["expiration_date"] or "")
    )
    document_number = clean_text(
        form.getfirst("document_number", current["document_number"] or "")
    )
    notes = clean_text(form.getfirst("notes", current["notes"] or ""))
    linked_members = field_values(form, "member_ids")
    form_items = getattr(form, "list", None) or []
    has_member_ids = any(getattr(item, "name", "") == "member_ids" for item in form_items)
    if not has_member_ids:
        linked_members = document_member_ids(conn, document_id)
    extracted_json = parse_json_field(
        form, "extracted_json", default=json.loads(current["extracted_json"] or "{}")
    )

    file_field = get_form_item(form, "file")
    original_name = current["original_name"]
    stored_name = current["stored_name"]
    stored_path = Path(current["stored_path"]) if current["stored_path"] else None
    mime_type = current["mime_type"]
    file_size = int(current["file_size"] or 0)
    ocr_text = current["ocr_text"]
    ocr_mode = current["ocr_mode"]
    sha256_hash = current["sha256_hash"] if "sha256_hash" in current.keys() else ""

    if file_field is not None and getattr(file_field, "filename", None):
        original_name_new, raw_bytes, mime_type_new = read_uploaded_file(file_field)
        sha256_hash_new = hashlib.sha256(raw_bytes).hexdigest()
        duplicate = conn.execute(
            """
            SELECT title FROM documents
            WHERE workspace_id = ? AND sha256_hash = ? AND id != ?
            ORDER BY datetime(created_at) ASC LIMIT 1
            """,
            (SYSTEM_WORKSPACE, sha256_hash_new, document_id),
        ).fetchone()
        if duplicate is not None:
            conn.close()
            raise ValueError(
                f"Duplicate document prevented. The replacement file '{original_name_new}' has identical content to archived document '{duplicate['title']}'."
            )
        new_doc_name = f"{document_id}_{safe_name(original_name_new)}"
        new_path = UPLOAD_DIR / new_doc_name
        with new_path.open("wb") as handle:
            handle.write(raw_bytes)
        if stored_path and stored_path.exists() and stored_path != new_path:
            try:
                stored_path.unlink()
            except Exception:
                pass
        original_name = original_name_new
        stored_name = new_doc_name
        stored_path = new_path
        mime_type = mime_type_new
        file_size = len(raw_bytes)
        sha256_hash = sha256_hash_new

        ocr_result = {"text": "", "pages": [], "source": "none"}
        existing_text = ""
        if original_name.lower().endswith(
            (".pdf", ".png", ".jpg", ".jpeg", ".tif", ".tiff", ".webp")
        ):
            ocr_result = run_native_ocr(stored_path)
            existing_text = clean_text(ocr_result.get("text", ""))
            if not existing_text and original_name.lower().endswith(".pdf"):
                existing_text, _ = scan_file_for_text(original_name, raw_bytes)
        ocr_text = existing_text
        ocr_mode = ocr_result.get("source", "native") if existing_text else "none"
        conn.execute(
            "DELETE FROM document_ocr_pages WHERE document_id = ?", (document_id,)
        )
        for page in ocr_result.get("pages", []):
            if not isinstance(page, dict):
                continue
            page_text = clean_text(str(page.get("text", "")))
            if not page_text:
                continue
            conn.execute(
                """
                INSERT INTO document_ocr_pages (id, document_id, page_number, text, source, created_at)
                VALUES (?, ?, ?, ?, ?, ?)
                """,
                (
                    uuid.uuid4().hex,
                    document_id,
                    int(page.get("page", 1) or 1),
                    page_text,
                    clean_text(
                        str(page.get("source", ocr_result.get("source", "native")))
                    ),
                    now_iso(),
                ),
            )

    if ocr_text:
        auto_extracted, _, _ = extract_structured_fields(ocr_text, original_name)
        extracted_json = {**auto_extracted, **(extracted_json or {})}

    conn.execute(
        """
        UPDATE documents
        SET title = ?, category = ?, document_type = ?, issue_date = ?, expiration_date = ?, document_number = ?,
            notes = ?, extracted_json = ?, original_name = ?, stored_name = ?, stored_path = ?, mime_type = ?,
            file_size = ?, ocr_text = ?, ocr_mode = ?, sha256_hash = ?, updated_at = ?
        WHERE id = ?
        """,
        (
            title,
            category,
            document_type,
            issue_date or None,
            expiration_date or None,
            document_number,
            notes,
            json.dumps(extracted_json, ensure_ascii=False),
            original_name,
            stored_name,
            str(stored_path) if stored_path else "",
            mime_type,
            file_size,
            ocr_text,
            ocr_mode,
            sha256_hash,
            now_iso(),
            document_id,
        ),
    )
    update_document_links(conn, document_id, linked_members)
    conn.commit()
    row = conn.execute(
        "SELECT * FROM documents WHERE id = ?", (document_id,)
    ).fetchone()
    conn.close()
    if current["document_type"] != document_type:
        record_ml_feedback(
            document_id,
            "bill_classification",
            {"is_bill": document_type in {"utility_bill", "invoice", "receipt", "statement"}, "document_type": document_type, "category": category},
        )
    try:
        sync_bill_from_document(document_id, ocr_text, document_type if document_type in {"utility_bill", "invoice", "receipt", "statement"} else "")
    except Exception:
        pass
    return serialize_document(row, linked_members)


def delete_document(document_id: str) -> None:
    conn = connect()
    row = conn.execute(
        "SELECT * FROM documents WHERE id = ?", (document_id,)
    ).fetchone()
    if row is None:
        conn.close()
        raise ValueError("Document not found.")
    conn.execute("DELETE FROM bills WHERE document_id = ?", (document_id,))
    conn.execute("DELETE FROM document_ocr_pages WHERE document_id = ?", (document_id,))
    conn.execute("DELETE FROM member_documents WHERE document_id = ?", (document_id,))
    conn.execute("DELETE FROM documents WHERE id = ?", (document_id,))
    conn.commit()
    conn.close()
    stored_path = clean_text(row["stored_path"])
    if stored_path:
        try:
            Path(stored_path).unlink(missing_ok=True)
        except Exception:
            pass


def auto_link_member_to_documents(
    conn: sqlite3.Connection, member_id: str, full_name: str, aliases: str = ""
) -> None:
    variants = member_name_variants(full_name, aliases)
    if not variants:
        return
    docs = conn.execute(
        "SELECT id, title, original_name, ocr_text, analysis_json FROM documents"
    ).fetchall()
    for doc in docs:
        blob = f"{doc['title'] or ''}\n{doc['original_name'] or ''}\n{doc['ocr_text'] or ''}"
        if any(is_member_in_text(variant, blob) for variant in variants):
            try:
                analysis = json.loads(doc["analysis_json"] or "{}") if doc["analysis_json"] else {}
            except Exception:
                analysis = {}
            suggested_ids = analysis.get("suggested_member_ids") or []
            if member_id not in suggested_ids:
                suggested_ids.append(member_id)
                analysis["suggested_member_ids"] = suggested_ids
                conn.execute(
                    "UPDATE documents SET analysis_json = ?, updated_at = ? WHERE id = ?",
                    (json.dumps(analysis, ensure_ascii=False), now_iso(), doc["id"]),
                )
            conn.execute(
                "INSERT OR IGNORE INTO member_documents (member_id, document_id, created_at) VALUES (?, ?, ?)",
                (member_id, doc["id"], now_iso()),
            )
    conn.commit()


def auto_link_all_documents(conn: sqlite3.Connection) -> None:
    members = conn.execute("SELECT id, full_name, aliases FROM family_members").fetchall()
    for member in members:
        auto_link_member_to_documents(conn, member["id"], member["full_name"], member["aliases"])


def add_family_member(form: cgi.FieldStorage) -> dict:
    member_id = uuid.uuid4().hex
    full_name = clean_text(form.getfirst("full_name", ""))
    if not full_name:
        raise ValueError("Family member name is required.")
    aliases = clean_text(form.getfirst("aliases", ""))
    relation = clean_text(form.getfirst("relation", ""))
    birth_date = clean_text(form.getfirst("birth_date", ""))
    notes = clean_text(form.getfirst("notes", ""))
    profile_fields = parse_profile_fields(parse_json_field(form, "profile_fields"))

    photo_field = get_form_item(form, "photo")
    photo_name = ""
    photo_path = ""
    if photo_field is not None and getattr(photo_field, "filename", None):
        original_name, raw_bytes, _ = read_uploaded_file(photo_field)
        photo_name = original_name
        stored_name = f"{member_id}_{safe_name(original_name)}"
        photo_path_obj = PHOTO_DIR / stored_name
        with photo_path_obj.open("wb") as handle:
            handle.write(raw_bytes)
        photo_path = str(photo_path_obj)

    conn = connect()
    conn.execute(
        """
        INSERT INTO family_members (
            id, workspace_id, full_name, aliases, relation, birth_date, notes,
            profile_fields_json, photo_name, photo_path, created_at, updated_at
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        """,
        (
            member_id,
            SYSTEM_WORKSPACE,
            full_name,
            aliases,
            relation,
            birth_date,
            notes,
            json.dumps(profile_fields, ensure_ascii=False),
            photo_name,
            photo_path,
            now_iso(),
            now_iso(),
        ),
    )
    conn.commit()
    auto_link_member_to_documents(conn, member_id, full_name, aliases)
    row = conn.execute(
        "SELECT * FROM family_members WHERE id = ?", (member_id,)
    ).fetchone()
    conn.close()
    return serialize_family_member(row, [])


def update_family_member(member_id: str, form: cgi.FieldStorage) -> dict:
    current = fetch_one("SELECT * FROM family_members WHERE id = ?", (member_id,))
    if current is None:
        raise ValueError("Family member not found.")

    full_name = clean_text(form.getfirst("full_name", current["full_name"]))
    if not full_name:
        raise ValueError("Family member name is required.")
    aliases = clean_text(form.getfirst("aliases", current["aliases"] if "aliases" in current.keys() else ""))
    relation = clean_text(form.getfirst("relation", current["relation"]))
    birth_date = clean_text(form.getfirst("birth_date", current["birth_date"]))
    notes = clean_text(form.getfirst("notes", current["notes"]))
    current_fields = parse_profile_fields(current["profile_fields_json"] if "profile_fields_json" in current.keys() else "{}")
    profile_fields = parse_profile_fields(form.getfirst("profile_fields", "")) if any(getattr(item, "name", "") == "profile_fields" for item in getattr(form, "list", None) or []) else current_fields
    photo_path = current["photo_path"]
    photo_name = current["photo_name"]
    if form.getfirst("remove_photo", "") == "true":
        photo_path = ""
        photo_name = ""
    photo_field = get_form_item(form, "photo")
    if photo_field is not None and getattr(photo_field, "filename", None):
        original_name, raw_bytes, _ = read_uploaded_file(photo_field)
        photo_name = original_name
        stored_name = f"{member_id}_{safe_name(original_name)}"
        photo_path_obj = PHOTO_DIR / stored_name
        with photo_path_obj.open("wb") as handle:
            handle.write(raw_bytes)
        photo_path = str(photo_path_obj)

    conn = connect()
    conn.execute(
        """
    UPDATE family_members
    SET full_name = ?, aliases = ?, relation = ?, birth_date = ?, notes = ?, profile_fields_json = ?, photo_name = ?, photo_path = ?, updated_at = ?
    WHERE id = ?
    """,
        (
            full_name,
            aliases,
            relation,
            birth_date,
            notes,
            json.dumps(profile_fields, ensure_ascii=False),
            photo_name,
            photo_path,
            now_iso(),
            member_id,
        ),
    )
    conn.commit()
    auto_link_member_to_documents(conn, member_id, full_name, aliases)
    row = conn.execute(
        "SELECT * FROM family_members WHERE id = ?", (member_id,)
    ).fetchone()
    doc_ids = [
        item["document_id"]
        for item in conn.execute(
            "SELECT document_id FROM member_documents WHERE member_id = ?",
            (member_id,),
        ).fetchall()
    ]
    conn.close()
    return serialize_family_member(row, doc_ids)


def add_apartment(form: cgi.FieldStorage) -> dict:
    name = field_value(form, "name") or clean_text(form.getfirst("name", ""))
    if not name:
        raise ValueError("Apartment name is required.")
    address = field_value(form, "address") or clean_text(form.getfirst("address", ""))
    notes = field_value(form, "notes") or clean_text(form.getfirst("notes", ""))
    conn = connect()
    existing = conn.execute(
        "SELECT * FROM apartments WHERE workspace_id = ? AND LOWER(name) = LOWER(?)",
        (SYSTEM_WORKSPACE, name),
    ).fetchone()
    if existing:
        conn.execute(
            "UPDATE apartments SET address = ?, notes = ?, updated_at = ? WHERE id = ?",
            (
                address or existing["address"],
                notes or existing["notes"],
                now_iso(),
                existing["id"],
            ),
        )
        conn.commit()
        row = conn.execute(
            "SELECT * FROM apartments WHERE id = ?", (existing["id"],)
        ).fetchone()
        conn.close()
        return serialize_apartment(row, [])

    apartment_id = uuid.uuid4().hex
    conn.execute(
        """
    INSERT INTO apartments (id, workspace_id, name, address, notes, created_at, updated_at)
    VALUES (?, ?, ?, ?, ?, ?, ?)
    """,
        (
            apartment_id,
            SYSTEM_WORKSPACE,
            name,
            address,
            notes,
            now_iso(),
            now_iso(),
        ),
    )
    conn.commit()
    row = conn.execute(
        "SELECT * FROM apartments WHERE id = ?", (apartment_id,)
    ).fetchone()
    conn.close()
    return serialize_apartment(row, [])


def add_category(form: cgi.FieldStorage) -> dict:
    name = field_value(form, "name") or clean_text(form.getfirst("name", ""))
    if not name:
        raise ValueError("Category name is required.")
    color = (
        field_value(form, "color")
        or clean_text(form.getfirst("color", "#1f4b99"))
        or "#1f4b99"
    )
    logo_url = field_value(form, "logo_url") or clean_text(
        form.getfirst("logo_url", "")
    )

    try:
        file_item = form["logo"]
    except (KeyError, TypeError):
        file_item = None
    if file_item is not None and getattr(file_item, "filename", None):
        payload = file_item.file.read()
        if payload:
            extension = Path(file_item.filename).suffix.lower() or ".png"
            logo_filename = f"logo_{uuid.uuid4().hex}{extension}"
            logo_path = PHOTO_DIR / logo_filename
            logo_path.write_bytes(payload)
            logo_url = f"/photos/{logo_filename}"

    if not logo_url:
        logo_url = detect_brand_logo(name)

    conn = connect()
    existing = conn.execute(
        "SELECT * FROM bill_categories WHERE workspace_id = ? AND LOWER(name) = LOWER(?)",
        (SYSTEM_WORKSPACE, name),
    ).fetchone()
    if existing:
        conn.execute(
            "UPDATE bill_categories SET color = ?, logo_url = ?, updated_at = ? WHERE id = ?",
            (color, logo_url or existing["logo_url"], now_iso(), existing["id"]),
        )
        conn.commit()
        row = conn.execute(
            "SELECT * FROM bill_categories WHERE id = ?", (existing["id"],)
        ).fetchone()
        conn.close()
        return serialize_category(row)

    category_id = uuid.uuid4().hex
    conn.execute(
        """
    INSERT INTO bill_categories (id, workspace_id, name, color, logo_url, created_at, updated_at)
    VALUES (?, ?, ?, ?, ?, ?, ?)
    """,
        (
            category_id,
            SYSTEM_WORKSPACE,
            name,
            color,
            logo_url,
            now_iso(),
            now_iso(),
        ),
    )
    conn.commit()
    row = conn.execute(
        "SELECT * FROM bill_categories WHERE id = ?", (category_id,)
    ).fetchone()
    conn.close()
    return serialize_category(row)


def update_apartment(apartment_id: str, form: cgi.FieldStorage) -> dict:
    current = fetch_one("SELECT * FROM apartments WHERE id = ?", (apartment_id,))
    if current is None:
        raise ValueError("Apartment not found.")
    name = field_value(form, "name", current["name"])
    if not name:
        raise ValueError("Apartment name is required.")
    address = field_value(form, "address", current["address"])
    notes = field_value(form, "notes", current["notes"])
    conn = connect()
    conn.execute(
        """
        UPDATE apartments
        SET name = ?, address = ?, notes = ?, updated_at = ?
        WHERE id = ?
        """,
        (name, address, notes, now_iso(), apartment_id),
    )
    conn.commit()
    row = conn.execute(
        "SELECT * FROM apartments WHERE id = ?", (apartment_id,)
    ).fetchone()
    conn.close()
    return serialize_apartment(row, [])


def update_category(category_id: str, form: cgi.FieldStorage) -> dict:
    current = fetch_one(
        "SELECT * FROM bill_categories WHERE id = ?", (category_id,)
    )
    if current is None:
        raise ValueError("Bill category not found.")
    name = field_value(form, "name", current["name"])
    if not name:
        raise ValueError("Category name is required.")
    color = field_value(form, "color", current["color"])
    logo_url = field_value(form, "logo_url", current["logo_url"])
    conn = connect()
    conn.execute(
        """
        UPDATE bill_categories
        SET name = ?, color = ?, logo_url = ?, updated_at = ?
        WHERE id = ?
        """,
        (name, color, logo_url, now_iso(), category_id),
    )
    conn.commit()
    row = conn.execute(
        "SELECT * FROM bill_categories WHERE id = ?", (category_id,)
    ).fetchone()
    conn.close()
    return serialize_category(row)


def add_bill(form: cgi.FieldStorage) -> dict:
    apartment_id = field_value(form, "apartment_id") or clean_text(
        form.getfirst("apartment_id", "")
    )
    category_id = field_value(form, "category_id") or clean_text(
        form.getfirst("category_id", "")
    )
    bill_month = field_value(form, "bill_month") or clean_text(
        form.getfirst("bill_month", "")
    )
    due_date = field_value(form, "due_date") or clean_text(
        form.getfirst("due_date", "")
    )
    amount = field_value(form, "amount") or clean_text(form.getfirst("amount", "0"))
    currency = (
        field_value(form, "currency")
        or clean_text(form.getfirst("currency", "EUR"))
        or "EUR"
    )
    status = (
        field_value(form, "status")
        or clean_text(form.getfirst("status", "open"))
        or "open"
    )
    comment = field_value(form, "comment") or clean_text(form.getfirst("comment", ""))
    consumption_value = field_value(form, "consumption_value", "0")
    consumption_unit = field_value(form, "consumption_unit", "")

    if not apartment_id or not category_id or not bill_month or not due_date:
        raise ValueError("Apartment, category, bill month, and due date are required.")
    if not re.fullmatch(r"\d{4}-\d{2}", bill_month):
        raise ValueError("Bill month must use YYYY-MM format.")
    if parse_iso_date(due_date) is None:
        raise ValueError("Due date must be a valid date.")
    if status not in {"open", "paid", "late"}:
        raise ValueError("Bill status must be open, paid, or late.")

    try:
        amount_cents = int(round(float(amount.replace(",", ".")) * 100))
    except Exception as exc:
        raise ValueError("Amount must be a valid number.") from exc
    if amount_cents < 0:
        raise ValueError("Amount cannot be negative.")

    bill_id = uuid.uuid4().hex
    conn = connect()
    apartment_exists = conn.execute(
        "SELECT 1 FROM apartments WHERE id = ? AND workspace_id = ?",
        (apartment_id, SYSTEM_WORKSPACE),
    ).fetchone()
    category_exists = conn.execute(
        "SELECT 1 FROM bill_categories WHERE id = ? AND workspace_id = ?",
        (category_id, SYSTEM_WORKSPACE),
    ).fetchone()
    if apartment_exists is None or category_exists is None:
        conn.close()
        raise ValueError("Choose a valid apartment and bill category.")
    conn.execute(
        """
        INSERT INTO bills (
            id, workspace_id, apartment_id, category_id, bill_month, due_date,
            amount_cents, currency, status, comment, consumption_value,
            consumption_unit, created_at, updated_at
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        """,
        (
            bill_id,
            SYSTEM_WORKSPACE,
            apartment_id,
            category_id,
            bill_month,
            due_date,
            amount_cents,
            currency,
            status,
            comment,
            float(consumption_value or 0),
            consumption_unit,
            now_iso(),
            now_iso(),
        ),
    )
    conn.commit()
    row = conn.execute(
        """
        SELECT b.*, a.name AS apartment_name, c.name AS category_name, c.color AS category_color
        FROM bills b
        JOIN apartments a ON a.id = b.apartment_id
        JOIN bill_categories c ON c.id = b.category_id
        WHERE b.id = ?
        """,
        (bill_id,),
    ).fetchone()
    conn.close()
    return serialize_bill(row)


def update_bill(bill_id: str, form: cgi.FieldStorage) -> dict:
    conn = connect()
    current = conn.execute("SELECT * FROM bills WHERE id = ?", (bill_id,)).fetchone()
    if not current:
        conn.close()
        raise ValueError("Bill not found.")

    status = field_value(form, "status") or clean_text(
        form.getfirst("status", current["status"])
    )
    apartment_id = field_value(form, "apartment_id") or clean_text(
        form.getfirst("apartment_id", current["apartment_id"])
    )
    category_id = field_value(form, "category_id") or clean_text(
        form.getfirst("category_id", current["category_id"])
    )
    bill_month = field_value(form, "bill_month") or clean_text(
        form.getfirst("bill_month", current["bill_month"])
    )
    due_date = field_value(form, "due_date") or clean_text(
        form.getfirst("due_date", current["due_date"])
    )
    amount = field_value(form, "amount")
    currency = field_value(form, "currency") or clean_text(
        form.getfirst("currency", current["currency"])
    )
    comment = (
        field_value(form, "comment")
        if form.getvalue("comment") is not None
        else current["comment"]
    )

    amount_cents = current["amount_cents"]
    if amount:
        try:
            amount_cents = int(round(float(str(amount).replace(",", ".")) * 100))
        except Exception:
            pass

    conn.execute(
        """
        UPDATE bills
        SET apartment_id = ?, category_id = ?, bill_month = ?, due_date = ?, amount_cents = ?, currency = ?, status = ?, comment = ?, updated_at = ?
        WHERE id = ?
        """,
        (
            apartment_id,
            category_id,
            bill_month,
            due_date,
            amount_cents,
            currency,
            status,
            comment,
            now_iso(),
            bill_id,
        ),
    )
    conn.commit()

    row = conn.execute(
        """
        SELECT b.*, a.name AS apartment_name, c.name AS category_name, c.color AS category_color
        FROM bills b
        JOIN apartments a ON a.id = b.apartment_id
        JOIN bill_categories c ON c.id = b.category_id
        WHERE b.id = ?
        """,
        (bill_id,),
    ).fetchone()
    conn.close()
    return serialize_bill(row)


def parse_numeric_amount_value(raw_str: str) -> float | None:
    cleaned = raw_str.strip().replace(" ", "")
    if not cleaned:
        return None
    if "," in cleaned:
        parts = cleaned.split(",")
        integer_part = parts[0].replace(".", "")
        decimal_part = parts[1] if len(parts) > 1 else "00"
        try:
            return float(f"{integer_part}.{decimal_part[:2]}")
        except Exception:
            return None
    elif "." in cleaned:
        parts = cleaned.split(".")
        if len(parts) == 2 and len(parts[1]) == 3:
            try:
                return float("".join(parts))
            except Exception:
                return None
        else:
            try:
                return float(cleaned)
            except Exception:
                return None
    else:
        try:
            return float(cleaned)
        except Exception:
            return None


def parse_bill_amount_and_currency(text: str) -> tuple[int, str]:
    text_lower = text.lower()
    currency = "EUR"
    if any(kw in text_lower for kw in ["ден", "мкд", "mkd", "денари"]):
        currency = "MKD"
    elif any(kw in text_lower for kw in ["usd", "$"]):
        currency = "USD"
    elif any(kw in text_lower for kw in ["eur", "евра", "ευρώ", "€"]):
        currency = "EUR"

    # Priority 1: Current monthly charge patterns (avoids picking total past debt / balance)
    current_charge_patterns = [
        r"(?:тековна\s*сметка|тековно\s*задолжение|износ\s*за\s*овој\s*месец|тековен\s*износ|тековна\s*фактура|сметка\s*за\s*месец|износ\s*на\s*сметка|current\s*charge|current\s*bill|current\s*amount|monthly\s*charge)\s*[:#-]?\s*(?:eur|ευρώ|евра|мкд|ден|\$|€)?\s*([0-9]{1,3}(?:[.,\s][0-9]{3})*(?:[.,][0-9]{2})?)",
    ]
    for pattern in current_charge_patterns:
        for match_value in re.findall(pattern, text_lower, flags=re.UNICODE):
            if isinstance(match_value, tuple):
                match_value = match_value[0]
            val = parse_numeric_amount_value(match_value)
            if val is not None and val > 1.5 and val not in (2024.0, 2025.0, 2026.0, 2027.0):
                return int(round(val * 100)), currency

    # Priority 2: General total due / invoice amount patterns
    patterns = [
        r"(?:вкупно\s*за\s*плаќање|вкупно\s*за\s*плакање|вкупен\s*износ\s*на\s*фактура|вкупно\s*износ|вкупно\s*фактурирано|износ\s*на\s*фактура|сума\s*за\s*плаќање|за\s*наплата|total\s*due|total\s*amount|amount\s*due|total\s*to\s*pay|grand\s*total|συνολικό\s*ποσό|πληρωτέο\s*ποσό|σύνολο)\s*[:#-]?\s*(?:eur|ευρώ|евра|мкд|ден|\$|€)?\s*([0-9]{1,3}(?:[.,\s][0-9]{3})*(?:[.,][0-9]{2})?)",
        r"(?:вкупно\s*за\s*плаќање|вкупен\s*износ\s*на\s*фактура|за\s*наплата|total\s*due|total\s*amount)[^\n]{0,80}?([0-9]{1,3}(?:[.,\s][0-9]{3})*(?:[.,][0-9]{2})?)",
        r"(?:вкупно|total|износ|сума|σύνολο|ποσό)\s*[:#-]?\s*(?:eur|ευρώ|евра|мкд|ден|\$|€)?\s*([0-9]{1,3}(?:[.,\s][0-9]{3})*(?:[.,][0-9]{2})?)",
        r"([0-9]{1,3}(?:[.,\s][0-9]{3})*(?:[.,][0-9]{2})?)\s*(?:ден|мкд|mkd|евра|ευρώ|eur|€|\$)",
    ]

    for pattern in patterns:
        candidate_values = []
        for match_value in re.findall(pattern, text_lower, flags=re.UNICODE):
            if isinstance(match_value, tuple):
                match_value = match_value[0]
            value = parse_numeric_amount_value(match_value)
            if (
                value is not None
                and value > 1.5
                and value not in (2024.0, 2025.0, 2026.0, 2027.0)
            ):
                candidate_values.append(value)
        if candidate_values:
            return int(round(max(candidate_values) * 100)), currency
    return 0, currency


def parse_utility_consumption(text: str) -> tuple[float, str]:
    normalized = text.lower().replace(",", ".")
    patterns = [
        (r"([0-9]+(?:\.[0-9]+)?)\s*(?:kwh|кwh|квч|κιλοβατώρες)", "kWh"),
        (r"([0-9]+(?:\.[0-9]+)?)\s*(?:m3|m³|м3|м³|κυβικά)", "m³"),
        (r"([0-9]+(?:\.[0-9]+)?)\s*(?:units?|μονάδες|единици)", "units"),
    ]
    for pattern, unit in patterns:
        values = [
            float(match)
            for match in re.findall(pattern, normalized, flags=re.UNICODE)
            if float(match) > 0
        ]
        if values:
            return max(values), unit
    return 0.0, ""


def extract_bill_ocr_data(text: str, filename: str) -> dict:
    """Extract category, total amount, bill month, due date, and comment from bill OCR text."""
    lines = [l.strip() for l in text.splitlines() if l.strip()]
    text_lower = text.lower()
    filename_lower = re.sub(r"[_-]+", " ", filename.lower())

    category_name = "Utility Bill"
    cat_keywords = [
        (
            "EVN",
            [
                r"\bevn\b",
                r"\bевн\b",
                r"\bелектродистрибуција\b",
                r"\bелектродистрибутивн",
                r"\bелектричн[а-я]*\s+енерги",
                r"\bпотрошен[а-я]*\s+електричн",
                r"\bструја\b",
                r"\belectricity\b",
                r"\belectric\s+(?:energy|power)\b",
                r"\bkwh\b",
                r"\bкwh\b",
                r"\bквч\b",
                r"\bηλεκτρ",
            ],
        ),
        ("Telekabel", [r"\btelekabel\b", r"\bтелекабел\b", r"\brobo\b"]),
        ("Telekom", [r"\btelekom\b", r"\bтелеком\b", r"\bt-home\b", r"\bt-mobile\b", r"\bτηλεπικοινων"]),
        (
            "ESM Snabduvanje",
            [r"\besm\b", r"\bесм\b", r"\bтоплификација\b", r"\bгреење\b", r"\bпарно\b"],
        ),
        (
            "Vodovod",
            [
                r"\bvodovod\b",
                r"\bводовод\b",
                r"\bканализација\b",
                r"\bвода\b",
                r"\bwater\b",
                r"\bύδρευση\b",
                r"\bνερό\b",
            ],
        ),
        (
            "City Housing",
            [
                r"\bградско\s*станбено\b",
                r"\bкуќен\s*совет\b",
                r"\bhousing\b",
                r"\brent\b",
            ],
        ),
        (
            "Invoice",
            [
                r"\bproinvoice\b",
                r"\bproforma\b",
                r"\binvoice\b",
                r"\bпрофактура\b",
                r"\bфактура\b",
                r"\bfaktura\b",
            ],
        ),
    ]
    for cat_title, patterns in cat_keywords:
        if any(
            re.search(pat, text_lower) or re.search(pat, filename_lower)
            for pat in patterns
        ):
            category_name = cat_title
            break

    document_type = "utility_bill"
    if any(
        kw in text_lower or kw in filename_lower
        for kw in ["proinvoice", "invoice", "профактура", "фактура", "faktura"]
    ):
        document_type = "invoice"
    elif any(
        kw in text_lower or kw in filename_lower
        for kw in ["фискална", "receipt", "сметка за готовина"]
    ):
        document_type = "receipt"
    elif any(
        kw in text_lower or kw in filename_lower
        for kw in ["извод од сметка", "statement"]
    ):
        document_type = "statement"
    elif any(
        kw in text_lower or kw in filename_lower
        for kw in ["договор", "contract", "lease"]
    ):
        document_type = "lease_agreement"

    amount_cents, currency = parse_bill_amount_and_currency(text)

    due_date = ""
    due_match = re.search(
        r"(?:рок\s*на\s*плаќање|рок\s*до|due\s*date|pay\s*by|плати\s*до|ημερομηνία\s*λήξης|πληρωμή\s*έως)\s*[:#-]?\s*([0-3]?[0-9][./-][0-1]?[0-9][./-][2-9][0-9]{3})",
        text_lower,
    )
    if due_match:
        due_date = normalize_date(due_match.group(1)) or ""

    if not due_date:
        dates = extract_dates(text)
        if dates:
            due_date = dates[0]
        else:
            due_date = date.today().isoformat()

    bill_month = current_month_key()
    month_match = re.search(r"\b(20[0-9]{2})[./-](0[1-9]|1[0-2])\b", text)
    if month_match:
        bill_month = f"{month_match.group(1)}-{month_match.group(2)}"
    else:
        reverse_month_match = re.search(r"\b(0[1-9]|1[0-2])[./-](20[0-9]{2})\b", text)
        if reverse_month_match:
            bill_month = f"{reverse_month_match.group(2)}-{reverse_month_match.group(1)}"
        else:
            reverse_month_match = None
        if reverse_month_match:
            pass
        else:
            m_map = {
            "јан": "01",
            "фев": "02",
            "мар": "03",
            "апр": "04",
            "мај": "05",
            "јун": "06",
            "јул": "07",
            "авг": "08",
            "сеп": "09",
            "окт": "10",
            "ное": "11",
            "дек": "12",
            "jan": "01",
            "feb": "02",
            "mar": "03",
            "apr": "04",
            "may": "05",
            "jun": "06",
            "jul": "07",
            "aug": "08",
            "sep": "09",
            "oct": "10",
            "nov": "11",
            "dec": "12",
            "ιαν": "01",
            "φεβ": "02",
            "μαρ": "03",
            "απρ": "04",
            "μαΐ": "05",
            "ιουν": "06",
            "ιουλ": "07",
            "αυγ": "08",
            "σεπ": "09",
            "οκτ": "10",
            "νοε": "11",
            "δεκ": "12",
        }
            for kw, mm in m_map.items():
                if kw in text_lower:
                    yr_match = re.search(r"\b(20[0-9]{2})\b", text)
                    yr = yr_match.group(1) if yr_match else str(date.today().year)
                    bill_month = f"{yr}-{mm}"
                    break

    consumption_value, consumption_unit = parse_utility_consumption(text)
    return {
        "category_name": category_name,
        "document_type": document_type,
        "amount_cents": amount_cents,
        "amount": amount_cents / 100.0,
        "currency": currency,
        "due_date": due_date,
        "bill_month": bill_month,
        "consumption_value": consumption_value,
        "consumption_unit": consumption_unit,
        "summary": f"{category_name} - {bill_month}",
    }


def route_analyze_bill_upload(handler: BaseHTTPRequestHandler) -> None:
    form = parse_form_data(handler)
    if "file" not in form:
        error_response(handler, "No bill file uploaded.")
        return
    file_item = form["file"]
    if isinstance(file_item, list):
        file_item = file_item[0]
    if not getattr(file_item, "filename", None):
        error_response(handler, "No bill file uploaded.")
        return

    stored_path, original_name, mime_type, file_size = save_upload_file(file_item)
    ocr_text, ocr_mode = extract_file_ocr_text(stored_path, original_name)
    extracted = extract_bill_ocr_data(ocr_text, original_name)

    apartment_id = field_value(form, "apartment_id") or clean_text(
        form.getfirst("apartment_id", "")
    )
    conn = connect()
    if not apartment_id or apartment_id == "general":
        apt = conn.execute(
            "SELECT id FROM apartments WHERE workspace_id = ? ORDER BY created_at ASC LIMIT 1",
            (SYSTEM_WORKSPACE,),
        ).fetchone()
        if apt:
            apartment_id = apt["id"]
        else:
            general_apt_id = uuid.uuid4().hex
            conn.execute(
                "INSERT INTO apartments (id, workspace_id, name, address, notes, created_at, updated_at) VALUES (?, ?, ?, ?, ?, ?, ?)",
                (
                    general_apt_id,
                    SYSTEM_WORKSPACE,
                    "General / Home",
                    "General Household",
                    "Default apartment for general bills & invoices",
                    now_iso(),
                    now_iso(),
                ),
            )
            conn.commit()
            apartment_id = general_apt_id

    cat_row = conn.execute(
        "SELECT * FROM bill_categories WHERE workspace_id = ? AND LOWER(name) = LOWER(?)",
        (SYSTEM_WORKSPACE, extracted["category_name"]),
    ).fetchone()
    if not cat_row:
        cat_id = uuid.uuid4().hex
        conn.execute(
            "INSERT INTO bill_categories (id, workspace_id, name, color, created_at, updated_at) VALUES (?, ?, ?, ?, ?, ?)",
            (
                cat_id,
                SYSTEM_WORKSPACE,
                extracted["category_name"],
                "#1f4b99",
                now_iso(),
                now_iso(),
            ),
        )
        conn.commit()
        cat_row = conn.execute(
            "SELECT * FROM bill_categories WHERE id = ?", (cat_id,)
        ).fetchone()

    category_id = cat_row["id"]

    doc_id = uuid.uuid4().hex
    conn.execute(
        """
        INSERT INTO documents (
            id, workspace_id, title, category, document_type, issue_date,
            expiration_date, document_number, notes, extracted_json, original_name,
            stored_name, stored_path, mime_type, file_size, ocr_text, ocr_mode,
            created_at, updated_at
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        """,
        (
            doc_id,
            SYSTEM_WORKSPACE,
            f"{extracted['category_name']} ({extracted['bill_month']})",
            "bill",
            extracted.get("document_type", "utility_bill"),
            extracted["due_date"],
            "",
            "",
            f"Auto-created from uploaded bill file: {original_name}",
            json.dumps(extracted),
            original_name,
            Path(stored_path).name,
            stored_path,
            mime_type,
            file_size,
            ocr_text,
            ocr_mode,
            now_iso(),
            now_iso(),
        ),
    )

    bill_id = uuid.uuid4().hex
    conn.execute(
        """
        INSERT INTO bills (
            id, workspace_id, apartment_id, category_id, document_id, bill_month, due_date,
            amount_cents, currency, status, comment, consumption_value,
            consumption_unit, created_at, updated_at
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        """,
        (
            bill_id,
            SYSTEM_WORKSPACE,
            apartment_id,
            category_id,
            doc_id,
            extracted["bill_month"],
            extracted["due_date"],
            extracted["amount_cents"],
            extracted.get("currency", "EUR"),
            "open",
            f"Auto-extracted from {original_name}",
            extracted.get("consumption_value", 0),
            extracted.get("consumption_unit", ""),
            now_iso(),
            now_iso(),
        ),
    )
    conn.commit()

    bill_row = conn.execute(
        """
        SELECT b.*, a.name AS apartment_name, c.name AS category_name, c.color AS category_color, d.original_name AS doc_original_name
        FROM bills b
        JOIN apartments a ON a.id = b.apartment_id
        JOIN bill_categories c ON c.id = b.category_id
        LEFT JOIN documents d ON d.id = b.document_id
        WHERE b.id = ?
        """,
        (bill_id,),
    ).fetchone()
    conn.close()

    json_response(
        handler,
        {"ok": True, "data": serialize_bill(bill_row), "extracted": extracted},
        status=201,
    )


def serialize_asset(row: sqlite3.Row) -> dict:
    return {
        "id": row["id"],
        "workspace_id": row["workspace_id"],
        "name": row["name"],
        "category": row["category"],
        "serial_number": row["serial_number"],
        "purchase_date": row["purchase_date"],
        "warranty_expiry": row["warranty_expiry"],
        "purchase_price": (row["purchase_price_cents"] or 0) / 100.0,
        "currency": row["currency"] or "EUR",
        "location": row["location"],
        "apartment_id": row["apartment_id"],
        "notes": row["notes"],
        "created_at": row["created_at"],
        "updated_at": row["updated_at"],
    }


def add_asset(form: cgi.FieldStorage) -> dict:
    name = field_value(form, "name") or clean_text(form.getfirst("name", ""))
    if not name:
        raise ValueError("Asset name is required.")
    category = (
        field_value(form, "category")
        or clean_text(form.getfirst("category", "electronics"))
        or "electronics"
    )
    serial_number = field_value(form, "serial_number") or clean_text(
        form.getfirst("serial_number", "")
    )
    purchase_date = field_value(form, "purchase_date") or clean_text(
        form.getfirst("purchase_date", "")
    )
    warranty_expiry = field_value(form, "warranty_expiry") or clean_text(
        form.getfirst("warranty_expiry", "")
    )
    price_str = field_value(form, "purchase_price") or clean_text(
        form.getfirst("purchase_price", "0")
    )
    currency = (
        field_value(form, "currency")
        or clean_text(form.getfirst("currency", "EUR"))
        or "EUR"
    )
    location = field_value(form, "location") or clean_text(
        form.getfirst("location", "")
    )
    apartment_id = field_value(form, "apartment_id") or clean_text(
        form.getfirst("apartment_id", "")
    )
    notes = field_value(form, "notes") or clean_text(form.getfirst("notes", ""))

    try:
        price_cents = int(round(float(price_str.replace(",", ".")) * 100))
    except Exception:
        price_cents = 0

    asset_id = uuid.uuid4().hex
    conn = connect()
    conn.execute(
        """
        INSERT INTO home_assets (
            id, workspace_id, name, category, serial_number, purchase_date,
            warranty_expiry, purchase_price_cents, currency, location, apartment_id,
            notes, created_at, updated_at
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        """,
        (
            asset_id,
            SYSTEM_WORKSPACE,
            name,
            category,
            serial_number,
            purchase_date,
            warranty_expiry,
            price_cents,
            currency,
            location,
            apartment_id,
            notes,
            now_iso(),
            now_iso(),
        ),
    )
    conn.commit()
    row = conn.execute("SELECT * FROM home_assets WHERE id = ?", (asset_id,)).fetchone()
    conn.close()
    return serialize_asset(row)


def update_asset(asset_id: str, form: cgi.FieldStorage) -> dict:
    conn = connect()
    row = conn.execute("SELECT * FROM home_assets WHERE id = ?", (asset_id,)).fetchone()
    if row is None:
        conn.close()
        raise ValueError("Asset not found.")

    name = (
        field_value(form, "name")
        or clean_text(form.getfirst("name", row["name"]))
        or row["name"]
    )
    category = (
        field_value(form, "category")
        or clean_text(form.getfirst("category", row["category"]))
        or row["category"]
    )
    serial_number = field_value(form, "serial_number") or clean_text(
        form.getfirst("serial_number", row["serial_number"])
    )
    purchase_date = field_value(form, "purchase_date") or clean_text(
        form.getfirst("purchase_date", row["purchase_date"])
    )
    warranty_expiry = clean_text(
        form.getfirst("warranty_expiry", row["warranty_expiry"])
    )
    price_str = clean_text(
        form.getfirst("purchase_price", str(row["purchase_price_cents"] / 100.0))
    )
    currency = clean_text(form.getfirst("currency", row["currency"])) or "EUR"
    location = clean_text(form.getfirst("location", row["location"]))
    apartment_id = clean_text(form.getfirst("apartment_id", row["apartment_id"]))
    notes = clean_text(form.getfirst("notes", row["notes"]))

    try:
        price_cents = int(round(float(price_str.replace(",", ".")) * 100))
    except Exception:
        price_cents = row["purchase_price_cents"]

    conn.execute(
        """
        UPDATE home_assets
        SET name = ?, category = ?, serial_number = ?, purchase_date = ?,
            warranty_expiry = ?, purchase_price_cents = ?, currency = ?, location = ?,
            apartment_id = ?, notes = ?, updated_at = ?
        WHERE id = ?
        """,
        (
            name,
            category,
            serial_number,
            purchase_date,
            warranty_expiry,
            price_cents,
            currency,
            location,
            apartment_id,
            notes,
            now_iso(),
            asset_id,
        ),
    )
    conn.commit()
    updated = conn.execute(
        "SELECT * FROM home_assets WHERE id = ?", (asset_id,)
    ).fetchone()
    conn.close()
    return serialize_asset(updated)


def delete_asset(asset_id: str) -> None:
    conn = connect()
    conn.execute("DELETE FROM home_assets WHERE id = ?", (asset_id,))
    conn.commit()
    conn.close()


def serialize_investment(row: sqlite3.Row) -> dict:
    unit_price = (row["unit_price_cents"] or 0) / 100.0
    qty = row["quantity"] if row["quantity"] is not None else 1.0
    total_worth = unit_price * qty
    return {
        "id": row["id"],
        "workspace_id": row["workspace_id"],
        "name": row["name"],
        "asset_type": row["asset_type"],
        "symbol": row["symbol"] or "",
        "unit_price": unit_price,
        "quantity": qty,
        "total_worth": total_worth,
        "currency": row["currency"] or "EUR",
        "notes": row["notes"] or "",
        "created_at": row["created_at"],
        "updated_at": row["updated_at"],
    }


def add_investment(form: cgi.FieldStorage) -> dict:
    name = field_value(form, "name") or clean_text(form.getfirst("name", ""))
    if not name:
        raise ValueError("Asset name is required.")
    asset_type = (
        field_value(form, "asset_type")
        or clean_text(form.getfirst("asset_type", "stock"))
        or "stock"
    )
    symbol = field_value(form, "symbol") or clean_text(form.getfirst("symbol", ""))
    price_str = field_value(form, "unit_price") or clean_text(
        form.getfirst("unit_price", "0")
    )
    qty_str = field_value(form, "quantity") or clean_text(
        form.getfirst("quantity", "1")
    )
    currency = (
        field_value(form, "currency")
        or clean_text(form.getfirst("currency", "EUR"))
        or "EUR"
    )
    notes = field_value(form, "notes") or clean_text(form.getfirst("notes", ""))

    try:
        price_cents = int(round(float(price_str.replace(",", ".")) * 100))
    except Exception:
        price_cents = 0

    try:
        quantity = float(qty_str.replace(",", "."))
    except Exception:
        quantity = 1.0

    inv_id = uuid.uuid4().hex
    conn = connect()
    conn.execute(
        """
        INSERT INTO investments (
            id, workspace_id, name, asset_type, symbol, unit_price_cents,
            quantity, currency, notes, created_at, updated_at
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        """,
        (
            inv_id,
            SYSTEM_WORKSPACE,
            name,
            asset_type,
            symbol,
            price_cents,
            quantity,
            currency,
            notes,
            now_iso(),
            now_iso(),
        ),
    )
    conn.commit()
    row = conn.execute("SELECT * FROM investments WHERE id = ?", (inv_id,)).fetchone()
    conn.close()
    return serialize_investment(row)


def update_investment(inv_id: str, form: cgi.FieldStorage) -> dict:
    conn = connect()
    row = conn.execute("SELECT * FROM investments WHERE id = ?", (inv_id,)).fetchone()
    if row is None:
        conn.close()
        raise ValueError("Investment asset not found.")

    name = (
        field_value(form, "name")
        or clean_text(form.getfirst("name", row["name"]))
        or row["name"]
    )
    asset_type = (
        field_value(form, "asset_type")
        or clean_text(form.getfirst("asset_type", row["asset_type"]))
        or row["asset_type"]
    )
    symbol = field_value(form, "symbol") or clean_text(
        form.getfirst("symbol", row["symbol"])
    )
    price_str = field_value(form, "unit_price") or clean_text(
        form.getfirst("unit_price", str(row["unit_price_cents"] / 100.0))
    )
    qty_str = field_value(form, "quantity") or clean_text(
        form.getfirst("quantity", str(row["quantity"]))
    )
    currency = (
        field_value(form, "currency")
        or clean_text(form.getfirst("currency", row["currency"]))
        or "EUR"
    )
    notes = field_value(form, "notes") or clean_text(
        form.getfirst("notes", row["notes"])
    )

    try:
        price_cents = int(round(float(price_str.replace(",", ".")) * 100))
    except Exception:
        price_cents = row["unit_price_cents"]

    try:
        quantity = float(qty_str.replace(",", "."))
    except Exception:
        quantity = row["quantity"]

    conn.execute(
        """
        UPDATE investments
        SET name = ?, asset_type = ?, symbol = ?, unit_price_cents = ?,
            quantity = ?, currency = ?, notes = ?, updated_at = ?
        WHERE id = ?
        """,
        (
            name,
            asset_type,
            symbol,
            price_cents,
            quantity,
            currency,
            notes,
            now_iso(),
            inv_id,
        ),
    )
    conn.commit()
    updated = conn.execute(
        "SELECT * FROM investments WHERE id = ?", (inv_id,)
    ).fetchone()
    conn.close()
    return serialize_investment(updated)


def delete_investment(inv_id: str) -> None:
    conn = connect()
    conn.execute("DELETE FROM investments WHERE id = ?", (inv_id,))
    conn.commit()
    conn.close()


def log_audit_event(message_key: str, params: dict | None = None, event_type: str = "system") -> None:
    conn = connect()
    conn.execute(
        """
        INSERT INTO audit_events (
            id, workspace_id, event_type, message_key, message_params_json, created_at
        ) VALUES (?, ?, ?, ?, ?, ?)
        """,
        (
            uuid.uuid4().hex,
            SYSTEM_WORKSPACE,
            event_type,
            message_key,
            json.dumps(params or {}, ensure_ascii=False),
            now_iso(),
        ),
    )
    conn.commit()
    conn.close()


def normalized_document_text(text: str) -> str:
    normalized = normalize_for_matching(text)
    normalized = re.sub(r"\b\d{1,2}[./-]\d{1,2}[./-]\d{2,4}\b", " date ", normalized)
    normalized = re.sub(r"\b\d+(?:[.,]\d+)?\b", " number ", normalized)
    return re.sub(r"\s+", " ", normalized).strip()


def document_similarity(first_text: str, second_text: str) -> float:
    first = normalized_document_text(first_text)
    second = normalized_document_text(second_text)
    if not first or not second:
        return 0.0
    sequence = difflib.SequenceMatcher(None, first[:30000], second[:30000]).ratio()
    first_tokens = set(first.split())
    second_tokens = set(second.split())
    token_overlap = len(first_tokens & second_tokens) / max(1, len(first_tokens | second_tokens))
    return round(max(sequence, (sequence * 0.65) + (token_overlap * 0.35)), 4)


def build_document_summary(suggestion: dict) -> tuple[str, list[str]]:
    structured = suggestion.get("structured_fields") or {}
    document_type = clean_text(str(suggestion.get("suggested_document_type") or "document")).replace("_", " ")
    title = clean_text(str(suggestion.get("suggested_title") or document_type)).strip()
    facts: list[str] = []

    def valid_date(value: object) -> str:
        candidate = clean_text(str(value or ""))
        return candidate if re.fullmatch(r"\d{4}-\d{2}-\d{2}", candidate) else ""

    for key, label in (
        ("full_name", "Person"),
        ("birth_date", "Birth date"),
        ("issue_date", "Issue date"),
        ("expiration_date", "Expiration"),
        ("issuer", "Issuer"),
        ("document_number", "Document number"),
        ("amount", "Amount"),
    ):
        value = clean_text(str(structured.get(key) or ""))
        if key in {"birth_date", "issue_date", "expiration_date"}:
            value = valid_date(value)
        if value:
            facts.append(f"{label}: {value}")

    normalized_type = normalize_for_matching(document_type)
    if normalized_type in {"utility bill", "invoice"}:
        lead = f"{title} is a household {document_type}."
    elif normalized_type == "birth certificate":
        lead = f"{title} is a birth record; dates below are separated by meaning when the source supports them."
    elif normalized_type in {"passport", "identity card", "citizenship record"}:
        lead = f"{title} is an identity record; verify the person and validity dates before relying on it."
    else:
        lead = f"{title} is a {document_type} record analyzed from its OCR text and extracted fields."

    source_text = clean_text(str(suggestion.get("ocr_text") or suggestion.get("text_excerpt") or ""))
    source_lines = [
        re.sub(r"\s+", " ", line).strip(" -:;,.\t")
        for line in source_text.splitlines()
        if len(clean_text(line)) >= 18
    ]
    source_lines = [line for line in source_lines if sum(char.isalpha() for char in line) >= 8]
    source_excerpt = ""
    if source_lines:
        priority_terms = ("birth", "date", "issued", "expiry", "expiration", "изда", "род", "рок", "ποσ", "ημερο")
        source_excerpt = next(
            (line for line in source_lines if any(term in normalize_for_matching(line) for term in priority_terms)),
            source_lines[0],
        )[:180]
    summary = lead
    if facts:
        summary += " Key extracted facts: " + " · ".join(facts[:6]) + "."
    if source_excerpt:
        summary += f" Source context: “{source_excerpt}”."
    return summary[:600], facts[:8]


def build_critical_review(suggestion: dict) -> list[dict]:
    structured = suggestion.get("structured_fields") or {}
    details = {item.get("key"): item for item in suggestion.get("field_details") or [] if isinstance(item, dict)}
    document_type = suggestion.get("suggested_document_type") or structured.get("document_type") or "document"
    candidates = [clean_text(str(value)) for value in suggestion.get("date_candidates") or [] if clean_text(str(value))]
    reviews: list[dict] = []

    def confidence(key: str) -> float:
        return float((details.get(key) or {}).get("confidence", 0) or 0)

    def add_review(key: str, label: str, question: str, value: str = "", options: list[str] | None = None, input_type: str = "text") -> None:
        reviews.append({
            "key": key,
            "label": label,
            "question": question,
            "value": value,
            "options": options or [],
            "input_type": input_type,
            "confidence": round(confidence(key), 2),
        })

    full_name = clean_text(str(structured.get("full_name") or ""))
    if document_type in {"birth_certificate", "marriage_certificate", "death_certificate", "passport", "identity_card", "citizenship_record"} and (not full_name or confidence("full_name") < 0.78):
        add_review("full_name", "Person name", "Who is this document about?", full_name)

    if document_type == "birth_certificate" and candidates and (not structured.get("birth_date") or confidence("birth_date") < 0.78):
        add_review("birth_date", "Birth date", "Which date is the person’s birth date?", clean_text(str(structured.get("birth_date") or "")), candidates, "date")

    if document_type in {"birth_certificate", "marriage_certificate", "death_certificate", "legal_filing", "certificate"} and len(candidates) > 1 and (not structured.get("issue_date") or confidence("issue_date") < 0.78):
        add_review("issue_date", "Issue date", "Which date is the document issue or registration date?", clean_text(str(structured.get("issue_date") or "")), candidates, "date")

    if document_type in {"passport", "identity_card", "insurance_policy", "contract"} and candidates and (not structured.get("expiration_date") or confidence("expiration_date") < 0.78):
        add_review("expiration_date", "Expiration date", "Does this document have an expiration date, and which date is it?", clean_text(str(structured.get("expiration_date") or "")), candidates, "date")

    suggested_members = suggestion.get("suggested_member_ids") or []
    if suggested_members:
        add_review("member_ids", "Family link", "Confirm the suggested family member link before it affects the timeline.", ",".join(suggested_members), [])
    return reviews


def sync_document_duplicates(conn: sqlite3.Connection) -> None:
    """Backfill hashes and mark exact or near-identical records without deleting data."""
    rows = conn.execute(
        """
        SELECT *
        FROM documents
        WHERE workspace_id = ?
        ORDER BY datetime(created_at) ASC, id ASC
        """,
        (SYSTEM_WORKSPACE,),
    ).fetchall()
    seen_hashes: dict[str, str] = {}
    prior_text: list[sqlite3.Row] = []
    for row in rows:
        file_hash = row["sha256_hash"] or ""
        stored_path = Path(row["stored_path"] or "")
        if not file_hash and stored_path.is_file():
            try:
                file_hash = hashlib.sha256(stored_path.read_bytes()).hexdigest()
                conn.execute(
                    "UPDATE documents SET sha256_hash = ? WHERE id = ?",
                    (file_hash, row["id"]),
                )
            except OSError:
                file_hash = ""

        duplicate_id = ""
        duplicate_score = 0.0
        if file_hash and file_hash in seen_hashes:
            duplicate_id = seen_hashes[file_hash]
            duplicate_score = 1.0
        elif file_hash:
            seen_hashes[file_hash] = row["id"]

        ocr_text = clean_text(row["ocr_text"] or "")
        if not duplicate_id and len(ocr_text) >= 120:
            for candidate in prior_text:
                if semantic_duplicate_conflict(row, candidate):
                    continue
                score = document_similarity(ocr_text, candidate["ocr_text"])
                if score > duplicate_score:
                    duplicate_id = candidate["id"]
                    duplicate_score = score
            if duplicate_score < 0.92:
                duplicate_id = ""
                duplicate_score = 0.0

        conn.execute(
            """
            UPDATE documents
            SET duplicate_of_id = ?, duplicate_similarity = ?
            WHERE id = ?
            """,
            (duplicate_id, duplicate_score, row["id"]),
        )
        if len(ocr_text) >= 120:
            prior_text.append(row)
    conn.commit()


def _document_field(document: sqlite3.Row, key: str) -> str:
    try:
        extracted = json.loads(document["extracted_json"] or "{}")
    except (TypeError, ValueError):
        extracted = {}
    if not isinstance(extracted, dict):
        extracted = {}
    fallback = document[key] if key in document.keys() else ""
    direct = clean_text(str(extracted.get(key) or fallback or ""))
    if direct or key != "full_name":
        return direct

    first_name = clean_text(
        str(
            extracted.get("first_name")
            or extracted.get("given_name")
            or extracted.get("name")
            or ""
        )
    )
    last_name = clean_text(
        str(
            extracted.get("last_name")
            or extracted.get("surname")
            or extracted.get("family_name")
            or ""
        )
    )
    if first_name and last_name:
        return f"{first_name} {last_name}".strip()

    for candidate_key in ("person_name", "subject_name", "deceased_name", "holder_name"):
        candidate = clean_text(str(extracted.get(candidate_key) or ""))
        if len(candidate.split()) >= 2:
            return candidate

    generic_words = {
        "birth", "death", "marriage", "certificate", "record", "document",
        "извод", "родени", "умрени", "венчани", "пасош", "лична", "карта",
        "umreni", "rodeni", "vencani", "passport", "identity",
    }
    for source in (
        clean_text(str(document["title"] or "")),
        Path(clean_text(str(document["original_name"] or ""))).stem,
    ):
        for segment in re.split(r"\s+[–—-]\s+|[_]+", source):
            words = [
                word.strip(".,()[]")
                for word in segment.split()
                if word.strip(".,()[]")
            ]
            meaningful = [
                word
                for word in words
                if normalize_for_matching(word) not in generic_words
                and any(character.isalpha() for character in word)
            ]
            if 2 <= len(meaningful) <= 5:
                return " ".join(meaningful)
    return ""


def _document_identity_values(document: sqlite3.Row) -> tuple[set[str], set[str]]:
    try:
        extracted = json.loads(document["extracted_json"] or "{}")
    except (TypeError, ValueError):
        extracted = {}
    if not isinstance(extracted, dict):
        extracted = {}
    blob = "\n".join(str(value) for value in extracted.values())
    blob += "\n" + str(document["ocr_text"] or "")
    invoice_values = set()
    for key, value in extracted.items():
        normalized_key = normalize_for_matching(str(key))
        if any(token in normalized_key for token in ("faktura", "invoice", "bill number", "document number")):
            value_text = clean_text(str(value))
            if value_text:
                invoice_values.add(normalize_for_matching(value_text))
    invoice_values.update(
        normalize_for_matching(value)
        for value in re.findall(
            r"(?:фактура(?:\s*/\s*фолио)?|invoice|bill)\s*(?:бр\.?|број|number|no\.?)?\s*[:#-]?\s*([0-9][0-9\s-]{5,})",
            blob,
            flags=re.I | re.UNICODE,
        )
    )
    dates = set(extract_dates(str(document["issue_date"] or "")))
    if not dates:
        dates.update(extract_dates(blob)[:3])
    return invoice_values, dates


def _bill_location_signature(text: str) -> str:
    """Return a stable household location hint, ignoring OCR address boilerplate."""
    lines = [clean_text(line) for line in str(text or "").splitlines() if clean_text(line)]
    address_lines = [
        line for line in lines
        if re.search(r"(?:достава|имот|адреса|улица|\bул\b|\bul\b|место\s+на\s+потрошувачка|place\s+of\s+consumption)", line, flags=re.I | re.UNICODE)
    ]
    value = clean_text("\n".join(address_lines or lines))
    value = re.sub(r"(\d+)\s*/\s*\d+\s*[-/]\s*(\d+)", r"\1/\2", value)
    value = re.sub(r"\b(?:ул|улица|ul|br|бр|број|имот|достава|место|адреса|центар)\b", " ", value, flags=re.I | re.UNICODE)
    normalized = normalize_for_matching(value)
    tokens = [token for token in normalized.split() if len(token) >= 2]
    return " ".join(tokens)


def _bill_context(document: sqlite3.Row) -> tuple[str, str, str]:
    text = str(document["ocr_text"] or "")
    extracted = {}
    try:
        extracted = json.loads(document["extracted_json"] or "{}")
    except (TypeError, ValueError):
        pass
    if not isinstance(extracted, dict):
        extracted = {}
    location = "\n".join(
        str(extracted.get(key) or "")
        for key in ("address", "property", "delivery_address", "place_of_consumption")
    )
    location = _bill_location_signature(f"{location}\n{text}")
    try:
        parsed = extract_bill_ocr_data(text, document["original_name"] or document["title"] or "bill")
        month = str(parsed.get("bill_month") or "")
        amount = str(parsed.get("amount_cents") or "")
    except Exception:
        month, amount = "", ""
    return location, month, amount


def semantic_duplicate_conflict(first: sqlite3.Row, second: sqlite3.Row) -> bool:
    first_blob = f"{first['document_type']} {first['title']} {first['ocr_text']}".lower()
    second_blob = f"{second['document_type']} {second['title']} {second['ocr_text']}".lower()
    utility_markers = ("utility_bill", "utility bill", "evn", "telekom", "vodovod", "електр", "сметка")
    if any(marker in first_blob for marker in utility_markers) and any(marker in second_blob for marker in utility_markers):
        first_location, first_month, first_amount = _bill_context(first)
        second_location, second_month, second_amount = _bill_context(second)
        if first_location and second_location:
            first_tokens = set(first_location.split())
            second_tokens = set(second_location.split())
            location_overlap = len(first_tokens & second_tokens) / max(1, len(first_tokens | second_tokens))
            if location_overlap < 0.55:
                return True
            first_numbers = set(re.findall(r"\d+", first_location))
            second_numbers = set(re.findall(r"\d+", second_location))
            if first_numbers and second_numbers and first_numbers != second_numbers:
                return True
        if first_month and second_month and first_month != second_month:
            return True
        if first_amount and second_amount and first_amount != second_amount and first_month == second_month:
            return True
        first_invoices, first_dates = _document_identity_values(first)
        second_invoices, second_dates = _document_identity_values(second)
        if first_invoices and second_invoices and first_invoices.isdisjoint(second_invoices):
            return True
        if first_dates and second_dates and first_dates.isdisjoint(second_dates):
            return True
    return False


def build_data_quality_report() -> dict:
    conn = connect()
    documents = conn.execute(
        "SELECT * FROM documents WHERE workspace_id = ? ORDER BY datetime(updated_at) DESC",
        (SYSTEM_WORKSPACE,),
    ).fetchall()
    members = conn.execute(
        "SELECT id, full_name, aliases FROM family_members WHERE workspace_id = ? ORDER BY full_name COLLATE NOCASE",
        (SYSTEM_WORKSPACE,),
    ).fetchall()
    linked_rows = conn.execute(
        "SELECT document_id, member_id FROM member_documents"
    ).fetchall()
    conn.close()

    linked_by_document: dict[str, set[str]] = {}
    for row in linked_rows:
        linked_by_document.setdefault(row["document_id"], set()).add(row["member_id"])
    member_names = {row["id"]: row["full_name"] for row in members}
    items: list[dict] = []

    def add(kind: str, severity: str, document: sqlite3.Row, message: str, field: str = "") -> None:
        items.append({
            "id": f"{kind}:{document['id']}:{field}",
            "kind": kind,
            "severity": severity,
            "document_id": document["id"],
            "title": document["title"] or document["original_name"] or "Untitled document",
            "message": message,
            "field": field,
        })

    for document in documents:
        doc_type = document["document_type"] or "document"
        linked = linked_by_document.get(document["id"], set())
        if doc_type in {"birth_certificate", "marriage_certificate", "death_certificate", "passport", "identity_card", "citizenship_record"} and not _document_field(document, "full_name") and not linked:
            add("missing_name", "high", document, "Person name is missing.", "full_name")
        if doc_type in {"birth_certificate", "marriage_certificate", "death_certificate", "certificate", "legal_filing"} and not _document_field(document, "issue_date"):
            add("missing_date", "medium", document, "Issue or registration date needs confirmation.", "issue_date")
        if doc_type == "birth_certificate" and not _document_field(document, "birth_date"):
            add("missing_date", "high", document, "Birth date is missing.", "birth_date")
        if doc_type in {"passport", "identity_card", "insurance_policy", "contract"} and not _document_field(document, "expiration_date"):
            add("missing_date", "medium", document, "Expiration date is missing or needs confirmation.", "expiration_date")
        if not linked:
            add("missing_link", "medium", document, "No family member is linked to this document.", "member_ids")
        try:
            analysis = json.loads(document["analysis_json"] or "{}")
        except (TypeError, ValueError):
            analysis = {}
        suggested_ids = set(analysis.get("suggested_member_ids") or []) if isinstance(analysis, dict) else set()
        unresolved = suggested_ids - linked
        if unresolved:
            names = ", ".join(member_names.get(member_id, "Unknown member") for member_id in unresolved)
            add("suggested_link", "low", document, f"Suggested family link awaiting confirmation: {names}.", "member_ids")
        if document["duplicate_of_id"]:
            add("duplicate", "high", document, f"Semantic duplicate candidate ({float(document['duplicate_similarity'] or 0):.0%} match).", "duplicate_of_id")

    counts: dict[str, int] = {}
    for item in items:
        counts[item["kind"]] = counts.get(item["kind"], 0) + 1
    score = max(0, 100 - (counts.get("missing_name", 0) * 8) - (counts.get("missing_date", 0) * 5) - (counts.get("missing_link", 0) * 3) - (counts.get("duplicate", 0) * 6))
    return {
        "score": score,
        "document_count": len(documents),
        "counts": counts,
        "items": items[:200],
        "generated_at": now_iso(),
    }


def reprocess_document(document_id: str) -> dict:
    conn = connect()
    row = conn.execute(
        "SELECT * FROM documents WHERE id = ? AND workspace_id = ?",
        (document_id, SYSTEM_WORKSPACE),
    ).fetchone()
    conn.close()
    if row is None:
        return {"ok": False, "error": "Document not found."}
    file_path = resolve_stored_file(row["stored_path"], document_id)
    if file_path is None:
        return {"ok": False, "error": "Stored file missing."}
    suggestions, ocr_result = analyze_document_file(file_path, row["original_name"], file_path.read_bytes())
    persist_document_analysis(document_id, suggestions, clean_text(str(ocr_result.get("text", ""))), ocr_result)
    return {"ok": True, "document_id": document_id}


def _bill_apartment_id(conn: sqlite3.Connection, text: str, filename: str) -> str:
    apartments = conn.execute(
        "SELECT id, name, address FROM apartments WHERE workspace_id = ? ORDER BY created_at ASC",
        (SYSTEM_WORKSPACE,),
    ).fetchall()
    if not apartments:
        apartment_id = uuid.uuid4().hex
        conn.execute(
            "INSERT INTO apartments (id, workspace_id, name, address, notes, created_at, updated_at) VALUES (?, ?, ?, ?, ?, ?, ?)",
            (apartment_id, SYSTEM_WORKSPACE, "General / Home", "", "Auto-created for uploaded bills", now_iso(), now_iso()),
        )
        return apartment_id
    haystack = _bill_location_signature(f"{text}\n{filename}")
    best_id = apartments[0]["id"]
    best_score = 0
    for apartment in apartments:
        values = [apartment["name"] or "", apartment["address"] or ""]
        score = 0
        for value in values:
            normalized_value = _bill_location_signature(value)
            tokens = [token for token in normalized_value.split() if len(token) >= 2]
            score += sum(2 if token.isdigit() else 1 for token in set(tokens) if token in haystack)
            if normalized_value and normalized_value in haystack:
                score += 10
        if score > best_score:
            best_id, best_score = apartment["id"], score
    return best_id


def _bill_category_id(conn: sqlite3.Connection, category_name: str) -> str:
    row = conn.execute(
        "SELECT id FROM bill_categories WHERE workspace_id = ? AND LOWER(name) = LOWER(?) ORDER BY datetime(created_at) ASC LIMIT 1",
        (SYSTEM_WORKSPACE, category_name),
    ).fetchone()
    if row:
        return row["id"]
    category_id = uuid.uuid4().hex
    conn.execute(
        "INSERT INTO bill_categories (id, workspace_id, name, color, created_at, updated_at) VALUES (?, ?, ?, ?, ?, ?)",
        (category_id, SYSTEM_WORKSPACE, category_name, "#1f4b99", now_iso(), now_iso()),
    )
    return category_id


def normalize_bill_provider(value: str) -> str:
    normalized = clean_text(value).lower()
    known = {
        "evn": "EVN",
        "електродистрибуција": "EVN",
        "electricity": "EVN",
        "electric": "EVN",
        "електрична енергија": "EVN",
        "струја": "EVN",
        "esm": "ESM Snabduvanje",
        "есм": "ESM Snabduvanje",
        "telekom": "Telekom",
        "телеком": "Telekom",
        "telekabel": "Telekabel",
        "телекабел": "Telekabel",
        "vodovod": "Vodovod",
        "водовод": "Vodovod",
        "invoice": "Invoice",
        "фактура": "Invoice",
    }
    return known.get(normalized, "")


def record_ml_feedback(document_id: str, feedback_type: str, value: dict) -> None:
    conn = connect()
    conn.execute(
        "INSERT INTO ml_feedback (id, workspace_id, document_id, feedback_type, value_json, created_at) VALUES (?, ?, ?, ?, ?, ?)",
        (uuid.uuid4().hex, SYSTEM_WORKSPACE, document_id, feedback_type, json.dumps(value or {}, ensure_ascii=False), now_iso()),
    )
    conn.commit()
    conn.close()


def bill_learning_examples(limit: int = 12) -> list[dict]:
    conn = connect()
    rows = conn.execute(
        "SELECT feedback_type, value_json FROM ml_feedback WHERE workspace_id = ? ORDER BY datetime(created_at) DESC LIMIT ?",
        (SYSTEM_WORKSPACE, limit),
    ).fetchall()
    conn.close()
    examples = []
    for row in rows:
        try:
            value = json.loads(row["value_json"] or "{}")
        except (TypeError, ValueError):
            value = {}
        examples.append({"feedback": row["feedback_type"], **(value if isinstance(value, dict) else {})})
    return examples


def deterministic_bill_decision(document: sqlite3.Row, text: str) -> tuple[bool, float, str]:
    try:
        extracted = json.loads(document["extracted_json"] or "{}")
    except (TypeError, ValueError):
        extracted = {}
    if not isinstance(extracted, dict):
        extracted = {}
    doc_type = str(document["document_type"] or "").lower()
    extracted_type = clean_text(str(extracted.get("document_type") or "")).lower()
    blob = f"{document['title']}\n{document['original_name']}\n{text}".lower()
    explicit_bill_type = doc_type in {"utility_bill", "invoice", "receipt", "statement"}
    non_bill_types = {"contract", "lease_agreement", "legal_filing", "birth_certificate", "marriage_certificate", "death_certificate", "passport", "identity_card", "certificate"}
    explicit_non_bill_type = doc_type in non_bill_types or extracted_type in non_bill_types
    provider = bool(
        re.search(
            r"\b(?:evn|telekom|vodovod|telekabel|esm|електродистрибуција|електродистрибутивн[а-я]*|електричн[а-я]*\s+енерги[а-я]*|струја|electricity|electric\s+(?:energy|power)|kwh|кwh|квч|телеком|водовод)\b",
            blob,
            flags=re.I | re.UNICODE,
        )
    )
    invoice_label = bool(re.search(r"(?:фактура|invoice|proforma|сметка\s+за|utility\s+bill|λογαριασμ)", blob, flags=re.I | re.UNICODE))
    due_label = bool(re.search(r"(?:рок\s+на\s+плаќање|due\s+date|pay\s+by|плати\s+до|ημερομηνία\s+λήξης)", blob, flags=re.I | re.UNICODE))
    amount = bool(extract_bill_ocr_data(text, document["original_name"] or "").get("amount_cents")) if text else False
    contract_language = bool(re.search(r"(?:договор|contract|agreement|lease|наем|судски|court|страни\s+се\s+согласија)", blob, flags=re.I | re.UNICODE))
    strong_lease_language = bool(
        re.search(
            r"(?:договор\s+за\s+закуп|lease\s+agreement|закуподавач|закупецот|landlord|tenant)",
            blob,
            flags=re.I | re.UNICODE,
        )
    )
    signal_count = sum((provider, invoice_label, due_label, amount))
    if strong_lease_language:
        return False, 0.995, "Lease language overrides incidental mentions of utilities or payment."
    if explicit_non_bill_type and not explicit_bill_type:
        if signal_count < 3 or contract_language:
            return False, 0.98, "Document type or language indicates a contract/certificate, not a bill."
    if extracted_type in non_bill_types and contract_language:
        return False, 0.99, "Extracted document context indicates a contract/certificate, not a bill."
    if explicit_bill_type:
        return True, 0.98, "Document type is a bill or invoice type."
    if provider and amount and (invoice_label or due_label):
        return True, 0.95, "Provider, amount, and bill context detected."
    if invoice_label and amount and due_label:
        return True, 0.93, "Invoice label, amount, and due date detected."
    if signal_count >= 3 and amount:
        return True, 0.88, "Multiple bill signals detected."
    return False, 0.35, "Insufficient bill evidence."


def classify_bill_with_ml(document: sqlite3.Row, text: str) -> dict:
    deterministic, confidence, reason = deterministic_bill_decision(document, text)
    result = {"is_bill": deterministic, "confidence": confidence, "reason": reason, "source": "rules"}
    if deterministic or document["document_type"] in {"contract", "lease_agreement", "legal_filing"}:
        return result
    bill_hint = bool(re.search(r"(?:evn|telekom|vodovod|telekabel|esm|електродистрибуција|телеком|водовод|фактура|invoice|proforma|сметка\s+за|utility\s+bill|due\s+date|рок\s+на\s+плаќање|pay\s+by|плаќање|amount|износ|вкупно|total|λογαριασμ)", text, flags=re.I | re.UNICODE))
    if not bill_hint:
        return result
    settings = local_ml_settings()
    if settings["provider"] in {"disabled", "off", "none"} or not text.strip():
        return result
    try:
        if not local_ml_status().get("available"):
            return result
    except Exception:
        return result
    prompt = (
        "You classify household documents locally. Return only JSON.\n"
        "Decide whether this is a payable household bill/invoice/receipt. A contract, certificate, legal filing, or generic document mentioning payment is NOT a bill.\n"
        "Return keys: is_bill (boolean), confidence (0..1), provider, bill_type, reason. Do not invent values.\n"
        f"Confirmed examples from this household: {json.dumps(bill_learning_examples(), ensure_ascii=False)}\n"
        f"Document type: {document['document_type']}\nFilename: {document['original_name']}\nOCR:\n{text[:12000]}"
    )
    try:
        model = run_local_ml_json(prompt)
    except Exception:
        return result
    if not isinstance(model, dict):
        return result
    model_confidence = float(model.get("confidence") or 0)
    model_is_bill = model.get("is_bill") is True
    if model_is_bill and model_confidence >= 0.85:
        result = {
            "is_bill": True,
            "confidence": min(0.99, model_confidence),
            "reason": clean_text(str(model.get("reason") or "Local ML classified this as a bill.")),
            "provider": clean_text(str(model.get("provider") or "")),
            "bill_type": clean_text(str(model.get("bill_type") or "")),
            "source": "ollama",
        }
    elif model.get("is_bill") is False and model_confidence >= 0.75:
        result = {"is_bill": False, "confidence": model_confidence, "reason": clean_text(str(model.get("reason") or "Local ML classified this as not a bill.")), "source": "ollama"}
    return result


def sync_bill_from_document(document_id: str, text: str = "", suggested_type: str = "") -> dict | None:
    conn = connect()
    document = conn.execute(
        "SELECT * FROM documents WHERE id = ? AND workspace_id = ?",
        (document_id, SYSTEM_WORKSPACE),
    ).fetchone()
    if document is None:
        conn.close()
        return None
    ocr_text = clean_text(text or document["ocr_text"] or "")
    if suggested_type in {"utility_bill", "invoice", "receipt", "statement"}:
        decision = {"is_bill": True, "confidence": 1.0, "reason": "User confirmed bill classification.", "source": "user"}
    else:
        decision = classify_bill_with_ml(document, ocr_text)
    existing = conn.execute(
        "SELECT id FROM bills WHERE workspace_id = ? AND document_id = ? LIMIT 1",
        (SYSTEM_WORKSPACE, document_id),
    ).fetchone()
    if not decision["is_bill"]:
        if existing:
            conn.execute("DELETE FROM bills WHERE id = ?", (existing["id"],))
            conn.commit()
        conn.close()
        return None
    extracted = extract_bill_ocr_data(ocr_text, document["original_name"] or document["title"] or "bill")
    if not extracted.get("amount_cents"):
        conn.close()
        return None
    learned_provider = normalize_bill_provider(str(decision.get("provider") or ""))
    if decision.get("source") == "ollama" and learned_provider:
        extracted["category_name"] = learned_provider
    category_id = _bill_category_id(conn, extracted["category_name"])
    apartment_id = _bill_apartment_id(conn, ocr_text, document["original_name"])
    values = (
        apartment_id,
        category_id,
        extracted["bill_month"],
        extracted["due_date"],
        extracted["amount_cents"],
        extracted.get("currency", "EUR"),
        extracted.get("consumption_value", 0),
        extracted.get("consumption_unit", ""),
        f"Auto-categorized from {document['original_name']}",
        now_iso(),
    )
    if existing:
        conn.execute(
            "UPDATE bills SET apartment_id = ?, category_id = ?, bill_month = ?, due_date = ?, amount_cents = ?, currency = ?, consumption_value = ?, consumption_unit = ?, comment = ?, updated_at = ? WHERE id = ?",
            (*values, existing["id"]),
        )
        bill_id = existing["id"]
    else:
        bill_id = uuid.uuid4().hex
        conn.execute(
            "INSERT INTO bills (id, workspace_id, apartment_id, category_id, document_id, bill_month, due_date, amount_cents, currency, status, comment, consumption_value, consumption_unit, created_at, updated_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (bill_id, SYSTEM_WORKSPACE, apartment_id, category_id, document_id, extracted["bill_month"], extracted["due_date"], extracted["amount_cents"], extracted.get("currency", "EUR"), "open", values[8], extracted.get("consumption_value", 0), extracted.get("consumption_unit", ""), now_iso(), now_iso()),
        )
    conn.commit()
    conn.close()
    return {"id": bill_id, **extracted}


def sync_bill_documents() -> int:
    conn = connect()
    rows = conn.execute(
        "SELECT * FROM documents WHERE workspace_id = ? AND ocr_text != ''",
        (SYSTEM_WORKSPACE,),
    ).fetchall()
    conn.close()
    count = 0
    for row in rows:
        if sync_bill_from_document(row["id"], row["ocr_text"]):
            count += 1
    return count


def reprocess_status() -> dict:
    return get_app_setting("reprocess_status", {"status": "idle", "processed": 0, "total": 0})


def _reprocess_documents_worker(reason: str) -> None:
    try:
        conn = connect()
        ids = [row["id"] for row in conn.execute("SELECT id FROM documents WHERE workspace_id = ? ORDER BY datetime(updated_at) ASC", (SYSTEM_WORKSPACE,)).fetchall()]
        conn.close()
        set_app_setting("reprocess_status", {"status": "running", "reason": reason, "processed": 0, "total": len(ids), "started_at": now_iso()})
        for index, document_id in enumerate(ids, start=1):
            result = reprocess_document(document_id)
            set_app_setting("reprocess_status", {"status": "running", "reason": reason, "processed": index, "total": len(ids), "last_document_id": document_id, "last_error": result.get("error", "")})
        set_app_setting("reprocess_status", {"status": "complete", "reason": reason, "processed": len(ids), "total": len(ids), "finished_at": now_iso()})
    except Exception as exc:
        set_app_setting("reprocess_status", {"status": "failed", "reason": reason, "error": str(exc), "finished_at": now_iso()})


def schedule_document_reprocessing(reason: str = "settings changed") -> dict:
    global _reprocess_thread
    with _reprocess_lock:
        if _reprocess_thread and _reprocess_thread.is_alive():
            return reprocess_status()
        _reprocess_thread = threading.Thread(target=_reprocess_documents_worker, args=(reason,), name="archiveos-reprocess", daemon=True)
        _reprocess_thread.start()
    return {"status": "scheduled", "reason": reason}


def _process_staged_document(document_id: str) -> None:
    conn = connect()
    row = conn.execute("SELECT * FROM documents WHERE id = ?", (document_id,)).fetchone()
    if row is None:
        conn.close()
        return
    conn.execute(
        "UPDATE documents SET ingestion_status = ?, updated_at = ? WHERE id = ?",
        ("ocr_processing", now_iso(), document_id),
    )
    conn.commit()
    stored_path = Path(row["stored_path"])
    original_name = row["original_name"]
    conn.close()
    try:
        raw_bytes = stored_path.read_bytes()
        suggestions, ocr_result = analyze_document_file(
            stored_path, original_name, raw_bytes
        )
        ocr_text = clean_text(ocr_result.get("text", ""))
        current_title = row["title"] or ""
        if title_is_filename_placeholder(current_title, original_name):
            resolved_title = (
                suggestions.get("suggested_title")
                or Path(original_name).stem.replace("_", " ").title()
            )
        else:
            resolved_title = current_title
        duplicate_context = dict(row)
        duplicate_context.update({
            "title": resolved_title,
            "document_type": suggestions.get("suggested_document_type", "document"),
            "ocr_text": ocr_text,
            "extracted_json": json.dumps(suggestions.get("structured_fields", {}), ensure_ascii=False),
        })
        conn = connect()
        candidates = conn.execute(
            """
            SELECT * FROM documents
            WHERE id != ? AND workspace_id = ? AND ocr_text != ''
            ORDER BY datetime(updated_at) DESC LIMIT 100
            """,
            (document_id, SYSTEM_WORKSPACE),
        ).fetchall()
        duplicate_id = ""
        duplicate_score = 0.0
        for candidate in candidates:
            if semantic_duplicate_conflict(duplicate_context, candidate):
                continue
            score = document_similarity(ocr_text, candidate["ocr_text"])
            if score > duplicate_score:
                duplicate_id = candidate["id"]
                duplicate_score = score
        if duplicate_score < 0.82:
            duplicate_id = ""
            duplicate_score = 0.0
        fallback_summary, fallback_facts = build_document_summary(suggestions)
        analysis_payload = {
            "field_details": suggestions.get("field_details") or [],
            "critical_review": suggestions.get("critical_review") or [],
            "suggested_member_ids": suggestions.get("suggested_member_ids") or [],
            "ml_status": suggestions.get("ml_status", "disabled"),
            "ml_provider": suggestions.get("ml_provider", ""),
            "ocr_source": ocr_result.get("source", ""),
        }
        conn.execute(
            """
            UPDATE documents
            SET title = ?, category = ?, document_type = ?, issue_date = ?,
                expiration_date = ?, document_number = ?, extracted_json = ?, analysis_json = ?,
                summary_text = ?, important_facts_json = ?, last_reprocessed_at = ?,
                ocr_text = ?, ocr_mode = ?, duplicate_of_id = ?,
                duplicate_similarity = ?, ingestion_status = 'ready',
                ocr_error = '', updated_at = ?
            WHERE id = ?
            """,
            (
                resolved_title,
                suggestions.get("suggested_category", "general"),
                suggestions.get("suggested_document_type", "document"),
                suggestions.get("suggested_issue_date", ""),
                suggestions.get("suggested_expiration_date", ""),
                suggestions.get("suggested_document_number", ""),
                json.dumps(
                    suggestions.get("structured_fields", {}), ensure_ascii=False
                ),
                json.dumps(analysis_payload, ensure_ascii=False),
                suggestions.get("summary") or fallback_summary,
                json.dumps(suggestions.get("important_facts") or fallback_facts, ensure_ascii=False),
                now_iso(),
                ocr_text,
                ocr_result.get("source", "none"),
                duplicate_id,
                duplicate_score,
                now_iso(),
                document_id,
            ),
        )
        conn.execute(
            "DELETE FROM document_ocr_pages WHERE document_id = ?", (document_id,)
        )
        for page in ocr_result.get("pages", []):
            page_text = clean_text(str(page.get("text", "")))
            if page_text:
                conn.execute(
                    """
                    INSERT INTO document_ocr_pages (
                        id, document_id, page_number, text, source, created_at
                    ) VALUES (?, ?, ?, ?, ?, ?)
                    """,
                    (
                        uuid.uuid4().hex,
                        document_id,
                        int(page.get("page", 1) or 1),
                        page_text,
                        clean_text(str(page.get("source", ocr_result.get("source", "")))),
                        now_iso(),
                    ),
                )
        conn.commit()
        conn.close()
        try:
            sync_bill_from_document(
                document_id,
                ocr_text,
                suggestions.get("suggested_document_type", ""),
            )
        except Exception:
            pass
        log_audit_event(
            "audit_document_ingested",
            {
                "title": resolved_title,
                "document_id": document_id,
            },
            "document",
        )
    except Exception as exc:
        conn = connect()
        conn.execute(
            """
            UPDATE documents
            SET ingestion_status = 'failed', ocr_error = ?, updated_at = ?
            WHERE id = ?
            """,
            (str(exc), now_iso(), document_id),
        )
        conn.commit()
        conn.close()


def stage_batch_document(form: cgi.FieldStorage) -> dict:
    file_field = get_form_item(form, "file")
    if file_field is None or not getattr(file_field, "filename", None):
        raise ValueError("Choose a PDF or image to upload.")
    original_name, raw_bytes, mime_type = read_uploaded_file(file_field)
    if len(raw_bytes) > 50 * 1024 * 1024:
        raise ValueError("Files must be 50MB or smaller.")
    extension = Path(original_name).suffix.lower()
    if extension not in {
        ".pdf",
        ".png",
        ".jpg",
        ".jpeg",
        ".heic",
        ".tif",
        ".tiff",
        ".webp",
    }:
        raise ValueError("Unsupported file type.")
    file_hash = hashlib.sha256(raw_bytes).hexdigest()
    conn = connect()
    conn.execute("BEGIN IMMEDIATE")
    duplicate = conn.execute(
        """
        SELECT * FROM documents
        WHERE workspace_id = ? AND sha256_hash = ?
        ORDER BY datetime(created_at) DESC LIMIT 1
        """,
        (SYSTEM_WORKSPACE, file_hash),
    ).fetchone()
    if duplicate is not None:
        member_ids = document_member_ids(conn, duplicate["id"])
        payload = serialize_document(duplicate, member_ids)
        conn.rollback()
        conn.close()
        return {"duplicate": True, "document": payload}

    same_name = conn.execute(
        """
        SELECT 1 FROM documents
        WHERE workspace_id = ? AND LOWER(original_name) = LOWER(?)
        LIMIT 1
        """,
        (SYSTEM_WORKSPACE, original_name),
    ).fetchone() is not None

    document_id = uuid.uuid4().hex
    stored_name = f"{document_id}_{safe_name(original_name)}"
    stored_path = UPLOAD_DIR / stored_name
    stored_path.write_bytes(raw_bytes)
    packet_candidate = pdf_packet_candidate(stored_path) if extension == ".pdf" else {"needs_review": False, "page_count": 0, "message": ""}
    timestamp = now_iso()
    conn.execute(
        """
        INSERT INTO documents (
            id, workspace_id, title, category, document_type, issue_date,
            expiration_date, document_number, notes, extracted_json,
            original_name, stored_name, stored_path, mime_type, file_size,
            ocr_text, ocr_mode, sha256_hash, ingestion_status, created_at, updated_at
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        """,
        (
            document_id,
            SYSTEM_WORKSPACE,
            Path(original_name).stem.replace("_", " ").title(),
            "general",
            "document",
            "",
            "",
            "",
            "",
            "{}",
            original_name,
            stored_name,
            str(stored_path),
            mime_type,
            len(raw_bytes),
            "",
            "queued",
            file_hash,
            "uploaded",
            timestamp,
            timestamp,
        ),
    )
    conn.commit()
    row = conn.execute("SELECT * FROM documents WHERE id = ?", (document_id,)).fetchone()
    conn.close()
    threading.Thread(
        target=_process_staged_document,
        args=(document_id,),
        name=f"archiveos-ocr-{document_id[:8]}",
        daemon=True,
    ).start()
    return {
        "duplicate": False,
        "same_name": same_name,
        "packet_candidate": packet_candidate,
        "document": serialize_document(row, []),
    }


def route_stage_batch_upload(handler: BaseHTTPRequestHandler) -> None:
    try:
        payload = stage_batch_document(parse_form_data(handler))
        json_response(handler, {"ok": True, "data": payload}, status=201)
    except Exception as exc:
        error_response(handler, str(exc))


def semantic_document_search(query: str, limit: int = 12) -> list[dict]:
    query_normalized = normalized_document_text(query)
    query_tokens = set(query_normalized.split())
    if not query_tokens:
        return []
    conn = connect()
    rows = conn.execute(
        """
        SELECT * FROM documents
        WHERE workspace_id = ? AND ingestion_status != 'failed'
        ORDER BY datetime(updated_at) DESC
        """,
        (SYSTEM_WORKSPACE,),
    ).fetchall()
    scored: list[tuple[float, sqlite3.Row]] = []
    for row in rows:
        haystack = normalized_document_text(
            f"{row['title']} {row['category']} {row['document_type']} {row['ocr_text']}"
        )
        tokens = set(haystack.split())
        overlap = len(query_tokens & tokens) / max(1, len(query_tokens))
        sequence = difflib.SequenceMatcher(None, query_normalized, haystack[:4000]).ratio()
        score = overlap * 0.8 + sequence * 0.2
        if score >= 0.12:
            scored.append((score, row))
    scored.sort(key=lambda item: item[0], reverse=True)
    results = []
    for score, row in scored[: max(1, min(limit, 30))]:
        member_ids = document_member_ids(conn, row["id"])
        serialized = serialize_document(row, member_ids)
        excerpt = clean_text(row["ocr_text"])[:260]
        serialized.update({"search_score": round(score, 4), "snippet": excerpt})
        results.append(serialized)
    conn.close()
    return results


def send_binary_download(
    handler: BaseHTTPRequestHandler,
    payload: bytes,
    filename: str,
    content_type: str,
) -> None:
    handler.send_response(HTTPStatus.OK)
    handler.send_header("Content-Type", content_type)
    handler.send_header(
        "Content-Disposition", f'attachment; filename="{safe_name(filename)}"'
    )
    send_file_origin_headers(handler)
    handler.send_header("Cache-Control", "no-store")
    handler.send_header("Content-Length", str(len(payload)))
    handler.end_headers()
    if handler.command != "HEAD":
        write_response_body(handler, payload)


def create_database_snapshot() -> Path:
    BACKUP_DIR.mkdir(exist_ok=True)
    snapshot = BACKUP_DIR / f"archiveos-{datetime.now().strftime('%Y%m%d-%H%M%S')}.sqlite3"
    source = connect()
    destination = sqlite3.connect(snapshot)
    try:
        source.backup(destination)
    finally:
        destination.close()
        source.close()
    return snapshot


def route_backup_database(handler: BaseHTTPRequestHandler) -> None:
    snapshot = create_database_snapshot()
    log_audit_event(
        "audit_database_backup",
        {"filename": snapshot.name, "size": snapshot.stat().st_size},
        "backup",
    )
    send_binary_download(
        handler,
        snapshot.read_bytes(),
        snapshot.name,
        "application/vnd.sqlite3",
    )


def _emergency_payload(recipient_id: str, scope: list[str]) -> dict:
    payload = bootstrap_payload()
    recipient = next(
        (
            member
            for member in payload["family_members"]
            if member["id"] == recipient_id
        ),
        None,
    )
    if recipient is None:
        raise ValueError("Choose a valid recipient.")
    authorized_document_ids = set(recipient.get("document_ids", []))
    result = {
        "created_at": now_iso(),
        "recipient": recipient,
        "scope": scope,
    }
    if "documents" in scope:
        result["documents"] = [
            document
            for document in payload["documents"]
            if document["id"] in authorized_document_ids
        ]
    if "family" in scope:
        result["family_members"] = [recipient]
    if "assets" in scope:
        result["home_assets"] = payload["home_assets"]
    if "bills" in scope:
        result["bills"] = payload["bills"]
    return result


def create_emergency_handover(form: cgi.FieldStorage) -> dict:
    recipient_id = field_value(form, "recipient_id")
    password = field_value(form, "password")
    scope = field_values(form, "scope")
    expires_hours = int(field_value(form, "expires_hours", "24") or 24)
    if len(password) < 8:
        raise ValueError("Use an encryption password with at least 8 characters.")
    if not scope:
        raise ValueError("Select at least one record group.")
    package_id = uuid.uuid4().hex
    token = secrets.token_urlsafe(24)
    zip_path = HANDOVER_DIR / f"handover-{package_id}.zip"
    encrypted_path = HANDOVER_DIR / f"handover-{package_id}.zip.aes"
    payload = _emergency_payload(recipient_id, scope)
    with zipfile.ZipFile(zip_path, "w", compression=zipfile.ZIP_DEFLATED) as archive:
        archive.writestr(
            "manifest.json", json.dumps(payload, ensure_ascii=False, indent=2)
        )
        for document in payload.get("documents", []):
            source = resolve_stored_file(document.get("stored_path", ""), document["id"])
            if source and source.exists():
                archive.write(source, f"documents/{safe_name(document['original_name'])}")
    try:
        completed = subprocess.run(
            [
                "openssl",
                "enc",
                "-aes-256-cbc",
                "-salt",
                "-pbkdf2",
                "-iter",
                "200000",
                "-in",
                str(zip_path),
                "-out",
                str(encrypted_path),
                "-pass",
                "stdin",
            ],
            input=password.encode("utf-8"),
            capture_output=True,
            check=False,
        )
        if completed.returncode != 0:
            raise ValueError("AES-256 encryption failed.")
    finally:
        zip_path.unlink(missing_ok=True)
    expires_at = (
        datetime.utcnow() + timedelta(hours=max(1, min(expires_hours, 24 * 30)))
    ).replace(microsecond=0).isoformat() + "Z"
    conn = connect()
    conn.execute(
        """
        INSERT INTO handover_packages (
            id, workspace_id, recipient_id, scope_json, encrypted_path,
            access_token, expires_at, created_at
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
        """,
        (
            package_id,
            SYSTEM_WORKSPACE,
            recipient_id,
            json.dumps(scope),
            str(encrypted_path),
            token,
            expires_at,
            now_iso(),
        ),
    )
    conn.commit()
    conn.close()
    log_audit_event(
        "audit_handover_created",
        {"recipient_id": recipient_id, "package_id": package_id},
        "security",
    )
    return {
        "id": package_id,
        "recipient_id": recipient_id,
        "scope": scope,
        "expires_at": expires_at,
        "download_url": f"/api/emergency/download/{token}",
        "encryption": "AES-256-CBC/PBKDF2",
    }


def list_handover_packages() -> list[dict]:
    rows = fetch_all(
        """
        SELECT hp.*, fm.full_name AS recipient_name
        FROM handover_packages hp
        JOIN family_members fm ON fm.id = hp.recipient_id
        WHERE hp.workspace_id = ?
        ORDER BY datetime(hp.created_at) DESC
        """,
        (SYSTEM_WORKSPACE,),
    )
    results = []
    for row in rows:
        item = dict(row)
        item.pop("encrypted_path", None)
        item.pop("access_token", None)
        try:
            item["scope"] = json.loads(item.pop("scope_json", "[]"))
        except Exception:
            item["scope"] = []
        results.append(item)
    return results


def route_download_handover(handler: BaseHTTPRequestHandler, token: str) -> None:
    row = fetch_one(
        "SELECT * FROM handover_packages WHERE access_token = ?", (token,)
    )
    if row is None or row["revoked_at"]:
        error_response(handler, "Handover access is unavailable.", status=404)
        return
    expires = datetime.fromisoformat(row["expires_at"].replace("Z", "+00:00"))
    now = datetime.now(expires.tzinfo)
    if expires <= now:
        error_response(handler, "Handover access has expired.", status=410)
        return
    path = Path(row["encrypted_path"])
    if not path.exists():
        error_response(handler, "Handover package is missing.", status=404)
        return
    conn = connect()
    conn.execute(
        "UPDATE handover_packages SET last_access_at = ? WHERE id = ?",
        (now_iso(), row["id"]),
    )
    conn.commit()
    conn.close()
    log_audit_event(
        "audit_handover_accessed", {"package_id": row["id"]}, "security"
    )
    send_binary_download(
        handler,
        path.read_bytes(),
        f"archiveos-handover-{row['id'][:8]}.zip.aes",
        "application/octet-stream",
    )


def route_revoke_handover(handler: BaseHTTPRequestHandler, package_id: str) -> None:
    conn = connect()
    row = conn.execute(
        "SELECT * FROM handover_packages WHERE id = ?", (package_id,)
    ).fetchone()
    if row is None:
        conn.close()
        error_response(handler, "Handover package not found.", status=404)
        return
    conn.execute(
        "UPDATE handover_packages SET revoked_at = ? WHERE id = ?",
        (now_iso(), package_id),
    )
    conn.commit()
    conn.close()
    log_audit_event(
        "audit_handover_revoked", {"package_id": package_id}, "security"
    )
    json_response(handler, {"ok": True, "data": {"id": package_id, "revoked": True}})


def route_export_dossier(handler: BaseHTTPRequestHandler) -> None:
    payload = bootstrap_payload()
    payload["export_timestamp"] = now_iso()
    json_response(handler, {"ok": True, "data": payload})


def _route_list_legacy(handler: BaseHTTPRequestHandler) -> None:
    path = urllib.parse.urlparse(handler.path).path
    if path == "/api/bootstrap":
        json_response(handler, {"ok": True, "data": bootstrap_payload()})
        return
        if path == "/api/documents":
            conn = connect()
            rows = conn.execute(
                "SELECT * FROM documents WHERE workspace_id = ? ORDER BY datetime(created_at) DESC",
                (SYSTEM_WORKSPACE,),
            ).fetchall()
            links = conn.execute(
                """
            SELECT md.document_id, md.member_id
            FROM member_documents md
            JOIN documents d ON d.id = md.document_id
            WHERE d.workspace_id = ?
            """,
                (SYSTEM_WORKSPACE,),
            ).fetchall()
            conn.close()
            document_members: dict[str, list[str]] = {}
            for link in links:
                document_members.setdefault(link["document_id"], []).append(
                    link["member_id"]
                )
                json_response(
                    handler,
                    {
                        "ok": True,
                        "data": [
                            serialize_document(row, document_members.get(row["id"], []))
                            for row in rows
                        ],
                    },
                )
                return
                if path == "/api/family-members":
                    conn = connect()
                    rows = conn.execute(
                        "SELECT * FROM family_members WHERE workspace_id = ? ORDER BY datetime(created_at) DESC",
                        (SYSTEM_WORKSPACE,),
                    ).fetchall()
                    links = conn.execute(
                        "SELECT member_id, document_id FROM member_documents"
                    ).fetchall()
                    conn.close()
                    mapping: dict[str, list[str]] = {}
                    for link in links:
                        mapping.setdefault(link["member_id"], []).append(
                            link["document_id"]
                        )
                        json_response(
                            handler,
                            {
                                "ok": True,
                                "data": [
                                    serialize_family_member(
                                        row, mapping.get(row["id"], [])
                                    )
                                    for row in rows
                                ],
                            },
                        )
                        return
                        if path == "/api/apartments":
                            rows = fetch_all(
                                "SELECT * FROM apartments WHERE workspace_id = ? ORDER BY name COLLATE NOCASE",
                                (SYSTEM_WORKSPACE,),
                            )
                            bills = fetch_all(
                                """
            SELECT b.*, a.name AS apartment_name, c.name AS category_name, c.color AS category_color, d.original_name AS doc_original_name
            FROM bills b
            JOIN apartments a ON a.id = b.apartment_id
            JOIN bill_categories c ON c.id = b.category_id
            LEFT JOIN documents d ON d.id = b.document_id
            WHERE b.workspace_id = ?
            ORDER BY date(b.bill_month || '-01') DESC, datetime(b.created_at) DESC
            """,
                                (SYSTEM_WORKSPACE,),
                            )
                            json_response(
                                handler,
                                {
                                    "ok": True,
                                    "data": [
                                        serialize_apartment(row, bills) for row in rows
                                    ],
                                },
                            )
                            return
                            if path == "/api/bill-categories":
                                rows = fetch_all(
                                    "SELECT * FROM bill_categories WHERE workspace_id = ? ORDER BY name COLLATE NOCASE",
                                    (SYSTEM_WORKSPACE,),
                                )
                                json_response(
                                    handler,
                                    {
                                        "ok": True,
                                        "data": [
                                            serialize_category(row) for row in rows
                                        ],
                                    },
                                )
                                return
                                if path == "/api/bills":
                                    rows = fetch_all(
                                        """
            SELECT b.*, a.name AS apartment_name, c.name AS category_name, c.color AS category_color, d.original_name AS doc_original_name
            FROM bills b
            JOIN apartments a ON a.id = b.apartment_id
            JOIN bill_categories c ON c.id = b.category_id
            LEFT JOIN documents d ON d.id = b.document_id
            WHERE b.workspace_id = ?
            ORDER BY date(b.bill_month || '-01') DESC, datetime(b.created_at) DESC
            """,
                                        (SYSTEM_WORKSPACE,),
                                    )
                                    json_response(
                                        handler,
                                        {
                                            "ok": True,
                                            "data": [
                                                serialize_bill(row) for row in rows
                                            ],
                                        },
                                    )
                                    return
                                    if path == "/api/assets":
                                        rows = fetch_all(
                                            "SELECT * FROM home_assets WHERE workspace_id = ? ORDER BY name COLLATE NOCASE",
                                            (SYSTEM_WORKSPACE,),
                                        )
                                        json_response(
                                            handler,
                                            {
                                                "ok": True,
                                                "data": [
                                                    serialize_asset(row) for row in rows
                                                ],
                                            },
                                        )
                                        return
                                        if path == "/api/export-dossier":
                                            route_export_dossier(handler)
                                            return


def route_list(handler: BaseHTTPRequestHandler) -> None:
    parsed = urllib.parse.urlparse(handler.path)
    path = parsed.path
    if path == "/api/bootstrap":
        json_response(handler, {"ok": True, "data": bootstrap_payload()})
        return
    if path == "/api/health":
        json_response(handler, {"ok": True, "data": {"version": SERVER_VERSION, "status": "ready"}})
        return
    if path == "/api/export-dossier":
        route_export_dossier(handler)
        return
    if path == "/api/backup-database":
        route_backup_database(handler)
        return
    if path == "/api/ml/status":
        json_response(handler, {"ok": True, "data": local_ml_status()})
        return
    if path == "/api/ocr/settings":
        json_response(handler, {"ok": True, "data": {"languages": configured_tesseract_languages()}})
        return
    if path == "/api/ocr/status":
        json_response(handler, {"ok": True, "data": ocr_status()})
        return
    if path == "/api/settings/expiration":
        json_response(handler, {"ok": True, "data": {"days": expiry_alert_days()}})
        return
    if path == "/api/data-quality":
        json_response(handler, {"ok": True, "data": build_data_quality_report()})
        return
    if path == "/api/reprocess/status":
        json_response(handler, {"ok": True, "data": reprocess_status()})
        return
    if path == "/api/search/semantic":
        query = urllib.parse.parse_qs(parsed.query).get("q", [""])[0]
        json_response(
            handler,
            {"ok": True, "data": semantic_document_search(query)},
        )
        return
    if path == "/api/emergency/packages":
        json_response(handler, {"ok": True, "data": list_handover_packages()})
        return
    match = re.fullmatch(r"/api/uploads/status/([A-Za-z0-9_]+)", path)
    if match:
        row = fetch_one("SELECT * FROM documents WHERE id = ?", (match.group(1),))
        if row is None:
            error_response(handler, "Upload not found.", status=404)
            return
        conn = connect()
        member_ids = document_member_ids(conn, row["id"])
        conn.close()
        json_response(
            handler,
            {"ok": True, "data": serialize_document(row, member_ids)},
        )
        return

    match = re.fullmatch(r"/api/documents/([A-Za-z0-9_]+)/packet", path)
    if match:
        route_packet_info(handler, match.group(1))
        return

    payload = bootstrap_payload()
    payload_keys = {
        "/api/documents": "documents",
        "/api/family-members": "family_members",
        "/api/apartments": "apartments",
        "/api/bill-categories": "bill_categories",
        "/api/bills": "bills",
        "/api/assets": "home_assets",
        "/api/milestones": "milestones",
        "/api/timeline-events": "timeline_events",
        "/api/relationships": "entity_relationships",
        "/api/principles": "family_principles",
        "/api/alerts": "smart_alerts",
        "/api/risks": "risk_findings",
        "/api/stories": "family_stories",
        "/api/ai-suggestions": "ai_suggestions",
        "/api/tasks": "household_tasks",
        "/api/rent-payments": "rent_payments",
    }
    if path in payload_keys:
        json_response(handler, {"ok": True, "data": payload[payload_keys[path]]})
        return
    if path == "/api/investments":
        rows = fetch_all(
            "SELECT * FROM investments WHERE workspace_id = ? ORDER BY name COLLATE NOCASE",
            (SYSTEM_WORKSPACE,),
        )
        json_response(
            handler, {"ok": True, "data": [serialize_investment(row) for row in rows]}
        )
        return
    if path == "/api/reflections":
        rows = fetch_all(
            "SELECT * FROM reflection_sessions WHERE workspace_id = ? ORDER BY datetime(created_at) DESC",
            (SYSTEM_WORKSPACE,),
        )
        json_response(handler, {"ok": True, "data": [dict(row) for row in rows]})
        return
    error_response(handler, "Not found.", status=404)


def resolve_stored_file(stored_path_str: str, doc_id: str = None) -> Path | None:
    if not stored_path_str:
        return None
    p = Path(stored_path_str)
    if p.exists():
        return p
    fallback = UPLOAD_DIR / p.name
    if fallback.exists():
        if doc_id:
            conn = connect()
            conn.execute(
                "UPDATE documents SET stored_path = ? WHERE id = ?",
                (str(fallback), doc_id),
            )
            conn.commit()
            conn.close()
        return fallback
    return None


def route_file_views(handler: BaseHTTPRequestHandler, path: str) -> None:
    match = re.fullmatch(r"/view-file/([A-Za-z0-9_]+)", path)
    if match:
        doc_id = match.group(1)
        row = fetch_one("SELECT * FROM documents WHERE id = ?", (doc_id,))
        if row is None or not row["stored_path"]:
            error_response(handler, "Document not found.", status=404)
            return
        file_path = resolve_stored_file(row["stored_path"], doc_id)
        if file_path is None:
            error_response(handler, "Stored file missing.", status=404)
            return
        filename_lower = (row["original_name"] or "").lower()
        if filename_lower.endswith(".pdf"):
            mime = "application/pdf"
        elif filename_lower.endswith((".jpg", ".jpeg")):
            mime = "image/jpeg"
        elif filename_lower.endswith(".png"):
            mime = "image/png"
        elif filename_lower.endswith(".webp"):
            mime = "image/webp"
        else:
            mime = mimetypes.guess_type(row["original_name"])[0] or "application/pdf"

        payload = file_path.read_bytes()
        handler.send_response(HTTPStatus.OK)
        handler.send_header("Content-Type", mime)
        handler.send_header("Content-Length", str(len(payload)))
        handler.send_header("Content-Disposition", "inline")
        send_file_origin_headers(handler)
        handler.end_headers()
        write_response_body(handler, payload)
        return

    match = re.fullmatch(r"/download/([A-Za-z0-9_]+)", path)
    if match:
        doc_id = match.group(1)
        row = fetch_one("SELECT * FROM documents WHERE id = ?", (doc_id,))
        if row is None or not row["stored_path"]:
            error_response(handler, "Document not found.", status=404)
            return
        file_path = resolve_stored_file(row["stored_path"], doc_id)
        if file_path is None:
            error_response(handler, "Stored file missing.", status=404)
            return
        mime = (
            row["mime_type"]
            or mimetypes.guess_type(row["original_name"])[0]
            or "application/octet-stream"
        )
        payload = file_path.read_bytes()
        handler.send_response(HTTPStatus.OK)
        handler.send_header("Content-Type", mime)
        handler.send_header("Content-Length", str(len(payload)))
        handler.send_header(
            "Content-Disposition",
            f'attachment; filename="{safe_name(row["original_name"])}"',
        )
        send_file_origin_headers(handler)
        handler.end_headers()
        write_response_body(handler, payload)
        return

    match = re.fullmatch(r"/member-photo/([A-Za-z0-9_]+)", path)
    if match:
        member_id = match.group(1)
        row = fetch_one("SELECT * FROM family_members WHERE id = ?", (member_id,))
        if row is None or not row["photo_path"]:
            error_response(handler, "Photo not found.", status=404)
            return
        file_path = Path(row["photo_path"])
        if not file_path.exists():
            error_response(handler, "Photo file missing.", status=404)
            return
        payload = file_path.read_bytes()
        mime = mimetypes.guess_type(row["photo_name"])[0] or "application/octet-stream"
        handler.send_response(HTTPStatus.OK)
        handler.send_header("Content-Type", mime)
        handler.send_header("Content-Length", str(len(payload)))
        handler.end_headers()
        write_response_body(handler, payload)
        return

    # Generic entity creators
    table_map = {
        "/api/milestones": "milestones",
        "/api/timeline-events": "timeline_events",
        "/api/relationships": "entity_relationships",
        "/api/principles": "family_principles",
        "/api/reflections": "reflection_sessions",
        "/api/alerts": "smart_alerts",
        "/api/risks": "risk_findings",
        "/api/stories": "family_stories",
        "/api/ai-suggestions": "ai_suggestions",
    }
    if path in table_map:
        form = parse_form_data(handler)
        try:
            item = generic_insert(table_map[path], form)
            json_response(handler, {"ok": True, "data": item}, status=201)
        except Exception as exc:
            error_response(handler, str(exc))
        return

    error_response(handler, "Not found.", status=404)


def route_suggest(handler: BaseHTTPRequestHandler) -> None:
    form = parse_form_data(handler)
    file_field = get_form_item(form, "file")
    if file_field is None or not getattr(file_field, "filename", None):
        error_response(handler, "Please choose a file first.")
        return
    filename, raw_bytes, _ = read_uploaded_file(file_field)
    temp_id = uuid.uuid4().hex
    temp_path = UPLOAD_DIR / f"{temp_id}_{safe_name(filename)}"
    with temp_path.open("wb") as handle:
        handle.write(raw_bytes)
    suggestions = build_suggestion_for_file(temp_path, filename, raw_bytes)
    try:
        temp_path.unlink(missing_ok=True)
    except Exception:
        pass
    suggestions["ok"] = True
    json_response(handler, suggestions)


def route_suggest_existing(handler: BaseHTTPRequestHandler, document_id: str) -> None:
    conn = connect()
    row = conn.execute(
        "SELECT * FROM documents WHERE id = ?", (document_id,)
    ).fetchone()
    conn.close()
    if row is None:
        error_response(handler, "Document not found.", status=404)
        return
    file_path = Path(row["stored_path"]) if row["stored_path"] else None
    if file_path is None or not file_path.exists():
        error_response(handler, "Stored file missing.", status=404)
        return
    suggestions, ocr_result = analyze_document_file(
        file_path, row["original_name"], file_path.read_bytes()
    )
    persisted_document = persist_document_analysis(
        document_id,
        suggestions,
        clean_text(str(ocr_result.get("text", ""))),
        ocr_result,
    )
    suggestions["ok"] = True
    suggestions["document_id"] = document_id
    suggestions["analysis_saved"] = True
    suggestions["document"] = persisted_document
    json_response(handler, suggestions)


def normalize_pdf_page_groups(value: str | list, page_count: int) -> list[list[int]]:
    """Validate page groups such as [[1, 2], [3]] without allowing overlap or gaps."""
    if page_count < 1:
        raise ValueError("The PDF has no readable pages.")
    raw_groups = value
    if isinstance(raw_groups, str):
        try:
            raw_groups = json.loads(raw_groups) if raw_groups.strip() else []
        except json.JSONDecodeError as exc:
            raise ValueError("Page groups must be valid JSON.") from exc
    if not raw_groups:
        raw_groups = [[page] for page in range(1, page_count + 1)]
    if not isinstance(raw_groups, list):
        raise ValueError("Page groups must be a list.")
    groups: list[list[int]] = []
    used: set[int] = set()
    for raw_group in raw_groups:
        pages = sorted({int(page) for page in (raw_group if isinstance(raw_group, list) else [raw_group])})
        if not pages or any(page < 1 or page > page_count for page in pages):
            raise ValueError(f"Page numbers must be between 1 and {page_count}.")
        if used.intersection(pages):
            raise ValueError("A page cannot belong to more than one split document.")
        used.update(pages)
        groups.append(pages)
    if used != set(range(1, page_count + 1)):
        raise ValueError("Every page must be assigned to a split document.")
    return groups


def pdf_page_count(source_path: Path) -> int:
    if shutil.which("pdfinfo") is not None:
        info = subprocess.run(["pdfinfo", str(source_path)], capture_output=True, text=True, check=False)
        page_match = re.search(r"^Pages:\s*(\d+)", info.stdout or "", flags=re.MULTILINE)
        if page_match:
            return int(page_match.group(1))
    try:
        payload = source_path.read_bytes()
        page_markers = re.findall(rb"/Type\s*/Page(?:\s|/|>)", payload)
        return len(page_markers)
    except OSError:
        return 0


def pdf_packet_candidate(source_path: Path) -> dict:
    page_count = pdf_page_count(source_path)
    return {
        "needs_review": page_count > 1,
        "page_count": page_count,
        "message": "This PDF has multiple pages. It may contain several certificates or records; choose whether to split it." if page_count > 1 else "",
    }


def split_pdf_document(document_id: str, groups: str | list = "", remove_source: bool = False) -> list[dict]:
    conn = connect()
    source = conn.execute("SELECT * FROM documents WHERE id = ? AND workspace_id = ?", (document_id, SYSTEM_WORKSPACE)).fetchone()
    conn.close()
    if source is None:
        raise ValueError("Document not found.")
    source_path = resolve_stored_file(source["stored_path"], document_id)
    if source_path is None or source_path.suffix.lower() != ".pdf":
        raise ValueError("Only stored PDF documents can be split.")
    missing_tools = [tool for tool in ("pdfinfo", "pdfseparate", "pdfunite") if shutil.which(tool) is None]
    if missing_tools:
        raise ValueError(f"PDF splitting is unavailable because this server is missing: {', '.join(missing_tools)}.")
    page_count = pdf_page_count(source_path)
    if not page_count:
        raise ValueError("Could not determine the PDF page count.")
    page_groups = normalize_pdf_page_groups(groups, page_count)
    with tempfile.TemporaryDirectory(prefix="archiveos-split-") as temp_name:
        temp_dir = Path(temp_name)
        created: list[dict] = []
        split_files = split_pdf_pages(source_path, page_groups, temp_dir)
        for index, (pages, output) in enumerate(zip(page_groups, split_files), start=1):
            raw_bytes = output.read_bytes()
            filename = f"{Path(source['original_name']).stem} - Part {index:02d}.pdf"

            class MemoryFile:
                def __init__(self, name: str, payload: bytes):
                    self.name = "file"
                    self.filename = name
                    self.file = io.BytesIO(payload)
                    self.type = "application/pdf"

            class SplitForm:
                list = []
                def getfirst(self, key: str, default: str = "") -> str:
                    return default

            form = SplitForm()
            form.list = [MemoryFile(filename, raw_bytes)]
            child = insert_document_from_form(form)
            child["split_pages"] = pages
            child["title"] = f"{source['title'] or Path(source['original_name']).stem} · Part {index:02d}"
            update_form = type("SplitUpdateForm", (), {"getfirst": lambda self, key, default="": {"title": child["title"], "notes": f"Split from {source['original_name']} · pages {', '.join(map(str, pages))}"}.get(key, default), "list": []})()
            child = update_document_from_form(child["id"], update_form)
            created.append(child)
    if remove_source:
        delete_document(document_id)
    return created


def split_pdf_pages(source_path: Path, page_groups: list[list[int]], output_dir: Path) -> list[Path]:
    page_pattern = output_dir / "page-%d.pdf"
    result = subprocess.run(
        ["pdfseparate", str(source_path), str(page_pattern)],
        capture_output=True,
        text=True,
        check=False,
    )
    if result.returncode != 0:
        raise ValueError("The PDF pages could not be separated on this server.")
    outputs: list[Path] = []
    for index, pages in enumerate(page_groups, start=1):
        output = output_dir / f"part-{index}.pdf"
        page_files = [str(output_dir / f"page-{page}.pdf") for page in pages]
        result = subprocess.run(
            ["pdfunite", *page_files, str(output)],
            capture_output=True,
            text=True,
            check=False,
        )
        if result.returncode != 0:
            raise ValueError(f"Could not create split PDF {index}.")
        if not output.is_file():
            raise ValueError(f"Could not create split PDF {index}.")
        outputs.append(output)
    return outputs


def route_split_document(handler: BaseHTTPRequestHandler, document_id: str) -> None:
    form = parse_form_data(handler)
    try:
        groups = form.getfirst("groups", "")
        remove_source = field_value(form, "remove_source", "0") in {"1", "true", "yes"}
        created = split_pdf_document(document_id, groups, remove_source=remove_source)
        json_response(handler, {"ok": True, "data": {"documents": created, "count": len(created)}})
    except Exception as exc:
        error_response(handler, str(exc))


def route_packet_info(handler: BaseHTTPRequestHandler, document_id: str) -> None:
    conn = connect()
    row = conn.execute("SELECT * FROM documents WHERE id = ? AND workspace_id = ?", (document_id, SYSTEM_WORKSPACE)).fetchone()
    conn.close()
    if row is None:
        error_response(handler, "Document not found.", status=404)
        return
    source_path = resolve_stored_file(row["stored_path"], document_id)
    if source_path is None or source_path.suffix.lower() != ".pdf":
        error_response(handler, "Only PDF documents can be inspected as packets.", status=422)
        return
    json_response(handler, {"ok": True, "data": pdf_packet_candidate(source_path)})


def route_import_dossier(handler: BaseHTTPRequestHandler) -> None:
    length = int(handler.headers.get("Content-Length", 0))
    raw_body = handler.rfile.read(length)
    try:
        data = json.loads(raw_body.decode("utf-8"))
    except Exception as e:
        error_response(handler, f"Invalid JSON payload: {str(e)}", status=400)
        return

    conn = connect()
    try:
        for m in data.get("family_members", []):
            if isinstance(m, dict) and m.get("id"):
                conn.execute(
                    """
                    INSERT OR REPLACE INTO family_members (id, workspace_id, full_name, aliases, relation, birth_date, notes, profile_fields_json, photo_path, created_at, updated_at)
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        m["id"],
                        SYSTEM_WORKSPACE,
                        m.get("full_name"),
                        m.get("aliases", ""),
                        m.get("relation"),
                        m.get("birth_date", ""),
                        m.get("notes", ""),
                        json.dumps(parse_profile_fields(m.get("profile_fields", {})), ensure_ascii=False),
                        m.get("photo_url", ""),
                        m.get("created_at", now_iso()),
                        m.get("updated_at", now_iso()),
                    ),
                )
        for a in data.get("apartments", []):
            if isinstance(a, dict) and a.get("id"):
                conn.execute(
                    """
                    INSERT OR REPLACE INTO apartments (id, workspace_id, name, address, notes, created_at, updated_at)
                    VALUES (?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        a["id"],
                        SYSTEM_WORKSPACE,
                        a.get("name"),
                        a.get("address", ""),
                        a.get("notes", ""),
                        a.get("created_at", now_iso()),
                        a.get("updated_at", now_iso()),
                    ),
                )
        for c in data.get("bill_categories", []):
            if isinstance(c, dict) and c.get("id"):
                conn.execute(
                    """
                    INSERT OR REPLACE INTO bill_categories (id, workspace_id, name, color, logo_url, created_at, updated_at)
                    VALUES (?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        c["id"],
                        SYSTEM_WORKSPACE,
                        c.get("name"),
                        c.get("color", "#635bff"),
                        c.get("logo_url", ""),
                        c.get("created_at", now_iso()),
                        c.get("updated_at", now_iso()),
                    ),
                )
        for b in data.get("bills", []):
            if isinstance(b, dict) and b.get("id"):
                conn.execute(
                    """
                    INSERT OR REPLACE INTO bills (id, workspace_id, apartment_id, category_id, document_id, bill_month, due_date, amount_cents, currency, status, comment, created_at, updated_at)
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        b["id"],
                        SYSTEM_WORKSPACE,
                        b.get("apartment_id"),
                        b.get("category_id"),
                        b.get("document_id", ""),
                        b.get("bill_month"),
                        b.get("due_date"),
                        b.get("amount_cents", 0),
                        b.get("currency", "MKD"),
                        b.get("status", "open"),
                        b.get("comment", ""),
                        b.get("created_at", now_iso()),
                        b.get("updated_at", now_iso()),
                    ),
                )
        conn.commit()
    finally:
        conn.close()

    json_response(
        handler, {"ok": True, "message": "Household packet imported successfully!"}
    )


def route_storage_cleanup(handler: BaseHTTPRequestHandler) -> None:
    conn = connect()
    doc_paths = set()
    for row in conn.execute(
        "SELECT stored_path FROM documents WHERE stored_path IS NOT NULL"
    ).fetchall():
        if row["stored_path"]:
            doc_paths.add(Path(row["stored_path"]).resolve())
    photo_paths = set()
    for row in conn.execute(
        "SELECT photo_path FROM family_members WHERE photo_path IS NOT NULL"
    ).fetchall():
        if row["photo_path"]:
            photo_paths.add(Path(row["photo_path"]).resolve())
    conn.close()

    freed_bytes = 0
    purged_count = 0

    for upload_file in UPLOAD_DIR.glob("*"):
        if upload_file.is_file() and upload_file.resolve() not in doc_paths:
            try:
                freed_bytes += upload_file.stat().st_size
                upload_file.unlink()
                purged_count += 1
            except Exception:
                pass

    for photo_file in PHOTO_DIR.glob("*"):
        if photo_file.is_file() and photo_file.resolve() not in photo_paths:
            try:
                freed_bytes += photo_file.stat().st_size
                photo_file.unlink()
                purged_count += 1
            except Exception:
                pass

    json_response(
        handler, {"ok": True, "freed_bytes": freed_bytes, "purged_count": purged_count}
    )


def route_create(handler: BaseHTTPRequestHandler) -> None:
    path = urllib.parse.urlparse(handler.path).path
    if path == "/api/settings/expiration":
        form = parse_form_data(handler)
        try:
            days = max(1, min(365, int(field_value(form, "days", "60"))))
        except (TypeError, ValueError):
            error_response(handler, "Expiration alert window must be a number of days.", status=400)
            return
        set_app_setting("expiry_alert_days", days)
        json_response(handler, {"ok": True, "data": {"days": days}})
        return
    if path == "/api/uploads/stage":
        route_stage_batch_upload(handler)
        return
    if path == "/api/ml/settings":
        form = parse_form_data(handler)
        provider = field_value(form, "provider", "auto").lower()
        model = field_value(form, "model", "llama3.2:3b")
        if provider not in {"auto", "ollama", "disabled"}:
            error_response(handler, "Unsupported local ML provider.", status=400)
            return
        set_app_setting("ml_provider", provider)
        set_app_setting("ml_model", model)
        schedule_document_reprocessing("ML settings changed")
        json_response(handler, {"ok": True, "data": {**local_ml_status(), "reprocess": reprocess_status()}})
        return
    if path == "/api/ocr/settings":
        form = parse_form_data(handler)
        languages = field_value(form, "languages", "ell+mkd+eng+sqi+deu+spa+fra")
        allowed = {"ell", "mkd", "eng", "sqi", "deu", "spa", "fra"}
        selected = [item for item in re.split(r"[,+\s]+", languages) if item in allowed]
        if not selected:
            error_response(handler, "Select at least one OCR language.", status=400)
            return
        language_value = "+".join(dict.fromkeys(selected))
        set_app_setting("ocr_languages", language_value)
        schedule_document_reprocessing("OCR language settings changed")
        json_response(handler, {"ok": True, "data": {"languages": language_value, "reprocess": reprocess_status()}})
        return
    if path == "/api/reprocess":
        json_response(handler, {"ok": True, "data": schedule_document_reprocessing("manual request")}, status=202)
        return
    match = re.fullmatch(r"/api/documents/([A-Za-z0-9_]+)/categorize-bill", path)
    if match:
        document_id = match.group(1)
        result = sync_bill_from_document(document_id, suggested_type="utility_bill")
        if result is None:
            error_response(handler, "This document does not contain enough bill information yet. Open it, run OCR, and confirm the amount and due date first.", status=422)
            return
        record_ml_feedback(document_id, "bill_classification", {"is_bill": True, "document_type": "utility_bill", "provider": result.get("category_name", "")})
        json_response(handler, {"ok": True, "data": result}, status=201)
        return
    if path == "/api/emergency/packages":
        try:
            package = create_emergency_handover(parse_form_data(handler))
            json_response(handler, {"ok": True, "data": package}, status=201)
        except Exception as exc:
            error_response(handler, str(exc))
        return
    match = re.fullmatch(r"/api/emergency/packages/([A-Za-z0-9_]+)/revoke", path)
    if match:
        route_revoke_handover(handler, match.group(1))
        return
    if path == "/api/documents":
        form = parse_form_data(handler)
        try:
            document = insert_document_from_form(form)
            json_response(handler, {"ok": True, "data": document}, status=201)
        except Exception as exc:
            error_response(handler, str(exc))
        return
    if path == "/api/family-members":
        form = parse_form_data(handler)
        try:
            member = add_family_member(form)
            json_response(handler, {"ok": True, "data": member}, status=201)
        except Exception as exc:
            error_response(handler, str(exc))
        return
    if path == "/api/apartments":
        form = parse_form_data(handler)
        try:
            apartment = add_apartment(form)
            json_response(handler, {"ok": True, "data": apartment}, status=201)
        except Exception as exc:
            error_response(handler, str(exc))
        return
    if path == "/api/bill-categories":
        form = parse_form_data(handler)
        try:
            category = add_category(form)
            json_response(handler, {"ok": True, "data": category}, status=201)
        except Exception as exc:
            error_response(handler, str(exc))
        return
    if path == "/api/bills":
        form = parse_form_data(handler)
        try:
            bill = add_bill(form)
            json_response(handler, {"ok": True, "data": bill}, status=201)
        except Exception as exc:
            error_response(handler, str(exc))
        return
    if path == "/api/import-dossier":
        route_import_dossier(handler)
        return
    if path == "/api/storage/cleanup":
        route_storage_cleanup(handler)
        return
    if path == "/api/assets":
        form = parse_form_data(handler)
        try:
            asset = add_asset(form)
            json_response(handler, {"ok": True, "data": asset}, status=201)
        except Exception as exc:
            error_response(handler, str(exc))
        return
    if path == "/api/investments":
        form = parse_form_data(handler)
        try:
            investment = add_investment(form)
            json_response(handler, {"ok": True, "data": investment}, status=201)
        except Exception as exc:
            error_response(handler, str(exc))
        return

    # Generic entity creators
    table_map = {
        "/api/milestones": "milestones",
        "/api/timeline-events": "timeline_events",
        "/api/relationships": "entity_relationships",
        "/api/principles": "family_principles",
        "/api/reflections": "reflection_sessions",
        "/api/alerts": "smart_alerts",
        "/api/risks": "risk_findings",
        "/api/stories": "family_stories",
        "/api/ai-suggestions": "ai_suggestions",
        "/api/tasks": "household_tasks",
        "/api/rent-payments": "rent_payments",
    }
    if path in table_map:
        form = parse_form_data(handler)
        try:
            item = generic_insert(table_map[path], form_values_dict(form))
            json_response(handler, {"ok": True, "data": item}, status=201)
        except Exception as exc:
            error_response(handler, str(exc))
        return
    error_response(handler, "Not found.", status=404)


def route_update(handler: BaseHTTPRequestHandler, resource_id: str) -> None:
    path = urllib.parse.urlparse(handler.path).path
    if path.startswith("/api/documents/"):
        form = parse_form_data(handler)
        try:
            duplicate_action = field_value(form, "duplicate_action", "")
            if duplicate_action in {"keep", "not_duplicate"}:
                conn = connect()
                conn.execute("UPDATE documents SET duplicate_of_id = '', duplicate_similarity = 0, updated_at = ? WHERE id = ?", (now_iso(), resource_id))
                conn.commit()
                row = conn.execute("SELECT * FROM documents WHERE id = ?", (resource_id,)).fetchone()
                member_ids = document_member_ids(conn, resource_id)
                conn.close()
                json_response(handler, {"ok": True, "data": serialize_document(row, member_ids)})
                return
            document = update_document_from_form(resource_id, form)
            json_response(handler, {"ok": True, "data": document})
        except Exception as exc:
            error_response(handler, str(exc))
        return
    if path.startswith("/api/family-members/"):
        form = parse_form_data(handler)
        try:
            member = update_family_member(resource_id, form)
            json_response(handler, {"ok": True, "data": member})
        except Exception as exc:
            error_response(handler, str(exc))
        return
    if path.startswith("/api/assets/"):
        form = parse_form_data(handler)
        try:
            asset = update_asset(resource_id, form)
            json_response(handler, {"ok": True, "data": asset})
        except Exception as exc:
            error_response(handler, str(exc))
        return
    if path.startswith("/api/bills/"):
        form = parse_form_data(handler)
        try:
            bill = update_bill(resource_id, form)
            json_response(handler, {"ok": True, "data": bill})
        except Exception as exc:
            error_response(handler, str(exc))
        return
    if path.startswith("/api/apartments/"):
        form = parse_form_data(handler)
        try:
            apartment = update_apartment(resource_id, form)
            json_response(handler, {"ok": True, "data": apartment})
        except Exception as exc:
            error_response(handler, str(exc))
        return
    if path.startswith("/api/bill-categories/"):
        form = parse_form_data(handler)
        try:
            category = update_category(resource_id, form)
            json_response(handler, {"ok": True, "data": category})
        except Exception as exc:
            error_response(handler, str(exc))
        return
    if path.startswith("/api/investments/"):
        form = parse_form_data(handler)
        try:
            investment = update_investment(resource_id, form)
            json_response(handler, {"ok": True, "data": investment})
        except Exception as exc:
            error_response(handler, str(exc))
        return

    table_map = {
        "/api/milestones/": "milestones",
        "/api/timeline-events/": "timeline_events",
        "/api/relationships/": "entity_relationships",
        "/api/principles/": "family_principles",
        "/api/reflections/": "reflection_sessions",
        "/api/alerts/": "smart_alerts",
        "/api/tasks/": "household_tasks",
        "/api/rent-payments/": "rent_payments",
        "/api/risks/": "risk_findings",
        "/api/stories/": "family_stories",
        "/api/ai-suggestions/": "ai_suggestions",
    }
    for prefix, table_name in table_map.items():
        if path.startswith(prefix):
            form = parse_form_data(handler)
            try:
                item = generic_update(
                    table_name, resource_id, form_values_dict(form)
                )
                json_response(handler, {"ok": True, "data": item})
            except Exception as exc:
                error_response(handler, str(exc))
            return

    error_response(handler, "Not found.", status=404)


def delete_family_member(member_id: str) -> None:
    conn = connect()
    row = conn.execute(
        "SELECT * FROM family_members WHERE id = ?", (member_id,)
    ).fetchone()
    if row is None:
        conn.close()
        raise ValueError("Family member not found.")
    conn.execute("DELETE FROM member_documents WHERE member_id = ?", (member_id,))
    conn.execute("DELETE FROM family_members WHERE id = ?", (member_id,))
    conn.commit()
    conn.close()


def delete_bill(bill_id: str) -> str:
    conn = connect()
    row = conn.execute(
        "SELECT document_id FROM bills WHERE id = ? AND workspace_id = ?",
        (bill_id, SYSTEM_WORKSPACE),
    ).fetchone()
    if row is None:
        conn.close()
        raise ValueError("Bill not found.")
    document_id = row["document_id"] or ""
    conn.execute("DELETE FROM bills WHERE id = ?", (bill_id,))
    conn.commit()
    conn.close()
    return document_id


def delete_bill_category(category_id: str) -> None:
    conn = connect()
    row = conn.execute(
        "SELECT * FROM bill_categories WHERE id = ?", (category_id,)
    ).fetchone()
    if row is None:
        conn.close()
        raise ValueError("Bill category not found.")
    conn.execute("DELETE FROM bills WHERE category_id = ?", (category_id,))
    conn.execute("DELETE FROM bill_categories WHERE id = ?", (category_id,))
    conn.commit()
    conn.close()


def delete_apartment(apartment_id: str) -> None:
    conn = connect()
    row = conn.execute(
        "SELECT * FROM apartments WHERE id = ?", (apartment_id,)
    ).fetchone()
    if row is None:
        conn.close()
        raise ValueError("Apartment not found.")
    conn.execute("DELETE FROM bills WHERE apartment_id = ?", (apartment_id,))
    conn.execute("DELETE FROM apartments WHERE id = ?", (apartment_id,))
    conn.commit()
    conn.close()


def route_delete(handler: BaseHTTPRequestHandler, resource_id: str) -> None:
    path = urllib.parse.urlparse(handler.path).path
    if path.startswith("/api/documents/"):
        try:
            delete_document(resource_id)
            json_response(handler, {"ok": True, "data": {"deleted": True}})
        except Exception as exc:
            error_response(handler, str(exc))
        return
    if path.startswith("/api/family-members/"):
        try:
            delete_family_member(resource_id)
            json_response(handler, {"ok": True, "data": {"deleted": True}})
        except Exception as exc:
            error_response(handler, str(exc))
        return
    if path.startswith("/api/assets/"):
        try:
            delete_asset(resource_id)
            json_response(handler, {"ok": True, "data": {"deleted": True}})
        except Exception as exc:
            error_response(handler, str(exc))
        return
    if path.startswith("/api/bill-categories/"):
        try:
            delete_bill_category(resource_id)
            json_response(handler, {"ok": True, "data": {"deleted": True}})
        except Exception as exc:
            error_response(handler, str(exc))
        return
    if path.startswith("/api/bills/"):
        try:
            document_id = delete_bill(resource_id)
            query = urllib.parse.parse_qs(urllib.parse.urlparse(handler.path).query)
            delete_source = query.get("delete_source", ["0"])[0] == "1"
            if delete_source and document_id:
                delete_document(document_id)
            json_response(handler, {"ok": True, "data": {"deleted": True, "source_deleted": bool(delete_source and document_id)}})
        except Exception as exc:
            error_response(handler, str(exc))
        return
    if path.startswith("/api/apartments/"):
        try:
            delete_apartment(resource_id)
            json_response(handler, {"ok": True, "data": {"deleted": True}})
        except Exception as exc:
            error_response(handler, str(exc))
        return
    if path.startswith("/api/investments/"):
        try:
            delete_investment(resource_id)
            json_response(handler, {"ok": True, "data": {"deleted": True}})
        except Exception as exc:
            error_response(handler, str(exc))
        return

    table_map = {
        "/api/milestones/": "milestones",
        "/api/timeline-events/": "timeline_events",
        "/api/relationships/": "entity_relationships",
        "/api/principles/": "family_principles",
        "/api/reflections/": "reflection_sessions",
        "/api/alerts/": "smart_alerts",
        "/api/risks/": "risk_findings",
        "/api/stories/": "family_stories",
        "/api/ai-suggestions/": "ai_suggestions",
        "/api/tasks/": "household_tasks",
        "/api/rent-payments/": "rent_payments",
    }
    for prefix, table_name in table_map.items():
        if path.startswith(prefix):
            try:
                generic_delete(table_name, resource_id)
                json_response(handler, {"ok": True, "data": {"deleted": True}})
            except Exception as exc:
                error_response(handler, str(exc))
            return

    error_response(handler, "Not found.", status=404)


def serve_asset(handler: BaseHTTPRequestHandler, asset_path: Path) -> None:
    if not asset_path.exists():
        error_response(handler, "Not found.", status=404)
        return
    payload = asset_path.read_bytes()
    mime = mimetypes.guess_type(str(asset_path))[0] or "application/octet-stream"
    handler.send_response(HTTPStatus.OK)
    handler.send_header("Content-Type", mime)
    send_file_origin_headers(handler)
    handler.send_header("Cache-Control", "no-store")
    handler.send_header("Content-Length", str(len(payload)))
    handler.end_headers()
    write_response_body(handler, payload)


class ArchiveOSHandler(BaseHTTPRequestHandler):
    def log_message(self, format: str, *args) -> None:  # noqa: A003
        return

    def do_HEAD(self) -> None:  # noqa: N802
        path = urllib.parse.urlparse(self.path).path
        app_routes = {
            "/",
            "/index.html",
            "/dashboard",
            "/documents",
            "/family",
            "/passports",
            "/assets",
            "/bills",
            "/timeline",
            "/emergency",
            "/settings",
        }
        if path in app_routes:
            body = (ROOT / "index.html").read_bytes()
            self.send_response(HTTPStatus.OK)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            send_file_origin_headers(self)
            self.send_header("Cache-Control", "no-store")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            return

        asset_path = None
        if path == "/app.js":
            asset_path = ROOT / "app.js"
        elif path == "/styles.css":
            asset_path = ROOT / "styles.css"
        elif path.startswith("/photos/"):
            asset_path = PHOTO_DIR / Path(urllib.parse.unquote(path)).name
        if asset_path is not None and asset_path.exists() and asset_path.is_file():
            self.send_response(HTTPStatus.OK)
            self.send_header(
                "Content-Type",
                mimetypes.guess_type(str(asset_path))[0] or "application/octet-stream",
            )
            send_file_origin_headers(self)
            self.send_header("Cache-Control", "no-store")
            self.send_header("Content-Length", str(asset_path.stat().st_size))
            self.end_headers()
            return

        self.send_response(HTTPStatus.NOT_FOUND)
        send_file_origin_headers(self)
        self.send_header("Content-Length", "0")
        self.end_headers()

    def do_GET(self) -> None:  # noqa: N802
        parsed = urllib.parse.urlparse(self.path)
        path = parsed.path
        app_routes = {
            "/",
            "/index.html",
            "/dashboard",
            "/documents",
            "/family",
            "/passports",
            "/assets",
            "/bills",
            "/timeline",
            "/emergency",
            "/settings",
        }
        if path in app_routes:
            html_text = (ROOT / "index.html").read_text("utf-8")
            try:
                data_dict = bootstrap_payload()
                outer_json = json.dumps(
                    {"ok": True, "data": data_dict}, ensure_ascii=False
                )
                injected_script = (
                    f"<script>window.__ARCHIVEOS_DATA__ = {outer_json};</script></head>"
                )
                html_text = html_text.replace("</head>", injected_script, 1)
            except Exception:
                pass
            body = html_text.encode("utf-8")
            self.send_response(HTTPStatus.OK)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            send_file_origin_headers(self)
            self.send_header("Cache-Control", "no-store")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            write_response_body(self, body)
            return
        if path == "/app.js":
            serve_asset(self, ROOT / "app.js")
            return
        if path == "/styles.css":
            serve_asset(self, ROOT / "styles.css")
            return
        if path.startswith("/photos/"):
            photo_name = Path(urllib.parse.unquote(path)).name
            serve_asset(self, PHOTO_DIR / photo_name)
            return
        if path in {"/api/bootstrap.js", "/api/bootstrap.jsonp"}:
            try:
                data_dict = bootstrap_payload()
                data_json = json.dumps(data_dict, ensure_ascii=False)
                outer_json = json.dumps(
                    {"ok": True, "data": data_dict}, ensure_ascii=False
                )
                body = f"window.__ARCHIVEOS_DATA__ = {outer_json}; if (typeof window.__onArchiveOSData === 'function') window.__onArchiveOSData({data_json});".encode(
                    "utf-8"
                )
                self.send_response(HTTPStatus.OK)
                self.send_header(
                    "Content-Type", "application/javascript; charset=utf-8"
                )
                send_file_origin_headers(self)
                self.send_header("Cache-Control", "no-store")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                write_response_body(self, body)
            except Exception as exc:
                error_response(self, str(exc), status=500)
            return
        handover_match = re.fullmatch(
            r"/api/emergency/download/([A-Za-z0-9_-]+)", path
        )
        if handover_match:
            route_download_handover(self, handover_match.group(1))
            return
        if path.startswith("/api/"):
            route_list(self)
            return
        if (
            path.startswith("/view-file/")
            or path.startswith("/download/")
            or path.startswith("/member-photo/")
        ):
            route_file_views(self, path)
            return
        error_response(self, "Not found.", status=404)

    def do_OPTIONS(self) -> None:  # noqa: N802
        self.send_response(HTTPStatus.NO_CONTENT)
        send_file_origin_headers(self)
        self.send_header("Content-Length", "0")
        self.end_headers()

    def do_POST(self) -> None:  # noqa: N802
        path = urllib.parse.urlparse(self.path).path
        if path == "/api/bills/analyze-upload":
            route_analyze_bill_upload(self)
            return
        if path == "/api/documents/suggest":
            route_suggest(self)
            return
        match = re.fullmatch(r"/api/documents/([A-Za-z0-9_]+)/suggest", path)
        if match:
            route_suggest_existing(self, match.group(1))
            return
        match = re.fullmatch(r"/api/documents/([A-Za-z0-9_]+)/split", path)
        if match:
            route_split_document(self, match.group(1))
            return
        if path.startswith("/api/"):
            route_create(self)
            return
        error_response(self, "Not found.", status=404)

    def do_PUT(self) -> None:  # noqa: N802
        path = urllib.parse.urlparse(self.path).path
        match = re.fullmatch(r"/api/documents/([A-Za-z0-9_]+)", path)
        if match:
            route_update(self, match.group(1))
            return
        match = re.fullmatch(r"/api/family-members/([A-Za-z0-9_]+)", path)
        if match:
            route_update(self, match.group(1))
            return
        match = re.fullmatch(r"/api/assets/([A-Za-z0-9_]+)", path)
        if match:
            route_update(self, match.group(1))
            return
        match = re.fullmatch(r"/api/bills/([A-Za-z0-9_]+)", path)
        if match:
            route_update(self, match.group(1))
            return
        match = re.fullmatch(
            r"/api/(?:apartments|bill-categories|investments|milestones|timeline-events|relationships|principles|reflections|alerts|risks|stories|ai-suggestions|tasks|rent-payments)/([A-Za-z0-9_]+)",
            path,
        )
        if match:
            route_update(self, match.group(1))
            return
        error_response(self, "Not found.", status=404)

    def do_DELETE(self) -> None:  # noqa: N802
        path = urllib.parse.urlparse(self.path).path
        match = re.fullmatch(r"/api/documents/([A-Za-z0-9_]+)", path)
        if match:
            route_delete(self, match.group(1))
            return
        match = re.fullmatch(r"/api/family-members/([A-Za-z0-9_]+)", path)
        if match:
            route_delete(self, match.group(1))
            return
        match = re.fullmatch(r"/api/assets/([A-Za-z0-9_]+)", path)
        if match:
            route_delete(self, match.group(1))
            return
        match = re.fullmatch(r"/api/bills/([A-Za-z0-9_]+)", path)
        if match:
            route_delete(self, match.group(1))
            return
        match = re.fullmatch(r"/api/bill-categories/([A-Za-z0-9_]+)", path)
        if match:
            route_delete(self, match.group(1))
            return
        match = re.fullmatch(r"/api/apartments/([A-Za-z0-9_]+)", path)
        if match:
            route_delete(self, match.group(1))
            return
        match = re.fullmatch(
            r"/api/(?:investments|milestones|timeline-events|relationships|principles|reflections|alerts|risks|stories|ai-suggestions|tasks|rent-payments)/([A-Za-z0-9_]+)",
            path,
        )
        if match:
            route_delete(self, match.group(1))
            return
        error_response(self, "Not found.", status=404)


def generic_insert(table_name: str, form_data: dict) -> dict:
    conn = connect()
    item_id = form_data.get("id") or uuid.uuid4().hex
    now = now_iso()
    form_data["id"] = item_id
    if "workspace_id" not in form_data:
        form_data["workspace_id"] = SYSTEM_WORKSPACE
    if "created_at" not in form_data:
        form_data["created_at"] = now
    table_columns = existing_columns(conn, table_name)
    if "updated_at" in table_columns and "updated_at" not in form_data:
        form_data["updated_at"] = now

    filtered_data = {
        key: value for key, value in form_data.items() if key in table_columns
    }
    keys = list(filtered_data)
    values = [filtered_data[key] for key in keys]
    placeholders = ", ".join(["?"] * len(keys))
    columns = ", ".join(keys)

    conn.execute(
        f"INSERT INTO {table_name} ({columns}) VALUES ({placeholders})", values
    )
    conn.commit()
    row = conn.execute(
        f"SELECT * FROM {table_name} WHERE id = ?", (item_id,)
    ).fetchone()
    conn.close()
    return dict(row) if row else filtered_data


def generic_update(table_name: str, item_id: str, form_data: dict) -> dict:
    conn = connect()
    table_columns = existing_columns(conn, table_name)
    filtered_data = {
        key: value
        for key, value in form_data.items()
        if key in table_columns and key not in {"id", "workspace_id", "created_at"}
    }
    if "updated_at" in table_columns:
        filtered_data["updated_at"] = now_iso()
    if not filtered_data:
        conn.close()
        raise ValueError("No valid fields were provided.")
    set_clause = ", ".join([f"{key} = ?" for key in filtered_data])
    values = list(filtered_data.values()) + [item_id]
    conn.execute(f"UPDATE {table_name} SET {set_clause} WHERE id = ?", values)
    conn.commit()
    row = conn.execute(
        f"SELECT * FROM {table_name} WHERE id = ?", (item_id,)
    ).fetchone()
    conn.close()
    return dict(row) if row else {}


def generic_delete(table_name: str, item_id: str) -> None:
    conn = connect()
    conn.execute(f"DELETE FROM {table_name} WHERE id = ?", (item_id,))
    conn.commit()
    conn.close()


def main() -> None:
    init_db()
    port = int(os.environ.get("ARCHIVEOS_PORT", "8000"))
    try:
        server = ThreadingHTTPServer(("127.0.0.1", port), ArchiveOSHandler)
    except OSError as exc:
        print(f"Error: Could not bind ArchiveOS to 127.0.0.1:{port}: {exc}")
        sys.exit(1)

    print(f"ArchiveOS running on http://127.0.0.1:{port}")
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()


class WSGIResponseAdapter:
    def __init__(self, environ, start_response):
        self.environ = environ
        self.start_response_func = start_response
        self.status_code = 200
        self.headers_list = []
        self.wfile = io.BytesIO()

        method = environ.get("REQUEST_METHOD", "GET").upper()
        path = environ.get("PATH_INFO", "/")
        query = environ.get("QUERY_STRING", "")
        if query:
            path = f"{path}?{query}"

        body_input = environ.get("wsgi.input", io.BytesIO()).read()
        self.rfile = io.BytesIO(body_input)

        headers_dict = {}
        for k, v in environ.items():
            if k.startswith("HTTP_"):
                h_name = k[5:].replace("_", "-").title()
                headers_dict[h_name] = str(v)
            elif k in ("CONTENT_TYPE", "CONTENT_LENGTH"):
                h_name = k.replace("_", "-").title()
                headers_dict[h_name] = str(v)

        self.headers = headers_dict
        self.command = method
        self.path = path
        self.request_version = "HTTP/1.1"

    def send_response(self, code, message=None):
        self.status_code = code

    def send_header(self, keyword, value):
        self.headers_list.append((str(keyword), str(value)))

    def end_headers(self):
        pass

    def send_error(self, code, message=None, explain=None):
        self.status_code = code
        self.send_header("Content-Type", "text/plain")
        self.end_headers()
        self.wfile.write((message or f"Error {code}").encode("utf-8"))


class WSGIArchiveOSHandler(ArchiveOSHandler):
    def __init__(self, environ, start_response):
        self.adapter = WSGIResponseAdapter(environ, start_response)
        self.rfile = self.adapter.rfile
        self.wfile = self.adapter.wfile
        self.headers = self.adapter.headers
        self.command = self.adapter.command
        self.path = self.adapter.path
        self.request_version = self.adapter.request_version

    def send_response(self, code, message=None):
        self.adapter.send_response(code, message)

    def send_header(self, keyword, value):
        self.adapter.send_header(keyword, value)

    def end_headers(self):
        self.adapter.end_headers()

    def send_error(self, code, message=None, explain=None):
        self.adapter.send_error(code, message, explain)

    def log_message(self, format: str, *args) -> None:
        return


def app(environ, start_response):
    init_db()
    handler_obj = WSGIArchiveOSHandler(environ, start_response)
    method_name = f"do_{handler_obj.command}"
    if hasattr(handler_obj, method_name):
        getattr(handler_obj, method_name)()
    else:
        handler_obj.send_error(501, f"Unsupported method ({handler_obj.command})")

    status_str = f"{handler_obj.adapter.status_code} OK"
    start_response(status_str, handler_obj.adapter.headers_list)
    return [handler_obj.wfile.getvalue()]


handler = app
application = app

if __name__ == "__main__":
    main()
