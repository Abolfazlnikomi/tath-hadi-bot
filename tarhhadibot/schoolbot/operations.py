import base64
import re
import secrets
from collections import defaultdict
from datetime import timedelta, timezone

from sqlalchemy import delete, select

from . import excel
from .finance_views import FinanceViews, topic, duplicate_warning, removed
from .fee_tools import FeeTools, parse_roster
from .api import BaleError
from .education import education_date, jalali_day
from .models import Attendance, Bill, Classroom, Enrollment, Fee, Outbox, RollDelegate, Student
from .payments import PaymentsMixin, available, label
from .service import TEHRAN, attendance_label


FINANCE = "💳 مدیریت مالی"
PAYMENTS = "💳 پرداخت هزینه‌ها"
ROLLS = "📋 حضور و غیاب همه کلاس‌ها"


def fee_batch(session, records, limit):
    students = {s.id: s for s in session.scalars(select(Student).where(Student.active.is_(True)).order_by(Student.id))}
    by_code = {s.national_id: s for s in students.values()}
    classes = defaultdict(list)
    names = {r["target"] for r in records if r["audience"] == "کلاس"}
    if names:
        for name, sid in session.execute(select(Classroom.title, Enrollment.student_id).join(Enrollment)
                                         .where(Classroom.title.in_(names)).order_by(Enrollment.student_id)):
            if sid in students:
                classes[name].append(sid)
    batch, seen = [], {}
    for r in records:
        target = r["target"]
        if r["audience"] == "همه":
            ids, scope = list(students), "همه دانش‌آموزان فعال"
        elif r["audience"] == "کلاس":
            ids, scope = classes[target], "کلاس " + target
        else:
            student = by_code.get(target)
            ids, scope = ([student.id], student.full_name) if student else ([], "")
        if not ids:
            raise excel.ExcelError(f"ردیف {r['row']}: مخاطب پیدا نشد یا دانش‌آموز فعالی ندارد.")
        if len(seen) + len(ids) > limit:
            raise excel.ExcelError(f"در هر فایل حداکثر {limit} صورت‌حساب مجاز است.")
        for sid in ids:
            key = r["title"], sid
            if key in seen:
                raise excel.ExcelError(f"ردیف‌های {seen[key]} و {r['row']}: هزینهٔ تکراری برای {students[sid].full_name}.")
            seen[key] = r["row"]
        batch.append({**r, "scope": scope, "targets": ids})
    return batch, students


class OperationsMixin(FinanceViews, FeeTools, PaymentsMixin):
    def operations_menu(self, session, chat, user, state, text):
        if text == PAYMENTS:
            return self.my_bills(session, chat, user)
        if text == ROLLS:
            self.education_say(session, chat, "بازهٔ گزارش همهٔ کلاس‌ها را انتخاب کنید. هفته از شنبه تا جمعه است.", [
                [("این هفته", "ops:week:0"), ("هفتهٔ قبل", "ops:week:1")],
                [("تاریخ یا بازهٔ دلخواه", "ops:dates")],
                [("تعیین یا لغو مسئول با کد ملی", "ops:delegate")]])
            return
        ready = available(session, self.config)
        rows = [[("➕ تعریف هزینه", "ops:new")],
                [("📥 تعریف هزینه با اکسل", "ops:fees")],
                [("📊 گزارش هزینه‌ها", "ops:list:0")],
                [('🗄 گزارش هزینه‌های حذف‌شده','ops:archive:0')]]
        if user == self.config.admin_id:
            rows.append([("تنظیم توکن پرداخت بله", "ops:token")])
            rows.append([("توکن پی‌پینگ", "ops:payping")])
            rows.append([("درگاه دیگر", "ops:custom")])
        self.education_say(session, chat, FINANCE + (" | " + "، ".join(map(label, ready)) if ready else " | درگاه فعالی ندارید."), rows)

    @staticmethod
    def scope_label(session, ids):
        if ids is None:
            return "همه دانش‌آموزان فعال"
        if isinstance(ids, int):
            ids = [ids]
        return "، ".join(session.scalars(select(Classroom.title).where(Classroom.id.in_(ids)).order_by(Classroom.title)))

    def choose_classes(self, session, chat, state, page=0):
        d = state.data
        prefix = "ops:pick:" + d["key"] + ":"
        classes = list(session.scalars(select(Classroom).order_by(Classroom.title).offset(page * 8).limit(9)))
        rows = [[(("✅ " if c.id in d["selected"] else "▫️ ") + c.title, prefix + f"{page}:{c.id}")] for c in classes[:8]]
        if page:
            rows.append([("قبلی", prefix + f"{page-1}:page")])
        if len(classes) > 8:
            rows.append([("بعدی", prefix + f"{page+1}:page")])
        rows.append([("تأیید انتخاب", prefix + "0:done")])
        if d["purpose"] != "delegate":
            rows.append([("همه", prefix + "0:all")])
        label = "یک یا چند کلاس را انتخاب و تأیید کنید."
        if d["purpose"] == "delegate":
            label = d["name"] + " | کلاس‌های مجاز را انتخاب کنید. برای لغو دسترسی، همه را بردارید و تأیید کنید."
        elif d["mode"] == "broadcast":
            label += "\nاگر مستقیم پیام بفرستید، پیش‌نمایش برای همه آماده می‌شود."
        self.education_say(session, chat, label + f"\nانتخاب‌شده: {len(d['selected'])}", rows)

    def pick(self, session, chat, user, state, key, page, action):
        d = state.data
        if d.get("key") != key or d.get("mode") not in ("broadcast", "ops_pick"):
            return self.say(session, chat, "انتخاب قبلی منقضی شده است.")
        purpose = d["purpose"]
        if action == "page":
            return self.choose_classes(session, chat, state, page)
        if action.isdigit():
            if not session.get(Classroom, int(action)):
                return
            self.set_state(state, **{**d, "mode": "ops_pick", "selected": sorted(set(d["selected"]) ^ {int(action)})})
            return self.choose_classes(session, chat, state, page)
        if action not in ("all", "done") or (action == "all" and purpose == "delegate"):
            return
        ids = None if action == "all" else d["selected"]
        if ids == [] and purpose != "delegate":
            return self.say(session, chat, "حداقل یک کلاس انتخاب کنید.")
        if ids and len(list(session.scalars(select(Classroom.id).where(Classroom.id.in_(ids))))) != len(ids):
            return self.say(session, chat, "فهرست کلاس‌ها تغییر کرده است. دوباره شروع کنید.")
        if purpose == "broadcast":
            self.set_state(state, mode="broadcast", classroom_id=ids)
            return self.say(session, chat, self.scope_label(session, ids) + "\nپیام متنی یا رسانه‌ای را برای پیش‌نمایش بفرستید.")
        if purpose == "delegate":
            student = session.get(Student, d["student_id"])
            if not student:
                return
            session.execute(delete(RollDelegate).where(RollDelegate.student_id == student.id))
            session.add_all(RollDelegate(student_id=student.id, classroom_id=i) for i in ids)
            self.audit(session, user, "roll_delegate", student_id=student.id, classes=ids)
            self.set_state(state)
            return self.say(session, chat, student.full_name + " | " + (self.scope_label(session, ids) or "دسترسی لغو شد")
                            + "\nپس از ورود، «به‌روزرسانی بات» را بزند.")
        if purpose == 'sheet':
            return self.formats(session, chat, state, rooms=ids)
        self.preview_fee(session, chat, state, ids)

    def operations_message(self, session, chat, user, state, text, message):
        d = state.data
        mode = d["mode"]
        if mode not in ('ops_dates','ops_delegate') and d.get('purpose') not in ('broadcast','delegate') and not self.allow(session, chat, ['finance']):
            return
        if mode == 'ops_search':
            if not topic(text):
                return self.say(session,chat,'بخشی از عنوان را بفرستید.')
            self.set_state(state,mode='ops_results',search=topic(text)[:32])
            return self.topics(session,chat,'list',search=state.data['search'])
        if mode == 'ops_modify':
            return self.change_preview(session, chat, state, text)
        if mode == "ops_token":
            return self.wallet_setup(session, chat, user, state, text, message)
        if mode == "ops_fees":
            return self.preview_fee_file(session, chat, state, message.get("document"))
        if mode == "ops_dates":
            try:
                days = [education_date(t) for t in text.split()]
                if len(days) not in (1, 2) or days[0] > days[-1]:
                    raise ValueError
            except ValueError:
                return self.say(session, chat, "یک یا دو تاریخ شمسی به ترتیب وارد کنید؛ نمونه: ۱۴۰۵/۰۹/۰۱ ۱۴۰۵/۰۹/۰۷")
            self.set_state(state)
            return self.roll_report(session, chat, user, days[0], days[-1])
        if mode == 'ops_delegate':
            try:
                code = excel.national_id(text)
            except ValueError as error:
                return self.say(session, chat, str(error))
            student = session.scalar(select(Student).where(Student.national_id == code))
            if not student:
                return self.say(session, chat, "دانش‌آموز موردنظر پیدا نشد.")
            ids = list(session.scalars(select(RollDelegate.classroom_id).where(RollDelegate.student_id == student.id)))
            self.set_state(state, mode="ops_pick", key=secrets.token_hex(6), purpose="delegate",
                           student_id=student.id, name=student.full_name, selected=ids)
            return self.choose_classes(session, chat, state)
        if mode == "ops_title":
            if not 1 <= len(text) <= 32 or any(ord(c) < 32 for c in text):
                return self.say(session, chat, "عنوان باید یک خط و حداکثر ۳۲ نویسه باشد.")
            self.set_state(state, mode="ops_amount", everyone=d.get('everyone'), title=text, room=d.get('room'), selected=d.get('selected'))
            return self.say(session, chat, "مبلغ هر نفر را به تومان، فقط با عدد بفرستید.")
        if mode == "ops_amount":
            amount = excel.normalize(text)
            if not re.fullmatch(r"[1-9][0-9]{0,9}", amount):
                return self.say(session, chat, "مبلغ مثبت و بدون جداکننده وارد کنید (تومان).")
            if d.get('everyone'):
                self.set_state(state, **dict(d, amount=int(amount)))
                return self.preview_fee(session,chat,state,None)
            if d.get('room'):
                self.set_state(state, **dict(d, amount=int(amount)))
                return self.preview_fee(session, chat, state, [d['room']])
            self.set_state(state, mode="ops_pick", purpose="fee", key=secrets.token_hex(6),
                           amount=int(amount), title=d["title"], selected=[])
            return self.choose_classes(session, chat, state)
        self.say(session, chat, "از دکمه‌های پیام قبلی استفاده کنید یا «لغو» را بزنید.")

    def operations_callback(self, session, chat, user, state, admin, data):
        _, action, *args = data.split(":")
        number = int(args[0]) if len(args) == 1 and re.fullmatch("[0-9]{1,9}", args[0]) else None
        numeric = len(args) in (1,2) and all(re.fullmatch('[0-9]{1,9}',a) for a in args)
        if action in ('mine','receipts') and numeric:
            return self.my_bills(session,chat,user,int(args[0]),action,int(args[1]) if len(args)==2 else 0)
        if action=='detail' and number:
            return self.my_bills(session,chat,user,detail=number)
        if action == "pay" and number is not None:
            return self.pay(session, chat, user, number)
        if action == "via" and len(args) == 2 and re.fullmatch("[0-9]{1,9}", args[0]):
            return self.pay(session, chat, user, int(args[0]), args[1])
        if not admin:
            return self.say(session, chat, "فقط مدیر مجاز است.")
        other_pick = action == 'pick' and state.data.get('purpose') in ('broadcast','delegate')
        if not other_pick and action not in ('week','dates','delegate') and not self.allow(session, chat, ['finance']):
            return
        if action in ('fees','guide','sheet','sheetall','sheetrooms','xlsxpeople','format','uploadfees','room','roomxls','roomall','roompick','roomreport','person','edit','members','remove','apply'):
            return self.fee_tool(session, chat, user, state, action, args, number)
        if action == 'blank':
            if not self.allow(session, chat, ["excel"]):
                return
            if not available(session, self.config):
                return self.say(session, chat, "ابتدا مالک بات باید یک درگاه پرداخت فعال کند.")
            names = session.scalars(select(Classroom.title).order_by(Classroom.title))
            content = excel.workbook("fees", class_names=names)
            self.set_state(state, mode="ops_fees")
            return self.finance_file(session, chat, user, content, "fees.xlsx",
                "📥 هر ردیف یک هزینه است. عنوان و مبلغ هر نفر را به تومان بنویسید و مخاطب را انتخاب کنید.\n"
                "👥 همه: ستون آخر خالی بماند.\n🏫 کلاس: نام کلاس را از برگهٔ راهنما کپی کنید.\n"
                "👤 شخص: کد ملی ۱۰ رقمی را وارد کنید.\nفایل تکمیل‌شده را برای پیش‌نمایش بفرستید.")
        if action == "batch" and state.data.get("mode") == "ops_batch" and args == [state.data["key"]]:
            return self.issue_batch(session, chat, user, state)
        if action == "pick" and len(args) == 3 and re.fullmatch("[0-9]{1,7}", args[1]) and re.fullmatch(
                "page|done|one|all|[0-9]{1,9}", args[2]):
            return self.pick(session, chat, user, state, args[0], int(args[1]), args[2])
        if action == "issue" and state.data.get("mode") == "ops_confirm" and args == [state.data["key"]]:
            return self.issue_fee(session, chat, user, state)
        if action == "week" and number in (0, 1):
            today = excel.today()[0]
            start = today - timedelta(days=(today.weekday()+2) % 7 + number * 7)
            return self.roll_report(session, chat, user, start, start + timedelta(days=6))
        if action=='finance':
            self.set_state(state)
            return self.operations_menu(session,chat,user,state,FINANCE)
        if action=='search':
            self.set_state(state,mode='ops_search')
            return self.say(session,chat,'بخشی از عنوان هزینه را بفرستید.')
        if action in ('list','archive') and numeric:
            search = state.data.get('search','') if action=='list' and state.data.get('mode')=='ops_results' else ''
            return self.topics(session,chat,action,int(args[0]),int(args[1]) if len(args)==2 else 0,search=search)
        if action in ('paid','due') and numeric and len(args)==2:
            return self.payment_names(session,chat,action,int(args[0]),int(args[1]))
        if action=='remind' and number:
            return self.reminder(session,chat,user,state,number)
        if action=='notify' and len(args)==2 and re.fullmatch('[0-9]{1,9}',args[0]):
            return self.reminder(session,chat,user,state,int(args[0]),args[1])
        if action in ("report", "export", "close", "open") and number is not None:
            fee = session.get(Fee, number, with_for_update=True)
            if not fee:
                return
            if action in ("close", "open"):
                if removed(session,number):
                    return self.say(session,chat,'هزینه حذف شده و قابل بازگشایی نیست.')
                fee.active = action == "open"
                self.audit(session, user, "fee_" + action, fee_id=fee.id)
            return self.fee_report(session, chat, user, fee, action == "export")
        prompts = {"dates": "تاریخ شمسی یا ابتدا و انتهای بازه را بفرستید؛ نمونه: ۱۴۰۵/۰۹/۰۱ ۱۴۰۵/۰۹/۰۷",
                   "delegate": "کد ملی دانش‌آموز مسئول را بفرستید.",
                   "title": "عنوان هزینه را وارد کنید (تا ۳۲ نویسه)."}
        if action == 'new':
            self.set_state(state)
            return self.education_say(session,chat,'➕ تعریف هزینه',[
                [('👥 تمام دانش‌آموزان','ops:everyone')],[('🏫 انتخاب یک یا چند کلاس','ops:classes')],
                [('📥 قالب عمومی اکسل','ops:blank')],[('📤 بارگذاری هزینه‌ها','ops:uploadfees')],[('🔙 بازگشت','ops:finance')]])
        if action in ('everyone','classes'):
            if not available(session, self.config):
                return self.say(session, chat, "ابتدا مالک بات باید یک درگاه پرداخت فعال کند.")
            self.set_state(state,mode='ops_title',everyone=action=='everyone')
            return self.say(session,chat,prompts['title'])
        if action == "token" and user == self.config.admin_id:
            prompts["token"] = "توکن پرداخت کیف پول بله را از @botfather بگیرید و اینجا بفرستید. توکن ورود بازو را نفرستید."
        if action in ("payping", "custom") and user == self.config.admin_id:
            self.set_state(state, mode="ops_token", gateway=action)
            return self.say(session, chat, "توکن دریافتی از پنل پی‌پینگ را بفرستید." if action == "payping" else
                            "نام انگلیسی درگاه و توکن را با فاصله بفرستید؛ نمونه: mybank TOKEN\nفعال‌سازی به اتصال درگاه روی سرور نیاز دارد.")
        if action in prompts:
            self.set_state(state, mode="ops_" + action)
            self.say(session, chat, prompts[action])

    def preview_fee(self, session, chat, state, ids, student=None):
        d = state.data
        query = select(Student.id).where(Student.active.is_(True))
        if student:
            query = query.where(Student.id == student.id)
        elif ids:
            query = query.join(Enrollment).where(Enrollment.classroom_id.in_(ids))
        if d.get('room') and d.get('selected'):
            query = query.where(Student.id.in_(d['selected']))
        targets = list(session.scalars(query.distinct()))
        if not targets:
            return self.say(session, chat, "دانش‌آموز فعالی پیدا نشد.")
        scope = student.full_name if student else self.scope_label(session, ids)
        key = secrets.token_hex(6)
        if d.get('room') and d.get('selected'):
            scope += ' | منتخب'
        self.set_state(state, mode="ops_confirm", key=key, targets=targets, scope=scope, title=d["title"], amount=d["amount"], rooms=ids)
        warning = duplicate_warning(session,[state.data])
        self.education_say(session, chat, warning + f"{d['title']} | {scope}\n{len(targets)} نفر، هر نفر {d['amount']:,} تومان"
                           f"\nجمع: {len(targets)*d['amount']:,} تومان", [[("ثبت و اطلاع‌رسانی", "ops:issue:" + key)], [("لغو", "cancel")]])

    def preview_fee_file(self, session, chat, state, document):
        if not self.allow(session, chat, ["excel"]):
            return
        if not isinstance(document, dict) or not document:
            return self.say(session, chat, "فایل اکسل تکمیل‌شدهٔ هزینه‌ها را بفرستید.")
        try:
            records = parse_roster(session, self.api.download(document), self.config.max_excel_rows)
            batch, _ = fee_batch(session, records, self.config.max_excel_rows)
        except BaleError as error:
            if error.code not in (400, 403, 404):
                raise
            return self.say(session, chat, "دانلود از بله ممکن نشد. فایل را دوباره بفرستید.")
        except ValueError as error:
            return self.say(session, chat, f"هیچ هزینه‌ای ثبت نشد. {error}\nفایل را اصلاح و دوباره ارسال کنید.")
        key = secrets.token_hex(6)
        self.set_state(state, mode="ops_batch", key=key, batch=batch)
        lines = [duplicate_warning(session,batch) + '📋 پیش‌نمایش هزینه‌ها']
        for r in batch[:10]:
            lines.append(f"ردیف {r['row']} | {r['title']} | {r['scope']} | {len(r['targets'])} نفر × {r['amount']:,} تومان")
        if len(batch) > 10:
            lines.append(f"و {len(batch)-10} ردیف دیگر از فایل")
        count = sum(len(r["targets"]) for r in batch)
        total = sum(len(r["targets"]) * r["amount"] for r in batch)
        people = len({sid for r in batch for sid in r["targets"]})
        lines.append(f"\n{len(batch)} هزینه | {people} نفر | {count} صورت‌حساب\nجمع: {total:,} تومان")
        self.education_say(session, chat, "\n".join(lines),
                           [[("ثبت و اطلاع‌رسانی", "ops:batch:" + key)], [("لغو", "cancel")]])

    def issue_batch(self, session, chat, user, state):
        batch = state.data["batch"]
        self.set_state(state)
        if not self.allow(session, chat, ["excel"]):
            return
        try:
            current, students = fee_batch(session, batch, self.config.max_excel_rows)
        except excel.ExcelError as error:
            return self.say(session, chat, f"هیچ هزینه‌ای ثبت نشد. {error}")
        if current != batch or not available(session, self.config):
            return self.say(session, chat, "مخاطبان یا وضعیت درگاه تغییر کرده است؛ فایل را دوباره بررسی کنید.")
        for item in batch:
            self.create_fee(session, user, item, [students[sid] for sid in item["targets"]])
        count = sum(len(r["targets"]) for r in batch)
        self.say(session, chat, f"✅ {len(batch)} هزینه ثبت و {count} صورت‌حساب صادر شد.")

    def issue_fee(self, session, chat, user, state):
        d = state.data
        q = select(Student).where(Student.id.in_(d['targets']), Student.active.is_(True))
        if d.get('rooms'):
            q = q.where(Student.id.in_(select(Enrollment.student_id).where(Enrollment.classroom_id.in_(d['rooms']))))
        students = session.scalars(q).all()
        self.set_state(state)
        if len(students) != len(d["targets"]) or not available(session, self.config):
            return self.say(session, chat, "اطلاعات تغییر کرده است؛ دوباره شروع کنید.")
        fee = self.create_fee(session, user, d, students)
        self.say(session, chat, f"هزینهٔ شماره {fee.id} برای {len(students)} نفر ثبت شد.")

    def create_fee(self, session, user, d, students):
        fee = Fee(title=d["title"], amount=d["amount"], audience=d["scope"])
        session.add(fee)
        session.flush()
        for student in students:
            bill = Bill(student_id=student.id, fee_id=fee.id, payload=secrets.token_hex(24))
            session.add(bill)
            if student.chat_id and student.bale_user_id:
                session.add(Outbox(method="sendMessage", dedupe_key=f"billnotice:{fee.id}:{student.id}:{student.bale_user_id}",
                                   payload={"chat_id": student.chat_id, "text": f"{fee.title} | {fee.amount:,} تومان\nاز «{PAYMENTS}» پرداخت کنید.",
                                            "reply_markup": {"inline_keyboard": [[{"text": PAYMENTS, "callback_data": "ops:mine:0"}]]}}))
        self.audit(session, user, "fee_created", fee_id=fee.id, count=len(students))
        return fee

    def fee_report(self, session, chat, user, fee, export):
        items = session.execute(select(Bill, Student).outerjoin(Student).where(Bill.fee_id == fee.id)
                                .order_by(Bill.paid_at.is_not(None), Student.full_name)).all()
        paid = sum(bool(b.paid_at) for b, _ in items)
        pending = sum(bool(b.checkout and not b.paid_at) for b, _ in items)
        title = (f"#{fee.id} {fee.title} | {fee.amount:,} تومان\n{fee.audience}\nپرداخت‌شده: {paid} نفر"
                 f" | جمع: {paid*fee.amount:,} تومان\nپرداخت‌نشده: {len(items)-paid-pending} | در انتظار تأیید: {pending}")
        if not export:
            return self.report_buttons(session,chat,fee,title)
        if not self.allow(session, chat, ["excel"]):
            return
        classes = defaultdict(list)
        for sid, label in session.execute(select(Enrollment.student_id, Classroom.title).join(Classroom)):
            classes[sid].append(label)
        rows = []
        for b, s in items:
            status = "پرداخت شده" if b.paid_at else "در انتظار تأیید" if b.checkout else "پرداخت نشده"
            when = b.paid_at.replace(tzinfo=timezone.utc).astimezone(TEHRAN) if b.paid_at else None
            rows.append([fee.title, s.full_name if s else "پرونده حذف شده", s.national_id if s else "",
                         "، ".join(classes[b.student_id]), fee.amount, status,
                         jalali_day(when.date()) + when.strftime(" %H:%M") if when else "", b.tracking or b.checkout])
        content = excel.workbook("payments", rows)
        self.finance_file(session, chat, user, content, f"payments-{fee.id}.xlsx", title)

    def finance_file(self, session, chat, user, content, name, title):
        session.add(Outbox(method="sendDocument", dedupe_key=f"financial:{user}:{secrets.token_hex(8)}",
                           payload={"chat_id": chat, "caption": title[:900], "_file": {
                               "name": name, "content": base64.b64encode(content).decode()}}))

    def roll_report(self, session, chat, user, start, end):
        if not self.allow(session, chat, ["attendance", "attendance_history"]):
            return
        query = select(Classroom.title, Attendance, Student).select_from(Attendance).join(Classroom).join(Student).where(
            Attendance.session_date.between(start, end)).order_by(Classroom.title, Attendance.session_date,
                                                                  Attendance.status, Student.full_name)
        rows = [(name, a.jalali_date, attendance_label(a), s.full_name, s.national_id) for name, a, s in session.execute(query)]
        seen = {r[0] for r in rows}
        missing = [name for name in session.scalars(select(Classroom.title).order_by(Classroom.title)) if name not in seen]
        heading = f"حضور و غیاب | {jalali_day(start)} تا {jalali_day(end)} | {len(rows)} ثبت"
        export = self.has_education_excel(session)
        lines = ["📋 " + heading]
        if len(rows) <= 60 or not export:
            previous = None
            for name, day, status, full_name, _ in rows:
                if previous != (name, day):
                    lines.append(f"\n🏫 {name} | {day}")
                    previous = name, day
                icon = "🔴" if status == "غایب" else "🕒" if "تأخیر" in status else "🟢"
                lines.append(f"{icon} {full_name} — {status}")
        else:
            lines.append("جزئیات حضور و غیاب در فایل اکسل آمده است.")
        lines.append(f"\n📊 کلاس‌های دارای ثبت: {len(seen)} از {len(seen) + len(missing)}")
        if missing:
            lines.append("\n━━━━━━━━━━━━━━━━━━")
            lines.append(f"⚠️ کلاس‌های بدون ثبت حضور و غیاب ({len(missing)})")
            lines.append("در این بازه برای این کلاس‌ها هیچ رکوردی ثبت نشده؛ این فهرست، فهرست غایبان نیست.")
            lines.extend(f"🟠 {name}" for name in missing)
        self.say(session, chat, "\n".join(lines))
        if rows and export:
            self.education_report_document(session, chat, user, None, "attendance", "all_rolls", rows,
                                           f"attendance-all-{start}-{end}.xlsx", heading)
