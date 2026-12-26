import {BASE, apiFetch, apiPost, apiRead, isTransientRequestError, requestSession, toSignIn} from './api.js';
import {renderPassages} from './passages.js';
import {initReading} from './reading.js';
import {focusBarControl} from './file-actions.js';
import {initKeepPlace} from './keep-place.js';
import {initSession} from './session.js';
import {createOfflineCoding} from './offline-coding.js';
import {offlineSession, rememberSession} from './offline-store.js';
import {initTextEditor} from './text-editor.js';
import {initUpload} from './upload.js';
import {initRecordings, loadRecordings} from './recordings.js';
import {toTop} from './place.js';
import {closeVerify, initVerify, isVerifying, openVerify} from './verify.js';
import {createRelatedNotes} from './related-notes.js';
import {revealInCodebookMap} from './codebook-map.js';
import {closeSidebarDrawer, openSidebarDrawer} from './sidebar-drawer.js';
import {openMergeDialog} from './merge-codes.js';
import {
  compareColors,
  compareNodes,
  state,
  getChildren,
  getCodeById,
  getCodePathLabel,
  getCodesUnder,
  getEffectiveColor,
  getOverviewChildren,
  getOverviewEffectiveColor,
  hashColor,
  nextOrder,
  nextOverviewOrder,
  normalizeCodesData,
  overviewIsDescendant,
  sanitizeCodeTree,
  uid
} from './state.js';
import {
  bindUiEvents,
  cancelAnnotationResize,
  characterTop,
  clearNotes,
  clearOverview,
  figureSources,
  getCodeInputValue,
  getCodeScopeId,
  getNewCodeColor,
  hideColorPicker,
  hidePopover,
  loadNotes,
  notes,
  notesSynced,
  markOffsets,
  openColorPicker,
  readingOffset,
  refreshCodebookMap,
  reloadNotes,
  renderFiles,
  renderSidebar,
  renderText,
  revealInCodes,
  focusCodeRename,
  scrollToOffset,
  shouldApplyColorInBulk,
  showMainContent,
  showOverviewLoading,
  showSaveStatus
} from './render.js';

const sidebarHandlers = {
  onDeleteAnnotation: deleteCode,
  onDeleteCodeNode: deleteCodeNode,
  onMergeCode: openMergeCode,
  onCodeMemo: openCodeMemo,
  onRelatedNotes: createRelatedNotes({
    notes,
    offline: () => disconnected || !navigator.onLine,
    async openFile(name) {
      if (editor.inline) return 'Finish editing before opening a note.';
      if (name !== state.currentFile || isVerifying()) await loadFile(name, {resume: false});
      if (isVerifying()) return 'Finish verification before opening a note.';
    }
  }),
  onToggleOverview: showOverviewInstances,
  onOpenColorPicker: openColorPickerForCode,
  onReparentCode: reparentCode,
  onReparentOverviewCode: reparentOverviewCode,
  onReorderOverviewCode: (id, index, parentId) => moveCodeToGap(id, index, parentId, true),
  onStartRenameCode: startRenameCode,
  onCommitRenameCode: commitRenameCode,
  onCancelRenameCode: cancelRenameCode,
  onReorderCode: moveCodeToGap,
  onAddChildCode: addEmptyCode,
  onShowUsedCodes: showUsedCodes
};

// Files that have a .tx.json, so the audio-linked verification view is
// available for them.
const transcriptFiles = new Set();
const availableFiles = new Set();
let listedFiles = [];
let fileLoad = 0;
let offlineCoding;
let loadedCoding;
// The open chapter's figures being saved for offline reading.
let figureSave = null;
let shellReady = false;
let disconnected = false;
let loadingFile = false;

const fileBar = document.getElementById('file-bar');
const fileBarName = document.getElementById('file-bar-name');
const offlineStatus = document.getElementById('offline-status');
const retryCoding = document.getElementById('retry-coding');
const downloadDraft = document.getElementById('download-coding-draft');
let currentTextRev;
const editText = document.getElementById('edit-text-btn');
const cleanOcr = document.getElementById('clean-ocr-btn');
const verifyButton = document.getElementById('verify-btn');
const textDisplay = document.getElementById('text-display');
const verifyView = document.getElementById('verify-view');
const openStatus = document.getElementById('open-status');
const retryOpen = document.getElementById('retry-open');
const retryProject = document.getElementById('retry-project');
initReading();
initKeepPlace();

// The .md span the verification view left off on, waiting for the coding view
// to be rendered again so it can be scrolled to and marked.
let placeToRestore = null;

initVerify(verifyView, async (dirty, span) => {
  const reviewedFile = state.currentFile;
  textDisplay.hidden = false;
  fileBar.hidden = !state.currentFile;
  placeToRestore = span;
  // A correction rewrites the .md, so the coding view is reloaded rather than
  // left showing offsets that no longer describe the file. loadFile restores
  // the place itself, once the new text is on the page.
  if (dirty && state.currentFile) {
    await loadFile(state.currentFile);
    loadFiles().catch(() => {});
  } else {
    restorePlace();
  }
  if (state.currentFile === reviewedFile && !verifyButton.disabled && !verifyButton.hidden && !isVerifying()) {
    focusBarControl(verifyButton);
  }
});

function restorePlace() {
  if (placeToRestore) {
    const [start, end] = placeToRestore;
    placeToRestore = null;
    scrollToOffset(start);
    markOffsets(start, end);
  }
}

function resumeCoding() {
  // Coding works down the transcript, so pick up at the coded passage that
  // starts farthest down: everything below it is what is left to do. Only
  // rendered ones count, since stale or invalid ranges may have been skipped.
  const annotation = state.annotations
    .slice()
    .sort((a, b) => b.start - a.start || b.end - a.end)
    .find(entry => textDisplay.querySelector(`.coded[data-ids~="${CSS.escape(entry.id)}"]`));
  if (annotation) {
    scrollToOffset(annotation.start);
    markOffsets(annotation.start, annotation.end);
  } else {
    toTop();
  }
}

verifyButton.onclick = async () => {
  if (!state.currentFile || verifyButton.disabled || isVerifying()) {
    return;
  }
  cancelAnnotationResize();
  // Read the place before hiding the text: a hidden element has no boxes.
  const at = readingOffset();
  textDisplay.hidden = true;
  fileBar.hidden = true;
  await openVerify(state.currentFile, at);
};

bindUiEvents({
  onApplyCode: applyCode,
  onDeleteAnnotation: deleteCode,
  onMoveAnnotation: moveAnnotation,
  onResizePassage: resizePassage,
  onPruneEmptyCodes: pruneEmptyCodes,
  onAddEmptyCode: () => addEmptyCode(),
  onToggleAllCodes: expand => {
    const tree = state.currentFile === null ? state.overviewCodeTree : state.codeTree;
    tree.forEach(node => {
      if (expand) state.collapsed.delete(node.id);
      else if (node.parentId !== null) state.collapsed.add(node.parentId);
    });
    // Search temporarily expands matches, so clear it to show the collapsed tree.
    document.getElementById('code-search').value = '';
    renderSidebar(sidebarHandlers);
    document.getElementById('codes-panel').scrollTop = 0;
  },
  onSearchCodes: () => renderSidebar(sidebarHandlers),
  onLocateCoding: locateCoding,
  onShowUsedCodes: showUsedCodes
});

// Reveal and briefly highlight a coding's code in the sidebar. Called when a
// code is chosen on the card of a coded passage.
function locateCoding(annotationId) {
  const annotation = state.annotations.find(a => a.id === annotationId);
  if (!annotation) {
    return;
  }
  document.getElementById('code-search').value = '';
  // On a phone the codebook is tucked away; this is an explicit request for it.
  openSidebarDrawer();
  let node = getCodeById(getCodeById(annotation.codeId)?.parentId);
  while (node) {
    state.collapsed.delete(node.id);
    node = getCodeById(node.parentId);
  }
  renderSidebar(sidebarHandlers);
  const label = document.querySelector(`.code-group[data-code-id="${CSS.escape(annotation.codeId)}"] > .code-label`);
  if (label) {
    revealInCodes(label, true);
    label.classList.add('code-flash');
    setTimeout(() => label.classList.remove('code-flash'), 1500);
  }
}

const USED_CODES_KEY = 'code-qda.used-codes-only';
try { state.usedCodesOnly = localStorage.getItem(USED_CODES_KEY) === '1'; }
catch { /* Every code is shown by default. */ }

function showUsedCodes(only) {
  state.usedCodesOnly = only;
  try { localStorage.setItem(USED_CODES_KEY, only ? '1' : '0'); }
  catch { /* The button still works without persistent storage. */ }
  renderSidebar(sidebarHandlers);
}

function noteTranscripts(files) {
  transcriptFiles.clear();
  availableFiles.clear();
  for (const file of files) {
    availableFiles.add(typeof file === 'string' ? file : file.name);
    if (file && typeof file === 'object' && file.tx) {
      transcriptFiles.add(file.name);
    }
  }
  return files;
}

async function loadFiles() {
  listedFiles = noteTranscripts(await projectFiles());
  displayFiles();
}

async function importPdf(name, button) {
  const status = document.getElementById('upload-status');
  button.disabled = true;
  status.hidden = false;
  status.classList.remove('error');
  status.textContent = `Extracting text from ${name}…`;
  try {
    const response = await apiPost('/api/import-pdf?name=' + encodeURIComponent(name));
    const result = await response.json();
    if (!response.ok) {
      status.textContent = result.error;
      status.classList.add('error');
      return;
    }
    status.textContent = `Imported ${name}.`;
    await loadFiles();
    await loadFile(result.name);
  } catch {
    status.textContent = `Could not open ${name}. Refresh and try again.`;
    status.classList.add('error');
  } finally {
    button.disabled = false;
  }
}

function displayFiles() {
  renderFiles(listedFiles, name => loadFile(name).catch(reportLoadError), importPdf);
  verifyButton.hidden = !transcriptFiles.has(state.currentFile);
  const documentFile = listedFiles.find(file => file.name === state.currentFile);
  editText.hidden = !documentFile || documentFile.tx || disconnected;
  cleanOcr.hidden = editText.hidden || !documentFile?.pdf || Boolean(documentFile.ocrCleaned);
}

async function projectFiles() {
  try {
    if (offlineCoding && !navigator.onLine) throw new TypeError('Offline');
    const files = await apiRead('/api/files');
    if (offlineCoding) setCodingConnection(true);
    return files;
  } catch (error) {
    if (!offlineCoding || !isTransientRequestError(error)) throw error;
    const files = (await offlineCoding.list()).filter(record => record.snapshot).map(record => ({name: record.name}));
    if (!files.length && navigator.onLine) throw error;
    setCodingConnection(false);
    return files;
  }
}

function reportLoadError(error) {
  if (error.status === 401) {
    toSignIn();
    return;
  }
  showSaveStatus(disconnected ? 'This transcript is unavailable offline' : 'could not load transcript', true, true);
}

// The first sight of the codebook shows only its categories, so a large one
// does not open as a wall of codes. Later loads keep the reader's own folding;
// codes added since arrive open.
let codesFolded = false;

function foldCodesOnce(tree) {
  if (codesFolded || tree.length === 0) return;
  codesFolded = true;
  tree.forEach(node => {
    if (node.parentId !== null) state.collapsed.add(node.parentId);
  });
}

async function loadOverview() {
  if (disconnected) return;
  const overviewData = await apiRead('/api/codes-overview');
  const rawCodes = Array.isArray(overviewData?.codes) ? overviewData.codes : [];
  state.overviewCountsById = new Map(
    rawCodes.filter(code => code.id && Number.isFinite(code.count)).map(code => [code.id, code.count])
  );
  state.overviewCodeTree = sanitizeCodeTree(
    Array.isArray(overviewData?.codeTree) ? overviewData.codeTree : []
  );
  state.overviewById = new Map(state.overviewCodeTree.map(node => [node.id, node]));
  state.overviewLoaded = true;
  state.overviewFailed = false;
  foldCodesOnce(state.overviewCodeTree);
  if (!state.currentFile || !state.renamingCodeId) {
    renderSidebar(sidebarHandlers);
  }
}

async function loadFile(name, {resume = true, updateUrl = true, afterEdit = false} = {}) {
  if (editor.inline && !afterEdit) return;
  cancelAnnotationResize();
  closeSidebarDrawer();
  const requestedName = name;
  // Keep existing bookmarks usable after removing the audio-preparation suffix.
  if (!availableFiles.has(name) && name.endsWith('.16k.md')) {
    const canonicalName = name.slice(0, -'.16k.md'.length) + '.md';
    if (availableFiles.has(canonicalName)) name = canonicalName;
  }
  const request = ++fileLoad;
  const previous = state.currentFile;
  await loadedCoding?.writes;
  if (request !== fileLoad) return;
  // Stop playback and invalidate pending verification requests immediately.
  // This navigation owns the next render; an exit callback would reload again.
  if (!closeVerify({keepPlace: false, notify: false, discardDraft: !updateUrl})) return;
  loadingFile = true;
  verifyButton.disabled = true;
  let fileData, codesData, offline;
  try {
    if (offlineCoding) {
      offline = await offlineCoding.open(name);
      const {snapshot, pending} = offline.record;
      fileData = {content: pending?.content ?? snapshot.content};
      codesData = pending ? {...snapshot, rev: pending.rev,
        codeTree: pending.latest.codeTree, annotations: pending.latest.annotations} : snapshot;
    } else {
      codesData = await apiRead(`/api/codes?name=${encodeURIComponent(name)}&text=1`);
      fileData = codesData;
    }
  } catch (error) {
    if (request !== fileLoad) return;
    loadingFile = false;
    refreshOfflineControls();
    throw error;
  }
  if (request !== fileLoad) return;

  loadingFile = false;
  stopSavingFigures();
  if (state.currentOverviewCode && passagePane && updateUrl) {
    history.replaceState({codeId: state.currentOverviewCode, view: passagePane.view,
      scroll: document.getElementById('main').scrollTop}, '');
  }
  passagePane = null;
  state.currentFile = name;
  // A bookmarked chapter can open before the sidebar file list arrives.
  state.currentFileHasPdf = Boolean(codesData.pdf);
  state.currentOverviewCode = null;
  state.rawText = fileData.content;
  currentTextRev = offline?.record.pending?.textRev ?? codesData.textRev;
  if (typeof codesData?.rev === 'string') codeRevs.set(name, codesData.rev);
  codeLoads.set(name, (codeLoads.get(name) || 0) + 1);
  const normalized = normalizeCodesData(codesData);
  state.annotations = normalized.annotations;
  state.codeTree = normalized.codeTree;
  syncedCodeTree = offline?.record.pending?.codeTreeBase ?? structuredClone(normalized.codeTree);
  treeLoads += 1;
  state.collapsed = new Set([...state.collapsed].filter(codeId => getCodeById(codeId)));
  foldCodesOnce(state.codeTree);

  loadedCoding = offline && {
    name,
    cached: offline.cached !== false,
    version: offline.record.pending?.latest.version ?? null,
    latest: offline.record.pending?.latest.version,
    textRev: offline.record.pending?.textRev ?? offline.record.snapshot.textRev,
    recovery: Boolean(offline.record.recovery)
  };
  if (offline) setCodingConnection(!offline.offline);
  displayFiles();
  showMainContent();
  textDisplay.hidden = editor.inline;
  fileBar.hidden = false;
  fileBarName.textContent = name;
  refreshOfflineControls();
  retryCoding.hidden = !offline?.record.pending;
  if (offline?.record.pending) showSaveStatus('Saved on this device · waiting to sync', false, true);
  else if (loadedCoding?.recovery) showSaveStatus('A coding draft needs review', true, true);
  else showSaveStatus('');
  renderText();
  loadNotes(name, {snapshot: codesData.notes, record: offline?.record,
    store: loadedCoding?.cached ? offlineCoding.notes : null});
  if (loadedCoding?.cached) saveFigures(name, figureSources(), {start: !offline.offline});
  renderSidebar(sidebarHandlers);
  if (updateUrl || requestedName !== name) {
    const url = new URL(window.location.href);
    if (url.searchParams.get('file') !== name) {
      url.searchParams.set('file', name);
      if (requestedName !== name) window.history.replaceState(null, '', url);
      else window.history.pushState(null, '', url);
    }
  }
  if (editor.inline) return; // The editor restores the visible line when it closes.
  if (name === previous && placeToRestore) {
    restorePlace();     // same transcript: the verification view's place
  } else {
    placeToRestore = null;
    if (resume) resumeCoding();
    else toTop();
  }
}

async function restoreFromUrl() {
  if (!editor.canNavigate()) {
    const url = new URL(window.location.href);
    url.searchParams.set('file', state.currentFile);
    window.history.pushState(null, '', url);
    return;
  }
  const name = new URL(window.location.href).searchParams.get('file');
  if (name) {
    const request = fileLoad + 1;
    setOpenStatus('Loading transcript…');
    try {
      await loadFile(name, {updateUrl: false});
    } catch (error) {
      // A newer selection may have completed while this request failed.
      if (request !== fileLoad) return;
      if (error.status === 401) return reportLoadError(error);
      closeTranscript();
      const message = error.status === 404 ? 'Transcript not found.'
        : disconnected ? 'This transcript is unavailable offline.' : 'Could not open the transcript.';
      setOpenStatus(message, restoreFromUrl);
    }
  } else {
    closeTranscript();
    const generation = fileLoad;
    const saved = history.state;
    setOpenStatus(noTranscriptStatus());
    await refreshProject();
    if (generation === fileLoad && !state.currentOverviewCode && saved?.view
        && state.overviewById.has(saved.codeId)) {
      await showOverviewInstances(saved.codeId, saved);
    }
  }
}

// With no transcript open the codebook map fills the main pane, and needs no
// caption. Offline, before the codebook has ever loaded, there is no map.
function noTranscriptStatus() {
  return disconnected && !state.overviewLoaded ? 'No transcript open' : '';
}

function setOpenStatus(message, retry) {
  openStatus.textContent = message;
  retryOpen.hidden = !retry;
  retryOpen.onclick = retry || null;
  refreshCodebookMap();
}

function closeTranscript() {
  cancelAnnotationResize();
  ++fileLoad; // Ignore any transcript request still in flight.
  closeVerify({keepPlace: false, notify: false, discardDraft: true});
  placeToRestore = null;
  state.currentFile = null;
  passagePane = null;
  state.currentOverviewCode = null;
  state.renamingCodeId = null;
  state.rawText = '';
  state.annotations = [];
  state.codeTree = [];
  clearNotes();
  loadingFile = false;
  loadedCoding = null;
  stopSavingFigures();
  retryCoding.hidden = true;
  refreshOfflineControls();
  showSaveStatus('');
  textDisplay.hidden = false;
  fileBar.hidden = true;
  displayFiles();
  clearOverview();
  renderSidebar(sidebarHandlers);
  toTop();
}

async function refreshProject(files = loadFiles()) {
  retryProject.hidden = true;
  const overview = disconnected ? files.then(loadOverview) : loadOverview();
  const results = await Promise.allSettled([files, overview]);
  retryProject.hidden = results.every(result => result.status === 'fulfilled');
  if (results[1].status === 'rejected' && !state.overviewLoaded) {
    state.overviewFailed = true;
    refreshCodebookMap();
  }
}

retryProject.onclick = () => refreshProject();

// Others code the same project. Coming back to this tab is when their
// progress is worth catching up on, the way a pull would.
document.addEventListener('visibilitychange', () => {
  if (document.visibilityState === 'visible') {
    loadFiles().catch(() => {});
    if (!disconnected) loadRecordings();
    offlineCoding?.sync();
    resumeSavingFigures();
  }
});

window.addEventListener('offline', () => {
  if (!offlineCoding) return;
  setCodingConnection(false);
  loadFiles().catch(() => {});
});
window.addEventListener('online', () => {
  if (!state.currentFile && !retryOpen.hidden) retryOpen.click();
  if (!offlineCoding) return;
  refreshProject();
  offlineCoding.sync();
});

async function onOverviewInstanceClick(instance, note) {
  state.navigating = true;
  try {
    await loadFile(instance.file, {resume: false});
  } catch (error) {
    state.navigating = false;
    reportLoadError(error);
    return;
  }
  if (state.currentFile !== instance.file || instance.stale) {
    state.navigating = false;
    return;
  }
  if (note) {
    state.navigating = false;
    const current = state.notes.find(n => n.id === note.id);
    if (current) notes.go(current, () => history.back());
    else showSaveStatus('This note is no longer available.', true);
    return;
  }
  const element = document.querySelector(`.coded[data-ids~="${CSS.escape(String(instance.matches[0].id))}"]`);
  if (element) {
    element.scrollIntoView({behavior: 'smooth', block: 'center'});
    const previousOutline = element.style.outline;
    element.style.outline = '2px solid #1a73e8';
    element.style.outlineOffset = '2px';
    setTimeout(() => {
      element.style.outline = previousOutline;
      element.style.outlineOffset = '';
      state.navigating = false;
    }, 1500);
  } else {
    state.navigating = false;
  }
}

let passagePane;
let passageRequest = 0;

async function recodePassage(file, annotation, target) {
  const codeId = state.currentOverviewCode;
  const local = await offlineCoding?.read(file);
  if (local?.pending || local?.noteQueue?.length) {
    throw new Error('Sync pending edits in this document before recoding.');
  }
  const response = await apiPost('/api/recode?name=' + encodeURIComponent(file), {annotation, target});
  if (!response.ok) {
    const data = await response.json().catch(() => ({}));
    throw new Error(data.error || 'Could not move this coding.');
  }
  await loadOverview().catch(() => {});
  if (state.currentOverviewCode === codeId) await renderOverviewInstancesFor(codeId);
  showSaveStatus('Coding moved');
}

async function renderOverviewInstancesFor(codeId, saved) {
  const request = ++passageRequest;
  const back = () => showOverviewInstances(codeId);
  let passages;
  try {
    passages = await apiRead('/api/instances?passages=1&codeId=' + encodeURIComponent(codeId));
  } catch {
    if (request !== passageRequest || state.currentOverviewCode !== codeId) return;
    const message = document.createElement('div');
    message.className = 'instance-list';
    message.textContent = 'Could not load passages. ';
    const retry = document.createElement('button');
    retry.textContent = 'Try again';
    retry.onclick = () => renderOverviewInstancesFor(codeId, saved);
    const close = document.createElement('button');
    close.textContent = 'Back to codebook';
    close.onclick = back;
    message.append(retry, close);
    textDisplay.replaceChildren(message);
    return;
  }
  if (request !== passageRequest || state.currentOverviewCode !== codeId) return;
  const main = document.getElementById('main');
  const scroll = saved?.scroll ?? main.scrollTop;
  passagePane = renderPassages(textDisplay, codeId, passages, {
    open: onOverviewInstanceClick, memo: openCodeMemo, recode: recodePassage, back
  }, saved?.view || passagePane?.view);
  main.scrollTop = scroll;
}

async function showOverviewInstances(codeId, saved) {
  closeSidebarDrawer();
  passagePane = null;
  if (history.state?.view) history.replaceState(null, '');
  if (state.currentOverviewCode === codeId) {
    state.currentOverviewCode = null;
    revealInCodebookMap(codeId);
    clearOverview();
    renderSidebar(sidebarHandlers);
    return;
  }

  state.currentOverviewCode = codeId;
  renderSidebar(sidebarHandlers);
  showOverviewLoading();
  toTop();
  await renderOverviewInstancesFor(codeId, saved);
}

function openColorPickerForCode(codeId, anchorElement) {
  openColorPicker(codeId, anchorElement, applyColorFromPicker);
}

function applyColorFromPicker(color) {
  const overview = state.currentFile === null;
  const tree = overview ? state.overviewCodeTree : state.codeTree;
  const effectiveColor = overview ? getOverviewEffectiveColor : getEffectiveColor;
  const roots = overview ? getOverviewChildren(null) : getChildren(null);
  const current = effectiveColor(state.pickerTarget);
  const bulk = shouldApplyColorInBulk();
  const moved = roots.filter(node => effectiveColor(node.id) !== color
    && (bulk ? effectiveColor(node.id) === current : node.id === state.pickerTarget));

  hideColorPicker();
  state.pickerTarget = null;
  if (!moved.length) return;

  const movedIds = new Set(moved.map(node => node.id));
  const remaining = roots.filter(node => !movedIds.has(node.id));
  const lastMatch = remaining.findLastIndex(node => effectiveColor(node.id) === color);
  // Join the end of the destination group in its current displayed order.
  // If this color is new, use its normal palette position. Other roots keep
  // their relative positions, including any manual placements across colors.
  let index = lastMatch + 1;
  if (lastMatch < 0) {
    index = remaining.findIndex(node => compareColors(effectiveColor(node.id), color) > 0);
    if (index < 0) index = remaining.length;
  }
  const reordered = [...remaining.slice(0, index), ...moved, ...remaining.slice(index)];
  const orders = new Map(reordered.map((node, order) => [node.id, order]));
  const newTree = tree.map(node => orders.has(node.id)
    ? {...node, order: orders.get(node.id), ...(movedIds.has(node.id) ? {color} : {})}
    : node);
  saveCodeEdits(newTree);
}

function saveCodeEdits(newTree) {
  if (state.currentFile === null) {
    saveOverviewTree(newTree);
    return;
  }
  state.codeTree = newTree;
  renderText();
  renderSidebar(sidebarHandlers);
  saveCodes();
}

function reparentCode(codeId, newParentId) {
  const node = getCodeById(codeId);
  if (!node) {
    return;
  }
  if (newParentId === node.id) {
    return;
  }
  if (newParentId && isDescendant(newParentId, codeId)) {
    return;
  }
  if (node.parentId === newParentId) {
    return;
  }

  const currentColor = getEffectiveColor(codeId);
  state.codeTree = state.codeTree.map(entry => {
    if (entry.id !== codeId) {
      return entry;
    }
    return {
      ...entry,
      parentId: newParentId,
      color: newParentId === null ? currentColor : undefined,
      order: nextOrder(newParentId)
    };
  });

  renderText();
  renderSidebar(sidebarHandlers);
  saveCodes();
}

function reparentOverviewCode(codeId, newParentId) {
  const node = state.overviewById.get(codeId);
  if (!node) {
    return;
  }
  const targetParent = newParentId || null;
  if (targetParent === node.id || (node.parentId || null) === targetParent) {
    return;
  }
  if (targetParent && overviewIsDescendant(targetParent, codeId)) {
    return;
  }

  // Promoting to top level keeps the current (inherited) color; nesting drops it.
  const currentColor = getOverviewEffectiveColor(codeId);
  const newTree = state.overviewCodeTree.map(entry => {
    if (entry.id !== codeId) {
      return entry;
    }
    const updated = {...entry, parentId: targetParent, order: nextOverviewOrder(targetParent)};
    if (targetParent === null) {
      updated.color = currentColor;
    } else {
      delete updated.color;
    }
    return updated;
  });

  saveOverviewTree(newTree);
}

async function saveOverviewTree(newTree) {
  try {
    const response = await apiPost('/api/save-codes',
      {codeTree: newTree, codeTreeBase: state.overviewCodeTree});
    const data = await response.json();
    if (!response.ok || !data.ok) {
      throw new Error(data.error || 'save failed');
    }
    showSaveStatus('saved');
    await loadOverview();
    // Keep the open instances pane in sync with the refreshed tree (its swatch
    // color and which annotations fall under the code can both change).
    if (state.currentOverviewCode) {
      if (state.overviewById.has(state.currentOverviewCode)) {
        await renderOverviewInstancesFor(state.currentOverviewCode);
      } else {
        state.currentOverviewCode = null;
        clearOverview();
      }
    }
  } catch {
    showSaveStatus('save failed', true);
    renderSidebar(sidebarHandlers);
  }
}

function openCodeMemo(node) {
  const dialog = document.getElementById('memo-dialog');
  const field = document.getElementById('memo-field');
  const status = document.getElementById('memo-status');
  const save = document.getElementById('memo-save');
  const clear = document.getElementById('memo-clear');
  const cancel = document.getElementById('memo-cancel');
  const file = state.currentFile;
  document.getElementById('memo-title').textContent = node.name;
  field.value = node.memo || '';
  status.textContent = '';
  clear.hidden = !node.memo;
  clear.onclick = () => {
    field.value = '';
    field.focus();
  };
  cancel.onclick = () => dialog.close();
  dialog.oncancel = event => {
    if (save.disabled) event.preventDefault();
  };
  field.onkeydown = event => {
    if (event.key === 'Enter' && (event.ctrlKey || event.metaKey)) {
      event.preventDefault();
      save.click();
    }
  };
  save.onclick = async () => {
    const memo = field.value.trim();
    if (memo === (node.memo || '')) return dialog.close();
    const tree = file ? state.codeTree : state.overviewCodeTree;
    const current = tree.find(entry => entry.id === node.id);
    if (file !== state.currentFile || !current || current.memo !== node.memo) {
      status.textContent = 'The code changed. Copy your text and reopen the codebook memo.';
      return;
    }
    const updated = {...current, memo};
    if (file && loadedCoding?.cached) {
      saveCodeEdits(tree.map(entry => entry === current ? updated : entry));
      dialog.close();
      return;
    }
    field.disabled = clear.disabled = save.disabled = cancel.disabled = true;
    try {
      // A memo only changes one shared node. Leave transcript edits alone.
      await codeSaveQueue;
      const response = await apiPost('/api/save-codes', {codeTree: [updated], codeTreeBase: [current]});
      const data = await response.json();
      if (!response.ok || !data.ok) {
        status.textContent = data.error || 'Could not save this codebook memo.';
        return;
      }
      state.overviewCodeTree = sanitizeCodeTree(data.codeTree);
      state.overviewById = new Map(state.overviewCodeTree.map(entry => [entry.id, entry]));
      if (file && state.currentFile === file) {
        const update = entry => entry.id === node.id ? {...entry, memo} : entry;
        state.codeTree = state.codeTree.map(update);
        syncedCodeTree = syncedCodeTree.map(update);
      }
      renderSidebar(sidebarHandlers);
      if (!state.currentFile) passagePane?.showMemo();
      dialog.close();
      showSaveStatus('saved');
    } catch {
      status.textContent = 'Could not save this codebook memo. Check your connection and try again.';
    } finally {
      field.disabled = clear.disabled = save.disabled = cancel.disabled = false;
    }
  };
  dialog.showModal();
}

function startRenameCode(codeId) {
  const tree = state.currentFile === null ? state.overviewCodeTree : state.codeTree;
  if (!tree.some(node => node.id === codeId)) {
    return;
  }
  hideColorPicker();
  state.pickerTarget = null;
  state.renamingCodeId = codeId;
  renderSidebar(sidebarHandlers);
  // Within the tap: iOS raises the keyboard for no later focus().
  focusCodeRename();
}

function cancelRenameCode(codeId) {
  if (state.renamingCodeId !== codeId) {
    return;
  }
  state.renamingCodeId = null;
  renderSidebar(sidebarHandlers);
}

function commitRenameCode(codeId, rawName) {
  const tree = state.currentFile === null ? state.overviewCodeTree : state.codeTree;
  const node = tree.find(entry => entry.id === codeId);
  if (!node) {
    return;
  }

  const name = rawName.trim();
  if (!name) {
    showSaveStatus('code name required', true);
    renderSidebar(sidebarHandlers);
    return;
  }

  const duplicateSibling = tree.some(entry => (
    entry.id !== codeId
    && entry.parentId === node.parentId
    && entry.name.toLowerCase() === name.toLowerCase()
  ));

  if (duplicateSibling) {
    showSaveStatus('another code at this level already has that name', true);
    renderSidebar(sidebarHandlers);
    return;
  }

  state.renamingCodeId = null;
  if (name === node.name) {
    renderSidebar(sidebarHandlers);
    return;
  }

  const newTree = tree.map(entry => (
    entry.id === codeId ? {...entry, name} : entry
  ));

  saveCodeEdits(newTree);
}

function isDescendant(nodeId, possibleAncestorId) {
  const seen = new Set();
  let current = getCodeById(nodeId);

  while (current && current.parentId && !seen.has(current.id)) {
    if (current.parentId === possibleAncestorId) {
      return true;
    }
    seen.add(current.id);
    current = getCodeById(current.parentId);
  }

  return false;
}

async function addEmptyCode(parentId = null) {
  const overview = state.currentFile === null;
  const tree = overview ? state.overviewCodeTree : state.codeTree;
  const parent = tree.find(node => node.id === parentId);
  if (parentId !== null && !parent) return;
  const name = prompt(parent ? `New child code under "${parent.name}":` : 'New code name:');
  if (!name || !name.trim()) return;
  const trimmed = name.trim();
  const duplicate = tree.some(n => n.name.toLowerCase() === trimmed.toLowerCase() && n.parentId === parentId);
  if (duplicate) {
    showSaveStatus(parent ? 'A child code with that name already exists here' : 'A top-level code with that name already exists', true);
    return;
  }
  const node = {
    id: uid(),
    name: trimmed,
    parentId,
    order: overview ? nextOverviewOrder(parentId) : nextOrder(parentId)
  };
  if (parentId === null) node.color = hashColor(trimmed);

  function revealNewCode() {
    document.getElementById('code-search').value = '';
    // A new code is not used anywhere yet, so that filter would hide it.
    if (!overview && state.usedCodesOnly) showUsedCodes(false);
    let ancestor = parent;
    while (ancestor) {
      state.collapsed.delete(ancestor.id);
      ancestor = tree.find(entry => entry.id === ancestor.parentId);
    }
    renderSidebar(sidebarHandlers);
    const el = document.querySelector(`.code-group[data-code-id="${node.id}"]`);
    if (el) revealInCodes(el, true);
  }

  if (!overview) {
    state.codeTree = [...state.codeTree, node];
    revealNewCode();
    saveCodes();
  } else {
    try {
      const response = await apiPost('/api/add-code', node);
      const data = await response.json();
      if (!response.ok || !data.ok) throw new Error('save failed');
      await loadOverview();
      revealNewCode();
      showSaveStatus('saved');
    } catch {
      showSaveStatus('save failed', true);
    }
  }
}

// Find-or-create a code from the combobox. When the user picks an existing
// suggestion we get its id directly; otherwise we resolve the typed text,
// supporting "Parent / Child" path notation to find or create nested codes.
// When the popover is open inside a code, the text names codes below it.
function resolveCodeFromInput() {
  const rawName = getCodeInputValue();
  if (!rawName) {
    return null;
  }

  const segments = rawName.split('/').map(s => s.trim()).filter(Boolean);
  if (segments.length === 0) {
    return null;
  }

  const scopeId = getCodeScopeId();
  if (scopeId && !getCodeById(scopeId)) {
    return null;
  }

  // Exact full-path match wins (case-insensitive).
  const prefix = scopeId ? `${getCodePathLabel(scopeId)} / ` : '';
  const fullPath = (prefix + segments.join(' / ')).toLowerCase();
  const exactPath = state.codeTree.find(n => getCodePathLabel(n.id).toLowerCase() === fullPath);
  if (exactPath) {
    return exactPath;
  }

  // A bare name that uniquely matches an existing code reuses it.
  if (segments.length === 1) {
    const candidates = scopeId ? getCodesUnder(scopeId) : state.codeTree;
    const sameName = candidates.filter(n => n.name.toLowerCase() === segments[0].toLowerCase());
    if (sameName.length === 1) {
      return sameName[0];
    }
  }

  // Walk the path, creating any missing levels.
  let parentId = scopeId;
  let node = null;
  for (const segment of segments) {
    node = state.codeTree.find(entry =>
      entry.parentId === parentId && entry.name.toLowerCase() === segment.toLowerCase()
    );
    if (!node) {
      node = {
        id: uid(),
        name: segment,
        parentId,
        order: nextOrder(parentId)
      };
      if (parentId === null) {
        node.color = getNewCodeColor() || hashColor(segment);
      }
      state.codeTree = [...state.codeTree, node];
    }
    parentId = node.id;
  }
  return node;
}

function applyCode(explicitCodeId = null) {
  if (!state.pendingSelection) {
    return;
  }

  const node = explicitCodeId ? getCodeById(explicitCodeId) : resolveCodeFromInput();
  if (!node) {
    return;
  }

  state.annotations.push({
    id: uid(),
    codeId: node.id,
    text: state.pendingSelection.text,
    start: state.pendingSelection.start,
    end: state.pendingSelection.end
  });

  hidePopover();
  state.pendingSelection = null;
  window.getSelection().removeAllRanges();
  renderText();
  // Expand any collapsed ancestors so the code is visible
  let ancestor = node.parentId ? getCodeById(node.parentId) : null;
  while (ancestor) {
    state.collapsed.delete(ancestor.id);
    ancestor = ancestor.parentId ? getCodeById(ancestor.parentId) : null;
  }
  renderSidebar(sidebarHandlers);
  const el = document.querySelector(`.code-group[data-code-id="${node.id}"]`);
  if (el) revealInCodes(el, true);
  saveCodes();
}

function deleteCode(annotationId) {
  const index = state.annotations.findIndex(annotation => annotation.id === annotationId);
  if (index < 0) return null;
  const removed = {...state.annotations[index]};
  const file = state.currentFile;
  const rawText = state.rawText;
  state.annotations = state.annotations.filter(annotation => annotation.id !== annotationId);
  renderText();
  renderSidebar(sidebarHandlers);
  saveCodes();
  // Restore this instance in insertion order, preserving its ID and metadata.
  // Never apply an old undo to a different file or revised transcript.
  return () => {
    if (state.currentFile !== file || state.rawText !== rawText || !getCodeById(removed.codeId)
        || state.annotations.some(annotation => annotation.id === removed.id)) return false;
    state.annotations.splice(Math.min(index, state.annotations.length), 0, removed);
    renderText();
    renderSidebar(sidebarHandlers);
    saveCodes();
    return true;
  };
}

function resizePassage(ids, start, end) {
  const moving = state.annotations.filter(entry => ids.includes(entry.id));
  if (!state.currentFile || !moving.length || !Number.isInteger(start) || !Number.isInteger(end)
      || start < 0 || end > state.rawText.length || start >= end
      || !state.rawText.slice(start, end).trim()
      || moving.every(entry => entry.start === start && entry.end === end)) return;
  const codes = new Set(moving.map(entry => entry.codeId));
  const text = state.rawText.slice(start, end);
  // Landing exactly on a passage that already has one of these codes would
  // apply it twice, so the two codings become one.
  state.annotations = state.annotations
    .filter(entry => ids.includes(entry.id) || entry.stale
      || entry.start !== start || entry.end !== end || !codes.has(entry.codeId))
    .map(entry => ids.includes(entry.id) ? {...entry, start, end, text} : entry);
  renderText();
  renderSidebar(sidebarHandlers);
  saveCodes();
}

function moveCodeToGap(draggedId, targetIndex, parentId, overview = false) {
  const node = overview ? state.overviewById.get(draggedId) : getCodeById(draggedId);
  const descendant = overview ? overviewIsDescendant : isDescendant;
  if (!node || parentId === draggedId || (parentId && descendant(parentId, draggedId))) return;

  const siblings = overview ? getOverviewChildren(parentId) : getChildren(parentId);
  const currentIndex = siblings.findIndex(n => n.id === draggedId);
  if (currentIndex >= 0 && (targetIndex === currentIndex || targetIndex === currentIndex + 1)) return;

  const moved = {...node, parentId};
  if (parentId === null) {
    moved.color = overview ? getOverviewEffectiveColor(draggedId) : getEffectiveColor(draggedId);
  } else {
    delete moved.color;
  }
  const withoutDragged = siblings.filter(n => n.id !== draggedId);
  const insertAt = currentIndex >= 0 && targetIndex > currentIndex ? targetIndex - 1 : targetIndex;
  const reordered = [
    ...withoutDragged.slice(0, insertAt),
    moved,
    ...withoutDragged.slice(insertAt)
  ];
  const orderById = new Map(reordered.map((entry, index) => [entry.id, index]));
  const tree = overview ? state.overviewCodeTree : state.codeTree;
  const newTree = tree.map(entry => {
    if (!orderById.has(entry.id)) return entry;
    return {...(entry.id === draggedId ? moved : entry), order: orderById.get(entry.id), manualOrder: true};
  });
  state.collapsed.delete(parentId);
  if (overview) {
    saveOverviewTree(newTree);
    return;
  }
  state.codeTree = newTree;
  renderText();
  renderSidebar(sidebarHandlers);
  saveCodes();
}

// Move an annotation via the searchable code popover: an existing code is passed
// by id, otherwise the typed text is resolved/created (supports path notation).
function moveAnnotation(annotationId, explicitCodeId) {
  const node = explicitCodeId ? getCodeById(explicitCodeId) : resolveCodeFromInput();
  if (!node) {
    return;
  }
  hidePopover();
  reassignAnnotation(annotationId, node.id);
}

function reassignAnnotation(annotationId, newCodeId) {
  if (!getCodeById(newCodeId)) {
    return;
  }
  state.annotations = state.annotations.map(annotation =>
    annotation.id === annotationId ? {...annotation, codeId: newCodeId} : annotation
  );
  renderText();
  renderSidebar(sidebarHandlers);
  saveCodes();
}

let codeSaveQueue = Promise.resolve();

// The version of each transcript's annotations this tab last loaded or saved.
// Sent with every save; if someone else saved in between, the server refuses
// (409) rather than let this tab's copy replace their work.
const codeRevs = new Map();
// Bumped each time a transcript is (re)loaded. A save snapshotted before a
// reload describes the old state; sending it with the new rev would undo
// whatever the reload brought in, so it is dropped instead.
const codeLoads = new Map();
// The code tree as this tab last synced it with the server. Sent with each
// save as the merge base: a code still identical to its base is not this
// tab's edit, so the server keeps whatever others have done to it since
// (renamed, moved, deleted) instead of reverting it to this tab's old copy.
let syncedCodeTree = null;
let treeLoads = 0;

const editor = initTextEditor(editText, cleanOcr, {
  restore: scrollToOffset,
  async snapshot() {
    cancelAnnotationResize();
    hideColorPicker();
    const name = state.currentFile;
    const generation = fileLoad;
    await codeSaveQueue;
    await loadedCoding?.writes;
    if (loadedCoding?.unsaved || (loadedCoding?.cached && (await offlineCoding.read(name))?.pending)) {
      throw new Error('Wait for your coding changes to sync before editing.');
    }
    if (generation !== fileLoad || !name || loadingFile) return null;
    const offset = readingOffset() ?? 0;
    return {name, content: state.rawText, textRev: currentTextRev, rev: codeRevs.get(name),
      offset, top: characterTop(offset)};
  },
  async saved(name, moved, offset) {
    if (state.currentFile === name) {
      await loadFile(name, {resume: false, updateUrl: false, afterEdit: true});
      if (state.currentFile === name && offset) scrollToOffset(offset);
      showSaveStatus(moved ? `Saved · ${moved} coding positions updated` : 'Text saved');
    }
    await refreshProject();
  }
});

class SaveConflict extends Error {}

// Saving figures needs a connection: a chapter opened from the device starts
// once it is back.
function saveFigures(name, urls, {start = true} = {}) {
  figureSave?.controller.abort();
  const save = {name, urls, controller: new AbortController(), total: urls.length, done: 0, failed: 0};
  figureSave = save;
  refreshOfflineControls();
  if (!start) return;
  if (!globalThis.caches) {
    save.failed = save.total;
    return;
  }
  offlineCoding.saveFigures(name, urls, count => {
    if (figureSave !== save) return;
    Object.assign(save, count);
    refreshOfflineControls();
  }, save.controller.signal).catch(() => {
    // Storage was refused or the account changed in another tab.
    if (figureSave !== save || save.controller.signal.aborted) return;
    save.failed = save.total - save.done;
    refreshOfflineControls();
  });
}

// Try again for the figures not saved yet when the connection returns or the
// screen comes back on: a locked phone pauses the page, which can break the
// download under way. A download still running starts over, skipping the
// figures already saved.
function resumeSavingFigures() {
  if (!disconnected && figureSave && figureSave.done < figureSave.total) {
    saveFigures(figureSave.name, figureSave.urls);
  }
}

function stopSavingFigures() {
  figureSave?.controller.abort();
  figureSave = null;
}

function refreshOfflineControls() {
  const available = Boolean(shellReady && loadedCoding?.cached);
  const figures = figureSave?.name === loadedCoding?.name ? figureSave : null;
  const unsaved = figures ? figures.total - figures.done : 0;
  offlineStatus.hidden = !available;
  offlineStatus.dataset.state = disconnected ? 'offline'
    : !unsaved ? 'ready' : figures.done + figures.failed < figures.total ? 'saving' : 'partial';
  offlineStatus.textContent = !available ? '' : {
    offline: 'Offline',
    ready: 'Available offline',
    saving: `Saving figures ${figures?.done}/${figures?.total}`,
    partial: `${unsaved} ${unsaved === 1 ? 'figure' : 'figures'} not saved offline`
  }[offlineStatus.dataset.state];
  // Announce where saving ends up, not every figure on the way.
  offlineStatus.ariaBusy = String(offlineStatus.dataset.state === 'saving');
  offlineStatus.title = {
    saving: 'Saving the figures so this chapter reads the same offline',
    partial: 'The rest of this chapter is available offline. Open it again while online to save these.'
  }[offlineStatus.dataset.state] || '';
  downloadDraft.hidden = !loadedCoding?.recovery;
  editText.disabled = cleanOcr.disabled = disconnected || loadingFile;
  verifyButton.disabled = disconnected || loadingFile;
  verifyButton.title = disconnected ? 'Connect to verify against audio' : 'Check the transcript against the audio';
}

function setCodingConnection(connected) {
  const reconnected = disconnected && connected;
  disconnected = !connected;
  if (!connected) figureSave?.controller.abort();
  else if (reconnected) {
    resumeSavingFigures();
    reloadNotes();
  }
  refreshOfflineControls();
}

async function onCodingSync(name, {type, record, attempt, error}) {
  const current = loadedCoding;
  if (type === 'notes' || type === 'note-error') {
    notesSynced(name, record, error);
    if (type === 'notes') setCodingConnection(true);
    else if (isTransientRequestError(error)) setCodingConnection(false);
    return;
  }
  if (type === 'waiting') setCodingConnection(false);
  if (type === 'saved') {
    setCodingConnection(true);
    if (current?.name === name && (current.version === attempt.version
        || current.version === record.pending?.latest.version)) {
      codeRevs.set(name, record.snapshot.rev);
      syncedCodeTree = attempt.codeTree;
      if (!record.pending && current.latest === attempt.version) {
        retryCoding.hidden = true;
        showSaveStatus('saved', false, true);
      }
      notesSynced(name, record);
    }
    loadOverview().catch(() => {});
    loadFiles().catch(() => {});
    return;
  }
  if (current?.name !== name) return;
  if (type === 'superseded') {
    // Drafts shown from the device gave way to this device's later changes,
    // which reached the server directly: show the server's copy.
    if (!current.cached) return;
    const offset = readingOffset();
    if (offset != null) placeToRestore = [offset, offset];
    await loadFile(name, {resume: false, updateUrl: false}).catch(reportLoadError);
    return;
  }
  if (type === 'conflict') {
    const offset = readingOffset();
    if (offset != null) placeToRestore = [offset, offset];
    try {
      await loadFile(name, {resume: false, updateUrl: false});
      if (state.currentFile === name) {
        showSaveStatus('Changed on the server since your draft · draft kept on this device', true, true);
      }
    } catch (loadError) {
      current.recovery = true;
      refreshOfflineControls();
      reportLoadError(loadError);
    }
    return;
  }
  retryCoding.hidden = false;
  const message = type === 'waiting' ? 'Saved on this device · waiting to sync'
    : error.status === 401 ? 'Saved on this device · sign in to sync'
    : 'Saved on this device · sync failed';
  showSaveStatus(message, type === 'error', true);
}

function queueCodingDraft(coding, base, latest) {
  coding.latest = latest.version;
  showSaveStatus('Saving to this device…', false, true);
  coding.writes = (coding.writes || Promise.resolve()).then(async () => {
    const result = await offlineCoding.queue(coding.name, base, coding.version, latest);
    if (!result.collision) coding.version = latest.version;
    coding.unsaved = null;
    coding.recovery ||= result.recovery;
    if (loadedCoding !== coding || coding.latest !== latest.version) return;
    refreshOfflineControls();
    retryCoding.hidden = result.collision;
    showSaveStatus(result.collision ? 'Another tab has pending edits · draft saved for review'
      : 'Saved on this device · waiting to sync', result.collision, true);
  }).catch(() => {
    coding.unsaved = {base, latest};
    if (loadedCoding !== coding || coding.latest !== latest.version) return;
    if (!disconnected && navigator.onLine) return saveDirectly(coding);
    retryCoding.hidden = false;
    showSaveStatus('Could not save on this device · keep this tab open and retry', true, true);
  });
  return coding.writes;
}

// The device's copy stopped taking changes, as Safari's can after the page
// has been in the background. Save to the server instead, as when a browser
// refuses storage. Drafts already on the device sync after the next reload;
// any the server has moved past are kept for review.
function saveDirectly(coding) {
  coding.cached = false;
  coding.supersedes = coding.version;  // the last draft left on the device
  coding.unsaved = null;
  retryCoding.hidden = true;
  stopSavingFigures();
  refreshOfflineControls();
  return saveCodes();
}

retryCoding.onclick = () => {
  if (loadedCoding?.unsaved) {
    const {base, latest} = loadedCoding.unsaved;
    queueCodingDraft(loadedCoding, base, latest);
  } else {
    offlineCoding?.sync(true);
  }
};

downloadDraft.onclick = async () => {
  const name = loadedCoding?.name;
  if (!name) return;
  try {
    const {recovery} = await offlineCoding.read(name);
    const url = URL.createObjectURL(new Blob([JSON.stringify({transcript: name, drafts: recovery}, null, 2)],
      {type: 'application/json'}));
    const link = document.createElement('a');
    link.href = url;
    link.download = `${name}.coding-drafts.json`;
    link.click();
    setTimeout(() => URL.revokeObjectURL(url), 1000);
  } catch {
    showSaveStatus('Could not open the saved draft', true, true);
  }
};

async function saveCodes() {
  if (!state.currentFile) {
    return;
  }

  const file = state.currentFile;
  // A quick Undo can run before the removal request finishes. Snapshot each
  // edit and write in order so the last saved state matches the visible state.
  const payload = structuredClone({
    version: 2,
    codeTree: state.codeTree.slice().sort(compareNodes),
    annotations: state.annotations,
    ...(syncedCodeTree ? {codeTreeBase: syncedCodeTree} : {})
  });
  if (loadedCoding?.cached) {
    const {codeTree, annotations} = payload;
    const base = {content: state.rawText, textRev: loadedCoding.textRev,
      rev: codeRevs.get(file), codeTreeBase: payload.codeTreeBase};
    await queueCodingDraft(loadedCoding, base, {version: uid(), codeTree, annotations});
    return;
  }
  payload.expectedTextRev = currentTextRev;
  // This device keeps an offline copy, which could not take the change.
  const direct = loadedCoding?.name === file && !loadedCoding.cached ? loadedCoding : null;
  const loaded = codeLoads.get(file);
  const treeLoaded = treeLoads;
  let redirected = false;
  const request = codeSaveQueue.then(async () => {
    if (codeLoads.get(file) !== loaded) return;
    // Read at send time: the save queued before this one may have moved it.
    const rev = codeRevs.get(file);
    const response = await apiPost(`/api/codes?name=${encodeURIComponent(file)}`,
      rev === undefined ? payload : {...payload, rev});
    if (response.status === 409) throw new SaveConflict();
    if (!response.ok) throw new Error(response.status);
    const data = await response.json().catch(() => ({}));
    if (typeof data.rev === 'string') codeRevs.set(file, data.rev);
    redirected = data.redirected === true;
    if (direct && typeof data.rev === 'string') {
      offlineCoding.noteSaved(file, direct.supersedes, {rev: data.rev, textRev: payload.expectedTextRev,
        annotations: payload.annotations, codeTree: payload.codeTree});
    }
    // What this tab sent is now what it last synced — unless a fresher tree
    // was loaded while the save was in flight.
    if (treeLoads === treeLoaded) syncedCodeTree = payload.codeTree;
  });
  codeSaveQueue = request.catch(() => {});
  try {
    await request;
    if (redirected && state.currentFile === file) {
      // A code here was merged into another since this tab loaded the
      // codebook. The server saved its codings under that code: show them so.
      await reloadTranscript(file, 'saved — a code here had been merged into another; reloaded', false);
      return;
    }
    if (state.currentFile === file) {
      showSaveStatus('saved');
      // A resized or recoded passage takes its notes along (qda_notes.py).
      if (state.notes.length) reloadNotes();
    }
    loadOverview().catch(() => {});
    loadFiles().catch(() => {});   // this file's coding progress just moved
  } catch (error) {
    if (state.currentFile !== file) return;
    if (error instanceof SaveConflict) {
      await reloadAfterConflict(file);
    } else {
      showSaveStatus('save failed', true);
    }
  }
}

// Someone else saved this transcript's codes after this tab loaded them.
// Show theirs, keep the reader's place, and say what happened.
function reloadAfterConflict(file) {
  return reloadTranscript(file, 'changed by someone else — reloaded; redo your last change');
}

// Load the open transcript's codes again, after saves queued before it, at
// the same place in the text.
async function reloadTranscript(file, message, error = true) {
  codeSaveQueue = codeSaveQueue.then(async () => {
    const offset = readingOffset();
    if (offset != null) placeToRestore = [offset, offset];
    await loadFile(file, {resume: false, updateUrl: false});
    showSaveStatus(message, error);
  }).catch(() => showSaveStatus('save failed', true));
  await codeSaveQueue;
}

function openMergeCode(codeId) {
  const overview = state.currentFile === null;
  const tree = overview ? state.overviewCodeTree : state.codeTree;
  const source = tree.find(node => node.id === codeId);
  if (!source) return;
  hideColorPicker();
  state.pickerTarget = null;
  openMergeDialog({
    source, tree,
    colorOf: overview ? getOverviewEffectiveColor : getEffectiveColor,
    count: state.overviewLoaded ? state.overviewCountsById.get(codeId) || 0 : null,
    onMerge: targetId => mergeCode(source, tree.find(node => node.id === targetId))
  });
}

// Merge `source` into `target` across the project. -> null, or an error to show.
async function mergeCode(source, target) {
  if (disconnected) return 'Merging needs a connection to the server.';
  const file = state.currentFile;
  // This tab's codings reach the server before the merge rewrites them.
  await codeSaveQueue;
  let data;
  try {
    const response = await apiPost(`/api/merge-code?from=${encodeURIComponent(source.id)}`
      + `&into=${encodeURIComponent(target.id)}`);
    data = await response.json().catch(() => null);
    if (!data) throw new Error(response.status);
  } catch {
    return 'The server could not be reached to merge. Try again.';
  }
  if (!data.ok) return data.error ? `Not merged: ${data.error}.` : 'Not merged.';

  const moved = data.moved === 1 ? '1 coding' : `${data.moved} codings`;
  const message = `merged “${source.name}” into “${target.name}” — ${moved} moved`;
  if (file === null) {
    state.overviewCodeTree = sanitizeCodeTree(data.codeTree);
    state.overviewById = new Map(state.overviewCodeTree.map(node => [node.id, node]));
    if (state.currentOverviewCode === source.id) state.currentOverviewCode = target.id;
    renderSidebar(sidebarHandlers);
    await loadOverview().catch(() => {});
    if (state.currentOverviewCode) await renderOverviewInstancesFor(state.currentOverviewCode);
    showSaveStatus(message);
  } else if (state.currentFile === file) {
    // The merge may have rewritten this transcript's codings: load them again.
    await reloadTranscript(file, message, false);
    loadOverview().catch(() => {});
  }
  loadFiles().catch(() => {});
  return null;
}

async function deleteCodeNode(codeId) {
  state.renamingCodeId = null;
  let data;
  try {
    const response = await apiPost(`/api/delete-code?id=${encodeURIComponent(codeId)}`);
    data = await response.json();
  } catch {
    showSaveStatus('cannot delete', true);
    return;
  }
  if (!data.ok) {
    showSaveStatus(data.error || 'cannot delete', true);
    return;
  }

  const newTree = sanitizeCodeTree(data.codeTree);
  const validIds = new Set(newTree.map(node => node.id));
  if (state.currentFile === null) {
    state.overviewCodeTree = newTree;
    state.overviewById = new Map(newTree.map(node => [node.id, node]));
    if (state.currentOverviewCode && !validIds.has(state.currentOverviewCode)) {
      state.currentOverviewCode = null;
      clearOverview();
    }
    renderSidebar(sidebarHandlers);
    await loadOverview();
    if (state.currentOverviewCode) await renderOverviewInstancesFor(state.currentOverviewCode);
  } else {
    state.codeTree = newTree;
    syncedCodeTree = structuredClone(newTree);  // the server's tree, after its delete/prune
    state.annotations = state.annotations.filter(annotation => validIds.has(annotation.codeId));
    renderText();
    renderSidebar(sidebarHandlers);
    loadOverview().catch(() => {});
  }
  showSaveStatus('code deleted');
}

async function pruneEmptyCodes() {
  state.renamingCodeId = null;
  let data;
  try {
    const response = await apiPost('/api/prune-codes');
    if (!response.ok) throw new Error(response.status);
    data = await response.json();
  } catch {
    showSaveStatus('prune failed', true);
    return;
  }
  const newTree = sanitizeCodeTree(Array.isArray(data.codeTree) ? data.codeTree : []);
  const validIds = new Set(newTree.map(node => node.id));
  state.codeTree = newTree;
  syncedCodeTree = structuredClone(newTree);  // the server's tree, after its delete/prune
  state.annotations = state.annotations.filter(annotation => validIds.has(annotation.codeId));
  renderText();
  renderSidebar(sidebarHandlers);
  loadOverview().catch(() => {});
  showSaveStatus(
    data.pruned === 0 ? 'nothing to prune' : `pruned ${data.pruned} empty code${data.pruned !== 1 ? 's' : ''}`
  );
}

export async function start() {
  setOpenStatus('Loading project…');
  try {
    if (!await setupCodingSession()) return;
  } catch {
    setOpenStatus('Could not connect to this project.', start);
    return;
  }
  window.addEventListener('popstate', restoreFromUrl);
  initRecordings({
    openFile: name => loadFile(name),
    onDone: async jobs => {
      await loadFiles().catch(() => {});
      const status = document.getElementById('upload-status');
      status.classList.remove('error');
      status.textContent = `${jobs.map(job => job.transcript).join(', ')} ${jobs.length > 1 ? 'are' : 'is'} ready.`;
      status.hidden = false;
    }
  });
  initUpload({onUploaded: async added => {
    await loadFiles();
    if (added.some(item => item.kind === 'audio')) await loadRecordings();
    const transcripts = added.filter(item => item.kind === 'transcript');
    if (transcripts.length === 1) await loadFile(transcripts[0].name);
  }});
  if (!disconnected) loadRecordings();
  const files = loadFiles();
  const sidebar = refreshProject(files);
  const name = new URL(window.location.href).searchParams.get('file');
  if (name) {
    // Older bookmarks can be rewritten to the canonical name once Files loads.
    if (name.endsWith('.16k.md')) await files.catch(() => {});
    if (fileLoad === 0) await restoreFromUrl();
  } else {
    setOpenStatus(noTranscriptStatus());
  }
  await sidebar;
  offlineCoding?.sync();
}

// After a deploy, this page has already run the previous version's cached
// files by the time the new service worker takes over. Load the new version
// if nobody has started working here; otherwise the next visit gets it.
let readerActed = false;
for (const type of ['pointerdown', 'keydown', 'wheel']) {
  addEventListener(type, () => { readerActed = true; }, {capture: true, once: true, passive: true});
}

function reloadForNewVersion() {
  // A first install replaces nothing: this page came from the network.
  if (!navigator.serviceWorker.controller) return;
  navigator.serviceWorker.addEventListener('controllerchange', () => {
    if (!readerActed) location.reload();
  }, {once: true});
}

async function setupCodingSession() {
  let me;
  try {
    if (!navigator.onLine) throw new TypeError('Offline');
    me = await requestSession();
  } catch (error) {
    me = await offlineSession().catch(() => undefined);
    if (BASE && !me) throw error;
    disconnected = Boolean(me);
  }
  if (!BASE) {
    if (disconnected && me.lastProject) {
      window.location.replace(`/p/${encodeURIComponent(me.lastProject)}/`);
      return false;
    }
    return true;
  }
  if (me?.signedOut) {
    toSignIn();
    return false;
  }
  const project = BASE.slice('/p/'.length);
  if (!me.projects?.some(entry => entry.slug === project)) {
    setOpenStatus('This project is unavailable.');
    return false;
  }
  initSession(me);
  if (!('serviceWorker' in navigator)) return true;
  try {
    if (!disconnected) await rememberSession(me, project);
    offlineCoding = createOfflineCoding(me.email, project, onCodingSync, me.handle);
    if (!disconnected) {
      reloadForNewVersion();
      navigator.serviceWorker.register('/offline-worker.js').catch(() => {});
    }
    navigator.serviceWorker.ready.then(async () => {
      if (!navigator.serviceWorker.controller) {
        await new Promise(resolve => navigator.serviceWorker.addEventListener('controllerchange', resolve, {once: true}));
      }
      shellReady = true;
      refreshOfflineControls();
    });
  } catch {
    // The normal online editor is still available if the browser blocks storage.
    offlineCoding = undefined;
  }
  return true;
}

// Keep Files compact and independently scrollable; reserve most sidebar space
// for Codes even when Files is dragged larger or the window becomes shorter.
(function () {
  const sidebar = document.getElementById('sidebar');
  const files = document.getElementById('files-panel');
  const handle = document.getElementById('files-resize-handle');
  const footer = document.getElementById('sidebar-footer');
  const sessionBar = document.getElementById('session-bar');
  const STORAGE_KEY = 'code-qda.files-height';
  const defaultHeight = 140;
  let preferredHeight = defaultHeight;
  try { preferredHeight = Number(localStorage.getItem(STORAGE_KEY)) || defaultHeight; }
  catch { /* Storage can be unavailable; the default height still works. */ }

  function limits() {
    const available = Math.max(0, sidebar.clientHeight - footer.offsetHeight
      - handle.offsetHeight - (sessionBar ? sessionBar.offsetHeight : 0));
    const max = Math.floor(available * 0.4);
    return {min: Math.min(64, max), max};
  }

  function updateHeight() {
    const {min, max} = limits();
    const height = Math.max(min, Math.min(max, preferredHeight));
    files.style.height = `${height}px`;
    files.style.maxHeight = `${max}px`;
    handle.setAttribute('aria-valuemin', min);
    handle.setAttribute('aria-valuemax', max);
    handle.setAttribute('aria-valuenow', height);
  }

  function resize(height) {
    const {min, max} = limits();
    preferredHeight = Math.max(min, Math.min(max, height));
    updateHeight();
    try { localStorage.setItem(STORAGE_KEY, preferredHeight); }
    catch { /* It lasts until the page is reloaded. */ }
  }

  handle.addEventListener('pointerdown', event => {
    if (event.button !== 0) return;
    event.preventDefault();
    const startY = event.clientY;
    const startHeight = files.offsetHeight;
    const previousCursor = document.body.style.cursor;
    const previousSelection = document.body.style.userSelect;
    handle.classList.add('dragging');
    document.body.style.cursor = 'row-resize';
    document.body.style.userSelect = 'none';

    function onMove(event) {
      resize(startHeight + event.clientY - startY);
    }
    function onUp() {
      handle.classList.remove('dragging');
      document.body.style.cursor = previousCursor;
      document.body.style.userSelect = previousSelection;
      document.removeEventListener('pointermove', onMove);
      document.removeEventListener('pointerup', onUp);
      document.removeEventListener('pointercancel', onUp);
      window.removeEventListener('blur', onUp);
    }
    document.addEventListener('pointermove', onMove);
    document.addEventListener('pointerup', onUp);
    document.addEventListener('pointercancel', onUp);
    window.addEventListener('blur', onUp);
  });
  handle.addEventListener('keydown', event => {
    const {min, max} = limits();
    const heights = {ArrowUp: files.offsetHeight - 16, ArrowDown: files.offsetHeight + 16, Home: min, End: max};
    if (!(event.key in heights)) return;
    event.preventDefault();
    resize(heights[event.key]);
  });
  handle.addEventListener('dblclick', () => resize(defaultHeight));

  const observer = new ResizeObserver(updateHeight);
  observer.observe(sidebar);
  observer.observe(footer);
  updateHeight();
})();

// Sidebar resize
(function () {
  const handle = document.getElementById('resize-handle');
  const sidebar = document.getElementById('sidebar');
  let startX, startWidth;

  // Pointer events, so a finger can drag it on an iPad too.
  handle.addEventListener('pointerdown', e => {
    if (e.button !== 0) return;
    e.preventDefault();
    startX = e.clientX;
    startWidth = sidebar.offsetWidth;
    handle.classList.add('dragging');
    document.body.style.cursor = 'col-resize';
    document.body.style.userSelect = 'none';

    function onMove(e) {
      const w = Math.max(160, Math.min(520, startWidth + e.clientX - startX));
      sidebar.style.width = w + 'px';
    }
    function onUp() {
      handle.classList.remove('dragging');
      document.body.style.cursor = '';
      document.body.style.userSelect = '';
      document.removeEventListener('pointermove', onMove);
      document.removeEventListener('pointerup', onUp);
      document.removeEventListener('pointercancel', onUp);
    }
    document.addEventListener('pointermove', onMove);
    document.addEventListener('pointerup', onUp);
    document.addEventListener('pointercancel', onUp);
  });
})();
