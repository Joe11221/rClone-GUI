// Running page: a run in a phase (counting deletions before a sync, waiting
// for repository maintenance before a backup) isn't transferring yet. When
// the phase ends the card needs its progress bar and counters, so reload.
window.addEventListener('rclone-stats', function (e) {
    const runs = (e.detail && e.detail.runs) || {};
    const waiting = document.querySelectorAll('.transfer-item[data-phase]');
    for (const item of waiting) {
        const run = runs[item.dataset.runId];
        if (run && run.phase !== item.dataset.phase) {
            location.reload();
            return;
        }
    }
});
