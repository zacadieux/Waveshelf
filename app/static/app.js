/* Waveshelf web player */
'use strict';

// ------------------------------------------------------------------ utils
const $ = (s, el = document) => el.querySelector(s);
const $$ = (s, el = document) => [...el.querySelectorAll(s)];
const esc = s => String(s ?? '').replace(/[&<>"']/g, c => ({ '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;' }[c]));
const fmt = sec => {
  sec = Math.max(0, Math.floor(sec || 0));
  const h = Math.floor(sec / 3600), m = Math.floor(sec % 3600 / 60), s = sec % 60;
  return h ? `${h}:${String(m).padStart(2, '0')}:${String(s).padStart(2, '0')}` : `${m}:${String(s).padStart(2, '0')}`;
};
const fmtLong = sec => { const h = Math.floor(sec / 3600), m = Math.round(sec % 3600 / 60); return h ? `${h} hr ${m} min` : `${m} min`; };
const fmtDate = ts => ts ? new Date(ts * 1000).toLocaleDateString(undefined, { month: 'short', day: 'numeric', year: new Date(ts * 1000).getFullYear() === new Date().getFullYear() ? undefined : 'numeric' }) : '';
const fmtBytes = b => { const u = ['B', 'KB', 'MB', 'GB', 'TB']; let i = 0; while (b >= 1024 && i < 4) { b /= 1024; i++; } return `${b.toFixed(i > 2 ? 1 : 0)} ${u[i]}`; };
const plural = (n, w) => `${n} ${w}${n === 1 ? '' : 's'}`;
const debounce = (fn, ms) => { let t; return (...a) => { clearTimeout(t); t = setTimeout(() => fn(...a), ms); }; };
const store = {
  get(k, d) { try { const v = localStorage.getItem('ws.' + k); return v === null ? d : JSON.parse(v); } catch { return d; } },
  set(k, v) { try { localStorage.setItem('ws.' + k, JSON.stringify(v)); } catch { } },
};
const ICON = {
  search: '<svg viewBox="0 0 24 24"><path d="M10 4a6 6 0 1 0 3.5 10.9l4.8 4.8 1.4-1.4-4.8-4.8A6 6 0 0 0 10 4zm0 2a4 4 0 1 1 0 8 4 4 0 0 1 0-8z"/></svg>',
  play: '<svg viewBox="0 0 24 24"><path d="M8 5v14l11-7z"/></svg>',
  pause: '<svg viewBox="0 0 24 24"><path d="M6 5h4v14H6zm8 0h4v14h-4z"/></svg>',
  shuffle: '<svg viewBox="0 0 24 24"><path d="M16 3h5v5l-1.8-1.8-4.4 4.4-1.4-1.4 4.4-4.4zM3 5.6 4.4 4.2l15.4 15.4L21 18v5h-5l1.8-1.8L3 6.4zm0 12 5.3-5.3 1.4 1.4L4.4 19z"/></svg>',
};

async function api(path, opts = {}) {
  const o = { method: opts.method || 'GET', headers: {}, credentials: 'same-origin' };
  if (opts.body !== undefined) { o.headers['Content-Type'] = 'application/json'; o.body = JSON.stringify(opts.body); }
  const r = await fetch('/api' + path, o);
  if (r.status === 401 && !opts.quiet) { showLogin(); throw new Error('Please sign in'); }
  if (!r.ok) {
    let msg = r.statusText;
    try { const j = await r.json(); msg = j.detail || msg; } catch { }
    throw new Error(typeof msg === 'string' ? msg : JSON.stringify(msg));
  }
  return r.status === 204 ? null : r.json();
}

function toast(msg, err = false, action = null) {
  const el = document.createElement('div');
  el.className = 'toast' + (err ? ' err' : '') + (action ? ' has-action' : '');
  el.textContent = msg;
  if (action) {
    const b = document.createElement('button');
    b.className = 'toast-act'; b.textContent = action.label;
    b.onclick = () => { el.remove(); action.run(); };
    el.append(b);
  }
  $('#toasts').append(el);
  setTimeout(() => el.remove(), action ? 9000 : 3200);
}

// ------------------------------------------------------------------ state
const S = {
  me: null,
  playlists: [],
  lists: {},          // rendered track lists, by id, for delegated clicks
  listSeq: 0,
  settings: store.get('settings', { quality: 'original', volume: 0.8, rate: 1 }),
};
const NEEDS_TRANSCODE = new Set(['wma', 'aif', 'aiff', 'ape', 'wv', 'alac']);

const trackItem = t => ({
  type: 'track', id: t.id, title: t.title, sub: t.artist, artist_id: t.artist_id, album_id: t.album_id,
  album: t.album, duration: t.duration, format: t.format, liked: !!t.liked, cover: `/api/covers/album/${t.album_id}`,
  lufs: t.lufs ?? null, lead: t.lead_trim || 0, tail: t.tail_trim || 0,
});
const episodeItem = e => ({
  type: 'episode', id: e.id, title: e.title, sub: e.podcast_title, podcast_id: e.podcast_id, duration: e.duration,
  position: e.position || 0, completed: !!e.completed, cover: e.image_url || `/api/covers/podcast/${e.podcast_id}`,
});
const registerList = (items, extra = {}) => { const id = 'L' + (++S.listSeq); S.lists[id] = { items, ...extra }; return id; };

// ------------------------------------------------------------------ player
// Inside the Android app, Android's own player does the playing (background play, lock-screen and
// car controls); NativeAudio stands in for the <audio> element and forwards everything to it.
const NATIVE = window.WaveshelfAndroid || null;
class NativeAudio {
  constructor() {
    this._src = ''; this._on = {}; this._volume = 1; this._muted = false; this._rate = 1; this.preload = 'auto';
    this._st = { pos: 0, dur: NaN, paused: true, at: performance.now() };
    window.__wsNative = { emit: (type, st) => this._emit(type, st) };
    try { const st = JSON.parse(NATIVE.state() || '{}'); if (st.src) this._apply(st); } catch { }
  }
  _apply(st) {
    if (!st) return;
    this._st = { pos: st.pos || 0, dur: st.dur > 0 ? st.dur : NaN, paused: !!st.paused, buffering: !!st.buffering, at: performance.now() };
    if (st.src) this._src = st.src;
  }
  _emit(type, st) {
    this._apply(st);
    for (const l of (this._on[type] || []).slice()) {
      if (l.once) this.removeEventListener(type, l.fn);
      try { l.fn.call(this, { type }); } catch (e) { console.error(e); }
    }
  }
  addEventListener(type, fn, opts) { (this._on[type] ||= []).push({ fn, once: !!(opts && opts.once) }); }
  removeEventListener(type, fn) { this._on[type] = (this._on[type] || []).filter(l => l.fn !== fn); }
  get src() { return this._src; }
  set src(url) {
    this._src = url ? new URL(url, location.href).href : '';
    this._st = { pos: 0, dur: NaN, paused: true, at: performance.now() };
    if (this._src) NATIVE.load(JSON.stringify({ url: this._src, meta: nativeMeta(cur()), next: nativeNext(), volume: volumeFor(cur()), clip: nativeClip(cur()) }));
    else NATIVE.stop();
  }
  play() { this._st.paused = false; this._st.at = performance.now(); NATIVE.play(); return Promise.resolve(); }
  pause() { NATIVE.pause(); }
  get paused() { return this._st.paused; }
  get currentTime() {
    const s = this._st;
    const t = s.paused || s.buffering ? s.pos : s.pos + (performance.now() - s.at) / 1000 * this._rate;
    return isFinite(s.dur) ? Math.min(t, s.dur) : t;
  }
  set currentTime(t) { this._st.pos = t; this._st.at = performance.now(); NATIVE.seek(t); }
  get duration() { return this._st.dur; }
  get volume() { return this._volume; }
  set volume(v) { this._volume = v; NATIVE.setVolume(this._muted ? 0 : v); }
  get muted() { return this._muted; }
  set muted(m) { this._muted = !!m; NATIVE.setVolume(m ? 0 : this._volume); }
  get playbackRate() { return this._rate; }
  set playbackRate(r) { this._rate = r; NATIVE.setRate(r); }
}
function nativeMeta(it) {
  if (!it) return {};
  return { title: it.title, artist: it.sub || '', album: it.album || '', artwork: new URL(sized(it.cover, 640), location.href).href };
}
// What plays after the current song, so Android can start it gaplessly even if the page is asleep.
function nextForHint() {
  if (P.repeat === 'one') return cur();
  if (P.idx < P.queue.length - 1) return P.queue[P.idx + 1];
  if (canWrap()) return P.queue[0];
  return null;
}
// With repeat on (the default), a list starts over when it's done. Podcast episodes don't loop.
const canWrap = () => P.repeat === 'all' && P.queue.length > 0 && P.queue[0].type === 'track';
function nativeNext() {
  const n = nextForHint();
  if (!n || n.type === 'episode') return null; // episodes resume where you left off, so the page loads them itself
  if (S.sleep?.mode === 'end') return null; // the sleep timer stops after this song
  return { url: new URL(urlFor(n), location.href).href, meta: nativeMeta(n), volume: volumeFor(n), clip: nativeClip(n) };
}

// In a browser, two <audio> elements take turns: while one plays, the next song loads in the other, so
// songs follow each other without a gap or blend into each other (Settings → Song changes).
const AUDIO_EVENTS = ['timeupdate', 'ended', 'error', 'play', 'pause', 'playing', 'loadedmetadata', 'durationchange',
  'waiting', 'canplay', 'seeked', 'emptied', 'loadeddata', 'stalled', 'ratechange'];
class DualAudio {
  constructor() {
    this.els = [new Audio(), new Audio()]; this.i = 0; this._on = {}; this._vol = 1; this._muted = false; this._rate = 1;
    this.prepared = null; this._fade = null;
    for (const el of this.els) {
      el.preload = 'auto';
      for (const type of AUDIO_EVENTS) el.addEventListener(type, () => { if (el === this.cur) this._emit(type); });
    }
  }
  get cur() { return this.els[this.i]; }
  get idle() { return this.els[1 - this.i]; }
  get elements() { return this.els; }
  _emit(type) {
    for (const l of (this._on[type] || []).slice()) {
      if (l.once) this.removeEventListener(type, l.fn);
      try { l.fn.call(this, { type }); } catch (e) { console.error(e); }
    }
  }
  addEventListener(type, fn, opts) { (this._on[type] ||= []).push({ fn, once: !!(opts && opts.once) }); }
  removeEventListener(type, fn) { this._on[type] = (this._on[type] || []).filter(l => l.fn !== fn); }
  get src() { return this.cur.currentSrc || this.cur.src; }
  set src(url) {
    this._endFade();
    if (url) this.cur.src = url; else { this.cur.removeAttribute('src'); this.cur.load(); }
    this.cur.volume = this._muted ? 0 : this._vol;
  }
  set preload(v) { for (const el of this.els) el.preload = v; }
  play() { return this.cur.play(); }
  pause() { this.cur.pause(); }
  get paused() { return this.cur.paused; }
  get currentTime() { return this.cur.currentTime; }
  set currentTime(t) { this.cur.currentTime = t; }
  get duration() { return this.cur.duration; }
  get volume() { return this._vol; }
  set volume(v) { this._vol = v; if (!this._fade) this.cur.volume = v; }
  get muted() { return this._muted; }
  set muted(m) { this._muted = !!m; for (const el of this.els) el.muted = this._muted; }
  get playbackRate() { return this._rate; }
  set playbackRate(r) { this._rate = r; this.cur.playbackRate = r; }
  /** Start loading the next song in the other player, from `start` seconds. */
  prepare(url, start = 0) {
    const abs = new URL(url, location.href).href;
    if (this._fade || this.prepared?.url === abs) return;
    const el = this.idle, p = this.prepared = { url: abs, start };
    el.src = abs; el.load();
    if (start) el.addEventListener('loadedmetadata', () => { if (this.prepared === p) el.currentTime = start; }, { once: true });
  }
  isReady(url) {
    return !!this.prepared && this.prepared.url === new URL(url, location.href).href && this.idle.readyState >= 2;
  }
  /** Switch to the prepared song: blend over `fade` seconds (0 = straight on), then the old one stops. */
  crossTo(fade, toVolume) {
    const from = this.cur, to = this.idle;
    this.prepared = null;
    this._vol = toVolume;
    to.playbackRate = this._rate;
    to.volume = fade > 0 ? 0 : toVolume;
    this.i = 1 - this.i;                 // the new song is the one the page sees from now on
    to.play().catch(() => { this._emit('error'); });
    this._emit('advanced');
    if (!(fade > 0)) { from.pause(); this._clear(from); return; }
    const start = performance.now(), fromVol = from.volume;
    this._fade = { from, timer: setInterval(() => {
      const f = Math.min(1, (performance.now() - start) / (fade * 1000));
      from.volume = fromVol * Math.cos(f * Math.PI / 2);   // equal-power blend: no dip in the middle
      to.volume = this._vol * Math.sin(f * Math.PI / 2);
      if (f >= 1) this._endFade();
    }, 40) };
  }
  _endFade() {
    if (!this._fade) return;
    clearInterval(this._fade.timer);
    this._fade.from.pause(); this._clear(this._fade.from);
    this._fade = null;
    this.cur.volume = this._vol;
  }
  _clear(el) { el.removeAttribute('src'); el.load(); }
}

const audio = NATIVE ? new NativeAudio() : new DualAudio();

// ------------------------------------------------------------------ skipping silence, song changes
// The server measures how much silence each song starts and ends with; players skip it (Settings).
const trimOn = () => S.settings.trim !== false;
const leadOf = it => (trimOn() && it?.type === 'track' && it.lead > 0 ? it.lead : 0);
const endOf = it => {
  const d = it?.duration || 0;
  return trimOn() && it?.type === 'track' && it.tail > 0 && d ? d - it.tail : d;
};
const blendSeconds = () => S.settings.blend ?? 3;
// Songs that follow each other on the same album flow straight on (live albums, DJ mixes); others blend.
function blendFor(it, n) {
  if (!it || !n || it.type !== 'track' || n.type !== 'track') return 0;
  if (n.album_id === it.album_id && P.queue[P.idx + 1] === n) return 0;
  return Math.min(blendSeconds(), Math.max(0, (endOf(n) - leadOf(n)) / 4), Math.max(0, (endOf(it) - leadOf(it)) / 4));
}
// Android plays the song trimmed itself (cut to [lead, end]), so it can move on with the screen off.
function nativeClip(it) {
  if (!it || it.type !== 'track' || wantsTranscode(it) || isLong(it) || !trimOn()) return null;
  const lead = leadOf(it), end = endOf(it);
  return lead > 0 || end < (it.duration || 0) ? { start: lead, end } : null;
}

// ------------------------------------------------------------------ volume leveling
// Songs are turned down toward the same loudness (never boosted, so nothing clips). Per device setting.
const TARGET_LUFS = -16;
function levelFactor(it) {
  if (S.settings.level === false || !it || it.type !== 'track' || it.lufs == null) return 1;
  return Math.min(1, Math.pow(10, (TARGET_LUFS - it.lufs) / 20));
}
function volumeFor(it) { return (S.settings.volume ?? 0.8) * levelFactor(it); }
function applyVolume() { if (!S.fading) audio.volume = volumeFor(cur()); }

// ------------------------------------------------------------------ sleep timer
// mode 'time': stop at S.sleep.until (fading out over the last 8 s); mode 'end': stop when this song/episode ends.
S.sleep = null;
const NATIVE_SLEEP = !!(NATIVE && typeof NATIVE.sleepIn === 'function');
let sleepTimer = null, fadeTimer = null;
function setSleep(choice) {
  clearTimeout(sleepTimer); clearInterval(fadeTimer); S.fading = false;
  if (NATIVE_SLEEP) NATIVE.sleepIn(0);
  S.sleep = null;
  if (choice === 'end') S.sleep = { mode: 'end' };
  else if (choice > 0) {
    S.sleep = { mode: 'time', until: Date.now() + choice * 60000 };
    if (NATIVE_SLEEP) NATIVE.sleepIn(choice * 60);
    else sleepTimer = setTimeout(sleepFade, Math.max(0, choice * 60000 - 8000));
  }
  applyVolume();
  if (NATIVE && audio.src) NATIVE.setNext(JSON.stringify(nativeNext()));
  syncSleepButtons();
  toast(!S.sleep ? 'Sleep timer off' : S.sleep.mode === 'end' ? `Stopping after this ${cur()?.type === 'episode' ? 'episode' : 'song'}` : `Stopping in ${choice} minutes`);
}
function sleepFade() {
  const from = audio.volume, start = Date.now();
  S.fading = true;
  fadeTimer = setInterval(() => {
    const f = 1 - (Date.now() - start) / 8000;
    if (f <= 0) { clearInterval(fadeTimer); audio.pause(); sleepDone(); return; }
    audio.volume = from * f;
  }, 200);
}
function sleepDone() {
  clearTimeout(sleepTimer); clearInterval(fadeTimer);
  S.sleep = null; S.fading = false;
  if (!audio.paused) audio.pause();
  applyVolume(); syncSleepButtons();
  if (NATIVE && audio.src) NATIVE.setNext(JSON.stringify(nativeNext()));
}
function sleepLabel() {
  if (!S.sleep) return '';
  if (S.sleep.mode === 'end') return 'end';
  return Math.max(1, Math.ceil((S.sleep.until - Date.now()) / 60000)) + 'm';
}
function syncSleepButtons() {
  for (const id of ['#btn-sleep', '#sh-sleep']) {
    const b = $(id);
    if (!b) continue;
    b.classList.toggle('on', !!S.sleep);
    const tag = b.querySelector('.sleep-left');
    if (tag) tag.textContent = sleepLabel();
    b.title = !S.sleep ? 'Sleep timer' : S.sleep.mode === 'end' ? 'Stopping at the end of this one' : `Stopping in ${sleepLabel().replace('m', ' min')}`;
  }
}
setInterval(() => { if (S.sleep?.mode === 'time') { syncSleepButtons(); if (!NATIVE_SLEEP && Date.now() > S.sleep.until + 15000) sleepDone(); } }, 20000);
function sleepMenu(btn) {
  const r = btn.getBoundingClientRect();
  const kind = cur()?.type === 'episode' ? 'episode' : 'song';
  const entries = [15, 30, 45, 60].map(m => ({ label: `${m} minutes`, fn: () => setSleep(m) }));
  entries.push({ label: `End of this ${kind}`, fn: () => setSleep('end') });
  if (S.sleep) entries.push('-', { label: 'Turn off sleep timer', fn: () => setSleep(null) });
  showMenu(Math.max(8, r.left - 140), r.top - (entries.length * 38 + 20), entries);
}

audio.preload = 'auto';
const P = { queue: [], idx: -1, shuffle: false, unshuffled: null, repeat: S.settings.repeat || 'all', offset: 0, transcoding: false, logged: false, lastSave: 0 };
const cur = () => P.queue[P.idx];
const curTime = () => P.offset + (audio.currentTime || 0);
const curDuration = () => {
  const it = cur();
  if (!it) return 0;
  if (!P.transcoding && isFinite(audio.duration) && audio.duration > 0) return audio.duration;
  return it.duration || 0;
};

function wantsTranscode(it) {
  const q = S.settings.quality;
  return it.type === 'track' && !!S.me?.transcoding && ((q && q !== 'original') || NEEDS_TRANSCODE.has(it.format));
}
function urlFor(it, start = 0) {
  if (it.type === 'episode') return `/api/episodes/${it.id}/stream`;
  if (wantsTranscode(it)) {
    const q = S.settings.quality;
    return `/api/tracks/${it.id}/stream?br=${q === 'original' ? 320 : q}&start=${start.toFixed(1)}`;
  }
  return `/api/tracks/${it.id}/stream`;
}
function sourceFor(it, start = 0) {
  P.transcoding = wantsTranscode(it);
  P.offset = P.transcoding ? start : 0;
  return urlFor(it, start);
}

// Songs of 15 minutes or more (mixes, live sets, audiobooks) remember where you stopped, per device.
const LONG_TRACK = 15 * 60;
const isLong = it => (it?.duration || 0) >= LONG_TRACK;
const longPos = () => { try { return JSON.parse(localStorage.getItem('ws-longpos') || '{}'); } catch { return {}; } };
function saveLongPos(it, t, done = false) {
  const all = longPos();
  if (done || t < 30) delete all[it.id]; else all[it.id] = Math.floor(t);
  const keys = Object.keys(all);
  if (keys.length > 200) delete all[keys[0]];
  try { localStorage.setItem('ws-longpos', JSON.stringify(all)); } catch { }
}

// ------------------------------------------------------------------ equalizer
// Five bands (60 Hz, 230 Hz, 910 Hz, 3.6 kHz, 14 kHz). In a browser it's built with Web Audio, but only
// once someone turns it on (until then nothing changes in how sound is played). The Android app uses
// the phone's own equalizer, which keeps working in the background.
const EQ_FREQS = [60, 230, 910, 3600, 14000];
const EQ_LABELS = ['60', '230', '910', '3.6k', '14k'];
const EQ_PRESETS = {
  flat: ['Flat', [0, 0, 0, 0, 0]], bass: ['Bass boost', [6, 3, 0, 0, 0]], lessbass: ['Less bass', [-6, -3, 0, 0, 0]],
  treble: ['Treble boost', [0, 0, 0, 3, 6]], vocal: ['Vocals', [-2, -1, 3, 3, 1]], loud: ['Loudness', [5, 2, -1, 2, 5]],
  rock: ['Rock', [4, 2, -2, 2, 4]], acoustic: ['Acoustic', [3, 1, 1, 2, 2]], spoken: ['Spoken word', [-4, -1, 3, 3, 0]],
};
let eqCtx = null, eqNodes = null, eqPre = null;
const eqConf = () => S.settings.eq || { on: false, preset: 'flat', gains: [0, 0, 0, 0, 0] };
const eqActive = () => { const e = eqConf(); return e.on && e.gains.some(g => Math.abs(g) > 0.01); };
function applyEq() {
  const e = eqConf();
  if (NATIVE) {
    if (typeof NATIVE.setEq === 'function') NATIVE.setEq(JSON.stringify({ on: eqActive(), gains: e.gains }));
    return;
  }
  if (!eqCtx) {
    if (!eqActive() || !window.AudioContext) return;
    try {
      eqCtx = new AudioContext();
      eqPre = eqCtx.createGain();
      for (const el of audio.elements || [audio]) eqCtx.createMediaElementSource(el).connect(eqPre);
      eqNodes = EQ_FREQS.map((f, i) => {
        const b = eqCtx.createBiquadFilter();
        b.type = i === 0 ? 'lowshelf' : i === EQ_FREQS.length - 1 ? 'highshelf' : 'peaking';
        b.frequency.value = f; b.Q.value = 1.1;
        return b;
      });
      [eqPre, ...eqNodes].reduce((a, b) => { a.connect(b); return b; }).connect(eqCtx.destination);
      audio.addEventListener('play', () => eqCtx.resume().catch(() => { }));
    } catch (err) { eqCtx = null; toast('This browser can’t use the equalizer.', true); return; }
  }
  if (eqCtx.state === 'suspended' && !audio.paused) eqCtx.resume().catch(() => { });
  const on = eqActive(), t = eqCtx.currentTime;
  eqNodes.forEach((n, i) => n.gain.setTargetAtTime(on ? e.gains[i] : 0, t, 0.04));
  // Turn everything down a little when boosting, so loud songs don't distort.
  const boost = on ? Math.max(0, ...e.gains) : 0;
  eqPre.gain.setTargetAtTime(Math.pow(10, -boost * 0.7 / 20), t, 0.04);
}
function eqModal() {
  const e = { ...eqConf(), gains: [...eqConf().gains] };
  const draw = () => `<h3>Equalizer</h3>
    <label class="auto-dl level-row"><input type="checkbox" id="eq-on" ${e.on ? 'checked' : ''}><span class="switch" aria-hidden="true"></span><span><b>Equalizer on</b></span></label>
    <div class="eq-presets">${Object.entries(EQ_PRESETS).map(([k, [n]]) => `<button type="button" class="chip small ${e.preset === k ? 'active' : ''}" data-eqp="${k}">${n}</button>`).join('')}
      <span class="chip small ${e.preset === 'custom' ? 'active' : ''}" aria-hidden="${e.preset !== 'custom'}">Custom</span></div>
    <div class="eq-bands ${e.on ? '' : 'off'}">${EQ_FREQS.map((_, i) => `<label class="eq-band"><output>${e.gains[i] > 0 ? '+' : ''}${e.gains[i]}</output>
      <span class="eq-slot"><input type="range" min="-12" max="12" step="1" value="${e.gains[i]}" data-band="${i}" aria-label="${EQ_LABELS[i]} Hz"></span><span>${EQ_LABELS[i]}</span></label>`).join('')}</div>
    <p class="muted eq-note">${NATIVE ? 'Uses your phone’s equalizer, so it also works with the screen off.' : 'Applies on this device only.'}</p>
    <div class="modal-actions"><button class="btn primary" data-close>Done</button></div>`;
  openModal(draw());
  const save = () => { S.settings.eq = e; store.set('settings', S.settings); applyEq(); };
  const m = $('#modal');
  m.oninput = ev => {
    const r = ev.target.closest('[data-band]');
    if (r) { e.gains[+r.dataset.band] = +r.value; e.preset = 'custom'; e.on = true; r.closest('.eq-band').querySelector('output').textContent = (r.value > 0 ? '+' : '') + r.value; save();
      m.querySelector('#eq-on').checked = true; m.querySelector('.eq-bands').classList.remove('off');
      m.querySelectorAll('[data-eqp]').forEach(b => b.classList.remove('active')); m.querySelector('.eq-presets span').classList.add('active'); }
  };
  m.onchange = ev => { if (ev.target.id === 'eq-on') { e.on = ev.target.checked; save(); m.querySelector('.eq-bands').classList.toggle('off', !e.on); } };
  m.onclick = ev => {
    if (ev.target.closest('[data-close]')) { closeModal(); route(); return; }
    const b = ev.target.closest('[data-eqp]');
    if (b) { e.preset = b.dataset.eqp; e.gains = [...EQ_PRESETS[e.preset][1]]; e.on = e.preset !== 'flat' || e.on; save(); openModal(draw()); }
  };
}

function loadAt(i, { autoplay = true, startAt = null } = {}) {
  if (i < 0 || i >= P.queue.length) return;
  saveEpisodeProgress(true);
  P.idx = i; P.logged = false; P.scrobble = null;
  const it = cur();
  let start = startAt ?? leadOf(it);
  if (startAt == null && it.type === 'episode' && !it.completed && it.position > 5 && (!it.duration || it.position < it.duration - 20)) start = it.position;
  if (startAt == null && it.type === 'track' && isLong(it)) {  // a long mix, live set or audiobook: carry on
    const pos = longPos()[it.id];
    if (pos > 30 && pos < it.duration - 30) { start = pos; toast(`Picking up where you left off (${fmt(pos)})`); }
  }
  audio.src = sourceFor(it, start);
  applyVolume();
  audio.playbackRate = rateFor(it);
  if (!P.transcoding && start) audio.addEventListener('loadedmetadata', () => { audio.currentTime = start; }, { once: true });
  // NotSupportedError = the file didn't load; the 'error' handler explains why.
  if (autoplay) audio.play().catch(err => { if (!['AbortError', 'NotSupportedError'].includes(err.name)) toast('Playback failed: ' + err.message, true); });
  renderNowPlaying();
  persistQueue();
}

function playItems(items, index = 0, { shuffle = null } = {}) {
  if (!items.length) return;
  if (shuffle !== null) setShuffle(shuffle, false);
  P.queue = items.slice();
  P.unshuffled = null;
  let idx = index;
  if (P.shuffle) {
    P.unshuffled = P.queue.slice();
    const first = P.queue.splice(index, 1)[0];
    shuffleArr(P.queue);
    P.queue.unshift(first);
    idx = 0;
  }
  loadAt(idx);
  renderQueue();
}
function shuffleArr(a) { for (let i = a.length - 1; i > 0; i--) { const j = Math.floor(Math.random() * (i + 1)); [a[i], a[j]] = [a[j], a[i]]; } return a; }

function setShuffle(on, reorder = true) {
  P.shuffle = on;
  $('#btn-shuffle').classList.toggle('on', on);
  if (!reorder || P.idx < 0) return;
  const current = cur();
  if (on) {
    P.unshuffled = P.queue.slice();
    const rest = P.queue.filter((_, i) => i !== P.idx);
    P.queue = [current, ...shuffleArr(rest)];
    P.idx = 0;
  } else if (P.unshuffled) {
    P.queue = P.unshuffled; P.unshuffled = null;
    P.idx = Math.max(0, P.queue.indexOf(current));
  }
  renderQueue(); persistQueue();
}

function togglePlay() {
  if (P.idx < 0) { if (P.queue.length) loadAt(0); return; }
  if (audio.paused) {
    if (!audio.src) loadAt(P.idx, { startAt: P.resumeAt || 0 });
    else audio.play().catch(() => { });
  } else audio.pause();
}
function next(auto = false) {
  if (P.idx < 0) return;
  if (auto && P.repeat === 'one') { seek(leadOf(cur())); audio.play(); return; }
  if (P.idx < P.queue.length - 1) loadAt(P.idx + 1);
  else if (canWrap()) loadAt(0);
  else if (auto) { audio.pause(); seek(leadOf(cur())); }
}
function prev() {
  if (curTime() > leadOf(cur()) + 3 || P.idx <= 0) seek(leadOf(cur()));
  else loadAt(P.idx - 1);
}
function seek(t) {
  const it = cur();
  if (!it) return;
  t = Math.max(0, Math.min(t, curDuration() || t));
  if (P.transcoding) {
    const playing = !audio.paused;
    audio.src = sourceFor(it, t);
    if (playing) audio.play().catch(() => { });
  } else if (audio.src) audio.currentTime = t;
  updateProgress();
}
function playNext(items) {
  if (P.idx < 0) return playItems(items);
  P.queue.splice(P.idx + 1, 0, ...items);
  if (P.unshuffled) P.unshuffled.push(...items);
  renderQueue(); persistQueue();
  toast(items.length > 1 ? `${items.length} songs will play next` : 'Playing next');
}
// ------------------------------------------------------------------ swipe a song (or episode) right to add it to the queue
const SWIPE_ADD = 90;          // px past which letting go adds it
let swipe = null, swipeEnded = 0, swipedRow = null;
function swipeItem(row) {
  if (row.classList.contains('tr')) return S.lists[row.dataset.list]?.items[+row.dataset.i] || null;
  const listId = row.querySelector('[data-list]')?.dataset.list;
  return S.lists[listId]?.items.find(x => String(x.id) === row.dataset.ep) || null;
}
document.addEventListener('pointerdown', e => {
  if (e.pointerType !== 'touch' || e.isPrimary === false) return;
  const row = e.target.closest('#view .tr, #view .ep, #search-results .tr');
  if (!row || e.target.closest('input, select, textarea, .ep-actions')) return;
  swipe = { row, id: e.pointerId, x: e.clientX, y: e.clientY, dx: 0, on: false, ready: false };
}, { passive: true });
document.addEventListener('pointermove', e => {
  if (!swipe || e.pointerId !== swipe.id) return;
  const dx = e.clientX - swipe.x, dy = e.clientY - swipe.y;
  if (!swipe.on) {
    if (Math.abs(dy) > 12 || dx < -12) { swipe = null; return; }    // scrolling, or swiping the other way
    if (dx < 14 || dx < Math.abs(dy) * 1.6) return;
    swipe.on = true;
    swipe.row.classList.add('swiping');
  }
  swipe.dx = Math.max(0, Math.min(dx - 14, swipe.row.offsetWidth * 0.55));
  swipe.row.style.setProperty('--sw', swipe.dx + 'px');
  const ready = swipe.dx >= SWIPE_ADD;
  if (ready !== swipe.ready) { swipe.ready = ready; swipe.row.classList.toggle('sw-ready', ready); if (ready) navigator.vibrate?.(12); }
}, { passive: true });
function endSwipe(e) {
  if (!swipe || e.pointerId !== swipe.id) return;
  const { row, on, ready } = swipe;
  swipe = null;
  if (!on) return;
  swipeEnded = Date.now(); swipedRow = row;
  row.classList.add('sw-return'); row.classList.remove('sw-ready');
  row.style.setProperty('--sw', '0px');
  setTimeout(() => row.classList.remove('swiping', 'sw-return'), 220);
  if (ready && e.type === 'pointerup') {
    const it = swipeItem(row);
    if (it) addToQueue([it]);
  }
}
document.addEventListener('pointerup', endSwipe);
document.addEventListener('pointercancel', endSwipe);
// the tap that ends a swipe must not also play the song
document.addEventListener('click', e => {
  if (swipedRow && Date.now() - swipeEnded < 350 && swipedRow.contains(e.target)) { e.stopPropagation(); e.preventDefault(); }
}, true);

function addToQueue(items) {
  if (P.idx < 0) return playItems(items);
  P.queue.push(...items);
  if (P.unshuffled) P.unshuffled.push(...items);
  renderQueue(); persistQueue();
  toast(items.length > 1 ? `Added ${items.length} songs to queue` : 'Added to queue');
}

function saveEpisodeProgress(force = false, completed = null) {
  const it = cur();
  if (!it || it.type !== 'episode' || !audio.src) return;
  const now = Date.now();
  if (!force && now - P.lastSave < 15000) return;
  P.lastSave = now;
  const pos = curTime();
  if (pos < 1 && completed === null) return;
  const done = completed ?? (it.duration ? pos > it.duration - 30 : false);
  it.position = pos; it.completed = done;
  api(`/episodes/${it.id}/progress`, { method: 'PUT', body: { position: pos, completed: done } }).catch(() => { });
}

audio.addEventListener('play', () => {
  document.body.classList.add('playing'); markPlaying();
  // ListenBrainz: "now playing" once per song, dated from when it first started.
  const it = cur();
  if (S.me?.listenbrainz && it?.type === 'track' && !P.scrobble) {
    P.scrobble = { started: Math.floor(Date.now() / 1000), sent: false };
    api(`/tracks/${it.id}/now-playing`, { method: 'POST' }).catch(() => { });
  }
});
audio.addEventListener('pause', () => { document.body.classList.remove('playing'); saveEpisodeProgress(true); persistQueue(); });
audio.addEventListener('timeupdate', () => {
  updateProgress();
  const it = cur();
  if (!it) return;
  if (it.type === 'track' && !P.logged && (curTime() > 30 || curTime() > curDuration() / 2)) {
    P.logged = true;
    api(`/tracks/${it.id}/played`, { method: 'POST' }).catch(() => { });
  }
  // A listen counts after half the song or 4 minutes, whichever comes first (ListenBrainz's rule).
  const dur = curDuration();
  if (P.scrobble && !P.scrobble.sent && it.type === 'track' && dur >= 30 && curTime() >= Math.min(240, dur / 2)) {
    P.scrobble.sent = true;
    api(`/tracks/${it.id}/listen`, { method: 'POST', body: { started_at: P.scrobble.started } }).catch(() => { P.scrobble.sent = false; });
  }
  if (it.type === 'episode') saveEpisodeProgress();
  else if (isLong(it) && Math.abs(curTime() - (P.longSaved || 0)) >= 10) { P.longSaved = curTime(); saveLongPos(it, curTime()); }
});
function songFinished() {
  P.logged = false; P.scrobble = null;  // a song on repeat counts again
  const it = cur();
  if (isLong(it)) saveLongPos(it, 0, true);  // finished: next time it starts from the beginning
  if (it?.type === 'episode') saveEpisodeProgress(true, true);
}
let endedAt = -1;  // the song whose end was already handled (silence skipped or blended)
audio.addEventListener('ended', () => {
  if (endedAt === P.idx && !NATIVE) return;
  endedAt = P.idx;
  if (!NATIVE && smoothNext(0)) return;  // the next song was ready in the other player: straight on
  songFinished();
  if (S.sleep?.mode === 'end') { sleepDone(); return; }
  next(true);
});
// Browser only (Android does this itself): get the next song ready, blend into it, and skip a song's
// silent ending. Runs on each 'timeupdate' (about 4 times a second, also in a background tab).
function smoothTick() {
  const it = cur();
  if (NATIVE || !it || it.type !== 'track' || P.transcoding || audio.paused || seeking) return;
  const t = curTime(), end = endOf(it), left = (end - t) / (audio.playbackRate || 1);
  if (endedAt === P.idx) { if (left > 1) endedAt = -1; else return; }  // dragged back from the end
  const n = nextForHint();
  const smooth = n && n !== it && n.type === 'track' && !wantsTranscode(n) && S.sleep?.mode !== 'end';
  if (smooth && left < 30) audio.prepare(urlFor(n), leadOf(n));
  const fade = smooth ? blendFor(it, n) : 0;
  if (left > Math.max(fade, 0.15)) return;
  endedAt = P.idx;
  if (smooth && smoothNext(fade)) return;
  // nothing to blend into: end here, skipping the silent stretch
  songFinished();
  if (S.sleep?.mode === 'end') { sleepDone(); return; }
  next(true);
}
function smoothNext(fade) {
  const n = nextForHint();
  if (!n || n.type !== 'track' || n === cur() || wantsTranscode(n) || !audio.isReady?.(urlFor(n))) return false;
  songFinished();
  saveEpisodeProgress(true);
  audio.crossTo(fade, volumeFor(n));  // fires 'advanced': the queue moves on below
  return true;
}
audio.addEventListener('timeupdate', smoothTick);
audio.addEventListener('error', async () => {
  if (!audio.src || audio.src === location.href) return;
  const it = cur();
  const name = `"${it?.title || 'this file'}"`;
  if (it && NEEDS_TRANSCODE.has(it.format) && !S.me?.transcoding) return toast(`Can't play ${name} (install ffmpeg on the server to play this format)`, true);
  // Ask the server why: it explains YouTube refusals, dead podcast links and so on.
  let why = '';
  if (it) {
    try {
      const r = await fetch(urlFor(it), { headers: { Range: 'bytes=0-1' }, credentials: 'same-origin', redirect: 'manual' });
      if (r.type === 'opaqueredirect') why = "the podcast's host didn't send playable audio. Try Download in the episode's menu";
      else if (!r.ok) { try { why = (await r.json()).detail || ''; } catch { why = `HTTP ${r.status}`; } }
    } catch { why = "the server couldn't be reached"; }
  }
  toast(`Can't play ${name}${why ? ': ' + why : ''}`, true);
});

// The player moved on to the next song by itself: Android (gapless, works with the screen off) or the
// browser's second player (blended or straight on).
audio.addEventListener('advanced', () => {
  const before = cur();
  if (before?.type === 'episode') saveEpisodeProgress(true, true);
  if (P.repeat !== 'one') P.idx = P.idx < P.queue.length - 1 ? P.idx + 1 : 0;
  const now = cur();
  P.transcoding = now ? wantsTranscode(now) : false; P.offset = 0; P.logged = false; P.scrobble = null;
  renderNowPlaying();
  applyVolume();
  persistQueue(); // also hands Android the following song
});
if (NATIVE) {
  audio.addEventListener('sleep', () => sleepDone());
  audio.addEventListener('nexttrack', () => next());
  audio.addEventListener('previoustrack', () => prev());
}

const seekEl = $('#seek'), volEl = $('#volume');
const sheet = $('#np-sheet'), shSeek = $('#sh-seek');
let seeking = false;
function setRangeFill(el) { el.style.setProperty('--p', `${(el.value - el.min) / (el.max - el.min) * 100}%`); }
function updateProgress() {
  const d = curDuration(), t = curTime();
  $('#t-cur').textContent = fmt(t);
  $('#t-dur').textContent = fmt(d);
  if (!seeking) { seekEl.value = d ? Math.round(t / d * 1000) : 0; setRangeFill(seekEl); }
  if (!sheet.classList.contains('hidden')) {
    syncLyrics();
    $('#sh-cur').textContent = fmt(t); $('#sh-dur').textContent = fmt(d);
    if (!shSeeking) { shSeek.value = seekEl.value; setRangeFill(shSeek); }
  }
  if ('mediaSession' in navigator && d && isFinite(d)) {
    try { navigator.mediaSession.setPositionState({ duration: d, position: Math.min(t, d), playbackRate: audio.playbackRate }); } catch { }
  }
}
seekEl.addEventListener('input', () => { seeking = true; setRangeFill(seekEl); $('#t-cur').textContent = fmt(seekEl.value / 1000 * curDuration()); });
seekEl.addEventListener('change', () => { seeking = false; seek(seekEl.value / 1000 * curDuration()); });
volEl.value = Math.round((S.settings.volume ?? .8) * 100); S.settings.volume = volEl.value / 100; applyVolume(); setRangeFill(volEl);
volEl.addEventListener('input', () => { S.settings.volume = volEl.value / 100; audio.muted = false; applyVolume(); setRangeFill(volEl); store.set('settings', S.settings); });
$('#btn-mute').onclick = () => { audio.muted = !audio.muted; $('#btn-mute').classList.toggle('on', audio.muted); };
$('#btn-play').onclick = togglePlay;
$('#btn-next').onclick = () => next();
$('#btn-fwd30').onclick = () => seek(curTime() + 30);
$('#btn-back15').onclick = () => seek(Math.max(0, curTime() - 15));
$('#btn-prev').onclick = prev;
$('#btn-shuffle').onclick = () => setShuffle(!P.shuffle);
function syncRepeatButton() {
  $('#btn-repeat').classList.toggle('on', P.repeat !== 'off');
  $('#btn-repeat').classList.toggle('one', P.repeat === 'one');
  $('#btn-repeat').title = { off: 'Repeat is off', all: 'Repeating the list', one: 'Repeating this song' }[P.repeat];
}
syncRepeatButton();
$('#btn-repeat').onclick = () => {
  P.repeat = { off: 'all', all: 'one', one: 'off' }[P.repeat];
  S.settings.repeat = P.repeat; store.set('settings', S.settings);  // stays as you set it
  syncRepeatButton();
  persistQueue();
};
$('#btn-queue').onclick = () => { $('#queue-panel').classList.toggle('hidden'); $('#btn-queue').classList.toggle('on'); renderQueue(); };
// Podcast speed is remembered per show (a fast talker at 1×, a slow one at 1.5×); new shows start at the last speed picked.
function rateFor(it) {
  if (it?.type !== 'episode') return 1;
  return (S.settings.rates || {})[it.podcast_id] || S.settings.rate || 1;
}
$('#btn-rate').onclick = () => {
  const it = cur(); if (it?.type !== 'episode') return;
  const rates = [1, 1.25, 1.5, 1.75, 2, 0.75];
  const r = rates[(rates.indexOf(rateFor(it)) + 1) % rates.length];
  S.settings.rates = { ...(S.settings.rates || {}), [it.podcast_id]: r };
  S.settings.rate = r;
  audio.playbackRate = r; store.set('settings', S.settings);
  $('#btn-rate').textContent = r + '×';
  $('#btn-rate').title = `Playback speed for ${it.album || 'this show'}`;
};
$('#np-like').onclick = () => { const it = cur(); if (it?.type === 'track') toggleLike(it.id); };
$('#btn-sleep').onclick = e => { e.stopPropagation(); sleepMenu($('#btn-sleep')); };
$('#sh-sleep').onclick = e => { e.stopPropagation(); sleepMenu($('#sh-sleep')); };
$('#np-flag').onclick = () => { const it = cur(); if (it?.type === 'track') flagModal(it); };
$('#sh-flag').onclick = () => { const it = cur(); if (it?.type === 'track') flagModal(it); };
const isPhone = () => matchMedia('(max-width: 860px)').matches;
const goAlbum = () => { const it = cur(); if (it) location.hash = it.type === 'track' ? `#/album/${it.album_id}` : `#/podcast/${it.podcast_id}`; };
$('#np-title').onclick = () => (isPhone() ? openSheet() : goAlbum());
$('#np-sub').onclick = e => (isPhone() ? openSheet() : artistMenu(e.currentTarget));
// Artist line in the player: choose the artist or the album that's playing (or the show, for an episode).
function artistMenu(el, fromSheet = false) {
  const it = cur();
  if (!it) return;
  const go = hash => {
    if (fromSheet && history.state?.sheet) {
      // closing the view steps back in history first; navigate once that step has happened
      addEventListener('popstate', () => setTimeout(() => { location.hash = hash; }), { once: true });
      closeSheet();
    } else {
      if (fromSheet) closeSheet();
      location.hash = hash;
    }
  };
  const entries = it.type === 'track'
    ? [{ label: `Go to artist · ${it.sub}`, fn: () => go(`#/artist/${it.artist_id}`) },
       { label: `Go to album · ${it.album}`, fn: () => go(`#/album/${it.album_id}`) }]
    : [{ label: `Go to podcast · ${it.sub}`, fn: () => go(`#/podcast/${it.podcast_id}`) }];
  const r = el.getBoundingClientRect();
  showMenu(r.left, fromSheet ? r.bottom + 6 : r.top - (entries.length * 40 + 18), entries);
  $('#menu').classList.add('artist-menu');
}
$('.disc').onclick = () => openSheet();

// ------------------------------------------------------------------ now playing (turntable view)
function openSheet() {
  if (!cur() || !sheet.classList.contains('hidden')) return;
  sheet.classList.remove('hidden');
  history.pushState({ sheet: 1 }, '');
  if (S.settings.lyrics) { sheet.classList.add('lyrics'); $('#sh-lyrics-btn').classList.add('on'); }
  renderSheet();
}
function closeSheet(fromHistory = false) {
  if (sheet.classList.contains('hidden')) return;
  sheet.classList.add('hidden');
  if (!fromHistory && history.state?.sheet) history.back();
}
window.addEventListener('popstate', () => closeSheet(true));
function syncSheet() {
  for (const b of $$('[data-proxy]', sheet)) {
    const src = document.getElementById(b.dataset.proxy);
    if (!src) continue;
    b.classList.toggle('on', src.classList.contains('on'));
    b.classList.toggle('one', src.classList.contains('one'));
    if (b.id === 'sh-rate') { b.textContent = src.textContent; b.classList.toggle('hidden', src.classList.contains('hidden')); }
  }
}
// ------------------------------------------------------------------ lyrics
const LY = { id: null, lines: null, idx: -1, userScroll: 0 };
function parseLrc(text) {
  const out = [];
  for (const raw of (text || '').split(/\r?\n/)) {
    const stamps = [...raw.matchAll(/\[(\d{1,3}):(\d{2})(?:[.:](\d{1,3}))?\]/g)];
    if (!stamps.length) continue;
    const words = raw.replace(/\[[^\]]*\]/g, '').trim();
    for (const m of stamps) out.push({ t: +m[1] * 60 + +m[2] + (m[3] ? +('0.' + m[3].padStart(2, '0')) : 0), text: words });
  }
  return out.sort((a, b) => a.t - b.t);
}
function lyricsOpen() { return sheet.classList.contains('lyrics'); }
function toggleLyrics(on = !lyricsOpen()) {
  sheet.classList.toggle('lyrics', on);
  $('#sh-lyrics-btn').classList.toggle('on', on);
  S.settings.lyrics = on; store.set('settings', S.settings);
  if (on) loadLyrics(cur(), true);
}
const lyKey = it => it ? `${it.type}:${it.id}` : null;
async function loadChapters(it, force) {
  const box = $('#sh-lyrics');
  if (LY.id === lyKey(it) && !force) return;
  LY.id = lyKey(it); LY.lines = null; LY.idx = -1;
  box.innerHTML = '<p class="ly-note">Looking for chapters…</p>';
  let r;
  try { r = await api(`/episodes/${it.id}/chapters`, { quiet: true }); } catch { r = { chapters: [] }; }
  if (lyKey(cur()) !== LY.id || !lyricsOpen()) return;
  const ch = r.chapters || [];
  if (!ch.length) {
    box.innerHTML = '<p class="ly-note">This episode has no chapters.</p><p class="ly-note small">Shows that mark chapters in their feed or file show them here.</p>';
    return;
  }
  LY.lines = ch.map(c => ({ t: c.start, text: c.title }));
  box.innerHTML = '<div class="ly-pad"></div>' + ch.map((c, i) =>
    `<p class="ly-line chapter" data-i="${i}"><span class="ch-time">${fmt(c.start)}</span>${esc(c.title)}</p>`).join('') + '<div class="ly-pad"></div>';
  box.scrollTop = 0;
  syncLyrics(true);
}
async function loadLyrics(it, force = false) {
  const box = $('#sh-lyrics');
  if (!lyricsOpen()) return;
  if (it?.type === 'episode') return loadChapters(it, force);
  if (!it || it.type !== 'track') { LY.id = null; LY.lines = null; box.innerHTML = '<p class="ly-note">Lyrics are shown for songs.</p>'; return; }
  if (LY.id === lyKey(it) && !force) return;
  if (LY.id === lyKey(it) && LY.lines !== undefined && box.children.length && !box.querySelector('.ly-retry')) return;
  LY.id = lyKey(it); LY.lines = null; LY.idx = -1;
  box.innerHTML = '<p class="ly-note">Looking for lyrics…</p>';
  let r;
  try { r = await api(`/tracks/${it.id}/lyrics`); } catch (e) { r = { status: 'error', message: e.message }; }
  if (lyKey(cur()) !== LY.id || !lyricsOpen()) return;
  if (r.status === 'busy' || r.status === 'error') {
    LY.id = null;
    box.innerHTML = `<p class="ly-note">${esc(r.status === 'busy' ? 'The lyrics service is busy right now.' : r.message || "Couldn't load lyrics.")}</p>
      <p class="ly-note"><button class="btn small ly-retry">Try again</button></p>`;
    box.querySelector('.ly-retry').onclick = () => loadLyrics(cur(), true);
    return;
  }
  const credit = r.source === 'lrclib' ? '<p class="ly-credit">Lyrics from LRCLIB</p>' : '';
  if (r.synced) {
    LY.lines = parseLrc(r.synced);
    box.innerHTML = '<div class="ly-pad"></div>' + LY.lines.map((l, i) => `<p class="ly-line${l.text ? '' : ' gap'}" data-i="${i}">${esc(l.text) || '♪'}</p>`).join('') + credit + '<div class="ly-pad"></div>';
    box.scrollTop = 0;
    syncLyrics(true);
  } else if (r.plain) {
    box.innerHTML = `<div class="ly-plain">${esc(r.plain).replace(/\n/g, '<br>')}</div><p class="ly-note">These lyrics aren't timed to the song.</p>${credit}`;
  } else if (r.instrumental) {
    box.innerHTML = '<p class="ly-note big">♪ Instrumental</p>';
  } else {
    box.innerHTML = `<p class="ly-note">No lyrics found for this song.</p>
      <p class="ly-note small">Put a <code>.lrc</code> file with the same name next to the song file to add your own.</p>`;
  }
}
function syncLyrics(jump = false) {
  if (!LY.lines || !lyricsOpen() || LY.id !== lyKey(cur())) return;
  const t = curTime() + 0.2;
  let i = -1;
  for (let k = 0; k < LY.lines.length && LY.lines[k].t <= t; k++) i = k;
  if (i === LY.idx && !jump) return;
  const box = $('#sh-lyrics');
  box.querySelector('.ly-line.now')?.classList.remove('now');
  LY.idx = i;
  const el = i >= 0 ? box.querySelector(`.ly-line[data-i="${i}"]`) : null;
  if (el) {
    el.classList.add('now');
    if (Date.now() - LY.userScroll > 4000) box.scrollTo({ top: el.offsetTop - box.clientHeight / 2 + el.offsetHeight / 2, behavior: jump ? 'auto' : 'smooth' });
  }
}
$('#sh-lyrics').addEventListener('click', e => {
  const line = e.target.closest('.ly-line');
  if (line && LY.lines) { LY.userScroll = 0; seek(LY.lines[+line.dataset.i].t); setTimeout(() => syncLyrics(true), 150); }
});
for (const ev of ['wheel', 'touchmove']) $('#sh-lyrics').addEventListener(ev, () => { LY.userScroll = Date.now(); }, { passive: true });
$('#sh-lyrics-btn').onclick = () => toggleLyrics();
$('#btn-lyrics').onclick = () => { if (!cur()) return; openSheet(); toggleLyrics(true); };
function renderSheet() {
  if (sheet.classList.contains('hidden')) return;
  const it = cur();
  if (!it) return closeSheet();
  $('#sh-cover').src = sized(it.cover, 640);
  $('#sh-title').textContent = it.title;
  $('#sh-sub').textContent = it.sub || '';
  $('#sh-context').textContent = it.type === 'episode' ? 'Podcast episode' : (it.album ? `From ${it.album}` : '');
  $('#sh-like').classList.toggle('hidden', it.type !== 'track');
  $('#sh-like').classList.toggle('on', !!it.liked);
  $('#sh-like').textContent = it.liked ? '♥' : '♡';
  syncFlagButtons();
  if (lyricsOpen()) loadLyrics(it);
  averageColor(sized(it.cover, 128)).then(c => { if (c) sheet.style.setProperty('--sh-glow', `rgba(${c.join(',')},.28)`); });
  syncSheet();
  updateProgress();
}
sheet.addEventListener('click', e => {
  const b = e.target.closest('[data-proxy]');
  if (b) { document.getElementById(b.dataset.proxy)?.click(); syncSheet(); }
});
$('#sh-close').onclick = () => closeSheet();
$('#sh-title').onclick = () => { closeSheet(); goAlbum(); };
$('#sh-sub').onclick = e => artistMenu(e.currentTarget, true);
$('#sh-like').onclick = () => { const it = cur(); if (it?.type === 'track') toggleLike(it.id); };
let shSeeking = false;
shSeek.addEventListener('input', () => { shSeeking = true; setRangeFill(shSeek); $('#sh-cur').textContent = fmt(shSeek.value / 1000 * curDuration()); });
shSeek.addEventListener('change', () => { shSeeking = false; seek(shSeek.value / 1000 * curDuration()); });

function renderNowPlaying() {
  const it = cur();
  if (!it) return;
  $('#np-cover').src = sized(it.cover, 128);
  $('#np-title').textContent = it.title;
  $('#np-sub').textContent = it.sub || '';
  $('#np-like').classList.toggle('hidden', it.type !== 'track');
  $('#np-like').classList.toggle('on', !!it.liked);
  $('#np-like').textContent = it.liked ? '♥' : '♡';
  syncFlagButtons();
  $('#btn-rate').classList.toggle('hidden', it.type !== 'episode');
  for (const b of $$('#btn-fwd30, #sh-fwd30, #btn-back15, #sh-back15')) b.classList.toggle('hidden', it.type !== 'episode');
  const words = it.type === 'episode' ? 'Chapters' : 'Lyrics';
  for (const b of $$('#btn-lyrics, #sh-lyrics-btn')) { b.title = words; b.setAttribute('aria-label', words); }
  $('#btn-rate').textContent = rateFor(it) + '×';
  document.title = `${it.title} · ${it.sub || ''}`;
  if ('mediaSession' in navigator) {
    navigator.mediaSession.metadata = new MediaMetadata({
      title: it.title, artist: it.sub || '', album: it.album || '',
      artwork: [{ src: new URL(sized(it.cover, 640), location.href).href, sizes: '640x640', type: 'image/jpeg' }],
    });
  }
  markPlaying();
  updateProgress();
  renderSheet();
  if (!$('#queue-panel').classList.contains('hidden')) renderQueue();
}
function markPlaying() {
  const it = cur();
  $$('.tr.playing').forEach(r => r.classList.remove('playing'));
  if (it?.type === 'track') $$(`.tr[data-id="${it.id}"]`).forEach(r => r.classList.add('playing'));
}

if ('mediaSession' in navigator) {
  const ms = navigator.mediaSession;
  ms.setActionHandler('play', () => audio.play());
  ms.setActionHandler('pause', () => audio.pause());
  ms.setActionHandler('previoustrack', prev);
  ms.setActionHandler('nexttrack', () => next());
  try { ms.setActionHandler('seekto', d => seek(d.seekTime)); } catch { }
  try { ms.setActionHandler('seekbackward', d => seek(curTime() - (d.seekOffset || 15))); } catch { }
  try { ms.setActionHandler('seekforward', d => seek(curTime() + (d.seekOffset || 30))); } catch { }
}

function updateUpNext() {
  const el = $('#sh-next'); if (!el) return;
  const nx = P.repeat === 'one' ? null : P.queue[P.idx + 1] || (P.repeat === 'all' ? P.queue[0] : null);
  el.classList.toggle('hidden', !nx || P.idx < 0);
  if (nx) el.innerHTML = `<span>Up next</span><b class="ellipsis">${esc(nx.title)}</b><span class="ellipsis muted">${esc(nx.sub || '')}</span>`;
}
function persistQueue() {
  updateUpNext();
  store.set('queue', { queue: P.queue.slice(0, 1000), idx: P.idx, pos: curTime(), shuffle: P.shuffle, repeat: P.repeat,
    offset: P.offset, transcoding: P.transcoding });
  if (NATIVE && audio.src) NATIVE.setNext(JSON.stringify(nativeNext()));
  if (P.idx >= 0 && (P.idx !== stateSentIdx || P.queue.length !== stateSentLen)) stateDirty = true;
  syncState();
}
window.addEventListener('pagehide', () => { persistQueue(); syncState(true); saveEpisodeProgress(true); });

// ------------------------------------------------------------------ pick up where you left off, on any device
const DEVICE_ID = store.get('deviceId', null) || (() => {
  const id = Math.random().toString(36).slice(2) + Date.now().toString(36);
  store.set('deviceId', id);
  return id;
})();
function deviceName() {
  if (NATIVE) return 'Android app';
  const ua = navigator.userAgent;
  const b = /Edg\//.test(ua) ? 'Edge' : /Firefox\//.test(ua) ? 'Firefox' : /Chrome\//.test(ua) ? 'Chrome' : /Safari\//.test(ua) ? 'Safari' : 'a browser';
  const os = /Android/.test(ua) ? 'Android' : /iPhone|iPad/.test(ua) ? 'iPhone' : /Windows/.test(ua) ? 'Windows' : /Mac OS/.test(ua) ? 'Mac' : /Linux/.test(ua) ? 'Linux' : '';
  return os ? `${b} on ${os}` : b;
}
// Only this device's own listening is sent (a tab that's just open doesn't overwrite another device's place).
let stateTimer = null, stateLast = 0, stateDirty = false, stateSentIdx = -1, stateSentLen = 0;
function syncState(now = false) {
  clearTimeout(stateTimer);
  if (P.idx < 0 || !P.queue.length || !S.me || !stateDirty) return;
  const send = () => {
    stateDirty = false; stateSentIdx = P.idx; stateSentLen = P.queue.length;
    stateLast = Date.now();
    store.set('stateSaved', Math.floor(stateLast / 1000));
    fetch('/api/playstate', {
      method: 'PUT', keepalive: true, credentials: 'same-origin', headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ device_id: DEVICE_ID, device: deviceName(), idx: P.idx, pos: curTime(),
        items: P.queue.slice(0, 1000).map(i => ({ type: i.type, id: i.id })) }),
    }).catch(() => { });
  };
  const wait = 15000 - (Date.now() - stateLast);
  if (now || wait <= 0) send(); else stateTimer = setTimeout(send, wait);
}
audio.addEventListener('pause', () => { if (P.idx >= 0 && audio.src) { stateDirty = true; syncState(true); } });
audio.addEventListener('timeupdate', () => { if (!audio.paused) { stateDirty = true; if (Date.now() - stateLast > 15000) syncState(); } });
function timeAgo(sec) {
  const s = Date.now() / 1000 - sec;
  if (s < 90) return 'just now';
  if (s < 3600) return `${Math.round(s / 60)} min ago`;
  if (s < 86400) return plural(Math.round(s / 3600), 'hour') + ' ago';
  return plural(Math.round(s / 86400), 'day') + ' ago';
}
async function resumeCard() {
  if (!audio.paused) return '';
  let r;
  try { r = await api('/playstate', { quiet: true }); } catch { return ''; }
  if (!r.items?.length || r.device_id === DEVICE_ID) return '';
  if (r.updated <= store.get('stateSaved', 0) || r.updated <= store.get('resumeDismissed', 0)) return '';
  S.remote = r;
  const it = r.items[r.idx];
  const item = it.type === 'track' ? trackItem(it) : episodeItem(it);
  return `<div class="resume-card"><img src="${esc(sized(item.cover, 128))}" alt="">
    <div class="resume-text"><b>Pick up where you left off</b><span class="ellipsis">${esc(item.title)} · ${esc(item.sub || '')}</span>
      <small class="muted">${r.pos > 5 ? `At ${fmt(r.pos)} on` : 'On'} ${esc(r.device)}, ${timeAgo(r.updated)}</small></div>
    <button class="btn primary" data-act="resume-remote">${ICON.play} Resume</button>
    <button class="icon-btn" data-act="resume-dismiss" title="Not now">✕</button></div>`;
}
function resumeRemote() {
  const r = S.remote;
  if (!r) return;
  store.set('resumeDismissed', r.updated);
  P.queue = r.items.map(i => i.type === 'track' ? trackItem(i) : episodeItem(i));
  P.unshuffled = null;
  P.idx = r.idx;
  P.resumeAt = r.pos || 0;
  loadAt(P.idx, { startAt: P.resumeAt });
  document.querySelector('.resume-card')?.remove();
  toast(`Picked up from ${r.device}`);
}
function restoreQueue() {
  const q = store.get('queue', null);
  if (!q || !q.queue?.length) return;
  P.queue = q.queue; P.idx = Math.min(q.idx, q.queue.length - 1); P.repeat = S.settings.repeat || 'all';
  P.shuffle = !!q.shuffle; $('#btn-shuffle').classList.toggle('on', P.shuffle);
  syncRepeatButton();
  P.resumeAt = q.pos || 0;
  if (NATIVE && audio.src) { // the app kept playing while the page reloaded
    P.offset = q.offset || 0; P.transcoding = !!q.transcoding;
    if (!audio.paused) document.body.classList.add('playing');
  }
  renderNowPlaying();
  $('#t-cur').textContent = fmt(NATIVE && audio.src ? curTime() : P.resumeAt);
}

function renderQueue() {
  if (qDragging) return;  // don't pull the list out from under a finger
  const el = $('#queue-list');
  if ($('#queue-panel').classList.contains('hidden')) return;
  if (P.idx < 0 || !P.queue.length) { el.innerHTML = '<p class="muted">Your queue is empty. Play something!</p>'; return; }
  const row = (it, i) => `<div class="q-item ${i === P.idx ? 'current' : ''}" data-qi="${i}">
      ${i !== P.idx ? '<span class="q-grip" title="Drag to reorder" aria-label="Drag to reorder">⠿</span>' : ''}
      <img src="${esc(sized(it.cover, 128))}" alt="" loading="lazy"><div><span class="ellipsis">${esc(it.title)}</span><span class="ellipsis sub">${esc(it.sub)}</span></div>
      ${i !== P.idx ? `<button class="icon-btn" data-qremove="${i}" title="Remove">✕</button>` : ''}</div>`;
  const upcoming = P.queue.slice(P.idx + 1, P.idx + 201);
  el.innerHTML = `<div class="q-label">Now playing</div>${row(cur(), P.idx)}
    <div class="q-label"><span>Next up</span>${upcoming.length ? '<span class="q-links"><a href="#" data-qsave>Save as playlist</a><a href="#" data-qclear>Clear</a></span>' : ''}</div>
    ${upcoming.map((it, j) => row(it, P.idx + 1 + j)).join('') || '<p class="muted">Nothing queued.</p>'}`;
}
$('#queue-list').addEventListener('click', e => {
  const rm = e.target.closest('[data-qremove]');
  if (rm) { e.stopPropagation(); P.queue.splice(+rm.dataset.qremove, 1); renderQueue(); persistQueue(); return; }
  if (e.target.closest('[data-qclear]')) { e.preventDefault(); P.queue.splice(P.idx + 1); renderQueue(); persistQueue(); return; }
  if (e.target.closest('[data-qsave]')) {
    e.preventDefault();
    const ids = P.queue.slice(Math.max(P.idx, 0)).filter(x => x.type === 'track').map(x => x.id);
    if (ids.length) createPlaylist(ids); else toast('Only songs can go in a playlist.', true);
    return;
  }
  if (e.target.closest('.q-grip') || qDragged) return;
  const item = e.target.closest('[data-qi]');
  if (item) loadAt(+item.dataset.qi);
});

// Drag the ⠿ handle to reorder what's coming up (mouse or finger).
let qDragged = false, qDragging = false;
$('#queue-list').addEventListener('pointerdown', e => {
  const grip = e.target.closest('.q-grip'); if (!grip) return;
  e.preventDefault();
  const item = grip.closest('.q-item'), list = $('#queue-list');
  item.classList.add('q-dragging'); qDragging = true;
  let moved = false;
  const onMove = ev => {
    if (ev.pointerId !== e.pointerId) return;
    moved = true; ev.preventDefault();
    const over = document.elementFromPoint(ev.clientX, ev.clientY)?.closest('.q-item:not(.current)');
    if (over && over !== item && over.parentElement === list) {
      const r = over.getBoundingClientRect();
      list.insertBefore(item, ev.clientY < r.top + r.height / 2 ? over : over.nextSibling);
    }
    const lr = list.getBoundingClientRect();  // scroll while dragging near the edges
    if (ev.clientY < lr.top + 40) list.scrollTop -= 12; else if (ev.clientY > lr.bottom - 40) list.scrollTop += 12;
  };
  const onUp = ev => {
    if (ev.pointerId !== e.pointerId) return;
    removeEventListener('pointermove', onMove); removeEventListener('pointerup', onUp); removeEventListener('pointercancel', onUp);
    item.classList.remove('q-dragging'); qDragging = false;
    if (!moved) return renderQueue();
    qDragged = true; setTimeout(() => { qDragged = false; }, 300);  // the click after a drag isn't a tap
    const order = $$('#queue-list .q-item:not(.current)').map(x => +x.dataset.qi);
    const start = P.idx + 1, old = P.queue;
    P.queue = [...old.slice(0, start), ...order.map(i => old[i]), ...old.slice(start + order.length)];
    renderQueue(); persistQueue();
  };
  // Listen on the whole page: moving the row in the list would drop a capture on the handle.
  addEventListener('pointermove', onMove, { passive: false }); addEventListener('pointerup', onUp); addEventListener('pointercancel', onUp);
});

const SHORTCUTS = [
  ['Space', 'Play or pause'], ['← / →', 'Back or forward 10 seconds'], ['Shift + ← / →', 'Previous or next song'],
  ['↑ / ↓', 'Volume up or down'], ['M', 'Mute'], ['L', 'Like the song that\u2019s playing'], ['S', 'Shuffle on or off'],
  ['R', 'Repeat: off, all, one'], ['Q', 'Show the queue'], ['F', 'Full-screen player'], ['/', 'Search'], ['?', 'This list'],
];
function shortcutsModal() {
  openModal(`<h3>Keyboard shortcuts</h3><dl class="keylist">${SHORTCUTS.map(([k, d]) => `<dt>${k.split(' / ').map(x => x.split(' + ').map(y => `<kbd>${esc(y)}</kbd>`).join(' + ')).join(' / ')}</dt><dd>${esc(d)}</dd>`).join('')}</dl>
    <div class="modal-actions"><button class="btn primary" data-close>Done</button></div>`);
  $('#modal').onclick = e => { if (e.target.closest('[data-close]')) closeModal(); };
}
function nudgeVolume(d) {
  const v = Math.max(0, Math.min(1, (S.settings.volume ?? 1) + d));
  S.settings.volume = v; volEl.value = Math.round(v * 100); setRangeFill(volEl);
  audio.muted = false; $('#btn-mute').classList.remove('on'); applyVolume(); store.set('settings', S.settings);
  toast(`Volume ${Math.round(v * 100)}%`);
}
document.addEventListener('keydown', e => {
  if (e.target.closest('input, textarea, select, [contenteditable]') || e.ctrlKey || e.metaKey || e.altKey) return;
  const modalOpen = !$('#modal-wrap').classList.contains('hidden');
  if (e.key === 'Escape') {
    if (modalOpen) return closeModal();
    if (selCount() && $('#menu').classList.contains('hidden')) return clearSelection();
    if (!$('#menu').classList.contains('hidden')) return hideMenu();
    if (!sheet.classList.contains('hidden')) return closeSheet();
    return;
  }
  if (modalOpen) return;
  if (e.target.closest('button, a') && (e.code === 'Space' || e.key === 'Enter')) return;  // let focused buttons work
  const k = e.key.length === 1 ? e.key.toLowerCase() : e.key;
  if (e.code === 'Space') { e.preventDefault(); togglePlay(); }
  else if (e.code === 'ArrowRight' && e.shiftKey) next();
  else if (e.code === 'ArrowLeft' && e.shiftKey) prev();
  else if (e.code === 'ArrowRight') seek(curTime() + 10);
  else if (e.code === 'ArrowLeft') seek(curTime() - 10);
  else if (e.code === 'ArrowUp') { e.preventDefault(); nudgeVolume(.05); }
  else if (e.code === 'ArrowDown') { e.preventDefault(); nudgeVolume(-.05); }
  else if (k === '/') { e.preventDefault(); $('#search-input').focus(); }
  else if (k === '?') shortcutsModal();
  else if (k === 'm') $('#btn-mute').click();
  else if (k === 'l') $('#np-like').click();
  else if (k === 's') { $('#btn-shuffle').click(); toast(P.shuffle ? 'Shuffle on' : 'Shuffle off'); }
  else if (k === 'r') { $('#btn-repeat').click(); toast({ off: 'Repeat off', all: 'Repeating the list', one: 'Repeating this song' }[P.repeat]); }
  else if (k === 'q') $('#btn-queue').click();
  else if (k === 'f') { if (!sheet.classList.contains('hidden')) closeSheet(); else if (cur()) openSheet(); }
});

// broken artwork (dead feed images etc.) -> neutral placeholder
document.addEventListener('error', e => {
  const img = e.target;
  if (img.tagName === 'IMG' && !img.dataset.fellBack) { img.dataset.fellBack = 1; img.src = '/static/fallback.svg'; }
}, true);

// ------------------------------------------------------------------ likes & playlists
async function toggleLike(trackId) {
  const liked = !findLiked(trackId);
  try {
    await api(`/likes/${trackId}`, { method: liked ? 'PUT' : 'DELETE' });
    setLikedEverywhere(trackId, liked);
    toast(liked ? 'Added to Liked Songs' : 'Removed from Liked Songs');
  } catch (e) { toast(e.message, true); }
}
function findLiked(id) {
  for (const l of Object.values(S.lists)) { const t = l.items.find(x => x.type === 'track' && x.id === id); if (t) return t.liked; }
  const q = P.queue.find(x => x.type === 'track' && x.id === id);
  return q ? q.liked : false;
}
function setLikedEverywhere(id, liked) {
  Object.values(S.lists).forEach(l => l.items.forEach(x => { if (x.type === 'track' && x.id === id) x.liked = liked; }));
  P.queue.forEach(x => { if (x.type === 'track' && x.id === id) x.liked = liked; });
  $$(`.tr[data-id="${id}"] .heart`).forEach(b => { b.classList.toggle('on', liked); b.textContent = liked ? '♥' : '♡'; });
  renderNowPlaying();
}
async function loadPlaylists() {
  S.playlists = await api('/playlists');
  const side = $('#side-playlists');
  if (side) side.innerHTML = S.playlists.map(p => `<a class="side-item" href="#/playlist/${p.id}" data-pl="${p.id}">
    <img src="${playlistCover(p, 128)}" alt="" loading="lazy"><span>${esc(p.name)}</span></a>`).join('');
  highlightNav();
}
async function createPlaylist(trackIds = []) {
  const name = await promptModal('New playlist', 'Playlist name', `My Playlist #${S.playlists.length + 1}`);
  if (!name) return null;
  const p = await api('/playlists', { method: 'POST', body: { name } });
  if (trackIds.length) await api(`/playlists/${p.id}/tracks`, { method: 'POST', body: { track_ids: trackIds } });
  await loadPlaylists();
  toast(trackIds.length ? `Added to ${name}` : `Created ${name}`);
  return p;
}
async function addToPlaylistModal(trackIds) {
  const lists = S.playlists.filter(p => !p.smart);
  openModal(`<h3>Add to playlist</h3><div class="modal-list">
    <button data-pick="new"><span class="liked-art" style="background:var(--raised)">+</span><b>New playlist</b></button>
    ${lists.map(p => `<button data-pick="${p.id}"><img src="${playlistCover(p, 128)}" alt=""><span>${esc(p.name)}<br><small class="muted">${plural(p.track_count, 'song')}</small></span></button>`).join('')}
    </div><div class="modal-actions"><button class="btn" data-close>Cancel</button></div>`);
  $('#modal').onclick = async e => {
    const b = e.target.closest('[data-pick]');
    if (e.target.closest('[data-close]')) return closeModal();
    if (!b) return;
    closeModal();
    if (b.dataset.pick === 'new') return createPlaylist(trackIds);
    addTracksTo(+b.dataset.pick, trackIds);
  };
}
// Adds songs, asking first if they're already in the playlist (like Spotify's "Already added").
async function addTracksTo(pid, trackIds) {
  try {
    const r = await api(`/playlists/${pid}/tracks`, { method: 'POST', body: { track_ids: trackIds } });
    if (r.duplicates && !r.added) {
      const one = trackIds.length === 1;
      if (await confirmModal('Already added', one ? `This song is already in “${r.name}”.` : `These songs are already in “${r.name}”.`, 'Add anyway')) {
        await api(`/playlists/${pid}/tracks`, { method: 'POST', body: { track_ids: trackIds, allow_duplicates: true } });
        toast(`Added to ${r.name}`);
      }
    } else if (r.duplicates) {
      toast(`Added ${plural(r.added, 'song')} to ${r.name}. Skipped ${r.duplicates} already there.`);
    } else toast(`Added to ${r.name}`);
    loadPlaylists();
  } catch (err) { toast(err.message, true); }
}
function playlistCover(p, size) {
  // Smart playlists change without being edited (new songs, daily shuffle), so their cover follows the date too.
  const v = `${p.updated || ''}-${p.track_count ?? ''}${p.smart ? '-' + new Date().toDateString().replace(/ /g, '') : ''}`;
  return `/api/covers/playlist/${p.id}?v=${v}&s=${size}`;
}

// ------------------------------------------------------------------ smart playlists
const SMART_OPS = { contains: 'contains', not_contains: 'doesn’t contain', is: 'is', is_not: 'is not', starts: 'starts with',
  eq: 'is', gte: 'is at least', lte: 'is at most', within: 'in the last', not_within: 'not in the last' };
const SMART_SORTS = { random: 'Shuffled (new order each day)', added: 'Recently added first', plays: 'Most played first',
  recent: 'Recently played first', title: 'Title', artist: 'Artist', year: 'Oldest first', year_desc: 'Newest first' };
const SMART_PRESETS = [
  ['Never played', { conditions: [{ field: 'plays', op: 'eq', value: 0 }], sort: 'random', limit: 100 }],
  ['Recently added', { conditions: [{ field: 'added', op: 'within', value: 30 }], sort: 'added', limit: 0 }],
  ['Most played', { conditions: [{ field: 'plays', op: 'gte', value: 3 }], sort: 'plays', limit: 50 }],
  ['Forgotten favourites', { conditions: [{ field: 'liked', op: 'is', value: true }, { field: 'last_played', op: 'not_within', value: 90 }], sort: 'random', limit: 50 }],
];
let smartOpts = null;
function smartRow(c, i) {
  const f = smartOpts.fields.find(x => x.key === c.field) || smartOpts.fields[0];
  const ops = f.ops.map(o => `<option value="${o}" ${o === c.op ? 'selected' : ''}>${SMART_OPS[o]}</option>`).join('');
  let val;
  if (f.kind === 'bool') val = `<select class="field" data-k="value"><option value="1" ${c.value !== false ? 'selected' : ''}>Yes</option><option value="0" ${c.value === false ? 'selected' : ''}>No</option></select>`;
  else if (f.kind === 'text') val = `<input class="field" data-k="value" value="${esc(c.value ?? '')}" ${c.field === 'genre' ? 'list="smart-genres"' : ''} placeholder="${esc(f.label.toLowerCase())}">`;
  else val = `<span class="sm-num"><input class="field" data-k="value" type="number" min="0" step="1" inputmode="numeric" value="${esc(c.value ?? '')}">${f.kind === 'days' ? '<small>days</small>' : ''}</span>`;
  return `<div class="sm-rule${f.kind === 'bool' ? ' bool' : ''}" data-i="${i}">
    <select class="field" data-k="field">${smartOpts.fields.map(x => `<option value="${x.key}" ${x.key === f.key ? 'selected' : ''}>${esc(x.label)}</option>`).join('')}</select>
    ${f.kind === 'bool' ? '' : `<select class="field" data-k="op">${ops}</select>`}${val}
    <button type="button" class="icon-btn sm-del" data-del="${i}" title="Remove this rule" aria-label="Remove this rule">✕</button></div>`;
}
async function smartEditor(existing = null) {
  smartOpts = smartOpts || await api('/smart/options');
  let rules = existing ? JSON.parse(JSON.stringify(existing.rules)) : { match: 'all', conditions: [{ field: 'genre', op: 'contains', value: '' }], sort: 'random', limit: 100 };
  openModal(`<form id="smart-form"><h3>${existing ? 'Edit smart playlist' : 'New smart playlist'}</h3>
    <p class="muted sm-intro">Pick rules and Waveshelf keeps the playlist filled with every song that fits, including ones you add later.</p>
    ${existing ? '' : `<div class="sm-presets">${SMART_PRESETS.map(([n], i) => `<button type="button" class="chip small" data-preset="${i}">${esc(n)}</button>`).join('')}</div>`}
    <label class="ed-field">Name<input class="field" name="name" required value="${esc(existing?.name || 'Smart playlist')}"></label>
    <div class="sm-match">Songs that match <select class="field" name="match"><option value="all">all</option><option value="any">any</option></select> of these rules:</div>
    <div id="sm-rules"></div>
    <button type="button" class="btn small" id="sm-add">+ Add rule</button>
    <div class="sm-bottom"><label class="ed-field">Order<select class="field" name="sort">${Object.entries(SMART_SORTS).map(([k, l]) => `<option value="${k}">${l}</option>`).join('')}</select></label>
      <label class="ed-field">At most<span class="sm-num"><input class="field" name="limit" type="number" min="0" max="${smartOpts.max_limit}" placeholder="No limit"><small>songs</small></span></label></div>
    <p class="sm-preview muted" id="sm-preview" aria-live="polite">&nbsp;</p>
    <datalist id="smart-genres">${smartOpts.genres.map(g => `<option value="${esc(g)}">`).join('')}</datalist>
    <div class="modal-actions"><button type="button" class="btn" data-close>Cancel</button><button class="btn primary">${existing ? 'Save' : 'Create'}</button></div></form>`);
  const form = $('#smart-form');
  const draw = () => {
    $('#sm-rules').innerHTML = rules.conditions.map(smartRow).join('');
    form.match.value = rules.match; form.sort.value = rules.sort; form.limit.value = rules.limit || '';
    preview();
  };
  const read = () => {
    $$('#sm-rules .sm-rule').forEach(el => {
      const c = rules.conditions[+el.dataset.i];
      c.field = el.querySelector('[data-k=field]').value;
      const op = el.querySelector('[data-k=op]'); c.op = op ? op.value : 'is';
      const v = el.querySelector('[data-k=value]');
      const kind = smartOpts.fields.find(x => x.key === c.field).kind;
      c.value = kind === 'bool' ? v.value === '1' : v.value;
    });
    rules.match = form.match.value; rules.sort = form.sort.value; rules.limit = +form.limit.value || 0;
  };
  let timer = 0, seq = 0;
  const preview = () => {
    clearTimeout(timer);
    timer = setTimeout(async () => {
      read(); const mine = ++seq;
      const out = $('#sm-preview');
      if (rules.conditions.some(c => c.value === '' || c.value == null)) { out.textContent = 'Fill in each rule to see which songs fit.'; return; }
      try {
        const r = await api('/smart/preview', { method: 'POST', body: { rules } });
        if (mine !== seq || !$('#sm-preview')) return;
        out.innerHTML = r.count ? `<b>${plural(r.count, 'song')}</b>${r.duration ? `, ${fmtLong(r.duration)}` : ''}. ${r.sample.slice(0, 3).map(t => `${esc(t.title)} <span class="muted">by ${esc(t.artist)}</span>`).join(', ')}${r.count > 3 ? '…' : ''}`
          : 'No songs fit these rules yet.';
      } catch (err) { if (mine === seq) out.textContent = err.message; }
    }, 250);
  };
  form.oninput = preview;
  form.onchange = e => {
    const sel = e.target.closest('[data-k=field]');
    if (sel) {  // a different field needs different choices
      read(); const c = rules.conditions[+sel.closest('.sm-rule').dataset.i];
      const f = smartOpts.fields.find(x => x.key === c.field);
      c.op = f.ops[0]; c.value = f.kind === 'bool' ? true : f.kind === 'days' ? 30 : f.kind === 'number' ? '' : '';
      draw();
    } else preview();
  };
  form.onclick = e => {
    if (e.target.closest('[data-close]')) return closeModal();
    const del = e.target.closest('[data-del]');
    if (del) { read(); rules.conditions.splice(+del.dataset.del, 1); if (!rules.conditions.length) rules.conditions.push({ field: 'genre', op: 'contains', value: '' }); return draw(); }
    if (e.target.closest('#sm-add')) { read(); rules.conditions.push({ field: 'artist', op: 'contains', value: '' }); draw(); $$('#sm-rules .sm-rule input')[rules.conditions.length - 1]?.focus(); return; }
    const pre = e.target.closest('[data-preset]');
    if (pre) { const [n, r] = SMART_PRESETS[+pre.dataset.preset]; rules = JSON.parse(JSON.stringify({ match: 'all', ...r })); form.name.value = n; draw(); }
  };
  form.onsubmit = async e => {
    e.preventDefault(); read();
    const name = form.name.value.trim() || 'Smart playlist';
    try {
      if (existing) {
        await api(`/playlists/${existing.id}/rules`, { method: 'PUT', body: { rules } });
        if (name !== existing.name) await api(`/playlists/${existing.id}`, { method: 'PATCH', body: { name } });
        closeModal(); toast('Smart playlist updated'); await loadPlaylists(); route();
      } else {
        const p = await api('/playlists', { method: 'POST', body: { name, rules } });
        closeModal(); toast(`Created ${name}`); await loadPlaylists(); location.hash = `#/playlist/${p.id}`;
      }
    } catch (err) { $('#sm-preview').textContent = err.message; $('#sm-preview').classList.add('error'); }
  };
  draw();
}

function describeRules(r) {
  if (!r?.conditions) return '';
  const label = { title: 'title', artist: 'artist', album: 'album', genre: 'genre', year: 'year', plays: 'times played', duration: 'length (min)',
    added: 'added', last_played: 'last played', liked: 'liked' };
  const parts = r.conditions.map(c => c.field === 'liked' ? (c.value ? 'liked' : 'not liked')
    : `${label[c.field]} ${SMART_OPS[c.op]} ${c.op === 'within' || c.op === 'not_within' ? `${c.value} days` : `“${c.value}”`}`.replace(/“(\d+(?:\.\d+)?)”/, '$1'));
  return `Songs where ${parts.join(r.match === 'any' ? ', or ' : ', and ')}.${r.limit ? ` Up to ${r.limit}.` : ''}`;
}

// History: one list per day, newest first.
function historyDay(ts) {
  const d = new Date(ts * 1000), today = new Date(); today.setHours(0, 0, 0, 0);
  const days = Math.round((today - new Date(d.getFullYear(), d.getMonth(), d.getDate())) / 864e5);
  if (days === 0) return 'Today';
  if (days === 1) return 'Yesterday';
  if (days < 7) return d.toLocaleDateString([], { weekday: 'long' });
  return d.toLocaleDateString([], { weekday: 'long', month: 'long', day: 'numeric', ...(d.getFullYear() !== today.getFullYear() ? { year: 'numeric' } : {}) });
}
function historyGroups(items, skipFirstHeading = null) {
  const groups = [];
  for (const it of items) {
    const day = historyDay(it.played_at);
    if (!groups.length || groups[groups.length - 1].day !== day) groups.push({ day, items: [] });
    groups[groups.length - 1].items.push(it);
  }
  return groups.map((g, i) => `${i === 0 && g.day === skipFirstHeading ? '' : `<h2 class="hist-day">${esc(g.day)}</h2>`}
    ${trackList(g.items)}`).join('');
}

// ------------------------------------------------------------------ playlist files
function importPlaylistFile() {
  const input = document.createElement('input');
  input.type = 'file'; input.accept = '.m3u,.m3u8,audio/x-mpegurl,audio/mpegurl,text/plain';
  input.onchange = async () => {
    const f = input.files[0]; if (!f) return;
    if (f.size > 2e6) return toast('That file is too big for a playlist (2 MB at most).', true);
    try {
      const text = await f.text();
      const name = f.name.replace(/\.m3u8?$/i, '');
      const r = await api('/playlists/import', { method: 'POST', body: { text, name } });
      await loadPlaylists();
      // Moving to the new playlist closes open dialogs, so show the report once the move has started.
      await new Promise(res => { addEventListener('hashchange', () => setTimeout(res), { once: true }); location.hash = `#/playlist/${r.id}`; });
      if (r.missing_count) {
        openModal(`<h3>Imported ${esc(r.name)}</h3><p>Found ${plural(r.added, 'song')}. ${plural(r.missing_count, 'song')} ${r.missing_count === 1 ? 'isn’t' : 'aren’t'} in your library:</p>
          <ul class="sm-missing">${r.missing.map(m => `<li>${esc(m)}</li>`).join('')}${r.missing_count > r.missing.length ? `<li class="muted">and ${r.missing_count - r.missing.length} more</li>` : ''}</ul>
          <div class="modal-actions"><button class="btn primary" data-close>OK</button></div>`);
        $('#modal').onclick = e => { if (e.target.closest('[data-close]')) closeModal(); };
      } else toast(`Imported ${r.name}: ${plural(r.added, 'song')}`);
    } catch (err) { toast(err.message, true); }
  };
  input.click();
}

// ------------------------------------------------------------------ modal / menu
function openModal(html) { $('#modal').innerHTML = html; $('#modal-wrap').classList.remove('hidden'); }
function closeModal() { if (typeof stopPreview === 'function') stopPreview(); $('#modal-wrap').classList.add('hidden'); $('#modal').innerHTML = ''; $('#modal').onclick = null; }
$('#modal-wrap').addEventListener('mousedown', e => { if (e.target.id === 'modal-wrap') closeModal(); });
function promptModal(title, label, value = '') {
  return new Promise(resolve => {
    openModal(`<h3>${esc(title)}</h3><form id="pm"><input class="field" name="v" placeholder="${esc(label)}" value="${esc(value)}" required>
      <div class="modal-actions"><button type="button" class="btn" data-close>Cancel</button><button class="btn primary">Save</button></div></form>`);
    const input = $('#pm input'); input.focus(); input.select();
    $('#pm').onsubmit = e => { e.preventDefault(); const v = input.value.trim(); closeModal(); resolve(v || null); };
    $('#modal').onclick = e => { if (e.target.closest('[data-close]')) { closeModal(); resolve(null); } };
  });
}
function newPasswordModal(id, name) {
  openModal(`<h3>New password for ${esc(name)}</h3><p class="muted">They'll be signed out everywhere and can sign in with this password.</p>
    <form id="npw"><input class="field" name="pw" type="text" minlength="6" required placeholder="New password (6+ characters)" autocomplete="off">
    <div class="modal-actions"><button type="button" class="btn" data-close>Cancel</button><button class="btn primary">Set password</button></div></form>`);
  $('#npw input').focus();
  $('#npw').onsubmit = async e => {
    e.preventDefault();
    try { await api('/admin/users/' + id, { method: 'PATCH', body: { password: e.target.pw.value } }); closeModal(); toast(`New password set for ${name}`); }
    catch (err) { toast(err.message, true); }
  };
}
function confirmModal(title, text, okLabel = 'Delete') {
  return new Promise(resolve => {
    openModal(`<h3>${esc(title)}</h3><p class="muted">${esc(text)}</p><div class="modal-actions">
      <button class="btn" data-no>Cancel</button><button class="btn primary" data-yes>${esc(okLabel)}</button></div>`);
    $('#modal').onclick = e => {
      if (e.target.closest('[data-yes]')) { closeModal(); resolve(true); }
      else if (e.target.closest('[data-no]')) { closeModal(); resolve(false); }
    };
  });
}
function showMenu(x, y, entries, opts = {}) {
  const m = $('#menu');
  m.innerHTML = entries.map((en, i) => en === '-' ? '<hr>' : `<button data-mi="${i}">${esc(en.label)}</button>`).join('');
  m.classList.remove('hidden');
  const r = m.getBoundingClientRect();
  if (opts.above) y -= r.height;  // open upwards from a button near the bottom
  m.style.left = Math.min(x, innerWidth - r.width - 8) + 'px';
  m.style.top = Math.max(8, Math.min(y, innerHeight - r.height - 8)) + 'px';
  m.onclick = e => { const b = e.target.closest('[data-mi]'); if (b) { hideMenu(); entries[+b.dataset.mi].fn(); } };
}
function hideMenu() { $('#menu').classList.add('hidden'); $('#menu').classList.remove('artist-menu'); }
document.addEventListener('mousedown', e => { if (!e.target.closest('#menu')) hideMenu(); });
window.addEventListener('resize', hideMenu);

// ------------------------------------------------------------------ edit song details (admins)
async function editModal(trackId) {
  let d;
  try { d = await api(`/tracks/${trackId}/details`); } catch (e) { return toast(e.message, true); }
  const ed = d.edited?.fields || {};
  const field = (key, label, value, { type = 'text', fromFile = null, list = null, wide = false, min = null } = {}) =>
    `<label class="ed-field${wide ? ' wide' : ''}"><span>${label}${ed[key] !== undefined ? ' <i class="ed-mark">edited</i>' : ''}</span>
      <input class="field" name="${key}" type="${type}" value="${esc(value ?? '')}" ${type === 'number' ? `min="${min ?? 1}" inputmode="numeric"` : ''} ${list ? `list="${list}"` : ''} autocomplete="off">
      ${fromFile && fromFile !== value ? `<small class="muted">In the file: ${esc(fromFile)}</small>` : ''}</label>`;
  openModal(`<h3>Edit song details</h3>
    <p class="muted ed-path" title="${esc(d.path)}">${esc(d.path.split('/').slice(-3).join('/'))}</p>
    <form id="edit-form" class="ed-grid">
      ${field('title', 'Title', d.title, { fromFile: d.tag_title, wide: true })}
      ${field('artist', 'Artist', d.artist, { fromFile: d.tag_artist, wide: true })}
      ${field('album', 'Album', d.album, { fromFile: d.tag_album })}
      ${field('album_artist', 'Album artist', d.album_artist)}
      ${field('track_no', 'Track', d.track_no, { type: 'number' })}
      ${field('disc_no', 'Disc', d.disc_no, { type: 'number' })}
      ${field('year', 'Year', d.year, { type: 'number', min: 1000 })}
      ${field('genre', 'Genre', d.genre, { list: 'ed-genres' })}
      <datalist id="ed-genres">${d.genres.map(g => `<option value="${esc(g)}">`).join('')}</datalist>
      <p class="muted ed-note">Changes are kept by Waveshelf (your music files aren't modified) and stay through rescans and online lookups.${d.edited?.by ? ` Last edited by ${esc(d.edited.by)} ${timeAgo(d.edited.updated)}.` : ''}</p>
      <div class="modal-actions ed-actions">${d.edited?.fields ? '<button type="button" class="btn" data-reset>Use the file\'s tags</button>' : ''}
        <span class="spacer"></span><button type="button" class="btn" data-close>Cancel</button><button class="btn primary">Save</button></div>
    </form>`);
  const form = $('#edit-form');
  const initial = Object.fromEntries(new FormData(form));
  $('#modal').onclick = async e => {
    if (e.target.closest('[data-close]')) return closeModal();
    if (e.target.closest('[data-reset]')) {
      try { await api(`/tracks/${trackId}/details`, { method: 'DELETE' }); } catch (err) { return toast(err.message, true); }
      closeModal(); toast("Back to the file's own tags"); afterEdit(trackId);
    }
  };
  form.onsubmit = async e => {
    e.preventDefault();
    const now = Object.fromEntries(new FormData(form));
    const changed = Object.fromEntries(Object.entries(now).filter(([k, v]) => v.trim() !== (initial[k] || '').trim()));
    if (!Object.keys(changed).length) return closeModal();
    try { await api(`/tracks/${trackId}/details`, { method: 'PUT', body: changed }); }
    catch (err) { return toast(err.message, true); }
    closeModal(); toast('Song details saved'); afterEdit(trackId);
  };
}
async function afterEdit(trackId) {
  // refresh the song wherever it's showing: the queue, the player and the current page
  try {
    const fresh = await api(`/tracks/${trackId}`);
    for (let i = 0; i < P.queue.length; i++) if (P.queue[i].type === 'track' && P.queue[i].id === trackId) P.queue[i] = { ...P.queue[i], ...trackItem(fresh) };
    renderNowPlaying(); persistQueue();
  } catch { }
  delete S.flags[trackId]; syncFlagButtons();
  route();
}
// ------------------------------------------------------------------ flag a song for fixing
S.flags = {};
function syncFlagButtons() {
  const it = cur();
  const isTrack = it?.type === 'track';
  const flagged = isTrack && !!S.flags[it.id];
  for (const id of ['#np-flag', '#sh-flag']) {
    const b = $(id);
    if (!b) continue;
    b.classList.toggle('hidden', !isTrack);
    b.classList.toggle('on', flagged);
    b.title = flagged ? 'You flagged this song (click to change)' : 'Flag a problem with this song';
  }
}
async function flagModal(it) {
  S.flagReasons = S.flagReasons || await api('/flags/reasons');
  const had = S.flags[it.id];
  const pick = had?.reason || '';
  openModal(`<h3>What's wrong with this song?</h3>
    <p class="muted flag-song"><b>${esc(it.title)}</b> · ${esc(it.sub || '')}${it.album ? ` · ${esc(it.album)}` : ''}</p>
    <form id="flag-form"><div class="flag-reasons">${Object.entries(S.flagReasons).map(([k, label]) =>
      `<label class="flag-reason"><input type="radio" name="reason" value="${k}" ${k === pick ? 'checked' : ''} required><span>${esc(label)}</span></label>`).join('')}</div>
      <textarea class="field" name="note" rows="3" maxlength="500" placeholder="Details (optional), e.g. the right title or artist">${esc(had?.note || '')}</textarea>
      <p class="muted flag-help">Flagged songs are listed in a text file on the server so they can be fixed.</p>
      <div class="modal-actions">${had ? '<button type="button" class="btn" data-unflag>Remove flag</button>' : ''}
        <button type="button" class="btn" data-close>Cancel</button><button class="btn primary">${had ? 'Update flag' : 'Flag song'}</button></div></form>`);
  $('#modal').onclick = async e => {
    if (e.target.closest('[data-close]')) return closeModal();
    if (e.target.closest('[data-unflag]')) {
      await api(`/tracks/${it.id}/flag`, { method: 'DELETE' });
      delete S.flags[it.id]; syncFlagButtons(); closeModal(); toast('Flag removed');
    }
  };
  $('#flag-form').onsubmit = async e => {
    e.preventDefault();
    const f = e.target;
    try {
      const r = await api(`/tracks/${it.id}/flag`, { method: 'PUT', body: { reason: f.reason.value, note: f.note.value } });
      S.flags[it.id] = { reason: r.reason, note: r.note };
      syncFlagButtons(); closeModal(); toast(had ? 'Flag updated' : 'Thanks, the song is flagged for fixing');
    } catch (err) { toast(err.message, true); }
  };
}
// ------------------------------------------------------------------ selecting several songs
// Ctrl/Cmd-click adds a song, Shift-click a range; on phones "Select" in a song's menu starts it and taps add more.
const SEL = { list: null, idx: new Set(), anchor: -1 };
const selCount = () => SEL.idx.size;
function selItems() {
  const l = S.lists[SEL.list];
  return l ? [...SEL.idx].sort((a, b) => a - b).map(i => l.items[i]).filter(Boolean) : [];
}
function clearSelection() {
  if (!SEL.list && !SEL.idx.size) return;
  SEL.list = null; SEL.idx.clear(); SEL.anchor = -1; paintSelection();
}
function selectRow(row, how = 'toggle') {
  const list = row.dataset.list, i = +row.dataset.i;
  if (SEL.list !== list) { SEL.list = list; SEL.idx.clear(); SEL.anchor = -1; }
  if (how === 'range' && SEL.anchor >= 0) {
    const [a, b] = SEL.anchor < i ? [SEL.anchor, i] : [i, SEL.anchor];
    for (let k = a; k <= b; k++) SEL.idx.add(k);
  } else if (SEL.idx.has(i)) SEL.idx.delete(i);
  else SEL.idx.add(i);
  SEL.anchor = i;
  if (!SEL.idx.size) SEL.list = null;
  paintSelection();
}
function paintSelection() {
  $$('.tr.selected').forEach(r => { r.classList.remove('selected'); r.removeAttribute('aria-selected'); });
  if (SEL.list) $$(`.tr[data-list="${SEL.list}"]`).forEach(r => { if (SEL.idx.has(+r.dataset.i)) { r.classList.add('selected'); r.setAttribute('aria-selected', 'true'); } });
  const n = selCount();
  document.body.classList.toggle('selecting', n > 0);
  let bar = $('#sel-bar');
  if (!n) { bar?.remove(); return; }
  if (!bar) {
    bar = document.createElement('div'); bar.id = 'sel-bar'; bar.setAttribute('role', 'toolbar'); bar.setAttribute('aria-label', 'Selected songs');
    document.body.append(bar);
    bar.onclick = e => { const b = e.target.closest('[data-sel]'); if (b) selAction(b.dataset.sel, b); };
  }
  const total = S.lists[SEL.list]?.items.length || 0;
  bar.innerHTML = `<button class="icon-btn" data-sel="clear" title="Clear selection (Esc)" aria-label="Clear selection">✕</button>
    <b class="sel-n">${plural(n, 'song')} selected</b>
    ${n < total ? '<button class="btn small" data-sel="all">Select all</button>' : ''}
    <span class="sel-acts">
      <button class="btn small primary" data-sel="play">${ICON.play} Play</button>
      <button class="btn small" data-sel="next">Play next</button>
      <button class="btn small" data-sel="queue"><span class="long">Add to queue</span><span class="short">Queue</span></button>
      <button class="btn small" data-sel="playlist"><span class="long">Add to playlist</span><span class="short">Playlist</span></button>
      <button class="btn small" data-sel="more" aria-label="More actions">⋯</button>
    </span>`;
}
async function selAction(a, btn) {
  const items = selItems().filter(x => x.type === 'track');
  if (a === 'clear') return clearSelection();
  if (a === 'all') { const l = S.lists[SEL.list]; ensureRows(SEL.list); l.items.forEach((_, i) => SEL.idx.add(i)); return paintSelection(); }
  if (!items.length) return;
  if (a === 'play') { playItems(items, 0); return clearSelection(); }
  if (a === 'next') { playNext(items); return clearSelection(); }
  if (a === 'queue') { addToQueue(items); return clearSelection(); }
  if (a === 'playlist') { addToPlaylistModal(items.map(x => x.id)); return clearSelection(); }
  if (a === 'more') {
    const r = btn.getBoundingClientRect();
    const list = S.lists[SEL.list];
    const allLiked = items.every(x => x.liked);
    showMenu(r.right - 220, r.top - 8, [
      { label: allLiked ? 'Remove from Liked Songs' : 'Save to Liked Songs', fn: () => likeMany(items, !allLiked) },
      ...(list.playlistId ? [{ label: 'Remove from this playlist', fn: () => removeManyFromPlaylist(list, [...SEL.idx]) }] : []),
    ], { above: true });
  }
}
async function likeMany(items, like) {
  const todo = items.filter(x => !!x.liked !== like);
  try {
    for (const it of todo) { await api(`/likes/${it.id}`, { method: like ? 'PUT' : 'DELETE' }); setLikedEverywhere(it.id, like); }
    toast(like ? `Added ${plural(todo.length, 'song')} to Liked Songs` : `Removed ${plural(todo.length, 'song')} from Liked Songs`);
  } catch (e) { toast(e.message, true); }
  clearSelection();
}
async function removeManyFromPlaylist(list, idxs) {
  const entries = idxs.map(i => list.items[i]?.entry_id).filter(Boolean);
  if (!await confirmModal('Remove from playlist?', `${plural(entries.length, 'song')} will be removed from this playlist. They stay in your library.`, 'Remove')) return;
  for (const id of entries) await api(`/playlists/${list.playlistId}/entries/${id}`, { method: 'DELETE' });
  toast(`Removed ${plural(entries.length, 'song')}`); clearSelection(); loadPlaylists(); route();
}

async function songInfo(id) {
  let d;
  try { d = await api(`/tracks/${id}/info`); } catch (e) { return toast(e.message, true); }
  const when = ts => ts ? new Date(ts * 1000).toLocaleDateString([], { year: 'numeric', month: 'short', day: 'numeric' }) : null;
  const size = d.size ? (d.size > 1e9 ? `${(d.size / 1e9).toFixed(2)} GB` : `${(d.size / 1e6).toFixed(1)} MB`) : null;
  const quality = [d.format, d.bitrate ? `${Math.round(d.bitrate / 1000)} kbps${d.vbr ? ' (variable)' : ''}` : null,
    d.sample_rate ? `${(d.sample_rate / 1000).toFixed(d.sample_rate % 1000 ? 1 : 0)} kHz` : null,
    d.bits_per_sample ? `${d.bits_per_sample}-bit` : null, d.channels === 1 ? 'mono' : d.channels > 2 ? `${d.channels} channels` : null].filter(Boolean).join(', ');
  const rows = [
    ['Album', esc(d.album)], ['Year', d.year], ['Genre', esc(d.genre || '')], ['Length', d.duration ? fmt(d.duration) : null],
    ['Quality', esc(quality)], ['File size', size], ['Added', when(d.added_at)],
    ['You played it', d.plays ? `${plural(d.plays, 'time')}${d.last_played ? `, last on ${when(d.last_played)}` : ''}` : 'Not yet'],
    ['Everyone', d.plays_everyone > d.plays ? plural(d.plays_everyone, 'play') : null],
    ['Liked', when(d.liked_at)], ['In your playlists', d.playlists.length ? d.playlists.map(esc).join(', ') : null],
    ['File', d.path ? `<code>${esc(d.path)}</code>` : null],
  ].filter(([, v]) => v);
  openModal(`<h3 class="info-title">${esc(d.title)}<small>${esc(d.artist)}</small></h3>
    <dl class="info-list">${rows.map(([k, v]) => `<dt>${k}</dt><dd>${v}</dd>`).join('')}</dl>
    <div class="modal-actions"><button class="btn primary" data-close>Done</button></div>`);
  $('#modal').onclick = e => { if (e.target.closest('[data-close]')) closeModal(); };
}

function trackMenu(x, y, list, i) {
  const it = list.items[i];
  const entries = [
    { label: 'Play next', fn: () => playNext([it]) },
    { label: 'Add to queue', fn: () => addToQueue([it]) },
    { label: 'Add to playlist…', fn: () => addToPlaylistModal([it.id]) },
    { label: it.liked ? 'Remove from Liked Songs' : 'Save to Liked Songs', fn: () => toggleLike(it.id) },
    ...(S.me?.is_admin ? [{ label: 'Edit song details…', fn: () => editModal(it.id) }] : []),
    { label: S.flags?.[it.id] ? 'Edit flag…' : 'Flag a problem…', fn: () => flagModal(it) },
    { label: 'Start radio from this song', fn: async () => { const r = await api(`/radio?seed_track=${it.id}`); playItems([it, ...r.map(trackItem)]); } },
    { label: 'Song info', fn: () => songInfo(it.id) },
    { label: 'Select songs', fn: () => { const lid = Object.keys(S.lists).find(k => S.lists[k] === list); const row = lid && $(`.tr[data-list="${lid}"][data-i="${i}"]`); if (row) selectRow(row); } },
    '-',
    { label: 'Go to album', fn: () => { location.hash = `#/album/${it.album_id}`; } },
    { label: 'Go to artist', fn: () => { location.hash = `#/artist/${it.artist_id}`; } },
  ];
  if (list.playlistId) entries.push('-', { label: 'Remove from this playlist', fn: () => removeFromPlaylist(list, i) });
  showMenu(x, y, entries);
}
async function removeFromPlaylist(list, i) {
  const it = list.items[i];
  await api(`/playlists/${list.playlistId}/entries/${it.entry_id}`, { method: 'DELETE' });
  toast('Removed from playlist'); loadPlaylists(); route();
}

// ------------------------------------------------------------------ rendering helpers
// Ask the server for artwork at the size it's shown (128 / 320 / 640 px) instead of the full-size file.
const sized = (url, n) => url && url.startsWith('/api/covers/') ? `${url}${url.includes('?') ? '&' : '?'}s=${n}` : url;
const coverUrl = {
  album: (id, n = 320) => `/api/covers/album/${id}?s=${n}`,
  artist: (id, n = 320) => `/api/covers/artist/${id}?s=${n}`,
  podcast: id => `/api/covers/podcast/${id}`,
};
function hero(art, title, meta, { round = false, vinyl = true } = {}) {
  const artHtml = art.startsWith('<') ? art : `<img class="sleeve-art" src="${esc(art)}" alt="">`;
  const label = art.startsWith('<') ? '' : `<img src="${esc(art)}" alt="">`;
  return `<header class="hero ${round ? 'hero-round' : ''}">
    <div class="sleeve ${vinyl ? 'with-vinyl' : ''}">${vinyl ? `<div class="vinyl" aria-hidden="true">${label}</div>` : ''}${artHtml}</div>
    <div class="hero-text"><h1>${esc(title)}</h1>${meta}</div></header>`;
}
function releaseKind(a) {
  const sec = (a.secondary_types || '').split(',').map(x => x.trim()).filter(Boolean);
  if (sec.includes('Compilation') || a.artist === 'Various Artists') return 'Compilation';
  if (sec.includes('Live')) return 'Live album';
  if (sec.includes('Soundtrack')) return 'Soundtrack';
  if (sec.includes('Remix')) return 'Remix album';
  if (a.release_type === 'Single') return 'Single';
  if (a.release_type === 'EP') return 'EP';
  return 'Album';
}
function discGroup(a) {
  const k = releaseKind(a);
  return k === 'Album' ? 'Albums' : (k === 'Single' || k === 'EP') ? 'Singles & EPs' : k === 'Compilation' ? 'Compilations'
    : k === 'Live album' ? 'Live' : 'More releases';
}
function fullDate(d) {
  if (!d) return '';
  if (/^\d{4}-\d{2}-\d{2}$/.test(d)) return new Date(d + 'T12:00:00').toLocaleDateString(undefined, { year: 'numeric', month: 'long', day: 'numeric' });
  if (/^\d{4}-\d{2}$/.test(d)) return new Date(d + '-15T12:00:00').toLocaleDateString(undefined, { year: 'numeric', month: 'long' });
  return d;
}
function albumCard(a, sub) {
  return `<div class="card" data-href="#/album/${a.id}"><div class="art"><img src="${coverUrl.album(a.id)}" alt="" loading="lazy">
    <button class="fab hover-play" data-act="play-album" data-id="${a.id}" title="Play">${ICON.play}</button></div>
    <div class="t ellipsis">${esc(a.title)}</div><div class="s"><span class="ellipsis">${esc(sub ?? a.artist ?? '')}</span>${a.year ? `<span class="yr">${a.year}</span>` : ''}</div></div>`;
}
// ------------------------------------------------------------------ new releases from your artists
const REL_TYPE = { album: 'Album', ep: 'EP', single: 'Single' };
const relSource = src => src === 'itunes' ? 'Apple Music' : 'Deezer';
function relDate(d) {
  if (!d) return '';
  const day = new Date(d + 'T12:00:00');
  const txt = day.toLocaleDateString(undefined, { month: 'short', day: 'numeric', year: day.getFullYear() === new Date().getFullYear() ? undefined : 'numeric' });
  return day > new Date() ? `Out ${txt}` : txt;
}
function releaseCard(r, seen) {
  const fresh = r.found_at > seen;
  return `<div class="card rel-card" data-act="release" data-id="${r.id}"><div class="art"><img src="${esc(r.cover_url || '/static/fallback.svg')}" alt="" loading="lazy">
    ${fresh ? '<span class="badge green rel-new">New</span>' : ''}</div>
    <div class="t ellipsis">${esc(r.title)}</div><div class="s"><span class="ellipsis">${esc(r.artist)}</span></div>
    <div class="s rel-sub"><span>${REL_TYPE[r.release_type] || 'Album'}</span><span>${relDate(r.release_date)}</span></div></div>`;
}
const preview = new Audio();
preview.volume = 0.8;
let previewBtn = null;
function stopPreview() {
  preview.pause(); preview.removeAttribute('src');
  if (previewBtn) { previewBtn.innerHTML = ICON.play; previewBtn.classList.remove('on'); previewBtn = null; }
}
preview.addEventListener('ended', stopPreview);
async function openRelease(id) {
  const r = (S.releases || []).find(x => String(x.id) === String(id));
  if (!r) return;
  openModal(`<div class="rel-modal"><img class="rel-cover" src="${esc(r.cover_url || '/static/fallback.svg')}" alt="">
    <div><h3>${esc(r.title)}</h3><p class="muted"><a href="#/artist/${r.artist_id}"><u>${esc(r.artist)}</u></a> · ${REL_TYPE[r.release_type] || 'Album'} · ${relDate(r.release_date)}</p></div></div>
    <div id="rel-tracks" class="rel-tracks"><p class="muted">Loading songs…</p></div>
    <div class="modal-actions"><button class="btn" data-hide>Not interested</button>
      ${r.link ? `<a class="btn primary" href="${esc(r.link)}" target="_blank" rel="noopener">Open in ${relSource(r.source)}</a>` : ''}</div>`);
  $('#modal').onclick = async e => {
    const btn = e.target.closest('[data-preview]');
    if (btn) {
      if (previewBtn === btn) return stopPreview();
      stopPreview();
      if (!audio.paused) audio.pause();
      preview.src = btn.dataset.preview; previewBtn = btn;
      btn.innerHTML = ICON.pause; btn.classList.add('on');
      preview.play().catch(() => { stopPreview(); toast("This preview can't be played", true); });
      return;
    }
    if (e.target.closest('[data-hide]')) {
      await api(`/releases/${r.id}/hide`, { method: 'POST' });
      closeModal(); toast(`Hidden. "${r.title}" won't be suggested again`);
      if (location.hash.startsWith('#/releases') || location.hash.startsWith('#/home') || !location.hash || location.hash === '#/') route();
    }
  };
  try {
    const tracks = await api(`/releases/${r.id}/tracks`);
    const el = $('#rel-tracks');
    if (!el) return;
    el.innerHTML = tracks.length ? tracks.map(t => `<div class="rel-track">
        ${t.preview ? `<button class="icon-btn rel-play" data-preview="${esc(t.preview)}" title="Play a 30-second preview">${ICON.play}</button>` : '<span class="rel-play"></span>'}
        <span class="ellipsis">${t.position ? `<span class="muted">${t.position}.</span> ` : ''}${esc(t.title)}</span>
        <span class="muted">${t.duration ? fmt(t.duration) : ''}</span></div>`).join('')
      + '<p class="muted rel-note">Previews are 30 seconds long. Add the release to your music folder to have the full songs in your library.</p>'
      : '<p class="muted">No song list available.</p>';
  } catch (err) { const el = $('#rel-tracks'); if (el) el.innerHTML = `<p class="error">${esc(err.message)}</p>`; }
}
function artistCard(a) {
  return `<div class="card round-art" data-href="#/artist/${a.id}"><div class="art"><img src="${coverUrl.artist(a.id)}" alt="" loading="lazy">
    <button class="fab hover-play" data-act="play-artist" data-id="${a.id}" title="Play">${ICON.play}</button></div>
    <div class="t ellipsis">${esc(a.name)}</div><div class="s">${a.album_count ? plural(a.album_count, 'album') : 'Artist'}</div></div>`;
}
function podcastCard(p) {
  return `<div class="card" data-href="#/podcast/${p.id}"><div class="art"><img src="${esc(p.image_url || coverUrl.podcast(p.id))}" alt="" loading="lazy"></div>
    <div class="t ellipsis">${esc(p.title || 'Podcast')}</div><div class="s ellipsis">${p.unplayed ? `<span class="badge green">${p.unplayed} new</span> ` : ''}${esc(p.author || '')}</div></div>`;
}
function playlistCard(p) {
  return `<div class="card" data-href="#/playlist/${p.id}"><div class="art"><img src="${playlistCover(p, 320)}" alt="" loading="lazy">${p.smart ? '<span class="smart-tag" title="Smart playlist">✦</span>' : ''}</div>
    <div class="t ellipsis">${esc(p.name)}</div><div class="s">${p.smart ? 'Smart, ' : ''}${p.track_count != null ? plural(p.track_count, 'song') : 'Playlist'}</div></div>`;
}

function trackList(tracks, { showAlbum = true, showCover = true, numbering = 'index', playlistId = null, discs = false, id = null } = {}) {
  const items = tracks.map(t => ({ ...trackItem(t), entry_id: t.entry_id }));
  const listId = id || registerList(items, { playlistId });
  if (id) S.lists[id] = { items, playlistId };
  const playingId = cur()?.type === 'track' ? cur().id : null;
  let lastDisc = null;
  const multiDisc = discs && new Set(tracks.map(t => t.disc_no || 1)).size > 1;
  const rows = tracks.map((t, i) => {
    let disc = '';
    if (multiDisc && (t.disc_no || 1) !== lastDisc) { lastDisc = t.disc_no || 1; disc = `<div class="disc">Disc ${lastDisc}</div>`; }
    const n = numbering === 'track' ? (t.track_no || i + 1) : i + 1;
    return `${disc}<div class="tr ${t.id === playingId ? 'playing' : ''}" data-list="${listId}" data-i="${i}" data-id="${t.id}" ${playlistId ? 'draggable="true"' : ''}>
      <div class="num"><span>${n}</span><span class="eq" aria-hidden="true"><i></i><i></i><i></i></span></div>
      <div class="main">${showCover ? `<img src="${coverUrl.album(t.album_id, 128)}" alt="" loading="lazy">` : ''}
        <div><div class="ttl ellipsis">${esc(t.title)}</div><div class="sub ellipsis">${esc(t.artist)}</div></div></div>
      ${showAlbum ? `<div class="alb ellipsis">${esc(t.album)}</div>` : ''}
      <button class="icon-btn heart ${t.liked ? 'on' : ''}" data-act="like" title="Like">${t.liked ? '♥' : '♡'}</button>
      <div class="dur">${fmt(t.duration)}</div>
      <button class="icon-btn more" data-act="more" title="More">⋯</button></div>`;
  });
  // Long lists (a big Liked Songs, a huge playlist): show the first rows now, add the rest in the background.
  let first = rows;
  if (rows.length > ROWS_LONG) { first = rows.slice(0, ROWS_FIRST); PENDING_ROWS.set(listId, rows.slice(ROWS_FIRST)); }
  return `<div class="tracks ${showAlbum ? '' : 'no-album'}" data-listid="${listId}">
    ${first.join('')}</div>`;
}
const ROWS_LONG = 300, ROWS_FIRST = 120, ROWS_BATCH = 400;
const PENDING_ROWS = new Map();  // list id -> rows still to add
function appendRows(id, all) {
  const rest = PENDING_ROWS.get(id), box = $(`.tracks[data-listid="${id}"]`);
  if (!rest || !box) { PENDING_ROWS.delete(id); return; }
  const take = all ? rest.length : Math.min(ROWS_BATCH, rest.length);
  box.insertAdjacentHTML('beforeend', rest.splice(0, take).join(''));
  if (!rest.length) PENDING_ROWS.delete(id);
  if (SEL.list === id) paintSelection();
}
function ensureRows(id) { if (PENDING_ROWS.has(id)) appendRows(id, true); }
function flushRows(all = false) {
  for (const id of [...PENDING_ROWS.keys()]) {
    if (!$(`.tracks[data-listid="${id}"]`)) { PENDING_ROWS.delete(id); continue; }
    if (all) { ensureRows(id); continue; }
    const step = () => { if (!PENDING_ROWS.has(id)) return; appendRows(id); if (PENDING_ROWS.has(id)) (window.requestIdleCallback || setTimeout)(step, { timeout: 150 }); };
    (window.requestIdleCallback || setTimeout)(step, { timeout: 150 });
  }
}

function episodeRow(e, { showPodcast = false, compact = false } = {}) {
  const pct = e.duration ? Math.min(100, e.position / e.duration * 100) : 0;
  const listId = registerList([episodeItem(e)]);
  const left = e.duration ? Math.max(0, e.duration - e.position) : 0;
  const status = e.completed ? '<span class="badge">Played</span>'
    : e.position > 5 ? `<span class="bar"><i style="width:${pct}%"></i></span> ${fmtLong(left)} left`
      : e.duration ? fmtLong(e.duration) : '';
  const dl = e.downloaded ? `<button class="btn small" data-act="ep-undownload" data-id="${e.id}" title="Delete download">✓ Downloaded</button>`
    : e.download_status === 'downloading' ? '<span class="badge">Downloading…</span>'
      : e.download_status === 'queued' ? '<span class="badge">Waiting to download…</span>'
      : `<button class="btn small" data-act="ep-download" data-id="${e.id}" title="Save to the server">↓ Download</button>`;
  return `<div class="ep ${compact ? 'compact' : ''} ${e.completed ? 'done' : ''}" data-ep="${e.id}">
    <img src="${esc(e.image_url || coverUrl.podcast(e.podcast_id))}" alt="" loading="lazy">
    <div style="min-width:0">
      ${showPodcast ? `<a class="ep-pod" href="#/podcast/${e.podcast_id}">${esc(e.podcast_title)}</a>` : ''}
      <div class="ep-title" data-act="ep-play" data-list="${listId}">${esc(e.title)}</div>
      ${compact ? '' : `<div class="ep-desc" data-act="ep-expand">${esc(e.description)}</div>`}
      <div class="ep-row">
        <button class="fab ep-play" data-act="ep-play" data-list="${listId}" title="Play">${ICON.play}</button>
        <span>${fmtDate(e.pub_date)}</span><span>${status}</span>
        ${compact ? '' : dl}
        <button class="btn small" data-act="ep-mark" data-id="${e.id}" data-done="${e.completed ? 1 : 0}">${e.completed ? 'Mark unplayed' : 'Mark played'}</button>
      </div></div></div>`;
}

// Pages with artwork get a faint lamp-glow in the artwork's colour; everything else stays plain walnut.
function setGradient() { $('#view').style.setProperty('--glow', 'transparent'); }
const colorCache = new Map();
async function averageColor(url) {
  if (colorCache.has(url)) return colorCache.get(url);
  try {
    const img = new Image(); img.src = url; await img.decode();
    const c = document.createElement('canvas'); c.width = c.height = 8;
    const ctx = c.getContext('2d'); ctx.drawImage(img, 0, 0, 8, 8);
    const d = ctx.getImageData(0, 0, 8, 8).data; let r = 0, g = 0, b = 0;
    for (let i = 0; i < d.length; i += 4) { r += d[i]; g += d[i + 1]; b += d[i + 2]; }
    const n = d.length / 4, rgb = [r / n | 0, g / n | 0, b / n | 0];
    colorCache.set(url, rgb);
    return rgb;
  } catch { return null; }
}
async function gradientFromImage(url) {
  setGradient();
  const rgb = await averageColor(url);
  if (rgb) $('#view').style.setProperty('--glow', `rgba(${rgb.join(',')},.22)`);
}
// ------------------------------------------------------------------ global click delegation
document.addEventListener('click', async e => {
  const act = e.target.closest('[data-act]');
  if (act && act.tagName === 'A') e.preventDefault();
  try {
    if (act) {
      const a = act.dataset.act;
      const row = act.closest('.tr[data-list]');
      if (a === 'like' && row) { e.stopPropagation(); return toggleLike(+row.dataset.id); }
      if (a === 'more' && row) { e.stopPropagation(); const r = act.getBoundingClientRect(); return trackMenu(r.left - 160, r.bottom, S.lists[row.dataset.list], +row.dataset.i); }
      if (a === 'play-album') { e.stopPropagation(); const al = await api(`/albums/${act.dataset.id}`); return playItems(al.tracks.map(trackItem)); }
      if (a === 'play-artist') { e.stopPropagation(); const ar = await api(`/artists/${act.dataset.id}`); return playItems(ar.tracks.map(trackItem)); }
      if (a === 'play-list') { const l = S.lists[act.dataset.list]; return playItems(l.items, 0, { shuffle: false }); }
      if (a === 'shuffle-list') { const l = S.lists[act.dataset.list]; return playItems(l.items, Math.floor(Math.random() * l.items.length), { shuffle: true }); }
      if (a === 'queue-list') { return addToQueue(S.lists[act.dataset.list].items); }
      if (a === 'list-to-playlist') { return addToPlaylistModal(S.lists[act.dataset.list].items.map(x => x.id)); }
      if (a === 'new-playlist') { const p = await createPlaylist(); if (p) location.hash = `#/playlist/${p.id}`; return; }
      if (a === 'new-smart') { return smartEditor(); }
      if (a === 'shortcuts') { return shortcutsModal(); }
      if (a === 'eq') { return eqModal(); }
      if (a === 'import-playlist') { return importPlaylistFile(); }
      if (a === 'release') { return openRelease(act.dataset.id); }
      if (a === 'play-mix') { return playMix(act.dataset.key); }
      if (a === 'resume-remote') { return resumeRemote(); }
      if (a === 'edit-song') { return editModal(+act.dataset.id); }
      if (a === 'resume-dismiss') { store.set('resumeDismissed', S.remote?.updated || 0); act.closest('.resume-card').remove(); return; }
      if (a === 'releases-check') { await api('/releases/check', { method: 'POST' }); toast('Checking your artists for new music…'); setTimeout(route, 1500); return; }
      if (a === 'releases-unhide') { const r = await api('/releases/hidden', { method: 'DELETE' }); toast(r.restored ? `${plural(r.restored, 'release')} shown again` : 'Nothing was hidden'); return route(); }
      if (a === 'ep-play') { return playItems(S.lists[act.dataset.list].items); }
      if (a === 'ep-expand') { return act.classList.toggle('open'); }
      if (a === 'ep-download') { await api(`/episodes/${act.dataset.id}/download`, { method: 'POST' }); toast('Downloading to the server…'); act.outerHTML = '<span class="badge">Downloading…</span>'; return; }
      if (a === 'ep-undownload') { if (await confirmModal('Delete download?', 'The episode will stream from the original feed instead.')) { await api(`/episodes/${act.dataset.id}/download`, { method: 'DELETE' }); route(); } return; }
      if (a === 'ep-mark') {
        const done = act.dataset.done !== '1';
        await api(`/episodes/${act.dataset.id}/progress`, { method: 'PUT', body: { position: 0, completed: done } });
        P.queue.forEach(x => { if (x.type === 'episode' && String(x.id) === act.dataset.id) { x.completed = done; x.position = 0; } });
        return route();
      }
      if (a === 'close-queue') { $('#queue-panel').classList.add('hidden'); $('#btn-queue').classList.remove('on'); return; }
    }
    const row = e.target.closest('.tr[data-list]');
    if (row && (e.ctrlKey || e.metaKey || e.shiftKey)) { e.preventDefault(); return selectRow(row, e.shiftKey ? 'range' : 'toggle'); }
    if (row && selCount() && SEL.list === row.dataset.list) return selectRow(row, 'toggle');  // while selecting, taps pick songs
    if (row && !e.target.closest('a')) {
      const l = S.lists[row.dataset.list];
      return playItems(l.items, +row.dataset.i);
    }
    const card = e.target.closest('[data-href]');
    if (card && !e.target.closest('a, button')) location.hash = card.dataset.href;
  } catch (err) { if (err.message !== 'Please sign in') toast(err.message, true); }
});
document.addEventListener('contextmenu', e => {
  const row = e.target.closest('.tr[data-list]');
  if (!row) return;
  e.preventDefault();
  if (selCount() > 1 && SEL.list === row.dataset.list && SEL.idx.has(+row.dataset.i)) {
    const items = selItems().filter(x => x.type === 'track'), list = S.lists[SEL.list], allLiked = items.every(x => x.liked);
    return showMenu(e.clientX, e.clientY, [
      { label: `Play ${plural(items.length, 'song')}`, fn: () => { playItems(items, 0); clearSelection(); } },
      { label: 'Play next', fn: () => { playNext(items); clearSelection(); } },
      { label: 'Add to queue', fn: () => { addToQueue(items); clearSelection(); } },
      { label: 'Add to playlist…', fn: () => { addToPlaylistModal(items.map(x => x.id)); clearSelection(); } },
      { label: allLiked ? 'Remove from Liked Songs' : 'Save to Liked Songs', fn: () => likeMany(items, !allLiked) },
      ...(list.playlistId ? ['-', { label: 'Remove from this playlist', fn: () => removeManyFromPlaylist(list, [...SEL.idx]) }] : []),
    ]);
  }
  trackMenu(e.clientX, e.clientY, S.lists[row.dataset.list], +row.dataset.i);
});

// drag-to-reorder for playlists
let dragRow = null;
document.addEventListener('dragstart', e => { const r = e.target.closest('.tr[draggable]'); if (r) { dragRow = r; r.classList.add('dragging'); e.dataTransfer.effectAllowed = 'move'; } });
document.addEventListener('dragover', e => {
  const r = e.target.closest('.tr[draggable]');
  if (!dragRow || !r) return;
  e.preventDefault();
  $$('.drop-above').forEach(x => x.classList.remove('drop-above'));
  r.classList.add('drop-above');
});
document.addEventListener('dragend', () => { dragRow?.classList.remove('dragging'); dragRow = null; $$('.drop-above').forEach(x => x.classList.remove('drop-above')); });
document.addEventListener('drop', async e => {
  const target = e.target.closest('.tr[draggable]');
  if (!dragRow || !target || target === dragRow) return;
  e.preventDefault();
  const list = S.lists[dragRow.dataset.list];
  const from = +dragRow.dataset.i, to = +target.dataset.i;
  const [moved] = list.items.splice(from, 1);
  list.items.splice(from < to ? to - 1 : to, 0, moved);
  await api(`/playlists/${list.playlistId}/order`, { method: 'PUT', body: { entry_ids: list.items.map(x => x.entry_id) } });
  route();
});

// ------------------------------------------------------------------ views
// ------------------------------------------------------------------ made-for-you mixes
function mixArt(m) {
  const c = m.covers.length >= 4 ? m.covers.slice(0, 4) : m.covers.length ? [...Array(4)].map((_, i) => m.covers[i % m.covers.length]) : [];
  return `<div class="mix-art">${c.map(id => `<img src="${coverUrl.album(id, 128)}" alt="" loading="lazy">`).join('')}<span class="mix-name">${esc(m.title)}</span></div>`;
}
function mixRow(list) {
  if (!list || !list.length) return '';
  return `<h2 class="sec">Made for you</h2><div class="grid">${list.map(m => `<div class="card mix-card" data-href="#/mix/${m.key}">
    <div class="art">${mixArt(m)}<button class="fab hover-play" data-act="play-mix" data-key="${m.key}" title="Play">${ICON.play}</button></div>
    <div class="t ellipsis">${esc(m.title)}</div><div class="s"><span class="ellipsis">${esc(m.subtitle)}</span></div></div>`).join('')}</div>`;
}
async function playMix(key, shuffle = false) {
  const m = await api(`/mixes/${key}`);
  if (!m.tracks.length) return toast('This mix is empty right now', true);
  playItems(m.tracks.map(trackItem), shuffle ? Math.floor(Math.random() * m.tracks.length) : 0);
}
function relRow(list) {
  if (!list || !list.length) return '';
  S.releases = list;
  const seen = store.get('releasesSeen', 0);
  const fresh = list.filter(r => r.found_at > seen).length;
  return `<h2 class="sec">New from your artists${fresh ? ` <span class="badge green">${fresh} new</span>` : ''} <a href="#/releases">Show all</a></h2>
    <div class="grid">${list.slice(0, 8).map(r => releaseCard(r, seen)).join('')}</div>`;
}
// ------------------------------------------------------------------ listening stats
function fmtListen(sec) {
  const m = Math.round(sec / 60);
  if (m < 120) return { n: m.toLocaleString(), unit: m === 1 ? 'minute' : 'minutes' };
  const h = sec / 3600;
  return { n: (h < 10 ? h.toFixed(1) : Math.round(h).toLocaleString()), unit: 'hours' };
}
function barChart(values, labels, highlight) {
  const max = Math.max(1, ...values);
  return `<div class="bars" style="--n:${values.length}">${values.map((v, i) => `<div class="bar${i === highlight ? ' peak' : ''}" title="${labels[i]}: ${plural(v, 'play')}">
    <span style="height:${Math.max(v ? 4 : 0, Math.round(v / max * 100))}%"></span></div>`).join('')}</div>
    <div class="bar-labels" style="--n:${values.length}">${labels.map((l, i) => `<span>${values.length > 12 && i % 3 ? '' : l}</span>`).join('')}</div>`;
}
// Every song by an artist in one list, sortable.
function artistSongs(a, params) {
  const sort = ['popular', 'album', 'title', 'added'].includes(params.get('sort')) ? params.get('sort') : 'popular';
  const rank = new Map(a.albums.map((al, i) => [al.id, [al.year || 9999, al.title || '', i]]));
  const cmp = (x, y) => (x < y ? -1 : x > y ? 1 : 0);
  const tracks = [...a.tracks];  // the server sends them most played first
  if (sort === 'album') tracks.sort((p, q) => {
    const ra = rank.get(p.album_id) || [p.year || 9999, p.album || '', 1e6], rb = rank.get(q.album_id) || [q.year || 9999, q.album || '', 1e6];
    return cmp(ra[0], rb[0]) || cmp(ra[1].toLowerCase(), rb[1].toLowerCase()) || cmp(p.disc_no || 1, q.disc_no || 1) || cmp(p.track_no || 0, q.track_no || 0);
  });
  if (sort === 'title') tracks.sort((p, q) => p.title.localeCompare(q.title, undefined, { sensitivity: 'base', numeric: true }));
  if (sort === 'added') tracks.sort((p, q) => (q.added_at || 0) - (p.added_at || 0));
  gradientFromImage(coverUrl.artist(a.id, 128));
  const listId = registerList(tracks.map(trackItem));
  const total = tracks.reduce((n, t) => n + (t.duration || 0), 0);
  const sorts = [['popular', 'Most played'], ['album', 'By album'], ['title', 'Title'], ['added', 'Recently added']];
  return `${hero(coverUrl.artist(a.id, 640), a.name,
      `<p class="meta">All songs, <a href="#/artist/${a.id}">back to the artist page</a></p><p class="meta-sub">${plural(tracks.length, 'song')}${total ? `, ${fmtLong(total)}` : ''}</p>`,
      { round: true, vinyl: false })}
    ${listActions(listId)}
    <div class="tabs">${sorts.map(([k, l]) => `<a class="chip small ${k === sort ? 'active' : ''}" href="#/artist/${a.id}/songs?sort=${k}">${l}</a>`).join('')}</div>
    ${trackList(tracks, { id: listId, showAlbum: true })}`;
}

// ------------------------------------------------------------------ requests
// Search YouTube Music for an album or a song and have the server download it into the library.
const REQ_STATUS = { waiting: 'Waiting for approval', queued: 'In line', downloading: 'Downloading', done: 'In your library', failed: 'Didn’t work', denied: 'Turned down' };
let reqPoll = 0;
function reqRow(r) {
  const pct = r.total ? Math.round(100 * r.done / r.total) : 0;
  const admin = S.me.is_admin;
  return `<div class="req-item" data-rid="${r.id}">
    <img src="${esc(r.cover_url || '/static/fallback.svg')}" alt="" loading="lazy" referrerpolicy="no-referrer">
    <div class="req-main"><b class="ellipsis">${esc(r.title || '')}</b><span class="ellipsis muted">${esc(r.artist || '')}${r.kind === 'song' && r.album ? `, ${esc(r.album)}` : ''}${admin && r.username !== S.me.username ? ` · asked by ${esc(r.username)}` : ''}</span>
      ${r.status === 'downloading' ? `<div class="req-bar" role="progressbar" aria-valuenow="${pct}" aria-valuemin="0" aria-valuemax="100"><i style="width:${Math.max(4, pct)}%"></i></div><small class="muted">${r.total > 1 ? `${r.done} of ${r.total} songs` : 'Downloading…'}</small>` : ''}
      ${r.error ? `<small class="req-err">${esc(r.error)}</small>` : ''}</div>
    <span class="req-status s-${r.status}">${REQ_STATUS[r.status] || r.status}</span>
    <span class="req-acts">
      ${admin && r.status === 'waiting' ? '<button class="btn small primary" data-req="approve">Approve</button><button class="btn small" data-req="deny">Turn down</button>' : ''}
      ${r.status === 'failed' ? '<button class="btn small" data-req="retry">Try again</button>' : ''}
      ${r.status === 'done' ? `<a class="btn small" href="#/search?q=${encodeURIComponent(r.title || '')}">Find it</a>` : ''}
      ${r.status !== 'downloading' ? `<button class="icon-btn" data-req="remove" title="${r.status === 'done' ? 'Take off this list (the music stays)' : 'Cancel this request'}" aria-label="Remove">✕</button>` : ''}
    </span></div>`;
}
async function drawRequests() {
  const box = $('#req-list'); if (!box) return;
  const d = await api('/requests');
  if (!$('#req-list')) return;
  box.innerHTML = d.items.length ? d.items.map(reqRow).join('') : '<p class="muted">Nothing requested yet.</p>';
  const w = d.saving_to, note = $('#req-where');
  if (w && note) note.innerHTML = w.in_library
    ? `Requested music is filed in your music folder (<code>${esc(w.folder)}</code>) as Artist / Album / songs, joining folders that are already there.`
    : `Your music folder is read-only, so requested music is kept in <code>${esc(w.folder)}</code> for now (it still plays). To file it with the rest of your music, make the music volume writable: in the stack, change <code>/music:ro</code> to <code>/music</code> and update. Waveshelf then moves it over by itself.`;
  clearTimeout(reqPoll);
  if (d.items.some(r => ['queued', 'downloading'].includes(r.status))) reqPoll = setTimeout(drawRequests, 4000);
}
// Albums and singles by artists you already have, that you don't have yet.
let suggestPoll = 0;
async function drawSuggestions() {
  const box = $('#req-suggest'); if (!box) return;
  let d;
  try { d = await api('/requests/suggestions'); } catch { box.remove(); return; }
  if (!$('#req-suggest')) return;
  const head = `<h2 class="sec">From artists you have</h2><p class="muted req-intro">Albums and singles by artists in your library that you don't have yet${d.looking ? '. <span class="req-looking">Looking up your artists' + (d.progress.total ? ` (${d.progress.done} of ${d.progress.total})` : '') + '…</span>' : '.'}</p>`;
  box.innerHTML = head + (d.groups.length ? d.groups.map(g => `<div class="sugg-group"><h3><a href="#/artist/${g.artist_id}">${esc(g.artist)}</a></h3>
      <div class="sugg-row">${g.items.map(x => `<div class="sugg-card"><div class="sugg-art"><img src="${esc(x.cover_url || '/static/fallback.svg')}" alt="" loading="lazy" referrerpolicy="no-referrer">
        <button class="icon-btn sugg-hide" data-hide="${esc(x.source_id)}" title="Not interested" aria-label="Not interested in ${esc(x.title)}">✕</button></div>
        <b class="ellipsis" title="${esc(x.title)}">${esc(x.title)}</b><span class="muted">${esc([x.type, x.year].filter(Boolean).join(', '))}</span>
        <button class="btn small primary" data-request='${esc(JSON.stringify(x))}'>Request</button></div>`).join('')}</div></div>`).join('')
    : d.looking ? '' : '<p class="muted">Nothing missing that we could find. Your library has everything these artists have put out on YouTube Music.</p>');
  clearTimeout(suggestPoll);
  if (d.looking) suggestPoll = setTimeout(drawSuggestions, 6000);
}

function reqResult(x) {
  const sub = x.kind === 'album' ? [x.type, x.year].filter(Boolean).join(', ') : [x.album, x.duration ? fmt(x.duration) : ''].filter(Boolean).join(', ');
  return `<div class="req-item result">
    <img src="${esc(x.cover_url || '/static/fallback.svg')}" alt="" loading="lazy" referrerpolicy="no-referrer">
    <div class="req-main"><b class="ellipsis">${esc(x.title || '')}</b><span class="ellipsis muted">${esc(x.artist || '')}${sub ? ` · ${esc(sub)}` : ''}</span></div>
    ${x.in_library ? '<span class="req-status s-done">In your library</span>' : ''}
    <span class="req-acts"><button class="btn small ${x.in_library ? '' : 'primary'}" data-request='${esc(JSON.stringify(x))}'>Request</button></span></div>`;
}

const views = {
  async mix(params, key) {
    const m = await api(`/mixes/${key}`);
    setGradient('#2b2418');
    const id = registerList(m.tracks.map(trackItem));
    const mins = Math.round(m.tracks.reduce((s, t) => s + (t.duration || 0), 0) / 60);
    return `${hero(`<div class="sleeve-art mix-sleeve">${mixArt(m)}</div>`, m.title,
      `<p class="meta">${esc(m.subtitle)}</p><p class="meta-sub">Made for you, new every day · ${plural(m.tracks.length, 'song')}, ${mins} min</p>`)}
      ${listActions(id)}${trackList(m.tracks, { id })}`;
  },
  async history() {
    setGradient('#1f2228');
    const d = await api('/history?limit=150');
    S.history = { items: d.items, more: d.more, next: d.next_before };
    const tabs = ['albums', 'artists', 'songs', 'playlists'].map(t => `<a class="chip" href="#/library/${t}">${t[0].toUpperCase() + t.slice(1)}</a>`).join('')
      + '<a class="chip active" href="#/history">History</a><a class="chip" href="#/stats">Your stats</a>';
    return `<h1 class="page">Your Library</h1><div class="tabs">${tabs}</div>
      ${d.items.length ? `<div id="hist">${historyGroups(d.items)}</div>${d.more ? '<div class="actions"><button class="btn" id="hist-more">Show older</button></div>' : ''}`
        : '<div class="empty"><h3>Nothing played yet</h3><p>Songs you listen to show up here, newest first.</p></div>'}`;
  },

  async stats(params) {
    setGradient('#2a2016');
    const days = +(params.get('range') ?? 28);
    const d = await api(`/stats?days=${days}&tz=${new Date().getTimezoneOffset()}`);
    const ranges = [[28, 'Last 4 weeks'], [365, 'Past year'], [0, 'All time']]
      .map(([v, l]) => `<a class="chip small ${v === days ? 'active' : ''}" href="#/stats?range=${v}">${l}</a>`).join('');
    const head = `<h1 class="page">Your listening</h1><div class="tabs stats-tabs">${ranges}</div>`;
    if (!d.plays) return head + `<div class="empty"><h3>Nothing played ${days ? 'in this period' : 'yet'}</h3><p>Play some music and your listening shows up here.</p></div>`;
    const time = fmtListen(d.seconds);
    const hourLabels = [...Array(24)].map((_, h) => h === 0 ? '12a' : h < 12 ? h + 'a' : h === 12 ? '12p' : (h - 12) + 'p');
    const dayLabels = ['Sun', 'Mon', 'Tue', 'Wed', 'Thu', 'Fri', 'Sat'];
    const peakHour = d.hours.indexOf(Math.max(...d.hours)), peakDay = d.weekdays.indexOf(Math.max(...d.weekdays));
    const hourName = h => h < 5 ? 'late at night' : h < 12 ? 'in the morning' : h < 17 ? 'in the afternoon' : h < 21 ? 'in the evening' : 'at night';
    const topId = registerList(d.top_tracks.map(trackItem));
    const top = d.top_artists[0];
    const pods = d.episodes_finished ? `<div class="stat"><b>${d.episodes_finished}</b><span>podcast episode${d.episodes_finished === 1 ? '' : 's'} finished</span></div>` : '';
    return head + `
      <section class="stats-hero">
        <div class="stat big"><b>${time.n}</b><span>${time.unit} of music</span></div>
        <div class="stat"><b>${d.plays.toLocaleString()}</b><span>plays</span></div>
        <div class="stat"><b>${d.songs.toLocaleString()}</b><span>different songs</span></div>
        <div class="stat"><b>${d.artists.toLocaleString()}</b><span>artists</span></div>
        <div class="stat"><b>${d.active_days.toLocaleString()}</b><span>days with music</span></div>
        ${pods}
      </section>
      ${top ? `<p class="stats-line">Your most-played artist was <a href="#/artist/${top.id}"><b>${esc(top.name)}</b></a>, with ${plural(top.plays, 'play')}.
        You listen most ${hourName(peakHour)}, and most on ${['Sundays', 'Mondays', 'Tuesdays', 'Wednesdays', 'Thursdays', 'Fridays', 'Saturdays'][peakDay]}.</p>` : ''}
      <h2 class="sec">Top artists</h2>
      <div class="grid">${d.top_artists.slice(0, 6).map((a, i) => artistCard({ ...a, album_count: 0 }).replace('<div class="s">Artist</div>', `<div class="s">#${i + 1} · ${plural(a.plays, 'play')}</div>`)).join('')}</div>
      <h2 class="sec">Top songs <a href="#" data-act="play-list" data-list="${topId}">Play all</a></h2>
      ${trackList(d.top_tracks, { id: topId })}
      <h2 class="sec">Top albums</h2>
      <div class="grid">${d.top_albums.slice(0, 6).map(a => albumCard(a, `${a.artist} · ${plural(a.plays, 'play')}`)).join('')}</div>
      <div class="stats-charts">
        <div class="panel"><h3>Time of day</h3>${barChart(d.hours, hourLabels, peakHour)}</div>
        <div class="panel"><h3>Day of the week</h3>${barChart(d.weekdays, dayLabels, peakDay)}</div>
      </div>
      ${d.genres.length ? `<h2 class="sec">Top genres</h2><div class="genre-chips">${d.genres.map(g => `<span class="chip">${esc(g.genre)} <span class="muted">${g.plays}</span></span>`).join('')}</div>` : ''}`;
  },
  async releases(params) {
    setGradient('#2b2a1a');
    const d = await api('/releases');
    S.releases = d.releases;
    const seen = store.get('releasesSeen', 0);
    setTimeout(() => store.set('releasesSeen', Math.floor(Date.now() / 1000)), 1500);
    const kind = params.get('type') || '';
    const list = d.releases.filter(r => !kind || r.release_type === kind);
    const counts = t => d.releases.filter(r => r.release_type === t).length;
    const chips = [['', 'All', d.releases.length], ['album', 'Albums', counts('album')], ['ep', 'EPs', counts('ep')], ['single', 'Singles', counts('single')]]
      .filter(([k, , n]) => !k || n).map(([k, label, n]) => `<a class="chip small ${kind === k ? 'active' : ''}" href="#/releases${k ? '?type=' + k : ''}">${label} ${n}</a>`).join('');
    const st = d.status;
    const checking = st.running ? `Checking now: ${st.checked} of ${st.total} artists${st.current ? ` (${esc(st.current)})` : ''}.` : '';
    const when = d.last_check ? `Last checked ${fmtDate(d.last_check)}; checked again every ${d.every_hours === 24 ? 'day' : `${d.every_hours} hours`}.` : 'The first check runs shortly after Waveshelf starts.';
    if (st.running) setTimeout(() => { if (location.hash.startsWith('#/releases')) route(); }, 4000);
    const intro = !d.enabled ? '<p class="error">New-release checks are off (NEW_RELEASES=false, or Deezer and Apple Music are missing from METADATA_SOURCES).</p>'
      : `<p class="muted rel-intro">Albums, EPs and singles from the last ${d.days} days by artists in your library, plus ones announced for the next few months. Anything you already have is left out.
        ${d.artists_followed ? `Following ${plural(d.artists_followed, 'artist')} on Deezer and Apple Music. ` : ''}${when} ${checking}</p>`;
    const admin = S.me.is_admin ? `<button class="btn small" data-act="releases-check" ${st.running ? 'disabled' : ''}>Check now</button>` : '';
    const body = list.length ? `<div class="grid">${list.map(r => releaseCard(r, seen)).join('')}</div>`
      : `<div class="empty"><h3>${st.running || !d.last_check ? 'Looking for new music…' : 'Nothing new right now'}</h3>
          <p>${st.running || !d.last_check ? 'This page fills in as your artists are checked.' : "When your artists put out something new, it'll show up here and on Home."}</p></div>`;
    return `<h1 class="page">New releases</h1>${intro}
      <div class="tabs rel-tabs">${chips}<span class="rel-tools">${admin}<button class="btn small" data-act="releases-unhide">Show hidden</button></span></div>${body}`;
  },
  async home() {
    setGradient('#1d3b33');
    const [d, resume] = await Promise.all([api('/home'), resumeCard()]);
    const hour = new Date().getHours();
    const greet = hour < 12 ? 'Good morning' : hour < 18 ? 'Good afternoon' : 'Good evening';
    if (!d.counts.tracks && !d.episodes.length) {
      return `<h1 class="page">${greet}</h1><div class="empty"><h3>Your library is empty</h3>
        <p>Put music in your music folder${S.me.is_admin ? ' and run a scan from <a href="#/settings"><u>Settings</u></a>' : ''}, or subscribe to some <a href="#/podcasts"><u>podcasts</u></a>.</p></div>`;
    }
    const quick = [`<a href="#/liked"><span class="liked-art">♥</span>Liked Songs</a>`,
      ...S.playlists.slice(0, 5).map(p => `<a href="#/playlist/${p.id}"><img src="${playlistCover(p, 128)}" alt="">${esc(p.name)}</a>`)];
    const topId = d.top_tracks.length ? registerList(d.top_tracks.map(trackItem)) : null;
    const phoneLinks = `<nav class="phone-links"><a class="chip" href="#/releases">New releases</a>${S.me.requests ? '<a class="chip" href="#/requests">Request music</a>' : ''}<a class="chip" href="#/history">History</a></nav>`;
    return `<h1 class="page greet">${greet}, ${esc(S.me.username)}</h1>${phoneLinks}${resume}
      <div class="quick">${quick.join('')}<a href="#" data-act="new-playlist" class="quick-new"><span class="liked-art">+</span>New playlist</a></div>
      ${mixRow(d.mixes)}
      ${relRow(d.new_releases)}
      ${d.recent_plays.length ? `<h2 class="sec">Recently played</h2><div class="grid">${uniqueAlbums(d.recent_plays).slice(0, 8).map(t => albumCard({ id: t.album_id, title: t.album }, t.album_artist)).join('')}</div>` : ''}
      ${d.episodes.length ? `<h2 class="sec">New episodes <a href="#/podcasts">Show all</a></h2><div class="episodes">${d.episodes.slice(0, 4).map(e => episodeRow(e, { showPodcast: true, compact: true })).join('')}</div>` : ''}
      ${d.top_tracks.length ? `<h2 class="sec">Your top songs this month <a href="#" data-act="play-list" data-list="${topId}">Play all</a></h2>${trackList(d.top_tracks.slice(0, 5), { id: topId })}` : ''}
      ${d.recent_albums.length ? `<h2 class="sec">Recently added <a href="#/library/albums">Show all</a></h2><div class="grid">${d.recent_albums.map(a => albumCard(a)).join('')}</div>` : ''}
      ${d.random_albums.length > 6 ? `<h2 class="sec">Rediscover <a href="#" data-act="shuffle-all">Shuffle everything</a></h2><div class="grid">${d.random_albums.map(a => albumCard(a)).join('')}</div>` : ''}
      <p class="shelf-count">${d.counts.tracks.toLocaleString()} songs, ${d.counts.albums.toLocaleString()} albums and ${d.counts.artists.toLocaleString()} artists on your shelf.</p>`;
  },

  async requests(params) {
    setGradient('#26201a');
    if (!S.me.requests) return '<div class="empty"><h3>Requests are turned off</h3><p>An admin can turn them on with REQUESTS=true.</p></div>';
    const q = params.get('q') || '', kind = params.get('kind') === 'song' ? 'song' : 'album';
    let results = '';
    if (q) {
      try {
        const r = await api(`/requests/search?kind=${kind}&q=${encodeURIComponent(q)}`);
        results = r.results.length ? r.results.map(reqResult).join('') : `<p class="muted">YouTube Music found no ${kind === 'song' ? 'songs' : 'albums'} for “${esc(q)}”.</p>`;
      } catch (err) { results = `<p class="req-err">${esc(err.message)}</p>`; }
    }
    return `<h1 class="page">Request music</h1>
      <p class="muted req-intro">Type an artist and an album or song. Waveshelf finds it on YouTube Music, downloads it into your library with its cover and details, and it shows up like the rest of your music.${S.me.is_admin || S.me.request_auto ? '' : ' An admin approves requests first.'} Only request music you have the right to download.</p>
      <form id="req-form" class="req-form"><input class="field" name="q" value="${esc(q)}" placeholder="Artist and album or song, e.g. “Joyner Lucas ADHD”" autocomplete="off" required>
        <select class="field" name="kind"><option value="album">Albums</option><option value="song" ${kind === 'song' ? 'selected' : ''}>Songs</option></select>
        <button class="btn primary">Search</button></form>
      ${q ? `<h2 class="sec">${kind === 'song' ? 'Songs' : 'Albums'} on YouTube Music</h2><div class="req-results">${results}</div>` : ''}
      <h2 class="sec">${S.me.is_admin ? 'Requests' : 'Your requests'}</h2>${S.me.is_admin ? '<p class="muted req-where" id="req-where"></p>' : ''}<div id="req-list"><p class="muted">Loading…</p></div>
      ${q ? '' : '<section id="req-suggest"></section>'}`;
  },

  async search(params) {
    setGradient('#1b2430');
    const q = params.get('q') || '';
    const input = $('#search-input');
    if (document.activeElement !== input) input.value = q;
    setTimeout(() => input.focus(), 0);
    if (!q) {
      return `<h1 class="page">Search</h1><p class="muted">Find songs, albums, artists, playlists and podcast episodes. Tip: press <b>/</b> anywhere to jump here.</p>
        <div class="actions"><button class="btn primary" data-act="shuffle-all">${ICON.shuffle.replace('<svg', '<svg style="width:16px;height:16px;vertical-align:-3px"')} Shuffle my whole library</button>
        ${S.me.requests ? '<a class="btn" href="#/requests">Request music you don’t have</a>' : ''}</div>`;
    }
    const r = await api('/search?q=' + encodeURIComponent(q));
    const total = Object.values(r).reduce((n, a) => n + a.length, 0);
    if (!total) return `<div class="empty"><h3>No results for “${esc(q)}”</h3><p>Check the spelling, or try fewer words. Looking for a new podcast? <a href="#/podcasts?q=${encodeURIComponent(q)}"><u>Search the podcast directory</u></a>.</p>
      ${S.me.requests ? `<p><a class="btn primary" href="#/requests?q=${encodeURIComponent(q)}">Request “${esc(q)}”</a></p>` : ''}</div>`;
    return `${S.me.requests ? `<p class="req-hint muted">Not what you wanted? <a href="#/requests?q=${encodeURIComponent(q)}">Request it</a></p>` : ''}
      ${r.tracks.length ? `<h2 class="sec">Songs</h2>${trackList(r.tracks.slice(0, 20))}` : ''}
      ${r.artists.length ? `<h2 class="sec">Artists</h2><div class="grid">${r.artists.map(artistCard).join('')}</div>` : ''}
      ${r.albums.length ? `<h2 class="sec">Albums</h2><div class="grid">${r.albums.map(a => albumCard(a)).join('')}</div>` : ''}
      ${r.playlists.length ? `<h2 class="sec">Playlists</h2><div class="grid">${r.playlists.map(playlistCard).join('')}</div>` : ''}
      ${r.podcasts.length ? `<h2 class="sec">Podcasts</h2><div class="grid">${r.podcasts.map(podcastCard).join('')}</div>` : ''}
      ${r.episodes.length ? `<h2 class="sec">Episodes</h2><div class="episodes">${r.episodes.map(e => episodeRow(e, { showPodcast: true, compact: true })).join('')}</div>` : ''}`;
  },

  async library(params, tab = 'albums') {
    setGradient('#20232b');
    const tabs = ['albums', 'artists', 'songs', 'playlists'].map(t => `<a class="chip ${t === tab ? 'active' : ''}" href="#/library/${t}">${t[0].toUpperCase() + t.slice(1)}</a>`).join('')
      + '<a class="chip" href="#/history">History</a><a class="chip" href="#/stats">Your stats</a>';
    let body = '', extra = '';
    if (tab === 'albums') {
      const sort = params.get('sort') || store.get('albumSort', 'recent');
      store.set('albumSort', sort);
      const type = params.get('type') || '';
      const albums = await api(`/albums?sort=${sort}${type ? '&type=' + type : ''}`);
      const types = [['', 'All'], ['album', 'Albums'], ['single', 'Singles & EPs'], ['compilation', 'Compilations'], ['live', 'Live'], ['soundtrack', 'Soundtracks']];
      extra = `<span class="type-chips">${types.map(([v, l]) => `<a class="chip small ${v === type ? 'active' : ''}" href="#/library/albums?sort=${sort}${v ? '&type=' + v : ''}">${l}</a>`).join('')}</span>`
        + sortSelect(['recent:Recently added', 'name:Name', 'artist:Artist', 'year:Year', 'random:Random'], sort, 'albums');
      const letterOf = { name: a => a.sort_title || a.title, artist: a => a.artist_sort || a.artist }[sort];
      body = albums.length ? bigGrid(albums, a => albumCard(a), letterOf)
        : type ? '<div class="empty"><h3>Nothing here</h3><p>Release types come from the online lookup; unmatched albums only show under “All”.</p></div>' : emptyLib();
    } else if (tab === 'artists') {
      const artists = await api('/artists');
      body = artists.length ? bigGrid(artists, artistCard, a => a.sort_name || a.name) : emptyLib();
    } else if (tab === 'songs') {
      const sort = params.get('sort') || store.get('songSort', 'artist');
      store.set('songSort', sort);
      extra = sortSelect(['artist:Artist', 'title:Title', 'album:Album', 'recent:Recently added'], sort, 'songs');
      const page = await api(`/tracks?sort=${sort}&limit=${Math.min(3000, Math.max(300, RESTORE?.songs || 0))}`);
      const id = registerList([]);
      body = page.total ? `<div class="actions"><button class="fab big" data-act="shuffle-all" title="Shuffle all">${ICON.shuffle}</button>
          <span class="muted">${page.total.toLocaleString()} songs</span></div>
        <div id="songs-wrap">${trackList(page.items, { id })}</div>
        ${page.total > page.items.length ? `<button class="btn load-more" id="load-more" data-offset="${page.items.length}" data-sort="${sort}" data-list="${id}">Load more</button>` : ''}` : emptyLib();
      S.songsRaw = page.items;
    } else {
      body = `<div class="grid"><div class="card" data-href="#/liked"><div class="art"><span class="liked-art" style="width:100%;height:100%;font-size:60px;border-radius:8px">♥</span></div><div class="t">Liked Songs</div><div class="s">Auto playlist</div></div>
        ${S.playlists.map(playlistCard).join('')}
        <div class="card" data-act="new-playlist"><div class="art"><span class="liked-art" style="width:100%;height:100%;font-size:60px;border-radius:8px;background:var(--raised)">+</span></div><div class="t">New playlist</div><div class="s">&nbsp;</div></div></div>
`;
      extra = `<span class="pl-tools"><button class="btn small" data-act="new-smart">✦ New smart playlist</button>
        <button class="btn small" data-act="import-playlist" title="Bring in a playlist (.m3u or .m3u8) from another music player">Import playlist file</button></span>`;
    }
    // Section tabs on one row; the filters and sort for that section on their own row underneath.
    return `<h1 class="page">Your Library</h1><div class="tabs">${tabs}</div>${extra ? `<div class="tabs tab-tools">${extra}</div>` : ''}${body}`;
  },

  async album(params, id) {
    const a = await api('/albums/' + id);
    const listId = registerList([]);
    gradientFromImage(coverUrl.album(a.id, 128));
    const genre = a.genre || a.tracks.find(t => t.genre)?.genre;
    const admin = S.me.is_admin;
    const lookup = !admin ? '' : a.mb_status === 'not_found' ? '<span class="badge" title="No match found on MusicBrainz">Not found online</span>'
      : a.mb_status === 'ignored' ? '<span class="badge" title="Online lookup is off for this album">Using file tags</span>'
        : !a.mb_status ? '<span class="badge">Looking up…</span>' : '';
    return `${hero(coverUrl.album(a.id, 640), a.title,
      `<p class="meta">${releaseKind(a)} by <a href="#/artist/${a.artist_id}">${esc(a.artist)}</a>${a.year ? `, ${a.year}` : ''}</p>
       <p class="meta-sub">${plural(a.track_count, 'song')}, ${fmtLong(a.duration)}${genre ? `. ${esc(genre)}` : ''}</p>`)}
      <div class="actions">${listActions(listId).replace(/^<div class="actions">|<\/div>$/g, '')}
        ${admin ? `<button class="icon-btn" id="album-more" title="Album info options" style="font-size:22px">⋯</button>` : ''}${lookup}</div>
      ${trackList(a.tracks, { id: listId, showAlbum: false, showCover: false, numbering: 'track', discs: true })}
      ${a.release_date || a.label ? `<div class="release-foot">${a.release_date ? `<div>${esc(fullDate(a.release_date))}</div>` : ''}
        ${a.label ? `<div>℗ ${esc(a.label)}</div>` : ''}</div>` : ''}
      ${a.more?.length ? `<h2 class="sec"><span>More by <a href="#/artist/${a.artist_id}">${esc(a.artist)}</a></span></h2><div class="grid hrow">${a.more.map(al => albumCard(al)).join('')}</div>` : ''}`;
  },

  async artist(params, id, sub) {
    const a = await api('/artists/' + id);
    if (sub === 'songs') return artistSongs(a, params);
    const listId = registerList([]);
    gradientFromImage(coverUrl.artist(a.id, 128));
    const top = a.tracks.slice(0, 10);
    const groups = {};
    a.albums.forEach(al => (groups[discGroup(al)] ||= []).push(al));
    const order = ['Albums', 'Singles & EPs', 'Live', 'Compilations', 'More releases'];
    const years = a.begin_year ? `${a.begin_year}${a.end_year ? '–' + a.end_year : a.artist_type === 'Person' ? '' : '–present'}` : '';
    const kindWord = a.artist_type === 'Group' ? 'Band' : a.artist_type === 'Person' ? 'Solo artist' : a.artist_type || 'Artist';
    const facts = `${kindWord}${a.area ? ` from ${esc(a.area)}` : ''}${years ? `, ${years}` : ''}`;
    const html = `${hero(coverUrl.artist(a.id, 640), a.name,
      `<p class="meta">${facts}</p><p class="meta-sub">${plural(a.albums.length, 'release')} and ${plural(a.tracks.length, 'song')} on your shelf</p>`,
      { round: true, vinyl: false })}
      ${listActions(listId, false)}
      ${a.tracks.length ? `<h2 class="sec">Popular</h2>${trackList(top)}
        <div class="actions"><a class="btn small" href="#/artist/${a.id}/songs">Show all ${plural(a.tracks.length, 'song')}</a></div>` : ''}
      ${order.filter(g => groups[g]).map(g => `<h2 class="sec">${g}</h2><div class="grid">${groups[g].map(al =>
        albumCard(al, g === 'Albums' ? plural(al.track_count, 'song') : releaseKind(al))).join('')}</div>`).join('')}
      ${a.appears_on.length ? `<h2 class="sec">Appears on</h2><div class="grid">${a.appears_on.map(al => albumCard(al)).join('')}</div>` : ''}
      <div id="similar" data-artist="${a.id}"></div>
      ${a.bio || a.genres ? `<h2 class="sec">About</h2><div class="about">
        ${a.has_image ? `<img src="${coverUrl.artist(a.id)}" alt="">` : ''}<div>
        ${a.genres ? `<div class="genres">${a.genres.split(', ').map(g => `<span class="chip">${esc(g)}</span>`).join('')}</div>` : ''}
        ${a.bio ? `<p>${esc(a.bio)}</p>` : ''}
        ${a.bio_url ? `<a class="muted" href="${esc(a.bio_url)}" target="_blank" rel="noopener">Read more on Wikipedia ↗</a>` : ''}
        ${a.mbid ? `<a class="muted" style="margin-left:14px" href="https://musicbrainz.org/artist/${esc(a.mbid)}" target="_blank" rel="noopener">MusicBrainz ↗</a>` : ''}</div></div>` : ''}`;
    S.lists[listId] = { items: a.tracks.map(trackItem) };
    return html;
  },

  async playlist(params, id) {
    const p = await api('/playlists/' + id);
    S.openPlaylist = p;
    const listId = registerList([]);
    gradientFromImage(`/api/covers/playlist/${p.id}?s=128`);
    const total = p.tracks.reduce((n, t) => n + (t.duration || 0), 0);
    const rulesText = p.smart ? describeRules(p.rules) : '';
    return `${hero(`/api/covers/playlist/${p.id}?v=${Date.now()}&s=640`, p.name,
      `<p class="meta">${p.smart ? '✦ Smart playlist' : 'Playlist'} by ${esc(S.me.username)}</p>${rulesText ? `<p class="desc">${esc(rulesText)}</p>` : ''}
       <p class="meta-sub">${plural(p.tracks.length, 'song')}${total ? `, ${fmtLong(total)}` : ''}</p>`)}
      <div class="actions">
        ${p.tracks.length ? `<button class="fab big" data-act="play-list" data-list="${listId}" title="Play">${ICON.play}</button>
        <button class="icon-btn big" data-act="shuffle-list" data-list="${listId}" title="Shuffle">${ICON.shuffle}</button>` : ''}
        ${p.smart ? '<button class="btn small" id="pl-rules">Edit rules</button>' : '<button class="btn small" id="pl-rename">Rename</button>'}
        <button class="icon-btn" id="pl-more" title="More options" aria-label="More options">⋯</button>
        ${p.tracks.length && !p.smart ? '<span class="hint">Drag songs to reorder them. Right-click a song for more.</span>' : ''}</div>
      ${p.tracks.length ? trackList(p.tracks, { id: listId, playlistId: p.smart ? null : p.id }) : p.smart
        ? '<div class="empty"><h3>No songs fit these rules yet</h3><p>Change the rules, or wait: songs that fit are added here by themselves.</p></div>'
        : '<div class="empty"><h3>This playlist is empty</h3><p>Use the ⋯ menu on any song (or right-click it) and choose “Add to playlist”.</p></div>'}`;
  },

  async liked() {
    setGradient('#2c2470');
    const tracks = await api('/likes');
    const listId = registerList([]);
    return `${hero('<div class="sleeve-art liked-sleeve">♥</div>', 'Liked Songs',
      `<p class="meta">Every song you’ve hearted</p><p class="meta-sub">${plural(tracks.length, 'song')}</p>`)}
      ${tracks.length ? listActions(listId) + trackList(tracks, { id: listId }) :
        '<div class="empty"><h3>Songs you like will appear here</h3><p>Save songs by tapping the ♡ icon.</p></div>'}`;
  },

  async podcasts(params) {
    setGradient('#3a2a1c');
    const d = await api('/podcasts');
    const q = params.get('q') || '';
    const src = d.sources || {};
    const searched = ['Apple Podcasts', src.youtube && 'YouTube', src.podcastindex && 'Podcast Index'].filter(Boolean);
    const tip = !src.podcastindex && S.me.is_admin
      ? ' Add a free <a href="https://api.podcastindex.org" target="_blank" rel="noopener"><u>Podcast Index key</u></a> to search millions of independent shows too.' : '';
    const discover = '<h2 class="sec">Discover</h2><div id="discover"><p class="muted">Loading the charts…</p></div>';
    return `<h1 class="page">Podcasts</h1>
      <div class="panel" style="max-width:none"><form id="pod-search" class="form-row">
        <input class="field" name="q" value="${esc(q)}" placeholder="Search podcasts, or paste an RSS, Apple Podcasts or YouTube link">
        <button class="btn primary">Search</button>
        ${d.podcasts.length ? '<button type="button" class="btn" id="pod-refresh-all">Check for new episodes</button>' : ''}</form>
        <p class="hint" style="margin:2px 0 0">Searches ${searched.join(', ').replace(/, ([^,]*)$/, ' and $1')}. A YouTube channel or playlist link is followed like a podcast.${tip}</p>
        <div id="pod-results"></div></div>
      ${d.in_progress.length ? `<h2 class="sec">Continue listening</h2><div class="episodes">${d.in_progress.map(e => episodeRow(e, { showPodcast: true, compact: true })).join('')}</div>` : ''}
      ${d.podcasts.length ? `<h2 class="sec">Your shows</h2><div class="grid">${d.podcasts.map(podcastCard).join('')}</div>` : discover}
      ${d.latest.length ? `<h2 class="sec">Latest episodes</h2><div class="episodes">${d.latest.map(e => episodeRow(e, { showPodcast: true })).join('')}</div>` : ''}
      ${d.podcasts.length ? '<section id="pod-recs"></section>' : ''}
      ${d.podcasts.length ? discover : ''}`;
  },

  async podcast(params, id) {
    const p = await api('/podcasts/' + id);
    gradientFromImage(coverUrl.podcast(p.id));
    const unplayed = p.episodes.filter(e => !e.completed);
    const listId = registerList(unplayed.slice().reverse().map(episodeItem));
    const yt = p.kind === 'youtube';
    return `${hero(p.image_url || coverUrl.podcast(p.id), p.title,
      `<p class="meta">${yt ? 'YouTube channel, followed as a podcast' : `Podcast${p.author ? ` by ${esc(p.author)}` : ''}`}</p>
       ${p.description ? `<p class="desc">${esc(p.description)}</p>` : ''}
       <p class="meta-sub">${plural(p.episodes.length, 'episode')}${p.last_refresh ? `. Checked for new ones ${fmtDate(p.last_refresh)}` : ''}</p>`, { vinyl: false })}
      <div class="actions">
        ${p.subscribed ? `<button class="btn" id="pod-unsub" data-id="${p.id}">Unsubscribe</button>` : `<button class="btn primary" id="pod-sub" data-url="${esc(p.feed_url)}">Subscribe</button>`}
        <button class="btn" id="pod-refresh" data-id="${p.id}">Refresh</button>
        ${unplayed.length > 1 ? `<button class="btn" data-act="play-list" data-list="${listId}" title="Oldest unplayed first">Play unplayed in order</button>` : ''}
        ${p.link ? `<a class="btn" href="${esc(p.link)}" target="_blank" rel="noopener">${yt ? 'YouTube' : 'Website'} ↗</a>` : ''}
        ${p.last_error ? `<span class="error">Last refresh failed: ${esc(p.last_error)}</span>` : ''}</div>
      ${p.max_episodes ? `<p class="muted ep-limit">Waveshelf keeps the ${p.max_episodes} newest episodes of each show${p.episodes.length > p.max_episodes ? ', plus ones you\'re partway through or downloaded yourself' : ''}.</p>` : ''}
      ${p.subscribed ? `<label class="auto-dl" title="Keeps the ${p.auto_episodes} newest episodes on the server">
        <input type="checkbox" id="pod-auto" data-id="${p.id}" ${p.auto_download ? 'checked' : ''}><span class="switch" aria-hidden="true"></span>
        <span><b>Auto-download</b><br><small class="muted">Keeps the ${p.auto_episodes} newest episodes on the server. Each new episode takes the place of one you've played (or the oldest, if you're behind).</small></span></label>` : ''}
      <div class="episodes">${p.episodes.map(e => episodeRow(e)).join('') || '<p class="muted">No episodes found in this feed.</p>'}</div>`;
  },

  async settings() {
    setGradient('#22262c');
    const q = S.settings.quality || 'original';
    let html = `<h1 class="page">Settings</h1>
      <div class="panel"><h3>Account</h3><p>Signed in as <b>${esc(S.me.username)}</b>${S.me.is_admin ? ' <span class="badge green">admin</span>' : ''}</p>
        <form id="pw-form" class="form-row"><input class="field" type="password" name="current" placeholder="Current password" required autocomplete="current-password">
        <input class="field" type="password" name="new" placeholder="New password" required minlength="6" autocomplete="new-password"><button class="btn">Change password</button></form>
        <button class="btn" id="logout">Sign out</button></div>
      <div class="panel"><h3>Playback</h3>
        <div class="form-row"><label style="flex:1">Streaming quality<br><small class="muted">${S.me.transcoding ? 'Lower bitrates save data on phones and slow connections (re-encoded to MP3 on the server).' : 'Install ffmpeg on the server to enable lower-bitrate streaming.'}</small></label>
        <select id="quality" ${S.me.transcoding ? '' : 'disabled'}>${[['original', 'Original file'], ['320', 'Very high (320 kbps)'], ['192', 'High (192 kbps)'], ['128', 'Normal (128 kbps)'], ['96', 'Data saver (96 kbps)']]
        .map(([v, l]) => `<option value="${v}" ${v === q ? 'selected' : ''}>${l}</option>`).join('')}</select></div>
        <label class="auto-dl level-row"><input type="checkbox" id="level" ${S.settings.level === false ? '' : 'checked'}><span class="switch" aria-hidden="true"></span>
          <span><b>Volume leveling</b><br><small class="muted">Turns down songs that are much louder than the rest, so you don't have to reach for the volume between tracks.</small></span></label>
        <label class="auto-dl level-row"><input type="checkbox" id="trim" ${trimOn() ? 'checked' : ''}><span class="switch" aria-hidden="true"></span>
          <span><b>Skip silence</b><br><small class="muted">Skips the quiet seconds some songs start or end with.</small></span></label>
        <div class="form-row"><label style="flex:1">Song changes<br><small class="muted">${NATIVE ? 'In the Android app songs follow each other without a gap. Blending is in the browser.' : 'Blend each song into the next. Songs that follow each other on the same album always flow straight on.'}</small></label>
          <select id="blend" ${NATIVE ? 'disabled' : ''}>${[[0, 'No blend (gapless)'], [2, 'Blend 2 seconds'], [3, 'Blend 3 seconds'], [5, 'Blend 5 seconds'], [8, 'Blend 8 seconds']]
          .map(([v, l]) => `<option value="${v}" ${v === blendSeconds() ? 'selected' : ''}>${l}</option>`).join('')}</select></div>
        <div class="form-row"><label style="flex:1">Equalizer<br><small class="muted">${eqActive() ? `On: ${esc(EQ_PRESETS[eqConf().preset]?.[0] || 'Custom')}` : 'Off'}</small></label>
          <button class="btn small" data-act="eq">Adjust</button></div>
        <div class="form-row"><label style="flex:1">Full-screen player<br><small class="muted">Show the album cover large, or on a spinning record.</small></label>
          <select id="np-style"><option value="art">Album cover</option><option value="turntable" ${S.settings.npStyle === 'turntable' ? 'selected' : ''}>Turntable</option></select></div>
        ${NATIVE ? '' : '<p class="hint" style="margin:10px 0 0">Waveshelf for Android plays in the background with lock-screen controls: <a href="https://github.com/zacadieux/Waveshelf/releases" target="_blank" rel="noopener"><u>download it from GitHub</u></a>.</p>'}
        <p class="keys"><kbd>Space</kbd> play or pause <kbd>←</kbd><kbd>→</kbd> skip 10 seconds <kbd>Shift</kbd>+<kbd>←</kbd><kbd>→</kbd> previous or next song <kbd>/</kbd> search <button class="btn small" data-act="shortcuts">All shortcuts</button></p></div>
      <div class="panel" id="lb-panel"><h3>ListenBrainz</h3><p class="muted">Loading…</p></div>`;
    if (NATIVE) {
      html += `<div class="panel"><h3>Android app</h3>
        <p>Version ${esc(NATIVE.appVersion())}, connected to <code>${esc(location.host)}</code>.</p>
        <div class="form-row"><button class="btn primary" id="app-update">Check for updates</button>
          <button class="btn" id="app-server">Change server</button></div></div>`;
    }
    if (S.me.is_admin) {
      const [st, users] = await Promise.all([api('/admin/status'), api('/admin/users')]);
      const c = st.counts, sc = st.scan;
      html += `<div class="panel"><h3>Library</h3>
        <div class="stats"><div class="stat"><b>${c.tracks.toLocaleString()}</b><span>songs</span></div><div class="stat"><b>${c.albums.toLocaleString()}</b><span>albums</span></div>
          <div class="stat"><b>${c.artists.toLocaleString()}</b><span>artists</span></div><div class="stat"><b>${fmtBytes(c.bytes)}</b><span>on disk</span></div>
          <div class="stat"><b>${Math.round(c.seconds / 3600).toLocaleString()} h</b><span>of music</span></div><div class="stat"><b>${c.podcasts}</b><span>podcasts</span></div></div>
        <p class="muted" style="font-size:14px">Music folders: ${st.music_dirs.map((d, i) => `<code>${esc(d)}</code>${st.music_dirs_ok[i] ? '' : ' <span class="error">(not found)</span>'}`).join(', ')}<br>
        ${st.leveling.enabled ? `Volume leveling: ${st.leveling.known.toLocaleString()} of ${c.tracks.toLocaleString()} songs measured${st.leveling.pending ? `, ${st.leveling.pending.toLocaleString()} to go${st.leveling.running ? ' (measuring in the background)' : ''}` : ''}.<br>` : ''}
        ffmpeg is ${st.ffmpeg ? 'installed' : 'not installed'}. Last scan: ${st.last_scan ? new Date(st.last_scan * 1000).toLocaleString() : 'never'}</p>
        <div id="scan-status" class="muted" style="font-size:14px;margin-bottom:10px">${scanText(sc)}</div>
        <div class="form-row"><button class="btn primary" id="scan-btn">Scan for changes</button><button class="btn" id="scan-full">Full rescan</button>
          <button class="btn" id="refresh-pods">Refresh all podcasts</button></div>
        ${await duplicatesBlock()}</div>
        <div class="panel"><h3>Users</h3>
        <p class="muted">People can ask for an account from the sign-in page; they can't sign in until an admin approves them.
          ${!NATIVE && 'Notification' in window && Notification.permission !== 'granted' ? '<button class="btn small" id="notify-accounts">Notify me in this browser</button>' : ''}</p>
        ${users.map(u => `<div class="user-row${u.approved ? '' : ' pending'}"><span>${esc(u.username)} ${u.is_admin ? '<span class="badge green">admin</span>' : ''}${!u.is_admin && u.request_auto ? ' <span class="badge">requests without approval</span>' : ''}${u.approved ? '' : ' <span class="badge">waiting for approval</span>'}</span>
          ${u.id === S.me.id ? '<span class="muted">you</span>' : u.approved
            ? `<button class="btn small" data-usermenu="${u.id}" data-name="${esc(u.username)}" data-admin="${u.is_admin ? 1 : 0}" data-reqauto="${u.request_auto ? 1 : 0}">Manage</button>`
            : `<span class="user-acts"><button class="btn small primary" data-approve="${u.id}" data-name="${esc(u.username)}">Approve</button><button class="btn small" data-deny="${u.id}" data-name="${esc(u.username)}">Decline</button></span>`}</div>`).join('')}
        <form id="user-form" class="form-row" style="margin-top:14px"><input class="field" name="username" placeholder="Username" required>
          <input class="field" name="password" type="password" placeholder="Password (6+ chars)" required minlength="6">
          <label><input type="checkbox" name="is_admin"> Admin</label><button class="btn">Add user</button></form></div>`;
      if (sc.running) pollScan();
      html += `<div class="panel"><h3>Online music info</h3><div id="md-panel">${await metadataPanel()}</div></div>`;
      html += `<div class="panel"><h3>Flagged songs</h3><div id="flag-panel">${await flagPanel()}</div></div>`;
      html += `<div class="panel"><h3>Backups</h3><div id="backup-panel">${await backupPanel()}</div></div>`;
    }
    return html;
  },
};

async function metadataPanel() {
  const m = await api('/admin/metadata');
  const al = m.albums, st = m.status;
  const n = k => (al[k] || 0);
  const total = Object.values(al).reduce((a, b) => a + b, 0);
  clearTimeout(S.mdTimer);
  if (st.running) S.mdTimer = setTimeout(async () => { const el = $('#md-panel'); if (el) { el.innerHTML = await metadataPanel(); wireMetadataPanel(); } }, 2000);
  const via = Object.entries(m.matched_by || {}).map(([k, v]) => `${k} ${v}`).join(', ');
  return `<p class="muted" style="font-size:14px;margin-top:-6px">Albums are matched with ${esc(m.sources.join(', then '))} for proper titles, track numbers, years, release types and sorting. Missing artwork, genres and artist photos are filled in from whichever source has them. Your music files are never changed.</p>
    ${m.enabled ? '' : '<p class="error">Turned off (METADATA_LOOKUP=false).</p>'}
    <div class="stats"><div class="stat"><b>${n('matched') + n('manual')}</b><span>albums matched</span></div>
      <div class="stat"><b>${n('pending') + n('error')}</b><span>waiting</span></div><div class="stat"><b>${n('not_found')}</b><span>not found</span></div>
      <div class="stat"><b>${n('ignored')}</b><span>using file tags</span></div><div class="stat"><b>${m.artists_with_photos}</b><span>artist photos</span></div></div>
    <p class="muted" style="font-size:14px">${st.running ? `<b style="color:var(--text)">${esc(st.phase)}…</b> ${esc(st.current)} <br>${st.processed} done this run (MusicBrainz allows about 1 request per second, so a big library takes a while the first time).`
      : st.finished ? `Last run: ${new Date(st.finished * 1000).toLocaleString()}: ${st.processed ? `${st.matched} matched, ${st.not_found} not found` : 'nothing new to look up'}.` : total ? 'Runs automatically after each library scan.' : ''}
      ${st.last_error ? `<br><span class="error">${esc(st.last_error)}</span>` : ''}
      ${via ? `<br>Matched through ${esc(via)}.` : ''}
      <br>Song recognition for untagged files (AcoustID): ${m.acoustid ? 'on' : m.acoustid_key_set ? 'key set, but <code>fpcalc</code> is missing' : 'off — set ACOUSTID_API_KEY to enable'}.</p>
    ${paceTable(m)}
    <div class="form-row"><button class="btn primary" id="md-run" ${m.enabled ? '' : 'disabled'}>Look up new music now</button>
      <button class="btn" id="md-retry" ${m.enabled ? '' : 'disabled'}>Retry everything not found</button></div>`;
}
async function backupPanel() {
  const b = await api('/admin/backups');
  const every = !b.every_days ? 'Automatic backups are off (BACKUP_DAYS=0).'
    : `Accounts, playlists, likes, play history and podcast progress are copied ${b.every_days === 1 ? 'every day' : `every ${b.every_days} days`}; the newest ${b.keep} are kept in <code>${esc(b.folder)}</code>.`;
  const kind = n => n.includes('before-restore') ? ' <span class="badge">before a restore</span>' : n.includes('uploaded') ? ' <span class="badge">uploaded</span>' : '';
  const rows = b.backups.map(x => `<div class="user-row"><span>${new Date(x.created * 1000).toLocaleString()} <span class="muted">${fmtBytes(x.size)}</span>${kind(x.name)}</span>
    <span class="user-acts"><a class="btn small" href="/api/admin/backups/${encodeURIComponent(x.name)}" download>Download</a>
    <button class="btn small" data-restore="${esc(x.name)}" data-when="${esc(new Date(x.created * 1000).toLocaleString())}">Restore</button></span></div>`).join('');
  return `<p class="muted" style="font-size:14px;margin-top:-6px">${every} Your music files aren't included; they stay where they are.</p>
    ${rows || '<p class="muted">No backups yet.</p>'}
    <div class="form-row" style="margin-top:14px"><button class="btn" id="backup-now">Back up now</button>
      <label class="btn">Restore from a file…<input type="file" id="backup-file" accept=".db,application/octet-stream" hidden></label></div>
    <p class="muted" style="font-size:13px">Restoring puts accounts, playlists, likes, history and podcast progress back as they were in that copy. A copy of how things are now is saved first, so you can undo it.</p>`;
}
async function duplicatesBlock() {
  const d = await api('/admin/duplicates');
  if (!d.enabled) return '<p class="muted dup-note">Duplicate files are shown (HIDE_DUPLICATES=false).</p>';
  if (!d.duplicates.length) return '<p class="muted dup-note">No duplicate files found.</p>';
  const why = { 'copy-name': 'named as a copy', identical: 'identical file', 'same-song': 'same song' };
  const short = p => p.split('/').slice(-3).join('/');
  return `<details class="dups"><summary>${plural(d.duplicates.length, 'duplicate file')} hidden from the library</summary>
    <p class="muted dup-note">Files named "Song (1)" or "Song - Copy", identical files, and extra copies of the same song are hidden; the best copy stays, with its likes and playlists. Nothing is deleted from disk.</p>
    <div class="dup-list">${d.duplicates.map(x => `<div class="dup-row"><div class="ellipsis" title="${esc(x.path)}">${esc(short(x.path))}</div>
      <div class="muted ellipsis" title="${esc(x.kept_path)}">${why[x.reason] || x.reason} of ${esc(short(x.kept_path))}</div></div>`).join('')}</div></details>`;
}
async function flagPanel() {
  const d = await api('/admin/flags');
  const rows = d.flags.map(f => `<div class="flag-row">
      <label class="flag-check"><input type="checkbox" value="${f.id}"></label>
      <div class="flag-info"><div class="ellipsis"><b>${esc(f.title || f.path.split('/').pop())}</b>${f.artist ? ` <span class="muted">· ${esc(f.artist)}</span>` : ''}</div>
        <div class="muted flag-why">${esc(d.reasons[f.reason] || f.reason)}${f.note ? `: ${esc(f.note)}` : ''} <span>(${esc(f.username || 'someone')}, ${fmtDate(f.created)})</span></div>
        <div class="muted flag-path ellipsis" title="${esc(f.path)}">${esc(f.path)}</div></div>
      <span class="flag-btns">${f.track_id ? `<button class="btn small" data-act="edit-song" data-id="${f.track_id}">Edit</button>` : ''}
      ${f.album_id ? `<a class="btn small" href="#/album/${f.album_id}">Album</a>` : ''}</span></div>`).join('');
  return `<p class="muted" style="font-size:14px;margin-top:-6px">Songs listeners flagged with the ⚑ button. They're also listed in <code>${esc(d.file)}</code> on the server.
      A flag clears itself after a rescan when the file's tags change or the file is removed.</p>
    ${rows ? `<div class="flag-list">${rows}</div>` : '<p class="muted">Nothing flagged right now.</p>'}
    <div class="form-row" style="margin-top:14px">${rows ? '<button class="btn" id="flags-fixed">Mark selected as fixed</button>' : ''}
      <a class="btn" href="/api/admin/flags/file" download>Download the list</a></div>`;
}
function wireFlagPanel() {
  const btn = $('#flags-fixed');
  if (!btn) return;
  btn.onclick = async () => {
    const ids = [...document.querySelectorAll('#flag-panel .flag-check input:checked')].map(x => +x.value);
    if (!ids.length) return toast('Tick the songs that are fixed first', true);
    const r = await api('/admin/flags/fixed', { method: 'POST', body: { ids } });
    toast(`${plural(r.closed, 'song')} marked fixed`);
    $('#flag-panel').innerHTML = await flagPanel(); wireFlagPanel();
  };
}
async function restoreBackup(what, run) {
  if (!await confirmModal('Restore this backup?', `Everything goes back to how it was ${what}: accounts, playlists, likes, history and podcast progress. How things are now is saved as a backup first, so you can undo this.`, 'Restore')) return;
  toast('Restoring…');
  try {
    const r = await run();
    toast(`Restored: ${plural(r.users, 'account')}, ${plural(r.playlists, 'playlist')}`);
    setTimeout(() => location.reload(), 1200);  // sign-ins may have changed with it
  } catch (e) { toast(e.message, true); }
}
async function uploadBackup(file, url) {
  const r = await fetch(url, { method: 'POST', body: file, headers: { 'content-type': 'application/octet-stream' } });
  const j = await r.json().catch(() => ({}));
  if (!r.ok) throw new Error(j.detail || `Upload failed (${r.status})`);
  return j;
}
function wireBackupPanel() {
  for (const b of $$('[data-restore]')) b.onclick = () => restoreBackup(`on ${b.dataset.when}`,
    () => api(`/admin/backups/${encodeURIComponent(b.dataset.restore)}/restore`, { method: 'POST' }));
  const file = $('#backup-file');
  if (file) file.onchange = async () => {
    const f = file.files[0]; file.value = '';
    if (!f) return;
    let kept;
    try { toast('Checking the file…'); kept = await uploadBackup(f, '/api/admin/backups/upload'); }
    catch (e) { return toast(e.message, true); }
    restoreBackup(`in ${f.name}`, () => api(`/admin/backups/${encodeURIComponent(kept.name)}/restore`, { method: 'POST' }));
  };
  const btn = $('#backup-now');
  if (!btn) return;
  btn.onclick = async () => {
    btn.disabled = true; btn.textContent = 'Backing up…';
    try { await api('/admin/backups', { method: 'POST' }); toast('Backup saved'); }
    catch (e) { toast(e.message, true); }
    $('#backup-panel').innerHTML = await backupPanel(); wireBackupPanel();
  };
}
function paceTable(m) {
  const rows = (m.pace || []).filter(p => p.total);
  if (!rows.length) return '';
  const every = s => s >= 1 ? `1 per ${s.toFixed(s % 1 ? 1 : 0)} s` : `${Math.round(1 / s)} per s`;
  return `<details class="pace"><summary>Online sources: ${rows.filter(p => p.resting_seconds).length ? `${rows.filter(p => p.resting_seconds).length} resting` : 'all fine'}</summary>
    <p class="muted dup-note">Waveshelf spaces out its requests to every service (at most the rate shown, a little random, and an hourly cap) so it never overloads them.
      If a service asks it to slow down, that service rests for a while and the others carry on. Pace: <b>${esc(m.pace_setting)}</b> (LOOKUP_PACE = gentle, normal or fast).</p>
    <div class="pace-list"><div class="pace-row pace-head"><span>Source</span><span>Pace</span><span>Last hour</span><span>Status</span></div>
    ${rows.map(p => `<div class="pace-row"><span>${esc(p.source)}</span><span class="muted">${every(p.every_seconds)}</span>
      <span class="muted">${p.last_hour} of ${p.per_hour}</span>
      <span>${p.resting_seconds ? `<span class="badge">resting ${p.resting_seconds < 90 ? p.resting_seconds + ' s' : Math.round(p.resting_seconds / 60) + ' min'}</span>` : p.last_hour >= p.per_hour ? '<span class="badge">hourly cap</span>' : '<span class="badge green">ok</span>'}
        ${p.slowdowns ? `<span class="muted pace-note">asked to slow down ${p.slowdowns}×</span>` : ''}</span></div>`).join('')}</div></details>`;
}
function wireMetadataPanel() {
  const go = retry => async () => { await api('/admin/metadata/run', { method: 'POST', body: { retry_failed: retry } }); toast('Lookup started'); setTimeout(async () => { $('#md-panel').innerHTML = await metadataPanel(); wireMetadataPanel(); }, 800); };
  if ($('#md-run')) { $('#md-run').onclick = go(false); $('#md-retry').onclick = go(true); }
}
function scanText(sc) {
  if (sc.running) return `Scanning… ${sc.scanned} files read (${sc.added} new, ${sc.updated} updated)<br><small>${esc(sc.current)}</small>`;
  if (sc.error) return `<span class="error">Last scan failed: ${esc(sc.error)}</span>`;
  if (sc.finished) return `Last scan: ${sc.added} added, ${sc.updated} updated, ${sc.removed} removed${sc.duplicates ? `, ${sc.duplicates} duplicate${sc.duplicates === 1 ? '' : 's'} hidden` : ''}.`;
  return '';
}
let scanTimer = null;
function pollScan() {
  clearTimeout(scanTimer);
  scanTimer = setTimeout(async () => {
    const el = $('#scan-status');
    if (!el) return;
    const st = await api('/admin/status');
    el.innerHTML = scanText(st.scan);
    if (st.scan.running) pollScan(); else { toast('Library scan finished'); route(); }
  }, 1200);
}
const emptyLib = () => `<div class="empty"><h3>Nothing here yet</h3><p>Add music to your music folder${S.me.is_admin ? ' and run a scan from <a href="#/settings"><u>Settings</u></a>' : ''}.</p></div>`;
const sortSelect = (opts, val, tab) => `<select data-sort-tab="${tab}">${opts.map(o => { const [v, l] = o.split(':'); return `<option value="${v}" ${v === val ? 'selected' : ''}>${l}</option>`; }).join('')}</select>`;
// ------------------------------------------------------------------ big grids, A–Z, find in list
// Thousands of cards take a while to build on a phone: show the first screenful at once and add the
// rest in small batches in the background. Sorted grids also get an A–Z bar to jump to a letter.
const GRID_FIRST = 72, GRID_BATCH = 240;
function letterFor(name) {
  const c = String(name || '').normalize('NFD').replace(/[\u0300-\u036f]/g, '').trim().charAt(0).toUpperCase();
  return c >= 'A' && c <= 'Z' ? c : '#';
}
function bigGrid(items, render, letterOf) {
  const letters = letterOf ? items.map(it => letterFor(letterOf(it))) : null;
  S.bigGrid = { items, render, letters, done: Math.min(GRID_FIRST, items.length) };
  const az = letters && items.length > 40 ? `<nav class="az" aria-label="Jump to letter">${[...'#ABCDEFGHIJKLMNOPQRSTUVWXYZ'].map(L =>
    `<button data-az="${L}" ${letters.includes(L) ? '' : 'disabled'}>${L}</button>`).join('')}</nav>` : '';
  return `${az}<div class="grid" id="big-grid">${items.slice(0, S.bigGrid.done).map(render).join('')}</div>`;
}
function fillBigGrid(all = false) {
  const g = S.bigGrid, el = $('#big-grid');
  if (!g || !el || g.done >= g.items.length) return;
  const step = () => {
    if (S.bigGrid !== g || !el.isConnected) return;  // the page changed meanwhile
    const end = all ? g.items.length : Math.min(g.items.length, g.done + GRID_BATCH);
    el.insertAdjacentHTML('beforeend', g.items.slice(g.done, end).map(g.render).join(''));
    g.done = end;
    if (g.done < g.items.length) (window.requestIdleCallback || setTimeout)(step, { timeout: 120 });
  };
  step();
}
function jumpToLetter(L) {
  const g = S.bigGrid; if (!g?.letters) return;
  const i = g.letters.indexOf(L); if (i < 0) return;
  if (i >= g.done) fillBigGrid(true);
  const card = $('#big-grid').children[i];
  const main = $('#main');
  main.scrollTo({ top: card.getBoundingClientRect().top - main.getBoundingClientRect().top + main.scrollTop - 90, behavior: 'auto' });
}
// A box that narrows a long song list (playlist, Liked Songs, album, mix) as you type.
function addFindBox() {
  const list = $$('#view .tracks').find(t => t.querySelectorAll('.tr[data-list]').length >= 12);
  const actions = list && $('#view .actions');
  if (!actions || actions.querySelector('.find')) return;
  const id = list.querySelector('.tr[data-list]').dataset.list;
  actions.insertAdjacentHTML('beforeend', `<label class="find" title="Find in this list">${ICON.search}<input type="search" placeholder="Find in list" aria-label="Find in this list"></label>`);
  const input = actions.querySelector('.find input');
  input.oninput = debounce(() => {
    ensureRows(id);
    const q = input.value.trim().toLowerCase().normalize('NFD').replace(/[\u0300-\u036f]/g, '');
    const items = S.lists[id]?.items || [];
    let shown = 0;
    list.querySelectorAll('.tr[data-list]').forEach(r => {
      const it = items[+r.dataset.i];
      const hay = it ? `${it.title} ${it.sub || ''} ${it.album || ''}`.toLowerCase().normalize('NFD').replace(/[\u0300-\u036f]/g, '') : '';
      const hit = !q || hay.includes(q);
      r.classList.toggle('filtered-out', !hit); shown += hit;
    });
    list.classList.toggle('filtering', !!q);
    let none = list.parentElement.querySelector('.find-none');
    if (q && !shown) { if (!none) list.insertAdjacentHTML('afterend', '<p class="find-none muted">No songs match.</p>'); }
    else none?.remove();
  }, 120);
}

const listActions = (listId, queueBtn = true) => `<div class="actions">
  <button class="fab big" data-act="play-list" data-list="${listId}" title="Play">${ICON.play}</button>
  <button class="icon-btn big" data-act="shuffle-list" data-list="${listId}" title="Shuffle">${ICON.shuffle}</button>
  ${queueBtn ? `<button class="btn small" data-act="queue-list" data-list="${listId}">Add to queue</button>
  <button class="btn small" data-act="list-to-playlist" data-list="${listId}">Add to playlist</button>` : ''}</div>`;
function uniqueAlbums(tracks) { const seen = new Set(); return tracks.filter(t => !seen.has(t.album_id) && seen.add(t.album_id)); }

// view-specific wiring after render
function afterRender(name) {
  flushRows(!!RESTORE?.top);  // coming back: build all rows so the saved spot exists
  if ($('#big-grid')) {
    fillBigGrid(!!RESTORE?.top);  // coming back: build it all so the old spot exists
    $('.az') && ($('.az').onclick = e => { const b = e.target.closest('[data-az]'); if (b) jumpToLetter(b.dataset.az); });
  } else S.bigGrid = null;
  if (['album', 'playlist', 'liked', 'mix'].includes(name) || (name === 'artist' && location.hash.includes('/songs'))) addFindBox();
  if (name === 'artist' && $('#similar')) {
    const box = $('#similar');
    api(`/artists/${box.dataset.artist}/similar`).then(list => {
      if (box.isConnected && list.length) box.innerHTML = `<h2 class="sec">Similar artists in your library</h2><div class="grid hrow">${list.map(artistCard).join('')}</div>`;
    }).catch(() => { });
  }
  if (name === 'podcasts' || name === 'podcast') wirePodcasts();
  if (name === 'playlist') {
    const p = S.openPlaylist, id = p.id;
    const rename = async () => {
      const name = await promptModal('Rename playlist', 'Name', p.name);
      if (name) { await api('/playlists/' + id, { method: 'PATCH', body: { name } }); loadPlaylists(); route(); }
    };
    if ($('#pl-rename')) $('#pl-rename').onclick = rename;
    if ($('#pl-rules')) $('#pl-rules').onclick = () => smartEditor(p);
    $('#pl-more').onclick = e => {
      const r = e.currentTarget.getBoundingClientRect();
      showMenu(r.left, r.bottom + 4, [
        ...(p.smart ? [{ label: 'Rename', fn: rename },
          { label: 'Save as regular playlist', fn: async () => { const c = await api(`/playlists/${id}/copy`, { method: 'POST' }); await loadPlaylists(); toast(`Saved ${c.name}`); location.hash = `#/playlist/${c.id}`; } }] : []),
        { label: 'Export playlist file (.m3u8)', fn: () => { const a = document.createElement('a'); a.href = `/api/playlists/${id}/export`; a.download = ''; document.body.append(a); a.click(); a.remove(); } },
        '-',
        { label: 'Delete playlist', fn: async () => {
          if (!await confirmModal('Delete playlist?', `“${p.name}” will be deleted. Your songs stay in the library.`)) return;
          await api('/playlists/' + id, { method: 'DELETE' }); await loadPlaylists(); location.hash = '#/library/playlists';
        } },
      ]);
    };
  }
  if (name === 'library') {
    $$('[data-sort-tab]').forEach(sel => sel.onchange = () => {
      const type = new URLSearchParams(location.hash.split('?')[1] || '').get('type');
      location.hash = `#/library/${sel.dataset.sortTab}?sort=${sel.value}${type ? '&type=' + type : ''}`;
    });
    const more = $('#load-more');
    if (more) more.onclick = async () => {
      const offset = +more.dataset.offset;
      const page = await api(`/tracks?sort=${more.dataset.sort}&limit=300&offset=${offset}`);
      S.songsRaw = S.songsRaw.concat(page.items);
      $('#songs-wrap').innerHTML = trackList(S.songsRaw, { id: more.dataset.list });
      more.dataset.offset = S.songsRaw.length;
      saveScroll({ songs: S.songsRaw.length });  // so Back reloads this many
      if (S.songsRaw.length >= page.total) more.remove();
    };
  }
  if (name === 'settings') { wireSettings(); lbPanel(); }
  if (name !== 'requests') { clearTimeout(reqPoll); clearTimeout(suggestPoll); }
  if (name === 'requests' && $('#req-form')) {
    drawRequests().catch(() => { });
    drawSuggestions();
    const f = $('#req-form');
    if (!f.q.value) f.q.focus();
    f.onsubmit = e => { e.preventDefault(); location.hash = `#/requests?kind=${f.kind.value}&q=${encodeURIComponent(f.q.value.trim())}`; };
    f.kind.onchange = () => { if (f.q.value.trim()) f.requestSubmit(); };
    $('#view').onclick = async e => {
      const add = e.target.closest('[data-request]');
      if (add) {
        add.disabled = true;
        try {
          const r = await api('/requests', { method: 'POST', body: JSON.parse(add.dataset.request) });
          add.textContent = r.status === 'waiting' ? 'Asked' : 'Requested'; add.classList.remove('primary');
          add.closest('.sugg-card')?.classList.add('requested');
          toast(r.status === 'waiting' ? 'Requested. An admin will approve it.' : 'Requested. It’s downloading.');
          drawRequests();
        } catch (err) { toast(err.message, true); add.disabled = false; }
        return;
      }
      const hide = e.target.closest('[data-hide]');
      if (hide) {
        const card = hide.closest('.sugg-card'); card.remove();
        api('/requests/suggestions/hide', { method: 'POST', body: { source_id: hide.dataset.hide } }).catch(() => { });
        return;
      }
      const act = e.target.closest('[data-req]'); if (!act) return;
      const rid = act.closest('[data-rid]').dataset.rid, a = act.dataset.req;
      try {
        if (a === 'remove') await api(`/requests/${rid}`, { method: 'DELETE' });
        else await api(`/requests/${rid}/${a}`, { method: 'POST' });
        drawRequests();
      } catch (err) { toast(err.message, true); }
    };
  }
  if (name === 'history' && $('#hist-more')) $('#hist-more').onclick = async e => {
    const btn = e.currentTarget; btn.disabled = true;
    try {
      const d = await api(`/history?limit=150&before=${S.history.next}`);
      const lastDay = historyDay(S.history.items[S.history.items.length - 1].played_at);
      S.history.items.push(...d.items); S.history.next = d.next_before;
      $('#hist').insertAdjacentHTML('beforeend', historyGroups(d.items, lastDay));
      if (!d.more) btn.parentElement.remove(); else btn.disabled = false;
    } catch (err) { toast(err.message, true); btn.disabled = false; }
  };
  if (name === 'album') wireAlbumAdmin();
}

// Scrobbling to ListenBrainz: each user connects their own account with their user token.
async function lbPanel() {
  const box = $('#lb-panel'); if (!box) return;
  let st;
  try { st = await api('/me/listenbrainz'); } catch { box.remove(); return; }
  if (!$('#lb-panel')) return;
  const queued = st.queued ? ` ${plural(st.queued, 'listen')} waiting to be sent${st.retry_at && st.retry_at * 1000 > Date.now() ? ` (next try ${new Date(st.retry_at * 1000).toLocaleTimeString([], { hour: 'numeric', minute: '2-digit' })})` : ''}.` : '';
  box.innerHTML = st.connected
    ? `<h3>ListenBrainz</h3><p>Sending what you listen to to <b>${esc(st.user)}</b>'s ListenBrainz profile. A song counts after half of it, or 4 minutes, has played.${queued}</p>
       <div class="form-row"><a class="btn" href="https://listenbrainz.org/user/${encodeURIComponent(st.user)}/" target="_blank" rel="noopener">Open my profile</a><button class="btn" id="lb-off">Disconnect</button></div>`
    : `<h3>ListenBrainz</h3><p>Keep a record of everything you play on <a href="https://listenbrainz.org" target="_blank" rel="noopener"><u>ListenBrainz</u></a>, a free, open alternative to Last.fm, and get its recommendations. Paste your user token from <a href="https://listenbrainz.org/settings/" target="_blank" rel="noopener"><u>listenbrainz.org/settings</u></a>.</p>
       ${st.error ? `<p class="error-text">${esc(st.error)}</p>` : ''}
       <form id="lb-form" class="form-row"><input class="field" name="token" placeholder="ListenBrainz user token" required autocomplete="off" spellcheck="false" style="flex:1;min-width:220px"><button class="btn primary">Connect</button></form>`;
  const form = $('#lb-form');
  if (form) form.onsubmit = async e => {
    e.preventDefault();
    const btn = form.querySelector('button'); btn.disabled = true; btn.textContent = 'Checking…';
    try {
      const r = await api('/me/listenbrainz', { method: 'PUT', body: { token: form.token.value } });
      S.me.listenbrainz = true; toast(`Connected to ListenBrainz as ${r.user}`); lbPanel();
    } catch (err) { toast(err.message, true); btn.disabled = false; btn.textContent = 'Connect'; }
  };
  const off = $('#lb-off');
  if (off) off.onclick = async () => {
    if (!await confirmModal('Disconnect ListenBrainz?', 'Waveshelf stops sending your listens. What’s already on ListenBrainz stays there.', 'Disconnect')) return;
    await api('/me/listenbrainz', { method: 'DELETE' }); S.me.listenbrainz = false; toast('Disconnected from ListenBrainz'); lbPanel();
  };
}

function wireAlbumAdmin() {
  const btn = $('#album-more');
  if (!btn) return;
  const id = location.hash.split('/')[2].split('?')[0];
  btn.onclick = async () => {
    const a = await api('/albums/' + id);
    const r = btn.getBoundingClientRect();
    const entries = [{ label: 'Fix album info…', fn: () => fixMatchModal(a) },
      { label: 'Look up online again', fn: async () => { await api(`/albums/${id}/relookup`, { method: 'POST' }); toast('Looking it up…'); setTimeout(route, 4000); } }];
    const link = sourceLink(a.mb_release_id);
    if (link) entries.push({ label: `View on ${link.name}`, fn: () => window.open(link.url, '_blank', 'noopener') });
    if (a.mb_status !== 'ignored') entries.push('-', { label: 'Use my file tags (turn off lookup)', fn: async () => {
      if (!await confirmModal('Use file tags only?', 'This album goes back to the information in your files and won’t be looked up automatically again.', 'Use file tags')) return;
      await api(`/albums/${id}/reset`, { method: 'POST' }); toast('Restoring file tags…'); setTimeout(route, 2500);
    } });
    showMenu(r.left, r.bottom + 4, entries);
  };
}

function sourceLink(id) {
  if (!id) return null;
  const [p, raw] = id.includes(':') ? id.split(/:(.*)/s) : ['mb', id];
  return {
    mb: { name: 'MusicBrainz', url: `https://musicbrainz.org/release/${raw}` },
    deezer: { name: 'Deezer', url: `https://www.deezer.com/album/${raw}` },
    itunes: { name: 'Apple Music', url: `https://music.apple.com/album/${raw}` },
    ytm: { name: 'YouTube Music', url: `https://music.youtube.com/browse/${raw}` },
  }[p] || null;
}
function fixMatchModal(a) {
  openModal(`<h3>Fix album info</h3>
    <p class="muted" style="margin-top:-8px;font-size:14px">Pick the right release, or paste a link to it from MusicBrainz, Deezer, Apple Music or YouTube Music.</p>
    <form id="fm" class="form-row"><input class="field" name="q" value="${esc(a.title)}" placeholder="Album title or MusicBrainz link">
      <input class="field" name="artist" value="${esc(a.artist === 'Unknown Artist' ? '' : a.artist)}" placeholder="Artist (optional)" style="max-width:170px">
      <button class="btn primary">Search</button></form>
    <div id="fm-results" class="modal-list"></div>
    <div class="modal-actions"><button class="btn" data-close>Close</button></div>`);
  $('#modal').style.width = 'min(640px, 100%)';
  const run = async () => {
    const f = $('#fm'), out = $('#fm-results');
    out.innerHTML = '<p class="muted">Searching…</p>';
    try {
      const res = await api(`/albums/${a.id}/candidates?q=${encodeURIComponent(f.q.value)}&artist=${encodeURIComponent(f.artist.value)}`);
      out.innerHTML = res.length ? res.map(r => `<button data-rel="${esc(r.id)}">
          <img src="${esc(r.cover || '/static/fallback.svg')}" alt="" loading="lazy">
          <span style="min-width:0;flex:1"><b>${esc(r.title)}</b> <span class="muted">by ${esc(r.artist)}</span><br>
          <small class="muted">${[r.date, r.country, r.type, r.format, r.track_count ? plural(r.track_count, 'track') : '', r.status].filter(Boolean).map(esc).join(', ')}</small></span>
          <span class="badge">${esc(r.source)}</span></button>`).join('')
        : '<p class="muted">No releases found. Try a shorter title.</p>';
    } catch (e) { out.innerHTML = `<p class="error">${esc(e.message)}</p>`; }
  };
  $('#fm').onsubmit = e => { e.preventDefault(); run(); };
  $('#modal').onclick = async e => {
    if (e.target.closest('[data-close]')) return closeModal();
    const b = e.target.closest('[data-rel]');
    if (!b) return;
    $('#fm-results').innerHTML = '<p class="muted">Applying…</p>';
    try {
      const r = await api(`/albums/${a.id}/match`, { method: 'POST', body: { release_id: b.dataset.rel } });
      closeModal(); toast('Album info updated');
      if (String(r.id) !== String(a.id)) location.hash = '#/album/' + r.id; else route();
    } catch (err) { $('#fm-results').innerHTML = `<p class="error">${esc(err.message)}</p>`; }
  };
  run();
}

function showCard(p, { badge = false } = {}) {
  const target = p.feed_url || p.directory_id;
  const action = p.subscribed ? '<span class="badge green">Subscribed</span>'
    : `<button class="btn small primary" data-subscribe="${esc(target)}" data-dir="${esc(p.directory_id || '')}">Subscribe</button>`;
  return `<div class="card show-card" title="${esc((p.description || '').slice(0, 300))}">
    <div class="art"><img src="${esc(p.image_url || '/static/fallback.svg')}" alt="" loading="lazy"></div>
    <div class="t ellipsis">${esc(p.title)}</div><div class="s"><span class="ellipsis">${esc(p.author || p.genre || '')}</span></div>
    ${p.reason ? `<div class="show-reason ellipsis" title="${esc(p.reason)}">${esc(p.reason)}</div>` : ''}
    <div class="show-actions">${action}${badge ? `<span class="badge">${esc(p.source === 'Apple Podcasts' ? 'Apple' : p.source)}</span>` : ''}</div></div>`;
}

// Shows like the ones you follow (the server works them out in the background the first time).
let recsPoll = 0;
async function loadPodRecs() {
  const box = $('#pod-recs'); if (!box) return;
  let d;
  try { d = await api('/podcasts/recommendations'); } catch { box.remove(); return; }
  if (!$('#pod-recs')) return;
  clearTimeout(recsPoll);
  if (!d.items.length && !d.looking) { box.innerHTML = ''; return; }
  box.innerHTML = `<h2 class="sec">Recommended for you</h2>
    ${d.items.length ? `<div class="grid hrow">${d.items.map(p => showCard(p)).join('')}</div>`
      : '<p class="muted"><span class="req-looking">Finding shows like the ones you follow…</span></p>'}`;
  if (d.looking) recsPoll = setTimeout(loadPodRecs, 5000);
}

async function loadDiscover(genre = store.get('podGenre', '')) {
  const box = $('#discover');
  if (!box) return;
  store.set('podGenre', genre);
  try {
    const d = await api('/podcasts/discover?genre=' + encodeURIComponent(genre));
    if (!$('#discover')) return;
    box.innerHTML = `<div class="tabs genre-chips">${d.genres.map(g => `<button class="chip small ${g.id === d.genre ? 'active' : ''}" data-genre="${g.id}">${esc(g.name)}</button>`).join('')}</div>
      ${d.shows.length ? `<div class="grid">${d.shows.map(p => showCard(p)).join('')}</div><p class="hint">${esc(d.source)}.</p>`
        : '<p class="muted">No chart for this category right now.</p>'}`;
  } catch (e) { box.innerHTML = `<p class="muted">Couldn't load the charts (${esc(e.message)}). Search above instead.</p>`; }
}

function wirePodcasts() {
  const form = $('#pod-search');
  if (form) {
    const run = async q => {
      const out = $('#pod-results');
      if (!q) { out.innerHTML = ''; return; }
      // A link (RSS, Apple Podcasts, YouTube) subscribes straight away.
      if (/^(https?:\/\/|www\.|youtube\.com|youtu\.be|podcasts\.apple\.com)/i.test(q)) return subscribe(q);
      out.innerHTML = '<p class="muted">Searching…</p>';
      try {
        const res = await api('/podcasts/search?q=' + encodeURIComponent(q));
        out.innerHTML = res.length ? `<div class="grid" style="margin-top:16px">${res.map(p => showCard(p, { badge: true })).join('')}</div>`
          : '<p class="muted">No podcasts found. Try fewer words, or paste the show\'s RSS or YouTube link.</p>';
      } catch (e) { out.innerHTML = `<p class="error">${esc(e.message)}</p>`; }
    };
    form.onsubmit = e => { e.preventDefault(); run(form.q.value.trim()); };
    if (form.q.value) run(form.q.value.trim());
  }
  // Subscribe buttons (search results and Discover) and category chips
  const view = $('#view');
  view.onclick = async e => {
    const b = e.target.closest('[data-subscribe]');
    if (b) { b.disabled = true; b.textContent = 'Adding…'; return subscribe(b.dataset.subscribe, b.dataset.dir || null); }
    const g = e.target.closest('[data-genre]');
    if (g) { $$('[data-genre]').forEach(x => x.classList.toggle('active', x === g)); loadDiscover(g.dataset.genre); }
  };
  if ($('#discover')) loadDiscover();
  if ($('#pod-recs')) loadPodRecs(); else clearTimeout(recsPoll);
  const ra = $('#pod-refresh-all');
  if (ra) ra.onclick = async () => { await api('/podcasts/refresh-all', { method: 'POST' }); toast('Checking feeds. New episodes will show up shortly'); setTimeout(route, 6000); };
  const unsub = $('#pod-unsub');
  if (unsub) unsub.onclick = async () => { await api('/podcasts/' + unsub.dataset.id, { method: 'DELETE' }); toast('Unsubscribed'); location.hash = '#/podcasts'; };
  const sub = $('#pod-sub');
  if (sub) sub.onclick = () => subscribe(sub.dataset.url);
  const auto = $('#pod-auto');
  if (auto) auto.onchange = async () => {
    try {
      await api(`/podcasts/${auto.dataset.id}/auto`, { method: 'PUT', body: { on: auto.checked } });
      toast(auto.checked ? 'Auto-download on. Downloading the newest episodes…' : 'Auto-download off. Downloaded episodes stay until a week after they\'re played');
      if (auto.checked) setTimeout(() => { if (location.hash.startsWith('#/podcast/')) route(); }, 2500);
    } catch (e) { toast(e.message, true); auto.checked = !auto.checked; }
  };
  const rf = $('#pod-refresh');
  if (rf) rf.onclick = async () => { rf.disabled = true; rf.textContent = 'Refreshing…'; try { const r = await api(`/podcasts/${rf.dataset.id}/refresh`, { method: 'POST' }); toast(r.new ? `${plural(r.new, 'new episode')}` : 'No new episodes'); route(); } catch (e) { toast(e.message, true); rf.disabled = false; rf.textContent = 'Refresh'; } };
}
async function subscribe(target, directoryId = null) {
  toast('Adding podcast…');
  try {
    const r = await api('/podcasts', { method: 'POST', body: { feed_url: target, directory_id: directoryId } });
    location.hash = '#/podcast/' + r.id;
  } catch (e) { toast(e.message, true); route(); }
}

function wireSettings() {
  if (NATIVE) {
    $('#app-update').onclick = () => NATIVE.checkForUpdates();
    $('#app-server').onclick = async () => {
      if (await confirmModal('Change server?', 'You’ll go back to the connect screen. Playback stops.', 'Change server')) NATIVE.changeServer();
    };
  }
  $('#logout').onclick = async () => { await api('/logout', { method: 'POST' }).catch(() => { }); forgetAccount(); location.reload(); };
  $('#np-style').onchange = e => { S.settings.npStyle = e.target.value; store.set('settings', S.settings); applyLook(); };
  $('#trim').onchange = e => { S.settings.trim = e.target.checked; store.set('settings', S.settings); persistQueue(); toast(e.target.checked ? 'Skipping silence' : 'Playing songs in full'); };
  $('#blend').onchange = e => { S.settings.blend = +e.target.value; store.set('settings', S.settings); toast(+e.target.value ? `Songs blend over ${e.target.value} seconds` : 'Songs follow each other without a gap'); };
  $('#level').onchange = e => { S.settings.level = e.target.checked; store.set('settings', S.settings); applyVolume(); persistQueue(); toast(e.target.checked ? 'Volume leveling on' : 'Volume leveling off'); };
  $('#quality').onchange = e => { S.settings.quality = e.target.value; store.set('settings', S.settings); toast('Applies from the next song'); };
  $('#pw-form').onsubmit = async e => {
    e.preventDefault(); const f = e.target;
    try { await api('/me/password', { method: 'PUT', body: { current: f.current.value, new: f.new.value } }); f.reset(); toast('Password changed'); }
    catch (err) { toast(err.message, true); }
  };
  if (!S.me.is_admin) return;
  wireMetadataPanel();
  wireBackupPanel();
  wireFlagPanel();
  const scan = async full => { const r = await api('/admin/scan', { method: 'POST', body: { full } }); toast(r.ok ? 'Scan started' : r.detail); pollScan(); };
  $('#scan-btn').onclick = () => scan(false);
  $('#scan-full').onclick = () => scan(true);
  $('#refresh-pods').onclick = async () => { await api('/podcasts/refresh-all', { method: 'POST' }); toast('Refreshing podcast feeds in the background'); };
  $('#user-form').onsubmit = async e => {
    e.preventDefault(); const f = e.target;
    try { await api('/admin/users', { method: 'POST', body: { username: f.username.value, password: f.password.value, is_admin: f.is_admin.checked } }); toast('User added'); route(); }
    catch (err) { toast(err.message, true); }
  };
  const na = $('#notify-accounts');
  if (na) na.onclick = async () => {
    const r = await Notification.requestPermission().catch(() => 'denied');
    toast(r === 'granted' ? 'You\'ll get a notification for new account requests while Waveshelf is open' : 'Notifications are blocked for this site in your browser', r !== 'granted');
    if (r === 'granted') na.remove();
  };
  $$('[data-approve]').forEach(b => b.onclick = async () => {
    await api(`/admin/users/${b.dataset.approve}/approve`, { method: 'POST' }); toast(`${b.dataset.name} can sign in now`); S.me.pending_users = Math.max(0, (S.me.pending_users || 1) - 1); syncPendingDot(); route();
  });
  $$('[data-deny]').forEach(b => b.onclick = async () => {
    if (!await confirmModal('Decline this account?', `${b.dataset.name} won't be able to sign in. They can ask again later.`, 'Decline')) return;
    await api('/admin/users/' + b.dataset.deny, { method: 'DELETE' }); S.me.pending_users = Math.max(0, (S.me.pending_users || 1) - 1); syncPendingDot(); route();
  });
  $$('[data-usermenu]').forEach(b => b.onclick = () => {
    const { usermenu: id, name } = b.dataset, admin = b.dataset.admin === '1', reqAuto = b.dataset.reqauto === '1';
    const r = b.getBoundingClientRect();
    showMenu(r.left, r.bottom + 4, [
      { label: 'Set a new password…', fn: () => newPasswordModal(id, name) },
      ...(admin || !S.me.requests ? [] : [{ label: reqAuto ? 'Requests need approval again' : 'Let requests skip approval', fn: async () => {
        await api('/admin/users/' + id, { method: 'PATCH', body: { request_auto: !reqAuto } });
        toast(reqAuto ? `${name}'s requests need your approval again` : `${name}'s requests download right away now`); route();
      } }]),
      { label: admin ? 'Remove admin rights' : 'Make admin', fn: async () => {
        if (!admin && !await confirmModal(`Make ${name} an admin?`, 'Admins can approve accounts and requests, manage users, scan and edit the library.', 'Make admin')) return;
        await api('/admin/users/' + id, { method: 'PATCH', body: { is_admin: !admin } });
        toast(admin ? `${name} is no longer an admin` : `${name} is an admin now`); route();
      } },
      '-',
      { label: 'Remove account…', fn: async () => {
        if (!await confirmModal(`Remove ${name}?`, `${name}'s playlists, likes and history will be deleted. Your music files aren't touched.`, 'Remove')) return;
        await api('/admin/users/' + id, { method: 'DELETE' }); toast(`Removed ${name}`); route();
      } },
    ]);
  });
}

// "Shuffle everything"
document.addEventListener('click', async e => {
  if (!e.target.closest('[data-act="shuffle-all"]')) return;
  e.preventDefault();
  const r = await api('/radio?limit=200');
  if (r.length) playItems(r.map(trackItem), 0, { shuffle: true });
});

// ------------------------------------------------------------------ router
let routeSeq = 0;
// The full-screen player shows the album cover by default; the turntable is a choice in Settings.
function applyLook() { document.body.classList.toggle('np-turntable', S.settings.npStyle === 'turntable'); }
applyLook();
if (NATIVE) applyEq();
audio.addEventListener('play', () => { if (!NATIVE && !eqCtx && eqActive()) applyEq(); });

// ------------------------------------------------------------------ scroll memory
// Going back (or forward) returns a page to where it was left. Each history entry gets a key; a page
// opened by a link has no saved spot and starts at the top.
const SCROLL = (() => { try { return new Map(JSON.parse(sessionStorage.getItem('ws-scroll') || '[]')); } catch { return new Map(); } })();
let scrollKey = null, routing = false, RESTORE = null;
function entryKey() {
  let k = history.state?.wsk;
  if (!k) { k = Date.now().toString(36) + Math.random().toString(36).slice(2, 6); history.replaceState({ ...(history.state || {}), wsk: k }, ''); }
  return k;
}
function saveScroll(extra) {
  if (!scrollKey || routing) return;
  SCROLL.set(scrollKey, { ...(SCROLL.get(scrollKey) || {}), top: $('#main').scrollTop, ...extra });
  while (SCROLL.size > 80) SCROLL.delete(SCROLL.keys().next().value);
  try { sessionStorage.setItem('ws-scroll', JSON.stringify([...SCROLL])); } catch { }
}
$('#main').addEventListener('scroll', debounce(() => saveScroll(), 120), { passive: true });
function restoreScroll(top) {
  const main = $('#main');
  // Pictures and long lists settle over a few frames: set it again until it holds.
  let tries = 0;
  const put = () => { main.scrollTop = top; if (Math.abs(main.scrollTop - top) > 2 && ++tries < 12) setTimeout(put, 60); };
  put(); requestAnimationFrame(put);
}

async function route() {
  const hash = location.hash.slice(1) || '/home';
  const [path, qs] = hash.split('?');
  const params = new URLSearchParams(qs || '');
  const parts = path.split('/').filter(Boolean);
  const name = parts[0] || 'home';
  const view = views[name] || views.home;
  const seq = ++routeSeq;
  saveScroll();  // the page being left (its DOM is still here)
  routing = true;
  const key = entryKey();
  RESTORE = SCROLL.get(key) || null;
  const bar = $('#loadbar');
  bar.className = ''; void bar.offsetWidth; bar.className = 'on';
  closeSheet(true);
  highlightNav(name);
  hideMenu();
  if (!$('#modal-wrap').classList.contains('hidden')) closeModal();
  clearSelection();
  PENDING_ROWS.clear();
  S.lists = {};
  try {
    const html = await view(params, parts[1], parts[2]);
    if (seq !== routeSeq) return;
    $('#view').onclick = null; // page-specific handlers are set again by afterRender
    $('#view').innerHTML = html;
    bar.className = 'done';
    afterRender(name);
    markPlaying();
    scrollKey = key; routing = false;
    if (RESTORE?.top) restoreScroll(RESTORE.top);
    else if (!(name === 'search' && params.get('q'))) $('#main').scrollTop = 0;
    RESTORE = null;
    document.title = cur() && !audio.paused ? document.title : 'Waveshelf';
  } catch (err) {
    if (seq !== routeSeq) return;
    scrollKey = key; routing = false; RESTORE = null;
    bar.className = 'done';
    if (err.message !== 'Please sign in') $('#view').innerHTML = `<div class="empty"><h3>Something went wrong</h3><p>${esc(err.message)}</p></div>`;
  }
}
function highlightNav(name) {
  name = name || (location.hash.slice(2).split(/[/?]/)[0] || 'home');
  const nav = { stats: 'library', history: 'library' }[name] || name;  // these live under Library
  $$('[data-nav]').forEach(a => a.classList.toggle('active', a.dataset.nav === nav));
  const plId = name === 'playlist' ? location.hash.split('/')[2] : null;
  $$('#side-playlists .side-item').forEach(a => a.classList.toggle('active', a.dataset.pl === plId));
  $('.side-item.liked')?.classList.toggle('active', name === 'liked');
}
window.addEventListener('hashchange', route);
$('#search-input').addEventListener('input', debounce(e => {
  const q = e.target.value.trim();
  history.replaceState(null, '', '#/search' + (q ? '?q=' + encodeURIComponent(q) : ''));
  route();
}, 250));
$('#main').addEventListener('scroll', () => $('#rail').classList.toggle('scrolled', $('#main').scrollTop > 4));
$('#search-input').addEventListener('focus', () => { if (!location.hash.startsWith('#/search')) location.hash = '#/search'; });

// ------------------------------------------------------------------ auth / boot
let loginMode = 'login';
function showLogin(status) {
  $('#app').classList.add('hidden');
  $('#login').classList.remove('hidden');
  if (status?.needs_setup) loginMode = 'setup';
  const titles = { login: ['Sign in', 'Welcome back.', 'Sign in'], setup: ['Welcome to Waveshelf', 'Create the admin account to get started.', 'Create account'], signup: ['Ask for an account', 'Pick a username and password. An admin approves new accounts before they can sign in.', 'Ask for account'] };
  const [t, s, b] = titles[loginMode];
  $('#login-title').textContent = t; $('#login-sub').textContent = s; $('#login-btn').textContent = b;
  $('#login-form').password.autocomplete = loginMode === 'login' ? 'current-password' : 'new-password';
  $('#login-toggle').classList.toggle('hidden', !(status?.allow_signup || S.allowSignup) || loginMode === 'setup');
  $('#login-toggle').textContent = loginMode === 'signup' ? 'I already have an account' : 'Create an account';
  if (loginMode !== 'setup') offerApp(); else offerRestore();
}
// A server with no accounts but with backups lost its database (a drive that didn't mount, a data
// folder that moved): offer to pick up where it left off instead of starting over.
async function offerRestore() {
  const box = $('#setup-restore');
  let list = [];
  try { list = (await (await fetch('/api/setup/backups')).json()).backups || []; } catch { }
  const done = async run => {
    box.querySelectorAll('button, input').forEach(el => { el.disabled = true; });
    $('#setup-restore-msg').textContent = 'Restoring…';
    try {
      const r = await run();
      loginMode = 'login'; box.classList.add('hidden');
      showLogin();
      $('#login-sub').textContent = `Restored ${plural(r.users, 'account')} and ${plural(r.playlists, 'playlist')}. Sign in as before.`;
    } catch (e) {
      $('#setup-restore-msg').textContent = e.message;
      box.querySelectorAll('button, input').forEach(el => { el.disabled = false; });
    }
  };
  const when = b => new Date(b.created * 1000).toLocaleString();
  const newest = list[0];
  box.innerHTML = `<h2>Pick up where you left off</h2>
    ${newest ? `<p class="muted">This server has no accounts yet, but it has ${plural(list.length, 'backup')}. If Waveshelf was set up here before, restore the newest one to get your accounts, playlists and history back.</p>
      <button class="btn primary" id="setup-restore-newest">Restore the backup from ${esc(when(newest))}</button>
      <p class="muted small">${plural(newest.users, 'account')}, ${plural(newest.playlists, 'playlist')}, ${plural(newest.tracks, 'song')}</p>
      ${list.length > 1 ? `<select id="setup-restore-pick">${list.map(b => `<option value="${esc(b.name)}">${esc(when(b))} · ${plural(b.users, 'account')}</option>`).join('')}</select>
        <button class="btn" id="setup-restore-picked">Restore the chosen one</button>` : ''}`
      : '<p class="muted">Had Waveshelf here before? Restore a backup you downloaded from its Settings.</p>'}
    <label class="btn">Restore from a file…<input type="file" id="setup-restore-file" accept=".db,application/octet-stream" hidden></label>
    <p id="setup-restore-msg" class="muted"></p>`;
  box.classList.remove('hidden');
  const post = name => async () => {
    const r = await fetch(`/api/setup/restore/${encodeURIComponent(name)}`, { method: 'POST' });
    const j = await r.json().catch(() => ({}));
    if (!r.ok) throw new Error(j.detail || 'Restore failed');
    return j;
  };
  if (newest) $('#setup-restore-newest').onclick = () => done(post(newest.name));
  if ($('#setup-restore-picked')) $('#setup-restore-picked').onclick = () => done(post($('#setup-restore-pick').value));
  $('#setup-restore-file').onchange = e => { const f = e.target.files[0]; e.target.value = ''; if (f) done(() => uploadBackup(f, '/api/setup/restore-upload')); };
}
// Offer the Android app on the sign-in page (not inside the app itself).
async function offerApp() {
  if (NATIVE || offerApp.done) return;
  offerApp.done = true;
  let info;
  try { info = await (await fetch('/api/app')).json(); } catch { return; }
  if (!info?.android) return;
  const ios = /iPhone|iPad|iPod/.test(navigator.userAgent) || (navigator.platform === 'MacIntel' && navigator.maxTouchPoints > 1);
  $('#get-app-android').classList.toggle('hidden', ios);
  $('#get-app-ios').classList.toggle('hidden', !ios);
  $('#get-app-origin').textContent = location.origin;
  $('#get-app-copy').onclick = async () => {
    try { await navigator.clipboard.writeText(location.origin); $('#get-app-copy').textContent = 'Copied'; }
    catch { getSelection().selectAllChildren($('#get-app-origin')); }
  };
  $('#get-app').classList.remove('hidden');
}
$('#login-toggle').onclick = e => { e.preventDefault(); loginMode = loginMode === 'signup' ? 'login' : 'signup'; showLogin(); };
$('#login-form').onsubmit = async e => {
  e.preventDefault();
  const f = e.target;
  $('#login-error').textContent = '';
  try {
    const r = await api('/' + loginMode, { method: 'POST', body: { username: f.username.value, password: f.password.value }, quiet: true });
    f.reset();
    if (r?.pending) { loginMode = 'login'; showLogin(); $('#login-error').textContent = r.message; return; }
    // Start clean so nothing from whoever was signed in before (their queue, likes on screen) carries over.
    location.reload();
  } catch (err) { $('#login-error').textContent = err.message; }
};

// Admins hear about new account requests while the app is open (the Android app also checks in the background).
let accountTimer = null;
async function checkAccountRequests() {
  if (!S.me?.is_admin || document.hidden) return;
  let waiting;
  try { waiting = await api('/admin/pending', { quiet: true }); } catch { return; }
  S.me.pending_users = waiting.length; syncPendingDot();
  const told = new Set(store.get('accountsTold', []));
  const fresh = waiting.filter(u => !told.has(u.id));
  store.set('accountsTold', waiting.map(u => u.id));
  if (NATIVE?.accountsTold) try { NATIVE.accountsTold(JSON.stringify(waiting.map(u => u.id))); } catch { }
  if (!fresh.length) return;
  const who = fresh.length === 1 ? `${fresh[0].username} is asking for an account` : `${fresh.length} people are asking for accounts`;
  toast(who, false, { label: 'Review', run: () => { location.hash = '#/settings'; setTimeout(() => $('#user-form')?.closest('.panel')?.scrollIntoView({ block: 'start' }), 600); } });
  if (!NATIVE && 'Notification' in window && Notification.permission === 'granted') {
    try { new Notification('Waveshelf', { body: who + '. Open Settings to approve.', tag: 'ws-accounts' }); } catch { }
  }
}
function watchAccountRequests() {
  clearInterval(accountTimer);
  checkAccountRequests();
  accountTimer = setInterval(checkAccountRequests, 60_000);
  document.addEventListener('visibilitychange', () => { if (!document.hidden) checkAccountRequests(); });
}
function syncPendingDot() {
  for (const el of $$('#user-chip, #tabbar [data-nav="settings"]')) el.classList.toggle('has-pending', !!S.me?.pending_users);
}
// What this device remembers for the signed-in person (not settings like theme or volume, which belong to the device).
const ACCOUNT_KEYS = ['ws.queue', 'ws.stateSaved', 'ws.resumeDismissed', 'ws.releasesSeen', 'ws-longpos'];
function forgetAccount() {
  try { audio.src = ''; } catch { }
  if (NATIVE) try { NATIVE.stop(); } catch { }
  P.queue = []; P.idx = -1;
  for (const k of ACCOUNT_KEYS) try { localStorage.removeItem(k); } catch { }
  try { sessionStorage.removeItem('ws-scroll'); } catch { }
}
async function boot() {
  const status = await api('/status', { quiet: true });
  S.allowSignup = status.allow_signup;
  try { S.me = await api('/me', { quiet: true }); }
  catch { return showLogin(status); }
  if (store.get('account', null) !== S.me.id) {  // someone else signed in on this device
    if (store.get('account', null) !== null) forgetAccount();
    store.set('account', S.me.id);
  }
  $('#login').classList.add('hidden');
  $('#app').classList.remove('hidden');
  $('#user-chip').innerHTML = `<span class="avatar">${esc(S.me.username[0].toUpperCase())}</span>${esc(S.me.username)}`;
  $$('.nav-requests').forEach(a => a.classList.toggle('hidden', !S.me.requests));
  syncPendingDot();
  if (S.me.is_admin) { watchAccountRequests(); if (NATIVE?.setAdminAlerts) try { NATIVE.setAdminAlerts(true); } catch { } }
  else if (NATIVE?.setAdminAlerts) try { NATIVE.setAdminAlerts(false); } catch { }
  await loadPlaylists();
  api('/flags/mine').then(f => { S.flags = f; syncFlagButtons(); }).catch(() => { });
  if (P.idx < 0) restoreQueue();
  route();
}
boot();
