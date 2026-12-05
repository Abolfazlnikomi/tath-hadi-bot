import secrets

from sqlalchemy import select

from . import excel
from .api import BaleError
from .education_models import Mentor, MentorRegistration

MENTOR_LOGIN_MODE = "mentor_login_phone"
STUDENT_LOGIN_BUTTON = "ورود به‌عنوان دانش‌آموز"
PENDING_MENTORS = ("مربیان در انتظار اولین ورود", "ed:pendingmentors:0")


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
        self.education_say(session, chat_id, f"ثبت یا به‌روزرسانی {len(rows)} مربی تأیید شود؟ حساب‌های متصل تغییر نمی‌کنند.",
                           [[("تأیید ثبت", f"mi:{nonce}"), ("لغو", "cancel")]])

    def mentor_import(self, session, chat_id, user_id, state, nonce):
        pending = state.data
        if not self.allow(session, chat_id, ["excel"]):
            return
        if pending.get("mode") != "mentor_import" or pending.get("nonce") != nonce:
            self.say(session, chat_id, "این درخواست معتبر نیست یا قبلاً ثبت شده است.")
            return
        self.set_state(state)
        registered = sum(self.save_mentor_registration(session, row) for row in pending["rows"])
        self.audit(session, user_id, "mentor_excel_import", count=registered)
        self.education_say(session, chat_id, f"ثبت یا به‌روزرسانی: {registered} | حساب‌های قبلاً متصل (بدون تغییر): "
                           f"{len(pending['rows']) - registered}\n"
                           "مربیان با کد ملی و شماره تماس ثبت‌شده وارد می‌شوند.", [[PENDING_MENTORS]])

    def save_mentor_registration(self, session, row):
        registration = session.get(MentorRegistration, row["national_id"], with_for_update=True)
        if registration is not None and registration.user_id is not None:
            return False
        if registration is None:
            registration = MentorRegistration(national_id=row["national_id"])
            session.add(registration)
        registration.name, registration.phone = row["name"], row["phone"]
        registration.activation_hash = None
        return True

    def pending_mentors(self, session, chat_id, page):
        page_size = 15
        names = list(session.scalars(select(MentorRegistration.name).where(
            MentorRegistration.user_id.is_(None),
        ).order_by(MentorRegistration.name, MentorRegistration.national_id)
            .offset(page * page_size).limit(page_size + 1)))
        heading = "مربیان ثبت‌شده در انتظار اولین ورود"
        body = "\n".join(f"• {name}" for name in names[:page_size]) or "موردی برای نمایش نیست."
        navigation = []
        if page:
            navigation.append(("قبلی", f"ed:pendingmentors:{page - 1}"))
        if len(names) > page_size:
            navigation.append(("بعدی", f"ed:pendingmentors:{page + 1}"))
        self.education_say(session, chat_id, f"{heading}\n{body}",
                           ([navigation] if navigation else []) + [[("بازگشت به مربیان", "ed:manage:0")]])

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
            session.add(Mentor(user_id=user_id, name=registration.name))
            session.flush()
        registration.user_id, registration.activation_hash = user_id, None
        session.delete(throttle)
        self.set_state(state)
        self.audit(session, user_id, "mentor_activate")
        self.say(session, chat_id, f"🌱 {registration.name} عزیز، به پنل مربیان خوش آمدید. کلاس‌ها پس از تخصیص ادمین نمایش داده می‌شوند.",
                 self.mentor_menu(session, user_id))
