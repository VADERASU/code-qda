// One row per exact source span. A passage can match several codes in the
// selected branch. Overlapping spans have their own notes and navigation.
import {layoutViewport} from './touch.js';
import {h} from './dom.js';
import {exportUrl} from './export.js';
import {state, getOverviewEffectiveColor} from './state.js';
import {searchCodes} from './code-search.js';
import {createTranscriptText} from './transcript-text.js';

const count = (n, noun) => `${n} ${noun}${n === 1 ? '' : 's'}`;
const codeName = id => state.overviewById.get(id)?.name || id;
const filename = file => file.split('/').at(-1).replace(/\.md$/, '');
const folder = file => file.split('/').slice(0, -1).join(' / ');
const button = (label, onclick, props) => h('button', {type: 'button', onclick, ...props}, label);

function setMember(set, key, include) {
  if (include) set.add(key);
  else set.delete(key);
}

function byDocument(passages) {
  const groups = new Map();
  for (const p of passages) {
    if (!groups.has(p.file)) groups.set(p.file, []);
    groups.get(p.file).push(p);
  }
  return groups;
}

function distribution(groups, jump) {
  const panel = h('details', {class: 'passage-distribution', open: groups.size <= 8},
    h('summary', {}, 'Position in each document'));
  const names = [...groups.keys()].map(filename);
  for (const [file, items] of groups) {
    const track = h('span', {class: 'passage-track', 'aria-hidden': true});
    for (const item of items) {
      if (item.stale) continue;
      const tick = h('i');
      tick.style.left = (100 * item.start / item.length) + '%';
      tick.style.width = (100 * (item.end - item.start) / item.length) + '%';
      track.append(tick);
    }
    const name = filename(file);
    const label = names.indexOf(name) === names.lastIndexOf(name) ? name : file;
    panel.append(button([h('span', {}, label), track, h('strong', {}, items.length)],
      () => jump(file), {class: 'passage-row', title: file, 'aria-label': `${file}, ${count(items.length, 'passage')}`}));
  }
  return panel;
}

function renderExcerpt(container, p, expanded) {
  if (p.stale) {
    container.textContent = p.context;
    return;
  }
  const before = expanded ? p.before : '';
  const source = before + p.context + (expanded ? p.after : '');
  const range = {start: before.length + p.contextStart, end: before.length + p.contextEnd};
  createTranscriptText(container).render(source, [{...range, annotations: [range]}],
    () => h('mark', {class: 'passage-highlight'}), p.file, false, Number(p.page) || 1);
}

function recodeForm(p, save, close) {
  const from = h('select', {'aria-label': 'Current code'}, p.matches.map(a =>
    h('option', {value: a.id}, codeName(a.codeId))));
  const to = h('select', {'aria-label': 'New code'}, h('option', {value: ''}, 'Choose a code…'),
    searchCodes(state.overviewCodeTree, '').filter(({node}) => !p.codes.includes(node.id))
      .map(({node, label}) => h('option', {value: node.id}, label)));
  const submit = h('button', {type: 'submit', disabled: true}, 'Move');
  const cancel = button('Cancel', close);
  const error = h('span', {role: 'alert'});
  to.onchange = () => { submit.disabled = !to.value; };
  const form = h('form', {class: 'passage-recode'}, 'Move', from, 'to', to, submit, cancel, error);
  form.onsubmit = async event => {
    event.preventDefault();
    from.disabled = to.disabled = cancel.disabled = submit.disabled = true;
    try {
      await save(p.file, p.matches.find(a => a.id === from.value), to.value);
    } catch (failure) {
      error.textContent = failure.message;
      from.disabled = to.disabled = cancel.disabled = submit.disabled = false;
    }
  };
  return form;
}

export function renderPassages(container, codeId, passages, actions, saved) {
  const main = document.getElementById('main');
  const view = saved || {
    pinned: new Set(), collapsed: new Set(), expanded: new Set(), threads: new Set(),
    filter: '', direct: false, related: '', comparing: false, memoOpen: true
  };
  const list = h('div', {class: 'instance-list'});
  list.style.setProperty('--passage-color', getOverviewEffectiveColor(codeId));
  const header = h('div', {class: 'instance-list-header', role: 'heading', 'aria-level': 1}, h('i'), codeName(codeId));
  const stats = h('div', {class: 'passage-stats', role: 'status'});
  const download = h('a', {class: 'passage-export', download: '', hidden: !passages.length,
    title: 'Every passage with this code, whichever filters are on below'}, 'Export CSV ↓');
  const memo = h('div', {class: 'passage-memo'});
  function showMemo() {
    const current = state.overviewById.get(codeId);
    if (!current) return memo.replaceChildren();
    const edit = () => actions.memo(current);
    if (!current.memo) {
      memo.replaceChildren(button('+ Add codebook memo', edit));
      return;
    }
    const details = h('details', {open: view.memoOpen}, h('summary', {}, 'Codebook memo'),
      h('div', {}, current.memo));
    details.ontoggle = () => { view.memoOpen = details.open; };
    memo.replaceChildren(details, button('Edit', edit, {'aria-label': 'Edit codebook memo'}));
  }
  showMemo();
  const overview = h('div');
  const results = h('div', {class: 'passage-results'});
  const tray = h('div', {class: 'passage-tray'});
  list.append(button('← Codebook', actions.back, {class: 'instance-list-back'}),
    header, stats, download, memo, overview, results, tray);
  container.replaceChildren(list);

  const byKey = new Map();
  for (const p of passages) {
    p.key = JSON.stringify([p.file, p.stale ? p.matches[0].id : p.start, p.end]);
    p.related = [...new Set([...p.codes, ...p.overlap])].filter(id => id !== codeId);
    byKey.set(p.key, p);
  }
  for (const key of view.pinned) if (!byKey.has(key)) view.pinned.delete(key);
  if (passages.length < 2) {
    view.pinned.clear();
    view.filter = view.related = '';
  }
  if (!view.pinned.size) view.comparing = false;
  const hasChildren = passages.some(p => p.matches.some(a => a.codeId !== codeId));
  if (!hasChildren) view.direct = false;

  function showTray() {
    const size = view.pinned.size;
    tray.hidden = !size;
    tray.replaceChildren(h('strong', {}, `${size} pinned`),
      button(view.comparing ? 'All passages' : 'Compare', () => {
        if (!view.comparing) view.listTop = main.scrollTop;
        view.comparing = !view.comparing;
        draw();
        main.scrollTop = view.comparing ? 0 : view.listTop;
      }), button('Clear', () => {
        view.pinned.clear();
        view.comparing = false;
        draw();
      }));
  }

  function relatedFilter(id, overlap) {
    view.related = view.related === id && view.overlap === overlap ? '' : id;
    view.overlap = overlap;
    view.filter = '';
    view.comparing = false;
    draw();
    main.scrollTop = 0;
  }

  function card(p) {
    const article = h('article', {class: 'instance-card'});
    const open = note => actions.open(p, note);
    const location = [p.page && 'p. ' + p.page, p.section].filter(Boolean);
    if (p.stale) location.push('Text changed · original selection');
    if (location.length) article.append(h('div', {class: 'passage-location'}, location.join('  /  ')));
    // A filter or comparison can move the same excerpt to a different
    // group. Reuse the parsed Markdown, including any loaded figures.
    const expanded = () => view.expanded.has(p.key);
    if (!p.excerpt) {
      p.excerpt = h('div', {class: 'instance-card-text'});
      renderExcerpt(p.excerpt, p, expanded());
    }
    const excerpt = p.excerpt;
    article.append(excerpt);
    const tags = h('div', {class: 'passage-tags'});
    for (const id of p.related) {
      const overlap = !p.codes.includes(id);
      const label = [h('i'), (overlap ? 'Overlaps · ' : '') + codeName(id)];
      const active = view.related === id && view.overlap === overlap;
      const tag = passages.length === 1 ? h('span', {}, label) : button(label, () => relatedFilter(id, overlap),
        {title: 'Filter by ' + label[1], 'aria-pressed': String(active)});
      tag.style.setProperty('--tag-color', getOverviewEffectiveColor(id));
      tags.append(tag);
    }
    if (tags.childElementCount) article.append(tags);
    const controls = h('div', {class: 'passage-actions'});
    article.append(controls);
    controls.append(button('Open source ↗', () => open(), {class: 'passage-open'}));
    if (p.before || p.after) {
      const context = button('', () => {
        setMember(view.expanded, p.key, !expanded());
        renderExcerpt(excerpt, p, expanded());
        update();
        if (context.getBoundingClientRect().top > Math.min(main.clientHeight, layoutViewport().height)) {
          excerpt.querySelector('.passage-highlight')?.scrollIntoView({block: 'center'});
        }
      }, {class: 'passage-context'});
      function update() {
        context.textContent = expanded() ? 'Less context' : 'More context';
        context.setAttribute('aria-expanded', expanded());
      }
      update();
      controls.append(context);
    }
    if (passages.length > 1) {
      const pin = button('', () => {
        setMember(view.pinned, p.key, !view.pinned.has(p.key));
        if (!view.pinned.size) view.comparing = false;
        if (article.closest('.passage-compare')) draw();
        else {
          updatePin();
          showTray();
        }
      }, {class: 'passage-pin'});
      function updatePin() {
        pin.textContent = view.pinned.has(p.key) ? 'Unpin' : 'Pin';
        pin.setAttribute('aria-pressed', view.pinned.has(p.key));
      }
      updatePin();
      controls.append(pin);
    }
    if (!p.stale && state.overviewCodeTree.length > p.codes.length) {
      const recode = button('Recode', () => {
        const form = recodeForm(p, actions.recode, () => {
          form.remove();
          recode.hidden = false;
          recode.focus();
        });
        controls.after(form);
        recode.hidden = true;
        form.querySelector('select:last-of-type').focus();
      });
      controls.append(recode);
    }
    if (p.notes.length) {
      const notes = h('details', {class: 'passage-notes', open: view.threads.has(p.key)},
        h('summary', {}, count(p.notes.length, 'note')));
      notes.ontoggle = () => setMember(view.threads, p.key, notes.open);
      for (const note of p.notes) {
        const meta = [note.by, note.comments > 1 && count(note.comments, 'comment')].filter(Boolean);
        notes.append(button([meta.length ? h('strong', {}, meta.join(' · ')) : null,
          h('span', {}, note.body), h('span', {}, 'Open discussion ↗')], () => open(note)));
      }
      article.append(notes);
    }
    article.onclick = event => {
      if (!event.target.closest('button, a, .passage-notes, form, .passage-tags') && window.getSelection().isCollapsed) open();
    };
    return article;
  }

  function draw() {
    overview.replaceChildren();
    results.replaceChildren();
    showTray();
    download.href = exportUrl('passages', {codeId, ...(view.direct ? {direct: '1'} : {})});
    const scope = view.direct ? passages.filter(p => p.codes.includes(codeId)) : passages;
    const withNotes = scope.filter(p => p.notes.length);
    const coCoded = scope.filter(p => p.codes.length > 1);
    const filtered = view.filter === 'notes' ? withNotes : view.filter === 'co' ? coCoded : scope;
    let shown = filtered;
    if (view.comparing) shown = [...view.pinned].map(key => byKey.get(key));
    else if (view.related) {
      shown = scope.filter(p => (view.overlap ? p.overlap : p.codes).includes(view.related));
    }
    const groups = byDocument(shown);
    const noteCount = shown.reduce((sum, p) => sum + p.notes.length, 0);
    const applications = shown.reduce((sum, p) => sum + (view.direct && !view.comparing ? 1 : p.matches.length), 0);
    stats.textContent = [count(shown.length, 'passage'), count(groups.size, 'document'),
      applications !== shown.length && count(applications, 'coding'),
      noteCount && count(noteCount, 'note')].filter(Boolean).join(' · ');

    const filters = h('div', {class: 'passage-filters'});
    if (!view.comparing) {
      if (hasChildren) {
        const direct = h('input', {type: 'checkbox', checked: !view.direct});
        direct.onchange = () => {
          view.direct = !direct.checked;
          view.filter = view.related = '';
          draw();
        };
        filters.append(h('label', {}, direct, 'Include subcodes'));
      }
      if (passages.length > 1 && (withNotes.length || coCoded.length || view.filter)) {
        for (const [key, label, total] of [['', 'All', scope.length], ['notes', 'With notes', withNotes.length],
          ['co', 'Co-coded', coCoded.length]]) {
          if (key && !total && view.filter !== key) continue;
          filters.append(button(`${label} ${total}`, () => {
            view.filter = key;
            view.related = '';
            draw();
          }, {'aria-pressed': String(!view.related && key === view.filter)}));
        }
      }
      if (view.related) filters.append(button((view.overlap ? 'Overlaps · ' : '') + codeName(view.related) + ' ×',
        () => relatedFilter(view.related, view.overlap), {'aria-pressed': 'true'}));
      if (filters.childElementCount) overview.append(filters);
    }
    if (!shown.length) {
      results.append(h('div', {class: 'passage-empty'}, passages.length ? 'No passages match these filters.' : 'No coded passages yet.'));
    }
    if (view.comparing) {
      const grid = h('div', {class: 'passage-compare'});
      for (const p of shown) grid.append(h('section', {}, h('strong', {}, filename(p.file)),
        h('div', {class: 'passage-folder'}, folder(p.file)), card(p)));
      results.append(grid);
      return;
    }
    const documents = new Map();
    if (shown.length > 1 && shown.some(p => !p.stale)) {
      overview.append(distribution(groups, file => {
        const section = documents.get(file);
        section.open = true;
        section.querySelector('summary').focus({preventScroll: true});
        section.scrollIntoView({block: 'start'});
      }));
    }
    for (const [file, items] of groups) {
      const section = h('details', {class: 'passage-doc', open: !view.collapsed.has(file)},
        h('summary', {}, h('span', {}, filename(file),
          folder(file) ? h('span', {class: 'passage-folder'}, folder(file)) : null),
        h('span', {}, count(items.length, 'passage'))));
      documents.set(file, section);
      section.ontoggle = () => setMember(view.collapsed, file, !section.open);
      results.append(section);
      for (const p of items) section.append(card(p));
    }
  }
  if (!saved && passages.length === 1) view.expanded.add(passages[0].key);
  draw();
  return {view, showMemo};
}
