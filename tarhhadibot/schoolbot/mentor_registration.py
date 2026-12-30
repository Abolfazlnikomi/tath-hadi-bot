import secrets

from sqlalchemy import func, literal, or_, select

from . import excel
from .api import BaleError
from .education_access import FULL_ACCESS_LABEL, FULL_ACCESS_NOTE, grant_full_mentor_access, record_mentor_entry
from .education_models import Mentor, MentorRegistration
from .models import Student, utcnow
from .preferences import is_admin

MENTOR_LOGIN_MODE = "mentor_login_phone"
STUDENT_LOGIN_BUTTON = "ورود به‌عنوان دانش‌آموز"
PENDING_MENTORS = ("مربیان بدون ورود ثبت‌شده", "ed:pendingmentors:0")
ENTERED_MENTORS = ("مربیان واردشده", "ed:enteredmentors:0")


class MentorRegistrationMixin:
    def mentor_template(self, session, chat_id, state):
        if not self.allow(session, chat_id, ["excel"]):
            return
        self.set_state(state, mode="mentor_upload")
        self.meeting_document(session, chat_id, excel.workbook("mentors"), "mentor-template.xlsx",
                              "نام، کد ملی و شماره تماس مربیان را وارد و فایل را بفرستید.")

    def mentor_upload(self, session, chat_id, state, message):
        if not self.allow(session, chat_id, ["excel"]):
            return
        document = message.get("document")
        if not isinstance(document, dict):
            self.say(session, chat_id, "فایل نمونهٔ تکمیل‌شده را بفرستید.")
            return
        try:
            rows = excel.parse(self.api.download(document), "mentors", None, self.config.max_excel_rows)["rows"]
        except BaleError as error:
            if error.code not in (400, 403, 404):
                raise
            self.say(session, chat_id, "دانلود فایل انجام نشد.")
            return
        except ValueError as error:
            self.say(session, chat_id, f"فایل پذیرفته نشد: {error}")
            return
        nonce = secrets.token_hex(8)
        self.set_state(state, mode="mentor_import", nonce=nonce, rows=rows)
        self.education_say(session, chat_id, f"ثبت یا به‌روزرسانی {len(rows)} مربی تأیید شود؟ حساب‌های متصل تغییر نمی‌کنند."
                           f"\n{FULL_ACCESS_NOTE}",
                           [[("تأیید ثبت", f"mi:{nonce}"), ("لغو", "cancel")],
                            [(f"ثبت با {FULL_ACCESS_LABEL}", f"mi:{nonce}:full")]])

    def mentor_import(self, session, chat_id, user_id, state, selection):
        pending = state.data
        if not self.allow(session, chat_id, ["excel"]):
            return
        nonce, separator, option = selection.partition(":")
        if pending.get("mode") != "mentor_import" or pending.get("nonce") != nonce or (separator and option != "full"):
            self.say(session, chat_id, "این درخواست معتبر نیست یا قبلاً ثبت شده است.")
            return
        self.set_state(state)
        full_access = option == "full"
        registered = sum(self.save_mentor_registration(session, row, full_access=full_access) for row in pending["rows"])
        self.audit(session, user_id, "mentor_excel_import", count=registered, full_access=full_access)
        access_note = "\nدسترسی کامل افراد متصل همان موقع فعال می‌شود؛ برای بقیه هنگام اولین ورود." if full_access else ""
        self.education_say(session, chat_id, f"ثبت یا به‌روزرسانی: {registered} | حساب‌های قبلاً متصل (بدون تغییر): "
                           f"{len(pending['rows']) - registered}\n"
                           f"دانش‌آموزان متصل نیازی به ورود مجدد ندارند.{access_note}", [[ENTERED_MENTORS, PENDING_MENTORS]])

    def save_mentor_registration(self, session, row, *, full_access=False):
        registration = session.get(MentorRegistration, row["national_id"], with_for_update=True)
        if registration is not None and registration.user_id is not None:
            return False
        if registration is None:
            registration = MentorRegistration(national_id=row["national_id"])
            session.add(registration)
        registration.name, registration.phone = row["name"], row["phone"]
        registration.activation_hash = None
        registration.full_access = full_access
        student = session.scalar(select(Student).where(Student.national_id == registration.national_id, Student.active.is_(True),
                                                      Student.bale_user_id.is_not(None), Student.chat_id.is_not(None)))
        if student is not None and self.link_student_mentor(session, student):
            self.notify_student_mentor(session, student)
        return True

    def notify_student_mentor(self, session, student):
        if is_admin(session, student.bale_user_id, self.config.admin_id):
            return
        self.say(session, student.chat_id, "پنل آموزشی مربی برای شما فعال شد؛ نیازی به ورود مجدد نیست.",
                 self.menu(session, user_id=student.bale_user_id))
        self.education_classes(session, student.chat_id, student.bale_user_id, None, False)

    def link_student_mentor(self, session, student):
        if not student.active or student.bale_user_id is None or student.chat_id is None:
            return False
        user_id = student.bale_user_id
        registration = session.get(MentorRegistration, student.national_id, with_for_update=True)
        mentor = session.get(Mentor, user_id)
        if mentor is not None and (not mentor.active or mentor.attendance_only):
            return False
        if registration is None or registration.user_id is not None:
            record_mentor_entry(session, user_id)
            return False
        occupied = session.scalar(select(MentorRegistration.national_id).where(MentorRegistration.user_id == user_id))
        if occupied is not None:
            return False
        if mentor is None:
            mentor = Mentor(user_id=user_id, name=registration.name)
            session.add(mentor)
            session.flush()
        mentor.first_login_at = mentor.first_login_at or utcnow()
        registration.user_id, registration.activation_hash = user_id, None
        if registration.full_access:
            grant_full_mentor_access(session, mentor)
        return True

    def mentor_login_report(self, session, chat_id, page, *, entered):
        page_size = 15
        students = session.scalars(select(Student).join(MentorRegistration, MentorRegistration.national_id == Student.national_id)
                                   .where(MentorRegistration.user_id.is_(None), Student.active.is_(True),
                                          Student.bale_user_id.is_not(None), Student.chat_id.is_not(None))).all()
        for student in students:
            self.link_student_mentor(session, student)
        connected = select(MentorRegistration.user_id).where(MentorRegistration.user_id == Mentor.user_id).exists()
        student_entered = select(Student.id).where(Student.bale_user_id == Mentor.user_id, Student.active.is_(True),
                                                   Student.chat_id.is_not(None)).exists()
        has_entered = or_(Mentor.first_login_at.is_not(None), connected, student_entered)
        query = select(Mentor.name.label("name"), Mentor.user_id.label("user_id"),
                       literal("").label("registration_key")).where(has_entered if entered else ~has_entered)
        if not entered:
            query = query.union_all(select(MentorRegistration.name, literal(None), MentorRegistration.national_id)
                                    .where(MentorRegistration.user_id.is_(None)))
        records = query.subquery()
        total = session.scalar(select(func.count()).select_from(records))
        names = list(session.execute(select(records.c.name, records.c.user_id).order_by(
            records.c.name, records.c.user_id, records.c.registration_key,
        ).offset(page * page_size).limit(page_size + 1)))
        title, start = ENTERED_MENTORS if entered else PENDING_MENTORS
        prefix = start.rsplit(":", 1)[0]
        body = "\n".join(f"• {name}" + (f" (شناسه بله: {account_id})" if account_id is not None else "")
                         for name, account_id in names[:page_size]) or "موردی برای نمایش نیست."
        navigation = []
        if page:
            navigation.append(("قبلی", f"{prefix}:{page - 1}"))
        if len(names) > page_size:
            navigation.append(("بعدی", f"{prefix}:{page + 1}"))
        self.education_say(session, chat_id, f"{title} | تعداد: {total}\n{body}",
                           ([navigation] if navigation else [])
                           + [[PENDING_MENTORS if entered else ENTERED_MENTORS],
                              [("بازگشت به مربیان", "ed:manage:0")]])

    def mentor_phone_prompt(self, session, chat_id, state, error=None):
        keyboard = {"remove_keyboard": True}
        if state.data.get("student_option"):
            keyboard = {"keyboard": [[{"text": STUDENT_LOGIN_BUTTON}]], "resize_keyboard": True}
        prompt = "لطفاً شماره تماس ثبت‌شده برای ورود به پنل مربی را ارسال کنید."
        self.say(session, chat_id, f"{error}\n{prompt}" if error else prompt, keyboard)

    def mentor_login(self, session, chat_id, user_id, state, text):
        pending = state.data
        if pending["chat_id"] != chat_id:
            return
        throttle = self.allow_login_attempt(session, chat_id, user_id)
        if throttle is None:
            return
        try:
            phone = excel.phone_number(excel.normalize(text))
        except ValueError as error:
            self.mentor_phone_prompt(session, chat_id, state, str(error))
            return
        registration = session.get(MentorRegistration, pending["national_id"], with_for_update=True)
        if registration is None or registration.user_id is not None:
            self.set_state(state)
            self.say(session, chat_id, "این کد ملی برای ورود قابل استفاده نیست؛ لطفاً با مدیریت تماس بگیرید.",
                     {"remove_keyboard": True})
            return
        if registration.phone != phone:
            self.mentor_phone_prompt(session, chat_id, state, "شماره تماس با اطلاعات ثبت‌شده مطابقت ندارد.")
            return

        occupied = session.scalar(select(MentorRegistration.national_id).where(MentorRegistration.user_id == user_id))
        mentor = session.get(Mentor, user_id)
        if occupied or (mentor is not None and not mentor.active):
            self.say(session, chat_id, "این حساب قابل اتصال نیست؛ با مدیریت تماس بگیرید.")
            return
        if mentor is None:
            mentor = Mentor(user_id=user_id, name=registration.name)
            session.add(mentor)
            session.flush()
        if mentor.first_login_at is None:
            mentor.first_login_at = utcnow()
        if registration.full_access:
            grant_full_mentor_access(session, mentor)
        registration.user_id, registration.activation_hash = user_id, None
        session.delete(throttle)
        self.set_state(state)
        self.audit(session, user_id, "mentor_activate")
        access_note = ("کلاس‌های موجود در پنل شما در دسترس‌اند." if registration.full_access
                       else "کلاس‌ها پس از تخصیص ادمین نمایش داده می‌شوند.")
        self.say(session, chat_id, f"🌱 {registration.name} عزیز، به پنل مربیان خوش آمدید. {access_note}",
                 self.mentor_menu(session, user_id))
