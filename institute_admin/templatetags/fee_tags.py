from django import template

from institute_admin.fee_labels import (
    format_enrollment_division_with_class,
    format_invoice_title_with_class,
)

register = template.Library()


@register.filter(name="invoice_display_title")
def invoice_display_title_filter(invoice):
    """Return invoice title enriched with class and division when linked to a division."""
    return format_invoice_title_with_class(invoice)


@register.filter(name="enrollment_division_with_class")
def enrollment_division_with_class_filter(enrollment):
    """Return enrollment division formatted with its class names."""
    return format_enrollment_division_with_class(enrollment)
