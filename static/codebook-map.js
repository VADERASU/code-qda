// While no transcript is open, the main pane shows the shared codebook across
// its whole width, in one of two views:
//
//   grid     every category is a card, and the cards flow down and across in
//            columns. Each card lists its codes, indented, over a bar for how
//            much each holds. For reading the whole codebook and reshaping it.
//   treemap  nested tiles whose area follows coded passages (or the number of
//            codes): where the coding went, at a glance. Branches too small to
//            open show how many codes they hold; zoom in to see them, with the
//            codes already in view keeping their places. Tiles go largest first, or grouped by color in the palette's order. A
//            phone lays them in rows of tiles big enough to read and tap, with
//            the smallest codes one tap away under Other; a tile still draws
//            the codes inside it, and opens as a whole, with those codes where
//            they were.
//
// Both edit through the sidebar's overview handlers, so every view saves the
// same way and is redrawn from the same state after every change. Folding and
// zoom belong to the map, apart from the sidebar's: the sidebar is for finding
// one code, the map for seeing the codebook's shape.

import {h} from './dom.js';
import {openExportDialog} from './export.js';
import {isTouch} from './touch.js';
import {state, compareColors, getOverviewChildren, getOverviewEffectiveColor, overviewIsDescendant} from './state.js';

const ALL = '';           // the synthetic root: drop a code here to make it top-level
const PREFS_KEY = 'code-qda.codebook-map';
const VIEWS = ['treemap', 'grid'];
const SIZES = {passages: 'Coded passages', codes: 'Number of codes'};
const ARRANGEMENTS = {size: 'Largest first', color: 'By color'};

// Treemap geometry, in px.
const TILE_HEADER = 20;   // the label strip of a tile that shows its children
const TILE_PAD = 3;       // between a parent's edge and its children
const MIN_CHILD_HEIGHT = 24;
const MIN_CHILD_AREA = 1600; // a branch opens only if its children average this much
const LABEL_LINE = 15;    // a label's line height, as in the stylesheet
const COMPACT_LABEL_LINE = 13;
const LABEL_INSET = 2;    // horizontal room between a tile border and its label
const LABEL_BLOCK_INSET = 1;
const LABEL_GAP = 4;      // between the name and its accessories
const NAME_MIN = 28;      // below this width, a shortened name would only be a stub
const HOVER_SIDE = 16;    // aim for at least this much room on both sides of a tile
const DIRECT_LABEL_WIDTH = 70;
const DIRECT_LABEL_HEIGHT = 18;
const KEPT_SIDE = 20;     // a tile stretched thinner than this has no room for its name,
const KEPT_ASPECT = 5;    // or longer than this is hard to compare: pack it again
const UNUSED_WEIGHT = 0.4;   // so a code with no passages still shows, as a sliver
const GROUP_PAD = 4;      // between a color group's frame and its tiles
const ACTION_HOVER_DELAY = 350;

// The phone's treemap, in px. The label sizes match the stylesheet.
// Either way up. Keep both queries in step with styles.css.
const PHONE = matchMedia('(max-width: 600px), (max-height: 500px) and (pointer: coarse)');
const COMPACT = matchMedia('(max-width: 600px), (any-pointer: coarse)');   // has the sidebar's button
const ONE_ROW = 600;             // a pane this wide has room for the controls beside the title
const PHONE_TILE_MIN = 44;       // a finger's width
const PHONE_LINE = 17;
const PHONE_INSET = 8;           // a tile's border and padding, on each side
const PHONE_NAME_LINES = 3;
const PHONE_WORD_MAX = 130;      // a longer word may break
const PHONE_CHIP_ROOM = 14;      // the gap and padding around "+4 ›"
const NEST_LINE = 15;            // the codes drawn inside a tile, in smaller type
const NEST_INSET = 5;
const NEST_GAP = 4;              // between a tile's edge and the codes inside it
const NEST_MIN = 22;             // a named code is at least this big each way
const NEST_SPECK = 5;            // anything smaller is not worth drawing
const PHONE_ASPECT = 1.5;        // tiles a little wider than tall suit names
const PHONE_OTHER_HEIGHT = 48;
const PHONE_STRETCH = 1.5;       // how far past its share a tile may widen to stay where it was
const PHONE_HEIGHTS = [1, 1.25, 1.5];   // times the room on screen; past 1 it scrolls

const prefs = readPrefs();
const folded = new Set(); // grid: branches whose codes are hidden
let zoomId = ALL;         // treemap: the branch filling the canvas
let otherPage = 0;        // phone treemap: how many times Other has been opened at this zoom
const drawnInside = new Map();   // phone treemap: how the codes inside a tile were last laid out
let helpOpen = false;     // carry the disclosure through map redraws
let optionsOpen = false;  // the same, for the phone's Options
let renaming = null;      // {id, draft, fresh} while a name is being edited
let generation = 0;       // bumped per render, so a rename input that was replaced never commits
let reveal = null;        // {id, at, scrolled}: a code being pointed out
const REVEAL_MS = 1800;   // matches the map-flash animation
let last = null;          // the last render's container and options, to redraw from
let drawnSize = '';       // the pane size the last render was laid out for

function readPrefs() {
  const prefs = {view: 'treemap', size: 'passages', arrange: 'size'};
  try {
    const stored = JSON.parse(localStorage.getItem(PREFS_KEY));
    if (VIEWS.includes(stored?.view)) prefs.view = stored.view;
    if (Object.keys(SIZES).includes(stored?.size)) prefs.size = stored.size;
    if (Object.keys(ARRANGEMENTS).includes(stored?.arrange)) prefs.arrange = stored.arrange;
  } catch { /* Defaults also work when storage is unavailable or malformed. */ }
  return prefs;
}

function setPref(key, value) {
  prefs[key] = value;
  try { localStorage.setItem(PREFS_KEY, JSON.stringify(prefs)); }
  catch { /* The choice still holds for this page. */ }
  redraw();
}

// Point out a code the next time the map is drawn (after returning from its
// passages, or after it was moved), opening any folds that hide it, and
// zooming out if it lies outside the zoomed branch.
export function revealInCodebookMap(codeId) {
  reveal = {id: codeId, at: performance.now(), scrolled: false};
  const seen = new Set();
  let node = state.overviewById.get(codeId);
  while (node?.parentId && !seen.has(node.id)) {
    seen.add(node.id);
    folded.delete(node.parentId);
    node = state.overviewById.get(node.parentId);
  }
  // A phone reads a zoomed branch's own passages from inside it: go back there.
  if (PHONE.matches && codeId === zoomId) return;
  if (zoomId !== ALL && !overviewIsDescendant(codeId, zoomId)) {
    zoomId = ALL;
    otherPage = 0;
  }
}

function redraw() {
  if (last) renderCodebookMap(last.container, last.options);
}

// The layout depends on the pane's size: redraw when it changes (the window,
// or the sidebar being resized), but not for every pixel of a drag.
let resizeFrame = 0;
const resizeObserver = typeof ResizeObserver === 'function' && new ResizeObserver(() => {
  cancelAnimationFrame(resizeFrame);
  resizeFrame = requestAnimationFrame(() => {
    const container = last?.container;
    if (!container || container.hidden || state.draggedCodeId) return;
    if (paneSize(container) !== drawnSize) redraw();
  });
});

// Phones have their own treemap, and share a header with tablets.
for (const query of [PHONE, COMPACT]) {
  query.addEventListener('change', () => {
    if (last && !last.container.hidden) redraw();
  });
}

const oneRow = container => (container.parentElement?.clientWidth ?? 0) >= ONE_ROW;

// The grid reflows by itself, but for the header; the treemap is laid out for
// one size.
function paneSize(container) {
  return prefs.view === 'treemap' ? `${container.clientWidth}x${container.parentElement?.clientHeight}` : String(oneRow(container));
}

export function renderCodebookMap(container, options) {
  if (!last) {
    const pane = container.parentElement;
    // The pane for the window and the sidebar; the map itself for a scrollbar.
    if (resizeObserver) {
      resizeObserver.observe(container);
      if (pane) resizeObserver.observe(pane);
    }
    if (typeof container.showPopover === 'function') {
      pane?.addEventListener('scroll', () => {
        const bar = container.querySelector('.map-actions:popover-open');
        if (bar) positionTreemapActions(bar);
      }, {passive: true});
    }
  }
  last = {container, options};
  generation += 1;
  const focused = container.contains(document.activeElement) ? document.activeElement.dataset.focus : null;
  const scrolled = container.parentElement?.scrollTop ?? 0;
  container.replaceChildren();
  container.classList.remove('dragging');
  container.dataset.view = prefs.view;

  if (!state.overviewLoaded) {
    container.append(h('p', {class: 'map-message'},
      state.overviewFailed ? 'Could not load the codebook.' : 'Loading the codebook…'));
    return;
  }
  if (state.overviewCodeTree.length === 0) {
    container.append(emptyCodebook(options.handlers));
    return;
  }

  const model = buildModel();
  for (const id of folded) {
    if (!model.kids.get(id)?.length) folded.delete(id);
  }
  if (zoomId !== ALL && !model.kids.get(zoomId)?.length) {
    zoomId = ALL;
    otherPage = 0;
  }
  if (renaming && !state.overviewById.has(renaming.id)) renaming = null;

  container.append(COMPACT.matches ? compactHeader(model, oneRow(container)) : header(model));
  drawnSize = paneSize(container);
  if (prefs.view === 'treemap' && PHONE.matches) drawPhoneTreemap(container, model, options, scrolled);
  else if (prefs.view === 'treemap') drawTreemap(container, model, options);
  else drawGrid(container, model, options);

  const input = container.querySelector('.map-rename');
  if (input) {
    input.focus();
    if (renaming.fresh) input.select();
    renaming.fresh = false;
  } else if (focused) {
    container.querySelector(`[data-focus="${CSS.escape(focused)}"]`)?.focus();
  }
  pointOut(container);
}

// Redraws can come in quick succession (a save, then the codebook reloaded),
// so the highlight carries on from where it was rather than starting over.
// A code too small to draw in the treemap is pointed out by its nearest
// ancestor that is drawn.
function pointOut(container) {
  const elapsed = reveal ? performance.now() - reveal.at : Infinity;
  if (elapsed >= REVEAL_MS) {
    reveal = null;
    return;
  }
  let item = null;
  const seen = new Set();
  for (let id = reveal.id; id && !item && !seen.has(id); id = state.overviewById.get(id)?.parentId) {
    seen.add(id);
    item = container.querySelector(`.map-item[data-code-id="${CSS.escape(id)}"]`);
  }
  if (!item) return;
  const mark = item.querySelector('.map-node') || item;
  mark.style.animationDelay = `${-elapsed}ms`;
  mark.classList.add('flash');
  if (!reveal.scrolled) {
    reveal.scrolled = true;
    item.scrollIntoView({block: 'nearest', inline: 'nearest'});
  }
}

// --- model -------------------------------------------------------------------

function buildModel() {
  const kids = new Map();    // id -> children, in the sidebar's order
  const own = new Map();     // id -> passages coded with this code itself
  const total = new Map();   // id -> coded passages in its subtree
  const size = new Map();    // id -> number of codes below it
  const depth = new Map();   // id -> 1 for a category, 2 for its codes, ...
  const walk = (id, level) => {
    const children = getOverviewChildren(id);
    kids.set(id, children);
    depth.set(id, level);
    const mine = id === ALL ? 0 : state.overviewCountsById.get(id) || 0;
    own.set(id, mine);
    let sum = mine;
    let below = 0;
    for (const child of children) {
      walk(child.id, level + 1);
      sum += total.get(child.id);
      below += 1 + size.get(child.id);
    }
    total.set(id, sum);
    size.set(id, below);
  };
  walk(ALL, 0);
  return {kids, own, total, size, depth};
}

// --- shared pieces -------------------------------------------------------------

function plural(count, word, words = `${word}s`) {
  return `${count.toLocaleString()} ${count === 1 ? word : words}`;
}

function summaryLine(model) {
  const codes = state.overviewCodeTree.length;
  const categories = model.kids.get(ALL).length;
  const passages = model.total.get(ALL);
  const unused = state.overviewCodeTree.filter(node => model.total.get(node.id) === 0).length;

  const summary = h('p', {class: 'map-summary'},
    [plural(codes, 'code'), plural(categories, 'category', 'categories'),
      plural(passages, 'coded passage')].join(' · '));
  if (unused) {
    summary.append(' · ', h('span', {class: 'map-unused-key', title: 'Codes with no coded passages in any transcript'},
      `${unused.toLocaleString()} unused`));
  }
  return summary;
}

function viewSwitch() {
  return h('div', {class: 'map-segmented', role: 'group', 'aria-label': 'Codebook view'},
    VIEWS.map(view => h('button', {type: 'button', 'data-focus': `view:${view}`,
      'aria-pressed': String(view === prefs.view),
      onclick: () => { if (view !== prefs.view) setPref('view', view); }},
    view === 'treemap' ? 'Treemap' : 'Grid')));
}

// What the current view can be adjusted by.
function viewOptions(model) {
  if (prefs.view === 'grid') {
    const branches = state.overviewCodeTree.filter(node => model.kids.get(node.id)?.length);
    return [
      h('button', {type: 'button', 'data-focus': 'tool:unfold', disabled: folded.size === 0,
        onclick: () => { folded.clear(); redraw(); }}, 'Expand all'),
      h('button', {type: 'button', 'data-focus': 'tool:fold',
        disabled: branches.length === 0 || branches.every(node => folded.has(node.id)),
        onclick: () => { branches.forEach(node => folded.add(node.id)); redraw(); }}, 'Collapse all'),
    ];
  }
  return [
    setting('Tile size', 'size', model.total.get(ALL) ? SIZES : {...SIZES, passages: 'Coded passages (none yet)'}),
    setting('Order', 'arrange', ARRANGEMENTS),
  ];
}

function helpButton(label) {
  return h('button', {type: 'button', class: 'map-help-button', 'data-focus': 'tool:help',
    'aria-label': label ? null : 'How to use',
    'aria-expanded': String(helpOpen), 'aria-controls': 'codebook-map-help',
    onclick: () => { helpOpen = !helpOpen; redraw(); }},
  h('span', {class: 'map-help-icon', 'aria-hidden': 'true'}, '?'), label);
}

function exportButton() {
  return h('button', {type: 'button', class: 'map-export-button', 'data-focus': 'tool:export',
    'aria-haspopup': 'dialog', onclick: openExportDialog}, 'Export');
}

function header(model) {
  return h('header', {class: 'map-header'},
    h('div', {class: 'map-heading'},
      h('div', {}, h('h2', {}, 'Codebook'), summaryLine(model)),
      h('div', {class: 'map-bar-end'}, exportButton(), helpButton('How to use'))),
    h('div', {class: 'map-tools'}, viewSwitch(), viewOptions(model)),
    mapHelp(model));
}

// On touch screens the title shares a pinned row with the sidebar's button, and
// the options wait behind one of their own.
function compactHeader(model, wide) {
  const tools = h('div', {class: 'map-tools'}, viewSwitch(),
    h('button', {type: 'button', class: 'map-options-button', 'data-focus': 'tool:options',
      'aria-expanded': String(optionsOpen), 'aria-controls': 'codebook-map-options',
      onclick: () => { optionsOpen = !optionsOpen; redraw(); }}, 'Options'));
  const choices = h('div', {id: 'codebook-map-options', class: 'map-options', hidden: !optionsOpen}, viewOptions(model));
  return h('header', {class: 'map-header'},
    h('div', {class: `map-bar${wide ? ' wide' : ''}`}, h('h2', {}, 'Codebook'),
      h('div', {class: 'map-bar-end'}, wide ? tools : null, exportButton(), helpButton(null))),
    wide ? choices : null,
    mapHelp(model),
    summaryLine(model),
    ...(wide ? [] : [tools, choices]));
}

function setting(label, key, choices) {
  return h('label', {class: 'map-setting'}, label,
    h('select', {name: key, 'data-focus': `tool:${key}`,
      onchange: event => setPref(key, event.currentTarget.value)},
    Object.entries(choices).map(([value, name]) =>
      h('option', {value, selected: value === prefs[key]}, name))));
}

function sizedByCodes(model) {
  return prefs.size === 'codes' || model.total.get(ALL) === 0;
}

function mapHelp(model) {
  const grid = prefs.view === 'grid';
  if (!grid && PHONE.matches) {
    return h('div', {id: 'codebook-map-help', class: 'map-help', hidden: !helpOpen},
      h('p', {}, `Tile size follows ${sizedByCodes(model) ? 'the number of codes' : 'coded passages'}.`),
      h('ul', {},
        h('li', {}, 'Tap a code to read its passages.'),
        h('li', {}, 'Tap a tile marked › to open the codes inside it.'),
        h('li', {}, 'The smallest codes are together under ', h('strong', {}, 'Other'), '.')));
  }
  return h('div', {id: 'codebook-map-help', class: 'map-help', hidden: !helpOpen},
    grid ? null : h('p', {},
      `Tile size follows ${sizedByCodes(model) ? 'the number of codes' : 'coded passages'}.`,
      prefs.arrange === 'color' ? ' Categories are grouped and framed by color in palette order.' : null),
    h('ul', {},
      h('li', {}, 'Select a code to read its passages.',
        grid ? null : ' Select a branch’s background or zoom button to zoom in.'),
      grid ? h('li', {}, 'Drop a code onto another to nest it, or onto its top or bottom edge to place it before or after.')
        : h('li', {}, 'Drop a code onto another to nest it, or onto ', h('strong', {}, 'All codes'), ' to make it a category.'),
      grid ? h('li', {}, 'Drop onto a category’s edge to make the code a category.') : null));
}

function emptyCodebook(handlers) {
  return h('div', {class: 'map-empty'},
    h('h2', {}, 'No codes yet'),
    h('p', {}, 'Open a transcript and select a passage to create the first code, or start the codebook here.'),
    h('button', {type: 'button', 'data-focus': 'tool:add', onclick: () => handlers.onAddChildCode(null)},
      '+ New code'));
}

function highlighted(text, ranges = []) {
  const parts = [];
  let at = 0;
  for (const [start, end] of [...ranges].sort((a, b) => a[0] - b[0])) {
    if (end <= at) continue;
    const from = Math.max(start, at);
    if (from > at) parts.push(text.slice(at, from));
    parts.push(h('mark', {}, text.slice(from, end)));
    at = end;
  }
  parts.push(text.slice(at));
  return parts;
}

function countTitle(model, id) {
  const below = model.size.get(id);
  return plural(model.total.get(id), 'coded passage') + (below ? `, with the ${plural(below, 'code')} below it` : '');
}

function nameControl(node, {handlers, nameHighlights}) {
  if (renaming?.id === node.id) return renameInput(node, handlers);
  return h('button', {type: 'button', class: 'map-name', 'data-focus': `name:${node.id}`,
    title: node.name, 'aria-keyshortcuts': 'F2',
    onclick: () => handlers.onToggleOverview(node.id),
    onkeydown: event => {
      if (event.key === 'F2') {
        event.preventDefault();
        startRename(node.id);
      }
    }}, h('span', {class: 'map-name-text'}, ...highlighted(node.name, nameHighlights?.get(node.id))));
}

function swatch(node, handlers) {
  return h('button', {type: 'button', class: 'map-swatch', 'data-focus': `color:${node.id}`,
    title: 'Change color', 'aria-label': `Change color of ${node.name}`,
    onclick: event => handlers.onOpenColorPicker(node.id, event.currentTarget)});
}

function actionButton(label, title, onclick, extraClass = '') {
  return h('button', {type: 'button', class: extraClass, title, 'aria-label': title, onclick}, label);
}

function actionButtons(node, model, handlers, extra = []) {
  const buttons = [
    ...extra,
    actionButton('rename', `Rename ${node.name}`, () => startRename(node.id)),
    actionButton('+ child', `Add a code under ${node.name}`, () => {
      folded.delete(node.id);
      handlers.onAddChildCode(node.id);
    }),
  ];
  // Unused everywhere, its whole subtree included: the same rule as the sidebar.
  if (model.total.get(node.id) === 0) {
    buttons.push(actionButton('delete', `Delete unused code ${node.name}`,
      () => handlers.onDeleteCodeNode(node.id), 'delete'));
  }
  return buttons;
}

function startRename(id) {
  const node = state.overviewById.get(id);
  if (!node) return;
  renaming = {id, draft: node.name, fresh: true};
  redraw();
}

function renameInput(node, handlers) {
  const mine = generation;
  const input = h('input', {class: 'map-rename', type: 'text', spellcheck: 'false',
    'data-focus': `rename:${node.id}`, 'aria-label': `Rename ${node.name}`});
  input.value = renaming.draft;
  input.size = Math.max(8, Math.min(40, renaming.draft.length + 2));
  let done = false;
  const finish = commit => {
    if (done || mine !== generation) return;
    done = true;
    renaming = null;
    if (commit) {
      input.disabled = true;  // until the saved codebook redraws the map
      handlers.onCommitRenameCode(node.id, input.value);
    } else {
      redraw();
    }
  };
  input.addEventListener('input', () => { if (renaming) renaming.draft = input.value; });
  input.addEventListener('mousedown', event => event.stopPropagation());
  input.addEventListener('keydown', event => {
    event.stopPropagation();
    if (event.key === 'Enter') {
      event.preventDefault();
      finish(true);
    } else if (event.key === 'Escape') {
      event.preventDefault();
      finish(false);
    }
  });
  input.addEventListener('blur', () => finish(true));
  return input;
}

function isDim(id, visibleIds) {
  return Boolean(visibleIds) && id !== ALL && !visibleIds.has(id);
}

// --- grid ----------------------------------------------------------------------
// Cards flow down, then across, in the sidebar's order; the browser balances
// the columns. Bars share one scale across the grid, so cards compare.

function drawGrid(container, model, options) {
  const grid = h('div', {class: 'map-grid', role: 'group', 'aria-label': 'Codebook map'});
  const codes = state.overviewCodeTree.filter(node => model.depth.get(node.id) > 1);
  const scale = {
    category: Math.max(1, ...model.kids.get(ALL).map(node => model.total.get(node.id))),
    code: Math.max(1, ...codes.map(node => model.total.get(node.id))),
  };
  for (const category of model.kids.get(ALL)) grid.append(card(category, model, options, scale));
  container.append(grid);
}

function held(id, model, visibleIds) {
  return Boolean(visibleIds) && model.kids.get(id).some(child => visibleIds.has(child.id));
}

function card(category, model, options, scale) {
  const {handlers, visibleIds} = options;
  const element = h('section', {class: 'map-card', 'aria-label': category.name});
  element.style.setProperty('--code-color', getOverviewEffectiveColor(category.id));
  const top = row(category, model, options, {fill: model.total.get(category.id) / scale.category});
  top.chip.prepend(swatch(category, handlers));
  element.append(top.item);
  if (top.open) {
    const list = h('div', {class: 'map-rows'});
    const walk = parent => {
      for (const child of model.kids.get(parent.id)) {
        const line = row(child, model, options, {fill: model.total.get(child.id) / scale.code});
        list.append(line.item);
        if (line.open) walk(child);
      }
    };
    walk(category);
    element.append(list);
  }
  if (isDim(category.id, visibleIds)) element.classList.add('dim');
  return element;
}

function row(node, model, options, {fill}) {
  const {handlers, visibleIds} = options;
  const id = node.id;
  const depth = model.depth.get(id);
  const total = model.total.get(id);
  const below = model.size.get(id);
  const branch = model.kids.get(id).length > 0;
  const isHeld = branch && held(id, model, visibleIds);
  const open = branch && (isHeld || !folded.has(id));
  const kind = depth === 1 ? 'category' : 'code';

  const chip = h('div', {class: `map-node ${kind}${total === 0 ? ' unused' : ''}`});
  const item = h('div', {class: `map-item map-row ${kind}`, 'data-code-id': id, 'data-depth': String(depth)}, chip);
  item.style.setProperty('--depth', String(depth - 1));
  item.style.setProperty('--fill', String(Math.min(1, fill)));
  if (isDim(id, visibleIds)) item.classList.add('dim');

  chip.append(h('span', {class: 'map-fill', 'aria-hidden': 'true'}));
  chip.append(nameControl(node, options));
  chip.append(h('span', {class: 'map-count', title: countTitle(model, id)}, String(total)));
  if (branch) {
    chip.append(h('button', {type: 'button', class: `map-toggle${open ? '' : ' folded'}`,
      'data-focus': `fold:${id}`, 'aria-expanded': String(open), disabled: isHeld,
      title: isHeld ? 'Open while searching'
        : open ? `Fold ${node.name}` : `Show the ${plural(below, 'code')} under ${node.name}`,
      onclick: () => {
        if (open) folded.add(id);
        else folded.delete(id);
        redraw();
      }}, open ? '−' : `+${below}`));
  }
  // No hover bar here: on a phone a tap is a hover, and the bar covered the
  // rows. The sidebar renames, adds and deletes; F2 still renames in place.
  attachDrag(chip, item, id);
  attachDrop(chip, id, event => edgeZone(chip, event), handlers);
  return {item, chip, open};
}

// The middle of a code nests the dragged one inside it; its top or bottom edge
// places it just before or after, as a sibling.
function edgeZone(chip, event) {
  const rect = chip.getBoundingClientRect();
  const at = (event.clientY - rect.top) / rect.height;
  return at < 0.28 ? 'before' : at > 0.72 ? 'after' : 'inside';
}

// --- treemap -------------------------------------------------------------------
// Squarified (Bruls, Huizing & van Wijk): siblings heaviest first, laid in rows
// along the shorter side, each row grown while it makes its tiles squarer.
// A parent's own passages keep their weighted area at the right or bottom.
// Arranged by color, siblings of one color share a framed block, the blocks in
// the palette's order (ColorBrewer's Paired: light then dark of each hue), and
// the tiles in each block heaviest first.

function squarify(entries, x, y, w, h) {
  const out = [];
  const sum = entries.reduce((total, entry) => total + entry.weight, 0);
  if (sum <= 0 || w <= 0 || h <= 0) return out;
  const scale = (w * h) / sum;
  const rest = entries.map(entry => ({entry, area: entry.weight * scale}));
  const worst = (row, rowArea, side) => {
    const largest = Math.max(...row.map(cell => cell.area));
    const smallest = Math.min(...row.map(cell => cell.area));
    return Math.max(side * side * largest / (rowArea * rowArea), rowArea * rowArea / (side * side * smallest));
  };
  while (rest.length) {
    const side = Math.min(w, h);
    const row = [rest.shift()];
    let rowArea = row[0].area;
    while (rest.length
        && worst([...row, rest[0]], rowArea + rest[0].area, side) <= worst(row, rowArea, side)) {
      rowArea += rest[0].area;
      row.push(rest.shift());
    }
    if (w >= h) {
      const width = rest.length ? rowArea / h : w;
      let top = y;
      for (const cell of row) {
        const height = cell.area / width;
        out.push({entry: cell.entry, x, y: top, w: width, h: height});
        top += height;
      }
      x += width;
      w -= width;
    } else {
      const height = rest.length ? rowArea / w : h;
      let left = x;
      for (const cell of row) {
        const width = cell.area / height;
        out.push({entry: cell.entry, x: left, y, w: width, h: height});
        left += width;
      }
      y += height;
      h -= height;
    }
  }
  return out;
}

// Split consecutive entries near half the weight, cutting the longer side.
// This can use the space better when a squarified row leaves a skinny remainder.
function splitByWeight(entries, x, y, w, h) {
  const prefix = [0];
  for (const {weight} of entries) prefix.push(prefix.at(-1) + weight);
  const cells = [];
  const lay = (start, end, x, y, w, h) => {
    if (end - start === 1) {
      cells.push({entry: entries[start], x, y, w, h});
      return;
    }
    const weight = prefix[end] - prefix[start];
    const middle = prefix[start] + weight / 2;
    let split = start + 1;
    while (split + 1 < end && Math.abs(prefix[split + 1] - middle) < Math.abs(prefix[split] - middle)) split++;
    const fraction = (prefix[split] - prefix[start]) / weight;
    if (w >= h) {
      const width = w * fraction;
      lay(start, split, x, y, width, h);
      lay(split, end, x + width, y, w - width, h);
    } else {
      const height = h * fraction;
      lay(start, split, x, y, w, height);
      lay(split, end, x, y + height, w, h - height);
    }
  };
  lay(0, entries.length, x, y, w, h);
  return cells;
}

function hoverShortfall(cells) {
  return cells.reduce((sum, {w, h}) => {
    const target = Math.min(HOVER_SIDE, Math.sqrt(w * h));
    return sum + Math.max(0, target - Math.min(w, h)) ** 2;
  }, 0);
}

function worstAspect(cells) {
  return cells.reduce((worst, {w, h}) => Math.max(worst, w / h, h / w), 1);
}

function packTiles(entries, x, y, w, h) {
  const cells = squarify(entries, x, y, w, h);
  const shortfall = hoverShortfall(cells);
  if (shortfall === 0 || entries.length <= 2) return cells;
  const split = splitByWeight(entries, x, y, w, h);
  return hoverShortfall(split) < shortfall ? split : cells;
}

function packWithDirect(entries, x, y, w, h, direct) {
  if (w <= 0 || h <= 0) return [];
  const childWeight = entries.reduce((sum, entry) => sum + entry.weight, 0);
  const fraction = childWeight / (childWeight + direct.weight);

  // Reserve a right or bottom strip for direct passages. If that would leave
  // the children in a thin strip of their own, try the same area as a square.
  let width = w >= h ? w * fraction : w;
  let height = w >= h ? h : h * fraction;
  let cells = packTiles(entries, x, y, width, height);
  const side = Math.sqrt(w * h * fraction);
  if (side < Math.min(w, h)) {
    const compact = packTiles(entries, x, y, side, side);
    const shortfall = hoverShortfall(cells);
    const compactShortfall = hoverShortfall(compact);
    if (compactShortfall < shortfall || (compactShortfall === shortfall
        && worstAspect(compact) < worstAspect(cells))) {
      width = side;
      height = side;
      cells = compact;
    }
  }

  const background = [
    {x: x + width, y, w: w - width, h},
    {x, y: y + height, w: width, h: h - height},
  ].filter(part => part.w > 0 && part.h > 0);
  const label = background.find(part => part.w >= DIRECT_LABEL_WIDTH && part.h >= DIRECT_LABEL_HEIGHT);
  return [...cells, ...background.map(part => ({...part, entry: direct, showDirectLabel: part === label}))];
}

// --- keeping an arrangement ---
// Opening a branch stretches the arrangement it had when closed to the new box,
// so areas stay in proportion and every code keeps its side of the others.

const isDirect = cell => !cell.entry.node && !cell.entry.members;

function stretchTo(cells, from, to) {
  const across = to.w / from.w;
  const down = to.h / from.h;
  return cells.map(cell => ({...cell, x: to.x + (cell.x - from.x) * across, y: to.y + (cell.y - from.y) * down,
    w: cell.w * across, h: cell.h * down}));
}

function boundsOf(cells) {
  const x = Math.min(...cells.map(cell => cell.x));
  const y = Math.min(...cells.map(cell => cell.y));
  return {x, y, w: Math.max(...cells.map(cell => cell.x + cell.w)) - x,
    h: Math.max(...cells.map(cell => cell.y + cell.h)) - y};
}

// The parts of a layout on either side of the straight cuts through all of it.
function cutApart(cells) {
  for (const [at, size] of [['x', 'w'], ['y', 'h']]) {
    const parts = [];
    let end = -Infinity;
    for (const cell of [...cells].sort((a, b) => a[at] - b[at])) {
      if (cell[at] >= end - 0.01) parts.push([]);
      parts.at(-1).push(cell);
      end = Math.max(end, cell[at] + cell[size]);
    }
    if (parts.length > 1) return parts;
  }
  return [cells];
}

// Pack again only the smallest part around a tile that stretching spoiled.
function mendCells(cells, spoiled) {
  const count = list => list.filter(spoiled).length;
  if (cells.length < 2 || !count(cells)) return cells;
  const parts = cutApart(cells);
  const mended = parts.length > 1 ? parts.flatMap(part => mendCells(part, spoiled)) : cells;
  if (!count(mended)) return mended;
  const {x, y, w, h} = boundsOf(cells);
  const entries = cells.map(cell => cell.entry).sort((a, b) => b.weight - a.weight);
  const repacked = packTiles(entries, x, y, w, h);
  return count(repacked) < count(mended) ? repacked : mended;
}

// `kept` is laid out in a box of 1 by 1, and `fresh` is how the same entries
// would be packed in `box` with nothing to keep.
function keepArrangement(kept, fresh, box, spoiled) {
  const stretched = stretchTo(kept, {x: 0, y: 0, w: 1, h: 1}, box);
  const codes = stretched.filter(cell => !isDirect(cell));
  const direct = stretched.filter(isDirect);
  const mended = mendCells(codes, spoiled);
  if (!direct.length || !mended.some(spoiled)) return [...mended, ...direct];
  // The codes as a whole may have become a thin strip beside the direct
  // passages: keep their places within the room they would get afresh.
  const freshCodes = fresh.filter(cell => !isDirect(cell));
  const moved = mendCells(stretchTo(codes, boundsOf(codes), boundsOf(freshCodes)), spoiled);
  return moved.filter(spoiled).length < mended.filter(spoiled).length
    ? [...moved, ...fresh.filter(isDirect)] : [...mended, ...direct];
}

function weightOf(id, model, byCodes) {
  if (byCodes) return 1 + model.size.get(id);
  return Math.max(model.total.get(id), UNUSED_WEIGHT);
}

// Siblings by color, each group heaviest first, the groups in palette order.
function colorGroups(entries) {
  const groups = new Map();
  for (const entry of entries) {
    const color = getOverviewEffectiveColor(entry.node.id);
    if (!groups.has(color)) groups.set(color, []);
    groups.get(color).push(entry);
  }
  return [...groups].sort(([a], [b]) => compareColors(a, b))
    .map(([color, members]) => ({color, members, weight: members.reduce((sum, entry) => sum + entry.weight, 0)}));
}

// Tiles are laid out flat, parents before their children, so a child is drawn
// above its parent and each tile takes its own pointer events.
//
// A zoomed branch is laid out by way of every view above it, each keeping the
// arrangements of the one before. So the same zoom always looks the same,
// however the reader got there and whatever the pane's size was then.
function layoutTreemap(model, width, height, options) {
  const trail = [];
  for (let id = zoomId; id && !trail.includes(id); id = state.overviewById.get(id)?.parentId || ALL) trail.unshift(id);
  const seen = {arranged: new Map(), open: new Set()};
  let tiles = [];
  for (const id of [ALL, ...trail]) tiles = layoutBranch(id, model, width, height, options, seen);
  return tiles;
}

function layoutBranch(rootId, model, width, height, {byCodes, byColor, nameWidth}, {arranged, open}) {
  const tiles = [];
  const fitsChildren = (count, w, h) => w >= 40 && h >= MIN_CHILD_HEIGHT && w * h / count >= MIN_CHILD_AREA;
  const spoiled = ({entry, w, h}) => {
    const short = Math.min(w, h);
    if (short < Math.min(KEPT_SIDE, Math.sqrt(w * h) / 1.5) || Math.max(w, h) > short * KEPT_ASPECT) return true;
    // A branch whose codes were in view has to keep room for them.
    return Boolean(entry.node) && open.has(entry.node.id)
      && !fitsChildren(model.kids.get(entry.node.id).length, w - 2 * TILE_PAD, h - TILE_HEADER - TILE_PAD);
  };
  const arrange = (key, entries, x, y, w, h, direct = null) => {
    let cells = direct ? packWithDirect(entries, x, y, w, h, direct) : packTiles(entries, x, y, w, h);
    if (w <= 0 || h <= 0) return cells;
    const kept = arranged.get(key);
    if (kept) {
      // The same entries, but these are this view's own objects.
      const idOf = entry => entry.node?.id ?? entry.color ?? null;
      const current = new Map([...entries, direct].filter(Boolean).map(entry => [idOf(entry), entry]));
      cells = keepArrangement(kept.map(cell => ({...cell, entry: current.get(idOf(cell.entry))})), cells, {x, y, w, h}, spoiled);
      const label = cells.find(cell => isDirect(cell) && cell.w >= DIRECT_LABEL_WIDTH && cell.h >= DIRECT_LABEL_HEIGHT);
      for (const cell of cells) if (isDirect(cell)) cell.showDirectLabel = cell === label;
    }
    arranged.set(key, stretchTo(cells, {x, y, w, h}, {x: 0, y: 0, w: 1, h: 1}));
    return cells;
  };
  const lay = (parentId, x, y, w, h, level) => {
    const children = model.kids.get(parentId);
    const entries = children.map(node => ({node, weight: weightOf(node.id, model, byCodes)}));
    // Passages coded on the parent itself, not refined into a child.
    const direct = parentId !== ALL && !byCodes ? model.own.get(parentId) : 0;
    const directEntry = direct > 0 ? {node: null, weight: direct} : null;
    entries.sort((a, b) => b.weight - a.weight);
    const groups = byColor ? colorGroups(entries) : [];
    const ordered = groups.length > 1 ? groups : entries;
    const cells = arrange(parentId, ordered, x, y, w, h, directEntry);
    for (const cell of cells) {
      if (cell.entry.members) {
        const {color, members} = cell.entry;
        tiles.push({group: color, ids: members.map(entry => entry.node.id),
          x: cell.x, y: cell.y, w: cell.w, h: cell.h});
        // The members keep their share of the area inside the frame.
        for (const inner of arrange(`${parentId} ${color}`, members, cell.x + GROUP_PAD, cell.y + GROUP_PAD,
          cell.w - 2 * GROUP_PAD, cell.h - 2 * GROUP_PAD)) {
          placeCode(inner, level);
        }
        continue;
      }
      if (!cell.entry.node) {
        tiles.push({direct, parentId, level, x: cell.x, y: cell.y, w: cell.w, h: cell.h,
          showDirectLabel: cell.showDirectLabel});
        continue;
      }
      placeCode(cell, level);
    }
  };
  const placeCode = (cell, level) => {
    const node = cell.entry.node;
    const tile = {id: node.id, node, level, x: cell.x, y: cell.y, w: cell.w, h: cell.h};
    tiles.push(tile);
    const count = model.kids.get(node.id).length;
    if (!count) return;
    const bodyWidth = cell.w - 2 * TILE_PAD;
    const bodyHeight = cell.h - TILE_HEADER - TILE_PAD;
    if (!fitsChildren(count, bodyWidth, bodyHeight)) return;

    let left = TILE_PAD;
    let top = TILE_HEADER;
    const {width, height} = px(tile);
    const borders = node.parentId ? 2 : 4;
    const textWidth = nameWidth(node);
    if (renaming?.id !== node.id && textWidth > width - borders - 2 * LABEL_INSET) {
      // A rail can fit a full name while leaving the children their own space.
      if (height > width && textWidth <= height - borders - 2 * LABEL_BLOCK_INSET
          && fitsChildren(count, cell.w - TILE_HEADER - TILE_PAD, cell.h - 2 * TILE_PAD)) {
        left = TILE_HEADER;
        top = TILE_PAD;
        tile.labelRail = true;
      } else if (bodyHeight - LABEL_LINE >= MIN_CHILD_HEIGHT) {
        // Keep an already-open branch when its children can fit below two lines.
        top += LABEL_LINE;
      }
    }
    tile.open = true;
    open.add(node.id);
    tile.labelHeight = top;
    lay(node.id, cell.x + left, cell.y + top, cell.w - left - TILE_PAD,
      cell.h - top - TILE_PAD, level + 1);
  };
  lay(rootId, 0, 0, width, height, 1);
  return tiles;
}

function drawTreemap(container, model, options) {
  const {handlers, visibleIds} = options;
  const crumbs = breadcrumb(model, handlers);
  container.append(crumbs);
  // Beside the trail, the summary needs no line of its own.
  if (container.querySelector('.map-bar.wide')) crumbs.append(container.querySelector('.map-summary'));
  const canvas = h('div', {class: 'map-treemap', role: 'group', 'aria-label': 'Codebook treemap'});
  container.append(canvas);

  // Fill what is left of the pane below the header, so the whole map is in view.
  const pane = container.parentElement;
  const paneRect = pane.getBoundingClientRect();
  const top = canvas.getBoundingClientRect().top - paneRect.top + pane.scrollTop;
  const bottom = parseFloat(getComputedStyle(pane).paddingBottom) || 0;
  const width = canvas.clientWidth;
  const height = Math.max(360, Math.floor(pane.clientHeight - top - bottom) - 1);
  canvas.style.height = `${height}px`;

  const byCodes = sizedByCodes(model);
  const byColor = prefs.arrange === 'color';
  const {fontSize, fontFamily} = getComputedStyle(canvas);
  const measurement = document.createElement('canvas').getContext('2d');
  const widths = new Map();
  const nameWidth = node => {
    if (!measurement) return 0;
    if (widths.has(node.id)) return widths.get(node.id);
    measurement.font = `${node.parentId ? 400 : 600} ${fontSize} ${fontFamily}`;
    widths.set(node.id, measurement.measureText(node.name.replace(/\s+/g, ' ')).width);
    return widths.get(node.id);
  };
  for (const tile of layoutTreemap(model, width, height, {byCodes, byColor, nameWidth})) {
    canvas.append(tile.node ? makeTile(tile, model, options)
      : tile.group ? groupFrame(tile, visibleIds) : directTile(tile));
  }
  for (const tile of canvas.querySelectorAll('.map-tile')) {
    if (isDim(tile.dataset.codeId, visibleIds)) tile.classList.add('dim');
  }
  fitLabels(canvas);
}

// Measure every name on one line first. Counts only take space left over
// after the name and controls. Each pass groups reads before DOM changes.
function fitLabels(canvas) {
  // The painted ellipsis can otherwise inflate the inline text's measured width.
  canvas.style.setProperty('--label-overflow', 'clip');
  const plans = [...canvas.querySelectorAll('.map-label > .map-name')].map(name => {
    const label = name.parentElement;
    const tile = label.parentElement;
    const width = label.clientWidth;
    const nameWidth = name.firstElementChild.getBoundingClientRect().width;
    const rail = label.classList.contains('rail');
    let available = rail ? 0 : width - nameWidth;
    const extras = [[label.querySelector('.map-zoom'), 'zoom in'],
      [label.querySelector('.map-swatch'), 'color'], [label.querySelector('.map-count'), '']];
    const dropped = extras.filter(([extra]) => {
      if (!extra) return false;
      const {width, height} = extra.getBoundingClientRect();
      const space = width + LABEL_GAP;
      if (space > available || height > label.clientHeight) return true;
      available -= space;
      return false;
    });
    const open = tile.classList.contains('open');
    const height = tile.clientHeight;
    const canRotate = !open && height > width && nameWidth <= height - 2 * LABEL_BLOCK_INSET;
    const labelHeight = open ? Number.parseInt(label.style.getPropertyValue('--header-height'), 10) : height;
    const lines = Math.floor((labelHeight - 2 * LABEL_BLOCK_INSET) / LABEL_LINE);
    return {label, name, tile, width, rail, dropped, canRotate, lines, fitsOneLine: nameWidth <= width};
  });
  canvas.style.removeProperty('--label-overflow');

  const wrapped = [];
  for (const plan of plans) {
    const {label, tile, width, rail, dropped, canRotate, lines, fitsOneLine} = plan;
    for (const [extra, action] of dropped) {
      if (!action) {
        extra.remove();
        continue;
      }
      extra.classList.remove('map-zoom', 'folded', 'map-swatch');
      extra.textContent = action;
      tile.querySelector('.map-actions-controls').prepend(extra);
    }
    if (rail || (!fitsOneLine && canRotate && (width < NAME_MIN || lines < 2))) {
      label.classList.add('vertical');
    } else if (!fitsOneLine && width >= NAME_MIN && lines >= 2) {
      label.classList.add('wrapped');
      label.style.setProperty('--lines', lines);
      wrapped.push(plan);
    } else if (!fitsOneLine && width < NAME_MIN) {
      label.remove();
      tile.classList.add('tiny');
    }
  }

  const overflowing = wrapped.filter(({name}) => {
    const text = name.firstElementChild;
    return text.scrollWidth > text.clientWidth || text.scrollHeight > text.clientHeight;
  });
  for (const {label, canRotate} of overflowing) {
    if (canRotate) {
      label.classList.replace('wrapped', 'vertical');
    } else {
      // Fit long unbroken words across lines before the final ellipsis.
      label.classList.add('break-words');
    }
  }
}

function breadcrumb(model, handlers) {
  const trail = [];
  const seen = new Set();
  for (let id = zoomId; id && !seen.has(id); id = state.overviewById.get(id)?.parentId || ALL) {
    seen.add(id);
    trail.unshift(state.overviewById.get(id));
  }
  const nav = h('nav', {class: 'map-crumbs', 'aria-label': 'Treemap zoom'});
  const add = crumb => {
    if (nav.childElementCount) nav.append(h('span', {class: 'map-crumb-sep', 'aria-hidden': 'true'}, '›'));
    nav.append(crumb);
  };
  [null, ...trail].forEach((node, index, all) => {
    const id = node ? node.id : ALL;
    const current = index === all.length - 1 && otherPage === 0;
    const crumb = h('button', {type: 'button', class: 'map-crumb', 'data-focus': `zoom:${id}`,
      'aria-current': current ? 'location' : false,
      title: current ? (node ? countTitle(model, id) : 'Drop a code here to make it a category')
        : `Zoom out to ${node ? node.name : 'All codes'}`,
      onclick: () => { if (!current) zoomTo(id); }},
      node ? node.name : 'All codes', h('span', {class: 'map-count'}, String(model.total.get(id))));
    if (node) crumb.style.setProperty('--code-color', getOverviewEffectiveColor(id));
    attachDrop(crumb, id, () => 'inside', handlers);
    add(crumb);
  });
  for (let page = 1; page <= otherPage; page++) {
    add(h('button', {type: 'button', class: 'map-crumb', 'data-focus': `other:${page}`,
      'aria-current': page === otherPage ? 'location' : false,
      onclick: () => { if (page !== otherPage) zoomTo(zoomId, page); }}, 'Other'));
  }
  return nav;
}

function px(tile) {
  const left = Math.round(tile.x);
  const top = Math.round(tile.y);
  return {left, top, width: Math.round(tile.x + tile.w) - left, height: Math.round(tile.y + tile.h) - top};
}

function place(element, tile) {
  const {left, top, width, height} = px(tile);
  Object.assign(element.style, {left: `${left}px`, top: `${top}px`, width: `${width}px`, height: `${height}px`});
  return {width, height};
}

// Deeper tiles are more saturated, so nesting reads at a glance.
function tint(level) {
  return Math.min(60, 26 + (level - 1) * 12);
}

function positionTreemapActions(bar) {
  const {left, top, width, height} = bar.parentElement.getBoundingClientRect();
  const {clientWidth, clientHeight} = document.documentElement;
  const {offsetWidth, offsetHeight} = bar;
  const inset = 4;
  const anchor = top + Math.min(2, height / 2);
  const above = anchor - offsetHeight;
  const y = above >= inset ? above : anchor;
  const x = left + Math.min(2, width / 2);
  bar.style.left = `${Math.max(inset, Math.min(x, clientWidth - offsetWidth - inset))}px`;
  bar.style.top = `${Math.max(inset, Math.min(y, clientHeight - offsetHeight - inset))}px`;
}

function attachTreemapActions(tile, bar) {
  if (typeof bar.showPopover !== 'function') return;
  bar.popover = 'auto';
  let timer;
  const show = () => {
    clearTimeout(timer);
    if (!tile.isConnected || tile.closest('[hidden]') || state.draggedCodeId) return;
    bar.showPopover();
    positionTreemapActions(bar);
  };
  const hide = () => {
    clearTimeout(timer);
    if (bar.matches(':popover-open')) bar.hidePopover();
  };
  // For a resting mouse or the keyboard. A finger lands on tiles to scroll or
  // open them; on touch screens the sidebar's ⋯ has these actions.
  tile.addEventListener('pointerenter', event => {
    if (event.pointerType === 'touch') return;
    timer = setTimeout(show, ACTION_HOVER_DELAY);
  });
  tile.addEventListener('pointerleave', () => {
    clearTimeout(timer);
    if (!tile.matches(':focus-within')) hide();
  });
  tile.addEventListener('focusin', event => {
    if (!isTouch() && !tile.contains(event.relatedTarget)) show();
  });
  tile.addEventListener('focusout', event => {
    if (!tile.contains(event.relatedTarget) && !tile.matches(':hover')) hide();
  });
  tile.addEventListener('dragstart', hide);
  bar.addEventListener('click', event => {
    if (bar.isConnected && event.target.closest('button')) hide();
  });
}

function makeTile(tile, model, options) {
  const {handlers} = options;
  const {id, node, level, open} = tile;
  const total = model.total.get(id);
  const below = model.size.get(id);
  const branch = below > 0;
  const kind = node.parentId ? 'code' : 'category';
  const element = h('div', {class: `map-item map-tile ${kind}${open ? ' open' : ''}${branch ? ' branch' : ''}`
    + `${total === 0 ? ' unused' : ''}`, 'data-code-id': id});
  const bar = h('span', {class: 'map-actions'}, h('span', {class: 'map-actions-name'}, node.name));
  element.style.setProperty('--code-color', getOverviewEffectiveColor(id));
  element.style.setProperty('--tint', `${tint(level)}%`);
  const {width, height} = place(element, tile);
  const shortSide = Math.min(width, height) - (node.parentId ? 2 : 4);
  if (shortSide < COMPACT_LABEL_LINE) {
    element.classList.add('tiny');
  } else {
    const label = h('div', {class: tile.labelRail ? 'map-label rail' : 'map-label'});
    if (shortSide < LABEL_LINE) label.classList.add('compact');
    if (open) label.style.setProperty('--header-height', `${tile.labelHeight}px`);
    if (!node.parentId && width >= (open ? 60 : 90)) label.append(swatch(node, handlers));
    label.append(nameControl(node, options));
    if (renaming?.id !== id) label.append(h('span', {class: 'map-count'}, String(total)));
    if (branch && !open && renaming?.id !== id) {
      label.append(h('button', {type: 'button', class: 'map-zoom folded', 'data-focus': `zoomin:${id}`,
        title: `Zoom in to the ${plural(below, 'code')} under ${node.name}`,
        'aria-label': `Zoom in to the ${plural(below, 'code')} under ${node.name}`,
        onclick: () => zoomTo(id)}, `+${below}`));
    }
    const zoom = branch && (open || renaming?.id === id)
      ? [actionButton('zoom in', `Zoom in to ${node.name}`, () => zoomTo(id))] : [];
    bar.append(h('span', {class: 'map-actions-controls'}, actionButtons(node, model, handlers, zoom)));
    element.append(label);
  }
  element.append(bar);
  // The hover bar supplies the name and action labels in the treemap.
  element.querySelectorAll('[title]').forEach(control => control.removeAttribute('title'));
  attachTreemapActions(element, bar);
  // A tile's open ground does what its name would, or zooms into a branch.
  element.addEventListener('click', event => {
    if (event.target.closest('button, input, .map-actions')) return;
    if (branch) zoomTo(id);
    else handlers.onToggleOverview(id);
  });
  attachDrag(element, element, id);
  attachDrop(element, id, () => 'inside', handlers);
  return element;
}

function groupFrame(tile, visibleIds) {
  const element = h('div', {class: 'map-group', 'aria-hidden': 'true', 'data-color': tile.group});
  if (tile.ids.every(id => isDim(id, visibleIds))) element.classList.add('dim');
  element.style.setProperty('--code-color', tile.group);
  place(element, tile);
  return element;
}

function directTile(tile) {
  const element = h('div', {class: 'map-direct', 'aria-hidden': 'true'});
  element.style.setProperty('--code-color', getOverviewEffectiveColor(tile.parentId));
  const {width, height} = place(element, tile);
  if (tile.showDirectLabel !== false && width >= DIRECT_LABEL_WIDTH && height >= DIRECT_LABEL_HEIGHT) {
    element.textContent = `${tile.direct} direct`;
  }
  return element;
}

function zoomTo(id, page = 0) {
  zoomId = id;
  otherPage = page;
  if (PHONE.matches && last?.container.parentElement) last.container.parentElement.scrollTop = 0;
  redraw();
}

// --- the phone's treemap ---------------------------------------------------------
// Tiles keep areas in proportion to one another, but lie in full-width rows,
// broken where every name fits whole. When some are too small for that, the
// smallest go under Other, which opens them at a scale of their own. The codes
// inside a tile are drawn to show its make-up: a tap opens the tile they are in.

// Break `entries`, in order, into rows filling the box so that every tile fits
// its label, preferring well-shaped tiles. Null when no way of breaking works.
function packRows(entries, width, height, fits, least = PHONE_TILE_MIN) {
  const scale = width * height / entries.reduce((sum, entry) => sum + entry.weight, 0);
  const best = [{cost: 0}];    // best[n]: the first n entries, and where their last row starts
  for (let end = 1; end <= entries.length; end++) {
    let area = 0;
    for (let start = end - 1; start >= 0 && (end - start) * least <= width; start--) {
      area += entries[start].weight * scale;
      if (!best[start]) continue;
      const rowHeight = area / width;
      let cost = best[start].cost;
      for (let i = start; i < end && cost < Infinity; i++) {
        const cellWidth = entries[i].weight * scale / rowHeight;
        const shape = cellWidth / (rowHeight * PHONE_ASPECT);
        cost += fits(entries[i], cellWidth, rowHeight) ? Math.max(shape, 1 / shape) : Infinity;
      }
      if (cost < (best[end]?.cost ?? Infinity)) best[end] = {cost, start, rowHeight};
    }
  }
  if (!best[entries.length]) return null;
  const rows = [];
  for (let end = entries.length; end > 0; end = best[end].start) rows.unshift({...best[end], end});
  const cells = [];
  let y = 0;
  for (const {start, end, rowHeight} of rows) {
    let x = 0;
    for (const entry of entries.slice(start, end)) {
      const w = entry.weight * scale / rowHeight;
      cells.push({entry, x, y, w, h: rowHeight});
      x += w;
    }
    y += rowHeight;
  }
  return cells;
}

// One full-width row. A tile too narrow for its label takes what it lacks from
// the others, within reason. Null when that is not enough.
function fitRow(row, y, width, height, fits) {
  const sum = row.reduce((total, entry) => total + entry.weight, 0);
  const shares = row.map(entry => width * entry.weight / sum);
  const needs = row.map((entry, i) => {
    let need = shares[i];
    while (need <= shares[i] * PHONE_STRETCH && !fits(entry, need, height)) need++;
    return need;
  });
  const lacking = needs.reduce((total, need, i) => total + need - shares[i], 0);
  const giving = shares.reduce((total, share, i) => total + (needs[i] > share ? 0 : share), 0);
  if (lacking >= giving && lacking > 0) return null;
  let x = 0;
  const cells = row.map((entry, i) => {
    const w = needs[i] > shares[i] ? needs[i] : shares[i] * (1 - lacking / (giving || 1));
    const cell = {entry, x, y, w, h: height};
    x += w;
    return cell;
  });
  return cells.every(({entry, w}) => fits(entry, w, height)) ? cells : null;
}

// Lay out an opened tile the way it was drawn when closed: the same codes side
// by side, the same ones above and below. What had no name there comes after,
// and the branch's own passages fill the side that was left blank. Null when
// the labels don't fit that way, or the codes have changed since.
function packAsDrawn(drawn, shown, width, height, fits) {
  if (!drawn) return null;
  const byId = new Map(shown.map(entry => [entry.node?.id, entry]));
  const rows = drawn.rows.map(row => row.map(id => byId.get(id)).filter(Boolean)).filter(row => row.length);
  const named = rows.flat();
  if (!named.length || named.some((entry, i) => entry !== shown[i])) return null;
  const direct = shown.find(entry => !entry.node);
  const unnamed = shown.slice(named.length).filter(entry => entry.node);
  const after = shown.slice(named.length);
  const weigh = entries => entries.reduce((sum, entry) => sum + entry.weight, 0);

  const stack = (rows, below, width, height) => {
    const scale = height / (weigh(rows.flat()) + weigh(below));
    const cells = [];
    let y = 0;
    for (const row of rows) {
      const rowHeight = weigh(row) * scale;
      const laid = fitRow(row, y, width, rowHeight, fits);
      if (!laid) return null;
      cells.push(...laid);
      y += rowHeight;
    }
    if (!below.length) return cells;
    const rest = packRows(below, width, height - y, fits);
    return rest && [...cells, ...rest.map(cell => ({...cell, y: cell.y + y}))];
  };
  const extended = extra => [...rows.slice(0, -1), [...rows.at(-1), ...extra]];
  // With the unnamed codes in the last row, if that is where "+3" was.
  const either = (below, width, height) => (drawn.moreInRow && unnamed.length
    && stack(extended(unnamed), below, width, height)) || stack(rows, [...unnamed, ...below], width, height);

  if (direct && drawn.beside) {
    const inside = width * (1 - direct.weight / weigh(shown));
    const cells = fits(direct, width - inside, height) && either([], inside, height);
    if (cells) return [...cells, {entry: direct, x: inside, y: 0, w: width - inside, h: height}];
  }
  return either(direct ? [direct] : [], width, height)
    || (after.length ? stack(extended(after), [], width, height) : null);
}

// `entries` come heaviest first. Show as many as fit, in the least height that
// shows that many, and leave the rest to Other. Codes stay where `drawn` had
// them, even if that takes more height.
function layoutPhone(entries, width, room, fits, arrange, drawn) {
  for (let count = entries.length; count > 0; count--) {
    if (count === entries.length - 1 && count > 1) continue;    // Other is for two or more
    const rest = entries.slice(count);
    const shown = arrange(entries.slice(0, count));
    for (const pack of [packAsDrawn.bind(null, drawn), packRows]) {
      for (const factor of PHONE_HEIGHTS) {
        const height = Math.round(room * factor);
        const cells = pack(shown, width, height - (rest.length ? PHONE_OTHER_HEIGHT : 0), fits);
        if (cells) return {cells, rest, height};
      }
    }
  }
  return {cells: [], rest: [], height: room};
}

// Largest first, or by color and then largest first (the sort is stable). A
// branch's own passages come last: closed, its tile shows them as blank space
// after the codes.
function arrangePhone(entries) {
  const byColor = prefs.arrange === 'color';
  const colorOf = ({node}) => getOverviewEffectiveColor(node.id);
  return [...entries].sort((a, b) => (!a.node || !b.node ? Number(!a.node) - Number(!b.node)
    : byColor ? compareColors(colorOf(a), colorOf(b)) : 0));
}

// How much room labels take, for tiles and for the codes inside them.
function phoneType(canvas) {
  const {fontSize, fontFamily} = getComputedStyle(canvas);
  const context = document.createElement('canvas').getContext('2d');
  const measured = new Map();
  const textWidth = (text, font) => {
    const key = font + text;
    if (!measured.has(key)) {
      context.font = `${font} ${fontFamily}`;
      measured.set(key, context.measureText(text).width);
    }
    return measured.get(key);
  };
  const bold = `600 ${fontSize}`;
  const small = '400 12px';
  // The lines a name wraps to without breaking a word, or 0 if it can't.
  const linesOf = (name, inner, font) => {
    let lines = 1;
    let used = 0;
    for (const word of name.trim().split(/\s+/)) {
      const wordWidth = textWidth(word, font);
      if (wordWidth > inner && inner < PHONE_WORD_MAX) return 0;
      const joined = used ? used + textWidth(' ', font) + wordWidth : wordWidth;
      if (used && joined > inner) {
        lines++;
        used = wordWidth;
      } else {
        used = joined;
      }
    }
    return Math.min(lines, PHONE_NAME_LINES);
  };
  return {
    // A tile's name with its count beside it, or below when there is no room.
    tile({name, count, chip}, width) {
      const inner = Math.floor(width) - 2 * PHONE_INSET - 1;
      const meta = textWidth(String(count), bold) + (chip ? textWidth(chip, bold) + PHONE_CHIP_ROOM : 0);
      const lines = linesOf(name, inner, bold);
      if (!lines || meta > inner) return null;
      const inline = textWidth(name, bold) + 6 + meta <= inner;
      return {inline, height: (inline ? 1 : lines + 1) * PHONE_LINE + 2 * PHONE_INSET};
    },
    nested({name, count}, width) {
      const inner = Math.floor(width) - 2 * NEST_INSET - 1;
      const lines = linesOf(name, inner, small);
      if (!lines) return null;
      return {counted: textWidth(name, small) + 5 + textWidth(String(count), small) <= inner,
        height: lines * NEST_LINE + NEST_INSET};
    },
  };
}

// Draw the codes under `id` into a box, each with an area in proportion, and
// the codes under those in turn. Codes too small to name are merged into one
// block, "+3"; when none can be named, they are drawn without names. What is
// left of the box stands for the passages on `id` itself. True when every code
// right under `id` is named. Opening the tile keeps to the rows drawn here.
function drawNested(parent, id, box, level, context) {
  const {model, byCodes, type, visibleIds} = context;
  drawnInside.delete(id);
  const entries = model.kids.get(id).map(node => ({node, name: node.name, count: model.total.get(node.id),
    weight: weightOf(node.id, model, byCodes)})).sort((a, b) => b.weight - a.weight);
  if (!entries.length || box.w < NEST_SPECK || box.h < NEST_SPECK) return false;
  const inside = entries.reduce((sum, entry) => sum + entry.weight, 0);
  const share = inside / (inside + (byCodes ? 0 : model.own.get(id)));
  // The same area from full width to full height: some shape may suit the names.
  const shapes = [1, 0.85, 0.7, 0.55, 0.4, share].filter(part => part >= share)
    .map(part => ({w: box.w * part, h: box.h * share / part}));
  const fits = (entry, w, h) => {
    const label = w >= NEST_MIN && h >= NEST_MIN && type.nested(entry, w);
    return Boolean(label) && label.height <= Math.floor(h);
  };

  let cells = null;
  let named = 0;
  for (let count = entries.length; count > 0 && !cells; count--) {
    const rest = entries.slice(count);
    const shown = arrangePhone(entries.slice(0, count));
    if (rest.length) {
      const codes = rest.reduce((sum, {node}) => sum + 1 + model.size.get(node.id), 0);
      shown.push({node: null, name: `+${codes}`, ids: rest.map(({node}) => node.id),
        count: rest.reduce((sum, entry) => sum + entry.count, 0),
        weight: rest.reduce((sum, entry) => sum + entry.weight, 0)});
    }
    for (const {w, h} of shapes) {
      const packed = packRows(shown, w, h, fits, NEST_MIN);
      if (packed && (!cells || worstAspect(packed) < worstAspect(cells))) {
        cells = packed;
        named = count;
        const rows = [...new Set(packed.map(cell => cell.y))].map(y => packed.filter(cell => cell.y === y));
        drawnInside.set(id, {rows: rows.map(row => row.filter(({entry}) => entry.node).map(({entry}) => entry.node.id)),
          moreInRow: rest.length > 0 && rows.at(-1).length > 1,
          beside: share < 1 && h >= box.h - 1});
      }
    }
  }
  cells ??= shapes.map(({w, h}) => packTiles(entries, 0, 0, w, h))
    .reduce((best, other) => (worstAspect(other) < worstAspect(best) ? other : best));

  for (const cell of cells) {
    const {node, name, count, ids} = cell.entry;
    if (cell.w < NEST_SPECK || cell.h < NEST_SPECK) continue;
    const element = h('div', {class: `map-nest${node ? ' map-item' : ' more'}`, 'data-code-id': node ? node.id : null});
    element.style.setProperty('--tint', `${tint(level)}%`);
    const {width, height} = place(element, {...cell, x: box.x + cell.x, y: box.y + cell.y});
    if ((ids ?? [node.id]).every(code => isDim(code, visibleIds))) element.classList.add('dim');
    let top = NEST_GAP;
    if (named) {
      const label = type.nested(cell.entry, width) ?? {height: NEST_LINE};
      element.append(h('div', {class: 'map-nest-name'}, name,
        node && label.counted ? h('span', {class: 'map-count'}, String(count)) : null));
      top = (label.counted ? NEST_LINE + NEST_INSET : label.height) + 1;
    }
    parent.append(element);
    if (node) {
      // Inside its own 1px border.
      drawNested(element, node.id, {x: NEST_GAP - 1, y: top, w: width - 2 * NEST_GAP, h: height - top - NEST_GAP - 1},
        level + 1, context);
    }
  }
  return named === entries.length;
}

function drawPhoneTreemap(container, model, options, scrolled) {
  const {handlers, visibleIds} = options;
  const byCodes = sizedByCodes(model);
  const entries = model.kids.get(zoomId).map(node => {
    const below = model.size.get(node.id);
    return {node, name: node.name, weight: weightOf(node.id, model, byCodes),
      count: model.total.get(node.id), chip: below ? `+${below} ›` : ''};
  });
  // Passages coded on the zoomed branch itself, not refined into a child.
  const direct = zoomId !== ALL && !byCodes ? model.own.get(zoomId) : 0;
  if (direct) entries.push({node: null, name: 'Coded directly', weight: direct, count: direct, chip: ''});
  entries.sort((a, b) => b.weight - a.weight);

  const canvas = h('div', {class: 'map-treemap', role: 'group', 'aria-label': 'Codebook treemap'});
  container.append(canvas);
  const pane = container.parentElement;
  const width = canvas.clientWidth;
  const type = phoneType(canvas);
  const fits = (entry, w, h) => w >= PHONE_TILE_MIN && h >= PHONE_TILE_MIN
    && type.tile(entry, w)?.height <= Math.floor(h);
  const bottom = parseFloat(getComputedStyle(pane).paddingBottom) || 0;
  let crumbs = null;
  // The crumbs take some of the room, and whether they show depends on the page.
  const layOut = remaining => {
    crumbs?.remove();
    crumbs = null;
    if (zoomId !== ALL || otherPage) {
      crumbs = breadcrumb(model, handlers);
      if (zoomId !== ALL) {
        crumbs.append(h('button', {type: 'button', class: 'map-read', 'data-focus': 'tool:read',
          onclick: () => handlers.onToggleOverview(zoomId)}, 'Read passages'));
      }
      canvas.before(crumbs);
    }
    // A short screen has no room for both lines.
    container.querySelector('.map-summary').hidden = Boolean(crumbs && container.querySelector('.map-bar.wide'));
    // Open help or options push the map down rather than laying it out anew.
    const panels = [...container.querySelectorAll('.map-help, .map-options')]
      .reduce((sum, panel) => sum + panel.offsetHeight, 0);
    const top = canvas.getBoundingClientRect().top - pane.getBoundingClientRect().top + pane.scrollTop - panels;
    return layoutPhone(remaining, width, Math.max(360, Math.floor(pane.clientHeight - top - bottom)), fits, arrangePhone,
      drawnInside.get(zoomId));
  };

  // Go through the pages of Other to the one that was open, or to a code being
  // pointed out for the first time.
  const wanted = reveal && !reveal.scrolled ? entries.find(({node}) => node
    && (node.id === reveal.id || overviewIsDescendant(reveal.id, node.id))) : null;
  const target = otherPage;
  let remaining = entries;
  otherPage = 0;
  let layout = layOut(remaining);
  while (layout.rest.length && (wanted ? layout.rest.includes(wanted) : otherPage < target)) {
    otherPage++;
    remaining = layout.rest;
    layout = layOut(remaining);
  }

  const {cells, rest, height} = layout;
  canvas.style.height = `${height}px`;
  for (const cell of cells) canvas.append(makePhoneTile(cell, {model, byCodes, type, visibleIds}, options));
  if (rest.length) {
    const nodes = rest.filter(entry => entry.node).map(entry => entry.node);
    const other = h('button', {type: 'button', class: 'map-other', 'data-focus': 'other',
      onclick: () => zoomTo(zoomId, otherPage + 1)},
    h('span', {class: 'map-other-name'}, 'Other'),
    h('span', {}, zoomId === ALL ? plural(nodes.length, 'smaller category', 'smaller categories')
      : plural(nodes.length, 'smaller code')),
    h('span', {class: 'map-other-count'}, `${rest.reduce((sum, entry) => sum + entry.count, 0)} ›`));
    if (nodes.every(node => isDim(node.id, visibleIds))) other.classList.add('dim');
    canvas.append(other);
  }
  // Emptying the map let go of the reader's place in it.
  pane.scrollTop = scrolled;
}

// The whole tile is one target: a branch opens, and a code shows its passages.
function makePhoneTile(cell, context, options) {
  const {model, type, visibleIds} = context;
  const {handlers} = options;
  const {node, name, count, chip} = cell.entry;
  const id = node ? node.id : zoomId;
  const run = () => (chip ? zoomTo(id) : handlers.onToggleOverview(id));
  const element = h('div', {class: `map-tile phone${node ? ' map-item' : ' own'}${chip ? ' branch' : ''}`
    + `${count === 0 ? ' unused' : ''}`, 'data-code-id': node ? id : null});
  element.style.setProperty('--code-color', getOverviewEffectiveColor(id));
  element.style.setProperty('--tint', `${tint(1)}%`);
  const {width, height} = place(element, cell);
  const label = type.tile(cell.entry, width) ?? {inline: false, height: 2 * PHONE_LINE + 2 * PHONE_INSET};
  let named = false;
  if (chip) {
    const nest = h('div', {class: 'map-nests', 'aria-hidden': 'true'});
    // Inside the tile's own 2px border, and close under its label.
    const top = label.height - PHONE_INSET;
    named = drawNested(nest, id, {x: NEST_GAP, y: top, w: width - 4 - 2 * NEST_GAP, h: height - 4 - top - NEST_GAP}, 2, context);
    element.append(nest);
  }
  element.append(h('div', {class: `map-label${label.inline ? ' inline' : ''}`},
    renaming?.id === node?.id && node ? renameInput(node, handlers)
      : h('button', {type: 'button', class: 'map-name', 'data-focus': `name:${node ? id : 'own'}`,
        onkeydown: event => {
          if (event.key === 'F2' && node) {
            event.preventDefault();
            startRename(id);
          }
        }},
        h('span', {class: 'map-name-text'}, ...highlighted(name, node ? options.nameHighlights?.get(id) : []))),
    h('span', {class: 'map-meta'}, h('span', {class: 'map-count'}, String(count)),
      chip ? h('span', {class: 'map-chip', 'aria-label': `${plural(model.size.get(id), 'code')} inside`},
        named ? '›' : chip) : null)));
  element.addEventListener('click', event => {
    if (!event.target.closest('input, .map-actions')) run();
  });
  if (!node) return element;

  if (isDim(id, visibleIds)) element.classList.add('dim');
  const bar = h('span', {class: 'map-actions'}, h('span', {class: 'map-actions-name'}, name),
    h('span', {class: 'map-actions-controls'}, actionButtons(node, model, handlers)));
  element.append(bar);
  attachTreemapActions(element, bar);
  attachDrag(element, element, id);
  attachDrop(element, id, () => 'inside', handlers);
  return element;
}

// --- drag and drop -------------------------------------------------------------
// Codes dragged from the sidebar drop here too, and the other way round: both
// use state.draggedCodeId.

function dropMove(targetId, zone, handlers) {
  const dragged = state.overviewById.get(state.draggedCodeId);
  if (!dragged) return null;
  const from = dragged.parentId || null;
  if (zone === 'inside') {
    const parentId = targetId || null;
    if (parentId === dragged.id || from === parentId
        || (parentId && overviewIsDescendant(parentId, dragged.id))) return null;
    return () => {
      if (parentId) folded.delete(parentId);
      revealInCodebookMap(dragged.id);
      handlers.onReparentOverviewCode(dragged.id, parentId);
    };
  }
  const target = state.overviewById.get(targetId);
  if (!target || target.id === dragged.id) return null;
  const parentId = target.parentId || null;
  if (parentId && (parentId === dragged.id || overviewIsDescendant(parentId, dragged.id))) return null;
  const siblings = getOverviewChildren(parentId);
  const index = siblings.findIndex(node => node.id === target.id) + (zone === 'after' ? 1 : 0);
  if (from === parentId) {
    const current = siblings.findIndex(node => node.id === dragged.id);
    if (index === current || index === current + 1) return null;
  }
  return () => {
    revealInCodebookMap(dragged.id);
    handlers.onReorderOverviewCode(dragged.id, index, parentId);
  };
}

const DROP_MARKS = ['drop-before', 'drop-after', 'drop-inside'];

function clearDropMarks() {
  document.querySelectorAll('#codebook-map .drop-before, #codebook-map .drop-after, #codebook-map .drop-inside')
    .forEach(element => element.classList.remove(...DROP_MARKS));
}

function attachDrag(handle, item, id) {
  if (renaming?.id === id) return;
  handle.draggable = true;
  handle.addEventListener('dragstart', event => {
    event.stopPropagation();
    state.draggedCodeId = id;
    event.dataTransfer.effectAllowed = 'move';
    event.dataTransfer.setData('text/plain', id);
    // After the browser has taken its drag image, so that stays opaque.
    setTimeout(() => {
      if (state.draggedCodeId !== id) return;
      item.classList.add('dragged');
      item.closest('#codebook-map')?.classList.add('dragging');
    });
  });
}

function attachDrop(target, id, zoneOf, handlers) {
  target.addEventListener('dragover', event => {
    const zone = zoneOf(event);
    const move = dropMove(id, zone, handlers);
    target.classList.remove(...DROP_MARKS);
    if (!move) return;
    event.preventDefault();
    event.dataTransfer.dropEffect = 'move';
    target.classList.add(`drop-${zone}`);
  });
  target.addEventListener('dragleave', event => {
    if (!target.contains(event.relatedTarget)) target.classList.remove(...DROP_MARKS);
  });
  target.addEventListener('drop', event => {
    const move = dropMove(id, zoneOf(event), handlers);
    clearDropMarks();
    if (!move) return;
    event.preventDefault();
    event.stopPropagation();
    move();
  });
}

// A drag can end anywhere (or be cancelled with Escape), including one that
// started in the sidebar.
document.addEventListener('dragend', () => {
  clearDropMarks();
  document.querySelectorAll('#codebook-map .dragged').forEach(item => item.classList.remove('dragged'));
  document.getElementById('codebook-map')?.classList.remove('dragging');
  state.draggedCodeId = null;
});
