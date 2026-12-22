/**
 * Vaani Commercial SaaS — Unified Public & Shell Interactions
 * Clean, zero-dependency vanilla JS for theme persistence, mobile nav drawer,
 * interactive hero workspace tabs, industry switcher, AI bot preview, download
 * hub switcher, copy buttons, password toggles, and AJAX demo booking form.
 */
(function () {
  "use strict";

  document.addEventListener("DOMContentLoaded", function () {
    initTheme();
    initMobileDrawer();
    initHeroTabs();
    initIndustryTabs();
    initAiPreview();
    initDownloadHub();
    initCopyButtons();
    initPasswordToggles();
    initDemoForm();
  });

  function initTheme() {
    var btn = document.getElementById("theme-toggle-btn");
    var html = document.documentElement;
    var meta = document.querySelector('meta[name="color-scheme"]');

    function apply(theme, save) {
      html.setAttribute("data-theme", theme);
      html.classList.toggle("theme-dark", theme === "dark");
      html.classList.toggle("theme-light", theme === "light");
      if (meta) meta.content = theme;
      if (btn) {
        var nextLabel = theme === "dark" ? "Switch to light mode" : "Switch to dark mode";
        btn.setAttribute("aria-label", nextLabel);
        btn.setAttribute("title", nextLabel);
      }
      if (save) {
        try {
          localStorage.setItem("vaani-theme", theme);
        } catch (e) {}
      }
    }

    var saved = null;
    try {
      saved = localStorage.getItem("vaani-theme");
    } catch (e) {}
    apply(saved === "dark" ? "dark" : "light", false);

    if (btn) {
      btn.addEventListener("click", function () {
        apply(html.getAttribute("data-theme") === "dark" ? "light" : "dark", true);
      });
    }
  }

  function initMobileDrawer() {
    var toggle = document.getElementById("mobile-toggle");
    var drawer = document.getElementById("mobile-menu");
    if (!toggle || !drawer) return;

    function setOpen(open) {
      drawer.hidden = !open;
      toggle.setAttribute("aria-expanded", open ? "true" : "false");
      toggle.setAttribute("aria-label", open ? "Close menu" : "Open menu");
    }

    toggle.addEventListener("click", function () {
      setOpen(drawer.hidden);
    });

    drawer.querySelectorAll("a").forEach(function (link) {
      link.addEventListener("click", function () {
        setOpen(false);
      });
    });

    document.addEventListener("keydown", function (e) {
      if (e.key === "Escape" && !drawer.hidden) {
        setOpen(false);
        toggle.focus();
      }
    });
  }

  function initHeroTabs() {
    var tabs = document.querySelectorAll('[data-wf-tab]');
    if (!tabs.length) return;

    tabs.forEach(function (tab) {
      tab.addEventListener("click", function () {
        var target = tab.getAttribute("data-wf-tab");
        tabs.forEach(function (t) {
          t.setAttribute("aria-selected", t === tab ? "true" : "false");
        });
        document.querySelectorAll('[data-wf-panel]').forEach(function (panel) {
          panel.hidden = panel.getAttribute("data-wf-panel") !== target;
        });
      });
    });
  }

  function initIndustryTabs() {
    var tabs = document.querySelectorAll('[data-industry-tab]');
    if (!tabs.length) return;

    tabs.forEach(function (tab) {
      tab.addEventListener("click", function () {
        var target = tab.getAttribute("data-industry-tab");
        tabs.forEach(function (t) {
          t.setAttribute("aria-selected", t === tab ? "true" : "false");
        });
        document.querySelectorAll('[data-industry-panel]').forEach(function (panel) {
          panel.hidden = panel.getAttribute("data-industry-panel") !== target;
        });
      });
    });
  }

  function initAiPreview() {
    var presets = {
      excel_calls: {
        prompt: "Export all interested leads from this week with call duration over 2 minutes to Excel.",
        reply: "Found 48 qualified leads across 6 callers. Generated signed workbook interested_leads_weekly.xlsx with phone numbers, AI scores (78–96), and last call notes.",
        meta: ["48 rows matched", "Signed .xlsx ready", "RBAC scoped to workspace"]
      },
      hindi_voice: {
        prompt: "Aaj kitne employees ne PC ya mobile se shift start ki aur kisne follow-up miss kiya?",
        reply: "21 of 24 active employees checked in today (14 via Android Caller App, 7 via Windows Desktop Tracker). 3 overdue callbacks flagged for immediate reassignment.",
        meta: ["Hindi / Hinglish voice", "Live attendance sync", "3 follow-ups flagged"]
      },
      payroll_sheet: {
        prompt: "Generate March 2026 3-sheet payment attendance Excel for accounts team.",
        reply: "Compiled Payment Summary (live SUM & Est. Net Pay formulas), color-coded Monthly Matrix, and Daily Audit Records combining mobile and desktop shifts.",
        meta: ["3 Excel sheets", "Midnight auto-checkout verified", "Accountant ready"]
      }
    };

    var btns = document.querySelectorAll("[data-ai-preset]");
    var promptEl = document.getElementById("ai-preview-prompt");
    var replyEl = document.getElementById("ai-preview-reply");
    var metaEl = document.getElementById("ai-preview-meta");
    if (!btns.length || !promptEl || !replyEl) return;

    btns.forEach(function (btn) {
      btn.addEventListener("click", function () {
        var key = btn.getAttribute("data-ai-preset");
        var data = presets[key];
        if (!data) return;
        btns.forEach(function (b) { b.classList.toggle("is-active", b === btn); });
        promptEl.textContent = data.prompt;
        replyEl.textContent = data.reply;
        if (metaEl) {
          metaEl.innerHTML = data.meta.map(function (m) {
            return "<span>&middot; " + m + "</span>";
          }).join(" ");
        }
      });
    });
  }

  function initDownloadHub() {
    var hub = document.getElementById("download-hub");
    if (!hub) return;
    var grid = hub.querySelector("[data-dl-grid]");
    var buttons = hub.querySelectorAll("[data-switch-platform]");
    var statusText = document.getElementById("dl-detect-status");

    function selectPlatform(platform) {
      buttons.forEach(function (b) {
        var active = b.getAttribute("data-switch-platform") === platform;
        b.setAttribute("aria-pressed", active ? "true" : "false");
      });
      if (!grid) return;
      var cards = Array.from(grid.querySelectorAll("[data-platform-card]"));
      cards.forEach(function (card) {
        var isPrimary = card.getAttribute("data-platform-card") === platform;
        card.classList.toggle("vn-dl-card--primary", isPrimary);
        var badge = card.querySelector("[data-rec-badge]");
        if (badge) badge.hidden = !isPrimary;
        var cta = card.querySelector("[data-dl-cta]");
        if (cta) {
          cta.classList.toggle("vn-btn-primary", isPrimary);
          cta.classList.toggle("vn-btn-dark", !isPrimary);
        }
      });
      var primaryCard = grid.querySelector('[data-platform-card="' + platform + '"]');
      if (primaryCard && grid.firstElementChild !== primaryCard) {
        grid.insertBefore(primaryCard, grid.firstElementChild);
      }
      if (statusText) {
        statusText.innerHTML =
          "Showing <strong>" +
          (platform === "mobile" ? "Android Caller App" : "Windows Desktop Tracker") +
          "</strong> first";
      }
    }

    buttons.forEach(function (btn) {
      btn.addEventListener("click", function () {
        selectPlatform(btn.getAttribute("data-switch-platform"));
      });
    });
  }

  function initCopyButtons() {
    document.querySelectorAll("[data-copy-text]").forEach(function (btn) {
      btn.addEventListener("click", function () {
        var text = btn.getAttribute("data-copy-text") || "";
        var orig = btn.getAttribute("data-copy-label") || btn.textContent;
        if (!navigator.clipboard) return;
        navigator.clipboard.writeText(text).then(function () {
          btn.textContent = "Copied";
          setTimeout(function () { btn.textContent = orig; }, 1800);
        });
      });
    });
  }

  function initPasswordToggles() {
    document.querySelectorAll("[data-pwd-toggle]").forEach(function (btn) {
      btn.addEventListener("click", function () {
        var id = btn.getAttribute("data-pwd-toggle");
        var input = document.getElementById(id);
        if (!input) return;
        var reveal = input.type === "password";
        input.type = reveal ? "text" : "password";
        btn.setAttribute("aria-pressed", reveal ? "true" : "false");
        btn.setAttribute("aria-label", reveal ? "Hide password" : "Show password");
        var eye = btn.querySelector(".vn-eye-open");
        var eyeOff = btn.querySelector(".vn-eye-closed");
        if (eye) eye.hidden = reveal;
        if (eyeOff) eyeOff.hidden = !reveal;
      });
    });
  }

  function initDemoForm() {
    var form = document.getElementById("demo-form");
    if (!form) return;
    var alertBox = document.getElementById("demo-form-alert");
    var submitBtn = document.getElementById("demo-submit-btn");

    form.addEventListener("submit", function (e) {
      e.preventDefault();
      if (!form.checkValidity()) {
        var firstInvalid = form.querySelector(":invalid");
        if (firstInvalid) firstInvalid.focus();
        form.reportValidity();
        return;
      }

      if (alertBox) {
        alertBox.hidden = true;
        alertBox.className = "vn-alert";
      }
      if (submitBtn) {
        submitBtn.disabled = true;
        submitBtn.textContent = "Submitting request...";
      }

      var csrf = form.querySelector('input[name="csrfmiddlewaretoken"]');
      var payload = new FormData(form);
      fetch(form.action, {
        method: "POST",
        body: payload,
        headers: csrf ? { "X-CSRFToken": csrf.value, "X-Requested-With": "XMLHttpRequest" } : {},
        credentials: "same-origin"
      })
        .then(function (resp) {
          return resp.json().then(function (data) {
            return { ok: resp.ok, data: data };
          });
        })
        .then(function (res) {
          if (alertBox) {
            alertBox.hidden = false;
            alertBox.className = res.ok && res.data.success ? "vn-alert vn-alert-success" : "vn-alert vn-alert-error";
            alertBox.textContent = res.data.message || (res.ok ? "Demo request received. Our team will reach out shortly." : "Please check your details and try again.");
          }
          if (res.ok && res.data.success) {
            form.reset();
          }
        })
        .catch(function () {
          if (alertBox) {
            alertBox.hidden = false;
            alertBox.className = "vn-alert vn-alert-error";
            alertBox.textContent = "Network error while submitting your request. Please try again.";
          }
        })
        .finally(function () {
          if (submitBtn) {
            submitBtn.disabled = false;
            submitBtn.textContent = "Request Guided Demo";
          }
        });
    });
  }
})();
