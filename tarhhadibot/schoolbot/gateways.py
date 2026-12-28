"""External checkout using the PayPing v3 contract, in tomans."""
import json
import os
import re
import secrets
from threading import Thread
from urllib.parse import parse_qs, urlsplit

import httpx
from sqlalchemy import select

from .models import Bill, Fee, Setting, Student, utcnow


def https(url):
    if not isinstance(url, str):
        return False
    parts = urlsplit(url)
    return parts.scheme == "https" and parts.hostname and not parts.username


def endpoints():
    if not https(os.getenv("PAYMENT_RETURN_URL")):
        return {}
    result = {"payping": "https://api.payping.ir/v3/pay"}
    for key, value in os.environ.items():
        if re.fullmatch("PAYMENT_API_[A-Z][A-Z0-9_-]{1,29}", key):
            name = key[len("PAYMENT_API_"):].lower()
            if name not in ("payping", "bale", "custom") and https(value):
                result[name] = value.rstrip("/")
    return result


def request(url, token, body):
    response = httpx.post(url, headers={"Authorization": "Bearer " + token},
                          json=body, timeout=10, follow_redirects=False)
    if response.status_code != 200:
        raise ValueError("Gateway did not confirm")
    data = response.json()
    if not isinstance(data, dict):
        raise ValueError("Invalid response")
    return data


def show_link(bot, session, chat, fee, url):
    bot.say(session, chat, f"{fee.title} | {fee.amount:,} تومان\nاگر مبلغ کسر شده، دوباره پرداخت نکنید.",
            {"inline_keyboard": [[{"text": "ورود به درگاه پرداخت", "url": url}]]})


def start_payment(bot, session, chat, user, bill, fee, gateway, token):
    from .payments import cipher
    ref = secrets.token_hex(16)
    api = endpoints()[gateway]
    try:
        data = request(api, token, {
            "amount": fee.amount, "description": fee.title, "clientRefId": ref,
            "payerIdentity": ref, "returnUrl": os.environ["PAYMENT_RETURN_URL"],
        })
        code = data.get("paymentCode")
        if (not isinstance(code, str) or not 0 < len(code) <= 200 or not https(data.get("url"))
                or data.get("amount", fee.amount) != fee.amount):
            raise ValueError("Invalid payment")
    except (ValueError, httpx.HTTPError):
        return bot.say(session, chat, "لینک پرداخت ساخته نشد. دوباره تلاش کنید یا با مدیریت تماس بگیرید.")
    bill.payload = ref
    bill.checkout, bill.payer = f"ext:{gateway}:{code}", user
    # Retain the original credentials for in-flight payments across token rotation.
    details = json.dumps(dict(api=api, token=token, url=data["url"])).encode()
    session.add(Setting(key="wallet:pending:" + ref, value=cipher(bot.config).encrypt(details).decode()))
    show_link(bot, session, chat, fee, data["url"])


def pending(session, config, bill):
    from .payments import cipher
    row = session.get(Setting, "wallet:pending:" + bill.payload)
    if not row:
        raise ValueError("Missing checkout")
    return row, json.loads(cipher(config).decrypt(row.value.encode()))


def resume_payment(bot, session, chat, user, bill, fee):
    if not fee.active or bill.payer != user:
        return bot.say(session, chat, "برای بررسی وضعیت پرداخت با مدیریت تماس بگیرید.")
    _, details = pending(session, bot.config, bill)
    show_link(bot, session, chat, fee, details["url"])


def verify(bot, session, data):
    ref = data.get("clientRefId")
    tracking = str(data.get("paymentRefId", ""))
    if not isinstance(ref, str) or not re.fullmatch("[a-f0-9]{32}", ref) or not re.fullmatch("[0-9]{1,40}", tracking):
        return False
    bill = session.scalar(select(Bill).where(Bill.payload == ref).with_for_update())
    if not bill or not (bill.checkout or "").startswith("ext:"):
        return False
    _, gateway, code = bill.checkout.split(":", 2)
    fee = session.get(Fee, bill.fee_id)
    if data.get("paymentCode") != code or data.get("amount") != fee.amount:
        return False
    if bill.paid_at:
        return bill.tracking == tracking
    row, details = pending(session, bot.config, bill)
    result = request(details["api"] + "/verify", details["token"], {
        "paymentCode": code, "paymentRefId": data["paymentRefId"], "amount": fee.amount,
    })
    if (str(result.get("paymentRefId")) != tracking or result.get("amount") != fee.amount
            or result.get("paymentCode", code) != code or result.get("clientRefId", ref) != ref):
        return False
    bill.tracking, bill.paid_at = tracking, utcnow()
    session.delete(row)
    bot.audit(session, bill.payer, "payment_verified", bill_id=bill.id, amount=fee.amount, gateway=gateway)
    student = session.get(Student, bill.student_id) if bill.student_id else None
    if student and student.active and student.chat_id and student.bale_user_id == bill.payer:
        bot.say(session, student.chat_id, f"✅ پرداخت موفق\n{fee.title} | {fee.amount:,} تومان\nشماره پیگیری: {tracking}")
    return True


def callback_app(runner, path):
    def app(env, respond):
        if env["REQUEST_METHOD"] != "POST" or env["PATH_INFO"] != path:
            respond("404 Not Found", [])
            return [b""]
        ok = False
        try:
            length = int(env.get("CONTENT_LENGTH") or 0)
            if 0 < length <= 16384:
                form = parse_qs(env["wsgi.input"].read(length).decode(), max_num_fields=20)
                if form.get("status") == ["1"]:
                    data = json.loads(form["data"][0])
                    if isinstance(data, dict):
                        with runner.sessions.begin() as session:
                            ok = verify(runner.bot, session, data)
        except (ValueError, KeyError, httpx.HTTPError):
            pass
        respond("200 OK" if ok else "400 Bad Request",
                [("Content-Type", "text/plain; charset=utf-8"), ("Cache-Control", "no-store")])
        return [("پرداخت تأیید شد. به بازو برگردید." if ok else
                 "پرداخت تأیید نشد. اگر مبلغ کسر شده، دوباره پرداخت نکنید و با مدیریت تماس بگیرید.").encode()]
    return app


def serve(runner):
    if endpoints():
        from waitress import create_server
        path = urlsplit(os.environ["PAYMENT_RETURN_URL"]).path or "/"
        server = create_server(callback_app(runner, path), host=os.getenv("PAYMENT_BIND", "127.0.0.1"),
                               port=8090, max_request_body_size=16384)
        Thread(target=server.run, daemon=True).start()
        return server
