import base64
import secrets

from sqlalchemy import select
from sqlalchemy.exc import IntegrityError

from . import excel
from .api import BaleError
from .education_access import ID_MAX, identifiers
from .features import enabled
from .models import Classroom, Enrollment, Student


def profile_values(student):
    return {field: getattr(student, field) for field in excel.STUDENT_EDIT_FIELDS}


class StudentProfilesMixin:
    def student_profile_action(self, session, chat_id, state, action, args):
        limits = (ID_MAX, ID_MAX) if action == "student_manage" else (
            (ID_MAX, len(excel.STUDENT_EDIT_FIELDS) - 1) if action == "student_edit_field" else (ID_MAX,)
        )
        values = identifiers(args, *limits)
        if values is None:
            return
        self.set_state(state)
        student = session.get(Student, values[0])
        if student is None:
            self.say(session, chat_id, "پروندهٔ دانش‌آموز پیدا نشد.")
            return
        back = ("بازگشت به پرونده", f"student_profile:{student.id}")
        if action == "student_manage":
            controls = [("ویرایش دستی", f"student_edit_manual:{student.id}")]
            if enabled(session, "excel"):
                controls.append(("ویرایش با اکسل", f"student_edit_excel:{student.id}"))
            self.education_page(
                session, chat_id,
                select(Classroom).join(Enrollment).where(Enrollment.student_id == student.id)
                .order_by(Classroom.title, Classroom.id),
                values[1], f"student_manage:{student.id}", f"کلاس‌های «{student.full_name}»",
                lambda classroom: (classroom.title, f"class:{classroom.id}"), [*controls, back],
            )
        elif action == "student_edit_manual":
            rows = [[(label, f"student_edit_field:{student.id}:{index}")]
                    for index, label in enumerate(excel.STUDENT_EDIT_LABELS.values())]
            self.education_say(session, chat_id, "کدام اطلاعات را می‌خواهید ویرایش کنید؟", [*rows, [back]])
        elif action == "student_edit_field":
            field = excel.STUDENT_EDIT_FIELDS[values[1]]
            self.set_state(state, mode="student_edit_input", student_id=student.id,
                           before=profile_values(student), field=field)
            hint = "\nبرای پاک کردن مقدار، «-» بفرستید." if field not in ("full_name", "national_id") else ""
            self.education_say(
                session, chat_id,
                f"{excel.STUDENT_EDIT_LABELS[field]} فعلی: {getattr(student, field) or 'ثبت نشده'}"
                f"\nمقدار جدید را بفرستید.{hint}",
                [[("بازگشت به ویرایش دستی", f"student_edit_manual:{student.id}")]],
            )
        else:
            token = secrets.token_hex(16)
            before = profile_values(student)
            try:
                content = excel.workbook("student_edit", [before.values()], edit_token=token)
            except excel.ExcelError as error:
                self.education_say(session, chat_id, str(error), [[back]])
                return
            self.set_state(state, mode="student_edit_upload", student_id=student.id, before=before, token=token)
            self.queue(session, "sendDocument", {
                "chat_id": chat_id,
                "caption": "فقط مقادیر موردنظر را در همین ردیف تغییر دهید. خانهٔ خالی یعنی بدون تغییر؛ "
                           "برای پاک‌کردن یک فیلد اختیاری «-» بگذارید. "
                           "عنوان ستون‌ها و شیت مخفی را تغییر ندهید. فایل را همین‌جا بفرستید.",
                "_file": {"name": "student-profile.xlsx", "content": base64.b64encode(content).decode("ascii")},
            })

    def student_profile_input(self, session, chat_id, state, message, text):
        pending = state.data
        student = session.get(Student, pending["student_id"])
        before = pending["before"]
        if student is None or profile_values(student) != before:
            self.set_state(state)
            self.say(session, chat_id, "پرونده تغییر کرده یا حذف شده است؛ ویرایش را دوباره شروع کنید.")
            return
        source = "excel" if pending["mode"] == "student_edit_upload" else "manual"
        try:
            if source == "excel":
                document = message.get("document")
                if not isinstance(document, dict) or not document:
                    self.say(session, chat_id, "فایل xlsx ویرایش‌شده را بفرستید یا برای خروج «لغو» را بزنید.")
                    return
                row = excel.parse(self.api.download(document), "student_edit", None, 1,
                                  edit_token=pending["token"])["rows"][0]
                changes = {field: excel.student_edit_value(field, value) for field, value in row.items()
                           if value and value != excel.discount_text(before[field])}
            else:
                field = pending["field"]
                changes = {field: excel.student_edit_value(field, text)}
            changes = {field: value for field, value in changes.items() if value != before[field]}
            if "national_id" in changes and session.scalar(select(Student.id).where(
                Student.national_id == changes["national_id"], Student.id != student.id,
            )) is not None:
                raise ValueError("این کد ملی برای دانش‌آموز دیگری ثبت شده است.")
        except BaleError as error:
            if error.code not in (400, 403, 404):
                raise
            self.say(session, chat_id, "دانلود انجام نشد؛ فایل را دوباره بفرستید.")
            return
        except ValueError as error:
            self.say(session, chat_id, str(error))
            return
        if not changes:
            self.say(session, chat_id, "مقداری تغییر نکرده است. اطلاعات تازه بفرستید یا «لغو» را بزنید.")
            return
        nonce = secrets.token_hex(8)
        self.set_state(state, mode="confirm_student_edit", student_id=student.id, before=before,
                       changes=changes, nonce=nonce, source=source)
        lines = [f"پیش‌نمایش ویرایش پروندهٔ «{student.full_name}»"]
        lines.extend(f"{excel.STUDENT_EDIT_LABELS[field]}: {before[field] or 'ثبت نشده'} ← {value or 'پاک شود'}"
                     for field, value in changes.items())
        self.education_say(session, chat_id, "\n".join(lines), [
            [("تأیید و ذخیره", f"confirm:{nonce}"), ("لغو", f"student_manage:{student.id}:0")],
        ])

    def apply_student_profile_edit(self, session, chat_id, user_id, pending):
        student = session.get(Student, pending["student_id"], with_for_update=True)
        if student is None or profile_values(student) != pending["before"]:
            self.say(session, chat_id, "پرونده تغییر کرده یا حذف شده است؛ هیچ تغییری ذخیره نشد.")
            return
        changes = pending["changes"]
        try:
            with session.begin_nested():
                for field, value in changes.items():
                    setattr(student, field, value)
                session.flush()
        except IntegrityError:
            if "national_id" not in changes:
                raise
            self.say(session, chat_id, "این کد ملی برای دانش‌آموز دیگری ثبت شده است؛ هیچ تغییری ذخیره نشد.")
            return
        self.audit(session, user_id, "edit_student_profile", student_id=student.id, source=pending["source"],
                   fields=list(changes))
        self.education_say(session, chat_id, "اطلاعات دانش‌آموز ذخیره شد.", [
            [("مشاهده پرونده", f"student_profile:{student.id}")],
        ])
