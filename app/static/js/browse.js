// Folder picker for path fields (partials/browse_modal.html). Lists folders
// through /jobs/api/browse, on this machine or on an rclone remote.
const browseModalEl = document.getElementById('browseModal');
const availableRemotes = JSON.parse(browseModalEl.dataset.remotes || '[]');
const isWindows = Boolean(browseModalEl.dataset.windows);
const localRoots = JSON.parse(browseModalEl.dataset.roots || '[]');
const addRemoteUrl = browseModalEl.dataset.addRemoteUrl;
let browseTarget = null;
let currentBrowsePath = null;
// Some fields take only a local folder (a repository on this machine).
let browseLocalOnly = false;
// Optional: called with the chosen folder instead of filling the field.
let browseOnSelect = null;
// Where focus goes when the picker closes.
let browseReturnFocus = null;

// Windows folders are shown and returned with backslashes; remotes keep "/".
function nativePath(path) {
    if (isWindows && (/^[A-Za-z]:([\/\\]|$)/.test(path) || path.startsWith('//'))) {
        return path.replace(/\//g, '\\');
    }
    return path;
}

browseModalEl.addEventListener('hidden.bs.modal', () => {
    const target = browseReturnFocus || (browseTarget && document.getElementById(browseTarget));
    if (target && target.offsetParent !== null && typeof target.focus === 'function') target.focus();
    browseReturnFocus = null;
    closeNewFolder(false);
});

function escapeHtml(str) {
    return String(str)
        .replace(/&/g, '&amp;')
        .replace(/</g, '&lt;')
        .replace(/>/g, '&gt;')
        .replace(/"/g, '&quot;');
}

function openBrowser(targetId, options) {
    browseTarget = targetId;
    browseLocalOnly = Boolean(options && options.localOnly);
    browseOnSelect = (options && options.onSelect) || null;
    browseReturnFocus = (options && options.returnFocus) || document.activeElement;
    bootstrap.Modal.getOrCreateInstance(document.getElementById('browseModal')).show();
    const currentVal = document.getElementById(targetId).value.trim();
    if (currentVal) {
        // A folder typed ahead of time may not exist yet: open its nearest parent.
        fetchDirs(currentVal, { missing: currentVal });
    } else {
        showStartPicker();
    }
}

function browseRemote(targetId, remoteName) {
    browseTarget = targetId;
    browseLocalOnly = false;
    browseOnSelect = null;
    browseReturnFocus = document.activeElement;
    bootstrap.Modal.getOrCreateInstance(document.getElementById('browseModal')).show();
    fetchDirs(remoteName + ':');
}

function showStartPicker() {
    currentBrowsePath = null;
    document.getElementById('browse-start').style.display = '';
    document.getElementById('browse-nav').style.display = 'none';
    document.getElementById('browse-select-btn').style.display = 'none';

    const list = document.getElementById('browse-start-list');
    let html = '';
    for (const root of localRoots) {
        html += `
        <button type="button" class="list-group-item list-group-item-action py-2"
                data-browse-path="${escapeHtml(root)}">
            <i class="bi bi-hdd me-2 text-primary"></i>${escapeHtml(root)} &nbsp;<span class="text-muted small">(${isWindows ? 'local drive' : 'local filesystem root'})</span>
        </button>`;
    }
    const remotes = browseLocalOnly ? [] : availableRemotes;
    for (const r of remotes) {
        html += `
        <button type="button" class="list-group-item list-group-item-action py-2"
                data-browse-path="${escapeHtml(r + ':')}">
            <i class="bi bi-cloud me-2 text-primary"></i>${escapeHtml(r)}: &nbsp;<span class="text-muted small">(remote)</span>
        </button>`;
    }
    if (!browseLocalOnly && !availableRemotes.length) {
        html += `<div class="text-muted small p-2">No remotes configured yet. <a href="${escapeHtml(addRemoteUrl)}">Add one</a>.</div>`;
    }
    list.innerHTML = html;
    list.querySelectorAll('[data-browse-path]').forEach(btn => {
        btn.addEventListener('click', () => fetchDirs(btn.dataset.browsePath));
    });
}

// `options.missing`: the path first asked for. If `path` doesn't exist, try
// its parent instead, and say why the picker shows another folder.
// `options.status`: a message to show once the folder has loaded.
// `options.created`: the folder was just made, so a bucket-based remote that
// doesn't list it yet shows it as empty instead of missing.
function fetchDirs(path, options) {
    const missing = options && options.missing;
    const created = options && options.created;
    const status = (options && options.status) || '';
    currentBrowsePath = path;
    closeNewFolder(false);
    setBrowseStatus('');
    document.getElementById('browse-start').style.display = 'none';
    document.getElementById('browse-nav').style.display = '';
    document.getElementById('browse-path').textContent = nativePath(path);
    document.getElementById('browse-select-btn').style.display = '';
    document.getElementById('browse-list').innerHTML =
        '<div class="text-muted py-3 text-center"><span class="spinner-border spinner-border-sm me-2"></span>Loading…</div>';

    fetch('/jobs/api/browse?path=' + encodeURIComponent(path))
        .then(r => r.json())
        .then(data => {
            if (data.missing && created) {
                renderDirs([]);
                setBrowseStatus(status);
                return;
            }
            if (data.missing && missing) {
                const { root, parts } = splitPath(path);
                if (!parts.length) {
                    showStartPicker();
                } else {
                    parts.pop();
                    fetchDirs(root + parts.join('/'), { missing });
                }
                return;
            }
            if (data.error) {
                document.getElementById('browse-list').innerHTML =
                    `<div class="text-danger p-2"><i class="bi bi-exclamation-triangle me-2"></i>${escapeHtml(data.error)}</div>`;
                return;
            }
            renderDirs(data.dirs);
            setBrowseStatus(status);
            if (missing && missing !== path) {
                const note = document.createElement('div');
                note.className = 'text-muted small p-2';
                note.textContent = nativePath(missing) + " doesn't exist yet. This is the nearest folder that does.";
                document.getElementById('browse-list').prepend(note);
            }
        })
        .catch(err => {
            document.getElementById('browse-list').innerHTML =
                `<div class="text-danger p-2"><i class="bi bi-exclamation-triangle me-2"></i>Request failed: ${escapeHtml(String(err))}</div>`;
        });
}

function renderDirs(dirs) {
    const list = document.getElementById('browse-list');
    if (!dirs.length) {
        list.innerHTML = '<div class="text-muted p-3 text-center small">No subdirectories found</div>';
        return;
    }
    list.innerHTML = dirs.map(dir =>
        `<button type="button" class="list-group-item list-group-item-action py-2"
                 data-dir-name="${escapeHtml(dir)}">
            <i class="bi bi-folder me-2 text-primary"></i>${escapeHtml(dir)}
        </button>`
    ).join('');
    list.querySelectorAll('[data-dir-name]').forEach(btn => {
        btn.addEventListener('click', () => navigateInto(btn.dataset.dirName));
    });
}

// Split a path into the part that can't be navigated above and its folders.
function splitPath(path) {
    const normalized = isWindows ? path.replace(/\\/g, '/') : path;
    let root;
    let rest;
    if (isWindows && /^[A-Za-z]:(\/|$)/.test(normalized)) {
        root = normalized.substring(0, 2) + '/';
        rest = normalized.substring(2);
    } else if (isWindows && normalized.startsWith('//')) {
        const segments = normalized.split('/').filter(Boolean);
        root = '//' + segments.slice(0, 2).join('/') + '/';
        rest = segments.slice(2).join('/');
    } else if (normalized.includes(':')) {
        const colonIdx = normalized.indexOf(':');
        root = normalized.substring(0, colonIdx + 1);
        rest = normalized.substring(colonIdx + 1);
    } else {
        root = '/';
        rest = normalized;
    }
    return { root, parts: rest.split('/').filter(Boolean) };
}

function navigateInto(dirName) {
    const { root, parts } = splitPath(currentBrowsePath);
    fetchDirs(root + [...parts, dirName].join('/'));
}

function goBack() {
    const path = currentBrowsePath;
    if (!path) { showStartPicker(); return; }

    const { root, parts } = splitPath(path);
    if (!parts.length) {
        showStartPicker();
    } else {
        parts.pop();
        fetchDirs(root + parts.join('/'));
    }
}

function selectCurrent() {
    if (!currentBrowsePath) return;
    const chosen = nativePath(currentBrowsePath);
    if (browseOnSelect) {
        browseOnSelect(chosen);
    } else {
        const field = document.getElementById(browseTarget);
        field.value = chosen;
        field.dispatchEvent(new Event('input', { bubbles: true }));
    }
    bootstrap.Modal.getInstance(document.getElementById('browseModal')).hide();
}

// --- New folder: made inside the folder being viewed, then opened ---

const newFolderBtn = document.getElementById('browse-new-btn');
const newFolderBox = document.getElementById('browse-new-folder');
const newFolderName = document.getElementById('browse-new-name');
const newFolderError = document.getElementById('browse-new-error');
const newFolderCreate = document.getElementById('browse-new-create');

function setBrowseStatus(text) {
    const el = document.getElementById('browse-status');
    if (el) el.textContent = text;
}

function setNewFolderError(text) {
    newFolderError.textContent = text;
    newFolderName.classList.toggle('is-invalid', Boolean(text));
    if (text) newFolderName.setAttribute('aria-invalid', 'true');
    else newFolderName.removeAttribute('aria-invalid');
}

// While the name field is open its own Cancel is the only one: the picker's
// footer Cancel would close everything.
function setFooterCancel(shown) {
    const cancel = document.getElementById('browse-cancel-btn');
    if (cancel) cancel.hidden = !shown;
}

function openNewFolder() {
    if (!currentBrowsePath) return;
    newFolderBox.hidden = false;
    setFooterCancel(false);
    newFolderBtn.setAttribute('aria-expanded', 'true');
    newFolderName.value = '';
    setNewFolderError('');
    setBrowseStatus('');
    newFolderName.focus();
}

// `refocus`: return focus to the New folder button (Cancel, Escape).
function closeNewFolder(refocus) {
    if (!newFolderBox || newFolderBox.hidden) return;
    newFolderBox.hidden = true;
    setFooterCancel(true);
    newFolderBtn.setAttribute('aria-expanded', 'false');
    setNewFolderError('');
    newFolderCreate.disabled = false;
    if (refocus) newFolderBtn.focus();
}

function createFolder() {
    const name = newFolderName.value;
    const parent = currentBrowsePath;
    if (!parent) return;
    if (!name.trim()) {
        setNewFolderError('Enter a name for the folder.');
        newFolderName.focus();
        return;
    }
    newFolderCreate.disabled = true;
    fetch('/jobs/api/mkdir', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ path: parent, name }),
    })
        .then(r => r.json().catch(() => ({ error: 'The folder couldn\'t be created.' })))
        .then(data => {
            newFolderCreate.disabled = false;
            if (data.error) {
                setNewFolderError(data.error);
                newFolderName.focus();
                return;
            }
            const { root, parts } = splitPath(parent);
            const opened = root + [...parts, data.name].join('/');
            const quoted = '“' + data.name + '”';
            let message = data.exists
                ? quoted + " already exists. It's open now."
                : 'Created ' + quoted + ". It's open now.";
            if (data.bucket_based) {
                message += ' On this remote, an empty folder only appears once something is written into it.';
            }
            newFolderBtn.focus();
            fetchDirs(opened, { status: message, created: !data.exists });
        })
        .catch(err => {
            newFolderCreate.disabled = false;
            setNewFolderError('Request failed: ' + String(err));
        });
}

if (newFolderBtn && newFolderBox) {
    newFolderBtn.addEventListener('click', () => {
        if (newFolderBox.hidden) openNewFolder();
        else closeNewFolder(true);
    });
    document.getElementById('browse-new-cancel').addEventListener('click', () => closeNewFolder(true));
    newFolderCreate.addEventListener('click', createFolder);
    newFolderName.addEventListener('keydown', event => {
        if (event.key === 'Enter') {
            event.preventDefault();
            createFolder();
        } else if (event.key === 'Escape') {
            // Close the name field, not the whole picker.
            event.preventDefault();
            event.stopPropagation();
            closeNewFolder(true);
        }
    });
    newFolderName.addEventListener('input', () => setNewFolderError(''));
}
