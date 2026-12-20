from django import template

from permissions import (
    FEATURE_LABELS,
    user_active_feature_set,
    user_has_features,
    user_is_full_admin,
    user_is_teaching_faculty,
    user_role_display,
)

register = template.Library()


@register.filter(name="has_feature")
def has_feature_filter(user, feature_key):
    if not feature_key:
        return False
    return user_has_features(user, (str(feature_key).strip(),))


@register.simple_tag(name="has_any_feature")
def has_any_feature_tag(user, *feature_keys):
    return user_has_features(user, feature_keys, require_all=False)


@register.simple_tag(name="has_all_features")
def has_all_features_tag(user, *feature_keys):
    return user_has_features(user, feature_keys, require_all=True)


@register.filter(name="is_full_admin")
def is_full_admin_filter(user):
    return user_is_full_admin(user)


@register.filter(name="is_teaching_faculty")
def is_teaching_faculty_filter(user):
    return user_is_teaching_faculty(user)


@register.filter(name="role_display")
def role_display_filter(user):
    return user_role_display(user)


@register.filter(name="active_feature_count")
def active_feature_count_filter(user):
    return len(user_active_feature_set(user))


@register.filter(name="feature_label")
def feature_label_filter(key):
    return FEATURE_LABELS.get(key, key)
