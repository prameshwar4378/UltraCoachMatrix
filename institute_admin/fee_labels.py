def format_division_with_class(batch, courses=None, fallback_course=None):
    """Return 'Division (Class 1, ...)' when linked classes exist, else 'Division'."""
    if not batch:
        if fallback_course and getattr(fallback_course, "name", None):
            return (fallback_course.name or "").strip()
        return ""

    class_names = []
    if courses is not None:
        for course in courses:
            name = (getattr(course, "name", "") or "").strip()
            if name and name not in class_names:
                class_names.append(name)

    if not class_names and fallback_course and getattr(fallback_course, "name", None):
        fallback_name = (fallback_course.name or "").strip()
        if fallback_name:
            class_names.append(fallback_name)

    if not class_names:
        for course in batch.courses.all():
            name = (getattr(course, "name", "") or "").strip()
            if name and name not in class_names:
                class_names.append(name)

    batch_name = (getattr(batch, "name", "") or "").strip()
    if not class_names:
        return batch_name
    if not batch_name:
        return ", ".join(class_names)
    return f"{batch_name} ({', '.join(class_names)})"


def format_enrollment_division_with_class(enrollment):
    """Format an enrollment's division together with its enrolled/linked class names."""
    if not enrollment or not getattr(enrollment, "batch_id", None):
        return ""
    return format_division_with_class(enrollment.batch, courses=enrollment.courses.all())


def format_enrollment_fee_title(enrollment, suffix="Fee", max_length=120):
    """Build an invoice title containing both division and class names."""
    suffix_clean = (suffix or "").strip()
    if not enrollment or not getattr(enrollment, "batch_id", None):
        return f"Enrollment {suffix_clean}".strip() if suffix_clean else "Enrollment"
    division_label = format_enrollment_division_with_class(enrollment)
    if not division_label:
        return f"Enrollment {suffix_clean}".strip() if suffix_clean else "Enrollment"
    title_suffix = f" {suffix_clean}" if suffix_clean else ""
    if max_length and len(division_label) + len(title_suffix) > max_length:
        allowed_len = max(max_length - len(title_suffix), 1)
        division_label = division_label[:allowed_len].rstrip()
    return f"{division_label}{title_suffix}"


def format_invoice_title_with_class(invoice):
    """Enrich stored division-only invoice titles with class names without altering DB records."""
    if not invoice:
        return ""
    raw_title = (getattr(invoice, "title", "") or "").strip()
    batch = getattr(invoice, "batch", None)
    courses = None
    fallback_course = getattr(invoice, "course", None)
    if getattr(invoice, "enrollment_id", None) and getattr(invoice.enrollment, "batch_id", None):
        batch = invoice.enrollment.batch
        courses = invoice.enrollment.courses.all()
    if not batch:
        return raw_title

    division_label = format_division_with_class(
        batch,
        courses=courses,
        fallback_course=fallback_course,
    )
    batch_name = (getattr(batch, "name", "") or "").strip()
    if not division_label or division_label == batch_name:
        return raw_title

    if not raw_title:
        return f"{division_label} Fee"
    if division_label.lower() in raw_title.lower():
        return raw_title
    if batch_name and raw_title == batch_name:
        return division_label
    if batch_name and raw_title.startswith(f"{batch_name} "):
        remainder = raw_title[len(batch_name):]
        return f"{division_label}{remainder}"
    return raw_title
