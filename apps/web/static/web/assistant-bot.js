'use strict';

/**
 * Vaani AI Assistant — Floating Search Bot, Instant Excel Reports & Voice Commander
 *
 * Security & Accessibility:
 * - Zero untrusted innerHTML sinks: all DOM nodes are created safely via textContent & validated relative URLs.
 * - Uses native <dialog popover="manual"> with feature-detected showPopover()/hidePopover() and dialog.show()/close() fallback.
 * - Top-layer exit animation fallback for Firefox/Safari via data-closing + getAnimations().
 * - Web Speech API voice input (English India + Hindi/Hinglish) + optional SpeechSynthesis replies.
 * - Session-scoped history preserved across CRM page navigations.
 */
(() => {
  const root = document.getElementById('vaani-ai-root');
  if (!root) return;

  const fab = document.getElementById('vaani-ai-fab');
  const panel = document.getElementById('vaani-ai-panel');
  const closeBtn = document.getElementById('vaani-ai-close');
  const clearBtn = document.getElementById('vaani-ai-clear');
  const langToggle = document.getElementById('vaani-ai-lang-toggle');
  const ttsToggle = document.getElementById('vaani-ai-tts-toggle');
  const modeLabel = document.getElementById('vaani-ai-mode-label');
  const messagesEl = document.getElementById('vaani-ai-messages');
  const announcer = document.getElementById('vaani-ai-announcer');
  const form = document.getElementById('vaani-ai-form');
  const input = document.getElementById('vaani-ai-input');
  const micBtn = document.getElementById('vaani-ai-mic');
  const sendBtn = document.getElementById('vaani-ai-send');
  const voiceBar = document.getElementById('vaani-ai-voice-bar');
  const voiceStatus = document.getElementById('vaani-ai-voice-status');
  const voiceStop = document.getElementById('vaani-ai-voice-stop');
  const navBanner = document.getElementById('vaani-ai-nav-banner');
  const navText = document.getElementById('vaani-ai-nav-text');
  const navNow = document.getElementById('vaani-ai-nav-now');
  const navCancel = document.getElementById('vaani-ai-nav-cancel');

  if (!fab || !panel || !messagesEl || !form || !input) return;

  const bootstrapUrl = root.dataset.bootstrapUrl || '/assistant/bootstrap/';
  const queryUrl = root.dataset.queryUrl || '/assistant/query/';
  const userId = root.dataset.userId || '0';
  const userName = root.dataset.userName || 'there';
  const STORAGE_KEY = `vaani_ai_chat_v1_${userId}`;
  const PREFS_KEY = `vaani_ai_prefs_v1_${userId}`;

  const supportsPopover = Object.hasOwn(HTMLElement.prototype, 'popover');
  const SpeechRecognitionCtor = window.SpeechRecognition || window.webkitSpeechRecognition || null;

  let supportsDisplayTransition;
  let bootstrapped = false;
  let isBusy = false;
  let isListening = false;
  let recognition = null;
  let autoNavTimer = null;

  let state = {
    history: [],
    pendingContext: {},
    starters: [],
    aiMode: 'smart_nlu',
  };

  let prefs = {
    voiceLang: 'en-IN',
    ttsEnabled: false,
  };

  // --- Helpers ---

  function getCsrfToken() {
    const match = document.cookie.match(/(?:^|;\s*)csrftoken=([^;]+)/);
    if (match) return decodeURIComponent(match[1]);
    const hidden = document.querySelector('input[name="csrfmiddlewaretoken"]');
    return hidden ? hidden.value : '';
  }

  function isSafeRelativeUrl(url) {
    return typeof url === 'string' && url.startsWith('/') && !url.startsWith('//');
  }

  function announce(text) {
    if (!announcer) return;
    announcer.textContent = '';
    requestAnimationFrame(() => {
      announcer.textContent = text;
    });
  }

  function canTransitionDisplay() {
    if (supportsDisplayTransition !== undefined) return supportsDisplayTransition;
    if (!window.CSS?.supports?.('transition-behavior', 'allow-discrete') || !document.body) {
      return false;
    }
    const probe = document.createElement('div');
    probe.style.cssText = 'transition: display 1s allow-discrete !important; display: block;';
    document.body.appendChild(probe);
    getComputedStyle(probe).display;
    probe.style.display = 'none';
    supportsDisplayTransition = getComputedStyle(probe).display === 'block';
    probe.remove();
    return supportsDisplayTransition;
  }

  function supportsTopLayerExit() {
    return Boolean(window.CSS?.supports?.('overlay', 'auto') && canTransitionDisplay());
  }

  function isPanelOpen() {
    if (supportsPopover) {
      try {
        return panel.matches(':popover-open');
      } catch {
        return panel.hasAttribute('open');
      }
    }
    return panel.hasAttribute('open');
  }

  function saveState() {
    try {
      const compact = {
        history: state.history.slice(-24),
        pendingContext: state.pendingContext || {},
        starters: state.starters || [],
        aiMode: state.aiMode || 'smart_nlu',
      };
      sessionStorage.setItem(STORAGE_KEY, JSON.stringify(compact));
    } catch {
      // Ignore storage quota errors
    }
  }

  function loadState() {
    try {
      const raw = sessionStorage.getItem(STORAGE_KEY);
      if (raw) {
        const parsed = JSON.parse(raw);
        if (parsed && Array.isArray(parsed.history)) {
          state.history = parsed.history.slice(-24);
          state.pendingContext = parsed.pendingContext || {};
          state.starters = Array.isArray(parsed.starters) ? parsed.starters : [];
          state.aiMode = parsed.aiMode || 'smart_nlu';
        }
      }
      const rawPrefs = localStorage.getItem(PREFS_KEY);
      if (rawPrefs) {
        const parsedPrefs = JSON.parse(rawPrefs);
        if (parsedPrefs?.voiceLang === 'hi-IN' || parsedPrefs?.voiceLang === 'en-IN') {
          prefs.voiceLang = parsedPrefs.voiceLang;
        }
        prefs.ttsEnabled = Boolean(parsedPrefs?.ttsEnabled);
      }
    } catch {
      // Ignore malformed storage
    }
  }

  function savePrefs() {
    try {
      localStorage.setItem(PREFS_KEY, JSON.stringify(prefs));
    } catch {
      // Ignore
    }
  }

  function updatePrefButtons() {
    if (langToggle) {
      const isHi = prefs.voiceLang === 'hi-IN';
      langToggle.textContent = isHi ? 'HI' : 'EN';
      langToggle.setAttribute('aria-pressed', String(isHi));
      langToggle.setAttribute(
        'aria-label',
        isHi
          ? 'Voice recognition language: Hindi / Hinglish. Click to switch to English'
          : 'Voice recognition language: English (India). Click to switch to Hindi'
      );
      langToggle.title = isHi ? 'Voice language: Hindi / Hinglish (click for EN)' : 'Voice language: English India (click for HI)';
    }
    if (ttsToggle) {
      ttsToggle.setAttribute('aria-pressed', String(prefs.ttsEnabled));
      ttsToggle.title = prefs.ttsEnabled ? 'Spoken voice replies ON (click to mute)' : 'Spoken voice replies OFF (click to enable)';
      ttsToggle.replaceChildren(createVolumeIcon(prefs.ttsEnabled));
    }
  }

  function createVolumeIcon(enabled) {
    const ns = 'http://www.w3.org/2000/svg';
    const svg = document.createElementNS(ns, 'svg');
    svg.setAttribute('width', '16');
    svg.setAttribute('height', '16');
    svg.setAttribute('viewBox', '0 0 24 24');
    svg.setAttribute('fill', 'none');
    svg.setAttribute('stroke', 'currentColor');
    svg.setAttribute('stroke-width', '2');
    svg.setAttribute('stroke-linecap', 'round');
    svg.setAttribute('stroke-linejoin', 'round');
    svg.setAttribute('aria-hidden', 'true');
    const poly = document.createElementNS(ns, 'polygon');
    poly.setAttribute('points', '11 5 6 9 2 9 2 15 6 15 11 19 11 5');
    svg.appendChild(poly);
    if (enabled) {
      const p1 = document.createElementNS(ns, 'path');
      p1.setAttribute('d', 'M15.54 8.46a5 5 0 0 1 0 7.07');
      const p2 = document.createElementNS(ns, 'path');
      p2.setAttribute('d', 'M19.07 4.93a10 10 0 0 1 0 14.14');
      svg.append(p1, p2);
    } else {
      const l1 = document.createElementNS(ns, 'line');
      l1.setAttribute('x1', '23'); l1.setAttribute('y1', '9'); l1.setAttribute('x2', '17'); l1.setAttribute('y2', '15');
      const l2 = document.createElementNS(ns, 'line');
      l2.setAttribute('x1', '17'); l2.setAttribute('y1', '9'); l2.setAttribute('x2', '23'); l2.setAttribute('y2', '15');
      svg.append(l1, l2);
    }
    return svg;
  }

  function cancelAutoNav() {
    if (autoNavTimer) {
      clearTimeout(autoNavTimer);
      autoNavTimer = null;
    }
    if (navBanner) navBanner.hidden = true;
  }

  function scheduleAutoNav(autoNav) {
    cancelAutoNav();
    if (!autoNav || !isSafeRelativeUrl(autoNav.url) || !navBanner) return;
    if (navText) navText.textContent = `Opening ${autoNav.title || 'CRM page'}…`;
    if (navNow) navNow.setAttribute('href', autoNav.url);
    navBanner.hidden = false;
    autoNavTimer = setTimeout(() => {
      window.location.assign(autoNav.url);
    }, 1450);
  }

  function speakReply(text) {
    if (!prefs.ttsEnabled || !('speechSynthesis' in window) || !text) return;
    try {
      window.speechSynthesis.cancel();
      const plain = String(text)
        .replace(/\*\*/g, '')
        .replace(/[•·]/g, ', ')
        .replace(/\n+/g, '. ')
        .slice(0, 260);
      const utter = new SpeechSynthesisUtterance(plain);
      utter.lang = prefs.voiceLang;
      utter.rate = 1.04;
      window.speechSynthesis.speak(utter);
    } catch {
      // Speech synthesis optional
    }
  }

  // --- Safe DOM Formatting (Zero untrusted innerHTML) ---

  function appendFormattedText(container, rawText) {
    const text = String(rawText || '');
    const parts = text.split(/(\*\*[^*]+\*\*)/g);
    for (const part of parts) {
      if (part.startsWith('**') && part.endsWith('**') && part.length > 4) {
        const strong = document.createElement('strong');
        strong.textContent = part.slice(2, -2);
        container.appendChild(strong);
      } else if (part) {
        container.appendChild(document.createTextNode(part));
      }
    }
  }

  function renderMessage(entry) {
    const wrap = document.createElement('div');
    wrap.className = `vaani-ai-msg vaani-ai-msg--${entry.role === 'user' ? 'user' : 'bot'}`;

    const bubble = document.createElement('div');
    bubble.className = 'vaani-ai-bubble';
    appendFormattedText(bubble, entry.text || '');
    wrap.appendChild(bubble);

    if (entry.role === 'bot' && entry.payload) {
      const p = entry.payload;

      // 1. KPI Summary Pills
      if (Array.isArray(p.summary_pills) && p.summary_pills.length > 0) {
        const pillsRow = document.createElement('div');
        pillsRow.className = 'vaani-ai-pills';
        for (const pill of p.summary_pills) {
          const pillEl = document.createElement('span');
          const tone = ['mint', 'rose', 'amber', 'blue', 'violet', 'slate'].includes(pill.tone) ? pill.tone : 'slate';
          pillEl.className = `vaani-ai-pill vaani-ai-pill--${tone}`;
          const lbl = document.createElement('span');
          lbl.textContent = `${pill.label || ''}:`;
          const val = document.createElement('strong');
          val.textContent = String(pill.value ?? '');
          pillEl.append(lbl, val);
          pillsRow.appendChild(pillEl);
        }
        wrap.appendChild(pillsRow);
      }

      // 2. Compact Semantic Preview Table
      if (p.table && Array.isArray(p.table.headers) && Array.isArray(p.table.rows) && p.table.rows.length > 0) {
        const tableWrap = document.createElement('div');
        tableWrap.className = 'vaani-ai-table-wrap';
        const table = document.createElement('table');
        table.className = 'vaani-ai-table';

        if (p.table.caption) {
          const cap = document.createElement('caption');
          cap.textContent = p.table.caption;
          table.appendChild(cap);
        }

        const thead = document.createElement('thead');
        const htr = document.createElement('tr');
        for (const h of p.table.headers) {
          const th = document.createElement('th');
          th.scope = 'col';
          th.textContent = String(h || '');
          htr.appendChild(th);
        }
        thead.appendChild(htr);
        table.appendChild(thead);

        const tbody = document.createElement('tbody');
        for (const row of p.table.rows) {
          const tr = document.createElement('tr');
          for (const cell of (row.cells || [])) {
            const td = document.createElement('td');
            if (cell.url && isSafeRelativeUrl(cell.url)) {
              const a = document.createElement('a');
              a.href = cell.url;
              a.textContent = String(cell.text || '');
              td.appendChild(a);
            } else if (cell.badge) {
              const b = document.createElement('span');
              const bTone = ['mint', 'rose', 'amber', 'blue', 'violet', 'slate'].includes(cell.badge) ? cell.badge : 'slate';
              b.className = `badge ${bTone}`;
              b.textContent = String(cell.text || '');
              td.appendChild(b);
            } else {
              td.textContent = String(cell.text ?? '');
            }
            if (cell.sub) {
              const sub = document.createElement('span');
              sub.className = 'vaani-ai-cell-sub';
              sub.textContent = String(cell.sub);
              td.appendChild(sub);
            }
            tr.appendChild(td);
          }
          tbody.appendChild(tr);
        }
        table.appendChild(tbody);
        tableWrap.appendChild(table);
        wrap.appendChild(tableWrap);
      }

      // 3. Preview Item Cards (Recordings, Global Search, Pages)
      if (Array.isArray(p.items) && p.items.length > 0) {
        const list = document.createElement('div');
        list.className = 'vaani-ai-items';
        for (const item of p.items) {
          const hasLink = isSafeRelativeUrl(item.url);
          const card = document.createElement(hasLink ? 'a' : 'div');
          card.className = 'vaani-ai-item-card';
          if (hasLink) card.href = item.url;

          const body = document.createElement('div');
          const title = document.createElement('span');
          title.className = 'vaani-ai-item-title';
          title.textContent = String(item.title || '');
          body.appendChild(title);

          if (item.subtitle) {
            const sub = document.createElement('span');
            sub.className = 'vaani-ai-item-sub';
            sub.textContent = String(item.subtitle);
            body.appendChild(sub);
          }
          if (item.meta) {
            const meta = document.createElement('span');
            meta.className = 'vaani-ai-item-meta';
            meta.textContent = String(item.meta);
            body.appendChild(meta);
          }
          card.appendChild(body);

          if (item.badge) {
            const badge = document.createElement('span');
            const tone = ['mint', 'rose', 'amber', 'blue', 'violet', 'slate'].includes(item.badge_tone) ? item.badge_tone : 'violet';
            badge.className = `badge ${tone}`;
            badge.textContent = String(item.badge);
            card.appendChild(badge);
          }
          list.appendChild(card);
        }
        wrap.appendChild(list);
      }

      // 4. Downloads (.xlsx) + Navigation Actions
      const downloads = Array.isArray(p.downloads) ? p.downloads : [];
      const actions = Array.isArray(p.actions) ? p.actions : [];
      if (downloads.length > 0 || actions.length > 0) {
        const bar = document.createElement('div');
        bar.className = 'vaani-ai-actions';

        for (const dl of downloads) {
          if (!isSafeRelativeUrl(dl.url)) continue;
          const a = document.createElement('a');
          a.className = 'vaani-ai-download-btn';
          a.href = dl.url;
          if (dl.filename) a.setAttribute('download', String(dl.filename));
          a.textContent = `⬇ ${dl.label || 'Download Excel (.xlsx)'}`;
          bar.appendChild(a);
        }

        for (const act of actions) {
          if (!isSafeRelativeUrl(act.url)) continue;
          const a = document.createElement('a');
          a.className = 'vaani-ai-nav-btn';
          a.href = act.url;
          a.textContent = `${act.label || 'Open Page'} ↗`;
          bar.appendChild(a);
        }
        wrap.appendChild(bar);
      }

      // 5. Interactive Suggestion / Clarification Chips
      if (Array.isArray(p.suggestions) && p.suggestions.length > 0) {
        const chipsRow = document.createElement('div');
        chipsRow.className = 'vaani-ai-chips';
        for (const sug of p.suggestions) {
          const btn = document.createElement('button');
          btn.type = 'button';
          btn.className = p.needs_clarification ? 'vaani-ai-chip vaani-ai-chip--clarify' : 'vaani-ai-chip';
          btn.textContent = String(sug.label || sug.prompt || '');
          btn.addEventListener('click', () => {
            sendQuery(String(sug.prompt || sug.label || ''));
          });
          chipsRow.appendChild(btn);
        }
        wrap.appendChild(chipsRow);
      }
    }

    messagesEl.appendChild(wrap);
    messagesEl.scrollTop = messagesEl.scrollHeight;
  }

  function renderTypingIndicator() {
    const wrap = document.createElement('div');
    wrap.className = 'vaani-ai-msg vaani-ai-msg--bot';
    wrap.id = 'vaani-ai-typing-row';
    const dots = document.createElement('div');
    dots.className = 'vaani-ai-typing';
    dots.setAttribute('role', 'progressbar');
    dots.setAttribute('aria-label', 'Vaani AI is thinking');
    dots.append(document.createElement('span'), document.createElement('span'), document.createElement('span'));
    wrap.appendChild(dots);
    messagesEl.appendChild(wrap);
    messagesEl.scrollTop = messagesEl.scrollHeight;
    return wrap;
  }

  function renderWelcome() {
    messagesEl.replaceChildren();
    renderMessage({
      role: 'bot',
      text:
        `Hi **${userName}**! Ask me by text or **voice** (English / Hindi) to search leads, employees, calls, recordings, attendance, download instant **Excel (.xlsx)** files, or jump straight to any CRM page.`,
      payload: {
        needs_clarification: false,
        suggestions: state.starters.length ? state.starters : [
          { label: 'Interested calls today (Excel)', prompt: 'Give me an excel file of interested leads calls today' },
          { label: 'Who is absent today?', prompt: 'Who is absent today?' },
          { label: 'Monthly payment attendance Excel', prompt: 'Give me monthly payment attendance excel report' },
          { label: 'Hot AI leads', prompt: 'Show hot AI leads' },
        ],
      },
    });
  }

  function renderAllHistory() {
    messagesEl.replaceChildren();
    if (!state.history.length) {
      renderWelcome();
      return;
    }
    for (const item of state.history) {
      renderMessage(item);
    }
  }

  // --- Open / Close Panel (Native Popover + Top-layer exit fallback) ---

  async function ensureBootstrapped() {
    if (bootstrapped) return;
    bootstrapped = true;
    try {
      const resp = await fetch(bootstrapUrl, { credentials: 'same-origin' });
      if (!resp.ok) return;
      const data = await resp.json();
      if (Array.isArray(data.starters)) state.starters = data.starters;
      if (data.ai_mode) state.aiMode = data.ai_mode;
      if (modeLabel) {
        const labelMap = {
          gemini: 'Gemini AI · Excel · Voice',
          groq: 'Groq AI · Excel · Voice',
          openai: 'OpenAI · Excel · Voice',
          smart_nlu: 'Smart CRM AI · Excel · Voice',
        };
        modeLabel.textContent = labelMap[state.aiMode] || 'Smart CRM AI · Excel · Voice';
      }
      if (!state.history.length) renderWelcome();
      saveState();
    } catch {
      // Non-blocking
    }
  }

  function openPanel() {
    if (isPanelOpen()) return;
    panel.removeAttribute('data-closing');
    if (supportsPopover) {
      panel.showPopover();
    } else {
      panel.show();
    }
    fab.setAttribute('aria-expanded', 'true');
    ensureBootstrapped();
    if (!messagesEl.childElementCount) renderAllHistory();
    requestAnimationFrame(() => {
      input.focus({ preventScroll: true });
      messagesEl.scrollTop = messagesEl.scrollHeight;
    });
  }

  async function closePanel(restoreFocus = false) {
    if (!isPanelOpen()) return;
    cancelAutoNav();
    stopVoice(false);

    if (!supportsTopLayerExit()) {
      panel.setAttribute('data-closing', '');
      const animations = panel.getAnimations ? panel.getAnimations({ subtree: true }) : [];
      if (animations.length > 0) {
        await Promise.race([
          Promise.allSettled(animations.map((a) => a.finished)),
          new Promise((resolve) => setTimeout(resolve, 400)),
        ]);
      }
      if (!panel.hasAttribute('data-closing')) return;
      panel.removeAttribute('data-closing');
    }

    if (supportsPopover) {
      try { panel.hidePopover(); } catch {}
    } else {
      try { panel.close(); } catch {}
    }
    fab.setAttribute('aria-expanded', 'false');
    if (restoreFocus) fab.focus({ preventScroll: true });
  }

  // --- Query Execution ---

  async function sendQuery(rawMessage) {
    const msg = String(rawMessage || '').trim();
    if (!msg || isBusy) return;

    cancelAutoNav();
    isBusy = true;
    if (sendBtn) sendBtn.disabled = true;

    const userEntry = { role: 'user', text: msg };
    state.history.push(userEntry);
    renderMessage(userEntry);
    input.value = '';
    autoResizeInput();

    const typingRow = renderTypingIndicator();

    try {
      const resp = await fetch(queryUrl, {
        method: 'POST',
        credentials: 'same-origin',
        headers: {
          'Content-Type': 'application/json',
          'X-CSRFToken': getCsrfToken(),
        },
        body: JSON.stringify({
          message: msg,
          context: state.pendingContext || {},
          current_path: window.location.pathname,
        }),
      });

      typingRow.remove();

      if (!resp.ok) {
        const errData = await resp.json().catch(() => ({}));
        const errEntry = {
          role: 'bot',
          text: errData.error || 'Could not reach Vaani AI right now. Please try again.',
          payload: { suggestions: state.starters.slice(0, 4) },
        };
        state.history.push(errEntry);
        renderMessage(errEntry);
        announce(errEntry.text);
        return;
      }

      const data = await resp.json();
      state.pendingContext = data.pending_context || {};
      const botEntry = {
        role: 'bot',
        text: data.reply || 'Done.',
        payload: data,
      };
      state.history.push(botEntry);
      renderMessage(botEntry);
      saveState();
      announce((data.reply || '').replace(/\*\*/g, ''));
      speakReply(data.reply || '');

      if (data.auto_navigate && isSafeRelativeUrl(data.auto_navigate.url)) {
        scheduleAutoNav(data.auto_navigate);
      }
    } catch {
      typingRow.remove();
      const netErr = {
        role: 'bot',
        text: 'Network error while contacting Vaani AI. Please check your connection and retry.',
        payload: {},
      };
      state.history.push(netErr);
      renderMessage(netErr);
      announce(netErr.text);
    } finally {
      isBusy = false;
      if (sendBtn) sendBtn.disabled = false;
      input.focus({ preventScroll: true });
    }
  }

  // --- Voice Recognition (Web Speech API) ---

  function stopVoice(submitTranscript) {
    if (recognition && isListening) {
      try { recognition.stop(); } catch {}
    }
    isListening = false;
    if (micBtn) {
      micBtn.setAttribute('aria-pressed', 'false');
      micBtn.setAttribute('aria-label', 'Start voice command');
    }
    if (voiceBar) voiceBar.hidden = true;
    if (submitTranscript && input.value.trim()) {
      sendQuery(input.value.trim());
    }
  }

  function startVoice() {
    if (!SpeechRecognitionCtor) {
      const info = {
        role: 'bot',
        text: 'Voice input is not supported in this browser. Please use **Chrome** or **Edge**, or type your command below.',
        payload: {},
      };
      renderMessage(info);
      announce(info.text);
      return;
    }

    if (isListening) {
      stopVoice(false);
      return;
    }

    try {
      recognition = new SpeechRecognitionCtor();
      recognition.lang = prefs.voiceLang;
      recognition.interimResults = true;
      recognition.maxAlternatives = 1;
      recognition.continuous = false;

      let finalTranscript = '';

      recognition.onstart = () => {
        isListening = true;
        if (micBtn) {
          micBtn.setAttribute('aria-pressed', 'true');
          micBtn.setAttribute('aria-label', 'Stop voice listening');
        }
        if (voiceBar) voiceBar.hidden = false;
        if (voiceStatus) {
          voiceStatus.textContent = prefs.voiceLang === 'hi-IN'
            ? 'Listening (Hindi / Hinglish)… speak now'
            : 'Listening (English)… speak your command';
        }
        announce('Voice listening started');
      };

      recognition.onresult = (event) => {
        let interim = '';
        for (let i = event.resultIndex; i < event.results.length; i++) {
          const transcript = event.results[i][0]?.transcript || '';
          if (event.results[i].isFinal) {
            finalTranscript += transcript;
          } else {
            interim += transcript;
          }
        }
        const combined = (finalTranscript || interim).trim();
        if (combined) {
          input.value = combined;
          autoResizeInput();
        }
      };

      recognition.onerror = (event) => {
        const code = event?.error || 'unknown';
        stopVoice(false);
        if (code !== 'aborted' && code !== 'no-speech') {
          const msg = code === 'not-allowed'
            ? 'Microphone permission was blocked. Please allow microphone access in your browser bar to use voice commands.'
            : `Voice recognition stopped (${code}). You can tap the mic again or type your command.`;
          renderMessage({ role: 'bot', text: msg, payload: {} });
          announce(msg);
        }
      };

      recognition.onend = () => {
        const hadText = Boolean(finalTranscript.trim());
        stopVoice(false);
        if (hadText) {
          sendQuery(finalTranscript.trim());
        }
      };

      recognition.start();
    } catch {
      stopVoice(false);
    }
  }

  function autoResizeInput() {
    input.style.height = 'auto';
    input.style.height = `${Math.min(110, Math.max(38, input.scrollHeight))}px`;
  }

  // --- Event Listeners ---

  loadState();
  updatePrefButtons();

  fab.addEventListener('click', () => {
    if (isPanelOpen()) closePanel(true);
    else openPanel();
  });

  closeBtn?.addEventListener('click', () => closePanel(true));

  clearBtn?.addEventListener('click', () => {
    cancelAutoNav();
    state.history = [];
    state.pendingContext = {};
    saveState();
    renderWelcome();
    announce('Started a new Vaani AI conversation');
    input.focus({ preventScroll: true });
  });

  langToggle?.addEventListener('click', () => {
    prefs.voiceLang = prefs.voiceLang === 'en-IN' ? 'hi-IN' : 'en-IN';
    savePrefs();
    updatePrefButtons();
    announce(`Voice language switched to ${prefs.voiceLang === 'hi-IN' ? 'Hindi' : 'English'}`);
  });

  ttsToggle?.addEventListener('click', () => {
    prefs.ttsEnabled = !prefs.ttsEnabled;
    if (!prefs.ttsEnabled && 'speechSynthesis' in window) {
      try { window.speechSynthesis.cancel(); } catch {}
    }
    savePrefs();
    updatePrefButtons();
    announce(prefs.ttsEnabled ? 'Spoken replies enabled' : 'Spoken replies muted');
  });

  micBtn?.addEventListener('click', startVoice);
  voiceStop?.addEventListener('click', () => stopVoice(true));
  navCancel?.addEventListener('click', cancelAutoNav);

  form.addEventListener('submit', (e) => {
    e.preventDefault();
    sendQuery(input.value);
  });

  input.addEventListener('input', autoResizeInput);

  input.addEventListener('keydown', (e) => {
    if (e.key === 'Enter' && !e.shiftKey) {
      e.preventDefault();
      sendQuery(input.value);
    }
  });

  // Global keyboard shortcuts: Alt+A toggles panel, Escape closes when open
  document.addEventListener('keydown', (e) => {
    if (e.altKey && !e.ctrlKey && !e.metaKey && (e.key === 'a' || e.key === 'A')) {
      e.preventDefault();
      if (isPanelOpen()) closePanel(true);
      else openPanel();
      return;
    }
    if (e.key === 'Escape' && isPanelOpen()) {
      e.preventDefault();
      closePanel(true);
    }
  });
})();
