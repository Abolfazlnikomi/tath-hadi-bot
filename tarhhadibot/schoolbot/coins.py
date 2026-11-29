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
from openpyxl.cell.cell import ILLEGAL_CHARACTERS_RE
from openpyxl.styles import Font, PatternFill
from openpyxl.utils import get_column_letter
from sqlalchemy import and_, case, func, or_, select

from . import excel
from .education_access import active_member, class_access
from .preferences import is_admin, save_setting
from .features import callback_features, enabled
from .models import MAX_COINS_PER_AWARD, Classroom, CoinAward, CoinCategory, Enrollment, Outbox, Setting, Student


PAGE_SIZE = 10
TEHRAN = ZoneInfo("Asia/Tehran")
TITLE_TRANSLATION = str.maketrans("يك", "یک")
NEGATIVE_TITLE = "کسر سکه"
NET_AMOUNT = case((CoinAward.negative.is_(True), -CoinAward.amount), else_=CoinAward.amount)


def _keyboard(rows):
    return {"inline_keyboard": [[{"text": label, "callback_data": data} for label, data in row] for row in rows]}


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
            cell = WriteOnlyCell(sheet, value=ILLEGAL_CHARACTERS_RE.sub("", value))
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
    history = _sheet(book, "ریز امتیازات", ["کد ملی", "نام و نام خانوادگی", "بخش امتیاز", "سکه", "زمان ثبت (شمسی)", "توضیح"])
    totals = select(CoinAward.student_id, func.sum(NET_AMOUNT).label("total")).where(
        CoinAward.classroom_id == classroom_id,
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
                    NET_AMOUNT, CoinAward.created_at, CoinAward.reason).select_from(CoinAward).join(Student).where(
        CoinAward.classroom_id == classroom_id,
    ).order_by(CoinAward.id.desc()).execution_options(yield_per=1000)
    for national_id, name, category, amount, created_at, reason in session.execute(awards):
        _append(history, (national_id, name, category, amount, _jalali(created_at), reason or ""),
                "FFC7CE" if amount < 0 else "FFE699")
    result = BytesIO()
    book.save(result)
    return result.getvalue()


def valid_coin_delivery(session, message):
    _, award_id, recipient_id = message.dedupe_key.split(":")
    award = session.get(CoinAward, int(award_id))
    student = session.get(Student, award.student_id) if award else None
    return (enabled(session, "coins") and student is not None and student.active and student.bale_user_id == int(recipient_id)
            and student.chat_id == message.payload.get("chat_id"))


class CoinsMixin:
    def coins_menu(self, session, chat_id, state):
        self.set_state(state)
        self.say(session, chat_id, "🪙 مدیریت امتیازات و سکه‌های هادی", _keyboard([
            [("➕ ایجاد بخش امتیاز", "coins:new"), ("⚙️ ویرایش ارزش بخش‌ها", "coins:manage:0")],
            [("🟥 ایجاد بخش امتیاز منفی", "coins:newnegative")],
            [("🏫 ثبت امتیاز و گزارش کلاس‌ها", "coins:classes:0")],
            [("🖼 تصویر یا استیکر سکه", "coins:media")],
        ]))

    def coins_balance(self, session, chat_id, student_id):
        total = session.scalar(select(func.sum(NET_AMOUNT)).where(CoinAward.student_id == student_id)) or 0
        recent = session.execute(select(CoinAward, Classroom.title).join(Classroom).where(
            CoinAward.student_id == student_id,
        ).order_by(CoinAward.id.desc()).limit(10)).all()
        media = session.get(Setting, "coin_media")
        if media:
            kind, file_id = json.loads(media.value)
            self.queue(session, "sendPhoto" if kind == "photo" else "sendSticker", {"chat_id": chat_id, kind: file_id})
        lines = [f"موجودی: {total:,}"]
        if recent:
            lines.append("\nآخرین امتیازها:")
            lines.extend(f"{'🟥 −' if award.negative else '🟨 +'}{award.amount:,} | {award.category_title} | {title}"
                         + (f" | {award.reason}" if award.reason else "")
                         for award, title in recent)
        else:
            lines.append("هنوز امتیازی برای شما ثبت نشده است.")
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
        if mode == "coins_media":
            media = session.get(Setting, "coin_media")
            if text == "-":
                if media:
                    session.delete(media)
            else:
                photos = (message or {}).get("photo")
                kind, item = ("photo", photos[-1]) if isinstance(photos, list) and photos else ("sticker", (message or {}).get("sticker"))
                file_id = item.get("file_id") if isinstance(item, dict) else None
                if not isinstance(file_id, str) or not 1 <= len(file_id) <= 512:
                    self.say(session, chat_id, "عکس یا استیکر بفرستید؛ برای حذف «-» را بفرستید.")
                    return
                save_setting(session, "coin_media", json.dumps([kind, file_id]))
            self.coins_menu(session, chat_id, state)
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
        if mode == "coins_title":
            title = " ".join(text.translate(TITLE_TRANSLATION).split())
            if not 1 <= len(title) <= 80 or any(
                not char.isprintable() and char != "\u200c" for char in title
            ):
                self.say(session, chat_id, "نام بخش باید بین ۱ تا ۸۰ نویسهٔ قابل نمایش باشد.")
                return
            if title == NEGATIVE_TITLE or session.scalar(select(CoinCategory.id).where(CoinCategory.title == title)) is not None:
                self.say(session, chat_id, "این نام قبلاً ثبت شده است. نام دیگری بفرستید.")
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
                                        "history", "adjust"):
            self.say(session, chat_id, "دسترسی مجاز نیست.")
            return
        if action == "confirm":
            if len(args) == 1:
                self._coins_confirm(session, chat_id, user_id, state, args[0])
            return
        if action == "menu" and not args:
            self.coins_menu(session, chat_id, state)
            return
        if action == "media" and not args:
            self.set_state(state, mode="coins_media")
            self.say(session, chat_id, "عکس یا استیکر دلخواه را بفرستید؛ برای حذف تصویر «-» را بفرستید.")
            return
        if action in ("new", "newnegative") and not args:
            negative = action == "newnegative"
            self.set_state(state, mode="coins_title", negative=negative)
            self.say(session, chat_id, "نام بخش امتیاز منفی را بفرستید؛ مثلاً تأخیر." if negative
                     else "نام بخش امتیاز را بفرستید؛ مثلاً فعالیت کلاسی.")
            return
        lengths = {"manage": 1, "classes": 1, "edit": 1, "class": 1, "categories": 2,
                   "students": 3, "preview": 3, "report": 1, "negative": 2, "custom": 2, "deduct": 2, "history": 2, "adjust": 2}
        if lengths.get(action) != len(args) or not all(re.fullmatch(r"[0-9]{1,10}", arg) for arg in args):
            return
        ids = tuple(map(int, args))
        if any(value > 2147483647 for value in ids):
            return
        if not admin and not class_access(session, self.config.admin_id, user_id, ids[0], "coins"):
            self.say(session, chat_id, "مجوز ثبت سکه برای این کلاس ندارید.")
            return
        self.set_state(state)
        if action == "manage":
            self._coins_page(session, chat_id, select(CoinCategory).where(CoinCategory.title != NEGATIVE_TITLE).order_by(CoinCategory.id), ids[0], "coins:manage",
                             "بخش موردنظر را برای ویرایش انتخاب کنید.", "بخشی برای نمایش وجود ندارد.",
                             lambda item: (f"{'🟥 −' if item.negative else '🟨 +'}{item.amount:,} | {item.title}",
                                           f"coins:edit:{item.id}"), "coins:menu")
            return
        if action == "edit":
            category = session.get(CoinCategory, ids[0])
            if category and category.title != NEGATIVE_TITLE:
                self.set_state(state, mode="coins_amount", category_id=category.id)
                self.say(session, chat_id, f"«{category.title}» اکنون {category.amount:,} سکه دارد. "
                         "تعداد جدید را بفرستید؛ ثبت‌های قبلی تغییر نمی‌کنند.")
            else:
                self.say(session, chat_id, "این بخش پیدا نشد.")
            return
        if action == "classes":
            self._coins_page(session, chat_id, select(Classroom).order_by(Classroom.id), ids[0], "coins:classes",
                             "کلاس را انتخاب کنید.", "کلاسی برای نمایش وجود ندارد.",
                             lambda item: (item.title, f"coins:class:{item.id}"), "coins:menu")
            return
        classroom = session.get(Classroom, ids[0])
        if classroom is None:
            self.say(session, chat_id, "این کلاس پیدا نشد.")
            return
        if action == "class":
            rows = [[("🟨 ثبت امتیاز مثبت", f"coins:categories:{classroom.id}:0"),
                     ("🟥 ثبت امتیاز منفی", f"coins:negative:{classroom.id}:0")],
                    [("ویرایش امتیازهای ثبت‌شده", f"coins:history:{classroom.id}:0")]]
            if admin and enabled(session, "excel"):
                rows.append([("📥 اکسل سکه‌های کلاس", f"coins:report:{classroom.id}")])
            rows.append([("بازگشت به کلاس‌ها", "coins:classes:0" if admin else "ed:classes:0")])
            self.say(session, chat_id, f"امتیازات کلاس «{classroom.title}»", _keyboard(rows))
        elif action == "report":
            date, jalali = excel.today()
            self.queue(session, "sendDocument", {
                "chat_id": chat_id, "caption": f"📊 گزارش سکه‌ها | {classroom.title} | {jalali}",
                "_file": {"name": f"coins-{classroom.id}-{date.isoformat()}.xlsx",
                          "content": base64.b64encode(coin_report(session, classroom.id)).decode("ascii")},
            })
        elif action in ("categories", "negative"):
            negative = action == "negative"
            query = select(CoinCategory).where(CoinCategory.title != NEGATIVE_TITLE,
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
        elif action == "history":
            query = select(CoinAward).join(Student).where(CoinAward.classroom_id == classroom.id).order_by(CoinAward.id.desc())
            self._coins_page(session, chat_id, query, ids[1], f"coins:history:{classroom.id}", "سابقه را برای ویرایش انتخاب کنید.",
                             "سابقه‌ای ثبت نشده است.",
                             lambda award: (f"{'🟥 −' if award.negative else '🟨 +'}{award.amount} | {session.get(Student, award.student_id).full_name[:45]}",
                                            f"coins:adjust:{classroom.id}:{award.id}"), f"coins:class:{classroom.id}")
        elif action in ("deduct", "adjust"):
            award = session.get(CoinAward, ids[1]) if action == "adjust" else None
            if action == "adjust" and (award is None or award.classroom_id != classroom.id):
                return
            student = session.get(Student, award.student_id) if award else active_member(session, classroom.id, ids[1])
            if student is None:
                return
            self.set_state(state, mode="coins_adjust", classroom_id=classroom.id, student_id=student.id,
                           award_id=award.id if award else None)
            self.say(session, chat_id, f"امتیاز «{student.full_name}»"
                     + (f" | مقدار فعلی: {'−' if award.negative else '+'}{award.amount}\nتعداد جدید را بنویسید." if award
                        else "\nتعداد سکه برای کسر را به صورت عدد مثبت بنویسید.")
                     + "\nدر خط دوم می‌توانید توضیح بنویسید.")
        else:
            category = session.get(CoinCategory, ids[1])
            if category is None or category.title == NEGATIVE_TITLE:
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
                    "amount": category.amount, "negative": category.negative,
                })

    def coin_award_preview(self, session, chat_id, state, pending):
        classroom = session.get(Classroom, pending["classroom_id"])
        student = active_member(session, pending["classroom_id"], pending["student_id"])
        if not student or not classroom:
            self.set_state(state)
            self.say(session, chat_id, "دانش‌آموز دیگر عضو فعال کلاس نیست.")
            return
        category = session.get(CoinCategory, pending["category_id"]) if pending["category_id"] is not None else None
        nonce = secrets.token_hex(8)
        self.set_state(state, **{**pending, "mode": "coins_confirm", "nonce": nonce})
        reason = pending.get("reason")
        self.say(session, chat_id, f"{'کسر' if pending['negative'] else 'ثبت'} {pending['amount']:,} سکه برای «{student.full_name}» تأیید شود؟"
                 f"\nکلاس: {classroom.title}\nبخش: {category.title if category else NEGATIVE_TITLE}"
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
        if data["award_id"] is not None:
            award = session.get(CoinAward, data["award_id"], with_for_update=True)
            if award is None or (award.classroom_id, award.student_id) != (room_id, student_id):
                self.set_state(state)
                return
            previous = award.amount
        else:
            self.coin_award_preview(session, chat_id, state, {"classroom_id": room_id, "student_id": student_id,
                                    "category_id": None, "negative": True, "amount": int(amount), "reason": reason or None})
            return
        award.amount = int(amount)
        if reason:
            award.reason = reason
        session.flush()
        self.audit(session, user_id, "coin_award_adjust", award_id=award.id, previous_amount=previous, amount=award.amount)
        self.set_state(state)
        self.say(session, chat_id, "✅ امتیاز ثبت شد و موجودی به‌روز شد.",
                 _keyboard([[("امتیازات کلاس", f"coins:class:{room_id}")]]))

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
        if category_id is None:
            if not negative:
                return
            category = session.scalar(select(CoinCategory).where(CoinCategory.title == NEGATIVE_TITLE))
            if category is None:
                category = CoinCategory(title=NEGATIVE_TITLE, amount=1)
                session.add(category)
                session.flush()
        award = CoinAward(classroom_id=classroom.id, student_id=student.id, category_id=category.id,
                          category_title=category.title, amount=pending["amount"], actor_id=user_id, negative=negative,
                          reason=pending.get("reason"))
        session.add(award)
        session.flush()
        linked = student.chat_id is not None and student.bale_user_id is not None
        if linked:
            session.add(Outbox(method="sendMessage", dedupe_key=f"coins:{award.id}:{student.bale_user_id}", payload={
                "chat_id": student.chat_id,
                "text": (f"🟥 {award.amount:,} سکه از موجودی شما کسر شد.\n" if negative else
                         f"🪙 برای شما {award.amount:,} سکهٔ هادی ثبت شد.\n")
                        +
                        f"بخش: {award.category_title}\nکلاس: {classroom.title}\n"
                        + (f"توضیح: {award.reason}\n" if award.reason else "")
                        + "موجودی را در «سکه هادی» ببینید.",
            }))
        self.say(session, chat_id, f"✅ {award.amount:,} سکه {'از موجودی' if negative else 'برای'} «{student.full_name}» "
                 f"{'کم شد' if negative else 'ثبت شد'}.\n"
                 + ("اعلان در صف ارسال قرار گرفت." if linked else "حساب دانش‌آموز متصل نیست؛ اعلان ارسال نمی‌شود."),
                 _keyboard([[("ثبت امتیاز دیگر در این کلاس", f"coins:{'negative' if negative else 'categories'}:{classroom.id}:0")]]))
