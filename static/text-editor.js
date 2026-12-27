import {layoutViewport} from './touch.js';
import {apiUrl} from './api.js';
import {focusBarControl} from './file-actions.js';
import {clearPlace, firstVisibleIndex, readingLine} from './place.js';

const main = document.getElementById('main');
const bar = document.getElementById('file-bar');
const display = document.getElementById('text-display');
const inline = document.getElementById('inline-editor');
const dialog = document.getElementById('text-editor');

// Textareas don't expose character rectangles. Lay out the same Markdown
// briefly at the same width to translate between source offsets and screen y.
function measure(field, openingOffset) {
  const copy = document.createElement('div');
  copy.className = 'measure';
  copy.textContent = field.value + '\n';
  inline.append(copy);
  const node = copy.firstChild;
  const range = document.createRange();
  function topAt(index) {
    range.setStart(node, index);
    range.setEnd(node, index + 1);
    return range.getBoundingClientRect().top;
  }
  let offset = openingOffset ?? field.selectionStart;
  let top = topAt(offset);
  // A reader may have scrolled away from the caret before pressing Save.
  if (openingOffset == null &&
      (top < bar.getBoundingClientRect().bottom || top >= Math.min(main.getBoundingClientRect().bottom, layoutViewport().height))) {
    offset = firstVisibleIndex(node, readingLine(bar));
    top = topAt(Math.min(offset, node.length - 1));
  }
  copy.remove();
  return {offset, top};
}

function controls(root, prefix) {
  return {
    field: root.querySelector('textarea'),
    message: document.getElementById(prefix + '-message'),
    cancel: document.getElementById(prefix + '-cancel'),
    save: document.getElementById(prefix + '-save')
  };
}

// Keep the text and both revisions together throughout review. A conflict
// leaves the draft open so the reader can still copy their work.
export function initTextEditor(edit, clean, {snapshot, saved, restore}) {
  const manual = controls(inline, 'inline');
  const review = controls(dialog, 'editor');
  const title = document.getElementById('editor-title');
  const file = document.getElementById('editor-file');
  const progress = document.getElementById('ocr-progress');
  const elapsed = document.getElementById('ocr-elapsed');
  let draft;

  function show(text, error = false) {
    const {message} = draft;
    message.textContent = text;
    message.classList.toggle('error', error);
  }

  async function post(action, name, data, signal) {
    const response = await fetch(apiUrl(`/api/${action}?name=${encodeURIComponent(name)}`), {
      method: 'POST', headers: {'Content-Type': 'application/json'}, body: JSON.stringify(data), signal
    });
    const result = await response.json().catch(() => null);
    if (response.status === 401) throw new Error('Sign in again in another tab, then retry.');
    if (!response.ok || !result) throw new Error(result?.error || 'Could not complete the request. Try again.');
    return result;
  }

  async function runOcr(session) {
    const start = performance.now();
    const controller = new AbortController();
    session.controller = controller;
    function tick() {
      const seconds = Math.floor((performance.now() - start) / 1000);
      elapsed.textContent = `${Math.floor(seconds / 60)}:${String(seconds % 60).padStart(2, '0')}`;
    }
    tick();
    progress.hidden = false;
    show('Running olmOCR on all pages. The job stops after 5 minutes without reported progress. Your saved text and PDF are unchanged.');
    const timer = setInterval(tick, 1000);
    try {
      return await post('clean-ocr', session.name, {}, controller.signal);
    } finally {
      clearInterval(timer);
      if (draft === session) progress.hidden = true;
    }
  }

  // Older browsers need an explicit height to keep #main as the only scroller.
  function fit() {
    const {field} = manual;
    if (inline.hidden || CSS.supports('field-sizing', 'content')) return;
    inline.style.minHeight = field.offsetHeight + 'px';
    field.style.height = 'auto';
    field.style.height = field.scrollHeight + 'px';
    inline.style.minHeight = '';
  }
  new ResizeObserver(fit).observe(main);

  function hasChanges() {
    return !inline.hidden && manual.field.value !== draft.content;
  }

  function updateSave() {
    const {save, field, ocr} = draft;
    save.disabled = field.readOnly || !field.value.trim() || (!ocr && !hasChanges());
  }

  function toggleInline(active) {
    main.classList.toggle('editing', active);
    manual.save.hidden = manual.cancel.hidden = !active;
    document.getElementById('sidebar').inert = active;
    document.getElementById('sidebar-toggle').disabled = active;
  }

  function close(place) {
    if (!draft || draft.saving) return;
    const {field, ocr, scrollTop, width, offset, controller} = draft;
    controller?.abort();
    draft = null;
    if (ocr) {
      dialog.close();
      progress.hidden = true;
    } else {
      toggleInline(false);
      manual.message.textContent = '';
      inline.hidden = true;
      display.hidden = false;
      if (place) restore(place.offset, place.top);
      // The text has rewrapped since, so the old scroll position is elsewhere.
      else if (scrollTop > 0 && offset != null && main.clientWidth !== width) restore(offset);
      else main.scrollTop = scrollTop;
      focusBarControl(edit);
    }
    field.readOnly = false;
    field.value = '';
  }

  async function open(ocr) {
    if (draft) return;
    const session = {ocr, ...(ocr ? review : manual), scrollTop: main.scrollTop};
    const {field, save} = session;
    draft = session;
    save.disabled = true;
    if (ocr) {
      title.textContent = 'Clean OCR';
      file.textContent = '';
      field.hidden = true;
      show('Checking saved changes…');
      dialog.showModal();
    } else {
      toggleInline(true);
    }
    try {
      const current = await snapshot();
      if (draft !== session) return;
      if (!current) return close();
      Object.assign(session, current);
      if (ocr) {
        file.textContent = current.name;
        const result = await runOcr(session);
        if (draft !== session) return;
        title.textContent = 'Review OCR';
        show('Review and correct the new text before saving. The original PDF stays unchanged.');
        field.value = result.content;
        field.hidden = false;
        field.focus();
        field.setSelectionRange(0, 0);
        field.scrollTop = 0;
      } else {
        clearPlace();
        session.scrollTop = main.scrollTop;
        session.width = main.clientWidth;
        field.value = current.content;
        display.hidden = true;
        inline.hidden = false;
        fit();
        field.setSelectionRange(current.offset, current.offset);
        field.focus({preventScroll: true});
        if (current.top != null) {
          main.scrollTop += measure(field, current.offset).top - current.top;
        }
      }
      updateSave();
    } catch (error) {
      if (draft === session) show(error.message, true);
    }
  }

  async function commit() {
    const {name, rev, textRev, ocr, field, save, cancel} = draft;
    const place = ocr ? null : measure(field);
    draft.saving = save.disabled = cancel.disabled = field.readOnly = true;
    save.textContent = 'Saving…';
    show(ocr ? 'Saving changes…' : '');
    let committed = false;
    try {
      const result = await post('edit-text', name, {rev, textRev, ocr, content: field.value});
      committed = true;
      await saved(name, result.moved, ocr ? field.selectionStart : null);
    } catch (error) {
      show(committed ? 'Text saved. Reload the page to see your changes.' : error.message, true);
      return;
    } finally {
      save.textContent = 'Save changes';
      draft.saving = cancel.disabled = false;
      if (!committed) {
        field.readOnly = false;
        updateSave();
        field.focus({preventScroll: true});
      }
    }
    close(place);
  }

  edit.onclick = () => open(false);
  clean.onclick = () => open(true);
  for (const {field, cancel, save} of [manual, review]) {
    field.oninput = () => {
      fit();
      updateSave();
    };
    cancel.onclick = () => close();
    save.onclick = commit;
  }
  dialog.oncancel = event => {
    event.preventDefault();
    close();
  };
  window.addEventListener('beforeunload', event => {
    if (hasChanges() && (!manual.field.readOnly || draft.saving)) {
      event.preventDefault();
      event.returnValue = true;
    }
  });
  main.addEventListener('keydown', event => {
    if (!draft || draft.ocr || event.isComposing) return;
    if (event.key === 'Escape') close();
    if ((event.ctrlKey || event.metaKey) && event.key.toLowerCase() === 's') {
      event.preventDefault();
      manual.save.click();
    }
  });
  return {
    get inline() { return !inline.hidden; },
    canNavigate() {
      if (!draft || draft.ocr) return true;
      if (draft.saving) return false;
      if (hasChanges() && !manual.field.readOnly) {
        show('Save changes or cancel before leaving this document.');
        return false;
      }
      close();
      return true;
    }
  };
}
