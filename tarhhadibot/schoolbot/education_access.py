import re

from sqlalchemy import select

from .education_models import GuardianAccount, GuardianLink, Mentor, MentorClass, FamilyMessage, Homework, HomeworkSubmission
from .features import enabled
from .models import Classroom, Enrollment, Student, RollDelegate, utcnow
from .preferences import is_admin


MENTOR_ADMIN = "👥 مدیریت مربیان"
MENTOR_PANEL = "🎓 پنل آموزشی"
PERMISSIONS = {
    "roster": (1, "فهرست دانش‌آموزان"),
    "reports": (2, "گزارش جلسه"),
    "attendance": (4, "حضور و غیاب و پیگیری"),
    "homework": (8, "تکلیف هفته"),
    "family": (16, "پیام به ولی و شماره تماس"),
    "coins": (32, "ثبت سکه‌های هادی"),
    "consultation": (64, "مشاوره و گزارش نوبت‌ها"),
    "behavior": (128, "ثبت رفتار دانش‌آموز"),
    "early": (256, "ثبت زود رفتن"),
    "plan": (512, "مشاهده گانت‌چارت کلاس"),
    'photos': (1024, 'عکس دانش‌آموزان → مدیریت'),
}

ATTENDANCE_STAFF_BUTTON = "📋 پنل حضور و غیاب"
FULL_ACCESS_LABEL = "همهٔ کلاس‌ها و همهٔ امکانات"
FULL_ACCESS_NOTE = "این گزینه همهٔ مجوزهای مربی را برای کلاس‌های موجود فعال می‌کند؛ کلاس‌های بعدی جداگانه تخصیص می‌یابند."
ALL_MENTOR_PERMISSIONS = sum(bit for bit, _ in PERMISSIONS.values())


def grant_full_mentor_access(session, mentor):
    if mentor.attendance_only:
        return
    assignments = {item.classroom_id: item for item in session.scalars(
        select(MentorClass).where(MentorClass.mentor_id == mentor.user_id)
    )}
    for classroom_id in session.scalars(select(Classroom.id)):
        assignment = assignments.get(classroom_id)
        if assignment is None:
            session.add(MentorClass(mentor_id=mentor.user_id, classroom_id=classroom_id,
                                    permissions=ALL_MENTOR_PERMISSIONS))
        else:
            assignment.permissions |= ALL_MENTOR_PERMISSIONS


def record_mentor_entry(session, user_id):
    mentor = session.get(Mentor, user_id)
    if mentor is not None and mentor.first_login_at is None and mentor_active(session, user_id):
        mentor.first_login_at = utcnow()


def attendance_only(session, user_id):
    mentor = session.get(Mentor, user_id) if user_id is not None else None
    return mentor is not None and mentor.attendance_only


def identifiers(args, *limits):
    if len(args) != len(limits) or any(not re.fullmatch(r"[0-9]{1,19}", arg) for arg in args):
        return None
    ids = tuple(map(int, args))
    return ids if all(value <= limit for value, limit in zip(ids, limits)) else None


ID_MAX = 2**31 - 1
USER_MAX = 2**63 - 1


def mentor_active(session, user_id):
    mentor = session.get(Mentor, user_id)
    return mentor is not None and mentor.active and (not mentor.attendance_only or enabled(session, "attendance_staff"))


def delegated_classes(session, user_id):
    if user_id is None or not enabled(session, "attendance_staff") or not enabled(session, "attendance"):
        return []
    return list(session.scalars(select(RollDelegate.classroom_id).join(Student).where(
        Student.active.is_(True), Student.bale_user_id == user_id, Student.chat_id.is_not(None))))


def delegate_only(session, user_id, classroom_id):
    if classroom_id not in delegated_classes(session, user_id):
        return False
    assignment = session.get(MentorClass, (user_id, classroom_id))
    return not (mentor_active(session, user_id) and assignment and assignment.permissions & PERMISSIONS["attendance"][0])


def class_access(session, owner_id, user_id, classroom_id, feature=None):
    if session.get(Classroom, classroom_id) is None:
        return False
    if is_admin(session, user_id, owner_id):
        return True
    if feature in (None, "attendance") and classroom_id in delegated_classes(session, user_id):
        return True
    if not mentor_active(session, user_id):
        return False
    restricted = attendance_only(session, user_id)
    if restricted and feature not in (None, "attendance", "attendance_phone", "early"):
        return False
    assignment = session.get(MentorClass, (user_id, classroom_id))
    key = "family" if feature == "attendance_phone" else feature
    if (feature == "attendance_phone" or (restricted and key == "early")) and not (
        assignment and assignment.permissions & PERMISSIONS["attendance"][0]
    ):
        return False
    return assignment is not None and (key is None or bool(assignment.permissions & PERMISSIONS[key][0]))


def class_students(classroom_id, *, include_inactive=False):
    query = select(Student).join(Enrollment).where(Enrollment.classroom_id == classroom_id)
    return query if include_inactive else query.where(Student.active.is_(True))


def class_member(session, classroom_id, student_id):
    return session.scalar(class_students(classroom_id, include_inactive=True).where(Student.id == student_id))


def active_member(session, classroom_id, student_id):
    return session.scalar(class_students(classroom_id).where(Student.id == student_id))


def bound_student(session, user_id, chat_id):
    return session.scalar(select(Student).where(
        Student.bale_user_id == user_id, Student.chat_id == chat_id, Student.active.is_(True),
    ))


def family_recipients(session, classroom_id, student_id=None, guardian_id=None):
    recipients = select(GuardianAccount.user_id, GuardianAccount.chat_id).join(GuardianLink).join(
        Student, Student.id == GuardianLink.student_id,
    ).join(Enrollment, Enrollment.student_id == Student.id).where(
        Enrollment.classroom_id == classroom_id, Student.active.is_(True), GuardianAccount.chat_id.is_not(None),
    )
    if student_id is not None:
        recipients = recipients.where(Student.id == student_id)
    if guardian_id is not None:
        recipients = recipients.where(GuardianAccount.user_id == guardian_id)
    return session.execute(recipients.distinct()).all()


def valid_education_delivery(session, message, owner_id):
    parts = message.dedupe_key.split(":")
    chat_id = message.payload.get("chat_id")
    if parts[0] == "edview":
        _, actor_id, classroom_id, feature, student_id, _ = parts
        feature_flags = {"attendance": "attendance", "attendance_phone": "attendance", "behavior": "behavior", "early": "early",
                         "week": "attendance_history", "xlsx": "excel", "plan": "plan"}
        keys = feature.split("+")
        return ("early" not in keys or enabled(session, "attendance")) and all(
            enabled(session, feature_flags[key]) for key in keys if key in feature_flags
        ) and all(
            class_access(session, owner_id, int(actor_id), int(classroom_id), permission or None)
            for permission in keys if permission not in ("week", "xlsx")
        ) and (
            student_id == "0" or class_member(session, int(classroom_id), int(student_id)) is not None
        )
    if parts[0] == "edfamily":
        _, message_id, guardian_id = parts
        sent = session.get(FamilyMessage, int(message_id))
        if sent is None or not class_access(session, owner_id, sent.actor_id, sent.classroom_id, "family"):
            return False
        return (int(guardian_id), chat_id) in family_recipients(
            session, sent.classroom_id, sent.student_id, int(guardian_id),
        )
    _, homework_id, student_id, _ = parts
    homework = session.get(Homework, int(homework_id))
    if homework is None or not enabled(session, "student_homework"):
        return False
    student = active_member(session, homework.classroom_id, int(student_id))
    return (student is not None and student.chat_id == chat_id and student.bale_user_id is not None
            and session.get(HomeworkSubmission, (homework.id, student.id)) is not None)
