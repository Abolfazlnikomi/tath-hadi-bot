import base64
import secrets
from datetime import date, timedelta

import jdatetime
from sqlalchemy import func, select, update

from . import excel
from .api import BaleError
from .backups import BACKUP_BUTTON, BackupMixin
from .coins import CoinsMixin
from .consultations import ConsultationsMixin
from .education import EducationMixin
from .education_access import (
    ATTENDANCE_STAFF_BUTTON, ID_MAX, MENTOR_ADMIN, MENTOR_PANEL, attendance_only, bound_student, identifiers, mentor_active,
    delegated_classes, record_mentor_entry,
)
from .education_models import GuardianAccount, MentorRegistration
from .features import (
    ATTENDANCE_BUTTON, COINS_ADMIN_BUTTON, COINS_STUDENT_BUTTON, CONSULTATION_BUTTON, CONTACT_BUTTON,
    DISCOUNTS_ADMIN_BUTTON, FEATURES, HOMEWORK_BUTTON, MY_CLASSES_BUTTON, MY_MEETINGS_BUTTON, REMINDER_BUTTON,
    STUDENT_MEETING_BUTTON, SURVEY_ADMIN_BUTTON, SURVEY_BUTTON, TEXT_FEATURES, callback_features, enabled, state_features,
)
from .meetings import MeetingsMixin, unanswered_invitation
from .mentor_registration import MENTOR_LOGIN_MODE, STUDENT_LOGIN_BUTTON, MentorRegistrationMixin
from .models import (
    Attendance, Audit, Bill, Classroom, Conversation, Discount, Enrollment, GlobalDiscount, LoginThrottle, Outbox, Setting,
    Student, utcnow,
)
from .operations import OperationsMixin, FINANCE, PAYMENTS, ROLLS
from .parent_meetings import MENTOR_MEETING_BUTTON, PARENT_BUTTON, ParentMeetingsMixin, local_time
from .planning import PLAN_BUTTON, PlanningMixin
from .preferences import is_admin, records_button, records_title, save_setting
from .reminders import SmartRemindersMixin
from .service import (
    absence_reason_valid, apply_import, attendance_label, delay_label, discount_scope, discount_students,
    get_pending_absences, members, previously_removed, purge_student, register_absence,
    revoke_student_access, validate_import,
)
from .student_profiles import StudentProfilesMixin
from .surveys import SurveyMixin

REFRESH_BUTTON = "🔄 به‌روزرسانی بات"
STUDENT_LOGIN_PHONES = {"student_login_father": "پدر", "student_login_mother": "مادر"}
STUDENT_LOGIN_FIELDS = {"student_login_grade": ("پایهٔ تحصیلی", 40), "student_login_school": ("نام مدرسه", 200)}
STUDENT_MENTOR_VERIFY = "student_login_mentor_verify"
STUDENT_LOGIN_MODES = STUDENT_LOGIN_PHONES.keys() | STUDENT_LOGIN_FIELDS.keys() | {STUDENT_MENTOR_VERIFY}
STUDENT_ALIASES = {"🪙 سکه‌های هادی": COINS_STUDENT_BUTTON, "🗓 مشاوره": CONSULTATION_BUTTON,
                   "🏫 کلاس‌های من": MY_CLASSES_BUTTON, "📋 حضور و غیاب من": ATTENDANCE_BUTTON}
STUDENT_ID_PROMPT = "لطفاً کد ملی ۱۰ رقمی خود را ارسال کنید."
ARCHIVED_STUDENTS_BUTTON = ("پرونده‌های غیرفعال و قدیمی", "archived_students:0")
ADMIN_SETTINGS_BUTTON = "⚙️ تنظیمات و دسترسی‌ها"
ADMIN_SETTINGS = {
    "admins": "👥 مدیریت ادمین‌ها",
    "mentors": MENTOR_ADMIN,
    "features": "⚙️ امکانات بات",
    "contacts": "⚙️ تنظیم راه‌های ارتباطی",
    "records": "🎁 نام بخش تخفیف/رکوردها",
}


def is_refresh(text):
    label = text.lstrip("🔄\ufe0f ").translate(str.maketrans({"ي": "ی", "ك": "ک", "\u200c": None}))
    compact = "".join(label.split())
    return text == "/refresh" or compact in {"بهروزرسانی", "بروزرسانی", "بهروزرسانیبات", "بروزرسانیبات"}

STUDENT_MENU = [
    [MY_CLASSES_BUTTON, ATTENDANCE_BUTTON],
    ["📝 ثبت عدم حضور", COINS_STUDENT_BUTTON],
    [HOMEWORK_BUTTON, CONSULTATION_BUTTON],
    [SURVEY_BUTTON],
    [MY_MEETINGS_BUTTON, "🎁 تخفیف‌های من"],
    [CONTACT_BUTTON, REFRESH_BUTTON],
]
ADMIN_MENU = [
    [ROLLS],
    ["🏫 کلاس‌ها", "➕ ایجاد کلاس"],
    [MENTOR_PANEL, "👤 مدیریت دانش‌آموز"],
    ["📅 جلسات", CONSULTATION_BUTTON],
    ["📢 پیام همگانی", "📋 گزارش درخواست‌های عدم حضور"],
    [FINANCE],
    [REMINDER_BUTTON, "📊 وضعیت ارسال‌ها"],
    [DISCOUNTS_ADMIN_BUTTON, COINS_ADMIN_BUTTON],
    [PLAN_BUTTON, SURVEY_ADMIN_BUTTON],
    [BACKUP_BUTTON],
    [ADMIN_SETTINGS_BUTTON, "☎️ راه‌های ارتباطی"],
    [REFRESH_BUTTON, "لغو"],
]


def inline(rows):
    return {"inline_keyboard": [[{"text": title, "callback_data": data} for title, data in row] for row in rows]}


def reply(admin=False):
    return {"keyboard": [[{"text": text} for text in row] for row in (ADMIN_MENU if admin else STUDENT_MENU)],
            "resize_keyboard": True}


from .photos import PHOTO, photo_rows, photo_route


class Bot(OperationsMixin, MeetingsMixin, CoinsMixin, EducationMixin, MentorRegistrationMixin, ParentMeetingsMixin, SmartRemindersMixin,
          ConsultationsMixin, PlanningMixin, SurveyMixin, BackupMixin, StudentProfilesMixin):
    def __init__(self, config, api):
        self.config = config
        self.api = api

    def queue(self, session, method, payload):
        markup = payload.get('reply_markup') or {}
        if 'keyboard' in markup or 'remove_keyboard' in markup:
            session.info.setdefault('sent_menus', {})[payload.get('chat_id')] = markup
        session.add(Outbox(method=method, payload=payload))

    def say(self, session, chat_id, text, markup=None):
        if markup is None and not session.info.get("meeting_gate"):
            student = session.scalar(select(Student).where(Student.chat_id == chat_id, Student.active.is_(True)))
            if student and not is_admin(session, student.bale_user_id, self.config.admin_id):
                markup = self.menu(session, user_id=student.bale_user_id)
        for offset in range(0, len(text), 3500):
            payload = {"chat_id": chat_id, "text": text[offset:offset + 3500]}
            if markup is not None and offset + 3500 >= len(text):
                payload["reply_markup"] = markup
            self.queue(session, "sendMessage", payload)

    def state(self, session, user_id):
        state = session.get(Conversation, user_id)
        if state is None:
            state = Conversation(user_id=user_id, data={})
            session.add(state)
        return state

    def set_state(self, state, **data):
        state.data = data
        state.updated_at = utcnow()

    def audit(self, session, user_id, action, **details):
        session.add(Audit(actor_id=user_id, action=action, details=details))

    def home(self, session, chat_id, admin, user_id=None):
        self.say(session, chat_id, "گزینه موردنظر را انتخاب کنید.", self.menu(session, admin, user_id))

    def menu(self, session, admin=False, user_id=None):
        markup = reply(admin)
        if not admin and user_id is not None and mentor_active(session, user_id):
            markup["keyboard"].extend(self.mentor_menu(session, user_id, False)["keyboard"][:1])
        elif not admin and delegated_classes(session, user_id):
            markup["keyboard"].append([{"text": MENTOR_PANEL}])
        markup["keyboard"] = [
            [button for button in row if enabled(session, TEXT_FEATURES.get(button["text"], ""))
             and (button["text"] != MY_MEETINGS_BUTTON or enabled(session, "meetings"))]
            for row in markup["keyboard"]
        ]
        markup["keyboard"] = [row for row in markup["keyboard"] if row]
        if enabled(session, 'online_pay'):
            markup['keyboard'].insert(len(markup['keyboard']) // 2, [{'text': PAYMENTS}])
        for row in markup["keyboard"]:
            for button in row:
                if button["text"] == "🎁 تخفیف‌های من":
                    button["text"] = records_button(session)
        markup['keyboard'][:0] = photo_rows(session, self.config.admin_id, user_id, admin)
        if admin:
            keys = [item for row in markup['keyboard'] for item in row]
            markup['keyboard'] = [keys[i:i+2] for i in range(0, len(keys), 2)]
        if not markup["keyboard"]:
            return {"remove_keyboard": True}
        return markup

    def mentor_menu(self, session, user_id=None, include_topics=True):
        restricted = attendance_only(session, user_id)
        row = [{"text": ATTENDANCE_STAFF_BUTTON if restricted else MENTOR_PANEL}]
        topics = photo_rows(session, self.config.admin_id, user_id, False) if include_topics else []
        if not restricted and enabled(session, "meetings"):
            row.append({"text": MENTOR_MEETING_BUTTON})
        return {"keyboard": topics + [row, [{"text": REFRESH_BUTTON}, {"text": "لغو"}]], "resize_keyboard": True}

    def guardian_menu(self, session, user_id):
        rows = photo_rows(session, self.config.admin_id, user_id, False)
        if enabled(session, "meetings") and enabled(session, "my_meetings"):
            rows.append([{"text": MY_MEETINGS_BUTTON}])
        return {'keyboard': rows + [[{'text': '/family'}, {'text': REFRESH_BUTTON}]], 'resize_keyboard': True}

    def refresh_menu(self, session, chat_id, user_id, state, admin, attendance_staff):
        if admin:
            self.home(session, chat_id, True, user_id)
        elif bound_student(session, user_id, chat_id) is not None and mentor_active(session, user_id):
            self.home(session, chat_id, False, user_id)
            self.education_classes(session, chat_id, user_id, state, False)
        elif attendance_staff:
            if mentor_active(session, user_id):
                record_mentor_entry(session, user_id)
                self.say(session, chat_id, "برای انتخاب کلاس، پنل حضور و غیاب را باز کنید.",
                         self.mentor_menu(session, user_id))
            else:
                self.say(session, chat_id, "دسترسی مسئول حضور و غیاب غیرفعال است.", {"remove_keyboard": True})
        elif state.data.get("mode") in STUDENT_LOGIN_MODES:
            self.student_phone_prompt(session, chat_id, state.data["mode"])
        elif state.data.get("mode") == MENTOR_LOGIN_MODE:
            self.mentor_phone_prompt(session, chat_id, state)
        elif bound_student(session, user_id, chat_id) is not None:
            self.home(session, chat_id, False, user_id)
        elif mentor_active(session, user_id):
            record_mentor_entry(session, user_id)
            self.say(session, chat_id, "برای مشاهده کلاس‌ها، پنل خودتان را باز کنید.", self.mentor_menu(session, user_id))
        elif (guardian := session.get(GuardianAccount, user_id)) and guardian.chat_id == chat_id:
            self.say(session, chat_id, 'منوی خانواده', self.guardian_menu(session, user_id))
        else:
            self.say(session, chat_id, STUDENT_ID_PROMPT, {"remove_keyboard": True})

    def admin_settings_menu(self, session, chat_id, user_id):
        rows = [[(label, f"settings:{key}")] for key, label in ADMIN_SETTINGS.items()
                if (key != "admins" or user_id == self.config.admin_id)
                and enabled(session, TEXT_FEATURES.get(label, ""))]
        self.say(session, chat_id, "تنظیمات و دسترسی‌های مدیریت", inline(rows))

    def admins_menu(self, session, chat_id, page=0):
        admins = list(session.scalars(select(Setting).where(Setting.key.startswith("admin:"))
                                      .order_by(Setting.key).offset(page * 15).limit(16)))
        rows = [[("افزودن ادمین", "admin_add")]]
        rows.extend([(f"حذف ادمین {item.key.split(':')[1]}", f"admin_remove:{item.key.split(':')[1]}")]
                    for item in admins[:15])
        navigation = []
        if page:
            navigation.append(("قبلی", f"admins:{page - 1}"))
        if len(admins) > 15:
            navigation.append(("بعدی", f"admins:{page + 1}"))
        if navigation:
            rows.append(navigation)
        rows.append([("بازگشت به تنظیمات و دسترسی‌ها", "settings:menu")])
        self.say(session, chat_id,
                 f"مدیر اصلی: {self.config.admin_id}\nمدیر اصلی قابل حذف نیست. ادمین‌های دیگر به مدیریت بات دسترسی دارند، نه مدیریت ادمین‌ها.",
                 inline(rows))

    def archived_students_menu(self, session, chat_id, page):
        page_size = 10
        enrolled = select(Enrollment.student_id).where(Enrollment.student_id == Student.id).exists()
        removed = select(Audit.id).where(
            Audit.action == "remove_enrollment", Audit.details["student_id"].as_integer() == Student.id,
        ).exists()
        records = list(session.scalars(select(Student).where(
            Student.active.is_(False) | ~enrolled | removed,
        ).order_by(Student.full_name, Student.id).offset(page * page_size).limit(page_size + 1)))
        rows = [[(f"{student.full_name} | {student.national_id}", f"student_profile:{student.id}")]
                for student in records[:page_size]]
        navigation = []
        if page:
            navigation.append(("قبلی", f"archived_students:{page - 1}"))
        if len(records) > page_size:
            navigation.append(("بعدی", f"archived_students:{page + 1}"))
        if navigation:
            rows.append(navigation)
        self.say(session, chat_id, "پرونده‌های غیرفعال، بدون کلاس یا دارای سابقهٔ حذف از کلاس:"
                 if records else "در این صفحه پرونده‌ای پیدا نشد.", inline(rows) if rows else None)

    def student_profile(self, session, chat_id, student):
        self.say(session, chat_id,
                 f"{student.full_name}\nکد ملی: {student.national_id}\nشماره: {student.phone or 'ثبت نشده'}"
                 f"\nپدر: {student.father_phone or 'ثبت نشده'}\nمادر: {student.mother_phone or 'ثبت نشده'}"
                 f"\nپایه: {student.grade or 'ثبت نشده'}\nمدرسه: {student.school or 'ثبت نشده'}"
                 f"\nفعال: {'بله' if student.active else 'خیر'}\nمتصل: {'بله' if student.chat_id else 'خیر'}",
                 inline([
                     [("مشاهده کلاس و ویرایش اطلاعات دانش‌آموز", f"student_manage:{student.id}:0")],
                     [("قطع دسترسی (حفظ سوابق)" if student.active else "بازگرداندن دسترسی", f"toggle:{student.id}")],
                     [("قطع اتصال حساب بله", f"unlink:{student.id}")],
                     [("حذف دائمی پرونده و سوابق", f"purge:{student.id}")],
                     [ARCHIVED_STUDENTS_BUTTON],
                 ]))

    def allow(self, session, chat_id, features):
        if any(not enabled(session, feature) for feature in features):
            self.say(session, chat_id, "این امکان در حال حاضر توسط مدیر غیرفعال شده است.")
            return False
        return True

    def feature_menu(self, session, chat_id):
        self.say(session, chat_id, "برای فعال یا غیرفعال کردن هر امکان، دکمه آن را بزنید.", inline([
            [(
             f"{'✅ فعال' if enabled(session, key) else '⛔ غیرفعال'} | {records_title(session) if key == 'discounts' else title}",
             f"feature:{key}:{0 if enabled(session, key) else 1}")]
            for key, title in FEATURES.items()
        ]))

    def handle(self, session, update):
        from hashlib import sha256
        from json import dumps
        if session.info.get('handling_menu'):
            return self._handle(session, update)
        session.info['handling_menu'] = True
        session.info['sent_menus'] = {}
        try:
            result = self._handle(session, update)
            if session.info.get("meeting_locked"):
                return result
            cb = update.get('callback_query')
            src = cb if isinstance(cb, dict) else update
            msg = src.get('message')
            if not isinstance(msg, dict) or 'successful_payment' in msg:
                return result
            sender = (src if cb else msg).get('from')
            chat = msg.get('chat')
            if not isinstance(sender, dict) or not isinstance(chat, dict) or chat.get('type') != 'private':
                return result
            u, c = sender.get('id'), chat.get('id')
            if type(u) is not int or type(c) is not int:
                return result
            admin = is_admin(session, u, self.config.admin_id)
            sent = session.info['sent_menus'].get(c)
            if sent and (sent.get('remove_keyboard') or any(b.get('request_contact') for row in sent.get('keyboard', []) for b in row)):
                return result
            if admin or bound_student(session, u, c) is not None:
                menu = self.menu(session, admin, u)
            elif mentor_active(session, u):
                menu = self.mentor_menu(session, u)
            elif (guardian := session.get(GuardianAccount, u)) and guardian.chat_id == c:
                menu = self.guardian_menu(session, u)
            else:
                return result
            key = f'menu_digest:{u}:{c}'
            digest = sha256(dumps(menu, sort_keys=True).encode()).hexdigest()
            last = session.get(Setting, key)
            if sent is not None and sent != menu:
                if last:
                    last.value = ''
            elif not last or last.value != digest:
                if not sent:
                    self.say(session, c, 'منوی اصلی', menu)
                save_setting(session, key, digest)
            return result
        finally:
            session.info.pop('handling_menu', None)
            session.info.pop('sent_menus', None)
            session.info.pop("meeting_locked", None)

    @staticmethod
    def rsvp_text(session, text):
        if is_refresh(text) or text.startswith("📸 ") or text in TEXT_FEATURES or text in (
            PARENT_BUTTON, STUDENT_MEETING_BUTTON, MENTOR_MEETING_BUTTON, MENTOR_PANEL, ATTENDANCE_STAFF_BUTTON,
            PLAN_BUTTON, SURVEY_BUTTON, SURVEY_ADMIN_BUTTON, PAYMENTS, "🗂 موضوعات عکس", records_button(session),
        ):
            return ""
        return text

    def meeting_gate(self, session, chat_id, user_id, state, *, callback=None, text=""):
        invitation = unanswered_invitation(session, user_id, chat_id)
        if invitation is None:
            if state.data.get("mode") == "rsvp_reason" and state.data.get("required_reply"):
                self.set_state(state)
            return False
        digest = session.get(Setting, f"menu_digest:{user_id}:{chat_id}")
        if digest is not None:
            digest.value = ""
        session.info["meeting_gate"] = True
        try:
            if callback and callback.startswith(("mr:", "my:r:", "pf:r:", "mf:r:")):
                if callback.startswith(("mr:", "my:r:")):
                    self.registered_participant(session, chat_id, user_id, callback)
                else:
                    self.parent_meeting_participant(session, chat_id, user_id, callback)
            elif callback is None and state.data.get("mode") == "rsvp_reason":
                reason = self.rsvp_text(session, text)
                if reason:
                    self.meeting_reason(session, chat_id, user_id, state, reason)
            invitation = unanswered_invitation(session, user_id, chat_id)
            if invitation is not None:
                session.info["meeting_locked"] = True
                if state.data.get("mode") == "rsvp_reason":
                    if not state.data.get("required_reply"):
                        self.set_state(state, **{**state.data, "required_reply": True})
                    if callback is None and not self.rsvp_text(session, text):
                        self.say(session, chat_id, "برای ثبت پاسخ، علت عدم حضور را بنویسید.", {"remove_keyboard": True})
                else:
                    self.say(session, chat_id, "برای باز شدن منوی بات، ابتدا به دعوت جلسه پاسخ دهید.",
                             {"remove_keyboard": True})
                    if invitation.startswith("my:"):
                        self.registered_participant(session, chat_id, user_id, invitation)
                    else:
                        self.parent_meeting_participant(session, chat_id, user_id, invitation)
            return True
        finally:
            session.info.pop("meeting_gate", None)

    def _handle(self, session, update):
        if "pre_checkout_query" in update:
            self.checkout(session, update["pre_checkout_query"])
            return
        callback = update.get("callback_query")
        if callback is not None and not isinstance(callback, dict):
            return
        message = callback.get("message", {}) if callback else update.get("message", {})
        if not isinstance(message, dict):
            return
        sender = callback.get("from", {}) if callback else message.get("from", {})
        chat = message.get("chat", {})
        if not isinstance(sender, dict) or not isinstance(chat, dict):
            return
        user_id, chat_id = sender.get("id"), chat.get("id")
        if type(user_id) is not int or type(chat_id) is not int or chat.get("type") != "private":
            return
        admin = is_admin(session, user_id, self.config.admin_id)
        if not callback and "successful_payment" in message:
            if not any(key.startswith("forward_") for key in message):
                self.settle(session, user_id, chat_id, message["successful_payment"])
            return
        student_account = bound_student(session, user_id, chat_id) if not admin else None
        if student_account is not None:
            self.link_student_mentor(session, student_account)
        restricted_mentor = not admin and attendance_only(session, user_id)
        # Only unlinked accounts need the attendance-only router. Keep mentor
        # permissions restricted even when the same chat has a student panel.
        attendance_staff = restricted_mentor and student_account is None
        if user_id == self.config.admin_id:
            setting = session.get(Setting, "admin_chat_id")
            if setting:
                setting.value = str(chat_id)
            else:
                session.add(Setting(key="admin_chat_id", value=str(chat_id)))
        if admin:
            chat_setting = session.get(Setting, f"admin_chat:{user_id}")
            if chat_setting is None or chat_setting.value != str(chat_id):
                save_setting(session, f"admin_chat:{user_id}", str(chat_id))
        state = self.state(session, user_id)
        if state.data and (utcnow() - state.updated_at.replace(tzinfo=utcnow().tzinfo)) > timedelta(hours=2):
            self.set_state(state)
        blocked = not admin and session.scalar(select(Student.id).where(
            Student.bale_user_id == user_id, Student.active.is_(False),
        )) is not None
        if callback:
            callback_id = callback.get("id")
            if (isinstance(callback_id, str) and callback_id) or type(callback_id) is int:
                self.queue(session, "answerCallbackQuery", {"callback_query_id": str(callback_id)})
            if blocked:
                self.say(session, chat_id, "دسترسی دانش‌آموز به بات غیرفعال است؛ با مدیریت تماس بگیرید.",
                         {"remove_keyboard": True})
                return
            data = callback.get("data")
            if not admin and self.meeting_gate(session, chat_id, user_id, state,
                                               callback=data if isinstance(data, str) else ""):
                return
            if not isinstance(data, str) or not data:
                return
            if admin and self.backup_gate(session, chat_id, user_id, state, callback=data):
                return
            if data.startswith('px:'):
                return photo_route(self, session, chat_id, user_id, state, admin, data[3:])
            if data.startswith("bk:"):
                self.say(session, chat_id, "پشتیبان‌گیری فقط برای ادمین مجاز است.")
                return
            if attendance_staff and not data.startswith("ed:"):
                self.say(session, chat_id, "این حساب فقط به پنل حضور و غیاب دسترسی دارد.")
                return
            if restricted_mentor and data.startswith(("coins:", "mf:", "cs:")):
                self.say(session, chat_id, "دسترسی به این بخش مجاز نیست.")
                return
            if not admin and state.data.get("mode") in STUDENT_LOGIN_MODES:
                self.student_phone_prompt(session, chat_id, state.data["mode"])
                return
            if not admin and state.data.get("mode") == MENTOR_LOGIN_MODE:
                self.mentor_phone_prompt(session, chat_id, state)
                return
            if state.data.get("mode") == "rsvp_reason" and not data.startswith(("mr:", "my:r:", "pf:r:", "mf:r:")):
                self.say(session, chat_id, "ابتدا علت عدم حضور را بنویسید.")
                return
            if data.startswith("me:"):
                self.meeting_edit_choice(session, chat_id, user_id, state, data)
                return
            if data.startswith("ops:"):
                self.operations_callback(session, chat_id, user_id, state, admin, data)
                return
            if data.startswith("gp:"):
                self.plan_callback(session, chat_id, user_id, state, admin, data)
                return
            if data.startswith(("sa:", "sv:")):
                self.survey_callback(session, chat_id, user_id, state, admin, data)
                return
            if data.startswith("ed:"):
                self.education_callback(session, chat_id, user_id, state, admin, data)
                return
            if data.startswith("hw:"):
                self.student_homework_callback(session, chat_id, user_id, state, data)
                return
            if data.startswith(("pf:", "mf:")):
                self.parent_meeting_participant(session, chat_id, user_id, data)
                return
            if data.startswith("cf:"):
                self.consultation_family(session, chat_id, user_id, state, data)
                return
            if data.startswith("cs:"):
                self.consultation_staff(session, chat_id, user_id, state, data)
                return
            if data.startswith("coins:") and (admin or mentor_active(session, user_id)):
                self.coins_callback(session, chat_id, user_id, state, data)
                return
            if data.startswith(("mr:", "my:")):
                self.registered_participant(session, chat_id, user_id, data)
                return
            # کال‌بک‌های مربوط به ثبت عدم حضور توسط دانش‌آموز دسترسی ادمین نمی‌خواهند
            if data.startswith(("absence_cls:", "absence_day:")) or (data.startswith("confirm:") and state.data.get("mode") == "confirm_absence") or (data == "cancel" and not admin):
                self.student_callback(session, chat_id, user_id, state, data)
                return
            if not admin:
                self.say(session, chat_id, "دسترسی مجاز نیست.")
                return
            if data.startswith("sr:"):
                self.reminder_callback(session, chat_id, user_id, state, data)
                return
            if data.startswith("mi:"):
                self.mentor_import(session, chat_id, user_id, state, data[3:])
                return
            if data.startswith(("pm:", "mm:")):
                self.parent_meeting_admin(session, chat_id, user_id, state, data)
                return
            if data.startswith("mt:"):
                self.meeting_admin_callback(session, chat_id, user_id, state, data)
                return
            self.callback(session, chat_id, user_id, state, data)
            return
        raw_text = message.get("text")
        text = raw_text.strip() if isinstance(raw_text, str) else ""
        text = STUDENT_ALIASES.get(text, text)
        if blocked:
            self.say(session, chat_id, "دسترسی دانش‌آموز به بات غیرفعال است؛ با مدیریت تماس بگیرید.",
                     {"remove_keyboard": True})
            return
        if not admin and self.meeting_gate(session, chat_id, user_id, state, text=text):
            return
        if not admin and not isinstance(raw_text, str) and state.data.get('mode') != 'px':
            return
        if admin and self.backup_gate(session, chat_id, user_id, state, text=text, document=message.get("document")):
            return
        if text in (PHOTO, '/photos', '🗂 موضوعات عکس'):
            return photo_route(self, session, chat_id, user_id, state, admin, 'home')
        if text.startswith('📸 '):
            return photo_route(self, session, chat_id, user_id, state, admin, 'label:' + text)
        if state.data.get('mode') == 'px':
            if not (is_refresh(text) or text.startswith('/') or text in TEXT_FEATURES or text in ('لغو','منوی اصلی')):
                return photo_route(self, session, chat_id, user_id, state, admin, '', message)
            self.set_state(state)
        if is_refresh(text):
            self.refresh_menu(session, chat_id, user_id, state, admin, attendance_staff)
            return
        if text.split(maxsplit=1)[:1] == ["/start"]:
            text = "/start"
        if text == "/id":
            self.say(session, chat_id, f"شناسه عددی حساب شما: {user_id}")
            return
        if attendance_staff:
            if not mentor_active(session, user_id):
                self.say(session, chat_id, "دسترسی مسئول حضور و غیاب غیرفعال است.", {"remove_keyboard": True})
            elif text in (ATTENDANCE_STAFF_BUTTON, MENTOR_PANEL, "/attendance"):
                self.education_classes(session, chat_id, user_id, state, False)
            elif text in ("/start", "/cancel", "لغو", "منوی اصلی"):
                if text == "/start":
                    record_mentor_entry(session, user_id)
                self.set_state(state)
                self.say(session, chat_id, "برای انتخاب کلاس، پنل حضور و غیاب را باز کنید.", self.mentor_menu(session, user_id))
            elif state.data.get("mode", "").startswith("education_"):
                self.education_message(session, chat_id, user_id, state, False, text)
            else:
                self.say(session, chat_id, "این حساب فقط به پنل حضور و غیاب دسترسی دارد.", self.mentor_menu(session, user_id))
            return
        if state.data.get("mode") == "rsvp_reason":
            self.meeting_reason(session, chat_id, user_id, state, self.rsvp_text(session, text))
            return
        if student_account is not None and mentor_active(session, user_id) and state.data.get("mode") in (
                *STUDENT_LOGIN_MODES, MENTOR_LOGIN_MODE):
            self.set_state(state)
        if not admin and state.data.get("mode") == MENTOR_LOGIN_MODE:
            if text in ("/start", "/cancel", "لغو", "منوی اصلی"):
                self.set_state(state)
                self.say(session, chat_id, STUDENT_ID_PROMPT, {"remove_keyboard": True})
            elif text == STUDENT_LOGIN_BUTTON and state.data.get("student_option") and state.data["chat_id"] == chat_id:
                student = session.scalar(select(Student).where(
                    Student.national_id == state.data["national_id"], Student.active.is_(True),
                ))
                self.student_login_start(session, chat_id, user_id, state, student)
            else:
                self.mentor_login(session, chat_id, user_id, state, text)
            return
        if not admin and state.data.get("mode") in STUDENT_LOGIN_MODES:
            if text in ("/start", "/cancel", "لغو", "منوی اصلی"):
                self.set_state(state)
                self.say(session, chat_id, STUDENT_ID_PROMPT, {"remove_keyboard": True})
            else:
                self.student_login_phone(session, chat_id, user_id, state, text)
            return
        if text in ("/family", "/family_off"):
            self.education_guardian_command(session, chat_id, user_id, text == "/family")
            return
        if admin and text in (PLAN_BUTTON, "/gantt"):
            if self.allow(session, chat_id, ["plan"]):
                self.plan_classes(session, chat_id, state, 0)
            return
        if text in (SURVEY_BUTTON, "/polls") or (admin and text == SURVEY_ADMIN_BUTTON):
            self.set_state(state)
            payload = "sa:list:0" if admin else "sv:list:0"
            self.survey_callback(session, chat_id, user_id, state, admin, payload)
            return
        if text in (CONSULTATION_BUTTON, "/consultation", "/family_consultations"):
            if admin and text != "/family_consultations":
                self.consultation_staff(session, chat_id, user_id, state, "cs:classes:0")
            else:
                self.consultation_family(session, chat_id, user_id, state, "cf:list:0")
            return
        if text in (PARENT_BUTTON, "/family_meetings", MY_MEETINGS_BUTTON, STUDENT_MEETING_BUTTON):
            if admin:
                if self.allow(session, chat_id, ["meetings"]):
                    self.set_state(state)
                    self.meeting_list(session, chat_id)
                return
            if not self.allow(session, chat_id, ["meetings", "my_meetings"]):
                return
            guardian = session.get(GuardianAccount, user_id)
            if text in (PARENT_BUTTON, "/family_meetings") and guardian is not None and guardian.chat_id is None:
                self.education_guardian_command(session, chat_id, user_id, True)
            self.set_state(state)
            self.registered_participant(session, chat_id, user_id, "my:page:0")
            return
        if text in (MENTOR_MEETING_BUTTON, "/mentor_meetings"):
            if restricted_mentor:
                self.say(session, chat_id, "دسترسی به جلسات مربیان مجاز نیست.")
                return
            if admin and text == MENTOR_MEETING_BUTTON:
                self.parent_meeting_admin(session, chat_id, user_id, state, "mm:list:0")
            else:
                self.parent_meeting_participant(session, chat_id, user_id, "mf:list:0")
            return
        if admin and text == ADMIN_SETTINGS_BUTTON:
            self.set_state(state)
            self.admin_settings_menu(session, chat_id, user_id)
            return
        mentor = not admin and mentor_active(session, user_id)
        if text in (MENTOR_PANEL, ATTENDANCE_STAFF_BUTTON, "/attendance"):
            if admin or mentor or delegated_classes(session, user_id):
                self.education_classes(session, chat_id, user_id, state, admin)
            else:
                self.say(session, chat_id, "دسترسی به پنل آموزشی مجاز نیست.")
            return
        if text == MENTOR_ADMIN and admin:
            self.education_callback(session, chat_id, user_id, state, admin, "ed:manage:0")
            return
        if text == HOMEWORK_BUTTON:
            self.student_homework_callback(session, chat_id, user_id, state, "hw:list:0")
            return
        if mentor and text in ("/start", "/cancel", "لغو", "منوی اصلی"):
            if text == "/start":
                record_mentor_entry(session, user_id)
            self.set_state(state)
            if text == "/start" and student_account is not None:
                self.home(session, chat_id, False, user_id)
                self.education_classes(session, chat_id, user_id, state, False)
                return
            if restricted_mentor:
                self.home(session, chat_id, False, user_id)
                return
            markup = (self.menu(session, user_id=user_id) if bound_student(session, user_id, chat_id) is not None
                      else self.mentor_menu(session, user_id))
            self.say(session, chat_id, "برای مشاهده کلاس‌ها، پنل خودتان را باز کنید.", markup)
            return
        feature = "discounts" if text == records_button(session) else TEXT_FEATURES.get(text)
        if feature and not self.allow(session, chat_id, [feature]):
            return
        if text in ("/start", "/cancel", "لغو", "منوی اصلی"):
            self.set_state(state)
            if admin:
                self.home(session, chat_id, True, user_id)
            else:
                student = session.scalar(
                    select(Student).where(Student.bale_user_id == user_id, Student.active.is_(True)))
                if student:
                    self.home(session, chat_id, False, user_id)
                elif (guardian := session.get(GuardianAccount, user_id)) is not None and guardian.chat_id == chat_id:
                    self.education_guardian_command(session, chat_id, user_id, True)
                else:
                    self.say(session, chat_id, STUDENT_ID_PROMPT, {"remove_keyboard": True})
            return
        if text == '💳 پرداخت‌های من':
            text = PAYMENTS
        if admin and text == PAYMENTS and not bound_student(session, user_id, chat_id):
            self.set_state(state)
            if self.allow(session, chat_id, ['finance']):
                self.operations_callback(session, chat_id, user_id, state, admin, 'ops:list:0')
            return
        if text == PAYMENTS or (admin and text in (FINANCE, ROLLS)):
            self.set_state(state)
            self.operations_menu(session, chat_id, user_id, state, text)
            return
        if admin and state.data.get("mode", "").startswith("ops_"):
            self.operations_message(session, chat_id, user_id, state, text, message)
            return
        if state.data.get("mode", "").startswith("education_"):
            self.education_message(session, chat_id, user_id, state, admin, text)
            return
        if admin and state.data.get("mode", "").startswith("plan_"):
            if self.allow(session, chat_id, ["plan"]):
                self.plan_message(session, chat_id, user_id, state, message, text)
            else:
                self.set_state(state)
            return
        if state.data.get("mode") == "survey_response":
            self.survey_text_response(session, chat_id, user_id, state, text)
            return
        if admin and state.data.get("mode", "").startswith("survey_"):
            if self.allow(session, chat_id, ["surveys"]):
                self.survey_message(session, chat_id, state, text)
            else:
                self.set_state(state)
            return
        if state.data.get("mode", "").startswith("consultation_"):
            self.consultation_message(session, chat_id, user_id, state, text)
            return
        if not admin and not restricted_mentor and (state.data.get("mode") in ("coins_adjust", "coins_revoke_confirm") or
                          (state.data.get("mode") == "coins_confirm" and state.data.get("negative"))):
            self.coins_admin_message(session, chat_id, user_id, state, text)
            return
        if admin and state.data.get("mode") == "mentor_upload":
            self.mentor_upload(session, chat_id, state, message)
            return
        if state.data.get("mode", "").startswith("student_homework_"):
            self.student_homework_message(session, chat_id, user_id, state, text)
            return
        if mentor and bound_student(session, user_id, chat_id) is None:
            self.say(session, chat_id, "برای مشاهده کلاس‌ها «پنل آموزشی» را بزنید.")
            return
        if admin:
            self.admin_message(session, chat_id, user_id, state, message, text)
        else:
            self.student_message(session, chat_id, user_id, state, text)

    def student_callback(self, session, chat_id, user_id, state, data):
        parts = data.split(":")
        action = parts[0]
        if action == "cancel":
            self.set_state(state)
            if bound_student(session, user_id, chat_id) is not None:
                self.home(session, chat_id, False, user_id)
            else:
                self.say(session, chat_id, STUDENT_ID_PROMPT, {"remove_keyboard": True})
            return
        if action == "absence_cls" and len(parts) == 2 and parts[1].isdigit():
            classroom_id = int(parts[1])
            classroom = session.get(Classroom, classroom_id)
            student_id = session.scalar(select(Student.id).where(
                Student.bale_user_id == user_id, Student.chat_id == chat_id, Student.active.is_(True),
            ))
            if not self.allow(session, chat_id, ["absence"]):
                return
            if not classroom or student_id is None or not session.get(Enrollment, (classroom_id, student_id)):
                self.say(session, chat_id, "کلاس یافت نشد.")
                return
            self.set_state(state, mode="absence_date", classroom_id=classroom.id, classroom_title=classroom.title)
            self.absence_days(session, chat_id, state)
            return
        if action == "absence_day" and len(parts) == 2 and parts[1] in ("2", "3"):
            pending = state.data
            student = bound_student(session, user_id, chat_id)
            if pending.get("mode") != "absence_date" or not student or not self.allow(session, chat_id, ["absence"]):
                return
            if not session.get(Enrollment, (pending["classroom_id"], student.id)):
                return
            dates = pending.get("days", {})
            chosen = dates.get(parts[1])
            if not chosen or date.fromisoformat(chosen) < excel.today()[0]:
                self.absence_days(session, chat_id, state)
                return
            day = date.fromisoformat(chosen)
            self.set_state(state, mode="absence_reason", classroom_id=pending["classroom_id"],
                           classroom_title=pending["classroom_title"], absence_date=chosen,
                           jalali_date=jdatetime.date.fromgregorian(date=day).strftime("%Y/%m/%d"))
            self.say(session, chat_id, "نوشتن علت عدم حضور الزامی است. لطفاً دلیل را بنویسید:")
            return
        if action == "confirm":
            if len(parts) != 2 or parts[1] != state.data.get("nonce"):
                self.say(session, chat_id, "این درخواست منقضی شده یا قبلاً ثبت شده است.")
                return
            if state.data.get("mode") == "confirm_absence":
                if not self.allow(session, chat_id, ["absence"]):
                    return
                from datetime import date as dt_date
                absence_d = dt_date.fromisoformat(state.data["absence_date"])
                reason = state.data.get("reason")
                if absence_d < excel.today()[0]:
                    self.set_state(state)
                    self.say(session, chat_id, "تاریخ انتخاب‌شده گذشته است؛ دوباره درخواست را شروع کنید.")
                    return
                if not absence_reason_valid(reason):
                    self.set_state(state, **{**state.data, "mode": "absence_reason", "nonce": None})
                    self.say(session, chat_id, "نوشتن علت عدم حضور الزامی است. لطفاً دلیل را بنویسید:")
                    return
                student = session.scalar(select(Student).where(
                    Student.bale_user_id == user_id, Student.chat_id == chat_id, Student.active.is_(True),
                ))
                if not student or not session.get(Enrollment, (state.data["classroom_id"], student.id)):
                    self.say(session, chat_id, "اطلاعات دانش‌آموز یافت نشد.")
                    self.set_state(state)
                    return
                register_absence(
                    session=session,
                    student_id=student.id,
                    classroom_id=state.data["classroom_id"],
                    absence_date=absence_d,
                    reason=reason,
                )
                self.audit(session, user_id, "register_absence", classroom_id=state.data["classroom_id"], date=str(absence_d))
                self.set_state(state)
                self.say(
                    session, chat_id,
                    "✅ درخواست عدم حضور شما با موفقیت ثبت شد و به اطلاع مدیریت خواهد رسید.",
                    self.menu(session, False, user_id)
                )

    def absence_days(self, session, chat_id, state):
        today, _ = excel.today()
        days = {str(weekday): today + timedelta(days=(weekday - today.weekday()) % 7) for weekday in (2, 3)}
        self.set_state(state, **{**state.data, "days": {key: value.isoformat() for key, value in days.items()}})
        rows = [[(f"{label} | {jdatetime.date.fromgregorian(date=days[key]):%Y/%m/%d}", f"absence_day:{key}")
                 for key, label in (("2", "چهارشنبه"), ("3", "پنجشنبه"))]]
        self.say(session, chat_id, f"تاریخ عدم حضور در «{state.data['classroom_title']}» را انتخاب کنید.",
                 inline(rows + [[("لغو", "cancel")]]))

    def student_phone_prompt(self, session, chat_id, mode, error=None):
        if mode == STUDENT_MENTOR_VERIFY:
            label = "شماره تماس ثبت‌شده برای حساب مربی"
        else:
            label = (f"شماره تماس فعال {STUDENT_LOGIN_PHONES[mode]}" if mode in STUDENT_LOGIN_PHONES
                     else STUDENT_LOGIN_FIELDS[mode][0])
        prompt = f"لطفاً {label} را ارسال کنید."
        self.say(session, chat_id, f"{error}\n{prompt}" if error else prompt, {"remove_keyboard": True})

    def student_login_phone(self, session, chat_id, user_id, state, text):
        pending = state.data
        mode = pending["mode"]
        if pending["chat_id"] != chat_id:
            return
        if mode in STUDENT_LOGIN_PHONES:
            try:
                phone = excel.phone_number(excel.normalize(text))
            except ValueError as error:
                self.student_phone_prompt(session, chat_id, mode, str(error))
                return
            field, next_mode = (("father_phone", "student_login_mother") if mode == "student_login_father"
                                else ("mother_phone", "student_login_grade"))
            self.set_state(state, **{**pending, "mode": next_mode, field: phone})
            self.student_phone_prompt(session, chat_id, next_mode)
            return
        if mode != STUDENT_MENTOR_VERIFY:
            label, limit = STUDENT_LOGIN_FIELDS[mode]
            if not 1 <= len(text) <= limit or text.startswith("/") or text == "-" or len(text.splitlines()) != 1 or excel.INVALID_XLSX_TEXT.search(text):
                self.student_phone_prompt(session, chat_id, mode, f"{label} را در یک خط، حداکثر {limit} نویسه بنویسید.")
                return
        if mode == "student_login_grade":
            self.set_state(state, **{**pending, "mode": "student_login_school", "grade": text})
            self.student_phone_prompt(session, chat_id, "student_login_school")
            return

        student = session.scalar(select(Student).where(
            Student.id == pending["student_id"], Student.active.is_(True),
        ).with_for_update())
        existing = session.scalar(select(Student.id).where(
            (Student.bale_user_id == user_id) | (Student.chat_id == chat_id),
        ).limit(1))
        if student is None:
            self.set_state(state)
            self.say(session, chat_id, "اطلاعات دانش‌آموز یافت نشد؛ دوباره ورود را شروع کنید.")
            return
        if student.bale_user_id is not None or student.chat_id is not None or existing is not None:
            self.set_state(state)
            self.say(session, chat_id, "این کد ملی یا حساب قبلاً متصل شده است؛ لطفاً با مدیریت تماس بگیرید.")
            return
        registration = session.get(MentorRegistration, student.national_id, with_for_update=True)
        if registration is not None and registration.user_id is None:
            if mode != STUDENT_MENTOR_VERIFY:
                self.set_state(state, **{**pending, "mode": STUDENT_MENTOR_VERIFY, "school": text})
                self.student_phone_prompt(session, chat_id, STUDENT_MENTOR_VERIFY)
                return
            if self.allow_login_attempt(session, chat_id, user_id) is None:
                return
            if excel.normalize(text) != registration.phone:
                self.student_phone_prompt(session, chat_id, STUDENT_MENTOR_VERIFY, "شماره تماس مطابقت ندارد.")
                return
        self.set_state(state)
        student.father_phone = pending["father_phone"]
        student.mother_phone = pending["mother_phone"]
        student.grade, student.school = pending["grade"], pending.get("school", text)
        student.bale_user_id = user_id
        student.chat_id = chat_id
        self.link_student_mentor(session, student)
        throttle = session.get(LoginThrottle, user_id)
        if throttle is not None:
            session.delete(throttle)
        self.audit(session, user_id, "student_login", student_id=student.id)
        self.say(session, chat_id, f"{student.full_name} عزیز، خوش آمدید.", self.menu(session, user_id=user_id))
        if mentor_active(session, user_id):
            self.education_classes(session, chat_id, user_id, state, False)

    def allow_login_attempt(self, session, chat_id, user_id):
        now = utcnow()
        throttle = session.get(LoginThrottle, user_id)
        if throttle is None:
            throttle = LoginThrottle(user_id=user_id, attempts=0, window_start=now)
            session.add(throttle)
        if now - throttle.window_start.replace(tzinfo=now.tzinfo) > timedelta(minutes=15):
            throttle.attempts, throttle.window_start = 0, now
        if throttle.attempts >= 10:
            self.say(session, chat_id, "تعداد تلاش‌های ورود بیش از حد مجاز است؛ ۱۵ دقیقه بعد دوباره تلاش کنید.")
            return None
        throttle.attempts += 1
        return throttle

    def student_login_start(self, session, chat_id, user_id, state, student):
        self.set_state(state)
        if student is None:
            self.say(session, chat_id, "کد ملی وارد شده در سامانه موجود نیست؛ لطفاً با مدیریت تماس بگیرید.",
                     {"remove_keyboard": True})
            return
        existing = session.scalar(select(Student.id).where(
            (Student.bale_user_id == user_id) | (Student.chat_id == chat_id),
        ).limit(1))
        if student.bale_user_id is not None or student.chat_id is not None or existing is not None:
            self.say(session, chat_id, "این کد ملی یا حساب قبلاً متصل شده است؛ لطفاً با مدیریت تماس بگیرید.",
                     {"remove_keyboard": True})
            return
        self.set_state(state, mode="student_login_father", student_id=student.id, chat_id=chat_id)
        self.student_phone_prompt(session, chat_id, "student_login_father")

    def student_message(self, session, chat_id, user_id, state, text):
        student = session.scalar(select(Student).where(Student.bale_user_id == user_id, Student.active.is_(True)))
        if student is None:
            if self.allow_login_attempt(session, chat_id, user_id) is None:
                return
            try:
                code = excel.national_id(text)
            except ValueError:
                self.say(session, chat_id, "کد ملی باید دقیقاً ۱۰ رقم باشد.")
                return
            student = session.scalar(select(Student).where(Student.national_id == code, Student.active.is_(True)))
            registration = session.get(MentorRegistration, code)
            if registration is not None and registration.user_id is None:
                student_option = student is not None and student.bale_user_id is None and student.chat_id is None
                self.set_state(state, mode=MENTOR_LOGIN_MODE, national_id=code, chat_id=chat_id,
                               student_option=student_option)
                self.mentor_phone_prompt(session, chat_id, state)
            elif registration is not None and student is None:
                self.say(session, chat_id, "این کد ملی یا حساب قبلاً متصل شده است؛ لطفاً با مدیریت تماس بگیرید.")
            else:
                self.student_login_start(session, chat_id, user_id, state, student)
            return

        if text == COINS_STUDENT_BUTTON:
            if student.chat_id == chat_id:
                self.set_state(state)
                self.coins_balance(session, chat_id, student.id)
            return
        mode = state.data.get("mode")
        if mode == "absence_date":
            if self.allow(session, chat_id, ["absence"]):
                self.absence_days(session, chat_id, state)
            return

        elif mode == "absence_reason":
            if not self.allow(session, chat_id, ["absence"]):
                return
            reason = text.strip()
            if not absence_reason_valid(reason) or text in TEXT_FEATURES:
                self.say(session, chat_id, "نوشتن علت عدم حضور الزامی است. دلیل را در حداکثر ۱۰۰۰ نویسه بنویسید.")
                return
            nonce = secrets.token_hex(8)
            self.set_state(
                state,
                mode="confirm_absence",
                nonce=nonce,
                classroom_id=state.data["classroom_id"],
                classroom_title=state.data["classroom_title"],
                absence_date=state.data["absence_date"],
                jalali_date=state.data["jalali_date"],
                reason=reason,
            )
            preview = (
                f"📋 پیش‌نمایش اطلاع‌رسانی عدم حضور:\n\n"
                f"🏫 کلاس: {state.data['classroom_title']}\n"
                f"📅 تاریخ: {state.data['jalali_date']}\n"
                f"📝 دلیل: {reason}\n\n"
                f"آیا این درخواست ثبت و ارسال شود؟"
            )
            self.say(session, chat_id, preview, inline([[("تأیید و ارسال", f"confirm:{nonce}"), ("لغو", "cancel")]]))
            return

        if text == MY_CLASSES_BUTTON:
            classes = session.execute(
                select(Classroom)
                    .join(Enrollment, Enrollment.classroom_id == Classroom.id)
                    .where(Enrollment.student_id == student.id)
                    .order_by(Classroom.title)
            ).scalars().all()
            if not classes:
                self.say(session, chat_id, "شما در حال حاضر در هیچ کلاسی ثبت‌نام نیستید.")
                return
            items = []
            for cls in classes:
                items.append(
                    f"🏫 عنوان کلاس: {cls.title}\n"
                    f"👨‍🏫 استاد: {cls.instructor or 'ثبت نشده'}\n"
                    f"⏰ زمان برگزاری: {cls.schedule or 'ثبت نشده'}\n"
                    f"📍 مکان/آدرس: {cls.location or 'ثبت نشده'}"
                )
            self.say(session, chat_id, "📋 لیست کلاس‌های شما:\n\n" + "\n\n────────────\n\n".join(items))
        elif text == "📝 ثبت عدم حضور":
            classes = session.execute(
                select(Classroom)
                    .join(Enrollment, Enrollment.classroom_id == Classroom.id)
                    .where(Enrollment.student_id == student.id)
                    .order_by(Classroom.title)
            ).scalars().all()
            if not classes:
                self.say(session, chat_id, "شما در هیچ کلاسی عضو نیستید.")
                return
            rows = [[(cls.title, f"absence_cls:{cls.id}")] for cls in classes]
            rows.append([("لغو", "cancel")])
            self.set_state(state)
            self.say(session, chat_id, "کلاسی را که قصد ثبت عدم حضور در آن دارید انتخاب کنید:", inline(rows))
        elif text == ATTENDANCE_BUTTON:
            records = session.execute(select(Attendance, Classroom.title).join(
                Classroom, Classroom.id == Attendance.classroom_id,
            ).where(Attendance.student_id == student.id).order_by(
                Attendance.session_date.desc(), Attendance.id.desc(),
            ).limit(30)).all()
            output = "\n\n".join(f"کلاس: {title}\n{item.jalali_date}: {attendance_label(item)}" for item, title in records)
            self.say(session, chat_id, output or "هنوز حضور و غیابی برای شما ثبت نشده است.")
        elif text in ("🎁 تخفیف‌های من", records_button(session)):
            if student.chat_id != chat_id:
                self.say(session, chat_id, "برای دریافت کد از حساب متصل به پرونده استفاده کنید.")
                return
            discounts = session.execute(select(Discount, Classroom.title).join(
                Classroom, Classroom.id == Discount.classroom_id,
            ).join(Enrollment, (Enrollment.classroom_id == Discount.classroom_id) &
                   (Enrollment.student_id == Discount.student_id)).where(
                Discount.student_id == student.id,
            ).order_by(Discount.id)).all()
            general_discounts = session.scalars(select(GlobalDiscount).where(
                GlobalDiscount.student_id == student.id,
            ).order_by(GlobalDiscount.id))
            title = records_title(session)
            is_discounts = title == "تخفیف‌ها"
            value_label = "کد تخفیف" if is_discounts else "عنوان/کد"
            class_scope = "تخفیف کلاس" if is_discounts else "کلاس"
            general_scope = "🌐 تخفیف سراسری (مستقل از کلاس)" if is_discounts else "🌐 سراسری (مستقل از کلاس)"
            entries = [(item, f"🏫 {class_scope}: {class_title}") for item, class_title in discounts]
            entries.extend((item, general_scope) for item in general_discounts)
            heading = "🎁 تخفیف‌های شما" if is_discounts else f"🎁 {title}"
            empty = "هنوز تخفیفی برای شما ثبت نشده است." if is_discounts else f"در بخش «{title}» رکوردی برای شما ثبت نشده است."
            if not entries:
                self.say(session, chat_id, f"{heading}\n\n{empty}")
                return
            chunks = []
            output, record_ids = heading, []
            for item, scope in entries:
                block = f"\n\n{scope}\n🏷 {value_label}: {item.code}"
                if item.description:
                    block += f"\n📝 توضیح: {item.description}"
                if record_ids and len(output) + len(block) > 3500:
                    chunks.append((output, record_ids))
                    output, record_ids = heading, []
                output += block
                record_ids.append(("class" if isinstance(item, Discount) else "global", item.id))
            chunks.append((output, record_ids))
            nonce = secrets.token_hex(12)
            for index, (output, record_ids) in enumerate(chunks):
                payload = {"chat_id": chat_id, "text": output, "_discount_records": record_ids}
                if index == len(chunks) - 1:
                    payload["reply_markup"] = self.menu(session, user_id=user_id)
                session.add(Outbox(method="sendMessage", payload=payload,
                                   dedupe_key=f"discount_delivery:{student.id}:{user_id}:{nonce}:{index}"))
        elif text in (CONTACT_BUTTON, "☎️ راه‌های ارتباطی"):
            self.contacts(session, chat_id)
        else:
            self.home(session, chat_id, False)

    def contacts(self, session, chat_id):
        setting = session.get(Setting, "contacts")
        self.say(session, chat_id, setting.value if setting else self.config.contact_text)

    def classes(self, session, chat_id, page=0):
        classes = list(session.scalars(select(Classroom).order_by(Classroom.id).offset(page * 15).limit(16)))
        rows = [[(item.title, f"class:{item.id}")] for item in classes[:15]]
        navigation = []
        if page:
            navigation.append(("قبلی", f"page:{page - 1}"))
        if len(classes) > 15:
            navigation.append(("بعدی", f"page:{page + 1}"))
        if navigation:
            rows.append(navigation)
        self.say(session, chat_id, "کلاس را انتخاب کنید." if rows else "هنوز کلاسی ایجاد نشده است.", inline(rows))

    def class_menu(self, session, chat_id, classroom):
        count = session.scalar(
            select(func.count()).select_from(Enrollment).where(Enrollment.classroom_id == classroom.id))
        identifier = classroom.id
        title = records_title(session)
        rows = [
            [("💰 تعریف هزینه برای دانش‌آموزان", f"ops:room:{identifier}")] if enabled(session, 'finance') else [],
            [("📊 گزارش مالی کلاس", f"ops:roomreport:{identifier}")] if enabled(session, 'finance') else [],
            [("ویرایش نام کلاس", f"rename:{identifier}")],
            [("👨‍🏫 ویرایش استاد", f"edit_instructor:{identifier}"), ("⏰ ویرایش زمان", f"edit_schedule:{identifier}")],
            [("📍 ویرایش مکان/آدرس", f"edit_location:{identifier}")],
            [("نفرات جدید", f"template:students:{identifier}"), ("لیست فعلی", f"export:students:{identifier}")],
            [("بارگذاری دانش‌آموز", f"upload:students:{identifier}")],
            [("➕ افزودن دستی دانش‌آموز", f"ed:addstudent:{identifier}")] if enabled(session, "students") else [],
            [("اکسل حضور و غیاب امروز", f"export:attendance:{identifier}")],
            [("بارگذاری حضور و غیاب", f"upload:attendance:{identifier}")],
            [("حضور و غیاب امروز", f"ed:roll:{identifier}"), ("منوی حضور و غیاب", f"ed:attendance:{identifier}:0")]
            if enabled(session, "attendance") else [],
            [(f"🎁 مدیریت {title}", f"discount_class:{identifier}")],
            [(f"ثبت رکورد در {title}", f"record:{identifier}")],
            [("🥇 مدیریت سکه", f"coins:class:{identifier}"),
             ("📥 اکسل سکه‌ها", f"coins:report:{identifier}")],
            [("🎓 پنل آموزشی کلاس", f"ed:class:{identifier}")],
            [("ارسال پیام به کلاس", f"broadcast:{identifier}")],
            [("قطع دسترسی دانش‌آموز (حفظ سوابق)", f"remove:{identifier}")],
            [("حذف دانش‌آموز با اکسل", f"remove_excel:{identifier}")],
        ]
        rows = [[(btn_title, data) for btn_title, data in row
                 if all(enabled(session, feature) for feature in callback_features(data))] for row in rows]

        info_text = (
            f"🏫 کلاس: {classroom.title}\n"
            f"👨‍🏫 استاد: {classroom.instructor or 'ثبت نشده'}\n"
            f"⏰ زمان: {classroom.schedule or 'ثبت نشده'}\n"
            f"📍 مکان: {classroom.location or 'ثبت نشده'}\n"
            f"👥 تعداد اعضا: {count}"
        )
        self.say(session, chat_id, info_text, inline([row for row in rows if row]))

    def admin_message(self, session, chat_id, user_id, state, message, text):
        if text == REMINDER_BUTTON:
            self.reminder_callback(session, chat_id, user_id, state, "sr:menu")
            return
        if state.data.get("mode", "").startswith("reminder_"):
            self.reminder_message(session, chat_id, state, message, text)
            return
        if text == COINS_ADMIN_BUTTON:
            self.coins_menu(session, chat_id, state)
            return
        if text == "📅 جلسات":
            self.set_state(state)
            self.meeting_list(session, chat_id)
            return
        if state.data.get("mode", "").startswith("parent_"):
            self.parent_meeting_message(session, chat_id, state, message, text)
            return
        if state.data.get("mode", "").startswith("meeting_"):
            self.meeting_admin_message(session, chat_id, state, message, text)
            return
        if text == "👥 مدیریت ادمین‌ها":
            if user_id != self.config.admin_id:
                self.say(session, chat_id, "فقط مدیر اصلی اجازه مدیریت ادمین‌ها را دارد.")
                return
            self.set_state(state)
            self.admins_menu(session, chat_id)
            return
        if text == "📋 گزارش درخواست‌های عدم حضور":
            self.set_state(state)
            requests = get_pending_absences(session)
            if not requests:
                self.say(session, chat_id, "در حال حاضر هیچ درخواست عدم حضور بررسی‌نشده‌ای وجود ندارد.")
                return
            content = excel.export_absences_excel(requests)
            current_date, jalali = excel.today()
            self.queue(session, "sendDocument", {
                "chat_id": chat_id,
                "caption": f"📋 گزارش درخواست‌های عدم حضور دانش‌آموزان\n📅 تاریخ گزارش: {jalali}\nتعداد رکوردهای ثبت‌شده: {len(requests)}",
                "_file": {
                    "name": f"absence_requests_{current_date.isoformat()}.xlsx",
                    "content": base64.b64encode(content).decode("ascii"),
                },
            })
            return
        if text == DISCOUNTS_ADMIN_BUTTON:
            self.set_state(state)
            rows = [[("تخفیف بر اساس کلاس", "discount_classes:0")]]
            if enabled(session, "excel"):
                rows += [[("📊 گزارش اکسل وضعیت ارسال کدها", "discount_report:all")],
                         [("دریافت اکسل همهٔ دانش‌آموزان فعال", "export:discounts:all")],
                         [("بارگذاری اکسل سراسری", "upload:discounts:all")]]
            self.say(session, chat_id,
                     "تخفیف کلاسی فقط در همان کلاس نمایش داده می‌شود. تخفیف سراسری برای هر دانش‌آموز، مستقل از کلاس است.",
                     inline(rows))
            return
        if text == "🎁 نام بخش تخفیف/رکوردها":
            self.set_state(state, mode="records_title")
            self.say(session, chat_id,
                     f"نام فعلی: {records_title(session)}\nنام جدید بخش را در یک خط (حداکثر ۶۰ کاراکتر) بفرستید. رکوردهای قبلی حفظ می‌شوند.")
            return
        if text == "⚙️ امکانات بات":
            self.set_state(state)
            self.feature_menu(session, chat_id)
            return
        if text == "🏫 کلاس‌ها":
            self.set_state(state)
            self.classes(session, chat_id)
            return
        if text == "➕ ایجاد کلاس":
            self.set_state(state, mode="create")
            self.say(session, chat_id, "نام کلاس جدید را بفرستید.")
            return
        if text == "⚙️ تنظیم راه‌های ارتباطی":
            self.set_state(state, mode="contacts")
            self.say(session, chat_id, "متن جدید راه‌های ارتباطی شامل شماره‌ها، آیدی‌ها و لینک‌ها را بفرستید.")
            return
        if text == "☎️ راه‌های ارتباطی":
            self.contacts(session, chat_id)
            return
        if text == "📢 پیام همگانی":
            self.set_state(state, mode="broadcast", classroom_id=None, purpose="broadcast",
                           selected=[], key=secrets.token_hex(6))
            self.choose_classes(session, chat_id, state)
            return
        if text == "👤 مدیریت دانش‌آموز":
            self.set_state(state, mode="student_lookup")
            self.say(session, chat_id, "کد ملی دانش‌آموز را بفرستید یا پرونده‌های قدیمی را باز کنید.",
                     inline([[ARCHIVED_STUDENTS_BUTTON]]))
            return
        if text == "📊 وضعیت ارسال‌ها":
            counts = session.execute(select(Outbox.status, func.count()).group_by(Outbox.status)).all()
            labels = {"pending": "در صف", "sent": "ارسال‌شده", "failed": "ناموفق"}
            self.say(session, chat_id, "وضعیت همه پیام‌ها:\n" + "\n".join(
                f"{labels.get(status, status)}: {count}" for status, count in counts),
                     inline([[("تلاش مجدد ناموفق‌ها", "retry_failed")]]))
            return
        mode = state.data.get("mode")
        if not self.allow(session, chat_id, state_features(state.data)):
            self.set_state(state)
            return
        if mode and mode.startswith("coins_"):
            self.coins_admin_message(session, chat_id, user_id, state, text, message)
            return
        if mode in ("student_edit_input", "student_edit_upload"):
            self.student_profile_input(session, chat_id, state, message, text)
        elif mode == "admin_add":
            if user_id != self.config.admin_id:
                self.set_state(state)
                self.say(session, chat_id, "فقط مدیر اصلی اجازه مدیریت ادمین‌ها را دارد.")
                return
            identifier = excel.normalize(text)
            if (not identifier.isascii() or not identifier.isdigit()
                    or not 0 < int(identifier) <= 9223372036854775807):
                self.say(session, chat_id, "شناسه عددی مثبت حساب بله را بفرستید، نه شماره تلفن یا نام کاربری.")
                return
            identifier = int(identifier)
            if is_admin(session, identifier, self.config.admin_id):
                self.say(session, chat_id, "این حساب از قبل ادمین است.")
                return
            nonce = secrets.token_hex(8)
            self.set_state(state, mode="confirm_admin", operation="add", admin_id=identifier, nonce=nonce)
            self.say(session, chat_id, f"حساب {identifier} به‌عنوان ادمین با دسترسی مدیریت بات اضافه شود؟",
                     inline([[("تأیید افزودن", f"confirm:{nonce}"), ("لغو", "cancel")]]))
        elif mode == "records_title":
            if not text or len(text) > 60 or any(ord(character) < 32 for character in text):
                self.say(session, chat_id, "نام بخش باید یک خط و بین ۱ تا ۶۰ کاراکتر باشد.")
                return
            save_setting(session, "discounts_title", text)
            self.audit(session, user_id, "rename_records_section", title=text)
            self.set_state(state)
            self.say(session, chat_id, "نام بخش به‌روز شد؛ رکوردهای قبلی حفظ شدند.", self.menu(session, True, user_id))
        elif mode == "record_student":
            try:
                code = excel.national_id(text)
            except ValueError as error:
                self.say(session, chat_id, str(error))
                return
            student = session.scalar(select(Student).join(Enrollment).where(
                Enrollment.classroom_id == state.data["classroom_id"], Student.national_id == code,
                Student.active.is_(True),
            ))
            if student is None:
                self.say(session, chat_id, "دانش‌آموز عضو فعال این کلاس نیست.")
                return
            self.discount_code_prompt(session, chat_id, state, state.data["classroom_id"], student)
        elif mode == "record_code":
            try:
                excel.validate_discount_code(text)
            except excel.ExcelError as error:
                self.say(session, chat_id, str(error))
                return
            self.set_state(state, **{**state.data, "mode": "record_description", "code": text})
            self.say(session, chat_id,
                     "مقدار، متن یا توضیحات رکورد را بفرستید (حداکثر ۲۰۰۰ کاراکتر). برای مقدار خالی «-» بفرستید.")
        elif mode == "record_description":
            if not text or len(text) > 2000:
                self.say(session, chat_id,
                         "مقدار/توضیحات باید بین ۱ تا ۲۰۰۰ کاراکتر باشد؛ برای خالی ماندن «-» بفرستید.")
                return
            description = "" if text == "-" else text
            try:
                excel.validate_discount_description(description)
            except excel.ExcelError as error:
                self.say(session, chat_id, str(error))
                return
            pending = {"kind": "discounts", "classroom_id": state.data["classroom_id"], "rows": [{
                "national_id": state.data["national_id"], "name": state.data["name"],
                "code": state.data["code"], "description": description,
            }]}
            nonce = secrets.token_hex(8)
            self.set_state(state, mode="confirm_import", pending=pending, nonce=nonce, source="discounts")
            row = pending["rows"][0]
            self.say(session, chat_id,
                     f"بخش: {records_title(session)}\nدانش‌آموز: {row['name']}\nعنوان/کد: {row['code']}\n{description}\nثبت شود؟ عنوان/کد تکراری برای همین دانش‌آموز در همین کلاس به‌روزرسانی می‌شود؛ عنوان جدید رکورد جدا می‌سازد.",
                     inline([[("تأیید ثبت", f"confirm:{nonce}"), ("لغو", "cancel")]]))
        elif mode in ("create", "rename"):
            if not text or len(text) > 200:
                self.say(session, chat_id, "نام کلاس باید بین ۱ تا ۲۰۰ کاراکتر باشد.")
                return
            if session.scalar(select(Classroom).where(Classroom.title == text)):
                self.say(session, chat_id, "کلاسی با این نام وجود دارد.")
                return
            if mode == "create":
                classroom = Classroom(title=text)
                session.add(classroom)
                session.flush()
            else:
                classroom = session.get(Classroom, state.data["classroom_id"])
                classroom.title = text
            self.audit(session, user_id, mode + "_class", classroom_id=classroom.id)
            self.set_state(state)
            self.class_menu(session, chat_id, classroom)
        elif mode in ("edit_instructor", "edit_schedule", "edit_location"):
            classroom = session.get(Classroom, state.data["classroom_id"])
            if not classroom:
                self.say(session, chat_id, "کلاس یافت نشد.")
                self.set_state(state)
                return
            val = None if text == "-" else text[:200]
            if mode == "edit_instructor":
                classroom.instructor = val
                action_name = "ویرایش استاد کلاس"
            elif mode == "edit_schedule":
                classroom.schedule = val
                action_name = "ویرایش زمان کلاس"
            else:
                classroom.location = val
                action_name = "ویرایش مکان کلاس"
            self.audit(session, user_id, mode, classroom_id=classroom.id, value=val)
            self.set_state(state)
            self.say(session, chat_id, f"{action_name} با موفقیت انجام شد.")
            self.class_menu(session, chat_id, classroom)
        elif mode == "contacts":
            if not text or len(text) > 3500:
                self.say(session, chat_id, "متن باید بین ۱ تا ۳۵۰۰ کاراکتر باشد.")
                return
            setting = session.get(Setting, "contacts")
            if setting:
                setting.value = text
            else:
                session.add(Setting(key="contacts", value=text))
            self.audit(session, user_id, "update_contacts")
            self.set_state(state)
            self.say(session, chat_id, "راه‌های ارتباطی به‌روز شد.")
        elif mode == "upload_student_removal":
            self.preview_student_removal(session, chat_id, state, message.get("document"))
        elif mode == "upload":
            document = message.get("document")
            if not isinstance(document, dict) or not document:
                self.say(session, chat_id, "فایل xlsx تکمیل‌شده مربوط به همین عملیات را بفرستید.")
                return
            try:
                content = self.api.download(document)
                pending = excel.parse(content, state.data["kind"], state.data["classroom_id"],
                                      self.config.max_excel_rows)
                validate_import(session, pending)
            except BaleError as error:
                if error.code not in (400, 403, 404):
                    raise
                self.say(session, chat_id, "دانلود فایل از بله انجام نشد؛ فایل را مجدداً ارسال کنید.")
                return
            except ValueError as error:
                self.say(session, chat_id, f"فایل ثبت نشد: {error}")
                return
            nonce = secrets.token_hex(8)
            self.set_state(state, mode="confirm_import", nonce=nonce, pending=pending, source="excel")
            preview = f"تعداد ردیف معتبر: {len(pending['rows'])}\n"
            if pending["kind"] == "attendance":
                jalali = jdatetime.date.fromgregorian(date=date.fromisoformat(pending["session_date"])).strftime("%Y/%m/%d")
                present = sum(row["status"] == "حاضر" for row in pending["rows"])
                preview += f"تاریخ جلسه: {jalali}\nحاضر: {present} | غایب: {len(pending['rows']) - present}\n"
            elif pending["kind"] == "discounts":
                classroom_id = pending["classroom_id"]
                scope = ("سراسری (مستقل از کلاس)" if classroom_id is None
                         else f"کلاس {session.get(Classroom, classroom_id).title}")
                preview += f"محدوده: {scope}\n"
            preview += "ثبت نهایی انجام شود؟ رکوردهای موجود به‌روز می‌شوند و اعضای حذف‌شده از فایل، حذف نخواهند شد."
            self.say(session, chat_id, preview, inline([[("تأیید ثبت", f"confirm:{nonce}"), ("لغو", "cancel")]]))
        elif mode == "broadcast":
            if not any(key in message for key in
                       ("text", "photo", "document", "video", "audio", "voice", "animation", "sticker")):
                self.say(session, chat_id, "متن یا رسانه پشتیبانی‌شده ارسال کنید.")
                return
            classroom_id = state.data["classroom_id"]
            count = len(self.recipients(session, classroom_id))
            nonce = secrets.token_hex(8)
            self.set_state(state, mode="confirm_broadcast", nonce=nonce, classroom_id=classroom_id,
                           source_chat_id=chat_id, source_message_id=message["message_id"])
            scope = self.scope_label(session, classroom_id)
            self.say(session, chat_id, f"مخاطبان: {scope}\nپیام به {count} دانش‌آموز فعال و متصل ارسال شود؟",
                     inline([[("تأیید ارسال", f"confirm:{nonce}"), ("لغو", "cancel")]]))
        elif mode in ("student_lookup", "remove"):
            try:
                code = excel.national_id(text)
            except ValueError as error:
                self.say(session, chat_id, str(error))
                return
            student = session.scalar(select(Student).where(Student.national_id == code))
            if not student:
                self.say(session, chat_id, "با این کد ملی پرونده‌ای پیدا نشد. فهرست پرونده‌های قدیمی را هم بررسی کنید.",
                         inline([[ARCHIVED_STUDENTS_BUTTON]]))
                return
            if mode == "remove":
                enrollment = session.get(Enrollment, (state.data["classroom_id"], student.id))
                if not enrollment:
                    if previously_removed(session, student.id, state.data["classroom_id"]):
                        self.set_state(state)
                        self.student_profile(session, chat_id, student)
                    else:
                        self.say(session, chat_id, "دانش‌آموز عضو این کلاس نیست. برای بررسی پروندهٔ سراسری، مدیریت دانش‌آموز را باز کنید.",
                                 inline([[ARCHIVED_STUDENTS_BUTTON]]))
                    return
                nonce = secrets.token_hex(8)
                self.set_state(state, mode="confirm_remove", nonce=nonce, classroom_id=enrollment.classroom_id,
                               student_id=student.id)
                self.say(session, chat_id, f"دسترسی «{student.full_name}» به کل بات قطع شود؟ پرونده و سوابق همهٔ کلاس‌ها حفظ می‌شوند.",
                         inline([[("تأیید قطع دسترسی", f"confirm:{nonce}"), ("لغو", "cancel")]]))
            else:
                self.set_state(state)
                self.student_profile(session, chat_id, student)
        else:
            self.say(session, chat_id, "از منو گزینه‌ای انتخاب کنید یا «لغو» بفرستید.",
                     self.menu(session, True, user_id))

    def recipients(self, session, classroom_id):
        statement = select(Student.chat_id).where(Student.active.is_(True), Student.chat_id.is_not(None))
        if classroom_id is not None:
            ids = classroom_id if isinstance(classroom_id, list) else [classroom_id]
            statement = statement.join(Enrollment).where(Enrollment.classroom_id.in_(ids))
        return list(session.scalars(statement.distinct()))

    def callback(self, session, chat_id, user_id, state, data):
        parts = data.split(":")
        action = parts[0]
        if action == "settings" and len(parts) == 2:
            key = parts[1]
            if key == "menu":
                self.set_state(state)
                self.admin_settings_menu(session, chat_id, user_id)
            elif key == "mentors":
                self.education_callback(session, chat_id, user_id, state, True, "ed:manage:0")
            elif key in ADMIN_SETTINGS:
                label = ADMIN_SETTINGS[key]
                if self.allow(session, chat_id, [TEXT_FEATURES[label]] if label in TEXT_FEATURES else []):
                    self.set_state(state)
                    self.admin_message(session, chat_id, user_id, state, {}, label)
            return
        if action in ("admins", "admin_add", "admin_remove") or (
                action == "confirm" and state.data.get("mode") == "confirm_admin"):
            if user_id != self.config.admin_id:
                self.say(session, chat_id, "فقط مدیر اصلی اجازه مدیریت ادمین‌ها را دارد.")
                return
        if action == "admins" and len(parts) == 2 and parts[1].isascii() and parts[1].isdigit():
            self.set_state(state)
            self.admins_menu(session, chat_id, int(parts[1]))
            return
        if action == "admin_add":
            self.set_state(state, mode="admin_add")
            self.say(session, chat_id,
                     "شناسه عددی حساب بله ادمین جدید را بفرستید (نه شماره تلفن یا نام کاربری). کاربر می‌تواند با ارسال /id به بات، شناسه خود را ببیند.")
            return
        if action == "admin_remove" and len(parts) == 2 and parts[1].isascii() and parts[1].isdigit():
            identifier = int(parts[1])
            if identifier == self.config.admin_id:
                self.say(session, chat_id, "مدیر اصلی قابل حذف نیست.")
                return
            if not is_admin(session, identifier, self.config.admin_id):
                self.say(session, chat_id, "این حساب ادمین نیست.")
                return
            nonce = secrets.token_hex(8)
            self.set_state(state, mode="confirm_admin", operation="remove", admin_id=identifier, nonce=nonce)
            self.say(session, chat_id, f"دسترسی ادمین حساب {identifier} حذف شود؟",
                     inline([[("تأیید حذف", f"confirm:{nonce}"), ("لغو", "cancel")]]))
            return
        if action == "feature":
            if len(parts) != 3 or parts[1] not in FEATURES or parts[2] not in ("0", "1"):
                return
            _, feature, value = parts
            save_setting(session, "feature:" + feature, value)
            self.audit(session, user_id, "update_feature", feature=feature, enabled=value == "1")
            self.set_state(state)
            session.flush()
            if feature == "student_homework" and value == "0":
                session.execute(update(Conversation).where(
                    Conversation.data["mode"].as_string().in_(("student_homework_form", "student_homework_confirm")),
                ).values(data={}))
            elif feature == "plan" and value == "0":
                session.execute(update(Conversation).where(
                    Conversation.data["mode"].as_string().in_(("plan_pick", "plan_year", "plan_upload", "plan_confirm")),
                ).values(data={}))
            self.feature_menu(session, chat_id)
            self.home(session, chat_id, True, user_id)
            return
        required = callback_features(data)
        if action in ("confirm", "mark"):
            required += state_features(state.data)
        if not self.allow(session, chat_id, required):
            self.set_state(state)
            return
        if action in ("student_manage", "student_edit_manual", "student_edit_field", "student_edit_excel"):
            self.student_profile_action(session, chat_id, state, action, parts[1:])
            return
        if action in ("discount_classes", "discount_class", "discount_roster", "discount_student"):
            self.discount_callback(session, chat_id, state, action, parts[1:])
            return
        if action == "discount_report" and len(parts) == 2:
            if parts[1] == "all":
                self.discount_report(session, chat_id, user_id)
            elif (values := identifiers(parts[1:], ID_MAX)) is not None:
                if session.get(Classroom, values[0]) is None:
                    self.say(session, chat_id, "کلاس یافت نشد.")
                else:
                    self.discount_report(session, chat_id, user_id, values[0])
            return
        if action in ("archived_students", "student_profile"):
            values = identifiers(parts[1:], ID_MAX)
            if values is None:
                return
            self.set_state(state)
            if action == "archived_students":
                self.archived_students_menu(session, chat_id, values[0])
            else:
                student = session.get(Student, values[0])
                if student is None:
                    self.say(session, chat_id, "این پرونده دیگر در بات وجود ندارد.", inline([[ARCHIVED_STUDENTS_BUTTON]]))
                else:
                    self.student_profile(session, chat_id, student)
            return
        if action == "mark":
            if (len(parts) != 4 or state.data.get("mode") != "attendance"
                    or parts[1] != state.data.get("nonce") or not parts[2].isdigit()
                    or parts[3] not in ("present", "absent")):
                self.say(session, chat_id, "این درخواست منقضی شده است.")
                return
            student_id = int(parts[2])
            roster = members(session, state.data["classroom_id"])
            student = next((item for item in roster if item.id == student_id), None)
            if student is None:
                self.say(session, chat_id, "دانش‌آموز عضو فعال این کلاس نیست.")
                return
            statuses = dict(state.data.get("statuses", {}))
            statuses[str(student_id)] = "حاضر" if parts[3] == "present" else "غایب"
            self.set_state(state, **{**state.data, "statuses": statuses})
            self.attendance_prompt(session, chat_id, state)
            return
        if action == "cancel":
            self.set_state(state)
            self.home(session, chat_id, True, user_id)
            return
        if action == "confirm":
            if len(parts) != 2 or parts[1] != state.data.get("nonce"):
                self.say(session, chat_id, "این درخواست منقضی شده یا قبلاً انجام شده است.")
                return
            mode = state.data.get("mode")
            if mode == "confirm_admin":
                identifier = state.data["admin_id"]
                if identifier == self.config.admin_id:
                    self.say(session, chat_id, "مدیر اصلی قابل تغییر نیست.")
                    self.set_state(state)
                    return
                operation = state.data["operation"]
                if operation == "add":
                    save_setting(session, f"admin:{identifier}", "1")
                else:
                    setting = session.get(Setting, f"admin:{identifier}")
                    if setting:
                        session.delete(setting)
                target_state = session.get(Conversation, identifier)
                if target_state:
                    self.set_state(target_state)
                self.audit(session, user_id, operation + "_admin", admin_id=identifier)
                self.say(session, chat_id,
                         "ادمین اضافه شد؛ حساب جدید باید /start بفرستد." if operation == "add" else "دسترسی ادمین حذف شد.")
                if operation == "remove":
                    self.say(session, identifier, "دسترسی ادمین شما حذف شد. برای دریافت منوی خود /start بفرستید.",
                             {"remove_keyboard": True})
            elif mode == "confirm_import":
                try:
                    count = apply_import(session, state.data["pending"])
                except ValueError as error:
                    self.say(session, chat_id, str(error))
                    self.set_state(state)
                    return
                self.audit(session, user_id, "import_" + state.data["pending"]["kind"],
                           classroom_id=state.data["pending"]["classroom_id"], rows=count)
                suffix = "؛ اعلان‌ها در صف ارسال قرار گرفتند." if state.data["pending"]["kind"] == "attendance" else "."
                self.say(session, chat_id, f"ثبت انجام شد. تعداد رکورد جدید یا به‌روزشده: {count}{suffix}")
            elif mode == "confirm_broadcast":
                targets = self.recipients(session, state.data["classroom_id"])
                for target in targets:
                    session.add(Outbox(method="copyMessage", payload={
                        "chat_id": target, "from_chat_id": state.data["source_chat_id"],
                        "message_id": state.data["source_message_id"],
                    }, dedupe_key=f"broadcast:{parts[1]}:{target}"))
                self.audit(session, user_id, "broadcast", classroom_id=state.data["classroom_id"],
                           recipients=len(targets))
                self.say(session, chat_id,
                         f"پیام برای {len(targets)} نفر در صف قرار گرفت. نتیجه از «وضعیت ارسال‌ها» قابل مشاهده است.")
            elif mode == "confirm_student_removal":
                self.apply_student_removal(session, chat_id, user_id, state.data)
            elif mode == "confirm_student_edit":
                self.apply_student_profile_edit(session, chat_id, user_id, state.data)
            elif mode == "confirm_remove":
                enrollment = session.get(Enrollment, (state.data["classroom_id"], state.data["student_id"]))
                student = session.get(Student, state.data["student_id"])
                if enrollment and student:
                    revoke_student_access(session, student)
                    self.audit(session, user_id, "deactivate_student", classroom_id=enrollment.classroom_id,
                               student_id=student.id)
                    self.say(session, chat_id, "دسترسی دانش‌آموز به بات قطع شد؛ پرونده و سوابق حفظ شدند.")
                else:
                    self.say(session, chat_id, "دانش‌آموز دیگر در فهرست کلاس نیست.")
            elif mode == "confirm_student":
                student = session.get(Student, state.data["student_id"])
                operation = state.data["operation"]
                if student is None:
                    self.say(session, chat_id, "دانش‌آموز یافت نشد.")
                elif operation == "purge":
                    purge_student(session, student)
                    self.audit(session, user_id, "purge_student")
                    self.say(session, chat_id, "پرونده و سوابق اختصاصی دانش‌آموز از پایگاه دادهٔ بات حذف شدند.")
                elif operation == "unlink":
                    student.bale_user_id = None
                    student.chat_id = None
                    self.audit(session, user_id, "unlink_student", student_id=student.id)
                    self.say(session, chat_id, "اتصال حساب بله قطع شد.")
                elif operation in ("deactivate", "reactivate"):
                    if operation == "deactivate":
                        revoke_student_access(session, student)
                    else:
                        student.active = True
                    self.audit(session, user_id, operation + "_student", student_id=student.id)
                    self.say(session, chat_id, "دسترسی دانش‌آموز قطع شد؛ سوابق حفظ شدند." if not student.active
                             else "دسترسی دانش‌آموز بازگردانده شد.")
                else:
                    self.say(session, chat_id, "درخواست منقضی شده است؛ دوباره اقدام کنید.")
            elif mode == "confirm_retry":
                failed = list(session.scalars(
                    select(Outbox).where(Outbox.status == "failed", Outbox.method != "answerCallbackQuery")))
                for item in failed:
                    item.status = "pending"
                    item.attempts = 0
                    item.available_at = utcnow()
                self.audit(session, user_id, "retry_failed", count=len(failed))
                self.say(session, chat_id, f"{len(failed)} پیام مجدداً در صف قرار گرفت.")
            self.set_state(state)
            return
        if action == "retry_failed":
            nonce = secrets.token_hex(8)
            self.set_state(state, mode="confirm_retry", nonce=nonce)
            self.say(session, chat_id, "پیام‌های ناموفق دوباره ارسال شوند؟ خطاهای دائمی ممکن است دوباره شکست بخورند.",
                     inline([[("تأیید", f"confirm:{nonce}"), ("لغو", "cancel")]]))
            return
        if len(parts) == 2 and (values := identifiers(parts[1:], ID_MAX)) is not None:
            identifier = values[0]
            if action == "page":
                self.set_state(state)
                self.classes(session, chat_id, identifier)
                return
            if action in ("toggle", "unlink", "purge"):
                student = session.get(Student, identifier)
                if student:
                    nonce = secrets.token_hex(8)
                    operation = action
                    if action == "toggle":
                        operation = "deactivate" if student.active else "reactivate"
                    self.set_state(state, mode="confirm_student", nonce=nonce, student_id=identifier, operation=operation)
                    prompts = {
                        "purge": f"همهٔ اطلاعات و سوابق اختصاصی «{student.full_name}» از بات پاک شود؟ این کار قابل بازگشت نیست.",
                        "deactivate": f"دسترسی «{student.full_name}» به بات قطع شود؟ سوابق حفظ می‌شوند.",
                        "reactivate": f"دسترسی «{student.full_name}» به بات دوباره فعال شود؟",
                        "unlink": f"اتصال حساب بلهٔ «{student.full_name}» قطع شود؟",
                    }
                    self.say(session, chat_id, prompts[operation],
                             inline([[("تأیید حذف دائمی" if action == "purge" else "تأیید", f"confirm:{nonce}"),
                                      ("لغو", "cancel")]]))
                return
            classroom = session.get(Classroom, identifier)
            if classroom is None:
                self.say(session, chat_id, "کلاس یافت نشد.")
                return
            if action == "attend":
                self.set_state(state, mode="attendance", classroom_id=identifier,
                               session_date=excel.today()[0].isoformat(), statuses={}, nonce=secrets.token_hex(8))
                self.attendance_prompt(session, chat_id, state)
            elif action == "class":
                self.set_state(state)
                self.class_menu(session, chat_id, classroom)
            elif action == "remove_excel":
                self.export_student_removal(session, chat_id, state, classroom)
            elif action in ("edit_instructor", "edit_schedule", "edit_location"):
                self.set_state(state, mode=action, classroom_id=identifier)
                prompts = {
                    "edit_instructor": "نام استاد کلاس را بفرستید (برای خالی کردن «-» بفرستید):",
                    "edit_schedule": "زمان و ساعت برگزاری کلاس را بفرستید (مثال: دوشنبه‌ها ساعت ۱۶ تا ۱۸ / برای خالی کردن «-» بفرستید):",
                    "edit_location": "مکان یا لینک برگزاری کلاس را بفرستید (برای خالی کردن «-» بفرستید):",
                }
                self.say(session, chat_id, prompts[action])
            elif action in ("rename", "remove", "broadcast", "record"):
                self.set_state(state, mode="record_student" if action == "record" else action, classroom_id=identifier)
                prompts = {"rename": "نام جدید کلاس را بفرستید.", "remove": "کد ملی دانش‌آموز را بفرستید.",
                           "broadcast": "پیام متنی یا رسانه‌ای موردنظر برای این کلاس را بفرستید.",
                           "record": f"برای ثبت رکورد در «{records_title(session)}»، کد ملی دانش‌آموز عضو کلاس را بفرستید."}
                self.say(session, chat_id, prompts[action])
            return
        if (action in ("upload", "template", "export") and len(parts) == 3
                and parts[1] in ("students", "attendance", "discounts")):
            kind = parts[1]
            if kind == "discounts" and parts[2] == "all":
                classroom_id = None
            elif (values := identifiers(parts[2:], ID_MAX)) is not None:
                classroom_id = values[0]
            else:
                return
            if classroom_id is not None and session.get(Classroom, classroom_id) is None:
                self.say(session, chat_id, "کلاس یافت نشد.")
                return
            if action == "upload":
                self.set_state(state, mode="upload", kind=kind, classroom_id=classroom_id)
                scope = "سراسری" if classroom_id is None else "همین کلاس"
                self.say(session, chat_id, f"فایل xlsx تکمیل‌شده {scope} را ارسال کنید؛ سپس خلاصه و تأیید نمایش داده می‌شود.")
            else:
                self.export(session, chat_id, kind, classroom_id, action == "template", user_id=user_id)

    def export_student_removal(self, session, chat_id, state, classroom):
        roster = members(session, classroom.id, include_inactive=True)
        if not roster:
            self.set_state(state)
            self.say(session, chat_id, "این کلاس دانش‌آموزی ندارد.")
            return
        rows = [(student.national_id, student.full_name, "حفظ", "") for student in roster]
        content = excel.workbook("student_removal", rows, classroom.id)
        self.set_state(state, mode="upload_student_removal", classroom_id=classroom.id)
        self.queue(session, "sendDocument", {
            "chat_id": chat_id,
            "caption": (
                f"حذف دانش‌آموز با اکسل | {classroom.title}\n"
                "برای افراد موردنظر «وضعیت» را «حذف» کنید و در «حذف دائمی؟» «بله» یا «خیر» بگذارید.\n"
                "بله: پاک شدن پرونده و سوابق اختصاصی از همهٔ کلاس‌ها؛ خیر: قطع دسترسی به بات با حفظ سوابق.\n"
                "ستون‌های دیگر و شیت مخفی را تغییر ندهید. فایل را همین‌جا بفرستید و خلاصه را تأیید کنید."
            ),
            "_file": {"name": f"student-removal-{classroom.id}.xlsx",
                      "content": base64.b64encode(content).decode("ascii")},
        })

    def preview_student_removal(self, session, chat_id, state, document):
        if not isinstance(document, dict) or not document:
            self.say(session, chat_id, "فایل xlsx تکمیل‌شدهٔ حذف دانش‌آموز را بفرستید.")
            return
        classroom_id = state.data["classroom_id"]
        classroom = session.get(Classroom, classroom_id)
        if classroom is None:
            self.set_state(state)
            self.say(session, chat_id, "کلاس یافت نشد.")
            return
        try:
            parsed = excel.parse(self.api.download(document), "student_removal", classroom_id,
                                 self.config.max_excel_rows)
            roster = {student.national_id: student for student in members(session, classroom_id, include_inactive=True)}
            targets = []
            for row in parsed["rows"]:
                student = roster.get(row["national_id"])
                if student is None or row["name"] != excel.normalize(excel.INVALID_XLSX_TEXT.sub("", student.full_name)):
                    raise excel.ExcelError(f"ردیف {row['row_number']}: نام و کد ملی با فهرست فعلی کلاس مطابقت ندارد.")
                targets.append({"student_id": student.id, "national_id": student.national_id,
                                "permanent": row["permanent"]})
        except BaleError as error:
            if error.code not in (400, 403, 404):
                raise
            self.say(session, chat_id, "دانلود فایل از بله انجام نشد؛ فایل را مجدداً ارسال کنید.")
            return
        except ValueError as error:
            self.say(session, chat_id, f"فایل پذیرفته نشد: {error}")
            return
        nonce = secrets.token_hex(8)
        self.set_state(state, mode="confirm_student_removal", classroom_id=classroom_id, targets=targets, nonce=nonce)
        permanent = sum(target["permanent"] for target in targets)
        prompt = (
            f"پیش‌نمایش حذف از فهرست کلاس «{classroom.title}»\n"
            f"حذف دائمی پرونده و سوابق از همهٔ کلاس‌ها: {permanent}\n"
            f"قطع دسترسی به بات با حفظ سوابق: {len(targets) - permanent}"
        )
        if permanent:
            prompt += "\nحذف دائمی قابل بازگشت نیست."
        self.say(session, chat_id, prompt,
                 inline([[("تأیید نهایی حذف", f"confirm:{nonce}"), ("لغو", "cancel")]]))

    def apply_student_removal(self, session, chat_id, user_id, data):
        classroom_id, targets = data["classroom_id"], data["targets"]
        roster = {student.id: student for student in members(session, classroom_id, include_inactive=True)}
        if any(target["student_id"] not in roster or
               roster[target["student_id"]].national_id != target["national_id"] for target in targets):
            self.say(session, chat_id, "فهرست کلاس تغییر کرده است. هیچ حذفی انجام نشد؛ فایل تازه بگیرید.")
            return
        permanent = 0
        for target in targets:
            student = roster[target["student_id"]]
            if target["permanent"]:
                purge_student(session, student)
                permanent += 1
            else:
                revoke_student_access(session, student)
        deactivated = len(targets) - permanent
        self.audit(session, user_id, "remove_students_excel", classroom_id=classroom_id,
                   permanent=permanent, deactivated=deactivated)
        self.say(session, chat_id, f"حذف دائمی: {permanent} نفر | قطع دسترسی با حفظ سوابق: {deactivated} نفر.")

    def discount_callback(self, session, chat_id, state, action, args):
        size = 2 if action in ("discount_roster", "discount_student") else 1
        values = identifiers(args, *((ID_MAX,) * size))
        if values is None:
            return
        self.set_state(state)
        if action == "discount_classes":
            self.education_page(session, chat_id, select(Classroom).order_by(Classroom.title, Classroom.id), values[0],
                                "discount_classes", "کلاس موردنظر برای مدیریت تخفیف را انتخاب کنید:",
                                lambda classroom: (classroom.title, f"discount_class:{classroom.id}"))
            return
        classroom_id = values[0]
        classroom = session.get(Classroom, classroom_id)
        if classroom is None:
            self.say(session, chat_id, "کلاس یافت نشد.")
            return
        back = ("بازگشت به تخفیف کلاس", f"discount_class:{classroom_id}")
        if action == "discount_class":
            rows = [[("انتخاب دانش‌آموز از فهرست", f"discount_roster:{classroom_id}:0")],
                    [("ثبت با کد ملی", f"record:{classroom_id}")]]
            if enabled(session, "excel"):
                rows += [[("📊 گزارش اکسل وضعیت ارسال کدها", f"discount_report:{classroom_id}")],
                         [("دریافت اکسل تخفیف کلاس", f"export:discounts:{classroom_id}")],
                         [("بارگذاری اکسل تخفیف کلاس", f"upload:discounts:{classroom_id}")]]
            rows.append([("فهرست کلاس‌ها", "discount_classes:0")])
            self.say(session, chat_id, f"{records_title(session)} | کلاس {classroom.title}", inline(rows))
        elif action == "discount_roster":
            self.education_page(session, chat_id, discount_students(classroom_id), values[1],
                                f"discount_roster:{classroom_id}", f"دانش‌آموز کلاس «{classroom.title}» را انتخاب کنید:",
                                lambda student: (f"{student.full_name} | {student.national_id}",
                                                 f"discount_student:{classroom_id}:{student.id}"), [back])
        else:
            student = session.scalar(discount_students(classroom_id).where(Student.id == values[1]))
            if student is None:
                self.say(session, chat_id, "دانش‌آموز عضو فعال این کلاس نیست.", inline([[back]]))
                return
            self.discount_code_prompt(session, chat_id, state, classroom_id, student)

    def discount_code_prompt(self, session, chat_id, state, classroom_id, student):
        self.set_state(state, mode="record_code", classroom_id=classroom_id,
                       national_id=student.national_id, name=student.full_name)
        self.say(session, chat_id,
                 f"دانش‌آموز: {student.full_name}\nعنوان یا کد یکتای رکورد را بفرستید (حداکثر ۲۰۰ کاراکتر)؛ مثلاً کد تخفیف، نمره ریاضی یا لینک دوره.")

    def attendance_prompt(self, session, chat_id, state):
        roster = members(session, state.data["classroom_id"])
        if not roster:
            self.set_state(state)
            self.say(session, chat_id, "این کلاس دانش‌آموز فعالی ندارد.")
            return
        statuses = state.data["statuses"]
        student = next((item for item in roster if str(item.id) not in statuses), None)
        nonce = state.data["nonce"]
        if student:
            self.say(session, chat_id, f"وضعیت {student.full_name} را انتخاب کنید:", inline([
                [("حاضر", f"mark:{nonce}:{student.id}:present"), ("غایب", f"mark:{nonce}:{student.id}:absent")],
                [("لغو", "cancel")],
            ]))
            return
        pending = {"kind": "attendance", "classroom_id": state.data["classroom_id"],
                   "session_date": state.data["session_date"], "rows": [
                {"national_id": item.national_id, "name": item.full_name, "status": statuses[str(item.id)]}
                for item in roster]}
        present = sum(row["status"] == "حاضر" for row in pending["rows"])
        self.set_state(state, mode="confirm_import", pending=pending, nonce=nonce, source="manual_attendance")
        self.say(session, chat_id,
                 f"حاضر: {present} | غایب: {len(roster) - present}\nثبت و ارسال اعلان داخل بات تأیید شود؟",
                 inline([[("تأیید ثبت", f"confirm:{nonce}"), ("لغو", "cancel")]]))

    def discount_report(self, session, chat_id, user_id, classroom_id=None):
        class_codes = select(Discount, Student, Classroom.title).join(
            Student, Student.id == Discount.student_id,
        ).join(Classroom, Classroom.id == Discount.classroom_id).order_by(Classroom.title, Student.full_name, Discount.id)
        if classroom_id is not None:
            class_codes = class_codes.where(Discount.classroom_id == classroom_id)

        def report_row(item, student, scope):
            sent = item.first_sent_at
            return (student.national_id, student.full_name, scope, item.code, item.description,
                    "ارسال موفق" if sent else "ارسال ثبت نشده", local_time(sent) if sent else "")

        rows = [report_row(item, student, f"کلاس: {title}")
                for item, student, title in session.execute(class_codes)]
        if classroom_id is None:
            global_codes = select(GlobalDiscount, Student).join(
                Student, Student.id == GlobalDiscount.student_id,
            ).order_by(Student.full_name, GlobalDiscount.id)
            rows.extend(report_row(item, student, "سراسری") for item, student in session.execute(global_codes))
        try:
            content = excel.workbook("discount_report", rows, classroom_id)
        except excel.ExcelError as error:
            self.say(session, chat_id, f"فایل ساخته نشد: {error}")
            return
        session.add(Outbox(method="sendDocument", payload={
            "chat_id": chat_id,
            "caption": "گزارش وضعیت ارسال کدها؛ ارسال موفق به معنی خواندن پیام یا استفاده از کد نیست.",
            "_file": {"name": f"discounts-report-{classroom_id or 'all'}-{excel.today()[0].isoformat()}.xlsx",
                      "content": base64.b64encode(content).decode("ascii")},
        }, dedupe_key=f"discount_export:{user_id}:{secrets.token_hex(12)}"))

    def export(self, session, chat_id, kind, classroom_id, template=False, *, user_id):
        current_date, jalali = excel.today()
        rows = []
        if not template:
            if kind == "discounts":
                model, scope = discount_scope(classroom_id)
                roster = session.scalars(discount_students(classroom_id))
                discounts_by_student = {}
                for item in session.scalars(select(model).filter_by(**scope).order_by(model.id)):
                    discounts_by_student.setdefault(item.student_id, []).append(item)
                for student in roster:
                    discounts = discounts_by_student.get(student.id, ())
                    rows.extend(
                        (student.national_id, student.full_name, item.code, item.description) for item in discounts)
                    if not discounts:
                        rows.append((student.national_id, student.full_name, "", ""))
            elif kind == "students":
                roster = members(session, classroom_id, include_inactive=True)
                rows = [(student.full_name, student.national_id, student.phone,
                         student.father_phone, student.mother_phone, student.grade, student.school) for student in roster]
            elif kind == "attendance":
                roster = members(session, classroom_id)
                statuses = {item.student_id: item for item in session.scalars(select(Attendance).where(
                    Attendance.classroom_id == classroom_id, Attendance.session_date == current_date,
                ))}
                for student in roster:
                    record = statuses.get(student.id)
                    rows.append((student.national_id, student.full_name, record.status if record else "",
                                 delay_label(record.late_seconds) if record and record.late_seconds is not None else ""))
        try:
            content = excel.workbook(kind, rows, classroom_id, current_date.isoformat() if kind == "attendance" else None)
        except excel.ExcelError as error:
            self.say(session, chat_id, f"فایل ساخته نشد: {error}")
            return
        optional_phones = "\nدر فایل دانش‌آموزان فقط نام و کد ملی الزامی‌اند؛ شماره تماس، پایه و مدرسه اختیاری‌اند." if kind == "students" else ""
        discount_help = ("\nفقط ستون کد و توضیحات را تکمیل کنید. ردیف بدون کد و توضیحات نادیده گرفته می‌شود."
                         "\nکد ملی و کد تخفیف را به صورت Text نگه دارید." if kind == "discounts" else "")
        scope_label = "سراسری | مستقل از کلاس" if classroom_id is None else f"کلاس {classroom_id}"
        scope_filename = "all" if classroom_id is None else classroom_id
        payload = {
            "chat_id": chat_id,
            "caption": (f"بخش: {records_title(session)}\n" if kind == "discounts" else "")
                       + f"{scope_label} | {jalali}\nعنوان ستون‌ها و شیت مخفی را تغییر ندهید."
                       + (discount_help or "\nکد ملی و شماره تماس را به صورت Text نگه دارید.") + optional_phones,
            "_file": {"name": f"{kind}-{scope_filename}-{current_date.isoformat()}.xlsx",
                      "content": base64.b64encode(content).decode("ascii")},
        }
        if kind == "discounts":
            session.add(Outbox(method="sendDocument", payload=payload,
                               dedupe_key=f"discount_export:{user_id}:{secrets.token_hex(12)}"))
        else:
            self.queue(session, "sendDocument", payload)
