import json
import secrets
from collections import defaultdict
from sqlalchemy import select, func
from .models import Bill, Fee, Student, Setting, Outbox
from .features import enabled

PREFIX = 'finance:removed:'


def topic(text):
    return ' '.join(text.translate(str.maketrans('يك\u200c', 'یک ')).split()).casefold()


def removed(session, fid):
    return session.get(Setting, PREFIX + str(fid))


def archived_ids(session):
    return {int(k[len(PREFIX):]) for k in session.scalars(select(Setting.key).where(Setting.key.startswith(PREFIX))) if k[len(PREFIX):].isdigit()}


def duplicate_warning(session, batch):
    prior = set()
    deleted = archived_ids(session)
    amounts = {r['amount'] for r in batch}
    for fid, title, amount, sid in session.execute(select(Fee.id, Fee.title, Fee.amount, Bill.student_id).join(Bill).where(Fee.amount.in_(amounts))):
        if fid not in deleted:
            prior.add((topic(title), amount, sid))
    count = 0
    for r in batch:
        for sid in r['targets']:
            key = topic(r['title']), r['amount'], sid
            count += key in prior
            prior.add(key)
    return f'⚠️ {count} صورت‌حساب با عنوان، مبلغ و فرد یکسان پیدا شد. فقط اگر هزینه جداست ثبت کنید.\n' if count else ''


def nav(rows, page, size, link):
    buttons = []
    if page:
        buttons.append(('قبلی', link(page-1)))
    if size > (page+1)*8:
        buttons.append(('بعدی', link(page+1)))
    if buttons:
        rows.append(buttons)


class FinanceViews:
    def topics(self, session, chat, kind, page=0, anchor=0, student=None, search=''):
        personal = kind in ('mine','receipts')
        deleted = archived_ids(session)
        groups = defaultdict(list)
        if personal:
            query = select(Fee, Bill).join(Bill).where(Bill.student_id==student.id)
            query = query.where(Bill.paid_at.is_not(None)) if kind=='receipts' else query.where(Bill.paid_at.is_(None), Fee.active | Bill.checkout.is_not(None))
            entries = session.execute(query.order_by(Fee.id.desc()))
        else:
            entries = ((f,None) for f in session.scalars(select(Fee).order_by(Fee.id.desc())))
        for f,b in entries:
            if kind!='receipts' and (f.id in deleted)!=(kind=='archive'):
                continue
            if search in topic(f.title):
                groups[topic(f.title)].append((f,b))
        title = {'mine':'💳 پرداخت هزینه‌ها','receipts':'🧾 رسیدهای من','list':'📊 گزارش هزینه‌ها','archive':'🗄 هزینه‌های حذف‌شده'}[kind]
        rows = []
        keys = list(groups)
        link = lambda p: f'ops:{kind}:{p}'
        if anchor:
            key = next((k for k in keys if any(f.id==anchor for f,b in groups[k])), None)
            if key is None:
                return self.topics(session, chat, kind, student=student)
            items = groups[key]
            ids = [f.id for f,b in items]
            if personal:
                count = len(items)
                total = sum(f.amount for f,b in items)
                paid = sum(f.amount for f,b in items if b.paid_at)
            else:
                counts = {fid:(n,m) for fid,n,m in session.execute(select(Bill.fee_id,func.count(),func.count(Bill.paid_at)).where(Bill.fee_id.in_(ids)).group_by(Bill.fee_id))}
                count = sum(n for n,m in counts.values())
                total = sum(f.amount*counts.get(f.id,(0,0))[0] for f,b in items)
                paid = sum(f.amount*counts.get(f.id,(0,0))[1] for f,b in items)
            title += f' | {key}\n{count} صورت‌حساب | جمع: {total:,} تومان\nدریافتی: {paid:,} | مانده: {total-paid:,} تومان'
            if kind=='archive':
                title += '\nفقط تراکنش‌های محفوظ؛ مانده قابل وصول نیست.'
            for f,b in items[page*8:page*8+8]:
                icon = ('✅' if b.paid_at else '⏳' if b.checkout else '💳') if b else ('🟢' if f.active else '🔒')
                dest = f'ops:detail:{b.id}' if b else f'ops:report:{f.id}'
                scope = '' if personal else ' | '+f.audience[:23]
                rows.append([(f'{icon} #{f.id} {key[:14]} | {f.amount:,} تومان{scope}',dest)])
            nav(rows,page,len(items),lambda p: link(p)+f':{anchor}')
            rows.append([('🔙 موضوعات',link(keys.index(key)//8))])
        else:
            for key in keys[page*8:page*8+8]:
                items = groups[key]
                rows.append([(f'📁 {key} ({len(items)})',link(0)+f':{items[0][0].id}')])
            nav(rows,page,len(keys),link)
            if not keys:
                title += '\nموردی پیدا نشد.'
            if kind=='mine':
                rows.append([('🧾 رسیدهای من','ops:receipts:0')])
            elif kind=='receipts':
                rows.append([('🔙 پرداخت هزینه‌ها','ops:mine:0')])
            else:
                if kind=='list':
                    rows.append([('🔍 جست‌وجوی موضوع','ops:search')])
                rows.append([('🔙 مدیریت مالی','ops:finance')])
        return self.education_say(session,chat,title,rows)

    def report_buttons(self, session, chat, fee, title):
        i = fee.id
        archive = removed(session,i)
        kind = 'archive' if archive else 'list'
        rows = [[('✅ پرداخت‌کنندگان',f'ops:paid:{i}:0'),('❌ پرداخت‌نکرده‌ها',f'ops:due:{i}:0')], [('📥 گزارش اکسل',f'ops:export:{i}')]]
        if archive:
            title += f'\n🗄 حذف شده | {len(json.loads(archive.value))} صورت‌حساب لغو شده'
        else:
            rows += [[('✏️ ویرایش هزینه',f'ops:edit:{i}'),('👥 مدیریت افراد',f'ops:members:{i}')], [('🔒 توقف دریافت',f'ops:close:{i}') if fee.active else ('🔓 فعال‌سازی',f'ops:open:{i}')], [('🗑 حذف هزینه',f'ops:remove:{i}')]]
            if fee.active:
                rows.append([('🔔 یادآوری پرداخت',f'ops:remind:{i}')])
        rows.append([('🔙 هزینه‌های موضوع',f'ops:{kind}:0:{i}')])
        return self.education_say(session,chat,title,rows)

    def payment_names(self, session, chat, action, fid, page):
        fee = session.get(Fee,fid)
        if not fee:
            return
        cond = Bill.paid_at.is_not(None) if action=='paid' else Bill.paid_at.is_(None)
        people = session.execute(select(Bill,Student).outerjoin(Student).where(Bill.fee_id==fid,cond).order_by(Student.full_name,Bill.id).offset(page*8).limit(9)).all()
        lines = [fee.title + (' | پرداخت‌شده' if action=='paid' else ' | پرداخت‌نشده')]
        for b,s in people[:8]:
            lines.append((s.full_name if s else 'پرونده حذف شده') + (' ⏳' if b.checkout and not b.paid_at else ''))
        rows = []
        nav(rows,page,page*8+len(people),lambda p:f'ops:{action}:{fid}:{p}')
        rows.append([('🔙 گزارش',f'ops:report:{fid}')])
        self.education_say(session,chat,'\n'.join(lines) if people else 'موردی نیست.',rows)

    def reminder(self, session, chat, user, state, fid, token=None):
        fee = session.get(Fee,fid,with_for_update=True)
        if not fee or not fee.active or removed(session,fid) or not enabled(session,'online_pay'):
            return self.say(session,chat,'دریافت آنلاین این هزینه فعال نیست.')
        people = list(session.scalars(select(Student).join(Bill).where(Bill.fee_id==fid,Bill.paid_at.is_(None),Bill.checkout.is_(None),Bill.tracking.is_(None),Bill.payer.is_(None),Student.active,Student.chat_id.is_not(None),Student.bale_user_id.is_not(None)).order_by(Student.id)))
        snap = [fid,fee.title,fee.amount,[s.id for s in people]]
        if not people:
            return self.say(session,chat,'بدهکار قابل دسترسی پیدا نشد.')
        if token is None:
            key = secrets.token_hex(6)
            self.set_state(state,mode='ops_reminder',key=key,snap=snap)
            return self.education_say(session,chat,f'{fee.title} | {fee.amount:,} تومان\nیادآوری به {len(people)} نفر ارسال شود؟',[[('تأیید',f'ops:notify:{fid}:{key}'),('لغو','cancel')]])
        d = state.data
        if d.get('mode')!='ops_reminder' or d.get('key')!=token or d.get('snap')!=snap:
            return self.say(session,chat,'تأیید منقضی شده؛ دوباره بررسی کنید.')
        self.set_state(state)
        for s in people:
            session.add(Outbox(method='sendMessage',dedupe_key=f'billnotice:{fid}:{s.id}:{s.bale_user_id}:{token}',payload={'chat_id':s.chat_id,'text':f'🔔 یادآوری پرداخت {fee.title} | {fee.amount:,} تومان\nاز بخش «پرداخت هزینه‌ها» اقدام کنید.'}))
        self.audit(session,user,'fee_reminder',fee_id=fid,count=len(people))
        self.say(session,chat,f'{len(people)} یادآوری در صف ارسال قرار گرفت.')
