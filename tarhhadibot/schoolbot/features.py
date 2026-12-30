from .models import Setting


COINS_ADMIN_BUTTON = "🪙 امتیازات"
COINS_STUDENT_BUTTON = "🥇 سکه هادی"
REMINDER_BUTTON = "🔔 یادآوری هوشمند"
CONSULTATION_BUTTON = "👥💬 مشاوره"
DISCOUNTS_ADMIN_BUTTON = "🎁 مدیریت تخفیف‌ها"
MY_CLASSES_BUTTON = "🏫 کلاس من"
ATTENDANCE_BUTTON = "📋 حضور و غیاب"
CONTACT_BUTTON = "☎️ ارتباط با ما"
STUDENT_MEETING_BUTTON = "📅 جلسات دانش‌آموز"
MY_MEETINGS_BUTTON = "📅 جلسات من"
SURVEY_BUTTON = "🗳 نظرسنجی‌ها"
SURVEY_ADMIN_BUTTON = "🗳 مدیریت نظرسنجی"
HOMEWORK_BUTTON = "📚 تکالیف من"
PLAN_BUTTON = "📊 گانت‌چارت کلاس"


FEATURES = {
    'photos': '📸 موضوعات عکس (اصلی)',
    'photos_staff': 'عکس | مربیان مجاز',
    'photos_family': 'عکس | نمایش به دانش‌آموز و خانواده',
    'photos_upload': 'عکس | ارسال خانواده به مدیریت',
    'photos_group': 'عکس مشترک برای چند نفر',
    "finance": "💰 مدیریت مالی",
    "online_pay": "💳 پرداخت آنلاین هزینه‌ها",
    "students": "مدیریت و بارگذاری دانش‌آموز",
    "my_classes": "کلاس‌های من",
    "student_homework": "تکالیف من",
    "consultations": "مشاوره",
    "attendance": "حضور و غیاب",
    "manual_attendance": "ثبت حضور و غیاب بدون اکسل",
    "absence": "اطلاع‌رسانی عدم حضور",
    "discounts": "کدهای تخفیف",
    "excel": "دریافت و بارگذاری اکسل",
    "broadcast": "ارسال پیام همگانی و کلاسی",
    "contacts": "راه‌های ارتباطی",
    "meetings": "جلسات و یادآوری",
    "my_meetings": "جلسات من",
    "surveys": "نظرسنجی‌ها",
    "coins": "امتیازات و سکه‌های هادی",
    "reminders": "یادآوری هوشمند",
    "behavior": "ثبت رفتار دانش‌آموز",
    "early": "ثبت زود رفتن",
    "attendance_history": "حضور و غیاب و غایبان هفته قبل",
    "attendance_staff": "دسترسی مسئولان حضور و غیاب",
    "plan": "گانت‌چارت کلاس",
}

TEXT_FEATURES = {
    "💳 مدیریت مالی": "finance",
    "💳 پرداخت هزینه‌ها": "online_pay",
    "💳 پرداخت‌های من": "online_pay",
    "📅 جلسات": "meetings",
    MY_MEETINGS_BUTTON: "my_meetings",
    "📋 حضور و غیاب من": "attendance",
    "📝 ثبت عدم حضور": "absence",
    "📋 گزارش درخواست‌های عدم حضور": "absence",
    "🎁 تخفیف‌های من": "discounts",
    "☎️ راه‌های ارتباطی": "contacts",
    "⚙️ تنظیم راه‌های ارتباطی": "contacts",
    "📢 پیام همگانی": "broadcast",
    "👤 مدیریت دانش‌آموز": "students",
    "🎁 نام بخش تخفیف/رکوردها": "discounts",
    DISCOUNTS_ADMIN_BUTTON: "discounts",
    MY_CLASSES_BUTTON: "my_classes",
    HOMEWORK_BUTTON: "student_homework",
    COINS_ADMIN_BUTTON: "coins",
    COINS_STUDENT_BUTTON: "coins",
    REMINDER_BUTTON: "reminders",
    CONSULTATION_BUTTON: "consultations",
    ATTENDANCE_BUTTON: "attendance",
    CONTACT_BUTTON: "contacts",
    STUDENT_MEETING_BUTTON: "my_meetings",
    SURVEY_BUTTON: "surveys",
    SURVEY_ADMIN_BUTTON: "surveys",
    PLAN_BUTTON: "plan",
}


def enabled(session, feature):
    setting = session.get(Setting, "feature:" + feature)
    if setting is None and feature.startswith('photos'):
        return False
    return setting is None or setting.value != "0"


def callback_features(data):
    parts = data.split(":")
    action = parts[0]
    if action == "coins":
        return ["coins", "excel"] if len(parts) > 1 and parts[1] in (
            "report", "batchtemplate", "batchupload", "batchconfirm",
        ) else ["coins"]
    if action in ("upload", "export", "template") and len(parts) == 3:
        return ["excel", parts[1]]
    return {
        "attend": ["attendance", "manual_attendance"],
        "mark": ["attendance", "manual_attendance"],
        "broadcast": ["broadcast"],
        "remove": ["students"],
        "remove_excel": ["students", "excel"],
        "toggle": ["students"],
        "unlink": ["students"],
        "purge": ["students"],
        "archived_students": ["students"],
        "student_profile": ["students"],
        "student_manage": ["students"],
        "student_edit_manual": ["students"],
        "student_edit_field": ["students"],
        "student_edit_excel": ["students", "excel"],
        "record": ["discounts"],
        "discount_classes": ["discounts"],
        "discount_class": ["discounts"],
        "discount_roster": ["discounts"],
        "discount_student": ["discounts"],
        "discount_report": ["discounts", "excel"],
        "absence": ["absence"],
        "absence_list": ["absence"],
    }.get(action, [])


def state_features(data):
    mode = data.get("mode", "")
    if mode in ("upload_student_removal", "confirm_student_removal"):
        return ["students", "excel"]
    if mode == "student_edit_upload" or (mode == "confirm_student_edit" and data.get("source") == "excel"):
        return ["students", "excel"]
    if mode in ("student_edit_input", "confirm_student_edit"):
        return ["students"]
    if mode in ("coins_batch_upload", "coins_batch_confirm"):
        return ["coins", "excel"]
    if mode.startswith("coins_"):
        return ["coins"]
    if mode == "upload":
        return ["excel", data["kind"]]
    if mode == "confirm_import":
        return [data["pending"]["kind"], data.get("source", "excel")]
    if mode == "attendance":
        return ["attendance", "manual_attendance"]
    if mode in ("broadcast", "confirm_broadcast"):
        return ["broadcast"]
    if mode in ("student_lookup", "remove", "confirm_remove", "confirm_student"):
        return ["students"]
    if mode == "contacts":
        return ["contacts"]
    if mode in ("records_title", "record_student", "record_code", "record_description"):
        return ["discounts"]
    if mode in ("absence_class", "absence_date", "absence_reason", "confirm_absence"):
        return ["absence"]
    return []
