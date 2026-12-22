import { escHtml, refreshIcons } from './ui.js';

export function initSystemMonitor(root = document) {
  const monitor = root.querySelector('.system-monitor');
  if (!monitor || monitor.dataset.initialized === 'true') return;
  monitor.dataset.initialized = 'true';

  const byId = (id) => document.getElementById(id);
  const inspect = byId('inspect-installation');
  inspect?.addEventListener('click', async () => {
    const output = byId('installation-results');
    inspect.disabled = true;
    output.textContent = 'Checking services and measuring storage…';
    try {
      const response = await fetch('/admin/api/installation');
      if (!response.ok) throw new Error();
      output.innerHTML = Object.entries(await response.json())
        .map(([k, v]) => `<div><span>${escHtml(k)}</span><b>${escHtml(String(v))}</b></div>`)
        .join('');
    } catch {
      output.textContent = 'Inspection unavailable. Try again later.';
    } finally {
      inspect.disabled = false;
    }
  });
  const cpuValue = byId('cpu-value');
  const cpuBar = byId('cpu-bar');
  const ramValue = byId('ram-value');
  const ramSub = byId('ram-sub');
  const ramBar = byId('ram-bar');
  const poolValue = byId('pool-value');
  const poolSub = byId('pool-sub');
  const poolBar = byId('pool-bar');
  const confirmBackdrop = byId('monitor-confirm-backdrop');
  const confirmTitle = byId('monitor-confirm-title');
  const confirmMessage = byId('monitor-confirm-message');
  const confirmCancel = byId('monitor-confirm-cancel');
  const confirmSubmit = byId('monitor-confirm-submit');
  const wrappedRegenerateForm = byId('wrapped-regenerate-form');
  const wrappedRegenerateSubmit = byId('wrapped-regenerate-submit');
  const userField = (id) => byId(`user-statistics-${id}`);
  const usersPeriod = userField('period');
  const usersSort = userField('sort');
  const usersRefresh = userField('refresh');
  const usersStatus = userField('status');
  const usersBody = userField('body');
  const userCount = userField('users');
  const usersActive = userField('active');
  const usersListens = userField('listens');
  const usersTime = userField('time');
  const usersPrev = userField('prev');
  const usersNext = userField('next');
  const usersPage = userField('page');
  const freeSpace = byId('monitor-free-space');
  const networkCheck = byId('monitor-check-network');
  const networkResult = byId('monitor-network-result');
  networkCheck?.addEventListener('click', async () => {
    if (!networkResult || networkCheck.disabled) return;
    networkCheck.disabled = true;
    networkResult.textContent = 'Checking server connectivity…';
    const controller = new AbortController();
    const timeout = setTimeout(() => controller.abort(), 9000);
    try {
      const response = await fetch('/admin/api/system-connectivity', { signal: controller.signal, cache: 'no-store' });
      if (!response.ok) throw new Error();
      const data = await response.json();
      networkResult.textContent = `Cloudflare DNS · ${data.dns} / GitHub HTTPS · ${data.https} / Tunnel · ${data.tunnel} / Updater · ${data.updater} / Navidrome · ${data.navidrome}`;
    } catch {
      networkResult.textContent = 'Check unavailable. Try again in a minute.';
    } finally {
      clearTimeout(timeout);
      networkCheck.disabled = false;
    }
  });
  let pendingForm = null;
  let confirmTrigger = null;
  let statsTimer = null;
  let statsController = null;
  let usersTimer = null;
  let usersController = null;
  let stopped = false;
  let usersOffset = 0;
  const usersLimit = 25;
  const isVisible = (node) => node && !node.closest('[data-settings-panel]')?.hidden;

  function stopPolling() {
    stopped = true;
    if (statsTimer) clearInterval(statsTimer);
    if (usersTimer) clearInterval(usersTimer);
    document.removeEventListener('visibilitychange', handleVisibilityChange);
    window.removeEventListener('online', handleVisibilityChange);
    statsTimer = null;
    usersTimer = null;
    statsController?.abort();
    usersController?.abort();
    usersController = null;
  }

  async function refreshStats() {
    if (!monitor.isConnected) {
      stopPolling();
      return;
    }
    if (document.hidden || !navigator.onLine || statsController || !isVisible(cpuValue)) return;
    const controller = new AbortController();
    statsController = controller;
    const timeout = setTimeout(() => controller.abort(), 12000);
    try {
      const res = await fetch('/admin/api/system-stats', { credentials: 'same-origin', signal: controller.signal });
      if (res.status === 401 || res.status === 403) stopPolling();
      if (!res.ok) return;
      const data = await res.json();
      if (data.error) return;

      cpuValue.textContent = data.cpu_usage;
      if (cpuBar) cpuBar.style.width = `${data.cpu_usage}%`;
      if (ramValue) ramValue.textContent = data.ram.percent;
      if (ramSub) ramSub.textContent = `${data.ram.used_gb}GB / ${data.ram.total_gb}GB`;
      if (ramBar) ramBar.style.width = `${data.ram.percent}%`;
      if (freeSpace && data.disk) {
        freeSpace.textContent = `${data.disk.free_gb} GiB free on library volume${data.disk.low ? ' · Low space' : ''}`;
        freeSpace.style.color = data.disk.low ? 'var(--monitor-red)' : '';
      }
      const room = byId('pool-room');
      if (room && data.disk?.reserve_gb != null)
        room.textContent = `${data.disk.available_gb.toFixed(2)} GiB available for music · ${data.disk.reserve_gb} GiB reserved`;
      if (poolValue) poolValue.textContent = data.pool.percent;
      if (poolSub) poolSub.textContent = `${data.pool.used} GiB used of ${data.pool.limit} GiB`;
      if (poolBar) {
        poolBar.style.width = `${data.pool.percent}%`;
        poolBar.style.background = data.pool.percent > 90 ? 'var(--monitor-red)' : 'var(--monitor-blue)';
      }
    } catch {
    } finally {
      clearTimeout(timeout);
      statsController = null;
    }
  }

  function formatListeningTime(seconds) {
    const totalMinutes = Math.max(0, Math.round(Number(seconds || 0) / 60));
    if (totalMinutes < 60) return `${totalMinutes}m`;
    const hours = Math.floor(totalMinutes / 60);
    const minutes = totalMinutes % 60;
    return minutes ? `${hours}h ${minutes}m` : `${hours}h`;
  }

  function formatDate(value) {
    if (!value) return 'Never';
    const date = new Date(value);
    return Number.isNaN(date.getTime()) ? 'Unknown' : date.toLocaleString();
  }

  function renderUserStatistics(data) {
    const totals = data.totals || {};
    if (userCount) userCount.textContent = Number(totals.users || 0).toLocaleString();
    if (usersActive) usersActive.textContent = Number(totals.active_users || 0).toLocaleString();
    if (usersListens) usersListens.textContent = Number(totals.qualified_listens || 0).toLocaleString();
    if (usersTime) usersTime.textContent = formatListeningTime(totals.listening_seconds);

    const users = Array.isArray(data.users) ? data.users : [];
    if (usersBody) {
      usersBody.innerHTML = users.length
        ? users
            .map((user) => {
              const topTrack = user.top_track
                ? `${escHtml(user.top_track.title)} · ${escHtml(user.top_track.artist)}`
                : 'No qualified listens';
              const statusLabel = user.data_status === 'unavailable' ? 'Statistics unavailable' : '';
              return `<tr>
                <td data-label="User">
                  <strong>${escHtml(user.username)}</strong>
                  <span>${user.is_active ? 'Active' : 'Inactive'}${user.is_admin ? ' · Admin' : ''}${statusLabel ? ` · ${statusLabel}` : ''}</span>
                </td>
                <td data-label="Listening">
                  <strong>${formatListeningTime(user.listening_seconds)}</strong>
                  <span>${Number(user.qualified_listens || 0).toLocaleString()} listens · ${Number(user.unique_tracks || 0).toLocaleString()} tracks</span>
                </td>
                <td data-label="Collection">
                  <strong>${Number(user.playlist_count || 0).toLocaleString()} playlists</strong>
                  <span>${Number(user.favorite_count || 0).toLocaleString()} favorites</span>
                </td>
                <td data-label="Top music">
                  <strong>${topTrack}</strong>
                  <span>${user.top_artist ? `Top artist: ${escHtml(user.top_artist)}` : 'No top artist yet'}</span>
                </td>
                <td data-label="Last listen">
                  <strong>${escHtml(formatDate(user.last_listen_at))}</strong>
                  <span>Account access: ${escHtml(formatDate(user.last_access))}</span>
                </td>
              </tr>`;
            })
            .join('')
        : '<tr><td colspan="5" class="monitor-empty">No regular users found.</td></tr>';
    }

    const pagination = data.pagination || {};
    const total = Number(pagination.total || 0);
    const start = total ? Number(pagination.offset || 0) + 1 : 0;
    const end = Math.min(Number(pagination.offset || 0) + Number(pagination.limit || usersLimit), total);
    if (usersPage) usersPage.textContent = `${start}–${end} of ${total}`;
    if (usersPrev) usersPrev.disabled = usersOffset <= 0;
    if (usersNext) usersNext.disabled = usersOffset + usersLimit >= total;
    if (usersStatus) {
      usersStatus.textContent = `Updated ${formatDate(data.generated_at)} · refreshes every 30 seconds`;
      usersStatus.classList.remove('error');
    }
  }

  async function refreshUserStatistics(force = false) {
    if (
      stopped ||
      document.hidden ||
      !navigator.onLine ||
      !monitor.isConnected ||
      !isVisible(usersBody) ||
      (!force && usersController)
    )
      return;
    usersController?.abort();
    const controller = new AbortController();
    const timeout = setTimeout(() => controller.abort(new Error('Statistics request timed out.')), 12000);
    usersController = controller;
    if (usersRefresh) usersRefresh.disabled = true;
    if (usersStatus) usersStatus.textContent = 'Refreshing user statistics…';
    const period = usersPeriod?.value || '30d';
    const sort = usersSort?.value || 'listening_seconds';
    const order = sort === 'username' ? 'asc' : 'desc';
    const params = new URLSearchParams({
      period,
      sort,
      order,
      limit: String(usersLimit),
      offset: String(usersOffset)
    });
    try {
      const response = await fetch(`/admin/api/user-statistics?${params}`, {
        credentials: 'same-origin',
        signal: controller.signal
      });
      if (response.status === 401 || response.status === 403) {
        if (usersStatus) {
          usersStatus.textContent = 'Admin session expired. Sign in again to refresh statistics.';
          usersStatus.classList.add('error');
        }
        stopPolling();
        return;
      }
      const data = await response.json();
      if (!response.ok) throw new Error(data.error || `HTTP ${response.status}`);
      if (usersController === controller) renderUserStatistics(data);
    } catch (error) {
      if (error.name === 'AbortError' || usersController !== controller) return;
      if (usersStatus) {
        usersStatus.textContent = error.message || 'Unable to load user statistics.';
        usersStatus.classList.add('error');
      }
    } finally {
      clearTimeout(timeout);
      if (usersController === controller) {
        usersController = null;
        if (usersRefresh) usersRefresh.disabled = false;
      }
    }
  }

  function handleVisibilityChange() {
    if (stopped) return;
    if (!monitor.isConnected) {
      stopPolling();
      return;
    }
    if (!document.hidden) {
      refreshStats();
      refreshUserStatistics();
    }
  }

  function closeConfirmModal() {
    if (!confirmBackdrop) return;
    confirmBackdrop.classList.remove('show');
    confirmBackdrop.setAttribute('aria-hidden', 'true');
    pendingForm = null;
    confirmTrigger?.focus();
    confirmTrigger = null;
  }

  function openConfirmModal(form) {
    if (!confirmBackdrop || !confirmTitle || !confirmMessage) {
      form.submit();
      return;
    }
    pendingForm = form;
    confirmTrigger = document.activeElement;
    confirmTitle.textContent = form.dataset.title || 'Confirm action';
    confirmMessage.textContent = form.dataset.confirm || 'This action requires confirmation.';
    confirmBackdrop.classList.add('show');
    confirmBackdrop.setAttribute('aria-hidden', 'false');
    confirmCancel?.focus();
  }

  monitor.querySelectorAll('.monitor-form[data-confirm]').forEach((form) => {
    form.addEventListener('submit', (event) => {
      event.preventDefault();
      openConfirmModal(form);
    });
  });

  confirmCancel?.addEventListener('click', closeConfirmModal);
  confirmBackdrop?.addEventListener('click', (event) => {
    if (event.target === confirmBackdrop) closeConfirmModal();
  });
  confirmSubmit?.addEventListener('click', () => {
    if (!pendingForm) return;
    const form = pendingForm;
    closeConfirmModal();
    form.submit();
  });
  confirmBackdrop?.addEventListener('keydown', (event) => {
    if (event.key === 'Escape' && confirmBackdrop?.classList.contains('show')) {
      closeConfirmModal();
    }
  });

  wrappedRegenerateForm?.addEventListener('submit', () => {
    if (!wrappedRegenerateSubmit) return;
    wrappedRegenerateSubmit.disabled = true;
    wrappedRegenerateSubmit.innerHTML =
      '<i data-lucide="loader-2" style="animation: spin 1s linear infinite;"></i><span>Queuing...</span>';
    refreshIcons(wrappedRegenerateSubmit);
  });

  usersPeriod?.addEventListener('change', () => {
    usersOffset = 0;
    refreshUserStatistics(true);
  });
  usersSort?.addEventListener('change', () => {
    usersOffset = 0;
    refreshUserStatistics(true);
  });
  usersRefresh?.addEventListener('click', () => refreshUserStatistics(true));
  usersPrev?.addEventListener('click', () => {
    usersOffset = Math.max(0, usersOffset - usersLimit);
    refreshUserStatistics(true);
  });
  usersNext?.addEventListener('click', () => {
    usersOffset += usersLimit;
    refreshUserStatistics(true);
  });
  const tabs = monitor.querySelector('.settings-tabbar');
  for (const event of ['click', 'keydown']) {
    tabs?.addEventListener(event, () => setTimeout(handleVisibilityChange, 0));
  }
  document.addEventListener('visibilitychange', handleVisibilityChange);
  window.addEventListener('online', handleVisibilityChange);

  refreshStats();
  refreshUserStatistics();
  statsTimer = window.setInterval(refreshStats, 10000);
  usersTimer = window.setInterval(refreshUserStatistics, 30000);
}
