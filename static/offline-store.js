// Keep project data separate from the public application shell. All file
// transactions check the current account, including writes from older tabs.
let database;

// Figures live in the Cache API, where the service worker can read them
// (offline-worker.js has the same prefix): one cache per project, cleared
// with that project's files.
const figurePrefix = 'qda-figures-';
export const figureCache = project => figurePrefix + project;

async function forgetFigures(keep = () => false) {
  if (!globalThis.caches) return;
  const names = (await caches.keys()).filter(name => name.startsWith(figurePrefix)
    && !keep(name.slice(figurePrefix.length)));
  await Promise.all(names.map(name => caches.delete(name)));
}

// Sign-out sets this mark before clearing the device copy and removes it once
// the copy is gone. While it is set, any use of the copy clears it first, and
// fails if it cannot: a sign-out cut short by a broken database or a page
// that died never leaves the copy readable.
const clearMark = 'code-qda-clear-offline';

function clearMarked() {
  try {
    return localStorage.getItem(clearMark) !== null;
  } catch {
    return false;
  }
}

// A page whose device copy stops working saves straight to the server
// (saveDirectly in app.js). It records each such save here, since the
// database may be what failed: the codes the server now has, and the last
// draft it left on the device, which they include. The device copy catches
// up from this before it is next used, offline too.
const directSavesMark = 'code-qda-direct-saves';
const directKey = (owner, project, name) => JSON.stringify([owner, project, name]);

function directSaves() {
  try {
    return JSON.parse(localStorage.getItem(directSavesMark)) || {};
  } catch {
    return {};
  }
}

function keepDirectSaves(saves) {
  try {
    if (Object.keys(saves).length) localStorage.setItem(directSavesMark, JSON.stringify(saves));
    else localStorage.removeItem(directSavesMark);
    return true;
  } catch {
    return false;
  }
}

export function noteDirectSave(owner, project, name, supersedes, snapshot) {
  const saves = directSaves();
  const key = directKey(owner, project, name);
  saves[key] = {supersedes: supersedes ?? saves[key]?.supersedes ?? null, snapshot};
  if (keepDirectSaves(saves)) return;
  // Too large to keep: never leave an older save to catch up from.
  delete saves[key];
  keepDirectSaves(saves);
}

export function directSave(owner, project, name) {
  return directSaves()[directKey(owner, project, name)];
}

export function forgetDirectSave(owner, project, name) {
  const saves = directSaves();
  delete saves[directKey(owner, project, name)];
  keepDirectSaves(saves);
}

function forgetDirectSaves(keep = () => false) {
  const saves = directSaves();
  for (const key of Object.keys(saves)) {
    const [owner, project] = JSON.parse(key);
    if (!keep(owner, project)) delete saves[key];
  }
  keepDirectSaves(saves);
}

function requestResult(request) {
  return new Promise((resolve, reject) => {
    request.onsuccess = () => resolve(request.result);
    request.onerror = () => reject(request.error);
  });
}

function openDatabase() {
  if (!database) {
    const opening = Promise.resolve().then(() => {
      const request = indexedDB.open('code-qda-offline', 1);
      request.onupgradeneeded = () => {
        request.result.createObjectStore('session');
        request.result.createObjectStore('files');
      };
      return requestResult(request);
    }).then(db => {
      // Never reuse a connection the browser has closed.
      db.onclose = () => {
        if (database === opening) database = undefined;
      };
      return db;
    }).catch(error => {
      if (database === opening) database = undefined;
      throw error;
    });
    database = opening;
  }
  return database;
}

// -> {value} or {error, uncommitted}
async function attempt(db, mode, action) {
  let transaction;
  try {
    transaction = db.transaction(['session', 'files'], mode);
  } catch (error) {
    return {error, uncommitted: true};
  }
  const complete = new Promise((resolve, reject) => {
    transaction.oncomplete = resolve;
    transaction.onabort = () => reject(transaction.error);
  });
  try {
    const value = await action(transaction.objectStore('session'), transaction.objectStore('files'));
    await complete;
    return {value};
  } catch (error) {
    return {error, uncommitted: await complete.then(() => false, () => true)};
  }
}

// Safari can lose its connection to the database while a page is in the
// background ("Connection to Indexed Database server lost"), and keeps
// failing on it. Try once more on a new connection: a transaction that did
// not commit changed nothing.
async function run(mode, action) {
  const opened = openDatabase();
  const db = await opened;
  let result = await attempt(db, mode, action);
  if (result.error && result.uncommitted && ['InvalidStateError', 'UnknownError'].includes(result.error?.name)) {
    if (database === opened) database = undefined;
    try {
      db.close();
    } catch {
      // Already closed.
    }
    result = await attempt(await openDatabase(), mode, action);
  }
  if ('error' in result) throw result.error;
  return result.value;
}

let clearing;

function clearDevice() {
  clearing ||= Promise.allSettled([
    forgetFigures(),
    run('readwrite', (session, files) => {
      session.clear();
      files.clear();
    })
  ]).then(results => {
    const failed = results.find(result => result.status === 'rejected');
    if (failed) throw failed.reason;
    forgetDirectSaves();
    try {
      localStorage.removeItem(clearMark);
    } catch {
      // Storage refused: nothing was marked.
    }
  }).finally(() => {
    clearing = undefined;
  });
  return clearing;
}

async function transact(mode, action) {
  if (clearMarked()) await clearDevice();
  return run(mode, action);
}

export function offlineSession() {
  return transact('readonly', session => requestResult(session.get('active')));
}

export async function rememberSession(me, project) {
  const projects = new Set(me.projects.map(entry => entry.slug));
  const sameAccount = await transact('readwrite', async (session, files) => {
    const previous = await requestResult(session.get('active'));
    if (previous?.email !== me.email) {
      files.clear();
    } else {
      for (const key of await requestResult(files.getAllKeys())) {
        if (!projects.has(key[0])) files.delete(key);
      }
    }
    session.put({...me, lastProject: project || previous?.lastProject}, 'active');
    return previous?.email === me.email;
  });
  forgetDirectSaves((owner, slug) => owner === me.email && projects.has(slug));
  await forgetFigures(slug => sameAccount && projects.has(slug));
}

export async function clearOfflineSession() {
  try {
    localStorage.setItem(clearMark, '1');
  } catch {
    // Without the mark, clear what can be cleared now.
  }
  await clearDevice();
}

export async function clearOfflineForOtherAccount(email) {
  const other = await transact('readwrite', async (session, files) => {
    const active = await requestResult(session.get('active'));
    if (active && active.email !== email) {
      session.clear();
      files.clear();
    }
    return active?.email !== email;
  });
  if (!other) return;
  forgetDirectSaves();
  await forgetFigures();
}

function hasEdits(record) {
  return record.pending || record.recovery || record.noteQueue?.length || record.noteRecovery?.length;
}

// Signing in as someone else deletes this device's copy, including coding
// changes that never reached the server.
export function hasOtherAccountEdits(email) {
  return transact('readonly', async (session, files) => {
    const active = await requestResult(session.get('active'));
    if (!active || active.email === email) return false;
    const records = await requestResult(files.getAll());
    return records.some(hasEdits);
  });
}

export function hasPendingOfflineEdits() {
  return transact('readonly', async (_session, files) => {
    const records = await requestResult(files.getAll());
    return records.some(hasEdits);
  });
}

async function hasProject(owner, project) {
  const me = await offlineSession();
  return me?.email === owner && me.projects.some(entry => entry.slug === project);
}

// Another tab can sign out or switch accounts while a figure downloads.
// Check again after saving it, so a late write cannot outlive the session.
export async function keepFigure(owner, project, url, response) {
  if (!await hasProject(owner, project)) throw new Error('Offline session changed');
  await (await caches.open(figureCache(project))).put(url, response);
  if (!await hasProject(owner, project)) {
    await caches.delete(figureCache(project));
    throw new Error('Offline session changed');
  }
}

function projectTransaction(owner, project, mode, action) {
  return transact(mode, async (session, files) => {
    const me = await requestResult(session.get('active'));
    if (me?.email !== owner || !me.projects.some(entry => entry.slug === project)) {
      throw new Error('Offline session changed');
    }
    return action(files);
  });
}

export function offlineFiles(owner, project) {
  const keys = IDBKeyRange.bound([project], [project, []]);
  return projectTransaction(owner, project, 'readonly', files => requestResult(files.getAll(keys)));
}

export function offlineFile(owner, project, name) {
  return projectTransaction(owner, project, 'readonly', files => requestResult(files.get([project, name])));
}

export function updateOfflineFile(owner, project, name, edit) {
  const key = [project, name];
  return projectTransaction(owner, project, 'readwrite', async files => {
    const record = await requestResult(files.get(key)) || {name};
    const result = edit(record);
    if (result !== undefined) files.put(record, key);
    return result;
  });
}
