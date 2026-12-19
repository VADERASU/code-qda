// The dialog for merging one code into another (POST /api/merge-code). It
// lists the codes the merge could go into, then says what will happen before
// anything does: the merge rewrites codings in every transcript.
import {searchCodes} from './code-search.js';

const dialog = document.getElementById('merge-dialog');
const title = document.getElementById('merge-title');
const search = document.getElementById('merge-search');
const list = document.getElementById('merge-list');
const summary = document.getElementById('merge-summary');
const cancelButton = document.getElementById('merge-cancel');
const confirmButton = document.getElementById('merge-confirm');

// {source, tree, colorOf, count, onMerge, excluded, subcodes, target, busy}
let current = null;

function subtreeIds(tree, codeId) {
  const ids = new Set([codeId]);
  for (let grew = true; grew;) {
    grew = false;
    for (const node of tree) {
      if (!ids.has(node.id) && ids.has(node.parentId)) {
        ids.add(node.id);
        grew = true;
      }
    }
  }
  return ids;
}

const plural = (n, one, many) => `${n} ${n === 1 ? one : many}`;

function describe() {
  const {source, target, count, subcodes} = current;
  const from = `“${source.name}”`;
  const into = `“${target.name}”`;
  const parts = [count == null ? `Every coding of ${from} becomes ${into}.`
    : count === 0 ? `${from} has no codings of its own.`
    : `${plural(count, 'coding', 'codings')} of ${from} ${count === 1 ? 'becomes' : 'become'} ${into}.`];
  if (source.memo) parts.push(target.memo ? 'Both codebook memos will be kept together.' : `Its codebook memo moves to ${into}.`);
  if (subcodes) {
    parts.push(subcodes === 1 ? `Its sub-code moves under ${into}.` : `Its ${subcodes} sub-codes move under ${into}.`);
  }
  parts.push(`${from} leaves the codebook. A backup copy is saved first.`);
  return parts.join(' ');
}

function choose(node) {
  current.target = node;
  for (const option of list.querySelectorAll('.merge-option')) {
    option.setAttribute('aria-pressed', String(option.dataset.codeId === node.id));
  }
  summary.classList.remove('error');
  summary.textContent = describe();
  confirmButton.textContent = `Merge into “${node.name}”`;
  confirmButton.disabled = false;
}

function renderOptions() {
  const {tree, excluded, colorOf, target} = current;
  // Paths come from the whole tree; a code outside the merged subtree never
  // has an ancestor inside it.
  const matches = searchCodes(tree, search.value).filter(entry => !excluded.has(entry.node.id));
  list.replaceChildren();
  if (!matches.length) {
    const empty = document.createElement('p');
    empty.className = 'merge-empty';
    empty.textContent = tree.some(node => !excluded.has(node.id))
      ? 'No code matches.' : 'There is no other code to merge into.';
    list.append(empty);
    return;
  }
  for (const entry of matches) {
    const option = document.createElement('button');
    option.type = 'button';
    option.className = 'merge-option';
    option.dataset.codeId = entry.node.id;
    option.setAttribute('aria-pressed', String(entry.node.id === target?.id));
    const swatch = document.createElement('span');
    swatch.className = 'merge-swatch';
    swatch.style.background = colorOf(entry.node.id);
    const label = document.createElement('span');
    label.className = 'merge-label';
    const name = document.createElement('span');
    name.className = 'merge-name';
    name.textContent = entry.node.name;
    label.append(name);
    const parentEnd = entry.path.at(-2)?.end ?? 0;
    if (parentEnd) {
      const path = document.createElement('span');
      path.className = 'merge-path';
      path.textContent = entry.label.slice(0, parentEnd);
      label.append(path);
    }
    option.append(swatch, label);
    option.addEventListener('click', () => choose(entry.node));
    list.append(option);
  }
}

// `source` is the code to merge away; `tree` the codebook it is in, with
// `colorOf` giving each code's color. `count` is the number of its own
// codings across the project, or null if unknown. `onMerge(targetId)`
// resolves to null once merged, or to an error to show.
export function openMergeDialog({source, tree, colorOf, count, onMerge}) {
  current = {source, tree, colorOf, count, onMerge, target: null, busy: false,
    excluded: subtreeIds(tree, source.id),
    subcodes: tree.filter(node => node.parentId === source.id).length};
  title.textContent = `Merge “${source.name}” into…`;
  search.value = '';
  summary.classList.remove('error');
  summary.textContent = 'Choose the code that takes over its codings.';
  confirmButton.textContent = 'Merge';
  confirmButton.disabled = true;
  renderOptions();
  // The title takes focus as the dialog opens. A phone would raise its
  // keyboard for the search field and hide the list: search there on demand.
  dialog.showModal();
  if (!matchMedia('(pointer: coarse)').matches) search.focus();
}

search.addEventListener('input', () => {
  if (current) renderOptions();
});
search.addEventListener('keydown', event => {
  if (event.key !== 'Enter' || !current) return;
  event.preventDefault();
  list.querySelector('.merge-option')?.click();
});
cancelButton.addEventListener('click', () => dialog.close());
// A merge under way finishes whatever happens to the dialog; keep it open
// until it has, so its outcome is seen.
dialog.addEventListener('cancel', event => {
  if (current?.busy) event.preventDefault();
});
dialog.addEventListener('close', () => {
  current = null;
});
confirmButton.addEventListener('click', async () => {
  if (!current?.target || current.busy) return;
  const merging = current;
  merging.busy = true;
  confirmButton.disabled = cancelButton.disabled = true;
  summary.classList.remove('error');
  summary.textContent = `Merging “${merging.source.name}” into “${merging.target.name}”…`;
  const error = await merging.onMerge(merging.target.id);
  merging.busy = false;
  cancelButton.disabled = false;
  if (current !== merging) return;
  if (error) {
    summary.classList.add('error');
    summary.textContent = error;
    confirmButton.disabled = false;
    return;
  }
  dialog.close();
});
