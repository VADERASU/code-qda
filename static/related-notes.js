// Search a single code's passage notes. For the open file use the same
// snapshot as the reader, including changes still queued on this device.
import {apiRead} from './api.js';
import {appendRelatedCodes, codeChip} from './notes.js';
import {closeSidebarDrawer} from './sidebar-drawer.js';
import {state} from './state.js';

const PAGE_SIZE = 50;

function currentResults(codeId) {
  const spans = new Set(state.annotations
    .filter(a => a.codeId === codeId && !a.stale)
    .map(a => `${a.start}:${a.end}`));
  const results = [];
  for (const note of state.notes) {
    if (note.start == null) continue;
    const coded = !note.stale && spans.has(`${note.start}:${note.end}`);
    if (coded || note.codeIds.includes(codeId)) results.push({file: state.currentFile, note, coded});
  }
  return results;
}

function line(className, text) {
  const span = document.createElement('span');
  span.className = className;
  span.textContent = text;
  return span;
}

function excerpt(text, query, length) {
  const flat = text.replace(/\s+/g, ' ').trim();
  const start = Math.max(0, flat.toLowerCase().indexOf(query) - 35);
  return (start ? '…' : '') + flat.slice(start, start + length) + (flat.length > start + length ? '…' : '');
}

function resultButton({file, note}, entry, query) {
  const item = document.createElement('button');
  item.type = 'button';
  item.className = 'notes-item';
  item.classList.toggle('is-resolved', Boolean(note.resolved));
  const date = new Date(entry.ts);
  const meta = [entry !== note.entries[0] && 'Reply', entry.by,
    Number.isFinite(date.getTime()) && date.toLocaleDateString(),
    note.resolved ? 'Resolved' : 'Open', note.stale && 'Text changed'];
  item.append(line('related-file', file), line('notes-item-quote', excerpt(note.text, query, 140)));
  appendRelatedCodes(item, note);
  item.append(line('notes-item-body', excerpt(entry.body, query, 240)),
    line('notes-item-meta', meta.filter(Boolean).join(' · ')));
  return item;
}

export function createRelatedNotes({notes, openFile, offline}) {
  const dialog = document.getElementById('related-notes');
  const code = document.getElementById('related-code');
  const scope = document.getElementById('related-scope');
  const mode = document.getElementById('related-mode');
  const status = document.getElementById('related-status');
  const search = document.getElementById('related-search');
  const summary = document.getElementById('related-summary');
  const list = document.getElementById('related-list');
  let codeId, project, loading, failed, opening;
  let generation = 0;
  let limit = PAGE_SIZE;

  function render() {
    list.replaceChildren();
    const entire = scope.value === 'project';
    if (entire && loading) {
      summary.textContent = 'Searching the project…';
      return;
    }
    if (entire && failed) {
      summary.textContent = 'Could not load project notes. Check your connection. ';
      const retry = document.createElement('button');
      retry.textContent = 'Try again';
      retry.onclick = loadProject;
      summary.append(retry);
      return;
    }
    const rows = entire ? project.filter(row => row.file !== state.currentFile) : [];
    rows.push(...currentResults(codeId));
    rows.sort((a, b) => a.file.localeCompare(b.file) || a.note.start - b.note.start);
    const query = search.value.trim().toLowerCase();
    const matches = text => text?.toLowerCase().includes(query);
    const items = [];
    let count = 0;
    for (const row of rows) {
      const {file, note, coded} = row;
      if (mode.value === 'linked' ? !note.codeIds.includes(codeId) : !coded) continue;
      if (status.value !== 'all' && Boolean(note.resolved) !== (status.value === 'resolved')) continue;
      const hit = note.entries.find(e => matches(e.body) || matches(e.by));
      if (!hit && !matches(file) && !matches(note.text)) continue;
      if (++count > limit) continue;
      const item = resultButton(row, hit || note.entries[0], query);
      item.onclick = () => visit(row);
      items.push(item);
    }
    const total = count === 1 ? '1 note' : `${count} notes`;
    summary.textContent = total + (mode.value === 'linked'
      ? ' · Linked to this code' : ' · Includes general notes on these passages');
    if (!items.length) {
      summary.textContent = query || status.value !== 'all' ? 'No notes match these filters.'
        : mode.value === 'linked' ? 'No notes link to this code. Try “All notes on coded passages”.'
        : 'No notes on passages currently marked with this code.';
    }
    list.append(...items);
    if (count > limit) {
      const more = document.createElement('button');
      more.className = 'related-more';
      more.textContent = 'Show more notes';
      more.onclick = () => {
        const next = limit;
        limit += PAGE_SIZE;
        render();
        list.children[next]?.focus();
      };
      list.append(more);
    }
    list.scrollTop = 0;
  }

  async function loadProject() {
    const request = ++generation;
    loading = true;
    failed = false;
    render();
    try {
      // Pick up other authors' comments in the open file too. The normal
      // reload replays local edits over that snapshot before displaying it.
      const [result] = await Promise.all([
        apiRead(`/api/related-notes?codeId=${encodeURIComponent(codeId)}`),
        notes.reload()
      ]);
      if (request !== generation) return;
      project = result;
    } catch {
      if (request !== generation) return;
      failed = true;
    }
    loading = false;
    if (scope.value === 'project') render();
  }

  async function visit({file, note}) {
    if (opening) return;
    opening = true;
    const request = generation;
    const position = list.scrollTop;
    summary.textContent = 'Opening note…';
    try {
      const reason = await openFile(file);
      if (!dialog.open || request !== generation) return;
      if (reason) {
        summary.textContent = reason;
        return;
      }
      const current = state.notes.find(n => n.id === note.id);
      if (state.currentFile !== file || !notes.available() || !current) {
        summary.textContent = 'This note is no longer available. Reopen the search to refresh it.';
        return;
      }
      dialog.close();
      closeSidebarDrawer();
      notes.go(current, () => show(position));
    } catch {
      summary.textContent = 'Could not open this document. Check your connection and try again.';
    } finally {
      opening = false;
    }
  }

  async function show(position = 0) {
    code.replaceChildren(codeChip(codeId));
    scope.querySelector('[value="current"]').disabled = !state.currentFile;
    dialog.showModal();
    if (scope.value === 'project') await loadProject();
    else render();
    list.scrollTop = position;
  }

  function filter() {
    limit = PAGE_SIZE;
    if (scope.value === 'project' && !project && !loading) loadProject();
    else render();
  }
  scope.onchange = mode.onchange = status.onchange = search.oninput = filter;
  dialog.onclose = () => {
    if (dialog.open) return;
    ++generation;
    loading = false;
    project = null;
    list.replaceChildren();
  };
  return id => {
    limit = PAGE_SIZE;
    codeId = id;
    scope.value = state.currentFile && offline() ? 'current' : 'project';
    mode.value = 'linked';
    status.value = 'all';
    search.value = '';
    show();
  };
}
