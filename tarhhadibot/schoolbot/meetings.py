import base64
import re
import secrets
from datetime import datetime, timedelta, timezone
from io import BytesIO
from zoneinfo import ZoneInfo

import jdatetime
from openpyxl import Workbook
from sqlalchemy import delete, literal, or_, select, union_all
from sqlalchemy.orm import joinedload

from . import excel
from .api import BaleError
from .education_models import GuardianAccount, GuardianLink
from .features import enabled
from .models import Classroom, Meeting, MeetingInvite, Outbox, Student, utcnow
from .parent_meeting_models import MentorMeeting, ParentMeeting
from .service import members


TEHRAN = ZoneInfo("Asia/Tehran")
DAYS = ("دوشنبه", "سه‌شنبه", "چهارشنبه", "پنجشنبه", "جمعه", "شنبه", "یکشنبه")
RESPONSES = {"yes": "با اشتیاق میام", "no": "متاسفانه نمی‌توانم", None: "بدون پاسخ"}
PAGE_SIZE = 8


def utc(value):
    return value.replace(tzinfo=timezone.utc) if value.tzinfo is None else value.astimezone(timezone.utc)


def parse_start(text):
    match = re.fullmatch(r"([0-9]{4})/([0-9]{1,2})/([0-9]{1,2})\s+([0-9]{1,2}):([0-9]{2})",
                         excel.normalize(text))
    if not match:
        raise ValueError
    year, month, day, hour, minute = map(int, match.groups())
    return jdatetime.datetime(year, month, day, hour, minute).togregorian().replace(tzinfo=TEHRAN).astimezone(timezone.utc)


def describe(meeting):
    local = utc(meeting.starts_at).astimezone(TEHRAN)
    jalali = jdatetime.date.fromgregorian(date=local.date())
    return (f"موضوع: {meeting.topic}\nکلاس: {meeting.classroom.title}\n"
            f"زمان: {DAYS[local.weekday()]} {jalali:%Y/%m/%d}، ساعت {local:%H:%M}\nمکان: {meeting.location}")


def keyboard(rows):
    return {"inline_keyboard": [[{"text": label, "callback_data": data} for label, data in row] for row in rows]}


def family_students(user_id, chat_id):
    return select(Student.id).where(Student.active.is_(True), or_(
        (Student.bale_user_id == user_id) & (Student.chat_id == chat_id),
        Student.id.in_(select(GuardianLink.student_id).join(GuardianAccount).where(
            GuardianAccount.user_id == user_id, GuardianAccount.chat_id == chat_id)),
    ))


def remove_meeting_outbox(session, *prefixes):
    session.execute(delete(Outbox).where(or_(*(Outbox.dedupe_key.startswith(prefix) for prefix in prefixes))))


def queue_notice(session, meeting, invite, student, kind):
    if not enabled(session, "my_meetings"):
        return
    detail = describe(meeting)
    if kind == "notice":
        registered = jdatetime.date.fromgregorian(date=utc(meeting.created_at).astimezone(TEHRAN).date())
        text = f"📅 در تاریخ {registered:%Y/%m/%d} جلسه‌ای برای شما ثبت شد.\n\n{detail}"
    else:
        heading = {"three": "یادآوری سه روز مانده به جلسه", "one": "یادآوری یک روز مانده به جلسه",
                   "again": "هنوز پاسخی به دعوت ثبت نشده است؛ لطفاً پاسخ دهید."}[kind]
        text = f"🔔 {heading}\n\n{detail}"
    payload = {"chat_id": student.chat_id, "text": text}
    payload["reply_markup"] = meeting_response_buttons(meeting)
    revision = f":{meeting.revision}" if meeting.revision > 1 else ""
    session.add(Outbox(method="sendMessage", payload=payload,
                       dedupe_key=f"meeting:{meeting.id}:{student.id}:{kind}{revision}"))
    if kind != "again":
        setattr(invite, f"{kind}_queued", True)


def schedule_reminders(session, now=None):
    if not all(enabled(session, feature) for feature in ("meetings", "my_meetings")):
        return
    now = now or utcnow()
    schedule_family_notices(session, now)
    invites = session.scalars(select(MeetingInvite).join(MeetingInvite.meeting).join(MeetingInvite.student).where(
        Student.active.is_(True), Student.chat_id.is_not(None), Student.bale_user_id.is_not(None),
        Meeting.starts_at > now, Meeting.cancelled.is_(False),
        or_(MeetingInvite.notice_queued.is_(False),
            (MeetingInvite.three_queued.is_(False) & (Meeting.starts_at <= now + timedelta(days=3))),
            (MeetingInvite.one_queued.is_(False) & (Meeting.starts_at <= now + timedelta(days=1)))),
    ).options(joinedload(MeetingInvite.meeting).joinedload(Meeting.classroom), joinedload(MeetingInvite.student)))
    for invite in invites:
        meeting = invite.meeting
        if not invite.notice_queued:
            queue_notice(session, meeting, invite, invite.student, "notice")
        remaining = utc(meeting.starts_at) - now
        if remaining <= timedelta(days=1):
            if not invite.one_queued:
                queue_notice(session, meeting, invite, invite.student, "one")
            invite.three_queued = True
        elif remaining <= timedelta(days=3) and not invite.three_queued:
            queue_notice(session, meeting, invite, invite.student, "three")
    pending = session.scalars(select(MeetingInvite).join(MeetingInvite.meeting).join(MeetingInvite.student).where(
        Student.active.is_(True), Student.chat_id.is_not(None), Student.bale_user_id.is_not(None),
        Meeting.starts_at > now, Meeting.starts_at <= now + timedelta(hours=3), Meeting.cancelled.is_(False),
        MeetingInvite.response.is_(None), MeetingInvite.notice_queued.is_(True),
    ).options(joinedload(MeetingInvite.meeting).joinedload(Meeting.classroom), joinedload(MeetingInvite.student)))
    for invite in pending:
        meeting = invite.meeting
        revision = f":{meeting.revision}" if meeting.revision > 1 else ""
        initial = session.scalar(select(Outbox).where(
            Outbox.dedupe_key == f"meeting:{meeting.id}:{invite.student_id}:notice{revision}",
        ))
        if initial is not None and utc(initial.created_at) > now - timedelta(minutes=30):
            continue
        key = f"meeting:{meeting.id}:{invite.student_id}:again{revision}"
        if session.scalar(select(Outbox.id).where(Outbox.dedupe_key == key)) is None:
            queue_notice(session, meeting, invite, invite.student, "again")


def schedule_family_notices(session, now, meeting_ids=None):
    query = select(MeetingInvite, GuardianAccount).join(MeetingInvite.meeting).join(MeetingInvite.student).join(
        GuardianLink, GuardianLink.student_id == Student.id,
    ).join(GuardianAccount, GuardianAccount.user_id == GuardianLink.guardian_id).where(
        Meeting.starts_at > now, Meeting.cancelled.is_(False), Student.active.is_(True),
        GuardianAccount.chat_id.is_not(None),
        or_(Student.chat_id.is_(None), Student.chat_id != GuardianAccount.chat_id),
    ).options(joinedload(MeetingInvite.meeting).joinedload(Meeting.classroom), joinedload(MeetingInvite.student))
    if meeting_ids is not None:
        query = query.where(MeetingInvite.meeting_id.in_(meeting_ids))
    for invite, guardian in session.execute(query):
        meeting = invite.meeting
        remaining = utc(meeting.starts_at) - now
        stages = [("notice", "📅 دعوت به جلسه")]
        if remaining <= timedelta(days=1):
            stages.append(("one", "🔔 یادآوری یک روز مانده به جلسه"))
        elif remaining <= timedelta(days=3):
            stages.append(("three", "🔔 یادآوری سه روز مانده به جلسه"))
        for stage, heading in stages:
            key = f"familymeeting:{meeting.id}:{invite.student_id}:{guardian.user_id}:{meeting.revision}:{stage}"
            if session.scalar(select(Outbox.id).where(Outbox.dedupe_key == key)) is None:
                session.add(Outbox(method="sendMessage", dedupe_key=key, payload={
                    "chat_id": guardian.chat_id, "text": f"{heading}\nدانش‌آموز: {invite.student.full_name}\n\n{describe(meeting)}",
                    "reply_markup": family_response_buttons(invite),
                }))


def valid_family_delivery(session, message, now):
    _, meeting_id, student_id, guardian_id, revision, stage = message.dedupe_key.split(":")
    invite = session.get(MeetingInvite, (int(meeting_id), int(student_id)))
    return bool(invite and enabled(session, "meetings") and enabled(session, "my_meetings")
                and not invite.meeting.cancelled and invite.meeting.revision == int(revision)
                and now < utc(invite.meeting.starts_at) - (timedelta(days=1) if stage == "three" else timedelta())
                and session.scalar(family_students(int(guardian_id), message.payload.get("chat_id")).where(
                    Student.id == int(student_id))) is not None)


def valid_delivery(session, message, now):
    _, meeting_id, student_id, kind, *revision = message.dedupe_key.split(":")
    student = session.get(Student, int(student_id))
    meeting = session.get(Meeting, int(meeting_id))
    if not (enabled(session, "meetings") and enabled(session, "my_meetings")
            and student and student.active and student.bale_user_id is not None
            and student.chat_id == message.payload.get("chat_id") and meeting and not meeting.cancelled
            and meeting.revision == (int(revision[0]) if revision else 1)):
        return False
    invite = session.get(MeetingInvite, (meeting.id, student.id))
    if invite is None or (kind == "again" and invite.response is not None):
        return False
    expiry = utc(meeting.starts_at) - (timedelta(days=1) if kind == "three" else timedelta())
    return now < expiry


def meeting_response_buttons(meeting):
    return keyboard([[(RESPONSES[choice], f"mr:{meeting.id}:{meeting.revision}:{choice}") for choice in ("yes", "no")]])


def family_response_buttons(invite):
    if invite.response is not None:
        return keyboard([[("ویرایش پاسخ", f"my:edit:{invite.meeting_id}:{invite.student_id}")]])
    return keyboard([[(RESPONSES[choice], f"my:r:{invite.meeting_id}:{invite.student_id}:{invite.meeting.revision}:{choice}")
                      for choice in ("yes", "no")]])


def unanswered_invitation(session, user_id, chat_id):
    from .parent_meetings import unanswered_parent_invitation

    if not enabled(session, "meetings"):
        return None
    if enabled(session, "my_meetings"):
        invites = session.scalars(select(MeetingInvite).join(Meeting).where(
            Meeting.starts_at > utcnow(), Meeting.cancelled.is_(False), MeetingInvite.response.is_(None),
            MeetingInvite.student_id.in_(family_students(user_id, chat_id)),
        ).order_by(Meeting.starts_at, Meeting.id, MeetingInvite.student_id))
        for invite in invites:
            meeting = invite.meeting
            keys = [f"familymeeting:{meeting.id}:{invite.student_id}:{user_id}:{meeting.revision}:{stage}"
                    for stage in ("notice", "three", "one")]
            if invite.student.bale_user_id == user_id and invite.student.chat_id == chat_id:
                revision = f":{meeting.revision}" if meeting.revision > 1 else ""
                keys.extend(f"meeting:{meeting.id}:{invite.student_id}:{stage}{revision}"
                            for stage in ("notice", "three", "one", "again"))
            delivered = session.scalar(select(Outbox.id).where(Outbox.dedupe_key.in_(keys), Outbox.status == "sent", or_(
                Outbox.payload["chat_id"].as_integer() == chat_id, Outbox.payload["chat_id"].as_integer().is_(None),
            )).limit(1))
            if delivered is not None:
                return f"my:view:{meeting.id}:{invite.student_id}"
    return unanswered_parent_invitation(session, user_id, chat_id)


def response_workbook(session, meeting):
    from .parent_meetings import local_time

    book = Workbook()
    book.remove(book.active)
    sheets = {}
    for response, title in RESPONSES.items():
        sheet = sheets[response] = book.create_sheet(title)
        sheet.sheet_view.rightToLeft = True
        sheet.append(["کد ملی", "نام و نام خانوادگی", "کلاس", "موضوع", "پاسخ", "علت عدم حضور", "زمان شمسی (تهران)"])
        sheet.freeze_panes = "A2"
        for column in "ABCDEFG":
            sheet.column_dimensions[column].width = 28
    for invite in session.scalars(select(MeetingInvite).join(Student).where(
            MeetingInvite.meeting_id == meeting.id).order_by(Student.full_name, Student.id)
            .options(joinedload(MeetingInvite.student))):
        sheet = sheets[invite.response]
        sheet.append([invite.student.national_id, invite.student.full_name, meeting.classroom.title,
                      meeting.topic, RESPONSES[invite.response], invite.response_reason or "", local_time(meeting.starts_at)])
        for cell in sheet[sheet.max_row]:
            cell.data_type = "s"
            cell.number_format = "@"
    for sheet in sheets.values():
        sheet.auto_filter.ref = sheet.dimensions
    result = BytesIO()
    book.save(result)
    return result.getvalue()


class MeetingsMixin:
    def meeting_document(self, session, chat_id, content, name, caption):
        self.queue(session, "sendDocument", {"chat_id": chat_id, "caption": caption,
                   "_file": {"name": name, "content": base64.b64encode(content).decode("ascii")}})

    def meeting_list(self, session, chat_id, page=0, user_id=None):
        from .parent_meetings import linked_meetings, local_time

        admin = user_id is None
        roster = select(Meeting.starts_at, Meeting.id, Meeting.topic, Meeting.cancelled,
                        literal("mt").label("route"), literal(0).label("student_id"))
        parent = select(ParentMeeting.starts_at, ParentMeeting.id, ParentMeeting.topic, ParentMeeting.cancelled,
                        literal("pm"), literal(0)).where(ParentMeeting.id.not_in(select(MentorMeeting.meeting_id)))
        if not admin:
            roster = roster.with_only_columns(*list(roster.selected_columns)[:-1], MeetingInvite.student_id).join(
                MeetingInvite, MeetingInvite.meeting_id == Meeting.id,
            ).where(MeetingInvite.student_id.in_(family_students(user_id, chat_id)), Meeting.cancelled.is_(False))
            guardian = session.get(GuardianAccount, user_id)
            parent = parent.where(ParentMeeting.id.in_(linked_meetings(user_id)) if guardian and guardian.chat_id == chat_id else False)
        combined = union_all(roster, parent).subquery()
        items = list(session.execute(select(combined).order_by(combined.c.starts_at.desc(), combined.c.route,
                     combined.c.id.desc(), combined.c.student_id).offset(page * PAGE_SIZE).limit(PAGE_SIZE + 1)))
        rows = [[("➕ ثبت جلسه والدین و دانش‌آموزان", "mt:classes:0")],
                [("📅 جلسات مربیان", "mm:list:0")]] if admin else []
        prefix = "mt:list" if admin else "my:page"
        for starts_at, meeting_id, topic, cancelled, route, student_id in items[:PAGE_SIZE]:
            label = f"{'لغوشده | ' if cancelled else ''}{topic[:31]} | {local_time(starts_at)}"
            if not admin and student_id:
                label = f"{session.get(Student, student_id).full_name[:20]} | {label}"
            callback = f"{route}:view:{meeting_id}" if admin else (
                f"my:view:{meeting_id}:{student_id}" if student_id else f"pf:view:{meeting_id}")
            rows.append([(label, callback)])
        nav = []
        if page:
            nav.append(("قبلی", f"{prefix}:{page - 1}"))
        if len(items) > PAGE_SIZE:
            nav.append(("بعدی", f"{prefix}:{page + 1}"))
        if nav:
            rows.append(nav)
        text = "جلسات والدین و دانش‌آموزان" if items else "جلسه‌ای برای نمایش نیست."
        self.say(session, chat_id, text, keyboard(rows) if rows else None)

    def meeting_edit_prompt(self, session, chat_id, user_id, callback):
        nonce = secrets.token_hex(8)
        self.set_state(self.state(session, user_id), mode="rsvp_edit", callback=callback, nonce=nonce)
        self.say(session, chat_id, "پاسخ جدید را انتخاب کنید. پاسخ قبلی تا ثبت پاسخ جدید معتبر است.",
                 keyboard([[(RESPONSES[choice], f"me:{nonce}:{choice}") for choice in ("yes", "no")]]))

    def meeting_edit_choice(self, session, chat_id, user_id, state, data):
        match = re.fullmatch(r"me:([0-9a-f]{16}):(yes|no)", data)
        if not match or state.data.get("mode") != "rsvp_edit" or match[1] != state.data.get("nonce"):
            self.say(session, chat_id, "برای تغییر پاسخ، دوباره «ویرایش پاسخ» را بزنید.")
            return
        callback = f"{state.data['callback']}:{match[2]}"
        self.set_state(state)
        if callback.startswith("my:"):
            self.registered_participant(session, chat_id, user_id, callback, editing=True)
        else:
            self.parent_meeting_participant(session, chat_id, user_id, callback, editing=True)

    def registered_participant(self, session, chat_id, user_id, data, *, editing=False):
        if not self.allow(session, chat_id, ["meetings", "my_meetings"]):
            return
        page = re.fullmatch(r"my:page:([0-9]{1,9})", data)
        if page:
            self.meeting_list(session, chat_id, int(page[1]), user_id)
            return
        family = re.fullmatch(r"my:(view|edit|r):([0-9]{1,9}):([0-9]{1,9})(?::([0-9]{1,9}):(yes|no))?", data)
        if family:
            action, meeting_id, student_id, revision, choice = family.groups()
            student_id = session.scalar(family_students(user_id, chat_id).where(Student.id == int(student_id)))
        else:
            answer = re.fullmatch(r"mr:([0-9]{1,9}):(?:([0-9]{1,9}):)?(yes|no)", data)
            view = re.fullmatch(r"my:view:([0-9]{1,9})", data)
            if not (answer or view):
                return
            student_id = session.scalar(select(Student.id).where(Student.active.is_(True),
                                        Student.bale_user_id == user_id, Student.chat_id == chat_id))
            action, meeting_id = ("r" if answer else "view"), (answer or view)[1]
            revision, choice = (answer[2] or "1", answer[3]) if answer else (None, None)
        invite = session.get(MeetingInvite, (int(meeting_id), student_id), with_for_update=True) if student_id else None
        if invite is None or invite.meeting.cancelled:
            self.say(session, chat_id, "این دعوت دیگر در دسترس نیست.")
            return
        meeting = invite.meeting
        now = utcnow()
        if action == "view":
            self.say(session, chat_id, f"دانش‌آموز: {invite.student.full_name}\n{describe(meeting)}"
                     f"\nپاسخ خانواده: {RESPONSES[invite.response]}",
                     family_response_buttons(invite) if utc(meeting.starts_at) > now else None)
            return
        if utc(meeting.starts_at) <= now:
            self.say(session, chat_id, "زمان پاسخ به این دعوت به پایان رسیده است.")
            return
        if action == "edit":
            if invite.response is not None:
                self.meeting_edit_prompt(session, chat_id, user_id, f"my:r:{meeting.id}:{student_id}:{meeting.revision}")
            return
        if revision is None or int(revision) != meeting.revision:
            self.say(session, chat_id, "زمان یا اطلاعات جلسه تغییر کرده؛ از دعوت جدید پاسخ دهید.")
            return
        if invite.response is not None and not editing:
            self.say(session, chat_id, f"پاسخ قبلاً ثبت شده: {RESPONSES[invite.response]}", family_response_buttons(invite))
            return
        if choice == "no":
            self.set_state(self.state(session, user_id), mode="rsvp_reason", target="student",
                           meeting_id=meeting.id, revision=meeting.revision, student_id=student_id, editing=editing)
            self.say(session, chat_id, "لطفاً علت عدم حضور را بنویسید؛ تا دلیل ثبت نشود پاسخ شما نهایی نیست.")
            return
        self.set_state(self.state(session, user_id))
        invite.response, invite.response_reason, invite.responded_at = "yes", None, now
        self.say(session, chat_id, f"✅ پاسخ شما ثبت شد: {RESPONSES['yes']}", family_response_buttons(invite))

    def meeting_reason(self, session, chat_id, user_id, state, text):
        data = state.data
        required = ["meetings"] if data["target"] == "mf" else ["meetings", "my_meetings"]
        if not self.allow(session, chat_id, required):
            self.set_state(state)
            return
        if (not 2 <= len(text) <= 600 or text.startswith("/") or text in ("لغو", "منوی اصلی")
                or excel.INVALID_XLSX_TEXT.search(text)):
            self.say(session, chat_id, "علت عدم حضور را در ۲ تا ۶۰۰ نویسه بنویسید.")
            return
        if data["target"] != "student":
            self.parent_meeting_reason(session, chat_id, user_id, state, text)
            return
        if "student_id" in data:
            student_id = session.scalar(family_students(user_id, chat_id).where(Student.id == data["student_id"]))
        else:
            student_id = session.scalar(select(Student.id).where(Student.bale_user_id == user_id, Student.chat_id == chat_id,
                                                                 Student.active.is_(True)))
        invite = session.get(MeetingInvite, (data["meeting_id"], student_id), with_for_update=True) if student_id else None
        self.set_state(state)
        if (invite is None or invite.meeting.cancelled or invite.meeting.revision != data["revision"]
                or utc(invite.meeting.starts_at) <= utcnow()):
            self.say(session, chat_id, "این دعوت دیگر در دسترس نیست.")
            return
        if invite.response is not None and not data.get("editing"):
            self.say(session, chat_id, f"پاسخ قبلاً ثبت شده: {RESPONSES[invite.response]}", family_response_buttons(invite))
            return
        invite.response, invite.response_reason, invite.responded_at = "no", text, utcnow()
        self.say(session, chat_id, "✅ پاسخ و علت عدم حضور ثبت شد.", family_response_buttons(invite))

    def meeting_preview(self, session, chat_id, state, audience, slots=None):
        from .parent_meetings import local_time

        draft = state.data["draft"]
        codes = list(slots) if slots is not None else None
        roster = self.meeting_roster(session, draft["classroom_id"], codes)
        nonce = secrets.token_hex(8)
        page = state.data.get("manual_page", 0)
        self.set_state(state, mode="meeting_confirm", draft=draft, audience=audience, codes=codes, nonce=nonce, slots=slots,
                       manual_page=page)
        rows = [[("تأیید و ارسال", f"mt:save:{nonce}"), ("لغو", "cancel")]]
        if slots is None:
            proposed = Meeting(classroom=session.get(Classroom, draft["classroom_id"]), topic=draft["topic"],
                               location=draft["location"], starts_at=datetime.fromisoformat(draft["starts_at"]))
            heading = describe(proposed)
        else:
            heading = f"موضوع: {draft['topic']}\nمکان: {draft['location']}\nتعداد زمان‌های جداگانه: {len(set(slots.values()))}"
            included = "\n".join(f"• {student.full_name} — {local_time(datetime.fromisoformat(slots[student.national_id]))}"
                                 for student in roster)
            skipped = [student.full_name for student in members(session, draft["classroom_id"])
                       if student.national_id not in slots]
            heading += f"\n\nبرای این افراد نوبت ثبت می‌شود ({len(roster)} نفر):\n{included}"
            heading += f"\n\nبرای این افراد نوبت ثبت نمی‌شود ({len(skipped)} نفر):\n" + (
                "\n".join(f"• {name}" for name in skipped) if skipped else "هیچ‌کس")
            if audience == "manual":
                rows.append([("بازگشت به فهرست و ویرایش نوبت‌ها", f"mt:manual:{page}")])
        linked = sum(student.chat_id is not None and student.bale_user_id is not None for student in roster)
        self.say(session, chat_id, f"{heading}\n\nدعوت‌شده: {len(roster)} نفر | دانش‌آموز متصل به بله: {linked} نفر",
                 keyboard(rows))

    def meeting_manual_list(self, session, chat_id, state, page, slots=None):
        from .parent_meetings import local_time

        draft = state.data["draft"]
        roster = self.meeting_roster(session, draft["classroom_id"], None)
        if slots is None:
            slots = state.data.get("slots") or {}
        slots = {student.national_id: slots[student.national_id] for student in roster if student.national_id in slots}
        page = min(page, (len(roster) - 1) // PAGE_SIZE)
        self.set_state(state, mode="meeting_manual", draft=draft, slots=slots, manual_page=page)
        rows = []
        for student in roster[page * PAGE_SIZE:(page + 1) * PAGE_SIZE]:
            start = slots.get(student.national_id)
            label = student.full_name[:40]
            if start:
                label = f"✅ {label} | {local_time(datetime.fromisoformat(start))}"
            rows.append([(label, f"mt:person:{student.id}")])
        nav = []
        if page:
            nav.append(("قبلی", f"mt:manual:{page - 1}"))
        if len(roster) > (page + 1) * PAGE_SIZE:
            nav.append(("بعدی", f"mt:manual:{page + 1}"))
        if nav:
            rows.append(nav)
        if slots:
            rows.append([("پیش‌نمایش و تأیید", "mt:preview:0")])
        rows.append([("لغو", "cancel")])
        self.say(session, chat_id, f"ثبت دستی نوبت | {len(slots)} نفر زمان‌بندی شده‌اند.\n"
                 "روی اسم دانش‌آموز بزنید تا تاریخ و ساعت نوبتش را وارد یا ویرایش کنید.", keyboard(rows))

    @staticmethod
    def meeting_roster(session, classroom_id, codes):
        roster = members(session, classroom_id)
        if codes is not None:
            required = set(codes)
            roster = [student for student in roster if student.national_id in required]
            missing = len(required) - len(roster)
            if missing:
                raise ValueError(f"{missing} کد ملی مربوط به اعضای فعال این کلاس نیست.")
        if not roster:
            raise ValueError("هیچ عضو فعالی برای دعوت وجود ندارد.")
        return roster

    def meeting_admin_callback(self, session, chat_id, user_id, state, data):
        if not self.allow(session, chat_id, ["meetings"]):
            return
        match = re.fullmatch(r"mt:([a-z]+):([0-9a-f]{1,18})", data)
        if not match:
            return
        action, value = match.groups()
        if action in ("list", "classes", "choose", "view", "export", "edit", "delete", "purge", "manual", "person") and not value.isdigit():
            return
        if action in ("list", "classes", "manual") and len(value) > 9:
            return
        mode = state.data.get("mode")
        if action == "list":
            self.set_state(state)
            self.meeting_list(session, chat_id, int(value))
        elif action == "classes":
            self.set_state(state)
            page = int(value)
            classes = list(session.scalars(select(Classroom).order_by(Classroom.title, Classroom.id)
                                           .offset(page * PAGE_SIZE).limit(PAGE_SIZE + 1)))
            rows = [[(room.title[:62], f"mt:choose:{room.id}")] for room in classes[:PAGE_SIZE]]
            if page:
                rows.append([("قبلی", f"mt:classes:{page - 1}")])
            if len(classes) > PAGE_SIZE:
                rows.append([("بعدی", f"mt:classes:{page + 1}")])
            rows.append([("بازگشت", "mt:list:0")])
            self.say(session, chat_id, "کلاس جلسه را انتخاب کنید." if classes else "کلاسی یافت نشد.", keyboard(rows))
        elif action == "choose":
            if not session.get(Classroom, int(value)):
                self.say(session, chat_id, "کلاس یافت نشد.")
                return
            self.set_state(state, mode="meeting_topic", draft={"classroom_id": int(value)})
            self.say(session, chat_id, "موضوع جلسه را بفرستید (حداکثر ۲۰۰ نویسه).")
        elif action == "audience" and ((mode == "meeting_audience" and value == "a")
                                       or (mode in ("meeting_audience", "meeting_time") and value in ("e", "d"))):
            draft = state.data["draft"]
            try:
                if value == "a":
                    self.meeting_preview(session, chat_id, state, "class")
                elif value == "d":
                    self.meeting_manual_list(session, chat_id, state, 0, {})
                elif self.allow(session, chat_id, ["excel"]):
                    roster = self.meeting_roster(session, draft["classroom_id"], None)
                    rows = [(excel.INVALID_XLSX_TEXT.sub("", student.full_name), student.national_id, None, None) for student in roster]
                    self.meeting_document(session, chat_id, excel.workbook("meeting_slots", rows, classroom_id=draft["classroom_id"]),
                                          "meeting-invite-template.xlsx", "تاریخ شمسی و ساعت تهران را جلوی افراد منتخب بنویسید (مثال: ۱۴۰۵/۱۰/۱۵ و ۱۷:۳۰). ردیف‌های بدون تاریخ یا ساعت ثبت نمی‌شوند. نام و کد ملی را تغییر ندهید.")
                    self.set_state(state, mode="meeting_upload", draft=draft)
            except ValueError as error:
                self.say(session, chat_id, str(error))
        elif action in ("manual", "person", "drop", "preview") and (mode in ("meeting_manual", "meeting_manual_time")
                or (mode == "meeting_confirm" and state.data.get("audience") == "manual")):
            from .parent_meetings import time_prompt

            pending = state.data
            page, slots, draft = pending["manual_page"], pending["slots"], pending["draft"]
            try:
                if action == "manual":
                    self.meeting_manual_list(session, chat_id, state, int(value))
                elif action == "person" and mode == "meeting_manual":
                    roster = self.meeting_roster(session, draft["classroom_id"], None)
                    student = next((item for item in roster if item.id == int(value)), None)
                    if student is None:
                        raise ValueError("دانش‌آموز عضو فعال این کلاس نیست.")
                    rows = [[("بازگشت به فهرست", f"mt:manual:{page}")]]
                    if student.national_id in slots:
                        rows.append([("حذف نوبت از پیش‌نویس", f"mt:drop:{student.id}")])
                    self.set_state(state, **{**pending, "mode": "meeting_manual_time", "student_id": student.id})
                    self.say(session, chat_id, f"زمان نوبت «{student.full_name}» را بفرستید.\n" + time_prompt(), keyboard(rows))
                elif action == "drop" and mode == "meeting_manual_time" and value == str(pending["student_id"]):
                    student = session.get(Student, pending["student_id"])
                    if student is not None:
                        slots = {code: start for code, start in slots.items() if code != student.national_id}
                    self.meeting_manual_list(session, chat_id, state, page, slots)
                elif action == "preview" and mode == "meeting_manual" and value == "0" and slots:
                    self.meeting_preview(session, chat_id, state, "manual", slots)
            except ValueError as error:
                self.say(session, chat_id, str(error), keyboard([[("تازه‌کردن فهرست", f"mt:manual:{page}")]]))
        elif action == "save" and mode == "meeting_confirm" and value == state.data["nonce"]:
            draft, codes = state.data["draft"], state.data["codes"]
            slots = state.data.get("slots")
            if state.data["audience"] == "excel" and not self.allow(session, chat_id, ["excel"]):
                return
            now = utcnow()
            times = set(slots.values()) if slots else {draft["starts_at"]}
            if any(datetime.fromisoformat(start) <= now for start in times):
                self.set_state(state)
                self.say(session, chat_id, "زمان جلسه گذشته است؛ جلسه را دوباره تعریف کنید.")
                return
            try:
                roster = self.meeting_roster(session, draft["classroom_id"], codes)
            except ValueError as error:
                self.say(session, chat_id, str(error))
                return
            meetings = {start: Meeting(**{**draft, "starts_at": datetime.fromisoformat(start)}, created_at=now)
                        for start in sorted(times)}
            session.add_all(meetings.values())
            session.flush()
            queued = 0
            for student in roster:
                meeting = meetings[slots[student.national_id] if slots else draft["starts_at"]]
                invite = MeetingInvite(meeting_id=meeting.id, student_id=student.id)
                session.add(invite)
                if student.chat_id is not None and student.bale_user_id is not None:
                    queue_notice(session, meeting, invite, student, "notice")
                    queued += 1
            if enabled(session, "my_meetings"):
                schedule_family_notices(session, now, [item.id for item in meetings.values()])
            self.audit(session, user_id, "create_meeting", meeting_id=meeting.id, meeting_ids=[item.id for item in meetings.values()], recipients=len(roster),
                       audience=state.data["audience"])
            self.set_state(state)
            rows = [[("همه جلسات", "mt:list:0")]]
            if len(meetings) == 1:
                rows[0].insert(0, ("مشاهده جلسه", f"mt:view:{meeting.id}"))
            self.say(session, chat_id, f"✅ {len(meetings)} نوبت برای {len(roster)} نفر ثبت شد.", keyboard(rows))
        elif action == "change" and mode == "meeting_change_confirm" and value == state.data["nonce"]:
            draft = state.data["draft"]
            self.set_state(state)
            meeting = session.get(Meeting, draft["id"], with_for_update=True)
            if not meeting or meeting.revision != draft["revision"] or (meeting.cancelled and not draft.get("purge")):
                self.say(session, chat_id, "جلسه تغییر کرده یا دیگر در دسترس نیست.")
                return
            if draft.get("purge"):
                session.execute(delete(MeetingInvite).where(MeetingInvite.meeting_id == meeting.id))
                remove_meeting_outbox(session, f"meeting:{meeting.id}:", f"familymeeting:{meeting.id}:")
                session.delete(meeting)
                self.audit(session, user_id, "delete_meeting", meeting_id=meeting.id)
                self.say(session, chat_id, "✅ جلسه برای همیشه حذف شد.", keyboard([[("همه جلسات", "mt:list:0")]]))
                return
            if draft.get("cancelled"):
                meeting.cancelled = True
            else:
                start = datetime.fromisoformat(draft["starts_at"])
                if start <= utcnow():
                    self.say(session, chat_id, "زمان جدید باید در آینده باشد.")
                    return
                meeting.topic, meeting.location, meeting.starts_at = draft["topic"], draft["location"], start
                for invite in session.scalars(select(MeetingInvite).where(MeetingInvite.meeting_id == meeting.id)):
                    invite.notice_queued = invite.three_queued = invite.one_queued = False
                    invite.response = invite.response_reason = invite.responded_at = None
            meeting.revision += 1
            self.audit(session, user_id, "cancel_meeting" if meeting.cancelled else "edit_meeting", meeting_id=meeting.id)
            self.say(session, chat_id, "✅ تغییرات جلسه ثبت شد.")
        elif action in ("view", "export", "edit", "delete", "purge"):
            meeting = session.get(Meeting, int(value))
            if not meeting:
                self.say(session, chat_id, "جلسه یافت نشد.")
            elif action == "view":
                rows = [[("بازگشت", "mt:list:0")]]
                if enabled(session, "excel"):
                    rows.insert(0, [("دریافت اکسل پاسخ‌ها", f"mt:export:{meeting.id}")])
                if not meeting.cancelled:
                    rows.insert(0, [("ویرایش", f"mt:edit:{meeting.id}"), ("لغو جلسه", f"mt:delete:{meeting.id}")])
                rows.insert(0, [("حذف دائمی", f"mt:purge:{meeting.id}")])
                self.say(session, chat_id, describe(meeting) + ("\nلغوشده" if meeting.cancelled else ""), keyboard(rows))
            elif action == "export" and self.allow(session, chat_id, ["excel"]):
                self.meeting_document(session, chat_id, response_workbook(session, meeting),
                                      f"meeting-{meeting.id}-responses.xlsx", "گزارش پاسخ دعوت‌شدگان")
            elif action == "purge":
                self.meeting_change_preview(session, chat_id, state, {"id": meeting.id, "revision": meeting.revision, "purge": True},
                                            "جلسه و تمام پاسخ‌های آن برای همیشه حذف شوند؟ این کار قابل بازگشت نیست.")
            elif action in ("edit", "delete") and not meeting.cancelled:
                draft = {"id": meeting.id, "revision": meeting.revision}
                if action == "delete":
                    self.meeting_change_preview(session, chat_id, state, {**draft, "cancelled": True}, "این جلسه لغو شود؟")
                else:
                    from .parent_meetings import time_prompt

                    self.set_state(state, mode="meeting_change", draft=draft)
                    self.say(session, chat_id, "موضوع، مکان و زمان جدید را در سه خط بفرستید.\n" + time_prompt())
        else:
            self.say(session, chat_id, "این گزینه منقضی شده است؛ دوباره از منوی جلسات اقدام کنید.")

    def meeting_change_preview(self, session, chat_id, state, draft, prompt):
        nonce = secrets.token_hex(8)
        self.set_state(state, mode="meeting_change_confirm", draft=draft, nonce=nonce)
        self.say(session, chat_id, prompt, keyboard([[("تأیید", f"mt:change:{nonce}"), ("لغو", "cancel")]]))

    def meeting_admin_message(self, session, chat_id, state, message, text):
        mode = state.data["mode"]
        draft = dict(state.data["draft"])
        if not self.allow(session, chat_id, ["meetings"] + (["excel"] if mode == "meeting_upload" else [])):
            return
        if mode == "meeting_change":
            from .parent_meetings import time_prompt

            fields = [field.strip() for field in text.splitlines()]
            try:
                if len(fields) != 3 or not all(1 <= len(field) <= 200 and "\0" not in field for field in fields[:2]):
                    raise ValueError
                start = parse_start(fields[2])
                if start <= utcnow():
                    raise ValueError
            except (ValueError, OverflowError):
                self.say(session, chat_id, "سه خط معتبر بفرستید.\n" + time_prompt())
                return
            self.meeting_change_preview(session, chat_id, state,
                                        {**draft, "topic": fields[0], "location": fields[1], "starts_at": start.isoformat()},
                                        f"تغییرات تأیید شود؟\n{fields[0]}\n{fields[1]}\n{fields[2]}")
        elif mode in ("meeting_topic", "meeting_location"):
            if not 1 <= len(text) <= 200:
                self.say(session, chat_id, "متن باید بین ۱ تا ۲۰۰ نویسه باشد.")
                return
            if mode == "meeting_topic":
                draft["topic"] = text
                self.set_state(state, mode="meeting_location", draft=draft)
                self.say(session, chat_id, "مکان جلسه را بفرستید.")
            else:
                draft["location"] = text
                self.set_state(state, mode="meeting_time", draft=draft)
                from .parent_meetings import time_prompt

                rows = [[("ثبت دستی نوبت دانش‌آموزان", "mt:audience:d")]]
                if enabled(session, "excel"):
                    rows.append([("تعیین نوبت هر نفر با اکسل", "mt:audience:e")])
                self.say(session, chat_id, "برای یک زمان مشترکِ کل کلاس، تاریخ و ساعت را بفرستید.\n" + time_prompt(), keyboard(rows))
        elif mode == "meeting_time":
            try:
                start = parse_start(text)
                if start <= utcnow():
                    raise ValueError
            except (ValueError, OverflowError):
                from .parent_meetings import time_prompt

                self.say(session, chat_id, "تاریخ یا ساعت معتبر نیست.\n" + time_prompt())
                return
            draft["starts_at"] = start.isoformat()
            self.set_state(state, mode="meeting_audience", draft=draft)
            rows = [[("کل کلاس", "mt:audience:a")], [("ثبت دستی نوبت دانش‌آموزان", "mt:audience:d")]]
            if enabled(session, "excel"):
                rows.append([("انتخاب افراد با اکسل", "mt:audience:e")])
            self.say(session, chat_id, "دعوت‌شدگان را مشخص کنید.", keyboard(rows))
        elif mode == "meeting_manual_time":
            from .parent_meetings import time_prompt

            try:
                start = parse_start(text)
                if start <= utcnow():
                    raise ValueError
            except (ValueError, OverflowError):
                self.say(session, chat_id, "تاریخ یا ساعت معتبر نیست.\n" + time_prompt())
                return
            pending = state.data
            try:
                roster = self.meeting_roster(session, draft["classroom_id"], None)
                student = next((item for item in roster if item.id == pending["student_id"]), None)
                if student is None:
                    raise ValueError("دانش‌آموز دیگر عضو فعال این کلاس نیست؛ به فهرست برگردید.")
                slots = {**pending["slots"], student.national_id: start.isoformat()}
                self.meeting_manual_list(session, chat_id, state, pending["manual_page"], slots)
            except ValueError as error:
                self.say(session, chat_id, str(error))
        elif mode == "meeting_upload":
            document = message.get("document")
            if not document:
                self.say(session, chat_id, "فایل نمونه تکمیل‌شده با پسوند xlsx را بفرستید.")
                return
            try:
                content = self.api.download(document)
                parsed = excel.parse(content, "meeting_slots", draft["classroom_id"], self.config.max_excel_rows)
                names = {student.national_id: excel.normalize(excel.INVALID_XLSX_TEXT.sub("", student.full_name))
                         for student in self.meeting_roster(session, draft["classroom_id"], None)}
                slots = {}
                now = utcnow()
                for row in parsed["rows"]:
                    code = row["national_id"]
                    if names.get(code) != row["name"]:
                        raise ValueError(f"ردیف {row['row']}: نام و کد ملی را مطابق قالب کلاس نگه دارید.")
                    try:
                        start = parse_start(row["time"])
                        if start <= now:
                            raise ValueError
                    except (ValueError, OverflowError) as error:
                        raise ValueError(f"ردیف {row['row']}: تاریخ شمسی و ساعت آینده را وارد کنید.") from error
                    slots[code] = start.isoformat()
                self.meeting_preview(session, chat_id, state, "excel", slots)
            except BaleError as error:
                if error.code not in (400, 403, 404):
                    raise
                self.say(session, chat_id, "دانلود فایل از بله انجام نشد؛ دوباره ارسال کنید.")
            except ValueError as error:
                self.say(session, chat_id, f"فایل پذیرفته نشد: {error}")
        else:
            self.say(session, chat_id, "برای ادامه دکمهٔ پیام قبلی را بزنید یا «لغو» را انتخاب کنید.")
