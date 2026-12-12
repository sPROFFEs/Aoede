/**
 * sync.js - single heartbeat/sync coordinator for favorites, playlists and UI.
 */

import * as state from './state.js';
import * as api from './api.js';
import * as ui from './ui.js';
import * as offlineStore from './offline_store.js';
import * as appearance from './appearance.js';

const HEARTBEAT_MS = 30000;
let syncController = null;
let userDataStale = false;
let handlers = {
  renderSidebarPlaylists: null,
  refreshRecentActivity: null
};

export function setSyncHandlers(nextHandlers = {}) {
  handlers = { ...handlers, ...nextHandlers };
}

export function startHeartbeatSync() {
  if (document.visibilityState === 'hidden') return;

  if (!state.heartbeatInterval) state.setHeartbeatInterval(setInterval(checkSyncState, HEARTBEAT_MS));
  checkSyncState();
}

export function markUserDataStale() {
  userDataStale = true;
}

export function stopHeartbeatSync() {
  syncController?.abort();
  if (!state.heartbeatInterval) return;
  clearInterval(state.heartbeatInterval);
  state.setHeartbeatInterval(null);
}

export function initHeartbeatLifecycle() {
  if (window.__aoedeHeartbeatLifecycleBound) return;
  window.__aoedeHeartbeatLifecycleBound = true;

  document.addEventListener('visibilitychange', () => {
    if (document.visibilityState === 'hidden') {
      stopHeartbeatSync();
    } else {
      startHeartbeatSync();
    }
  });

  window.addEventListener('pageshow', () => {
    startHeartbeatSync();
  });

  window.addEventListener('pagehide', () => {
    stopHeartbeatSync();
  });
}

export async function requestSyncRefresh() {
  try {
    await fetch(`${state.API}/sync-refresh`, { method: 'POST' });
  } catch (e) {
    console.error('[SYNC] Refresh request error:', e);
  }
}

export async function checkSyncState() {
  if (
    syncController ||
    document.visibilityState === 'hidden' ||
    (typeof navigator !== 'undefined' && !navigator.onLine)
  )
    return;
  const controller = new AbortController();
  syncController = controller;
  const isCurrent = state.viewGuard();
  const timeout = setTimeout(() => controller.abort(), 20000);
  try {
    void offlineStore.flushPendingActions().catch(() => {});

    const appearanceGeneration = appearance.requestGeneration;
    const res = await fetch(`${state.API}/sync-state`, { signal: controller.signal });
    if (!res.ok) return;

    const syncState = await res.json();
    appearance.syncTheme(syncState, appearanceGeneration);

    if (userDataStale || (state.lastSyncVersion !== null && syncState.version !== state.lastSyncVersion)) {
      // Do not replace a collaborator's in-progress form or drag gesture.
      if (document.querySelector('#modal-container .modal, .track-row.dragging')) return;
      console.log('[SYNC] State changed, updating...');

      const plsRes = await fetch(`${state.API}/playlists`, { signal: controller.signal });
      if (!plsRes.ok) return;
      const playlists = await plsRes.json();
      if (!Array.isArray(playlists)) return;
      state.setUserFavorites(new Set(syncState.fav_ids));
      state.setUserPlaylists(playlists);
      userDataStale = false;
      offlineStore.saveLibrarySnapshot('playlists', playlists);
      if (handlers.renderSidebarPlaylists) handlers.renderSidebarPlaylists();
      else if (window.renderSidebarPlaylists) window.renderSidebarPlaylists();
      if (handlers.refreshRecentActivity) await handlers.refreshRecentActivity({ signal: controller.signal });

      ui.updateFullscreenPlayButton();

      document.querySelectorAll('.like-btn').forEach((btn) => {
        const trackId = parseInt(btn.dataset.trackId);
        if (!isNaN(trackId)) {
          const isLiked = state.userFavorites.has(trackId);
          btn.innerHTML = `<i data-lucide="heart" ${isLiked ? 'fill="var(--accent)"' : ''}></i>`;
        }
      });
      if (window.lucide) lucide.createIcons();
      if (isCurrent() && ['library', 'playlist'].includes(state.currentViewName) && window.loadView) {
        const container = document.getElementById('view-container');
        const scrollTop = container?.scrollTop || 0;
        const refresh = window.loadView(state.currentViewName, state.currentViewParam, { pushHistory: false });
        const stillCurrent = state.viewGuard();
        await refresh;
        if (stillCurrent() && container) container.scrollTop = scrollTop;
      }
    }

    state.setLastSyncVersion(syncState.version);
    if (
      state.currentViewName === 'playlist' &&
      isCurrent() &&
      /^fed_\d+_\d+$/.test(String(state.currentViewParam)) &&
      !document.querySelector('#modal-container .modal, .track-row.dragging')
    ) {
      const title = document.getElementById(`playlist-title-${state.currentViewParam}`);
      const res = await fetch(api.playlistPath(state.currentViewParam), { signal: controller.signal });
      if (!isCurrent()) return;
      if ([403, 404].includes(res.status))
        await window.loadView('playlist', state.currentViewParam, { pushHistory: false });
      else if (res.ok && title) {
        const data = await res.json();
        if (!isCurrent()) return;
        if (Number(data.revision) !== Number(title.dataset.revision))
          await window.loadView('playlist', state.currentViewParam, { pushHistory: false });
      }
    }
  } catch (e) {
    // Heartbeat is non-critical.
  } finally {
    clearTimeout(timeout);
    syncController = null;
  }
}
