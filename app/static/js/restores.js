// Live progress for the Restores section of the Running page. Restores come
// in the event stream's "restores" field, apart from runs.
(function () {
    let reloadTimer = null;

    // After Dismiss, land on the page heading rather than nowhere.
    if (new URLSearchParams(location.search).has('dismissed')) {
        const title = document.getElementById('running-title');
        if (title) title.focus();
        history.replaceState(null, '', location.pathname + location.hash);
    }

    const STAGE_TEXT = {
        waiting: 'Waiting for maintenance on this repository to finish…',
        opening: 'Opening the repository…',
    };

    function setText(item, selector, text) {
        const node = item.querySelector(selector);
        if (node && node.textContent !== text) node.textContent = text;
    }

    window.addEventListener('rclone-stats', event => {
        if (!event.detail || !('restores' in event.detail)) return;  // an error tick
        const restores = event.detail.restores || {};
        const ids = new Set(Object.keys(restores));
        // Finished restores stay as result cards; only running ones are compared.
        const shown = new Set(Array.from(document.querySelectorAll('.restore-item[data-running]')).map(el => el.dataset.restoreId));

        // A restore that started or finished since the page was drawn: reload.
        const started = [...ids].some(id => !shown.has(id));
        const finished = [...shown].some(id => !ids.has(id));
        if ((started || finished) && !reloadTimer) {
            reloadTimer = setTimeout(() => location.reload(), 1500);
        }

        document.querySelectorAll('.restore-item[data-running]').forEach(item => {
            const stats = restores[item.dataset.restoreId];
            if (!stats) return;
            const stage = stats.stage === 'waiting' && stats.waiting_for
                ? 'Waiting for “' + stats.waiting_for + '” on this repository to finish…'
                : STAGE_TEXT[stats.stage] || '';
            const stageEl = item.querySelector('.restore-stage');
            if (stageEl) {
                if (stageEl.textContent !== stage) stageEl.textContent = stage;
                stageEl.hidden = !stage;
            }
            const bar = item.querySelector('.progress-bar');
            if (bar && stats.stage === 'running') {
                const pct = Math.min(100, Math.round(stats.percent || 0));
                bar.style.width = pct + '%';
                bar.textContent = pct + '%';
                bar.setAttribute('aria-valuenow', pct);
            }
            setText(item, '.restore-speed', formatSpeed(stats.speed));
            setText(item, '.restore-bytes', formatBytes(stats.bytes_restored));
            setText(item, '.restore-total-bytes', stats.total_bytes ? formatBytes(stats.total_bytes) : '--');
            setText(item, '.restore-files', stats.total_files
                ? (stats.files_restored || 0).toLocaleString() + ' of ' + stats.total_files.toLocaleString()
                : (stats.files_restored || 0).toLocaleString());
            setText(item, '.restore-skipped', (stats.files_skipped || 0).toLocaleString());
            setText(item, '.restore-errors', String(stats.errors || 0));
        });
    });
})();
