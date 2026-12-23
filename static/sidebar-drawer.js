// On a phone the sidebar slides over the transcript instead of taking a third
// of its width. On a tablet it sits beside the transcript, and the same button
// hides it to give the transcript the whole width. Keep both queries in step
// with styles.css.
import {readingOffset, scrollToOffset} from './render.js';

const NARROW = matchMedia('(max-width: 600px)');
const TABLET = matchMedia('(min-width: 601px) and (any-pointer: coarse)');
const STORAGE_KEY = 'code-qda.sidebar-hidden';
const main = document.getElementById('main');
const toggle = document.getElementById('sidebar-toggle');
const backdrop = document.getElementById('sidebar-backdrop');

const isOpen = () => document.body.classList.contains('sidebar-open');
const isHidden = () => document.body.classList.contains('sidebar-hidden');

function updateToggle() {
  toggle.setAttribute('aria-expanded', String(NARROW.matches ? isOpen() : !isHidden()));
}

function setOpen(open) {
  document.body.classList.toggle('sidebar-open', open);
  updateToggle();
}

function setHidden(hidden) {
  // The transcript rewraps to its new width: keep the same passage on screen.
  const offset = main.scrollTop > 0 ? readingOffset() : null;
  document.body.classList.toggle('sidebar-hidden', hidden);
  if (offset !== null) scrollToOffset(offset);
  updateToggle();
  try { localStorage.setItem(STORAGE_KEY, hidden ? '1' : '0'); }
  catch { /* The button still works without persistent storage. */ }
}

// Bring the sidebar into view, whichever way it is tucked away.
export function openSidebarDrawer() {
  if (NARROW.matches && !isOpen()) setOpen(true);
  else if (TABLET.matches && isHidden()) setHidden(false);
}

// Only the phone's drawer covers the transcript, so only it needs closing.
export function closeSidebarDrawer() {
  if (!isOpen()) return;
  const returnFocus = document.getElementById('sidebar').contains(document.activeElement);
  setOpen(false);
  if (returnFocus) toggle.focus({preventScroll: true});
}

toggle.addEventListener('click', () => {
  if (TABLET.matches) setHidden(!isHidden());
  else if (isOpen()) closeSidebarDrawer();
  else openSidebarDrawer();
});
backdrop.addEventListener('click', closeSidebarDrawer);
document.addEventListener('keydown', event => {
  if (event.key === 'Escape' && isOpen() && !event.defaultPrevented && !document.querySelector('dialog[open]')) {
    closeSidebarDrawer();
  }
});
// Widening the window puts the sidebar back beside the transcript.
NARROW.addEventListener('change', () => setOpen(false));

try { document.body.classList.toggle('sidebar-hidden', localStorage.getItem(STORAGE_KEY) === '1'); }
catch { /* Shown by default. */ }
updateToggle();
