from datetime import date, datetime
from zoneinfo import ZoneInfo

import jdatetime
from sqlalchemy import delete, or_, select, update

from . import excel
from .consultation_models import Consultation, ConsultationBooking, ConsultationFamilyClaim
from .education_models import AbsenceFollowup, FamilyMessage, GuardianLink, HomeworkSubmission, StudentObservation
from .models import (
    AbsenceRequest, Attendance, Audit, Classroom, CoinAward, Conversation, Discount, Enrollment, GlobalDiscount,
    Inbox, LoginThrottle, MeetingInvite, Outbox, Student, utcnow,
)

TEHRAN = ZoneInfo("Asia/Tehran")


def absence_reason_valid(text):
    return (isinstance(text, str) and 1 <= len(text.strip()) <= 1000 and any(char.isalnum() for char in text)
            and not text.startswith("/") and not excel.INVALID_XLSX_TEXT.search(text))


def delay_label(seconds):
    minutes, seconds = divmod(seconds, 60)
    hours, minutes = divmod(minutes, 60)
    return f"{hours:02d}:{minutes:02d}:{seconds:02d}"


def attendance_label(attendance):
    return (f"حاضر با تأخیر ({delay_label(attendance.late_seconds)})"
            if attendance.late_seconds is not None else attendance.status)


def members(session, classroom_id, *, include_inactive=False):
    query = select(Student).join(Enrollment).where(Enrollment.classroom_id == classroom_id)
    if not include_inactive:
        query = query.where(Student.active.is_(True))
    return list(session.scalars(
        query.order_by(Student.full_name, Student.id)
    ))


def discount_students(classroom_id):
    query = select(Student).where(Student.active.is_(True))
    if classroom_id is not None:
        query = query.join(Enrollment).where(Enrollment.classroom_id == classroom_id)
    return query.order_by(Student.full_name, Student.id)


def discount_scope(classroom_id):
    if classroom_id is None:
        return GlobalDiscount, {}
    return Discount, {"classroom_id": classroom_id}


def discount_delivery_records(session, student_id, user_id, payload):
    student = session.get(Student, student_id)
    if (student is None or not student.active or student.bale_user_id != user_id
            or student.chat_id != payload["chat_id"]):
        return []
    records = []
    for scope, identifier in payload["_discount_records"]:
        model = Discount if scope == "class" else GlobalDiscount
        record = session.get(model, identifier)
        if (record is None or record.student_id != student_id
                or (scope == "class" and session.get(Enrollment, (record.classroom_id, student_id)) is None)):
            return []
        records.append(record)
    return records


def previously_removed(session, student_id, classroom_id):
    return session.scalar(select(Audit.id).where(
        Audit.action == "remove_enrollment",
        Audit.details["student_id"].as_integer() == student_id,
        Audit.details["classroom_id"].as_integer() == classroom_id,
    ).limit(1)) is not None


def revoke_student_access(session, student):
    student.active = False
    if student.bale_user_id is not None:
        session.execute(delete(Conversation).where(Conversation.user_id == student.bale_user_id))
    if student.chat_id is not None:
        session.execute(update(Outbox).where(
            Outbox.status.in_(("pending", "failed")),
            Outbox.payload["chat_id"].as_integer() == student.chat_id,
        ).values(status="expired", payload={}))


def purge_student(session, student):
    student_id, user_id = student.id, student.bale_user_id
    revoke_student_access(session, student)
    claims = ConsultationFamilyClaim
    bookings = list(session.scalars(select(ConsultationBooking).where(or_(
        ConsultationBooking.slot_id.in_(select(claims.slot_id).where(claims.student_id == student_id)),
        ConsultationBooking.booked_by == user_id if user_id is not None else False,
    ))))
    session.execute(delete(claims).where(claims.student_id == student_id))
    for booking in bookings:
        remaining = select(claims.student_id).where(claims.slot_id == booking.slot_id)
        if booking.booked_by == user_id or session.scalar(remaining.limit(1)) is None:
            session.execute(delete(claims).where(claims.slot_id == booking.slot_id))
            session.delete(booking)
        else:
            classroom_id = session.get(Consultation, booking.consultation_id).classroom_id
            booking.student_names = "، ".join(session.scalars(
                select(Student.full_name).join(Enrollment).where(
                    Enrollment.classroom_id == classroom_id, Student.id.in_(remaining),
                ).order_by(Student.full_name, Student.id)
            ))

    attendance_ids = select(Attendance.id).where(Attendance.student_id == student_id)
    award_ids = {str(value) for value in session.scalars(select(CoinAward.id).where(CoinAward.student_id == student_id))}
    message_ids = {str(value) for value in session.scalars(select(FamilyMessage.id).where(FamilyMessage.student_id == student_id))}
    session.execute(delete(Outbox).where(or_(
        Outbox.dedupe_key.like(f"meeting:%:{student_id}:%"),
        Outbox.dedupe_key.like(f"edview:%:%:%:{student_id}:%"),
        Outbox.dedupe_key.like(f"edfeedback:%:{student_id}:%"),
    )))
    if award_ids or message_ids:
        for notice in session.scalars(select(Outbox).where(or_(
            Outbox.dedupe_key.startswith("coins:"), Outbox.dedupe_key.startswith("edfamily:"),
        ))):
            kind, record_id, _ = notice.dedupe_key.split(":")
            if record_id in (award_ids if kind == "coins" else message_ids):
                session.delete(notice)
    filename = Outbox.payload["_file"]["name"].as_string()
    session.execute(update(Outbox).where(
        Outbox.method == "sendDocument", Outbox.status.in_(("pending", "failed")),
        or_(*(filename.startswith(prefix) for prefix in (
            "students-", "student-removal-", "attendance-", "discounts-", "coins-", "absence_requests_",
            "meeting-", "parent-meeting-", "consultation-", "observations-", "weekly-absences-", "late-attendance-",
        ))),
    ).values(status="expired", payload={}))
    session.execute(delete(AbsenceFollowup).where(AbsenceFollowup.attendance_id.in_(attendance_ids)))
    for model in (Attendance, Discount, GlobalDiscount, AbsenceRequest, CoinAward, MeetingInvite, HomeworkSubmission,
                  FamilyMessage, GuardianLink, Enrollment, StudentObservation):
        session.execute(delete(model).where(model.student_id == student_id))
    session.execute(delete(Audit).where(Audit.details["student_id"].as_integer() == student_id))
    if user_id is not None:
        session.execute(delete(LoginThrottle).where(LoginThrottle.user_id == user_id))
        session.execute(delete(Inbox).where(or_(
            Inbox.payload["message"]["from"]["id"].as_integer() == user_id,
            Inbox.payload["callback_query"]["from"]["id"].as_integer() == user_id,
        )))
        session.execute(delete(Audit).where(Audit.actor_id == user_id, Audit.action.in_(
            ("student_login", "register_absence", "consultation_book"),
        )))
    for conversation in session.scalars(select(Conversation)):
        data = conversation.data
        if (data.get("student_id") == student_id or data.get("national_id") == student.national_id
                or student_id in data.get("roster", ())
                or (data.get("mode") == "coins_batch_confirm" and
                    any(row["student_id"] == student_id for row in data["rows"]))
                or (data.get("mode") == "confirm_import" and
                    any(row.get("national_id") == student.national_id for row in data["pending"]["rows"]))):
            conversation.data = {}
    session.delete(student)


def validate_import(session, pending):
    kind, classroom_id = pending["kind"], pending["classroom_id"]
    if not (kind == "discounts" and classroom_id is None) and (
            classroom_id is None or session.get(Classroom, classroom_id) is None):
        raise ValueError("کلاس انتخاب‌شده وجود ندارد.")
    if kind == "students":
        return
    students = (session.scalars(discount_students(classroom_id)) if kind == "discounts"
                else members(session, classroom_id))
    roster = {student.national_id: student for student in students}
    seen = set()
    for index, row in enumerate(pending["rows"], 2):
        row_number = row.get("row_number", index)
        student = roster.get(row["national_id"])
        if student is None:
            reason = "دانش‌آموز در بات فعال نیست." if classroom_id is None else "دانش‌آموز عضو فعال این کلاس نیست."
            raise ValueError(f"ردیف {row_number}: {reason}")
        name, expected_name = row["name"], student.full_name
        if kind == "discounts":
            name, expected_name = name.strip(), expected_name.strip()
        if name != expected_name:
            raise ValueError(f"ردیف {row_number}: نام با کد ملی در سامانه مطابقت ندارد.")
        if kind == "discounts":
            try:
                excel.validate_discount_code(row["code"])
                excel.validate_discount_description(row["description"])
                key = student.id, row["code"]
                if key in seen:
                    raise ValueError("رکورد تکراری در فایل وجود دارد.")
                seen.add(key)
            except ValueError as error:
                raise ValueError(f"ردیف {row_number}: {error}") from error
    return roster


def apply_discounts(session, pending, roster):
    model, scope = discount_scope(pending["classroom_id"])
    existing = {(item.student_id, item.code): item
                for item in session.scalars(select(model).filter_by(**scope))}
    count = 0
    for row in pending["rows"]:
        student_id = roster[row["national_id"]].id
        item = existing.get((student_id, row["code"]))
        if item is None:
            session.add(model(**scope, student_id=student_id, code=row["code"], description=row["description"]))
        elif item.description != row["description"]:
            item.description = row["description"]
        else:
            continue
        count += 1
    return count


def apply_import(session, pending):
    roster = validate_import(session, pending)
    if pending["kind"] == "discounts":
        return apply_discounts(session, pending, roster)
    classroom_id = pending["classroom_id"]
    count = 0
    for row in pending["rows"]:
        student = session.scalar(select(Student).where(Student.national_id == row["national_id"]))
        if pending["kind"] == "students":
            if student is None:
                student = Student(national_id=row["national_id"], full_name=row["name"], phone="")
                session.add(student)
                session.flush()
            else:
                student.full_name = row["name"]
            if "phone" in row:
                student.phone = row["phone"] or ""
            for key in ("father_phone", "mother_phone", "grade", "school"):
                if key in row:
                    setattr(student, key, row[key])
            if session.get(Enrollment, (classroom_id, student.id)) is None:
                session.add(Enrollment(classroom_id=classroom_id, student_id=student.id))
        elif pending["kind"] == "attendance":
            session_date = date.fromisoformat(pending["session_date"])
            attendance = session.scalar(select(Attendance).where(
                Attendance.classroom_id == classroom_id,
                Attendance.student_id == student.id,
                Attendance.session_date == session_date,
            ).with_for_update())
            if attendance and attendance.status == row["status"]:
                continue
            jalali = jdatetime.date.fromgregorian(date=session_date).strftime("%Y/%m/%d")
            now = utcnow()
            status = row["status"]
            live = now.astimezone(TEHRAN).date() == session_date
            marked_absent = now if live and status == "غایب" else None
            if attendance is None:
                attendance = Attendance(
                    classroom_id=classroom_id, student_id=student.id,
                    session_date=session_date, jalali_date=jalali, status=status,
                    updated_at=now, absence_marked_at=marked_absent,
                )
                session.add(attendance)
            else:
                start = attendance.absence_marked_at or attendance.updated_at
                if start.tzinfo is None:
                    start = start.replace(tzinfo=now.tzinfo)
                late = live and status == "حاضر" and attendance.status == "غایب" and start.astimezone(TEHRAN).date() == session_date
                attendance.late_seconds = max(0, int((now - start).total_seconds())) if late else None
                attendance.absence_marked_at = start if late else marked_absent
                attendance.status = status
                attendance.updated_at = now
            if student.chat_id is not None:
                classroom = session.get(Classroom, classroom_id)
                session.add(Outbox(method="sendMessage", payload={
                    "chat_id": student.chat_id,
                    "text": f"دانش‌آموز گرامی، وضعیت شما برای تاریخ {jalali} ثبت شد: {attendance_label(attendance)}"
                            f"\nکلاس: {classroom.title}" + (
                                f"\nمدت تأخیر (ساعت:دقیقه:ثانیه): {delay_label(attendance.late_seconds)}"
                                if attendance.late_seconds is not None else ""
                            ),
                }))
        count += 1
    return count

# توابع جدید برای مدیریت عدم حضور
def register_absence(session, student_id: int, classroom_id: int, absence_date: date, reason: str | None = None):
    """ثبت یک درخواست عدم حضور جدید در دیتابیس"""
    req = AbsenceRequest(
        student_id=student_id,
        classroom_id=classroom_id,
        absence_date=absence_date,
        reason=reason,
        created_at=utcnow(),
    )
    session.add(req)
    return req

def get_pending_absences(session):
    """دریافت تمام درخواست‌های عدم حضور برای گزارش‌گیری ادمین"""
    return list(session.scalars(
        select(AbsenceRequest)
        .join(Student, AbsenceRequest.student_id == Student.id)
        .join(Classroom, AbsenceRequest.classroom_id == Classroom.id)
        .where(AbsenceRequest.status == "pending")
        .order_by(AbsenceRequest.id.desc())
    ))
