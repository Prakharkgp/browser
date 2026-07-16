import json
import logging
import os
import re
import sys
import uuid
from datetime import datetime
from urllib.parse import urlparse

try:
    from browser.qt_compat import (
        QT_VERSION,
        QApplication,
        QCheckBox,
        QFrame,
        QHBoxLayout,
        QLabel,
        QLineEdit,
        QMainWindow,
        QPushButton,
        QScrollArea,
        QSplitter,
        QTabWidget,
        QTextEdit,
        QTimer,
        QUrl,
        QVBoxLayout,
        QWebEnginePage,
        QWebEngineProfile,
        QWebEngineUrlRequestInterceptor,
        QWebEngineView,
        QWidget,
    )
except ImportError:
    try:
        from qt_compat import (
            QT_VERSION,
            QApplication,
            QCheckBox,
            QFrame,
            QHBoxLayout,
            QLabel,
            QLineEdit,
            QMainWindow,
            QPushButton,
            QScrollArea,
            QSplitter,
            QTabWidget,
            QTextEdit,
            QTimer,
            QUrl,
            QVBoxLayout,
            QWebEnginePage,
            QWebEngineProfile,
            QWebEngineUrlRequestInterceptor,
            QWebEngineView,
            QWidget,
        )
    except ImportError as exc:
        raise SystemExit(
            "Missing dependency: PyQt6 or PyQt5 with QtWebEngine.\n"
            "Install with: pip install PyQt6 PyQt6-WebEngine"
        ) from exc


# ---------------------------------------------------------------------------
# Diagnostic logging system — captures JS console, network, SSL, render issues
# ---------------------------------------------------------------------------

DIAG_LOG_FILE = "browser_diagnostics.log"
INSTANCE_ID = uuid.uuid4().hex[:12]

_diag_logger = None


def get_diag_logger() -> logging.Logger:
    global _diag_logger
    if _diag_logger is None:
        _diag_logger = logging.getLogger("browser.diagnostics")
        _diag_logger.setLevel(logging.DEBUG)
        handler = logging.FileHandler(DIAG_LOG_FILE, mode="a", encoding="utf-8")
        handler.setFormatter(logging.Formatter(
            "%(asctime)s [%(levelname)s] [instance:%(instance_id)s] [%(category)s] %(message)s"
        ))
        _diag_logger.addHandler(handler)
        _diag_logger.propagate = False
    return _diag_logger


def _dlog(level, category, msg, *args, **kwargs):
    logger = get_diag_logger()
    extra = {"instance_id": INSTANCE_ID, "category": category}
    logger.log(level, msg, *args, extra=extra, **kwargs)




RESOURCE_TYPE_NAMES = {
    0: "MainFrame", 1: "SubFrame", 2: "Stylesheet", 3: "Script",
    4: "Image", 5: "FontResource", 6: "SubResource", 7: "Object",
    8: "Media", 9: "Worker", 10: "SharedWorker", 11: "Prefetch",
    12: "Favicon", 13: "Xhr", 14: "Ping", 15: "ServiceWorker",
    16: "CspReport", 17: "PluginResource", 255: "Unknown",
}

NAV_TYPE_NAMES = {
    0: "Link", 1: "Typed", 2: "FormSubmitted", 3: "BackForward",
    4: "Reload", 5: "Redirect", 6: "Other",
}


class NetworkInterceptor(QWebEngineUrlRequestInterceptor):
    """Logs all network requests for diagnostics."""

    def interceptRequest(self, info):
        url = info.requestUrl().toString()
        res_type = RESOURCE_TYPE_NAMES.get(info.resourceType(), "Unknown")
        nav_type = NAV_TYPE_NAMES.get(info.navigationType(), "Other")
        method = bytes(info.requestMethod()).decode("utf-8", errors="replace")

        _dlog(logging.DEBUG, "NETWORK",
              "%s %s [type=%s nav=%s] initiator=%s",
              method, url, res_type, nav_type,
              info.initiator().toString() if info.initiator().isValid() else "-")


class DiagnosticWebPage(QWebEnginePage):
    """QWebEnginePage with full diagnostic logging and SSL acceptance."""

    JS_LEVEL_MAP = {0: "INFO", 1: "WARN", 2: "ERROR"}

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self._js_errors = []

    def certificateError(self, error):
        url = error.url().toString()
        desc = error.errorDescription()
        overridable = error.isOverridable()
        _dlog(logging.WARNING, "SSL",
              "Certificate error: %s | url=%s | overridable=%s",
              desc, url, overridable)
        if overridable:
            if QT_VERSION >= 6:
                error.acceptCertificate()
            else:
                error.ignoreCertificateError()
            _dlog(logging.INFO, "SSL", "Accepted certificate for %s", url)
            return True
        _dlog(logging.ERROR, "SSL", "Rejected non-overridable cert error for %s", url)
        return False

    def javaScriptConsoleMessage(self, level, message, line_number, source_id):
        level_name = self.JS_LEVEL_MAP.get(level, "DEBUG")
        log_level = {0: logging.INFO, 1: logging.WARNING, 2: logging.ERROR}.get(level, logging.DEBUG)
        _dlog(log_level, "JS_CONSOLE",
              "[%s] %s (source=%s:%d)",
              level_name, message, source_id or "inline", line_number)
        if level == 2:
            self._js_errors.append(message)

    def javaScriptAlert(self, security_origin, msg):
        _dlog(logging.INFO, "JS_ALERT", "Alert: %s (origin=%s)", msg, security_origin.toString())
        super().javaScriptAlert(security_origin, msg)

    def javaScriptConfirm(self, security_origin, msg):
        _dlog(logging.INFO, "JS_CONFIRM", "Confirm: %s (origin=%s)", msg, security_origin.toString())
        return super().javaScriptConfirm(security_origin, msg)

    def has_critical_js_errors(self) -> bool:
        return any("SyntaxError" in e for e in self._js_errors)

    def clear_js_errors(self):
        self._js_errors.clear()


def _connect_page_diagnostics(page: DiagnosticWebPage, tab_index: int):
    """Connect additional diagnostic signals to a page instance."""

    def on_render_terminated(status, exit_code):
        status_names = {0: "Normal", 1: "Abnormal", 2: "Crashed", 3: "Killed"}
        name = status_names.get(status, "Unknown")
        _dlog(logging.CRITICAL, "RENDER",
              "Render process terminated: status=%s exit_code=%d [tab=%d]",
              name, exit_code, tab_index)

    def on_load_started():
        _dlog(logging.DEBUG, "PAGE", "Load started [tab=%d] url=%s",
              tab_index, page.url().toString())

    def on_load_progress(progress):
        if progress in (25, 50, 75, 100):
            _dlog(logging.DEBUG, "PAGE", "Load progress: %d%% [tab=%d] url=%s",
                  progress, tab_index, page.url().toString())

    def on_url_changed(qurl):
        _dlog(logging.INFO, "NAVIGATION", "URL changed [tab=%d] => %s",
              tab_index, qurl.toString())

    page.renderProcessTerminated.connect(on_render_terminated)
    page.loadStarted.connect(on_load_started)
    page.loadProgress.connect(on_load_progress)
    page.urlChanged.connect(on_url_changed)


LOG_FILE = "simple_browser.log"

TEST_10_FORMS_BASE_URL = "http://127.0.0.1:8010/test_10_forms.html"
TEST_10_FORM_IDS = [
    "ecommerceForm",
    "registrationForm",
    "jobApplicationForm",
    "medicalForm",
    "travelForm",
    "surveyForm",
    "supportForm",
    "subscriptionForm",
    "eventForm",
    "loanForm",
]

NEW_TAB_HTML = """
<!doctype html>
<html lang="en">
<head>
    <meta charset="utf-8">
    <meta name="viewport" content="width=device-width, initial-scale=1">
    <title>Intelligent Search</title>
    <style>
        :root {
            --bg1: #eef6ff;
            --bg2: #dcecff;
            --card: #ffffff;
            --text: #10243f;
            --muted: #5b7290;
            --accent: #0f67c6;
            --accent2: #0b4f97;
            --border: #c8daf2;
            --suggestion-bg: #f4f8ff;
            --suggestion-hover: #e2edff;
            --tag-bg: #e8f0fe;
            --tag-text: #1a56a8;
        }
        * { box-sizing: border-box; margin: 0; padding: 0; }
        body {
            min-height: 100vh;
            display: flex;
            flex-direction: column;
            align-items: center;
            justify-content: center;
            font-family: "Segoe UI", Tahoma, sans-serif;
            color: var(--text);
            background: radial-gradient(circle at 15% 0%, var(--bg1), var(--bg2));
            padding: 24px;
        }
        .card {
            width: min(100%, 780px);
            background: var(--card);
            border: 1px solid var(--border);
            border-radius: 18px;
            padding: 36px 32px 28px;
            box-shadow: 0 18px 40px rgba(11, 43, 84, 0.12);
        }
        h1 { font-size: 2rem; margin-bottom: 4px; }
        .subtitle { color: var(--muted); margin-bottom: 22px; line-height: 1.5; }
        .search-box {
            position: relative;
            display: flex;
            gap: 10px;
            margin-bottom: 8px;
        }
        .search-box input {
            flex: 1;
            padding: 14px 44px 14px 16px;
            border: 2px solid var(--border);
            border-radius: 14px;
            font-size: 1rem;
            outline: none;
            transition: border-color 0.2s, box-shadow 0.2s;
        }
        .search-box input:focus {
            border-color: var(--accent);
            box-shadow: 0 0 0 3px rgba(15, 103, 198, 0.14);
        }
        .search-box .clear-btn {
            position: absolute;
            right: 180px;
            top: 50%;
            transform: translateY(-50%);
            background: none;
            border: none;
            font-size: 1.2rem;
            color: var(--muted);
            cursor: pointer;
            display: none;
            padding: 4px 8px;
            min-width: auto;
        }
        .search-box .clear-btn:hover { color: var(--text); }
        .search-box button.go {
            border: 0;
            border-radius: 14px;
            padding: 0 22px;
            min-width: 160px;
            font-size: 0.98rem;
            font-weight: 700;
            background: var(--accent);
            color: #fff;
            cursor: pointer;
            transition: background 0.15s;
        }
        .search-box button.go:hover { background: var(--accent2); }

        .suggestions {
            max-height: 0;
            overflow: hidden;
            border: 1px solid transparent;
            border-radius: 12px;
            margin-bottom: 12px;
            transition: max-height 0.25s ease, border-color 0.2s;
        }
        .suggestions.open {
            max-height: 260px;
            overflow-y: auto;
            border-color: var(--border);
        }
        .suggestions .item {
            padding: 10px 16px;
            cursor: pointer;
            font-size: 0.95rem;
            display: flex;
            align-items: center;
            gap: 10px;
            border-bottom: 1px solid var(--border);
        }
        .suggestions .item:last-child { border-bottom: none; }
        .suggestions .item:hover, .suggestions .item.active {
            background: var(--suggestion-hover);
        }
        .suggestions .item .icon { color: var(--muted); font-size: 0.85rem; min-width: 20px; text-align: center; }
        .suggestions .item .label { flex: 1; }
        .suggestions .item .type-tag {
            font-size: 0.75rem;
            background: var(--tag-bg);
            color: var(--tag-text);
            padding: 2px 8px;
            border-radius: 8px;
        }

        .engine-row {
            display: flex;
            gap: 8px;
            flex-wrap: wrap;
            margin-bottom: 20px;
        }
        .engine-row label {
            display: flex;
            align-items: center;
            gap: 4px;
            font-size: 0.88rem;
            color: var(--muted);
            cursor: pointer;
            padding: 4px 10px;
            border-radius: 8px;
            border: 1px solid var(--border);
            transition: background 0.15s, border-color 0.15s;
        }
        .engine-row label:hover { background: var(--suggestion-bg); }
        .engine-row input[type="radio"] { accent-color: var(--accent); }
        .engine-row input[type="radio"]:checked + span { color: var(--accent); font-weight: 600; }

        .quick-links {
            display: grid;
            grid-template-columns: repeat(auto-fill, minmax(160px, 1fr));
            gap: 10px;
            margin-top: 18px;
        }
        .quick-links a {
            display: flex;
            align-items: center;
            gap: 8px;
            padding: 12px 14px;
            background: var(--suggestion-bg);
            border: 1px solid var(--border);
            border-radius: 12px;
            text-decoration: none;
            color: var(--text);
            font-size: 0.92rem;
            transition: background 0.15s, box-shadow 0.15s;
        }
        .quick-links a:hover {
            background: var(--suggestion-hover);
            box-shadow: 0 2px 8px rgba(11, 43, 84, 0.08);
        }
        .quick-links .link-icon {
            width: 28px;
            height: 28px;
            display: flex;
            align-items: center;
            justify-content: center;
            border-radius: 8px;
            background: var(--accent);
            color: #fff;
            font-size: 0.8rem;
            font-weight: 700;
            flex-shrink: 0;
        }
        .section-label {
            font-size: 0.85rem;
            font-weight: 600;
            color: var(--muted);
            text-transform: uppercase;
            letter-spacing: 0.04em;
            margin-top: 22px;
            margin-bottom: 8px;
        }
        .tips {
            display: grid;
            gap: 6px;
            margin-top: 20px;
            color: var(--muted);
            font-size: 0.88rem;
            border-top: 1px solid var(--border);
            padding-top: 16px;
        }
        .tips div { display: flex; align-items: baseline; gap: 6px; }
        .tips div::before { content: "\\2022"; color: var(--accent); }
        @media (max-width: 700px) {
            .search-box { flex-direction: column; }
            .search-box button.go { min-height: 46px; min-width: 100%; }
            .search-box .clear-btn { right: 12px; }
        }
    </style>
</head>
<body>
    <main class="card">
        <h1>Intelligent Search</h1>
        <p class="subtitle">Search the web, open a URL, or pick a quick link to get started.</p>

        <div class="search-box">
            <input id="q" type="text" placeholder="Search or enter a URL..." autofocus autocomplete="off">
            <button class="clear-btn" id="clearBtn">&times;</button>
            <button class="go" id="goBtn">Search</button>
        </div>

        <div class="suggestions" id="suggestions"></div>

        <div class="engine-row" id="engines">
            <label><input type="radio" name="engine" value="google" checked><span>Google</span></label>
            <label><input type="radio" name="engine" value="bing"><span>Bing</span></label>
            <label><input type="radio" name="engine" value="duckduckgo"><span>DuckDuckGo</span></label>
            <label><input type="radio" name="engine" value="stackoverflow"><span>StackOverflow</span></label>
            <label><input type="radio" name="engine" value="github"><span>GitHub</span></label>
            <label><input type="radio" name="engine" value="mdn"><span>MDN Docs</span></label>
        </div>

        <div class="section-label">Quick Links</div>
        <div class="quick-links">
            <a href="http://127.0.0.1:8010/test_10_forms.html"><div class="link-icon">T</div>Test Forms</a>
            <a href="https://github.com"><div class="link-icon">G</div>GitHub</a>
            <a href="https://stackoverflow.com"><div class="link-icon">S</div>StackOverflow</a>
            <a href="https://developer.mozilla.org"><div class="link-icon">M</div>MDN Web Docs</a>
            <a href="https://docs.python.org/3/"><div class="link-icon">P</div>Python Docs</a>
            <a href="https://news.ycombinator.com"><div class="link-icon">H</div>Hacker News</a>
        </div>

        <div class="tips">
            <div>Type a full URL like <strong>http://localhost:8010</strong> to navigate directly.</div>
            <div>Type keywords to search with the selected engine.</div>
            <div>Use <strong>Tab</strong> / <strong>Shift+Tab</strong> to cycle through suggestions, <strong>Enter</strong> to go.</div>
        </div>
    </main>

    <script>
    (function () {
        var input = document.getElementById('q');
        var goBtn = document.getElementById('goBtn');
        var clearBtn = document.getElementById('clearBtn');
        var sugBox = document.getElementById('suggestions');
        var activeIdx = -1;

        var ENGINES = {
            google:        'https://www.google.com/search?q=',
            bing:          'https://www.bing.com/search?q=',
            duckduckgo:    'https://duckduckgo.com/?q=',
            stackoverflow: 'https://stackoverflow.com/search?q=',
            github:        'https://github.com/search?q=',
            mdn:           'https://developer.mozilla.org/en-US/search?q='
        };

        var HISTORY_KEY = '__smart_search_history__';

        function getHistory() {
            try { return JSON.parse(localStorage.getItem(HISTORY_KEY) || '[]'); }
            catch (e) { return []; }
        }
        function saveToHistory(query, type) {
            var hist = getHistory();
            hist = hist.filter(function (h) { return h.q !== query; });
            hist.unshift({ q: query, type: type, ts: Date.now() });
            if (hist.length > 50) hist = hist.slice(0, 50);
            try { localStorage.setItem(HISTORY_KEY, JSON.stringify(hist)); } catch (e) {}
        }

        function getEngine() {
            var checked = document.querySelector('input[name="engine"]:checked');
            return checked ? checked.value : 'google';
        }

        function classify(raw) {
            if (/^[a-zA-Z][a-zA-Z0-9+.-]*:\\/\\//.test(raw)) return 'url';
            if (/^(localhost|127\\.0\\.0\\.1)(:\\d+)?(\\/.*)?$/.test(raw)) return 'localhost';
            if (/^[^\\s\\/]+\\.[a-z]{2,}(\\/.*)?$/i.test(raw) && raw.indexOf(' ') === -1) return 'domain';
            return 'search';
        }

        function navigate(raw) {
            if (!raw) { input.focus(); return; }
            var kind = classify(raw);
            if (kind === 'url') {
                saveToHistory(raw, 'url');
                window.location.href = raw;
            } else if (kind === 'localhost') {
                saveToHistory(raw, 'url');
                window.location.href = 'http://' + raw;
            } else if (kind === 'domain') {
                saveToHistory(raw, 'url');
                window.location.href = 'https://' + raw;
            } else {
                var engine = getEngine();
                saveToHistory(raw, engine);
                window.location.href = ENGINES[engine] + encodeURIComponent(raw);
            }
        }

        function buildSuggestions(query) {
            var items = [];
            var q = query.toLowerCase();
            var kind = classify(query);

            if (kind === 'url' || kind === 'localhost' || kind === 'domain') {
                var display = query;
                if (kind === 'localhost') display = 'http://' + query;
                else if (kind === 'domain') display = 'https://' + query;
                items.push({ label: display, type: 'Open URL', icon: '\\u2192', action: function () { navigate(query); } });
            }

            if (kind === 'search' && query.length > 0) {
                var engine = getEngine();
                var engineName = engine.charAt(0).toUpperCase() + engine.slice(1);
                items.push({ label: query, type: 'Search ' + engineName, icon: '\\uD83D\\uDD0D', action: function () { navigate(query); } });
            }

            var hist = getHistory();
            hist.forEach(function (h) {
                if (h.q.toLowerCase().indexOf(q) > -1 && items.length < 8) {
                    var already = items.some(function (it) { return it.label === h.q; });
                    if (!already) {
                        items.push({ label: h.q, type: h.type === 'url' ? 'History' : h.type, icon: '\\u23F3',
                            action: function () { input.value = h.q; navigate(h.q); } });
                    }
                }
            });

            return items;
        }

        function renderSuggestions(items) {
            sugBox.innerHTML = '';
            activeIdx = -1;
            if (items.length === 0) {
                sugBox.classList.remove('open');
                return;
            }
            items.forEach(function (item, i) {
                var div = document.createElement('div');
                div.className = 'item';
                div.innerHTML = '<span class="icon">' + item.icon + '</span>'
                    + '<span class="label">' + item.label.replace(/</g, '&lt;') + '</span>'
                    + '<span class="type-tag">' + item.type + '</span>';
                div.addEventListener('mousedown', function (e) { e.preventDefault(); item.action(); });
                sugBox.appendChild(div);
            });
            sugBox.classList.add('open');
        }

        function setActive(idx) {
            var items = sugBox.querySelectorAll('.item');
            items.forEach(function (el) { el.classList.remove('active'); });
            if (idx >= 0 && idx < items.length) {
                items[idx].classList.add('active');
                activeIdx = idx;
            } else {
                activeIdx = -1;
            }
        }

        input.addEventListener('input', function () {
            var val = input.value.trim();
            clearBtn.style.display = val ? 'block' : 'none';
            renderSuggestions(buildSuggestions(val));
        });

        input.addEventListener('focus', function () {
            var val = input.value.trim();
            if (val || getHistory().length > 0) renderSuggestions(buildSuggestions(val));
        });

        input.addEventListener('blur', function () {
            setTimeout(function () { sugBox.classList.remove('open'); }, 150);
        });

        input.addEventListener('keydown', function (e) {
            var items = sugBox.querySelectorAll('.item');
            if (e.key === 'ArrowDown' || (e.key === 'Tab' && !e.shiftKey)) {
                if (items.length > 0) { e.preventDefault(); setActive((activeIdx + 1) % items.length); }
            } else if (e.key === 'ArrowUp' || (e.key === 'Tab' && e.shiftKey)) {
                if (items.length > 0) { e.preventDefault(); setActive(activeIdx <= 0 ? items.length - 1 : activeIdx - 1); }
            } else if (e.key === 'Enter') {
                e.preventDefault();
                if (activeIdx >= 0 && activeIdx < items.length) {
                    items[activeIdx].dispatchEvent(new MouseEvent('mousedown'));
                } else {
                    navigate(input.value.trim());
                }
            } else if (e.key === 'Escape') {
                sugBox.classList.remove('open');
                activeIdx = -1;
            }
        });

        clearBtn.addEventListener('click', function () {
            input.value = '';
            clearBtn.style.display = 'none';
            input.focus();
            sugBox.classList.remove('open');
        });

        goBtn.addEventListener('click', function () {
            navigate(input.value.trim());
        });

        if (getHistory().length > 0) {
            renderSuggestions(buildSuggestions(''));
        }
    })();
    </script>
</body>
</html>
"""

FRONTEND_TEST_SCRIPT = """
(function () {
    var out = { url: window.location.href, title: document.title || "", categories: [] };

    function addCat(name, tests) {
        out.categories.push({ name: name, tests: tests });
    }

    var st = [];
    st.push({
        name: "Page title is set",
        pass: !!(document.title && document.title.trim()),
        detail: document.title ? '"' + document.title.trim().substring(0, 40) + '"' : "empty",
    });
    st.push({
        name: "Meta viewport exists (mobile-ready)",
        pass: !!document.querySelector('meta[name="viewport"]'),
        detail: document.querySelector('meta[name="viewport"]') ? "found" : "missing",
    });
    st.push({
        name: "Meta charset is declared",
        pass: !!document.querySelector('meta[charset]'),
        detail: document.querySelector('meta[charset]')
            ? document.querySelector('meta[charset]').getAttribute('charset')
            : "missing",
    });
    st.push({
        name: "Page has at least one heading",
        pass: document.querySelectorAll('h1,h2,h3').length > 0,
        detail: "headings: " + document.querySelectorAll('h1,h2,h3').length,
    });
    st.push({
        name: "Exactly one <h1> exists",
        pass: document.querySelectorAll('h1').length === 1,
        detail: "h1 count: " + document.querySelectorAll('h1').length,
    });
    addCat("Page Structure", st);

    var forms = document.querySelectorAll("form");
    var ft = [];
    ft.push({ name: "At least one form exists", pass: forms.length > 0, detail: "forms: " + forms.length });
    forms.forEach(function (form, fi) {
        var fid = form.id ? "#" + form.id : "form[" + fi + "]";
        var inputs = form.querySelectorAll("input:not([type=hidden]), textarea, select");
        var reqFields = form.querySelectorAll("[required]");
        var submitBtns = form.querySelectorAll("button[type=submit], button:not([type]), input[type=submit]");
        ft.push({ name: fid + ": has a submit button", pass: submitBtns.length > 0, detail: "submit buttons: " + submitBtns.length });
        ft.push({ name: fid + ": has required fields", pass: reqFields.length > 0, detail: "required: " + reqFields.length });

        var labelled = 0;
        inputs.forEach(function (inp) {
            var hasLabel = !!(
                (inp.id && document.querySelector('label[for="' + inp.id + '"]')) ||
                inp.getAttribute('aria-label') ||
                inp.closest('label')
            );
            if (hasLabel) {
                labelled += 1;
            }
        });
        ft.push({ name: fid + ": every field has a label", pass: inputs.length > 0 && labelled === inputs.length, detail: labelled + "/" + inputs.length + " labelled" });
    });
    addCat("Forms & Fields", ft);

    var vt = [];
    forms.forEach(function (form, fi) {
        var fid = form.id ? "#" + form.id : "form[" + fi + "]";

        form.querySelectorAll("input[required], textarea[required], select[required]").forEach(function (field) {
            var fname = field.name || field.id || field.type;
            var orig = field.value;
            field.value = "";
            vt.push({ name: fid + ' → "' + fname + '": empty value fails validation', pass: !field.validity.valid, detail: field.validity.valid ? "no validation triggered" : "correctly invalid" });
            field.value = orig;
        });

        form.querySelectorAll("input[type=email]").forEach(function (field) {
            var fname = field.name || field.id || "email";
            var orig = field.value;
            field.value = "notanemail";
            vt.push({ name: fid + ' → "' + fname + '": bad email is rejected', pass: !field.validity.valid, detail: field.validity.valid ? "no validation" : "correctly invalid" });
            field.value = "user@example.com";
            vt.push({ name: fid + ' → "' + fname + '": valid email is accepted', pass: field.validity.valid, detail: field.validity.valid ? "ok" : "valid email rejected" });
            field.value = orig;
        });
    });
    if (vt.length === 0) {
        vt.push({ name: "No validatable fields found", pass: false, detail: "add required/typed fields to enable this suite" });
    }
    addCat("Input Validation Simulation", vt);

    return out;
})();
"""

COMPREHENSIVE_PAGE_ANALYZER = """
(function() {
    var report = {
        url: window.location.href,
        title: document.title || "",
        pageStructure: {
            headings: [],
            forms: [],
            inputs: [],
            buttons: [],
            links: [],
            textContent: [],
            interactiveElements: [],
        },
        tree: null,
    };

    function isVisible(el) {
        var style = window.getComputedStyle(el);
        return style.display !== 'none' && style.visibility !== 'hidden' && el.offsetParent !== null;
    }

    function getElementInfo(el) {
        var info = {
            tag: el.tagName.toLowerCase(),
            id: el.id || '',
            class: el.className || '',
            name: el.name || '',
            type: el.type || '',
            value: el.value || '',
            textContent: (el.textContent || '').substring(0, 50).trim(),
            placeholder: el.placeholder || '',
            title: el.title || '',
            ariaLabel: el.getAttribute('aria-label') || '',
            visible: isVisible(el),
            children: [],
        };
        return info;
    }

    function buildTree(el, depth) {
        if (depth > 8) return null;
        if (!isVisible(el)) return null;

        var info = getElementInfo(el);
        var interactiveElements = ['FORM', 'INPUT', 'BUTTON', 'SELECT', 'TEXTAREA', 'A', 'LABEL'];
        
        if (interactiveElements.indexOf(el.tagName) > -1) {
            report.pageStructure.interactiveElements.push(info);
        }

        for (var i = 0; i < el.children.length; i++) {
            var child = el.children[i];
            var childTree = buildTree(child, depth + 1);
            if (childTree) {
                info.children.push(childTree);
            }
        }

        return info;
    }

    var headings = document.querySelectorAll('h1, h2, h3, h4, h5, h6');
    headings.forEach(function(h) { 
        if (isVisible(h)) {
            report.pageStructure.headings.push({tag: h.tagName, text: h.textContent.substring(0, 60)});
        }
    });

    var forms = document.querySelectorAll('form');
    forms.forEach(function(f) {
        if (isVisible(f)) {
            var formInfo = getElementInfo(f);
            report.pageStructure.forms.push(formInfo);
        }
    });

    var inputs = document.querySelectorAll('input:not([type=hidden]), textarea, select');
    inputs.forEach(function(inp) {
        if (isVisible(inp)) {
            report.pageStructure.inputs.push(getElementInfo(inp));
        }
    });

    var buttons = document.querySelectorAll('button, input[type=button], input[type=submit]');
    buttons.forEach(function(btn) {
        if (isVisible(btn)) {
            report.pageStructure.buttons.push(getElementInfo(btn));
        }
    });

    var links = document.querySelectorAll('a');
    links.forEach(function(a) {
        if (isVisible(a)) {
            report.pageStructure.links.push(getElementInfo(a));
        }
    });

    report.tree = buildTree(document.body, 0);
    return report;
})();
"""

E2E_TREE_BUILDER = """
(function() {
    try {
    var tree = { id: "root", label: document.title || window.location.href, type: "group", children: [] };

    function isVisible(el) {
        if (!el) return false;
        try {
            var style = window.getComputedStyle(el);
            if (style.display === "none" || style.visibility === "hidden") return false;
            if (el.offsetWidth === 0 && el.offsetHeight === 0) return false;
            return true;
        } catch(e) { return false; }
    }

    function uniqueSelector(el) {
        if (!el || !el.tagName) return "body";
        try {
            if (el.id) return "#" + CSS.escape(el.id);
            if (el.name) return el.tagName.toLowerCase() + "[name='" + el.name.replace(/'/g, "\\\\'") + "']";
            var tag = el.tagName.toLowerCase();
            var cls = (typeof el.className === "string" ? el.className : "").trim().split(/\\s+/)[0];
            if (cls) {
                try { return tag + "." + CSS.escape(cls); } catch(e) { return tag; }
            }
            return tag;
        } catch(e) { return "body"; }
    }

    // --- Structure ---
    var structure = { id: "structure", label: "Page Structure", type: "group", children: [] };
    structure.children.push({ id: "structure.title", label: "Page has a title", type: "assertion", check: "title-exists" });
    structure.children.push({ id: "structure.h1", label: "Has heading (h1)", type: "assertion", check: "count", selector: "h1", expected: 1 });
    structure.children.push({ id: "structure.viewport", label: "Viewport meta exists", type: "assertion", check: "exists", selector: "meta[name=viewport]" });
    structure.children.push({ id: "structure.charset", label: "Charset declared", type: "assertion", check: "exists", selector: "meta[charset]" });
    tree.children.push(structure);

    // --- Navigation ---
    var nav = { id: "nav", label: "Navigation", type: "group", children: [] };
    var navEl = document.querySelector("nav, [role=navigation]");
    if (!navEl) {
        var headerLinks = document.querySelectorAll("header a[href]");
        if (headerLinks.length > 0) navEl = headerLinks[0].parentElement;
    }
    if (navEl) {
        var navContainer = navEl.tagName === "NAV" ? navEl : (navEl.closest ? navEl.closest("nav,[role=navigation]") : null) || navEl;
        var links = navContainer.querySelectorAll("a[href]");
        nav.children.push({ id: "nav.exists", label: "Navigation present", type: "assertion", check: "exists", selector: "nav,[role=navigation],header a" });
        if (links.length > 0) {
            var linksGroup = { id: "nav.links", label: "Nav links (" + links.length + ")", type: "group", children: [] };
            for (var li = 0; li < Math.min(links.length, 10); li++) {
                var a = links[li];
                var linkLabel = (a.textContent || "").trim().substring(0, 30) || a.getAttribute("href");
                linksGroup.children.push({ id: "nav.links." + li, label: linkLabel, type: "assertion", check: "clickable", selector: uniqueSelector(a) });
            }
            nav.children.push(linksGroup);
        }
    } else {
        nav.children.push({ id: "nav.none", label: "No navigation found", type: "assertion", check: "skip" });
    }
    tree.children.push(nav);

    // --- Authentication ---
    var auth = { id: "auth", label: "Authentication", type: "group", children: [] };
    var loginForm = document.querySelector("form[action*=login], form[id*=login], form[class*=login], input[type=password]");
    var userIndicator = document.querySelector("[class*=user], [class*=avatar], [class*=account], [id*=user-menu]");
    var logoutBtn = document.querySelector("a[href*=logout], button[class*=logout], [id*=logout]");
    if (loginForm) {
        auth.children.push({ id: "auth.login", label: "Login form present", type: "assertion", check: "exists", selector: uniqueSelector(loginForm.closest("form") || loginForm) });
        var pwField = loginForm.closest ? loginForm.closest("form") : loginForm;
        if (pwField) {
            auth.children.push({ id: "auth.fill", label: "Fill credentials", type: "action", action: "fill-login", selector: uniqueSelector(pwField) });
            auth.children.push({ id: "auth.submit", label: "Submit login", type: "action", action: "submit-login", selector: uniqueSelector(pwField) });
        }
    } else if (userIndicator || logoutBtn) {
        auth.children.push({ id: "auth.logged-in", label: "User appears authenticated", type: "assertion", check: "exists", selector: uniqueSelector(userIndicator || logoutBtn) });
    } else {
        auth.children.push({ id: "auth.none", label: "No auth detected", type: "assertion", check: "skip" });
    }
    tree.children.push(auth);

    // --- Forms ---
    var formsGroup = { id: "forms", label: "Forms", type: "group", children: [] };
    var allForms = document.querySelectorAll("form");
    if (allForms.length === 0) {
        formsGroup.children.push({ id: "forms.none", label: "No forms found", type: "assertion", check: "skip" });
    } else {
        for (var fi = 0; fi < allForms.length; fi++) {
            var form = allForms[fi];
            if (!isVisible(form)) continue;
            var formId = form.id || ("form_" + fi);
            var formNode = { id: "forms." + formId, label: "Form #" + formId, type: "group", children: [] };

            var inputs = form.querySelectorAll("input:not([type=hidden]), textarea, select");
            var visibleInputs = [];
            for (var ii = 0; ii < inputs.length; ii++) { if (isVisible(inputs[ii])) visibleInputs.push(inputs[ii]); }

            formNode.children.push({ id: "forms." + formId + ".fields", label: "Has fields (" + visibleInputs.length + ")", type: "assertion", check: "count-gte", selector: uniqueSelector(form) + " input,textarea,select", expected: 1, actual: visibleInputs.length });

            var submitBtn = form.querySelector("button[type=submit], button:not([type]), input[type=submit]");
            formNode.children.push({ id: "forms." + formId + ".submit-btn", label: "Has submit button", type: "assertion", check: "exists", selector: submitBtn ? uniqueSelector(submitBtn) : null });

            // Add fill actions for each visible input
            for (var vi = 0; vi < visibleInputs.length; vi++) {
                var inp = visibleInputs[vi];
                var fieldName = inp.name || inp.id || inp.type || "field_" + vi;
                formNode.children.push({ id: "forms." + formId + ".fill." + vi, label: "Fill \"" + fieldName + "\"", type: "action", action: "fill", selector: uniqueSelector(inp), fieldType: (inp.type || inp.tagName).toLowerCase(), fieldName: fieldName });
            }

            formNode.children.push({ id: "forms." + formId + ".validate", label: "Form valid before submit", type: "assertion", check: "form-valid", selector: uniqueSelector(form) });

            if (submitBtn) {
                formNode.children.push({ id: "forms." + formId + ".submit", label: "Submit form", type: "action", action: "click", selector: uniqueSelector(submitBtn) });
            }

            formNode.children.push({ id: "forms." + formId + ".stable", label: "URL stable after submit", type: "assertion", check: "url-stable" });
            formNode.children.push({ id: "forms." + formId + ".feedback", label: "Feedback message appears", type: "assertion", check: "exists", selector: "[class*=success],[class*=error],[class*=message],[id*=status],[id*=message],[role=alert]" });

            formsGroup.children.push(formNode);
        }
    }
    tree.children.push(formsGroup);

    // --- Data Display ---
    var dataGroup = { id: "data", label: "Data Display", type: "group", children: [] };
    var tables = document.querySelectorAll("table");
    var lists = document.querySelectorAll("ul.list, ol.list, [class*=list-group], [role=list]");
    if (tables.length > 0) {
        for (var ti = 0; ti < tables.length; ti++) {
            if (!isVisible(tables[ti])) continue;
            var tbl = tables[ti];
            var rows = tbl.querySelectorAll("tbody tr, tr");
            dataGroup.children.push({ id: "data.table." + ti, label: "Table (" + rows.length + " rows)", type: "assertion", check: "count-gte", selector: uniqueSelector(tbl) + " tr", expected: 1, actual: rows.length });
            var sortHeaders = tbl.querySelectorAll("th[class*=sort], th button, th a");
            if (sortHeaders.length > 0) {
                dataGroup.children.push({ id: "data.table." + ti + ".sort", label: "Sortable headers (" + sortHeaders.length + ")", type: "assertion", check: "clickable", selector: uniqueSelector(sortHeaders[0]) });
            }
        }
    }
    if (lists.length > 0) {
        for (var lli = 0; lli < lists.length; lli++) {
            if (!isVisible(lists[lli])) continue;
            var items = lists[lli].querySelectorAll("li, [class*=list-item]");
            dataGroup.children.push({ id: "data.list." + lli, label: "List (" + items.length + " items)", type: "assertion", check: "count-gte", selector: uniqueSelector(lists[lli]) + " li", expected: 1, actual: items.length });
        }
    }
    var pagination = document.querySelector("[class*=pagination], [class*=pager], nav[aria-label*=page]");
    if (pagination && isVisible(pagination)) {
        dataGroup.children.push({ id: "data.pagination", label: "Pagination present", type: "assertion", check: "exists", selector: uniqueSelector(pagination) });
    }
    if (dataGroup.children.length === 0) {
        dataGroup.children.push({ id: "data.none", label: "No data tables/lists found", type: "assertion", check: "skip" });
    }
    tree.children.push(dataGroup);

    // --- Interactions ---
    var interactions = { id: "interactions", label: "Interactions", type: "group", children: [] };
    var buttons = document.querySelectorAll("button:not([type=submit]), [role=button], a.btn, a[class*=button]");
    var visibleBtns = [];
    for (var bi = 0; bi < buttons.length; bi++) { if (isVisible(buttons[bi])) visibleBtns.push(buttons[bi]); }
    if (visibleBtns.length > 0) {
        var btnsGroup = { id: "interactions.buttons", label: "Buttons (" + visibleBtns.length + ")", type: "group", children: [] };
        for (var bii = 0; bii < Math.min(visibleBtns.length, 8); bii++) {
            var btn = visibleBtns[bii];
            var btnLabel = (btn.textContent || "").trim().substring(0, 25) || btn.getAttribute("aria-label") || "Button";
            btnsGroup.children.push({ id: "interactions.buttons." + bii, label: btnLabel, type: "assertion", check: "clickable", selector: uniqueSelector(btn) });
        }
        interactions.children.push(btnsGroup);
    }
    var dropdowns = document.querySelectorAll("[class*=dropdown], [data-toggle=dropdown], details, select");
    var visibleDropdowns = [];
    for (var di = 0; di < dropdowns.length; di++) { if (isVisible(dropdowns[di])) visibleDropdowns.push(dropdowns[di]); }
    if (visibleDropdowns.length > 0) {
        interactions.children.push({ id: "interactions.dropdowns", label: "Dropdowns (" + visibleDropdowns.length + ")", type: "assertion", check: "count-gte", selector: "[class*=dropdown],details,select", expected: 1, actual: visibleDropdowns.length });
    }
    var modals = document.querySelectorAll("[class*=modal], [role=dialog], dialog");
    if (modals.length > 0) {
        interactions.children.push({ id: "interactions.modals", label: "Modals available (" + modals.length + ")", type: "assertion", check: "count-gte", selector: "[class*=modal],[role=dialog],dialog", expected: 1, actual: modals.length });
    }
    if (interactions.children.length === 0) {
        interactions.children.push({ id: "interactions.none", label: "No interactive elements", type: "assertion", check: "skip" });
    }
    tree.children.push(interactions);

    return tree;
    } catch(err) {
        return { id: "root", label: "ERROR: " + err.message, type: "group", children: [
            { id: "error", label: err.message, type: "assertion", check: "skip", detail: err.stack || "" }
        ]};
    }
})();
"""

E2E_TREE_EXECUTOR = """
(function(tree) {
    var urlBefore = window.location.href;

    function isVisible(el) {
        if (!el) return false;
        var style = window.getComputedStyle(el);
        return style.display !== "none" && style.visibility !== "hidden" && el.offsetParent !== null;
    }

    function triggerEvents(el) {
        el.dispatchEvent(new Event("input", { bubbles: true }));
        el.dispatchEvent(new Event("change", { bubbles: true }));
        el.dispatchEvent(new Event("blur", { bubbles: true }));
    }

    function fillField(el) {
        var type = (el.type || "").toLowerCase();
        var tag = el.tagName.toLowerCase();
        if (el.disabled || el.readOnly) return "skipped (disabled)";
        try {
            if (tag === "select") {
                for (var i = 1; i < el.options.length; i++) {
                    if (el.options[i].value) { el.value = el.options[i].value; break; }
                }
                triggerEvents(el); return "selected option";
            }
            if (tag === "textarea") { el.value = "E2E test input"; triggerEvents(el); return "filled textarea"; }
            if (type === "email") { el.value = "test@example.com"; triggerEvents(el); return "test@example.com"; }
            if (type === "password") { el.value = "TestPass123!"; triggerEvents(el); return "filled password"; }
            if (type === "number") { el.value = "42"; triggerEvents(el); return "42"; }
            if (type === "tel") { el.value = "5551234567"; triggerEvents(el); return "5551234567"; }
            if (type === "url") { el.value = "https://example.com"; triggerEvents(el); return "https://example.com"; }
            if (type === "date") { el.value = "2026-06-15"; triggerEvents(el); return "2026-06-15"; }
            if (type === "time") { el.value = "14:30"; triggerEvents(el); return "14:30"; }
            if (type === "color") { el.value = "#FF6B6B"; triggerEvents(el); return "#FF6B6B"; }
            if (type === "range") { el.value = el.max ? Math.floor(el.max / 2) : 50; triggerEvents(el); return String(el.value); }
            if (type === "checkbox" || type === "radio") { el.checked = true; triggerEvents(el); return "checked"; }
            if (type === "file") return "skipped (file)";
            el.value = "Test User"; triggerEvents(el); return "Test User";
        } catch (e) { return "error: " + e.message; }
    }

    function findEl(selector) {
        if (!selector) return null;
        try { return document.querySelector(selector); } catch(e) { return null; }
    }

    function execute(node) {
        var start = performance.now();

        if (node.type === "group") {
            if (!node.children) node.children = [];
            for (var i = 0; i < node.children.length; i++) { execute(node.children[i]); }
            var passed = 0, failed = 0, skipped = 0;
            for (var j = 0; j < node.children.length; j++) {
                var s = node.children[j].status;
                if (s === "pass") passed++;
                else if (s === "skip") skipped++;
                else failed++;
            }
            var total = passed + failed;
            node.status = (failed === 0 && total > 0) ? "pass" : (total === 0 ? "skip" : "fail");
            node.detail = passed + "/" + total + (skipped ? " (" + skipped + " skipped)" : "");
            node.duration = Math.round(performance.now() - start);
            return;
        }

        if (node.check === "skip") {
            node.status = "skip"; node.detail = node.detail || "not applicable";
            node.duration = 0; return;
        }

        if (node.type === "assertion") {
            switch (node.check) {
                case "title-exists":
                    var t = (document.title || "").trim();
                    node.status = t ? "pass" : "fail";
                    node.detail = t ? t.substring(0, 40) : "empty title";
                    break;
                case "exists":
                    var el = findEl(node.selector);
                    node.status = el ? "pass" : "fail";
                    node.detail = el ? "found" : "not found: " + node.selector;
                    break;
                case "count":
                    var els = node.selector ? document.querySelectorAll(node.selector) : [];
                    node.status = (els.length === node.expected) ? "pass" : "fail";
                    node.detail = "count: " + els.length + " (expected " + node.expected + ")";
                    break;
                case "count-gte":
                    var els2 = node.selector ? document.querySelectorAll(node.selector) : [];
                    var cnt = node.actual !== undefined ? node.actual : els2.length;
                    node.status = (cnt >= (node.expected || 1)) ? "pass" : "fail";
                    node.detail = "count: " + cnt;
                    break;
                case "clickable":
                    var clickEl = findEl(node.selector);
                    node.status = (clickEl && !clickEl.disabled && isVisible(clickEl)) ? "pass" : "fail";
                    node.detail = node.status === "pass" ? "clickable" : "not clickable";
                    break;
                case "form-valid":
                    var formEl = findEl(node.selector);
                    if (formEl) {
                        var invalids = formEl.querySelectorAll(":invalid");
                        node.status = (invalids.length === 0) ? "pass" : "fail";
                        node.detail = invalids.length === 0 ? "valid" : invalids.length + " invalid field(s)";
                    } else { node.status = "fail"; node.detail = "form not found"; }
                    break;
                case "url-stable":
                    node.status = (window.location.href === urlBefore) ? "pass" : "fail";
                    node.detail = node.status === "pass" ? "URL unchanged" : "URL changed to " + window.location.href;
                    break;
                default:
                    node.status = "skip"; node.detail = "unknown check: " + node.check;
            }
        }

        if (node.type === "action") {
            switch (node.action) {
                case "fill":
                    var fEl = findEl(node.selector);
                    if (fEl) {
                        var result = fillField(fEl);
                        node.status = (result && !result.startsWith("error")) ? "pass" : "fail";
                        node.detail = result;
                    } else { node.status = "fail"; node.detail = "element not found"; }
                    break;
                case "click":
                    var cEl = findEl(node.selector);
                    if (cEl) {
                        try { cEl.click(); node.status = "pass"; node.detail = "clicked"; }
                        catch(e) { node.status = "fail"; node.detail = e.message; }
                    } else { node.status = "fail"; node.detail = "element not found"; }
                    break;
                case "fill-login":
                    var loginForm = findEl(node.selector);
                    if (loginForm) {
                        var userField = loginForm.querySelector("input[type=text], input[type=email], input[name*=user], input[name*=email], input:not([type=password]):not([type=hidden])");
                        var passField = loginForm.querySelector("input[type=password]");
                        if (userField) { userField.value = "testuser"; triggerEvents(userField); }
                        if (passField) { passField.value = "testpass"; triggerEvents(passField); }
                        node.status = (userField || passField) ? "pass" : "fail";
                        node.detail = (userField ? "user filled" : "") + (passField ? " pass filled" : "");
                    } else { node.status = "fail"; node.detail = "login form not found"; }
                    break;
                case "submit-login":
                    var sForm = findEl(node.selector);
                    if (sForm) {
                        var sBtn = sForm.querySelector("button[type=submit], button:not([type]), input[type=submit]");
                        if (sBtn) { try { sBtn.click(); node.status = "pass"; node.detail = "login submitted"; } catch(e) { node.status = "fail"; node.detail = e.message; } }
                        else { node.status = "fail"; node.detail = "no submit button"; }
                    } else { node.status = "fail"; node.detail = "form not found"; }
                    break;
                default:
                    node.status = "skip"; node.detail = "unknown action: " + node.action;
            }
        }

        node.duration = Math.round(performance.now() - start);
    }

    execute(tree);
    return tree;
})(__TREE_JSON__);
"""

SOURCE_INSIGHTS_SCRIPT = """
(function() {
    function safeText(v) {
        return (v || '').toString().trim();
    }

    var forms = [];
    var formEls = document.querySelectorAll('form');
    for (var i = 0; i < formEls.length; i++) {
        var f = formEls[i];
        forms.push({
            id: safeText(f.id),
            name: safeText(f.name),
            method: safeText(f.method || 'GET').toUpperCase(),
            action: safeText(f.getAttribute('action') || ''),
            requiredCount: f.querySelectorAll('[required]').length,
            fieldCount: f.querySelectorAll('input:not([type=hidden]), textarea, select').length,
            submitCount: f.querySelectorAll('button[type=submit], button:not([type]), input[type=submit]').length
        });
    }

    function collectUnique(selector, extractor, limit) {
        var map = {};
        var out = [];
        var els = document.querySelectorAll(selector);
        for (var i = 0; i < els.length; i++) {
            var val = safeText(extractor(els[i]));
            if (!val || map[val]) continue;
            map[val] = true;
            out.push(val);
            if (out.length >= limit) break;
        }
        return out;
    }

    var scripts = collectUnique('script[src]', function(el) { return el.getAttribute('src'); }, 40);
    var stylesheets = collectUnique('link[rel=stylesheet]', function(el) { return el.getAttribute('href'); }, 40);
    var dataTestIds = collectUnique('[data-testid], [data-test], [data-cy]', function(el) {
        return el.getAttribute('data-testid') || el.getAttribute('data-test') || el.getAttribute('data-cy');
    }, 60);
    var ids = collectUnique('[id]', function(el) { return el.id; }, 80);
    var ariaLabels = collectUnique('[aria-label]', function(el) { return el.getAttribute('aria-label'); }, 60);
    var headings = collectUnique('h1, h2, h3, h4, h5, h6', function(el) { return el.tagName + ': ' + safeText(el.textContent); }, 30);

    var interactive = [];
    var interEls = document.querySelectorAll('button, a[href], input:not([type=hidden]), select, textarea');
    for (var j = 0; j < interEls.length && interactive.length < 80; j++) {
        var e = interEls[j];
        interactive.push({
            tag: e.tagName.toLowerCase(),
            id: safeText(e.id),
            name: safeText(e.name),
            type: safeText(e.type),
            testid: safeText(e.getAttribute('data-testid') || e.getAttribute('data-test') || e.getAttribute('data-cy')),
            ariaLabel: safeText(e.getAttribute('aria-label')),
            text: safeText((e.textContent || '').substring(0, 80))
        });
    }

    return {
        url: window.location.href,
        title: document.title || '',
        forms: forms,
        scripts: scripts,
        stylesheets: stylesheets,
        dataTestIds: dataTestIds,
        ids: ids,
        ariaLabels: ariaLabels,
        headings: headings,
        interactive: interactive,
        counts: {
            links: document.querySelectorAll('a[href]').length,
            buttons: document.querySelectorAll('button, input[type=button], input[type=submit]').length,
            inputs: document.querySelectorAll('input:not([type=hidden]), textarea, select').length,
            forms: forms.length,
            scripts: document.querySelectorAll('script').length,
            iframes: document.querySelectorAll('iframe').length
        }
    };
})();
"""

DFS_AUTO_EXPLORE_SCRIPT = """
(function() {
    var result = {
        url: window.location.href,
        title: document.title || '',
        startedAt: new Date().toISOString(),
        nodesVisited: 0,
        actionsTried: 0,
        actionsSucceeded: 0,
        maxDepth: 0,
        records: []
    };

    function isVisible(el) {
        if (!el) return false;
        try {
            var style = window.getComputedStyle(el);
            return style.display !== 'none' && style.visibility !== 'hidden' && el.offsetParent !== null;
        } catch (e) {
            return false;
        }
    }

    function selectorOf(el) {
        try {
            if (el.id) return '#' + el.id;
            var tag = (el.tagName || 'node').toLowerCase();
            if (el.name) return tag + "[name='" + el.name + "']";
            if (el.className && typeof el.className === 'string') {
                var cls = el.className.trim().split(/\s+/)[0];
                if (cls) return tag + '.' + cls;
            }
            return tag;
        } catch (e) {
            return 'unknown';
        }
    }

    function record(el, depth, action, ok, detail) {
        if (result.records.length >= 400) return;
        result.records.push({
            depth: depth,
            tag: (el.tagName || '').toLowerCase(),
            type: (el.type || '').toLowerCase(),
            selector: selectorOf(el),
            action: action,
            pass: !!ok,
            detail: detail || ''
        });
    }

    function triggerInputEvents(el) {
        el.dispatchEvent(new Event('input', { bubbles: true }));
        el.dispatchEvent(new Event('change', { bubbles: true }));
        el.dispatchEvent(new Event('blur', { bubbles: true }));
    }

    function safeClick(el) {
        // Avoid destructive submit/navigation while still exercising click handlers.
        var cancel = function(e) { e.preventDefault(); e.stopPropagation(); };
        try {
            el.addEventListener('click', cancel, true);
            var ev = new MouseEvent('click', { bubbles: true, cancelable: true });
            el.dispatchEvent(ev);
        } finally {
            el.removeEventListener('click', cancel, true);
        }
    }

    function interact(el, depth) {
        if (!isVisible(el)) return;
        if (el.disabled || el.readOnly) {
            record(el, depth, 'skip', true, 'disabled/readonly');
            return;
        }

        var tag = (el.tagName || '').toLowerCase();
        var type = (el.type || '').toLowerCase();
        var before = (tag === 'input' || tag === 'textarea' || tag === 'select') ? (el.value || '') : '';

        result.actionsTried += 1;

        try {
            if (tag === 'textarea') {
                el.value = 'DFS exploration text';
                triggerInputEvents(el);
                result.actionsSucceeded += 1;
                record(el, depth, 'fill-textarea', true, before + ' -> ' + (el.value || ''));
                return;
            }

            if (tag === 'select') {
                var picked = false;
                for (var i = 0; i < el.options.length; i++) {
                    if (el.options[i].value) {
                        el.selectedIndex = i;
                        picked = true;
                        break;
                    }
                }
                triggerInputEvents(el);
                result.actionsSucceeded += (picked ? 1 : 0);
                record(el, depth, 'select-option', picked, picked ? ('value=' + el.value) : 'no selectable option');
                return;
            }

            if (tag === 'input') {
                if (type === 'checkbox' || type === 'radio') {
                    el.checked = true;
                    triggerInputEvents(el);
                    result.actionsSucceeded += 1;
                    record(el, depth, 'check', true, 'checked');
                    return;
                }
                if (type === 'file') {
                    record(el, depth, 'skip-file', true, 'file input skipped');
                    return;
                }
                if (type === 'email') el.value = 'dfs@example.com';
                else if (type === 'password') el.value = 'DfsPass123!';
                else if (type === 'number' || type === 'range') el.value = '7';
                else if (type === 'tel') el.value = '5551234567';
                else if (type === 'url') el.value = 'https://example.com';
                else if (type === 'date') el.value = '2026-06-15';
                else if (type === 'time') el.value = '12:30';
                else if (type === 'month') el.value = '2026-06';
                else if (type === 'week') el.value = '2026-W25';
                else if (type === 'color') el.value = '#3366ff';
                else el.value = 'DFS User';
                triggerInputEvents(el);
                result.actionsSucceeded += 1;
                record(el, depth, 'fill-input', true, before + ' -> ' + (el.value || ''));
                return;
            }

            if (tag === 'button') {
                var bType = (el.getAttribute('type') || '').toLowerCase();
                if (bType === 'submit') {
                    record(el, depth, 'skip-submit', true, 'submit skipped to keep page stable');
                    return;
                }
                safeClick(el);
                result.actionsSucceeded += 1;
                record(el, depth, 'click-button', true, (el.textContent || '').trim().substring(0, 80));
                return;
            }

            if (tag === 'a') {
                safeClick(el);
                result.actionsSucceeded += 1;
                record(el, depth, 'click-link', true, (el.getAttribute('href') || '').substring(0, 120));
                return;
            }

            record(el, depth, 'noop', true, 'not actionable');
        } catch (e) {
            record(el, depth, 'error', false, e.message || 'interaction failed');
        }
    }

    function walk(node, depth) {
        if (!node || depth > 12 || result.nodesVisited >= 5000) return;
        result.nodesVisited += 1;
        if (depth > result.maxDepth) result.maxDepth = depth;

        if (isVisible(node)) {
            var tag = (node.tagName || '').toLowerCase();
            var interactive = (tag === 'button' || tag === 'a' || tag === 'input' || tag === 'select' || tag === 'textarea');
            if (interactive) interact(node, depth);
        }

        var children = node.children || [];
        for (var i = 0; i < children.length; i++) {
            walk(children[i], depth + 1);
        }
    }

    walk(document.body, 0);
    result.finishedAt = new Date().toISOString();
    return result;
})();
"""




def configure_logging() -> logging.Logger:
    logging.basicConfig(
        filename=LOG_FILE,
        filemode="a",
        level=logging.INFO,
        format=f"%(asctime)s [%(levelname)s] [instance:{INSTANCE_ID}] %(message)s",
    )
    return logging.getLogger("simple_browser")


def normalize_url(raw_url: str) -> str:
    url = raw_url.strip()
    if not url:
        raise ValueError("Please enter a URL.")

    # Add a default scheme if missing.
    if "://" not in url:
        if url.startswith("localhost") or url.startswith("127.0.0.1"):
            url = f"http://{url}"
        else:
            url = f"https://{url}"

    parsed = urlparse(url)
    if not parsed.scheme or not parsed.netloc:
        raise ValueError("Invalid URL. Example: https://example.com")

    return url


def build_startup_urls(primary_url: str, multi_tab: bool = False) -> list[str]:
    """Build startup tabs for a single browsing session.

    By default opens only the provided URL (single tab).
    Pass multi_tab=True to open one tab per test form (used by multi_tab_test.py).
    """
    if multi_tab:
        test_page = TEST_10_FORMS_BASE_URL.rstrip("/")
        return [f"{test_page}#{form_id}" for form_id in TEST_10_FORM_IDS]
    return [primary_url]


def parse_cli_options(argv: list[str]) -> dict:
    options = {
        "multi_tab": "--multi-tab" in argv,
        "headless": "--headless" in argv,
        "headless_suite": "both",
        "headless_output": "",
        "headless_timeout_ms": 45000,
        "urls": [],
    }

    for arg in argv[1:]:
        if arg.startswith("--headless-suite="):
            options["headless_suite"] = arg.split("=", 1)[1].strip().lower()
            continue
        if arg.startswith("--headless-output="):
            options["headless_output"] = arg.split("=", 1)[1].strip()
            continue
        if arg.startswith("--headless-timeout-ms="):
            val = arg.split("=", 1)[1].strip()
            try:
                options["headless_timeout_ms"] = max(1000, int(val))
            except ValueError:
                pass
            continue
        if not arg.startswith("--"):
            options["urls"].append(arg)

    if options["headless_suite"] not in ("frontend", "e2e", "both"):
        options["headless_suite"] = "both"

    return options


def run_headless_ui_tests(
    url: str,
    suite: str,
    timeout_ms: int,
    output_path: str,
    logger: logging.Logger,
) -> int:
    """Run UI tests without rendering a window and emit JSON results."""

    # Ensure Qt can boot without a desktop session.
    # On Windows, forcing offscreen can break QtWebEngine navigation, so keep default.
    if sys.platform != "win32":
        os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
    os.environ.setdefault("QTWEBENGINE_DISABLE_SANDBOX", "1")

    app = QApplication([sys.argv[0], "--headless"])
    profile = QWebEngineProfile(app)
    net_interceptor = NetworkInterceptor(profile)
    profile.setUrlRequestInterceptor(net_interceptor)

    view = QWebEngineView()
    page = DiagnosticWebPage(profile, view)
    view.setPage(page)

    state = {
        "done": False,
        "exit_code": 1,
        "fallback_attempted": False,
        "result": {
            "mode": "headless",
            "suite": suite,
            "url": url,
            "timestamp": datetime.utcnow().isoformat() + "Z",
            "fallbackUsed": False,
            "frontend": None,
            "e2e": None,
            "error": None,
        },
    }

    timeout = QTimer()
    timeout.setSingleShot(True)

    def finalize(exit_code: int) -> None:
        if state["done"]:
            return
        state["done"] = True
        state["exit_code"] = exit_code

        payload = json.dumps(state["result"], indent=2, ensure_ascii=False)
        if output_path:
            try:
                with open(output_path, "w", encoding="utf-8") as f:
                    f.write(payload)
            except OSError as exc:
                logger.error("Could not write headless output file: %s", exc)

        print(payload)
        app.quit()

    def fail(reason: str) -> None:
        logger.error("Headless test failed: %s", reason)
        state["result"]["error"] = reason
        finalize(1)

    def run_e2e(next_step):
        def on_tree(tree_result):
            if not isinstance(tree_result, dict):
                fail("E2E tree builder returned invalid result")
                return
            if str(tree_result.get("label", "")).startswith("ERROR:"):
                fail("E2E tree error: %s" % tree_result.get("label"))
                return

            script = E2E_TREE_EXECUTOR.replace("__TREE_JSON__", json.dumps(tree_result))

            def on_e2e_result(e2e_result):
                state["result"]["e2e"] = e2e_result
                next_step()

            page.runJavaScript(script, 0, on_e2e_result)

        page.runJavaScript(E2E_TREE_BUILDER, 0, on_tree)

    def run_frontend(next_step):
        def on_frontend_result(frontend_result):
            state["result"]["frontend"] = frontend_result
            next_step()

        page.runJavaScript(FRONTEND_TEST_SCRIPT, 0, on_frontend_result)

    def on_load_finished(success: bool):
        if not success:
            parsed = urlparse(url)
            is_localhost = parsed.hostname in ("127.0.0.1", "localhost")
            candidate = parsed.path.lstrip("/")
            repo_root = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))

            local_candidates = []
            if candidate:
                local_candidates.append(os.path.abspath(candidate))
                local_candidates.append(os.path.abspath(os.path.join(repo_root, candidate)))
                local_candidates.append(
                    os.path.abspath(
                        os.path.join(repo_root, "testing_engine", os.path.basename(candidate))
                    )
                )

            local_file = ""
            for c in local_candidates:
                if os.path.exists(c):
                    local_file = c
                    break

            if is_localhost and not state["fallback_attempted"] and local_file and os.path.exists(local_file):
                state["fallback_attempted"] = True
                state["result"]["fallbackUsed"] = True
                logger.warning(
                    "Headless load failed for %s; retrying from local file %s",
                    url,
                    local_file,
                )
                view.setUrl(QUrl.fromLocalFile(local_file))
                return

            fail("Page load failed")
            return

        if suite == "frontend":
            run_frontend(lambda: finalize(0))
            return
        if suite == "e2e":
            run_e2e(lambda: finalize(0))
            return

        run_frontend(lambda: run_e2e(lambda: finalize(0)))

    def on_timeout():
        fail("Headless run timed out after %dms" % timeout_ms)

    timeout.timeout.connect(on_timeout)
    view.loadFinished.connect(on_load_finished)

    timeout.start(timeout_ms)
    view.setUrl(QUrl(url))
    app.exec()
    return int(state["exit_code"])


def main() -> None:
    logger = configure_logging()

    options = parse_cli_options(sys.argv)
    multi_tab = options["multi_tab"]
    argv_urls = options["urls"]

    raw_url = argv_urls[0] if argv_urls else ""
    if raw_url:
        try:
            url = normalize_url(raw_url)
        except ValueError as exc:
            logger.error("Startup URL validation failed: %s", exc)
            raise SystemExit(str(exc))
    else:
        url = TEST_10_FORMS_BASE_URL if options["headless"] else "about:blank"

    if options["headless"]:
        exit_code = run_headless_ui_tests(
            url=url,
            suite=options["headless_suite"],
            timeout_ms=options["headless_timeout_ms"],
            output_path=options["headless_output"],
            logger=logger,
        )
        raise SystemExit(exit_code)

    startup_urls = build_startup_urls(url, multi_tab=multi_tab)

    def handle_uncaught_exception(exc_type, exc_value, exc_traceback):
        logger.exception(
            "Unhandled exception", exc_info=(exc_type, exc_value, exc_traceback)
        )
        sys.__excepthook__(exc_type, exc_value, exc_traceback)

    sys.excepthook = handle_uncaught_exception

    app = QApplication(sys.argv)

    window = QMainWindow()
    window.setWindowTitle("Simple Python Browser")
    window.resize(1200, 800)

    central = QWidget()
    layout = QVBoxLayout(central)

    controls = QHBoxLayout()
    back_btn = QPushButton("Back")
    forward_btn = QPushButton("Forward")
    reload_btn = QPushButton("Reload")
    new_tab_btn = QPushButton("New Tab")
    inspect_btn = QPushButton("Inspect")
    source_btn = QPushButton("View Source + Insights")
    dfs_explore_btn = QPushButton("Auto Explore DFS")
    address = QLineEdit("" if url == "about:blank" else url)
    go_btn = QPushButton("Go")

    controls.addWidget(back_btn)
    controls.addWidget(forward_btn)
    controls.addWidget(reload_btn)
    controls.addWidget(new_tab_btn)
    controls.addWidget(inspect_btn)
    controls.addWidget(source_btn)
    controls.addWidget(dfs_explore_btn)
    controls.addWidget(address)
    controls.addWidget(go_btn)

    # Use an in-memory profile to avoid file lock issues on QtWebEngine cache DB.
    # Parent to QApplication so profile outlives browser widgets/pages during shutdown.
    profile = QWebEngineProfile(app)

    # Install network request interceptor for diagnostic logging.
    net_interceptor = NetworkInterceptor(profile)
    profile.setUrlRequestInterceptor(net_interceptor)
    _dlog(logging.INFO, "INIT", "Network interceptor installed, diagnostics logging to %s", DIAG_LOG_FILE)

    browser_tabs = QTabWidget()
    browser_tabs.setTabsClosable(True)
    browser_tabs.setDocumentMode(True)

    devtools_view = None
    devtools_page = None
    inspected_browser = None
    source_window = None

    def current_browser():
        widget = browser_tabs.currentWidget()
        return widget if isinstance(widget, QWebEngineView) else None

    def update_navigation_buttons() -> None:
        active = current_browser()
        if not active:
            back_btn.setEnabled(False)
            forward_btn.setEnabled(False)
            reload_btn.setEnabled(False)
            return

        history = active.history()
        back_btn.setEnabled(history.canGoBack())
        forward_btn.setEnabled(history.canGoForward())
        reload_btn.setEnabled(True)

    def on_tab_title_changed(view: QWebEngineView, title: str) -> None:
        idx = browser_tabs.indexOf(view)
        if idx >= 0:
            browser_tabs.setTabText(idx, title[:24] if title else "New Tab")

    def on_tab_url_changed(view: QWebEngineView, qurl: QUrl) -> None:
        if view == current_browser():
            address.setText(qurl.toString())
            update_navigation_buttons()

    def create_browser_tab(initial_url: str):
        view = QWebEngineView()
        page = DiagnosticWebPage(profile, view)
        view.setPage(page)
        idx = browser_tabs.addTab(view, "New Tab")
        browser_tabs.setCurrentIndex(idx)
        _connect_page_diagnostics(page, idx)
        view.titleChanged.connect(lambda title, v=view: on_tab_title_changed(v, title))
        view.urlChanged.connect(lambda qurl, v=view: on_tab_url_changed(v, qurl))
        view.loadFinished.connect(on_load_finished)
        if initial_url == "about:blank":
            view.setHtml(NEW_TAB_HTML, QUrl("https://newtab.local/"))
        else:
            view.setUrl(QUrl(initial_url))
        logger.info("Tab created [index=%d] url=%s", idx, initial_url)
        return view

    def attach_inspector_to(view: QWebEngineView) -> None:
        nonlocal devtools_view, devtools_page, inspected_browser
        if not isinstance(view, QWebEngineView):
            return

        if devtools_view is None or devtools_page is None:
            devtools_view = QWebEngineView()
            devtools_page = QWebEnginePage(profile, devtools_view)
            devtools_view.setPage(devtools_page)
            devtools_view.resize(1100, 700)
            devtools_view.setWindowTitle("Browser Inspector")

            def on_devtools_closed(*_args):
                nonlocal devtools_view, devtools_page, inspected_browser
                if inspected_browser is not None:
                    try:
                        inspected_browser.page().setDevToolsPage(None)
                    except Exception:
                        pass
                devtools_view = None
                devtools_page = None
                inspected_browser = None

            devtools_view.destroyed.connect(on_devtools_closed)

        if inspected_browser is not None and inspected_browser is not view:
            try:
                inspected_browser.page().setDevToolsPage(None)
            except Exception:
                pass

        view.page().setDevToolsPage(devtools_page)
        inspected_browser = view
        devtools_view.show()
        try:
            devtools_view.raise_()
            devtools_view.activateWindow()
        except Exception:
            pass

        logger.info("Inspector attached to tab url=%s", view.url().toString())

    def open_inspector() -> None:
        active = current_browser()
        if not active:
            return
        attach_inspector_to(active)

    def detect_stack_hints(html: str, scripts: list[str]) -> list[str]:
        lower = html.lower()
        hints = []
        checks = [
            ("react", "React"),
            ("angular", "Angular"),
            ("vue", "Vue"),
            ("svelte", "Svelte"),
            ("next", "Next.js"),
            ("nuxt", "Nuxt"),
            ("tailwind", "Tailwind CSS"),
            ("bootstrap", "Bootstrap"),
            ("jquery", "jQuery"),
        ]
        script_blob = "\n".join(scripts).lower()
        for needle, label in checks:
            if needle in lower or needle in script_blob:
                hints.append(label)
        return hints

    def extract_endpoint_hints(html: str) -> list[str]:
        endpoints = set()
        for match in re.findall(r"https?://[^\"'\s)]+", html):
            endpoints.add(match)
        for match in re.findall(r"['\"](/api/[^\"']+)['\"]", html):
            endpoints.add(match)
        for match in re.findall(r"['\"](/[a-zA-Z0-9_\-/]*(?:api|graphql)[^\"']*)['\"]", html):
            endpoints.add(match)
        return sorted(endpoints)[:80]

    def format_source_insights(insight: dict, html: str) -> str:
        counts = insight.get("counts", {}) if isinstance(insight, dict) else {}
        forms = insight.get("forms", []) if isinstance(insight, dict) else []
        scripts = insight.get("scripts", []) if isinstance(insight, dict) else []
        stylesheets = insight.get("stylesheets", []) if isinstance(insight, dict) else []
        data_test_ids = insight.get("dataTestIds", []) if isinstance(insight, dict) else []
        ids = insight.get("ids", []) if isinstance(insight, dict) else []
        aria_labels = insight.get("ariaLabels", []) if isinstance(insight, dict) else []
        headings = insight.get("headings", []) if isinstance(insight, dict) else []
        interactive = insight.get("interactive", []) if isinstance(insight, dict) else []

        stack_hints = detect_stack_hints(html, scripts)
        endpoints = extract_endpoint_hints(html)

        lines = [
            "Coding Agent Insights",
            "=" * 90,
            f"URL: {insight.get('url', '')}",
            f"Title: {insight.get('title', '')}",
            f"Generated: {datetime.utcnow().isoformat()}Z",
            "",
            "Quick Metrics",
            "-" * 90,
            f"Forms: {counts.get('forms', 0)} | Inputs: {counts.get('inputs', 0)} | Buttons: {counts.get('buttons', 0)} | Links: {counts.get('links', 0)}",
            f"Scripts: {counts.get('scripts', 0)} | Stylesheets: {len(stylesheets)} | Iframes: {counts.get('iframes', 0)}",
            "",
            "Potential Tech Stack",
            "-" * 90,
            ", ".join(stack_hints) if stack_hints else "No strong framework hint detected",
            "",
            "Automation Selectors (high-value)",
            "-" * 90,
            f"data-testid/data-test/data-cy ({len(data_test_ids)}):",
        ]
        lines.extend([f"  - {v}" for v in data_test_ids[:40]] or ["  - (none)"])
        lines.append("")
        lines.append(f"ID attributes ({len(ids)}):")
        lines.extend([f"  - {v}" for v in ids[:50]] or ["  - (none)"])
        lines.append("")
        lines.append(f"ARIA labels ({len(aria_labels)}):")
        lines.extend([f"  - {v}" for v in aria_labels[:40]] or ["  - (none)"])

        lines += [
            "",
            "Form Contract Overview",
            "-" * 90,
        ]
        if forms:
            for i, form in enumerate(forms, start=1):
                lines.append(
                    f"{i}. id={form.get('id') or '-'} method={form.get('method') or '-'} action={form.get('action') or '-'} "
                    f"fields={form.get('fieldCount', 0)} required={form.get('requiredCount', 0)} submits={form.get('submitCount', 0)}"
                )
        else:
            lines.append("No forms detected")

        lines += [
            "",
            "Likely API/Endpoint Hints",
            "-" * 90,
        ]
        lines.extend([f"  - {ep}" for ep in endpoints] or ["  - (none found)"])

        lines += [
            "",
            "Headings",
            "-" * 90,
        ]
        lines.extend([f"  - {h}" for h in headings[:30]] or ["  - (none)"])

        lines += [
            "",
            "Interactive Element Snapshot",
            "-" * 90,
        ]
        if interactive:
            for node in interactive[:50]:
                parts = [node.get("tag", "")]
                if node.get("id"):
                    parts.append(f"id={node['id']}")
                if node.get("name"):
                    parts.append(f"name={node['name']}")
                if node.get("type"):
                    parts.append(f"type={node['type']}")
                if node.get("testid"):
                    parts.append(f"testid={node['testid']}")
                if node.get("ariaLabel"):
                    parts.append(f"aria={node['ariaLabel']}")
                if node.get("text"):
                    parts.append(f"text={node['text']}")
                lines.append("  - " + " | ".join(parts))
        else:
            lines.append("  - (none)")

        lines += [
            "",
            "Agent Tips",
            "-" * 90,
            "1) Prefer data-testid selectors first, then id, then aria-label.",
            "2) Use form action/method map above to model submit contracts.",
            "3) Use endpoint hints as candidates for mocks/contract tests.",
            "4) Snapshot source below for reproducible bug reports.",
        ]

        return "\n".join(lines)

    def open_source_insights_window(insight: dict, html: str) -> None:
        nonlocal source_window

        if source_window is None:
            source_window = QMainWindow(window)
            source_window.setWindowTitle("Page Source + Coding Agent Insights")
            source_window.resize(1400, 900)

            holder = QWidget(source_window)
            holder_layout = QVBoxLayout(holder)

            insight_box = QTextEdit(holder)
            insight_box.setReadOnly(True)
            insight_box.setMinimumHeight(300)

            source_box = QTextEdit(holder)
            source_box.setReadOnly(True)

            holder_layout.addWidget(insight_box)
            holder_layout.addWidget(source_box)

            source_window._insight_box = insight_box
            source_window._source_box = source_box
            source_window.setCentralWidget(holder)

        source_window._insight_box.setPlainText(format_source_insights(insight, html))
        source_window._source_box.setPlainText(html)
        source_window.show()
        try:
            source_window.raise_()
            source_window.activateWindow()
        except Exception:
            pass

    def open_view_source_with_insights() -> None:
        active = current_browser()
        if not active:
            return

        logger.info("Action: view source + insights requested for %s", active.url().toString())
        _dlog(logging.INFO, "INSPECT", "View Source + Insights requested for %s", active.url().toString())

        def on_insight_ready(insight_result):
            insight = insight_result if isinstance(insight_result, dict) else {}

            def on_html_ready(html_text: str):
                open_source_insights_window(insight, html_text or "")

            active.page().toHtml(on_html_ready)

        active.page().runJavaScript(SOURCE_INSIGHTS_SCRIPT, 0, on_insight_ready)

    logger.info("Browser started [instance=%s] url=%s multi_tab=%s", INSTANCE_ID, url, multi_tab)

    # Left task panel: visible while browsing to track pending work.
    task_panel = QFrame()
    task_panel.setFrameShape(
        QFrame.Shape.StyledPanel if QT_VERSION >= 6 else QFrame.StyledPanel
    )
    task_layout = QVBoxLayout(task_panel)
    task_layout.setContentsMargins(10, 10, 10, 10)

    title = QLabel("Work To Finish")
    title.setStyleSheet("font-size: 16px; font-weight: bold;")
    subtitle = QLabel("Check items as you complete them.")
    subtitle.setStyleSheet("color: #555;")

    task_layout.addWidget(title)
    task_layout.addWidget(subtitle)

    # --- Dev Mode Toggle ---
    dev_mode_checkbox = QCheckBox("Dev Mode")
    dev_mode_checkbox.setToolTip("Show/hide testing tools and page chat")
    dev_mode_checkbox.setStyleSheet("font-weight: bold; font-size: 13px; margin-top: 4px;")
    task_layout.addWidget(dev_mode_checkbox)

    # --- Dev section container (hidden by default) ---
    dev_section = QWidget()
    dev_layout = QVBoxLayout(dev_section)
    dev_layout.setContentsMargins(0, 6, 0, 0)
    dev_section.setVisible(False)

    testing_mode_checkbox = QCheckBox("Frontend Testing Mode")
    testing_mode_checkbox.setToolTip(
        "When enabled, tests run automatically whenever a page finishes loading."
    )
    e2e_mode_checkbox = QCheckBox("Playwright-style E2E Mode")
    e2e_mode_checkbox.setToolTip(
        "Runs real user-flow checks: fill fields, submit, and assert page behavior."
    )
    run_tests_btn = QPushButton("Run Frontend Tests Now")
    run_e2e_btn = QPushButton("Run E2E Flow Now")
    run_dfs_btn = QPushButton("Run DFS Auto Explore")
    test_status = QLabel("Testing mode: OFF")
    test_status.setStyleSheet("color: #555;")
    e2e_in_progress = False
    test_results = QTextEdit()
    test_results.setReadOnly(True)
    test_results.setPlaceholderText(
        "Frontend test results will appear here after running tests."
    )
    test_results.setMinimumHeight(170)

    dev_layout.addWidget(testing_mode_checkbox)
    dev_layout.addWidget(e2e_mode_checkbox)
    dev_layout.addWidget(run_tests_btn)
    dev_layout.addWidget(run_e2e_btn)
    dev_layout.addWidget(run_dfs_btn)
    dev_layout.addWidget(test_status)
    dev_layout.addWidget(test_results)

    task_layout.addWidget(dev_section)

    scroll = QScrollArea()
    scroll.setWidgetResizable(True)
    scroll_content = QWidget()
    scroll_layout = QVBoxLayout(scroll_content)
    scroll_layout.setContentsMargins(4, 4, 4, 4)

    default_tasks = [
        "Review email and outstanding tickets",
        "Check sprint board priorities",
        "Finish highest-priority assigned task",
        "Update progress notes and blockers",
        "Submit end-of-day status update",
    ]

    for task in default_tasks:
        checkbox = QCheckBox(task)
        scroll_layout.addWidget(checkbox)

    scroll_layout.addStretch(1)
    scroll.setWidget(scroll_content)
    task_layout.addWidget(scroll)

    # --- Page Chat Section ---
    chat_separator = QLabel("Chat with Page")
    chat_separator.setStyleSheet(
        "font-size: 13px; font-weight: bold; margin-top: 8px; padding: 4px 0; "
        "border-top: 1px solid #ccc;"
    )
    dev_layout.addWidget(chat_separator)

    chat_history = QTextEdit()
    chat_history.setReadOnly(True)
    chat_history.setPlaceholderText(
        "Interact with the page here.\n"
        "Examples:\n"
        '  click "Submit"\n'
        '  fill "email" with "test@example.com"\n'
        '  get text of "h1"\n'
        '  count "input"\n'
        '  check page title'
    )
    chat_history.setMinimumHeight(120)
    chat_history.setMaximumHeight(250)
    chat_history.setStyleSheet("font-size: 12px; background: #fafbfc; border: 1px solid #ddd; border-radius: 4px;")
    dev_layout.addWidget(chat_history)

    chat_input_layout = QHBoxLayout()
    chat_input = QLineEdit()
    chat_input.setPlaceholderText('Type command... (e.g. click "Login")')
    chat_input.setStyleSheet("font-size: 12px; padding: 6px;")
    chat_send_btn = QPushButton("Send")
    chat_send_btn.setStyleSheet("font-size: 12px; padding: 6px 12px; font-weight: bold;")
    chat_send_btn.setFixedWidth(60)
    chat_input_layout.addWidget(chat_input)
    chat_input_layout.addWidget(chat_send_btn)
    dev_layout.addLayout(chat_input_layout)

    def chat_append(role, text):
        color = "#1a6dd4" if role == "you" else "#333"
        prefix = "<b style='color:%s;'>%s:</b> " % (color, role.capitalize())
        chat_history.append(prefix + text.replace("<", "&lt;").replace(">", "&gt;"))

    CHAT_JS_TEMPLATE = """
    (function() {
        var cmd = __CMD_JSON__;
        var result = { ok: true, message: "" };
        try {
            var action = cmd.action;
            var target = cmd.target || "";
            var value = cmd.value || "";

            function findEl(selector) {
                // Try direct selector first
                var el = document.querySelector(selector);
                if (el) return el;
                // Try by text content
                var all = document.querySelectorAll("a, button, label, h1, h2, h3, h4, h5, h6, p, span, input, textarea, select, [role=button]");
                for (var i = 0; i < all.length; i++) {
                    var t = (all[i].textContent || "").trim();
                    if (t.toLowerCase() === selector.toLowerCase()) return all[i];
                    if (t.toLowerCase().indexOf(selector.toLowerCase()) !== -1) return all[i];
                }
                // Try by placeholder, name, id, aria-label
                el = document.querySelector("[placeholder*='" + selector + "' i]")
                    || document.querySelector("[name*='" + selector + "' i]")
                    || document.querySelector("#" + CSS.escape(selector))
                    || document.querySelector("[aria-label*='" + selector + "' i]");
                return el;
            }

            if (action === "click") {
                var el = findEl(target);
                if (!el) { result.ok = false; result.message = "Element not found: " + target; }
                else { el.click(); result.message = "Clicked: " + (el.textContent || el.tagName).trim().substring(0, 50); }
            }
            else if (action === "fill") {
                var el = findEl(target);
                if (!el) { result.ok = false; result.message = "Field not found: " + target; }
                else {
                    el.focus();
                    el.value = value;
                    el.dispatchEvent(new Event("input", {bubbles: true}));
                    el.dispatchEvent(new Event("change", {bubbles: true}));
                    result.message = "Filled '" + target + "' with '" + value + "'";
                }
            }
            else if (action === "select") {
                var el = findEl(target);
                if (!el || el.tagName !== "SELECT") { result.ok = false; result.message = "Select not found: " + target; }
                else {
                    for (var i = 0; i < el.options.length; i++) {
                        if (el.options[i].text.toLowerCase().indexOf(value.toLowerCase()) !== -1 ||
                            el.options[i].value.toLowerCase() === value.toLowerCase()) {
                            el.selectedIndex = i;
                            el.dispatchEvent(new Event("change", {bubbles: true}));
                            result.message = "Selected '" + el.options[i].text + "' in " + target;
                            break;
                        }
                    }
                    if (!result.message) { result.ok = false; result.message = "Option '" + value + "' not found"; }
                }
            }
            else if (action === "get_text") {
                var el = findEl(target);
                if (!el) { result.ok = false; result.message = "Element not found: " + target; }
                else { result.message = (el.textContent || "").trim().substring(0, 500); }
            }
            else if (action === "count") {
                var els = document.querySelectorAll(target);
                result.message = "Found " + els.length + " elements matching '" + target + "'";
            }
            else if (action === "check") {
                var el = findEl(target);
                if (!el) { result.ok = false; result.message = "Element not found: " + target; }
                else if (el.type === "checkbox" || el.type === "radio") {
                    el.checked = true;
                    el.dispatchEvent(new Event("change", {bubbles: true}));
                    result.message = "Checked: " + target;
                } else { result.ok = false; result.message = "Not a checkbox/radio: " + target; }
            }
            else if (action === "uncheck") {
                var el = findEl(target);
                if (!el) { result.ok = false; result.message = "Element not found: " + target; }
                else { el.checked = false; el.dispatchEvent(new Event("change", {bubbles: true})); result.message = "Unchecked: " + target; }
            }
            else if (action === "title") {
                result.message = document.title;
            }
            else if (action === "url") {
                result.message = window.location.href;
            }
            else if (action === "list") {
                var items = [];
                if (target === "links") {
                    document.querySelectorAll("a[href]").forEach(function(a, i) { if (i < 20) items.push(a.textContent.trim() || a.href); });
                } else if (target === "buttons") {
                    document.querySelectorAll("button, [role=button], input[type=submit]").forEach(function(b, i) { if (i < 20) items.push(b.textContent.trim() || b.value || b.tagName); });
                } else if (target === "inputs" || target === "fields") {
                    document.querySelectorAll("input:not([type=hidden]), textarea, select").forEach(function(f, i) { if (i < 20) items.push((f.name || f.id || f.type) + " (" + f.tagName.toLowerCase() + ")"); });
                } else if (target === "headings") {
                    document.querySelectorAll("h1,h2,h3,h4,h5,h6").forEach(function(h, i) { if (i < 20) items.push(h.tagName + ": " + h.textContent.trim()); });
                } else {
                    document.querySelectorAll(target || "*").forEach(function(el, i) { if (i < 15) items.push(el.tagName + (el.id ? "#"+el.id : "") + ": " + (el.textContent||"").trim().substring(0,40)); });
                }
                result.message = items.length > 0 ? items.join("\\n") : "No items found";
            }
            else if (action === "eval") {
                var evalResult = eval(target);
                result.message = String(evalResult).substring(0, 500);
            }
            else {
                result.ok = false;
                result.message = "Unknown action: " + action;
            }
        } catch(e) {
            result.ok = false;
            result.message = "Error: " + e.message;
        }
        return result;
    })();
    """

    def parse_chat_command(text):
        text = text.strip()
        lower = text.lower()

        # click "target"
        import re
        m = re.match(r'click\s+["\'](.+?)["\']', lower)
        if m:
            return {"action": "click", "target": m.group(1)}
        if lower.startswith("click "):
            return {"action": "click", "target": text[6:].strip().strip("\"'")}

        # fill "target" with "value"
        m = re.match(r'fill\s+["\'](.+?)["\']\s+(?:with|=)\s+["\'](.+?)["\']', text, re.IGNORECASE)
        if m:
            return {"action": "fill", "target": m.group(1), "value": m.group(2)}
        m = re.match(r'type\s+["\'](.+?)["\']\s+(?:in|into)\s+["\'](.+?)["\']', text, re.IGNORECASE)
        if m:
            return {"action": "fill", "target": m.group(2), "value": m.group(1)}

        # select "value" in "target"
        m = re.match(r'select\s+["\'](.+?)["\']\s+(?:in|from)\s+["\'](.+?)["\']', text, re.IGNORECASE)
        if m:
            return {"action": "select", "target": m.group(2), "value": m.group(1)}

        # get text of "target"
        m = re.match(r'(?:get\s+)?text\s+(?:of\s+)?["\'](.+?)["\']', text, re.IGNORECASE)
        if m:
            return {"action": "get_text", "target": m.group(1)}

        # count "selector"
        m = re.match(r'count\s+["\']?(.+?)["\']?$', text, re.IGNORECASE)
        if m:
            return {"action": "count", "target": m.group(1)}

        # check / uncheck "target"
        m = re.match(r'(check|uncheck)\s+["\'](.+?)["\']', text, re.IGNORECASE)
        if m:
            return {"action": m.group(1).lower(), "target": m.group(2)}

        # list links / buttons / inputs / headings
        m = re.match(r'list\s+(\w+)', lower)
        if m:
            return {"action": "list", "target": m.group(1)}

        # title / url
        if lower in ("title", "page title", "get title", "check page title"):
            return {"action": "title"}
        if lower in ("url", "page url", "get url", "current url"):
            return {"action": "url"}

        # fallback: evaluate as JS
        if lower.startswith("js ") or lower.startswith("eval "):
            return {"action": "eval", "target": text.split(" ", 1)[1]}

        return None

    def on_chat_send():
        text = chat_input.text().strip()
        if not text:
            return
        chat_input.clear()
        chat_append("you", text)

        cmd = parse_chat_command(text)
        if cmd is None:
            chat_append("page", "Could not parse command. Try:\n"
                        '  click "Button Text"\n'
                        '  fill "fieldname" with "value"\n'
                        '  select "option" in "dropdown"\n'
                        '  get text of "h1"\n'
                        '  count "input"\n'
                        '  check "checkbox-name"\n'
                        '  list links|buttons|inputs|headings\n'
                        '  title / url\n'
                        '  js document.title')
            return

        active = current_browser()
        if not active:
            chat_append("page", "No active browser tab.")
            return

        script = CHAT_JS_TEMPLATE.replace("__CMD_JSON__", json.dumps(cmd))
        active.page().runJavaScript(
            script,
            0,
            lambda result: on_chat_result(result),
        )

    def on_chat_result(result):
        if not isinstance(result, dict):
            chat_append("page", "No response from page.")
            return
        ok = result.get("ok", False)
        msg = result.get("message", "")
        prefix = "" if ok else "[FAILED] "
        chat_append("page", prefix + msg)

    chat_send_btn.clicked.connect(on_chat_send)
    chat_input.returnPressed.connect(on_chat_send)

    def navigate() -> None:
        try:
            next_url = normalize_url(address.text())
        except ValueError as exc:
            logger.warning("Navigation rejected: %s", exc)
            return
        logger.info("Navigating to: %s", next_url)
        active = current_browser()
        if active:
            active.setUrl(QUrl(next_url))

    def update_test_results(result, target_browser=None):
        if not isinstance(result, dict):
            test_results.setPlainText("Could not run frontend tests on this page.")
            logger.error("Frontend test result is invalid: %r", result)
            return

        active = target_browser if target_browser is not None else current_browser()
        fallback_url = active.url().toString() if active else ""
        page_url = result.get("url", fallback_url)
        page_title = result.get("title", "")
        categories = result.get("categories", [])

        # Support old flat format as well
        if not categories and "tests" in result:
            categories = [{"name": "Tests", "tests": result["tests"]}]

        grand_passed = 0
        grand_total = 0
        lines = [
            "=" * 50,
            f"URL  : {page_url}",
            f"TITLE: {page_title}",
            "=" * 50,
            "",
        ]

        for cat in categories:
            cat_name = cat.get("name", "Unnamed")
            tests = cat.get("tests", [])
            cat_passed = sum(1 for t in tests if t.get("pass"))
            cat_total = len(tests)
            grand_passed += cat_passed
            grand_total += cat_total
            status_icon = "OK" if cat_passed == cat_total else "!!"
            lines.append(f"[{status_icon}] {cat_name.upper()}  ({cat_passed}/{cat_total})")
            lines.append("-" * 48)
            for test in tests:
                is_pass = bool(test.get("pass"))
                marker = "PASS" if is_pass else "FAIL"
                name = test.get("name", "Unnamed test")
                detail = test.get("detail", "")
                lines.append(f"  [{marker}] {name}")
                if detail:
                    lines.append(f"          → {detail}")
            lines.append("")

        score_pct = int((grand_passed / grand_total) * 100) if grand_total else 0
        lines += [
            "=" * 50,
            f"TOTAL: {grand_passed}/{grand_total} tests passed ({score_pct}%)",
            "=" * 50,
        ]

        test_results.setPlainText("\n".join(lines))
        logger.info(
            "Frontend tests finished for %s: %s/%s passed (%s%%)",
            page_url,
            grand_passed,
            grand_total,
            score_pct,
        )

    def update_e2e_results(result, target_browser=None):
        nonlocal e2e_in_progress
        e2e_in_progress = False

        if not isinstance(result, dict):
            logger.error("E2E tree result is invalid: %r", result)
            test_results.append("\n[E2E] Could not run E2E tree tests.\n")
            if e2e_mode_checkbox.isChecked():
                e2e_mode_checkbox.setChecked(False)
            return

        def render_tree(node, indent="", is_last=True):
            lines = []
            branch = "└─" if is_last else "├─"
            status = node.get("status", "?")
            icon = {"pass": "\u2713", "fail": "\u2717", "skip": "\u25CB"}.get(status, "?")
            label = node.get("label", "")
            detail = node.get("detail", "")
            suffix = f" \u2192 {detail}" if detail and node.get("type") != "group" else ""
            if node.get("type") == "group" and detail:
                suffix = f" ({detail})"

            lines.append(f"{indent}{branch}[{icon}] {label}{suffix}")

            children = node.get("children", [])
            child_indent = indent + ("   " if is_last else "\u2502  ")
            for ci, child in enumerate(children):
                child_is_last = (ci == len(children) - 1)
                lines.extend(render_tree(child, child_indent, child_is_last))
            return lines

        active = target_browser if target_browser else current_browser()
        url_str = active.url().toString() if active else ""
        root_label = result.get("label", url_str)

        # Count totals
        def count_nodes(node):
            if node.get("type") == "group":
                p, f, s = 0, 0, 0
                for c in node.get("children", []):
                    cp, cf, cs = count_nodes(c)
                    p += cp; f += cf; s += cs
                return p, f, s
            st = node.get("status", "")
            if st == "pass": return 1, 0, 0
            if st == "skip": return 0, 0, 1
            return 0, 1, 0

        passed, failed, skipped = count_nodes(result)
        total = passed + failed

        lines = [
            "",
            "\u2550" * 50,
            f"E2E TEST TREE \u2014 \"{root_label}\"",
            "\u2550" * 50,
        ]

        for ci, child in enumerate(result.get("children", [])):
            child_is_last = (ci == len(result.get("children", [])) - 1)
            lines.extend(render_tree(child, "", child_is_last))

        pct = int((passed / total) * 100) if total else 0
        lines += [
            "",
            "\u2550" * 50,
            f"SCORE: {passed}/{total} passed ({pct}%)" + (f" | {skipped} skipped" if skipped else ""),
            "\u2550" * 50,
        ]

        test_results.setPlainText("\n".join(lines))
        logger.info("E2E tree tests finished: %d/%d passed (%d%%)", passed, total, pct)
        if e2e_mode_checkbox.isChecked():
            e2e_mode_checkbox.setChecked(False)
        test_status.setText(f"E2E: {passed}/{total} passed ({pct}%)")
        test_status.setStyleSheet("color: #0a7d33;" if failed == 0 else "color: #9b1c1c;")

    def run_frontend_tests() -> None:
        if not dev_mode_checkbox.isChecked():
            return
        active = current_browser()
        if not active:
            return
        current_url = active.url().toString()
        logger.info("Running frontend tests on: %s", current_url)
        test_results.setPlainText("Running frontend tests...")
        active.page().runJavaScript(
            FRONTEND_TEST_SCRIPT,
            0,
            lambda result, b=active: update_test_results(result, b),
        )

    def run_e2e_after_tree(tree_result, target_browser):
        nonlocal e2e_in_progress

        if not isinstance(tree_result, dict):
            logger.error("E2E tree builder returned invalid result: %r", tree_result)
            e2e_in_progress = False
            test_results.append("\n[E2E] Tree builder failed — returned: %s\n" % repr(tree_result)[:200])
            return

        if tree_result.get("label", "").startswith("ERROR:"):
            logger.error("E2E tree builder JS error: %s", tree_result.get("label"))
            e2e_in_progress = False
            test_results.append("\n[E2E] JS Error: %s\n" % tree_result.get("label"))
            return

        logger.info("E2E tree built; executing tests")
        execution_script = E2E_TREE_EXECUTOR.replace(
            "__TREE_JSON__", json.dumps(tree_result)
        )
        target_browser.page().runJavaScript(
            execution_script,
            0,
            lambda result, b=target_browser: update_e2e_results(result, b),
        )

    def run_e2e_tests() -> None:
        nonlocal e2e_in_progress
        if not dev_mode_checkbox.isChecked():
            return
        if e2e_in_progress:
            logger.info("Skipping E2E run: previous run still in progress")
            return

        active = current_browser()
        if not active:
            return

        e2e_in_progress = True
        current_url = active.url().toString()
        logger.info("Building E2E test tree for: %s", current_url)
        if not test_results.toPlainText().strip():
            test_results.setPlainText("Building E2E test tree...")
        else:
            test_results.append("\nBuilding E2E test tree...")

        active.page().runJavaScript(
            E2E_TREE_BUILDER,
            0,
            lambda result, b=active: run_e2e_after_tree(result, b),
        )

    def update_dfs_explore_results(result, target_browser=None):
        if not isinstance(result, dict):
            test_results.append("\n[DFS] Could not run DFS explorer.\n")
            logger.error("DFS explorer result invalid: %r", result)
            return

        records = result.get("records", [])
        passed = 0
        failed = 0
        for rec in records:
            if rec.get("pass"):
                passed += 1
            else:
                failed += 1

        lines = [
            "",
            "#" * 60,
            "DFS AUTO-EXPLORATION REPORT",
            "#" * 60,
            f"URL: {result.get('url', '')}",
            f"Title: {result.get('title', '')}",
            f"Nodes visited: {result.get('nodesVisited', 0)}",
            f"Max depth: {result.get('maxDepth', 0)}",
            f"Actions tried: {result.get('actionsTried', 0)}",
            f"Actions succeeded: {result.get('actionsSucceeded', 0)}",
            f"Record outcomes: {passed} pass / {failed} fail",
            "-" * 60,
        ]

        show_limit = 120
        for idx, rec in enumerate(records[:show_limit], start=1):
            marker = "PASS" if rec.get("pass") else "FAIL"
            lines.append(
                f"[{idx:03d}] [{marker}] d={rec.get('depth', 0)} {rec.get('tag', '')}/{rec.get('type', '')} "
                f"{rec.get('action', '')} @ {rec.get('selector', '')} -> {rec.get('detail', '')}"
            )

        if len(records) > show_limit:
            lines.append(f"... truncated {len(records) - show_limit} additional record(s)")

        lines.append("#" * 60)
        test_results.setPlainText("\n".join(lines))
        logger.info(
            "DFS auto-explore finished for %s: nodes=%s actions=%s ok=%s",
            result.get("url", ""),
            result.get("nodesVisited", 0),
            result.get("actionsTried", 0),
            result.get("actionsSucceeded", 0),
        )

    def run_dfs_auto_explore() -> None:
        active = current_browser()
        if not active:
            return
        logger.info("Starting DFS auto-explore on: %s", active.url().toString())
        test_results.setPlainText("Running DFS auto-exploration...")
        active.page().runJavaScript(
            DFS_AUTO_EXPLORE_SCRIPT,
            0,
            lambda result, b=active: update_dfs_explore_results(result, b),
        )

    def on_dev_mode_toggled(enabled: bool) -> None:
        dev_section.setVisible(enabled)
        if not enabled:
            testing_mode_checkbox.setChecked(False)
            e2e_mode_checkbox.setChecked(False)

    def on_testing_mode_toggled(enabled: bool) -> None:
        if not dev_mode_checkbox.isChecked():
            testing_mode_checkbox.setChecked(False)
            return
        if enabled:
            test_status.setText("Testing mode: ON (auto tests on each page load)")
            test_status.setStyleSheet("color: #0a7d33;")
            logger.info("Frontend testing mode enabled")
            run_frontend_tests()
            if e2e_mode_checkbox.isChecked():
                run_e2e_tests()
        else:
            test_status.setText("Testing mode: OFF")
            test_status.setStyleSheet("color: #555;")
            logger.info("Frontend testing mode disabled")

    def on_e2e_mode_toggled(enabled: bool) -> None:
        if enabled:
            logger.info("Playwright-style E2E mode enabled")
            test_status.setText("Testing mode: ON, E2E: armed (one-shot)")
            test_status.setStyleSheet("color: #0a7d33;")
            if testing_mode_checkbox.isChecked():
                run_e2e_tests()
        else:
            logger.info("Playwright-style E2E mode disabled")

    def on_load_finished(success: bool) -> None:
        active = current_browser()
        update_navigation_buttons()
        url_str = active.url().toString() if active else ""
        if not success:
            logger.error("Page load failed: %s", url_str)
            _dlog(logging.ERROR, "PAGE",
                  "LOAD FAILED url=%s — check browser_diagnostics.log for JS errors, "
                  "SSL issues, or network failures", url_str)
            test_results.setPlainText(
                "Page load failed. Check browser_diagnostics.log for details."
            )
            return

        logger.info("Page load success: %s", url_str)
        _dlog(logging.INFO, "PAGE", "LOAD SUCCESS url=%s", url_str)

        if dev_mode_checkbox.isChecked() and testing_mode_checkbox.isChecked():
            run_frontend_tests()
            if e2e_mode_checkbox.isChecked():
                run_e2e_tests()

    def add_new_tab() -> None:
        logger.info("Action: new tab requested by user")
        create_browser_tab("about:blank")
        address.clear()
        address.setFocus()

    def close_tab(index: int) -> None:
        nonlocal inspected_browser
        if browser_tabs.count() == 1:
            logger.info("Action: last tab closed, shutting down browser [index=%d]", index)
            window.close()
            return
        widget = browser_tabs.widget(index)
        tab_url = widget.url().toString() if isinstance(widget, QWebEngineView) else "unknown"
        logger.info("Action: tab closed [index=%d] url=%s", index, tab_url)
        browser_tabs.removeTab(index)
        if widget is not None:
            if inspected_browser is widget:
                try:
                    widget.page().setDevToolsPage(None)
                except Exception:
                    pass
                inspected_browser = None
            page = widget.page()
            if page is not None:
                page.deleteLater()
            widget.deleteLater()

        if browser_tabs.count() > 0 and devtools_view is not None:
            active = current_browser()
            if active is not None:
                attach_inspector_to(active)

    def cleanup_webengine() -> None:
        nonlocal devtools_view, devtools_page, inspected_browser
        if devtools_view is not None:
            try:
                devtools_view.close()
                devtools_view.deleteLater()
            except Exception:
                pass
            devtools_view = None
            devtools_page = None
            inspected_browser = None

        logger.info("Browser shutting down, cleaning up %d tab(s)", browser_tabs.count())
        for idx in range(browser_tabs.count() - 1, -1, -1):
            widget = browser_tabs.widget(idx)
            browser_tabs.removeTab(idx)
            if isinstance(widget, QWebEngineView):
                page = widget.page()
                if page is not None:
                    page.deleteLater()
            if widget is not None:
                widget.deleteLater()

    def on_tab_changed(index: int) -> None:
        widget = browser_tabs.widget(index)
        if isinstance(widget, QWebEngineView):
            address.setText(widget.url().toString())
            logger.info("Action: tab switched [index=%d] url=%s", index, widget.url().toString())
            if devtools_view is not None:
                attach_inspector_to(widget)
        update_navigation_buttons()

    for startup_url in startup_urls:
        create_browser_tab(startup_url)

    # Keep focus on the first tab by default for deterministic manual testing.
    if browser_tabs.count() > 1:
        browser_tabs.setCurrentIndex(0)

    update_navigation_buttons()

    browser_tabs.currentChanged.connect(on_tab_changed)
    browser_tabs.tabCloseRequested.connect(close_tab)
    go_btn.clicked.connect(navigate)
    address.returnPressed.connect(navigate)
    back_btn.clicked.connect(lambda: (logger.info("Action: back"), current_browser().back()) if current_browser() else None)
    forward_btn.clicked.connect(lambda: (logger.info("Action: forward"), current_browser().forward()) if current_browser() else None)
    reload_btn.clicked.connect(lambda: (logger.info("Action: reload url=%s", current_browser().url().toString()), current_browser().reload()) if current_browser() else None)
    new_tab_btn.clicked.connect(add_new_tab)
    inspect_btn.clicked.connect(open_inspector)
    source_btn.clicked.connect(open_view_source_with_insights)
    dfs_explore_btn.clicked.connect(run_dfs_auto_explore)
    run_tests_btn.clicked.connect(run_frontend_tests)
    run_e2e_btn.clicked.connect(run_e2e_tests)
    run_dfs_btn.clicked.connect(run_dfs_auto_explore)
    dev_mode_checkbox.toggled.connect(on_dev_mode_toggled)
    testing_mode_checkbox.toggled.connect(on_testing_mode_toggled)
    e2e_mode_checkbox.toggled.connect(on_e2e_mode_toggled)
    app.aboutToQuit.connect(cleanup_webengine)

    layout.addLayout(controls)

    content_splitter = QSplitter()
    content_splitter.addWidget(task_panel)
    content_splitter.addWidget(browser_tabs)
    content_splitter.setStretchFactor(0, 0)
    content_splitter.setStretchFactor(1, 1)
    content_splitter.setSizes([300, 900])

    layout.addWidget(content_splitter)

    window.setCentralWidget(central)
    window.show()
    sys.exit(app.exec())


if __name__ == "__main__":
    main()
