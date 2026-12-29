import base64
import secrets
from datetime import timedelta

from sqlalchemy import select

from . import excel
from .education_access import active_member, class_member, class_students
from .education_models import AbsenceFollowup, StudentObservation
from .models import Attendance, Classroom, Outbox, Student


RECORD_ROUTES = {
    "behavior": ("behavior", 2), "behaviorview": ("behavior", 3), "behavioradd": ("behavior", 2),
    "behaviorexport": ("behavior", 1), "early": ("early", 2), "earlyview": ("early", 3),
    "earlyadd": ("early", 2), "earlyexport": ("early", 1), "weekabsent": ("attendance", 2),
    "weekexport": ("attendance", 1),
}
LABELS = {"behavior": "ثبت رفتار دانش‌آموز", "early": "زود رفتن"}


def previous_week(today):
    saturday = today - timedelta(days=(today.weekday() + 2) % 7)
    return saturday - timedelta(days=7), saturday


def weekly_query(classroom_id=None):
    start, end = previous_week(excel.today()[0])
    query = select(Attendance, Student, Classroom.title, AbsenceFollowup.reason).join(
        Student, Attendance.student_id == Student.id,
    ).join(Classroom, Classroom.id == Attendance.classroom_id).outerjoin(
        AbsenceFollowup, AbsenceFollowup.attendance_id == Attendance.id,
    ).where(Attendance.status == "غایب", Attendance.session_date >= start, Attendance.session_date < end)
    if classroom_id is not None:
        query = query.where(Attendance.classroom_id == classroom_id)
    return query.order_by(Classroom.title, Attendance.session_date, Student.full_name, Attendance.id)


class EducationRecordsMixin:
    def education_records_action(self, session, chat_id, user_id, state, classroom, action, values):
        from .education import jalali_day

        classroom_id = classroom.id
        if action in ("weekabsent", "weekexport"):
            self.education_week_absences(session, chat_id, user_id, classroom_id,
                                         page=values[1] if action == "weekabsent" else 0, export=action == "weekexport")
            return
        kind = RECORD_ROUTES[action][0]
        label = LABELS[kind]
        back = f"ed:{kind}:{classroom_id}:0"
        scope = (user_id, classroom_id, kind, 0)
        if action == kind:
            controls = []
            if self.has_education_excel(session):
                controls.append(("📥 اکسل تمام دانش‌آموزان کلاس", f"ed:{kind}export:{classroom_id}"))
            controls.append(("بازگشت", f"ed:attendance:{classroom_id}:0" if kind == "early" else f"ed:class:{classroom_id}"))
            self.education_page(session, chat_id, class_students(classroom_id, include_inactive=True).order_by(
                Student.full_name, Student.id), values[1], f"ed:{kind}:{classroom_id}", f"{label} | انتخاب دانش‌آموز",
                lambda student: (student.full_name, f"ed:{kind}view:{classroom_id}:{student.id}:0"), controls, scope)
            return
        records = select(StudentObservation).where(StudentObservation.classroom_id == classroom_id,
                                                   StudentObservation.kind == kind).order_by(StudentObservation.id.desc())
        if action.endswith("export"):
            if not self.allow(session, chat_id, ["excel"]):
                return
            rows = ((classroom.title, student.national_id, student.full_name, jalali_day(item.day) if item else "",
                     item.body if item else "") for student, item in session.execute(
                class_students(classroom_id, include_inactive=True).add_columns(StudentObservation).outerjoin(
                    StudentObservation, (StudentObservation.student_id == Student.id)
                    & (StudentObservation.classroom_id == classroom_id) & (StudentObservation.kind == kind),
                ).order_by(Student.full_name, Student.id, StudentObservation.id.desc())))
            self.education_report_document(session, chat_id, user_id, classroom_id, kind, "observations", rows,
                                           f"observations-{kind}-{classroom_id}.xlsx", label)
            return
        student = class_member(session, classroom_id, values[1])
        if student is None:
            return
        if action.endswith("add"):
            if active_member(session, classroom_id, student.id) is not None:
                prompt = "علت زود رفتن را بنویسید." if kind == "early" else "نکتهٔ رفتاری را بنویسید."
                self.education_form(session, chat_id, state, kind, f"{student.full_name}\n{prompt} (حداکثر ۶۰۰ نویسه)",
                                    classroom_id=classroom_id, student_id=student.id)
            return
        page = values[2]
        items = list(session.scalars(records.where(StudentObservation.student_id == student.id).offset(page * 4).limit(5)))
        rows = [[("➕ ثبت مورد جدید", f"ed:{kind}add:{classroom_id}:{student.id}")]] if student.active else []
        navigation = []
        if page:
            navigation.append(("قبلی", f"ed:{kind}view:{classroom_id}:{student.id}:{page - 1}"))
        if len(items) > 4:
            navigation.append(("بعدی", f"ed:{kind}view:{classroom_id}:{student.id}:{page + 1}"))
        if navigation:
            rows.append(navigation)
        summary = "\n\n".join(f"{jalali_day(item.day)} | {item.body}" for item in items[:4]) or "هنوز موردی ثبت نشده است."
        self.education_say(session, chat_id, f"{label} | {student.full_name}\n\n{summary}", rows + [[("بازگشت", back)]],
                           (user_id, classroom_id, kind, student.id))

    @staticmethod
    def has_education_excel(session):
        from .features import enabled

        return enabled(session, "excel")

    def education_report_document(self, session, chat_id, user_id, classroom_id, feature, kind, rows, name, caption):
        data = excel.workbook(kind, rows, classroom_id)
        payload = {"chat_id": chat_id, "caption": caption,
                   "_file": {"name": name, "content": base64.b64encode(data).decode("ascii")}}
        key = (f"edview:{user_id}:{classroom_id}:{feature}+xlsx:0:{secrets.token_hex(12)}" if classroom_id is not None
               else f"edweekly:{user_id}:{secrets.token_hex(12)}")
        session.add(Outbox(method="sendDocument", payload=payload, dedupe_key=key))

    def education_week_absences(self, session, chat_id, user_id, classroom_id=None, *, page=0, export=False):
        if not self.allow(session, chat_id, ["attendance", "attendance_history"] + (["excel"] if export else [])):
            return
        from .education import jalali_day

        query = weekly_query(classroom_id)
        heading = "غایبان هفته قبل" + ("" if classroom_id else " | همهٔ کلاس‌ها")
        if export:
            rows = ((title, student.national_id, student.full_name, attendance.jalali_date, reason or "")
                    for attendance, student, title, reason in session.execute(query))
            self.education_report_document(session, chat_id, user_id, classroom_id, "attendance+week",
                                           "weekly_absences", rows, f"weekly-absences-{classroom_id or 'all'}.xlsx", heading)
            return
        items = session.execute(query.offset(page * 8).limit(9)).all()
        start, end = previous_week(excel.today()[0])
        text = f"{heading}\n{jalali_day(start)} تا {jalali_day(end - timedelta(days=1))}\n\n"
        text += "\n".join(f"🔴 {student.full_name} | {title} | {attendance.jalali_date}"
                          for attendance, student, title, _ in items[:8]) or "در این بازه غیبتی ثبت نشده است."
        if len(items) <= 8:
            unseen = select(Classroom.title).where(~select(Attendance.id).where(
                Attendance.classroom_id == Classroom.id, Attendance.session_date >= start,
                Attendance.session_date < end).exists()).order_by(Classroom.title)
            if classroom_id is not None:
                unseen = unseen.where(Classroom.id == classroom_id)
            missing = list(session.scalars(unseen))
            if missing:
                text += f'\n\n━━━━━━━━━━━━\n⚠️ کلاس‌های بدون ثبت حضور و غیاب ({len(missing)})\n'
                text += 'وضعیت این کلاس‌ها نامشخص است و در فهرست غایبان حساب نشده‌اند.\n'
                text += '\n'.join('🟠 ' + name for name in missing)
        prefix = f"ed:weekabsent:{classroom_id}" if classroom_id else "ed:weekall"
        rows, navigation = [], []
        if page:
            navigation.append(("قبلی", f"{prefix}:{page - 1}"))
        if len(items) > 8:
            navigation.append(("بعدی", f"{prefix}:{page + 1}"))
        if navigation:
            rows.append(navigation)
        if self.has_education_excel(session):
            rows.append([("📥 دریافت اکسل", f"ed:weekexport:{classroom_id}" if classroom_id else "ed:weekallxlsx")])
        rows.append([("بازگشت", f"ed:attendance:{classroom_id}:0" if classroom_id else "ed:classes:0")])
        self.education_say(session, chat_id, text, rows, (user_id, classroom_id, "attendance+week", 0) if classroom_id else None)
