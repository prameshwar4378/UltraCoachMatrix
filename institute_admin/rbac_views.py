"""Views for Dynamic Role Templates, Granular User Permissions, Safe Status Toggles, and Audit Logs."""

import json

from django.contrib import messages
from django.core.exceptions import PermissionDenied, ValidationError
from django.core.paginator import Paginator
from django.db.models import Count, Q
from django.http import JsonResponse
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse
from django.views.decorators.http import require_POST

from permissions import (
    ALL_FEATURE_KEYS,
    FEATURE_GROUPS,
    FEATURE_LABELS,
    LEGACY_BUNDLE_KEYS,
    access_denied_response,
    build_matrix_module_groups,
    expand_for_matrix_selection,
    feature_required,
    get_user_access_profile,
    normalize_feature_list,
    user_active_feature_set,
    user_effective_feature_set,
    user_has_features,
    user_is_full_admin,
    user_is_teaching_faculty,
    user_role_display,
)
from permissions.service import (
    can_actor_manage_role,
    can_actor_manage_target_user,
    count_active_master_admins,
    delete_dynamic_role,
    ensure_starter_roles_for_institute,
    save_dynamic_role,
    toggle_dynamic_role_status,
    toggle_user_active_status,
    user_has_historical_records,
)
from super_admin.models import DynamicRole, RoleAuditLog, UserAccessProfile, UserProfile
from UltraCoachMatrix.email_notifications import on_commit_email, send_institute_welcome, send_teacher_welcome

from .forms import DynamicRoleForm, InstituteUserForm


def _matrix_feature_groups_for_actor(actor):
    """Build grouped module cards with inline CRUD toggle actions filtered to the actor's access."""
    is_full = user_is_full_admin(actor)
    allowed = set(ALL_FEATURE_KEYS) if is_full else user_effective_feature_set(actor)
    return build_matrix_module_groups(allowed_keys=allowed)


def _role_presets_map(institute, actor):
    actor_is_full = user_is_full_admin(actor)
    actor_features = set(ALL_FEATURE_KEYS) if actor_is_full else user_effective_feature_set(actor)
    presets = {}
    for role in DynamicRole.objects.filter(institute=institute).order_by("name"):
        feats = sorted(expand_for_matrix_selection(role.features))
        if actor_is_full or set(feats).issubset(actor_features):
            presets[str(role.pk)] = feats
    return presets


def _build_roles_tab_context(request, institute):
    role_search = (request.GET.get("role_search") or "").strip()
    role_status = (request.GET.get("role_status") or "").strip()
    roles_qs = (
        DynamicRole.objects.filter(institute=institute)
        .annotate(assigned_user_count=Count("user_profiles", distinct=True))
        .order_by("name", "pk")
    )
    if role_search:
        roles_qs = roles_qs.filter(Q(name__icontains=role_search) | Q(description__icontains=role_search))
    if role_status == "active":
        roles_qs = roles_qs.filter(is_active=True)
    elif role_status == "inactive":
        roles_qs = roles_qs.filter(is_active=False)

    role_rows = []
    for role in roles_qs:
        norm_feats = sorted(expand_for_matrix_selection(role.features))
        role_rows.append(
            {
                "role": role,
                "feature_count": len(norm_feats),
                "feature_preview": [FEATURE_LABELS.get(k, k) for k in norm_feats[:4]],
                "remaining_feature_count": max(0, len(norm_feats) - 4),
                "can_manage": can_actor_manage_role(request.user, role),
            }
        )
    all_roles_count = DynamicRole.objects.filter(institute=institute).count()
    active_roles_count = DynamicRole.objects.filter(institute=institute, is_active=True).count()
    return {
        "role_rows": role_rows,
        "role_search": role_search,
        "role_status": role_status,
        "total_roles": all_roles_count,
        "active_roles": active_roles_count,
        "can_create_roles": user_has_features(request.user, ("admin.roles_create", "admin.roles")),
        "can_edit_roles": user_has_features(request.user, ("admin.roles_edit", "admin.roles")),
        "can_delete_roles": user_has_features(request.user, ("admin.roles_delete", "admin.roles")),
    }


def _display_feature_count():
    return len([key for key in ALL_FEATURE_KEYS if key not in LEGACY_BUNDLE_KEYS])


def _effective_display_features(features):
    return [key for key in expand_for_matrix_selection(features) if key not in LEGACY_BUNDLE_KEYS]


@feature_required("admin.users", "admin.users_view", "admin.roles", "admin.roles_view", "admin.audit_logs")
def user_list(request):
    from .views import (
        filter_user_profiles_for_academic_year,
        get_current_academic_year,
        get_current_institute,
        paginate_queryset,
    )

    institute = get_current_institute(request)
    academic_year = get_current_academic_year(request, institute)
    if institute:
        ensure_starter_roles_for_institute(institute, only_if_empty=True)

    can_create_users = user_has_features(request.user, ("admin.users_create", "admin.users"))
    can_edit_users = user_has_features(request.user, ("admin.users_edit", "admin.users_update", "admin.users"))
    can_update_user_status = user_has_features(request.user, ("admin.users_update", "admin.users"))
    can_users = user_has_features(request.user, ("admin.users", "admin.users_view", "admin.users_create", "admin.users_edit", "admin.users_update", "admin.users_delete"))
    can_create_roles = user_has_features(request.user, ("admin.roles_create", "admin.roles"))
    can_edit_roles = user_has_features(request.user, ("admin.roles_edit", "admin.roles"))
    can_delete_roles = user_has_features(request.user, ("admin.roles_delete", "admin.roles"))
    can_roles = user_has_features(request.user, ("admin.roles", "admin.roles_view", "admin.roles_create", "admin.roles_edit", "admin.roles_delete"))
    can_audit = user_has_features(request.user, ("admin.audit_logs",))
    actor_is_full = user_is_full_admin(request.user)

    requested_tab = (request.GET.get("tab") or "").strip().lower()
    if requested_tab == "roles" and can_roles:
        active_tab = "roles"
    elif requested_tab == "audit" and can_audit:
        active_tab = "audit"
    elif can_users:
        active_tab = "users"
    elif can_roles:
        active_tab = "roles"
    else:
        active_tab = "audit"

    context = {
        "active_tab": active_tab,
        "can_manage_users": can_users,
        "can_create_users": can_create_users,
        "can_edit_users": can_edit_users,
        "can_update_user_status": can_update_user_status,
        "can_manage_roles": can_roles,
        "can_create_roles": can_create_roles,
        "can_edit_roles": can_edit_roles,
        "can_delete_roles": can_delete_roles,
        "can_view_audit_logs": can_audit,
        "actor_is_full_admin": actor_is_full,
        "total_feature_count": _display_feature_count(),
    }

    # Tab 1: Users directory & access overview
    if can_users:
        profiles = (
            UserProfile.objects.select_related(
                "user",
                "institute",
                "user__access_profile",
                "user__access_profile__custom_role",
            )
            .exclude(role=UserProfile.Role.SUPER_ADMIN)
            .order_by("user__first_name", "user__username", "pk")
        )
        if institute:
            profiles = profiles.filter(institute=institute)
        profiles = filter_user_profiles_for_academic_year(profiles, academic_year)

        # Anti-escalation: non-master admin cannot view or modify Master Admin or superuser accounts
        if not actor_is_full:
            profiles = profiles.exclude(user__is_superuser=True).exclude(
                user__access_profile__is_master_admin=True
            ).exclude(
                role=UserProfile.Role.INSTITUTE_ADMIN,
                user__access_profile__isnull=True,
            )

        base_queryset = UserProfile.objects.select_related("user", "user__access_profile").exclude(
            role=UserProfile.Role.SUPER_ADMIN
        )
        if institute:
            base_queryset = base_queryset.filter(institute=institute)
        base_queryset = filter_user_profiles_for_academic_year(base_queryset, academic_year)
        if not actor_is_full:
            base_queryset = base_queryset.exclude(user__is_superuser=True).exclude(
                user__access_profile__is_master_admin=True
            ).exclude(
                role=UserProfile.Role.INSTITUTE_ADMIN,
                user__access_profile__isnull=True,
            )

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
                | Q(user__access_profile__job_title__icontains=search_query)
                | Q(user__access_profile__custom_role__name__icontains=search_query)
            )

        if role_filter == "__master__":
            profiles = profiles.filter(
                Q(user__access_profile__is_master_admin=True)
                | Q(user__is_superuser=True)
                | Q(role=UserProfile.Role.INSTITUTE_ADMIN, user__access_profile__isnull=True)
            )
        elif role_filter == "__custom__":
            profiles = profiles.filter(user__access_profile__override_role_features=True)
        elif role_filter.isdigit():
            profiles = profiles.filter(user__access_profile__custom_role_id=int(role_filter))
        elif role_filter in dict(UserProfile.Role.choices):
            profiles = profiles.filter(role=role_filter)

        if status_filter == "active":
            profiles = profiles.filter(user__is_active=True)
        elif status_filter == "inactive":
            profiles = profiles.filter(user__is_active=False)

        page_obj, paginator, pagination_query = paginate_queryset(request, profiles)
        user_rows = []
        active_master_count = count_active_master_admins(institute) if institute else 0
        for prof in page_obj.object_list:
            u = prof.user
            ap = get_user_access_profile(u)
            is_master = user_is_full_admin(u)
            feats = expand_for_matrix_selection(user_active_feature_set(u))
            can_manage = can_actor_manage_target_user(request.user, u)
            is_last_master = bool(is_master and u.is_active and active_master_count <= 1)
            user_rows.append(
                {
                    "profile": prof,
                    "access_profile": ap,
                    "role_label": user_role_display(u),
                    "custom_role": ap.custom_role if ap and ap.custom_role_id else None,
                    "is_master_admin": is_master,
                    "is_custom_override": bool(ap and ap.override_role_features and not is_master),
                    "is_teaching_faculty": user_is_teaching_faculty(u),
                    "feature_count": len(feats),
                    "can_manage": can_manage,
                    "can_toggle_status": bool(can_update_user_status and can_manage and u.pk != request.user.pk and not is_last_master),
                    "is_last_master": is_last_master,
                }
            )

        base_list = list(base_queryset)
        dynamic_roles_for_filter = list(DynamicRole.objects.filter(institute=institute).order_by("name")) if institute else []
        context.update(
            {
                "profiles": page_obj.object_list,
                "user_rows": user_rows,
                "page_obj": page_obj,
                "paginator": paginator,
                "pagination_query": pagination_query,
                "pagination_label": "users",
                "dynamic_roles_for_filter": dynamic_roles_for_filter,
                "role_choices": InstituteUserForm.ROLE_CHOICES,
                "search_query": search_query,
                "role_filter": role_filter,
                "status_filter": status_filter,
                "total_users": len(base_list),
                "active_users": sum(1 for p in base_list if p.user.is_active),
                "master_admin_users": sum(1 for p in base_list if user_is_full_admin(p.user)),
                "custom_override_users": sum(
                    1
                    for p in base_list
                    if get_user_access_profile(p.user) and get_user_access_profile(p.user).override_role_features and not user_is_full_admin(p.user)
                ),
                "teaching_faculty_users": sum(1 for p in base_list if user_is_teaching_faculty(p.user)),
            }
        )

    if can_roles and institute:
        context.update(_build_roles_tab_context(request, institute))

    if can_audit and institute and active_tab == "audit":
        logs = RoleAuditLog.objects.filter(institute=institute).select_related("actor", "target_user", "role")
        log_action = (request.GET.get("audit_action") or "").strip()
        log_search = (request.GET.get("audit_search") or "").strip()
        if log_action in dict(RoleAuditLog.Action.choices):
            logs = logs.filter(action=log_action)
        if log_search:
            logs = logs.filter(
                Q(summary__icontains=log_search)
                | Q(actor__username__icontains=log_search)
                | Q(actor__first_name__icontains=log_search)
                | Q(target_user__username__icontains=log_search)
                | Q(role__name__icontains=log_search)
            )
        audit_paginator = Paginator(logs, 25)
        audit_page = audit_paginator.get_page(request.GET.get("audit_page"))
        context.update(
            {
                "audit_logs": audit_page.object_list,
                "audit_page": audit_page,
                "audit_actions": RoleAuditLog.Action.choices,
                "audit_action": log_action,
                "audit_search": log_search,
            }
        )

    return render(request, "institute_admin/user_list.html", context)


@feature_required("admin.users_create", "admin.users")
def user_create(request):
    from .views import close_popup_response, get_current_institute

    institute = get_current_institute(request)
    if not institute:
        messages.error(request, "Select an institute before creating a user.")
        return redirect("institute_admin:user_list")

    ensure_starter_roles_for_institute(institute, only_if_empty=True)
    if request.method == "POST":
        form = InstituteUserForm(
            request.POST,
            institute=institute,
            actor=request.user,
            request=request,
        )
        if form.is_valid():
            try:
                profile = form.save()
                if profile.role == UserProfile.Role.TEACHER and hasattr(profile.user, "teacher_profile"):
                    on_commit_email(
                        send_teacher_welcome,
                        profile.user.teacher_profile.pk,
                        form.cleaned_data["password"],
                    )
                elif user_is_full_admin(profile.user):
                    on_commit_email(
                        send_institute_welcome,
                        profile.user.pk,
                        form.cleaned_data["password"],
                    )
                messages.success(request, "User account and permissions saved successfully.")
                return close_popup_response()
            except (ValidationError, PermissionDenied) as error:
                form.add_error(None, "; ".join(error.messages) if hasattr(error, "messages") else str(error))
    else:
        form = InstituteUserForm(institute=institute, actor=request.user, request=request)

    return render(
        request,
        "institute_admin/user_form.html",
        {
            "form": form,
            "title": "Create User & Assign Permissions",
            "subtitle": "Assign a Dynamic Role Template or customize granular feature permissions.",
            "button_text": "Save User",
            "feature_groups": _matrix_feature_groups_for_actor(request.user),
            "role_presets_json": _role_presets_map(institute, request.user),
            "actor_is_full_admin": user_is_full_admin(request.user),
            "can_manage_roles": user_has_features(request.user, ("admin.roles_create", "admin.roles")),
            "selected_features": expand_for_matrix_selection(
                form["granted_features"].value() if form.is_bound else (form.initial.get("granted_features") or [])
            ),
        },
    )


@feature_required("admin.users_update", "admin.users_edit", "admin.users")
def user_update(request, pk):
    from .views import close_popup_response, get_current_institute

    institute = get_current_institute(request)
    queryset = UserProfile.objects.select_related(
        "user",
        "institute",
        "user__access_profile",
        "user__access_profile__custom_role",
    ).exclude(role=UserProfile.Role.SUPER_ADMIN)
    if institute:
        queryset = queryset.filter(institute=institute)
    profile = get_object_or_404(queryset, pk=pk)

    if not can_actor_manage_target_user(request.user, profile.user):
        return access_denied_response(
            request,
            ("admin.users_view", "admin.users"),
            message="You do not have permission to view or edit Master Admin accounts.",
        )

    ensure_starter_roles_for_institute(profile.institute, only_if_empty=True)
    if request.method == "POST":
        form = InstituteUserForm(
            request.POST,
            institute=profile.institute,
            profile=profile,
            actor=request.user,
            request=request,
        )
        if form.is_valid():
            try:
                form.save()
                messages.success(request, "User access and permissions updated successfully.")
                return close_popup_response()
            except (ValidationError, PermissionDenied) as error:
                form.add_error(None, "; ".join(error.messages) if hasattr(error, "messages") else str(error))
    else:
        form = InstituteUserForm(
            institute=profile.institute,
            profile=profile,
            actor=request.user,
            request=request,
        )

    selected_values = (
        form["granted_features"].value()
        if form.is_bound
        else (form.initial.get("granted_features") or [])
    )
    return render(
        request,
        "institute_admin/user_form.html",
        {
            "form": form,
            "target_profile": profile,
            "title": f"Edit Access: {profile.user.get_full_name() or profile.user.username}",
            "subtitle": "Update login status, Dynamic Role inheritance, or per-user overrides.",
            "button_text": "Update User Access",
            "feature_groups": _matrix_feature_groups_for_actor(request.user),
            "role_presets_json": _role_presets_map(profile.institute, request.user),
            "actor_is_full_admin": user_is_full_admin(request.user),
            "can_manage_roles": user_has_features(request.user, ("admin.roles_create", "admin.roles")),
            "selected_features": expand_for_matrix_selection(selected_values or []),
        },
    )


@feature_required("admin.users_view", "admin.users")
def user_permissions_view(request, pk):
    from .views import get_current_institute

    institute = get_current_institute(request)
    queryset = UserProfile.objects.select_related(
        "user",
        "institute",
        "user__access_profile",
        "user__access_profile__custom_role",
    ).exclude(role=UserProfile.Role.SUPER_ADMIN)
    if institute:
        queryset = queryset.filter(institute=institute)
    profile = get_object_or_404(queryset, pk=pk)

    if not can_actor_manage_target_user(request.user, profile.user):
        return access_denied_response(
            request,
            ("admin.users_view", "admin.users"),
            message="You do not have permission to inspect Master Admin accounts.",
        )

    target_user = profile.user
    ap = get_user_access_profile(target_user)
    raw_active = user_active_feature_set(target_user)
    active_set = user_effective_feature_set(target_user)
    grouped = []
    module_groups = build_matrix_module_groups()
    for group in module_groups:
        modules = []
        enabled_in_group = 0
        total_in_group = 0
        for mod in group["modules"]:
            actions = []
            for act in mod["actions"]:
                key = act["key"]
                enabled = (
                    user_is_teaching_faculty(target_user)
                    if key == "academics.is_teacher"
                    else (key in active_set)
                )
                actions.append({**act, "enabled": enabled})
                total_in_group += 1
                if enabled:
                    enabled_in_group += 1
            modules.append({**mod, "actions": actions, "enabled_count": sum(1 for a in actions if a["enabled"])})
        grouped.append({**group, "modules": modules, "enabled_count": enabled_in_group, "total_count": total_in_group})

    return render(
        request,
        "institute_admin/user_permissions_detail.html",
        {
            "target_profile": profile,
            "target_user": target_user,
            "access_profile": ap,
            "role_label": user_role_display(target_user),
            "is_master_admin": user_is_full_admin(target_user),
            "is_teaching_faculty": user_is_teaching_faculty(target_user),
            "can_edit_users": user_has_features(request.user, ("admin.users_edit", "admin.users_update", "admin.users")),
            "active_count": len(expand_for_matrix_selection(active_set)),
            "total_feature_count": _display_feature_count(),
            "grouped_permissions": grouped,
            "raw_legacy_keys": sorted(k for k in raw_active if k in LEGACY_BUNDLE_KEYS),
        },
    )


@feature_required("admin.users_update", "admin.users")
@require_POST
def user_toggle_status(request, pk):
    from .views import get_current_institute

    institute = get_current_institute(request)
    queryset = UserProfile.objects.select_related("user", "user__access_profile").exclude(
        role=UserProfile.Role.SUPER_ADMIN
    )
    if institute:
        queryset = queryset.filter(institute=institute)
    profile = get_object_or_404(queryset, pk=pk)

    if not can_actor_manage_target_user(request.user, profile.user):
        return access_denied_response(
            request,
            ("admin.users_update", "admin.users"),
            message="You cannot change active status for Master Admin accounts.",
        )

    try:
        updated_user = toggle_user_active_status(
            institute=profile.institute,
            target_user=profile.user,
            actor=request.user,
            request=request,
        )
        state = "activated" if updated_user.is_active else "deactivated"
        messages.success(
            request,
            f"Account '{updated_user.get_full_name() or updated_user.username}' {state}.",
        )
    except (ValidationError, PermissionDenied) as error:
        msg = "; ".join(error.messages) if hasattr(error, "messages") else str(error)
        messages.error(request, msg)

    return redirect("institute_admin:user_list")


@feature_required("admin.users_delete", "admin.users")
def user_delete(request, pk):
    from .views import get_current_institute

    institute = get_current_institute(request)
    queryset = UserProfile.objects.select_related("user", "user__access_profile").exclude(
        role=UserProfile.Role.SUPER_ADMIN
    )
    if institute:
        queryset = queryset.filter(institute=institute)
    profile = get_object_or_404(queryset, pk=pk)

    if not can_actor_manage_target_user(request.user, profile.user):
        return access_denied_response(
            request,
            ("admin.users_delete", "admin.users"),
            message="You do not have permission to delete Master Admin accounts.",
        )

    if request.method == "POST":
        if profile.user_id == request.user.id:
            messages.error(request, "You cannot delete your own account.")
        elif user_is_full_admin(profile.user) and profile.user.is_active and count_active_master_admins(institute) <= 1:
            messages.error(request, "Cannot delete the last active Master Admin account.")
        else:
            history = user_has_historical_records(profile.user)
            if history:
                messages.error(
                    request,
                    f"Cannot delete this user because they have existing {', '.join(history[:3])}. Use Deactivate instead.",
                )
            else:
                profile.user.delete()
                messages.success(request, "User account deleted successfully.")

    return redirect("institute_admin:user_list")


@feature_required("admin.roles_view", "admin.roles")
def role_list(request):
    from .views import get_current_institute

    institute = get_current_institute(request)
    if institute:
        ensure_starter_roles_for_institute(institute, only_if_empty=True)
    ctx = _build_roles_tab_context(request, institute)
    ctx.update(
        {
            "can_manage_users": user_has_features(request.user, ("admin.users", "admin.users_view")),
            "can_manage_roles": True,
            "can_view_audit_logs": user_has_features(request.user, ("admin.audit_logs",)),
            "total_feature_count": _display_feature_count(),
        }
    )
    return render(request, "institute_admin/role_list.html", ctx)


@feature_required("admin.roles_create", "admin.roles")
def role_create(request):
    from .views import close_popup_response, get_current_institute

    institute = get_current_institute(request)
    if institute:
        ensure_starter_roles_for_institute(institute, only_if_empty=True)

    clone_id = (request.GET.get("clone") or request.POST.get("clone_from_id") or "").strip()
    cloned_from = None
    if clone_id.isdigit():
        cloned_from = get_object_or_404(DynamicRole, pk=int(clone_id), institute=institute)
        if not can_actor_manage_role(request.user, cloned_from):
            return access_denied_response(
                request,
                ("admin.roles_create", "admin.roles"),
                message="You cannot clone a role holding permissions outside your own access.",
            )

    if request.method == "POST":
        form = DynamicRoleForm(
            request.POST,
            institute=institute,
            cloned_from=cloned_from,
            actor=request.user,
            request=request,
        )
        if form.is_valid():
            try:
                role = form.save()
                messages.success(
                    request,
                    f"Dynamic role '{role.name}' {'cloned' if cloned_from else 'created'} successfully.",
                )
                return close_popup_response()
            except (ValidationError, PermissionDenied) as error:
                form.add_error(None, "; ".join(error.messages) if hasattr(error, "messages") else str(error))
    else:
        form = DynamicRoleForm(
            institute=institute,
            cloned_from=cloned_from,
            actor=request.user,
            request=request,
        )

    selected_values = form["features"].value() if form.is_bound else (form.initial.get("features") or [])
    return render(
        request,
        "institute_admin/role_form.html",
        {
            "form": form,
            "cloned_from": cloned_from,
            "title": f"Clone Role: {cloned_from.name}" if cloned_from else "Create Dynamic Role Template",
            "subtitle": "Select granular feature permissions to bundle into this reusable role.",
            "button_text": "Save Role Template",
            "feature_groups": _matrix_feature_groups_for_actor(request.user),
            "selected_features": expand_for_matrix_selection(selected_values or []),
        },
    )


@feature_required("admin.roles_edit", "admin.roles")
def role_update(request, pk):
    from .views import close_popup_response, get_current_institute

    institute = get_current_institute(request)
    role = get_object_or_404(DynamicRole, pk=pk, institute=institute)
    if not can_actor_manage_role(request.user, role):
        return access_denied_response(
            request,
            ("admin.roles_edit", "admin.roles"),
            message="You cannot edit a role template containing permissions you do not hold.",
        )

    if request.method == "POST":
        form = DynamicRoleForm(
            request.POST,
            institute=institute,
            role=role,
            actor=request.user,
            request=request,
        )
        if form.is_valid():
            try:
                form.save()
                messages.success(request, f"Dynamic role '{role.name}' updated. Inheriting users automatically receive updated access.")
                return close_popup_response()
            except (ValidationError, PermissionDenied) as error:
                form.add_error(None, "; ".join(error.messages) if hasattr(error, "messages") else str(error))
    else:
        form = DynamicRoleForm(
            institute=institute,
            role=role,
            actor=request.user,
            request=request,
        )

    selected_values = form["features"].value() if form.is_bound else (form.initial.get("features") or [])
    return render(
        request,
        "institute_admin/role_form.html",
        {
            "form": form,
            "role": role,
            "assigned_count": role.user_profiles.count(),
            "title": f"Edit Role: {role.name}",
            "subtitle": "Updating features automatically updates every non-overridden user assigned to this role.",
            "button_text": "Update Role Template",
            "feature_groups": _matrix_feature_groups_for_actor(request.user),
            "selected_features": expand_for_matrix_selection(selected_values or []),
        },
    )


@feature_required("admin.roles_edit", "admin.roles")
@require_POST
def role_toggle_status(request, pk):
    from .views import get_current_institute

    institute = get_current_institute(request)
    role = get_object_or_404(DynamicRole, pk=pk, institute=institute)
    if not can_actor_manage_role(request.user, role):
        return access_denied_response(request, ("admin.roles_edit", "admin.roles"))

    toggle_dynamic_role_status(role=role, actor=request.user, request=request)
    messages.success(request, f"Role '{role.name}' {'activated' if role.is_active else 'deactivated'}.")
    next_url = request.POST.get("next") or f"{reverse('institute_admin:user_list')}?tab=roles"
    return redirect(next_url)


@feature_required("admin.roles_delete", "admin.roles")
@require_POST
def role_delete(request, pk):
    from .views import get_current_institute

    institute = get_current_institute(request)
    role = get_object_or_404(DynamicRole, pk=pk, institute=institute)
    if not can_actor_manage_role(request.user, role):
        return access_denied_response(request, ("admin.roles_delete", "admin.roles"))

    role_name = role.name
    detached_count = delete_dynamic_role(role=role, actor=request.user, request=request)
    messages.success(
        request,
        f"Deleted role '{role_name}'. {detached_count} assigned user(s) had their role detached safely without data loss.",
    )
    next_url = request.POST.get("next") or f"{reverse('institute_admin:user_list')}?tab=roles"
    return redirect(next_url)


@feature_required("admin.roles_create", "admin.roles")
@require_POST
def role_quick_create(request):
    """Inline AJAX endpoint inside User Form to create a new DynamicRole and auto-select it."""
    from .views import get_current_institute

    institute = get_current_institute(request)
    name = (request.POST.get("name") or "").strip()
    description = (request.POST.get("description") or "").strip()
    raw_features = request.POST.getlist("features")
    if not raw_features and request.POST.get("features_json"):
        try:
            raw_features = json.loads(request.POST.get("features_json") or "[]")
        except json.JSONDecodeError:
            raw_features = []

    if not name:
        return JsonResponse({"ok": False, "error": "Enter a role name first."}, status=400)

    try:
        role = save_dynamic_role(
            institute=institute,
            actor=request.user,
            name=name,
            description=description,
            features=raw_features,
            is_active=True,
            request=request,
        )
    except (ValidationError, PermissionDenied) as error:
        err_msg = "; ".join(error.messages) if hasattr(error, "messages") else str(error)
        return JsonResponse({"ok": False, "error": err_msg}, status=400)

    return JsonResponse(
        {
            "ok": True,
            "role": {
                "id": role.pk,
                "name": role.name,
                "features": list(role.features or []),
            },
        }
    )


@feature_required("admin.audit_logs")
def role_audit_log_list(request):
    return redirect(f"{reverse('institute_admin:user_list')}?tab=audit")
