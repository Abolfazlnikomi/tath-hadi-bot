import base64
import hashlib
import re
import secrets

from cryptography.fernet import Fernet, InvalidToken
from sqlalchemy import select

from .api import BaleError
from .education_access import bound_student
from .meetings import unanswered_invitation
from .models import Bill, Fee, Setting, Student, utcnow
from .features import enabled
from .preferences import is_admin, save_setting
from .gateways import endpoints, start_payment, resume_payment


TOKEN = "wallet:provider"


def valid_bill_notice(session, key, chat):
    _, fee_id, student_id, user_id, *_ = key.split(":")
    if not enabled(session, 'online_pay'):
        return False
    return session.scalar(select(Bill.id).join(Student).join(Fee, Bill.fee_id == Fee.id).where(
        Bill.student_id == int(student_id), Bill.fee_id == int(fee_id), Bill.paid_at.is_(None),
        Student.active.is_(True), Student.bale_user_id == int(user_id), Student.chat_id == chat,
        Bill.checkout.is_(None), Bill.payer.is_(None), Bill.tracking.is_(None), Fee.active.is_(True))) is not None


def cipher(config):
    key = hashlib.sha256(b"schoolbot-wallet-v1:" + config.token.encode()).digest()
    return Fernet(base64.urlsafe_b64encode(key))


def provider(session, config, gateway="bale"):
    row = session.get(Setting, TOKEN if gateway == "bale" else "wallet:gateway:" + gateway)
    if row:
        try:
            return cipher(config).decrypt(row.value.encode()).decode()
        except InvalidToken:
            return None


def available(session, config):
    return [name for name in ("bale", *endpoints()) if provider(session, config, name)]


def label(name):
    return {"bale": "بله", "payping": "پی‌پینگ"}.get(name, name)


def matches(payment, fee):
    return (payment.get("currency") == "IRR" and type(payment.get("total_amount")) is int
            and payment["total_amount"] == fee.amount * 10)


class PaymentsMixin:
    def wallet_setup(self, session, chat, user, state, text, message):
        gateway = state.data.get("gateway", "bale")
        self.set_state(state)
        if user != self.config.admin_id:
            return
        try:
            self.api.call("deleteMessage", {"chat_id": chat, "message_id": message["message_id"]})
        except BaleError:
            self.say(session, chat, "حذف پیام ممکن نشد؛ لطفاً پیام حاوی توکن را خودتان پاک کنید.")
        text = text.strip(" \r\n\t\u200e\u200f\u200b\ufeff")
        if gateway == "custom":
            gateway, _, text = text.partition(" ")
            gateway = gateway.lower()
            if not re.fullmatch("[a-z][a-z0-9_-]{1,29}", gateway) or gateway in ("bale", "custom"):
                return self.say(session, chat, "نام انگلیسی درگاه و سپس توکن را با یک فاصله بفرستید. از مدیریت مالی دوباره اقدام کنید.")
            text = text.strip()
        if gateway != "bale" and text.lower().startswith("bearer "):
            text = text[7:].strip()
        if not re.fullmatch(r"[!-~]{1,4096}", text) or text == self.config.token:
            return self.say(session, chat, "توکن نامعتبر است. دوباره از مدیریت مالی اقدام کنید.")
        if gateway != "bale":
            save_setting(session, "wallet:gateway:" + gateway, cipher(self.config).encrypt(text.encode()).decode())
            self.audit(session, user, "gateway_configured", gateway=gateway)
            info = ("اعتبار توکن هنگام ساخت لینک بررسی می‌شود." if gateway in endpoints() else
                    "برای فعال شدن، آدرس بازگشت HTTPS و اتصال درگاه باید روی سرور تنظیم شود.")
            return self.say(session, chat, f"توکن {label(gateway)} ذخیره شد. {info}")
        try:
            self.api.call("getWalletTransactions", {"provider_token": text, "page_size": 1})
        except BaleError as error:
            reason = ("بررسی فعلاً ممکن نیست؛ کمی بعد دوباره تلاش کنید." if error.code == 429 or error.code >= 500
                      else "توکن پرداخت و اتصال کیف پول به همین بازو را در @botfather بررسی کنید.")
            return self.say(session, chat, f"خطای بله ({error.code}). {reason} تنظیم قبلی تغییر نکرد.")
        if provider(session, self.config) != text:
            for bill in session.scalars(select(Bill).where(Bill.checkout.is_(None), Bill.paid_at.is_(None))):
                bill.payload = secrets.token_hex(24)
        save_setting(session, TOKEN, cipher(self.config).encrypt(text.encode()).decode())
        self.audit(session, user, "wallet_configured")
        self.say(session, chat, "کیف پول بله تأیید و ذخیره شد.")

    def my_bills(self, session, chat, user, page=0, kind='mine', anchor=0, detail=None):
        student = bound_student(session, user, chat)
        if not student:
            return self.say(session, chat, "ابتدا وارد حساب دانش‌آموزی شوید.")
        if detail is None:
            return self.topics(session,chat,kind,page,anchor,student)
        bill = session.get(Bill,detail)
        if not bill or bill.student_id != student.id:
            return self.say(session,chat,'صورت‌حساب در دسترس نیست.')
        fee = session.get(Fee,bill.fee_id)
        kind = 'receipts' if bill.paid_at else 'mine'
        rows = []
        title = f'#{fee.id} {fee.title} | {fee.amount:,} تومان'
        if bill.paid_at:
            title += f'\n✅ پرداخت شده | پیگیری: {bill.tracking}'
        elif fee.active:
            rows.append([('بررسی تراکنش' if bill.checkout else 'پرداخت',f'ops:pay:{detail}')])
        else:
            title += '\nپرداخت بسته است.'
        rows.append([('🔙 هزینه‌های موضوع',f'ops:{kind}:0:{fee.id}')])
        return self.education_say(session,chat,title,rows)

    def pay(self, session, chat, user, identifier, gateway=None):
        student = bound_student(session, user, chat)
        bill = session.get(Bill, identifier, with_for_update=True)
        if not student or not bill or bill.student_id != student.id:
            return self.say(session, chat, "صورت‌حساب در دسترس نیست.")
        fee = session.get(Fee, bill.fee_id)
        if bill.paid_at:
            return self.say(session, chat, f"✅ {fee.title} | {fee.amount:,} تومان\nپیگیری: {bill.tracking}")
        if bill.checkout:
            if bill.checkout.startswith("ext:"):
                if not fee.active or not enabled(session, 'online_pay'):
                    return self.say(session, chat, 'پرداخت آنلاین غیرفعال است؛ تأیید تراکنش قبلی همچنان انجام می‌شود.')
                return resume_payment(self, session, chat, user, bill, fee)
            result = self.api.call("inquireTransaction", {"transaction_id": bill.checkout})
            if (not isinstance(result, dict) or result.get("id") != bill.checkout
                    or result.get("status") not in ("failed", "rejected")):
                return self.say(session, chat, "در انتظار تأیید نهایی بله؛ دوباره پرداخت نکنید.\nشناسه: " + bill.checkout)
            bill.checkout = bill.payer = None
            bill.payload = secrets.token_hex(24)
        if not enabled(session, 'online_pay'):
            return self.say(session, chat, 'پرداخت آنلاین غیرفعال است.')
        choices = available(session, self.config)
        if not fee.active or not choices or (gateway and gateway not in choices):
            return self.say(session, chat, "پرداخت فعلاً بسته است. با مدیریت تماس بگیرید.")
        if not gateway and len(choices) > 1:
            return self.education_say(session, chat, f"{fee.title} | {fee.amount:,} تومان\nدرگاه را انتخاب کنید.",
                                      [[(label(name), f"ops:via:{identifier}:{name}")] for name in choices])
        gateway = gateway or choices[0]
        token = provider(session, self.config, gateway)
        if gateway != "bale":
            return start_payment(self, session, chat, user, bill, fee, gateway, token)
        try:
            self.api.call("sendInvoice", {
                "chat_id": chat, "title": fee.title, "description": f"{fee.title} | {fee.amount:,} تومان",
                "payload": bill.payload, "provider_token": token,
                "prices": [{"label": fee.title, "amount": fee.amount * 10}],
            })
        except BaleError:
            self.say(session, chat, "ارسال صورت‌حساب ممکن نشد؛ کمی بعد دوباره تلاش کنید.")

    def checkout(self, session, query):
        if not isinstance(query, dict):
            return
        tx = query.get("id")
        if not isinstance(tx, str) or not 0 < len(tx) <= 255 or tx.startswith("ext:"):
            return
        sender = query.get("from")
        user = sender.get("id") if isinstance(sender, dict) else None
        payload = query.get("invoice_payload")
        bill = session.scalar(select(Bill).where(Bill.payload == payload).with_for_update()) if isinstance(payload, str) else None
        ok = False
        meeting_locked = False
        if bill and bill.student_id and not bill.paid_at and bill.checkout in (None, tx):
            student = session.get(Student, bill.student_id)
            fee = session.get(Fee, bill.fee_id)
            ok = (type(user) is int and student.active and student.bale_user_id == user
                  and (enabled(session, 'online_pay') or bill.checkout == tx)
                  and student.chat_id is not None and (fee.active or bill.checkout == tx) and matches(query, fee)
                  and bool(provider(session, self.config))
                  and not session.scalar(select(Bill.id).where(Bill.checkout == tx, Bill.id != bill.id)))
            meeting_locked = bool(ok and bill.checkout != tx and not is_admin(session, user, self.config.admin_id)
                                  and unanswered_invitation(session, user, student.chat_id))
            ok = ok and not meeting_locked
        answer = {"pre_checkout_query_id": tx, "ok": ok}
        if ok:
            bill.checkout, bill.payer = tx, user
            session.flush()
        else:
            answer["error_message"] = ("ابتدا به دعوت جلسه در بات پاسخ دهید." if meeting_locked
                                       else "پرداخت مجاز نیست یا قبلاً اقدام شده است. پرداخت‌های من را بررسی کنید.")
        self.api.call("answerPreCheckoutQuery", answer)

    def settle(self, session, user, chat, payment):
        if not isinstance(payment, dict):
            return
        tx = payment.get("telegram_payment_charge_id")
        if not isinstance(tx, str) or not tx or tx.startswith("ext:"):
            return
        bill = session.scalar(select(Bill).where(Bill.checkout == tx).with_for_update())
        if not bill or bill.paid_at or bill.payer != user or bill.payload != payment.get("invoice_payload"):
            return
        fee = session.get(Fee, bill.fee_id)
        tracking = payment.get("provider_payment_charge_id")
        if not matches(payment, fee) or not isinstance(tracking, str) or not 0 < len(tracking) <= 255:
            return
        result = self.api.call("inquireTransaction", {"transaction_id": tx})
        if not isinstance(result, dict) or result.get("status") == "pending":
            raise BaleError(503)
        if not (result.get("status") == "paid" and result.get("id") == tx
                and result.get("userID") == user and type(result.get("amount")) is int
                and result["amount"] == fee.amount * 10 and result.get("provider_payment_charge_id") == tracking):
            self.audit(session, user, "payment_mismatch", bill_id=bill.id)
            return
        bill.tracking, bill.paid_at = tracking, utcnow()
        self.audit(session, user, "payment_verified", bill_id=bill.id, amount=fee.amount)
        locked = not is_admin(session, user, self.config.admin_id) and unanswered_invitation(session, user, chat)
        self.say(session, chat, f"✅ پرداخت موفقیت‌آمیز بود.\n{fee.title} | {fee.amount:,} تومان\nشماره پیگیری: {tracking}",
                 {"remove_keyboard": True} if locked else None)
