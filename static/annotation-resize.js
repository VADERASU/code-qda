import {state} from './state.js';
import {lineRects} from './text-geometry.js';
import {isTouch, layoutViewport} from './touch.js';

// How far through a word a handle must be dragged to jump across it, as a share
// of the word. More than half from where the handle rests, so a thumb that
// wobbles there does not flick it back and forth.
const PULL = 0.65;

// Adjusts a passage: every code applied to exactly the same words moves with it.
export function createAnnotationResizer({textDisplay, transcriptText, main, fileBar, codeLabel, onSave}) {
  const {rangeFor, offsetAt, spanFor, snap, step, wordStops} = transcriptText;
  const layer = document.createElement('div');
  layer.id = 'annotation-resize';
  layer.hidden = true;
  const preview = document.createElement('div');
  preview.className = 'annotation-resize-preview';
  const boxes = document.createElement('div');
  preview.appendChild(boxes);
  const bar = document.createElement('div');
  bar.className = 'annotation-resize-bar';
  bar.setAttribute('role', 'group');
  bar.setAttribute('aria-label', 'Adjust passage');
  const title = document.createElement('strong');
  const hint = document.createElement('span');
  const save = document.createElement('button');
  save.type = 'button';
  save.textContent = 'Save';
  save.setAttribute('aria-keyshortcuts', 'Enter');
  save.className = 'annotation-resize-save';
  const cancelButton = document.createElement('button');
  cancelButton.type = 'button';
  cancelButton.textContent = 'Cancel';
  bar.append(title, hint, save, cancelButton);
  layer.append(preview, bar);
  document.body.appendChild(layer);

  let editing = null;
  let drag = null;
  let scrollFrame = null;
  const handles = {};

  function validContext() {
    return editing && editing.file === state.currentFile && editing.rawText === state.rawText
      && editing.ids.every(id => state.annotations.some(a => a.id === id
        && a.start === editing.originalStart && a.end === editing.originalEnd));
  }

  // A thumb covers the words it is moving, so the bar repeats them.
  function describe() {
    if (!drag) {
      hint.textContent = isTouch() ? 'Drag a handle; it snaps to whole words. For part of a word, select the text instead.'
        : 'Drag a handle (Alt for single letters) or select the new passage. Enter to save · Esc to cancel.';
      return;
    }
    const {start, end} = editing;
    const near = drag.edge === 'start' ? rangeFor(start, Math.min(start + 32, end)) : rangeFor(Math.max(end - 32, start), end);
    const words = (near?.toString() ?? '').replace(/\s+/g, ' ').trim();
    const cut = end - start > 32 ? '…' : '';
    hint.textContent = drag.edge === 'start' ? `Starts “${words}${cut}”` : `Ends “${cut}${words}”`;
  }

  function draw() {
    if (!editing) return;
    if (!validContext() || textDisplay.hidden) {
      cancel();
      return;
    }
    const bounds = main.getBoundingClientRect();
    const top = fileBar.hidden ? bounds.top : Math.max(bounds.top, fileBar.getBoundingClientRect().bottom);
    const page = layoutViewport();
    preview.style.clipPath = `inset(${top}px ${Math.max(0, page.width - bounds.right)}px ${Math.max(0, page.height - bounds.bottom)}px ${bounds.left}px)`;
    bar.style.maxWidth = `${Math.max(0, bounds.width - 24)}px`;
    bar.style.right = `${Math.max(12, page.width - bounds.right + 12)}px`;
    const range = rangeFor(editing.start, editing.end);
    boxes.replaceChildren();
    for (const rect of range ? lineRects(range) : []) {
      const box = document.createElement('div');
      box.className = 'annotation-resize-box';
      Object.assign(box.style, {left: `${rect.left}px`, top: `${rect.top}px`,
        width: `${rect.width}px`, height: `${rect.height}px`});
      boxes.appendChild(box);
    }
    const first = rangeFor(editing.start, Math.min(step(editing.start, 1), editing.end))?.getClientRects()[0];
    const last = rangeFor(Math.max(editing.start, step(editing.end, -1)), editing.end)?.getClientRects();
    for (const [edge, rect] of [['start', first], ['end', last?.[last.length - 1]]]) {
      const handle = handles[edge];
      handle.hidden = !rect;
      if (rect) Object.assign(handle.style, {
        left: `${(edge === 'start' ? rect.left : rect.right) - 6}px`, top: `${rect.top}px`,
        height: `${Math.max(18, rect.height)}px`
      });
      handle.setAttribute('aria-valuenow', String(editing[edge]));
      handle.setAttribute('aria-valuetext', `${edge === 'start' ? 'Start' : 'End'} of ${state.rawText.slice(editing.start, editing.end).trim().slice(0, 100)}`);
      handle.setAttribute('aria-valuemin', String(edge === 'start' ? 0 : editing.start + 1));
      handle.setAttribute('aria-valuemax', String(edge === 'start' ? editing.end - 1 : state.rawText.length));
    }
    describe();
    save.disabled = !range || !state.rawText.slice(editing.start, editing.end).trim()
      || (editing.start === editing.originalStart && editing.end === editing.originalEnd);
  }

  function setBoundary(edge, offset) {
    if (!editing) return;
    // A handle dragged into a formula stops at a whole part of its TeX.
    const {start, end} = snap(
      edge === 'start' ? Math.max(0, Math.min(offset, editing.end - 1)) : editing.start,
      edge === 'end' ? Math.max(editing.start + 1, Math.min(offset, state.rawText.length)) : editing.end);
    if (!rangeFor(start, end)) return;
    Object.assign(editing, {start, end});
    draw();
  }

  // Pull a dragged edge onto a whole word.
  function magnet(edge, offset) {
    const at = edge === 'start' ? Math.min(offset, editing.end - 1) : Math.max(offset, editing.start + 1);
    const {before, after} = wordStops(at, edge);
    const allowed = stop => stop !== null && (edge === 'start' ? stop < editing.end : stop > editing.start);
    if (!allowed(before) || !allowed(after)) return allowed(before) ? before : allowed(after) ? after : editing[edge];
    if (before === after) return before;
    const pull = editing[edge] === before ? PULL : editing[edge] === after ? 1 - PULL : 0.5;
    return (at - before) / (after - before) > pull ? after : before;
  }

  function updateFromPoint(x, y) {
    if (!drag || !editing) return;
    // Follow the edge itself, not the finger, which may hold the handle off
    // to one side of the text.
    x += drag.dx;
    y += drag.dy;
    // Ignore overlay hit targets when asking the browser for a text caret.
    layer.style.visibility = 'hidden';
    let node, offset;
    try {
      if (document.caretPositionFromPoint) {
        const position = document.caretPositionFromPoint(x, y);
        node = position?.offsetNode;
        offset = position?.offset;
      } else {
        const range = document.caretRangeFromPoint(x, y);
        node = range?.startContainer;
        offset = range?.startOffset;
      }
    } finally {
      layer.style.visibility = '';
    }
    const at = offsetAt(node, offset, drag.edge);
    if (at !== null) setBoundary(drag.edge, drag.letters ? at : magnet(drag.edge, at));
  }

  function autoScroll() {
    scrollFrame = null;
    if (!drag || !editing) return;
    const bounds = main.getBoundingClientRect();
    const top = fileBar.hidden ? bounds.top : fileBar.getBoundingClientRect().bottom;
    const bottom = Math.min(bounds.bottom, layoutViewport().height);
    const step = drag.y < top + 30 ? -12 : drag.y > bottom - 35 ? 12 : 0;
    if (step && drag.x >= bounds.left && drag.x <= bounds.right) {
      main.scrollTop += step;
      updateFromPoint(drag.x, Math.max(top + 2, Math.min(drag.y, bottom - 2)));
    }
    scrollFrame = requestAnimationFrame(autoScroll);
  }

  function finishDrag(revert = false) {
    if (!drag) return;
    const previous = drag;
    drag = null;
    if (scrollFrame !== null) cancelAnimationFrame(scrollFrame);
    scrollFrame = null;
    const handle = handles[previous.edge];
    if (handle.hasPointerCapture(previous.pointerId)) handle.releasePointerCapture(previous.pointerId);
    if (revert && editing) {
      editing.start = previous.start;
      editing.end = previous.end;
    }
    draw();
  }

  for (const edge of ['start', 'end']) {
    const handle = document.createElement('button');
    handle.type = 'button';
    handle.className = `annotation-resize-handle annotation-resize-${edge}`;
    handle.setAttribute('role', 'slider');
    handle.setAttribute('aria-label', `${edge === 'start' ? 'Start' : 'End'} of passage`);
    handle.setAttribute('aria-orientation', 'horizontal');
    handle.title = `Drag to resize ${edge}; use Left/Right arrow keys when focused, with Ctrl or Option for whole words`;
    handle.addEventListener('pointerdown', event => {
      if (!editing || event.button !== 0) return;
      event.preventDefault();
      handle.focus({preventScroll: true});
      window.getSelection().removeAllRanges();
      const box = handle.getBoundingClientRect();
      drag = {edge, pointerId: event.pointerId, start: editing.start, end: editing.end,
        x: event.clientX, y: event.clientY, letters: event.altKey,
        dx: box.left + box.width / 2 - event.clientX, dy: box.top + box.height / 2 - event.clientY};
      draw();
      // Capture is best effort: the pointer may already have been cancelled.
      try { handle.setPointerCapture(event.pointerId); } catch { /* document listeners still handle the drag */ }
      scrollFrame = requestAnimationFrame(autoScroll);
    });
    handle.addEventListener('keydown', event => {
      if (!editing || !['ArrowLeft', 'ArrowRight'].includes(event.key)) return;
      event.preventDefault();
      const direction = event.key === 'ArrowRight' ? 1 : -1;
      const next = step(editing[edge], direction);
      if (!event.ctrlKey && !event.altKey) {
        setBoundary(edge, next);
        return;
      }
      const stop = wordStops(next, edge)[direction > 0 ? 'after' : 'before'];
      if (stop !== null && (edge === 'start' ? stop < editing.end : stop > editing.start)) setBoundary(edge, stop);
    });
    handles[edge] = handle;
    preview.appendChild(handle);
  }

  function cancel() {
    finishDrag();
    editing = null;
    main.classList.remove('resizing-annotation');
    layer.hidden = true;
    boxes.replaceChildren();
  }

  function useSelection() {
    if (!editing || drag) return;
    const selection = window.getSelection();
    if (!selection.rangeCount || selection.isCollapsed) return;
    const span = spanFor(selection.getRangeAt(0));
    if (span && rangeFor(span.start, span.end)) {
      editing.start = span.start;
      editing.end = span.end;
      draw();
    }
  }

  save.addEventListener('click', () => {
    if (!validContext() || save.disabled) return;
    const {ids, start, end} = editing;
    cancel();
    window.getSelection().removeAllRanges();
    onSave(ids, start, end);
  });
  cancelButton.addEventListener('click', cancel);
  document.addEventListener('pointermove', event => {
    if (!drag || drag.pointerId !== event.pointerId) return;
    event.preventDefault();
    drag.x = event.clientX;
    drag.y = event.clientY;
    drag.letters = event.altKey;
    updateFromPoint(drag.x, drag.y);
  });
  document.addEventListener('pointerup', event => {
    if (drag?.pointerId === event.pointerId) finishDrag();
  });
  document.addEventListener('pointercancel', event => {
    if (drag?.pointerId === event.pointerId) finishDrag(true);
  });
  document.addEventListener('keydown', event => {
    if (editing && event.key === 'Enter' && !event.isComposing && !event.repeat
        && event.target !== cancelButton
        && !event.target.closest?.('input, textarea, select, [contenteditable="true"]')) {
      event.preventDefault();
      useSelection();
      save.click();
    }
    if (editing && event.key === 'Escape') {
      event.preventDefault();
      cancel();
      window.getSelection().removeAllRanges();
    }
  });
  document.addEventListener('selectionchange', useSelection);
  document.addEventListener('scroll', draw, true);
  window.addEventListener('resize', draw);
  main.addEventListener('readingchange', draw);
  new ResizeObserver(draw).observe(textDisplay);
  window.addEventListener('blur', () => finishDrag(true));

  return {
    get active() { return Boolean(editing); },
    cancel,
    useSelection,
    begin(id) {
      cancel();
      const annotation = state.annotations.find(a => a.id === id);
      if (!annotation || !state.currentFile || textDisplay.hidden
          || !Number.isInteger(annotation.start) || !Number.isInteger(annotation.end)
          || annotation.start < 0 || annotation.end > state.rawText.length
          || annotation.start >= annotation.end) return;
      const endRange = rangeFor(Math.max(annotation.start, step(annotation.end, -1)), annotation.end);
      const ids = state.annotations.filter(a => !a.stale === !annotation.stale
        && a.start === annotation.start && a.end === annotation.end).map(a => a.id);
      editing = {ids, file: state.currentFile, rawText: state.rawText,
        start: annotation.start, end: annotation.end,
        originalStart: annotation.start, originalEnd: annotation.end};
      title.textContent = `Adjust passage · ${ids.length > 1 ? `${ids.length} codes` : codeLabel(annotation.codeId)}`;
      title.title = title.textContent;
      window.getSelection().removeAllRanges();
      main.classList.add('resizing-annotation');
      layer.hidden = false;
      // A sidebar entry can represent many screens of text. Bring the end
      // into view so extending it does not begin with an invisible handle.
      const rects = endRange?.getClientRects();
      const last = rects?.[rects.length - 1];
      const bounds = main.getBoundingClientRect();
      const top = fileBar.hidden ? bounds.top : fileBar.getBoundingClientRect().bottom;
      const bottom = Math.min(bounds.bottom, layoutViewport().height);
      if (last && (last.top < top || last.bottom > bottom - 110)) {
        main.scrollTop += last.top - (top + (bottom - top) / 2);
      }
      draw();
      (handles.end.hidden ? cancelButton : handles.end).focus({preventScroll: true});
    }
  };
}
