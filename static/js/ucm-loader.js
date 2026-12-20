(function () {
    "use strict";

    var DEFAULT_TITLE = "Loading Workspace...";
    var DEFAULT_SUB = "Preparing live records & analytics";

    var barTimer = null;
    var overlayDelayTimer = null;
    var failsafeTimer = null;
    var initialFailsafeTimer = null;
    var currentProgress = 0;

    function getElements() {
        return {
            wrapper: document.getElementById("loader-wrapper"),
            topBar: document.getElementById("ucmTopProgress"),
            titleEl: document.getElementById("ucmLoaderTitle"),
            subEl: document.getElementById("ucmLoaderSub")
        };
    }

    function setLabels(title, subtitle) {
        var els = getElements();
        if (els.titleEl) {
            els.titleEl.textContent = title || DEFAULT_TITLE;
        }
        if (els.subEl) {
            els.subEl.textContent = subtitle || DEFAULT_SUB;
        }
    }

    function startBar() {
        var els = getElements();
        if (!els.topBar) return;
        window.clearInterval(barTimer);
        currentProgress = 18;
        els.topBar.classList.add("is-active");
        els.topBar.style.width = currentProgress + "%";
        barTimer = window.setInterval(function () {
            if (currentProgress < 88) {
                currentProgress += currentProgress < 50 ? 11 : 4;
                els.topBar.style.width = Math.min(currentProgress, 88) + "%";
            }
        }, 180);
    }

    function doneBar() {
        var els = getElements();
        window.clearInterval(barTimer);
        barTimer = null;
        if (!els.topBar) return;
        if (!els.topBar.classList.contains("is-active")) {
            els.topBar.style.width = "0%";
            return;
        }
        els.topBar.style.width = "100%";
        window.setTimeout(function () {
            var currentEls = getElements();
            if (currentEls.topBar) {
                currentEls.topBar.classList.remove("is-active");
                currentEls.topBar.style.width = "0%";
            }
        }, 220);
    }

    function show(title, options) {
        var els = getElements();
        var opts = options || {};
        setLabels(title || DEFAULT_TITLE, opts.subtitle || DEFAULT_SUB);
        startBar();

        window.clearTimeout(overlayDelayTimer);
        window.clearTimeout(failsafeTimer);

        var delay = typeof opts.delayMs === "number" ? opts.delayMs : 0;
        var revealOverlay = function () {
            var currentEls = getElements();
            if (currentEls.wrapper) {
                currentEls.wrapper.classList.remove("is-hidden");
                currentEls.wrapper.style.display = "";
            }
        };

        if (delay > 0) {
            overlayDelayTimer = window.setTimeout(revealOverlay, delay);
        } else {
            revealOverlay();
        }

        // Prevent a stalled external script or aborted download from trapping the user
        var maxDuration = typeof opts.timeoutMs === "number" ? opts.timeoutMs : 12000;
        failsafeTimer = window.setTimeout(function () {
            hide();
        }, maxDuration);
    }

    function hide() {
        window.clearTimeout(overlayDelayTimer);
        window.clearTimeout(failsafeTimer);
        window.clearTimeout(initialFailsafeTimer);
        overlayDelayTimer = null;
        failsafeTimer = null;
        initialFailsafeTimer = null;

        var els = getElements();
        if (els.wrapper) {
            els.wrapper.classList.add("is-hidden");
            els.wrapper.style.display = "";
        }
        doneBar();
    }

    function isExportOrDownloadUrl(rawUrl) {
        if (!rawUrl) return false;
        var lower = String(rawUrl).toLowerCase();
        return /\/export\/?([?#]|$)|[?&]export=|[?&]format=(pdf|excel|xlsx|csv)|\/download\/|import-template|\/template-library\/.*\/(view|download)/.test(lower);
    }

    function friendlyLinkTitle(anchor) {
        if (anchor.dataset.loaderTitle) {
            return anchor.dataset.loaderTitle;
        }
        var label = (anchor.getAttribute("aria-label") || anchor.dataset.navTitle || anchor.textContent || "")
            .replace(/\s+/g, " ")
            .trim();
        if (!label || label.length > 36) {
            return "Loading Page...";
        }
        return "Opening " + label + "...";
    }

    function shouldShowLoaderForLink(anchor, event) {
        if (!anchor || event.defaultPrevented) return false;
        if (event.button !== 0 || event.metaKey || event.ctrlKey || event.shiftKey || event.altKey) return false;
        if (anchor.hasAttribute("download")) return false;
        if (anchor.dataset.noLoader === "true" || anchor.dataset.ucmModal === "true") return false;
        if (anchor.dataset.bsToggle || anchor.dataset.toggle) return false;

        var target = (anchor.getAttribute("target") || "").trim().toLowerCase();
        if (target && target !== "_self") return false;

        var rawHref = (anchor.getAttribute("href") || "").trim();
        if (!rawHref || rawHref === "#" || rawHref.indexOf("javascript:") === 0 || rawHref.indexOf("mailto:") === 0 || rawHref.indexOf("tel:") === 0) {
            return false;
        }
        if (isExportOrDownloadUrl(rawHref)) {
            return false;
        }

        try {
            var resolved = new URL(anchor.href, window.location.href);
            if (resolved.origin !== window.location.origin) return false;
            // Ignore pure in-page hash jumps
            if (
                resolved.pathname === window.location.pathname &&
                resolved.search === window.location.search &&
                resolved.hash
            ) {
                return false;
            }
        } catch (err) {
            return false;
        }
        return true;
    }

    function shouldShowLoaderForForm(form, event) {
        if (!form || event.defaultPrevented) return false;
        if (form.dataset.noLoader === "true" || form.dataset.ucmExportForm === "true") return false;
        if (form.dataset.submitLock === "off" && isExportOrDownloadUrl(form.getAttribute("action"))) return false;

        var target = (form.getAttribute("target") || "").trim().toLowerCase();
        if (target && target !== "_self") return false;
        if (isExportOrDownloadUrl(form.getAttribute("action"))) return false;

        var formatInput = form.querySelector('input[name="format"], input[name="export"], select[name="export"]');
        if (formatInput && /^(pdf|excel|xlsx|csv)$/i.test(String(formatInput.value || "").trim())) {
            return false;
        }
        return true;
    }

    function friendlyFormTitle(form) {
        if (form.dataset.loaderTitle) {
            return form.dataset.loaderTitle;
        }
        var action = String(form.getAttribute("action") || "").toLowerCase();
        if (action.indexOf("login") !== -1) return "Signing You In...";
        if (action.indexOf("logout") !== -1) return "Signing Out...";
        if (action.indexOf("academic_year_switch") !== -1) return "Switching Academic Session...";
        if (action.indexOf("delete") !== -1) return "Removing Record...";
        if ((form.method || "").toLowerCase() === "get") return "Updating Results...";
        return "Saving Changes...";
    }

    // Dissolve initial loader cleanly as soon as DOM is interactive + failsafe if needed
    function handleInitialReady() {
        var els = getElements();
        if (els.wrapper && !els.wrapper.classList.contains("is-hidden")) {
            window.setTimeout(hide, 120);
        } else {
            hide();
        }
    }

    if (document.readyState === "loading") {
        document.addEventListener("DOMContentLoaded", handleInitialReady, { once: true });
    } else {
        handleInitialReady();
    }

    // Hard failsafe ensures initial load never blocks longer than 2.8 seconds
    initialFailsafeTimer = window.setTimeout(hide, 2800);

    // Ensure browser back/forward navigation (bfcache) always reveals the clean UI
    window.addEventListener("pageshow", function () {
        hide();
    });

    // Global link navigation transitions (top bar immediate, card delayed 220ms to avoid flash on fast loads)
    document.addEventListener("click", function (event) {
        var targetEl = event.target instanceof Element ? event.target : null;
        var anchor = targetEl ? targetEl.closest("a[href]") : null;
        if (!anchor) return;

        window.setTimeout(function () {
            if (!shouldShowLoaderForLink(anchor, event)) return;
            show(friendlyLinkTitle(anchor), {
                subtitle: "Navigating to next view",
                delayMs: 220,
                timeoutMs: 12000
            });
        }, 0);
    }, false);

    // Global form submission transitions
    document.addEventListener("submit", function (event) {
        var form = event.target instanceof HTMLFormElement ? event.target : null;
        if (!form) return;

        window.setTimeout(function () {
            if (!shouldShowLoaderForForm(form, event)) return;
            show(friendlyFormTitle(form), {
                subtitle: "Please wait while we process your request",
                delayMs: 160,
                timeoutMs: 15000
            });
        }, 0);
    }, false);

    window.UcmLoader = {
        show: show,
        hide: hide,
        startBar: startBar,
        doneBar: doneBar
    };
})();
