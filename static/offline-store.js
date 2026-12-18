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

function requestResult(request) {
  return new Promise((resolve, reject) => {
    request.onsuccess = () => resolve(request.result);
    request.onerror = () => reject(request.error);
  });
}

function openDatabase() {
  if (!database) {
    database = Promise.resolve().then(() => {
      const request = indexedDB.open('code-qda-offline', 1);
      request.onupgradeneeded = () => {
        request.result.createObjectStore('session');
        request.result.createObjectStore('files');
      };
      return requestResult(request);
    }).catch(error => {
      database = undefined;
      throw error;
    });
  }
  return database;
}

async function transact(mode, action) {
  const db = await openDatabase();
  const transaction = db.transaction(['session', 'files'], mode);
  const complete = new Promise((resolve, reject) => {
    transaction.oncomplete = resolve;
    transaction.onabort = () => reject(transaction.error);
  });
  try {
    const value = await action(transaction.objectStore('session'), transaction.objectStore('files'));
    await complete;
    return value;
  } catch (error) {
    await complete.catch(() => {});
    throw error;
  }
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
  await forgetFigures(slug => sameAccount && projects.has(slug));
}

export async function clearOfflineSession() {
  try {
    await transact('readwrite', (session, files) => {
      session.clear();
      files.clear();
    });
  } finally {
    await forgetFigures();
  }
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
  if (other) await forgetFigures();
}

export function hasPendingOfflineEdits() {
  return transact('readonly', async (_session, files) => {
    const records = await requestResult(files.getAll());
    return records.some(record => record.pending || record.recovery);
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
