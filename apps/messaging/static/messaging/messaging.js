/* ==========================================================================
   Vaani CRM — Omnichannel Messaging & Campaigns Studio Controller (v1)
   Implements modern-web-guidance tabs, native <dialog> closedby fallback,
   :user-invalid ARIA sync, live WhatsApp/Email dual preview, audience calc,
   campaign actions, automation toggles, and provider test runner.
   ========================================================================== */
(() => {
  'use strict';

  const studio = document.querySelector('.msg-studio');
  if (!studio) return;

  const csrfToken = studio.dataset.csrfToken || document.querySelector('input[name="csrfmiddlewaretoken"]')?.value || '';
  const templatesEl = document.getElementById('msg-templates-data');
  const templatesList = templatesEl ? JSON.parse(templatesEl.textContent || '[]') : [];
  const templatesById = new Map(templatesList.map((t) => [String(t.id), t]));

  // -------------------------------------------------------------------------
  // 1. Accessible Tabs (focusgroup="tablist nomemory" + hidden="until-found")
  // -------------------------------------------------------------------------
  const tablist = document.getElementById('msg-tablist');
  const tabs = tablist ? [...tablist.querySelectorAll('[role="tab"], button[data-tab]')] : [];
  const panels = [...document.querySelectorAll('.msg-tabpanels-stack > [role="tabpanel"]')];

  function selectTab(targetTab, { updateUrl = true, focus = false } = {}) {
    if (!targetTab) return;
    const targetId = targetTab.id;
    tabs.forEach((t) => {
      const active = t === targetTab;
      t.setAttribute('aria-selected', active ? 'true' : 'false');
      t.toggleAttribute('focusgroupstart', active);
    });
    panels.forEach((p) => {
      const match = p.getAttribute('aria-labelledby') === targetId;
      if (match) {
        p.hidden = false;
      } else {
        p.hidden = 'until-found';
      }
    });
    try {
      targetTab.scrollIntoView({ block: 'nearest', inline: 'nearest', container: 'nearest' });
    } catch (_) {
      targetTab.scrollIntoView({ block: 'nearest', inline: 'nearest' });
    }
    if (focus) targetTab.focus();
    if (updateUrl && targetTab.dataset.tab) {
      const url = new URL(window.location.href);
      url.searchParams.set('tab', targetTab.dataset.tab);
      window.history.replaceState({}, '', url.toString());
    }
  }

  tabs.forEach((tab) => {
    tab.addEventListener('click', () => selectTab(tab));
    tab.addEventListener('keydown', (e) => {
      const idx = tabs.indexOf(tab);
      let next = -1;
      if (e.key === 'ArrowRight') next = (idx + 1) % tabs.length;
      else if (e.key === 'ArrowLeft') next = (idx - 1 + tabs.length) % tabs.length;
      else if (e.key === 'Home') next = 0;
      else if (e.key === 'End') next = tabs.length - 1;
      if (next >= 0) {
        e.preventDefault();
        selectTab(tabs[next], { focus: true });
      }
    });
  });

  // Sync tab state when browser find-in-page reveals a hidden="until-found" panel
  panels.forEach((panel) => {
    panel.addEventListener('beforematch', () => {
      const tab = document.getElementById(panel.getAttribute('aria-labelledby'));
      if (tab) selectTab(tab, { updateUrl: false });
    });
  });

  // Quick-jump buttons (e.g. Hero "New Bulk Campaign" button)
  document.querySelectorAll('[data-jump-tab]').forEach((btn) => {
    btn.addEventListener('click', () => {
      const tab = tabs.find((t) => t.dataset.tab === btn.dataset.jumpTab);
      if (tab) selectTab(tab, { focus: true });
    });
  });

  // Fallback edge fades when scroll-driven animations are not supported
  if (tablist && !CSS.supports('animation-timeline', 'scroll()') && 'IntersectionObserver' in window) {
    const first = tablist.firstElementChild;
    const last = tablist.lastElementChild;
    if (first && last) {
      const io = new IntersectionObserver((entries) => {
        entries.forEach(({ target, intersectionRatio }) => {
          tablist.classList.toggle(target === first ? 'more-start' : 'more-end', intersectionRatio < 1);
        });
      }, { root: tablist, threshold: 1, rootMargin: '1px' });
      io.observe(first);
      io.observe(last);
    }
  }

  // -------------------------------------------------------------------------
  // 2. Native <dialog> light-dismiss fallback (when closedBy is unsupported)
  // -------------------------------------------------------------------------
  if (!('closedBy' in HTMLDialogElement.prototype)) {
    const outside = (e, dialog) => {
      const r = dialog.getBoundingClientRect();
      return e.clientX < r.left || e.clientX > r.right || e.clientY < r.top || e.clientY > r.bottom;
    };
    document.querySelectorAll('dialog[closedby="any"]').forEach((dialog) => {
      let pressedOutside = false;
      dialog.addEventListener('pointerdown', (e) => { pressedOutside = outside(e, dialog); });
      dialog.addEventListener('pointerup', (e) => { if (pressedOutside && outside(e, dialog)) dialog.close(); });
    });
  }

  // -------------------------------------------------------------------------
  // 3. :user-invalid ARIA Sync + Polite Error Announcer
  // -------------------------------------------------------------------------
  const announcer = document.createElement('div');
  announcer.setAttribute('aria-live', 'polite');
  announcer.className = 'visually-hidden';
  document.body.append(announcer);
  let announceTimer;
  const flagged = new WeakSet();
  const announced = new WeakSet();

  const linkError = (el, shown) => {
    const errorId = el.dataset.error;
    if (!errorId) return;
    const ids = (el.getAttribute('aria-describedby') || '').split(/\s+/).filter((id) => id && id !== errorId);
    if (shown) ids.push(errorId);
    if (ids.length) el.setAttribute('aria-describedby', ids.join(' '));
    else el.removeAttribute('aria-describedby');
  };

  const syncAria = (el, shouldAnnounce = false) => {
    if (!el || !el.matches?.('input, select, textarea')) return;
    let invalid = false;
    try { invalid = el.matches(':user-invalid'); } catch (_) { invalid = el.classList.contains('user-invalid-fallback'); }
    if (invalid) {
      el.setAttribute('aria-invalid', 'true');
      linkError(el, true);
      flagged.add(el);
      if (shouldAnnounce && !announced.has(el) && el.dataset.error) {
        const errEl = document.getElementById(el.dataset.error);
        if (errEl) {
          clearTimeout(announceTimer);
          announcer.textContent = '';
          announceTimer = setTimeout(() => { announcer.textContent = errEl.textContent.trim(); }, 350);
          announced.add(el);
        }
      }
    } else if (flagged.has(el) || el.getAttribute('aria-invalid') !== 'true') {
      el.setAttribute('aria-invalid', 'false');
      linkError(el, false);
      flagged.delete(el);
      announced.delete(el);
    }
  };

  studio.querySelectorAll('input, select, textarea').forEach((el) => syncAria(el));
  studio.addEventListener('blur', (e) => syncAria(e.target, true), true);
  studio.addEventListener('input', (e) => { if (e.target.hasAttribute?.('aria-invalid')) syncAria(e.target); });
  studio.addEventListener('invalid', (e) => { announced.add(e.target); syncAria(e.target); }, true);

  // -------------------------------------------------------------------------
  // 4. Quick Send Composer: Lead Auto-Fill, Template Fill, Variable Insert, Live Preview
  // -------------------------------------------------------------------------
  const composeForm = document.getElementById('msg-compose-form');
  const leadPicker = document.getElementById('compose-lead-id');
  const recNameInput = document.getElementById('compose-recipient-name');
  const recPhoneInput = document.getElementById('compose-recipient-phone');
  const recEmailInput = document.getElementById('compose-recipient-email');
  const tplPicker = document.getElementById('compose-template-id');
  const subjectInput = document.getElementById('compose-subject');
  const bodyInput = document.getElementById('compose-body-text');
  const assetPicker = document.getElementById('compose-media-asset');
  const imageUrlInput = document.getElementById('compose-image-url');
  const videoUrlInput = document.getElementById('compose-video-url');
  const ctaLabelInput = document.getElementById('compose-cta-label');
  const ctaUrlInput = document.getElementById('compose-cta-url');
  const waMetaNameInput = document.getElementById('compose-wa-meta-name');

  const waPreviewText = document.getElementById('wa-preview-text');
  const waPreviewMedia = document.getElementById('wa-preview-media');
  const waPreviewVideo = document.getElementById('wa-preview-video');
  const waPreviewName = document.getElementById('wa-preview-name');
  const waPreviewPhone = document.getElementById('wa-preview-phone');
  const emailPreviewFrame = document.getElementById('email-preview-frame');
  const emailPreviewSubject = document.getElementById('email-preview-subject');

  if (leadPicker) {
    leadPicker.addEventListener('change', () => {
      const opt = leadPicker.options[leadPicker.selectedIndex];
      if (!opt || !opt.value) return;
      if (recNameInput) recNameInput.value = opt.dataset.name || '';
      if (recPhoneInput) recPhoneInput.value = opt.dataset.phone || '';
      if (recEmailInput) recEmailInput.value = opt.dataset.email || '';
      schedulePreview();
    });
  }

  function applyTemplateToForm(tplId, prefix) {
    const t = templatesById.get(String(tplId));
    if (!t) return;
    const setVal = (id, val) => {
      const el = document.getElementById(`${prefix}-${id}`);
      if (el && val !== undefined && val !== null) el.value = val;
    };
    setVal('subject', t.subject || '');
    setVal('body-text', t.body_text || '');
    setVal('media-asset', t.media_asset_id || '');
    setVal('image-url', t.image_url || '');
    setVal('video-url', t.video_url || '');
    setVal('cta-label', t.cta_label || '');
    setVal('cta-url', t.cta_url || '');
    setVal('wa-meta-name', t.wa_meta_template_name || '');
  }

  if (tplPicker) {
    tplPicker.addEventListener('change', () => {
      applyTemplateToForm(tplPicker.value, 'compose');
      schedulePreview();
    });
  }

  const campTplPicker = document.getElementById('camp-template-id');
  if (campTplPicker) {
    campTplPicker.addEventListener('change', () => applyTemplateToForm(campTplPicker.value, 'camp'));
  }

  // Variable chip insertion at cursor
  document.querySelectorAll('.msg-var-chip').forEach((chip) => {
    chip.addEventListener('click', () => {
      const targetId = chip.dataset.target || 'compose-body-text';
      const field = document.getElementById(targetId);
      if (!field) return;
      const token = `{{${chip.dataset.var}}}`;
      const start = field.selectionStart ?? field.value.length;
      const end = field.selectionEnd ?? field.value.length;
      field.value = field.value.slice(0, start) + token + field.value.slice(end);
      field.focus();
      field.setSelectionRange(start + token.length, start + token.length);
      if (targetId === 'compose-body-text') schedulePreview();
    });
  });

  let previewTimer = null;
  function schedulePreview() {
    clearTimeout(previewTimer);
    previewTimer = setTimeout(updateLivePreview, 240);
  }

  async function updateLivePreview() {
    if (!composeForm || !studio.dataset.renderPreviewUrl) return;
    if (waPreviewName) waPreviewName.textContent = recNameInput?.value || 'Student Preview';
    if (waPreviewPhone) waPreviewPhone.textContent = recPhoneInput?.value || '+91 98XXX XXXXX';

    const payload = {
      lead_id: leadPicker?.value || '',
      recipient_name: recNameInput?.value || '',
      subject: subjectInput?.value || '',
      body_text: bodyInput?.value || '',
      media_asset_id: assetPicker?.value || '',
      image_url: imageUrlInput?.value || '',
      video_url: videoUrlInput?.value || '',
      cta_label: ctaLabelInput?.value || '',
      cta_url: ctaUrlInput?.value || '',
    };
    try {
      const resp = await fetch(studio.dataset.renderPreviewUrl, {
        method: 'POST',
        headers: { 'Content-Type': 'application/json', 'X-CSRFToken': csrfToken },
        body: JSON.stringify(payload),
      });
      if (!resp.ok) return;
      const data = await resp.json();
      if (waPreviewText) {
        waPreviewText.textContent = data.body_text || 'Type your WhatsApp or Email message to preview...';
      }
      if (waPreviewMedia) {
        if (data.image_url) {
          waPreviewMedia.hidden = false;
          waPreviewMedia.innerHTML = `<img src="${escapeAttr(data.image_url)}" alt="Attached preview">`;
        } else if (data.asset_type === 'DOCUMENT') {
          waPreviewMedia.hidden = false;
          waPreviewMedia.innerHTML = `<div style="padding:10px;font-weight:700;font-size:0.82rem;">📄 ${escapeHtml(data.asset_title || 'Document Attachment')}</div>`;
        } else {
          waPreviewMedia.hidden = true;
          waPreviewMedia.innerHTML = '';
        }
      }
      if (waPreviewVideo) {
        if (data.video_url) {
          waPreviewVideo.hidden = false;
          waPreviewVideo.textContent = `▶ Video Link: ${data.video_url}`;
        } else {
          waPreviewVideo.hidden = true;
        }
      }
      if (emailPreviewSubject) {
        emailPreviewSubject.textContent = data.subject || '(Email Subject Preview)';
      }
      if (emailPreviewFrame) {
        emailPreviewFrame.srcdoc = data.email_html || '';
      }
    } catch (_) { /* ignore transient network cancellation */ }
  }

  if (composeForm) {
    composeForm.querySelectorAll('input, select, textarea').forEach((el) => {
      el.addEventListener('input', schedulePreview);
      el.addEventListener('change', schedulePreview);
    });
    updateLivePreview();
  }

  // -------------------------------------------------------------------------
  // 5. Live Audience Segment Calculator (Bulk Campaigns)
  // -------------------------------------------------------------------------
  const campForm = document.getElementById('msg-campaign-form');
  let reachTimer = null;
  async function refreshAudienceReach() {
    if (!campForm || !studio.dataset.audiencePreviewUrl) return;
    const fd = new FormData(campForm);
    const params = new URLSearchParams();
    const temps = fd.getAll('temperatures');
    const statuses = fd.getAll('statuses');
    if (temps.length) params.set('temperatures', temps.join(','));
    if (statuses.length) params.set('statuses', statuses.join(','));
    for (const key of ['min_score', 'max_score', 'service_id', 'import_batch_id', 'assigned_caller_id', 'source', 'q', 'lead_ids']) {
      const v = (fd.get(key) || '').toString().trim();
      if (v) params.set(key, v);
    }
    try {
      const resp = await fetch(`${studio.dataset.audiencePreviewUrl}?${params.toString()}`);
      if (!resp.ok) return;
      const d = await resp.json();
      setText('reach-total', d.total_leads);
      setText('reach-wa', d.whatsapp_reachable);
      setText('reach-email', d.email_reachable);
      setText('reach-optout', (d.whatsapp_opted_out || 0) + (d.email_opted_out || 0));
    } catch (_) {}
  }

  if (campForm) {
    campForm.querySelectorAll('[data-audience-filter]').forEach((el) => {
      el.addEventListener('change', () => { clearTimeout(reachTimer); reachTimer = setTimeout(refreshAudienceReach, 180); });
      el.addEventListener('input', () => { clearTimeout(reachTimer); reachTimer = setTimeout(refreshAudienceReach, 260); });
    });
  }

  // -------------------------------------------------------------------------
  // 6. Campaign Controls, Automation Toggles, Message Retry & Queue Processor
  // -------------------------------------------------------------------------
  document.querySelectorAll('[data-campaign-action]').forEach((btn) => {
    btn.addEventListener('click', async () => {
      const url = btn.dataset.url;
      const action = btn.dataset.campaignAction;
      btn.disabled = true;
      try {
        const resp = await fetch(url, {
          method: 'POST',
          headers: { 'Content-Type': 'application/json', 'X-CSRFToken': csrfToken },
          body: JSON.stringify({ action }),
        });
        if (resp.ok) window.location.reload();
        else alert((await resp.json()).error || 'Action failed');
      } finally {
        btn.disabled = false;
      }
    });
  });

  document.querySelectorAll('[data-automation-toggle]').forEach((chk) => {
    chk.addEventListener('change', async () => {
      const url = chk.dataset.url;
      const card = chk.closest('.msg-auto-card');
      chk.disabled = true;
      try {
        const resp = await fetch(url, {
          method: 'POST',
          headers: { 'X-CSRFToken': csrfToken },
        });
        if (resp.ok) {
          const d = await resp.json();
          chk.checked = !!d.is_active;
          if (card) card.classList.toggle('is-active', !!d.is_active);
          const lbl = chk.parentElement?.querySelector('.toggle-lbl');
          if (lbl) lbl.textContent = d.is_active ? 'Active' : 'Paused';
        } else {
          chk.checked = !chk.checked;
        }
      } finally {
        chk.disabled = false;
      }
    });
  });

  document.querySelectorAll('[data-retry-url]').forEach((btn) => {
    btn.addEventListener('click', async () => {
      btn.disabled = true;
      try {
        const resp = await fetch(btn.dataset.retryUrl, {
          method: 'POST',
          headers: { 'X-CSRFToken': csrfToken },
        });
        if (resp.ok) window.location.reload();
      } finally {
        btn.disabled = false;
      }
    });
  });

  const processQueueBtn = document.getElementById('btn-process-queue');
  if (processQueueBtn) {
    processQueueBtn.addEventListener('click', async () => {
      processQueueBtn.disabled = true;
      const prevText = processQueueBtn.textContent;
      processQueueBtn.textContent = 'Processing queue...';
      try {
        const resp = await fetch(processQueueBtn.dataset.url, {
          method: 'POST',
          headers: { 'X-CSRFToken': csrfToken },
        });
        const d = await resp.json();
        if (resp.ok) {
          alert(`Queue processed: ${d.processed} message(s) (${d.sent} sent, ${d.failed} failed, ${d.skipped} skipped).`);
          window.location.reload();
        } else {
          alert(d.error || 'Could not process queue.');
        }
      } finally {
        processQueueBtn.disabled = false;
        processQueueBtn.textContent = prevText;
      }
    });
  }

  // -------------------------------------------------------------------------
  // 7. Native <dialog> Message Inspector
  // -------------------------------------------------------------------------
  const inspector = document.getElementById('msg-inspector-dialog');
  if (inspector) {
    inspector.addEventListener('close', () => { inspector.returnValue = ''; });
    document.querySelectorAll('[data-inspect-url]').forEach((btn) => {
      btn.addEventListener('click', async () => {
        const resp = await fetch(btn.dataset.inspectUrl);
        if (!resp.ok) return;
        const d = await resp.json();
        setText('insp-title', `${d.channel} Message #${d.id} · ${d.status_display}`);
        setText('insp-recipient', `${d.recipient_name || 'Recipient'} (${d.recipient_phone || d.recipient_email || '—'})`);
        setText('insp-provider', `${d.provider_name || '—'} · ${d.provider_message_id || 'No external ID'}`);
        setText('insp-timing', `Created: ${d.created_at}${d.sent_at ? ' · Sent: ' + d.sent_at : ''}${d.delivered_at ? ' · Delivered: ' + d.delivered_at : ''}`);
        setText('insp-metrics', `Mode: ${d.mode} · Opens: ${d.open_count} · Clicks: ${d.click_count} · Attempts: ${d.attempts}`);
        const errBox = document.getElementById('insp-error');
        if (errBox) {
          errBox.hidden = !d.error_message;
          errBox.textContent = d.error_message ? `${d.error_code}: ${d.error_message}` : '';
        }
        const bodyBox = document.getElementById('insp-body-text');
        if (bodyBox) bodyBox.textContent = d.body_text || '';
        const htmlWrap = document.getElementById('insp-html-wrap');
        const htmlFrame = document.getElementById('insp-html-frame');
        if (htmlWrap && htmlFrame) {
          if (d.body_html) {
            htmlWrap.hidden = false;
            htmlFrame.srcdoc = d.body_html;
          } else {
            htmlWrap.hidden = true;
            htmlFrame.srcdoc = '';
          }
        }
        inspector.showModal();
      });
    });
  }

  // -------------------------------------------------------------------------
  // 8. Provider Settings Live Test Buttons & Webhook Copy
  // -------------------------------------------------------------------------
  document.querySelectorAll('[data-test-channel]').forEach((btn) => {
    btn.addEventListener('click', async () => {
      const ch = btn.dataset.testChannel;
      const inputId = btn.dataset.destInput;
      const resultId = btn.dataset.resultBox;
      const dest = document.getElementById(inputId)?.value?.trim() || '';
      const resultBox = document.getElementById(resultId);
      if (!dest) {
        if (resultBox) {
          resultBox.hidden = false;
          resultBox.className = 'msg-test-banner err';
          resultBox.textContent = 'Enter a test phone number or email address first.';
        }
        return;
      }
      btn.disabled = true;
      try {
        const resp = await fetch(studio.dataset.testChannelUrl, {
          method: 'POST',
          headers: { 'Content-Type': 'application/json', 'X-CSRFToken': csrfToken },
          body: JSON.stringify({ channel: ch, destination: dest }),
        });
        const d = await resp.json();
        if (resultBox) {
          resultBox.hidden = false;
          resultBox.className = `msg-test-banner ${d.ok ? 'ok' : 'err'}`;
          resultBox.textContent = d.ok
            ? `✓ ${ch} test delivered via [${d.provider}] (ID: ${d.provider_message_id || 'OK'})`
            : `✕ ${ch} test failed [${d.error_code || 'ERR'}]: ${d.error_message || d.error || 'Check credentials'}`;
        }
      } finally {
        btn.disabled = false;
      }
    });
  });

  const copyWebhookBtn = document.getElementById('btn-copy-webhook');
  if (copyWebhookBtn) {
    copyWebhookBtn.addEventListener('click', async () => {
      const txt = copyWebhookBtn.dataset.copy || '';
      try {
        await navigator.clipboard.writeText(txt);
        copyWebhookBtn.textContent = '✓ Copied';
        setTimeout(() => { copyWebhookBtn.textContent = 'Copy URL'; }, 1800);
      } catch (_) {}
    });
  }

  function setText(id, val) {
    const el = document.getElementById(id);
    if (el) el.textContent = String(val ?? '');
  }

  function escapeHtml(s) {
    return String(s).replace(/[&<>"']/g, (c) => ({ '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;' }[c]));
  }

  function escapeAttr(s) {
    return escapeHtml(s);
  }
})();
