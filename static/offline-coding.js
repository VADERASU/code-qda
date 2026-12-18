import {createOfflineNotes} from './offline-notes.js';
import {apiUrl, isTransientRequestError, retryRead} from './api.js';
import {
  directSave, figureCache, forgetDirectSave, keepFigure, noteDirectSave, offlineFile, offlineFiles, updateOfflineFile
} from './offline-store.js';

class CodingRequestError extends Error {
  constructor(status) {
    super(`Coding request failed (${status})`);
    this.status = status;
  }
}

async function requestCoding(path, data) {
  if (!data && !navigator.onLine) throw new TypeError('Offline');
  const options = {signal: AbortSignal.timeout(8000)};
  if (data) {
    options.method = 'POST';
    options.headers = {'Content-Type': 'application/json'};
    options.body = JSON.stringify(data);
  }
  const response = await fetch(apiUrl(path), options);
  if (!response.ok) throw new CodingRequestError(response.status);
  return response.json();
}

// Give up on a figure after 30 seconds with nothing arriving, before or
// during the image. Phones pause a page whose screen is locked, which can
// leave its connection hanging; the app tries again when the screen is back.
async function download(url, signal) {
  const quiet = new AbortController();
  const stop = () => quiet.abort();
  let timer;
  const heard = () => {
    clearTimeout(timer);
    timer = setTimeout(stop, 30000);
  };
  signal.addEventListener('abort', stop, {once: true});
  heard();
  try {
    const response = await fetch(url, {signal: quiet.signal});
    if (response.status !== 200) return response;
    const reader = response.body.getReader();
    const parts = [];
    for (;;) {
      heard();
      const {done, value} = await reader.read();
      if (done) break;
      parts.push(value);
    }
    return new Response(new Blob(parts), {headers: response.headers});
  } finally {
    clearTimeout(timer);
    signal.removeEventListener('abort', stop);
  }
}

function recover(record, draft) {
  record.recovery = [...(record.recovery || []), draft];
}

export function createOfflineCoding(owner, project, onChange, handle) {
  const read = name => offlineFile(owner, project, name);
  const list = () => offlineFiles(owner, project);
  const edit = (name, change) => updateOfflineFile(owner, project, name, change);
  const notes = createOfflineNotes({owner, handle, read, edit, sync, onChange});
  const path = name => `/api/codes?name=${encodeURIComponent(name)}`;
  let running;
  let timer;
  let runAgain = false;
  let delay = 1500;

  // Bring a device record up to date with what this device saved straight to
  // the server while its copy was broken (noteDirectSave): drop the drafts
  // that save includes, rather than send them and report a conflict with this
  // device's own save, and, unless the server's copy is at hand, take its codes.
  function catchUp(name, record, adopt) {
    const saved = directSave(owner, project, name);
    if (!saved) return false;
    if (saved.supersedes && record.pending?.latest.version === saved.supersedes) {
      delete record.pending;
      delete record.ack;
    }
    if (adopt && record.snapshot?.textRev === saved.snapshot.textRev) {
      record.snapshot = {...record.snapshot, ...saved.snapshot};
    }
    return true;
  }

  async function openFromDevice(name) {
    let caught = false;
    const record = await edit(name, current => {
      caught = current.snapshot && catchUp(name, current, true);
      return caught ? current : undefined;
    });
    if (!caught) return read(name);
    forgetDirectSave(owner, project, name);
    return record;
  }

  async function open(name) {
    const cached = await read(name).catch(() => undefined);
    let snapshot;
    try {
      snapshot = await retryRead(() => requestCoding(`${path(name)}&text=1`));
    } catch (error) {
      if (isTransientRequestError(error)) {
        const current = await openFromDevice(name).catch(() => undefined);
        if (current?.snapshot) return {record: current, offline: true};
      }
      throw error;
    }
    if (snapshot.owner !== owner) throw new CodingRequestError(403);
    let caught = false;
    const record = await edit(name, current => {
      caught = catchUp(name, current, false);
      if (!current.snapshot || current.snapshot.rev === cached?.snapshot?.rev
          && current.snapshot.textRev === cached?.snapshot?.textRev) {
        if (current.noteVersion !== cached?.noteVersion && current.snapshot?.textRev === snapshot.textRev) {
          snapshot.notes = current.snapshot.notes;
        }
        current.snapshot = snapshot;
        current.noteVersion = crypto.randomUUID();
      }
      return current;
    }).catch(() => null);
    if (record && caught) forgetDirectSave(owner, project, name);
    return {record: record || {name, snapshot}, offline: false, cached: record !== null};
  }

  async function queue(name, base, previousVersion, latest) {
    const state = await edit(name, record => {
      const pending = record.pending;
      if (pending && pending.latest.version !== previousVersion) {
        recover(record, {...base, latest});
        return {recovery: true, collision: true};
      }
      const acknowledged = record.ack?.version === previousVersion ? record.ack : null;
      record.pending = pending
        ? {...pending, latest}
        : {...base, ...acknowledged, latest};
      return {recovery: Boolean(record.recovery)};
    });
    if (!state.collision) sync();
    return state;
  }

  async function send(name) {
    let caught = false;
    const draft = await edit(name, record => {
      caught = catchUp(name, record, true);
      const pending = record.pending;
      if (!pending) return caught ? null : undefined;  // null still saves the record
      pending.attempt ||= pending.latest;
      return pending;
    });
    if (caught) forgetDirectSave(owner, project, name);
    if (draft === null) await onChange(name, {type: 'superseded'});
    if (!draft) return;
    const {attempt, content, rev, textRev, codeTreeBase} = draft;
    let data;
    try {
      data = await requestCoding(path(name), {
        owner, rev, textRev, codeTreeBase, codeTree: attempt.codeTree, annotations: attempt.annotations
      });
    } catch (error) {
      if (error.status !== 409) throw error;
      const record = await edit(name, current => {
        if (current.pending?.attempt?.version !== attempt.version) return;
        recover(current, current.pending);
        delete current.pending;
        delete current.ack;
        return current;
      });
      if (record) await onChange(name, {type: 'conflict', record});
      return;
    }
    if (!data.ok || typeof data.rev !== 'string') throw new Error('Invalid save response');
    const record = await edit(name, current => {
      if (current.pending?.attempt?.version !== attempt.version) return;
      // Keep what only the server knows, such as whether a PDF has figures.
      current.snapshot = {...current.snapshot, owner, version: 2, content, textRev, rev: data.rev,
        annotations: data.annotations, codeTree: data.codeTree, notes: data.notes};
      current.noteVersion = crypto.randomUUID();
      const ack = {version: attempt.version, rev: data.rev, codeTreeBase: attempt.codeTree};
      current.ack = ack;
      if (current.pending.latest.version === attempt.version) {
        delete current.pending;
      } else {
        current.pending = {...current.pending, ...ack, attempt: null};
      }
      return current;
    });
    if (record) await onChange(name, {type: 'saved', record, attempt});
  }

  async function flush() {
    for (const {name, pending, noteQueue} of await list()) {
      if (!pending && !noteQueue?.length) continue;
      let sendingNotes = false;
      try {
        if (pending) await send(name);
        if (noteQueue?.length) {
          sendingNotes = true;
          await notes.send(name);
        }
      } catch (error) {
        const retry = isTransientRequestError(error) || error.status === 429;
        const type = sendingNotes ? 'note-error' : retry ? 'waiting' : 'error';
        await onChange(name, {type, error});
        if (retry) return true;
      }
    }
    return false;
  }

  // Download the figures a chapter shows, two at a time, so it reads the same
  // offline. Saved figures are not downloaded again: the service worker
  // refreshes them whenever they are shown online.
  async function saveFigures(name, urls, progress, signal) {
    if (!urls.length && !await caches.has(figureCache(project))) {
      progress({total: 0, done: 0, failed: 0});
      return;
    }
    const cache = await caches.open(figureCache(project));
    const wanted = new Set(urls);
    const saved = new Set();
    for (const request of await cache.keys()) {
      if (wanted.has(request.url)) saved.add(request.url);
      else if (new URL(request.url).searchParams.get('name') === name) await cache.delete(request);
    }
    const queue = urls.filter(url => !saved.has(url));
    const count = {total: urls.length, done: urls.length - queue.length, failed: 0};
    progress({...count});
    async function next() {
      for (let url; !signal.aborted && (url = queue.shift());) {
        try {
          const response = await download(url, signal);
          // Without a figure (204) or its file (404), offline shows what online does.
          if (response.status === 200) await keepFigure(owner, project, url, response);
          else if (!response.ok && response.status !== 404) throw new CodingRequestError(response.status);
          count.done += 1;
        } catch {
          if (signal.aborted) return;
          count.failed += 1;
        }
        progress({...count});
      }
    }
    await Promise.all([next(), next()]);
  }

  function sync(force = false) {
    if (running) {
      runAgain = true;
      return running;
    }
    clearTimeout(timer);
    timer = null;
    if (!force && !navigator.onLine) return;
    const lock = `code-qda-sync:${project}`;
    const run = navigator.locks ? navigator.locks.request(lock, flush) : flush();
    running = run.then(async waiting => {
      if (waiting) {
        timer = setTimeout(sync, delay);
        delay = Math.min(delay * 2, 30000);
      } else {
        delay = 1500;
        // New edits may have arrived after the list was read or during a send.
        const records = await list();
        runAgain ||= records.some(({pending}) => pending && !pending.attempt);
      }
    }).catch(() => {
      // Closing, signing out, or denying storage can invalidate a transaction.
    }).finally(() => {
      running = null;
      if (runAgain && !timer) timer = setTimeout(sync, 0);
      runAgain = false;
    });
    return running;
  }

  const noteSaved = (name, supersedes, snapshot) => noteDirectSave(owner, project, name, supersedes, snapshot);

  return {open, queue, sync, list, read, saveFigures, noteSaved, notes};
}
