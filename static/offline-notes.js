// A file snapshot holds the server's notes. Replay pending actions over it
// for display, so refreshing the snapshot never erases another tab's work.
// Only actions go back to the server, never a replacement list of notes.
import {apiUrl, apiFetch} from './api.js';

const path = name => `/api/notes?name=${encodeURIComponent(name)}`;

export function visibleNotes(record) {
  const notes = structuredClone(record.snapshot.notes || []);
  for (const {data, stamp} of record.noteQueue || []) {
    const {action, id, body, clientId, entryId, start, end, text, codeIds} = data;
    const entry = {id: clientId, body, ...stamp, mine: true};
    if (action === 'add') {
      if (!notes.some(note => note.id === clientId)) {
        notes.push({id: clientId, start: start ?? null, end: end ?? null,
          text: text || '', codeIds: codeIds || [], entries: [entry]});
      }
      continue;
    }
    const note = notes.find(item => item.id === id);
    if (!note) continue;
    if (action === 'reply') {
      if (!note.entries.some(item => item.id === clientId)) note.entries.push(entry);
      delete note.resolved;
    } else if (action === 'resolve') {
      if (data.resolved) note.resolved = stamp;
      else delete note.resolved;
    } else if (action === 'edit') {
      const edited = note.entries.find(item => item.id === entryId);
      if (edited) Object.assign(edited, {body, edited: stamp.ts});
    } else if (action === 'delete') {
      note.entries = note.entries.filter(item => item.id !== entryId);
      if (!note.entries.length) notes.splice(notes.indexOf(note), 1);
    }
  }
  return notes;
}

export function createOfflineNotes({owner, handle, read, edit, sync, onChange}) {
  async function queue(name, data) {
    const key = crypto.randomUUID();
    if (data.action === 'add' || data.action === 'reply') data.clientId = key;
    const stamp = {ts: new Date().toISOString(), by: handle};
    const record = await edit(name, current => {
      if (!current.snapshot) throw new Error('Missing document');
      (current.noteQueue ||= []).push({key, data, stamp});
      return current;
    });
    sync();
    return record;
  }

  async function refresh(name) {
    const before = await read(name);
    const data = await apiFetch(path(name), {signal: AbortSignal.timeout(8000)});
    if (data.owner !== owner || !Array.isArray(data.notes)) throw new Error('Invalid notes response');
    return edit(name, current => {
      if (current.snapshot && current.noteVersion === before.noteVersion
          && current.snapshot.textRev === before.snapshot.textRev) {
        current.snapshot.notes = data.notes;
        current.noteVersion = crypto.randomUUID();
      }
      return current;
    });
  }

  async function dismiss(name, key) {
    return edit(name, current => {
      current.noteRecovery = current.noteRecovery.filter(item => item.key !== key);
      return current;
    });
  }

  // The coding sync lock serializes sends across tabs. Check the head again
  // on acknowledgement for browsers without Web Locks.
  async function send(name) {
    let record = await read(name);
    while (record?.noteQueue?.length) {
      const item = record.noteQueue[0];
      const response = await fetch(apiUrl(path(name)), {
        method: 'POST', headers: {'Content-Type': 'application/json'},
        body: JSON.stringify({...item.data, owner}), signal: AbortSignal.timeout(8000)
      });
      if ([401, 408, 429].includes(response.status) || response.status >= 500) {
        throw Object.assign(new Error('Could not sync notes'), {status: response.status});
      }
      const data = await response.json().catch(() => null);
      if (response.ok && (!data?.ok || data.owner !== owner || !Array.isArray(data.notes))) {
        throw new TypeError('Invalid notes response');
      }
      record = await edit(name, current => {
        if (current.noteQueue?.[0]?.key !== item.key) return;
        current.noteQueue.shift();
        if (Array.isArray(data?.notes)) current.snapshot.notes = data.notes;
        current.noteVersion = item.key;
        // A retried delete whose response was lost is already complete.
        if (!response.ok && !(response.status === 404 && item.data.action === 'delete')) {
          (current.noteRecovery ||= []).push({...item, error: data?.error || 'Note change refused.'});
        }
        return current;
      });
      if (record) await onChange(name, {type: 'notes', record});
    }
  }

  return {queue, refresh, send, dismiss, retry: () => sync(true)};
}
