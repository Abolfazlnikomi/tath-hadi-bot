import base64
import hashlib
import os
import tempfile
from datetime import datetime
from pathlib import Path
from secrets import token_hex
from zoneinfo import ZoneInfo

import jdatetime
from sqlalchemy import select, update
from sqlalchemy.exc import SQLAlchemyError

from .api import BaleError
from .backup_archive import SUFFIX, ArchiveError, apply_archive, archive_rows, snapshot_archive
from .models import Conversation, Outbox, Setting, utcnow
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


def backup_menu_payload(config, chat_id, period, due, user_id=None):
    lines = [
        f"💾 پشتیبان‌گیری | ماه شمسی {period}",
        ("برای باز شدن پنل، بعد از ذخیرهٔ بک‌آپ روی سیستم خودتان «بک‌آپ گرفتم» را بزنید."
         if due else "در هر زمان می‌توانید از پایگاه داده نسخهٔ پشتیبان بگیرید."),
    ]
    rows = [[("دریافت فایل بک‌آپ", "bk:download")]]
    if user_id == config.admin_id:
        rows.append([("بازیابی بک‌آپ", "bk:restore")])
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
            session.add(Outbox(method="sendMessage", payload=backup_menu_payload(config, chat_id, period, True, user_id),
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


def backup_document(session, config, chat_id):
    try:
        content = snapshot_archive(session, config)
    except (ArchiveError, SQLAlchemyError) as error:
        raise BackupError(str(error) if isinstance(error, ArchiveError) else "خواندن اطلاعات برای بک‌آپ ناموفق بود.") from error
    timestamp = datetime.now(TEHRAN).strftime("%Y%m%d-%H%M%S")
    return {
        "chat_id": chat_id,
        "caption": "بک‌آپ کامل پایگاه داده (رمزگذاری‌شده). فایل را روی سیستم خود ذخیره و سپس دریافت را تأیید کنید.",
        "_file": {"name": f"school-backup-{timestamp}{SUFFIX}", "content_type": "application/octet-stream",
                  "content": base64.b64encode(content).decode("ascii")},
    }


class BackupMixin:
    def backup_gate(self, session, chat_id, user_id, state, *, callback=None, text=None, document=None):
        period = backup_period()
        due = backup_due(session, self.config, user_id, period)
        if callback and callback.startswith("bk:"):
            parts = callback.split(":")
            action = parts[1]
            if action == "download" and len(parts) == 2:
                self.backup_request(session, chat_id, user_id)
            elif action == "restore" and len(parts) == 2 and user_id == self.config.admin_id:
                self.set_state(state, mode="backup_upload")
                self.say(session, chat_id, f"فایل {SUFFIX} را همین‌جا ارسال کنید. برای انصراف «لغو» بفرستید.")
            elif (action == "apply" and user_id == self.config.admin_id and len(parts) == 3
                  and state.data.get("mode") == "backup_restore" and parts[2] == state.data["nonce"]):
                self.backup_restore(session, chat_id, user_id, state)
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
                if state.data.get("mode", "").startswith("backup_"):
                    self.set_state(state)
                self.queue(session, "sendMessage", backup_menu_payload(self.config, chat_id, period, due, user_id))
            return True
        if text in (BACKUP_BUTTON, "/backup"):
            self.set_state(state)
            self.backup_request(session, chat_id, user_id)
            self.queue(session, "sendMessage", backup_menu_payload(self.config, chat_id, period, due, user_id))
            return True
        if user_id == self.config.admin_id and state.data.get("mode") in ("backup_upload", "backup_restore"):
            if text in ("لغو", "/cancel", "/start", "منوی اصلی"):
                self.set_state(state)
                self.queue(session, "sendMessage", backup_menu_payload(self.config, chat_id, period, due, user_id))
            elif state.data["mode"] == "backup_upload" and isinstance(document, dict):
                self.backup_preview(session, chat_id, state, document)
            else:
                self.say(session, chat_id, f"فایل {SUFFIX} را بفرستید یا از دکمهٔ تأیید و لغو استفاده کنید.")
            return True
        if due:
            self.queue(session, "sendMessage", backup_menu_payload(self.config, chat_id, period, due, user_id))
            return True
        return False

    def backup_request(self, session, chat_id, user_id):
        if session.scalar(select(Outbox.id).where(
            Outbox.method == BACKUP_METHOD, Outbox.status == "pending",
            Outbox.dedupe_key.startswith(f"backupfile:{user_id}:"),
        ).limit(1)) is not None:
            self.say(session, chat_id, "یک درخواست بک‌آپ برای شما در صف است.")
            return
        session.add(Outbox(method=BACKUP_METHOD, payload={"chat_id": chat_id}, dedupe_key=f"backupfile:{user_id}:{token_hex(12)}"))
        self.audit(session, user_id, "backup_requested")
        self.say(session, chat_id, "درخواست ساخت بک‌آپ ثبت شد. پس از دریافت فایل، آن را روی سیستم خود ذخیره کنید.")

    def backup_preview(self, session, chat_id, state, document):
        try:
            content = self.api.download_document(document, SUFFIX, self.config.backup_max_file_bytes)
            records = archive_rows(self.config, content)
        except (BaleError, ValueError):
            self.say(session, chat_id, "فایل معتبر نیست یا دریافت نشد. فایل بک‌آپ ساخته‌شده توسط همین بات را دوباره بفرستید.")
            return
        nonce = token_hex(8)
        self.set_state(state, mode="backup_restore", nonce=nonce, digest=hashlib.sha256(content).hexdigest(),
                       document={key: document[key] for key in ("file_id", "file_name", "file_size") if key in document})
        self.say(session, chat_id, f"فایل معتبر است: {len(records['classrooms'])} کلاس و "
                 f"{len(records['students'])} دانش‌آموز. بازیابی، داده‌های فعلی را با محتوای فایل جایگزین می‌کند.",
                 backup_markup([[("تأیید جایگزینی داده‌ها", f"bk:apply:{nonce}"), ("لغو", "bk:menu")]]))

    def backup_restore(self, session, chat_id, user_id, state):
        data = state.data
        self.set_state(state)
        try:
            content = self.api.download_document(data["document"], SUFFIX, self.config.backup_max_file_bytes)
            if hashlib.sha256(content).hexdigest() != data["digest"]:
                raise ArchiveError("فایل از زمان پیش‌نمایش تغییر کرده است.")
            records = archive_rows(self.config, content)
            fallback = snapshot_archive(session, self.config)
            folder = Path(self.config.backup_identity_file).expanduser().parent
            with tempfile.NamedTemporaryFile(dir=folder, prefix="restore-", delete=False) as output:
                temporary = Path(output.name)
                output.write(fallback)
            try:
                os.replace(temporary, folder / f"before-restore{SUFFIX}")
            finally:
                temporary.unlink(missing_ok=True)
            apply_archive(session, records)
        except (BaleError, ValueError, SQLAlchemyError, OSError):
            self.say(session, chat_id, "بازیابی انجام نشد؛ داده‌های فعلی حفظ شدند. فایل را دوباره بررسی و ارسال کنید.")
            return
        session.execute(update(Conversation).values(data={}))
        session.execute(update(Outbox).where(Outbox.status == "pending",
                                             Outbox.method != "answerCallbackQuery",
                                             ~Outbox.dedupe_key.startswith("backupnotice:") | Outbox.dedupe_key.is_(None))
                        .values(status="expired", payload={}))
        self.audit(session, user_id, "backup_restored", tables=len(records))
        self.say(session, chat_id, "بازیابی انجام شد. نسخهٔ قبل از بازیابی هم به‌صورت رمزگذاری‌شده روی سرور نگه داشته شد.")
