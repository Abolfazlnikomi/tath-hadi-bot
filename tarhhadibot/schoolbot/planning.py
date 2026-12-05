import base64
import secrets
from collections import Counter
from datetime import date, timedelta

import jdatetime

from sqlalchemy import select

from .api import BaleError
from .education_access import ID_MAX, class_access, identifiers
from .excel import ExcelError, normalize, today
from .education_models import MentorClass
from .features import PLAN_BUTTON
from .models import Classroom, Outbox
from .planning_excel import ACTIVITIES, HEADERS, SEASONS, plan_book, read_plan
from .planning_models import ClassPlan


def plan_day_text(day):
    lines = [f"{day[0]} | {day[1]}", f"زمان کلی: {day[2]} تا {day[3]}"]
    for title_col, time_col, _ in ACTIVITIES:
        if day[time_col]:
            line = f"{HEADERS[title_col]}: {day[title_col]} | {day[time_col]}"
            if title_col in (4, 9, 12) and day[time_col + 1]:
                line += f" | درس: {day[time_col + 1]}"
            lines.append(line)
    if day[-1]:
        lines.append(f"یادداشت: {day[-1]}")
    return "\n".join(lines)


def week_start(day):
    return day - timedelta(days=(day.weekday() + 2) % 7)


FIRST_WEEK = week_start(jdatetime.date(1300, 1, 1).togregorian())
LAST_WEEK = week_start(jdatetime.date(1601, 1, 1).togregorian() - timedelta(days=1))


class PlanningMixin:
    def plan_classes(self, session, chat_id, state, page):
        self.set_state(state)
        self.education_page(session, chat_id, select(Classroom).order_by(Classroom.title, Classroom.id),
                            page, "gp:classes", "گانت‌چارت | کلاس را انتخاب کنید.",
                            lambda classroom: (classroom.title, f"gp:list:{classroom.id}:0"),
                            [("ثبت و ارسال گروهی", "gp:batch")])

    def plan_batch_menu(self, session, chat_id, state, page):
        rooms = list(session.scalars(select(Classroom).order_by(Classroom.id).offset(page * 8).limit(9)))
        selected = state.data["selected"]
        nonce = state.data["nonce"]
        rows = [[(("✅ " if room.id in selected else "") + room.title,
                 f"gp:toggle:{nonce}:{room.id}:{page}")] for room in rooms[:8]]
        navigation = []
        if page:
            navigation.append(("قبلی", f"gp:page:{nonce}:{page - 1}"))
        if len(rooms) > 8:
            navigation.append(("بعدی", f"gp:page:{nonce}:{page + 1}"))
        if navigation:
            rows.append(navigation)
        rows.extend([[("همهٔ کلاس‌ها", f"gp:batchall:{nonce}"),
                      (f"ادامه با {len(selected)} کلاس", f"gp:batchnext:{nonce}")],
                     [("لغو", "gp:classes:0")]])
        self.education_say(session, chat_id, "کلاس‌ها را انتخاب کنید. برنامه برای مربیان مجاز هر کلاس هم اعلام می‌شود.", rows)

    def plan_batch_callback(self, session, chat_id, state, action, args):
        if action == "batch" and not args:
            self.set_state(state, mode="plan_pick", selected=[], nonce=secrets.token_hex(8))
            self.plan_batch_menu(session, chat_id, state, 0)
            return
        data = state.data
        if not args or data.get("mode") != "plan_pick" or args[0] != data["nonce"]:
            return
        if action in ("toggle", "page"):
            values = identifiers(args[1:], *([ID_MAX] * (2 if action == "toggle" else 1)))
            if values is None:
                return
            if action == "toggle" and session.get(Classroom, values[0]) is not None:
                selected = set(data["selected"]) ^ {values[0]}
                self.set_state(state, **(data | {"selected": sorted(selected)}))
            self.plan_batch_menu(session, chat_id, state, values[-1])
        elif len(args) == 1:
            targets = (list(session.scalars(select(Classroom.id).order_by(Classroom.id)))
                       if action == "batchall" else data["selected"])
            if not targets:
                self.say(session, chat_id, "حداقل یک کلاس انتخاب کنید.")
                return
            self.set_state(state, mode="plan_year", classroom_id=0, targets=targets)
            self.say(session, chat_id, f"سال شمسی گانت‌چارت را وارد کنید (مثلاً {today()[1][:4]}).")

    def plan_callback(self, session, chat_id, user_id, state, admin, payload):
        if not self.allow(session, chat_id, ["plan"]):
            return
        _, action, *args = payload.split(":")
        if action in ("batch", "toggle", "page", "batchall", "batchnext"):
            if admin and self.allow(session, chat_id, ["excel"]):
                self.plan_batch_callback(session, chat_id, state, action, args)
            return
        if action in ("confirm", "cancel"):
            if (len(args) != 1 or not admin or state.data.get("mode") != "plan_confirm"
                    or args[0] != state.data.get("nonce")):
                self.say(session, chat_id, "این پیش‌نمایش دیگر معتبر نیست.")
                return
            if action == "cancel":
                self.set_state(state)
                self.say(session, chat_id, "ثبت گانت‌چارت لغو شد.")
            else:
                self.plan_confirm(session, chat_id, user_id, state)
            return
        routes = {"classes": (ID_MAX,), "list": (ID_MAX, ID_MAX), "years": (ID_MAX, ID_MAX), "new": (ID_MAX,),
                  "week": (ID_MAX, LAST_WEEK.toordinal()),
                  "view": (ID_MAX, 1600), "season": (ID_MAX, 1600, 3, ID_MAX),
                  "edit": (ID_MAX, 1600), "export": (ID_MAX, 1600)}
        values = identifiers(args, *routes[action]) if action in routes else None
        if values is None:
            return
        if action == "classes" and admin:
            self.plan_classes(session, chat_id, state, values[0])
            return
        if action in ("classes", "new", "edit") and not admin:
            self.say(session, chat_id, "این عملیات فقط برای ادمین مجاز است.")
            return
        classroom_id = values[0]
        if not class_access(session, self.config.admin_id, user_id, classroom_id, "plan"):
            self.say(session, chat_id, "دسترسی به گانت‌چارت این کلاس مجاز نیست.")
            return
        classroom = session.get(Classroom, classroom_id)
        self.set_state(state)
        scope = (user_id, classroom_id, "plan", 0)
        if action == "week" or (action == "list" and not admin):
            current = week_start(today()[0])
            ordinal = values[1] if action == "week" else 0
            if ordinal and ordinal < FIRST_WEEK.toordinal():
                return
            start = date.fromordinal(ordinal) if ordinal else current
            if FIRST_WEEK <= start <= LAST_WEEK and start == week_start(start):
                self.plan_week(session, chat_id, classroom, start, current, scope, admin)
            return
        if action in ("list", "years"):
            self.education_page(session, chat_id, select(ClassPlan).where(ClassPlan.classroom_id == classroom_id)
                                .order_by(ClassPlan.year.desc()), values[1], f"gp:{action}:{classroom_id}",
                                f"گانت‌چارت | {classroom.title}",
                                lambda plan: (f"سال {plan.year}", f"gp:view:{classroom_id}:{plan.year}"),
                                ([("دریافت قالب و ثبت برنامه", f"gp:new:{classroom_id}")] if admin else [])
                                + [("برنامهٔ هفتهٔ جاری", f"gp:week:{classroom_id}:0"),
                                   ("بازگشت به کلاس", f"ed:class:{classroom_id}")], scope)
            return
        if action == "new":
            if self.allow(session, chat_id, ["excel"]):
                self.set_state(state, mode="plan_year", classroom_id=classroom_id)
                self.say(session, chat_id, f"سال شمسی را وارد کنید (مثلاً {today()[1][:4]}).")
            return
        year = values[1]
        plan = session.get(ClassPlan, (classroom_id, year))
        if plan is None:
            self.say(session, chat_id, "گانت‌چارت این سال پیدا نشد.")
            return
        if action == "edit":
            self.plan_template(session, chat_id, user_id, state, classroom, year)
        elif action == "export":
            if self.allow(session, chat_id, ["excel"]):
                self.plan_document(session, chat_id, user_id, classroom, year, plan.days)
        elif action == "view":
            counts = Counter(day[1] for day in plan.days)
            rows = [[("برنامهٔ هفتهٔ جاری", f"gp:week:{classroom_id}:0")]]
            rows += [[(f"{season} ({counts[season]} روز)", f"gp:season:{classroom_id}:{year}:{index}:0")]
                     for index, season in enumerate(SEASONS)]
            rows.append([("دانلود اکسل و نمودار", f"gp:export:{classroom_id}:{year}")])
            if admin:
                rows.append([("دریافت فایل برای ویرایش", f"gp:edit:{classroom_id}:{year}")])
            rows.append([("بازگشت به سال‌ها", f"gp:years:{classroom_id}:0")])
            self.education_say(session, chat_id, f"{classroom.title} | برنامهٔ سال {year}", rows, scope)
        elif action == "season":
            season_index, page = values[2:]
            season = SEASONS[season_index]
            days = [day for day in plan.days if day[1] == season]
            prefix = f"gp:season:{classroom_id}:{year}:{season_index}"
            rows = [[("بازگشت به فصل‌ها", f"gp:view:{classroom_id}:{year}")]]
            if page < len(days):
                day = days[page]
                navigation = []
                if page:
                    navigation.append(("روز قبلی", f"{prefix}:{page - 1}"))
                if page + 1 < len(days):
                    navigation.append(("روز بعدی", f"{prefix}:{page + 1}"))
                if navigation:
                    rows.insert(0, navigation)
                message = f"{classroom.title} | روز {page + 1} از {len(days)}\n{plan_day_text(day)}"
            else:
                message = f"{season} | روزی برای نمایش نیست."
            self.education_say(session, chat_id, message, rows, scope)

    def plan_week(self, session, chat_id, classroom, start, current, scope, admin):
        end = start + timedelta(days=6)
        jalali_start, jalali_end = (jdatetime.date.fromgregorian(date=day) for day in (start, end))
        first, last = (day.strftime("%Y/%m/%d") for day in (jalali_start, jalali_end))
        days = []
        for year in range(jalali_start.year, jalali_end.year + 1):
            plan = session.get(ClassPlan, (classroom.id, year))
            if plan is not None:
                days.extend(day for day in plan.days if first <= day[0] <= last)
        prefix = f"gp:week:{classroom.id}"
        navigation = []
        if start > FIRST_WEEK:
            navigation.append(("هفتهٔ قبل", f"{prefix}:{start.toordinal() - 7}"))
        if start < LAST_WEEK:
            navigation.append(("هفتهٔ بعد", f"{prefix}:{start.toordinal() + 7}"))
        rows = [navigation]
        if start != current:
            rows.append([("بازگشت به هفتهٔ جاری", f"{prefix}:0")])
        if not admin:
            rows.append([("برنامه‌های سالانه", f"gp:years:{classroom.id}:0")])
        rows.append([("بازگشت", f"gp:list:{classroom.id}:0" if admin else f"ed:class:{classroom.id}")])
        label = "هفتهٔ آموزشی جاری" if start == current else "هفتهٔ آموزشی"
        details = "\n\n".join(plan_day_text(day) for day in sorted(days, key=lambda day: day[0]))
        self.education_say(session, chat_id, f"{classroom.title} | {label}\nشنبه {first} تا جمعه {last}\n\n"
                           + (details or "برای این هفته برنامه‌ای ثبت نشده است."), rows, scope)

    def plan_document(self, session, chat_id, user_id, classroom, year, days=()):
        content = plan_book(classroom.id, classroom.title, year, days)
        session.add(Outbox(method="sendDocument", payload={
            "chat_id": chat_id, "caption": f"گانت‌چارت {classroom.title} | سال {year}",
            "_file": {"name": f"class-{classroom.id}-plan-{year}.xlsx",
                      "content": base64.b64encode(content).decode("ascii")},
        }, dedupe_key=f"edview:{user_id}:{classroom.id}:plan+xlsx:0:{secrets.token_hex(12)}"))

    def plan_template(self, session, chat_id, user_id, state, classroom, year):
        if not self.allow(session, chat_id, ["excel"]):
            return
        current = session.get(ClassPlan, (classroom.id, year))
        self.plan_document(session, chat_id, user_id, classroom, year, current.days if current else ())
        self.set_state(state, mode="plan_upload", classroom_id=classroom.id, year=year,
                       revision=current.revision if current else None)
        self.say(session, chat_id, "فایل بالا را تکمیل و همین‌جا ارسال کنید. پس از تأیید، کل برنامهٔ همان سال "
                 "با محتوای فایل جایگزین می‌شود. برای انصراف «لغو» بفرستید.")

    def plan_message(self, session, chat_id, user_id, state, message, text):
        data = state.data
        if data["mode"] == "plan_pick":
            self.say(session, chat_id, "کلاس‌ها را با دکمه‌ها انتخاب کنید.")
            return
        targets = data.get("targets")
        classroom_id = data["classroom_id"]
        classroom = None if targets else session.get(Classroom, classroom_id)
        title = f"{len(targets)} کلاس منتخب" if targets else (classroom.title if classroom else "")
        if not title:
            self.set_state(state)
            self.say(session, chat_id, "کلاس دیگر در دسترس نیست.")
        elif data["mode"] == "plan_year":
            value = identifiers([normalize(text)], 1600)
            if not value or value[0] < 1300:
                self.say(session, chat_id, "یک سال شمسی چهاررقمی بین ۱۳۰۰ و ۱۶۰۰ وارد کنید.")
                return
            if not targets:
                self.plan_template(session, chat_id, user_id, state, classroom, value[0])
                return
            if not self.allow(session, chat_id, ["excel"]):
                return
            year = value[0]
            revisions = {}
            for target in targets:
                current = session.get(ClassPlan, (target, year))
                revisions[str(target)] = current.revision if current else None
            self.meeting_document(session, chat_id, plan_book(0, title, year), f"group-plan-{year}.xlsx",
                                  f"قالب برنامهٔ گروهی | {year}")
            self.set_state(state, mode="plan_upload", classroom_id=0, year=year, targets=targets, revisions=revisions)
            self.say(session, chat_id, "قالب تکمیل‌شده را همین‌جا بفرستید؛ پس از تأیید، برنامهٔ قبلی این سال در کلاس‌های منتخب جایگزین می‌شود.")
        elif data["mode"] == "plan_upload":
            if not self.allow(session, chat_id, ["excel"]):
                return
            document = message.get("document")
            if not isinstance(document, dict):
                self.say(session, chat_id, "لطفاً فایل تکمیل‌شده با پسوند xlsx را بفرستید.")
                return
            try:
                days = read_plan(self.api.download(document), classroom_id, data["year"])
            except (ExcelError, ValueError) as error:
                self.say(session, chat_id, str(error))
                return
            except BaleError:
                self.say(session, chat_id, "دریافت فایل ناموفق بود؛ دوباره ارسال کنید.")
                return
            nonce = secrets.token_hex(8)
            fields = {key: value for key, value in data.items() if key != "mode"}
            self.set_state(state, mode="plan_confirm", nonce=nonce, days=days, **fields)
            counts = Counter(day[1] for day in days)
            summary = "، ".join(f"{season}: {counts[season]}" for season in SEASONS)
            self.education_say(session, chat_id,
                               f"{title} | {data['year']}\n{len(days)} روز: {summary}\n"
                               f"اولین روز: {days[0][0]} | آخرین روز: {days[-1][0]}\nکل برنامهٔ این سال ثبت شود؟",
                               [[("تأیید ثبت", f"gp:confirm:{nonce}"), ("لغو", f"gp:cancel:{nonce}")]])
        else:
            self.say(session, chat_id, "از دکمهٔ تأیید یا لغو استفاده کنید.")

    def plan_confirm(self, session, chat_id, user_id, state):
        data = state.data
        classroom_id, year = data["classroom_id"], data["year"]
        self.set_state(state)
        if data.get("targets"):
            self.plan_batch_commit(session, chat_id, user_id, data)
            return
        if not self.allow(session, chat_id, ["excel"]) or session.get(Classroom, classroom_id) is None:
            return
        plan = session.get(ClassPlan, (classroom_id, year))
        if (plan.revision if plan else None) != data["revision"]:
            self.say(session, chat_id, "برنامه تغییر کرده است؛ فایل جدید کلاس را دریافت و دوباره بارگذاری کنید.")
            return
        revision = secrets.token_hex(12)
        if plan is None:
            session.add(ClassPlan(classroom_id=classroom_id, year=year, days=data["days"], revision=revision))
        else:
            plan.days, plan.revision = data["days"], revision
        self.audit(session, user_id, "class_plan_saved", classroom_id=classroom_id, year=year, days=len(data["days"]))
        self.education_say(session, chat_id, "گانت‌چارت ثبت شد.", [[("مشاهده برنامه", f"gp:view:{classroom_id}:{year}")]])

    def plan_batch_commit(self, session, chat_id, user_id, data):
        if not self.allow(session, chat_id, ["excel"]):
            return
        year = data["year"]
        targets = data["targets"]
        rooms = [session.get(Classroom, target) for target in targets]
        plans = [session.get(ClassPlan, (target, year)) for target in targets]
        if any(room is None or (plan.revision if plan else None) != data["revisions"][str(target)]
               for target, room, plan in zip(targets, rooms, plans)):
            self.say(session, chat_id, "یکی از کلاس‌ها یا برنامه‌ها تغییر کرده است؛ فرایند را دوباره آغاز کنید.")
            return
        for room, plan in zip(rooms, plans):
            revision = secrets.token_hex(12)
            if plan is None:
                session.add(ClassPlan(classroom_id=room.id, year=year, days=data["days"], revision=revision))
            else:
                plan.days, plan.revision = data["days"], revision
            mentors = session.scalars(select(MentorClass.mentor_id).where(MentorClass.classroom_id == room.id))
            for mentor_id in mentors:
                if class_access(session, self.config.admin_id, mentor_id, room.id, "plan"):
                    self.education_say(session, mentor_id, f"برنامهٔ سال {year} کلاس «{room.title}» منتشر شد.",
                                       [[("مشاهدهٔ برنامهٔ هفتهٔ جاری", f"gp:week:{room.id}:0")]],
                                       (mentor_id, room.id, "plan", 0))
        self.audit(session, user_id, "class_plan_batch_saved", classroom_ids=targets, year=year)
        self.say(session, chat_id, f"گانت‌چارت در {len(targets)} کلاس ثبت شد و به مربیان مجاز اطلاع داده شد.")
