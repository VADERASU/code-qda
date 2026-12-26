import {apiUrl} from './api.js';
import {PAST, bottomOf, firstVisibleIndex, markPlace, placeAt, readingLine} from './place.js';
import {searchCodes} from './code-search.js';
import {createAnnotationResizer} from './annotation-resize.js';
import {createAnnotationInspector} from './annotation-inspector.js';
import {openActionSheet} from './action-sheet.js';
import {createNotes} from './notes.js';
import {createDocumentPassages} from './document-passages.js';
import {lineRects} from './text-geometry.js';
import {createTranscriptText} from './transcript-text.js';
import {renderCodebookMap} from './codebook-map.js';
import {expectKeyboard, isTouch, layoutViewport, onPress, pointerKind, visibleViewport} from './touch.js';
import {closeSidebarDrawer} from './sidebar-drawer.js';
import {
  PALETTE,
  state,
  esc,
  getChildren,
  getCodeById,
  getCodePathLabel,
  getCodesUnder,
  getEffectiveColor,
  hashColor,
  getOverviewChildren,
  getOverviewEffectiveColor,
  overviewIsDescendant,
  timeAgo
} from './state.js';

const dom = {
  fileList: document.getElementById('file-list'),
  codeList: document.getElementById('code-list'),
  codeSearch: document.getElementById('code-search'),
  codeSearchClear: document.getElementById('code-search-clear'),
  collapseCodesButton: document.getElementById('collapse-codes-btn'),
  usedCodesButton: document.getElementById('used-codes-btn'),
  saveStatus: document.getElementById('save-status'),
  emptyState: document.getElementById('empty-state'),
  openStatus: document.getElementById('open-status'),
  codebookMap: document.getElementById('codebook-map'),
  textDisplay: document.getElementById('text-display'),
  popover: document.getElementById('popover'),
  codeScope: document.getElementById('code-scope'),
  codeInput: document.getElementById('code-input'),
  codeSuggestions: document.getElementById('code-suggestions'),
  codeChoiceHint: document.getElementById('code-choice-hint'),
  codeSave: document.getElementById('code-save'),
  selectionBar: document.getElementById('selection-bar'),
  selectionBarText: document.getElementById('selection-bar-text'),
  selectionCode: document.getElementById('selection-code-btn'),
  colorPicker: document.getElementById('color-picker'),
  cpTitle: document.getElementById('cp-title'),
  cpGrid: document.getElementById('cp-grid'),
  cpBulk: document.getElementById('cp-bulk'),
  cpBulkCheck: document.getElementById('cp-bulk-check'),
  cpBulkText: document.getElementById('cp-bulk-text'),
  fileBar: document.getElementById('file-bar'),
  pruneButton: document.getElementById('prune-btn'),
  addCodeButton: document.getElementById('add-code-btn')
};

const TREE_INDENT_PX = 7;
const transcriptText = createTranscriptText(dom.textDisplay);
export const notes = createNotes({
  textDisplay: dom.textDisplay,
  transcriptText,
  main: document.getElementById('main'),
  fileBar: dom.fileBar,
  menu: document.getElementById('notes-menu'),
  scrollTo: offset => scrollToOffset(offset)
});

const documentPassages = createDocumentPassages({
  menu: document.getElementById('passages-menu'),
  stepper: document.getElementById('passage-stepper'),
  show(annotation) {
    closeSidebarDrawer();
    // A little way down the pane, to show what leads up to the passage.
    const line = readingLineHere();
    const room = Math.min(document.getElementById('main').getBoundingClientRect().bottom, layoutViewport().height) - line;
    scrollToOffset(annotation.start, line + Math.max(0, room) / 4);
    markOffsets(annotation.start, annotation.end);
  },
  mark(annotation) {
    CSS.highlights?.delete('current-passage');
    const range = annotation && transcriptText.rangeFor(annotation.start, annotation.end);
    if (range && CSS.highlights) CSS.highlights.set('current-passage', new Highlight(range));
  },
  keepPlace(change) {
    const main = document.getElementById('main');
    const before = dom.textDisplay.getBoundingClientRect().top;
    change();
    if (main.scrollTop > 0) main.scrollTop += dom.textDisplay.getBoundingClientRect().top - before;
  }
});

export const loadNotes = (name, options) => notes.load(name, options);
export const notesSynced = notes.synced;
export const reloadNotes = () => notes.reload();
export const clearNotes = () => notes.clear();

function annotationsByCodeId() {
  const grouped = new Map();
  state.annotations.forEach(annotation => {
    if (!getCodeById(annotation.codeId)) {
      return;
    }
    if (!grouped.has(annotation.codeId)) {
      grouped.set(annotation.codeId, []);
    }
    grouped.get(annotation.codeId).push(annotation);
  });
  return grouped;
}

function subtreeCount(nodeId, grouped) {
  let total = (grouped.get(nodeId) || []).length;
  getChildren(nodeId).forEach(child => {
    total += subtreeCount(child.id, grouped);
  });
  return total;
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

function canDropOn(targetId) {
  return Boolean(state.draggedCodeId)
    && state.draggedCodeId !== targetId
    && !isDescendant(targetId, state.draggedCodeId);
}

function attachDragHandlers(label, node, handlers) {
  label.draggable = true;
  label.addEventListener('dragstart', event => {
    state.draggedCodeId = node.id;
    label.classList.add('dragging');
    event.dataTransfer.effectAllowed = 'move';
    event.dataTransfer.setData('text/plain', node.id);
  });
  label.addEventListener('dragend', () => {
    state.draggedCodeId = null;
    label.classList.remove('dragging');
    document.querySelectorAll('.drag-over').forEach(element => element.classList.remove('drag-over'));
  });
  label.addEventListener('dragover', event => {
    if (!canDropOn(node.id)) {
      return;
    }
    event.preventDefault();
    event.dataTransfer.dropEffect = 'move';
    label.classList.add('drag-over');
  });
  label.addEventListener('dragleave', () => label.classList.remove('drag-over'));
  label.addEventListener('drop', event => {
    if (!canDropOn(node.id)) {
      return;
    }
    event.preventDefault();
    label.classList.remove('drag-over');
    handlers.onReparentCode(state.draggedCodeId, node.id);
  });
}

function canDropOnOverview(targetId) {
  return Boolean(state.draggedCodeId)
    && state.draggedCodeId !== targetId
    && !overviewIsDescendant(targetId, state.draggedCodeId);
}

function attachOverviewDragHandlers(label, node, handlers) {
  label.draggable = true;
  label.addEventListener('dragstart', event => {
    event.stopPropagation();
    state.draggedCodeId = node.id;
    label.classList.add('dragging');
    event.dataTransfer.effectAllowed = 'move';
    event.dataTransfer.setData('text/plain', node.id);
  });
  label.addEventListener('dragend', () => {
    state.draggedCodeId = null;
    label.classList.remove('dragging');
    document.querySelectorAll('.drag-over').forEach(element => element.classList.remove('drag-over'));
  });
  label.addEventListener('dragover', event => {
    if (!canDropOnOverview(node.id)) {
      return;
    }
    event.preventDefault();
    event.dataTransfer.dropEffect = 'move';
    label.classList.add('drag-over');
  });
  label.addEventListener('dragleave', () => label.classList.remove('drag-over'));
  label.addEventListener('drop', event => {
    if (!canDropOnOverview(node.id)) {
      return;
    }
    event.preventDefault();
    event.stopPropagation();
    label.classList.remove('drag-over');
    handlers.onReparentOverviewCode(state.draggedCodeId, node.id);
  });
}

function canDropOnGap(targetIndex, parentId, overview) {
  if (!state.draggedCodeId) return false;
  const node = overview ? state.overviewById.get(state.draggedCodeId) : getCodeById(state.draggedCodeId);
  const descendant = overview ? overviewIsDescendant : isDescendant;
  if (!node || parentId === node.id || (parentId && descendant(parentId, node.id))) return false;
  // A gap identifies the destination level, so crossing parents also promotes
  // or reparents the code. Color never limits where a code can be placed.
  if (node.parentId !== parentId) return true;
  const siblings = overview ? getOverviewChildren(parentId) : getChildren(parentId);
  const currentIndex = siblings.findIndex(n => n.id === state.draggedCodeId);
  return currentIndex >= 0 && targetIndex !== currentIndex && targetIndex !== currentIndex + 1;
}

function makeGapDropTarget(targetIndex, parentId, handlers, depth = 0, overview = false) {
  const gap = document.createElement('div');
  gap.className = 'code-gap-target';
  gap.dataset.parentId = parentId || '';
  gap.dataset.index = targetIndex;
  gap.style.marginLeft = `${2 + depth * TREE_INDENT_PX}px`;
  gap.addEventListener('dragover', event => {
    if (!canDropOnGap(targetIndex, parentId, overview)) return;
    event.preventDefault();
    event.dataTransfer.dropEffect = 'move';
    gap.classList.add('drag-over');
  });
  gap.addEventListener('dragleave', () => gap.classList.remove('drag-over'));
  gap.addEventListener('drop', event => {
    if (!canDropOnGap(targetIndex, parentId, overview)) return;
    event.preventDefault();
    event.stopPropagation();
    gap.classList.remove('drag-over');
    const onMove = overview ? handlers.onReorderOverviewCode : handlers.onReorderCode;
    onMove(state.draggedCodeId, targetIndex, parentId);
  });
  return gap;
}

function makeSwatch(node, handlers) {
  const effectiveColor = state.currentFile === null ? getOverviewEffectiveColor : getEffectiveColor;
  const swatch = document.createElement('span');
  swatch.className = 'code-swatch';
  swatch.style.background = effectiveColor(node.id);
  if (node.parentId === null) {
    swatch.title = 'Change color';
    swatch.addEventListener('click', event => {
      event.stopPropagation();
      handlers.onOpenColorPicker(node.id, swatch);
    });
  } else {
    swatch.title = 'Child codes inherit their root color';
    swatch.style.cursor = 'default';
  }
  return swatch;
}

function canDeleteCode(node, localCount) {
  // Counts from another transcript must also protect a code and its subtree.
  // While aggregate counts are loading, offer no deletion shortcut.
  if (!state.overviewLoaded || localCount > 0) return false;
  const tree = state.currentFile === null ? state.overviewCodeTree : state.codeTree;
  const pending = [node.id];
  while (pending.length > 0) {
    const id = pending.pop();
    if ((state.overviewCountsById.get(id) || 0) > 0 || tree.find(entry => entry.id === id)?.memo
        || state.notes.some(note => note.codeIds.includes(id))) return false;
    tree.filter(entry => entry.parentId === id).forEach(child => pending.push(child.id));
  }
  return true;
}

// Both code trees use the same actions. On touch screens, keep only the
// saved memo shortcut in the row and give each action a full-width button.
function showCodeActions(node, actions) {
  openActionSheet(document.getElementById('code-actions'), node.name, actions);
}

function appendCodeActions(label, node, handlers, localCount = 0) {
  const actions = [
    {icon: true, title: node.memo ? 'Edit codebook memo' : 'Add codebook memo',
      name: `${node.memo ? 'Edit' : 'Add'} codebook memo for ${node.name}`, run: () => handlers.onCodeMemo(node)},
    {text: 'notes', title: 'View related notes', name: `View related notes for ${node.name}`,
      className: 'code-action code-related', run: () => handlers.onRelatedNotes(node.id)},
    {text: 'edit', title: 'Rename code', name: `Rename ${node.name}`,
      run: () => handlers.onStartRenameCode(node.id)},
    {text: 'merge', title: 'Merge into another code', name: `Merge ${node.name} into another code`,
      className: 'code-action code-merge', run: () => handlers.onMergeCode(node.id)},
    {text: '+', title: 'Add child code', name: `Add child code under ${node.name}`,
      className: 'code-action code-add-child', run: () => handlers.onAddChildCode(node.id)}
  ];
  if (canDeleteCode(node, localCount)) {
    actions.push({text: '×', title: 'Delete unused code', name: `Delete unused code ${node.name}`,
      className: 'code-delete', remove: true, run: () => handlers.onDeleteCodeNode(node.id)});
  }
  for (const action of actions) {
    const button = document.createElement('button');
    button.type = 'button';
    button.className = action.className || 'code-action';
    button.title = action.title;
    button.setAttribute('aria-label', action.name);
    if (action.icon) {
      button.classList.add('code-memo');
      button.classList.toggle('has-memo', Boolean(node.memo));
      button.setAttribute('aria-haspopup', 'dialog');
      if (node.memo) button.title = `${action.title}\n${node.memo}`;
      button.innerHTML = `<svg width="15" height="15" viewBox="0 0 20 20" fill="none"
          stroke="currentColor" stroke-width="1.6" stroke-linejoin="round" stroke-linecap="round" aria-hidden="true">
        <path d="M5 3h10a2 2 0 0 1 2 2v7l-5 5H5a2 2 0 0 1-2-2V5a2 2 0 0 1 2-2Z"/>
        <path d="M12 17v-4a1 1 0 0 1 1-1h4M6.5 7h7m-7 3H10"/>
      </svg>`;
    } else {
      button.textContent = action.text;
    }
    button.addEventListener('click', event => {
      event.stopPropagation();
      action.run();
    });
    label.append(button);
  }
  const more = document.createElement('button');
  more.type = 'button';
  more.className = 'code-more';
  more.textContent = '⋯';
  more.setAttribute('aria-label', `More actions for ${node.name}`);
  more.setAttribute('aria-haspopup', 'dialog');
  more.addEventListener('click', event => {
    event.stopPropagation();
    showCodeActions(node, actions);
  });
  label.append(more);
}

// Scroll the code list alone. scrollIntoView also scrolls whatever is around
// it, and on a phone, where the list is off screen, that moves the page.
export function revealInCodes(element, smooth = false) {
  const panel = document.getElementById('codes-panel');
  const listTop = document.getElementById('codes-header').getBoundingClientRect().bottom;
  const listBottom = panel.getBoundingClientRect().bottom;
  const {top, bottom} = element.getBoundingClientRect();
  const shift = top < listTop ? top - listTop
    : bottom > listBottom ? Math.min(bottom - listBottom, top - listTop) : 0;
  if (shift) panel.scrollTo({top: panel.scrollTop + shift, behavior: smooth ? 'smooth' : 'auto'});
}

export function focusCodeRename() {
  const input = dom.codeList.querySelector('.code-rename-input');
  if (!input) return;
  expectKeyboard();
  revealInCodes(input);
  input.focus({preventScroll: true});
  input.select();
}

function makeCodeName(node, depth, handlers, highlights = []) {
  if (state.renamingCodeId === node.id) {
    const input = document.createElement('input');
    input.className = 'code-rename-input';
    input.type = 'text';
    input.value = node.name;
    input.spellcheck = false;
    input.setAttribute('aria-label', `Rename ${node.name}`);

    let handled = false;
    const commit = () => {
      if (handled) {
        return;
      }
      handled = true;
      handlers.onCommitRenameCode(node.id, input.value);
    };
    const cancel = () => {
      if (handled) {
        return;
      }
      handled = true;
      handlers.onCancelRenameCode(node.id);
    };

    input.addEventListener('click', event => event.stopPropagation());
    input.addEventListener('mousedown', event => event.stopPropagation());
    input.addEventListener('keydown', event => {
      event.stopPropagation();
      if (event.key === 'Enter') {
        event.preventDefault();
        commit();
      }
      if (event.key === 'Escape') {
        event.preventDefault();
        cancel();
      }
    });
    input.addEventListener('blur', commit);

    requestAnimationFrame(() => {
      if (input.isConnected && document.activeElement !== input) focusCodeRename();
    });
    return input;
  }
  const nameElement = document.createElement('span');
  nameElement.className = 'code-name' + (depth > 0 ? ' child' : '');
  nameElement.innerHTML = highlightedHtml(node.name, highlights);
  nameElement.title = state.currentFile === null ? node.name : getCodePathLabel(node.id);
  return nameElement;
}

function makeCodeGroup(node, grouped, depth, handlers, visibleIds, nameHighlights, usedIds) {
  if ((visibleIds && !visibleIds.has(node.id)) || (usedIds && !usedIds.has(node.id))) {
    return null;
  }
  const group = document.createElement('div');
  group.className = 'code-group';
  group.dataset.codeId = node.id;

  const children = getChildren(node.id);
  const hasChildren = children.some(child => !usedIds || usedIds.has(child.id));
  const isCollapsed = !visibleIds && state.collapsed.has(node.id);
  const isRenaming = state.renamingCodeId === node.id;

  const label = document.createElement('div');
  label.className = 'code-label' + (isRenaming ? ' editing' : '');
  label.style.paddingLeft = `${depth * TREE_INDENT_PX}px`;
  if (!isRenaming) {
    attachDragHandlers(label, node, handlers);
  }

  if (hasChildren) {
    const toggle = document.createElement('span');
    toggle.className = 'tree-toggle';
    toggle.textContent = isCollapsed ? '▸' : '▾';
    if (visibleIds) toggle.title = 'Expanded while searching';
    toggle.addEventListener('click', event => {
      event.stopPropagation();
      if (visibleIds) return;
      if (state.collapsed.has(node.id)) {
        state.collapsed.delete(node.id);
      } else {
        state.collapsed.add(node.id);
      }
      renderSidebar(handlers);
    });
    label.appendChild(toggle);
  } else {
    const spacer = document.createElement('span');
    spacer.className = 'tree-spacer';
    label.appendChild(spacer);
  }

  label.appendChild(makeSwatch(node, handlers));
  label.appendChild(makeCodeName(node, depth, handlers, nameHighlights.get(node.id)));

  const count = subtreeCount(node.id, grouped);
  const countElement = document.createElement(count ? 'button' : 'span');
  countElement.className = 'code-count';
  countElement.textContent = count;
  if (count) {
    countElement.type = 'button';
    countElement.title = 'List passages';
    countElement.setAttribute('aria-label', `List ${count} ${count === 1 ? 'passage' : 'passages'} coded ${node.name}`);
    countElement.addEventListener('click', event => {
      event.stopPropagation();
      if (dom.textDisplay.hidden) return;
      closeSidebarDrawer();
      documentPassages.list(node.id);
    });
    label.style.cursor = 'pointer';
    label.addEventListener('click', () => {
      if (!isRenaming && !dom.textDisplay.hidden) documentPassages.start(node.id);
    });
  }
  label.appendChild(countElement);

  appendCodeActions(label, node, handlers, count);

  group.appendChild(label);

  if (!isCollapsed) {
    children.forEach((child, i) => {
      const childGroup = makeCodeGroup(child, grouped, depth + 1, handlers, visibleIds, nameHighlights, usedIds);
      if (!childGroup) return;
      group.appendChild(makeGapDropTarget(i, node.id, handlers, depth + 1));
      group.appendChild(childGroup);
    });
    if (children.length > 0) {
      group.appendChild(makeGapDropTarget(children.length, node.id, handlers, depth + 1));
    }
  }

  return group;
}

function annotationColorLanes(annotations) {
  const lanes = [];
  const byId = new Map();
  // Each annotation keeps its lane until it ends. An overlapping annotation
  // with the same inherited color shares that lane instead of duplicating it.
  for (const annotation of annotations) {
    const color = getEffectiveColor(annotation.codeId);
    let lane = lanes.findIndex(entry => entry.end > annotation.start && entry.color === color);
    if (lane < 0) lane = lanes.findIndex(entry => entry.end <= annotation.start);
    if (lane < 0) lane = lanes.length;
    const end = Math.max(annotation.end, lanes[lane]?.end ?? 0);
    lanes[lane] = {color, end};
    byId.set(annotation.id, lane);
  }
  return {byId, count: Math.max(2, lanes.length)};
}

function buildSpanStyle(annotations, lanes) {
  const colors = Array(lanes.count).fill('transparent');
  for (const annotation of annotations) {
    colors[lanes.byId.get(annotation.id)] = getEffectiveColor(annotation.codeId);
  }
  const stops = colors.map((color, i) => `${color} ${i * 2}px ${(i + 1) * 2}px`);
  const primary = getEffectiveColor(annotations[0].codeId);
  return `--annotation-color:${primary};--annotation-lines:linear-gradient(to bottom,${stops.join(',')})`;
}

// --- code combobox -------------------------------------------------------

let uiHandlers = {};
let annotationInspector = null;
const annotationResizer = createAnnotationResizer({
  textDisplay: dom.textDisplay,
  transcriptText,
  main: document.getElementById('main'),
  fileBar: dom.fileBar,
  codeLabel: getCodePathLabel,
  onSave: (id, start, end) => uiHandlers.onResizeAnnotation(id, start, end)
});

function beginAnnotationResize(annotationId) {
  hidePopover();
  hideSelectionBar();
  annotationInspector?.hide();
  state.pendingSelection = null;
  annotationResizer.begin(annotationId);
}

export function cancelAnnotationResize() {
  annotationResizer.cancel();
  hideSelectionBar();
  annotationInspector?.reset();
  hidePopover();
}

let suggestionItems = [];
let highlightIndex = -1;
// Called when the user commits a choice in the code popover. Set per-open so the
// same searchable combobox can both assign a new code and move an existing one.
// Receives the chosen existing codeId, or undefined when the user typed free text
// (the callback then resolves/creates from the input value).
let popoverOnPick = () => {};
let popoverAnchor = null;
// The code the popover is open inside, or null for the top level. Searches
// and new codes stay below it, so a new code takes its parent's color.
let codeScopeId = null;
// A color picked for the code the popover would create at the top level
// (null: the name's own hashColor), and whether its palette is showing.
let newCodeColor = null;
let paletteOpen = false;
// Phones get the code popover as a sheet; keep in step with styles.css.
const PHONE = matchMedia('(max-width: 600px)');

function popoverAnchorRect() {
  const {range, anchorRange, lineIndex, rect} = popoverAnchor;
  if (anchorRange) return anchorRange.getBoundingClientRect();
  if (!range) return rect;
  // A wider pane can wrap the passage onto fewer lines than it had.
  const lines = lineRects(range);
  return lines[Math.min(lineIndex, lines.length - 1)];
}

function positionCodePopover() {
  if (dom.popover.hidden || !popoverAnchor) return;
  const gap = 8;
  const {range, file, text} = popoverAnchor;
  if (file !== state.currentFile || text !== state.rawText
      || (range && (!dom.textDisplay.contains(range.commonAncestorContainer) || dom.textDisplay.hidden))) {
    hidePopover();
    return;
  }
  const mainEl = document.getElementById('main');
  const main = mainEl.getBoundingClientRect();
  const visibleTop = Math.max(main.top, dom.fileBar.hidden ? main.top : dom.fileBar.getBoundingClientRect().bottom);
  const visibleBottom = Math.min(main.bottom, layoutViewport().height);
  // A keyboard that opens or closes moves the sheet: clear the passage again.
  const viewBottom = Math.min(visibleBottom, visibleViewport().bottom);
  if (popoverAnchor.viewBottom !== viewBottom) {
    popoverAnchor.viewBottom = viewBottom;
    popoverAnchor.revealUntil = Math.max(popoverAnchor.revealUntil, performance.now() + 300);
  }
  const revealing = range && performance.now() < popoverAnchor.revealUntil;
  // An opening keyboard can cover the passage; bring it back above.
  if (revealing && !PHONE.matches && isTouch()) revealAbove(range, visibleBottom - gap, visibleTop);
  const anchor = popoverAnchorRect();
  if (!anchor || (range && !(revealing && isTouch())
      && (anchor.bottom < visibleTop || anchor.top > visibleBottom))) {
    hidePopover();
    return;
  }
  const view = visibleViewport();
  const sheet = PHONE.matches;
  dom.popover.classList.toggle('is-sheet', sheet);
  if (sheet) {
    // A phone has no room beside the passage. Dock along the bottom of what
    // is visible, which is just above the keyboard once it opens. Half of
    // that view left the list two rows, so take all but about three lines of
    // the passage. A phone with no keyboard up is tall enough for 300px.
    const passageRoom = 3 * (parseFloat(getComputedStyle(dom.textDisplay).lineHeight) || 32);
    const spare = view.bottom - Math.max(visibleTop, view.top) - passageRoom - 2 * gap;
    const height = Math.round(Math.min(300, Math.max(view.height / 2, spare)));
    const sheetTop = view.bottom - height - gap;
    Object.assign(dom.popover.style, {left: `${view.left + gap}px`, top: `${sheetTop}px`,
      width: `${view.width - 2 * gap}px`, height: `${height}px`});
    // Room below the transcript's end, so a passage there can still rise
    // above the sheet and the keyboard.
    mainEl.style.setProperty('--code-sheet-room', `${Math.ceil(main.bottom - sheetTop + gap)}px`);
    mainEl.classList.add('code-sheet-open');
    if (revealing) revealAbove(range, sheetTop - gap, visibleTop);
    return;
  }
  mainEl.classList.remove('code-sheet-open');
  dom.popover.style.width = dom.popover.style.height = '';
  const {width, height} = dom.popover.getBoundingClientRect();
  const {left, top, bottom} = anchor;
  let y = bottom + gap;
  if (y + height > view.bottom - gap) {
    y = top - height - gap;
  }
  dom.popover.style.left = `${Math.max(view.left + gap, Math.min(left, view.right - width - gap))}px`;
  dom.popover.style.top = `${Math.max(view.top + gap, Math.min(y, view.bottom - height - gap))}px`;
}

// Scroll the transcript so the passage being coded ends above `limit` (the
// top of the sheet), without pushing its first line under the file bar.
function revealAbove(range, limit, visibleTop) {
  const lines = lineRects(range);
  if (!lines.length) return;
  const shift = Math.min(lines.at(-1).bottom - limit, lines[0].top - visibleTop);
  if (shift > 0) document.getElementById('main').scrollTop += shift;
}

function highlightedHtml(label, ranges = []) {
  const merged = [];
  for (const [start, end] of [...ranges].sort((a, b) => a[0] - b[0])) {
    const previous = merged.at(-1);
    if (previous && start <= previous[1]) previous[1] = Math.max(previous[1], end);
    else merged.push([start, end]);
  }
  let offset = 0;
  let html = '';
  for (const [start, end] of merged) {
    html += esc(label.slice(offset, start)) + '<mark>' + esc(label.slice(start, end)) + '</mark>';
    offset = end;
  }
  return html + esc(label.slice(offset));
}

function setHighlight(index, {scroll = true} = {}) {
  const items = dom.codeSuggestions.querySelectorAll(':scope > .suggestion-item');
  if (items.length === 0) return;
  highlightIndex = (index + items.length) % items.length;
  Array.from(items).forEach((el, i) => {
    el.classList.toggle('active', i === highlightIndex);
  });
  dom.codeSave.disabled = false;
  // Keep the hint's room. Freed, it would lengthen the list, and a list
  // scrolled to its end would slide every row down under the pointer.
  dom.codeChoiceHint.style.visibility = 'hidden';
  if (scroll) items[highlightIndex].scrollIntoView({block: 'nearest'});
}

function chooseSuggestion(index) {
  const item = suggestionItems[index];
  if (!item) return;
  if (item.codeId) {
    popoverOnPick(item.codeId);
  } else {
    dom.codeInput.value = item.label;
    popoverOnPick();
  }
}

export function getCodeScopeId() {
  return codeScopeId;
}

export function getNewCodeColor() {
  return newCodeColor;
}

// Open a level of the codebook: list the codes inside `codeId` (null for the
// top level), and make anything typed next search and create there.
function setCodeScope(codeId) {
  codeScopeId = codeId;
  dom.codeInput.value = '';
  renderCodeSuggestions('');
  dom.codeSuggestions.scrollTop = 0;
  dom.codeInput.focus({preventScroll: true});
}

function scopeAncestry(codeId) {
  const chain = [];
  const seen = new Set();
  let current = getCodeById(codeId);
  while (current && !seen.has(current.id)) {
    seen.add(current.id);
    chain.unshift(current);
    current = current.parentId ? getCodeById(current.parentId) : null;
  }
  return chain;
}

// The trail back up from the open level: All codes › Parent › Code.
function renderCodeScope(scope) {
  const trail = dom.codeScope;
  trail.replaceChildren();
  trail.hidden = !scope;
  dom.codeInput.placeholder = scope ? `search or add under ${scope.name}…` : 'search or create a code…';
  dom.codeInput.setAttribute('aria-label',
    scope ? `Search or add a code under ${scope.name}` : 'Search or create a code');
  if (!scope) return;
  const levels = [{id: null, name: 'All codes'}, ...scopeAncestry(scope.id)];
  levels.forEach((level, i) => {
    if (i) {
      const separator = document.createElement('span');
      separator.className = 'code-scope-sep';
      separator.setAttribute('aria-hidden', 'true');
      separator.textContent = '›';
      trail.appendChild(separator);
    }
    if (level.id === scope.id) {
      const current = document.createElement('span');
      current.setAttribute('aria-current', 'location');
      current.innerHTML = `<span class="suggestion-swatch" style="background:${esc(String(getEffectiveColor(scope.id)))}"></span>`;
      current.append(level.name);
      trail.appendChild(current);
      return;
    }
    const button = document.createElement('button');
    button.type = 'button';
    button.textContent = level.name;
    // Keep the caret in the field under a mouse.
    button.addEventListener('mousedown', event => event.preventDefault());
    button.addEventListener('click', () => setCodeScope(level.id));
    trail.appendChild(button);
  });
}

const firstSegment = label => label.split('/').map(s => s.trim()).filter(Boolean)[0] || label;

// Whether committing `label` makes a new top-level code, the only kind with
// a color of its own.
function createsRoot(label) {
  if (codeScopeId) return false;
  const first = firstSegment(label).toLowerCase();
  return !state.codeTree.some(n => n.parentId === null && n.name.toLowerCase() === first);
}

// Color a not-yet-created code will get once committed, mirroring
// resolveCodeFromInput: nested codes inherit their root's color; a new
// top-level code gets the color picked for it, or a hashColor of its name.
function previewCreateColor(label) {
  if (codeScopeId) return getEffectiveColor(codeScopeId);
  const first = firstSegment(label);
  const existingRoot = state.codeTree.find(n =>
    n.parentId === null && n.name.toLowerCase() === first.toLowerCase());
  return existingRoot ? getEffectiveColor(existingRoot.id) : newCodeColor || hashColor(first);
}

// The palette for a new top-level code, under its create row. Each color
// counts the top-level codes already wearing it.
function renderNewCodePalette(current) {
  const usage = {};
  for (const root of getChildren(null)) {
    const color = getEffectiveColor(root.id);
    usage[color] = (usage[color] || 0) + 1;
  }
  const palette = document.createElement('div');
  palette.className = 'suggestion-palette';
  palette.setAttribute('role', 'group');
  palette.setAttribute('aria-label', 'Color for the new code');
  PALETTE.forEach((color, i) => {
    const swatch = document.createElement('button');
    swatch.type = 'button';
    swatch.className = 'palette-color';
    swatch.style.background = color;
    swatch.setAttribute('aria-pressed', String(color === current));
    const used = usage[color] || 0;
    swatch.title = used ? `Used by ${used} code${used > 1 ? 's' : ''}` : 'Not used yet';
    swatch.setAttribute('aria-label', `Color ${i + 1}: ${swatch.title.toLowerCase()}`);
    if (used) swatch.innerHTML = `<span class="cp-badge">${used}</span>`;
    swatch.addEventListener('click', () => {
      newCodeColor = color;
      paletteOpen = false;
      renderCodeSuggestions(dom.codeInput.value);
      // The color is for the code about to be created: make it the choice.
      setHighlight(suggestionItems.findIndex(item => item.isCreate));
      dom.codeInput.focus({preventScroll: true});
    });
    palette.appendChild(swatch);
  });
  // Keep the caret, and a phone's keyboard, in the field.
  palette.addEventListener('mousedown', event => event.preventDefault());
  return palette;
}

function renderCodeSuggestions(query) {
  const list = dom.codeSuggestions;
  list.innerHTML = '';
  suggestionItems = [];
  highlightIndex = -1;
  if (codeScopeId && !getCodeById(codeScopeId)) codeScopeId = null;
  const scope = codeScopeId ? getCodeById(codeScopeId) : null;
  renderCodeScope(scope);
  const q = query.trim();
  const childCounts = new Map();
  for (const node of state.codeTree) childCounts.set(node.parentId, (childCounts.get(node.parentId) || 0) + 1);

  let exact = null;
  let matchCount = 0;
  if (!q) {
    // Browsing: the open code itself, then the codes one level inside it.
    if (scope) suggestionItems.push({codeId: scope.id, label: scope.name, ranges: [], isScope: true});
    getChildren(codeScopeId).forEach(node =>
      suggestionItems.push({codeId: node.id, label: node.name, ranges: [], isChild: Boolean(scope)}));
  } else {
    // Inside a code, search below it, with paths that start there.
    const matches = searchCodes(scope ? getCodesUnder(scope.id) : state.codeTree, q);
    matchCount = matches.length;
    matches.slice(0, 8).forEach(entry =>
      suggestionItems.push({codeId: entry.node.id, label: entry.label, ranges: entry.ranges,
        nameStart: entry.path.at(-1).start, parentEnd: entry.path.at(-2)?.end ?? 0}));
    const exactPaths = matches.filter(entry => entry.exactPath);
    const exactNames = matches.filter(entry => entry.exactName);
    exact = exactPaths.length === 1 ? exactPaths[0] : exactNames.length === 1 ? exactNames[0] : null;
    if (!exact) suggestionItems.push({codeId: null, label: q, isCreate: true});
  }

  dom.codeSave.disabled = true;
  dom.codeChoiceHint.hidden = false;
  dom.codeChoiceHint.style.visibility = '';
  const verb = isTouch() ? 'tap' : 'click';
  dom.codeChoiceHint.textContent = q ? 'Choose a code, or select + Create new code.'
    : scope && !childCounts.get(scope.id) ? `Nothing under ${scope.name} yet. Type a name to add a code here.`
    : scope ? `Choose a code, or type a name to add one under ${scope.name}.`
    : state.codeTree.length ? `Choose a code, or ${verb} › to open it and add codes inside.`
    : 'Type a name to create a code.';
  if (suggestionItems.length === 0) {
    list.hidden = true;
    positionCodePopover();
    return;
  }

  suggestionItems.forEach((item, i) => {
    const el = document.createElement('div');
    el.className = 'suggestion-item';
    if (item.codeId) el.dataset.codeId = item.codeId;
    const color = item.codeId ? getEffectiveColor(item.codeId) : previewCreateColor(item.label);
    const swatch = `<span class="suggestion-swatch" style="background:${esc(String(color))}"></span>`;
    // Matching offsets refer to the full path. Keep the highlights attached to
    // their original text when showing the leaf name ahead of its ancestors.
    const part = (start, end) => highlightedHtml(item.label.slice(start, end),
      item.ranges.filter(([from, to]) => from < end && to > start)
        .map(([from, to]) => [Math.max(from, start) - start, Math.min(to, end) - start]));
    const label = item.isCreate
      ? `<span class="suggestion-create">${scope ? `+ Create under ${esc(getCodePathLabel(scope.id))}`
        : '+ Create new code'}</span><span class="suggestion-name">${esc(item.label)}</span>`
      : `<span class="suggestion-name">${part(item.nameStart ?? 0, item.label.length)}</span>`
        + (item.parentEnd ? `<span class="suggestion-path">${part(0, item.parentEnd)
          .replace(/ \/ /g, ' <span class="suggestion-sep">/</span> ')}</span>` : '');
    el.classList.toggle('is-create', Boolean(item.isCreate));
    el.classList.toggle('is-scope', Boolean(item.isScope));
    el.classList.toggle('is-child', Boolean(item.isChild));
    el.innerHTML = swatch + `<span class="suggestion-label">${label}</span>`;
    if (item.codeId && !item.isScope) {
      const name = getCodeById(item.codeId).name;
      const count = childCounts.get(item.codeId) || 0;
      const open = document.createElement('button');
      open.type = 'button';
      open.className = 'suggestion-open';
      open.innerHTML = (count ? `<span class="suggestion-count">${count}</span>` : '')
        + '<span aria-hidden="true">›</span>';
      open.title = count ? `Open ${name}: ${count} ${count === 1 ? 'code' : 'codes'} inside`
        : `Open ${name} to add a code inside it`;
      open.setAttribute('aria-label', open.title);
      // Act on click: under a mouse, the mousedown that closes the popover on
      // an outside press must still find this button in the document.
      open.addEventListener('click', () => setCodeScope(item.codeId));
      el.appendChild(open);
    }
    const offerColor = item.isCreate && createsRoot(item.label);
    if (offerColor) {
      const pick = document.createElement('button');
      pick.type = 'button';
      pick.className = 'suggestion-color';
      pick.innerHTML = `Color<span aria-hidden="true">${paletteOpen ? '▴' : '▾'}</span>`;
      pick.title = 'Choose a color for the new code';
      pick.setAttribute('aria-label', pick.title);
      pick.setAttribute('aria-expanded', String(paletteOpen));
      pick.addEventListener('click', () => {
        paletteOpen = !paletteOpen;
        renderCodeSuggestions(dom.codeInput.value);
        dom.codeSuggestions.querySelector('.suggestion-palette')?.scrollIntoView({block: 'nearest'});
        dom.codeInput.focus({preventScroll: true});
      });
      el.appendChild(pick);
    }
    el.addEventListener('mousedown', event => {
      event.preventDefault();
      if (!event.target.closest('.suggestion-open, .suggestion-color')) chooseSuggestion(i);
    });
    // Hover highlights under a mouse only. A tap sends its compatibility
    // mouseenter just before its click, and should change nothing in between.
    el.addEventListener('pointerenter', event => {
      if (event.pointerType === 'mouse') setHighlight(i, {scroll: false});
    });
    list.appendChild(el);
    if (offerColor && paletteOpen) list.appendChild(renderNewCodePalette(color));
  });
  list.hidden = false;
  positionCodePopover();
  if (exact) {
    const index = suggestionItems.findIndex(item => item.codeId === exact.node.id);
    if (index >= 0) setHighlight(index);
  } else if (q && matchCount === 0) {
    // A new name has only the create option; make it ready to accept.
    setHighlight(0);
  }
}

// Open the searchable code popover anchored to `rect`. `onPick` is invoked with
// the chosen existing codeId, or with no argument when the user committed free
// text (the handler then resolves/creates from the input value).
function openCodePopover({rect, range = null, anchorRange = null, initialText = '', onPick}) {
  cancelAnnotationResize();
  popoverOnPick = onPick;
  const lines = range ? lineRects(range) : [];
  // For an existing passage, use the line beside the clicked action. For a
  // fresh selection, the live caret range follows the end of the user's drag.
  const lineIndex = lines.reduce((best, line, i) =>
    Math.abs(line.top - rect.top) < Math.abs(lines[best].top - rect.top) ? i : best, 0);
  // The keyboard takes a moment to open and shrink the view: keep the
  // passage clear of the sheet until it has, then let the reader scroll.
  popoverAnchor = {rect: {left: rect.left, top: rect.top ?? rect.bottom, bottom: rect.bottom},
    range, anchorRange, lineIndex, file: state.currentFile, text: state.rawText,
    revealUntil: performance.now() + 1000};
  expectKeyboard();
  dom.popover.hidden = false;
  codeScopeId = null;
  newCodeColor = null;
  paletteOpen = false;
  dom.codeInput.value = initialText;
  renderCodeSuggestions(initialText);
  if (dom.popover.hidden) return;
  if (range && CSS.highlights) CSS.highlights.set('pending-code', new Highlight(range));
  dom.codeInput.focus({preventScroll: true});
  if (initialText) dom.codeInput.select();
}

function openPopoverForSpan({start, end, text, typeset}, rect, anchorRange = null) {
  const range = transcriptText.rangeFor(start, end);
  if (!range) return;
  // A selected word or short phrase makes a useful starting query. Keep the
  // whole passage unchanged, and leave longer passages ready for a code name.
  // A formula is no code name.
  const query = text.trim();
  openCodePopover({
    rect, range, anchorRange,
    initialText: anchorRange && !typeset && query.split(/\s+/).length <= 3 ? query : '',
    onPick: codeId => uiHandlers.onApplyCode(codeId)
  });
  if (!dom.popover.hidden) state.pendingSelection = {start, end, text: state.rawText.slice(start, end)};
}

// Open the same combobox to move an existing annotation to another code.
export function openMovePopover(annotationId, rect) {
  openCodePopover({
    rect,
    onPick: codeId => uiHandlers.onMoveAnnotation(annotationId, codeId)
  });
}

// Put a fresh selection on the clipboard, ready to paste into a code name.
// Browsers offer no clipboard over plain http (except localhost) and may refuse
// it; coding goes on without it.
function copySelectedText(text) {
  navigator.clipboard?.writeText(text.trim()).catch(() => {});
}

// The selection in the transcript as character offsets into rawText, or null.
function spanFromSelection() {
  if (state.currentFile === null || state.navigating) return null;
  const selection = window.getSelection();
  if (!selection || !selection.rangeCount || selection.isCollapsed || !selection.toString().trim()) {
    return null;
  }
  const range = selection.getRangeAt(0);
  if (!dom.textDisplay.contains(range.commonAncestorContainer)) {
    return null;
  }
  const span = transcriptText.spanFor(range);
  if (!span) {
    return null;
  }
  // A formula's typeset text is out of order (σ2 for σ²); its TeX reads true.
  // Neither makes a code name to start from.
  const text = span.math ? state.rawText.slice(span.start, span.end) : selection.toString();
  const typeset = span.math
    || [...dom.textDisplay.querySelectorAll('[data-math]')].some(formula => range.intersectsNode(formula));
  return {...span, typeset, text, selection, range};
}

// --- coding a finger's selection ---------------------------------------------
// A long press on iOS selects text with the system's own handles and never
// sends mouseup, so nothing would open the code popover. Once a selection made
// that way settles, a bar along the bottom of the transcript offers to code
// it. The bottom keeps it clear of the system's Copy menu and the handles,
// which sit next to the selection.

let barSpan = null;
let barPressed = false;
let selectionTimer = null;

function hideSelectionBar() {
  dom.selectionBar.hidden = true;
  barSpan = null;
}

function positionSelectionBar() {
  if (dom.selectionBar.hidden) return;
  const view = visibleViewport();
  const main = document.getElementById('main').getBoundingClientRect();
  const left = Math.max(main.left, view.left) + 12;
  const right = Math.min(main.right, view.right) - 12;
  dom.selectionBar.style.maxWidth = `${Math.max(0, right - left)}px`;
  const {width, height} = dom.selectionBar.getBoundingClientRect();
  dom.selectionBar.style.left = `${left + Math.max(0, (right - left - width) / 2)}px`;
  dom.selectionBar.style.top = `${Math.min(main.bottom, view.bottom) - height - 12}px`;
}

function updateSelectionBar() {
  const span = pointerKind() !== 'mouse' && dom.popover.hidden && !annotationResizer.active
    ? spanFromSelection() : null;
  if (!span) {
    // Tapping the bar can clear the selection before the tap's click arrives.
    if (barPressed) selectionTimer = setTimeout(updateSelectionBar, 300);
    else hideSelectionBar();
    return;
  }
  // The selection, not an earlier tap's card, is what the reader is on now.
  annotationInspector?.hide();
  barSpan = {start: span.start, end: span.end, text: span.text, typeset: span.typeset,
    file: state.currentFile, rawText: state.rawText};
  const preview = span.text.replace(/\s+/g, ' ').trim();
  const tapped = tappedSpan?.start === span.start && tappedSpan.end === span.end
    && transcriptText.widen(span.start, span.end);
  dom.selectionBarText.textContent = `“${preview.length > 40 ? `${preview.slice(0, 40).trimEnd()}…` : preview}”`
    + (tapped ? ' · tap again to widen' : '');
  dom.selectionBar.hidden = false;
  positionSelectionBar();
}

function codeBarSelection() {
  barPressed = false;
  const span = barSpan;
  hideSelectionBar();
  if (!span || span.file !== state.currentFile || span.rawText !== state.rawText || !dom.popover.hidden) return;
  const range = transcriptText.rangeFor(span.start, span.end);
  if (!range) return;
  // Drop the system selection, with its handles and menu; the popover's own
  // highlight shows the passage. Open right here, inside the tap: iOS raises
  // the keyboard only for a focus() that the tap itself causes.
  window.getSelection().removeAllRanges();
  const anchorRange = range.cloneRange();
  anchorRange.collapse(false);
  copySelectedText(span.text);
  openPopoverForSpan(span, anchorRange.getBoundingClientRect(), anchorRange);
}

// --- picking out part of an equation -----------------------------------------
// System handles are too coarse for one symbol in a formula, and browsers find
// no words in one to double-click. A tap on a symbol selects it, so the
// selection bar offers to code it, and each tap inside the selection widens
// it: σ, σ², the fraction, the whole formula, then σ again. With a mouse, a
// double click selects the symbol and each further quick click widens it.
// A tap on coded math opens its card, as on text, unless a selection in that
// formula is already being refined.

let mathTap = null;
let tappedSpan = null;

const holds = (outer, inner) => Boolean(outer) && outer.start <= inner.start && outer.end >= inner.end;

function widenOrPick(tapped, refining) {
  return (holds(refining, tapped) && transcriptText.widen(refining.start, refining.end)) || tapped;
}

function selectMath(span) {
  const range = transcriptText.rangeFor(span.start, span.end);
  if (!range) return false;
  tappedSpan = span;
  const selection = window.getSelection();
  selection.removeAllRanges();
  selection.addRange(range);
  return true;
}

function tapMath(target) {
  const tapped = transcriptText.mathUnitAt(target);
  if (!tapped) return false;
  const current = spanFromSelection();
  const refining = current?.math ? current : null;
  if (target.closest('.coded[data-ids]') && !holds(refining, tapped)) return false;
  return selectMath(widenOrPick(tapped, refining));
}

function bindMathPicking() {
  const display = dom.textDisplay;
  display.addEventListener('mousedown', event => {
    if (isTouch() || event.button !== 0 || event.detail < 2 || annotationResizer.active
        || state.currentFile === null || state.navigating) return;
    const tapped = event.target.closest?.('[data-math]') && transcriptText.mathUnitAt(event.target);
    if (!tapped) return;
    // In place of the browser's own word selection. The mouseup that follows
    // opens the popover on it, as for a word.
    event.preventDefault();
    selectMath(event.detail > 2 ? widenOrPick(tapped, tappedSpan) : tapped);
  });
  display.addEventListener('touchstart', event => {
    const [touch] = event.touches;
    mathTap = event.touches.length === 1 && event.target.closest?.('[data-math]')
      ? {x: touch.clientX, y: touch.clientY, time: event.timeStamp, target: event.target} : null;
  }, {passive: true});
  display.addEventListener('touchmove', event => {
    const [touch] = event.touches;
    if (mathTap && Math.hypot(touch.clientX - mathTap.x, touch.clientY - mathTap.y) > 10) mathTap = null;
  }, {passive: true});
  display.addEventListener('touchcancel', () => { mathTap = null; });
  display.addEventListener('touchend', event => {
    const tap = mathTap;
    mathTap = null;
    // A long press is the system's own selection; leave it be.
    if (!tap || event.timeStamp - tap.time > 500 || annotationResizer.active || !dom.popover.hidden
        || state.currentFile === null || state.navigating) return;
    // Cancelling the tap keeps the system from clearing the new selection
    // and from sending the click that would open a card.
    if (tapMath(tap.target)) event.preventDefault();
  });
}

function setupAnnotationInspector() {
  if (annotationInspector) return;
  annotationInspector = createAnnotationInspector({
    textDisplay: dom.textDisplay,
    transcriptText,
    main: document.getElementById('main'),
    fileBar: dom.fileBar,
    isResizing: () => annotationResizer.active || !dom.popover.hidden,
    onInspect: () => {
      hidePopover();
      state.pendingSelection = null;
    },
    onLocate: id => uiHandlers.onLocateCoding(id),
    onResize: beginAnnotationResize,
    onMove: openMovePopover,
    onAddCode: (annotation, rect) => openPopoverForSpan(annotation, rect),
    onRemove: id => uiHandlers.onDeleteAnnotation(id),
    notesOn: notes.on,
    canAddNotes: notes.available,
    onOpenNotes: (span, rect, options) => notes.open(span, rect, options)
  });
}

export function bindUiEvents(handlers) {
  uiHandlers = handlers;
  setupAnnotationInspector();
  bindMathPicking();
  window.addEventListener('resize', positionCodePopover);
  window.addEventListener('resize', positionSelectionBar);
  // The iOS keyboard resizes and pans only the visual viewport.
  window.visualViewport?.addEventListener('resize', positionCodePopover);
  window.visualViewport?.addEventListener('scroll', positionCodePopover);
  window.visualViewport?.addEventListener('resize', positionSelectionBar);
  window.visualViewport?.addEventListener('scroll', positionSelectionBar);
  document.addEventListener('scroll', event => {
    if (dom.popover.hidden || dom.popover.contains(event.target)) return;
    if (event.target === document || document.getElementById('main').contains(event.target)) {
      // Move with the passage, and dismiss once its anchor leaves the viewport.
      if (popoverAnchor?.range) positionCodePopover();
      else hidePopover();
    }
  }, true);
  const layoutObserver = new ResizeObserver(positionCodePopover);
  layoutObserver.observe(dom.textDisplay);
  layoutObserver.observe(document.getElementById('main'));
  // The keyboard shortens the code list: keep the name being typed in it.
  new ResizeObserver(() => {
    if (document.activeElement?.matches('.code-rename-input')) revealInCodes(document.activeElement);
  }).observe(document.getElementById('codes-panel'));
  document.getElementById('main').addEventListener('readingchange', positionCodePopover);
  dom.textDisplay.addEventListener('mouseup', () => {
    // A finger's selection goes through the selection bar instead.
    if (isTouch()) return;
    requestAnimationFrame(() => {
      if (state.currentFile === null || state.navigating) return;
      if (annotationResizer.active) {
        annotationResizer.useSelection();
        return;
      }
      const span = spanFromSelection();
      if (!span) return;
      const anchorRange = transcriptText.rangeFor(span.start, span.end);
      if (!anchorRange) return;
      anchorRange.collapse(span.selection.focusNode === span.range.startContainer
        && span.selection.focusOffset === span.range.startOffset);
      copySelectedText(span.text);
      openPopoverForSpan(span, anchorRange.getBoundingClientRect(), anchorRange);
    });
  });
  document.addEventListener('selectionchange', () => {
    clearTimeout(selectionTimer);
    selectionTimer = setTimeout(updateSelectionBar, 150);
  });
  dom.selectionCode.addEventListener('pointerdown', () => { barPressed = true; });
  dom.selectionCode.addEventListener('pointercancel', () => { barPressed = false; });
  dom.selectionCode.addEventListener('pointerup', () => {
    setTimeout(() => { barPressed = false; }, 500);
  });
  dom.selectionCode.addEventListener('click', codeBarSelection);

  dom.codeSave.addEventListener('click', () => {
    if (highlightIndex >= 0) chooseSuggestion(highlightIndex);
  });
  dom.codeInput.addEventListener('input', () => {
    renderCodeSuggestions(dom.codeInput.value);
  });
  dom.codeInput.addEventListener('keydown', event => {
    // Tab opens the highlighted code (or the first one listed) to work
    // inside it; Backspace in an empty field goes back up a level.
    const openable = highlightIndex >= 0 ? suggestionItems[highlightIndex]
      : suggestionItems.find(item => item.codeId && !item.isScope);
    if (event.key === 'Tab' && !event.shiftKey && openable?.codeId && !openable.isScope) {
      event.preventDefault();
      setCodeScope(openable.codeId);
    } else if (event.key === 'Backspace' && codeScopeId && !dom.codeInput.value) {
      event.preventDefault();
      setCodeScope(getCodeById(codeScopeId)?.parentId ?? null);
    } else if (event.key === 'ArrowDown') {
      event.preventDefault();
      setHighlight(highlightIndex + 1);
    } else if (event.key === 'ArrowUp') {
      event.preventDefault();
      setHighlight(highlightIndex < 0 ? suggestionItems.length - 1 : highlightIndex - 1);
    } else if (event.key === 'Enter') {
      event.preventDefault();
      dom.codeSave.click();
    } else if (event.key === 'Escape') {
      hidePopover();
      state.pendingSelection = null;
    }
  });

  onPress(document, event => {
    if (!dom.popover.hidden && !dom.popover.contains(event.target)) {
      hidePopover();
      state.pendingSelection = null;
    }
    if (!dom.colorPicker.hidden && !dom.colorPicker.contains(event.target)) {
      hideColorPicker();
      state.pickerTarget = null;
    }
  });

  dom.pruneButton.addEventListener('click', handlers.onPruneEmptyCodes);
  dom.addCodeButton.addEventListener('click', handlers.onAddEmptyCode);
  dom.collapseCodesButton.addEventListener('click', () => {
    handlers.onToggleAllCodes(dom.collapseCodesButton.dataset.action === 'expand');
  });
  dom.usedCodesButton.addEventListener('click', () => handlers.onShowUsedCodes(!state.usedCodesOnly));
  dom.codeSearch.addEventListener('input', handlers.onSearchCodes);
  dom.codeSearch.addEventListener('keydown', event => {
    if (event.key === 'Escape') {
      event.preventDefault();
      dom.codeSearch.value = '';
      handlers.onSearchCodes();
    }
  });
  dom.codeSearchClear.addEventListener('click', () => {
    dom.codeSearch.value = '';
    handlers.onSearchCodes();
    dom.codeSearch.focus();
  });
}

// Coded through at least this share of the transcript counts as mostly coded.
// Interviews end in wrap-up talk nobody codes: the finished ones here stop
// at 95-100%, so a file short of this is still being worked through.
const MOSTLY_CODED = 0.8;

const CODING_LABELS = {
  none: 'Not coded',
  started: 'Being coded',
  mostly: 'Mostly coded'
};

function codingState(coding) {
  if (!coding || !(coding.count > 0)) return 'none';
  return coding.through >= MOSTLY_CODED ? 'mostly' : 'started';
}

// A pie that fills as coding moves down the transcript: hollow, a wedge, solid.
// Shape alone tells the three states apart; color only reinforces them.
function progressIcon(codingStatus, through) {
  let fill = '';
  if (codingStatus === 'mostly') {
    fill = '<circle cx="8" cy="8" r="4.5" fill="currentColor"/>';
  } else if (codingStatus === 'started') {
    // Kept off both ends so a sliver of progress shows and partial never reads as full.
    const angle = Math.min(Math.max(through, 0.08), 0.9) * 2 * Math.PI;
    const x = (8 + 4.5 * Math.sin(angle)).toFixed(2);
    const y = (8 - 4.5 * Math.cos(angle)).toFixed(2);
    fill = `<path d="M8 8V3.5A4.5 4.5 0 ${angle > Math.PI ? 1 : 0} 1 ${x} ${y}Z" fill="currentColor"/>`;
  }
  return `<svg class="file-progress file-progress-${codingStatus}" viewBox="0 0 16 16" width="13" height="13" aria-hidden="true">`
    + `<circle cx="8" cy="8" r="6.6" fill="none" stroke="currentColor" stroke-width="1.4"/>${fill}</svg>`;
}

function fileSummary(codingStatus, coding, change) {
  const lines = [];
  if (codingStatus === 'none') {
    lines.push('Not coded yet');
  } else {
    const count = `${coding.count} coding${coding.count === 1 ? '' : 's'}`;
    lines.push(`${CODING_LABELS[codingStatus]}: through ${Math.round(coding.through * 100)}% of the transcript (${count})`);
  }
  if (change) {
    const what = change.kind === 'correction' ? 'Transcript correction' : 'Coding';
    const when = new Date(change.ts).toLocaleString(undefined, {dateStyle: 'medium', timeStyle: 'short'});
    lines.push(`Last change: ${what}${change.by ? ` by ${change.by}` : ''}, ${when}`);
  }
  return lines.join('\n');
}

let lastSelectedFile;

export function renderFiles(files, onFileSelect, onImport) {
  // The list is rebuilt after every save; keep the reader's place in it.
  const scroller = dom.fileList.parentElement;
  const scrollTop = scroller.scrollTop;
  const folded = new Set([...dom.fileList.querySelectorAll('details:not([open])')]
    .map(item => item.dataset.path));
  dom.fileList.replaceChildren();
  const folders = new Map([['', dom.fileList]]);

  function folderFor(parts) {
    let parent = dom.fileList;
    let path = '';
    for (const part of parts) {
      path = path ? `${path}/${part}` : part;
      if (!folders.has(path)) {
        const folder = document.createElement('details');
        folder.dataset.path = path;
        folder.open = !folded.has(path) || (lastSelectedFile !== state.currentFile
          && state.currentFile?.startsWith(path + '/'));
        const summary = document.createElement('summary');
        summary.textContent = part;
        summary.title = path;
        folder.append(summary);
        parent.append(folder);
        folders.set(path, folder);
      }
      parent = folders.get(path);
    }
    return parent;
  }

  files.forEach(file => {
    // /api/files returns {name, tx, audioAvailable, coding, lastChange};
    // tolerate bare strings too.
    const fileName = typeof file === 'string' ? file : file.name;
    const parts = fileName.split('/');
    const leaf = parts.pop();
    const parent = folderFor(parts);
    if (file.needsImport) {
      const button = document.createElement('button');
      button.className = 'file-item import-pdf';
      button.textContent = `Import ${leaf}`;
      button.title = `Extract text from ${fileName} for coding`;
      button.onclick = () => onImport(fileName, button);
      parent.append(button);
      return;
    }
    const hasTranscript = typeof file === 'string' ? false : Boolean(file.tx);
    const coding = typeof file === 'string' ? null : file.coding;
    const change = typeof file === 'string' ? null : file.lastChange;
    const codingStatus = codingState(coding);
    const element = document.createElement('div');
    element.className = 'file-item';
    element.dataset.coding = codingStatus;
    element.title = fileSummary(codingStatus, coding, change);
    element.innerHTML = progressIcon(codingStatus, coding?.through ?? 0);
    const label = document.createElement('span');
    label.className = 'file-name';
    label.textContent = file.pdf ? leaf.slice(0, -3) + '.pdf' : leaf;
    label.title = fileName;
    const status = document.createElement('span');
    status.className = 'visually-hidden';
    status.textContent = `, ${CODING_LABELS[codingStatus].toLowerCase()}`;
    element.append(label, status);
    if (change) {
      const meta = document.createElement('span');
      meta.className = 'file-meta';
      meta.textContent = [change.by, timeAgo(change.ts)].filter(Boolean).join(' · ');
      element.appendChild(meta);
    }
    element.classList.toggle('active', fileName === state.currentFile);
    if (hasTranscript) {
      const badge = document.createElement('span');
      badge.className = 'file-audio-badge';
      badge.classList.toggle('file-audio-available', Boolean(file.audioAvailable));
      badge.textContent = '♪';
      badge.title = file.audioAvailable
        ? 'Audio available — open to verify'
        : 'Audio missing on this computer — transcript editing is available';
      badge.setAttribute('aria-label', badge.title);
      element.appendChild(badge);
    }
    if (file.pdf) {
      const link = document.createElement('a');
      link.href = apiUrl('/api/pdf?name=' + encodeURIComponent(fileName));
      link.textContent = 'PDF ↓';
      link.title = 'Download original PDF';
      link.download = label.textContent;
      link.onclick = event => event.stopPropagation();
      element.append(link);
    }
    element.onclick = () => onFileSelect(fileName);
    parent.appendChild(element);
  });
  lastSelectedFile = state.currentFile;
  scroller.scrollTop = scrollTop;
}

export function figureSources() {
  return transcriptText.figureSources();
}

export function renderText() {
  cancelAnnotationResize();
  const valid = state.annotations
    .filter(annotation => getCodeById(annotation.codeId))
    .filter(annotation => (
      typeof annotation.start === 'number'
      && annotation.start >= 0
      && annotation.end <= state.rawText.length
      && annotation.start < annotation.end
    ))
    .sort((a, b) => a.start - b.start || b.end - a.end || a.id.localeCompare(b.id));

  const lanes = annotationColorLanes(valid);
  // Reserve the same painting space throughout the transcript so continuing
  // colors stay aligned across fragments and wrapped lines.
  document.getElementById('main').style.setProperty('--annotation-stack-height', `${lanes.count * 2}px`);

  // Split annotations into non-overlapping segments at every boundary point
  const cuts = new Set();
  for (const a of valid) { cuts.add(a.start); cuts.add(a.end); }
  const boundaries = [...cuts].sort((a, b) => a - b);

  const groups = [];
  for (let i = 0; i < boundaries.length - 1; i++) {
    const s = boundaries[i], e = boundaries[i + 1];
    const covering = valid.filter(a => a.start <= s && a.end >= e);
    if (covering.length) {
      groups.push({start: s, end: e, annotations: covering});
    }
  }

  transcriptText.render(state.rawText, groups, annotations => {
    const mark = document.createElement('span');
    const titles = annotations.map(a => getCodePathLabel(a.codeId));
    mark.className = 'coded';
    mark.tabIndex = 0;
    mark.setAttribute('role', 'button');
    mark.setAttribute('aria-haspopup', 'dialog');
    mark.setAttribute('aria-expanded', 'false');
    mark.setAttribute('aria-controls', 'annotation-card');
    mark.setAttribute('aria-label', `Inspect coding: ${titles.join('; ')}`);
    mark.dataset.id = annotations[0].id;
    mark.dataset.ids = annotations.map(a => a.id).join(' ');
    mark.dataset.title = titles.join('\n');
    mark.style.cssText = buildSpanStyle(annotations, lanes);
    return mark;
  }, state.currentFile, state.currentFileHasPdf);
  notes.redraw();
}

// --- keeping your place -----------------------------------------------------
// Verification and coding exchange source Markdown offsets (see place.js).

// The file bar is pinned over the text, so the first line you can actually
// read starts below it.
function readingLineHere() {
  return readingLine(dom.fileBar.hidden ? null : dom.fileBar);
}

// The .md offset of the first character still on screen, or null when there is
// no transcript showing.
export function readingOffset() {
  if (dom.textDisplay.hidden || !state.rawText) {
    return null;
  }
  const runs = transcriptText.runs;
  if (!runs.length) {
    return null;
  }
  const y = readingLineHere();
  // Text nodes are in document order, so their bottoms only grow down the
  // page: binary search rather than walk a transcript's worth of rects.
  // See PAST: a line that only just reaches the reading line is above it.
  let lo = 0;
  let hi = runs.length - 1;
  while (lo < hi) {
    const mid = (lo + hi) >> 1;
    const {node, math} = runs[mid];
    const bottom = math ? math.getBoundingClientRect().bottom : bottomOf(node, 0, node.length);
    if (bottom > y + PAST) {
      hi = mid;
    } else {
      lo = mid + 1;
    }
  }
  if (runs[lo].math) return runs[lo].start;
  const {node} = runs[lo];
  const from = firstVisibleIndex(node, y);
  return transcriptText.offsetAt(node, from, 'start');
}

// Flash the .md text between two offsets: the words the other view was showing.
export function markOffsets(start, end) {
  if (dom.textDisplay.hidden) return;
  const range = transcriptText.rangeFor(start, end);
  if (range) markPlace(lineRects(range));
}

export function characterTop(offset) {
  if (typeof offset !== 'number' || dom.textDisplay.hidden) return null;
  const range = transcriptText.characterAt(offset);
  return range?.getBoundingClientRect().top ?? null;
}

export function scrollToOffset(offset, top) {
  const current = characterTop(offset);
  if (current === null) return;
  if (top != null) document.getElementById('main').scrollTop += current - top;
  else placeAt(current, readingLineHere(), dom.textDisplay);
}

// Where the passage being selected or coded starts, or null.
export function workOffset() {
  if (dom.textDisplay.hidden) return null;
  if (state.pendingSelection) return state.pendingSelection.start;
  const selection = window.getSelection();
  if (!selection?.rangeCount || selection.isCollapsed) return null;
  const range = selection.getRangeAt(0);
  if (!dom.textDisplay.contains(range.commonAncestorContainer)) return null;
  return transcriptText.spanFor(range)?.start ?? null;
}

// After the text rewraps, bring back what the reader is working on if that left
// it off screen: the passage being coded, the selection, or the tapped coding.
export function revealWork() {
  if (dom.textDisplay.hidden) return;
  let rect;
  if (!dom.popover.hidden) {
    if (!popoverAnchor?.range) return;
    rect = popoverAnchorRect();
    // The sheet has a new height too: keep the passage clear of it again.
    popoverAnchor.revealUntil = performance.now() + 1000;
  } else if (!dom.selectionBar.hidden) {
    const range = barSpan && transcriptText.rangeFor(barSpan.start, barSpan.end);
    rect = range && lineRects(range)[0];
  } else {
    const coded = dom.textDisplay.querySelector('.coded[aria-expanded="true"]');
    rect = coded?.getClientRects()[0];
  }
  if (!rect) return;
  const main = document.getElementById('main');
  const top = readingLineHere();
  const bottom = Math.min(main.getBoundingClientRect().bottom, visibleViewport().bottom) - 8;
  if (rect.top < top) main.scrollTop -= top - rect.top;
  else if (rect.bottom > bottom) main.scrollTop += Math.min(rect.bottom - bottom, rect.top - top);
}

// Match full paths so a parent name also finds its descendants. Keep ancestors
// visible to give each match context, without changing saved collapse choices.
function sidebarSearch(tree, query) {
  const visibleIds = new Set();
  const nameHighlights = new Map();
  for (const match of searchCodes(tree, query)) {
    for (const {node, start, end} of match.path) {
      visibleIds.add(node.id);
      const ranges = nameHighlights.get(node.id) || [];
      for (const [from, to] of match.ranges) {
        if (from < end && to > start) ranges.push([Math.max(from, start) - start, Math.min(to, end) - start]);
      }
      nameHighlights.set(node.id, ranges);
    }
  }
  return {visibleIds, nameHighlights};
}

function codeSearchResults(tree) {
  const query = dom.codeSearch.value.trim().toLowerCase();
  return query ? sidebarSearch(tree, query) : {visibleIds: null, nameHighlights: new Map()};
}

let lastSidebarHandlers = null;

// The codebook map fills the main pane while nothing else does: no
// transcript, no code's passages, and no status (loading, or an error).
function syncCodebookMap(handlers, search) {
  const show = state.currentFile === null && state.currentOverviewCode === null
    && !dom.openStatus.textContent;
  dom.codebookMap.hidden = !show;
  if (show) renderCodebookMap(dom.codebookMap, {handlers, ...search});
}

export function refreshCodebookMap() {
  if (lastSidebarHandlers) {
    syncCodebookMap(lastSidebarHandlers, codeSearchResults(state.overviewCodeTree));
  }
}

// The codes applied in the open document, with the ancestors that place them.
function usedCodeIds(grouped) {
  const used = new Set();
  for (const codeId of grouped.keys()) {
    let node = getCodeById(codeId);
    while (node && !used.has(node.id)) {
      used.add(node.id);
      node = node.parentId ? getCodeById(node.parentId) : null;
    }
  }
  return used;
}

function showNoCodes(text, handlers) {
  const message = document.createElement('div');
  message.className = 'code-search-empty';
  message.setAttribute('role', 'status');
  message.textContent = text;
  dom.codeList.replaceChildren(message);
  if (!state.usedCodesOnly || state.currentFile === null) return;
  const all = document.createElement('button');
  all.type = 'button';
  all.className = 'show-all-codes';
  all.textContent = dom.codeSearch.value.trim() ? 'Search all codes' : 'Show all codes';
  all.addEventListener('click', () => handlers.onShowUsedCodes(false));
  dom.codeList.append(all);
}

export function renderSidebar(handlers) {
  lastSidebarHandlers = handlers;
  documentPassages.refresh();
  dom.pruneButton.hidden = state.currentFile !== null;
  dom.usedCodesButton.hidden = state.currentFile === null;
  dom.usedCodesButton.setAttribute('aria-pressed', String(state.usedCodesOnly));
  const grouped = state.currentFile === null ? null : annotationsByCodeId();
  const usedIds = grouped && state.usedCodesOnly ? usedCodeIds(grouped) : null;
  const tree = state.currentFile === null ? state.overviewCodeTree
    : usedIds ? state.codeTree.filter(node => usedIds.has(node.id)) : state.codeTree;
  const search = codeSearchResults(tree);
  syncCodebookMap(handlers, search);
  const branchIds = new Set(tree.filter(node => node.parentId !== null).map(node => node.parentId));
  const expand = !dom.codeSearch.value.trim() && branchIds.size > 0
    && [...branchIds].every(id => state.collapsed.has(id));
  const toggleLabel = expand ? 'Expand all codes' : 'Collapse all codes';
  dom.collapseCodesButton.dataset.action = expand ? 'expand' : 'collapse';
  dom.collapseCodesButton.title = toggleLabel;
  dom.collapseCodesButton.setAttribute('aria-label', toggleLabel);
  dom.collapseCodesButton.disabled = branchIds.size === 0;
  if (state.currentFile === null && state.overviewCodeTree.length === 0) {
    dom.codeList.innerHTML = '<div style="color:#aaa;font-size:12px">No codes yet.</div>';
    return;
  }

  if (state.currentFile !== null && state.codeTree.length === 0) {
    dom.codeList.innerHTML = '<div style="color:#aaa;font-size:12px">No codes yet.<br>Select text to begin.</div>';
    return;
  }

  dom.codeList.innerHTML = '';
  const {visibleIds, nameHighlights} = search;
  if (visibleIds && visibleIds.size === 0) {
    showNoCodes(usedIds ? 'No matching codes used here.' : 'No matching codes.', handlers);
    return;
  }

  if (state.currentFile === null) {
    function overviewSubtreeCount(nodeId) {
      let total = state.overviewCountsById.get(nodeId) || 0;
      getOverviewChildren(nodeId).forEach(child => {
        total += overviewSubtreeCount(child.id);
      });
      return total;
    }

    // Render visible children with gaps indexed into the full sibling list,
    // including codes hidden by search. The leading gap allows insertion at
    // the very beginning.
    function renderOverviewChildren(container, parentId, depth) {
      const children = getOverviewChildren(parentId);
      let rendered = 0;
      children.forEach((child, i) => {
        const childGroup = makeOverviewGroup(child, depth);
        if (!childGroup) {
          return;
        }
        container.appendChild(makeGapDropTarget(rendered === 0 ? 0 : i, parentId, handlers, depth, true));
        container.appendChild(childGroup);
        rendered += 1;
      });
      if (rendered > 0) {
        container.appendChild(makeGapDropTarget(children.length, parentId, handlers, depth, true));
      }
    }

    function makeOverviewGroup(node, depth) {
      if (visibleIds && !visibleIds.has(node.id)) {
        return null;
      }
      const subtreeTotal = overviewSubtreeCount(node.id);

      const group = document.createElement('div');
      group.className = 'code-group';
      group.dataset.codeId = node.id;

      const children = getOverviewChildren(node.id);
      const isRenaming = state.renamingCodeId === node.id;
      const label = document.createElement('div');
      label.className = 'code-label' + (node.id === state.currentOverviewCode ? ' ov-selected' : '')
        + (isRenaming ? ' editing' : '');
      label.style.paddingLeft = `${depth * TREE_INDENT_PX}px`;
      label.style.cursor = 'pointer';
      label.addEventListener('click', () => handlers.onToggleOverview(node.id));
      if (!isRenaming) attachOverviewDragHandlers(label, node, handlers);

      const toggle = document.createElement('span');
      if (children.length > 0) {
        const isCollapsed = !visibleIds && state.collapsed.has(node.id);
        toggle.className = 'tree-toggle';
        toggle.textContent = isCollapsed ? '▸' : '▾';
        if (visibleIds) toggle.title = 'Expanded while searching';
        toggle.addEventListener('click', event => {
          event.stopPropagation();
          if (visibleIds) return;
          if (state.collapsed.has(node.id)) {
            state.collapsed.delete(node.id);
          } else {
            state.collapsed.add(node.id);
          }
          renderSidebar(handlers);
        });
      } else {
        toggle.className = 'tree-spacer';
      }
      label.appendChild(toggle);

      label.appendChild(makeSwatch(node, handlers));
      label.appendChild(makeCodeName(node, depth, handlers, nameHighlights.get(node.id)));

      const countElement = document.createElement('span');
      countElement.className = 'code-count';
      countElement.textContent = subtreeTotal;
      label.appendChild(countElement);
      appendCodeActions(label, node, handlers);

      group.appendChild(label);
      if (visibleIds || !state.collapsed.has(node.id)) {
        renderOverviewChildren(group, node.id, depth + 1);
      }

      return group;
    }

    renderOverviewChildren(dom.codeList, null, 0);
    return;
  }

  if (usedIds && !usedIds.size) {
    showNoCodes('No codes used in this document yet.', handlers);
    return;
  }
  const roots = getChildren(null);
  roots.forEach((root, i) => {
    const group = makeCodeGroup(root, grouped, 0, handlers, visibleIds, nameHighlights, usedIds);
    if (!group) return;
    dom.codeList.appendChild(makeGapDropTarget(i, null, handlers));
    dom.codeList.appendChild(group);
  });
  dom.codeList.appendChild(makeGapDropTarget(roots.length, null, handlers));
}

export function showMainContent() {
  dom.emptyState.hidden = true;
  dom.codebookMap.hidden = true;
}

export function showOverviewLoading() {
  cancelAnnotationResize();
  dom.emptyState.hidden = true;
  dom.codebookMap.hidden = true;
  dom.textDisplay.innerHTML = '<div class="instance-list"><p style="color:#aaa;font-size:13px">Loading…</p></div>';
}

export function clearOverview() {
  cancelAnnotationResize();
  dom.textDisplay.innerHTML = '';
  dom.emptyState.hidden = false;
  refreshCodebookMap();
}

export function openColorPicker(codeId, anchorElement, onApplyColor) {
  const overview = state.currentFile === null;
  const node = overview ? state.overviewById.get(codeId) : getCodeById(codeId);
  const effectiveColor = overview ? getOverviewEffectiveColor : getEffectiveColor;
  if (!node || node.parentId !== null) {
    return;
  }

  state.pickerTarget = codeId;
  dom.cpTitle.textContent = node.name;

  const roots = overview ? getOverviewChildren(null) : getChildren(null);
  const usage = {};
  roots.filter(root => root.id !== codeId).forEach(root => {
    const color = effectiveColor(root.id);
    usage[color] = (usage[color] || 0) + 1;
  });

  const current = effectiveColor(codeId);
  dom.cpGrid.innerHTML = '';
  PALETTE.forEach(color => {
    const element = document.createElement('div');
    element.className = 'cp-color' + (color === current ? ' active' : '');
    element.style.background = color;
    if (usage[color]) {
      element.innerHTML = `<span class="cp-badge">${usage[color]}</span>`;
    }
    element.title = usage[color]
      ? `Shared by ${usage[color]} other code${usage[color] > 1 ? 's' : ''}`
      : '';
    element.addEventListener('click', () => onApplyColor(color));
    dom.cpGrid.appendChild(element);
  });

  const sameColor = roots.filter(root => root.id !== codeId && effectiveColor(root.id) === current);
  if (sameColor.length > 0) {
    dom.cpBulk.hidden = false;
    dom.cpBulkCheck.checked = false;
    dom.cpBulkText.textContent = `Also change ${sameColor.length} code${sameColor.length > 1 ? 's' : ''} with same color`;
  } else {
    dom.cpBulk.hidden = true;
  }

  dom.colorPicker.hidden = false;
  const rect = anchorElement.getBoundingClientRect();
  const pickerWidth = dom.colorPicker.offsetWidth || 148;
  const pickerHeight = dom.colorPicker.offsetHeight || 110;
  const view = visibleViewport();
  let left = rect.right + 8;
  if (left + pickerWidth > view.right - 8) {
    left = rect.left - pickerWidth - 8;
  }
  let top = rect.top - 4;
  if (top + pickerHeight > view.bottom - 8) {
    top = view.bottom - pickerHeight - 8;
  }
  dom.colorPicker.style.left = `${Math.max(view.left + 8, left)}px`;
  dom.colorPicker.style.top = `${Math.max(view.top + 8, top)}px`;
}

export function shouldApplyColorInBulk() {
  return !dom.cpBulk.hidden && dom.cpBulkCheck.checked;
}

export function getCodeInputValue() {
  return dom.codeInput.value.trim();
}

export function hidePopover() {
  dom.popover.hidden = true;
  document.getElementById('main').classList.remove('code-sheet-open');
  popoverAnchor = null;
  codeScopeId = null;
  newCodeColor = null;
  paletteOpen = false;
  state.pendingSelection = null;
  CSS.highlights?.delete('pending-code');
  dom.codeSuggestions.hidden = true;
  dom.codeSuggestions.innerHTML = '';
  suggestionItems = [];
  highlightIndex = -1;
}

export function hideColorPicker() {
  dom.colorPicker.hidden = true;
}

export function showSaveStatus(message, error = false, persistent = false) {
  dom.saveStatus.textContent = message;
  dom.saveStatus.className = error ? 'error' : '';
  clearTimeout(dom.saveStatus._timer);
  if (persistent) return;
  dom.saveStatus._timer = setTimeout(() => {
    dom.saveStatus.textContent = '';
    dom.saveStatus.className = '';
  }, 2000);
}
