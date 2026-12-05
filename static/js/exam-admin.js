(() => {
    'use strict';

    const sharedSettings = document.getElementById('shared-seb-settings');
    if (sharedSettings && location.hash === '#shared-seb-settings') {
        sharedSettings.querySelector('[data-shared-seb-form]').open = true;
        bootstrap.Dropdown.getOrCreateInstance(sharedSettings.querySelector('[data-bs-toggle="dropdown"]')).show();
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
