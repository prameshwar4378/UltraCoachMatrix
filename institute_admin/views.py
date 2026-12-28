from datetime import date, datetime, timedelta
from collections import defaultdict
from copy import deepcopy
from decimal import Decimal
from io import BytesIO
import csv
import json
import random
import re

from django.contrib.auth.models import User
from django.contrib.auth.decorators import login_required
from django.conf import settings
from django.contrib.auth.hashers import make_password
from django.contrib.auth import logout, update_session_auth_hash
from django.contrib.sessions.models import Session
from django.core.exceptions import PermissionDenied, ValidationError
from django.contrib import messages
from django.core.paginator import Paginator
from django.db import IntegrityError, connection, transaction
from django.db.models import Avg, Case, Count, DecimalField, ExpressionWrapper, F, IntegerField, Max, Min, OuterRef, Prefetch, Q, Subquery, Sum, Value, When
from django.db.models.deletion import ProtectedError
from django.db.models.functions import Coalesce, Concat
from django.shortcuts import get_object_or_404, redirect, render
from django.http import HttpResponse, JsonResponse, StreamingHttpResponse
from django.urls import reverse
from django.utils.http import urlencode
from django.template import Context, Template, TemplateSyntaxError
from django.utils.dateparse import parse_date
from django.utils import timezone
from django.views.decorators.http import require_POST
from openpyxl import Workbook, load_workbook
from openpyxl.styles import Alignment, Border, Font, PatternFill, Side
from openpyxl.utils import get_column_letter
from openpyxl.worksheet.datavalidation import DataValidation

from accountant.models import Expense, ExpenseActivity, ExpenseBin, ExpenseDocument, FeeCategory, FeeInvoice, Payment, PaymentActivity
from accountant.fee_receipts import render_payment_receipt_html
from student_parent.models import (
    GuardianProfile,
    StudentBonafideCertificate,
    StudentAcademicSession,
    StudentDocument,
    StudentEnrollment,
    StudentProfile,
    StudentTransferCertificate,
)
from student_parent.notifications import (
    enqueue_fee_paid_notification,
    enqueue_notice_published_notification,
    notify_exam_results_declared,
)
from student_parent.full_name import get_student_full_name
from super_admin.models import Institute, SubscriptionPayment, UserProfile
from permissions import (
    access_denied_response,
    feature_required,
    get_teaching_faculty_user_ids,
    user_active_feature_set,
    user_has_features,
    user_has_institute_panel_access,
    user_is_full_admin,
    user_is_teaching_faculty,
)
from permissions.service import can_actor_manage_target_user
from super_admin.decorators import institute_admin_required
from super_admin.session_security import user_web_sessions
from teacher.models import (
    Attendance,
    Exam,
    ExamAttempt,
    ExamAttemptUpload,
    ExamQuestion,
    ExamQuestionAttempt,
    ExamQuestionOption,
    ExamResult,
    Homework,
    TeacherProfile,
)
from teacher.forms import ExamQuestionForm, ExamQuestionOptionFormSet, TeacherExamForm

from .fee_labels import (
    format_division_with_class,
    format_enrollment_division_with_class,
    format_enrollment_fee_title,
    format_invoice_title_with_class,
)


from .forms import (
    AddStudentFeeForm,
    AcademicYearForm,
    BatchForm,
    build_student_username,
    CourseForm,
    DummyStudentCreateForm,
    ExpenseForm,
    LeadForm,
    FeeCategoryForm,
    generate_student_admission_number,
    generate_student_login_credentials,
    get_academic_year_label,
    get_institute_initials,
    get_last_student_admission_sequence,
    get_or_create_academic_year,
    get_student_admission_prefix,
    resolve_default_academic_year,
    HomeworkForm,
    InstituteProfileForm,
    InstitutePrintTemplateForm,
    InstituteUserForm,
    NoticeForm,
    PaymentUpdateForm,
    PaymentVoidForm,
    ReceiveFeeForm,
    SecurityPasswordChangeForm,
    SupportTicketForm,
    StudentBasicForm,
    StudentBonafideCertificateForm,
    StudentDocumentUploadForm,
    StudentEducationForm,
    StudentEnrollmentForm,
    StudentForm,
    StudentGuardianForm,
    StudentIdCardForm,
    StudentTransferCertificateForm,
    SubjectForm,
    TeacherForm,
    VisitorForm,
)
from .dashboard_cache import (
    get_dashboard_summary,
    invalidate_dashboard_summary,
    set_dashboard_summary,
)
from .attendance_service import bulk_save_attendance
from .background_jobs import enqueue_background_job
from .lookup_cache import (
    get_cached_academic_years,
    get_cached_batch_course_data,
    get_cached_course_batch_data,
    invalidate_academic_years_cache,
)
from .student_search import search_students
from .models import (
    AcademicYear,
    BackgroundJob,
    Batch,
    Course,
    GeneratedReport,
    InstituteGlobalPrintTemplate,
    InstitutePrintTemplate,
    Lead,
    Notice,
    PrintDocumentType,
    Subject,
    SupportTicket,
    Visitor,
)
from UltraCoachMatrix.email_notifications import (
    on_commit_email,
    send_institute_welcome,
    send_payment_confirmation,
    send_payment_update,
    send_bulk_student_welcomes,
    send_student_welcome,
    send_teacher_welcome,
)


def close_popup_response(receipt_url=None):
    receipt_script = ""
    if receipt_url:
        receipt_script = (
            f"window.open({json.dumps(receipt_url)}, "
            "'feeReceiptWindow', "
            "'width=980,height=900,scrollbars=yes,resizable=yes');"
        )
    return HttpResponse(
        """
        <script>
            __RECEIPT_SCRIPT__
            if (window.opener) {
                window.opener.location.reload();
                window.close();
            } else {
                window.location.href = '/institute/';
            }
        </script>
        """.replace("__RECEIPT_SCRIPT__", receipt_script)
    )


def build_payment_receipt_number(payment):
    invoice = payment.invoice
    institute = invoice.institute or invoice.student.institute
    academic_year = invoice.academic_session.academic_year if invoice.academic_session_id else None
    institute_prefix = get_institute_initials(institute)
    year_label = academic_year.name if academic_year else payment.paid_on.strftime("%Y")
    return f"{institute_prefix}-{year_label}-{payment.pk:05d}"


def render_print_document(request, document_type, default_template_name, context):
    institute = get_current_institute(request)
    custom_template = None
    if institute:
        custom_template = (
            InstitutePrintTemplate.objects.filter(
                institute=institute,
                document_type=document_type,
                is_active=True,
            )
            .order_by("-updated_at")
            .first()
        )
        if (
            custom_template
            and custom_template.library_template_id
            and not is_library_template_visible_to_institute(custom_template.library_template, institute)
        ):
            custom_template = None
    if not custom_template:
        return render(request, default_template_name, context)

    try:
        html_file = custom_template.effective_html_file
        if not html_file:
            return render(request, default_template_name, context)
        with html_file.open("rb") as template_file:
            template_source = template_file.read().decode("utf-8-sig")
        rendered_html = Template(template_source).render(
            Context(
                {
                    **context,
                    "request": request,
                    "institute": institute,
                    "print_template": custom_template,
                    "generated_at": context.get("generated_at") or timezone.localtime(),
                }
            )
        )
    except (OSError, UnicodeDecodeError, TemplateSyntaxError) as exc:
        messages.warning(
            request,
            f"Custom {custom_template.get_document_type_display()} template could not be rendered. Default template was used. {exc}",
        )
        return render(request, default_template_name, context)

    return HttpResponse(rendered_html)


def paginate_queryset(request, queryset, per_page=20):
    paginator = Paginator(queryset, per_page)
    page_obj = paginator.get_page(request.GET.get("page"))
    query_params = request.GET.copy()
    query_params.pop("page", None)
    return page_obj, paginator, query_params.urlencode()


@feature_required("admin.settings")
def print_template_list(request):
    institute = get_current_institute(request)
    if not institute:
        messages.error(request, "Select an institute before managing print templates.")
        return redirect("institute_admin:dashboard")
    templates = {}
    for template in InstitutePrintTemplate.objects.filter(institute=institute).select_related("library_template"):
        if template.library_template_id and not is_library_template_visible_to_institute(template.library_template, institute):
            continue
        templates[template.document_type] = template
    library_templates = (
        InstituteGlobalPrintTemplate.objects.filter(is_active=True)
        .filter(Q(is_global=True) | Q(visible_to_institutes=institute))
        .distinct()
        .order_by("document_type", "title")
    )
    library_by_type = defaultdict(list)
    for template in library_templates:
        library_by_type[template.document_type].append(template)
    groups = [
        {
            "document_type": document_type,
            "label": label,
            "selected_template": templates.get(document_type),
            "library_templates": library_by_type.get(document_type, []),
        }
        for document_type, label in PrintDocumentType.choices
    ]
    return render(
        request,
        "institute_admin/print_template_list.html",
        {"groups": groups, "institute": institute},
    )


@feature_required("admin.settings")
def print_template_create(request):
    institute = get_current_institute(request)
    if not institute:
        messages.error(request, "Select an institute before uploading a print template.")
        return redirect("institute_admin:dashboard")
    if request.method == "POST":
        form = InstitutePrintTemplateForm(request.POST, request.FILES)
        if form.is_valid():
            document_type = form.cleaned_data["document_type"]
            template = InstitutePrintTemplate.objects.filter(
                institute=institute,
                document_type=document_type,
            ).first()
            if template is None:
                template = form.save(commit=False)
                template.institute = institute
            else:
                template.title = form.cleaned_data["title"]
                template.html_file = form.cleaned_data["html_file"]
                template.is_active = form.cleaned_data["is_active"]
                template.library_template = None
            template.uploaded_by = request.user
            template.save()
            messages.success(request, "Print template saved successfully.")
            return close_popup_response()
    else:
        form = InstitutePrintTemplateForm(
            initial={"document_type": request.GET.get("type", "")}
        )
    return render(
        request,
        "institute_admin/student_section_form.html",
        {
            "form": form,
            "title": "Upload Print Template",
            "subtitle": "Select TC, Admission Form, or Bonafide, then upload that institute's HTML print template.",
            "button_text": "Save Template",
            "icon": "bi-filetype-html",
        },
    )


@feature_required("admin.settings")
def print_template_update(request, pk):
    institute = get_current_institute(request)
    template = get_object_or_404(InstitutePrintTemplate, pk=pk, institute=institute)
    if request.method == "POST":
        form = InstitutePrintTemplateForm(request.POST, request.FILES, instance=template)
        if form.is_valid():
            updated = form.save(commit=False)
            updated.institute = institute
            updated.uploaded_by = request.user
            updated.save()
            messages.success(request, "Print template updated successfully.")
            return close_popup_response()
    else:
        form = InstitutePrintTemplateForm(instance=template)
    return render(
        request,
        "institute_admin/student_section_form.html",
        {
            "form": form,
            "title": "Update Print Template",
            "subtitle": f"Update the {template.get_document_type_display()} HTML template.",
            "button_text": "Update Template",
            "icon": "bi-filetype-html",
        },
    )


@require_POST
@feature_required("admin.settings")
def print_template_delete(request, pk):
    institute = get_current_institute(request)
    template = get_object_or_404(InstitutePrintTemplate, pk=pk, institute=institute)
    template.delete()
    messages.success(request, "Print template setting cleared. Built-in default template will be used.")
    return redirect("institute_admin:print_template_list")


def is_library_template_visible_to_institute(template, institute):
    if not template or not institute:
        return False
    return template.is_active and (
        template.is_global
        or template.visible_to_institutes.filter(pk=institute.pk).exists()
    )


def _global_template_for_request(request, pk):
    institute = get_current_institute(request)
    return get_object_or_404(
        InstituteGlobalPrintTemplate.objects.filter(is_active=True)
        .filter(Q(is_global=True) | Q(visible_to_institutes=institute))
        .distinct(),
        pk=pk,
    )


@feature_required("admin.settings")
def print_template_library_view(request, pk):
    template = _global_template_for_request(request, pk)
    try:
        with template.html_file.open("rb") as html_file:
            html = html_file.read().decode("utf-8-sig")
    except (OSError, UnicodeDecodeError) as exc:
        return HttpResponse(f"Template could not be opened: {exc}", status=500)
    return HttpResponse(html)


@feature_required("admin.settings")
def print_template_library_download(request, pk):
    template = _global_template_for_request(request, pk)
    try:
        with template.html_file.open("rb") as html_file:
            content = html_file.read()
    except OSError:
        return HttpResponse("Template file not found.", status=404)
    filename = template.html_file.name.rsplit("/", 1)[-1] or "template.html"
    response = HttpResponse(content, content_type="text/html")
    response["Content-Disposition"] = f'attachment; filename="{filename}"'
    return response


@require_POST
@feature_required("admin.settings")
def print_template_set_library(request, pk):
    institute = get_current_institute(request)
    if not institute:
        messages.error(request, "Select an institute before setting a print template.")
        return redirect("institute_admin:print_template_list")
    library_template = _global_template_for_request(request, pk)
    InstitutePrintTemplate.objects.update_or_create(
        institute=institute,
        document_type=library_template.document_type,
        defaults={
            "title": library_template.title,
            "html_file": "",
            "library_template": library_template,
            "is_active": True,
            "uploaded_by": request.user,
        },
    )
    messages.success(
        request,
        f"{library_template.get_document_type_display()} template set for this institute.",
    )
    return redirect("institute_admin:print_template_list")


def get_current_institute(request):
    profile = getattr(request.user, "profile", None)
    if (
        not profile
        or not profile.institute_id
        or not (user_is_full_admin(request.user) or user_has_institute_panel_access(request.user))
    ):
        raise PermissionDenied("Only authorized institute users can access this page.")
    return profile.institute


@login_required
def student_autocomplete(request):
    profile = getattr(request.user, "profile", None)
    has_directory_perm = user_has_features(
        request.user,
        (
            "students.view",
            "students.manage",
            "students.promotion",
            "fees.view",
            "fees.collect",
            "operations.notices_manage",
        ),
    )
    is_teacher_scope = bool(profile and profile.role == UserProfile.Role.TEACHER) or user_is_teaching_faculty(request.user)
    if not profile or not profile.institute_id or (not has_directory_perm and not is_teacher_scope):
        return JsonResponse({"detail": "You are not allowed to search students."}, status=403)

    query = request.GET.get("q", "").strip()
    if len(query) < 2:
        return JsonResponse({"results": [], "pagination": {"more": False}})

    academic_year_id = request.GET.get("academic_year", "").strip()
    if not academic_year_id:
        academic_year_id = request.session.get("academic_year_id")

    batch_id = request.GET.get("batch", "").strip()
    course_id = request.GET.get("course", "").strip()
    status_filter = request.GET.get("status", "").strip()

    allowed_batch_ids = None
    if not has_directory_perm:
        teacher_batches = Batch.objects.filter(institute_id=profile.institute_id, teachers=request.user)
        if academic_year_id:
            teacher_batches = teacher_batches.filter(academic_year_id=academic_year_id)
        allowed_batch_ids = list(teacher_batches.values_list("pk", flat=True))

    search_data = search_students(
        profile.institute_id,
        query=query,
        academic_year_id=academic_year_id,
        batch_id=batch_id,
        course_id=course_id,
        status_filter=status_filter,
        allowed_batch_ids=allowed_batch_ids,
        limit=20,
        min_length=2,
    )
    results = [
        {
            "id": item["id"],
            "text": item["text"],
            "name": item["name"],
            "admission_number": item["admission_number"],
            "meta": item["meta"],
        }
        for item in search_data["items"]
    ]
    response = JsonResponse({"results": results, "pagination": {"more": search_data["has_more"]}})
    response["Cache-Control"] = "private, no-store"
    return response


@login_required
def student_quick_search(request):
    from urllib.parse import quote_plus

    profile = getattr(request.user, "profile", None)
    can_search = user_has_features(
        request.user,
        ("students.view", "students.manage", "students.documents", "students.promotion", "fees.view", "fees.collect"),
    )
    if (
        not profile
        or not profile.institute_id
        or not can_search
        or not (user_is_full_admin(request.user) or user_has_institute_panel_access(request.user))
    ):
        return JsonResponse({"detail": "You are not allowed to search students."}, status=403)

    query = request.GET.get("q", "").strip()
    if len(query) < 2:
        response = JsonResponse(
            {
                "results": [],
                "total_matches": 0,
                "has_more": False,
                "min_length_required": 2,
                "view_all_url": "",
            }
        )
        response["Cache-Control"] = "private, no-store"
        return response

    academic_year_id = request.GET.get("academic_year", "").strip()
    if not academic_year_id:
        academic_year_id = request.session.get("academic_year_id")
    if not academic_year_id:
        active_year = get_current_academic_year(request, profile.institute)
        academic_year_id = active_year.pk if active_year else None

    search_data = search_students(
        profile.institute_id,
        query=query,
        academic_year_id=academic_year_id,
        limit=12,
        min_length=2,
    )

    can_view_dashboard = user_has_features(
        request.user,
        (
            "students.view",
            "students.create",
            "students.edit",
            "students.update",
            "students.delete",
            "students.manage",
            "students.documents",
            "students.documents_view",
            "students.documents_create",
            "students.documents_update",
            "students.documents_delete",
            "students.promotion",
        ),
    )
    can_collect_fee = user_has_features(request.user, ("fees.collect",))

    results = []
    for item in search_data["items"]:
        parts = [p for p in item["name"].split() if p]
        if len(parts) >= 2:
            initials = (parts[0][0] + parts[-1][0]).upper()
        elif parts:
            initials = parts[0][:2].upper()
        else:
            initials = "ST"

        profile_url = (
            reverse("institute_admin:student_dashboard", args=[item["student_id"]])
            if can_view_dashboard
            else ""
        )
        collect_fee_url = (
            reverse("institute_admin:student_receive_fee", args=[item["student_id"]])
            if can_collect_fee
            else ""
        )
        results.append(
            {
                "id": item["student_id"],
                "name": item["name"],
                "initials": initials,
                "admission_number": item["admission_number"],
                "roll_number": item["roll_number"],
                "class_division": item["class_division"],
                "guardian_name": item["guardian_name"],
                "phone": item["phone"],
                "status_label": item["status_label"],
                "is_active": item["is_active"],
                "profile_url": profile_url,
                "collect_fee_url": collect_fee_url,
                "primary_url": profile_url or collect_fee_url,
            }
        )

    view_all_url = (
        f"{reverse('institute_admin:student_list')}?search={quote_plus(query)}"
        if can_view_dashboard
        else ""
    )
    response = JsonResponse(
        {
            "results": results,
            "total_matches": search_data["total_matches"],
            "has_more": search_data["has_more"],
            "view_all_url": view_all_url,
        }
    )
    response["Cache-Control"] = "private, no-store"
    return response


@institute_admin_required
def software_tour(request):
    profile = request.user.profile
    subscription = getattr(profile.institute, "subscription", None)

    if profile.onboarding_completed_at:
        return redirect("institute_admin:dashboard")

    if request.method == "POST":
        profile.onboarding_completed_at = timezone.now()
        profile.save(update_fields=["onboarding_completed_at"])
        messages.success(request, "Setup tour completed. Welcome to UltraCoachMatrix.")
        return redirect("institute_admin:dashboard")

    return render(
        request,
        "institute_admin/software_tour.html",
        {
            "institute": profile.institute,
            "subscription": subscription,
        },
    )


@feature_required("admin.settings")
def institute_profile(request):
    institute = get_current_institute(request)
    form = InstituteProfileForm(request.POST or None, request.FILES or None, instance=institute)

    if request.method == "POST" and form.is_valid():
        form.save()
        messages.success(request, "Institute profile updated successfully.")
        return redirect("institute_profile")

    return render(
        request,
        "institute_admin/institute_profile.html",
        {
            "form": form,
            "institute": institute,
        },
    )


@feature_required(
    "admin.settings",
    "academics.classes_view",
    "academics.classes_create",
    "academics.classes_update",
    "academics.classes_delete",
    "academics.classes",
)
def academic_session_settings(request):
    institute = get_current_institute(request)
    edit_id = request.GET.get("edit", "").strip()
    editing_session = None
    if edit_id:
        editing_session = get_object_or_404(AcademicYear, pk=edit_id, institute=institute)

    form = AcademicYearForm(instance=editing_session, institute=institute)
    if request.method == "POST":
        action = request.POST.get("action", "save")
        session_id = request.POST.get("session_id", "").strip()

        if action == "save":
            instance = None
            if session_id:
                required_session_features = ("admin.settings", "academics.classes_update", "academics.classes")
                if not user_has_features(request.user, required_session_features):
                    return access_denied_response(request, required_session_features)
                instance = get_object_or_404(AcademicYear, pk=session_id, institute=institute)
            else:
                required_session_features = ("admin.settings", "academics.classes_create", "academics.classes")
                if not user_has_features(request.user, required_session_features):
                    return access_denied_response(request, required_session_features)
            form = AcademicYearForm(request.POST, instance=instance, institute=institute)
            if form.is_valid():
                academic_session = form.save(commit=False)
                academic_session.institute = institute
                academic_session.save()
                invalidate_academic_years_cache(institute.pk)
                messages.success(
                    request,
                    f"Academic session {academic_session.name} "
                    f"{'updated' if instance else 'created'} successfully.",
                )
                return redirect("institute_admin:academic_session_settings")
            editing_session = instance

        elif action == "set_current":
            academic_session = get_object_or_404(AcademicYear, pk=session_id, institute=institute)
            request.session["academic_year_id"] = academic_session.pk
            request._selected_academic_year = academic_session
            request._academic_year_context = None
            messages.success(request, f"{academic_session.name} is now your current session.")
            return redirect("institute_admin:academic_session_settings")

        elif action == "toggle_active":
            required_session_features = ("admin.settings", "academics.classes_update", "academics.classes")
            if not user_has_features(request.user, required_session_features):
                return access_denied_response(request, required_session_features)
            academic_session = get_object_or_404(AcademicYear, pk=session_id, institute=institute)
            academic_session.is_active = not academic_session.is_active
            academic_session.save(update_fields=["is_active"])
            messages.success(
                request,
                f"{academic_session.name} marked "
                f"{'active' if academic_session.is_active else 'inactive'}.",
            )
            return redirect("institute_admin:academic_session_settings")

        elif action == "delete":
            required_session_features = ("admin.settings", "academics.classes_delete", "academics.classes")
            if not user_has_features(request.user, required_session_features):
                return access_denied_response(request, required_session_features)
            academic_session = get_object_or_404(AcademicYear, pk=session_id, institute=institute)
            session_name = academic_session.name
            try:
                academic_session.delete()
            except ProtectedError:
                messages.error(
                    request,
                    f"{session_name} cannot be deleted because academic records are linked to it. "
                    "Mark it inactive instead.",
                )
            else:
                if str(request.session.get("academic_year_id", "")) == str(session_id):
                    request.session.pop("academic_year_id", None)
                messages.success(request, f"Academic session {session_name} deleted.")
            return redirect("institute_admin:academic_session_settings")

        else:
            messages.error(request, "Invalid academic session action.")
            return redirect("institute_admin:academic_session_settings")

    academic_sessions = AcademicYear.objects.filter(institute=institute).annotate(
        course_count=Count("courses", distinct=True),
        batch_count=Count("batches", distinct=True),
        student_count=Count("student_sessions", distinct=True),
    )
    return render(
        request,
        "institute_admin/academic_session_settings.html",
        {
            "form": form,
            "editing_session": editing_session,
            "academic_sessions": academic_sessions,
            "institute": institute,
        },
    )


@feature_required("admin.settings")
def subscription_billing(request):
    institute = get_current_institute(request)
    subscription = getattr(institute, "subscription", None)
    payments = SubscriptionPayment.objects.filter(institute=institute)

    days_remaining = None
    if subscription and subscription.ends_on:
        days_remaining = max((subscription.ends_on - timezone.localdate()).days, 0)

    if institute.status not in {institute.Status.ACTIVE, institute.Status.TRIAL}:
        access_status = institute.get_status_display()
    elif subscription and subscription.is_expired:
        access_status = "Expired"
    elif subscription and not subscription.is_active:
        access_status = "Not started"
    else:
        access_status = "Active"

    return render(
        request,
        "institute_admin/subscription_billing.html",
        {
            "institute": institute,
            "subscription": subscription,
            "payments": payments,
            "days_remaining": days_remaining,
            "access_status": access_status,
        },
    )


@feature_required("admin.settings")
def subscription_payment_bill(request, pk):
    institute = get_current_institute(request)
    payment = get_object_or_404(
        SubscriptionPayment,
        pk=pk,
        institute=institute,
    )
    subscription = getattr(institute, "subscription", None)

    return render(
        request,
        "institute_admin/subscription_payment_bill.html",
        {
            "institute": institute,
            "subscription": subscription,
            "payment": payment,
            "bill_number": f"UCM-{payment.paid_on:%Y%m%d}-{payment.pk:06d}",
        },
    )


@institute_admin_required
def security_settings(request):
    institute = get_current_institute(request)
    password_form = SecurityPasswordChangeForm(user=request.user)

    if request.method == "POST":
        action = request.POST.get("action")

        if action == "change_password":
            password_form = SecurityPasswordChangeForm(request.POST, user=request.user)
            if password_form.is_valid():
                password_form.save()
                update_session_auth_hash(request, request.user)
                messages.success(request, "Your password has been changed successfully.")
                return redirect("security_settings")

        elif action == "logout_other_sessions":
            current_session_key = request.session.session_key
            other_session_keys = [
                session["session_key"]
                for session in user_web_sessions(request.user, request.session)
                if session["session_key"] != current_session_key
            ]
            deleted_count = Session.objects.filter(session_key__in=other_session_keys).delete()[0]
            if deleted_count:
                messages.success(request, f"Signed out {deleted_count} other session(s).")
            else:
                messages.info(request, "No other active sessions were found.")
            return redirect("security_settings")

        elif action == "logout_session":
            requested_identifier = request.POST.get("session_identifier", "")
            matching_session = next(
                (
                    session
                    for session in user_web_sessions(request.user, request.session)
                    if session["identifier"] == requested_identifier
                ),
                None,
            )
            if not matching_session:
                messages.error(request, "That session is no longer active.")
            elif matching_session["session_key"] == request.session.session_key:
                messages.warning(request, "Use the main logout option to sign out this device.")
            else:
                Session.objects.filter(session_key=matching_session["session_key"]).delete()
                messages.success(request, "The selected device has been signed out.")
            return redirect("security_settings")

        elif action == "reset_browser_data":
            logout(request)
            response = redirect("school_dashboard")
            response.delete_cookie(settings.SESSION_COOKIE_NAME)
            response.delete_cookie(settings.CSRF_COOKIE_NAME)
            response.delete_cookie("messages")
            return response

        else:
            messages.error(request, "Invalid security action.")
            return redirect("security_settings")

    institute_users = (
        UserProfile.objects.filter(institute=institute)
        .select_related(
            "user",
            "user__student_profile",
            "user__access_profile",
            "user__access_profile__custom_role",
        )
        .order_by("role", "user__username")
    )
    if not user_is_full_admin(request.user):
        institute_users = institute_users.exclude(user__is_superuser=True).exclude(
            user__access_profile__is_master_admin=True
        ).exclude(
            role=UserProfile.Role.INSTITUTE_ADMIN,
            user__access_profile__isnull=True,
        )
    user_counts = institute_users.aggregate(
        active_user_count=Count("pk", filter=Q(user__is_active=True)),
        inactive_user_count=Count("pk", filter=Q(user__is_active=False)),
    )
    active_user_count = user_counts["active_user_count"] or 0
    inactive_user_count = user_counts["inactive_user_count"] or 0
    web_sessions = user_web_sessions(request.user, request.session)
    for web_session in web_sessions:
        web_session["is_current"] = web_session["session_key"] == request.session.session_key
    session_count = len(web_sessions)

    return render(
        request,
        "institute_admin/security_settings.html",
        {
            "institute": institute,
            "password_form": password_form,
            "institute_users": institute_users,
            "active_user_count": active_user_count,
            "inactive_user_count": inactive_user_count,
            "session_count": session_count,
            "web_sessions": web_sessions,
        },
    )


@institute_admin_required
def help_support(request):
    institute = get_current_institute(request)
    ticket_form = SupportTicketForm(request.POST or None)

    if request.method == "POST" and ticket_form.is_valid():
        ticket = ticket_form.save(commit=False)
        ticket.institute = institute
        ticket.created_by = request.user
        ticket.save()
        messages.success(
            request,
            f"Support request #{ticket.pk} submitted successfully.",
        )
        return redirect("help_support")

    tickets = SupportTicket.objects.filter(institute=institute).select_related("created_by")
    open_ticket_count = tickets.filter(
        status__in=[SupportTicket.Status.NEW, SupportTicket.Status.IN_PROGRESS]
    ).count()

    return render(
        request,
        "institute_admin/help_support.html",
        {
            "institute": institute,
            "ticket_form": ticket_form,
            "tickets": tickets[:20],
            "open_ticket_count": open_ticket_count,
        },
    )


def get_current_academic_year(request, institute=None):
    institute = institute or get_current_institute(request)
    if not institute:
        return None

    cached_year = getattr(request, "_selected_academic_year", None)
    if cached_year and cached_year.institute_id == institute.pk:
        return cached_year

    year_id = request.session.get("academic_year_id")
    cached_years = get_cached_academic_years(institute.pk)
    if year_id:
        academic_year = next((year for year in cached_years if str(year.pk) == str(year_id)), None)
        if academic_year:
            request._selected_academic_year = academic_year
            return academic_year
        academic_year = AcademicYear.objects.filter(pk=year_id, institute=institute).first()
        if academic_year:
            request._selected_academic_year = academic_year
            return academic_year
    academic_year = None
    if cached_years:
        today = timezone.localdate()
        date_matches = [
            year
            for year in cached_years
            if year.start_date and year.end_date and year.start_date <= today <= year.end_date
        ]
        if date_matches:
            date_matches.sort(
                key=lambda year: (1 if year.is_active else 0, year.start_date, year.pk),
                reverse=True,
            )
            academic_year = date_matches[0]
    if not academic_year:
        academic_year = resolve_default_academic_year(institute)
    request.session["academic_year_id"] = academic_year.pk
    request._selected_academic_year = academic_year
    return academic_year


def filter_leads_for_academic_year(queryset, academic_year):
    if not academic_year:
        return queryset
    return queryset.filter(
        Q(academic_year=academic_year)
        | Q(academic_year__isnull=True, interested_class__academic_year=academic_year)
        | Q(academic_year__isnull=True, interested_batch__academic_year=academic_year)
    ).distinct()


def filter_visitors_for_academic_year(queryset, academic_year):
    if not academic_year:
        return queryset
    return queryset.filter(
        visit_date__gte=academic_year.start_date,
        visit_date__lte=academic_year.end_date,
    )


def filter_teachers_for_academic_year(queryset, academic_year):
    if not academic_year:
        return queryset
    return queryset.filter(
        Q(user__assigned_batches__academic_year=academic_year)
        | Q(user__assigned_batches__isnull=True)
    ).distinct()


def filter_user_profiles_for_academic_year(queryset, academic_year):
    if not academic_year:
        return queryset
    session_bound_users = (
        Q(
            role=UserProfile.Role.STUDENT_PARENT,
            user__student_profile__academic_sessions__academic_year=academic_year,
        )
        | Q(role=UserProfile.Role.STUDENT_PARENT, user__student_profile__isnull=True)
        | Q(
            role=UserProfile.Role.TEACHER,
            user__assigned_batches__academic_year=academic_year,
        )
        | Q(role=UserProfile.Role.TEACHER, user__assigned_batches__isnull=True)
    )
    always_visible_staff = (
        ~Q(role__in=[UserProfile.Role.STUDENT_PARENT, UserProfile.Role.TEACHER, UserProfile.Role.SUPER_ADMIN])
    )
    return queryset.filter(always_visible_staff | session_bound_users).distinct()


def get_batch_course_data(institute, academic_year=None):
    if not institute:
        return {}
    return get_cached_batch_course_data(
        institute.pk,
        academic_year.pk if academic_year else None,
    )


def get_course_batch_data(institute, academic_year=None):
    if not institute:
        return {}
    return get_cached_course_batch_data(
        institute.pk,
        academic_year.pk if academic_year else None,
    )


LEAD_EXPORT_FIELD_OPTIONS = [
    ("name", "Name"),
    ("mobile_number", "Mobile Number"),
    ("email", "Email"),
    ("status", "Status"),
    ("source", "Source"),
    ("interested_class", "Interested Class"),
    ("interested_batch", "Interested Division"),
    ("follow_up_on", "Follow Up Date"),
    ("message", "Message / Notes"),
    ("created_by", "Created By"),
    ("created_at", "Created Date"),
    ("updated_at", "Updated Date"),
    ("converted_at", "Converted Date"),
]

LEAD_EXPORT_DEFAULT_FIELDS = [
    "name",
    "mobile_number",
    "email",
    "status",
    "interested_class",
    "interested_batch",
    "follow_up_on",
    "created_at",
]


def get_lead_export_field_keys(request):
    allowed_fields = {field for field, _label in LEAD_EXPORT_FIELD_OPTIONS}
    selected_fields = [
        field
        for field in request.GET.getlist("columns")
        if field in allowed_fields
    ]
    return selected_fields or LEAD_EXPORT_DEFAULT_FIELDS


def get_lead_export_value(lead, field):
    if field == "name":
        return lead.full_name
    if field == "mobile_number":
        return lead.mobile_number
    if field == "email":
        return lead.email
    if field == "status":
        return lead.get_status_display()
    if field == "source":
        return lead.get_source_display()
    if field == "interested_class":
        return lead.interested_class.name if lead.interested_class else ""
    if field == "interested_batch":
        return lead.interested_batch.name if lead.interested_batch else ""
    if field == "follow_up_on":
        return lead.follow_up_on.strftime("%Y-%m-%d") if lead.follow_up_on else ""
    if field == "message":
        return lead.message
    if field == "created_by":
        if not lead.created_by:
            return ""
        return lead.created_by.get_full_name() or lead.created_by.username
    if field == "created_at":
        return timezone.localtime(lead.created_at).strftime("%Y-%m-%d %H:%M") if lead.created_at else ""
    if field == "updated_at":
        return timezone.localtime(lead.updated_at).strftime("%Y-%m-%d %H:%M") if lead.updated_at else ""
    if field == "converted_at":
        return timezone.localtime(lead.converted_at).strftime("%Y-%m-%d %H:%M") if lead.converted_at else ""
    return ""


@feature_required("operations.front_office_view", "operations.front_office_create", "operations.front_office_edit", "operations.front_office_update", "operations.front_office_delete", "operations.front_office_export", "operations.front_office_manage")
def lead_list(request):
    institute = get_current_institute(request)
    academic_year = get_current_academic_year(request, institute)
    leads = Lead.objects.select_related(
        "interested_class",
        "interested_batch",
        "created_by",
    )
    if institute:
        leads = leads.filter(institute=institute)
    leads = filter_leads_for_academic_year(leads, academic_year)

    search_query = request.GET.get("search", "").strip()
    status_filter = request.GET.get("status", "").strip()

    if search_query:
        leads = leads.filter(
            Q(first_name__icontains=search_query)
            | Q(last_name__icontains=search_query)
            | Q(mobile_number__icontains=search_query)
            | Q(email__icontains=search_query)
            | Q(interested_class__name__icontains=search_query)
            | Q(interested_batch__name__icontains=search_query)
        )
    if status_filter in Lead.Status.values:
        leads = leads.filter(status=status_filter)

    base_queryset = filter_leads_for_academic_year(
        Lead.objects.filter(institute=institute),
        academic_year,
    )
    paginator = Paginator(leads, 20)
    page_obj = paginator.get_page(request.GET.get("page"))
    return render(
        request,
        "institute_admin/lead_list.html",
        {
            "leads": page_obj.object_list,
            "page_obj": page_obj,
            "search_query": search_query,
            "status_filter": status_filter,
            "status_choices": Lead.Status.choices,
            "lead_export_field_options": LEAD_EXPORT_FIELD_OPTIONS,
            "lead_export_default_fields": LEAD_EXPORT_DEFAULT_FIELDS,
            "total_leads": base_queryset.count(),
            "new_leads": base_queryset.filter(status=Lead.Status.NEW).count(),
            "follow_up_leads": base_queryset.filter(status=Lead.Status.FOLLOW_UP).count(),
            "converted_leads": base_queryset.filter(status=Lead.Status.CONVERTED).count(),
        },
    )


@feature_required("operations.front_office_export", "operations.front_office_view", "operations.front_office_manage")
def lead_export(request):
    institute = get_current_institute(request)
    academic_year = get_current_academic_year(request, institute)
    leads = Lead.objects.select_related(
        "interested_class",
        "interested_batch",
        "created_by",
    )
    if institute:
        leads = leads.filter(institute=institute)
    else:
        leads = leads.none()
    leads = filter_leads_for_academic_year(leads, academic_year)

    status_filter = request.GET.get("status", "").strip()
    start_date = parse_date(request.GET.get("start_date", "").strip())
    end_date = parse_date(request.GET.get("end_date", "").strip())

    if status_filter in Lead.Status.values:
        leads = leads.filter(status=status_filter)
    if start_date:
        leads = leads.filter(created_at__date__gte=start_date)
    if end_date:
        leads = leads.filter(created_at__date__lte=end_date)

    selected_fields = get_lead_export_field_keys(request)
    field_labels = dict(LEAD_EXPORT_FIELD_OPTIONS)
    columns = [field_labels[field] for field in selected_fields]

    response = HttpResponse(content_type="text/csv; charset=utf-8")
    stamp = timezone.localtime().strftime("%Y%m%d_%H%M")
    response["Content-Disposition"] = f'attachment; filename="lead_export_{stamp}.csv"'
    response.write("\ufeff")

    writer = csv.writer(response)
    writer.writerow(columns)
    for lead in leads.order_by("-created_at"):
        writer.writerow([get_lead_export_value(lead, field) for field in selected_fields])

    return response


@feature_required("operations.front_office_create", "operations.front_office_manage")
def lead_create(request):
    institute = get_current_institute(request)
    academic_year = get_current_academic_year(request, institute)
    if request.method == "POST":
        form = LeadForm(
            request.POST,
            institute=institute,
            academic_year=academic_year,
        )
        if form.is_valid():
            lead = form.save(commit=False)
            lead.institute = institute
            lead.academic_year = academic_year
            lead.created_by = request.user
            lead.save()
            messages.success(request, "Lead created successfully.")
            return close_popup_response()
    else:
        form = LeadForm(institute=institute, academic_year=academic_year)

    return render(
        request,
        "institute_admin/lead_form.html",
        {
            "form": form,
            "title": "Create Lead",
            "button_text": "Save Lead",
            "course_batch_data": get_course_batch_data(institute, academic_year),
        },
    )


@feature_required("operations.front_office_edit", "operations.front_office_update", "operations.front_office_manage")
def lead_update(request, pk):
    institute = get_current_institute(request)
    academic_year = get_current_academic_year(request, institute)
    lead = get_object_or_404(Lead, pk=pk, institute=institute)

    if request.method == "POST":
        form = LeadForm(
            request.POST,
            instance=lead,
            institute=institute,
            academic_year=academic_year,
        )
        if form.is_valid():
            lead = form.save(commit=False)
            if not lead.academic_year_id:
                lead.academic_year = academic_year
            lead.save()
            messages.success(request, "Lead updated successfully.")
            return close_popup_response()
    else:
        form = LeadForm(
            instance=lead,
            institute=institute,
            academic_year=academic_year,
        )

    return render(
        request,
        "institute_admin/lead_form.html",
        {
            "form": form,
            "title": "Edit Lead",
            "button_text": "Update Lead",
            "course_batch_data": get_course_batch_data(institute, academic_year),
        },
    )


@feature_required("operations.front_office_delete", "operations.front_office_manage")
@require_POST
def lead_delete(request, pk):
    institute = get_current_institute(request)
    lead = get_object_or_404(Lead, pk=pk, institute=institute)
    lead.delete()
    messages.success(request, "Lead deleted successfully.")
    return redirect("institute_admin:lead_list")


EXPENSE_EXPORT_FIELD_OPTIONS = [
    ("title", "Title"),
    ("amount", "Amount"),
    ("spent_on", "Spent Date"),
    ("note", "Note"),
    ("recorded_by", "Recorded By"),
    ("media_links", "Media Links"),
]

EXPENSE_EXPORT_DEFAULT_FIELDS = ["title", "amount", "spent_on", "recorded_by"]


def get_expense_export_field_keys(request):
    allowed = {field for field, _ in EXPENSE_EXPORT_FIELD_OPTIONS}
    selected = [field for field in request.GET.getlist("columns") if field in allowed]
    return selected or EXPENSE_EXPORT_DEFAULT_FIELDS


def get_expense_media_links(expense, request):
    links = []
    for document in expense.documents.all():
        if document.file:
            links.append(request.build_absolute_uri(document.file.url))
    return " | ".join(links)


def get_expense_export_value(expense, field, request=None):
    if field == "title":
        return expense.title
    if field == "amount":
        return expense.amount
    if field == "spent_on":
        return expense.spent_on.strftime("%Y-%m-%d") if expense.spent_on else ""
    if field == "note":
        return expense.note
    if field == "recorded_by":
        if not expense.recorded_by:
            return ""
        return expense.recorded_by.get_full_name() or expense.recorded_by.username
    if field == "media_links":
        return get_expense_media_links(expense, request) if request else ""
    return ""


def save_expense_documents(expense, uploaded_files):
    for uploaded_file in uploaded_files or []:
        if uploaded_file:
            ExpenseDocument.objects.create(expense=expense, file=uploaded_file)


def expense_activity_snapshot(expense):
    recorded_by = expense.recorded_by
    academic_year = expense.academic_year
    return {
        "id": expense.pk,
        "title": expense.title,
        "amount": str(expense.amount),
        "spent_on": expense.spent_on.isoformat() if expense.spent_on else None,
        "note": expense.note,
        "recorded_by": {
            "id": recorded_by.pk if recorded_by else None,
            "username": recorded_by.username if recorded_by else "",
            "name": recorded_by.get_full_name() if recorded_by else "",
        },
        "academic_year": {
            "id": academic_year.pk if academic_year else None,
            "name": academic_year.name if academic_year else "",
        },
    }


def create_expense_bin_record(expense, deleted_by, snapshot):
    return ExpenseBin.objects.create(
        institute=expense.institute,
        academic_year=expense.academic_year,
        original_expense_id=expense.pk,
        title=expense.title,
        amount=expense.amount,
        spent_on=expense.spent_on,
        recorded_by=expense.recorded_by,
        deleted_by=deleted_by,
        note=expense.note,
        snapshot=snapshot,
    )


def record_expense_activity(expense, action, performed_by, *, old_snapshot=None, expense_bin=None, note=""):
    new_snapshot = expense_activity_snapshot(expense)
    old_snapshot = old_snapshot or {}
    ExpenseActivity.objects.create(
        expense=expense,
        expense_bin=expense_bin,
        institute=expense.institute,
        academic_year=expense.academic_year,
        action=action,
        performed_by=performed_by,
        old_title=old_snapshot.get("title", ""),
        new_title=new_snapshot.get("title", ""),
        old_amount=old_snapshot.get("amount"),
        new_amount=expense.amount,
        old_spent_on=old_snapshot.get("spent_on"),
        new_spent_on=expense.spent_on,
        old_note=old_snapshot.get("note", ""),
        new_note=expense.note,
        snapshot={
            "old": old_snapshot,
            "new": new_snapshot,
        },
        note=note,
    )


def filter_payments_for_academic_year(queryset, academic_year):
    if not academic_year:
        return queryset
    return queryset.filter(invoice__academic_session__academic_year=academic_year)


@feature_required("fees.expense_view", "fees.expense_create", "fees.expense_edit", "fees.expense_delete", "fees.view", "fees.collect")
def expense_list(request):
    institute = get_current_institute(request)
    academic_year = get_current_academic_year(request, institute)
    expenses = Expense.objects.select_related("recorded_by").prefetch_related("documents")
    if institute:
        expenses = expenses.filter(institute=institute)
    else:
        expenses = expenses.none()
    if academic_year:
        expenses = expenses.filter(academic_year=academic_year)

    search_query = request.GET.get("search", "").strip()
    start_date_value = request.GET.get("start_date", "").strip()
    end_date_value = request.GET.get("end_date", "").strip()
    start_date = parse_date(start_date_value)
    end_date = parse_date(end_date_value)

    if search_query:
        expenses = expenses.filter(
            Q(title__icontains=search_query)
            | Q(note__icontains=search_query)
            | Q(recorded_by__username__icontains=search_query)
            | Q(recorded_by__first_name__icontains=search_query)
            | Q(recorded_by__last_name__icontains=search_query)
        )
    if start_date:
        expenses = expenses.filter(spent_on__gte=start_date)
    if end_date:
        expenses = expenses.filter(spent_on__lte=end_date)

    base_queryset = Expense.objects.filter(institute=institute) if institute else Expense.objects.none()
    if academic_year:
        base_queryset = base_queryset.filter(academic_year=academic_year)
    today = timezone.localdate()
    month_start = today.replace(day=1)
    filtered_total = expenses.aggregate(total=Coalesce(Sum("amount"), Decimal("0")))["total"]
    paginator = Paginator(expenses, 20)
    page_obj = paginator.get_page(request.GET.get("page"))

    return render(
        request,
        "institute_admin/expense_list.html",
        {
            "expenses": page_obj.object_list,
            "page_obj": page_obj,
            "search_query": search_query,
            "start_date": start_date_value,
            "end_date": end_date_value,
            "expense_export_field_options": EXPENSE_EXPORT_FIELD_OPTIONS,
            "expense_export_default_fields": EXPENSE_EXPORT_DEFAULT_FIELDS,
            "total_expenses": base_queryset.count(),
            "total_amount": base_queryset.aggregate(total=Coalesce(Sum("amount"), Decimal("0")))["total"],
            "month_amount": base_queryset.filter(spent_on__gte=month_start).aggregate(
                total=Coalesce(Sum("amount"), Decimal("0"))
            )["total"],
            "filtered_amount": filtered_total,
        },
    )


@feature_required("fees.expense_view", "fees.expense_delete", "fees.view", "fees.cancel_refund")
def expense_bin_list(request):
    institute = get_current_institute(request)
    academic_year = get_current_academic_year(request, institute)
    bin_records = ExpenseBin.objects.select_related(
        "recorded_by",
        "deleted_by",
        "academic_year",
    ).filter(institute=institute)
    if academic_year:
        bin_records = bin_records.filter(academic_year=academic_year)

    search_query = request.GET.get("search", "").strip()
    if search_query:
        bin_records = bin_records.filter(
            Q(title__icontains=search_query)
            | Q(note__icontains=search_query)
            | Q(recorded_by__username__icontains=search_query)
            | Q(recorded_by__first_name__icontains=search_query)
            | Q(recorded_by__last_name__icontains=search_query)
            | Q(deleted_by__username__icontains=search_query)
            | Q(deleted_by__first_name__icontains=search_query)
            | Q(deleted_by__last_name__icontains=search_query)
        )

    page_obj, paginator, pagination_query = paginate_queryset(request, bin_records, per_page=20)
    profile = getattr(request.user, "profile", None)
    return render(
        request,
        "institute_admin/expense_bin_list.html",
        {
            "bin_records": page_obj.object_list,
            "page_obj": page_obj,
            "paginator": paginator,
            "pagination_query": pagination_query,
            "pagination_label": "deleted expenses",
            "search_query": search_query,
            "can_delete_bin_records": bool(user_has_features(request.user, ("fees.expense_delete", "fees.cancel_refund"))),
        },
    )


@feature_required("fees.expense_view", "reports.export", "fees.view", "fees.collect")
def expense_export(request):
    institute = get_current_institute(request)
    academic_year = get_current_academic_year(request, institute)
    expenses = Expense.objects.select_related("recorded_by").prefetch_related("documents")
    if institute:
        expenses = expenses.filter(institute=institute)
    else:
        expenses = expenses.none()
    if academic_year:
        expenses = expenses.filter(academic_year=academic_year)

    search_query = request.GET.get("search", "").strip()
    start_date = parse_date(request.GET.get("start_date", "").strip())
    end_date = parse_date(request.GET.get("end_date", "").strip())

    if search_query:
        expenses = expenses.filter(
            Q(title__icontains=search_query)
            | Q(note__icontains=search_query)
            | Q(recorded_by__username__icontains=search_query)
            | Q(recorded_by__first_name__icontains=search_query)
            | Q(recorded_by__last_name__icontains=search_query)
        )
    if start_date:
        expenses = expenses.filter(spent_on__gte=start_date)
    if end_date:
        expenses = expenses.filter(spent_on__lte=end_date)

    selected_fields = get_expense_export_field_keys(request)
    field_labels = dict(EXPENSE_EXPORT_FIELD_OPTIONS)
    response = HttpResponse(content_type="text/csv; charset=utf-8")
    stamp = timezone.localtime().strftime("%Y%m%d_%H%M")
    response["Content-Disposition"] = f'attachment; filename="expense_export_{stamp}.csv"'
    response.write("\ufeff")

    writer = csv.writer(response)
    writer.writerow([field_labels[field] for field in selected_fields])
    for expense in expenses.order_by("-spent_on", "-pk"):
        writer.writerow([get_expense_export_value(expense, field, request) for field in selected_fields])
    return response


@feature_required("fees.expense_create", "fees.collect")
def expense_create(request):
    institute = get_current_institute(request)
    academic_year = get_current_academic_year(request, institute)
    if request.method == "POST":
        form = ExpenseForm(request.POST, request.FILES, institute=institute, academic_year=academic_year)
        if form.is_valid():
            expense = form.save(commit=False)
            expense.institute = institute
            expense.academic_year = academic_year
            expense.recorded_by = request.user
            expense.save()
            save_expense_documents(expense, form.cleaned_data.get("files"))
            record_expense_activity(
                expense,
                ExpenseActivity.Action.CREATED,
                request.user,
                note="Expense created.",
            )
            messages.success(request, "Expense created successfully.")
            return close_popup_response()
    else:
        form = ExpenseForm(institute=institute, academic_year=academic_year)

    return render(
        request,
        "institute_admin/expense_form.html",
        {"form": form, "title": "Create Expense", "button_text": "Save Expense"},
    )


@feature_required("fees.expense_edit", "fees.collect")
def expense_update(request, pk):
    institute = get_current_institute(request)
    academic_year = get_current_academic_year(request, institute)
    expense = get_object_or_404(
        Expense.objects.prefetch_related("documents"),
        pk=pk,
        institute=institute,
        academic_year=academic_year,
    )
    if request.method == "POST":
        old_snapshot = expense_activity_snapshot(expense)
        form = ExpenseForm(
            request.POST,
            request.FILES,
            institute=institute,
            academic_year=expense.academic_year,
            instance=expense,
        )
        if form.is_valid():
            expense = form.save()
            save_expense_documents(expense, form.cleaned_data.get("files"))
            record_expense_activity(
                expense,
                ExpenseActivity.Action.UPDATED,
                request.user,
                old_snapshot=old_snapshot,
                note="Expense updated.",
            )
            messages.success(request, "Expense updated successfully.")
            return close_popup_response()
    else:
        form = ExpenseForm(institute=institute, academic_year=expense.academic_year, instance=expense)

    return render(
        request,
        "institute_admin/expense_form.html",
        {
            "form": form,
            "title": "Edit Expense",
            "button_text": "Update Expense",
            "expense": expense,
        },
    )


@feature_required("fees.expense_delete", "fees.cancel_refund")
@require_POST
def expense_delete(request, pk):
    institute = get_current_institute(request)
    academic_year = get_current_academic_year(request, institute)
    expense = get_object_or_404(Expense, pk=pk, institute=institute, academic_year=academic_year)
    old_snapshot = expense_activity_snapshot(expense)
    expense_bin = create_expense_bin_record(expense, request.user, old_snapshot)
    record_expense_activity(
        expense,
        ExpenseActivity.Action.DELETED,
        request.user,
        old_snapshot=old_snapshot,
        expense_bin=expense_bin,
        note="Expense moved to activity bin.",
    )
    expense.delete()
    messages.success(request, "Expense deleted successfully.")
    return redirect("institute_admin:expense_list")


@feature_required("fees.expense_delete", "fees.cancel_refund")
@require_POST
def expense_bin_delete(request, pk):
    institute = get_current_institute(request)
    academic_year = get_current_academic_year(request, institute)
    bin_record = get_object_or_404(ExpenseBin, pk=pk, institute=institute)
    if academic_year:
        bin_record = get_object_or_404(ExpenseBin, pk=pk, institute=institute, academic_year=academic_year)
    if not bin_record.can_be_deleted_by(request.user):
        raise PermissionDenied("Only institute admins can delete expense bin records.")
    bin_record.delete_permanently(request.user)
    messages.success(request, "Expense bin record deleted permanently.")
    return redirect("institute_admin:expense_bin_list")


@feature_required("fees.expense_edit", "fees.expense_delete", "fees.cancel_refund")
@require_POST
def expense_document_delete(request, pk):
    institute = get_current_institute(request)
    academic_year = get_current_academic_year(request, institute)
    document = get_object_or_404(
        ExpenseDocument.objects.select_related("expense"),
        pk=pk,
        expense__institute=institute,
        expense__academic_year=academic_year,
    )
    if document.file:
        document.file.delete(save=False)
    document.delete()
    messages.success(request, "Expense document deleted successfully.")
    return close_popup_response()


def get_profit_loss_filter_state(request, institute):
    today = timezone.localdate()
    academic_year_param = request.GET.get("academic_year")
    academic_year_id = (academic_year_param or "").strip()
    month_value = (request.GET.get("month") or "").strip()
    start_date_value = (request.GET.get("start_date") or "").strip()
    end_date_value = (request.GET.get("end_date") or "").strip()
    course_id = (request.GET.get("course") or "").strip()
    batch_id = (request.GET.get("batch") or "").strip()

    start_date = parse_date(start_date_value)
    end_date = parse_date(end_date_value)
    selected_month = None
    try:
        selected_month = int(month_value) if month_value else None
    except ValueError:
        selected_month = None

    academic_year_queryset = AcademicYear.objects.filter(institute=institute).order_by("-start_date", "-pk")
    if academic_year_param is None:
        selected_academic_year = get_current_academic_year(request, institute)
    elif academic_year_id:
        selected_academic_year = academic_year_queryset.filter(pk=academic_year_id).first()
        if not selected_academic_year:
            selected_academic_year = get_current_academic_year(request, institute)
    else:
        selected_academic_year = get_current_academic_year(request, institute)

    if selected_month and 1 <= selected_month <= 12:
        if selected_academic_year:
            selected_year = (
                selected_academic_year.start_date.year
                if selected_month >= selected_academic_year.start_date.month
                else selected_academic_year.end_date.year
            )
        else:
            selected_year = today.year
        start_date = date(selected_year, selected_month, 1)
        if selected_month == 12:
            end_date = date(selected_year, 12, 31)
        else:
            end_date = date(selected_year, selected_month + 1, 1) - timedelta(days=1)
        if selected_academic_year:
            start_date = max(start_date, selected_academic_year.start_date)
            end_date = min(end_date, selected_academic_year.end_date)
    elif not start_date and not end_date:
        if selected_academic_year:
            start_date = selected_academic_year.start_date
            end_date = selected_academic_year.end_date
        else:
            start_date = today.replace(day=1)
            next_month = date(today.year + (1 if today.month == 12 else 0), 1 if today.month == 12 else today.month + 1, 1)
            end_date = next_month - timedelta(days=1)

    if start_date and end_date and start_date > end_date:
        start_date, end_date = end_date, start_date

    course = None
    batch = None
    if course_id:
        course = Course.objects.filter(institute=institute, academic_year=selected_academic_year, pk=course_id).first()
    if batch_id:
        batch = Batch.objects.filter(institute=institute, academic_year=selected_academic_year, pk=batch_id).first()

    return {
        "start_date": start_date,
        "end_date": end_date,
        "start_date_value": start_date.isoformat() if start_date else "",
        "end_date_value": end_date.isoformat() if end_date else "",
        "academic_year": selected_academic_year,
        "academic_year_id": str(selected_academic_year.pk) if selected_academic_year else "",
        "month": str(selected_month or ""),
        "course": course,
        "batch": batch,
        "course_id": str(course.pk) if course else "",
        "batch_id": str(batch.pk) if batch else "",
    }


def build_profit_loss_report(request, institute):
    filters = get_profit_loss_filter_state(request, institute)
    academic_year = filters["academic_year"]
    payments = Payment.objects.select_related(
        "invoice",
        "invoice__student",
        "invoice__academic_session",
        "invoice__batch",
        "invoice__course",
        "invoice__enrollment",
        "invoice__enrollment__batch",
    ).prefetch_related(
        "invoice__batch__courses",
        "invoice__enrollment__courses",
        "invoice__enrollment__batch__courses",
    ).filter(
        status=Payment.Status.ACTIVE,
        invoice__institute=institute,
    ).exclude(invoice__status=FeeInvoice.Status.CANCELLED)
    payments = filter_payments_for_academic_year(payments, academic_year)
    expenses = Expense.objects.select_related("recorded_by").filter(institute=institute)
    if academic_year:
        expenses = expenses.filter(academic_year=academic_year)

    if filters["start_date"]:
        payments = payments.filter(paid_on__gte=filters["start_date"])
        expenses = expenses.filter(spent_on__gte=filters["start_date"])
    if filters["end_date"]:
        payments = payments.filter(paid_on__lte=filters["end_date"])
        expenses = expenses.filter(spent_on__lte=filters["end_date"])
    if filters["course"]:
        payments = payments.filter(
            Q(invoice__course=filters["course"])
            | Q(invoice__enrollment__courses=filters["course"])
            | Q(invoice__batch__courses=filters["course"])
            | Q(
                invoice__academic_session__enrollments__courses=filters["course"],
                invoice__academic_session__enrollments__status=StudentEnrollment.Status.ACTIVE,
            )
        ).distinct()
    if filters["batch"]:
        payments = payments.filter(
            Q(invoice__batch=filters["batch"])
            | Q(invoice__enrollment__batch=filters["batch"])
            | Q(
                invoice__academic_session__enrollments__batch=filters["batch"],
                invoice__academic_session__enrollments__status=StudentEnrollment.Status.ACTIVE,
            )
        ).distinct()

    collection_total = payments.aggregate(total=Coalesce(Sum("amount"), Decimal("0.00")))["total"]
    expense_total = expenses.aggregate(total=Coalesce(Sum("amount"), Decimal("0.00")))["total"]
    net_profit = collection_total - expense_total

    export_collection_rows = list(payments.order_by("-paid_on", "-pk"))
    export_expense_rows = list(expenses.order_by("-spent_on", "-pk"))
    collection_count = len(export_collection_rows)
    expense_count = len(export_expense_rows)
    method_labels = dict(Payment.Method.choices)

    payment_method_groups = defaultdict(lambda: {"amount": Decimal("0.00"), "count": 0})
    monthly_groups = defaultdict(lambda: {"collection": Decimal("0.00"), "expense": Decimal("0.00")})
    expense_groups = defaultdict(lambda: {"amount": Decimal("0.00"), "count": 0})
    daily_collection_groups = defaultdict(lambda: {"amount": Decimal("0.00"), "count": 0})
    daily_expense_groups = defaultdict(lambda: {"amount": Decimal("0.00"), "count": 0})

    for payment in export_collection_rows:
        method_label = method_labels.get(payment.method, payment.method)
        payment_method_groups[method_label]["amount"] += payment.amount
        payment_method_groups[method_label]["count"] += 1
        month_key = payment.paid_on.replace(day=1)
        monthly_groups[month_key]["collection"] += payment.amount
        daily_collection_groups[payment.paid_on]["amount"] += payment.amount
        daily_collection_groups[payment.paid_on]["count"] += 1

    for expense in export_expense_rows:
        month_key = expense.spent_on.replace(day=1)
        monthly_groups[month_key]["expense"] += expense.amount
        expense_groups[expense.title]["amount"] += expense.amount
        expense_groups[expense.title]["count"] += 1
        daily_expense_groups[expense.spent_on]["amount"] += expense.amount
        daily_expense_groups[expense.spent_on]["count"] += 1

    payment_method_rows = []
    for label, data in sorted(payment_method_groups.items(), key=lambda item: (-item[1]["amount"], item[0])):
        payment_method_rows.append(
            {
                "label": label,
                "amount": data["amount"],
                "count": data["count"],
                "percent": round((data["amount"] / collection_total) * 100, 1) if collection_total else 0,
            }
        )

    max_month_amount = max(
        [
            amount
            for data in monthly_groups.values()
            for amount in (data["collection"], data["expense"])
        ],
        default=Decimal("0.00"),
    )
    raw_monthly_finance_rows = []
    for month_date in sorted(monthly_groups):
        data = monthly_groups[month_date]
        net_amount = data["collection"] - data["expense"]
        raw_monthly_finance_rows.append(
            {
                "label": month_date.strftime("%b %Y"),
                "collection": data["collection"],
                "expense": data["expense"],
                "net": net_amount,
                "is_profit": net_amount >= 0,
                "collection_percent": round((data["collection"] / max_month_amount) * 100, 1) if max_month_amount else 0,
                "expense_percent": round((data["expense"] / max_month_amount) * 100, 1) if max_month_amount else 0,
            }
        )
    max_abs_monthly_net = max((abs(row["net"]) for row in raw_monthly_finance_rows), default=Decimal("0.00"))
    monthly_finance_rows = []
    for row in raw_monthly_finance_rows:
        row["net_percent"] = round((abs(row["net"]) / max_abs_monthly_net) * 100, 1) if max_abs_monthly_net else 0
        monthly_finance_rows.append(row)

    expense_summary_rows = [
        {
            "label": label,
            "amount": data["amount"],
            "count": data["count"],
            "percent": round((data["amount"] / expense_total) * 100, 1) if expense_total else 0,
        }
        for label, data in sorted(expense_groups.items(), key=lambda item: (-item[1]["amount"], item[0]))
    ]
    daily_activity_rows = []
    for day in sorted(set(daily_collection_groups) | set(daily_expense_groups), reverse=True):
        collection = daily_collection_groups[day]["amount"]
        expense = daily_expense_groups[day]["amount"]
        net_amount = collection - expense
        daily_activity_rows.append(
            {
                "date": day,
                "collection": collection,
                "expense": expense,
                "net": net_amount,
                "is_profit": net_amount >= 0,
                "collection_count": daily_collection_groups[day]["count"],
                "expense_count": daily_expense_groups[day]["count"],
            }
        )
    max_abs_daily_net = max((abs(row["net"]) for row in daily_activity_rows), default=Decimal("0.00"))
    for row in daily_activity_rows:
        row["net_percent"] = round((abs(row["net"]) / max_abs_daily_net) * 100, 1) if max_abs_daily_net else 0

    profit_margin = round((net_profit / collection_total) * 100, 1) if collection_total else Decimal("0.0")
    expense_ratio = round((expense_total / collection_total) * 100, 1) if collection_total else Decimal("0.0")
    average_collection = collection_total / collection_count if collection_count else Decimal("0.00")
    average_expense = expense_total / expense_count if expense_count else Decimal("0.00")
    best_month = max(monthly_finance_rows, key=lambda row: row["net"], default=None)
    weakest_month = min(monthly_finance_rows, key=lambda row: row["net"], default=None)
    top_expense = expense_summary_rows[0] if expense_summary_rows else None
    top_payment_method = payment_method_rows[0] if payment_method_rows else None
    query_params = request.GET.copy()
    query_params["export"] = "excel"

    return {
        "filters": filters,
        "collection_total": collection_total,
        "expense_total": expense_total,
        "net_profit": net_profit,
        "is_profit": net_profit >= 0,
        "payment_method_rows": payment_method_rows,
        "collection_rows": export_collection_rows[:25],
        "expense_rows": export_expense_rows[:25],
        "export_collection_rows": export_collection_rows,
        "export_expense_rows": export_expense_rows,
        "collection_count": collection_count,
        "expense_count": expense_count,
        "monthly_finance_rows": monthly_finance_rows,
        "expense_summary_rows": expense_summary_rows,
        "daily_activity_rows": daily_activity_rows[:60],
        "profit_margin": profit_margin,
        "expense_ratio": expense_ratio,
        "average_collection": average_collection,
        "average_expense": average_expense,
        "best_month": best_month,
        "weakest_month": weakest_month,
        "top_expense": top_expense,
        "top_payment_method": top_payment_method,
        "export_query": urlencode(query_params, doseq=True),
    }


def write_finance_sheet_title(sheet, title, subtitle, end_column):
    primary = "0F172A"
    muted = "64748B"
    center = Alignment(horizontal="center", vertical="center")
    sheet.merge_cells(start_row=1, start_column=1, end_row=1, end_column=end_column)
    title_cell = sheet.cell(row=1, column=1, value=title)
    title_cell.font = Font(size=18, bold=True, color="FFFFFF")
    title_cell.fill = PatternFill("solid", fgColor=primary)
    title_cell.alignment = center
    sheet.row_dimensions[1].height = 30
    sheet.merge_cells(start_row=2, start_column=1, end_row=2, end_column=end_column)
    subtitle_cell = sheet.cell(row=2, column=1, value=subtitle)
    subtitle_cell.font = Font(size=10, color=muted)
    subtitle_cell.alignment = center


def style_finance_header_row(sheet, row, columns):
    dark = "1E293B"
    thin = Side(style="thin", color="CBD5E1")
    border = Border(left=thin, right=thin, top=thin, bottom=thin)
    center = Alignment(horizontal="center", vertical="center")
    for index, column in enumerate(columns, start=1):
        cell = sheet.cell(row=row, column=index, value=column)
        cell.fill = PatternFill("solid", fgColor=dark)
        cell.font = Font(bold=True, color="FFFFFF")
        cell.alignment = center
        cell.border = border


def write_finance_table(sheet, start_row, columns, rows, amount_columns=None):
    amount_columns = set(amount_columns or [])
    thin = Side(style="thin", color="CBD5E1")
    border = Border(left=thin, right=thin, top=thin, bottom=thin)
    center = Alignment(horizontal="center", vertical="center")
    left = Alignment(horizontal="left", vertical="center")
    style_finance_header_row(sheet, start_row, columns)
    for row_index, row_values in enumerate(rows, start=start_row + 1):
        for col_index, value in enumerate(row_values, start=1):
            cell = sheet.cell(row=row_index, column=col_index, value=value)
            cell.border = border
            cell.alignment = left if col_index not in amount_columns else center
            if col_index in amount_columns:
                cell.number_format = '#,##0.00'
    last_row = max(start_row + 1, start_row + len(rows))
    sheet.auto_filter.ref = f"A{start_row}:{get_column_letter(len(columns))}{last_row}"
    return last_row


def export_finance_report_excel(report, institute):
    workbook = Workbook()
    generated_label = timezone.localtime().strftime("%d-%m-%Y %I:%M %p")
    subtitle = f"{institute.name} | Generated {generated_label}"
    green_fill = PatternFill("solid", fgColor="DCFCE7")
    red_fill = PatternFill("solid", fgColor="FEE2E2")
    blue_fill = PatternFill("solid", fgColor="DBEAFE")
    amber_fill = PatternFill("solid", fgColor="FEF3C7")
    dark_font = Font(color="0F172A", bold=True)
    center = Alignment(horizontal="center", vertical="center")
    thin = Side(style="thin", color="CBD5E1")
    border = Border(left=thin, right=thin, top=thin, bottom=thin)

    summary = workbook.active
    summary.title = "Summary"
    write_finance_sheet_title(summary, "Finance Report Dashboard", subtitle, 8)
    filters = report["filters"]
    filter_text = (
        f"Session: {filters['academic_year'].name if filters['academic_year'] else 'All'} | "
        f"From: {filters['start_date_value'] or 'Any'} | "
        f"To: {filters['end_date_value'] or 'Any'} | "
        f"Class: {filters['course'].name if filters['course'] else 'All'} | "
        f"Division: {filters['batch'].name if filters['batch'] else 'All'}"
    )
    summary.merge_cells(start_row=4, start_column=1, end_row=4, end_column=8)
    summary.cell(row=4, column=1, value=filter_text).font = Font(italic=True, color="64748B")
    cards = [
        ("Total Collection", float(report["collection_total"]), green_fill),
        ("Total Expenses", float(report["expense_total"]), red_fill),
        ("Net Profit/Loss", float(report["net_profit"]), blue_fill if report["is_profit"] else red_fill),
        ("Profit Margin %", float(report["profit_margin"]), blue_fill),
        ("Expense Ratio %", float(report["expense_ratio"]), amber_fill),
        ("Collection Entries", report["collection_count"], green_fill),
        ("Expense Entries", report["expense_count"], red_fill),
        ("Average Collection", float(report["average_collection"]), green_fill),
    ]
    for index, (label, value, fill) in enumerate(cards, start=1):
        summary.cell(row=6, column=index, value=label).fill = fill
        summary.cell(row=6, column=index).font = dark_font
        summary.cell(row=6, column=index).alignment = center
        summary.cell(row=6, column=index).border = border
        summary.cell(row=7, column=index, value=value).font = Font(size=13, bold=True, color="0F172A")
        summary.cell(row=7, column=index).alignment = center
        summary.cell(row=7, column=index).border = border
        if isinstance(value, float):
            summary.cell(row=7, column=index).number_format = '#,##0.00'
    insight_rows = [
        ("Best Month", report["best_month"]["label"] if report["best_month"] else "-", float(report["best_month"]["net"]) if report["best_month"] else 0),
        ("Weakest Month", report["weakest_month"]["label"] if report["weakest_month"] else "-", float(report["weakest_month"]["net"]) if report["weakest_month"] else 0),
        ("Top Payment Mode", report["top_payment_method"]["label"] if report["top_payment_method"] else "-", float(report["top_payment_method"]["amount"]) if report["top_payment_method"] else 0),
        ("Top Expense Head", report["top_expense"]["label"] if report["top_expense"] else "-", float(report["top_expense"]["amount"]) if report["top_expense"] else 0),
    ]
    write_finance_table(summary, 10, ["Insight", "Label", "Amount"], insight_rows, amount_columns={3})
    for col, width in enumerate([22, 18, 18, 16, 16, 16, 16, 18], start=1):
        summary.column_dimensions[get_column_letter(col)].width = width

    monthly = workbook.create_sheet("Monthly Trend")
    write_finance_sheet_title(monthly, "Monthly Income / Expense Trend", subtitle, 5)
    monthly_rows = [
        [row["label"], float(row["collection"]), float(row["expense"]), float(row["net"]), "Profit" if row["is_profit"] else "Loss"]
        for row in report["monthly_finance_rows"]
    ]
    write_finance_table(monthly, 4, ["Month", "Collection", "Expense", "Net Profit/Loss", "Status"], monthly_rows, amount_columns={2, 3, 4})
    for col, width in enumerate([18, 18, 18, 18, 14], start=1):
        monthly.column_dimensions[get_column_letter(col)].width = width

    methods = workbook.create_sheet("Payment Modes")
    write_finance_sheet_title(methods, "Payment Mode Split", subtitle, 4)
    method_rows = [[row["label"], row["count"], float(row["amount"]), float(row["percent"])] for row in report["payment_method_rows"]]
    write_finance_table(methods, 4, ["Payment Mode", "Entries", "Amount", "Share %"], method_rows, amount_columns={3, 4})
    for col, width in enumerate([24, 14, 18, 14], start=1):
        methods.column_dimensions[get_column_letter(col)].width = width

    expense_summary = workbook.create_sheet("Expense Summary")
    write_finance_sheet_title(expense_summary, "Expense Summary", subtitle, 4)
    exp_summary_rows = [[row["label"], row["count"], float(row["amount"]), float(row["percent"])] for row in report["expense_summary_rows"]]
    write_finance_table(expense_summary, 4, ["Expense Head", "Entries", "Amount", "Share %"], exp_summary_rows, amount_columns={3, 4})
    for col, width in enumerate([34, 14, 18, 14], start=1):
        expense_summary.column_dimensions[get_column_letter(col)].width = width

    collections = workbook.create_sheet("Collections")
    write_finance_sheet_title(collections, "Collection Details", subtitle, 6)
    collection_rows = [
        [
            payment.paid_on.strftime("%d-%m-%Y") if payment.paid_on else "",
            payment.receipt_number,
            str(payment.invoice.student),
            format_invoice_title_with_class(payment.invoice),
            payment.get_method_display(),
            float(payment.amount),
        ]
        for payment in report["export_collection_rows"]
    ]
    write_finance_table(collections, 4, ["Date", "Receipt", "Student", "Invoice", "Method", "Amount"], collection_rows, amount_columns={6})
    for col, width in enumerate([16, 20, 34, 28, 18, 18], start=1):
        collections.column_dimensions[get_column_letter(col)].width = width

    expenses = workbook.create_sheet("Expenses")
    write_finance_sheet_title(expenses, "Expense Details", subtitle, 5)
    expense_rows = [
        [
            expense.spent_on.strftime("%d-%m-%Y") if expense.spent_on else "",
            expense.title,
            expense.recorded_by.get_full_name() or expense.recorded_by.username if expense.recorded_by else "",
            expense.note,
            float(expense.amount),
        ]
        for expense in report["export_expense_rows"]
    ]
    write_finance_table(expenses, 4, ["Date", "Title", "Recorded By", "Note", "Amount"], expense_rows, amount_columns={5})
    for col, width in enumerate([16, 34, 24, 40, 18], start=1):
        expenses.column_dimensions[get_column_letter(col)].width = width

    for sheet in workbook.worksheets:
        sheet.freeze_panes = "A5" if sheet.title != "Summary" else "A10"

    buffer = BytesIO()
    workbook.save(buffer)
    buffer.seek(0)
    response = HttpResponse(
        buffer.getvalue(),
        content_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
    )
    stamp = timezone.localtime().strftime("%Y%m%d_%H%M")
    response["Content-Disposition"] = f'attachment; filename="finance_report_dashboard_{stamp}.xlsx"'
    return response


def _report_export_denied_response(request):
    if user_has_features(request.user, ("reports.export",)):
        return None
    return access_denied_response(
        request,
        ("reports.export",),
        message="You do not have permission to export reports.",
    )


@feature_required("reports.view")
def profit_loss_report(request):
    institute = get_current_institute(request)
    if not institute:
        messages.error(request, "Select an institute before opening reports.")
        return redirect("school_dashboard")

    export_format = (request.GET.get("export") or "").strip().lower()
    if export_format in {"excel", "xlsx"}:
        if denied := _report_export_denied_response(request):
            return denied

    report = build_profit_loss_report(request, institute)
    if export_format in {"excel", "xlsx"}:
        return export_finance_report_excel(report, institute)

    record_generated_report(
        request,
        institute,
        GeneratedReport.ReportType.PROFIT_LOSS,
        "Finance Report Dashboard",
    )

    academic_year = get_current_academic_year(request, institute)
    selected_academic_year = report["filters"]["academic_year"] or academic_year
    courses = Course.objects.filter(institute=institute, is_active=True)
    batches = Batch.objects.filter(institute=institute, is_active=True).prefetch_related("courses")
    if selected_academic_year:
        courses = courses.filter(academic_year=selected_academic_year)
        batches = batches.filter(academic_year=selected_academic_year)
    context = {
        **report,
        "courses": courses.order_by("name"),
        "batches": batches.order_by("name"),
        "academic_years": AcademicYear.objects.filter(institute=institute).order_by("-start_date", "-pk"),
        "current_institute": institute,
        "can_export_reports": user_has_features(request.user, ("reports.export",)),
        "month_options": [
            (1, "January"),
            (2, "February"),
            (3, "March"),
            (4, "April"),
            (5, "May"),
            (6, "June"),
            (7, "July"),
            (8, "August"),
            (9, "September"),
            (10, "October"),
            (11, "November"),
            (12, "December"),
        ],
    }
    return render(request, "institute_admin/profit_loss_report.html", context)


def course_name_for_report(courses, institute_id, academic_year_id=None):
    for course in courses:
        if course.institute_id != institute_id:
            continue
        if academic_year_id and course.academic_year_id != academic_year_id:
            continue
        return course.name
    return ""


def get_payment_course_label(payment):
    invoice = payment.invoice
    if invoice.course_id:
        if invoice.course.institute_id == invoice.institute_id:
            return invoice.course.name
        return "Unassigned"
    if invoice.enrollment_id:
        course_name = course_name_for_report(
            invoice.enrollment.courses.all(),
            invoice.institute_id,
            invoice.academic_session.academic_year_id,
        )
        if course_name:
            return course_name
    if invoice.batch_id:
        course_name = course_name_for_report(
            invoice.batch.courses.all(),
            invoice.institute_id,
            invoice.academic_session.academic_year_id,
        )
        if course_name:
            return course_name
    return "Unassigned"


def get_payment_batch_label(payment):
    invoice = payment.invoice
    if invoice.batch_id:
        return invoice.batch.name
    if invoice.enrollment_id and invoice.enrollment.batch_id:
        return invoice.enrollment.batch.name
    return "Unassigned"


def get_fee_collection_filter_state(request, institute):
    today = timezone.localdate()
    academic_year_param = request.GET.get("academic_year")
    academic_year_id = (academic_year_param or "").strip()
    month_value = (request.GET.get("month") or "").strip()
    start_date_value = (request.GET.get("start_date") or "").strip()
    end_date_value = (request.GET.get("end_date") or "").strip()
    course_id = (request.GET.get("course") or "").strip()
    batch_id = (request.GET.get("batch") or "").strip()
    category_id = (request.GET.get("category") or "").strip()
    method = (request.GET.get("method") or "").strip().upper()
    status = (request.GET.get("status") or "").strip().upper()
    student_query = (request.GET.get("student") or "").strip()
    receipt_number = (request.GET.get("receipt_number") or "").strip()

    start_date = parse_date(start_date_value)
    end_date = parse_date(end_date_value)
    selected_month = None
    try:
        selected_month = int(month_value) if month_value else None
    except ValueError:
        selected_month = None

    academic_year_queryset = AcademicYear.objects.filter(institute=institute).order_by("-start_date", "-pk")
    if academic_year_param is None:
        selected_academic_year = get_current_academic_year(request, institute)
    elif academic_year_id:
        selected_academic_year = academic_year_queryset.filter(pk=academic_year_id).first()
        if not selected_academic_year:
            selected_academic_year = get_current_academic_year(request, institute)
    else:
        selected_academic_year = get_current_academic_year(request, institute)

    if selected_month and 1 <= selected_month <= 12:
        if selected_academic_year:
            selected_year = (
                selected_academic_year.start_date.year
                if selected_month >= selected_academic_year.start_date.month
                else selected_academic_year.end_date.year
            )
        else:
            selected_year = today.year
        start_date = date(selected_year, selected_month, 1)
        if selected_month == 12:
            end_date = date(selected_year, 12, 31)
        else:
            end_date = date(selected_year, selected_month + 1, 1) - timedelta(days=1)
        if selected_academic_year:
            start_date = max(start_date, selected_academic_year.start_date)
            end_date = min(end_date, selected_academic_year.end_date)
    elif not start_date and not end_date:
        if selected_academic_year:
            start_date = selected_academic_year.start_date
            end_date = selected_academic_year.end_date
        else:
            start_date = today.replace(day=1)
            next_month = date(today.year + (1 if today.month == 12 else 0), 1 if today.month == 12 else today.month + 1, 1)
            end_date = next_month - timedelta(days=1)

    if start_date and end_date and start_date > end_date:
        start_date, end_date = end_date, start_date

    course_queryset = Course.objects.filter(institute=institute)
    batch_queryset = Batch.objects.filter(institute=institute).prefetch_related("courses")
    category_queryset = FeeCategory.objects.filter(institute=institute)
    if selected_academic_year:
        course_queryset = course_queryset.filter(academic_year=selected_academic_year)
        batch_queryset = batch_queryset.filter(academic_year=selected_academic_year)
        category_queryset = category_queryset.filter(academic_year=selected_academic_year)
    course = course_queryset.filter(pk=course_id).first() if course_id else None
    batch = batch_queryset.filter(pk=batch_id).first() if batch_id else None
    category = category_queryset.filter(pk=category_id).first() if category_id else None
    if method not in Payment.Method.values:
        method = ""
    if status not in {"PAID", "PARTIAL", "UNPAID", "PENDING"}:
        status = ""

    return {
        "start_date": start_date,
        "end_date": end_date,
        "start_date_value": start_date.isoformat() if start_date else "",
        "end_date_value": end_date.isoformat() if end_date else "",
        "academic_year": selected_academic_year,
        "academic_year_id": str(selected_academic_year.pk) if selected_academic_year else "",
        "month": str(selected_month or ""),
        "course": course,
        "batch": batch,
        "category": category,
        "course_id": str(course.pk) if course else "",
        "batch_id": str(batch.pk) if batch else "",
        "category_id": str(category.pk) if category else "",
        "method": method,
        "status": status,
        "student": student_query,
        "receipt_number": receipt_number,
    }


def summarize_grouped_amounts(rows):
    return [
        {"label": label, "amount": data["amount"], "count": data["count"]}
        for label, data in sorted(
            rows.items(),
            key=lambda item: (-item[1]["amount"], item[0]),
        )
    ]


def get_session_class_batch_labels(student_session):
    enrollments = [
        enrollment
        for enrollment in student_session.enrollments.all()
        if enrollment.status != StudentEnrollment.Status.CANCELLED
    ]
    class_names = []
    batch_names = []
    primary_course_id = None
    primary_batch_id = None
    for enrollment in enrollments:
        if enrollment.batch_id and enrollment.batch.name not in batch_names:
            batch_names.append(enrollment.batch.name)
        if primary_batch_id is None and enrollment.batch_id:
            primary_batch_id = enrollment.batch_id
        for course in enrollment.courses.all():
            if course.institute_id == student_session.institute_id and course.academic_year_id == student_session.academic_year_id:
                if course.name not in class_names:
                    class_names.append(course.name)
                if primary_course_id is None:
                    primary_course_id = course.pk
    if not class_names:
        class_names = ["Unassigned"]
    if not batch_names:
        batch_names = ["Unassigned"]
    return ", ".join(class_names), ", ".join(batch_names), class_names[0], batch_names[0], primary_course_id, primary_batch_id


def fee_status_from_amounts(total_amount, paid_amount, pending_amount):
    if total_amount <= 0:
        return "UNPAID"
    if pending_amount <= 0:
        return "PAID"
    if paid_amount > 0:
        return "PARTIAL"
    return "UNPAID"


def build_fee_collection_report(request, institute):
    filters = get_fee_collection_filter_state(request, institute)
    academic_year = filters["academic_year"]
    student_sessions = StudentAcademicSession.objects.select_related(
        "student",
        "student__user",
    ).prefetch_related(
        "enrollments",
        "enrollments__batch",
        "enrollments__courses",
        "student__guardians",
    ).filter(
        institute=institute,
    ).exclude(status=StudentAcademicSession.Status.CANCELLED)
    if academic_year:
        student_sessions = student_sessions.filter(academic_year=academic_year)
    if filters["course"]:
        student_sessions = student_sessions.filter(
            enrollments__courses=filters["course"],
            enrollments__status=StudentEnrollment.Status.ACTIVE,
        )
    if filters["batch"]:
        student_sessions = student_sessions.filter(
            enrollments__batch=filters["batch"],
            enrollments__status=StudentEnrollment.Status.ACTIVE,
        )
    if filters["student"]:
        student_sessions = student_sessions.filter(
            Q(admission_number__icontains=filters["student"])
            | Q(student__admission_number__icontains=filters["student"])
            | Q(student__roll_number__icontains=filters["student"])
            | Q(student__father_mobile_number__icontains=filters["student"])
            | Q(student__mother_mobile_number__icontains=filters["student"])
            | Q(student__user__first_name__icontains=filters["student"])
            | Q(student__user__last_name__icontains=filters["student"])
            | Q(student__user__username__icontains=filters["student"])
        )
    if filters["category"]:
        student_sessions = student_sessions.filter(
            fee_invoices__category=filters["category"],
        ).exclude(fee_invoices__status=FeeInvoice.Status.CANCELLED)
    student_sessions = student_sessions.distinct().order_by("enrollments__batch__name", "admission_number", "student__user__first_name")
    session_ids = list(student_sessions.values_list("pk", flat=True))
    fee_summaries = get_student_session_fee_summaries(
        session_ids,
        display_session_ids=(),
        category=filters["category"],
    )

    payments = Payment.objects.select_related(
        "invoice",
        "invoice__student",
        "invoice__student__user",
        "invoice__academic_session",
        "invoice__batch",
        "invoice__course",
        "invoice__enrollment",
        "invoice__enrollment__batch",
        "received_by",
    ).prefetch_related(
        "invoice__enrollment__courses",
        "invoice__batch__courses",
    ).filter(
        status=Payment.Status.ACTIVE,
        invoice__institute=institute,
    ).exclude(invoice__status=FeeInvoice.Status.CANCELLED)
    payments = filter_payments_for_academic_year(payments, academic_year)

    if filters["start_date"]:
        payments = payments.filter(paid_on__gte=filters["start_date"])
    if filters["end_date"]:
        payments = payments.filter(paid_on__lte=filters["end_date"])
    if filters["course"]:
        payments = payments.filter(
            Q(invoice__course=filters["course"])
            | Q(invoice__enrollment__courses=filters["course"])
            | Q(invoice__batch__courses=filters["course"])
            | Q(
                invoice__academic_session__enrollments__courses=filters["course"],
                invoice__academic_session__enrollments__status=StudentEnrollment.Status.ACTIVE,
            )
        ).distinct()
    if filters["batch"]:
        payments = payments.filter(
            Q(invoice__batch=filters["batch"])
            | Q(invoice__enrollment__batch=filters["batch"])
            | Q(
                invoice__academic_session__enrollments__batch=filters["batch"],
                invoice__academic_session__enrollments__status=StudentEnrollment.Status.ACTIVE,
            )
        ).distinct()
    if filters["method"]:
        payments = payments.filter(method=filters["method"])
    if filters["category"]:
        payments = payments.filter(invoice__category=filters["category"])
    if filters["student"]:
        payments = payments.filter(
            Q(invoice__student__admission_number__icontains=filters["student"])
            | Q(invoice__student__user__first_name__icontains=filters["student"])
            | Q(invoice__student__user__last_name__icontains=filters["student"])
            | Q(invoice__student__user__username__icontains=filters["student"])
        )
    if filters["receipt_number"]:
        payments = payments.filter(receipt_number__icontains=filters["receipt_number"])

    payment_rows = list(payments.order_by("-paid_on", "-pk"))
    receipt_lookup_rows = []
    if filters["receipt_number"]:
        receipt_lookup = Payment.objects.select_related(
            "invoice",
            "invoice__student",
            "invoice__student__user",
            "invoice__academic_session",
            "invoice__batch",
            "invoice__course",
            "invoice__enrollment",
            "invoice__enrollment__batch",
            "received_by",
            "voided_by",
        ).prefetch_related(
            "invoice__enrollment__courses",
            "invoice__batch__courses",
        ).filter(
            invoice__institute=institute,
            receipt_number__icontains=filters["receipt_number"],
        )
        receipt_lookup = filter_payments_for_academic_year(receipt_lookup, academic_year)
        if filters["course"]:
            receipt_lookup = receipt_lookup.filter(
                Q(invoice__course=filters["course"])
                | Q(invoice__enrollment__courses=filters["course"])
                | Q(invoice__batch__courses=filters["course"])
                | Q(
                    invoice__academic_session__enrollments__courses=filters["course"],
                    invoice__academic_session__enrollments__status=StudentEnrollment.Status.ACTIVE,
                )
            ).distinct()
        if filters["batch"]:
            receipt_lookup = receipt_lookup.filter(
                Q(invoice__batch=filters["batch"])
                | Q(invoice__enrollment__batch=filters["batch"])
                | Q(
                    invoice__academic_session__enrollments__batch=filters["batch"],
                    invoice__academic_session__enrollments__status=StudentEnrollment.Status.ACTIVE,
                )
            ).distinct()
        if filters["student"]:
            receipt_lookup = receipt_lookup.filter(
                Q(invoice__student__admission_number__icontains=filters["student"])
                | Q(invoice__student__user__first_name__icontains=filters["student"])
                | Q(invoice__student__user__last_name__icontains=filters["student"])
                | Q(invoice__student__user__username__icontains=filters["student"])
            )
        if filters["category"]:
            receipt_lookup = receipt_lookup.filter(invoice__category=filters["category"])
        receipt_lookup_rows = list(receipt_lookup.order_by("-created_at", "-pk"))
        for receipt_payment in receipt_lookup_rows:
            receipt_payment.report_course_label = get_payment_course_label(receipt_payment)
            receipt_payment.report_batch_label = get_payment_batch_label(receipt_payment)

    total_collection = sum((payment.amount for payment in payment_rows), Decimal("0.00"))
    last_payment_by_session = {}
    for payment in payment_rows:
        session_id = payment.invoice.academic_session_id
        current = last_payment_by_session.get(session_id)
        if current is None or (payment.paid_on, payment.pk) > (current.paid_on, current.pk):
            last_payment_by_session[session_id] = payment

    due_dates = {}
    due_date_queryset = FeeInvoice.objects.filter(academic_session_id__in=session_ids)
    if filters["category"]:
        due_date_queryset = due_date_queryset.filter(category=filters["category"])
    for row in (
        due_date_queryset.exclude(status=FeeInvoice.Status.CANCELLED)
        .values("academic_session_id")
        .annotate(due_date=Max("due_date"))
    ):
        due_dates[row["academic_session_id"]] = row["due_date"]

    student_summary_rows = []
    class_groups = defaultdict(
        lambda: {
            "class_label": "",
            "batch_label": "",
            "course_id": None,
            "batch_id": None,
            "total": Decimal("0.00"),
            "paid": Decimal("0.00"),
            "pending": Decimal("0.00"),
            "students": 0,
        }
    )
    pending_followup_rows = []
    today = timezone.localdate()
    for student_session in student_sessions:
        summary = fee_summaries.get(
            student_session.pk,
            {"total_fee_amount": Decimal("0.00"), "paid_amount": Decimal("0.00"), "due_amount": Decimal("0.00")},
        )
        total_amount = summary["total_fee_amount"]
        paid_amount = min(summary["paid_amount"], total_amount) if total_amount > 0 else summary["paid_amount"]
        pending_amount = summary["due_amount"]
        status = fee_status_from_amounts(total_amount, paid_amount, pending_amount)
        if filters["status"] == "PENDING" and pending_amount <= 0:
            continue
        if filters["status"] in {"PAID", "PARTIAL", "UNPAID"} and status != filters["status"]:
            continue
        class_label, batch_label, class_key, batch_key, course_id, batch_id = get_session_class_batch_labels(student_session)
        last_payment = last_payment_by_session.get(student_session.pk)
        due_date = due_dates.get(student_session.pk)
        parent_mobile = (
            student_session.student.father_mobile_number
            or student_session.student.mother_mobile_number
            or student_session.student.emergency_contact_number
        )
        if not parent_mobile:
            primary_guardian = next((guardian for guardian in student_session.student.guardians.all() if guardian.is_primary), None)
            parent_mobile = primary_guardian.phone if primary_guardian else ""
        row = {
            "session": student_session,
            "student": student_session.student,
            "student_name": student_session.student.user.get_full_name() or student_session.student.user.username,
            "admission_number": student_session.admission_number,
            "roll_number": student_session.student.roll_number,
            "parent_mobile": parent_mobile,
            "class_label": class_label,
            "batch_label": batch_label,
            "class_key": class_key,
            "batch_key": batch_key,
            "course_id": course_id,
            "batch_id": batch_id,
            "total_amount": total_amount,
            "paid_amount": paid_amount,
            "pending_amount": pending_amount,
            "status": status,
            "due_date": due_date,
            "last_payment_date": last_payment.paid_on if last_payment else None,
            "last_payment_amount": last_payment.amount if last_payment else Decimal("0.00"),
        }
        student_summary_rows.append(row)
        group_key = (course_id or 0, batch_id or 0, class_key, batch_key)
        class_groups[group_key]["class_label"] = class_key
        class_groups[group_key]["batch_label"] = batch_key
        class_groups[group_key]["course_id"] = course_id
        class_groups[group_key]["batch_id"] = batch_id
        class_groups[group_key]["total"] += total_amount
        class_groups[group_key]["paid"] += paid_amount
        class_groups[group_key]["pending"] += pending_amount
        class_groups[group_key]["students"] += 1
        if pending_amount > 0:
            row["days_pending"] = (today - due_date).days if due_date and due_date < today else 0
            pending_followup_rows.append(row)

    total_fee_amount = sum((row["total_amount"] for row in student_summary_rows), Decimal("0.00"))
    total_paid_amount = sum((row["paid_amount"] for row in student_summary_rows), Decimal("0.00"))
    total_pending_amount = sum((row["pending_amount"] for row in student_summary_rows), Decimal("0.00"))
    students_with_pending = sum(1 for row in student_summary_rows if row["pending_amount"] > 0)
    class_summary_rows = [
        {
            "label": f"{data['class_label']} / {data['batch_label']}",
            "class_label": data["class_label"],
            "batch_label": data["batch_label"],
            "course_id": data["course_id"],
            "batch_id": data["batch_id"],
            "students": data["students"],
            "total": data["total"],
            "paid": data["paid"],
            "pending": data["pending"],
        }
        for _key, data in sorted(
            class_groups.items(),
            key=lambda item: (-item[1]["pending"], item[1]["class_label"], item[1]["batch_label"]),
        )
    ]
    for row in class_summary_rows:
        detail_query = request.GET.copy()
        detail_query["export"] = "student_detail"
        if row["course_id"]:
            detail_query["course"] = row["course_id"]
        else:
            detail_query.pop("course", None)
        if row["batch_id"]:
            detail_query["batch"] = row["batch_id"]
        else:
            detail_query.pop("batch", None)
        row["detail_export_query"] = urlencode(detail_query, doseq=True)

    method_groups = defaultdict(lambda: {"amount": Decimal("0.00"), "count": 0})
    date_groups = defaultdict(lambda: {"amount": Decimal("0.00"), "count": 0})
    method_labels = dict(Payment.Method.choices)

    for payment in payment_rows:
        class_label = get_payment_course_label(payment)
        batch_label = get_payment_batch_label(payment)
        payment.report_course_label = class_label
        payment.report_batch_label = batch_label
        method_label = method_labels.get(payment.method, payment.method)
        date_label = payment.paid_on.strftime("%d %b %Y")
        for group, label in (
            (method_groups, method_label),
            (date_groups, date_label),
        ):
            group[label]["amount"] += payment.amount
            group[label]["count"] += 1

    monthly_groups = defaultdict(lambda: Decimal("0.00"))
    for payment in payment_rows:
        monthly_groups[payment.paid_on.replace(day=1)] += payment.amount
    max_monthly_collection = max(monthly_groups.values(), default=Decimal("0.00"))
    monthly_collection_rows = [
        {
            "label": month_date.strftime("%b %Y"),
            "amount": amount,
            "percent": round((amount / max_monthly_collection) * 100, 1) if max_monthly_collection else 0,
        }
        for month_date, amount in sorted(monthly_groups.items())
    ]
    max_class_amount = max(
        [amount for row in class_summary_rows for amount in (row["paid"], row["pending"])],
        default=Decimal("0.00"),
    )
    for row in class_summary_rows:
        row["paid_percent"] = round((row["paid"] / max_class_amount) * 100, 1) if max_class_amount else 0
        row["pending_percent"] = round((row["pending"] / max_class_amount) * 100, 1) if max_class_amount else 0

    selected_ledger = student_summary_rows[0] if filters["student"] and len(student_summary_rows) == 1 else None
    ledger_invoice_rows = []
    ledger_payment_rows = []
    if selected_ledger:
        ledger_invoices = (
            FeeInvoice.objects.filter(academic_session=selected_ledger["session"])
            .select_related("category", "batch", "course", "enrollment", "enrollment__batch")
            .prefetch_related("batch__courses", "enrollment__courses", "enrollment__batch__courses")
            .exclude(status=FeeInvoice.Status.CANCELLED)
        )
        ledger_payments = Payment.objects.filter(
            invoice__academic_session=selected_ledger["session"],
            status=Payment.Status.ACTIVE,
        ).select_related(
            "invoice",
            "invoice__batch",
            "invoice__course",
            "invoice__enrollment",
            "invoice__enrollment__batch",
            "received_by",
        ).prefetch_related(
            "invoice__batch__courses",
            "invoice__enrollment__courses",
            "invoice__enrollment__batch__courses",
        )
        if filters["category"]:
            ledger_invoices = ledger_invoices.filter(category=filters["category"])
            ledger_payments = ledger_payments.filter(invoice__category=filters["category"])
        if filters["start_date"]:
            ledger_invoices = ledger_invoices.filter(due_date__gte=filters["start_date"])
            ledger_payments = ledger_payments.filter(paid_on__gte=filters["start_date"])
        if filters["end_date"]:
            ledger_invoices = ledger_invoices.filter(due_date__lte=filters["end_date"])
            ledger_payments = ledger_payments.filter(paid_on__lte=filters["end_date"])
        ledger_invoice_rows = list(ledger_invoices.order_by("due_date", "pk"))
        ledger_payment_rows = list(ledger_payments.order_by("-paid_on", "-pk"))

    query_params = request.GET.copy()
    query_params["export"] = "excel"
    ledger_query_params = request.GET.copy()
    ledger_query_params["export"] = "student_ledger"
    collections_query_params = request.GET.copy()
    collections_query_params["export"] = "collections"
    return {
        "filters": filters,
        "total_collection": total_collection,
        "total_fee_amount": total_fee_amount,
        "total_paid_amount": total_paid_amount,
        "total_pending_amount": total_pending_amount,
        "payment_count": len(payment_rows),
        "student_count": len(student_summary_rows),
        "students_with_pending": students_with_pending,
        "student_summary_rows": student_summary_rows,
        "class_summary_rows": class_summary_rows,
        "pending_followup_rows": sorted(pending_followup_rows, key=lambda row: (-row["pending_amount"], row["class_key"], row["student_name"])),
        "method_groups": summarize_grouped_amounts(method_groups),
        "date_groups": [
            {"label": label, "amount": data["amount"], "count": data["count"]}
            for label, data in date_groups.items()
        ],
        "monthly_collection_rows": monthly_collection_rows,
        "selected_ledger": selected_ledger,
        "ledger_invoice_rows": ledger_invoice_rows,
        "ledger_payment_rows": ledger_payment_rows,
        "receipt_lookup_rows": receipt_lookup_rows,
        "payment_rows": payment_rows[:100],
        "export_rows": payment_rows,
        "export_query": urlencode(query_params, doseq=True),
        "ledger_export_query": urlencode(ledger_query_params, doseq=True),
        "collections_export_query": urlencode(collections_query_params, doseq=True),
    }


def export_fee_report_excel(report, institute):
    workbook = Workbook()
    generated_label = timezone.localtime().strftime("%d-%m-%Y %I:%M %p")
    subtitle = f"{institute.name} | Generated {generated_label}"
    green_fill = PatternFill("solid", fgColor="DCFCE7")
    red_fill = PatternFill("solid", fgColor="FEE2E2")
    blue_fill = PatternFill("solid", fgColor="DBEAFE")
    amber_fill = PatternFill("solid", fgColor="FEF3C7")
    dark_font = Font(color="0F172A", bold=True)
    center = Alignment(horizontal="center", vertical="center")
    thin = Side(style="thin", color="CBD5E1")
    border = Border(left=thin, right=thin, top=thin, bottom=thin)

    summary = workbook.active
    summary.title = "Overview"
    write_finance_sheet_title(summary, "Fees Report Dashboard", subtitle, 8)
    filters = report["filters"]
    filter_text = (
        f"Session: {filters['academic_year'].name if filters['academic_year'] else 'All'} | "
        f"From: {filters['start_date_value'] or 'Any'} | "
        f"To: {filters['end_date_value'] or 'Any'} | "
        f"Class: {filters['course'].name if filters['course'] else 'All'} | "
        f"Division: {filters['batch'].name if filters['batch'] else 'All'} | "
        f"Status: {filters['status'] or 'All'}"
    )
    summary.merge_cells(start_row=4, start_column=1, end_row=4, end_column=8)
    summary.cell(row=4, column=1, value=filter_text).font = Font(italic=True, color="64748B")
    cards = [
        ("Total Fee", float(report["total_fee_amount"]), blue_fill),
        ("Paid Amount", float(report["total_paid_amount"]), green_fill),
        ("Pending Amount", float(report["total_pending_amount"]), red_fill),
        ("Students", report["student_count"], blue_fill),
        ("Students Pending", report["students_with_pending"], amber_fill),
        ("Collections", float(report["total_collection"]), green_fill),
    ]
    for index, (label, value, fill) in enumerate(cards, start=1):
        summary.cell(row=6, column=index, value=label).fill = fill
        summary.cell(row=6, column=index).font = dark_font
        summary.cell(row=6, column=index).alignment = center
        summary.cell(row=6, column=index).border = border
        summary.cell(row=7, column=index, value=value).font = Font(size=13, bold=True, color="0F172A")
        summary.cell(row=7, column=index).alignment = center
        summary.cell(row=7, column=index).border = border
        if isinstance(value, float):
            summary.cell(row=7, column=index).number_format = '#,##0.00'
    class_rows = [
        [row["label"], row["students"], float(row["total"]), float(row["paid"]), float(row["pending"])]
        for row in report["class_summary_rows"]
    ]
    write_finance_table(summary, 10, ["Class / Division", "Students", "Total Amount", "Paid Amount", "Pending Amount"], class_rows, amount_columns={3, 4, 5})
    for col, width in enumerate([30, 14, 18, 18, 18, 18, 18, 18], start=1):
        summary.column_dimensions[get_column_letter(col)].width = width

    student_sheet = workbook.create_sheet("Class Wise Student Summary")
    write_fee_student_detail_sheet(
        student_sheet,
        "Class Wise Student Fee Summary",
        subtitle,
        fee_report_filter_text(report),
        report["student_summary_rows"],
    )

    collections = workbook.create_sheet("Collections")
    write_finance_sheet_title(collections, "Fee Collection Details", subtitle, 11)
    collection_filter_text = fee_report_filter_text(report)
    if filters["receipt_number"]:
        collection_filter_text = f"{collection_filter_text} | Receipt: {filters['receipt_number']}"
    collections.merge_cells(start_row=4, start_column=1, end_row=4, end_column=11)
    collections.cell(row=4, column=1, value=collection_filter_text).font = Font(italic=True, color="64748B")
    collection_rows = [
        [
            payment.paid_on.strftime("%d-%m-%Y") if payment.paid_on else "",
            payment.receipt_number or "-",
            payment.get_status_display(),
            payment.received_by.get_full_name() or payment.received_by.username if payment.received_by else "",
            str(payment.invoice.student),
            get_payment_course_label(payment),
            get_payment_batch_label(payment),
            format_invoice_title_with_class(payment.invoice),
            payment.invoice.get_status_display(),
            payment.get_method_display(),
            float(payment.amount),
        ]
        for payment in report["export_rows"]
    ]
    collection_last_row = write_finance_table(
        collections,
        6,
        ["Date", "Receipt", "Status", "Received By", "Student", "Class", "Division", "Invoice", "Invoice Status", "Mode", "Amount"],
        collection_rows,
        amount_columns={11},
    )
    collection_total_row = collection_last_row + 1
    collections.merge_cells(start_row=collection_total_row, start_column=1, end_row=collection_total_row, end_column=10)
    collections.cell(row=collection_total_row, column=1, value="Collection Total")
    for column in range(1, 12):
        cell = collections.cell(row=collection_total_row, column=column)
        cell.fill = green_fill
        cell.font = dark_font
        cell.border = border
        cell.alignment = center
    collections.cell(row=collection_total_row, column=1).alignment = Alignment(horizontal="left", vertical="center")
    collections.cell(row=collection_total_row, column=11, value=float(report["total_collection"]))
    collections.cell(row=collection_total_row, column=11).number_format = '#,##0.00'
    for col, width in enumerate([16, 22, 14, 24, 34, 22, 22, 28, 16, 16, 18], start=1):
        collections.column_dimensions[get_column_letter(col)].width = width
    collections.freeze_panes = "A7"

    ledger = workbook.create_sheet("Student Ledger")
    write_finance_sheet_title(ledger, "Student Ledger", subtitle, 8)
    ledger.merge_cells(start_row=4, start_column=1, end_row=4, end_column=8)
    ledger.cell(row=4, column=1, value=fee_report_filter_text(report)).font = Font(italic=True, color="64748B")
    if report["selected_ledger"]:
        selected = report["selected_ledger"]
        student_info = [
            ("Student Name", selected["student_name"]),
            ("Admission No", selected["admission_number"]),
            ("Roll No", selected["roll_number"] or "-"),
            ("Class / Division", f"{selected['class_label']} / {selected['batch_label']}"),
            ("Parent Mobile", selected["parent_mobile"] or "-"),
            ("Status", selected["status"].title()),
        ]
        for index, (label, value) in enumerate(student_info, start=1):
            row = 6 + ((index - 1) // 3)
            column = 1 + (((index - 1) % 3) * 2)
            ledger.cell(row=row, column=column, value=label).font = dark_font
            ledger.cell(row=row, column=column + 1, value=value)

        summary_cards = [
            ("Total Fees", selected["total_amount"], blue_fill),
            ("Total Collected", selected["paid_amount"], green_fill),
            ("Total Pending", selected["pending_amount"], red_fill),
        ]
        for index, (label, value, fill) in enumerate(summary_cards, start=1):
            column = 1 + ((index - 1) * 2)
            ledger.merge_cells(start_row=9, start_column=column, end_row=9, end_column=column + 1)
            ledger.merge_cells(start_row=10, start_column=column, end_row=10, end_column=column + 1)
            ledger.cell(row=9, column=column, value=label).fill = fill
            ledger.cell(row=9, column=column).font = dark_font
            ledger.cell(row=9, column=column).alignment = center
            ledger.cell(row=10, column=column, value=float(value)).font = Font(size=13, bold=True, color="0F172A")
            ledger.cell(row=10, column=column).alignment = center
            ledger.cell(row=10, column=column).number_format = '#,##0.00'
            for row in (9, 10):
                for cell in ledger[row][column - 1:column + 1]:
                    cell.border = border

        invoice_rows = [
            [invoice.due_date.strftime("%d-%m-%Y") if invoice.due_date else "", format_invoice_title_with_class(invoice), invoice.category.name if invoice.category_id else "General", float(invoice.amount), invoice.get_status_display()]
            for invoice in report["ledger_invoice_rows"]
        ]
        invoice_last_row = write_finance_table(ledger, 13, ["Due Date", "Invoice", "Category", "Amount", "Status"], invoice_rows, amount_columns={4})
        invoice_total_row = invoice_last_row + 1
        ledger.merge_cells(start_row=invoice_total_row, start_column=1, end_row=invoice_total_row, end_column=3)
        ledger.cell(row=invoice_total_row, column=1, value="Invoice Total")
        for column in range(1, 6):
            cell = ledger.cell(row=invoice_total_row, column=column)
            cell.fill = blue_fill
            cell.font = dark_font
            cell.border = border
            cell.alignment = center
        ledger.cell(row=invoice_total_row, column=1).alignment = Alignment(horizontal="left", vertical="center")
        ledger.cell(row=invoice_total_row, column=4, value=float(sum((invoice.amount for invoice in report["ledger_invoice_rows"]), Decimal("0.00"))))
        ledger.cell(row=invoice_total_row, column=4).number_format = '#,##0.00'

        start_row = invoice_total_row + 3
        ledger.merge_cells(start_row=start_row - 1, start_column=1, end_row=start_row - 1, end_column=8)
        ledger.cell(row=start_row - 1, column=1, value="Payment Ledger").fill = PatternFill("solid", fgColor="166534")
        ledger.cell(row=start_row - 1, column=1).font = Font(color="FFFFFF", bold=True)
        payment_rows = [
            [
                payment.paid_on.strftime("%d-%m-%Y") if payment.paid_on else "",
                payment.receipt_number or "-",
                format_invoice_title_with_class(payment.invoice),
                payment.get_method_display(),
                payment.received_by.get_full_name() or payment.received_by.username if payment.received_by else "",
                float(payment.amount),
            ]
            for payment in report["ledger_payment_rows"]
        ]
        payment_last_row = write_finance_table(ledger, start_row, ["Paid Date", "Receipt", "Invoice", "Mode", "Collected By", "Amount"], payment_rows, amount_columns={6})
        payment_total_row = payment_last_row + 1
        ledger.merge_cells(start_row=payment_total_row, start_column=1, end_row=payment_total_row, end_column=5)
        ledger.cell(row=payment_total_row, column=1, value="Payment Total")
        for column in range(1, 7):
            cell = ledger.cell(row=payment_total_row, column=column)
            cell.fill = green_fill
            cell.font = dark_font
            cell.border = border
            cell.alignment = center
        ledger.cell(row=payment_total_row, column=1).alignment = Alignment(horizontal="left", vertical="center")
        ledger.cell(row=payment_total_row, column=6, value=float(sum((payment.amount for payment in report["ledger_payment_rows"]), Decimal("0.00"))))
        ledger.cell(row=payment_total_row, column=6).number_format = '#,##0.00'
    else:
        ledger.cell(row=6, column=1, value="Search one student in the dashboard to export a focused ledger.").font = Font(italic=True, color="64748B")
    for col, width in enumerate([18, 24, 26, 18, 18, 18, 16, 16], start=1):
        ledger.column_dimensions[get_column_letter(col)].width = width
    ledger.freeze_panes = "A13"

    for sheet in workbook.worksheets:
        if not sheet.freeze_panes:
            sheet.freeze_panes = "A5" if sheet.title != "Overview" else "A10"

    buffer = BytesIO()
    workbook.save(buffer)
    buffer.seek(0)
    response = HttpResponse(
        buffer.getvalue(),
        content_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
    )
    stamp = timezone.localtime().strftime("%Y%m%d_%H%M")
    response["Content-Disposition"] = f'attachment; filename="fees_report_dashboard_{stamp}.xlsx"'
    return response


def export_fee_collections_excel(report, institute):
    workbook = Workbook()
    sheet = workbook.active
    sheet.title = "Collections"
    generated_label = timezone.localtime().strftime("%d-%m-%Y %I:%M %p")
    subtitle = f"{institute.name} | Generated {generated_label}"
    write_finance_sheet_title(sheet, "Fee Collection Details", subtitle, 11)
    filter_text = fee_report_filter_text(report)
    if report["filters"]["receipt_number"]:
        filter_text = f"{filter_text} | Receipt: {report['filters']['receipt_number']}"
    sheet.merge_cells(start_row=4, start_column=1, end_row=4, end_column=11)
    sheet.cell(row=4, column=1, value=filter_text).font = Font(italic=True, color="64748B")
    collection_rows = [
        [
            payment.paid_on.strftime("%d-%m-%Y") if payment.paid_on else "",
            payment.receipt_number or "-",
            payment.get_status_display(),
            payment.received_by.get_full_name() or payment.received_by.username if payment.received_by else "",
            str(payment.invoice.student),
            get_payment_course_label(payment),
            get_payment_batch_label(payment),
            format_invoice_title_with_class(payment.invoice),
            payment.invoice.get_status_display(),
            payment.get_method_display(),
            float(payment.amount),
        ]
        for payment in report["export_rows"]
    ]
    last_row = write_finance_table(
        sheet,
        6,
        ["Date", "Receipt", "Status", "Received By", "Student", "Class", "Division", "Invoice", "Invoice Status", "Mode", "Amount"],
        collection_rows,
        amount_columns={11},
    )
    total_row = last_row + 1
    total_fill = PatternFill("solid", fgColor="DCFCE7")
    total_font = Font(bold=True, color="0F172A")
    thin = Side(style="thin", color="CBD5E1")
    border = Border(left=thin, right=thin, top=thin, bottom=thin)
    sheet.merge_cells(start_row=total_row, start_column=1, end_row=total_row, end_column=10)
    sheet.cell(row=total_row, column=1, value="Collection Total")
    for column in range(1, 12):
        cell = sheet.cell(row=total_row, column=column)
        cell.fill = total_fill
        cell.font = total_font
        cell.border = border
        cell.alignment = Alignment(horizontal="center", vertical="center")
    sheet.cell(row=total_row, column=1).alignment = Alignment(horizontal="left", vertical="center")
    sheet.cell(row=total_row, column=11, value=float(report["total_collection"]))
    sheet.cell(row=total_row, column=11).number_format = '#,##0.00'
    for col, width in enumerate([16, 22, 14, 24, 34, 22, 22, 28, 16, 16, 18], start=1):
        sheet.column_dimensions[get_column_letter(col)].width = width
    sheet.freeze_panes = "A7"

    buffer = BytesIO()
    workbook.save(buffer)
    buffer.seek(0)
    response = HttpResponse(
        buffer.getvalue(),
        content_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
    )
    stamp = timezone.localtime().strftime("%Y%m%d_%H%M")
    response["Content-Disposition"] = f'attachment; filename="Fee-Collections-{stamp}.xlsx"'
    return response


def safe_excel_sheet_title(value, fallback="Division"):
    title = "".join(character if character not in r'[]:*?/\\' else "-" for character in str(value or fallback)).strip()
    return (title or fallback)[:31]


def safe_excel_filename_part(value, fallback="Division"):
    safe_value = "".join(
        character if character.isalnum() or character in (" ", "-", "_") else "-"
        for character in str(value or fallback)
    ).strip()
    return "-".join(safe_value.split()) or fallback


def write_fee_student_detail_sheet(sheet, title, subtitle, filter_text, student_rows):
    write_finance_sheet_title(sheet, title, subtitle, 11)
    sheet.merge_cells(start_row=4, start_column=1, end_row=4, end_column=11)
    sheet.cell(row=4, column=1, value=filter_text).font = Font(italic=True, color="64748B")
    rows = [
        [
            row["class_label"],
            row["batch_label"],
            row["admission_number"],
            row["roll_number"],
            row["student_name"],
            row["parent_mobile"],
            float(row["total_amount"]),
            float(row["paid_amount"]),
            float(row["pending_amount"]),
            row["last_payment_date"].strftime("%d-%m-%Y") if row["last_payment_date"] else "",
            row["status"].title(),
        ]
        for row in student_rows
    ]
    last_row = write_finance_table(
        sheet,
        6,
        ["Class", "Division", "Admission No", "Roll No", "Student Name", "Parent Mobile", "Total Fees", "Total Collected", "Total Pending", "Last Payment", "Status"],
        rows,
        amount_columns={7, 8, 9},
    )
    total_row = last_row + 1
    total_fee = sum((row["total_amount"] for row in student_rows), Decimal("0.00"))
    total_collected = sum((row["paid_amount"] for row in student_rows), Decimal("0.00"))
    total_pending = sum((row["pending_amount"] for row in student_rows), Decimal("0.00"))
    thin = Side(style="thin", color="CBD5E1")
    border = Border(left=thin, right=thin, top=thin, bottom=thin)
    total_fill = PatternFill("solid", fgColor="DCFCE7")
    total_font = Font(bold=True, color="0F172A")
    center = Alignment(horizontal="center", vertical="center")
    left = Alignment(horizontal="left", vertical="center")
    for column in range(1, 12):
        cell = sheet.cell(row=total_row, column=column)
        cell.fill = total_fill
        cell.font = total_font
        cell.border = border
        cell.alignment = center
    sheet.merge_cells(start_row=total_row, start_column=1, end_row=total_row, end_column=6)
    sheet.cell(row=total_row, column=1, value="Grand Total")
    sheet.cell(row=total_row, column=1).fill = total_fill
    sheet.cell(row=total_row, column=1).font = total_font
    sheet.cell(row=total_row, column=1).border = border
    sheet.cell(row=total_row, column=1).alignment = left
    for column, value in ((7, total_fee), (8, total_collected), (9, total_pending)):
        cell = sheet.cell(row=total_row, column=column, value=float(value))
        cell.fill = total_fill
        cell.font = total_font
        cell.border = border
        cell.alignment = center
        cell.number_format = '#,##0.00'
    widths = [22, 22, 16, 12, 30, 18, 18, 18, 18, 16, 14]
    for col, width in enumerate(widths, start=1):
        sheet.column_dimensions[get_column_letter(col)].width = width
    sheet.freeze_panes = "A7"


def fee_report_filter_text(report):
    filters = report["filters"]
    return (
        f"Session: {filters['academic_year'].name if filters['academic_year'] else 'All'} | "
        f"From: {filters['start_date_value'] or 'Any'} | "
        f"To: {filters['end_date_value'] or 'Any'} | "
        f"Status: {filters['status'] or 'All'}"
    )


def export_fee_student_detail_excel(report, institute):
    workbook = Workbook()
    sheet = workbook.active
    sheet.title = "Student Fee Detail"
    generated_label = timezone.localtime().strftime("%d-%m-%Y %I:%M %p")
    subtitle = f"{institute.name} | Generated {generated_label}"
    filters = report["filters"]
    title = "Student Wise Fee Detail"
    if filters["course"] or filters["batch"]:
        title = f"{filters['course'].name if filters['course'] else 'All Classes'} - {filters['batch'].name if filters['batch'] else 'All Divisions'}"
    write_fee_student_detail_sheet(sheet, title, subtitle, fee_report_filter_text(report), report["student_summary_rows"])
    buffer = BytesIO()
    workbook.save(buffer)
    buffer.seek(0)
    response = HttpResponse(
        buffer.getvalue(),
        content_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
    )
    stamp = timezone.localtime().strftime("%Y%m%d_%H%M")
    filters = report["filters"]
    batch_name = filters["batch"].name if filters["batch"] else "All Divisions"
    safe_batch_name = safe_excel_filename_part(batch_name)
    response["Content-Disposition"] = f'attachment; filename="{safe_batch_name}-Student-Fees-Details-{stamp}.xlsx"'
    return response


def export_all_batch_fee_details_excel(report, institute):
    workbook = Workbook()
    workbook.remove(workbook.active)
    generated_label = timezone.localtime().strftime("%d-%m-%Y %I:%M %p")
    subtitle = f"{institute.name} | Generated {generated_label}"
    filter_text = fee_report_filter_text(report)
    used_titles = set()
    for batch_row in report["class_summary_rows"]:
        student_rows = [
            row
            for row in report["student_summary_rows"]
            if row["course_id"] == batch_row["course_id"] and row["batch_id"] == batch_row["batch_id"]
        ]
        base_title = safe_excel_sheet_title(batch_row["batch_label"])
        sheet_title = base_title
        counter = 2
        while sheet_title in used_titles:
            suffix = f" {counter}"
            sheet_title = f"{base_title[:31 - len(suffix)]}{suffix}"
            counter += 1
        used_titles.add(sheet_title)
        sheet = workbook.create_sheet(sheet_title)
        title = f"{batch_row['class_label']} - {batch_row['batch_label']}"
        write_fee_student_detail_sheet(sheet, title, subtitle, filter_text, student_rows)
    if not workbook.worksheets:
        sheet = workbook.create_sheet("No Data")
        write_fee_student_detail_sheet(sheet, "No Division Fee Data", subtitle, filter_text, [])

    buffer = BytesIO()
    workbook.save(buffer)
    buffer.seek(0)
    response = HttpResponse(
        buffer.getvalue(),
        content_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
    )
    stamp = timezone.localtime().strftime("%Y%m%d_%H%M")
    response["Content-Disposition"] = f'attachment; filename="All-Divisions-Student-Fees-Details-{stamp}.xlsx"'
    return response


def export_fee_student_ledger_excel(report, institute):
    workbook = Workbook()
    sheet = workbook.active
    sheet.title = "Student Ledger"
    generated_label = timezone.localtime().strftime("%d-%m-%Y %I:%M %p")
    subtitle = f"{institute.name} | Generated {generated_label}"
    selected = report["selected_ledger"]
    title = f"Student Ledger - {selected['student_name']}" if selected else "Student Ledger"
    write_finance_sheet_title(sheet, title, subtitle, 8)

    thin = Side(style="thin", color="CBD5E1")
    border = Border(left=thin, right=thin, top=thin, bottom=thin)
    dark_font = Font(color="0F172A", bold=True)
    muted_font = Font(color="64748B", italic=True)
    white_font = Font(color="FFFFFF", bold=True)
    center = Alignment(horizontal="center", vertical="center")
    left = Alignment(horizontal="left", vertical="center")
    green_fill = PatternFill("solid", fgColor="DCFCE7")
    red_fill = PatternFill("solid", fgColor="FEE2E2")
    blue_fill = PatternFill("solid", fgColor="DBEAFE")
    header_fill = PatternFill("solid", fgColor="166534")

    filter_text = fee_report_filter_text(report)
    sheet.merge_cells(start_row=4, start_column=1, end_row=4, end_column=8)
    sheet.cell(row=4, column=1, value=filter_text).font = muted_font

    if not selected:
        sheet.merge_cells(start_row=6, start_column=1, end_row=6, end_column=8)
        sheet.cell(row=6, column=1, value="Search one student in the dashboard to export a focused ledger.").font = muted_font
    else:
        student_info = [
            ("Student Name", selected["student_name"]),
            ("Admission No", selected["admission_number"]),
            ("Roll No", selected["roll_number"] or "-"),
            ("Class / Division", f"{selected['class_label']} / {selected['batch_label']}"),
            ("Parent Mobile", selected["parent_mobile"] or "-"),
            ("Status", selected["status"].title()),
        ]
        for index, (label, value) in enumerate(student_info, start=1):
            row = 6 + ((index - 1) // 3)
            column = 1 + (((index - 1) % 3) * 2)
            sheet.cell(row=row, column=column, value=label).font = dark_font
            sheet.cell(row=row, column=column + 1, value=value)
            sheet.cell(row=row, column=column).alignment = left
            sheet.cell(row=row, column=column + 1).alignment = left

        summary_cards = [
            ("Total Fees", selected["total_amount"], blue_fill),
            ("Total Collected", selected["paid_amount"], green_fill),
            ("Total Pending", selected["pending_amount"], red_fill),
        ]
        for index, (label, value, fill) in enumerate(summary_cards, start=1):
            column = 1 + ((index - 1) * 2)
            sheet.merge_cells(start_row=9, start_column=column, end_row=9, end_column=column + 1)
            sheet.merge_cells(start_row=10, start_column=column, end_row=10, end_column=column + 1)
            sheet.cell(row=9, column=column, value=label).fill = fill
            sheet.cell(row=9, column=column).font = dark_font
            sheet.cell(row=9, column=column).alignment = center
            sheet.cell(row=10, column=column, value=float(value)).font = Font(size=13, bold=True, color="0F172A")
            sheet.cell(row=10, column=column).alignment = center
            sheet.cell(row=10, column=column).number_format = '#,##0.00'
            for row in (9, 10):
                for cell in sheet[row][column - 1:column + 1]:
                    cell.border = border

        invoice_rows = [
            [
                invoice.due_date.strftime("%d-%m-%Y") if invoice.due_date else "",
                format_invoice_title_with_class(invoice),
                invoice.category.name if invoice.category_id else "General",
                float(invoice.amount),
                invoice.get_status_display(),
            ]
            for invoice in report["ledger_invoice_rows"]
        ]
        invoice_last_row = write_finance_table(
            sheet,
            13,
            ["Due Date", "Invoice", "Category", "Amount", "Status"],
            invoice_rows,
            amount_columns={4},
        )
        invoice_total_row = invoice_last_row + 1
        sheet.merge_cells(start_row=invoice_total_row, start_column=1, end_row=invoice_total_row, end_column=3)
        sheet.cell(row=invoice_total_row, column=1, value="Invoice Total").font = dark_font
        sheet.cell(row=invoice_total_row, column=1).fill = blue_fill
        sheet.cell(row=invoice_total_row, column=1).alignment = left
        sheet.cell(row=invoice_total_row, column=4, value=float(sum((invoice.amount for invoice in report["ledger_invoice_rows"]), Decimal("0.00"))))
        sheet.cell(row=invoice_total_row, column=4).number_format = '#,##0.00'
        for column in range(1, 6):
            cell = sheet.cell(row=invoice_total_row, column=column)
            cell.fill = blue_fill
            cell.font = dark_font
            cell.border = border
            cell.alignment = center if column != 1 else left

        payment_start_row = invoice_total_row + 3
        sheet.merge_cells(start_row=payment_start_row - 1, start_column=1, end_row=payment_start_row - 1, end_column=8)
        sheet.cell(row=payment_start_row - 1, column=1, value="Payment Ledger").fill = header_fill
        sheet.cell(row=payment_start_row - 1, column=1).font = white_font
        sheet.cell(row=payment_start_row - 1, column=1).alignment = left
        payment_rows = [
            [
                payment.paid_on.strftime("%d-%m-%Y") if payment.paid_on else "",
                payment.receipt_number or "-",
                format_invoice_title_with_class(payment.invoice),
                payment.get_method_display(),
                payment.received_by.get_full_name() or payment.received_by.username if payment.received_by else "",
                float(payment.amount),
            ]
            for payment in report["ledger_payment_rows"]
        ]
        payment_last_row = write_finance_table(
            sheet,
            payment_start_row,
            ["Paid Date", "Receipt", "Invoice", "Mode", "Collected By", "Amount"],
            payment_rows,
            amount_columns={6},
        )
        payment_total_row = payment_last_row + 1
        sheet.merge_cells(start_row=payment_total_row, start_column=1, end_row=payment_total_row, end_column=5)
        sheet.cell(row=payment_total_row, column=1, value="Payment Total").font = dark_font
        sheet.cell(row=payment_total_row, column=1).fill = green_fill
        sheet.cell(row=payment_total_row, column=1).alignment = left
        sheet.cell(row=payment_total_row, column=6, value=float(sum((payment.amount for payment in report["ledger_payment_rows"]), Decimal("0.00"))))
        sheet.cell(row=payment_total_row, column=6).number_format = '#,##0.00'
        for column in range(1, 7):
            cell = sheet.cell(row=payment_total_row, column=column)
            cell.fill = green_fill
            cell.font = dark_font
            cell.border = border
            cell.alignment = center if column != 1 else left

    for col, width in enumerate([18, 24, 26, 18, 18, 18, 16, 16], start=1):
        sheet.column_dimensions[get_column_letter(col)].width = width
    sheet.freeze_panes = "A13"

    buffer = BytesIO()
    workbook.save(buffer)
    buffer.seek(0)
    response = HttpResponse(
        buffer.getvalue(),
        content_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
    )
    stamp = timezone.localtime().strftime("%Y%m%d_%H%M")
    filename_name = selected["student_name"] if selected else "Student"
    filename_admission = selected["admission_number"] if selected else "Ledger"
    response["Content-Disposition"] = (
        f'attachment; filename="{safe_excel_filename_part(filename_name)}-'
        f'{safe_excel_filename_part(filename_admission)}-Student-Ledger-{stamp}.xlsx"'
    )
    return response


@feature_required("reports.view")
def fee_collection_report(request):
    institute = get_current_institute(request)
    if not institute:
        messages.error(request, "Select an institute before opening reports.")
        return redirect("school_dashboard")

    export_format = (request.GET.get("export") or "").strip().lower()
    if export_format in {
        "all_batch_details",
        "student_detail",
        "student_ledger",
        "collections",
        "excel",
        "xlsx",
    }:
        if denied := _report_export_denied_response(request):
            return denied

    report = build_fee_collection_report(request, institute)
    if export_format == "all_batch_details":
        return export_all_batch_fee_details_excel(report, institute)
    if export_format == "student_detail":
        return export_fee_student_detail_excel(report, institute)
    if export_format == "student_ledger":
        return export_fee_student_ledger_excel(report, institute)
    if export_format == "collections":
        return export_fee_collections_excel(report, institute)
    if export_format in {"excel", "xlsx"}:
        return export_fee_report_excel(report, institute)

    record_generated_report(
        request,
        institute,
        GeneratedReport.ReportType.FEE_COLLECTION,
        "Fees Report Dashboard",
    )

    selected_academic_year = report["filters"]["academic_year"] or get_current_academic_year(request, institute)
    courses = Course.objects.filter(institute=institute, is_active=True)
    batches = Batch.objects.filter(institute=institute, is_active=True).prefetch_related("courses")
    categories = FeeCategory.objects.filter(institute=institute, is_active=True)
    if selected_academic_year:
        courses = courses.filter(academic_year=selected_academic_year)
        batches = batches.filter(academic_year=selected_academic_year)
        categories = categories.filter(academic_year=selected_academic_year)
    context = {
        **report,
        "courses": courses.order_by("name"),
        "batches": batches.order_by("name"),
        "categories": categories.order_by("name"),
        "academic_years": AcademicYear.objects.filter(institute=institute).order_by("-start_date", "-pk"),
        "payment_methods": Payment.Method.choices,
        "all_batches_export_query": urlencode(
            {**request.GET.dict(), "export": "all_batch_details"},
            doseq=True,
        ),
        "status_options": [
            ("", "All status"),
            ("PAID", "Paid"),
            ("PARTIAL", "Partial"),
            ("UNPAID", "Unpaid"),
            ("PENDING", "Pending only"),
        ],
        "current_institute": institute,
        "can_export_reports": user_has_features(request.user, ("reports.export",)),
        "month_options": [
            (1, "January"),
            (2, "February"),
            (3, "March"),
            (4, "April"),
            (5, "May"),
            (6, "June"),
            (7, "July"),
            (8, "August"),
            (9, "September"),
            (10, "October"),
            (11, "November"),
            (12, "December"),
        ],
    }
    return render(request, "institute_admin/fee_collection_report.html", context)


REPORT_URL_NAMES = {
    GeneratedReport.ReportType.STUDENT_ADMISSION: "student_admission_report",
    GeneratedReport.ReportType.INACTIVE_STUDENTS: "inactive_students_report",
    GeneratedReport.ReportType.PROFIT_LOSS: "profit_loss_report",
    GeneratedReport.ReportType.FEE_COLLECTION: "fee_collection_report",
}

REPORT_CRITERIA_LABELS = {
    "academic_year": "Session",
    "start_date": "From",
    "end_date": "To",
    "month": "Month",
    "course": "Class",
    "batch": "Division",
    "student": "Student",
    "category": "Fee category",
    "status": "Status",
    "method": "Payment mode",
    "receipt_number": "Receipt",
    "search": "Search",
    "student_status": "Student status",
    "gender": "Gender",
    "balance": "Balance",
}


def filtered_report_querydict(request):
    query_params = request.GET.copy()
    for ignored_key in ["export", "page"]:
        if ignored_key in query_params:
            del query_params[ignored_key]
    return query_params


def record_generated_report(request, institute, report_type, title):
    query_params = filtered_report_querydict(request)
    query_string = query_params.urlencode()
    criteria = {key: query_params.getlist(key) for key in query_params.keys()}
    user = request.user if request.user.is_authenticated else None
    generated_report, created = GeneratedReport.objects.get_or_create(
        institute=institute,
        created_by=user,
        report_type=report_type,
        query_string=query_string,
        defaults={
            "title": title,
            "criteria": criteria,
        },
    )
    if not created:
        generated_report.title = title
        generated_report.criteria = criteria
        generated_report.generation_count = F("generation_count") + 1
        generated_report.save(update_fields=["title", "criteria", "generation_count", "last_generated_at"])


def build_generated_report_item(generated_report):
    url_name = REPORT_URL_NAMES.get(generated_report.report_type)
    base_url = reverse(f"institute_admin:{url_name}") if url_name else ""
    query_string = generated_report.query_string
    open_url = f"{base_url}?{query_string}" if query_string else base_url
    export_query = f"{query_string}&export=excel" if query_string else "export=excel"
    criteria_items = []
    for key, values in generated_report.criteria.items():
        clean_values = [str(value).strip() for value in values if str(value).strip()]
        if not clean_values:
            continue
        label = REPORT_CRITERIA_LABELS.get(key, key.replace("_", " ").title())
        criteria_items.append(f"{label}: {', '.join(clean_values)}")
    return {
        "title": generated_report.title,
        "criteria_summary": criteria_items[:4] or ["Default criteria"],
        "extra_criteria_count": max(len(criteria_items) - 4, 0),
        "generated_by": generated_report.created_by.get_full_name() or generated_report.created_by.username
        if generated_report.created_by_id
        else "System",
        "last_generated_at": generated_report.last_generated_at,
        "generation_count": generated_report.generation_count,
        "open_url": open_url,
        "export_url": f"{base_url}?{export_query}" if base_url else "",
    }


@feature_required("reports.view")
def reports_dashboard(request):
    institute = get_current_institute(request)
    report_sections = [
        {
            "group": "Student Lifecycle",
            "accent": "cyan",
            "reports": [
                {
                    "title": "Student Admission Report",
                    "lifecycle_label": "Admissions / Intake",
                    "description": "Admission growth and admission quality analysis for new student intake by session, class, division and profile status.",
                    "icon": "bi-person-plus",
                    "priority": "Growth",
                    "export_label": "CSV/XLSX",
                    "url": reverse("institute_admin:student_admission_report"),
                    "filters": ["Admission date", "Session", "Class", "Division", "Student status", "Gender"],
                    "outputs": ["Admission trend", "Class strength", "Division strength", "Quality review", "Student details"],
                },
                {
                    "title": "Inactive / Left Students Report",
                    "lifecycle_label": "Exit / Closure",
                    "description": "Retention, exit, closure and pending fee recovery analysis for inactive, left, TC issued and completed students.",
                    "icon": "bi-person-dash",
                    "priority": "Closure",
                    "export_label": "CSV/XLSX",
                    "url": reverse("institute_admin:inactive_students_report"),
                    "filters": ["Exit date", "Session", "Class", "Division", "Exit status", "Balance"],
                    "outputs": ["Exit trend", "Leaving reasons", "Closure health", "Pending recovery", "Follow-up queue"],
                },
            ],
        },
        {
            "group": "Finance",
            "accent": "green",
            "reports": [
                {
                    "title": "Finance Report Dashboard",
                    "description": "Profit/loss, collection vs expense, expense summary and monthly finance trend in one report.",
                    "icon": "bi-graph-up-arrow",
                    "priority": "Core",
                    "export_label": "CSV/XLSX",
                    "url": reverse("institute_admin:profit_loss_report"),
                    "filters": ["Academic session", "Start date", "End date", "Month", "Class", "Division"],
                    "outputs": ["Profit/loss", "Collection vs expense", "Expense summary", "Monthly trend", "Payment mode split"],
                },
            ],
        },
        {
            "group": "Fees",
            "accent": "indigo",
            "reports": [
                {
                    "title": "Fees Report Dashboard",
                    "description": "Class-wise student fee summary with total, paid, pending, follow-up, collections and ledger in one report.",
                    "icon": "bi-cash-stack",
                    "priority": "Core",
                    "export_label": "CSV/XLSX",
                    "url": reverse("institute_admin:fee_collection_report"),
                    "filters": ["Academic session", "Class", "Division", "Student", "Status", "Payment mode"],
                    "outputs": ["Division-wise fee summary", "Student detail Excel", "Pending amount", "Collections", "Student ledger"],
                },
            ],
        },
    ]
    generated_reports = [
        build_generated_report_item(generated_report)
        for generated_report in GeneratedReport.objects.filter(institute=institute)
        .select_related("created_by")
        .order_by("-last_generated_at")[:10]
    ]
    connected_report_count = sum(
        1
        for section in report_sections
        for report in section["reports"]
        if report.get("url")
    )
    return render(
        request,
        "institute_admin/reports_dashboard.html",
        {
            "report_sections": report_sections,
            "generated_reports": generated_reports,
            "report_count": sum(len(section["reports"]) for section in report_sections),
            "connected_report_count": connected_report_count,
        },
    )


def normalize_report_choice(value, allowed_values):
    return value if value in allowed_values else ""


REPORT_PAGE_SIZE_OPTIONS = (25, 50, 100, 200)


def normalize_report_page_size(value, default=25):
    try:
        page_size = int((value or str(default)).strip())
    except ValueError:
        return default
    return page_size if page_size in REPORT_PAGE_SIZE_OPTIONS else default


def normalize_report_date_range(start_date_value, end_date_value, default_range=None):
    start_date = parse_date(start_date_value)
    end_date = parse_date(end_date_value)
    if not start_date and not end_date and default_range:
        start_date, end_date = default_range
    if start_date and end_date and start_date > end_date:
        start_date, end_date = end_date, start_date
    return start_date, end_date


def current_month_date_range(today):
    start_date = today.replace(day=1)
    next_month = date(today.year + (1 if today.month == 12 else 0), 1 if today.month == 12 else today.month + 1, 1)
    return start_date, next_month - timedelta(days=1)


def get_report_academic_year_selection(request, institute, academic_year_param, academic_year_id):
    academic_year_queryset = AcademicYear.objects.filter(institute=institute).order_by("-start_date", "-pk")
    if academic_year_param is None:
        selected_academic_year = get_current_academic_year(request, institute)
        selected_academic_year_id = str(selected_academic_year.pk) if selected_academic_year else ""
    elif academic_year_id and academic_year_id != "all":
        selected_academic_year = academic_year_queryset.filter(pk=academic_year_id).first()
        selected_academic_year_id = str(selected_academic_year.pk) if selected_academic_year else "all"
    else:
        selected_academic_year = None
        selected_academic_year_id = "all"
    return academic_year_queryset, selected_academic_year, selected_academic_year_id


def get_report_course_batch_selection(institute, selected_academic_year, course_id, batch_id):
    course_queryset = Course.objects.filter(institute=institute, is_active=True)
    batch_queryset = Batch.objects.filter(institute=institute, is_active=True).prefetch_related("courses")
    if selected_academic_year:
        course_queryset = course_queryset.filter(academic_year=selected_academic_year)
        batch_queryset = batch_queryset.filter(academic_year=selected_academic_year)
    course = course_queryset.filter(pk=course_id).first() if course_id else None
    batch = batch_queryset.filter(pk=batch_id).first() if batch_id else None
    return course, batch, course_queryset, batch_queryset


def get_report_filter_options(institute, academic_year):
    courses = Course.objects.filter(institute=institute, is_active=True)
    batches = Batch.objects.filter(institute=institute, is_active=True).prefetch_related("courses")
    if academic_year:
        courses = courses.filter(academic_year=academic_year)
        batches = batches.filter(academic_year=academic_year)
    return courses.order_by("name"), batches.order_by("name")


def apply_session_course_batch_filters(sessions, filters):
    if filters["course"]:
        sessions = sessions.filter(
            Q(enrollments__courses=filters["course"])
            | Q(enrollments__batch__courses=filters["course"])
        ).distinct()
    if filters["batch"]:
        sessions = sessions.filter(enrollments__batch=filters["batch"]).distinct()
    return sessions


def report_query_sets(request):
    query_params = request.GET.copy()
    query_params.pop("page", None)
    csv_params = query_params.copy()
    csv_params["export"] = "csv"
    excel_params = query_params.copy()
    excel_params["export"] = "excel"
    return {
        "query_params": query_params,
        "csv_export_query": urlencode(csv_params, doseq=True),
        "excel_export_query": urlencode(excel_params, doseq=True),
        "page_query": urlencode(query_params, doseq=True),
    }


def paginate_report_rows(request, rows, page_size):
    return Paginator(rows, page_size).get_page(request.GET.get("page"))


def get_student_admission_filter_state(request, institute):
    today = timezone.localdate()
    start_date_value = (request.GET.get("start_date") or "").strip()
    end_date_value = (request.GET.get("end_date") or "").strip()
    academic_year_param = request.GET.get("academic_year")
    academic_year_id = (academic_year_param or "").strip()
    course_id = (request.GET.get("course") or "").strip()
    batch_id = (request.GET.get("batch") or "").strip()
    status = normalize_report_choice(
        (request.GET.get("status") or "").strip(),
        set(StudentAcademicSession.Status.values),
    )
    student_status = normalize_report_choice(
        (request.GET.get("student_status") or "").strip(),
        set(StudentProfile.StudentStatus.values),
    )
    gender = normalize_report_choice(
        (request.GET.get("gender") or "").strip(),
        set(StudentProfile.Gender.values),
    )
    search = (request.GET.get("search") or "").strip()
    page_size_value = (request.GET.get("page_size") or "25").strip()

    current_year = get_current_academic_year(request, institute)
    default_range = (current_year.start_date, current_year.end_date) if current_year else current_month_date_range(today)
    start_date, end_date = normalize_report_date_range(start_date_value, end_date_value, default_range=default_range)
    _academic_year_queryset, selected_academic_year, selected_academic_year_id = get_report_academic_year_selection(
        request,
        institute,
        academic_year_param,
        academic_year_id,
    )
    course, batch, _course_queryset, _batch_queryset = get_report_course_batch_selection(
        institute,
        selected_academic_year,
        course_id,
        batch_id,
    )
    page_size = normalize_report_page_size(page_size_value)

    return {
        "start_date": start_date,
        "end_date": end_date,
        "start_date_value": start_date.isoformat() if start_date else "",
        "end_date_value": end_date.isoformat() if end_date else "",
        "academic_year": selected_academic_year,
        "academic_year_id": selected_academic_year_id,
        "course": course,
        "course_id": str(course.pk) if course else "",
        "batch": batch,
        "batch_id": str(batch.pk) if batch else "",
        "status": status,
        "student_status": student_status,
        "gender": gender,
        "search": search,
        "page_size": page_size,
    }


def get_admission_session_queryset(institute, filters, *, with_prefetches=True):
    sessions = StudentAcademicSession.objects.filter(institute=institute)
    if with_prefetches:
        sessions = sessions.select_related(
            "student",
            "student__user",
            "student__user__profile",
            "academic_year",
        ).prefetch_related(
            Prefetch(
                "enrollments",
                queryset=StudentEnrollment.objects.exclude(
                    status=StudentEnrollment.Status.CANCELLED,
                ).select_related("batch").prefetch_related("courses", "batch__courses"),
            )
        )
    if filters["academic_year"]:
        sessions = sessions.filter(academic_year=filters["academic_year"])
    if filters["start_date"]:
        sessions = sessions.filter(joined_on__gte=filters["start_date"])
    if filters["end_date"]:
        sessions = sessions.filter(joined_on__lte=filters["end_date"])
    sessions = apply_session_course_batch_filters(sessions, filters)
    if filters["status"]:
        sessions = sessions.filter(status=filters["status"])
    if filters["student_status"]:
        sessions = sessions.filter(student__student_status=filters["student_status"])
    if filters["gender"]:
        sessions = sessions.filter(student__gender=filters["gender"])
    if filters["search"]:
        query = filters["search"]
        sessions = sessions.filter(
            Q(admission_number__icontains=query)
            | Q(student__admission_number__icontains=query)
            | Q(student__user__first_name__icontains=query)
            | Q(student__user__last_name__icontains=query)
            | Q(student__user__username__icontains=query)
            | Q(student__user__email__icontains=query)
            | Q(student__user__profile__phone__icontains=query)
            | Q(student__father_name__icontains=query)
            | Q(student__mother_name__icontains=query)
            | Q(student__guardians__name__icontains=query)
            | Q(student__guardians__phone__icontains=query)
        ).distinct()
    return sessions.order_by("-joined_on", "-pk")


def admission_session_labels(session):
    class_names = []
    batch_names = []
    for enrollment in session.enrollments.all():
        if enrollment.batch_id and enrollment.batch.institute_id == session.institute_id:
            batch_names.append(enrollment.batch.name)
            enrollment_courses = [
                course
                for course in enrollment.courses.all()
                if course.institute_id == session.institute_id
                and course.academic_year_id == session.academic_year_id
            ]
            class_names.extend(course.name for course in enrollment_courses)
            if not enrollment_courses:
                class_names.extend(
                    course.name
                    for course in enrollment.batch.courses.all()
                    if course.institute_id == session.institute_id
                    and course.academic_year_id == session.academic_year_id
                )
    student = session.student
    if not class_names:
        class_names = [student.current_class or student.admission_class or "Unassigned"]
    return {
        "class_label": ", ".join(dict.fromkeys(class_names)) or "Unassigned",
        "batch_label": ", ".join(dict.fromkeys(batch_names)) or "Unassigned",
    }


def summarize_count_groups(groups):
    max_count = max((data["count"] for data in groups.values()), default=0)
    return [
        {
            "label": label,
            "count": data["count"],
            "percent": round((data["count"] / max_count) * 100, 1) if max_count else 0,
        }
        for label, data in sorted(groups.items(), key=lambda item: (-item[1]["count"], item[0]))
    ]


def first_group_or_none(groups):
    return groups[0] if groups else None


def admission_review_reasons(row):
    reasons = []
    if not (row.get("phone") or "").strip():
        reasons.append("Missing phone number")
    if row.get("class_label") == "Unassigned" or row.get("batch_label") == "Unassigned":
        reasons.append("Class or division not assigned")
    session = row["session"]
    student = row["student"]
    if session.status != StudentAcademicSession.Status.ACTIVE:
        reasons.append("Academic session is not active")
    if student.student_status != StudentProfile.StudentStatus.ACTIVE or not student.is_active or not student.user.is_active:
        reasons.append("Student profile is not active")
    return reasons


def build_admission_insight_messages(top_class, top_batch, top_month, review_count):
    if not top_class and not top_batch and not top_month:
        return ["No admissions found for the selected filters."]
    messages = []
    if top_class:
        messages.append(f"{top_class['label']} has the highest admissions with {top_class['count']} record(s).")
    if top_batch:
        messages.append(f"{top_batch['label']} is the strongest division with {top_batch['count']} admission(s).")
    if top_month:
        messages.append(f"{top_month['label']} is the highest admission month with {top_month['count']} admission(s).")
    messages.append(f"{review_count} admission record(s) need admin review.")
    return messages


def build_student_admission_report(request, institute, *, include_all_rows=True):
    filters = get_student_admission_filter_state(request, institute)
    class_groups = defaultdict(lambda: {"count": 0})
    batch_groups = defaultdict(lambda: {"count": 0})
    month_groups = defaultdict(lambda: {"count": 0})
    gender_groups = defaultdict(lambda: {"count": 0})
    status_groups = defaultdict(lambda: {"count": 0})
    student_status_groups = defaultdict(lambda: {"count": 0})
    status_labels = dict(StudentAcademicSession.Status.choices)
    student_status_labels = dict(StudentProfile.StudentStatus.choices)
    gender_labels = dict(StudentProfile.Gender.choices)
    report_queries = report_query_sets(request)

    if include_all_rows:
        sessions = list(get_admission_session_queryset(institute, filters, with_prefetches=True))
        rows = []
        for session in sessions:
            labels = admission_session_labels(session)
            student = session.student
            joined_on = session.joined_on or student.joined_on
            month_label = joined_on.strftime("%b %Y") if joined_on else "No Date"
            gender_label = gender_labels.get(student.gender, "Not Set")
            status_label = status_labels.get(session.status, session.status)
            student_status_label = student_status_labels.get(student.student_status, student.student_status)
            profile = getattr(student.user, "profile", None)
            row = {
                "session": session,
                "student": student,
                "joined_on": joined_on,
                "class_label": labels["class_label"],
                "batch_label": labels["batch_label"],
                "gender_label": gender_label,
                "status_label": status_label,
                "student_status_label": student_status_label,
                "phone": getattr(profile, "phone", ""),
            }
            row["review_reasons"] = admission_review_reasons(row)
            row["needs_review"] = bool(row["review_reasons"])
            rows.append(row)
            class_groups[labels["class_label"]]["count"] += 1
            batch_groups[labels["batch_label"]]["count"] += 1
            month_groups[month_label]["count"] += 1
            gender_groups[gender_label]["count"] += 1
            status_groups[status_label]["count"] += 1
            student_status_groups[student_status_label]["count"] += 1

        page_obj = paginate_report_rows(request, rows, filters["page_size"])
        review_rows = [row for row in rows if row["needs_review"]]
        admission_count = len(rows)
        active_count = sum(1 for row in rows if row["session"].status == StudentAcademicSession.Status.ACTIVE)
        missing_phone_count = sum(1 for row in rows if not (row["phone"] or "").strip())
        unassigned_class_batch_count = sum(
            1 for row in rows if row["class_label"] == "Unassigned" or row["batch_label"] == "Unassigned"
        )
        inactive_profile_or_session_count = sum(
            1
            for row in rows
            if row["session"].status != StudentAcademicSession.Status.ACTIVE
            or row["student"].student_status != StudentProfile.StudentStatus.ACTIVE
            or not row["student"].is_active
            or not row["student"].user.is_active
        )
        review_count = len(review_rows)
        top_review_rows = review_rows[:8]
    else:
        base_qs = get_admission_session_queryset(institute, filters, with_prefetches=False)
        session_rows = list(
            base_qs.values_list(
                "pk",
                "institute_id",
                "academic_year_id",
                "status",
                "joined_on",
                "student__joined_on",
                "student__gender",
                "student__student_status",
                "student__is_active",
                "student__user__is_active",
                "student__current_class",
                "student__admission_class",
                "student__user__profile__phone",
            )
        )
        # Load enrollments + course names cleanly via subqueries (no IN parameter limit).
        enr_by_session = defaultdict(list)
        enr_courses = defaultdict(list)
        batch_courses = defaultdict(list)
        if session_rows:
            session_id_subquery = base_qs.order_by().values("pk")
            enr_qs = (
                StudentEnrollment.objects.filter(academic_session_id__in=session_id_subquery)
                .exclude(status=StudentEnrollment.Status.CANCELLED)
            )
            enr_tuples = list(
                enr_qs.values_list(
                    "pk",
                    "academic_session_id",
                    "batch_id",
                    "batch__name",
                    "batch__institute_id",
                ).order_by("pk")
            )
            if enr_tuples:
                enr_id_subquery = enr_qs.values("pk")
                for eid, cname, cinst, cyear in (
                    StudentEnrollment.courses.through.objects.filter(studentenrollment_id__in=enr_id_subquery)
                    .order_by("course__name", "course_id")
                    .values_list("studentenrollment_id", "course__name", "course__institute_id", "course__academic_year_id")
                ):
                    enr_courses[eid].append((cname, cinst, cyear))
                batch_ids = list({row[2] for row in enr_tuples if row[2]})
                for bid, cname, cinst, cyear in (
                    Batch.courses.through.objects.filter(batch_id__in=batch_ids)
                    .order_by("course__name", "course_id")
                    .values_list("batch_id", "course__name", "course__institute_id", "course__academic_year_id")
                ):
                    batch_courses[bid].append((cname, cinst, cyear))
                for eid, sid, bid, bname, binst in enr_tuples:
                    enr_by_session[sid].append((eid, bid, bname, binst))

        light_rows = []
        active_count = 0
        missing_phone_count = 0
        unassigned_class_batch_count = 0
        inactive_profile_or_session_count = 0
        review_count = 0
        top_review_stubs = []

        for (
            sid,
            inst_id,
            ay_id,
            sess_status,
            sess_joined_on,
            stu_joined_on,
            gender,
            stu_status,
            stu_is_active,
            user_is_active,
            current_class,
            admission_class,
            phone,
        ) in session_rows:
            class_names = []
            batch_names = []
            for eid, bid, bname, binst in enr_by_session.get(sid, ()):
                if bid and binst == inst_id:
                    batch_names.append(bname)
                    matched_courses = [
                        cname for cname, cinst, cyear in enr_courses.get(eid, ())
                        if cinst == inst_id and cyear == ay_id
                    ]
                    if matched_courses:
                        class_names.extend(matched_courses)
                    else:
                        class_names.extend(
                            cname for cname, cinst, cyear in batch_courses.get(bid, ())
                            if cinst == inst_id and cyear == ay_id
                        )
            if not class_names:
                class_names = [current_class or admission_class or "Unassigned"]
            class_label = ", ".join(dict.fromkeys(class_names)) or "Unassigned"
            batch_label = ", ".join(dict.fromkeys(batch_names)) or "Unassigned"

            joined_on = sess_joined_on or stu_joined_on
            month_label = joined_on.strftime("%b %Y") if joined_on else "No Date"
            gender_label = gender_labels.get(gender, "Not Set")
            status_label = status_labels.get(sess_status, sess_status)
            student_status_label = student_status_labels.get(stu_status, stu_status)
            phone_val = phone or ""

            reasons = []
            if not phone_val.strip():
                reasons.append("Missing phone number")
                missing_phone_count += 1
            if class_label == "Unassigned" or batch_label == "Unassigned":
                reasons.append("Class or division not assigned")
                unassigned_class_batch_count += 1
            if sess_status != StudentAcademicSession.Status.ACTIVE:
                reasons.append("Academic session is not active")
            else:
                active_count += 1
            stu_inactive = (
                stu_status != StudentProfile.StudentStatus.ACTIVE
                or not stu_is_active
                or not user_is_active
            )
            if stu_inactive:
                reasons.append("Student profile is not active")
            if sess_status != StudentAcademicSession.Status.ACTIVE or stu_inactive:
                inactive_profile_or_session_count += 1

            stub = {
                "session_id": sid,
                "joined_on": joined_on,
                "class_label": class_label,
                "batch_label": batch_label,
                "gender_label": gender_label,
                "status_label": status_label,
                "student_status_label": student_status_label,
                "phone": phone_val,
                "review_reasons": reasons,
                "needs_review": bool(reasons),
            }
            light_rows.append(stub)
            if reasons:
                review_count += 1
                if len(top_review_stubs) < 8:
                    top_review_stubs.append(stub)

            class_groups[class_label]["count"] += 1
            batch_groups[batch_label]["count"] += 1
            month_groups[month_label]["count"] += 1
            gender_groups[gender_label]["count"] += 1
            status_groups[status_label]["count"] += 1
            student_status_groups[student_status_label]["count"] += 1

        admission_count = len(light_rows)
        page_obj = paginate_report_rows(request, light_rows, filters["page_size"])

        needed_ids = {s["session_id"] for s in page_obj.object_list} | {s["session_id"] for s in top_review_stubs}
        hydrated_map = {}
        if needed_ids:
            hydrated_qs = (
                StudentAcademicSession.objects.filter(pk__in=needed_ids)
                .select_related("student", "student__user", "student__user__profile", "academic_year")
                .prefetch_related(
                    Prefetch(
                        "enrollments",
                        queryset=StudentEnrollment.objects.exclude(
                            status=StudentEnrollment.Status.CANCELLED,
                        ).select_related("batch").prefetch_related("courses", "batch__courses"),
                    )
                )
            )
            hydrated_map = {obj.pk: obj for obj in hydrated_qs}

        def _hydrate(stub):
            session = hydrated_map.get(stub["session_id"])
            if not session:
                return None
            return {
                "session": session,
                "student": session.student,
                "joined_on": stub["joined_on"],
                "class_label": stub["class_label"],
                "batch_label": stub["batch_label"],
                "gender_label": stub["gender_label"],
                "status_label": stub["status_label"],
                "student_status_label": stub["student_status_label"],
                "phone": stub["phone"],
                "review_reasons": stub["review_reasons"],
                "needs_review": stub["needs_review"],
            }

        hydrated_page_rows = [r for r in (_hydrate(s) for s in page_obj.object_list) if r is not None]
        page_obj.object_list = hydrated_page_rows
        top_review_rows = [r for r in (_hydrate(s) for s in top_review_stubs) if r is not None]
        rows = hydrated_page_rows

    class_summary = summarize_count_groups(class_groups)
    batch_summary = summarize_count_groups(batch_groups)
    month_summary = summarize_count_groups(month_groups)
    gender_summary = summarize_count_groups(gender_groups)
    status_summary = summarize_count_groups(status_groups)
    student_status_summary = summarize_count_groups(student_status_groups)
    top_class = first_group_or_none(class_summary)
    top_batch = first_group_or_none(batch_summary)
    top_month = first_group_or_none(month_summary)
    return {
        "filters": filters,
        "rows": rows,
        "page_obj": page_obj,
        "admission_count": admission_count,
        "active_count": active_count,
        "missing_phone_count": missing_phone_count,
        "unassigned_class_batch_count": unassigned_class_batch_count,
        "inactive_profile_or_session_count": inactive_profile_or_session_count,
        "review_count": review_count,
        "review_rows": top_review_rows,
        "class_groups": class_summary,
        "batch_groups": batch_summary,
        "month_groups": month_summary,
        "gender_groups": gender_summary,
        "status_groups": status_summary,
        "student_status_groups": student_status_summary,
        "top_class": top_class,
        "top_batch": top_batch,
        "top_month": top_month,
        "insight_messages": build_admission_insight_messages(top_class, top_batch, top_month, review_count),
        "csv_export_query": report_queries["csv_export_query"],
        "excel_export_query": report_queries["excel_export_query"],
        "page_query": report_queries["page_query"],
    }


def admission_report_filter_labels(report):
    filters = report["filters"]
    return [
        f"Session: {filters['academic_year'].name if filters['academic_year'] else 'All'}",
        f"From: {filters['start_date_value'] or 'Any'}",
        f"To: {filters['end_date_value'] or 'Any'}",
        f"Class: {filters['course'].name if filters['course'] else 'All'}",
        f"Division: {filters['batch'].name if filters['batch'] else 'All'}",
        f"Session Status: {dict(StudentAcademicSession.Status.choices).get(filters['status'], 'All')}",
        f"Student Lifecycle Status: {dict(StudentProfile.StudentStatus.choices).get(filters['student_status'], 'All')}",
        f"Gender: {dict(StudentProfile.Gender.choices).get(filters['gender'], 'All')}",
        f"Search: {filters['search'] or 'All'}",
    ]


def report_export_filename(filename_prefix, extension):
    stamp = timezone.localtime().strftime("%Y%m%d_%H%M")
    return f"{filename_prefix}_{stamp}.{extension}"


def split_report_filter_label(label):
    if ": " not in label:
        return label, ""
    return label.split(": ", 1)


def export_report_csv(
    report_title,
    institute_name,
    filter_labels,
    summary_rows,
    table_columns,
    row_values,
    theme_color,
    filename_prefix,
):
    response = HttpResponse(content_type="text/csv; charset=utf-8")
    response["Content-Disposition"] = f'attachment; filename="{report_export_filename(filename_prefix, "csv")}"'
    writer = csv.writer(response)
    writer.writerow([report_title])
    writer.writerow(["Institute", institute_name])
    for label in filter_labels:
        title, value = split_report_filter_label(label)
        writer.writerow([title, value])
    writer.writerow([])
    for label, value in summary_rows:
        writer.writerow([label, value])
    writer.writerow([])
    writer.writerow(table_columns)
    for values in row_values:
        writer.writerow(values)
    return response


def export_report_excel(
    report_title,
    institute_name,
    filter_labels,
    summary_rows,
    table_columns,
    row_values,
    theme_color,
    filename_prefix,
    sheet_title="Report",
    summary_fill_color="E2E8F0",
    column_widths=None,
    left_aligned_columns=(),
):
    workbook = Workbook()
    sheet = workbook.active
    sheet.title = sheet_title
    dark = "0F172A"
    muted = "64748B"
    thin = Side(style="thin", color="CBD5E1")
    border = Border(left=thin, right=thin, top=thin, bottom=thin)
    center = Alignment(horizontal="center", vertical="center")
    left = Alignment(horizontal="left", vertical="center")
    column_count = len(table_columns)

    sheet.merge_cells(start_row=1, start_column=1, end_row=1, end_column=column_count)
    title_cell = sheet.cell(row=1, column=1, value=report_title)
    title_cell.font = Font(size=18, bold=True, color="FFFFFF")
    title_cell.fill = PatternFill("solid", fgColor=theme_color)
    title_cell.alignment = center
    sheet.row_dimensions[1].height = 30

    sheet.merge_cells(start_row=2, start_column=1, end_row=2, end_column=column_count)
    sheet.cell(
        row=2,
        column=1,
        value=f"{institute_name} | Generated {timezone.localtime().strftime('%d-%m-%Y %I:%M %p')}",
    ).font = Font(size=10, color=muted)
    sheet.cell(row=2, column=1).alignment = center

    sheet.merge_cells(start_row=4, start_column=1, end_row=4, end_column=column_count)
    sheet.cell(row=4, column=1, value=" | ".join(filter_labels)).font = Font(italic=True, color=muted)

    for index, (label, value) in enumerate(summary_rows, start=1):
        sheet.cell(row=6, column=index, value=label).font = Font(bold=True, color=dark)
        sheet.cell(row=6, column=index).fill = PatternFill("solid", fgColor=summary_fill_color)
        sheet.cell(row=6, column=index).alignment = center
        sheet.cell(row=6, column=index).border = border
        sheet.cell(row=7, column=index, value=value).font = Font(size=14, bold=True, color=dark)
        sheet.cell(row=7, column=index).alignment = center
        sheet.cell(row=7, column=index).border = border

    header_row = 9
    for index, column in enumerate(table_columns, start=1):
        cell = sheet.cell(row=header_row, column=index, value=column)
        cell.fill = PatternFill("solid", fgColor=dark)
        cell.font = Font(bold=True, color="FFFFFF")
        cell.alignment = center
        cell.border = border

    row_count = 0
    for row_index, values in enumerate(row_values, start=header_row + 1):
        row_count += 1
        for col_index, value in enumerate(values, start=1):
            cell = sheet.cell(row=row_index, column=col_index, value=value)
            cell.border = border
            cell.alignment = left if col_index in left_aligned_columns else center

    widths = column_widths or [18] * column_count
    for index, width in enumerate(widths, start=1):
        sheet.column_dimensions[get_column_letter(index)].width = width
    sheet.freeze_panes = "A10"
    sheet.auto_filter.ref = f"A9:{get_column_letter(column_count)}{max(10, header_row + row_count)}"
    buffer = BytesIO()
    workbook.save(buffer)
    buffer.seek(0)
    response = HttpResponse(
        buffer.getvalue(),
        content_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
    )
    response["Content-Disposition"] = f'attachment; filename="{report_export_filename(filename_prefix, "xlsx")}"'
    return response


STUDENT_ADMISSION_EXPORT_COLUMNS = [
    "Admission Date",
    "Admission No.",
    "Student",
    "Username",
    "Phone",
    "Class",
    "Division",
    "Session",
    "Session Status",
    "Student Status",
    "Gender",
    "Review Notes",
]


def student_admission_summary_rows(report):
    return [
        ("Total Admissions", report["admission_count"]),
        ("Active Admissions", report["active_count"]),
        ("Classes", len(report["class_groups"])),
        ("Divisions", len(report["batch_groups"])),
    ]


def student_admission_export_row_values(report, date_format):
    for row in report["rows"]:
        student = row["student"]
        yield [
            row["joined_on"].strftime(date_format) if row["joined_on"] else "",
            row["session"].admission_number,
            student.user.get_full_name() or student.user.username,
            student.user.username,
            row["phone"],
            row["class_label"],
            row["batch_label"],
            row["session"].academic_year.name,
            row["status_label"],
            row["student_status_label"],
            row["gender_label"],
            ", ".join(row["review_reasons"]),
        ]


def export_student_admission_csv(report, institute):
    return export_report_csv(
        "Student Admission Report",
        institute.name,
        admission_report_filter_labels(report),
        student_admission_summary_rows(report)[:2],
        STUDENT_ADMISSION_EXPORT_COLUMNS,
        student_admission_export_row_values(report, "%Y-%m-%d"),
        "0891B2",
        "student_admission_report",
    )


def export_student_admission_excel(report, institute):
    return export_report_excel(
        "Student Admission Report",
        institute.name,
        admission_report_filter_labels(report),
        student_admission_summary_rows(report),
        STUDENT_ADMISSION_EXPORT_COLUMNS,
        student_admission_export_row_values(report, "%d-%m-%Y"),
        "0891B2",
        "student_admission_report",
        sheet_title="Admissions",
        summary_fill_color="E0F2FE",
        column_widths=[16, 20, 28, 18, 16, 26, 24, 16, 16, 18, 14, 34],
        left_aligned_columns={3, 6, 7, 12},
    )


@feature_required("reports.view")
def student_admission_report(request):
    institute = get_current_institute(request)
    if not institute:
        messages.error(request, "Select an institute before opening reports.")
        return redirect("school_dashboard")

    export_format = (request.GET.get("export") or "").strip().lower()
    if export_format in {"csv", "excel", "xlsx"}:
        if denied := _report_export_denied_response(request):
            return denied

    report = build_student_admission_report(
        request,
        institute,
        include_all_rows=export_format in {"csv", "excel", "xlsx"},
    )
    if export_format == "csv":
        return export_student_admission_csv(report, institute)
    if export_format in {"excel", "xlsx"}:
        return export_student_admission_excel(report, institute)

    record_generated_report(
        request,
        institute,
        GeneratedReport.ReportType.STUDENT_ADMISSION,
        "Student Admission Report",
    )

    filters = report["filters"]
    academic_years = get_cached_academic_years(institute.pk)
    courses, batches = get_report_filter_options(institute, filters["academic_year"])
    context = {
        **report,
        "current_institute": institute,
        "can_export_reports": user_has_features(request.user, ("reports.export",)),
        "academic_years": academic_years,
        "courses": courses,
        "batches": batches,
        "session_status_choices": StudentAcademicSession.Status.choices,
        "student_status_choices": StudentProfile.StudentStatus.choices,
        "gender_choices": StudentProfile.Gender.choices,
        "page_size_options": REPORT_PAGE_SIZE_OPTIONS,
    }
    return render(request, "institute_admin/student_admission_report.html", context)


INACTIVE_REPORT_STATUS_CHOICES = [
    ("", "All inactive / left records"),
    ("student_inactive", "Inactive Student"),
    ("left_school", "Left School"),
    ("tc_issued", "TC Issued"),
    ("passed_out", "Passed Out"),
    ("session_left", "Session Left"),
    ("session_completed", "Session Completed"),
    ("session_cancelled", "Session Cancelled"),
    ("login_inactive", "Login Inactive"),
]

INACTIVE_REPORT_BALANCE_CHOICES = [
    ("", "All balances"),
    ("with_due", "With Pending Balance"),
    ("clear", "No Pending Balance"),
    ("overdue", "Overdue Pending Balance"),
]

EARLY_EXIT_DAYS = 30


def get_inactive_student_filter_state(request, institute):
    start_date_value = (request.GET.get("start_date") or "").strip()
    end_date_value = (request.GET.get("end_date") or "").strip()
    date_mode = (request.GET.get("date_mode") or "").strip()
    academic_year_param = request.GET.get("academic_year")
    academic_year_id = (academic_year_param or "").strip()
    course_id = (request.GET.get("course") or "").strip()
    batch_id = (request.GET.get("batch") or "").strip()
    status_scope = normalize_report_choice(
        (request.GET.get("status") or "").strip(),
        {value for value, _label in INACTIVE_REPORT_STATUS_CHOICES},
    )
    balance_scope = normalize_report_choice(
        (request.GET.get("balance") or "").strip(),
        {value for value, _label in INACTIVE_REPORT_BALANCE_CHOICES},
    )
    search = (request.GET.get("search") or "").strip()
    page_size_value = (request.GET.get("page_size") or "25").strip()
    start_date, end_date = normalize_report_date_range(start_date_value, end_date_value)
    _academic_year_queryset, selected_academic_year, selected_academic_year_id = get_report_academic_year_selection(
        request,
        institute,
        academic_year_param,
        academic_year_id,
    )
    if selected_academic_year and date_mode != "session" and (start_date_value or end_date_value):
        selected_academic_year = None
        selected_academic_year_id = "all"
    if selected_academic_year and not start_date_value and not end_date_value:
        start_date = selected_academic_year.start_date
        end_date = selected_academic_year.end_date
        date_mode = "session"
    elif selected_academic_year and start_date == selected_academic_year.start_date and end_date == selected_academic_year.end_date:
        date_mode = "session"
    elif start_date or end_date:
        date_mode = "custom"
    else:
        date_mode = ""

    course, batch, _course_queryset, _batch_queryset = get_report_course_batch_selection(
        institute,
        selected_academic_year,
        course_id,
        batch_id,
    )
    page_size = normalize_report_page_size(page_size_value)
    return {
        "start_date": start_date,
        "end_date": end_date,
        "start_date_value": start_date.isoformat() if start_date else "",
        "end_date_value": end_date.isoformat() if end_date else "",
        "date_mode": date_mode,
        "academic_year": selected_academic_year,
        "academic_year_id": selected_academic_year_id,
        "course": course,
        "course_id": str(course.pk) if course else "",
        "batch": batch,
        "batch_id": str(batch.pk) if batch else "",
        "status": status_scope,
        "balance": balance_scope,
        "search": search,
        "page_size": page_size,
    }


def get_inactive_student_session_queryset(institute, filters):
    sessions = StudentAcademicSession.objects.select_related(
        "student",
        "student__user",
        "student__user__profile",
        "academic_year",
    ).prefetch_related(
        Prefetch(
            "enrollments",
            queryset=StudentEnrollment.objects.exclude(
                status=StudentEnrollment.Status.CANCELLED,
            ).select_related("batch").prefetch_related("courses", "batch__courses"),
        ),
        Prefetch(
            "fee_invoices",
            queryset=FeeInvoice.objects.exclude(
                status=FeeInvoice.Status.CANCELLED,
            ).prefetch_related("payments"),
            to_attr="report_fee_invoices",
        )
    ).filter(institute=institute)
    if filters["academic_year"]:
        sessions = sessions.filter(academic_year=filters["academic_year"])
    inactive_filter = (
        ~Q(status=StudentAcademicSession.Status.ACTIVE)
        | ~Q(student__student_status=StudentProfile.StudentStatus.ACTIVE)
        | Q(student__is_active=False)
        | Q(student__user__is_active=False)
    )
    sessions = sessions.filter(inactive_filter)
    sessions = apply_session_course_batch_filters(sessions, filters)
    status_scope = filters["status"]
    if status_scope == "student_inactive":
        sessions = sessions.filter(student__student_status=StudentProfile.StudentStatus.INACTIVE)
    elif status_scope == "left_school":
        sessions = sessions.filter(student__student_status=StudentProfile.StudentStatus.LEFT_SCHOOL)
    elif status_scope == "tc_issued":
        sessions = sessions.filter(student__tc_issue_date__isnull=False)
    elif status_scope == "passed_out":
        sessions = sessions.filter(student__student_status=StudentProfile.StudentStatus.PASSED_OUT)
    elif status_scope == "session_left":
        sessions = sessions.filter(status=StudentAcademicSession.Status.LEFT)
    elif status_scope == "session_completed":
        sessions = sessions.filter(status=StudentAcademicSession.Status.COMPLETED)
    elif status_scope == "session_cancelled":
        sessions = sessions.filter(status=StudentAcademicSession.Status.CANCELLED)
    elif status_scope == "login_inactive":
        sessions = sessions.filter(Q(student__is_active=False) | Q(student__user__is_active=False))
    if filters["search"]:
        query = filters["search"]
        sessions = sessions.filter(
            Q(admission_number__icontains=query)
            | Q(student__admission_number__icontains=query)
            | Q(student__user__first_name__icontains=query)
            | Q(student__user__last_name__icontains=query)
            | Q(student__user__username__icontains=query)
            | Q(student__user__profile__phone__icontains=query)
            | Q(student__father_name__icontains=query)
            | Q(student__mother_name__icontains=query)
            | Q(student__reason_for_leaving__icontains=query)
        ).distinct()
    return sessions.order_by("-student__date_of_leaving_school", "-student__tc_issue_date", "-joined_on", "-pk")


def inactive_student_event_date(session):
    student = session.student
    return student.date_of_leaving_school or student.tc_issue_date or session.joined_on


def inactive_status_label(session):
    student = session.student
    if student.student_status != StudentProfile.StudentStatus.ACTIVE:
        return student.get_student_status_display()
    if session.status != StudentAcademicSession.Status.ACTIVE:
        return session.get_status_display()
    if not student.is_active or not student.user.is_active:
        return "Login Inactive"
    return "Inactive"


def get_pending_invoice_summary(session, today):
    pending_amount = Decimal("0.00")
    pending_count = 0
    overdue_count = 0
    oldest_due_date = None
    invoices = getattr(session, "report_fee_invoices", None)
    if invoices is None:
        invoices = session.fee_invoices.exclude(status=FeeInvoice.Status.CANCELLED).prefetch_related("payments")
    for invoice in invoices:
        paid_amount = sum(payment.amount for payment in invoice.payments.all() if payment.status == Payment.Status.ACTIVE)
        due_amount = invoice.amount - paid_amount
        if due_amount <= 0:
            continue
        pending_amount += due_amount
        pending_count += 1
        if invoice.due_date and invoice.due_date < today:
            overdue_count += 1
            if oldest_due_date is None or invoice.due_date < oldest_due_date:
                oldest_due_date = invoice.due_date
    return pending_amount, pending_count, overdue_count, oldest_due_date


def summarize_amount_groups(groups):
    max_amount = max((data["amount"] for data in groups.values()), default=Decimal("0.00"))
    return [
        {
            "label": label,
            "count": data["count"],
            "amount": data["amount"],
            "percent": round((data["amount"] / max_amount) * 100, 1) if max_amount else 0,
        }
        for label, data in sorted(groups.items(), key=lambda item: (-item[1]["amount"], item[0]))
    ]


def inactive_balance_bucket(amount):
    if amount <= 0:
        return "No Pending Balance"
    if amount <= Decimal("1000.00"):
        return "Up to 1,000"
    if amount <= Decimal("5000.00"):
        return "1,001 to 5,000"
    return "Above 5,000"


def inactive_student_action_label(pending_amount, overdue_invoice_count):
    if overdue_invoice_count and pending_amount > 0:
        return "Call and settle overdue balance"
    if pending_amount > 0:
        return "Schedule fee closure"
    return "Archive after record check"


def inactive_student_has_tc(student):
    return bool(student.tc_issue_date)


def inactive_student_needs_tc_review(session):
    student = session.student
    left_status = (
        student.student_status == StudentProfile.StudentStatus.LEFT_SCHOOL
        or session.status == StudentAcademicSession.Status.LEFT
    )
    return left_status and not inactive_student_has_tc(student)


def inactive_closure_status_label(session, pending_amount, overdue_invoice_count):
    if pending_amount > 0:
        return "Fee Follow-up Needed"
    if inactive_student_needs_tc_review(session):
        return "TC/Record Review Needed"
    return "Ready to Archive"


def build_inactive_insight_messages(top_reason, top_exit_class, top_exit_batch, total_pending, ready_to_archive_count):
    if not top_reason and not top_exit_class and not top_exit_batch:
        return ["No inactive or left students found for the selected filters."]
    messages = []
    if top_reason:
        messages.append(f"{top_reason['label']} is the top exit reason with {top_reason['count']} record(s).")
    if top_exit_class:
        messages.append(f"{top_exit_class['label']} has the highest exits with {top_exit_class['count']} record(s).")
    if top_exit_batch:
        messages.append(f"{top_exit_batch['label']} has the highest division exits with {top_exit_batch['count']} record(s).")
    messages.append(f"{total_pending:.2f} pending amount requires fee follow-up.")
    messages.append(f"{ready_to_archive_count} student record(s) are ready to archive.")
    return messages


def report_query_with_params(base_params, **updates):
    params = base_params.copy()
    params.pop("page", None)
    for key, value in updates.items():
        if value in (None, ""):
            params.pop(key, None)
        else:
            params[key] = value
    return urlencode(params, doseq=True)


def build_inactive_students_report(request, institute):
    filters = get_inactive_student_filter_state(request, institute)
    sessions = list(get_inactive_student_session_queryset(institute, filters))
    today = timezone.localdate()
    rows = []
    reason_groups = defaultdict(lambda: {"count": 0})
    status_groups = defaultdict(lambda: {"count": 0})
    class_groups = defaultdict(lambda: {"count": 0})
    batch_groups = defaultdict(lambda: {"count": 0})
    month_groups = defaultdict(lambda: {"count": 0})
    balance_groups = defaultdict(lambda: {"count": 0, "amount": Decimal("0.00")})
    total_pending = Decimal("0.00")
    overdue_count = 0
    clear_count = 0
    pending_students_count = 0
    tc_issued_count = 0
    tc_pending_count = 0
    ready_to_archive_count = 0
    fee_followup_count = 0
    tc_record_review_count = 0

    for session in sessions:
        event_date = inactive_student_event_date(session)
        if filters["start_date"] and (not event_date or event_date < filters["start_date"]):
            continue
        if filters["end_date"] and (not event_date or event_date > filters["end_date"]):
            continue
        labels = admission_session_labels(session)
        pending_amount, pending_count, overdue_invoice_count, oldest_due_date = get_pending_invoice_summary(session, today)
        if filters["balance"] == "with_due" and pending_amount <= 0:
            continue
        if filters["balance"] == "clear" and pending_amount > 0:
            continue
        if filters["balance"] == "overdue" and overdue_invoice_count <= 0:
            continue
        student = session.student
        profile = getattr(student.user, "profile", None)
        status_label = inactive_status_label(session)
        reason = student.reason_for_leaving or status_label
        month_label = event_date.strftime("%b %Y") if event_date else "No Date"
        balance_bucket = inactive_balance_bucket(pending_amount)
        action_label = inactive_student_action_label(pending_amount, overdue_invoice_count)
        days_to_exit = (event_date - session.joined_on).days if event_date and session.joined_on else None
        is_early_exit = days_to_exit is not None and 0 <= days_to_exit <= EARLY_EXIT_DAYS
        has_tc = inactive_student_has_tc(student)
        needs_tc_review = inactive_student_needs_tc_review(session)
        closure_status_label = inactive_closure_status_label(session, pending_amount, overdue_invoice_count)
        row = {
            "session": session,
            "student": student,
            "event_date": event_date,
            "days_to_exit": days_to_exit,
            "is_early_exit": is_early_exit,
            "class_label": labels["class_label"],
            "batch_label": labels["batch_label"],
            "status_label": status_label,
            "reason": reason,
            "pending_amount": pending_amount,
            "pending_count": pending_count,
            "overdue_invoice_count": overdue_invoice_count,
            "oldest_due_date": oldest_due_date,
            "phone": getattr(profile, "phone", ""),
            "action_label": action_label,
            "has_tc": has_tc,
            "needs_tc_review": needs_tc_review,
            "closure_status_label": closure_status_label,
        }
        rows.append(row)
        total_pending += pending_amount
        if has_tc:
            tc_issued_count += 1
        if needs_tc_review:
            tc_pending_count += 1
        if overdue_invoice_count:
            overdue_count += 1
        if pending_amount > 0:
            pending_students_count += 1
            fee_followup_count += 1
        if pending_amount <= 0:
            clear_count += 1
        if closure_status_label == "Ready to Archive":
            ready_to_archive_count += 1
        elif closure_status_label == "TC/Record Review Needed":
            tc_record_review_count += 1
        reason_groups[reason]["count"] += 1
        status_groups[status_label]["count"] += 1
        class_groups[labels["class_label"]]["count"] += 1
        batch_groups[labels["batch_label"]]["count"] += 1
        month_groups[month_label]["count"] += 1
        balance_groups[balance_bucket]["count"] += 1
        balance_groups[balance_bucket]["amount"] += pending_amount

    rows.sort(key=lambda row: (row["event_date"] or date.min, row["pending_amount"], row["session"].pk), reverse=True)
    report_queries = report_query_sets(request)
    query_params = report_queries["query_params"]
    page_obj = paginate_report_rows(request, rows, filters["page_size"])
    top_due_rows = sorted(
        [row for row in rows if row["pending_amount"] > 0],
        key=lambda row: (row["overdue_invoice_count"] > 0, row["pending_amount"], row["overdue_invoice_count"], row["session"].pk),
        reverse=True,
    )[:8]
    early_exit_rows = sorted(
        [row for row in rows if row["is_early_exit"]],
        key=lambda row: (row["days_to_exit"], row["event_date"] or date.max, row["session"].pk),
    )[:8]
    reason_summary = summarize_count_groups(reason_groups)
    status_summary = summarize_count_groups(status_groups)
    class_summary = summarize_count_groups(class_groups)
    batch_summary = summarize_count_groups(batch_groups)
    month_summary = summarize_count_groups(month_groups)
    top_reason = first_group_or_none(reason_summary)
    top_status = first_group_or_none(status_summary)
    top_exit_class = first_group_or_none(class_summary)
    top_exit_batch = first_group_or_none(batch_summary)
    top_exit_month = first_group_or_none(month_summary)
    average_pending = total_pending / pending_students_count if pending_students_count else Decimal("0.00")
    return {
        "filters": filters,
        "rows": rows,
        "page_obj": page_obj,
        "inactive_count": len(rows),
        "early_exit_days": EARLY_EXIT_DAYS,
        "early_exit_count": sum(1 for row in rows if row["is_early_exit"]),
        "total_pending": total_pending,
        "average_pending": average_pending,
        "overdue_count": overdue_count,
        "clear_count": clear_count,
        "pending_students_count": pending_students_count,
        "tc_issued_count": tc_issued_count,
        "tc_pending_count": tc_pending_count,
        "fee_followup_count": fee_followup_count,
        "ready_to_archive_count": ready_to_archive_count,
        "tc_record_review_count": tc_record_review_count,
        "top_due_rows": top_due_rows,
        "early_exit_rows": early_exit_rows,
        "reason_groups": reason_summary,
        "status_groups": status_summary,
        "class_groups": class_summary,
        "batch_groups": batch_summary,
        "month_groups": month_summary,
        "top_reason": top_reason,
        "top_status": top_status,
        "top_exit_class": top_exit_class,
        "top_exit_batch": top_exit_batch,
        "top_exit_month": top_exit_month,
        "insight_messages": build_inactive_insight_messages(
            top_reason,
            top_exit_class,
            top_exit_batch,
            total_pending,
            ready_to_archive_count,
        ),
        "balance_groups": summarize_amount_groups(balance_groups),
        "csv_export_query": report_queries["csv_export_query"],
        "excel_export_query": report_queries["excel_export_query"],
        "page_query": report_queries["page_query"],
        "quick_all_query": report_query_with_params(query_params, balance=""),
        "quick_due_query": report_query_with_params(query_params, balance="with_due"),
        "quick_overdue_query": report_query_with_params(query_params, balance="overdue"),
        "quick_clear_query": report_query_with_params(query_params, balance="clear"),
        "quick_left_query": report_query_with_params(query_params, status="left_school"),
        "quick_tc_query": report_query_with_params(query_params, status="tc_issued"),
    }


def inactive_report_filter_labels(report):
    filters = report["filters"]
    return [
        f"Session: {filters['academic_year'].name if filters['academic_year'] else 'All'}",
        f"From: {filters['start_date_value'] or 'Any'}",
        f"To: {filters['end_date_value'] or 'Any'}",
        f"Class: {filters['course'].name if filters['course'] else 'All'}",
        f"Division: {filters['batch'].name if filters['batch'] else 'All'}",
        f"Status: {dict(INACTIVE_REPORT_STATUS_CHOICES).get(filters['status'], 'All inactive / left records')}",
        f"Balance: {dict(INACTIVE_REPORT_BALANCE_CHOICES).get(filters['balance'], 'All balances')}",
        f"Search: {filters['search'] or 'All'}",
    ]


INACTIVE_STUDENTS_EXPORT_COLUMNS = [
    "Left / Inactive Date",
    "Admission No.",
    "Student",
    "Phone",
    "Class",
    "Division",
    "Session",
    "Status",
    "Reason",
    "Pending Balance",
    "Pending Invoices",
    "Oldest Due Date",
    "Closure Status",
    "Recommended Action",
]


def inactive_students_csv_summary_rows(report):
    return [
        ("Students", report["inactive_count"]),
        ("Pending Balance", f"{report['total_pending']:.2f}"),
        ("Average Pending", f"{report['average_pending']:.2f}"),
        ("Overdue Cases", report["overdue_count"]),
        ("Clear Accounts", report["clear_count"]),
        ("TC Issued", report["tc_issued_count"]),
        ("TC Pending / Record Review", report["tc_pending_count"]),
        ("Fee Follow-up Needed", report["fee_followup_count"]),
        ("Ready to Archive", report["ready_to_archive_count"]),
    ]


def inactive_students_excel_summary_rows(report):
    return [
        ("Students", report["inactive_count"]),
        ("Pending Balance", float(report["total_pending"])),
        ("Average Pending", float(report["average_pending"])),
        ("Overdue Cases", report["overdue_count"]),
        ("Clear Accounts", report["clear_count"]),
        ("TC Issued", report["tc_issued_count"]),
        ("TC Pending", report["tc_pending_count"]),
        ("Fee Follow-up", report["fee_followup_count"]),
        ("Ready to Archive", report["ready_to_archive_count"]),
    ]


def inactive_students_export_row_values(report, date_format, amount_formatter):
    for row in report["rows"]:
        student = row["student"]
        yield [
            row["event_date"].strftime(date_format) if row["event_date"] else "",
            row["session"].admission_number,
            student.user.get_full_name() or student.user.username,
            row["phone"],
            row["class_label"],
            row["batch_label"],
            row["session"].academic_year.name,
            row["status_label"],
            row["reason"],
            amount_formatter(row["pending_amount"]),
            row["pending_count"],
            row["oldest_due_date"].strftime(date_format) if row["oldest_due_date"] else "",
            row["closure_status_label"],
            row["action_label"],
        ]


def export_inactive_students_csv(report, institute):
    return export_report_csv(
        "Inactive / Left Students Report",
        institute.name,
        inactive_report_filter_labels(report),
        inactive_students_csv_summary_rows(report),
        INACTIVE_STUDENTS_EXPORT_COLUMNS,
        inactive_students_export_row_values(report, "%Y-%m-%d", lambda amount: f"{amount:.2f}"),
        "991B1B",
        "inactive_left_students_report",
    )


def export_inactive_students_excel(report, institute):
    return export_report_excel(
        "Inactive / Left Students Report",
        institute.name,
        inactive_report_filter_labels(report),
        inactive_students_excel_summary_rows(report),
        INACTIVE_STUDENTS_EXPORT_COLUMNS,
        inactive_students_export_row_values(report, "%d-%m-%Y", float),
        "991B1B",
        "inactive_left_students_report",
        sheet_title="Inactive Students",
        summary_fill_color="FEE2E2",
        column_widths=[20, 20, 28, 16, 26, 24, 16, 18, 34, 18, 18, 16, 24, 30],
        left_aligned_columns={3, 5, 6, 9, 13, 14},
    )


@feature_required("reports.view")
def inactive_students_report(request):
    institute = get_current_institute(request)
    if not institute:
        messages.error(request, "Select an institute before opening reports.")
        return redirect("school_dashboard")

    export_format = (request.GET.get("export") or "").strip().lower()
    if export_format in {"csv", "excel", "xlsx"}:
        if denied := _report_export_denied_response(request):
            return denied

    report = build_inactive_students_report(request, institute)
    if export_format == "csv":
        return export_inactive_students_csv(report, institute)
    if export_format in {"excel", "xlsx"}:
        return export_inactive_students_excel(report, institute)

    record_generated_report(
        request,
        institute,
        GeneratedReport.ReportType.INACTIVE_STUDENTS,
        "Inactive / Left Students Report",
    )

    filters = report["filters"]
    academic_years = AcademicYear.objects.filter(institute=institute).order_by("-start_date", "-pk")
    courses, batches = get_report_filter_options(institute, filters["academic_year"])
    context = {
        **report,
        "current_institute": institute,
        "can_export_reports": user_has_features(request.user, ("reports.export",)),
        "academic_years": academic_years,
        "courses": courses,
        "batches": batches,
        "status_choices": INACTIVE_REPORT_STATUS_CHOICES,
        "balance_choices": INACTIVE_REPORT_BALANCE_CHOICES,
        "page_size_options": REPORT_PAGE_SIZE_OPTIONS,
    }
    return render(request, "institute_admin/inactive_students_report.html", context)


VISITOR_EXPORT_FIELD_OPTIONS = [
    ("visitor_name", "Visitor Name"),
    ("phone_number", "Phone Number"),
    ("id_card_number", "ID Card / Pass No"),
    ("meeting_with", "Meeting With"),
    ("total_person", "Total Persons"),
    ("visit_date", "Visit Date"),
    ("entry_time", "Entry Time"),
    ("exit_time", "Exit Time"),
    ("purpose", "Purpose"),
    ("attachment", "Attachment"),
    ("created_by", "Created By"),
    ("created_at", "Created Date"),
    ("updated_at", "Updated Date"),
]

VISITOR_EXPORT_DEFAULT_FIELDS = [
    "visitor_name",
    "phone_number",
    "meeting_with",
    "total_person",
    "visit_date",
    "entry_time",
    "exit_time",
    "purpose",
]


def get_visitor_export_field_keys(request):
    allowed_fields = {field for field, _label in VISITOR_EXPORT_FIELD_OPTIONS}
    selected_fields = [
        field
        for field in request.GET.getlist("columns")
        if field in allowed_fields
    ]
    return selected_fields or VISITOR_EXPORT_DEFAULT_FIELDS


def get_visitor_export_value(visitor, field, request=None):
    if field == "visitor_name":
        return visitor.visitor_name
    if field == "phone_number":
        return visitor.phone_number
    if field == "id_card_number":
        return visitor.id_card_number
    if field == "meeting_with":
        return visitor.meeting_with
    if field == "total_person":
        return visitor.total_person
    if field == "visit_date":
        return visitor.visit_date.strftime("%Y-%m-%d") if visitor.visit_date else ""
    if field == "entry_time":
        return visitor.entry_time.strftime("%H:%M") if visitor.entry_time else ""
    if field == "exit_time":
        return visitor.exit_time.strftime("%H:%M") if visitor.exit_time else ""
    if field == "purpose":
        return visitor.purpose
    if field == "attachment":
        if not visitor.attachment:
            return ""
        return request.build_absolute_uri(visitor.attachment.url) if request else visitor.attachment.url
    if field == "created_by":
        if not visitor.created_by:
            return ""
        return visitor.created_by.get_full_name() or visitor.created_by.username
    if field == "created_at":
        return timezone.localtime(visitor.created_at).strftime("%Y-%m-%d %H:%M") if visitor.created_at else ""
    if field == "updated_at":
        return timezone.localtime(visitor.updated_at).strftime("%Y-%m-%d %H:%M") if visitor.updated_at else ""
    return ""


@feature_required("operations.front_office_view", "operations.front_office_create", "operations.front_office_edit", "operations.front_office_update", "operations.front_office_delete", "operations.front_office_export", "operations.front_office_manage")
def visitor_list(request):
    institute = get_current_institute(request)
    academic_year = get_current_academic_year(request, institute)
    visitors = Visitor.objects.select_related("created_by").filter(institute=institute)
    visitors = filter_visitors_for_academic_year(visitors, academic_year)

    search_query = request.GET.get("search", "").strip()
    visit_date_filter = request.GET.get("visit_date", "").strip()

    if search_query:
        visitors = visitors.filter(
            Q(visitor_name__icontains=search_query)
            | Q(phone_number__icontains=search_query)
            | Q(id_card_number__icontains=search_query)
            | Q(meeting_with__icontains=search_query)
            | Q(purpose__icontains=search_query)
        )
    if visit_date_filter:
        visit_date = parse_date(visit_date_filter)
        if visit_date:
            visitors = visitors.filter(visit_date=visit_date)

    paginator = Paginator(visitors, 20)
    page_obj = paginator.get_page(request.GET.get("page"))
    return render(
        request,
        "institute_admin/visitor_list.html",
        {
            "visitors": page_obj.object_list,
            "page_obj": page_obj,
            "search_query": search_query,
            "visit_date_filter": visit_date_filter,
            "visitor_export_field_options": VISITOR_EXPORT_FIELD_OPTIONS,
            "visitor_export_default_fields": VISITOR_EXPORT_DEFAULT_FIELDS,
        },
    )


@feature_required("operations.front_office_export", "operations.front_office_view", "operations.front_office_manage")
def visitor_export(request):
    institute = get_current_institute(request)
    academic_year = get_current_academic_year(request, institute)
    visitors = Visitor.objects.select_related("created_by")
    if institute:
        visitors = visitors.filter(institute=institute)
    else:
        visitors = visitors.none()
    visitors = filter_visitors_for_academic_year(visitors, academic_year)

    search_query = request.GET.get("search", "").strip()
    start_date = parse_date(request.GET.get("start_date", "").strip())
    end_date = parse_date(request.GET.get("end_date", "").strip())

    if search_query:
        visitors = visitors.filter(
            Q(visitor_name__icontains=search_query)
            | Q(phone_number__icontains=search_query)
            | Q(id_card_number__icontains=search_query)
            | Q(meeting_with__icontains=search_query)
            | Q(purpose__icontains=search_query)
        )
    if start_date:
        visitors = visitors.filter(visit_date__gte=start_date)
    if end_date:
        visitors = visitors.filter(visit_date__lte=end_date)

    selected_fields = get_visitor_export_field_keys(request)
    field_labels = dict(VISITOR_EXPORT_FIELD_OPTIONS)
    columns = [field_labels[field] for field in selected_fields]

    response = HttpResponse(content_type="text/csv; charset=utf-8")
    stamp = timezone.localtime().strftime("%Y%m%d_%H%M")
    response["Content-Disposition"] = f'attachment; filename="visitor_export_{stamp}.csv"'
    response.write("\ufeff")

    writer = csv.writer(response)
    writer.writerow(columns)
    for visitor in visitors.order_by("-visit_date", "-entry_time", "-created_at"):
        writer.writerow([get_visitor_export_value(visitor, field, request) for field in selected_fields])

    return response


@feature_required("operations.front_office_create", "operations.front_office_manage")
def visitor_create(request):
    institute = get_current_institute(request)

    if request.method == "POST":
        form = VisitorForm(request.POST, request.FILES)
        if form.is_valid():
            visitor = form.save(commit=False)
            visitor.institute = institute
            visitor.created_by = request.user
            visitor.save()
            messages.success(request, "Visitor created successfully.")
            return close_popup_response()
    else:
        form = VisitorForm(
            initial={
                "visit_date": timezone.localdate().isoformat(),
                "entry_time": timezone.localtime().strftime("%H:%M"),
                "total_person": 1,
            },
        )

    return render(
        request,
        "institute_admin/visitor_form.html",
        {
            "form": form,
            "title": "Create Visitor",
            "button_text": "Save Entry",
        },
    )


@feature_required("operations.front_office_edit", "operations.front_office_update", "operations.front_office_manage")
def visitor_update(request, pk):
    institute = get_current_institute(request)
    visitor = get_object_or_404(Visitor, pk=pk, institute=institute)

    if request.method == "POST":
        form = VisitorForm(
            request.POST,
            request.FILES,
            instance=visitor,
        )
        if form.is_valid():
            form.save()
            messages.success(request, "Visitor updated successfully.")
            return close_popup_response()
    else:
        form = VisitorForm(instance=visitor)

    return render(
        request,
        "institute_admin/visitor_form.html",
        {
            "form": form,
            "title": "Edit Visitor",
            "button_text": "Update Entry",
            "visitor": visitor,
        },
    )


@feature_required("operations.front_office_delete", "operations.front_office_manage")
@require_POST
def visitor_delete(request, pk):
    institute = get_current_institute(request)
    visitor = get_object_or_404(Visitor, pk=pk, institute=institute)
    visitor.delete()
    messages.success(request, "Visitor deleted successfully.")
    return redirect("institute_admin:visitor_list")


@feature_required("operations.front_office_update", "operations.front_office_create", "operations.front_office_manage")
@require_POST
def lead_convert(request, pk):
    institute = get_current_institute(request)
    lead = get_object_or_404(
        Lead.objects.select_related(
            "interested_class",
            "interested_batch",
            "converted_student",
        ),
        pk=pk,
        institute=institute,
    )

    if lead.status == Lead.Status.CONVERTED or lead.converted_student_id:
        messages.warning(request, "This lead has already been converted.")
        return redirect("institute_admin:lead_list")

    course = lead.interested_class
    batch = lead.interested_batch
    if not course or not batch:
        messages.error(request, "Select an interested class and division before conversion.")
        return redirect("institute_admin:lead_list")
    if (
        course.institute_id != institute.pk
        or batch.institute_id != institute.pk
        or course.academic_year_id != batch.academic_year_id
        or not batch.courses.filter(pk=course.pk).exists()
    ):
        messages.error(request, "The selected class and division are not valid for conversion.")
        return redirect("institute_admin:lead_list")

    academic_year = course.academic_year
    joined_on = timezone.localdate()
    try:
        with transaction.atomic():
            admission_number, username = generate_student_login_credentials(
                institute,
                academic_year,
            )
            user = User(
                username=username,
                first_name=lead.first_name,
                last_name=lead.last_name,
                email=lead.email,
                is_active=True,
            )
            user.set_password("Student@123")
            user.save()
            UserProfile.objects.create(
                user=user,
                institute=institute,
                role=UserProfile.Role.STUDENT_PARENT,
                phone=lead.mobile_number,
            )

            student = StudentProfile.objects.create(
                institute=institute,
                academic_year=academic_year,
                user=user,
                admission_number=admission_number,
                joined_on=joined_on,
                is_active=True,
            )
            academic_session = StudentAcademicSession.objects.create(
                institute=institute,
                student=student,
                academic_year=academic_year,
                admission_number=admission_number,
                joined_on=joined_on,
                status=StudentAcademicSession.Status.ACTIVE,
            )
            enrollment = StudentEnrollment.objects.create(
                student=student,
                academic_session=academic_session,
                batch=batch,
                enrolled_on=joined_on,
                status=StudentEnrollment.Status.ACTIVE,
            )
            enrollment.courses.add(course)

            lead.status = Lead.Status.CONVERTED
            lead.converted_student = student
            lead.converted_at = timezone.now()
            lead.save(
                update_fields=[
                    "status",
                    "converted_student",
                    "converted_at",
                    "updated_at",
                ]
            )
            on_commit_email(send_student_welcome, student.pk, "Student@123")
    except IntegrityError:
        messages.error(
            request,
            "The lead could not be converted because the student account already exists.",
        )
        return redirect("institute_admin:lead_list")

    messages.success(
        request,
        f"{lead.full_name} converted successfully. Username: {username}",
    )
    return redirect("institute_admin:lead_list")


def refresh_invoice_status(invoice):
    paid_amount = sum(payment.amount for payment in invoice.payments.filter(status=Payment.Status.ACTIVE))
    if paid_amount >= invoice.amount:
        invoice.status = FeeInvoice.Status.PAID
    elif paid_amount > 0:
        invoice.status = FeeInvoice.Status.PARTIAL
    else:
        invoice.status = FeeInvoice.Status.UNPAID
    invoice.save(update_fields=["status"])
    return invoice


def get_student_enrollment_due_data(student_or_session):
    if isinstance(student_or_session, StudentAcademicSession):
        student_session = student_or_session
        student = student_session.student
        enrollments = student_session.enrollments.exclude(status=StudentEnrollment.Status.CANCELLED).select_related(
            "batch"
        ).prefetch_related("courses", "batch__courses")
    else:
        student_session = None
        student = student_or_session
        enrollments = student.enrollments.exclude(status=StudentEnrollment.Status.CANCELLED).select_related(
            "batch"
        ).prefetch_related("courses", "batch__courses")
    data = {}
    for enrollment in enrollments:
        payment_filter = {
            "invoice__student": student,
            "invoice__enrollment": enrollment,
            "status": Payment.Status.ACTIVE,
        }
        if student_session:
            payment_filter["invoice__academic_session"] = student_session
        paid_amount = Payment.objects.filter(
            **payment_filter,
        ).aggregate(total=Sum("amount"))["total"] or Decimal("0.00")
        due_amount = enrollment.total_course_fee - paid_amount
        if due_amount < 0:
            due_amount = Decimal("0.00")
        first_due_invoice = None
        pending_filter = {
            "student": student,
            "enrollment": enrollment,
            "status__in": [FeeInvoice.Status.UNPAID, FeeInvoice.Status.PARTIAL],
        }
        if student_session:
            pending_filter["academic_session"] = student_session
        pending_invoices = (
            FeeInvoice.objects.filter(
                **pending_filter,
            )
            .select_related("batch", "course", "enrollment", "enrollment__batch")
            .prefetch_related("payments", "batch__courses", "enrollment__courses", "enrollment__batch__courses")
            .order_by("-created_at", "-pk")
        )
        for invoice in pending_invoices:
            invoice_paid = sum(payment.amount for payment in invoice.payments.filter(status=Payment.Status.ACTIVE))
            invoice_due = invoice.amount - invoice_paid
            if invoice_due <= 0 or due_amount <= 0:
                continue
            collectable_due = min(invoice_due, due_amount)
            first_due_invoice = {
                "id": str(invoice.pk),
                "title": format_invoice_title_with_class(invoice),
                "amount": str(invoice.amount),
                "paid": str(invoice_paid),
                "due": str(collectable_due),
            }
            break
        data[str(enrollment.pk)] = {
            "title": format_enrollment_fee_title(enrollment),
            "total_fee": str(enrollment.total_course_fee),
            "paid": str(paid_amount),
            "due": str(due_amount),
            "invoice": first_due_invoice,
        }
    return data


def get_student_category_due_data(student_or_session):
    if isinstance(student_or_session, StudentAcademicSession):
        student_session = student_or_session
        student = student_session.student
    else:
        student_session = None
        student = student_or_session
    data = {}
    total_due = Decimal("0.00")
    extra_fee_category_ids = FeeInvoice.objects.filter(
        student=student,
        enrollment__isnull=True,
        category__isnull=False,
        status__in=[FeeInvoice.Status.UNPAID, FeeInvoice.Status.PARTIAL],
    )
    if student_session:
        extra_fee_category_ids = extra_fee_category_ids.filter(academic_session=student_session)
    categories = FeeCategory.objects.filter(
        institute=student.institute,
        is_active=True,
        pk__in=extra_fee_category_ids.values("category_id"),
    )
    if student_session:
        categories = categories.filter(academic_year=student_session.academic_year)
    for category in categories:
        invoice_filter = {
            "student": student,
            "category": category,
            "enrollment__isnull": True,
            "status__in": [FeeInvoice.Status.UNPAID, FeeInvoice.Status.PARTIAL],
        }
        if student_session:
            invoice_filter["academic_session"] = student_session
        invoices = (
            FeeInvoice.objects.filter(
                **invoice_filter,
            )
            .select_related("category")
            .prefetch_related("payments")
        )
        category_total = Decimal("0.00")
        category_paid = Decimal("0.00")
        first_due_invoice = None
        for invoice in invoices:
            paid_amount = sum(payment.amount for payment in invoice.payments.filter(status=Payment.Status.ACTIVE))
            due_amount = invoice.amount - paid_amount
            if due_amount < 0:
                due_amount = Decimal("0.00")
            if due_amount <= 0:
                continue
            category_total += invoice.amount
            category_paid += paid_amount
            total_due += due_amount
            if first_due_invoice is None:
                first_due_invoice = {
                    "id": str(invoice.pk),
                    "title": invoice.title,
                    "amount": str(invoice.amount),
                    "paid": str(paid_amount),
                    "due": str(due_amount),
                }

        category_due = category_total - category_paid
        if category_due < 0:
            category_due = Decimal("0.00")
        data[str(category.pk)] = {
            "name": category.name,
            "default_amount": str(category.default_amount),
            "total": str(category_total),
            "paid": str(category_paid),
            "due": str(category_due),
            "invoice": first_due_invoice,
        }

    return {
        "categories": data,
        "total_due": str(total_due),
    }


@login_required
def academic_year_switch(request):
    profile = getattr(request.user, "profile", None)
    if not profile or not profile.institute_id or (
        profile.role not in {UserProfile.Role.INSTITUTE_ADMIN, UserProfile.Role.TEACHER, UserProfile.Role.ACCOUNTANT}
        and not user_has_institute_panel_access(request.user)
    ):
        return redirect(reverse("school_dashboard"))
    institute = profile.institute
    if request.method == "POST":
        year_id = request.POST.get("academic_year_id", "").strip()
        academic_year = AcademicYear.objects.filter(pk=year_id, institute=institute).first() if year_id else None
        if academic_year:
            request.session["academic_year_id"] = academic_year.pk
            request._selected_academic_year = academic_year
            request._academic_year_context = None
            messages.success(request, f"Academic year changed to {academic_year.name}.")
    return redirect(request.META.get("HTTP_REFERER") or reverse("institute_admin:dashboard"))


def dashboard_financial_summary(institute, academic_year):
    session_table = connection.ops.quote_name(StudentAcademicSession._meta.db_table)
    enrollment_table = connection.ops.quote_name(StudentEnrollment._meta.db_table)
    enrollment_course_table = connection.ops.quote_name(
        StudentEnrollment.courses.through._meta.db_table
    )
    course_table = connection.ops.quote_name(Course._meta.db_table)
    batch_table = connection.ops.quote_name(Batch._meta.db_table)
    invoice_table = connection.ops.quote_name(FeeInvoice._meta.db_table)
    payment_table = connection.ops.quote_name(Payment._meta.db_table)
    sql = f"""
        WITH target_sessions AS (
            SELECT id
            FROM {session_table}
            WHERE institute_id = %s AND academic_year_id = %s
        ),
        enrollment_course_fees AS (
            SELECT sec.studentenrollment_id AS enrollment_id, SUM(c.fee_amount) AS total
            FROM {enrollment_course_table} sec
            INNER JOIN {course_table} c ON c.id = sec.course_id
            GROUP BY sec.studentenrollment_id
        ),
        enrollment_summary AS (
            SELECT
                se.academic_session_id AS session_id,
                SUM(
                    CASE
                        WHEN se.custom_fee_amount IS NOT NULL THEN se.custom_fee_amount
                        ELSE COALESCE(ecf.total, 0)
                    END
                ) AS enrollment_total,
                MIN(b.name) AS batch_name,
                MIN(se.enrolled_on) AS due_date
            FROM {enrollment_table} se
            INNER JOIN target_sessions ts ON ts.id = se.academic_session_id
            INNER JOIN {batch_table} b ON b.id = se.batch_id
            LEFT JOIN enrollment_course_fees ecf ON ecf.enrollment_id = se.id
            WHERE se.status <> %s
            GROUP BY se.academic_session_id
        ),
        invoice_summary AS (
            SELECT
                fi.academic_session_id AS session_id,
                SUM(fi.amount) AS invoiced_total,
                SUM(CASE WHEN fi.enrollment_id IS NULL THEN fi.amount ELSE 0 END) AS additional_total
            FROM {invoice_table} fi
            INNER JOIN target_sessions ts ON ts.id = fi.academic_session_id
            WHERE fi.status <> %s
            GROUP BY fi.academic_session_id
        ),
        payment_summary AS (
            SELECT fi.academic_session_id AS session_id, SUM(p.amount) AS paid_total
            FROM {payment_table} p
            INNER JOIN {invoice_table} fi ON fi.id = p.invoice_id
            INNER JOIN target_sessions ts ON ts.id = fi.academic_session_id
            WHERE p.status = %s AND fi.status <> %s
            GROUP BY fi.academic_session_id
        ),
        session_financial AS (
            SELECT
                ts.id AS session_id,
                CASE
                    WHEN COALESCE(es.enrollment_total, 0) > 0
                    THEN COALESCE(es.enrollment_total, 0) + COALESCE(ins.additional_total, 0)
                    ELSE COALESCE(ins.invoiced_total, 0)
                END AS total_fee,
                COALESCE(ps.paid_total, 0) AS paid_amount,
                es.batch_name,
                es.due_date
            FROM target_sessions ts
            LEFT JOIN enrollment_summary es ON es.session_id = ts.id
            LEFT JOIN invoice_summary ins ON ins.session_id = ts.id
            LEFT JOIN payment_summary ps ON ps.session_id = ts.id
        ),
        financial AS (
            SELECT
                session_id,
                total_fee,
                paid_amount,
                CASE WHEN total_fee > paid_amount THEN total_fee - paid_amount ELSE 0 END AS due_amount,
                batch_name,
                due_date
            FROM session_financial
        )
        SELECT
            0 AS row_type,
            NULL AS session_id,
            COALESCE(SUM(total_fee), 0) AS total_fee,
            COALESCE(SUM(paid_amount), 0) AS paid_amount,
            COALESCE(SUM(due_amount), 0) AS due_amount,
            NULL AS batch_name,
            NULL AS due_date
        FROM financial
        UNION ALL
        SELECT row_type, session_id, total_fee, paid_amount, due_amount, batch_name, due_date
        FROM (
            SELECT
                1 AS row_type,
                session_id,
                total_fee,
                paid_amount,
                due_amount,
                batch_name,
                due_date
            FROM financial
            WHERE due_amount > 0
            ORDER BY due_amount DESC, session_id
            LIMIT 6
        ) top_dues
        ORDER BY row_type, due_amount DESC
    """
    params = [
        institute.pk,
        academic_year.pk,
        StudentEnrollment.Status.CANCELLED,
        FeeInvoice.Status.CANCELLED,
        Payment.Status.ACTIVE,
        FeeInvoice.Status.CANCELLED,
    ]
    with connection.cursor() as cursor:
        cursor.execute(sql, params)
        rows = cursor.fetchall()

    total_row = rows[0]
    totals = {
        "invoice_amount": Decimal(str(total_row[2] or 0)),
        "paid_amount": Decimal(str(total_row[3] or 0)),
        "due_amount": Decimal(str(total_row[4] or 0)),
    }
    due_rows = [
        {
            "session_id": row[1],
            "due_amount": Decimal(str(row[4] or 0)),
            "batch_name": row[5],
            "due_date": date.fromisoformat(row[6]) if isinstance(row[6], str) else row[6],
        }
        for row in rows[1:]
    ]
    return totals, due_rows


def build_dashboard_summary(institute, academic_year, today):
    students = StudentAcademicSession.objects.filter(institute=institute, academic_year=academic_year)
    batches = Batch.objects.filter(institute=institute, academic_year=academic_year)
    courses = Course.objects.filter(institute=institute, academic_year=academic_year)
    invoices = FeeInvoice.objects.filter(
        institute=institute,
        academic_session__academic_year=academic_year,
    ).exclude(status=FeeInvoice.Status.CANCELLED)
    payments = Payment.objects.filter(
        status=Payment.Status.ACTIVE,
        invoice__institute=institute,
        invoice__academic_session__academic_year=academic_year,
    ).exclude(invoice__status=FeeInvoice.Status.CANCELLED)
    attendance = Attendance.objects.filter(
        date=today,
        batch__institute=institute,
        academic_session__academic_year=academic_year,
    )

    attendance_counts = attendance.aggregate(
        total=Count("pk"),
        present=Count("pk", filter=Q(status=Attendance.Status.PRESENT)),
        absent=Count("pk", filter=Q(status=Attendance.Status.ABSENT)),
        late=Count("pk", filter=Q(status=Attendance.Status.LATE)),
    )
    payment_totals = payments.aggregate(
        today_collection=Coalesce(
            Sum("amount", filter=Q(paid_on=today)),
            Value(Decimal("0.00"), output_field=DecimalField(max_digits=18, decimal_places=2)),
        ),
        month_collection=Coalesce(
            Sum("amount", filter=Q(paid_on__year=today.year, paid_on__month=today.month)),
            Value(Decimal("0.00"), output_field=DecimalField(max_digits=18, decimal_places=2)),
        ),
    )
    student_counts = students.aggregate(
        total=Count("pk"),
        active=Count(
            "pk",
            filter=active_student_session_filter(),
        ),
    )
    batch_counts = batches.aggregate(
        total=Count("pk"),
        active=Count("pk", filter=Q(is_active=True)),
    )
    staff_counts = UserProfile.objects.filter(institute=institute).aggregate(
        teachers=Count("pk", filter=Q(role=UserProfile.Role.TEACHER)),
        accountants=Count("pk", filter=Q(role=UserProfile.Role.ACCOUNTANT)),
    )

    financial_totals, top_due_rows = dashboard_financial_summary(institute, academic_year)
    due_sessions = StudentAcademicSession.objects.select_related(
        "student",
        "student__user",
    ).prefetch_related(
        "enrollments__batch",
        "enrollments__courses",
        "enrollments__batch__courses",
    ).in_bulk(row["session_id"] for row in top_due_rows)
    due_invoice_rows = []
    for row in top_due_rows:
        student_session = due_sessions[row["session_id"]]
        user = student_session.student.user
        active_enrollments = [
            enrollment
            for enrollment in student_session.enrollments.all()
            if enrollment.status != StudentEnrollment.Status.CANCELLED
        ]
        division_labels = [
            label
            for label in (format_enrollment_division_with_class(enrollment) for enrollment in active_enrollments)
            if label
        ]
        due_invoice_rows.append(
            {
                "student_name": user.get_full_name() or user.username,
                "title": ", ".join(dict.fromkeys(division_labels)) or row["batch_name"] or "Pending fees",
                "due_date": row["due_date"],
                "due_amount": row["due_amount"],
            }
        )

    invoice_amount = financial_totals["invoice_amount"]
    paid_amount = financial_totals["paid_amount"]
    attendance_total = attendance_counts["total"]
    return {
        "course_count": courses.count(),
        "batch_count": batch_counts["total"],
        "active_batch_count": batch_counts["active"],
        "student_count": student_counts["total"],
        "active_student_count": student_counts["active"],
        "teacher_count": staff_counts["teachers"],
        "accountant_count": staff_counts["accountants"],
        "invoice_count": invoices.count(),
        "invoice_amount": invoice_amount,
        "due_amount": financial_totals["due_amount"],
        "paid_amount": paid_amount,
        "collection_rate": round((paid_amount / invoice_amount) * 100, 1) if invoice_amount else 0,
        "today_attendance_count": attendance_total,
        "today_present_count": attendance_counts["present"],
        "today_absent_count": attendance_counts["absent"],
        "today_late_count": attendance_counts["late"],
        "attendance_rate": round((attendance_counts["present"] / attendance_total) * 100, 1)
        if attendance_total
        else 0,
        "today_collection": payment_totals["today_collection"],
        "month_collection": payment_totals["month_collection"],
        "due_invoice_rows": due_invoice_rows,
    }


@institute_admin_required
def dashboard(request):
    profile = getattr(request.user, "profile", None)
    institute = get_current_institute(request)
    academic_year = get_current_academic_year(request, institute)
    today = timezone.localdate()

    # Dedicated classroom-focused dashboard for Teacher-role users (zero finance clutter).
    if user_is_teaching_faculty(request.user) and not user_is_full_admin(request.user):
        from .teacher_dashboard_service import build_teacher_role_dashboard_context

        context = build_teacher_role_dashboard_context(request, institute, academic_year, today)
        return render(request, "institute_admin/teacher_dashboard.html", context)

    summary = get_dashboard_summary(institute.pk, academic_year.pk)
    if summary is None:
        summary = build_dashboard_summary(institute, academic_year, today)
        set_dashboard_summary(institute.pk, academic_year.pk, summary)

    students = StudentAcademicSession.objects.filter(institute=institute, academic_year=academic_year)
    recent_payments = Payment.objects.filter(
        status=Payment.Status.ACTIVE,
        invoice__institute=institute,
        invoice__academic_session__academic_year=academic_year,
    ).select_related(
        "invoice",
        "invoice__course",
        "invoice__batch",
        "invoice__enrollment",
        "invoice__enrollment__batch",
        "invoice__student",
        "invoice__student__user",
    ).prefetch_related(
        "invoice__batch__courses",
        "invoice__enrollment__courses",
        "invoice__enrollment__batch__courses",
    )

    latest_students = students.select_related("student", "student__user").order_by("-id")[:5]
    now = timezone.now()
    recent_notices = (
        Notice.objects.filter(institute=institute, academic_year=academic_year, is_published=True)
        .filter(Q(publish_at__isnull=True) | Q(publish_at__lte=now))
        .filter(Q(expires_at__isnull=True) | Q(expires_at__gte=now))[:5]
    )

    context = {
        "profile": profile,
        "institute": institute,
        "today": today,
        "recent_payments": recent_payments.order_by("-created_at", "-pk")[:5],
        "latest_students": latest_students,
        "recent_notices": recent_notices,
        "recent_homework": Homework.objects.filter(
            batch__institute=institute,
            batch__academic_year=academic_year,
        )[:5] if institute and academic_year else [],
        "recent_attendance": Attendance.objects.filter(
            batch__institute=institute,
            academic_session__academic_year=academic_year,
            batch__academic_year=academic_year,
        )[:5] if institute and academic_year else [],
    }
    context.update(summary)
    return render(request, "institute_admin/dashboard.html", context)


@feature_required("academics.classes_view", "academics.classes_create", "academics.classes_update", "academics.classes_delete", "academics.classes")
def course_list(request):
    institute = get_current_institute(request)
    academic_year = get_current_academic_year(request, institute)
    courses = Course.objects.select_related("institute").annotate(batch_count=Count("batches")).order_by("name", "pk")
    if institute:
        courses = courses.filter(institute=institute)
    if academic_year:
        courses = courses.filter(academic_year=academic_year)

    search_query = request.GET.get("search", "").strip()
    status_filter = request.GET.get("status", "").strip()

    if search_query:
        courses = courses.filter(name__icontains=search_query)

    if status_filter == "active":
        courses = courses.filter(is_active=True)
    elif status_filter == "inactive":
        courses = courses.filter(is_active=False)

    base_queryset = Course.objects.filter(institute=institute)
    batch_queryset = Batch.objects.filter(institute=institute).prefetch_related("courses")
    if academic_year:
        batch_queryset = batch_queryset.filter(academic_year=academic_year)
    if academic_year:
        base_queryset = base_queryset.filter(academic_year=academic_year)
        batch_queryset = batch_queryset.filter(academic_year=academic_year)
    page_obj, paginator, pagination_query = paginate_queryset(request, courses)
    context = {
        "courses": page_obj.object_list,
        "page_obj": page_obj,
        "paginator": paginator,
        "pagination_query": pagination_query,
        "pagination_label": "classes",
        "search_query": search_query,
        "status_filter": status_filter,
        "total_courses": base_queryset.count(),
        "active_courses": base_queryset.filter(is_active=True).count(),
        "inactive_courses": base_queryset.filter(is_active=False).count(),
        "total_batches": batch_queryset.count(),
        "is_school_institute": institute.institute_type == Institute.InstituteType.SCHOOL,
    }
    return render(request, "institute_admin/course_list.html", context)


@feature_required("academics.classes_create", "academics.classes")
def course_create(request):
    institute = get_current_institute(request)
    academic_year = get_current_academic_year(request, institute)
    if not institute:
        messages.error(request, "Select an institute before creating a class.")
        return redirect("institute_admin:course_list")

    if request.method == "POST":
        form = CourseForm(request.POST, institute=institute, academic_year=academic_year)
        if form.is_valid():
            course = form.save(commit=False)
            course.institute = institute
            course.academic_year = academic_year
            course.save()
            messages.success(request, "Class created successfully.")
            return close_popup_response()
    else:
        form = CourseForm(institute=institute, academic_year=academic_year)

    return render(
        request,
        "institute_admin/course_form.html",
        {
            "form": form,
            "title": "Create Class",
            "subtitle": "Add a class offered by your institute.",
            "button_text": "Save Class",
        },
    )


@require_POST
@feature_required("academics.classes_create", "academics.classes")
def course_bulk_create(request):
    institute = get_current_institute(request)
    academic_year = get_current_academic_year(request, institute)
    if not institute or not academic_year:
        messages.error(request, "Select an institute and academic session before bulk creating classes.")
        return redirect("institute_admin:course_list")
    if institute.institute_type != Institute.InstituteType.SCHOOL:
        messages.error(request, "Bulk class creation is available only for school institutes.")
        return redirect("institute_admin:course_list")

    try:
        rows = json.loads(request.POST.get("courses", "[]"))
    except json.JSONDecodeError:
        rows = []

    if not isinstance(rows, list):
        rows = []

    existing_names = {
        name.lower()
        for name in Course.objects.filter(institute=institute, academic_year=academic_year).values_list("name", flat=True)
    }
    seen_names = set()
    created_count = 0
    skipped_count = 0
    invalid_count = 0

    with transaction.atomic():
        for row in rows[:100]:
            if not isinstance(row, dict):
                invalid_count += 1
                continue
            name = str(row.get("name") or "").strip()
            if not name:
                invalid_count += 1
                continue
            normalized_name = name.lower()
            if normalized_name in existing_names or normalized_name in seen_names:
                skipped_count += 1
                continue
            try:
                fee_amount = Decimal(str(row.get("fee_amount") or "0")).quantize(Decimal("0.01"))
            except Exception:
                invalid_count += 1
                continue
            if fee_amount < 0:
                invalid_count += 1
                continue
            Course.objects.create(
                institute=institute,
                academic_year=academic_year,
                name=name,
                description=str(row.get("description") or "").strip(),
                duration=str(row.get("duration") or "").strip(),
                fee_amount=fee_amount,
                is_active=bool(row.get("is_active", True)),
            )
            seen_names.add(normalized_name)
            created_count += 1

    if created_count:
        messages.success(request, f"{created_count} class(es) created successfully.")
    if skipped_count:
        messages.warning(request, f"{skipped_count} duplicate class row(s) were skipped.")
    if invalid_count:
        messages.error(request, f"{invalid_count} invalid class row(s) were not created.")
    if not created_count and not skipped_count and not invalid_count:
        messages.error(request, "Add at least one class row before creating records.")
    return redirect("institute_admin:course_list")


@feature_required("academics.classes_update", "academics.classes")
def course_update(request, pk):
    institute = get_current_institute(request)
    academic_year = get_current_academic_year(request, institute)
    queryset = Course.objects.filter(institute=institute)
    if academic_year:
        queryset = queryset.filter(academic_year=academic_year)
    course = get_object_or_404(queryset, pk=pk)

    if request.method == "POST":
        form = CourseForm(request.POST, instance=course, institute=course.institute, academic_year=course.academic_year)
        if form.is_valid():
            form.save()
            messages.success(request, "Class updated successfully.")
            return close_popup_response()
    else:
        form = CourseForm(instance=course, institute=course.institute, academic_year=course.academic_year)

    return render(
        request,
        "institute_admin/course_form.html",
        {
            "form": form,
            "title": "Edit Class",
            "subtitle": "Update class details and active status.",
            "button_text": "Update Class",
        },
    )


@feature_required("academics.classes_delete", "academics.classes")
def course_delete(request, pk):
    institute = get_current_institute(request)
    academic_year = get_current_academic_year(request, institute)
    queryset = Course.objects.filter(institute=institute)
    if academic_year:
        queryset = queryset.filter(academic_year=academic_year)
    course = get_object_or_404(queryset, pk=pk)

    if request.method == "POST":
        if course.batches.exists():
            messages.error(request, "This class is used in divisions. Remove it from those divisions before deleting.")
        else:
            course.delete()
            messages.success(request, "Class deleted successfully.")

    return redirect("institute_admin:course_list")


@feature_required("academics.classes_view", "academics.classes_create", "academics.classes_update", "academics.classes_delete", "academics.classes")
def subject_list(request):
    institute = get_current_institute(request)
    academic_year = get_current_academic_year(request, institute)
    subjects = Subject.objects.select_related("institute", "academic_year")
    if institute:
        subjects = subjects.filter(institute=institute)
    if academic_year:
        subjects = subjects.filter(academic_year=academic_year)

    search_query = request.GET.get("search", "").strip()
    status_filter = request.GET.get("status", "").strip()

    if search_query:
        subjects = subjects.filter(Q(name__icontains=search_query) | Q(description__icontains=search_query))

    if status_filter == "active":
        subjects = subjects.filter(is_active=True)
    elif status_filter == "inactive":
        subjects = subjects.filter(is_active=False)

    base_queryset = Subject.objects.filter(institute=institute)
    if academic_year:
        base_queryset = base_queryset.filter(academic_year=academic_year)

    context = {
        "subjects": subjects,
        "search_query": search_query,
        "status_filter": status_filter,
        "total_subjects": base_queryset.count(),
        "active_subjects": base_queryset.filter(is_active=True).count(),
        "inactive_subjects": base_queryset.filter(is_active=False).count(),
    }
    return render(request, "institute_admin/subject_list.html", context)


@feature_required("academics.classes_create", "academics.classes")
def subject_create(request):
    institute = get_current_institute(request)
    academic_year = get_current_academic_year(request, institute)
    if not institute:
        messages.error(request, "Select an institute before creating a subject.")
        return redirect("institute_admin:subject_list")

    if request.method == "POST":
        form = SubjectForm(request.POST, institute=institute, academic_year=academic_year)
        if form.is_valid():
            subject = form.save(commit=False)
            subject.institute = institute
            subject.academic_year = academic_year
            subject.save()
            messages.success(request, "Subject created successfully.")
            return close_popup_response()
    else:
        form = SubjectForm(institute=institute, academic_year=academic_year)

    return render(
        request,
        "institute_admin/subject_form.html",
        {
            "form": form,
            "title": "Create Subject",
            "subtitle": "Add a subject for exams and academic work.",
            "button_text": "Save Subject",
        },
    )


@feature_required("academics.classes_update", "academics.classes")
def subject_update(request, pk):
    institute = get_current_institute(request)
    academic_year = get_current_academic_year(request, institute)
    queryset = Subject.objects.filter(institute=institute)
    if academic_year:
        queryset = queryset.filter(academic_year=academic_year)
    subject = get_object_or_404(queryset, pk=pk)

    if request.method == "POST":
        form = SubjectForm(request.POST, instance=subject, institute=subject.institute, academic_year=subject.academic_year)
        if form.is_valid():
            form.save()
            messages.success(request, "Subject updated successfully.")
            return close_popup_response()
    else:
        form = SubjectForm(instance=subject, institute=subject.institute, academic_year=subject.academic_year)

    return render(
        request,
        "institute_admin/subject_form.html",
        {
            "form": form,
            "title": "Edit Subject",
            "subtitle": "Update subject details and active status.",
            "button_text": "Update Subject",
        },
    )


@feature_required("academics.classes_delete", "academics.classes")
def subject_delete(request, pk):
    institute = get_current_institute(request)
    academic_year = get_current_academic_year(request, institute)
    queryset = Subject.objects.filter(institute=institute)
    if academic_year:
        queryset = queryset.filter(academic_year=academic_year)
    subject = get_object_or_404(queryset, pk=pk)

    if request.method == "POST":
        if subject.exams.exists():
            messages.error(request, "This subject is used in exams. Remove it from exams before deleting.")
        else:
            subject.delete()
            messages.success(request, "Subject deleted successfully.")

    return redirect("institute_admin:subject_list")


@feature_required("fees.view", "fees.collect")
def fee_category_list(request):
    institute = get_current_institute(request)
    academic_year = get_current_academic_year(request, institute)
    categories = FeeCategory.objects.select_related("institute").annotate(invoice_count=Count("invoices"))
    if institute:
        categories = categories.filter(institute=institute)
    if academic_year:
        categories = categories.filter(academic_year=academic_year)

    search_query = request.GET.get("search", "").strip()
    status_filter = request.GET.get("status", "").strip()

    if search_query:
        categories = categories.filter(name__icontains=search_query)

    if status_filter == "active":
        categories = categories.filter(is_active=True)
    elif status_filter == "inactive":
        categories = categories.filter(is_active=False)

    base_queryset = FeeCategory.objects.filter(institute=institute)
    if academic_year:
        base_queryset = base_queryset.filter(academic_year=academic_year)
    context = {
        "categories": categories,
        "search_query": search_query,
        "status_filter": status_filter,
        "total_categories": base_queryset.count(),
        "active_categories": base_queryset.filter(is_active=True).count(),
        "inactive_categories": base_queryset.filter(is_active=False).count(),
        "used_categories": base_queryset.filter(invoices__isnull=False).distinct().count(),
    }
    return render(request, "institute_admin/fee_category_list.html", context)


@feature_required("fees.collect")
def fee_category_create(request):
    institute = get_current_institute(request)
    academic_year = get_current_academic_year(request, institute)
    if not institute:
        messages.error(request, "Select an institute before creating a fee category.")
        return redirect("institute_admin:fee_category_list")

    if request.method == "POST":
        form = FeeCategoryForm(request.POST, institute=institute, academic_year=academic_year)
        if form.is_valid():
            category = form.save(commit=False)
            category.institute = institute
            category.academic_year = academic_year
            category.save()
            messages.success(request, "Fee category created successfully.")
            return close_popup_response()
    else:
        form = FeeCategoryForm(institute=institute, academic_year=academic_year)

    return render(
        request,
        "institute_admin/fee_category_form.html",
        {
            "form": form,
            "title": "Create Fee Category",
            "subtitle": "Add a dynamic fee head for your institute services.",
            "button_text": "Save Category",
        },
    )


@feature_required("fees.collect")
def fee_category_update(request, pk):
    institute = get_current_institute(request)
    academic_year = get_current_academic_year(request, institute)
    queryset = FeeCategory.objects.filter(institute=institute, academic_year=academic_year)
    category = get_object_or_404(queryset, pk=pk)

    if request.method == "POST":
        form = FeeCategoryForm(
            request.POST,
            institute=category.institute,
            academic_year=category.academic_year,
            instance=category,
        )
        if form.is_valid():
            form.save()
            messages.success(request, "Fee category updated successfully.")
            return close_popup_response()
    else:
        form = FeeCategoryForm(institute=category.institute, academic_year=category.academic_year, instance=category)

    return render(
        request,
        "institute_admin/fee_category_form.html",
        {
            "form": form,
            "title": "Edit Fee Category",
            "subtitle": "Update category name, default amount and status.",
            "button_text": "Update Category",
        },
    )


@feature_required("fees.collect")
def fee_category_delete(request, pk):
    institute = get_current_institute(request)
    academic_year = get_current_academic_year(request, institute)
    queryset = FeeCategory.objects.filter(institute=institute, academic_year=academic_year)
    category = get_object_or_404(queryset, pk=pk)

    if request.method == "POST":
        if category.invoices.exists():
            messages.error(request, "This category is used in invoices. Mark it inactive instead of deleting.")
        else:
            category.delete()
            messages.success(request, "Fee category deleted successfully.")

    return redirect("institute_admin:fee_category_list")


@feature_required("academics.classes_view", "academics.classes_create", "academics.classes_update", "academics.classes_delete", "academics.classes")
def batch_list(request):
    institute = get_current_institute(request)
    academic_year = get_current_academic_year(request, institute)
    batches = Batch.objects.select_related("institute").prefetch_related("courses", "teachers").order_by("name", "pk")
    if institute:
        batches = batches.filter(institute=institute)
    if academic_year:
        batches = batches.filter(academic_year=academic_year)

    search_query = request.GET.get("search", "").strip()
    course_filter = request.GET.get("course", "").strip()
    status_filter = request.GET.get("status", "").strip()

    if search_query:
        batches = batches.filter(
            Q(name__icontains=search_query)
            | Q(courses__name__icontains=search_query)
            | Q(timing__icontains=search_query)
        ).distinct()

    if course_filter:
        batches = batches.filter(courses__id=course_filter)

    if status_filter == "active":
        batches = batches.filter(is_active=True)
    elif status_filter == "inactive":
        batches = batches.filter(is_active=False)

    base_queryset = Batch.objects.filter(institute=institute)
    course_queryset = Course.objects.filter(institute=institute)
    if academic_year:
        base_queryset = base_queryset.filter(academic_year=academic_year)
        course_queryset = course_queryset.filter(academic_year=academic_year)

    page_obj, paginator, pagination_query = paginate_queryset(request, batches)
    context = {
        "batches": page_obj.object_list,
        "page_obj": page_obj,
        "paginator": paginator,
        "pagination_query": pagination_query,
        "pagination_label": "divisions",
        "courses": course_queryset,
        "search_query": search_query,
        "course_filter": course_filter,
        "status_filter": status_filter,
        "total_batches": base_queryset.count(),
        "active_batches": base_queryset.filter(is_active=True).count(),
        "inactive_batches": base_queryset.filter(is_active=False).count(),
        "total_courses": course_queryset.count(),
    }
    return render(request, "institute_admin/batch_list.html", context)


_WEEKDAY_LABELS = (
    ("monday", "Mon"),
    ("tuesday", "Tue"),
    ("wednesday", "Wed"),
    ("thursday", "Thu"),
    ("friday", "Fri"),
    ("saturday", "Sat"),
    ("sunday", "Sun"),
)


def _format_batch_schedule_summary(weekly_timetable):
    if not isinstance(weekly_timetable, dict) or not weekly_timetable:
        return "Not set"
    active_days = []
    time_ranges = set()
    for day_key, day_short in _WEEKDAY_LABELS:
        slot = weekly_timetable.get(day_key)
        if not isinstance(slot, dict):
            continue
        start = str(slot.get("start") or "").strip()
        end = str(slot.get("end") or "").strip()
        if not (start and end):
            continue
        active_days.append(day_short)
        time_ranges.add(f"{start}-{end}")
    if not active_days:
        return "Not set"
    days_text = ", ".join(active_days)
    if len(time_ranges) == 1:
        return f"{days_text} ({next(iter(time_ranges))})"
    return f"{days_text} ({len(active_days)} day{'s' if len(active_days) != 1 else ''})"


def _format_batch_date_range(start_date, end_date):
    if start_date and end_date:
        return f"{start_date.strftime('%d %b %Y')} - {end_date.strftime('%d %b %Y')}"
    if start_date:
        return f"From {start_date.strftime('%d %b %Y')}"
    if end_date:
        return f"Until {end_date.strftime('%d %b %Y')}"
    return "-"


def _batch_duplicate_keys(batches):
    keys = set()
    for batch in batches:
        name_key = (batch.name or "").strip().lower()
        courses = list(batch.courses.all())
        if courses:
            for course in courses:
                keys.add((course.name.strip().lower(), name_key))
        else:
            keys.add((None, name_key))
    return keys


def _build_batch_copy_preview(source_batches, target_courses_by_name, existing_target_keys):
    rows = []
    ready_count = 0
    duplicate_count = 0
    classes_to_create_names = set()

    for source_batch in source_batches:
        source_courses = sorted(source_batch.courses.all(), key=lambda c: (c.name.lower(), c.pk))
        name_key = (source_batch.name or "").strip().lower()
        class_items = [
            {
                "name": course.name,
                "fee_amount": course.fee_amount,
                "matched_in_target": course.name.strip().lower() in target_courses_by_name,
            }
            for course in source_courses
        ]
        has_missing_class = any(not item["matched_in_target"] for item in class_items)
        if class_items:
            already_exists = any((item["name"].strip().lower(), name_key) in existing_target_keys for item in class_items)
        else:
            already_exists = (None, name_key) in existing_target_keys

        if already_exists:
            duplicate_count += 1
        else:
            ready_count += 1
            for item in class_items:
                if not item["matched_in_target"]:
                    classes_to_create_names.add(item["name"].strip().lower())

        teacher_names = [
            (teacher.get_full_name() or teacher.username).strip()
            for teacher in sorted(
                source_batch.teachers.all(),
                key=lambda u: ((u.get_full_name() or u.username).lower(), u.pk),
            )
        ]

        rows.append(
            {
                "batch": source_batch,
                "class_items": class_items,
                "primary_class_name": ", ".join(item["name"] for item in class_items) if class_items else "No Class Linked",
                "teacher_names": teacher_names,
                "schedule_summary": _format_batch_schedule_summary(source_batch.weekly_timetable),
                "date_range_label": _format_batch_date_range(source_batch.start_date, source_batch.end_date),
                "has_missing_class": has_missing_class,
                "is_legacy_multi_class": len(class_items) > 1,
                "already_exists": already_exists,
                "default_selected": not already_exists,
            }
        )

    stats = {
        "total": len(rows),
        "ready_count": ready_count,
        "duplicate_count": duplicate_count,
        "classes_to_create_count": len(classes_to_create_names),
    }
    return rows, stats


@feature_required("academics.classes_create", "academics.classes")
def batch_copy_from_session(request):
    institute = get_current_institute(request)
    target_year = get_current_academic_year(request, institute)
    if not institute or not target_year:
        messages.error(request, "Select an institute and active academic session first.")
        return redirect("institute_admin:batch_list")

    source_years = list(
        AcademicYear.objects.filter(institute=institute)
        .exclude(pk=target_year.pk)
        .annotate(batch_count=Count("batches", distinct=True))
        .order_by("-start_date", "-pk")
    )
    source_year_id = (request.POST.get("source_academic_year") or request.GET.get("source_academic_year") or "").strip()
    source_year = next((year for year in source_years if str(year.pk) == source_year_id), None)

    is_post = request.method == "POST"
    copy_teachers = bool(request.POST.get("copy_teachers")) if is_post else request.GET.get("copy_teachers", "1") != "0"
    copy_timetable = bool(request.POST.get("copy_timetable")) if is_post else request.GET.get("copy_timetable", "1") != "0"
    copy_dates = bool(request.POST.get("copy_dates")) if is_post else request.GET.get("copy_dates", "0") == "1"

    preview_rows = []
    preview_stats = {"total": 0, "ready_count": 0, "duplicate_count": 0, "classes_to_create_count": 0}
    source_batches = []
    target_courses_by_name = {}
    existing_target_keys = set()

    if source_year:
        source_batches = list(
            Batch.objects.filter(institute=institute, academic_year=source_year)
            .prefetch_related("courses", "teachers")
            .order_by("name", "pk")
        )
        target_courses_by_name = {
            course.name.strip().lower(): course
            for course in Course.objects.filter(institute=institute, academic_year=target_year).order_by("pk")
        }
        existing_target_batches = list(
            Batch.objects.filter(institute=institute, academic_year=target_year).prefetch_related("courses")
        )
        existing_target_keys = _batch_duplicate_keys(existing_target_batches)
        preview_rows, preview_stats = _build_batch_copy_preview(
            source_batches,
            target_courses_by_name,
            existing_target_keys,
        )

    error_message = ""
    selected_batch_ids = (
        [bid for bid in request.POST.getlist("batch_ids") if bid.isdigit()]
        if is_post
        else [str(row["batch"].pk) for row in preview_rows if row["default_selected"]]
    )

    if is_post:
        if not source_year:
            error_message = "Select a source academic session to copy divisions from."
        elif not selected_batch_ids:
            error_message = "Select at least one division to copy."
        else:
            selected_set = {int(bid) for bid in selected_batch_ids}
            chosen_batches = [batch for batch in source_batches if batch.pk in selected_set]
            copied_count = 0
            created_class_count = 0
            skipped_duplicates = 0

            with transaction.atomic():
                for source_batch in chosen_batches:
                    source_courses = sorted(source_batch.courses.all(), key=lambda c: (c.name.lower(), c.pk))
                    name_key = (source_batch.name or "").strip().lower()

                    if source_courses:
                        if any((c.name.strip().lower(), name_key) in existing_target_keys for c in source_courses):
                            skipped_duplicates += 1
                            continue
                    elif (None, name_key) in existing_target_keys:
                        skipped_duplicates += 1
                        continue

                    resolved_courses = []
                    for src_course in source_courses:
                        c_key = src_course.name.strip().lower()
                        target_course = target_courses_by_name.get(c_key)
                        if not target_course:
                            target_course = Course.objects.create(
                                institute=institute,
                                academic_year=target_year,
                                name=src_course.name,
                                description=src_course.description,
                                duration=src_course.duration,
                                fee_amount=src_course.fee_amount,
                                is_active=src_course.is_active,
                            )
                            target_courses_by_name[c_key] = target_course
                            created_class_count += 1
                        resolved_courses.append(target_course)

                    new_batch = Batch(
                        institute=institute,
                        academic_year=target_year,
                        name=source_batch.name,
                        timing=source_batch.timing if copy_timetable else "",
                        weekly_timetable=deepcopy(source_batch.weekly_timetable) if copy_timetable else {},
                        start_date=source_batch.start_date if copy_dates else None,
                        end_date=source_batch.end_date if copy_dates else None,
                        is_active=source_batch.is_active,
                    )
                    new_batch.save()
                    if resolved_courses:
                        new_batch.courses.set(resolved_courses)
                        for course in resolved_courses:
                            existing_target_keys.add((course.name.strip().lower(), name_key))
                    else:
                        existing_target_keys.add((None, name_key))

                    if copy_teachers:
                        faculty_ids = set(get_teaching_faculty_user_ids(institute))
                        valid_teacher_ids = [
                            tid
                            for tid in source_batch.teachers.values_list("pk", flat=True)
                            if tid in faculty_ids
                        ]
                        if valid_teacher_ids:
                            new_batch.teachers.set(valid_teacher_ids)

                    copied_count += 1

                if copied_count == 0:
                    transaction.set_rollback(True)

            if copied_count == 0:
                detail = f" ({skipped_duplicates} already exist in {target_year.name})" if skipped_duplicates else ""
                error_message = f"No divisions were copied{detail}."
            else:
                class_note = (
                    f" and {created_class_count} linked class{'es' if created_class_count != 1 else ''}"
                    if created_class_count
                    else ""
                )
                parts = [
                    f"Copied {copied_count} division{'s' if copied_count != 1 else ''}{class_note} "
                    f"from {source_year.name} to {target_year.name}."
                ]
                if skipped_duplicates:
                    parts.append(f"Skipped {skipped_duplicates} existing division{'s' if skipped_duplicates != 1 else ''}.")
                messages.success(request, " ".join(parts))
                return close_popup_response()

    return render(
        request,
        "institute_admin/batch_copy_modal.html",
        {
            "target_year": target_year,
            "source_years": source_years,
            "source_year": source_year,
            "preview_rows": preview_rows,
            "preview_stats": preview_stats,
            "selected_batch_ids": set(selected_batch_ids),
            "copy_teachers": copy_teachers,
            "copy_timetable": copy_timetable,
            "copy_dates": copy_dates,
            "error_message": error_message,
        },
    )


@feature_required("academics.classes_create", "academics.classes")
def batch_create(request):
    institute = get_current_institute(request)
    academic_year = get_current_academic_year(request, institute)
    if not institute:
        messages.error(request, "Select an institute before creating a division.")
        return redirect("institute_admin:batch_list")

    if request.method == "POST":
        form = BatchForm(request.POST, institute=institute, academic_year=academic_year)
        if form.is_valid():
            batch = form.save(commit=False)
            batch.institute = institute
            batch.academic_year = academic_year
            batch.save()
            selected_course = form.cleaned_data.get("courses")
            batch.courses.set([selected_course] if selected_course else [])
            teacher_profiles = form.cleaned_data["teachers"]
            batch.teachers.set([profile.user for profile in teacher_profiles])
            messages.success(request, "Division created successfully.")
            return close_popup_response()
    else:
        form = BatchForm(institute=institute, academic_year=academic_year)

    return render(
        request,
        "institute_admin/batch_form.html",
        {
            "form": form,
            "title": "Create Division",
            "subtitle": "Add a division for a class and assign teachers.",
            "button_text": "Save Division",
            "show_timetable_builder": user_has_features(request.user, ("academics.timetable", "academics.timetable_update")),
        },
    )


@feature_required("academics.classes_update", "academics.classes")
def batch_update(request, pk):
    institute = get_current_institute(request)
    academic_year = get_current_academic_year(request, institute)
    queryset = Batch.objects.filter(institute=institute)
    if academic_year:
        queryset = queryset.filter(academic_year=academic_year)
    batch = get_object_or_404(queryset, pk=pk)

    if request.method == "POST":
        form = BatchForm(request.POST, instance=batch, institute=batch.institute, academic_year=batch.academic_year)
        if form.is_valid():
            batch = form.save(commit=False)
            batch.save()
            selected_course = form.cleaned_data.get("courses")
            batch.courses.set([selected_course] if selected_course else [])
            teacher_profiles = form.cleaned_data["teachers"]
            batch.teachers.set([profile.user for profile in teacher_profiles])
            messages.success(request, "Division updated successfully.")
            return close_popup_response()
    else:
        initial_profiles = UserProfile.objects.filter(user__in=batch.teachers.all())
        form = BatchForm(instance=batch, institute=batch.institute, academic_year=batch.academic_year, initial={"teachers": initial_profiles})

    return render(
        request,
        "institute_admin/batch_form.html",
        {
            "form": form,
            "title": "Edit Division",
            "subtitle": "Update division details, timing, timetable and assigned teachers.",
            "button_text": "Update Division",
            "show_timetable_builder": user_has_features(request.user, ("academics.timetable", "academics.timetable_update")),
        },
    )


@feature_required("academics.classes_delete", "academics.classes")
def batch_delete(request, pk):
    institute = get_current_institute(request)
    academic_year = get_current_academic_year(request, institute)
    queryset = Batch.objects.filter(institute=institute)
    if academic_year:
        queryset = queryset.filter(academic_year=academic_year)
    batch = get_object_or_404(queryset, pk=pk)

    if request.method == "POST":
        try:
            batch.delete()
            messages.success(request, "Division deleted successfully.")
        except ProtectedError:
            messages.error(request, "This division has related records and cannot be deleted.")

    return redirect("institute_admin:batch_list")


@feature_required("admin.users_view", "admin.users_create", "admin.users_edit", "admin.users_update", "admin.users_delete", "admin.roles_view", "admin.roles_create", "admin.roles_edit", "admin.roles_delete", "admin.users", "admin.roles", "admin.audit_logs")
def user_list(request):
    institute = get_current_institute(request)
    academic_year = get_current_academic_year(request, institute)
    profiles = UserProfile.objects.select_related("user", "institute").exclude(
        role=UserProfile.Role.SUPER_ADMIN
    ).order_by("user__first_name", "user__username", "pk")
    if institute:
        profiles = profiles.filter(institute=institute)
    profiles = filter_user_profiles_for_academic_year(profiles, academic_year)

    search_query = request.GET.get("search", "").strip()
    role_filter = request.GET.get("role", "").strip()
    status_filter = request.GET.get("status", "").strip()

    if search_query:
        profiles = profiles.filter(
            Q(user__first_name__icontains=search_query)
            | Q(user__last_name__icontains=search_query)
            | Q(user__username__icontains=search_query)
            | Q(user__email__icontains=search_query)
            | Q(phone__icontains=search_query)
        )

    if role_filter:
        profiles = profiles.filter(role=role_filter)

    if status_filter == "active":
        profiles = profiles.filter(user__is_active=True)
    elif status_filter == "inactive":
        profiles = profiles.filter(user__is_active=False)

    base_queryset = UserProfile.objects.exclude(role=UserProfile.Role.SUPER_ADMIN)
    if institute:
        base_queryset = base_queryset.filter(institute=institute)
    base_queryset = filter_user_profiles_for_academic_year(base_queryset, academic_year)

    page_obj, paginator, pagination_query = paginate_queryset(request, profiles)
    context = {
        "profiles": page_obj.object_list,
        "page_obj": page_obj,
        "paginator": paginator,
        "pagination_query": pagination_query,
        "pagination_label": "users",
        "role_choices": InstituteUserForm.ROLE_CHOICES,
        "search_query": search_query,
        "role_filter": role_filter,
        "status_filter": status_filter,
        "total_users": base_queryset.count(),
        "active_users": base_queryset.filter(user__is_active=True).count(),
        "teacher_users": base_queryset.filter(role=UserProfile.Role.TEACHER).count(),
        "accountant_users": base_queryset.filter(role=UserProfile.Role.ACCOUNTANT).count(),
        "student_parent_users": base_queryset.filter(role=UserProfile.Role.STUDENT_PARENT).count(),
    }
    return render(request, "institute_admin/user_list.html", context)


@feature_required("admin.users_create", "admin.users")
def user_create(request):
    institute = get_current_institute(request)
    if not institute:
        messages.error(request, "Select an institute before creating a user.")
        return redirect("institute_admin:user_list")

    if request.method == "POST":
        form = InstituteUserForm(request.POST, institute=institute)
        if form.is_valid():
            profile = form.save()
            if profile.role == UserProfile.Role.TEACHER and hasattr(profile.user, "teacher_profile"):
                on_commit_email(
                    send_teacher_welcome,
                    profile.user.teacher_profile.pk,
                    form.cleaned_data["password"],
                )
            elif profile.role == UserProfile.Role.INSTITUTE_ADMIN:
                on_commit_email(
                    send_institute_welcome,
                    profile.user.pk,
                    form.cleaned_data["password"],
                )
            messages.success(request, "User account created successfully.")
            return close_popup_response()
    else:
        form = InstituteUserForm(institute=institute)

    return render(
        request,
        "institute_admin/user_form.html",
        {
            "form": form,
            "title": "Create User",
            "subtitle": "Create login access and assign a role.",
            "button_text": "Save User",
        },
    )


@feature_required("admin.users_edit", "admin.users_update", "admin.users")
def user_update(request, pk):
    institute = get_current_institute(request)
    queryset = UserProfile.objects.select_related("user").exclude(role=UserProfile.Role.SUPER_ADMIN)
    if institute:
        queryset = queryset.filter(institute=institute)
    profile = get_object_or_404(queryset, pk=pk)

    if request.method == "POST":
        form = InstituteUserForm(request.POST, institute=profile.institute, profile=profile)
        if form.is_valid():
            form.save()
            messages.success(request, "User account updated successfully.")
            return close_popup_response()
    else:
        form = InstituteUserForm(institute=profile.institute, profile=profile)

    return render(
        request,
        "institute_admin/user_form.html",
        {
            "form": form,
            "title": "Edit User",
            "subtitle": "Update login access, role and account status.",
            "button_text": "Update User",
        },
    )


@feature_required("admin.users_delete", "admin.users")
def user_delete(request, pk):
    institute = get_current_institute(request)
    queryset = UserProfile.objects.select_related("user").exclude(role=UserProfile.Role.SUPER_ADMIN)
    if institute:
        queryset = queryset.filter(institute=institute)
    profile = get_object_or_404(queryset, pk=pk)

    if request.method == "POST":
        if profile.user_id == request.user.id:
            messages.error(request, "You cannot delete your own account.")
        elif hasattr(profile.user, "student_profile"):
            messages.error(request, "This user is linked with a student profile. Manage it from Student section.")
        elif hasattr(profile.user, "teacher_profile") and profile.user.assigned_batches.exists():
            messages.error(request, "This teacher is assigned to divisions. Remove them from divisions before deleting.")
        else:
            profile.user.delete()
            messages.success(request, "User account deleted successfully.")

    return redirect("institute_admin:user_list")


def get_student_session_fee_summaries(session_ids, display_session_ids=None, category=None):
    session_ids = list(session_ids)
    if display_session_ids is None:
        display_session_ids = session_ids
    display_session_ids = set(display_session_ids)
    money_unit = Decimal("0.01")
    empty_summary = {
        "total_fee_amount": Decimal("0.00"),
        "paid_amount": Decimal("0.00"),
        "due_amount": Decimal("0.00"),
        "display_enrollments": [],
        "display_enrollment_count": 0,
    }
    if not session_ids:
        return {}

    enrollment_fee_by_session = defaultdict(lambda: Decimal("0.00"))
    invoiced_amount_by_session = defaultdict(lambda: Decimal("0.00"))
    additional_fee_by_session = defaultdict(lambda: Decimal("0.00"))
    paid_amount_by_session = defaultdict(lambda: Decimal("0.00"))
    display_enrollments_by_session = defaultdict(list)
    display_enrollment_count_by_session = defaultdict(int)

    display_session_id_list = [sid for sid in session_ids if sid in display_session_ids]
    chunk_size = 800

    for start in range(0, len(session_ids), chunk_size):
        chunk = session_ids[start:start + chunk_size]
        active_enrollments = StudentEnrollment.objects.filter(
            academic_session_id__in=chunk,
        ).exclude(status=StudentEnrollment.Status.CANCELLED)

        if category is None:
            custom_fee_rows = (
                active_enrollments.filter(custom_fee_amount__isnull=False)
                .values("academic_session_id")
                .annotate(total=Sum("custom_fee_amount"))
            )
            for row in custom_fee_rows:
                enrollment_fee_by_session[row["academic_session_id"]] += row["total"] or Decimal("0.00")

            course_fee_rows = (
                Course.objects.filter(
                    student_enrollments__academic_session_id__in=chunk,
                    student_enrollments__custom_fee_amount__isnull=True,
                )
                .exclude(student_enrollments__status=StudentEnrollment.Status.CANCELLED)
                .values("student_enrollments__academic_session_id")
                .annotate(total=Sum("fee_amount"))
            )
            for row in course_fee_rows:
                enrollment_fee_by_session[row["student_enrollments__academic_session_id"]] += row["total"] or Decimal("0.00")

        invoice_queryset = FeeInvoice.objects.filter(
            academic_session_id__in=chunk,
        ).exclude(status=FeeInvoice.Status.CANCELLED)
        if category is not None:
            invoice_queryset = invoice_queryset.filter(category=category)
        invoice_amount_rows = invoice_queryset.values("academic_session_id").annotate(total=Sum("amount"))
        for row in invoice_amount_rows:
            invoiced_amount_by_session[row["academic_session_id"]] += row["total"] or Decimal("0.00")

        additional_fee_rows = (
            invoice_queryset.filter(enrollment__isnull=True)
            .values("academic_session_id")
            .annotate(total=Sum("amount"))
        )
        for row in additional_fee_rows:
            additional_fee_by_session[row["academic_session_id"]] += row["total"] or Decimal("0.00")

        payment_rows = (
            Payment.objects.filter(
                invoice__academic_session_id__in=chunk,
                status=Payment.Status.ACTIVE,
            )
            .exclude(invoice__status=FeeInvoice.Status.CANCELLED)
        )
        if category is not None:
            payment_rows = payment_rows.filter(invoice__category=category)
        payment_rows = payment_rows.values("invoice__academic_session_id").annotate(total=Sum("amount"))
        for row in payment_rows:
            paid_amount_by_session[row["invoice__academic_session_id"]] += row["total"] or Decimal("0.00")

    if display_session_id_list:
        for start in range(0, len(display_session_id_list), chunk_size):
            chunk = display_session_id_list[start:start + chunk_size]
            enrollment_rows = (
                StudentEnrollment.objects.filter(academic_session_id__in=chunk)
                .exclude(status=StudentEnrollment.Status.CANCELLED)
                .select_related("batch")
                .prefetch_related("courses", "batch__courses")
                .order_by(
                    "academic_session__admission_number",
                    "batch__name",
                )
            )
            for enrollment in enrollment_rows:
                session_id = enrollment.academic_session_id
                display_enrollment_count_by_session[session_id] += 1
                if len(display_enrollments_by_session[session_id]) < 2:
                    display_enrollments_by_session[session_id].append(enrollment)

    summaries = {}
    for session_id in session_ids:
        enrollment_fee_amount = enrollment_fee_by_session[session_id]
        invoiced_amount = invoiced_amount_by_session[session_id]
        additional_fee_amount = additional_fee_by_session[session_id]
        paid_amount = paid_amount_by_session[session_id]
        total_fee_amount = enrollment_fee_amount + additional_fee_amount if enrollment_fee_amount > 0 else invoiced_amount
        due_amount = total_fee_amount - paid_amount
        if due_amount < 0:
            due_amount = Decimal("0.00")
        summaries[session_id] = {
            **empty_summary,
            "total_fee_amount": total_fee_amount.quantize(money_unit),
            "paid_amount": paid_amount.quantize(money_unit),
            "due_amount": due_amount.quantize(money_unit),
            "display_enrollments": display_enrollments_by_session[session_id],
            "display_enrollment_count": display_enrollment_count_by_session[session_id],
        }
    return summaries


def get_student_list_financial_totals(sessions):
    target_sql, target_params = sessions.order_by().values("pk").query.sql_with_params()
    enrollment_table = connection.ops.quote_name(StudentEnrollment._meta.db_table)
    enrollment_course_table = connection.ops.quote_name(
        StudentEnrollment.courses.through._meta.db_table
    )
    course_table = connection.ops.quote_name(Course._meta.db_table)
    invoice_table = connection.ops.quote_name(FeeInvoice._meta.db_table)
    payment_table = connection.ops.quote_name(Payment._meta.db_table)
    sql = f"""
        WITH target_session_ids AS (
            {target_sql}
        ),
        target_sessions AS (
            SELECT pk AS id FROM target_session_ids
        ),
        enrollment_course_fees AS (
            SELECT sec.studentenrollment_id AS enrollment_id, SUM(c.fee_amount) AS total
            FROM {enrollment_course_table} sec
            INNER JOIN {course_table} c ON c.id = sec.course_id
            GROUP BY sec.studentenrollment_id
        ),
        enrollment_summary AS (
            SELECT
                se.academic_session_id AS session_id,
                SUM(
                    CASE
                        WHEN se.custom_fee_amount IS NOT NULL THEN se.custom_fee_amount
                        ELSE COALESCE(ecf.total, 0)
                    END
                ) AS enrollment_total
            FROM {enrollment_table} se
            INNER JOIN target_sessions ts ON ts.id = se.academic_session_id
            LEFT JOIN enrollment_course_fees ecf ON ecf.enrollment_id = se.id
            WHERE se.status <> %s
            GROUP BY se.academic_session_id
        ),
        invoice_summary AS (
            SELECT
                fi.academic_session_id AS session_id,
                SUM(fi.amount) AS invoiced_total,
                SUM(CASE WHEN fi.enrollment_id IS NULL THEN fi.amount ELSE 0 END) AS additional_total
            FROM {invoice_table} fi
            INNER JOIN target_sessions ts ON ts.id = fi.academic_session_id
            WHERE fi.status <> %s
            GROUP BY fi.academic_session_id
        ),
        payment_summary AS (
            SELECT fi.academic_session_id AS session_id, SUM(p.amount) AS paid_total
            FROM {payment_table} p
            INNER JOIN {invoice_table} fi ON fi.id = p.invoice_id
            INNER JOIN target_sessions ts ON ts.id = fi.academic_session_id
            WHERE p.status = %s AND fi.status <> %s
            GROUP BY fi.academic_session_id
        ),
        financial AS (
            SELECT
                CASE
                    WHEN COALESCE(es.enrollment_total, 0) > 0
                    THEN COALESCE(es.enrollment_total, 0) + COALESCE(ins.additional_total, 0)
                    ELSE COALESCE(ins.invoiced_total, 0)
                END AS total_fee,
                COALESCE(ps.paid_total, 0) AS paid_amount
            FROM target_sessions ts
            LEFT JOIN enrollment_summary es ON es.session_id = ts.id
            LEFT JOIN invoice_summary ins ON ins.session_id = ts.id
            LEFT JOIN payment_summary ps ON ps.session_id = ts.id
        )
        SELECT
            COALESCE(SUM(total_fee), 0),
            COALESCE(SUM(paid_amount), 0),
            COALESCE(SUM(CASE WHEN total_fee > paid_amount THEN total_fee - paid_amount ELSE 0 END), 0)
        FROM financial
    """
    params = [
        *target_params,
        StudentEnrollment.Status.CANCELLED,
        FeeInvoice.Status.CANCELLED,
        Payment.Status.ACTIVE,
        FeeInvoice.Status.CANCELLED,
    ]
    with connection.cursor() as cursor:
        cursor.execute(sql, params)
        total_fee, paid_amount, due_amount = cursor.fetchone()
    return {
        "filtered_total_fee_amount": Decimal(str(total_fee or 0)),
        "filtered_paid_amount": Decimal(str(paid_amount or 0)),
        "filtered_due_amount": Decimal(str(due_amount or 0)),
    }


def active_student_session_filter():
    """Single source of truth for active students in an academic session."""
    return Q(
        status=StudentAcademicSession.Status.ACTIVE,
        student__is_active=True,
        student__student_status=StudentProfile.StudentStatus.ACTIVE,
    )


def get_student_session_status_meta(session):
    """Return (is_active, label, reason) consistently for student lists, dashboards, and exports."""
    student = session.student
    is_active = (
        session.status == StudentAcademicSession.Status.ACTIVE
        and bool(student.is_active)
        and student.student_status == StudentProfile.StudentStatus.ACTIVE
    )
    if is_active:
        return True, "Active", ""
    if student.student_status != StudentProfile.StudentStatus.ACTIVE:
        return False, "Inactive", student.get_student_status_display()
    if session.status != StudentAcademicSession.Status.ACTIVE:
        return False, "Inactive", f"Session {session.get_status_display()}"
    return False, "Inactive", "Login Inactive"


@feature_required("students.view", "students.create", "students.edit", "students.update", "students.delete", "students.manage", "students.documents", "students.documents_view", "students.documents_create", "students.promotion")
def student_list(request):
    institute = get_current_institute(request)
    academic_year = get_current_academic_year(request, institute)
    sessions = StudentAcademicSession.objects.select_related(
        "institute",
        "academic_year",
        "student",
        "student__user",
        "student__user__profile",
    )
    if institute:
        sessions = sessions.filter(institute=institute)
    if academic_year:
        sessions = sessions.filter(academic_year=academic_year)

    search_query = request.GET.get("search", "").strip()
    status_filter = request.GET.get("status", "").strip()
    batch_filter = request.GET.get("batch", "").strip()
    order_filter = request.GET.get("order_by", "admission_number").strip()
    per_page_filter = request.GET.get("per_page", "20").strip()
    student_list_order_options = [
        ("admission_number", "Admission No"),
        ("student_name", "Student Name"),
        ("student_id", "Student ID"),
        ("roll_number", "Roll No"),
        ("pen_no", "PEN No"),
        ("udise_number", "UDISE No"),
        ("appar_id", "Apar ID"),
        ("gr_number", "GR Number"),
        ("parent_name", "Parent Name"),
        ("enrollments", "Enrollments"),
        ("total_fees", "Total Fees"),
        ("paid_amount", "Paid Amount"),
        ("due_amount", "Due Amount"),
        ("status", "Status"),
        ("joined_on_newest", "Joined Date Newest"),
        ("joined_on_oldest", "Joined Date Oldest"),
    ]
    student_list_order_map = {
        "admission_number": ("admission_number", "student__user__first_name", "student__user__last_name", "pk"),
        "student_name": ("student__user__first_name", "student__user__last_name", "admission_number", "pk"),
        "student_id": ("student_id", "pk"),
        "roll_number": ("student__roll_number", "admission_number", "pk"),
        "pen_no": ("student__pen_no", "admission_number", "pk"),
        "udise_number": ("student__udise_number", "admission_number", "pk"),
        "appar_id": ("student__appar_id", "admission_number", "pk"),
        "gr_number": ("student__gr_number_udise", "admission_number", "pk"),
        "parent_name": ("primary_guardian_name", "admission_number", "pk"),
        "status": ("status", "admission_number", "pk"),
        "joined_on_newest": ("-joined_on", "admission_number", "pk"),
        "joined_on_oldest": ("joined_on", "admission_number", "pk"),
    }
    financial_order_fields = {"enrollments", "total_fees", "paid_amount", "due_amount"}
    if order_filter not in student_list_order_map and order_filter not in financial_order_fields:
        order_filter = "admission_number"
    student_list_page_size_options = [20, 50, 100, 200]
    try:
        per_page = int(per_page_filter)
    except (TypeError, ValueError):
        per_page = 20
    if per_page not in student_list_page_size_options:
        per_page = 20
    batch_queryset = (
        Batch.objects.filter(institute=institute, is_active=True).prefetch_related("courses")
        if institute
        else Batch.objects.none()
    )
    if academic_year:
        batch_queryset = batch_queryset.filter(academic_year=academic_year)
    selected_batch = batch_queryset.filter(pk=batch_filter).first() if batch_filter else None

    if batch_filter:
        if selected_batch:
            sessions = sessions.filter(enrollments__batch=selected_batch).distinct()
        else:
            sessions = sessions.none()

    if search_query:
        sessions = sessions.annotate(
            student_full_name=Concat(
                "student__user__first_name",
                Value(" "),
                "student__user__last_name",
            ),
            student_full_name_with_middle=Concat(
                "student__user__first_name",
                Value(" "),
                "student__middle_name",
                Value(" "),
                "student__user__last_name",
            ),
        )
        search_filter = (
            Q(admission_number__icontains=search_query)
            | Q(student__user__first_name__icontains=search_query)
            | Q(student__middle_name__icontains=search_query)
            | Q(student__user__last_name__icontains=search_query)
            | Q(student_full_name__icontains=search_query)
            | Q(student_full_name_with_middle__icontains=search_query)
            | Q(student__user__username__icontains=search_query)
            | Q(student__user__email__icontains=search_query)
            | Q(student__user__profile__phone__icontains=search_query)
            | Q(student__guardians__name__icontains=search_query)
            | Q(student__guardians__phone__icontains=search_query)
        )
        name_tokens = [token for token in re.split(r"\s+", search_query) if token]
        if len(name_tokens) > 1:
            token_filter = Q()
            for token in name_tokens:
                token_filter &= (
                    Q(admission_number__icontains=token)
                    | Q(student__user__first_name__icontains=token)
                    | Q(student__middle_name__icontains=token)
                    | Q(student__user__last_name__icontains=token)
                    | Q(student__user__username__icontains=token)
                    | Q(student__user__email__icontains=token)
                    | Q(student__user__profile__phone__icontains=token)
                    | Q(student__guardians__name__icontains=token)
                    | Q(student__guardians__phone__icontains=token)
                )
            search_filter |= token_filter
        sessions = sessions.filter(search_filter).distinct()

    if status_filter == "active":
        sessions = sessions.filter(active_student_session_filter())
    elif status_filter == "inactive":
        sessions = sessions.exclude(active_student_session_filter())

    filtered_sessions = sessions
    filtered_session_ids = filtered_sessions.order_by().values("pk")
    financial_totals = get_student_list_financial_totals(filtered_sessions)

    if order_filter in financial_order_fields:
        sessions_page_source = list(filtered_sessions.prefetch_related("student__guardians"))
        all_session_ids = [session.pk for session in sessions_page_source]
        all_fee_summaries = get_student_session_fee_summaries(all_session_ids)
        for session in sessions_page_source:
            summary = all_fee_summaries.get(session.pk, {})
            session.total_fee_amount = summary.get("total_fee_amount", Decimal("0.00"))
            session.paid_amount = summary.get("paid_amount", Decimal("0.00"))
            session.due_amount = summary.get("due_amount", Decimal("0.00"))
            session.display_enrollments = summary.get("display_enrollments", [])
            session.display_enrollment_count = summary.get("display_enrollment_count", 0)
        financial_sort_accessors = {
            "enrollments": lambda session: session.display_enrollment_count,
            "total_fees": lambda session: session.total_fee_amount,
            "paid_amount": lambda session: session.paid_amount,
            "due_amount": lambda session: session.due_amount,
        }
        sessions_page_source.sort(
            key=lambda session: (
                financial_sort_accessors[order_filter](session),
                session.admission_number or "",
                session.pk,
            )
        )
        paginator = Paginator(sessions_page_source, per_page)
        page_obj = paginator.get_page(request.GET.get("page"))
        sessions_page = list(page_obj.object_list)
    else:
        if order_filter == "parent_name":
            sessions = sessions.annotate(primary_guardian_name=Min("student__guardians__name"))

        sessions = sessions.order_by(*student_list_order_map[order_filter]).distinct()
        paginator = Paginator(sessions, per_page)
        page_obj = paginator.get_page(request.GET.get("page"))
        sessions_page = list(
            page_obj.object_list.prefetch_related(
                "student__guardians",
            )
        )
        page_session_ids = [session.pk for session in sessions_page]
        fee_summaries = get_student_session_fee_summaries(page_session_ids)
        for session in sessions_page:
            summary = fee_summaries.get(session.pk, {})
            session.total_fee_amount = summary.get("total_fee_amount", Decimal("0.00"))
            session.paid_amount = summary.get("paid_amount", Decimal("0.00"))
            session.due_amount = summary.get("due_amount", Decimal("0.00"))
            session.display_enrollments = summary.get("display_enrollments", [])
            session.display_enrollment_count = summary.get("display_enrollment_count", 0)
    for session in sessions_page:
        is_eff_active, _status_lbl, inactive_reason = get_student_session_status_meta(session)
        session.is_effective_active = is_eff_active
        session.inactive_reason = inactive_reason
    student_counts = StudentAcademicSession.objects.filter(
        pk__in=Subquery(filtered_session_ids),
    ).aggregate(
        total=Count("pk"),
        active=Count(
            "pk",
            filter=active_student_session_filter(),
        ),
    )
    total_enrollments = StudentEnrollment.objects.filter(
        academic_session_id__in=Subquery(filtered_session_ids),
    ).count()
    query_params = request.GET.copy()
    query_params.pop("page", None)
    pagination_query = query_params.urlencode()

    context = {
        "students": sessions_page,
        "page_obj": page_obj,
        "paginator": paginator,
        "pagination_query": pagination_query,
        "pagination_label": "students",
        "search_query": search_query,
        "status_filter": status_filter,
        "batch_filter": batch_filter,
        "order_filter": order_filter,
        "per_page": per_page,
        "student_list_order_options": student_list_order_options,
        "student_list_page_size_options": student_list_page_size_options,
        "batches": batch_queryset,
        "selected_batch": selected_batch,
        "academic_year": academic_year,
        "student_export_field_options": STUDENT_EXPORT_FIELD_OPTIONS,
        "student_export_default_fields": STUDENT_EXPORT_DEFAULT_FIELDS,
        "total_students": student_counts["total"],
        "active_students": student_counts["active"],
        "inactive_students": student_counts["total"] - student_counts["active"],
        "total_enrollments": total_enrollments,
        **financial_totals,
    }
    return render(request, "institute_admin/student_list.html", context)


@feature_required("students.promotion")
def student_promote(request):
    institute = get_current_institute(request)
    current_year = get_current_academic_year(request, institute)
    if not institute:
        messages.error(request, "Select an institute before promoting students.")
        return redirect("institute_admin:student_list")

    academic_years = AcademicYear.objects.filter(institute=institute, is_active=True).order_by("start_date")
    source_year_id = request.POST.get("source_year") or request.GET.get("source_year")
    source_year = academic_years.filter(pk=source_year_id).first() if source_year_id else current_year
    source_year = source_year or academic_years.first()

    target_year_id = request.POST.get("target_year") or request.GET.get("target_year")
    target_year = academic_years.filter(pk=target_year_id).first() if target_year_id else None
    if not target_year and source_year:
        target_year = academic_years.filter(start_date__gt=source_year.start_date).first()
    if not target_year and source_year:
        target_year = academic_years.exclude(pk=source_year.pk).first()

    all_courses = Course.objects.filter(institute=institute, is_active=True).select_related("academic_year")
    all_batches = Batch.objects.filter(institute=institute, is_active=True).prefetch_related("courses")
    source_courses = all_courses.filter(academic_year=source_year) if source_year else Course.objects.none()
    target_courses = all_courses.filter(academic_year=target_year) if target_year else Course.objects.none()

    source_course_id = request.POST.get("source_course") or request.GET.get("source_course")
    target_course_id = request.POST.get("target_course") or request.GET.get("target_course")
    source_course = source_courses.filter(pk=source_course_id).first() if source_course_id else None
    target_course = target_courses.filter(pk=target_course_id).first() if target_course_id else None

    source_batches = Batch.objects.none()
    if source_year:
        source_batches = all_batches.filter(academic_year=source_year)
        if source_course:
            source_batches = source_batches.filter(courses=source_course)
    target_batches = Batch.objects.none()
    if target_year:
        target_batches = all_batches.filter(academic_year=target_year)
        if target_course:
            target_batches = target_batches.filter(courses=target_course)

    source_batch_id = request.POST.get("source_batch") or request.GET.get("source_batch")
    target_batch_id = request.POST.get("target_batch") or request.GET.get("target_batch")
    source_batch = source_batches.filter(pk=source_batch_id).first() if source_batch_id else None
    target_batch = target_batches.filter(pk=target_batch_id).first() if target_batch_id else None
    promotion_loaded = request.method == "POST" or request.GET.get("load_students") == "1"

    source_sessions = StudentAcademicSession.objects.none()
    if source_year and source_course and source_year != target_year:
        enrollment_filters = {
            "enrollments__courses": source_course,
            "enrollments__status": StudentEnrollment.Status.ACTIVE,
        }
        if source_batch:
            enrollment_filters["enrollments__batch"] = source_batch
        source_sessions = (
            StudentAcademicSession.objects.filter(
                institute=institute,
                academic_year=source_year,
                status__in=[
                    StudentAcademicSession.Status.ACTIVE,
                    StudentAcademicSession.Status.LEFT,
                ],
                **enrollment_filters,
            )
            .select_related("student", "student__user", "student__user__profile")
            .prefetch_related("student__guardians", "enrollments__batch", "enrollments__courses")
            .distinct()
            .order_by("admission_number")
        )

    fully_promoted_student_ids = set()
    if target_year and target_course and target_batch:
        fully_promoted_student_ids = set(
            StudentAcademicSession.objects.filter(
                institute=institute,
                academic_year=target_year,
                enrollments__batch=target_batch,
                enrollments__courses=target_course,
                enrollments__status=StudentEnrollment.Status.ACTIVE,
            ).values_list("student_id", flat=True)
        )

    tc_generated_student_ids = set()
    tc_cancelled_student_ids = set()
    inactive_session_student_ids = set()
    if source_sessions.exists():
        source_student_ids = list(source_sessions.values_list("student_id", flat=True))
        tc_generated_student_ids = set(
            StudentTransferCertificate.objects.filter(
                student_id__in=source_student_ids,
                status=StudentTransferCertificate.Status.GENERATED,
            ).values_list("student_id", flat=True)
        )
        tc_cancelled_student_ids = set(
            StudentTransferCertificate.objects.filter(
                student_id__in=source_student_ids,
                status=StudentTransferCertificate.Status.CANCELLED,
            )
            .exclude(student_id__in=tc_generated_student_ids)
            .values_list("student_id", flat=True)
        )
        inactive_session_student_ids = set(
            source_sessions.exclude(status=StudentAcademicSession.Status.ACTIVE)
            .exclude(student_id__in=tc_generated_student_ids)
            .exclude(student_id__in=tc_cancelled_student_ids)
            .values_list("student_id", flat=True)
        )

    if request.method == "POST":
        selected_ids = [student_id for student_id in request.POST.getlist("students") if student_id.isdigit()]
        redirect_params = (
            f"?source_year={source_year.pk if source_year else ''}"
            f"&target_year={target_year.pk if target_year else ''}"
            f"&source_course={source_course.pk if source_course else ''}"
            f"&target_course={target_course.pk if target_course else ''}"
            f"&source_batch={source_batch.pk if source_batch else ''}"
            f"&target_batch={target_batch.pk if target_batch else ''}"
            "&load_students=1"
        )
        error_message = None
        if not source_year or not target_year:
            error_message = "Select source and target academic sessions."
        elif source_year == target_year:
            error_message = "Target academic session must be different from source academic session."
        elif not source_course:
            error_message = "Select a valid source class from the source academic session."
        elif not target_course:
            error_message = "Select a valid target class from the target academic session."
        elif not source_batch:
            error_message = "Select a valid source division for the chosen source class."
        elif not target_batch:
            error_message = "Select a valid target division for the chosen target class."
        elif not selected_ids:
            error_message = "Select at least one student to promote."
        if error_message:
            messages.error(request, error_message)
            return redirect(reverse("institute_admin:student_promote") + redirect_params)

        selected_sessions = source_sessions.filter(student_id__in=selected_ids).exclude(
            student_id__in=fully_promoted_student_ids | tc_generated_student_ids | inactive_session_student_ids
        )
        if not selected_sessions.exists():
            messages.error(request, "Selected student(s) are not eligible for promotion.")
            return redirect(reverse("institute_admin:student_promote") + redirect_params)
        created_count = 0
        enrollment_count = 0
        skipped_count = 0

        with transaction.atomic():
            for source_session in selected_sessions:
                promoted_session = StudentAcademicSession.objects.filter(
                    institute=institute,
                    student=source_session.student,
                    academic_year=target_year,
                ).first()
                if not promoted_session:
                    promoted_session = StudentAcademicSession.objects.create(
                        institute=institute,
                        student=source_session.student,
                        academic_year=target_year,
                        admission_number=generate_student_admission_number(institute, target_year),
                        joined_on=timezone.localdate(),
                        status=StudentAcademicSession.Status.ACTIVE,
                    )
                    created_count += 1
                elif promoted_session.status != StudentAcademicSession.Status.ACTIVE:
                    promoted_session.status = StudentAcademicSession.Status.ACTIVE
                    promoted_session.save(update_fields=["status"])

                enrollment, enrollment_created = StudentEnrollment.objects.get_or_create(
                    student=source_session.student,
                    academic_session=promoted_session,
                    batch=target_batch,
                    defaults={
                        "enrolled_on": timezone.localdate(),
                        "status": StudentEnrollment.Status.ACTIVE,
                    },
                )
                course_already_assigned = enrollment.courses.filter(pk=target_course.pk).exists()
                enrollment_update_fields = []
                if enrollment.status != StudentEnrollment.Status.ACTIVE:
                    enrollment.status = StudentEnrollment.Status.ACTIVE
                    enrollment_update_fields.append("status")
                if not enrollment.enrolled_on:
                    enrollment.enrolled_on = timezone.localdate()
                    enrollment_update_fields.append("enrolled_on")
                if enrollment_update_fields:
                    enrollment.save(update_fields=enrollment_update_fields)
                enrollment.courses.add(target_course)
                if not enrollment.courses.filter(pk=target_course.pk).exists():
                    raise ValidationError("Student promotion allocation could not be saved.")
                if enrollment_created or not course_already_assigned:
                    enrollment_count += 1
                else:
                    skipped_count += 1

        request.session["academic_year_id"] = target_year.pk
        if created_count or enrollment_count:
            messages.success(
                request,
                f"{created_count} target admission(s) created and {enrollment_count} student(s) allocated to "
                f"{target_batch.name} / {target_course.name} in {target_year.name}.",
            )
        if skipped_count:
            messages.warning(request, f"{skipped_count} student(s) were already allocated to the selected target division and class.")
        return redirect("institute_admin:student_list")

    choice_data = {}
    for year in academic_years:
        year_courses = all_courses.filter(academic_year=year)
        year_batches = all_batches.filter(academic_year=year)
        choice_data[str(year.pk)] = {
            "courses": [{"id": course.pk, "name": course.name} for course in year_courses],
            "batches": [
                {
                    "id": batch.pk,
                    "name": batch.name,
                    "course_ids": [course.pk for course in batch.courses.all()],
                }
                for batch in year_batches
            ],
        }

    promotion_ready = bool(
        promotion_loaded
        and source_year
        and target_year
        and source_course
        and target_course
        and source_batch
        and target_batch
        and source_year != target_year
    )
    context = {
        "academic_years": academic_years,
        "source_year": source_year,
        "target_year": target_year,
        "source_courses": source_courses,
        "target_courses": target_courses,
        "source_course": source_course,
        "target_course": target_course,
        "source_batches": source_batches,
        "target_batches": target_batches,
        "source_batch": source_batch,
        "target_batch": target_batch,
        "promotion_loaded": promotion_loaded,
        "promotion_ready": promotion_ready,
        "already_promoted_student_ids": fully_promoted_student_ids,
        "tc_generated_student_ids": tc_generated_student_ids,
        "inactive_session_student_ids": inactive_session_student_ids,
        "promotion_students": source_sessions,
        "available_count": source_sessions.exclude(
            student_id__in=fully_promoted_student_ids | tc_generated_student_ids | inactive_session_student_ids
        ).count(),
        "choice_data": choice_data,
    }
    return render(request, "institute_admin/student_promote.html", context)


def style_student_workbook_header(sheet, title, max_col):
    primary = "0F766E"
    dark = "0F172A"
    border_color = "CBD5E1"
    thin = Side(style="thin", color=border_color)
    border = Border(left=thin, right=thin, top=thin, bottom=thin)
    sheet.merge_cells(start_row=1, start_column=1, end_row=1, end_column=max_col)
    sheet.cell(row=1, column=1, value=title)
    sheet.cell(row=1, column=1).font = Font(size=18, bold=True, color="FFFFFF")
    sheet.cell(row=1, column=1).fill = PatternFill("solid", fgColor=primary)
    sheet.cell(row=1, column=1).alignment = Alignment(horizontal="center", vertical="center")
    sheet.row_dimensions[1].height = 30
    for col in range(1, max_col + 1):
        cell = sheet.cell(row=3, column=col)
        cell.fill = PatternFill("solid", fgColor=dark)
        cell.font = Font(bold=True, color="FFFFFF")
        cell.alignment = Alignment(horizontal="center", vertical="center")
        cell.border = border
    return border


def student_import_columns():
    return [
        "First Name *",
        "Middle Name",
        "Last Name",
        "Password",
        "Email",
        "Phone",
        "Date of Birth",
        "Gender",
        "Blood Group",
        "Religion",
        "Cast",
        "Caste Category",
        "Nationality",
        "Aadhaar Number",
        "Birth Certificate Number",
        "Place of Birth",
        "Mother Tongue",
        "PEN No",
        "Appar ID",
        "GR Number",
        "UDISE Number",
        "Roll Number",
        "Joined On",
        "Admission Class",
        "Current Class",
        "Division",
        "Medium",
        "Address",
        "Current House Number",
        "Current Street / Area",
        "Current Village / City",
        "Current Taluka",
        "Current District",
        "Current State",
        "Current PIN Code",
        "Permanent House Number",
        "Permanent Street / Area",
        "Permanent Village / City",
        "Permanent Taluka",
        "Permanent District",
        "Permanent State",
        "Permanent PIN Code",
        "Guardian Name",
        "Guardian Relation",
        "Guardian Phone",
        "Guardian Email",
        "Guardian Address",
        "Father Name",
        "Father Occupation",
        "Father Qualification",
        "Father Mobile Number",
        "Father Email",
        "Father Aadhaar Number",
        "Father Annual Income",
        "Mother Name",
        "Mother Occupation",
        "Mother Qualification",
        "Mother Mobile Number",
        "Mother Aadhaar Number",
        "Mother Annual Income",
        "Current School / College",
        "Current School Address",
        "Previous School / College",
        "Previous School Address",
        "Previous School UDISE Code",
        "Previous Class",
        "Previous Class Passed",
        "Last Exam Result",
        "Result",
        "Conduct",
        "Reason For Leaving",
        "Date Of Leaving School",
        "TC Issue Date",
        "Bonafide Purpose",
        "Emergency Contact Number",
        "Active",
    ]



STUDENT_EXPORT_FIELD_OPTIONS = [
    ("student_id", "Student ID"),
    ("admission_number", "Admission Number"),
    ("student_full_name", "Student Full Name"),
    ("name", "Name"),
    ("institute_name", "Institute"),
    ("academic_year", "Academic Year"),
    ("mobile", "Mobile"),
    ("batch", "Division"),
    ("total_fees", "Total Fees"),
    ("paid_amount", "Paid Amount"),
    ("due_amount", "Due Amount"),
    ("status", "Status"),
    ("session_status", "Session Status"),
    ("student_status", "Student Status"),
    ("first_name", "First Name"),
    ("middle_name", "Middle Name"),
    ("last_name", "Last Name"),
    ("username", "Username"),
    ("email", "Email"),
    ("profile_image", "Profile Photo"),
    ("pen_no", "PEN No"),
    ("appar_id", "Appar ID"),
    ("gr_number", "GR Number"),
    ("udise_number", "UDISE Number"),
    ("roll_number", "Roll Number"),
    ("gender", "Gender"),
    ("date_of_birth", "Date of Birth"),
    ("blood_group", "Blood Group"),
    ("religion", "Religion"),
    ("cast", "Cast"),
    ("caste_category", "Caste Category"),
    ("nationality", "Nationality"),
    ("aadhaar_number", "Aadhaar Number"),
    ("birth_certificate_number", "Birth Certificate Number"),
    ("place_of_birth", "Place of Birth"),
    ("mother_tongue", "Mother Tongue"),
    ("joined_on", "Joined On"),
    ("admission_class", "Admission Class"),
    ("current_class", "Current Class"),
    ("division", "Division"),
    ("medium", "Medium"),
    ("guardian_name", "Guardian Name"),
    ("guardian_relation", "Guardian Relation"),
    ("guardian_phone", "Guardian Phone"),
    ("guardian_email", "Guardian Email"),
    ("father_name", "Father Name"),
    ("father_occupation", "Father Occupation"),
    ("father_qualification", "Father Qualification"),
    ("father_mobile_number", "Father Mobile Number"),
    ("father_email", "Father Email"),
    ("father_aadhaar_number", "Father Aadhaar Number"),
    ("father_annual_income", "Father Annual Income"),
    ("mother_name", "Mother Name"),
    ("mother_occupation", "Mother Occupation"),
    ("mother_qualification", "Mother Qualification"),
    ("mother_mobile_number", "Mother Mobile Number"),
    ("mother_aadhaar_number", "Mother Aadhaar Number"),
    ("mother_annual_income", "Mother Annual Income"),
    ("guardian_address", "Guardian Address"),
    ("address", "Address"),
    ("current_house_number", "Current House Number"),
    ("current_street_area", "Current Street / Area"),
    ("current_village_city", "Current Village / City"),
    ("current_taluka", "Current Taluka"),
    ("current_district", "Current District"),
    ("current_state", "Current State"),
    ("current_pin_code", "Current PIN Code"),
    ("permanent_house_number", "Permanent House Number"),
    ("permanent_street_area", "Permanent Street / Area"),
    ("permanent_village_city", "Permanent Village / City"),
    ("permanent_taluka", "Permanent Taluka"),
    ("permanent_district", "Permanent District"),
    ("permanent_state", "Permanent State"),
    ("permanent_pin_code", "Permanent PIN Code"),
    ("current_school_name", "Current School / College"),
    ("current_school_address", "Current School Address"),
    ("previous_school_name", "Previous School / College"),
    ("previous_school_address", "Previous School Address"),
    ("previous_school_udise_code", "Previous School UDISE Code"),
    ("previous_class", "Previous Class"),
    ("previous_class_passed", "Previous Class Passed"),
    ("last_exam_result", "Last Exam Result"),
    ("result", "Result"),
    ("conduct", "Conduct"),
    ("reason_for_leaving", "Reason For Leaving"),
    ("date_of_leaving_school", "Date Of Leaving School"),
    ("tc_issue_date", "TC Issue Date"),
    ("bonafide_purpose", "Bonafide Purpose"),
    ("emergency_contact_number", "Emergency Contact Number"),
    ("is_active", "Active Login"),
]

STUDENT_EXPORT_DEFAULT_FIELDS = [
    "admission_number",
    "student_full_name",
    "mobile",
    "batch",
    "total_fees",
    "paid_amount",
    "due_amount",
    "status",
]


def get_student_session_fee_summary(session):
    fee_enrollments = session.enrollments.exclude(status=StudentEnrollment.Status.CANCELLED)
    invoices = session.fee_invoices.exclude(status=FeeInvoice.Status.CANCELLED)
    enrollment_fee_amount = sum(enrollment.total_course_fee for enrollment in fee_enrollments)
    invoiced_amount = Decimal("0.00")
    additional_fee_amount = Decimal("0.00")
    paid_amount = Decimal("0.00")
    for invoice in invoices:
        invoiced_amount += invoice.amount
        if not invoice.enrollment_id:
            additional_fee_amount += invoice.amount
        paid_amount += sum(payment.amount for payment in invoice.payments.filter(status=Payment.Status.ACTIVE))
    total_fee_amount = enrollment_fee_amount + additional_fee_amount if enrollment_fee_amount > 0 else invoiced_amount
    due_amount = total_fee_amount - paid_amount
    if due_amount < 0:
        due_amount = Decimal("0.00")
    return total_fee_amount, paid_amount, due_amount


def get_student_export_fee_summaries(sessions):
    target_sql, target_params = sessions.order_by().values("pk").query.sql_with_params()
    enrollment_table = connection.ops.quote_name(StudentEnrollment._meta.db_table)
    enrollment_course_table = connection.ops.quote_name(
        StudentEnrollment.courses.through._meta.db_table
    )
    course_table = connection.ops.quote_name(Course._meta.db_table)
    invoice_table = connection.ops.quote_name(FeeInvoice._meta.db_table)
    payment_table = connection.ops.quote_name(Payment._meta.db_table)
    sql = f"""
        WITH target_session_ids AS (
            {target_sql}
        ),
        target_sessions AS (
            SELECT DISTINCT pk AS id FROM target_session_ids
        ),
        enrollment_course_fees AS (
            SELECT sec.studentenrollment_id AS enrollment_id, SUM(c.fee_amount) AS total
            FROM {enrollment_course_table} sec
            INNER JOIN {course_table} c ON c.id = sec.course_id
            GROUP BY sec.studentenrollment_id
        ),
        enrollment_summary AS (
            SELECT
                se.academic_session_id AS session_id,
                SUM(
                    CASE
                        WHEN se.custom_fee_amount IS NOT NULL THEN se.custom_fee_amount
                        ELSE COALESCE(ecf.total, 0)
                    END
                ) AS enrollment_total
            FROM {enrollment_table} se
            INNER JOIN target_sessions ts ON ts.id = se.academic_session_id
            LEFT JOIN enrollment_course_fees ecf ON ecf.enrollment_id = se.id
            WHERE se.status <> %s
            GROUP BY se.academic_session_id
        ),
        invoice_summary AS (
            SELECT
                fi.academic_session_id AS session_id,
                SUM(fi.amount) AS invoiced_total,
                SUM(CASE WHEN fi.enrollment_id IS NULL THEN fi.amount ELSE 0 END) AS additional_total
            FROM {invoice_table} fi
            INNER JOIN target_sessions ts ON ts.id = fi.academic_session_id
            WHERE fi.status <> %s
            GROUP BY fi.academic_session_id
        ),
        payment_summary AS (
            SELECT fi.academic_session_id AS session_id, SUM(p.amount) AS paid_total
            FROM {payment_table} p
            INNER JOIN {invoice_table} fi ON fi.id = p.invoice_id
            INNER JOIN target_sessions ts ON ts.id = fi.academic_session_id
            WHERE p.status = %s AND fi.status <> %s
            GROUP BY fi.academic_session_id
        )
        SELECT
            ts.id,
            CASE
                WHEN COALESCE(es.enrollment_total, 0) > 0
                THEN COALESCE(es.enrollment_total, 0) + COALESCE(ins.additional_total, 0)
                ELSE COALESCE(ins.invoiced_total, 0)
            END AS total_fee,
            COALESCE(ps.paid_total, 0) AS paid_amount
        FROM target_sessions ts
        LEFT JOIN enrollment_summary es ON es.session_id = ts.id
        LEFT JOIN invoice_summary ins ON ins.session_id = ts.id
        LEFT JOIN payment_summary ps ON ps.session_id = ts.id
    """
    params = [
        *target_params,
        StudentEnrollment.Status.CANCELLED,
        FeeInvoice.Status.CANCELLED,
        Payment.Status.ACTIVE,
        FeeInvoice.Status.CANCELLED,
    ]
    summaries = {}
    with connection.cursor() as cursor:
        cursor.execute(sql, params)
        for session_id, total_fee, paid_amount in cursor.fetchall():
            total_fee = Decimal(str(total_fee or 0))
            paid_amount = Decimal(str(paid_amount or 0))
            summaries[session_id] = (
                total_fee,
                paid_amount,
                max(total_fee - paid_amount, Decimal("0.00")),
            )
    return summaries


def get_student_export_field_keys(request):
    allowed_fields = {key for key, _label in STUDENT_EXPORT_FIELD_OPTIONS}
    requested_fields = [field for field in request.GET.getlist("fields") if field in allowed_fields]
    return requested_fields or STUDENT_EXPORT_DEFAULT_FIELDS


def get_student_export_related_summaries(sessions):
    session_ids = sessions.order_by().values("pk")
    student_ids = sessions.order_by().values("student_id")
    guardian_summaries = {}
    for guardian in (
        GuardianProfile.objects.filter(student_id__in=Subquery(student_ids))
        .order_by("student_id", "-is_primary", "pk")
        .iterator(chunk_size=1000)
    ):
        guardian_summaries.setdefault(guardian.student_id, guardian)

    batch_summaries = defaultdict(list)
    batch_rows = (
        StudentEnrollment.objects.filter(academic_session_id__in=Subquery(session_ids))
        .exclude(status=StudentEnrollment.Status.CANCELLED)
        .values_list("academic_session_id", "batch__name")
        .order_by("academic_session_id", "batch__name")
    )
    for session_id, batch_name in batch_rows.iterator(chunk_size=1000):
        if batch_name and batch_name not in batch_summaries[session_id]:
            batch_summaries[session_id].append(batch_name)
    return guardian_summaries, batch_summaries


def student_export_row(
    session,
    selected_fields,
    fee_summaries,
    guardian_summaries=None,
    batch_summaries=None,
):
    student = session.student
    profile = getattr(student.user, "profile", None)
    if guardian_summaries is None:
        guardians = list(student.guardians.all())
        guardian = next((item for item in guardians if item.is_primary), guardians[0] if guardians else None)
    else:
        guardian = guardian_summaries.get(student.pk)
    if batch_summaries is None:
        batch_names = ", ".join(
            enrollment.batch.name
            for enrollment in session.enrollments.all()
            if enrollment.batch_id
        )
    else:
        batch_names = ", ".join(batch_summaries.get(session.pk, []))
    total_fee_amount, paid_amount, due_amount = fee_summaries.get(
        session.pk,
        (Decimal("0.00"), Decimal("0.00"), Decimal("0.00")),
    )
    full_name = student.user.get_full_name() or student.user.username
    field_values = {
        "student_id": student.pk,
        "admission_number": session.admission_number,
        "student_full_name": full_name,
        "name": full_name,
        "institute_name": student.institute.name if student.institute_id else "",
        "academic_year": session.academic_year.name if session.academic_year_id else "",
        "mobile": profile.phone if profile else "",
        "batch": batch_names,
        "total_fees": total_fee_amount,
        "paid_amount": paid_amount,
        "due_amount": due_amount,
        "status": get_student_session_status_meta(session)[1],
        "session_status": session.get_status_display(),
        "student_status": student.get_student_status_display(),
        "first_name": student.user.first_name,
        "middle_name": student.middle_name,
        "last_name": student.user.last_name,
        "username": student.user.username,
        "email": student.user.email,
        "profile_image": student.profile_image.url if student.profile_image else "",
        "pen_no": student.pen_no,
        "appar_id": student.appar_id,
        "gr_number": student.gr_number_udise,
        "udise_number": student.udise_number,
        "roll_number": student.roll_number,
        "gender": student.get_gender_display() if student.gender else "",
        "date_of_birth": student.date_of_birth.isoformat() if student.date_of_birth else "",
        "blood_group": student.blood_group,
        "religion": student.religion,
        "cast": student.cast,
        "caste_category": student.caste_category,
        "nationality": student.nationality,
        "aadhaar_number": student.aadhaar_number,
        "birth_certificate_number": student.birth_certificate_number,
        "place_of_birth": student.place_of_birth,
        "mother_tongue": student.mother_tongue,
        "joined_on": session.joined_on.isoformat() if session.joined_on else "",
        "admission_class": student.admission_class,
        "current_class": student.current_class,
        "division": student.division,
        "medium": student.medium,
        "guardian_name": guardian.name if guardian else "",
        "guardian_relation": guardian.relation if guardian else "",
        "guardian_phone": guardian.phone if guardian else "",
        "guardian_email": guardian.email if guardian else "",
        "father_name": student.father_name,
        "father_occupation": student.father_occupation,
        "father_qualification": student.father_qualification,
        "father_mobile_number": student.father_mobile_number,
        "father_email": student.father_email,
        "father_aadhaar_number": student.father_aadhaar_number,
        "father_annual_income": student.father_annual_income,
        "mother_name": student.mother_name,
        "mother_occupation": student.mother_occupation,
        "mother_qualification": student.mother_qualification,
        "mother_mobile_number": student.mother_mobile_number,
        "mother_aadhaar_number": student.mother_aadhaar_number,
        "mother_annual_income": student.mother_annual_income,
        "guardian_address": student.guardian_address,
        "address": student.address,
        "current_house_number": student.current_house_number,
        "current_street_area": student.current_street_area,
        "current_village_city": student.current_village_city,
        "current_taluka": student.current_taluka,
        "current_district": student.current_district,
        "current_state": student.current_state,
        "current_pin_code": student.current_pin_code,
        "permanent_house_number": student.permanent_house_number,
        "permanent_street_area": student.permanent_street_area,
        "permanent_village_city": student.permanent_village_city,
        "permanent_taluka": student.permanent_taluka,
        "permanent_district": student.permanent_district,
        "permanent_state": student.permanent_state,
        "permanent_pin_code": student.permanent_pin_code,
        "current_school_name": session.current_school_name,
        "current_school_address": session.current_school_address,
        "previous_school_name": session.previous_school_name,
        "previous_school_address": student.previous_school_address,
        "previous_school_udise_code": student.previous_school_udise_code,
        "previous_class": session.previous_class,
        "previous_class_passed": student.previous_class_passed,
        "last_exam_result": student.last_exam_result,
        "result": student.result,
        "conduct": student.conduct,
        "reason_for_leaving": student.reason_for_leaving,
        "date_of_leaving_school": student.date_of_leaving_school.isoformat()
        if student.date_of_leaving_school
        else "",
        "tc_issue_date": student.tc_issue_date.isoformat() if student.tc_issue_date else "",
        "bonafide_purpose": student.bonafide_purpose,
        "emergency_contact_number": student.emergency_contact_number,
        "is_active": "Yes" if student.is_active else "No",
    }
    return [field_values[field] for field in selected_fields]


def parse_excel_date_value(value):
    if not value:
        return None
    if hasattr(value, "date"):
        return value.date()
    if isinstance(value, date):
        return value
    text = str(value).strip()
    for fmt in ("%Y-%m-%d", "%d-%m-%Y", "%d/%m/%Y", "%m/%d/%Y"):
        try:
            return datetime.strptime(text, fmt).date()
        except ValueError:
            continue
    raise ValueError(f"Invalid date: {text}. Use YYYY-MM-DD.")


def bool_from_excel(value):
    if value in (True, False):
        return bool(value)
    text = str(value or "Yes").strip().lower()
    return text not in {"no", "false", "0", "inactive"}


def parse_student_import_row(row):
    first_name = str(row.get("First Name *") or "").strip()
    if not first_name:
        raise ValidationError("First Name is required.")

    gender_val = str(row.get("Gender") or "").strip().upper()
    if gender_val in {"MALE", "M"}:
        gender = StudentProfile.Gender.MALE
    elif gender_val in {"FEMALE", "F"}:
        gender = StudentProfile.Gender.FEMALE
    elif gender_val in {"OTHER", "O"}:
        gender = StudentProfile.Gender.OTHER
    else:
        gender = ""

    return {
        "first_name": first_name,
        "middle_name": str(row.get("Middle Name") or "").strip(),
        "last_name": str(row.get("Last Name") or "").strip(),
        "password": str(row.get("Password") or "Student@123"),
        "email": str(row.get("Email") or "").strip(),
        "phone": str(row.get("Phone") or "").strip(),
        "date_of_birth": parse_excel_date_value(row.get("Date of Birth")),
        "gender": gender,
        "blood_group": str(row.get("Blood Group") or "").strip(),
        "religion": str(row.get("Religion") or "").strip(),
        "cast": str(row.get("Cast") or "").strip(),
        "caste_category": str(row.get("Caste Category") or "").strip(),
        "nationality": str(row.get("Nationality") or "").strip(),
        "aadhaar_number": str(row.get("Aadhaar Number") or "").strip(),
        "birth_certificate_number": str(row.get("Birth Certificate Number") or "").strip(),
        "place_of_birth": str(row.get("Place of Birth") or "").strip(),
        "mother_tongue": str(row.get("Mother Tongue") or "").strip(),
        "pen_no": str(row.get("PEN No") or "").strip(),
        "appar_id": str(row.get("Appar ID") or "").strip(),
        "gr_number_udise": str(row.get("GR Number") or "").strip(),
        "udise_number": str(row.get("UDISE Number") or "").strip(),
        "roll_number": str(row.get("Roll Number") or "").strip(),
        "joined_on": parse_excel_date_value(row.get("Joined On")),
        "admission_class": str(row.get("Admission Class") or "").strip(),
        "current_class": str(row.get("Current Class") or "").strip(),
        "division": str(row.get("Division") or "").strip(),
        "medium": str(row.get("Medium") or "").strip(),
        "address": str(row.get("Address") or "").strip(),
        "current_house_number": str(row.get("Current House Number") or "").strip(),
        "current_street_area": str(row.get("Current Street / Area") or "").strip(),
        "current_village_city": str(row.get("Current Village / City") or "").strip(),
        "current_taluka": str(row.get("Current Taluka") or "").strip(),
        "current_district": str(row.get("Current District") or "").strip(),
        "current_state": str(row.get("Current State") or "").strip(),
        "current_pin_code": str(row.get("Current PIN Code") or "").strip(),
        "permanent_house_number": str(row.get("Permanent House Number") or "").strip(),
        "permanent_street_area": str(row.get("Permanent Street / Area") or "").strip(),
        "permanent_village_city": str(row.get("Permanent Village / City") or "").strip(),
        "permanent_taluka": str(row.get("Permanent Taluka") or "").strip(),
        "permanent_district": str(row.get("Permanent District") or "").strip(),
        "permanent_state": str(row.get("Permanent State") or "").strip(),
        "permanent_pin_code": str(row.get("Permanent PIN Code") or "").strip(),
        "guardian_name": str(row.get("Guardian Name") or "").strip(),
        "guardian_relation": str(row.get("Guardian Relation") or "").strip(),
        "guardian_phone": str(row.get("Guardian Phone") or row.get("Phone") or "").strip(),
        "guardian_email": str(row.get("Guardian Email") or "").strip(),
        "guardian_address": str(row.get("Guardian Address") or "").strip(),
        "father_name": str(row.get("Father Name") or "").strip(),
        "father_occupation": str(row.get("Father Occupation") or "").strip(),
        "father_qualification": str(row.get("Father Qualification") or "").strip(),
        "father_mobile_number": str(row.get("Father Mobile Number") or "").strip(),
        "father_email": str(row.get("Father Email") or "").strip(),
        "father_aadhaar_number": str(row.get("Father Aadhaar Number") or "").strip(),
        "father_annual_income": str(row.get("Father Annual Income") or "").strip(),
        "mother_name": str(row.get("Mother Name") or "").strip(),
        "mother_occupation": str(row.get("Mother Occupation") or "").strip(),
        "mother_qualification": str(row.get("Mother Qualification") or "").strip(),
        "mother_mobile_number": str(row.get("Mother Mobile Number") or "").strip(),
        "mother_aadhaar_number": str(row.get("Mother Aadhaar Number") or "").strip(),
        "mother_annual_income": str(row.get("Mother Annual Income") or "").strip(),
        "current_school_name": str(row.get("Current School / College") or "").strip(),
        "current_school_address": str(row.get("Current School Address") or "").strip(),
        "previous_school_name": str(row.get("Previous School / College") or "").strip(),
        "previous_school_address": str(row.get("Previous School Address") or "").strip(),
        "previous_school_udise_code": str(row.get("Previous School UDISE Code") or "").strip(),
        "previous_class": str(row.get("Previous Class") or "").strip(),
        "previous_class_passed": str(row.get("Previous Class Passed") or "").strip(),
        "last_exam_result": str(row.get("Last Exam Result") or "").strip(),
        "result": str(row.get("Result") or "").strip(),
        "conduct": str(row.get("Conduct") or "").strip(),
        "reason_for_leaving": str(row.get("Reason For Leaving") or "").strip(),
        "date_of_leaving_school": parse_excel_date_value(row.get("Date Of Leaving School")),
        "tc_issue_date": parse_excel_date_value(row.get("TC Issue Date")),
        "bonafide_purpose": str(row.get("Bonafide Purpose") or "").strip(),
        "emergency_contact_number": str(row.get("Emergency Contact Number") or "").strip(),
        "is_active": bool_from_excel(row.get("Active")),
    }


def match_student_import_headers(headers):
    expected = student_import_columns()
    submitted = [str(cell or "").strip() for cell in headers]
    while submitted and not submitted[-1]:
        submitted.pop()

    if not submitted or len(submitted) > len(expected):
        return False, []

    mismatched = [
        (index, actual, expected_header)
        for index, (actual, expected_header) in enumerate(zip(submitted, expected), start=1)
        if actual and actual != expected_header
    ]
    if mismatched:
        return False, []

    matching_count = sum(actual == expected_header for actual, expected_header in zip(submitted, expected))
    if matching_count < len(submitted) - 2:
        return False, []

    missing_headers = [
        expected[i]
        for i in range(len(submitted))
        if not submitted[i]
    ]
    return True, missing_headers


def validate_student_import_file(upload, institute, academic_year=None):
    academic_year = academic_year or get_or_create_academic_year(institute)
    try:
        workbook = load_workbook(upload, data_only=True)
        sheet = workbook["Students"] if "Students" in workbook.sheetnames else workbook.active
    except Exception as exc:
        return {
            "valid": False,
            "valid_count": 0,
            "errors": [f"Could not read Excel file: {exc}"],
            "warnings": [],
        }

    expected = student_import_columns()
    headers = [str(cell.value or "").strip() for cell in sheet[3]]
    headers_match, missing_headers = match_student_import_headers(headers)
    if not headers_match:
        return {
            "valid": False,
            "valid_count": 0,
            "errors": ["Invalid template format. Download the latest template and try again."],
            "warnings": [],
        }

    errors = []
    warnings = []
    if missing_headers:
        warnings.append(
            "Blank column header(s) were recovered from their template positions: "
            + ", ".join(missing_headers)
            + "."
        )
    cell_errors = {}
    preview_rows = []
    valid_count = 0
    seen_emails = {}
    seen_phones = {}
    existing_phones = set(
        UserProfile.objects.filter(institute=institute)
        .exclude(phone="")
        .values_list("phone", flat=True)
    )

    for row_number in range(4, sheet.max_row + 1):
        row_values = [sheet.cell(row=row_number, column=col).value for col in range(1, len(expected) + 1)]
        if not any(value not in (None, "") for value in row_values):
            continue

        row = dict(zip(expected, row_values))
        row_errors = []
        row_cell_errors = {}
        first_name = str(row["First Name *"] or "").strip()
        email = str(row["Email"] or "").strip().lower()
        phone = str(row["Phone"] or "").strip()

        if not first_name:
            error = "First Name is required."
            row_errors.append(error)
            row_cell_errors["First Name *"] = error
        if phone:
            if phone in existing_phones:
                error = f"Mobile number already exists: {phone}."
                row_errors.append(error)
                row_cell_errors["Phone"] = error
            if phone in seen_phones:
                error = f"Duplicate mobile number in file. Also used on row {seen_phones[phone]}."
                row_errors.append(error)
                row_cell_errors["Phone"] = error
            seen_phones[phone] = row_number
        else:
            error = "Phone is required and must be unique."
            row_errors.append(error)
            row_cell_errors["Phone"] = error
        if email:
            if email in seen_emails:
                warnings.append(f"Row {row_number}: Email also appears on row {seen_emails[email]} ({email}).")
            seen_emails[email] = row_number
        for date_column in ("Date of Birth", "Joined On", "Date Of Leaving School", "TC Issue Date"):
            try:
                parse_excel_date_value(row.get(date_column))
            except ValueError as exc:
                row_errors.append(str(exc))
                row_cell_errors[date_column] = str(exc)
        if not row["Password"]:
            warnings.append(f"Row {row_number}: Password is blank. Default Student@123 will be used.")

        if row_errors:
            errors.extend(f"Row {row_number}: {error}" for error in row_errors)
        else:
            valid_count += 1
        if row_cell_errors:
            cell_errors[str(row_number)] = row_cell_errors
        preview_rows.append(
            {
                "row_number": row_number,
                "values": ["" if value is None else str(value) for value in row_values],
                "errors": row_cell_errors,
            }
        )

    if valid_count == 0 and not errors:
        errors.append("No student rows found in the file.")

    return {
        "valid": not errors and valid_count > 0,
        "valid_count": valid_count,
        "errors": errors,
        "warnings": warnings,
        "prefix": f"{get_student_admission_prefix(institute, academic_year)}0001",
        "headers": expected,
        "rows": preview_rows[:100],
        "cell_errors": cell_errors,
    }


@feature_required("students.create", "students.manage")
def student_import_template(request):
    institute = get_current_institute(request)
    academic_year = get_current_academic_year(request, institute)
    workbook = Workbook()
    sheet = workbook.active
    sheet.title = "Students"
    columns = student_import_columns()
    border = style_student_workbook_header(sheet, "Student Bulk Import Template", len(columns))
    sheet.merge_cells(start_row=2, start_column=1, end_row=2, end_column=len(columns))
    sheet.cell(
        row=2,
        column=1,
        value=f"Admission number will be generated automatically like {get_student_admission_prefix(institute, academic_year)}0001",
    )
    sheet.cell(row=2, column=1).font = Font(italic=True, color="64748B")
    for col, header in enumerate(columns, start=1):
        sheet.cell(row=3, column=col, value=header)
        sheet.column_dimensions[get_column_letter(col)].width = 22
    examples = [
        "Rohan",
        "Kumar",
        "Sharma",
        "",
        "rohan@example.com",
        "9876543210",
        "2010-05-12",
        "Male",
        "O+",
        "Hindu",
        "General",
        "General",
        "Indian",
        "123456789012",
        "BC12345",
        "Mumbai",
        "Hindi",
        "PEN123456",
        "APPAR123456",
        "GR1001",
        "UDISE12345",
        "101",
        timezone.localdate().isoformat(),
        "10th",
        "10th",
        "A",
        "English",
        "Student address",
        "H-123",
        "MG Road",
        "Mumbai",
        "Mumbai",
        "Mumbai",
        "Maharashtra",
        "400001",
        "H-123",
        "MG Road",
        "Mumbai",
        "Mumbai",
        "Mumbai",
        "Maharashtra",
        "400001",
        "Mahesh Sharma",
        "Father",
        "9876543210",
        "guardian@example.com",
        "Guardian address",
        "Mahesh Sharma",
        "Business",
        "Graduate",
        "9876543210",
        "father@example.com",
        "123456789012",
        "500000",
        "Sunita Sharma",
        "Homemaker",
        "Graduate",
        "9876543211",
        "123456789013",
        "0",
        "Saint Monica International School",
        "School address",
        "Previous School",
        "Previous School address",
        "UDISE98765",
        "9th",
        "9th",
        "Passed",
        "Pass",
        "Good",
        "",
        "",
        "",
        "",
        "9876543210",
        "Yes",
    ]
    for col, value in enumerate(examples, start=1):
        cell = sheet.cell(row=4, column=col, value=value)
        cell.border = border
        cell.fill = PatternFill("solid", fgColor="F8FAFC")
    sheet.freeze_panes = "A4"

    info = workbook.create_sheet("Instructions")
    info["A1"] = "Instructions"
    info["A1"].font = Font(size=16, bold=True, color="0F766E")
    info["A3"] = "1. Do not add Admission Number. It is generated automatically."
    info["A4"] = "2. First Name is required."
    info["A5"] = "3. Username is generated automatically and is the same as the admission number."
    info["A6"] = "4. Password is optional. If blank, Student@123 will be used."
    info["A7"] = "5. Dates can be YYYY-MM-DD or DD-MM-YYYY."
    info.column_dimensions["A"].width = 90

    buffer = BytesIO()
    workbook.save(buffer)
    buffer.seek(0)
    response = HttpResponse(
        buffer.getvalue(),
        content_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
    )
    response["Content-Disposition"] = 'attachment; filename="student_import_template.xlsx"'
    return response


def _truncate_pdf_cell(value, max_chars):
    text = str(value if value is not None else "").replace("\r", " ").replace("\n", " ").strip()
    if len(text) <= max_chars:
        return text
    if max_chars <= 3:
        return text[:max_chars]
    return text[: max_chars - 3] + "..."


def build_student_export_pdf(
    sessions,
    columns,
    selected_fields,
    fee_summaries,
    guardian_summaries,
    batch_summaries,
    institute=None,
    academic_year=None,
    search_query="",
    status_filter="",
    selected_batch=None,
):
    width, height = 842, 595
    margin_x = 28
    usable_width = width - (margin_x * 2)

    pdf_pairs = list(zip(columns, selected_fields))[:10]
    if not pdf_pairs:
        pdf_pairs = [("Admission Number", "admission_number"), ("Name", "name")]
    pdf_columns = [col for col, _ in pdf_pairs]
    pdf_fields = [field for _, field in pdf_pairs]

    weight_map = {
        "admission_number": 1.35,
        "student_full_name": 1.9,
        "name": 1.75,
        "guardian_name": 1.45,
        "guardian_phone": 1.15,
        "mobile": 1.15,
        "batch": 1.25,
        "email": 1.6,
        "address": 1.9,
        "total_fees": 0.95,
        "paid_amount": 0.95,
        "due_amount": 0.95,
        "status": 0.85,
        "student_id": 0.8,
        "roll_number": 0.8,
    }
    weights = [weight_map.get(field, 1.0) for field in pdf_fields]
    total_weight = sum(weights) or 1.0
    col_widths = [(w / total_weight) * usable_width for w in weights]

    rows_data = [
        student_export_row(
            session,
            pdf_fields,
            fee_summaries,
            guardian_summaries,
            batch_summaries,
        )
        for session in sessions.iterator(chunk_size=500)
    ]

    rows_per_page = 18
    chunks = [rows_data[i:i + rows_per_page] for i in range(0, len(rows_data), rows_per_page)] or [[]]
    institute_name = institute.name if institute else "UltraCoachMatrix"
    session_label = academic_year.name if academic_year else "All Sessions"
    now_dt = timezone.now()
    if timezone.is_aware(now_dt):
        now_dt = timezone.localtime(now_dt)
    generated_at = now_dt.strftime("%d-%m-%Y %I:%M %p")
    filter_parts = [f"Session: {session_label}"]
    if status_filter:
        filter_parts.append(f"Status: {status_filter.title()}")
    if selected_batch:
        filter_parts.append(f"Division: {selected_batch.label_with_class}")
    if search_query:
        filter_parts.append(f"Search: {search_query}")
    filter_line = " | ".join(filter_parts)

    pages = []
    for page_num, chunk in enumerate(chunks, start=1):
        stream = ""
        stream += pdf_rect(0, 545, width, 50, "0.059 0.463 0.431")
        stream += pdf_text(margin_x, 570, "Student Admissions Records", 17, "F2", "1 1 1")
        stream += pdf_text(
            margin_x,
            553,
            f"{_truncate_pdf_cell(institute_name, 48)} | Generated {generated_at}",
            8,
            "F1",
            "0.88 0.98 0.96",
        )
        stream += pdf_text(width - 96, 553, f"Page {page_num} of {len(chunks)}", 8, "F1", "1 1 1")

        kpis = [
            ("TOTAL STUDENTS", str(len(rows_data))),
            ("COLUMNS SHOWN", str(len(pdf_columns))),
            ("ACADEMIC SESSION", _truncate_pdf_cell(session_label, 18)),
        ]
        kx = margin_x
        for klabel, kvalue in kpis:
            stream += pdf_rect(kx, 502, 165, 32, "0.94 0.99 0.98")
            stream += pdf_text(kx + 8, 521, klabel, 6.5, "F1", "0.35 0.44 0.42")
            stream += pdf_text(kx + 8, 508, kvalue, 11, "F2", "0.06 0.09 0.16")
            kx += 177

        stream += pdf_text(margin_x, 484, _truncate_pdf_cell(filter_line, 135), 8, "F1", "0.39 0.45 0.55")

        y = 458
        stream += pdf_rect(margin_x, y - 6, usable_width, 22, "0.06 0.09 0.16")
        hx = margin_x
        for header, col_w in zip(pdf_columns, col_widths):
            max_chars = max(5, int((col_w - 8) / 4.3))
            stream += pdf_text(hx + 4, y, _truncate_pdf_cell(header, max_chars), 7.5, "F2", "1 1 1")
            hx += col_w

        y -= 22
        if not chunk:
            stream += pdf_rect(margin_x, y - 5, usable_width, 22, "0.97 0.98 0.99")
            stream += pdf_text(margin_x + 12, y, "No student records match the selected filters.", 8.5, "F1", "0.39 0.45 0.55")
        else:
            for row_idx, row_values in enumerate(chunk):
                if row_idx % 2 == 1:
                    stream += pdf_rect(margin_x, y - 5, usable_width, 20, "0.95 0.99 0.98")
                rx = margin_x
                for val, col_w in zip(row_values, col_widths):
                    max_chars = max(5, int((col_w - 8) / 4.0))
                    stream += pdf_text(rx + 4, y, _truncate_pdf_cell(val, max_chars), 7.2, "F1", "0.06 0.09 0.16")
                    rx += col_w
                y -= 20

        stream += pdf_text(margin_x, 24, "UltraCoachMatrix Student Admissions Export", 7.5, "F1", "0.39 0.45 0.55")
        pages.append(stream)

    return build_pdf_document(pages, width=width, height=height)


@feature_required("students.view", "students.create", "students.edit", "students.update", "students.delete", "students.manage", "reports.view", "students.export")
def student_export(request):
    institute = get_current_institute(request)
    academic_year = get_current_academic_year(request, institute)
    sessions = StudentAcademicSession.objects.select_related(
        "student",
        "student__institute",
        "student__user",
        "student__user__profile",
        "academic_year",
    )
    if institute:
        sessions = sessions.filter(institute=institute)
    if academic_year:
        sessions = sessions.filter(academic_year=academic_year)
    search_query = request.GET.get("search", "").strip()
    status_filter = request.GET.get("status", "").strip()
    batch_filter = request.GET.get("batch", "").strip()
    batch_queryset = (
        Batch.objects.filter(institute=institute, is_active=True).prefetch_related("courses")
        if institute
        else Batch.objects.none()
    )
    if academic_year:
        batch_queryset = batch_queryset.filter(academic_year=academic_year)
    selected_batch = batch_queryset.filter(pk=batch_filter).first() if batch_filter else None
    if batch_filter:
        if selected_batch:
            sessions = sessions.filter(enrollments__batch=selected_batch).distinct()
        else:
            sessions = sessions.none()
    if search_query:
        sessions = sessions.filter(
            Q(admission_number__icontains=search_query)
            | Q(student__user__first_name__icontains=search_query)
            | Q(student__user__last_name__icontains=search_query)
            | Q(student__user__username__icontains=search_query)
            | Q(student__user__email__icontains=search_query)
            | Q(student__user__profile__phone__icontains=search_query)
            | Q(student__guardians__name__icontains=search_query)
            | Q(student__guardians__phone__icontains=search_query)
        ).distinct()
    if status_filter == "active":
        sessions = sessions.filter(active_student_session_filter())
    elif status_filter == "inactive":
        sessions = sessions.exclude(active_student_session_filter())

    selected_fields = get_student_export_field_keys(request)
    field_labels = dict(STUDENT_EXPORT_FIELD_OPTIONS)
    columns = [field_labels[field] for field in selected_fields]
    session_count = sessions.count()
    fee_summaries = get_student_export_fee_summaries(sessions)
    guardian_summaries, batch_summaries = get_student_export_related_summaries(sessions)
    sessions = sessions.order_by("admission_number")

    export_format = request.GET.get("format", "").strip().lower()
    if export_format == "pdf":
        pdf_bytes = build_student_export_pdf(
            sessions=sessions,
            columns=columns,
            selected_fields=selected_fields,
            fee_summaries=fee_summaries,
            guardian_summaries=guardian_summaries,
            batch_summaries=batch_summaries,
            institute=institute,
            academic_year=academic_year,
            search_query=search_query,
            status_filter=status_filter,
            selected_batch=selected_batch,
        )
        response = HttpResponse(pdf_bytes, content_type="application/pdf")
        response["Content-Disposition"] = 'attachment; filename="student_export.pdf"'
        return response

    stream_threshold = int(getattr(settings, "STUDENT_EXPORT_CSV_THRESHOLD", 2000))
    if export_format == "csv" or session_count >= stream_threshold:
        class CsvEcho:
            def write(self, value):
                return value

        writer = csv.writer(CsvEcho())

        def stream_rows():
            yield "\ufeff"
            yield writer.writerow(columns)
            for session in sessions.iterator(chunk_size=500):
                yield writer.writerow(
                    student_export_row(
                        session,
                        selected_fields,
                        fee_summaries,
                        guardian_summaries,
                        batch_summaries,
                    )
                )

        response = StreamingHttpResponse(
            stream_rows(),
            content_type="text/csv; charset=utf-8",
        )
        response["Content-Disposition"] = 'attachment; filename="student_export.csv"'
        response["X-Export-Mode"] = "streamed"
        return response

    workbook = Workbook()
    sheet = workbook.active
    sheet.title = "Students"
    border = style_student_workbook_header(sheet, "Student Export", len(columns))
    for col, header in enumerate(columns, start=1):
        sheet.cell(row=3, column=col, value=header)
        sheet.column_dimensions[get_column_letter(col)].width = 22
    for row, session in enumerate(sessions, start=4):
        values = student_export_row(
            session,
            selected_fields,
            fee_summaries,
            guardian_summaries,
            batch_summaries,
        )
        for col, value in enumerate(values, start=1):
            cell = sheet.cell(row=row, column=col, value=value)
            cell.border = border
            cell.alignment = Alignment(vertical="center")
    sheet.freeze_panes = "A4"
    sheet.auto_filter.ref = f"A3:{get_column_letter(len(columns))}{max(4, session_count + 3)}"
    buffer = BytesIO()
    workbook.save(buffer)
    buffer.seek(0)
    response = HttpResponse(
        buffer.getvalue(),
        content_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
    )
    response["Content-Disposition"] = 'attachment; filename="student_export.xlsx"'
    return response


@feature_required("students.create", "students.manage")
def student_bulk_import_validate(request):
    institute = get_current_institute(request)
    academic_year = get_current_academic_year(request, institute)
    if request.method != "POST":
        return JsonResponse({"valid": False, "errors": ["Invalid request."], "warnings": [], "valid_count": 0}, status=405)
    upload = request.FILES.get("student_file")
    if not upload:
        return JsonResponse(
            {"valid": False, "errors": ["Select an Excel file before validation."], "warnings": [], "valid_count": 0},
            status=400,
        )
    result = validate_student_import_file(upload, institute, academic_year)
    return JsonResponse(result)


@feature_required("students.create", "students.manage")
def student_bulk_import(request):
    institute = get_current_institute(request)
    academic_year = get_current_academic_year(request, institute)
    if request.method != "POST":
        return redirect("institute_admin:student_list")
    upload = request.FILES.get("student_file")
    if not upload:
        messages.error(request, "Select an Excel file before importing students.")
        return redirect("institute_admin:student_list")

    validation = validate_student_import_file(upload, institute, academic_year)
    if hasattr(upload, "seek"):
        upload.seek(0)
    if validation["errors"]:
        messages.error(request, "Fix validation errors before importing: " + " | ".join(validation["errors"][:5]))
        return redirect("institute_admin:student_list")

    background_threshold = int(
        getattr(settings, "STUDENT_IMPORT_BACKGROUND_THRESHOLD", 500)
    )
    if validation["valid_count"] >= background_threshold:
        if hasattr(upload, "seek"):
            upload.seek(0)
        job = enqueue_background_job(
            BackgroundJob.JobType.STUDENT_IMPORT,
            institute=institute,
            academic_year=academic_year,
            created_by=request.user,
            payload={"row_count": validation["valid_count"]},
            input_file=upload,
        )
        messages.success(
            request,
            f"Import of {validation['valid_count']} students queued as job #{job.pk}. "
            "It will run in the background.",
        )
        return redirect("institute_admin:student_list")

    try:
        workbook = load_workbook(upload, data_only=True)
        sheet = workbook["Students"] if "Students" in workbook.sheetnames else workbook.active
    except Exception as exc:
        messages.error(request, f"Could not read Excel file: {exc}")
        return redirect("institute_admin:student_list")

    headers = [str(cell.value or "").strip() for cell in sheet[3]]
    expected = student_import_columns()
    headers_match, _missing_headers = match_student_import_headers(headers)
    if not headers_match:
        messages.error(request, "Invalid template format. Download the latest template and try again.")
        return redirect("institute_admin:student_list")

    rows_to_import = []
    errors = []
    for row_number in range(4, sheet.max_row + 1):
        row_values = [sheet.cell(row=row_number, column=col).value for col in range(1, len(expected) + 1)]
        if not any(value not in (None, "") for value in row_values):
            continue
        row = dict(zip(expected, row_values))
        try:
            parsed = parse_student_import_row(row)
            parsed["row_number"] = row_number
            rows_to_import.append(parsed)
        except Exception as exc:
            errors.append(f"Row {row_number}: {exc}")

    if errors:
        messages.error(request, "Import failed: " + " | ".join(errors[:5]))
        return redirect("institute_admin:student_list")

    prefix = get_student_admission_prefix(institute, academic_year)
    sequence = get_last_student_admission_sequence(institute, academic_year) + 1
    username_prefix = build_student_username(institute, prefix)
    reserved_usernames = set(
        User.objects.filter(username__startswith=username_prefix).values_list("username", flat=True)
    )

    password_hashes = {}
    users = []
    for row in rows_to_import:
        while True:
            admission_number = f"{prefix}{sequence:04d}"
            username = build_student_username(institute, admission_number)
            sequence += 1
            if username not in reserved_usernames:
                reserved_usernames.add(username)
                break
        row["admission_number"] = admission_number
        row["username"] = username
        password = row["password"]
        if password not in password_hashes:
            password_hashes[password] = make_password(password)
        users.append(
            User(
                username=row["username"],
                first_name=row["first_name"],
                last_name=row["last_name"],
                email=row["email"],
                password=password_hashes[password],
                is_active=row["is_active"],
            )
        )

    created_count = 0
    try:
        with transaction.atomic():
            User.objects.bulk_create(users, batch_size=500)
            users_by_username = User.objects.in_bulk(
                [row["username"] for row in rows_to_import],
                field_name="username",
            )

            user_profiles = []
            students = []
            for row in rows_to_import:
                user = users_by_username[row["username"]]
                user_profiles.append(
                    UserProfile(
                        user=user,
                        institute=institute,
                        role=UserProfile.Role.STUDENT_PARENT,
                        phone=row["phone"],
                    )
                )
                students.append(
                    StudentProfile(
                        institute=institute,
                        academic_year=academic_year,
                        user=user,
                        admission_number=row["admission_number"],
                        pen_no=row["pen_no"],
                        appar_id=row["appar_id"],
                        gr_number_udise=row["gr_number_udise"],
                        udise_number=row["udise_number"],
                        roll_number=row["roll_number"],
                        middle_name=row["middle_name"],
                        gender=row["gender"],
                        date_of_birth=row["date_of_birth"],
                        blood_group=row["blood_group"],
                        religion=row["religion"],
                        cast=row["cast"],
                        caste_category=row["caste_category"],
                        nationality=row["nationality"],
                        aadhaar_number=row["aadhaar_number"],
                        birth_certificate_number=row["birth_certificate_number"],
                        place_of_birth=row["place_of_birth"],
                        mother_tongue=row["mother_tongue"],
                        father_name=row["father_name"],
                        father_occupation=row["father_occupation"],
                        father_qualification=row["father_qualification"],
                        father_mobile_number=row["father_mobile_number"],
                        father_email=row["father_email"],
                        father_aadhaar_number=row["father_aadhaar_number"],
                        father_annual_income=row["father_annual_income"],
                        mother_name=row["mother_name"],
                        mother_occupation=row["mother_occupation"],
                        mother_qualification=row["mother_qualification"],
                        mother_mobile_number=row["mother_mobile_number"],
                        mother_aadhaar_number=row["mother_aadhaar_number"],
                        mother_annual_income=row["mother_annual_income"],
                        guardian_address=row["guardian_address"],
                        current_house_number=row["current_house_number"],
                        current_street_area=row["current_street_area"],
                        current_village_city=row["current_village_city"],
                        current_taluka=row["current_taluka"],
                        current_district=row["current_district"],
                        current_state=row["current_state"],
                        current_pin_code=row["current_pin_code"],
                        permanent_house_number=row["permanent_house_number"],
                        permanent_street_area=row["permanent_street_area"],
                        permanent_village_city=row["permanent_village_city"],
                        permanent_taluka=row["permanent_taluka"],
                        permanent_district=row["permanent_district"],
                        permanent_state=row["permanent_state"],
                        permanent_pin_code=row["permanent_pin_code"],
                        joined_on=row["joined_on"],
                        address=row["address"],
                        admission_class=row["admission_class"],
                        current_class=row["current_class"],
                        division=row["division"],
                        medium=row["medium"],
                        current_school_name=row["current_school_name"],
                        current_school_address=row["current_school_address"],
                        previous_school_name=row["previous_school_name"],
                        previous_school_address=row["previous_school_address"],
                        previous_school_udise_code=row["previous_school_udise_code"],
                        previous_class=row["previous_class"],
                        previous_class_passed=row["previous_class_passed"],
                        last_exam_result=row["last_exam_result"],
                        result=row["result"],
                        conduct=row["conduct"],
                        reason_for_leaving=row["reason_for_leaving"],
                        date_of_leaving_school=row["date_of_leaving_school"],
                        tc_issue_date=row["tc_issue_date"],
                        bonafide_purpose=row["bonafide_purpose"],
                        emergency_contact_number=row["emergency_contact_number"],
                        is_active=row["is_active"],
                    )
                )

            UserProfile.objects.bulk_create(user_profiles, batch_size=500)
            StudentProfile.objects.bulk_create(students, batch_size=500)
            students_by_user_id = StudentProfile.objects.in_bulk(
                [user.pk for user in users_by_username.values()],
                field_name="user_id",
            )

            sessions = []
            guardians = []
            for row in rows_to_import:
                user = users_by_username[row["username"]]
                student = students_by_user_id[user.pk]
                sessions.append(
                    StudentAcademicSession(
                        institute=institute,
                        student=student,
                        academic_year=academic_year,
                        admission_number=row["admission_number"],
                        joined_on=row["joined_on"],
                        status=(
                            StudentAcademicSession.Status.ACTIVE
                            if row["is_active"]
                            else StudentAcademicSession.Status.LEFT
                        ),
                        current_school_name=row["current_school_name"],
                        current_school_address=row["current_school_address"],
                        previous_school_name=row["previous_school_name"],
                        previous_class=row["previous_class"],
                    )
                )
                if row["guardian_name"] or row["guardian_phone"]:
                    guardians.append(
                        GuardianProfile(
                            student=student,
                            name=row["guardian_name"] or "Primary Guardian",
                            relation=row["guardian_relation"],
                            phone=row["guardian_phone"],
                            email=row["guardian_email"],
                            is_primary=True,
                        )
                    )
            StudentAcademicSession.objects.bulk_create(sessions, batch_size=500)
            if guardians:
                GuardianProfile.objects.bulk_create(guardians, batch_size=500)
            created_count = len(rows_to_import)
            student_credentials = [
                (
                    students_by_user_id[users_by_username[row["username"]].pk].pk,
                    row["password"],
                )
                for row in rows_to_import
            ]
            on_commit_email(send_bulk_student_welcomes, student_credentials)
    except Exception as exc:
        messages.error(request, f"Import failed. No students were created: {exc}")
        return redirect("institute_admin:student_list")

    if created_count:
        invalidate_dashboard_summary(institute.pk, academic_year.pk)
        messages.success(request, f"{created_count} student(s) imported successfully.")
    return redirect("institute_admin:student_list")


@feature_required("students.view", "students.create", "students.edit", "students.update", "students.delete", "students.manage", "students.documents", "students.documents_view", "students.promotion")
def student_dashboard(request, pk):
    institute = get_current_institute(request)
    academic_year = get_current_academic_year(request, institute)
    session_queryset = StudentAcademicSession.objects.select_related(
        "institute",
        "academic_year",
        "student",
        "student__institute",
        "student__user",
        "student__user__profile",
    ).prefetch_related(
        "student__guardians",
        "student__documents",
        "student__enrollments__batch",
        "student__enrollments__courses",
    )
    if institute:
        session_queryset = session_queryset.filter(institute=institute)
    if academic_year:
        session_queryset = session_queryset.filter(academic_year=academic_year)
    student_session = get_object_or_404(session_queryset, student_id=pk)
    student = student_session.student

    enrollments = student_session.enrollments.select_related("batch").prefetch_related("courses", "batch__courses").order_by("-enrolled_on", "-pk")
    fee_enrollments = enrollments.exclude(status=StudentEnrollment.Status.CANCELLED)
    invoices = (
        FeeInvoice.objects.filter(student=student, academic_session=student_session)
        .select_related("category", "batch", "course", "enrollment", "enrollment__batch")
        .prefetch_related("payments", "batch__courses", "enrollment__courses", "enrollment__batch__courses")
        .order_by("-created_at", "-pk")
    )
    payments = (
        Payment.objects.filter(invoice__student=student, invoice__academic_session=student_session)
        .select_related("invoice", "invoice__course", "invoice__batch", "invoice__enrollment", "invoice__enrollment__batch", "received_by")
        .prefetch_related("invoice__batch__courses", "invoice__enrollment__courses", "invoice__enrollment__batch__courses")
        .order_by("-created_at", "-pk")
    )
    transfer_certificates = (
        student.transfer_certificates.select_related("generated_by", "cancelled_by", "academic_session")
        .filter(academic_session=student_session)
        .order_by("-generated_at", "-pk")
    )
    bonafide_certificates = (
        student.bonafide_certificates.select_related("generated_by", "cancelled_by", "academic_session")
        .filter(academic_session=student_session)
        .order_by("-generated_at", "-pk")
    )
    payment_activities = (
        PaymentActivity.objects.filter(payment__invoice__student=student, payment__invoice__academic_session=student_session)
        .select_related(
            "payment",
            "payment__invoice",
            "payment__invoice__course",
            "payment__invoice__batch",
            "payment__invoice__enrollment",
            "payment__invoice__enrollment__batch",
            "performed_by",
        )
        .prefetch_related(
            "payment__invoice__batch__courses",
            "payment__invoice__enrollment__courses",
            "payment__invoice__enrollment__batch__courses",
        )
        .order_by("-performed_at", "-pk")[:20]
    )
    attendance_date_from = request.GET.get("attendance_date_from", "").strip()
    attendance_date_to = request.GET.get("attendance_date_to", "").strip()
    attendance_status_filter = request.GET.get("attendance_status", "").strip()
    attendance_batch_filter = request.GET.get("attendance_batch", "").strip()
    attendance_filter_active = any(
        [
            attendance_date_from,
            attendance_date_to,
            attendance_status_filter,
            attendance_batch_filter,
        ]
    )
    attendance_records_queryset = Attendance.objects.filter(
        student=student,
        academic_session=student_session,
    ).select_related("batch", "marked_by")
    date_from = parse_date(attendance_date_from)
    date_to = parse_date(attendance_date_to)
    if date_from:
        attendance_records_queryset = attendance_records_queryset.filter(date__gte=date_from)
    if date_to:
        attendance_records_queryset = attendance_records_queryset.filter(date__lte=date_to)
    if attendance_status_filter in Attendance.Status.values:
        attendance_records_queryset = attendance_records_queryset.filter(status=attendance_status_filter)
    else:
        attendance_status_filter = ""
    if attendance_batch_filter:
        attendance_records_queryset = attendance_records_queryset.filter(batch_id=attendance_batch_filter)
    attendance_records_queryset = attendance_records_queryset.order_by("-date", "-pk")
    attendance_records = list(
        attendance_records_queryset if attendance_filter_active else attendance_records_queryset[:10]
    )
    attendance_batch_options = (
        Batch.objects.filter(
            pk__in=Attendance.objects.filter(
                student=student,
                academic_session=student_session,
            ).values("batch_id")
        )
        .order_by("name")
        .distinct()
    )

    invoice_rows = []
    invoiced_amount = Decimal("0.00")
    additional_fee_amount = Decimal("0.00")
    raw_paid_amount = Decimal("0.00")
    service_rows = []
    excess_credit = Decimal("0.00")
    enrollment_invoice_ids = set()
    additional_groups = {}

    active_payments_by_enrollment = {
        row["invoice__enrollment_id"]: row["total"] or Decimal("0.00")
        for row in (
            Payment.objects.filter(
                invoice__student=student,
                invoice__academic_session=student_session,
                invoice__enrollment_id__in=fee_enrollments.values("pk"),
                status=Payment.Status.ACTIVE,
            )
            .values("invoice__enrollment_id")
            .annotate(total=Sum("amount"))
        )
    }

    for invoice in invoices:
        paid_amount = sum(
            payment.amount
            for payment in invoice.payments.all()
            if payment.status == Payment.Status.ACTIVE
        )
        due_amount = invoice.amount - paid_amount
        if due_amount < 0:
            due_amount = Decimal("0.00")
        if invoice.status != FeeInvoice.Status.CANCELLED:
            invoiced_amount += invoice.amount
            if not invoice.enrollment_id:
                additional_fee_amount += invoice.amount
            raw_paid_amount += paid_amount
            if invoice.enrollment_id:
                enrollment_invoice_ids.add(invoice.pk)
            else:
                group_key = f"category-{invoice.category_id}" if invoice.category_id else f"invoice-{invoice.pk}"
                if group_key not in additional_groups:
                    additional_groups[group_key] = {
                        "title": invoice.category.name if invoice.category_id else format_invoice_title_with_class(invoice),
                        "category": invoice.category.name if invoice.category_id else "General",
                        "amount": Decimal("0.00"),
                        "actual_paid": Decimal("0.00"),
                        "due_date": invoice.due_date,
                        "adjusted_credit": Decimal("0.00"),
                    }
                additional_groups[group_key]["amount"] += invoice.amount
                additional_groups[group_key]["actual_paid"] += paid_amount
                if invoice.due_date and invoice.due_date > additional_groups[group_key]["due_date"]:
                    additional_groups[group_key]["due_date"] = invoice.due_date

    for enrollment in fee_enrollments:
        enrollment_paid = active_payments_by_enrollment.get(enrollment.pk, Decimal("0.00"))
        display_paid = min(enrollment_paid, enrollment.total_course_fee)
        if enrollment_paid > enrollment.total_course_fee:
            excess_credit += enrollment_paid - enrollment.total_course_fee
        service_rows.append(
            {
                "title": format_enrollment_fee_title(enrollment),
                "category": "Enrollment",
                "amount": enrollment.total_course_fee,
                "paid_amount": display_paid,
                "actual_paid": enrollment_paid,
                "due_amount": enrollment.total_course_fee - display_paid,
                "due_date": enrollment.enrolled_on,
                "status": "PAID" if display_paid >= enrollment.total_course_fee else "PARTIAL" if display_paid > 0 else "UNPAID",
                "adjusted_credit": Decimal("0.00"),
            }
        )

    for group in additional_groups.values():
        display_paid = min(group["actual_paid"], group["amount"])
        if group["actual_paid"] > group["amount"]:
            excess_credit += group["actual_paid"] - group["amount"]
        service_rows.append(
            {
                "title": group["title"],
                "category": group["category"],
                "amount": group["amount"],
                "paid_amount": display_paid,
                "actual_paid": group["actual_paid"],
                "due_amount": group["amount"] - display_paid,
                "due_date": group["due_date"],
                "status": "PAID" if display_paid >= group["amount"] else "PARTIAL" if display_paid > 0 else "UNPAID",
                "adjusted_credit": Decimal("0.00"),
            }
        )

    for row in service_rows:
        if excess_credit <= 0:
            break
        if row["due_amount"] <= 0:
            continue
        credit = min(row["due_amount"], excess_credit)
        row["paid_amount"] += credit
        row["due_amount"] -= credit
        row["adjusted_credit"] += credit
        excess_credit -= credit

    for row in service_rows:
        if row["due_amount"] <= 0:
            row["due_amount"] = Decimal("0.00")
            row["status"] = "PAID"
        elif row["paid_amount"] > 0:
            row["status"] = "PARTIAL"
        else:
            row["status"] = "UNPAID"
        invoice_rows.append(row)

    enrollment_fee_amount = sum(enrollment.total_course_fee for enrollment in fee_enrollments)
    total_fee_amount = enrollment_fee_amount + additional_fee_amount if enrollment_fee_amount > 0 else invoiced_amount
    total_paid_amount = min(raw_paid_amount, total_fee_amount)
    overpaid_amount = raw_paid_amount - total_fee_amount
    if overpaid_amount < 0:
        overpaid_amount = Decimal("0.00")
    total_due_amount = total_fee_amount - total_paid_amount
    if total_due_amount < 0:
        total_due_amount = Decimal("0.00")

    other_session_fee_sections = []
    other_sessions = (
        StudentAcademicSession.objects.filter(
            student=student,
            institute=student_session.institute,
        )
        .exclude(pk=student_session.pk)
        .select_related("academic_year")
        .order_by("-academic_year__start_date", "-pk")
    )
    for other_session in other_sessions:
        other_summary = build_student_dashboard_fee_rows(student, other_session)
        pending_rows = [row for row in other_summary["invoice_rows"] if row["due_amount"] > 0]
        if pending_rows:
            other_session_fee_sections.append(
                {
                    "session": other_session,
                    "rows": pending_rows,
                    "total_fee_amount": other_summary["total_fee_amount"],
                    "total_paid_amount": other_summary["total_paid_amount"],
                    "total_due_amount": sum((row["due_amount"] for row in pending_rows), Decimal("0.00")),
                }
            )

    attendance_queryset = Attendance.objects.filter(student=student, academic_session=student_session)
    att_stats = attendance_queryset.aggregate(
        attendance_total=Count("pk"),
        present_count=Count("pk", filter=Q(status=Attendance.Status.PRESENT)),
        absent_count=Count("pk", filter=Q(status=Attendance.Status.ABSENT)),
        late_count=Count("pk", filter=Q(status=Attendance.Status.LATE)),
    )
    attendance_total = att_stats["attendance_total"] or 0
    present_count = att_stats["present_count"] or 0
    absent_count = att_stats["absent_count"] or 0
    late_count = att_stats["late_count"] or 0
    attendance_percentage = round((present_count / attendance_total) * 100, 2) if attendance_total else 0
    payments_list = list(payments)
    guardians_list = list(student.guardians.all())
    primary_guardian = next((g for g in guardians_list if g.is_primary), None) or (guardians_list[0] if guardians_list else None)
    active_payment_count = sum(1 for p in payments_list if p.status == Payment.Status.ACTIVE)
    all_payment_count = len(payments_list)
    documents = list(student.documents.all())
    document_rows = build_student_document_rows(documents)
    can_view_health = user_has_features(
        request.user, ("students.health_view", "students.health_create", "students.health_edit", "students.health_update", "students.health_delete", "students.health_export", "students.health_manage")
    )
    if can_view_health:
        from student_parent.health_service import (
            build_student_health_summary,
            get_student_health_history,
        )
        health_summary = build_student_health_summary(student_session)
        health_history = get_student_health_history(student, exclude_session_id=student_session.pk)
    else:
        health_summary = None
        health_history = []

    is_student_effectively_active, _student_status_label, student_status_reason = get_student_session_status_meta(
        student_session
    )
    context = {
        "student": student,
        "student_full_name": get_student_full_name(student) or student.user.username,
        "student_session": student_session,
        "is_student_effectively_active": is_student_effectively_active,
        "student_status_reason": student_status_reason,
        "can_view_health": can_view_health,
        "health_summary": health_summary,
        "health_history": health_history,
        "is_school_institute": institute.institute_type == Institute.InstituteType.SCHOOL,
        "primary_guardian": primary_guardian,
        "enrollments": enrollments,
        "invoice_rows": invoice_rows,
        "other_session_fee_sections": other_session_fee_sections,
        "payments": payments_list,
        "transfer_certificates": transfer_certificates,
        "bonafide_certificates": bonafide_certificates,
        "active_payment_count": active_payment_count,
        "all_payment_count": all_payment_count,
        "payment_activities": payment_activities,
        "documents": documents,
        "document_rows": document_rows,
        "attendance_records": attendance_records,
        "attendance_status_choices": Attendance.Status.choices,
        "attendance_batch_options": attendance_batch_options,
        "attendance_filter_active": attendance_filter_active,
        "attendance_filtered_count": len(attendance_records) if attendance_filter_active else attendance_total,
        "attendance_date_from": attendance_date_from,
        "attendance_date_to": attendance_date_to,
        "attendance_status_filter": attendance_status_filter,
        "attendance_batch_filter": attendance_batch_filter,
        "total_fee_amount": total_fee_amount,
        "total_paid_amount": total_paid_amount,
        "raw_paid_amount": raw_paid_amount,
        "overpaid_amount": overpaid_amount,
        "total_due_amount": total_due_amount,
        "invoiced_amount": invoiced_amount,
        "enrollment_fee_amount": enrollment_fee_amount,
        "additional_fee_amount": additional_fee_amount,
        "attendance_total": attendance_total,
        "present_count": present_count,
        "absent_count": absent_count,
        "late_count": late_count,
        "attendance_percentage": attendance_percentage,
    }
    return render(request, "institute_admin/student_dashboard.html", context)


def build_student_dashboard_fee_rows(student, student_session):
    enrollments = student_session.enrollments.select_related("batch").prefetch_related("courses", "batch__courses").order_by("-enrolled_on", "-pk")
    fee_enrollments = enrollments.exclude(status=StudentEnrollment.Status.CANCELLED)
    invoices = (
        FeeInvoice.objects.filter(student=student, academic_session=student_session)
        .select_related("category", "batch", "course", "enrollment", "enrollment__batch")
        .prefetch_related("payments", "batch__courses", "enrollment__courses", "enrollment__batch__courses")
        .order_by("-created_at", "-pk")
    )
    invoice_rows = []
    invoiced_amount = Decimal("0.00")
    additional_fee_amount = Decimal("0.00")
    raw_paid_amount = Decimal("0.00")
    service_rows = []
    excess_credit = Decimal("0.00")
    additional_groups = {}

    active_payments_by_enrollment = {
        row["invoice__enrollment_id"]: row["total"] or Decimal("0.00")
        for row in (
            Payment.objects.filter(
                invoice__student=student,
                invoice__academic_session=student_session,
                invoice__enrollment_id__in=fee_enrollments.values("pk"),
                status=Payment.Status.ACTIVE,
            )
            .values("invoice__enrollment_id")
            .annotate(total=Sum("amount"))
        )
    }

    for invoice in invoices:
        paid_amount = sum(
            payment.amount
            for payment in invoice.payments.all()
            if payment.status == Payment.Status.ACTIVE
        )
        if invoice.status != FeeInvoice.Status.CANCELLED:
            invoiced_amount += invoice.amount
            if not invoice.enrollment_id:
                additional_fee_amount += invoice.amount
            raw_paid_amount += paid_amount
            if not invoice.enrollment_id:
                group_key = f"category-{invoice.category_id}" if invoice.category_id else f"invoice-{invoice.pk}"
                if group_key not in additional_groups:
                    additional_groups[group_key] = {
                        "title": invoice.category.name if invoice.category_id else format_invoice_title_with_class(invoice),
                        "category": invoice.category.name if invoice.category_id else "General",
                        "amount": Decimal("0.00"),
                        "actual_paid": Decimal("0.00"),
                        "due_date": invoice.due_date,
                        "adjusted_credit": Decimal("0.00"),
                    }
                additional_groups[group_key]["amount"] += invoice.amount
                additional_groups[group_key]["actual_paid"] += paid_amount
                if invoice.due_date and invoice.due_date > additional_groups[group_key]["due_date"]:
                    additional_groups[group_key]["due_date"] = invoice.due_date

    for enrollment in fee_enrollments:
        enrollment_paid = active_payments_by_enrollment.get(enrollment.pk, Decimal("0.00"))
        display_paid = min(enrollment_paid, enrollment.total_course_fee)
        if enrollment_paid > enrollment.total_course_fee:
            excess_credit += enrollment_paid - enrollment.total_course_fee
        service_rows.append(
            {
                "title": format_enrollment_fee_title(enrollment),
                "category": "Enrollment",
                "amount": enrollment.total_course_fee,
                "paid_amount": display_paid,
                "actual_paid": enrollment_paid,
                "due_amount": enrollment.total_course_fee - display_paid,
                "due_date": enrollment.enrolled_on,
                "status": "PAID" if display_paid >= enrollment.total_course_fee else "PARTIAL" if display_paid > 0 else "UNPAID",
                "adjusted_credit": Decimal("0.00"),
            }
        )

    for group in additional_groups.values():
        display_paid = min(group["actual_paid"], group["amount"])
        if group["actual_paid"] > group["amount"]:
            excess_credit += group["actual_paid"] - group["amount"]
        service_rows.append(
            {
                "title": group["title"],
                "category": group["category"],
                "amount": group["amount"],
                "paid_amount": display_paid,
                "actual_paid": group["actual_paid"],
                "due_amount": group["amount"] - display_paid,
                "due_date": group["due_date"],
                "status": "PAID" if display_paid >= group["amount"] else "PARTIAL" if display_paid > 0 else "UNPAID",
                "adjusted_credit": Decimal("0.00"),
            }
        )

    for row in service_rows:
        if excess_credit <= 0:
            break
        if row["due_amount"] <= 0:
            continue
        credit = min(row["due_amount"], excess_credit)
        row["paid_amount"] += credit
        row["due_amount"] -= credit
        row["adjusted_credit"] += credit
        excess_credit -= credit

    for row in service_rows:
        if row["due_amount"] <= 0:
            row["due_amount"] = Decimal("0.00")
            row["status"] = "PAID"
        elif row["paid_amount"] > 0:
            row["status"] = "PARTIAL"
        else:
            row["status"] = "UNPAID"
        invoice_rows.append(row)

    enrollment_fee_amount = sum(enrollment.total_course_fee for enrollment in fee_enrollments)
    total_fee_amount = enrollment_fee_amount + additional_fee_amount if enrollment_fee_amount > 0 else invoiced_amount
    total_paid_amount = min(raw_paid_amount, total_fee_amount)
    total_due_amount = total_fee_amount - total_paid_amount
    if total_due_amount < 0:
        total_due_amount = Decimal("0.00")

    return {
        "invoice_rows": invoice_rows,
        "total_fee_amount": total_fee_amount,
        "total_paid_amount": total_paid_amount,
        "total_due_amount": total_due_amount,
    }


def build_student_document_rows(documents):
    covered_document_ids = set()
    document_rows = []
    type_labels = dict(StudentDocument.DocumentType.choices)
    for field_name, (document_type, document_label) in StudentForm.DOCUMENT_UPLOAD_FIELDS.items():
        matched_document = next(
            (
                document
                for document in documents
                if document.pk not in covered_document_ids and document.document_type == document_type
            ),
            None,
        )
        if matched_document:
            covered_document_ids.add(matched_document.pk)
        document_rows.append(
            {
                "field_name": field_name,
                "label": document_label,
                "document_type": document_type,
                "document": matched_document,
                "type_display": (
                    matched_document.get_document_type_display()
                    if matched_document
                    else type_labels.get(document_type, document_label)
                ),
                "status": "Uploaded" if matched_document else "Pending",
            }
        )
    for document in documents:
        if document.pk in covered_document_ids:
            continue
        document_rows.append(
            {
                "field_name": "additional_document",
                "label": document.title or document.get_document_type_display(),
                "document_type": document.document_type,
                "document": document,
                "type_display": document.get_document_type_display(),
                "status": "Uploaded",
            }
        )
    return document_rows


@feature_required("students.view", "students.documents_view", "students.documents", "students.manage")
def student_admission_form(request, pk):
    student_session = get_current_session_or_404(request, pk, prefetch_documents=True)
    student = student_session.student
    enrollments = (
        student_session.enrollments.select_related("batch")
        .prefetch_related("courses")
        .order_by("-enrolled_on", "-pk")
    )
    documents = list(student.documents.all())

    context = {
        "student": student,
        "student_session": student_session,
        "primary_guardian": student.guardians.filter(is_primary=True).first()
        or student.guardians.first(),
        "enrollments": enrollments,
        "document_rows": build_student_document_rows(documents),
        "generated_at": timezone.localtime(),
    }
    return render_print_document(
        request,
        PrintDocumentType.ADMISSION_FORM,
        "institute_admin/student_admission_form.html",
        context,
    )


@feature_required("students.documents_create", "students.documents")
def student_tc_generate(request, pk):
    student_session = get_current_session_or_404(request, pk)
    student = student_session.student
    _require_school_institute(student.institute)

    if request.method == "POST":
        form = StudentTransferCertificateForm(
            request.POST,
            student=student,
            academic_session=student_session,
            generated_by=request.user,
        )
        if form.is_valid():
            tc_record = form.save()
            messages.success(request, "Transfer Certificate generated successfully.")
            receipt_url = reverse("institute_admin:student_tc_print", args=[tc_record.pk])
            return close_popup_response(receipt_url)
    else:
        form = StudentTransferCertificateForm(
            student=student,
            academic_session=student_session,
            generated_by=request.user,
        )

    return render(
        request,
        "institute_admin/student_section_form.html",
        {
            "form": form,
            "student": student,
            "title": "Generate Transfer Certificate",
            "subtitle": "Only TC-specific details are required; student details are pulled from the profile.",
            "button_text": "Generate TC",
            "icon": "bi-file-earmark-text",
            "status_rule_summary": [
                "Active: currently studying",
                "Inactive: temporarily not active academically",
                "Left School: left before completion",
                "Passed Out: completed school",
                "Active Login controls whether the student/parent can log in and is separate from Student Status",
            ],
        },
    )


@feature_required("students.documents_view", "students.documents")
def student_tc_print(request, pk):
    institute = get_current_institute(request)
    queryset = StudentTransferCertificate.objects.select_related(
        "student",
        "student__institute",
        "student__user",
        "academic_session",
        "academic_session__academic_year",
        "generated_by",
    )
    if institute:
        queryset = queryset.filter(institute=institute)
    tc_record = get_object_or_404(queryset, pk=pk)
    _require_school_institute(tc_record.institute)
    context = {
        "tc": tc_record,
        "student": tc_record.student,
        "student_session": tc_record.academic_session,
        "snapshot": tc_record.student_snapshot or {},
        "generated_at": timezone.localtime(),
    }
    return render_print_document(
        request,
        PrintDocumentType.TRANSFER_CERTIFICATE,
        "institute_admin/student_transfer_certificate.html",
        context,
    )


@require_POST
@feature_required("students.documents_update", "students.documents_delete", "students.documents")
def student_tc_cancel(request, pk):
    institute = get_current_institute(request)
    queryset = StudentTransferCertificate.objects.select_related("student", "institute")
    if institute:
        queryset = queryset.filter(institute=institute)
    tc_record = get_object_or_404(queryset, pk=pk)
    _require_school_institute(tc_record.institute)
    if tc_record.status == StudentTransferCertificate.Status.CANCELLED:
        messages.info(request, "This TC record is already cancelled.")
    else:
        tc_record.status = StudentTransferCertificate.Status.CANCELLED
        tc_record.cancelled_by = request.user
        tc_record.cancelled_at = timezone.now()
        tc_record.cancel_reason = request.POST.get("cancel_reason", "").strip()
        tc_record.save(update_fields=["status", "cancelled_by", "cancelled_at", "cancel_reason", "updated_at"])
        messages.success(request, "Transfer Certificate cancelled successfully.")
    return redirect("institute_admin:student_dashboard", pk=tc_record.student_id)


@feature_required("students.documents_create", "students.documents")
def student_bonafide_update(request, pk):
    student_session = get_current_session_or_404(request, pk)
    student = student_session.student
    _require_school_institute(student.institute)
    if request.method == "POST":
        form = StudentBonafideCertificateForm(
            request.POST,
            student=student,
            academic_session=student_session,
            generated_by=request.user,
        )
        if form.is_valid():
            bonafide_record = form.save()
            messages.success(request, "Bonafide Certificate generated successfully.")
            receipt_url = reverse("institute_admin:student_bonafide_print", args=[bonafide_record.pk])
            return close_popup_response(receipt_url)
    else:
        form = StudentBonafideCertificateForm(
            student=student,
            academic_session=student_session,
            generated_by=request.user,
        )

    return render(
        request,
        "institute_admin/student_section_form.html",
        {
            "form": form,
            "student": student,
            "title": "Generate Bonafide Certificate",
            "subtitle": "Only Bonafide-specific values are required; student details are pulled from the profile.",
            "button_text": "Generate Bonafide",
            "icon": "bi-file-earmark-person",
        },
    )


@feature_required("students.documents_view", "students.documents")
def student_bonafide_print(request, pk):
    institute = get_current_institute(request)
    queryset = StudentBonafideCertificate.objects.select_related(
        "student",
        "student__institute",
        "student__user",
        "academic_session",
        "academic_session__academic_year",
        "generated_by",
    )
    if institute:
        queryset = queryset.filter(institute=institute)
    bonafide_record = get_object_or_404(queryset, pk=pk)
    _require_school_institute(bonafide_record.institute)
    snapshot = dict(bonafide_record.student_snapshot or {})
    batch_name = snapshot.get("batch_name") or snapshot.get("batches") or ""
    if not batch_name:
        enrollment = (
            bonafide_record.academic_session.enrollments.exclude(status=StudentEnrollment.Status.CANCELLED)
            .select_related("batch")
            .order_by("pk")
            .first()
        )
        batch_name = enrollment.batch.name if enrollment and enrollment.batch else ""
    snapshot.setdefault("batch_name", batch_name)
    snapshot.setdefault("batches", batch_name)
    snapshot.setdefault("division", bonafide_record.student.division or "")
    snapshot.setdefault("current_class", bonafide_record.student.current_class or batch_name)
    context = {
        "bonafide": bonafide_record,
        "student": bonafide_record.student,
        "student_session": bonafide_record.academic_session,
        "snapshot": snapshot,
        "generated_at": timezone.localtime(),
    }
    return render_print_document(
        request,
        PrintDocumentType.BONAFIDE_CERTIFICATE,
        "institute_admin/student_bonafide_certificate.html",
        context,
    )


@require_POST
@feature_required("students.documents_update", "students.documents_delete", "students.documents")
def student_bonafide_cancel(request, pk):
    institute = get_current_institute(request)
    queryset = StudentBonafideCertificate.objects.select_related("student", "institute")
    if institute:
        queryset = queryset.filter(institute=institute)
    bonafide_record = get_object_or_404(queryset, pk=pk)
    _require_school_institute(bonafide_record.institute)
    if bonafide_record.status == StudentBonafideCertificate.Status.CANCELLED:
        messages.info(request, "This Bonafide Certificate record is already cancelled.")
    else:
        bonafide_record.status = StudentBonafideCertificate.Status.CANCELLED
        bonafide_record.cancelled_by = request.user
        bonafide_record.cancelled_at = timezone.now()
        bonafide_record.cancel_reason = request.POST.get("cancel_reason", "").strip()
        bonafide_record.save(update_fields=["status", "cancelled_by", "cancelled_at", "cancel_reason", "updated_at"])
        messages.success(request, "Bonafide Certificate cancelled successfully.")
    return redirect("institute_admin:student_dashboard", pk=bonafide_record.student_id)


@feature_required("students.documents_update", "students.documents")
def student_id_card_update(request, pk):
    student = get_current_session_student_or_404(request, pk)
    _require_school_institute(student.institute)
    if request.method == "POST":
        form = StudentIdCardForm(request.POST, instance=student)
        if form.is_valid():
            form.save()
            messages.success(request, "ID card details updated successfully.")
            return close_popup_response()
    else:
        form = StudentIdCardForm(instance=student)

    return render(
        request,
        "institute_admin/student_section_form.html",
        {
            "form": form,
            "student": student,
            "title": "Update ID Card Details",
            "subtitle": "Manage only ID card and emergency contact values for this student.",
            "button_text": "Update ID Card",
            "icon": "bi-person-badge",
        },
    )


def get_current_session_student_or_404(request, pk, *, prefetch_documents=False):
    return get_current_session_or_404(request, pk, prefetch_documents=prefetch_documents).student


def _require_school_institute(institute):
    if institute.institute_type != Institute.InstituteType.SCHOOL:
        raise PermissionDenied("This feature is available only for school institutes.")


def get_current_session_or_404(request, pk, *, prefetch_documents=False):
    institute = get_current_institute(request)
    academic_year = get_current_academic_year(request, institute)
    queryset = StudentAcademicSession.objects.select_related(
        "student",
        "student__institute",
        "student__user",
        "student__user__profile",
    )
    if prefetch_documents:
        queryset = queryset.prefetch_related("student__documents")
    if institute:
        queryset = queryset.filter(institute=institute)
    if academic_year:
        queryset = queryset.filter(academic_year=academic_year)
    return get_object_or_404(queryset, student_id=pk)


@feature_required("fees.collect")
def student_add_fee(request, pk):
    student_session = get_current_session_or_404(request, pk)
    student = student_session.student

    category_data = {
        str(category.pk): {
            "name": category.name,
            "default_amount": str(category.default_amount),
        }
        for category in FeeCategory.objects.filter(
            institute=student.institute,
            academic_year=student_session.academic_year,
            is_active=True,
        )
    }

    if request.method == "POST":
        form = AddStudentFeeForm(request.POST, institute=student.institute, academic_session=student_session)
        if form.is_valid():
            category = form.cleaned_data["category"]
            pending_invoice = (
                FeeInvoice.objects.filter(
                    student=student,
                    academic_session=student_session,
                    category=category,
                    enrollment__isnull=True,
                    status__in=[FeeInvoice.Status.UNPAID, FeeInvoice.Status.PARTIAL],
                )
                .order_by("-created_at", "-pk")
                .first()
            )
            if pending_invoice:
                pending_invoice.amount += form.cleaned_data["amount"]
                pending_invoice.title = form.cleaned_data["title"]
                pending_invoice.due_date = form.cleaned_data["due_date"]
                pending_invoice.save(update_fields=["amount", "title", "due_date"])
                refresh_invoice_status(pending_invoice)
            else:
                FeeInvoice.objects.create(
                    institute=student.institute,
                    student=student,
                    academic_session=student_session,
                    category=category,
                    title=form.cleaned_data["title"],
                    amount=form.cleaned_data["amount"],
                    due_date=form.cleaned_data["due_date"],
                    status=FeeInvoice.Status.UNPAID,
                )
            messages.success(request, "Fee added successfully.")
            return close_popup_response()
    else:
        form = AddStudentFeeForm(
            institute=student.institute,
            academic_session=student_session,
            initial={
                "due_date": date.today(),
            },
        )

    return render(
        request,
        "institute_admin/add_student_fee_form.html",
        {
            "form": form,
            "student": student,
            "title": "Add Fee",
            "subtitle": "Add an extra charge to this student's total fees.",
            "button_text": "Add Fee",
            "category_data": category_data,
        },
    )


@feature_required("fees.collect")
def student_receive_fee(request, pk):
    student_session = get_current_session_or_404(request, pk)
    student = student_session.student

    if request.method == "POST":
        form = ReceiveFeeForm(request.POST, institute=student.institute, student=student, academic_session=student_session)
        if form.is_valid():
            with transaction.atomic():
                invoice = form.cleaned_data["existing_invoice"]
                enrollment = form.cleaned_data["enrollment"]

                if not invoice:
                    invoice = FeeInvoice.objects.create(
                        institute=student.institute,
                        student=student,
                        academic_session=student_session,
                        enrollment=enrollment,
                        batch=enrollment.batch if enrollment else None,
                        category=form.cleaned_data["category"],
                        title=form.cleaned_data["title"],
                        amount=form.cleaned_data["invoice_amount"],
                        due_date=form.cleaned_data["paid_on"],
                        status=FeeInvoice.Status.UNPAID,
                    )

                invoice_due_amount = form.get_invoice_due_amount(invoice)
                collectable_amount = invoice_due_amount
                if invoice.enrollment_id:
                    enrollment_due_amount = form.get_enrollment_due_amount(invoice.enrollment)
                    collectable_amount = min(invoice_due_amount, enrollment_due_amount)
                if form.cleaned_data["payment_amount"] > collectable_amount:
                    form.add_error("payment_amount", "Payment amount cannot be greater than remaining due amount.")
                else:
                    payment = Payment.objects.create(
                        invoice=invoice,
                        amount=form.cleaned_data["payment_amount"],
                        paid_on=form.cleaned_data["paid_on"],
                        method=form.cleaned_data["method"],
                        received_by=request.user,
                        receipt_number=form.cleaned_data["receipt_number"],
                        note=form.cleaned_data["note"],
                    )
                    if not payment.receipt_number:
                        payment.receipt_number = build_payment_receipt_number(payment)
                        payment.save(update_fields=["receipt_number"])
                    PaymentActivity.objects.create(
                        payment=payment,
                        action=PaymentActivity.Action.CREATED,
                        performed_by=request.user,
                        new_amount=payment.amount,
                        new_method=payment.method,
                        new_receipt_number=payment.receipt_number,
                        note="Payment received.",
                    )
                    refresh_invoice_status(invoice)
                    transaction.on_commit(lambda payment_id=payment.pk: enqueue_fee_paid_notification(payment_id))
                    transaction.on_commit(
                        lambda payment_id=payment.pk: __import__(
                            "whatsapp_bridge.services", fromlist=["handle_payment_received_whatsapp"]
                        ).handle_payment_received_whatsapp(payment_id)
                    )
                    on_commit_email(send_payment_confirmation, payment.pk)
                    messages.success(request, "Fee payment received successfully.")
                    receipt_url = reverse("institute_admin:payment_receipt", args=[payment.pk])
                    return close_popup_response(receipt_url)
    else:
        initial = {}
        first_enrollment = (
            student_session.enrollments.exclude(status=StudentEnrollment.Status.CANCELLED)
            .select_related("batch")
            .prefetch_related("courses", "batch__courses")
            .first()
        )
        initial["paid_on"] = date.today()
        if first_enrollment:
            paid_amount = Payment.objects.filter(
                invoice__student=student,
                invoice__academic_session=student_session,
                invoice__enrollment=first_enrollment,
                status=Payment.Status.ACTIVE,
            ).aggregate(total=Sum("amount"))["total"] or Decimal("0.00")
            remaining_amount = first_enrollment.total_course_fee - paid_amount
            if remaining_amount < 0:
                remaining_amount = Decimal("0.00")
            initial.update(
                {
                    "enrollment": first_enrollment,
                    "title": format_enrollment_fee_title(first_enrollment),
                    "invoice_amount": remaining_amount,
                    "payment_amount": remaining_amount,
                }
            )
        form = ReceiveFeeForm(institute=student.institute, student=student, academic_session=student_session, initial=initial)

    return render(
        request,
        "institute_admin/receive_fee_form.html",
        {
            "form": form,
            "student": student,
            "title": "Receive Fee",
            "subtitle": "Create or collect fee payment for this student.",
            "button_text": "Receive Payment",
            "enrollment_due_data": get_student_enrollment_due_data(student_session),
            "category_due_data": get_student_category_due_data(student_session),
        },
    )


@feature_required("fees.cancel_refund")
def payment_update(request, pk):
    institute = get_current_institute(request)
    academic_year = get_current_academic_year(request, institute)
    queryset = Payment.objects.select_related(
        "invoice",
        "invoice__course",
        "invoice__batch",
        "invoice__enrollment",
        "invoice__enrollment__batch",
        "invoice__student",
        "invoice__student__institute",
    ).prefetch_related(
        "invoice__batch__courses",
        "invoice__enrollment__courses",
        "invoice__enrollment__batch__courses",
    )
    if institute:
        queryset = queryset.filter(invoice__student__institute=institute)
    if academic_year:
        queryset = queryset.filter(invoice__academic_session__academic_year=academic_year)
    payment = get_object_or_404(queryset, pk=pk)

    if request.method == "POST":
        form = PaymentUpdateForm(request.POST, payment=payment)
        if form.is_valid():
            old_amount = payment.amount
            old_method = payment.method
            old_receipt_number = payment.receipt_number

            payment.amount = form.cleaned_data["amount"]
            payment.paid_on = form.cleaned_data["paid_on"]
            payment.method = form.cleaned_data["method"]
            payment.receipt_number = form.cleaned_data["receipt_number"]
            payment.note = form.cleaned_data["note"]
            payment.save()

            PaymentActivity.objects.create(
                payment=payment,
                action=PaymentActivity.Action.UPDATED,
                performed_by=request.user,
                old_amount=old_amount,
                new_amount=payment.amount,
                old_method=old_method,
                new_method=payment.method,
                old_receipt_number=old_receipt_number,
                new_receipt_number=payment.receipt_number,
                note=form.cleaned_data["correction_reason"],
            )
            refresh_invoice_status(payment.invoice)
            on_commit_email(send_payment_update, payment.pk)
            messages.success(request, "Payment corrected successfully.")
            return close_popup_response()
    else:
        form = PaymentUpdateForm(payment=payment)

    return render(
        request,
        "institute_admin/payment_update_form.html",
        {
            "form": form,
            "payment": payment,
            "title": "Correct Payment",
            "subtitle": "Update payment details with a required audit reason.",
            "button_text": "Save Correction",
        },
    )


@feature_required("fees.view", "fees.collect")
def payment_receipt(request, pk):
    institute = get_current_institute(request)
    academic_year = get_current_academic_year(request, institute)
    queryset = Payment.objects.select_related(
        "invoice",
        "invoice__academic_session",
        "invoice__student",
        "invoice__student__user",
        "invoice__student__institute",
        "invoice__category",
        "invoice__course",
        "invoice__enrollment",
        "invoice__enrollment__batch",
        "invoice__batch",
        "received_by",
    ).prefetch_related(
        "invoice__batch__courses",
        "invoice__enrollment__courses",
        "invoice__enrollment__batch__courses",
    )
    if institute:
        queryset = queryset.filter(invoice__student__institute=institute)
    if academic_year:
        queryset = queryset.filter(invoice__academic_session__academic_year=academic_year)
    payment = get_object_or_404(queryset, pk=pk)
    return HttpResponse(render_payment_receipt_html(payment, request=request))


@feature_required("fees.cancel_refund")
def payment_void(request, pk):
    institute = get_current_institute(request)
    academic_year = get_current_academic_year(request, institute)
    queryset = Payment.objects.select_related(
        "invoice",
        "invoice__course",
        "invoice__batch",
        "invoice__enrollment",
        "invoice__enrollment__batch",
        "invoice__student",
        "invoice__student__institute",
    ).prefetch_related(
        "invoice__batch__courses",
        "invoice__enrollment__courses",
        "invoice__enrollment__batch__courses",
    )
    if institute:
        queryset = queryset.filter(invoice__student__institute=institute)
    if academic_year:
        queryset = queryset.filter(invoice__academic_session__academic_year=academic_year)
    payment = get_object_or_404(queryset, pk=pk)

    if request.method == "POST":
        form = PaymentVoidForm(request.POST, payment=payment)
        if form.is_valid():
            old_amount = payment.amount
            payment.void(request.user, form.cleaned_data["void_reason"])
            PaymentActivity.objects.create(
                payment=payment,
                action=PaymentActivity.Action.VOIDED,
                performed_by=request.user,
                old_amount=old_amount,
                new_amount=Decimal("0.00"),
                old_method=payment.method,
                old_receipt_number=payment.receipt_number,
                note=form.cleaned_data["void_reason"],
            )
            refresh_invoice_status(payment.invoice)
            messages.success(request, "Payment voided successfully.")
            return close_popup_response()
    else:
        form = PaymentVoidForm(payment=payment)

    return render(
        request,
        "institute_admin/payment_void_form.html",
        {
            "form": form,
            "payment": payment,
            "title": "Void Payment",
            "subtitle": "Void this payment with a required reason.",
            "button_text": "Void Payment",
        },
    )


@feature_required("students.create", "students.manage")
def student_create(request):
    institute = get_current_institute(request)
    academic_year = get_current_academic_year(request, institute)
    active_section = "basic"
    if not institute:
        messages.error(request, "Select an institute before creating a student.")
        return redirect("institute_admin:student_list")

    if request.method == "POST":
        form = StudentForm(request.POST, request.FILES, institute=institute, academic_year=academic_year)
        if form.is_valid():
            student = form.save()
            temporary_password = form.cleaned_data.get("password") or "Student@123"
            on_commit_email(send_student_welcome, student.pk, temporary_password)
            transaction.on_commit(
                lambda student_id=student.pk: __import__(
                    "whatsapp_bridge.services", fromlist=["handle_student_admission_whatsapp"]
                ).handle_student_admission_whatsapp(student_id)
            )
            messages.success(request, "Student created successfully.")
            return close_popup_response()
    else:
        form = StudentForm(institute=institute, academic_year=academic_year)

    return render(
        request,
        "institute_admin/student_form.html",
        {
            "form": form,
            "title": "Create Student",
            "subtitle": "Add student login, admission and parent details.",
            "button_text": "Save Student",
            "course_batch_data": get_course_batch_data(institute, academic_year),
            "active_section": active_section,
            "is_school_institute": institute.institute_type == Institute.InstituteType.SCHOOL,
        },
    )


@require_POST
@feature_required("students.create", "students.manage")
def student_dummy_create(request):
    institute = get_current_institute(request)
    academic_year = get_current_academic_year(request, institute)
    if not institute or not academic_year:
        messages.error(request, "Select an institute and academic year before creating dummy students.")
        return redirect("institute_admin:student_list")

    form = DummyStudentCreateForm(request.POST)
    if not form.is_valid():
        error = form.errors.get("count", ["Enter a valid record count from 1 to 5000."])[0]
        messages.error(request, str(error))
        return redirect("institute_admin:student_list")

    batches = list(
        Batch.objects.filter(
            institute=institute,
            academic_year=academic_year,
            is_active=True,
        ).prefetch_related("courses")
    )
    if not batches:
        messages.error(
            request,
            "Create at least one active division in the selected academic year before generating dummy students.",
        )
        return redirect("institute_admin:student_list")

    count = form.cleaned_data["count"]
    rng = random.SystemRandom()
    first_names = [
        "Aarav", "Aditi", "Advait", "Ananya", "Arjun", "Avni", "Diya", "Ishaan",
        "Kabir", "Kavya", "Krisha", "Meera", "Neel", "Nisha", "Pranav", "Riya",
        "Rohan", "Saanvi", "Sara", "Vihaan",
    ]
    last_names = [
        "Bhosale", "Chavan", "Deshmukh", "Gupta", "Iyer", "Jadhav", "Joshi",
        "Kapoor", "Kulkarni", "Mehta", "Mishra", "Nair", "Patel", "Rao",
        "Shah", "Sharma", "Singh", "Verma",
    ]
    relations = ["Father", "Mother", "Guardian"]
    previous_classes = ["5th", "6th", "7th", "8th", "9th", "10th", "11th", "12th"]
    localities = [
        "Aundh", "Baner", "Hadapsar", "Hinjewadi", "Kharadi", "Kothrud",
        "Pimpri", "Shivajinagar", "Viman Nagar", "Wakad",
    ]
    schools = [
        "Bright Future School", "City International School", "Green Valley Academy",
        "New Horizon School", "Scholars Public School", "Sunrise English School",
    ]
    batch_courses = {
        batch.pk: list(batch.courses.all())
        for batch in batches
    }
    existing_phones = set(
        UserProfile.objects.exclude(phone="").values_list("phone", flat=True)
    )
    existing_phones.update(
        GuardianProfile.objects.exclude(phone="").values_list("phone", flat=True)
    )

    def reserve_phone():
        while True:
            phone = f"{rng.choice('6789')}{rng.randrange(10**9):09d}"
            if phone not in existing_phones:
                existing_phones.add(phone)
                return phone

    try:
        with transaction.atomic():
            academic_year = AcademicYear.objects.select_for_update().get(
                pk=academic_year.pk,
                institute=institute,
            )
            prefix = get_student_admission_prefix(institute, academic_year)
            sequence = get_last_student_admission_sequence(institute, academic_year) + 1
            username_prefix = build_student_username(institute, prefix)
            reserved_usernames = set(
                User.objects.filter(username__startswith=username_prefix).values_list("username", flat=True)
            )
            default_password = make_password("Student@123")
            rows = []
            users = []
            for index in range(count):
                while True:
                    admission_number = f"{prefix}{sequence:04d}"
                    username = build_student_username(institute, admission_number)
                    sequence += 1
                    if username not in reserved_usernames:
                        reserved_usernames.add(username)
                        break

                first_name = rng.choice(first_names)
                last_name = rng.choice(last_names)
                locality = rng.choice(localities)
                school = rng.choice(schools)
                joined_span = max((academic_year.end_date - academic_year.start_date).days, 0)
                joined_on = academic_year.start_date + timedelta(days=rng.randint(0, joined_span))
                age = rng.randint(6, 18)
                date_of_birth = joined_on - timedelta(days=(age * 365) + rng.randint(0, 364))
                phone = reserve_phone()
                guardian_phone = reserve_phone()
                batch = rng.choice(batches)
                row = {
                    "admission_number": admission_number,
                    "username": username,
                    "first_name": first_name,
                    "last_name": last_name,
                    "email": f"{username.lower()}@dummy.ultracoachmatrix.test",
                    "phone": phone,
                    "date_of_birth": date_of_birth,
                    "joined_on": joined_on,
                    "address": f"House {rng.randint(1, 999)}, {locality}, Pune, Maharashtra",
                    "current_school_name": institute.name,
                    "current_school_address": institute.address or f"Main Road, {locality}, Pune, Maharashtra",
                    "previous_school_name": school,
                    "previous_class": rng.choice(previous_classes),
                    "guardian_name": f"{rng.choice(first_names)} {last_name}",
                    "guardian_relation": rng.choice(relations),
                    "guardian_phone": guardian_phone,
                    "guardian_email": f"guardian.{username.lower()}@dummy.ultracoachmatrix.test",
                    "batch": batch,
                    "courses": batch_courses[batch.pk],
                }
                rows.append(row)
                users.append(
                    User(
                        username=username,
                        first_name=first_name,
                        last_name=last_name,
                        email=row["email"],
                        password=default_password,
                        is_active=True,
                    )
                )

            User.objects.bulk_create(users, batch_size=500)
            users_by_username = User.objects.in_bulk(
                [row["username"] for row in rows],
                field_name="username",
            )
            UserProfile.objects.bulk_create(
                [
                    UserProfile(
                        user=users_by_username[row["username"]],
                        institute=institute,
                        role=UserProfile.Role.STUDENT_PARENT,
                        phone=row["phone"],
                    )
                    for row in rows
                ],
                batch_size=500,
            )
            StudentProfile.objects.bulk_create(
                [
                    StudentProfile(
                        institute=institute,
                        academic_year=academic_year,
                        user=users_by_username[row["username"]],
                        admission_number=row["admission_number"],
                        date_of_birth=row["date_of_birth"],
                        joined_on=row["joined_on"],
                        address=row["address"],
                        current_school_name=row["current_school_name"],
                        current_school_address=row["current_school_address"],
                        previous_school_name=row["previous_school_name"],
                        previous_class=row["previous_class"],
                        is_active=True,
                    )
                    for row in rows
                ],
                batch_size=500,
            )
            students_by_user_id = StudentProfile.objects.in_bulk(
                [user.pk for user in users_by_username.values()],
                field_name="user_id",
            )
            sessions = [
                StudentAcademicSession(
                    institute=institute,
                    student=students_by_user_id[users_by_username[row["username"]].pk],
                    academic_year=academic_year,
                    admission_number=row["admission_number"],
                    joined_on=row["joined_on"],
                    status=StudentAcademicSession.Status.ACTIVE,
                    current_school_name=row["current_school_name"],
                    current_school_address=row["current_school_address"],
                    previous_school_name=row["previous_school_name"],
                    previous_class=row["previous_class"],
                )
                for row in rows
            ]
            StudentAcademicSession.objects.bulk_create(sessions, batch_size=500)
            sessions_by_student_id = {
                session.student_id: session
                for session in StudentAcademicSession.objects.filter(
                    student_id__in=[student.pk for student in students_by_user_id.values()],
                    academic_year=academic_year,
                )
            }
            GuardianProfile.objects.bulk_create(
                [
                    GuardianProfile(
                        student=students_by_user_id[users_by_username[row["username"]].pk],
                        name=row["guardian_name"],
                        relation=row["guardian_relation"],
                        phone=row["guardian_phone"],
                        email=row["guardian_email"],
                        is_primary=True,
                    )
                    for row in rows
                ],
                batch_size=500,
            )
            enrollments = []
            for row in rows:
                student = students_by_user_id[users_by_username[row["username"]].pk]
                courses = row["courses"]
                enrollments.append(
                    StudentEnrollment(
                        student=student,
                        academic_session=sessions_by_student_id[student.pk],
                        batch=row["batch"],
                        enrolled_on=row["joined_on"],
                        status=StudentEnrollment.Status.ACTIVE,
                        custom_fee_amount=sum(
                            (course.fee_amount for course in courses),
                            Decimal("0.00"),
                        ),
                    )
                )
            StudentEnrollment.objects.bulk_create(enrollments, batch_size=500)
            enrollment_courses = []
            for enrollment, row in zip(enrollments, rows):
                enrollment_courses.extend(
                    StudentEnrollment.courses.through(
                        studentenrollment_id=enrollment.pk,
                        course_id=course.pk,
                    )
                    for course in row["courses"]
                )
            if enrollment_courses:
                StudentEnrollment.courses.through.objects.bulk_create(
                    enrollment_courses,
                    batch_size=1000,
                )
    except Exception as exc:
        messages.error(request, f"Dummy student creation failed. No records were created: {exc}")
        return redirect("institute_admin:student_list")

    invalidate_dashboard_summary(institute.pk, academic_year.pk)
    messages.success(
        request,
        f"{count} complete dummy student record(s) created for {academic_year.name}. "
        "Default password: Student@123",
    )
    return redirect("institute_admin:student_list")


@feature_required("students.edit", "students.update", "students.manage")
def student_update(request, pk):
    institute = get_current_institute(request)
    academic_year = get_current_academic_year(request, institute)
    student = get_current_session_student_or_404(request, pk)
    valid_sections = {"basic", "login", "parent", "address", "academic", "documents"}
    active_section = request.GET.get("section", "basic")
    if active_section not in valid_sections:
        active_section = "basic"

    if request.method == "POST":
        form = StudentForm(request.POST, request.FILES, institute=student.institute, student=student, academic_year=academic_year)
        active_section = request.POST.get("active_section") or active_section
        if active_section not in valid_sections:
            active_section = "basic"
        if form.is_valid():
            form.save()
            messages.success(request, "Student updated successfully.")
            return close_popup_response()
    else:
        form = StudentForm(institute=student.institute, student=student, academic_year=academic_year)

    return render(
        request,
        "institute_admin/student_form.html",
        {
            "form": form,
            "title": "Edit Student",
            "subtitle": "Update login, admission and parent details.",
            "button_text": "Update Student",
            "course_batch_data": get_course_batch_data(student.institute, academic_year),
            "active_section": active_section,
            "is_school_institute": student.institute.institute_type == Institute.InstituteType.SCHOOL,
        },
    )


@feature_required("students.edit", "students.update", "students.manage")
def student_basic_update(request, pk):
    institute = get_current_institute(request)
    academic_year = get_current_academic_year(request, institute)
    student = get_current_session_student_or_404(request, pk)

    if request.method == "POST":
        form = StudentBasicForm(request.POST, request.FILES, institute=student.institute, student=student, academic_year=academic_year)
        if form.is_valid():
            form.save()
            messages.success(request, "Student basic information updated successfully.")
            return close_popup_response()
    else:
        form = StudentBasicForm(institute=student.institute, student=student, academic_year=academic_year)

    return render(
        request,
        "institute_admin/student_section_form.html",
        {
            "form": form,
            "title": "Edit Student Basic Info",
            "subtitle": "Update login, admission, contact and profile image.",
            "button_text": "Save Basic Info",
            "icon": "bi-person-vcard",
        },
    )


@feature_required("students.edit", "students.update", "students.manage")
def student_education_update(request, pk):
    institute = get_current_institute(request)
    academic_year = get_current_academic_year(request, institute)
    session_queryset = StudentAcademicSession.objects.select_related("student", "student__institute")
    if institute:
        session_queryset = session_queryset.filter(institute=institute)
    if academic_year:
        session_queryset = session_queryset.filter(academic_year=academic_year)
    student_session = get_object_or_404(session_queryset, student_id=pk)

    if request.method == "POST":
        form = StudentEducationForm(request.POST, instance=student_session)
        if form.is_valid():
            form.save()
            messages.success(request, "Education details updated successfully.")
            return close_popup_response()
    else:
        form = StudentEducationForm(instance=student_session)

    return render(
        request,
        "institute_admin/student_section_form.html",
        {
            "form": form,
            "title": "Edit Education Details",
            "subtitle": "Update school or college information for this student.",
            "button_text": "Save Education",
            "icon": "bi-building",
        },
    )


@feature_required("students.edit", "students.update", "students.manage")
def student_guardian_update(request, pk):
    student = get_current_session_student_or_404(request, pk)

    if request.method == "POST":
        form = StudentGuardianForm(request.POST, student=student)
        if form.is_valid():
            form.save()
            messages.success(request, "Guardian details updated successfully.")
            return close_popup_response()
    else:
        form = StudentGuardianForm(student=student)

    return render(
        request,
        "institute_admin/student_section_form.html",
        {
            "form": form,
            "title": "Edit Parent / Guardian",
            "subtitle": "Update the primary guardian contact for this student.",
            "button_text": "Save Guardian",
            "icon": "bi-person-hearts",
        },
    )


@feature_required("students.documents_create", "students.documents")
def student_document_upload(request, pk):
    student = get_current_session_student_or_404(request, pk)
    initial = {}
    requested_document_type = request.GET.get("document_type", "").strip()
    if requested_document_type in StudentDocument.DocumentType.values:
        initial["document_type"] = requested_document_type
    requested_document_title = request.GET.get("document_title", "").strip()
    if requested_document_title:
        initial["document_title"] = requested_document_title

    if request.method == "POST":
        form = StudentDocumentUploadForm(request.POST, request.FILES, student=student)
        if form.is_valid():
            documents = form.save()
            messages.success(request, f"{len(documents)} document(s) uploaded successfully.")
            return close_popup_response()
    else:
        form = StudentDocumentUploadForm(student=student, initial=initial)

    return render(
        request,
        "institute_admin/student_section_form.html",
        {
            "form": form,
            "title": "Upload Student Documents",
            "subtitle": "Select one or more files to upload for this student.",
            "button_text": "Upload Documents",
            "icon": "bi-file-earmark-arrow-up",
        },
    )


@feature_required("students.documents_delete", "students.documents")
def student_document_delete(request, pk):
    institute = get_current_institute(request)
    academic_year = get_current_academic_year(request, institute)
    queryset = StudentDocument.objects.select_related("student", "student__institute")
    if institute:
        queryset = queryset.filter(student__institute=institute)
    if academic_year:
        queryset = queryset.filter(student__academic_sessions__academic_year=academic_year)
    document = get_object_or_404(queryset, pk=pk)
    student = document.student

    if request.method == "POST":
        if document.file:
            document.file.delete(save=False)
        document.delete()
        messages.success(request, "Student document deleted successfully.")

    return redirect("institute_admin:student_dashboard", pk=student.pk)


@feature_required("students.delete", "students.manage")
def student_delete(request, pk):
    institute = get_current_institute(request)
    academic_year = get_current_academic_year(request, institute)
    queryset = StudentAcademicSession.objects.select_related("student", "student__user")
    if institute:
        queryset = queryset.filter(institute=institute)
    if academic_year:
        queryset = queryset.filter(academic_year=academic_year)
    current_session_id = request.POST.get("current_session_id")
    if current_session_id and current_session_id.isdigit():
        queryset = StudentAcademicSession.objects.select_related("student", "student__user").filter(
            institute=institute,
            pk=current_session_id,
            student_id=pk,
        )
    student_session = get_object_or_404(queryset, student_id=pk)
    student = student_session.student

    if request.method == "POST":
        delete_scope = request.POST.get("delete_scope", "current_session")
        if delete_scope == "all_sessions":
            student.user.delete()
            messages.success(request, "Student and all academic sessions deleted successfully.")
        else:
            with transaction.atomic():
                student_session.delete()
                remaining_sessions = StudentAcademicSession.objects.filter(
                    institute=institute,
                    student=student,
                ).exists()
                if not remaining_sessions:
                    student.user.delete()
                    messages.success(request, "Student deleted successfully because no other sessions were available.")
                else:
                    messages.success(request, "Student removed from the current academic session successfully.")

    return redirect("institute_admin:student_list")


@feature_required("students.delete", "students.manage")
def student_delete_details(request, pk):
    institute = get_current_institute(request)
    current_session_id = request.GET.get("current_session_id", "").strip()
    student_queryset = StudentProfile.objects.select_related("user", "user__profile").filter(institute=institute)
    student = get_object_or_404(student_queryset, pk=pk)

    sessions = (
        StudentAcademicSession.objects.filter(institute=institute, student=student)
        .select_related("academic_year")
        .prefetch_related("enrollments__batch", "enrollments__courses")
        .order_by("-academic_year__start_date", "-pk")
    )
    current_session = sessions.filter(pk=current_session_id).first() if current_session_id.isdigit() else None

    pending_invoices = (
        FeeInvoice.objects.filter(
            institute=institute,
            student=student,
            status__in=[FeeInvoice.Status.UNPAID, FeeInvoice.Status.PARTIAL],
        )
        .select_related("academic_session", "academic_session__academic_year", "batch", "course", "category", "enrollment", "enrollment__batch")
        .prefetch_related("payments", "batch__courses", "enrollment__courses", "enrollment__batch__courses")
        .order_by("due_date", "pk")
    )

    session_rows = []
    for session in sessions:
        enrollments = list(session.enrollments.all())
        batch_names = []
        course_names = []
        for enrollment in enrollments:
            if enrollment.batch:
                batch_names.append(enrollment.batch.name)
            course_names.extend(course.name for course in enrollment.courses.all())
        session_rows.append(
            {
                "id": session.pk,
                "academic_year": session.academic_year.name,
                "admission_number": session.admission_number,
                "joined_on": session.joined_on.strftime("%Y-%m-%d") if session.joined_on else "-",
                "status": session.get_status_display(),
                "batches": ", ".join(dict.fromkeys(batch_names)) or "-",
                "courses": ", ".join(dict.fromkeys(course_names)) or "-",
                "is_current": bool(current_session and session.pk == current_session.pk),
            }
        )

    invoice_rows = []
    total_pending = Decimal("0.00")
    for invoice in pending_invoices:
        paid_amount = sum(payment.amount for payment in invoice.payments.filter(status=Payment.Status.ACTIVE))
        due_amount = invoice.amount - paid_amount
        if due_amount <= 0:
            continue
        total_pending += due_amount
        invoice_rows.append(
            {
                "id": invoice.pk,
                "academic_year": invoice.academic_session.academic_year.name if invoice.academic_session_id else "-",
                "title": format_invoice_title_with_class(invoice),
                "category": invoice.category.name if invoice.category else "-",
                "course": invoice.course.name if invoice.course else "-",
                "batch": format_division_with_class(invoice.batch, fallback_course=invoice.course) or "-",
                "amount": str(invoice.amount),
                "paid": str(paid_amount),
                "due": str(due_amount),
                "due_date": invoice.due_date.strftime("%Y-%m-%d") if invoice.due_date else "-",
                "status": invoice.get_status_display(),
            }
        )

    other_session_count = sum(1 for row in session_rows if not row["is_current"])
    profile_phone = student.user.profile.phone if hasattr(student.user, "profile") else ""
    payload = {
        "student": {
            "id": student.pk,
            "name": student.user.get_full_name() or student.user.username,
            "username": student.user.username,
            "email": student.user.email or "-",
            "phone": profile_phone or "-",
            "admission_number": student.admission_number,
        },
        "summary": {
            "session_count": len(session_rows),
            "other_session_count": other_session_count,
            "pending_invoice_count": len(invoice_rows),
            "pending_amount": str(total_pending),
            "current_session": current_session.academic_year.name if current_session else "-",
        },
        "sessions": session_rows,
        "pending_invoices": invoice_rows,
    }
    return JsonResponse(payload)


@feature_required("students.view", "students.create", "students.edit", "students.update", "students.delete", "students.manage")
def enrollment_list(request):
    institute = get_current_institute(request)
    academic_year = get_current_academic_year(request, institute)
    enrollments = StudentEnrollment.objects.select_related(
        "academic_session", "student", "student__user", "batch"
    ).prefetch_related("courses")
    if institute:
        enrollments = enrollments.filter(student__institute=institute)
    if academic_year:
        enrollments = enrollments.filter(academic_session__academic_year=academic_year)

    search_query = request.GET.get("search", "").strip()
    batch_filter = request.GET.get("batch", "").strip()
    status_filter = request.GET.get("status", "").strip()

    if search_query:
        enrollments = enrollments.annotate(
            student_full_name=Concat(
                "student__user__first_name",
                Value(" "),
                "student__user__last_name",
            ),
            student_full_name_with_middle=Concat(
                "student__user__first_name",
                Value(" "),
                "student__middle_name",
                Value(" "),
                "student__user__last_name",
            ),
        )
        search_terms = [search_query]
        if " - " in search_query:
            search_terms.extend(term.strip() for term in search_query.split(" - ", 1) if term.strip())
        search_filter = Q()
        for term in search_terms:
            search_filter |= (
                Q(academic_session__admission_number__icontains=term)
                | Q(student__user__first_name__icontains=term)
                | Q(student__user__last_name__icontains=term)
                | Q(student_full_name__icontains=term)
                | Q(student_full_name_with_middle__icontains=term)
                | Q(student__user__username__icontains=term)
                | Q(student__user__email__icontains=term)
                | Q(student__user__profile__phone__icontains=term)
                | Q(student__guardians__name__icontains=term)
                | Q(student__guardians__phone__icontains=term)
                | Q(batch__name__icontains=term)
                | Q(courses__name__icontains=term)
            )
        name_tokens = [token for token in re.split(r"\s+", search_query) if token]
        if len(name_tokens) > 1:
            token_filter = Q()
            for token in name_tokens:
                token_filter &= (
                    Q(academic_session__admission_number__icontains=token)
                    | Q(student__user__first_name__icontains=token)
                    | Q(student__middle_name__icontains=token)
                    | Q(student__user__last_name__icontains=token)
                    | Q(student__user__username__icontains=token)
                    | Q(student__user__email__icontains=token)
                    | Q(student__user__profile__phone__icontains=token)
                    | Q(student__guardians__name__icontains=token)
                    | Q(student__guardians__phone__icontains=token)
                )
            search_filter |= token_filter
        enrollments = enrollments.filter(search_filter).distinct()

    if batch_filter:
        enrollments = enrollments.filter(batch_id=batch_filter)

    if status_filter:
        enrollments = enrollments.filter(status=status_filter)

    batch_queryset = Batch.objects.filter(institute=institute).prefetch_related("courses")
    base_queryset = StudentEnrollment.objects.filter(student__institute=institute)
    if academic_year:
        base_queryset = base_queryset.filter(academic_session__academic_year=academic_year)

    page_obj, paginator, pagination_query = paginate_queryset(request, enrollments)
    context = {
        "enrollments": page_obj.object_list,
        "page_obj": page_obj,
        "paginator": paginator,
        "pagination_query": pagination_query,
        "pagination_label": "enrollments",
        "batches": batch_queryset,
        "status_choices": StudentEnrollment.Status.choices,
        "search_query": search_query,
        "batch_filter": batch_filter,
        "status_filter": status_filter,
        "total_enrollments": base_queryset.count(),
        "active_enrollments": base_queryset.filter(status=StudentEnrollment.Status.ACTIVE).count(),
        "completed_enrollments": base_queryset.filter(status=StudentEnrollment.Status.COMPLETED).count(),
        "cancelled_enrollments": base_queryset.filter(status=StudentEnrollment.Status.CANCELLED).count(),
    }
    return render(request, "institute_admin/enrollment_list.html", context)


@feature_required("students.create", "students.update", "students.manage")
def enrollment_create(request):
    institute = get_current_institute(request)
    academic_year = get_current_academic_year(request, institute)
    if not institute:
        messages.error(request, "Select an institute before creating an enrollment.")
        return redirect("institute_admin:enrollment_list")

    initial = {}
    student_id = request.GET.get("student")
    if student_id:
        initial["student"] = student_id

    if request.method == "POST":
        form = StudentEnrollmentForm(request.POST, institute=institute, academic_year=academic_year)
        if form.is_valid():
            enrollment = form.save(commit=False)
            enrollment.academic_session = get_object_or_404(
                StudentAcademicSession,
                institute=institute,
                academic_year=academic_year,
                student=enrollment.student,
            )
            enrollment.save()
            form.save_m2m()
            messages.success(request, "Enrollment created successfully.")
            return close_popup_response()
    else:
        form = StudentEnrollmentForm(institute=institute, academic_year=academic_year, initial=initial)

    return render(
        request,
        "institute_admin/enrollment_form.html",
        {
            "form": form,
            "title": "Create Enrollment",
            "subtitle": "Assign student to a division and select classes.",
            "button_text": "Save Enrollment",
            "batch_course_data": get_batch_course_data(institute, academic_year),
        },
    )


@feature_required("students.update", "students.edit", "students.manage")
def enrollment_update(request, pk):
    institute = get_current_institute(request)
    academic_year = get_current_academic_year(request, institute)
    queryset = StudentEnrollment.objects.select_related(
        "academic_session",
        "student",
        "student__user",
        "student__institute",
        "batch",
    )
    if institute:
        queryset = queryset.filter(student__institute=institute)
    if academic_year:
        queryset = queryset.filter(academic_session__academic_year=academic_year)
    enrollment = get_object_or_404(queryset, pk=pk)

    if request.method == "POST":
        form = StudentEnrollmentForm(
            request.POST,
            institute=institute,
            academic_year=academic_year,
            instance=enrollment,
        )
        if form.is_valid():
            updated_enrollment = form.save(commit=False)
            updated_enrollment.academic_session = get_object_or_404(
                StudentAcademicSession,
                institute=enrollment.student.institute,
                academic_year=academic_year,
                student=updated_enrollment.student,
            )
            updated_enrollment.save()
            form.save_m2m()
            messages.success(request, "Enrollment updated successfully.")
            return close_popup_response()
    else:
        form = StudentEnrollmentForm(
            institute=institute,
            academic_year=academic_year,
            instance=enrollment,
        )

    return render(
        request,
        "institute_admin/enrollment_form.html",
        {
            "form": form,
            "title": "Edit Enrollment",
            "subtitle": "Update division, classes, status or custom fee.",
            "button_text": "Update Enrollment",
            "batch_course_data": get_batch_course_data(institute, academic_year),
        },
    )


@feature_required("students.delete", "students.manage")
def enrollment_delete(request, pk):
    institute = get_current_institute(request)
    academic_year = get_current_academic_year(request, institute)
    queryset = StudentEnrollment.objects.select_related("academic_session", "student")
    if institute:
        queryset = queryset.filter(student__institute=institute)
    if academic_year:
        queryset = queryset.filter(academic_session__academic_year=academic_year)
    enrollment = get_object_or_404(queryset, pk=pk)

    if request.method == "POST":
        redirect_to = request.POST.get("next") or reverse("institute_admin:enrollment_list")
        if not redirect_to.startswith("/") or redirect_to.startswith("//"):
            redirect_to = reverse("institute_admin:enrollment_list")

        if request.POST.get("accept_delete_terms") != "accepted":
            messages.error(
                request,
                "Accept the deletion condition before deleting the enrollment and related fee records.",
            )
            return redirect(redirect_to)

        try:
            with transaction.atomic():
                fee_invoices = enrollment.fee_invoices.all()
                invoice_count = fee_invoices.count()
                payment_count = Payment.objects.filter(invoice__in=fee_invoices).count()
                fee_invoices.delete()
                enrollment.delete()
        except ProtectedError:
            messages.error(request, "This enrollment has protected linked records and could not be deleted.")
        else:
            detail = ""
            if invoice_count or payment_count:
                detail = f" Removed {invoice_count} fee invoice(s) and {payment_count} payment transaction(s)."
            messages.success(request, f"Enrollment deleted successfully.{detail}")
        return redirect(redirect_to)

    return redirect("institute_admin:enrollment_list")


@feature_required("academics.homework_view", "academics.homework_create", "academics.homework_edit", "academics.homework_update", "academics.homework_delete", "academics.homework")
def homework_list(request):
    institute = get_current_institute(request)
    academic_year = get_current_academic_year(request, institute)
    homework = Homework.objects.select_related("batch", "subject", "course", "created_by").prefetch_related("attachments")
    if institute:
        homework = homework.filter(batch__institute=institute)
    if academic_year:
        homework = homework.filter(batch__academic_year=academic_year)

    search_query = request.GET.get("search", "").strip()
    batch_filter = request.GET.get("batch", "").strip()
    subject_filter = request.GET.get("subject", "").strip()
    course_filter = request.GET.get("course", "").strip()

    if search_query:
        homework = homework.filter(
            Q(title__icontains=search_query)
            | Q(instructions__icontains=search_query)
            | Q(batch__name__icontains=search_query)
            | Q(subject__name__icontains=search_query)
            | Q(course__name__icontains=search_query)
        )
    if batch_filter:
        homework = homework.filter(batch_id=batch_filter)
    if subject_filter:
        homework = homework.filter(subject_id=subject_filter)
    if course_filter:
        homework = homework.filter(course_id=course_filter)

    base_queryset = Homework.objects.filter(batch__institute=institute)
    batch_queryset = (
        Batch.objects.filter(institute=institute, is_active=True).prefetch_related("courses")
        if institute
        else Batch.objects.none()
    )
    subject_queryset = Subject.objects.filter(institute=institute, is_active=True) if institute else Subject.objects.none()
    course_queryset = Course.objects.filter(institute=institute, is_active=True) if institute else Course.objects.none()
    if academic_year:
        base_queryset = base_queryset.filter(batch__academic_year=academic_year)
        batch_queryset = batch_queryset.filter(academic_year=academic_year)
        subject_queryset = subject_queryset.filter(academic_year=academic_year)
        course_queryset = course_queryset.filter(academic_year=academic_year)

    today = date.today()
    hw_counts = base_queryset.aggregate(
        total_homework=Count("pk"),
        due_homework=Count("pk", filter=Q(due_date__gte=today)),
        expired_homework=Count("pk", filter=Q(due_date__lt=today)),
    )
    page_obj, paginator, pagination_query = paginate_queryset(request, homework)
    context = {
        "homework_list": page_obj.object_list,
        "page_obj": page_obj,
        "paginator": paginator,
        "pagination_query": pagination_query,
        "pagination_label": "homework",
        "batches": batch_queryset,
        "subjects": subject_queryset,
        "courses": course_queryset,
        "search_query": search_query,
        "batch_filter": batch_filter,
        "subject_filter": subject_filter,
        "course_filter": course_filter,
        "today": today,
        "total_homework": hw_counts["total_homework"] or 0,
        "due_homework": hw_counts["due_homework"] or 0,
        "expired_homework": hw_counts["expired_homework"] or 0,
        "subject_count": subject_queryset.count(),
    }
    return render(request, "institute_admin/homework_list.html", context)


@feature_required("academics.homework_create", "academics.homework")
def homework_create(request):
    institute = get_current_institute(request)
    academic_year = get_current_academic_year(request, institute)
    if not institute:
        messages.error(request, "Select an institute before creating homework.")
        return redirect("institute_admin:homework_list")

    if request.method == "POST":
        form = HomeworkForm(request.POST, request.FILES, institute=institute, academic_year=academic_year)
        if form.is_valid():
            homework = form.save(commit=False)
            homework.created_by = request.user
            homework.save()
            form.save_attachments(homework)
            messages.success(request, "Homework created successfully.")
            return close_popup_response()
    else:
        form = HomeworkForm(institute=institute, academic_year=academic_year)

    return render(
        request,
        "institute_admin/homework_form.html",
        {
            "form": form,
            "title": "Create Homework",
            "subtitle": "Assign work to a division with separate subject and class details.",
            "button_text": "Save Homework",
            "batch_course_data": get_batch_course_data(institute, academic_year),
            "attachments": [],
        },
    )


@feature_required("academics.homework_edit", "academics.homework_update", "academics.homework")
def homework_update(request, pk):
    institute = get_current_institute(request)
    academic_year = get_current_academic_year(request, institute)
    queryset = Homework.objects.select_related("batch", "subject", "course")
    if institute:
        queryset = queryset.filter(batch__institute=institute)
    if academic_year:
        queryset = queryset.filter(batch__academic_year=academic_year)
    homework = get_object_or_404(queryset, pk=pk)

    if request.method == "POST":
        form = HomeworkForm(
            request.POST,
            request.FILES,
            institute=homework.batch.institute,
            academic_year=homework.batch.academic_year,
            instance=homework,
        )
        if form.is_valid():
            homework = form.save()
            form.save_attachments(homework)
            messages.success(request, "Homework updated successfully.")
            return close_popup_response()
    else:
        form = HomeworkForm(institute=homework.batch.institute, academic_year=homework.batch.academic_year, instance=homework)

    return render(
        request,
        "institute_admin/homework_form.html",
        {
            "form": form,
            "title": "Edit Homework",
            "subtitle": "Update division, subject, class, instructions and due date.",
            "button_text": "Update Homework",
            "batch_course_data": get_batch_course_data(homework.batch.institute, homework.batch.academic_year),
            "attachments": homework.attachments.all(),
        },
    )


@feature_required("academics.homework_delete", "academics.homework")
def homework_delete(request, pk):
    institute = get_current_institute(request)
    academic_year = get_current_academic_year(request, institute)
    queryset = Homework.objects.select_related("batch")
    if institute:
        queryset = queryset.filter(batch__institute=institute)
    if academic_year:
        queryset = queryset.filter(batch__academic_year=academic_year)
    homework = get_object_or_404(queryset, pk=pk)

    if request.method == "POST":
        homework.delete()
        messages.success(request, "Homework deleted successfully.")

    return redirect("institute_admin:homework_list")


@feature_required("operations.notices_view", "operations.notices_create", "operations.notices_edit", "operations.notices_delete", "operations.notices_manage")
def notice_list(request):
    institute = get_current_institute(request)
    academic_year = get_current_academic_year(request, institute)
    notices = Notice.objects.select_related("created_by").annotate(
        target_batch_count=Count("target_batches", distinct=True),
        target_course_count=Count("target_courses", distinct=True),
        target_student_count=Count("target_students", distinct=True),
        read_receipt_count=Count("read_receipts", distinct=True),
    )
    if institute:
        notices = notices.filter(institute=institute)
    if academic_year:
        notices = notices.filter(academic_year=academic_year)

    search_query = request.GET.get("search", "").strip()
    audience_filter = request.GET.get("audience", "").strip()
    category_filter = request.GET.get("category", "").strip()
    status_filter = request.GET.get("status", "").strip()

    if search_query:
        notices = notices.filter(Q(title__icontains=search_query) | Q(message__icontains=search_query))
    if audience_filter:
        notices = notices.filter(audience=audience_filter)
    if category_filter:
        notices = notices.filter(category=category_filter)

    now = timezone.now()
    if status_filter == "published":
        notices = notices.filter(is_published=True).filter(Q(publish_at__isnull=True) | Q(publish_at__lte=now)).filter(Q(expires_at__isnull=True) | Q(expires_at__gte=now))
    elif status_filter == "scheduled":
        notices = notices.filter(is_published=True, publish_at__gt=now)
    elif status_filter == "expired":
        notices = notices.filter(expires_at__lt=now)
    elif status_filter == "draft":
        notices = notices.filter(is_published=False)

    base_queryset = Notice.objects.filter(institute=institute)
    if academic_year:
        base_queryset = base_queryset.filter(academic_year=academic_year)
    paginator = Paginator(notices, 20)
    page_obj = paginator.get_page(request.GET.get("page"))

    base_counts = base_queryset.aggregate(
        total_notices=Count("pk"),
        active_notices=Count(
            "pk",
            filter=(
                Q(is_published=True)
                & (Q(publish_at__isnull=True) | Q(publish_at__lte=now))
                & (Q(expires_at__isnull=True) | Q(expires_at__gte=now))
            ),
        ),
        scheduled_notices=Count("pk", filter=Q(is_published=True, publish_at__gt=now)),
        app_notices=Count("pk", filter=Q(push_to_app=True)),
    )
    context = {
        "notice_list": page_obj,
        "page_obj": page_obj,
        "search_query": search_query,
        "audience_filter": audience_filter,
        "category_filter": category_filter,
        "status_filter": status_filter,
        "audience_choices": Notice.Audience.choices,
        "category_choices": Notice.Category.choices,
        "now": now,
        "total_notices": base_counts["total_notices"] or 0,
        "active_notices": base_counts["active_notices"] or 0,
        "scheduled_notices": base_counts["scheduled_notices"] or 0,
        "app_notices": base_counts["app_notices"] or 0,
    }
    return render(request, "institute_admin/notice_list.html", context)


@feature_required("operations.notices_create", "operations.notices_manage")
def notice_create(request):
    institute = get_current_institute(request)
    academic_year = get_current_academic_year(request, institute)
    if not institute:
        messages.error(request, "Select an institute before creating a notice.")
        return redirect("institute_admin:notice_list")

    if request.method == "POST":
        form = NoticeForm(request.POST, institute=institute, academic_year=academic_year)
        if form.is_valid():
            with transaction.atomic():
                notice = form.save(commit=False)
                notice.institute = institute
                notice.academic_year = academic_year
                notice.created_by = request.user
                notice.save()
                form.save_m2m()
                transaction.on_commit(lambda notice_id=notice.pk: enqueue_notice_published_notification(notice_id))
            messages.success(request, "Notice created successfully.")
            return close_popup_response()
    else:
        form = NoticeForm(institute=institute, academic_year=academic_year)

    return render(
        request,
        "institute_admin/notice_form.html",
        {
            "form": form,
            "title": "Create Notice",
            "subtitle": "Publish announcements for web records and the future student/parent app.",
            "button_text": "Publish Notice",
        },
    )


@feature_required("operations.notices_edit", "operations.notices_manage")
def notice_update(request, pk):
    institute = get_current_institute(request)
    academic_year = get_current_academic_year(request, institute)
    queryset = Notice.objects.prefetch_related("target_batches", "target_courses", "target_students")
    if institute:
        queryset = queryset.filter(institute=institute)
    if academic_year:
        queryset = queryset.filter(academic_year=academic_year)
    notice = get_object_or_404(queryset, pk=pk)

    if request.method == "POST":
        form = NoticeForm(request.POST, institute=notice.institute, academic_year=notice.academic_year, instance=notice)
        if form.is_valid():
            notification_fields = {
                "title",
                "message",
                "audience",
                "category",
                "priority",
                "target_batches",
                "target_courses",
                "target_students",
                "publish_at",
                "expires_at",
                "is_published",
                "push_to_app",
            }
            should_notify = bool(notification_fields.intersection(form.changed_data))
            with transaction.atomic():
                notice = form.save(commit=False)
                notice.academic_year = notice.academic_year or academic_year
                notice.save()
                form.save_m2m()
                if should_notify:
                    Notice.objects.filter(pk=notice.pk).update(
                        push_notification_queued_at=None,
                        push_notification_version=F("push_notification_version") + 1,
                    )
                    transaction.on_commit(
                        lambda notice_id=notice.pk: enqueue_notice_published_notification(
                            notice_id
                        )
                    )
            messages.success(request, "Notice updated successfully.")
            return close_popup_response()
    else:
        form = NoticeForm(institute=notice.institute, academic_year=notice.academic_year, instance=notice)

    return render(
        request,
        "institute_admin/notice_form.html",
        {
            "form": form,
            "title": "Edit Notice",
            "subtitle": "Adjust targeting, schedule, priority and app visibility.",
            "button_text": "Update Notice",
        },
    )


@feature_required("operations.notices_delete", "operations.notices_manage")
def notice_delete(request, pk):
    institute = get_current_institute(request)
    academic_year = get_current_academic_year(request, institute)
    queryset = Notice.objects.filter(institute=institute)
    if academic_year:
        queryset = queryset.filter(academic_year=academic_year)
    notice = get_object_or_404(queryset, pk=pk)

    if request.method == "POST":
        notice.delete()
        messages.success(request, "Notice deleted successfully.")

    return redirect("institute_admin:notice_list")


@feature_required("academics.attendance_view", "academics.attendance_mark", "academics.attendance_update")
def attendance_list(request):
    institute = get_current_institute(request)
    academic_year = get_current_academic_year(request, institute)
    selected_date = parse_date(request.GET.get("date", "")) or date.today()
    batch_id = request.GET.get("batch", "").strip()

    batch_queryset = Batch.objects.filter(is_active=True).prefetch_related("courses")
    if institute:
        batch_queryset = batch_queryset.filter(institute=institute)
    if academic_year:
        batch_queryset = batch_queryset.filter(academic_year=academic_year)
    selected_batch = batch_queryset.filter(pk=batch_id).first() if batch_id else None

    student_sessions = StudentAcademicSession.objects.none()
    attendance_map = {}
    attendance_page = None
    display_student_sessions = StudentAcademicSession.objects.none()
    if selected_batch:
        student_sessions = (
            StudentAcademicSession.objects.filter(
                enrollments__batch=selected_batch,
                enrollments__status=StudentEnrollment.Status.ACTIVE,
                student__is_active=True,
                academic_year=academic_year,
            )
            .select_related("student", "student__user")
            .order_by("admission_number", "student__user__first_name", "student__user__username")
            .distinct()
        )

    if request.method == "POST":
        if not user_has_features(request.user, ("academics.attendance_mark", "academics.attendance_update")):
            return access_denied_response(request, ("academics.attendance_mark", "academics.attendance_update"))
        if selected_batch:
            saved_count = bulk_save_attendance(
                student_sessions=student_sessions,
                posted_student_ids=request.POST.getlist("student_ids"),
                form_data=request.POST,
                batch=selected_batch,
                attendance_date=selected_date,
                marked_by=request.user,
            )
            messages.success(request, f"Attendance saved for {saved_count} student(s).")
            return redirect(f"{reverse('institute_admin:attendance_list')}?batch={selected_batch.pk}&date={selected_date.isoformat()}")

    if selected_batch:
        attendance_page = Paginator(student_sessions, 100).get_page(request.GET.get("page"))
        display_student_sessions = attendance_page.object_list
        existing_attendance = Attendance.objects.filter(
            batch=selected_batch,
            date=selected_date,
            academic_session__in=display_student_sessions,
        ).select_related("academic_session", "student", "marked_by")
        attendance_map = {record.academic_session_id: record for record in existing_attendance}

    selected_date_records = Attendance.objects.filter(date=selected_date, batch__institute=institute)
    all_records = Attendance.objects.filter(batch__institute=institute)
    if academic_year:
        selected_date_records = selected_date_records.filter(academic_session__academic_year=academic_year)
        all_records = all_records.filter(academic_session__academic_year=academic_year)
        all_records = all_records.filter(batch__academic_year=academic_year)
    if selected_batch:
        selected_date_records = selected_date_records.filter(batch=selected_batch)

    attendance_counts = selected_date_records.aggregate(
        total=Count("pk"),
        present=Count("pk", filter=Q(status=Attendance.Status.PRESENT)),
        absent=Count("pk", filter=Q(status=Attendance.Status.ABSENT)),
        late=Count("pk", filter=Q(status=Attendance.Status.LATE)),
    )
    total_today = attendance_counts["total"]
    present_today = attendance_counts["present"]
    absent_today = attendance_counts["absent"]
    late_today = attendance_counts["late"]
    rate_today = round((present_today / total_today) * 100, 1) if total_today else 0

    rows = []
    for student_session in display_student_sessions:
        record = attendance_map.get(student_session.pk)
        rows.append(
            {
                "student": student_session.student,
                "student_session": student_session,
                "record": record,
                "status": record.status if record else Attendance.Status.PRESENT,
                "note": record.note if record else "",
            }
        )

    context = {
        "batches": batch_queryset,
        "selected_batch": selected_batch,
        "selected_date": selected_date,
        "attendance_rows": rows,
        "can_mark_attendance": user_has_features(request.user, ("academics.attendance_mark",)),
        "attendance_page": attendance_page,
        "status_choices": Attendance.Status.choices,
        "present_value": Attendance.Status.PRESENT,
        "absent_value": Attendance.Status.ABSENT,
        "late_value": Attendance.Status.LATE,
        "total_students": student_sessions.count() if selected_batch else 0,
        "marked_count": len(attendance_map),
        "total_today": total_today,
        "present_today": present_today,
        "absent_today": absent_today,
        "late_today": late_today,
        "rate_today": rate_today,
        "recent_attendance": all_records.select_related("student", "student__user", "batch", "marked_by")[:8],
    }
    return render(request, "institute_admin/attendance_list.html", context)


def get_attendance_export_queryset(request, institute, academic_year=None):
    records = Attendance.objects.select_related(
        "academic_session", "student", "student__user", "batch", "marked_by"
    )
    if institute:
        records = records.filter(batch__institute=institute)
    if academic_year:
        records = records.filter(academic_session__academic_year=academic_year)

    batch_id = request.GET.get("batch", "").strip()
    student_id = request.GET.get("student", "").strip()
    status = request.GET.get("status", "").strip()
    date_from = parse_date(request.GET.get("date_from", ""))
    date_to = parse_date(request.GET.get("date_to", ""))

    if batch_id:
        records = records.filter(batch_id=batch_id)
    if student_id:
        records = records.filter(student_id=student_id)
    if status in Attendance.Status.values:
        records = records.filter(status=status)
    if date_from:
        records = records.filter(date__gte=date_from)
    if date_to:
        records = records.filter(date__lte=date_to)

    return records.order_by("-date", "batch__name", "academic_session__admission_number")


def attendance_export_filename(file_format):
    stamp = timezone.now().strftime("%Y%m%d_%H%M")
    extension = "xlsx" if file_format == "excel" else "pdf"
    return f"attendance_report_{stamp}.{extension}"


def attendance_status_counts(records):
    total = len(records)
    present = sum(1 for record in records if record.status == Attendance.Status.PRESENT)
    absent = sum(1 for record in records if record.status == Attendance.Status.ABSENT)
    late = sum(1 for record in records if record.status == Attendance.Status.LATE)
    rate = round((present / total) * 100, 1) if total else 0
    return total, present, absent, late, rate


def build_attendance_excel(records, institute, filters, include_notes=True):
    workbook = Workbook()
    sheet = workbook.active
    sheet.title = "Attendance"

    primary = "2563EB"
    dark = "0F172A"
    muted = "64748B"
    light_blue = "DBEAFE"
    light_green = "DCFCE7"
    light_red = "FEE2E2"
    light_amber = "FEF3C7"
    border_color = "CBD5E1"

    thin = Side(style="thin", color=border_color)
    border = Border(left=thin, right=thin, top=thin, bottom=thin)
    center = Alignment(horizontal="center", vertical="center")
    left = Alignment(horizontal="left", vertical="center")

    columns = ["Date", "Admission No", "Student Name", "Division", "Status", "Marked By"]
    if include_notes:
        columns.append("Note")

    sheet.merge_cells(start_row=1, start_column=1, end_row=1, end_column=len(columns))
    title_cell = sheet.cell(row=1, column=1, value="Attendance Report")
    title_cell.font = Font(size=18, bold=True, color="FFFFFF")
    title_cell.fill = PatternFill("solid", fgColor=primary)
    title_cell.alignment = center
    sheet.row_dimensions[1].height = 30

    sheet.merge_cells(start_row=2, start_column=1, end_row=2, end_column=len(columns))
    institute_name = institute.name
    sheet.cell(row=2, column=1, value=f"{institute_name} | Generated {timezone.now().strftime('%d-%m-%Y %I:%M %p')}").font = Font(size=10, color=muted)
    sheet.cell(row=2, column=1).alignment = center

    total, present, absent, late, rate = attendance_status_counts(records)
    summary = [
        ("Total", total, light_blue),
        ("Present", present, light_green),
        ("Absent", absent, light_red),
        ("Late", late, light_amber),
        ("Rate", f"{rate}%", light_blue),
    ]
    col = 1
    for label, value, fill in summary:
        sheet.cell(row=4, column=col, value=label).font = Font(bold=True, color=dark)
        sheet.cell(row=4, column=col).fill = PatternFill("solid", fgColor=fill)
        sheet.cell(row=4, column=col).alignment = center
        sheet.cell(row=4, column=col).border = border
        sheet.cell(row=5, column=col, value=value).font = Font(size=14, bold=True, color=dark)
        sheet.cell(row=5, column=col).alignment = center
        sheet.cell(row=5, column=col).border = border
        col += 1

    filter_text = " | ".join(part for part in filters if part)
    sheet.merge_cells(start_row=7, start_column=1, end_row=7, end_column=len(columns))
    sheet.cell(row=7, column=1, value=f"Filters: {filter_text or 'All records'}").font = Font(italic=True, color=muted)

    header_row = 9
    for index, column in enumerate(columns, start=1):
        cell = sheet.cell(row=header_row, column=index, value=column)
        cell.fill = PatternFill("solid", fgColor=dark)
        cell.font = Font(bold=True, color="FFFFFF")
        cell.alignment = center
        cell.border = border

    status_fills = {
        Attendance.Status.PRESENT: light_green,
        Attendance.Status.ABSENT: light_red,
        Attendance.Status.LATE: light_amber,
    }
    for row_index, record in enumerate(records, start=header_row + 1):
        values = [
            record.date.strftime("%d-%m-%Y"),
            record.academic_session.admission_number,
            record.student.user.get_full_name() or record.student.user.username,
            record.batch.name,
            record.get_status_display(),
            record.marked_by.get_full_name() if record.marked_by else "Not set",
        ]
        if include_notes:
            values.append(record.note or "")
        for col_index, value in enumerate(values, start=1):
            cell = sheet.cell(row=row_index, column=col_index, value=value)
            cell.border = border
            cell.alignment = left if col_index in (3, 4, len(values)) else center
            if col_index == 5:
                cell.fill = PatternFill("solid", fgColor=status_fills.get(record.status, "F8FAFC"))
                cell.font = Font(bold=True, color=dark)

    widths = [14, 16, 28, 24, 14, 24, 34]
    for index, width in enumerate(widths[: len(columns)], start=1):
        sheet.column_dimensions[get_column_letter(index)].width = width
    sheet.freeze_panes = "A10"
    sheet.auto_filter.ref = f"A9:{get_column_letter(len(columns))}{max(10, header_row + len(records))}"

    buffer = BytesIO()
    workbook.save(buffer)
    buffer.seek(0)
    return buffer.getvalue()


def pdf_escape(value):
    return str(value).replace("\\", "\\\\").replace("(", "\\(").replace(")", "\\)")


def pdf_text(x, y, text, size=9, font="F1", color="0 0 0"):
    return f"{color} rg BT /{font} {size} Tf {x} {y} Td ({pdf_escape(text)}) Tj ET\n"


def pdf_rect(x, y, w, h, color):
    return f"{color} rg {x} {y} {w} {h} re f\n"


def build_pdf_document(page_streams, width=842, height=595):
    objects = ["<< /Type /Catalog /Pages 2 0 R >>"]
    kids = []
    current_id = 3
    for stream in page_streams:
        page_id = current_id
        content_id = current_id + 1
        kids.append(f"{page_id} 0 R")
        objects.append(f"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 {width} {height}] /Resources << /Font << /F1 << /Type /Font /Subtype /Type1 /BaseFont /Helvetica >> /F2 << /Type /Font /Subtype /Type1 /BaseFont /Helvetica-Bold >> >> >> /Contents {content_id} 0 R >>")
        encoded = stream.encode("latin-1", errors="replace")
        objects.append(f"<< /Length {len(encoded)} >>\nstream\n{stream}endstream")
        current_id += 2
    objects.insert(1, f"<< /Type /Pages /Kids [{' '.join(kids)}] /Count {len(kids)} >>")

    output = "%PDF-1.4\n"
    offsets = [0]
    for index, obj in enumerate(objects, start=1):
        offsets.append(len(output.encode("latin-1", errors="replace")))
        output += f"{index} 0 obj\n{obj}\nendobj\n"
    xref_offset = len(output.encode("latin-1", errors="replace"))
    output += f"xref\n0 {len(objects) + 1}\n0000000000 65535 f \n"
    for offset in offsets[1:]:
        output += f"{offset:010d} 00000 n \n"
    output += f"trailer\n<< /Size {len(objects) + 1} /Root 1 0 R >>\nstartxref\n{xref_offset}\n%%EOF"
    return output.encode("latin-1", errors="replace")


def build_attendance_pdf(records, institute, filters, include_notes=True, title="Attendance Report"):
    width, height = 842, 595
    rows_per_page = 18 if include_notes else 22
    pages = []
    total, present, absent, late, rate = attendance_status_counts(records)
    institute_name = institute.name
    chunks = [records[index:index + rows_per_page] for index in range(0, len(records), rows_per_page)] or [[]]

    for page_number, chunk in enumerate(chunks, start=1):
        stream = ""
        stream += pdf_rect(0, 545, width, 50, "0.145 0.388 0.922")
        stream += pdf_text(34, 570, title, 18, "F2", "1 1 1")
        stream += pdf_text(34, 552, f"{institute_name} | Generated {timezone.now().strftime('%d-%m-%Y %I:%M %p')}", 8, "F1", "1 1 1")
        stream += pdf_text(700, 552, f"Page {page_number} of {len(chunks)}", 8, "F1", "1 1 1")

        summary = [("Total", total), ("Present", present), ("Absent", absent), ("Late", late), ("Rate", f"{rate}%")]
        x = 34
        for label, value in summary:
            stream += pdf_rect(x, 500, 128, 32, "0.93 0.96 1")
            stream += pdf_text(x + 8, 519, label, 7, "F1", "0.39 0.45 0.55")
            stream += pdf_text(x + 8, 506, value, 12, "F2", "0.06 0.09 0.16")
            x += 138

        filter_text = " | ".join(part for part in filters if part) or "All records"
        stream += pdf_text(34, 480, f"Filters: {filter_text[:135]}", 8, "F1", "0.39 0.45 0.55")

        headers = ["Date", "Adm No", "Student", "Division", "Status", "Marked By"]
        widths = [68, 76, 168, 142, 76, 126]
        if include_notes:
            headers.append("Note")
            widths.append(118)
        start_x = 34
        y = 452
        stream += pdf_rect(start_x, y - 6, sum(widths), 22, "0.06 0.09 0.16")
        x = start_x
        for header, col_width in zip(headers, widths):
            stream += pdf_text(x + 4, y, header, 8, "F2", "1 1 1")
            x += col_width
        y -= 24

        for record in chunk:
            status_color = "0.86 0.99 0.91" if record.status == Attendance.Status.PRESENT else "1 0.89 0.89" if record.status == Attendance.Status.ABSENT else "1 0.95 0.78"
            stream += pdf_rect(start_x, y - 5, sum(widths), 20, "0.98 0.99 1")
            row_values = [
                record.date.strftime("%d-%m-%Y"),
                record.academic_session.admission_number,
                (record.student.user.get_full_name() or record.student.user.username)[:28],
                record.batch.name[:22],
                record.get_status_display(),
                (record.marked_by.get_full_name() if record.marked_by else "Not set")[:20],
            ]
            if include_notes:
                row_values.append((record.note or "")[:24])
            x = start_x
            for index, (value, col_width) in enumerate(zip(row_values, widths)):
                if index == 4:
                    stream += pdf_rect(x + 2, y - 3, col_width - 4, 15, status_color)
                    stream += pdf_text(x + 5, y, value, 7, "F2", "0.06 0.09 0.16")
                else:
                    stream += pdf_text(x + 4, y, value, 7, "F1", "0.06 0.09 0.16")
                x += col_width
            y -= 21

        stream += pdf_text(34, 28, "UltraCoachMatrix attendance export", 8, "F1", "0.39 0.45 0.55")
        pages.append(stream)

    return build_pdf_document(pages, width=width, height=height)


@feature_required("academics.attendance_export", "reports.attendance_export", "academics.attendance_view", "academics.attendance_mark")
def attendance_export(request):
    institute = get_current_institute(request)
    academic_year = get_current_academic_year(request, institute)
    file_format = request.GET.get("format", "excel").strip()
    include_notes = request.GET.get("include_notes", "1") == "1"
    records = list(get_attendance_export_queryset(request, institute, academic_year))

    batch_label = "All Divisions"
    batch_id = request.GET.get("batch", "").strip()
    if batch_id:
        batch_queryset = Batch.objects.filter(pk=batch_id)
        if institute:
            batch_queryset = batch_queryset.filter(institute=institute)
        if academic_year:
            batch_queryset = batch_queryset.filter(academic_year=academic_year)
        batch = batch_queryset.first()
        batch_label = batch.name if batch else batch_label
    student_label = "All Students"
    student_id = request.GET.get("student", "").strip()
    if student_id:
        session_queryset = StudentAcademicSession.objects.select_related("student", "student__user")
        if institute:
            session_queryset = session_queryset.filter(institute=institute)
        if academic_year:
            session_queryset = session_queryset.filter(academic_year=academic_year)
        student_session = session_queryset.filter(student_id=student_id).first()
        if student_session:
            student_label = str(student_session)
    status_value = request.GET.get("status", "").strip()
    status_label = dict(Attendance.Status.choices).get(status_value, "All Status")
    filters = [
        f"Division: {batch_label}",
        f"Student: {student_label}",
        f"Status: {status_label}",
        f"From: {request.GET.get('date_from') or 'Any'}",
        f"To: {request.GET.get('date_to') or 'Any'}",
    ]

    if file_format == "pdf":
        content = build_attendance_pdf(records, institute, filters, include_notes=include_notes)
        response = HttpResponse(content, content_type="application/pdf")
    else:
        content = build_attendance_excel(records, institute, filters, include_notes=include_notes)
        response = HttpResponse(
            content,
            content_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        )
        file_format = "excel"
    response["Content-Disposition"] = f'attachment; filename="{attendance_export_filename(file_format)}"'
    return response


@feature_required("admin.users_view", "admin.users")
def teacher_list(request):
    institute = get_current_institute(request)
    academic_year = get_current_academic_year(request, institute)
    teachers = TeacherProfile.objects.select_related("institute", "user", "user__profile", "user__access_profile")
    if institute:
        teachers = teachers.filter(institute=institute)
    faculty_ids = get_teaching_faculty_user_ids(institute, include_inactive=True)
    teachers = teachers.filter(user_id__in=faculty_ids)
    teachers = filter_teachers_for_academic_year(teachers, academic_year)

    search_query = request.GET.get("search", "").strip()
    teacher_type_filter = request.GET.get("teacher_type", "").strip()
    status_filter = request.GET.get("status", "").strip()

    if search_query:
        teachers = teachers.filter(
            Q(user__first_name__icontains=search_query)
            | Q(user__last_name__icontains=search_query)
            | Q(user__username__icontains=search_query)
            | Q(user__email__icontains=search_query)
            | Q(employee_id__icontains=search_query)
            | Q(specialization__icontains=search_query)
            | Q(user__profile__phone__icontains=search_query)
        )

    if teacher_type_filter:
        teachers = teachers.filter(teacher_type=teacher_type_filter)

    if status_filter == "active":
        teachers = teachers.filter(is_active=True)
    elif status_filter == "inactive":
        teachers = teachers.filter(is_active=False)

    base_queryset = filter_teachers_for_academic_year(
        TeacherProfile.objects.filter(institute=institute, user_id__in=faculty_ids),
        academic_year,
    )
    page_obj, paginator, pagination_query = paginate_queryset(request, teachers)
    context = {
        "teachers": page_obj.object_list,
        "page_obj": page_obj,
        "paginator": paginator,
        "pagination_query": pagination_query,
        "pagination_label": "teachers",
        "search_query": search_query,
        "teacher_type_filter": teacher_type_filter,
        "status_filter": status_filter,
        "total_teachers": base_queryset.count(),
        "active_teachers": base_queryset.filter(is_active=True).count(),
        "full_time_teachers": base_queryset.filter(teacher_type=TeacherProfile.TeacherType.FULL_TIME).count(),
        "part_time_teachers": base_queryset.filter(teacher_type=TeacherProfile.TeacherType.PART_TIME).count(),
    }
    return render(request, "institute_admin/teacher_list.html", context)


@feature_required("admin.users_create", "admin.users")
def teacher_create(request):
    institute = get_current_institute(request)
    if not institute:
        messages.error(request, "Select an institute before creating a teacher.")
        return redirect("institute_admin:teacher_list")

    if request.method == "POST":
        form = TeacherForm(request.POST, institute=institute)
        if form.is_valid():
            teacher = form.save()
            on_commit_email(
                send_teacher_welcome,
                teacher.pk,
                form.cleaned_data["password"],
            )
            messages.success(request, "Teacher created successfully.")
            return close_popup_response()
    else:
        form = TeacherForm(institute=institute)

    return render(
        request,
        "institute_admin/teacher_form.html",
        {
            "form": form,
            "title": "Create Teacher",
            "subtitle": "Add teacher identity, contact and workload details.",
            "button_text": "Save Teacher",
        },
    )


@feature_required("admin.users_edit", "admin.users_update", "admin.users")
def teacher_update(request, pk):
    institute = get_current_institute(request)
    queryset = TeacherProfile.objects.select_related("user", "institute")
    if institute:
        queryset = queryset.filter(institute=institute)
    teacher = get_object_or_404(queryset, pk=pk)

    if request.method == "POST":
        form = TeacherForm(request.POST, institute=teacher.institute, teacher=teacher)
        if form.is_valid():
            form.save()
            messages.success(request, "Teacher updated successfully.")
            return close_popup_response()
    else:
        form = TeacherForm(institute=teacher.institute, teacher=teacher)

    return render(
        request,
        "institute_admin/teacher_form.html",
        {
            "form": form,
            "title": "Edit Teacher",
            "subtitle": "Update teacher identity, contact and workload details.",
            "button_text": "Update Teacher",
        },
    )


@feature_required("admin.users_delete", "admin.users")
def teacher_delete(request, pk):
    institute = get_current_institute(request)
    queryset = TeacherProfile.objects.select_related("user")
    if institute:
        queryset = queryset.filter(institute=institute)
    teacher = get_object_or_404(queryset, pk=pk)

    if request.method == "POST":
        if teacher.user.assigned_batches.exists():
            messages.error(request, "This teacher is assigned to divisions. Remove them from divisions before deleting.")
        else:
            teacher.user.delete()
            messages.success(request, "Teacher deleted successfully.")

    return redirect("institute_admin:teacher_list")
















BULK_QUESTION_HEADERS = [
    "Question Text",
    "Option A",
    "Option B",
    "Option C",
    "Option D",
    "Correct Answer",
    "Marks",
]
BULK_ANSWER_TO_ORDER = {"A": 1, "B": 2, "C": 3, "D": 4}


def close_institute_exam_popup_response(fallback_url="/institute/exams/"):
    return HttpResponse(
        f"""
        <script>
            if (window.opener) {{
                window.opener.location.reload();
                window.close();
            }} else {{
                window.location.href = "{fallback_url}";
            }}
        </script>
        """
    )


def institute_exam_batches(request):
    institute = get_current_institute(request)
    selected_year = get_current_academic_year(request, institute)
    if not institute or not selected_year:
        return Batch.objects.none()
    return Batch.objects.filter(institute=institute, academic_year=selected_year).prefetch_related("courses")


def institute_exam_queryset(request):
    return Exam.objects.filter(batch__in=institute_exam_batches(request)).select_related("batch", "academic_year", "subject")



@feature_required("exams.exam_view", "exams.exam_create", "exams.exam_edit", "exams.exam_update", "exams.exam_delete", "exams.exam_publish", "exams.setup", "exams.publish")
def exams(request):
    batches = institute_exam_batches(request)
    selected_year = get_current_academic_year(request)
    exam_qs = (
        Exam.objects.filter(batch__in=batches)
        .select_related("batch", "academic_year", "subject")
        .annotate(question_count=Count("questions", distinct=True), marks_from_questions=Sum("questions__marks"))
        .order_by("-exam_date", "title", "pk")
    )
    search_query = request.GET.get("search", "").strip()
    status_filter = request.GET.get("status", "").strip()
    batch_filter = request.GET.get("batch", "").strip()
    if search_query:
        exam_qs = exam_qs.filter(Q(title__icontains=search_query) | Q(batch__name__icontains=search_query) | Q(subject__name__icontains=search_query))
    if status_filter == "published":
        exam_qs = exam_qs.filter(is_published=True)
    elif status_filter == "draft":
        exam_qs = exam_qs.filter(is_published=False)
    if batch_filter:
        exam_qs = exam_qs.filter(batch_id=batch_filter)
    base_qs = Exam.objects.filter(batch__in=batches)
    page_obj, paginator, pagination_query = paginate_queryset(request, exam_qs)
    return render(
        request,
        "exam/institute_exams.html",
        {
            "exams": page_obj.object_list,
            "page_obj": page_obj,
            "paginator": paginator,
            "pagination_query": pagination_query,
            "pagination_label": "exams",
            "batches": batches,
            "selected_academic_year": selected_year,
            "search_query": search_query,
            "status_filter": status_filter,
            "batch_filter": batch_filter,
            "total_exams": base_qs.count(),
            "published_exams": base_qs.filter(is_published=True).count(),
            "draft_exams": base_qs.filter(is_published=False).count(),
            "total_attempts": ExamAttempt.objects.filter(exam__in=base_qs, submitted_at__isnull=False).count(),
        },
    )


@feature_required("exams.exam_create", "exams.setup")
def exam_create(request):
    batches = institute_exam_batches(request)
    form = TeacherExamForm(request.POST or None, batches=batches)
    if request.method == "POST" and form.is_valid():
        exam = form.save(commit=False)
        exam.academic_year = exam.batch.academic_year
        exam.created_by = request.user
        exam.total_marks = 0
        exam.save()
        messages.success(request, "Exam created successfully.")
        return close_institute_exam_popup_response()
    return render(
        request,
        "exam/institute_exam_form.html",
        {
            "form": form,
            "title": "Create Exam",
            "subtitle": "Set exam details for the selected academic year.",
            "button_text": "Save Exam",
        },
    )


@feature_required("exams.exam_edit", "exams.exam_update", "exams.setup")
def exam_update(request, pk):
    exam = get_object_or_404(institute_exam_queryset(request), pk=pk)
    form = TeacherExamForm(request.POST or None, instance=exam, batches=institute_exam_batches(request))
    if request.method == "POST" and form.is_valid():
        exam = form.save(commit=False)
        exam.academic_year = exam.batch.academic_year
        exam.save()
        messages.success(request, "Exam updated successfully.")
        return close_institute_exam_popup_response()
    return render(
        request,
        "exam/institute_exam_form.html",
        {
            "form": form,
            "title": "Edit Exam",
            "subtitle": "Update exam schedule, instructions and publish settings.",
            "button_text": "Update Exam",
        },
    )

def sync_exam_total_marks(exam):
    total = exam.questions.aggregate(total=Sum("marks")).get("total") or 0
    Exam.objects.filter(pk=exam.pk).update(total_marks=total)
    exam.total_marks = total


def recalculate_exam_attempt(attempt):
    questions = list(attempt.exam.questions.prefetch_related("options"))
    answer_map = {
        row.question_id: row
        for row in attempt.question_attempts.select_related("selected_option")
    }
    score = 0
    correct_count = 0
    wrong_count = 0
    unattempted_count = 0
    total_marks = sum(question.marks for question in questions)
    for question in questions:
        answer = answer_map.get(question.pk)
        selected_option = answer.selected_option if answer else None
        if selected_option and selected_option.question_id != question.pk:
            selected_option = None
        is_correct = bool(selected_option and selected_option.is_correct)
        marks_awarded = question.marks if is_correct else 0
        if selected_option is None:
            unattempted_count += 1
        elif is_correct:
            correct_count += 1
            score += question.marks
        else:
            wrong_count += 1
        ExamQuestionAttempt.objects.update_or_create(
            attempt=attempt,
            question=question,
            defaults={
                "selected_option": selected_option,
                "is_correct": is_correct,
                "marks_awarded": marks_awarded,
            },
        )
    attempt.score = score
    attempt.total_marks = total_marks
    attempt.correct_count = correct_count
    attempt.wrong_count = wrong_count
    attempt.unattempted_count = unattempted_count
    attempt.save(
        update_fields=[
            "score",
            "total_marks",
            "correct_count",
            "wrong_count",
            "unattempted_count",
        ]
    )
    if attempt.is_submitted:
        ExamResult.objects.update_or_create(
            exam=attempt.exam,
            student=attempt.student,
            defaults={
                "marks_obtained": score,
                "remark": "Updated by teacher from exam submission management.",
            },
        )
    return attempt


def option_formset_has_one_correct(formset):
    option_rows = [
        data
        for data in formset.cleaned_data
        if data and not data.get("DELETE") and data.get("text")
    ]
    return len(option_rows) == 4 and sum(1 for data in option_rows if data.get("is_correct")) == 1


@feature_required("exams.question_view", "exams.question_create", "exams.question_edit", "exams.question_update", "exams.question_delete", "exams.setup")
def exam_questions(request, pk):
    exam = get_object_or_404(
        institute_exam_queryset(request).prefetch_related("questions", "questions__options"),
        pk=pk,
    )
    return render(request, "exam/institute_exam_questions.html", {"exam": exam})


@feature_required("exams.question_create", "exams.setup")
def exam_question_create(request, pk):
    exam = get_object_or_404(institute_exam_queryset(request), pk=pk)
    question = ExamQuestion(exam=exam, order=exam.questions.count() + 1)
    form = ExamQuestionForm(request.POST or None, request.FILES or None, instance=question)
    formset = ExamQuestionOptionFormSet(request.POST or None, instance=question, prefix="options")
    if request.method == "POST" and form.is_valid() and formset.is_valid():
        if not option_formset_has_one_correct(formset):
            messages.error(request, "Add exactly four options and select exactly one correct option.")
        else:
            question = form.save(commit=False)
            question.exam = exam
            question.order = exam.questions.count() + 1
            question.save()
            formset.instance = question
            options = formset.save(commit=False)
            for index, option in enumerate(options, start=1):
                option.question = question
                option.order = index
                option.save()
            for deleted in formset.deleted_objects:
                deleted.delete()
            sync_exam_total_marks(exam)
            messages.success(request, "Question added successfully.")
            return close_institute_exam_popup_response(reverse("institute_admin:institute_exam_questions", args=[exam.pk]))
    return render(
        request,
        "exam/institute_exam_question_form.html",
        {"exam": exam, "form": form, "formset": formset, "title": "Add Question"},
    )


@feature_required("exams.question_edit", "exams.question_update", "exams.setup")
def exam_question_update(request, exam_pk, question_pk):
    exam = get_object_or_404(institute_exam_queryset(request), pk=exam_pk)
    question = get_object_or_404(ExamQuestion.objects.filter(exam=exam), pk=question_pk)
    form = ExamQuestionForm(request.POST or None, request.FILES or None, instance=question)
    formset = ExamQuestionOptionFormSet(request.POST or None, instance=question, prefix="options")
    if request.method == "POST" and form.is_valid() and formset.is_valid():
        if not option_formset_has_one_correct(formset):
            messages.error(request, "Add exactly four options and select exactly one correct option.")
        else:
            question = form.save()
            options = formset.save(commit=False)
            for deleted in formset.deleted_objects:
                deleted.delete()
            for index, option in enumerate(options, start=1):
                option.question = question
                option.order = index
                option.save()
            sync_exam_total_marks(exam)
            messages.success(request, "Question updated successfully.")
            return close_institute_exam_popup_response(reverse("institute_admin:institute_exam_questions", args=[exam.pk]))
    return render(
        request,
        "exam/institute_exam_question_form.html",
        {"exam": exam, "form": form, "formset": formset, "title": "Edit Question"},
    )


def normalize_bulk_cell(value):
    if value is None:
        return ""
    return str(value).strip()


@feature_required("exams.question_view", "exams.question_create", "exams.setup")
def exam_question_import_template(request, pk):
    exam = get_object_or_404(institute_exam_queryset(request), pk=pk)
    workbook = Workbook()
    worksheet = workbook.active
    worksheet.title = "Questions"
    worksheet.append(BULK_QUESTION_HEADERS)

    sample_rows = [
        [
            "A body is moving with uniform velocity. Its acceleration is?",
            "Zero",
            "Positive",
            "Negative",
            "Variable",
            "A",
            1,
        ],
        [
            "If x + 5 = 12, then x equals?",
            "5",
            "6",
            "7",
            "8",
            "C",
            1,
        ],
        [
            "Which option best represents the SI unit of force?",
            "Joule",
            "Newton",
            "Watt",
            "Pascal",
            "B",
            1,
        ],
    ]
    for row in sample_rows:
        worksheet.append(row)

    header_fill = PatternFill(start_color="EEF2FF", end_color="EEF2FF", fill_type="solid")
    for cell in worksheet[1]:
        cell.font = Font(bold=True)
        cell.fill = header_fill
    for column_index, width in enumerate([48, 28, 28, 28, 28, 18, 12], start=1):
        worksheet.column_dimensions[get_column_letter(column_index)].width = width

    answer_validation = DataValidation(type="list", formula1='"A,B,C,D"', allow_blank=False)
    answer_validation.error = "Select only A, B, C, or D as the correct answer."
    answer_validation.errorTitle = "Invalid answer"
    answer_validation.prompt = "Choose the correct option."
    answer_validation.promptTitle = "Correct Answer"
    worksheet.add_data_validation(answer_validation)
    answer_validation.add("F2:F500")

    buffer = BytesIO()
    workbook.save(buffer)
    buffer.seek(0)
    filename = f"bulk-question-template-{exam.pk}.xlsx"
    response = HttpResponse(
        buffer.getvalue(),
        content_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
    )
    response["Content-Disposition"] = f'attachment; filename="{filename}"'
    return response


@feature_required("exams.question_create", "exams.setup")
def exam_question_bulk_import(request, pk):
    exam = get_object_or_404(institute_exam_queryset(request), pk=pk)
    if request.method != "POST":
        return redirect("institute_admin:institute_exam_questions", pk=exam.pk)

    upload = request.FILES.get("question_file")
    if not upload:
        messages.error(request, "Please select the completed question template.")
        return redirect("institute_admin:institute_exam_questions", pk=exam.pk)
    if not upload.name.lower().endswith(".xlsx"):
        messages.error(request, "Please upload the Excel template in .xlsx format.")
        return redirect("institute_admin:institute_exam_questions", pk=exam.pk)

    try:
        workbook = load_workbook(upload, data_only=True)
    except Exception:
        messages.error(request, "Unable to read the uploaded Excel file. Please download the template and try again.")
        return redirect("institute_admin:institute_exam_questions", pk=exam.pk)

    worksheet = workbook.active
    imported_rows = []
    errors = []
    for row_number, row in enumerate(worksheet.iter_rows(min_row=2, values_only=True), start=2):
        values = [normalize_bulk_cell(value) for value in row[:7]]
        values += [""] * (7 - len(values))
        question_text, option_a, option_b, option_c, option_d, correct_answer, marks_value = values

        if not any(values):
            continue

        row_errors = []
        if not question_text:
            row_errors.append("question text is required")
        options = [option_a, option_b, option_c, option_d]
        if any(not option for option in options):
            row_errors.append("all four options are required")
        correct_answer = correct_answer.upper()
        if correct_answer not in BULK_ANSWER_TO_ORDER:
            row_errors.append("correct answer must be A, B, C, or D")
        try:
            marks = int(float(marks_value or 1))
        except (TypeError, ValueError):
            marks = 0
        if marks < 1:
            row_errors.append("marks must be 1 or higher")

        if row_errors:
            errors.append(f"Row {row_number}: {', '.join(row_errors)}.")
            continue

        imported_rows.append(
            {
                "text": question_text,
                "options": options,
                "correct_order": BULK_ANSWER_TO_ORDER[correct_answer],
                "marks": marks,
            }
        )

    if errors:
        messages.error(request, "Bulk import failed. Fix these rows and upload again: " + " ".join(errors[:8]))
        if len(errors) > 8:
            messages.error(request, f"{len(errors) - 8} more row(s) also need correction.")
        return redirect("institute_admin:institute_exam_questions", pk=exam.pk)
    if not imported_rows:
        messages.error(request, "No question rows found in the uploaded template.")
        return redirect("institute_admin:institute_exam_questions", pk=exam.pk)

    start_order = exam.questions.count() + 1
    with transaction.atomic():
        for offset, row in enumerate(imported_rows):
            question = ExamQuestion.objects.create(
                exam=exam,
                text=row["text"],
                marks=row["marks"],
                order=start_order + offset,
            )
            ExamQuestionOption.objects.bulk_create(
                [
                    ExamQuestionOption(
                        question=question,
                        text=option_text,
                        order=option_order,
                        is_correct=option_order == row["correct_order"],
                    )
                    for option_order, option_text in enumerate(row["options"], start=1)
                ]
            )
        sync_exam_total_marks(exam)

    messages.success(request, f"{len(imported_rows)} question(s) imported successfully.")
    return redirect("institute_admin:institute_exam_questions", pk=exam.pk)


@feature_required("exams.submission_view", "exams.submission_edit", "exams.submission_update", "exams.submission_delete", "exams.setup", "exams.publish")
def exam_submissions(request, pk):
    exam = get_object_or_404(institute_exam_queryset(request), pk=pk)
    enrollments = (
        StudentEnrollment.objects.filter(
            batch=exam.batch,
            academic_session__academic_year=exam.academic_year,
            academic_session__status=StudentAcademicSession.Status.ACTIVE,
            status=StudentEnrollment.Status.ACTIVE,
            student__is_active=True,
        )
        .select_related("academic_session", "student", "student__user")
        .order_by("academic_session__admission_number", "student__user__first_name", "student__user__username")
    )
    attempts = list(
        ExamAttempt.objects.filter(exam=exam)
        .select_related("student", "student__user", "academic_session")
        .prefetch_related("uploads")
    )
    attempts_by_session = {attempt.academic_session_id: attempt for attempt in attempts}
    rows = []
    seen_session_ids = set()

    for enrollment in enrollments:
        attempt = attempts_by_session.get(enrollment.academic_session_id)
        seen_session_ids.add(enrollment.academic_session_id)
        rows.append(
            {
                "academic_session": enrollment.academic_session,
                "student": enrollment.student,
                "attempt": attempt,
                "upload_count": len(attempt.uploads.all()) if attempt else 0,
                "status": "Attempted" if attempt and attempt.is_submitted else "In Progress" if attempt else "Not Attempted",
            }
        )

    for attempt in attempts:
        if attempt.academic_session_id in seen_session_ids:
            continue
        rows.append(
            {
                "academic_session": attempt.academic_session,
                "student": attempt.student,
                "attempt": attempt,
                "upload_count": len(attempt.uploads.all()),
                "status": "Attempted" if attempt.is_submitted else "In Progress",
            }
        )

    attempted_count = sum(1 for row in rows if row["attempt"] and row["attempt"].is_submitted)
    in_progress_count = sum(1 for row in rows if row["attempt"] and not row["attempt"].is_submitted)
    not_attempted_count = sum(1 for row in rows if not row["attempt"])
    return render(
        request,
        "exam/institute_exam_submissions.html",
        {
            "exam": exam,
            "rows": rows,
            "total_students": len(rows),
            "attempted_count": attempted_count,
            "in_progress_count": in_progress_count,
            "not_attempted_count": not_attempted_count,
        },
    )


@feature_required("exams.submission_view", "exams.submission_edit", "exams.submission_update", "exams.setup", "exams.marks_entry")
def exam_attempt_manage(request, exam_pk, attempt_pk):
    exam = get_object_or_404(institute_exam_queryset(request), pk=exam_pk)
    attempt = get_object_or_404(
        ExamAttempt.objects.select_related("student", "student__user", "academic_session", "exam")
        .prefetch_related("question_attempts", "uploads", "activities"),
        pk=attempt_pk,
        exam=exam,
    )
    questions = list(exam.questions.prefetch_related("options"))

    if request.method == "POST":
        action = request.POST.get("action", "save_answers")
        required_attempt_feat = (
            ("exams.submission_update", "exams.marks_entry", "exams.setup")
            if action == "force_submit"
            else ("exams.submission_edit", "exams.marks_entry", "exams.setup")
        )
        if not user_has_features(request.user, required_attempt_feat):
            return access_denied_response(request, required_attempt_feat)
        with transaction.atomic():
            for question in questions:
                selected_option = None
                option_id = request.POST.get(f"answer_{question.pk}")
                if option_id:
                    selected_option = question.options.filter(pk=option_id).first()
                ExamQuestionAttempt.objects.update_or_create(
                    attempt=attempt,
                    question=question,
                    defaults={"selected_option": selected_option},
                )
            if action == "force_submit" and not attempt.is_submitted:
                attempt.submitted_at = timezone.now()
                attempt.save(update_fields=["submitted_at"])
            recalculate_exam_attempt(attempt)
        if action == "force_submit":
            messages.success(request, "Attempt answers saved and marked as submitted.")
        else:
            messages.success(request, "Student answers updated and score recalculated.")
        return redirect("institute_admin:institute_exam_attempt_manage", exam_pk=exam.pk, attempt_pk=attempt.pk)

    recalculate_exam_attempt(attempt)
    attempts_by_question = {
        answer.question_id: answer
        for answer in attempt.question_attempts.select_related("selected_option")
    }
    question_rows = [
        {
            "question": question,
            "answer": attempts_by_question.get(question.pk),
            "uploads": [upload for upload in attempt.uploads.all() if upload.question_id == question.pk],
        }
        for question in questions
    ]
    unlinked_uploads = [upload for upload in attempt.uploads.all() if not upload.question_id]
    return render(
        request,
        "exam/institute_exam_attempt_manage.html",
        {
            "exam": exam,
            "attempt": attempt,
            "question_rows": question_rows,
            "unlinked_uploads": unlinked_uploads,
        },
    )


@feature_required("exams.submission_delete", "exams.setup")
@require_POST
def exam_attempt_reset(request, exam_pk, attempt_pk):
    exam = get_object_or_404(institute_exam_queryset(request), pk=exam_pk)
    attempt = get_object_or_404(ExamAttempt.objects.select_related("student"), pk=attempt_pk, exam=exam)
    student_name = attempt.student.user.get_full_name() or attempt.student.user.username
    ExamResult.objects.filter(exam=exam, student=attempt.student).delete()
    attempt.delete()
    messages.success(request, f"Attempt reset for {student_name}. The student can attend this exam again.")
    return redirect("institute_admin:institute_exam_submissions", pk=exam.pk)


@feature_required("exams.exam_publish", "exams.publish", "exams.setup")
@require_POST
def exam_publish(request, pk):
    exam = get_object_or_404(institute_exam_queryset(request), pk=pk)
    if exam.is_published:
        messages.info(request, "Exam is already published to students.")
    else:
        exam.is_published = True
        exam.save(update_fields=["is_published"])
        messages.success(request, "Exam published successfully. Students can now view and attempt this exam.")
    return redirect("institute_admin:institute_exam_submissions", pk=exam.pk)


@feature_required("exams.result_publish", "exams.result_update", "exams.publish")
@require_POST
def exam_toggle_result_publish(request, pk):
    exam = get_object_or_404(institute_exam_queryset(request), pk=pk)
    action = request.POST.get("action")
    if action == "publish" and not user_has_features(request.user, ("exams.result_publish", "exams.publish")):
        return access_denied_response(request, ("exams.result_publish", "exams.publish"))
    if action == "hide" and not user_has_features(request.user, ("exams.result_update", "exams.publish")):
        return access_denied_response(request, ("exams.result_update", "exams.publish"))
    if action == "publish":
        if exam.show_result_after_submit:
            messages.info(request, "Exam results are already published to students.")
        else:
            exam.show_result_after_submit = True
            exam.save(update_fields=["show_result_after_submit"])
            transaction.on_commit(
                lambda exam_id=exam.pk: notify_exam_results_declared(exam_id)
            )
            messages.success(request, "Exam results published successfully. Students can now view their scores.")
    elif action == "hide":
        exam.show_result_after_submit = False
        exam.save(update_fields=["show_result_after_submit"])
        messages.success(request, "Exam results hidden successfully. Students will not see scores until you publish again.")
    else:
        messages.error(request, "Invalid result visibility action.")
    return redirect("institute_admin:institute_exam_submissions", pk=exam.pk)


@feature_required("exams.result_view", "exams.result_publish", "exams.result_update", "exams.publish")
def results(request):
    report = get_exam_result_report(request, paginate=True)
    return render(request, "exam/institute_results.html", report)


def exam_attempt_percentage(attempt):
    if not attempt.total_marks:
        return Decimal("0.00")
    return (attempt.score / attempt.total_marks * Decimal("100")).quantize(Decimal("0.01"))


def ranked_exam_attempts(attempts):
    ranks = {}
    attempts_by_exam = {}
    for attempt in attempts:
        attempts_by_exam.setdefault(attempt.exam_id, []).append(attempt)

    for exam_attempts in attempts_by_exam.values():
        previous_score = None
        current_rank = 0
        for position, attempt in enumerate(
            sorted(exam_attempts, key=lambda item: (-item.score, item.submitted_at, item.pk)),
            start=1,
        ):
            if previous_score is None or attempt.score != previous_score:
                current_rank = position
                previous_score = attempt.score
            ranks[attempt.pk] = current_rank
    return ranks


def get_exam_attempt_percentage_expression():
    return Case(
        When(
            total_marks__gt=0,
            then=ExpressionWrapper(
                F("score") * Value(Decimal("100.00")) / F("total_marks"),
                output_field=DecimalField(max_digits=7, decimal_places=2),
            ),
        ),
        default=Value(Decimal("0.00")),
        output_field=DecimalField(max_digits=7, decimal_places=2),
    )


def get_ranked_exam_attempt_queryset(exams):
    higher_score_count = (
        ExamAttempt.objects.filter(
            exam_id=OuterRef("exam_id"),
            submitted_at__isnull=False,
            score__gt=OuterRef("score"),
        )
        .values("exam_id")
        .annotate(total=Count("pk"))
        .values("total")
    )
    rank_expression = ExpressionWrapper(
        Coalesce(Subquery(higher_score_count, output_field=IntegerField()), Value(0)) + Value(1),
        output_field=IntegerField(),
    )
    return (
        ExamAttempt.objects.filter(exam__in=exams, submitted_at__isnull=False)
        .select_related(
            "exam",
            "exam__batch",
            "exam__course",
            "exam__subject",
            "academic_session",
            "student",
            "student__user",
        )
        .annotate(
            percentage=get_exam_attempt_percentage_expression(),
            rank=rank_expression,
        )
    )


def build_exam_result_rows(attempts):
    rows = []
    for attempt in attempts:
        percentage = getattr(attempt, "percentage", None)
        if percentage is None:
            percentage = exam_attempt_percentage(attempt)
        else:
            percentage = percentage.quantize(Decimal("0.01"))
        student_name = attempt.student.user.get_full_name() or attempt.student.user.username
        rows.append(
            {
                "attempt": attempt,
                "student_name": student_name,
                "percentage": percentage,
                "rank": getattr(attempt, "rank", None),
                "performance": "Passed" if percentage >= Decimal("40") else "Needs improvement",
            }
        )
    return rows


def get_exam_result_report(request, paginate=False):
    institute = get_current_institute(request)
    academic_year = get_current_academic_year(request, institute)
    batches = institute_exam_batches(request).order_by("name")
    exams = Exam.objects.filter(batch__in=batches).select_related(
        "batch",
        "course",
        "subject",
        "academic_year",
    )

    batch_id = request.GET.get("batch", "").strip()
    course_id = request.GET.get("course", "").strip()
    subject_id = request.GET.get("subject", "").strip()
    exam_id = request.GET.get("exam", "").strip()
    student_query = request.GET.get("student", "").strip()
    date_from = parse_date(request.GET.get("date_from", "").strip())
    date_to = parse_date(request.GET.get("date_to", "").strip())
    performance = request.GET.get("performance", "").strip()
    min_percentage = request.GET.get("min_percentage", "").strip()
    max_percentage = request.GET.get("max_percentage", "").strip()

    try:
        minimum = Decimal(min_percentage) if min_percentage else None
    except (ValueError, ArithmeticError):
        minimum = None
    try:
        maximum = Decimal(max_percentage) if max_percentage else None
    except (ValueError, ArithmeticError):
        maximum = None

    attempts = get_ranked_exam_attempt_queryset(exams)
    if batch_id:
        attempts = attempts.filter(exam__batch_id=batch_id)
    if course_id:
        attempts = attempts.filter(exam__course_id=course_id)
    if subject_id:
        attempts = attempts.filter(exam__subject_id=subject_id)
    if exam_id:
        attempts = attempts.filter(exam_id=exam_id)
    if student_query:
        attempts = attempts.filter(
            Q(student__user__first_name__icontains=student_query)
            | Q(student__user__last_name__icontains=student_query)
            | Q(student__user__username__icontains=student_query)
            | Q(academic_session__admission_number__icontains=student_query)
        )
    if date_from:
        attempts = attempts.filter(submitted_at__date__gte=date_from)
    if date_to:
        attempts = attempts.filter(submitted_at__date__lte=date_to)
    if minimum is not None:
        attempts = attempts.filter(percentage__gte=minimum)
    if maximum is not None:
        attempts = attempts.filter(percentage__lte=maximum)
    if performance == "passed":
        attempts = attempts.filter(percentage__gte=Decimal("40"))
    elif performance == "failed":
        attempts = attempts.filter(percentage__lt=Decimal("40"))

    attempts = attempts.order_by("exam__title", "rank", "student__user__first_name", "student__user__username", "pk")
    result_count = attempts.count()
    passed_count = attempts.filter(percentage__gte=Decimal("40")).count()
    aggregates = attempts.aggregate(
        average_percentage=Avg("percentage"),
        highest_percentage=Max("percentage"),
    )

    page_obj = paginator = pagination_query = None
    rows_queryset = attempts
    if paginate:
        page_obj, paginator, pagination_query = paginate_queryset(request, attempts)
        rows_queryset = page_obj.object_list
    rows = build_exam_result_rows(rows_queryset)

    courses = Course.objects.filter(institute=institute, academic_year=academic_year, exams__in=exams).distinct().order_by("name")
    subjects = Subject.objects.filter(institute=institute, academic_year=academic_year, exams__in=exams).distinct().order_by("name")
    filters = {
        "batch": batch_id,
        "course": course_id,
        "subject": subject_id,
        "exam": exam_id,
        "student": student_query,
        "date_from": request.GET.get("date_from", "").strip(),
        "date_to": request.GET.get("date_to", "").strip(),
        "performance": performance,
        "min_percentage": min_percentage,
        "max_percentage": max_percentage,
    }
    filter_labels = exam_result_filter_labels(filters, batches, courses, subjects, exams)

    return {
        "institute": institute,
        "academic_year": academic_year,
        "rows": rows,
        "batches": batches,
        "courses": courses,
        "subjects": subjects,
        "exams": exams.order_by("-exam_date", "title"),
        "filters": filters,
        "filter_labels": filter_labels,
        "result_count": result_count,
        "passed_count": passed_count,
        "needs_improvement_count": result_count - passed_count,
        "average_percentage": (aggregates["average_percentage"] or Decimal("0.00")).quantize(Decimal("0.01")),
        "highest_percentage": (aggregates["highest_percentage"] or Decimal("0.00")).quantize(Decimal("0.01")),
        "page_obj": page_obj,
        "paginator": paginator,
        "pagination_query": pagination_query,
        "pagination_label": "results",
    }


def exam_result_filter_labels(filters, batches, courses, subjects, exams):
    def selected_label(queryset, selected_id, fallback):
        if not selected_id:
            return fallback
        item = queryset.filter(pk=selected_id).first()
        return str(item) if item else fallback

    performance_labels = {
        "passed": "Passed (40% and above)",
        "failed": "Needs improvement (below 40%)",
    }
    return [
        f"Division: {selected_label(batches, filters['batch'], 'All')}",
        f"Class: {selected_label(courses, filters['course'], 'All')}",
        f"Subject: {selected_label(subjects, filters['subject'], 'All')}",
        f"Exam: {selected_label(exams, filters['exam'], 'All')}",
        f"Student: {filters['student'] or 'All'}",
        f"Submitted: {filters['date_from'] or 'Any'} to {filters['date_to'] or 'Any'}",
        f"Percentage: {filters['min_percentage'] or '0'} to {filters['max_percentage'] or '100'}",
        f"Performance: {performance_labels.get(filters['performance'], 'All')}",
    ]


def build_exam_results_excel(report):
    workbook = Workbook()
    sheet = workbook.active
    sheet.title = "Exam Results"
    columns = [
        "Rank", "Exam", "Exam Date", "Student", "Admission No.", "Division",
        "Class", "Subject", "Score", "Total Marks", "Percentage",
        "Correct", "Wrong", "Unattempted", "Performance", "Submitted At",
    ]
    primary, dark, muted, border_color = "7C3AED", "0F172A", "64748B", "CBD5E1"
    thin = Side(style="thin", color=border_color)
    border = Border(left=thin, right=thin, top=thin, bottom=thin)
    center = Alignment(horizontal="center", vertical="center")

    sheet.merge_cells(start_row=1, start_column=1, end_row=1, end_column=len(columns))
    title = sheet.cell(row=1, column=1, value="Exam Results Report")
    title.font = Font(size=18, bold=True, color="FFFFFF")
    title.fill = PatternFill("solid", fgColor=primary)
    title.alignment = center
    sheet.row_dimensions[1].height = 30

    sheet.merge_cells(start_row=2, start_column=1, end_row=2, end_column=len(columns))
    sheet.cell(
        row=2,
        column=1,
        value=(
            f"{report['institute'].name} | Academic Year: {report['academic_year']} | "
            f"Generated {timezone.localtime().strftime('%d-%m-%Y %I:%M %p')}"
        ),
    ).alignment = center

    summary = [
        ("Results", report["result_count"]),
        ("Passed", report["passed_count"]),
        ("Needs Improvement", report["needs_improvement_count"]),
        ("Average", f"{report['average_percentage']}%"),
        ("Highest", f"{report['highest_percentage']}%"),
    ]
    for index, (label, value) in enumerate(summary, start=1):
        sheet.cell(row=4, column=index, value=label).font = Font(bold=True, color=dark)
        sheet.cell(row=4, column=index).fill = PatternFill("solid", fgColor="EDE9FE")
        sheet.cell(row=4, column=index).alignment = center
        sheet.cell(row=5, column=index, value=value).font = Font(size=13, bold=True, color=dark)
        sheet.cell(row=5, column=index).alignment = center

    sheet.merge_cells(start_row=7, start_column=1, end_row=7, end_column=len(columns))
    sheet.cell(row=7, column=1, value="Filters: " + " | ".join(report["filter_labels"])).font = Font(italic=True, color=muted)

    header_row = 9
    for index, label in enumerate(columns, start=1):
        cell = sheet.cell(row=header_row, column=index, value=label)
        cell.fill = PatternFill("solid", fgColor=dark)
        cell.font = Font(bold=True, color="FFFFFF")
        cell.alignment = center
        cell.border = border

    for row_index, row in enumerate(report["rows"], start=header_row + 1):
        attempt = row["attempt"]
        values = [
            row["rank"],
            attempt.exam.title,
            attempt.exam.exam_date.strftime("%d-%m-%Y"),
            row["student_name"],
            attempt.academic_session.admission_number,
            attempt.exam.batch.name,
            attempt.exam.course.name if attempt.exam.course else "",
            attempt.exam.subject.name if attempt.exam.subject else "",
            float(attempt.score),
            float(attempt.total_marks),
            float(row["percentage"]),
            attempt.correct_count,
            attempt.wrong_count,
            attempt.unattempted_count,
            row["performance"],
            timezone.localtime(attempt.submitted_at).strftime("%d-%m-%Y %I:%M %p"),
        ]
        for col_index, value in enumerate(values, start=1):
            cell = sheet.cell(row=row_index, column=col_index, value=value)
            cell.border = border
            cell.alignment = center
            if col_index == 15:
                cell.fill = PatternFill(
                    "solid",
                    fgColor="DCFCE7" if row["performance"] == "Passed" else "FEE2E2",
                )
                cell.font = Font(bold=True, color=dark)

    widths = [8, 28, 13, 25, 18, 20, 20, 20, 11, 12, 12, 10, 10, 13, 20, 22]
    for index, width in enumerate(widths, start=1):
        sheet.column_dimensions[get_column_letter(index)].width = width
    sheet.freeze_panes = "A10"
    sheet.auto_filter.ref = f"A9:P{max(10, header_row + len(report['rows']))}"

    buffer = BytesIO()
    workbook.save(buffer)
    buffer.seek(0)
    return buffer.getvalue()


def build_exam_results_pdf(report):
    width, height = 842, 595
    rows_per_page = 16
    chunks = [
        report["rows"][index:index + rows_per_page]
        for index in range(0, len(report["rows"]), rows_per_page)
    ] or [[]]
    pages = []
    headers = ["Rank", "Exam", "Student", "Adm No", "Division", "Score", "%", "C", "W", "U", "Status"]
    widths = [34, 112, 132, 86, 92, 60, 44, 28, 28, 28, 92]

    for page_number, chunk in enumerate(chunks, start=1):
        stream = pdf_rect(0, 545, width, 50, "0.486 0.227 0.929")
        stream += pdf_text(30, 570, "Exam Results Report", 18, "F2", "1 1 1")
        stream += pdf_text(
            30,
            552,
            f"{report['institute'].name} | Academic Year: {report['academic_year']} | Generated {timezone.localtime().strftime('%d-%m-%Y %I:%M %p')}",
            8,
            "F1",
            "1 1 1",
        )
        stream += pdf_text(730, 552, f"Page {page_number}/{len(chunks)}", 8, "F1", "1 1 1")

        summary = [
            ("Results", report["result_count"]),
            ("Passed", report["passed_count"]),
            ("Needs Improvement", report["needs_improvement_count"]),
            ("Average", f"{report['average_percentage']}%"),
            ("Highest", f"{report['highest_percentage']}%"),
        ]
        x = 30
        for label, value in summary:
            stream += pdf_rect(x, 502, 145, 31, "0.95 0.94 1")
            stream += pdf_text(x + 7, 520, label, 7, "F1", "0.39 0.45 0.55")
            stream += pdf_text(x + 7, 507, value, 11, "F2", "0.06 0.09 0.16")
            x += 155

        filter_text = " | ".join(report["filter_labels"])
        stream += pdf_text(30, 481, f"Filters: {filter_text[:145]}", 7, "F1", "0.39 0.45 0.55")
        start_x, y = 30, 452
        stream += pdf_rect(start_x, y - 6, sum(widths), 22, "0.06 0.09 0.16")
        x = start_x
        for header, col_width in zip(headers, widths):
            stream += pdf_text(x + 3, y, header, 7, "F2", "1 1 1")
            x += col_width
        y -= 24

        for row in chunk:
            attempt = row["attempt"]
            stream += pdf_rect(start_x, y - 5, sum(widths), 20, "0.98 0.99 1")
            values = [
                row["rank"],
                attempt.exam.title[:17],
                row["student_name"][:20],
                attempt.academic_session.admission_number[:13],
                attempt.exam.batch.name[:14],
                f"{attempt.score}/{attempt.total_marks}",
                row["percentage"],
                attempt.correct_count,
                attempt.wrong_count,
                attempt.unattempted_count,
                row["performance"][:15],
            ]
            x = start_x
            for value, col_width in zip(values, widths):
                stream += pdf_text(x + 3, y, value, 6.5, "F1", "0.06 0.09 0.16")
                x += col_width
            y -= 21

        stream += pdf_text(30, 28, "C = Correct | W = Wrong | U = Unattempted | Rank is within each exam", 8, "F1", "0.39 0.45 0.55")
        pages.append(stream)
    return build_pdf_document(pages, width=width, height=height)


@feature_required("reports.results_export", "reports.export", "exams.result_view", "exams.publish")
def results_export(request):
    report = get_exam_result_report(request)
    file_format = request.GET.get("format", "excel").strip().lower()
    stamp = timezone.localtime().strftime("%Y%m%d_%H%M")
    if file_format == "pdf":
        response = HttpResponse(build_exam_results_pdf(report), content_type="application/pdf")
        extension = "pdf"
    else:
        response = HttpResponse(
            build_exam_results_excel(report),
            content_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        )
        extension = "xlsx"
    response["Content-Disposition"] = f'attachment; filename="exam_results_report_{stamp}.{extension}"'
    return response


@feature_required("exams.class_test_view", "exams.class_test_create", "exams.class_test_edit", "exams.class_test_marks", "exams.setup", "exams.marks_entry")
def institute_class_tests(request):
    from teacher.class_test_views import class_test_list_view

    return class_test_list_view(
        request,
        batches_fn=institute_exam_batches,
        selected_year_fn=get_current_academic_year,
        portal="institute_admin",
    )


@feature_required("exams.class_test_view", "exams.class_test_create", "exams.class_test_marks", "exams.setup", "exams.marks_entry")
def institute_class_test_students_lookup(request):
    from teacher.class_test_views import class_test_students_lookup_view

    return class_test_students_lookup_view(request, batches_fn=institute_exam_batches)


@feature_required("exams.class_test_create", "exams.setup", "exams.marks_entry")
def institute_class_test_create(request):
    from teacher.class_test_views import class_test_create_view

    return class_test_create_view(
        request,
        batches_fn=institute_exam_batches,
        selected_year_fn=get_current_academic_year,
        portal="institute_admin",
    )


@feature_required("exams.class_test_edit", "exams.class_test_update", "exams.setup", "exams.marks_entry")
def institute_class_test_update(request, pk):
    from teacher.class_test_views import class_test_update_view

    return class_test_update_view(
        request,
        pk,
        batches_fn=institute_exam_batches,
        portal="institute_admin",
    )


@feature_required("exams.class_test_delete", "exams.setup", "exams.marks_entry")
@require_POST
def institute_class_test_delete(request, pk):
    from teacher.class_test_views import class_test_delete_view

    return class_test_delete_view(
        request,
        pk,
        batches_fn=institute_exam_batches,
        portal="institute_admin",
    )


@feature_required("exams.class_test_marks", "exams.class_test_update", "exams.setup", "exams.marks_entry")
def institute_class_test_marks(request, pk):
    from teacher.class_test_views import class_test_marks_view

    return class_test_marks_view(
        request,
        pk,
        batches_fn=institute_exam_batches,
        portal="institute_admin",
    )


@feature_required("exams.class_test_export", "exams.setup", "exams.marks_entry")
def institute_class_test_export(request, pk):
    from teacher.class_test_views import class_test_export_view

    return class_test_export_view(request, pk, batches_fn=institute_exam_batches)


@feature_required("students.health_view", "students.health_create", "students.health_edit", "students.health_update", "students.health_delete", "students.health_export", "students.health_manage")
def student_health_records(request):
    from permissions import user_has_features
    from student_parent.health_views import health_record_list_view

    return health_record_list_view(
        request,
        batches_fn=institute_exam_batches,
        selected_year_fn=get_current_academic_year,
        portal="institute_admin",
        can_manage=user_has_features(request.user, ("students.health_create", "students.health_edit", "students.health_update", "students.health_manage")),
    )


@feature_required("students.health_create", "students.health_edit", "students.health_update", "students.health_manage")
def student_health_students_lookup(request):
    from student_parent.health_views import health_students_lookup_view

    return health_students_lookup_view(
        request,
        batches_fn=institute_exam_batches,
        portal="institute_admin",
    )


@feature_required("students.health_create", "students.health_manage")
def student_health_create(request):
    from student_parent.health_views import health_sheet_create_view

    return health_sheet_create_view(
        request,
        batches_fn=institute_exam_batches,
        selected_year_fn=get_current_academic_year,
        portal="institute_admin",
    )


@feature_required("students.health_create", "students.health_update", "students.health_manage")
def student_health_bulk_entry(request):
    return redirect("institute_admin:student_health_create")


@feature_required("students.health_edit", "students.health_update", "students.health_manage")
def student_health_edit(request, pk):
    from student_parent.health_views import health_sheet_update_view

    return health_sheet_update_view(
        request,
        pk,
        batches_fn=institute_exam_batches,
        selected_year_fn=get_current_academic_year,
        portal="institute_admin",
    )


@feature_required("students.health_delete", "students.health_manage")
@require_POST
def student_health_delete(request, pk):
    from student_parent.health_views import health_sheet_delete_view

    return health_sheet_delete_view(
        request,
        pk,
        batches_fn=institute_exam_batches,
        portal="institute_admin",
    )


@feature_required("students.health_export", "students.health_view", "students.health_manage")
def student_health_sheet_export(request, pk):
    from student_parent.health_views import health_sheet_export_view

    return health_sheet_export_view(request, pk, batches_fn=institute_exam_batches)


@feature_required("students.health_create", "students.health_edit", "students.health_update", "students.health_manage")
def student_health_update(request, pk):
    from student_parent.health_views import health_record_student_update_view

    return health_record_student_update_view(
        request,
        pk,
        batches_fn=institute_exam_batches,
        selected_year_fn=get_current_academic_year,
        portal="institute_admin",
    )

from .rbac_views import (  # noqa: E402,F401
    role_audit_log_list,
    role_create,
    role_delete,
    role_list,
    role_quick_create,
    role_toggle_status,
    role_update,
    user_create,
    user_delete,
    user_list,
    user_permissions_view,
    user_toggle_status,
    user_update,
)
