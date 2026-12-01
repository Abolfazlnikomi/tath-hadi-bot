import base64
import unittest
from datetime import timedelta
from io import BytesIO

import jdatetime
from openpyxl import load_workbook
from sqlalchemy import create_engine, inspect, select

from . import excel
from .bot import ADMIN_SETTINGS_BUTTON, REFRESH_BUTTON
from .config import Config
from .education_models import GuardianAccount, GuardianLink, Mentor, MentorClass
from .meetings import RESPONSES, TEHRAN, schedule_reminders
from .models import AbsenceRequest, Classroom, Conversation, Enrollment, Meeting, MeetingInvite, Outbox, Setting, Student, utcnow
from .runtime import Runner
from .parent_meetings import PHOTO_LIMIT, local_time, parent_delivery_stage, schedule_parent_meetings
from .parent_meeting_models import MeetingSection, MentorMeetingStage, ParentMeeting, ParentMeetingStage


class FakeAPI:
    content = b""

    def download(self, document):
        return self.content

    def validate_photo(self, file_id, limit):
        self.photo = (file_id, limit)

    def call(self, method, payload):
        self.calls.append((method, payload))


class MeetingTests(unittest.TestCase):
    def setUp(self):
        self.api = FakeAPI()
        self.api.calls = []
        self.runner = Runner(Config("test-token", "unused", backup_required=False), self.api, create_engine("sqlite://"))
        self.addCleanup(self.runner.engine.dispose)
        self.runner.initialize()
        with self.runner.sessions.begin() as session:
            room = Classroom(title="ریاضی")
            students = [Student(national_id=code, full_name=code, phone="09123456789",
                                bale_user_id=user, chat_id=user) for code, user in
                        (("0012345678", 101), ("0012345679", 102))]
            session.add_all([room, *students])
            session.flush()
            self.room_id = room.id
            self.student_ids = [student.id for student in students]
            session.add_all([Enrollment(classroom_id=room.id, student_id=student.id) for student in students])

    def send(self, user, text=None, callback=None, document=None, photo=None):
        sender = {"id": user}
        message = {"chat": {"type": "private", "id": user}, "from": sender}
        if text is not None:
            message["text"] = text
        if document is not None:
            message["document"] = document
        if photo is not None:
            message["photo"] = photo
        update = ({"callback_query": {"id": "20", "from": sender, "message": message, "data": callback}}
                  if callback is not None else {"message": message})
        with self.runner.sessions.begin() as session:
            self.runner.bot.handle(session, update)

    def last(self, user, method="sendMessage"):
        with self.runner.sessions() as session:
            return next(item.payload for item in session.scalars(select(Outbox).where(Outbox.method == method)
                        .order_by(Outbox.id.desc())) if item.payload.get("chat_id") == user)

    def create(self, audience):
        admin = self.runner.config.admin_id
        self.send(admin, "📅 جلسات")
        self.send(admin, callback="mt:classes:0")
        self.send(admin, callback=f"mt:choose:{self.room_id}")
        self.send(admin, "جلسه اولیا")
        self.send(admin, "سالن مدرسه")
        local = (utcnow() + timedelta(days=5)).astimezone(TEHRAN)
        date_text = jdatetime.datetime.fromgregorian(datetime=local).strftime("%Y/%m/%d %H:%M")
        self.send(admin, date_text)
        self.send(admin, callback=f"mt:audience:{audience}")
        if audience == "e":
            self.api.content = excel.workbook("meeting_invites", [("0000000000",)], self.room_id)
            self.send(admin, document={"file_id": "fake"})
            self.assertIn("پذیرفته نشد", self.last(admin)["text"])
            self.api.content = excel.workbook("meeting_invites", [("0012345678",)], self.room_id)
            self.send(admin, document={"file_id": "fake"})
        confirmation = self.last(admin)["reply_markup"]["inline_keyboard"][0][0]["callback_data"]
        self.send(admin, callback=confirmation)
        self.send(admin, callback=confirmation)
        with self.runner.sessions() as session:
            return session.scalars(select(Meeting)).one().id

    def test_parent_multiclass_three_responses_edit_and_cancel(self):
        admin = self.runner.config.admin_id
        with self.runner.sessions.begin() as session:
            room = Classroom(title="علوم")
            session.add(room)
            session.flush()
            second = room.id
            session.add(Enrollment(classroom_id=second, student_id=self.student_ids[0]))
            session.add(GuardianAccount(user_id=201, chat_id=201))
            session.flush()
            for student_id in self.student_ids:
                session.add(GuardianLink(student_id=student_id, guardian_id=201))
        self.send(admin, callback="pm:section")
        self.send(admin, "آموزشی")
        with self.runner.sessions() as session:
            section = session.scalar(select(MeetingSection.id))
        self.send(admin, callback=f"pm:pick:{section}")
        for room_id in (self.room_id, second):
            self.send(admin, callback=f"pm:toggle:{room_id}:0")
        self.send(admin, callback="pm:next")
        self.assertIn("امروز در تهران", self.last(admin)["text"])
        self.send(admin, f"معارفه\nسالن\n{local_time(utcnow() + timedelta(days=5))}")
        self.send(admin, photo=[{"file_id": "big", "file_size": PHOTO_LIMIT + 1}])
        self.assertIn("حداکثر ۱ مگابایت", self.last(admin)["text"])
        self.send(admin, photo=[{"file_id": "small", "file_size": 10}])
        self.assertEqual(self.api.photo, ("small", PHOTO_LIMIT))
        def confirm():
            self.send(admin, callback=self.last(admin)["reply_markup"]["inline_keyboard"][0][0]["callback_data"])
        confirm()
        with self.runner.sessions.begin() as session:
            meeting = session.scalars(select(ParentMeeting)).one()
            meeting_id = meeting.id
            from .meetings import utc
            start = utc(meeting.starts_at)
            schedule_parent_meetings(session, start - timedelta(days=3))
            schedule_parent_meetings(session, start - timedelta(days=1))
            schedule_parent_meetings(session, start - timedelta(days=1))
            stages = list(session.scalars(select(ParentMeetingStage)))
            self.assertEqual({item.stage for item in stages}, {"new", "one", "three"})
            self.assertEqual(len(stages), 3)
        self.send(201, "/family_meetings")
        self.assertIn("آموزشی", self.last(201)["reply_markup"]["inline_keyboard"][0][0]["text"])
        self.send(202, callback=f"pf:r:{meeting_id}:1:new:yes")
        self.assertIn("از طریق مدیریت", self.last(202)["text"])
        for stage, answer in (("new", "yes"), ("three", "no"), ("one", "yes")):
            self.send(201, callback=f"pf:r:{meeting_id}:1:{stage}:{answer}")
            if answer == "no":
                self.assertIn("علت عدم حضور", self.last(201)["text"])
                self.send(201, "/cancel")
                self.assertIn("علت عدم حضور", self.last(201)["text"])
                self.send(201, "تداخل کاری")
            self.assertIn("ثبت شد", self.last(201)["text"])
        self.send(admin, callback=f"pm:export:{meeting_id}")
        book = load_workbook(BytesIO(base64.b64decode(self.last(admin, "sendDocument")["_file"]["content"])))
        report = book["پاسخ جامع والدین"]
        self.assertEqual([report.cell(2, index).value for index in (4, 5, 6)],
                         [RESPONSES["yes"], RESPONSES["no"], RESPONSES["yes"]])
        self.assertIn("تداخل کاری", [row[6] for row in book["ریز مراحل و نسخه‌ها"].values])
        book.close()
        self.send(admin, callback=f"pm:edit:{meeting_id}")
        self.send(admin, callback="pm:next")
        self.send(admin, "عنوان جدید\n-\n-")
        self.send(admin, "حذف عکس")
        confirm()
        self.send(201, callback=f"pf:r:{meeting_id}:1:new:no")
        self.assertIn("منقضی", self.last(201)["text"])
        self.send(admin, callback=f"pm:delete:{meeting_id}")
        confirm()
        self.send(201, callback=f"pf:view:{meeting_id}")
        self.assertIn("در دسترس نیست", self.last(201)["text"])
        with self.runner.sessions() as session:
            self.assertTrue(session.get(ParentMeeting, meeting_id).cancelled)
            self.assertEqual(session.get(ParentMeetingStage, (meeting_id, 1, 201, "new")).response, "yes")

    def test_mentor_meeting_invites_responses_and_access(self):
        admin = self.runner.config.admin_id
        with self.runner.sessions.begin() as session:
            session.add_all([Mentor(user_id=301, name="مربی کلاس"), Mentor(user_id=302, name="مربی بیرون"),
                             Mentor(user_id=303, name="مربی غیرفعال", active=False),
                             GuardianAccount(user_id=201, chat_id=201), MeetingSection(title="آموزشی")])
            session.flush()
            section = session.scalar(select(MeetingSection.id))
            session.add_all([MentorClass(mentor_id=301, classroom_id=self.room_id),
                             MentorClass(mentor_id=303, classroom_id=self.room_id),
                             GuardianLink(student_id=self.student_ids[0], guardian_id=201)])
        self.send(admin, callback=f"mm:pick:{section}")
        self.send(admin, callback=f"mm:toggle:{self.room_id}:0")
        self.send(admin, callback="mm:next")
        self.send(admin, f"برنامه مربیان\nسالن\n{local_time(utcnow() + timedelta(days=5))}")
        self.send(admin, "-")
        confirmation = self.last(admin)["reply_markup"]["inline_keyboard"][0][0]["callback_data"]
        self.assertTrue(confirmation.startswith("mm:save:"))
        self.send(admin, callback=confirmation)
        with self.runner.sessions.begin() as session:
            meeting_id = session.scalar(select(ParentMeeting.id))
            invite = session.scalars(select(Outbox).where(Outbox.dedupe_key.like("pm:%"))).one()
            self.assertEqual(invite.payload["chat_id"], 301)
            stage = parent_delivery_stage(session, invite, utcnow())
            self.assertIsInstance(stage, MentorMeetingStage)
            stage.delivered_at = utcnow()
            self.assertIsNone(session.scalar(select(ParentMeetingStage)))
        self.send(201, callback=f"pf:view:{meeting_id}")
        self.assertIn("در دسترس نیست", self.last(201)["text"])
        self.send(302, callback=f"mf:view:{meeting_id}")
        self.assertIn("در دسترس نیست", self.last(302)["text"])
        self.send(301, "/mentor_meetings")
        self.assertIn("آموزشی", self.last(301)["reply_markup"]["inline_keyboard"][0][0]["text"])
        self.send(301, callback=f"mf:r:{meeting_id}:1:new:yes")
        self.assertIn("ثبت شد", self.last(301)["text"])
        self.send(admin, callback=f"mm:export:{meeting_id}")
        book = load_workbook(BytesIO(base64.b64decode(self.last(admin, "sendDocument")["_file"]["content"])))
        self.assertEqual(book["پاسخ جامع مربیان"]["D2"].value, RESPONSES["yes"])
        book.close()
        self.send(admin, callback=f"mm:delete:{meeting_id}")
        self.send(admin, callback=self.last(admin)["reply_markup"]["inline_keyboard"][0][0]["callback_data"])
        self.assertIn("لغو جلسه", self.last(301)["text"])

    def test_class_and_reminders(self):
        meeting_id = self.create("a")
        with self.runner.sessions.begin() as session:
            self.assertEqual(len(session.scalars(select(MeetingInvite)).all()), 2)
            meeting = session.get(Meeting, meeting_id)
            from .meetings import utc
            start = utc(meeting.starts_at)
            schedule_reminders(session, start - timedelta(days=3))
            schedule_reminders(session, start - timedelta(days=3))
            schedule_reminders(session, start - timedelta(days=1))
        with self.runner.sessions() as session:
            notices = session.scalars(select(Outbox).where(Outbox.dedupe_key.startswith("meeting:"))).all()
            self.assertEqual(len(notices), 6)
            self.assertEqual(sum("reply_markup" in row.payload for row in notices), 6)
        self.send(101, "📅 جلسات من")
        self.assertEqual([button["callback_data"] for button in self.last(101)["reply_markup"]["inline_keyboard"][0]],
                         ["pf:list:0", "my:page:0"])
        self.send(101, callback="my:page:0")
        self.assertIn("سالن مدرسه", self.last(101)["text"])
        self.send(101, callback=f"mr:{meeting_id}:yes")
        self.send(102, callback=f"mr:{meeting_id}:no")
        self.send(102, "هم‌زمانی با کلاس دیگری")
        admin = self.runner.config.admin_id
        self.send(admin, callback=f"mt:export:{meeting_id}")
        book = load_workbook(BytesIO(base64.b64decode(self.last(admin, "sendDocument")["_file"]["content"])))
        self.assertEqual(book[RESPONSES["yes"]]["A2"].value, "0012345678")
        self.assertEqual(book[RESPONSES["no"]]["A2"].value, "0012345679")
        self.assertEqual(book[RESPONSES["no"]]["F2"].value, "هم‌زمانی با کلاس دیگری")
        self.assertEqual(book["بدون پاسخ"].max_row, 1)
        book.close()

    def test_excel_invites_only_selected_student(self):
        meeting_id = self.create("e")
        self.send(102, callback="my:page:0")
        self.assertIn("جلسه‌ای برای شما ثبت نشده", self.last(102)["text"])
        self.send(102, callback=f"mr:{meeting_id}:yes")
        self.assertIn("در دسترس نیست", self.last(102)["text"])
        with self.runner.sessions() as session:
            invite = session.scalars(select(MeetingInvite)).one()
            self.assertEqual(invite.student_id, self.student_ids[0])
            self.assertIsNone(invite.response)

    def test_menu_respects_role_and_feature_flags(self):
        def buttons(user):
            markup = self.last(user)["reply_markup"]
            return {button["text"] for row in markup["keyboard"] for button in row}

        admin = self.runner.config.admin_id
        self.send(admin, "/start")
        self.assertIn("📅 جلسات", buttons(admin))
        self.assertIn(ADMIN_SETTINGS_BUTTON, buttons(admin))
        self.send(admin, callback=f"mt:choose:{self.room_id}")
        self.send(admin, REFRESH_BUTTON)
        self.assertIn(REFRESH_BUTTON, buttons(admin))
        with self.runner.sessions.begin() as session:
            self.assertEqual(session.get(Conversation, admin).data["mode"], "meeting_topic")
            session.add(Setting(key="feature:meetings", value="0"))
            session.add(Setting(key="admin:202", value="1"))
        for user, allowed in ((admin, True), (202, False)):
            self.send(user, ADMIN_SETTINGS_BUTTON)
            rows = self.last(user)["reply_markup"]["inline_keyboard"]
            self.assertEqual(any(button["callback_data"] == "settings:admins" for row in rows for button in row), allowed)
        self.send(101, "/start")
        self.assertIn(REFRESH_BUTTON, buttons(101))
        self.assertNotIn("📅 جلسات من", buttons(101))
        self.assertNotIn("👥 مدیریت ادمین‌ها", buttons(101))

    def test_my_meetings_toggle_is_separate_from_admin_meetings(self):
        admin = self.runner.config.admin_id
        self.send(admin, callback="feature:my_meetings:0")
        self.assertIn("📅 جلسات", {button["text"] for row in self.last(admin)["reply_markup"]["keyboard"] for button in row})
        self.send(101, "/start")
        self.assertNotIn("📅 جلسات من", {button["text"] for row in self.last(101)["reply_markup"]["keyboard"] for button in row})
        for callback in ("my:page:0", "pf:list:0"):
            self.send(101, callback=callback)
            self.assertIn("غیرفعال", self.last(101)["text"])
        self.send(admin, callback="feature:my_meetings:1")
        self.send(101, "/start")
        self.assertIn("📅 جلسات من", {button["text"] for row in self.last(101)["reply_markup"]["keyboard"] for button in row})

    def test_old_refresh_labels_open_current_keyboard(self):
        for label in ("🔄 به‌روزرسانی", "بروزرسانی بات", "به روز رساني بات", "/refresh"):
            with self.subTest(label=label):
                self.send(101, label)
                payload = self.last(101)
                self.assertIn("گزینه موردنظر", payload["text"])
                self.assertIn(REFRESH_BUTTON, {button["text"] for row in payload["reply_markup"]["keyboard"]
                                               for button in row})

    def test_initialize_upgrades_legacy_classrooms(self):
        engine = create_engine("sqlite://")
        self.addCleanup(engine.dispose)
        with engine.begin() as connection:
            connection.exec_driver_sql("CREATE TABLE classrooms (id INTEGER PRIMARY KEY, title VARCHAR(200) UNIQUE NOT NULL)")
            connection.exec_driver_sql("INSERT INTO classrooms (id, title) VALUES (1, 'Legacy class')")
        runner = Runner(self.runner.config, self.api, engine)
        runner.initialize()
        runner.initialize()
        with runner.sessions() as session:
            room = session.get(Classroom, 1)
            self.assertEqual(room.title, "Legacy class")
            self.assertEqual((room.instructor, room.location, room.schedule), (None, None, None))
            self.assertEqual(session.get(Setting, "schema_version").value, "2")
        self.assertTrue(inspect(engine).has_table("meeting_invites"))

    def test_absence_confirmation_and_excel(self):
        self.send(101, callback=f"absence_cls:{self.room_id}")
        days = self.last(101)["reply_markup"]["inline_keyboard"][0]
        self.assertIn("چهارشنبه", days[0]["text"])
        self.assertIn("پنجشنبه", days[1]["text"])
        self.send(101, callback=days[0]["callback_data"])
        self.send(101, "-")
        self.assertIn("الزامی", self.last(101)["text"])
        with self.runner.sessions() as session:
            self.assertIsNone(session.scalar(select(AbsenceRequest)))
        self.send(101, "بیماری")
        confirmation = self.last(101)["reply_markup"]["inline_keyboard"][0][0]["callback_data"]
        self.send(101, callback=confirmation)
        self.send(101, callback=confirmation)
        with self.runner.sessions() as session:
            absence = session.scalars(select(AbsenceRequest)).one()
            self.assertEqual(absence.student_id, self.student_ids[0])
            self.assertEqual(absence.reason, "بیماری")
        admin = self.runner.config.admin_id
        self.send(admin, "📋 گزارش درخواست‌های عدم حضور")
        report = load_workbook(BytesIO(base64.b64decode(self.last(admin, "sendDocument")["_file"]["content"])))
        self.assertEqual(report.active["C2"].value, "0012345678")
        report.close()

    def test_student_notice_delivers_and_pending_response_gets_one_followup(self):
        meeting_id = self.create("e")
        while self.runner.deliver_one():
            pass
        notices = [payload for method, payload in self.api.calls if method == "sendMessage" and payload["chat_id"] == 101]
        self.assertEqual(len(notices), 1)
        buttons = notices[0]["reply_markup"]["inline_keyboard"][0]
        self.send(101, callback=buttons[1]["callback_data"])
        self.send(101, "/cancel")
        with self.runner.sessions.begin() as session:
            self.assertIsNone(session.get(MeetingInvite, (meeting_id, self.student_ids[0])).response)
            near = session.get(Meeting, meeting_id).starts_at.replace(tzinfo=utcnow().tzinfo) - timedelta(hours=2)
            schedule_reminders(session, near)
            schedule_reminders(session, near)
            self.assertEqual(len(session.scalars(select(Outbox).where(Outbox.dedupe_key.endswith(":again"))).all()), 1)
        self.send(101, "سفر خانوادگی")
        with self.runner.sessions() as session:
            self.assertEqual(session.get(MeetingInvite, (meeting_id, self.student_ids[0])).response_reason, "سفر خانوادگی")
