import base64
import unittest
from datetime import time, timedelta
from io import BytesIO

import jdatetime
from openpyxl import load_workbook
from sqlalchemy import create_engine, inspect, select

from . import excel
from .bot import ADMIN_SETTINGS_BUTTON, REFRESH_BUTTON
from .config import Config
from .education_models import GuardianAccount, GuardianLink, Mentor, MentorClass, MentorRegistration
from .meetings import RESPONSES, TEHRAN, schedule_reminders, valid_family_delivery
from .models import AbsenceRequest, Classroom, Conversation, Enrollment, Meeting, MeetingInvite, Outbox, Setting, Student, utcnow
from .runtime import Runner
from .parent_meetings import local_time, parent_delivery_stage, schedule_parent_meetings
from .parent_meeting_models import MeetingSection, MentorMeetingStage, ParentMeeting, ParentMeetingClass, ParentMeetingStage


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

    def last(self, user, method="sendMessage", *, skip_home=False):
        with self.runner.sessions() as session:
            return next(item.payload for item in session.scalars(select(Outbox).where(Outbox.method == method)
                        .order_by(Outbox.id.desc())) if item.payload.get("chat_id") == user
                        and not (skip_home and item.payload.get("text") == "منوی اصلی"))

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
            day, hour = date_text.split()
            self.api.content = excel.workbook("meeting_slots", [("نام", "0000000000", day, hour)], self.room_id)
            self.send(admin, document={"file_id": "fake"})
            self.assertIn("پذیرفته نشد", self.last(admin)["text"])
            self.api.content = excel.workbook("meeting_slots", [("0012345678", "0012345678", day, hour)], self.room_id)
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
            section = MeetingSection(title="آموزشی")
            session.add_all([room, section])
            session.flush()
            second = room.id
            session.add(Enrollment(classroom_id=second, student_id=self.student_ids[0]))
            session.add(GuardianAccount(user_id=201, chat_id=201))
            session.flush()
            for student_id in self.student_ids:
                session.add(GuardianLink(student_id=student_id, guardian_id=201))
            meeting = ParentMeeting(section_id=section.id, topic="معارفه", location="سالن",
                                    starts_at=utcnow() + timedelta(days=5), photo_id="small")
            session.add(meeting)
            session.flush()
            for room_id in (self.room_id, second):
                session.add(ParentMeetingClass(meeting_id=meeting.id, classroom_id=room_id))
        self.send(admin, "/start")
        def confirm():
            self.send(admin, callback=self.last(admin)["reply_markup"]["inline_keyboard"][0][0]["callback_data"])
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
        self.send(201, "/family")
        self.send(201, "/family_meetings")
        self.assertEqual(self.last(201)["reply_markup"]["inline_keyboard"][0][0]["callback_data"], f"pf:view:{meeting_id}")
        self.send(202, callback=f"pf:r:{meeting_id}:1:new:yes")
        self.assertIn("از طریق مدیریت", self.last(202)["text"])
        self.send(201, callback=f"pf:r:{meeting_id}:1:new:yes")
        self.assertIn("ثبت شد", self.last(201)["text"])
        self.send(201, callback=f"pf:r:{meeting_id}:1:three:no")
        self.assertIn("قبلاً ثبت شده", self.last(201)["text"])
        self.send(201, callback=f"pf:edit:{meeting_id}")
        self.send(201, callback=self.last(201)["reply_markup"]["inline_keyboard"][0][1]["callback_data"])
        self.assertIn("علت عدم حضور", self.last(201)["text"])
        self.send(201, "تداخل کاری")
        self.send(201, callback=f"pf:r:{meeting_id}:1:one:yes")
        self.assertIn("قبلاً ثبت شده", self.last(201)["text"])
        self.send(admin, callback=f"pm:export:{meeting_id}")
        book = load_workbook(BytesIO(base64.b64decode(self.last(admin, "sendDocument")["_file"]["content"])))
        report = book["پاسخ جامع والدین"]
        self.assertEqual([report.cell(2, index).value for index in (4, 5, 6)],
                         [RESPONSES["no"], RESPONSES[None], RESPONSES[None]])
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
            self.assertEqual(session.get(ParentMeetingStage, (meeting_id, 1, 201, "new")).response, "no")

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
        self.assertIn("در دسترس نیست", self.last(201, skip_home=True)["text"])
        self.send(302, callback=f"mf:view:{meeting_id}")
        self.assertIn("در دسترس نیست", self.last(302, skip_home=True)["text"])
        self.send(301, "/mentor_meetings")
        self.assertIn("برنامه مربیان", self.last(301)["text"])
        self.assertIn("inline_keyboard", self.last(301)["reply_markup"])
        self.send(301, callback=f"mf:r:{meeting_id}:1:new:yes")
        self.assertIn("keyboard", self.last(301)["reply_markup"])
        self.send(301, callback=f"mf:r:{meeting_id}:1:new:no")
        self.assertIn("قبلاً ثبت شده", self.last(301)["text"])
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
        self.send(101, "/start")
        self.send(101, "📅 جلسات من")
        callback = self.last(101)["reply_markup"]["inline_keyboard"][0][0]["callback_data"]
        self.assertEqual(callback, f"my:view:{meeting_id}:{self.student_ids[0]}")
        self.send(101, callback=callback)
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
        self.assertIn("جلسه‌ای برای نمایش نیست", self.last(102)["text"])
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

    def test_excel_skips_incomplete_rows_and_previews_both_groups(self):
        admin = self.runner.config.admin_id
        with self.runner.sessions.begin() as session:
            for name, code in (("بدون تاریخ", "0012345680"), ("بدون نوبت", "0012345681")):
                student = Student(national_id=code, full_name=name, phone="09123456789")
                session.add(student)
                session.flush()
                session.add(Enrollment(classroom_id=self.room_id, student_id=student.id))
        self.send(admin, callback=f"mt:choose:{self.room_id}")
        self.send(admin, "جلسه خانواده")
        self.send(admin, "سالن")
        self.send(admin, callback="mt:audience:e")
        content = base64.b64decode(self.last(admin, "sendDocument")["_file"]["content"])
        day = local_time(utcnow() + timedelta(days=5)).split()[0]
        with BytesIO() as edited:
            book = load_workbook(BytesIO(content))
            sheet = book["داده‌ها"]
            for row in sheet.iter_rows(min_row=2):
                if row[1].value == "0012345678":
                    row[2].value, row[3].value = day, time(9, 30)
                if row[1].value == "0012345679":
                    row[2].value = day
                if row[1].value == "0012345680":
                    row[3].value = "۱۱:۰۰"
            book.save(edited)
            book.close()
            self.api.content = edited.getvalue()
        self.send(admin, document={"file_id": "fake"})
        preview = self.last(admin)
        selected, skipped = preview["text"].split("برای این افراد نوبت ثبت نمی‌شود")
        self.assertIn("0012345678", selected)
        self.assertIn("09:30", selected)
        for name in ("0012345679", "بدون تاریخ", "بدون نوبت"):
            self.assertIn(name, skipped)
        with self.runner.sessions() as session:
            self.assertIsNone(session.scalar(select(Meeting)))
        self.send(admin, callback=preview["reply_markup"]["inline_keyboard"][0][0]["callback_data"])
        with self.runner.sessions() as session:
            invite = session.scalars(select(MeetingInvite)).one()
            self.assertEqual(invite.student_id, self.student_ids[0])

    def test_excel_without_complete_slots_keeps_upload_open(self):
        admin = self.runner.config.admin_id
        self.send(admin, callback=f"mt:choose:{self.room_id}")
        self.send(admin, "جلسه")
        self.send(admin, "سالن")
        self.send(admin, callback="mt:audience:e")
        self.api.content = excel.workbook("meeting_slots", [("0012345678", "0012345678", "", "10:00")], self.room_id)
        self.send(admin, document={"file_id": "fake"})
        self.assertIn("برای هیچ دانش‌آموزی هر دو ستون تاریخ و ساعت تکمیل نشده", self.last(admin)["text"])
        with self.runner.sessions() as session:
            self.assertIsNone(session.scalar(select(Meeting)))
            self.assertEqual(session.get(Conversation, admin).data["mode"], "meeting_upload")

    def test_manual_slots_can_be_edited_and_saved_without_excel(self):
        admin = self.runner.config.admin_id
        with self.runner.sessions.begin() as session:
            session.add(Setting(key="feature:excel", value="0"))
        self.send(admin, callback=f"mt:choose:{self.room_id}")
        self.send(admin, "جلسه")
        self.send(admin, "سالن")
        self.assertIn("ثبت دستی", self.last(admin)["reply_markup"]["inline_keyboard"][0][0]["text"])
        self.send(admin, callback="mt:audience:d")
        first, second = (f"mt:person:{student_id}" for student_id in self.student_ids)
        self.send(admin, callback=first)
        self.send(admin, "نامعتبر")
        self.assertIn("معتبر نیست", self.last(admin)["text"])
        day = local_time(utcnow() + timedelta(days=5)).split()[0]
        self.send(admin, f"{day} 9:00")
        self.send(admin, callback=second)
        self.send(admin, f"{day} 10:00")
        self.send(admin, callback="mt:preview:0")
        preview = self.last(admin)
        self.send(admin, callback=preview["reply_markup"]["inline_keyboard"][1][0]["callback_data"])
        self.send(admin, callback=second)
        self.send(admin, callback=f"mt:drop:{self.student_ids[1]}")
        self.send(admin, callback=first)
        self.send(admin, f"{day} 11:30")
        self.send(admin, callback="mt:preview:0")
        preview = self.last(admin)
        self.assertIn("11:30", preview["text"])
        self.assertIn("0012345679", preview["text"].split("برای این افراد نوبت ثبت نمی‌شود")[1])
        self.send(admin, callback=preview["reply_markup"]["inline_keyboard"][0][0]["callback_data"])
        with self.runner.sessions() as session:
            invite = session.scalars(select(MeetingInvite)).one()
            self.assertEqual(invite.student_id, self.student_ids[0])
            self.assertEqual(local_time(invite.meeting.starts_at), f"{day} 11:30")

    def test_unified_excel_slots_and_permanent_delete(self):
        admin = self.runner.config.admin_id
        with self.runner.sessions.begin() as session:
            session.add(GuardianAccount(user_id=201, chat_id=201))
            session.flush()
            session.add(GuardianLink(student_id=self.student_ids[0], guardian_id=201))
        self.send(admin, callback=f"mt:choose:{self.room_id}")
        self.send(admin, "جلسه خانواده")
        self.send(admin, "سالن")
        self.send(admin, callback="mt:audience:e")
        content = base64.b64decode(self.last(admin, "sendDocument")["_file"]["content"])
        book = load_workbook(BytesIO(content))
        sheet = book["داده‌ها"]
        self.assertEqual(sheet["B2"].value, "0012345678")
        self.assertEqual(sheet["A3"].value, "0012345679")
        for index in (2, 3):
            day, hour = local_time(utcnow() + timedelta(days=index + 3)).split()
            sheet[f"C{index}"] = day
            sheet[f"D{index}"] = hour
        content = BytesIO()
        book.save(content)
        book.close()
        self.api.content = content.getvalue()
        self.send(admin, document={"file_id": "fake"})
        self.send(admin, callback=self.last(admin)["reply_markup"]["inline_keyboard"][0][0]["callback_data"])
        with self.runner.sessions() as session:
            invites = session.scalars(select(MeetingInvite).order_by(MeetingInvite.student_id)).all()
            self.assertEqual(len(invites), 2)
            self.assertNotEqual(invites[0].meeting.starts_at, invites[1].meeting.starts_at)
            first, second = (invite.meeting_id for invite in invites)
            notice = session.scalars(select(Outbox).where(Outbox.dedupe_key.startswith("familymeeting:"))).one()
            self.assertTrue(valid_family_delivery(session, notice, utcnow()))
        self.send(201, "/family")
        self.send(201, "📅 جلسات من")
        rows = self.last(201)["reply_markup"]["inline_keyboard"]
        view = f"my:view:{first}:{self.student_ids[0]}"
        self.assertEqual([row[0]["callback_data"] for row in rows], [view])
        self.send(201, callback=view)
        answer = self.last(201)["reply_markup"]["inline_keyboard"][0][0]["callback_data"]
        self.send(102, callback=answer)
        self.assertIn("در دسترس نیست", self.last(102)["text"])
        self.send(201, callback=answer)
        self.send(101, "/start")
        self.send(101, callback=view)
        self.assertIn(RESPONSES["yes"], self.last(101)["text"])
        self.send(admin, callback=f"mt:purge:{first}")
        confirmation = self.last(admin)["reply_markup"]["inline_keyboard"][0][0]["callback_data"]
        self.send(201, callback=confirmation)
        with self.runner.sessions() as session:
            self.assertIsNotNone(session.get(Meeting, first))
        self.send(admin, callback=confirmation)
        with self.runner.sessions() as session:
            self.assertIsNone(session.get(Meeting, first))
            self.assertIsNone(session.get(MeetingInvite, (first, self.student_ids[0])))
            self.assertIsNone(session.scalar(select(Outbox.id).where(Outbox.dedupe_key.startswith(f"familymeeting:{first}:"))))
            self.assertIsNotNone(session.get(Meeting, second))
        self.send(201, callback=answer)
        self.assertIn("در دسترس نیست", self.last(201)["text"])

    def test_legacy_cancelled_meeting_can_be_permanently_deleted(self):
        admin = self.runner.config.admin_id
        with self.runner.sessions.begin() as session:
            section = MeetingSection(title="قدیمی")
            session.add(section)
            session.flush()
            meeting = ParentMeeting(section_id=section.id, topic="اولیا", location="سالن", starts_at=utcnow(), cancelled=True)
            session.add(meeting)
            session.flush()
            meeting_id = meeting.id
            session.add(ParentMeetingClass(meeting_id=meeting_id, classroom_id=self.room_id))
        self.send(admin, "/start")
        self.send(admin, "📅 جلسات")
        self.assertIn(f"pm:view:{meeting_id}", [button["callback_data"] for row in
                      self.last(admin)["reply_markup"]["inline_keyboard"] for button in row])
        self.send(admin, callback=f"pm:purge:{meeting_id}")
        self.send(admin, callback=self.last(admin)["reply_markup"]["inline_keyboard"][0][0]["callback_data"])
        with self.runner.sessions() as session:
            self.assertIsNone(session.get(ParentMeeting, meeting_id))
            self.assertIsNone(session.get(ParentMeetingClass, (meeting_id, self.room_id)))

    def test_connected_students_get_mentor_panel_without_login(self):
        bot = self.runner.bot
        with self.runner.sessions.begin() as session:
            bot.save_mentor_registration(session, {"national_id": "0012345678", "name": "مربی اول",
                                                   "phone": "09123456789"}, full_access=True)
            session.add(MentorRegistration(national_id="0012345679", name="مربی دوم", phone="09123456789",
                                           full_access=True))
        self.assertIn("کلاس‌های پنل آموزشی", self.last(101)["text"])
        self.send(102, REFRESH_BUTTON)
        self.assertIn("کلاس‌های پنل آموزشی", self.last(102)["text"])
        with self.runner.sessions() as session:
            for user_id, code in ((101, "0012345678"), (102, "0012345679")):
                self.assertEqual(session.get(MentorRegistration, code).user_id, user_id)
                self.assertIsNotNone(session.get(Mentor, user_id).first_login_at)
                self.assertIsNotNone(session.get(MentorClass, (user_id, self.room_id)))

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
        self.send(101, REFRESH_BUTTON)
        self.assertIn("keyboard", self.last(101)["reply_markup"])
        while self.runner.deliver_one():
            pass
        notices = [payload for method, payload in self.api.calls if method == "sendMessage" and payload["chat_id"] == 101]
        self.assertTrue(any(payload["reply_markup"].get("remove_keyboard") for payload in notices))
        buttons = next(payload["reply_markup"]["inline_keyboard"][0] for payload in notices
                       if "inline_keyboard" in payload["reply_markup"])
        self.send(101, REFRESH_BUTTON)
        self.assertIn("پاسخ خانواده", self.last(101)["text"])
        self.send(101, callback=f"absence_cls:{self.room_id}")
        self.assertIn("پاسخ خانواده", self.last(101)["text"])
        self.send(101, photo=[{"file_id": "attempt-before-reply"}])
        self.assertIn("پاسخ خانواده", self.last(101)["text"])
        self.send(101, callback=buttons[1]["callback_data"])
        self.assertIn("علت عدم حضور", self.last(101)["text"])
        self.send(101, "/cancel")
        self.send(101, "📸 عکس من")
        self.assertIn("علت عدم حضور", self.last(101)["text"])
        self.assertTrue(self.last(101)["reply_markup"]["remove_keyboard"])
        with self.runner.sessions.begin() as session:
            self.assertIsNone(session.get(MeetingInvite, (meeting_id, self.student_ids[0])).response)
            near = session.get(Meeting, meeting_id).starts_at.replace(tzinfo=utcnow().tzinfo) - timedelta(hours=2)
            schedule_reminders(session, near)
            schedule_reminders(session, near)
            self.assertEqual(len(session.scalars(select(Outbox).where(Outbox.dedupe_key.endswith(":again"))).all()), 1)
        self.send(101, "سفر خانوادگی")
        self.assertIn("keyboard", self.last(101)["reply_markup"])
        with self.runner.sessions() as session:
            self.assertEqual(session.get(MeetingInvite, (meeting_id, self.student_ids[0])).response_reason, "سفر خانوادگی")
        self.send(101, callback=buttons[0]["callback_data"])
        self.assertIn("قبلاً ثبت شده", self.last(101)["text"])
        edit = self.last(101)["reply_markup"]["inline_keyboard"][0][0]["callback_data"]
        self.send(101, callback=edit)
        self.send(101, callback=self.last(101)["reply_markup"]["inline_keyboard"][0][0]["callback_data"])
        with self.runner.sessions() as session:
            invite = session.get(MeetingInvite, (meeting_id, self.student_ids[0]))
            self.assertEqual(invite.response, "yes")
            self.assertIsNone(invite.response_reason)

    def test_answer_unlocks_other_family_account_but_not_other_pending_meeting(self):
        with self.runner.sessions.begin() as session:
            session.add(GuardianAccount(user_id=201, chat_id=201))
            session.flush()
            session.add(GuardianLink(student_id=self.student_ids[0], guardian_id=201))
        first = self.create("a")
        with self.runner.sessions.begin() as session:
            second = Meeting(classroom_id=self.room_id, topic="نوبت دیگر", location="سالن", starts_at=utcnow() + timedelta(days=4))
            session.add(second)
            session.flush()
            second_id = second.id
            session.add(MeetingInvite(meeting_id=second_id, student_id=self.student_ids[0]))
            schedule_reminders(session)
        while self.runner.deliver_one():
            pass
        self.send(201, REFRESH_BUTTON)
        self.assertIn("پاسخ خانواده", self.last(201)["text"])
        self.send(201, callback=f"my:r:{first}:{self.student_ids[0]}:1:yes")
        self.assertIn("نوبت دیگر", self.last(201)["text"])
        self.send(101, callback=f"mr:{second_id}:1:yes")
        self.assertIn("keyboard", self.last(101)["reply_markup"])
        self.send(201, REFRESH_BUTTON)
        self.assertIn("keyboard", self.last(201)["reply_markup"])
