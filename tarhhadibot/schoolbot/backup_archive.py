import hashlib
import hmac
import json
import os
import re
import subprocess
from datetime import date, datetime, time
from pathlib import Path

from sqlalchemy import Date, DateTime, Time, delete, insert, select

from .models import Base, Setting


SUFFIX = ".schoolbackup.age"
EXCLUDED = {"inbox", "outbox", "conversations", "photo_panels"}
PROTECTED_KEYS = ("admin:", "admin_chat:", "backup_confirmed:", "backup_reminded:", "wallet:")
MAX_PLAINTEXT = 32 * 1024 * 1024


class ArchiveError(ValueError):
    pass


def age_call(command, content=None):
    try:
        return subprocess.run(command, input=content, capture_output=True, check=True, timeout=60).stdout
    except (OSError, subprocess.SubprocessError) as error:
        raise ArchiveError("آماده‌سازی فایل بک‌آپ ناموفق بود؛ فایل یا تنظیمات سرور را بررسی کنید.") from error


def signing_key(config):
    identity = Path(config.backup_identity_file).expanduser()
    try:
        if not identity.exists():
            identity.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
            generated = age_call(["age-keygen"])
            try:
                with os.fdopen(os.open(identity, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600), "wb") as output:
                    output.write(generated)
            except FileExistsError:
                pass
        secret = identity.read_bytes()
    except OSError as error:
        raise ArchiveError("کلید بک‌آپ روی سرور قابل ذخیره یا خواندن نیست.") from error
    recipient = re.search(rb"^# public key: (age1[0-9a-z]+)\s*$", secret, re.MULTILINE)
    if not recipient:
        raise ArchiveError("کلید بک‌آپ روی سرور معتبر نیست.")
    return identity, recipient[1].decode("ascii"), hashlib.sha256(b"schoolbot-backup-v1\0" + secret).digest()


def protected(key):
    return key in {"admin_chat_id", "poll_offset", "schema_version"} or key.startswith(PROTECTED_KEYS)


def tables():
    return [table for table in Base.metadata.sorted_tables if table.name not in EXCLUDED]


def encode_date(value):
    if isinstance(value, (datetime, date, time)):
        return value.isoformat()
    raise TypeError


def snapshot_archive(session, config):
    _, recipient, key = signing_key(config)
    def read_tables(connection):
        return {table.name: [dict(row) for row in connection.execute(select(table)).mappings()
                             if table.name != "settings" or not row["key"].startswith("wallet:")]
                for table in tables()}

    if session.get_bind().dialect.name == "postgresql":
        with session.get_bind().connect().execution_options(isolation_level="REPEATABLE READ") as connection:
            with connection.begin():
                payload = read_tables(connection)
    else:
        payload = read_tables(session.connection())
    content = json.dumps({"version": 1, "tables": payload}, default=encode_date, ensure_ascii=False).encode("utf8")
    if len(content) > MAX_PLAINTEXT:
        raise ArchiveError("حجم اطلاعات از سقف بک‌آپ در بات بیشتر است.")
    envelope = hmac.digest(key, content, "sha256") + content
    encrypted = age_call(["age", "--encrypt", "--recipient", recipient], envelope)
    if not 0 < len(encrypted) <= config.backup_max_file_bytes:
        raise ArchiveError("حجم فایل از سقف ارسال بات بیشتر است؛ بک‌آپ را مستقیم از سرور بگیرید.")
    return encrypted


def archive_rows(config, encrypted):
    if not 0 < len(encrypted) <= config.backup_max_file_bytes or not encrypted.startswith(b"age-encryption.org/v1\n"):
        raise ArchiveError("فقط فایل بک‌آپ معتبر و ساخته‌شده توسط همین بات پذیرفته می‌شود.")
    identity, _, key = signing_key(config)
    envelope = age_call(["age", "--decrypt", "--identity", str(identity)], encrypted)
    signature, content = envelope[:32], envelope[32:]
    if len(content) > MAX_PLAINTEXT or not hmac.compare_digest(signature, hmac.digest(key, content, "sha256")):
        raise ArchiveError("اصالت بک‌آپ تأیید نشد.")
    try:
        archive = json.loads(content)
        records = archive["tables"]
        known = {table.name: table for table in tables()}
        for name in ("fees", "bills", "roll_delegates", "photo_topics", "school_photos"):
            records.setdefault(name, [])
        if archive["version"] != 1 or set(records) != set(known):
            raise ValueError
        for table_name, rows in records.items():
            table = known[table_name]
            if not isinstance(rows, list):
                raise ValueError
            for row in rows:
                if not isinstance(row, dict):
                    raise ValueError
                if table_name in ("discounts", "global_discounts"):
                    row.setdefault("first_sent_at", None)
                if set(row) != set(table.columns.keys()):
                    raise ValueError
                for column in table.columns:
                    value = row[column.name]
                    if value is not None:
                        for column_type, parser in ((DateTime, datetime), (Date, date), (Time, time)):
                            if isinstance(column.type, column_type):
                                row[column.name] = parser.fromisoformat(value)
                                break
        return records
    except (AttributeError, ValueError, TypeError, KeyError) as error:
        raise ArchiveError("ساختار داده‌های بک‌آپ با این نسخهٔ بات سازگار نیست.") from error


def apply_archive(session, records):
    ordered = [table for table in tables() if table.name in records]
    existing = {entry.key: entry.value for entry in session.scalars(select(Setting)) if protected(entry.key)}
    with session.begin_nested():
        for table in reversed(ordered):
            session.execute(delete(table))
        for table in ordered:
            rows = records[table.name]
            if table.name == "settings":
                rows = [row for row in rows if not protected(row["key"])]
                rows.extend({"key": key, "value": value} for key, value in existing.items())
            if rows:
                session.execute(insert(table), rows)
            if session.bind.dialect.name == "postgresql":
                for column in table.primary_key:
                    sequence = session.connection().exec_driver_sql(
                        "SELECT pg_get_serial_sequence(%s, %s)", (table.name, column.name),
                    ).scalar()
                    if sequence is not None:
                        maximum = max((row[column.name] for row in rows), default=0)
                        session.connection().exec_driver_sql("SELECT setval(%s, %s, %s)",
                                                             (sequence, max(1, maximum), maximum > 0))
        session.expire_all()
