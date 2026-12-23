// The sheets a ⋯ button opens on small screens: one full-width button per
// action, and Cancel.
export function openActionSheet(dialog, title, actions) {
  dialog.querySelector('h2').textContent = title;
  dialog.querySelector('.action-list').replaceChildren(...actions.map(action => {
    const button = document.createElement('button');
    button.type = 'button';
    button.textContent = action.title;
    button.disabled = Boolean(action.disabled);
    if (action.remove) button.className = 'remove-code';
    button.onclick = () => {
      dialog.close();
      action.run();
    };
    return button;
  }));
  dialog.showModal();
}
