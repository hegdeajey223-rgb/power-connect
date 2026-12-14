import hashlib
import hmac
import json
import logging
import os
import re
import secrets
import sqlite3
from datetime import datetime, timedelta, timezone
from functools import wraps
from pathlib import Path
from threading import Lock
from typing import Any
from urllib.error import HTTPError, URLError
from urllib.parse import urlparse
from urllib.request import Request, urlopen

import psycopg
from flask import Flask, abort, after_this_request, jsonify, request, send_from_directory, session
from psycopg.rows import dict_row
from werkzeug.middleware.proxy_fix import ProxyFix


BASE_DIR = Path(__file__).resolve().parent
ALLOWED_ISSUES = {
    "Complete outage",
    "Low voltage",
    "Frequent power cuts",
    "Damaged line or pole",
}
ALLOWED_STATUSES = {"detected", "investigating", "crew_dispatched", "resolved"}
MAX_PHOTO_BYTES = 3 * 1024 * 1024
FAST2SMS_ENV_KEYS = (
    "FAST2SMS_API_KEY",
    "FAST2SMS_SENDER_ID",
    "FAST2SMS_ENTITY_ID",
    "FAST2SMS_OUTAGE_TEMPLATE_ID",
    "FAST2SMS_OUTAGE_MESSAGE",
    "FAST2SMS_RESTORATION_TEMPLATE_ID",
    "FAST2SMS_RESTORATION_MESSAGE",
)
WHATSAPP_ENV_KEYS = (
    "WHATSAPP_ACCESS_TOKEN",
    "WHATSAPP_PHONE_NUMBER_ID",
    "WHATSAPP_GRAPH_API_VERSION",
    "WHATSAPP_OUTAGE_TEMPLATE_NAME",
    "WHATSAPP_RESTORATION_TEMPLATE_NAME",
    "WHATSAPP_TEMPLATE_LANGUAGE",
)
logger = logging.getLogger(__name__)
schema_lock = Lock()
schema_ready = False

app = Flask(__name__)
app.config.update(
    SECRET_KEY=os.environ.get("SECRET_KEY", ""),
    MAX_CONTENT_LENGTH=4 * 1024 * 1024,
    SESSION_COOKIE_HTTPONLY=True,
    SESSION_COOKIE_SAMESITE="Lax",
    SESSION_COOKIE_SECURE=os.environ.get("COOKIE_SECURE", "false").lower() == "true",
    PERMANENT_SESSION_LIFETIME=timedelta(hours=8),
)
app.wsgi_app = ProxyFix(app.wsgi_app, x_for=1, x_proto=1, x_host=1)


def database_url() -> str:
    value = os.environ.get("DATABASE_URL", "").strip()
    if not value:
        raise RuntimeError("DATABASE_URL is not configured.")
    if value.startswith("postgres://"):
        value = "postgresql://" + value[len("postgres://") :]
    return value


def local_demo_mode() -> bool:
    return os.environ.get("POWERCONNECT_LOCAL_DEMO") == "1"


def sqlite_row_dict(cursor, row):
    return {column[0]: row[index] for index, column in enumerate(cursor.description)}


def sqlite_date_trunc(unit: str, value: str | None) -> str | None:
    if value is None:
        return None
    if unit == "day":
        return f"{value[:10]} 00:00:00+00:00"
    return value


class SQLiteConnection:
    def __init__(self):
        database_path = Path(
            os.environ.get("POWERCONNECT_DEMO_DB", BASE_DIR / "powerconnect-demo.db")
        )
        self.connection = sqlite3.connect(database_path, timeout=8)
        self.connection.row_factory = sqlite_row_dict
        self.connection.execute("PRAGMA foreign_keys = ON")
        self.connection.create_function(
            "NOW", 0, lambda: datetime.now(timezone.utc).isoformat()
        )
        self.connection.create_function(
            "GREATEST", -1,
            lambda *values: None if any(value is None for value in values) else max(values),
        )
        self.connection.create_function("date_trunc", 2, sqlite_date_trunc)

    def execute(self, query: str, parameters=()):
        query = query.replace("::INTEGER", "").replace("%s", "?")
        values = tuple(
            value.isoformat() if isinstance(value, datetime) else value
            for value in (parameters or ())
        )
        return self.connection.execute(query, values)

    def executescript(self, script: str) -> None:
        self.connection.executescript(script)

    def __enter__(self):
        return self

    def __exit__(self, exception_type, _exception, _traceback):
        try:
            if exception_type is None:
                self.connection.commit()
            else:
                self.connection.rollback()
        finally:
            self.connection.close()
        return False


def get_connection():
    if local_demo_mode():
        return SQLiteConnection()
    return psycopg.connect(database_url(), row_factory=dict_row, connect_timeout=8)


SQLITE_SCHEMA = """
CREATE TABLE IF NOT EXISTS transformers (
    transformer_id TEXT PRIMARY KEY,
    area TEXT NOT NULL,
    created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
);
CREATE TABLE IF NOT EXISTS houses (
    house_id TEXT PRIMARY KEY,
    consumer_id TEXT NOT NULL UNIQUE,
    transformer_id TEXT NOT NULL REFERENCES transformers(transformer_id),
    line_group TEXT NOT NULL,
    registered_mobile TEXT NOT NULL,
    supply_status TEXT NOT NULL DEFAULT 'on'
        CHECK (supply_status IN ('on', 'off')),
    failure_at TEXT,
    updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
);
CREATE TABLE IF NOT EXISTS outages (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    transformer_id TEXT REFERENCES transformers(transformer_id),
    line_group TEXT,
    area TEXT NOT NULL,
    issue_type TEXT NOT NULL,
    status TEXT NOT NULL DEFAULT 'detected'
        CHECK (status IN ('detected', 'investigating', 'crew_dispatched', 'resolved')),
    start_at TEXT NOT NULL,
    estimated_restore TEXT,
    affected_houses INTEGER NOT NULL DEFAULT 0 CHECK (affected_houses >= 0),
    description TEXT NOT NULL DEFAULT '',
    created_by TEXT NOT NULL DEFAULT 'resident'
        CHECK (created_by IN ('resident', 'admin', 'device')),
    created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
    resolved_at TEXT
);
CREATE TABLE IF NOT EXISTS resident_reports (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    outage_id INTEGER NOT NULL REFERENCES outages(id) ON DELETE CASCADE,
    reporter_name TEXT,
    reporter_mobile TEXT,
    issue_type TEXT NOT NULL,
    start_at TEXT NOT NULL,
    affected_houses INTEGER NOT NULL DEFAULT 1 CHECK (affected_houses > 0),
    description TEXT NOT NULL DEFAULT '',
    photo_data BLOB,
    photo_mime TEXT,
    review_status TEXT NOT NULL DEFAULT 'pending'
        CHECK (review_status IN ('pending', 'reviewed', 'rejected')),
    created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
);
CREATE TABLE IF NOT EXISTS outage_confirmations (
    outage_id INTEGER NOT NULL REFERENCES outages(id) ON DELETE CASCADE,
    voter_hash TEXT NOT NULL,
    created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
    PRIMARY KEY (outage_id, voter_hash)
);
CREATE TABLE IF NOT EXISTS notification_events (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    outage_id INTEGER NOT NULL REFERENCES outages(id) ON DELETE CASCADE,
    house_id TEXT NOT NULL REFERENCES houses(house_id),
    notification_type TEXT NOT NULL CHECK (notification_type IN ('outage', 'restoration')),
    channel TEXT NOT NULL DEFAULT 'demo',
    delivery_status TEXT NOT NULL DEFAULT 'simulated',
    created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
    UNIQUE (outage_id, house_id, notification_type)
);
CREATE INDEX IF NOT EXISTS outages_status_created_idx
    ON outages(status, created_at DESC);
CREATE INDEX IF NOT EXISTS houses_transformer_line_idx
    ON houses(transformer_id, line_group, supply_status);
CREATE INDEX IF NOT EXISTS reports_outage_idx
    ON resident_reports(outage_id, created_at DESC);
"""


def ensure_schema() -> None:
    global schema_ready
    if schema_ready:
        return
    with schema_lock:
        if schema_ready:
            return
        with get_connection() as connection:
            if local_demo_mode():
                connection.executescript(SQLITE_SCHEMA)
            else:
                connection.execute(
                    """
                CREATE TABLE IF NOT EXISTS transformers (
                    transformer_id TEXT PRIMARY KEY,
                    area TEXT NOT NULL,
                    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
                );
                CREATE TABLE IF NOT EXISTS houses (
                    house_id TEXT PRIMARY KEY,
                    consumer_id TEXT NOT NULL UNIQUE,
                    transformer_id TEXT NOT NULL REFERENCES transformers(transformer_id),
                    line_group TEXT NOT NULL,
                    registered_mobile TEXT NOT NULL,
                    supply_status TEXT NOT NULL DEFAULT 'on'
                        CHECK (supply_status IN ('on', 'off')),
                    failure_at TIMESTAMPTZ,
                    updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
                );
                CREATE TABLE IF NOT EXISTS outages (
                    id BIGSERIAL PRIMARY KEY,
                    transformer_id TEXT REFERENCES transformers(transformer_id),
                    line_group TEXT,
                    area TEXT NOT NULL,
                    issue_type TEXT NOT NULL,
                    status TEXT NOT NULL DEFAULT 'detected'
                        CHECK (status IN ('detected', 'investigating', 'crew_dispatched', 'resolved')),
                    start_at TIMESTAMPTZ NOT NULL,
                    estimated_restore TIMESTAMPTZ,
                    affected_houses INTEGER NOT NULL DEFAULT 0 CHECK (affected_houses >= 0),
                    description TEXT NOT NULL DEFAULT '',
                    created_by TEXT NOT NULL DEFAULT 'resident'
                        CHECK (created_by IN ('resident', 'admin', 'device')),
                    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
                    resolved_at TIMESTAMPTZ
                );
                CREATE TABLE IF NOT EXISTS resident_reports (
                    id BIGSERIAL PRIMARY KEY,
                    outage_id BIGINT NOT NULL REFERENCES outages(id) ON DELETE CASCADE,
                    reporter_name TEXT NOT NULL,
                    reporter_mobile TEXT NOT NULL,
                    issue_type TEXT NOT NULL,
                    start_at TIMESTAMPTZ NOT NULL,
                    affected_houses INTEGER NOT NULL DEFAULT 1 CHECK (affected_houses > 0),
                    description TEXT NOT NULL DEFAULT '',
                    photo_data BYTEA,
                    photo_mime TEXT,
                    review_status TEXT NOT NULL DEFAULT 'pending'
                        CHECK (review_status IN ('pending', 'reviewed', 'rejected')),
                    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
                );
                CREATE TABLE IF NOT EXISTS outage_confirmations (
                    outage_id BIGINT NOT NULL REFERENCES outages(id) ON DELETE CASCADE,
                    voter_hash TEXT NOT NULL,
                    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
                    PRIMARY KEY (outage_id, voter_hash)
                );
                CREATE TABLE IF NOT EXISTS notification_events (
                    id BIGSERIAL PRIMARY KEY,
                    outage_id BIGINT NOT NULL REFERENCES outages(id) ON DELETE CASCADE,
                    house_id TEXT NOT NULL REFERENCES houses(house_id),
                    notification_type TEXT NOT NULL CHECK (notification_type IN ('outage', 'restoration')),
                    channel TEXT NOT NULL DEFAULT 'demo',
                    delivery_status TEXT NOT NULL DEFAULT 'simulated',
                    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
                    UNIQUE (outage_id, house_id, notification_type)
                );
                CREATE INDEX IF NOT EXISTS outages_status_created_idx
                    ON outages(status, created_at DESC);
                CREATE INDEX IF NOT EXISTS houses_transformer_line_idx
                    ON houses(transformer_id, line_group, supply_status);
                CREATE INDEX IF NOT EXISTS reports_outage_idx
                    ON resident_reports(outage_id, created_at DESC);
                """
                )
                connection.execute(
                    """
                    ALTER TABLE resident_reports
                        ALTER COLUMN reporter_name DROP NOT NULL,
                        ALTER COLUMN reporter_mobile DROP NOT NULL
                    """
                )
            connection.execute(
                """
                UPDATE resident_reports
                SET reporter_name = NULL,
                    reporter_mobile = NULL,
                    description = '',
                    photo_data = NULL,
                    photo_mime = NULL
                """
            )
            connection.execute(
                """
                UPDATE outages
                SET description = ''
                WHERE created_by = 'resident'
                   OR id IN (SELECT outage_id FROM resident_reports);
                """
            )
        schema_ready = True


@app.before_request
def prepare_request() -> None:
    if request.method in {"POST", "PUT", "PATCH", "DELETE"}:
        origin = request.headers.get("Origin")
        if origin:
            parsed_origin = urlparse(origin)
            if parsed_origin.netloc != request.host:
                abort(403)
    if request.path.startswith("/api/"):
        ensure_schema()


def require_admin(function):
    @wraps(function)
    def wrapped(*args, **kwargs):
        if not session.get("admin_authenticated"):
            return jsonify(error="Admin sign-in required."), 401
        return function(*args, **kwargs)

    return wrapped


def text_value(data: dict[str, Any], key: str, max_length: int, required: bool = True) -> str:
    value = data.get(key, "")
    if not isinstance(value, str):
        raise ValueError(f"{key.replace('_', ' ').capitalize()} must be text.")
    value = value.strip()
    if required and not value:
        raise ValueError(f"{key.replace('_', ' ').capitalize()} is required.")
    if len(value) > max_length:
        raise ValueError(f"{key.replace('_', ' ').capitalize()} is too long.")
    return value


def parse_datetime(value: Any, field: str, default_now: bool = False):
    if not value and default_now:
        return datetime.now(timezone.utc)
    if not isinstance(value, str) or not value.strip():
        raise ValueError(f"{field} is required.")
    try:
        parsed = datetime.fromisoformat(value.strip().replace("Z", "+00:00"))
    except ValueError as error:
        raise ValueError(f"{field} must be a valid date and time.") from error
    return parsed.replace(tzinfo=timezone.utc) if parsed.tzinfo is None else parsed


def parse_mobile(value: Any) -> str:
    mobile = text_value({"mobile": value}, "mobile", 30)
    if not re.fullmatch(r"\+?[0-9][0-9 ()-]{5,24}", mobile):
        raise ValueError("Enter a valid phone number, including its country code.")
    return mobile


def parse_photo():
    upload = request.files.get("photo")
    if not upload or not upload.filename:
        return None, None
    data = upload.stream.read(MAX_PHOTO_BYTES + 1)
    if len(data) > MAX_PHOTO_BYTES:
        raise ValueError("Photo must be 3 MB or smaller.")
    signatures = {
        "image/jpeg": data.startswith(b"\xff\xd8\xff"),
        "image/png": data.startswith(b"\x89PNG\r\n\x1a\n"),
        "image/gif": data.startswith((b"GIF87a", b"GIF89a")),
        "image/webp": data.startswith(b"RIFF") and data[8:12] == b"WEBP",
    }
    mime = upload.mimetype.lower()
    if not signatures.get(mime, False):
        raise ValueError("Upload a valid JPEG, PNG, GIF, or WebP image.")
    return data, mime


def outage_rows(connection, active_only: bool = False):
    condition = "WHERE o.status <> 'resolved'" if active_only else ""
    rows = connection.execute(
        f"""
        SELECT o.id, o.transformer_id, o.line_group, o.area, o.issue_type, o.status,
               o.start_at, o.estimated_restore, o.affected_houses, o.description,
               o.created_at, o.resolved_at
        FROM outages o
        {condition}
        ORDER BY CASE WHEN o.status = 'resolved' THEN 1 ELSE 0 END,
                 o.created_at DESC
        """,
    ).fetchall()
    for outage in rows:
        confirmation = connection.execute(
            "SELECT COUNT(*)::INTEGER AS count FROM outage_confirmations WHERE outage_id = %s",
            (outage["id"],),
        ).fetchone()
        reports = connection.execute(
            """
            SELECT COUNT(*)::INTEGER AS count FROM resident_reports
            WHERE outage_id = %s AND review_status <> 'rejected'
            """,
            (outage["id"],),
        ).fetchone()
        outage["affected_count"] = outage["affected_houses"] or 0
        outage["confirmation_count"] = confirmation["count"]
        outage["report_count"] = reports["count"]
    return rows


def count_line_houses(connection, transformer_id: str, line_group: str, status: str | None = None) -> int:
    if status is None:
        row = connection.execute(
            """
            SELECT COUNT(*)::INTEGER AS count FROM houses
            WHERE transformer_id = %s AND line_group = %s
            """,
            (transformer_id, line_group),
        ).fetchone()
    else:
        row = connection.execute(
            """
            SELECT COUNT(*)::INTEGER AS count FROM houses
            WHERE transformer_id = %s AND line_group = %s AND supply_status = %s
            """,
            (transformer_id, line_group, status),
        ).fetchone()
    return row["count"]


def fast2sms_configured() -> bool:
    return all(os.environ.get(key, "").strip() for key in FAST2SMS_ENV_KEYS)


def fast2sms_settings_present() -> bool:
    return any(os.environ.get(key, "").strip() for key in FAST2SMS_ENV_KEYS)


def whatsapp_configured() -> bool:
    if not all(os.environ.get(key, "").strip() for key in WHATSAPP_ENV_KEYS):
        return False
    return (
        re.fullmatch(r"v\d+\.\d+", os.environ["WHATSAPP_GRAPH_API_VERSION"].strip()) is not None
        and re.fullmatch(r"\d+", os.environ["WHATSAPP_PHONE_NUMBER_ID"].strip()) is not None
        and re.fullmatch(r"[a-z0-9_]+", os.environ["WHATSAPP_OUTAGE_TEMPLATE_NAME"].strip()) is not None
        and re.fullmatch(r"[a-z0-9_]+", os.environ["WHATSAPP_RESTORATION_TEMPLATE_NAME"].strip()) is not None
    )


def whatsapp_settings_present() -> bool:
    return any(os.environ.get(key, "").strip() for key in WHATSAPP_ENV_KEYS)


class SmsDeliveryError(RuntimeError):
    pass


class WhatsAppDeliveryError(RuntimeError):
    pass


def send_fast2sms_sms(mobiles: list[str], kind: str, event_ids: list[int]) -> None:
    config = {
        "api_key": os.environ.get("FAST2SMS_API_KEY", "").strip(),
        "sender_id": os.environ.get("FAST2SMS_SENDER_ID", "").strip(),
        "entity_id": os.environ.get("FAST2SMS_ENTITY_ID", "").strip(),
        "template_id": os.environ.get(f"FAST2SMS_{kind.upper()}_TEMPLATE_ID", "").strip(),
        "message": os.environ.get(f"FAST2SMS_{kind.upper()}_MESSAGE", "").strip(),
    }
    if not all(config.values()):
        raise SmsDeliveryError("Fast2SMS DLT settings are incomplete.")

    numbers = []
    for mobile in mobiles:
        digits = re.sub(r"\D", "", mobile)
        if len(digits) == 12 and digits.startswith("91"):
            digits = digits[2:]
        if len(digits) != 10:
            raise SmsDeliveryError("Fast2SMS requires valid Indian mobile numbers.")
        numbers.append(digits)

    payload = json.dumps({
        "route": "dlt_manual",
        "sender_id": config["sender_id"],
        "entity_id": config["entity_id"],
        "template_id": config["template_id"],
        "message": config["message"],
        "numbers": ",".join(numbers),
    }).encode("utf-8")
    duplicate_key = hashlib.sha256(
        f"{kind}|{','.join(map(str, sorted(event_ids)))}".encode("utf-8")
    ).hexdigest()
    request = Request(
        "https://www.fast2sms.com/dev/bulkV2",
        data=payload,
        headers={
            "Authorization": config["api_key"],
            "Content-Type": "application/json",
            "X-F2S-Duplicate-Key": f"powerconnect-{duplicate_key}",
        },
        method="POST",
    )
    try:
        with urlopen(request, timeout=10) as response:
            result = json.loads(response.read(4096))
    except (HTTPError, URLError, TimeoutError, OSError, UnicodeDecodeError, json.JSONDecodeError) as error:
        raise SmsDeliveryError("Fast2SMS request failed.") from error
    if not isinstance(result, dict) or result.get("return") not in (True, "true"):
        raise SmsDeliveryError("Fast2SMS did not accept the message.")


def send_whatsapp_template(mobile: str, kind: str) -> None:
    if kind not in {"outage", "restoration"}:
        raise WhatsAppDeliveryError("Unsupported WhatsApp notification type.")

    config = {
        "access_token": os.environ.get("WHATSAPP_ACCESS_TOKEN", "").strip(),
        "phone_number_id": os.environ.get("WHATSAPP_PHONE_NUMBER_ID", "").strip(),
        "api_version": os.environ.get("WHATSAPP_GRAPH_API_VERSION", "").strip(),
        "template_name": os.environ.get(f"WHATSAPP_{kind.upper()}_TEMPLATE_NAME", "").strip(),
        "language": os.environ.get("WHATSAPP_TEMPLATE_LANGUAGE", "").strip(),
    }
    if not all(config.values()):
        raise WhatsAppDeliveryError("WhatsApp Cloud API settings are incomplete.")
    if not re.fullmatch(r"v\d+\.\d+", config["api_version"]):
        raise WhatsAppDeliveryError("WhatsApp Graph API version is invalid.")
    if not re.fullmatch(r"\d+", config["phone_number_id"]):
        raise WhatsAppDeliveryError("WhatsApp phone number ID is invalid.")
    if not re.fullmatch(r"[a-z0-9_]+", config["template_name"]):
        raise WhatsAppDeliveryError("WhatsApp template name is invalid.")

    digits = re.sub(r"\D", "", mobile)
    if len(digits) == 12 and digits.startswith("91"):
        pass
    elif len(digits) == 10:
        digits = "91" + digits
    else:
        raise WhatsAppDeliveryError("WhatsApp requires a valid Indian mobile number.")

    payload = json.dumps({
        "messaging_product": "whatsapp",
        "recipient_type": "individual",
        "to": digits,
        "type": "template",
        "template": {
            "name": config["template_name"],
            "language": {"code": config["language"]},
        },
    }).encode("utf-8")
    request = Request(
        f"https://graph.facebook.com/{config['api_version']}/{config['phone_number_id']}/messages",
        data=payload,
        headers={
            "Authorization": f"Bearer {config['access_token']}",
            "Content-Type": "application/json",
        },
        method="POST",
    )
    try:
        with urlopen(request, timeout=10) as response:
            result = json.loads(response.read(4096))
    except (HTTPError, URLError, TimeoutError, OSError, UnicodeDecodeError, json.JSONDecodeError) as error:
        raise WhatsAppDeliveryError("WhatsApp Cloud API request failed.") from error
    messages = result.get("messages") if isinstance(result, dict) else None
    if not isinstance(messages, list) or not messages or not isinstance(messages[0], dict) or not messages[0].get("id"):
        raise WhatsAppDeliveryError("WhatsApp Cloud API did not accept the message.")


def deliver_notification_events(event_ids: list[int], kind: str) -> dict[str, int]:
    totals = {"accepted": 0, "failed": 0}
    if not event_ids:
        return totals

    if whatsapp_configured():
        channel = "whatsapp"
    elif fast2sms_configured():
        channel = "sms"
    else:
        return totals

    event_placeholders = ", ".join("%s" for _ in event_ids)
    with get_connection() as connection:
        events = connection.execute(
            f"""
            SELECT n.id, h.registered_mobile
            FROM notification_events n
            JOIN houses h USING (house_id)
            WHERE n.id IN ({event_placeholders}) AND n.notification_type = %s
            """,
            (*event_ids, kind),
        ).fetchall()

    valid_events = []
    event_statuses = {}
    if channel == "whatsapp":
        for event in events:
            try:
                send_whatsapp_template(event["registered_mobile"], kind)
            except WhatsAppDeliveryError:
                event_statuses[event["id"]] = "failed"
                logger.warning("WhatsApp delivery failed for notification event %s.", event["id"])
            else:
                event_statuses[event["id"]] = "accepted"
    else:
        for event in events:
            digits = re.sub(r"\D", "", event["registered_mobile"])
            if len(digits) == 12 and digits.startswith("91"):
                digits = digits[2:]
            if len(digits) != 10:
                event_statuses[event["id"]] = "failed"
                logger.warning("Fast2SMS delivery failed for notification event %s.", event["id"])
            else:
                valid_events.append(event)

    if channel == "sms" and valid_events:
        try:
            send_fast2sms_sms(
                [event["registered_mobile"] for event in valid_events],
                kind,
                [event["id"] for event in valid_events],
            )
        except SmsDeliveryError:
            for event in valid_events:
                event_statuses[event["id"]] = "failed"
                logger.warning("Fast2SMS delivery failed for notification event %s.", event["id"])
        else:
            for event in valid_events:
                event_statuses[event["id"]] = "accepted"

    totals["accepted"] = sum(status == "accepted" for status in event_statuses.values())
    totals["failed"] = sum(status == "failed" for status in event_statuses.values())
    with get_connection() as connection:
        for event_id, delivery_status in event_statuses.items():
            connection.execute(
                """
                UPDATE notification_events
                SET channel = %s, delivery_status = %s
                WHERE id = %s
                """,
                (channel, delivery_status, event_id),
            )
    return totals


def record_notifications(
    connection,
    outage_id: int,
    transformer_id: str,
    line_group: str,
    kind: str,
    only_off: bool = True,
) -> list[int]:
    rows = connection.execute(
        """
        INSERT INTO notification_events (outage_id, house_id, notification_type)
        SELECT %s, h.house_id, %s
        FROM houses h
        WHERE h.transformer_id = %s AND h.line_group = %s
          AND (NOT %s OR h.supply_status = 'off')
          AND h.registered_mobile <> ''
        ON CONFLICT (outage_id, house_id, notification_type) DO NOTHING
        RETURNING id
        """,
        (outage_id, kind, transformer_id, line_group, only_off),
    ).fetchall()
    return [row["id"] for row in rows]


def create_line_outage(
    connection,
    transformer_id: str,
    line_group: str,
    created_by: str,
    failure_at,
    issue_type: str = "Complete outage",
):
    existing = connection.execute(
        """
        SELECT id FROM outages
        WHERE transformer_id = %s AND line_group = %s AND status <> 'resolved'
        ORDER BY created_at DESC LIMIT 1
        """,
        (transformer_id, line_group),
    ).fetchone()
    if existing:
        outage_id = existing["id"]
    else:
        transformer = connection.execute(
            "SELECT area FROM transformers WHERE transformer_id = %s",
            (transformer_id,),
        ).fetchone()
        if not transformer:
            raise ValueError("Transformer was not found.")
        row = connection.execute(
            """
            INSERT INTO outages
                (transformer_id, line_group, area, issue_type, start_at, created_by)
            VALUES (%s, %s, %s, %s, %s, %s)
            RETURNING id
            """,
            (transformer_id, line_group, transformer["area"], issue_type, failure_at, created_by),
        ).fetchone()
        outage_id = row["id"]

    affected = count_line_houses(connection, transformer_id, line_group, "off")
    connection.execute(
        "UPDATE outages SET affected_houses = %s WHERE id = %s",
        (affected, outage_id),
    )
    notification_ids = record_notifications(connection, outage_id, transformer_id, line_group, "outage")
    return outage_id, notification_ids


def restore_line_house(connection, house_id: str, transformer_id: str, line_group: str) -> tuple[list[int], int]:
    connection.execute(
        """
        UPDATE houses SET supply_status = 'on', failure_at = NULL, updated_at = NOW()
        WHERE house_id = %s
        """,
        (house_id,),
    )
    outage = connection.execute(
        """
        SELECT id FROM outages
        WHERE transformer_id = %s AND line_group = %s AND status <> 'resolved'
        ORDER BY created_at DESC LIMIT 1
        """,
        (transformer_id, line_group),
    ).fetchone()
    if not outage:
        return [], 0

    remaining = count_line_houses(connection, transformer_id, line_group, "off")
    connection.execute(
        "UPDATE outages SET affected_houses = %s WHERE id = %s",
        (remaining, outage["id"]),
    )
    if remaining:
        inserted_notifications = connection.execute(
            """
            INSERT INTO notification_events (outage_id, house_id, notification_type)
            SELECT %s, %s, 'restoration'
            WHERE EXISTS (
                SELECT 1 FROM notification_events
                WHERE outage_id = %s AND house_id = %s
                  AND notification_type = 'outage'
            )
            ON CONFLICT (outage_id, house_id, notification_type) DO NOTHING
            RETURNING id
            """,
            (outage["id"], house_id, outage["id"], house_id),
        ).fetchall()
    else:
        inserted_notifications = connection.execute(
            """
            INSERT INTO notification_events (outage_id, house_id, notification_type)
            SELECT outage_id, house_id, 'restoration'
            FROM notification_events
            WHERE outage_id = %s AND notification_type = 'outage'
            ON CONFLICT (outage_id, house_id, notification_type) DO NOTHING
            RETURNING id
            """,
            (outage["id"],),
        ).fetchall()
        connection.execute(
            """
            UPDATE houses SET supply_status = 'on', failure_at = NULL, updated_at = NOW()
            WHERE transformer_id = %s AND line_group = %s
            """,
            (transformer_id, line_group),
        )
        connection.execute(
            "UPDATE outages SET status = 'resolved', resolved_at = NOW() WHERE id = %s",
            (outage["id"],),
        )
    return [row["id"] for row in inserted_notifications], remaining


def schedule_notification_delivery(event_ids: list[int], kind: str) -> None:
    if not event_ids:
        return

    @after_this_request
    def deliver_after_commit(response):
        deliver_notification_events(event_ids, kind)
        return response


def dashboard_data(connection):
    outages = outage_rows(connection)
    active = [row for row in outages if row["status"] != "resolved"]
    total_affected = sum(row["affected_count"] for row in active)
    resolved_today = connection.execute(
        """
        SELECT COUNT(*)::INTEGER AS count FROM outages
        WHERE status = 'resolved' AND resolved_at >= date_trunc('day', NOW())
        """
    ).fetchone()["count"]
    registered_homes = connection.execute(
        "SELECT COUNT(*)::INTEGER AS count FROM houses"
    ).fetchone()["count"]
    recent = connection.execute(
        """
        SELECT id, area, issue_type, status, created_at
        FROM outages ORDER BY created_at DESC LIMIT 6
        """
    ).fetchall()
    for outage in outages:
        if outage["transformer_id"] and outage["line_group"]:
            registered_affected = count_line_houses(
                connection, outage["transformer_id"], outage["line_group"], "off"
            )
            if registered_affected:
                outage["affected_count"] = registered_affected
        if outage["affected_count"] == 0:
            outage["affected_count"] = outage["report_count"]
    active = [row for row in outages if row["status"] != "resolved"]
    total_affected = sum(row["affected_count"] for row in active)
    return {
        "summary": {
            "active_outages": len(active),
            "affected_houses": total_affected,
            "resolved_today": resolved_today,
            "registered_homes": registered_homes,
            "status": "active" if active else "stable",
        },
        "outages": outages,
        "activity": recent,
    }


@app.get("/")
def home():
    return send_from_directory(BASE_DIR, "index.html")


@app.get("/admin")
def admin_page():
    return send_from_directory(BASE_DIR, "admin.html")


@app.get("/styles.css")
def styles():
    return send_from_directory(BASE_DIR, "styles.css")


@app.get("/script.js")
def public_script():
    return send_from_directory(BASE_DIR, "script.js")


@app.get("/admin.js")
def admin_script():
    return send_from_directory(BASE_DIR, "admin.js")


@app.get("/health")
def health():
    ensure_schema()
    with get_connection() as connection:
        connection.execute("SELECT 1")
    return jsonify(status="ok")


@app.get("/api/dashboard")
def public_dashboard():
    with get_connection() as connection:
        data = dashboard_data(connection)
        data["outages"] = [
            {key: value for key, value in outage.items() if key != "description"}
            for outage in data["outages"]
        ]
        return jsonify(data)


@app.get("/api/options")
def public_options():
    with get_connection() as connection:
        transformers = connection.execute(
            "SELECT transformer_id, area FROM transformers ORDER BY transformer_id"
        ).fetchall()
        groups = connection.execute(
            """
            SELECT transformer_id, line_group
            FROM houses GROUP BY transformer_id, line_group
            ORDER BY transformer_id, line_group
            """
        ).fetchall()
        return jsonify(transformers=transformers, line_groups=groups)


@app.post("/api/reports")
def submit_report():
    try:
        text_value(request.form, "name", 100, required=False)
        mobile = parse_mobile(request.form.get("mobile"))
        supply_status = request.form.get("supply_status", "off").lower()
        if supply_status not in {"on", "off"}:
            raise ValueError("Power supply status must be ON or OFF.")
        house_identifier = text_value(request.form, "house_identifier", 100, required=False)
        if supply_status == "on" and not house_identifier:
            raise ValueError("Enter a registered House ID or Consumer ID to report restored power.")
        area = text_value(
            request.form,
            "area",
            150,
            required=supply_status == "off" and not house_identifier,
        )
        issue_type = text_value(request.form, "issue", 40, required=supply_status == "off")
        if issue_type and issue_type not in ALLOWED_ISSUES:
            raise ValueError("Choose a supported issue type.")
        start_at = (
            parse_datetime(request.form.get("time"), "Power failure time")
            if supply_status == "off"
            else datetime.now(timezone.utc)
        )
        text_value(request.form, "description", 1000, required=False)
        transformer_id = text_value(request.form, "transformer_id", 100, required=False)
        line_group = text_value(request.form, "line_group", 100, required=False)
        affected_houses = 1
        if supply_status == "off":
            affected = request.form.get("houses", "1")
            try:
                affected_houses = max(1, min(int(affected or "1"), 10000))
            except ValueError as error:
                raise ValueError("Affected houses must be a whole number.") from error
        parse_photo()
        if bool(transformer_id) != bool(line_group):
            raise ValueError("Select both a transformer and line group, or leave both blank.")
    except ValueError as error:
        return jsonify(error=str(error)), 400

    with get_connection() as connection:
        restoration_notification_ids = []
        if house_identifier:
            house = connection.execute(
                """
                SELECT h.house_id, h.consumer_id, h.transformer_id, h.line_group,
                       h.registered_mobile, t.area
                FROM houses h JOIN transformers t USING (transformer_id)
                WHERE h.house_id = %s OR h.consumer_id = %s
                LIMIT 1
                """,
                (house_identifier, house_identifier),
            ).fetchone()
            if (
                not house
                or re.sub(r"\D", "", mobile)
                != re.sub(r"\D", "", house["registered_mobile"])
            ):
                return jsonify(error="House/Consumer ID and registered mobile number do not match."), 400
            if transformer_id and transformer_id != house["transformer_id"]:
                return jsonify(error="That ID does not belong to the selected transformer."), 400
            if line_group and line_group != house["line_group"]:
                return jsonify(error="That ID does not belong to the selected line/group."), 400
            transformer_id = house["transformer_id"]
            line_group = house["line_group"]
            area = house["area"]

            if supply_status == "on":
                restoration_notification_ids, _remaining = restore_line_house(
                    connection, house["house_id"], transformer_id, line_group
                )
                schedule_notification_delivery(restoration_notification_ids, "restoration")
                return jsonify(message="Power status updated.", supply_status="on")

            connection.execute(
                """
                UPDATE houses SET supply_status = 'off', failure_at = %s, updated_at = NOW()
                WHERE house_id = %s
                """,
                (start_at, house["house_id"]),
            )
            _outage_id, notification_ids = create_line_outage(
                connection,
                transformer_id,
                line_group,
                "resident",
                start_at,
                issue_type or "Complete outage",
            )
            schedule_notification_delivery(notification_ids, "outage")

        if transformer_id:
            known = connection.execute(
                """
                SELECT 1 FROM houses
                WHERE transformer_id = %s AND line_group = %s LIMIT 1
                """,
                (transformer_id, line_group),
            ).fetchone()
            if not known:
                return jsonify(error="That transformer and line group are not registered."), 400
            existing = connection.execute(
                """
                SELECT id FROM outages
                WHERE transformer_id = %s AND line_group = %s AND status <> 'resolved'
                ORDER BY created_at DESC LIMIT 1
                """,
                (transformer_id, line_group),
            ).fetchone()
        else:
            existing = connection.execute(
                """
                SELECT id FROM outages
                WHERE transformer_id IS NULL AND area = %s AND status <> 'resolved'
                ORDER BY created_at DESC LIMIT 1
                """,
                (area,),
            ).fetchone()

        if existing:
            outage_id = existing["id"]
            connection.execute(
                """
                UPDATE outages
                SET affected_houses = GREATEST(affected_houses, %s)
                WHERE id = %s
                """,
                (affected_houses, outage_id),
            )
        else:
            row = connection.execute(
                """
                INSERT INTO outages
                    (transformer_id, line_group, area, issue_type, start_at,
                     affected_houses, created_by)
                VALUES (%s, %s, %s, %s, %s, %s, 'resident')
                RETURNING id
                """,
                (transformer_id or None, line_group or None, area, issue_type,
                 start_at, affected_houses),
            ).fetchone()
            outage_id = row["id"]

        if not house_identifier and transformer_id:
            notification_ids = record_notifications(
                connection, outage_id, transformer_id, line_group, "outage", only_off=False
            )
            schedule_notification_delivery(notification_ids, "outage")

        report = connection.execute(
            """
            INSERT INTO resident_reports
                (outage_id, reporter_name, reporter_mobile, issue_type, start_at,
                 affected_houses, description, photo_data, photo_mime)
            VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s)
            RETURNING id
            """,
            (outage_id, None, None, issue_type, start_at, affected_houses,
             "", None, None),
        ).fetchone()
        return jsonify(message="Outage report received.", supply_status="off", outage_id=outage_id,
                       report_id=report["id"]), 201


@app.post("/api/outages/<int:outage_id>/confirm")
def confirm_outage(outage_id: int):
    voter_identity = f"{request.remote_addr or 'unknown'}|{request.user_agent.string[:160]}"
    secret = app.config["SECRET_KEY"]
    if not secret:
        return jsonify(error="Application secret is not configured."), 503
    voter_hash = hmac.new(secret.encode(), voter_identity.encode(), hashlib.sha256).hexdigest()
    with get_connection() as connection:
        incident = connection.execute(
            "SELECT status FROM outages WHERE id = %s",
            (outage_id,),
        ).fetchone()
        if not incident or incident["status"] == "resolved":
            return jsonify(error="This outage is no longer active."), 404
        inserted = connection.execute(
            """
            INSERT INTO outage_confirmations (outage_id, voter_hash)
            VALUES (%s, %s) ON CONFLICT DO NOTHING RETURNING outage_id
            """,
            (outage_id, voter_hash),
        ).fetchone()
        count = connection.execute(
            "SELECT COUNT(*)::INTEGER AS count FROM outage_confirmations WHERE outage_id = %s",
            (outage_id,),
        ).fetchone()["count"]
    return jsonify(confirmed=bool(inserted), confirmation_count=count)


@app.post("/api/device/status")
def device_status():
    expected = os.environ.get("DEVICE_API_KEY", "")
    received = request.headers.get("X-Device-Key", "")
    if not expected or not hmac.compare_digest(expected, received):
        return jsonify(error="Device authentication failed."), 401
    data = request.get_json(silent=True)
    if not isinstance(data, dict):
        return jsonify(error="A JSON object is required."), 400
    try:
        house_id = text_value(data, "house_id", 100)
        transformer_id = text_value(data, "transformer_id", 100)
        line_group = text_value(data, "line_group", 100)
        status = text_value(data, "supply_status", 3).lower()
        if status not in {"on", "off"}:
            raise ValueError("Supply status must be ON or OFF.")
        failure_at = parse_datetime(data.get("failure_at"), "Failure time", default_now=True) if status == "off" else None
    except ValueError as error:
        return jsonify(error=str(error)), 400

    with get_connection() as connection:
        house = connection.execute(
            """
            SELECT transformer_id, line_group FROM houses WHERE house_id = %s
            """,
            (house_id,),
        ).fetchone()
        if not house:
            return jsonify(error="House ID is not registered."), 404
        if (house["transformer_id"], house["line_group"]) != (transformer_id, line_group):
            return jsonify(error="Transformer or line group does not match the registered house."), 400
        if status == "off":
            connection.execute(
                """
                UPDATE houses
                SET supply_status = %s, failure_at = %s, updated_at = NOW()
                WHERE house_id = %s
                """,
                (status, failure_at, house_id),
            )
            outage_id, notification_ids = create_line_outage(
                connection, transformer_id, line_group, "device", failure_at
            )
            affected = count_line_houses(connection, transformer_id, line_group, "off")
            schedule_notification_delivery(notification_ids, "outage")
            return jsonify(status="recorded", outage_id=outage_id, affected_houses=affected)
        restoration_notification_ids, remaining = restore_line_house(
            connection, house_id, transformer_id, line_group
        )
        schedule_notification_delivery(restoration_notification_ids, "restoration")
        return jsonify(status="recorded", remaining_houses_off=remaining)
    return jsonify(status="recorded")


@app.post("/api/admin/login")
def admin_login():
    data = request.get_json(silent=True)
    if not isinstance(data, dict):
        return jsonify(error="A JSON object is required."), 400
    username = data.get("username", "")
    password = data.get("password", "")
    configured_username = os.environ.get("ADMIN_USERNAME", "")
    configured_password = os.environ.get("ADMIN_PASSWORD", "")
    if not app.config["SECRET_KEY"] or not configured_username or not configured_password:
        return jsonify(error="Admin credentials and SECRET_KEY must be configured on the server."), 503
    username_ok = isinstance(username, str) and hmac.compare_digest(username, configured_username)
    password_ok = isinstance(password, str) and hmac.compare_digest(password, configured_password)
    if not (username_ok and password_ok):
        return jsonify(error="Incorrect username or password."), 401
    session.clear()
    session["admin_authenticated"] = True
    session.permanent = True
    return jsonify(signed_in=True)


@app.post("/api/admin/logout")
@require_admin
def admin_logout():
    session.clear()
    return jsonify(signed_out=True)


@app.get("/api/admin/overview")
@require_admin
def admin_overview():
    with get_connection() as connection:
        transformers = connection.execute(
            """
            SELECT t.transformer_id, t.area, t.created_at,
                   COUNT(h.house_id)::INTEGER AS house_count
            FROM transformers t LEFT JOIN houses h USING (transformer_id)
            GROUP BY t.transformer_id ORDER BY t.transformer_id
            """
        ).fetchall()
        houses = connection.execute(
            """
            SELECT house_id, consumer_id, transformer_id, line_group, registered_mobile,
                   supply_status, failure_at, updated_at
            FROM houses ORDER BY transformer_id, line_group, house_id
            """
        ).fetchall()
        outages = outage_rows(connection)
        reports = connection.execute(
            """
            SELECT r.id, r.outage_id, r.issue_type,
                   r.start_at, r.affected_houses,
                   r.review_status, r.created_at, o.area
            FROM resident_reports r JOIN outages o ON o.id = r.outage_id
            ORDER BY r.created_at DESC LIMIT 100
            """
        ).fetchall()
        notifications = connection.execute(
            """
            SELECT n.id, n.outage_id, n.house_id, n.notification_type, n.channel,
                   n.delivery_status, n.created_at
            FROM notification_events n ORDER BY n.created_at DESC LIMIT 100
            """
        ).fetchall()
        return jsonify(
            transformers=transformers,
            houses=houses,
            outages=outages,
            reports=reports,
            notifications=notifications,
            whatsapp_configured=whatsapp_configured(),
            whatsapp_settings_present=whatsapp_settings_present(),
            sms_configured=fast2sms_configured(),
            sms_settings_present=fast2sms_settings_present(),
        )


@app.post("/api/admin/transformers")
@require_admin
def add_transformer():
    data = request.get_json(silent=True)
    if not isinstance(data, dict):
        return jsonify(error="A JSON object is required."), 400
    try:
        transformer_id = text_value(data, "transformer_id", 100)
        area = text_value(data, "area", 150)
    except ValueError as error:
        return jsonify(error=str(error)), 400
    with get_connection() as connection:
        connection.execute(
            "INSERT INTO transformers (transformer_id, area) VALUES (%s, %s)",
            (transformer_id, area),
        )
    return jsonify(created=True), 201


@app.post("/api/admin/houses")
@require_admin
def add_house():
    data = request.get_json(silent=True)
    if not isinstance(data, dict):
        return jsonify(error="A JSON object is required."), 400
    try:
        house_id = text_value(data, "house_id", 100)
        consumer_id = text_value(data, "consumer_id", 100)
        transformer_id = text_value(data, "transformer_id", 100)
        line_group = text_value(data, "line_group", 100)
        mobile = parse_mobile(data.get("mobile"))
    except ValueError as error:
        return jsonify(error=str(error)), 400
    with get_connection() as connection:
        connection.execute(
            """
            INSERT INTO houses (house_id, consumer_id, transformer_id, line_group, registered_mobile)
            VALUES (%s, %s, %s, %s, %s)
            """,
            (house_id, consumer_id, transformer_id, line_group, mobile),
        )
    return jsonify(created=True), 201


@app.patch("/api/admin/houses/<path:house_id>/status")
@require_admin
def update_house_status(house_id: str):
    data = request.get_json(silent=True)
    if not isinstance(data, dict):
        return jsonify(error="A JSON object is required."), 400
    status = data.get("supply_status", "")
    if status not in {"on", "off"}:
        return jsonify(error="Supply status must be ON or OFF."), 400
    with get_connection() as connection:
        house = connection.execute(
            "SELECT transformer_id, line_group FROM houses WHERE house_id = %s",
            (house_id,),
        ).fetchone()
        if not house:
            return jsonify(error="House was not found."), 404
        failure_at = datetime.now(timezone.utc) if status == "off" else None
        if status == "off":
            connection.execute(
                """
                UPDATE houses SET supply_status = %s, failure_at = %s, updated_at = NOW()
                WHERE house_id = %s
                """,
                (status, failure_at, house_id),
            )
            outage_id, notification_ids = create_line_outage(
                connection, house["transformer_id"], house["line_group"], "admin", failure_at
            )
            affected = count_line_houses(
                connection, house["transformer_id"], house["line_group"], "off"
            )
            schedule_notification_delivery(notification_ids, "outage")
            return jsonify(updated=True, outage_id=outage_id, affected_houses=affected)
        restoration_notification_ids, remaining = restore_line_house(
            connection, house_id, house["transformer_id"], house["line_group"]
        )
        schedule_notification_delivery(restoration_notification_ids, "restoration")
        return jsonify(updated=True, remaining_houses_off=remaining)
    return jsonify(updated=True)


@app.patch("/api/admin/outages/<int:outage_id>")
@require_admin
def update_outage(outage_id: int):
    data = request.get_json(silent=True)
    if not isinstance(data, dict):
        return jsonify(error="A JSON object is required."), 400
    status = data.get("status")
    if status is not None and status not in ALLOWED_STATUSES:
        return jsonify(error="Choose a valid outage status."), 400
    estimated_restore = None
    if data.get("estimated_restore"):
        try:
            estimated_restore = parse_datetime(data["estimated_restore"], "Estimated restoration time")
        except ValueError as error:
            return jsonify(error=str(error)), 400
    with get_connection() as connection:
        outage = connection.execute(
            "SELECT * FROM outages WHERE id = %s",
            (outage_id,),
        ).fetchone()
        if not outage:
            return jsonify(error="Outage was not found."), 404
        new_transformer = data.get("transformer_id", outage["transformer_id"])
        new_line = data.get("line_group", outage["line_group"])
        if bool(new_transformer) != bool(new_line):
            return jsonify(error="Select both a transformer and line group, or leave both blank."), 400
        if new_transformer:
            known = connection.execute(
                """
                SELECT 1 FROM houses WHERE transformer_id = %s AND line_group = %s LIMIT 1
                """,
                (new_transformer, new_line),
            ).fetchone()
            if not known:
                return jsonify(error="That transformer and line group are not registered."), 400
        if status == "resolved":
            return jsonify(error="Use the restore action so affected-house notifications are recorded."), 400
        connection.execute(
            """
            UPDATE outages SET transformer_id = %s, line_group = %s,
                status = COALESCE(%s, status),
                estimated_restore = COALESCE(%s, estimated_restore)
            WHERE id = %s
            """,
            (new_transformer or None, new_line or None, status, estimated_restore, outage_id),
        )
    return jsonify(updated=True)


@app.post("/api/admin/outages/<int:outage_id>/resolve")
@require_admin
def resolve_outage(outage_id: int):
    with get_connection() as connection:
        outage = connection.execute(
            "SELECT transformer_id, line_group, status FROM outages WHERE id = %s",
            (outage_id,),
        ).fetchone()
        if not outage:
            return jsonify(error="Outage was not found."), 404
        if outage["status"] == "resolved":
            return jsonify(resolved=True, notifications=0)
        notification_ids = []
        if outage["transformer_id"] and outage["line_group"]:
            inserted_notifications = connection.execute(
                """
                INSERT INTO notification_events (outage_id, house_id, notification_type)
                SELECT n.outage_id, n.house_id, 'restoration'
                FROM notification_events n
                WHERE n.outage_id = %s AND n.notification_type = 'outage'
                ON CONFLICT (outage_id, house_id, notification_type) DO NOTHING
                RETURNING id
                """,
                (outage_id,),
            ).fetchall()
            notification_ids = [row["id"] for row in inserted_notifications]
            connection.execute(
                """
                UPDATE houses SET supply_status = 'on', failure_at = NULL, updated_at = NOW()
                WHERE transformer_id = %s AND line_group = %s
                """,
                (outage["transformer_id"], outage["line_group"]),
            )
        connection.execute(
            "UPDATE outages SET status = 'resolved', resolved_at = NOW() WHERE id = %s",
            (outage_id,),
        )
        if outage["transformer_id"] and outage["line_group"]:
            connection.execute(
                "UPDATE outages SET affected_houses = 0 WHERE id = %s",
                (outage_id,),
            )
    schedule_notification_delivery(notification_ids, "restoration")
    return jsonify(resolved=True, notifications=len(notification_ids))


@app.patch("/api/admin/reports/<int:report_id>")
@require_admin
def review_report(report_id: int):
    data = request.get_json(silent=True)
    if not isinstance(data, dict):
        return jsonify(error="A JSON object is required."), 400
    status = data.get("review_status")
    if status not in {"reviewed", "rejected"}:
        return jsonify(error="Choose reviewed or rejected."), 400
    with get_connection() as connection:
        result = connection.execute(
            "UPDATE resident_reports SET review_status = %s WHERE id = %s",
            (status, report_id),
        )
        if result.rowcount == 0:
            return jsonify(error="Report was not found."), 404
    return jsonify(updated=True)


@app.delete("/api/admin/reports/<int:report_id>")
@require_admin
def delete_report(report_id: int):
    with get_connection() as connection:
        result = connection.execute(
            "DELETE FROM resident_reports WHERE id = %s",
            (report_id,),
        )
        if result.rowcount == 0:
            return jsonify(error="Report was not found."), 404
    return jsonify(deleted=True)


@app.errorhandler(psycopg.Error)
def handle_database_error(error):
    logger.exception("Database request failed: %s", error)
    return jsonify(error="The database request failed. Please try again."), 503


@app.errorhandler(psycopg.errors.UniqueViolation)
def handle_duplicate_record(_error):
    return jsonify(error="A record with that ID or consumer ID already exists."), 409


@app.errorhandler(psycopg.errors.ForeignKeyViolation)
def handle_missing_parent(_error):
    return jsonify(error="The selected transformer does not exist."), 400


@app.errorhandler(sqlite3.IntegrityError)
def handle_sqlite_integrity_error(error):
    message = str(error).lower()
    if "unique constraint failed" in message:
        return jsonify(error="A record with that ID or consumer ID already exists."), 409
    if "foreign key constraint failed" in message:
        return jsonify(error="The selected transformer or house does not exist."), 400
    return jsonify(error="The local demo database rejected this record."), 400


@app.errorhandler(sqlite3.Error)
def handle_sqlite_error(error):
    logger.exception("Local demo database request failed: %s", error)
    return jsonify(error="The local demo database request failed. Please try again."), 503


@app.errorhandler(413)
def upload_too_large(_error):
    return jsonify(error="Upload is too large. Photos must be 3 MB or smaller."), 413


@app.errorhandler(RuntimeError)
def handle_configuration_error(error):
    logger.error("Application configuration error: %s", error)
    return jsonify(error="The service is not configured correctly. Check the server environment."), 503


@app.errorhandler(500)
def handle_server_error(error):
    logger.exception("Unhandled server error: %s", error)
    return jsonify(error="The server could not complete the request."), 500


if __name__ == "__main__":
    if not os.environ.get("DATABASE_URL", "").strip():
        os.environ["POWERCONNECT_LOCAL_DEMO"] = "1"
        if not app.config["SECRET_KEY"]:
            app.config["SECRET_KEY"] = secrets.token_urlsafe(32)
        if not os.environ.get("ADMIN_USERNAME"):
            os.environ["ADMIN_USERNAME"] = "demo"
        if not os.environ.get("ADMIN_PASSWORD"):
            os.environ["ADMIN_PASSWORD"] = secrets.token_urlsafe(12)
            print(
                "Local demo admin credentials: "
                f"{os.environ['ADMIN_USERNAME']} / {os.environ['ADMIN_PASSWORD']}"
            )
    elif not app.config["SECRET_KEY"]:
        raise SystemExit("Set SECRET_KEY before starting the app.")
    app.run(host="127.0.0.1", port=int(os.environ.get("PORT", "5000")), debug=False)
