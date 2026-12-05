(() => {
    'use strict';

    const sharedSettings = document.getElementById('shared-seb-settings');
    if (sharedSettings && location.hash === '#shared-seb-settings') sharedSettings.open = true;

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
        const modes = section.querySelector('[data-seb-modes]');
        const independent = section.querySelector('[data-seb-independent]');
        function syncSecurity() {
            modes.hidden = !required.checked;
            independent.hidden = !required.checked || !section.querySelector('[name="seb_config_mode"][value="exam"]').checked;
            independent.querySelectorAll('input').forEach(input => { input.disabled = independent.hidden; });
        }
        section.addEventListener('change', syncSecurity);
        syncSecurity();
    });

    const drawer = document.getElementById('new-batch-form');
    if (drawer) document.body.append(drawer);

    const form = document.querySelector('[data-single-paper]');
    if (!form) return;
    const paper = form.elements.paper_id;
    const random = form.querySelector('#exam-random');
    const mandatory = form.querySelector('[data-mandatory-list]');
    const selection = form.querySelector('[data-mandatory-selection]');
    const summary = form.querySelector('[data-plan-summary]');
    const error = form.querySelector('[data-plan-error]');
    const submit = form.querySelector('[type="submit"]');
    let questions = null;

    function syncPlan() {
        const choices = Array.from(mandatory.querySelectorAll('input'));
        const selected = choices.filter(input => input.checked);
        const extra = random.valueAsNumber;
        random.max = String(choices.length - selected.length);
        selection.textContent = selected.map(input => input.dataset.questionName).join('、') || '未选择';
        summary.textContent = paper.value && questions
            ? `必考 ${selected.length} 道 + 额外随机 ${Number.isInteger(extra) ? extra : 0} 道 = 每人 ${selected.length + (Number.isInteger(extra) ? extra : 0)} 道`
            : '请先选择题库。';
        const valid = Boolean(questions && paper.value && random.validity.valid && selected.length + extra > 0);
        error.hidden = !questions || !paper.value || valid;
        if (questions && paper.value && !valid) {
            error.textContent = choices.length ? '每人至少作答 1 题，随机题数不得超过题库剩余题量。' : '所选题库暂无可用题目。';
        }
        form.elements.question_plan.value = valid ? JSON.stringify([{
            paper_id: Number(paper.value), mandatory_ids: selected.map(input => Number(input.value)), random_count: extra
        }]) : '';
        form.elements.question_count.value = valid ? String(selected.length + extra) : '';
        submit.disabled = !valid;
        return valid;
    }

    function selectPaper() {
        mandatory.replaceChildren();
        random.value = '0';
        const pool = (questions || []).filter(item => Number(item.paper_id) === Number(paper.value));
        for (const item of pool) {
            const label = document.createElement('label');
            label.className = 'exam-question-option';
            const input = document.createElement('input');
            input.type = 'checkbox';
            input.className = 'form-check-input';
            input.value = String(item.id);
            input.dataset.questionName = item.template_name;
            label.append(input, document.createTextNode(item.template_name));
            mandatory.append(label);
        }
        if (!pool.length) mandatory.textContent = '请先选择有可用题目的题库。';
        syncPlan();
    }

    paper.addEventListener('change', selectPaper);
    mandatory.addEventListener('change', syncPlan);
    random.addEventListener('input', syncPlan);
    form.addEventListener('submit', event => { if (!syncPlan()) event.preventDefault(); });
    fetch('/admin/exams/question-options', {cache: 'no-store'})
        .then(async response => {
            const data = await response.json();
            if (!response.ok || !data.success) throw new Error('题库加载失败');
            questions = data.questions;
            selectPaper();
        })
        .catch(() => {
            error.textContent = '题库加载失败，请刷新页面重试。';
            error.hidden = false;
        });
})();
