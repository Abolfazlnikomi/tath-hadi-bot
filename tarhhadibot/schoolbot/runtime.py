import logging
import signal
import time
from datetime import timedelta
from traceback import extract_tb

from sqlalchemy import String, cast, create_engine, func, inspect, or_, select, text
from sqlalchemy.orm import sessionmaker

from .api import BaleAPI, BaleError
from .backups import BACKUP_METHOD, BackupError, backup_document, schedule_backup_reminders, valid_backup_delivery
from .bot import Bot
from .payments import valid_bill_notice, cipher
from .coins import coin_delivery_payload, deliver_coin_gif
from .photos import valid_media
from .config import Config
from .consultation_models import migrate_consultation_bookings
from .consultations import valid_consultation_delivery, valid_consultation_notice
from .education_access import valid_education_delivery
from .features import enabled
from .meetings import schedule_reminders, unanswered_invitation, valid_delivery, valid_family_delivery
from .models import Base, Conversation, Inbox, LoginThrottle, Meeting, MeetingInvite, Outbox, Setting, Student, utcnow
from .parent_meetings import has_parent_answer, parent_delivery_stage, schedule_parent_meetings
from .parent_meeting_models import MentorMeetingStage, ParentMeeting, migrate_mentor_meeting_history
from .preferences import is_admin
from .reminders import valid_reminder_delivery
from .service import discount_delivery_records
from .surveys import valid_survey_delivery


logger = logging.getLogger("schoolbot")
SCHEMA_VERSION = "2"


def error_location(error):
    for frame in reversed(extract_tb(error.__traceback__)):
        path = frame.filename.replace("\\", "/")
        if "/schoolbot/" in path:
            return f"{type(error).__name__} at {path.rsplit('/', 1)[-1]}:{frame.lineno}"
    return type(error).__name__


class Runner:
    def __init__(self, config, api=None, engine=None):
        self.config = config
        self.engine = engine or create_engine(config.database_url, pool_pre_ping=True)
        self.sessions = sessionmaker(self.engine, expire_on_commit=False)
        self.api = api or BaleAPI(config)
        self.bot = Bot(config, self.api)
        self.stopping = False
        self.lock_connection = None

    def initialize(self):
        if self.engine.dialect.name == "postgresql":
            self.lock_connection = self.engine.connect()
            acquired = self.lock_connection.scalar(text("SELECT pg_try_advisory_lock(1891614962)"))
            self.lock_connection.commit()
            if not acquired:
                self.lock_connection.close()
                self.lock_connection = None
                raise RuntimeError("یک نمونه دیگر ربات به این پایگاه داده متصل است.")
        with self.engine.begin() as connection:
            Base.metadata.create_all(connection)
            migrate_consultation_bookings(connection)
            existing = {column["name"] for column in inspect(connection).get_columns("classrooms")}
            for column in ("instructor", "location", "schedule"):
                if column not in existing:
                    connection.exec_driver_sql(f"ALTER TABLE classrooms ADD COLUMN {column} VARCHAR(200)")
            student_columns = {column["name"] for column in inspect(connection).get_columns("students")}
            for column in ("father_phone", "mother_phone"):
                if column not in student_columns:
                    connection.exec_driver_sql(f"ALTER TABLE students ADD COLUMN {column} VARCHAR(20)")
            for column, length in (("grade", 40), ("school", 200)):
                if column not in student_columns:
                    connection.exec_driver_sql(f"ALTER TABLE students ADD COLUMN {column} VARCHAR({length})")
            meeting_columns = {column["name"] for column in inspect(connection).get_columns("meetings")}
            if "revision" not in meeting_columns:
                connection.exec_driver_sql("ALTER TABLE meetings ADD COLUMN revision INTEGER NOT NULL DEFAULT 1")
            if "cancelled" not in meeting_columns:
                connection.exec_driver_sql("ALTER TABLE meetings ADD COLUMN cancelled BOOLEAN NOT NULL DEFAULT FALSE")
            for table in ("meeting_invites", "parent_meeting_stages", "mentor_meeting_stages"):
                if "response_reason" not in {column["name"] for column in inspect(connection).get_columns(table)}:
                    connection.exec_driver_sql(f"ALTER TABLE {table} ADD COLUMN response_reason VARCHAR(600)")
            migrate_mentor_meeting_history(connection)
            award_columns = {column["name"] for column in inspect(connection).get_columns("coin_awards")}
            if "negative" not in award_columns:
                connection.exec_driver_sql("ALTER TABLE coin_awards ADD COLUMN negative BOOLEAN NOT NULL DEFAULT FALSE")
            if "reason" not in award_columns:
                connection.exec_driver_sql("ALTER TABLE coin_awards ADD COLUMN reason VARCHAR(600)")
            if "revoked" not in award_columns:
                connection.exec_driver_sql("ALTER TABLE coin_awards ADD COLUMN revoked BOOLEAN NOT NULL DEFAULT FALSE")
            if "negative" not in {column["name"] for column in inspect(connection).get_columns("coin_categories")}:
                connection.exec_driver_sql("ALTER TABLE coin_categories ADD COLUMN negative BOOLEAN NOT NULL DEFAULT FALSE")
            attendance_columns = {column["name"] for column in inspect(connection).get_columns("attendance")}
            timestamp = "TIMESTAMP WITH TIME ZONE" if self.engine.dialect.name == "postgresql" else "DATETIME"
            if "absence_marked_at" not in attendance_columns:
                connection.exec_driver_sql(f"ALTER TABLE attendance ADD COLUMN absence_marked_at {timestamp}")
            for table in ("discounts", "global_discounts"):
                if "first_sent_at" not in {column["name"] for column in inspect(connection).get_columns(table)}:
                    connection.exec_driver_sql(f"ALTER TABLE {table} ADD COLUMN first_sent_at {timestamp}")
            if "late_seconds" not in attendance_columns:
                connection.exec_driver_sql("ALTER TABLE attendance ADD COLUMN late_seconds INTEGER")
            mentor_columns = {column["name"] for column in inspect(connection).get_columns("mentors")}
            if "attendance_only" not in mentor_columns:
                connection.exec_driver_sql("ALTER TABLE mentors ADD COLUMN attendance_only BOOLEAN NOT NULL DEFAULT FALSE")
            if "first_login_at" not in mentor_columns:
                connection.exec_driver_sql(f"ALTER TABLE mentors ADD COLUMN first_login_at {timestamp}")
            registration_columns = {column["name"] for column in inspect(connection).get_columns("mentor_registrations")}
            if "full_access" not in registration_columns:
                connection.exec_driver_sql("ALTER TABLE mentor_registrations ADD COLUMN full_access BOOLEAN NOT NULL DEFAULT FALSE")
            with self.sessions(bind=connection) as session, session.begin():
                version = session.get(Setting, "schema_version")
                if version is None:
                    session.add(Setting(key="schema_version", value=SCHEMA_VERSION))
                elif version.value == "1":
                    version.value = SCHEMA_VERSION
                if session.get(Setting, "contacts") is None:
                    session.add(Setting(key="contacts", value=self.config.contact_text))

    def ingest(self, updates):
        if not isinstance(updates, list):
            raise BaleError(502)
        received = {}
        invalid = 0
        for update in updates:
            identifier = update.get("update_id") if isinstance(update, dict) else None
            if type(identifier) is not int or not 0 <= identifier < 2 ** 63 - 1:
                invalid += 1
            else:
                received.setdefault(identifier, update)
        if invalid:
            logger.warning("Ignored %s malformed incoming updates; payload withheld", invalid)
            if not received:
                raise BaleError(502)
        with self.sessions.begin() as session:
            cursor = session.get(Setting, "poll_offset")
            offset = int(cursor.value) if cursor else 0
            for identifier, update in received.items():
                if identifier >= offset and session.get(Inbox, identifier) is None:
                    msg = update.get("message")
                    if (isinstance(msg, dict) and isinstance(msg.get("from"), dict)
                            and msg["from"].get("id") == self.config.admin_id and isinstance(msg.get("text"), str)):
                        encrypted = cipher(self.config).encrypt(msg["text"].encode()).decode()
                        update = {**update, "message": {**msg, "text": None}, "_owner_text": encrypted}
                    session.add(Inbox(update_id=identifier, payload=update))
            if received:
                offset = max(offset, max(received) + 1)
            if cursor:
                cursor.value = str(offset)
            else:
                session.add(Setting(key="poll_offset", value=str(offset)))

    def offset(self):
        with self.sessions() as session:
            cursor = session.get(Setting, "poll_offset")
            return int(cursor.value) if cursor else 0

    def process_one(self):
        identifier = None
        try:
            with self.sessions.begin() as session:
                inbox = session.scalar(select(Inbox).where(
                    Inbox.status == "pending", Inbox.available_at <= utcnow(),
                ).order_by(Inbox.payload["pre_checkout_query"]["id"].as_string().is_not(None).desc(),
                           Inbox.update_id).limit(1))
                if inbox is None:
                    return False
                identifier = inbox.update_id
                update = inbox.payload
                if "_owner_text" in update:
                    body = cipher(self.config).decrypt(update["_owner_text"].encode()).decode()
                    update = {**update, "message": {**update["message"], "text": body}}
                self.bot.handle(session, update)
                inbox.status = "done"
                inbox.payload = {}
            return True
        except Exception as error:
            if identifier is None:
                raise
            logger.error("Update %s failed (%s); payload withheld", identifier, error_location(error))
            with self.sessions.begin() as session:
                inbox = session.get(Inbox, identifier)
                if not isinstance(error, BaleError) or error.code != 429:
                    inbox.attempts += 1
                delay = getattr(error, "retry_after", None) or min(300, 2 ** min(inbox.attempts, 8))
                inbox.available_at = utcnow() + timedelta(seconds=delay)
                payment_message = inbox.payload.get("message")
                receipt = isinstance(payment_message, dict) and "successful_payment" in payment_message
                if inbox.attempts >= (30 if receipt else 5):
                    inbox.status = "failed"
                    setting = session.get(Setting, "admin_chat_id")
                    admin_chat = int(setting.value) if setting else self.config.admin_id
                    self.bot.say(session, admin_chat,
                                 f"پردازش رویداد {identifier} پس از {inbox.attempts} تلاش ناموفق متوقف شد. لاگ سرور را بررسی کنید.")
            return True

    def deliver_one(self):
        with self.sessions.begin() as session:
            message = session.scalar(select(Outbox).where(
                Outbox.status == "pending", Outbox.available_at <= utcnow(),
            ).order_by(
                (Outbox.method != "answerCallbackQuery"),
                (Outbox.method == "copyMessage"), Outbox.id,
            ).limit(1))
            if message is None:
                return False
            key = message.dedupe_key or ""
            discount_records = None
            if key.startswith("discount_delivery:"):
                _, student_id, user_id, _, _ = key.split(":")
                discount_records = discount_delivery_records(
                    session, int(student_id), int(user_id), message.payload,
                ) if enabled(session, "discounts") else []
            parent_stage = parent_delivery_stage(session, message, utcnow()) if key.startswith("pm:") else None
            lock_user = int(key.split(":")[1]) if key.startswith("meetinglock:") else None
            coin_notice = coin_delivery_payload(session, message) if key.startswith("coins:") else None
            if (("_photo_guard" in message.payload and not valid_media(session, self.config.admin_id, message.payload))
                    or (discount_records is not None and not discount_records)
                    or (key.startswith("pm:") and parent_stage is None)
                    or (key.startswith("discount_export:") and not (
                        is_admin(session, int(key.split(":")[1]), self.config.admin_id)
                        and enabled(session, "discounts") and enabled(session, "excel")))
                    or (key.startswith("meeting:") and not valid_delivery(session, message, utcnow()))
                    or (key.startswith("familymeeting:") and not valid_family_delivery(session, message, utcnow()))
                    or (lock_user is not None and (is_admin(session, lock_user, self.config.admin_id)
                        or not unanswered_invitation(session, lock_user, message.payload.get("chat_id"))))
                    or (key.startswith("coins:") and coin_notice is None)
                    or (key.startswith("sr:") and not valid_reminder_delivery(session, message, utcnow(), self.config.admin_id))
                    or (key.startswith(("surveyadmin:", "surveynotice:"))
                        and not valid_survey_delivery(session, message, self.config.admin_id))
                    or (key.startswith(("backupnotice:", "backupfile:"))
                        and not valid_backup_delivery(session, self.config, message))
                    or (key.startswith("csreport:") and not valid_consultation_delivery(session, message, self.config.admin_id))
                    or (key.startswith("csnotice:") and not valid_consultation_notice(session, message, self.config.admin_id))
                    or (key.startswith("billnotice:") and not valid_bill_notice(session, key, message.payload["chat_id"]))
                    or (key.startswith("financial:") and not (
                        is_admin(session, int(key.split(":")[1]), self.config.admin_id) and enabled(session, "excel")))
                    or (key.startswith("edweekly:") and not (
                        is_admin(session, int(key.split(":")[1]), self.config.admin_id)
                        and all(enabled(session, flag) for flag in ("attendance", "attendance_history", "excel"))))
                    or (key.startswith(("edview:", "edfamily:", "edfeedback:"))
                        and not valid_education_delivery(session, message, self.config.admin_id))):
                message.status = "expired"
                message.payload = {}
                return True
            recipient = None
            answered = False
            if message.method == "sendMessage" and key.startswith(("meeting:", "familymeeting:")):
                parts = key.split(":")
                invite = session.get(MeetingInvite, (int(parts[1]), int(parts[2])))
                recipient = int(parts[3]) if parts[0] == "familymeeting" else session.get(Student, int(parts[2])).bale_user_id
                answered = invite.response is not None
            elif message.method == "sendMessage" and parent_stage is not None and parent_stage.stage != "cancel":
                recipient = int(key.split(":")[3])
                answered = has_parent_answer(session, session.get(ParentMeeting, parent_stage.meeting_id), recipient,
                                             isinstance(parent_stage, MentorMeetingStage))
            try:
                if message.method == BACKUP_METHOD:
                    self.api.call("sendDocument", backup_document(session, self.config, message.payload["chat_id"]))
                else:
                    payload = coin_notice if coin_notice is not None else message.payload
                    if answered:
                        payload = {name: value for name, value in payload.items() if name != "reply_markup"}
                        payload["text"] = payload["text"].removesuffix("\n\nدر جلسه شرکت می‌کنید؟") + "\n\nپاسخ شما قبلاً ثبت شده است."
                    if "_photo_guard" in payload:
                        payload = dict(payload)
                        payload.pop("_photo_guard")
                    if discount_records:
                        payload = dict(payload)
                        payload.pop("_discount_records")
                    if "_coin_gif_source" in payload:
                        deliver_coin_gif(self.api, message.method, payload)
                    else:
                        self.api.call(message.method, payload)
            except BackupError as error:
                self.bot.say(session, message.payload["chat_id"], str(error))
                message.status = "failed"
                message.last_error = "backup_creation_failed"
                message.payload = {}
            except BaleError as error:
                message.attempts += 1
                message.last_error = str(error.code)
                permanent = error.code in (400, 401, 403, 404)
                if permanent or (message.attempts >= 10 and error.code != 429):
                    message.status = "failed"
                    logger.warning("Delivery %s failed permanently (%s)", message.id, error.code)
                    if message.method == BACKUP_METHOD:
                        self.bot.say(session, message.payload["chat_id"],
                                     "ارسال بک‌آپ انجام نشد؛ دوباره درخواست بدهید یا فایل را مستقیم از سرور بگیرید.")
                        message.payload = {}
                    elif discount_records:
                        message.payload = {}
                else:
                    delay = error.retry_after or min(300, 2 ** min(message.attempts, 8))
                    message.available_at = utcnow() + timedelta(seconds=delay)
            else:
                if discount_records:
                    sent_at = utcnow()
                    for record in discount_records:
                        if record.first_sent_at is None:
                            record.first_sent_at = sent_at
                if parent_stage is not None and message.method == "sendMessage":
                    parent_stage.delivered_at = utcnow()
                message.status = "sent"
                message.last_error = None
                chat_id = message.payload.get("chat_id")
                message.payload = {"chat_id": chat_id} if key.startswith(("meeting:", "familymeeting:")) else {}
                if lock_user is not None:
                    digest = session.get(Setting, f"menu_digest:{lock_user}:{chat_id}")
                    if digest is not None:
                        digest.value = ""
                if recipient is not None and not answered and not is_admin(session, recipient, self.config.admin_id):
                    session.add(Outbox(method="sendMessage", dedupe_key=f"meetinglock:{recipient}:{message.id}", payload={
                        "chat_id": chat_id, "text": "برای باز شدن منوی بات، به دعوت جلسه پاسخ دهید.",
                        "reply_markup": {"remove_keyboard": True},
                    }))
        return True

    def prune(self):
        from sqlalchemy import delete, update

        cutoff = utcnow() - timedelta(days=30)
        with self.sessions.begin() as session:
            active_meeting_notice = select(Meeting.id).where(Meeting.starts_at > utcnow(), Meeting.cancelled.is_(False), or_(
                Outbox.dedupe_key.startswith("meeting:" + cast(Meeting.id, String) + ":"),
                Outbox.dedupe_key.startswith("familymeeting:" + cast(Meeting.id, String) + ":"),
            )).exists()
            session.execute(delete(Outbox).where(Outbox.status.in_(("sent", "expired")), Outbox.created_at < cutoff,
                                               ~active_meeting_notice))
            highest = session.scalar(select(func.max(Inbox.update_id)))
            if highest is not None:
                session.execute(delete(Inbox).where(Inbox.status == "done", Inbox.update_id < highest - 10000))
            session.execute(update(Conversation).where(
                Conversation.updated_at < utcnow() - timedelta(hours=2),
            ).values(data={}))
            session.execute(delete(LoginThrottle).where(LoginThrottle.window_start < cutoff))

    def stop(self, *_args):
        self.stopping = True

    def close(self):
        if getattr(self, "payment_server", None):
            self.payment_server.close()
        try:
            self.api.close()
        finally:
            try:
                if self.lock_connection is not None:
                    self.lock_connection.close()
            finally:
                self.engine.dispose()

    def run(self):
        from .gateways import serve
        self.initialize()
        self.payment_server = serve(self)
        logger.info("Database initialized; connecting to Bale")
        signal.signal(signal.SIGINT, self.stop)
        signal.signal(signal.SIGTERM, self.stop)
        method = "getMe"
        while not self.stopping:
            try:
                self.api.call(method)
                if method == "deleteWebhook":
                    break
                method = "deleteWebhook"
            except BaleError as error:
                if error.code in (400, 401, 403, 404):
                    raise RuntimeError(f"Bale startup failed: {method} ({error.code})") from None
                logger.warning("Bale startup unavailable: %s (%s); retrying", method, error.code)
                time.sleep(min(float(error.retry_after or 5), 300))
        ready = False
        next_prune = 0
        next_reminders = 0
        next_backup_check = 0
        while not self.stopping:
            try:
                if self.lock_connection is not None:
                    self.lock_connection.execute(text("SELECT 1"))
                    self.lock_connection.commit()
                if time.monotonic() >= next_backup_check:
                    next_backup_check = time.monotonic() + 30
                    try:
                        with self.sessions.begin() as session:
                            schedule_backup_reminders(session, self.config)
                    except Exception as error:
                        logger.error("Backup reminder job failed (%s)", error_location(error))
                for _index in range(20):
                    if self.stopping or not self.process_one():
                        break
                for _index in range(10):
                    if self.stopping or not self.deliver_one():
                        break
                if self.stopping:
                    break
                updates = self.api.call("getUpdates", {"offset": self.offset(), "timeout": 2, "limit": 100})
                self.ingest(updates)
                if not ready:
                    logger.info("Bot started in long polling mode (getUpdates succeeded)")
                    ready = True
                if time.monotonic() >= next_reminders:
                    next_reminders = time.monotonic() + 30
                    try:
                        with self.sessions.begin() as session:
                            schedule_reminders(session)
                            schedule_parent_meetings(session)
                    except Exception as error:
                        logger.error("Meeting reminder job failed (%s)", error_location(error))
                if time.monotonic() >= next_prune:
                    next_prune = time.monotonic() + 3600
                    try:
                        self.prune()
                    except Exception as error:
                        logger.error("Database cleanup job failed (%s)", error_location(error))
            except BaleError as error:
                if error.code == 401:
                    raise RuntimeError("توکن ربات نامعتبر یا لغو شده است.") from None
                if error.code in (400, 403, 404):
                    raise RuntimeError(f"Bale polling rejected: getUpdates ({error.code})") from None
                if error.code == 409:
                    logger.warning("Bale getUpdates conflict (409); check for another instance using this token or an active webhook")
                else:
                    logger.warning("Bale getUpdates unavailable (%s); retrying", error.code)
                time.sleep(min(float(error.retry_after or 5), 300))


def main():
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    logging.getLogger("httpx").setLevel(logging.WARNING)
    logging.getLogger("httpcore").setLevel(logging.WARNING)
    runner = None
    try:
        runner = Runner(Config.from_env())
        runner.run()
    except (ValueError, RuntimeError) as error:
        logger.error("%s", error)
        raise SystemExit(1) from None
    except Exception as error:
        logger.error("Fatal error (%s); check database/server availability", error_location(error))
        raise SystemExit(1) from None
    finally:
        if runner:
            runner.close()
