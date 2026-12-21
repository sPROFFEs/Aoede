/**
 * api.js - API Communication Layer
 * Centralized API calls and data fetching
 */

import * as state from './state.js';
import * as offlineStore from './offline_store.js';

export async function submitTrackDeleteRequest(trackId, reason) {
  try {
    const res = await fetch(`${state.API}/tracks/${trackId}/delete-request`, {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ reason })
    });
    const data = await res.json().catch(() => ({}));
    if (!res.ok) {
      return { ok: false, error: data.error || `HTTP ${res.status}` };
    }
    return { ok: true, message: data.message || 'Request submitted' };
  } catch (e) {
    console.error('[TRACK-DELETE-REQUEST] Error:', e);
    return { ok: false, error: 'Network error' };
  }
}

// === PLAYLISTS API ===

export function playlistPath(id, suffix = '') {
  const remote = /^fed_(\d+)_(\d+)$/.exec(String(id));
  return remote
    ? `${state.API}/federation/proxy/${remote[1]}/collections/${remote[2]}${suffix}`
    : `${state.API}/playlists/${encodeURIComponent(id)}${suffix}`;
}

export async function fetchPlaylists(options = {}, preview, scope = preview ? 'local' : 'all') {
  const res = await fetch(`${state.API}/playlists?scope=${scope}`, options);
  if (!res.ok)
    throw Object.assign(new Error(`Could not load collections (HTTP ${res.status})`), { status: res.status });
  const data = await res.json();
  if (preview && res.headers.get('X-Aoede-Remote') === '1') {
    preview(data);
    try {
      return data.concat(await fetchPlaylists(options, null, 'remote'));
    } catch (e) {
      if (e.name === 'AbortError' || [401, 403].includes(e.status)) throw e;
    }
  }
  return data;
}

export async function fetchPlaylist(playlistId) {
  try {
    const res = await fetch(playlistPath(playlistId));
    if (res.ok) return await res.json();
  } catch (e) {
    console.error('[PLAYLIST] Fetch error:', e);
  }
  return null;
}

export async function fetchLibraryFacets(kind, options = {}, requestOptions = {}) {
  const params = new URLSearchParams({ kind, paged: 'true', ...options });
  const res = await fetch(`${state.API}/library/facets?${params}`, requestOptions);
  if (!res.ok) throw Object.assign(new Error(`Library request failed (${res.status})`), { status: res.status });
  return await res.json();
}

export async function fetchLibraryTracks(filters = {}, requestOptions = {}) {
  const params = new URLSearchParams({ paged: 'true', ...filters });
  const res = await fetch(`${state.API}/library/tracks?${params}`, requestOptions);
  if (!res.ok) throw Object.assign(new Error(`Library request failed (${res.status})`), { status: res.status });
  return await res.json();
}

export async function createSmartPlaylistApi(payload) {
  const res = await fetch(`${state.API}/smart-playlists`, {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify(payload)
  });
  const data = await res.json().catch(() => ({}));
  if (!res.ok) throw new Error(data.error || `Create failed (${res.status})`);
  return data;
}

export async function updateSmartPlaylistApi(playlistId, payload) {
  const res = await fetch(`${state.API}/smart-playlists/${playlistId}`, {
    method: 'PUT',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify(payload)
  });
  const data = await res.json().catch(() => ({}));
  if (!res.ok) throw new Error(data.error || `Update failed (${res.status})`);
  return data;
}

export async function previewSmartPlaylistApi(rules) {
  const res = await fetch(`${state.API}/smart-playlists/preview`, {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify({ rules })
  });
  const data = await res.json().catch(() => ({}));
  if (!res.ok) throw new Error(data.error || `Preview failed (${res.status})`);
  return data;
}

export async function refreshSmartPlaylistApi(playlistId) {
  const res = await fetch(`${state.API}/smart-playlists/${playlistId}/refresh`, { method: 'POST' });
  const data = await res.json().catch(() => ({}));
  if (!res.ok) throw new Error(data.error || `Refresh failed (${res.status})`);
  return data;
}

export async function reorderPlaylistApi(playlistId, items, revision = null) {
  try {
    const res = await fetch(playlistPath(playlistId, `/reorder`), {
      method: 'PATCH',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ items, revision })
    });
    if (!res.ok) return null;
    return await res.json();
  } catch (e) {
    console.error('[PLAYLIST] Reorder error:', e);
    return null;
  }
}

// === RECOMMENDATIONS API ===

export async function fetchRecommendations(options = {}) {
  const res = await fetch(`${state.API}/recommendations`, options);
  if (!res.ok) throw new Error(`Recommendations unavailable (HTTP ${res.status})`);
  return await res.json();
}

// === PLAYBACK QUEUE STATE API ===

async function queueRequest(method, payload, suffix = '') {
  if (window.AOEDE_NATIVE_OFFLINE || !navigator.onLine) return null;
  const controller = new AbortController();
  const timer = setTimeout(() => controller.abort(), method === 'GET' ? 2500 : 10000);
  try {
    const res = await fetch(`${state.API}/playback/queue-state${suffix}`, {
      method,
      signal: controller.signal,
      cache: 'no-store',
      headers: payload ? { 'Content-Type': 'application/json' } : {},
      body: JSON.stringify(payload)
    });
    if (res.ok) return await res.json();
    if (res.status === 409) return { conflict: true };
    if (suffix && [404, 405].includes(res.status)) return { progress_sync: false };
  } catch (e) {
    console.warn('[PLAYBACK] Queue request failed:', e);
  } finally {
    clearTimeout(timer);
  }
  return null;
}

export const fetchPlaybackQueueState = () => queueRequest('GET');
export const savePlaybackQueueState = (payload) =>
  payload?.updated_at
    ? queueRequest('POST', payload, '/progress')
    : queueRequest(payload ? 'PUT' : 'DELETE', payload || undefined);

export async function fetchPlaybackVolume() {
  try {
    const res = await fetch(`${state.API}/playback/volume`);
    if (res.ok) return await res.json();
  } catch (e) {
    console.warn('[PLAYBACK] Volume fetch failed:', e);
  }
  return null;
}

export async function savePlaybackVolume(volume) {
  try {
    const res = await fetch(`${state.API}/playback/volume`, {
      method: 'PUT',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ volume })
    });
    return res.ok;
  } catch (e) {
    console.warn('[PLAYBACK] Volume save failed:', e);
    return false;
  }
}

export async function fetchMixes(options = {}) {
  const res = await fetch(`${state.API}/mixes`, options);
  if (!res.ok) throw new Error(`Mixes unavailable (HTTP ${res.status})`);
  return await res.json();
}

export async function fetchDiscoveryFeed(limit = 20, category = 'all') {
  const controller = new AbortController();
  const timeout = setTimeout(() => controller.abort(), 20000);
  try {
    const suffix = category === 'all' ? '' : `&category=${encodeURIComponent(category)}`;
    const res = await fetch(`${state.API}/discovery/feed?limit=${limit}${suffix}`, { signal: controller.signal });
    if (!res.ok) throw new Error(`Discovery unavailable (HTTP ${res.status})`);
    return await res.json();
  } finally {
    clearTimeout(timeout);
  }
}

export async function fetchArtist(name) {
  try {
    const res = await fetch(`${state.API}/artist/${encodeURIComponent(name)}`);
    if (res.ok) return await res.json();
  } catch (e) {
    console.error('[ARTIST] Fetch error:', e);
  }
  return null;
}

export async function fetchSmartRadio(artist, title, limit = 30) {
  try {
    const url = `${state.API}/radio/track?artist=${encodeURIComponent(artist)}&title=${encodeURIComponent(title)}&limit=${limit}`;
    const res = await fetch(url);
    if (res.ok) return await res.json();
  } catch (e) {
    console.error('[RADIO] Smart radio fetch error:', e);
  }
  return null;
}

export async function fetchMixDetail(mixKey) {
  try {
    const res = await fetch(`${state.API}/mixes/${encodeURIComponent(mixKey)}`);
    if (res.ok) return await res.json();
  } catch (e) {
    console.error('[MIX] Detail error:', e);
  }
  return null;
}

export async function saveMixAsPlaylist(mixKey, name) {
  try {
    const res = await fetch(`${state.API}/mixes/${encodeURIComponent(mixKey)}/save`, {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ name })
    });
    if (res.ok) return await res.json();
  } catch (e) {
    console.error('[MIX] Save error:', e);
  }
  return null;
}

export async function fetchWrapped(year, { forceRefresh = false, summary = true, signal, strict = false } = {}) {
  try {
    const params = new URLSearchParams();
    if (forceRefresh) params.set('force_refresh', 'true');
    if (!summary) params.set('summary', 'false');
    const query = params.toString();
    const suffix = query ? `?${query}` : '';
    const res = await fetch(`${state.API}/wrapped/${encodeURIComponent(year)}${suffix}`, { cache: 'no-store', signal });
    if (res.ok) return await res.json();
    if (strict) throw new Error(`Wrapped unavailable (HTTP ${res.status})`);
  } catch (e) {
    if (strict) throw e;
    console.error('[WRAPPED] Fetch error:', e);
  }
  return null;
}

export async function fetchWrappedParty(year, { forceRefresh = false } = {}) {
  try {
    const suffix = forceRefresh ? '?force_refresh=true' : '';
    const res = await fetch(`${state.API}/wrapped/${encodeURIComponent(year)}/party${suffix}`);
    if (res.ok) return await res.json();
  } catch (e) {
    console.error('[WRAPPED] Party fetch error:', e);
  }
  return null;
}

export async function saveWrappedTopSongsPlaylist(year) {
  try {
    const res = await fetch(`${state.API}/wrapped/${encodeURIComponent(year)}/top-songs/playlist`, { method: 'POST' });
    if (res.ok) return await res.json();
  } catch (e) {
    console.error('[WRAPPED] Save playlist error:', e);
  }
  return null;
}

export function recordListenEvent(payload) {
  if (typeof navigator !== 'undefined' && !navigator.onLine) {
    offlineStore.queueAction('listen_progress', payload);
    return;
  }
  try {
    const body = JSON.stringify(payload);
    fetch(`${state.API}/activity/listen`, {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body,
      keepalive: true
    }).catch(() => {
      offlineStore.queueAction('listen_progress', payload);
    });
  } catch (e) {
    console.error('[ACTIVITY] Listen tracking error:', e);
    offlineStore.queueAction('listen_progress', payload);
  }
}

export async function fetchUserProfile(username) {
  try {
    const remote = /^fed:(\d+):(\d+)$/.exec(String(username));
    const res = await fetch(
      remote
        ? `${state.API}/federation/proxy/${remote[1]}/users/${remote[2]}`
        : `/user/profile/${encodeURIComponent(username)}`
    );
    if (res.ok) return await res.json();
  } catch (e) {
    console.error('[PROFILE] Fetch error:', e);
  }
  return null;
}

let usersCache = null;
export function fetchUsersList({ refresh = false } = {}) {
  const owner = window.USER_DATA?.username;
  if (!owner) {
    usersCache = null;
    return Promise.resolve([]);
  }
  if (usersCache?.owner === owner && (usersCache.pending || (!refresh && usersCache.until > Date.now())))
    return usersCache.pending || Promise.resolve(usersCache.items);
  const entry = { owner, until: 0, items: [], pending: null };
  usersCache = entry;
  entry.pending = (async () => {
    const controller = new AbortController();
    const timeout = setTimeout(() => controller.abort(), 10000);
    try {
      const res = await fetch('/user/list', { signal: controller.signal });
      if (!res.ok) return [];
      const items = await res.json();
      if (usersCache !== entry || window.USER_DATA?.username !== owner || !Array.isArray(items)) return [];
      entry.items = items;
      entry.until = Date.now() + 30000;
      return items;
    } catch (_) {
      return [];
    } finally {
      clearTimeout(timeout);
    }
  })().finally(() => {
    entry.pending = null;
  });
  return entry.pending;
}

export async function fetchRandomTrack() {
  try {
    const res = await fetch(`${state.API}/random-track`);
    if (res.ok) return await res.json();
  } catch (e) {
    console.error('[RANDOM] Fetch error:', e);
  }
  return null;
}

// === FAVORITES LIST ===
