import base64
import os
import re
import subprocess
import tempfile
from datetime import datetime
from secrets import token_hex
from zoneinfo import ZoneInfo

import jdatetime
from sqlalchemy import select
from sqlalchemy.engine import make_url

from .models import Outbox, Setting, utcnow
from .preferences import is_admin, save_setting


BACKUP_BUTTON = "💾 بک آپ گیری"
BACKUP_METHOD = "backup_snapshot"
TEHRAN = ZoneInfo("Asia/Tehran")


class BackupError(ValueError):
    pass


def backup_period(now=None):
    local = (now or utcnow()).astimezone(TEHRAN)
    return jdatetime.date.fromgregorian(date=local.date()).strftime("%Y-%m")


def backup_due(session, config, user_id, period):
    confirmed = session.get(Setting, f"backup_confirmed:{user_id}") if config.backup_required else None
    return config.backup_required and (confirmed is None or confirmed.value != period)


def backup_markup(rows):
    return {"inline_keyboard": [[{"text": label, "callback_data": data} for label, data in row] for row in rows]}


def backup_menu_payload(config, chat_id, period, due):
    lines = [
        f"💾 پشتیبان‌گیری | ماه شمسی {period}",
        ("برای باز شدن پنل، بعد از ذخیرهٔ بک‌آپ روی سیستم خودتان «بک‌آپ گرفتم» را بزنید."
         if due else "در هر زمان می‌توانید از پایگاه داده نسخهٔ پشتیبان بگیرید."),
    ]
    rows = []
    if config.backup_age_recipient:
        rows.append([("دریافت فایل بک‌آپ رمزگذاری‌شده", "bk:download")])
    else:
        lines.append("ارسال فایل از بات هنوز تنظیم نشده است. ابتدا از سرور نسخه بگیرید یا از مسئول سرور بخواهید ارسال امن را فعال کند.")
    if due:
        rows.append([("بک‌آپ گرفتم", f"bk:ack:{period}")])
    payload = {"chat_id": chat_id, "text": "\n".join(lines)}
    if rows:
        payload["reply_markup"] = backup_markup(rows)
    return payload


def schedule_backup_reminders(session, config, now=None):
    if not config.backup_required:
        return
    period = backup_period(now)
    admins = {config.admin_id}
    admins.update(int(key.split(":")[1]) for key in session.scalars(
        select(Setting.key).where(Setting.key.startswith("admin:"))
    ))
    for user_id in admins:
        if not backup_due(session, config, user_id, period):
            continue
        marker = f"backup_reminded:{user_id}"
        reminded = session.get(Setting, marker)
        if reminded is not None and reminded.value == period:
            continue
        destination = session.get(Setting, f"admin_chat:{user_id}")
        if destination is None and user_id == config.admin_id:
            destination = session.get(Setting, "admin_chat_id")
        chat_id = int(destination.value) if destination else user_id
        key = f"backupnotice:{user_id}:{period}"
        if session.scalar(select(Outbox.id).where(Outbox.dedupe_key == key)) is None:
            session.add(Outbox(method="sendMessage", payload=backup_menu_payload(config, chat_id, period, True),
                               dedupe_key=key))
        save_setting(session, marker, period)


def valid_backup_delivery(session, config, message):
    kind, user_id, value = message.dedupe_key.split(":")
    user_id = int(user_id)
    if not is_admin(session, user_id, config.admin_id):
        return False
    if kind == "backupnotice":
        return value == backup_period() and backup_due(session, config, user_id, value)
    return True


def dump_environment(database_url, source_env):
    url = make_url(database_url)
    if url.get_backend_name() != "postgresql" or not url.database:
        raise BackupError("دریافت نسخهٔ کامل فقط برای پایگاه دادهٔ PostgreSQL در دسترس است.")
    env = {key: value for key, value in source_env.items()
           if not key.startswith("PG") and key not in {"BALE_BOT_TOKEN", "DATABASE_URL", "LOCAL_DATABASE_URL",
                                                       "MAIN_DATABASE_URL", "POSTGRES_PASSWORD"}}
    connection = {"PGDATABASE": url.database, "PGHOST": url.host, "PGPORT": url.port, "PGUSER": url.username,
                  "PGPASSWORD": url.password, "PGCONNECT_TIMEOUT": 10}
    for option, variable in {"host": "PGHOST", "port": "PGPORT", "sslmode": "PGSSLMODE",
                             "sslrootcert": "PGSSLROOTCERT", "sslcert": "PGSSLCERT", "sslkey": "PGSSLKEY",
                             "channel_binding": "PGCHANNELBINDING", "hostaddr": "PGHOSTADDR",
                             "connect_timeout": "PGCONNECT_TIMEOUT", "service": "PGSERVICE",
                             "target_session_attrs": "PGTARGETSESSIONATTRS"}.items():
        if option in url.query:
            value = url.query[option]
            connection[variable] = ",".join(value) if isinstance(value, tuple) else value
    env.update({key: str(value) for key, value in connection.items() if value is not None})
    return env


def encrypted_dump(config):
    recipient = config.backup_age_recipient
    if not re.fullmatch(r"age1[023456789acdefghjklmnpqrstuvwxyz]{58}", recipient):
        raise BackupError("کلید عمومی پشتیبان‌گیری روی سرور تنظیم نشده یا نامعتبر است.")
    env = dump_environment(config.database_url, os.environ)
    try:
        with tempfile.TemporaryFile() as encrypted:
            with subprocess.Popen(["pg_dump", "--no-password", "--format=custom", "--lock-wait-timeout=10000"], env=env,
                                  stdout=subprocess.PIPE, stderr=subprocess.DEVNULL) as dump:
                try:
                    subprocess.run(["age", "--encrypt", "--recipient", recipient], stdin=dump.stdout,
                                   stdout=encrypted, stderr=subprocess.DEVNULL, check=True, timeout=120,
                                   env={key: value for key, value in env.items() if not key.startswith("PG")})
                    dump.stdout.close()
                    if dump.wait(timeout=5) != 0:
                        raise BackupError("تهیهٔ بک‌آپ از پایگاه داده ناموفق بود؛ اتصال و نسخهٔ pg_dump را بررسی کنید.")
                finally:
                    if dump.poll() is None:
                        dump.kill()
            if not 0 < encrypted.tell() <= config.backup_max_file_bytes:
                raise BackupError("حجم فایل از سقف ارسال بات بیشتر است؛ بک‌آپ را مستقیم از سرور دریافت کنید.")
            encrypted.seek(0)
            return encrypted.read()
    except FileNotFoundError:
        raise BackupError("ابزارهای pg_dump و age روی سرور در دسترس نیستند.") from None
    except (OSError, subprocess.SubprocessError):
        raise BackupError("ساخت فایل رمزگذاری‌شده ناموفق بود؛ از مسئول سرور بخواهید تنظیمات را بررسی کند.") from None


def backup_document(config, chat_id):
    content = encrypted_dump(config)
    timestamp = datetime.now(TEHRAN).strftime("%Y%m%d-%H%M%S")
    return {
        "chat_id": chat_id,
        "caption": "بک‌آپ کامل پایگاه داده (رمزگذاری‌شده). فایل را روی سیستم خود ذخیره و سپس دریافت را تأیید کنید.",
        "_file": {"name": f"school-backup-{timestamp}.dump.age", "content_type": "application/octet-stream",
                  "content": base64.b64encode(content).decode("ascii")},
    }


class BackupMixin:
    def backup_gate(self, session, chat_id, user_id, state, *, callback=None, text=None):
        period = backup_period()
        due = backup_due(session, self.config, user_id, period)
        if callback and callback.startswith("bk:"):
            parts = callback.split(":")
            action = parts[1]
            if action == "download" and len(parts) == 2:
                self.backup_request(session, chat_id, user_id)
            elif action == "ack" and parts == ["bk", "ack", period] and due:
                nonce = token_hex(8)
                self.set_state(state, mode="backup_ack", period=period, nonce=nonce)
                self.say(session, chat_id, "فایل کامل بک‌آپ را روی سیستم خود ذخیره کرده‌اید؟ بک‌آپ تهیه‌شده از سرور هم قابل تأیید است.",
                         backup_markup([[("تأیید و باز کردن پنل", f"bk:confirm:{period}:{nonce}"), ("بازگشت", "bk:menu")]]))
            elif (action == "confirm" and due and state.data.get("mode") == "backup_ack"
                  and state.data.get("period") == period and parts == ["bk", "confirm", period, state.data.get("nonce")]):
                save_setting(session, f"backup_confirmed:{user_id}", period)
                self.set_state(state)
                self.audit(session, user_id, "backup_confirmed", period=period)
                self.say(session, chat_id, "تأیید بک‌آپ ثبت شد؛ پنل ادمین باز است.", self.menu(session, True, user_id))
            else:
                if state.data.get("mode") == "backup_ack":
                    self.set_state(state)
                self.queue(session, "sendMessage", backup_menu_payload(self.config, chat_id, period, due))
            return True
        if due or text in (BACKUP_BUTTON, "/backup"):
            self.queue(session, "sendMessage", backup_menu_payload(self.config, chat_id, period, due))
            return True
        return False

    def backup_request(self, session, chat_id, user_id):
        if not self.config.backup_age_recipient:
            self.say(session, chat_id, "ارسال از بات تنظیم نشده است؛ نسخه را مستقیم از سرور دریافت کنید.")
            return
        if session.scalar(select(Outbox.id).where(
            Outbox.method == BACKUP_METHOD, Outbox.status == "pending",
            Outbox.dedupe_key.startswith(f"backupfile:{user_id}:"),
        ).limit(1)) is not None:
            self.say(session, chat_id, "یک درخواست بک‌آپ برای شما در صف است.")
            return
        session.add(Outbox(method=BACKUP_METHOD, payload={"chat_id": chat_id}, dedupe_key=f"backupfile:{user_id}:{token_hex(12)}"))
        self.audit(session, user_id, "backup_requested")
        self.say(session, chat_id, "درخواست ساخت بک‌آپ ثبت شد. پس از دریافت فایل، آن را روی سیستم خود ذخیره کنید.")
