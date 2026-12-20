from django.contrib.auth.models import User
from django.core.exceptions import ValidationError
from django.db import transaction
from django.db.models.signals import m2m_changed, post_delete, post_save
from django.dispatch import receiver

from accountant.models import FeeInvoice, Payment
from student_parent.models import (
    GuardianProfile,
    StudentAcademicSession,
    StudentEnrollment,
    StudentProfile,
)
from super_admin.models import UserProfile
from teacher.models import Attendance

from .dashboard_cache import invalidate_dashboard_summary
from .lookup_cache import (
    invalidate_academic_years_cache,
    invalidate_lookup_data_cache,
)
from .models import AcademicYear, Batch, Course, Notice
from .student_search import invalidate_student_search_index


def _validate_same_scope(queryset, pk_set, institute_id, academic_year_id=None):
    selected = queryset.filter(pk__in=pk_set)
    if selected.exclude(institute_id=institute_id).exists():
        raise ValidationError("Selected records must belong to the same institute.")
    if academic_year_id is not None and selected.exclude(academic_year_id=academic_year_id).exists():
        raise ValidationError("Selected records must belong to the same academic year.")


def invalidate_session(session):
    if session:
        invalidate_dashboard_summary(session.institute_id, session.academic_year_id)
        invalidate_student_search_index(session.institute_id, session.academic_year_id)


def enrollment_session(enrollment):
    if not enrollment.academic_session_id:
        return None
    return StudentAcademicSession.objects.only("institute_id", "academic_year_id").filter(
        pk=enrollment.academic_session_id
    ).first()


@receiver([post_save, post_delete], sender=StudentAcademicSession)
def invalidate_session_dashboard(sender, instance, **kwargs):
    invalidate_session(instance)


@receiver([post_save, post_delete], sender=StudentEnrollment)
def invalidate_enrollment_dashboard(sender, instance, **kwargs):
    invalidate_session(enrollment_session(instance))


@receiver(m2m_changed, sender=StudentEnrollment.courses.through)
def invalidate_enrollment_courses_dashboard(sender, instance, action, **kwargs):
    if action == "pre_add" and kwargs.get("pk_set"):
        if not instance.academic_session_id:
            raise ValidationError("Enrollment must have an academic session before courses can be assigned.")
        _validate_same_scope(
            Course.objects,
            kwargs["pk_set"],
            instance.academic_session.institute_id,
            instance.academic_session.academic_year_id,
        )
    if action in {"post_add", "post_remove", "post_clear"}:
        invalidate_session(enrollment_session(instance))


@receiver([post_save, post_delete], sender=FeeInvoice)
def invalidate_invoice_dashboard(sender, instance, **kwargs):
    if not instance.institute_id:
        return
    academic_session = getattr(instance, "academic_session", None)
    if academic_session and academic_session.academic_year_id:
        invalidate_dashboard_summary(instance.institute_id, academic_session.academic_year_id)


@receiver([post_save, post_delete], sender=Payment)
def invalidate_payment_dashboard(sender, instance, **kwargs):
    invoice = FeeInvoice.objects.only("institute_id", "academic_session__academic_year_id").select_related(
        "academic_session"
    ).filter(pk=instance.invoice_id).first()
    if invoice and invoice.academic_session:
        invalidate_dashboard_summary(invoice.institute_id, invoice.academic_session.academic_year_id)


@receiver(post_save, sender=Payment)
def enqueue_payment_push_notification(sender, instance, created, **kwargs):
    if not created or instance.status != Payment.Status.ACTIVE:
        return

    def _enqueue():
        from student_parent.notifications import enqueue_fee_paid_notification

        enqueue_fee_paid_notification(instance.pk)

    transaction.on_commit(_enqueue)


@receiver(post_save, sender=Notice)
def enqueue_created_notice_push_notification(sender, instance, created, **kwargs):
    if not created or not instance.is_published or not instance.push_to_app:
        return

    def _enqueue():
        from student_parent.notifications import enqueue_notice_published_notification

        enqueue_notice_published_notification(instance.pk)

    transaction.on_commit(_enqueue)


@receiver([post_save, post_delete], sender=Attendance)
def invalidate_attendance_dashboard(sender, instance, **kwargs):
    invalidate_session(instance.academic_session)


def _invalidate_student_search_for_student(student):
    if not student:
        return
    try:
        sessions = list(
            StudentAcademicSession.objects.filter(student_id=student.pk).values_list(
                "institute_id", "academic_year_id"
            )
        )
    except Exception:
        sessions = []
    if not sessions and getattr(student, "institute_id", None):
        invalidate_student_search_index(student.institute_id, getattr(student, "academic_year_id", None))
        return
    for institute_id, academic_year_id in sessions:
        invalidate_student_search_index(institute_id, academic_year_id)


@receiver([post_save, post_delete], sender=StudentProfile)
def invalidate_student_profile_dashboard(sender, instance, **kwargs):
    try:
        sessions = list(
            instance.academic_sessions.values_list("institute_id", "academic_year_id")
        )
    except Exception:
        return
    if not sessions and instance.institute_id:
        invalidate_student_search_index(instance.institute_id, instance.academic_year_id)
    for institute_id, academic_year_id in sessions:
        invalidate_dashboard_summary(institute_id, academic_year_id)
        invalidate_student_search_index(institute_id, academic_year_id)


@receiver([post_save, post_delete], sender=GuardianProfile)
def invalidate_guardian_student_search(sender, instance, **kwargs):
    if instance.student_id:
        student = StudentProfile.objects.only("pk", "institute_id", "academic_year_id").filter(
            pk=instance.student_id
        ).first()
        _invalidate_student_search_for_student(student)


@receiver(post_save, sender=User)
def invalidate_student_user_search(sender, instance, **kwargs):
    update_fields = kwargs.get("update_fields")
    if update_fields and set(update_fields).issubset({"last_login"}):
        return
    student = StudentProfile.objects.only("pk", "institute_id", "academic_year_id").filter(
        user_id=instance.pk
    ).first()
    _invalidate_student_search_for_student(student)


@receiver([post_save, post_delete], sender=Course)
@receiver([post_save, post_delete], sender=Batch)
def invalidate_academic_setup_dashboard(sender, instance, **kwargs):
    invalidate_dashboard_summary(instance.institute_id, instance.academic_year_id)
    invalidate_lookup_data_cache(instance.institute_id, instance.academic_year_id)
    invalidate_student_search_index(instance.institute_id, instance.academic_year_id)


@receiver([post_save, post_delete], sender=AcademicYear)
def invalidate_academic_year_cache(sender, instance, **kwargs):
    invalidate_academic_years_cache(instance.institute_id)
    invalidate_lookup_data_cache(instance.institute_id, instance.pk)
    invalidate_student_search_index(instance.institute_id, instance.pk)


@receiver(m2m_changed, sender=Batch.courses.through)
def invalidate_batch_courses_dashboard(sender, instance, action, **kwargs):
    if action == "pre_add" and kwargs.get("pk_set"):
        _validate_same_scope(Course.objects, kwargs["pk_set"], instance.institute_id, instance.academic_year_id)
    if action in {"post_add", "post_remove", "post_clear"}:
        invalidate_dashboard_summary(instance.institute_id, instance.academic_year_id)
        invalidate_lookup_data_cache(instance.institute_id, instance.academic_year_id)
        invalidate_student_search_index(instance.institute_id, instance.academic_year_id)


@receiver(m2m_changed, sender=Notice.target_batches.through)
def validate_notice_target_batches(sender, instance, action, **kwargs):
    if action == "pre_add" and kwargs.get("pk_set"):
        _validate_same_scope(Batch.objects, kwargs["pk_set"], instance.institute_id, instance.academic_year_id)


@receiver(m2m_changed, sender=Notice.target_courses.through)
def validate_notice_target_courses(sender, instance, action, **kwargs):
    if action == "pre_add" and kwargs.get("pk_set"):
        _validate_same_scope(Course.objects, kwargs["pk_set"], instance.institute_id, instance.academic_year_id)


@receiver(m2m_changed, sender=Notice.target_students.through)
def validate_notice_target_students(sender, instance, action, **kwargs):
    if action == "pre_add" and kwargs.get("pk_set"):
        _validate_same_scope(StudentProfile.objects, kwargs["pk_set"], instance.institute_id)
        if instance.academic_year_id:
            missing_students = StudentProfile.objects.filter(pk__in=kwargs["pk_set"]).exclude(
                academic_sessions__academic_year_id=instance.academic_year_id,
            )
            if missing_students.exists():
                raise ValidationError("Selected students must belong to the notice academic session.")


@receiver([post_save, post_delete], sender=UserProfile)
def invalidate_staff_dashboard(sender, instance, **kwargs):
    if not instance.institute_id:
        return
    if instance.role == UserProfile.Role.STUDENT_PARENT:
        student = StudentProfile.objects.only("pk", "institute_id", "academic_year_id").filter(
            user_id=instance.user_id
        ).first()
        _invalidate_student_search_for_student(student)
    try:
        academic_year_ids = list(
            AcademicYear.objects.filter(institute_id=instance.institute_id).values_list("pk", flat=True)
        )
    except Exception:
        return
    for academic_year_id in academic_year_ids:
        invalidate_dashboard_summary(instance.institute_id, academic_year_id)
