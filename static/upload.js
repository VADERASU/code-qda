// Upload transcripts and audio into the current project, one file per
// request. The server never replaces a file; it says why it refused one, and
// that message is shown as is. XMLHttpRequest, not fetch, for upload progress:
// audio files can take minutes.
import {apiUrl, toSignIn} from './api.js';

function send(file, name, onProgress) {
  return new Promise(resolve => {
    const xhr = new XMLHttpRequest();
    xhr.open('POST', apiUrl(`/api/upload?file=${encodeURIComponent(name)}`));
    xhr.setRequestHeader('Content-Type', 'application/octet-stream');
    xhr.upload.onprogress = event => {
      if (event.lengthComputable) onProgress(event.loaded / event.total);
    };
    xhr.upload.onload = () => onProgress(1);
    xhr.onload = () => {
      let body = {};
      try { body = JSON.parse(xhr.responseText); } catch { /* empty or not JSON */ }
      resolve({status: xhr.status, body});
    };
    xhr.onerror = () => resolve({status: 0, body: {}});
    xhr.send(file);
  });
}

function initFolderPicker() {
  const input = document.getElementById('upload-folder');
  const menu = document.getElementById('folder-menu');
  const list = document.getElementById('project-folders');
  const icon = document.querySelector('.folder-field svg');
  let active = null;

  function highlight(option) {
    active?.classList.remove('active');
    active = option;
    if (active) {
      active.classList.add('active');
      input.setAttribute('aria-activedescendant', active.id);
      active.scrollIntoView({block: 'nearest'});
    } else {
      input.removeAttribute('aria-activedescendant');
    }
  }

  function open(filter = '') {
    highlight(null);
    list.replaceChildren();
    const paths = [...document.querySelectorAll('#file-list details')].map(el => el.dataset.path);
    for (const path of ['', ...paths]) {
      const label = path || 'Root folder';
      if (!label.toLowerCase().includes(filter.toLowerCase())) continue;
      const option = document.createElement('div');
      option.id = 'destination-' + list.childElementCount;
      option.setAttribute('role', 'option');
      option.setAttribute('aria-selected', String(path === input.value));
      option.append(icon.cloneNode(true), label);
      option.onclick = () => {
        input.value = path;
        input.setSelectionRange(0, 0);
        close();
      };
      list.append(option);
    }
    menu.hidden = false;
    input.setAttribute('aria-expanded', 'true');
    list.scrollTop = 0;
    list.querySelector('[aria-selected=true]')?.scrollIntoView({block: 'nearest'});
  }

  function close() {
    highlight(null);
    menu.hidden = true;
    input.setAttribute('aria-expanded', 'false');
  }

  input.addEventListener('click', () => menu.hidden ? open() : close());
  input.addEventListener('input', () => open(input.value.trim()));
  input.addEventListener('blur', close);
  list.addEventListener('mousedown', event => event.preventDefault());
  input.addEventListener('keydown', event => {
    if (event.key === 'ArrowDown' || event.key === 'ArrowUp') {
      event.preventDefault();
      if (menu.hidden) open();
      const current = active || list.querySelector('[aria-selected=true]');
      highlight(event.key === 'ArrowDown'
        ? current?.nextElementSibling || list.firstElementChild
        : current?.previousElementSibling || list.lastElementChild);
    } else if (!menu.hidden && (event.key === 'Escape' || event.key === 'Enter')) {
      event.preventDefault();
      if (event.key === 'Enter') active?.click();
      close();
    }
  });
}

export function initUpload({onUploaded}) {
  const button = document.getElementById('upload-btn');
  const input = document.getElementById('upload-input');
  const status = document.getElementById('upload-status');
  if (!button || !input) return;
  initFolderPicker();

  function show(message, error = false) {
    status.textContent = message;
    status.classList.toggle('error', error);
    status.hidden = !message;
  }

  button.addEventListener('click', () => input.click());
  input.addEventListener('change', async () => {
    const files = [...input.files];
    input.value = '';
    if (!files.length) return;
    const folder = document.getElementById('upload-folder').value.trim().replace(/\/$/, '');
    button.disabled = true;
    const problems = [];
    const added = [];
    try {
      for (const [index, file] of files.entries()) {
        const counter = files.length > 1 ? ` (${index + 1} of ${files.length})` : '';
        show(`Uploading ${file.name}${counter}…`);
        const documentFile = /\.(pdf|md|txt|tx\.json)$/i.test(file.name);
        const name = folder && documentFile ? `${folder}/${file.name}` : file.name;
        const {status: code, body} = await send(file, name, fraction => {
          if (fraction === 1 && /\.pdf$/i.test(file.name)) show(`Extracting text from ${file.name}${counter}…`);
          if (fraction < 1) show(`Uploading ${file.name}${counter}… ${Math.round(fraction * 100)}%`);
        });
        if (code === 401) {
          toSignIn();
          return;
        }
        if (code === 200 && body.ok) added.push(body);
        else if (code === 413 && !body.error) problems.push(`${file.name} is too large to upload.`);
        else problems.push(body.error || `${file.name} could not be uploaded (${code || 'no connection'}).`);
      }
    } finally {
      button.disabled = false;
    }
    const confirmation = added.length ? `Added ${added.map(item => item.ocrPages?.length
      ? `${item.name} (OCR on ${item.ocrPages.length} pages)` : item.name).join(', ')}.` : '';
    show([confirmation, ...problems].filter(Boolean).join(' '), problems.length > 0);
    if (added.length) await onUploaded(added);
  });
}
