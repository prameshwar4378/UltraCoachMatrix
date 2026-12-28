from django.db import migrations


OLD_TEACHER_STARTER_SET = {
    "academics.is_teacher",
    "academics.attendance_view",
    "academics.attendance_mark",
    "academics.homework",
    "exams.marks_entry",
    "operations.notices_view",
}


def upgrade_permissions_forward(apps, schema_editor):
    from permissions.registry import (
        ALL_FEATURE_KEYS,
        LEGACY_BUNDLE_KEYS,
        LEGACY_TEACHER_FEATURES,
        STARTER_ROLE_DEFINITIONS,
        expand_for_matrix_selection,
        normalize_feature_list,
    )

    DynamicRole = apps.get_model("super_admin", "DynamicRole")
    UserAccessProfile = apps.get_model("super_admin", "UserAccessProfile")

    starter_by_name = {item["name"].lower(): list(item["features"]) for item in STARTER_ROLE_DEFINITIONS}

    for role in DynamicRole.objects.all():
        current = list(role.features or [])
        current_set = set(current)
        if not current_set:
            continue
        role_name_lower = (role.name or "").strip().lower()
        if role_name_lower == "teacher" and current_set.issubset(OLD_TEACHER_STARTER_SET | LEGACY_TEACHER_FEATURES | {"students.health_view", "students.health_manage"}):
            target = list(starter_by_name["teacher"])
            if "students.health_view" in current_set:
                target.append("students.health_view")
            if "students.health_manage" in current_set:
                target.extend(["students.health_view", "students.health_create", "students.health_edit", "students.health_update", "students.health_delete", "students.health_export"])
            role.features = normalize_feature_list(target)
        elif role_name_lower == "principal / admin" and "academics.is_teacher" not in current_set and any(k in LEGACY_BUNDLE_KEYS for k in current_set):
            role.features = normalize_feature_list(starter_by_name["principal / admin"])
        else:
            expanded = expand_for_matrix_selection(current_set)
            if "academics.is_teacher" in expanded or "academics.attendance_mark" in expanded:
                expanded.add("academics.teacher_app_access")
                expanded.add("academics.teacher_dashboard_view")
                expanded.add("academics.division_students_view")
            role.features = [k for k in ALL_FEATURE_KEYS if k in expanded]
        role.save(update_fields=["features"])

    for ap in UserAccessProfile.objects.select_related("user__profile").all():
        if ap.is_master_admin:
            continue
        current = list(ap.granted_features or [])
        if not current:
            continue
        current_set = set(current)
        expanded = expand_for_matrix_selection(current_set)
        profile = getattr(ap.user, "profile", None)
        if "academics.is_teacher" in expanded or (profile and profile.role == "TEACHER"):
            # Upgrade legacy teacher override lists without unexpectedly stripping previous teacher capabilities
            if current_set.issuperset(OLD_TEACHER_STARTER_SET):
                expanded.update(starter_by_name["teacher"])
            else:
                expanded.add("academics.teacher_app_access")
                expanded.add("academics.teacher_dashboard_view")
                expanded.add("academics.division_students_view")
                expanded.update(
                    {
                        "students.profile_academic_view",
                        "students.profile_parent_view",
                        "students.profile_contact_view",
                        "students.profile_fees_view",
                    }
                )
        ap.granted_features = [k for k in ALL_FEATURE_KEYS if k in expanded]
        ap.save(update_fields=["granted_features"])


class Migration(migrations.Migration):

    dependencies = [
        ("super_admin", "0019_platformnotification"),
    ]

    operations = [
        migrations.RunPython(upgrade_permissions_forward, migrations.RunPython.noop),
    ]
