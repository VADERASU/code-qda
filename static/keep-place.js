// keep-place.js — keeping your place when the pane changes width.
//
// Turning a phone rewraps the text while #main keeps its pixel offset, which
// is then over different words. By the time the page hears about it the old
// layout is gone, so the place is noted as the reader scrolls and put back
// after each change of width.
import {readingOffset, revealWork, scrollToOffset} from './render.js';
import {readingLine} from './place.js';
import {state} from './state.js';

const main = document.getElementById('main');
const textDisplay = document.getElementById('text-display');

// Turning the phone can scroll the pane for a moment afterwards, with no one
// touching it: to clear the code sheet, say. That is not the reader moving.
const SETTLE_MS = 1000;

let width = main.clientWidth;
let place = null;
let placedAt = 0;      // the scrollTop that `place` was noted at or put back to
let quietUntil = 0;

// Verification rows and passage cards have no offset into the open transcript;
// note which one is on the reading line, and how far through it that line is.
const rowLine = () => readingLine(document.querySelector('#verify-view:not([hidden]) .vf-header'));

function rowPlace() {
  const y = rowLine();
  const {left, width: across} = main.getBoundingClientRect();
  // Step over the gaps between rows.
  for (let below = 0; below <= 60; below += 12) {
    const row = document.elementsFromPoint(left + across / 2, y + below)
      .map(element => element.closest('#vf-list .vf-row, .instance-card')).find(Boolean);
    if (!row) continue;
    const {top, height} = row.getBoundingClientRect();
    return {row, through: Math.max(0, (y - top) / height), gap: Math.max(0, top - y)};
  }
  return null;
}

function currentPlace() {
  if (main.scrollTop <= 0) return null;
  const offset = readingOffset();
  return offset === null ? rowPlace() : {offset, text: state.rawText};
}

function stillThere() {
  if (!place) return main.scrollTop <= 0;
  if (place.row) return place.row.getClientRects().length > 0;
  return !textDisplay.hidden && place.text === state.rawText;
}

function note() {
  // The text has rewrapped already: `place` is what to go back to.
  if (main.clientWidth !== width) return;
  if (stillThere()) {
    if (performance.now() < quietUntil) placedAt = main.scrollTop;
    // Keep the original place, not the start of the line it landed on, so
    // turning the phone back and forth does not creep up the page.
    if (Math.abs(main.scrollTop - placedAt) < 1) return;
  }
  place = currentPlace();
  placedAt = main.scrollTop;
}

function restore() {
  if (main.clientWidth === width) return;
  width = main.clientWidth;
  if (!stillThere()) {
    note();
    return;
  }
  if (place?.row) {
    const {top, height} = place.row.getBoundingClientRect();
    main.scrollTop += top + place.through * height - rowLine() - place.gap;
  } else if (place) {
    scrollToOffset(place.offset);
  }
  revealWork();
  placedAt = main.scrollTop;
  quietUntil = performance.now() + SETTLE_MS;
}

// Call before anything else listens for a resize: the code popover closes when
// its passage is off screen, so the passage has to be back by then.
export function initKeepPlace() {
  window.addEventListener('resize', restore);
  window.visualViewport?.addEventListener('resize', restore);
  const observer = new ResizeObserver(() => { restore(); note(); });
  observer.observe(main);
  observer.observe(textDisplay);
  main.addEventListener('scroll', note, {passive: true});
  main.addEventListener('readingchange', () => {
    place = currentPlace();
    placedAt = main.scrollTop;
  });
  for (const type of ['pointerdown', 'wheel', 'keydown']) {
    window.addEventListener(type, () => { quietUntil = 0; }, {capture: true, passive: true});
  }
}
