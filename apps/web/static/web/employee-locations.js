/* global L */
(() => {
  'use strict';
  const root = document.getElementById('employee-location-workspace');
  if (!root) return;

  const el = id => document.getElementById(id);
  const config = JSON.parse(el('employee-map-config').textContent);

  // Leaflet map setup
  const map = L.map('employee-location-map', { preferCanvas: true }).setView([22.57, 88.36], 5);
  const tiles = L.tileLayer(config.tiles, {
    attribution: config.attribution,
    maxZoom: 19,
    referrerPolicy: 'strict-origin-when-cross-origin',
  });
  tiles.on('tileerror', () => {
    el('location-map-status').textContent =
      'Base map tiles could not be loaded. Recorded GPS coordinates and route history remain usable.';
  });
  tiles.addTo(map);

  const markers = L.layerGroup().addTo(map);
  const route = L.layerGroup().addTo(map);
  const playback = L.layerGroup().addTo(map);

  // State
  const initialEnabledCount = Number(root.dataset.initialEnabledCount || 0);
  let scope = initialEnabledCount > 0 ? 'tracked' : 'all';
  let page = 1;
  let selected = null;
  let mode = 'live';
  let didInitialFit = false;
  let lastLiveRows = [];
  let liveVersion = 0;
  let liveRequest = null;
  let lastRefresh = 0;
  let socket = null;
  let closed = false;
  let routeNext = null;
  let routePoints = [];
  let routeRequest = null;
  let routeVersion = 0;
  let routeKey = '';
  let playIndex = 0;
  let playTimer = null;
  let activeTimelineRow = null;
  let socketTimer = null;
  let refreshTimer = null;
  let searchTimer = null;

  // Manage modal state
  let manageEmployees = [];
  let manageDraftSet = new Set();

  // Utilities
  const getCookie = name => {
    const match = document.cookie.match(new RegExp(`(^| )${name}=([^;]+)`));
    return match ? decodeURIComponent(match[2]) : '';
  };

  const fmtTime = value =>
    value ? new Date(value).toLocaleString(undefined, { timeZone: config.timezone }) : 'Not reported';

  const fmtClock = value =>
    value
      ? new Date(value).toLocaleTimeString(undefined, {
          timeZone: config.timezone,
          hour: '2-digit',
          minute: '2-digit',
          second: '2-digit',
        })
      : '—';

  const fmtAgo = seconds => {
    if (seconds == null || !Number.isFinite(seconds)) return 'No GPS';
    const s = Math.max(0, Math.floor(seconds));
    if (s < 60) return `${s}s ago`;
    const m = Math.floor(s / 60);
    if (m < 60) return `${m}m ago`;
    const h = Math.floor(m / 60);
    if (h < 24) return `${h}h ${m % 60}m ago`;
    return `${Math.floor(h / 24)}d ago`;
  };

  const fmtSpeed = mps => {
    if (mps == null || !Number.isFinite(Number(mps))) return '—';
    const kmh = Number(mps) * 3.6;
    if (kmh < 1) return 'Stationary';
    return `${kmh.toFixed(1)} km/h`;
  };

  const gmapsUrl = (lat, lng) => `https://www.google.com/maps?q=${encodeURIComponent(`${lat},${lng}`)}`;

  const statusMeta = row => {
    if (!row.location_tracking_enabled && row.status === 'OFFLINE') {
      return { cls: 'status-offline', label: 'Tracking Off', color: '#64748b' };
    }
    if (row.session_active && row.location_state === 'UNAVAILABLE') {
      const reason =
        row.tracking_reason === 'PERMISSION_DENIED'
          ? 'Perm Denied'
          : row.tracking_reason === 'GPS_UNAVAILABLE'
          ? 'GPS Off'
          : 'Unavailable';
      return { cls: 'status-issue', label: reason, color: '#dc2626' };
    }
    if (row.status === 'LIVE') return { cls: 'status-live', label: 'Live', color: '#10b981' };
    if (row.status === 'RECENT') return { cls: 'status-recent', label: 'Active', color: '#0ea5e9' };
    if (row.status === 'STALE') return { cls: 'status-stale', label: 'Stale', color: '#f59e0b' };
    return { cls: 'status-offline', label: 'Offline', color: '#64748b' };
  };

  const makeSpan = text => {
    const span = document.createElement('span');
    span.textContent = text;
    return span;
  };

  const makeCell = text => {
    const td = document.createElement('td');
    td.textContent = text == null ? '—' : String(text);
    return td;
  };

  const setOverlay = msg => {
    const ov = el('location-map-overlay');
    if (!msg) {
      ov.hidden = true;
      el('location-map-overlay-text').textContent = '';
    } else {
      el('location-map-overlay-text').textContent = msg;
      ov.hidden = false;
    }
  };

  const apiRead = async (url, signal) => {
    const target = new URL(url, window.location.origin);
    if (target.origin !== window.location.origin) throw new Error('Invalid location data address.');
    const response = await fetch(target, { credentials: 'same-origin', cache: 'no-store', signal });
    if (!response.ok) {
      if ([401, 403].includes(response.status)) {
        resetRoute();
        markers.clearLayers();
        selected = null;
        el('location-employees').replaceChildren();
        el('location-selected').textContent = 'Administrator access required';
        el('location-detail').textContent = '';
        el('location-activity').hidden = true;
        el('location-attendance').hidden = true;
        el('location-gmaps').hidden = true;
        el('location-emp-toggle-wrap').hidden = true;
        el('location-route-status').textContent = 'Administrator access required.';
        throw new Error('Administrator access is required. Please sign in again.');
      }
      if (response.status === 400) {
        throw new Error('Invalid date/time range. Check the selected date and times.');
      }
      throw new Error('Could not load location data. Please try again.');
    }
    return response.json();
  };

  const apiPost = async (url, body) => {
    const target = new URL(url, window.location.origin);
    if (target.origin !== window.location.origin) throw new Error('Invalid endpoint.');
    const response = await fetch(target, {
      method: 'POST',
      credentials: 'same-origin',
      headers: {
        'Content-Type': 'application/json',
        'X-CSRFToken': getCookie('csrftoken'),
      },
      body: JSON.stringify(body),
    });
    const data = await response.json().catch(() => ({}));
    if (!response.ok) {
      throw new Error(data.detail || 'Could not update tracking settings.');
    }
    return data;
  };

  function syncScopeTabs() {
    el('scope-tracked').setAttribute('aria-selected', String(scope === 'tracked'));
    el('scope-all').setAttribute('aria-selected', String(scope === 'all'));
  }

  function updateKpis(rows, totalInView) {
    let liveActive = 0;
    let issues = 0;
    let staleOffline = 0;
    let enabledInRows = 0;

    rows.forEach(r => {
      if (r.location_tracking_enabled) enabledInRows++;
      if (r.session_active && r.location_state === 'UNAVAILABLE') issues++;
      if (r.status === 'LIVE' || r.status === 'RECENT') liveActive++;
      else staleOffline++;
    });

    el('kpi-live-val').textContent = String(liveActive);
    el('kpi-issues-val').textContent = String(issues);
    el('kpi-offline-val').textContent = String(staleOffline);
    el('location-list-total').textContent = `(${totalInView})`;

    // Keep enabled count badge accurate when viewing all employees without filters
    const noSubFilter =
      !el('location-search').value.trim() &&
      !el('location-role').value &&
      !el('location-tracking').value &&
      !el('location-status-filter').value;
    if (scope === 'all' && noSubFilter && page === 1 && rows.length === totalInView) {
      updateEnabledBadge(enabledInRows, totalInView);
    } else if (scope === 'tracked' && noSubFilter && page === 1) {
      updateEnabledBadge(totalInView, Number(root.dataset.totalActive || totalInView));
    }
  }

  function updateEnabledBadge(enabledCount, totalActive) {
    root.dataset.initialEnabledCount = String(enabledCount);
    if (totalActive != null) root.dataset.totalActive = String(totalActive);
    const total = Number(root.dataset.totalActive || totalActive || 0);
    el('loc-header-enabled-badge').textContent = String(enabledCount);
    el('kpi-enabled-val').textContent = `${enabledCount} / ${total}`;
    el('location-setup-banner').hidden = enabledCount > 0;
  }

  function pause() {
    clearTimeout(playTimer);
    playTimer = null;
    el('location-play').textContent = 'Play';
  }

  function resetRoute() {
    pause();
    routeRequest?.abort();
    ++routeVersion;
    routeNext = null;
    routePoints = [];
    routeKey = '';
    playIndex = 0;
    activeTimelineRow = null;
    route.clearLayers();
    playback.clearLayers();
    el('location-route-points').replaceChildren();
    el('location-route-count').textContent = '';
    el('location-distance').textContent = '';
    el('location-playback-detail').textContent = '';
    el('location-route-more').hidden = true;
    el('location-play').disabled = true;
    el('location-scrub').disabled = true;
    el('location-export-csv').disabled = true;
    el('location-scrub').value = '0';
    el('location-scrub').max = '0';
  }

  function renderTelemetryChips(row) {
    const strip = el('location-telemetry-strip');
    strip.replaceChildren();
    if (!row || mode === 'history') {
      strip.hidden = true;
      return;
    }

    const items = [
      ['GPS Tracking', row.location_tracking_enabled ? 'Enabled (Selected)' : 'Disabled by Admin'],
      ['App Session', row.session_active ? (row.employee_online ? 'Online' : 'Signed In (BG)') : 'Signed Out'],
      [
        'Device State',
        row.location_state === 'UNAVAILABLE' && row.tracking_reason
          ? `${row.location_state} (${row.tracking_reason.replaceAll('_', ' ')})`
          : row.location_state,
      ],
      ['Last Captured', row.last_seen_at ? `${fmtClock(row.last_seen_at)} (${fmtAgo(row.age_seconds)})` : 'No GPS points'],
      ['Accuracy', row.accuracy != null ? `${Math.round(row.accuracy)} m` : '—'],
      ['Speed', fmtSpeed(row.speed)],
    ];

    items.forEach(([k, v]) => {
      const box = document.createElement('div');
      box.className = 'loc-tele-chip';
      const lbl = document.createElement('span');
      lbl.textContent = k;
      const val = document.createElement('strong');
      val.textContent = v;
      box.append(lbl, val);
      strip.append(box);
    });
    strip.hidden = false;
  }

  function renderSelectedDetails() {
    const badge = el('location-selected-badge');
    const toggleWrap = el('location-emp-toggle-wrap');
    const toggle = el('location-emp-toggle');
    const gmaps = el('location-gmaps');
    const att = el('location-attendance');
    const act = el('location-activity');
    const todayBtn = el('location-view-today-route');

    if (!selected) {
      el('location-selected').textContent = scope === 'tracked' ? 'Tracked Employees Overview' : 'All Employees Overview';
      el('location-selected-meta').textContent =
        'Click any employee on the left or tap a map marker to inspect live telemetry, toggle GPS tracking, or view route history.';
      badge.hidden = true;
      toggleWrap.hidden = true;
      gmaps.hidden = true;
      att.hidden = true;
      act.hidden = true;
      todayBtn.hidden = true;
      el('location-telemetry-strip').hidden = true;
      el('location-detail').textContent = '';
      setOverlay('');
      return;
    }

    const meta = statusMeta(selected);
    el('location-selected').textContent = selected.name;
    el('location-selected-meta').textContent = `@${selected.username || ''} · ${selected.role_display || selected.role}${
      selected.designation ? ` · ${selected.designation}` : ''
    }`;

    badge.className = `loc-status-pill ${meta.cls}`;
    badge.textContent = meta.label;
    badge.hidden = false;

    toggle.checked = Boolean(selected.location_tracking_enabled);
    el('location-emp-toggle-text').textContent = selected.location_tracking_enabled ? 'GPS Enabled' : 'GPS Disabled';
    toggleWrap.hidden = false;

    act.href = selected.activity_url;
    act.hidden = false;
    if (selected.attendance_url) {
      att.href = selected.attendance_url;
      att.hidden = false;
    }

    const lat = selected.latitude ?? selected.login_latitude;
    const lng = selected.longitude ?? selected.login_longitude;
    if (lat != null && lng != null) {
      gmaps.href = gmapsUrl(lat, lng);
      gmaps.hidden = false;
    } else {
      gmaps.hidden = true;
    }

    todayBtn.hidden = mode === 'history';

    if (mode === 'history') {
      renderTelemetryChips(null);
      el('location-detail').textContent = `Showing historical GPS route for ${selected.name} (${config.timezone}). Live updates will not overwrite this route.`;
      setOverlay('');
      return;
    }

    renderTelemetryChips(selected);

    if (selected.latitude != null) {
      const note = selected.current_session_point
        ? `Captured ${fmtTime(selected.last_seen_at)} · Last server sync ${fmtTime(selected.last_sync_at)}.`
        : `Showing last known position from an earlier session (${fmtTime(selected.last_seen_at)}).`;
      el('location-detail').textContent = note;
      setOverlay('');
    } else if (selected.login_latitude != null && selected.login_longitude != null) {
      el('location-detail').textContent = `No continuous GPS points recorded yet. Showing today's login check-in location (${fmtTime(
        selected.login_at
      )}).`;
      setOverlay(`${selected.name}: Showing Login Check-in GPS (no continuous stream yet)`);
    } else {
      const why = !selected.location_tracking_enabled
        ? 'Continuous GPS tracking is currently disabled for this employee.'
        : selected.tracking_reason === 'PERMISSION_DENIED'
        ? 'Background location permission is denied on the employee phone.'
        : 'No GPS coordinates have been received for this employee yet.';
      el('location-detail').textContent = why;
      setOverlay(`${selected.name}: ${why}`);
    }
  }

  function highlightSelectedRow() {
    el('location-employees')
      .querySelectorAll('tr')
      .forEach(tr => {
        const empId = Number(tr.dataset.employeeId);
        tr.classList.toggle('is-selected', Boolean(selected && selected.employee === empId));
      });
  }

  function fitLiveMarkers() {
    const coords = [];
    lastLiveRows.forEach(r => {
      const lat = r.latitude ?? r.login_latitude;
      const lng = r.longitude ?? r.login_longitude;
      if (lat != null && lng != null) coords.push([lat, lng]);
    });
    if (coords.length === 1) {
      map.setView(coords[0], 15);
    } else if (coords.length > 1) {
      map.fitBounds(L.latLngBounds(coords), { maxZoom: 15, padding: [32, 32] });
    }
  }

  function renderLiveMarkers(rows) {
    markers.clearLayers();
    if (mode !== 'live') return;

    rows.forEach(row => {
      const hasContinuous = row.latitude != null && row.longitude != null;
      const hasLogin = !hasContinuous && row.login_latitude != null && row.login_longitude != null;
      if (!hasContinuous && !hasLogin) return;

      const lat = hasContinuous ? row.latitude : row.login_latitude;
      const lng = hasContinuous ? row.longitude : row.login_longitude;
      const meta = statusMeta(row);
      const isSelected = Boolean(selected && selected.employee === row.employee);

      if (isSelected) {
        L.circleMarker([lat, lng], {
          radius: 15,
          color: meta.color,
          weight: 2,
          fillColor: meta.color,
          fillOpacity: 0.16,
          interactive: false,
        }).addTo(markers);
      }

      const marker = L.circleMarker([lat, lng], {
        radius: isSelected ? 9 : 7,
        color: '#ffffff',
        weight: 2,
        fillColor: hasLogin ? '#7c3aed' : meta.color,
        fillOpacity: 0.95,
      });

      const tipText = hasLogin
        ? `${row.name} — Login Check-in (${fmtTime(row.login_at)})`
        : `${row.name} · ${meta.label} · ${fmtAgo(row.age_seconds)}${row.accuracy != null ? ` · ±${Math.round(row.accuracy)}m` : ''}`;
      marker.bindTooltip(makeSpan(tipText), { direction: 'top', offset: [0, -8] });
      marker.on('click', () => selectEmployee(row, true));
      marker.addTo(markers);
    });
  }

  function setMode(next) {
    if (mode !== next) resetRoute();
    mode = next;
    el('location-live').setAttribute('aria-pressed', String(mode === 'live'));
    el('location-history').setAttribute('aria-pressed', String(mode === 'history'));
    el('location-route-status').textContent =
      mode === 'live'
        ? ''
        : selected
        ? 'Loading recorded route…'
        : 'Select an employee on the left, pick a date, then click View Recorded Path.';

    if (mode === 'live') {
      renderSelectedDetails();
      renderLiveMarkers(lastLiveRows);
      if (selected) {
        const lat = selected.latitude ?? selected.login_latitude;
        const lng = selected.longitude ?? selected.login_longitude;
        if (lat != null && lng != null) map.setView([lat, lng], 15);
      }
      refresh();
    } else {
      markers.clearLayers();
      renderSelectedDetails();
      if (selected) {
        loadRoute(false, true);
      }
    }
  }

  function selectEmployee(row, focusMap = true) {
    const changed = !selected || selected.employee !== row.employee;
    selected = row;
    highlightSelectedRow();
    renderSelectedDetails();

    if (mode === 'live') {
      renderLiveMarkers(lastLiveRows);
      if (focusMap) {
        const lat = row.latitude ?? row.login_latitude;
        const lng = row.longitude ?? row.login_longitude;
        if (lat != null && lng != null) {
          map.setView([lat, lng], 15);
        }
      }
    } else if (changed || !routePoints.length) {
      loadRoute(false, true);
    }
  }

  async function refresh() {
    if (document.hidden || closed) return;
    liveRequest?.abort();
    liveRequest = new AbortController();
    const version = ++liveVersion;
    try {
      const url = new URL(root.dataset.liveUrl, window.location.origin);
      url.searchParams.set('page', String(page));
      url.searchParams.set('search', el('location-search').value.trim());
      url.searchParams.set('role', el('location-role').value);
      url.searchParams.set('tracking', el('location-tracking').value);
      url.searchParams.set('status', el('location-status-filter').value);
      if (scope === 'tracked') url.searchParams.set('enabled', '1');

      const data = await apiRead(url, liveRequest.signal);
      if (version !== liveVersion) return;

      lastLiveRows = data.results || [];
      const tbody = el('location-employees');
      tbody.replaceChildren();

      if (!lastLiveRows.length) {
        const tr = document.createElement('tr');
        const td = document.createElement('td');
        td.colSpan = 3;
        td.className = 'loc-empty-cell';
        td.textContent =
          scope === 'tracked'
            ? 'No tracked employees match these filters. Click "Select Tracked Employees" or switch to "All Staff".'
            : 'No employees match these filters.';
        tr.append(td);
        tbody.append(tr);
      } else {
        lastLiveRows.forEach(row => {
          const tr = document.createElement('tr');
          tr.dataset.employeeId = String(row.employee);
          if (selected && selected.employee === row.employee) {
            tr.classList.add('is-selected');
            selected = row;
          }
          tr.onclick = () => selectEmployee(row, true);

          // Employee col
          const nameTd = document.createElement('td');
          const btn = document.createElement('button');
          btn.type = 'button';
          btn.className = 'loc-emp-btn';
          btn.textContent = row.name;
          btn.onclick = ev => {
            ev.stopPropagation();
            selectEmployee(row, true);
          };
          const sub = document.createElement('div');
          sub.className = 'loc-subline';
          sub.textContent = row.role_display || row.role;
          const tag = document.createElement('span');
          tag.className = `loc-track-tag ${row.location_tracking_enabled ? 'on' : 'off'}`;
          tag.textContent = row.location_tracking_enabled ? 'GPS On' : 'Off';
          sub.append(tag);
          nameTd.append(btn, sub);

          // Status col
          const stTd = document.createElement('td');
          const meta = statusMeta(row);
          const pill = document.createElement('span');
          pill.className = `loc-status-pill ${meta.cls}`;
          pill.textContent = meta.label;
          const stSub = document.createElement('div');
          stSub.className = 'loc-subline';
          stSub.textContent = row.session_active
            ? row.location_state === 'ACTIVE'
              ? 'Collecting'
              : row.tracking_reason
              ? row.tracking_reason.replaceAll('_', ' ')
              : row.location_state
            : 'Signed out';
          stTd.append(pill, stSub);

          // Last seen col
          const timeTd = document.createElement('td');
          const primaryT = document.createElement('div');
          primaryT.textContent = row.last_seen_at ? fmtAgo(row.age_seconds) : row.login_at ? 'Login pin' : 'No GPS';
          const subT = document.createElement('div');
          subT.className = 'loc-subline';
          subT.textContent = row.last_seen_at ? fmtClock(row.last_seen_at) : row.login_at ? fmtClock(row.login_at) : '—';
          timeTd.append(primaryT, subT);

          tr.append(nameTd, stTd, timeTd);
          tbody.append(tr);
        });
      }

      updateKpis(lastLiveRows, data.count || 0);
      renderLiveMarkers(lastLiveRows);
      if (mode === 'live' && !didInitialFit && lastLiveRows.some(r => r.latitude != null || r.login_latitude != null)) {
        didInitialFit = true;
        if (!selected) fitLiveMarkers();
      }
      if (mode === 'live') renderSelectedDetails();

      el('location-prev').disabled = !data.previous;
      el('location-next').disabled = !data.next;
      el('location-page-number').textContent = `Page ${page} · ${data.count} employee${data.count === 1 ? '' : 's'}`;
      el('location-page-status').textContent = `Updated ${fmtClock(new Date())} (${config.timezone}) · Showing ${
        scope === 'tracked' ? 'selected tracked employees' : 'all active staff'
      }.`;
      lastRefresh = Date.now();
    } catch (error) {
      if (error.name !== 'AbortError' && version === liveVersion) {
        el('location-page-status').textContent = error.message;
      }
    }
  }

  // History Route Rendering & Playback
  function showPoint(index, panMap = false) {
    if (!routePoints.length) return;
    playIndex = Math.max(0, Math.min(index, routePoints.length - 1));
    const point = routePoints[playIndex];
    playback.clearLayers();
    if (point.display_accepted) {
      L.circleMarker([point.latitude, point.longitude], {
        radius: 9,
        color: '#ffffff',
        weight: 2,
        fillColor: '#0284c7',
        fillOpacity: 1,
      })
        .bindTooltip(makeSpan(`${fmtTime(point.recorded_at)} · ${fmtSpeed(point.speed)}`))
        .addTo(playback);
      if (panMap) map.panTo([point.latitude, point.longitude]);
    }
    el('location-scrub').value = String(playIndex);
    el('location-playback-detail').textContent = `Point ${playIndex + 1}/${routePoints.length}: ${fmtTime(
      point.recorded_at
    )} · ${point.latitude.toFixed(5)}, ${point.longitude.toFixed(5)} · ±${Math.round(point.accuracy)}m · ${fmtSpeed(
      point.speed
    )} · ${point.segment_reason.replaceAll('_', ' ')}${
      point.display_accepted ? '' : ' (excluded raw point)'
    }`;

    activeTimelineRow?.setAttribute('aria-current', 'false');
    activeTimelineRow = el('location-route-points').children[playIndex] || null;
    activeTimelineRow?.setAttribute('aria-current', 'true');
  }

  function tick() {
    if (mode !== 'history' || playIndex >= routePoints.length - 1) {
      pause();
      return;
    }
    el('location-play').textContent = 'Pause';
    const next = routePoints[playIndex + 1];
    const current = routePoints[playIndex];
    const gap = next.segment_reason !== 'CONTINUOUS';
    const delay = gap
      ? 1200
      : Math.max(80, (Date.parse(next.recorded_at) - Date.parse(current.recorded_at)) / Number(el('location-speed').value));
    if (gap) {
      el('location-playback-detail').textContent += ` · Gap (${next.segment_reason.replaceAll('_', ' ')})`;
    }
    playTimer = setTimeout(() => {
      showPoint(playIndex + 1, false);
      tick();
    }, delay);
  }

  function drawRoute() {
    pause();
    route.clearLayers();
    playback.clearLayers();
    const tbody = el('location-route-points');
    tbody.replaceChildren();

    let segment = [];
    let distance = 0;
    let breaks = 0;
    let filtered = 0;
    const accepted = [];

    const flushSegment = () => {
      if (segment.length > 1) {
        L.polyline(segment, { color: '#7c3aed', weight: 4, opacity: 0.9 }).addTo(route);
      }
      segment = [];
    };

    routePoints.forEach((point, index) => {
      if (point.segment_reason !== 'CONTINUOUS') {
        flushSegment();
        if (index) breaks++;
      }
      if (point.display_accepted) {
        segment.push([point.latitude, point.longitude]);
        accepted.push(point);
        L.circleMarker([point.latitude, point.longitude], {
          radius: 3.5,
          color: '#7c3aed',
          fillColor: '#7c3aed',
          fillOpacity: 0.8,
        })
          .bindTooltip(makeSpan(`${fmtClock(point.recorded_at)} · ±${Math.round(point.accuracy)}m · ${fmtSpeed(point.speed)}`))
          .on('click', () => {
            pause();
            showPoint(index, false);
          })
          .addTo(route);
        if (point.segment_reason === 'CONTINUOUS') {
          distance += point.distance_from_previous_m || 0;
        }
      } else {
        flushSegment();
        filtered++;
      }

      const tr = document.createElement('tr');
      const actTd = document.createElement('td');
      const wrap = document.createElement('div');
      wrap.className = 'loc-point-actions';

      const viewBtn = document.createElement('button');
      viewBtn.type = 'button';
      viewBtn.className = 'button small';
      viewBtn.textContent = 'Focus';
      viewBtn.onclick = () => {
        pause();
        showPoint(index, true);
      };

      const mapLink = document.createElement('a');
      mapLink.className = 'button small secondary';
      mapLink.href = gmapsUrl(point.latitude, point.longitude);
      mapLink.target = '_blank';
      mapLink.rel = 'noopener noreferrer';
      mapLink.textContent = 'Maps ↗';

      wrap.append(viewBtn, mapLink);
      actTd.append(wrap);

      tr.append(
        makeCell(fmtTime(point.recorded_at)),
        makeCell(`${point.latitude.toFixed(5)}, ${point.longitude.toFixed(5)}`),
        makeCell(`${Math.round(point.accuracy)} m`),
        makeCell(fmtSpeed(point.speed)),
        makeCell(point.segment_reason.replaceAll('_', ' ')),
        actTd
      );
      tbody.append(tr);
    });
    flushSegment();

    if (accepted.length) {
      const first = accepted[0];
      const last = accepted.at(-1);
      [
        [first, '#10b981', 'Start'],
        [last, '#dc2626', 'End'],
      ].forEach(([p, color, name]) =>
        L.circleMarker([p.latitude, p.longitude], {
          radius: 8,
          color: '#ffffff',
          weight: 2,
          fillColor: color,
          fillOpacity: 1,
        })
          .bindTooltip(makeSpan(`${name}: ${fmtTime(p.recorded_at)}`), { permanent: false })
          .addTo(route)
      );
      map.fitBounds(
        L.latLngBounds(accepted.map(p => [p.latitude, p.longitude])),
        { maxZoom: 16, padding: [28, 28] }
      );
      setOverlay('');
    } else if (routePoints.length === 0) {
      const tr = document.createElement('tr');
      const td = document.createElement('td');
      td.colSpan = 6;
      td.className = 'loc-empty-cell';
      td.textContent = 'No recorded GPS points found for this employee on the selected date/time range.';
      tr.append(td);
      tbody.append(tr);
      setOverlay(`${selected?.name || 'Employee'}: No recorded GPS history for ${el('location-date').value}`);
    }

    el('location-route-count').textContent = `(${routePoints.length} total · ${accepted.length} plotted)`;
    el('location-distance').textContent = routePoints.length
      ? `Recorded distance: ${(distance / 1000).toFixed(2)} km · ${breaks} gap/session break${breaks === 1 ? '' : 's'} · ${filtered} excluded raw point${filtered === 1 ? '' : 's'}`
      : '';
    el('location-play').disabled = !routePoints.length;
    el('location-scrub').disabled = !routePoints.length;
    el('location-export-csv').disabled = !routePoints.length;
    el('location-scrub').max = String(Math.max(0, routePoints.length - 1));
    if (routePoints.length) showPoint(0, false);
  }

  function queryKey() {
    return JSON.stringify([
      selected?.employee,
      el('location-date').value,
      el('location-time-from').value,
      el('location-time-to').value,
    ]);
  }

  async function loadRoute(more, autoLoadAll = true) {
    if (!selected) {
      el('location-route-status').textContent = 'Select an employee from the left list first.';
      return;
    }
    if (!more) {
      if (mode !== 'history') {
        mode = 'history';
        markers.clearLayers();
        el('location-live').setAttribute('aria-pressed', 'false');
        el('location-history').setAttribute('aria-pressed', 'true');
        renderSelectedDetails();
      }
      resetRoute();
      routeKey = queryKey();
    }
    if (mode !== 'history' || routeKey !== queryKey() || (more && !routeNext) || routePoints.length >= 10000) return;

    pause();
    routeRequest?.abort();
    routeRequest = new AbortController();
    const version = ++routeVersion;
    const key = routeKey;
    el('location-route-more').hidden = true;
    el('location-route-status').textContent = 'Loading recorded path…';

    try {
      let nextUrl = more ? routeNext : null;
      if (!nextUrl) {
        const url = new URL(root.dataset.historyUrl, window.location.origin);
        url.searchParams.set('employee', String(selected.employee));
        url.searchParams.set('date', el('location-date').value);
        url.searchParams.set('page_size', '500');
        if (el('location-time-from').value) url.searchParams.set('time_from', el('location-time-from').value);
        if (el('location-time-to').value) url.searchParams.set('time_to', el('location-time-to').value);
        nextUrl = url.toString();
      }

      let lastData = null;
      let pagesFetched = 0;
      const maxAutoPages = autoLoadAll ? 10 : 1; // up to 5,000 points automatically for full-day continuity

      while (nextUrl && pagesFetched < maxAutoPages && routePoints.length < 10000) {
        const data = await apiRead(nextUrl, routeRequest.signal);
        if (version !== routeVersion || mode !== 'history' || key !== queryKey()) return;
        lastData = data;
        const ids = new Set(routePoints.map(p => p.id));
        routePoints.push(...(data.results || []).filter(p => !ids.has(p.id)));
        nextUrl = data.next;
        pagesFetched++;
        if (nextUrl && pagesFetched < maxAutoPages) {
          el('location-route-status').textContent = `Loading route… ${routePoints.length} of ${data.count} points`;
        }
      }

      routePoints.sort((a, b) => Date.parse(a.recorded_at) - Date.parse(b.recorded_at) || a.id - b.id);
      routeNext = nextUrl;
      drawRoute();
      el('location-route-more').hidden = !routeNext || routePoints.length >= 10000;
      el('location-route-status').textContent =
        lastData && lastData.count
          ? `${fmtTime(lastData.start)} to ${fmtTime(lastData.end)} (${lastData.timezone}) · Loaded ${routePoints.length} of ${lastData.count} points.${
              routeNext ? ' Click "Load more" for additional points.' : ' Complete day loaded.'
            }`
          : `No recorded GPS history for ${selected.name} on ${el('location-date').value}.`;
    } catch (error) {
      if (error.name !== 'AbortError' && version === routeVersion) {
        el('location-route-status').textContent = error.message;
        el('location-route-more').hidden = !routeNext;
      }
    }
  }

  // Export loaded route CSV (formula-safe)
  function exportRouteCsv() {
    if (!routePoints.length || !selected) return;
    const safeCell = val => {
      const s = val == null ? '' : String(val);
      const clean = /^[=+\-@\t\r]/.test(s) ? `'${s}` : s;
      return `"${clean.replace(/"/g, '""')}"`;
    };
    const header = ['Recorded At', 'Latitude', 'Longitude', 'Accuracy (m)', 'Speed (km/h)', 'Quality / Segment', 'Google Maps'];
    const lines = [header.map(safeCell).join(',')];
    routePoints.forEach(p => {
      lines.push(
        [
          fmtTime(p.recorded_at),
          p.latitude,
          p.longitude,
          Math.round(p.accuracy),
          p.speed != null ? (Number(p.speed) * 3.6).toFixed(1) : '',
          p.segment_reason,
          gmapsUrl(p.latitude, p.longitude),
        ]
          .map(safeCell)
          .join(',')
      );
    });
    const blob = new Blob(['\ufeff' + lines.join('\r\n')], { type: 'text/csv;charset=utf-8;' });
    const link = document.createElement('a');
    link.href = URL.createObjectURL(blob);
    link.download = `route_${selected.username || selected.employee}_${el('location-date').value}.csv`;
    link.click();
    setTimeout(() => URL.revokeObjectURL(link.href), 1000);
  }

  // Inline Single-Employee Toggle
  el('location-emp-toggle').onchange = async ev => {
    if (!selected) return;
    const targetEmp = selected;
    const nextVal = ev.target.checked;
    ev.target.disabled = true;
    try {
      const res = await apiPost(root.dataset.settingsUrl, {
        employee: targetEmp.employee,
        enabled: nextVal,
      });
      targetEmp.location_tracking_enabled = res.location_tracking_enabled;
      updateEnabledBadge(res.enabled_count, null);
      renderSelectedDetails();
      el('location-page-status').textContent = `${targetEmp.name}: continuous GPS tracking ${
        nextVal ? 'enabled' : 'disabled'
      }.`;
      refresh();
    } catch (error) {
      ev.target.checked = !nextVal;
      el('location-page-status').textContent = error.message;
    } finally {
      ev.target.disabled = false;
    }
  };

  // Manage Tracked Employees Native Modal (<dialog>)
  const manageDialog = el('location-manage-dialog');

  function getFilteredManageRows() {
    const q = el('manage-search').value.trim().toLowerCase();
    const role = el('manage-role').value;
    return manageEmployees.filter(emp => {
      if (role && emp.role !== role) return false;
      if (!q) return true;
      return (
        emp.name.toLowerCase().includes(q) ||
        emp.username.toLowerCase().includes(q) ||
        (emp.designation || '').toLowerCase().includes(q)
      );
    });
  }

  function renderManageList() {
    const container = el('manage-employee-list');
    container.replaceChildren();
    const visible = getFilteredManageRows();

    el('manage-selection-count').textContent = `${manageDraftSet.size} of ${manageEmployees.length} employee${
      manageEmployees.length === 1 ? '' : 's'
    } selected`;

    if (!visible.length) {
      const empty = document.createElement('div');
      empty.className = 'loc-empty-cell';
      empty.textContent = 'No matching active employees found.';
      container.append(empty);
      return;
    }

    visible.forEach(emp => {
      const isChecked = manageDraftSet.has(emp.employee);
      const row = document.createElement('label');
      row.className = `loc-manage-row${isChecked ? ' checked' : ''}`;

      const info = document.createElement('div');
      info.className = 'loc-manage-info';
      const name = document.createElement('strong');
      name.textContent = emp.name;
      const meta = document.createElement('span');
      meta.textContent = `@${emp.username} · ${emp.role_display}${emp.designation ? ` · ${emp.designation}` : ''}`;
      info.append(name, meta);

      const input = document.createElement('input');
      input.type = 'checkbox';
      input.setAttribute('switch', '');
      input.checked = isChecked;
      input.onchange = () => {
        if (input.checked) manageDraftSet.add(emp.employee);
        else manageDraftSet.delete(emp.employee);
        row.classList.toggle('checked', input.checked);
        el('manage-selection-count').textContent = `${manageDraftSet.size} of ${manageEmployees.length} employee${
          manageEmployees.length === 1 ? '' : 's'
        } selected`;
      };

      row.append(info, input);
      container.append(row);
    });
  }

  async function openManageDialog() {
    el('manage-status').textContent = '';
    el('manage-search').value = '';
    el('manage-role').value = '';
    el('manage-employee-list').innerHTML = '<div class="loc-empty-cell">Loading active employees…</div>';
    if (!manageDialog.open) manageDialog.showModal();
    try {
      const data = await apiRead(root.dataset.settingsUrl);
      manageEmployees = data.results || [];
      manageDraftSet = new Set(manageEmployees.filter(e => e.location_tracking_enabled).map(e => e.employee));
      renderManageList();
    } catch (error) {
      el('manage-status').textContent = error.message;
    }
  }

  // Fallback light-dismiss for browsers without native <dialog closedby="any"> (Safari)
  if (!('closedBy' in HTMLDialogElement.prototype)) {
    const isOutside = (e, dlg) => {
      const r = dlg.getBoundingClientRect();
      return e.clientX < r.left || e.clientX > r.right || e.clientY < r.top || e.clientY > r.bottom;
    };
    let pressedOutside = false;
    manageDialog.addEventListener('pointerdown', e => {
      pressedOutside = isOutside(e, manageDialog);
    });
    manageDialog.addEventListener('pointerup', e => {
      if (pressedOutside && isOutside(e, manageDialog)) manageDialog.close();
    });
  }

  manageDialog.addEventListener('close', () => {
    manageDialog.returnValue = '';
  });

  el('location-manage-btn').onclick = openManageDialog;
  el('kpi-card-enabled').onclick = openManageDialog;
  el('location-setup-banner-btn').onclick = openManageDialog;
  el('manage-dialog-close').onclick = () => manageDialog.close();
  el('manage-cancel-btn').onclick = () => manageDialog.close();
  el('manage-search').oninput = renderManageList;
  el('manage-role').onchange = renderManageList;

  el('manage-select-visible').onclick = () => {
    getFilteredManageRows().forEach(emp => manageDraftSet.add(emp.employee));
    renderManageList();
  };
  el('manage-clear-visible').onclick = () => {
    getFilteredManageRows().forEach(emp => manageDraftSet.delete(emp.employee));
    renderManageList();
  };

  el('manage-save-btn').onclick = async () => {
    const btn = el('manage-save-btn');
    btn.disabled = true;
    btn.textContent = 'Saving…';
    el('manage-status').textContent = '';
    try {
      const res = await apiPost(root.dataset.settingsUrl, {
        enabled_employee_ids: Array.from(manageDraftSet),
      });
      updateEnabledBadge(res.enabled_count, manageEmployees.length);
      if (res.enabled_count > 0 && scope === 'all') {
        scope = 'tracked';
        syncScopeTabs();
      } else if (res.enabled_count === 0 && scope === 'tracked') {
        scope = 'all';
        syncScopeTabs();
      }
      manageDialog.close('saved');
      el('location-page-status').textContent = `Saved: ${res.enabled_count} employee${
        res.enabled_count === 1 ? '' : 's'
      } enabled for continuous GPS tracking.`;
      page = 1;
      didInitialFit = false;
      refresh();
    } catch (error) {
      el('manage-status').textContent = error.message;
    } finally {
      btn.disabled = false;
      btn.textContent = 'Save Selection';
    }
  };

  // Date preset buttons (Today, Yesterday, 2 Days Ago)
  function setDateDaysAgo(daysAgo) {
    const now = new Date();
    const target = new Date(now.getTime() - daysAgo * 86400000);
    // Format YYYY-MM-DD in workspace timezone
    const parts = new Intl.DateTimeFormat('en-CA', {
      timeZone: config.timezone,
      year: 'numeric',
      month: '2-digit',
      day: '2-digit',
    }).formatToParts(target);
    const get = type => parts.find(p => p.type === type)?.value || '';
    el('location-date').value = `${get('year')}-${get('month')}-${get('day')}`;
    el('location-time-from').value = '';
    el('location-time-to').value = '';
    document.querySelectorAll('.loc-preset-btn').forEach(b => {
      b.classList.toggle('active', Number(b.dataset.daysAgo) === daysAgo);
    });
    if (selected) {
      loadRoute(false, true);
    } else {
      el('location-route-status').textContent = 'Select an employee first to load their recorded path.';
    }
  }

  document.querySelectorAll('.loc-preset-btn').forEach(btn => {
    btn.onclick = () => setDateDaysAgo(Number(btn.dataset.daysAgo));
  });

  // Wire up controls
  el('location-timezone').textContent = `Timezone: ${config.timezone}`;
  el('location-route-form').onsubmit = event => {
    event.preventDefault();
    loadRoute(false, true);
  };
  ['location-date', 'location-time-from', 'location-time-to'].forEach(id => {
    el(id).oninput = () => {
      document.querySelectorAll('.loc-preset-btn').forEach(b => b.classList.remove('active'));
      resetRoute();
      el('location-route-status').textContent = 'Range changed. Click "View Recorded Path" to load.';
    };
  });
  el('location-route-more').onclick = () => loadRoute(true, false);
  el('location-export-csv').onclick = exportRouteCsv;
  el('location-live').onclick = () => setMode('live');
  el('location-history').onclick = () => setMode('history');
  el('location-view-today-route').onclick = () => setDateDaysAgo(0);
  el('location-fit-bounds').onclick = () => {
    if (mode === 'live') fitLiveMarkers();
    else if (routePoints.length) {
      const pts = routePoints.filter(p => p.display_accepted).map(p => [p.latitude, p.longitude]);
      if (pts.length) map.fitBounds(L.latLngBounds(pts), { maxZoom: 16, padding: [28, 28] });
    }
  };

  el('scope-tracked').onclick = () => {
    scope = 'tracked';
    page = 1;
    didInitialFit = false;
    syncScopeTabs();
    refresh();
  };
  el('scope-all').onclick = () => {
    scope = 'all';
    page = 1;
    didInitialFit = false;
    syncScopeTabs();
    refresh();
  };

  el('location-prev').onclick = () => {
    page = Math.max(1, page - 1);
    refresh();
  };
  el('location-next').onclick = () => {
    page++;
    refresh();
  };
  el('location-refresh').onclick = () => refresh();
  el('location-search').oninput = () => {
    liveRequest?.abort();
    ++liveVersion;
    clearTimeout(searchTimer);
    searchTimer = setTimeout(() => {
      page = 1;
      refresh();
    }, 280);
  };
  el('location-role').onchange = () => {
    page = 1;
    refresh();
  };
  el('location-tracking').onchange = () => {
    page = 1;
    refresh();
  };
  el('location-status-filter').onchange = () => {
    page = 1;
    refresh();
  };

  el('location-play').onclick = () => {
    if (playTimer) pause();
    else {
      if (playIndex === routePoints.length - 1) showPoint(0, false);
      tick();
    }
  };
  el('location-scrub').oninput = () => {
    pause();
    showPoint(Number(el('location-scrub').value), true);
  };
  el('location-speed').onchange = () => {
    if (playTimer) {
      pause();
      tick();
    }
  };

  // Live WebSocket updates + resilient polling fallback
  function connect() {
    if (closed) return;
    const conn = el('location-connection');
    conn.className = 'loc-conn-pill';
    conn.textContent = 'Connecting live updates…';
    socket = new WebSocket(
      `${window.location.protocol === 'https:' ? 'wss' : 'ws'}://${window.location.host}/ws/employee-locations/`
    );
    socket.onopen = () => {
      conn.className = 'loc-conn-pill connected';
      conn.textContent = 'Live updates active';
      refresh();
    };
    socket.onmessage = () => {
      clearTimeout(refreshTimer);
      refreshTimer = setTimeout(refresh, Math.max(0, 5000 - (Date.now() - lastRefresh)));
    };
    socket.onclose = () => {
      conn.className = 'loc-conn-pill polling';
      conn.textContent = 'Auto-refresh (10s polling)';
      if (!closed) socketTimer = setTimeout(connect, 10000);
    };
  }

  syncScopeTabs();
  connect();
  refresh();

  const fallbackTimer = setInterval(() => {
    if (Date.now() - lastRefresh >= 10000) refresh();
  }, 10000);

  document.addEventListener('visibilitychange', () => {
    if (!document.hidden) refresh();
    else pause();
  });

  window.addEventListener('pagehide', () => {
    closed = true;
    pause();
    clearInterval(fallbackTimer);
    clearTimeout(socketTimer);
    clearTimeout(refreshTimer);
    clearTimeout(searchTimer);
    routeRequest?.abort();
    liveRequest?.abort();
    if (socket) {
      socket.onclose = null;
      socket.close();
    }
  });

  window.addEventListener('pageshow', event => {
    if (event.persisted) window.location.reload();
  });
})();
