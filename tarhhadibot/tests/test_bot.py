import base64
import os
import unittest
from datetime import date, datetime, timedelta
from io import BytesIO
from types import SimpleNamespace
from unittest.mock import patch

from openpyxl import load_workbook
from sqlalchemy import create_engine, func, select, text

from schoolbot import excel
from schoolbot.api import BaleError
from schoolbot.bot import REFRESH_BUTTON
from schoolbot.config import Config
from schoolbot.consultation_models import Consultation, ConsultationBooking, ConsultationFamilyClaim, ConsultationSlot
from schoolbot.consultations import parse_consultation_slots
from schoolbot.education_access import (
    ALL_MENTOR_PERMISSIONS, ATTENDANCE_STAFF_BUTTON, FULL_ACCESS_LABEL, MENTOR_ADMIN, MENTOR_PANEL, PERMISSIONS,
)
from schoolbot.education_models import (
    AbsenceFollowup, FamilyMessage, GuardianAccount, GuardianLink, Homework, HomeworkSubmission, Mentor, MentorClass,
    MentorRegistration, SessionReport, StudentObservation,
)
from schoolbot.features import COINS_ADMIN_BUTTON, COINS_STUDENT_BUTTON, CONSULTATION_BUTTON, DISCOUNTS_ADMIN_BUTTON, REMINDER_BUTTON
from schoolbot.features import CONTACT_BUTTON, HOMEWORK_BUTTON, MY_CLASSES_BUTTON
from schoolbot.parent_meeting_models import MeetingSection, MentorMeetingStage, ParentMeeting, ParentMeetingClass
from schoolbot.parent_meetings import local_time
from schoolbot.photos import PHOTO, Picture, Topic
from schoolbot.reminders import PHOTO_LIMIT, SmartReminder
from schoolbot.models import (
    AbsenceRequest, Attendance, Audit, Base, Classroom, CoinAward, CoinCategory, Conversation, Discount, Enrollment,
    GlobalDiscount, Inbox, Meeting, MeetingInvite, Outbox, Setting, Student, utcnow,
)
from schoolbot.runtime import Runner
from schoolbot.service import apply_import
from schoolbot.surveys import SURVEY_BUTTON


class FakeAPI:
    def __init__(self):
        self.calls = []
        self.content = b""
        self.error = None
        self.photo_sizes = {}
        self.photo_checks = []

    def call(self, method, payload=None):
        if self.error:
            raise self.error
        self.calls.append((method, payload))
        return True

    def download(self, _document):
        return self.content

    def validate_photo(self, file_id, limit):
        self.photo_checks.append((file_id, limit))
        if self.photo_sizes[file_id] > limit:
            raise ValueError("Photo too large")

    def close(self):
        pass


class BotTests(unittest.TestCase):
    def setUp(self):
        self.engine = create_engine(os.getenv("TEST_DATABASE_URL", "sqlite+pysqlite:///:memory:"))
        Base.metadata.drop_all(self.engine)
        self.api = FakeAPI()
        self.config = Config("test-token", "unused", backup_required=False)
        self.runner = Runner(self.config, self.api, self.engine)
        self.runner.initialize()
        self.sessions = self.runner.sessions
        self.counter = 0
        with self.sessions.begin() as session:
            classroom = Classroom(title="ریاضی")
            session.add(classroom)
            session.flush()
            self.class_id = classroom.id
            student = Student(national_id="0012345678", full_name="دانش آموز", phone="09123456789")
            session.add(student)
            session.flush()
            self.student_id = student.id
            session.add(Enrollment(classroom_id=classroom.id, student_id=student.id))

    def tearDown(self):
        if self.runner.lock_connection is not None:
            self.runner.close()
            self.engine = create_engine(os.environ["TEST_DATABASE_URL"])
        Base.metadata.drop_all(self.engine)
        self.engine.dispose()

    def message(self, text="", user=25, document=None, chat_type="private", **extra):
        self.counter += 1
        message = {"message_id": self.counter, "from": {"id": user},
                   "chat": {"id": user, "type": chat_type}, **extra}
        if text is not None:
            message["text"] = text
        if document:
            message["document"] = document
        update = {"update_id": self.counter, "message": message}
        self.runner.ingest([update])
        self.runner.process_one()
        return update

    def callback(self, data, user=None):
        self.counter += 1
        user = self.config.admin_id if user is None else user
        self.runner.ingest([{"update_id": self.counter, "callback_query": {
            "id": f"2{self.counter}", "from": {"id": user}, "data": data,
            "message": {"chat": {"id": user, "type": "private"}},
        }}])
        self.runner.process_one()

    def latest_text(self):
        with self.sessions() as session:
            items = list(session.scalars(select(Outbox).where(Outbox.method == "sendMessage").order_by(Outbox.id)))
            return items[-1].payload["text"]

    def last_payload_for(self, chat_id):
        with self.sessions() as session:
            messages = session.scalars(select(Outbox).where(Outbox.method == "sendMessage").order_by(Outbox.id.desc()))
            return next(item.payload for item in messages if item.payload["chat_id"] == chat_id)

    def test_photo_submission_report_counts_unique_family_senders_across_topics(self):
        owner = self.config.admin_id
        with self.sessions.begin() as session:
            student = session.get(Student, self.student_id)
            student.bale_user_id = student.chat_id = 25
            other = Student(national_id="0012345679", full_name="فقط عکس مدیریت", phone="09123456789")
            empty_class = Classroom(title="کلاس بدون ارسال")
            topics = [Topic(name=name, rooms=[self.class_id], family=True, receive=True)
                      for name in ("موضوع یک", "موضوع دو")]
            session.add_all([other, empty_class, *topics, Setting(key="feature:photos", value="1"),
                             Setting(key="feature:photos_family", value="1")])
            session.flush()
            session.add(Enrollment(classroom_id=self.class_id, student_id=other.id))
            for index, (topic, student_id, source, actor) in enumerate([
                (topics[0], student.id, "family", 25), (topics[1], student.id, "family", 75),
                (topics[0], other.id, "admin", owner), (topics[0], student.id, "staff", 99),
            ]):
                session.add(Picture(topic=topic.id, room=self.class_id, student=student_id, actor=actor,
                                    source=source, ref=f"photo-{index}", kind="photo", size=100, caption=""))
        self.message(PHOTO, user=owner)
        self.callback("px:home")
        buttons = self.last_payload_for(owner)["reply_markup"]["inline_keyboard"]
        report = next(button["callback_data"] for row in buttons for button in row if "گزارش کلی" in button["text"])
        self.callback(report, user=25)
        self.callback(report, user=owner)
        message = self.last_payload_for(owner)["text"]
        self.assertIn("ریاضی — 1 از 2 نفر", message)
        self.assertIn("دانش آموز (2 عکس)", message)
        self.assertIn("کلاس بدون ارسال — 0 از 0 نفر", message)
        self.assertNotIn("فقط عکس مدیریت", message)
        while self.runner.deliver_one():
            pass
        documents = [payload for method, payload in self.api.calls if method == "sendDocument"]
        self.assertEqual([item["chat_id"] for item in documents], [owner])
        workbook = load_workbook(BytesIO(base64.b64decode(documents[0]["_file"]["content"])))
        self.assertEqual(list(workbook["خلاصه کلاس‌ها"].values)[1][1:], ("ریاضی", 2, 1, 2))
        self.assertEqual(list(workbook["فرستندگان"].values)[1:],
                         [(self.class_id, "ریاضی", self.student_id, "دانش آموز", 2)])

    def button_texts(self, payload):
        markup = payload["reply_markup"]
        return [button["text"] for row in markup.get("keyboard", markup.get("inline_keyboard", [])) for button in row]

    def current_nonce(self, user=None):
        with self.sessions() as session:
            return session.get(Conversation, self.config.admin_id if user is None else user).data["nonce"]

    def test_consultation_slot_inputs(self):
        now = utcnow()
        day = local_time(now + timedelta(days=2)).split()[0]
        slots = parse_consultation_slots(f"{day} ۱۷:۰۰-۱۸:۰۰ ۱۰", True, now)
        self.assertEqual(6, len(slots))
        self.assertEqual(timedelta(hours=1), slots[-1][1] - slots[0][0])
        self.assertTrue(all(end - start == timedelta(minutes=10) for start, end in slots))
        manual = parse_consultation_slots(f"{day} 18:00-18:25\n{day} 17:00-17:10", False, now)
        self.assertEqual([10, 25], [(end - start).seconds // 60 for start, end in manual])
        for text, automatic in (
            (f"{day} 17:00-18:00 14", True),
            (f"{day} 17:00-18:00 0", True),
            (f"{day} 17:00-17:20\n{day} 17:10-17:25", False),
            (f"{day} 18:00-17:00", False),
            (f"{local_time(now - timedelta(days=1)).split()[0]} 17:00-18:00", False),
        ):
            with self.subTest(text=text), self.assertRaises(ValueError):
                parse_consultation_slots(text, automatic, now)

    def test_consultation_upgrade_preserves_legacy_bookings(self):
        engine = create_engine("sqlite+pysqlite:///:memory:")
        self.addCleanup(engine.dispose)
        runner = Runner(self.config, self.api, engine)
        with engine.begin() as connection:
            connection.exec_driver_sql("PRAGMA foreign_keys=ON")
            connection.exec_driver_sql("""
                CREATE TABLE consultation_bookings (
                    slot_id INTEGER PRIMARY KEY REFERENCES consultation_slots(id),
                    consultation_id INTEGER NOT NULL REFERENCES consultations(id),
                    guardian_id BIGINT NOT NULL REFERENCES guardian_accounts(user_id),
                    student_names TEXT NOT NULL,
                    booked_at DATETIME NOT NULL,
                    UNIQUE (consultation_id, guardian_id)
                )
            """)
            Base.metadata.create_all(connection)
        with runner.sessions.begin() as session:
            student = Student(national_id="0012345678", full_name="دانش‌آموز", phone="09123456789")
            classroom = Classroom(title="ریاضی")
            session.add_all([student, classroom, GuardianAccount(user_id=50)])
            session.flush()
            consultation = Consultation(classroom_id=classroom.id, title="مشاوره", description="توضیحات")
            session.add(consultation)
            session.flush()
            slot = ConsultationSlot(consultation_id=consultation.id, starts_at=utcnow(), ends_at=utcnow() + timedelta(hours=1))
            session.add(slot)
            session.flush()
            student_id, consultation_id, slot_id = student.id, consultation.id, slot.id
            session.connection().exec_driver_sql(
                "INSERT INTO consultation_bookings VALUES (?, ?, ?, ?, CURRENT_TIMESTAMP)",
                (slot_id, consultation_id, 50, student.full_name),
            )
            session.add(ConsultationFamilyClaim(consultation_id=consultation_id, student_id=student_id, slot_id=slot_id))

        runner.initialize()
        runner.initialize()
        with runner.sessions.begin() as session:
            booking = session.get(ConsultationBooking, slot_id)
            self.assertEqual((50, "دانش‌آموز"), (booking.booked_by, booking.student_names))
            self.assertEqual(slot_id, session.get(ConsultationFamilyClaim, (consultation_id, student_id)).slot_id)
            self.assertEqual([], session.connection().exec_driver_sql("PRAGMA foreign_key_check").all())
            extra = ConsultationSlot(consultation_id=consultation_id, starts_at=utcnow() + timedelta(hours=1),
                                     ends_at=utcnow() + timedelta(hours=2))
            session.add(extra)
            session.flush()
            session.add(ConsultationBooking(slot_id=extra.id, consultation_id=consultation_id, booked_by=54,
                                            student_names="رزرو جدید"))

    def test_consultation_student_menu_and_feature_toggle(self):
        owner, student_user = self.config.admin_id, 54
        now = utcnow()
        with self.sessions.begin() as session:
            student = session.get(Student, self.student_id)
            student.bale_user_id = student.chat_id = student_user
            other_room = Classroom(title="علوم")
            session.add(other_room)
            session.flush()
            own = Consultation(classroom_id=self.class_id, title="مشاوره تحصیلی", description="بررسی پیشرفت")
            other = Consultation(classroom_id=other_room.id, title="مشاوره کلاس دیگر", description="خارج از کلاس")
            session.add_all([own, other])
            session.flush()
            own_id, other_id = own.id, other.id
            own_slot = ConsultationSlot(consultation_id=own_id, starts_at=now + timedelta(days=1),
                                        ends_at=now + timedelta(days=1, minutes=10))
            session.add_all([own_slot, ConsultationSlot(consultation_id=other_id, starts_at=now + timedelta(days=1),
                                                       ends_at=now + timedelta(days=1, minutes=10))])
            session.flush()
            slot_id = own_slot.id

        self.message("⚙️ امکانات بات", user=owner)
        menu = self.last_payload_for(owner)["reply_markup"]["inline_keyboard"]
        self.assertIn({"text": "✅ فعال | مشاوره", "callback_data": "feature:consultations:0"},
                      [button for row in menu for button in row])
        self.message("/start", user=student_user)
        self.assertIn(CONSULTATION_BUTTON, self.button_texts(self.last_payload_for(student_user)))
        self.message(CONSULTATION_BUTTON, user=student_user)
        self.assertEqual(["مشاوره تحصیلی | ریاضی"], self.button_texts(self.last_payload_for(student_user)))
        self.callback(f"cf:slots:{other_id}:0", user=student_user)
        self.assertIn("در دسترس نیست", self.latest_text())
        self.callback(f"cf:slots:{own_id}:0", user=student_user)
        self.assertIn("بررسی پیشرفت", self.latest_text())
        self.assertIn("نوبت‌های آزاد", self.latest_text())
        self.callback(f"cf:pick:{own_id}:{slot_id}", user=student_user + 1)
        self.assertIn("حساب دانش‌آموز وارد شوید یا از حساب ولیِ متصل", self.latest_text())
        self.callback(f"cf:pick:{own_id}:{slot_id}", user=student_user)
        confirmation = f"cf:book:{own_id}:{slot_id}:{self.current_nonce(student_user)}"
        self.callback("feature:consultations:0")
        self.assertNotIn(CONSULTATION_BUTTON, self.button_texts(self.last_payload_for(student_user)))
        self.callback(confirmation, user=student_user)
        self.assertIn("غیرفعال", self.latest_text())
        with self.sessions() as session:
            self.assertIsNone(session.get(ConsultationBooking, slot_id))
        self.callback("feature:consultations:1")
        self.message(CONTACT_BUTTON, user=student_user)
        self.assertIn(CONSULTATION_BUTTON, self.button_texts(self.last_payload_for(student_user)))
        self.callback(confirmation, user=student_user)
        self.assertIn("ثبت شد", self.latest_text())
        with self.sessions() as session:
            self.assertIsNone(session.get(GuardianAccount, student_user))
            self.assertEqual(student_user, session.get(ConsultationBooking, slot_id).booked_by)

    def test_consultation_booking_and_scoped_excel(self):
        owner = self.config.admin_id
        bit = PERMISSIONS["consultation"][0]
        with self.sessions.begin() as session:
            student = session.get(Student, self.student_id)
            student.bale_user_id = student.chat_id = 54
            other = Student(national_id="0012345679", full_name="خانواده دوم", phone="09123456780")
            foreign = Student(national_id="0012345680", full_name="خانواده کلاس دیگر", phone="09123456781")
            other_room = Classroom(title="علوم")
            session.add_all([other, foreign, other_room, Mentor(user_id=71, name="مربی"),
                             Mentor(user_id=72, name="مربی کلاس دیگر")])
            session.add_all(GuardianAccount(user_id=guardian) for guardian in (50, 51, 52, 53))
            session.flush()
            session.add_all([
                Enrollment(classroom_id=self.class_id, student_id=other.id),
                Enrollment(classroom_id=other_room.id, student_id=foreign.id),
                GuardianLink(student_id=self.student_id, guardian_id=50),
                GuardianLink(student_id=self.student_id, guardian_id=51),
                GuardianLink(student_id=other.id, guardian_id=52),
                GuardianLink(student_id=foreign.id, guardian_id=53),
                MentorClass(mentor_id=71, classroom_id=self.class_id, permissions=0),
                MentorClass(mentor_id=72, classroom_id=other_room.id, permissions=bit),
            ])
        self.message("/consultation", user=owner)
        self.assertIn("کلاس را انتخاب", self.latest_text())
        self.callback(f"cs:new:{self.class_id}")
        self.message("=عنوان مشاوره", user=owner)
        self.message("گفت‌وگو درباره پیشرفت تحصیلی", user=owner)
        self.callback(f"cs:input:auto:{self.current_nonce()}")
        day = local_time(utcnow() + timedelta(days=2)).split()[0]
        self.message(f"{day} 17:00-18:00 10", user=owner)
        save = f"cs:save:{self.current_nonce()}"
        self.callback(save)
        self.callback(save)
        with self.sessions() as session:
            consultation_id = session.scalars(select(Consultation.id)).one()
            slots = list(session.scalars(select(ConsultationSlot.id).order_by(ConsultationSlot.starts_at)))
            self.assertEqual(6, len(slots))
        for guardian in (50, 51, 52, 53):
            self.message("/family", user=guardian)
        self.callback(f"cf:slots:{consultation_id}:0", user=53)
        self.assertIn("در دسترس نیست", self.latest_text())
        for account in (54, 52):
            self.callback(f"cf:pick:{consultation_id}:{slots[0]}", user=account)
        self.callback(f"cf:book:{consultation_id}:{slots[0]}:{self.current_nonce(54)}", user=54)
        self.assertIn("ثبت شد", self.latest_text())
        self.callback(f"cf:book:{consultation_id}:{slots[0]}:{self.current_nonce(52)}", user=52)
        self.assertIn("دیگر آزاد نیست", self.latest_text())
        self.callback(f"cf:slots:{consultation_id}:0", user=52)
        self.assertFalse(any("17:00" in label for label in self.button_texts(self.last_payload_for(52))))
        self.callback(f"cf:pick:{consultation_id}:{slots[1]}", user=51)
        self.assertIn("نوبت ثبت‌شده خانواده", self.latest_text())
        with self.sessions() as session:
            self.assertEqual(54, session.scalars(select(ConsultationBooking.booked_by)).one())

        export = f"cs:export:{consultation_id}"
        self.callback(export, user=71)
        self.assertIn("مجاز نیست", self.latest_text())
        self.callback(f"ed:perm:71:{self.class_id}:{list(PERMISSIONS).index('consultation')}:1")
        self.callback(export, user=72)
        self.assertIn("مجاز نیست", self.latest_text())
        self.callback(export, user=71)
        self.callback(export)
        with self.sessions() as session:
            files = list(session.scalars(select(Outbox).where(Outbox.method == "sendDocument").order_by(Outbox.id)))
            self.assertEqual([71, owner], [item.payload["chat_id"] for item in files])
            book = load_workbook(BytesIO(base64.b64decode(files[0].payload["_file"]["content"])))
            self.assertEqual("s", book.active["A2"].data_type)
            self.assertEqual("=عنوان مشاوره", book.active["A2"].value)
            self.assertEqual(("رزرو شده", "دانش آموز", "54"), tuple(cell.value for cell in book.active[2][3:6]))
            self.assertEqual("آزاد", book.active["D3"].value)
        self.callback(f"ed:perm:71:{self.class_id}:{list(PERMISSIONS).index('consultation')}:0")
        while self.runner.deliver_one():
            pass
        self.assertEqual([owner], [payload["chat_id"] for method, payload in self.api.calls if method == "sendDocument"])

    def add_admin(self, user=26):
        self.callback("admin_add")
        self.message(str(user), user=self.config.admin_id)
        self.callback("confirm:" + self.current_nonce())

    def create_record(self, code, description, user=None):
        user = self.config.admin_id if user is None else user
        self.callback(f"record:{self.class_id}", user=user)
        self.message("0012345678", user=user)
        self.message(code, user=user)
        self.message(description, user=user)
        nonce = self.current_nonce(user)
        self.callback("confirm:" + nonce, user=user)
        return nonce

    def pending(self, kind="attendance", status="حاضر"):
        row = {"national_id": "0012345678", "name": "دانش آموز"}
        if kind == "attendance":
            row["status"] = status
        elif kind == "students":
            row["phone"] = "09123456789"
        else:
            row.update(code="OFF-20", description="دوره اول")
        return {"kind": kind, "classroom_id": self.class_id,
                "session_date": excel.today()[0].isoformat(), "rows": [row]}

    def confirm_education(self, user=None, prefix="ed"):
        action = f"{prefix}:confirm:{self.current_nonce(user)}"
        self.callback(action, user=user)
        return action

    def educational_fixture(self, mentor=41, permissions=()):
        with self.sessions.begin() as session:
            other = Classroom(title="علوم")
            session.add_all([other, Mentor(user_id=mentor, name="مربی")])
            session.flush()
            session.add(MentorClass(mentor_id=mentor, classroom_id=self.class_id,
                                    permissions=sum(PERMISSIONS[key][0] for key in permissions)))
            return other.id

    def test_delete_mentor_preserves_educational_and_meeting_history(self):
        other = self.educational_fixture(permissions=("reports",))
        self.callback(f"ed:reportnew:{self.class_id}", user=41)
        self.message("موضوع\nحضور\nفعالیت\nاقدام بعدی", user=41)
        self.confirm_education(41)
        with self.sessions.begin() as session:
            session.add(MentorClass(mentor_id=41, classroom_id=other))
            session.add(MentorRegistration(national_id="1234567890", name="مربی", phone="09123456789", user_id=41))
            section = MeetingSection(title="مربیان")
            session.add(section)
            session.flush()
            meeting = ParentMeeting(section_id=section.id, topic="جلسه", location="کلاس", starts_at=utcnow())
            session.add(meeting)
            session.flush()
            meeting_id = meeting.id
            session.add(MentorMeetingStage(mentor_id=41, meeting_id=meeting_id, revision=1, stage="initial",
                                           response="yes", responded_at=utcnow()))
        self.callback("ed:delmentor:41", user=41)
        self.callback("ed:delmentor:41")
        with self.sessions() as session:
            self.assertIsNotNone(session.get(Mentor, 41))
        confirm = self.confirm_education()
        self.callback(confirm)
        self.callback(f"ed:reportnew:{self.class_id}", user=41)
        with self.sessions() as session:
            self.assertIsNone(session.get(Mentor, 41))
            self.assertIsNone(session.get(MentorRegistration, "1234567890"))
            self.assertIsNone(session.get(MentorClass, (41, self.class_id)))
            self.assertIsNone(session.get(MentorClass, (41, other)))
            self.assertEqual(session.get(Conversation, 41).data, {})
            self.assertEqual(session.scalars(select(SessionReport.actor_id)).one(), 41)
            self.assertEqual(session.get(MentorMeetingStage, (meeting_id, 1, 41, "initial")).response, "yes")

    def test_manual_enrollment_without_excel_and_existing_profile_is_unchanged(self):
        other = self.educational_fixture()
        owner = self.config.admin_id
        self.callback("feature:excel:0")
        self.callback(f"ed:addstudent:{self.class_id}")
        self.message("۰۰۱۲۳۴۵۶۸۰", user=owner)
        self.message("دانش‌آموز جدید\n-\n۰۹۱۲۳۴۵۶۷۸۱", user=owner)
        confirm = self.confirm_education()
        self.callback(confirm)
        self.callback(f"ed:addstudent:{other}")
        self.message("0012345678", user=owner)
        self.confirm_education()
        self.callback(f"ed:addstudent:{other}", user=41)
        self.message("0012345681", user=41)
        with self.sessions() as session:
            student = session.scalar(select(Student).where(Student.national_id == "0012345680"))
            self.assertEqual((student.full_name, student.phone, student.father_phone),
                             ("دانش‌آموز جدید", "", "09123456781"))
            self.assertIsNotNone(session.get(Enrollment, (self.class_id, student.id)))
            self.assertIsNotNone(session.get(Enrollment, (other, self.student_id)))
            self.assertEqual(session.get(Student, self.student_id).phone, "09123456789")
            self.assertIsNone(session.scalar(select(Student.id).where(Student.national_id == "0012345681")))

    def test_attendance_staff_gets_only_assigned_attendance_and_read_only_contacts(self):
        owner = self.config.admin_id
        self.login_student()
        self.callback("ed:addattendance")
        self.message("مسئول نمونه\n51", user=owner)
        self.confirm_education()
        self.callback(f"ed:mclass:51:{self.class_id}")
        self.confirm_education()
        for flag in ("attendance", "family", "behavior"):
            index = list(PERMISSIONS).index(flag)
            self.callback(f"ed:perm:51:{self.class_id}:{index}:1")
        self.message("/start", user=51)
        buttons = self.button_texts(self.last_payload_for(51))
        self.assertIn(ATTENDANCE_STAFF_BUTTON, buttons)
        self.assertNotIn(MENTOR_PANEL, buttons)
        self.callback(f"ed:attendancecontact:{self.class_id}:{self.student_id}", user=51)
        self.assertIn("09111111111", self.latest_text())
        self.assertNotIn("ارسال پیام در بله", self.button_texts(self.last_payload_for(51)))
        self.callback(f"ed:familymsg:{self.class_id}:{self.student_id}", user=51)
        self.assertIn("مجاز نیست", self.latest_text())
        self.message(CONSULTATION_BUTTON, user=51)
        self.assertIn("فقط به پنل حضور و غیاب", self.latest_text())
        self.callback("feature:attendance_staff:0")
        self.callback(f"ed:attendancecontact:{self.class_id}:{self.student_id}", user=51)
        self.assertNotIn("09111111111", self.latest_text())

    def test_student_observations_and_previous_week_exports(self):
        from schoolbot.education_records import previous_week

        self.educational_fixture(permissions=("attendance", "early", "behavior"))
        for kind, body in (("behavior", "همکاری با همکلاسی"), ("early", "ویزیت پزشکی")):
            self.callback(f"ed:{kind}add:{self.class_id}:{self.student_id}", user=41)
            self.message(body, user=41)
            self.confirm_education(41)
            self.callback(f"ed:{kind}view:{self.class_id}:{self.student_id}:0", user=41)
            self.assertIn(body, self.latest_text())
            self.callback(f"ed:{kind}export:{self.class_id}", user=41)
            with self.sessions() as session:
                item = session.scalars(select(Outbox).where(Outbox.method == "sendDocument").order_by(Outbox.id.desc())).first()
                content = base64.b64decode(item.payload["_file"]["content"])
            book = load_workbook(BytesIO(content))
            self.assertEqual(book.active["E2"].value, body)
            book.close()
        today = excel.today()[0]
        with self.sessions.begin() as session:
            self.assertEqual(len(session.scalars(select(StudentObservation)).all()), 2)
            for day, label in ((previous_week(today)[0], "در محدوده"), (today, "خارج محدوده")):
                session.add(Attendance(classroom_id=self.class_id, student_id=self.student_id, session_date=day,
                                       jalali_date=label, status="غایب"))
        self.callback("ed:weekall:0")
        self.assertIn("در محدوده", self.latest_text())
        self.assertNotIn("خارج محدوده", self.latest_text())
        self.callback("ed:weekallxlsx")
        with self.sessions() as session:
            item = session.scalars(select(Outbox).where(Outbox.dedupe_key.startswith("edweekly:"))).one()
            book = load_workbook(BytesIO(base64.b64decode(item.payload["_file"]["content"])))
            self.assertEqual(book.active.max_row, 2)
            self.assertEqual(book.active["D2"].value, "در محدوده")
            book.close()

    def test_coin_deduction_edit_media_and_report_colors(self):
        owner = self.config.admin_id
        self.login_student()
        self.callback(self.coin_preview(self.coin_category()))
        with self.sessions() as session:
            award_id = session.scalars(select(CoinAward.id)).one()

        def button_data(label):
            rows = self.last_payload_for(owner)["reply_markup"]["inline_keyboard"]
            return next(button["callback_data"] for row in rows for button in row if button["text"] == label)

        self.callback(f"coins:adjust:{self.class_id}:{award_id}")
        self.callback(button_data("ویرایش دستی مقدار"))
        self.message("۱۸", user=owner)
        cancelled = button_data("✅ تأیید امتیاز ویرایش‌شده")
        self.callback(button_data("لغو"))
        self.callback(cancelled)
        with self.sessions() as session:
            self.assertEqual(session.get(CoinAward, award_id).amount, 15)

        self.callback(f"coins:adjust:{self.class_id}:{award_id}")
        self.callback(button_data("ویرایش دستی مقدار"))
        self.message("۲۰", user=owner)
        self.assertIn("مقدار جدید: +20 سکه", self.latest_text())
        with self.sessions() as session:
            self.assertEqual(session.get(CoinAward, award_id).amount, 15)
        confirm = button_data("✅ تأیید امتیاز ویرایش‌شده")
        self.callback(confirm)
        self.assertIn("امتیاز ویرایش‌شده تأیید شد", self.latest_text())
        self.callback(confirm)
        with self.sessions() as session:
            self.assertEqual(session.get(CoinAward, award_id).amount, 20)
            self.assertEqual(session.scalar(select(func.count()).select_from(Audit).where(
                Audit.action == "coin_award_adjust",
            )), 1)
        self.callback(f"coins:deduct:{self.class_id}:{self.student_id}")
        self.message("۷\nتمرین تحویل نشد", user=owner)
        self.confirm_education(prefix="coins")
        self.assertIn("7 سکه از موجودی شما کسر شد", self.last_payload_for(25)["text"])
        self.callback("coins:media")
        self.message(user=owner, sticker={"file_id": "test-sticker"})
        self.message(COINS_STUDENT_BUTTON)
        self.assertIn("موجودی: 13", self.latest_text())
        self.assertIn("تمرین تحویل نشد", self.latest_text())
        with self.sessions() as session:
            media = session.scalars(select(Outbox).where(Outbox.method == "sendSticker")).one()
            self.assertEqual(media.payload, {"chat_id": 25, "sticker": "test-sticker"})
        self.callback(f"coins:report:{self.class_id}")
        with self.sessions() as session:
            item = session.scalars(select(Outbox).where(Outbox.method == "sendDocument")).one()
            book = load_workbook(BytesIO(base64.b64decode(item.payload["_file"]["content"])))
            sheet = book["ریز امتیازات"]
            self.assertEqual((sheet["D2"].value, sheet["D3"].value), (-7, 20))
            self.assertEqual((sheet["D2"].fill.fgColor.rgb[-6:], sheet["D3"].fill.fgColor.rgb[-6:]), ("FFC7CE", "FFE699"))
            book.close()

    def test_consultation_manual_notice_targets_selected_linked_families(self):
        owner = self.config.admin_id
        self.educational_fixture(permissions=("consultation",))
        self.login_student()
        with self.sessions.begin() as session:
            other = Student(national_id="0012345679", full_name="دانش‌آموز دوم", phone="")
            session.add_all([other, GuardianAccount(user_id=51, chat_id=51), GuardianAccount(user_id=52, chat_id=52)])
            session.flush()
            session.add_all([Enrollment(classroom_id=self.class_id, student_id=other.id),
                             GuardianLink(student_id=self.student_id, guardian_id=51),
                             GuardianLink(student_id=other.id, guardian_id=52)])
        self.callback(f"cs:message:{self.class_id}", user=41)
        self.message("زمان مشاوره را هماهنگ کنید.", user=41)
        self.callback(f"cs:noticepick:{self.current_nonce(41)}", user=41)
        self.message("۰۰۱۲۳۴۵۶۷۸", user=41)
        confirm = f"cs:noticesend:{self.current_nonce(41)}"
        self.callback(confirm, user=41)
        self.callback(confirm, user=41)
        while self.runner.deliver_one():
            pass
        self.assertEqual([payload["chat_id"] for method, payload in self.api.calls if method == "sendMessage"
                          and payload.get("text") == "مشاوره\n\nزمان مشاوره را هماهنگ کنید."], [25])
        self.callback("cs:message:0", user=41)
        self.assertIn("فقط برای مدیریت", self.latest_text())
        self.callback("cs:message:0", user=owner)
        self.message("مشاوره همگانی", user=owner)
        self.callback(f"cs:noticeall:{self.current_nonce()}")
        self.callback(f"cs:noticesend:{self.current_nonce()}")
        while self.runner.deliver_one():
            pass
        self.assertEqual(sorted(payload["chat_id"] for method, payload in self.api.calls if method == "sendMessage"
                                and payload.get("text") == "مشاوره\n\nمشاوره همگانی"), [25, 52])

    def test_negative_category_award_notifies_after_confirmation(self):
        self.login_student()
        owner = self.config.admin_id
        self.educational_fixture(permissions=("coins",))
        self.callback("coins:newnegative")
        self.message("دیر رسیدن", user=owner)
        self.message("۵", user=owner)
        with self.sessions() as session:
            category = session.scalars(select(CoinCategory)).one()
            self.assertTrue(category.negative)
            category_id = category.id
        self.callback(f"coins:negative:{self.class_id}:0", user=41)
        self.assertTrue(any("دیر رسیدن" in label for label in self.button_texts(self.last_payload_for(41))))
        self.callback(f"coins:preview:{self.class_id}:{category_id}:{self.student_id}", user=41)
        self.message("تأخیر در شروع کلاس", user=41)
        action = self.confirm_education(41, prefix="coins")
        self.callback(action, user=41)
        self.assertIn("5 سکه از موجودی شما کسر شد", self.last_payload_for(25)["text"])
        self.assertIn("تأخیر در شروع کلاس", self.last_payload_for(25)["text"])
        with self.sessions() as session:
            self.assertEqual(session.scalars(select(CoinAward)).one().amount, 5)

    def test_late_arrival_is_calculated_announced_and_exported(self):
        from schoolbot.service import TEHRAN

        self.login_student()
        self.educational_fixture(permissions=("attendance",))
        today = excel.today()[0]
        morning = datetime.combine(today, datetime.min.time(), tzinfo=TEHRAN).replace(hour=9)

        def save(choice, at):
            self.callback(f"ed:roll:{self.class_id}", user=41)
            nonce = self.current_nonce(41)
            self.callback(f"ed:rollmark:{nonce}:{self.student_id}:0:{choice}", user=41)
            self.callback(f"ed:rollreview:{nonce}", user=41)
            with patch("schoolbot.service.utcnow", return_value=at):
                self.confirm_education(41)

        save(1, morning)
        save(1, morning + timedelta(minutes=3))
        save(0, morning + timedelta(minutes=12, seconds=7))
        self.assertIn("حاضر با تأخیر", self.last_payload_for(25)["text"])
        self.assertIn("00:12:07", self.last_payload_for(25)["text"])
        self.callback(f"ed:lateexport:{self.class_id}", user=41)
        self.callback(f"export:attendance:{self.class_id}")
        with self.sessions() as session:
            row = session.scalars(select(Attendance)).one()
            self.assertEqual((row.status, row.late_seconds), ("حاضر", 727))
            items = session.scalars(select(Outbox).where(Outbox.method == "sendDocument").order_by(Outbox.id)).all()
            for item, cell in zip(items, ("F2", "D2"), strict=True):
                book = load_workbook(BytesIO(base64.b64decode(item.payload["_file"]["content"])))
                self.assertEqual(book.active[cell].value, "00:12:07")
                book.close()

    def test_smart_reminder_multiple_classes_deduplicates_and_requires_admin(self):
        owner = self.config.admin_id
        with self.sessions.begin() as session:
            other = Classroom(title="علوم")
            third = Classroom(title="تاریخ")
            extra = Student(national_id="0000000000", full_name="عضو علوم", phone="", bale_user_id=26, chat_id=26)
            excluded = Student(national_id="0000000001", full_name="عضو تاریخ", phone="", bale_user_id=27, chat_id=27)
            session.add_all([other, third, extra, excluded])
            session.flush()
            second_id = other.id
            session.add_all([Enrollment(classroom_id=other.id, student_id=self.student_id),
                             Enrollment(classroom_id=other.id, student_id=extra.id),
                             Enrollment(classroom_id=third.id, student_id=excluded.id)])
        self.login_student()
        self.callback("sr:new", user=25)
        self.assertIn("مجاز نیست", self.latest_text())
        self.message(REMINDER_BUTTON, user=owner)
        self.assertIn("پیام یا یادآوری متنی", " ".join(self.button_texts(self.last_payload_for(owner))))
        self.callback("sr:new")
        for classroom_id in (self.class_id, second_id):
            self.callback(f"sr:toggle:{classroom_id}:0")
        self.callback("sr:next")
        self.callback("sr:audience:students")
        self.message("فردا کتاب بخوانید.", user=owner)
        self.callback("sr:now")
        self.assertIn("2 گیرنده", self.latest_text())
        confirm = "sr:save:" + self.current_nonce()
        self.callback(confirm)
        self.callback(confirm)
        while self.runner.deliver_one():
            pass
        self.assertEqual(sorted(payload["chat_id"] for _, payload in self.api.calls
                                if payload.get("text", "").startswith("🔔 یادآوری\n")), [25, 26])
        with self.sessions() as session:
            self.assertEqual(session.scalar(select(func.count()).select_from(SmartReminder)), 1)

    def test_smart_reminder_photo_size_caption_and_scheduled_delivery(self):
        owner = self.config.admin_id
        self.login_student()
        self.callback("sr:new")
        self.callback(f"sr:toggle:{self.class_id}:0")
        self.callback("sr:next")
        self.callback("sr:audience:students")
        self.message(user=owner, photo=[{"file_id": "declared-large", "file_size": PHOTO_LIMIT + 1}])
        self.assertIn("حداکثر ۲ مگابایت", self.latest_text())
        self.assertEqual(self.api.photo_checks, [])
        self.api.photo_sizes["actual-large"] = PHOTO_LIMIT + 1
        self.message(user=owner, photo=[{"file_id": "actual-large", "file_size": 100}])
        self.assertIn("حداکثر ۲ مگابایت", self.latest_text())
        self.api.photo_sizes["accepted"] = PHOTO_LIMIT
        self.message(user=owner, photo=[{"file_id": "accepted"}], caption="پوستر برنامه")
        self.assertEqual(self.api.photo_checks, [("actual-large", PHOTO_LIMIT), ("accepted", PHOTO_LIMIT)])
        self.message(local_time(utcnow() + timedelta(days=1)), user=owner)
        self.assertIn("پیوست: عکس", self.latest_text())
        self.callback("sr:save:" + self.current_nonce())
        while self.runner.deliver_one():
            pass
        self.assertFalse(any(method == "sendPhoto" for method, _ in self.api.calls))
        with self.sessions.begin() as session:
            item = session.scalars(select(Outbox).where(Outbox.dedupe_key.startswith("sr:"))).one()
            self.assertEqual(item.method, "sendPhoto")
            item.available_at = utcnow() - timedelta(seconds=1)
        self.assertTrue(self.runner.deliver_one())
        self.assertIn(("sendPhoto", {"chat_id": 25, "photo": "accepted", "caption": "🔔 یادآوری\n\nپوستر برنامه"}), self.api.calls)

    def test_smart_reminder_scheduled_cancellation(self):
        owner = self.config.admin_id
        self.login_student()
        self.callback("sr:new")
        self.callback(f"sr:toggle:{self.class_id}:0")
        self.callback("sr:next")
        self.callback("sr:audience:students")
        self.message("آزمون", user=owner)
        self.message(local_time(utcnow() + timedelta(days=1)), user=owner)
        self.callback("sr:save:" + self.current_nonce())
        while self.runner.deliver_one():
            pass
        with self.sessions() as session:
            pending = session.scalars(select(Outbox).where(Outbox.dedupe_key.startswith("sr:"))).one()
            self.assertEqual(pending.status, "pending")
            identifier = session.scalar(select(SmartReminder.id))
        self.callback(f"sr:stop:{identifier}")
        with self.sessions() as session:
            pending = session.scalars(select(Outbox).where(Outbox.dedupe_key.startswith("sr:"))).one()
            self.assertEqual((pending.status, pending.payload), ("expired", {}))

    def test_smart_reminder_meeting_targets_only_selected_classes_and_expires_after_edit(self):
        from schoolbot.education_models import GuardianAccount

        owner = self.config.admin_id
        with self.sessions.begin() as session:
            section = MeetingSection(title="عمومی")
            other = Classroom(title="علوم")
            outsider = Student(national_id="0000000000", full_name="عضو علوم", phone="")
            session.add_all([section, other, outsider, GuardianAccount(user_id=55, chat_id=55),
                             GuardianAccount(user_id=56, chat_id=56)])
            session.flush()
            meeting = ParentMeeting(section_id=section.id, topic="معارفه", location="سالن",
                                    starts_at=utcnow() + timedelta(days=3))
            session.add(meeting)
            session.flush()
            meeting_id = meeting.id
            session.add_all([Enrollment(classroom_id=other.id, student_id=outsider.id),
                             GuardianLink(student_id=outsider.id, guardian_id=56),
                             GuardianLink(student_id=self.student_id, guardian_id=55),
                             ParentMeetingClass(meeting_id=meeting.id, classroom_id=self.class_id),
                             ParentMeetingClass(meeting_id=meeting.id, classroom_id=other.id)])
        self.callback(f"sr:pick:{meeting_id}")
        self.callback(f"sr:toggle:{self.class_id}:0")
        self.callback("sr:next")
        self.api.photo_sizes["meeting-poster"] = 100
        self.message(user=owner, photo=[{"file_id": "meeting-poster"}])
        self.callback("sr:now")
        self.callback("sr:save:" + self.current_nonce())
        with self.sessions.begin() as session:
            notice = session.scalars(select(Outbox).where(Outbox.dedupe_key.startswith("sr:"))).one()
            self.assertEqual(notice.method, "sendPhoto")
            self.assertIn("معارفه", notice.payload["caption"])
            self.assertEqual(notice.payload["chat_id"], 55)
            self.assertEqual(notice.payload["reply_markup"]["inline_keyboard"][0][0]["callback_data"], f"pf:view:{meeting_id}")
            session.get(ParentMeeting, meeting_id).revision += 1
        while self.runner.deliver_one():
            pass
        with self.sessions() as session:
            self.assertEqual(session.scalar(select(Outbox.status).where(Outbox.dedupe_key.startswith("sr:"))), "expired")

    def test_mentor_excel_registration_logs_in_with_national_id_and_phone(self):
        owner = self.config.admin_id
        self.callback("ed:uploadmentor")
        book = load_workbook(BytesIO(excel.workbook("mentors")))
        self.assertEqual(book.active["B2"].number_format, "@")
        self.assertEqual(book.active["C2"].number_format, "@")
        book.active["A2"] = "مربی نمونه"
        book.active["B2"] = 12345679
        book.active["C2"] = 9123456789
        book.active["D2"].number_format = "@"
        content = BytesIO()
        book.save(content)
        self.api.content = content.getvalue()
        self.message(user=owner, document={"file_id": "fixture"})
        confirm = self.last_payload_for(owner)["reply_markup"]["inline_keyboard"][0][0]["callback_data"]
        with self.sessions() as session:
            self.assertIsNone(session.get(MentorRegistration, "0012345679"))
        self.callback(confirm)
        self.assertIn("ثبت یا به‌روزرسانی: 1", self.latest_text())
        self.callback("ed:pendingmentors:0")
        self.assertIn("مربی نمونه", self.latest_text())
        self.callback(confirm)
        self.assertIn("قبلاً ثبت شده", self.latest_text())
        with self.sessions() as session:
            registration = session.get(MentorRegistration, "0012345679")
            self.assertIsNone(registration.user_id)
            self.assertIsNone(registration.activation_hash)
            self.assertEqual(session.scalar(select(func.count()).select_from(Outbox)
                                            .where(Outbox.method == "sendDocument")), 1)
        self.message("/start", user=41)
        self.assertIn("کد ملی", self.latest_text())
        self.message("۰۰۱۲۳۴۵۶۷۹", user=41)
        self.assertIn("شماره تماس", self.latest_text())
        self.message("0012345679", user=42)
        self.message("09111111111", user=41)
        self.assertIn("مطابقت ندارد", self.latest_text())
        with self.sessions() as session:
            self.assertIsNone(session.get(Mentor, 41))
        self.message("۰۹۱۲۳۴۵۶۷۸۹", user=41)
        self.assertIn("خوش آمدید", self.latest_text())
        self.assertEqual(self.last_payload_for(41)["reply_markup"]["keyboard"][0][0]["text"], MENTOR_PANEL)
        self.message("09123456789", user=42)
        self.assertIn("قابل استفاده نیست", self.latest_text())
        with self.sessions() as session:
            registration = session.get(MentorRegistration, "0012345679")
            self.assertEqual((registration.user_id, registration.phone), (41, "09123456789"))
            self.assertIsNone(session.get(Mentor, 42))
        self.callback("ed:pendingmentors:0")
        self.assertIn("موردی برای نمایش نیست", self.latest_text())
        self.callback("ed:uploadmentor")
        self.api.content = excel.workbook("mentors", [("نام جایگزین", "0012345679", "09333333333")])
        self.message(user=owner, document={"file_id": "fixture"})
        self.callback("mi:" + self.current_nonce())
        self.assertIn("حساب‌های قبلاً متصل (بدون تغییر): 1", self.latest_text())
        with self.sessions() as session:
            registration = session.get(MentorRegistration, "0012345679")
            self.assertEqual((registration.name, registration.phone), ("مربی نمونه", "09123456789"))

    def test_manual_mentor_registration_validates_and_requires_admin_confirmation(self):
        owner = self.config.admin_id
        self.message(MENTOR_ADMIN, user=owner)
        self.assertIn("ثبت دستی مربی", self.button_texts(self.last_payload_for(owner)))
        self.callback("ed:add", user=41)
        self.assertIn("مجاز نیست", self.latest_text())
        self.callback("ed:add")
        self.message("احمدی\n۱۲۳\n۰۹۱۲۳۴۵۶۷۸۹", user=owner)
        self.assertIn("۱۰ رقم", self.latest_text())
        self.message("احمدی\n۰۰۱۲۳۴۵۶۷۹\n۱۲۳", user=owner)
        self.assertIn("۱۰ تا ۱۵ رقم", self.latest_text())
        self.message("احمدی\n۰۰۱۲۳۴۵۶۷۹\n۰۹۱۲۳۴۵۶۷۸۹", user=owner)
        with self.sessions() as session:
            self.assertIsNone(session.get(MentorRegistration, "0012345679"))
        self.confirm_education()
        self.assertIn("مربی ثبت شد", self.latest_text())
        self.message("0012345679", user=41)
        self.message("09123456789", user=41)
        with self.sessions() as session:
            self.assertEqual(session.get(Mentor, 41).name, "احمدی")
        self.callback("ed:add")
        self.message("جعفری\n0012345679\n09333333333", user=owner)
        self.confirm_education()
        self.assertIn("اطلاعات تغییر نکرد", self.latest_text())
        with self.sessions() as session:
            registration = session.get(MentorRegistration, "0012345679")
            self.assertEqual((registration.name, registration.phone), ("احمدی", "09123456789"))

    def test_mentor_full_access_at_creation_by_id_preserves_role_and_class_controls(self):
        owner = self.config.admin_id
        with self.sessions.begin() as session:
            session.add(Classroom(title="علوم"))
        self.callback("ed:addbyid")
        self.message("مربی کامل\n41", user=owner)
        self.assertIn(f"ثبت با {FULL_ACCESS_LABEL}", self.button_texts(self.last_payload_for(owner)))
        action = f"ed:fullcreate:{self.current_nonce()}"
        self.callback(action, user=41)
        self.callback(action)
        self.callback(action)
        with self.sessions.begin() as session:
            mentor = session.get(Mentor, 41)
            self.assertIsNone(mentor.first_login_at)
            assignments = session.scalars(select(MentorClass).where(MentorClass.mentor_id == 41)).all()
            self.assertEqual([item.permissions for item in assignments], [ALL_MENTOR_PERMISSIONS] * 2)
            new_class = Classroom(title="کلاس جدید")
            session.add(new_class)
            session.flush()
            new_class_id = new_class.id
        self.callback(f"ed:unassign:41:{self.class_id}")
        with self.sessions() as session:
            self.assertIsNone(session.get(MentorClass, (41, new_class_id)))
            self.assertIsNone(session.get(MentorClass, (41, self.class_id)))
        self.callback("ed:fullaccess:41")
        self.confirm_education()
        with self.sessions() as session:
            self.assertEqual(session.get(MentorClass, (41, new_class_id)).permissions, ALL_MENTOR_PERMISSIONS)
        self.callback("ed:addattendance")
        self.message("مسئول حضور\n42", user=owner)
        self.assertNotIn(f"ثبت با {FULL_ACCESS_LABEL}", self.button_texts(self.last_payload_for(owner)))
        self.callback(f"ed:fullcreate:{self.current_nonce()}")
        self.confirm_education()
        self.callback("ed:fullaccess:42")
        with self.sessions() as session:
            self.assertTrue(session.get(Mentor, 42).attendance_only)
            self.assertIsNone(session.get(MentorClass, (42, self.class_id)))

    def test_pending_mentor_full_access_applies_only_after_successful_login(self):
        owner = self.config.admin_id
        self.callback("ed:add")
        self.message("مربی دستی\n0012345679\n09123456789", user=owner)
        self.callback(f"ed:fullcreate:{self.current_nonce()}")
        self.callback("ed:uploadmentor")
        self.api.content = excel.workbook("mentors", [("مربی اکسل", "0012345680", "09333333333")])
        self.message(user=owner, document={"file_id": "fixture"})
        self.callback(f"mi:{self.current_nonce()}:full")
        self.message("0012345679", user=41)
        self.message("09111111111", user=41)
        with self.sessions() as session:
            self.assertIsNone(session.get(Mentor, 41))
            self.assertTrue(session.get(MentorRegistration, "0012345679").full_access)
        self.message("09123456789", user=41)
        self.message("0012345680", user=42)
        self.message("09333333333", user=42)
        with self.sessions() as session:
            for user in (41, 42):
                self.assertIsNotNone(session.get(Mentor, user).first_login_at)
                self.assertEqual(session.get(MentorClass, (user, self.class_id)).permissions, ALL_MENTOR_PERMISSIONS)

    def test_mentor_login_report_combines_pending_and_linked_accounts(self):
        self.message("/id", user=41)
        with self.sessions.begin() as session:
            session.add_all([Mentor(user_id=41, name="مربی با شناسه"), Mentor(user_id=42, name="مربی متصل قدیمی")])
            session.flush()
            session.add_all([
                MentorRegistration(national_id="0012345679", name="مربی در انتظار", phone="09123456789"),
                MentorRegistration(national_id="0012345680", name="مربی متصل قدیمی", phone="09333333333", user_id=42),
            ])
        self.callback("ed:pendingmentors:0")
        report = self.latest_text()
        self.assertIn("تعداد: 2", report)
        self.assertIn("مربی در انتظار", report)
        self.assertIn("مربی با شناسه", report)
        self.assertNotIn("مربی متصل قدیمی", report)
        self.assertNotIn("0012345679", report)
        self.assertNotIn("09123456789", report)
        self.callback("ed:enteredmentors:0", user=41)
        self.assertIn("فقط ادمین", self.latest_text())
        self.message("/id", user=41)
        self.message("/start", user=41, chat_type="group")
        with self.sessions() as session:
            self.assertIsNone(session.get(Mentor, 41).first_login_at)
        self.message("/start", user=41)
        self.callback("ed:enteredmentors:0")
        self.assertIn("تعداد: 2", self.latest_text())
        self.assertIn("مربی با شناسه", self.latest_text())
        self.assertIn("مربی متصل قدیمی", self.latest_text())
        self.callback("ed:pendingmentors:0")
        self.assertIn("تعداد: 1", self.latest_text())
        self.assertNotIn("مربی با شناسه", self.latest_text())

    def test_mentor_phone_attempts_are_limited_across_restarts(self):
        with self.sessions.begin() as session:
            session.add(MentorRegistration(national_id="0012345679", name="مربی نمونه", phone="09123456789",
                                           activation_hash="legacy"))
        self.message("0012345679", user=41)
        for _index in range(9):
            self.message("09111111111", user=41)
        self.message("09123456789", user=41)
        self.assertIn("بیش از حد", self.latest_text())
        self.message("/start", user=41)
        self.message("0012345679", user=41)
        self.assertIn("بیش از حد", self.latest_text())
        with self.sessions() as session:
            self.assertIsNone(session.get(Mentor, 41))

    def test_shared_national_id_can_still_use_student_login(self):
        with self.sessions.begin() as session:
            session.add(MentorRegistration(national_id="0012345678", name="مربی نمونه", phone="09123456789"))
        self.message("0012345678")
        keyboard = self.last_payload_for(25)["reply_markup"]["keyboard"]
        self.message(keyboard[0][0]["text"])
        self.assertIn("شماره تماس فعال پدر", self.latest_text())

    def login_student(self, user=25):
        self.message("0012345678", user=user)
        self.message("09111111111", user=user)
        self.message("09222222222", user=user)
        self.message("هفتم", user=user)
        self.message("مدرسه هدایت", user=user)

    def test_student_can_refresh_menu_when_an_enabled_feature_is_not_visible_yet(self):
        self.login_student()
        self.callback("feature:contacts:0")
        self.message(CONTACT_BUTTON)
        payload = self.last_payload_for(25)
        self.assertNotIn(CONTACT_BUTTON, self.button_texts(payload))
        self.assertIn(REFRESH_BUTTON, self.button_texts(payload))
        self.callback("feature:contacts:1")
        self.assertEqual(self.last_payload_for(25), payload)
        self.message(REFRESH_BUTTON)
        self.assertIn([{"text": CONTACT_BUTTON}, {"text": REFRESH_BUTTON}],
                      self.last_payload_for(25)["reply_markup"]["keyboard"])

    def test_family_phones_and_mentor_coin_permissions_are_class_scoped(self):
        other = self.educational_fixture(permissions=("family", "coins"))
        data = excel.workbook("students", [("دانش آموز", "0012345678", "09123456789", "۰۹۱۱۱۱۱۱۱۱۱", "۰۹۲۲۲۲۲۲۲۲۲")],
                              self.class_id)
        with self.sessions.begin() as session:
            apply_import(session, excel.parse(data, "students", self.class_id))
            apply_import(session, self.pending(kind="students"))
        self.callback(f"ed:familycontact:{self.class_id}:{self.student_id}", user=41)
        self.assertIn("09111111111", self.latest_text())
        self.assertIn("09222222222", self.latest_text())
        self.callback(f"ed:familycontact:{other}:{self.student_id}", user=41)
        self.assertIn("مجاز نیست", self.latest_text())
        category_id = self.coin_category()
        self.callback(f"coins:preview:{self.class_id}:{category_id}:{self.student_id}", user=41)
        stale = "coins:confirm:" + self.current_nonce(41)
        self.callback(f"ed:perm:41:{self.class_id}:5:0")
        self.callback(stale, user=41)
        self.assertIn("مجوز ثبت سکه", self.latest_text())
        self.callback(f"ed:perm:41:{self.class_id}:5:1")
        self.callback(f"coins:preview:{self.class_id}:{category_id}:{self.student_id}", user=41)
        self.confirm_education(41, prefix="coins")
        self.callback(f"coins:report:{self.class_id}", user=41)
        self.assertIn("مجاز نیست", self.latest_text())
        with self.sessions() as session:
            award = session.scalars(select(CoinAward)).one()
            self.assertEqual((award.actor_id, award.amount), (41, 15))

    def test_education_mentor_registration_multiple_classes_and_restricted_permissions(self):
        owner = self.config.admin_id
        with self.sessions.begin() as session:
            second_class = Classroom(title="علوم")
            session.add(second_class)
            session.flush()
            second = second_class.id
        self.message(MENTOR_ADMIN, user=owner)
        self.callback("ed:addbyid")
        self.message("مربی نمونه\n۴۱", user=owner)
        self.confirm_education()
        self.message("/start", user=41)
        self.assertIn(MENTOR_PANEL, self.button_texts(self.last_payload_for(41)))
        self.message(MENTOR_PANEL, user=41)
        self.assertIn("موردی برای نمایش نیست", self.latest_text())
        for class_id in (self.class_id, second):
            self.callback(f"ed:mclass:41:{class_id}")
            self.confirm_education()
        self.callback(f"ed:roster:{self.class_id}:0", user=41)
        self.assertIn("مجاز نیست", self.latest_text())
        self.callback(f"ed:perm:41:{self.class_id}:0:1")
        self.callback(f"ed:roster:{self.class_id}:0", user=41)
        self.assertIn("دانش آموز", self.button_texts(self.last_payload_for(41)))
        self.callback(f"ed:roster:{second}:0", user=41)
        self.assertIn("مجاز نیست", self.latest_text())
        self.callback(f"ed:perm:41:{second}:0:1", user=41)
        self.assertIn("فقط ادمین", self.latest_text())
        self.callback("coins:menu", user=41)
        self.assertIn("دسترسی مجاز نیست", self.latest_text())
        self.callback("ed:active:41:0")
        self.callback(f"ed:class:{self.class_id}", user=41)
        self.assertIn("پنل آموزشی مجاز نیست", self.latest_text())
        while self.runner.deliver_one():
            pass
        self.assertFalse(any(payload.get("chat_id") == 41 and "فهرست اعضای فعال" in payload.get("text", "")
                             for _, payload in self.api.calls))

    def test_education_report_scope_expiry_and_replayed_confirmation(self):
        other = self.educational_fixture(permissions=("reports",))
        self.callback(f"ed:reportnew:{other}", user=41)
        self.assertIn("مجاز نیست", self.latest_text())
        with self.sessions.begin() as session:
            session.add(SessionReport(classroom_id=other, actor_id=self.config.admin_id,
                                      session_date=excel.today()[0], topic="خصوصی", presence="حاضر",
                                      activity="تمرین", next_action="پیگیری"))
            session.flush()
            other_report = session.scalar(select(SessionReport.id))
        self.callback(f"ed:report:{self.class_id}:{other_report}", user=41)
        self.assertIn("پیدا نشد", self.latest_text())
        for attempt in range(2):
            self.callback(f"ed:reportnew:{self.class_id}", user=41)
            self.message("درس اول\nهمه حاضر\nتمرین\nمرور", user=41)
            if attempt == 0:
                self.callback(f"ed:perm:41:{self.class_id}:1:0")
                self.confirm_education(41)
                self.assertIn("مجاز نیست", self.latest_text())
                self.callback(f"ed:perm:41:{self.class_id}:1:1")
            else:
                nonce = self.confirm_education(41)
                self.callback(nonce, user=41)
        with self.sessions() as session:
            report = session.scalars(select(SessionReport).where(SessionReport.classroom_id == self.class_id)).one()
            self.assertEqual((report.actor_id, report.topic, report.presence), (41, "درس اول", "همه حاضر"))

    def test_education_bulk_attendance_and_absence_reason(self):
        other = self.educational_fixture(permissions=("attendance",))
        self.login_student()
        self.callback(f"ed:roll:{other}", user=41)
        self.assertIn("مجاز نیست", self.latest_text())
        self.callback(f"ed:roll:{self.class_id}", user=41)
        nonce = self.current_nonce(41)
        self.assertEqual(self.button_texts(self.last_payload_for(41))[:3], ["1. دانش آموز", "حاضر", "غایب"])
        self.callback(f"ed:rollreview:{nonce}", user=41)
        self.assertEqual(self.current_nonce(41), nonce)
        self.callback(f"ed:rollmark:{nonce}:{self.student_id}:0:0", user=41)
        self.callback(f"ed:rollreview:{nonce}", user=41)
        self.assertIn("تأیید نهایی", self.button_texts(self.last_payload_for(41)))
        preview_nonce = self.current_nonce(41)
        self.callback(f"ed:rolledit:{preview_nonce}", user=41)
        self.callback(f"ed:confirm:{preview_nonce}", user=41)
        with self.sessions() as session:
            self.assertIsNone(session.scalar(select(Attendance)))
        nonce = self.current_nonce(41)
        self.callback(f"ed:rollmark:{nonce}:{self.student_id}:0:1", user=41)
        self.callback(f"ed:rollreview:{nonce}", user=41)
        self.confirm_education(41)
        with self.sessions() as session:
            attendance = session.scalars(select(Attendance)).one()
            self.assertEqual(attendance.status, "غایب")
            attendance_id = attendance.id
        self.assertIn("غایب", self.last_payload_for(25)["text"])
        self.callback(f"ed:followup:{self.class_id}:{attendance_id}", user=41)
        self.message("بیماری", user=41)
        self.confirm_education(41)
        self.callback(f"ed:resolve:{self.class_id}:{attendance_id}", user=41)
        self.assertIn("فقط برای ادمین", self.latest_text())
        with self.sessions() as session:
            followup = session.get(AbsenceFollowup, attendance_id)
            self.assertEqual(followup.reason, "بیماری")
            self.assertFalse(followup.referred)

    def test_education_can_correct_saved_attendance_by_date(self):
        self.educational_fixture(permissions=("attendance",))
        from schoolbot.education_records import previous_week

        past = previous_week(excel.today()[0])[0]
        with self.sessions.begin() as session:
            session.add(Attendance(classroom_id=self.class_id, student_id=self.student_id,
                                   session_date=past, jalali_date="1405/01/01", status="غایب"))
        self.callback(f"ed:rollhistory:{self.class_id}:0", user=41)
        callback = self.last_payload_for(41)["reply_markup"]["inline_keyboard"][0][0]["callback_data"]
        self.assertEqual(callback, f"ed:rollday:{self.class_id}:{past.toordinal()}")
        self.callback(callback, user=41)
        self.assertIn("✅ غایب", self.button_texts(self.last_payload_for(41)))
        nonce = self.current_nonce(41)
        self.callback(f"ed:rollmark:{nonce}:{self.student_id}:0:0", user=41)
        self.callback(f"ed:rollreview:{nonce}", user=41)
        self.confirm_education(41)
        with self.sessions() as session:
            attendance = session.scalars(select(Attendance)).one()
            self.assertEqual((attendance.session_date, attendance.status), (past, "حاضر"))

    def test_absence_excel_dates_are_jalali(self):
        item = SimpleNamespace(id=1, student=None, classroom=None, reason=None,
                               absence_date=date(2024, 3, 20), created_at=datetime(2024, 3, 19, 21))
        workbook = load_workbook(BytesIO(excel.export_absences_excel([item])))
        self.assertEqual(workbook.active["E2"].value, "1403/01/01")
        self.assertEqual(workbook.active["G2"].value, "1403/01/01 00:30")
        workbook.close()

    def test_education_homework_submission_private_feedback_and_membership(self):
        other = self.educational_fixture(permissions=("homework",))
        self.login_student()
        with self.sessions.begin() as session:
            student = Student(national_id="0000000000", full_name="دانش‌آموز دیگر", phone="", bale_user_id=26, chat_id=26)
            session.add(student)
            session.flush()
            session.add(Enrollment(classroom_id=other, student_id=student.id))
        self.callback(f"ed:hwnew:{self.class_id}", user=41)
        self.message(f"تمرین\n{excel.today()[1]}\nپاسخ در یک پیام", user=41)
        self.confirm_education(41)
        with self.sessions() as session:
            homework_id = session.scalar(select(Homework.id))
        self.message(HOMEWORK_BUTTON)
        self.assertIn("ریاضی | تمرین", self.button_texts(self.last_payload_for(25)))
        self.callback(f"hw:open:{homework_id}", user=26)
        self.assertIn("در کلاس‌های شما نیست", self.latest_text())
        self.callback(f"hw:submit:{homework_id}", user=25)
        self.message("پاسخ خصوصی دانش‌آموز")
        self.confirm_education(25, prefix="hw")
        self.callback(f"ed:submissions:{self.class_id}:{homework_id}:0", user=41)
        self.assertIn("دانش آموز", self.button_texts(self.last_payload_for(41)))
        self.callback(f"ed:submission:{self.class_id}:{homework_id}:{self.student_id}", user=41)
        self.assertIn("پاسخ خصوصی دانش‌آموز", self.latest_text())
        self.callback(f"ed:feedback:{self.class_id}:{homework_id}:{self.student_id}", user=41)
        self.message("عالی بود", user=41)
        self.confirm_education(41)
        self.assertIn("بازخورد ثبت شد", self.last_payload_for(25)["text"])
        self.callback(f"hw:open:{homework_id}", user=25)
        self.assertIn("عالی بود", self.latest_text())
        self.callback(f"hw:submit:{homework_id}", user=25)
        self.assertIn("ارزیابی شده", self.latest_text())
        with self.sessions() as session:
            self.assertEqual(session.get(HomeworkSubmission, (homework_id, self.student_id)).reviewer_id, 41)

    def test_education_family_requires_link_and_opt_in_and_rechecks_at_delivery(self):
        other = self.educational_fixture(permissions=("family",))
        owner = self.config.admin_id
        with self.sessions.begin() as session:
            sibling = Student(national_id="0000000000", full_name="همکلاسی", phone="")
            outside = Student(national_id="0000000001", full_name="کلاس دیگر", phone="")
            session.add_all([sibling, outside])
            session.flush()
            sibling_id, outside_id = sibling.id, outside.id
            session.add_all([Enrollment(classroom_id=self.class_id, student_id=sibling_id),
                             Enrollment(classroom_id=other, student_id=outside_id)])
        for class_id, student_id, guardian_id in ((self.class_id, self.student_id, 50),
                                                   (self.class_id, sibling_id, 50),
                                                   (other, outside_id, 51), (self.class_id, sibling_id, 52)):
            self.callback(f"ed:glink:{class_id}:{student_id}")
            self.message(str(guardian_id), user=owner)
            self.confirm_education()
        self.message("/family", user=53)
        self.assertIn("ثبت نشده", self.latest_text())
        self.message("/family", user=50)
        self.message("/family", user=51)
        self.callback(f"ed:class:{self.class_id}", user=41)
        with self.sessions() as session:
            menu = session.scalars(select(Outbox).where(Outbox.method == "sendMessage").order_by(Outbox.id.desc())).first()
            self.assertIn("پیام به ولی", str(menu.payload["reply_markup"]))
        self.callback(f"ed:family:{self.class_id}:0", user=41)
        self.callback(f"ed:familymsg:{self.class_id}:0", user=41)
        self.message("پیام گروهی کلاس", user=41)
        self.assertIn("ارسال به 1 حساب", self.latest_text())
        self.confirm_education(41)
        while self.runner.deliver_one():
            pass
        self.assertEqual([payload["chat_id"] for _, payload in self.api.calls
                          if payload.get("text", "").startswith("✉️ پیام آموزشی")], [50])
        self.callback(f"ed:familymsg:{self.class_id}:{self.student_id}", user=41)
        self.message("پیام فردی کلاس", user=41)
        self.confirm_education(41)
        self.message("/family_off", user=50)
        while self.runner.deliver_one():
            pass
        with self.sessions() as session:
            self.assertEqual(session.scalar(select(func.count()).select_from(GuardianLink)), 4)
            self.assertEqual(session.scalar(select(func.count()).select_from(FamilyMessage)), 2)
            messages = list(session.scalars(select(Outbox).where(Outbox.dedupe_key.startswith("edfamily:"))))
            self.assertEqual([(item.dedupe_key.rsplit(":", 1)[-1], item.status) for item in messages],
                             [("50", "sent"), ("50", "expired")])

    def coin_category(self, amount="۱۵"):
        self.callback("coins:new")
        self.message("فعالیت كلاسی", user=self.config.admin_id)
        self.message(amount, user=self.config.admin_id)
        with self.sessions() as session:
            return session.scalar(select(CoinCategory.id))

    def coin_preview(self, category_id):
        self.callback(f"coins:preview:{self.class_id}:{category_id}:{self.student_id}")
        return "coins:confirm:" + self.current_nonce()

    def test_coins_navigation_award_balance_and_notification(self):
        self.login_student()
        self.assertIn(COINS_STUDENT_BUTTON, self.button_texts(self.last_payload_for(25)))
        self.message(COINS_STUDENT_BUTTON)
        self.assertIn("موجودی: 0", self.latest_text())
        self.assertIn("🌱 هنوز امتیازی", self.latest_text())
        self.message(COINS_ADMIN_BUTTON, user=self.config.admin_id)

        def click(label):
            rows = self.last_payload_for(self.config.admin_id)["reply_markup"]["inline_keyboard"]
            self.callback(next(button["callback_data"] for row in rows for button in row if label in button["text"]))

        click("ایجاد بخش امتیاز")
        self.message("فعالیت كلاسی", user=self.config.admin_id)
        self.message("۰", user=self.config.admin_id)
        with self.sessions() as session:
            self.assertIsNone(session.scalar(select(CoinCategory.id)))
        self.message("۱۵", user=self.config.admin_id)
        click("مدیریت امتیازات")
        click("ثبت امتیاز و گزارش کلاس‌ها")
        click("ریاضی")
        click("ثبت امتیاز")
        click("فعالیت کلاسی")
        click("0012345678")
        confirm = "coins:confirm:" + self.current_nonce()
        click("تأیید ثبت")
        self.callback(confirm)
        notice = self.last_payload_for(25)
        self.assertIn("برای شما 15 سکه", notice["text"])
        self.message(COINS_STUDENT_BUTTON)
        self.assertIn("موجودی: 15", self.latest_text())
        self.assertIn("🪙 کیف سکه‌های هادی", self.latest_text())
        self.assertIn("➕ 15 سکه | فعالیت کلاسی\n🏫 کلاس: ریاضی", self.latest_text())
        with self.sessions() as session:
            award = session.scalars(select(CoinAward)).one()
            self.assertEqual((award.amount, award.actor_id), (15, self.config.admin_id))
            self.assertEqual(session.scalar(select(func.count()).select_from(Outbox).where(
                Outbox.dedupe_key.startswith("coins:"),
            )), 1)
        while self.runner.deliver_one():
            pass
        self.assertIn(("sendMessage", notice), self.api.calls)

    def test_coin_admin_menu_edits_positive_and_negative_categories(self):
        owner = self.config.admin_id
        self.callback("coins:menu")
        rows = self.last_payload_for(owner)["reply_markup"]["inline_keyboard"]
        self.assertEqual([[button["text"] for button in row] for row in rows[:4]], [
            ["ایجاد بخش امتیاز مثبت"], ["ایجاد بخش امتیاز منفی"],
            ["ویرایش بخش‌های مثبت"], ["ویرایش بخش‌های منفی"],
        ])
        positive_id = self.coin_category()
        self.callback("coins:newnegative")
        self.message("تأخیر", user=owner)
        self.message("۵", user=owner)
        with self.sessions() as session:
            negative_id = session.scalar(select(CoinCategory.id).where(CoinCategory.negative.is_(True)))
        for action, entry, category_id, amount, title in (
            ("managepositive", "+15 | فعالیت کلاسی", positive_id, 20, "تمرین کلاسی"),
            ("managenegative", "−5 | تأخیر", negative_id, 7, "دیر رسیدن"),
        ):
            self.callback(f"coins:{action}:0")
            self.assertEqual(self.button_texts(self.last_payload_for(owner)), [entry, "بازگشت"])
            self.callback(f"coins:edit:{category_id}")
            self.assertIn("ویرایش نام", self.button_texts(self.last_payload_for(owner)))
            self.message(str(amount), user=owner)
            self.callback(f"coins:rename:{category_id}")
            self.message(title, user=owner)
            with self.sessions() as session:
                category = session.get(CoinCategory, category_id)
                self.assertEqual((category.amount, category.title), (amount, title))

    def test_personal_coin_revoke_affects_only_selected_award_and_keeps_history(self):
        self.login_student()
        owner = self.config.admin_id
        category_id = self.coin_category()
        self.callback(self.coin_preview(category_id))
        self.callback(self.coin_preview(category_id))
        with self.sessions.begin() as session:
            selected_id, other_id = session.scalars(select(CoinAward.id).order_by(CoinAward.id)).all()
            session.get(CoinCategory, category_id).amount = 50

        def button_data(label):
            rows = self.last_payload_for(owner)["reply_markup"]["inline_keyboard"]
            return next(button["callback_data"] for row in rows for button in row if label in button["text"])

        def click(label):
            self.callback(button_data(label))

        self.callback("coins:menu")
        click("ویرایش امتیاز شخصی دانش آموز")
        click("ریاضی")
        click("0012345678")
        click(f"#{selected_id} |")
        self.assertIn("مقدار: +15 سکه", self.latest_text())
        self.assertNotIn("تعداد جدید را بنویسید", self.latest_text())
        self.assertNotIn("تأیید کسر امتیاز", self.latest_text())
        start_revoke = button_data("پس گرفتن همین امتیاز")
        click("پس گرفتن همین امتیاز")
        self.assertIn("با تأیید، دقیقاً 15 سکه", self.latest_text())
        first_confirm = button_data("تأیید کسر امتیاز")
        self.message(COINS_STUDENT_BUTTON)
        self.assertIn("موجودی: 30", self.latest_text())
        click("لغو")
        self.callback(first_confirm)
        self.message(COINS_STUDENT_BUTTON)
        self.assertIn("موجودی: 30", self.latest_text())

        self.callback("coins:menu")
        self.callback(start_revoke)
        confirm = button_data("تأیید کسر امتیاز")
        self.callback(confirm)
        self.assertIn("همان 15 سکه", self.latest_text())
        self.assertIn("موجودی جدید در این کلاس: 15 سکه", self.latest_text())
        self.callback(confirm)
        self.callback(start_revoke)
        self.assertIn("قبلاً پس گرفته شده", self.latest_text())
        self.callback(f"coins:adjust:{self.class_id}:{selected_id}")
        self.assertNotIn("پس گرفتن همین امتیاز", self.button_texts(self.last_payload_for(owner)))
        self.callback(f"coins:records:{self.class_id}:{self.student_id}:0")
        records = self.button_texts(self.last_payload_for(owner))
        self.assertFalse(any(label.startswith(f"#{selected_id} |") for label in records))
        self.assertTrue(any(label.startswith(f"#{other_id} |") for label in records))
        self.message(COINS_STUDENT_BUTTON)
        self.assertIn("موجودی: 15", self.latest_text())
        self.assertNotIn("پس گرفته شد", self.latest_text())
        self.assertEqual(self.latest_text().count("فعالیت کلاسی"), 1)
        self.callback(f"coins:report:{self.class_id}")
        with self.sessions() as session:
            selected = session.get(CoinAward, selected_id)
            self.assertEqual((selected.amount, selected.revoked), (15, True))
            self.assertFalse(session.get(CoinAward, other_id).revoked)
            self.assertEqual(len(session.scalars(select(Audit).where(Audit.action == "coin_award_revoke")).all()), 1)
            document = session.scalars(select(Outbox).where(Outbox.method == "sendDocument")).one()
            with BytesIO(base64.b64decode(document.payload["_file"]["content"])) as content:
                book = load_workbook(content)
                self.assertEqual(book["خلاصه سکه‌ها"]["D2"].value, 15)
                self.assertEqual(book["ریز امتیازات"].max_row, 2)
                self.assertEqual(book["ریز امتیازات"]["D2"].value, 15)
                book.close()

    def test_coin_batch_template_preview_and_confirm(self):
        owner = self.config.admin_id
        self.login_student()
        category_id = self.coin_category()
        with self.sessions.begin() as session:
            session.add_all([CoinCategory(title="تمرین", amount=5), CoinCategory(title="تأخیر", amount=9, negative=True)])
            other = Student(national_id="0012345679", full_name="دوم", phone="09123456789")
            session.add(other)
            session.flush()
            session.add(Enrollment(classroom_id=self.class_id, student_id=other.id))
        self.callback(f"coins:batchtemplate:{self.class_id}", user=25)
        with self.sessions() as session:
            self.assertIsNone(session.scalar(select(Outbox).where(Outbox.method == "sendDocument")))
        self.callback(f"coins:batchtemplate:{self.class_id}")
        with self.sessions() as session:
            document = session.scalar(select(Outbox).where(Outbox.method == "sendDocument"))
        with BytesIO(base64.b64decode(document.payload["_file"]["content"])) as stream:
            book = load_workbook(stream)
        sheet = book["داده‌ها"]
        self.assertEqual({sheet["A2"].value, sheet["A3"].value}, {"0012345678", "0012345679"})
        student_row = 2 if sheet["A2"].value == "0012345678" else 3
        self.assertEqual([cell.value for cell in sheet[1]][2:],
                         ["فعالیت کلاسی (+15 سکه)", "تمرین (+5 سکه)", "توضیح"])
        sheet[f"C{student_row}"] = "۲"
        sheet[f"D{student_row}"] = 1
        sheet[f"E{student_row}"] = "پاسخ درست"
        sheet[f"C{5 - student_row}"] = "۰۰۰"
        with BytesIO() as stream:
            book.save(stream)
            self.api.content = stream.getvalue()
        book.close()
        self.callback(f"coins:batchupload:{self.class_id}")
        self.message(user=owner, document={"file_id": "batch"})
        self.assertIn("مجموع سکهٔ افزوده: 35", self.latest_text())
        with self.sessions() as session:
            self.assertIsNone(session.scalar(select(CoinAward)))
        confirm = f"coins:batchconfirm:{self.current_nonce()}"
        self.callback(confirm, user=25)
        self.callback(confirm)
        self.callback(confirm)
        with self.sessions() as session:
            awards = session.scalars(select(CoinAward).order_by(CoinAward.id)).all()
            self.assertEqual([(award.category_title, award.amount) for award in awards],
                             [("فعالیت کلاسی", 30), ("تمرین", 5)])
            self.assertEqual(awards[0].category_id, category_id)
            for award in awards:
                self.assertEqual((award.student_id, award.classroom_id, award.reason, award.negative),
                                 (self.student_id, self.class_id, "پاسخ درست", False))
            notices = session.scalars(select(Outbox).where(Outbox.dedupe_key.startswith("coins:"))).all()
            self.assertEqual(len(notices), 2)
            for notice in notices:
                self.assertEqual(notice.payload["chat_id"], 25)
                self.assertNotIn("اکسل", notice.payload["text"])

    def test_coin_batch_rejects_wrong_scope_invalid_rows_and_stale_membership(self):
        owner = self.config.admin_id
        categories = [(self.coin_category(), "فعالیت کلاسی", 15)]
        self.callback(f"coins:batchupload:{self.class_id}")
        for classroom_id, rows in (
            (self.class_id + 1, [("0012345678", "", 10, "")]),
            (self.class_id, [("0012345678", "", -10, "")]),
            (self.class_id, [("0012345678", "", 10, ""), ("0012345678", "", 20, "")]),
            (self.class_id, [("0012345699", "", 10, "")]),
        ):
            self.api.content = excel.workbook("coin_awards", rows, classroom_id, coin_categories=categories)
            self.message(user=owner, document={"file_id": "batch"})
            self.assertIn("امتیازها ثبت نشد", self.latest_text())
        self.api.content = excel.workbook("coin_awards", [("0012345678", "", 1, "")], self.class_id,
                                         coin_categories=categories)
        self.message(user=owner, document={"file_id": "batch"})
        confirm = f"coins:batchconfirm:{self.current_nonce()}"
        with self.sessions.begin() as session:
            session.delete(session.get(Enrollment, (self.class_id, self.student_id)))
        self.callback(confirm)
        self.assertIn("هیچ امتیازی ثبت نشد", self.latest_text())
        with self.sessions() as session:
            self.assertIsNone(session.scalar(select(CoinAward)))

    def test_coin_batch_rejects_category_changed_after_preview(self):
        owner = self.config.admin_id
        category_id = self.coin_category()
        self.api.content = excel.workbook("coin_awards", [("0012345678", "", 1, "")], self.class_id,
                                         coin_categories=[(category_id, "فعالیت کلاسی", 15)])
        self.callback(f"coins:batchupload:{self.class_id}")
        self.message(user=owner, document={"file_id": "batch"})
        confirm = f"coins:batchconfirm:{self.current_nonce()}"
        with self.sessions.begin() as session:
            session.get(CoinCategory, category_id).amount = 20
        self.callback(confirm)
        self.assertIn("بخش‌های مثبت تغییر کرده‌اند", self.latest_text())
        with self.sessions() as session:
            self.assertIsNone(session.scalar(select(CoinAward)))

    def test_personal_coin_revoke_rejects_changed_amount(self):
        self.callback(self.coin_preview(self.coin_category()))
        with self.sessions() as session:
            award_id = session.scalars(select(CoinAward.id)).one()
        self.callback(f"coins:revoke:{self.class_id}:{award_id}")
        confirm = "coins:confirmrevoke:" + self.current_nonce()
        with self.sessions.begin() as session:
            session.get(CoinAward, award_id).amount = 20
        self.callback(confirm)
        self.assertIn("مقدار امتیاز تغییر کرده", self.latest_text())
        with self.sessions() as session:
            self.assertFalse(session.get(CoinAward, award_id).revoked)

    def test_coin_revoke_upgrade_preserves_existing_awards(self):
        engine = create_engine("sqlite+pysqlite:///:memory:")
        self.addCleanup(engine.dispose)
        runner = Runner(self.config, self.api, engine)
        with engine.begin() as connection:
            connection.exec_driver_sql("""
                CREATE TABLE coin_awards (
                    id INTEGER PRIMARY KEY, classroom_id INTEGER NOT NULL, student_id INTEGER NOT NULL,
                    category_id INTEGER NOT NULL, category_title VARCHAR(80) NOT NULL, amount INTEGER NOT NULL,
                    negative BOOLEAN NOT NULL DEFAULT FALSE, reason VARCHAR(600), actor_id BIGINT NOT NULL,
                    created_at DATETIME NOT NULL
                )
            """)
            connection.exec_driver_sql("""
                INSERT INTO coin_awards
                    (id, classroom_id, student_id, category_id, category_title, amount, actor_id, created_at)
                VALUES (1, 1, 1, 1, 'original award', 15, 10, CURRENT_TIMESTAMP)
            """)
        runner.initialize()
        with runner.sessions() as session:
            award = session.get(CoinAward, 1)
            self.assertEqual((award.amount, award.revoked), (15, False))

    def test_coins_recheck_amount_membership_and_feature_and_keep_history(self):
        category_id = self.coin_category()
        self.add_admin()
        self.callback(self.coin_preview(category_id))
        stale = self.coin_preview(category_id)
        self.callback(f"coins:edit:{category_id}", user=26)
        self.message("۳۰", user=26)
        self.callback(stale)
        self.assertIn("تغییر کرده", self.latest_text())
        self.callback(self.coin_preview(category_id))
        blocked = self.coin_preview(category_id)
        self.callback("feature:coins:0", user=26)
        self.callback(blocked)
        self.assertIn("غیرفعال", self.latest_text())
        self.callback("feature:coins:1", user=26)
        invalid = self.coin_preview(category_id)
        with self.sessions.begin() as session:
            session.delete(session.get(Enrollment, (self.class_id, self.student_id)))
        self.callback(invalid)
        self.assertIn("عضو فعال", self.latest_text())
        with self.sessions() as session:
            self.assertEqual(list(session.scalars(select(CoinAward.amount).order_by(CoinAward.id))), [15, 30])
            self.assertIsNone(session.scalar(select(Outbox.id).where(Outbox.dedupe_key.startswith("coins:"))))

    def test_coin_preview_rejects_category_renamed_before_confirmation(self):
        category_id = self.coin_category()
        self.add_admin()
        confirm = self.coin_preview(category_id)
        self.callback(f"coins:rename:{category_id}", user=26)
        self.message("مشارکت گروهی", user=26)
        self.callback(confirm)
        self.assertIn("نام بخش تغییر کرده است", self.latest_text())
        with self.sessions() as session:
            self.assertIsNone(session.scalar(select(CoinAward.id)))

    def test_coin_wallet_sends_configured_gif_before_balance_and_can_remove_it(self):
        self.login_student()
        owner = self.config.admin_id
        self.callback("coins:media")
        self.assertIn("گیف", self.latest_text())
        self.message(user=owner, animation={"file_id": ""})
        self.assertIn("گیف بفرستید", self.latest_text())
        self.message(None, user=owner, animation={"file_id": "test-gif"})
        self.assertIn("گیف سکه ذخیره شد", self.latest_text())
        self.message(COINS_STUDENT_BUTTON)
        while self.runner.deliver_one():
            pass
        wallet_calls = [(method, payload) for method, payload in self.api.calls if payload.get("chat_id") == 25]
        self.assertEqual(wallet_calls[-2], ("sendAnimation", {"chat_id": 25, "animation": "test-gif"}))
        self.assertIn("موجودی: 0 سکه", wallet_calls[-1][1]["text"])

        self.callback("coins:media")
        self.message("-", user=owner)
        self.api.calls.clear()
        self.message(COINS_STUDENT_BUTTON)
        while self.runner.deliver_one():
            pass
        self.assertNotIn("sendAnimation", [method for method, _ in self.api.calls])
        self.assertIn("موجودی: 0 سکه", self.api.calls[-1][1]["text"])

    def test_coin_wallet_accepts_gif_documents_but_not_other_files(self):
        self.login_student()
        owner = self.config.admin_id
        for metadata in ({"mime_type": "image/gif"}, {"file_name": "coins.GIF"}):
            with self.subTest(metadata=metadata):
                self.callback("coins:media")
                self.message(None, user=owner, document={"file_id": "pdf", "file_name": "coins.pdf"})
                self.assertIn("گیف بفرستید", self.latest_text())
                self.message(None, user=owner, document={"file_id": "gif-file", **metadata})
                self.assertIn("گیف سکه ذخیره شد", self.latest_text())
                self.api.calls.clear()
                self.message(COINS_STUDENT_BUTTON)
                while self.runner.deliver_one():
                    pass
                wallet_calls = [(method, payload) for method, payload in self.api.calls if payload.get("chat_id") == 25]
                self.assertEqual(wallet_calls[-2], ("sendDocument", {"chat_id": 25, "document": "gif-file"}))
                self.assertIn("موجودی: 0 سکه", wallet_calls[-1][1]["text"])

    def test_coin_wallet_still_works_with_invalid_optional_media(self):
        self.login_student()
        with self.sessions.begin() as session:
            session.add(Setting(key="coin_media", value="{"))
        self.message(COINS_STUDENT_BUTTON)
        self.assertIn("موجودی: 0 سکه", self.latest_text())

    def test_coin_wallet_copies_original_gif_when_bale_rejects_file_id(self):
        self.login_student()
        owner = self.config.admin_id
        for kind, method, media in (
            ("animation", "sendAnimation", {"file_id": "gif"}),
            ("document", "sendDocument", {"file_id": "gif", "file_name": "coin.gif"}),
        ):
            with self.subTest(kind=kind):
                self.callback("coins:media")
                original = self.message(None, user=owner, **{kind: media})["message"]
                self.message(COINS_STUDENT_BUTTON)
                self.api.calls.clear()
                call = self.api.call

                def reject_file_id(api_method, payload=None):
                    if api_method == method:
                        raise BaleError(400)
                    return call(api_method, payload)

                with patch.object(self.api, "call", side_effect=reject_file_id):
                    while self.runner.deliver_one():
                        pass

                wallet_calls = [(name, payload) for name, payload in self.api.calls if payload.get("chat_id") == 25]
                self.assertEqual(wallet_calls[-2], ("copyMessage", {
                    "chat_id": 25, "from_chat_id": owner, "message_id": original["message_id"],
                }))
                self.assertIn("موجودی: 0 سکه", wallet_calls[-1][1]["text"])

    def test_coin_wallet_does_not_copy_gif_with_admin_caption(self):
        self.login_student()
        self.callback("coins:media")
        self.message(None, user=self.config.admin_id, animation={"file_id": "gif"}, caption="یادداشت مدیر")
        self.message(COINS_STUDENT_BUTTON)
        call = self.api.call

        def reject_animation(method, payload=None):
            if method == "sendAnimation":
                raise BaleError(404)
            return call(method, payload)

        with patch.object(self.api, "call", side_effect=reject_animation):
            while self.runner.deliver_one():
                pass
        self.assertNotIn("copyMessage", [method for method, _ in self.api.calls])
        self.assertIn("موجودی: 0 سکه", self.api.calls[-1][1]["text"])

    def test_queued_coin_notice_uses_edited_amount_and_reason(self):
        self.login_student()
        self.callback(self.coin_preview(self.coin_category()))
        with self.sessions() as session:
            award_id = session.scalars(select(CoinAward.id)).one()
        self.callback(f"coins:editaward:{self.class_id}:{award_id}")
        self.message("۲۵\nتوضیح اصلاح‌شده", user=self.config.admin_id)
        self.callback(f"coins:confirmadjust:{self.current_nonce()}")
        while self.runner.deliver_one():
            pass
        notices = [payload["text"] for method, payload in self.api.calls if method == "sendMessage"
                   and payload["chat_id"] == 25 and "برای شما" in payload["text"]]
        self.assertEqual(len(notices), 1)
        self.assertIn("برای شما 25 سکه", notices[0])
        self.assertIn("توضیح اصلاح‌شده", notices[0])

    def test_coins_report_is_class_scoped_and_safe_for_excel(self):
        category_id = self.coin_category()
        self.callback(self.coin_preview(category_id))
        with self.sessions.begin() as session:
            session.get(Student, self.student_id).full_name = "=1+1"
            session.delete(session.get(Enrollment, (self.class_id, self.student_id)))
            other = Classroom(title="کلاس دیگر")
            zero = Student(national_id="0000000000", full_name="عضو بدون سکه", phone="")
            session.add_all([other, zero])
            session.flush()
            session.add(Enrollment(classroom_id=self.class_id, student_id=zero.id))
            session.add(CoinAward(classroom_id=other.id, student_id=self.student_id, category_id=category_id,
                                  category_title="فعالیت کلاسی", amount=60, actor_id=self.config.admin_id))
        self.callback(f"coins:report:{self.class_id}", user=25)
        self.assertIn("دسترسی مجاز نیست", self.latest_text())
        with self.sessions() as session:
            self.assertIsNone(session.scalar(select(Outbox.id).where(Outbox.method == "sendDocument")))
        self.callback(f"coins:report:{self.class_id}")
        with self.sessions() as session:
            file = session.scalars(select(Outbox).where(Outbox.method == "sendDocument")).one().payload["_file"]
        book = load_workbook(BytesIO(base64.b64decode(file["content"])))
        summary = book["خلاصه سکه‌ها"]
        rows = {row[0].value: row for row in summary.iter_rows(min_row=2)}
        self.assertEqual(rows["0012345678"][1].data_type, "s")
        self.assertEqual([cell.value for cell in rows["0012345678"]], ["0012345678", "=1+1", "عضو سابق", 15])
        self.assertEqual([cell.value for cell in rows["0000000000"]], ["0000000000", "عضو بدون سکه", "فعال", 0])
        self.assertEqual(book["ریز امتیازات"].max_row, 2)
        self.assertEqual(book["ریز امتیازات"]["D2"].value, 15)

    def test_coin_notices_do_not_reach_an_unlinked_account(self):
        self.login_student()
        self.callback(self.coin_preview(self.coin_category()))
        with self.sessions.begin() as session:
            student = session.get(Student, self.student_id)
            student.bale_user_id = None
            student.chat_id = None
        while self.runner.deliver_one():
            pass
        with self.sessions() as session:
            notice = session.scalars(select(Outbox).where(Outbox.dedupe_key.startswith("coins:"))).one()
            self.assertEqual((notice.status, notice.payload), ("expired", {}))
        self.assertFalse(any("برای شما 15 سکه" in payload.get("text", "") for _, payload in self.api.calls))

    def test_login_persian_digits(self):
        self.message("۰۰۱۲۳۴۵۶۷۸")
        self.assertIn("شماره تماس فعال پدر", self.latest_text())
        self.message("123")
        self.assertIn("شماره تماس فعال پدر", self.latest_text())
        self.message("۰۹۱۱۱۱۱۱۱۱۱")
        self.assertIn("شماره تماس فعال مادر", self.latest_text())
        self.callback("cancel", user=25)
        self.message("/refresh")
        self.assertEqual({"remove_keyboard": True}, self.last_payload_for(25)["reply_markup"])
        self.message("abc")
        self.assertIn("شماره تماس فعال مادر", self.latest_text())
        with self.sessions() as session:
            student = session.get(Student, self.student_id)
            self.assertIsNone(student.chat_id)
            self.assertIsNone(student.father_phone)
            self.assertIsNone(student.mother_phone)
        self.message("٠٩٢٢٢٢٢٢٢٢٢")
        self.assertIn("پایهٔ تحصیلی", self.latest_text())
        self.message("هفتم")
        self.assertIn("نام مدرسه", self.latest_text())
        self.message("مدرسه هدایت")
        with self.sessions() as session:
            student = session.get(Student, self.student_id)
            self.assertEqual(student.chat_id, 25)
            self.assertEqual((student.father_phone, student.mother_phone), ("09111111111", "09222222222"))
            self.assertEqual((student.grade, student.school), ("هفتم", "مدرسه هدایت"))
            self.assertEqual(session.get(Conversation, 25).data, {})
        self.assertIn("خوش آمدید", self.latest_text())

    def test_login_phones_appear_in_family_contacts_and_class_roster(self):
        self.educational_fixture(permissions=("roster",))
        self.login_student()
        detail = f"ed:student:{self.class_id}:{self.student_id}"
        self.callback(detail, user=41)
        self.assertNotIn("09111111111", self.latest_text())
        self.callback(f"ed:perm:41:{self.class_id}:4:1")
        for action in (detail, f"ed:familycontact:{self.class_id}:{self.student_id}"):
            self.callback(action, user=41)
            self.assertIn("09111111111", self.latest_text())
            self.assertIn("09222222222", self.latest_text())
        self.callback(f"export:students:{self.class_id}")
        with self.sessions() as session:
            item = session.scalars(select(Outbox).where(Outbox.method == "sendDocument")).one()
            content = base64.b64decode(item.payload["_file"]["content"])
        rows = excel.parse(content, "students", self.class_id)["rows"]
        self.assertEqual((rows[0]["father_phone"], rows[0]["mother_phone"]), ("09111111111", "09222222222"))
        self.assertEqual((rows[0]["grade"], rows[0]["school"]), ("هفتم", "مدرسه هدایت"))

    def test_pending_login_cannot_replace_another_completed_login(self):
        self.message("0012345678", user=26)
        self.message("09333333333", user=26)
        self.login_student()
        self.message("09444444444", user=26)
        self.message("نهم", user=26)
        self.message("مدرسه دیگر", user=26)
        self.assertIn("قبلاً متصل", self.latest_text())
        with self.sessions() as session:
            student = session.get(Student, self.student_id)
            self.assertEqual((student.bale_user_id, student.father_phone, student.mother_phone),
                             (25, "09111111111", "09222222222"))

    def test_feature_settings_are_admin_only_and_persistent(self):
        self.callback("feature:discounts:0", user=25)
        with self.sessions() as session:
            self.assertIsNone(session.get(Setting, "feature:discounts"))
        self.callback("feature:discounts:0")
        with self.sessions() as session:
            self.assertEqual(session.get(Setting, "feature:discounts").value, "0")
        self.login_student()
        with self.sessions() as session:
            item = session.scalars(select(Outbox).where(Outbox.method == "sendMessage").order_by(Outbox.id.desc())).first()
            self.assertNotIn("🎁 تخفیف‌های من", self.button_texts(item.payload))
        self.message("🎁 تخفیف‌های من")
        self.assertIn("غیرفعال", self.latest_text())
        self.callback("feature:discounts:1")
        self.message("🎁 تخفیف‌های من")
        self.assertIn("تخفیفی برای شما ثبت نشده", self.latest_text())

    def test_disabled_features_block_old_class_buttons_and_hide_menu(self):
        self.callback("feature:attendance:0")
        self.callback(f"attend:{self.class_id}")
        self.assertIn("غیرفعال", self.latest_text())
        self.callback(f"upload:attendance:{self.class_id}")
        self.assertIn("غیرفعال", self.latest_text())
        self.callback(f"class:{self.class_id}")
        with self.sessions() as session:
            item = session.scalars(select(Outbox).where(Outbox.method == "sendMessage").order_by(Outbox.id.desc())).first()
            self.assertNotIn("attendance", str(item.payload["reply_markup"]))
            self.assertNotIn("attend:", str(item.payload["reply_markup"]))

    def test_excel_can_be_disabled_without_disabling_manual_attendance(self):
        self.callback("feature:excel:0")
        self.callback(f"export:attendance:{self.class_id}")
        self.assertIn("غیرفعال", self.latest_text())
        self.callback(f"attend:{self.class_id}")
        with self.sessions() as session:
            nonce = session.get(Conversation, self.config.admin_id).data["nonce"]
        self.callback(f"mark:{nonce}:{self.student_id}:present")
        self.callback(f"confirm:{nonce}")
        with self.sessions() as session:
            self.assertEqual(session.scalar(select(func.count()).select_from(Attendance)), 1)

    def test_disabled_feature_blocks_pending_confirmation(self):
        self.callback(f"attend:{self.class_id}")
        with self.sessions() as session:
            nonce = session.get(Conversation, self.config.admin_id).data["nonce"]
        self.callback(f"mark:{nonce}:{self.student_id}:present")
        with self.sessions.begin() as session:
            session.add(Setting(key="feature:manual_attendance", value="0"))
        self.callback(f"confirm:{nonce}")
        self.assertIn("غیرفعال", self.latest_text())
        with self.sessions() as session:
            self.assertEqual(session.scalar(select(func.count()).select_from(Attendance)), 0)

    def test_owner_adds_admin_with_confirmation_and_persian_id(self):
        self.message("👥 مدیریت ادمین‌ها", user=self.config.admin_id)
        self.callback("admin_add")
        self.message("۲۶", user=self.config.admin_id)
        with self.sessions() as session:
            self.assertIsNone(session.get(Setting, "admin:26"))
        nonce = self.current_nonce()
        self.callback("confirm:" + nonce)
        with self.sessions() as session:
            self.assertEqual(session.get(Setting, "admin:26").value, "1")
        self.message("/start", user=26)
        payload = self.last_payload_for(26)
        self.assertIn("🏫 کلاس‌ها", self.button_texts(payload))
        self.assertNotIn("👥 مدیریت ادمین‌ها", self.button_texts(payload))
        self.message("➕ ایجاد کلاس", user=26)
        self.message("کلاس ادمین دوم", user=26)
        with self.sessions() as session:
            self.assertIsNotNone(session.scalar(select(Classroom).where(Classroom.title == "کلاس ادمین دوم")))
            self.assertEqual(session.get(Setting, "admin_chat_id").value, str(self.config.admin_id))

    def test_added_admin_cannot_manage_admins(self):
        self.add_admin()
        for data in ("admin_add", "admins:0", f"admin_remove:{self.config.admin_id}", "admin_remove:26"):
            self.callback(data, user=26)
            self.assertIn("فقط مدیر اصلی", self.latest_text())
        self.message("👥 مدیریت ادمین‌ها", user=26)
        self.assertIn("فقط مدیر اصلی", self.latest_text())
        with self.sessions.begin() as session:
            state = session.get(Conversation, 26)
            self.runner.bot.set_state(state, mode="confirm_admin", operation="add", admin_id=27, nonce="forged")
        self.callback("confirm:forged", user=26)
        with self.sessions() as session:
            self.assertIsNone(session.get(Setting, "admin:27"))

    def test_student_cannot_add_admin(self):
        self.callback("admin_add", user=25)
        self.assertIn("دسترسی مجاز نیست", self.latest_text())
        with self.sessions() as session:
            self.assertIsNone(session.get(Setting, "admin:25"))

    def test_remove_admin_revokes_pending_operations_immediately(self):
        self.add_admin()
        self.callback(f"attend:{self.class_id}", user=26)
        attendance_nonce = self.current_nonce(26)
        self.callback(f"mark:{attendance_nonce}:{self.student_id}:present", user=26)
        self.callback("admin_remove:26")
        with self.sessions() as session:
            self.assertIsNotNone(session.get(Setting, "admin:26"))
        self.callback("confirm:" + self.current_nonce())
        with self.sessions() as session:
            self.assertIsNone(session.get(Setting, "admin:26"))
            self.assertEqual(session.get(Conversation, 26).data, {})
        self.assertEqual(self.last_payload_for(26)["reply_markup"], {"remove_keyboard": True})
        self.callback("confirm:" + attendance_nonce, user=26)
        self.assertIn("دسترسی مجاز نیست", self.latest_text())
        with self.sessions() as session:
            self.assertEqual(session.scalar(select(func.count()).select_from(Attendance)), 0)

    def test_owner_cannot_be_removed_and_admin_ids_are_validated(self):
        self.callback(f"admin_remove:{self.config.admin_id}")
        self.assertIn("قابل حذف نیست", self.latest_text())
        self.callback("admin_add")
        for identifier in ("@someone", "0", "-2", "9223372036854775808", "²"):
            self.message(identifier, user=self.config.admin_id)
            self.assertIn("شناسه عددی مثبت", self.latest_text())
        self.message(str(self.config.admin_id), user=self.config.admin_id)
        self.assertIn("از قبل ادمین", self.latest_text())

    def test_cancel_admin_add_and_replay_confirmation(self):
        self.callback("admin_add")
        self.message("26", user=self.config.admin_id)
        nonce = self.current_nonce()
        self.callback("cancel")
        self.callback("confirm:" + nonce)
        with self.sessions() as session:
            self.assertIsNone(session.get(Setting, "admin:26"))
        self.add_admin()
        self.message("/start", user=26)
        self.assertIn("🏫 کلاس‌ها", self.button_texts(self.last_payload_for(26)))

    def test_id_command_does_not_require_login(self):
        self.message("/id", user=26)
        self.assertEqual(self.latest_text(), "شناسه عددی حساب شما: 26")

    def test_disabling_features_updates_keyboard_on_next_reply_without_notification(self):
        self.login_student()
        meeting_row = [{"text": "📅 جلسات من"}, {"text": "🎁 تخفیف‌های من"}]
        previous = self.last_payload_for(25)
        self.assertIn(meeting_row, previous["reply_markup"]["keyboard"])
        self.callback("feature:discounts:0")
        self.callback("feature:attendance:0")
        self.callback("feature:contacts:0")
        self.callback("feature:coins:0")
        remaining = [MY_CLASSES_BUTTON, "📝 ثبت عدم حضور", HOMEWORK_BUTTON, CONSULTATION_BUTTON,
                     SURVEY_BUTTON, "📅 جلسات من", REFRESH_BUTTON]
        self.assertEqual(self.last_payload_for(25), previous)
        self.message("🎁 تخفیف‌های من")
        self.assertIn("غیرفعال", self.latest_text())
        self.assertEqual(self.button_texts(self.last_payload_for(25)), remaining)
        self.callback("feature:discounts:1")
        self.assertEqual(self.button_texts(self.last_payload_for(25)), remaining)
        self.message("🎁 تخفیف‌های من")
        self.assertIn(meeting_row, self.last_payload_for(25)["reply_markup"]["keyboard"])

    def test_my_classes_can_be_disabled_independently(self):
        owner = self.config.admin_id
        self.login_student()
        self.message("⚙️ امکانات بات", user=owner)
        self.assertIn("✅ فعال | کلاس‌های من", self.button_texts(self.last_payload_for(owner)))
        self.assertIn("✅ فعال | تکالیف من", self.button_texts(self.last_payload_for(owner)))
        self.callback("feature:my_classes:0", user=25)
        self.assertIn("دسترسی مجاز نیست", self.latest_text())
        self.callback("feature:my_classes:0")
        self.message(MY_CLASSES_BUTTON)
        self.assertIn("غیرفعال", self.latest_text())
        keyboard = self.button_texts(self.last_payload_for(25))
        self.assertNotIn(MY_CLASSES_BUTTON, keyboard)
        self.assertIn(HOMEWORK_BUTTON, keyboard)
        self.message("🏫 کلاس‌ها", user=owner)
        self.assertIn("ریاضی", self.button_texts(self.last_payload_for(owner)))
        self.callback("feature:my_classes:1")
        self.message(CONTACT_BUTTON)
        self.assertIn(MY_CLASSES_BUTTON, self.button_texts(self.last_payload_for(25)))
        self.message(MY_CLASSES_BUTTON)
        self.assertIn("ریاضی", self.latest_text())

    def test_student_homework_toggle_blocks_stale_buttons_and_preserves_homework(self):
        owner = self.config.admin_id
        self.login_student()
        with self.sessions.begin() as session:
            homework = Homework(classroom_id=self.class_id, actor_id=owner, title="تمرین",
                                due_date=excel.today()[0], instructions="متن تمرین")
            session.add(homework)
            session.flush()
            homework_id = homework.id
        self.callback(f"hw:submit:{homework_id}", user=25)
        self.message("پاسخ تأییدنشده")
        nonce = self.current_nonce(25)
        self.callback("feature:student_homework:0")
        self.message(HOMEWORK_BUTTON)
        self.assertIn("غیرفعال", self.latest_text())
        keyboard = self.button_texts(self.last_payload_for(25))
        self.assertNotIn(HOMEWORK_BUTTON, keyboard)
        self.assertIn(MY_CLASSES_BUTTON, keyboard)
        self.callback(f"hw:open:{homework_id}", user=25)
        self.assertIn("غیرفعال", self.latest_text())
        self.callback(f"hw:confirm:{nonce}", user=25)
        self.assertIn("غیرفعال", self.latest_text())
        self.callback(f"ed:homework:{self.class_id}:0")
        self.assertTrue(any("تمرین" in label for label in self.button_texts(self.last_payload_for(owner))))
        self.callback("feature:student_homework:1")
        self.message(CONTACT_BUTTON)
        self.assertIn(HOMEWORK_BUTTON, self.button_texts(self.last_payload_for(25)))
        self.callback(f"hw:confirm:{nonce}", user=25)
        self.assertIn("منقضی", self.latest_text())
        with self.sessions() as session:
            self.assertIsNone(session.get(HomeworkSubmission, (homework_id, self.student_id)))
        self.message(HOMEWORK_BUTTON)
        self.assertIn("ریاضی | تمرین", self.button_texts(self.last_payload_for(25)))

    def test_rename_records_section_keeps_existing_data_and_refreshes_menu(self):
        self.login_student()
        previous = self.last_payload_for(25)
        with self.sessions.begin() as session:
            apply_import(session, self.pending("discounts"))
        self.message("🎁 نام بخش تخفیف/رکوردها", user=self.config.admin_id)
        self.message("نتایج و دوره‌ها", user=self.config.admin_id)
        self.assertEqual(self.last_payload_for(25), previous)
        self.callback(f"class:{self.class_id}")
        self.assertIn("ثبت رکورد در نتایج و دوره‌ها", self.button_texts(self.last_payload_for(self.config.admin_id)))
        self.message("🎁 نتایج و دوره‌ها")
        self.assertIn("OFF-20", self.latest_text())
        self.assertIn("نتایج و دوره‌ها", self.latest_text())
        payload = self.last_payload_for(25)
        self.assertIn("🎁 نتایج و دوره‌ها", self.button_texts(payload))
        self.assertNotIn("🎁 تخفیف‌های من", self.button_texts(payload))
        self.callback("feature:discounts:0")
        self.assertEqual(self.last_payload_for(25), payload)
        self.message("🎁 نتایج و دوره‌ها")
        self.assertNotIn("🎁 نتایج و دوره‌ها", self.button_texts(self.last_payload_for(25)))
        self.assertIn("غیرفعال", self.latest_text())
        self.assertNotIn("OFF-20", self.latest_text())

    def test_records_title_validation(self):
        self.message("🎁 نام بخش تخفیف/رکوردها", user=self.config.admin_id)
        for title in ("", "الف\nب", "الف" * 61):
            self.message(title, user=self.config.admin_id)
            self.assertIn("بین ۱ تا ۶۰", self.latest_text())
        with self.sessions() as session:
            self.assertIsNone(session.get(Setting, "discounts_title"))

    def test_manual_records_support_multiple_titles_same_value_and_updates(self):
        self.callback("feature:excel:0")
        self.create_record("نمره ریاضی", "۲۰")
        nonce = self.create_record("نمره فیزیک", "۲۰")
        self.callback("confirm:" + nonce)
        self.assertIn("منقضی", self.latest_text())
        self.create_record("نمره ریاضی", "۱۹")
        with self.sessions() as session:
            rows = list(session.scalars(select(Discount).order_by(Discount.id)))
            self.assertEqual([(item.code, item.description) for item in rows], [("نمره ریاضی", "۱۹"), ("نمره فیزیک", "۲۰")])
        self.login_student()
        self.message("🎁 تخفیف‌های من")
        self.assertIn("نمره ریاضی", self.latest_text())
        self.assertIn("نمره فیزیک", self.latest_text())
        self.message("🎁 تخفیف‌های من", user=26)
        self.assertNotIn("نمره ریاضی", self.latest_text())

    def test_manual_record_requires_confirmation_and_supports_empty_description(self):
        self.callback(f"record:{self.class_id}")
        self.message("0012345678", user=self.config.admin_id)
        self.message("OFF-10", user=self.config.admin_id)
        self.message("-", user=self.config.admin_id)
        with self.sessions() as session:
            self.assertEqual(session.scalar(select(func.count()).select_from(Discount)), 0)
        self.callback("confirm:" + self.current_nonce())
        with self.sessions() as session:
            record = session.scalar(select(Discount))
            self.assertEqual((record.code, record.description), ("OFF-10", ""))

    def test_record_rejects_nonmembers_and_invalid_values(self):
        self.callback(f"record:{self.class_id}")
        self.message("9999999999", user=self.config.admin_id)
        self.assertIn("عضو فعال", self.latest_text())
        self.message("0012345678", user=self.config.admin_id)
        self.message("x" * 201, user=self.config.admin_id)
        self.assertIn("بین ۱ تا ۲۰۰", self.latest_text())
        self.message("OFF-10", user=self.config.admin_id)
        self.message("x" * 2001, user=self.config.admin_id)
        self.assertIn("بین ۱ تا ۲۰۰۰", self.latest_text())

    def test_record_revalidates_membership_and_feature_on_confirmation(self):
        self.callback(f"record:{self.class_id}")
        self.message("0012345678", user=self.config.admin_id)
        self.message("OFF-10", user=self.config.admin_id)
        self.message("دوره", user=self.config.admin_id)
        nonce = self.current_nonce()
        with self.sessions.begin() as session:
            session.get(Student, self.student_id).active = False
        self.callback("confirm:" + nonce)
        self.assertIn("عضو فعال", self.latest_text())
        with self.sessions.begin() as session:
            session.get(Student, self.student_id).active = True
        self.callback(f"record:{self.class_id}")
        self.message("0012345678", user=self.config.admin_id)
        self.message("OFF-10", user=self.config.admin_id)
        self.message("دوره", user=self.config.admin_id)
        nonce = self.current_nonce()
        with self.sessions.begin() as session:
            session.add(Setting(key="feature:discounts", value="0"))
        self.callback("confirm:" + nonce)
        self.assertIn("غیرفعال", self.latest_text())
        with self.sessions() as session:
            self.assertEqual(session.scalar(select(func.count()).select_from(Discount)), 0)

    def test_added_admin_can_create_records_and_changes_survive_new_bot(self):
        from schoolbot.bot import Bot

        self.add_admin()
        self.runner.bot = Bot(self.config, self.api)
        self.create_record("OFF-NEW", "دوره جدید", user=26)
        with self.sessions() as session:
            self.assertEqual(session.scalar(select(Discount)).code, "OFF-NEW")

    def test_unknown_student_exact_error(self):
        self.message("9999999999")
        self.assertEqual(self.latest_text(), "کد ملی وارد شده در سامانه موجود نیست؛ لطفاً با مدیریت تماس بگیرید.")

    def test_invalid_national_id(self):
        self.message("123")
        self.assertIn("۱۰ رقم", self.latest_text())

    def test_cannot_take_over_account(self):
        self.login_student()
        self.message("0012345678", user=26)
        self.assertIn("قبلاً متصل", self.latest_text())

    def test_login_rate_limit_survives_start(self):
        for _index in range(10):
            self.message("9999999999")
        self.message("/start")
        self.message("0012345678")
        self.assertIn("بیش از حد", self.latest_text())
        with self.sessions() as session:
            self.assertIsNone(session.get(Student, self.student_id).chat_id)

    def test_removing_student_blocks_access_and_keeps_staff_history(self):
        self.educational_fixture(permissions=("roster", "family", "attendance"))
        self.login_student()
        with self.sessions.begin() as session:
            apply_import(session, self.pending())
        self.callback(f"remove:{self.class_id}")
        self.message("0012345678", user=self.config.admin_id)
        self.callback("confirm:" + self.current_nonce())
        with self.sessions() as session:
            self.assertIsNotNone(session.get(Enrollment, (self.class_id, self.student_id)))
            self.assertEqual(session.scalar(select(func.count()).select_from(Attendance)), 1)
            self.assertFalse(session.get(Student, self.student_id).active)
            self.assertEqual(session.get(Student, self.student_id).father_phone, "09111111111")
            self.assertGreater(session.scalar(select(func.count()).select_from(Outbox).where(Outbox.status == "expired")), 0)
        self.message("/start")
        self.assertIn("دسترسی دانش‌آموز به بات غیرفعال است", self.latest_text())
        self.callback(f"absence_cls:{self.class_id}", user=25)
        self.assertIn("دسترسی دانش‌آموز به بات غیرفعال است", self.latest_text())
        self.message("0012345678", user=26)
        self.assertIn("موجود نیست", self.latest_text())
        self.callback(f"ed:roster:{self.class_id}:0", user=41)
        self.assertTrue(any("غیرفعال" in label for label in self.button_texts(self.last_payload_for(41))))
        self.callback(f"ed:student:{self.class_id}:{self.student_id}", user=41)
        self.assertIn("09111111111", self.latest_text())
        self.callback(f"ed:familycontact:{self.class_id}:{self.student_id}", user=41)
        self.assertIn("09222222222", self.latest_text())
        with self.sessions.begin() as session:
            apply_import(session, self.pending(kind="students"))
            self.assertFalse(session.get(Student, self.student_id).active)
        self.callback(f"toggle:{self.student_id}")
        self.callback("confirm:" + self.current_nonce())
        self.message("/start")
        self.assertIn(MY_CLASSES_BUTTON, self.button_texts(self.last_payload_for(25)))

    def test_student_profile_shows_classes_and_saves_manual_edit_after_confirmation(self):
        owner = self.config.admin_id
        self.message("👤 مدیریت دانش‌آموز", user=owner)
        self.message("۰۰۱۲۳۴۵۶۷۸", user=owner)
        self.assertIn("مشاهده کلاس و ویرایش اطلاعات دانش‌آموز", self.button_texts(self.last_payload_for(owner)))
        self.callback(f"student_manage:{self.student_id}:0")
        self.assertIn("ریاضی", self.button_texts(self.last_payload_for(owner)))
        self.callback(f"class:{self.class_id}")
        self.assertIn("ریاضی", self.latest_text())
        self.callback(f"student_edit_manual:{self.student_id}")
        self.assertIn("مدرسه", self.button_texts(self.last_payload_for(owner)))
        self.callback(f"student_edit_field:{self.student_id}:6")
        self.message("مدرسهٔ نمونه", user=owner)
        nonce = self.current_nonce()
        with self.sessions() as session:
            self.assertIsNone(session.get(Student, self.student_id).school)
        self.callback(f"student_manage:{self.student_id}:0")
        self.callback(f"confirm:{nonce}")
        with self.sessions() as session:
            self.assertIsNone(session.get(Student, self.student_id).school)
        self.callback(f"student_edit_field:{self.student_id}:6")
        self.message("مدرسهٔ نمونه", user=owner)
        self.callback(f"confirm:{self.current_nonce()}")
        with self.sessions() as session:
            self.assertEqual(session.get(Student, self.student_id).school, "مدرسهٔ نمونه")
            self.assertIsNotNone(session.get(Enrollment, (self.class_id, self.student_id)))

    def test_student_profile_excel_is_bound_to_request_and_only_patches_edited_fields(self):
        owner = self.config.admin_id
        with self.sessions.begin() as session:
            session.get(Student, self.student_id).mother_phone = "09111111111"
        document = {"file_id": "profile", "file_name": "student-profile.xlsx"}

        def get_workbook():
            self.callback(f"student_edit_excel:{self.student_id}")
            with self.sessions() as session:
                outbox = session.scalar(select(Outbox).where(Outbox.method == "sendDocument").order_by(Outbox.id.desc()))
                return load_workbook(BytesIO(base64.b64decode(outbox.payload["_file"]["content"])))

        def upload(book):
            output = BytesIO()
            book.save(output)
            self.api.content = output.getvalue()
            self.message(None, user=owner, document=document)

        old = get_workbook()
        book = get_workbook()
        upload(old)
        self.assertIn("فایل مربوط به این درخواست نیست", self.latest_text())
        sheet = book["داده‌ها"]
        self.assertEqual(sheet["B2"].value, "0012345678")
        self.assertEqual(sheet["B2"].number_format, "@")
        sheet["A2"] = "=1+1"
        upload(book)
        self.assertIn("فرمول مجاز نیست", self.latest_text())
        sheet["A2"] = "نام اصلاح‌شده"
        sheet["B2"] = "0012345680"
        sheet["C2"] = None
        sheet["E2"] = "-"
        upload(book)
        self.assertIn("پیش‌نمایش", self.latest_text())
        self.callback(f"confirm:{self.current_nonce()}")
        with self.sessions() as session:
            student = session.get(Student, self.student_id)
            self.assertEqual((student.full_name, student.national_id, student.phone, student.mother_phone),
                             ("نام اصلاح‌شده", "0012345680", "09123456789", None))
            self.assertIsNotNone(session.get(Enrollment, (self.class_id, self.student_id)))

    def test_student_profile_rejects_unauthorized_duplicate_and_stale_edits(self):
        owner = self.config.admin_id
        self.callback(f"student_edit_field:{self.student_id}:1", user=25)
        self.assertIn("دسترسی مجاز نیست", self.latest_text())
        with self.sessions.begin() as session:
            session.add(Student(national_id="0012345679", full_name="دیگر", phone=""))
        self.callback(f"student_edit_field:{self.student_id}:1")
        self.message("0012345679", user=owner)
        self.assertIn("برای دانش‌آموز دیگری ثبت شده", self.latest_text())
        self.message("0012345680", user=owner)
        nonce = self.current_nonce()
        with self.sessions.begin() as session:
            session.get(Student, self.student_id).grade = "نهم"
        self.callback(f"confirm:{nonce}")
        self.assertIn("هیچ تغییری ذخیره نشد", self.latest_text())
        with self.sessions() as session:
            self.assertEqual(session.get(Student, self.student_id).national_id, "0012345678")

    def test_student_removal_excel_applies_mixed_choices_only_after_confirmation(self):
        owner = self.config.admin_id
        with self.sessions.begin() as session:
            keep = Student(national_id="0012345679", full_name="بدون تغییر", phone="")
            disable = Student(national_id="0012345680", full_name="حفظ سوابق", phone="")
            other_class = Classroom(title="کلاس دوم")
            session.add_all([keep, disable, other_class])
            session.flush()
            keep_id, disable_id, other_class_id = keep.id, disable.id, other_class.id
            session.add_all([
                Enrollment(student_id=keep_id, classroom_id=self.class_id),
                Enrollment(student_id=disable_id, classroom_id=self.class_id),
                Enrollment(student_id=self.student_id, classroom_id=other_class_id),
                Discount(student_id=self.student_id, classroom_id=other_class_id, code="PERMANENT"),
                Discount(student_id=disable_id, classroom_id=self.class_id, code="RETAINED"),
            ])
        action = f"remove_excel:{self.class_id}"
        self.callback(action, user=41)
        self.assertIn("مجاز نیست", self.latest_text())
        self.callback(f"class:{self.class_id}")
        self.assertIn("حذف دانش‌آموز با اکسل", self.button_texts(self.last_payload_for(owner)))
        self.callback(action)
        with self.sessions() as session:
            files = list(session.scalars(select(Outbox).where(Outbox.method == "sendDocument")))
            self.assertEqual(len(files), 1)
            export_id = files[0].id
            book = load_workbook(BytesIO(base64.b64decode(files[0].payload["_file"]["content"])))
        sheet = book["داده‌ها"]
        self.assertEqual([cell.value for cell in sheet[1]], excel.HEADERS["student_removal"])
        self.assertEqual({row[0].value for row in sheet.iter_rows(min_row=2)},
                         {"0012345678", "0012345679", "0012345680"})
        for code, _, status, permanent in sheet.iter_rows(min_row=2):
            self.assertEqual(status.value, "حفظ")
            if code.value != "0012345679":
                status.value = "حذف"
                permanent.value = "بله" if code.value == "0012345678" else "خیر"
        content = BytesIO()
        book.save(content)
        book.close()
        self.api.content = content.getvalue()
        self.message(user=owner, document={"file_id": "removal"})
        self.assertIn("قابل بازگشت نیست", self.latest_text())
        with self.sessions() as session:
            self.assertIsNotNone(session.get(Student, self.student_id))
            self.assertTrue(session.get(Student, disable_id).active)
        nonce = self.current_nonce()
        self.callback("confirm:" + nonce, user=41)
        self.callback("cancel")
        self.callback("confirm:" + nonce)
        self.assertIn("منقضی", self.latest_text())
        self.callback(action)
        self.message(user=owner, document={"file_id": "removal"})
        self.callback("confirm:" + self.current_nonce())
        self.assertIn("حذف دائمی: 1 نفر | قطع دسترسی با حفظ سوابق: 1 نفر", self.latest_text())
        with self.sessions() as session:
            self.assertIsNone(session.get(Student, self.student_id))
            self.assertIsNone(session.get(Enrollment, (other_class_id, self.student_id)))
            self.assertIsNone(session.scalar(select(Discount).where(Discount.code == "PERMANENT")))
            self.assertFalse(session.get(Student, disable_id).active)
            self.assertIsNotNone(session.get(Enrollment, (self.class_id, disable_id)))
            self.assertIsNotNone(session.scalar(select(Discount).where(Discount.code == "RETAINED")))
            self.assertTrue(session.get(Student, keep_id).active)
            self.assertEqual(session.get(Outbox, export_id).status, "expired")

    def test_student_removal_excel_rejects_invalid_files_and_stale_memberships(self):
        owner = self.config.admin_id
        action = f"remove_excel:{self.class_id}"
        row = ("0012345678", "دانش آموز", "حذف", "بله")
        self.callback(action)
        for rows, classroom_id, expected in (
            ([row], self.class_id + 1, "کلاس یا عملیات"),
            ([(*row[:3], "")], self.class_id, "بله» یا «خیر"),
            ([(*row[:2], "حفظ", "")], self.class_id, "انتخاب نشده"),
            ([row, row], self.class_id, "تکراری"),
            ([row, ("0012345699", "دانش‌آموز دیگر", "حذف", "خیر")], self.class_id, "فهرست فعلی کلاس"),
        ):
            with self.subTest(expected=expected):
                self.api.content = excel.workbook("student_removal", rows, classroom_id)
                self.message(user=owner, document={"file_id": "removal"})
                self.assertIn(expected, self.latest_text())
                with self.sessions() as session:
                    self.assertTrue(session.get(Student, self.student_id).active)
                    self.assertEqual(session.get(Conversation, owner).data["mode"], "upload_student_removal")
        self.api.content = excel.workbook("student_removal", [row], self.class_id)
        self.message(user=owner, document={"file_id": "removal"})
        with self.sessions.begin() as session:
            session.delete(session.get(Enrollment, (self.class_id, self.student_id)))
        self.callback("confirm:" + self.current_nonce())
        self.assertIn("هیچ حذفی انجام نشد", self.latest_text())
        with self.sessions() as session:
            self.assertTrue(session.get(Student, self.student_id).active)

    def test_only_admin_can_permanently_delete_student_and_related_records(self):
        if self.engine.dialect.name == "sqlite":
            with self.engine.begin() as connection:
                connection.execute(text("PRAGMA foreign_keys=ON"))
        self.educational_fixture(permissions=("roster", "family"))
        self.login_student()
        with self.sessions.begin() as session:
            apply_import(session, self.pending())
            attendance = session.scalar(select(Attendance))
            attendance_id = attendance.id
            other = Student(national_id="0012345679", full_name="عضو دیگر", phone="09100000000")
            meeting = Meeting(classroom_id=self.class_id, topic="جلسه", location="مدرسه", starts_at=utcnow())
            homework = Homework(classroom_id=self.class_id, actor_id=41, title="تمرین", instructions="بخوانید",
                                due_date=excel.today()[0])
            session.add_all([other, meeting, homework, GuardianAccount(user_id=50)])
            session.flush()
            other_id, meeting_id, homework_id = other.id, meeting.id, homework.id
            session.add_all([
                AbsenceFollowup(attendance_id=attendance_id, reason="علت", actor_id=41),
                AbsenceRequest(student_id=self.student_id, classroom_id=self.class_id, absence_date=excel.today()[0]),
                Discount(student_id=self.student_id, classroom_id=self.class_id, code="DEMO"),
                MeetingInvite(meeting_id=meeting_id, student_id=self.student_id),
                MeetingInvite(meeting_id=meeting_id, student_id=other_id),
                HomeworkSubmission(homework_id=homework_id, student_id=self.student_id, body="پاسخ"),
                GuardianLink(student_id=self.student_id, guardian_id=50),
                FamilyMessage(classroom_id=self.class_id, student_id=self.student_id, actor_id=41, body="پیام"),
            ])
        self.callback(f"purge:{self.student_id}", user=41)
        self.assertIn("مجاز نیست", self.latest_text())
        self.callback(f"purge:{self.student_id}")
        self.assertIn("قابل بازگشت نیست", self.latest_text())
        with self.sessions() as session:
            self.assertIsNotNone(session.get(Student, self.student_id))
        self.callback("cancel")
        self.callback(f"purge:{self.student_id}")
        self.callback("confirm:" + self.current_nonce())
        self.assertIn("از پایگاه دادهٔ بات حذف شدند", self.latest_text())
        with self.sessions() as session:
            self.assertIsNone(session.get(Student, self.student_id))
            self.assertIsNone(session.get(AbsenceFollowup, attendance_id))
            for model in (Enrollment, Attendance, AbsenceRequest, Discount, MeetingInvite, HomeworkSubmission,
                          GuardianLink, FamilyMessage):
                self.assertIsNone(session.scalar(select(model).where(model.student_id == self.student_id)), model)
            self.assertIsNotNone(session.get(MeetingInvite, (meeting_id, other_id)))
            self.assertIsNotNone(session.get(Homework, homework_id))
            self.assertIsNotNone(session.get(GuardianAccount, 50))
        self.message("0012345678")
        self.assertIn("موجود نیست", self.latest_text())

    def test_admin_can_find_and_purge_student_removed_by_legacy_workflow(self):
        owner = self.config.admin_id
        with self.sessions.begin() as session:
            apply_import(session, self.pending())
            session.delete(session.get(Enrollment, (self.class_id, self.student_id)))
            session.add(Audit(actor_id=owner, action="remove_enrollment",
                              details={"classroom_id": self.class_id, "student_id": self.student_id}))
        self.callback(f"remove:{self.class_id}")
        self.message("0012345678", user=owner)
        self.assertIn("حذف دائمی پرونده و سوابق", self.button_texts(self.last_payload_for(owner)))
        self.message("👤 مدیریت دانش‌آموز", user=owner)
        self.assertIn("پرونده‌های غیرفعال و قدیمی", self.button_texts(self.last_payload_for(owner)))
        self.callback("archived_students:0", user=25)
        self.assertIn("مجاز نیست", self.latest_text())
        self.callback("archived_students:0")
        self.assertTrue(any("0012345678" in label for label in self.button_texts(self.last_payload_for(owner))))
        self.callback(f"student_profile:{self.student_id}")
        self.callback(f"purge:{self.student_id}")
        self.callback("confirm:" + self.current_nonce())
        with self.sessions() as session:
            self.assertIsNone(session.get(Student, self.student_id))
            self.assertIsNone(session.scalar(select(Attendance).where(Attendance.student_id == self.student_id)))
        self.callback("archived_students:0")
        self.assertIn("پرونده‌ای پیدا نشد", self.latest_text())

    def test_unlink_allows_rebinding_with_confirmation(self):
        self.login_student()
        self.callback(f"unlink:{self.student_id}")
        with self.sessions() as session:
            nonce = session.get(Conversation, self.config.admin_id).data["nonce"]
            self.assertEqual(session.get(Student, self.student_id).chat_id, 25)
        self.callback("confirm:" + nonce)
        self.login_student(user=26)
        with self.sessions() as session:
            self.assertEqual(session.get(Student, self.student_id).chat_id, 26)

    def test_failed_update_has_backoff_and_does_not_skip_order(self):
        self.api.error = BaleError(503)
        self.callback(f"upload:attendance:{self.class_id}")
        from unittest.mock import patch

        with patch.object(self.api, "download", side_effect=BaleError(503)):
            self.message(user=self.config.admin_id, document={"file_id": "id", "file_name": "file.xlsx"})
        self.assertFalse(self.runner.process_one())
        with self.sessions() as session:
            failed = session.get(Inbox, self.counter)
            self.assertEqual(failed.status, "pending")
            self.assertEqual(failed.attempts, 1)

    def test_prune_expired_pending_import(self):
        self.message("➕ ایجاد کلاس", user=self.config.admin_id)
        with self.sessions.begin() as session:
            session.get(Conversation, self.config.admin_id).updated_at = utcnow() - timedelta(hours=3)
        self.runner.prune()
        with self.sessions() as session:
            self.assertEqual(session.get(Conversation, self.config.admin_id).data, {})

    def test_inactive_student_rejected(self):
        with self.sessions.begin() as session:
            session.get(Student, self.student_id).active = False
        self.message("0012345678")
        self.assertIn("موجود نیست", self.latest_text())

    def test_admin_menu_and_security(self):
        self.message("/start", user=self.config.admin_id)
        self.message("➕ ایجاد کلاس", user=25)
        self.callback(f"rename:{self.class_id}", user=25)
        with self.sessions() as session:
            self.assertEqual(session.get(Classroom, self.class_id).title, "ریاضی")
        self.assertIn("مجاز نیست", self.latest_text())

    def test_groups_are_ignored(self):
        self.message("/start", user=self.config.admin_id, chat_type="group")
        with self.sessions() as session:
            self.assertEqual(session.scalar(select(func.count()).select_from(Outbox)), 0)

    def test_create_rename_class(self):
        self.message("➕ ایجاد کلاس", user=self.config.admin_id)
        self.message("علوم", user=self.config.admin_id)
        self.callback(f"rename:{self.class_id}")
        self.message("ریاضی جدید", user=self.config.admin_id)
        with self.sessions() as session:
            self.assertEqual(session.get(Classroom, self.class_id).title, "ریاضی جدید")
            self.assertEqual(session.scalar(select(func.count()).select_from(Classroom)), 2)

    def test_contact_setting(self):
        self.message("⚙️ تنظیم راه‌های ارتباطی", user=self.config.admin_id)
        self.message("تماس: 02100000000", user=self.config.admin_id)
        self.login_student()
        self.message("☎️ راه‌های ارتباطی")
        self.assertEqual(self.latest_text(), "تماس: 02100000000")

    def test_attendance_idempotent_and_changes_notify(self):
        self.login_student()
        with self.sessions.begin() as session:
            self.assertEqual(apply_import(session, self.pending()), 1)
        with self.sessions.begin() as session:
            self.assertEqual(apply_import(session, self.pending()), 0)
            self.assertEqual(apply_import(session, self.pending(status="غایب")), 1)
        with self.sessions() as session:
            self.assertEqual(session.scalar(select(func.count()).select_from(Attendance)), 1)
            notices = [item for item in session.scalars(select(Outbox)) if "وضعیت شما" in item.payload.get("text", "")]
            self.assertEqual(len(notices), 2)
            self.assertIn(excel.today()[1], notices[0].payload["text"])

    def test_unbound_student_no_notice(self):
        with self.sessions.begin() as session:
            apply_import(session, self.pending())
        with self.sessions() as session:
            self.assertEqual(session.scalar(select(func.count()).select_from(Outbox)), 0)

    def test_in_bot_attendance_confirm_and_notify(self):
        self.login_student()
        self.callback(f"attend:{self.class_id}")
        with self.sessions() as session:
            nonce = session.get(Conversation, self.config.admin_id).data["nonce"]
        self.callback(f"mark:{nonce}:{self.student_id}:absent")
        with self.sessions() as session:
            self.assertEqual(session.scalar(select(func.count()).select_from(Attendance)), 0)
        self.callback(f"confirm:{nonce}")
        with self.sessions() as session:
            self.assertEqual(session.scalar(select(Attendance)).status, "غایب")
            notices = [item for item in session.scalars(select(Outbox))
                       if item.payload.get("chat_id") == 25 and "وضعیت شما" in item.payload.get("text", "")]
            self.assertEqual(len(notices), 1)
        self.message("📋 حضور و غیاب من")
        self.assertIn("غایب", self.latest_text())
        self.assertIn("ریاضی", self.latest_text())

    def test_cancel_in_bot_attendance_rejects_old_buttons(self):
        self.callback(f"attend:{self.class_id}")
        with self.sessions() as session:
            nonce = session.get(Conversation, self.config.admin_id).data["nonce"]
        self.message("لغو", user=self.config.admin_id)
        self.callback(f"mark:{nonce}:{self.student_id}:present")
        self.assertIn("منقضی", self.latest_text())
        with self.sessions() as session:
            self.assertEqual(session.scalar(select(func.count()).select_from(Attendance)), 0)

    def test_student_attendance_history_is_private(self):
        with self.sessions.begin() as session:
            apply_import(session, self.pending())
        self.message("📋 حضور و غیاب من", user=26)
        self.assertNotIn("ریاضی", self.latest_text())

    def test_import_rejects_foreign_student_atomically(self):
        pending = self.pending()
        pending["rows"].append({"national_id": "9999999999", "name": "ناشناس", "status": "حاضر"})
        with self.assertRaises(ValueError):
            with self.sessions.begin() as session:
                apply_import(session, pending)
        with self.sessions() as session:
            self.assertEqual(session.scalar(select(func.count()).select_from(Attendance)), 0)

    def test_student_import_preserves_binding_and_membership(self):
        self.login_student()
        with self.sessions.begin() as session:
            pending = self.pending("students")
            pending["rows"][0]["name"] = "نام جدید"
            apply_import(session, pending)
        with self.sessions() as session:
            student = session.get(Student, self.student_id)
            self.assertEqual(student.full_name, "نام جدید")
            self.assertEqual(student.chat_id, 25)
            self.assertEqual(session.scalar(select(func.count()).select_from(Enrollment)), 1)

    def test_discount_upsert_and_personal_menu(self):
        self.login_student()
        with self.sessions.begin() as session:
            apply_import(session, self.pending("discounts"))
        with self.sessions.begin() as session:
            pending = self.pending("discounts")
            pending["rows"][0]["description"] = "دوره جدید"
            apply_import(session, pending)
        self.message("🎁 تخفیف‌های من")
        self.assertIn("🎁 تخفیف‌های شما", self.latest_text())
        self.assertIn("🏫 تخفیف کلاس: ریاضی\n🏷 کد تخفیف: OFF-20\n📝 توضیح: دوره جدید", self.latest_text())
        with self.sessions() as session:
            self.assertEqual(session.scalar(select(func.count()).select_from(Discount)), 1)

    def test_discount_class_roster_and_bad_manual_text(self):
        owner = self.config.admin_id
        self.message(DISCOUNTS_ADMIN_BUTTON, user=owner)
        self.assertIn("تخفیف بر اساس کلاس", self.button_texts(self.last_payload_for(owner)))
        self.callback("discount_classes:0")
        self.callback(f"discount_class:{self.class_id}")
        self.callback(f"discount_roster:{self.class_id}:0")
        self.assertIn("دانش آموز | 0012345678", self.button_texts(self.last_payload_for(owner)))
        self.callback(f"discount_student:{self.class_id}:{self.student_id}")
        self.message("BAD\x00CODE", user=owner)
        self.assertIn("کاراکتر کنترلی", self.latest_text())
        self.message("۰۰۷", user=owner)
        self.message("توضیح\x01نامعتبر", user=owner)
        self.assertIn("کاراکتر کنترلی", self.latest_text())
        self.message("دوره ۲۰", user=owner)
        self.callback(f"confirm:{self.current_nonce()}")
        self.callback(f"export:discounts:{self.class_id}")
        with self.sessions() as session:
            document = session.scalar(select(Outbox).where(Outbox.method == "sendDocument"))
            content = base64.b64decode(document.payload["_file"]["content"])
            row = excel.parse(content, "discounts", self.class_id)["rows"][0]
            self.assertEqual((row["code"], row["description"]), ("۰۰۷", "دوره ۲۰"))
            self.assertIsNone(session.scalar(select(Inbox).where(Inbox.status != "done")))

    def test_global_discount_export_import_scope_and_privacy(self):
        owner = self.config.admin_id
        with self.sessions.begin() as session:
            session.add_all([
                Student(national_id="0000000001", full_name="بدون کلاس", phone="", bale_user_id=26, chat_id=26),
                Student(national_id="0000000002", full_name="غیرفعال", phone="", active=False),
            ])
            apply_import(session, self.pending("discounts"))
        self.login_student()
        self.callback("export:discounts:all", user=25)
        self.assertIn("دسترسی مجاز نیست", self.latest_text())
        self.callback("export:discounts:all")
        with self.sessions() as session:
            docs = list(session.scalars(select(Outbox).where(Outbox.method == "sendDocument")))
            self.assertEqual(len(docs), 1)
            data = docs[0].payload["_file"]
            self.assertTrue(data["name"].startswith("discounts-all-"))
            book = load_workbook(BytesIO(base64.b64decode(data["content"])))
        try:
            sheet = book["داده‌ها"]
            rows = {row[0].value: row for row in list(sheet.rows)[1:]}
            self.assertEqual(set(rows), {"0012345678", "0000000001"})
            self.assertIsNone(rows["0012345678"][2].value)
            rows["0000000001"][2].value = "001-OFF"
            buffer = BytesIO()
            book.save(buffer)
            self.api.content = buffer.getvalue()
        finally:
            book.close()
        self.callback(f"upload:discounts:{self.class_id}")
        self.message(user=owner, document={"file_id": "discounts"})
        self.assertIn("عملیات انتخاب‌شده نیست", self.latest_text())
        self.callback("upload:discounts:all")
        self.message(user=owner, document={"file_id": "discounts"})
        self.assertIn("سراسری", self.latest_text())
        with self.sessions() as session:
            self.assertIsNone(session.scalar(select(GlobalDiscount)))
        nonce = self.current_nonce()
        self.callback(f"confirm:{nonce}")
        self.callback(f"confirm:{nonce}")
        self.message("🎁 تخفیف‌های من", user=26)
        self.assertIn("🌐 تخفیف سراسری (مستقل از کلاس)\n🏷 کد تخفیف: 001-OFF", self.latest_text())
        self.assertNotIn("OFF-20", self.latest_text())
        self.message("🎁 تخفیف‌های من")
        self.assertIn("OFF-20", self.latest_text())
        self.assertNotIn("001-OFF", self.latest_text())
        with self.sessions() as session:
            self.assertEqual(len(list(session.scalars(select(GlobalDiscount)))), 1)

    def test_discount_delivery_report_tracks_only_successful_sends(self):
        with self.sessions.begin() as session:
            student = session.get(Student, self.student_id)
            student.bale_user_id = student.chat_id = 25
            session.add_all([
                Discount(student_id=student.id, classroom_id=self.class_id, code="001-C", description="x" * 2000),
                GlobalDiscount(student_id=student.id, code="=001", description="y" * 2000),
            ])

        self.message("🎁 تخفیف‌های من")
        with self.sessions() as session:
            self.assertIsNone(session.scalar(select(Discount)).first_sent_at)
            self.assertIsNone(session.scalar(select(GlobalDiscount)).first_sent_at)
        self.assertTrue(self.runner.deliver_one())
        self.assertIn("001-C", self.api.calls[-1][1]["text"])
        self.assertNotIn("_discount_records", self.api.calls[-1][1])
        self.api.error = BaleError(403)
        self.assertTrue(self.runner.deliver_one())
        self.api.error = None
        with self.sessions() as session:
            first_sent_at = session.scalar(select(Discount)).first_sent_at
            self.assertIsNotNone(first_sent_at)
            self.assertIsNone(session.scalar(select(GlobalDiscount)).first_sent_at)

        self.callback("discount_report:all", user=25)
        with self.sessions() as session:
            self.assertIsNone(session.scalar(select(Outbox).where(Outbox.method == "sendDocument")))

        def report(scope):
            self.callback(f"discount_report:{scope}")
            with self.sessions() as session:
                file = session.scalar(select(Outbox).where(Outbox.method == "sendDocument").order_by(
                    Outbox.id.desc())).payload["_file"]
            return load_workbook(BytesIO(base64.b64decode(file["content"]))).active

        sheet = report("all")
        self.assertEqual(sheet["A2"].value, "0012345678")
        self.assertEqual(sheet["D2"].value, "001-C")
        self.assertEqual(sheet["F2"].value, "ارسال موفق")
        self.assertEqual(sheet["G2"].value, local_time(first_sent_at))
        self.assertEqual((sheet["D3"].value, sheet["D3"].data_type), ("=001", "s"))
        self.assertEqual(sheet["F3"].value, "ارسال ثبت نشده")
        self.assertIsNone(sheet["G3"].value)
        self.assertEqual(report(self.class_id).max_row, 2)

        self.message("🎁 تخفیف‌های من")
        while self.runner.deliver_one():
            pass
        with self.sessions() as session:
            self.assertEqual(session.scalar(select(Discount)).first_sent_at, first_sent_at)
            self.assertIsNotNone(session.scalar(select(GlobalDiscount)).first_sent_at)

    def test_discount_import_revalidates_and_reports_actual_row(self):
        owner = self.config.admin_id
        with self.sessions.begin() as session:
            session.add(Student(national_id="0000000001", full_name="بدون کلاس", phone=""))
        self.api.content = excel.workbook("discounts", [
            ("0012345678", "دانش آموز", "OFF", ""),
            ("9876543210", "بدون کد", "", ""),
            ("0000000001", "بدون کلاس", "OFF", ""),
        ])
        self.callback("upload:discounts:all")
        self.message(user=owner, document={"file_id": "discounts"})
        nonce = self.current_nonce()
        with self.sessions.begin() as session:
            session.scalar(select(Student).where(Student.national_id == "0000000001")).active = False
        self.callback(f"confirm:{nonce}")
        self.assertIn("ردیف 4", self.latest_text())
        with self.sessions() as session:
            self.assertIsNone(session.scalar(select(GlobalDiscount)))

    def test_upload_requires_confirmation_and_is_single_use(self):
        self.api.content = excel.workbook("attendance", [("0012345678", "دانش آموز", "حاضر")], self.class_id,
                                          excel.today()[0].isoformat())
        self.callback(f"upload:attendance:{self.class_id}")
        self.message(user=self.config.admin_id, document={"file_id": "test", "file_name": "test.xlsx"})
        with self.sessions() as session:
            self.assertEqual(session.scalar(select(func.count()).select_from(Attendance)), 0)
            nonce = session.get(Conversation, self.config.admin_id).data["nonce"]
        self.callback("confirm:" + nonce)
        self.callback("confirm:" + nonce)
        with self.sessions() as session:
            self.assertEqual(session.scalar(select(func.count()).select_from(Attendance)), 1)
        self.assertIn("قبلاً انجام شده", self.latest_text())

    def test_cancel_upload(self):
        self.callback(f"upload:students:{self.class_id}")
        self.message("لغو", user=self.config.admin_id)
        with self.sessions() as session:
            self.assertEqual(session.get(Conversation, self.config.admin_id).data, {})

    def test_upload_students_without_phones_keeps_existing_phone(self):
        self.api.content = excel.workbook("students", [
            ("دانش آموز", "0012345678"), ("دانش آموز جدید", "0012345679"),
        ], self.class_id)
        self.callback(f"upload:students:{self.class_id}")
        self.message(user=self.config.admin_id, document={"file_id": "test", "file_name": "test.xlsx"})
        self.callback("confirm:" + self.current_nonce())
        with self.sessions() as session:
            existing = session.get(Student, self.student_id)
            newcomer = session.scalar(select(Student).where(Student.national_id == "0012345679"))
            self.assertEqual(existing.phone, "09123456789")
            self.assertEqual((newcomer.phone, newcomer.father_phone, newcomer.mother_phone), ("", None, None))
            self.assertIsNotNone(session.get(Enrollment, (self.class_id, newcomer.id)))

    def test_selected_broadcast_deduplicates_and_excludes_other_classes(self):
        self.login_student()
        owner = self.config.admin_id
        with self.sessions.begin() as session:
            other = Classroom(title="علوم")
            outside = Classroom(title="فارسی")
            second = Student(national_id="0099999999", full_name="آزمون", phone="09123456789", bale_user_id=90, chat_id=90)
            session.add_all([other, outside, second])
            session.flush()
            other_id = other.id
            session.add_all([Enrollment(student_id=self.student_id, classroom_id=other_id),
                             Enrollment(student_id=second.id, classroom_id=outside.id)])
        self.message("📢 پیام همگانی", user=owner)
        with self.sessions() as session:
            key = session.get(Conversation, owner).data["key"]
        for action in (self.class_id, other_id, "done"):
            self.callback(f"ops:pick:{key}:0:{action}")
        self.message("اطلاعیه", user=owner)
        self.callback("confirm:" + self.current_nonce())
        with self.sessions() as session:
            copies = session.scalars(select(Outbox).where(Outbox.method == "copyMessage"))
            self.assertEqual([m.payload["chat_id"] for m in copies], [25])

    @patch.dict(os.environ, PAYMENT_RETURN_URL="https://school.example/verify")
    @patch("schoolbot.gateways.request")
    def test_payping_callback(self, request):
        import json
        from urllib.parse import urlencode
        from schoolbot.gateways import callback_app
        from schoolbot.models import Bill, Fee
        owner = self.config.admin_id
        self.login_student()
        for action, token in [("token", "wallet"), ("payping", "Bearer example-secret"), ("custom", "other secret")]:
            self.callback("ops:" + action)
            self.message(token, user=owner)
        with self.sessions.begin() as session:
            self.assertNotIn("example-secret", session.get(Setting, "wallet:gateway:payping").value)
            fee = Fee(title="هزینه", amount=12000, audience="all")
            session.add(fee)
            session.flush()
            student = session.scalar(select(Student).where(Student.bale_user_id == 25))
            bill = Bill(student_id=student.id, fee_id=fee.id, payload="old")
            session.add(bill)
            session.flush()
            identifier = bill.id
        self.callback(f"ops:pay:{identifier}", user=25)
        self.assertEqual(self.button_texts(self.last_payload_for(25)), ["بله", "پی‌پینگ"])
        request.return_value = {"paymentCode": "abc", "url": "https://payping.ir/test"}
        self.callback(f"ops:via:{identifier}:payping", user=26)
        request.assert_not_called()
        self.callback(f"ops:via:{identifier}:payping", user=25)
        self.callback(f"ops:pay:{identifier}", user=25)
        request.assert_called_once()
        _, token, body = request.call_args.args
        self.assertEqual((token, body["amount"]), ("example-secret", 12000))
        app = callback_app(self.runner, "/verify")
        def submit(amount):
            data = dict(clientRefId=body["clientRefId"], paymentRefId=123, paymentCode="abc", amount=amount)
            raw = urlencode(dict(status=1, data=json.dumps(data))).encode()
            statuses = []
            app({"REQUEST_METHOD": "POST", "PATH_INFO": "/verify", "CONTENT_LENGTH": str(len(raw)),
                 "wsgi.input": BytesIO(raw)}, lambda status, headers: statuses.append(status))
            return statuses[0]
        self.assertEqual(submit(1), "400 Bad Request")
        request.assert_called_once()
        request.return_value = dict(amount=1, paymentRefId=123)
        self.assertEqual(submit(12000), "400 Bad Request")
        request.return_value = dict(amount=12000, paymentRefId=123)
        self.assertEqual(submit(12000), "200 OK")
        self.assertEqual(submit(12000), "200 OK")
        self.assertEqual(request.call_count, 3)
        with self.sessions() as session:
            self.assertEqual(session.get(Bill, identifier).tracking, "123")

    def test_excel_fees_mixed_audiences_and_repeat_confirmation(self):
        from schoolbot.models import Bill, Fee
        owner = self.config.admin_id
        self.callback("ops:token")
        self.message("wallet-secret", user=owner)
        with self.sessions.begin() as session:
            session.add(Student(national_id="1234567890", full_name="دوم", phone="09111111111"))
        self.callback("ops:fees")
        with self.sessions() as session:
            doc = session.scalar(select(Outbox).where(Outbox.method == "sendDocument"))
            book = load_workbook(BytesIO(base64.b64decode(doc.payload["_file"]["content"])))
        self.assertEqual(book["راهنما"]["A5"].value, "ریاضی")
        sheet = book["داده‌ها"]
        for index, row in enumerate([["بیمه", "۱۰۰۰", "همه", None], ["کتاب", 2000, "کلاس", "ریاضی"],
                                     ["اردو", 3000, "شخص", "۰۰۱۲۳۴۵۶۷۸"]], 2):
            for col, value in enumerate(row, 1):
                sheet.cell(index, col, value)
        buf = BytesIO()
        book.save(buf)
        self.api.content = buf.getvalue()
        self.message(None, user=owner, document={"file_id": "fees"})
        payload = self.last_payload_for(owner)
        self.assertIn("7,000 تومان", payload["text"])
        with self.sessions() as session:
            self.assertIsNone(session.scalar(select(Fee)))
        confirm = payload["reply_markup"]["inline_keyboard"][0][0]["callback_data"]
        self.callback(confirm)
        self.callback(confirm)
        with self.sessions() as session:
            bills = session.execute(select(Fee.title, Bill.student_id).join(Bill)).all()
            self.assertEqual(len(bills), 4)
            self.assertEqual(sorted(title for title, sid in bills if sid != self.student_id), ["بیمه"])

    def test_excel_fees_overlap_and_roster_change(self):
        from schoolbot.models import Fee
        owner = self.config.admin_id
        self.callback("ops:token")
        self.message("wallet-secret", user=owner)
        self.callback("ops:fees")
        rows = [["کتاب", 2000, "کلاس", "ریاضی"], ["کتاب", 3000, "شخص", "0012345678"]]
        self.api.content = excel.workbook("fees", rows)
        self.message(None, user=owner, document={"file_id": "fees"})
        self.assertIn("تکراری", self.latest_text())
        self.api.content = excel.workbook("fees", rows[:1])
        self.message(None, user=owner, document={"file_id": "fees"})
        confirm = self.last_payload_for(owner)["reply_markup"]["inline_keyboard"][0][0]["callback_data"]
        with self.sessions.begin() as session:
            session.delete(session.get(Enrollment, (self.class_id, self.student_id)))
        self.callback(confirm)
        with self.sessions() as session:
            self.assertIsNone(session.scalar(select(Fee)))

    def test_wallet_verification_and_replay(self):
        from schoolbot.models import Bill
        owner = self.config.admin_id
        self.login_student()
        self.callback("ops:token")
        self.message("wallet-secret", user=owner)
        self.assertIn(("getWalletTransactions", {"provider_token": "wallet-secret", "page_size": 1}), self.api.calls)
        self.callback("ops:new")
        self.message("شهریه", user=owner)
        self.message("۱۲۰۰۰", user=owner)
        def click(label):
            buttons = self.last_payload_for(owner)["reply_markup"]["inline_keyboard"]
            self.callback(next(b["callback_data"] for row in buttons for b in row if label in b["text"]))
        click("همه")
        click("ثبت و اطلاع")
        with self.sessions() as session:
            identifier = session.scalar(select(Bill.id))
            self.assertNotIn("wallet-secret", session.get(Setting, "wallet:provider").value)
        self.callback(f"ops:pay:{identifier}", user=26)
        self.assertFalse(any(m == "sendInvoice" for m, _ in self.api.calls))
        self.callback(f"ops:pay:{identifier}", user=25)
        invoice = self.api.calls[-1][1]
        self.assertEqual(invoice["prices"][0]["amount"], 120000)
        base = dict(currency="IRR", total_amount=120000, invoice_payload=invoice["payload"])
        for payer, amount, ok in [(26, 120000, False), (25, 12000, False), (25, 120000, True)]:
            self.counter += 1
            self.runner.ingest([{"update_id": self.counter, "pre_checkout_query": {
                **base, "id": "tx", "from": {"id": payer}, "total_amount": amount}}])
            self.runner.process_one()
            self.assertIs(self.api.calls[-1][1]["ok"], ok)
        receipt = dict(**base, telegram_payment_charge_id="tx", provider_payment_charge_id="ref")
        result = dict(id="tx", amount=120000, userID=25, status="failed", provider_payment_charge_id="ref")
        self.api.call = lambda method, payload: result
        self.message(None, successful_payment=receipt)
        result["status"] = "paid"
        self.message(None, successful_payment={**receipt, "total_amount": 1})
        self.message(None, successful_payment=receipt, forward_date=123)
        with self.sessions() as session:
            self.assertIsNone(session.get(Bill, identifier).paid_at)
        self.message(None, successful_payment=receipt)
        self.message(None, successful_payment=receipt)
        with self.sessions() as session:
            self.assertEqual(session.get(Bill, identifier).tracking, "ref")
            self.assertEqual(sum("پرداخت موفقیت" in x.payload.get("text", "") for x in session.scalars(select(Outbox))), 1)
        self.callback("ops:export:1")
        with self.sessions() as session:
            self.assertTrue(session.scalar(select(Outbox).where(Outbox.method == "sendDocument")))

    def test_student_delegate_and_weekly_report(self):
        owner = self.config.admin_id
        self.callback("ops:delegate")
        self.message("0012345678", user=owner)
        with self.sessions() as session:
            key = session.get(Conversation, owner).data["key"]
        self.callback(f"ops:pick:{key}:0:{self.class_id}")
        self.callback(f"ops:pick:{key}:0:done")
        self.login_student()
        self.message("/refresh")
        self.assertIn("🎓 پنل آموزشی", self.button_texts(self.last_payload_for(25)))
        self.callback(f"ed:absences:{self.class_id}:0", user=25)
        self.assertIn("فقط ثبت", self.latest_text())
        self.callback(f"ed:attendance:{self.class_id}:0", user=25)
        self.assertIn("انتخاب نشده", self.latest_text())
        with self.sessions.begin() as session:
            day, jalali = excel.today()
            session.add(Attendance(classroom_id=self.class_id, student_id=self.student_id, status="حاضر",
                                   session_date=day, jalali_date=jalali))
        self.callback("ops:week:0")
        self.assertIn("دانش آموز — حاضر", self.latest_text())

    def test_broadcast_media_confirm_deduplicated(self):
        self.login_student()
        self.message("📢 پیام همگانی", user=self.config.admin_id)
        self.message(user=self.config.admin_id, photo=[{"file_id": "photo"}])
        with self.sessions() as session:
            self.assertEqual(session.scalar(select(func.count()).select_from(Outbox).where(Outbox.method == "copyMessage")), 0)
            nonce = session.get(Conversation, self.config.admin_id).data["nonce"]
        self.callback("confirm:" + nonce)
        self.callback("confirm:" + nonce)
        with self.sessions() as session:
            copies = list(session.scalars(select(Outbox).where(Outbox.method == "copyMessage")))
            self.assertEqual(len(copies), 1)
            self.assertEqual(copies[0].payload["chat_id"], 25)

    def test_class_broadcast_excludes_other_class(self):
        self.login_student()
        with self.sessions.begin() as session:
            classroom = Classroom(title="دیگر")
            session.add(classroom)
            session.flush()
            self.assertEqual(self.runner.bot.recipients(session, classroom.id), [])
            self.assertEqual(self.runner.bot.recipients(session, self.class_id), [25])

    def test_inbox_duplicate_not_processed_twice(self):
        update = self.message("/start", user=self.config.admin_id)
        self.runner.ingest([update])
        self.assertFalse(self.runner.process_one())
        self.assertEqual(self.runner.offset(), update["update_id"] + 1)
        with self.sessions() as session:
            self.assertEqual(session.scalar(select(func.count()).select_from(Inbox)), 1)

    def test_ingest_preserves_valid_updates_in_a_malformed_out_of_order_batch(self):
        with self.assertLogs("schoolbot", level="WARNING"):
            self.runner.ingest([{"update_id": 11}, None, {"update_id": 9}, {"update_id": 11}, {"update_id": True}])
        self.assertEqual(self.runner.offset(), 12)
        self.runner.ingest([{"update_id": 10}])
        with self.sessions() as session:
            self.assertEqual(list(session.scalars(select(Inbox.update_id).order_by(Inbox.update_id))), [9, 11])
        with self.assertRaises(BaleError):
            self.runner.ingest({"unexpected": []})
        self.assertEqual(self.runner.offset(), 12)

    def test_numeric_prefix_callback_is_acknowledged(self):
        user = self.config.admin_id
        self.runner.ingest([{"update_id": 1, "callback_query": {
            "id": "10001", "from": {"id": user}, "data": "cancel",
            "message": {"chat": {"id": user, "type": "private"}},
        }}])
        self.assertTrue(self.runner.process_one())
        self.assertTrue(self.runner.deliver_one())
        self.assertEqual(self.api.calls[0], ("answerCallbackQuery", {"callback_query_id": "10001"}))

    def test_polling_delivers_start_despite_delayed_update_and_scheduler_error(self):
        admin = self.config.admin_id
        self.runner.ingest([{"update_id": 1}])
        with self.sessions.begin() as session:
            session.get(Inbox, 1).available_at = utcnow() + timedelta(minutes=5)
        start = {"update_id": 2, "message": {
            "from": {"id": admin}, "chat": {"id": admin, "type": "private"}, "text": "/start invite",
        }}
        refresh = {"update_id": 3, "message": {**start["message"], "text": REFRESH_BUTTON}}
        results = iter([True, True, [start, refresh], True, True, []])

        def stop_after_second_poll(method, payload=None):
            if method == "getUpdates" and payload["offset"] == 4:
                self.runner.stop()
            return next(results)

        with patch.object(self.runner, "initialize"), patch("schoolbot.runtime.signal.signal"), patch(
            "schoolbot.runtime.schedule_reminders", side_effect=RuntimeError("scheduler failure"),
        ), patch.object(self.api, "call", side_effect=stop_after_second_poll) as call:
            with self.assertLogs("schoolbot", level="INFO") as logs:
                self.runner.run()
        self.assertIn("getUpdates succeeded", " ".join(logs.output))
        self.assertIn("Meeting reminder job failed", " ".join(logs.output))
        self.assertEqual([entry.args[0] for entry in call.call_args_list],
                         ["getMe", "deleteWebhook", "getUpdates", "sendMessage", "sendMessage", "getUpdates"])
        self.assertIn("گزینه موردنظر", call.call_args_list[3].args[1]["text"])
        self.assertIn(REFRESH_BUTTON, self.button_texts(call.call_args_list[4].args[1]))

    def test_delivery_retry_after_and_failure(self):
        self.message("/start", user=self.config.admin_id)
        self.api.error = BaleError(429, 30)
        self.runner.deliver_one()
        with self.sessions.begin() as session:
            item = session.scalar(select(Outbox))
            self.assertEqual(item.status, "pending")
            self.assertEqual(item.attempts, 1)
            item.available_at = utcnow() - timedelta(seconds=1)
        self.api.error = BaleError(403)
        self.runner.deliver_one()
        with self.sessions() as session:
            self.assertEqual(session.scalar(select(Outbox)).status, "failed")

    def test_delivery_success_scrubs_payload(self):
        self.message("/start", user=self.config.admin_id)
        self.runner.deliver_one()
        with self.sessions() as session:
            item = session.scalar(select(Outbox))
            self.assertEqual(item.status, "sent")
            self.assertEqual(item.payload, {})

    def test_state_survives_runner_recreation(self):
        self.message("➕ ایجاد کلاس", user=self.config.admin_id)
        second = Runner(self.config, self.api, self.engine)
        with second.sessions() as session:
            self.assertEqual(session.get(Conversation, self.config.admin_id).data["mode"], "create")

    def test_expired_confirmation_rejected(self):
        self.message("📢 پیام همگانی", user=self.config.admin_id)
        self.message("خبر", user=self.config.admin_id)
        with self.sessions.begin() as session:
            state = session.get(Conversation, self.config.admin_id)
            nonce = state.data["nonce"]
            state.updated_at = utcnow() - timedelta(hours=3)
        self.callback("confirm:" + nonce)
        self.assertIn("منقضی", self.latest_text())


class ExcelTests(unittest.TestCase):
    def file(self, rows, kind="students", classroom_id=7):
        return excel.workbook(kind, rows, classroom_id, excel.today()[0].isoformat())

    def test_round_trip_leading_zero_and_metadata(self):
        content = self.file([("نام", "0012345678", "09123456789")])
        parsed = excel.parse(content, "students", 7)
        self.assertEqual(parsed["rows"][0]["national_id"], "0012345678")
        self.assertEqual(parsed["rows"][0]["phone"], "09123456789")

    def test_student_sheet_can_omit_any_optional_contact_columns(self):
        source = self.file([("نام", "0012345678", None, None, "۰۹۲۲۲۲۲۲۲۲۲")])
        book = load_workbook(BytesIO(source))
        book.active.delete_cols(3, 2)
        output = BytesIO()
        book.save(output)
        rows = excel.parse(output.getvalue(), "students", 7)["rows"]
        self.assertEqual(rows, [{"national_id": "0012345678", "name": "نام", "mother_phone": "09222222222"}])
        book.active.delete_cols(3)
        output = BytesIO()
        book.save(output)
        book.close()
        self.assertEqual(excel.parse(output.getvalue(), "students", 7)["rows"],
                         [{"national_id": "0012345678", "name": "نام"}])

    def test_invalid_supplied_student_phone_identifies_the_column(self):
        with self.assertRaisesRegex(excel.ExcelError, "ردیف 2: ستون «شماره تماس پدر»"):
            excel.parse(self.file([("نام", "0012345678", None, "123")]), "students", 7)

    def test_wrong_class_and_kind(self):
        content = self.file([("نام", "0012345678", "09123456789")])
        for kind, classroom in [("students", 8), ("attendance", 7)]:
            with self.assertRaises(excel.ExcelError):
                excel.parse(content, kind, classroom)

    def test_duplicate_row_rejected(self):
        row = ("نام", "0012345678", "09123456789")
        with self.assertRaises(excel.ExcelError):
            excel.parse(self.file([row, row]), "students", 7)

    def test_bad_status_and_blank_rejected(self):
        for status in ("", "تاخیر", "present"):
            with self.assertRaises(excel.ExcelError):
                excel.parse(self.file([("0012345678", "نام", status)], "attendance"), "attendance", 7)

    def test_formula_injection_is_text_on_export(self):
        content = self.file([("=HYPERLINK(1)", "0012345678", "09123456789")])
        book = load_workbook(BytesIO(content))
        self.assertEqual(book["داده‌ها"]["A2"].data_type, "s")
        book.close()

    def test_actual_formula_on_upload_rejected(self):
        content = self.file([("نام", "0012345678", "09123456789")])
        book = load_workbook(BytesIO(content))
        book["داده‌ها"]["A2"] = "=1+1"
        output = BytesIO()
        book.save(output)
        book.close()
        with self.assertRaises(excel.ExcelError):
            excel.parse(output.getvalue(), "students", 7)

    def test_max_rows(self):
        content = self.file([("نام", "0012345678", "09123456789"), ("نام دوم", "0012345679", "09123456789")])
        with self.assertRaises(excel.ExcelError):
            excel.parse(content, "students", 7, max_rows=1)

    def test_bad_archive_and_empty_file(self):
        for content in (b"not excel", self.file([])):
            with self.assertRaises(excel.ExcelError):
                excel.parse(content, "students", 7)

    def test_jalali_tehran_today(self):
        current_date, jalali = excel.today()
        import jdatetime

        self.assertEqual(jdatetime.datetime.strptime(jalali, "%Y/%m/%d").date().togregorian(), current_date)


if __name__ == "__main__":
    unittest.main()
