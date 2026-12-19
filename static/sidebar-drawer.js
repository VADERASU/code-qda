// On a phone the sidebar slides over the transcript instead of taking a third
// of its width. Keep the width in step with styles.css.
const NARROW = matchMedia('(max-width: 600px)');
const toggle = document.getElementById('sidebar-toggle');
const backdrop = document.getElementById('sidebar-backdrop');

const isOpen = () => document.body.classList.contains('sidebar-open');

function setOpen(open) {
  document.body.classList.toggle('sidebar-open', open);
  toggle.setAttribute('aria-expanded', String(open));
}

export function openSidebarDrawer() {
  if (NARROW.matches && !isOpen()) setOpen(true);
}

export function closeSidebarDrawer() {
  if (!isOpen()) return;
  const returnFocus = document.getElementById('sidebar').contains(document.activeElement);
  setOpen(false);
  if (returnFocus) toggle.focus({preventScroll: true});
}

toggle.addEventListener('click', () => {
  if (isOpen()) closeSidebarDrawer();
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
