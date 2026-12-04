/* ==========================================================================
   Vaani CRM — AiSensy-Grade WhatsApp & Omnichannel Messaging Studio JS (v2)
   Zero untrusted innerHTML · Accessible tabs & native <dialog> · Live Chat,
   4-Step Broadcast Wizard, Analytics & 1-Click Retargeting, Meta WABA Sync
   ========================================================================== */
(function () {
  'use strict';

  const root = document.getElementById('msg-studio-root');
  if (!root) return;

  const URLS = {
    audiencePreview: root.dataset.audiencePreviewUrl || '',
    renderPreview: root.dataset.renderPreviewUrl || '',
    testChannel: root.dataset.testChannelUrl || '',
    leadsSearch: root.dataset.leadsSearchUrl || '',
    inboxConversations: root.dataset.inboxConversationsUrl || '',
    inboxThread: root.dataset.inboxThreadUrl || '',
    inboxReply: root.dataset.inboxReplyUrl || '',
    inboxSimulate: root.dataset.inboxSimulateUrl || '',
    optToggle: root.dataset.optToggleUrl || '',
    campaignTest: root.dataset.campaignTestUrl || '',
    whatsappVerify: root.dataset.whatsappVerifyUrl || '',
    syncMeta: root.dataset.syncMetaUrl || '',
  };
  const IS_MANAGER = root.dataset.isManager === '1';

  const liveRegion = document.getElementById('msg-live-region');
  function announce(text) {
    if (!liveRegion) return;
    liveRegion.textContent = '';
    requestAnimationFrame(() => { liveRegion.textContent = text; });
  }

  function getCookie(name) {
    const m = document.cookie.match(new RegExp('(?:^|; )' + name.replace(/[.*+?^${}()|[\]\\]/g, '\\$&') + '=([^;]*)'));
    return m ? decodeURIComponent(m[1]) : '';
  }

  function csrfToken() {
    const inp = document.querySelector('input[name="csrfmiddlewaretoken"]');
    return (inp && inp.value) || getCookie('csrftoken') || '';
  }

  function el(tag, attrs, text) {
    const node = document.createElement(tag);
    if (attrs) {
      Object.entries(attrs).forEach(([k, v]) => {
        if (v === null || v === undefined || v === false) return;
        if (k === 'className') node.className = v;
        else if (k === 'dataset' && typeof v === 'object') {
          Object.entries(v).forEach(([dk, dv]) => { node.dataset[dk] = dv; });
        } else if (k === 'style' && typeof v === 'object') {
          Object.assign(node.style, v);
        } else {
          node.setAttribute(k, v === true ? '' : String(v));
        }
      });
    }
    if (text !== undefined && text !== null) node.textContent = String(text);
    return node;
  }

  function safeUrl(url) {
    const s = String(url || '').trim();
    return (s.startsWith('http://') || s.startsWith('https://') || s.startsWith('/')) ? s : '';
  }

  function showBanner(node, ok, text, linkHref, linkLabel) {
    if (!node) return;
    node.hidden = false;
    node.className = 'msg-test-banner ' + (ok ? 'ok' : 'err');
    node.textContent = '';
    node.appendChild(document.createTextNode(text));
    const cleanHref = safeUrl(linkHref);
    if (cleanHref) {
      node.appendChild(document.createTextNode(' '));
      const a = el('a', { href: cleanHref, target: '_blank', rel: 'noopener noreferrer', style: { fontWeight: '800', textDecoration: 'underline' } }, linkLabel || 'Open wa.me ↗');
      node.appendChild(a);
    }
  }

  // Parse templates JSON safely
  const templatesMap = new Map();
  try {
    const raw = document.getElementById('msg-templates-data');
    if (raw) {
      JSON.parse(raw.textContent || '[]').forEach((t) => templatesMap.set(String(t.id), t));
    }
  } catch (e) { /* noop */ }

  // ========================================================================
  // 1. Accessible Single-Row Tabs (modern-web-guidance: tabs)
  // ========================================================================
  const tablist = document.getElementById('msg-tablist');
  const tabs = tablist ? Array.from(tablist.querySelectorAll('[role="tab"]')) : [];
  const panels = tabs.map((t) => document.getElementById(t.getAttribute('aria-controls')));

  function activateTab(tabKey, pushHistory) {
    const idx = tabs.findIndex((t) => t.dataset.tab === tabKey);
    if (idx < 0) return;
    tabs.forEach((tab, i) => {
      const active = i === idx;
      tab.setAttribute('aria-selected', active ? 'true' : 'false');
      tab.setAttribute('tabindex', active ? '0' : '-1');
      const panel = panels[i];
      if (panel) {
        if (active) panel.removeAttribute('hidden');
        else panel.setAttribute('hidden', 'until-found');
      }
    });
    if (pushHistory && window.history && window.history.replaceState) {
      const url = new URL(window.location.href);
      url.searchParams.set('tab', tabKey);
      window.history.replaceState({}, '', url.toString());
    }
    if (tabKey === 'compose') scheduleComposePreview();
    if (tabKey === 'campaigns') scheduleBroadcastPreview();
  }

  tabs.forEach((tab, idx) => {
    tab.addEventListener('click', () => activateTab(tab.dataset.tab, true));
    tab.addEventListener('keydown', (e) => {
      let nextIdx = null;
      if (e.key === 'ArrowRight') nextIdx = (idx + 1) % tabs.length;
      else if (e.key === 'ArrowLeft') nextIdx = (idx - 1 + tabs.length) % tabs.length;
      else if (e.key === 'Home') nextIdx = 0;
      else if (e.key === 'End') nextIdx = tabs.length - 1;
      if (nextIdx !== null) {
        e.preventDefault();
        tabs[nextIdx].focus();
        activateTab(tabs[nextIdx].dataset.tab, true);
      }
    });
  });

  panels.forEach((panel, i) => {
    if (!panel) return;
    panel.addEventListener('beforematch', () => activateTab(tabs[i].dataset.tab, false));
  });

  document.querySelectorAll('[data-jump-tab]').forEach((btn) => {
    btn.addEventListener('click', () => {
      activateTab(btn.dataset.jumpTab, true);
      const targetTab = tabs.find((t) => t.dataset.tab === btn.dataset.jumpTab);
      if (targetTab) targetTab.focus({ preventScroll: true });
    });
  });

  if (tablist && !CSS.supports('animation-timeline', 'scroll()')) {
    const syncFades = () => {
      tablist.classList.toggle('more-start', tablist.scrollLeft > 4);
      tablist.classList.toggle('more-end', tablist.scrollLeft + tablist.clientWidth < tablist.scrollWidth - 4);
    };
    tablist.addEventListener('scroll', syncFades, { passive: true });
    window.addEventListener('resize', syncFades, { passive: true });
    syncFades();
  }

  // Variable chip insertion (shared across Broadcast, Compose, Templates)
  document.querySelectorAll('[data-insert-var]').forEach((chip) => {
    chip.addEventListener('click', () => {
      const target = document.querySelector(chip.dataset.target);
      if (!target) return;
      const token = chip.dataset.insertVar;
      const start = target.selectionStart || 0;
      const end = target.selectionEnd || 0;
      target.value = target.value.slice(0, start) + token + target.value.slice(end);
      target.focus();
      target.selectionStart = target.selectionEnd = start + token.length;
      target.dispatchEvent(new Event('input', { bubbles: true }));
    });
  });

  // Reusable Live AJAX CRM Lead Search Helper
  function wireLeadSearch(inputEl, dropdownEl, onSelect) {
    if (!inputEl || !dropdownEl || !URLS.leadsSearch) return;
    let timer = null;
    async function run(q) {
      try {
        const res = await fetch(URLS.leadsSearch + '?q=' + encodeURIComponent(q), { headers: { Accept: 'application/json' } });
        if (!res.ok) return;
        const data = await res.json();
        dropdownEl.textContent = '';
        const list = data.leads || [];
        if (!list.length) {
          dropdownEl.appendChild(el('div', { style: { padding: '10px 12px', fontSize: '0.8rem', color: 'var(--ms-muted)' } }, 'No matching leads found.'));
        } else {
          list.forEach((lead) => {
            const btn = el('button', { type: 'button', className: 'msg-lead-opt' });
            const left = el('div');
            left.appendChild(el('strong', null, lead.name + (lead.phone ? ' · ' + lead.phone : '')));
            left.appendChild(el('div', { className: 'msg-hint' }, [lead.course, lead.status, lead.email].filter(Boolean).join(' · ') || 'CRM Lead'));
            const right = el('div', { style: { display: 'flex', gap: '4px', flexShrink: '0' } });
            if (lead.within_24h) right.appendChild(el('span', { className: 'lc-mini-tag open' }, '24h'));
            if (lead.opted_out) right.appendChild(el('span', { className: 'lc-mini-tag optout' }, 'Opt-out'));
            right.appendChild(el('span', { className: 'lc-mini-tag' }, 'AI ' + (lead.ai_score ?? 0)));
            btn.appendChild(left);
            btn.appendChild(right);
            btn.addEventListener('click', () => {
              dropdownEl.hidden = true;
              onSelect(lead);
            });
            dropdownEl.appendChild(btn);
          });
        }
        dropdownEl.hidden = false;
      } catch (e) { /* noop */ }
    }
    inputEl.addEventListener('input', () => {
      clearTimeout(timer);
      const q = inputEl.value.trim();
      if (q.length < 1) { dropdownEl.hidden = true; return; }
      timer = setTimeout(() => run(q), 220);
    });
    inputEl.addEventListener('focus', () => {
      if (inputEl.value.trim().length >= 1) run(inputEl.value.trim());
    });
    document.addEventListener('click', (e) => {
      if (!dropdownEl.contains(e.target) && e.target !== inputEl) dropdownEl.hidden = true;
    });
  }

  // Reusable WhatsApp Card Buttons Renderer (zero innerHTML)
  function renderWaButtons(container, buttons) {
    if (!container) return;
    container.textContent = '';
    const list = Array.isArray(buttons) ? buttons.filter((b) => b && b.text) : [];
    if (!list.length) {
      container.hidden = true;
      return;
    }
    container.hidden = false;
    list.forEach((b) => {
      const icon = b.type === 'URL' ? '↗ ' : (b.type === 'PHONE_NUMBER' ? '📞 ' : '↩ ');
      container.appendChild(el('span', { className: 'lc-wa-btn-chip' }, icon + b.text));
    });
  }

  // ========================================================================
  // 2. AiSensy-Style 2-Way WhatsApp Live Chat Engine
  // ========================================================================
  const lcConvoList = document.getElementById('lc-convo-list');
  const lcSearchInput = document.getElementById('lc-search-input');
  const lcFilterPills = document.getElementById('lc-filter-pills');
  const lcFeed = document.getElementById('lc-messages-feed');
  const lcActiveName = document.getElementById('lc-active-name');
  const lcActiveSub = document.getElementById('lc-active-sub');
  const lcWindowPill = document.getElementById('lc-window-pill');
  const lcOpenWame = document.getElementById('lc-open-wame');
  const lcRefreshBtn = document.getElementById('lc-refresh-btn');
  const lcSimBar = document.getElementById('lc-sim-bar');
  const lcReplyForm = document.getElementById('lc-reply-form');
  const lcReplyInput = document.getElementById('lc-reply-input');
  const lcSendBtn = document.getElementById('lc-send-btn');
  const lcTemplateSelect = document.getElementById('lc-template-select');
  const lcMediaFile = document.getElementById('lc-media-file');
  const lcMediaFilename = document.getElementById('lc-media-filename');
  const lcReplyFeedback = document.getElementById('lc-reply-feedback');
  const lcOptToggleBtn = document.getElementById('lc-opt-toggle-btn');

  let lcState = {
    filter: 'all',
    q: '',
    leadId: null,
    phone: '',
    contact: null,
    lastOutboundId: null,
  };

  function formatTick(status) {
    if (status === 'READ') return { txt: '✓✓ Read', cls: 'lc-tick read' };
    if (status === 'DELIVERED') return { txt: '✓✓ Delivered', cls: 'lc-tick' };
    if (status === 'SENT') return { txt: '✓ Sent', cls: 'lc-tick' };
    if (status === 'FAILED') return { txt: '✕ Failed', cls: 'lc-tick failed' };
    if (status === 'QUEUED') return { txt: '⏱ Queued', cls: 'lc-tick' };
    if (status === 'SKIPPED') return { txt: '⊘ Skipped', cls: 'lc-tick failed' };
    return { txt: status || '', cls: 'lc-tick' };
  }

  function buildBubbleNode(m) {
    const isIn = m.direction === 'INBOUND';
    const row = el('div', { className: 'lc-bubble-row ' + (isIn ? 'inbound' : 'outbound') });
    const bubble = el('div', { className: 'lc-bubble' });

    if (m.media_type === 'IMAGE' && safeUrl(m.media_url)) {
      const mWrap = el('div', { className: 'wa-bubble-media' });
      mWrap.appendChild(el('img', { src: safeUrl(m.media_url), alt: 'WhatsApp image', loading: 'lazy' }));
      bubble.appendChild(mWrap);
    } else if (m.media_type && m.media_type !== 'NONE' && safeUrl(m.media_url || m.video_url)) {
      const link = el('a', {
        href: safeUrl(m.media_url || m.video_url),
        target: '_blank',
        rel: 'noopener noreferrer',
        className: 'wa-bubble-video-pill',
        style: { color: 'inherit', textDecoration: 'none', marginBottom: '6px', marginTop: '0' },
      }, (m.media_type === 'DOCUMENT' ? '📄 Open Document ↗' : '🎬 Open Video ↗'));
      bubble.appendChild(link);
    }

    if (m.header_text) bubble.appendChild(el('div', { className: 'lc-bubble-header' }, m.header_text));
    bubble.appendChild(el('div', null, m.body_text || ''));
    if (m.footer_text) bubble.appendChild(el('div', { className: 'lc-bubble-footer' }, m.footer_text));

    if (Array.isArray(m.buttons) && m.buttons.length) {
      const btnsDiv = el('div', { className: 'lc-bubble-buttons' });
      renderWaButtons(btnsDiv, m.buttons);
      bubble.appendChild(btnsDiv);
    }

    if (m.error_message) {
      bubble.appendChild(el('div', { style: { marginTop: '5px', fontSize: '0.74rem', color: '#fda4af' } }, '⚠ ' + m.error_message));
    }

    const meta = el('div', { className: 'lc-bubble-meta' });
    if (m.wa_meta_template_name) meta.appendChild(el('span', null, 'TPL:' + m.wa_meta_template_name));
    meta.appendChild(el('span', null, m.time_label || ''));
    if (!isIn) {
      const tk = formatTick(m.status);
      meta.appendChild(el('span', { className: tk.cls }, tk.txt));
      if (safeUrl(m.handoff_web_url)) {
        meta.appendChild(el('a', {
          href: safeUrl(m.handoff_web_url),
          target: '_blank',
          rel: 'noopener noreferrer',
          style: { color: 'inherit', fontWeight: '800', textDecoration: 'underline' },
        }, 'wa.me ↗'));
      }
    }
    bubble.appendChild(meta);
    row.appendChild(bubble);
    return row;
  }

  function renderProfileCard(c) {
    const setTxt = (id, v) => { const n = document.getElementById(id); if (n) n.textContent = v || '—'; };
    setTxt('lc-prof-name', c.name);
    setTxt('lc-prof-phone', c.phone ? '+' + c.phone.replace(/^\+/, '') : '—');
    setTxt('lc-prof-score', c.lead_ai_score !== null && c.lead_ai_score !== undefined ? c.lead_ai_score + '/100' : '—');
    setTxt('lc-prof-status', c.lead_status || 'External Contact');
    setTxt('lc-prof-course', c.course);
    setTxt('lc-prof-city', c.location);
    setTxt('lc-prof-caller', c.assigned_caller);
    setTxt('lc-prof-inbound', c.last_inbound_at || 'No reply yet');

    const tempPill = document.getElementById('lc-prof-temp');
    if (tempPill) {
      if (c.lead_temperature) {
        tempPill.hidden = false;
        tempPill.textContent = c.lead_temperature;
        tempPill.className = 'ms-pill ' + (c.lead_temperature === 'HOT' ? 'danger' : (c.lead_temperature === 'WARM' ? 'warn' : 'accent'));
      } else {
        tempPill.hidden = true;
      }
    }
    const actionsBox = document.getElementById('lc-profile-actions');
    if (actionsBox) actionsBox.hidden = false;
    const leadLink = document.getElementById('lc-prof-lead-link');
    const compLink = document.getElementById('lc-prof-compose-link');
    if (leadLink) {
      if (c.lead_id) { leadLink.hidden = false; leadLink.href = '/leads/' + c.lead_id + '/'; }
      else leadLink.hidden = true;
    }
    if (compLink) {
      if (c.lead_id) { compLink.hidden = false; compLink.href = '?tab=compose&lead_id=' + c.lead_id; }
      else compLink.hidden = true;
    }
    if (lcOptToggleBtn) {
      lcOptToggleBtn.textContent = c.opted_out ? '✅ Re-Subscribe WhatsApp' : '🚫 Opt-Out Contact';
      lcOptToggleBtn.dataset.nextAction = c.opted_out ? 'opt_in' : 'opt_out';
    }
  }

  async function loadConversations() {
    if (!lcConvoList || !URLS.inboxConversations) return;
    try {
      const qs = new URLSearchParams({ filter: lcState.filter, q: lcState.q });
      const res = await fetch(URLS.inboxConversations + '?' + qs.toString(), { headers: { Accept: 'application/json' } });
      if (!res.ok) return;
      const data = await res.json();
      const convos = data.conversations || [];
      const pillCount = document.getElementById('pill-livechat-count');
      if (pillCount && lcState.filter === 'all' && !lcState.q) pillCount.textContent = String(convos.length);

      lcConvoList.textContent = '';
      if (!convos.length) {
        lcConvoList.appendChild(el('div', { style: { padding: '26px 14px', textAlign: 'center', color: 'var(--ms-muted)', fontSize: '0.83rem' } }, 'No conversations match this filter.'));
        return;
      }
      convos.forEach((c) => {
        const isSel = (lcState.leadId && String(c.lead_id) === String(lcState.leadId)) || (lcState.phone && c.phone === lcState.phone);
        const btn = el('button', {
          type: 'button',
          className: 'lc-convo-item' + (isSel ? ' is-selected' : ''),
          dataset: { leadId: c.lead_id || '', phone: c.phone || '', threadKey: c.thread_key || '' },
        });
        btn.appendChild(el('span', { className: 'lc-avatar', 'aria-hidden': 'true' }, (c.name || '?').slice(0, 1).toUpperCase()));
        const body = el('span', { className: 'lc-convo-body' });
        const row = el('span', { className: 'lc-convo-row' });
        row.appendChild(el('span', { className: 'lc-convo-name' }, c.name));
        row.appendChild(el('span', { className: 'lc-convo-time' }, c.last_at));
        body.appendChild(row);
        body.appendChild(el('span', { className: 'lc-convo-snippet' }, (c.last_direction === 'INBOUND' ? '← ' : '') + (c.last_message || 'WhatsApp message')));
        const tags = el('span', { className: 'lc-convo-tags' });
        if (c.within_24h) tags.appendChild(el('span', { className: 'lc-mini-tag open' }, '24h Open'));
        if (c.needs_reply) tags.appendChild(el('span', { className: 'lc-mini-tag reply' }, 'Needs Reply'));
        if (c.opted_out) tags.appendChild(el('span', { className: 'lc-mini-tag optout' }, 'Opted-Out'));
        if (c.course) tags.appendChild(el('span', { className: 'lc-mini-tag' }, c.course.slice(0, 18)));
        body.appendChild(tags);
        btn.appendChild(body);
        btn.addEventListener('click', () => openThread({ leadId: c.lead_id, phone: c.phone }));
        lcConvoList.appendChild(btn);
      });
    } catch (e) { /* noop */ }
  }

  async function openThread({ leadId, phone }) {
    if (!URLS.inboxThread) return;
    lcState.leadId = leadId || null;
    lcState.phone = phone || '';
    if (lcReplyFeedback) lcReplyFeedback.hidden = true;

    // Highlight active item in sidebar
    if (lcConvoList) {
      lcConvoList.querySelectorAll('.lc-convo-item').forEach((item) => {
        const match = (leadId && item.dataset.leadId === String(leadId)) || (phone && item.dataset.phone === phone);
        item.classList.toggle('is-selected', Boolean(match));
      });
    }

    const qs = new URLSearchParams();
    if (leadId) qs.set('lead_id', String(leadId));
    if (phone) qs.set('phone', String(phone));
    try {
      const res = await fetch(URLS.inboxThread + '?' + qs.toString(), { headers: { Accept: 'application/json' } });
      const data = await res.json();
      if (!res.ok) {
        showBanner(lcReplyFeedback, false, data.error || 'Could not load conversation.');
        return;
      }
      const c = data.contact;
      lcState.contact = c;
      lcState.leadId = c.lead_id;
      lcState.phone = c.phone;

      if (lcActiveName) lcActiveName.textContent = c.name || c.phone;
      if (lcActiveSub) lcActiveSub.textContent = [c.phone ? '+' + c.phone : '', c.course, c.lead_status].filter(Boolean).join(' · ') || 'WhatsApp Contact';
      if (lcWindowPill) {
        lcWindowPill.hidden = false;
        lcWindowPill.textContent = (c.within_24h ? '🟢 ' : '🟠 ') + c.window_label;
        lcWindowPill.className = 'lc-window-pill ' + (c.within_24h ? 'is-open' : 'is-closed');
      }
      if (lcOpenWame) {
        if (safeUrl(c.wa_web_link)) { lcOpenWame.hidden = false; lcOpenWame.href = safeUrl(c.wa_web_link); }
        else lcOpenWame.hidden = true;
      }
      if (lcRefreshBtn) lcRefreshBtn.hidden = false;
      if (lcSimBar) lcSimBar.hidden = false;

      if (lcReplyInput) {
        lcReplyInput.disabled = false;
        lcReplyInput.placeholder = c.opted_out
          ? 'Contact is opted out (re-subscribe on right panel to message)...'
          : (c.within_24h ? 'Type a freeform WhatsApp reply (Enter to send)...' : '24h window closed — pick an Approved Template above or type reply for Sandbox/Manual...');
      }
      if (lcSendBtn) lcSendBtn.disabled = false;

      renderProfileCard(c);

      // Render bubbles
      lcFeed.textContent = '';
      lcState.lastOutboundId = null;
      const msgs = data.messages || [];
      if (!msgs.length) {
        lcFeed.appendChild(el('div', {
          style: { margin: 'auto', padding: '14px 18px', borderRadius: '12px', background: 'rgba(15,23,42,0.55)', color: '#e2e8f0', fontSize: '0.84rem', textAlign: 'center' },
        }, 'No messages with ' + (c.name || c.phone) + ' yet. Send a template or message below to begin!'));
      } else {
        msgs.forEach((m) => {
          if (m.direction === 'OUTBOUND') lcState.lastOutboundId = m.id;
          lcFeed.appendChild(buildBubbleNode(m));
        });
        lcFeed.scrollTop = lcFeed.scrollHeight;
      }
    } catch (err) {
      showBanner(lcReplyFeedback, false, 'Network error loading conversation.');
    }
  }

  // Wire initial SSR conversation buttons
  if (lcConvoList) {
    lcConvoList.querySelectorAll('.lc-convo-item').forEach((btn) => {
      btn.addEventListener('click', () => openThread({ leadId: btn.dataset.leadId || null, phone: btn.dataset.phone || '' }));
    });
  }

  if (lcFilterPills) {
    lcFilterPills.querySelectorAll('[data-lc-filter]').forEach((pill) => {
      pill.addEventListener('click', () => {
        lcFilterPills.querySelectorAll('.lc-filter-pill').forEach((p) => p.classList.remove('is-active'));
        pill.classList.add('is-active');
        lcState.filter = pill.dataset.lcFilter;
        loadConversations();
      });
    });
  }

  if (lcSearchInput) {
    let st = null;
    lcSearchInput.addEventListener('input', () => {
      clearTimeout(st);
      lcState.q = lcSearchInput.value.trim();
      st = setTimeout(loadConversations, 240);
    });
  }

  // + New Chat controls
  const lcNewToggle = document.getElementById('lc-new-chat-toggle');
  const lcNewBox = document.getElementById('lc-new-chat-box');
  if (lcNewToggle && lcNewBox) {
    lcNewToggle.addEventListener('click', () => { lcNewBox.hidden = !lcNewBox.hidden; });
  }
  wireLeadSearch(
    document.getElementById('lc-new-lead-search'),
    document.getElementById('lc-new-lead-results'),
    (lead) => {
      if (lcNewBox) lcNewBox.hidden = true;
      openThread({ leadId: lead.id, phone: lead.phone });
    },
  );
  const lcOpenPhoneBtn = document.getElementById('lc-open-phone-btn');
  if (lcOpenPhoneBtn) {
    lcOpenPhoneBtn.addEventListener('click', () => {
      const inp = document.getElementById('lc-new-phone-input');
      const phone = (inp && inp.value || '').trim();
      if (!phone) return;
      if (lcNewBox) lcNewBox.hidden = true;
      openThread({ leadId: null, phone });
    });
  }

  if (lcRefreshBtn) {
    lcRefreshBtn.addEventListener('click', () => {
      if (lcState.leadId || lcState.phone) openThread({ leadId: lcState.leadId, phone: lcState.phone });
      loadConversations();
    });
  }

  if (lcTemplateSelect && lcReplyInput) {
    lcTemplateSelect.addEventListener('change', () => {
      const t = templatesMap.get(lcTemplateSelect.value);
      if (t && !lcReplyInput.value.trim()) {
        lcReplyInput.value = t.body_text || '';
      }
    });
  }

  if (lcMediaFile && lcMediaFilename) {
    lcMediaFile.addEventListener('change', () => {
      const f = lcMediaFile.files && lcMediaFile.files[0];
      lcMediaFilename.textContent = f ? '📎 ' + f.name : '';
    });
  }

  if (lcReplyInput && lcReplyForm) {
    lcReplyInput.addEventListener('keydown', (e) => {
      if (e.key === 'Enter' && !e.shiftKey) {
        e.preventDefault();
        lcReplyForm.requestSubmit();
      }
    });
  }

  if (lcReplyForm) {
    lcReplyForm.addEventListener('submit', async (e) => {
      e.preventDefault();
      if (!lcState.leadId && !lcState.phone) return;
      const body = (lcReplyInput && lcReplyInput.value || '').trim();
      const tplId = lcTemplateSelect ? lcTemplateSelect.value : '';
      const file = lcMediaFile && lcMediaFile.files && lcMediaFile.files[0];
      if (!body && !tplId && !file) return;

      lcSendBtn.disabled = true;
      const oldTxt = lcSendBtn.textContent;
      lcSendBtn.textContent = 'Sending...';
      try {
        const fd = new FormData();
        if (lcState.leadId) fd.append('lead_id', String(lcState.leadId));
        if (lcState.phone) fd.append('phone', lcState.phone);
        if (lcState.contact && lcState.contact.name) fd.append('recipient_name', lcState.contact.name);
        if (tplId) fd.append('template_id', tplId);
        if (body) fd.append('body_text', body);
        if (file) fd.append('media_file', file);

        const res = await fetch(URLS.inboxReply, {
          method: 'POST',
          headers: { 'X-CSRFToken': csrfToken() },
          body: fd,
        });
        const data = await res.json();
        if (!res.ok) {
          showBanner(lcReplyFeedback, false, data.error || 'Failed to send message.');
        } else {
          if (lcReplyInput) lcReplyInput.value = '';
          if (lcTemplateSelect) lcTemplateSelect.value = '';
          if (lcMediaFile) lcMediaFile.value = '';
          if (lcMediaFilename) lcMediaFilename.textContent = '';
          const m = data.message;
          if (data.ok) {
            showBanner(lcReplyFeedback, true, '✓ Sent via ' + m.provider_name + ' (' + m.status_display + ')', m.handoff_web_url, 'Open real WhatsApp (wa.me) ↗');
          } else {
            showBanner(lcReplyFeedback, false, m.error_message || ('Status: ' + m.status_display));
          }
          await openThread({ leadId: lcState.leadId, phone: lcState.phone });
          await loadConversations();
        }
      } catch (err) {
        showBanner(lcReplyFeedback, false, 'Network error sending reply.');
      } finally {
        lcSendBtn.disabled = false;
        lcSendBtn.textContent = oldTxt;
      }
    });
  }

  // Sandbox Simulator buttons (Inbound Reply + Mark Last Read)
  if (lcSimBar) {
    lcSimBar.querySelectorAll('[data-sim-reply]').forEach((btn) => {
      btn.addEventListener('click', async () => {
        if (!lcState.phone && !lcState.leadId) return;
        btn.disabled = true;
        try {
          const res = await fetch(URLS.inboxSimulate, {
            method: 'POST',
            headers: { 'Content-Type': 'application/json', 'X-CSRFToken': csrfToken() },
            body: JSON.stringify({ lead_id: lcState.leadId, phone: lcState.phone, text: btn.dataset.simReply }),
          });
          const data = await res.json();
          if (res.ok) {
            showBanner(lcReplyFeedback, true, '🧪 Simulated inbound reply "' + btn.dataset.simReply + '" (24h window updated, opt-outs=' + (data.opt_outs || 0) + ', campaign replies=' + (data.campaign_replies || 0) + ').');
            await openThread({ leadId: lcState.leadId, phone: lcState.phone });
            await loadConversations();
          } else {
            showBanner(lcReplyFeedback, false, data.error || 'Simulation failed.');
          }
        } finally {
          btn.disabled = false;
        }
      });
    });

    const simReadBtn = document.getElementById('lc-sim-read-btn');
    if (simReadBtn) {
      simReadBtn.addEventListener('click', async () => {
        if (!lcState.lastOutboundId) {
          showBanner(lcReplyFeedback, false, 'Send an outbound message first to simulate Read ✓✓ ticks.');
          return;
        }
        simReadBtn.disabled = true;
        try {
          const res = await fetch(URLS.inboxSimulate, {
            method: 'POST',
            headers: { 'Content-Type': 'application/json', 'X-CSRFToken': csrfToken() },
            body: JSON.stringify({ log_id: lcState.lastOutboundId, mark_status: 'read' }),
          });
          if (res.ok) {
            showBanner(lcReplyFeedback, true, '✓✓ Simulated WhatsApp Read receipt on latest outbound message!');
            await openThread({ leadId: lcState.leadId, phone: lcState.phone });
          }
        } finally {
          simReadBtn.disabled = false;
        }
      });
    }
  }

  // Opt-out / Re-subscribe toggle inside Live Chat & Compliance Table
  async function toggleOpt(channel, action, { leadId, phone, email }) {
    const res = await fetch(URLS.optToggle, {
      method: 'POST',
      headers: { 'Content-Type': 'application/json', 'X-CSRFToken': csrfToken() },
      body: JSON.stringify({ channel, action, lead_id: leadId || null, phone: phone || '', email: email || '' }),
    });
    return res.json();
  }

  if (lcOptToggleBtn) {
    lcOptToggleBtn.addEventListener('click', async () => {
      if (!lcState.contact) return;
      const nextAct = lcOptToggleBtn.dataset.nextAction || 'opt_out';
      lcOptToggleBtn.disabled = true;
      try {
        const data = await toggleOpt('WHATSAPP', nextAct, { leadId: lcState.leadId, phone: lcState.phone });
        if (data.ok) {
          showBanner(lcReplyFeedback, true, data.opted_out ? 'Contact opted out of WhatsApp broadcasts.' : 'Contact re-subscribed to WhatsApp!');
          await openThread({ leadId: lcState.leadId, phone: lcState.phone });
          await loadConversations();
        }
      } finally {
        lcOptToggleBtn.disabled = false;
      }
    });
  }

  document.querySelectorAll('[data-opt-resub]').forEach((btn) => {
    btn.addEventListener('click', async () => {
      btn.disabled = true;
      try {
        const data = await toggleOpt(btn.dataset.optResub, 'opt_in', {
          leadId: btn.dataset.leadId, phone: btn.dataset.phone, email: btn.dataset.email,
        });
        if (data.ok) {
          btn.textContent = '✓ Re-Subscribed';
          announce('Contact re-subscribed.');
        }
      } catch (e) { btn.disabled = false; }
    });
  });

  // Open Live Chat directly from Logs table "💬 Chat" button
  document.querySelectorAll('[data-open-livechat-phone]').forEach((btn) => {
    btn.addEventListener('click', () => {
      activateTab('livechat', true);
      openThread({ leadId: btn.dataset.openLivechatLead || null, phone: btn.dataset.openLivechatPhone || '' });
    });
  });

  // Auto-open preselected lead or first conversation on Live Chat tab load
  const preLeadId = root.dataset.preselectLeadId;
  if (root.dataset.initialTab === 'livechat') {
    if (preLeadId) {
      openThread({ leadId: preLeadId, phone: '' });
    } else if (lcConvoList) {
      const firstItem = lcConvoList.querySelector('.lc-convo-item');
      if (firstItem) openThread({ leadId: firstItem.dataset.leadId || null, phone: firstItem.dataset.phone || '' });
    }
  }

  // ========================================================================
  // 3. AiSensy 4-Step Broadcast Wizard, Safe Audience Modes & Pre-Launch Test
  // ========================================================================
  const campForm = document.getElementById('msg-campaign-form');
  let bcStep = 1;
  let lastReachData = { total_leads: 0, whatsapp_reachable: 0, email_reachable: 0 };
  let uploadedCsvText = '';

  function setBroadcastStep(stepNum) {
    bcStep = Math.max(1, Math.min(4, Number(stepNum) || 1));
    document.querySelectorAll('.bc-step-pane').forEach((pane) => {
      pane.hidden = Number(pane.dataset.bcPane) !== bcStep;
    });
    document.querySelectorAll('.bc-step-btn').forEach((btn) => {
      const n = Number(btn.dataset.bcStep);
      btn.classList.toggle('is-active', n === bcStep);
      btn.classList.toggle('is-done', n < bcStep);
    });
    if (bcStep === 3) scheduleBroadcastPreview();
    if (bcStep === 4) updateBroadcastReview();
  }

  document.querySelectorAll('[data-bc-step]').forEach((btn) => {
    btn.addEventListener('click', () => setBroadcastStep(btn.dataset.bcStep));
  });
  document.querySelectorAll('[data-bc-goto]').forEach((btn) => {
    btn.addEventListener('click', () => setBroadcastStep(btn.dataset.bcGoto));
  });

  function getSelectedAudienceMode() {
    const checked = campForm && campForm.querySelector('input[name="audience_mode"]:checked');
    return checked ? checked.value : 'crm_segment';
  }

  function syncAudienceModeUI() {
    const mode = getSelectedAudienceMode();
    const crmWrap = document.getElementById('bc-crm-filters-wrap');
    if (crmWrap) crmWrap.hidden = mode !== 'crm_segment';
  }

  function updateBroadcastReview() {
    if (!campForm) return;
    const setT = (id, v) => { const n = document.getElementById(id); if (n) n.textContent = v; };
    const ch = (campForm.querySelector('input[name="channel"]:checked') || {}).value || 'WHATSAPP';
    const mode = getSelectedAudienceMode();
    const modeLabels = { crm_segment: '🎯 CRM Lead Segment', csv_manual: '📄 CSV / Manual ONLY (0 CRM leads)', retarget: '🔁 Retarget Campaign Segment' };
    setT('bc-rev-name', (document.getElementById('camp-name') || {}).value || '(Untitled Campaign)');
    setT('bc-rev-channel', ch);
    setT('bc-rev-mode', modeLabels[mode] || mode);
    const reachNum = ch === 'EMAIL' ? lastReachData.email_reachable : (ch === 'WHATSAPP' ? lastReachData.whatsapp_reachable : lastReachData.total_leads);
    setT('bc-rev-reach', reachNum + ' reachable (' + lastReachData.total_leads + ' matched)');
    const metaName = (document.getElementById('camp-meta-name') || {}).value;
    const tplSel = document.getElementById('camp-template');
    const tplLabel = tplSel && tplSel.selectedOptions[0] ? tplSel.selectedOptions[0].textContent : 'Custom';
    setT('bc-rev-template', metaName ? metaName + ' · ' + tplLabel : tplLabel);
    setT('bc-rev-throttle', ((document.getElementById('camp-throttle') || {}).value || '45') + ' msg/min');
  }

  let reachTimer = null;
  async function updateAudienceReach() {
    if (!campForm || !URLS.audiencePreview) return;
    syncAudienceModeUI();
    const mode = getSelectedAudienceMode();
    const temps = Array.from(campForm.querySelectorAll('input[name="temperatures"]:checked')).map((i) => i.value);
    const statuses = Array.from(campForm.querySelectorAll('input[name="statuses"]:checked')).map((i) => i.value);
    const val = (id) => (document.getElementById(id) ? document.getElementById(id).value : '');
    const pasted = val('camp-extra');
    const combinedExtra = uploadedCsvText ? (uploadedCsvText + '\n' + pasted).trim() : pasted;

    try {
      const res = await fetch(URLS.audiencePreview, {
        method: 'POST',
        headers: { 'Content-Type': 'application/json', 'X-CSRFToken': csrfToken() },
        body: JSON.stringify({
          audience_mode: mode,
          temperatures: temps.join(','),
          statuses: statuses.join(','),
          min_score: val('camp-min-score'),
          max_score: val('camp-max-score'),
          service_id: val('camp-service'),
          import_batch_id: val('camp-batch'),
          assigned_caller_id: val('camp-caller'),
          source: val('camp-source'),
          q: val('camp-q'),
          lead_ids: val('camp-lead-ids'),
          extra_recipients: combinedExtra,
        }),
      });
      if (!res.ok) return;
      const data = await res.json();
      lastReachData = data;
      const setT = (id, v) => { const n = document.getElementById(id); if (n) n.textContent = v; };
      setT('reach-total', data.total_leads);
      setT('reach-wa', data.whatsapp_reachable);
      setT('reach-em', data.email_reachable);
      setT('reach-optout', data.whatsapp_opted_out + ' WA / ' + data.email_opted_out + ' Em');
      updateBroadcastReview();
    } catch (e) { /* noop */ }
  }

  if (campForm) {
    campForm.querySelectorAll('[data-audience-filter], input[name="audience_mode"]').forEach((ctrl) => {
      ctrl.addEventListener('change', () => { clearTimeout(reachTimer); reachTimer = setTimeout(updateAudienceReach, 150); });
      if (ctrl.tagName === 'INPUT' || ctrl.tagName === 'TEXTAREA') {
        ctrl.addEventListener('input', () => { clearTimeout(reachTimer); reachTimer = setTimeout(updateAudienceReach, 280); });
      }
    });

    const csvInput = document.getElementById('camp-csv-file');
    if (csvInput) {
      csvInput.addEventListener('change', () => {
        const f = csvInput.files && csvInput.files[0];
        if (!f) { uploadedCsvText = ''; updateAudienceReach(); return; }
        // Auto-select CSV/Manual ONLY mode for safety when user uploads a CSV!
        const csvRadio = document.getElementById('aud-mode-csv');
        if (csvRadio) csvRadio.checked = true;
        const reader = new FileReader();
        reader.onload = () => {
          uploadedCsvText = String(reader.result || '').slice(0, 400000);
          updateAudienceReach();
        };
        reader.readAsText(f);
      });
    }

    // Confirm before launching to large audiences (>50 leads)
    campForm.addEventListener('submit', (e) => {
      const submitter = e.submitter;
      if (submitter && submitter.value === 'launch' && lastReachData.total_leads > 50) {
        if (!window.confirm('Launch broadcast to ' + lastReachData.total_leads + ' matched contacts? Click OK to proceed.')) {
          e.preventDefault();
        }
      }
    });
    syncAudienceModeUI();
  }

  // Broadcast Step 3 Template Auto-Fill & Live WhatsApp Preview
  const campTemplateSel = document.getElementById('camp-template');
  let bcPreviewTimer = null;
  function scheduleBroadcastPreview() {
    clearTimeout(bcPreviewTimer);
    bcPreviewTimer = setTimeout(runBroadcastPreview, 200);
  }

  async function runBroadcastPreview() {
    if (!URLS.renderPreview || !campForm) return;
    const val = (id) => (document.getElementById(id) ? document.getElementById(id).value : '');
    try {
      const res = await fetch(URLS.renderPreview, {
        method: 'POST',
        headers: { 'Content-Type': 'application/json', 'X-CSRFToken': csrfToken() },
        body: JSON.stringify({
          template_id: val('camp-template'),
          subject: val('camp-subject'),
          body_text: val('camp-body'),
          media_asset_id: val('camp-media'),
          video_url: val('camp-video-url'),
          cta_label: val('camp-cta-label'),
          cta_url: val('camp-cta-url'),
        }),
      });
      if (!res.ok) return;
      const data = await res.json();
      const hdr = document.getElementById('bc-wa-preview-header');
      const txt = document.getElementById('bc-wa-preview-text');
      const ftr = document.getElementById('bc-wa-preview-footer');
      const btns = document.getElementById('bc-wa-preview-buttons');
      const med = document.getElementById('bc-wa-preview-media');

      if (hdr) { hdr.hidden = !data.header_text; hdr.textContent = data.header_text || ''; }
      if (txt) txt.textContent = data.body_text || 'Pick a template or type your broadcast body...';
      if (ftr) { ftr.hidden = !data.footer_text; ftr.textContent = data.footer_text || ''; }
      renderWaButtons(btns, data.buttons || []);
      if (med) {
        med.textContent = '';
        if (safeUrl(data.image_url)) {
          med.hidden = false;
          med.appendChild(el('img', { src: safeUrl(data.image_url), alt: 'Header preview' }));
        } else if (data.asset_title) {
          med.hidden = false;
          med.appendChild(el('div', { style: { padding: '8px 10px', fontSize: '0.78rem', fontWeight: '700' } }, '📎 ' + data.asset_title));
        } else {
          med.hidden = true;
        }
      }
    } catch (e) { /* noop */ }
  }

  if (campTemplateSel) {
    campTemplateSel.addEventListener('change', () => {
      const t = templatesMap.get(campTemplateSel.value);
      if (t) {
        const setV = (id, v) => { const n = document.getElementById(id); if (n) n.value = v || ''; };
        setV('camp-subject', t.subject);
        setV('camp-body', t.body_text);
        setV('camp-media', t.media_asset_id);
        setV('camp-video-url', t.video_url);
        setV('camp-cta-label', t.cta_label);
        setV('camp-cta-url', t.cta_url);
        setV('camp-meta-name', t.wa_meta_template_name);
        setV('camp-meta-lang', t.wa_meta_language || 'en');
        setV('camp-meta-vars', (t.wa_meta_body_vars || []).join(', '));
      }
      scheduleBroadcastPreview();
    });
  }

  ['camp-body', 'camp-subject', 'camp-media', 'camp-video-url', 'camp-cta-label', 'camp-cta-url'].forEach((id) => {
    const n = document.getElementById(id);
    if (n) {
      n.addEventListener('input', scheduleBroadcastPreview);
      n.addEventListener('change', scheduleBroadcastPreview);
    }
  });

  // Step 4: Send Live Test Preview to Manager Phone BEFORE Launching Broadcast
  const bcSendTestBtn = document.getElementById('bc-send-test-btn');
  if (bcSendTestBtn && campForm) {
    bcSendTestBtn.addEventListener('click', async () => {
      const banner = document.getElementById('bc-test-banner');
      const val = (id) => (document.getElementById(id) ? document.getElementById(id).value : '');
      const ch = (campForm.querySelector('input[name="channel"]:checked') || {}).value || 'WHATSAPP';
      bcSendTestBtn.disabled = true;
      bcSendTestBtn.textContent = 'Sending Test...';
      try {
        const res = await fetch(URLS.campaignTest, {
          method: 'POST',
          headers: { 'Content-Type': 'application/json', 'X-CSRFToken': csrfToken() },
          body: JSON.stringify({
            channel: ch,
            test_phone: val('bc-test-phone'),
            test_email: val('bc-test-email'),
            template_id: val('camp-template'),
            subject: val('camp-subject'),
            body_text: val('camp-body'),
            media_asset_id: val('camp-media'),
            video_url: val('camp-video-url'),
            cta_label: val('camp-cta-label'),
            cta_url: val('camp-cta-url'),
            wa_meta_template_name: val('camp-meta-name'),
            wa_meta_language: val('camp-meta-lang'),
            wa_meta_body_vars: val('camp-meta-vars'),
          }),
        });
        const data = await res.json();
        if (res.ok && data.ok) {
          showBanner(banner, true, '✓ Live test sent via ' + data.provider + ' (' + data.status + ')!', data.handoff_web_url, 'Preview on real WhatsApp (wa.me) ↗');
        } else {
          showBanner(banner, false, data.error || data.error_message || 'Test preview failed.');
        }
      } catch (err) {
        showBanner(banner, false, 'Network error sending test.');
      } finally {
        bcSendTestBtn.disabled = false;
        bcSendTestBtn.textContent = '📲 Send Live Test';
      }
    });
  }

  // Clear Retarget Banner
  const bcClearRetargetBtn = document.getElementById('bc-clear-retarget-btn');
  if (bcClearRetargetBtn) {
    bcClearRetargetBtn.addEventListener('click', () => {
      const b = document.getElementById('bc-retarget-banner');
      if (b) b.hidden = true;
      ['camp-lead-ids', 'camp-source-campaign-id', 'camp-retarget-segment'].forEach((id) => {
        const n = document.getElementById(id); if (n) n.value = '';
      });
      const crmRadio = document.getElementById('aud-mode-crm');
      if (crmRadio) crmRadio.checked = true;
      updateAudienceReach();
    });
  }

  // ========================================================================
  // 4. AiSensy Campaign Analytics & 1-Click Retargeting Modal
  // ========================================================================
  const caDialog = document.getElementById('msg-campaign-analytics-dialog');
  let caState = { analyticsUrl: '', retargetUrl: '', actionUrl: '', status: '', q: '' };

  async function loadCampaignAnalytics() {
    if (!caDialog || !caState.analyticsUrl) return;
    const qs = new URLSearchParams();
    if (caState.status) qs.set('status', caState.status);
    if (caState.q) qs.set('q', caState.q);
    try {
      const res = await fetch(caState.analyticsUrl + '?' + qs.toString(), { headers: { Accept: 'application/json' } });
      if (!res.ok) return;
      const data = await res.json();
      const c = data.campaign;
      const f = data.funnel;

      const title = document.getElementById('ca-dialog-title');
      const sub = document.getElementById('ca-dialog-sub');
      if (title) title.textContent = c.name;
      if (sub) sub.textContent = c.channel_display + ' · ' + c.status_display + ' · Template: ' + c.template_name + ' · ' + c.created_at;

      const retryBtn = document.getElementById('ca-retry-failed-btn');
      if (retryBtn) retryBtn.hidden = !(f.failed > 0);

      // 6-Tile Funnel
      const grid = document.getElementById('ca-funnel-grid');
      if (grid) {
        grid.textContent = '';
        const tiles = [
          ['Total', f.total, f.queued + ' queued'],
          ['Sent', f.sent_total, '100% base'],
          ['Delivered', f.delivered_total, f.delivery_rate + '% delivery'],
          ['Read / Open', f.read_total, f.read_rate + '% read rate'],
          ['Replied', f.replied_total, f.reply_rate + '% reply rate'],
          ['Failed / Skip', f.failed, f.skipped + ' skipped'],
        ];
        tiles.forEach(([lbl, val, sm]) => {
          const tile = el('div', { className: 'ca-funnel-tile' });
          tile.appendChild(el('span', null, lbl));
          tile.appendChild(el('strong', null, val));
          tile.appendChild(el('small', null, sm));
          grid.appendChild(tile);
        });
      }

      // Retarget segment counts
      const segs = data.retarget_segments || {};
      document.querySelectorAll('[data-seg-count]').forEach((sp) => {
        sp.textContent = String(segs[sp.dataset.segCount] || 0);
      });

      // Error breakdown
      const errWrap = document.getElementById('ca-errors-wrap');
      const errList = document.getElementById('ca-errors-list');
      if (errWrap && errList) {
        errList.textContent = '';
        const errs = data.error_breakdown || [];
        errWrap.hidden = !errs.length;
        errs.forEach((er) => {
          errList.appendChild(el('span', { className: 'ms-pill danger' }, (er.error_code || 'ERROR') + ': ' + (er.error_message || 'Failed').slice(0, 60) + ' (' + er.count + ')'));
        });
      }

      // Recipient delivery table
      const tbody = document.getElementById('ca-recipients-tbody');
      if (tbody) {
        tbody.textContent = '';
        const rows = data.recipients || [];
        if (!rows.length) {
          const tr = el('tr');
          tr.appendChild(el('td', { colspan: '5', style: { textAlign: 'center', color: 'var(--ms-muted)', padding: '20px' } }, 'No recipients match this filter.'));
          tbody.appendChild(tr);
        } else {
          rows.forEach((r) => {
            const tr = el('tr');
            tr.appendChild(el('th', { scope: 'row' }, r.name));
            tr.appendChild(el('td', null, r.phone || r.email || '—'));
            const stCls = (r.status === 'READ' || r.status === 'DELIVERED') ? 'ok' : (r.status === 'FAILED' ? 'danger' : 'accent');
            const stTd = el('td');
            stTd.appendChild(el('span', { className: 'ms-pill ' + stCls }, r.status_display));
            tr.appendChild(stTd);
            tr.appendChild(el('td', null, r.replied ? '✓ Replied' : '—'));
            const info = r.error_message ? ('⚠ ' + r.error_message) : ([r.sent_at && ('Sent ' + r.sent_at), r.delivered_at && ('Del ' + r.delivered_at), r.read_at && ('Read ' + r.read_at)].filter(Boolean).join(' · ') || 'Queued');
            tr.appendChild(el('td', { className: 'msg-hint' }, info));
            tbody.appendChild(tr);
          });
        }
      }
    } catch (e) { /* noop */ }
  }

  document.querySelectorAll('[data-open-analytics]').forEach((btn) => {
    btn.addEventListener('click', () => {
      if (!caDialog) return;
      caState = {
        analyticsUrl: btn.dataset.openAnalytics,
        retargetUrl: btn.dataset.retargetUrl,
        actionUrl: btn.dataset.actionUrl,
        status: '',
        q: '',
      };
      const expLink = document.getElementById('ca-export-link');
      if (expLink && safeUrl(btn.dataset.exportUrl)) expLink.href = safeUrl(btn.dataset.exportUrl);
      const sInp = document.getElementById('ca-search-input');
      if (sInp) sInp.value = '';
      document.querySelectorAll('#ca-status-filters .lc-filter-pill').forEach((p, idx) => p.classList.toggle('is-active', idx === 0));
      caDialog.showModal();
      loadCampaignAnalytics();
    });
  });

  document.querySelectorAll('#ca-status-filters [data-ca-status]').forEach((pill) => {
    pill.addEventListener('click', () => {
      document.querySelectorAll('#ca-status-filters .lc-filter-pill').forEach((p) => p.classList.remove('is-active'));
      pill.classList.add('is-active');
      caState.status = pill.dataset.caStatus;
      loadCampaignAnalytics();
    });
  });

  const caSearchInp = document.getElementById('ca-search-input');
  if (caSearchInp) {
    let t = null;
    caSearchInp.addEventListener('input', () => {
      clearTimeout(t);
      caState.q = caSearchInp.value.trim();
      t = setTimeout(loadCampaignAnalytics, 240);
    });
  }

  // 1-Click AiSensy Retargeting inside Analytics Modal
  document.querySelectorAll('[data-retarget-seg]').forEach((btn) => {
    btn.addEventListener('click', async () => {
      if (!caState.retargetUrl) return;
      btn.disabled = true;
      try {
        const res = await fetch(caState.retargetUrl, {
          method: 'POST',
          headers: { 'Content-Type': 'application/json', 'X-CSRFToken': csrfToken() },
          body: JSON.stringify({ segment: btn.dataset.retargetSeg }),
        });
        const data = await res.json();
        if (!res.ok || !data.count) {
          announce(data.error || '0 contacts found in this retarget segment.');
          window.alert(data.error || '0 contacts found in "' + btn.dataset.retargetSeg + '" segment.');
          return;
        }
        if (caDialog) caDialog.close();
        const setV = (id, v) => { const n = document.getElementById(id); if (n) n.value = v || ''; };
        setV('camp-name', data.suggested_name);
        setV('camp-lead-ids', data.lead_ids_csv);
        setV('camp-extra', data.extra_recipients);
        setV('camp-source-campaign-id', data.source_campaign_id);
        setV('camp-retarget-segment', data.segment);
        const rtRadio = document.getElementById('aud-mode-retarget');
        if (rtRadio) rtRadio.checked = true;
        const banner = document.getElementById('bc-retarget-banner');
        const sum = document.getElementById('bc-retarget-summary');
        if (banner && sum) {
          banner.hidden = false;
          sum.textContent = data.count + ' contacts from "' + data.source_campaign_name + '" (' + data.segment_label + ')';
        }
        activateTab('campaigns', true);
        await updateAudienceReach();
        setBroadcastStep(3);
        const campCard = document.getElementById('msg-campaign-form');
        if (campCard) campCard.scrollIntoView({ behavior: 'smooth', block: 'start' });
      } finally {
        btn.disabled = false;
      }
    });
  });

  const caRetryFailedBtn = document.getElementById('ca-retry-failed-btn');
  if (caRetryFailedBtn) {
    caRetryFailedBtn.addEventListener('click', async () => {
      if (!caState.actionUrl) return;
      caRetryFailedBtn.disabled = true;
      try {
        const res = await fetch(caState.actionUrl, {
          method: 'POST',
          headers: { 'Content-Type': 'application/json', 'X-CSRFToken': csrfToken() },
          body: JSON.stringify({ action: 'retry_failed' }),
        });
        if (res.ok) await loadCampaignAnalytics();
      } finally {
        caRetryFailedBtn.disabled = false;
      }
    });
  }

  // Campaign Row Controls (Launch Draft / Run / Pause / Resume / Retry Failed / Cancel)
  document.querySelectorAll('[data-campaign-action]').forEach((btn) => {
    btn.addEventListener('click', async () => {
      const action = btn.dataset.campaignAction;
      if (action === 'cancel' && !window.confirm('Cancel remaining queued messages in this campaign?')) return;
      btn.disabled = true;
      try {
        const res = await fetch(btn.dataset.url, {
          method: 'POST',
          headers: { 'Content-Type': 'application/json', 'X-CSRFToken': csrfToken() },
          body: JSON.stringify({ action }),
        });
        const data = await res.json();
        if (res.ok) {
          announce('Campaign updated: ' + data.status_display);
          window.location.reload();
        } else {
          window.alert(data.error || 'Action failed.');
          btn.disabled = false;
        }
      } catch (err) {
        btn.disabled = false;
      }
    });
  });

  // ========================================================================
  // 5. 1:1 Compose Live AJAX Lead Search + Live Dual Preview
  // ========================================================================
  const composeForm = document.getElementById('msg-compose-form');
  const composeLeadSel = document.getElementById('compose-lead');
  const composeTplSel = document.getElementById('compose-template');
  const composeWinPill = document.getElementById('compose-wa-window-pill');

  wireLeadSearch(
    document.getElementById('compose-lead-search'),
    document.getElementById('compose-lead-results'),
    (lead) => {
      const inp = document.getElementById('compose-lead-search');
      if (inp) inp.value = lead.name + (lead.phone ? ' (' + lead.phone + ')' : '');
      if (composeLeadSel) {
        let opt = composeLeadSel.querySelector('option[value="' + lead.id + '"]');
        if (!opt) {
          opt = el('option', { value: String(lead.id), dataset: { name: lead.name, phone: lead.phone, email: lead.email } }, lead.name + ' · ' + lead.phone);
          composeLeadSel.appendChild(opt);
        }
        composeLeadSel.value = String(lead.id);
      }
      const setV = (id, v) => { const n = document.getElementById(id); if (n) n.value = v || ''; };
      setV('compose-name', lead.name);
      setV('compose-phone', lead.phone);
      setV('compose-email', lead.email);
      scheduleComposePreview();
    },
  );

  if (composeLeadSel) {
    composeLeadSel.addEventListener('change', () => {
      const opt = composeLeadSel.options[composeLeadSel.selectedIndex];
      if (opt && opt.value) {
        const setV = (id, v) => { const n = document.getElementById(id); if (n) n.value = v || ''; };
        setV('compose-name', opt.dataset.name);
        setV('compose-phone', opt.dataset.phone);
        setV('compose-email', opt.dataset.email);
      }
      scheduleComposePreview();
    });
  }

  if (composeTplSel) {
    composeTplSel.addEventListener('change', () => {
      const t = templatesMap.get(composeTplSel.value);
      if (t) {
        const setV = (id, v) => { const n = document.getElementById(id); if (n) n.value = v || ''; };
        setV('compose-subject', t.subject);
        setV('compose-body', t.body_text);
        setV('compose-media', t.media_asset_id);
        setV('compose-image-url', t.image_url);
        setV('compose-video-url', t.video_url);
        setV('compose-cta-label', t.cta_label);
        setV('compose-cta-url', t.cta_url);
        setV('compose-meta-tpl', t.wa_meta_template_name);
        setV('compose-meta-lang', t.wa_meta_language || 'en');
      }
      scheduleComposePreview();
    });
  }

  let composePreviewTimer = null;
  function scheduleComposePreview() {
    clearTimeout(composePreviewTimer);
    composePreviewTimer = setTimeout(runComposePreview, 220);
  }

  async function runComposePreview() {
    if (!composeForm || !URLS.renderPreview) return;
    const val = (id) => (document.getElementById(id) ? document.getElementById(id).value : '');
    try {
      const res = await fetch(URLS.renderPreview, {
        method: 'POST',
        headers: { 'Content-Type': 'application/json', 'X-CSRFToken': csrfToken() },
        body: JSON.stringify({
          lead_id: val('compose-lead'),
          template_id: val('compose-template'),
          recipient_name: val('compose-name'),
          recipient_phone: val('compose-phone'),
          subject: val('compose-subject'),
          body_text: val('compose-body'),
          media_asset_id: val('compose-media'),
          image_url: val('compose-image-url'),
          video_url: val('compose-video-url'),
          cta_label: val('compose-cta-label'),
          cta_url: val('compose-cta-url'),
        }),
      });
      if (!res.ok) return;
      const data = await res.json();

      if (composeWinPill && data.wa_state && (val('compose-lead') || val('compose-phone'))) {
        composeWinPill.hidden = false;
        composeWinPill.textContent = (data.wa_state.within_24h ? '🟢 ' : '🟠 ') + data.wa_state.window_label;
        composeWinPill.className = 'lc-window-pill ' + (data.wa_state.within_24h ? 'is-open' : 'is-closed');
      }

      const hdr = document.getElementById('preview-wa-header');
      const txt = document.getElementById('preview-wa-text');
      const ftr = document.getElementById('preview-wa-footer');
      const btns = document.getElementById('preview-wa-buttons');
      const med = document.getElementById('preview-wa-media');
      const vid = document.getElementById('preview-wa-video');
      const rec = document.getElementById('preview-wa-recipient');
      const sub = document.getElementById('preview-email-subject');
      const frame = document.getElementById('preview-email-frame');

      if (rec) rec.textContent = val('compose-name') ? 'To: ' + val('compose-name') + (val('compose-phone') ? ' · ' + val('compose-phone') : '') : 'Online · Official Business Account';
      if (hdr) { hdr.hidden = !data.header_text; hdr.textContent = data.header_text || ''; }
      if (txt) txt.textContent = data.body_text || 'Type your message or pick a template...';
      if (ftr) { ftr.hidden = !data.footer_text; ftr.textContent = data.footer_text || ''; }
      renderWaButtons(btns, data.buttons || []);

      if (med) {
        med.textContent = '';
        if (safeUrl(data.image_url)) {
          med.hidden = false;
          med.appendChild(el('img', { src: safeUrl(data.image_url), alt: 'Attachment preview' }));
        } else if (data.asset_type === 'DOCUMENT' && data.asset_title) {
          med.hidden = false;
          med.appendChild(el('div', { style: { padding: '8px 10px', fontSize: '0.8rem', fontWeight: '700' } }, '📄 ' + data.asset_title));
        } else {
          med.hidden = true;
        }
      }
      if (vid) {
        if (data.video_url) { vid.hidden = false; vid.textContent = '🎬 Video: ' + data.video_url; }
        else vid.hidden = true;
      }
      if (sub) sub.textContent = 'Subject: ' + (data.subject || 'Preview Subject');
      if (frame && data.email_html) frame.srcdoc = data.email_html;
    } catch (e) { /* noop */ }
  }

  if (composeForm) {
    composeForm.querySelectorAll('input, textarea, select').forEach((elItem) => {
      if (elItem.type !== 'file') {
        elItem.addEventListener('input', scheduleComposePreview);
        elItem.addEventListener('change', scheduleComposePreview);
      }
    });
    if (root.dataset.initialTab === 'compose') scheduleComposePreview();
  }

  // ========================================================================
  // 6. Template Builder Live Preview, Edit Loader, Filter & Meta WABA Sync
  // ========================================================================
  function updateTplPreview() {
    const val = (id) => (document.getElementById(id) ? document.getElementById(id).value : '');
    const hdr = document.getElementById('tpl-prev-header');
    const body = document.getElementById('tpl-prev-body');
    const ftr = document.getElementById('tpl-prev-footer');
    const btns = document.getElementById('tpl-prev-buttons');
    if (hdr) { const h = val('tpl-header-text'); hdr.hidden = !h; hdr.textContent = h; }
    if (body) body.textContent = val('tpl-body') || 'Template body preview appears here...';
    if (ftr) { const f = val('tpl-footer'); ftr.hidden = !f; ftr.textContent = f; }
    const btnList = [];
    for (let i = 1; i <= 2; i++) {
      const bt = val('tpl-btn-text-' + i).trim();
      if (bt) btnList.push({ type: val('tpl-btn-type-' + i), text: bt, url: val('tpl-btn-url-' + i) });
    }
    renderWaButtons(btns, btnList);
  }

  const tplForm = document.getElementById('tpl-builder-form');
  if (tplForm) {
    tplForm.querySelectorAll('input, textarea, select').forEach((n) => {
      n.addEventListener('input', updateTplPreview);
      n.addEventListener('change', updateTplPreview);
    });
    const resetBtn = document.getElementById('tpl-reset-btn');
    if (resetBtn) {
      resetBtn.addEventListener('click', () => {
        tplForm.reset();
        const eid = document.getElementById('tpl-edit-id');
        if (eid) eid.value = '';
        updateTplPreview();
      });
    }
  }

  document.querySelectorAll('[data-edit-template]').forEach((btn) => {
    btn.addEventListener('click', () => {
      const t = templatesMap.get(btn.dataset.editTemplate);
      if (!t) return;
      const setV = (id, v) => { const n = document.getElementById(id); if (n) n.value = v || ''; };
      setV('tpl-edit-id', t.id);
      setV('tpl-name', t.name);
      setV('tpl-meta-name', t.wa_meta_template_name);
      setV('tpl-channel', t.channel);
      setV('tpl-meta-cat', t.wa_meta_category || 'UTILITY');
      setV('tpl-category', t.category);
      setV('tpl-meta-lang', t.wa_meta_language || 'en');
      setV('tpl-header-type', t.wa_meta_header_type || 'NONE');
      setV('tpl-header-text', t.header_text);
      setV('tpl-body', t.body_text);
      setV('tpl-footer', t.footer_text);
      setV('tpl-meta-vars', (t.wa_meta_body_vars || []).join(', '));
      setV('tpl-subject', t.subject);
      setV('tpl-media', t.media_asset_id);
      const bArr = t.buttons || [];
      [1, 2].forEach((idx) => {
        const b = bArr[idx - 1] || {};
        setV('tpl-btn-type-' + idx, b.type || 'QUICK_REPLY');
        setV('tpl-btn-text-' + idx, b.text || '');
        setV('tpl-btn-url-' + idx, b.url || '');
      });
      updateTplPreview();
      if (tplForm) tplForm.scrollIntoView({ behavior: 'smooth', block: 'start' });
    });
  });

  // Template Status Filter Pills
  document.querySelectorAll('#tpl-status-filters [data-tpl-filter]').forEach((pill) => {
    pill.addEventListener('click', () => {
      document.querySelectorAll('#tpl-status-filters .lc-filter-pill').forEach((p) => p.classList.remove('is-active'));
      pill.classList.add('is-active');
      const want = pill.dataset.tplFilter;
      document.querySelectorAll('#tpl-directory-table tbody tr[data-tpl-status]').forEach((tr) => {
        tr.hidden = want !== 'ALL' && tr.dataset.tplStatus !== want;
      });
    });
  });

  // Sync Templates from Meta WABA
  const syncMetaBtn = document.getElementById('btn-sync-meta-templates');
  if (syncMetaBtn && URLS.syncMeta) {
    syncMetaBtn.addEventListener('click', async () => {
      const banner = document.getElementById('meta-sync-banner');
      syncMetaBtn.disabled = true;
      syncMetaBtn.textContent = 'Syncing Meta WABA...';
      try {
        const res = await fetch(URLS.syncMeta, { method: 'POST', headers: { 'X-CSRFToken': csrfToken() } });
        const data = await res.json();
        if (res.ok && data.ok) {
          showBanner(banner, true, '✓ Synced ' + data.total + ' templates from Meta WABA (' + data.created + ' new, ' + data.updated + ' updated · Approved: ' + data.approved + ', Pending: ' + data.pending + '). Reloading...');
          setTimeout(() => window.location.reload(), 1100);
        } else {
          showBanner(banner, false, data.error || 'Meta template sync failed.');
        }
      } catch (e) {
        showBanner(banner, false, 'Network error contacting Meta sync endpoint.');
      } finally {
        syncMetaBtn.disabled = false;
        syncMetaBtn.textContent = '🔄 Sync Templates from Meta WABA';
      }
    });
  }

  // Submit Single Template to Meta WABA
  document.querySelectorAll('[data-submit-meta-url]').forEach((btn) => {
    btn.addEventListener('click', async () => {
      const banner = document.getElementById('meta-sync-banner');
      btn.disabled = true;
      const old = btn.textContent;
      btn.textContent = 'Submitting...';
      try {
        const res = await fetch(btn.dataset.submitMetaUrl, { method: 'POST', headers: { 'X-CSRFToken': csrfToken() } });
        const data = await res.json();
        if (res.ok && data.ok) {
          showBanner(banner, true, '✓ Template "' + data.meta_name + '" submitted to Meta WABA (Status: ' + data.status_display + ').');
          btn.textContent = '✓ Submitted';
        } else {
          showBanner(banner, false, data.error || 'Meta submission failed.');
          btn.disabled = false;
          btn.textContent = old;
        }
      } catch (e) {
        btn.disabled = false;
        btn.textContent = old;
      }
    });
  });

  // ========================================================================
  // 7. Auto-Flows Toggle & Live Rule Tester
  // ========================================================================
  document.querySelectorAll('[data-automation-toggle]').forEach((cb) => {
    cb.addEventListener('change', async () => {
      const card = cb.closest('.msg-auto-card');
      const lbl = cb.nextElementSibling;
      try {
        const res = await fetch(cb.dataset.url, { method: 'POST', headers: { 'X-CSRFToken': csrfToken() } });
        if (!res.ok) { cb.checked = !cb.checked; return; }
        const data = await res.json();
        if (card) card.classList.toggle('is-active', Boolean(data.is_active));
        if (lbl) lbl.textContent = data.is_active ? 'ON' : 'OFF';
        announce('Auto-flow ' + (data.is_active ? 'enabled' : 'disabled'));
      } catch (e) { cb.checked = !cb.checked; }
    });
  });

  document.querySelectorAll('[data-test-rule-url]').forEach((btn) => {
    btn.addEventListener('click', async () => {
      const banner = document.getElementById('auto-test-banner');
      const phone = window.prompt('Enter a test WhatsApp phone for "' + btn.dataset.ruleName + '" (or leave blank to test on top CRM lead):', '');
      if (phone === null) return;
      btn.disabled = true;
      try {
        const res = await fetch(btn.dataset.testRuleUrl, {
          method: 'POST',
          headers: { 'Content-Type': 'application/json', 'X-CSRFToken': csrfToken() },
          body: JSON.stringify({ phone: phone.trim() }),
        });
        const data = await res.json();
        if (res.ok && data.ok) {
          showBanner(banner, true, '✓ Auto-Flow "' + btn.dataset.ruleName + '" test sent via ' + (data.channels || []).join(' + ') + ' (' + (data.statuses || []).join(', ') + ').');
        } else {
          showBanner(banner, false, data.error || data.error_message || 'Auto-Flow test failed.');
        }
      } finally {
        btn.disabled = false;
      }
    });
  });

  // ========================================================================
  // 8. Connect & Test: Dynamic Provider Panels, Live Verify, Copy & Test Send
  // ========================================================================
  const waProviderSel = document.getElementById('wa-provider');
  function syncProviderSections() {
    if (!waProviderSel) return;
    const val = waProviderSel.value;
    document.querySelectorAll('.provider-section').forEach((sec) => {
      sec.hidden = sec.dataset.providerFor !== val;
    });
  }
  if (waProviderSel) {
    waProviderSel.addEventListener('change', syncProviderSections);
    syncProviderSections();
  }

  const verifyWaBtn = document.getElementById('btn-verify-wa');
  if (verifyWaBtn && URLS.whatsappVerify) {
    verifyWaBtn.addEventListener('click', async () => {
      const banner = document.getElementById('wa-verify-banner');
      verifyWaBtn.disabled = true;
      verifyWaBtn.textContent = 'Checking...';
      try {
        const res = await fetch(URLS.whatsappVerify, { method: 'POST', headers: { 'X-CSRFToken': csrfToken() } });
        const data = await res.json();
        if (res.ok && data.ok) {
          const setT = (id, v) => { const n = document.getElementById(id); if (n && v) n.textContent = v; };
          setT('wa-h-name', data.verified_name);
          setT('wa-h-phone', data.display_phone_number);
          setT('wa-h-quality', data.quality_rating);
          setT('wa-h-tier', data.messaging_limit_tier);
          showBanner(banner, true, '✓ ' + (data.message || 'WhatsApp provider verified!'));
        } else {
          showBanner(banner, false, data.message || data.error || 'Connection verification failed.');
        }
      } catch (e) {
        showBanner(banner, false, 'Network error verifying provider.');
      } finally {
        verifyWaBtn.disabled = false;
        verifyWaBtn.textContent = '🩺 Verify Connection';
      }
    });
  }

  // Copy & Auto-fill buttons in Settings
  document.querySelectorAll('[data-copy-from]').forEach((btn) => {
    btn.addEventListener('click', async () => {
      const src = document.querySelector(btn.dataset.copyFrom);
      if (!src) return;
      try {
        await navigator.clipboard.writeText(src.value);
        const old = btn.textContent;
        btn.textContent = 'Copied ✓';
        setTimeout(() => { btn.textContent = old; }, 1400);
      } catch (e) { src.select(); }
    });
  });

  document.querySelectorAll('[data-fill-value]').forEach((btn) => {
    btn.addEventListener('click', () => {
      const target = document.querySelector(btn.dataset.fillTarget);
      if (target) target.value = btn.dataset.fillValue;
    });
  });

  // Live Provider Diagnostic Test Send
  document.querySelectorAll('[data-run-test]').forEach((btn) => {
    btn.addEventListener('click', async () => {
      const channel = btn.dataset.runTest;
      const destInput = document.querySelector(btn.dataset.destInput);
      const out = document.querySelector(btn.dataset.out);
      const destination = destInput ? destInput.value.trim() : '';
      if (!destination) {
        showBanner(out, false, 'Enter a test phone number or email address first.');
        return;
      }
      btn.disabled = true;
      const old = btn.textContent;
      btn.textContent = 'Sending...';
      try {
        const res = await fetch(URLS.testChannel, {
          method: 'POST',
          headers: { 'Content-Type': 'application/json', 'X-CSRFToken': csrfToken() },
          body: JSON.stringify({ channel, destination }),
        });
        const data = await res.json();
        if (res.ok && data.ok) {
          showBanner(out, true, '✓ Delivered via ' + data.provider + ' (' + data.status + ') · ID: ' + (data.provider_message_id || 'ok'), data.handoff_web_url, 'Open wa.me ↗');
        } else {
          showBanner(out, false, '✕ Failed (' + (data.error_code || res.status) + '): ' + (data.error_message || data.error || 'Check settings.'));
        }
      } catch (e) {
        showBanner(out, false, 'Network error while running test.');
      } finally {
        btn.disabled = false;
        btn.textContent = old;
      }
    });
  });

  // ========================================================================
  // 9. Message Inspector Modal, Single Retry & Global Queue Processor
  // ========================================================================
  const inspectorDialog = document.getElementById('msg-inspector-dialog');
  document.querySelectorAll('[data-inspect-url]').forEach((btn) => {
    btn.addEventListener('click', async () => {
      if (!inspectorDialog) return;
      inspectorDialog.showModal();
      const subtitle = document.getElementById('inspector-subtitle');
      const metaEl = document.getElementById('inspector-meta');
      const errEl = document.getElementById('inspector-error');
      const bodyEl = document.getElementById('inspector-body');
      const htmlWrap = document.getElementById('inspector-html-wrap');
      const htmlFrame = document.getElementById('inspector-email-frame');
      if (subtitle) subtitle.textContent = 'Loading message telemetry...';
      if (metaEl) metaEl.textContent = '';
      if (errEl) errEl.hidden = true;
      if (htmlWrap) htmlWrap.hidden = true;

      try {
        const res = await fetch(btn.dataset.inspectUrl, { headers: { Accept: 'application/json' } });
        if (!res.ok) return;
        const d = await res.json();
        if (subtitle) subtitle.textContent = '#' + d.id + ' · ' + d.channel + ' (' + d.mode + ') · ' + d.status_display;
        if (metaEl) {
          const pairs = [
            ['Recipient', (d.recipient_name || '—') + ' (' + (d.recipient_phone || d.recipient_email || '—') + ')'],
            ['Provider', (d.provider_name || '—') + (d.provider_message_id ? ' · ' + d.provider_message_id : '')],
            ['Created / Sent', (d.created_at || '—') + (d.sent_at ? ' → ' + d.sent_at : '')],
            ['Delivered / Read', (d.delivered_at || '—') + (d.read_at ? ' · Read ' + d.read_at : '')],
            ['Opens / Clicks', d.open_count + ' opens · ' + d.click_count + ' clicks'],
            ['Attempts', String(d.attempts)],
          ];
          pairs.forEach(([k, v]) => {
            const box = el('div');
            box.appendChild(el('strong', null, k + ': '));
            box.appendChild(document.createTextNode(v));
            metaEl.appendChild(box);
          });
        }
        if (errEl && d.error_message) {
          errEl.hidden = false;
          errEl.textContent = (d.error_code ? '[' + d.error_code + '] ' : '') + d.error_message;
        }
        if (bodyEl) bodyEl.textContent = (d.subject ? 'Subject: ' + d.subject + '\n\n' : '') + (d.body_text || '(empty)');
        if (htmlWrap && htmlFrame && d.body_html) {
          htmlWrap.hidden = false;
          htmlFrame.srcdoc = d.body_html;
        }
      } catch (e) { /* noop */ }
    });
  });

  document.querySelectorAll('[data-retry-url]').forEach((btn) => {
    btn.addEventListener('click', async () => {
      btn.disabled = true;
      btn.textContent = 'Retrying...';
      try {
        const res = await fetch(btn.dataset.retryUrl, { method: 'POST', headers: { 'X-CSRFToken': csrfToken() } });
        const data = await res.json();
        const row = btn.closest('tr');
        const st = row && row.querySelector('[data-log-status]');
        if (st && data.status_display) st.textContent = data.status_display;
        btn.textContent = data.status === 'FAILED' ? '↻ Retry' : '✓ Sent';
        btn.disabled = data.status !== 'FAILED';
      } catch (e) {
        btn.disabled = false;
        btn.textContent = '↻ Retry';
      }
    });
  });

  const queueBtn = document.getElementById('btn-process-queue');
  if (queueBtn) {
    queueBtn.addEventListener('click', async () => {
      queueBtn.disabled = true;
      const old = queueBtn.textContent;
      queueBtn.textContent = 'Processing...';
      try {
        const res = await fetch(queueBtn.dataset.url, { method: 'POST', headers: { 'X-CSRFToken': csrfToken() } });
        const data = await res.json();
        if (res.ok) {
          queueBtn.textContent = '✓ Processed ' + data.processed + ' (' + data.sent + ' sent)';
          setTimeout(() => window.location.reload(), 900);
        } else {
          queueBtn.textContent = old;
          queueBtn.disabled = false;
        }
      } catch (e) {
        queueBtn.textContent = old;
        queueBtn.disabled = false;
      }
    });
  }

  // Fallback :user-invalid helper for older browsers
  if (!CSS.supports('selector(:user-invalid)')) {
    root.querySelectorAll('input, select, textarea').forEach((ctrl) => {
      ctrl.addEventListener('blur', () => {
        ctrl.classList.toggle('user-invalid-fallback', !ctrl.checkValidity());
      });
    });
  }
})();
