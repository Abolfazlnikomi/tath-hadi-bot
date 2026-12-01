import re
from datetime import time, timedelta
from io import BytesIO
from zipfile import ZipFile

import jdatetime
from openpyxl import Workbook, load_workbook
from openpyxl.chart import BarChart, Reference
from openpyxl.styles import Font, PatternFill
from openpyxl.utils import get_column_letter

from .excel import ExcelError, INVALID_XLSX_TEXT, normalize


SEASONS = ("بهار", "تابستان", "پاییز", "زمستان")
PLAN_SHEET = "برنامه سالانه"
HEADERS = ("تاریخ شمسی", "فصل", "شروع کل", "پایان کل",
           "نشست اول", "زمان نشست اول", "درس نشست اول",
           "پذیرایی", "زمان پذیرایی", "نشست دوم", "زمان نشست دوم", "درس نشست دوم",
           "نشست سوم", "زمان نشست سوم", "درس نشست سوم", "هیئت و نماز", "زمان هیئت و نماز", "یادداشت")
ACTIVITIES = ((4, 5, "4285C5"), (7, 8, "E9B949"), (9, 10, "6FAF5D"),
              (12, 13, "A478CB"), (15, 16, "D87865"))


def calendar_rows(year):
    day = jdatetime.date(year, 1, 1)
    end = jdatetime.date(year + 1, 1, 1)
    while day < end:
        yield day.strftime("%Y/%m/%d"), SEASONS[(day.month - 1) // 3]
        day += timedelta(days=1)


def save_book(book):
    output = BytesIO()
    book.save(output)
    return output.getvalue()


def style_table(sheet, widths):
    sheet.sheet_view.rightToLeft = True
    sheet.freeze_panes = "C2"
    sheet.auto_filter.ref = sheet.dimensions
    for cell in sheet[1]:
        cell.font = Font(bold=True, color="FFFFFF")
        cell.fill = PatternFill("solid", fgColor="245B78")
    for index, width in enumerate(widths, 1):
        sheet.column_dimensions[get_column_letter(index)].width = width


def append_text(sheet, values):
    sheet.append(values)
    for cell in sheet[sheet.max_row]:
        if isinstance(cell.value, str):
            cell.data_type = "s"
            cell.number_format = "@"


def plan_book(classroom_id, title, year, days=()):
    book = Workbook()
    sheet = book.active
    sheet.title = PLAN_SHEET
    sheet.append(HEADERS)
    indexed = {row[0]: row for row in days}
    for day, season in calendar_rows(year):
        append_text(sheet, indexed.get(day, (day, season, *([None] * (len(HEADERS) - 2)))))
        for column in range(3, len(HEADERS) + 1):
            sheet.cell(sheet.max_row, column).number_format = "@"
    style_table(sheet, (16, 14, 14, 14, *([23] * 13), 34))

    guide = book.create_sheet("راهنما")
    guide.sheet_view.rightToLeft = True
    guide.column_dimensions["A"].width = 110
    for line in (f"کلاس: {title} | سال شمسی: {year}",
                 "تاریخ و فصل از قبل پر شده‌اند. عنوان ستون‌ها و ترتیب ردیف‌ها را تغییر ندهید.",
                 "زمان شروع و پایان کل را جداگانه وارد کنید؛ نمونه: 08:00 و 12:30.",
                 "زمان هر فعالیت را به‌صورت بازه بنویسید؛ نمونه: 08:15-09:30. زمان‌ها باید داخل بازهٔ کل روز باشند.",
                 "ردیف روزهای بدون برنامه را خالی بگذارید. برای ثبت، همین فایل را در بات بارگذاری کنید.",
                 "در نمودار، هر خانهٔ رنگی نشان می‌دهد فعالیت در بخشی از بازهٔ ۱۵ دقیقه‌ای آن ستون جریان دارد."):
        append_text(guide, [line])
    if days:
        timeline = book.create_sheet("نمودار گانت")
        timeline.append(["تاریخ", "فصل", "فعالیت", "زمان دقیق", *[clock(slot) for slot in range(0, 1440, 15)]])
        colors = {color: PatternFill("solid", fgColor=color) for color in ("7F91A6", *[item[2] for item in ACTIVITIES])}

        def draw(day, season, activity, start, end, color):
            append_text(timeline, [day, season, activity, f"{clock(start)}-{clock(end)}"])
            for slot in range(start // 15, (end + 14) // 15):
                timeline.cell(timeline.max_row, slot + 5).fill = colors[color]

        for row in days:
            draw(row[0], row[1], "زمان کلی", minutes(row[2]), minutes(row[3]), "7F91A6")
            for title_col, time_col, color in ACTIVITIES:
                if row[time_col]:
                    start, end = [minutes(value) for value in row[time_col].split("-")]
                    draw(row[0], row[1], f"{HEADERS[title_col]}: {row[title_col]}", start, end, color)
        style_table(timeline, (16, 14, 42, 20, *([8] * 96)))
        timeline.freeze_panes = "E2"
    metadata = book.create_sheet("_meta")
    metadata.append(["class_plan_v1", classroom_id, year])
    metadata.sheet_state = "hidden"
    return save_book(book)


def minutes(value):
    if isinstance(value, time):
        if value.second or value.microsecond:
            raise ValueError
        return value.hour * 60 + value.minute
    match = re.fullmatch(r"([0-9]{1,2}):([0-9]{2})", normalize(value))
    if not match:
        raise ValueError
    hour, minute = map(int, match.groups())
    if hour > 23 or minute > 59:
        raise ValueError
    return hour * 60 + minute


def clock(value):
    return f"{value // 60:02d}:{value % 60:02d}"


def plan_day(cells, expected):
    row = [normalize(cell.value) for cell in cells]
    if any(cell.data_type == "f" for cell in cells):
        raise ExcelError("فرمول مجاز نیست.")
    if tuple(row[:2]) != expected:
        raise ExcelError("تاریخ، فصل یا ترتیب ردیف تغییر کرده است.")
    if not any(row[2:]):
        return None
    if any(len(value) > 300 or INVALID_XLSX_TEXT.search(value) for value in row):
        raise ExcelError("هر خانه حداکثر ۳۰۰ نویسهٔ معتبر می‌پذیرد.")
    try:
        first, last = [minutes(cells[index].value) for index in (2, 3)]
    except ValueError as error:
        raise ExcelError("شروع و پایان کل را به‌شکل ساعت:دقیقه وارد کنید.") from error
    if first >= last:
        raise ExcelError("پایان کل باید بعد از شروع کل باشد.")
    row[2:4] = [clock(first), clock(last)]
    intervals = []
    for title_col, time_col, _ in ACTIVITIES:
        lesson = title_col in (4, 9, 12) and row[time_col + 1]
        if not (row[title_col] or row[time_col] or lesson):
            continue
        if not row[title_col] or not row[time_col]:
            raise ExcelError(f"عنوان و زمان «{HEADERS[title_col]}» را کامل کنید.")
        try:
            start, end = [minutes(value) for value in re.split(r"[-–—]", row[time_col])]
        except ValueError as error:
            raise ExcelError(f"زمان «{HEADERS[title_col]}» را مثل 08:15-09:30 وارد کنید.") from error
        if not first <= start < end <= last:
            raise ExcelError(f"زمان «{HEADERS[title_col]}» باید داخل بازهٔ کلی روز باشد.")
        intervals.append((start, end))
        row[time_col] = f"{clock(start)}-{clock(end)}"
    intervals.sort()
    if any(previous[1] > following[0] for previous, following in zip(intervals, intervals[1:])):
        raise ExcelError("زمان فعالیت‌ها نباید هم‌پوشانی داشته باشد.")
    return row


def read_plan(content, classroom_id, year):
    try:
        with ZipFile(BytesIO(content)) as archive:
            if sum(item.file_size for item in archive.infolist()) > 12 * 1024 * 1024:
                raise ExcelError("حجم بازشده فایل بیش از حد مجاز است.")
        book = load_workbook(BytesIO(content), read_only=True, data_only=False, keep_links=False)
        try:
            if "_meta" not in book or PLAN_SHEET not in book:
                raise ExcelError("از قالب گانت‌چارت دریافت‌شده از بات استفاده کنید.")
            meta, sheet = book["_meta"], book[PLAN_SHEET]
            if next(meta.iter_rows(max_row=1, max_col=3, values_only=True), ()) != ("class_plan_v1", classroom_id, year):
                raise ExcelError("فایل به کلاس و سال انتخاب‌شده تعلق ندارد.")
            calendar = list(calendar_rows(year))
            if sheet.max_row != len(calendar) + 1 or sheet.max_column != len(HEADERS):
                raise ExcelError("تعداد ردیف‌ها یا ستون‌های قالب تغییر کرده است.")
            iterator = sheet.iter_rows(max_col=len(HEADERS), max_row=len(calendar) + 1)
            if tuple(cell.value for cell in next(iterator)) != HEADERS:
                raise ExcelError("عنوان ستون‌های قالب تغییر کرده است.")
            days = []
            for row_number, (cells, expected) in enumerate(zip(iterator, calendar, strict=True), 2):
                try:
                    day = plan_day(cells, expected)
                except ExcelError as error:
                    raise ExcelError(f"ردیف {row_number} ({expected[0]}): {error}") from error
                if day is not None:
                    days.append(day)
        finally:
            book.close()
    except ExcelError:
        raise
    except Exception as error:
        raise ExcelError("فایل اکسل معتبر نیست؛ دوباره از قالب بات استفاده کنید.") from error
    if not days:
        raise ExcelError("فایل هیچ روز برنامه‌ریزی‌شده‌ای ندارد.")
    return days


def survey_book(question, audience, counts, classroom=None):
    book = Workbook()
    sheet = book.active
    sheet.title = "نتیجه نظرسنجی"
    sheet.append(["گزینه", "تعداد رأی", "درصد"])
    total = sum(count for _, count in counts)
    for option, count in counts:
        append_text(sheet, [option, count, count / total if total else 0])
        sheet.cell(sheet.max_row, 3).number_format = "0.0%"
    style_table(sheet, (48, 16, 16))
    append_text(sheet, ["مجموع", total])
    chart = BarChart()
    chart.type = "bar"
    chart.title = "تعداد رأی هر گزینه"
    chart.legend = None
    chart.add_data(Reference(sheet, min_col=2, min_row=1, max_row=len(counts) + 1), titles_from_data=True)
    chart.set_categories(Reference(sheet, min_col=1, min_row=2, max_row=len(counts) + 1))
    chart.width = 20
    sheet.add_chart(chart, "E5")
    append_text(sheet, ["سؤال", question])
    append_text(sheet, ["مخاطبان", audience, classroom or "همهٔ کلاس‌ها"])
    return save_book(book)


def survey_text_book(question, audience, replies, classroom=None):
    workbook = Workbook()
    responses = workbook.active
    responses.title = "پاسخ‌های متنی"
    responses.append(["شماره", "متن پاسخ"])
    total = 0
    for total, reply in enumerate(replies, 1):
        append_text(responses, [total, reply])
    style_table(responses, (14, 90))
    summary = workbook.create_sheet("آمار")
    summary.append(["شاخص", "تعداد"])
    append_text(summary, ["پاسخ‌های ثبت‌شده", total])
    style_table(summary, (55, 18))
    append_text(summary, ["سؤال", question])
    append_text(summary, ["مخاطبان", audience, classroom or "همهٔ کلاس‌ها"])
    chart = BarChart()
    chart.title = "تعداد پاسخ‌های متنی"
    chart.legend = None
    chart.add_data(Reference(summary, min_col=2, min_row=1, max_row=2), titles_from_data=True)
    chart.set_categories(Reference(summary, min_col=1, min_row=2, max_row=2))
    summary.add_chart(chart, "E2")
    return save_book(workbook)
