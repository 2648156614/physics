(() => {
    'use strict';

    const sharedSettings = document.getElementById('shared-seb-settings');
    if (sharedSettings) {
        const section = sharedSettings.querySelector('[data-shared-seb-form]');
        if (location.hash === '#shared-seb-settings') {
            section.open = true;
            bootstrap.Dropdown.getOrCreateInstance(sharedSettings.querySelector('[data-bs-toggle="dropdown"]')).show();
        }
        const form = section.querySelector('form');
        const key = form.elements.config_key;
        const retire = form.elements.retire_previous;
        const submit = form.querySelector('button[type="submit"]');
        const feedback = form.querySelector('[data-shared-seb-feedback]');

        form.addEventListener('submit', async event => {
            event.preventDefault();
            if (submit.disabled) return;

            const data = new FormData(form);
            key.disabled = retire.disabled = submit.disabled = true;
            feedback.hidden = false;
            feedback.classList.remove('text-danger', 'text-success');
            feedback.textContent = '正在保存…';
            let success = false;
            try {
                const response = await fetch(form.action, {
                    method: 'POST',
                    headers: {Accept: 'application/json'},
                    body: data
                });
                if (response.redirected) {
                    feedback.textContent = '登录已失效。请在新标签页重新登录后重试。';
                    return;
                }
                const result = await response.json();
                success = response.ok && result.success === true;
                feedback.textContent = result.message;
                if (success) {
                    key.value = key.value.trim().toLowerCase();
                    retire.checked = false;
                    section.querySelector('[data-shared-seb-unconfigured]')?.remove();
                }
            } catch {
                feedback.textContent = '暂时无法确认保存结果，请重试。';
            } finally {
                feedback.classList.add(success ? 'text-success' : 'text-danger');
                key.disabled = retire.disabled = submit.disabled = false;
            }
        });
    }

    const examRows = document.querySelector('[data-exam-rows]');
    if (examRows) {
        const rows = Array.from(examRows.querySelectorAll('[data-exam-name]'));
        const search = document.querySelector('[data-exam-search]');
        const status = document.querySelector('select[data-exam-status]');
        const previous = document.querySelector('[data-exam-prev]');
        const next = document.querySelector('[data-exam-next]');
        const pageSize = 10;
        let page = 0;

        function renderList() {
            const term = search.value.trim().toLowerCase();
            const visible = rows.filter(row => row.dataset.examName.toLowerCase().includes(term)
                && (!status.value || row.dataset.examStatus === status.value));
            const pages = Math.max(1, Math.ceil(visible.length / pageSize));
            page = Math.min(Math.max(page, 0), pages - 1);
            const pageRows = new Set(visible.slice(page * pageSize, (page + 1) * pageSize));
            rows.forEach(row => { row.hidden = !pageRows.has(row); });
            examRows.querySelector('[data-exam-empty]').hidden = visible.length > 0;
            document.querySelector('[data-exam-result]').textContent = `共 ${visible.length} 场`;
            document.querySelector('[data-exam-page]').textContent = `${page + 1} / ${pages}`;
            previous.disabled = page === 0;
            next.disabled = page === pages - 1;
        }

        function filterList() {
            page = 0;
            renderList();
        }

        search.addEventListener('input', filterList);
        status.addEventListener('change', filterList);
        previous.addEventListener('click', () => { page -= 1; renderList(); });
        next.addEventListener('click', () => { page += 1; renderList(); });
        renderList();
    }

    document.querySelectorAll('[data-exam-security]').forEach(section => {
        const required = section.querySelector('[name="seb_required"]');
        const mode = section.querySelector('[data-seb-modes]');
        const modeValue = section.querySelector('[name="seb_config_mode"]');
        const independent = section.querySelector('[data-seb-independent]');
        const open = section.querySelector('[data-seb-open]');

        function syncSecurity() {
            modeValue.value = mode.value;
            mode.disabled = !required.checked;
            open.disabled = mode.disabled || mode.value !== 'exam';
            independent.querySelectorAll('input').forEach(input => { input.disabled = open.disabled; });
            if (open.disabled) {
                independent.hidden = true;
                open.setAttribute('aria-expanded', 'false');
            }
        }

        required.addEventListener('change', syncSecurity);
        mode.addEventListener('change', syncSecurity);
        open.addEventListener('click', () => {
            independent.hidden = !independent.hidden;
            open.setAttribute('aria-expanded', String(!independent.hidden));
        });
        independent.addEventListener('keydown', event => {
            if (event.key === 'Enter' && event.target.tagName === 'INPUT') event.preventDefault();
        });
        syncSecurity();
    });

    const drawer = document.getElementById('new-batch-form');
    if (drawer) document.body.append(drawer);
})();
