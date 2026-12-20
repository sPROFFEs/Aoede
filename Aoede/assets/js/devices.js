import * as state from './modules/state.js';
import * as player from './modules/player.js';
import * as store from './modules/offline_store.js';

const username = window.USER_DATA?.username;
const key = (feature) => JSON.stringify(['aoede', username, feature]);
const enabled = (feature) => username && localStorage.getItem(key(feature)) === '1';
const device =
  crypto.randomUUID?.() ||
  'xxxxxxxx-xxxx-4xxx-8xxx-xxxxxxxxxxxx'.replace(/x/g, () =>
    (crypto.getRandomValues(new Uint8Array(1))[0] % 16).toString(16)
  );
let polling = false;
let syncing = false;

function render(status, devices) {
  status.replaceChildren();
  if (!devices.length) status.textContent = 'Open Aoede on another enabled device on this account.';
  for (const peer of devices) {
    const title = document.createElement('p');
    title.textContent = peer.name + ' · ' + peer.title + (peer.playing ? ' · Playing' : '');
    status.append(title);
    for (const [label, action] of [
      ['Play here', 'take'],
      ['Play', 'play'],
      ['Pause', 'pause'],
      ['Previous', 'previoustrack'],
      ['Next', 'nexttrack']
    ]) {
      const button = document.createElement('button');
      button.type = 'button';
      button.className = 'btn-secondary';
      button.textContent = label;
      button.disabled = !peer.track;
      button.onclick = () => exchange(status, { target: peer.device, expected: peer.track, action });
      status.append(button);
    }
  }
}

async function exchange(status, command = {}) {
  if (!enabled('connect') || player.isPartyPlaybackActive()) {
    if (status) status.textContent = 'Enable Connect and leave any party first.';
    return;
  }
  if (status) status.textContent = 'Connecting…';
  const audio = state.audio;
  const controller = new AbortController();
  const timer = setTimeout(() => controller.abort(), 8000);
  try {
    const res = await fetch('/api/playback/devices', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      signal: controller.signal,
      body: JSON.stringify({
        device,
        platform: 'Web',
        track: Number(state.currentTrack?.db_id) || 0,
        position: Math.max(0, Math.floor(audio.currentTime * 1000) || 0),
        playing: !audio.paused,
        ...command
      })
    });
    if (!res.ok) throw new Error();
    const data = await res.json();
    if (!enabled('connect') || player.isPartyPlaybackActive()) return;
    if (status) render(status, data.devices);
    if (data.command === 'pause') audio.pause();
    if (data.command === 'play' && state.currentTrack) await audio.play();
    if (data.command === 'nexttrack') await player.playNext();
    if (data.command === 'previoustrack') player.playPrev(true);
    if (data.track && command.action === 'take' && player.allowPrivatePlayback()) {
      state.setUserQueue([]);
      state.setContextQueue([data.track]);
      state.setOriginalContextQueue([data.track]);
      state.setContextIndex(0);
      await player.playTrack(data.track);
      if (state.currentTrack !== data.track || audio.paused) throw new Error();
      audio.currentTime = data.position / 1000;
      if (data.playing) await exchange(status, { ...command, action: 'pause' });
    }
  } catch {
    if (status) status.textContent = 'Playback unavailable. Check your devices and refresh.';
  } finally {
    clearTimeout(timer);
  }
}

async function refreshSaved() {
  const allowed = () =>
    enabled('smartOffline') &&
    navigator.onLine &&
    !navigator.connection?.saveData &&
    navigator.connection?.type !== 'cellular';
  if (!allowed() || syncing || Date.now() - Number(localStorage.getItem(key('checked'))) < 1800000) return;
  syncing = true;
  try {
    if ((await store.getPendingActions()).length) return;
    localStorage.setItem(key('checked'), String(Date.now()));
    for (const { id } of await store.listOfflinePlaylists()) {
      if (!allowed()) break;
      if (!Number.isSafeInteger(id) || id < 1) continue;
      const before = await store.getLibrarySnapshot('playlist_' + id);
      if (!before) continue;
      const known = new Set(before.tracks?.map((t) => t.db_id));
      const response = await fetch('/api/playlists/' + id, {
        cache: 'no-store',
        signal: window.AbortSignal.timeout(15000)
      });
      if (!response.ok) continue;
      const playlist = await response.json();
      const tracks = playlist.tracks
        .filter((t) => !t.fed_instance_id && t.source !== 'federation' && !t.is_radio)
        .map((t) => ({ ...t, db_id: t.track_id || t.db_id || t.id, is_local: true }))
        .filter((t) => t.db_id);
      for (const track of tracks) {
        if (!allowed()) return;
        if (!(await store.isTrackAvailableOffline(track.db_id)) || !known.has(track.db_id)) {
          if (!(await store.getLibrarySnapshot('playlist_' + id))) break;
          await store.downloadTrack(track, null, { playlistId: id, playlistName: playlist.name, isSingle: false });
        }
      }
      if (allowed() && !(await store.getPendingActions()).length && (await store.getLibrarySnapshot('playlist_' + id)))
        await store.saveOfflinePlaylist({ ...playlist, id, tracks });
    }
  } catch {
    localStorage.removeItem(key('checked'));
  } finally {
    syncing = false;
  }
}

function setup() {
  for (const name of ['connect', 'smartOffline']) {
    const input = document.getElementById('aoede-' + name);
    if (!input) continue;
    input.checked = enabled(name);
    input.onchange = () => {
      localStorage.setItem(key(name), input.checked ? '1' : '0');
      if (name === 'smartOffline' && input.checked) {
        localStorage.removeItem(key('checked'));
        void refreshSaved();
      }
    };
  }
  const button = document.getElementById('aoede-peers');
  if (button) button.onclick = () => exchange(document.getElementById('aoede-peer-list'));
}
if (username) {
  setup();
  window.initDeviceSettings = setup;
  setInterval(async () => {
    if (polling || !navigator.onLine || !enabled('connect') || (document.hidden && state.audio.paused)) return;
    polling = true;
    try {
      await exchange();
    } finally {
      polling = false;
    }
  }, 5000);
  setTimeout(refreshSaved, 8000);
  setInterval(refreshSaved, 1800000);
  window.addEventListener('online', refreshSaved);
}
