/**
 * offline_store.js - Cross-platform IndexedDB Offline Storage & Synchronization
 *
 * Provides resilient local audio, metadata snapshots, and deferred action queues
 * for desktop browsers, mobile Safari (iOS PWA), Android Chrome, and WebView wrapper.
 */

const DB_NAME = 'aoede_offline_db';
const DB_VERSION = 1;
const APP_VERSION = '1.0';

let _dbPromise = null;
const _offlineTrackIdSet = new Set();
let _isInitialized = false;
let _isFlushing = false;
const pendingDownloads = new Map();
let downloadGeneration = 0;

function transactionDone(tx) {
  return new Promise((resolve, reject) => {
    tx.oncomplete = () => resolve();
    tx.onabort = () => reject(tx.error || new Error('Offline storage operation aborted'));
  });
}

/**
 * Open or upgrade the IndexedDB database
 */
export function getDB() {
  if (_dbPromise) return _dbPromise;

  _dbPromise = new Promise((resolve, reject) => {
    const idb =
      typeof window !== 'undefined'
        ? window.indexedDB
        : typeof globalThis !== 'undefined'
          ? globalThis.indexedDB
          : null;
    if (!idb) {
      reject(new Error('IndexedDB is not supported in this environment.'));
      return;
    }

    const request = idb.open(DB_NAME, DB_VERSION);

    request.onupgradeneeded = (event) => {
      const db = event.target.result;

      // 1. tracks: Metadata and download records
      if (!db.objectStoreNames.contains('tracks')) {
        const trackStore = db.createObjectStore('tracks', { keyPath: 'track_id' });
        trackStore.createIndex('downloaded_at', 'downloaded_at', { unique: false });
        trackStore.createIndex('status', 'status', { unique: false });
      }

      // 2. audio: Complete audio Blob storage
      if (!db.objectStoreNames.contains('audio')) {
        db.createObjectStore('audio', { keyPath: 'track_id' });
      }

      // 3. library_snapshots: Cached library, playlists, favorites, and home feeds
      if (!db.objectStoreNames.contains('library_snapshots')) {
        db.createObjectStore('library_snapshots', { keyPath: 'snapshot_name' });
      }

      // 4. pending_actions: Offline mutation queue for background synchronization
      if (!db.objectStoreNames.contains('pending_actions')) {
        const actionStore = db.createObjectStore('pending_actions', { keyPath: 'action_id', autoIncrement: true });
        actionStore.createIndex('created_at', 'created_at', { unique: false });
        actionStore.createIndex('type', 'type', { unique: false });
      }
    };

    let blocked = false;
    request.onblocked = () => {
      blocked = true;
      reject(new Error('Offline storage is waiting for another tab.'));
    };

    request.onsuccess = () => {
      const db = request.result;
      db.onversionchange = () => {
        db.close();
        _dbPromise = null;
      };
      if (blocked) {
        db.onversionchange();
        return;
      }
      resolve(db);
    };

    request.onerror = () => {
      _dbPromise = null;
      reject(request.error);
    };
  });

  return _dbPromise;
}

/**
 * Initialize offline store on startup:
 *  - Cleans up any interrupted/incomplete downloads
 *  - Caches available offline track IDs in memory for instant lookups
 */
export async function initOfflineStore() {
  if (_isInitialized) return;
  try {
    const db = await getDB();

    // Clean up partial downloads (status !== 'complete') and populate ID cache
    const tx = db.transaction(['tracks', 'audio'], 'readwrite');
    const trackStore = tx.objectStore('tracks');
    const audioStore = tx.objectStore('audio');

    const getAllReq = trackStore.getAll();
    getAllReq.onsuccess = () => {
      const allRecords = getAllReq.result || [];
      _offlineTrackIdSet.clear();

      for (const record of allRecords) {
        if (record.status !== 'complete') {
          // Incomplete or interrupted download from previous crash
          trackStore.delete(record.track_id);
          audioStore.delete(record.track_id);
        } else {
          _offlineTrackIdSet.add(Number(record.track_id));
        }
      }
      _isInitialized = true;
    };
  } catch (err) {
    console.warn('[OFFLINE-STORE] Initialization error:', err);
  }
}

/**
 * Fast synchronous check using memory set
 */
export function isTrackAvailableOfflineSync(trackId) {
  if (!trackId) return false;
  return _offlineTrackIdSet.has(Number(trackId));
}

/**
 * Check if a track is available offline (IndexedDB lookup)
 */
export async function isTrackAvailableOffline(trackId) {
  if (!trackId) return false;
  const numId = Number(trackId);
  if (_offlineTrackIdSet.has(numId)) return true;

  try {
    const db = await getDB();
    return new Promise((resolve) => {
      const tx = db.transaction('tracks', 'readonly');
      const req = tx.objectStore('tracks').get(numId);
      req.onsuccess = () => {
        const item = req.result;
        const exists = Boolean(item && item.status === 'complete');
        if (exists) _offlineTrackIdSet.add(numId);
        resolve(exists);
      };
      req.onerror = () => resolve(false);
    });
  } catch {
    return false;
  }
}

/**
 * Download a track for offline playback
 * @param {Object} track
 * @param {Function} [onProgress] - Callback (percent, loadedBytes, totalBytes)
 * @param {Object} [options] - Optional context { playlistId, playlistName, isSingle }
 */
export async function downloadTrack(track, onProgress = null, options = {}) {
  if (!track) throw new Error('No track provided');
  const trackId = Number(track.db_id || track.id);
  if (!Number.isSafeInteger(trackId) || trackId <= 0) throw new Error('Track has no valid database ID');
  if (!navigator.onLine) throw new Error('Cannot download tracks while offline');

  const generation = downloadGeneration;
  const existing = await getOfflineTrack(trackId);
  if (generation !== downloadGeneration) throw new Error('Offline storage was cleared');
  let pending;
  let result;
  try {
    if (existing?.status !== 'complete') {
      pending = pendingDownloads.get(trackId);
      if (!pending) {
        const controller = new AbortController();
        pending = { controller, result: readOfflineAudio(track, trackId, controller, onProgress) };
        pendingDownloads.set(trackId, pending);
      }
      result = await pending.result;
    }
    const db = await getDB();
    if (generation !== downloadGeneration) throw new Error('Offline storage was cleared');
    const tx = db.transaction(['tracks', 'audio'], 'readwrite');
    const finished = transactionDone(tx);
    const tracks = tx.objectStore('tracks');
    const current = tracks.get(trackId);
    let saved;
    let added = false;
    current.onsuccess = () => {
      const available = current.result?.status === 'complete';
      saved = available ? current.result : result?.record;
      if (!saved) {
        tx.abort(); // It was removed between the read and this transaction.
        return;
      }
      const wasStandalone = available && !saved.playlist_ids?.length;
      const playlistId = Number(options.playlistId);
      if (playlistId) {
        saved.playlist_ids = [...new Set([...(saved.playlist_ids || []), playlistId])];
        if (options.playlistName)
          saved.playlist_names = { ...saved.playlist_names, [playlistId]: options.playlistName };
      }
      saved.is_single = Boolean(saved.is_single || wasStandalone || options.isSingle || !playlistId);
      if (!available) {
        tx.objectStore('audio').put({ track_id: trackId, blob: result.audio });
        added = true;
      }
      tracks.put(saved);
    };
    await finished;
    if (generation !== downloadGeneration) throw new Error('Offline storage was cleared');
    _offlineTrackIdSet.add(trackId);
    if (typeof onProgress === 'function') onProgress(100, saved.size_bytes, saved.size_bytes);
    if (added) {
      window.dispatchEvent(
        new CustomEvent('aoede:offline-changed', {
          detail: { type: 'added', trackId, track: saved.metadata }
        })
      );
    }
    return saved;
  } finally {
    if (pending && pendingDownloads.get(trackId) === pending) pendingDownloads.delete(trackId);
  }
}

async function readOfflineAudio(track, trackId, controller, onProgress) {
  let timer;
  function waitForChunk() {
    clearTimeout(timer);
    timer = setTimeout(() => controller.abort(new Error('Audio download stalled. Try again.')), 20000);
  }
  let audio;
  try {
    waitForChunk();
    const response = await fetch(`/api/stream/${trackId}`, { signal: controller.signal });
    if (response.status !== 200 || !response.body) {
      throw new Error(`Could not download the full audio stream (HTTP ${response.status})`);
    }
    const contentType = (response.headers.get('content-type') || 'audio/mpeg').split(';')[0].trim().toLowerCase();
    if (!/^(audio\/|video\/|application\/(octet-stream|ogg)$)/.test(contentType)) {
      throw new Error('The server returned a non-audio response');
    }
    const rawLength = response.headers.get('content-length');
    const encoding = response.headers.get('content-encoding');
    const total = rawLength && (!encoding || encoding === 'identity') ? Number(rawLength) : 0;
    const reader = response.body.getReader();
    const chunks = [];
    let loaded = 0;
    while (true) {
      waitForChunk();
      const { done, value } = await reader.read();
      if (done) break;
      chunks.push(value);
      loaded += value.byteLength;
      if (typeof onProgress === 'function') {
        onProgress(total ? Math.min(99, Math.round((100 * loaded) / total)) : 0, loaded, total);
      }
    }
    if (!loaded || (total && total !== loaded)) throw new Error('The audio stream was incomplete');
    audio = new Blob(chunks, { type: contentType });
  } catch (error) {
    controller.abort(); // Release the network stream even when validation failed before reading it.
    throw error;
  } finally {
    clearTimeout(timer);
  }

  let artwork = null;
  if (track.thumbnail && !track.thumbnail.startsWith('data:')) {
    const thumbnail = new AbortController();
    const abort = () => thumbnail.abort();
    controller.signal.addEventListener('abort', abort, { once: true });
    timer = setTimeout(abort, 5000);
    try {
      const response = await fetch(track.thumbnail, { signal: thumbnail.signal });
      if (response.ok && response.headers.get('content-type')?.startsWith('image/')) artwork = await response.blob();
    } catch {
      // Artwork is optional. A slow image must not make the audio retry.
    } finally {
      clearTimeout(timer);
      controller.signal.removeEventListener('abort', abort);
    }
  }
  return {
    audio,
    record: {
      track_id: trackId,
      metadata: {
        id: trackId,
        db_id: trackId,
        title: track.title || 'Unknown Title',
        artist: track.artist || 'Unknown Artist',
        album: track.album || '',
        duration: Number(track.duration || 0),
        thumbnail: track.thumbnail || '',
        source: 'local',
        is_local: true,
        is_offline: true,
        track_number: track.track_number || null,
        year: track.year || null,
        genre: track.genre || ''
      },
      artwork_blob: artwork,
      downloaded_at: Date.now(),
      last_played_at: null,
      size_bytes: audio.size,
      content_type: audio.type,
      content_length: audio.size,
      app_version: APP_VERSION,
      status: 'complete'
    }
  };
}

/**
 * Get track metadata and record from IndexedDB
 */
export async function getOfflineTrack(trackId) {
  if (!trackId) return null;
  const db = await getDB();
  return new Promise((resolve, reject) => {
    const tx = db.transaction('tracks', 'readonly');
    const req = tx.objectStore('tracks').get(Number(trackId));
    req.onsuccess = () => resolve(req.result || null);
    req.onerror = () => reject(req.error);
  });
}

/**
 * Get audio Blob for offline playback
 */
export async function getOfflineAudioBlob(trackId) {
  if (!trackId) return null;
  const db = await getDB();
  return new Promise((resolve, reject) => {
    const tx = db.transaction('audio', 'readonly');
    const req = tx.objectStore('audio').get(Number(trackId));
    req.onsuccess = () => resolve(req.result ? req.result.blob : null);
    req.onerror = () => reject(req.error);
  });
}

/**
 * List all fully downloaded offline tracks
 */
export async function listOfflineTracks() {
  const db = await getDB();
  return new Promise((resolve, reject) => {
    const tx = db.transaction('tracks', 'readonly');
    const req = tx.objectStore('tracks').getAll();
    req.onsuccess = () => {
      const all = req.result || [];
      const completed = all
        .filter((item) => item && item.status === 'complete')
        .map((item) => ({
          ...item.metadata,
          playlist_ids: item.playlist_ids || [],
          playlist_names: item.playlist_names || {},
          is_single: Boolean(item.is_single || !item.playlist_ids || item.playlist_ids.length === 0),
          offline_record: {
            size_bytes: item.size_bytes,
            downloaded_at: item.downloaded_at,
            last_played_at: item.last_played_at
          }
        }));
      resolve(completed);
    };
    req.onerror = () => reject(req.error);
  });
}

function snapshotRecord(username, key, payload, serverVersion = null) {
  return {
    snapshot_name: JSON.stringify([username, key]),
    payload,
    updated_at: Date.now(),
    server_version: serverVersion
  };
}

const manifestKey = 'offline_playlists_manifest';

/** Save the definition and manifest in one transaction so concurrent collections cannot overwrite each other. */
export async function saveOfflinePlaylist(playlist) {
  const username = window.USER_DATA?.username;
  if (!playlist?.id || !username) return;
  const id = Number(playlist.id);
  const db = await getDB();
  const tx = db.transaction('library_snapshots', 'readwrite');
  const finished = transactionDone(tx);
  const store = tx.objectStore('library_snapshots');
  const current = store.get(JSON.stringify([username, manifestKey]));
  current.onsuccess = () => {
    const manifest = current.result?.payload || [];
    const summary = {
      id,
      kind: playlist.kind || 'playlist',
      name: playlist.name || 'Playlist',
      thumbnail: playlist.thumbnail || '',
      track_count: playlist.tracks?.length ?? playlist.track_count ?? 0,
      downloaded_at: Date.now()
    };
    const index = manifest.findIndex((entry) => Number(entry.id) === id);
    if (index >= 0) manifest[index] = { ...manifest[index], ...summary };
    else manifest.push(summary);
    store.put(snapshotRecord(username, `playlist_${id}`, playlist));
    store.put(snapshotRecord(username, manifestKey, manifest));
  };
  await finished;
  window.dispatchEvent(
    new CustomEvent('aoede:offline-changed', {
      detail: { type: 'playlist-added', playlistId: id }
    })
  );
}

export async function listOfflinePlaylists() {
  return (await getLibrarySnapshot(manifestKey)) || [];
}

/** Drop this association, and only prune audio no other offline collection or single download uses. */
export async function deleteOfflinePlaylist(playlistId, deleteTracks = false) {
  const id = Number(playlistId);
  const username = window.USER_DATA?.username;
  if (!username || !id) return;
  const db = await getDB();
  const tx = db.transaction(['library_snapshots', 'tracks', 'audio'], 'readwrite');
  const finished = transactionDone(tx);
  const snapshots = tx.objectStore('library_snapshots');
  const tracks = tx.objectStore('tracks');
  const removedAudio = [];
  const current = snapshots.get(JSON.stringify([username, manifestKey]));
  current.onsuccess = () => {
    const remaining = (current.result?.payload || []).filter((entry) => Number(entry.id) !== id);
    snapshots.put(snapshotRecord(username, manifestKey, remaining));
    const legacyReferences = new Map();
    function detachTracks() {
      const records = tracks.openCursor();
      records.onsuccess = () => {
        const cursor = records.result;
        if (!cursor) return;
        const track = cursor.value;
        if (track.playlist_ids?.some((playlist) => Number(playlist) === id)) {
          track.playlist_ids = [
            ...new Set([
              ...track.playlist_ids.map(Number).filter((playlist) => playlist !== id),
              ...(legacyReferences.get(track.track_id) || [])
            ])
          ];
          delete track.playlist_names?.[id];
          if (deleteTracks && !track.playlist_ids.length && !track.is_single) {
            cursor.delete();
            tx.objectStore('audio').delete(track.track_id);
            removedAudio.push(track.track_id);
          } else {
            cursor.update(track);
          }
        }
        cursor.continue();
      };
    }
    if (!deleteTracks || !remaining.length) {
      detachTracks();
      return;
    }
    // Older versions skipped registering tracks already saved through another playlist.
    let waiting = remaining.length;
    for (const entry of remaining) {
      const snapshot = snapshots.get(JSON.stringify([username, `playlist_${entry.id}`]));
      snapshot.onsuccess = () => {
        for (const track of snapshot.result?.payload?.tracks || []) {
          const trackId = Number(track.db_id || track.track_id || track.id);
          if (!legacyReferences.has(trackId)) legacyReferences.set(trackId, []);
          legacyReferences.get(trackId).push(Number(entry.id));
        }
        if (--waiting === 0) detachTracks();
      };
    }
  };
  await finished;
  for (const trackId of removedAudio) _offlineTrackIdSet.delete(trackId);
  window.dispatchEvent(
    new CustomEvent('aoede:offline-changed', {
      detail: { type: 'playlist-removed', playlistId: id }
    })
  );
}

/**
 * List all standalone / single tracks that were downloaded individually
 */
export async function listOfflineSingles() {
  const all = await listOfflineTracks();
  return all.filter((t) => t.is_single);
}

/**
 * Delete a track from offline storage
 */
export async function deleteOfflineTrack(trackId) {
  if (!trackId) return false;
  const numId = Number(trackId);
  const db = await getDB();

  await new Promise((resolve, reject) => {
    const tx = db.transaction(['tracks', 'audio'], 'readwrite');
    tx.oncomplete = () => resolve(true);
    tx.onerror = () => reject(tx.error);

    tx.objectStore('tracks').delete(numId);
    tx.objectStore('audio').delete(numId);
  });

  _offlineTrackIdSet.delete(numId);

  window.dispatchEvent(
    new CustomEvent('aoede:offline-changed', {
      detail: { type: 'removed', trackId: numId }
    })
  );

  return true;
}

/**
 * Calculate total offline storage usage and quota estimate
 */
export async function getStorageUsage(tracks = null) {
  if (!tracks) tracks = await listOfflineTracks().catch(() => []);
  const trackCount = tracks.length;
  const bytesUsed = tracks.reduce((bytes, track) => bytes + (Number(track.offline_record?.size_bytes) || 0), 0);

  let quotaBytes = null;
  let usagePercent = null;

  if (typeof navigator !== 'undefined' && navigator.storage?.estimate) {
    try {
      const estimate = await navigator.storage.estimate();
      if (estimate.quota) {
        quotaBytes = estimate.quota;
        if (estimate.usage) {
          usagePercent = Math.min(100, Math.round((estimate.usage / estimate.quota) * 100));
        }
      }
    } catch {
      /* ignore */
    }
  }

  return {
    bytesUsed,
    trackCount,
    quotaBytes,
    usagePercent
  };
}

/**
 * Clear all offline stored data (used on explicit logout or user action)
 */
export async function clearOfflineData() {
  downloadGeneration++;
  for (const { controller } of pendingDownloads.values()) controller.abort();
  pendingDownloads.clear();
  const db = await getDB();
  await new Promise((resolve, reject) => {
    const tx = db.transaction(['tracks', 'audio', 'library_snapshots', 'pending_actions'], 'readwrite');
    tx.oncomplete = () => resolve(true);
    tx.onerror = () => reject(tx.error);

    tx.objectStore('tracks').clear();
    tx.objectStore('audio').clear();
    tx.objectStore('library_snapshots').clear();
    tx.objectStore('pending_actions').clear();
  });

  _offlineTrackIdSet.clear();

  window.dispatchEvent(
    new CustomEvent('aoede:offline-changed', {
      detail: { type: 'cleared' }
    })
  );
}

/**
 * Save a cached snapshot of server metadata (library, favorites, playlists, etc.)
 */
export async function saveLibrarySnapshot(snapshotName, payload, serverVersion = null) {
  const username = window.USER_DATA?.username;
  if (!snapshotName || !username) return;
  try {
    const db = await getDB();
    const record = snapshotRecord(username, snapshotName, payload, serverVersion);
    await new Promise((resolve, reject) => {
      const tx = db.transaction('library_snapshots', 'readwrite');
      const req = tx.objectStore('library_snapshots').put(record);
      req.onsuccess = () => resolve(true);
      req.onerror = () => reject(req.error);
    });
  } catch (err) {
    console.warn('[OFFLINE-STORE] Snapshot save failed for', snapshotName, err);
  }
}

/**
 * Retrieve cached snapshot
 */
export async function getLibrarySnapshot(snapshotName) {
  const username = window.USER_DATA?.username;
  if (!snapshotName || !username) return null;
  try {
    const db = await getDB();
    return new Promise((resolve) => {
      const tx = db.transaction('library_snapshots', 'readonly');
      const req = tx.objectStore('library_snapshots').get(JSON.stringify([username, snapshotName]));
      req.onsuccess = () => resolve(req.result ? req.result.payload : null);
      req.onerror = () => resolve(null);
    });
  } catch {
    return null;
  }
}

/**
 * Queue an offline mutation action for deferred synchronization
 */
export async function queueAction(type, payload) {
  if (!type) return null;
  try {
    const db = await getDB();
    const idempotencyKey =
      typeof crypto !== 'undefined' && crypto.randomUUID
        ? crypto.randomUUID()
        : `act_${Date.now()}_${Math.random().toString(36).slice(2, 9)}`;

    const actionRecord = {
      type,
      username: window.USER_DATA?.username,
      payload,
      created_at: Date.now(),
      attempts: 0,
      last_error: null,
      idempotency_key: idempotencyKey
    };

    return new Promise((resolve, reject) => {
      const tx = db.transaction('pending_actions', 'readwrite');
      const req = tx.objectStore('pending_actions').add(actionRecord);
      req.onsuccess = () => resolve(req.result);
      req.onerror = () => reject(req.error);
    });
  } catch (err) {
    console.warn('[OFFLINE-STORE] Action queueing error:', err);
    return null;
  }
}

/**
 * List all pending deferred actions
 */
export async function getPendingActions() {
  try {
    const db = await getDB();
    return new Promise((resolve) => {
      const tx = db.transaction('pending_actions', 'readonly');
      const req = tx.objectStore('pending_actions').getAll();
      req.onsuccess = () => resolve(req.result || []);
      req.onerror = () => resolve([]);
    });
  } catch {
    return [];
  }
}

/**
 * Remove a completed action
 */
export async function removePendingAction(actionId) {
  try {
    const db = await getDB();
    await new Promise((resolve, reject) => {
      const tx = db.transaction('pending_actions', 'readwrite');
      const req = tx.objectStore('pending_actions').delete(actionId);
      req.onsuccess = () => resolve(true);
      req.onerror = () => reject(req.error);
    });
  } catch (err) {
    console.warn('[OFFLINE-STORE] removePendingAction error:', err);
  }
}

/**
 * Flush pending offline actions when connectivity returns
 */
export async function flushPendingActions() {
  if (!navigator.onLine || _isFlushing || !window.USER_DATA?.username) return;
  _isFlushing = true;
  const send = async (path, options) => {
    const controller = new AbortController();
    const timer = setTimeout(() => controller.abort(), 12000);
    try {
      return await fetch(path, { ...options, signal: controller.signal });
    } finally {
      clearTimeout(timer);
    }
  };
  try {
    const actions = await getPendingActions();
    if (!actions.length) return;

    console.log(`[OFFLINE-STORE] Flushing ${actions.length} pending offline actions...`);

    for (const action of actions) {
      // Legacy actions have no owner; keep them rather than replaying on another account.
      if (action.username !== window.USER_DATA.username) continue;
      try {
        let success = false;

        if (action.type === 'toggle_favorite') {
          const { trackId, liked } = action.payload;
          const res = await send(`/api/favorites/${trackId}`, {
            method: liked ? 'POST' : 'DELETE',
            headers: { 'X-Idempotency-Key': action.idempotency_key }
          });
          success = res.ok || (res.status === 404 && !liked);
        } else if (action.type === 'listen_progress' || action.type === 'track_completed') {
          const res = await send('/api/activity/listen', {
            method: 'POST',
            headers: {
              'Content-Type': 'application/json',
              'X-Idempotency-Key': action.idempotency_key
            },
            body: JSON.stringify(action.payload)
          });
          success = res.ok;
        } else if (action.type === 'create_playlist') {
          const res = await send('/api/playlists', {
            method: 'POST',
            headers: {
              'Content-Type': 'application/json',
              'X-Idempotency-Key': action.idempotency_key
            },
            body: JSON.stringify(action.payload)
          });
          success = res.ok;
        } else if (action.type === 'add_to_playlist') {
          const { playlistId, trackId } = action.payload;
          const res = await send(`/api/playlists/${playlistId}/add`, {
            method: 'POST',
            headers: {
              'Content-Type': 'application/json',
              'X-Idempotency-Key': action.idempotency_key
            },
            body: JSON.stringify({ track_id: trackId })
          });
          success = res.ok;
        } else if (action.type === 'remove_from_playlist') {
          const { playlistId, trackId, itemId } = action.payload;
          const res = await send(
            `/api/playlists/${playlistId}/remove/${trackId}${itemId ? `?item_id=${Number(itemId)}` : ''}`,
            {
              method: 'DELETE',
              headers: { 'X-Idempotency-Key': action.idempotency_key }
            }
          );
          success = res.ok || res.status === 404;
        } else if (action.type === 'edit_playlist') {
          const { playlistId, name } = action.payload;
          const res = await send(`/api/playlists/${playlistId}`, {
            method: 'PUT',
            headers: {
              'Content-Type': 'application/json',
              'X-Idempotency-Key': action.idempotency_key
            },
            body: JSON.stringify({ name })
          });
          success = res.ok;
        } else if (action.type === 'delete_playlist') {
          const { playlistId } = action.payload;
          const res = await send(`/api/playlists/${playlistId}`, {
            method: 'DELETE',
            headers: { 'X-Idempotency-Key': action.idempotency_key }
          });
          success = res.ok || res.status === 404;
        } else {
          // Unknown action type; drop to prevent blocking queue
          success = true;
        }

        if (success) {
          await removePendingAction(action.action_id);
        } else {
          break; // Keep failed actions and their order, including expired sessions.
        }
      } catch (err) {
        console.warn('[OFFLINE-STORE] Failed to sync action:', action, err);
        break; // Pause syncing until network stabilizes
      }
    }
  } finally {
    _isFlushing = false;
  }
}

/**
 * Report readiness of offline features in this browser/device
 */
export async function checkOfflineReadiness() {
  const hasIndexedDB =
    typeof window !== 'undefined'
      ? Boolean(window.indexedDB)
      : typeof globalThis !== 'undefined'
        ? Boolean(globalThis.indexedDB)
        : false;
  const hasServiceWorker = typeof navigator !== 'undefined' && 'serviceWorker' in navigator;
  const hasBlobPlayback = typeof URL !== 'undefined' && typeof URL.createObjectURL === 'function';
  const hasStorageEstimate = typeof navigator !== 'undefined' && typeof navigator.storage?.estimate === 'function';

  let storageInfo = { bytesUsed: 0, trackCount: 0 };
  if (hasIndexedDB) {
    storageInfo = await getStorageUsage();
  }

  return {
    supported: hasIndexedDB && hasBlobPlayback,
    hasIndexedDB,
    hasServiceWorker,
    hasBlobPlayback,
    hasStorageEstimate,
    storageInfo
  };
}
