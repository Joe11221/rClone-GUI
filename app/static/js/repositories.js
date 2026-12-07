// Add/edit repository form (repositories/new.html and detail.html).
(function () {
    const form = document.getElementById('repo-form');
    const password = document.getElementById('password');
    const saved = document.getElementById('saved_password');
    const toggle = document.getElementById('password-toggle');

    function spinner() {
        const span = document.createElement('span');
        span.className = 'spinner-border spinner-border-sm me-1';
        span.setAttribute('aria-hidden', 'true');
        return span;
    }

    // Show only the fields for the chosen kind of location.
    function refreshKind() {
        const checked = document.querySelector('input[name="kind"]:checked');
        const kind = checked ? checked.value : '';
        document.querySelectorAll('.repo-kind-fields').forEach(el => {
            el.hidden = el.dataset.kind !== kind;
        });
    }
    document.querySelectorAll('input[name="kind"]').forEach(input => {
        input.addEventListener('change', refreshKind);
    });
    refreshKind();

    function generatePassword() {
        const alphabet = 'ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789';
        let result = '';
        while (result.length < 32) {
            const bytes = crypto.getRandomValues(new Uint8Array(64));
            for (const b of bytes) {
                // 248 = 4 * 62: drop the rest so every character is equally likely.
                if (b < 248 && result.length < 32) result += alphabet[b % 62];
            }
        }
        return result;
    }

    function setMasked(masked) {
        if (!password) return;
        password.type = masked ? 'password' : 'text';
        if (toggle) {
            toggle.setAttribute('aria-pressed', masked ? 'false' : 'true');
            toggle.lastChild.textContent = masked ? ' Show' : ' Hide';
            toggle.querySelector('i').className = 'bi ' + (masked ? 'bi-eye' : 'bi-eye-slash');
        }
    }

    // New repository vs existing one: different help, buttons and checks.
    function refreshMode() {
        const checked = document.querySelector('input[name="mode"]:checked');
        if (!checked) return;
        document.querySelectorAll('[data-mode]').forEach(el => {
            el.hidden = el.dataset.mode !== checked.value;
        });
        if (saved) saved.required = checked.value === 'new';
    }
    document.querySelectorAll('input[name="mode"]').forEach(input => {
        input.addEventListener('change', () => {
            // A generated password is no use for an existing repository, and
            // an existing one's password shouldn't sit on screen.
            if (password) {
                if (input.value === 'new') {
                    password.value = generatePassword();
                    setMasked(false);
                } else {
                    password.value = '';
                    setMasked(true);
                }
                password.dispatchEvent(new Event('input'));
            }
            refreshMode();
        });
    });
    refreshMode();

    if (toggle) {
        toggle.addEventListener('click', () => setMasked(password.type === 'text'));
    }

    // Other Show/Hide buttons for password fields (Change saved password).
    document.querySelectorAll('[data-toggle-password]').forEach(button => {
        const field = document.getElementById(button.dataset.togglePassword);
        button.addEventListener('click', () => {
            const masked = field.type === 'text';
            field.type = masked ? 'password' : 'text';
            button.setAttribute('aria-pressed', masked ? 'false' : 'true');
            button.lastChild.textContent = masked ? ' Show' : ' Hide';
            button.querySelector('i').className = 'bi ' + (masked ? 'bi-eye' : 'bi-eye-slash');
        });
    });

    // A different password hasn't been saved anywhere yet.
    if (password && saved) {
        password.addEventListener('input', () => { saved.checked = false; });
    }

    const generate = document.getElementById('password-generate');
    if (generate && password) {
        generate.addEventListener('click', () => {
            password.value = generatePassword();
            password.dispatchEvent(new Event('input'));
        });
    }

    document.querySelectorAll('[data-copy]').forEach(button => {
        button.addEventListener('click', async () => {
            const field = document.getElementById(button.dataset.copy);
            try {
                await navigator.clipboard.writeText(field.value);
            } catch (e) {
                field.select();
                document.execCommand('copy');
            }
            const label = button.lastChild;
            const original = label.textContent;
            label.textContent = ' Copied';
            setTimeout(() => { label.textContent = original; }, 2000);
        });
    });

    // Forms that take a while (a connection test): no repeat clicks.
    document.querySelectorAll('form[data-busy]').forEach(busyForm => {
        busyForm.addEventListener('submit', () => {
            const button = busyForm.querySelector('button[type="submit"]');
            if (!button) return;
            setTimeout(() => {
                button.disabled = true;
                button.replaceChildren(spinner(), busyForm.dataset.busy);
            }, 0);
        });
    });

    // Show password: confirm in the app's dialog, then fetch it. Nothing is
    // left in the address bar or in a page that a refresh would resend.
    const showButton = document.getElementById('show-password');
    if (showButton) {
        showButton.addEventListener('click', () => {
            const modal = bootstrap.Modal.getOrCreateInstance(document.getElementById('confirmModal'));
            document.getElementById('confirm-title').textContent = 'Show password?';
            document.getElementById('confirm-message').textContent = showButton.dataset.confirmMessage;
            document.getElementById('confirm-ok').textContent = 'Show password';
            document.getElementById('confirm-ok').onclick = () => {
                modal.hide();
                const error = document.getElementById('password-error');
                error.replaceChildren();
                fetch(showButton.dataset.url, { method: 'POST' })
                    .then(r => r.json())
                    .then(data => {
                        if (data.error) throw new Error(data.error);
                        document.getElementById('revealed-password').value = data.password;
                        document.getElementById('password-box').hidden = false;
                        document.getElementById('revealed-password').focus();
                    })
                    .catch(err => {
                        const box = document.createElement('div');
                        box.className = 'alert alert-danger mb-0';
                        box.textContent = String(err.message || err);
                        error.replaceChildren(box);
                    });
            };
            modal.show();
        });
    }

    // After adding a remote in another tab, pick it up without losing the form.
    const refreshRemotes = document.getElementById('rclone-remotes-refresh');
    if (refreshRemotes) {
        refreshRemotes.addEventListener('click', () => {
            const select = document.getElementById('rclone_remote');
            const current = select.value;
            fetch(refreshRemotes.dataset.url)
                .then(r => r.json())
                .then(data => {
                    if (data.error) return;
                    const first = select.options[0];
                    const options = data.remotes.map(name => {
                        const option = document.createElement('option');
                        option.value = name;
                        option.textContent = name;
                        option.selected = name === current;
                        return option;
                    });
                    select.replaceChildren(first, ...options);
                    document.getElementById('rclone-remotes-none').hidden = data.remotes.length > 0;
                });
        });
    }

    if (!form) return;

    const result = document.getElementById('test-result');
    function showResult(level, message, detail) {
        const box = document.createElement('div');
        box.className = 'alert alert-' + level + ' mb-0';
        const strong = document.createElement('strong');
        strong.textContent = message;
        box.appendChild(strong);
        if (detail) {
            const small = document.createElement('div');
            small.className = 'small font-monospace text-break mt-1';
            small.textContent = detail;
            box.appendChild(small);
        }
        result.replaceChildren(box);
    }

    const testButton = document.getElementById('test-connection');
    if (testButton) {
        testButton.addEventListener('click', () => {
            const original = Array.from(testButton.childNodes);
            testButton.disabled = true;
            testButton.replaceChildren(spinner(), 'Testing…');
            result.replaceChildren();
            fetch(form.dataset.testUrl, { method: 'POST', body: new FormData(form) })
                .then(r => r.json())
                .then(data => {
                    if (data.error) showResult('danger', data.error);
                    else showResult(data.level, data.message, data.detail);
                })
                .catch(err => showResult('danger', 'The test could not be run: ' + err))
                .finally(() => {
                    testButton.disabled = false;
                    testButton.replaceChildren(...original);
                });
        });
    }

    // Creating or opening a repository takes a few seconds; don't send it twice.
    form.addEventListener('submit', event => {
        const button = event.submitter;
        if (!button || !form.checkValidity()) return;
        setTimeout(() => {
            button.disabled = true;
            button.prepend(spinner());
        }, 0);
    });
})();
