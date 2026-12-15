(function () {
    "use strict";

    function inferFallbackFilename(form, response, requestUrl) {
        var disposition = response.headers.get("content-disposition") || "";
        var utf8Match = disposition.match(/filename\*\s*=\s*(?:UTF-8''|utf-8'')([^;\r\n]+)/i);
        if (utf8Match && utf8Match[1]) {
            try {
                return decodeURIComponent(utf8Match[1].trim().replace(/^["']|["']$/g, ""));
            } catch (e) {
                return utf8Match[1].trim().replace(/^["']|["']$/g, "");
            }
        }

        var simpleMatch = disposition.match(/filename\s*=\s*"([^"]+)"|filename\s*=\s*([^;\r\n]+)/i);
        if (simpleMatch) {
            var extracted = (simpleMatch[1] || simpleMatch[2] || "").trim().replace(/^["']|["']$/g, "");
            if (extracted) {
                return extracted.split("/").pop().split("\\").pop();
            }
        }

        var contentType = (response.headers.get("content-type") || "").toLowerCase();
        var ext = "csv";
        if (contentType.indexOf("pdf") !== -1) {
            ext = "pdf";
        } else if (contentType.indexOf("spreadsheetml") !== -1 || contentType.indexOf("excel") !== -1) {
            ext = "xlsx";
        }

        var pathname = (requestUrl && requestUrl.pathname) || "";
        var baseName = "export";
        if (pathname.indexOf("student") !== -1) baseName = "students_export";
        else if (pathname.indexOf("attendance") !== -1) baseName = "attendance_export";
        else if (pathname.indexOf("lead") !== -1) baseName = "leads_export";
        else if (pathname.indexOf("visitor") !== -1) baseName = "visitors_export";
        else if (pathname.indexOf("expense") !== -1) baseName = "expenses_export";
        return baseName + "." + ext;
    }

    function ensureFeedbackBanner(form) {
        var existing = form.querySelector("[data-ucm-export-feedback]");
        if (existing) {
            return existing;
        }
        var banner = document.createElement("div");
        banner.className = "ucm-export-feedback";
        banner.setAttribute("data-ucm-export-feedback", "true");
        banner.setAttribute("role", "status");
        banner.setAttribute("aria-live", "polite");
        banner.hidden = true;

        var footer = form.querySelector(".modal-footer, .expense-export-footer, .ucm-pro-export-footer");
        if (footer && footer.parentNode === form) {
            form.insertBefore(banner, footer);
        } else {
            var body = form.querySelector(".modal-body, .expense-export-body, .ucm-pro-export-body");
            if (body) {
                body.appendChild(banner);
            } else {
                form.appendChild(banner);
            }
        }
        return banner;
    }

    function clearFeedback(form) {
        var banner = form.querySelector("[data-ucm-export-feedback]");
        if (banner) {
            banner.hidden = true;
            banner.classList.remove("is-success", "is-error");
            banner.innerHTML = "";
        }
    }

    function showFeedback(form, type, title, detail) {
        var banner = ensureFeedbackBanner(form);
        banner.className = "ucm-export-feedback " + (type === "error" ? "is-error" : "is-success");
        banner.innerHTML = "";

        var icon = document.createElement("i");
        icon.className = type === "error" ? "bi bi-exclamation-circle-fill" : "bi bi-check-circle-fill";
        icon.setAttribute("aria-hidden", "true");

        var textWrap = document.createElement("div");
        textWrap.className = "ucm-export-feedback-copy";

        var strong = document.createElement("strong");
        strong.textContent = title;
        textWrap.appendChild(strong);

        if (detail) {
            var span = document.createElement("span");
            span.textContent = detail;
            textWrap.appendChild(span);
        }

        var closeBtn = document.createElement("button");
        closeBtn.type = "button";
        closeBtn.className = "ucm-export-feedback-close";
        closeBtn.setAttribute("aria-label", "Dismiss message");
        closeBtn.textContent = "\u2715";
        closeBtn.addEventListener("click", function () {
            clearFeedback(form);
        });

        banner.appendChild(icon);
        banner.appendChild(textWrap);
        banner.appendChild(closeBtn);
        banner.hidden = false;
    }

    function triggerDownload(blob, filename) {
        var objectUrl = window.URL.createObjectURL(blob);
        var link = document.createElement("a");
        link.href = objectUrl;
        link.download = filename || "export";
        link.style.display = "none";
        document.body.appendChild(link);
        link.click();
        link.remove();
        window.setTimeout(function () {
            window.URL.revokeObjectURL(objectUrl);
        }, 2000);
    }

    function buildGetUrl(form) {
        var actionAttr = form.getAttribute("action") || window.location.href;
        var url = new URL(actionAttr, window.location.href);
        var formData = new FormData(form);
        var entries = [];
        formData.forEach(function (value, key) {
            if (typeof value === "string") {
                entries.push([key, value]);
            }
        });

        // Replace any query parameters supplied by form inputs while keeping unrelated base query args.
        var inputKeys = new Set(entries.map(function (pair) { return pair[0]; }));
        inputKeys.forEach(function (key) {
            url.searchParams.delete(key);
        });
        entries.forEach(function (pair) {
            url.searchParams.append(pair[0], pair[1]);
        });
        return url;
    }

    document.addEventListener("submit", function (event) {
        var form = event.target;
        if (!(form instanceof HTMLFormElement) || form.dataset.ucmExportForm !== "true") {
            return;
        }
        if (event.defaultPrevented) {
            return;
        }
        if (!window.fetch || !window.URL || typeof window.URL.createObjectURL !== "function") {
            return;
        }

        event.preventDefault();
        if (form.dataset.ucmExportPending === "true") {
            return;
        }

        var submitter = event.submitter || form.querySelector('button[type="submit"], input[type="submit"]');
        var originalHtml = submitter && submitter.tagName === "BUTTON" ? submitter.innerHTML : null;
        var originalValue = submitter && submitter.tagName === "INPUT" ? submitter.value : null;

        form.dataset.ucmExportPending = "true";
        clearFeedback(form);

        if (submitter) {
            submitter.disabled = true;
            if (submitter.tagName === "BUTTON") {
                submitter.innerHTML = '<span class="spinner-border spinner-border-sm" role="status" aria-hidden="true"></span> Exporting...';
            } else if (submitter.tagName === "INPUT") {
                submitter.value = "Exporting...";
            }
        }

        var requestUrl = buildGetUrl(form);

        fetch(requestUrl.toString(), {
            method: "GET",
            credentials: "same-origin",
            headers: {
                "X-Requested-With": "XMLHttpRequest"
            }
        })
            .then(function (response) {
                var contentType = (response.headers.get("content-type") || "").toLowerCase();
                if (!response.ok) {
                    throw new Error("Export failed with status " + response.status);
                }
                if (contentType.indexOf("text/html") !== -1) {
                    window.location.assign(requestUrl.toString());
                    return null;
                }
                var filename = inferFallbackFilename(form, response, requestUrl);
                return response.blob().then(function (blob) {
                    return { blob: blob, filename: filename };
                });
            })
            .then(function (result) {
                if (!result) {
                    return;
                }
                triggerDownload(result.blob, result.filename);
                showFeedback(
                    form,
                    "success",
                    "Export completed successfully.",
                    result.filename + " has been downloaded."
                );
                if (typeof window.ucmShowToast === "function") {
                    window.ucmShowToast("Export downloaded successfully: " + result.filename, "success");
                }
            })
            .catch(function () {
                showFeedback(
                    form,
                    "error",
                    "Export failed.",
                    "Could not generate the export file. Please try again."
                );
                if (typeof window.ucmShowToast === "function") {
                    window.ucmShowToast("Could not generate the export file. Please try again.", "error");
                }
            })
            .finally(function () {
                delete form.dataset.ucmExportPending;
                if (submitter) {
                    submitter.disabled = false;
                    if (submitter.tagName === "BUTTON" && originalHtml !== null) {
                        submitter.innerHTML = originalHtml;
                    } else if (submitter.tagName === "INPUT" && originalValue !== null) {
                        submitter.value = originalValue;
                    }
                }
            });
    });

    document.addEventListener("hidden.bs.modal", function (event) {
        var modal = event.target;
        if (!(modal instanceof Element)) return;
        modal.querySelectorAll('form[data-ucm-export-form="true"]').forEach(clearFeedback);
    });

    document.addEventListener("click", function (event) {
        var dismissBtn = event.target instanceof Element
            ? event.target.closest('[data-bs-dismiss="modal"], [data-dismiss="modal"]')
            : null;
        if (!dismissBtn) return;
        var modal = dismissBtn.closest(".modal");
        if (modal) {
            modal.querySelectorAll('form[data-ucm-export-form="true"]').forEach(clearFeedback);
        }
    });
})();
