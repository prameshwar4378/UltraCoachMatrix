/**
 * UltraCoachMatrix Select Placeholder & Searchable Dropdown Helper
 *
 * Ensures every searchable and native select box displays a clear, readable
 * placeholder (e.g., "--- Select Class ---", "--- Select Teacher ---") when empty,
 * including multi-select fields rendered with Choices.js.
 */
(function () {
    "use strict";

    var SINGULAR_LABELS = {
        course: "Class",
        courses: "Class",
        teachers: "Teacher",
        subjects: "Subject",
        batch: "Division",
        batches: "Division",
        division: "Division",
        divisions: "Division",
        classes: "Class",
        students: "Student",
        exams: "Exam",
        fees: "Fee",
        notices: "Notice",
        sessions: "Session",
        categories: "Category",
        sources: "Source",
        statuses: "Status"
    };

    function escapeSelectorValue(value) {
        if (window.CSS && typeof window.CSS.escape === "function") {
            return window.CSS.escape(value);
        }
        return String(value).replace(/([^\w-])/g, "\\$1");
    }

    function cleanLabelText(raw) {
        return String(raw || "")
            .replace(/\*/g, "")
            .replace(/\(optional\)/gi, "")
            .replace(/\s+/g, " ")
            .trim();
    }

    function toSingularLabel(label) {
        var cleaned = cleanLabelText(label);
        if (!cleaned) return "";
        var key = cleaned.toLowerCase();
        if (SINGULAR_LABELS[key]) return SINGULAR_LABELS[key];
        return cleaned;
    }

    function findFieldLabel(select, scope) {
        if (!select) return "";
        if (select.id) {
            var selector = 'label[for="' + escapeSelectorValue(select.id) + '"]';
            var explicitLabel = (scope && scope.querySelector(selector)) || document.querySelector(selector);
            if (explicitLabel) return explicitLabel.textContent || "";
        }
        var container = select.closest(".ucm-field-group, .mb-3, .form-group, [class*='col-']");
        if (container) {
            var labelEl = container.querySelector("label.ucm-field-label, label.form-label, label");
            if (labelEl) return labelEl.textContent || "";
        }
        return select.getAttribute("aria-label") || select.name || "";
    }

    function resolveSelectPlaceholder(select, scope) {
        var direct = (select.dataset.placeholder || select.getAttribute("placeholder") || "").trim();
        if (direct) return direct;

        var group = select.closest("[data-ucm-placeholder]");
        if (group && group.dataset.ucmPlaceholder) {
            return group.dataset.ucmPlaceholder.trim();
        }

        var singular = toSingularLabel(findFieldLabel(select, scope));
        return singular ? ("--- Select " + singular + " ---") : "--- Select Option ---";
    }

    function normalizeBlankOption(select, placeholderText) {
        if (!select || select.multiple) return "";
        var emptyOption = select.querySelector('option[value=""]');
        if (emptyOption) {
            var currentText = (emptyOption.textContent || "").trim();
            if (!currentText || /^-+$/.test(currentText)) {
                emptyOption.textContent = placeholderText;
                return placeholderText;
            }
            return currentText;
        }
        return "";
    }

    function parsePx(val) {
        var n = parseFloat(val);
        return Number.isFinite(n) ? n : 0;
    }

    function isOpaqueColor(color) {
        if (!color) return false;
        var norm = String(color).replace(/\s+/g, "").toLowerCase();
        return norm !== "transparent" && norm !== "rgba(0,0,0,0)";
    }

    function findReferenceInput(select) {
        if (!select) return null;
        var container = select.closest(
            "form, .attendance-filter-grid, .filter-grid, .filter-panel, .filter-card, .fees-filter, .ucm-form-grid, .ucm-student-grid, .row"
        );
        if (!container) return null;
        var inputs = container.querySelectorAll(
            'input.form-control:not([type="hidden"]):not([type="checkbox"]):not([type="radio"]), ' +
            '.filter-field input:not([type="hidden"]):not([type="checkbox"]):not([type="radio"]), ' +
            'input[type="date"]:not([type="hidden"]), input[type="search"]:not([type="hidden"]), input[type="text"]:not([type="hidden"])'
        );
        for (var i = 0; i < inputs.length; i++) {
            var inp = inputs[i];
            if (!inp.closest(".choices") && !inp.readOnly && !inp.disabled) {
                return inp;
            }
        }
        for (var j = 0; j < inputs.length; j++) {
            if (!inputs[j].closest(".choices")) return inputs[j];
        }
        return null;
    }

    function captureSelectVisualTokens(select) {
        var cs = window.getComputedStyle(select);
        var tokens = {};
        var inModal = Boolean(select.closest(".ucm-modal-body"));

        var themeAccent = (
            cs.getPropertyValue("--ucm-theme-start") ||
            cs.getPropertyValue("--primary") ||
            cs.getPropertyValue("--secondary") ||
            ""
        ).trim();
        if (themeAccent) {
            tokens["--ucm-select-focus-border"] = themeAccent;
        }

        if (inModal) {
            return tokens;
        }

        var refInput = findReferenceInput(select);
        var rcs = refInput ? window.getComputedStyle(refInput) : null;

        var selMinH = parsePx(cs.minHeight);
        var selRectH = select.getBoundingClientRect().height;
        var selH = Math.max(selMinH, selRectH);
        var inpH = refInput ? Math.max(parsePx(rcs.minHeight), refInput.getBoundingClientRect().height) : 0;
        var targetH = 0;
        if (inpH >= 34 && inpH <= 64 && (selH < 34 || Math.abs(inpH - selH) <= 4)) {
            targetH = Math.round(inpH);
        } else if (selH >= 34 && selH <= 64) {
            targetH = Math.round(selH);
        } else if (inpH >= 34 && inpH <= 64) {
            targetH = Math.round(inpH);
        }
        if (targetH > 0) {
            tokens["--ucm-select-min-height"] = targetH + "px";
        }

        var selRad = parsePx(cs.borderTopLeftRadius);
        var inpRad = rcs ? parsePx(rcs.borderTopLeftRadius) : 0;
        if (selRad <= 6.5 && inpRad > 6.5) {
            tokens["--ucm-select-radius"] = rcs.borderTopLeftRadius;
        } else if (selRad > 0) {
            tokens["--ucm-select-radius"] = cs.borderTopLeftRadius;
        } else if (inpRad > 0) {
            tokens["--ucm-select-radius"] = rcs.borderTopLeftRadius;
        }

        var selBw = parsePx(cs.borderTopWidth);
        var inpBw = rcs ? parsePx(rcs.borderTopWidth) : 0;
        if (inpBw > selBw && inpBw <= 3) {
            tokens["--ucm-select-border-width"] = rcs.borderTopWidth;
        } else if (selBw > 0 && selBw <= 3) {
            tokens["--ucm-select-border-width"] = cs.borderTopWidth;
        }

        var selBorderColor = cs.borderTopColor;
        var inpBorderColor = rcs ? rcs.borderTopColor : "";
        var isGenericSelectBorder = !selBorderColor
            || selBorderColor === "rgb(206, 212, 218)"
            || selBorderColor === "rgb(118, 118, 118)";
        if (isGenericSelectBorder && inpBorderColor) {
            tokens["--ucm-select-border-color"] = inpBorderColor;
        } else if (selBorderColor) {
            tokens["--ucm-select-border-color"] = selBorderColor;
        }

        if (isOpaqueColor(cs.backgroundColor)) {
            tokens["--ucm-select-bg"] = cs.backgroundColor;
        } else if (rcs && isOpaqueColor(rcs.backgroundColor)) {
            tokens["--ucm-select-bg"] = rcs.backgroundColor;
        }

        if (cs.color && cs.color !== "rgb(33, 37, 41)") {
            tokens["--ucm-select-color"] = cs.color;
        } else if (rcs && rcs.color && rcs.color !== "rgb(33, 37, 41)") {
            tokens["--ucm-select-color"] = rcs.color;
        }

        var selPx = parsePx(cs.paddingLeft);
        var inpPx = rcs ? parsePx(rcs.paddingLeft) : 0;
        if (selPx >= 10 && selPx <= 20) {
            tokens["--ucm-select-px"] = Math.round(selPx) + "px";
        } else if (inpPx >= 10 && inpPx <= 20) {
            tokens["--ucm-select-px"] = Math.round(inpPx) + "px";
        }

        var selFs = parsePx(cs.fontSize);
        var inpFs = rcs ? parsePx(rcs.fontSize) : 0;
        if (inpFs >= 12 && inpFs <= 17) {
            tokens["--ucm-select-font-size"] = Math.round(inpFs * 10) / 10 + "px";
        } else if (selFs >= 12 && selFs <= 17) {
            tokens["--ucm-select-font-size"] = Math.round(selFs * 10) / 10 + "px";
        }

        var selFw = parseInt(cs.fontWeight, 10) || 400;
        var inpFw = rcs ? (parseInt(rcs.fontWeight, 10) || 400) : 400;
        if (selFw > 400) {
            tokens["--ucm-select-font-weight"] = String(selFw);
        } else if (inpFw > 400) {
            tokens["--ucm-select-font-weight"] = String(inpFw);
        }

        if (rcs && rcs.boxShadow && rcs.boxShadow !== "none") {
            tokens["--ucm-select-shadow"] = rcs.boxShadow;
        } else if (cs.boxShadow && cs.boxShadow !== "none") {
            tokens["--ucm-select-shadow"] = cs.boxShadow;
        }

        return tokens;
    }

    function applyChoiceVisualTokens(select, tokens) {
        var wrapper = select && select.closest(".choices");
        if (!wrapper || !tokens) return;
        Object.keys(tokens).forEach(function (prop) {
            wrapper.style.setProperty(prop, tokens[prop]);
        });
    }

    window.initSearchableDropdowns = function (root) {
        var scope = root || document;
        scope.querySelectorAll("select").forEach(function (select) {
            if (select.dataset.searchReady === "true") return;

            var placeholderText = resolveSelectPlaceholder(select, scope);
            var singleEmptyText = normalizeBlankOption(select, placeholderText);

            var forceNative = select.dataset.searchable === "false"
                || select.dataset.studentAutocomplete === "true"
                || Boolean(select.closest("[data-ucm-native-select='true']"))
                || Boolean(select.closest("header, .header, .dataTables_length"));
            if (forceNative || typeof Choices === "undefined") {
                return;
            }

            var visualTokens = captureSelectVisualTokens(select);

            var config = {
                searchEnabled: true,
                shouldSort: false,
                itemSelectText: "",
                allowHTML: false,
                placeholder: true,
                removeItemButton: Boolean(select.multiple),
                searchPlaceholderValue: "Search..."
            };

            if (select.multiple) {
                config.placeholderValue = placeholderText;
            } else if (!singleEmptyText && (select.dataset.placeholder || select.closest("[data-ucm-placeholder]"))) {
                config.placeholderValue = placeholderText;
            }

            select._ucmChoices = new Choices(select, config);
            select.dataset.searchReady = "true";
            applyChoiceVisualTokens(select, visualTokens);
            if (select.disabled) {
                select._ucmChoices.disable();
            }
        });
    };

    window.syncSearchableDropdown = function (select) {
        if (!select || !select._ucmChoices) return;
        var choicesInstance = select._ucmChoices;
        var items = Array.from(select.options)
            .filter(function (opt) { return !opt.hidden; })
            .map(function (opt) {
                return {
                    value: opt.value,
                    label: opt.textContent || opt.label || "",
                    selected: Boolean(opt.selected),
                    disabled: Boolean(opt.disabled),
                    placeholder: opt.value === ""
                };
            });
        choicesInstance.clearStore();
        choicesInstance.setChoices(items, "value", "label", true);
        if (select.disabled) {
            choicesInstance.disable();
        } else {
            choicesInstance.enable();
        }
    };

    document.addEventListener("DOMContentLoaded", function () {
        window.initSearchableDropdowns(document);
    });
})();
