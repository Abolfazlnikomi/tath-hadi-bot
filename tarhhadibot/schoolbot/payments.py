import base64
import hashlib
import secrets

from cryptography.fernet import Fernet, InvalidToken
from sqlalchemy import select

from .api import BaleError
from .education_access import bound_student
from .models import Bill, Fee, Setting, Student, utcnow
from .preferences import save_setting


TOKEN = "wallet:provider"


def valid_bill_notice(session, key, chat):
    _, fee_id, student_id, user_id = key.split(":")
    return session.scalar(select(Bill.id).join(Student).join(Fee, Bill.fee_id == Fee.id).where(
        Bill.student_id == int(student_id), Bill.fee_id == int(fee_id), Bill.paid_at.is_(None),
        Student.active.is_(True), Student.bale_user_id == int(user_id), Student.chat_id == chat,
        Fee.active.is_(True))) is not None


def cipher(config):
    key = hashlib.sha256(b"schoolbot-wallet-v1:" + config.token.encode()).digest()
    return Fernet(base64.urlsafe_b64encode(key))


def provider(session, config):
    row = session.get(Setting, TOKEN)
    if row:
        try:
            return cipher(config).decrypt(row.value.encode()).decode()
        except InvalidToken:
            return None


def matches(payment, fee):
    return (payment.get("currency") == "IRR" and type(payment.get("total_amount")) is int
            and payment["total_amount"] == fee.amount * 10)


class PaymentsMixin:
    def wallet_setup(self, session, chat, user, state, text, message):
        self.set_state(state)
        if user != self.config.admin_id:
            return
        try:
            self.api.call("deleteMessage", {"chat_id": chat, "message_id": message["message_id"]})
        except BaleError:
            self.say(session, chat, "حذف پیام ممکن نشد؛ لطفاً پیام حاوی توکن را خودتان پاک کنید.")
        if not text or len(text) > 1024 or any(c.isspace() for c in text):
            return self.say(session, chat, "توکن نامعتبر است. دوباره از مدیریت مالی اقدام کنید.")
        try:
            self.api.call("getWalletBalance", {"provider_token": text})
        except BaleError:
            return self.say(session, chat, "بله توکن را تأیید نکرد. تنظیم قبلی تغییر نکرد.")
        if provider(session, self.config) != text:
            for bill in session.scalars(select(Bill).where(Bill.checkout.is_(None), Bill.paid_at.is_(None))):
                bill.payload = secrets.token_hex(24)
        save_setting(session, TOKEN, cipher(self.config).encrypt(text.encode()).decode())
        self.audit(session, user, "wallet_configured")
        self.say(session, chat, "کیف پول بله تأیید و ذخیره شد.")

    def my_bills(self, session, chat, user, page=0):
        student = bound_student(session, user, chat)
        if not student:
            return self.say(session, chat, "ابتدا وارد حساب دانش‌آموزی شوید.")
        items = session.execute(select(Bill, Fee).join(Fee).where(
            Bill.student_id == student.id, Fee.active | Bill.paid_at.is_not(None) | Bill.checkout.is_not(None)
        ).order_by(Bill.paid_at.is_not(None), Bill.id.desc()).offset(page * 8).limit(9)).all()
        rows = []
        for bill, fee in items[:8]:
            label = "✅ رسید" if bill.paid_at else "بررسی" if bill.checkout else "پرداخت"
            rows.append([(f"{label} | {fee.title} | {fee.amount:,} تومان", f"ops:pay:{bill.id}")])
        if page:
            rows.append([("قبلی", f"ops:mine:{page-1}")])
        if len(items) > 8:
            rows.append([("بعدی", f"ops:mine:{page+1}")])
        self.education_say(session, chat, "پرداخت‌های من" if items else "صورت‌حسابی ندارید.", rows or None)

    def pay(self, session, chat, user, identifier):
        student = bound_student(session, user, chat)
        bill = session.get(Bill, identifier)
        if not student or not bill or bill.student_id != student.id:
            return self.say(session, chat, "صورت‌حساب در دسترس نیست.")
        fee = session.get(Fee, bill.fee_id)
        if bill.paid_at:
            return self.say(session, chat, f"✅ {fee.title} | {fee.amount:,} تومان\nپیگیری: {bill.tracking}")
        if bill.checkout:
            result = self.api.call("inquireTransaction", {"transaction_id": bill.checkout})
            if (not isinstance(result, dict) or result.get("id") != bill.checkout
                    or result.get("status") not in ("failed", "rejected")):
                return self.say(session, chat, "در انتظار تأیید نهایی بله؛ دوباره پرداخت نکنید.\nشناسه: " + bill.checkout)
            bill.checkout = bill.payer = None
            bill.payload = secrets.token_hex(24)
        token = provider(session, self.config)
        if not fee.active or not token:
            return self.say(session, chat, "پرداخت فعلاً بسته است. با مدیریت تماس بگیرید.")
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
        if not isinstance(tx, str) or not 0 < len(tx) <= 255:
            return
        sender = query.get("from")
        user = sender.get("id") if isinstance(sender, dict) else None
        payload = query.get("invoice_payload")
        bill = session.scalar(select(Bill).where(Bill.payload == payload).with_for_update()) if isinstance(payload, str) else None
        ok = False
        if bill and bill.student_id and not bill.paid_at and bill.checkout in (None, tx):
            student = session.get(Student, bill.student_id)
            fee = session.get(Fee, bill.fee_id)
            ok = (type(user) is int and student.active and student.bale_user_id == user
                  and student.chat_id is not None and fee.active and matches(query, fee)
                  and bool(provider(session, self.config))
                  and not session.scalar(select(Bill.id).where(Bill.checkout == tx, Bill.id != bill.id)))
        answer = {"pre_checkout_query_id": tx, "ok": ok}
        if ok:
            bill.checkout, bill.payer = tx, user
            session.flush()
        else:
            answer["error_message"] = "پرداخت مجاز نیست یا قبلاً اقدام شده است. پرداخت‌های من را بررسی کنید."
        self.api.call("answerPreCheckoutQuery", answer)

    def settle(self, session, user, chat, payment):
        if not isinstance(payment, dict):
            return
        tx = payment.get("telegram_payment_charge_id")
        if not isinstance(tx, str) or not tx:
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
        self.say(session, chat, f"✅ پرداخت موفقیت‌آمیز بود.\n{fee.title} | {fee.amount:,} تومان\nشماره پیگیری: {tracking}")
