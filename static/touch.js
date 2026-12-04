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
const typingField = 'input:not([type="checkbox"], [type="radio"], [type="range"], [type="button"]), textarea, select, [contenteditable]';
const zoomed = () => (window.visualViewport?.scale ?? 1) > 1.01;
function resetPageScroll() {
  if ((scrollX || scrollY) && !zoomed() && !document.activeElement?.matches(typingField)) scrollTo(0, 0);
}
addEventListener('scroll', resetPageScroll, {passive: true});
addEventListener('focusout', () => setTimeout(resetPageScroll, 100));
window.visualViewport?.addEventListener('resize', resetPageScroll);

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
  return {left: view.offsetLeft, top: view.offsetTop, right: view.offsetLeft + view.width,
    bottom: view.offsetTop + view.height, width: view.width, height: view.height};
}

// The box fixed overlays are laid out in. Pinch-zoomed, Safari shrinks
// innerWidth and innerHeight to the zoomed-in part, but fixed elements and
// getBoundingClientRect still measure against this, which zoom leaves alone.
export function layoutViewport() {
  const root = document.documentElement;
  return {width: root.clientWidth, height: root.clientHeight};
}
