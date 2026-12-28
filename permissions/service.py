"""RBAC service layer: DynamicRole CRUD, UserAccessProfile updates, anti-escalation, and audit logging."""

from django.core.exceptions import PermissionDenied, ValidationError
from django.db import transaction

from super_admin.models import DynamicRole, RoleAuditLog, UserAccessProfile, UserProfile
from teacher.models import TeacherProfile

from .registry import (
    ALL_FEATURE_KEYS,
    INSTITUTE_PANEL_FEATURE_KEYS,
    LEGACY_ACCOUNTANT_FEATURES,
    LEGACY_TEACHER_FEATURES,
    STARTER_ROLE_DEFINITIONS,
    TEACHER_PORTAL_OPTIONAL_FEATURES,
    expand_for_matrix_selection,
    expand_implied_features,
    normalize_feature_list,
)
from .resolvers import (
    get_user_access_profile,
    get_user_profile,
    user_active_feature_set,
    user_effective_feature_set,
    user_has_features,
    user_is_full_admin,
    user_is_teaching_faculty,
)


def extract_client_ip(request):
    if not request:
        return None
    forwarded = request.META.get("HTTP_X_FORWARDED_FOR", "")
    if forwarded:
        return forwarded.split(",")[0].strip() or None
    return request.META.get("REMOTE_ADDR") or None


def log_role_audit(
    *,
    institute,
    actor,
    action,
    summary,
    target_user=None,
    role=None,
    details=None,
    request=None,
):
    return RoleAuditLog.objects.create(
        institute=institute,
        actor=actor if actor and getattr(actor, "is_authenticated", False) else None,
        target_user=target_user,
        role=role,
        action=action,
        summary=(summary or "")[:255],
        details=details or {},
        ip_address=extract_client_ip(request),
    )


def ensure_starter_roles_for_institute(institute, *, only_if_empty=True):
    """Idempotently create default DynamicRole templates for an institute."""
    if not institute:
        return []
    if only_if_empty and DynamicRole.objects.filter(institute=institute).exists():
        return []

    created_roles = []
    for item in STARTER_ROLE_DEFINITIONS:
        role = DynamicRole.objects.filter(institute=institute, name__iexact=item["name"]).first()
        if not role:
            role = DynamicRole.objects.create(
                institute=institute,
                name=item["name"],
                description=item["description"],
                features=normalize_feature_list(item["features"]),
                is_active=True,
            )
            created_roles.append(role)
    return created_roles


def backfill_institute_rbac(institute, *, DynamicRoleModel=DynamicRole, UserAccessProfileModel=UserAccessProfile, UserProfileModel=UserProfile):
    """Idempotently create starter roles and UserAccessProfile rows for legacy users of an institute."""
    if not institute:
        return {"roles_created": 0, "users_linked": 0}

    roles_created = 0
    role_by_name = {}
    for item in STARTER_ROLE_DEFINITIONS:
        existing = DynamicRoleModel.objects.filter(institute=institute, name__iexact=item["name"]).first()
        if not existing:
            existing = DynamicRoleModel.objects.create(
                institute=institute,
                name=item["name"],
                description=item["description"],
                features=normalize_feature_list(item["features"]),
                is_active=True,
            )
            roles_created += 1
        role_by_name[item["name"]] = existing

    users_linked = 0
    staff_profiles = (
        UserProfileModel.objects.filter(
            institute=institute,
            role__in=[
                UserProfile.Role.INSTITUTE_ADMIN,
                UserProfile.Role.TEACHER,
                UserProfile.Role.ACCOUNTANT,
            ],
        )
        .select_related("user")
    )
    for prof in staff_profiles:
        if UserAccessProfileModel.objects.filter(user_id=prof.user_id).exists():
            continue
        if prof.role == UserProfile.Role.INSTITUTE_ADMIN:
            UserAccessProfileModel.objects.create(
                user_id=prof.user_id,
                is_master_admin=True,
                custom_role=None,
                override_role_features=False,
                granted_features=[],
                job_title="Institute Admin",
            )
        elif prof.role == UserProfile.Role.TEACHER:
            UserAccessProfileModel.objects.create(
                user_id=prof.user_id,
                is_master_admin=False,
                custom_role=role_by_name.get("Teacher"),
                override_role_features=False,
                granted_features=[],
                job_title="Teacher",
            )
        elif prof.role == UserProfile.Role.ACCOUNTANT:
            UserAccessProfileModel.objects.create(
                user_id=prof.user_id,
                is_master_admin=False,
                custom_role=role_by_name.get("Accountant"),
                override_role_features=False,
                granted_features=[],
                job_title="Accountant",
            )
        users_linked += 1

    return {"roles_created": roles_created, "users_linked": users_linked}


def count_active_master_admins(institute):
    if not institute:
        return 0
    profiles = (
        UserProfile.objects.filter(institute=institute, user__is_active=True)
        .exclude(role__in=[UserProfile.Role.STUDENT_PARENT, UserProfile.Role.UCM_PARTNER])
        .select_related("user", "user__access_profile")
    )
    return sum(1 for prof in profiles if user_is_full_admin(prof.user))


USER_ADMIN_VIEW_FEATURES = (
    "admin.users",
    "admin.users_view",
    "admin.users_create",
    "admin.users_edit",
    "admin.users_update",
    "admin.users_delete",
)
USER_ADMIN_WRITE_FEATURES = (
    "admin.users",
    "admin.users_create",
    "admin.users_edit",
    "admin.users_update",
)
ROLE_ADMIN_VIEW_FEATURES = (
    "admin.roles",
    "admin.roles_view",
    "admin.roles_create",
    "admin.roles_edit",
    "admin.roles_delete",
)
ROLE_ADMIN_WRITE_FEATURES = (
    "admin.roles",
    "admin.roles_create",
    "admin.roles_edit",
)
ROLE_ADMIN_DELETE_FEATURES = (
    "admin.roles",
    "admin.roles_delete",
)


def can_actor_manage_target_user(actor, target_user, *, required_features=USER_ADMIN_VIEW_FEATURES):
    """Enforce privilege hierarchy: sub-admins with user admin permissions cannot view/edit Master Admin or Superuser accounts."""
    if not actor or not target_user:
        return False
    if user_is_full_admin(actor):
        actor_profile = get_user_profile(actor)
        target_profile = get_user_profile(target_user)
        if getattr(actor, "is_superuser", False):
            return True
        if actor_profile and target_profile and actor_profile.institute_id == target_profile.institute_id:
            return not getattr(target_user, "is_superuser", False)
        return False

    if not user_has_features(actor, required_features):
        return False
    if getattr(target_user, "is_superuser", False) or user_is_full_admin(target_user):
        return False

    actor_profile = get_user_profile(actor)
    target_profile = get_user_profile(target_user)
    return bool(actor_profile and target_profile and actor_profile.institute_id == target_profile.institute_id)


def can_actor_manage_role(actor, role, *, required_features=ROLE_ADMIN_VIEW_FEATURES):
    """Non-master admins cannot edit/delete roles holding features outside their own active set."""
    if not actor or not role:
        return False
    if user_is_full_admin(actor):
        actor_profile = get_user_profile(actor)
        if getattr(actor, "is_superuser", False):
            return True
        return bool(actor_profile and (role.institute_id is None or actor_profile.institute_id == role.institute_id))
    if not user_has_features(actor, required_features):
        return False
    actor_profile = get_user_profile(actor)
    if not actor_profile or (role.institute_id and role.institute_id != actor_profile.institute_id):
        return False
    actor_features = user_effective_feature_set(actor)
    role_features = expand_implied_features(normalize_feature_list(role.features))
    return role_features.issubset(actor_features)


def user_has_historical_records(user):
    """Protect referential & audit integrity by blocking deletion of users with operational records."""
    if not user:
        return []
    reasons = []
    if hasattr(user, "student_profile"):
        reasons.append("student profile")
    if user.assigned_batches.exists():
        reasons.append("assigned divisions")
    if user.received_payments.exists() or user.payment_activities.exists():
        reasons.append("fee payment records")
    if user.recorded_expenses.exists() or user.deleted_expenses.exists() or user.expense_activities.exists():
        reasons.append("expense records")
    if user.marked_attendance.exists():
        reasons.append("attendance logs")
    if user.created_homework.exists() or user.created_exams.exists():
        reasons.append("homework/exam records")
    if user.created_notices.exists():
        reasons.append("notices")
    if user.created_leads.exists() or user.created_visitors.exists():
        reasons.append("front-office logs")
    if (
        user.report_card_subject_allocations.exists()
        or user.entered_report_card_marks.exists()
        or user.entered_report_card_component_marks.exists()
    ):
        reasons.append("report card marks/allocations")
    if user.created_report_card_assessments.exists():
        reasons.append("report card exams")
    if user.generated_transfer_certificates.exists() or user.generated_bonafide_certificates.exists():
        reasons.append("issued certificates")
    return reasons


def sync_legacy_profile_role(*, user, institute, is_master_admin, active_features):
    """Keep legacy UserProfile.role & TeacherProfile synchronized without breaking existing integrations."""
    profile = get_user_profile(user)
    existing_role = profile.role if profile else None
    effective_features = expand_implied_features(active_features)
    is_teacher = "academics.is_teacher" in effective_features or (
        is_master_admin and "academics.is_teacher" in (getattr(get_user_access_profile(user), "granted_features", []) or [])
    )
    accountant_scope = expand_implied_features(LEGACY_ACCOUNTANT_FEATURES) | {
        "students.export",
        "reports.export",
        "academics.classes_view",
    }

    if is_master_admin:
        legacy_role = UserProfile.Role.INSTITUTE_ADMIN
    elif existing_role == UserProfile.Role.STUDENT_PARENT and hasattr(user, "student_profile"):
        legacy_role = UserProfile.Role.STUDENT_PARENT
    elif not effective_features:
        legacy_role = existing_role or UserProfile.Role.INSTITUTE_ADMIN
    elif (
        effective_features.issubset(LEGACY_TEACHER_FEATURES | TEACHER_PORTAL_OPTIONAL_FEATURES)
        and (is_teacher or "academics.teacher_app_access" in effective_features)
        and not (effective_features & INSTITUTE_PANEL_FEATURE_KEYS)
    ):
        legacy_role = UserProfile.Role.TEACHER
    elif effective_features.issubset(accountant_scope) and not is_teacher:
        legacy_role = UserProfile.Role.ACCOUNTANT
    else:
        legacy_role = UserProfile.Role.INSTITUTE_ADMIN

    if existing_role == UserProfile.Role.SUPER_ADMIN:
        legacy_role = UserProfile.Role.SUPER_ADMIN

    profile, _ = UserProfile.objects.update_or_create(
        user=user,
        defaults={
            "institute": institute,
            "role": legacy_role,
        },
    )

    if is_teacher:
        TeacherProfile.objects.update_or_create(
            user=user,
            defaults={
                "institute": institute,
                "is_active": user.is_active,
            },
        )
    elif hasattr(user, "teacher_profile"):
        user.teacher_profile.is_active = False
        user.teacher_profile.save(update_fields=["is_active"])

    if hasattr(user, "student_profile"):
        user.student_profile.is_active = user.is_active
        user.student_profile.save(update_fields=["is_active"])

    return profile


@transaction.atomic
def save_dynamic_role(
    *,
    institute,
    actor,
    name,
    description="",
    features=None,
    is_active=True,
    role=None,
    cloned_from=None,
    request=None,
):
    actor_is_full = user_is_full_admin(actor)
    if not actor_is_full and not user_has_features(actor, ROLE_ADMIN_WRITE_FEATURES):
        raise PermissionDenied("You do not have permission to manage roles.")

    actor_features = set(ALL_FEATURE_KEYS) if actor_is_full else user_effective_feature_set(actor)
    raw_features = normalize_feature_list(features or [])
    if not actor_is_full:
        unauthorized = expand_implied_features(raw_features) - actor_features
        if unauthorized:
            raise ValidationError("You cannot assign permissions that you do not hold yourself.")
    cleaned_features = normalize_feature_list(raw_features, allowed_keys=actor_features)

    is_create = role is None
    if role is not None and not can_actor_manage_role(actor, role, required_features=ROLE_ADMIN_WRITE_FEATURES):
        raise PermissionDenied("You cannot edit a role with permissions outside your access.")

    if is_create:
        role = DynamicRole(institute=institute)

    old_snapshot = {
        "name": role.name,
        "features": list(role.features or []),
        "is_active": role.is_active,
    } if role.pk else None

    role.name = (name or "").strip()
    role.description = (description or "").strip()
    role.features = cleaned_features
    role.is_active = bool(is_active)
    role.save()

    action = (
        RoleAuditLog.Action.ROLE_CLONED
        if cloned_from is not None and is_create
        else (RoleAuditLog.Action.ROLE_CREATED if is_create else RoleAuditLog.Action.ROLE_UPDATED)
    )
    summary = (
        f"Cloned role '{cloned_from.name}' -> '{role.name}' ({len(cleaned_features)} features)"
        if cloned_from is not None and is_create
        else (
            f"Created role '{role.name}' ({len(cleaned_features)} features)"
            if is_create
            else f"Updated role '{role.name}' ({len(cleaned_features)} features)"
        )
    )
    log_role_audit(
        institute=institute,
        actor=actor,
        role=role,
        action=action,
        summary=summary,
        details={"old": old_snapshot, "new": {"name": role.name, "features": cleaned_features, "is_active": role.is_active}},
        request=request,
    )
    return role


@transaction.atomic
def toggle_dynamic_role_status(*, role, actor, request=None):
    if not can_actor_manage_role(actor, role, required_features=ROLE_ADMIN_WRITE_FEATURES):
        raise PermissionDenied("You cannot modify this role template.")
    role.is_active = not role.is_active
    role.save(update_fields=["is_active", "updated_at"])
    log_role_audit(
        institute=role.institute,
        actor=actor,
        role=role,
        action=RoleAuditLog.Action.ROLE_STATUS_TOGGLED,
        summary=f"{'Activated' if role.is_active else 'Deactivated'} role '{role.name}'",
        details={"is_active": role.is_active},
        request=request,
    )
    return role


@transaction.atomic
def delete_dynamic_role(*, role, actor, request=None):
    if not can_actor_manage_role(actor, role, required_features=ROLE_ADMIN_DELETE_FEATURES):
        raise PermissionDenied("You cannot delete this role template.")

    institute = role.institute
    role_name = role.name
    assigned_count = role.user_profiles.count()
    # Cleanly detach users so custom_role becomes NULL without deleting users
    UserAccessProfile.objects.filter(custom_role=role).update(custom_role=None)
    log_role_audit(
        institute=institute,
        actor=actor,
        role=None,
        action=RoleAuditLog.Action.ROLE_DELETED,
        summary=f"Deleted role '{role_name}' (detached {assigned_count} user(s))",
        details={"deleted_role_name": role_name, "detached_users": assigned_count},
        request=request,
    )
    role.delete()
    return assigned_count


@transaction.atomic
def save_user_access_profile(
    *,
    institute,
    target_user,
    actor,
    is_master_admin=False,
    custom_role=None,
    granted_features=None,
    override_role_features=False,
    job_title="",
    is_active=True,
    phone=None,
    request=None,
):
    """Apply Smart Auto-Override, anti-escalation, and audit logging cleanly on save."""
    actor_is_full = user_is_full_admin(actor)
    if target_user.pk and UserProfile.objects.filter(user=target_user).exists():
        if not can_actor_manage_target_user(actor, target_user, required_features=USER_ADMIN_WRITE_FEATURES):
            raise PermissionDenied("You do not have permission to modify this account.")
    elif not actor_is_full and not user_has_features(actor, USER_ADMIN_WRITE_FEATURES):
        raise PermissionDenied("You do not have permission to create users.")

    actor_features = set(ALL_FEATURE_KEYS) if actor_is_full else user_effective_feature_set(actor)

    if not actor_is_full:
        is_master_admin = False
        if custom_role and not expand_implied_features(normalize_feature_list(custom_role.features)).issubset(actor_features):
            raise PermissionDenied("You cannot assign a role containing permissions you do not hold.")

    if target_user.pk and actor and target_user.pk == actor.pk and not bool(is_active):
        raise ValidationError("You cannot deactivate your own account.")

    was_active_master = bool(target_user.pk and target_user.is_active and user_is_full_admin(target_user))
    will_be_active_master = bool(is_active and (is_master_admin or target_user.is_superuser))
    if was_active_master and not will_be_active_master and count_active_master_admins(institute) <= 1:
        raise ValidationError("Cannot deactivate or remove Master Admin access from the last active Master Admin.")

    if custom_role and custom_role.institute_id and institute and custom_role.institute_id != institute.pk:
        raise ValidationError("Selected role template belongs to another school.")

    # Server-side strip of unauthorized feature keys
    has_explicit_granted = granted_features is not None
    submitted_features = normalize_feature_list(granted_features or [], allowed_keys=actor_features)

    # Smart Auto-Override Logic
    if is_master_admin:
        # Master Admins resolve full admin access, while preserving explicit teaching faculty check only if ticked
        final_override = False
        final_granted = ["academics.is_teacher"] if "academics.is_teacher" in submitted_features else []
        effective_role = None if override_role_features else custom_role
    elif custom_role is None:
        final_override = True
        final_granted = submitted_features
        effective_role = None
    elif not has_explicit_granted and not override_role_features:
        # Programmatic role assignment without explicit granted_features inherits the role directly.
        final_override = False
        final_granted = []
        effective_role = custom_role
    else:
        role_feature_set = set(normalize_feature_list(custom_role.features))
        submitted_set = set(submitted_features)
        effective_role = custom_role
        if (
            submitted_set != role_feature_set
            and expand_for_matrix_selection(submitted_set) != expand_for_matrix_selection(role_feature_set)
        ):
            final_override = True
            final_granted = submitted_features
        else:
            final_override = False
            final_granted = []

    if not target_user.pk:
        target_user.save()
    elif target_user.is_active != bool(is_active):
        target_user.is_active = bool(is_active)
        target_user.save(update_fields=["is_active"])

    access_profile, _ = UserAccessProfile.objects.get_or_create(user=target_user)
    old_state = {
        "is_master_admin": access_profile.is_master_admin,
        "custom_role": access_profile.custom_role.name if access_profile.custom_role else None,
        "override_role_features": access_profile.override_role_features,
        "granted_features": list(access_profile.granted_features or []),
        "job_title": access_profile.job_title,
        "is_active": target_user.is_active,
    }

    access_profile.is_master_admin = bool(is_master_admin)
    access_profile.custom_role = effective_role
    access_profile.override_role_features = final_override
    access_profile.granted_features = final_granted
    access_profile.job_title = (job_title or "").strip()
    access_profile.save()

    # Ensure OneToOne cache on target_user reflects updated UserAccessProfile immediately
    if hasattr(target_user, "_state"):
        target_user._state.fields_cache["access_profile"] = access_profile
    from .resolvers import clear_user_permission_cache
    clear_user_permission_cache(target_user)

    active_set = user_active_feature_set(target_user)
    profile = sync_legacy_profile_role(
        user=target_user,
        institute=institute,
        is_master_admin=bool(is_master_admin),
        active_features=active_set,
    )
    clear_user_permission_cache(target_user)
    if phone is not None and profile.phone != phone:
        profile.phone = phone
        profile.save(update_fields=["phone"])

    summary_target = target_user.get_full_name() or target_user.username
    role_summary = (
        "Master Admin"
        if is_master_admin
        else (f"Role: {effective_role.name} ({'Custom override' if final_override else 'Inherited'})" if effective_role else f"Custom ({len(final_granted)} features)")
    )
    log_role_audit(
        institute=institute,
        actor=actor,
        target_user=target_user,
        role=effective_role,
        action=RoleAuditLog.Action.USER_ACCESS_UPDATED,
        summary=f"Updated access for '{summary_target}' -> {role_summary}",
        details={
            "old": old_state,
            "new": {
                "is_master_admin": access_profile.is_master_admin,
                "custom_role": effective_role.name if effective_role else None,
                "override_role_features": final_override,
                "granted_features": final_granted,
                "job_title": access_profile.job_title,
                "is_active": target_user.is_active,
                "is_teaching_faculty": user_is_teaching_faculty(target_user),
            },
        },
        request=request,
    )
    return access_profile


@transaction.atomic
def toggle_user_active_status(*, institute, target_user, actor, request=None):
    if not can_actor_manage_target_user(actor, target_user, required_features=USER_ADMIN_WRITE_FEATURES):
        raise PermissionDenied("You do not have permission to change status for this user.")
    if actor and target_user.pk == actor.pk:
        raise ValidationError("You cannot deactivate your own account.")

    if target_user.is_active and user_is_full_admin(target_user):
        if count_active_master_admins(institute) <= 1:
            raise ValidationError("Cannot deactivate the last active Master Admin of this institute.")

    target_user.is_active = not target_user.is_active
    target_user.save(update_fields=["is_active"])
    from .resolvers import clear_user_permission_cache
    clear_user_permission_cache(target_user)

    if hasattr(target_user, "teacher_profile"):
        target_user.teacher_profile.is_active = target_user.is_active and user_is_teaching_faculty(target_user)
        target_user.teacher_profile.save(update_fields=["is_active"])
    if hasattr(target_user, "student_profile"):
        target_user.student_profile.is_active = target_user.is_active
        target_user.student_profile.save(update_fields=["is_active"])

    state_label = "Activated" if target_user.is_active else "Deactivated"
    log_role_audit(
        institute=institute,
        actor=actor,
        target_user=target_user,
        action=RoleAuditLog.Action.USER_STATUS_TOGGLED,
        summary=f"{state_label} user '{target_user.get_full_name() or target_user.username}' (@{target_user.username})",
        details={"is_active": target_user.is_active},
        request=request,
    )
    return target_user
