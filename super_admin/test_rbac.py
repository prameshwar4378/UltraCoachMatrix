import json
from datetime import date, timedelta
from decimal import Decimal

from django.contrib.auth.models import User
from django.core.exceptions import PermissionDenied, ValidationError
from django.core.management import call_command
from django.http import HttpResponse
from django.test import RequestFactory, TestCase
from django.urls import reverse
from django.utils import timezone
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
    build_matrix_module_groups,
    get_teaching_faculty_profiles,
    get_teaching_faculty_users,
    master_admin_required,
    user_active_feature_set,
    user_has_features,
    user_has_institute_panel_access,
    user_has_teacher_app_access,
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

    def test_module_action_matrix_and_teacher_app_access(self):
        groups = build_matrix_module_groups()
        module_ids = {
            mod["id"]: {action["action"]: action["key"] for action in mod["actions"]}
            for group in groups
            for mod in group["modules"]
        }
        self.assertIn("homework", module_ids)
        self.assertEqual(
            {"view", "create", "edit", "update", "delete"}.issubset(
                set(module_ids["homework"].keys())
            ),
            True,
        )
        self.assertIn("online_exams", module_ids)
        self.assertIn("publish", module_ids["online_exams"])
        self.assertIn("class_tests", module_ids)
        self.assertIn("student_profile_sections", module_ids)
        self.assertIn("teacher_app_flags", module_ids)

        # Granting only create implies view, but must never grant edit/update/delete.
        limited_role = save_dynamic_role(
            institute=self.institute,
            actor=self.master_user,
            name="Homework Creator",
            features=["academics.teacher_app_access", "academics.homework_create"],
        )
        custom_staff, _, _ = self._make_staff_user(
            "hw_creator",
            role=UserProfile.Role.INSTITUTE_ADMIN,
            custom_role=limited_role,
            override=False,
        )
        self.assertTrue(user_has_teacher_app_access(custom_staff))
        self.assertTrue(user_has_features(custom_staff, ("academics.homework_view",)))
        self.assertTrue(user_has_features(custom_staff, ("academics.homework_create",)))
        self.assertFalse(user_has_features(custom_staff, ("academics.homework_edit",)))
        self.assertFalse(user_has_features(custom_staff, ("academics.homework_delete",)))

        # Disabling teacher_app_access blocks Teacher App access even for TEACHER role.
        blocked_teacher_role = save_dynamic_role(
            institute=self.institute,
            actor=self.master_user,
            name="Web Only Teacher",
            features=["academics.is_teacher", "academics.attendance_view"],
        )
        web_only_teacher, _, _ = self._make_staff_user(
            "web_only_teacher",
            role=UserProfile.Role.TEACHER,
            custom_role=blocked_teacher_role,
            override=False,
        )
        self.assertFalse(user_has_teacher_app_access(web_only_teacher))

        # Matrix UI pages render modular toggle cards cleanly.
        self.client.force_login(self.master_user)
        role_form_resp = self.client.get(reverse("institute_admin:role_create"))
        self.assertEqual(role_form_resp.status_code, 200)
        self.assertContains(role_form_resp, 'data-action="create"')
        self.assertContains(role_form_resp, "ucmPermViewOnlyBtn")
        self.assertContains(role_form_resp, "academics.teacher_app_access")

    def test_granular_subadmin_user_and_role_controls_and_report_isolation(self):
        # 1. Sub-admin with ONLY granular admin.users_* / admin.roles_* (no legacy admin.users / admin.roles)
        # can inspect and manage non-master staff & roles holding a subset of their permissions.
        sub_role = save_dynamic_role(
            institute=self.institute,
            actor=self.master_user,
            name="Granular Ops Admin",
            features=[
                "admin.users_view",
                "admin.users_create",
                "admin.users_edit",
                "admin.users_update",
                "admin.roles_view",
                "admin.roles_create",
                "admin.roles_edit",
                "academics.homework_view",
            ],
        )
        sub_admin, sub_prof, _ = self._make_staff_user(
            "sub_granular",
            role=UserProfile.Role.INSTITUTE_ADMIN,
            custom_role=sub_role,
            override=False,
        )
        hw_role = save_dynamic_role(
            institute=self.institute,
            actor=self.master_user,
            name="HW Viewer Only",
            features=["academics.homework_view"],
        )
        target_user, target_prof, _ = self._make_staff_user(
            "target_hw_staff",
            role=UserProfile.Role.INSTITUTE_ADMIN,
            custom_role=hw_role,
            override=False,
        )
        from permissions.service import can_actor_manage_target_user
        self.assertFalse(can_actor_manage_target_user(sub_admin, self.master_user))
        self.client.force_login(sub_admin)

        list_resp = self.client.get(reverse("institute_admin:user_list"))
        self.assertEqual(list_resp.status_code, 200)
        self.assertContains(list_resp, f"data-url=\"{reverse('institute_admin:user_update', args=[target_prof.pk])}\"")
        self.assertContains(list_resp, f"data-toggle-url=\"{reverse('institute_admin:user_toggle_status', args=[target_prof.pk])}\"")

        roles_resp = self.client.get(f"{reverse('institute_admin:user_list')}?tab=roles")
        self.assertEqual(roles_resp.status_code, 200)
        self.assertContains(roles_resp, f"data-url=\"{reverse('institute_admin:role_create')}?clone={hw_role.pk}\"")
        self.assertContains(roles_resp, f"data-url=\"{reverse('institute_admin:role_update', args=[hw_role.pk])}\"")

        edit_get = self.client.get(reverse("institute_admin:user_update", args=[target_prof.pk]))
        self.assertEqual(edit_get.status_code, 200)
        self.assertContains(edit_get, "Dynamic Role Template")

        toggle_resp = self.client.post(reverse("institute_admin:user_toggle_status", args=[target_prof.pk]))
        self.assertEqual(toggle_resp.status_code, 302)
        target_user.refresh_from_db()
        self.assertFalse(target_user.is_active)

        # 2. View-only sub-admin sees read views, has edit/toggle/delete buttons hidden, and gets 403 on writes.
        ro_role = save_dynamic_role(
            institute=self.institute,
            actor=self.master_user,
            name="Directory Auditor",
            features=["admin.users_view", "admin.roles_view", "academics.homework_view"],
        )
        ro_admin, _, _ = self._make_staff_user(
            "ro_auditor",
            role=UserProfile.Role.INSTITUTE_ADMIN,
            custom_role=ro_role,
            override=False,
        )
        self.client.force_login(ro_admin)
        ro_users = self.client.get(reverse("institute_admin:user_list"))
        self.assertEqual(ro_users.status_code, 200)
        self.assertNotContains(ro_users, 'data-modal-title="Edit Access"')
        self.assertNotContains(ro_users, 'data-toggle-url=')

        ro_roles = self.client.get(f"{reverse('institute_admin:user_list')}?tab=roles")
        self.assertEqual(ro_roles.status_code, 200)
        self.assertContains(ro_roles, "View Only")
        self.assertNotContains(ro_roles, 'title="Edit Features"')
        self.assertNotContains(ro_roles, 'title="Clone Role"')

        self.assertEqual(
            self.client.post(reverse("institute_admin:user_toggle_status", args=[target_prof.pk])).status_code,
            403,
        )
        self.assertEqual(
            self.client.get(reverse("institute_admin:role_update", args=[hw_role.pk])).status_code,
            403,
        )

        # 3. Checking teacher report exports must NOT imply reports.view (Finance Reports).
        att_export_role = save_dynamic_role(
            institute=self.institute,
            actor=self.master_user,
            name="Teacher Export Only",
            features=["academics.teacher_app_access", "reports.attendance_export"],
        )
        export_user, _, _ = self._make_staff_user(
            "att_exp_only",
            role=UserProfile.Role.INSTITUTE_ADMIN,
            custom_role=att_export_role,
            override=False,
        )
        self.assertFalse(user_has_features(export_user, ("reports.view",)))
        self.client.force_login(export_user)
        self.assertEqual(self.client.get(reverse("institute_admin:reports_dashboard")).status_code, 403)

        # 4. Active UI keys (reports.view, fees.collect, fees.cancel_refund) remain selectable in Matrix
        # and reports.view must NEVER escalate to reports.export or teacher exports.
        from permissions import expand_for_matrix_selection

        selected = expand_for_matrix_selection(["reports.view", "fees.collect", "fees.cancel_refund"])
        self.assertEqual(selected, {"reports.view", "fees.view", "fees.collect", "fees.cancel_refund"})
        self.assertFalse(user_has_features(
            self._make_staff_user(
                "reports_viewer_strict",
                granted_features=["reports.view"],
                override=True,
            )[0],
            ("reports.export", "reports.attendance_export", "reports.results_export"),
        ))

    def test_p0_report_exports_teacher_report_cards_and_mobile_revocation(self):
        from report_card.models import ReportCardTeacherSubjectAllocation
        from report_card.services import add_assessment_subject, create_assessment, open_marks_entry
        from super_admin.mobile_auth import create_access_token, create_refresh_token

        # 1. Admin Report Views enforce reports.export for all ?export= downloads.
        view_only_reports, _, _ = self._make_staff_user(
            "reports_view_only",
            granted_features=["reports.view"],
            override=True,
        )
        self.client.force_login(view_only_reports)
        for url_name in (
            "institute_admin:profit_loss_report",
            "institute_admin:fee_collection_report",
            "institute_admin:student_admission_report",
            "institute_admin:inactive_students_report",
        ):
            view_resp = self.client.get(reverse(url_name))
            self.assertEqual(view_resp.status_code, 200, url_name)
            self.assertNotContains(view_resp, "Export Excel")
            self.assertNotContains(view_resp, "Export CSV")
            self.assertEqual(self.client.get(f"{reverse(url_name)}?export=excel").status_code, 403)
            self.assertEqual(self.client.get(f"{reverse(url_name)}?export=xlsx").status_code, 403)

        self.assertEqual(
            self.client.get(f"{reverse('institute_admin:fee_collection_report')}?export=collections").status_code,
            403,
        )
        self.assertEqual(
            self.client.get(f"{reverse('institute_admin:fee_collection_report')}?export=all_batch_details").status_code,
            403,
        )
        self.assertEqual(
            self.client.get(f"{reverse('institute_admin:student_admission_report')}?export=csv").status_code,
            403,
        )
        self.assertEqual(
            self.client.get(f"{reverse('institute_admin:inactive_students_report')}?export=csv").status_code,
            403,
        )

        # Granting reports.export allows downloads and renders export actions.
        exporter_user, _, _ = self._make_staff_user(
            "reports_exporter",
            granted_features=["reports.view", "reports.export"],
            override=True,
        )
        self.client.force_login(exporter_user)
        pl_ok = self.client.get(f"{reverse('institute_admin:profit_loss_report')}?export=excel")
        self.assertEqual(pl_ok.status_code, 200)
        self.assertIn("attachment;", pl_ok.get("Content-Disposition", ""))
        adm_ok = self.client.get(f"{reverse('institute_admin:student_admission_report')}?export=csv")
        self.assertEqual(adm_ok.status_code, 200)
        self.assertIn("attachment;", adm_ok.get("Content-Disposition", ""))

        # 2. Teacher Web Report Card views enforce exams.report_card_view / exams.report_card_marks.
        assessment = create_assessment(
            institute=self.institute,
            academic_year=self.year,
            batch=self.batch,
            title="Midterm RBAC",
            created_by=self.master_user,
        )
        assessment_subject = add_assessment_subject(
            assessment,
            subject=self.subject,
            max_marks=Decimal("100"),
            passing_marks=Decimal("35"),
            weightage=Decimal("100"),
            actor=self.master_user,
        )
        open_marks_entry(assessment, actor=self.master_user)

        teacher_no_rc, _, no_rc_access = self._make_staff_user(
            "teacher_no_rc",
            role=UserProfile.Role.TEACHER,
            granted_features=["academics.is_teacher", "academics.teacher_app_access", "academics.attendance_view"],
            override=True,
        )
        ReportCardTeacherSubjectAllocation.objects.create(
            institute=self.institute,
            academic_year=self.year,
            batch=self.batch,
            subject=self.subject,
            teacher=teacher_no_rc,
        )
        self.client.force_login(teacher_no_rc)
        self.assertEqual(self.client.get(reverse("report_card:assessment_list")).status_code, 403)
        self.assertEqual(self.client.get(reverse("report_card:assessment_detail", args=[assessment.pk])).status_code, 403)
        self.assertEqual(self.client.get(reverse("report_card:assessment_structure", args=[assessment.pk])).status_code, 403)
        self.assertEqual(self.client.get(reverse("report_card:completion_summary", args=[assessment.pk])).status_code, 403)
        self.assertEqual(
            self.client.get(reverse("report_card:marks_entry", args=[assessment.pk, assessment_subject.pk])).status_code,
            403,
        )
        self.assertEqual(
            self.client.get(reverse("report_card:marks_entry_template", args=[assessment.pk, assessment_subject.pk])).status_code,
            403,
        )

        # Granting only report_card_view opens read views cleanly while keeping marks entry & template 403.
        no_rc_access.granted_features = ["academics.is_teacher", "academics.teacher_app_access", "exams.report_card_view"]
        no_rc_access.save(update_fields=["granted_features"])
        teacher_no_rc = User.objects.get(pk=teacher_no_rc.pk)
        self.client.force_login(teacher_no_rc)
        self.assertEqual(self.client.get(reverse("report_card:assessment_list")).status_code, 200)
        summary_ok = self.client.get(reverse("report_card:completion_summary", args=[assessment.pk]))
        self.assertEqual(summary_ok.status_code, 200)
        self.assertContains(summary_ok, "View Only")
        self.assertEqual(
            self.client.get(reverse("report_card:marks_entry", args=[assessment.pk, assessment_subject.pk])).status_code,
            403,
        )
        self.assertEqual(
            self.client.get(reverse("report_card:marks_entry_template", args=[assessment.pk, assessment_subject.pk])).status_code,
            403,
        )
        self.assertEqual(
            self.client.post(reverse("report_card:marks_entry_import", args=[assessment.pk, assessment_subject.pk])).status_code,
            403,
        )

        # 3. Mobile API returns explicit revocation/permission codes & blocks Teacher refresh when revoked.
        self.client.logout()
        access_token = create_access_token(teacher_no_rc)
        refresh_token = create_refresh_token(teacher_no_rc)

        # Feature denied while teacher_app_access is active returns code="permission_denied".
        feat_denied = self.client.get(
            "/api/mobile/teacher/assignments/",
            headers={"Authorization": f"Bearer {access_token}"},
        )
        self.assertEqual(feat_denied.status_code, 403)
        self.assertEqual(feat_denied.json()["code"], "permission_denied")

        # Revoking teacher_app_access mid-session returns code="teacher_app_access_revoked" and revokes refresh.
        no_rc_access.granted_features = ["academics.is_teacher", "academics.attendance_view"]
        no_rc_access.save(update_fields=["granted_features"])
        app_denied = self.client.get(
            "/api/mobile/teacher/dashboard/",
            headers={"Authorization": f"Bearer {access_token}"},
        )
        self.assertEqual(app_denied.status_code, 403)
        self.assertEqual(app_denied.json()["code"], "teacher_app_access_revoked")

        refresh_denied = self.client.post(
            reverse("mobile_token_refresh"),
            data=json.dumps({"refresh": refresh_token, "app": "teacher"}),
            content_type="application/json",
        )
        self.assertEqual(refresh_denied.status_code, 403)
        self.assertEqual(refresh_denied.json()["code"], "teacher_app_access_revoked")
        # Revoked refresh token cannot be reused.
        refresh_again = self.client.post(
            reverse("mobile_token_refresh"),
            data=json.dumps({"refresh": refresh_token}),
            content_type="application/json",
        )
        self.assertEqual(refresh_again.status_code, 401)

    def test_p1_web_template_guards_custom_role_routing_and_starter_teacher(self):
        from institute_admin.forms import TeacherForm
        from super_admin.models import Institute
        from super_admin.role_redirects import role_redirect_url
        from teacher.models import Exam, ExamAttempt

        # 1. teacher_list.html hides New Teacher, Edit, and Delete buttons for view-only sub-admins.
        hr_viewer, _, _ = self._make_staff_user(
            "teacher_list_viewer",
            role=UserProfile.Role.INSTITUTE_ADMIN,
            granted_features=["admin.users_view", "academics.classes_view"],
            override=True,
        )
        self.client.force_login(hr_viewer)
        teacher_list_resp = self.client.get(reverse("institute_admin:teacher_list"))
        self.assertEqual(teacher_list_resp.status_code, 200)
        self.assertNotContains(teacher_list_resp, "New Teacher")
        self.assertNotContains(teacher_list_resp, 'data-modal-title="Edit Teacher"')

        # 2. Custom-role teaching user without TEACHER enum or Institute Panel features
        # redirects to teacher:dashboard and is allowed through @teacher_required Web views.
        junior_teacher_role = save_dynamic_role(
            institute=self.institute,
            actor=self.master_user,
            name="Custom Junior Faculty",
            features=[
                "academics.is_teacher",
                "academics.teacher_app_access",
                "academics.attendance_view",
                "academics.homework_view",
                "exams.exam_view",
                "exams.result_view",
                "exams.class_test_view",
                "exams.submission_view",
            ],
        )
        custom_faculty, _, _ = self._make_staff_user(
            "custom_junior_faculty",
            role=UserProfile.Role.INSTITUTE_ADMIN,
            custom_role=junior_teacher_role,
            override=False,
        )
        self.batch.teachers.add(custom_faculty)
        self.assertEqual(str(role_redirect_url(custom_faculty)), reverse("teacher:dashboard"))

        exam = Exam.objects.create(
            academic_year=self.year,
            batch=self.batch,
            course=self.course,
            title="P1 Web Exam",
            exam_date=timezone.localdate(),
            is_published=False,
        )
        student_user = User.objects.create_user(username="p1_stu", password="Password123!")
        UserProfile.objects.create(
            user=student_user,
            institute=self.institute,
            role=UserProfile.Role.STUDENT_PARENT,
        )

        stu_profile = StudentProfile.objects.create(
            institute=self.institute,
            academic_year=self.year,
            user=student_user,
            admission_number="P1S1",
        )
        stu_session = StudentAcademicSession.objects.create(
            institute=self.institute,
            student=stu_profile,
            academic_year=self.year,
            admission_number="P1S1",
        )
        attempt = ExamAttempt.objects.create(
            exam=exam,
            academic_session=stu_session,
            student=stu_profile,
            started_at=timezone.now(),
        )

        # 3. Teacher Web templates hide restricted sidebar links and write/export buttons.
        self.client.force_login(custom_faculty)
        dash_resp = self.client.get(reverse("teacher:dashboard"))
        self.assertEqual(dash_resp.status_code, 200)
        self.assertContains(dash_resp, reverse("teacher:attendance"))
        self.assertNotContains(dash_resp, reverse("teacher:notices"))
        self.assertNotContains(dash_resp, reverse("teacher:health_records"))
        self.assertNotContains(dash_resp, reverse("report_card:assessment_list"))
        self.assertNotContains(dash_resp, reverse("teacher:homework_create"))

        att_resp = self.client.get(f"{reverse('teacher:attendance')}?batch={self.batch.pk}")
        self.assertEqual(att_resp.status_code, 200)
        self.assertNotContains(att_resp, "Export Records")
        self.assertNotContains(att_resp, "Save Attendance")
        self.assertNotContains(att_resp, "All Present")

        hw_resp = self.client.get(reverse("teacher:homework"))
        self.assertEqual(hw_resp.status_code, 200)
        self.assertNotContains(hw_resp, "New Homework")

        exams_resp = self.client.get(reverse("teacher:exams"))
        self.assertEqual(exams_resp.status_code, 200)
        self.assertNotContains(exams_resp, "New Exam")

        q_resp = self.client.get(reverse("teacher:exam_questions", args=[exam.pk]))
        self.assertEqual(q_resp.status_code, 200)
        self.assertNotContains(q_resp, "Add Question")
        self.assertNotContains(q_resp, "Import Bulk Questions")

        sub_resp = self.client.get(reverse("teacher:exam_submissions", args=[exam.pk]))
        self.assertEqual(sub_resp.status_code, 200)
        self.assertNotContains(sub_resp, "Publish Exam")
        self.assertNotContains(sub_resp, reverse("teacher:exam_toggle_result_publish", args=[exam.pk]))
        self.assertNotContains(sub_resp, reverse("teacher:exam_attempt_reset", args=[exam.pk, attempt.pk]))

        attempt_resp = self.client.get(reverse("teacher:exam_attempt_manage", args=[exam.pk, attempt.pk]))
        self.assertEqual(attempt_resp.status_code, 200)
        self.assertNotContains(attempt_resp, "Save &amp; Force Submit")
        self.assertNotContains(attempt_resp, "Save Answer Changes")
        self.assertNotContains(attempt_resp, "Reset Attempt and Allow Re-attend")

        results_resp = self.client.get(reverse("teacher:results"))
        self.assertEqual(results_resp.status_code, 200)
        self.assertNotContains(results_resp, reverse("teacher:results_export"))

        ct_resp = self.client.get(reverse("teacher:class_tests"))
        self.assertEqual(ct_resp.status_code, 200)
        self.assertNotContains(ct_resp, "New Class Test")
        self.assertNotContains(ct_resp, "?export=pdf")
        self.assertNotContains(ct_resp, "?export=excel")

        # 4. TeacherForm.save initializes starter roles on a fresh institute and links starter Teacher role.
        fresh_inst = Institute.objects.create(
            name="Fresh Starter Academy",
            code="fresh-starter-01",
            institute_type=Institute.InstituteType.SCHOOL,
        )
        form = TeacherForm(
            data={
                "first_name": "Meera",
                "last_name": "Kulkarni",
                "username": "meera_fresh_teacher",
                "password": "Password123!",
                "confirm_password": "Password123!",
                "email": "meera@fresh.test",
                "phone": "9999911111",
                "teacher_type": "FULL_TIME",
                "specialization": "Science",
                "max_classes_per_day": 5,
                "max_classes_per_week": 25,
                "is_active": True,
            },
            institute=fresh_inst,
        )
        self.assertTrue(form.is_valid(), form.errors)
        teacher_profile = form.save()
        access_profile = UserAccessProfile.objects.get(user=teacher_profile.user)
        self.assertIsNotNone(access_profile.custom_role)
        self.assertEqual(access_profile.custom_role.name, "Teacher")
        self.assertFalse(access_profile.override_role_features)
        self.assertTrue(user_has_teacher_app_access(teacher_profile.user))
        self.assertTrue(user_is_teaching_faculty(teacher_profile.user))
        self.assertTrue(user_has_features(teacher_profile.user, ("exams.class_test_export", "academics.homework_create")))

    def test_dynamic_role_templates_table_renders_high_contrast_badges_and_action_buttons(self):
        self.client.force_login(self.master_user)

        roles_resp = self.client.get(f"{reverse('institute_admin:user_list')}?tab=roles")
        self.assertEqual(roles_resp.status_code, 200)
        self.assertContains(roles_resp, 'class="rbac-feature-summary"')
        self.assertContains(roles_resp, 'class="rbac-feature-count')
        self.assertContains(roles_resp, 'class="rbac-feature-chips"')
        self.assertContains(roles_resp, 'class="rbac-feature-chip"')
        self.assertContains(roles_resp, 'class="rbac-action-group"')
        self.assertContains(roles_resp, 'class="rbac-action-btn is-clone"')
        self.assertContains(roles_resp, 'class="rbac-action-btn is-edit"')
        self.assertContains(roles_resp, 'class="rbac-action-btn is-icon-only is-delete"')
        self.assertContains(roles_resp, 'class="bi bi-files"')
        self.assertContains(roles_resp, ".table-modern { margin: 0; width: 100%; min-width: 100%; }")
        self.assertNotContains(roles_resp, ".role-col-actions { width: 1%")
        self.assertNotContains(roles_resp, "bg-primary-subtle")
        self.assertNotContains(roles_resp, "text-primary-emphasis")
        self.assertNotContains(roles_resp, "bi-copy")

        role_list_resp = self.client.get(reverse("institute_admin:role_list"))
        self.assertEqual(role_list_resp.status_code, 200)
        self.assertContains(role_list_resp, 'class="rbac-role-pill is-count"')
        self.assertContains(role_list_resp, 'class="rbac-action-group"')
        self.assertNotContains(role_list_resp, "bg-primary-subtle")
        self.assertNotContains(role_list_resp, "bg-success-subtle")

    def test_rbac_audit_hardening_guards(self):
        from student_parent.health_views import _is_teacher_locked_user as health_teacher_locked
        from super_admin.mobile_auth import create_access_token
        from teacher.class_test_views import _is_teacher_locked_user as class_test_teacher_locked
        from teacher.models import Exam, ExamAttempt
        from permissions.service import delete_dynamic_role, toggle_dynamic_role_status

        # 1. academic_session_settings: classes_view cannot save/toggle/delete, can set_current
        class_viewer, _, _ = self._make_staff_user(
            "class_viewer_only",
            granted_features=["academics.classes_view"],
            override=True,
        )
        self.client.force_login(class_viewer)
        sess_url = reverse("institute_admin:academic_session_settings")
        self.assertEqual(self.client.get(sess_url).status_code, 200)
        self.assertEqual(
            self.client.post(sess_url, {"action": "save", "name": "2027-28", "start_date": "2027-04-01", "end_date": "2028-03-31"}).status_code,
            403,
        )
        self.assertEqual(
            self.client.post(sess_url, {"action": "save", "session_id": str(self.year.pk), "name": "Hacked"}).status_code,
            403,
        )
        self.assertEqual(
            self.client.post(sess_url, {"action": "toggle_active", "session_id": str(self.year.pk)}).status_code,
            403,
        )
        self.assertEqual(
            self.client.post(sess_url, {"action": "delete", "session_id": str(self.year.pk)}).status_code,
            403,
        )
        self.assertEqual(
            self.client.post(sess_url, {"action": "set_current", "session_id": str(self.year.pk)}).status_code,
            302,
        )

        # 2. exam_attempt_manage & exam_toggle_result_publish enforce write/publish/hide granularity
        student_user = User.objects.create_user(username="stud_audit", password="Password123!")
        UserProfile.objects.create(user=student_user, institute=self.institute, role=UserProfile.Role.STUDENT_PARENT)
        student = StudentProfile.objects.create(
            user=student_user,
            institute=self.institute,
            admission_number="AUD-001",
            is_active=True,
        )
        student_session = StudentAcademicSession.objects.create(
            student=student,
            institute=self.institute,
            academic_year=self.year,
            admission_number="AUD-001",
            status=StudentAcademicSession.Status.ACTIVE,
        )
        exam = Exam.objects.create(
            academic_year=self.year,
            batch=self.batch,
            course=self.course,
            subject=self.subject,
            title="Audit Exam",
            exam_date=date.today(),
            duration_minutes=30,
            total_marks=10,
            created_by=self.master_user,
            is_published=True,
        )
        attempt = ExamAttempt.objects.create(
            exam=exam,
            student=student,
            academic_session=student_session,
        )
        sub_viewer, _, _ = self._make_staff_user(
            "sub_viewer_only",
            granted_features=["exams.submission_view"],
            override=True,
        )
        self.client.force_login(sub_viewer)
        attempt_url = reverse("institute_admin:institute_exam_attempt_manage", args=[exam.pk, attempt.pk])
        self.assertEqual(self.client.get(attempt_url).status_code, 200)
        self.assertEqual(self.client.post(attempt_url, {"action": "save_answers"}).status_code, 403)
        self.assertEqual(self.client.post(attempt_url, {"action": "force_submit"}).status_code, 403)

        pub_only, _, _ = self._make_staff_user(
            "res_pub_only",
            granted_features=["exams.result_publish"],
            override=True,
        )
        self.client.force_login(pub_only)
        vis_url = reverse("institute_admin:institute_exam_toggle_result_publish", args=[exam.pk])
        self.assertEqual(self.client.post(vis_url, {"action": "hide"}).status_code, 403)
        self.assertEqual(self.client.post(vis_url, {"action": "publish"}).status_code, 302)

        upd_only, _, _ = self._make_staff_user(
            "res_upd_only",
            granted_features=["exams.result_update"],
            override=True,
        )
        self.client.force_login(upd_only)
        self.assertEqual(self.client.post(vis_url, {"action": "publish"}).status_code, 403)
        self.assertEqual(self.client.post(vis_url, {"action": "hide"}).status_code, 302)

        # 3. api_v1 dashboard_summary blocks STUDENT_PARENT & allows authorized staff
        self.client.logout()
        stud_token = create_access_token(student_user)
        self.assertEqual(
            self.client.get("/api/v1/dashboard/summary/", HTTP_AUTHORIZATION=f"Bearer {stud_token}").status_code,
            403,
        )
        master_token = create_access_token(self.master_user)
        self.assertEqual(
            self.client.get("/api/v1/dashboard/summary/", HTTP_AUTHORIZATION=f"Bearer {master_token}").status_code,
            200,
        )

        # 4. student_parent mobile homework endpoint blocks non-student staff without student/teaching perms
        fee_only, _, _ = self._make_staff_user(
            "fee_only_mobile",
            granted_features=["fees.view"],
            override=True,
        )
        fee_token = create_access_token(fee_only)
        self.assertEqual(
            self.client.get(f"/api/mobile/homework/?student_id={student.pk}", HTTP_AUTHORIZATION=f"Bearer {fee_token}").status_code,
            403,
        )
        self.assertEqual(
            self.client.get(f"/api/mobile/homework/?student_id={student.pk}", HTTP_AUTHORIZATION=f"Bearer {master_token}").status_code,
            200,
        )

        # 5. Teaching faculty with extra institute permissions is teacher-locked; Master Admin is not
        hybrid_teacher, _, _ = self._make_staff_user(
            "hybrid_teacher_audit",
            role=UserProfile.Role.INSTITUTE_ADMIN,
            granted_features=["academics.is_teacher", "academics.classes_view", "students.health_view"],
            override=True,
        )
        self.assertTrue(class_test_teacher_locked(hybrid_teacher, portal="institute"))
        self.assertTrue(health_teacher_locked(hybrid_teacher, portal="institute"))
        self.assertFalse(class_test_teacher_locked(self.master_user, portal="institute"))
        self.assertFalse(health_teacher_locked(self.master_user, portal="institute"))

        # 6. Revoked teacher (UserAccessProfile exists with empty features) is blocked from /teacher/
        revoked_teacher, _, _ = self._make_staff_user(
            "revoked_teacher_audit",
            role=UserProfile.Role.TEACHER,
            granted_features=[],
            override=True,
        )
        self.client.force_login(revoked_teacher)
        resp_teacher = self.client.get(reverse("teacher:dashboard"), follow=False)
        self.assertEqual(resp_teacher.status_code, 403)

        # 7. Service-layer write guards reject view-only actors
        user_viewer, _, _ = self._make_staff_user(
            "user_viewer_audit",
            granted_features=["admin.users_view"],
            override=True,
        )
        target_staff, _, _ = self._make_staff_user(
            "target_staff_audit",
            granted_features=["students.view"],
            override=True,
        )
        with self.assertRaises(PermissionDenied):
            save_user_access_profile(
                institute=self.institute,
                target_user=target_staff,
                actor=user_viewer,
                granted_features=[],
            )
        with self.assertRaises(PermissionDenied):
            toggle_user_active_status(
                institute=self.institute,
                target_user=target_staff,
                actor=user_viewer,
            )

        role_viewer, _, _ = self._make_staff_user(
            "role_viewer_audit",
            granted_features=["admin.roles_view"],
            override=True,
        )
        sample_role = save_dynamic_role(
            institute=self.institute,
            actor=self.master_user,
            name="Audit Sample Role",
            features=[],
        )
        with self.assertRaises(PermissionDenied):
            toggle_dynamic_role_status(role=sample_role, actor=role_viewer)
        with self.assertRaises(PermissionDenied):
            delete_dynamic_role(role=sample_role, actor=role_viewer)




