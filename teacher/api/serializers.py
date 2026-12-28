from datetime import date
from decimal import Decimal

from django.utils import timezone
from rest_framework import serializers

from .services import format_batch_with_class, natural_roll_sort_key, student_display_name
from ..class_test_service import compute_class_test_stats, get_students_for_class_division
from ..models import Attendance, format_class_test_number
from ..views import teacher_attempt_percentage


class CourseSerializer(serializers.Serializer):
    id = serializers.IntegerField()
    name = serializers.CharField()


class SubjectSerializer(serializers.Serializer):
    id = serializers.IntegerField()
    name = serializers.CharField()


class AcademicYearSerializer(serializers.Serializer):
    id = serializers.IntegerField(source="pk")
    name = serializers.CharField()
    start_date = serializers.DateField()
    end_date = serializers.DateField()
    is_active = serializers.BooleanField()
    is_current = serializers.SerializerMethodField()

    def get_is_current(self, academic_year):
        today = timezone.localdate()
        return bool(
            academic_year.start_date
            and academic_year.end_date
            and academic_year.start_date <= today <= academic_year.end_date
        )


class BatchSerializer(serializers.Serializer):
    id = serializers.IntegerField(source="pk")
    name = serializers.CharField()
    academic_year_id = serializers.IntegerField()
    academic_year = serializers.CharField(source="academic_year.name", allow_blank=True)
    active_students = serializers.SerializerMethodField()
    course_total = serializers.SerializerMethodField()
    courses = serializers.SerializerMethodField()
    subjects = serializers.SerializerMethodField()

    def get_active_students(self, batch):
        return getattr(batch, "active_students", 0)

    def get_course_total(self, batch):
        return getattr(batch, "course_total", batch.courses.count())

    def get_courses(self, batch):
        return CourseSerializer(batch.courses.all(), many=True).data

    def get_subjects(self, batch):
        subjects = self.context.get("subjects_by_year", {}).get(batch.academic_year_id)
        if subjects is None:
            subjects = []
        return SubjectSerializer(subjects, many=True).data


_IMAGE_EXTENSIONS = (".png", ".jpg", ".jpeg", ".webp")
_PHOTO_DOCUMENT_TYPES = ("STUDENT_PHOTO", "PROFILE", "PASSPORT_PHOTOS")


def _absolute_media_url(request, file_field):
    if not file_field:
        return ""
    try:
        url = file_field.url
    except ValueError:
        return ""
    return request.build_absolute_uri(url) if request and url else url


def _student_photo_url(request, student, *, check_documents=False):
    direct_url = _absolute_media_url(request, getattr(student, "profile_image", None))
    if direct_url:
        return direct_url
    if not check_documents:
        return ""
    for document in student.documents.all():
        if document.document_type not in _PHOTO_DOCUMENT_TYPES or not document.file:
            continue
        file_name = (document.file.name or "").lower()
        if file_name.endswith(_IMAGE_EXTENSIONS):
            url = _absolute_media_url(request, document.file)
            if url:
                return url
    return ""


def _format_address(parts, fallback=""):
    cleaned = [str(part).strip() for part in parts if str(part or "").strip()]
    return ", ".join(cleaned) if cleaned else (fallback or "").strip()


class StudentSerializer(serializers.Serializer):
    id = serializers.IntegerField(source="pk")
    student_id = serializers.IntegerField()
    name = serializers.SerializerMethodField()
    admission_number = serializers.CharField()
    roll_number = serializers.CharField(source="student.roll_number", allow_blank=True)
    batch_id = serializers.SerializerMethodField()
    batch_name = serializers.SerializerMethodField()
    profile_image_url = serializers.SerializerMethodField()

    def get_name(self, session):
        return student_display_name(session.student)

    def get_batch_id(self, _session):
        return self.context["batch"].pk

    def get_batch_name(self, _session):
        return self.context["batch"].name

    def get_profile_image_url(self, session):
        return _student_photo_url(self.context.get("request"), session.student)


class StudentDetailSerializer(StudentSerializer):
    full_name = serializers.SerializerMethodField()
    first_name = serializers.CharField(source="student.user.first_name", allow_blank=True)
    middle_name = serializers.CharField(source="student.middle_name", allow_blank=True)
    last_name = serializers.CharField(source="student.user.last_name", allow_blank=True)
    username = serializers.CharField(source="student.user.username", allow_blank=True)
    academic_year = serializers.SerializerMethodField()
    batch_display_name = serializers.SerializerMethodField()
    courses = serializers.SerializerMethodField()
    joined_on = serializers.SerializerMethodField()
    student_status = serializers.SerializerMethodField()
    session_status = serializers.SerializerMethodField()
    admission_class = serializers.CharField(source="student.admission_class", allow_blank=True)
    current_class = serializers.CharField(source="student.current_class", allow_blank=True)
    division = serializers.CharField(source="student.division", allow_blank=True)
    medium = serializers.CharField(source="student.medium", allow_blank=True)
    gender = serializers.SerializerMethodField()
    date_of_birth = serializers.SerializerMethodField()
    blood_group = serializers.CharField(source="student.blood_group", allow_blank=True)
    mother_tongue = serializers.CharField(source="student.mother_tongue", allow_blank=True)
    nationality = serializers.CharField(source="student.nationality", allow_blank=True)
    religion = serializers.CharField(source="student.religion", allow_blank=True)
    caste_category = serializers.CharField(source="student.caste_category", allow_blank=True)
    pen_no = serializers.CharField(source="student.pen_no", allow_blank=True)
    appar_id = serializers.CharField(source="student.appar_id", allow_blank=True)
    gr_number = serializers.CharField(source="student.gr_number_udise", allow_blank=True)
    previous_school_name = serializers.SerializerMethodField()
    previous_class = serializers.SerializerMethodField()
    email = serializers.SerializerMethodField()
    phone = serializers.SerializerMethodField()
    emergency_contact_number = serializers.CharField(
        source="student.emergency_contact_number",
        allow_blank=True,
    )
    current_address = serializers.SerializerMethodField()
    permanent_address = serializers.SerializerMethodField()
    parent_details = serializers.SerializerMethodField()
    guardians = serializers.SerializerMethodField()
    fee_summary = serializers.SerializerMethodField()
    health_summary = serializers.SerializerMethodField()
    summary = serializers.SerializerMethodField()

    def get_profile_image_url(self, session):
        return _student_photo_url(
            self.context.get("request"),
            session.student,
            check_documents=True,
        )

    def get_full_name(self, session):
        student = session.student
        parts = [student.user.first_name, student.middle_name, student.user.last_name]
        joined = " ".join(part.strip() for part in parts if part and part.strip())
        return joined or student_display_name(student)

    def get_academic_year(self, session):
        return session.academic_year.name if session.academic_year_id else ""

    def get_batch_display_name(self, _session):
        batch = self.context.get("batch")
        if not batch:
            return ""
        return batch.label_with_class

    def get_courses(self, session):
        batch = self.context.get("batch")
        names = []
        seen = set()
        for enrollment in session.enrollments.all():
            if enrollment.status != "ACTIVE":
                continue
            if batch and enrollment.batch_id != batch.pk:
                continue
            for course in enrollment.courses.all():
                if course.name and course.name not in seen:
                    seen.add(course.name)
                    names.append(course.name)
        return names

    def get_joined_on(self, session):
        joined = session.joined_on or session.student.joined_on
        return joined.isoformat() if joined else ""

    def get_student_status(self, session):
        student = session.student
        return student.get_student_status_display() if student.student_status else ""

    def get_session_status(self, session):
        return session.get_status_display() if session.status else ""

    def get_gender(self, session):
        student = session.student
        return student.get_gender_display() if student.gender else ""

    def get_date_of_birth(self, session):
        dob = session.student.date_of_birth
        return dob.isoformat() if dob else ""

    def get_previous_school_name(self, session):
        return (session.previous_school_name or session.student.previous_school_name or "").strip()

    def get_previous_class(self, session):
        return (session.previous_class or session.student.previous_class or "").strip()

    def get_email(self, session):
        return session.student.user.email or ""

    def get_phone(self, session):
        profile = getattr(session.student.user, "profile", None)
        return (getattr(profile, "phone", "") or "").strip()

    def get_current_address(self, session):
        s = session.student
        return _format_address(
            [
                s.current_house_number,
                s.current_street_area,
                s.current_village_city,
                s.current_taluka,
                s.current_district,
                s.current_state,
                s.current_pin_code,
            ],
            fallback=s.address,
        )

    def get_permanent_address(self, session):
        s = session.student
        return _format_address(
            [
                s.permanent_house_number,
                s.permanent_street_area,
                s.permanent_village_city,
                s.permanent_taluka,
                s.permanent_district,
                s.permanent_state,
                s.permanent_pin_code,
            ]
        )

    def get_parent_details(self, session):
        s = session.student
        return {
            "father_name": s.father_name,
            "father_occupation": s.father_occupation,
            "father_qualification": s.father_qualification,
            "father_mobile_number": s.father_mobile_number,
            "father_email": s.father_email,
            "mother_name": s.mother_name,
            "mother_occupation": s.mother_occupation,
            "mother_qualification": s.mother_qualification,
            "mother_mobile_number": s.mother_mobile_number,
            "guardian_address": s.guardian_address,
        }

    def get_guardians(self, session):
        return [
            {
                "id": guardian.pk,
                "name": guardian.name,
                "relation": guardian.relation,
                "phone": guardian.phone,
                "email": guardian.email,
                "is_primary": guardian.is_primary,
            }
            for guardian in session.student.guardians.all()
        ]

    def get_fee_summary(self, _session):
        return self.context.get("fee_summary", {})

    def get_health_summary(self, _session):
        return self.context.get("health_summary", {})

    def get_summary(self, _session):
        return self.context.get("summary", {})

    def to_representation(self, instance):
        data = super().to_representation(instance)
        can_academics = self.context.get("can_view_academics", True)
        can_parents = self.context.get("can_view_parents", True)
        can_contact = self.context.get("can_view_contact", True)
        can_fees = self.context.get("can_view_fees", True)
        data["can_view_academics"] = bool(can_academics)
        data["can_view_parents"] = bool(can_parents)
        data["can_view_contact"] = bool(can_contact)
        data["can_view_fees"] = bool(can_fees)
        if not can_academics:
            for key in (
                "courses",
                "admission_class",
                "current_class",
                "division",
                "medium",
                "joined_on",
                "student_status",
                "session_status",
                "pen_no",
                "appar_id",
                "gr_number",
                "previous_school_name",
                "previous_class",
            ):
                data[key] = [] if key == "courses" else ""
            data["summary"] = {}
        if not can_contact:
            for key in (
                "email",
                "phone",
                "emergency_contact_number",
                "current_address",
                "permanent_address",
            ):
                data[key] = ""
        if not can_parents:
            data["parent_details"] = {}
            data["guardians"] = []
        if not can_fees:
            data["fee_summary"] = {}
        return data


class AttendanceRowSerializer(serializers.Serializer):
    id = serializers.IntegerField(source="pk")
    academic_session_id = serializers.IntegerField()
    student_id = serializers.IntegerField()
    student_name = serializers.SerializerMethodField()
    roll_number = serializers.CharField(source="student.roll_number", allow_blank=True)
    batch_id = serializers.IntegerField()
    batch_name = serializers.CharField(source="batch.name")
    date = serializers.DateField(format="%Y-%m-%d")
    status = serializers.CharField()
    note = serializers.CharField()

    def get_student_name(self, record):
        return student_display_name(record.student)


class AttendanceSaveRowSerializer(serializers.Serializer):
    academic_session_id = serializers.IntegerField(required=False)
    student_id = serializers.IntegerField(required=False)
    status = serializers.ChoiceField(choices=Attendance.Status.values)
    note = serializers.CharField(required=False, allow_blank=True, default="")

    def validate(self, attrs):
        if not attrs.get("academic_session_id") and not attrs.get("student_id"):
            raise serializers.ValidationError("academic_session_id is required.")
        return attrs


class AttendanceSaveSerializer(serializers.Serializer):
    class_id = serializers.IntegerField(required=False)
    batch_id = serializers.IntegerField(required=False)
    date = serializers.DateField(required=False, default=date.today)
    rows = AttendanceSaveRowSerializer(many=True, allow_empty=False)

    def validate(self, attrs):
        attrs["batch_id"] = attrs.get("class_id") or attrs.get("batch_id")
        if not attrs["batch_id"]:
            raise serializers.ValidationError({"class_id": "Division is required."})
        return attrs


class HomeworkSerializer(serializers.Serializer):
    id = serializers.IntegerField(source="pk")
    title = serializers.CharField()
    instructions = serializers.CharField()
    batch_id = serializers.IntegerField()
    batch_name = serializers.CharField(source="batch.name")
    course_id = serializers.IntegerField(allow_null=True)
    course_name = serializers.SerializerMethodField()
    subject_id = serializers.IntegerField(allow_null=True)
    subject_name = serializers.SerializerMethodField()
    due_date = serializers.DateField(format="%Y-%m-%d", allow_null=True)
    created_at = serializers.DateTimeField()
    attachment_count = serializers.SerializerMethodField()
    attachments = serializers.SerializerMethodField()

    def get_course_name(self, homework):
        return homework.course.name if homework.course_id else ""

    def get_subject_name(self, homework):
        return homework.subject.name if homework.subject_id else ""

    def get_attachment_count(self, homework):
        return len(homework.attachments.all())

    def get_attachments(self, homework):
        request = self.context.get("request")
        rows = []
        for attachment in homework.attachments.all():
            url = attachment.file.url if attachment.file else ""
            if request and url:
                url = request.build_absolute_uri(url)
            rows.append(
                {
                    "id": attachment.pk,
                    "name": attachment.file.name.rsplit("/", 1)[-1] if attachment.file else "",
                    "url": url,
                }
            )
        return rows


class HomeworkWriteSerializer(serializers.Serializer):
    class_id = serializers.IntegerField(required=False)
    batch_id = serializers.IntegerField(required=False)
    course_id = serializers.IntegerField(required=False, allow_null=True)
    subject_id = serializers.IntegerField(required=False, allow_null=True)
    title = serializers.CharField(required=False, allow_blank=True, default="Homework")
    instructions = serializers.CharField(required=False, allow_blank=True, default="")
    due_date = serializers.DateField(required=False, allow_null=True)

    def validate(self, attrs):
        attrs["batch_id"] = attrs.get("class_id") or attrs.get("batch_id")
        if not attrs["batch_id"]:
            raise serializers.ValidationError({"class_id": "Division is required."})
        return attrs


class HomeworkUpdateSerializer(serializers.Serializer):
    class_id = serializers.IntegerField(required=False)
    batch_id = serializers.IntegerField(required=False)
    course_id = serializers.IntegerField(required=False, allow_null=True)
    subject_id = serializers.IntegerField(required=False, allow_null=True)
    title = serializers.CharField(required=False, allow_blank=True)
    instructions = serializers.CharField(required=False, allow_blank=True)
    due_date = serializers.DateField(required=False, allow_null=True)
    remove_attachment_ids = serializers.ListField(
        child=serializers.IntegerField(),
        required=False,
        allow_empty=True,
    )

    def validate(self, attrs):
        if attrs.get("class_id") and not attrs.get("batch_id"):
            attrs["batch_id"] = attrs["class_id"]
        return attrs


class ExamWriteSerializer(serializers.Serializer):
    batch_id = serializers.IntegerField()
    course_id = serializers.IntegerField(required=False, allow_null=True)
    subject_id = serializers.IntegerField(required=False, allow_null=True)
    title = serializers.CharField(max_length=160)
    exam_date = serializers.DateField()
    duration_minutes = serializers.IntegerField(min_value=1, default=60)
    instructions = serializers.CharField(required=False, allow_blank=True, default="")
    allow_rough_work_uploads = serializers.BooleanField(required=False, default=True)
    is_published = serializers.BooleanField(required=False, default=False)
    show_result_after_submit = serializers.BooleanField(required=False, default=True)


class ExamUpdateSerializer(serializers.Serializer):
    batch_id = serializers.IntegerField(required=False)
    course_id = serializers.IntegerField(required=False, allow_null=True)
    subject_id = serializers.IntegerField(required=False, allow_null=True)
    title = serializers.CharField(required=False, max_length=160)
    exam_date = serializers.DateField(required=False)
    duration_minutes = serializers.IntegerField(required=False, min_value=1)
    instructions = serializers.CharField(required=False, allow_blank=True)
    allow_rough_work_uploads = serializers.BooleanField(required=False)
    is_published = serializers.BooleanField(required=False)
    show_result_after_submit = serializers.BooleanField(required=False)


class NoticeSerializer(serializers.Serializer):
    id = serializers.IntegerField(source="pk")
    title = serializers.CharField()
    message = serializers.CharField()
    category = serializers.CharField()
    priority = serializers.CharField()
    is_read = serializers.SerializerMethodField()
    created_at = serializers.DateTimeField()
    publish_at = serializers.DateTimeField(allow_null=True)
    expires_at = serializers.DateTimeField(allow_null=True)

    def get_is_read(self, notice):
        return notice.pk in self.context.get("read_ids", set())


def _collect_birthday_entries(enrollments, request=None, *, include_photo=False):
    by_student = {}
    for enrollment in enrollments:
        student = enrollment.student
        dob = student.date_of_birth
        if not dob:
            continue
        student_id = enrollment.student_id
        entry = by_student.get(student_id)
        enrollment_courses = list(enrollment.courses.all()) or list(enrollment.batch.courses.all())
        division_label = format_batch_with_class(enrollment.batch, enrollment_courses)
        class_names = [course.name.strip() for course in enrollment_courses if getattr(course, "name", "").strip()]
        if entry is None:
            name = student_display_name(student)
            by_student[student_id] = {
                "student_id": student_id,
                "session_id": enrollment.academic_session_id,
                "name": name,
                "admission_number": enrollment.academic_session.admission_number,
                "roll_number": student.roll_number or "",
                "batch_id": enrollment.batch_id,
                "batch_name": enrollment.batch.name,
                "class_names": list(dict.fromkeys(class_names)),
                "division_labels": [division_label],
                "birth_month": dob.month,
                "birth_day": dob.day,
                "profile_image_url": _student_photo_url(request, student) if include_photo else "",
            }
        else:
            if division_label not in entry["division_labels"]:
                entry["division_labels"].append(division_label)
            for class_name in class_names:
                if class_name not in entry["class_names"]:
                    entry["class_names"].append(class_name)

    entries = list(by_student.values())
    entries.sort(
        key=lambda item: natural_roll_sort_key(
            item["roll_number"],
            item["admission_number"],
            item["name"],
        )
    )
    return entries


def serialize_today_birthdays(enrollments, request=None):
    return [
        {
            "student_id": entry["student_id"],
            "session_id": entry["session_id"],
            "name": entry["name"],
            "admission_number": entry["admission_number"],
            "roll_number": entry["roll_number"],
            "batch_id": entry["batch_id"],
            "batch_name": entry["batch_name"],
            "class_name": ", ".join(entry["class_names"]),
            "division_label": ", ".join(entry["division_labels"]),
            "profile_image_url": entry["profile_image_url"],
        }
        for entry in _collect_birthday_entries(enrollments, request=request, include_photo=True)
    ]


def serialize_birthday_reminders(enrollments):
    return [
        {
            "student_id": entry["student_id"],
            "name": entry["name"],
            "division_label": ", ".join(entry["division_labels"]),
            "roll_number": entry["roll_number"],
            "birth_month": entry["birth_month"],
            "birth_day": entry["birth_day"],
        }
        for entry in _collect_birthday_entries(enrollments, include_photo=False)
    ]


def serialize_today_notices(notices, assigned_batches, read_ids=None):
    assigned_batch_map = {batch.pk: batch for batch in assigned_batches.prefetch_related("courses")}
    assigned_course_map = {
        course.pk: course.name
        for batch in assigned_batch_map.values()
        for course in batch.courses.all()
    }
    read_id_set = read_ids or set()
    items = []
    for notice in notices:
        data = NoticeSerializer(notice, context={"read_ids": read_id_set}).data
        matched_batch_labels = [
            format_batch_with_class(batch)
            for batch in notice.target_batches.all()
            if batch.pk in assigned_batch_map
        ]
        matched_course_names = [
            assigned_course_map[course.pk]
            for course in notice.target_courses.all()
            if course.pk in assigned_course_map
        ]
        if matched_batch_labels:
            target_label = ", ".join(dict.fromkeys(matched_batch_labels))
        elif matched_course_names:
            target_label = ", ".join(dict.fromkeys(matched_course_names))
        else:
            target_label = "Teachers" if notice.audience == "TEACHERS" else "All Classes"
        data["target_label"] = target_label
        data["category_label"] = notice.get_category_display()
        data["priority_label"] = notice.get_priority_display()
        items.append(data)
    return items


class ExamSerializer(serializers.Serializer):
    id = serializers.IntegerField(source="pk")
    title = serializers.CharField()
    batch_id = serializers.IntegerField()
    batch_name = serializers.CharField(source="batch.name")
    course_id = serializers.IntegerField(allow_null=True)
    course_name = serializers.SerializerMethodField()
    subject_id = serializers.IntegerField(allow_null=True)
    subject_name = serializers.SerializerMethodField()
    exam_date = serializers.DateField(format="%Y-%m-%d")
    total_marks = serializers.IntegerField()
    duration_minutes = serializers.IntegerField()
    is_published = serializers.BooleanField()
    show_result_after_submit = serializers.BooleanField()
    instructions = serializers.CharField()
    allow_rough_work_uploads = serializers.BooleanField()
    question_count = serializers.SerializerMethodField()
    submission_count = serializers.SerializerMethodField()
    result_count = serializers.SerializerMethodField()

    def get_course_name(self, exam):
        return exam.course.name if exam.course_id else ""

    def get_subject_name(self, exam):
        return exam.subject.name if exam.subject_id else ""

    def get_question_count(self, exam):
        return getattr(exam, "question_count", exam.questions.count())

    def get_submission_count(self, exam):
        return getattr(exam, "submission_count", exam.attempts.filter(submitted_at__isnull=False).count())

    def get_result_count(self, exam):
        return getattr(exam, "result_count", exam.attempts.filter(submitted_at__isnull=False).count())


class QuestionSerializer(serializers.Serializer):
    id = serializers.IntegerField(source="pk")
    exam_id = serializers.IntegerField()
    exam_title = serializers.CharField(source="exam.title")
    text = serializers.CharField()
    image_url = serializers.SerializerMethodField()
    marks = serializers.IntegerField()
    order = serializers.IntegerField()
    question_type = serializers.SerializerMethodField()
    options = serializers.SerializerMethodField()

    def get_image_url(self, question):
        if not question.image:
            return ""
        request = self.context.get("request")
        url = question.image.url
        return request.build_absolute_uri(url) if request else url

    def get_question_type(self, _question):
        return "MCQ"

    def get_options(self, question):
        return [
            {
                "id": option.pk,
                "text": option.text,
                "is_correct": option.is_correct,
                "order": option.order,
            }
            for option in question.options.all()
        ]


class QuestionOptionWriteSerializer(serializers.Serializer):
    id = serializers.IntegerField(required=False)
    text = serializers.CharField(max_length=500)
    is_correct = serializers.BooleanField(required=False, default=False)
    order = serializers.IntegerField(required=False, min_value=1)


class QuestionWriteSerializer(serializers.Serializer):
    exam_id = serializers.IntegerField(required=False)
    text = serializers.CharField(required=False, allow_blank=True)
    marks = serializers.IntegerField(min_value=1, default=1)
    order = serializers.IntegerField(required=False, min_value=1)
    options = QuestionOptionWriteSerializer(many=True)

    def validate(self, attrs):
        options = attrs.get("options") or []
        if len(options) != 4:
            raise serializers.ValidationError({"options": "Exactly four options are required."})
        if not any(option.get("is_correct") for option in options):
            raise serializers.ValidationError({"options": "At least one option must be correct."})
        return attrs


class QuestionUpdateSerializer(serializers.Serializer):
    exam_id = serializers.IntegerField(required=False)
    text = serializers.CharField(required=False, allow_blank=True)
    marks = serializers.IntegerField(required=False, min_value=1)
    order = serializers.IntegerField(required=False, min_value=1)
    remove_image = serializers.BooleanField(required=False, default=False)
    options = QuestionOptionWriteSerializer(required=False, many=True)

    def validate(self, attrs):
        if "options" in attrs:
            options = attrs.get("options") or []
            if len(options) != 4:
                raise serializers.ValidationError({"options": "Exactly four options are required."})
            if not any(option.get("is_correct") for option in options):
                raise serializers.ValidationError({"options": "At least one option must be correct."})
        return attrs


class AttemptSerializer(serializers.Serializer):
    id = serializers.IntegerField(source="pk")
    exam_id = serializers.IntegerField()
    exam_title = serializers.CharField(source="exam.title")
    student_id = serializers.IntegerField()
    student_name = serializers.SerializerMethodField()
    roll_number = serializers.CharField(source="student.roll_number", allow_blank=True)
    admission_number = serializers.CharField(source="academic_session.admission_number")
    score = serializers.DecimalField(max_digits=7, decimal_places=2, coerce_to_string=False)
    total_marks = serializers.DecimalField(max_digits=7, decimal_places=2, coerce_to_string=False)
    percentage = serializers.SerializerMethodField()
    correct_count = serializers.IntegerField()
    wrong_count = serializers.IntegerField()
    unattempted_count = serializers.IntegerField()
    submitted_at = serializers.DateTimeField(allow_null=True)
    status = serializers.SerializerMethodField()

    def get_student_name(self, attempt):
        return student_display_name(attempt.student)

    def get_percentage(self, attempt):
        return float(teacher_attempt_percentage(attempt))

    def get_status(self, attempt):
        return "submitted" if attempt.is_submitted else "in_progress"


class MessageSerializer(serializers.Serializer):
    recipient_id = serializers.IntegerField(required=False)
    batch_id = serializers.IntegerField(required=False)
    subject = serializers.CharField(required=False, allow_blank=True, default="")
    message = serializers.CharField()


class ClassTestSerializer(serializers.Serializer):
    id = serializers.IntegerField(source="pk")
    title = serializers.CharField()
    academic_year_id = serializers.IntegerField()
    academic_year = serializers.CharField(source="academic_year.name", allow_blank=True)
    course_id = serializers.IntegerField()
    course_name = serializers.CharField(source="course.name")
    batch_id = serializers.IntegerField()
    batch_name = serializers.CharField(source="batch.name")
    division_label = serializers.SerializerMethodField()
    subject_id = serializers.IntegerField(allow_null=True)
    subject_name = serializers.SerializerMethodField()
    teacher_id = serializers.SerializerMethodField()
    teacher_name = serializers.SerializerMethodField()
    test_date = serializers.DateField(format="%Y-%m-%d")
    max_marks = serializers.DecimalField(max_digits=7, decimal_places=2, coerce_to_string=False)
    max_marks_display = serializers.CharField()
    description = serializers.CharField()
    created_at = serializers.DateTimeField()
    total_students = serializers.SerializerMethodField()
    marked_count = serializers.SerializerMethodField()
    present_count = serializers.SerializerMethodField()
    absent_count = serializers.SerializerMethodField()
    pending_count = serializers.SerializerMethodField()
    highest_mark_display = serializers.SerializerMethodField()
    average_mark_display = serializers.SerializerMethodField()
    average_percentage = serializers.SerializerMethodField()
    is_completed = serializers.SerializerMethodField()

    def _stats(self, class_test):
        cache = self.context.setdefault("_stats_cache", {})
        if class_test.pk not in cache:
            sessions_by_pair = self.context.setdefault("_sessions_by_pair", {})
            pair_key = (class_test.course_id, class_test.batch_id)
            if pair_key not in sessions_by_pair:
                sessions_by_pair[pair_key] = get_students_for_class_division(
                    class_test.course,
                    class_test.batch,
                )
            cache[class_test.pk] = compute_class_test_stats(
                class_test,
                student_sessions=sessions_by_pair[pair_key],
            )
        return cache[class_test.pk]

    def get_division_label(self, class_test):
        return class_test.batch.label_with_class

    def get_subject_name(self, class_test):
        return class_test.subject.name if class_test.subject_id else ""

    def get_teacher_id(self, class_test):
        return class_test.teacher_id or class_test.created_by_id

    def get_teacher_name(self, class_test):
        return class_test.teacher_display_name

    def get_total_students(self, class_test):
        return self._stats(class_test)["total_students"]

    def get_marked_count(self, class_test):
        return self._stats(class_test)["marked_count"]

    def get_present_count(self, class_test):
        return self._stats(class_test)["present_count"]

    def get_absent_count(self, class_test):
        return self._stats(class_test)["absent_count"]

    def get_pending_count(self, class_test):
        return self._stats(class_test)["pending_count"]

    def get_highest_mark_display(self, class_test):
        return self._stats(class_test)["highest_mark_display"]

    def get_average_mark_display(self, class_test):
        return self._stats(class_test)["average_mark_display"]

    def get_average_percentage(self, class_test):
        return self._stats(class_test)["average_percentage"]

    def get_is_completed(self, class_test):
        return self._stats(class_test)["is_completed"]


class ClassTestWriteSerializer(serializers.Serializer):
    title = serializers.CharField(max_length=160)
    course_id = serializers.IntegerField()
    batch_id = serializers.IntegerField()
    subject_id = serializers.IntegerField(required=False, allow_null=True)
    teacher_id = serializers.IntegerField(required=False, allow_null=True)
    test_date = serializers.DateField(required=False)
    max_marks = serializers.DecimalField(
        max_digits=7,
        decimal_places=2,
        min_value=Decimal("0.01"),
    )
    description = serializers.CharField(required=False, allow_blank=True, default="")


class ClassTestUpdateSerializer(serializers.Serializer):
    title = serializers.CharField(required=False, max_length=160)
    course_id = serializers.IntegerField(required=False)
    batch_id = serializers.IntegerField(required=False)
    subject_id = serializers.IntegerField(required=False, allow_null=True)
    teacher_id = serializers.IntegerField(required=False, allow_null=True)
    test_date = serializers.DateField(required=False)
    max_marks = serializers.DecimalField(
        required=False,
        max_digits=7,
        decimal_places=2,
        min_value=Decimal("0.01"),
    )
    description = serializers.CharField(required=False, allow_blank=True)


class ClassTestMarkRowWriteSerializer(serializers.Serializer):
    session_id = serializers.IntegerField()
    marks_obtained = serializers.CharField(
        required=False,
        allow_blank=True,
        allow_null=True,
    )
    is_absent = serializers.BooleanField(required=False, default=False)
    remark = serializers.CharField(required=False, allow_blank=True, default="", max_length=255)


class ClassTestMarksSaveSerializer(serializers.Serializer):
    marks = ClassTestMarkRowWriteSerializer(many=True)


def _build_class_test_row(session, request=None, mark=None):
    return {
        "session_id": session.pk,
        "student_id": session.student_id,
        "name": student_display_name(session.student),
        "roll_number": session.student.roll_number or "",
        "admission_number": session.admission_number,
        "profile_image_url": _student_photo_url(request, session.student),
        "marks_obtained": float(mark.marks_obtained) if mark and mark.marks_obtained is not None else None,
        "display_value": mark.display_value if mark else "",
        "raw_mark": (
            "NA"
            if mark and mark.is_absent and mark.marks_obtained is None
            else (format_class_test_number(mark.marks_obtained) if mark and mark.marks_obtained is not None else "")
        ),
        "is_absent": mark.is_absent if mark else False,
        "is_entered": mark is not None,
        "remark": mark.remark if mark else "",
    }


def serialize_class_test_preview_rows(course, batch, request=None):
    sessions = get_students_for_class_division(course, batch)
    return [_build_class_test_row(session, request=request) for session in sessions]


def serialize_class_test_rows(class_test, request=None):
    sessions = get_students_for_class_division(class_test.course, class_test.batch)
    marks_map = {
        mark.academic_session_id: mark
        for mark in class_test.marks.select_related("entered_by").all()
    }
    return [
        _build_class_test_row(session, request=request, mark=marks_map.get(session.pk))
        for session in sessions
    ]
