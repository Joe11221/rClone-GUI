// Behaviour of the job form: rclone or restic, what each type does to the
// typed destination, the safety and warning panels and the Advanced summary.
(function () {
    const form = document.getElementById('job-form');
    if (!form) return;
    const $ = id => document.getElementById(id);

    // --- Engine: only one engine's fields are shown and submitted ---

    const engineInputs = [...form.querySelectorAll('input[name="engine"]')];
    const engine = () => (engineInputs.find(i => i.checked) || {}).value || form.dataset.engine;

    function refreshEngine() {
        const current = engine();
        form.dataset.engine = current;
        // A disabled fieldset keeps its fields out of validation and the post.
        form.querySelectorAll('[data-engine-section]').forEach(section => {
            const on = section.dataset.engineSection === current;
            section.hidden = !on;
            section.disabled = !on;
        });
        form.querySelectorAll('[data-engine-note]').forEach(note => {
            note.hidden = note.dataset.engineNote !== current;
        });
        // The bandwidth editor exists once; it lives in the shown engine's options.
        const block = $('bw-block');
        const home = form.querySelector('[data-bw-home="' + current + '"]');
        if (block && home && block.parentElement !== home) home.appendChild(block);
        if (typeof refreshType === 'function') refreshType();
        refreshAllAdvanced();
    }
    engineInputs.forEach(i => i.addEventListener('change', refreshEngine));

    // --- Type cards: name the real destination, show what applies ---

    const destination = $('destination');
    const typeInputs = [...form.querySelectorAll('input[name="sync_type"]')];
    const autoResume = $('auto_resume');

    const selectedType = () => (typeInputs.find(i => i.checked) || {}).value;

    function refreshType() {
        const typed = destination.value.trim();
        form.querySelectorAll('[data-dest-name]').forEach(el => {
            el.textContent = typed || 'the destination';
            // Only a real path is set as code.
            el.classList.toggle('jf-dest-placeholder', !typed);
        });
        // The delete limit is only applied to syncs.
        $('safety-group').hidden = selectedType() !== 'sync';
        // With no limit there is nothing to compare the count to. The switch
        // keeps its state, so setting a limit again brings it back as it was.
        $('preview_deletes_off').hidden = Number($('max_delete').value) !== -1;
        const risky = engine() === 'rclone' && selectedType() === 'move' && autoResume.checked;
        form.querySelectorAll('[data-move-resume-warning]').forEach(el => { el.hidden = !risky; });
    }

    destination.addEventListener('input', refreshType);
    $('max_delete').addEventListener('input', refreshType);
    typeInputs.forEach(i => i.addEventListener('change', refreshType));

    // --- Auto-resume options ---

    autoResume.addEventListener('change', () => {
        $('resume-options').hidden = !autoResume.checked;
        refreshType();
    });

    // --- Order by: the window only matters for "mixed" ---

    const direction = $('order_by_direction');
    function refreshOrder() {
        $('order-by-window-row').hidden = direction.value !== 'mixed';
        refreshAdvanced();
    }
    direction.addEventListener('change', refreshOrder);

    // --- Quick-select remote links ---

    form.querySelectorAll('a[data-remote]').forEach(link => {
        link.addEventListener('click', event => {
            event.preventDefault();
            browseRemote('destination', link.dataset.remote);
        });
    });

    // --- Schedule: the builder, presets and live reading live in cronbuilder.js ---

    // --- Advanced: how many things differ from the defaults ---

    const advancedSections = [
        [$('advanced'), $('advanced-count')],
        [$('restic-advanced'), document.querySelector('#restic-advanced [data-changed-count]')],
    ].filter(([section]) => section);
    const bwRules = form.querySelector('.bw-rules');

    function countChanged(section, count) {
        let changed = 0;
        section.querySelectorAll('[data-default]').forEach(el => {
            if (el.closest('[hidden]')) return;
            if (el.value.trim() !== el.dataset.default) changed += 1;
        });
        section.querySelectorAll('[data-default-checked]').forEach(el => {
            if (el.checked !== (el.dataset.defaultChecked === '1')) changed += 1;
        });
        if (bwRules && section.contains(bwRules) && bwRules.children.length) changed += 1;
        count.hidden = changed === 0;
        count.textContent = changed + ' changed from defaults';
    }

    function refreshAllAdvanced() {
        advancedSections.forEach(([section, count]) => countChanged(section, count));
    }
    const refreshAdvanced = refreshAllAdvanced;

    advancedSections.forEach(([section]) => {
        section.addEventListener('input', refreshAllAdvanced);
        section.addEventListener('change', refreshAllAdvanced);
    });
    if (bwRules) new MutationObserver(refreshAllAdvanced).observe(bwRules, { childList: true });

    // --- restic: folders, repository change and retention ---

    const sourceList = $('source-list');
    const sourceTemplate = $('source-row-template');
    let sourceCounter = sourceList ? sourceList.children.length : 0;

    function numberSourceRows() {
        [...sourceList.querySelectorAll('.source-row')].forEach((row, index) => {
            const n = index + 1;
            row.querySelector('input').setAttribute('aria-label', 'Folder ' + n);
            row.querySelector('[data-browse-source]').setAttribute('aria-label', 'Browse for folder ' + n);
            row.querySelector('[data-remove-source]').setAttribute('aria-label', 'Remove folder ' + n);
        });
    }

    if (sourceList && sourceTemplate) {
        $('add-source').addEventListener('click', () => {
            const row = sourceTemplate.content.firstElementChild.cloneNode(true);
            sourceCounter += 1;
            row.querySelector('input').id = 'source_path_new_' + sourceCounter;
            sourceList.appendChild(row);
            numberSourceRows();
            row.querySelector('input').focus();
        });
        sourceList.addEventListener('click', event => {
            const browse = event.target.closest('[data-browse-source]');
            const remove = event.target.closest('[data-remove-source]');
            if (browse) {
                const input = browse.closest('.source-row').querySelector('input');
                openBrowser(input.id, { localOnly: true });
            } else if (remove) {
                const rows = sourceList.querySelectorAll('.source-row');
                const row = remove.closest('.source-row');
                if (rows.length > 1) {
                    const next = row.nextElementSibling || row.previousElementSibling;
                    row.remove();
                    numberSourceRows();
                    if (next) next.querySelector('input').focus();
                } else {
                    row.querySelector('input').value = '';
                    row.querySelector('input').focus();
                }
            }
        });
    }

    const repoSelect = $('repository_id');
    const compression = $('compression');

    // A format version 1 repository can't compress; the server refuses it too.
    function refreshCompressionNote() {
        const note = $('compression-v1-note');
        if (!note || !repoSelect || !compression) return;
        const option = repoSelect.selectedOptions[0];
        const v1 = Boolean(option && option.dataset.formatVersion === '1');
        note.hidden = !(v1 && compression.value !== 'auto');
    }

    if (repoSelect) {
        repoSelect.addEventListener('change', () => {
            const original = repoSelect.dataset.original;
            $('repo-change-warning').hidden = !original || repoSelect.value === original;
            const option = repoSelect.selectedOptions[0];
            $('append-only-note').hidden = !(option && option.dataset.appendOnly);
            refreshCompressionNote();
        });
    }
    if (compression) compression.addEventListener('change', refreshCompressionNote);
    refreshCompressionNote();

    // A select's choices keep short names; what the chosen one trades is
    // written under it.
    form.querySelectorAll('[data-option-help]').forEach(help => {
        const select = $(help.dataset.optionHelp);
        if (!select) return;
        const update = () => {
            const option = select.selectedOptions[0];
            help.textContent = option ? option.dataset.help || '' : '';
            const normalOnly = help.parentElement.querySelector('[data-normal-only]');
            if (normalOnly) normalOnly.hidden = select.value !== 'normal';
        };
        select.addEventListener('change', update);
    });

    form.querySelectorAll('input[name="keep_preset"]').forEach(input => {
        input.addEventListener('change', () => {
            $('keep-custom').hidden = !$('keep_custom').checked;
        });
    });

    // A browser can't focus an invalid field inside a closed <details>, and
    // would silently refuse to submit. Open it so the message is visible.
    form.addEventListener('invalid', event => {
        const section = event.target.closest('details');
        if (section && !section.open) section.open = true;
    }, true);

    refreshType();
    refreshOrder();
    refreshEngine();

    // After a rejected save, start at the list of problems; its links lead
    // to the fields (their sections are already open).
    const summary = $('form-errors');
    if (summary) {
        summary.focus();
        summary.querySelectorAll('a[href^="#"]').forEach(link => {
            link.addEventListener('click', event => {
                const field = document.getElementById(link.getAttribute('href').slice(1));
                if (!field) return;
                event.preventDefault();
                const section = field.closest('details');
                if (section) section.open = true;
                field.focus();
                field.scrollIntoView({ block: 'center' });
            });
        });
    }
})();
