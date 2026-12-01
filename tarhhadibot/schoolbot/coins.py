import base64
import json
import re
import secrets
from datetime import timezone
from io import BytesIO
from zoneinfo import ZoneInfo

import jdatetime
from openpyxl import Workbook
from openpyxl.cell import WriteOnlyCell
from openpyxl.styles import Font, PatternFill
from openpyxl.utils import get_column_letter
from sqlalchemy import and_, case, func, or_, select

from . import excel
from .api import BaleError
from .education_access import active_member, class_access
from .preferences import is_admin, save_setting
from .features import callback_features, enabled
from .models import MAX_COINS_PER_AWARD, Classroom, CoinAward, CoinCategory, Enrollment, Outbox, Setting, Student
from .service import members


PAGE_SIZE = 10
TEHRAN = ZoneInfo("Asia/Tehran")
TITLE_TRANSLATION = str.maketrans("يك", "یک")
NEGATIVE_TITLE = "کسر سکه"
EXCEL_TITLE = "ثبت گروهی اکسل"
PERSONAL_EDIT = "ویرایش امتیاز شخصی دانش آموز"
COIN_MEDIA_METHODS = {
    "photo": "sendPhoto", "sticker": "sendSticker", "animation": "sendAnimation", "document": "sendDocument",
}
COIN_GIF_KINDS = ("animation", "document")
SIGNED_AMOUNT = case((CoinAward.negative.is_(True), -CoinAward.amount), else_=CoinAward.amount)
NET_AMOUNT = case((CoinAward.revoked.is_(True), 0), else_=SIGNED_AMOUNT)


def _keyboard(rows):
    return {"inline_keyboard": [[{"text": label, "callback_data": data} for label, data in row] for row in rows]}


def public_coin_title(title):
    return "امتیاز کلاسی" if title == EXCEL_TITLE else title


def positive_coin_categories(session):
    return [tuple(row) for row in session.execute(
        select(CoinCategory.id, CoinCategory.title, CoinCategory.amount).where(
            CoinCategory.negative.is_(False), CoinCategory.title.not_in((NEGATIVE_TITLE, EXCEL_TITLE)),
        ).order_by(CoinCategory.id)
    )]


def _jalali(value):
    local = (value if value.tzinfo else value.replace(tzinfo=timezone.utc)).astimezone(TEHRAN)
    return f"{jdatetime.date.fromgregorian(date=local.date()):%Y/%m/%d} {local:%H:%M}"


def _sheet(book, title, headers):
    sheet = book.create_sheet(title)
    sheet.sheet_view.rightToLeft = True
    sheet.freeze_panes = "A2"
    cells = []
    for index, header in enumerate(headers, 1):
        sheet.column_dimensions[get_column_letter(index)].width = 26
        cell = WriteOnlyCell(sheet, value=header)
        cell.font = Font(bold=True)
        cells.append(cell)
    sheet.append(cells)
    return sheet


def _append(sheet, values, fill=None):
    cells = []
    for value in values:
        if isinstance(value, str):
            cell = WriteOnlyCell(sheet, value=excel.INVALID_XLSX_TEXT.sub("", value))
            cell.data_type = "s"
            cell.number_format = "@"
        else:
            cell = WriteOnlyCell(sheet, value=value)
        if fill:
            cell.fill = PatternFill("solid", fgColor=fill)
        cells.append(cell)
    sheet.append(cells)


def coin_report(session, classroom_id):
    book = Workbook(write_only=True)
    summary = _sheet(book, "خلاصه سکه‌ها", ["کد ملی", "نام و نام خانوادگی", "وضعیت عضویت", "سکه در این کلاس"])
    history = _sheet(book, "ریز امتیازات", ["کد ملی", "نام و نام خانوادگی", "بخش امتیاز", "سکه", "زمان ثبت (شمسی)", "توضیح", "وضعیت"])
    totals = select(CoinAward.student_id, func.sum(NET_AMOUNT).label("total")).where(
        CoinAward.classroom_id == classroom_id, CoinAward.revoked.is_(False),
    ).group_by(CoinAward.student_id).subquery()
    roster = select(Student.national_id, Student.full_name, Student.active,
                    Enrollment.student_id, totals.c.total).outerjoin(totals, totals.c.student_id == Student.id).outerjoin(
        Enrollment, and_(Enrollment.student_id == Student.id, Enrollment.classroom_id == classroom_id),
    ).where(or_(Enrollment.student_id.is_not(None), totals.c.student_id.is_not(None))).order_by(
        Student.full_name, Student.id,
    )
    for national_id, name, active, member_id, total in session.execute(roster):
        status = "عضو سابق" if member_id is None else "فعال" if active else "غیرفعال"
        _append(summary, (national_id, name, status, total or 0))
    awards = select(Student.national_id, Student.full_name, CoinAward.category_title,
                    SIGNED_AMOUNT, CoinAward.created_at, CoinAward.reason).select_from(CoinAward).join(Student).where(
        CoinAward.classroom_id == classroom_id, CoinAward.revoked.is_(False),
    ).order_by(CoinAward.id.desc()).execution_options(yield_per=1000)
    for national_id, name, category, amount, created_at, reason in session.execute(awards):
        _append(history, (national_id, name, category, amount, _jalali(created_at), reason or "", "ثبت‌شده"),
                "FFC7CE" if amount < 0 else "FFE699")
    result = BytesIO()
    book.save(result)
    return result.getvalue()


def _coin_notice_payload(classroom, student, award):
    return {
        "chat_id": student.chat_id,
        "text": (f"➖ {award.amount:,} سکه از موجودی شما کسر شد.\n" if award.negative else
                 f"🪙 برای شما {award.amount:,} سکهٔ هادی ثبت شد.\n")
                + f"بخش: {public_coin_title(award.category_title)}\nکلاس: {classroom.title}\n"
                + (f"توضیح: {award.reason}\n" if award.reason else "")
                + "موجودی را در «سکه هادی» ببینید.",
    }


def _incoming_coin_media(message):
    for kind in ("photo", "sticker", *COIN_GIF_KINDS):
        item = message.get(kind)
        if kind == "photo" and isinstance(item, list) and item:
            item = item[-1]
        if not isinstance(item, dict):
            continue
        if kind == "document":
            mime_type, name = item.get("mime_type"), item.get("file_name")
            if not ((isinstance(mime_type, str) and mime_type.strip().lower() == "image/gif")
                    or (isinstance(name, str) and name.lower().endswith(".gif"))):
                continue
        file_id = item.get("file_id")
        if isinstance(file_id, str) and 1 <= len(file_id) <= 512:
            return kind, file_id
    return None


def _coin_gif_source(chat_id, message_id):
    if type(chat_id) is int and 0 < chat_id < 2 ** 63 and type(message_id) is int and 0 < message_id < 2 ** 63:
        return {"from_chat_id": chat_id, "message_id": message_id}
    return None


def deliver_coin_gif(api, method, payload):
    direct_payload = dict(payload)
    source = direct_payload.pop("_coin_gif_source")
    try:
        api.call(method, direct_payload)
    except BaleError as error:
        if error.code not in (400, 404, 405, 501):
            raise
        api.call("copyMessage", {"chat_id": direct_payload["chat_id"], **source})


def coin_delivery_payload(session, message):
    parts = (message.dedupe_key or "").split(":")
    if len(parts) != 3 or not all(re.fullmatch(r"[0-9]{1,19}", value) for value in parts[1:]):
        return None
    award_id, recipient_id = map(int, parts[1:])
    if not 0 < award_id <= 2147483647 or not enabled(session, "coins"):
        return None
    award = session.get(CoinAward, award_id)
    if award is None or award.revoked:
        return None
    student = session.get(Student, award.student_id)
    if (student is None or not student.active or student.bale_user_id != recipient_id
            or student.chat_id is None or student.chat_id != message.payload.get("chat_id")):
        return None
    classroom = session.get(Classroom, award.classroom_id)
    return _coin_notice_payload(classroom, student, award) if classroom is not None else None


class CoinsMixin:
    def coins_menu(self, session, chat_id, state, notice=None):
        self.set_state(state)
        heading = "🪙 مدیریت امتیازات و سکه‌های هادی"
        self.say(session, chat_id, f"{notice}\n\n{heading}" if notice else heading, _keyboard([
            [("ایجاد بخش امتیاز مثبت", "coins:new")],
            [("ایجاد بخش امتیاز منفی", "coins:newnegative")],
            [("ویرایش بخش‌های مثبت", "coins:managepositive:0")],
            [("ویرایش بخش‌های منفی", "coins:managenegative:0")],
            [("🏫 ثبت امتیاز و گزارش کلاس‌ها", "coins:classes:0")],
            [(PERSONAL_EDIT, "coins:editclasses:0")],
            [("🖼 عکس، استیکر یا گیف سکه", "coins:media")],
        ]))

    def coins_balance(self, session, chat_id, student_id):
        total = session.scalar(select(func.sum(NET_AMOUNT)).where(CoinAward.student_id == student_id)) or 0
        recent = session.execute(select(CoinAward, Classroom.title).join(Classroom).where(
            CoinAward.student_id == student_id, CoinAward.revoked.is_(False),
        ).order_by(CoinAward.id.desc()).limit(10)).all()
        media = session.get(Setting, "coin_media")
        if media:
            try:
                stored_media = json.loads(media.value)
            except ValueError:
                stored_media = None
            if isinstance(stored_media, list) and len(stored_media) in (2, 3):
                kind, file_id = stored_media[:2]
                if (isinstance(kind, str) and kind in COIN_MEDIA_METHODS
                        and isinstance(file_id, str) and 1 <= len(file_id) <= 512):
                    payload = {"chat_id": chat_id, kind: file_id}
                    if kind in COIN_GIF_KINDS and len(stored_media) == 3 and isinstance(stored_media[2], dict):
                        source = _coin_gif_source(stored_media[2].get("from_chat_id"), stored_media[2].get("message_id"))
                        if source:
                            payload["_coin_gif_source"] = source
                    self.queue(session, COIN_MEDIA_METHODS[kind], payload)
        lines = ["🪙 کیف سکه‌های هادی", f"\n💰 موجودی: {total:,} سکه"]
        if recent:
            lines.append("\n📋 آخرین امتیازهای شما:")
            lines.extend(f"\n{'➖' if award.negative else '➕'} {award.amount:,} سکه | {public_coin_title(award.category_title)}"
                         + f"\n🏫 کلاس: {title}"
                         + (f"\n📝 توضیح: {award.reason}" if award.reason else "")
                         for award, title in recent)
        else:
            lines.append("\n🌱 هنوز امتیازی برایتان ثبت نشده. اولین امتیازتان همین‌جا نمایش داده می‌شود!")
        self.say(session, chat_id, "\n".join(lines))

    def _coins_page(self, session, chat_id, query, page, prefix, heading, empty, button, back, controls=()):
        items = list(session.scalars(query.offset(page * PAGE_SIZE).limit(PAGE_SIZE + 1)))
        rows = [[button(item)] for item in items[:PAGE_SIZE]]
        navigation = []
        if page:
            navigation.append(("قبلی", f"{prefix}:{page - 1}"))
        if len(items) > PAGE_SIZE:
            navigation.append(("بعدی", f"{prefix}:{page + 1}"))
        if navigation:
            rows.append(navigation)
        rows.extend([[control] for control in controls])
        rows.append([("بازگشت", back)])
        self.say(session, chat_id, heading if items else empty, _keyboard(rows))

    def coins_admin_message(self, session, chat_id, user_id, state, text, message=None):
        mode = state.data["mode"]
        if not self.allow(session, chat_id, ["coins"]):
            self.set_state(state)
            return
        if mode == "coins_batch_upload":
            self.coins_batch_upload(session, chat_id, user_id, state, (message or {}).get("document"))
            return
        if mode == "coins_batch_confirm":
            self.say(session, chat_id, "برای ثبت گروهی از دکمهٔ تأیید استفاده کنید یا «لغو» بفرستید.")
            return
        if mode == "coins_media":
            if text == "-":
                stored = session.get(Setting, "coin_media")
                if stored:
                    session.delete(stored)
                notice = "✅ رسانهٔ سکه حذف شد."
            else:
                incoming = message or {}
                media = _incoming_coin_media(incoming)
                if media is None:
                    self.say(session, chat_id, "عکس، استیکر یا گیف بفرستید. گیف را می‌توانید به‌صورت فایل .gif هم بفرستید؛ برای حذف رسانه «-» را بفرستید.")
                    return
                source = (_coin_gif_source(chat_id, incoming.get("message_id"))
                          if media[0] in COIN_GIF_KINDS and not incoming.get("caption") else None)
                save_setting(session, "coin_media", json.dumps([*media, source] if source else media))
                label = {"photo": "عکس", "sticker": "استیکر"}.get(media[0], "گیف")
                notice = f"✅ {label} سکه ذخیره شد."
            self.coins_menu(session, chat_id, state, notice=notice)
            return
        if mode == "coins_adjust":
            self.coins_adjust(session, chat_id, user_id, state, text)
            return
        if mode == "coins_confirm" and state.data.get("negative"):
            pending = state.data
            if not class_access(session, self.config.admin_id, user_id, pending["classroom_id"], "coins"):
                self.set_state(state)
                return
            if not 1 <= len(text) <= 600 or excel.INVALID_XLSX_TEXT.search(text):
                self.say(session, chat_id, "توضیح معتبر و حداکثر ۶۰۰ نویسه بفرستید یا از دکمهٔ تأیید استفاده کنید.")
                return
            self.coin_award_preview(session, chat_id, state, {**pending, "reason": text})
            return
        if mode in ("coins_title", "coins_rename"):
            title = " ".join(text.translate(TITLE_TRANSLATION).split())
            if not 1 <= len(title) <= 80 or any(
                not char.isprintable() and char != "\u200c" for char in title
            ):
                self.say(session, chat_id, "نام بخش باید بین ۱ تا ۸۰ نویسهٔ قابل نمایش باشد.")
                return
            category_id = state.data.get("category_id")
            existing = session.scalar(select(CoinCategory.id).where(CoinCategory.title == title))
            if title in (NEGATIVE_TITLE, EXCEL_TITLE) or (existing is not None and existing != category_id):
                self.say(session, chat_id, "این نام قبلاً ثبت شده است. نام دیگری بفرستید.")
                return
            if mode == "coins_rename":
                category = session.get(CoinCategory, category_id)
                self.set_state(state)
                if category is None or category.title in (NEGATIVE_TITLE, EXCEL_TITLE):
                    self.say(session, chat_id, "این بخش پیدا نشد.")
                    return
                self.audit(session, user_id, "coin_category_rename", category_id=category.id,
                           previous_title=category.title, title=title)
                category.title = title
                self.say(session, chat_id, f"✅ نام بخش به «{title}» تغییر کرد؛ ثبت‌های قبلی بدون تغییر ماندند.",
                         _keyboard([[("مدیریت امتیازات", "coins:menu")]]))
                return
            self.set_state(state, mode="coins_amount", title=title, negative=state.data.get("negative", False))
            self.say(session, chat_id, f"برای «{title}» تعداد سکهٔ هر بار ثبت را بفرستید.")
        elif mode == "coins_amount":
            raw = excel.normalize(text)
            if not re.fullmatch(r"[0-9]{1,6}", raw) or not 1 <= int(raw) <= MAX_COINS_PER_AWARD:
                self.say(session, chat_id, f"یک عدد صحیح از ۱ تا {MAX_COINS_PER_AWARD:,} بفرستید.")
                return
            amount = int(raw)
            category_id = state.data.get("category_id")
            if category_id is None:
                title = state.data["title"]
                if session.scalar(select(CoinCategory.id).where(CoinCategory.title == title)) is not None:
                    self.set_state(state, mode="coins_title", negative=state.data.get("negative", False))
                    self.say(session, chat_id, "این نام قبلاً ثبت شده است. نام دیگری بفرستید.")
                    return
                category = CoinCategory(title=title, amount=amount, negative=state.data.get("negative", False))
                session.add(category)
                session.flush()
                self.audit(session, user_id, "coin_category_create", category_id=category.id, amount=amount)
            else:
                category = session.get(CoinCategory, category_id)
                if category is None:
                    self.set_state(state)
                    self.say(session, chat_id, "این بخش پیدا نشد.")
                    return
                self.audit(session, user_id, "coin_category_update", category_id=category.id,
                           previous_amount=category.amount, amount=amount)
                category.amount = amount
            self.set_state(state)
            self.say(session, chat_id, f"✅ «{category.title}»: {'−' if category.negative else '+'}{amount:,} سکه برای هر ثبت.",
                     _keyboard([[("مدیریت امتیازات", "coins:menu")]]))
        elif mode == "coins_revoke_confirm":
            self.say(session, chat_id, "برای پس گرفتن امتیاز، دکمهٔ «تأیید کسر امتیاز» یا «لغو» را بزنید.")
        else:
            self.say(session, chat_id, "برای ثبت امتیاز از دکمهٔ تأیید یا لغو استفاده کنید.")

    def coins_callback(self, session, chat_id, user_id, state, data):
        if not self.allow(session, chat_id, callback_features(data)):
            if state.data.get("mode", "").startswith("coins_"):
                self.set_state(state)
            return
        _, action, *args = data.split(":")
        admin = is_admin(session, user_id, self.config.admin_id)
        if not admin and action not in ("class", "categories", "students", "preview", "confirm", "negative", "custom", "deduct",
                                        "history", "personal", "records", "adjust", "editaward", "revoke",
                                        "confirmrevoke", "confirmadjust"):
            self.say(session, chat_id, "دسترسی مجاز نیست.")
            return
        if action == "confirm":
            if len(args) == 1:
                self._coins_confirm(session, chat_id, user_id, state, args[0])
            return
        if action == "batchconfirm":
            if len(args) == 1:
                self.coins_batch_confirm(session, chat_id, user_id, state, args[0])
            return
        if action == "confirmrevoke":
            if len(args) == 1:
                self._coins_confirm_revoke(session, chat_id, user_id, state, args[0])
            return
        if action == "confirmadjust":
            if len(args) == 1:
                self._coins_confirm_adjust(session, chat_id, user_id, state, args[0])
            return
        if action == "menu" and not args:
            self.coins_menu(session, chat_id, state)
            return
        if action == "media" and not args:
            self.set_state(state, mode="coins_media")
            self.say(session, chat_id, "عکس، استیکر یا گیف بدون کپشن بفرستید. فایل .gif هم پذیرفته می‌شود؛ برای حذف رسانه «-» را بفرستید.")
            return
        if action in ("new", "newnegative") and not args:
            negative = action == "newnegative"
            self.set_state(state, mode="coins_title", negative=negative)
            self.say(session, chat_id, "نام بخش امتیاز منفی را بفرستید؛ مثلاً تأخیر." if negative
                     else "نام بخش امتیاز مثبت را بفرستید؛ مثلاً فعالیت کلاسی.")
            return
        lengths = {"manage": 1, "managepositive": 1, "managenegative": 1,
                   "classes": 1, "editclasses": 1, "edit": 1, "rename": 1, "class": 1, "categories": 2,
                   "students": 3, "preview": 3, "report": 1, "batchtemplate": 1, "batchupload": 1, "negative": 2, "custom": 2,
                   "deduct": 2, "history": 2, "personal": 2, "records": 3, "adjust": 2, "editaward": 2, "revoke": 2}
        if lengths.get(action) != len(args) or not all(re.fullmatch(r"[0-9]{1,10}", arg) for arg in args):
            return
        ids = tuple(map(int, args))
        if any(value > 2147483647 for value in ids):
            return
        if not admin and not class_access(session, self.config.admin_id, user_id, ids[0], "coins"):
            self.say(session, chat_id, "مجوز ثبت سکه برای این کلاس ندارید.")
            return
        self.set_state(state)
        if action in ("manage", "managepositive", "managenegative"):
            query = select(CoinCategory).where(CoinCategory.title.not_in((NEGATIVE_TITLE, EXCEL_TITLE))).order_by(CoinCategory.id)
            label = "بخش‌های امتیاز"
            if action != "manage":
                negative = action == "managenegative"
                query = query.where(CoinCategory.negative.is_(negative))
                label += " منفی" if negative else " مثبت"
            self._coins_page(session, chat_id, query, ids[0], f"coins:{action}",
                             f"{label} | بخش موردنظر را برای ویرایش نام یا ارزش انتخاب کنید.",
                             f"هنوز بخشی در «{label}» تعریف نشده است.",
                             lambda item: (f"{'−' if item.negative else '+'}{item.amount:,} | {item.title}",
                                           f"coins:edit:{item.id}"), "coins:menu")
            return
        if action in ("edit", "rename"):
            category = session.get(CoinCategory, ids[0])
            if category and category.title not in (NEGATIVE_TITLE, EXCEL_TITLE):
                if action == "rename":
                    self.set_state(state, mode="coins_rename", category_id=category.id)
                    self.say(session, chat_id, f"نام جدید بخش «{category.title}» را بفرستید.")
                else:
                    self.set_state(state, mode="coins_amount", category_id=category.id)
                    self.say(session, chat_id, f"«{category.title}» اکنون {category.amount:,} سکه دارد. "
                             "تعداد جدید را بفرستید یا «ویرایش نام» را بزنید؛ ثبت‌های قبلی تغییر نمی‌کنند.",
                             _keyboard([[("ویرایش نام", f"coins:rename:{category.id}")]]))
            else:
                self.say(session, chat_id, "این بخش پیدا نشد.")
            return
        if action in ("classes", "editclasses"):
            personal = action == "editclasses"
            self._coins_page(session, chat_id, select(Classroom).order_by(Classroom.id), ids[0], f"coins:{action}",
                             "کلاس را انتخاب کنید.", "کلاسی برای نمایش وجود ندارد.",
                             lambda item: (item.title, f"coins:personal:{item.id}:0" if personal
                                           else f"coins:class:{item.id}"), "coins:menu")
            return
        classroom = session.get(Classroom, ids[0])
        if classroom is None:
            self.say(session, chat_id, "این کلاس پیدا نشد.")
            return
        if action == "class":
            rows = [[("ثبت امتیاز مثبت", f"coins:categories:{classroom.id}:0"),
                     ("ثبت امتیاز منفی", f"coins:negative:{classroom.id}:0")],
                    [(PERSONAL_EDIT, f"coins:personal:{classroom.id}:0")]]
            if admin and enabled(session, "excel"):
                rows.append([("📄 دریافت نمونهٔ ثبت گروهی امتیاز", f"coins:batchtemplate:{classroom.id}"),
                             ("📤 بارگذاری اکسل امتیاز", f"coins:batchupload:{classroom.id}")])
                rows.append([("📥 اکسل سکه‌های کلاس", f"coins:report:{classroom.id}")])
            rows.append([("بازگشت به کلاس‌ها", "coins:classes:0" if admin else "ed:classes:0")])
            self.say(session, chat_id, f"امتیازات کلاس «{classroom.title}»", _keyboard(rows))
        elif action in ("batchtemplate", "batchupload"):
            categories = positive_coin_categories(session)
            if not categories:
                self.say(session, chat_id, "ابتدا در منوی امتیازات دست‌کم یک بخش مثبت بسازید.")
            elif action == "batchtemplate":
                rows = ((student.national_id, student.full_name) for student in members(session, classroom.id))
                self.meeting_document(session, chat_id, excel.workbook(
                    "coin_awards", rows, classroom.id, coin_categories=categories,
                ), f"coins-import-{classroom.id}.xlsx",
                    f"کلاس «{classroom.title}» | در هر ستون بخش مثبت، تعداد دفعات ثبت را وارد کنید؛ "
                    "مثلاً ۱ برای یک بار. سلول خالی یا صفر یعنی ثبت نشود.")
            else:
                self.set_state(state, mode="coins_batch_upload", classroom_id=classroom.id)
                self.say(session, chat_id, f"فایل اکسل امتیازهای مثبت کلاس «{classroom.title}» را بفرستید.")
        elif action == "report":
            date, jalali = excel.today()
            self.queue(session, "sendDocument", {
                "chat_id": chat_id, "caption": f"📊 گزارش سکه‌ها | {classroom.title} | {jalali}",
                "_file": {"name": f"coins-{classroom.id}-{date.isoformat()}.xlsx",
                          "content": base64.b64encode(coin_report(session, classroom.id)).decode("ascii")},
            })
        elif action in ("categories", "negative"):
            negative = action == "negative"
            query = select(CoinCategory).where(CoinCategory.title.not_in((NEGATIVE_TITLE, EXCEL_TITLE)),
                                              CoinCategory.negative.is_(negative)).order_by(CoinCategory.id)
            self._coins_page(session, chat_id, query, ids[1], f"coins:{action}:{classroom.id}",
                             f"بخش امتیاز برای «{classroom.title}» را انتخاب کنید.",
                             "هنوز دسته‌ای تعریف نشده است." if negative else
                             "بخشی برای نمایش وجود ندارد. در منوی امتیازات ابتدا یک بخش بسازید.",
                             lambda item: (f"{item.title} | {'−' if negative else '+'}{item.amount:,} سکه",
                                           f"coins:students:{classroom.id}:{item.id}:0"),
                             f"coins:class:{classroom.id}",
                             [("کسر با مقدار دلخواه", f"coins:custom:{classroom.id}:0")] if negative else ())
        elif action == "custom":
            roster = select(Student).join(Enrollment).where(Enrollment.classroom_id == classroom.id, Student.active.is_(True))
            self._coins_page(session, chat_id, roster.order_by(Student.full_name, Student.id), ids[1],
                             f"coins:custom:{classroom.id}", "دانش‌آموز را برای ثبت امتیاز منفی انتخاب کنید.",
                             "دانش‌آموز فعالی وجود ندارد.", lambda item: (item.full_name, f"coins:deduct:{classroom.id}:{item.id}"),
                             f"coins:negative:{classroom.id}:0")
        elif action == "personal":
            has_award = select(CoinAward.id).where(
                CoinAward.classroom_id == classroom.id, CoinAward.student_id == Student.id, CoinAward.revoked.is_(False),
            ).exists()
            roster = select(Student).where(has_award).order_by(Student.full_name, Student.id)
            self._coins_page(session, chat_id, roster, ids[1], f"coins:personal:{classroom.id}",
                             f"{PERSONAL_EDIT} | کلاس «{classroom.title}»\nدانش‌آموز را انتخاب کنید.",
                             "در این کلاس هنوز امتیازی ثبت نشده است.",
                             lambda item: (f"{item.full_name} | {item.national_id}",
                                           f"coins:records:{classroom.id}:{item.id}:0"),
                             f"coins:class:{classroom.id}")
        elif action == "records":
            student = session.get(Student, ids[1])
            if student is None:
                return
            query = select(CoinAward).where(
                CoinAward.classroom_id == classroom.id, CoinAward.student_id == student.id, CoinAward.revoked.is_(False),
            ).order_by(CoinAward.id.desc())
            self._coins_page(session, chat_id, query, ids[2], f"coins:records:{classroom.id}:{student.id}",
                             f"امتیازهای «{student.full_name}» | کلاس «{classroom.title}»\nثبت موردنظر را انتخاب کنید.",
                             "برای این دانش‌آموز در این کلاس امتیازی ثبت نشده است.",
                             lambda award: (f"#{award.id} | {'−' if award.negative else '+'}{award.amount:,} | "
                                            f"{award.category_title[:28]} | {_jalali(award.created_at)}",
                                            f"coins:adjust:{classroom.id}:{award.id}"),
                             f"coins:personal:{classroom.id}:0")
        elif action == "history":
            query = select(CoinAward).join(Student).where(
                CoinAward.classroom_id == classroom.id, CoinAward.revoked.is_(False),
            ).order_by(CoinAward.id.desc())
            self._coins_page(session, chat_id, query, ids[1], f"coins:history:{classroom.id}", "سابقه را برای ویرایش انتخاب کنید.",
                             "سابقه‌ای ثبت نشده است.",
                             lambda award: (f"{'−' if award.negative else '+'}{award.amount} | {session.get(Student, award.student_id).full_name[:45]}",
                                            f"coins:adjust:{classroom.id}:{award.id}"), f"coins:class:{classroom.id}")
        elif action in ("deduct", "adjust", "editaward", "revoke"):
            award = None if action == "deduct" else session.get(CoinAward, ids[1])
            if action != "deduct" and (award is None or award.classroom_id != classroom.id):
                return
            student = session.get(Student, award.student_id) if award else active_member(session, classroom.id, ids[1])
            if student is None:
                return
            if award:
                back = ("بازگشت به امتیازهای دانش‌آموز", f"coins:records:{classroom.id}:{student.id}:0")
                details = (
                    f"دانش‌آموز: {student.full_name}\nکلاس: {classroom.title}"
                    f"\nثبت شمارهٔ {award.id} | {_jalali(award.created_at)}"
                    f"\nبخش: {award.category_title}\nمقدار: {'−' if award.negative else '+'}{award.amount:,} سکه"
                    + (f"\nتوضیح: {award.reason}" if award.reason else "")
                )
                if award.revoked:
                    self.say(session, chat_id, details + "\nاین امتیاز قبلاً پس گرفته شده است.", _keyboard([[back]]))
                    return
                if action == "editaward":
                    self.set_state(state, mode="coins_adjust", classroom_id=classroom.id, student_id=student.id, award_id=award.id)
                    self.say(session, chat_id, details + "\n\nتعداد جدید را بنویسید. در خط دوم می‌توانید توضیح بنویسید.",
                             _keyboard([[("لغو", f"coins:adjust:{classroom.id}:{award.id}")]]))
                    return
                if action == "revoke":
                    if award.negative:
                        self.say(session, chat_id, "این گزینه فقط برای پس گرفتن امتیاز مثبت است.", _keyboard([[back]]))
                        return
                    nonce = secrets.token_hex(8)
                    self.set_state(state, mode="coins_revoke_confirm", nonce=nonce, classroom_id=classroom.id,
                                   student_id=student.id, award_id=award.id, amount=award.amount)
                    self.say(session, chat_id, details + f"\n\nبا تأیید، دقیقاً {award.amount:,} سکه از موجودی کم می‌شود.",
                             _keyboard([[("✅ تأیید کسر امتیاز", f"coins:confirmrevoke:{nonce}"),
                                         ("لغو", f"coins:adjust:{classroom.id}:{award.id}")]]))
                    return
                rows = []
                if not award.negative:
                    rows.append([("پس گرفتن همین امتیاز", f"coins:revoke:{classroom.id}:{award.id}")])
                rows.extend([[("ویرایش دستی مقدار", f"coins:editaward:{classroom.id}:{award.id}")], [back]])
                self.say(session, chat_id, details, _keyboard(rows))
                return
            self.set_state(state, mode="coins_adjust", classroom_id=classroom.id, student_id=student.id,
                           award_id=None)
            self.say(session, chat_id, f"امتیاز «{student.full_name}»\nتعداد سکه برای کسر را به صورت عدد مثبت بنویسید."
                     "\nدر خط دوم می‌توانید توضیح بنویسید.")
        else:
            category = session.get(CoinCategory, ids[1])
            if category is None or category.title in (NEGATIVE_TITLE, EXCEL_TITLE):
                self.say(session, chat_id, "این بخش پیدا نشد.")
                return
            roster = select(Student).join(Enrollment).where(
                Enrollment.classroom_id == classroom.id, Student.active.is_(True),
            )
            if action == "students":
                self._coins_page(session, chat_id, roster.order_by(Student.full_name, Student.id), ids[2],
                                 f"coins:students:{classroom.id}:{category.id}", "دانش‌آموز را انتخاب کنید.",
                                 "دانش‌آموز فعالی برای نمایش وجود ندارد.",
                                 lambda item: (f"{item.full_name} | {item.national_id}",
                                               f"coins:preview:{classroom.id}:{category.id}:{item.id}"),
                                 f"coins:{'negative' if category.negative else 'categories'}:{classroom.id}:0")
            elif action == "preview":
                student = session.scalar(roster.where(Student.id == ids[2]))
                if student is None:
                    self.say(session, chat_id, "این دانش‌آموز عضو فعال این کلاس نیست.")
                    return
                self.coin_award_preview(session, chat_id, state, {
                    "classroom_id": classroom.id, "student_id": student.id, "category_id": category.id,
                    "category_title": category.title, "amount": category.amount, "negative": category.negative,
                })

    def coins_batch_students(self, session, classroom_id, rows):
        roster = {student.national_id: student for student in members(session, classroom_id)}
        students = []
        for row in rows:
            student = roster.get(row["national_id"])
            if student is None or row.get("student_id", student.id) != student.id:
                raise excel.ExcelError(f"ردیف {row['row_number']}: دانش‌آموز عضو فعال این کلاس نیست یا پرونده تغییر کرده است.")
            students.append(student)
        return students

    def coins_batch_upload(self, session, chat_id, user_id, state, document):
        if not is_admin(session, user_id, self.config.admin_id):
            return
        classroom_id = state.data["classroom_id"]
        classroom = session.get(Classroom, classroom_id)
        if classroom is None:
            self.set_state(state)
            self.say(session, chat_id, "این کلاس پیدا نشد.")
            return
        if not isinstance(document, dict) or not document:
            self.say(session, chat_id, "فایل xlsx تکمیل‌شدهٔ همین کلاس را بفرستید.")
            return
        try:
            categories = positive_coin_categories(session)
            rows = excel.parse(self.api.download(document), "coin_awards", classroom_id, self.config.max_excel_rows,
                               coin_categories=categories)["rows"]
            students = self.coins_batch_students(session, classroom_id, rows)
        except BaleError as error:
            if error.code not in (400, 403, 404):
                raise
            self.say(session, chat_id, "دانلود فایل انجام نشد؛ دوباره ارسال کنید.")
            return
        except ValueError as error:
            self.say(session, chat_id, f"امتیازها ثبت نشد: {error}")
            return
        nonce = secrets.token_hex(8)
        self.set_state(state, mode="coins_batch_confirm", classroom_id=classroom_id, nonce=nonce,
                       category_signature=excel.coin_category_signature(categories),
                       rows=[{**row, "student_id": student.id} for row, student in zip(rows, students)])
        totals = [sum(award["amount"] for award in row["awards"]) for row in rows]
        sample = "\n".join(f"{student.full_name} | {total:,} سکه" for student, total in zip(students[:5], totals[:5]))
        remaining = f"\nو {len(rows) - 5:,} دانش‌آموز دیگر" if len(rows) > 5 else ""
        self.say(session, chat_id, f"کلاس: {classroom.title}\nتعداد دانش‌آموز: {len(rows):,}\n"
                 f"مجموع سکهٔ افزوده: {sum(totals):,}\n\n{sample}{remaining}\n\n"
                 "تأیید دوبارهٔ همین فایل پس از بارگذاری مجدد، امتیاز تازه اضافه می‌کند.",
                 _keyboard([[("تأیید ثبت گروهی", f"coins:batchconfirm:{nonce}"), ("لغو", "cancel")]]))

    def coins_batch_confirm(self, session, chat_id, user_id, state, nonce):
        pending = state.data
        if not is_admin(session, user_id, self.config.admin_id):
            return
        if pending.get("mode") != "coins_batch_confirm" or pending.get("nonce") != nonce:
            self.say(session, chat_id, "این درخواست معتبر نیست یا قبلاً پردازش شده است.")
            return
        self.set_state(state)
        classroom = session.get(Classroom, pending["classroom_id"])
        if classroom is None:
            self.say(session, chat_id, "ثبت انجام نشد؛ کلاس دیگر وجود ندارد.")
            return
        rows = pending["rows"]
        categories = positive_coin_categories(session)
        if pending.get("category_signature") != excel.coin_category_signature(categories):
            self.say(session, chat_id, "بخش‌های مثبت تغییر کرده‌اند؛ هیچ امتیازی ثبت نشد. نمونهٔ تازه را بگیرید.")
            return
        try:
            students = self.coins_batch_students(session, classroom.id, rows)
        except excel.ExcelError as error:
            self.say(session, chat_id, f"هیچ امتیازی ثبت نشد: {error}")
            return
        titles = {category_id: title for category_id, title, _ in categories}
        entries = [
            (CoinAward(classroom_id=classroom.id, student_id=student.id, category_id=award["category_id"],
                       category_title=titles[award["category_id"]], amount=award["amount"], actor_id=user_id,
                       reason=row["reason"]), student)
            for row, student in zip(rows, students)
            for award in row["awards"]
        ]
        awards = [award for award, _ in entries]
        session.add_all(awards)
        session.flush()
        for award, student in entries:
            self.coin_award_notice(session, classroom, student, award)
        self.audit(session, user_id, "coin_awards_import", classroom_id=classroom.id, count=len(awards),
                   total=sum(award.amount for award in awards))
        self.say(session, chat_id, f"✅ برای {len(students):,} دانش‌آموز کلاس «{classroom.title}» امتیاز ثبت شد.",
                 _keyboard([[("بازگشت به امتیازات کلاس", f"coins:class:{classroom.id}")]]))

    def coin_award_preview(self, session, chat_id, state, pending):
        classroom = session.get(Classroom, pending["classroom_id"])
        student = active_member(session, pending["classroom_id"], pending["student_id"])
        if not student or not classroom:
            self.set_state(state)
            self.say(session, chat_id, "دانش‌آموز دیگر عضو فعال کلاس نیست.")
            return
        nonce = secrets.token_hex(8)
        self.set_state(state, **{**pending, "mode": "coins_confirm", "nonce": nonce})
        reason = pending.get("reason")
        self.say(session, chat_id, f"{'کسر' if pending['negative'] else 'ثبت'} {pending['amount']:,} سکه برای «{student.full_name}» تأیید شود؟"
                 f"\nکلاس: {classroom.title}\nبخش: {pending.get('category_title') or NEGATIVE_TITLE}"
                 + (f"\nتوضیح: {reason}" if reason else "\nدر صورت نیاز، قبل از تأیید توضیح را بفرستید."
                    if pending["negative"] else ""),
                 _keyboard([[("✅ تأیید ثبت", f"coins:confirm:{nonce}"), ("لغو", f"coins:class:{classroom.id}")]]))

    def coins_adjust(self, session, chat_id, user_id, state, text):
        data = state.data
        room_id, student_id = data["classroom_id"], data["student_id"]
        if not class_access(session, self.config.admin_id, user_id, room_id, "coins"):
            self.set_state(state)
            self.say(session, chat_id, "مجوز ثبت یا ویرایش امتیاز برای این کلاس ندارید.")
            return
        amount, _, reason = text.partition("\n")
        amount, reason = excel.normalize(amount), reason.strip()
        if (not re.fullmatch(r"[0-9]{1,6}", amount) or not 1 <= int(amount) <= MAX_COINS_PER_AWARD
                or len(reason) > 600 or excel.INVALID_XLSX_TEXT.search(reason)):
            self.say(session, chat_id, "تعداد معتبر و در صورت نیاز توضیح حداکثر ۶۰۰ نویسه بفرستید.")
            return
        if data["award_id"] is None:
            self.coin_award_preview(session, chat_id, state, {"classroom_id": room_id, "student_id": student_id,
                                    "category_id": None, "negative": True, "amount": int(amount), "reason": reason or None})
            return
        award = session.get(CoinAward, data["award_id"])
        if award is None or (award.classroom_id, award.student_id) != (room_id, student_id) or award.revoked:
            self.set_state(state)
            self.say(session, chat_id, "این ثبت دیگر قابل ویرایش نیست.")
            return
        nonce = secrets.token_hex(8)
        new_amount = int(amount)
        new_reason = reason or award.reason
        self.set_state(state, **{**data, "nonce": nonce, "amount": new_amount, "reason": new_reason,
                                "previous_amount": award.amount, "previous_reason": award.reason})
        sign = "−" if award.negative else "+"
        self.say(session, chat_id,
                 f"ویرایش ثبت شمارهٔ {award.id} | {award.category_title}"
                 f"\nمقدار فعلی: {sign}{award.amount:,} سکه\nمقدار جدید: {sign}{new_amount:,} سکه"
                 + (f"\nتوضیح: {new_reason}" if new_reason else ""),
                 _keyboard([[("✅ تأیید امتیاز ویرایش‌شده", f"coins:confirmadjust:{nonce}"),
                             ("لغو", f"coins:adjust:{room_id}:{award.id}")]]))

    def _coins_confirm_adjust(self, session, chat_id, user_id, state, nonce):
        pending = state.data
        if pending.get("mode") != "coins_adjust" or pending.get("nonce") != nonce:
            self.say(session, chat_id, "درخواست معتبر نیست یا قبلاً پردازش شده است.")
            return
        self.set_state(state)
        room_id, student_id = pending["classroom_id"], pending["student_id"]
        if not class_access(session, self.config.admin_id, user_id, room_id, "coins"):
            self.say(session, chat_id, "مجوز ویرایش امتیاز برای این کلاس ندارید.")
            return
        award = session.get(CoinAward, pending["award_id"], with_for_update=True)
        back = _keyboard([[("بازگشت به امتیازهای دانش‌آموز", f"coins:records:{room_id}:{student_id}:0")]])
        if award is None or (award.classroom_id, award.student_id) != (room_id, student_id) or award.revoked:
            self.say(session, chat_id, "این ثبت دیگر قابل ویرایش نیست.", back)
            return
        if (award.amount, award.reason) != (pending["previous_amount"], pending["previous_reason"]):
            self.say(session, chat_id, "این ثبت تغییر کرده است. برای ویرایش، دوباره آن را انتخاب کنید.", back)
            return
        award.amount = pending["amount"]
        award.reason = pending["reason"]
        self.audit(session, user_id, "coin_award_adjust", award_id=award.id,
                   previous_amount=pending["previous_amount"], amount=award.amount)
        self.say(session, chat_id, "✅ امتیاز ویرایش‌شده تأیید شد و موجودی به‌روز شد.", back)

    def _coins_confirm_revoke(self, session, chat_id, user_id, state, nonce):
        pending = state.data
        if pending.get("mode") != "coins_revoke_confirm" or pending.get("nonce") != nonce:
            self.say(session, chat_id, "این تأیید دیگر معتبر نیست. برای درخواست جدید، ثبت را دوباره باز کنید.")
            return
        self.set_state(state)
        room_id, student_id = pending["classroom_id"], pending["student_id"]
        if not class_access(session, self.config.admin_id, user_id, room_id, "coins"):
            self.say(session, chat_id, "مجوز ویرایش امتیاز برای این کلاس ندارید.")
            return
        award = session.get(CoinAward, pending["award_id"], with_for_update=True)
        if award is None or (award.classroom_id, award.student_id) != (room_id, student_id) or award.negative:
            self.say(session, chat_id, "این ثبت امتیاز مثبت پیدا نشد.")
            return
        back = _keyboard([[("بازگشت به امتیازهای دانش‌آموز", f"coins:records:{room_id}:{student_id}:0")]])
        if award.revoked:
            self.say(session, chat_id, "این امتیاز قبلاً پس گرفته شده است.", back)
            return
        if award.amount != pending["amount"]:
            self.say(session, chat_id, "مقدار امتیاز تغییر کرده است. ثبت را دوباره انتخاب کنید.", back)
            return
        award.revoked = True
        session.flush()
        balance = session.scalar(select(func.sum(NET_AMOUNT)).where(
            CoinAward.student_id == student_id, CoinAward.classroom_id == room_id,
        )) or 0
        self.audit(session, user_id, "coin_award_revoke", award_id=award.id, amount=award.amount)
        self.say(session, chat_id, f"✅ همان {award.amount:,} سکه از موجودی دانش‌آموز کم شد."
                 f"\nموجودی جدید در این کلاس: {balance:,} سکه\nسابقهٔ این ثبت باقی می‌ماند.", back)

    def _coins_confirm(self, session, chat_id, user_id, state, nonce):
        pending = state.data
        if pending.get("mode") != "coins_confirm" or pending.get("nonce") != nonce:
            self.say(session, chat_id, "درخواست معتبر نیست یا قبلاً پردازش شده است.")
            return
        self.set_state(state)
        if not class_access(session, self.config.admin_id, user_id, pending["classroom_id"], "coins"):
            self.say(session, chat_id, "مجوز ثبت سکه برای این کلاس ندارید.")
            return
        classroom = session.get(Classroom, pending["classroom_id"])
        category_id = pending["category_id"]
        category = session.get(CoinCategory, category_id) if category_id is not None else None
        student = session.get(Student, pending["student_id"])
        if (classroom is None or student is None or not student.active
                or session.get(Enrollment, (classroom.id, student.id)) is None):
            self.say(session, chat_id, "ثبت انجام نشد؛ دانش‌آموز دیگر عضو فعال این کلاس نیست.")
            return
        negative = pending.get("negative", False)
        if category_id is not None and (category is None or category.amount != pending["amount"] or category.negative != negative):
            self.say(session, chat_id, "ارزش بخش تغییر کرده است. ثبت امتیاز را دوباره شروع کنید.")
            return
        if category is not None and category.title != pending.get("category_title"):
            self.say(session, chat_id, "نام بخش تغییر کرده است یا پیش‌نمایش قدیمی است. ثبت امتیاز را دوباره شروع کنید.")
            return
        if category_id is None:
            if not negative:
                return
            category = session.scalar(select(CoinCategory).where(CoinCategory.title == NEGATIVE_TITLE))
            if category is None:
                category = CoinCategory(title=NEGATIVE_TITLE, amount=1, negative=True)
                session.add(category)
                session.flush()
        award = CoinAward(classroom_id=classroom.id, student_id=student.id, category_id=category.id,
                          category_title=category.title, amount=pending["amount"], actor_id=user_id, negative=negative,
                          reason=pending.get("reason"))
        session.add(award)
        session.flush()
        linked = self.coin_award_notice(session, classroom, student, award)
        self.say(session, chat_id, f"✅ {award.amount:,} سکه {'از موجودی' if negative else 'برای'} «{student.full_name}» "
                 f"{'کم شد' if negative else 'ثبت شد'}.\n"
                 + ("اعلان در صف ارسال قرار گرفت." if linked else "حساب دانش‌آموز متصل نیست؛ اعلان ارسال نمی‌شود."),
                 _keyboard([[("ثبت امتیاز دیگر در این کلاس", f"coins:{'negative' if negative else 'categories'}:{classroom.id}:0")]]))

    def coin_award_notice(self, session, classroom, student, award):
        linked = student.chat_id is not None and student.bale_user_id is not None
        if linked:
            session.add(Outbox(method="sendMessage", dedupe_key=f"coins:{award.id}:{student.bale_user_id}",
                               payload=_coin_notice_payload(classroom, student, award)))
        return linked
