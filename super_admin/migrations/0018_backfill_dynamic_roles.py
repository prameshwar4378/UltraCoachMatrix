from django.db import migrations


def backfill_dynamic_roles(apps, schema_editor):
    from permissions.service import backfill_institute_rbac

    Institute = apps.get_model("super_admin", "Institute")
    DynamicRole = apps.get_model("super_admin", "DynamicRole")
    UserAccessProfile = apps.get_model("super_admin", "UserAccessProfile")
    UserProfile = apps.get_model("super_admin", "UserProfile")

    for institute in Institute.objects.all().order_by("pk"):
        backfill_institute_rbac(
            institute,
            DynamicRoleModel=DynamicRole,
            UserAccessProfileModel=UserAccessProfile,
            UserProfileModel=UserProfile,
        )


def noop_reverse(apps, schema_editor):
    pass


class Migration(migrations.Migration):
    dependencies = [
        ("super_admin", "0017_add_dynamic_roles_and_access_profiles"),
    ]

    operations = [
        migrations.RunPython(backfill_dynamic_roles, noop_reverse),
    ]
