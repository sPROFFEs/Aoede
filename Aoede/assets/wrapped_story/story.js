/* global window, document, fetch, Audio, MediaMetadata, navigator */

(function () {
  const state = {
    year: Number(window.WRAPPED_STORY?.year || new Date().getFullYear()),
    username: window.WRAPPED_STORY?.username || '',
    slides: [],
    index: 0,
    paused: false,
    userPaused: false,
    closed: false,
    timers: new Map(),
    bgFadeTimer: null,
    intervalMs: 10000,
    campaign: null,
    draw: null,
    frame: 0,
    frameTime: 0,
    offset: 0,
    density: 0,
    shareInfo: null,
    currentAudio: null,
    preloadedAudios: new Map(),
    preview: null,
    activePreviewToken: 0,
    finishIntro: null,
    introVisible: false,
    introAudio: new Audio('/assets/wrapped_story/audio/light-transition.mp3'),
    backgroundAudio: new Audio('/assets/wrapped_story/audio/wrapped-background.mp3'),
    loudness: {
      context: null,
      compressor: null,
      analyser: null,
      gain: null,
      data: null,
      sourceByAudio: new WeakMap(),
      timer: null,
      targetDb: -20,
      currentGain: 1,
      enabled: false
    },
    keydownHandler: null
  };
  const maxReasonableMinutes = 365 * 24 * 60;
  const repeatTrackMs = 10000;
  const PREVIEW_BASE_VOLUME_TOP = 0.27;
  const PREVIEW_BASE_VOLUME_REPEAT = 0.24;
  const BACKGROUND_VOLUME_NORMAL = 0.12;
  const BACKGROUND_VOLUME_DUCK = 0.045;

  const root = document.getElementById('story-root');
  const bg = document.getElementById('story-bg');
  const stage = document.getElementById('story-stage');
  const progress = document.getElementById('story-progress');
  const prev = document.getElementById('story-prev');
  const next = document.getElementById('story-next');
  const pause = document.getElementById('story-pause');
  const close = document.getElementById('story-close');
  const resumeTop = document.getElementById('story-resume-top');

  state.backgroundAudio.loop = true;
  state.backgroundAudio.volume = 0;
  state.introAudio.volume = 0.54;

  function esc(value) {
    return String(value ?? '')
      .replaceAll('&', '&amp;')
      .replaceAll('<', '&lt;')
      .replaceAll('>', '&gt;')
      .replaceAll('"', '&quot;')
      .replaceAll("'", '&#039;');
  }

  function number(value) {
    const parsed = Number(value || 0);
    if (!Number.isFinite(parsed) || parsed < 0) return '0';
    return parsed.toLocaleString();
  }

  function durationUnit(value, singular, plural) {
    const formatted = Number.isInteger(value)
      ? value.toLocaleString()
      : value.toLocaleString(undefined, { maximumFractionDigits: 1 });
    return {
      value: formatted,
      unit: value === 1 ? singular : plural,
      label: `${formatted} ${value === 1 ? singular : plural}`
    };
  }

  function listeningDuration(minutes) {
    const parsed = Number(minutes || 0);
    if (!Number.isFinite(parsed) || parsed <= 0) return durationUnit(0, 'second', 'seconds');

    const seconds = parsed * 60;
    if (seconds < 60) return durationUnit(Math.round(seconds), 'second', 'seconds');
    if (parsed < 60) return durationUnit(Math.round(parsed), 'minute', 'minutes');

    const hours = parsed / 60;
    if (hours < 24) return durationUnit(Number(hours.toFixed(hours >= 10 ? 0 : 1)), 'hour', 'hours');

    const days = hours / 24;
    if (days < 365) return durationUnit(Number(days.toFixed(days >= 10 ? 0 : 1)), 'day', 'days');

    const years = days / 365;
    return durationUnit(Number(years.toFixed(years >= 10 ? 0 : 1)), 'year', 'years');
  }

  function validMinutes(value) {
    const parsed = Number(value || 0);
    return Number.isFinite(parsed) && parsed > 0 && parsed <= maxReasonableMinutes;
  }

  function validCount(value) {
    const parsed = Number(value || 0);
    return Number.isFinite(parsed) && parsed > 0 && parsed < 1000000;
  }

  function safeMinutes(value) {
    return validMinutes(value) ? Number(value) : 0;
  }

  function safeStreamCount(value) {
    return validCount(value) ? Number(value) : 0;
  }

  function hasPlayableTrack(track) {
    return Boolean(track?.db_id || track?.id);
  }

  function avatarUrl(username) {
    return `/user/avatar/${encodeURIComponent(username || '?')}`;
  }

  function trackCover(track) {
    const id = Number(track?.db_id || track?.id);
    return id ? `/api/cover/${encodeURIComponent(id)}` : '/static/img/default_cover.png';
  }

  function trackStream(track) {
    const id = Number(track?.db_id || track?.id);
    return id ? `/api/stream/${encodeURIComponent(id)}` : '';
  }

  function initials(value) {
    return String(value || '?')
      .trim()
      .slice(0, 2)
      .toUpperCase();
  }

  function artistBadge(artistName, imageUrl) {
    const safeImage = String(imageUrl || '').trim();
    if (safeImage) {
      return `<img class="story-artist-mark" src="${esc(safeImage)}" alt="${esc(artistName || 'Artist')}">`;
    }
    return `<span class="story-artist-mark">${esc(initials(artistName))}</span>`;
  }

  function icon(name) {
    const icons = {
      prev: '<svg viewBox="0 0 24 24" aria-hidden="true"><path d="M15 18 9 12l6-6"></path></svg>',
      next: '<svg viewBox="0 0 24 24" aria-hidden="true"><path d="m9 18 6-6-6-6"></path></svg>',
      pause: '<svg viewBox="0 0 24 24" aria-hidden="true"><path d="M8 5v14"></path><path d="M16 5v14"></path></svg>',
      play: '<svg viewBox="0 0 24 24" aria-hidden="true"><path d="M8 5v14l11-7z"></path></svg>'
    };
    return icons[name] || '';
  }

  function updateWrappedMediaSession() {
    if (!('mediaSession' in navigator)) return;
    try {
      navigator.mediaSession.playbackState = state.paused ? 'paused' : 'playing';
    } catch {
      /* Optional WebView API. */
    }
  }

  function setupWrappedMediaSession() {
    if (!('mediaSession' in navigator)) return;
    const metadata = {
      title: `Aoede Wrapped ${state.year}`,
      artist: state.username || 'Aoede',
      album: 'Wrapped'
    };
    try {
      navigator.mediaSession.metadata = typeof MediaMetadata === 'function' ? new MediaMetadata(metadata) : metadata;
    } catch {
      /* Unsupported native metadata must not prevent story navigation. */
    }
    ['play', 'pause'].forEach((action) => {
      try {
        navigator.mediaSession.setActionHandler(action, () => {
          setStoryPaused(action === 'pause');
        });
      } catch {
        /* Some WebViews expose only part of MediaSession. */
      }
    });
    ['previoustrack', 'nexttrack', 'seekbackward', 'seekforward', 'seekto'].forEach((action) => {
      try {
        navigator.mediaSession.setActionHandler(action, null);
      } catch {
        // Some browsers expose only a subset of MediaSession actions.
      }
    });
    updateWrappedMediaSession();
  }

  function fadeAudio(audio, targetVolume, duration = 900) {
    window.clearInterval(state.bgFadeTimer);
    const startVolume = Number(audio.volume || 0);
    const startedAt = window.performance.now();
    state.bgFadeTimer = window.setInterval(() => {
      const pct = Math.min(1, (window.performance.now() - startedAt) / duration);
      audio.volume = Math.max(0, Math.min(1, startVolume + (targetVolume - startVolume) * pct));
      if (pct >= 1) window.clearInterval(state.bgFadeTimer);
    }, 50);
  }

  function startBackgroundAudio() {
    if (state.paused || state.closed || state.introVisible) return;
    state.backgroundAudio
      .play()
      .then(() => {
        if (state.paused || state.closed) state.backgroundAudio.pause();
        else
          fadeAudio(
            state.backgroundAudio,
            state.preview && !state.preview.finished ? BACKGROUND_VOLUME_DUCK : BACKGROUND_VOLUME_NORMAL,
            1200
          );
      })
      .catch(showSoundPrompt);
  }

  function stopPreviewLoudnessNormalization() {
    const loudness = state.loudness;
    window.clearInterval(loudness.timer);
    loudness.timer = null;
    if (loudness.gain && loudness.context) {
      try {
        loudness.gain.gain.setTargetAtTime(1, loudness.context.currentTime, 0.06);
      } catch {
        loudness.gain.gain.value = 1;
      }
    }
    loudness.currentGain = 1;
  }

  function ensurePreviewLoudnessNodes(audio) {
    const loudness = state.loudness;
    if (!window.AudioContext && !window.webkitAudioContext) return false;

    if (!loudness.context) {
      const Ctx = window.AudioContext || window.webkitAudioContext;
      loudness.context = new Ctx();
      loudness.compressor = loudness.context.createDynamicsCompressor();
      loudness.compressor.threshold.value = -24;
      loudness.compressor.knee.value = 18;
      loudness.compressor.ratio.value = 3;
      loudness.compressor.attack.value = 0.003;
      loudness.compressor.release.value = 0.2;
      loudness.analyser = loudness.context.createAnalyser();
      loudness.analyser.fftSize = 2048;
      loudness.data = new Float32Array(loudness.analyser.fftSize);
      loudness.gain = loudness.context.createGain();
      loudness.gain.gain.value = 1;
      loudness.compressor.connect(loudness.analyser);
      loudness.analyser.connect(loudness.gain);
      loudness.gain.connect(loudness.context.destination);
    }

    if (!loudness.sourceByAudio.has(audio)) {
      try {
        const source = loudness.context.createMediaElementSource(audio);
        source.connect(loudness.compressor);
        loudness.sourceByAudio.set(audio, source);
      } catch {
        return false;
      }
    }
    loudness.enabled = true;
    if (loudness.context.state === 'suspended') {
      loudness.context.resume().catch(() => {});
    }
    return true;
  }

  function startPreviewLoudnessNormalization(audio) {
    if (!ensurePreviewLoudnessNodes(audio)) return;
    const loudness = state.loudness;
    stopPreviewLoudnessNormalization();
    loudness.currentGain = 1;
    loudness.timer = window.setInterval(() => {
      if (state.currentAudio !== audio || audio.paused) return;
      loudness.analyser.getFloatTimeDomainData(loudness.data);
      let sumSquares = 0;
      for (let i = 0; i < loudness.data.length; i += 1) {
        const sample = loudness.data[i];
        sumSquares += sample * sample;
      }
      const rms = Math.sqrt(sumSquares / loudness.data.length);
      const db = 20 * Math.log10(Math.max(rms, 1e-8));
      let desiredGain = Math.pow(10, (loudness.targetDb - db) / 20);
      desiredGain = Math.min(2.1, Math.max(0.45, desiredGain));
      loudness.currentGain = loudness.currentGain + (desiredGain - loudness.currentGain) * 0.16;
      try {
        loudness.gain.gain.setTargetAtTime(loudness.currentGain, loudness.context.currentTime, 0.07);
      } catch {
        loudness.gain.gain.value = loudness.currentGain;
      }
    }, 130);
  }

  // One clock for slide, preview and repeat slots: pauses preserve their remaining time.
  function clearTimer(name) {
    window.clearTimeout(state.timers.get(name)?.id);
    state.timers.delete(name);
  }

  function armTimer(name, timer) {
    timer.startedAt = window.performance.now();
    timer.id = window.setTimeout(() => {
      state.timers.delete(name);
      if (!state.closed) timer.callback();
    }, timer.remaining);
  }

  function setTimer(name, callback, remaining) {
    clearTimer(name);
    const timer = { callback, remaining, startedAt: 0, id: null };
    state.timers.set(name, timer);
    if (!state.paused && !state.closed) armTimer(name, timer);
  }

  function showSoundPrompt() {
    if (state.closed || document.getElementById('story-sound-enable')) return;
    const button = document.createElement('button');
    button.id = 'story-sound-enable';
    button.className = 'story-sound-enable';
    button.type = 'button';
    button.textContent = 'Enable sound';
    button.addEventListener(
      'click',
      () => {
        button.remove();
        setStoryPaused(false);
        resumePreview();
        startBackgroundAudio();
      },
      { once: true }
    );
    root.appendChild(button);
  }

  function reducedMotion() {
    return (
      window.matchMedia('(prefers-reduced-motion: reduce)').matches ||
      document.documentElement.dataset.nativeEffects === 'reduced'
    );
  }

  function renderIntro() {
    if (reducedMotion()) return Promise.resolve();
    return new Promise((resolve) => {
      const intro = document.createElement('div');
      intro.className = 'story-intro';
      intro.innerHTML = `<div class="story-intro-orbit" aria-hidden="true"><i></i><i></i><i></i></div>
        <div class="story-intro-identity"><span class="story-intro-eyebrow">Your year in sound</span>
        <div class="story-intro-word" aria-label="Aoede">${'AOEDE'
          .split('')
          .map((letter, index) => `<span aria-hidden="true" style="--letter:${index}">${letter}</span>`)
          .join('')}</div>
        <div class="story-intro-edition">WRAPPED <strong>${state.year}</strong></div></div>
        <button class="story-link story-intro-skip" type="button">Skip intro</button>`;
      state.introVisible = true;
      const finish = () => {
        clearTimer('intro');
        clearTimer('intro-exit');
        intro.remove();
        state.introVisible = false;
        state.finishIntro = null;
        state.introAudio.pause();
        resolve();
      };
      state.finishIntro = finish;
      intro.querySelector('button').addEventListener('click', finish);
      root.appendChild(intro);
      if (!state.paused) state.introAudio.play().catch(() => {});
      setTimer(
        'intro',
        () => {
          intro.classList.add('is-leaving');
          setTimer('intro-exit', finish, 300);
        },
        (state.campaign?.introMs || 2400) - 300
      );
    });
  }

  const graphics = window.AoedeWrappedGraphics;

  function createBackdrop() {
    state.draw = graphics?.mountBackdrop(bg);
    root.classList.toggle('is-reduced-motion', reducedMotion());
  }

  function setSlideTheme() {
    root.dataset.slide = String(state.index);
    const palette = state.campaign?.scenes[state.index];
    if (!palette) return;
    root.style.setProperty('--surface', palette.surface);
    root.style.setProperty('--accent', palette.accent);
    root.style.setProperty('--ink', palette.ink);
    state.draw?.(palette, 0, state.density);
  }

  function elapsedOnSlide() {
    const timer = state.timers.get('slide');
    if (!timer) return state.frameTime;
    const remaining = timer.remaining - (state.paused ? 0 : window.performance.now() - timer.startedAt);
    return Math.max(0, Math.min(slideDuration(), slideDuration() - remaining));
  }

  function animateScene(article, slide) {
    if (!window.requestAnimationFrame || !graphics) return;
    const palette = state.campaign?.scenes[state.index];
    const fill = progress.querySelector('.active .story-progress-fill');
    const counter = article.querySelector('[data-minute-counter]');
    const topCount = article.querySelector('[data-play-counter]');
    const motion = reducedMotion();
    const bars = article.querySelector('.story-race-rows');
    const markers = article.querySelectorAll('.story-race-months i');
    const monthLabel = article.querySelector('.story-race-month');
    const model = slide.race;
    let month = -1;
    let previousRanks = new Map();
    let count = -1;
    let plays = -1;
    const format = new Intl.NumberFormat(undefined, { maximumFractionDigits: 0 });

    const tick = () => {
      if (state.closed || !article.isConnected) return;
      const elapsed = elapsedOnSlide();
      state.frameTime = elapsed;
      if (fill) fill.style.transform = `scaleX(${elapsed / slideDuration(slide)})`;
      if (palette) state.draw?.(palette, motion ? 0.6 : elapsed / 1000, state.density);
      if (counter) {
        const value = Math.round(slide.minutes * (motion ? 1 : graphics.ease(elapsed / 1900)));
        if (count !== value) {
          counter.textContent = format.format(value);
          count = value;
        }
      }
      if (topCount) {
        const value = Math.round(slide.plays * (motion ? 1 : graphics.ease((elapsed - 300) / 1800)));
        if (plays !== value) {
          topCount.textContent = format.format(value);
          plays = value;
        }
      }
      if (model && bars) {
        const step = Math.floor(Math.max(12000, slideDuration(slide) - 2600) / 12);
        const position = Math.min(12, Math.floor(elapsed / step));
        if (position !== month) {
          const frame = graphics.raceFrame(model, elapsed, slideDuration(slide));
          month = frame.index;
          monthLabel.textContent = frame.label;
          markers.forEach((marker, index) => marker.classList.toggle('current', index === month));
          const nextRanks = new Map();
          bars.innerHTML = frame.rows
            .map((artist, i) => {
              const width = frame.finale
                ? 100
                : Math.min(100, Math.max(0, ((Number(artist.played_seconds) || 0) * 100) / frame.peak));
              const last = previousRanks.get(artist.artist);
              nextRanks.set(artist.artist, { width, index: i });
              return `<div class="story-race-row" style="--race-width:${width}%;--race-before:${last?.width ?? 0}%;--race-shift:${last ? (last.index - i) * 40 : 14}px;--item-index:${i}"><i></i>
                <span>${i + 1}</span>${artistBadge(artist.artist, artist.artist_image)}<strong>${esc(artist.artist)}</strong>
                <em>${number(artist.stream_count)} plays</em></div>`;
            })
            .join('');
          previousRanks = nextRanks;
        }
      }
      const preview = state.preview;
      const previewTimer = state.timers.get('preview');
      if (preview && previewTimer && !preview.finished) {
        const remaining =
          previewTimer.remaining - (state.paused ? 0 : window.performance.now() - previewTimer.startedAt);
        const attack = state.campaign?.attackMs || 260;
        const release = state.campaign?.releaseMs || 420;
        const gain = Math.max(0, Math.min(1, (preview.durationMs - remaining) / attack, remaining / release));
        preview.audio.volume = preview.volume * gain;
      }
      if (!state.paused) state.frame = window.requestAnimationFrame(tick);
    };
    state.continueFrame = tick;
    tick();
  }

  async function fetchJson(url) {
    try {
      const res = await fetch(url, { credentials: 'same-origin' });
      return res.ok ? await res.json() : null;
    } catch {
      return null;
    }
  }

  function listItems(items, mapper, className = '') {
    if (!items.length) return '<p class="story-copy">No data yet.</p>';
    return `<ol class="story-list ${className}">${items.map(mapper).join('')}</ol>`;
  }

  function trackRow(track, index) {
    return `<li class="story-list-with-art">
      <span class="story-rank">#${index + 1}</span>
      <img class="story-thumb" src="${trackCover(track)}" alt="">
      <strong>${esc(track.title)}</strong>
      <em>${number(track.stream_count)} plays</em>
    </li>`;
  }

  function repeatPreview(track) {
    if (!track) return '';
    return `<div class="story-repeat-now" id="story-repeat-now" aria-live="polite">
      <img src="${trackCover(track)}" alt="">
      <div>
        <span>Now previewing</span>
        <strong>${esc(track.title)}</strong>
        <em>${esc(track.artist || 'Unknown Artist')}</em>
      </div>
    </div>`;
  }

  function userRow(item, index, value) {
    return `<li class="story-list-with-avatar">
      <span class="story-rank">#${index + 1}</span>
      <img class="story-avatar" src="${avatarUrl(item.username)}" alt="">
      <strong>${esc(item.username || 'Unknown')}</strong>
      <em>${esc(value)}</em>
    </li>`;
  }

  function buildSlides(wrapped, party) {
    const topSongs = wrapped.top_songs_playlist?.tracks || [];
    const topArtists = wrapped.top_artists || [];
    const topSong = topSongs[0];
    const topArtist = topArtists[0];
    const sprint = wrapped.top_artist_sprint || [];
    const partyMinutes = party?.most_minutes_listened || [];
    const repeaters = party?.biggest_repeaters || [];
    const listenedMinutes = safeMinutes(wrapped.minutes_listened);
    const personalDuration = listeningDuration(listenedMinutes);
    const trackedListens = safeStreamCount(wrapped.qualified_event_count ?? wrapped.event_count);
    const topPlayableSongs = topSongs.filter((track) => hasPlayableTrack(track)).slice(0, 100);
    const repeatPlayable = topPlayableSongs.slice(0, 5);
    const validPartyMinutes = partyMinutes.filter((item) => validMinutes(item.minutes_listened)).slice(0, 5);
    const validRepeaters = repeaters.filter((item) => validCount(item.stream_count)).slice(0, 5);
    const hasTopSong = hasPlayableTrack(topSong) && validCount(topSong?.stream_count);
    const hasTopArtist = topArtist && validCount(topArtist.stream_count);
    state.density = Math.min(1, Math.log1p(listenedMinutes) / Math.log(525601));
    state.shareInfo = {
      year: wrapped.year,
      username: state.username,
      listened: personalDuration.label,
      plays: number(trackedListens),
      artists: topArtists.slice(0, 5).map((artist) => artist.artist),
      songs: topPlayableSongs.slice(0, 5).map((track) => track.title)
    };
    const list = (values) =>
      listItems(values, (value, i) => `<li><span>${i + 1}</span><strong>${esc(value)}</strong></li>`);
    const saveButton = `<button class="story-action" type="button" id="story-save-playlist" ${topPlayableSongs.length ? '' : 'disabled'}>Save Top Songs</button>`;
    const podium = (items) =>
      items[0]
        ? `<div class="story-podium">${[1, 0, 2]
            .map((rank) => {
              const person = items[rank];
              return person
                ? `<div class="story-podium-step rank-${rank + 1}" style="--item-index:${rank}">
          <img src="${avatarUrl(person.username)}" alt="">
          <strong><span>${rank + 1}</span> ${esc(person.username)}</strong>
        </div>`
                : '';
            })
            .join('')}</div>`
        : '';

    return [
      {
        kicker: `Aoede Wrapped ${wrapped.year}`,
        title: `<img class="story-brand" src="/assets/android-chrome-192x192.png" alt="Aoede"><span class="story-year">${esc(wrapped.year)}</span>`,
        html: `<p class="story-edition">${esc(state.campaign?.name || 'The shape of your sound')}</p>
          <div class="story-user-intro"><img src="${avatarUrl(state.username)}" alt="">${esc(state.username || 'Your year')}</div>`,
        className: 'story-slide-intro'
      },
      {
        kicker: 'Time listened',
        title: `<span class="story-big-number" data-minute-counter aria-label="${esc(personalDuration.label)}">${number(Math.round(listenedMinutes))}</span><span class="story-unit">Minutes listened</span>`,
        copy:
          listenedMinutes > 0
            ? `${number(trackedListens)} tracked listens · Equivalent to ${personalDuration.label} with music.`
            : 'Start listening to unlock this story.',
        minutes: listenedMinutes,
        className: 'story-slide-time'
      },
      {
        kicker: 'Your top song',
        title: hasTopSong
          ? `<span class="story-feature-track"><img src="${trackCover(topSong)}" alt=""><span>${esc(topSong.title)}</span></span>`
          : 'No top song yet',
        copy: hasTopSong
          ? `${topSong.artist || 'Unknown Artist'}`
          : 'Play more tracks and this slide will unlock with your #1.',
        html: hasTopSong
          ? `<p class="story-play-total"><strong data-play-counter>${number(topSong.stream_count)}</strong> plays</p>`
          : '',
        plays: safeStreamCount(topSong?.stream_count),
        className: 'story-slide-feature',
        audioSrc: hasTopSong ? trackStream(topSong) : '',
        audioDuration: hasTopSong ? Number(topSong?.duration || 0) : 0
      },
      {
        kicker: 'Top songs',
        title: 'On repeat',
        html:
          repeatPlayable.length > 0
            ? `${repeatPreview(repeatPlayable.at(-1))}${listItems(repeatPlayable, trackRow, 'story-list-media story-repeat-list')}${saveButton}`
            : '<p class="story-copy">No repeat list yet. Keep listening to unlock your top replayed tracks.</p>',
        className: 'story-slide-list story-slide-repeat',
        repeatTracks: repeatPlayable,
        reversePreviews: true,
        durationMs: Math.max(state.intervalMs, repeatPlayable.length * (state.campaign?.previewMs || repeatTrackMs))
      },
      {
        kicker: 'Top artists',
        title: esc(hasTopArtist ? topArtist.artist : 'No top artists yet'),
        html:
          `<div class="story-collage">${topArtists
            .slice(0, 5)
            .map(
              (artist, i) => `<div style="--item-index:${i}">${artistBadge(artist.artist, artist.artist_image)}</div>`
            )
            .join('')}</div>` +
          listItems(topArtists.filter((artist) => validCount(artist.stream_count)).slice(0, 5), (artist, index) => {
            return `<li class="story-list-with-art">
            <span class="story-rank">#${index + 1}</span>
            ${artistBadge(artist.artist, artist.artist_image)}
            <strong>${esc(artist.artist)}</strong>
            <em>${number(artist.stream_count)} plays</em>
          </li>`;
          }),
        className: 'story-slide-list story-slide-artists'
      },
      {
        kicker: 'Top artist sprint',
        title: 'Artist race',
        html:
          '<div class="story-race-month" aria-live="polite"></div><div class="story-race-months">' +
          (graphics?.months || []).map((month, i) => `<i title="${esc(month)}">${i + 1}</i>`).join('') +
          '</div><div class="story-race-rows"></div>',
        race: graphics?.raceModel(sprint, hasTopArtist ? topArtist : null),
        className: 'story-slide-list story-slide-sprint'
      },
      {
        kicker: 'Wrapped Party',
        title: 'Most listening time',
        html:
          validPartyMinutes.length > 0
            ? podium(validPartyMinutes) +
              listItems(validPartyMinutes, (item, index) => {
                return userRow(item, index, listeningDuration(item.minutes_listened).label);
              })
            : '<p class="story-copy">No party ranking yet. Ask everyone to listen more and come back later.</p>',
        className: 'story-slide-list story-slide-party'
      },
      {
        kicker: 'Wrapped Party',
        title: 'Biggest repeaters',
        copy: 'Users whose #1 song got the most repeated plays.',
        html:
          validRepeaters.length > 0
            ? podium(validRepeaters) +
              listItems(validRepeaters, (item, index) => {
                return userRow(item, index, `${number(item.stream_count)} plays`);
              })
            : '<p class="story-copy">No repeater ranking yet. Replays will appear here once data is stable.</p>',
        className: 'story-slide-list story-slide-party'
      },
      {
        kicker: wrapped.artist_clip?.title || 'A message from Aoede',
        title: 'For the record',
        copy: wrapped.artist_clip?.message || 'Thank you for listening with Aoede.',
        className: 'story-slide-message'
      },
      {
        kicker: 'Summary',
        title: `${esc(state.username || 'Your year')} <span> / ${esc(wrapped.year)}</span>`,
        html: `<div class="story-totals"><div><strong>${esc(personalDuration.label)}</strong><span>Listened</span></div>
          <div><strong>${number(trackedListens)}</strong><span>Tracked listens</span></div></div>
          <div class="story-summary-ranks"><section><h2>Top artists</h2>${list(state.shareInfo.artists)}</section>
            <section><h2>Top songs</h2>${list(state.shareInfo.songs)}</section></div>
          <div class="story-actions">${saveButton}<a class="story-action secondary" id="story-open-summary" href="/wrapped/${state.year}">Summary</a>
            <button type="button" class="story-action secondary" id="story-share-portrait">Portrait PNG</button>
            <button type="button" class="story-action secondary" id="story-share-square">Square PNG</button>
            <p class="story-share-status" id="story-share-status" role="status"></p></div>`,
        className: 'story-slide-summary'
      }
    ];
  }

  function slideDuration(slide = state.slides[state.index]) {
    return Number(slide?.durationMs || state.campaign?.scenes[state.index]?.ms || state.intervalMs);
  }

  function renderProgress(slide) {
    root.style.setProperty('--story-interval', `${slideDuration(slide)}ms`);
    progress.innerHTML = state.slides
      .map((_, index) => {
        const cls = index < state.index ? 'done' : index === state.index ? 'active' : '';
        return `<div class="story-progress-segment ${cls}"><div class="story-progress-fill"></div></div>`;
      })
      .join('');
  }

  function renderSlide(direction = 1) {
    const slide = state.slides[state.index];
    if (!slide || state.closed) return;
    stopAudio();
    window.cancelAnimationFrame?.(state.frame);
    state.frameTime = state.offset;
    renderProgress(slide);
    const article = document.createElement('article');
    article.className = `story-slide ${slide.className || ''} ${direction < 0 ? 'slide-enter-left' : 'slide-enter-right'}`;
    if (state.paused) article.classList.add('is-static');
    article.dataset.slide = String(state.index);
    article.addEventListener(
      'error',
      (event) => {
        const image = event.target;
        if (image?.tagName !== 'IMG' || image.dataset.fallback) return;
        image.dataset.fallback = 'true';
        image.src = '/assets/android-chrome-192x192.png';
      },
      true
    );
    article.style.setProperty('--resume-offset', `-${state.offset}ms`);
    article.innerHTML = `
        <div class="story-kicker">${String(state.index + 1).padStart(2, '0')} / ${esc(slide.kicker)}</div>
        <h1 class="story-title">${slide.title}</h1>
        ${slide.copy ? `<p class="story-copy">${esc(slide.copy)}</p>` : ''}
        ${slide.html || ''}`;
    article.querySelectorAll('.story-list li, .story-collage > div').forEach((item, index) => {
      item.style.setProperty('--item-index', index);
    });
    stage.replaceChildren(article);
    stage.scrollTop = 0;
    setSlideTheme();
    bindSlideActions();
    if (
      state.index > 0 &&
      !slide.audioSrc &&
      !slide.repeatTracks?.length &&
      !state.offset &&
      !reducedMotion() &&
      !state.paused &&
      !state.backgroundAudio.paused
    ) {
      state.introAudio.currentTime = 0;
      state.introAudio.volume = 0.16;
      state.introAudio.play().catch(() => {});
      setTimer('cue', () => state.introAudio.pause(), 540);
    }
    playSlideAudio(slide);
    startRepeatList(slide);
    preloadNext();
    prev.disabled = state.index === 0;
    next.disabled = false;
    next.setAttribute('aria-label', state.index === state.slides.length - 1 ? 'Open summary' : 'Next slide');
    scheduleNext();
    animateScene(article, slide);
  }

  function stopAudio(clearRepeat = true) {
    if (state.timers.has('cue')) {
      clearTimer('cue');
      state.introAudio.pause();
    }
    clearTimer('preview');
    if (clearRepeat) clearTimer('repeat');
    state.activePreviewToken += 1;
    if (state.preview) {
      state.preview.audio.removeEventListener('canplay', state.preview.onReady);
      state.preview = null;
    }
    stopPreviewLoudnessNormalization();
    if (state.currentAudio) {
      state.currentAudio.pause();
      if (state.currentAudio.readyState > 0) state.currentAudio.currentTime = 0;
      state.currentAudio = null;
    }
    if (!state.closed) fadeAudio(state.backgroundAudio, BACKGROUND_VOLUME_NORMAL, 600);
  }

  function resumePreview() {
    const preview = state.preview;
    if (!preview || preview.finished || state.paused || state.closed || preview.audio.readyState < 3) return;
    const { audio, token, durationMs, fallbackDuration } = preview;
    const timer = state.timers.get('preview');
    if (!timer) return;
    if (!preview.positioned) {
      const remaining = timer.remaining - (window.performance.now() - timer.startedAt);
      if (remaining <= 0) return;
      const duration = Number(audio.duration || fallbackDuration || 0);
      if (Number.isFinite(duration) && duration > 0) {
        const maxStart = duration > 18 ? Math.max(0, duration - (durationMs + preview.offset) / 1000 - 2) : 0;
        const position = Math.floor(maxStart * 0.4) + (preview.offset + durationMs - remaining) / 1000;
        if (position >= duration) return;
        audio.currentTime = position;
      }
      preview.positioned = true;
    }
    audio
      .play()
      .then(() => {
        if (state.activePreviewToken !== token || state.closed) return;
        if (state.paused || preview.finished) {
          audio.pause();
          return;
        }
        fadeAudio(state.backgroundAudio, BACKGROUND_VOLUME_DUCK, 450);
        startPreviewLoudnessNormalization(audio);
        updateWrappedMediaSession();
      })
      .catch(showSoundPrompt);
  }

  function playPreviewAudio(src, durationMs, volume = PREVIEW_BASE_VOLUME_TOP, fallbackDuration = 0, offset = 0) {
    if (!src || state.closed) return;
    // Invalidate loading callbacks before reusing a media element on another slide.
    stopAudio(false);
    let audio = state.preloadedAudios.get(src);
    if (!audio) {
      audio = new Audio();
      audio.preload = 'none';
      audio.src = src;
      state.preloadedAudios.set(src, audio);
    }
    audio.volume = graphics && window.requestAnimationFrame ? 0 : volume;
    state.currentAudio = audio;
    state.preview = {
      audio,
      token: state.activePreviewToken,
      durationMs,
      fallbackDuration,
      volume,
      offset,
      positioned: false,
      finished: false,
      onReady: resumePreview
    };
    const preview = state.preview;
    setTimer(
      'preview',
      () => {
        preview.finished = true;
        preview.audio.removeEventListener('canplay', preview.onReady);
        audio.pause();
        stopPreviewLoudnessNormalization();
        fadeAudio(state.backgroundAudio, BACKGROUND_VOLUME_NORMAL, 450);
      },
      durationMs
    );
    audio.addEventListener('canplay', resumePreview, { once: true });
    if (audio.readyState >= 3) resumePreview();
    else {
      audio.preload = 'auto';
      audio.load();
    }
  }

  function playSlideAudio(slide) {
    if (!slide.audioSrc) return;
    const length = Math.min(slideDuration(slide) - 400, state.campaign?.previewMs || state.intervalMs);
    if (state.offset < length)
      playPreviewAudio(
        slide.audioSrc,
        length - state.offset,
        PREVIEW_BASE_VOLUME_TOP,
        slide.audioDuration,
        state.offset
      );
  }

  function startRepeatList(slide) {
    const tracks = (slide.repeatTracks || []).filter((track) => trackStream(track));
    if (slide.reversePreviews) tracks.reverse();
    if (!tracks.length) return;

    clearTimer('preview');
    clearTimer('repeat');

    const now = document.getElementById('story-repeat-now');
    const rows = [...stage.querySelectorAll('.story-repeat-list li')];
    const slotMs = state.campaign?.previewMs || repeatTrackMs;
    const previewsEnded = state.offset >= tracks.length * slotMs;
    let index = Math.min(tracks.length - 1, Math.floor(state.offset / slotMs));
    let offset = previewsEnded ? slotMs : state.offset % slotMs;

    const showTrack = () => {
      if (state.closed || state.slides[state.index] !== slide) return;
      const track = tracks[index % tracks.length];
      rows.forEach((row, rowIndex) =>
        row.classList.toggle('is-playing', rowIndex === (slide.reversePreviews ? tracks.length - 1 - index : index))
      );
      if (now) {
        now.classList.remove('is-changing');
        void now.offsetWidth;
        now.classList.add('is-changing');
        now.innerHTML = `
          <img src="${trackCover(track)}" alt="">
          <div>
            <span>Now previewing</span>
            <strong>${esc(track.title)}</strong>
            <em>${esc(track.artist || 'Unknown Artist')}</em>
          </div>`;
      }
      if (offset < slotMs - 350)
        playPreviewAudio(
          trackStream(track),
          slotMs - 350 - offset,
          PREVIEW_BASE_VOLUME_REPEAT,
          Number(track.duration || 0),
          offset
        );
      index += 1;
      if (index < tracks.length) {
        setTimer('repeat', showTrack, slotMs - offset);
      }
      offset = 0;
    };

    showTrack();
  }

  function bindSlideActions() {
    for (const [id, square] of [
      ['story-share-portrait', false],
      ['story-share-square', true]
    ]) {
      const button = document.getElementById(id);
      if (!button || !graphics || !state.campaign) continue;
      button.addEventListener('click', async () => {
        button.disabled = true;
        const status = document.getElementById('story-share-status');
        const name = `aoede-wrapped-${state.year}-${square ? 'square' : 'portrait'}.png`;
        try {
          const blob = await graphics.poster(state.campaign.scenes[9], state.shareInfo, square);
          if (!button.isConnected) return;
          const file = new window.File([blob], name, { type: 'image/png' });
          let shared = false;
          if (navigator.canShare?.({ files: [file] })) {
            try {
              await navigator.share({ files: [file], title: 'Aoede Wrapped' });
              shared = true;
            } catch (error) {
              if (error.name === 'AbortError') return;
            }
          }
          if (!shared) {
            const url = window.URL.createObjectURL(blob);
            const link = document.createElement('a');
            link.href = url;
            link.download = name;
            document.body.appendChild(link);
            link.click();
            link.remove();
            window.setTimeout(() => window.URL.revokeObjectURL(url), 30000);
          }
          if (status) status.textContent = shared ? 'Image shared.' : 'PNG downloaded.';
        } catch {
          if (status) status.textContent = 'Could not export the image. Try again.';
        } finally {
          button.disabled = false;
        }
      });
    }
    document.getElementById('story-open-summary')?.addEventListener('click', (event) => {
      event.preventDefault();
      closeStoryToResume();
    });
    const save = document.getElementById('story-save-playlist');
    if (!save) return;
    save.addEventListener('click', async () => {
      if (save.disabled) return;
      save.disabled = true;
      save.textContent = 'Saving…';
      try {
        const res = await fetch(`/api/wrapped/${encodeURIComponent(state.year)}/top-songs/playlist`, {
          method: 'POST',
          credentials: 'same-origin'
        });
        if (!res.ok) throw new Error('Could not save');
        const payload = await res.json();
        try {
          window.sessionStorage.setItem('aoede:lastSavedWrappedPlaylist', String(payload.id || ''));
        } catch {
          /* Storage may be disabled in a private browser. */
        }
        closeStoryToResume();
      } catch {
        save.textContent = 'Try saving again';
        save.disabled = false;
      }
    });
  }

  function scheduleNext() {
    clearTimer('slide');
    setTimer(
      'slide',
      () => {
        if (state.index < state.slides.length - 1) go(1);
        else {
          state.frameTime = slideDuration();
          setStoryPaused(true);
        }
      },
      Math.max(0, slideDuration() - state.offset)
    );
  }

  function preloadNext() {
    if (!window.Image) return;
    const nextSlide = state.slides[state.index + 1];
    if (!nextSlide) return;
    const template = document.createElement('template');
    template.innerHTML = (nextSlide.title || '') + (nextSlide.html || '');
    [...template.content.querySelectorAll('img[src]')].slice(0, 6).forEach((img) => {
      const preload = new window.Image();
      preload.src = img.src;
    });
  }

  function go(direction) {
    if (state.introVisible || state.closed || !state.slides.length) return;
    const nextIndex = Math.min(Math.max(state.index + direction, 0), state.slides.length - 1);
    if (nextIndex === state.index) {
      if (direction > 0 && state.index === state.slides.length - 1) closeStoryToResume();
      return;
    }
    state.index = nextIndex;
    state.offset = 0;
    renderSlide(direction);
  }

  function syncPaused(forcePaused = false) {
    const paused = state.userPaused || state.holding || document.hidden || forcePaused;
    if (state.closed || state.paused === paused) return;
    state.paused = paused;
    root.classList.toggle('is-paused', paused);
    pause.innerHTML = icon(paused ? 'play' : 'pause');
    pause.setAttribute('aria-label', paused ? 'Play story' : 'Pause story');
    pause.setAttribute('aria-pressed', String(paused));
    for (const [name, timer] of state.timers) {
      if (paused) {
        window.clearTimeout(timer.id);
        timer.remaining = Math.max(0, timer.remaining - (window.performance.now() - timer.startedAt));
      } else armTimer(name, timer);
    }
    if (paused) {
      window.cancelAnimationFrame?.(state.frame);
      state.currentAudio?.pause();
      state.backgroundAudio.pause();
      state.introAudio.pause();
      window.clearInterval(state.bgFadeTimer);
      stopPreviewLoudnessNormalization();
    } else if (state.introVisible) state.introAudio.play().catch(() => {});
    else if (state.slides.length) {
      startBackgroundAudio();
      resumePreview();
      if (state.timers.has('cue')) state.introAudio.play().catch(() => {});
      state.continueFrame?.();
    }
    updateWrappedMediaSession();
  }

  function setStoryPaused(paused) {
    state.userPaused = paused;
    syncPaused();
  }

  function teardownWrappedMediaSession() {
    if (!('mediaSession' in navigator)) return;
    try {
      ['play', 'pause', 'previoustrack', 'nexttrack', 'seekbackward', 'seekforward', 'seekto'].forEach((action) => {
        try {
          navigator.mediaSession.setActionHandler(action, null);
        } catch {
          // Ignore unsupported actions.
        }
      });
      navigator.mediaSession.playbackState = 'none';
    } catch {
      // Ignore teardown failures.
    }
  }

  function stopStoryAudio() {
    state.closed = true;
    window.cancelAnimationFrame?.(state.frame);
    state.finishIntro?.();
    for (const name of state.timers.keys()) clearTimer(name);
    stopAudio();
    window.clearInterval(state.bgFadeTimer);
    state.backgroundAudio.pause();
    state.introAudio.pause();
    teardownWrappedMediaSession();
    state.loudness.context?.close().catch(() => {});
    state.preloadedAudios.clear();
  }

  function storePosition(reset = false) {
    if (!state.slides.length) return;
    try {
      const key = `aoede:wrapped:${state.year}:${state.username}`;
      if (reset) window.sessionStorage.removeItem(key);
      else
        window.sessionStorage.setItem(
          key,
          JSON.stringify({
            index: state.index,
            elapsed: elapsedOnSlide(),
            paused: state.userPaused
          })
        );
    } catch {
      /* Private browsing can disable storage. */
    }
  }

  function restorePosition() {
    try {
      const saved = JSON.parse(window.sessionStorage.getItem(`aoede:wrapped:${state.year}:${state.username}`));
      if (!saved || !Number.isInteger(saved.index) || saved.index < 0 || saved.index >= state.slides.length) return;
      state.index = saved.index;
      state.offset = Math.max(0, Math.min(slideDuration() - 150, Number(saved.elapsed) || 0));
      setStoryPaused(saved.paused === true);
    } catch {
      /* Invalid or unavailable storage. */
    }
  }

  function bindGestures() {
    let press = null;
    let hold;
    const clear = () => {
      window.clearTimeout(hold);
      press = null;
      state.holding = false;
      syncPaused();
    };
    stage.addEventListener('pointerdown', (event) => {
      if (!event.isPrimary || event.button > 0 || event.target.closest('button, a, input, select')) return;
      press = { x: event.clientX, y: event.clientY, id: event.pointerId, held: false };
      stage.setPointerCapture?.(event.pointerId);
      hold = window.setTimeout(() => {
        if (!press) return;
        press.held = state.holding = true;
        syncPaused();
      }, 490);
    });
    stage.addEventListener('pointermove', (event) => {
      if (press && (Math.abs(event.clientX - press.x) > 12 || Math.abs(event.clientY - press.y) > 12))
        window.clearTimeout(hold);
    });
    stage.addEventListener('pointercancel', clear);
    stage.addEventListener('lostpointercapture', clear);
    stage.addEventListener('pointerup', (event) => {
      if (!press || event.pointerId !== press.id) return;
      const { x, y, held } = press;
      const dx = event.clientX - x;
      clear();
      if (held || Math.abs(event.clientY - y) > 24) return;
      if (Math.abs(dx) > 52) go(dx < 0 ? 1 : -1);
      else if (x < stage.clientWidth * 0.16 || x > stage.clientWidth * 0.84) go(x < stage.clientWidth / 2 ? -1 : 1);
    });
  }

  function closeStoryToResume() {
    storePosition(true);
    stopStoryAudio();
    window.location.replace(`/wrapped/${state.year}`);
  }

  function closeStory() {
    storePosition();
    stopStoryAudio();
    window.location.replace('/portal#home');
  }

  async function init() {
    createBackdrop();
    bindGestures();
    resumeTop.href = `/wrapped/${state.year}`;
    setupWrappedMediaSession();
    close.addEventListener('click', (event) => {
      event.preventDefault();
      event.stopPropagation();
      event.stopImmediatePropagation();
      closeStory();
    });
    prev.addEventListener('click', () => go(-1));
    next.addEventListener('click', () => go(1));
    prev.innerHTML = icon('prev');
    next.innerHTML = icon('next');
    pause.innerHTML = icon('pause');
    prev.setAttribute('aria-label', 'Previous slide');
    next.setAttribute('aria-label', 'Next slide');
    pause.setAttribute('aria-label', 'Pause story');
    prev.disabled = next.disabled = true;
    syncPaused();
    pause.addEventListener('click', (event) => {
      event.preventDefault();
      event.stopPropagation();
      event.stopImmediatePropagation();
      setStoryPaused(!state.userPaused);
    });
    state.keydownHandler = (event) => {
      if (event.altKey || event.ctrlKey || event.metaKey) return;
      if (event.target.closest?.('input, textarea, select, [contenteditable]')) return;
      if (event.key === ' ' && event.target.closest?.('a, button')) return;
      if (event.key === 'ArrowLeft') {
        event.preventDefault();
        event.stopPropagation();
        event.stopImmediatePropagation();
        go(-1);
      }
      if (event.key === 'ArrowRight') {
        event.preventDefault();
        event.stopPropagation();
        event.stopImmediatePropagation();
        go(1);
      }
      if (event.key === ' ') {
        event.preventDefault();
        event.stopPropagation();
        event.stopImmediatePropagation();
        setStoryPaused(!state.userPaused);
      }
      if (event.key === 'Escape') {
        event.preventDefault();
        event.stopPropagation();
        event.stopImmediatePropagation();
        closeStory();
      }
    };
    window.addEventListener('keydown', state.keydownHandler, true);
    document.addEventListener('visibilitychange', () => syncPaused());
    window.addEventListener('pagehide', (event) => {
      if (!state.closed) storePosition();
      if (event.persisted) {
        syncPaused(true);
        teardownWrappedMediaSession();
      } else stopStoryAudio();
    });
    window.addEventListener('pageshow', (event) => {
      if (event.persisted) {
        setupWrappedMediaSession();
        syncPaused();
      }
    });
    resumeTop.addEventListener('click', (event) => {
      event.preventDefault();
      closeStoryToResume();
    });
    const responses = Promise.all([
      fetchJson(`/api/wrapped/${encodeURIComponent(state.year)}`),
      fetchJson(`/api/wrapped/${encodeURIComponent(state.year)}/party`)
    ]);
    const campaigns = await fetchJson('/assets/wrapped_story/campaigns.json');
    if (state.closed) return;
    const campaignFor = (year) => campaigns?.campaigns?.[campaigns?.years?.[year] || campaigns?.default];
    state.campaign = campaignFor(state.year);
    const intro = renderIntro();
    const [wrapped, party] = await responses;

    await intro;
    if (state.closed) return;
    if (!wrapped) {
      stage.innerHTML =
        '<div class="story-error">Could not load Wrapped. Check your connection and <a class="story-link" href="">try again</a>.</div>';
      return;
    }
    if (wrapped.visible === false || wrapped.enabled === false || wrapped.error) {
      stage.innerHTML =
        '<div class="story-error">Not enough listening data yet. Keep playing and come back later.</div>';
      return;
    }

    state.year = Number(wrapped.year || state.year);
    resumeTop.href = `/wrapped/${state.year}`;
    state.campaign = campaignFor(state.year);
    state.slides = buildSlides(wrapped, party);
    restorePosition();

    setupWrappedMediaSession();
    renderSlide(1);
    if (!state.paused) startBackgroundAudio();
  }

  init().catch(() => {
    stopStoryAudio();
    stage.innerHTML =
      '<div class="story-error">Wrapped could not start. <a class="story-link" href="">Try again</a>.</div>';
  });
})();
