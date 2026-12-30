"""Private photo archive. Only the manager can publish an association."""

from collections import defaultdict
from hashlib import sha256
from json import dumps
from zipfile import BadZipFile
from PIL.Image import DecompressionBombError
from .api import BaleError
from sqlalchemy import (
    Column,
    Integer,
    BigInteger,
    Text,
    Boolean,
    JSON,
    DateTime,
    ForeignKey,
    func,
    select,
)
from .models import Base, Student, Classroom, Enrollment, utcnow
from .education_models import GuardianAccount, GuardianLink, MentorClass
from .education_access import (
    bound_student,
    family_recipients,
    class_students,
    class_access,
    mentor_active,
    attendance_only,
)
from .features import enabled
from .preferences import is_admin
from .photo_files import (
    LIMIT,
    MB,
    clean,
    normal,
    inspect_image,
    match_zip,
    attachment,
    export_zip,
    report,
    submission_workbook,
)

PHOTO = "📸 عکس من"


class PhotoPanel(Base):
    __tablename__ = 'photo_panels'
    key = Column(Text, primary_key=True)
    viewer = Column(BigInteger, nullable=False)
    chat = Column(BigInteger, nullable=False)
    admin = Column(Boolean, nullable=False)
    actions = Column(JSON, nullable=False)


class Topic(Base):
    __tablename__ = "photo_topics"
    id = Column(Integer, primary_key=True)
    name = Column(Text, nullable=False)
    rooms = Column(JSON, nullable=False)
    family = Column(Boolean, default=False)
    receive = Column(Boolean, default=False)
    staff = Column(Boolean, default=False)
    closed = Column(Boolean, default=False)


class Picture(Base):
    __tablename__ = "school_photos"
    id = Column(Integer, primary_key=True)
    topic = Column(
        ForeignKey("photo_topics.id", ondelete="CASCADE"), index=True, nullable=False
    )
    room = Column(ForeignKey("classrooms.id", ondelete="CASCADE"), nullable=False)
    student = Column(
        ForeignKey("students.id", ondelete="CASCADE"), index=True, nullable=False
    )
    actor = Column(BigInteger, nullable=False)
    source = Column(Text, nullable=False)
    ref = Column(Text, nullable=False)
    kind = Column(Text, nullable=False)
    size = Column(Integer, nullable=False)
    caption = Column(Text, nullable=False)
    public = Column(Boolean, default=False)
    shared = Column(Boolean, default=False)
    created = Column(DateTime(timezone=True), default=utcnow)


def submission_report(session, rooms):
    counts = dict(session.execute(select(Enrollment.classroom_id, func.count()).join(Student).where(
        Student.active.is_(True),
    ).group_by(Enrollment.classroom_id)).all())
    senders = defaultdict(list)
    for room_id, student, count in session.execute(
        select(Picture.room, Student, func.count(Picture.id))
        .join(Student, Student.id == Picture.student)
        .join(Enrollment, (Enrollment.classroom_id == Picture.room) & (Enrollment.student_id == Student.id))
        .where(Picture.source == "family", Student.active.is_(True))
        .group_by(Picture.room, Student.id)
        .order_by(Student.full_name, Student.id)
    ):
        senders[room_id].append((student, count))
    return [(room, counts.get(room.id, 0), senders[room.id]) for room in rooms]


def submission_text(classes):
    lines = ["📊 گزارش کلی دریافت عکس | همه موضوع‌ها",
             "فقط عکس‌های موجودِ ارسالی دانش‌آموزان فعال یا خانواده‌هایشان شمارش شده‌اند."]
    if not classes:
        lines.append("هنوز کلاسی ثبت نشده است.")
    for room, roster_size, senders in classes:
        lines.append(f"\n🏫 {room.title} — {len(senders)} از {roster_size} نفر")
        lines.extend(f"• {student.full_name} ({count} عکس)" for student, count in senders)
        if not senders:
            lines.append("هنوز کسی عکس نفرستاده است.")
    return "\n".join(lines)


def photo_menu(s, u, admin):
    if not enabled(s, "photos"):
        return False
    if admin:
        return True
    if not u:
        return False
    return bool(
        (
            enabled(s, "photos_staff")
            and mentor_active(s, u)
            and not attendance_only(s, u)
        )
        or (
            enabled(s, "photos_family")
            and (
                s.get(GuardianAccount, u)
                or s.scalar(
                    select(Student.id).where(
                        Student.bale_user_id == u, Student.active.is_(True)
                    )
                )
            )
        )
    )


def topic_label(t):
    return '📸 ' + t.name.removeprefix('📸 ').strip()


def photo_rows(s, owner, u, admin):
    if not photo_menu(s, u, admin):
        return []
    rooms = set()
    if not admin and enabled(s, 'photos_family'):
        ids = select(GuardianLink.student_id).where(GuardianLink.guardian_id == u)
        rooms.update(s.scalars(select(Enrollment.classroom_id).join(Student).where(
            Student.active.is_(True), (Student.bale_user_id == u) | Student.id.in_(ids))))
    labels = []
    for t in s.scalars(select(Topic).order_by(Topic.id.desc())):
        if admin or (t.family and rooms.intersection(t.rooms)) or any(
            role_allowed(s, owner, u, None, t, r, 'staff') for r in t.rooms
        ):
            label = topic_label(t)
            if label not in labels:
                labels.append(label)
    rows = [[{'text': label}] for label in labels[:4]]
    if admin or len(labels) > 4:
        rows.append([{'text': '🗂 موضوعات عکس'}])
    return rows


def children(s, u, c):
    x = bound_student(s, u, c)
    ids = {x.id} if x else set()
    g = s.get(GuardianAccount, u)
    if g and g.chat_id == c:
        ids.update(
            s.scalars(
                select(GuardianLink.student_id).where(GuardianLink.guardian_id == u)
            )
        )
    return ids


def role_allowed(s, owner, u, c, t, r, role):
    if not t or r not in t.rooms or not s.get(Classroom, r) or not enabled(s, "photos"):
        return False
    if role == "admin":
        return is_admin(s, u, owner)
    if role == "staff":
        return (
            t.staff
            and enabled(s, "photos_staff")
            and class_access(s, owner, u, r, "photos")
        )
    return (
        role == "family"
        and t.family
        and enabled(s, "photos_family")
        and bool(children(s, u, c))
    )


def visible(p, role, u, ids):
    if p.student not in ids:
        return False
    return (
        role == "admin"
        or (role == "family" and p.public)
        or (role == "staff" and p.shared)
        or (p.actor == u and p.source == role)
    )


def valid_media(s, owner, payload):
    uid, role, pid, ref = payload["_photo_guard"]
    c = payload["chat_id"]
    if role != "admin" and s.scalar(
        select(Student.id).where(Student.bale_user_id == uid, Student.active.is_(False))
    ):
        return False
    p = s.get(Picture, pid)
    if (
        not p
        or p.ref != ref
        or not role_allowed(s, owner, uid, c, s.get(Topic, p.topic), p.room, role)
    ):
        return False
    ids = set(s.scalars(class_students(p.room).with_only_columns(Student.id)))
    if role == "family":
        ids &= children(s, uid, c)
    return visible(p, role, uid, ids)


class Invalid(ValueError):
    pass


def check(ok):
    if not ok:
        raise Invalid()


def photo_route(bot, s, c, u, state, admin, key, msg=None):
    try:
        with s.begin_nested():
            return _route(bot, s, c, u, state, admin, key, msg)
    except (
        ValueError,
        BadZipFile,
        OSError,
        SyntaxError,
        DecompressionBombError,
        BaleError,
        RuntimeError,
        NotImplementedError,
    ):
        bot.set_state(state)
        bot.say(
            s,
            c,
            "فایل نامعتبر یا خارج از محدودیت است یا انتقال در بله انجام نشد. آرشیو تغییر نکرد. برای تلاش دوباره /photos را بزنید.",
        )


def _route(bot, s, c, u, state, admin, key, msg):
    prev = state.data
    owner = bot.config.admin_id
    actions = {}
    buttons = []
    navigation = []

    def btn(title, op, **kw):
        k = str(len(actions))
        actions[k] = dict(op=op, **kw)
        row = [{"text": title[:60], "callback_data": k}]
        (navigation if title in ('◀️ قبلی', 'بعدی ▶️') else buttons).append(row)

    def show(text, prompt=None):
        # Identical screens share a record; never persist file references from confirmations.
        saved = {}
        for idx, action in actions.items():
            item = action.copy()
            if item['op'] == 'execute':
                item.pop('snapshot', None)
                item['op'] = 'preview'
            elif item['op'] in ('removed', 'cleared'):
                item.pop('ids', None)
                item['op'] = 'remove' if item['op'] == 'removed' else 'clear'
            saved[idx] = item
        nonce = sha256(dumps([u, c, admin, actions], sort_keys=True).encode()).hexdigest()[:32]
        if saved and not s.get(PhotoPanel, nonce):
            s.add(PhotoPanel(key=nonce, viewer=u, chat=c, admin=admin, actions=saved))
        for row in buttons + navigation:
            row[0]['callback_data'] = f"px:{nonce}:{row[0]['callback_data']}"
        if admin:
            rows = []
            previous_wide = False
            for row in buttons:
                op = actions[row[0]['callback_data'].rsplit(':', 1)[1]]['op']
                wide = op in ('upload', 'view', 'preview', 'execute', 'download', 'export') or len(row[0]['text']) > 22
                if not wide and rows and len(rows[-1]) == 1 and not previous_wide:
                    rows[-1].extend(row)
                else:
                    rows.append(row)
                previous_wide = wide
            buttons[:] = rows
        if key != "home" or prompt:
            buttons.append(
                [{"text": "📸 بازگشت به موضوعات", "callback_data": "px:home"}]
            )
        if navigation:
            buttons.append(sum(navigation, []))
        bot.set_state(
            state,
            mode="px",
            nonce=nonce,
            buttons=actions,
            prompt=prompt,
            chat=c,
            admin=admin,
        )
        bot.say(s, c, text, {"inline_keyboard": buttons})

    def page(items, d):
        i = max(0, int(d.get("page", 0)))
        start = i * 10
        if i:
            btn("◀️ قبلی", **{**d, "page": i - 1})
        if start + 10 < len(items):
            btn("بعدی ▶️", **{**d, "page": i + 1})
        return items[start : start + 10]

    try:
        check(photo_menu(s, u, admin))
        d = {"op": "home"}
        direct = key.startswith(('label:', 'topic:'))
        if key != 'home' and not direct:
            same = (prev.get('mode') == 'px' and prev.get('admin') == admin
                    and prev.get('chat') == c)
            if msg is not None:
                check(same)
                d = prev.get('prompt')
            else:
                prefix, _, idx = key.partition(':')
                if same and prefix == prev.get('nonce'):
                    d = prev['buttons'].get(idx)
                else:
                    panel = s.get(PhotoPanel, prefix)
                    check(panel and panel.viewer == u and panel.chat == c and panel.admin == admin)
                    d = panel.actions.get(idx)
            if not d:
                if msg is not None and not msg.get("photo") and not msg.get("document"):
                    bot.set_state(state)
                    return bot.handle(s, {"message": msg})
                raise Invalid()
        op = d["op"]
        text = ((msg or {}).get("text") or "").strip()
        rooms = list(s.scalars(select(Classroom).order_by(Classroom.title)))
        if op == "submission_report":
            check(admin)
            classes = submission_report(s, rooms)
            btn("🔄 دریافت دوباره گزارش", "submission_report")
            show(submission_text(classes))
            bot.queue(s, "sendDocument", {
                "chat_id": c,
                "caption": "گزارش کلی دریافت عکس به تفکیک کلاس",
                "_file": attachment("photo-submissions.xlsx", submission_workbook(classes),
                                    "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"),
            })
            return
        if op == "home":
            if admin and not direct:
                btn("➕ ایجاد موضوع", "create")
                btn("📊 گزارش کلی دریافت عکس", "submission_report")
            entries = []
            for t in s.scalars(select(Topic).order_by(Topic.id.desc())):
                if direct and key not in ('label:' + topic_label(t), f'topic:{t.id}'):
                    continue
                if admin:
                    entries.append((t.name, "settings", {"tid": t.id}))
                    continue
                for room in rooms:
                    for role in ("staff", "family"):
                        if not role_allowed(s, owner, u, c, t, room.id, role):
                            continue
                        if role == "family" and not any(
                            x.id in children(s, u, c)
                            for x in s.scalars(class_students(room.id))
                        ):
                            continue
                        entries.append(
                            (
                                ("👨‍🏫 " if role == "staff" else "🏠 ")
                                + t.name
                                + " | "
                                + room.title,
                                "list",
                                dict(tid=t.id, r=room.id, role=role),
                            )
                        )
            if direct and len(entries) == 1:
                _, op, d = entries[0]
                d = dict(d, op=op)
            else:
                for title, action, params in page(entries, d):
                    btn(title, action, **params)
                return show('کلاس یا نقش را انتخاب کنید.' if direct and entries else
                            '📸 انتخاب موضوع' if entries else 'موضوع فعالی پیدا نشد. منو را تازه کنید.')
        if op == "create":
            check(admin)
            return show("نام موضوع جدید را بفرستید.", {"op": "save"})
        if op == "save":
            check(admin and 0 < len(text) <= 60)
            t = Topic(name=text, rooms=[])
            s.add(t)
            s.flush()
            op = "settings"
            bot.audit(s, u, "photo_create", topic=t.id)
        else:
            t = s.get(Topic, d["tid"])
            check(t)
        tid = t.id
        if op in (
            "settings",
            "permissions",
            "cleanup",
            "toggle",
            "rooms",
            "rename",
            "renamed",
            "remove",
            "removed",
            "clear",
            "cleared",
        ):
            check(admin)
            if op == "rename":
                return show("نام جدید موضوع؟", dict(op="renamed", tid=tid))
            if op == "renamed":
                check(0 < len(text) <= 60)
                t.name = text
            if op == "toggle":
                attr = d["attr"]
                check(attr in ("staff", "family", "receive", "closed"))
                setattr(t, attr, not getattr(t, attr))
            if op == "rooms":
                selected = set(t.rooms)
                if "pick" in d:
                    selected.symmetric_difference_update([d["pick"]])
                if d.get("all"):
                    selected = {x.id for x in rooms}
                t.rooms = sorted(selected)
                btn("✅ همه کلاس‌ها", "rooms", tid=tid, all=True)
                for room in page(
                    rooms, dict(op="rooms", tid=tid, page=d.get("page", 0))
                ):
                    btn(
                        ("✅ " if room.id in selected else "▫️ ") + room.title,
                        "rooms",
                        tid=tid,
                        pick=room.id,
                        page=d.get("page", 0),
                    )
                btn("بازگشت به موضوع", "settings", tid=tid)
                return show(
                    "انتخاب کلاس‌ها • هر تغییر فوراً ذخیره می‌شود. برداشتن کلاس عکس‌ها را حذف نمی‌کند."
                )
            records = list(s.scalars(select(Picture).where(Picture.topic == tid)))
            if op in ("remove", "clear"):
                btn(
                    "🗑 حذف قطعی "
                    + ("موضوع و عکس‌ها" if op == "remove" else "فقط عکس‌ها"),
                    op + "d" if op == "remove" else "cleared",
                    tid=tid,
                    ids=[p.id for p in records],
                )
                return show(
                    f"حذف غیرقابل بازگشت از آرشیو {t.name}، شامل همه کلاس‌ها: {len(records)} عکس؟"
                )
            if op in ("removed", "cleared"):
                check(sorted(d["ids"]) == sorted(p.id for p in records))
                for p in records:
                    s.delete(p)
                s.flush()
                bot.audit(s, u, "photo_delete", topic=tid, count=len(records))
                if op == "removed":
                    s.delete(t)
                return show("از آرشیو ربات حذف شد.")
            if op == 'cleanup':
                btn('🗑 پاک کردن همه عکس‌ها', 'clear', tid=tid)
                btn('حذف موضوع و عکس‌ها', 'remove', tid=tid)
                btn('↩️ بازگشت به موضوع', 'settings', tid=tid)
                return show(f'{t.name} | پاکسازی همه کلاس‌ها')
            if op not in ('permissions', 'toggle'):
                for room in page([x for x in rooms if x.id in t.rooms],
                                 dict(op='settings', tid=tid, page=d.get('page', 0))):
                    btn('🏫 ' + room.title, 'list', role='admin', tid=tid, r=room.id)
                btn('🏫 انتخاب کلاس‌ها', 'rooms', tid=tid)
                btn('⚙️ دسترسی‌ها و عنوان', 'permissions', tid=tid)
                btn('🗑 پاکسازی', 'cleanup', tid=tid)
                hint = 'برای مدیریت عکس‌ها کلاس را باز کنید.' if t.rooms else 'ابتدا کلاس‌ها را انتخاب کنید.'
                if not enabled(s, 'photos_family'):
                    hint += '\nنمایش دانش‌آموز و خانواده در امکانات بات خاموش است.'
                elif not t.family:
                    hint += '\nبرای انتشار، نمایش دانش‌آموز و خانواده را در دسترسی‌ها فعال کنید.'
                return show(f'{t.name} • {len(records)} عکس\n{hint}')
            for attr, label in [
                ("staff", "دسترسی مربی"),
                ("family", "نمایش به دانش‌آموز و خانواده"),
                ("receive", "دریافت از خانواده"),
                ("closed", "بستن ارسال جدید"),
            ]:
                btn(
                    ("✅ " if getattr(t, attr) else "▫️ ") + label,
                    "toggle",
                    attr=attr,
                    tid=tid,
                )
            btn("ویرایش عنوان", "rename", tid=tid)
            btn('↩️ بازگشت به موضوع', 'settings', tid=tid)
            return show(
                f"{t.name} • {len(records)} ارتباط عکس • {sum(p.size for p in records)/MB:.1f} MB منطقی\nمجوزهای کلی امکانات بات هم باید فعال باشند."
            )
        r = d["r"]
        role = d["role"]
        check((role == "admin") == admin and role_allowed(s, owner, u, c, t, r, role))
        ctx = dict(tid=tid, r=r, role=role)
        room = s.get(Classroom, r)
        roster = list(
            s.scalars(class_students(r).order_by(Student.full_name, Student.id))
        )
        if role == "family":
            own = children(s, u, c)
            roster = [x for x in roster if x.id in own]
        byid = {x.id: x for x in roster}
        ids = set(byid)
        pics = [
            p
            for p in s.scalars(
                select(Picture)
                .where(Picture.topic == tid, Picture.room == r)
                .order_by(Picture.id.desc())
            )
            if visible(p, role, u, ids)
        ]
        selected = set(d.get("sel", []))
        check(selected <= ids)
        if role == "family" and len(roster) == 1 and op == "list":
            selected = ids
            op = "detail"
        can_send = not t.closed and (
            role != "family" or (enabled(s, "photos_upload") and t.receive)
        )

        def back():
            if role != 'family' or len(roster) > 1:
                btn('↩️ ' + room.title, 'list', **ctx)

        if op in ("list", "select", "search", "query"):
            picking = op == "select"
            check(not picking or admin)
            if op == "search":
                return show("نام دانش‌آموز؟", dict(op="query", **ctx))
            if "pick" in d:
                selected.symmetric_difference_update([d["pick"]])
                check(selected <= ids)
            query = text if op == "query" else d.get("q", "")
            filtered = [x for x in roster if normal(query) in normal(x.full_name)]
            args = dict(
                op="select" if picking else "list",
                **ctx,
                sel=sorted(selected),
                q=query,
                page=d.get("page", 0),
            )
            for x in page(filtered, args):
                n = sum(p.student == x.id for p in pics)
                title = f"{x.full_name} • {n} عکس" + (
                    f" #{x.id}" if role != "family" else ""
                )
                if picking:
                    btn(
                        ("☑️ " if x.id in selected else "⬜ ") + title,
                        **args,
                        pick=x.id,
                    )
                else:
                    btn(title, "detail", **ctx, sel=[x.id])
            if picking:
                btn("همه کلاس", "select", **ctx, sel=sorted(ids))
                btn("لغو انتخاب‌ها", "select", **ctx)
                if selected:
                    btn(
                        f"ادامه • {len(selected)} نفر",
                        "detail",
                        **ctx,
                        sel=sorted(selected),
                    )
                back()
            else:
                if role != "family":
                    btn("🔍 جستجو", "search", **ctx)
                if admin and ids:
                    btn("👥 انتخاب چند نفر", "select", **ctx)
                    btn("🏫 عملیات کل کلاس", "detail", **ctx, sel=sorted(ids))
                    if can_send:
                        btn("📦 ورود ZIP بر اساس نام", "zip", **ctx)
                    btn("📊 گزارش اکسل", "report", **ctx)
                if admin:
                    btn("⚙️ تنظیم موضوع", "settings", tid=tid)
                if query:
                    back()
            if role == 'family':
                return show(f'{t.name} | {room.title}\nنام دانش‌آموز را انتخاب کنید.')
            return show(
                f"{t.name} | {room.title}\n{len(roster)} دانش‌آموز • {len(pics)} عکس • {len(selected)} انتخاب"
            )
        if op == "report":
            check(admin)
            bot.api.call(
                "sendDocument",
                {
                    "chat_id": c,
                    "_file": attachment(
                        "photos.xlsx",
                        report(roster, pics),
                        "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
                    ),
                },
            )
            back()
            return show("گزارش ارسال شد.")

        def store(sid, ref, kind, size, caption):
            check(sid in ids and isinstance(ref, str) and ref)
            if any(p.student == sid and p.ref == ref for p in pics):
                return False
            p = Picture(
                topic=tid,
                room=r,
                student=sid,
                ref=ref,
                kind=kind,
                size=size,
                caption=caption,
                actor=u,
                source=role,
                public=False,
                shared=False,
            )
            s.add(p)
            pics.append(p)
            return True

        if op in ("zip", "import"):
            check(admin and can_send)
            back()
            if op == "zip":
                return show(
                    "ZIP حداکثر ۱۲ مگابایت، ۶۰ عکس، مجموع بازشده ۳۲ مگابایت. نمونه: علی رضایی - 01.jpg. موارد مبهم را جداگانه ثبت کنید. فقط به آرشیو افزوده می‌شود.",
                    dict(op="import", **ctx),
                )
            raw = bot.api.download_document(msg.get("document", {}), ".zip", 12 * MB)
            found, skipped = match_zip(raw, roster)
            for x, data, ext in found:
                result = bot.api.call(
                    "sendDocument",
                    {
                        "chat_id": c,
                        "_file": attachment(
                            f"{clean(x.full_name)}-{x.id}.{ext}",
                            data,
                            "image/" + ("jpeg" if ext == "jpg" else ext),
                        ),
                    },
                )
                store(x.id, result["document"]["file_id"], "document", len(data), "")
            bot.audit(s, u, "photo_zip", topic=tid, count=len(found))
            return show(
                f"ثبت خصوصی: {len(found)} • رد شده: {len(skipped)}\n"
                + "، ".join(skipped)[:1500]
                + "\nبرای انتشار، عملیات کل کلاس یا انتخاب افراد را باز کنید."
            )
        check(selected)
        group = dict(**ctx, sel=sorted(selected))
        single = len(selected) == 1
        title = (
            byid[next(iter(selected))].full_name
            if single
            else f"{len(selected)} دانش‌آموز"
        )
        subset = [p for p in pics if p.student in selected]
        if "pid" in d:
            subset = [p for p in subset if p.id == d["pid"]]
            check(subset)
        family_enabled = t.family and enabled(s, 'photos_family')
        if op == "detail":
            if can_send and (single or (admin and enabled(s, "photos_group"))):
                if admin and family_enabled:
                    btn('📤 ارسال عکس به خانواده', 'upload', **group, deliver=True)
                btn(
                    '📤 ارسال عکس برای طرح هادی' if role == 'family' else (
                        '🔒 ذخیره خصوصی برای مدیریت' if admin else '📤 ثبت عکس برای مدیریت'
                    ),
                    "upload",
                    **group,
                )
            if role == 'family' and len(subset) == 1 and subset[0].public and not d.get('gallery'):
                op = 'view'
            for p in page(subset, d) if op == 'detail' else []:
                status = "✅" if p.public else "🔒"
                src = {"admin": "مدیریت", "staff": "مربی", "family": "خانواده"}[
                    p.source
                ]
                btn(
                    (f'🖼 مشاهده عکس • {src} #{p.id}' if role == 'family' else
                     f'🖼 {status} {byid[p.student].full_name} • {src} #{p.id}'),
                    "view",
                    **ctx,
                    sel=[p.student],
                    pid=p.id,
                )
            if single and role != "family":
                index = list(byid).index(next(iter(selected))) + 1
                if index < len(roster):
                    btn("دانش‌آموز بعدی", "detail", **ctx, sel=[roster[index].id])
        if op in ("upload", "store"):
            check(can_send and (single or (admin and enabled(s, "photos_group"))))
            deliver = bool(d.get('deliver'))
            check(not deliver or (admin and family_enabled))
            prompt = dict(op='store', **group, deliver=deliver)
            mode = ('📤 ارسال مستقیم به دانش‌آموز و خانواده' if deliver else
                    '🔒 ذخیره خصوصی بدون ارسال' if admin else 'ارسال برای مدیریت')
            btn('✅ پایان ارسال', 'detail', **group, gallery=True)
            back()
            if op == 'upload' or msg.get('media_group_id'):
                warning = 'آلبوم پذیرفته نمی‌شود. ' if msg and msg.get('media_group_id') else ''
                return show(f'{title} • {t.name}\n{mode}\n{warning}عکس‌ها را یکی‌یکی بفرستید. هر عکس حداکثر ۵ مگابایت، JPEG، PNG یا WEBP. در پایان «پایان ارسال» را بزنید.', prompt)
            kind = "photo" if msg.get("photo") else "document"
            item = msg["photo"][-1] if kind == "photo" else msg.get("document", {})
            ref = item.get("file_id")
            check(isinstance(ref, str) and ref)
            data = bot.api._download_file(ref, LIMIT)
            inspect_image(data)
            if deliver and not enabled(s, 'photos_group') and s.scalar(
                select(Picture.id).where(Picture.ref == ref, Picture.student.notin_(selected))
            ):
                return show('مجوز عکس مشترک فعال نیست. عکس دیگری بفرستید.', prompt)
            count = sum(
                store(sid, ref, kind, len(data), (msg.get("caption") or "")[:750])
                for sid in selected
            )
            bot.audit(s, u, "photo_upload", topic=tid, count=count)
            if deliver and count:
                s.flush()
                queued = set()
                for p in pics[-count:]:
                    p.public = True
                    x = byid[p.student]
                    recipients = list(family_recipients(s, r, p.student))
                    if x.bale_user_id and x.chat_id:
                        recipients.append((x.bale_user_id, x.chat_id))
                    for uid, chat in recipients:
                        if chat in queued:
                            continue
                        bot.queue(s, 'sendPhoto' if kind == 'photo' else 'sendDocument', {
                            'chat_id': chat, kind: ref,
                            'caption': 'تقدیم به شما' + ('\n' + p.caption if p.caption else ''),
                            '_photo_guard': [uid, 'family', p.id, ref],
                        })
                        queued.add(chat)
                bot.audit(s, u, 'photo_publish', topic=tid, room=r, count=count)
                if not queued:
                    mode = 'در پنل منتشر شد؛ حساب متصل برای دریافت مستقیم وجود ندارد.'
            if admin and count and single and not deliver:
                s.flush()
                btn('🖼 مشاهده عکس خصوصی', 'view', **group, pid=pics[-1].id)
            duplicates = len(selected) - count
            note = f'\nتکراری: {duplicates} (ارسال نشد)' if duplicates else ''
            return show(f'{t.name} | {title}\n{mode}{note}\nعکس بعدی را بفرستید یا «پایان ارسال» را بزنید.', prompt)
        if op in ("view", "download"):
            p = subset[0]
            x = byid[p.student]
            if op == "view":
                bot.queue(
                    s,
                    "sendPhoto" if p.kind == "photo" else "sendDocument",
                    {
                        "chat_id": c,
                        p.kind: p.ref,
                        "caption": ("تقدیم به شما" if role == 'family' else f"{x.full_name[:90]} | {t.name}") + (f"\n{p.caption}" if p.caption else ""),
                        "_photo_guard": [u, role, p.id, p.ref],
                    },
                )
                btn("📥 دانلود با نام", "download", **group, pid=p.id)
            else:
                data = bot.api._download_file(p.ref, LIMIT)
                ext = inspect_image(data)
                bot.api.call(
                    "sendDocument",
                    {
                        "chat_id": c,
                        **({'caption': 'تقدیم به شما'} if role == 'family' else {}),
                        "_file": attachment(
                            f"{clean(x.full_name)}-{x.id}-{p.id}.{ext}",
                            data,
                            "image/" + ("jpeg" if ext == "jpg" else ext),
                        ),
                    },
                )
            btn('بازگشت به عکس‌ها', 'detail', **group, gallery=True)
        if admin and subset:
            if op == "export":
                export_zip(bot.api, c, [byid[i] for i in selected], subset)
                back()
                return show("ارسال ZIP تمام شد.")
            labels = {
                "publish": "📤 انتشار عکس‌های ذخیره‌شده در پنل خانواده",
                "hide": "لغو انتشار خانواده",
                "share": "نمایش به مربیان مجاز کلاس",
                "unshare": "لغو نمایش به مربیان",
                "delete": "🗑 حذف از آرشیو",
            }
            targets = {
                "publish": [p for p in subset if not p.public],
                "hide": [p for p in subset if p.public],
                "share": [p for p in subset if not p.shared],
                "unshare": [p for p in subset if p.shared],
                "delete": subset,
            }
            if not (t.family and enabled(s, "photos_family")):
                labels.pop("publish")
            if not (t.staff and enabled(s, "photos_staff")):
                labels.pop("share")
            if op in ("preview", "execute"):
                action = d["action"]
                check(action in labels)
                batch = targets[action]
                check(batch)
                if action == "publish":
                    check(t.family and enabled(s, "photos_family"))
                    if not enabled(s, "photos_group"):
                        for p in batch:
                            if s.scalar(
                                select(Picture.id).where(
                                    Picture.ref == p.ref, Picture.student != p.student
                                )
                            ):
                                back()
                                return show(
                                    "برای انتشار عکس مشترک ابتدا مجوز عکس مشترک را در امکانات بات فعال کنید."
                                )
                if action == "share":
                    check(t.staff and enabled(s, "photos_staff"))
                snapshot = [[p.id, p.student, p.ref] for p in batch]
                if op == "preview":
                    btn(
                        "انجام: " + labels[action],
                        "execute",
                        **group,
                        action=action,
                        snapshot=snapshot,
                        **({"pid": d["pid"]} if "pid" in d else {}),
                    )
                    back()
                    return show(
                        f"{labels[action]}\n{t.name} | {room.title} | {title}\n{len(batch)} عکس برای {len(set(p.student for p in batch))} نفر\n"
                        + "، ".join(
                            dict.fromkeys(byid[p.student].full_name for p in batch)
                        )[:1000]
                    )
                check(snapshot == d["snapshot"])
                for p in batch:
                    if action == "delete":
                        s.delete(p)
                    elif action in ("publish", "hide"):
                        p.public = action == "publish"
                    else:
                        p.shared = action == "share"
                bot.audit(s, u, "photo_" + action, topic=tid, room=r, count=len(batch))
                back()
                return show(
                    f"انجام شد: {len(batch)} عکس"
                )
            if op == "detail":
                btn("📦 دانلود ZIP", "export", **group)
            for action, label in labels.items():
                if targets[action]:
                    btn(
                        label,
                        "preview",
                        **group,
                        action=action,
                        **({"pid": d["pid"]} if "pid" in d else {}),
                    )
        back()
        if role == 'family':
            if op != 'detail':
                return show(f'{t.name} | {title}')
            hint = 'برای دیدن عکس روی آن بزنید.'
            return show(f'{t.name} | {title}\n' + (hint if subset else 'هنوز عکسی برای شما منتشر نشده است.'))
        return show(
            f"{t.name} | {title}\n{len(subset)} عکس • ✅ منتشر شده برای دانش‌آموز و خانواده | 🔒 خصوصی"
        )
    except Invalid:
        bot.set_state(state)
        if key != 'home' and photo_menu(s, u, admin):
            return _route(bot, s, c, u, state, admin, 'home', None)
        bot.say(s, c, 'دسترسی به بخش عکس فعال نیست.')
