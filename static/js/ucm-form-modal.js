/**
 * UltraCoachMatrix Persistent In-Page Form Modal Engine
 *
 * Modeled after Sumanajali Hospital's persistent modal pattern:
 * - Fetches existing Django form views over same-origin HTTP without changing backend views/logic.
 * - Opens inside a centered overlay with blurred backdrop (#ucmFormModal).
 * - Strict manual-close-only: clicking outside or pressing Escape triggers a scale nudge instead of closing.
 * - Submits via fetch(POST), renders inline Django validation errors inside the modal,
 *   and reloads the page cleanly on successful save (preserving Django toast messages).
 */
(function () {
    "use strict";

    var SIZE_CLASSES = {
        sm: "is-sm",
        md: "is-md",
        lg: "is-lg",
        xl: "is-xl",
        xxl: "is-xxl"
    };

    var activeUrl = null;
    var activeOptions = {};
    var previousBodyOverflow = "";
    var lastTriggerEl = null;

    function clearDialogTheme(dialog) {
        if (!dialog) return;
        dialog.removeAttribute("data-ucm-theme");
        dialog.style.removeProperty("--ucm-theme-start");
        dialog.style.removeProperty("--ucm-theme-end");
        dialog.style.removeProperty("--ucm-theme-sub");
        dialog.style.removeProperty("--ucm-theme-ring");
    }

    function detectPageThemeColors() {
        var mainEl = document.querySelector("main#main") || document.querySelector("main");
        var explicitHostTheme =
            (mainEl && mainEl.getAttribute("data-ucm-theme")) ||
            document.body.getAttribute("data-ucm-theme") ||
            "";
        if (explicitHostTheme) {
            return { themeName: explicitHostTheme.trim() };
        }

        var candidates = [];
        if (mainEl) {
            if (mainEl.firstElementChild) {
                candidates.push(mainEl.firstElementChild);
            }
            candidates.push(mainEl);
        }
        candidates.push(document.body, document.documentElement);

        for (var i = 0; i < candidates.length; i++) {
            var el = candidates[i];
            if (!el) continue;
            var cs = window.getComputedStyle(el);
            var primary = cs.getPropertyValue("--primary").trim();
            var dark = (cs.getPropertyValue("--primary-dark") || cs.getPropertyValue("--dark")).trim();
            if (primary && dark) {
                return { start: primary, end: dark };
            }
        }
        return null;
    }

    function applyDialogTheme(dialog, doc, opts) {
        if (!dialog) return;
        clearDialogTheme(dialog);

        var options = opts || {};
        var pageDialog = doc ? doc.querySelector("[data-ucm-page-dialog]") : null;
        var forceTheme = pageDialog ? (pageDialog.getAttribute("data-ucm-force-theme") || "").trim() : "";
        var fallbackTheme = pageDialog ? (pageDialog.getAttribute("data-ucm-theme") || "").trim() : "";

        if (forceTheme) {
            dialog.setAttribute("data-ucm-theme", forceTheme);
            return;
        }
        if (options.theme) {
            dialog.setAttribute("data-ucm-theme", String(options.theme).trim());
            return;
        }

        var hostTheme = detectPageThemeColors();
        if (hostTheme) {
            if (hostTheme.themeName) {
                dialog.setAttribute("data-ucm-theme", hostTheme.themeName);
                return;
            }
            if (hostTheme.start && hostTheme.end) {
                dialog.style.setProperty("--ucm-theme-start", hostTheme.start);
                dialog.style.setProperty("--ucm-theme-end", hostTheme.end);
                dialog.style.setProperty("--ucm-theme-sub", "rgba(255, 255, 255, 0.88)");
                dialog.style.setProperty("--ucm-theme-ring", "rgba(15, 23, 42, 0.22)");
                return;
            }
        }

        if (fallbackTheme) {
            dialog.setAttribute("data-ucm-theme", fallbackTheme);
        }
    }

    function getShell() {
        return document.getElementById("ucmFormModal");
    }

    function getDialog() {
        return document.getElementById("ucmFormModalDialog");
    }

    function setDialogSize(dialog, size) {
        if (!dialog) return;
        Object.keys(SIZE_CLASSES).forEach(function (key) {
            dialog.classList.remove(SIZE_CLASSES[key]);
        });
        dialog.classList.add(SIZE_CLASSES[size] || SIZE_CLASSES.md);
    }

    function lockBodyScroll() {
        previousBodyOverflow = document.body.style.overflow || "";
        document.body.style.overflow = "hidden";
    }

    function unlockBodyScroll() {
        document.body.style.overflow = previousBodyOverflow;
    }

    function renderLoading(dialog, title) {
        if (!dialog) return;
        dialog.innerHTML =
            '<div class="ucm-modal-root">' +
                '<div class="ucm-modal-head">' +
                    '<div class="ucm-modal-head-copy">' +
                        '<div class="ucm-modal-title-row">' +
                            '<span class="ucm-modal-badge">+</span>' +
                            '<h3 class="ucm-modal-title">' + escapeHtml(title || "Loading Form") + '</h3>' +
                        '</div>' +
                        '<p class="ucm-modal-subtitle">Fetching details, please wait...</p>' +
                    '</div>' +
                    '<button type="button" class="ucm-modal-close" aria-label="Close" title="Close">✕</button>' +
                '</div>' +
                '<div class="ucm-modal-loading">' +
                    '<div class="spinner-border text-primary" role="status" aria-hidden="true"></div>' +
                    '<span>Loading form...</span>' +
                '</div>' +
            '</div>';
        wireCloseTriggers(dialog);
    }

    function renderLoadError(dialog, message) {
        if (!dialog) return;
        dialog.innerHTML =
            '<div class="ucm-modal-root">' +
                '<div class="ucm-modal-head">' +
                    '<div class="ucm-modal-head-copy">' +
                        '<div class="ucm-modal-title-row">' +
                            '<span class="ucm-modal-badge">!</span>' +
                            '<h3 class="ucm-modal-title">Unable to Open Form</h3>' +
                        '</div>' +
                    '</div>' +
                    '<button type="button" class="ucm-modal-close" aria-label="Close" title="Close">✕</button>' +
                '</div>' +
                '<div class="ucm-modal-body">' +
                    '<div class="ucm-modal-alert-error">' +
                        '<i class="bi bi-exclamation-circle-fill"></i>' +
                        '<span>' + escapeHtml(message || "Could not load form. Please try again.") + '</span>' +
                    '</div>' +
                '</div>' +
                '<div class="ucm-modal-foot">' +
                    '<button type="button" class="ucm-btn-cancel ucm-modal-cancel">Close</button>' +
                '</div>' +
            '</div>';
        wireCloseTriggers(dialog);
    }

    function escapeHtml(value) {
        return String(value || "")
            .replace(/&/g, "&amp;")
            .replace(/</g, "&lt;")
            .replace(/>/g, "&gt;")
            .replace(/"/g, "&quot;");
    }

    function isLoginRedirect(res) {
        return Boolean(res && res.redirected && /\/login\/?(\?|$)/i.test(res.url || ""));
    }

    function wireCloseTriggers(container) {
        if (!container) return;
        container.querySelectorAll(".ucm-modal-close, .ucm-modal-cancel, [data-ucm-modal-close]").forEach(function (el) {
            if (el.dataset.ucmCloseBound === "true") return;
            el.dataset.ucmCloseBound = "true";
            el.addEventListener("click", function (event) {
                event.preventDefault();
                UcmFormModal.close();
            });
        });
    }

    function initModalWidgets(container) {
        if (!container) return;
        if (typeof window.initSearchableDropdowns === "function") {
            window.initSearchableDropdowns(container);
        }
        if (typeof window.initStudentAutocompletes === "function") {
            window.initStudentAutocompletes(container);
        }
        container.querySelectorAll("select").forEach(function (select) {
            if (select.dataset.ucmDropdownScroll === "true") return;
            select.dataset.ucmDropdownScroll = "true";
            select.addEventListener("showDropdown", function () {
                var choicesWrap = select.closest(".choices");
                if (choicesWrap && typeof choicesWrap.scrollIntoView === "function") {
                    window.setTimeout(function () {
                        choicesWrap.scrollIntoView({ block: "nearest", behavior: "smooth" });
                    }, 10);
                }
            });
        });
        container.querySelectorAll("script[data-ucm-modal-script]").forEach(function (oldScript) {
            var newScript = document.createElement("script");
            newScript.textContent = oldScript.textContent;
            oldScript.parentNode.replaceChild(newScript, oldScript);
        });
    }

    function isElementVisible(el) {
        return Boolean(el && (el.offsetWidth || el.offsetHeight || el.getClientRects().length));
    }

    function focusFirstEditable(container) {
        if (!container) return;
        window.setTimeout(function () {
            var errorBox = container.querySelector(".ucm-modal-body .errorlist");
            if (errorBox && errorBox.parentElement) {
                var errorField = errorBox.parentElement.querySelector(
                    "input:not([type='hidden']):not([disabled]):not([readonly]), select:not([disabled]), textarea:not([disabled]):not([readonly])"
                );
                if (errorField && isElementVisible(errorField)) {
                    errorField.focus();
                    return;
                }
            }
            var candidates = container.querySelectorAll(
                ".ucm-modal-body input:not([type='hidden']):not([disabled]):not([readonly]), " +
                ".ucm-modal-body select:not([disabled]), " +
                ".ucm-modal-body textarea:not([disabled]):not([readonly])"
            );
            for (var i = 0; i < candidates.length; i++) {
                if (isElementVisible(candidates[i])) {
                    candidates[i].focus();
                    break;
                }
            }
        }, 35);
    }

    function showInlineError(dialog, message) {
        var scrollArea = dialog ? dialog.querySelector("[data-ucm-modal-scroll], .ucm-modal-body") : null;
        if (!scrollArea) return;
        var existing = scrollArea.querySelector("[data-ucm-runtime-error]");
        if (existing) existing.remove();
        var box = document.createElement("div");
        box.setAttribute("data-ucm-runtime-error", "1");
        box.className = "ucm-modal-alert-error";
        box.innerHTML = '<i class="bi bi-exclamation-circle-fill"></i><span>' + escapeHtml(message) + "</span>";
        scrollArea.insertBefore(box, scrollArea.firstChild);
        scrollArea.scrollTop = 0;
    }

    function mountHtmlNode(dialog, htmlText, endpointUrl) {
        var doc = new DOMParser().parseFromString(htmlText, "text/html");
        var root = doc.querySelector("[data-ucm-modal-root]");
        if (!root) {
            return false;
        }

        applyDialogTheme(dialog, doc, activeOptions);
        dialog.innerHTML = "";
        dialog.appendChild(document.importNode(root, true));

        wireCloseTriggers(dialog);
        initModalWidgets(dialog);

        var form = dialog.querySelector("form");
        if (form) {
            var currentAction = (form.getAttribute("action") || "").trim();
            if (!currentAction) {
                form.setAttribute("action", endpointUrl);
            }
            form.dataset.submitLock = "off";
            bindFormSubmit(dialog, form, endpointUrl);
        }

        return true;
    }

    function bindFormSubmit(dialog, form, fallbackUrl) {
        if (!form || form.dataset.ucmBoundSubmit === "true") return;
        form.dataset.ucmBoundSubmit = "true";

        form.addEventListener("submit", async function (event) {
            if (event.defaultPrevented) return;
            event.preventDefault();
            event.stopPropagation();

            if (form.dataset.ucmSubmitting === "true") return;
            form.dataset.ucmSubmitting = "true";

            var submitter = event.submitter || form.querySelector('button[type="submit"], input[type="submit"]');
            var submitControls = Array.prototype.slice.call(
                form.querySelectorAll('button[type="submit"], input[type="submit"]')
            );
            var controlStates = submitControls.map(function (ctrl) {
                return {
                    ctrl: ctrl,
                    wasDisabled: ctrl.disabled,
                    html: ctrl.tagName === "INPUT" ? ctrl.value : ctrl.innerHTML
                };
            });

            var actionUrl = (form.getAttribute("action") || "").trim() || fallbackUrl || activeUrl;
            var formData = new FormData(form);
            if (submitter && submitter.name && !formData.has(submitter.name)) {
                formData.append(submitter.name, submitter.value || "");
            }

            controlStates.forEach(function (item) {
                item.ctrl.disabled = true;
                if (item.ctrl === submitter) {
                    if (item.ctrl.tagName === "INPUT") {
                        item.ctrl.value = "Saving...";
                    } else {
                        item.ctrl.innerHTML =
                            '<span class="spinner-border spinner-border-sm" role="status" aria-hidden="true"></span> Saving...';
                    }
                }
            });

            function restoreControls() {
                form.dataset.ucmSubmitting = "false";
                controlStates.forEach(function (item) {
                    item.ctrl.disabled = item.wasDisabled;
                    if (item.ctrl.tagName === "INPUT") {
                        item.ctrl.value = item.html;
                    } else {
                        item.ctrl.innerHTML = item.html;
                    }
                });
            }

            try {
                var response = await fetch(actionUrl, {
                    method: "POST",
                    body: formData,
                    credentials: "same-origin",
                    headers: {
                        "X-Requested-With": "XMLHttpRequest"
                    }
                });

                if (isLoginRedirect(response)) {
                    window.location.href = response.url;
                    return;
                }

                var contentType = response.headers.get("content-type") || "";
                if (contentType.indexOf("application/json") !== -1) {
                    var payload = await response.json();
                    if (payload && payload.ok) {
                        UcmFormModal.close();
                        if (payload.redirect) {
                            window.location.href = payload.redirect;
                        } else {
                            window.location.reload();
                        }
                        return;
                    }
                    restoreControls();
                    showInlineError(dialog, (payload && (payload.error || payload.message)) || "Unable to save changes.");
                    return;
                }

                if (response.status >= 500) {
                    restoreControls();
                    showInlineError(dialog, "Server error while saving. Please try again.");
                    return;
                }

                var text = await response.text();
                if (mountHtmlNode(dialog, text, actionUrl)) {
                    var scrollArea = dialog.querySelector("[data-ucm-modal-scroll], .ucm-modal-body");
                    var firstError = scrollArea ? scrollArea.querySelector(".errorlist, .ucm-modal-alert-error") : null;
                    if (firstError && typeof firstError.scrollIntoView === "function") {
                        firstError.scrollIntoView({ block: "nearest" });
                    } else if (scrollArea) {
                        scrollArea.scrollTop = 0;
                    }
                    focusFirstEditable(dialog);
                    return;
                }

                // Existing Django view completed save and returned close_popup_response() or redirected.
                var receiptMatch = text.match(/window\.open\(\s*("(?:[^"\\]|\\.)*")\s*,\s*'feeReceiptWindow'/);
                if (receiptMatch && receiptMatch[1]) {
                    try {
                        var receiptUrl = JSON.parse(receiptMatch[1]);
                        if (receiptUrl) {
                            window.open(receiptUrl, "feeReceiptWindow", "width=980,height=900,scrollbars=yes,resizable=yes");
                        }
                    } catch (_) {}
                }

                UcmFormModal.close();
                window.location.reload();
            } catch (err) {
                console.error("UcmFormModal submit failed:", err);
                restoreControls();
                showInlineError(dialog, "Network error while saving. Please check your connection and try again.");
            }
        });
    }

    var UcmFormModal = {
        async open(url, options) {
            var opts = options || {};
            var shell = getShell();
            var dialog = getDialog();
            if (!shell || !dialog || !url) return false;

            lastTriggerEl = document.activeElement instanceof HTMLElement ? document.activeElement : null;
            activeUrl = url;
            activeOptions = opts;
            setDialogSize(dialog, opts.size || "md");
            applyDialogTheme(dialog, null, opts);
            renderLoading(dialog, opts.title || "Loading Form");

            shell.classList.add("is-open");
            shell.setAttribute("aria-hidden", "false");
            lockBodyScroll();

            try {
                var response = await fetch(url, {
                    method: "GET",
                    credentials: "same-origin",
                    headers: {
                        "X-Requested-With": "XMLHttpRequest"
                    }
                });

                if (isLoginRedirect(response)) {
                    UcmFormModal.close();
                    window.location.href = response.url;
                    return false;
                }

                if (!response.ok) {
                    renderLoadError(dialog, "Failed to load form (HTTP " + response.status + ").");
                    return false;
                }

                var htmlText = await response.text();
                if (!mountHtmlNode(dialog, htmlText, url)) {
                    UcmFormModal.close();
                    window.location.href = url;
                    return false;
                }

                focusFirstEditable(dialog);
                return true;
            } catch (err) {
                console.error("UcmFormModal load failed:", err);
                renderLoadError(dialog, "Could not load the form. Please check your connection and try again.");
                return false;
            }
        },

        close() {
            var shell = getShell();
            var dialog = getDialog();
            if (!shell) return;
            shell.classList.remove("is-open");
            shell.setAttribute("aria-hidden", "true");
            if (dialog) {
                clearDialogTheme(dialog);
                dialog.innerHTML = "";
            }
            unlockBodyScroll();
            activeUrl = null;
            activeOptions = {};
            if (lastTriggerEl && typeof lastTriggerEl.focus === "function") {
                try {
                    lastTriggerEl.focus();
                } catch (_) {}
            }
            lastTriggerEl = null;
        },

        nudge() {
            var dialog = getDialog();
            if (!dialog) return;
            dialog.classList.remove("is-nudged");
            void dialog.offsetWidth;
            dialog.classList.add("is-nudged");
        }
    };

    window.UcmFormModal = UcmFormModal;

    document.addEventListener("DOMContentLoaded", function () {
        var shell = getShell();
        if (shell) {
            shell.addEventListener("click", function (event) {
                if (event.target === shell) {
                    UcmFormModal.nudge();
                }
            });
        }

        document.addEventListener("click", function (event) {
            var trigger = event.target instanceof Element ? event.target.closest("[data-ucm-modal]") : null;
            if (!trigger) return;
            var url = trigger.dataset.url || trigger.getAttribute("href");
            if (!url || url === "#" || url.indexOf("javascript:") === 0) return;
            event.preventDefault();
            UcmFormModal.open(url, {
                size: trigger.dataset.modalSize || "md",
                title: trigger.dataset.modalTitle || ""
            });
        });

        // Strict persistent close policy: Escape nudges the dialog instead of closing it.
        document.addEventListener("keydown", function (event) {
            if (event.key !== "Escape") return;
            var activeShell = getShell();
            if (activeShell && activeShell.classList.contains("is-open")) {
                event.preventDefault();
                event.stopPropagation();
                UcmFormModal.nudge();
            }
        }, true);

        initProfileMenuBackdrop();
    });

    function initProfileMenuBackdrop() {
        var profileMenu = document.querySelector(".header-nav .dropdown-menu.profile");
        var profileToggle = document.querySelector(".header-nav .nav-profile");
        if (!profileMenu || !profileToggle) return;

        var backdrop = document.getElementById("ucmProfileBackdrop");
        if (!backdrop) {
            backdrop = document.createElement("div");
            backdrop.id = "ucmProfileBackdrop";
            backdrop.className = "ucm-profile-backdrop";
            backdrop.setAttribute("aria-hidden", "true");
            document.body.appendChild(backdrop);
        }

        var navItem = profileMenu.closest(".dropdown");

        function syncProfileState() {
            var isOpen = profileMenu.classList.contains("show");
            document.body.classList.toggle("ucm-profile-open", isOpen);
        }

        if (navItem) {
            navItem.addEventListener("show.bs.dropdown", function () {
                document.body.classList.add("ucm-profile-open");
            });
            navItem.addEventListener("shown.bs.dropdown", syncProfileState);
            navItem.addEventListener("hidden.bs.dropdown", function () {
                document.body.classList.remove("ucm-profile-open");
            });
        }

        if (typeof MutationObserver === "function") {
            var observer = new MutationObserver(syncProfileState);
            observer.observe(profileMenu, { attributes: true, attributeFilter: ["class"] });
        }

        backdrop.addEventListener("click", function () {
            if (window.bootstrap && window.bootstrap.Dropdown) {
                window.bootstrap.Dropdown.getOrCreateInstance(profileToggle).hide();
            } else if (window.jQuery && window.jQuery.fn && window.jQuery.fn.dropdown) {
                window.jQuery(profileToggle).dropdown("hide");
            } else {
                profileMenu.classList.remove("show");
                if (navItem) navItem.classList.remove("show");
                profileToggle.setAttribute("aria-expanded", "false");
            }
            document.body.classList.remove("ucm-profile-open");
        });

        syncProfileState();
    }
})();
