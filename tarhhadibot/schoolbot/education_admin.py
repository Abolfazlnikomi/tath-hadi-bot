from sqlalchemy import delete, select

from . import excel
from .education_access import (
    FULL_ACCESS_LABEL, FULL_ACCESS_NOTE, ID_MAX, PERMISSIONS, USER_MAX, active_member, class_students,
    grant_full_mentor_access, identifiers,
)
from .education_models import AbsenceFollowup, GuardianAccount, GuardianLink, Mentor, MentorClass, MentorRegistration
from .mentor_registration import ENTERED_MENTORS, PENDING_MENTORS
from .models import Attendance, Classroom, Conversation, Enrollment, Student


ADMIN_ROUTES = {
    "manage", "add", "addbyid", "addattendance", "uploadmentor", "pendingmentors", "enteredmentors",
    "mentor", "active", "assign", "mclass", "perm", "unassign", "fullaccess",
    "guardians", "guardian", "glink", "gunlink", "familylog", "familyview", "referralqueue",
    "delmentor", "addstudent",
}


class EducationAdminMixin:
    def education_admin_action(self, session, chat_id, user_id, state, action, args):
        limits = {
            "manage": (ID_MAX,), "add": (), "addbyid": (), "addattendance": (), "uploadmentor": (),
            "pendingmentors": (ID_MAX,), "enteredmentors": (ID_MAX,),
            "mentor": (USER_MAX,), "active": (USER_MAX, 1), "fullaccess": (USER_MAX,),
            "assign": (USER_MAX, ID_MAX), "mclass": (USER_MAX, ID_MAX),
            "perm": (USER_MAX, ID_MAX, len(PERMISSIONS) - 1, 1), "unassign": (USER_MAX, ID_MAX),
            "guardians": (ID_MAX, ID_MAX), "guardian": (ID_MAX, ID_MAX, ID_MAX),
            "glink": (ID_MAX, ID_MAX), "gunlink": (ID_MAX, ID_MAX, USER_MAX),
            "familylog": (ID_MAX, ID_MAX), "familyview": (ID_MAX, ID_MAX), "referralqueue": (ID_MAX,),
            "delmentor": (USER_MAX,), "addstudent": (ID_MAX,),
        }
        values = identifiers(args, *limits[action])
        if values is None:
            return
        self.set_state(state)
        if action == "addstudent":
            classroom = session.get(Classroom, values[0])
            if classroom is None:
                self.say(session, chat_id, "کلاس پیدا نشد.")
            elif self.allow(session, chat_id, ["students"]):
                self.education_form(session, chat_id, state, "student_add",
                                    f"افزودن دانش‌آموز به «{classroom.title}»\nکد ملی ۱۰ رقمی را بفرستید.",
                                    classroom_id=classroom.id)
            return
        if action == "manage":
            self.education_page(session, chat_id, select(Mentor).order_by(Mentor.name, Mentor.user_id),
                                values[0], "ed:manage", "مدیریت مربیان",
                                lambda mentor: (f"{'فعال' if mentor.active else 'غیرفعال'} | {mentor.name}",
                                                f"ed:mentor:{mentor.user_id}"),
                                [("➕ ثبت‌نام مربیان با اکسل", "ed:uploadmentor"), ("ثبت دستی مربی", "ed:add"),
                                 ENTERED_MENTORS, PENDING_MENTORS, ("ثبت مربی با شناسه بله", "ed:addbyid"),
                                 ("مسئول دانش‌آموز با کد ملی", "ops:delegate"),
                                 ("ثبت‌نام جداگانهٔ مسئول حضور و غیاب", "ed:addattendance"), ("🎓 کلاس‌ها", "ed:classes:0"),
                                 ("بازگشت به تنظیمات و دسترسی‌ها", "settings:menu")])
            return
        if action == "uploadmentor":
            self.mentor_template(session, chat_id, state)
            return
        if action in ("pendingmentors", "enteredmentors"):
            self.mentor_login_report(session, chat_id, values[0], entered=action == "enteredmentors")
            return
        if action == "add":
            self.education_form(session, chat_id, state, "mentor_register",
                                "اطلاعات مربی را در یک پیام و سه خط جداگانه بفرستید:"
                                "\nنام خانوادگی (یا نام و نام خانوادگی)\nکد ملی ۱۰ رقمی\nشماره تماس")
            return
        if action == "referralqueue":
            if not self.allow(session, chat_id, ["attendance"]):
                return
            self.education_page(session, chat_id, select(Attendance).join(AbsenceFollowup).where(
                Attendance.status == "غایب", AbsenceFollowup.referred.is_(True), AbsenceFollowup.resolved.is_(False),
            ).order_by(Attendance.session_date.desc(), Attendance.id.desc()), values[0], "ed:referralqueue",
                "پیگیری‌های قبلی همه کلاس‌ها",
                lambda item: (f"{session.get(Classroom, item.classroom_id).title} | {item.jalali_date}",
                              f"ed:absenceview:{item.classroom_id}:{item.id}"), [("بازگشت", "ed:manage:0")])
            return
        if action in ("addbyid", "addattendance"):
            self.education_form(session, chat_id, state, "mentor_add", "نام و شناسه عددی حساب بله را در دو خط بفرستید:"
                                "\nنام و نام خانوادگی\nشناسه عددی (از دستور /id در بات)", attendance_only=action == "addattendance")
            return
        if action in ("guardians", "guardian", "glink", "gunlink", "familylog", "familyview"):
            self.education_guardian_admin(session, chat_id, user_id, state, action, values)
            return
        mentor = session.get(Mentor, values[0])
        if mentor is None:
            self.say(session, chat_id, "مربی پیدا نشد.")
            return
        if action == "delmentor":
            self.education_preview(session, chat_id, state, "mentor_delete",
                                   f"حساب مربی «{mentor.name}» و دسترسی او به همهٔ کلاس‌ها حذف شود؟"
                                   "\nگزارش‌ها و سایر سوابق ثبت‌شده باقی می‌مانند.",
                                   f"ed:mentor:{mentor.user_id}", label="تأیید حذف", mentor_id=mentor.user_id)
            return
        if action == "active":
            mentor.active = bool(values[1])
            self.audit(session, user_id, "mentor_status", mentor_id=mentor.user_id, active=mentor.active)
        if action in ("mentor", "active"):
            self.education_say(session, chat_id, f"مربی: {mentor.name}\nشناسه: {mentor.user_id}"
                               f"\nنقش: {'مسئول حضور و غیاب' if mentor.attendance_only else 'مربی'}"
                               f"\nوضعیت: {'فعال' if mentor.active else 'غیرفعال'}", [
                [("کلاس‌ها و مجوزها", f"ed:assign:{mentor.user_id}:0")],
                [("غیرفعال‌کردن" if mentor.active else "فعال‌کردن", f"ed:active:{mentor.user_id}:{int(not mentor.active)}")],
                [("حذف مربی (حفظ سوابق)", f"ed:delmentor:{mentor.user_id}")],
                [("بازگشت به مربیان", "ed:manage:0")],
            ])
            return
        if action == "assign":
            assigned = set(session.scalars(select(MentorClass.classroom_id).where(MentorClass.mentor_id == mentor.user_id)))
            controls = [] if mentor.attendance_only else [(FULL_ACCESS_LABEL, f"ed:fullaccess:{mentor.user_id}")]
            self.education_page(session, chat_id, select(Classroom).order_by(Classroom.id), values[1],
                                f"ed:assign:{mentor.user_id}", f"کلاس‌ها و مجوزهای «{mentor.name}»",
                                lambda classroom: (f"{'✅' if classroom.id in assigned else '➕'} {classroom.title}",
                                                   f"ed:mclass:{mentor.user_id}:{classroom.id}"),
                                controls + [("بازگشت", f"ed:mentor:{mentor.user_id}")])
            return
        if action == "fullaccess":
            if not mentor.attendance_only:
                self.education_preview(session, chat_id, state, "mentor_fullaccess",
                                       f"دسترسی کامل برای «{mentor.name}» فعال شود؟\n{FULL_ACCESS_NOTE}",
                                       f"ed:assign:{mentor.user_id}:0", mentor_id=mentor.user_id)
            return
        classroom = session.get(Classroom, values[1])
        if classroom is None:
            self.say(session, chat_id, "کلاس پیدا نشد.")
            return
        key = (mentor.user_id, classroom.id)
        assignment = session.get(MentorClass, key)
        if action == "unassign":
            if assignment is not None:
                session.delete(assignment)
                self.audit(session, user_id, "mentor_class_remove", mentor_id=mentor.user_id, classroom_id=classroom.id)
            assignment = None
        elif action == "perm":
            permission, (bit, label) = list(PERMISSIONS.items())[values[2]]
            if mentor.attendance_only and permission not in ("attendance", "family", "early"):
                return
            if assignment is None:
                self.say(session, chat_id, "ابتدا مربی را به این کلاس اختصاص دهید.")
                return
            assignment.permissions = assignment.permissions | bit if values[3] else assignment.permissions & ~bit
            self.audit(session, user_id, "mentor_permission", mentor_id=mentor.user_id, classroom_id=classroom.id,
                       permission=label, enabled=bool(values[3]))
        rows = []
        if assignment is None:
            self.education_preview(session, chat_id, state, "assign",
                                   f"«{mentor.name}» به کلاس «{classroom.title}» اضافه شود؟"
                                   "\nمجوزها ابتدا خاموش‌اند و باید جداگانه فعال شوند.",
                                   f"ed:assign:{mentor.user_id}:0", mentor_id=mentor.user_id, classroom_id=classroom.id)
            return
        for index, (permission, (bit, label)) in enumerate(PERMISSIONS.items()):
            if mentor.attendance_only and permission not in ("attendance", "family", "early"):
                continue
            if mentor.attendance_only and permission == "family":
                label = "شماره تماس ولی"
            granted = bool(assignment.permissions & bit)
            rows.append([(f"{'✅' if granted else '⛔'} {label}", f"ed:perm:{mentor.user_id}:{classroom.id}:{index}:{int(not granted)}")])
        rows.extend([[("قطع دسترسی به این کلاس", f"ed:unassign:{mentor.user_id}:{classroom.id}")],
                     [("بازگشت", f"ed:assign:{mentor.user_id}:0")]])
        self.education_say(session, chat_id, f"مجوزهای «{mentor.name}» در کلاس «{classroom.title}»:", rows)

    def education_guardian_admin(self, session, chat_id, user_id, state, action, values):
        classroom_id = values[0]
        if session.get(Classroom, classroom_id) is None:
            self.say(session, chat_id, "کلاس پیدا نشد.")
            return
        if action in ("familylog", "familyview"):
            self.education_family_history(session, chat_id, classroom_id, action, values[1])
            return
        if action == "guardians":
            self.education_page(session, chat_id, class_students(classroom_id).order_by(
                Student.full_name, Student.id,
            ), values[1], f"ed:guardians:{classroom_id}", "اولیای دانش‌آموزان",
                lambda student: (f"{student.full_name} | {student.national_id}", f"ed:guardian:{classroom_id}:{student.id}:0"),
                [("بازگشت", f"ed:class:{classroom_id}")])
            return
        student = active_member(session, classroom_id, values[1])
        if student is None:
            self.say(session, chat_id, "دانش‌آموز عضو فعال کلاس نیست.")
            return
        prefix = f"{classroom_id}:{student.id}"
        if action == "glink":
            self.education_form(session, chat_id, state, "guardian_add",
                                "شناسه عددی ولی را که با دستور /id گرفته‌اید بفرستید. قبل از ثبت، رابطه را بررسی کنید.",
                                classroom_id=classroom_id, student_id=student.id)
            return
        if action == "gunlink":
            self.education_preview(session, chat_id, state, "guardian_remove",
                                   f"ارتباط حساب {values[2]} با «{student.full_name}» قطع شود؟",
                                   f"ed:guardian:{prefix}:0", classroom_id=classroom_id,
                                   student_id=student.id, guardian_id=values[2])
            return
        self.education_page(session, chat_id, select(GuardianAccount).join(GuardianLink).where(
            GuardianLink.student_id == student.id,
        ).order_by(GuardianAccount.user_id), values[2], f"ed:guardian:{prefix}", f"اولیای «{student.full_name}»",
            lambda account: (f"قطع ارتباط {account.user_id} ({'دریافت فعال' if account.chat_id is not None else 'دریافت غیرفعال'})",
                             f"ed:gunlink:{prefix}:{account.user_id}"),
            [("اتصال ولی جدید", f"ed:glink:{prefix}"), ("بازگشت", f"ed:guardians:{classroom_id}:0")])

    def education_admin_form(self, session, chat_id, state, data, text):
        if data["operation"] == "student_add":
            self.education_student_add_form(session, chat_id, state, data, text)
        elif data["operation"] == "mentor_register":
            fields = text.splitlines()
            if len(fields) != 3:
                self.say(session, chat_id, "نام خانوادگی، کد ملی و شماره تماس را در سه خط جداگانه بفرستید.")
                return
            try:
                row = excel.mentor_registration_row(*fields)
            except ValueError as error:
                self.say(session, chat_id, str(error))
                return
            self.education_preview(session, chat_id, state, "mentor_register",
                                   f"ثبت یا به‌روزرسانی «{row['name']}» تأیید شود؟"
                                   f"\nکد ملی: {row['national_id']}\nشماره تماس: {row['phone']}\n{FULL_ACCESS_NOTE}",
                                   "ed:manage:0", label="تأیید ثبت", offer_full_access=True, row=row)
        elif data["operation"] == "mentor_add":
            fields = text.splitlines()
            name = " ".join(fields[0].split()) if len(fields) == 2 else ""
            values = identifiers([excel.normalize(fields[1])], USER_MAX) if name and len(name) <= 100 else None
            if not values or not values[0]:
                self.say(session, chat_id, "نام (حداکثر ۱۰۰ نویسه) و شناسه عددی مثبت را در دو خط بفرستید.")
                return
            limited = data.get("attendance_only", False)
            role = "مسئول حضور و غیاب" if limited else "مربی"
            access_note = "" if limited else f"\n{FULL_ACCESS_NOTE}"
            self.education_preview(session, chat_id, state, "mentor_add",
                                   f"«{name}» با شناسه {values[0]} به‌عنوان {role} ثبت شود؟{access_note}",
                                   "ed:manage:0", offer_full_access=not limited,
                                   mentor_id=values[0], name=name, attendance_only=limited)
        elif data["operation"] == "guardian_add":
            values = identifiers([excel.normalize(text)], USER_MAX)
            student = active_member(session, data["classroom_id"], data["student_id"])
            if student is None:
                self.set_state(state)
                self.say(session, chat_id, "دانش‌آموز دیگر عضو فعال کلاس نیست.")
                return
            if not values or not values[0]:
                self.say(session, chat_id, "شناسه عددی مثبت حساب ولی را بفرستید.")
                return
            self.education_preview(session, chat_id, state, "guardian_add",
                                   f"حساب {values[0]} به‌عنوان ولی «{student.full_name}» ثبت شود؟"
                                   "\nاین ارتباط برای همه کلاس‌های دانش‌آموز معتبر است.",
                                   f"ed:guardian:{data['classroom_id']}:{student.id}:0",
                                   classroom_id=data["classroom_id"], student_id=student.id, guardian_id=values[0])

    def education_admin_commit(self, session, chat_id, user_id, state, data):
        operation = data["operation"]
        if operation == "student_add":
            self.education_student_add_commit(session, chat_id, user_id, data)
        elif operation == "mentor_delete":
            mentor_id = data["mentor_id"]
            mentor = session.get(Mentor, mentor_id, with_for_update=True)
            if mentor is None:
                self.say(session, chat_id, "مربی پیدا نشد.")
                return
            session.execute(delete(MentorClass).where(MentorClass.mentor_id == mentor_id))
            session.execute(delete(MentorRegistration).where(MentorRegistration.user_id == mentor_id))
            conversation = session.get(Conversation, mentor_id)
            if conversation is not None:
                self.set_state(conversation)
            session.delete(mentor)
            self.audit(session, user_id, "mentor_delete", mentor_id=mentor_id)
            self.education_say(session, chat_id, "حساب و دسترسی‌های مربی حذف شد؛ سوابق کلاس‌ها باقی ماند.",
                               [[("بازگشت به مربیان", "ed:manage:0")]])
        elif operation == "mentor_register":
            full_access = data.get("full_access", False)
            if not self.save_mentor_registration(session, data["row"], full_access=full_access):
                self.say(session, chat_id, "این کد ملی قبلاً به یک حساب متصل شده است؛ اطلاعات تغییر نکرد.")
                return
            self.audit(session, user_id, "mentor_manual_registration", full_access=full_access)
            access_note = "\nدسترسی کامل افراد متصل همان موقع فعال می‌شود؛ برای بقیه هنگام اولین ورود." if full_access else ""
            self.education_say(session, chat_id, "مربی ثبت شد. دانش‌آموزان متصل نیازی به ورود مجدد ندارند."
                               + access_note, [[ENTERED_MENTORS, PENDING_MENTORS]])
        elif operation == "mentor_add":
            if session.get(Mentor, data["mentor_id"]) is not None:
                self.say(session, chat_id, "این حساب قبلاً ثبت شده است.")
                return
            limited = data.get("attendance_only", False)
            full_access = not limited and data.get("full_access", False)
            mentor = Mentor(user_id=data["mentor_id"], name=data["name"], attendance_only=limited)
            session.add(mentor)
            student = session.scalar(select(Student).where(Student.bale_user_id == mentor.user_id, Student.active.is_(True),
                                                          Student.chat_id.is_not(None)))
            if full_access:
                session.flush()
                grant_full_mentor_access(session, mentor)
            if student is not None:
                self.notify_student_mentor(session, student)
            self.audit(session, user_id, "mentor_create", mentor_id=mentor.user_id, full_access=full_access)
            message = ("حساب با دسترسی کامل به کلاس‌های موجود ثبت شد." if full_access
                       else "حساب ثبت شد. کلاس‌ها و مجوزها را تعیین کنید.")
            self.education_say(session, chat_id, message,
                               [[("کلاس‌ها و مجوزها", f"ed:assign:{data['mentor_id']}:0")]])
        elif operation == "mentor_fullaccess":
            mentor = session.get(Mentor, data["mentor_id"], with_for_update=True)
            if mentor is None or mentor.attendance_only:
                self.say(session, chat_id, "فعال‌کردن دسترسی کامل برای این حساب مجاز نیست.")
                return
            grant_full_mentor_access(session, mentor)
            self.audit(session, user_id, "mentor_fullaccess", mentor_id=mentor.user_id)
            self.education_say(session, chat_id, "همهٔ مجوزهای مربی برای کلاس‌های موجود ثبت شد.",
                               [[("کلاس‌ها و مجوزها", data["back"])]])
        elif operation == "assign":
            key = data["mentor_id"], data["classroom_id"]
            if session.get(Mentor, key[0]) is None or session.get(Classroom, key[1]) is None:
                self.say(session, chat_id, "مربی یا کلاس پیدا نشد.")
                return
            if session.get(MentorClass, key) is None:
                session.add(MentorClass(mentor_id=key[0], classroom_id=key[1]))
                self.audit(session, user_id, "mentor_class_add", mentor_id=key[0], classroom_id=key[1])
            self.education_say(session, chat_id, "تخصیص ثبت شد.", [[("تنظیم مجوزها", f"ed:mclass:{key[0]}:{key[1]}")]])
        else:
            student = active_member(session, data["classroom_id"], data["student_id"])
            if student is None:
                self.say(session, chat_id, "دانش‌آموز دیگر عضو فعال کلاس نیست.")
                return
            guardian_id = data["guardian_id"]
            link = session.get(GuardianLink, (student.id, guardian_id))
            if operation == "guardian_add" and link is None:
                if session.get(GuardianAccount, guardian_id) is None:
                    session.add(GuardianAccount(user_id=guardian_id))
                    session.flush()
                session.add(GuardianLink(student_id=student.id, guardian_id=guardian_id))
                self.audit(session, user_id, "guardian_link", student_id=student.id, guardian_id=guardian_id)
            if operation == "guardian_remove" and link is not None:
                session.delete(link)
                self.audit(session, user_id, "guardian_unlink", student_id=student.id, guardian_id=guardian_id)
                session.flush()
                if session.scalar(select(GuardianLink.student_id).where(
                        GuardianLink.guardian_id == guardian_id).limit(1)) is None:
                    session.get(GuardianAccount, guardian_id).chat_id = None
            self.education_say(session, chat_id, "ثبت شد.", [[("بازگشت", data["back"])]])

    def education_student_add_form(self, session, chat_id, state, data, text):
        classroom_id = data["classroom_id"]
        classroom = session.get(Classroom, classroom_id)
        if classroom is None:
            self.set_state(state)
            self.say(session, chat_id, "کلاس پیدا نشد.")
            return
        national_id = data.get("national_id")
        profile = {}
        try:
            if national_id is None:
                national_id = excel.national_id(text)
            else:
                fields = text.splitlines()
                name = " ".join(fields[0].split())
                if len(fields) > 4 or not 0 < len(name) <= 200 or excel.INVALID_XLSX_TEXT.search(name):
                    raise ValueError("نام معتبر (حداکثر ۲۰۰ نویسه) و حداکثر سه شماره تماس بفرستید.")
                profile["full_name"] = name
                for key, value in zip(excel.STUDENT_PHONE_FIELDS, fields[1:]):
                    value = excel.normalize(value)
                    profile[key] = excel.phone_number(value if value != "-" else "", optional=True)
        except ValueError as error:
            self.say(session, chat_id, str(error))
            return
        student = session.scalar(select(Student).where(Student.national_id == national_id))
        if student is None and not profile:
            self.education_form(session, chat_id, state, "student_add",
                                "این کد ملی ثبت نشده است. نام و نام خانوادگی را بفرستید."
                                "\nاختیاری، هرکدام در یک خط بعدی: شماره دانش‌آموز، پدر، مادر."
                                "\nبرای رد کردن یک شماره از - استفاده کنید.",
                                classroom_id=classroom_id, national_id=national_id)
            return
        if student is not None:
            if session.get(Enrollment, (classroom_id, student.id)) is not None:
                self.say(session, chat_id, "این دانش‌آموز قبلاً عضو کلاس است.")
                return
            profile = {}
        name = student.full_name if student is not None else profile["full_name"]
        note = "\nحساب دانش‌آموز غیرفعال است و غیرفعال باقی می‌ماند." if student is not None and not student.active else ""
        self.education_preview(session, chat_id, state, "student_add",
                               f"«{name}» با کد ملی {national_id} به «{classroom.title}» اضافه شود؟" + note,
                               f"ed:roster:{classroom_id}:0", classroom_id=classroom_id,
                               national_id=national_id, existing_id=student.id if student is not None else None,
                               profile=profile)

    def education_student_add_commit(self, session, chat_id, user_id, data):
        classroom_id = data["classroom_id"]
        if session.get(Classroom, classroom_id) is None:
            self.say(session, chat_id, "کلاس پیدا نشد.")
            return
        national_id = data["national_id"]
        student = session.scalar(select(Student).where(Student.national_id == national_id).with_for_update())
        if (student.id if student is not None else None) != data["existing_id"]:
            self.say(session, chat_id, "وضعیت دانش‌آموز تغییر کرده است؛ دوباره از منوی کلاس اقدام کنید.")
            return
        if student is None:
            profile = data["profile"] | {"phone": data["profile"].get("phone") or ""}
            student = Student(national_id=national_id, **profile)
            session.add(student)
            session.flush()
        if session.get(Enrollment, (classroom_id, student.id)) is None:
            session.add(Enrollment(classroom_id=classroom_id, student_id=student.id))
            self.audit(session, user_id, "student_enroll_manual", classroom_id=classroom_id, student_id=student.id)
        self.education_say(session, chat_id, "دانش‌آموز عضو کلاس است.", [[("فهرست دانش‌آموزان", data["back"])]])
