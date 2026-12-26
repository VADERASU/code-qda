// Fingers and mice need different handling on the transcript. iOS draws its
// own selection handles and never sends mouseup once a long press has started
// a selection, and it sends mouse events only to elements it thinks are
// clickable. The last pointer that pressed anything decides which applies.
let lastPointerType = matchMedia('(pointer: coarse)').matches ? 'touch' : 'mouse';
addEventListener('pointerdown', event => {
  lastPointerType = event.pointerType;
}, {capture: true, passive: true});

// Nothing on the page reaches past the screen, but iOS scrolls the page itself
// to lift a focused field above the keyboard and does not always scroll it
// back when the keyboard closes. That leaves a blank band under the app and
// sends swipes to the page instead of the panel under the finger. While a
// field is focused the keyboard may still need the room; otherwise put it back.
// Pinch-zoomed, Safari moves scrollX/scrollY as the reader pans, so putting
// the page back then would yank the zoomed view to the corner on every frame
// of the pan; wait until the reader zooms back out.
let appHeight = 0;     // what the app is shrunk to above a keyboard, or 0
const typingField = 'input:not([type="checkbox"], [type="radio"], [type="range"], [type="button"]), textarea, select, [contenteditable]';
const zoomed = () => (window.visualViewport?.scale ?? 1) > 1.01;
function resetPageScroll() {
  if (!(scrollX || scrollY || (appHeight && window.visualViewport?.offsetTop)) || zoomed()) return;
  if (appHeight || !document.activeElement?.matches(typingField)) scrollTo(0, 0);
}
addEventListener('scroll', resetPageScroll, {passive: true});
addEventListener('focusout', () => setTimeout(resetPageScroll, 100));
window.visualViewport?.addEventListener('resize', resetPageScroll);

// For the code popover and the sidebar's fields, shrink the app to the part of
// the screen above the keyboard. The field is then in view where it stands,
// and iOS has no reason to push the page up and lose the reader's place.
const fittedField = ':is(#popover, #sidebar) input';
const KEYBOARD_MIN = 120;      // less than this is the browser's own toolbars
const KEYBOARD_WAIT = 1000;
const keyboardHeights = new Map();     // by orientation, as last measured
let expected = 0;      // the height likely left above a keyboard about to open
let expectTimer = null;

function fitToKeyboard() {
  const view = window.visualViewport;
  if (!view || zoomed()) return;
  const {width, height} = layoutViewport();
  const typing = document.activeElement?.matches(fittedField);
  const covered = height - view.height;
  let fitted = 0;
  if (typing && covered > KEYBOARD_MIN) {
    keyboardHeights.set(width > height, covered);
    expected = 0;
    fitted = view.height;
  } else if (expected) {
    fitted = Math.min(height, expected);     // some browsers shrink the layout too
  }
  if (fitted !== appHeight) {
    appHeight = fitted;
    if (fitted) document.documentElement.style.setProperty('--app-height', `${fitted}px`);
    else document.documentElement.style.removeProperty('--app-height');
  }
  resetPageScroll();
}

// Call just before focusing one of those fields from a tap. iOS decides whether
// to push the page up before it says how tall the keyboard is, so make room for
// the last one seen, or a likely one. With a hardware keyboard none opens, and
// the room is given back.
export function expectKeyboard() {
  if (!window.visualViewport || !isTouch() || !matchMedia('(pointer: coarse)').matches || appHeight || zoomed()) return;
  const {width, height} = layoutViewport();
  expected = height - (keyboardHeights.get(width > height) ?? Math.round(height * 0.45));
  clearTimeout(expectTimer);
  expectTimer = setTimeout(() => { expected = 0; fitToKeyboard(); }, KEYBOARD_WAIT);
  fitToKeyboard();
}
window.visualViewport?.addEventListener('resize', fitToKeyboard);
window.visualViewport?.addEventListener('scroll', resetPageScroll);
addEventListener('focusin', fitToKeyboard);
addEventListener('focusout', () => setTimeout(() => {
  if (!document.activeElement?.matches(fittedField)) expected = 0;
  fitToKeyboard();
}, 100));

export const pointerKind = () => lastPointerType;
export const isTouch = () => lastPointerType === 'touch';

// Run `handler` for a press anywhere on `target`: mousedown, as before, plus
// a finger lifted without scrolling (a scroll ends in pointercancel instead).
// Tapping blank space on iOS sends no mousedown, so the pointerup covers it.
// A tap on a clickable element can run both; handlers must be idempotent.
export function onPress(target, handler) {
  target.addEventListener('mousedown', handler);
  target.addEventListener('pointerup', event => {
    if (event.pointerType === 'touch') handler(event);
  });
}

// The part of the page the reader can see. When the iOS keyboard opens, the
// visual viewport shrinks but innerHeight does not, so fixed panels placed
// against innerHeight end up behind the keyboard.
export function visibleViewport() {
  const view = window.visualViewport;
  if (!view) return {left: 0, top: 0, right: innerWidth, bottom: innerHeight, width: innerWidth, height: innerHeight};
  const height = expected ? Math.min(view.height, appHeight) : view.height;
  return {left: view.offsetLeft, top: view.offsetTop, right: view.offsetLeft + view.width,
    bottom: view.offsetTop + height, width: view.width, height};
}

// The box fixed overlays are laid out in. Pinch-zoomed, Safari shrinks
// innerWidth and innerHeight to the zoomed-in part, but fixed elements and
// getBoundingClientRect still measure against this, which zoom leaves alone.
export function layoutViewport() {
  const root = document.documentElement;
  return {width: root.clientWidth, height: root.clientHeight};
}
