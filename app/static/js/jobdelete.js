// The delete dialog for restic backup jobs: snapshots are kept unless the
// user ticks "Also delete this job's snapshots" and then confirms again.
(function () {
    const modal = document.getElementById('deleteResticJobModal');
    if (!modal) return;
    const form = document.getElementById('delete-restic-job-form');
    const deleteSnapshots = document.getElementById('delete-snapshots');
    const help = document.getElementById('delete-snapshots-help');
    const confirmBox = document.getElementById('delete-snapshots-confirm');
    const confirmCheck = document.getElementById('confirm-delete-snapshots');
    const warning = document.getElementById('delete-snapshots-warning');
    const submit = document.getElementById('delete-job-submit');
    const defaultHelp = help.textContent;
    const kept = document.getElementById('delete-job-kept');
    let keptText = '';
    let goneText = '';

    function update() {
        const deleting = deleteSnapshots.checked;
        kept.textContent = deleting ? goneText : keptText;
        confirmBox.hidden = !deleting;
        submit.textContent = deleting ? 'Delete job and snapshots' : 'Delete job';
        submit.disabled = deleting && !confirmCheck.checked;
    }

    modal.addEventListener('show.bs.modal', event => {
        const button = event.relatedTarget;
        if (!button) return;
        const name = button.dataset.jobName;
        const repo = button.dataset.repoName;
        const refusal = button.dataset.refusal;
        form.action = button.dataset.deleteUrl;
        document.getElementById('delete-job-title').textContent = 'Delete job “' + name + '”?';
        document.getElementById('delete-job-text').textContent =
            'Its schedule and run history are removed. The backed-up folders are not touched.';
        keptText = repo
            ? 'Its snapshots are kept in repository “' + repo + '”. They are no longer removed by any retention rule, ' +
              'and you can still browse and restore them under the repository\'s All snapshots.'
            : 'The job has no repository.';
        goneText = 'Its snapshots will be deleted from repository “' + repo + '”, and the next prune frees their space.';
        warning.textContent = 'Every snapshot of “' + name + '” will be deleted from “' + repo +
            '”. Their files can\'t be restored afterwards. Snapshots of other jobs are not touched.';
        deleteSnapshots.checked = false;
        confirmCheck.checked = false;
        deleteSnapshots.disabled = Boolean(refusal) || !repo;
        help.textContent = refusal || defaultHelp;
        update();
    });

    deleteSnapshots.addEventListener('change', () => {
        confirmCheck.checked = false;
        update();
        if (deleteSnapshots.checked) confirmCheck.focus();
    });
    confirmCheck.addEventListener('change', update);
})();
