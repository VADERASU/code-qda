// The open document's coded passages: the Passages menu in the file bar, which
// lists and searches them, and the stepper under it, which walks through the
// same list. The sidebar keeps only codes and counts, so a code's passages are
// reached through its name (the stepper) or its count (the menu).
import {h} from './dom.js';
import {state, getChildren, getCodeById, getCodePathLabel, getCodesUnder, getEffectiveColor} from './state.js';
import {isTouch, onPress, visibleViewport} from './touch.js';

const passages = n => `${n} passage${n === 1 ? '' : 's'}`;
const button = (label, onclick, props) => h('button', {type: 'button', onclick, ...props}, label);

// A search matches the phrase as typed, whatever the case, line breaks or
// style of apostrophe and quotation marks in the transcript.
function phrasePattern(query) {
  const words = query.trim().split(/\s+/).filter(Boolean).map(word => word
    .replace(/[.*+?^${}()|[\]\\]/g, '\\$&')
    .replace(/['‘’]/g, "['‘’]")
    .replace(/["“”]/g, '["“”]'));
  return words.length ? new RegExp(words.join('\\s+'), 'iu') : null;
}

// Codings store the Markdown source. List and search the words as they read,
// without line breaks or emphasis and code marks.
const plain = text => text.replace(/\*\*|`/g, '')
  .replace(/(^|[\s("'“‘])\*(?=\S)/g, '$1')
  .replace(/(\S)\*(?=$|[\s).,;:!?"'”’])/g, '$1')
  .replace(/\s+/g, ' ').trim();

const isPlaced = a => !a.stale && Number.isInteger(a.start) && Number.isInteger(a.end)
  && a.start >= 0 && a.start < a.end && a.end <= state.rawText.length;

const swatch = codeId => {
  const el = h('span', {class: 'passages-swatch', 'aria-hidden': 'true'});
  el.style.background = getEffectiveColor(codeId);
  return el;
};

// `show(annotation)` scrolls to a passage; `mark(annotation or null)` keeps
// the current one highlighted; `keepPlace(change)` holds the text still while
// `change` alters the height of the bar above it.
export function createDocumentPassages({menu, stepper, show, mark, keepPlace}) {
  const summary = menu.querySelector('summary');
  const total = menu.querySelector('#passages-count');
  const panel = menu.querySelector('.passages-panel');

  let file = null;
  let codeId = null;     // the code whose branch is listed, or null for all
  let query = '';
  let current = null;    // the coding the stepper is on
  let stepping = false;

  const search = h('input', {type: 'search', class: 'passages-search', autocomplete: 'off', spellcheck: 'false',
    placeholder: 'Search passage text…', 'aria-label': 'Search passage text'});
  const filter = h('select', {class: 'passages-code', 'aria-label': 'Code'});
  const status = h('p', {class: 'passages-status', role: 'status'});
  const list = h('div', {class: 'passages-list'});
  panel.append(h('div', {class: 'passages-controls'}, search, filter), status, list);

  const stepSwatch = h('span', {class: 'passages-swatch', 'aria-hidden': 'true'});
  const stepName = h('span', {class: 'stepper-name'});
  const stepPosition = h('span', {class: 'stepper-position', role: 'status'});
  stepper.append(stepSwatch, stepName,
    button('‹', () => step(-1), {class: 'stepper-previous', 'aria-label': 'Previous passage', title: 'Previous passage'}),
    stepPosition,
    button('›', () => step(1), {class: 'stepper-next', 'aria-label': 'Next passage', title: 'Next passage'}),
    button('List', openMenu, {class: 'stepper-list', 'aria-label': 'List these passages', title: 'List these passages'}),
    button('×', close, {class: 'stepper-close', 'aria-label': 'Close passage stepper', title: 'Close'}));

  // Document order; codings whose text has since changed have no place in it.
  function ordered() {
    const known = state.annotations.filter(a => getCodeById(a.codeId));
    return [...known.filter(isPlaced).sort((a, b) => a.start - b.start || b.end - a.end),
      ...known.filter(a => !isPlaced(a))];
  }

  function inScope() {
    if (!codeId) return ordered();
    const ids = new Set([codeId, ...getCodesUnder(codeId).map(node => node.id)]);
    return ordered().filter(a => ids.has(a.codeId));
  }

  function matching() {
    const pattern = phrasePattern(query);
    const scope = inScope();
    return pattern ? scope.filter(a => pattern.test(plain(a.text))) : scope;
  }

  // --- the stepper ------------------------------------------------------------

  function setStepping(on) {
    stepping = on;
    if (stepper.hidden === on) keepPlace(() => { stepper.hidden = !on; });
  }

  function drawStepper() {
    if (!stepping) return;
    const items = matching().filter(isPlaced);
    // Nothing left to step through, unless a search is still being typed.
    if (!items.length && !query.trim()) {
      close();
      return;
    }
    const name = codeId ? getCodeById(codeId).name : 'All codes';
    stepName.textContent = query.trim() ? `${name} · “${query.trim()}”` : name;
    stepName.title = codeId ? getCodePathLabel(codeId) : name;
    stepSwatch.hidden = !codeId;
    if (codeId) stepSwatch.style.background = getEffectiveColor(codeId);
    // A coding removed or moved to another code leaves the list, but the
    // stepper stays where it was in the text.
    const index = items.findIndex(a => a.id === current?.id);
    if (index >= 0) current = items[index];
    stepPosition.textContent = items.length ? `${index < 0 ? '–' : index + 1} of ${items.length}` : 'No matches';
    mark(index < 0 ? null : current);
  }

  function goTo(annotation) {
    current = annotation;
    setStepping(true);
    drawStepper();
    show(annotation);
  }

  function step(by) {
    const items = matching().filter(isPlaced);
    if (!items.length) return;
    const index = items.findIndex(a => a.id === current?.id);
    let next = index + by;
    if (index < 0) {
      const after = items.findIndex(a => a.start >= current.start);
      next = by > 0 ? after : (after < 0 ? items.length : after) - 1;
      if (by > 0 && after < 0) next = 0;
    }
    goTo(items[(next + items.length) % items.length]);
  }

  function close() {
    const focused = stepper.contains(document.activeElement);
    current = null;
    mark(null);
    setStepping(false);
    if (focused) summary.focus({preventScroll: true});
  }

  // --- the menu ---------------------------------------------------------------

  function drawFilter() {
    const counts = new Map();
    for (const a of ordered()) counts.set(a.codeId, (counts.get(a.codeId) || 0) + 1);
    filter.replaceChildren(h('option', {value: ''}, 'All codes'));
    (function add(parentId) {
      for (const node of getChildren(parentId)) {
        const n = [node, ...getCodesUnder(node.id)].reduce((sum, {id}) => sum + (counts.get(id) || 0), 0);
        if (!n && node.id !== codeId) continue;
        filter.append(h('option', {value: node.id}, `${getCodePathLabel(node.id)} (${n})`));
        add(node.id);
      }
    })(null);
    filter.value = codeId || '';
  }

  function quote(annotation, pattern) {
    const text = plain(annotation.text);
    const match = pattern?.exec(text);
    if (!match) return h('span', {class: 'passages-quote'}, text);
    // Start a long passage near the match, so it is among the lines shown.
    let from = 0;
    if (match.index > 80) from = text.indexOf(' ', match.index - 60) + 1;
    if (from > match.index) from = match.index;
    const end = match.index + match[0].length;
    return h('span', {class: 'passages-quote'}, (from ? '… ' : '') + text.slice(from, match.index),
      h('mark', {}, match[0]), text.slice(end));
  }

  function drawList() {
    const pattern = phrasePattern(query);
    const items = matching();
    const all = inScope().length;
    status.textContent = pattern ? `${items.length} of ${passages(all)}` : all ? passages(all)
      : codeId ? 'No passages with this code yet.' : 'No coded passages yet. Select text to begin.';
    list.replaceChildren(...items.map(a => {
      const placed = isPlaced(a);
      return button([quote(a, pattern), h('span', {class: 'passages-item-code'}, swatch(a.codeId), getCodePathLabel(a.codeId)),
        placed ? null : h('span', {class: 'passages-item-code'}, 'Text changed since')],
      () => { menu.open = false; goTo(a); },
      {class: 'passages-item', disabled: !placed, 'aria-current': stepping && a.id === current?.id ? 'true' : null});
    }));
  }

  // The keyboard covers part of a phone's screen; end the list above it.
  function fit() {
    if (!menu.open) return;
    panel.style.maxHeight = `${Math.max(160, visibleViewport().bottom - panel.getBoundingClientRect().top - 12)}px`;
  }

  function drawMenu() {
    drawFilter();
    drawList();
    fit();
  }

  function openMenu() {
    menu.open = true;
    drawMenu();
    list.scrollTop = 0;
    list.querySelector('[aria-current]')?.scrollIntoView({block: 'nearest'});
    // Focus in the field would bring up a phone's keyboard over the list.
    (isTouch() ? panel : search).focus({preventScroll: true});
  }

  // The stepper follows the list, so what it counts is what the menu shows.
  function rescope() {
    drawList();
    if (stepping) drawStepper();
  }

  search.addEventListener('input', () => {
    query = search.value;
    list.scrollTop = 0;
    rescope();
  });
  filter.addEventListener('change', () => {
    codeId = filter.value || null;
    list.scrollTop = 0;
    rescope();
  });
  menu.addEventListener('toggle', () => { if (menu.open) drawMenu(); });
  menu.addEventListener('keydown', event => {
    if (event.key !== 'Escape' || !menu.open) return;
    event.preventDefault();
    event.stopPropagation();
    menu.open = false;
    summary.focus();
  });
  onPress(document, event => {
    if (menu.open && !menu.contains(event.target)) menu.open = false;
  });
  window.addEventListener('resize', fit);
  window.visualViewport?.addEventListener('resize', fit);

  function setScope(id) {
    codeId = id;
    query = search.value = '';
  }

  return {
    // After any change to the document, its codings or the codebook.
    refresh() {
      if (file !== state.currentFile) {
        file = state.currentFile;
        menu.open = false;
        setScope(null);
        close();
      }
      if (codeId && !getCodeById(codeId)) {
        setScope(null);
        close();
      }
      const count = ordered().length;
      total.textContent = count ? String(count) : '';
      drawStepper();
      if (menu.open) drawMenu();
    },
    // Go to the first passage of a code or its subcodes, and step from there.
    start(id) {
      setScope(id);
      const first = inScope().find(isPlaced);
      if (first) goTo(first);
    },
    // List the passages of a code and its subcodes.
    list(id) {
      setScope(id);
      if (stepping) drawStepper();
      openMenu();
    }
  };
}
