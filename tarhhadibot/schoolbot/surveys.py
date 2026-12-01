import base64
import secrets
from itertools import islice

from sqlalchemy import func, select, union

from .education_access import ID_MAX, attendance_only, identifiers
from .education_models import GuardianAccount, GuardianLink
from .excel import INVALID_XLSX_TEXT
from .features import SURVEY_ADMIN_BUTTON, SURVEY_BUTTON, enabled
from .models import Classroom, Enrollment, Outbox, Student
from .planning_excel import survey_book, survey_text_book
from .planning_models import Survey, SurveyTextReply, SurveyVote
from .preferences import is_admin


AUDIENCES = {"students": "دانش‌آموزان", "families": "خانواده‌ها", "both": "دانش‌آموزان و خانواده‌ها"}
SURVEY_THANKS = "با تشکر از همراهی شما"


def survey_recipients(survey):
    students = select(Student.bale_user_id.label("user_id"), Student.chat_id.label("chat_id")).where(
        Student.active.is_(True), Student.bale_user_id.is_not(None), Student.chat_id.is_not(None),
    )
    families = select(GuardianAccount.user_id, GuardianAccount.chat_id).join(
        GuardianLink, GuardianLink.guardian_id == GuardianAccount.user_id,
    ).join(Student, Student.id == GuardianLink.student_id).where(
        Student.active.is_(True), GuardianAccount.chat_id.is_not(None),
    )
    if survey.classroom_id is not None:
        criterion = Enrollment.classroom_id == survey.classroom_id
        students = students.join(Enrollment, Enrollment.student_id == Student.id).where(criterion)
        families = families.join(Enrollment, Enrollment.student_id == Student.id).where(criterion)
    if survey.audience == "students":
        return students.distinct().subquery()
    if survey.audience == "families":
        return families.distinct().subquery()
    return union(students, families).subquery()


def survey_eligible(session, survey, user_id, chat_id):
    if attendance_only(session, user_id) or session.scalar(select(Student.id).where(
        Student.bale_user_id == user_id, Student.active.is_(False),
    ).limit(1)) is not None:
        return False
    recipients = survey_recipients(survey)
    return session.scalar(select(recipients.c.user_id).where(
        recipients.c.user_id == user_id, recipients.c.chat_id == chat_id,
    ).limit(1)) is not None


def valid_survey_delivery(session, message, owner_id):
    if not enabled(session, "surveys"):
        return False
    key, record_id, actor_id, *_ = message.dedupe_key.split(":")
    if key == "surveyadmin":
        return is_admin(session, int(actor_id), owner_id) and (
            message.method != "sendDocument" or enabled(session, "excel")
        )
    survey = session.get(Survey, int(record_id))
    return bool(survey and survey.open and survey_eligible(session, survey, int(actor_id), message.payload["chat_id"]))


class SurveyMixin:
    def survey_callback(self, session, chat_id, user_id, state, admin, payload):
        if not self.allow(session, chat_id, ["surveys"]):
            if state.data.get("mode", "").startswith("survey_"):
                self.set_state(state)
            return
        prefix, action, *args = payload.split(":")
        if prefix == "sv":
            self.survey_participant(session, chat_id, user_id, state, action, args)
            return
        if not admin:
            self.say(session, chat_id, "مدیریت و نتایج نظرسنجی فقط برای ادمین قابل مشاهده است.")
            return
        if action == "type":
            data = state.data
            if data.get("mode") != "survey_type" or len(args) != 2 or args[1] != data["nonce"]:
                return
            if args[0] == "choice":
                self.set_state(state, **({key: value for key, value in data.items() if key != "nonce"} | {"mode": "survey_options"}))
                self.say(session, chat_id, "۲ تا ۸ گزینهٔ متفاوت بفرستید؛ هر گزینه در یک خط (حداکثر ۷۰ نویسه).")
            elif args[0] == "text":
                self.survey_preview(session, chat_id, state, data, [])
            return
        if action == "reply":
            values = identifiers(args, ID_MAX, ID_MAX)
            if values is None:
                return
            survey = session.get(Survey, values[0])
            if survey is None or survey.options:
                return
            index = values[1]
            replies = list(session.scalars(select(SurveyTextReply.body).where(SurveyTextReply.survey_id == survey.id)
                                           .order_by(SurveyTextReply.voter_id).offset(index).limit(2)))
            rows = [[("بازگشت به نتایج", f"sa:view:{survey.id}")]]
            nav = []
            if index:
                nav.append(("قبلی", f"sa:reply:{survey.id}:{index - 1}"))
            if len(replies) > 1:
                nav.append(("بعدی", f"sa:reply:{survey.id}:{index + 1}"))
            if nav:
                rows.insert(0, nav)
            session.add(Outbox(method="sendMessage", payload={
                "chat_id": chat_id, "text": f"پاسخ {index + 1}\n{replies[0]}" if replies else "پاسخی پیدا نشد.",
                "reply_markup": self.survey_markup(rows),
            }, dedupe_key=f"surveyadmin:{survey.id}:{user_id}:{secrets.token_hex(12)}"))
            return
        if action in ("publish", "cancel"):
            if len(args) != 1 or state.data.get("mode") != "survey_confirm" or args[0] != state.data["nonce"]:
                self.say(session, chat_id, "این پیش‌نمایش دیگر معتبر نیست.")
            elif action == "publish":
                self.survey_publish(session, chat_id, user_id, state)
            else:
                self.set_state(state)
                self.say(session, chat_id, "ایجاد نظرسنجی لغو شد.")
            return
        if action == "new" and not args:
            self.set_state(state)
            self.education_say(session, chat_id, "مخاطب نظرسنجی را انتخاب کنید.", [
                [(label, f"sa:scope:{key}:0")] for key, label in AUDIENCES.items()
            ] + [[("بازگشت", "sa:list:0")]])
            return
        if action in ("scope", "draft"):
            values = identifiers(args[1:], ID_MAX)
            if len(args) != 2 or args[0] not in AUDIENCES or values is None:
                return
            audience, value = args[0], values[0]
            if action == "scope":
                self.education_page(session, chat_id, select(Classroom).order_by(Classroom.title, Classroom.id),
                                    value, f"sa:scope:{audience}", "کدام کلاس؟",
                                    lambda classroom: (classroom.title, f"sa:draft:{audience}:{classroom.id}"),
                                    [("همهٔ کلاس‌ها", f"sa:draft:{audience}:0"), ("بازگشت", "sa:new")])
            elif not value or session.get(Classroom, value) is not None:
                self.set_state(state, mode="survey_question", audience=audience, classroom_id=value or None)
                self.say(session, chat_id, "سؤال نظرسنجی را بفرستید (حداکثر ۵۰۰ نویسه).")
            return
        if action not in ("list", "view", "close", "export") or (values := identifiers(args, ID_MAX)) is None:
            return
        self.set_state(state)
        if action == "list":
            self.education_page(session, chat_id, select(Survey).order_by(Survey.id.desc()), values[0], "sa:list",
                                "مدیریت نظرسنجی‌ها", lambda item: (
                                    ("باز | " if item.open else "بسته | ") + item.question[:55], f"sa:view:{item.id}"),
                                [("ایجاد نظرسنجی", "sa:new")])
            return
        survey = session.get(Survey, values[0])
        if survey is None:
            self.say(session, chat_id, "نظرسنجی پیدا نشد.")
            return
        if action == "close" and survey.open:
            survey.open = False
            self.audit(session, user_id, "survey_closed", survey_id=survey.id)
        tallies = dict(session.execute(select(SurveyVote.choice, func.count()).where(
            SurveyVote.survey_id == survey.id,
        ).group_by(SurveyVote.choice)).all())
        counts = [(option, tallies.get(index, 0)) for index, option in enumerate(survey.options)]
        total = (sum(count for _, count in counts) if survey.options else session.scalar(
            select(func.count()).select_from(SurveyTextReply).where(SurveyTextReply.survey_id == survey.id)))
        classroom = session.get(Classroom, survey.classroom_id) if survey.classroom_id is not None else None
        audience = AUDIENCES[survey.audience]
        delivery = f"surveyadmin:{survey.id}:{user_id}:{secrets.token_hex(12)}"
        if action == "export":
            if not self.allow(session, chat_id, ["excel"]):
                return
            room = classroom.title if classroom else None
            if survey.options:
                content = survey_book(survey.question, audience, counts, room)
            else:
                replies = session.scalars(select(SurveyTextReply.body).where(SurveyTextReply.survey_id == survey.id)
                                          .order_by(SurveyTextReply.voter_id))
                content = survey_text_book(survey.question, audience, replies, room)
            session.add(Outbox(method="sendDocument", payload={
                "chat_id": chat_id, "caption": "نتیجهٔ نظرسنجی (بدون نام پاسخ‌دهندگان)",
                "_file": {"name": f"survey-{survey.id}-results.xlsx",
                          "content": base64.b64encode(content).decode("ascii")},
            }, dedupe_key=delivery))
            return
        lines = [survey.question, f"مخاطبان: {audience} | {classroom.title if classroom else 'همهٔ کلاس‌ها'}",
                 f"وضعیت: {'باز' if survey.open else 'بسته'} | مجموع رأی: {total}"]
        lines.extend(f"• {option}: {count} رأی ({count / total if total else 0:.1%})" for option, count in counts)
        rows = [[("خروجی اکسل با نمودار", f"sa:export:{survey.id}")], [("بازگشت", "sa:list:0")]]
        if not survey.options and total:
            rows.insert(0, [("مشاهدهٔ پاسخ‌های متنی", f"sa:reply:{survey.id}:0")])
        if survey.open:
            rows.insert(0, [("بستن دریافت رأی", f"sa:close:{survey.id}")])
        session.add(Outbox(method="sendMessage", payload={"chat_id": chat_id, "text": "\n".join(lines),
            "reply_markup": self.survey_markup(rows)}, dedupe_key=delivery))

    @staticmethod
    def survey_markup(rows):
        return {"inline_keyboard": [[{"text": label, "callback_data": key} for label, key in row] for row in rows]}

    def survey_message(self, session, chat_id, state, text):
        data = state.data
        fields = {key: data[key] for key in ("audience", "classroom_id")}
        if data["mode"] == "survey_question":
            if not 1 <= len(text) <= 500 or INVALID_XLSX_TEXT.search(text):
                self.say(session, chat_id, "سؤال باید بین ۱ تا ۵۰۰ نویسهٔ معتبر باشد.")
                return
            nonce = secrets.token_hex(8)
            self.set_state(state, mode="survey_type", question=text, nonce=nonce, **fields)
            self.education_say(session, chat_id, "نوع پاسخ را انتخاب کنید.", [
                [("گزینه‌ای", f"sa:type:choice:{nonce}"), ("متن آزاد", f"sa:type:text:{nonce}")],
            ])
        elif data["mode"] == "survey_options":
            options = [line.strip() for line in text.splitlines() if line.strip()]
            if not (2 <= len(options) <= 8 and len({option.casefold() for option in options}) == len(options)
                    and all(len(option) <= 70 and not INVALID_XLSX_TEXT.search(option) for option in options)):
                self.say(session, chat_id, "۲ تا ۸ گزینهٔ متفاوت و معتبر وارد کنید؛ هر گزینه حداکثر ۷۰ نویسه.")
                return
            self.survey_preview(session, chat_id, state, data, options)
        else:
            self.say(session, chat_id, "از دکمهٔ انتشار یا لغو استفاده کنید.")

    def survey_preview(self, session, chat_id, state, data, options):
        fields = {key: data[key] for key in ("audience", "classroom_id")}
        classroom = session.get(Classroom, fields["classroom_id"]) if fields["classroom_id"] is not None else None
        if fields["classroom_id"] is not None and classroom is None:
            self.set_state(state)
            self.say(session, chat_id, "کلاس در دسترس نیست؛ نظرسنجی را از نو ایجاد کنید.")
            return
        nonce = secrets.token_hex(8)
        self.set_state(state, mode="survey_confirm", question=data["question"], options=options, nonce=nonce, **fields)
        summary = "\n".join([data["question"], *([f"• {option}" for option in options] or ["پاسخ: متن آزاد"])])
        self.education_say(session, chat_id, f"پیش‌نمایش | {AUDIENCES[fields['audience']]} | "
                           f"{classroom.title if classroom else 'همهٔ کلاس‌ها'}\n{summary}\nمنتشر شود؟",
                           [[("انتشار", f"sa:publish:{nonce}"), ("لغو", f"sa:cancel:{nonce}")]])

    def survey_publish(self, session, chat_id, user_id, state):
        data = state.data
        self.set_state(state)
        classroom_id = data["classroom_id"]
        if classroom_id is not None and session.get(Classroom, classroom_id) is None:
            self.say(session, chat_id, "کلاس در دسترس نیست؛ انتشار انجام نشد.")
            return
        survey = Survey(question=data["question"], options=data["options"], classroom_id=classroom_id,
                        audience=data["audience"])
        session.add(survey)
        session.flush()
        recipients = survey_recipients(survey)
        for recipient_id, recipient_chat_id in session.execute(select(recipients)):
            session.add(Outbox(method="sendMessage", payload={
                "chat_id": recipient_chat_id, "text": f"🗳 نظرسنجی جدید\n{survey.question}",
                "reply_markup": self.survey_markup([[("شرکت در نظرسنجی", f"sv:open:{survey.id}")]]),
            }, dedupe_key=f"surveynotice:{survey.id}:{recipient_id}:{recipient_chat_id}"))
        self.audit(session, user_id, "survey_published", survey_id=survey.id)
        self.education_say(session, chat_id, "نظرسنجی منتشر شد.", [[("مدیریت نظرسنجی", f"sa:view:{survey.id}")]])

    def survey_participant(self, session, chat_id, user_id, state, action, args):
        if action == "list" and (values := identifiers(args, ID_MAX)) is not None:
            page = values[0]
            if attendance_only(session, user_id):
                return
            def eligible_surveys():
                query = select(Survey).where(Survey.open.is_(True)).order_by(Survey.id.desc())
                for survey in session.scalars(query.execution_options(yield_per=50)):
                    if survey_eligible(session, survey, user_id, chat_id):
                        yield survey

            surveys = list(islice(eligible_surveys(), page * 8, page * 8 + 9))
            rows = [[(survey.question[:60], f"sv:open:{survey.id}")] for survey in surveys[:8]]
            navigation = []
            if page:
                navigation.append(("قبلی", f"sv:list:{page - 1}"))
            if len(surveys) > 8:
                navigation.append(("بعدی", f"sv:list:{page + 1}"))
            if navigation:
                rows.append(navigation)
            self.education_say(session, chat_id, "نظرسنجی‌های باز" if surveys else "نظرسنجی بازی برای شما نیست.", rows or None)
            return
        if action not in ("open", "vote"):
            return
        values = identifiers(args, ID_MAX, 7) if action == "vote" else identifiers(args, ID_MAX)
        if values is None:
            return
        survey = session.get(Survey, values[0])
        if survey is None or not survey.open or not survey_eligible(session, survey, user_id, chat_id):
            self.say(session, chat_id, "این نظرسنجی بسته است یا برای حساب شما در دسترس نیست.")
            return
        entry = SurveyVote if survey.options else SurveyTextReply
        if session.get(entry, (survey.id, user_id)) is not None:
            self.say(session, chat_id, "رأی شما قبلاً ثبت شده است.")
            return
        if action == "open":
            if survey.options:
                self.education_say(session, chat_id, f"{survey.question}\nهر حساب فقط یک بار می‌تواند رأی بدهد.",
                                   [[(option, f"sv:vote:{survey.id}:{index}")] for index, option in enumerate(survey.options)])
            else:
                self.set_state(state, mode="survey_response", survey_id=survey.id)
                self.say(session, chat_id, f"{survey.question}\nپاسخ خود را در یک پیام بفرستید (حداکثر ۱۰۰۰ نویسه). برای انصراف «لغو» بفرستید.")
        elif survey.options and values[1] < len(survey.options):
            session.add(SurveyVote(survey_id=survey.id, voter_id=user_id, choice=values[1]))
            self.say(session, chat_id, SURVEY_THANKS)

    def survey_text_response(self, session, chat_id, user_id, state, text):
        if not self.allow(session, chat_id, ["surveys"]):
            self.set_state(state)
            return
        survey = session.get(Survey, state.data["survey_id"])
        if not survey or not survey.open or survey.options or not survey_eligible(session, survey, user_id, chat_id):
            self.set_state(state)
            self.say(session, chat_id, "این نظرسنجی بسته است یا برای حساب شما در دسترس نیست.")
        elif session.get(SurveyTextReply, (survey.id, user_id)) is not None:
            self.set_state(state)
            self.say(session, chat_id, "پاسخ شما قبلاً ثبت شده است.")
        elif not 1 <= len(text) <= 1000 or INVALID_XLSX_TEXT.search(text):
            self.say(session, chat_id, "پاسخ باید بین ۱ تا ۱۰۰۰ نویسه باشد.")
        else:
            session.add(SurveyTextReply(survey_id=survey.id, voter_id=user_id, body=text))
            self.set_state(state)
            self.say(session, chat_id, SURVEY_THANKS)
