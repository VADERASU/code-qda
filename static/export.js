// The Export dialog. Every choice is a plain download link, so the browser
// shows progress and saves the file; the server decides what goes in it.
import {apiRead, apiUrl} from './api.js';

const dialog = document.getElementById('export-dialog');
const documents = document.getElementById('export-document');
const people = document.getElementById('export-people');
const audio = document.getElementById('export-audio');

export function exportUrl(kind, params = {}) {
  const query = new URLSearchParams(params).toString();
  return apiUrl(`/api/export/${kind}`) + (query ? '?' + query : '');
}

function updateLinks() {
  const filters = {};
  if (documents.value) filters.name = documents.value;
  if (!people.checked) filters.people = '0';
  document.getElementById('export-passages').href = exportUrl('passages', filters);
  document.getElementById('export-codebook-csv').href = exportUrl('codebook', {format: 'csv'});
  document.getElementById('export-codebook-md').href = exportUrl('codebook', {format: 'md'});
  document.getElementById('export-archive').href = exportUrl('archive', audio.checked ? {audio: '1'} : {});
}

documents.onchange = people.onchange = audio.onchange = updateLinks;
document.getElementById('export-close').onclick = () => dialog.close();

export async function openExportDialog() {
  documents.replaceChildren(new Option('All documents', ''));
  updateLinks();
  dialog.showModal();
  try {
    const files = await apiRead('/api/files');
    documents.append(...files.filter(file => !file.needsImport)
      .map(file => new Option(file.name.replace(/\.md$/, ''), file.name)));
  } catch {
    // The whole project can still be exported.
  }
}
