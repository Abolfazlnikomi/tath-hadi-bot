import base64
import secrets
from collections import Counter

from sqlalchemy import select

from .api import BaleError
from .education_access import ID_MAX, class_access, identifiers
from .excel import ExcelError, normalize, today
from .models import Classroom, Outbox
from .planning_excel import ACTIVITIES, HEADERS, SEASONS, plan_book, read_plan
from .planning_models import ClassPlan


PLAN_BUTTON = "📊 گانت‌چارت کلاس"


class PlanningMixin:
    def plan_classes(self, session, chat_id, state, page):
        self.set_state(state)
        self.education_page(session, chat_id, select(Classroom).order_by(Classroom.title, Classroom.id),
                            page, "gp:classes", "گانت‌چارت | کلاس را انتخاب کنید.",
                            lambda classroom: (classroom.title, f"gp:list:{classroom.id}:0"))

    def plan_callback(self, session, chat_id, user_id, state, admin, payload):
        _, action, *args = payload.split(":")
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
        routes = {"classes": (ID_MAX,), "list": (ID_MAX, ID_MAX), "new": (ID_MAX,),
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
        if action == "list":
            self.education_page(session, chat_id, select(ClassPlan).where(ClassPlan.classroom_id == classroom_id)
                                .order_by(ClassPlan.year.desc()), values[1], f"gp:list:{classroom_id}",
                                f"گانت‌چارت | {classroom.title}",
                                lambda plan: (f"سال {plan.year}", f"gp:view:{classroom_id}:{plan.year}"),
                                ([("دریافت قالب و ثبت برنامه", f"gp:new:{classroom_id}")] if admin else [])
                                + [("بازگشت به کلاس", f"ed:class:{classroom_id}")], scope)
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
            rows = [[(f"{season} ({counts[season]} روز)", f"gp:season:{classroom_id}:{year}:{index}:0")]
                    for index, season in enumerate(SEASONS)]
            rows.append([("دانلود اکسل و نمودار", f"gp:export:{classroom_id}:{year}")])
            if admin:
                rows.append([("دریافت فایل برای ویرایش", f"gp:edit:{classroom_id}:{year}")])
            rows.append([("بازگشت", f"gp:list:{classroom_id}:0")])
            self.education_say(session, chat_id, f"{classroom.title} | برنامهٔ سال {year}", rows, scope)
        elif action == "season":
            season_index, page = values[2:]
            season = SEASONS[season_index]
            days = [day for day in plan.days if day[1] == season]
            prefix = f"gp:season:{classroom_id}:{year}:{season_index}"
            rows = [[("بازگشت به فصل‌ها", f"gp:view:{classroom_id}:{year}")]]
            if page < len(days):
                day = days[page]
                lines = [f"{classroom.title} | {season} | {day[0]} ({page + 1} از {len(days)})",
                         f"زمان کلی: {day[2]} تا {day[3]}"]
                for title_col, time_col, _ in ACTIVITIES:
                    if day[time_col]:
                        line = f"{HEADERS[title_col]}: {day[title_col]} | {day[time_col]}"
                        if title_col in (4, 9, 12) and day[time_col + 1]:
                            line += f" | درس: {day[time_col + 1]}"
                        lines.append(line)
                if day[-1]:
                    lines.append(f"یادداشت: {day[-1]}")
                navigation = []
                if page:
                    navigation.append(("روز قبلی", f"{prefix}:{page - 1}"))
                if page + 1 < len(days):
                    navigation.append(("روز بعدی", f"{prefix}:{page + 1}"))
                if navigation:
                    rows.insert(0, navigation)
                message = "\n".join(lines)
            else:
                message = f"{season} | روزی برای نمایش نیست."
            self.education_say(session, chat_id, message, rows, scope)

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
        classroom = session.get(Classroom, data["classroom_id"])
        if classroom is None:
            self.set_state(state)
            self.say(session, chat_id, "کلاس دیگر در دسترس نیست.")
        elif data["mode"] == "plan_year":
            value = identifiers([normalize(text)], 1600)
            if not value or value[0] < 1300:
                self.say(session, chat_id, "یک سال شمسی چهاررقمی بین ۱۳۰۰ و ۱۶۰۰ وارد کنید.")
                return
            self.plan_template(session, chat_id, user_id, state, classroom, value[0])
        elif data["mode"] == "plan_upload":
            if not self.allow(session, chat_id, ["excel"]):
                return
            document = message.get("document")
            if not isinstance(document, dict):
                self.say(session, chat_id, "لطفاً فایل تکمیل‌شده با پسوند xlsx را بفرستید.")
                return
            try:
                days = read_plan(self.api.download(document), classroom.id, data["year"])
            except (ExcelError, ValueError) as error:
                self.say(session, chat_id, str(error))
                return
            except BaleError:
                self.say(session, chat_id, "دریافت فایل ناموفق بود؛ دوباره ارسال کنید.")
                return
            nonce = secrets.token_hex(8)
            fields = {key: data[key] for key in ("classroom_id", "year", "revision")}
            self.set_state(state, mode="plan_confirm", nonce=nonce, days=days, **fields)
            counts = Counter(day[1] for day in days)
            summary = "، ".join(f"{season}: {counts[season]}" for season in SEASONS)
            self.education_say(session, chat_id,
                               f"{classroom.title} | {data['year']}\n{len(days)} روز: {summary}\n"
                               f"اولین روز: {days[0][0]} | آخرین روز: {days[-1][0]}\nکل برنامهٔ این سال ثبت شود؟",
                               [[("تأیید ثبت", f"gp:confirm:{nonce}"), ("لغو", f"gp:cancel:{nonce}")]])
        else:
            self.say(session, chat_id, "از دکمهٔ تأیید یا لغو استفاده کنید.")

    def plan_confirm(self, session, chat_id, user_id, state):
        data = state.data
        classroom_id, year = data["classroom_id"], data["year"]
        self.set_state(state)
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
