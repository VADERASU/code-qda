// On a phone the file bar keeps the title, Passages and Notes. The rest waits
// behind ⋯, whose sheet presses the bar's own buttons, hidden there by
// styles.css, so what each one does and when it applies is decided in one place.
import {openActionSheet} from './action-sheet.js';

const more = document.getElementById('more-btn');
const reading = document.getElementById('reading-settings');

// Focus a control of the file bar, or ⋯ when it is behind that.
export function focusBarControl(control) {
  (control.getClientRects().length ? control : more).focus({preventScroll: true});
}

more.onclick = () => {
  const buttons = ['edit-text-btn', 'clean-ocr-btn', 'verify-btn'].map(id => document.getElementById(id));
  openActionSheet(document.getElementById('file-actions'), document.getElementById('file-bar-name').textContent, [
    ...buttons.filter(button => !button.hidden).map(button =>
      ({title: button.textContent, disabled: button.disabled, run: () => button.click()})),
    {title: 'Reading settings', run() {
      reading.open = true;
      reading.querySelector('.reading-panel').focus({preventScroll: true});
    }}
  ]);
};
