/**
     * Template Name: NiceAdmin - v2.5.0
     * Template URL: https://bootstrapmade.com/nice-admin-bootstrap-admin-html-template/
     * Author: BootstrapMade.com
     * License: https://bootstrapmade.com/license/
     */
    (function () {
        "use strict";

        /**
         * Easy selector helper function
         */
        const select = (el, all = false) => {
            el = el.trim()
            if (all) {
                return [...document.querySelectorAll(el)]
            } else {
                return document.querySelector(el)
            }
        }

        /**
         * Easy event listener function
         */
        const on = (type, el, listener, all = false) => {
            if (all) {
                select(el, all).forEach(e => e.addEventListener(type, listener))
            } else {
                select(el, all).addEventListener(type, listener)
            }
        }

        /**
         * Easy on scroll event listener 
         */
        const onscroll = (el, listener) => {
            el.addEventListener('scroll', listener)
        }

        /**
         * Sidebar toggle + desktop icon-rail persistence + mobile drawer backdrop
         */
        const DESKTOP_BP = 1200;
        const RAIL_STORAGE_KEY = "ultramatrix.sidebar.railCollapsed";

        const isDesktopViewport = () => window.innerWidth >= DESKTOP_BP;

        const readRailPref = () => {
            try {
                return localStorage.getItem(RAIL_STORAGE_KEY) === "true";
            } catch (err) {
                return false;
            }
        };

        const writeRailPref = (collapsed) => {
            try {
                localStorage.setItem(RAIL_STORAGE_KEY, collapsed ? "true" : "false");
            } catch (err) {}
        };

        const syncToggleButtons = () => {
            const collapsed = document.body.classList.contains("toggle-sidebar");
            const desktop = isDesktopViewport();
            const isRail = desktop && collapsed;
            const isMobileOpen = !desktop && collapsed;

            select(".toggle-sidebar-btn", true).forEach((btn) => {
                const hint = desktop
                    ? (isRail ? "Expand navigation menu" : "Collapse menu to icons")
                    : (isMobileOpen ? "Close navigation menu" : "Open navigation menu");
                btn.setAttribute("aria-expanded", (!collapsed || isMobileOpen) ? "true" : "false");
                btn.setAttribute("aria-label", hint);
                btn.setAttribute("data-ucm-hint", hint);

                const icon = btn.tagName === "I" ? btn : btn.querySelector("i");
                if (icon) {
                    icon.className = desktop
                        ? (isRail ? "bi bi-layout-sidebar" : "bi bi-layout-sidebar-inset")
                        : (isMobileOpen ? "bi bi-x-lg" : "bi bi-list");
                }
            });

            const railBtn = select("#ucmSidebarRailToggle");
            if (railBtn) {
                const railHint = desktop
                    ? (isRail ? "Expand navigation menu" : "Collapse to icon-only menu")
                    : "Close navigation menu";
                railBtn.setAttribute("aria-expanded", isRail ? "false" : "true");
                railBtn.setAttribute("aria-label", railHint);
                railBtn.setAttribute("data-ucm-hint", railHint);

                const railIcon = railBtn.querySelector("i");
                if (railIcon) {
                    railIcon.className = desktop
                        ? (isRail ? "bi bi-chevron-double-right" : "bi bi-chevron-double-left")
                        : "bi bi-x-lg";
                }
            }

            const backdrop = select("#ucmSidebarBackdrop");
            if (backdrop) {
                backdrop.classList.toggle("is-visible", isMobileOpen);
            }
        };

        const setSidebarCollapsed = (collapsed, { persistDesktop = true } = {}) => {
            document.body.classList.toggle("toggle-sidebar", collapsed);
            if (persistDesktop && isDesktopViewport()) {
                writeRailPref(collapsed);
            }
            syncToggleButtons();
            document.dispatchEvent(new CustomEvent("ucm:sidebar-toggled", {
                detail: {
                    collapsed: collapsed,
                    isDesktopRail: isDesktopViewport() && collapsed
                }
            }));
        };

        const toggleSidebar = (forceState) => {
            const next = typeof forceState === "boolean"
                ? forceState
                : !document.body.classList.contains("toggle-sidebar");
            setSidebarCollapsed(next);
        };

        window.ucmSetSidebarCollapsed = setSidebarCollapsed;
        window.ucmToggleSidebar = toggleSidebar;
        window.ucmSyncSidebarToggleUI = syncToggleButtons;

        // Restore desktop rail preference on load without keeping mobile drawer open
        if (isDesktopViewport()) {
            document.body.classList.toggle("toggle-sidebar", readRailPref());
        } else {
            document.body.classList.remove("toggle-sidebar");
        }
        syncToggleButtons();

        if (select('.toggle-sidebar-btn')) {
            on('click', '.toggle-sidebar-btn', function (e) {
                e.preventDefault();
                toggleSidebar();
            }, true);
        }

        if (select('#ucmSidebarRailToggle')) {
            on('click', '#ucmSidebarRailToggle', function (e) {
                e.preventDefault();
                toggleSidebar();
            });
        }

        if (select('#ucmSidebarBackdrop')) {
            on('click', '#ucmSidebarBackdrop', function () {
                if (!isDesktopViewport()) {
                    setSidebarCollapsed(false, { persistDesktop: false });
                }
            });
        }

        let lastDesktopState = isDesktopViewport();
        window.addEventListener("resize", function () {
            const nowDesktop = isDesktopViewport();
            if (nowDesktop !== lastDesktopState) {
                lastDesktopState = nowDesktop;
                if (nowDesktop) {
                    setSidebarCollapsed(readRailPref(), { persistDesktop: false });
                } else {
                    setSidebarCollapsed(false, { persistDesktop: false });
                }
            } else {
                syncToggleButtons();
            }
        });

        /**
         * Search bar toggle
         */
        if (select('.search-bar-toggle')) {
            on('click', '.search-bar-toggle', function (e) {
                select('.search-bar').classList.toggle('search-bar-show')
            })
        }

        /**
         * Navbar links active state on scroll
         */
        let navbarlinks = select('#navbar .scrollto', true)
        const navbarlinksActive = () => {
            let position = window.scrollY + 200
            navbarlinks.forEach(navbarlink => {
                if (!navbarlink.hash) return
                let section = select(navbarlink.hash)
                if (!section) return
                if (position >= section.offsetTop && position <= (section.offsetTop + section
                        .offsetHeight)) {
                    navbarlink.classList.add('active')
                } else {
                    navbarlink.classList.remove('active')
                }
            })
        }
        window.addEventListener('load', navbarlinksActive)
        onscroll(document, navbarlinksActive)

        /**
         * Toggle .header-scrolled class to #header when page is scrolled
         */
        let selectHeader = select('#header')
        if (selectHeader) {
            const headerScrolled = () => {
                if (window.scrollY > 100) {
                    selectHeader.classList.add('header-scrolled')
                } else {
                    selectHeader.classList.remove('header-scrolled')
                }
            }
            window.addEventListener('load', headerScrolled)
            onscroll(document, headerScrolled)
        }


    })();