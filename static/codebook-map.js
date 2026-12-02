// While no transcript is open, the main pane draws the shared codebook as a
// tree, left to right: All codes, then each category, then its codes. It edits
// through the sidebar's overview handlers, so both views save the same way and
// are redrawn from the same state after every change.
//
// Folding here belongs to the map, apart from the sidebar's: the sidebar is
// for finding one code, the map for seeing the codebook's shape.

import {h} from './dom.js';
import {state, getOverviewChildren, getOverviewEffectiveColor, overviewIsDescendant} from './state.js';

const ROW = 30;           // vertical pitch of one visible row; chips are 24px tall
const CATEGORY_GAP = 12;  // extra room between top-level categories
const LINK_SPAN = [44, 88];  // horizontal room for the links between two columns: least, most
const ALL = '';           // the synthetic "All codes" node: drop a code here to make it top-level
const SVG = 'http://www.w3.org/2000/svg';

const folded = new Set();
let firstFold = true;
let renaming = null;      // {id, draft, fresh} while a name is being edited
let generation = 0;       // bumped per render, so a rename input that was replaced never commits
let reveal = null;        // {id, at, scrolled}: a code being pointed out
const REVEAL_MS = 1800;   // matches the map-flash animation
let last = null;          // the last render's container and options, to redraw from

// Point out a code the next time the map is drawn (after returning from its
// passages, or after it was moved), opening any folds that hide it.
export function revealInCodebookMap(codeId) {
  reveal = {id: codeId, at: performance.now(), scrolled: false};
  const seen = new Set();
  let node = state.overviewById.get(codeId);
  while (node?.parentId && !seen.has(node.id)) {
    seen.add(node.id);
    folded.delete(node.parentId);
    node = state.overviewById.get(node.parentId);
  }
}

function redraw() {
  if (last) renderCodebookMap(last.container, last.options);
}

export function renderCodebookMap(container, options) {
  last = {container, options};
  generation += 1;
  const focused = container.contains(document.activeElement) ? document.activeElement.dataset.focus : null;
  container.replaceChildren();
  container.classList.remove('dragging');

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
  if (renaming && !state.overviewById.has(renaming.id)) renaming = null;
  if (firstFold) {
    firstFold = false;
    foldToFit(model, container);
  }

  const visibleIds = options.visibleIds || null;
  const {items, height} = layout(model, visibleIds);
  const canvas = h('div', {class: 'map-canvas', role: 'group', 'aria-label': 'Codebook map'});
  container.append(header(model, options.handlers), hint(), canvas);
  drawItems(canvas, items, model, options);

  const input = canvas.querySelector('.map-rename');
  if (input) {
    input.focus();
    if (renaming.fresh) input.select();
    renaming.fresh = false;
  } else if (focused) {
    container.querySelector(`[data-focus="${CSS.escape(focused)}"]`)?.focus();
  }
  canvas.style.height = `${height}px`;
  pointOut(canvas);
}

// Redraws can come in quick succession (a save, then the codebook reloaded),
// so the highlight carries on from where it was rather than starting over.
function pointOut(canvas) {
  const elapsed = reveal ? performance.now() - reveal.at : Infinity;
  if (elapsed >= REVEAL_MS) {
    reveal = null;
    return;
  }
  const item = canvas.querySelector(`.map-item[data-code-id="${CSS.escape(reveal.id)}"]`);
  if (!item) return;
  const chip = item.querySelector('.map-node');
  chip.style.animationDelay = `${-elapsed}ms`;
  chip.classList.add('flash');
  if (!reveal.scrolled) {
    reveal.scrolled = true;
    item.scrollIntoView({block: 'nearest', inline: 'nearest'});
  }
}

// --- model and layout ------------------------------------------------------

function buildModel() {
  const kids = new Map();    // id -> children, in the sidebar's order
  const total = new Map();   // id -> coded passages in its subtree
  const size = new Map();    // id -> number of codes below it
  const walk = id => {
    const children = getOverviewChildren(id);
    kids.set(id, children);
    let sum = id === ALL ? 0 : state.overviewCountsById.get(id) || 0;
    let below = 0;
    for (const child of children) {
      walk(child.id);
      sum += total.get(child.id);
      below += 1 + size.get(child.id);
    }
    total.set(id, sum);
    size.set(id, below);
  };
  walk(ALL);
  return {kids, total, size};
}

// The first view should about fill the screen. Categories always show their
// codes; deeper branches open shallowest first, in reading order, while they
// still fit, and the rest start folded. Reading on is one click.
function foldToFit(model, container) {
  const available = (container.parentElement?.clientHeight || window.innerHeight) - 150;
  const budget = Math.max(12, Math.floor(available / ROW));
  const categories = model.kids.get(ALL);
  let rows = (categories.length - 1) * CATEGORY_GAP / ROW;
  for (const category of categories) rows += Math.max(1, model.kids.get(category.id).length);
  const pending = categories.flatMap(category => model.kids.get(category.id));
  while (pending.length) {
    const node = pending.shift();
    const children = model.kids.get(node.id);
    if (!children.length) continue;
    if (rows + children.length - 1 <= budget) {
      rows += children.length - 1;
      pending.push(...children);
    } else {
      folded.add(node.id);
    }
  }
}

// Leaves take one row each, in order; a parent sits level with the middle of
// its children. While searching, a fold that hides a match is held open.
function layout(model, visibleIds) {
  const items = [];
  let cursor = 0;
  const place = (id, node, depth) => {
    const children = model.kids.get(id);
    const held = Boolean(visibleIds) && children.some(child => visibleIds.has(child.id));
    const item = {id, node, depth, children: [], held,
      open: children.length > 0 && (id === ALL || held || !folded.has(id))};
    items.push(item);
    if (item.open) {
      children.forEach((child, index) => {
        if (depth === 0 && index > 0) cursor += CATEGORY_GAP;
        item.children.push(place(child.id, child, depth + 1));
      });
      item.y = (item.children[0].y + item.children.at(-1).y) / 2;
    } else {
      item.y = cursor;
      cursor += ROW;
    }
    return item;
  };
  place(ALL, null, 0);
  return {items, height: cursor};
}

// --- drawing -----------------------------------------------------------------

function plural(count, word, words = `${word}s`) {
  return `${count} ${count === 1 ? word : words}`;
}

function header(model, handlers) {
  const codes = state.overviewCodeTree.length;
  const categories = model.kids.get(ALL).length;
  const passages = model.total.get(ALL);
  const unused = state.overviewCodeTree.filter(node => model.total.get(node.id) === 0).length;
  const branches = state.overviewCodeTree.filter(node => model.kids.get(node.id)?.length);

  const summary = h('p', {class: 'map-summary'},
    `${plural(codes, 'code')} in ${plural(categories, 'category', 'categories')} · `
    + `${plural(passages, 'coded passage')}`);
  if (unused) {
    summary.append(' · ', h('span', {class: 'map-unused-key', title: 'Codes with no coded passages in any transcript'},
      `${unused} unused`));
  }
  return h('div', {class: 'map-header'},
    h('div', {}, h('h2', {}, 'Codebook'), summary),
    h('div', {class: 'map-tools'},
      h('button', {type: 'button', 'data-focus': 'tool:unfold', disabled: folded.size === 0,
        onclick: () => { folded.clear(); redraw(); }}, 'Expand all'),
      h('button', {type: 'button', 'data-focus': 'tool:fold',
        disabled: branches.length === 0 || branches.every(node => folded.has(node.id)),
        onclick: () => { branches.forEach(node => folded.add(node.id)); redraw(); }}, 'Collapse all'),
      h('button', {type: 'button', 'data-focus': 'tool:add',
        onclick: () => handlers.onAddChildCode(null)}, '+ New code')));
}

function hint() {
  return h('p', {class: 'map-hint'},
    'Click a code to read its passages. Drag a code onto another to nest it, onto a code’s top or bottom edge '
    + 'to reorder, or onto All codes to make it a category.');
}

function emptyCodebook(handlers) {
  return h('div', {class: 'map-empty'},
    h('h2', {}, 'No codes yet'),
    h('p', {}, 'Open a transcript and select a passage to create the first code, or start the codebook here.'),
    h('button', {type: 'button', 'data-focus': 'tool:add', onclick: () => handlers.onAddChildCode(null)},
      '+ New code'));
}

function drawItems(canvas, items, model, options) {
  const elements = items.map(item => makeItem(item, model, options));
  canvas.append(...elements);

  // Columns are as wide as their widest item, so every level lines up.
  const widths = [];
  items.forEach((item, index) => {
    item.width = elements[index].offsetWidth;
    widths[item.depth] = Math.max(widths[item.depth] || 0, item.width);
  });
  // Spread the columns into a wide pane, within limits, for gentler links.
  const [least, most] = LINK_SPAN;
  const room = (canvas.parentElement.clientWidth - widths.reduce((sum, width) => sum + width, 0))
    / Math.max(1, widths.length - 1);
  const span = Math.max(least, Math.min(most, room));
  const columns = [0];
  widths.forEach((width, depth) => { columns[depth + 1] = columns[depth] + width + span; });
  items.forEach((item, index) => {
    item.x = columns[item.depth];
    elements[index].style.left = `${item.x}px`;
    elements[index].style.top = `${item.y}px`;
  });

  const heaviest = Math.max(1, ...model.kids.get(ALL).map(category => model.total.get(category.id)));
  const svg = document.createElementNS(SVG, 'svg');
  svg.setAttribute('class', 'map-links');
  svg.setAttribute('aria-hidden', 'true');
  for (const item of items) {
    const x1 = item.x + item.width;
    const y1 = item.y + ROW / 2;
    for (const child of item.children) {
      const x2 = child.x;
      const y2 = child.y + ROW / 2;
      const middle = (x1 + x2) / 2;
      const total = model.total.get(child.id);
      const path = document.createElementNS(SVG, 'path');
      path.setAttribute('d', `M${x1} ${y1}C${middle} ${y1} ${middle} ${y2} ${x2} ${y2}`);
      // Line weight follows how much has been coded down that branch.
      path.setAttribute('stroke-width', total ? (1.25 + 4.25 * Math.sqrt(total / heaviest)).toFixed(2) : '1');
      // Palette colors are light; darken them enough to read as lines.
      path.style.stroke = `color-mix(in srgb, ${getOverviewEffectiveColor(child.id)} 72%, #3c4043)`;
      if (!total) path.classList.add('unused');
      if (options.visibleIds && !options.visibleIds.has(child.id)) path.classList.add('dim');
      svg.append(path);
    }
  }
  const right = Math.max(...items.map(item => item.x + item.width));
  svg.setAttribute('width', right);
  svg.setAttribute('height', Math.max(...items.map(item => item.y)) + ROW);
  canvas.prepend(svg);
  canvas.style.width = `${right}px`;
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

function pathLabel(node) {
  const names = [];
  const seen = new Set();
  for (let at = node; at && !seen.has(at.id); at = state.overviewById.get(at.parentId)) {
    seen.add(at.id);
    names.unshift(at.name);
  }
  return names.join(' / ');
}

function actionButton(label, title, onclick, extraClass = '') {
  return h('button', {type: 'button', class: extraClass, title, 'aria-label': title, onclick}, label);
}

function makeItem(item, model, {handlers, visibleIds, nameHighlights}) {
  const {id, node, depth} = item;
  const total = model.total.get(id);
  const below = model.size.get(id);
  const kind = !node ? 'root' : depth === 1 ? 'category' : 'code';
  const chip = h('div', {class: `map-node ${kind}${node && total === 0 ? ' unused' : ''}`});
  const wrapper = h('div', {class: 'map-item', 'data-code-id': id}, chip);
  wrapper.style.setProperty('--code-color', node ? getOverviewEffectiveColor(id) : '#5f6368');
  if (visibleIds && node && !visibleIds.has(id)) wrapper.classList.add('dim');

  if (kind === 'category') {
    chip.append(h('button', {type: 'button', class: 'map-swatch', 'data-focus': `color:${id}`,
      title: 'Change color', 'aria-label': `Change color of ${node.name}`,
      onclick: event => handlers.onOpenColorPicker(id, event.currentTarget)}));
  }
  if (!node) {
    chip.append(h('span', {class: 'map-name', title: 'Drop a code here to make it a category'}, 'All codes'));
  } else if (renaming?.id === id) {
    chip.append(renameInput(node, handlers));
  } else {
    chip.append(h('button', {type: 'button', class: 'map-name', 'data-focus': `name:${id}`,
      title: `${pathLabel(node)}\nClick to read its passages · F2 to rename`,
      onclick: () => handlers.onToggleOverview(id),
      onkeydown: event => {
        if (event.key === 'F2') {
          event.preventDefault();
          startRename(id);
        }
      }}, ...highlighted(node.name, nameHighlights?.get(id))));
  }
  chip.append(h('span', {class: 'map-count', title: plural(total, 'coded passage')
    + (below ? `, with the ${plural(below, 'code')} below it` : '')}, String(total)));

  const actions = h('span', {class: 'map-actions'});
  if (node) {
    actions.append(actionButton('rename', `Rename ${node.name}`, () => startRename(id)));
    actions.append(actionButton('+ child', `Add a code under ${node.name}`, () => {
      folded.delete(id);
      handlers.onAddChildCode(id);
    }));
    // Unused everywhere, its whole subtree included: the same rule as the sidebar.
    if (total === 0) {
      actions.append(actionButton('delete', `Delete unused code ${node.name}`,
        () => handlers.onDeleteCodeNode(id), 'delete'));
    }
  } else {
    actions.append(actionButton('+ category', 'Add a top-level code', () => handlers.onAddChildCode(null)));
  }
  chip.append(actions);

  if (node && model.kids.get(id).length) {
    wrapper.append(h('button', {type: 'button', class: `map-toggle${item.open ? '' : ' folded'}`,
      'data-focus': `fold:${id}`, 'aria-expanded': String(item.open), disabled: item.held,
      title: item.held ? 'Open while searching'
        : item.open ? `Fold ${node.name}` : `Show the ${plural(below, 'code')} under ${node.name}`,
      onclick: () => {
        if (item.open) folded.add(id);
        else folded.delete(id);
        redraw();
      }}, item.open ? '−' : `+${below}`));
  }

  attachDrag(chip, wrapper, item, handlers);
  return wrapper;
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

// --- drag and drop -------------------------------------------------------------
// The middle of a code nests the dragged one inside it; its top or bottom edge
// places it just before or after, as a sibling. Codes dragged from the sidebar
// drop here too, and the other way round: both use state.draggedCodeId.

function dropZone(chip, item, event) {
  if (!item.node) return 'inside';
  const rect = chip.getBoundingClientRect();
  const at = (event.clientY - rect.top) / rect.height;
  return at < 0.28 ? 'before' : at > 0.72 ? 'after' : 'inside';
}

function dropMove(item, zone, handlers) {
  const dragged = state.overviewById.get(state.draggedCodeId);
  if (!dragged) return null;
  const from = dragged.parentId || null;
  if (zone === 'inside') {
    const parentId = item.node ? item.id : null;
    if (parentId === dragged.id || from === parentId
        || (parentId && overviewIsDescendant(parentId, dragged.id))) return null;
    return () => {
      if (parentId) folded.delete(parentId);
      revealInCodebookMap(dragged.id);
      handlers.onReparentOverviewCode(dragged.id, parentId);
    };
  }
  if (item.id === dragged.id) return null;
  const parentId = item.node.parentId || null;
  if (parentId && (parentId === dragged.id || overviewIsDescendant(parentId, dragged.id))) return null;
  const siblings = getOverviewChildren(parentId);
  const index = siblings.findIndex(node => node.id === item.id) + (zone === 'after' ? 1 : 0);
  if (from === parentId) {
    const current = siblings.findIndex(node => node.id === dragged.id);
    if (index === current || index === current + 1) return null;
  }
  return () => {
    revealInCodebookMap(dragged.id);
    handlers.onReorderOverviewCode(dragged.id, index, parentId);
  };
}

function clearDropMarks(root = document) {
  root.querySelectorAll('.map-node.drop-before, .map-node.drop-after, .map-node.drop-inside')
    .forEach(chip => chip.classList.remove('drop-before', 'drop-after', 'drop-inside'));
}

function attachDrag(chip, wrapper, item, handlers) {
  if (item.node && renaming?.id !== item.id) {
    chip.draggable = true;
    chip.addEventListener('dragstart', event => {
      state.draggedCodeId = item.id;
      event.dataTransfer.effectAllowed = 'move';
      event.dataTransfer.setData('text/plain', item.id);
      // After the browser has taken its drag image, so that stays opaque.
      setTimeout(() => {
        if (state.draggedCodeId !== item.id) return;
        wrapper.classList.add('dragged');
        wrapper.closest('#codebook-map')?.classList.add('dragging');
      });
    });
  }
  chip.addEventListener('dragover', event => {
    const zone = dropZone(chip, item, event);
    const move = dropMove(item, zone, handlers);
    chip.classList.remove('drop-before', 'drop-after', 'drop-inside');
    if (!move) return;
    event.preventDefault();
    event.dataTransfer.dropEffect = 'move';
    chip.classList.add(`drop-${zone}`);
  });
  chip.addEventListener('dragleave', event => {
    if (!chip.contains(event.relatedTarget)) chip.classList.remove('drop-before', 'drop-after', 'drop-inside');
  });
  chip.addEventListener('drop', event => {
    const move = dropMove(item, dropZone(chip, item, event), handlers);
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
  document.querySelectorAll('.map-item.dragged').forEach(item => item.classList.remove('dragged'));
  document.getElementById('codebook-map')?.classList.remove('dragging');
  state.draggedCodeId = null;
});
