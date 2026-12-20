import json
from datetime import date, timedelta
from decimal import Decimal

from django.contrib.auth.models import User
from django.core.exceptions import PermissionDenied, ValidationError
from django.core.management import call_command
from django.http import HttpResponse
from django.test import RequestFactory, TestCase
from django.urls import reverse
from django.views import View

from accountant.models import Expense, FeeCategory
from institute_admin.forms import BatchForm, DynamicRoleForm, InstituteUserForm
from institute_admin.models import AcademicYear, Batch, Course, Subject
from permissions import (
    ALL_FEATURE_KEYS,
    FEATURE_GROUPS,
    FEATURE_LABELS,
    FeatureRequiredMixin,
    STARTER_ROLE_DEFINITIONS,
    get_teaching_faculty_profiles,
    get_teaching_faculty_users,
    master_admin_required,
    user_active_feature_set,
    user_has_features,
    user_has_institute_panel_access,
    user_is_full_admin,
    user_is_teaching_faculty,
    user_role_display,
)
from permissions.service import (
    backfill_institute_rbac,
    delete_dynamic_role,
    save_dynamic_role,
    save_user_access_profile,
    toggle_user_active_status,
)
from report_card.forms import ReportCardTeacherSubjectAllocationForm
from student_parent.models import StudentAcademicSession, StudentProfile

from .models import (
    DynamicRole,
    Institute,
    InstituteSubscription,
    RoleAuditLog,
    UserAccessProfile,
    UserProfile,
)


class _SampleCBV(FeatureRequiredMixin, View):
    required_features = ("fees.collect",)

    def get(self, request, *args, **kwargs):
        return HttpResponse("ok-cbv")


class _MasterOnlyCBV(FeatureRequiredMixin, View):
    master_admin_only = True

    def get(self, request, *args, **kwargs):
        return HttpResponse("ok-master-cbv")


@master_admin_required
def _sample_master_only_view(request):
    return HttpResponse("ok-master-fn")


class DynamicRBACTests(TestCase):
    def setUp(self):
        self.institute = Institute.objects.create(
            name="Springfield High",
            code="springfield-high",
            institute_type=Institute.InstituteType.SCHOOL,
            status=Institute.Status.ACTIVE,
        )
        self.other_institute = Institute.objects.create(
            name="Riverdale High",
            code="riverdale-high",
            institute_type=Institute.InstituteType.SCHOOL,
            status=Institute.Status.ACTIVE,
        )
        InstituteSubscription.objects.create(
            institute=self.institute,
            plan=InstituteSubscription.Plan.PREMIUM,
            starts_on=date.today() - timedelta(days=5),
            ends_on=date.today() + timedelta(days=360),
        )
        InstituteSubscription.objects.create(
            institute=self.other_institute,
            plan=InstituteSubscription.Plan.PREMIUM,
            starts_on=date.today() - timedelta(days=5),
            ends_on=date.today() + timedelta(days=360),
        )
        self.year = AcademicYear.objects.create(
            institute=self.institute,
            name="2026-27",
            start_date=date(2026, 4, 1),
            end_date=date(2027, 3, 31),
            is_active=True,
        )
        self.course = Course.objects.create(
            institute=self.institute,
            academic_year=self.year,
            name="Grade 10",
            fee_amount=Decimal("10000.00"),
            is_active=True,
        )
        self.subject = Subject.objects.create(
            institute=self.institute,
            academic_year=self.year,
            name="Mathematics",
            is_active=True,
        )
        self.batch = Batch.objects.create(
            institute=self.institute,
            academic_year=self.year,
            name="Division A",
            is_active=True,
        )
        self.batch.courses.add(self.course)

        # Primary Master Admin (without academics.is_teacher)
        self.master_user = User.objects.create_user(
            username="master_admin",
            password="Password123!",
            first_name="Principal",
            last_name="One",
        )
        self.master_profile = UserProfile.objects.create(
            user=self.master_user,
            institute=self.institute,
            role=UserProfile.Role.INSTITUTE_ADMIN,
        )
        self.master_access = UserAccessProfile.objects.create(
            user=self.master_user,
            is_master_admin=True,
            job_title="Principal",
            granted_features=[],
        )

        # Superuser
        self.superuser = User.objects.create_superuser(
            username="platform_super",
            email="super@ucm.test",
            password="Password123!",
        )

        self.factory = RequestFactory()

    def _make_staff_user(self, username, *, role=UserProfile.Role.INSTITUTE_ADMIN, custom_role=None, granted_features=None, override=False, is_master_admin=False, job_title=""):
        user = User.objects.create_user(
            username=username,
            password="Password123!",
            first_name=username.replace("_", " ").title(),
        )
        profile = UserProfile.objects.create(
            user=user,
            institute=self.institute,
            role=role,
        )
        access = UserAccessProfile.objects.create(
            user=user,
            is_master_admin=is_master_admin,
            custom_role=custom_role,
            override_role_features=override,
            granted_features=list(granted_features or []),
            job_title=job_title,
        )
        return user, profile, access

    def test_registry_consistency_and_sync_command_idempotence(self):
        self.assertGreater(len(FEATURE_GROUPS), 0)
        self.assertEqual(len(ALL_FEATURE_KEYS), len(set(ALL_FEATURE_KEYS)))
        self.assertEqual(set(ALL_FEATURE_KEYS), set(FEATURE_LABELS.keys()))
        for definition in STARTER_ROLE_DEFINITIONS:
            self.assertTrue(set(definition["features"]).issubset(set(ALL_FEATURE_KEYS)))

        first = backfill_institute_rbac(self.institute)
        self.assertEqual(first["roles_created"], len(STARTER_ROLE_DEFINITIONS))

        # Running management command a second time must be idempotent
        call_command("sync_dynamic_roles")
        second = backfill_institute_rbac(self.institute)
        self.assertEqual(second["roles_created"], 0)
        self.assertEqual(second["users_linked"], 0)

    def test_legacy_backward_compatibility_and_zero_lockout(self):
        legacy_admin = User.objects.create_user(username="legacy_admin", password="Password123!")
        UserProfile.objects.create(
            user=legacy_admin,
            institute=self.institute,
            role=UserProfile.Role.INSTITUTE_ADMIN,
        )
        legacy_acc = User.objects.create_user(username="legacy_acc", password="Password123!")
        UserProfile.objects.create(
            user=legacy_acc,
            institute=self.institute,
            role=UserProfile.Role.ACCOUNTANT,
        )
        legacy_teacher = User.objects.create_user(username="legacy_teacher", password="Password123!")
        UserProfile.objects.create(
            user=legacy_teacher,
            institute=self.institute,
            role=UserProfile.Role.TEACHER,
        )

        # Superuser & legacy admin without UserAccessProfile keep full access
        self.assertTrue(user_is_full_admin(self.superuser))
        self.assertTrue(user_is_full_admin(legacy_admin))
        self.assertEqual(user_active_feature_set(legacy_admin), set(ALL_FEATURE_KEYS))
        self.assertTrue(user_has_features(legacy_admin, ("admin.users", "fees.cancel_refund", "exams.setup")))
        self.assertFalse(user_is_teaching_faculty(legacy_admin))

        # Legacy accountant resolves limited fee/student access, never cancel/admin
        self.assertFalse(user_is_full_admin(legacy_acc))
        self.assertTrue(user_has_institute_panel_access(legacy_acc))
        self.assertTrue(user_has_features(legacy_acc, ("fees.collect", "fees.view")))
        self.assertFalse(user_has_features(legacy_acc, ("fees.cancel_refund",)))
        self.assertFalse(user_has_features(legacy_acc, ("admin.users",)))

        # Legacy teacher stays teaching faculty without institute admin panel access (HTTP 403 on institute routes)
        self.assertTrue(user_is_teaching_faculty(legacy_teacher))
        self.assertFalse(user_has_institute_panel_access(legacy_teacher))
        self.client.force_login(legacy_teacher)
        self.assertEqual(self.client.get(reverse("institute_admin:attendance_list")).status_code, 403)
        self.assertEqual(self.client.get(reverse("report_card_admin:assessment_list")).status_code, 403)

        # Inactive user resolves zero access
        legacy_admin.is_active = False
        legacy_admin.save(update_fields=["is_active"])
        self.assertFalse(user_is_full_admin(legacy_admin))
        self.assertEqual(user_active_feature_set(legacy_admin), set())

    def test_dynamic_role_live_inheritance_smart_override_clone_and_safe_delete(self):
        fee_role = save_dynamic_role(
            institute=self.institute,
            actor=self.master_user,
            name="Fee Clerk",
            description="Handles counters and ledgers",
            features=["students.view", "fees.view", "fees.collect"],
        )
        clerk, clerk_profile, clerk_access = self._make_staff_user(
            "fee_clerk_1",
            custom_role=fee_role,
            override=False,
            job_title="Junior Clerk",
        )
        self.assertTrue(user_has_features(clerk, ("fees.collect",)))
        self.assertFalse(user_has_features(clerk, ("fees.concession",)))

        # Editing DynamicRole automatically updates all non-overridden inheriting users
        save_dynamic_role(
            institute=self.institute,
            actor=self.master_user,
            role=fee_role,
            name="Fee Clerk",
            features=["students.view", "fees.view", "fees.collect", "fees.concession"],
        )
        clerk = User.objects.get(pk=clerk.pk)
        self.assertTrue(user_has_features(clerk, ("fees.concession",)))

        # Smart Auto-Override: submitting differing features while custom_role is set marks override=True
        save_user_access_profile(
            institute=self.institute,
            target_user=clerk,
            actor=self.master_user,
            is_master_admin=False,
            custom_role=fee_role,
            granted_features=["students.view", "fees.view"],  # removed fees.collect/concession
            job_title="Read-Only Clerk",
        )
        clerk_access.refresh_from_db()
        clerk = User.objects.get(pk=clerk.pk)
        self.assertTrue(clerk_access.override_role_features)
        self.assertFalse(user_has_features(clerk, ("fees.collect",)))

        # Re-saving identical role features resets override_role_features=False (inherits again)
        save_user_access_profile(
            institute=self.institute,
            target_user=clerk,
            actor=self.master_user,
            is_master_admin=False,
            custom_role=fee_role,
            granted_features=["students.view", "fees.view", "fees.collect", "fees.concession"],
        )
        clerk_access.refresh_from_db()
        self.assertFalse(clerk_access.override_role_features)

        # Clone via HTTP GET/POST
        self.client.force_login(self.master_user)
        clone_resp = self.client.post(
            f"{reverse('institute_admin:role_create')}?clone={fee_role.pk}",
            {
                "name": "Senior Fee Clerk",
                "description": "Cloned template",
                "clone_from_id": str(fee_role.pk),
                "features": ["students.view", "fees.view", "fees.collect"],
                "is_active": "on",
            },
        )
        self.assertEqual(clone_resp.status_code, 200)
        cloned = DynamicRole.objects.get(institute=self.institute, name="Senior Fee Clerk")
        self.assertTrue(RoleAuditLog.objects.filter(institute=self.institute, action=RoleAuditLog.Action.ROLE_CLONED, role=cloned).exists())

        # Quick role create AJAX
        quick_resp = self.client.post(
            reverse("institute_admin:role_quick_create"),
            {
                "name": "Front Desk Quick",
                "description": "Quick modal role",
                "features": ["operations.front_office_view", "operations.front_office_manage"],
            },
        )
        self.assertEqual(quick_resp.status_code, 200)
        quick_json = json.loads(quick_resp.content)
        self.assertTrue(quick_json["ok"])
        self.assertEqual(quick_json["role"]["name"], "Front Desk Quick")

        # Safe role deletion: detaches users (custom_role=NULL) without deleting the user
        del_resp = self.client.post(reverse("institute_admin:role_delete", args=[fee_role.pk]))
        self.assertEqual(del_resp.status_code, 302)
        self.assertFalse(DynamicRole.objects.filter(pk=fee_role.pk).exists())
        clerk_access.refresh_from_db()
        self.assertIsNone(clerk_access.custom_role)
        self.assertTrue(User.objects.filter(pk=clerk.pk).exists())
        self.assertTrue(RoleAuditLog.objects.filter(institute=self.institute, action=RoleAuditLog.Action.ROLE_DELETED).exists())

    def test_route_403_enforcement_decorators_and_cbv_mixin(self):
        viewer, _, _ = self._make_staff_user(
            "student_viewer",
            granted_features=["students.view", "academics.attendance_view"],
            override=True,
        )
        self.client.force_login(viewer)

        # Permitted routes return 200
        self.assertEqual(self.client.get(reverse("institute_admin:student_list")).status_code, 200)
        att_get = self.client.get(reverse("institute_admin:attendance_list"))
        self.assertEqual(att_get.status_code, 200)
        self.assertNotContains(att_get, '<div class="save-bar">')
        self.assertNotContains(att_get, "All Present")

        # Disallowed routes return HTTP 403
        self.assertEqual(self.client.get(reverse("institute_admin:student_create")).status_code, 403)
        self.assertEqual(self.client.get(reverse("institute_admin:student_promote")).status_code, 403)
        self.assertEqual(self.client.get(reverse("institute_admin:fee_category_list")).status_code, 403)
        self.assertEqual(self.client.get(reverse("institute_admin:user_list")).status_code, 403)
        self.assertEqual(self.client.get(reverse("report_card_admin:assessment_list")).status_code, 403)
        # POST to attendance_list requires academics.attendance_mark
        self.assertEqual(
            self.client.post(
                reverse("institute_admin:attendance_list"),
                {"batch": self.batch.pk, "date": date.today().isoformat()},
            ).status_code,
            403,
        )

        # With attendance_mark, POST is allowed and Save button renders
        marker, _, _ = self._make_staff_user(
            "att_marker",
            granted_features=["academics.attendance_view", "academics.attendance_mark"],
            override=True,
        )
        self.client.force_login(marker)
        att_marker_get = self.client.get(
            f"{reverse('institute_admin:attendance_list')}?batch={self.batch.pk}"
        )
        self.assertEqual(att_marker_get.status_code, 200)
        att_marker_post = self.client.post(
            reverse("institute_admin:attendance_list"),
            {"batch": self.batch.pk, "date": date.today().isoformat()},
        )
        self.assertIn(att_marker_post.status_code, (200, 302))

        # CBV FeatureRequiredMixin & @master_admin_required
        req = self.factory.get("/cbv-test/")
        req.user = viewer
        self.assertEqual(_SampleCBV.as_view()(req).status_code, 403)
        self.assertEqual(_MasterOnlyCBV.as_view()(req).status_code, 403)
        self.assertEqual(_sample_master_only_view(req).status_code, 403)

        collector, _, _ = self._make_staff_user("fee_collector", granted_features=["fees.collect"], override=True)
        req.user = collector
        self.assertEqual(_SampleCBV.as_view()(req).status_code, 200)
        self.assertEqual(_MasterOnlyCBV.as_view()(req).status_code, 403)
        self.assertEqual(_sample_master_only_view(req).status_code, 403)

        req.user = self.master_user
        self.assertEqual(_MasterOnlyCBV.as_view()(req).status_code, 200)
        self.assertEqual(_sample_master_only_view(req).status_code, 200)

    def test_anti_privilege_escalation_blocks_master_access_and_unheld_features(self):
        sub_admin, _, _ = self._make_staff_user(
            "sub_user_mgr",
            granted_features=["admin.users", "admin.roles", "students.view", "students.manage"],
            override=True,
            job_title="HR Manager",
        )
        self.client.force_login(sub_admin)

        # Sub-admin cannot see Master Admin in User list
        list_resp = self.client.get(reverse("institute_admin:user_list"))
        self.assertEqual(list_resp.status_code, 200)
        self.assertNotContains(list_resp, f"@{self.master_user.username}")

        # Sub-admin receives 403 when attempting to view/edit/toggle/delete Master Admin
        self.assertEqual(
            self.client.get(reverse("institute_admin:user_update", args=[self.master_profile.pk])).status_code,
            403,
        )
        self.assertEqual(
            self.client.get(reverse("institute_admin:user_permissions_view", args=[self.master_profile.pk])).status_code,
            403,
        )
        self.assertEqual(
            self.client.post(reverse("institute_admin:user_toggle_status", args=[self.master_profile.pk])).status_code,
            403,
        )
        self.assertEqual(
            self.client.post(reverse("institute_admin:user_delete", args=[self.master_profile.pk])).status_code,
            403,
        )

        # Sub-admin cannot grant is_master_admin or features outside their own active set
        form = InstituteUserForm(
            data={
                "first_name": "Attempted",
                "last_name": "Escalate",
                "username": "escalate_test",
                "password": "Password123!",
                "confirm_password": "Password123!",
                "is_master_admin": True,
                "granted_features": ["students.view", "fees.cancel_refund"],
                "is_active": True,
            },
            institute=self.institute,
            actor=sub_admin,
        )
        self.assertFalse(form.is_valid())

        # Service layer also strips unheld features and forces is_master_admin=False even if called directly
        created_user = User.objects.create_user(username="service_check", password="Password123!")
        save_user_access_profile(
            institute=self.institute,
            target_user=created_user,
            actor=sub_admin,
            is_master_admin=True,  # must be forced False
            granted_features=["students.view", "fees.cancel_refund", "exams.setup"],
        )
        created_user = User.objects.get(pk=created_user.pk)
        self.assertFalse(user_is_full_admin(created_user))
        self.assertTrue(user_has_features(created_user, ("students.view",)))
        self.assertFalse(user_has_features(created_user, ("fees.cancel_refund",)))
        self.assertFalse(user_has_features(created_user, ("exams.setup",)))

        # Sub-admin also cannot create or edit DynamicRole containing unheld permissions
        with self.assertRaises(ValidationError):
            save_dynamic_role(
                institute=self.institute,
                actor=sub_admin,
                name="Illegal Role",
                features=["students.view", "fees.cancel_refund"],
            )
        restricted_role = save_dynamic_role(
            institute=self.institute,
            actor=self.master_user,
            name="Finance Admin Role",
            features=["fees.view", "fees.cancel_refund"],
        )
        with self.assertRaises(PermissionDenied):
            save_dynamic_role(
                institute=self.institute,
                actor=sub_admin,
                role=restricted_role,
                name="Finance Admin Role",
                features=["students.view"],
            )

    def test_last_master_admin_self_deactivation_and_historical_delete_protection(self):
        # Cannot deactivate self
        with self.assertRaises(ValidationError):
            toggle_user_active_status(
                institute=self.institute,
                target_user=self.master_user,
                actor=self.master_user,
            )

        # Second active Master Admin attempts to deactivate last remaining Master Admin? First verify 1 active Master Admin protection
        second_admin = User.objects.create_superuser(username="platform_helper", password="Password123!")
        with self.assertRaises(ValidationError):
            toggle_user_active_status(
                institute=self.institute,
                target_user=self.master_user,
                actor=second_admin,
            )
        self.master_user.refresh_from_db()
        self.assertTrue(self.master_user.is_active)

        # Once a second active Master Admin exists in the institute, first can be deactivated
        _, second_prof, _ = self._make_staff_user("master_two", is_master_admin=True)
        toggle_user_active_status(
            institute=self.institute,
            target_user=second_prof.user,
            actor=self.master_user,
        )
        second_prof.user.refresh_from_db()
        self.assertFalse(second_prof.user.is_active)
        self.assertTrue(
            RoleAuditLog.objects.filter(
                institute=self.institute,
                target_user=second_prof.user,
                action=RoleAuditLog.Action.USER_STATUS_TOGGLED,
            ).exists()
        )

        # Historical-records protection blocks deletion of staff user who recorded an Expense
        expense_clerk, expense_prof, _ = self._make_staff_user(
            "expense_clerk",
            granted_features=["fees.collect"],
            override=True,
        )
        Expense.objects.create(
            institute=self.institute,
            academic_year=self.year,
            title="Chalk Boxes",
            amount=Decimal("250.00"),
            spent_on=date.today(),
            recorded_by=expense_clerk,
        )
        self.client.force_login(self.master_user)
        del_resp = self.client.post(reverse("institute_admin:user_delete", args=[expense_prof.pk]))
        self.assertEqual(del_resp.status_code, 302)
        self.assertTrue(User.objects.filter(pk=expense_clerk.pk).exists())

        # Deactivate works cleanly instead
        toggle_resp = self.client.post(reverse("institute_admin:user_toggle_status", args=[expense_prof.pk]))
        self.assertEqual(toggle_resp.status_code, 302)
        expense_clerk.refresh_from_db()
        self.assertFalse(expense_clerk.is_active)

    def test_teaching_faculty_isolation_for_master_admins_and_custom_staff(self):
        teacher_role = save_dynamic_role(
            institute=self.institute,
            actor=self.master_user,
            name="Faculty Role",
            features=["academics.is_teacher"],
        )
        faculty_user, _, _ = self._make_staff_user(
            "math_teacher",
            role=UserProfile.Role.INSTITUTE_ADMIN,
            custom_role=teacher_role,
            override=False,
        )
        non_teacher_clerk, _, _ = self._make_staff_user(
            "desk_clerk",
            granted_features=["students.view", "operations.front_office_manage"],
            override=True,
        )

        # Master Admin WITHOUT academics.is_teacher must NEVER appear in faculty lists
        self.assertFalse(user_is_teaching_faculty(self.master_user))
        self.assertTrue(user_is_teaching_faculty(faculty_user))
        self.assertFalse(user_is_teaching_faculty(non_teacher_clerk))

        batch_form = BatchForm(institute=self.institute, academic_year=self.year)
        teacher_user_ids = set(batch_form.fields["teachers"].queryset.values_list("user_id", flat=True))
        self.assertIn(faculty_user.pk, teacher_user_ids)
        self.assertNotIn(self.master_user.pk, teacher_user_ids)
        self.assertNotIn(non_teacher_clerk.pk, teacher_user_ids)

        rc_form = ReportCardTeacherSubjectAllocationForm(institute=self.institute, academic_year=self.year)
        rc_user_ids = set(rc_form.fields["teacher"].queryset.values_list("id", flat=True))
        self.assertIn(faculty_user.pk, rc_user_ids)
        self.assertNotIn(self.master_user.pk, rc_user_ids)
        self.assertNotIn(non_teacher_clerk.pk, rc_user_ids)

        # Explicitly granting academics.is_teacher to Master Admin adds them cleanly
        save_user_access_profile(
            institute=self.institute,
            target_user=self.master_user,
            actor=self.master_user,
            is_master_admin=True,
            granted_features=["academics.is_teacher"],
            job_title="Principal & Math Teacher",
        )
        self.master_user = User.objects.get(pk=self.master_user.pk)
        self.assertTrue(user_is_teaching_faculty(self.master_user))
        faculty_ids_after = set(get_teaching_faculty_users(self.institute).values_list("id", flat=True))
        self.assertIn(self.master_user.pk, faculty_ids_after)
        self.assertEqual(user_role_display(self.master_user), "Principal & Math Teacher")

    def test_sidebar_and_ui_button_visibility_guards(self):
        student_user = User.objects.create_user(username="stud_101", password="Password123!")
        UserProfile.objects.create(user=student_user, institute=self.institute, role=UserProfile.Role.STUDENT_PARENT)
        student = StudentProfile.objects.create(
            user=student_user,
            institute=self.institute,
            admission_number="ADM-101",
            is_active=True,
        )
        StudentAcademicSession.objects.create(
            student=student,
            institute=self.institute,
            academic_year=self.year,
            admission_number="ADM-101",
            status=StudentAcademicSession.Status.ACTIVE,
        )

        # Read-only student + attendance viewer (no fees, no students.manage, no admin)
        limited_user, _, _ = self._make_staff_user(
            "limited_observer",
            granted_features=["students.view", "academics.attendance_view"],
            override=True,
            job_title="Observer",
        )
        self.client.force_login(limited_user)

        list_resp = self.client.get(reverse("institute_admin:student_list"))
        self.assertEqual(list_resp.status_code, 200)
        # Dynamic sidebar keeps Students & Attendance, hides Fee Categories / All Users & Roles / Report Card Generator
        self.assertContains(list_resp, 'data-nav-title="Students"')
        self.assertContains(list_resp, "Attendance")
        self.assertNotContains(list_resp, "Fee Categories")
        self.assertNotContains(list_resp, "All Users &amp; Roles")
        self.assertNotContains(list_resp, "All Users & Roles")
        self.assertNotContains(list_resp, "Report Card Generator")
        # Student list action buttons hidden when lacking students.manage / students.promotion
        self.assertNotContains(list_resp, 'data-modal-title="Create Student"')
        self.assertNotContains(list_resp, reverse("institute_admin:student_promote"))
        self.assertNotContains(list_resp, 'id="studentFeeSummary"')

        # Student dashboard hides fee & document & edit actions
        dash_resp = self.client.get(reverse("institute_admin:student_dashboard", args=[student.pk]))
        self.assertEqual(dash_resp.status_code, 200)
        self.assertNotContains(dash_resp, reverse("institute_admin:student_receive_fee", args=[student.pk]))
        self.assertNotContains(dash_resp, reverse("institute_admin:student_add_fee", args=[student.pk]))
        self.assertNotContains(dash_resp, reverse("institute_admin:student_tc_generate", args=[student.pk]))
        self.assertNotContains(dash_resp, reverse("institute_admin:student_bonafide_generate", args=[student.pk]))

        # Enrollment form locks discount input cleanly when lacking fees.concession
        admissions_clerk, _, _ = self._make_staff_user(
            "adm_no_concession",
            granted_features=["students.view", "students.manage", "fees.view", "fees.collect"],
            override=True,
        )
        self.client.force_login(admissions_clerk)
        enroll_resp = self.client.get(reverse("institute_admin:enrollment_create"))
        self.assertEqual(enroll_resp.status_code, 200)
        self.assertContains(enroll_resp, "data-ucm-concession-locked")
