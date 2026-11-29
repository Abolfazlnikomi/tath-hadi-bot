import secrets
from datetime import date

from sqlalchemy import select

from . import excel
from .education_access import ID_MAX, active_member, class_access, class_member, identifiers
from .education_models import AbsenceFollowup
from .education_records import previous_week
from .features import enabled
from .models import Attendance, Enrollment, Student
from .preferences import is_admin
from .service import TEHRAN, apply_import, delay_label, members


ATTENDANCE_ROUTES = {
    "attendance": ("attendance", 2), "roll": ("attendance", 1),
    "rollhistory": ("attendance", 2), "rollday": ("attendance", 2),
    "absences": ("attendance", 2), "referrals": ("attendance", 2),
    "absenceview": ("attendance", 2), "followup": ("attendance", 2), "resolve": ("attendance", 2),
    "lateexport": ("attendance", 1),
}
ROLL_SIZE = 8


def _attendance_version(session, data):
    rows = session.execute(select(Attendance.student_id, Attendance.status, Attendance.updated_at).where(
        Attendance.classroom_id == data["classroom_id"], Attendance.session_date == date.fromisoformat(data["session_date"]),
    ))
    return {str(student_id): [status, updated_at.isoformat()] for student_id, status, updated_at in rows
            if student_id in data["roster"]}


def _roll_roster(session, data):
    roster = members(session, data["classroom_id"])
    if data.get("history"):
        recorded = set(session.scalars(select(Attendance.student_id).where(
            Attendance.classroom_id == data["classroom_id"],
            Attendance.session_date == date.fromisoformat(data["session_date"]),
        )))
        roster = [student for student in roster if student.id in recorded]
    return roster


class EducationAttendanceMixin:
    def education_attendance_action(self, session, chat_id, user_id, state, admin, classroom, action, values):
        classroom_id = classroom.id
        back = f"ed:attendance:{classroom_id}:0"
        scope = (user_id, classroom_id, "attendance", 0)
        if action == "attendance":
            rows = [[("حضور و غیاب امروز", f"ed:roll:{classroom_id}")]]
            if enabled(session, "attendance_history"):
                rows.append([("ویرایش حضور و غیاب هفته قبل", f"ed:rollhistory:{classroom_id}:0"),
                             ("غایبان هفته قبل", f"ed:weekabsent:{classroom_id}:0")])
            rows.append([("غیبت‌های ثبت‌شده", f"ed:absences:{classroom_id}:0")])
            if enabled(session, "excel"):
                rows.append([("📥 اکسل تأخیرهای کلاس", f"ed:lateexport:{classroom_id}")])
            if enabled(session, "early") and class_access(session, self.config.admin_id, user_id, classroom_id, "early"):
                rows.append([("زود رفتن", f"ed:early:{classroom_id}:0")])
            if class_access(session, self.config.admin_id, user_id, classroom_id, "attendance_phone"):
                rows.append([("شماره تماس ولی", f"ed:attendancephone:{classroom_id}:0")])
            self.education_say(session, chat_id, "حضور و غیاب و پیگیری", rows + [[("بازگشت", f"ed:class:{classroom_id}")]], scope)
            return
        if action == "lateexport":
            if not self.allow(session, chat_id, ["excel"]):
                return
            from .meetings import utc

            query = select(Attendance, Student).join(Student, Student.id == Attendance.student_id).where(
                Attendance.classroom_id == classroom_id, Attendance.late_seconds.is_not(None),
            ).order_by(Attendance.session_date.desc(), Student.full_name, Student.id)
            if not admin:
                query = query.join(Enrollment, (Enrollment.student_id == Student.id) & (Enrollment.classroom_id == classroom_id))
            rows = ((student.national_id, student.full_name, item.jalali_date,
                     utc(item.absence_marked_at).astimezone(TEHRAN).strftime("%H:%M:%S"),
                     utc(item.updated_at).astimezone(TEHRAN).strftime("%H:%M:%S"), delay_label(item.late_seconds))
                    for item, student in session.execute(query))
            self.education_report_document(session, chat_id, user_id, classroom_id, "attendance", "late_attendance", rows,
                                           f"late-attendance-{classroom_id}.xlsx", f"تأخیرهای کلاس «{classroom.title}»")
            return
        if action in ("rollhistory", "rollday") and not self.allow(session, chat_id, ["attendance_history"]):
            return
        if action == "rollhistory":
            from .education import jalali_day

            start, end = previous_week(excel.today()[0])
            query = select(Attendance.session_date).join(Student, Student.id == Attendance.student_id).join(
                Enrollment, (Enrollment.student_id == Student.id) & (Enrollment.classroom_id == classroom_id),
            ).where(Attendance.classroom_id == classroom_id, Student.active.is_(True),
                    Attendance.session_date >= start, Attendance.session_date < end).distinct()
            self.education_page(session, chat_id, query.order_by(Attendance.session_date.desc()), values[1],
                                f"ed:rollhistory:{classroom_id}", "تاریخ حضور و غیاب را برای ویرایش انتخاب کنید.",
                                lambda day: (jalali_day(day), f"ed:rollday:{classroom_id}:{day.toordinal()}"),
                                [("بازگشت", back)], (user_id, classroom_id, "attendance+week", 0))
            return
        if action in ("roll", "rollday"):
            today, _ = excel.today()
            history = action == "rollday"
            if history and not 1 <= values[1] <= today.toordinal():
                return
            day = date.fromordinal(values[1]) if history else today
            start, end = previous_week(today)
            if history and not start <= day < end:
                self.say(session, chat_id, "برای ویرایش، یکی از تاریخ‌های ثبت‌شدهٔ هفته قبل را انتخاب کنید.")
                return
            data = {"classroom_id": classroom_id, "session_date": day.isoformat(),
                    "history": history and day != today, "back": f"ed:rollhistory:{classroom_id}:0" if history else back}
            roster = _roll_roster(session, data)
            if not roster:
                self.say(session, chat_id, "برای این تاریخ دانش‌آموز فعال قابل ویرایش نیست." if history
                         else "این کلاس دانش‌آموز فعال ندارد.")
                return
            data["roster"] = sorted(student.id for student in roster)
            version = _attendance_version(session, data)
            self.set_state(state, mode="education_roll", operation="roll", **data, attendance_version=version,
                           statuses={key: value[0] for key, value in version.items()}, nonce=secrets.token_hex(8))
            self.education_roll_page(session, chat_id, user_id, state, roster, 0)
            return
        if action in ("absences", "referrals"):
            query = select(Attendance).join(Student, Student.id == Attendance.student_id).where(
                Attendance.classroom_id == classroom_id, Attendance.status == "غایب",
            ).order_by(Attendance.session_date.desc(), Attendance.id.desc())
            if not admin:
                query = query.join(Enrollment, (Enrollment.student_id == Student.id) &
                                   (Enrollment.classroom_id == classroom_id))
            if action == "referrals":
                query = query.join(AbsenceFollowup).where(
                    AbsenceFollowup.referred.is_(True), AbsenceFollowup.resolved.is_(False),
                )
            self.education_page(session, chat_id, query, values[1], f"ed:{action}:{classroom_id}",
                                "ارجاع‌های حل‌نشده" if action == "referrals" else "غیبت‌های کلاس",
                                lambda item: (f"{item.jalali_date} | {session.get(Student, item.student_id).full_name}",
                                              f"ed:absenceview:{classroom_id}:{item.id}"),
                                [("بازگشت", back)], scope)
            return
        attendance = session.get(Attendance, values[1])
        if attendance is None or attendance.classroom_id != classroom_id or attendance.status != "غایب" or (
                not admin and not class_member(session, classroom_id, attendance.student_id)):
            self.say(session, chat_id, "این غیبت در کلاس قابل دسترسی نیست.")
            return
        student = session.get(Student, attendance.student_id)
        record = session.get(AbsenceFollowup, attendance.id)
        source = f"ed:absenceview:{classroom_id}:{attendance.id}"
        if action == "followup" and not admin and not student.active:
            self.say(session, chat_id, "سوابق دانش‌آموز غیرفعال فقط برای مشاهده در دسترس است.")
            return
        if action == "followup":
            self.education_form(session, chat_id, state, "followup",
                                "علت غیبت را بنویسید.\n"
                                "اگر علت مشخص نیست، «نامشخص» وارد کنید. فقط اطلاعات لازم برای پیگیری آموزشی را بنویسید.",
                                classroom_id=classroom_id, attendance_id=attendance.id)
        elif action == "resolve":
            if not admin or record is None or not record.referred or record.resolved:
                self.say(session, chat_id, "بستن پیگیری قبلی فقط برای ادمین امکان‌پذیر است.")
                return
            self.education_preview(session, chat_id, state, "resolve", "پیگیری قبلی به‌عنوان رسیدگی‌شده بسته شود؟",
                                   source, classroom_id=classroom_id, attendance_id=attendance.id)
        else:
            rows = [[("ثبت علت غیبت", f"ed:followup:{classroom_id}:{attendance.id}")]] if admin or student.active else []
            if admin and record and record.referred and not record.resolved:
                rows.append([("✅ بستن پیگیری قبلی", f"ed:resolve:{classroom_id}:{attendance.id}")])
            status = "رسیدگی‌شده" if record and record.resolved else "پیگیری قبلی باز" if record and record.referred else "—"
            detail_scope = (user_id, classroom_id, "attendance", 0 if admin else student.id)
            self.education_say(session, chat_id, f"{student.full_name} | {attendance.jalali_date}"
                               f"\nعلت: {record.reason if record else 'ثبت نشده'}\nوضعیت: {status}",
                               rows + [[("بازگشت", back)]], detail_scope)

    def education_roll_page(self, session, chat_id, user_id, state, roster, page):
        data = state.data
        nonce, statuses = data["nonce"], data["statuses"]
        start = page * ROLL_SIZE
        if start >= len(roster):
            return
        rows = []
        lines = []
        for index, student in enumerate(roster[start:start + ROLL_SIZE], start=start + 1):
            current = statuses.get(str(student.id), "انتخاب نشده")
            lines.append(f"{index}. {student.full_name} — {current}")
            rows.append([(f"{index}. {student.full_name}", "ed:rollname")] + [
                (f"{'✅ ' if current == status else ''}{status}", f"ed:rollmark:{nonce}:{student.id}:{page}:{choice}")
                for choice, status in enumerate(("حاضر", "غایب"))
            ])
        nav = []
        if page:
            nav.append(("قبلی", f"ed:rollpage:{nonce}:{page - 1}"))
        if start + ROLL_SIZE < len(roster):
            nav.append(("مابقی اسامی", f"ed:rollpage:{nonce}:{page + 1}"))
        if nav:
            rows.append(nav)
        rows.append([("مرور", f"ed:rollreview:{nonce}"), ("لغو", f"ed:cancel:{nonce}")])
        from .education import jalali_day

        jalali = jalali_day(date.fromisoformat(data["session_date"]))
        self.education_say(session, chat_id, f"حضور و غیاب {jalali} | {len(statuses)} از {len(roster)}"
                           "\nوضعیت هر نفر را با دکمه‌های کنار نامش انتخاب کنید.\n" + "\n".join(lines), rows,
                           (user_id, data["classroom_id"], "attendance", 0))

    def education_roll_action(self, session, chat_id, user_id, state, action, args):
        data = state.data
        if "history" not in data:
            self.set_state(state)
            self.say(session, chat_id, "این فهرست قدیمی است؛ ثبت حضور و غیاب را دوباره شروع کنید.")
            return
        roster = _roll_roster(session, data)
        if sorted(student.id for student in roster) != data["roster"]:
            self.set_state(state)
            self.say(session, chat_id, "فهرست اعضا تغییر کرده است؛ ثبت را دوباره شروع کنید.")
            return
        statuses = dict(data["statuses"])
        if action == "rolledit" and not args:
            self.set_state(state, **{**data, "mode": "education_roll", "nonce": secrets.token_hex(8)})
            self.education_roll_page(session, chat_id, user_id, state, roster, 0)
            return
        if action == "rollreview" and not args:
            if len(statuses) != len(roster):
                index = next(index for index, student in enumerate(roster) if str(student.id) not in statuses)
                self.say(session, chat_id, "پیش از مرور، وضعیت همهٔ دانش‌آموزان را انتخاب کنید.")
                self.education_roll_page(session, chat_id, user_id, state, roster, index // ROLL_SIZE)
                return
            from .education import jalali_day

            groups = {status: [student.full_name for student in roster if statuses[str(student.id)] == status]
                      for status in ("حاضر", "غایب")}
            summary = "\n\n".join(f"{status} ({len(names)}):\n" + ("\n".join(names) or "—") for status, names in groups.items())
            self.education_preview(session, chat_id, state, "roll",
                                   f"مرور حضور و غیاب {jalali_day(date.fromisoformat(data['session_date']))}\n\n{summary}",
                                   data["back"], label="تأیید نهایی", edit=("ویرایش حاضرین و غایبین", "ed:rolledit"),
                                   classroom_id=data["classroom_id"], history=data.get("history", False),
                                   session_date=data["session_date"], roster=data["roster"], statuses=statuses,
                                   attendance_version=data["attendance_version"])
            return
        if action not in ("rollmark", "rollpage"):
            return
        values = identifiers(args, ID_MAX, ID_MAX, 1) if action == "rollmark" else identifiers(args, ID_MAX)
        if values is None:
            return
        page = values[1] if action == "rollmark" else values[0]
        if page * ROLL_SIZE >= len(roster):
            return
        if action == "rollmark":
            student_id = values[0]
            if student_id not in {student.id for student in roster[page * ROLL_SIZE:(page + 1) * ROLL_SIZE]}:
                return
            statuses[str(student_id)] = ("حاضر", "غایب")[values[2]]
        self.set_state(state, **{**data, "statuses": statuses})
        self.education_roll_page(session, chat_id, user_id, state, roster, page)

    def education_followup_form(self, session, chat_id, state, data, text):
        if not 1 <= len(text) <= 600 or excel.INVALID_XLSX_TEXT.search(text):
            self.say(session, chat_id, "علت غیبت را در حداکثر ۶۰۰ نویسه بفرستید.")
            return
        classroom_id, attendance_id = data["classroom_id"], data["attendance_id"]
        self.education_preview(session, chat_id, state, "followup", f"علت: {text}\nثبت شود؟",
                               f"ed:absenceview:{classroom_id}:{attendance_id}", classroom_id=classroom_id,
                               attendance_id=attendance_id, reason=text, referred=False)

    def education_attendance_commit(self, session, chat_id, user_id, data):
        classroom_id = data["classroom_id"]
        if data["operation"] == "roll":
            roster = _roll_roster(session, data)
            if sorted(student.id for student in roster) != data["roster"] or _attendance_version(session, data) != data["attendance_version"]:
                self.say(session, chat_id, "فهرست اعضا یا سوابق حضور تغییر کرده؛ دوباره وضعیت‌ها را ثبت کنید.")
                return False
            apply_import(session, {"kind": "attendance", "classroom_id": classroom_id, "session_date": data["session_date"],
                         "rows": [{"national_id": student.national_id, "name": student.full_name,
                                   "status": data["statuses"][str(student.id)]} for student in roster]})
            return True
        admin = is_admin(session, user_id, self.config.admin_id)
        attendance = session.get(Attendance, data["attendance_id"])
        if attendance is None or attendance.classroom_id != classroom_id or attendance.status != "غایب" or (
                not admin and active_member(session, classroom_id, attendance.student_id) is None):
            self.say(session, chat_id, "غیبت موردنظر دیگر قابل پیگیری نیست.")
            return False
        record = session.get(AbsenceFollowup, attendance.id)
        if data["operation"] == "resolve":
            if not admin or record is None or not record.referred or record.resolved:
                self.say(session, chat_id, "پیگیری قابل بستن نیست.")
                return False
            record.resolved = True
            return True
        if record is None:
            session.add(AbsenceFollowup(attendance_id=attendance.id, reason=data["reason"], actor_id=user_id,
                                        referred=data["referred"]))
        else:
            record.reason = data["reason"]
            record.actor_id = user_id
        return True
