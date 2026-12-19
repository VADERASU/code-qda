// Notes: memos and comment threads on passages of the open document.
//
// A note marks its passage with its own offsets, not with a coding, so every
// code applied to a passage shares that passage's notes, and a note outlives
// any coding it was about (see qda_notes.py). Here notes get:
//   - a marker in the margin beside the first line of each noted passage,
//   - the note card, where threads are read, written, replied to and resolved,
//   - the Notes menu in the file bar, listing every note in the document,
//     including those on passages whose text has changed since.
// Hosted files keep their notes in the same device copy as their codings.

import {visibleNotes} from './offline-notes.js';
import {apiFetch, apiPost} from './api.js';
import {state, getCodeById, getCodePathLabel, getEffectiveColor, getOverviewEffectiveColor, timeAgo} from './state.js';
import {lineRects} from './text-geometry.js';
import {layoutViewport, onPress} from './touch.js';

const QUOTE_LENGTH = 160;
const CONFIRM_MS = 4000;

const short = (text, length) => {
  const flat = text.replace(/\s+/g, ' ').trim();
  return flat.length > length ? `${flat.slice(0, length - 1).trimEnd()}…` : flat;
};
const plural = (count, one, many = `${one}s`) => `${count} ${count === 1 ? one : many}`;
const spanKey = (start, end) => `${start}:${end}`;

function element(tag, className, text) {
  const node = document.createElement(tag);
  if (className) node.className = className;
  if (text != null) node.textContent = text;
  return node;
}

function button(text, className, action, label) {
  const node = element('button', className, text);
  node.type = 'button';
  if (label) node.setAttribute('aria-label', label);
  node.addEventListener('click', action);
  return node;
}

export function codeChip(codeId) {
  const chip = element('span', 'note-code');
  const swatch = element('span', 'note-code-swatch');
  swatch.setAttribute('aria-hidden', 'true');
  const path = getCodePathLabel(codeId);
  if (path) {
    swatch.style.background = state.currentFile === null ? getOverviewEffectiveColor(codeId) : getEffectiveColor(codeId);
    chip.append(swatch, path);
  } else {
    chip.classList.add('is-removed');
    chip.append(swatch, 'a code since removed');
  }
  return chip;
}

export function appendRelatedCodes(parent, note) {
  if (!note.codeIds.length) return;
  const about = element('span', 'note-about', note.codeIds.length === 1 ? 'Related code' : 'Related codes');
  note.codeIds.forEach(id => about.append(codeChip(id)));
  parent.append(about);
}

export function createNotes({textDisplay, transcriptText, main, fileBar, menu, scrollTo}) {
  const layer = element('div');
  layer.id = 'note-layer';
  const card = element('div');
  card.id = 'note-card';
  card.hidden = true;
  card.setAttribute('role', 'dialog');
  card.setAttribute('aria-labelledby', 'note-card-title');
  card.tabIndex = -1;
  document.body.append(card);
  const summaryCount = menu.querySelector('#notes-count');
  const panel = menu.querySelector('.notes-panel');

  let file = null;          // the document state.notes belongs to
  let status = 'idle';      // idle | loading | ready | failed
  let device = null;
  let pending = 0;
  let recovery = [];
  let syncError = '';
  let loads = 0;
  let frame = 0;
  // The card: what it shows, where it points, and what is open in it.
  let target = null;        // {kind: 'span', start, end, text} | {kind: 'note', id} | {kind: 'document'}
  let anchorRect = null;
  let returnFocus = null;
  let composing = null;     // {codeIds: Set} while the new-note form is open
  let replying = null;      // the note being replied to
  let editing = null;       // the entry being edited
  let confirming = null;    // the entry whose Delete is waiting for a second press
  let confirmTimer = 0;
  let busy = false;
  let message = '';
  // Unsent text, by document and form, so closing the card, opening another
  // document or a reload of the notes loses nothing.
  const drafts = new Map();
  const draftKey = key => `${file}|${key}`;

  const available = () => status === 'ready' && file === state.currentFile;

  function accept(notes) {
    state.notes = Array.isArray(notes) ? notes : [];
  }

  // --- loading and changing -------------------------------------------------

  function acceptRecord(record) {
    pending = record.noteQueue?.length || 0;
    recovery = record.noteRecovery || [];
    syncError = '';
    accept(visibleNotes(record));
    // A transcript edited elsewhere may have different offsets.
    for (const note of state.notes) {
      if (note.start != null && state.rawText.slice(note.start, note.end) !== note.text) note.stale = true;
    }
    status = 'ready';
  }

  function synced(name, record, error) {
    if (!device || file !== name) return;
    if (record) {
      ++loads;
      acceptRecord(record);
    } else if (error) {
      syncError = error.status === 401 ? 'Sign in to sync notes.' : 'Notes saved on this device. Waiting to sync.';
    }
    refresh();
  }

  async function load(name, {keep = false, snapshot, store, record} = {}) {
    const request = ++loads;
    if (!keep || name !== file) {
      file = name;
      device = store;
      pending = 0;
      recovery = [];
      syncError = '';
      hide();
      if (device && record) {
        acceptRecord(record);
      } else {
        accept(snapshot);
        status = Array.isArray(snapshot) ? 'ready' : 'loading';
      }
      refresh();
      if (status === 'ready') return;
    }
    try {
      if (!navigator.onLine) throw new TypeError('Offline');
      const data = device ? await device.refresh(name)
        : await apiFetch(`/api/notes?name=${encodeURIComponent(name)}`, {signal: AbortSignal.timeout(8000)});
      if (request !== loads) return;
      if (device) acceptRecord(data);
      else accept(data.notes);
      status = 'ready';
    } catch {
      if (request !== loads) return;
      if (status !== 'ready') status = 'failed';
    }
    refresh();
  }

  function clear() {
    ++loads;
    file = device = null;
    status = 'idle';
    accept([]);
    hide();
    refresh();
  }

  // -> null, or a message saying why nothing changed.
  async function change(body) {
    const name = file;
    if (body.body && (body.body.length > 20000 || body.body.includes('\0'))) {
      return 'Write a note of up to 20,000 characters.';
    }
    ++loads;
    if (device) {
      try {
        const record = await device.queue(name, body);
        synced(name, record);
        return null;
      } catch {
        return 'Could not save this note on this device. Keep this tab open and retry.';
      }
    }
    let response, data;
    try {
      response = await apiPost(`/api/notes?name=${encodeURIComponent(name)}`, body);
      data = await response.json().catch(() => null);
    } catch {
      return 'The server could not be reached. Your text is kept here; try again.';
    }
    if (name !== file) return null;
    if (Array.isArray(data?.notes)) accept(data.notes);
    refresh();
    if (!response.ok || !data?.ok) return data?.error || 'The note could not be saved.';
    return null;
  }

  // --- markers in the margin --------------------------------------------------

  function passages() {
    const groups = new Map();
    for (const note of state.notes) {
      if (note.start == null || note.stale) continue;
      const key = spanKey(note.start, note.end);
      if (!groups.has(key)) groups.set(key, {start: note.start, end: note.end, text: note.text, notes: []});
      groups.get(key).notes.push(note);
    }
    return [...groups.values()].sort((a, b) => a.start - b.start || a.end - b.end);
  }

  function redraw() {
    cancelAnimationFrame(frame);
    frame = requestAnimationFrame(draw);
  }

  function draw() {
    if (!layer.isConnected) main.append(layer);
    layer.querySelectorAll('.note-marker').forEach(marker => marker.remove());
    if (!file || file !== state.currentFile || textDisplay.hidden) {
      clearScope();
      return;
    }
    const box = main.getBoundingClientRect();
    const size = parseFloat(getComputedStyle(layer).getPropertyValue('--note-marker-size')) || 18;
    const textRight = textDisplay.getBoundingClientRect().right - box.left + main.scrollLeft;
    const maxLeft = main.clientWidth - size - 2;
    let previous = null;
    for (const group of passages()) {
      const open = group.notes.filter(note => !note.resolved);
      if (!open.length) continue;
      const range = transcriptText.rangeFor(group.start, group.end);
      const line = range && lineRects(range)[0];
      if (!line) continue;
      let top = line.top - box.top + main.scrollTop + (line.height - size) / 2;
      let left = Math.min(textRight + 6, maxLeft);
      // Passages starting on the same line share it: side by side while there
      // is room, then one below the other.
      if (previous && Math.abs(previous.top - top) < size) {
        if (previous.left + size + 4 <= maxLeft) left = previous.left + size + 4;
        else top = previous.top + size + 2;
        left = Math.max(left, previous.left);
      }
      previous = {top, left};
      const marker = button(open.length > 1 ? String(open.length) : '', 'note-marker', () => {
        openCard({kind: 'span', start: group.start, end: group.end, text: group.text}, marker.getBoundingClientRect());
      }, `${plural(open.length, 'note')} on “${short(group.text, 60)}”`);
      marker.dataset.key = spanKey(group.start, group.end);
      marker.setAttribute('aria-haspopup', 'dialog');
      marker.style.top = `${top}px`;
      marker.style.left = `${left}px`;
      marker.addEventListener('mouseenter', () => drawScope(group.start, group.end));
      marker.addEventListener('mouseleave', restoreScope);
      marker.addEventListener('focus', () => drawScope(group.start, group.end));
      marker.addEventListener('blur', restoreScope);
      layer.append(marker);
    }
    restoreScope();
  }

  // The passage a note is on, outlined over the text.
  function drawScope(start, end) {
    clearScope();
    if (textDisplay.hidden) return;
    const range = transcriptText.rangeFor(start, end);
    if (!range) return;
    const box = main.getBoundingClientRect();
    for (const rect of lineRects(range)) {
      const outline = element('div', 'note-scope-box');
      Object.assign(outline.style, {
        top: `${rect.top - box.top + main.scrollTop}px`,
        left: `${rect.left - box.left + main.scrollLeft}px`,
        width: `${rect.width}px`, height: `${rect.height}px`
      });
      layer.append(outline);
    }
  }
  function clearScope() {
    layer.querySelectorAll('.note-scope-box').forEach(box => box.remove());
  }
  // While the card is open on a passage, keep that passage outlined.
  function restoreScope() {
    if (!card.hidden && target?.kind === 'span') drawScope(target.start, target.end);
    else clearScope();
  }

  // --- the note card ------------------------------------------------------------

  function threads() {
    if (!target) return [];
    if (target.kind === 'span') {
      return state.notes.filter(note => !note.stale && note.start === target.start && note.end === target.end);
    }
    if (target.kind === 'note') return state.notes.filter(note => note.id === target.id);
    return state.notes.filter(note => note.start == null);
  }

  // Codes applied to exactly this passage: what a new note can be about.
  function codesHere() {
    if (target?.kind !== 'span') return [];
    const ids = state.annotations
      .filter(a => !a.stale && a.start === target.start && a.end === target.end && getCodeById(a.codeId))
      .map(a => a.codeId);
    return [...new Set(ids)];
  }

  function targetKey() {
    return target.kind === 'span' ? spanKey(target.start, target.end)
      : target.kind === 'note' ? `note:${target.id}` : 'document';
  }

  function textField(key, label, placeholder, onSubmit) {
    const field = element('textarea', 'note-field');
    field.rows = 3;
    field.dataset.key = key;
    field.placeholder = placeholder;
    field.setAttribute('aria-label', label);
    field.value = drafts.get(draftKey(key)) || '';
    field.disabled = busy;
    field.addEventListener('input', () => {
      if (field.value) drafts.set(draftKey(key), field.value);
      else drafts.delete(draftKey(key));
    });
    field.addEventListener('keydown', event => {
      if (event.key === 'Enter' && (event.ctrlKey || event.metaKey)) {
        event.preventDefault();
        onSubmit();
      }
    });
    return field;
  }

  async function act(body, key, after = () => {}) {
    if (busy) return;
    busy = true;
    message = '';
    const original = target;
    const draft = key && draftKey(key);
    const hadFocus = card.contains(document.activeElement);
    render();
    const error = await change(body);
    busy = false;
    if (!error && draft) drafts.delete(draft);
    if (target !== original) {
      if (!card.hidden) render();
      return;
    }
    if (error) message = error;
    else after();
    if (card.hidden) return;
    render();
    position();
    if (hadFocus && !card.contains(document.activeElement)) {
      (card.querySelector(error ? '.note-field' : '.note-add, .note-thread-actions button')
        || card.querySelector('.note-close')).focus({preventScroll: true});
    }
  }

  function renderEntry(note, entry) {
    const row = element('div', 'note-entry');
    const meta = element('div', 'note-meta');
    if (entry.by) meta.append(element('strong', '', entry.by));
    const when = element('time', '', timeAgo(entry.ts));
    when.dateTime = entry.ts;
    when.title = new Date(entry.ts).toLocaleString();
    meta.append(when);
    if (entry.edited) meta.append(element('span', '', 'edited'));
    row.append(meta);
    if (editing === entry.id) {
      const key = `edit:${entry.id}`;
      if (!drafts.has(draftKey(key))) drafts.set(draftKey(key), entry.body);
      const save = () => {
        const body = field.value.trim();
        if (body) act({action: 'edit', id: note.id, entryId: entry.id, previous: entry.body, body}, key, () => { editing = null; });
      };
      const field = textField(key, 'Edit comment', '', save);
      const actions = element('div', 'note-actions');
      actions.append(
        button('Save', 'note-primary', save),
        button('Cancel', '', () => { editing = null; drafts.delete(draftKey(key)); render(); }));
      row.append(field, actions);
      return row;
    }
    row.append(element('div', 'note-body', entry.body));
    if (entry.mine) {
      const actions = element('div', 'note-actions note-entry-actions');
      const remove = button(confirming === entry.id ? 'Delete?' : 'Delete', 'note-delete', () => {
        if (confirming !== entry.id) {
          confirming = entry.id;
          clearTimeout(confirmTimer);
          confirmTimer = setTimeout(() => {
            confirming = null;
            if (!card.hidden) render();
          }, CONFIRM_MS);
          render();
          card.querySelector('.note-delete.is-confirming')?.focus();
          return;
        }
        confirming = null;
        act({action: 'delete', id: note.id, entryId: entry.id, previous: entry.body});
      }, confirming === entry.id ? 'Press again to delete this comment' : 'Delete comment');
      remove.classList.toggle('is-confirming', confirming === entry.id);
      actions.append(button('Edit', '', () => {
        editing = entry.id;
        render();
        card.querySelector(`.note-entry .note-field`)?.focus();
      }, 'Edit comment'), remove);
      row.append(actions);
    }
    return row;
  }

  function renderThread(note) {
    const thread = element('section', 'note-thread');
    thread.dataset.id = note.id;
    thread.classList.toggle('is-resolved', Boolean(note.resolved));
    appendRelatedCodes(thread, note);
    if (note.resolved) {
      thread.append(element('div', 'note-resolved',
        ['Resolved', note.resolved.by && `by ${note.resolved.by}`, timeAgo(note.resolved.ts)].filter(Boolean).join(' · ')));
    }
    note.entries.forEach(entry => thread.append(renderEntry(note, entry)));
    const actions = element('div', 'note-actions note-thread-actions');
    if (replying === note.id) {
      const key = `reply:${note.id}`;
      const send = () => {
        const body = field.value.trim();
        if (body) act({action: 'reply', id: note.id, body}, key, () => { replying = null; });
      };
      const field = textField(key, 'Reply', 'Reply…', send);
      actions.append(button('Reply', 'note-primary', send),
        button('Cancel', '', () => { replying = null; render(); }));
      thread.append(field, actions);
    } else {
      actions.append(
        button('Reply', '', () => {
          replying = note.id;
          render();
          card.querySelector(`.note-thread[data-id="${note.id}"] .note-field`)?.focus();
        }),
        button(note.resolved ? 'Reopen' : 'Resolve', '', () =>
          act({action: 'resolve', id: note.id, resolved: !note.resolved, lastEntry: note.entries.at(-1).id})));
      thread.append(actions);
    }
    return thread;
  }

  function renderComposer() {
    const form = element('div', 'note-compose');
    const key = `new:${targetKey()}`;
    const save = () => {
      const body = field.value.trim();
      if (!body) return;
      const data = {action: 'add', body};
      if (target.kind === 'span') {
        Object.assign(data, {start: target.start, end: target.end,
          text: state.rawText.slice(target.start, target.end), codeIds: [...composing.codeIds]});
      }
      act(data, key, () => { composing = null; });
    };
    const field = textField(key, target.kind === 'document' ? 'Note about this document' : 'New note',
      target.kind === 'document' ? 'A note about the whole document…' : 'A note on this passage…', save);
    form.append(field);
    const codes = codesHere();
    if (codes.length) {
      const about = element('fieldset', 'note-about-choice');
      about.append(element('legend', '', 'Related codes (optional)'));
      const help = element('p', 'note-code-help', 'Select a code if your note is about how it was applied here.');
      help.id = 'note-code-help';
      about.setAttribute('aria-describedby', help.id);
      about.append(help);
      for (const codeId of codes) {
        const label = element('label');
        const box = element('input');
        box.type = 'checkbox';
        box.checked = composing.codeIds.has(codeId);
        box.disabled = busy;
        box.addEventListener('change', () => {
          if (box.checked) composing.codeIds.add(codeId);
          else composing.codeIds.delete(codeId);
        });
        label.append(box, codeChip(codeId));
        about.append(label);
      }
      form.append(about);
    }
    const actions = element('div', 'note-actions');
    actions.append(button('Add note', 'note-primary', save));
    if (threads().length) actions.append(button('Cancel', '', () => { composing = null; render(); }));
    form.append(actions);
    return form;
  }

  function render() {
    card.replaceChildren();
    card.classList.toggle('is-busy', busy);
    const header = element('div', 'note-card-header');
    const title = element('span', '', target.kind === 'document' ? 'Document notes' : 'Passage notes');
    title.id = 'note-card-title';
    if (target.back) header.append(button('‹ Back to results', 'note-back', () => {
      const back = target.back;
      hide();
      back();
    }));
    header.append(title, button('×', 'note-close', () => hide({restoreFocus: true}), 'Close notes'));
    card.append(header);
    const list = threads();
    if (target.kind !== 'document') {
      const text = target.kind === 'span' ? target.text : list[0]?.text || '';
      card.append(element('blockquote', 'note-quote', short(text, QUOTE_LENGTH)));
    }
    if (target.kind === 'note' && list[0]?.stale) {
      card.append(element('p', 'note-stale', 'The text here changed after this note was written.'));
    }
    list.forEach(note => {
      const thread = renderThread(note);
      if (list.length > 1 && note.id === target.noteId) thread.classList.add('is-selected');
      card.append(thread);
    });
    if (target.kind !== 'note') {
      if (!list.length && !composing) composing = {codeIds: new Set()};
      if (composing) card.append(renderComposer());
      else card.append(button('+ Add note', 'note-add', () => {
        composing = {codeIds: new Set()};
        render();
        card.querySelector('.note-compose .note-field')?.focus();
      }));
    } else if (!list.length) {
      card.append(element('p', 'note-empty', 'This note was deleted.'));
    }
    const status = element('p', 'note-message', message || syncStatus());
    status.classList.toggle('error', Boolean(message || recovery.length));
    status.setAttribute('role', 'status');
    card.append(status);
    card.querySelectorAll('button').forEach(control => {
      if (!control.classList.contains('note-close')) control.disabled = busy;
    });
    // Forms open and close inside the card: fit it to the screen again.
    position();
  }

  function anchor() {
    if (target?.kind === 'span') {
      const marker = layer.querySelector(`.note-marker[data-key="${spanKey(target.start, target.end)}"]`);
      if (marker) return marker.getBoundingClientRect();
      const range = textDisplay.hidden ? null : transcriptText.rangeFor(target.start, target.end);
      const line = range && lineRects(range)[0];
      if (line) return line;
    }
    return anchorRect;
  }

  function position() {
    if (card.hidden) return;
    const page = layoutViewport();
    const area = main.getBoundingClientRect();
    const top = Math.max(area.top, fileBar.hidden ? area.top : fileBar.getBoundingClientRect().bottom) + 8;
    const bottom = Math.min(page.height, area.bottom) - 8;
    card.style.maxHeight = `${Math.max(120, bottom - top)}px`;
    card.style.maxWidth = `${page.width - 16}px`;
    const rect = anchor() || {left: area.left, right: area.left, top, bottom: top};
    const width = card.offsetWidth, height = card.offsetHeight;
    const clampLeft = x => Math.max(8, Math.min(x, page.width - width - 8));
    let left = rect.right + 8, y = rect.top;
    const lines = left + width > page.width - 8 && target?.kind === 'span' && !textDisplay.hidden
      ? lineRects(transcriptText.rangeFor(target.start, target.end) || document.createRange()) : [];
    if (left + width <= page.width - 8) {
      // Beside its marker, in the margin.
    } else if (lines.length) {
      // No room beside it: below the passage, or above, so the passage the
      // notes are about stays in view.
      const first = lines[0], last = lines[lines.length - 1];
      left = clampLeft(rect.right - width);
      y = last.bottom + 8 + height <= bottom || first.top - 8 - height < top
        ? last.bottom + 8 : first.top - 8 - height;
    } else {
      left = rect.left - width - 8;
      if (left < 8) left = clampLeft(rect.left);
    }
    card.style.left = `${left}px`;
    card.style.top = `${Math.max(top, Math.min(y, bottom - height))}px`;
  }

  function openCard(next, rect, {compose = false, codeIds = [], noteId, back} = {}) {
    if (!available()) return;
    const same = !card.hidden && target && next.kind === target.kind
      && (next.kind !== 'span' || (next.start === target.start && next.end === target.end))
      && (next.kind !== 'note' || next.id === target.id);
    if (!same) {
      replying = editing = confirming = null;
      message = '';
      returnFocus = document.activeElement;
    }
    target = {...next, back, noteId};
    anchorRect = rect;
    if (compose) composing = {codeIds: new Set(codeIds)};
    else if (!same) composing = null;
    card.hidden = false;
    render();
    position();
    restoreScope();
    // Into the form to write in, else onto the card itself, from where Tab
    // reaches its controls in order.
    (compose && card.querySelector('.note-compose .note-field') || card).focus({preventScroll: true});
    const selected = card.querySelector('.note-thread.is-selected');
    card.scrollTop = compose ? card.scrollHeight
      : selected ? selected.offsetTop - card.querySelector('.note-card-header').offsetHeight - 10 : 0;
  }

  function hide({restoreFocus = false} = {}) {
    if (card.hidden) return;
    const focusBack = restoreFocus && card.contains(document.activeElement) ? returnFocus : null;
    card.hidden = true;
    target = null;
    composing = replying = editing = confirming = null;
    clearScope();
    if (focusBack?.isConnected) focusBack.focus({preventScroll: true});
  }

  // --- the Notes menu ---------------------------------------------------------

  function go(note, back) {
    menu.open = false;
    const options = {noteId: note.id, back};
    const from = menu.querySelector('summary').getBoundingClientRect();
    if (note.start == null) {
      openCard({kind: 'document'}, from, options);
    } else if (note.stale) {
      openCard({kind: 'note', id: note.id}, from, options);
    } else {
      scrollTo(note.start);
      const original = file;
      requestAnimationFrame(() => {
        if (original !== file) return;
        draw();
        openCard({kind: 'span', start: note.start, end: note.end, text: note.text}, from, options);
      });
    }
  }

  function panelItem(note) {
    const item = button('', 'notes-item', () => go(note));
    item.classList.toggle('is-resolved', Boolean(note.resolved));
    if (note.start != null) item.append(element('span', 'notes-item-quote', short(note.text, 80)));
    appendRelatedCodes(item, note);
    const [first] = note.entries;
    const last = note.entries[note.entries.length - 1];
    item.append(element('span', 'notes-item-body', first.body));
    const meta = [first.by, timeAgo(last.ts)];
    if (note.entries.length > 1) meta.push(plural(note.entries.length - 1, 'reply', 'replies'));
    if (note.resolved) meta.push('resolved');
    item.append(element('span', 'notes-item-meta', meta.filter(Boolean).join(' · ')));
    return item;
  }

  function syncStatus() {
    if (recovery.length) return 'A note change needs review. Open Notes to see it.';
    if (syncError) return syncError;
    return pending ? 'Notes saved on this device. Waiting to sync.' : '';
  }

  function renderPanel() {
    panel.replaceChildren();
    if (status === 'loading') {
      panel.append(element('p', 'notes-hint', 'Loading notes…'));
      return;
    }
    if (status !== 'ready') {
      panel.append(element('p', 'notes-hint', 'Could not load notes.'),
        button('Try again', 'notes-retry', () => file && load(file)));
      return;
    }
    if (pending) {
      panel.append(element('p', 'notes-hint', syncError || 'Notes saved on this device. Waiting to sync.'),
        button('Retry sync', 'notes-retry', () => device.retry()));
    }
    for (const item of recovery) {
      const name = file;
      const draft = element('div', 'notes-hint');
      draft.append(element('strong', '', `Could not sync “${item.data.action}”. ${item.error}`));
      if (item.data.text) draft.append(element('blockquote', 'note-quote', item.data.text));
      if (item.data.body) draft.append(element('p', 'note-body', item.data.body));
      draft.append(button('Dismiss', 'notes-retry', async () => {
        try {
          synced(name, await device.dismiss(name, item.key));
        } catch {
          draft.append(' Could not dismiss this change.');
        }
      }));
      panel.append(draft);
    }
    panel.append(button('+ Add document note', 'notes-new', () => {
      menu.open = false;
      openCard({kind: 'document'}, menu.querySelector('summary').getBoundingClientRect(), {compose: true});
    }));
    if (!state.notes.length) {
      panel.append(element('p', 'notes-hint',
        'No notes yet. To add one, select a passage and choose Note, or open a coded passage.'));
      return;
    }
    const sections = [
      ['This document', state.notes.filter(note => note.start == null)],
      ['Passages', state.notes.filter(note => note.start != null && !note.stale)
        .sort((a, b) => a.start - b.start || a.end - b.end)],
      ['Text changed since', state.notes.filter(note => note.stale)]
    ];
    for (const [heading, notes] of sections) {
      if (!notes.length) continue;
      panel.append(element('h3', 'notes-heading', heading));
      notes.forEach(note => panel.append(panelItem(note)));
    }
  }

  function refresh() {
    const open = state.notes.filter(note => !note.resolved).length;
    summaryCount.textContent = status === 'ready' && open ? String(open) : '';
    if (recovery.length) summaryCount.textContent += ' !';
    menu.title = status === 'failed' ? 'Could not load notes' : syncStatus();
    if (menu.open) renderPanel();
    if (!card.hidden) {
      if (!available()) hide();
      else {
        // A sync response can arrive in the middle of writing the next reply.
        const active = card.querySelector('.note-field:focus');
        render();
        if (active) {
          const field = card.querySelector(`.note-field[data-key="${CSS.escape(active.dataset.key)}"]`);
          field?.focus({preventScroll: true});
          field?.setSelectionRange(active.selectionStart, active.selectionEnd);
        }
      }
    }
    redraw();
  }

  // A tab without device storage can also recover after a failed read.
  window.addEventListener('online', () => {
    if (file && status === 'failed') load(file, {keep: true});
  });
  menu.addEventListener('toggle', () => {
    if (menu.open) renderPanel();
  });
  onPress(document, event => {
    if (menu.open && !menu.contains(event.target)) menu.open = false;
    if (!card.hidden && !card.contains(event.target) && !event.target.closest?.('.note-marker')) hide();
  });
  document.addEventListener('keydown', event => {
    if (event.key !== 'Escape') return;
    const focused = document.activeElement;
    if (!card.hidden && (!focused || focused === document.body || card.contains(focused)
        || focused.closest('.note-marker'))) {
      // A form with unsent text closes first, keeping its draft.
      if (replying || editing || (composing && threads().length)) {
        replying = editing = composing = null;
        render();
        card.querySelector('.note-close')?.focus();
      } else {
        hide({restoreFocus: true});
      }
      event.stopPropagation();
    } else if (menu.open) {
      menu.open = false;
      menu.querySelector('summary').focus();
    }
  });
  const relayout = () => {
    cancelAnimationFrame(frame);
    frame = requestAnimationFrame(() => {
      draw();
      position();
    });
  };
  window.addEventListener('resize', relayout);
  main.addEventListener('readingchange', relayout);
  main.addEventListener('scroll', () => requestAnimationFrame(position), {passive: true});
  new ResizeObserver(relayout).observe(textDisplay);

  return {
    load,
    reload: () => file && load(file, {keep: true}),
    synced,
    clear,
    redraw,
    available,
    go,
    hide,
    // Notes on exactly this passage (a stale note's offsets no longer mean it).
    on: (start, end) => state.notes.filter(note => !note.stale && note.start === start && note.end === end),
    open: (span, rect, options) => openCard({kind: 'span', start: span.start, end: span.end,
      text: state.rawText.slice(span.start, span.end)}, rect, options)
  };
}
