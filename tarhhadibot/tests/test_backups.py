import unittest
from datetime import datetime, timezone
from unittest.mock import patch

from sqlalchemy import create_engine, select

from schoolbot.backups import BACKUP_BUTTON, BackupError, backup_period, dump_environment, schedule_backup_reminders
from schoolbot.config import Config
from schoolbot.models import Outbox, Setting
from schoolbot.runtime import Runner
from schoolbot.test_meetings import FakeAPI


class BackupTests(unittest.TestCase):
    def setUp(self):
        self.config = Config("test-token", "unused", admin_id=10, backup_age_recipient="age-test-key")
        self.api = FakeAPI()
        self.api.calls = []
        self.runner = Runner(self.config, self.api, create_engine("sqlite://"))
        self.addCleanup(self.runner.engine.dispose)
        self.runner.initialize()
        with self.runner.sessions.begin() as session:
            session.add_all([Setting(key="admin:11", value="1"), Setting(key="admin_chat:11", value="111")])

    def send(self, actor, *, text=None, callback=None):
        sender = {"id": actor}
        message = {"chat": {"id": actor, "type": "private"}, "from": sender}
        if text is not None:
            message["text"] = text
        update = {"message": message} if callback is None else {
            "callback_query": {"id": "1", "from": sender, "message": message, "data": callback},
        }
        with self.runner.sessions.begin() as session:
            self.runner.bot.handle(session, update)

    def latest(self, actor):
        with self.runner.sessions() as session:
            return next(item.payload for item in session.scalars(select(Outbox).where(
                Outbox.method == "sendMessage",
            ).order_by(Outbox.id.desc())) if item.payload["chat_id"] == actor)

    def test_gate_is_per_admin_and_renews(self):
        with patch("schoolbot.backups.backup_period", return_value="1405-09"):
            self.send(10, callback="settings:menu")
            self.assertIn("بک‌آپ گرفتم", self.latest(10)["text"])
            self.send(10, callback="bk:confirm:1405-09:guessed")
            self.assertIn("بک‌آپ گرفتم", self.latest(10)["text"])
            self.send(10, callback="bk:ack:1405-09")
            confirm = self.latest(10)["reply_markup"]["inline_keyboard"][0][0]["callback_data"]
            self.send(10, callback=confirm)
            self.assertIn("پنل ادمین باز است", self.latest(10)["text"])
            self.send(10, callback="settings:menu")
            self.assertIn("تنظیمات", self.latest(10)["text"])
            self.send(10, text=BACKUP_BUTTON)
            self.assertIn("در هر زمان", self.latest(10)["text"])
            self.send(11, text="/start")
            self.assertIn("بک‌آپ گرفتم", self.latest(11)["text"])
            self.send(12, callback=confirm)
            self.assertIn("فقط برای ادمین", self.latest(12)["text"])
        with patch("schoolbot.backups.backup_period", return_value="1405-10"):
            self.send(10, callback=confirm)
            self.assertIn("1405-10", self.latest(10)["text"])

    def test_reminder_at_tehran_month_boundary_and_dedupe(self):
        before = datetime(2025, 3, 20, 20, 29, tzinfo=timezone.utc)
        after = datetime(2025, 3, 20, 20, 30, tzinfo=timezone.utc)
        self.assertEqual(backup_period(before), "1403-12")
        self.assertEqual(backup_period(after), "1404-01")
        with self.runner.sessions.begin() as session:
            session.add(Setting(key="backup_confirmed:10", value="1403-12"))
        for _ in range(2):
            with self.runner.sessions.begin() as session:
                schedule_backup_reminders(session, self.config, after)
        with self.runner.sessions() as session:
            self.assertEqual({(row.dedupe_key, row.payload["chat_id"]) for row in session.scalars(select(Outbox))},
                             {("backupnotice:10:1404-01", 10), ("backupnotice:11:1404-01", 111)})

    def test_download_job_no_file_in_database_and_error_is_reported(self):
        self.send(12, callback="bk:download")
        self.send(10, callback="bk:download")
        self.send(10, callback="bk:download")
        with patch("schoolbot.backups.encrypted_dump", return_value=b"encrypted"):
            while self.runner.deliver_one():
                pass
        documents = [payload for method, payload in self.api.calls if method == "sendDocument"]
        self.assertEqual(len(documents), 1)
        self.assertEqual(documents[0]["chat_id"], 10)
        self.assertTrue(documents[0]["_file"]["name"].endswith(".dump.age"))
        with self.runner.sessions() as session:
            job = session.scalars(select(Outbox).where(Outbox.method == "backup_snapshot")).one()
            self.assertEqual(job.payload, {})
        self.send(10, callback="bk:download")
        with patch("schoolbot.backups.encrypted_dump", side_effect=BackupError("ساخت فایل ناموفق بود")):
            while self.runner.deliver_one():
                pass
        self.assertTrue(any(payload.get("text") == "ساخت فایل ناموفق بود" for _, payload in self.api.calls))

    def test_dump_targets_active_database_without_logging_credentials(self):
        env = dump_environment("postgresql+psycopg://someone:p%40ss@db:5433/school?sslmode=require",
                               {"PATH": "bin", "BALE_BOT_TOKEN": "other", "PGSERVICE": "wrong"})
        self.assertEqual(env, {"PATH": "bin", "PGDATABASE": "school", "PGHOST": "db", "PGPORT": "5433",
                               "PGUSER": "someone", "PGPASSWORD": "p@ss", "PGSSLMODE": "require",
                               "PGCONNECT_TIMEOUT": "10"})
