import {apiUrl} from './api.js';

// Keep the text and both revisions together throughout review. A conflict
// leaves the draft open so the reader can still copy their work.
export function initTextEditor(edit, clean, {snapshot, saved}) {
  const dialog = document.getElementById('text-editor');
  const title = document.getElementById('editor-title');
  const file = document.getElementById('editor-file');
  const message = document.getElementById('editor-message');
  const field = dialog.querySelector('textarea');
  const cancel = document.getElementById('editor-cancel');
  const save = document.getElementById('editor-save');
  const progress = document.getElementById('ocr-progress');
  const elapsed = document.getElementById('ocr-elapsed');
  let draft;
  let saving = false;

  function show(text, error = false) {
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

  function updateSave() {
    save.disabled = saving || !draft || !field.value.trim() || (!draft.ocr && field.value === draft.content);
  }

  async function open(ocr) {
    const session = {ocr};
    draft = session;
    title.textContent = ocr ? 'Clean OCR' : 'Edit text';
    file.textContent = '';
    field.hidden = true;
    save.disabled = true;
    show('Checking saved changes…');
    dialog.showModal();
    try {
      const current = await snapshot();
      if (draft !== session) return;
      if (!current) return dialog.close();
      Object.assign(session, current);
      file.textContent = current.name;
      let content = current.content;
      if (ocr) {
        const result = await runOcr(session);
        if (draft !== session) return;
        content = result.content;
        title.textContent = 'Review OCR';
      }
      show(ocr ? 'Review and correct the new text before saving. The original PDF stays unchanged.'
        : 'Edit the Markdown below. Keep coded passages intact so their codes can follow them.');
      field.value = content;
      field.hidden = false;
      field.focus();
      const offset = ocr ? 0 : current.offset;
      field.setSelectionRange(offset, offset);
      if (!offset) field.scrollTop = 0;
      updateSave();
    } catch (error) {
      if (draft === session) show(error.message, true);
    }
  }

  edit.onclick = () => open(false);
  clean.onclick = () => open(true);
  field.oninput = updateSave;
  cancel.onclick = () => dialog.close();
  dialog.oncancel = event => { if (saving) event.preventDefault(); };
  dialog.onclose = () => {
    draft?.controller?.abort();
    progress.hidden = true;
    draft = null;
    field.value = '';
  };
  save.onclick = async () => {
    const {name, rev, textRev} = draft;
    saving = cancel.disabled = field.readOnly = true;
    updateSave();
    show('Saving changes…');
    let committed = false;
    try {
      const result = await post('edit-text', name, {rev, textRev, ocr: draft.ocr, content: field.value});
      committed = true;
      await saved(name, result.moved, field.selectionStart);
      dialog.close();
    } catch (error) {
      show(committed ? 'Text saved. Reload the page to see your changes.' : error.message, true);
    } finally {
      saving = cancel.disabled = field.readOnly = false;
      if (!committed) updateSave();
    }
  };
}
