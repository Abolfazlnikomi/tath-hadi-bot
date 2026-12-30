from datetime import datetime, time, timezone
from hashlib import sha256
from io import BytesIO
import json
from re import compile as compile_pattern, fullmatch
from zipfile import ZipFile

import jdatetime
from openpyxl import Workbook, load_workbook
from openpyxl.styles import Alignment, Font, PatternFill
from openpyxl.utils import get_column_letter
from openpyxl.worksheet.datavalidation import DataValidation
from zoneinfo import ZoneInfo

from .models import MAX_COINS_PER_AWARD


HEADERS = {
    "fees": ["عنوان هزینه", "مبلغ هر نفر (تومان)", "مخاطب", "نام کلاس یا کد ملی"],
    "all_rolls": ["کلاس", "تاریخ شمسی", "وضعیت", "نام و نام خانوادگی", "کد ملی"],
    "payments": ["هزینه", "نام و نام خانوادگی", "کد ملی", "کلاس‌ها", "مبلغ (تومان)", "وضعیت", "زمان پرداخت", "پیگیری"],
    "students": ["نام و نام خانوادگی", "کد ملی", "شماره تماس", "شماره تماس پدر", "شماره تماس مادر", "پایه", "مدرسه"],
    "student_removal": ["کد ملی", "نام و نام خانوادگی", "وضعیت", "حذف دائمی؟"],
    "mentors": ["نام و نام خانوادگی", "کد ملی", "شماره تماس"],
    "attendance": ["کد ملی", "نام و نام خانوادگی", "وضعیت (حاضر / غایب)", "مدت تأخیر (ساعت:دقیقه:ثانیه)"],
    "late_attendance": ["کد ملی", "نام و نام خانوادگی", "تاریخ شمسی", "ساعت ثبت غیبت", "ساعت ثبت حضور", "مدت تأخیر (ساعت:دقیقه:ثانیه)"],
    "discounts": ["کد ملی", "نام و نام خانوادگی", "کد تخفیف", "توضیحات/عنوان دوره"],
    "discount_report": ["کد ملی", "نام و نام خانوادگی", "محدوده", "کد تخفیف", "توضیحات/عنوان دوره",
                        "وضعیت ارسال", "اولین ارسال (شمسی، تهران)"],
    "coin_awards": ["کد ملی", "نام و نام خانوادگی"],
    "meeting_invites": ["کد ملی"],
    "meeting_slots": ["نام و نام خانوادگی", "کد ملی", "تاریخ شمسی", "ساعت تهران"],
    "observations": ["کلاس", "کد ملی", "نام و نام خانوادگی", "تاریخ شمسی", "توضیح"],
    "weekly_absences": ["کلاس", "کد ملی", "نام و نام خانوادگی", "تاریخ شمسی", "علت ثبت‌شده"],
}
STUDENT_PHONE_FIELDS = ("phone", "father_phone", "mother_phone")
STUDENT_EDIT_FIELDS = ("full_name", "national_id", *STUDENT_PHONE_FIELDS, "grade", "school")
STUDENT_EDIT_LABELS = dict(zip(STUDENT_EDIT_FIELDS, HEADERS["students"]))
HEADERS["student_edit"] = HEADERS["students"]
DIGITS = str.maketrans("۰۱۲۳۴۵۶۷۸۹٠١٢٣٤٥٦٧٨٩", "01234567890123456789")
INVALID_XLSX_TEXT = compile_pattern(r"[^\x09\x0a\x0d\x20-\ud7ff\ue000-\ufffd\U00010000-\U0010ffff]")


class ExcelError(ValueError):
    pass


def normalize(value):
    return str(value if value is not None else "").strip().translate(DIGITS)


def discount_text(value):
    return str(value if value is not None else "").strip()


def validate_discount_code(code):
    if not 1 <= len(code) <= 200:
        raise ExcelError("عنوان/کد رکورد باید بین ۱ تا ۲۰۰ کاراکتر باشد.")
    if INVALID_XLSX_TEXT.search(code) or any(character in code for character in "\r\n\t"):
        raise ExcelError("عنوان/کد باید یک خط و بدون کاراکتر کنترلی باشد.")


def validate_discount_description(description):
    if len(description) > 2000 or INVALID_XLSX_TEXT.search(description):
        raise ExcelError("توضیحات باید حداکثر ۲۰۰۰ کاراکتر و بدون کاراکتر کنترلی نامعتبر باشد.")


def national_id(value):
    result = normalize(value)
    if len(result) != 10 or not result.isascii() or not result.isdigit():
        raise ExcelError("کد ملی باید دقیقاً ۱۰ رقم باشد؛ ستون را به صورت Text ذخیره کنید.")
    return result


def phone_number(value, optional=False):
    if optional and not value:
        return None
    if not value.isascii() or not value.isdigit() or not 10 <= len(value) <= 15:
        raise ExcelError("شماره تماس باید ۱۰ تا ۱۵ رقم باشد؛ صفر ابتدایی را حفظ کنید.")
    return value


def student_edit_value(field, value):
    value = discount_text(value)
    if field == "national_id":
        return national_id(value)
    if field == "full_name" and value in ("", "-"):
        raise ExcelError("نام و نام خانوادگی الزامی است.")
    if value == "-":
        return "" if field == "phone" else None
    if field in STUDENT_PHONE_FIELDS:
        return phone_number(normalize(value))
    limit = 40 if field == "grade" else 200
    if not value or len(value) > limit or INVALID_XLSX_TEXT.search(value) or any(char in value for char in "\r\n\t"):
        raise ExcelError(f"«{STUDENT_EDIT_LABELS[field]}» باید یک خط و حداکثر {limit} نویسه باشد.")
    return value


def mentor_registration_row(name, code, phone):
    name = normalize(name)
    if not 1 <= len(name) <= 100 or INVALID_XLSX_TEXT.search(name) or any(char in name for char in "\r\n\t"):
        raise ExcelError("نام خانوادگی الزامی و حداکثر ۱۰۰ نویسه در یک خط است.")
    return {"name": name, "national_id": national_id(code), "phone": phone_number(normalize(phone))}


def student_phone_columns(headers):
    required = HEADERS["students"][:2]
    optional = dict(zip(HEADERS["students"][2:], (*STUDENT_PHONE_FIELDS, "grade", "school")))
    if (headers[:2] != required or len(set(headers)) != len(headers)
            or any(header not in optional for header in headers[2:])):
        raise ExcelError("عنوان ستون‌ها را بررسی کنید؛ «نام و نام خانوادگی» و «کد ملی» الزامی‌اند و ستون‌های شماره تماس اختیاری‌اند.")
    return [(optional[header], header, index) for index, header in enumerate(headers[2:], 2)]


def today():
    current = datetime.now(ZoneInfo("Asia/Tehran")).date()
    return current, jdatetime.date.fromgregorian(date=current).strftime("%Y/%m/%d")


def coin_headers(categories):
    return [*HEADERS["coin_awards"], *(f"{title} (+{amount} سکه)" for _, title, amount in categories), "توضیح"]


def coin_category_signature(categories):
    return sha256(json.dumps(categories).encode()).hexdigest()


def workbook(kind, rows=(), classroom_id=None, session_date=None, *, coin_categories=(), edit_token=None, class_names=()):
    book = Workbook()
    sheet = book.active
    sheet.title = "داده‌ها"
    sheet.sheet_view.rightToLeft = True
    headers = coin_headers(coin_categories) if kind == "coin_awards" else HEADERS[kind]
    sheet.append(headers)
    for cell in sheet[1]:
        cell.data_type = "s"
        cell.font = Font(bold=True, color="FFFFFF")
        cell.fill = PatternFill("solid", fgColor="245B78")
    for index, row in enumerate(rows, 2):
        values = [str(value) if value is not None else "" for value in row]
        if kind == "student_edit" and any(INVALID_XLSX_TEXT.search(value) for value in values):
            raise ExcelError("پرونده نویسهٔ ناسازگار با اکسل دارد؛ ابتدا آن را دستی اصلاح کنید.")
        if kind in ("discounts", "discount_report") and any(INVALID_XLSX_TEXT.search(value) for value in values):
            raise ExcelError(f"ردیف {index} (کد ملی {values[0]}): دادهٔ قبلی کاراکتر ناسازگار با اکسل دارد.")
        if kind == "coin_awards":
            values = [INVALID_XLSX_TEXT.sub("", value) for value in values]
        if kind == "student_removal":
            values[1] = INVALID_XLSX_TEXT.sub("", values[1])
        sheet.append(values)
    for row in sheet.iter_rows(min_row=2):
        for cell in row:
            cell.data_type = "s"
            cell.number_format = "@"
    for index in range(1, len(headers) + 1):
        sheet.column_dimensions[get_column_letter(index)].width = 30
    if kind == "mentors":
        for column in ("B", "C"):
            sheet.column_dimensions[column].number_format = "@"
            sheet[f"{column}2"].number_format = "@"
    sheet.freeze_panes = "A2"
    sheet.auto_filter.ref = sheet.dimensions
    if kind == "fees":
        sheet.column_dimensions["D"].number_format = "@"
        sheet["D2"].number_format = "@"
        validation = DataValidation(type="list", formula1='"همه,کلاس,شخص"', showErrorMessage=True)
        sheet.add_data_validation(validation)
        validation.add("C2:C1048576")
        guide = book.create_sheet("راهنما")
        guide.sheet_view.rightToLeft = True
        guide.column_dimensions["A"].width = 70
        guide.append(["مبلغ هر نفر را به تومان و بدون جداکننده بنویسید."])
        guide.append(["برای چند کلاس، هزینه را در ردیف‌های جداگانه وارد کنید."])
        guide.append(["عنوان یکسان برای یک دانش‌آموز در همین فایل پذیرفته نمی‌شود."])
        guide.append(["همه: ستون آخر خالی بماند."])
        guide.append(["کلاس: نام کلاس را از فهرست زیر کپی کنید."])
        guide.append(["شخص: کد ملی ۱۰ رقمی را با صفرهای اول وارد کنید."])
        guide.append(["نام کلاس‌ها"])
        for name in class_names:
            guide.append([name])
            guide.cell(guide.max_row, 1).data_type = "s"
    elif kind == "attendance":
        validation = DataValidation(type="list", formula1='"حاضر,غایب"')
        sheet.add_data_validation(validation)
        validation.add(f"C2:C{max(2, sheet.max_row)}")
    elif kind == "student_removal":
        for column, options in (("C", "حفظ,حذف"), ("D", "بله,خیر")):
            validation = DataValidation(type="list", formula1=f'"{options}"', allow_blank=True, showErrorMessage=True)
            sheet.add_data_validation(validation)
            validation.add(f"{column}2:{column}{max(2, sheet.max_row)}")
    metadata = book.create_sheet("_meta")
    metadata.append(["kind", kind])
    metadata.append(["classroom_id", str(classroom_id or "")])
    metadata.append(["session_date", session_date or ""])
    if kind == "coin_awards":
        metadata.append(["coin_categories", coin_category_signature(coin_categories)])
    elif kind == "student_edit":
        metadata.append(["edit_token", edit_token])
    metadata.sheet_state = "hidden"
    output = BytesIO()
    book.save(output)
    return output.getvalue()


def parse(content, kind, classroom_id, max_rows=10000, *, coin_categories=(), edit_token=None):
    try:
        with ZipFile(BytesIO(content)) as archive:
            if sum(item.file_size for item in archive.infolist()) > 40 * 1024 * 1024:
                raise ExcelError("حجم بازشده فایل اکسل بیش از حد مجاز است.")
        book = load_workbook(BytesIO(content), read_only=True, data_only=False)
    except ExcelError:
        raise
    except Exception as error:
        raise ExcelError("فایل اکسل معتبر با پسوند xlsx ارسال کنید.") from error
    try:
        if "_meta" not in book.sheetnames:
            raise ExcelError("از فایل نمونه دریافتی همین ربات استفاده کنید؛ شیت اطلاعات حذف شده است.")
        metadata = dict(book["_meta"].iter_rows(values_only=True))
        if ("classroom_id" not in metadata or metadata.get("kind") != kind
                or str(metadata["classroom_id"] or "") != str(classroom_id or "")):
            raise ExcelError("این فایل مربوط به کلاس یا عملیات انتخاب‌شده نیست.")
        session_date = metadata.get("session_date")
        if kind == "student_edit" and (not edit_token or metadata.get("edit_token") != edit_token):
            raise ExcelError("فایل مربوط به این درخواست نیست؛ آخرین فایل دریافتی را بفرستید.")
        if kind == "attendance":
            try:
                parsed = datetime.strptime(session_date, "%Y-%m-%d").date()
            except (ValueError, TypeError) as error:
                raise ExcelError("تاریخ فایل حضور و غیاب معتبر نیست.") from error
            if parsed > today()[0]:
                raise ExcelError("ثبت حضور و غیاب برای آینده مجاز نیست.")
        sheet = book["داده‌ها"]
        expected = HEADERS[kind]
        if kind == "student_edit" and ((sheet.max_column or 0) > len(expected) or (sheet.max_row or 0) > 2):
            raise ExcelError("فقط یک ردیف دانش‌آموز و ستون‌های قالب مجاز است.")
        if kind == "student_removal" and (sheet.max_column or 0) > len(expected):
            raise ExcelError("ستون اضافه در قالب حذف دانش‌آموز مجاز نیست.")
        if kind == "coin_awards":
            if not coin_categories or metadata.get("coin_categories") != coin_category_signature(coin_categories):
                raise ExcelError("بخش‌های امتیاز تغییر کرده‌اند یا قالب قدیمی است؛ نمونهٔ تازهٔ همین کلاس را بگیرید.")
            expected = coin_headers(coin_categories)
            if (sheet.max_column or 0) > len(expected):
                raise ExcelError("ستون اضافه در قالب امتیاز مجاز نیست.")
        if kind == "discounts" and ((sheet.max_column or 0) > 32 or (sheet.max_row or 0) > 1_048_576):
            raise ExcelError("ابعاد شیت تخفیف معتبر نیست؛ از فایل خروجی ربات استفاده کنید.")
        iterator = sheet.iter_rows()
        headers = [cell.value for cell in next(iterator, ())]
        if kind == "discounts":
            while headers and headers[-1] is None:
                headers.pop()
        if kind == "students":
            headers = [normalize(value) for value in headers]
            while headers and not headers[-1]:
                headers.pop()
            phone_columns = student_phone_columns(headers)
        elif kind == "mentors":
            headers = [normalize(value) for value in headers]
            while headers and not headers[-1]:
                headers.pop()
            if headers != expected:
                raise ExcelError("عنوان ستون‌ها را تغییر ندهید.")
        elif headers != expected and not (kind == "attendance" and headers == HEADERS[kind][:3]):
            raise ExcelError("عنوان ستون‌ها را تغییر ندهید.")
        records, seen = [], set()
        for index, cells in enumerate(iterator, 2):
            if kind == "discounts" and (index > 1_048_576 or len(cells) > 32):
                raise ExcelError("ابعاد شیت تخفیف معتبر نیست؛ از فایل خروجی ربات استفاده کنید.")
            if kind != "discounts" and index > max_rows + 1:
                raise ExcelError(f"حداکثر {max_rows} ردیف مجاز است.")
            if not any(cell.value is not None for cell in cells):
                continue
            if any(cell.data_type == "f" for cell in cells):
                raise ExcelError(f"ردیف {index}: استفاده از فرمول مجاز نیست.")
            values = [normalize(cell.value) for cell in cells]
            try:
                if kind == "fees":
                    title, amount, audience, target = values
                    if not 1 <= len(title) <= 32 or any(ord(c) < 32 for c in title):
                        raise ExcelError("عنوان هزینه باید یک خط و حداکثر ۳۲ نویسه باشد.")
                    if not fullmatch(r"[1-9][0-9]{0,9}", amount):
                        raise ExcelError("مبلغ هر نفر را به تومان، صحیح و بدون جداکننده وارد کنید.")
                    if audience == "شخص":
                        target = national_id(target)
                    elif audience == "کلاس":
                        target = str(cells[3].value or "").strip()
                        if not target:
                            raise ExcelError("نام کلاس را وارد کنید.")
                    elif audience != "همه" or target:
                        raise ExcelError("مخاطب باید همه، کلاس یا شخص باشد. برای همه ستون آخر را خالی بگذارید.")
                    key = title, audience, target
                    record = dict(title=title, amount=int(amount), audience=audience, target=target, row=index)
                elif kind == "student_edit":
                    if records or len(cells) != len(expected):
                        raise ExcelError("فقط یک ردیف دانش‌آموز و ستون‌های قالب مجاز است.")
                    key = edit_token
                    record = {field: discount_text(cell.value) for field, cell in zip(STUDENT_EDIT_FIELDS, cells)}
                elif kind == "student_removal":
                    if len(values) != len(expected):
                        raise ExcelError("تعداد ستون‌ها با قالب حذف دانش‌آموز یکسان نیست.")
                    status, permanent = values[2:]
                    if status in ("", "حفظ") and not permanent:
                        continue
                    if status != "حذف":
                        raise ExcelError("نوع حذف فقط برای ردیفی با وضعیت «حذف» مجاز است.")
                    if permanent not in ("بله", "خیر"):
                        raise ExcelError("برای «حذف دائمی؟» صریحاً «بله» یا «خیر» انتخاب کنید.")
                    key = national_id(values[0])
                    record = {"national_id": key, "name": values[1], "permanent": permanent == "بله",
                              "row_number": index}
                elif kind == "discounts":
                    if any(values[4:]):
                        raise ExcelError("داده‌ای در ستون بدون عنوان وجود دارد.")
                    raw_code = discount_text(cells[2].value)
                    description = discount_text(cells[3].value)
                    if not raw_code and not description:
                        continue
                    if len(records) >= max_rows:
                        raise ExcelError(f"حداکثر {max_rows} ردیف دارای کد در هر بار بارگذاری مجاز است.")
                    code = national_id(cells[0].value)
                    validate_discount_code(raw_code)
                    validate_discount_description(description)
                    record = {"national_id": code, "name": discount_text(cells[1].value),
                              "code": raw_code, "description": description, "row_number": index}
                    key = (code, raw_code)
                elif kind == "coin_awards":
                    if len(cells) != len(expected):
                        raise ExcelError("تعداد ستون‌ها با قالب امتیاز یکسان نیست.")
                    reason = discount_text(cells[len(expected) - 1].value)
                    awards = []
                    for (category_id, title, amount), count in zip(coin_categories, values[2:-1]):
                        if not count:
                            continue
                        if not fullmatch(r"[0-9]{1,6}", count) or int(count) > MAX_COINS_PER_AWARD // amount:
                            raise ExcelError(f"«{title}»: تعداد باید عدد صحیح مثبت باشد و مجموع از {MAX_COINS_PER_AWARD:,} سکه بیشتر نشود.")
                        if count_value := int(count):
                            awards.append({"category_id": category_id, "amount": amount * count_value})
                    if not awards and not reason:
                        continue
                    if not awards:
                        raise ExcelError("برای ثبت توضیح، دست‌کم یک بخش امتیاز را پر کنید.")
                    if len(reason) > 600 or INVALID_XLSX_TEXT.search(reason):
                        raise ExcelError("توضیح باید حداکثر ۶۰۰ کاراکتر و بدون کاراکتر کنترلی نامعتبر باشد.")
                    key = national_id(values[0])
                    record = {"national_id": key, "awards": awards, "reason": reason or None,
                              "row_number": index}
                elif kind == "students":
                    name, code = values[:2]
                    code = national_id(code)
                    if not name or len(name) > 200 or INVALID_XLSX_TEXT.search(name):
                        raise ExcelError("نام الزامی، حداکثر ۲۰۰ کاراکتر و بدون کاراکتر نامعتبر است.")
                    if any(values[len(headers):]):
                        raise ExcelError("داده‌ای در ستون بدون عنوان وجود دارد.")
                    record = {"national_id": code, "name": name}
                    for field, header, column in phone_columns:
                        value = values[column]
                        if value:
                            try:
                                if field in STUDENT_PHONE_FIELDS:
                                    record[field] = None if value == "-" else phone_number(value)
                                else:
                                    if len(value) > (40 if field == "grade" else 200) or INVALID_XLSX_TEXT.search(value):
                                        raise ExcelError("مقدار نامعتبر یا بیش از حد طولانی است.")
                                    record[field] = value
                            except ExcelError as error:
                                raise ExcelError(f"ستون «{header}»: {error}") from error
                    key = code
                elif kind == "mentors":
                    if any(values[3:]):
                        raise ExcelError("داده‌ها را فقط در سه ستون قالب وارد کنید.")
                    name, code, phone = values[:3]
                    if type(cells[1].value) is int and code.isdigit():
                        code = code.zfill(10)
                    if type(cells[2].value) is int and len(phone) == 10 and phone.startswith("9"):
                        phone = "0" + phone
                    record = mentor_registration_row(name, code, phone)
                    key = record["national_id"]
                elif kind == "meeting_slots":
                    name, code, day, hour = values
                    if not day or not hour:
                        continue
                    if isinstance(cells[3].value, time) and not (cells[3].value.second or cells[3].value.microsecond):
                        hour = cells[3].value.strftime("%H:%M")
                    if type(cells[1].value) is int and code.isdigit():
                        code = code.zfill(10)
                    key = national_id(code)
                    record = {"national_id": key, "name": name, "time": f"{day} {hour}", "row": index}
                else:
                    code = national_id(values[0])
                    if kind == "meeting_invites":
                        record = {"national_id": code}
                        key = code
                    elif kind == "attendance":
                        if values[2] not in ("حاضر", "غایب"):
                            raise ExcelError("وضعیت فقط حاضر یا غایب است؛ وضعیت خالی مجاز نیست.")
                        record = {"national_id": code, "name": values[1], "status": values[2]}
                        key = code
                if key in seen:
                    raise ExcelError("رکورد تکراری در فایل وجود دارد.")
                seen.add(key)
                records.append(record)
            except (ExcelError, ValueError) as error:
                raise ExcelError(f"ردیف {index}: {error}") from error
        if not records:
            if kind == "meeting_slots":
                raise ExcelError("برای هیچ دانش‌آموزی هر دو ستون تاریخ و ساعت تکمیل نشده است؛ نوبتی ثبت نشد.")
            if kind == "student_removal":
                raise ExcelError("هیچ دانش‌آموزی با وضعیت «حذف» انتخاب نشده است.")
            if kind == "discounts":
                raise ExcelError("در فایل هیچ کدی برای ثبت وارد نشده است.")
            raise ExcelError("فایل هیچ ردیف داده‌ای ندارد.")
        return {"kind": kind, "classroom_id": classroom_id, "session_date": session_date, "rows": records}
    except ExcelError:
        raise
    except Exception as error:
        raise ExcelError("ساختار فایل معتبر نیست؛ از فایل نمونه ربات استفاده کنید.") from error
    finally:
        book.close()


def export_absences_excel(absences):
    """تولید فایل اکسل از لیست درخواست‌های عدم حضور"""
    wb = Workbook()
    ws = wb.active
    ws.title = "درخواست‌های عدم حضور"
    ws.sheet_view.rightToLeft = True

    headers = ["شناسه", "نام و نام خانوادگی", "کد ملی", "کلاس", "تاریخ غیبت (شمسی)", "علت / توضیحات", "تاریخ ثبت درخواست (شمسی، تهران)"]
    ws.append(headers)

    # استایل سرستون‌ها مشابه تابع workbook
    header_font = Font(bold=True, color="FFFFFF")
    header_fill = PatternFill("solid", fgColor="245B78")
    for cell in ws[1]:
        cell.font = header_font
        cell.fill = header_fill
        cell.alignment = Alignment(horizontal="center", vertical="center")

    # درج داده‌ها
    tehran = ZoneInfo("Asia/Tehran")
    for item in absences:
        created = item.created_at
        if created is not None and created.tzinfo is None:
            created = created.replace(tzinfo=timezone.utc)
        ws.append([
            item.id,
            getattr(item.student, "full_name", "-"),
            getattr(item.student, "national_id", "-"),
            getattr(item.classroom, "title", "-"),
            jdatetime.date.fromgregorian(date=item.absence_date).strftime("%Y/%m/%d"),
            item.reason or "-",
            jdatetime.datetime.fromgregorian(datetime=created.astimezone(tehran)).strftime("%Y/%m/%d %H:%M") if created else "-",
        ])

    # تنظیم خودکار عرض ستون‌ها
    for col in ws.columns:
        max_length = 0
        column = col[0].column_letter
        for cell in col:
            try:
                if len(str(cell.value)) > max_length:
                    max_length = len(str(cell.value))
            except:
                pass
        adjusted_width = (max_length + 4)
        ws.column_dimensions[column].width = adjusted_width

    ws.freeze_panes = "A2"
    ws.auto_filter.ref = ws.dimensions

    stream = BytesIO()
    wb.save(stream)
    stream.seek(0)
    return stream.getvalue()
