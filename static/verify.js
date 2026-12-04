// verify.js — audio-linked transcript verification.
//
// The transcript here is a view of <name>.tx.json, not of the .md: every
// segment keeps the word timings WhisperX aligned, so a click on a word can
// seek to that word. Edits POST back to the server, which re-renders the .md
// and moves code annotations onto it — this module never writes the .md.
//
// The list is always the whole interview in time order. Risk ranking decides
// *which* segments get flagged, never where they appear: a review list sorted
// worst-first strands each snippet with no neighbours, and audio played from
// one runs on into a segment that is somewhere else entirely. Flags are found
// by jumping (⟨ ⟩ / n p), so you keep the conversation around them.

import {BASE, apiFetch, apiPost, apiUrl, sessionInfo, toSignIn} from './api.js';
import {PAST, markPlace, placeAt, readingLine} from './place.js';
import {esc} from './state.js';
import {layoutViewport} from './touch.js';

const SPEEDS = [0.5, 0.75, 1, 1.25, 1.5];
// Most a segment's playback may reach outside its own word timings, so the
// first phoneme is not clipped off the front. It is a ceiling, not a constant:
// see bounds().
const SEG_PAD = 0.15;
// What ✓, Next and n step to. "Every row" is for a transcript you are listening
// to end to end — when diarization is unreliable a row can be worth hearing
// even if its words are fine, and stepping only between flags then skips the
// very rows you meant to hear.
const SCOPES = [
  {id: 'queue', label: 'Needs review', match: needsReview},
  {id: 'edited', label: 'Edited', match: s => !s.dropped && s.status === 'edited'},
  {id: 'all', label: 'Every row', match: s => !s.dropped}
];
// Skipping silence. Inside a row the words can sit minutes apart: WhisperX
// strands a misaligned first word at the front of a long window (EtcheverryHall
// s00444 is "Do", then 248 s of nothing, then "you guys use Jupyter
// Notebooks?"), and until now you sat through all of it. A stretch is skipped
// when no word of a row still in the transcript falls in it and diarization
// heard no voice there either. Diarization is what keeps speech Whisper never
// transcribed: across these interviews some word gaps are 90-100% voice, and a
// missing sentence is exactly what a reviewer is listening for.
const SKIP_MIN = 2;      // seconds: shorter pauses are part of the conversation
const SKIP_EDGE = 0.3;   // audio kept either side of speech, for misaligned edges
const SKIP_NOTE = 5;     // jumps at least this long are announced
const SKIP_KEY = 'code-qda.verify-skip-silence';
// Which of those you chose, per transcript: whether a recording needs every
// row heard is a property of that recording, so it should not reset to the
// default each time the view opens.
const SCOPE_KEY = 'code-qda.verify-scope';
// Up to nine speakers get a number key; more than that is not an interview.
const SPEAKER_KEYS = 9;
const RANGE_KEYS = new Set(['ArrowLeft', 'ArrowRight', 'ArrowUp', 'ArrowDown',
  'Home', 'End', 'PageUp', 'PageDown']);

const view = {
  tx: null,
  file: null,
  scope: 'queue',     // what ⟨ ⟩ and n/p step between
  loop: false,
  skipSilence: true,  // jump over stretches with no speech while playing
  gaps: {silence: [], drops: []}, // see findGaps()
  speedIndex: 2,
  activeId: null,     // segment the playhead is inside
  playingId: null,    // segment whose ▶ is currently showing as pause
  boundedId: null,    // segment playback is confined to, when looping
  heldId: null,       // segment that stays current while audio plays elsewhere
  editor: null,
  confirming: false,
  speakerId: null,    // segment whose speaker picker is open
  rows: new Map(),    // segment id -> row element
  ticks: new Map(),   // segment id -> tick element on the timeline
  byId: new Map(),
  rank: new Map(),    // segment id -> 1-based rank by risk, for flagged only
  decided: new Set(), // segment ids whose speaker a person has set or kept
  order: new Map(),   // segment id -> position, for neighbour lookups
  words: new Map(),   // segment id -> [{el, t0, t1}], rebuilt per render
  dirty: false        // an edit landed, so the .md needs reloading on exit
};

let audio = null;
let root = null;
let onExit = () => {};
let session = 0; // Ignore responses from a transcript we have already left.

// --- helpers ----------------------------------------------------------------

function hms(seconds) {
  const s = Math.max(0, Math.floor(seconds));
  const h = Math.floor(s / 3600);
  const m = Math.floor((s % 3600) / 60);
  const sec = s % 60;
  const mm = String(m).padStart(h ? 2 : 1, '0');
  return `${h ? `${h}:` : ''}${mm}:${String(sec).padStart(2, '0')}`;
}

function speakerName(clusterId) {
  return (view.tx?.speakers || {})[clusterId] || clusterId;
}

function segments() {
  return view.tx?.segments || [];
}

function duration() {
  return (canPlay() && Number.isFinite(audio.duration) && audio.duration)
    || view.tx?.duration || 0;
}

function canPlay() {
  return audio && !root.hidden && view.tx?.audioAvailable && audio.hasAttribute('src');
}

function resetAudio() {
  view.boundedId = null;
  view.heldId = null;
  if (audio) {
    audio.pause();
    audio.removeAttribute('src');
    // Removing src alone leaves the previous media resource playable.
    audio.load();
  }
  if (frame) {
    cancelAnimationFrame(frame);
    frame = 0;
  }
  highlightWord(null, 0);
  markPlaying();
  clockSecond = -1;
  markTransport(false);
  updateClock();
}

function updatePlaybackControls() {
  for (const button of root.querySelectorAll('#vf-playpause, #vf-loop, #vf-skip, #vf-speed, .vf-play')) {
    button.disabled = !canPlay();
  }
  root.querySelector('#vf-scrub').disabled = !canPlay() || !duration();
}

function isFlagged(segment) {
  return (segment.flags || []).includes('queue');
}

// A row still waiting on a person: a flag nobody has judged, or a speaker
// question nobody has answered. A dropped row has been judged. Mirrors
// txfmt.queue().
function needsReview(segment) {
  return !segment.dropped && (segment.speaker_review_pending
    || (isFlagged(segment) && (segment.status === 'unreviewed' || segment.speaker_suggestion)));
}

// Rows with a mark on the timeline: flagged, or with a speaker to check.
function hasTick(segment) {
  return !segment.dropped && (isFlagged(segment) || segment.speaker_review_pending);
}

function isChecked(segment) {
  return segment.status !== 'unreviewed' && !segment.speaker_review_pending && !segment.speaker_suggestion;
}

// Segments the jump controls step between, in time order.
function scopeList() {
  const scope = SCOPES.find(s => s.id === view.scope) || SCOPES[0];
  return segments().filter(scope.match);
}

function counts() {
  const all = segments();
  const out = {};
  for (const scope of SCOPES) {
    out[scope.id] = all.filter(scope.match).length;
  }
  return out;
}

function scopeKey() {
  return `${BASE}/${view.file}`;
}

function storedScope() {
  try {
    const id = JSON.parse(localStorage.getItem(SCOPE_KEY))?.[scopeKey()];
    return SCOPES.some(s => s.id === id) ? id : 'queue';
  } catch {
    return 'queue';   // storage unavailable or malformed: the default still works
  }
}

function storeScope(id) {
  try {
    const all = JSON.parse(localStorage.getItem(SCOPE_KEY)) || {};
    all[scopeKey()] = id;
    localStorage.setItem(SCOPE_KEY, JSON.stringify(all));
  } catch { /* the choice still holds until the view closes */ }
}

// Skipping silence is a way of listening, not a property of one recording, so
// it is remembered for every transcript at once.
function storedSkip() {
  try {
    return localStorage.getItem(SKIP_KEY) !== 'off';
  } catch {
    return true;
  }
}

function storeSkip(on) {
  try {
    localStorage.setItem(SKIP_KEY, on ? 'on' : 'off');
  } catch { /* still holds until the page reloads */ }
}

// Speakers in the order their number keys use. Cluster IDs sort, so 1 is
// SPEAKER_00 on every transcript; names added later go on the end.
function speakerKeys() {
  return Object.keys(view.tx?.speakers || {}).slice(0, SPEAKER_KEYS);
}

// A colour per speaker, so the turn-taking can be seen down the page and a
// "Yeah." filed under the wrong person stands out between two others. The name
// is always printed too: the colour is a second cue, never the only one.
function speakerClass(clusterId) {
  if (clusterId === 'UNKNOWN') {
    return 'vf-sc-unknown';
  }
  const i = Object.keys(view.tx?.speakers || {}).indexOf(clusterId);
  return i < 0 ? '' : `vf-sc${i % 6}`;
}

// --- playback ---------------------------------------------------------------

// Where a segment's playback actually starts and stops. A fixed 150ms lead-in
// sounds wrong on a third of this corpus: 29% of segments have a predecessor
// ending within 150ms of them (10th percentile gap: 40ms), so a constant pad
// reaches back into the previous speaker and you hear their tail before your
// text begins. Clamp to the real silence on each side instead.
function bounds(segment) {
  const list = segments();
  const i = view.order.get(segment.id) ?? -1;
  const prev = i > 0 ? list[i - 1] : null;
  const next = i >= 0 && i + 1 < list.length ? list[i + 1] : null;
  const before = prev ? segment.start - prev.end : segment.start;
  const after = next ? next.start - segment.end : SEG_PAD;
  return {
    from: Math.max(0, segment.start - Math.min(SEG_PAD, Math.max(0, before))),
    to: segment.end + Math.min(SEG_PAD, Math.max(0, after))
  };
}

const timed = w => Number.isFinite(w.t0) && Number.isFinite(w.t1);

// The stretches playback jumps over, rebuilt when the transcript opens and
// when a row is dropped or restored. `silence`: gaps of at least SKIP_MIN
// between the words of rows still in the transcript, less any voice the
// diarization heard, less SKIP_EDGE either side of speech. Transcripts made
// before diarization turns were kept have only the words to go on. `drops`:
// each dropped row's time, short of its neighbours' audio.
function findGaps() {
  const list = segments();
  const speech = [];
  for (const segment of list) {
    if (!segment.dropped) {
      for (const w of segment.words || []) {
        if (timed(w)) speech.push([w.t0, w.t1]);
      }
    }
  }
  for (const turn of view.tx?.diarization?.turns || []) {
    if (Number.isFinite(turn.start) && Number.isFinite(turn.end)) speech.push([turn.start, turn.end]);
  }
  speech.sort((a, b) => a[0] - b[0]);
  const silence = [];
  let heard = null;      // where the speech so far ends; null before any
  for (const [t0, t1] of speech) {
    const from = heard === null ? 0 : heard + SKIP_EDGE;
    if (t0 - SKIP_EDGE - from >= SKIP_MIN) silence.push({from, to: t0 - SKIP_EDGE});
    heard = heard === null ? t1 : Math.max(heard, t1);
  }
  // After the last word, out to the end of the recording, however long it is.
  if (heard !== null) silence.push({from: heard + SKIP_EDGE, to: Infinity});

  const drops = [];
  list.forEach((segment, i) => {
    if (!segment.dropped) return;
    const prev = list.slice(0, i).findLast(s => !s.dropped);
    const next = list.slice(i + 1).find(s => !s.dropped);
    const from = Math.max(segment.start, prev ? prev.end : 0);
    const to = Math.min(segment.end, next ? next.start : Infinity);
    if (to > from) drops.push({from, to, id: segment.id});
  });
  view.gaps = {silence, drops};
  skipMemo.key = null;
}

// The gaps in force for this playback, merged and in time order. Playing a
// dropped row on purpose plays all of it: that is how you decide whether to
// restore it. "also try" listens around a time the other model chose, which
// is no place to skip.
let skipMemo = {key: null, list: []};

function skipList(boundedId = view.boundedId) {
  const bounded = boundedId ? view.byId.get(boundedId) : null;
  const own = bounded?.dropped ? bounded.id : null;
  const silence = view.skipSilence && !view.heldId && !own;
  const key = `${silence}|${own}`;
  if (skipMemo.key !== key) {
    const parts = [...(silence ? view.gaps.silence : []), ...view.gaps.drops.filter(g => g.id !== own)]
      .sort((a, b) => a.from - b.from);
    const merged = [];
    for (const gap of parts) {
      const last = merged.at(-1);
      if (last && gap.from <= last.to + 0.05) {
        last.to = Math.max(last.to, gap.to);
        last.drop ||= Boolean(gap.id);
      } else {
        merged.push({from: gap.from, to: gap.to, drop: Boolean(gap.id)});
      }
    }
    skipMemo = {key, list: merged};
  }
  return skipMemo.list;
}

// Where playback at `time` should be instead: the end of the gap it is in, if
// it is in one, clamped to the recording. The last gap runs to the end, so
// until the length is known it stays where it is.
function skipTarget(time, boundedId) {
  for (const gap of skipList(boundedId)) {
    if (gap.from > time) break;
    if (time < gap.to) {
      const to = Math.min(gap.to, duration() || Infinity);
      return Number.isFinite(to) ? {to, drop: gap.drop} : {to: time, drop: false};
    }
  }
  return {to: time, drop: false};
}

// `delta` seconds of what playback would actually play. A skipped stretch
// takes no time, so ← from just after a four-minute gap lands five seconds
// back in the speech before it, not in the gap, where playing would only
// bounce forward again.
function stepTime(time, delta) {
  const gaps = skipList(null);
  let t = time;
  let need = Math.abs(delta);
  if (delta < 0) {
    for (let i = gaps.findLastIndex(g => g.from < t); i >= 0; i--) {
      const audible = t - Math.min(t, gaps[i].to);
      if (audible >= need) return t - need;
      need -= audible;
      t = gaps[i].from;
    }
    return t - need;
  }
  for (const gap of gaps) {
    if (gap.to <= t) continue;
    const audible = Math.max(0, gap.from - t);
    if (audible >= need) return t + need;
    need -= audible;
    t = gap.to;
  }
  return t + need;
}

// Start somewhere other than in a gap, so a jump does not sound a blip of it.
function startAt(time, boundedId) {
  return skipTarget(Math.max(0, time), boundedId).to;
}

function announceSkip(seconds, drop) {
  if (drop) {
    flash('Skipped a dropped row');
  } else if (seconds >= SKIP_NOTE) {
    flash(`Skipped ${hms(seconds)} with no speech`);
  }
}

function play(segment, {bound = true, scroll = true} = {}) {
  if (!segment || view.byId.get(segment.id) !== segment) {
    return;
  }
  setActive(segment.id, scroll ? 'center' : false);
  if (!canPlay()) {
    return;
  }
  view.boundedId = bound ? segment.id : null;
  view.heldId = null;
  audio.currentTime = startAt(bounds(segment).from, view.boundedId);
  audio.play().catch(() => {});
}

// `held`: a row that stays current while the audio plays somewhere else.
function seekTo(time, segment, {held = null} = {}) {
  if (!canPlay()) {
    return;
  }
  view.boundedId = segment ? segment.id : null;
  view.heldId = held;
  audio.currentTime = startAt(time, view.boundedId);
  audio.play().catch(() => {});
}

function scrubTo(time) {
  if (!canPlay()) return;
  view.boundedId = null;
  view.heldId = null;
  audio.currentTime = Math.min(duration(), Math.max(0, time));
  const segment = segmentAt(audio.currentTime);
  if (segment) setActive(segment.id, 'follow');
  tick();
}

function togglePlay() {
  if (!canPlay()) {
    return;
  }
  if (audio.paused) {
    // Space after choosing a row plays that row. Resuming wherever the
    // playhead was parked would hand the highlight to a row nobody chose.
    const active = view.byId.get(view.activeId);
    if (active && !view.heldId && !playheadOn(active)) {
      play(active, {scroll: false});
      return;
    }
    audio.play().catch(() => {});
  } else {
    pauseAudio();
  }
}

// Is the playhead on this row, or resting just past it after playing it? A
// bounded play stops a frame or so beyond the row's end, and Space from there
// continues into the next row, which is how you listen straight through.
function playheadOn(segment) {
  const {from, to} = bounds(segment);
  return audio.currentTime >= from - 0.25 && audio.currentTime <= to + 0.5;
}

function pauseAudio() {
  audio.pause();
  tick();
}

function segmentAt(time) {
  const list = segments();
  let lo = 0;
  let hi = list.length - 1;
  let found = null;
  while (lo <= hi) {
    const mid = (lo + hi) >> 1;
    if (list[mid].start <= time) {
      found = list[mid];
      lo = mid + 1;
    } else {
      hi = mid - 1;
    }
  }
  return found && time <= found.end + 0.5 ? found : null;
}

// The playhead is read on every animation frame, not on `timeupdate`. Measured
// in Chrome with audio actually playing, `timeupdate` fires every 266ms — so a
// word stayed lit up to a quarter-second after it had been spoken, and a
// looping segment ran a quarter-second into the next one before rewinding.
// requestAnimationFrame is 17ms, below the threshold where either is audible.
let frame = 0;

function pump() {
  frame = 0;
  tick();
  if (audio && !audio.paused) {
    frame = requestAnimationFrame(pump);
  }
}

function startPump() {
  if (!frame) {
    frame = requestAnimationFrame(pump);
  }
}

let ticking = false;

function tick() {
  // pause() below fires a `pause` event, which is bound back to tick(). Guard
  // the re-entry rather than relying on that event being asynchronous.
  if (ticking) {
    return;
  }
  ticking = true;
  try {
    tickOnce();
  } finally {
    ticking = false;
  }
}

function tickOnce() {
  if (!canPlay()) {
    return;
  }
  let time = audio.currentTime;
  const bounded = view.boundedId ? view.byId.get(view.boundedId) : null;

  // Read on every frame, so a gap sounds for 17 ms at most before the jump.
  if (!audio.paused) {
    const ahead = skipTarget(time, view.boundedId);
    if (ahead.to > time) {
      if (bounded && ahead.to >= bounds(bounded).to) {
        time = bounds(bounded).to;   // nothing left of this row but the gap
      } else {
        announceSkip(ahead.to - time, ahead.drop);
        audio.currentTime = ahead.to;
        time = ahead.to;
      }
    }
  }

  if (bounded && time >= bounds(bounded).to) {
    if (view.loop) {
      audio.currentTime = startAt(bounds(bounded).from, bounded.id);
      return;      // stay on this segment; this is the "again and again" case
    }
    view.boundedId = null;   // cleared before pausing, not after
    audio.pause();
  }

  // Only audio that is actually playing moves the current row. A bounded
  // segment stops at the end of its tail, and in conversation the next one
  // often starts inside that tail (47% of rows on EtcheverryHall start within
  // 150ms of the last): following the resting playhead there handed Enter, the
  // speaker keys, E, R and ↓ to a row that had not been heard yet. So once the
  // audio stops, the row you were hearing stays the row you are judging.
  const resting = audio.paused ? view.byId.get(view.activeId) : null;
  const held = view.heldId ? view.byId.get(view.heldId) : null;
  const current = bounded || held || resting || segmentAt(time);
  if (current && current.id !== view.activeId) {
    setActive(current.id, bounded ? false : 'follow');
  }
  highlightWord(current, time);
  markPlaying();
  markTransport(!audio.paused);
  updateClock();
}

// Is the row far enough out of view that following the playhead is a help
// rather than a shove? Scrolling a row that is already on screen is what makes
// the page feel like it is yanking itself around under you.
function needsScroll(row) {
  const box = row.getBoundingClientRect();
  const top = (root.querySelector('.vf-header')?.getBoundingClientRect().bottom) || 0;
  return box.top < top + 8 || box.bottom > layoutViewport().height - 8;
}

// Focus nobody put anywhere in particular: on a row, on the view itself, or
// on nothing, after the element that had it was re-rendered away. A control
// someone tabbed to keeps its focus.
function focusIsLoose() {
  const element = document.activeElement;
  return !element || element === root || element === document.body || element.matches('.vf-row');
}

function focusActive() {
  const row = view.activeId && view.rows.get(view.activeId);
  (row || root).focus({preventScroll: true});
}

// A click makes its row the current one, whatever part of it was clicked.
// Audio still playing another row would take the highlight straight back on
// the next frame, and Enter would confirm that row instead, so it stops.
function selectRow(segment) {
  if (segment.id !== view.activeId && canPlay() && !audio.paused) {
    view.boundedId = null;
    view.heldId = null;
    audio.pause();
  }
  setActive(segment.id, false);
}

// mode: false (never scroll) | 'follow' (only if off screen) | 'center'.
function setActive(segmentId, mode) {
  if (view.activeId && view.rows.has(view.activeId)) {
    const previous = view.rows.get(view.activeId);
    previous.classList.remove('vf-active');
    previous.removeAttribute('aria-current');
  }
  view.activeId = segmentId;
  const row = view.rows.get(segmentId);
  if (!row) {
    return;
  }
  row.classList.add('vf-active');
  row.setAttribute('aria-current', 'true');
  // Keys act on the highlighted row, so keyboard focus goes with it. Left on
  // the row it came from, the outline and the highlight would mark two rows.
  if (!view.editor && !view.speakerId && !root.hidden && focusIsLoose()) {
    row.focus({preventScroll: true});
  }
  // Never move the page out from under someone who is typing a correction.
  if (!mode || view.editor || view.speakerId) {
    return;
  }
  if (mode === 'center' || needsScroll(row)) {
    const behavior = matchMedia('(prefers-reduced-motion: reduce)').matches ? 'instant' : 'smooth';
    row.scrollIntoView({block: 'center', behavior});
  }
}

// Word spans and their times, read from the DOM once per render rather than
// once per frame.
function wordsOf(segmentId) {
  let list = view.words.get(segmentId);
  if (!list) {
    const row = view.rows.get(segmentId);
    if (!row) {
      return [];
    }
    list = [...row.querySelectorAll('.vf-word')].map(el => ({
      el, t0: Number(el.dataset.t0), t1: Number(el.dataset.t1)
    }));
    view.words.set(segmentId, list);
  }
  return list;
}

let lit = null;

// The row button doubles as the transport for whatever is playing: while a
// segment is sounding, its ▶ becomes ❚❚ and stops it. Without this the only
// indication that audio is running is the bar at the top of the page, which is
// nowhere near the row you are actually looking at.
function markPlaying() {
  const id = audio && !audio.paused ? view.activeId : null;
  if (id === view.playingId) {
    return;
  }
  for (const [segId, glyph, on] of [[view.playingId, '▶', false], [id, '❚❚', true]]) {
    const button = segId && view.rows.get(segId)?.querySelector('.vf-play');
    if (button) {
      button.textContent = glyph;
      button.classList.toggle('vf-play-on', on);
      button.setAttribute('aria-label', `${on ? 'Pause' : 'Play'} row at ${button.dataset.time}`);
    }
  }
  view.playingId = id;
}

function markTransport(playing) {
  const button = root.querySelector('#vf-playpause');
  const icon = playing ? '❚❚' : '▶';
  if (button.textContent === icon) return;
  button.textContent = icon;
  button.setAttribute('aria-label', playing ? 'Pause audio' : 'Play audio');
}

function highlightWord(segment, time) {
  let next = null;
  if (segment) {
    for (const word of wordsOf(segment.id)) {
      if (time >= word.t0 && time <= word.t1) {
        next = word.el;
        break;
      }
    }
  }
  if (lit === next) {
    return;
  }
  if (lit) {
    lit.classList.remove('vf-now');
  }
  if (next) {
    next.classList.add('vf-now');
  }
  lit = next;
}

function setSpeed(index) {
  view.speedIndex = Math.max(0, Math.min(SPEEDS.length - 1, index));
  if (audio) {
    audio.playbackRate = SPEEDS[view.speedIndex];
  }
  const button = root.querySelector('#vf-speed');
  if (button) {
    button.textContent = `${SPEEDS[view.speedIndex]}×`;
    button.setAttribute('aria-label', `Playback speed ${SPEEDS[view.speedIndex]} times. Change speed`);
  }
}

let clockSecond = -1;

function updateClock() {
  const total = duration();
  const now = canPlay() ? audio.currentTime : 0;
  const clock = root.querySelector('#vf-clock');
  const scrub = root.querySelector('#vf-scrub');
  // Runs 60 times a second now, and this text changes once a second.
  if (clock && Math.floor(now) !== clockSecond) {
    clockSecond = Math.floor(now);
    clock.textContent = `${hms(now)} / ${hms(total)}`;
    scrub.setAttribute('aria-valuetext', `${hms(now)} of ${hms(total)}`);
  }
  scrub.value = now;
}

// --- keeping your place -----------------------------------------------------
// Every segment carries `span`: where its text sits in the rendered .md. That
// is the coding view's coordinate system too, so it is what the two views
// trade when you switch (see place.js).

function readingLineHere() {
  return readingLine(root.querySelector('.vf-header'));
}

// The segment a .md offset falls in — or, when it lands on scaffolding the
// segments do not own (a speaker label, a pause marker), the one that starts
// just after it.
function segmentAtOffset(offset) {
  let last = null;
  for (const segment of segments()) {
    if (!segment.span) {
      continue;
    }
    if (offset <= segment.span[1]) {
      return segment;
    }
    last = segment;
  }
  return last;
}

// The .md span of the topmost row still on screen: where the reader is, and
// which words the coding view should mark when it gets there.
function readingSpanHere() {
  const list = segments();
  if (!list.length || !view.rows.size) {
    return null;
  }
  const y = readingLineHere();
  // Rows are laid out in time order, so their bottoms only grow down the page.
  // See PAST: the row that ends on the reading line is the one above this.
  let lo = 0;
  let hi = list.length - 1;
  while (lo < hi) {
    const mid = (lo + hi) >> 1;
    const row = view.rows.get(list[mid].id);
    if (!row) {
      return null;
    }
    if (row.getBoundingClientRect().bottom > y + PAST) {
      hi = mid;
    } else {
      lo = mid + 1;
    }
  }
  // A segment whose text is empty is not in the .md at all and has no span;
  // the place is the next one that does.
  for (let i = lo; i < list.length; i++) {
    if (list[i].span) {
      return list[i].span;
    }
  }
  return null;
}

// Land on the segment the coding view was showing, without playing it: the
// list opens where you were reading, and ⟩ / n step on from there.
function openAt(segment) {
  const row = segment && view.rows.get(segment.id);
  if (!row) {
    return;
  }
  setActive(segment.id, false);
  placeAt(row.getBoundingClientRect().top, readingLineHere(), root.querySelector('#vf-list'));
  // Measured after the scroll: the mark is drawn in content coordinates, but
  // the row has to be where it ends up before those are read off it.
  markPlace([row.getBoundingClientRect()]);
}

// --- navigation -------------------------------------------------------------

// Anchor on the current row's place in the full transcript, even after it
// leaves the selected group. Adjacent rows can share a timestamp.
function jump(delta) {
  const list = scopeList();
  if (!list.length) {
    flash(`No segments in “${SCOPES.find(s => s.id === view.scope).label}”. Choose another group to continue.`);
    return;
  }
  const here = view.order.get(view.activeId) ?? -1;
  const target = delta > 0
    ? list.find(s => view.order.get(s.id) > here)
    : list.findLast(s => view.order.get(s.id) < here);
  if (!target) {
    const label = SCOPES.find(s => s.id === view.scope).label;
    flash(`${delta > 0 ? 'Last' : 'First'} segment in “${label}”`);
    return;
  }
  play(target);
}

// The adjacent row still in the transcript. At either end, the current row
// plays again.
function step(delta) {
  const list = segments();
  if (!list.length) {
    return;
  }
  const index = list.findIndex(s => s.id === view.activeId);
  const direction = index < 0 ? 1 : delta;
  let i = index < 0 ? 0 : index + delta;
  while (list[i]?.dropped) {
    i += direction;
  }
  const target = list[i] || (list[index]?.dropped ? null : list[index]);
  if (target) play(target);
}

// --- editing ----------------------------------------------------------------

function confirmOverwrite(message) {
  return new Promise(resolve => {
    const dialog = document.createElement('dialog');
    dialog.className = 'vf-overwrite';
    dialog.setAttribute('aria-label', 'Overwrite Markdown edits?');
    dialog.innerHTML = `<form method="dialog">
      <h3>Overwrite Markdown edits?</h3><p></p>
      <div><button value="cancel" autofocus>Cancel</button>
      <button value="overwrite">Overwrite and continue</button></div>
    </form>`;
    dialog.querySelector('p').textContent = message;
    dialog.addEventListener('keydown', event => event.stopPropagation());
    dialog.addEventListener('close', () => {
      const confirmed = dialog.returnValue === 'overwrite';
      dialog.remove();
      resolve(confirmed);
    }, {once: true});
    document.body.append(dialog);
    dialog.showModal();
  });
}

async function postEdit(segmentId, body, editSession = session, showError = message => flash(message, true)) {
  if (editSession !== session) return null;
  let response;
  try {
    response = await apiPost(`/api/tx-edit?name=${encodeURIComponent(view.file)}`, {seg: segmentId, ...body});
  } catch {
    if (editSession === session) showError('Could not reach the server. Try again.');
    return null;
  }
  if (editSession !== session) return null;
  if (!response.ok) {
    const error = await response.json().catch(() => ({}));
    if (editSession !== session) return null;
    if (response.status === 409 && error.overwriteToken) {
      if (await confirmOverwrite(error.error)) {
        return postEdit(segmentId, {...body, overwriteToken: error.overwriteToken}, editSession, showError);
      }
      if (editSession !== session) return null;
      showError('Save cancelled. Save a copy of the Markdown before trying again.');
      return null;
    }
    showError(error.error || 'Save failed. Try again.');
    return null;
  }
  const result = await response.json().catch(() => null);
  if (editSession !== session) return null;
  if (!result?.segment) {
    showError('The server returned an invalid save response. Reload the transcript to check the saved rows.');
    return null;
  }
  const segment = view.byId.get(segmentId);
  if (segment && result.segment) {
    segment.text = result.segment.text;
    segment.status = result.segment.status;
    segment.speaker = result.segment.speaker;
    segment.speaker_suggestion = result.segment.speakerSuggestion;
    segment.speaker_review_pending = result.segment.speakerReviewPending;
    segment.flags = result.segment.flags || segment.flags;
    segment.words_stale = result.segment.wordsStale;
    segment.text_words = result.segment.textWords;
    segment.dropped = Boolean(result.segment.dropped);
  }
  if (result.speakers && view.tx) {
    const added = Object.keys(result.speakers).length !== Object.keys(view.tx.speakers || {}).length;
    view.tx.speakers = result.speakers;   // a newly named person may be here
    if (added) {
      renderSpeakers();                   // ...and needs a number key
    }
  }
  // A correction re-renders the whole .md, so every offset after it moves —
  // and one of them is the place this view hands back on the way out.
  if (result.spans) {
    for (const seg of segments()) {
      seg.span = result.spans[seg.id] || null;
    }
  }
  if (['speaker', 'speaker-review'].includes(result.edit?.field)) {
    view.decided.add(segmentId);
  }
  view.dirty = true;
  if (result.stale) {
    flash(`Saved — ${result.stale} code annotation${result.stale > 1 ? 's' : ''} on this text need re-checking`, true);
  } else if (result.edit) {
    flash(result.moved ? `Saved — ${result.moved} annotations shifted` : 'Saved');
  }
  return result;
}

// Where in `segment.text` the browser's own double-click selection landed.
// Taken from the live selection rather than from word indices, so it reads the
// same on a segment whose word spans are gone (edited, or timings stale) as on
// one that still has them. The body is either those spans joined by single
// spaces or the bare text, so its text is segment.text — if it ever is not,
// give up rather than drop the caret into the middle of some other word.
function selectedRange(body, segment) {
  const selection = window.getSelection();
  if (!selection || !selection.rangeCount || body.textContent !== segment.text) {
    return null;
  }
  const range = selection.getRangeAt(0);
  if (!body.contains(range.startContainer) || !body.contains(range.endContainer)) {
    return null;
  }
  const before = document.createRange();
  before.selectNodeContents(body);
  before.setEnd(range.startContainer, range.startOffset);
  const from = before.toString().length;
  return {from, to: from + range.toString().length};
}

// `select` is a {from, to} range in segment.text to put the caret on; without
// one the caret goes to the end, which is where you want it when the edit was
// opened from the keyboard or the button rather than at a particular word.
// With `split`, the editor opens to split the row: a line break goes in at
// `select` if there is one, and otherwise the hint asks where.
function startEdit(segment, select, {split = false} = {}) {
  const editSession = session;
  const row = view.rows.get(segment.id);
  if (!row || view.confirming || view.speakerId) return;
  if (segment.dropped && !view.editor) {
    flash('Restore this row before editing it.');
    return;
  }
  if (view.editor) {
    focusEditor();
    return;
  }
  if (split) pauseAudio();
  setActive(segment.id, false);
  row.classList.add('vf-editing');
  const body = row.querySelector('.vf-body');
  const area = document.createElement('textarea');
  area.className = 'vf-edit';
  area.setAttribute('aria-label', `Transcript text at ${hms(segment.start)}`);
  area.setAttribute('aria-describedby', 'vf-edit-hint');
  area.value = segment.text;
  area.rows = Math.max(2, Math.ceil(segment.text.length / 90));
  const tools = document.createElement('div');
  tools.className = 'vf-edit-tools';
  tools.innerHTML = `<button type="button" class="vf-edit-save">Save</button>
    <button type="button" class="vf-edit-cancel">Cancel</button>`;
  const saveButton = tools.querySelector('.vf-edit-save');
  const cancelButton = tools.querySelector('.vf-edit-cancel');
  const splitButton = document.createElement('button');
  splitButton.type = 'button';
  splitButton.className = 'vf-split-here';
  splitButton.textContent = 'Split here';
  splitButton.title = 'Start a new row at the cursor (Shift+Enter)';
  const canSplit = splittable(segment);
  if (canSplit) tools.prepend(splitButton);
  const hint = document.createElement('p');
  hint.id = 'vf-edit-hint';
  hint.className = 'vf-edit-hint';
  hint.setAttribute('role', 'status');
  const error = document.createElement('p');
  error.className = 'vf-edit-error';
  error.setAttribute('role', 'alert');
  const lines = () => area.value.split('\n').map(line => line.trim()).filter(Boolean);
  const editor = {area, changed: () => area.value !== segment.text, saving: false};
  view.editor = editor;
  let note = '';
  const describe = () => {
    const n = lines().length;
    saveButton.textContent = n > 1 ? 'Save split' : 'Save';
    hint.textContent = note + (n > 1
      ? `Saving creates ${n} rows. Review each speaker afterward.`
      : split
        ? 'Place the cursor where the next speaker starts, then choose Split here.'
        : 'Enter saves. Esc cancels.');
  };
  area.addEventListener('input', () => {
    note = '';
    error.textContent = '';
    describe();
  });
  body.replaceChildren(area, tools, hint, error);
  area.focus();
  const end = area.value.length;
  area.setSelectionRange(
    Math.min(select ? select.from : end, end),
    Math.min(select ? select.to : end, end)
  );

  // The break goes before the word the cursor is in, and takes the place of
  // the spaces around it. Never into a word, never over selected text.
  const splitHere = () => {
    const text = area.value;
    let from = area.selectionStart;
    while (from > 0 && from < text.length && !/\s/.test(text[from - 1]) && !/\s/.test(text[from])) {
      from -= 1;      // inside a word: back to its start
    }
    let to = from;
    while (from > 0 && text[from - 1] === ' ') {
      from -= 1;
    }
    while (to < text.length && text[to] === ' ') {
      to += 1;
    }
    if (!text.slice(0, from).trim() || !text.slice(to).trim() || text[from - 1] === '\n' || text[to] === '\n') {
      hint.textContent = 'Place the cursor between two words in the same line.';
      return false;
    }
    area.setRangeText('\n', from, to, 'end');
    area.rows = Math.max(area.rows, area.value.split('\n').length + 1);
    return true;
  };
  splitButton.addEventListener('click', event => {
    event.stopPropagation();
    note = '';
    error.textContent = '';
    if (splitHere()) {
      describe();
    }
    area.focus();
  });

  if (split && select && splitHere()) {
    const word = area.value.slice(area.selectionStart).split(/\s/)[0];
    note = `New row starts at “${word}” based on the playhead. `;
  }
  describe();

  const finish = async (commit) => {
    if (editSession !== session || view.editor !== editor || editor.saving) return;
    const parts = lines();
    const showError = message => { error.textContent = message; };
    if (commit && (!parts.length || (parts.length > 1 && !canSplit))) {
      showError(parts.length ? 'This row has too few timed words to split.'
        : 'Enter transcript text before saving. To remove the row, cancel and choose Drop.');
      return;
    }
    const splitDraft = parts.length > 1;
    let pieces;
    if (commit && (splitDraft || parts[0] !== segment.text)) {
      editor.saving = true;
      area.readOnly = true;
      for (const button of tools.children) button.disabled = true;
      hint.textContent = 'Saving…';
      showError('');
      const data = splitDraft ? {split: parts} : {text: parts[0]};
      const result = await postEdit(segment.id, data, editSession, showError);
      if (editSession !== session) return;
      if (!result || (splitDraft && !result.pieces)) {
        if (result) showError('Restart the app to save splits. The server is older than this page.');
        editor.saving = false;
        area.readOnly = false;
        for (const button of tools.children) button.disabled = false;
        describe();
        area.focus();
        return;
      }
      pieces = result.pieces;
    }
    view.editor = null;
    setActive(segment.id, false);
    if (pieces) {
      insertPieces(segment, pieces);
    } else {
      renderRow(segment);
      row.focus({preventScroll: true});
    }
  };

  tools.addEventListener('click', event => event.stopPropagation());
  saveButton.onclick = () => finish(true);
  editor.cancel = cancelButton.onclick = () => finish(false);
  body.addEventListener('keydown', function onEditKey(event) {
    if (view.editor !== editor || event.isComposing) return;
    event.stopPropagation();
    if (event.key === 'Escape') {
      event.preventDefault();
      finish(false);
    } else if (event.target === area && event.key === 'Enter' && !event.shiftKey) {
      event.preventDefault();
      finish(true);
    }
  });
}

function focusEditor() {
  flash(view.editor.saving ? 'Saving this edit…' : 'Save or cancel the open edit first.', true);
  view.editor.area.focus();
}

// After a split: the first piece is this row, updated where it stands, and the
// rest are new rows right after it. The current row stays on the first piece,
// so Enter and the speaker keys walk through the pieces in order.
function insertPieces(segment, pieces) {
  const [first, ...rest] = pieces;
  for (const key of Object.keys(segment)) {
    if (!(key in first)) {
      delete segment[key];   // whole-row facts (the second model's line) are gone
    }
  }
  Object.assign(segment, first);
  const list = segments();
  list.splice(list.indexOf(segment) + 1, 0, ...rest);
  view.order = new Map(list.map((s, i) => [s.id, i]));
  let anchor = view.rows.get(segment.id);
  for (const piece of rest) {
    view.byId.set(piece.id, piece);
    const row = document.createElement('div');
    row.dataset.id = piece.id;
    row.className = rowClass(piece);
    row.tabIndex = -1;
    row.innerHTML = rowHtml(piece);
    anchor.after(row);
    view.rows.set(piece.id, row);
    anchor = row;
  }
  renderRow(segment);
  renderTrack();
  const firstRow = view.rows.get(segment.id);
  firstRow.focus({preventScroll: true});
  play(segment, {scroll: needsScroll(firstRow)});
  flash(`Split into ${pieces.length} rows. Review each speaker.`);
}

// Diarization assigns a segment to a voice cluster; when it puts one utterance
// on the wrong cluster, this moves that segment alone. A whole cluster wearing
// the wrong name is a different mistake — that is a rename in tx["speakers"],
// not eight hundred of these.
const NEW_SPEAKER = '\u0000new';

function startSpeakerEdit(segment) {
  const editSession = session;
  const row = view.rows.get(segment.id);
  if (!row || view.confirming || view.speakerId) return;
  if (view.editor) {
    focusEditor();
    return;
  }
  if (segment.dropped) {
    flash('Restore this row before changing its speaker.');
    return;
  }
  view.speakerId = segment.id;
  setActive(segment.id, false);
  const cell = row.querySelector('.vf-spk');
  const select = document.createElement('select');
  select.className = 'vf-spk-pick';
  select.setAttribute('aria-label', `Speaker at ${hms(segment.start)}`);
  for (const [key, name] of Object.entries(view.tx?.speakers || {})) {
    const option = document.createElement('option');
    option.value = key;
    option.textContent = name;
    option.selected = key === segment.speaker;
    select.appendChild(option);
  }
  const add = document.createElement('option');
  add.value = NEW_SPEAKER;
  add.textContent = 'someone else…';
  select.appendChild(add);
  cell.replaceWith(select);
  select.focus();

  const finish = async (commit) => {
    if (editSession !== session || view.speakerId !== segment.id) {
      return;
    }
    view.speakerId = null;
    const picked = select.value;
    let edit;
    if (commit && picked === NEW_SPEAKER) {
      // Someone pyannote never gave a cluster to. Rare, but it happens to
      // people who speak twice in ninety minutes.
      const name = (window.prompt('Name of the speaker:') || '').trim();
      if (name) edit = {newSpeaker: name};
    } else if (commit && picked && picked !== segment.speaker) {
      edit = {speaker: picked};
    }
    if (edit) {
      view.confirming = true;
      await postEdit(segment.id, edit, editSession);
      if (editSession !== session) return;
      view.confirming = false;
    }
    renderRow(segment);
  };

  select.addEventListener('keydown', event => {
    event.stopPropagation();
    if (event.key === 'Escape') {
      event.preventDefault();
      finish(false);
    } else if (event.key === 'Enter') {
      event.preventDefault();
      finish(true);
    }
  });
  select.addEventListener('change', () => finish(true));
  select.addEventListener('blur', () => finish(false));
}

// Confirm and move on — the review loop is listen, judge, ✓, listen. The row
// updates where it stands rather than vanishing out of the list, so the only
// movement is the deliberate one to the next row in the selected group.
//
// `speaker` makes it one keystroke per row: Enter says "right as it stands", a
// speaker's number says "right, and said by this person", correcting the
// speaker if it was wrong. Either way the next row plays.
async function confirmSegment(segment, speaker = null) {
  if (view.confirming || view.speakerId) return;
  if (view.editor) {
    focusEditor();
    return;
  }
  if (segment.dropped) {
    // Already judged: Enter moves on, but nobody said a row that is gone.
    if (speaker) {
      flash('Restore this row before choosing its speaker.');
    } else {
      jump(1);
    }
    return;
  }
  let body = null;
  if (speaker && speaker !== segment.speaker) {
    body = {speaker};
  } else if (segment.status === 'unreviewed' || segment.speaker_review_pending) {
    body = {status: 'ok'};
  } else if (segment.speaker_suggestion) {
    body = {speakerDecision: {...segment.speaker_suggestion, action: 'keep'}};
  }
  // A row already corrected or confirmed has nothing left to record: posting
  // {status: 'ok'} again would turn "edited" into "confirmed" and drop the row
  // out of the Edited group, though its correction is still in the log.
  if (body) {
    const editSession = session;
    view.confirming = true;
    const result = await postEdit(segment.id, body, editSession);
    if (editSession !== session) return;
    view.confirming = false;
    if (!result) return;
  }
  renderRow(segment);
  // Anchor the jump on what was just confirmed, not on wherever the playhead
  // drifted to — ✓ on a row you clicked should advance from that row.
  setActive(segment.id, false);
  const remaining = counts()[view.scope];
  if (view.scope === 'queue' && !remaining) {
    flash('Review queue complete.');
    return;
  }
  jump(1);
}

// Noise, an inaudible mumble, Whisper hallucinating in silence: a row with
// nothing in it worth transcribing. Dropping it takes its text out of the .md
// and its audio out of playback, and moves on like Confirm, because it is a
// verdict on the row. The row stays in the list, struck through, so a slip of
// the D key costs one click to undo. Restoring stays put.
async function dropSegment(segment, drop = true) {
  if (view.confirming || view.speakerId) return;
  if (view.editor) {
    focusEditor();
    return;
  }
  const editSession = session;
  view.confirming = true;
  const result = await postEdit(segment.id, {drop}, editSession);
  if (editSession !== session) return;
  view.confirming = false;
  if (!result) return;
  if (segment.dropped !== drop) {
    flash('Restart the app to drop rows. The server is older than this page.', true);
    return;
  }
  if (drop && canPlay() && !audio.paused && view.activeId === segment.id) {
    view.boundedId = null;
    pauseAudio();
  }
  findGaps();
  renderRow(segment);
  renderTrack();
  setActive(segment.id, false);
  if (!drop) {
    flash(`Restored the row at ${hms(segment.start)}`);
    return;
  }
  flash(`Dropped the row at ${hms(segment.start)}. Restore brings it back.`);
  if (view.scope === 'queue' && !counts().queue) {
    flash('Review queue complete.');
    return;
  }
  jump(1);
}

function flash(message, sticky = false) {
  const element = root.querySelector('#vf-flash');
  if (!element) {
    return;
  }
  element.textContent = message;
  element.classList.toggle('vf-flash-warn', sticky);
  clearTimeout(element._timer);
  if (!message) return;
  element._timer = setTimeout(() => {
    element.textContent = '';
    element.classList.remove('vf-flash-warn');
  }, sticky ? 8000 : 2000);
}

// --- rendering --------------------------------------------------------------

function wordsHtml(segment) {
  const words = segment.words || [];
  if (!words.length) {
    return esc(segment.text);
  }
  // A Whisper segment is one row with one speaker, but diarization labels each
  // word, and in fast exchanges it sometimes hears the voice change inside the
  // row. Underline those words in the other speaker's colour: that is where to
  // listen for a second person. Not once a person has set this row's speaker:
  // every word still carries the old machine label then, and marking all of
  // them would only repeat what they already overruled. A piece of a split row
  // inherits its speaker, so there the words' own labels are still news.
  const mixed = new Set(words.map(w => w.speaker).filter(Boolean)).size > 1;
  const evidence = mixed || !view.decided.has(segment.id);
  if (segment.words_stale || segment.text !== segment.orig) {
    return typedWordsHtml(segment, evidence);
  }
  return words.map(w => wordHtml(segment, w, evidence)).join(' ');
}

// After an edit the stored words describe what the ASR heard, not the text.
// The server aligns the text back onto them (txfmt.text_timings): a word
// kept or retyped in place has a time, and one typed where the ASR heard
// nothing does not, so it stays plain text rather than borrow a neighbour's
// time. Each word is found in the text in order, and everything between them
// is kept as typed, so the row's text is still exactly segment.text — which
// selectedRange and playheadOffset rely on.
function typedWordsHtml(segment, evidence) {
  const text = segment.text;
  const timed = segment.text_words;
  if (!Array.isArray(timed)) {
    return esc(text);       // the row still seeks as a whole
  }
  let html = '';
  let at = 0;
  for (const w of timed) {
    const from = text.indexOf(w.w, at);
    if (!w.w || from < 0) {
      return esc(text);
    }
    html += esc(text.slice(at, from)) + wordHtml(segment, w, evidence);
    at = from + w.w.length;
  }
  return html + esc(text.slice(at));
}

function wordHtml(segment, w, evidence) {
  if (typeof w.t0 !== 'number' || typeof w.t1 !== 'number') {
    return esc(w.w);
  }
  // Word confidence is shown, never used to flag: it is an alignment
  // posterior, and function words score near zero while being correct.
  const faint = typeof w.p === 'number' && w.p < 0.25 ? ' vf-faint' : '';
  const other = evidence && w.speaker && w.speaker !== segment.speaker
    ? ` vf-heard-other ${speakerClass(w.speaker)}` : '';
  const title = other ? ` title="Diarization heard ${esc(speakerName(w.speaker))} say this"` : '';
  return `<span class="vf-word${faint}${other}"${title} data-t0="${w.t0}" data-t1="${w.t1}">${esc(w.w)}</span>`;
}

function flagsHtml(segment) {
  const chips = [];
  const rank = view.rank.get(segment.id);
  if (rank) {
    chips.push(`<span class="vf-chip vf-chip-rank" title="Ranked ${rank} of ${view.rank.size} on this interview by how likely the transcript is to be wrong. Ordering is not used to lay the list out — it only decides what gets flagged.">#${rank}</span>`);
  }
  if ((segment.flags || []).includes('disagree')) {
    // Name the disputed words when we have them — that is what tells you
    // whether this is worth listening to before you press play.
    const odd = (segment.odd || []).join(', ');
    chips.push(`<span class="vf-chip vf-chip-dis" title="The second ASR model did not produce ${odd ? 'these words: ' + esc(odd) : 'most of this text'}">2nd model differs${odd ? ': ' + esc(odd) : ''}</span>`);
  }
  const drift = segment.drift;
  if ((segment.flags || []).includes('timing') && drift) {
    // The text may be right while the clock is wrong: forced alignment can
    // slip, and then ▶ plays the wrong few seconds of audio. The slip often
    // starts part-way through a segment, so this points at where the displaced
    // words are, not at the segment's start. It offers the other model's
    // position rather than picking a winner — nothing here knows which of the
    // two is correct.
    const at = Math.max(0, drift.at + drift.dt);
    const part = drift.n < (segment.words || []).length ? `its last ${drift.n} words` : 'these words';
    chips.push(`<button class="vf-chip vf-chip-time" data-at="${at}" title="The second model puts ${part} ${Math.abs(drift.dt).toFixed(1)}s ${drift.dt > 0 ? 'later' : 'earlier'}, at ${hms(at)}. If the audio here does not match the text, our alignment slipped — click to listen there instead.">also try ${hms(at)}</button>`);
  }
  if ((segment.flags || []).includes('repeat')) {
    chips.push('<span class="vf-chip vf-chip-rep" title="Near-identical to a nearby segment — Whisper repetition loop">repeat</span>');
  }
  for (const note of segment.notes || []) {
    chips.push(`<span class="vf-chip vf-chip-sus" title="Known mishearing pattern">${esc(note)}</span>`);
  }
  if (segment.speaker_review_pending) {
    chips.push('<span class="vf-chip vf-chip-rep">Check speaker</span>');
  } else if (segment.status === 'edited') {
    chips.push('<span class="vf-chip vf-chip-ok">edited</span>');
  } else if (segment.status === 'ok') {
    chips.push('<span class="vf-chip vf-chip-ok">confirmed</span>');
  }
  return chips.join('');
}

// Each piece of a split needs a word with a time, to have a place in the audio.
function splittable(segment) {
  return (segment.words || []).filter(w => Number.isFinite(w.t0) && Number.isFinite(w.t1)).length > 1;
}

// Where in segment.text the audio is: the start of the word being spoken, or
// of the next one if the playhead is between words. Null unless that is inside
// the row's clickable words and after the first, the only places a new row
// can start. Read off the spans, like selectedRange, so it is a caret position
// in the text the editor will hold.
function playheadOffset(segment) {
  const body = view.rows.get(segment.id)?.querySelector('.vf-body');
  if (!canPlay() || !body || body.textContent !== segment.text) {
    return null;
  }
  const time = audio.currentTime;
  const words = wordsOf(segment.id);
  let i = words.findLastIndex(word => word.t0 <= time);
  if (i >= 0 && time >= words[i].t1) {
    i += 1;
  }
  if (i <= 0 || i >= words.length) {
    return null;
  }
  const before = document.createRange();
  before.selectNodeContents(body);
  before.setEndBefore(words[i].el);
  return before.toString().length;
}

function startSplit(segment) {
  const at = playheadOffset(segment);
  startEdit(segment, at === null ? null : {from: at, to: at}, {split: true});
}

// A dropped row keeps its place in time, struck through, with ▶ to hear it
// again and Restore. Nothing else applies to text that is not in the transcript.
function droppedRowHtml(segment) {
  const time = hms(segment.start);
  return `
    <button class="vf-play" data-time="${time}" aria-label="Play row at ${time}" ${canPlay() ? '' : 'disabled'}>▶</button>
    <div class="vf-meta">
      <span class="vf-time">${time}</span>
      <span class="vf-spk-name ${speakerClass(segment.speaker)}">${esc(speakerName(segment.speaker))}</span>
    </div>
    <div class="vf-content">
      <div class="vf-body"><del>${esc(segment.text)}</del></div>
      <div class="vf-chips"><span class="vf-chip vf-chip-drop" title="Left out of the transcript and skipped in playback. The recording itself is unchanged.">dropped</span></div>
    </div>
    <div class="vf-actions">
      <button class="vf-restore-btn" title="Put this row back in the transcript (D)">Restore</button>
    </div>`;
}

function rowHtml(segment) {
  if (segment.dropped) {
    return droppedRowHtml(segment);
  }
  const time = hms(segment.start);
  const alt = segment.alt && segment.alt !== segment.text
    ? `<div class="vf-alt">Second model: ${esc(segment.alt)}</div>`
    : '';
  const chips = flagsHtml(segment);
  const suggested = segment.speaker_suggestion;
  const speakerReview = suggested ? `<div class="vf-speaker-review">
    <span>Check speaker: ${esc(speakerName(suggested.speaker))}? Listen before deciding.</span>
    <button data-speaker-decision="accept">Use suggested speaker</button>
    <button data-speaker-decision="keep">Keep current speaker</button>
  </div>` : '';
  // Only where there is something to decide. On every other row a Confirm
  // button would be a question nobody asked; Enter and the speaker keys still
  // confirm any row, for listening to the whole interview.
  const confirmButton = needsReview(segment)
    ? '<button class="vf-ok-btn" title="Confirm and play the next row (Enter)">Confirm</button>'
    : '';
  return `
    <button class="vf-play" data-time="${time}" aria-label="Play row at ${time}" ${canPlay() ? '' : 'disabled'}>▶</button>
    <div class="vf-meta">
      <span class="vf-time">${time}</span>
      <button class="vf-spk ${speakerClass(segment.speaker)}" aria-label="Change speaker, currently ${esc(speakerName(segment.speaker))}" title="Change speaker (S)">${esc(speakerName(segment.speaker))}</button>
    </div>
    <div class="vf-content">
      <div class="vf-body">${wordsHtml(segment)}</div>
      ${alt}
      ${speakerReview}
      ${chips ? `<div class="vf-chips">${chips}</div>` : ''}
    </div>
    <div class="vf-actions">
      <button class="vf-edit-btn" title="Edit this text (E)">Edit</button>
      ${splittable(segment) ? '<button class="vf-split-btn" title="Split this row at the playhead or at a word you choose">Split</button>' : ''}
      <button class="vf-drop-btn" title="Nothing worth transcribing here: take this row out of the transcript, skip its audio, and play the next row (D)">Drop</button>
      ${confirmButton}
    </div>`;
}

function rowClass(segment) {
  const classes = ['vf-row'];
  if (segment.dropped) {
    classes.push('vf-dropped');
  } else if (isFlagged(segment) || segment.speaker_review_pending) {
    classes.push('vf-flag');
  }
  if (segment.id === view.activeId) {
    classes.push('vf-active');
  }
  return classes.join(' ');
}

function renderRow(segment) {
  const row = view.rows.get(segment.id);
  if (!row) {
    return;
  }
  const hadFocus = row.contains(document.activeElement);
  row.innerHTML = rowHtml(segment);
  row.className = rowClass(segment);
  if (hadFocus) row.focus({preventScroll: true});
  view.words.delete(segment.id);
  lit = null;
  if (view.playingId === segment.id) {
    view.playingId = null;      // the fresh markup shows ▶ again
    markPlaying();
  }
  const tick = view.ticks.get(segment.id);
  if (tick) {
    if (!hasTick(segment)) {
      tick.remove();
      view.ticks.delete(segment.id);
    } else {
      tick.classList.toggle('vf-tick-done', isChecked(segment));
    }
  }
  // The row stays put — yanking it out from under the cursor mid-correction is
  // hostile — but the counts must tell the truth about what is left.
  renderScopes();
}

function renderList() {
  const list = root.querySelector('#vf-list');
  view.rows.clear();
  view.words.clear();
  lit = null;
  view.playingId = null;

  // One innerHTML for ~1k segments and ~10k word spans: building them as
  // separate elements is measurably slower and buys nothing, since every
  // handler below is delegated on the container.
  list.innerHTML = segments().map(segment =>
    `<div class="${rowClass(segment)}" data-id="${esc(segment.id)}" tabindex="-1">${rowHtml(segment)}</div>`
  ).join('') || '<p class="vf-empty">This transcript has no rows to verify.</p>';
  for (const row of list.querySelectorAll('.vf-row')) {
    view.rows.set(row.dataset.id, row);
  }
  renderTrack();
  renderScopes();
}

// The timeline is the answer to "where am I in the interview": flagged
// segments as ticks across the whole duration, with the playhead on top.
function renderTrack() {
  const track = root.querySelector('#vf-track');
  const marks = track.querySelector('.vf-track-marks');
  const total = duration();
  view.ticks.clear();
  track.hidden = !total;
  track.querySelector('#vf-scrub').max = total;
  if (!total) {
    marks.replaceChildren();
    return;
  }
  marks.innerHTML = segments().filter(hasTick).map(s =>
    `<i class="vf-tick${isChecked(s) ? ' vf-tick-done' : ''}" data-id="${esc(s.id)}" style="left:${(s.start / total) * 100}%"></i>`
  ).join('');
  for (const tick of marks.children) {
    view.ticks.set(tick.dataset.id, tick);
  }
}

function renderScopes() {
  const tabs = root.querySelector('#vf-tabs');
  const n = counts();
  for (const scope of SCOPES) {
    let button = tabs.querySelector(`[data-scope="${scope.id}"]`);
    if (!button) {
      button = document.createElement('button');
      button.className = 'vf-tab';
      button.dataset.scope = scope.id;
      button.onclick = () => {
        view.scope = scope.id;
        storeScope(scope.id);
        renderScopes();
      };
      tabs.appendChild(button);
    }
    button.classList.toggle('vf-tab-on', view.scope === scope.id);
    button.title = scope.id === 'all'
      ? 'Confirming a row plays the row right after it, flagged or not. For listening to the whole interview.'
      : `Confirming a row plays the next ${scope.label.toLowerCase()} row (${n[scope.id]}), skipping the rows between. All transcript rows stay visible.`;
    button.setAttribute('aria-pressed', String(view.scope === scope.id));
    // Every row is every row; its count would only repeat the total below.
    button.textContent = scope.id === 'all' ? scope.label : `${scope.label} (${n[scope.id]})`;
  }
  // A dropped row is no longer a row of the transcript, so it counts in
  // neither total.
  const all = segments().filter(s => !s.dropped);
  const dropped = segments().length - all.length;
  const checked = all.filter(isChecked).length;
  root.querySelector('#vf-progress').textContent = segments().length
    ? `${checked} of ${all.length} rows checked${dropped ? ` · ${dropped} dropped` : ''}` : '';
}

// The speakers and the number key that files the current row under each. A
// click does the same as the key, for whoever is not on the keyboard.
function renderSpeakers() {
  const legend = root.querySelector('#vf-speakers');
  legend.replaceChildren();
  const keys = speakerKeys();
  if (!keys.length) {
    return;
  }
  const label = document.createElement('span');
  label.className = 'vf-label';
  label.textContent = 'Said by:';
  legend.appendChild(label);
  keys.forEach((key, i) => {
    const button = document.createElement('button');
    button.className = `vf-said ${speakerClass(key)}`;
    button.dataset.speaker = key;
    button.title = `Press ${i + 1}: confirm the current row as said by ${speakerName(key)} — changing its speaker if needed — and play the next row`;
    const kbd = document.createElement('kbd');
    kbd.textContent = String(i + 1);
    button.append(kbd, speakerName(key));
    button.onclick = () => {
      const active = view.activeId ? view.byId.get(view.activeId) : null;
      if (active) {
        confirmSegment(active, key);
      } else {
        flash('Play or click a row first, then choose who said it.');
      }
    };
    legend.appendChild(button);
  });
}

function chrome() {
  return `
    <div class="vf-header">
    <div class="vf-bar">
      <div class="vf-transport" role="group" aria-label="Playback">
        <button id="vf-playpause" aria-label="Play audio" title="Play / pause (Space)">▶</button>
        <span id="vf-clock" class="vf-clock">0:00 / 0:00</span>
        <button id="vf-loop" aria-pressed="false" title="Repeat the current row (L)">Loop</button>
        <button id="vf-skip" aria-pressed="true" title="Jump over stretches of ${SKIP_MIN} seconds or more with no words and no voice. Turn off to hear everything, for example to listen for speech the transcript missed.">Skip silence</button>
        <button id="vf-speed" aria-label="Playback speed 1 times. Change speed" title="Change playback speed ([ and ])">1×</button>
      </div>
      <span class="vf-jump">
        <button id="vf-prev" title="Previous segment in the selected group (P)">⟨ Previous</button>
        <button id="vf-next" title="Next segment in the selected group (N)">Next ⟩</button>
      </span>
      <div class="vf-session">
        <span id="vf-progress" class="vf-progress"></span>
        <button id="vf-exit">Back to coding</button>
      </div>
    </div>
    <div class="vf-bar vf-bar-review">
      <div class="vf-scope">
        <span class="vf-label" id="vf-scope-label">Next goes to</span>
        <div id="vf-tabs" class="vf-tabs" role="group" aria-labelledby="vf-scope-label"></div>
      </div>
      <div id="vf-speakers" class="vf-speakers"></div>
    </div>
    <div id="vf-track" class="vf-track">
      <div class="vf-track-marks" aria-hidden="true"></div>
      <input id="vf-scrub" type="range" aria-label="Seek in recording" min="0" max="0" step="any" value="0">
    </div>
    <div id="vf-flash" class="vf-flash" role="status"></div>
    </div>
    <details class="vf-hint">
      <summary>Review controls and shortcuts</summary>
      <ol>
        <li><strong>Listen:</strong> click ▶ beside a row to play that segment, or click a word to play from there.</li>
        <li><strong>Correct:</strong> choose <b>Edit</b> for text or click the speaker name to change it. If two people speak in a row, pause at the change of speaker and choose <b>Split</b>.</li>
        <li><strong>Confirm:</strong> choose <b>Confirm</b> if the row is correct, or choose the speaker under <b>Said by</b> to confirm the row with that speaker. The next row in the selected group plays.</li>
        <li><strong>Drop:</strong> if a row is only noise or nothing can be made out, choose <b>Drop</b>. Its text leaves the transcript and playback skips its audio. <b>Restore</b> puts it back.</li>
      </ol>
      <p><b>Skip silence</b> jumps over stretches with no speech while playing. Turn it off to hear everything.</p>
      <p><b>Needs review</b> steps through flagged rows and split rows with a speaker to check.
        <b>Edited</b> steps through corrections. <b>Every row</b> steps through the whole recording.</p>
      <p>Keys act on the outlined row: the one you clicked, or the one playing. <kbd>Enter</kbd> confirms, <kbd>1</kbd>–<kbd>9</kbd> confirm with a speaker,
        <kbd>E</kbd> edits, <kbd>S</kbd> changes the speaker, and <kbd>D</kbd> drops or restores the row. Dotted underlines show where the automatic speaker labels differ.</p>
      <p><kbd>N</kbd> / <kbd>P</kbd> move within the selected group, and <kbd>↓</kbd> / <kbd>↑</kbd> move by one row.
        <kbd>Space</kbd> plays or pauses, <kbd>R</kbd> replays, <kbd>L</kbd> toggles Loop, and <kbd>[</kbd> / <kbd>]</kbd> change speed.
        Use the timeline to seek. With the timeline focused, the arrow keys seek by five seconds.</p>
    </details>
    <div id="vf-noaudio" class="vf-noaudio" hidden></div>
    <div id="vf-list" class="vf-list"></div>`;
}

function onKeyDown(event) {
  if (!view.tx || view.speakerId || event.defaultPrevented || event.isComposing
      || event.ctrlKey || event.metaKey || event.altKey) {
    return;
  }
  if (view.editor) {
    if (event.key === 'Escape') view.editor.cancel();
    return;
  }
  // The timeline only needs the keys that move it; Enter, the speaker keys and
  // the rest still act on the current row after a click on it.
  const field = event.target.closest('input, textarea, select, [contenteditable]');
  if (field && !(field.type === 'range' && !RANGE_KEYS.has(event.key))) return;
  if ((event.key === 'Enter' || event.key === ' ') && event.target.closest('button, a, summary')) return;
  const active = view.activeId ? view.byId.get(view.activeId) : null;
  switch (event.key) {
    case ' ':
      event.preventDefault();
      togglePlay();
      break;
    case 'ArrowDown':
      event.preventDefault();
      step(1);
      break;
    case 'ArrowUp':
      event.preventDefault();
      step(-1);
      break;
    case 'n':
    case 'N':
      event.preventDefault();
      jump(1);
      break;
    case 'p':
    case 'P':
      event.preventDefault();
      jump(-1);
      break;
    case 'l':
    case 'L':
      toggleLoop();
      break;
    case '[':
      setSpeed(view.speedIndex - 1);
      break;
    case ']':
      setSpeed(view.speedIndex + 1);
      break;
    case 'r':
    case 'R':
      if (active) {
        play(active, {scroll: false});
      }
      break;
    case 's':
    case 'S':
      if (active) {
        event.preventDefault();
        startSpeakerEdit(active);
      }
      break;
    case 'e':
    case 'E':
      if (active) {
        event.preventDefault();
        startEdit(active);
      }
      break;
    case 'd':
    case 'D':
      if (active) {
        event.preventDefault();
        if (!event.repeat) dropSegment(active, !active.dropped);
      }
      break;
    case 'Enter':
      if (active) {
        event.preventDefault();
        if (!event.repeat) confirmSegment(active);
      }
      break;
    default: {
      const speaker = /^[1-9]$/.test(event.key) ? speakerKeys()[Number(event.key) - 1] : null;
      if (active && speaker) {
        event.preventDefault();
        if (!event.repeat) confirmSegment(active, speaker);
      }
      break;
    }
  }
}

function toggleLoop() {
  if (!canPlay()) return;
  view.loop = !view.loop;
  root.querySelector('#vf-loop').setAttribute('aria-pressed', String(view.loop));
}

function setSkipSilence(on) {
  view.skipSilence = on;
  skipMemo.key = null;
  root.querySelector('#vf-skip').setAttribute('aria-pressed', String(on));
}

// --- entry points -----------------------------------------------------------

export function initVerify(container, exitHandler) {
  root = container;
  onExit = exitHandler;
  root.innerHTML = chrome();
  root.hidden = true;
  const header = root.querySelector('.vf-header');
  new ResizeObserver(() => root.style.setProperty('--vf-header-height', `${header.offsetHeight}px`)).observe(header);

  audio = new Audio();
  audio.preload = 'metadata';
  // `timeupdate` still fires (on seek, and while paused); it is the coarse
  // backstop. `pump` is what keeps the highlight and the loop bounds tight.
  audio.addEventListener('timeupdate', tick);
  audio.addEventListener('seeked', tick);
  // A media element can't see status codes. If audio stops loading, the
  // likeliest cause when hosted is a session that ended: check, and go to
  // sign-in rather than leave the player silently dead.
  audio.addEventListener('error', async () => {
    if (!audio.getAttribute('src')) return;
    const audioSession = session;
    const me = await sessionInfo();
    if (audioSession !== session) return;
    if (me.signedOut) toSignIn();
    else flash('Audio could not be loaded.', true);
  });
  audio.addEventListener('loadedmetadata', () => {
    if (!canPlay()) return;
    // The real duration only arrives now, and the ticks are positioned against
    // it — a .tx.json duration off by a second would slide every tick.
    if (view.tx) {
      renderTrack();
    }
    updatePlaybackControls();
    clockSecond = -1;
    updateClock();
  });
  audio.addEventListener('play', () => {
    if (!canPlay() || audio.paused) return;
    markTransport(true);
    startPump();
    markPlaying();
  });
  audio.addEventListener('pause', () => {
    markTransport(false);
    tick();      // land the highlight on where the audio actually stopped
    markPlaying();
  });

  root.querySelector('#vf-playpause').onclick = togglePlay;
  root.querySelector('#vf-loop').onclick = toggleLoop;
  setSkipSilence(storedSkip());
  root.querySelector('#vf-skip').onclick = () => {
    setSkipSilence(!view.skipSilence);
    storeSkip(view.skipSilence);
    flash(view.skipSilence ? 'Skipping stretches with no speech' : 'Playing everything, silence included');
  };
  root.querySelector('#vf-speed').onclick = () =>
    setSpeed((view.speedIndex + 1) % SPEEDS.length);
  root.querySelector('#vf-prev').onclick = () => jump(-1);
  root.querySelector('#vf-next').onclick = () => jump(1);
  root.querySelector('#vf-exit').onclick = () => closeVerify();

  const scrub = root.querySelector('#vf-scrub');
  scrub.oninput = () => scrubTo(scrub.valueAsNumber);
  scrub.onkeydown = event => {
    if (event.ctrlKey || event.metaKey || event.altKey) return;
    if (!['ArrowLeft', 'ArrowDown', 'ArrowRight', 'ArrowUp'].includes(event.key)) return;
    event.preventDefault();
    const delta = event.key === 'ArrowLeft' || event.key === 'ArrowDown' ? -5 : 5;
    scrubTo(stepTime(audio.currentTime, delta));
  };

  const list = root.querySelector('#vf-list');
  list.onclick = event => {
    const row = event.target.closest('.vf-row');
    const segment = row && view.byId.get(row.dataset.id);
    if (!segment) {
      return;
    }
    if (!view.editor && !view.speakerId) selectRow(segment);
    const speakerDecision = event.target.closest('[data-speaker-decision]');
    if (speakerDecision && segment.speaker_suggestion) {
      if (view.confirming || view.speakerId) return;
      if (view.editor) {
        focusEditor();
        return;
      }
      const editSession = session;
      view.confirming = true;
      row.querySelectorAll('[data-speaker-decision]').forEach(button => button.disabled = true);
      postEdit(segment.id, {speakerDecision: {
        ...segment.speaker_suggestion, action: speakerDecision.dataset.speakerDecision
      }}, editSession).finally(() => {
        if (editSession === session) {
          view.confirming = false;
          renderRow(segment);
        }
      });
    } else if (event.target.closest('.vf-play')) {
      if (segment.id === view.playingId) {
        pauseAudio();
      } else {
        play(segment, {scroll: false});
      }
    } else if (event.target.closest('.vf-edit-btn')) {
      startEdit(segment);
    } else if (event.target.closest('.vf-drop-btn, .vf-restore-btn')) {
      dropSegment(segment, !segment.dropped);
    } else if (event.target.closest('.vf-split-btn')) {
      startSplit(segment);
    } else if (event.target.closest('.vf-ok-btn')) {
      confirmSegment(segment);
    } else if (event.target.closest('.vf-spk')) {
      startSpeakerEdit(segment);
    } else if (event.target.closest('.vf-chip-time')) {
      // Unbounded: the point is to hear what is actually around that moment.
      // The audio is elsewhere but it is this row being judged, so the row
      // stays current rather than following the playhead.
      seekTo(Number(event.target.closest('.vf-chip-time').dataset.at), null, {held: segment.id});
      setActive(segment.id, false);
    } else {
      const word = event.target.closest('.vf-word');
      if (word) {
        seekTo(Number(word.dataset.t0), segment);
      }
      setActive(segment.id, false);
    }
  };
  list.ondblclick = event => {
    const row = event.target.closest('.vf-row');
    const segment = row && view.byId.get(row.dataset.id);
    if (!segment || view.editor || !event.target.closest('.vf-body')) {
      return;
    }
    // Double-clicking a word does here what it does in any text: selects that
    // word, ready to be retyped. It also plays from that word, because the
    // reason you are about to retype it is that you need to hear it again —
    // and the first of the two clicks has already seeked there anyway.
    const word = event.target.closest('.vf-word');
    if (word) {
      seekTo(Number(word.dataset.t0), segment);
    }
    startEdit(segment, selectedRange(row.querySelector('.vf-body'), segment));
  };

  root.addEventListener('keydown', onKeyDown);
  // A mouse click leaves focus on the button clicked, and the next Enter
  // pressed that button again instead of confirming: ▶ replayed, Next skipped,
  // a Said by speaker filed the next row under them too. So a pointer click
  // hands focus back to the current row. A key press on a button (detail 0)
  // keeps its focus where the person tabbed to.
  root.addEventListener('click', event => {
    if (!event.detail || root.hidden || view.editor || view.speakerId) return;
    if (!event.target.closest('button') || event.target.closest('dialog')) return;
    focusActive();
  });
  // Focus that fell to the page, not into the view, still reaches the view.
  document.addEventListener('keydown', event => {
    if (!root.hidden && (event.target === document.body || event.target === document.documentElement)) {
      onKeyDown(event);
    }
  });
}

export async function openVerify(fileName, atOffset = null) {
  const openedSession = ++session;
  view.tx = null;
  resetAudio();
  view.file = fileName;
  root.hidden = false;
  root.setAttribute('aria-label', `Audio verification for ${fileName}`);
  root.focus({preventScroll: true});
  flash('');
  root.querySelector('#vf-list').textContent = 'Loading transcript…';
  root.querySelector('#vf-tabs').replaceChildren();
  root.querySelector('#vf-speakers').replaceChildren();
  root.querySelector('#vf-progress').textContent = '';
  root.querySelector('#vf-track').hidden = true;
  root.querySelector('#vf-noaudio').hidden = true;
  updatePlaybackControls();
  let tx;
  try {
    tx = await apiFetch(`/api/tx?name=${encodeURIComponent(fileName)}`);
  } catch (error) {
    if (openedSession === session) {
      root.querySelector('#vf-list').textContent = 'Could not load this transcript. Go back to coding and try again.';
    }
    return;
  }
  if (openedSession !== session) return;
  view.tx = tx;
  view.byId = new Map((view.tx.segments || []).map(s => [s.id, s]));
  view.order = new Map((view.tx.segments || []).map((s, i) => [s.id, i]));
  view.words.clear();
  view.rows.clear();
  view.ticks.clear();
  view.activeId = null;
  view.boundedId = null;
  view.editor = null;
  view.confirming = false;
  view.speakerId = null;
  view.playingId = null;
  view.dirty = false;
  view.scope = storedScope();
  findGaps();

  // Risk still ranks the flagged segments — it just labels them instead of
  // ordering them, so the triage signal survives a chronological layout.
  view.decided = new Set((view.tx.edits || [])
    .filter(e => e.field === 'speaker' || e.field === 'speaker-review')
    .map(e => e.seg));
  view.rank = new Map(
    (view.tx.segments || [])
      .filter(isFlagged)
      .sort((a, b) => (b.risk || 0) - (a.risk || 0))
      .map((s, i) => [s.id, i + 1])
  );

  const banner = root.querySelector('#vf-noaudio');
  if (view.tx.audioAvailable) {
    audio.src = apiUrl(`/api/audio?name=${encodeURIComponent(view.tx.audio)}`);
    audio.playbackRate = SPEEDS[view.speedIndex];
    banner.hidden = true;
  } else if (BASE && !view.tx.audio) {
    // Hosted, and the transcript names no recording (the sandbox's practice
    // interview, or a transcript made outside the pipeline).
    banner.hidden = false;
    banner.innerHTML = `
      <strong>This transcript has no audio.</strong> You can still correct its text here.
      To check a transcript against a recording, upload the recording with <b>Upload</b> in the Files list,
      then click <b>Transcribe</b> beside it under Recordings.`;
  } else if (BASE) {
    // Hosted: members can upload the missing file themselves.
    banner.hidden = false;
    banner.innerHTML = `
      <strong>This transcript's audio hasn't been uploaded.</strong> You can still edit the transcript.
      To play it here, upload <code>${esc(view.tx.audio)}</code> with <b>Upload</b> in the Files list.`;
  } else {
    banner.hidden = false;
    banner.innerHTML = `
      <strong>Audio is missing on this computer.</strong> You can still edit the transcript, but playback is unavailable.
      <details>
        <summary>Set up audio playback</summary>
        <p>${view.tx.audio ? `This transcript needs the playback file <code>${esc(view.tx.audio)}</code>.`
          : 'This transcript doesn\'t name a recording, so there is nothing to play.'}</p>
        <ul>
          <li><b>Have that playback file?</b> Put it in <code>md/audio/</code> inside the project folder.
            If you started the app with <code>QDA_AUDIO_DIR</code>, put it in that folder instead.</li>
          <li><b>Have the original recording?</b> Open a terminal in the project folder and run
            <code>make prepare AUDIO="/path/to/original-recording.m4a"</code>, replacing the example path with your recording's path.
            The recording's basename must match the saved transcript: for example, <code>interview-01.m4a</code>
            matches <code>interview-01.tx.json</code>. This reuses the saved transcript and creates playback audio using ffmpeg.</li>
        </ul>
        <p>Then reopen <b>Verify against audio</b> to check for the file again.
          Model installation and a Hugging Face token are only needed for new transcriptions.</p>
      </details>`;
  }

  root.hidden = false;
  renderList();
  renderSpeakers();
  updatePlaybackControls();
  clockSecond = -1;
  updateClock();
  // The timestamp is the one label both views print, so it is what ties the
  // marked row back to the paragraph you just left.
  const landing = atOffset == null ? null : segmentAtOffset(atOffset);
  if (landing && landing.start > 0) flash(`Picked up at ${hms(landing.start)}`);
  openAt(landing);
}

// `keepPlace` is false when the coding view is about to show a different file:
// there is no place to hand back, and the offsets belong to the old transcript.
export function closeVerify({keepPlace = true, notify = true, discardDraft = false} = {}) {
  if (root.hidden) return true;
  if (!discardDraft && (view.editor?.saving || view.editor?.changed())) {
    focusEditor();
    return false;
  }
  if (!discardDraft && view.confirming) {
    flash('Saving this review…', true);
    return false;
  }
  session += 1;
  // Measured before hiding, while the rows still have boxes.
  const at = keepPlace ? readingSpanHere() : null;
  root.hidden = true;
  view.tx = null;
  view.editor = null;
  view.confirming = false;
  view.speakerId = null;
  resetAudio();
  updatePlaybackControls();
  const wasDirty = view.dirty;
  view.dirty = false;
  if (notify) onExit(wasDirty, at);
  return true;
}

export function isVerifying() {
  return root && !root.hidden;
}
