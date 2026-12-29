"""Student fee templates and admin workflows. No schema changes."""
import re
import secrets
from collections import defaultdict
from io import BytesIO
from zipfile import ZipFile

from openpyxl import Workbook, load_workbook
from openpyxl.styles import PatternFill, Font
from sqlalchemy import select

from . import excel
from .features import enabled
import json
from .finance_views import PREFIX, removed, archived_ids
from .models import Setting, Bill, Classroom, Enrollment, Fee, Student

HEADER = ('ردیف', 'نام دانش‌آموز', 'کد ملی', 'کلاس', 'عنوان هزینه', 'مبلغ (تومان)')
EMPTY = 'بدون عضویت'


def roster(session, rooms=None, selected=None):
    people = select(Student).where(Student.active.is_(True)).order_by(Student.full_name, Student.id)
    if selected is not None:
        people = people.where(Student.id.in_(selected))
    classes = defaultdict(list)
    for sid, cid, name in session.execute(select(Enrollment.student_id, Classroom.id, Classroom.title).join(Classroom).order_by(Classroom.title)):
        if rooms is None or cid in rooms:
            classes[sid].append((cid, name))
    groups = defaultdict(list)
    combined = []
    for s in session.scalars(people):
        if rooms is not None and not classes[s.id]:
            continue
        names = classes[s.id] or [(0, EMPTY)]
        combined.append((s.full_name, s.national_id, '، '.join(n for _, n in names)))
        for cid, name in names:
            groups[cid, name].append((s.full_name, s.national_id, name))
    return combined, groups


def template(groups):
    book = Workbook()
    book.remove(book.active)
    for (cid, name), students in groups.items():
        title = re.sub(r'[\\/*?:\[\]]', '-', f'{cid}-{name}')[:31].strip("'")
        sheet = book.create_sheet(title)
        sheet.sheet_view.rightToLeft = True
        sheet.freeze_panes = 'E2'
        sheet.append(HEADER)
        for c, width in zip('ABCDEF', (10, 30, 19, 35, 32, 22)):
            sheet.column_dimensions[c].width = width
        for i, student in enumerate(students, 1):
            sheet.append([i, *student, None, None])
        for row in sheet:
            for cell in row:
                if isinstance(cell.value, str):
                    cell.data_type = 's'
                if cell.row == 1:
                    cell.font = Font(color='FFFFFF', bold=True)
                if cell.column == 3:
                    cell.number_format = '@'
                cell.fill = PatternFill('solid', fgColor='145665' if cell.row == 1 else 'FFF1B8' if cell.column > 4 else 'E0F3EF')
        sheet.auto_filter.ref = sheet.dimensions
    stream = BytesIO()
    book.save(stream)
    return stream.getvalue()


def parse_roster(session, content, limit):
    try:
        with ZipFile(BytesIO(content)) as z:
            if sum(i.file_size for i in z.infolist()) > 32 * 1024 * 1024:
                raise excel.ExcelError('حجم فایل زیاد است.')
        book = load_workbook(BytesIO(content), read_only=True, data_only=False)
    except excel.ExcelError:
        raise
    except Exception as err:
        raise excel.ExcelError('فایل معتبر xlsx لازم است.') from err
    try:
        if '_meta' in book.sheetnames:
            return excel.parse(content, 'fees', None, limit)['rows']
        people, groups = roster(session)
        valid = {(name, code): classes.split('، ') for name, code, classes in people}
        for (_, name), members in groups.items():
            for person, code, _ in members:
                valid[person, code].append(name)
        records, errors = [], []
        count = 0
        for sheet in book:
            if sheet.max_column != 6 or not sheet.max_row or sheet.max_row > limit + 1:
                raise excel.ExcelError('ابعاد نامعتبر در ' + sheet.title)
            rows = sheet.values
            if next(rows, ()) != HEADER:
                raise excel.ExcelError('ستون‌های قالب تغییر کرده‌اند: ' + sheet.title)
            for n, (_, name, code, classes, title, amount) in enumerate(rows, 2):
                if title in (None, '') and amount in (None, ''):
                    continue
                count += 1
                if count > limit:
                    raise excel.ExcelError(f'حداکثر {limit} ردیف هزینه مجاز است.')
                ref = f'{sheet.title} / {n}'
                title = str(title or '').strip()
                amount = excel.normalize(str(amount or ''))
                allowed = valid.get((name, code), [])
                if not allowed or not isinstance(classes, str) or not set(classes.split('، ')).issubset(allowed):
                    errors.append(ref + ': مشخصات یا عضویت دانش‌آموز معتبر نیست.')
                elif not 1 <= len(title) <= 32 or title.startswith('=') or not title.isprintable() and any(ord(c)<32 for c in title):
                    errors.append(ref + ': عنوان یک‌خطی ۱ تا ۳۲ حرف لازم است.')
                elif not re.fullmatch('[1-9][0-9]{0,9}', amount):
                    errors.append(ref + ': مبلغ مثبت به تومان لازم است.')
                else:
                    records.append(dict(row=ref, title=title, amount=int(amount), audience='شخص', target=code))
        if errors:
            raise excel.ExcelError(f'{len(errors)} خطا، {len(records)} ردیف معتبر\n' + '\n'.join(errors[:25]))
        if not records:
            raise excel.ExcelError('عنوان و مبلغ حداقل یک نفر را وارد کنید.')
        return records
    finally:
        book.close()


def locked(bill):
    return bool(bill.checkout or bill.paid_at or bill.tracking or bill.payer)


def snapshot(fee, bills):
    return [fee.title, fee.amount, fee.active, [[b.id, b.student_id, locked(b)] for b in bills]]


class FeeTools:
    def formats(self, session, chat, state, rooms=None, selected=None):
        key = secrets.token_hex(5)
        self.set_state(state, mode='ops_format', rooms=rooms, selected=selected, key=key)
        self.education_say(session, chat, 'نوع خروجی را انتخاب کنید. در فهرست کلی هر نفر فقط یک بار می‌آید.',
            [[(label, f'ops:format:{key}:{kind}')] for kind, label in [('one','📋 لیست کلی'), ('tabs','📚 هر کلاس یک شیت'), ('files','📁 فایل جدا برای هر کلاس')]])

    def students_page(self, session, chat, state, page):
        d = state.data
        query = select(Student).where(Student.active.is_(True))
        if d['room']:
            query = query.join(Enrollment).where(Enrollment.classroom_id == d['room'])
        people = list(session.scalars(query.order_by(Student.full_name, Student.id).offset(page*8).limit(9)))
        prefix = 'ops:person:' + d['key'] + ':'
        rows = [[(('✅ ' if s.id in d['selected'] else '▫️ ') + s.full_name + ' • ' + s.national_id[-4:], prefix + f'{page}:{s.id}')] for s in people[:8]]
        if page:
            rows.append([('قبلی', prefix + f'{page-1}:page')])
        if len(people)>8:
            rows.append([('بعدی', prefix + f'{page+1}:page')])
        rows += [[(label, prefix + '0:' + action)] for label, action in [('انتخاب همه','all'), ('لغو انتخاب‌ها','clear'), ('✅ تأیید','done')]]
        self.education_say(session, chat, f"انتخاب دانش‌آموزان | {len(d['selected'])} نفر", rows)

    def fee_tool(self, session, chat, user, state, action, args, number):
        d = state.data
        show = lambda text, rows: self.education_say(session, chat, text, [[r] for r in rows])
        tell = lambda msg: self.say(session, chat, msg)
        if action in ('fees','uploadfees','sheet','format','guide','roomxls','xlsxpeople') and not self.allow(session, chat, ['excel']):
            return
        if action == 'fees':
            return show('📊 اکسل هزینه‌ها', [('📥 دریافت قالب دانش‌آموزان','ops:sheet'), ('📄 قالب عمومی بدون اسامی','ops:blank'), ('📖 راهنما','ops:guide'), ('📤 آپلود اکسل هزینه','ops:uploadfees')])
        if action == 'guide':
            return tell('فقط ستون‌های زرد را پر کنید: عنوان و مبلغ هر نفر به تومان، بدون جداکننده. هر دو خالی یعنی بدون هزینه. برای دانش‌آموز چندکلاسه یک عنوان را فقط یک بار وارد کنید. فایل‌های جدا را تک‌تک بارگذاری و تأیید کنید.')
        if action == 'sheet':
            return show('مخاطبان فایل', [('👥 همه دانش‌آموزان','ops:sheetall'), ('🏫 یک یا چند کلاس','ops:sheetrooms')])
        if action == 'sheetall':
            return self.formats(session, chat, state)
        if action == 'sheetrooms':
            self.set_state(state, mode='ops_pick', purpose='sheet', key=secrets.token_hex(6), selected=[])
            return self.choose_classes(session, chat, state)
        if action == 'uploadfees':
            self.set_state(state, mode='ops_fees')
            return tell('فایل تکمیل‌شده xlsx را برای پیش‌نمایش بفرستید.')
        if action == 'format' and len(args)==2 and d.get('mode')=='ops_format' and args[0]==d['key'] and args[1] in ('one','tabs','files'):
            people, groups = roster(session, d['rooms'], d['selected'])
            if not people:
                return tell('دانش‌آموز فعالی پیدا نشد.')
            if args[1]=='one':
                groups = {(0,'فهرست کلی'): people}
            limit = self.config.max_excel_rows
            if max(map(len, groups.values())) > limit or (args[1]!='files' and len(people)>limit):
                return tell('تعداد بیشتر از حد مجاز است؛ کلاس‌های کمتری انتخاب کنید.')
            chunks = [{k:v} for k,v in groups.items()] if args[1]=='files' else [groups]
            for i, chunk in enumerate(chunks, 1):
                caption = next(iter(chunk))[1] if len(chunk)==1 else 'فهرست کلاس‌ها'
                self.finance_file(session, chat, user, template(chunk), f'fees-{i}.xlsx', caption + ' | فقط ستون‌های زرد را پر کنید. مبلغ به تومان.')
            self.set_state(state, mode='ops_fees')
            return show('فایل‌ها را جداگانه بفرستید.', [('📤 آپلود اکسل هزینه','ops:uploadfees')])
        if action in ('room','roomxls','roomall','roompick','roomreport'):
            room = session.get(Classroom, number) if number else None
            if not room:
                return tell('کلاس پیدا نشد.')
            if action=='room':
                return show(room.title, [('👥 کل کلاس',f'ops:roomall:{number}'), ('👤 انتخاب دانش‌آموزان',f'ops:roompick:{number}'), ('📥 اکسل کلاس',f'ops:roomxls:{number}')])
            if action=='roomreport':
                lines = ['📊 ' + room.title + ' | اعضای فعلی']
                totals = defaultdict(int)
                deleted = archived_ids(session)
                for student, bill, fee in session.execute(select(Student, Bill, Fee).select_from(Enrollment).join(Student).join(Bill, Bill.student_id==Student.id).join(Fee, Fee.id==Bill.fee_id).where(Enrollment.classroom_id==number).order_by(Student.full_name)):
                    if fee.id in deleted:
                        continue
                    status = '✅ پرداخت' if bill.paid_at else '⏳ در جریان' if locked(bill) else '🔴 بدهی' if fee.active else '⚪ بسته'
                    totals[status] += fee.amount
                    lines.append(f'{student.full_name} | {fee.title} | {fee.amount:,} | {status}')
                return tell('\n'.join(lines + [f'{k}: {v:,} تومان' for k,v in totals.items()]) if totals else 'صورت‌حسابی ثبت نشده است.')
            if action=='roomxls':
                return self.formats(session, chat, state, [number])
            if action=='roomall':
                self.set_state(state, mode='ops_title', room=number, selected=None)
                return tell('عنوان هزینه کلاس را بفرستید.')
        if action == 'roompick':
            self.set_state(state, mode='ops_people', key=secrets.token_hex(5), selected=[], room=number if action=='roompick' else None)
            return self.students_page(session, chat, state, 0)
        if action=='person' and len(args)==3 and d.get('mode')=='ops_people' and args[0]==d['key'] and re.fullmatch('[0-9]{1,7}',args[1]):
            page, choice = int(args[1]), args[2]
            ids = set(d['selected'])
            if choice=='all':
                q = select(Student.id).where(Student.active.is_(True))
                if d['room']:
                    q = q.join(Enrollment).where(Enrollment.classroom_id==d['room'])
                ids = set(session.scalars(q))
            elif choice=='clear':
                ids.clear()
            elif re.fullmatch('[0-9]{1,12}', choice):
                ids ^= {int(choice)}
            elif choice=='done':
                if not ids:
                    return tell('حداقل یک نفر را انتخاب کنید.')
                if not d['room']:
                    return self.formats(session, chat, state, selected=sorted(ids))
                self.set_state(state, mode='ops_title', room=d['room'], selected=sorted(ids))
                return tell('عنوان هزینه افراد انتخاب‌شده را وارد کنید.')
            self.set_state(state, **{**d, 'selected':sorted(ids)})
            return self.students_page(session, chat, state, page)
        if action in ('edit','remove','members','apply'):
            if action=='apply':
                if d.get('mode')!='ops_change' or args!=[d['key']]:
                    return tell('تأیید منقضی شده است.')
                number = d['fee']
            fee = session.get(Fee, number, with_for_update=True) if number else None
            if not fee or removed(session,number):
                return tell('هزینه پیدا نشد.')
            bills = list(session.scalars(select(Bill).where(Bill.fee_id==number).order_by(Bill.id).with_for_update()))
            snap = snapshot(fee,bills)
            if action=='apply':
                self.set_state(state)
                if snap!=d['snapshot']:
                    return tell('وضعیت تغییر کرد؛ دوباره بررسی کنید.')
                return self.apply_change(session, chat, user, fee, bills, d)
            base = dict(fee=number, snapshot=snap, key=secrets.token_hex(6), change=action)
            if action=='remove':
                self.set_state(state, mode='ops_change', **base)
                msg = f'حذف غیرقابل بازگشت؛ {sum(not locked(b) for b in bills)} صورت‌حساب آزاد حذف می‌شود. سوابق تراکنش‌ها باقی می‌ماند.'
                return show(f'{fee.title} | {len(bills)} نفر\n{msg}', [('تأیید', 'ops:apply:'+base['key']), ('لغو','cancel')])
            self.set_state(state, mode='ops_modify', **base)
            return tell('کد ملی افراد را با فاصله وارد کنید. + برای افزودن و - برای حذف، مانند +0012345678 -0012345679' if action=='members' else f'{fee.title} | {fee.amount:,} تومان\nخط اول عنوان جدید و خط دوم مبلغ به تومان را وارد کنید. فقط صورت‌حساب‌های آزاد تغییر می‌کنند.')
        return tell('گزینه منقضی شده است؛ دوباره انتخاب کنید.')

    def change_preview(self, session, chat, state, text):
        d = state.data
        data = dict(d, mode='ops_change')
        if d['change']=='edit':
            parts = text.strip().splitlines()
            if len(parts)!=2 or not 1<=len(parts[0].strip())<=32 or not re.fullmatch('[1-9][0-9]{0,9}',excel.normalize(parts[1])):
                return self.say(session, chat, 'عنوان ۱ تا ۳۲ حرف و مبلغ مثبت در خط جداگانه لازم است.')
            data.update(title=parts[0].strip(), amount=int(excel.normalize(parts[1])))
            count = sum(not x[2] for x in d['snapshot'][3])
            msg = f"{data['title']} | {data['amount']:,} تومان | {count} صورت‌حساب آزاد\nپرداخت‌ها و تراکنش‌های قبلی بدون تغییر می‌مانند."
        else:
            changes, names = {}, []
            for token in text.split():
                if not re.fullmatch(r'[+-]\d{10}',token):
                    return self.say(session, chat, 'پیش از هر کد ملی ۱۰ رقمی علامت + یا - قرار دهید.')
                s = session.scalar(select(Student).where(Student.national_id==excel.national_id(token[1:])))
                if not s or str(s.id) in changes:
                    return self.say(session, chat, 'کد ملی تکراری یا نامعتبر است.')
                changes[str(s.id)] = token[0]
                names.append(token[0] + ' ' + s.full_name)
            if not changes:
                return self.say(session, chat, 'کد ملی لازم است.')
            data['changes'] = changes
            msg = '\n'.join(names)
        self.set_state(state, **data)
        self.education_say(session, chat, f"هزینه #{d['fee']} | {d['snapshot'][0]}\n"+msg, [[('✅ تأیید','ops:apply:'+d['key'])],[('لغو','cancel')]])

    def apply_change(self, session, chat, user, fee, bills, d):
        free = [b for b in bills if not locked(b)]
        if d['change']=='remove':
            fee.active = False
            session.add(Setting(key=PREFIX+str(fee.id), value=json.dumps([b.student_id for b in free])))
            for b in free:
                session.delete(b)
            msg = f'هزینه حذف شد؛ {len(free)} صورت‌حساب لغو شد. گزارش محفوظ است.'
        elif d['change']=='edit':
            if not free:
                return self.say(session, chat, 'صورت‌حساب قابل ویرایش وجود ندارد.')
            target = fee
            if len(free)!=len(bills):
                target = Fee(title=d['title'], amount=d['amount'], audience=fee.audience, active=fee.active)
                session.add(target)
                session.flush()
            target.title, target.amount = d['title'], d['amount']
            for bill in free:
                bill.fee_id = target.id
                bill.payload = secrets.token_hex(24)
            msg = f'هزینه #{target.id} برای {len(free)} نفر به‌روز شد.'
        else:
            current = {b.student_id:b for b in bills}
            add, remove = [], []
            for key, op in d['changes'].items():
                sid = int(key)
                s = session.get(Student,sid)
                if op=='+' and s and s.active and sid not in current and fee.active:
                    add.append(s)
                elif op=='-' and current.get(sid) in free:
                    remove.append(current[sid])
                else:
                    return self.say(session, chat, 'عضویت نامعتبر، هزینه بسته یا تراکنش ثبت‌شده است. تغییری انجام نشد.')
            for b in remove:
                session.delete(b)
            for s in add:
                session.add(Bill(student_id=s.id, fee_id=fee.id, payload=secrets.token_hex(24)))
            fee.audience = 'فهرست سفارشی'
            msg = f'{len(add)} نفر اضافه و {len(remove)} نفر حذف شدند.'
        self.audit(session, user, 'fee_'+d['change'], fee_id=fee.id, previous=d['snapshot'][:3], result=msg)
        self.say(session, chat, msg)
