// Snapshot pages: selecting files to restore, the restore preview, the
// restore folder picker, and busy buttons on Refresh. File names come from
// the snapshot and are untrusted: they only ever go in through textContent.
(function () {
    document.querySelectorAll('form[data-busy]').forEach(form => {
        form.addEventListener('submit', () => {
            const button = form.querySelector('button[type="submit"]');
            if (!button) return;
            button.disabled = true;
            button.textContent = form.dataset.busy;
        });
    });

    // Opening a folder lands on its listing (or on what went wrong), not the page top.
    const notice = document.getElementById('browse-notice') || document.querySelector('.alert[role="alert"]');
    const listingTitle = document.getElementById('listing-title');
    if (notice) {
        notice.setAttribute('tabindex', '-1');
        notice.focus();
    } else if (listingTitle && new URLSearchParams(location.search).has('path')) {
        listingTitle.focus();
    }

    const form = document.getElementById('restore-form');
    if (!form) return;

    const checks = Array.from(form.querySelectorAll('.item-check'));
    const selectAll = document.getElementById('select-all');
    const countEl = document.getElementById('selected-count');
    const modeNew = document.getElementById('mode-new');
    const modeOriginal = document.getElementById('mode-original');
    const newFields = document.getElementById('new-folder-fields');
    const originalFields = document.getElementById('original-fields');
    const startBtn = document.getElementById('restore-start');
    const replaceBtn = document.getElementById('restore-replace');
    const result = document.getElementById('preview-result');
    const previewId = document.getElementById('preview-id');
    const confirmInput = document.getElementById('restore-confirm');
    const overwrite = document.getElementById('restore-overwrite');
    const overwriteHelp = document.getElementById('overwrite-help');
    const target = document.getElementById('restore-target');
    const targetParent = document.getElementById('restore-target-parent');
    const targetBrowse = document.getElementById('restore-target-browse');
    const targetWarning = document.getElementById('restore-target-warning');
    const windows = Boolean(form.dataset.windows);
    const sep = windows ? '\\' : '/';
    const backedUp = JSON.parse(form.dataset.backedUp || '[]');
    let token = 0;

    if (!startBtn) return;

    function selected() {
        return checks.filter(c => c.checked);
    }

    function isOriginal() {
        return Boolean(modeOriginal && modeOriginal.checked);
    }

    function el(tag, text, className) {
        const node = document.createElement(tag);
        if (text !== undefined) node.textContent = text;
        if (className) node.className = className;
        return node;
    }

    function plural(n, one, many) {
        n = n || 0;
        return n.toLocaleString() + ' ' + (n === 1 ? one : (many || one + 's'));
    }

    // Any change to what is restored makes an earlier preview stale.
    function clearPreview() {
        token += 1;
        previewId.value = '';
        confirmInput.value = '';
        replaceBtn.hidden = true;
        result.replaceChildren();
        delete form.dataset.confirm;
    }

    function update() {
        const count = selected().length;
        countEl.textContent = count === 0 ? 'Nothing selected' : plural(count, 'item') + ' selected';
        if (selectAll) {
            selectAll.checked = count > 0 && count === checks.length;
            selectAll.indeterminate = count > 0 && count < checks.length;
        }
        const original = isOriginal();
        newFields.hidden = original;
        originalFields.hidden = !original;
        startBtn.querySelector('span').textContent = original ? 'Preview' : 'Restore';
        startBtn.disabled = count === 0;
    }

    checks.forEach(c => c.addEventListener('change', () => { clearPreview(); update(); }));
    if (selectAll) {
        selectAll.addEventListener('change', () => {
            checks.forEach(c => { c.checked = selectAll.checked; });
            clearPreview();
            update();
        });
    }
    [modeNew, modeOriginal].forEach(radio => {
        if (radio) radio.addEventListener('change', () => { clearPreview(); update(); });
    });
    overwrite.addEventListener('change', () => {
        clearPreview();
        const option = overwrite.selectedOptions[0];
        overwriteHelp.textContent = option ? option.dataset.help : '';
    });

    // --- the restore folder ---

    function norm(path) {
        let p = path.trim().replace(/[\\/]+/g, '/').replace(/\/$/, '');
        return windows ? p.toLowerCase() : p;
    }

    function checkBackedUp() {
        const value = norm(target.value);
        const hit = value && backedUp.find(b => {
            const folder = norm(b.folder);
            return value === folder || value.startsWith(folder + '/');
        });
        targetWarning.textContent = hit
            ? 'This folder is inside ' + hit.folder + ', which “' + hit.job +
              '” backs up: its next backup would include the restored files.'
            : '';
    }

    function splitTarget() {
        const value = target.value.trim().replace(/[\\/]+$/, '');
        const at = Math.max(value.lastIndexOf('\\'), value.lastIndexOf('/'));
        return at < 0 ? { parent: '', name: value } : { parent: value.slice(0, at + 1), name: value.slice(at + 1) };
    }

    target.addEventListener('input', () => { clearPreview(); checkBackedUp(); });
    targetBrowse.addEventListener('click', () => {
        // Browse chooses the folder to put the restore folder in; its name stays.
        targetParent.value = splitTarget().parent;
        openBrowser('restore-target-parent', {
            localOnly: true,
            returnFocus: targetBrowse,
            onSelect: picked => {
                const name = splitTarget().name || 'restored';
                target.value = picked.replace(/[\\/]+$/, '') + sep + name;
                clearPreview();
                checkBackedUp();
            },
        });
    });
    checkBackedUp();

    // --- preview and start ---

    // Why files are left alone, without lines that would say "0 files".
    function keptLines(data, unchanged) {
        const newer = Math.min(data.newer_on_disk || 0, unchanged);
        const rest = unchanged - newer;
        const lines = [];
        if (data.overwrite === 'never') {
            if (newer) lines.push(plural(newer, 'file') + ' changed on disk since the backup, kept');
            if (rest) lines.push(plural(rest, newer ? 'other existing file' : 'existing file') + ' kept');
            return lines;
        }
        if (data.overwrite === 'if-newer' && newer) {
            lines.push(plural(newer, 'file') + ' newer on disk than the backup’s copy, kept');
        } else if (newer) {
            return [plural(unchanged, 'file') + ' already the same'];
        }
        if (rest) lines.push(plural(rest, 'file') + ' already the same');
        return lines;
    }

    function nothingText(data, unchanged) {
        const newer = Math.min(data.newer_on_disk || 0, unchanged);
        if (unchanged && newer === unchanged && data.overwrite === 'if-newer') {
            return unchanged === 1
                ? 'Nothing would change: the file on disk is newer than the backup’s copy.'
                : 'Nothing would change: the files on disk are newer than the backup’s copies.';
        }
        if (unchanged && newer === unchanged && data.overwrite === 'never') {
            return 'Nothing would change: existing files are left alone.';
        }
        if (unchanged && newer) {
            return 'Nothing would change: ' + keptLines(data, unchanged).join(', ') + '.';
        }
        return 'Nothing would change: the files on disk already match the backup.';
    }

    function focusBox(box) {
        box.setAttribute('tabindex', '-1');
        box.focus();
    }

    function showPreview(data) {
        const actions = data.actions || {};
        // restic says "restored" of folders it enters, even existing ones.
        const restored = Math.max(0, (actions.restored || 0) - (data.existing_dirs || 0));
        const updated = actions.updated || 0;
        const unchanged = actions.unchanged || 0;

        previewId.value = data.id;
        if (!updated && restored && data.mode === 'new') {
            // Nothing would be replaced: go ahead.
            form.submit();
            return;
        }
        const box = el('div', undefined, 'border rounded p-3');
        if (!updated && !restored) {
            box.append(el('p', nothingText(data, unchanged), 'fw-semibold mb-0'));
            result.replaceChildren(box);
            focusBox(box);
            return;
        }
        box.append(el('p', 'Preview: nothing has been written yet.', 'fw-semibold mb-2'));
        const list = el('ul', undefined, 'mb-2');
        if (restored) list.append(el('li', plural(restored, 'missing item') + ' to restore (files and folders)'));
        if (updated) list.append(el('li', plural(updated, 'existing file') + ' to replace with the backup’s copy'));
        if (unchanged) keptLines(data, unchanged).forEach(line => list.append(el('li', line)));
        box.append(list);
        if (data.overwritten && data.overwritten.length) {
            const details = el('details', undefined, 'small mb-2');
            details.append(el('summary', updated > data.overwritten.length
                ? 'Files that would be replaced (first ' + data.overwritten.length + ')'
                : 'Files that would be replaced'));
            const files = el('ul', undefined, 'font-monospace text-break mb-0 mt-1');
            data.overwritten.forEach(path => files.append(el('li', path)));
            details.append(files);
            box.append(details);
        }
        if (data.errors) {
            box.append(el('p', plural(data.errors, 'error') + ' in the preview. ' + (data.error_message || ''), 'text-danger mb-2'));
        }
        result.replaceChildren(box);

        replaceBtn.hidden = false;
        const label = replaceBtn.querySelector('span');
        if (updated) {
            confirmInput.value = '1';
            replaceBtn.className = 'btn btn-danger';
            label.textContent = 'Restore and replace ' + plural(updated, 'file');
            form.dataset.confirmTitle = 'Replace existing files?';
            form.dataset.confirmLabel = 'Restore and replace';
            form.dataset.confirm = 'This writes into ' + (data.paths || []).join(', ') + '. ' +
                plural(updated, 'existing file') + ' will be replaced with the backup’s copy. ' +
                'Files that exist only on disk are left alone.';
        } else {
            replaceBtn.className = 'btn btn-primary';
            label.textContent = 'Restore ' + plural(restored, 'missing item');
            delete form.dataset.confirm;
        }
        // The summary first: it says what the button would do.
        focusBox(box);
    }

    function fail(message, extra) {
        startBtn.disabled = selected().length === 0;
        const box = el('div', message, 'alert alert-danger mb-0');
        box.setAttribute('role', 'alert');
        if (extra) box.append(' ', extra);
        result.replaceChildren(box);
        focusBox(box);
    }

    async function poll(url, mine) {
        for (;;) {
            if (mine !== token) return;
            const response = await fetch(url, { headers: { Accept: 'application/json' } });
            const data = await response.json();
            if (mine !== token) return;
            if (data.status === 'running') {
                const progress = data.progress || {};
                const text = progress.stage === 'waiting'
                    ? (progress.waiting_for ? 'Waiting for “' + progress.waiting_for + '” on this repository to finish…'
                                            : 'Waiting for maintenance on this repository to finish…')
                    : 'Comparing the backup with the files on disk…';
                if (result.textContent !== text) result.replaceChildren(el('p', text, 'mb-0'));
                await new Promise(resolve => setTimeout(resolve, 1000));
                continue;
            }
            startBtn.disabled = false;
            if (data.status === 'completed') showPreview(data);
            else fail('The preview failed: ' + (data.error_message || data.status));
            return;
        }
    }

    startBtn.addEventListener('click', async () => {
        clearPreview();
        const mine = token;
        startBtn.disabled = true;
        result.replaceChildren(el('p', isOriginal() ? 'Starting the preview…' : 'Checking the folder…', 'mb-0'));
        const body = new FormData(form);
        body.delete('preview_id');
        body.delete('confirm');
        try {
            const response = await fetch(form.dataset.previewUrl, { method: 'POST', body });
            const data = await response.json();
            if (mine !== token) return;
            if (!response.ok) {
                if (data.switch_to_original && modeOriginal && !modeOriginal.disabled) {
                    modeOriginal.checked = true;
                    update();
                    startBtn.disabled = false;
                    result.replaceChildren(el('div', data.error + ' Choose how existing files are treated, then Preview.', 'alert alert-info mb-0'));
                    overwrite.focus();
                    return;
                }
                throw new Error(data.error || 'The restore could not start.');
            }
            if (!data.needed) {
                form.submit();  // a new or empty folder: nothing to replace
                return;
            }
            await poll(data.status_url, mine);
        } catch (e) {
            if (mine !== token) return;
            fail(e.message);
        }
    });

    update();
})();
