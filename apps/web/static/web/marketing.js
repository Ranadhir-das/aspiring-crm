/**
 * Vaani SaaS Marketing Interactive Scripts
 * Handles Theme Sync, Mobile Menu, Custom Accessible Video Player with Rock-Solid Play/Pause,
 * Hero Quick-Tour Trigger, Showcase Tabs, FAQ Accordion, and AJAX Demo Booking Form.
 */

(function () {
  "use strict";

  document.addEventListener("DOMContentLoaded", initMarketing);

  function initMarketing() {
    initTheme();
    initMobileNav();
    initVideoPlayer();
    initHeroTourTrigger();
    initHeroHeadlineAnimation();
    initHeroOutcomeTags();
    initHeroParallax();
    initTickerControl();
    initPersonaSwitcher();
    initRoiCalculator();
    initIntegrationsFilter();
    initAppModuleNav();
    initDownloadHub();
    initAiBotPreview();
    initMarqueePause();
    initScrollReveal();
    initStickyPhoneStory();
    initPointsCounter();
    initPipelineProgress();
    initLiveTimers();
    initShowcaseTabs();
    initFaqAccordion();
    initDemoForm();
    initSmoothScroll();
  }

  /* ========================================================================
     1. THEME SWITCHER (Modern Web Guidance: meta color-scheme + cross-tab sync)
     ======================================================================== */
  function initTheme() {
    var themeBtn = document.getElementById("theme-toggle-btn");
    var themeLabel = document.getElementById("theme-toggle-label");
    var mobileBarThemeBtn = document.getElementById("mobile-bar-theme-toggle-btn");
    var mobileThemeBtn = document.getElementById("mobile-theme-toggle-btn");
    var html = document.documentElement;
    var metaColorScheme = document.querySelector('meta[name="color-scheme"]');

    function getPreferredTheme() {
      try {
        var saved = localStorage.getItem("vaani-theme") || localStorage.getItem("aspiring-crm-theme") || localStorage.getItem("theme");
        if (saved === "dark" || saved === "light") return saved;
      } catch (e) {}
      return "light";
    }

    function applyTheme(theme, persist) {
      html.setAttribute("data-theme", theme);
      html.classList.toggle("theme-light", theme === "light");
      html.classList.toggle("theme-dark", theme === "dark");
      document.body.classList.toggle("theme-light", theme === "light");
      document.body.classList.toggle("theme-dark", theme === "dark");
      if (metaColorScheme) {
        metaColorScheme.content = theme;
      }
      if (persist !== false) {
        try {
          localStorage.setItem("vaani-theme", theme);
          localStorage.setItem("aspiring-crm-theme", theme);
          localStorage.setItem("theme", theme);
        } catch (e) {}
      }
      updateThemeIcons(theme);
    }

    function updateThemeIcons(theme) {
      var title = theme === "light" ? "Switch to dark mode" : "Switch to light mode";
      if (themeBtn) {
        themeBtn.setAttribute("data-theme-state", theme);
        themeBtn.setAttribute("title", title);
        themeBtn.setAttribute("aria-label", title);
      }
      if (themeLabel) {
        themeLabel.textContent = theme === "light" ? "Dark" : "Light";
      }
      if (mobileBarThemeBtn) {
        mobileBarThemeBtn.setAttribute("data-theme-state", theme);
        mobileBarThemeBtn.setAttribute("title", title);
        mobileBarThemeBtn.setAttribute("aria-label", title);
      }
      if (mobileThemeBtn) {
        mobileThemeBtn.textContent = theme === "light" ? "🌙 Switch to Dark Mode" : "☀️ Switch to Light Mode";
      }
    }

    var currentTheme = getPreferredTheme();
    applyTheme(currentTheme, false);

    function toggleTheme() {
      var newTheme = html.getAttribute("data-theme") === "dark" ? "light" : "dark";
      applyTheme(newTheme, true);
    }

    if (themeBtn) themeBtn.addEventListener("click", toggleTheme);
    if (mobileBarThemeBtn) mobileBarThemeBtn.addEventListener("click", toggleTheme);
    if (mobileThemeBtn) mobileThemeBtn.addEventListener("click", toggleTheme);

    // Sync across tabs when storage changes
    window.addEventListener("storage", function (e) {
      if ((e.key === "vaani-theme" || e.key === "aspiring-crm-theme" || e.key === "theme") && (e.newValue === "light" || e.newValue === "dark")) {
        applyTheme(e.newValue, false);
      }
    });
  }

  /* ========================================================================
     2. STICKY HEADER ELEVATION, INDUSTRIES DROPDOWN & MOBILE NAVIGATION
     ======================================================================== */
  function initMobileNav() {
    var header = document.getElementById("site-header") || document.querySelector(".tc-header");
    if (header) {
      var updateScrollState = function () {
        header.classList.toggle("is-scrolled", window.scrollY > 12);
      };
      updateScrollState();
      window.addEventListener("scroll", updateScrollState, { passive: true });
    }

    // Industries click / keyboard toggle (in addition to desktop hover)
    var dropdownGroup = document.getElementById("nav-industries-group");
    var dropdownTrigger = document.getElementById("nav-industries-trigger");
    if (dropdownGroup && dropdownTrigger) {
      var setDropdownOpen = function (open) {
        dropdownGroup.classList.toggle("is-open", open);
        dropdownTrigger.setAttribute("aria-expanded", open ? "true" : "false");
      };

      dropdownTrigger.addEventListener("click", function (e) {
        e.preventDefault();
        e.stopPropagation();
        setDropdownOpen(!dropdownGroup.classList.contains("is-open"));
      });

      dropdownGroup.querySelectorAll("a").forEach(function (item) {
        item.addEventListener("click", function () {
          setDropdownOpen(false);
        });
      });

      document.addEventListener("click", function (e) {
        if (!dropdownGroup.contains(e.target)) {
          setDropdownOpen(false);
        }
      });

      document.addEventListener("keydown", function (e) {
        if (e.key === "Escape") {
          setDropdownOpen(false);
        }
      });
    }

    // Mobile drawer toggle
    var toggleBtn = document.getElementById("mobile-toggle");
    var menu = document.getElementById("mobile-menu");
    if (!toggleBtn || !menu) return;

    var setMenuOpen = function (open) {
      menu.classList.toggle("open", open);
      toggleBtn.setAttribute("aria-expanded", open ? "true" : "false");
      toggleBtn.setAttribute("aria-label", open ? "Close menu" : "Open menu");
    };

    toggleBtn.addEventListener("click", function () {
      setMenuOpen(!menu.classList.contains("open"));
    });

    menu.querySelectorAll("a").forEach(function (link) {
      link.addEventListener("click", function () {
        setMenuOpen(false);
      });
    });

    document.addEventListener("keydown", function (e) {
      if (e.key === "Escape" && menu.classList.contains("open")) {
        setMenuOpen(false);
      }
    });
  }

  /* ========================================================================
     3. PRODUCT VIDEO PLAYER (39-second Intro Video — Autoplay Enabled)
     Robust Event-Driven Play / Pause with Single Source of Truth
     ======================================================================== */
  function initVideoPlayer() {
    var wrapper = document.getElementById("video-wrapper");
    var video = document.getElementById("vaani-video");
    var overlay = document.getElementById("video-overlay");
    var playOverlayBtn = document.getElementById("video-play-overlay-btn");
    var playBtn = document.getElementById("v-play-btn");
    var muteBtn = document.getElementById("v-mute-btn");
    var unmutePill = document.getElementById("v-unmute-pill");
    var progressContainer = document.getElementById("v-progress-container");
    var progressBar = document.getElementById("v-progress-bar");
    var timeDisplay = document.getElementById("v-time-display");
    var fullscreenBtn = document.getElementById("v-fullscreen-btn");

    if (!video || !wrapper) return;

    var playIconSvg = '<svg viewBox="0 0 24 24" width="20" height="20" fill="currentColor"><polygon points="6 3 20 12 6 21 6 3"></polygon></svg>';
    var pauseIconSvg = '<svg viewBox="0 0 24 24" width="20" height="20" fill="currentColor"><rect x="6" y="4" width="4" height="16"></rect><rect x="14" y="4" width="4" height="16"></rect></svg>';

    function formatTime(seconds) {
      var s = Math.floor(seconds || 0);
      var m = Math.floor(s / 60);
      s = s % 60;
      return (m < 10 ? "0" + m : m) + ":" + (s < 10 ? "0" + s : s);
    }

    function attemptAutoplay() {
      video.muted = true;
      updateMuteIcon();
      var p = video.play();
      if (p !== undefined) {
        p.then(function () {
          if (overlay) overlay.classList.add("hidden");
        }).catch(function () {
          // If browser blocks autoplay until interaction, keep overlay visible
          if (overlay) overlay.classList.remove("hidden");
        });
      }
    }

    // Toggle Play/Pause smoothly without double-triggers
    function togglePlay(e) {
      if (e) {
        e.preventDefault();
        e.stopPropagation();
      }
      if (video.paused || video.ended) {
        var p = video.play();
        if (p !== undefined) {
          p.catch(function (err) {
            console.warn("Video playback was interrupted or prevented:", err);
          });
        }
      } else {
        video.pause();
      }
    }

    // Single source of truth: Listen directly to HTML5 video state changes
    video.addEventListener("play", function () {
      if (overlay) overlay.classList.add("hidden");
      if (playBtn) {
        playBtn.innerHTML = pauseIconSvg;
        playBtn.setAttribute("aria-label", "Pause video");
      }
    });

    video.addEventListener("pause", function () {
      if (overlay) overlay.classList.remove("hidden");
      if (playBtn) {
        playBtn.innerHTML = playIconSvg;
        playBtn.setAttribute("aria-label", "Play video");
      }
    });

    video.addEventListener("ended", function () {
      if (video.loop) return;
      if (overlay) overlay.classList.remove("hidden");
      if (playBtn) {
        playBtn.innerHTML = playIconSvg;
        playBtn.setAttribute("aria-label", "Replay video");
      }
    });

    // Clicking anywhere on the video element itself toggles play/pause
    video.addEventListener("click", togglePlay);

    // Clicking on the overlay toggles play/pause
    if (overlay) {
      overlay.addEventListener("click", togglePlay);
    }
    if (playOverlayBtn) {
      playOverlayBtn.addEventListener("click", function (e) {
        e.stopPropagation();
        togglePlay(e);
      });
    }

    // Controls bar play/pause button
    if (playBtn) {
      playBtn.addEventListener("click", function (e) {
        e.stopPropagation();
        togglePlay(e);
      });
    }

    // Mute / Unmute
    function toggleMute(e) {
      if (e) {
        e.preventDefault();
        e.stopPropagation();
      }
      video.muted = !video.muted;
      updateMuteIcon();
      if (!video.muted && video.paused) {
        video.play().catch(function () {});
      }
    }

    function updateMuteIcon() {
      if (unmutePill) {
        unmutePill.classList.toggle("hidden", !video.muted);
      }
      if (!muteBtn) return;
      if (video.muted) {
        muteBtn.innerHTML = '<svg viewBox="0 0 24 24" width="18" height="18" fill="currentColor"><path d="M16.5 12c0-1.77-1.02-3.29-2.5-4.03v2.21l2.45 2.45c.03-.2.05-.41.05-.63zm2.5 0c0 .94-.2 1.82-.54 2.64l1.51 1.51C20.63 14.91 21 13.5 21 12c0-4.28-2.99-7.86-7-8.77v2.06c2.89.86 5 3.54 5 6.71zM4.27 3L3 4.27 7.73 9H3v6h4l5 5v-6.73l4.25 4.25c-.67.52-1.42.93-2.25 1.18v2.06c1.38-.31 2.63-.95 3.69-1.81L19.73 21 21 19.73l-9-9L4.27 3zM12 4L9.91 6.09 12 8.18V4z"></path></svg>';
        muteBtn.setAttribute("aria-label", "Unmute audio");
      } else {
        muteBtn.innerHTML = '<svg viewBox="0 0 24 24" width="18" height="18" fill="currentColor"><path d="M3 9v6h4l5 5V4L7 9H3zm13.5 3c0-1.77-1.02-3.29-2.5-4.03v8.05c1.48-.73 2.5-2.25 2.5-4.02zM14 3.23v2.06c2.89.86 5 3.54 5 6.71s-2.11 5.85-5 6.71v2.06c4.01-.91 7-4.49 7-8.77s-2.99-7.86-7-8.77z"></path></svg>';
        muteBtn.setAttribute("aria-label", "Mute audio");
      }
    }

    if (muteBtn) muteBtn.addEventListener("click", toggleMute);
    if (unmutePill) {
      unmutePill.addEventListener("click", function (e) {
        e.preventDefault();
        e.stopPropagation();
        video.muted = false;
        updateMuteIcon();
        if (video.paused) video.play().catch(function () {});
      });
    }

    // Defer autoplay until the video section approaches the viewport so the 9.5 MB MP4
    // never competes with Hero LCP loading on initial page paint.
    if ("IntersectionObserver" in window) {
      var vidObserver = new IntersectionObserver(function (entries) {
        entries.forEach(function (entry) {
          if (entry.isIntersecting && video.paused) {
            attemptAutoplay();
          } else if (!entry.isIntersecting && !video.paused) {
            video.pause();
          }
        });
      }, { rootMargin: "150px 0px", threshold: 0.15 });
      vidObserver.observe(wrapper);
    } else {
      attemptAutoplay();
    }

    // Progress bar & time display
    video.addEventListener("timeupdate", function () {
      if (video.duration) {
        var pct = (video.currentTime / video.duration) * 100;
        if (progressBar) progressBar.style.width = pct + "%";
        if (timeDisplay) timeDisplay.textContent = formatTime(video.currentTime) + " / " + formatTime(video.duration);
      }
    });

    video.addEventListener("loadedmetadata", function () {
      if (timeDisplay) timeDisplay.textContent = "00:00 / " + formatTime(video.duration || 39);
    });

    // Scrubber click
    if (progressContainer) {
      progressContainer.addEventListener("click", function (e) {
        e.stopPropagation();
        var rect = progressContainer.getBoundingClientRect();
        var pos = (e.clientX - rect.left) / rect.width;
        if (video.duration) {
          video.currentTime = Math.max(0, Math.min(pos * video.duration, video.duration));
        }
      });
    }

    // Fullscreen toggle
    if (fullscreenBtn) {
      fullscreenBtn.addEventListener("click", function (e) {
        e.stopPropagation();
        if (!document.fullscreenElement) {
          if (wrapper.requestFullscreen) wrapper.requestFullscreen();
          else if (video.requestFullscreen) video.requestFullscreen();
          else if (video.webkitEnterFullscreen) video.webkitEnterFullscreen();
        } else {
          if (document.exitFullscreen) document.exitFullscreen();
        }
      });
    }

    // Keyboard navigation (Space, K, M, F)
    wrapper.addEventListener("keydown", function (e) {
      if (e.code === "Space" || e.key === "k" || e.key === "K") {
        e.preventDefault();
        togglePlay(e);
      } else if (e.key === "m" || e.key === "M") {
        e.preventDefault();
        toggleMute(e);
      } else if (e.key === "f" || e.key === "F") {
        e.preventDefault();
        if (fullscreenBtn) fullscreenBtn.click();
      }
    });
  }

  /* ========================================================================
     4. HERO QUICK-TOUR TRIGGER
     ======================================================================== */
  function initHeroTourTrigger() {
    var tourBtn = document.getElementById("hero-watch-tour-btn");
    var video = document.getElementById("vaani-video");
    var wrapper = document.getElementById("video-wrapper");

    if (!tourBtn || !video || !wrapper) return;

    tourBtn.addEventListener("click", function (e) {
      e.preventDefault();
      var pos = wrapper.getBoundingClientRect().top + window.pageYOffset - 90;
      window.scrollTo({ top: pos, behavior: "smooth" });

      setTimeout(function () {
        video.muted = false;
        var p = video.play();
        if (p !== undefined) {
          p.catch(function () {
            // If browser blocks unmuted play, fallback to muted
            video.muted = true;
            video.play();
          });
        }
      }, 500);
    });
  }

  /* ========================================================================
     5. PRODUCT SHOWCASE TABS (Accessible per Modern Web Guidance)
     ======================================================================== */
  function initShowcaseTabs() {
    var tabs = document.querySelectorAll(".showcase-tab");
    var panes = document.querySelectorAll(".showcase-pane");
    if (!tabs.length || !panes.length) return;

    tabs.forEach(function (tab, idx) {
      tab.addEventListener("click", function () {
        activateTab(tab);
      });

      tab.addEventListener("keydown", function (e) {
        var newIdx = idx;
        if (e.key === "ArrowRight") {
          newIdx = (idx + 1) % tabs.length;
        } else if (e.key === "ArrowLeft") {
          newIdx = (idx - 1 + tabs.length) % tabs.length;
        } else if (e.key === "Home") {
          newIdx = 0;
        } else if (e.key === "End") {
          newIdx = tabs.length - 1;
        } else {
          return;
        }
        e.preventDefault();
        tabs[newIdx].focus();
        activateTab(tabs[newIdx]);
      });
    });

    function activateTab(tab) {
      var targetId = tab.getAttribute("data-tab");
      tabs.forEach(function (t) {
        t.classList.remove("active");
        t.setAttribute("aria-selected", "false");
        t.setAttribute("tabindex", "-1");
      });
      panes.forEach(function (p) {
        p.classList.remove("active");
        p.setAttribute("hidden", "true");
      });

      tab.classList.add("active");
      tab.setAttribute("aria-selected", "true");
      tab.setAttribute("tabindex", "0");
      tab.scrollIntoView({ block: "nearest", inline: "nearest", behavior: "smooth" });

      var activePane = document.getElementById(targetId);
      if (activePane) {
        activePane.classList.add("active");
        activePane.removeAttribute("hidden");
      }
    }
  }

  /* ========================================================================
     6. FAQ ACCORDION
     ======================================================================== */
  function initFaqAccordion() {
    var items = document.querySelectorAll(".faq-item");
    if (!items.length) return;

    items.forEach(function (item) {
      var trigger = item.querySelector(".faq-trigger");
      if (!trigger) return;

      trigger.addEventListener("click", function () {
        var isActive = item.classList.contains("active");

        items.forEach(function (other) {
          if (other !== item) {
            other.classList.remove("active");
            var otherTrig = other.querySelector(".faq-trigger");
            if (otherTrig) otherTrig.setAttribute("aria-expanded", "false");
          }
        });

        if (isActive) {
          item.classList.remove("active");
          trigger.setAttribute("aria-expanded", "false");
        } else {
          item.classList.add("active");
          trigger.setAttribute("aria-expanded", "true");
        }
      });
    });
  }

  /* ========================================================================
     7. BOOK A DEMO FORM (AJAX + VALIDATION + CSRF + HONEYPOT)
     ======================================================================== */
  function initDemoForm() {
    var form = document.getElementById("demo-form");
    if (!form) return;

    var nameInput = document.getElementById("demo-name");
    var companyInput = document.getElementById("demo-company");
    var phoneInput = document.getElementById("demo-phone");
    var emailInput = document.getElementById("demo-email");
    var empSelect = document.getElementById("demo-employees");
    var msgInput = document.getElementById("demo-message");
    var submitBtn = document.getElementById("demo-submit-btn");
    var alertBox = document.getElementById("demo-form-alert");

    function showAlert(type, message) {
      if (!alertBox) return;
      alertBox.className = "form-status-alert " + type;
      alertBox.textContent = message;
      alertBox.style.display = "flex";
      alertBox.scrollIntoView({ behavior: "smooth", block: "nearest" });
    }

    function clearErrors() {
      if (alertBox) alertBox.style.display = "none";
      var errs = form.querySelectorAll(".field-error");
      errs.forEach(function (e) { e.classList.remove("visible"); });
      var inputs = form.querySelectorAll(".form-input, .form-select, .form-textarea");
      inputs.forEach(function (i) { i.classList.remove("error"); });
    }

    function showFieldError(inputId, message) {
      var input = document.getElementById(inputId);
      var errEl = document.getElementById(inputId + "-error");
      if (input) input.classList.add("error");
      if (errEl) {
        errEl.textContent = message;
        errEl.classList.add("visible");
      }
    }

    form.addEventListener("submit", function (e) {
      e.preventDefault();
      clearErrors();

      // Honeypot spam check
      var hp = form.querySelector("input[name='website_url']");
      if (hp && hp.value) {
        showAlert("success", "Thank you! Your demo request has been received. Our team will contact you shortly.");
        form.reset();
        return;
      }

      var isValid = true;
      var nameVal = (nameInput ? nameInput.value : "").trim();
      var companyVal = (companyInput ? companyInput.value : "").trim();
      var phoneVal = (phoneInput ? phoneInput.value : "").trim();
      var emailVal = (emailInput ? emailInput.value : "").trim();
      var empVal = empSelect ? empSelect.value : "";
      var msgVal = (msgInput ? msgInput.value : "").trim();

      if (!nameVal || nameVal.length < 2) {
        showFieldError("demo-name", "Please enter your full name.");
        isValid = false;
      }
      if (!companyVal || companyVal.length < 2) {
        showFieldError("demo-company", "Please enter your company or organization name.");
        isValid = false;
      }
      if (!phoneVal || phoneVal.replace(/[^0-9]/g, "").length < 8) {
        showFieldError("demo-phone", "Please provide a valid phone number (at least 8 digits).");
        isValid = false;
      }
      var emailRegex = /^[^\s@]+@[^\s@]+\.[^\s@]+$/;
      if (!emailVal || !emailRegex.test(emailVal)) {
        showFieldError("demo-email", "Please provide a valid corporate or work email address.");
        isValid = false;
      }
      if (!empVal) {
        showFieldError("demo-employees", "Please select your team or employee size.");
        isValid = false;
      }

      if (!isValid) {
        showAlert("error", "Please correct the highlighted fields above.");
        return;
      }

      if (submitBtn) {
        submitBtn.disabled = true;
        submitBtn.setAttribute("data-orig-text", submitBtn.innerHTML);
        submitBtn.innerHTML = '<span>⏳</span> Submitting Request...';
      }

      var csrfTokenEl = form.querySelector("input[name='csrfmiddlewaretoken']");
      var csrfToken = csrfTokenEl ? csrfTokenEl.value : "";

      var payload = {
        name: nameVal,
        company: companyVal,
        phone: phoneVal,
        email: emailVal,
        employees: empVal,
        message: msgVal,
      };

      fetch(form.action || "/book-demo/", {
        method: "POST",
        headers: {
          "Content-Type": "application/json",
          "X-CSRFToken": csrfToken,
          "X-Requested-With": "XMLHttpRequest",
        },
        body: JSON.stringify(payload),
      })
        .then(function (res) {
          return res.json().then(function (data) {
            return { status: res.status, data: data };
          });
        })
        .then(function (result) {
          if (submitBtn) {
            submitBtn.disabled = false;
            submitBtn.innerHTML = submitBtn.getAttribute("data-orig-text") || "Request a Demo";
          }
          if (result.status === 200 || result.status === 201) {
            showAlert("success", result.data.message || "Thank you! Your demo request has been received. Our team will contact you shortly.");
            form.reset();
            var formFields = form.querySelector(".demo-form-fields");
            if (formFields) formFields.style.display = "none";
          } else {
            var errors = result.data.errors || {};
            var topMsg = result.data.message || "Please correct the errors below.";
            showAlert("error", topMsg);
            Object.keys(errors).forEach(function (field) {
              showFieldError("demo-" + field, errors[field]);
            });
          }
        })
        .catch(function (err) {
          if (submitBtn) {
            submitBtn.disabled = false;
            submitBtn.innerHTML = submitBtn.getAttribute("data-orig-text") || "Request a Demo";
          }
          showAlert("error", "Unable to submit your request right now. Please try again or email us directly.");
          console.error("Demo submission error:", err);
        });
    });
  }

  /* ========================================================================
     8. SMOOTH SCROLL FOR ANCHOR LINKS
     ======================================================================== */
  function initSmoothScroll() {
    var anchors = document.querySelectorAll('a[href^="#"]');
    anchors.forEach(function (a) {
      a.addEventListener("click", function (e) {
        var href = a.getAttribute("href");
        if (href === "#" || href === "#top") {
          e.preventDefault();
          window.scrollTo({ top: 0, behavior: "smooth" });
          return;
        }
        var target = document.querySelector(href);
        if (target) {
          e.preventDefault();
          var offset = 80;
          var pos = target.getBoundingClientRect().top + window.pageYOffset - offset;
          window.scrollTo({ top: pos, behavior: "smooth" });
        }
      });
    });
  }

  /* ========================================================================
     9. HERO COCKPIT PARALLAX & BADGE MOVEMENT (Crisp & Vector-Sharp)
     ======================================================================== */
  function initHeroParallax() {
    if (window.matchMedia("(prefers-reduced-motion: reduce)").matches) return;
    if (window.innerWidth < 768) return;

    var hero = document.getElementById("hero");
    var mockup = document.querySelector(".hero-mockup-wrapper");
    var badgePoints = document.querySelector(".badge-points");
    var badgeWa = document.querySelector(".badge-whatsapp");
    var badgeFollowup = document.querySelector(".badge-followup");
    if (!hero || !mockup) return;

    var rafId = null;
    var targetX = 0;
    var targetY = 0;
    var currentX = 0;
    var currentY = 0;

    function onMouseMove(e) {
      var rect = hero.getBoundingClientRect();
      var x = e.clientX - rect.left;
      var y = e.clientY - rect.top;
      var centerX = rect.width / 2;
      var centerY = rect.height / 2;

      var normX = (x - centerX) / centerX;
      var normY = (y - centerY) / centerY;
      targetX = normX * 8;
      targetY = normY * 6;

      if (!rafId) {
        rafId = requestAnimationFrame(updateParallax);
      }
    }

    function updateParallax() {
      currentX += (targetX - currentX) * 0.08;
      currentY += (targetY - currentY) * 0.08;

      mockup.style.transform = "translate3d(" + currentX.toFixed(2) + "px, " + currentY.toFixed(2) + "px, 0)";

      if (badgePoints) {
        badgePoints.style.setProperty("--badge-px", (currentX * 1.6).toFixed(2) + "px");
        badgePoints.style.setProperty("--badge-py", (currentY * 1.6).toFixed(2) + "px");
      }
      if (badgeWa) {
        badgeWa.style.setProperty("--badge-px", (currentX * 1.3).toFixed(2) + "px");
        badgeWa.style.setProperty("--badge-py", (currentY * 1.3).toFixed(2) + "px");
      }
      if (badgeFollowup) {
        badgeFollowup.style.setProperty("--badge-px", (currentX * 1.5).toFixed(2) + "px");
        badgeFollowup.style.setProperty("--badge-py", (currentY * 1.5).toFixed(2) + "px");
      }

      if (Math.abs(targetX - currentX) > 0.05 || Math.abs(targetY - currentY) > 0.05) {
        rafId = requestAnimationFrame(updateParallax);
      } else {
        rafId = null;
      }
    }

    function onMouseLeave() {
      targetX = 0;
      targetY = 0;
      if (!rafId) {
        rafId = requestAnimationFrame(updateParallax);
      }
    }

    hero.addEventListener("mousemove", onMouseMove);
    hero.addEventListener("mouseleave", onMouseLeave);
  }

  /* ========================================================================
     10. STICKY 3D PHONE STORYTELLER (Caller App 4-Stage Morph)
     ======================================================================== */
  function initStickyPhoneStory() {
    var phoneSection = document.getElementById("caller-app-story");
    if (!phoneSection) return;

    var steps = phoneSection.querySelectorAll(".story-step");
    var phone = document.getElementById("interactive-phone-mockup");
    var stageTabs = phoneSection.querySelectorAll(".stage-tab-btn");
    if (!steps.length || !phone) return;

    function setStage(stageNum) {
      phone.setAttribute("data-active-stage", stageNum);

      steps.forEach(function (step) {
        var s = step.getAttribute("data-stage");
        if (s === String(stageNum)) {
          step.classList.add("is-active");
        } else {
          step.classList.remove("is-active");
        }
      });

      stageTabs.forEach(function (tab) {
        var s = tab.getAttribute("data-stage");
        if (s === String(stageNum)) {
          tab.classList.add("active");
          tab.setAttribute("aria-selected", "true");
        } else {
          tab.classList.remove("active");
          tab.setAttribute("aria-selected", "false");
        }
      });
    }

    // Scroll-driven trigger using IntersectionObserver
    if ("IntersectionObserver" in window) {
      var observer = new IntersectionObserver(
        function (entries) {
          entries.forEach(function (entry) {
            if (entry.isIntersecting) {
              var stage = entry.target.getAttribute("data-stage");
              if (stage) {
                setStage(stage);
              }
            }
          });
        },
        {
          rootMargin: "-20% 0px -40% 0px",
          threshold: 0.2,
        }
      );

      steps.forEach(function (step) {
        observer.observe(step);
      });
    }

    // Interactive clicks on story steps and tabs
    steps.forEach(function (step) {
      step.addEventListener("click", function () {
        var stage = step.getAttribute("data-stage");
        if (stage) setStage(stage);
      });
    });

    stageTabs.forEach(function (tab) {
      tab.addEventListener("click", function () {
        var stage = tab.getAttribute("data-stage");
        if (stage) setStage(stage);
      });
    });
  }

  /* ========================================================================
     11. ANIMATED POINTS COUNTER TICKER
     ======================================================================== */
  function initPointsCounter() {
    var pointsEl = document.getElementById("animated-points-total");
    var section = document.getElementById("performance-points-hud");
    if (!pointsEl || !section) return;

    var hasAnimated = false;
    var target = parseInt(pointsEl.getAttribute("data-target") || "620", 10);

    function animatePoints() {
      if (hasAnimated) return;
      hasAnimated = true;

      var duration = 1600;
      var startTime = null;

      function step(timestamp) {
        if (!startTime) startTime = timestamp;
        var progress = Math.min((timestamp - startTime) / duration, 1);
        var easeOut = 1 - Math.pow(1 - progress, 3);
        var current = Math.floor(easeOut * target);
        pointsEl.textContent = current;

        if (progress < 1) {
          requestAnimationFrame(step);
        } else {
          pointsEl.textContent = target;
          pointsEl.classList.add("counter-complete");
        }
      }

      requestAnimationFrame(step);
    }

    if ("IntersectionObserver" in window) {
      var obs = new IntersectionObserver(
        function (entries) {
          entries.forEach(function (entry) {
            if (entry.isIntersecting) {
              animatePoints();
              obs.disconnect();
            }
          });
        },
        { threshold: 0.25 }
      );
      obs.observe(section);
    } else {
      animatePoints();
    }
  }

  /* ========================================================================
     12. WORKFLOW PIPELINE PROGRESSION
     ======================================================================== */
  function initPipelineProgress() {
    var pipeline = document.getElementById("how-it-works");
    if (!pipeline) return;

    var nodes = pipeline.querySelectorAll(".pipeline-node");
    if (!nodes.length) return;

    if ("IntersectionObserver" in window) {
      var obs = new IntersectionObserver(
        function (entries) {
          entries.forEach(function (entry) {
            if (entry.isIntersecting) {
              entry.target.classList.add("node-active");
            }
          });
        },
        { threshold: 0.2 }
      );

      nodes.forEach(function (node) {
        obs.observe(node);
      });
    } else {
      nodes.forEach(function (node) {
        node.classList.add("node-active");
      });
    }
  }

  /* ========================================================================
     13. LIVE TELEMETRY TIMERS (HERO & PHONE MOCKUP)
     ======================================================================== */
  function initLiveTimers() {
    var heroTimer = document.getElementById("hero-call-timer");
    var phoneTimer = document.getElementById("phone-active-timer");
    var seconds = 167; // 02:47

    function formatTime(s) {
      var m = Math.floor(s / 60);
      var sec = s % 60;
      return (m < 10 ? "0" + m : m) + ":" + (sec < 10 ? "0" + sec : sec);
    }

    setInterval(function () {
      seconds++;
      if (seconds > 3599) seconds = 120;
      var str = formatTime(seconds);
      if (heroTimer) heroTimer.textContent = str;
      if (phoneTimer) phoneTimer.textContent = str;
    }, 1000);
  }

  /* ========================================================================
     14. HERO HEADLINE LETTER-BY-LETTER TYPEWRITER ANIMATION
     ======================================================================== */
  function initHeroHeadlineAnimation() {
    if (window.matchMedia("(prefers-reduced-motion: reduce)").matches) return;

    var headline = document.querySelector(".hero-headline");
    if (!headline) return;

    var line1 = headline.querySelector(".line-1");
    var line2 = headline.querySelector(".line-2");
    if (!line1 || !line2) return;

    var text1 = line1.textContent.trim() || "Turn Every Lead";
    var text2 = line2.textContent.trim() || "Into an Opportunity.";

    // Clear initial text for typewriter effect
    line1.textContent = "";
    line2.textContent = "";

    // Create glowing neon cursor
    var cursor = document.createElement("span");
    cursor.className = "headline-cursor";
    cursor.setAttribute("aria-hidden", "true");
    line1.appendChild(cursor);

    var i1 = 0;
    var i2 = 0;
    var speed = 36; // ms per char

    function typeLine1() {
      if (i1 < text1.length) {
        var char = text1.charAt(i1);
        var span = document.createElement("span");
        span.className = "typed-char";
        if (char === " ") {
          span.innerHTML = "&nbsp;";
        } else {
          span.textContent = char;
        }
        line1.insertBefore(span, cursor);
        i1++;
        setTimeout(typeLine1, speed);
      } else {
        // Pause briefly before starting line 2
        setTimeout(function () {
          if (cursor.parentNode) cursor.parentNode.removeChild(cursor);
          line2.appendChild(cursor);
          typeLine2();
        }, 120);
      }
    }

    function typeLine2() {
      if (i2 < text2.length) {
        var char = text2.charAt(i2);
        var span = document.createElement("span");
        span.className = "typed-char";
        if (char === " ") {
          span.innerHTML = "&nbsp;";
        } else {
          span.textContent = char;
        }
        line2.insertBefore(span, cursor);
        i2++;
        setTimeout(typeLine2, speed);
      } else {
        // Typing complete: hold cursor blinking for 2.2s, then fade out smoothly
        setTimeout(function () {
          cursor.classList.add("cursor-fade");
          setTimeout(function () {
            if (cursor.parentNode) cursor.parentNode.removeChild(cursor);
          }, 600);
        }, 2200);
      }
    }

    // Start typing after initial entrance timing (320ms)
    setTimeout(typeLine1, 320);
  }

  /* ========================================================================
     15. HERO OUTCOME TAGS INTERACTIVITY (SIMULATOR)
     ======================================================================== */
  function initHeroOutcomeTags() {
    var tags = document.querySelectorAll(".hero-outcome-preview .outcome-tag");
    if (!tags.length) return;

    var badgePoints = document.querySelector(".badge-points");
    var badgeWa = document.querySelector(".badge-whatsapp");
    var badgeFollowup = document.querySelector(".badge-followup");
    var statusBadge = document.getElementById("hero-card-status-badge");
    var toast = document.getElementById("hero-sim-toast");

    var toastTimer = null;
    var statusTimer = null;

    var feedbackMap = [
      { text: "+15 Points Queued (MBBS Conversion)!", status: "● INTERESTED: MBBS", badge: badgePoints },
      { text: "Callback Sentinel Set for 04:30 PM!", status: "● CALLBACK QUEUED", badge: badgeFollowup },
      { text: "Brochure & Fee PDF Dispatched via WhatsApp!", status: "● WHATSAPP SENT", badge: badgeWa },
      { text: "Admission Confirmed (+30 Bonus Points)!", status: "● ADMISSION CONVERTED", badge: badgePoints }
    ];

    tags.forEach(function (tag, index) {
      tag.addEventListener("click", function () {
        tags.forEach(function (t) { t.classList.remove("active", "tag-pulsed"); });
        tag.classList.add("active", "tag-pulsed");

        var meta = feedbackMap[index] || feedbackMap[0];

        // Trigger micro-toast
        if (toast) {
          toast.textContent = "⚡ " + meta.text;
          toast.classList.add("show");
          clearTimeout(toastTimer);
          toastTimer = setTimeout(function () {
            toast.classList.remove("show");
          }, 3200);
        }

        // Update status badge
        if (statusBadge) {
          statusBadge.textContent = meta.status;
          clearTimeout(statusTimer);
          statusTimer = setTimeout(function () {
            statusBadge.textContent = "● ACTIVE CALL";
          }, 4000);
        }

        // Highlight relevant floating badge
        if (meta.badge) {
          meta.badge.classList.remove("badge-highlight");
          void meta.badge.offsetWidth;
          meta.badge.classList.add("badge-highlight");
          setTimeout(function () {
            meta.badge.classList.remove("badge-highlight");
          }, 900);
        }
      });
    });
  }

  /* ========================================================================
     16. SCROLL REVEAL CASCADE ANIMATION
     ======================================================================== */
  function initScrollReveal() {
    if (window.matchMedia("(prefers-reduced-motion: reduce)").matches) return;
    if (!("IntersectionObserver" in window)) return;

    var groups = [
      { selector: ".section-head", type: "fade" },
      { selector: ".video-studio-window", type: "scale" },
      { selector: ".problem-card, .solution-card", type: "fade", stagger: true },
      { selector: ".bento-card", type: "fade", stagger: true },
      { selector: ".points-hud-card", type: "scale", stagger: true },
      { selector: ".comp-table-wrap, .comp-modern-wrap", type: "fade" },
      { selector: ".faq-item", type: "fade", stagger: true },
      { selector: ".demo-form-card", type: "scale" },
      { selector: ".app-showcase-card", type: "fade", stagger: true },
      { selector: ".app-ecosystem-card", type: "scale", stagger: true },
      { selector: ".hero-sandbox-strip", type: "fade" },
      { selector: ".persona-grid", type: "scale" },
      { selector: ".roi-card", type: "scale" },
      { selector: ".cap-col-card", type: "fade", stagger: true }
    ];

    var observer = new IntersectionObserver(
      function (entries) {
        entries.forEach(function (entry) {
          if (entry.isIntersecting) {
            var el = entry.target;
            el.classList.add("is-revealed");
            observer.unobserve(el);

            // Once entrance transition completes, clean up classes so hover & transforms work natively
            var cleanup = function () {
              el.classList.remove("reveal-on-scroll", "reveal-scale", "is-revealed");
              el.removeAttribute("data-delay");
            };
            var onEnd = function (e) {
              if (e.propertyName === "opacity" || e.propertyName === "transform") {
                cleanup();
                el.removeEventListener("transitionend", onEnd);
              }
            };
            el.addEventListener("transitionend", onEnd);
            setTimeout(cleanup, 1200);
          }
        });
      },
      {
        threshold: 0.12,
        rootMargin: "0px 0px -40px 0px",
      }
    );

    groups.forEach(function (grp) {
      var elements = document.querySelectorAll(grp.selector);
      elements.forEach(function (el, idx) {
        var cls = grp.type === "scale" ? "reveal-scale" : "reveal-on-scroll";
        el.classList.add(cls);
        if (grp.stagger) {
          el.setAttribute("data-delay", (idx % 4) + 1);
        }
        observer.observe(el);
      });
    });
  }

  /* ========================================================================
     17. TICKER PLAY / PAUSE CONTROL (WCAG 2.2.2 COMPLIANT)
     ======================================================================== */
  function initTickerControl() {
    var btn = document.getElementById("ticker-toggle-btn");
    var track = document.getElementById("hero-ticker-track");
    if (!btn || !track) return;

    var pauseIcon = btn.querySelector(".ticker-pause-icon");
    var playIcon = btn.querySelector(".ticker-play-icon");

    btn.addEventListener("click", function () {
      var isPaused = track.classList.toggle("is-paused");
      if (isPaused) {
        btn.setAttribute("aria-label", "Play ticker");
        btn.setAttribute("title", "Play ticker animation");
        if (pauseIcon) pauseIcon.style.display = "none";
        if (playIcon) playIcon.style.display = "inline";
      } else {
        btn.setAttribute("aria-label", "Pause ticker");
        btn.setAttribute("title", "Pause ticker animation");
        if (pauseIcon) pauseIcon.style.display = "inline";
        if (playIcon) playIcon.style.display = "none";
      }
    });
  }

  /* ========================================================================
     18. APP PAGE: 10-MODULE QUICK-JUMP NAVIGATION WITH SCROLL-SPY
     ======================================================================== */
  function initAppModuleNav() {
    var nav = document.getElementById("app-modules");
    if (!nav) return;

    var pills = nav.querySelectorAll(".app-module-pill");
    var cards = document.querySelectorAll(".app-showcase-card");
    if (!pills.length || !cards.length) return;

    pills.forEach(function (pill) {
      pill.addEventListener("click", function (e) {
        var targetId = pill.getAttribute("data-target");
        var targetEl = document.getElementById(targetId);
        if (targetEl) {
          e.preventDefault();
          var offset = 140; // sticky header + module nav bar height
          var pos = targetEl.getBoundingClientRect().top + window.pageYOffset - offset;
          window.scrollTo({ top: pos, behavior: "smooth" });
          setActivePill(pill);
        }
      });
    });

    function setActivePill(activePill) {
      pills.forEach(function (p) {
        p.classList.remove("active");
        p.setAttribute("aria-selected", "false");
      });
      activePill.classList.add("active");
      activePill.setAttribute("aria-selected", "true");
      activePill.scrollIntoView({ block: "nearest", inline: "nearest", behavior: "smooth" });
    }

    if ("IntersectionObserver" in window) {
      var observer = new IntersectionObserver(
        function (entries) {
          entries.forEach(function (entry) {
            if (entry.isIntersecting) {
              var cardId = entry.target.id;
              var matchingPill = nav.querySelector('.app-module-pill[data-target="' + cardId + '"]');
              if (matchingPill) {
                setActivePill(matchingPill);
              }
            }
          });
        },
        {
          threshold: 0.25,
          rootMargin: "-80px 0px -40% 0px"
        }
      );

      cards.forEach(function (card) {
        observer.observe(card);
      });
    }
  }

  /* ========================================================================
     19. ROLE-BASED WORKSPACES (PERSONA SWITCHER)
     ======================================================================== */
  function initPersonaSwitcher() {
    var tabs = document.querySelectorAll(".persona-tab-btn");
    var panels = document.querySelectorAll(".persona-panel");
    if (!tabs.length || !panels.length) return;

    tabs.forEach(function (tab, idx) {
      tab.addEventListener("click", function () {
        activatePersona(tab);
      });

      tab.addEventListener("keydown", function (e) {
        var newIdx = idx;
        if (e.key === "ArrowRight") {
          newIdx = (idx + 1) % tabs.length;
        } else if (e.key === "ArrowLeft") {
          newIdx = (idx - 1 + tabs.length) % tabs.length;
        } else if (e.key === "Home") {
          newIdx = 0;
        } else if (e.key === "End") {
          newIdx = tabs.length - 1;
        } else {
          return;
        }
        e.preventDefault();
        tabs[newIdx].focus();
        activatePersona(tabs[newIdx]);
      });
    });

    function activatePersona(tab) {
      var personaKey = tab.getAttribute("data-persona");
      tabs.forEach(function (t) {
        t.classList.remove("active");
        t.setAttribute("aria-selected", "false");
        t.setAttribute("tabindex", "-1");
      });
      panels.forEach(function (p) {
        p.classList.remove("active");
        p.setAttribute("hidden", "true");
      });

      tab.classList.add("active");
      tab.setAttribute("aria-selected", "true");
      tab.setAttribute("tabindex", "0");
      tab.scrollIntoView({ block: "nearest", inline: "nearest", behavior: "smooth" });

      var targetPanel = document.getElementById("persona-panel-" + personaKey);
      if (targetPanel) {
        targetPanel.classList.add("active");
        targetPanel.removeAttribute("hidden");
      }
    }
  }

  /* ========================================================================
     20. ROI & CALLING VELOCITY CALCULATOR
     ======================================================================== */
  function initRoiCalculator() {
    var callersSlider = document.getElementById("roi-callers-slider");
    var callsSlider = document.getElementById("roi-calls-slider");
    if (!callersSlider || !callsSlider) return;

    var callersDisplay = document.getElementById("roi-callers-display");
    var callsDisplay = document.getElementById("roi-calls-display");
    var hoursSavedDisplay = document.getElementById("roi-hours-saved");
    var upliftDisplay = document.getElementById("roi-conversion-uplift");

    function updateRoi() {
      var callers = parseInt(callersSlider.value, 10) || 12;
      var callsPerDay = parseInt(callsSlider.value, 10) || 80;

      if (callersDisplay) callersDisplay.textContent = callers + " Callers";
      if (callsDisplay) callsDisplay.textContent = callsPerDay + " Calls/Day";

      var hoursSaved = callers * 18;
      if (hoursSavedDisplay) hoursSavedDisplay.textContent = hoursSaved + " hrs";

      var uplift = Math.min(58, Math.round(30 + (callers * 0.25) + (callsPerDay * 0.08)));
      if (upliftDisplay) upliftDisplay.textContent = "+" + uplift + "%";
    }

    callersSlider.addEventListener("input", updateRoi);
    callsSlider.addEventListener("input", updateRoi);
    updateRoi();
  }

  /* ========================================================================
     21. INTEGRATIONS CATEGORY FILTER (telecallingcrm.com Block 9 pattern)
     ======================================================================== */
  function initIntegrationsFilter() {
    var filterBtns = document.querySelectorAll(".tc-int-tab");
    var intCards = document.querySelectorAll(".tc-int-card");
    if (!filterBtns.length || !intCards.length) return;

    filterBtns.forEach(function (btn, idx) {
      btn.addEventListener("click", function () {
        applyFilter(btn);
      });

      btn.addEventListener("keydown", function (e) {
        var nextIdx = idx;
        if (e.key === "ArrowRight") nextIdx = (idx + 1) % filterBtns.length;
        else if (e.key === "ArrowLeft") nextIdx = (idx - 1 + filterBtns.length) % filterBtns.length;
        else return;
        e.preventDefault();
        filterBtns[nextIdx].focus();
        applyFilter(filterBtns[nextIdx]);
      });
    });

    function applyFilter(activeBtn) {
      var cat = activeBtn.getAttribute("data-int-filter") || "all";
      filterBtns.forEach(function (b) {
        var isCurrent = b === activeBtn;
        b.classList.toggle("active", isCurrent);
        b.setAttribute("aria-selected", isCurrent ? "true" : "false");
      });

      intCards.forEach(function (card) {
        var cardCat = card.getAttribute("data-int-cat");
        if (cat === "all" || cardCat === cat) {
          card.style.display = "flex";
        } else {
          card.style.display = "none";
        }
      });
    }
  }

  /* ========================================================================
     22. INTERACTIVE VAANI AI ASSISTANT PREVIEW CHIPS (Safe textContent DOM)
     ======================================================================== */
  function initAiBotPreview() {
    var chips = document.querySelectorAll(".tc-ai-prompt-chip");
    if (!chips.length) return;

    var presets = {
      excel_calls: {
        reply: "Found 14 interested lead calls today across 4 callers (38m 15s talk time · 11 recordings). Ready to download as Excel (.xlsx) or open filtered Call Activity.",
        excel: "⬇ interested_lead_calls_today.xlsx (14 rows)",
        link: "↗ Open Filtered Calls Page"
      },
      absent_today: {
        reply: "Today's Attendance Pulse: 18 Present (15 active shift), 2 Absent / Not Started, 1 Approved Leave. Click below to pull today's attendance sheet or 3-sheet payroll Excel.",
        excel: "⬇ attendance_payroll_monthly.xlsx (3 sheets)",
        link: "↗ Open Attendance & Payment View"
      },
      ai_recordings: {
        reply: "Found 6 AI-analyzed call recordings with flagged objections (Hostel budget, Fee installment, Intake timing). Hindi/Hinglish transcripts & summaries attached.",
        excel: "⬇ call_recordings_ai_insights.xlsx (6 rows)",
        link: "↗ Open Recordings AI Vault"
      },
      hindi_voice: {
        reply: "Voice (Hindi): \"आज के इंटरेस्टेड कॉल्स का एक्सेल दो\" → Matched 14 interested calls today (Out: 10 · In: 4). Your styled .xlsx workbook is ready.",
        excel: "⬇ aaj_interested_calls.xlsx (14 rows)",
        link: "↗ Filter by Specific Employee"
      }
    };

    chips.forEach(function (btn) {
      btn.addEventListener("click", function () {
        var box = btn.closest(".tc-ai-preview-box");
        if (!box) return;
        var key = btn.getAttribute("data-ai-preset") || "excel_calls";
        var data = presets[key] || presets.excel_calls;

        box.querySelectorAll(".tc-ai-prompt-chip").forEach(function (c) {
          var isCur = c === btn;
          c.classList.toggle("active", isCur);
          c.setAttribute("aria-pressed", isCur ? "true" : "false");
        });

        var replyEl = box.querySelector("[data-ai-reply]");
        var excelEl = box.querySelector("[data-ai-excel]");
        var linkEl = box.querySelector("[data-ai-link]");
        if (replyEl) replyEl.textContent = data.reply;
        if (excelEl) excelEl.textContent = data.excel;
        if (linkEl) linkEl.textContent = data.link;
      });
    });
  }

  /* ========================================================================
     23. WCAG 2.2.2 PAUSE/RESUME CONTROL FOR TESTIMONIALS MARQUEE
     ======================================================================== */
  function initMarqueePause() {
    var btn = document.getElementById("marquee-toggle-btn");
    var section = document.getElementById("testimonials");
    if (!btn || !section) return;

    btn.addEventListener("click", function () {
      var paused = section.classList.toggle("marquee-paused");
      btn.textContent = paused ? "▶ Resume testimonials scroll" : "⏸ Pause testimonials scroll";
      btn.setAttribute("aria-label", paused ? "Resume scrolling testimonials" : "Pause scrolling testimonials");
    });
  }
  /* ========================================================================
     24. UNIFIED SMART DOWNLOAD HUB (PLATFORM SWITCHER + CLIPBOARD COPY)
     ======================================================================== */
  function initDownloadHub() {
    var shell = document.getElementById("download-hub");
    var grid = document.getElementById("dl-cards-grid");
    if (!shell || !grid) return;

    var statusEl = document.getElementById("dl-detect-status");
    var copyLive = document.getElementById("dl-copy-status");
    var switchBtns = shell.querySelectorAll("[data-switch-platform]");

    function setPrimaryPlatform(platform, isUserClick) {
      var targetCard = grid.querySelector('[data-platform-card="' + platform + '"]');
      var otherPlatform = platform === "mobile" ? "desktop" : "mobile";
      var otherCard = grid.querySelector('[data-platform-card="' + otherPlatform + '"]');
      if (!targetCard || !otherCard) return;

      // Put the chosen platform first in DOM order so mobile & keyboard tab order match visually
      if (grid.firstElementChild !== targetCard) {
        grid.insertBefore(targetCard, grid.firstElementChild);
      }

      targetCard.classList.add("tc-dl-card--primary");
      otherCard.classList.remove("tc-dl-card--primary");

      var targetRec = targetCard.querySelector("[data-rec-badge]");
      var otherRec = otherCard.querySelector("[data-rec-badge]");
      if (targetRec) targetRec.hidden = false;
      if (otherRec) otherRec.hidden = true;

      switchBtns.forEach(function (btn) {
        var active = btn.getAttribute("data-switch-platform") === platform;
        btn.classList.toggle("active", active);
        btn.setAttribute("aria-pressed", active ? "true" : "false");
      });

      if (statusEl && isUserClick) {
        var label = platform === "mobile" ? "Android Caller App" : "Windows Desktop Tracker";
        var textSpan = statusEl.querySelector("span:last-child");
        if (textSpan) {
          textSpan.innerHTML = "Showing <strong>" + label + "</strong> first";
        }
      }
    }

    switchBtns.forEach(function (btn) {
      btn.addEventListener("click", function () {
        var chosen = btn.getAttribute("data-switch-platform") || "desktop";
        setPrimaryPlatform(chosen, true);
      });
    });

    // Client-side safety net if a proxy served cached desktop HTML to a mobile device
    var hasOverride = shell.getAttribute("data-platform-override") === "true";
    var serverPlatform = shell.getAttribute("data-recommended-platform") || "desktop";
    if (!hasOverride) {
      var clientIsMobile =
        (navigator.userAgentData && navigator.userAgentData.mobile === true) ||
        /Android|iPhone|iPad|iPod|Mobile|IEMobile|Opera Mini/i.test(navigator.userAgent || "");
      var clientPlatform = clientIsMobile ? "mobile" : "desktop";
      if (clientPlatform !== serverPlatform) {
        setPrimaryPlatform(clientPlatform, false);
      }
    }

    // 1-click Copy buttons (SHA-256 checksums & cross-device download links)
    shell.querySelectorAll("[data-copy-text]").forEach(function (btn) {
      btn.addEventListener("click", function () {
        var value = btn.getAttribute("data-copy-text") || "";
        var origLabel = btn.getAttribute("data-copy-label") || btn.textContent;
        if (!value) return;

        function markCopied() {
          btn.textContent = "✓ Copied";
          btn.classList.add("is-copied");
          if (copyLive) copyLive.textContent = origLabel + " copied to clipboard.";
          setTimeout(function () {
            btn.textContent = origLabel;
            btn.classList.remove("is-copied");
          }, 2000);
        }

        if (navigator.clipboard && navigator.clipboard.writeText) {
          navigator.clipboard.writeText(value).then(markCopied).catch(function () {
            fallbackCopy(value, markCopied);
          });
        } else {
          fallbackCopy(value, markCopied);
        }
      });
    });

    function fallbackCopy(text, onDone) {
      try {
        var ta = document.createElement("textarea");
        ta.value = text;
        ta.setAttribute("readonly", "");
        ta.style.position = "fixed";
        ta.style.opacity = "0";
        document.body.appendChild(ta);
        ta.select();
        document.execCommand("copy");
        document.body.removeChild(ta);
        onDone();
      } catch (e) {}
    }
  }
})();
