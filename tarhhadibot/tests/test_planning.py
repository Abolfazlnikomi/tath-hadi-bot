import base64
import unittest
from datetime import date, timedelta
from io import BytesIO
from unittest.mock import patch

import jdatetime

from openpyxl import load_workbook
from sqlalchemy import create_engine, inspect, select

from schoolbot.config import Config
from schoolbot.education_access import PERMISSIONS, valid_education_delivery
from schoolbot.education_models import GuardianAccount, GuardianLink, Mentor, MentorClass
from schoolbot.excel import ExcelError
from schoolbot.models import Classroom, Enrollment, Outbox, Student, utcnow
from schoolbot.parent_meeting_models import MeetingSection, MentorMeetingStage, ParentMeeting
from schoolbot.planning import PLAN_BUTTON
from schoolbot.planning_excel import PLAN_SHEET, calendar_rows, plan_book, read_plan, save_book
from schoolbot.planning_models import ClassPlan, Survey, SurveyTextReply, SurveyVote
from schoolbot.runtime import Runner
from schoolbot.surveys import SURVEY_ADMIN_BUTTON, SURVEY_BUTTON, valid_survey_delivery
from schoolbot.test_meetings import FakeAPI


class PlanningTests(unittest.TestCase):
    def setUp(self):
        self.api = FakeAPI()
        self.api.calls = []
        self.runner = Runner(Config("test-token", "unused", backup_required=False), self.api, create_engine("sqlite://"))
        self.addCleanup(self.runner.engine.dispose)
        self.runner.initialize()
        self.admin = self.runner.config.admin_id
        with self.runner.sessions.begin() as session:
            first = Classroom(title="ریاضی")
            second = Classroom(title="علوم")
            student = Student(national_id="0012345678", full_name="دانش‌آموز", phone="09123456789",
                              bale_user_id=101, chat_id=101)
            other = Student(national_id="0012345679", full_name="دانش‌آموز دیگر", phone="09123456788",
                            bale_user_id=102, chat_id=102)
            session.add_all([first, second, student, other, Mentor(user_id=301, name="مربی"),
                             GuardianAccount(user_id=201, chat_id=201)])
            session.flush()
            self.first, self.second = first.id, second.id
            session.add_all([Enrollment(classroom_id=first.id, student_id=student.id),
                             Enrollment(classroom_id=second.id, student_id=other.id),
                             GuardianLink(student_id=student.id, guardian_id=201),
                             MentorClass(mentor_id=301, classroom_id=first.id),
                             MentorClass(mentor_id=301, classroom_id=second.id)])

    def send(self, user_id, *, text=None, callback=None, document=False):
        sender = {"id": user_id}
        message = {"chat": {"id": user_id, "type": "private"}, "from": sender}
        if text is not None:
            message["text"] = text
        if document:
            message["document"] = {"file_id": "file", "file_name": "plan.xlsx"}
        update = {"message": message} if callback is None else {
            "callback_query": {"id": "123", "data": callback, "from": sender, "message": message},
        }
        with self.runner.sessions.begin() as session:
            self.runner.bot.handle(session, update)

    def last(self, user_id, method="sendMessage"):
        with self.runner.sessions() as session:
            return next(item for item in session.scalars(select(Outbox).where(
                Outbox.method == method,
            ).order_by(Outbox.id.desc())) if item.payload.get("chat_id") == user_id)

    def button(self, user_id):
        return self.last(user_id).payload["reply_markup"]["inline_keyboard"][0][0]["callback_data"]

    def document(self, user_id):
        return load_workbook(BytesIO(base64.b64decode(self.last(user_id, "sendDocument").payload["_file"]["content"])))

    def filled(self, book):
        sheet = book[PLAN_SHEET]
        for cell, value in {"C2": "۰۸:۰۰", "D2": "12:00", "E2": "مرور", "F2": "08:15-09:30",
                            "G2": "ریاضی", "H2": "میان‌وعده", "I2": "09:30-10:00"}.items():
            sheet[cell] = value
        return sheet

    def test_calendar_and_upload_validation(self):
        self.assertEqual(len(list(calendar_rows(1403))), 366)
        self.assertEqual(len(list(calendar_rows(1404))), 365)
        book = load_workbook(BytesIO(plan_book(self.first, "ریاضی", 1403)))
        sheet = self.filled(book)
        content = save_book(book)
        self.assertEqual(read_plan(content, self.first, 1403)[0][:6],
                         ["1403/01/01", "بهار", "08:00", "12:00", "مرور", "08:15-09:30"])
        with self.assertRaises(ExcelError):
            read_plan(content, self.second, 1403)
        sheet["I2"] = "09:15-10:00"
        with self.assertRaisesRegex(ExcelError, "هم‌پوشانی"):
            read_plan(save_book(book), self.first, 1403)
        sheet["A2"] = "1403/01/02"
        with self.assertRaisesRegex(ExcelError, "ترتیب"):
            read_plan(save_book(book), self.first, 1403)

    def test_batch_all_and_selected(self):
        for all_rooms, year in ((True, 1403), (False, 1404)):
            self.send(self.admin, callback="gp:batch")
            buttons = self.last(self.admin).payload["reply_markup"]["inline_keyboard"]
            if not all_rooms:
                self.send(self.admin, callback=buttons[0][0]["callback_data"])
                buttons = self.last(self.admin).payload["reply_markup"]["inline_keyboard"]
            self.send(self.admin, callback=buttons[-2][0 if all_rooms else 1]["callback_data"])
            self.send(self.admin, text=str(year))
            book = self.document(self.admin)
            self.filled(book)
            self.api.content = save_book(book)
            self.send(self.admin, document=True)
            self.send(self.admin, callback=self.button(self.admin))
            with self.runner.sessions() as session:
                actual = set(session.scalars(select(ClassPlan.classroom_id).where(ClassPlan.year == year)))
                self.assertEqual(actual, {self.first, self.second} if all_rooms else {self.first})

    def test_survey_toggle_blocks_old_buttons_and_pending_text_response(self):
        with self.runner.sessions.begin() as session:
            survey = Survey(question="پیشنهاد؟", options=[], audience="students", classroom_id=self.first)
            session.add(survey)
            session.flush()
            survey_id = survey.id
        self.send(101, callback=f"sv:open:{survey_id}")
        self.send(self.admin, callback="feature:surveys:0")
        self.send(101, text="نباید ثبت شود")
        self.assertIn("غیرفعال", self.last(101).payload["text"])
        for actor, label in ((101, SURVEY_BUTTON), (self.admin, SURVEY_ADMIN_BUTTON)):
            keyboard = self.last(actor).payload["reply_markup"]["keyboard"]
            self.assertNotIn(label, {button["text"] for row in keyboard for button in row})
        self.send(self.admin, callback=f"sa:export:{survey_id}")
        self.assertIn("غیرفعال", self.last(self.admin).payload["text"])
        with self.runner.sessions() as session:
            self.assertIsNone(session.get(SurveyTextReply, (survey_id, 101)))
        self.send(self.admin, callback="feature:surveys:1")
        self.send(101, callback=f"sv:open:{survey_id}")
        self.send(101, text="پیشنهاد جدید")
        self.assertEqual(self.last(101).payload["text"], "با تشکر از همراهی شما")

    def test_text_survey_and_private_export(self):
        self.send(self.admin, callback=f"sa:draft:students:{self.first}")
        self.send(self.admin, text="پیشنهاد شما؟")
        chosen = self.last(self.admin).payload["reply_markup"]["inline_keyboard"][0][1]["callback_data"]
        self.send(self.admin, callback=chosen)
        self.send(self.admin, callback=self.button(self.admin))
        with self.runner.sessions() as session:
            survey_id = session.scalars(select(Survey.id)).one()
        self.send(101, callback=f"sv:open:{survey_id}")
        self.send(101, text="=پاسخ متنی")
        self.assertEqual(self.last(101).payload["text"], "با تشکر از همراهی شما")
        self.send(101, callback=f"sv:open:{survey_id}")
        self.assertIn("قبلاً", self.last(101).payload["text"])
        self.send(102, callback=f"sa:reply:{survey_id}:0")
        self.assertIn("فقط برای ادمین", self.last(102).payload["text"])
        self.send(self.admin, callback=f"sa:export:{survey_id}")
        book = self.document(self.admin)
        self.assertEqual(book.active["B2"].value, "=پاسخ متنی")
        self.assertEqual(book.active["B2"].data_type, "s")
        with self.runner.sessions() as session:
            self.assertEqual(session.scalars(select(SurveyTextReply.body)).one(), "=پاسخ متنی")

    def test_plan_end_to_end_and_revocation(self):
        self.send(self.admin, text=PLAN_BUTTON)
        self.send(self.admin, callback=f"gp:list:{self.first}:0")
        self.send(self.admin, callback=f"gp:new:{self.first}")
        self.send(self.admin, text="۱۴۰۳")
        book = self.document(self.admin)
        self.filled(book)
        self.api.content = save_book(book)
        self.send(self.admin, document=True)
        confirm = self.button(self.admin)
        with self.runner.sessions() as session:
            self.assertIsNone(session.get(ClassPlan, (self.first, 1403)))
        self.send(self.admin, callback=confirm)
        self.send(self.admin, callback=confirm)
        self.send(301, callback=f"gp:view:{self.first}:1403")
        self.assertIn("مجاز نیست", self.last(301).payload["text"])
        self.send(self.admin, callback=f"ed:perm:301:{self.first}:9:1")
        with self.runner.sessions() as session:
            self.assertEqual(session.get(MentorClass, (301, self.first)).permissions, PERMISSIONS["plan"][0])
        self.send(301, callback=f"ed:class:{self.first}")
        self.assertEqual(self.button(301), f"gp:list:{self.first}:0")
        self.send(301, callback=f"gp:season:{self.first}:1403:0:0")
        self.assertIn("ریاضی", self.last(301).payload["text"])
        self.send(301, callback=f"gp:view:{self.second}:1403")
        self.assertIn("مجاز نیست", self.last(301).payload["text"])
        self.send(301, callback=f"gp:edit:{self.first}:1403")
        self.assertIn("فقط برای ادمین", self.last(301).payload["text"])
        self.send(301, callback=f"gp:export:{self.first}:1403")
        export = self.last(301, "sendDocument")
        timeline = self.document(301)["نمودار گانت"]
        self.assertEqual(timeline["D3"].value, "08:15-09:30")
        self.assertEqual(timeline.cell(3, 38).fill.patternType, "solid")
        self.send(self.admin, callback=f"ed:perm:301:{self.first}:9:0")
        with self.runner.sessions() as session:
            self.assertFalse(valid_education_delivery(session, export, self.admin))

    def test_week_navigation_across_jalali_year_and_global_switch(self):
        saturday = date(2025, 3, 15)
        days = []
        for offset, title in [(-7, "جلسهٔ قبل"), (0, "جلسهٔ جاری ۱"), (6, "جلسهٔ جاری ۲"), (7, "جلسهٔ بعد")]:
            jalali = jdatetime.date.fromgregorian(date=saturday + timedelta(days=offset))
            row = [jalali.strftime("%Y/%m/%d"), "بهار" if jalali.month == 1 else "زمستان",
                   "08:00", "12:00", title, "08:15-09:30", *[""] * 12]
            days.append((jalali.year, row))
        with self.runner.sessions.begin() as session:
            session.get(MentorClass, (301, self.first)).permissions = PERMISSIONS["plan"][0]
            for year in {year for year, _ in days}:
                session.add(ClassPlan(classroom_id=self.first, year=year, revision=str(year),
                                      days=[row for day_year, row in days if day_year == year]))
        with patch("schoolbot.planning.today", return_value=(saturday + timedelta(days=3), "1403/12/28")):
            self.send(301, callback=f"gp:list:{self.first}:0")
            current = self.last(301)
            self.assertIn("هفتهٔ آموزشی جاری", current.payload["text"])
            self.assertIn("جلسهٔ جاری ۱", current.payload["text"])
            self.assertIn("جلسهٔ جاری ۲", current.payload["text"])
            self.assertNotIn("جلسهٔ بعد", current.payload["text"])
            prev_week, next_week = (button["callback_data"] for button in
                                    current.payload["reply_markup"]["inline_keyboard"][0])
            self.send(301, callback=prev_week)
            self.assertIn("جلسهٔ قبل", self.last(301).payload["text"])
            self.send(301, callback=next_week)
            self.assertIn("جلسهٔ بعد", self.last(301).payload["text"])
            self.send(self.admin, callback="feature:plan:0")
            self.send(301, callback=f"ed:class:{self.first}")
            self.assertNotIn("gp:", str(self.last(301).payload.get("reply_markup")))
            self.send(301, callback=next_week)
            self.assertNotIn("جلسهٔ بعد", self.last(301).payload["text"])
            with self.runner.sessions() as session:
                self.assertFalse(valid_education_delivery(session, current, self.admin))
            self.send(self.admin, callback="feature:plan:1")
            self.send(301, callback=f"gp:week:{self.first}:0")
            self.assertIn("جلسهٔ جاری ۲", self.last(301).payload["text"])

    def test_old_mentor_meeting_foreign_key_is_removed_without_losing_response(self):
        with self.runner.sessions.begin() as session:
            section = MeetingSection(title="مربیان")
            session.add(section)
            session.flush()
            meeting = ParentMeeting(section_id=section.id, topic="جلسه", location="کلاس", starts_at=utcnow())
            session.add(meeting)
            session.flush()
            meeting_id = meeting.id
        with self.runner.engine.begin() as connection:
            connection.exec_driver_sql("PRAGMA foreign_keys = ON")
            connection.exec_driver_sql("DROP TABLE mentor_meeting_stages")
            connection.exec_driver_sql("""
                CREATE TABLE mentor_meeting_stages (
                    meeting_id INTEGER NOT NULL REFERENCES parent_meetings(id),
                    revision INTEGER NOT NULL, mentor_id BIGINT NOT NULL REFERENCES mentors(user_id),
                    stage VARCHAR(10) NOT NULL, response VARCHAR(3), responded_at DATETIME, delivered_at DATETIME,
                    PRIMARY KEY (meeting_id, revision, mentor_id, stage)
                )
            """)
            connection.exec_driver_sql(
                "INSERT INTO mentor_meeting_stages (meeting_id, revision, mentor_id, stage, response) VALUES (?, 1, 301, 'initial', 'yes')",
                (meeting_id,),
            )
        self.runner.initialize()
        self.runner.initialize()
        self.assertEqual([key["referred_table"] for key in
                          inspect(self.runner.engine).get_foreign_keys("mentor_meeting_stages")], ["parent_meetings"])
        self.send(self.admin, callback="ed:delmentor:301")
        self.send(self.admin, callback=self.button(self.admin))
        with self.runner.sessions() as session:
            self.assertIsNone(session.get(Mentor, 301))
            self.assertEqual(session.get(MentorMeetingStage, (meeting_id, 1, 301, "initial")).response, "yes")

    def test_surveys_audience_vote_privacy_and_excel(self):
        self.send(self.admin, text=SURVEY_ADMIN_BUTTON)
        self.send(self.admin, callback="sa:new")
        self.send(self.admin, callback="sa:scope:both:0")
        self.send(self.admin, callback=f"sa:draft:both:{self.first}")
        self.send(self.admin, text="کدام برنامه بهتر است؟")
        self.send(self.admin, callback=self.button(self.admin))
        self.send(self.admin, text="پنج‌شنبه\n=جمعه")
        publish = self.button(self.admin)
        self.send(self.admin, callback=publish)
        self.send(self.admin, callback=publish)
        with self.runner.sessions() as session:
            survey_id = session.scalars(select(Survey)).one().id
            notices = list(session.scalars(select(Outbox).where(Outbox.dedupe_key.startswith("surveynotice:"))))
            self.assertEqual({msg.payload["chat_id"] for msg in notices}, {101, 201})
        self.send(201, text=SURVEY_BUTTON)
        self.assertEqual(self.button(201), f"sv:open:{survey_id}")
        self.send(102, callback=f"sv:vote:{survey_id}:0")
        self.assertIn("در دسترس نیست", self.last(102).payload["text"])
        self.send(101, callback=f"sv:vote:{survey_id}:1")
        self.send(101, callback=f"sv:vote:{survey_id}:0")
        self.assertIn("قبلاً", self.last(101).payload["text"])
        self.send(201, callback=f"sa:export:{survey_id}")
        self.assertIn("فقط برای ادمین", self.last(201).payload["text"])
        self.send(self.admin, callback=f"sa:export:{survey_id}")
        sheet = self.document(self.admin).active
        self.assertEqual(sheet["A3"].data_type, "s")
        self.assertEqual((sheet["B2"].value, sheet["B3"].value, sheet["C3"].value), (0, 1, 1))
        self.assertTrue(sheet._charts)
        self.send(self.admin, callback=f"sa:close:{survey_id}")
        self.send(201, callback=f"sv:vote:{survey_id}:0")
        self.assertIn("بسته", self.last(201).payload["text"])
        with self.runner.sessions() as session:
            self.assertEqual(session.scalars(select(SurveyVote)).one().choice, 1)
            self.assertFalse(valid_survey_delivery(session, notices[0], self.admin))
