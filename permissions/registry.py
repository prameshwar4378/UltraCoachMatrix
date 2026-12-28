"""Central Granular Feature & Action Permission Registry for UltraCoachMatrix.

Every permission key maps strictly to real, existing modules and actions across
the Institute Web Portal, Teacher Web Portal, Report Card Engine, and Teacher Android App.
"""

from collections import OrderedDict


# Action display metadata used by the Feature Permissions Matrix toggle bar.
ACTION_BADGE_META = {
    "view": {"short": "View", "icon": "bi-eye", "tone": "view"},
    "create": {"short": "Add / Create", "icon": "bi-plus-circle", "tone": "create"},
    "edit": {"short": "Edit", "icon": "bi-pencil", "tone": "edit"},
    "update": {"short": "Update", "icon": "bi-arrow-repeat", "tone": "update"},
    "delete": {"short": "Delete", "icon": "bi-trash3", "tone": "delete"},
    "publish": {"short": "Publish", "icon": "bi-broadcast", "tone": "publish"},
    "export": {"short": "Export", "icon": "bi-download", "tone": "export"},
    "toggle": {"short": "Enable", "icon": "bi-toggle-on", "tone": "toggle"},
}


FEATURE_GROUPS = (
    {
        "key": "students",
        "label": "Students, Profiles & Health",
        "icon": "bi-person-vcard",
        "color": "teal",
        "description": "Student directory, mobile profile sections, admissions, certificates, promotions, and height/weight growth.",
        "features": (
            # --- Student Directory & Profile Visibility ---
            {
                "key": "students.view",
                "label": "View Student Directory & Admission Profile",
                "hint": "Access school-wide student list, enrollments overview, admission form print, and student dashboards.",
                "module": "student_directory",
                "module_label": "Student Directory & Admissions",
                "module_hint": "Control student list access, admission registration, profile edits, status updates, and deletion.",
                "action": "view",
                "action_label": "View Directory",
            },
            {
                "key": "students.create",
                "label": "Add / Register Students & Bulk Import",
                "hint": "Create new student admissions, dummy enrollments, and bulk import student spreadsheets.",
                "module": "student_directory",
                "action": "create",
                "action_label": "Add / Create",
            },
            {
                "key": "students.edit",
                "label": "Edit Student Basic, Education & Guardian Info",
                "hint": "Modify student personal, educational, and parent/guardian details.",
                "module": "student_directory",
                "action": "edit",
                "action_label": "Edit",
            },
            {
                "key": "students.update",
                "label": "Update Student Enrollment & Division Status",
                "hint": "Update student enrollment class, division assignment, or active enrollment status.",
                "module": "student_directory",
                "action": "update",
                "action_label": "Update",
            },
            {
                "key": "students.delete",
                "label": "Delete Student Records & Enrollments",
                "hint": "Delete student profiles, student details, or active enrollment records.",
                "module": "student_directory",
                "action": "delete",
                "action_label": "Delete",
            },
            {
                "key": "students.export",
                "label": "Export Student Lists & Print Admission Forms",
                "hint": "Download student Excel exports and printable student admission forms.",
                "module": "student_directory",
                "action": "export",
                "action_label": "Export",
            },
            {
                "key": "students.manage",
                "label": "Full Student Registration & Guardian Management",
                "hint": "Legacy bundle granting student create, edit, update, and delete actions.",
                "module": "student_directory",
                "action": "update",
                "is_legacy_bundle": True,
            },
            # --- Student Profile Sections (Teacher App & Mobile) ---
            {
                "key": "academics.division_students_view",
                "label": "View Assigned Division Students & Profiles (Teacher App)",
                "hint": "Open assigned division rosters and student profiles in the Teacher Android App.",
                "module": "student_profile_sections",
                "module_label": "Student Profile Visibility (Teacher App)",
                "module_hint": "Fine-tune which sensitive sections appear inside the Teacher App Student Profile.",
                "action": "view",
                "action_label": "View Roster",
            },
            {
                "key": "students.profile_academic_view",
                "label": "View Academic & Attendance Overview in Profile",
                "hint": "Show attendance percentage, homework counts, and exam score averages on Student Profile.",
                "module": "student_profile_sections",
                "action": "view",
                "action_label": "View Academics",
            },
            {
                "key": "students.profile_parent_view",
                "label": "View Parent / Guardian Info in Profile",
                "hint": "Show father, mother, and guardian names, relations, and occupations on Student Profile.",
                "module": "student_profile_sections",
                "action": "view",
                "action_label": "View Parents",
            },
            {
                "key": "students.profile_contact_view",
                "label": "View Student Contact & Address Details",
                "hint": "Show phone, email, address, Call, Email, and Copy ID quick actions on Student Profile.",
                "module": "student_profile_sections",
                "action": "view",
                "action_label": "View Contact",
            },
            {
                "key": "students.profile_fees_view",
                "label": "View Student Fees Summary in Profile",
                "hint": "Display due balance, fee breakup, and recent receipts inside Teacher App Student Profile.",
                "module": "student_profile_sections",
                "action": "view",
                "action_label": "View Fees",
            },
            # --- Certificates, ID Cards & Documents ---
            {
                "key": "students.documents_view",
                "label": "View Certificates, ID Cards & Documents",
                "hint": "View stored student documents, Transfer Certificates, and Bonafide certificates.",
                "module": "student_documents",
                "module_label": "Certificates, ID Cards & Documents",
                "module_hint": "Control document viewing, generation, updates, and cancellations.",
                "action": "view",
                "action_label": "View",
            },
            {
                "key": "students.documents_create",
                "label": "Generate TC / Bonafide & Upload Documents",
                "hint": "Generate new TC/Bonafide certificates, print copies, and upload student documents.",
                "module": "student_documents",
                "action": "create",
                "action_label": "Create / Generate",
            },
            {
                "key": "students.documents_update",
                "label": "Update ID Cards & Certificate Details",
                "hint": "Update student ID card flags and issued certificate fields.",
                "module": "student_documents",
                "action": "update",
                "action_label": "Update",
            },
            {
                "key": "students.documents_delete",
                "label": "Cancel Certificates & Delete Documents",
                "hint": "Cancel issued TC/Bonafide certificates or delete uploaded documents.",
                "module": "student_documents",
                "action": "delete",
                "action_label": "Delete / Cancel",
            },
            {
                "key": "students.documents",
                "label": "Generate / View Certificates, ID Cards & Documents",
                "hint": "Legacy bundle granting full certificates, ID cards, and document actions.",
                "module": "student_documents",
                "action": "update",
                "is_legacy_bundle": True,
            },
            # --- Promotions ---
            {
                "key": "students.promotion",
                "label": "Promote Students Across Classes & Sessions",
                "hint": "Bulk promote students to the next class, division, and academic session.",
                "module": "student_promotion",
                "module_label": "Student Promotions",
                "module_hint": "Allow promoting students to next academic sessions and divisions.",
                "action": "update",
                "action_label": "Promote / Update",
            },
            # --- Height, Weight & Growth ---
            {
                "key": "students.health_view",
                "label": "View Student Height & Weight Records",
                "hint": "View First & Second Term height, weight, BMI, and previous academic year growth.",
                "module": "student_health",
                "module_label": "Student Height, Weight & Growth",
                "module_hint": "Granular control for viewing, adding, editing, updating, deleting, and exporting height/weight records.",
                "action": "view",
                "action_label": "View",
            },
            {
                "key": "students.health_create",
                "label": "Add Height & Weight Measurements",
                "hint": "Record new Term 1 / Term 2 height and weight measurements for students.",
                "module": "student_health",
                "action": "create",
                "action_label": "Create / Add",
            },
            {
                "key": "students.health_edit",
                "label": "Edit Height, Weight & Remarks",
                "hint": "Edit existing student height, weight, measured date, and health remarks.",
                "module": "student_health",
                "action": "edit",
                "action_label": "Edit",
            },
            {
                "key": "students.health_update",
                "label": "Bulk Update Term Health Sheets",
                "hint": "Update division-level bulk height and weight entry sheets.",
                "module": "student_health",
                "action": "update",
                "action_label": "Update",
            },
            {
                "key": "students.health_delete",
                "label": "Delete / Clear Height & Weight Records",
                "hint": "Clear or delete saved height/weight sheets and term entries.",
                "module": "student_health",
                "action": "delete",
                "action_label": "Delete",
            },
            {
                "key": "students.health_export",
                "label": "Export Height & Weight PDF / Excel Sheets",
                "hint": "Export A4 PDF and Excel height/weight class comparison sheets.",
                "module": "student_health",
                "action": "export",
                "action_label": "Export",
            },
            {
                "key": "students.health_manage",
                "label": "Record & Edit Student Height & Weight (Legacy Bundle)",
                "hint": "Legacy bundle granting full create, edit, update, delete, and export on height/weight.",
                "module": "student_health",
                "action": "update",
                "is_legacy_bundle": True,
            },
        ),
    },
    {
        "key": "academics",
        "label": "Teacher App, Attendance & Homework",
        "icon": "bi-mortarboard",
        "color": "indigo",
        "description": "Teacher Android App login, division scope, faculty flag, attendance, homework, classes, and timetables.",
        "features": (
            # --- Teacher App Access & Scope ---
            {
                "key": "academics.teacher_app_access",
                "label": "Teacher Android App Login Access",
                "hint": "Allow this account to sign in and operate inside the Teacher Android Application.",
                "module": "teacher_app_flags",
                "module_label": "Teacher Android App & Faculty Access",
                "module_hint": "Control Android app login, dashboard summary, multi-division visibility, and teacher dropdown listing.",
                "action": "toggle",
                "action_label": "Android App Login",
            },
            {
                "key": "academics.teacher_dashboard_view",
                "label": "View Teacher App Dashboard, KPIs & Today Updates",
                "hint": "Display live stats, birthday reminders, agenda, and quick actions on Teacher App home.",
                "module": "teacher_app_flags",
                "action": "view",
                "action_label": "View Dashboard",
            },
            {
                "key": "academics.all_divisions_view",
                "label": "Access All School Divisions in Teacher App",
                "hint": "View all active school divisions (not limited to personally assigned batches); ideal for Coordinators or Principals.",
                "module": "teacher_app_flags",
                "action": "view",
                "action_label": "All Divisions Scope",
            },
            {
                "key": "academics.is_teacher",
                "label": "Appear as Teacher / Class Teacher in Academic Dropdowns",
                "hint": "Include this user in Division Teacher and Report Card Subject Teacher dropdowns (never auto-granted to Master Admins).",
                "module": "teacher_faculty_flag",
                "module_label": "Teaching Faculty Dropdown Flag",
                "module_hint": "Controls whether this user appears as a selectable teacher in division & subject assignments.",
                "action": "toggle",
                "action_label": "Teacher Dropdown Flag",
            },
            # --- Attendance ---
            {
                "key": "academics.attendance_view",
                "label": "View Student Attendance Registers & Analytics",
                "hint": "Open daily attendance registers, Present/Absent/Late filters, and summaries.",
                "module": "attendance",
                "module_label": "Student Attendance",
                "module_hint": "Control viewing, marking fresh attendance, editing/updating saved rows, and exporting sheets.",
                "action": "view",
                "action_label": "View",
            },
            {
                "key": "academics.attendance_mark",
                "label": "Mark Daily Student Attendance",
                "hint": "Mark and save new daily student attendance rows across divisions.",
                "module": "attendance",
                "action": "create",
                "action_label": "Mark / Add",
            },
            {
                "key": "academics.attendance_update",
                "label": "Edit / Update Saved Attendance",
                "hint": "Modify previously saved attendance status and teacher remarks/notes.",
                "module": "attendance",
                "action": "update",
                "action_label": "Edit / Update",
            },
            {
                "key": "academics.attendance_export",
                "label": "Export Student Attendance Reports (PDF / Excel)",
                "hint": "Export attendance registers and summaries to PDF or Excel.",
                "module": "attendance",
                "action": "export",
                "action_label": "Export",
            },
            # --- Homework ---
            {
                "key": "academics.homework_view",
                "label": "View Homework & Attachments",
                "hint": "Browse homework assignments, open/due/overdue filters, and view attached files.",
                "module": "homework",
                "module_label": "Homework Assignments",
                "module_hint": "Separate View, Create, Edit, Update, and Delete controls for homework.",
                "action": "view",
                "action_label": "View",
            },
            {
                "key": "academics.homework_create",
                "label": "Create / Assign New Homework",
                "hint": "Assign new division/subject homework with optional camera or gallery attachments.",
                "module": "homework",
                "action": "create",
                "action_label": "Create",
            },
            {
                "key": "academics.homework_edit",
                "label": "Edit Homework Title, Due Date & Instructions",
                "hint": "Modify homework text, due date, and assignment instructions.",
                "module": "homework",
                "action": "edit",
                "action_label": "Edit",
            },
            {
                "key": "academics.homework_update",
                "label": "Update Homework Attachments & Reassign Division",
                "hint": "Upload/remove homework attachments and change division/subject targeting.",
                "module": "homework",
                "action": "update",
                "action_label": "Update",
            },
            {
                "key": "academics.homework_delete",
                "label": "Delete Homework Assignments",
                "hint": "Permanently delete homework assignments.",
                "module": "homework",
                "action": "delete",
                "action_label": "Delete",
            },
            {
                "key": "academics.homework",
                "label": "Create & Manage Homework Assignments (Legacy Bundle)",
                "hint": "Legacy bundle granting full homework view, create, edit, update, and delete.",
                "module": "homework",
                "action": "update",
                "is_legacy_bundle": True,
            },
            # --- Classes, Divisions & Subjects ---
            {
                "key": "academics.classes_view",
                "label": "View Classes, Divisions & Subjects",
                "hint": "View academic classes, divisions, subjects, and assigned teachers.",
                "module": "classes",
                "module_label": "Classes, Divisions & Subjects",
                "module_hint": "Control web/admin setup of classes, divisions, and subjects.",
                "action": "view",
                "action_label": "View",
            },
            {
                "key": "academics.classes_create",
                "label": "Create & Copy Classes, Divisions & Subjects",
                "hint": "Create classes, bulk classes, subjects, and copy divisions across sessions.",
                "module": "classes",
                "action": "create",
                "action_label": "Create",
            },
            {
                "key": "academics.classes_update",
                "label": "Edit / Update Classes, Divisions & Subjects",
                "hint": "Update class names, division capacity, subjects, and assigned faculty.",
                "module": "classes",
                "action": "update",
                "action_label": "Edit / Update",
            },
            {
                "key": "academics.classes_delete",
                "label": "Delete Classes, Divisions & Subjects",
                "hint": "Delete classes, divisions, or subjects.",
                "module": "classes",
                "action": "delete",
                "action_label": "Delete",
            },
            {
                "key": "academics.classes",
                "label": "Manage Classes, Divisions, Subjects & Sessions (Legacy Bundle)",
                "hint": "Legacy bundle granting full classes, divisions, and subjects management.",
                "module": "classes",
                "action": "update",
                "is_legacy_bundle": True,
            },
            # --- Timetables ---
            {
                "key": "academics.timetable_view",
                "label": "View Division Timetables",
                "hint": "Inspect weekly class/division timetable schedules.",
                "module": "timetable",
                "module_label": "Division Timetables",
                "module_hint": "View and configure weekly division timetables.",
                "action": "view",
                "action_label": "View",
            },
            {
                "key": "academics.timetable_update",
                "label": "Edit / Update Division Timetables",
                "hint": "Create, edit, and update weekly division timetable schedules.",
                "module": "timetable",
                "action": "update",
                "action_label": "Edit / Update",
            },
            {
                "key": "academics.timetable",
                "label": "View & Manage Division Timetables (Legacy Bundle)",
                "hint": "Legacy bundle granting full timetable view and update.",
                "module": "timetable",
                "action": "update",
                "is_legacy_bundle": True,
            },
        ),
    },
    {
        "key": "exams",
        "label": "Exams, Class Tests, Results & Report Cards",
        "icon": "bi-journal-check",
        "color": "violet",
        "description": "Online exams, MCQ question banks, class tests, submissions review, results, and report card marks.",
        "features": (
            # --- Online Exams ---
            {
                "key": "exams.exam_view",
                "label": "View Online Exams",
                "hint": "View draft and published online exams, schedules, and instructions.",
                "module": "online_exams",
                "module_label": "Online Exams",
                "module_hint": "Control viewing, creating, editing, updating/duplicating, deleting, and publishing exams.",
                "action": "view",
                "action_label": "View",
            },
            {
                "key": "exams.exam_create",
                "label": "Create Online Exams",
                "hint": "Create new online exams and duplicate existing exams.",
                "module": "online_exams",
                "action": "create",
                "action_label": "Create",
            },
            {
                "key": "exams.exam_edit",
                "label": "Edit Online Exam Details",
                "hint": "Edit exam title, exam date, duration, and instructions.",
                "module": "online_exams",
                "action": "edit",
                "action_label": "Edit",
            },
            {
                "key": "exams.exam_update",
                "label": "Update Online Exam Settings & Rough Work Rules",
                "hint": "Update division/subject mapping, rough work upload rules, and settings.",
                "module": "online_exams",
                "action": "update",
                "action_label": "Update",
            },
            {
                "key": "exams.exam_delete",
                "label": "Delete Online Exams",
                "hint": "Delete online exams and associated schedules.",
                "module": "online_exams",
                "action": "delete",
                "action_label": "Delete",
            },
            {
                "key": "exams.exam_publish",
                "label": "Publish Online Exams to Students",
                "hint": "Publish exams so students can start attempting them.",
                "module": "online_exams",
                "action": "publish",
                "action_label": "Publish",
            },
            # --- Exam Questions ---
            {
                "key": "exams.question_view",
                "label": "View Exam Questions & Options",
                "hint": "Inspect question lists, options, images, and marks for an exam.",
                "module": "exam_questions",
                "module_label": "Exam Question Bank",
                "module_hint": "Granular View, Add/Import, Edit, Update, and Delete controls for MCQ questions.",
                "action": "view",
                "action_label": "View",
            },
            {
                "key": "exams.question_create",
                "label": "Create & Import Exam Questions",
                "hint": "Add MCQ questions, upload images, and bulk-import question templates.",
                "module": "exam_questions",
                "action": "create",
                "action_label": "Create / Import",
            },
            {
                "key": "exams.question_edit",
                "label": "Edit Question Text, Image & Choices",
                "hint": "Modify question text, uploaded diagrams, and option labels.",
                "module": "exam_questions",
                "action": "edit",
                "action_label": "Edit",
            },
            {
                "key": "exams.question_update",
                "label": "Update Question Marks, Order & Correct Answer",
                "hint": "Update question scoring weights, sort order, and correct answer key.",
                "module": "exam_questions",
                "action": "update",
                "action_label": "Update",
            },
            {
                "key": "exams.question_delete",
                "label": "Delete Exam Questions",
                "hint": "Remove questions from exams and resync exam total marks.",
                "module": "exam_questions",
                "action": "delete",
                "action_label": "Delete",
            },
            # --- Class Tests ---
            {
                "key": "exams.class_test_view",
                "label": "View Class Tests & Student Scores",
                "hint": "Browse class tests, pending/completed status, and entered scores.",
                "module": "class_tests",
                "module_label": "Class Tests & Offline Marks",
                "module_hint": "Separate controls for viewing tests, creating/editing/deleting tests, entering/updating marks, and exporting.",
                "action": "view",
                "action_label": "View",
            },
            {
                "key": "exams.class_test_create",
                "label": "Create Class Tests",
                "hint": "Schedule and create new class & division tests.",
                "module": "class_tests",
                "action": "create",
                "action_label": "Create",
            },
            {
                "key": "exams.class_test_edit",
                "label": "Edit Class Test Title, Date & Max Marks",
                "hint": "Edit class test metadata, date, description, and max marks.",
                "module": "class_tests",
                "action": "edit",
                "action_label": "Edit",
            },
            {
                "key": "exams.class_test_marks",
                "label": "Enter Class Test Marks",
                "hint": "Enter and update student numerical or absent (NA) class test marks.",
                "module": "class_tests",
                "action": "update",
                "action_label": "Update Marks",
            },
            {
                "key": "exams.class_test_update",
                "label": "Reassign Class Test Division / Subject",
                "hint": "Update class test division, subject, or mark updates.",
                "module": "class_tests",
                "action": "update",
                "is_legacy_bundle": True,
            },
            {
                "key": "exams.class_test_delete",
                "label": "Delete Class Tests",
                "hint": "Delete class tests and their entered marks.",
                "module": "class_tests",
                "action": "delete",
                "action_label": "Delete",
            },
            {
                "key": "exams.class_test_export",
                "label": "Export Class Test PDF & Excel Sheets",
                "hint": "Download class test mark sheets in PDF or Excel format.",
                "module": "class_tests",
                "action": "export",
                "action_label": "Export",
            },
            # --- Submissions ---
            {
                "key": "exams.submission_view",
                "label": "View Exam Submissions & Rough Work",
                "hint": "Inspect student attempts, pending vs submitted status, and rough work uploads.",
                "module": "submissions",
                "module_label": "Exam Submissions & Review",
                "module_hint": "Control submission viewing, answer grading/editing, force-submit, and attempt resets.",
                "action": "view",
                "action_label": "View",
            },
            {
                "key": "exams.submission_edit",
                "label": "Review & Edit Student Attempt Answers",
                "hint": "Open attempt review, adjust marked answers, and recalculate scores.",
                "module": "submissions",
                "action": "edit",
                "action_label": "Edit / Review",
            },
            {
                "key": "exams.submission_update",
                "label": "Force Submit Student Attempts",
                "hint": "Force-submit in-progress student exam attempts.",
                "module": "submissions",
                "action": "update",
                "action_label": "Force Submit",
            },
            {
                "key": "exams.submission_delete",
                "label": "Reset / Delete Student Attempts",
                "hint": "Delete an exam attempt and clear its result so the student can re-attempt.",
                "module": "submissions",
                "action": "delete",
                "action_label": "Reset / Delete",
            },
            # --- Exam Results ---
            {
                "key": "exams.result_view",
                "label": "View Exam Results, Scores & Ranks",
                "hint": "View submitted student scores, ranks, percentages, and detailed breakdown.",
                "module": "results",
                "module_label": "Exam Results & Visibility",
                "module_hint": "Control viewing exam results and publishing or hiding result visibility.",
                "action": "view",
                "action_label": "View",
            },
            {
                "key": "exams.result_publish",
                "label": "Publish Exam Results to Students",
                "hint": "Declare and publish exam results and trigger student notifications.",
                "module": "results",
                "action": "publish",
                "action_label": "Publish",
            },
            {
                "key": "exams.result_update",
                "label": "Hide / Unpublish Student Exam Results",
                "hint": "Hide published exam results from student view.",
                "module": "results",
                "action": "update",
                "action_label": "Hide / Update",
            },
            # --- Report Cards ---
            {
                "key": "exams.report_card_view",
                "label": "View Allocated Report Card Assessments",
                "hint": "View allocated report card subjects and marks completion progress in Teacher App/Web.",
                "module": "report_cards",
                "module_label": "Report Cards & Term Marks",
                "module_hint": "Separate View, Marks Entry, Blueprint Setup, and Publishing/Locking.",
                "action": "view",
                "action_label": "View",
            },
            {
                "key": "exams.report_card_marks",
                "label": "Enter & Update Report Card Subject Marks",
                "hint": "Enter and update allocated subject theory/component marks in open report cards.",
                "module": "report_cards",
                "action": "update",
                "action_label": "Update Marks",
            },
            {
                "key": "exams.report_card_setup",
                "label": "Setup Report Card Blueprints & Allocations",
                "hint": "Create report card assessments, class blueprints, grade scales, and teacher allocations.",
                "module": "report_cards",
                "action": "create",
                "action_label": "Setup / Edit",
            },
            {
                "key": "exams.report_card_publish",
                "label": "Generate, Print, Publish & Lock Report Cards",
                "hint": "Generate final report cards, print PDFs, publish to parents, and lock/reopen assessments.",
                "module": "report_cards",
                "action": "publish",
                "action_label": "Publish / Lock",
            },
            # --- Legacy Exam Bundles ---
            {
                "key": "exams.setup",
                "label": "Manage Exams, Report Cards, Blueprints & Grade Rules (Legacy)",
                "hint": "Legacy bundle granting full exam/question/class-test CRUD and report card setup.",
                "module": "online_exams",
                "action": "update",
                "is_legacy_bundle": True,
            },
            {
                "key": "exams.marks_entry",
                "label": "View Completion & Enter / Edit Marks (Legacy)",
                "hint": "Legacy bundle granting marks entry for class tests, report cards, and attempt review.",
                "module": "report_cards",
                "action": "update",
                "is_legacy_bundle": True,
            },
            {
                "key": "exams.publish",
                "label": "View, Print & Publish Exam Results / Report Cards (Legacy)",
                "hint": "Legacy bundle granting exam/result/report-card publishing and result exports.",
                "module": "results",
                "action": "publish",
                "is_legacy_bundle": True,
            },
        ),
    },
    {
        "key": "fees",
        "label": "Fees, Expenses & Accounts",
        "icon": "bi-wallet2",
        "color": "emerald",
        "description": "Access gating for fee structures, fee collection, concessions, receipt corrections, and school expenses.",
        "features": (
            {
                "key": "fees.view",
                "label": "View Fee Categories, Invoices, Ledger & Receipts",
                "hint": "View student fee ledgers, categories, and view/print payment receipts.",
                "module": "fee_management",
                "module_label": "Student Fees & Receipts",
                "module_hint": "Control fee ledger view, payment collection, concessions, and void/correction access.",
                "action": "view",
                "action_label": "View",
            },
            {
                "key": "fees.collect",
                "label": "Collect Fees, Add Student Fees & Categories",
                "hint": "Collect student fee payments and create fee invoices/categories.",
                "module": "fee_management",
                "action": "create",
                "action_label": "Create / Collect",
            },
            {
                "key": "fees.concession",
                "label": "Apply Fee Discounts / Concessions",
                "hint": "Apply or update fee discount / concession fields during student enrollment.",
                "module": "fee_management",
                "action": "update",
                "action_label": "Update Concession",
            },
            {
                "key": "fees.cancel_refund",
                "label": "Correct / Edit / Void Receipts",
                "hint": "Edit or void fee payment receipts.",
                "module": "fee_management",
                "action": "delete",
                "action_label": "Edit / Void",
            },
            {
                "key": "fees.expense_view",
                "label": "View & Export School Expenses",
                "hint": "View active expenses, expense bin history, and export Excel/CSV sheets.",
                "module": "expenses",
                "module_label": "Expenses & Expense Bin",
                "module_hint": "Separate View, Create, Edit, and Delete/Purge permissions for school expenses.",
                "action": "view",
                "action_label": "View",
            },
            {
                "key": "fees.expense_create",
                "label": "Record New Expenses",
                "hint": "Create and upload expense vouchers.",
                "module": "expenses",
                "action": "create",
                "action_label": "Create",
            },
            {
                "key": "fees.expense_edit",
                "label": "Edit / Update Expenses",
                "hint": "Modify existing school expense entries and attachments.",
                "module": "expenses",
                "action": "edit",
                "action_label": "Edit / Update",
            },
            {
                "key": "fees.expense_delete",
                "label": "Delete Expenses & Purge Expense Bin",
                "hint": "Soft-delete expenses to bin, remove documents, or permanently purge bin records.",
                "module": "expenses",
                "action": "delete",
                "action_label": "Delete / Purge",
            },
        ),
    },
    {
        "key": "operations",
        "label": "Communication & Front Office",
        "icon": "bi-megaphone",
        "color": "orange",
        "description": "Institute notices, Teacher App messaging, admission enquiries (Leads), and Visitor registers.",
        "features": (
            {
                "key": "operations.notices_view",
                "label": "View Institute Notices & Mark Read",
                "hint": "View published notices in Institute Panel, Teacher Portal, and Teacher App.",
                "module": "notices",
                "module_label": "Notices & App Messaging",
                "module_hint": "Control reading notices, composing/editing/deleting notices, and sending messages in Teacher App.",
                "action": "view",
                "action_label": "View Notices",
            },
            {
                "key": "operations.notices_create",
                "label": "Create Institute Notices",
                "hint": "Compose and publish new announcements to divisions, teachers, or parents.",
                "module": "notices",
                "action": "create",
                "action_label": "Create",
            },
            {
                "key": "operations.notices_edit",
                "label": "Edit / Update Institute Notices",
                "hint": "Edit existing announcements, push alerts, or update targeting.",
                "module": "notices",
                "action": "edit",
                "action_label": "Edit / Update",
            },
            {
                "key": "operations.notices_delete",
                "label": "Delete Institute Notices",
                "hint": "Delete institute notices.",
                "module": "notices",
                "action": "delete",
                "action_label": "Delete",
            },
            {
                "key": "operations.teacher_messages_send",
                "label": "Send Teacher App Messages",
                "hint": "Enable the Compose / Message button inside Teacher Android App Notices screen.",
                "module": "notices",
                "action": "create",
                "action_label": "Send App Messages",
            },
            {
                "key": "operations.notices_manage",
                "label": "Create, Publish & Delete Notices (Legacy Bundle)",
                "hint": "Legacy bundle granting create, edit, delete notices and Teacher App messages.",
                "module": "notices",
                "action": "update",
                "is_legacy_bundle": True,
            },
            {
                "key": "operations.front_office_view",
                "label": "View Leads & Visitor Logs",
                "hint": "View admission enquiries (leads) and front-desk visitor records.",
                "module": "front_office",
                "module_label": "Leads & Visitor Logs",
                "module_hint": "Control front-office enquiries and visitor log CRUD and exports.",
                "action": "view",
                "action_label": "View",
            },
            {
                "key": "operations.front_office_create",
                "label": "Add Leads & Visitor Entries",
                "hint": "Create new admission leads or visitor log entries.",
                "module": "front_office",
                "action": "create",
                "action_label": "Create",
            },
            {
                "key": "operations.front_office_edit",
                "label": "Edit Leads & Visitor Records",
                "hint": "Edit lead or visitor contact details and notes.",
                "module": "front_office",
                "action": "edit",
                "action_label": "Edit",
            },
            {
                "key": "operations.front_office_update",
                "label": "Convert Leads & Update Follow-up Status",
                "hint": "Update enquiry follow-ups and convert leads into enrolled students.",
                "module": "front_office",
                "action": "update",
                "action_label": "Update / Convert",
            },
            {
                "key": "operations.front_office_delete",
                "label": "Delete Leads & Visitor Logs",
                "hint": "Delete front-office lead and visitor entries.",
                "module": "front_office",
                "action": "delete",
                "action_label": "Delete",
            },
            {
                "key": "operations.front_office_export",
                "label": "Export Leads & Visitor Logs",
                "hint": "Download Excel/CSV exports for leads and visitors.",
                "module": "front_office",
                "action": "export",
                "action_label": "Export",
            },
            {
                "key": "operations.front_office_manage",
                "label": "Manage & Convert Leads & Visitor Logs (Legacy Bundle)",
                "hint": "Legacy bundle granting create, edit, convert, and delete for leads and visitors.",
                "module": "front_office",
                "action": "update",
                "is_legacy_bundle": True,
            },
            # --- WhatsApp Bridge ---
            {
                "key": "operations.whatsapp_view",
                "label": "View WhatsApp Bridge & Message Logs",
                "hint": "View institute WhatsApp connection status, templates, and message queue/logs.",
                "module": "whatsapp_bridge",
                "module_label": "WhatsApp Bridge & Templates",
                "module_hint": "Per-institute WhatsApp login (QR), auto/manual admission & fee alerts, and template manager.",
                "action": "view",
                "action_label": "View",
            },
            {
                "key": "operations.whatsapp_manage",
                "label": "Connect WhatsApp & Configure Auto/Manual Modes",
                "hint": "Scan QR login, disconnect WhatsApp, and configure automatic or manual send settings.",
                "module": "whatsapp_bridge",
                "action": "update",
                "action_label": "Connect / Settings",
            },
            {
                "key": "operations.whatsapp_templates",
                "label": "Manage WhatsApp Message Templates",
                "hint": "Create, edit, delete, and set default templates for admission, fees, and other purposes.",
                "module": "whatsapp_bridge",
                "action": "edit",
                "action_label": "Templates",
            },
            {
                "key": "operations.whatsapp_send",
                "label": "Send & Retry WhatsApp Messages",
                "hint": "Send manual/queued WhatsApp messages, payment receipts, and retry failed deliveries.",
                "module": "whatsapp_bridge",
                "action": "create",
                "action_label": "Send",
            },
        ),
    },
    {
        "key": "reports_admin",
        "label": "Reports, Users & Administration",
        "icon": "bi-shield-lock",
        "color": "blue",
        "description": "Reports & exports (App + Web), staff access controls, dynamic role templates, settings, and audit logs.",
        "features": (
            {
                "key": "reports.view",
                "label": "View School Financial & Academic Reports",
                "hint": "Access Reports Center, P&L, Fee Collection, Student Admissions, and Inactive Students reports.",
                "module": "reports",
                "module_label": "School Financial & Analytics Reports",
                "module_hint": "Control school-wide financial, P&L, fee collection, and analytics report visibility and exports.",
                "action": "view",
                "action_label": "View School Reports",
            },
            {
                "key": "reports.export",
                "label": "Export General Financial & Analytics Reports",
                "hint": "Download general school PDF/Excel financial and academic exports.",
                "module": "reports",
                "action": "export",
                "action_label": "School Exports",
            },
            {
                "key": "reports.attendance_export",
                "label": "View & Export Attendance Reports (Teacher App & Web)",
                "hint": "Access and download Attendance Reports (PDF/Excel) in the Teacher App Exports workspace.",
                "module": "teacher_report_exports",
                "module_label": "Attendance & Result Exports (App & Web)",
                "module_hint": "Allow Teacher App / Web users to view and download Attendance & Result exports without granting School Finance reports.",
                "action": "export",
                "action_label": "Attendance Exports",
            },
            {
                "key": "reports.results_export",
                "label": "View & Export Result Reports (Teacher App & Web)",
                "hint": "Access and download Exam Result Reports (PDF/Excel) in the Teacher App Exports workspace.",
                "module": "teacher_report_exports",
                "action": "export",
                "action_label": "Result Exports",
            },
            {
                "key": "admin.users_view",
                "label": "View Users Directory & Access Summaries",
                "hint": "Inspect staff/teacher accounts and view effective permission summaries.",
                "module": "admin_users",
                "module_label": "Users & Staff Accounts",
                "module_hint": "Granular View, Create, Edit, Update Access/Status, and Delete controls for staff accounts.",
                "action": "view",
                "action_label": "View",
            },
            {
                "key": "admin.users_create",
                "label": "Create Users & Teacher Accounts",
                "hint": "Create new staff/teacher login accounts and initial access.",
                "module": "admin_users",
                "action": "create",
                "action_label": "Create",
            },
            {
                "key": "admin.users_edit",
                "label": "Edit User Profile, Job Title & Credentials",
                "hint": "Modify staff names, phone/email, job titles, and reset passwords.",
                "module": "admin_users",
                "action": "edit",
                "action_label": "Edit",
            },
            {
                "key": "admin.users_update",
                "label": "Update User Roles, Permissions & Login Status",
                "hint": "Assign roles/custom permission overrides and activate/deactivate accounts.",
                "module": "admin_users",
                "action": "update",
                "action_label": "Update Access",
            },
            {
                "key": "admin.users_delete",
                "label": "Delete Non-Historical User Accounts",
                "hint": "Delete unused staff/teacher user accounts with no operational history.",
                "module": "admin_users",
                "action": "delete",
                "action_label": "Delete",
            },
            {
                "key": "admin.users",
                "label": "Create, Edit, Deactivate Users & Assign Feature Permissions (Legacy)",
                "hint": "Legacy bundle granting full user account administration.",
                "module": "admin_users",
                "action": "update",
                "is_legacy_bundle": True,
            },
            {
                "key": "admin.roles_view",
                "label": "View Dynamic Role Templates",
                "hint": "Inspect dynamic role templates and assigned user counts.",
                "module": "admin_roles",
                "module_label": "Dynamic Role Templates",
                "module_hint": "Granular View, Create/Clone, Edit/Update, and Delete controls for Dynamic Roles.",
                "action": "view",
                "action_label": "View",
            },
            {
                "key": "admin.roles_create",
                "label": "Create & Clone Dynamic Role Templates",
                "hint": "Create new role templates or clone existing roles.",
                "module": "admin_roles",
                "action": "create",
                "action_label": "Create / Clone",
            },
            {
                "key": "admin.roles_edit",
                "label": "Edit Dynamic Role Permissions & Toggle Status",
                "hint": "Edit role feature checkboxes and activate/deactivate role templates.",
                "module": "admin_roles",
                "action": "edit",
                "action_label": "Edit / Update",
            },
            {
                "key": "admin.roles_delete",
                "label": "Delete Dynamic Role Templates",
                "hint": "Safely detach assigned users and delete dynamic role templates.",
                "module": "admin_roles",
                "action": "delete",
                "action_label": "Delete",
            },
            {
                "key": "admin.roles",
                "label": "Create, Clone, Edit & Delete Dynamic Role Templates (Legacy)",
                "hint": "Legacy bundle granting full dynamic role template management.",
                "module": "admin_roles",
                "action": "update",
                "is_legacy_bundle": True,
            },
            {
                "key": "admin.settings",
                "label": "Manage School Profile, Print Templates, Sessions & Billing",
                "hint": "Update school profile, custom print HTML templates, academic sessions, and billing.",
                "module": "admin_settings",
                "module_label": "School Settings & Audit Logs",
                "module_hint": "Institute configuration, templates, sessions, billing, and RBAC audit logs.",
                "action": "update",
                "action_label": "School Settings",
            },
            {
                "key": "admin.audit_logs",
                "label": "View Role & Permission Change Logs",
                "hint": "Inspect audit logs for Dynamic Role and User Access updates.",
                "module": "admin_settings",
                "action": "view",
                "action_label": "Audit Logs",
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

# Downward expansion map:
# 1) Legacy aggregate keys expand into their corresponding granular action keys so existing
#    DB roles, tests, and stored users retain complete behavior cleanly.
# 2) Write/action toggles expand downward ONLY into their own module's View permission if needed,
#    never across modules or higher privileges.
LEGACY_BUNDLE_EXPANSIONS = {
    "students.manage": (
        "students.view",
        "students.create",
        "students.edit",
        "students.update",
        "students.delete",
    ),
    "students.documents": (
        "students.documents_view",
        "students.documents_create",
        "students.documents_update",
        "students.documents_delete",
    ),
    "students.health_manage": (
        "students.health_view",
        "students.health_create",
        "students.health_edit",
        "students.health_update",
        "students.health_delete",
        "students.health_export",
    ),
    "academics.classes": (
        "academics.classes_view",
        "academics.classes_create",
        "academics.classes_update",
        "academics.classes_delete",
    ),
    "academics.timetable": (
        "academics.timetable_view",
        "academics.timetable_update",
    ),
    "academics.homework": (
        "academics.homework_view",
        "academics.homework_create",
        "academics.homework_edit",
        "academics.homework_update",
        "academics.homework_delete",
    ),
    "exams.setup": (
        "exams.exam_view",
        "exams.exam_create",
        "exams.exam_edit",
        "exams.exam_update",
        "exams.exam_delete",
        "exams.question_view",
        "exams.question_create",
        "exams.question_edit",
        "exams.question_update",
        "exams.question_delete",
        "exams.class_test_view",
        "exams.class_test_create",
        "exams.class_test_edit",
        "exams.class_test_update",
        "exams.class_test_delete",
        "exams.report_card_view",
        "exams.report_card_setup",
    ),
    "exams.marks_entry": (
        "exams.class_test_view",
        "exams.class_test_marks",
        "exams.class_test_update",
        "exams.submission_view",
        "exams.submission_edit",
        "exams.result_view",
        "exams.report_card_view",
        "exams.report_card_marks",
    ),
    "exams.publish": (
        "exams.exam_view",
        "exams.exam_publish",
        "exams.result_view",
        "exams.result_publish",
        "exams.result_update",
        "exams.report_card_view",
        "exams.report_card_publish",
        "reports.results_export",
    ),
    "exams.class_test_update": (
        "exams.class_test_marks",
    ),
    "operations.notices_manage": (
        "operations.notices_view",
        "operations.notices_create",
        "operations.notices_edit",
        "operations.notices_delete",
        "operations.teacher_messages_send",
    ),
    "operations.front_office_manage": (
        "operations.front_office_view",
        "operations.front_office_create",
        "operations.front_office_edit",
        "operations.front_office_update",
        "operations.front_office_delete",
        "operations.front_office_export",
    ),
    "admin.users": (
        "admin.users_view",
        "admin.users_create",
        "admin.users_edit",
        "admin.users_update",
        "admin.users_delete",
    ),
    "admin.roles": (
        "admin.roles_view",
        "admin.roles_create",
        "admin.roles_edit",
        "admin.roles_delete",
    ),
}

# Granular action -> module View implication (never grants other write actions)
VIEW_IMPLIED_BY_ACTION = {
    "students.create": ("students.view",),
    "students.edit": ("students.view",),
    "students.update": ("students.view",),
    "students.delete": ("students.view",),
    "students.export": ("students.view",),
    "students.profile_academic_view": ("academics.division_students_view",),
    "students.profile_parent_view": ("academics.division_students_view",),
    "students.profile_contact_view": ("academics.division_students_view",),
    "students.profile_fees_view": ("academics.division_students_view",),
    "students.documents_create": ("students.documents_view",),
    "students.documents_update": ("students.documents_view",),
    "students.documents_delete": ("students.documents_view",),
    "students.health_create": ("students.health_view",),
    "students.health_edit": ("students.health_view",),
    "students.health_update": ("students.health_view",),
    "students.health_delete": ("students.health_view",),
    "students.health_export": ("students.health_view",),
    "academics.attendance_mark": ("academics.attendance_view",),
    "academics.attendance_update": ("academics.attendance_view",),
    "academics.attendance_export": ("academics.attendance_view",),
    "academics.homework_create": ("academics.homework_view",),
    "academics.homework_edit": ("academics.homework_view",),
    "academics.homework_update": ("academics.homework_view",),
    "academics.homework_delete": ("academics.homework_view",),
    "academics.classes_create": ("academics.classes_view",),
    "academics.classes_update": ("academics.classes_view",),
    "academics.classes_delete": ("academics.classes_view",),
    "academics.timetable_update": ("academics.timetable_view",),
    "exams.exam_create": ("exams.exam_view",),
    "exams.exam_edit": ("exams.exam_view",),
    "exams.exam_update": ("exams.exam_view",),
    "exams.exam_delete": ("exams.exam_view",),
    "exams.exam_publish": ("exams.exam_view",),
    "exams.question_create": ("exams.question_view",),
    "exams.question_edit": ("exams.question_view",),
    "exams.question_update": ("exams.question_view",),
    "exams.question_delete": ("exams.question_view",),
    "exams.class_test_create": ("exams.class_test_view",),
    "exams.class_test_edit": ("exams.class_test_view",),
    "exams.class_test_marks": ("exams.class_test_view",),
    "exams.class_test_update": ("exams.class_test_view", "exams.class_test_marks"),
    "exams.class_test_delete": ("exams.class_test_view",),
    "exams.class_test_export": ("exams.class_test_view",),
    "exams.submission_edit": ("exams.submission_view",),
    "exams.submission_update": ("exams.submission_view",),
    "exams.submission_delete": ("exams.submission_view",),
    "exams.result_publish": ("exams.result_view",),
    "exams.result_update": ("exams.result_view",),
    "exams.report_card_marks": ("exams.report_card_view",),
    "exams.report_card_setup": ("exams.report_card_view",),
    "exams.report_card_publish": ("exams.report_card_view",),
    "fees.collect": ("fees.view",),
    "fees.cancel_refund": ("fees.view",),
    "fees.expense_create": ("fees.expense_view",),
    "fees.expense_edit": ("fees.expense_view",),
    "fees.expense_delete": ("fees.expense_view",),
    "operations.notices_create": ("operations.notices_view",),
    "operations.notices_edit": ("operations.notices_view",),
    "operations.notices_delete": ("operations.notices_view",),
    "operations.teacher_messages_send": ("operations.notices_view",),
    "operations.front_office_create": ("operations.front_office_view",),
    "operations.front_office_edit": ("operations.front_office_view",),
    "operations.front_office_update": ("operations.front_office_view",),
    "operations.front_office_delete": ("operations.front_office_view",),
    "operations.front_office_export": ("operations.front_office_view",),
    "operations.whatsapp_manage": ("operations.whatsapp_view",),
    "operations.whatsapp_templates": ("operations.whatsapp_view",),
    "operations.whatsapp_send": ("operations.whatsapp_view",),
    "admin.users_create": ("admin.users_view",),
    "admin.users_edit": ("admin.users_view",),
    "admin.users_update": ("admin.users_view",),
    "admin.users_delete": ("admin.users_view",),
    "admin.roles_create": ("admin.roles_view",),
    "admin.roles_edit": ("admin.roles_view",),
    "admin.roles_delete": ("admin.roles_view",),
    "reports.export": ("reports.view",),
}

LEGACY_BUNDLE_KEYS = frozenset(LEGACY_BUNDLE_EXPANSIONS.keys())


def expand_implied_features(raw_features):
    """Expand legacy bundle permissions and downward View implications without upward escalation."""
    active = {str(item).strip() for item in (raw_features or ()) if str(item or "").strip()}
    active &= ALL_FEATURE_KEY_SET
    queue = list(active)
    while queue:
        key = queue.pop()
        for implied in LEGACY_BUNDLE_EXPANSIONS.get(key, ()):
            if implied not in active:
                active.add(implied)
                queue.append(implied)
        for implied in VIEW_IMPLIED_BY_ACTION.get(key, ()):
            if implied not in active:
                active.add(implied)
                queue.append(implied)
    return active


def expand_for_matrix_selection(raw_features):
    """Return canonical non-legacy keys checked in the Feature Permissions Matrix UI."""
    expanded = expand_implied_features(raw_features)
    return {key for key in expanded if key not in LEGACY_BUNDLE_KEYS}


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
        "academics.teacher_app_access",
        "academics.teacher_dashboard_view",
        "academics.division_students_view",
        "students.profile_academic_view",
        "students.profile_parent_view",
        "students.profile_contact_view",
        "students.profile_fees_view",
        "academics.attendance_view",
        "academics.attendance_mark",
        "academics.attendance_update",
        "academics.attendance_export",
        "academics.homework",
        "academics.homework_view",
        "academics.homework_create",
        "academics.homework_edit",
        "academics.homework_update",
        "academics.homework_delete",
        "exams.exam_view",
        "exams.exam_create",
        "exams.exam_edit",
        "exams.exam_update",
        "exams.exam_delete",
        "exams.exam_publish",
        "exams.question_view",
        "exams.question_create",
        "exams.question_edit",
        "exams.question_update",
        "exams.question_delete",
        "exams.class_test_view",
        "exams.class_test_create",
        "exams.class_test_edit",
        "exams.class_test_update",
        "exams.class_test_marks",
        "exams.class_test_delete",
        "exams.class_test_export",
        "exams.submission_view",
        "exams.submission_edit",
        "exams.submission_update",
        "exams.submission_delete",
        "exams.result_view",
        "exams.result_publish",
        "exams.result_update",
        "exams.report_card_view",
        "exams.report_card_marks",
        "exams.marks_entry",
        "operations.notices_view",
        "operations.teacher_messages_send",
        "reports.attendance_export",
        "reports.results_export",
    }
)

# Optional features that can be granted to individual Teachers while keeping them in the Teacher Portal.
TEACHER_PORTAL_OPTIONAL_FEATURES = frozenset(
    {
        "academics.all_divisions_view",
        "students.health_view",
        "students.health_create",
        "students.health_edit",
        "students.health_update",
        "students.health_delete",
        "students.health_export",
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
        "description": "Full school academic, student, fee, communication, Teacher App, and reporting access (excludes teacher dropdown flag unless added per user).",
        "features": [
            key
            for key in ALL_FEATURE_KEYS
            if key != "academics.is_teacher" and key not in LEGACY_BUNDLE_KEYS
        ],
    },
    {
        "name": "Teacher",
        "description": "Full Teacher Web & Android App access: attendance, divisions/student profile, homework, online exams, class tests, submissions, results, report card marks, notices, and exports.",
        "features": [
            key
            for key in ALL_FEATURE_KEYS
            if key in LEGACY_TEACHER_FEATURES and key not in LEGACY_BUNDLE_KEYS
        ],
    },
    {
        "name": "Accountant",
        "description": "Manages fee collection, invoices, receipts, fee concessions, expenses, and financial reports.",
        "features": [
            "students.view",
            "students.export",
            "academics.classes_view",
            "fees.view",
            "fees.collect",
            "fees.concession",
            "fees.expense_view",
            "fees.expense_create",
            "fees.expense_edit",
            "operations.front_office_view",
            "reports.view",
            "reports.export",
        ],
    },
    {
        "name": "Front Desk / Counselor",
        "description": "Handles student enquiries, visitors, admissions, documents, and general directory lookups.",
        "features": [
            "students.view",
            "students.create",
            "students.edit",
            "students.update",
            "students.export",
            "students.documents_view",
            "students.documents_create",
            "students.documents_update",
            "operations.front_office_view",
            "operations.front_office_create",
            "operations.front_office_edit",
            "operations.front_office_update",
            "operations.front_office_export",
            "operations.notices_view",
        ],
    },
    {
        "name": "Exam Coordinator",
        "description": "Manages exams, question banks, class tests, report card blueprints, teacher allocations, marks verification, and result publishing across Web & Teacher App.",
        "features": [
            "students.view",
            "academics.teacher_app_access",
            "academics.teacher_dashboard_view",
            "academics.division_students_view",
            "academics.all_divisions_view",
            "academics.classes_view",
            "exams.exam_view",
            "exams.exam_create",
            "exams.exam_edit",
            "exams.exam_update",
            "exams.exam_delete",
            "exams.exam_publish",
            "exams.question_view",
            "exams.question_create",
            "exams.question_edit",
            "exams.question_update",
            "exams.question_delete",
            "exams.class_test_view",
            "exams.class_test_create",
            "exams.class_test_edit",
            "exams.class_test_marks",
            "exams.class_test_delete",
            "exams.class_test_export",
            "exams.submission_view",
            "exams.submission_edit",
            "exams.submission_update",
            "exams.submission_delete",
            "exams.result_view",
            "exams.result_publish",
            "exams.result_update",
            "exams.report_card_view",
            "exams.report_card_marks",
            "exams.report_card_setup",
            "exams.report_card_publish",
            "reports.view",
            "reports.results_export",
            "reports.export",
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
    if allowed_keys is None:
        permitted = ALL_FEATURE_KEY_SET
    else:
        permitted = ALL_FEATURE_KEY_SET & expand_implied_features(allowed_keys)
    return [key for key in ALL_FEATURE_KEYS if key in requested and key in permitted]


def build_matrix_module_groups(*, allowed_keys=None):
    """Organize non-legacy permissions into module cards with inline CRUD action toggles."""
    permitted = ALL_FEATURE_KEY_SET if allowed_keys is None else (ALL_FEATURE_KEY_SET & set(allowed_keys))
    groups = []
    for group in FEATURE_GROUPS:
        modules = OrderedDict()
        for feat in group["features"]:
            if feat.get("is_legacy_bundle"):
                continue
            key = feat["key"]
            if key not in permitted:
                continue
            module_id = feat.get("module") or key
            if module_id not in modules:
                modules[module_id] = {
                    "id": module_id,
                    "label": feat.get("module_label") or feat["label"],
                    "hint": feat.get("module_hint") or feat["hint"],
                    "actions": [],
                }
            action_code = feat.get("action") or "toggle"
            meta = ACTION_BADGE_META.get(action_code, ACTION_BADGE_META["toggle"])
            modules[module_id]["actions"].append(
                {
                    "key": key,
                    "label": feat["label"],
                    "hint": feat["hint"],
                    "action": action_code,
                    "short_label": feat.get("action_label") or meta["short"],
                    "icon": meta["icon"],
                    "tone": meta["tone"],
                }
            )
        module_list = list(modules.values())
        if module_list:
            groups.append(
                {
                    "key": group["key"],
                    "label": group["label"],
                    "icon": group["icon"],
                    "color": group["color"],
                    "description": group["description"],
                    "modules": module_list,
                }
            )
    return groups
