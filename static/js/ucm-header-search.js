(function () {
    "use strict";

    function debounce(fn, delay) {
        var timer = null;
        return function () {
            var args = arguments;
            clearTimeout(timer);
            timer = setTimeout(function () {
                fn.apply(null, args);
            }, delay);
        };
    }

    function escapeRegExp(text) {
        return text.replace(/[.*+?^${}()|[\]\\]/g, "\\$&");
    }

    function buildHighlightedSpan(text, tokens) {
        var frag = document.createDocumentFragment();
        var raw = String(text || "");
        if (!raw || !tokens || !tokens.length) {
            frag.appendChild(document.createTextNode(raw));
            return frag;
        }
        var pattern = tokens
            .map(escapeRegExp)
            .filter(Boolean)
            .sort(function (a, b) { return b.length - a.length; })
            .join("|");
        if (!pattern) {
            frag.appendChild(document.createTextNode(raw));
            return frag;
        }
        var regex = new RegExp("(" + pattern + ")", "ig");
        var lastIdx = 0;
        var match;
        while ((match = regex.exec(raw)) !== null) {
            if (match.index > lastIdx) {
                frag.appendChild(document.createTextNode(raw.slice(lastIdx, match.index)));
            }
            var mark = document.createElement("mark");
            mark.className = "ucm-hdr-mark";
            mark.textContent = match[0];
            frag.appendChild(mark);
            lastIdx = regex.lastIndex;
            if (!match[0].length) break;
        }
        if (lastIdx < raw.length) {
            frag.appendChild(document.createTextNode(raw.slice(lastIdx)));
        }
        return frag;
    }

    document.addEventListener("DOMContentLoaded", function () {
        var root = document.getElementById("ucmHeaderStudentSearch");
        var input = document.getElementById("ucmHeaderStudentInput");
        var clearBtn = document.getElementById("ucmHeaderStudentClear");
        var spinner = document.getElementById("ucmHeaderStudentSpinner");
        var dropdown = document.getElementById("ucmHeaderStudentDropdown");
        var combobox = root ? root.querySelector(".ucm-hdr-search-box") : null;
        var mobileToggle = document.getElementById("ucmMobileStudentSearchToggle");
        var mobileClose = document.getElementById("ucmMobileStudentSearchClose");

        if (!root || !input || !dropdown) return;

        var searchUrl = root.dataset.searchUrl || "";
        var studentListUrl = root.dataset.studentListUrl || "";
        var academicYearId = root.dataset.academicYear || "";
        var userScope = root.dataset.userScope || "0";
        var recentKey = "ucm.recentStudentSearch." + userScope;

        var queryCache = new Map();
        var activeRequest = null;
        var spinnerTimer = null;
        var activeIndex = -1;

        function readRecent() {
            try {
                var parsed = JSON.parse(sessionStorage.getItem(recentKey) || "[]");
                return Array.isArray(parsed) ? parsed : [];
            } catch (_err) {
                return [];
            }
        }

        function writeRecent(items) {
            try {
                sessionStorage.setItem(recentKey, JSON.stringify(items.slice(0, 4)));
            } catch (_err) {}
        }

        function rememberStudent(item) {
            if (!item || !item.id) return;
            var current = readRecent().filter(function (existing) {
                return String(existing.id) !== String(item.id);
            });
            current.unshift({
                id: item.id,
                name: item.name || "",
                initials: item.initials || "ST",
                admission_number: item.admission_number || "",
                class_division: item.class_division || "",
                profile_url: item.profile_url || "",
                collect_fee_url: item.collect_fee_url || "",
                primary_url: item.primary_url || "",
                is_active: item.is_active !== false
            });
            writeRecent(current);
        }

        function setExpanded(open) {
            dropdown.classList.toggle("is-open", open);
            if (combobox) combobox.setAttribute("aria-expanded", open ? "true" : "false");
            if (!open) activeIndex = -1;
        }

        function showSpinner(visible) {
            if (!spinner) return;
            spinner.classList.toggle("d-none", !visible);
        }

        function syncClearButton() {
            if (!clearBtn) return;
            clearBtn.hidden = !input.value.trim();
        }

        function closeMobileBar() {
            root.classList.remove("is-mobile-open");
            if (mobileToggle) mobileToggle.setAttribute("aria-expanded", "false");
        }

        function openMobileBar() {
            root.classList.add("is-mobile-open");
            if (mobileToggle) mobileToggle.setAttribute("aria-expanded", "true");
            setTimeout(function () {
                input.focus();
                input.select();
            }, 30);
        }

        function getSelectableRows() {
            return Array.from(dropdown.querySelectorAll(".ucm-hdr-item[data-href]"));
        }

        function updateActiveRow(newIndex) {
            var rows = getSelectableRows();
            if (!rows.length) {
                activeIndex = -1;
                return;
            }
            if (newIndex < 0) newIndex = rows.length - 1;
            if (newIndex >= rows.length) newIndex = 0;
            activeIndex = newIndex;
            rows.forEach(function (row, idx) {
                var selected = idx === activeIndex;
                row.classList.toggle("is-active", selected);
                row.setAttribute("aria-selected", selected ? "true" : "false");
                if (selected) {
                    row.scrollIntoView({ block: "nearest" });
                }
            });
        }

        function buildResultItem(item, tokens) {
            var hasHref = Boolean(item.primary_url);
            var row = document.createElement(hasHref ? "a" : "div");
            row.className = "ucm-hdr-item";
            row.setAttribute("role", "option");
            row.setAttribute("aria-selected", "false");
            if (hasHref) {
                row.href = item.primary_url;
                row.dataset.href = item.primary_url;
            }

            row.addEventListener("click", function () {
                rememberStudent(item);
            });

            var avatar = document.createElement("div");
            avatar.className = "ucm-hdr-avatar";
            avatar.textContent = item.initials || "ST";
            var dot = document.createElement("span");
            dot.className = "ucm-hdr-status-dot" + (item.is_active ? " is-active" : "");
            avatar.appendChild(dot);

            var main = document.createElement("div");
            main.className = "ucm-hdr-item-main";

            var top = document.createElement("div");
            top.className = "ucm-hdr-item-top";
            var nameEl = document.createElement("span");
            nameEl.className = "ucm-hdr-name";
            nameEl.appendChild(buildHighlightedSpan(item.name || "Student", tokens));
            top.appendChild(nameEl);

            if (item.class_division) {
                var divPill = document.createElement("span");
                divPill.className = "ucm-hdr-pill";
                divPill.textContent = item.class_division;
                top.appendChild(divPill);
            }
            if (!item.is_active && item.status_label) {
                var statusPill = document.createElement("span");
                statusPill.className = "ucm-hdr-pill is-inactive";
                statusPill.textContent = item.status_label;
                top.appendChild(statusPill);
            }

            var metaEl = document.createElement("div");
            metaEl.className = "ucm-hdr-meta";
            var metaParts = [];
            if (item.admission_number) metaParts.push("Adm: " + item.admission_number);
            if (item.roll_number) metaParts.push("Roll: " + item.roll_number);
            if (item.guardian_name) metaParts.push(item.guardian_name);
            if (item.phone) metaParts.push(item.phone);
            metaEl.appendChild(buildHighlightedSpan(metaParts.join(" · "), tokens));

            main.appendChild(top);
            main.appendChild(metaEl);

            row.appendChild(avatar);
            row.appendChild(main);

            if (item.collect_fee_url) {
                var actions = document.createElement("div");
                actions.className = "ucm-hdr-actions";
                var feeLink = document.createElement("a");
                feeLink.className = "ucm-hdr-action-pill";
                feeLink.href = item.collect_fee_url;
                feeLink.title = "Collect Fee";
                feeLink.innerHTML = '<i class="bi bi-cash-coin" aria-hidden="true"></i><span>Fee</span>';
                feeLink.addEventListener("click", function (ev) {
                    ev.stopPropagation();
                    rememberStudent(item);
                });
                actions.appendChild(feeLink);
                row.appendChild(actions);
            }

            return row;
        }

        function renderRecentOrHint() {
            var recent = readRecent();
            dropdown.innerHTML = "";
            if (!recent.length) {
                var hint = document.createElement("div");
                hint.className = "ucm-hdr-empty";
                hint.textContent = "Type at least 2 characters (name, admission no, roll no, or phone).";
                dropdown.appendChild(hint);
                setExpanded(true);
                return;
            }
            var head = document.createElement("div");
            head.className = "ucm-hdr-section-head";
            var title = document.createElement("span");
            title.textContent = "Recent Students";
            var clearRecentBtn = document.createElement("button");
            clearRecentBtn.type = "button";
            clearRecentBtn.className = "ucm-hdr-recent-clear";
            clearRecentBtn.textContent = "Clear";
            clearRecentBtn.addEventListener("click", function (ev) {
                ev.preventDefault();
                ev.stopPropagation();
                try { sessionStorage.removeItem(recentKey); } catch (_err) {}
                setExpanded(false);
            });
            head.appendChild(title);
            head.appendChild(clearRecentBtn);

            var list = document.createElement("div");
            list.className = "ucm-hdr-list";
            recent.forEach(function (item) {
                list.appendChild(buildResultItem(item, []));
            });

            dropdown.appendChild(head);
            dropdown.appendChild(list);
            setExpanded(true);
        }

        function renderResults(payload, rawQuery) {
            dropdown.innerHTML = "";
            var items = Array.isArray(payload.results) ? payload.results : [];
            var tokens = rawQuery.trim().split(/\s+/).filter(Boolean);

            if (!items.length) {
                var empty = document.createElement("div");
                empty.className = "ucm-hdr-empty";
                empty.textContent = 'No students matched "' + rawQuery.trim() + '".';
                dropdown.appendChild(empty);
                if (studentListUrl) {
                    var foot = document.createElement("div");
                    foot.className = "ucm-hdr-footer";
                    foot.innerHTML = "<span>Try Students directory for advanced filters</span>";
                    var link = document.createElement("a");
                    link.className = "ucm-hdr-view-all";
                    link.href = studentListUrl + "?search=" + encodeURIComponent(rawQuery.trim());
                    link.textContent = "Search in Students →";
                    foot.appendChild(link);
                    dropdown.appendChild(foot);
                }
                setExpanded(true);
                return;
            }

            var head = document.createElement("div");
            head.className = "ucm-hdr-section-head";
            var countSpan = document.createElement("span");
            var total = Number(payload.total_matches || items.length);
            countSpan.textContent = total > items.length
                ? "Top " + items.length + " of " + total + " matches"
                : total + " match" + (total === 1 ? "" : "es");
            var kbdHint = document.createElement("span");
            kbdHint.textContent = "↑↓ Enter";
            head.appendChild(countSpan);
            head.appendChild(kbdHint);

            var list = document.createElement("div");
            list.className = "ucm-hdr-list";
            items.forEach(function (item) {
                list.appendChild(buildResultItem(item, tokens));
            });

            dropdown.appendChild(head);
            dropdown.appendChild(list);

            if (payload.view_all_url) {
                var footer = document.createElement("div");
                footer.className = "ucm-hdr-footer";
                var info = document.createElement("span");
                info.textContent = total > items.length ? (total - items.length) + " more matching records" : "Open full student table";
                var viewAll = document.createElement("a");
                viewAll.className = "ucm-hdr-view-all";
                viewAll.href = payload.view_all_url;
                viewAll.textContent = "View all in Students →";
                footer.appendChild(info);
                footer.appendChild(viewAll);
                dropdown.appendChild(footer);
            }

            setExpanded(true);
            activeIndex = -1;
        }

        function fetchStudents(query) {
            if (!searchUrl) return;
            var cacheKey = (academicYearId || "all") + "::" + query.toLowerCase();
            if (queryCache.has(cacheKey)) {
                renderResults(queryCache.get(cacheKey), query);
                return;
            }

            if (activeRequest) activeRequest.abort();
            activeRequest = new AbortController();

            clearTimeout(spinnerTimer);
            spinnerTimer = setTimeout(function () {
                showSpinner(true);
            }, 90);

            var url = new URL(searchUrl, window.location.origin);
            url.searchParams.set("q", query);
            if (academicYearId) url.searchParams.set("academic_year", academicYearId);

            fetch(url.toString(), {
                signal: activeRequest.signal,
                headers: { "X-Requested-With": "XMLHttpRequest" }
            })
                .then(function (resp) {
                    if (!resp.ok) throw new Error("Search failed");
                    return resp.json();
                })
                .then(function (payload) {
                    if (queryCache.size >= 40) {
                        var oldestKey = queryCache.keys().next().value;
                        queryCache.delete(oldestKey);
                    }
                    queryCache.set(cacheKey, payload);
                    if (input.value.trim() === query) {
                        renderResults(payload, query);
                    }
                })
                .catch(function (err) {
                    if (err && err.name === "AbortError") return;
                    dropdown.innerHTML = "";
                    var msg = document.createElement("div");
                    msg.className = "ucm-hdr-empty text-danger";
                    msg.textContent = "Unable to search students right now.";
                    dropdown.appendChild(msg);
                    setExpanded(true);
                })
                .finally(function () {
                    clearTimeout(spinnerTimer);
                    showSpinner(false);
                });
        }

        var debouncedFetch = debounce(function () {
            var q = input.value.trim();
            if (q.length < 2) {
                if (activeRequest) activeRequest.abort();
                clearTimeout(spinnerTimer);
                showSpinner(false);
                renderRecentOrHint();
                return;
            }
            fetchStudents(q);
        }, 200);

        input.addEventListener("focus", function () {
            var q = input.value.trim();
            if (q.length >= 2) {
                fetchStudents(q);
            } else {
                renderRecentOrHint();
            }
        });

        input.addEventListener("input", function () {
            syncClearButton();
            debouncedFetch();
        });

        input.addEventListener("keydown", function (event) {
            if (event.key === "ArrowDown") {
                event.preventDefault();
                if (!dropdown.classList.contains("is-open")) return;
                updateActiveRow(activeIndex + 1);
                return;
            }
            if (event.key === "ArrowUp") {
                event.preventDefault();
                if (!dropdown.classList.contains("is-open")) return;
                updateActiveRow(activeIndex - 1);
                return;
            }
            if (event.key === "Enter") {
                var rows = getSelectableRows();
                if (activeIndex >= 0 && rows[activeIndex]) {
                    event.preventDefault();
                    rows[activeIndex].click();
                    window.location.href = rows[activeIndex].dataset.href;
                    return;
                }
                var q = input.value.trim();
                if (q && studentListUrl) {
                    event.preventDefault();
                    window.location.href = studentListUrl + "?search=" + encodeURIComponent(q);
                }
                return;
            }
            if (event.key === "Escape") {
                event.preventDefault();
                setExpanded(false);
                closeMobileBar();
                input.blur();
            }
        });

        if (clearBtn) {
            clearBtn.addEventListener("click", function () {
                input.value = "";
                syncClearButton();
                input.focus();
                renderRecentOrHint();
            });
        }

        if (mobileToggle) {
            mobileToggle.addEventListener("click", function (ev) {
                ev.stopPropagation();
                if (root.classList.contains("is-mobile-open")) {
                    setExpanded(false);
                    closeMobileBar();
                } else {
                    openMobileBar();
                }
            });
        }

        if (mobileClose) {
            mobileClose.addEventListener("click", function () {
                setExpanded(false);
                closeMobileBar();
            });
        }

        document.addEventListener("click", function (event) {
            if (!root.contains(event.target) && (!mobileToggle || !mobileToggle.contains(event.target))) {
                setExpanded(false);
                closeMobileBar();
            }
        });

        document.addEventListener("keydown", function (event) {
            if ((event.ctrlKey || event.metaKey) && String(event.key || "").toLowerCase() === "k") {
                event.preventDefault();
                if (window.innerWidth < 768) {
                    openMobileBar();
                } else {
                    input.focus();
                    input.select();
                }
            }
        });
    });
})();
