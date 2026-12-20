"""Central Granular Feature Permission Registry for UltraCoachMatrix.

Every key here maps strictly to real, existing modules and routes inside this
single-branch school management platform.
"""

from collections import OrderedDict

FEATURE_GROUPS = (
    {
        "key": "students",
        "label": "Students & Admissions",
        "icon": "bi-person-vcard",
        "color": "teal",
        "description": "Student directory, registration, certificates, ID cards, documents, and promotions.",
        "features": (
            {
                "key": "students.view",
                "label": "View Student Directory & Student Profile",
                "hint": "Access student list, enrollments overview, admission form print, and student dashboards.",
            },
            {
                "key": "students.manage",
                "label": "Add & Edit Student Registration / Guardian Info",
                "hint": "Create, edit, bulk import, and manage student admissions, guardians, and enrollments.",
            },
            {
                "key": "students.documents",
                "label": "Generate / View Certificates, ID Cards & Documents",
                "hint": "Generate, print, or cancel TC & Bonafide certificates, ID cards, and stored documents.",
            },
            {
                "key": "students.promotion",
                "label": "Manage Student Promotions",
                "hint": "Promote students across classes, divisions, and academic sessions.",
            },
            {
                "key": "students.health_view",
                "label": "View & Export Student Height & Weight Records",
                "hint": "View First & Second Term height/weight records and export A4 PDF/Excel sheets. Can be granted to a particular teacher for the Teacher Portal.",
            },
            {
                "key": "students.health_manage",
                "label": "Record & Edit Student Height & Weight (Term 1 & Term 2)",
                "hint": "Add, bulk-enter, edit, and clear student height/weight records. Can be granted to a particular teacher for the Teacher Portal.",
            },
        ),
    },
    {
        "key": "academics",
        "label": "Academics, Attendance & Classes",
        "icon": "bi-mortarboard",
        "color": "indigo",
        "description": "Classes, divisions, subjects, timetables, attendance registers, homework, and teaching faculty flag.",
        "features": (
            {
                "key": "academics.classes",
                "label": "Manage Classes, Divisions, Subjects & Sessions",
                "hint": "Create, edit, delete, or copy Classes, Divisions, and Subjects.",
            },
            {
                "key": "academics.timetable",
                "label": "View & Manage Division Timetables",
                "hint": "Configure weekly division timetable schedules.",
            },
            {
                "key": "academics.attendance_view",
                "label": "View & Export Student Attendance Reports",
                "hint": "Open attendance registers, daily analytics, and Excel/PDF exports.",
            },
            {
                "key": "academics.attendance_mark",
                "label": "Mark & Update Student Attendance",
                "hint": "Save and update daily student attendance status across divisions.",
            },
            {
                "key": "academics.homework",
                "label": "Create & Manage Homework Assignments",
                "hint": "Create, edit, delete, and review class or division homework.",
            },
            {
                "key": "academics.is_teacher",
                "label": "Appear as Teacher / Class Teacher in Academic Dropdowns",
                "hint": "Include this user in Division Teacher and Report Card Subject Teacher dropdowns (never auto-granted to Master Admins).",
            },
        ),
    },
    {
        "key": "exams",
        "label": "Exams, Report Cards & Results",
        "icon": "bi-journal-check",
        "color": "violet",
        "description": "Online exams, Report Card Generator, blueprints, marks entry, and result publishing.",
        "features": (
            {
                "key": "exams.setup",
                "label": "Manage Exams, Report Cards, Blueprints & Grade Rules",
                "hint": "Configure online exams/questions, report card assessments, class blueprints, teacher allocations, and grade scales.",
            },
            {
                "key": "exams.marks_entry",
                "label": "View Completion & Enter / Edit Marks",
                "hint": "Monitor completion dashboard and enter or edit assessment marks.",
            },
            {
                "key": "exams.publish",
                "label": "View, Print & Publish Exam Results / Report Cards",
                "hint": "Generate results, export Excel/PDF report cards, toggle visibility, publish, or lock/unlock results.",
            },
        ),
    },
    {
        "key": "fees",
        "label": "Fees, Expenses & Accounts",
        "icon": "bi-wallet2",
        "color": "emerald",
        "description": "Access gating for existing fee structures, receipts, concessions, corrections, and expenses.",
        "features": (
            {
                "key": "fees.view",
                "label": "View Fee Categories, Invoices, Ledger & Receipts",
                "hint": "View student fee ledgers, categories, expenses list, and view/print payment receipts.",
            },
            {
                "key": "fees.collect",
                "label": "Collect Fees, Add Student Fees & Record Expenses",
                "hint": "Collect student fee payments, create fee invoices/categories, and record/edit expenses.",
            },
            {
                "key": "fees.concession",
                "label": "Apply Fee Discounts / Concessions",
                "hint": "Use fee discount / concession fields during student enrollment.",
            },
            {
                "key": "fees.cancel_refund",
                "label": "Correct / Void Receipts & Delete Expenses",
                "hint": "Edit/void fee receipts, delete expenses, and permanently purge expense bin records.",
            },
        ),
    },
    {
        "key": "operations",
        "label": "Front Office & Communication",
        "icon": "bi-megaphone",
        "color": "orange",
        "description": "Admission enquiries (Leads), Visitor registers, and Institute Notices.",
        "features": (
            {
                "key": "operations.front_office_view",
                "label": "View Leads & Visitor Logs",
                "hint": "View and export admission enquiries (leads) and front-desk visitor records.",
            },
            {
                "key": "operations.front_office_manage",
                "label": "Manage & Convert Leads & Visitor Logs",
                "hint": "Create, update, delete leads/visitors and convert leads into students.",
            },
            {
                "key": "operations.notices_view",
                "label": "View Institute Notices",
                "hint": "View published and draft notices.",
            },
            {
                "key": "operations.notices_manage",
                "label": "Create, Publish & Delete Notices",
                "hint": "Compose, edit, push to app, and delete institute notices.",
            },
        ),
    },
    {
        "key": "reports_admin",
        "label": "Reports & Administration",
        "icon": "bi-shield-lock",
        "color": "blue",
        "description": "Analytics reports, user accounts, dynamic roles, school settings, and audit logs.",
        "features": (
            {
                "key": "reports.view",
                "label": "View & Export School Financial & Academic Reports",
                "hint": "Access Reports Center, P&L, Fee Collection, Student Admissions, and Inactive Students reports.",
            },
            {
                "key": "admin.users",
                "label": "Create, Edit, Deactivate Users & Assign Feature Permissions",
                "hint": "Manage non-master staff logins, teachers, custom feature overrides, and active status.",
            },
            {
                "key": "admin.roles",
                "label": "Create, Clone, Edit & Delete Dynamic Role Templates",
                "hint": "Manage reusable Dynamic Role templates for the institute.",
            },
            {
                "key": "admin.settings",
                "label": "Manage School Profile, Print Templates, Sessions & Billing",
                "hint": "Update school profile, custom print HTML templates, academic sessions, and billing.",
            },
            {
                "key": "admin.audit_logs",
                "label": "View Role & Permission Change Logs",
                "hint": "Inspect audit logs for Dynamic Role and User Access updates.",
            },
        ),
    },
)

ALL_FEATURE_KEYS = tuple(
    feature["key"]
    for group in FEATURE_GROUPS
    for feature in group["features"]
)

ALL_FEATURE_KEY_SET = frozenset(ALL_FEATURE_KEYS)

FEATURE_LABELS = OrderedDict(
    (feature["key"], feature["label"])
    for group in FEATURE_GROUPS
    for feature in group["features"]
)

FEATURE_HINTS = OrderedDict(
    (feature["key"], feature["hint"])
    for group in FEATURE_GROUPS
    for feature in group["features"]
)

FEATURE_GROUP_BY_KEY = {
    feature["key"]: group["label"]
    for group in FEATURE_GROUPS
    for feature in group["features"]
}

# Safe baseline sets ONLY used when an existing user has no UserAccessProfile yet.
LEGACY_ACCOUNTANT_FEATURES = frozenset(
    {
        "students.view",
        "academics.classes",
        "fees.view",
        "fees.collect",
        "fees.concession",
        "operations.front_office_view",
        "reports.view",
    }
)

LEGACY_TEACHER_FEATURES = frozenset(
    {
        "academics.is_teacher",
        "academics.attendance_view",
        "academics.attendance_mark",
        "academics.homework",
        "exams.marks_entry",
        "operations.notices_view",
    }
)

# Optional features that can be granted to individual Teachers while keeping them in the Teacher Portal.
TEACHER_PORTAL_OPTIONAL_FEATURES = frozenset(
    {
        "students.health_view",
        "students.health_manage",
    }
)

# Features beyond Teacher portal that indicate the user should open Institute Panel by default.
INSTITUTE_PANEL_FEATURE_KEYS = frozenset(
    ALL_FEATURE_KEY_SET - LEGACY_TEACHER_FEATURES - TEACHER_PORTAL_OPTIONAL_FEATURES
)

STARTER_ROLE_DEFINITIONS = (
    {
        "name": "Principal / Admin",
        "description": "Full school academic, student, fee, communication, and reporting template (excludes teacher dropdown flag unless added per user).",
        "features": [key for key in ALL_FEATURE_KEYS if key != "academics.is_teacher"],
    },
    {
        "name": "Teacher",
        "description": "Appears in Teacher / Class Teacher dropdowns and accesses attendance, homework, marks entry, and notices.",
        "features": [
            "academics.is_teacher",
            "academics.attendance_view",
            "academics.attendance_mark",
            "academics.homework",
            "exams.marks_entry",
            "operations.notices_view",
        ],
    },
    {
        "name": "Accountant",
        "description": "Manages fee collection, invoices, receipts, fee concessions, expenses, and financial reports.",
        "features": [
            "students.view",
            "academics.classes",
            "fees.view",
            "fees.collect",
            "fees.concession",
            "operations.front_office_view",
            "reports.view",
        ],
    },
    {
        "name": "Front Desk / Counselor",
        "description": "Handles student enquiries, visitors, admissions, and general directory lookups.",
        "features": [
            "students.view",
            "students.manage",
            "students.documents",
            "operations.front_office_view",
            "operations.front_office_manage",
            "operations.notices_view",
        ],
    },
    {
        "name": "Exam Coordinator",
        "description": "Manages exams, report card blueprints, teacher allocations, marks verification, and result publishing.",
        "features": [
            "students.view",
            "academics.classes",
            "exams.setup",
            "exams.marks_entry",
            "exams.publish",
            "reports.view",
        ],
    },
)


def normalize_feature_list(raw_features, *, allowed_keys=None):
    """Return canonical, deduplicated, validated feature keys in registry order."""
    if raw_features is None:
        return []
    if isinstance(raw_features, str):
        raw_iterable = [raw_features]
    else:
        raw_iterable = list(raw_features)

    requested = {str(item).strip() for item in raw_iterable if str(item or "").strip()}
    permitted = ALL_FEATURE_KEY_SET if allowed_keys is None else (ALL_FEATURE_KEY_SET & set(allowed_keys))
    return [key for key in ALL_FEATURE_KEYS if key in requested and key in permitted]
