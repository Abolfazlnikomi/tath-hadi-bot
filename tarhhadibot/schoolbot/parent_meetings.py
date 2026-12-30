import secrets
from datetime import datetime, timedelta
from io import BytesIO

import jdatetime
from openpyxl import Workbook
from sqlalchemy import delete, select

from .api import BaleError
from .education_access import ID_MAX, identifiers
from .education_models import GuardianAccount, GuardianLink, Mentor, MentorClass
from .features import enabled
from .meetings import RESPONSES, TEHRAN, keyboard, parse_start, remove_meeting_outbox, utc
from .models import Classroom, Enrollment, Outbox, Student, utcnow
from .parent_meeting_models import (
    MeetingSection, MentorMeeting, MentorMeetingStage, ParentMeeting, ParentMeetingClass, ParentMeetingStage,
)


PARENT_BUTTON = "📅 جلسات والدین"
MENTOR_MEETING_BUTTON = "📅 جلسات مربیان"
PHOTO_LIMIT = 1024 * 1024
STAGES = {"new": "دعوت اولیه", "three": "یادآوری سه روز قبل", "one": "یادآوری یک روز قبل"}
FOLLOWUP_STAGE = "again"
STAGE_LABELS = {**STAGES, FOLLOWUP_STAGE: "پیگیری دعوت بدون پاسخ"}
PAGE_SIZE = 8


def local_time(value):
    return jdatetime.datetime.fromgregorian(datetime=utc(value).astimezone(TEHRAN)).strftime("%Y/%m/%d %H:%M")


def time_prompt():
    now = utcnow()
    return (f"امروز در تهران: {local_time(now)}\n"
            f"زمان آینده را به شمسی بفرستید؛ نمونهٔ فردا در همین ساعت: {local_time(now + timedelta(days=1))}")


def meeting_rooms(session, meeting_id):
    return list(session.scalars(select(Classroom).join(ParentMeetingClass).where(
        ParentMeetingClass.meeting_id == meeting_id,
    ).order_by(Classroom.id)))


def detail(session, meeting, include_classrooms=True):
    text = (f"بخش: {session.get(MeetingSection, meeting.section_id).title}\nموضوع: {meeting.topic}"
            f"\nزمان: {local_time(meeting.starts_at)} (تهران)\nمکان: {meeting.location}")
    if include_classrooms:
        text += "\nکلاس‌ها: " + "، ".join(room.title for room in meeting_rooms(session, meeting.id))
    return text


def eligible_links(meeting_id):
    return select(GuardianLink.guardian_id, GuardianLink.student_id).join(
        Student, Student.id == GuardianLink.student_id,
    ).join(Enrollment, Enrollment.student_id == Student.id).join(
        ParentMeetingClass, ParentMeetingClass.classroom_id == Enrollment.classroom_id,
    ).where(ParentMeetingClass.meeting_id == meeting_id, Student.active.is_(True)).distinct()


def linked_meetings(user_id):
    return select(ParentMeeting.id).join(ParentMeetingClass).join(
        Enrollment, Enrollment.classroom_id == ParentMeetingClass.classroom_id,
    ).join(Student, Student.id == Enrollment.student_id).join(GuardianLink, GuardianLink.student_id == Student.id).where(
        GuardianLink.guardian_id == user_id, Student.active.is_(True), ParentMeeting.cancelled.is_(False),
    )


def audience_filter(mentors):
    condition = ParentMeeting.id.in_(select(MentorMeeting.meeting_id))
    return condition if mentors else ~condition


def eligible_mentors():
    return select(Mentor.user_id, ParentMeetingClass.meeting_id).select_from(Mentor).join(MentorClass).join(
        ParentMeetingClass, ParentMeetingClass.classroom_id == MentorClass.classroom_id,
    ).where(Mentor.active.is_(True), Mentor.attendance_only.is_(False)).distinct()


def meeting_recipients(meeting_id, mentors):
    if mentors:
        recipients = eligible_mentors().where(ParentMeetingClass.meeting_id == meeting_id).subquery()
        return select(recipients.c.user_id.label("user_id"), recipients.c.user_id.label("chat_id"))
    links = eligible_links(meeting_id).subquery()
    return select(GuardianAccount.user_id, GuardianAccount.chat_id).where(
        GuardianAccount.user_id.in_(select(links.c.guardian_id)), GuardianAccount.chat_id.is_not(None),
    )


def stage_model(mentors):
    return (MentorMeetingStage, MentorMeetingStage.mentor_id) if mentors else (ParentMeetingStage, ParentMeetingStage.guardian_id)


def find_stage(session, model, recipient_column, meeting_id, revision, user_id, stage):
    return session.get(model, {"meeting_id": meeting_id, "revision": revision, recipient_column.key: user_id, "stage": stage})


def parent_response_row(meeting, stage, route="pf"):
    return [(RESPONSES[choice], f"{route}:r:{meeting.id}:{meeting.revision}:{stage}:{choice}") for choice in ("yes", "no")]


def queue_parent_stage(session, meeting, user_id, chat_id, stage, info, mentors=False):
    if not mentors and not enabled(session, "my_meetings"):
        return
    model, recipient_column = stage_model(mentors)
    if find_stage(session, model, recipient_column, meeting.id, meeting.revision, user_id, stage) is not None:
        return
    session.add(model(meeting_id=meeting.id, revision=meeting.revision, stage=stage, **{recipient_column.key: user_id}))
    prefix = f"pm:{meeting.id}:{meeting.revision}:{user_id}:{stage}"
    if stage == "new" and meeting.photo_id:
        session.add(Outbox(method="sendPhoto", dedupe_key=f"{prefix}:p",
                           payload={"chat_id": chat_id, "photo": meeting.photo_id, "caption": meeting.topic}))
    audience = " | جلسه مربیان" if mentors else ""
    payload = {"chat_id": chat_id, "text": f"📅 {STAGE_LABELS.get(stage, 'لغو جلسه')}{audience}\n\n{info}"}
    if stage != "cancel":
        payload["text"] += "\n\nدر جلسه شرکت می‌کنید؟"
        route = "mf" if mentors else "pf"
        payload["reply_markup"] = keyboard([parent_response_row(meeting, stage, route)])
    session.add(Outbox(method="sendMessage", payload=payload, dedupe_key=f"{prefix}:t"))


def schedule_parent_meetings(session, now=None, only=None):
    if not enabled(session, "meetings"):
        return
    now = now or utcnow()
    query = select(ParentMeeting).where(ParentMeeting.starts_at > now, ParentMeeting.cancelled.is_(False))
    if only is not None:
        query = query.where(ParentMeeting.id == only)
    for meeting in session.scalars(query):
        mentors = session.get(MentorMeeting, meeting.id) is not None
        if not mentors and not enabled(session, "my_meetings"):
            continue
        recipients = session.execute(meeting_recipients(meeting.id, mentors)).all()
        if not recipients:
            continue
        remaining = utc(meeting.starts_at) - now
        reminder = "one" if remaining <= timedelta(days=1) else "three" if remaining <= timedelta(days=3) else None
        info = detail(session, meeting)
        for user_id, chat_id in recipients:
            queue_parent_stage(session, meeting, user_id, chat_id, "new", info, mentors)
            if reminder is not None:
                queue_parent_stage(session, meeting, user_id, chat_id, reminder, info, mentors)
            model, recipient_column = stage_model(mentors)
            initial = find_stage(session, model, recipient_column, meeting.id, meeting.revision, user_id, "new")
            if (remaining <= timedelta(hours=3) and initial.delivered_at is not None
                    and utc(initial.delivered_at) <= now - timedelta(minutes=30)
                    and not has_parent_answer(session, meeting, user_id, mentors)):
                queue_parent_stage(session, meeting, user_id, chat_id, FOLLOWUP_STAGE, info, mentors)


def has_parent_answer(session, meeting, user_id, mentors):
    return parent_answer(session, meeting, user_id, mentors) is not None


def parent_answer(session, meeting, user_id, mentors):
    model, recipient = stage_model(mentors)
    return session.scalar(select(model).where(model.meeting_id == meeting.id, model.revision == meeting.revision,
                                              recipient == user_id, model.response.is_not(None))
                          .order_by(model.responded_at.desc().nulls_last(), model.stage).limit(1))


def unanswered_parent_invitation(session, user_id, chat_id):
    for mentors, route in ((False, "pf"), (True, "mf")):
        if mentors:
            if user_id != chat_id:
                continue
            eligible = eligible_mentors().where(Mentor.user_id == user_id).with_only_columns(ParentMeetingClass.meeting_id)
        else:
            guardian = session.get(GuardianAccount, user_id)
            if not enabled(session, "my_meetings") or guardian is None or guardian.chat_id != chat_id:
                continue
            eligible = linked_meetings(user_id)
        model, recipient = stage_model(mentors)
        stages = select(model).where(model.meeting_id == ParentMeeting.id, model.revision == ParentMeeting.revision,
                                     recipient == user_id)
        meeting_id = session.scalar(select(ParentMeeting.id).where(
            ParentMeeting.starts_at > utcnow(), ParentMeeting.cancelled.is_(False), audience_filter(mentors),
            ParentMeeting.id.in_(eligible), stages.where(model.delivered_at.is_not(None), model.stage != "cancel").exists(),
            ~stages.where(model.response.is_not(None)).exists(),
        ).order_by(ParentMeeting.starts_at, ParentMeeting.id).limit(1))
        if meeting_id is not None:
            return f"{route}:view:{meeting_id}"
    return None


def parent_delivery_stage(session, message, now):
    _, meeting_id, version, guardian_id, stage, _ = message.dedupe_key.split(":")
    meeting_id, version, guardian_id = map(int, (meeting_id, version, guardian_id))
    meeting = session.get(ParentMeeting, meeting_id)
    if not meeting or meeting.revision != version or not enabled(session, "meetings"):
        return None
    mentors = session.get(MentorMeeting, meeting_id) is not None
    if not mentors and not enabled(session, "my_meetings"):
        return None
    recipients = meeting_recipients(meeting_id, mentors).subquery()
    chat_id = session.scalar(select(recipients.c.chat_id).where(recipients.c.user_id == guardian_id))
    if chat_id is None or chat_id != message.payload.get("chat_id"):
        return None
    model, recipient_column = stage_model(mentors)
    if stage == "cancel":
        return find_stage(session, model, recipient_column, meeting_id, version, guardian_id, stage) if meeting.cancelled else None
    expiry = utc(meeting.starts_at) - (timedelta(days=1) if stage == "three" else timedelta())
    if meeting.cancelled or now >= expiry or (stage == FOLLOWUP_STAGE and has_parent_answer(session, meeting, guardian_id, mentors)):
        return None
    return find_stage(session, model, recipient_column, meeting_id, version, guardian_id, stage)


def parent_report(session, meeting):
    mentors = session.get(MentorMeeting, meeting.id) is not None
    book = Workbook(write_only=True)
    overview = book.create_sheet("خلاصه جلسه")
    current = book.create_sheet("پاسخ جامع مربیان" if mentors else "پاسخ جامع والدین")
    history = book.create_sheet("ریز مراحل و نسخه‌ها")
    answer_sheets = {choice: book.create_sheet(RESPONSES[choice]) for choice in ("yes", "no", None)}
    for sheet in (overview, current, history, *answer_sheets.values()):
        sheet.sheet_view.rightToLeft = True
        sheet.freeze_panes = "A2"
    from .coins import _append

    _append(overview, ("بخش و اطلاعات جلسه", "نسخه", "وضعیت"))
    _append(overview, (detail(session, meeting), meeting.revision, "لغوشده" if meeting.cancelled else "ثبت‌شده"))
    id_label = "شناسه مربی" if mentors else "شناسه ولی"
    _append(current, (id_label, "نام مربی" if mentors else "دانش‌آموزان مرتبط", "وضعیت دریافت", *STAGES.values(), "آخرین پاسخ", "علت عدم حضور"))
    _append(history, ("نسخه", id_label, "مرحله", "زمان ارسال", "پاسخ", "زمان پاسخ", "علت عدم حضور"))
    for sheet in answer_sheets.values():
        _append(sheet, (id_label, "نام یا دانش‌آموزان مرتبط", "وضعیت دریافت", "علت عدم حضور"))
    names = {}
    if mentors:
        recipients = meeting_recipients(meeting.id, True).subquery()
        names = {user_id: [name] for user_id, name in session.execute(
            select(Mentor.user_id, Mentor.name).join(recipients, recipients.c.user_id == Mentor.user_id))}
    else:
        links = eligible_links(meeting.id).subquery()
        for guardian_id, name in session.execute(select(links.c.guardian_id, Student.full_name).join(
                Student, Student.id == links.c.student_id).order_by(links.c.guardian_id, Student.full_name)):
            names.setdefault(guardian_id, []).append(name)
    reachable = {user_id for user_id, _ in session.execute(meeting_recipients(meeting.id, mentors))}
    model, recipient_column = stage_model(mentors)
    records = {}
    for item in session.scalars(select(model).where(model.meeting_id == meeting.id).order_by(model.revision, recipient_column, model.stage)):
        user_id = getattr(item, recipient_column.key)
        _append(history, (item.revision, str(user_id), STAGE_LABELS.get(item.stage, "لغو"),
                          local_time(item.delivered_at) if item.delivered_at else "ارسال نشده",
                          RESPONSES[item.response], local_time(item.responded_at) if item.responded_at else "", item.response_reason or ""))
        if item.revision == meeting.revision:
            records.setdefault(user_id, {})[item.stage] = item
    for user_id in sorted(names.keys() | records.keys()):
        steps = records.get(user_id, {})
        latest = max((row for row in steps.values() if row.responded_at),
                     key=lambda row: utc(row.responded_at), default=None)
        _append(current, (str(user_id), "، ".join(names.get(user_id, [])),
                          "فعال" if user_id in reachable else "غیرفعال",
                          *(RESPONSES[steps[stage].response] if stage in steps else "مرحله ثبت نشده" for stage in STAGES),
                          RESPONSES[latest.response if latest else None], (latest.response_reason or "") if latest else ""))
        _append(answer_sheets[latest.response if latest else None], (
            str(user_id), "، ".join(names.get(user_id, [])), "فعال" if user_id in reachable else "غیرفعال",
            (latest.response_reason or "") if latest else "",
        ))
    output = BytesIO()
    book.save(output)
    return output.getvalue()


class ParentMeetingsMixin:
    def parent_meeting_admin(self, session, chat_id, user_id, state, data):
        if not self.allow(session, chat_id, ["meetings"]):
            return
        route, action, *args = data.split(":")
        mentors = route == "mm"
        audience = "مربیان" if mentors else "والدین"
        pending = state.data
        if not mentors and (action in ("list", "section", "new", "sections", "pick") or (
                action in ("rooms", "toggle", "next") and "id" not in pending.get("draft", {}))):
            self.set_state(state)
            self.meeting_list(session, chat_id)
            return
        if action == "save":
            if (pending.get("mode") == "parent_confirm" and pending.get("route", "pm") == route
                    and args == [pending.get("nonce")]):
                self.parent_meeting_save(session, chat_id, user_id, state, pending)
            return
        limits = {"list": (ID_MAX,), "section": (), "new": (), "sections": (ID_MAX,), "pick": (ID_MAX,), "rooms": (ID_MAX,),
                  "toggle": (ID_MAX, ID_MAX), "next": (), "view": (ID_MAX,), "edit": (ID_MAX,),
                  "delete": (ID_MAX,), "purge": (ID_MAX,), "export": (ID_MAX,)}
        if action not in limits:
            return
        values = identifiers(args, *limits[action])
        if values is None:
            return
        if action == "list":
            self.set_state(state)
            self.education_page(session, chat_id, select(ParentMeeting).where(audience_filter(mentors)).order_by(
                                ParentMeeting.id.desc()), values[0], f"{route}:list", f"جلسات {audience}", lambda meeting: (
                                    f"{'لغوشده | ' if meeting.cancelled else ''}{meeting.topic[:65]}", f"{route}:view:{meeting.id}"),
                                [(f"➕ ثبت جلسهٔ {audience}", f"{route}:new"), ("➕ ایجاد بخش", f"{route}:section"),
                                 ("بازگشت به مدیریت جلسات", "mt:list:0")])
        elif action == "section":
            self.set_state(state, mode="parent_section", route=route)
            self.say(session, chat_id, "نام بخش جلسه را بفرستید (مثلاً جلسه تربیتی).")
        elif action in ("new", "sections"):
            self.set_state(state)
            self.education_page(session, chat_id, select(MeetingSection).order_by(MeetingSection.id), values[0] if values else 0,
                                f"{route}:sections", "بخش جلسه را انتخاب کنید.",
                                lambda section: (section.title, f"{route}:pick:{section.id}"), [("ایجاد بخش", f"{route}:section")])
        elif action == "pick":
            if session.get(MeetingSection, values[0]) is not None:
                self.set_state(state, mode="parent_rooms", route=route, draft={"section_id": values[0], "room_ids": []})
                self.parent_meeting_rooms(session, chat_id, state, 0)
        elif action in ("rooms", "toggle", "next"):
            if pending.get("mode") != "parent_rooms" or pending.get("route", "pm") != route:
                return
            draft = dict(pending["draft"])
            if action == "toggle":
                room_id = values[0]
                if session.get(Classroom, room_id) is None:
                    return
                room_ids = set(draft["room_ids"])
                if room_id not in room_ids and len(room_ids) >= 10:
                    self.say(session, chat_id, "حداکثر ۱۰ کلاس برای هر جلسه انتخاب کنید.")
                    return
                room_ids.symmetric_difference_update({room_id})
                draft["room_ids"] = sorted(room_ids)
                self.set_state(state, mode="parent_rooms", route=route, draft=draft)
            if action == "next":
                if not draft["room_ids"]:
                    self.say(session, chat_id, "حداقل یک کلاس انتخاب کنید.")
                    return
                self.set_state(state, mode="parent_details", route=route, draft=draft)
                self.say(session, chat_id, "موضوع، مکان و زمان را در سه خط بفرستید.\n" + time_prompt()
                         + ("\nبرای نگه‌داشتن مقدار قبلی هر خط «-» بفرستید." if "id" in draft else ""))
                return
            self.parent_meeting_rooms(session, chat_id, state, values[-1])
        else:
            meeting = session.scalar(select(ParentMeeting).where(ParentMeeting.id == values[0], audience_filter(mentors)))
            if meeting is None:
                self.say(session, chat_id, "جلسه پیدا نشد.")
                return
            if action == "export":
                if self.allow(session, chat_id, ["excel"]):
                    self.meeting_document(session, chat_id, parent_report(session, meeting),
                                          f"{'mentor' if mentors else 'parent'}-meeting-{meeting.id}.xlsx", f"گزارش جامع حضور {audience}")
            elif action == "view":
                rows = [[("ویرایش", f"{route}:edit:{meeting.id}"), ("لغو جلسه", f"{route}:delete:{meeting.id}")]] if not meeting.cancelled else []
                rows.append([("حذف دائمی", f"{route}:purge:{meeting.id}")])
                if not mentors and not meeting.cancelled and utc(meeting.starts_at) > utcnow() and enabled(session, "reminders"):
                    rows.append([("🔔 یادآوری هوشمند", f"sr:pick:{meeting.id}")])
                if enabled(session, "excel"):
                    rows.append([("اکسل جامع پاسخ‌ها", f"{route}:export:{meeting.id}")])
                model, _ = stage_model(mentors)
                stages = list(session.scalars(select(model).where(
                    model.meeting_id == meeting.id, model.revision == meeting.revision,
                )))
                counts = "\n".join(
                    f"{label}: {sum(item.response == 'yes' for item in stages if item.stage == stage)} بله، "
                    f"{sum(item.response == 'no' for item in stages if item.stage == stage)} خیر"
                    for stage, label in STAGES.items()
                )
                self.say(session, chat_id, detail(session, meeting) + ("\nلغوشده" if meeting.cancelled else f"\n\n{counts}"),
                         keyboard(rows + [[("بازگشت", f"{route}:list:0" if mentors else "mt:list:0")]]))
            elif action == "purge":
                nonce = secrets.token_hex(8)
                self.set_state(state, mode="parent_confirm", route=route, nonce=nonce,
                               draft={"id": meeting.id, "revision": meeting.revision}, purge=True)
                self.say(session, chat_id, "جلسه و تمام پاسخ‌های آن برای همیشه حذف شوند؟ این کار قابل بازگشت نیست.",
                         keyboard([[("تأیید حذف", f"{route}:save:{nonce}"), ("لغو", "cancel")]]))
            elif not meeting.cancelled:
                draft = {"id": meeting.id, "revision": meeting.revision, "section_id": meeting.section_id,
                         "room_ids": [room.id for room in meeting_rooms(session, meeting.id)], "topic": meeting.topic,
                         "location": meeting.location, "starts_at": utc(meeting.starts_at).isoformat(), "photo_id": meeting.photo_id}
                if action == "delete":
                    self.parent_meeting_preview(session, chat_id, state, draft, True, route=route)
                else:
                    self.set_state(state, mode="parent_rooms", route=route, draft=draft)
                    self.parent_meeting_rooms(session, chat_id, state, 0)

    def parent_meeting_rooms(self, session, chat_id, state, page):
        selected = state.data["draft"]["room_ids"]
        route = state.data.get("route", "pm")
        self.education_page(session, chat_id, select(Classroom).order_by(Classroom.id), page, f"{route}:rooms",
                            f"کلاس‌ها را انتخاب کنید | انتخاب‌شده: {len(selected)}",
                            lambda room: (f"{'✅' if room.id in selected else '⬜'} {room.title}",
                                          f"{route}:toggle:{room.id}:{page}"), [("ادامه", f"{route}:next"), ("لغو", "cancel")])

    def parent_meeting_message(self, session, chat_id, state, message, text):
        if not self.allow(session, chat_id, ["meetings"]):
            return
        mode = state.data["mode"]
        route = state.data.get("route", "pm")
        if mode == "parent_section":
            title = " ".join(text.split())
            if not 1 <= len(title) <= 80 or "\0" in title:
                self.say(session, chat_id, "نام بخش باید بین ۱ تا ۸۰ نویسه باشد.")
                return
            if session.scalar(select(MeetingSection.id).where(MeetingSection.title == title)) is None:
                session.add(MeetingSection(title=title))
            self.set_state(state)
            self.say(session, chat_id, "بخش آماده است.", keyboard([[("ثبت جلسه", f"{route}:new")]]))
        elif mode == "parent_details":
            draft = dict(state.data["draft"])
            fields = [field.strip() for field in text.splitlines()]
            if len(fields) == 3:
                keys = ("topic", "location", "starts_at")
                try:
                    topic, location, start = [draft.get(key) if field == "-" else field for key, field in zip(keys, fields)]
                    if not all(value and len(value) <= 200 and "\0" not in value for value in (topic, location)) or not start:
                        raise ValueError
                    date = datetime.fromisoformat(start) if fields[2] == "-" else parse_start(start)
                    if date <= utcnow():
                        raise ValueError
                except (ValueError, OverflowError):
                    pass
                else:
                    draft.update(topic=topic, location=location, starts_at=date.isoformat())
                    self.set_state(state, mode="parent_photo", route=route, draft=draft)
                    self.say(session, chat_id, "عکس را بفرستید (حداکثر ۱ مگابایت)، یا «-» برای ادامه و «حذف عکس» برای برداشتن تصویر قبلی.")
                    return
            self.say(session, chat_id, "موضوع، مکان و زمان معتبر آینده را در سه خط بفرستید.\n" + time_prompt())
        elif mode == "parent_photo":
            draft = dict(state.data["draft"])
            if text == "حذف عکس":
                draft["photo_id"] = None
            elif text != "-":
                photos = message.get("photo")
                if not isinstance(photos, list) or not photos or any(not isinstance(photo, dict) for photo in photos):
                    self.say(session, chat_id, "یک عکس یا «-» بفرستید.")
                    return
                photo = photos[-1]
                file_id = photo.get("file_id")
                size = photo.get("file_size")
                try:
                    if not isinstance(file_id, str) or not 1 <= len(file_id) <= 512 or (type(size) is int and size > PHOTO_LIMIT):
                        raise ValueError
                    self.api.validate_photo(file_id, PHOTO_LIMIT)
                except ValueError:
                    self.say(session, chat_id, "تصویر معتبر و حداکثر ۱ مگابایت بفرستید.")
                    return
                except BaleError as error:
                    if error.code not in (400, 403, 404):
                        raise
                    self.say(session, chat_id, "دریافت عکس انجام نشد؛ دوباره بفرستید.")
                    return
                draft["photo_id"] = file_id
            self.parent_meeting_preview(session, chat_id, state, draft, route=route)

    def parent_meeting_preview(self, session, chat_id, state, draft, delete=False, *, route="pm"):
        nonce = secrets.token_hex(8)
        self.set_state(state, mode="parent_confirm", route=route, draft=draft, delete=delete, nonce=nonce)
        self.say(session, chat_id, f"{'جلسه لغو شود؟' if delete else 'ثبت نهایی جلسه تأیید شود؟'}"
                 f"\n{draft['topic']}\n{draft['location']}\n{local_time(datetime.fromisoformat(draft['starts_at']))}"
                 f"\nمخاطب: {'مربیان' if route == 'mm' else 'والدین'}"
                 f"\nتعداد کلاس: {len(draft['room_ids'])} | عکس: {'دارد' if draft.get('photo_id') else 'ندارد'}",
                 keyboard([[("تأیید", f"{route}:save:{nonce}"), ("لغو", "cancel")]]))

    def parent_meeting_save(self, session, chat_id, user_id, state, pending):
        draft = pending["draft"]
        route = pending.get("route", "pm")
        mentors = route == "mm"
        self.set_state(state)
        if not mentors and "id" not in draft:
            self.meeting_list(session, chat_id)
            return
        meeting = session.get(ParentMeeting, draft["id"], with_for_update=True) if "id" in draft else None
        if "id" in draft and (meeting is None or (meeting.cancelled and not pending.get("purge")) or meeting.revision != draft["revision"]
                              or (session.get(MentorMeeting, meeting.id) is not None) != mentors):
            self.say(session, chat_id, "نسخهٔ جلسه تغییر کرده؛ آن را دوباره باز کنید.")
            return
        if pending.get("purge"):
            from .reminders import SmartReminder

            for reminder_id in session.scalars(select(SmartReminder.id).where(SmartReminder.meeting_id == meeting.id)).all():
                remove_meeting_outbox(session, f"sr:{reminder_id}:")
            session.execute(delete(SmartReminder).where(SmartReminder.meeting_id == meeting.id))
            for model in (ParentMeetingStage, MentorMeetingStage, MentorMeeting, ParentMeetingClass):
                session.execute(delete(model).where(model.meeting_id == meeting.id))
            remove_meeting_outbox(session, f"pm:{meeting.id}:")
            session.delete(meeting)
            self.audit(session, user_id, "delete_parent_meeting", meeting_id=meeting.id, mentors=mentors)
            self.say(session, chat_id, "✅ جلسه برای همیشه حذف شد.",
                     keyboard([[("بازگشت به جلسات", "mm:list:0" if mentors else "mt:list:0")]]))
            return
        if pending["delete"]:
            meeting.cancelled = True
            meeting.revision += 1
            model, recipient_column = stage_model(mentors)
            eligible = meeting_recipients(meeting.id, mentors).subquery()
            recipients = session.execute(select(eligible.c.user_id, eligible.c.chat_id).where(
                eligible.c.user_id.in_(select(recipient_column).where(model.meeting_id == meeting.id,
                                                                     model.delivered_at.is_not(None)))))
            info = detail(session, meeting)
            for recipient_id, chat in recipients:
                queue_parent_stage(session, meeting, recipient_id, chat, "cancel", info, mentors)
            action = "cancel"
        else:
            start = datetime.fromisoformat(draft["starts_at"])
            if start <= utcnow() or any(session.get(Classroom, room_id) is None for room_id in draft["room_ids"]):
                self.say(session, chat_id, "تاریخ یا کلاس‌ها دیگر معتبر نیستند.")
                return
            if meeting is None:
                meeting = ParentMeeting(section_id=draft["section_id"])
                session.add(meeting)
                action = "create"
            else:
                meeting.revision += 1
                action = "edit"
            meeting.topic, meeting.location, meeting.starts_at = draft["topic"], draft["location"], start
            meeting.photo_id = draft.get("photo_id")
            session.flush()
            if mentors and action == "create":
                session.add(MentorMeeting(meeting_id=meeting.id))
            existing = {item.classroom_id: item for item in session.scalars(select(ParentMeetingClass).where(
                ParentMeetingClass.meeting_id == meeting.id))}
            for room_id in existing.keys() - set(draft["room_ids"]):
                session.delete(existing[room_id])
            for room_id in set(draft["room_ids"]) - existing.keys():
                session.add(ParentMeetingClass(meeting_id=meeting.id, classroom_id=room_id))
            session.flush()
            schedule_parent_meetings(session, only=meeting.id)
        self.audit(session, user_id, f"{'mentor' if mentors else 'parent'}_meeting_{action}", meeting_id=meeting.id, revision=meeting.revision)
        self.say(session, chat_id, "✅ تغییرات ثبت شد.", keyboard([[("مشاهده", f"{route}:view:{meeting.id}")]]))

    def parent_meeting_participant(self, session, chat_id, user_id, data, *, editing=False):
        route, action, *args = data.split(":")
        mentors = route == "mf"
        if not self.allow(session, chat_id, ["meetings"] if mentors else ["meetings", "my_meetings"]):
            return
        if mentors:
            account = session.get(Mentor, user_id)
            if account is None or not account.active or account.attendance_only or chat_id != user_id:
                self.say(session, chat_id, "فقط مربیان فعال به جلسات مربیان دسترسی دارند.")
                return
            linked = eligible_mentors().where(Mentor.user_id == user_id).with_only_columns(ParentMeetingClass.meeting_id)
        else:
            account = session.get(GuardianAccount, user_id)
            if account is None or account.chat_id != chat_id:
                if action == "list" and account is not None:
                    self.education_guardian_command(session, chat_id, user_id, True)
                    if account.chat_id != chat_id:
                        return
                else:
                    self.say(session, chat_id, "برای دسترسی، ابتدا حساب ولی را از طریق مدیریت به دانش‌آموز متصل کنید.")
                    return
            linked = linked_meetings(user_id)
        meetings = select(ParentMeeting).where(ParentMeeting.id.in_(linked), audience_filter(mentors), ParentMeeting.cancelled.is_(False))
        if not mentors and action in ("list", "section"):
            self.meeting_list(session, chat_id, 0, user_id)
        elif action == "list":
            values = identifiers(args, ID_MAX)
            if values:
                query = select(MeetingSection).where(MeetingSection.id.in_(meetings.with_only_columns(ParentMeeting.section_id)))
                self.education_page(session, chat_id, query.order_by(MeetingSection.title), values[0], f"{route}:list",
                                    "بخش‌های جلسات مربیان" if mentors else "بخش‌های جلسات والدین",
                                    lambda section: (section.title, f"{route}:section:{section.id}:0"))
        elif action == "section":
            values = identifiers(args, ID_MAX, ID_MAX)
            if values:
                self.education_page(session, chat_id, meetings.where(ParentMeeting.section_id == values[0]).order_by(
                    ParentMeeting.starts_at.desc()), values[1], f"{route}:section:{values[0]}", "جلسات این بخش",
                    lambda meeting: (f"{meeting.topic[:50]} | {local_time(meeting.starts_at)}", f"{route}:view:{meeting.id}"),
                    [("بازگشت به بخش‌ها", f"{route}:list:0")])
        elif action in ("view", "edit", "r"):
            values = identifiers(args[:2], ID_MAX, ID_MAX) if action == "r" else identifiers(args, ID_MAX)
            if values is None:
                return
            meeting = session.scalar(meetings.where(ParentMeeting.id == values[0]).with_for_update())
            if meeting is None:
                self.say(session, chat_id, "جلسه در دسترس نیست.")
                return
            answer = parent_answer(session, meeting, user_id, mentors)
            edit_row = [("ویرایش پاسخ", f"{route}:edit:{meeting.id}")]
            if action == "view":
                model, recipient_column = stage_model(mentors)
                rows = [[("بازگشت", f"{route}:section:{meeting.section_id}:0" if mentors else "my:page:0")]]
                if utc(meeting.starts_at) > utcnow():
                    if answer is not None:
                        rows.insert(0, edit_row)
                    else:
                        for key in reversed(tuple(STAGE_LABELS)):
                            if find_stage(session, model, recipient_column, meeting.id, meeting.revision, user_id, key):
                                rows.insert(0, parent_response_row(meeting, key, route))
                                break
                self.say(session, chat_id, detail(session, meeting) + f"\nپاسخ شما: {RESPONSES[answer.response if answer else None]}",
                         keyboard(rows))
            elif action == "edit":
                if answer is not None and utc(meeting.starts_at) > utcnow():
                    self.meeting_edit_prompt(session, chat_id, user_id, f"{route}:r:{meeting.id}:{meeting.revision}:{answer.stage}")
            elif len(args) == 4 and args[2] in STAGE_LABELS and args[3] in ("yes", "no"):
                now = utcnow()
                model, recipient_column = stage_model(mentors)
                if values[1] != meeting.revision or now >= utc(meeting.starts_at):
                    self.say(session, chat_id, "این دعوت منقضی شده است.")
                    return
                if answer is not None and not editing:
                    self.say(session, chat_id, f"پاسخ قبلاً ثبت شده: {RESPONSES[answer.response]}", keyboard([edit_row]))
                    return
                stage = find_stage(session, model, recipient_column, meeting.id, values[1], user_id, args[2])
                if stage is None and args[2] == "new":
                    schedule_parent_meetings(session, now, only=meeting.id)
                    stage = find_stage(session, model, recipient_column, meeting.id, values[1], user_id, args[2])
                if stage is None:
                    self.say(session, chat_id, "این دعوت منقضی شده است.")
                    return
                state = self.state(session, user_id)
                if args[3] == "no":
                    self.set_state(state, mode="rsvp_reason", target=route, meeting_id=meeting.id,
                                   revision=meeting.revision, stage=args[2], editing=editing)
                    self.say(session, chat_id, "لطفاً علت عدم حضور را بنویسید؛ بدون دلیل پاسخ ثبت نمی‌شود.")
                    return
                self.set_state(state)
                stage.response, stage.response_reason, stage.responded_at = "yes", None, now
                self.say(session, chat_id, f"✅ پاسخ شما ثبت شد: {RESPONSES[args[3]]}", keyboard([edit_row]))

    def parent_meeting_reason(self, session, chat_id, user_id, state, text):
        data = state.data
        self.set_state(state)
        meeting = session.get(ParentMeeting, data["meeting_id"], with_for_update=True)
        mentors = data["target"] == "mf"
        if (meeting is None or meeting.revision != data["revision"] or meeting.cancelled
                or utc(meeting.starts_at) <= utcnow() or (session.get(MentorMeeting, meeting.id) is not None) != mentors
                or (user_id, chat_id) not in session.execute(meeting_recipients(meeting.id, mentors)).all()):
            self.say(session, chat_id, "این دعوت دیگر در دسترس نیست.")
            return
        model, recipient_column = stage_model(mentors)
        stage = find_stage(session, model, recipient_column, meeting.id, meeting.revision, user_id, data["stage"])
        if stage is None:
            self.say(session, chat_id, "این دعوت دیگر در دسترس نیست.")
            return
        edit = keyboard([[("ویرایش پاسخ", f"{data['target']}:edit:{meeting.id}")]])
        answer = parent_answer(session, meeting, user_id, mentors)
        if answer is not None and not data.get("editing"):
            self.say(session, chat_id, f"پاسخ قبلاً ثبت شده: {RESPONSES[answer.response]}", edit)
            return
        stage.response, stage.response_reason, stage.responded_at = "no", text, utcnow()
        self.say(session, chat_id, "✅ پاسخ و علت عدم حضور ثبت شد.", edit)
