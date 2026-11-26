(() => {
  const config = JSON.parse(document.getElementById('repository-config').textContent);
  const form = document.querySelector('form');
  const sources = [...document.querySelectorAll('[name="ova_source"]')];
  const localFields = document.getElementById('local-fields');
  const repositoryFields = document.getElementById('repository-fields');
  const category = document.getElementById('category');
  const entries = document.getElementById('repository-entries');
  const selected = document.getElementById('repository-path');
  const selectedLabel = document.getElementById('selected-ova');
  const status = document.getElementById('repository-status');
  const folderLabel = document.getElementById('repository-folder');
  const up = document.getElementById('repository-up');
  const refresh = document.getElementById('repository-refresh');
  const stores = document.getElementById('datastore');
  const storeStatus = document.getElementById('datastore-status');
  const loadStores = document.getElementById('load-datastores');
  const submit = document.getElementById('start-deployment');
  const railNote = document.querySelector('.rail-note');
  const localRailNote = railNote.textContent;
  const hostInputs = ['host', 'username', 'password'].map(id => document.getElementById(id));
  let folder = '';
  let listingVersion = 0;
  let storeVersion = 0;
  let listingController;
  let storeController;
  let loaded = false;

  const repositoryMode = () => sources.find(source => source.checked).value === 'repository';
  function syncSubmit() {
    if (repositoryMode()) submit.disabled = !(selected.value && stores.value);
  }
  function clearSelection() {
    selected.value = '';
    selectedLabel.textContent = 'No OVA selected.';
    syncSubmit();
  }
  async function jsonResponse(response) {
    const data = (response.headers.get('content-type') || '').includes('application/json') ? await response.json() : {};
    if (!response.ok) throw new Error(data.error || 'Request rejected. Reload the page and try again.');
    return data;
  }
  async function browseFolder(path) {
    const version = ++listingVersion;
    if (listingController) listingController.abort();
    listingController = new AbortController();
    const timer = setTimeout(() => listingController.abort(), 60000);
    clearSelection();
    entries.replaceChildren();
    folder = path;
    folderLabel.textContent = '/' + path;
    up.disabled = !path;
    status.textContent = 'Loading repository...';
    try {
      const query = new URLSearchParams({category: category.value, path});
      const data = await jsonResponse(await fetch(config.listUrl + '?' + query, {signal: listingController.signal}));
      if (version !== listingVersion) return;
      if (!Array.isArray(data.folders) || !Array.isArray(data.files)) throw new Error('Invalid repository listing.');
      for (const [items, isFolder] of [[data.folders, true], [data.files, false]]) {
        for (const item of items) {
          const row = document.createElement('li');
          const button = document.createElement('button');
          button.type = 'button';
          button.className = 'repository-entry';
          button.textContent = item.name + (isFolder ? '/' : '');
          if (!isFolder) button.setAttribute('aria-pressed', 'false');
          button.addEventListener('click', () => {
            if (isFolder) return browseFolder(item.path);
            for (const other of entries.querySelectorAll('[aria-pressed]')) other.setAttribute('aria-pressed', 'false');
            button.setAttribute('aria-pressed', 'true');
            selected.value = item.path;
            selectedLabel.textContent = item.path;
            syncSubmit();
          });
          row.appendChild(button);
          entries.appendChild(row);
        }
      }
      status.textContent = data.folders.length + data.files.length ? `${data.folders.length} folders, ${data.files.length} OVA files` : 'No folders or OVA files found.';
      loaded = true;
    } catch (error) {
      if (version === listingVersion) status.textContent = error.name === 'AbortError' ? 'Repository lookup timed out. Retry with Refresh.' : error.message;
    } finally {
      clearTimeout(timer);
    }
  }
  function invalidateStores() {
    storeVersion++;
    if (storeController) storeController.abort();
    stores.replaceChildren(new Option('Select a datastore', ''));
    stores.disabled = true;
    loadStores.disabled = false;
    storeStatus.textContent = 'Datastores not loaded.';
    syncSubmit();
  }
  for (const input of hostInputs) input.addEventListener('input', invalidateStores);
  loadStores.addEventListener('click', async () => {
    for (const input of hostInputs) if (!input.reportValidity()) return;
    invalidateStores();
    const version = storeVersion;
    storeController = new AbortController();
    const timer = setTimeout(() => storeController.abort(), 60000);
    loadStores.disabled = true;
    storeStatus.textContent = 'Loading datastores...';
    try {
      const body = new URLSearchParams();
      for (const input of hostInputs) body.set(input.name, input.value);
      const data = await jsonResponse(await fetch(config.storesUrl, {method: 'POST', body,
        headers: {'X-CSRF-Token': config.csrf}, signal: storeController.signal}));
      if (version !== storeVersion) return;
      if (!Array.isArray(data.datastores)) throw new Error('Invalid datastore list.');
      for (const store of data.datastores) stores.add(new Option(`${store.name} (${(store.free_bytes / 1024 ** 3).toFixed(1)} GiB free)`, store.id));
      stores.disabled = !data.datastores.length;
      storeStatus.textContent = data.datastores.length ? `${data.datastores.length} writable datastores available.` : 'No writable datastores found.';
    } catch (error) {
      if (version === storeVersion) storeStatus.textContent = error.name === 'AbortError' ? 'Datastore lookup timed out. Try again.' : error.message;
    } finally {
      clearTimeout(timer);
      if (version === storeVersion) loadStores.disabled = false;
      syncSubmit();
    }
  });
  stores.addEventListener('change', syncSubmit);
  category.addEventListener('change', () => browseFolder(''));
  up.addEventListener('click', () => browseFolder(folder.split('/').slice(0, -1).join('/')));
  refresh.addEventListener('click', () => browseFolder(folder));
  function syncSource() {
    const remote = repositoryMode();
    localFields.hidden = remote;
    localFields.disabled = remote;
    repositoryFields.hidden = !remote;
    repositoryFields.disabled = !remote;
    form.action = remote ? config.downloadUrl : config.deployUrl;
    submit.textContent = remote ? 'Download to datastore' : 'Start deployment';
    document.querySelector('.rail .sequence').hidden = remote;
    document.querySelector('.rail h2').textContent = remote ? 'Repository storage' : 'What the script does';
    railNote.textContent = remote ? 'Log: artifacts/<run>/deploy.log' : localRailNote;
    syncAdapters();
    if (remote && !loaded) browseFolder('');
    syncSubmit();
  }
  for (const source of sources) source.addEventListener('change', syncSource);
  form.addEventListener('submit', event => {
    if (repositoryMode() && !(selected.value && stores.value)) {
      event.preventDefault();
      status.textContent = 'Select an OVA and a destination datastore.';
      return;
    }
    submit.disabled = true;
  });
  syncSource();
})();