"""Bounded in-memory imports. Never extract archive paths on the host."""

import base64, re, unicodedata
from pathlib import PurePosixPath
from io import BytesIO
from zipfile import ZipFile, ZIP_STORED, ZIP_DEFLATED
from PIL import Image
from openpyxl import Workbook

MB = 1024**2
LIMIT = 5 * MB


def normal(name):
    name = unicodedata.normalize("NFKC", name).translate(str.maketrans("يىك", "ییک"))
    return "".join(c for c in name.casefold() if c.isalnum())


def clean(name):
    return re.sub(r"[^\w -]", "_", name)[:65] or "photo"


def inspect_image(raw):
    if not 0 < len(raw) <= LIMIT:
        raise ValueError()
    with Image.open(BytesIO(raw), formats=["JPEG", "PNG", "WEBP"]) as im:
        if im.width * im.height > 20000000 or getattr(im, "is_animated", False):
            raise ValueError()
        ext = {"JPEG": "jpg", "PNG": "png", "WEBP": "webp"}[im.format]
        im.verify()
    with Image.open(BytesIO(raw)) as im:
        im.load()
    return ext


def attachment(name, raw, mime):
    return dict(name=name, content=base64.b64encode(raw).decode(), content_type=mime)


def match_zip(raw, students):
    matched = []
    skipped = []
    total = 0
    with ZipFile(BytesIO(raw)) as archive:
        if len(archive.infolist()) > 150:
            raise ValueError()
        for entry in archive.infolist():
            if entry.is_dir():
                continue
            path = PurePosixPath(entry.filename.replace("\\", "/"))
            if (
                path.is_absolute()
                or ".." in path.parts
                or entry.compress_type not in (ZIP_STORED, ZIP_DEFLATED)
            ):
                raise ValueError()
            total += entry.file_size
            if total > 32 * MB or entry.file_size > LIMIT or len(matched) >= 60:
                raise ValueError()
            stem = re.sub(r"\s*[-_]\s*\d+$", "", path.stem)
            if stem.isdecimal():
                stem = path.parent.name
            found = [
                x
                for x in students
                if normal(x.full_name) == normal(stem) and normal(stem)
            ]
            if len(found) != 1 or path.suffix.lower() not in (
                ".jpg",
                ".jpeg",
                ".png",
                ".webp",
            ):
                skipped.append(clean(path.stem))
                continue
            data = archive.read(entry)
            matched.append((found[0], data, inspect_image(data)))
    return matched, skipped


def report(students, rows):
    book = Workbook()
    sheet = book.active
    sheet.append(["شناسه", "نام", "تعداد عکس", "منتشر شده", "ارسال خانواده"])
    for x in students:
        pics = [p for p in rows if p.student == x.id]
        sheet.append(
            [
                x.id,
                clean(x.full_name),
                len(pics),
                sum(p.public for p in pics),
                sum(p.source == "family" for p in pics),
            ]
        )
    stream = BytesIO()
    book.save(stream)
    return stream.getvalue()


def export_zip(api, chat, students, rows):
    names = {x.id: clean(x.full_name) for x in students}
    stream = BytesIO()
    z = ZipFile(stream, "w")
    part = 1

    def send():
        z.close()
        api.call(
            "sendDocument",
            {
                "chat_id": chat,
                "_file": attachment(
                    f"photos-{part}.zip", stream.getvalue(), "application/zip"
                ),
            },
        )

    z.writestr("report.xlsx", report(students, rows))
    for p in rows:
        data = api._download_file(p.ref, LIMIT)
        ext = inspect_image(data)
        if stream.tell() + len(data) > 12 * MB:
            send()
            part += 1
            stream = BytesIO()
            z = ZipFile(stream, "w")
        name = f"{names[p.student]}-{p.student}"
        z.writestr(f"{name}/{name}-{p.id}.{ext}", data)
    send()
