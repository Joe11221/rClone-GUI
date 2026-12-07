// SSE connection and global state
let evtSource = null;
let lastData = null;

// An expired login answers fetches with 401: reload so the user lands on the login page.
const originalFetch = window.fetch.bind(window);
window.fetch = function(...args) {
    return originalFetch(...args).then(response => {
        if (response.status === 401) location.reload();
        return response;
    });
};

// Forms with data-confirm ask first, in our own dialog: the browser's native one
// shows the page's address as its title, even inside the Windows app's window.
document.addEventListener('submit', event => {
    const form = event.target;
    const message = form.dataset.confirm;
    if (!message) return;
    event.preventDefault();

    const modal = bootstrap.Modal.getOrCreateInstance(document.getElementById('confirmModal'));
    document.getElementById('confirm-title').textContent = form.dataset.confirmTitle || 'Are you sure?';
    document.getElementById('confirm-message').textContent = message;
    document.getElementById('confirm-ok').textContent = form.dataset.confirmLabel || 'Delete';
    document.getElementById('confirm-ok').onclick = () => {
        modal.hide();
        form.submit();  // doesn't fire 'submit' again
    };
    modal.show();
});

function formatBytes(bytes) {
    if (!bytes || bytes === 0) return '0 B';
    const units = ['B', 'KB', 'MB', 'GB', 'TB'];
    const k = 1024;
    const i = Math.floor(Math.log(bytes) / Math.log(k));
    return (bytes / Math.pow(k, i)).toFixed(1) + ' ' + units[i];
}

function formatSpeed(bytesPerSec) {
    if (!bytesPerSec || bytesPerSec === 0) return '0 B/s';
    return formatBytes(bytesPerSec) + '/s';
}

function formatETA(seconds) {
    if (!seconds || seconds <= 0) return '--';
    const h = Math.floor(seconds / 3600);
    const m = Math.floor((seconds % 3600) / 60);
    const s = Math.floor(seconds % 60);
    if (h > 0) return h + 'h ' + m + 'm';
    if (m > 0) return m + 'm ' + s + 's';
    return s + 's';
}

// Says "Live", not "Connected": Settings has its own rclone connection status.
function updateConnectionStatus(connected) {
    const el = document.getElementById('connection-status');
    if (!el) return;
    const dot = document.createElement('i');
    dot.className = 'bi bi-circle-fill ' + (connected ? 'text-success' : 'text-danger');
    dot.setAttribute('aria-hidden', 'true');
    el.replaceChildren(dot, ' ', connected ? 'Live' : 'Reconnecting...');
}

function updateRunningBadge(count) {
    const badge = document.getElementById('running-badge');
    if (!badge) return;
    if (count > 0) {
        document.getElementById('running-count').textContent = count;
        badge.classList.remove('d-none');
    } else {
        badge.classList.add('d-none');
    }
}

function connectSSE() {
    if (document.body.dataset.public) return;  // login/setup pages have no stream
    if (evtSource) {
        evtSource.close();
    }

    evtSource = new EventSource('/api/events');

    evtSource.onopen = function() {
        updateConnectionStatus(true);
    };

    evtSource.onmessage = function(event) {
        try {
            const data = JSON.parse(event.data);
            if (!data) return;
            lastData = data;

            // Update running badge (only counts our app's runs)
            // Restores run on the Running page too, so the badge counts them.
            updateRunningBadge((data.active_count || 0) + (data.restore_count || 0));

            // Dispatch custom event for page-specific handlers
            window.dispatchEvent(new CustomEvent('rclone-stats', { detail: data }));
        } catch (e) {
            // Keepalive or parse error, ignore
        }
    };

    evtSource.onerror = function() {
        updateConnectionStatus(false);
    };
}

// Connect on page load
document.addEventListener('DOMContentLoaded', connectSSE);

// Release the connection when leaving a page. Chrome allows 6 per host, and
// streams left open on old pages make later navigations hang until they expire.
window.addEventListener('pagehide', function() {
    if (evtSource) evtSource.close();
});

// Reconnect if the page is restored from the back/forward cache
window.addEventListener('pageshow', function(event) {
    if (event.persisted) connectSSE();
});
