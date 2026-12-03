// Fingers and mice need different handling on the transcript. iOS draws its
// own selection handles and never sends mouseup once a long press has started
// a selection, and it sends mouse events only to elements it thinks are
// clickable. The last pointer that pressed anything decides which applies.
let lastPointerType = matchMedia('(pointer: coarse)').matches ? 'touch' : 'mouse';
addEventListener('pointerdown', event => {
  lastPointerType = event.pointerType;
}, {capture: true, passive: true});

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
