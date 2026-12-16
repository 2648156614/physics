(() => {
    'use strict';

    function element(tag, text, className) {
        const node = document.createElement(tag);
        if (text) node.textContent = text;
        if (className) node.className = className;
        return node;
    }

    function initPlanner(form) {
        const paper = form.elements.paper_id;
        const total = form.elements.question_count;
        const payload = form.elements.question_plan;
        const picker = form.querySelector('[data-paper-picker]');
        const options = form.querySelector('[data-paper-options]');
        const summary = form.querySelector('[data-bank-summary]');
        const count = form.querySelector('[data-plan-summary]');
        const message = form.querySelector('[data-plan-message]');
        const submit = form.querySelector('[data-save-exam]');
        const dialog = document.querySelector('[data-question-dialog]');
        const random = dialog.querySelector('#plan-random');
        const search = dialog.querySelector('#plan-question-search');
        const checks = dialog.querySelector('[data-question-checks]');
        const feedback = dialog.querySelector('[data-question-message]');
        const apply = dialog.querySelector('[data-question-save]');
        const banks = new Map();
        let activeBank;
        let original;
        let locked = false;
        let hasPlan = false;
        let loaded = false;

        function currentPlan() {
            return [...banks.values()].filter(bank => bank.toggle.checked)
                .map(bank => ({paper_id: bank.id, mandatory_ids: bank.mandatory, random_count: bank.random}))
                .sort((first, second) => first.paper_id - second.paper_id);
        }

        function sync() {
            if (!loaded) return false;
            const plan = currentPlan();
            const size = plan.reduce((sum, row) => sum + row.mandatory_ids.length + row.random_count, 0);
            const valid = locked || (plan.length > 0 && plan.every(row => row.mandatory_ids.length + row.random_count > 0));
            count.textContent = `每人 ${locked ? total.value : size} 题`;
            picker.textContent = plan.length ? `已选 ${plan.length} 个题库` : '选择题库';
            message.textContent = locked ? '已有学生进入考试，选题方案已锁定。'
                : !plan.length ? '先勾选所需题库。'
                : valid ? '点击所选题库可调整必考题和随机题数。' : '请为每个已选题库设置至少 1 道题。';
            message.classList.toggle('text-danger', plan.length > 0 && !valid);
            summary.replaceChildren();
            if (!plan.length) summary.append(element('p', '还没有选择题库', 'text-muted small mb-0'));
            for (const row of plan) {
                const bank = banks.get(row.paper_id);
                const button = element('button', bank.name, 'exam-bank-button');
                button.type = 'button';
                button.append(element('small', `必考 ${bank.mandatory.length} · 随机 ${bank.random}`));
                button.addEventListener('click', () => openQuestions(bank));
                summary.append(button);
            }
            if (!locked) {
                if (plan.length) paper.value = String(plan[0].paper_id);
                total.value = String(size);
                const unchangedLegacy = !hasPlan && original.length > 0 && JSON.stringify(plan) === JSON.stringify(original);
                payload.value = unchangedLegacy || !valid ? '' : JSON.stringify(plan);
            }
            submit.disabled = !valid;
            return valid;
        }

        function checkedQuestions() {
            return [...checks.querySelectorAll('input:checked')].map(input => Number(input.value)).sort((a, b) => a - b);
        }

        function syncDialog() {
            const selected = checkedQuestions();
            const extra = random.valueAsNumber;
            random.max = String(Math.max(0, activeBank.questions.length - selected.length));
            const valid = random.validity.valid && selected.length + extra > 0;
            apply.disabled = locked || !valid;
            feedback.textContent = locked ? '已锁定，仅可查看。'
                : valid ? `本题库合计 ${selected.length + extra} 题`
                : `至少选 1 题，额外随机最多 ${random.max} 题。`;
            return valid;
        }

        function openQuestions(bank) {
            activeBank = bank;
            dialog.querySelector('[data-question-title]').textContent = bank.name;
            random.value = String(bank.random);
            random.disabled = locked;
            search.value = '';
            checks.replaceChildren();
            for (const question of bank.questions) {
                const label = element('label', '', 'exam-question-option');
                const input = element('input', '', 'form-check-input');
                input.type = 'checkbox';
                input.value = String(question.id);
                input.checked = bank.mandatory.includes(Number(question.id));
                input.disabled = locked;
                label.append(input, document.createTextNode(question.template_name));
                checks.append(label);
            }
            if (!bank.questions.length) checks.append(element('p', '当前题库没有可用题目。', 'text-muted mb-0'));
            syncDialog();
            dialog.showModal();
        }

        form.addEventListener('submit', event => { if (!sync()) event.preventDefault(); });
        checks.addEventListener('change', syncDialog);
        random.addEventListener('input', syncDialog);
        search.addEventListener('input', () => {
            const term = search.value.trim().toLowerCase();
            for (const label of checks.querySelectorAll('label')) {
                label.hidden = !label.textContent.toLowerCase().includes(term);
            }
        });
        dialog.querySelector('[data-question-cancel]').addEventListener('click', () => dialog.close());
        apply.addEventListener('click', () => {
            if (locked || !syncDialog()) return;
            activeBank.mandatory = checkedQuestions();
            activeBank.random = random.valueAsNumber;
            dialog.close();
            sync();
        });

        fetch(form.dataset.optionsUrl, {cache: 'no-store'})
            .then(async response => {
                const data = await response.json();
                if (!response.ok || !data.success) throw new Error('题库加载失败');
                locked = Boolean(data.locked);
                hasPlan = Boolean(data.has_plan);
                original = (data.selected || []).map(row => ({
                    paper_id: Number(row.paper_id),
                    mandatory_ids: row.mandatory_ids.map(Number).sort((a, b) => a - b),
                    random_count: Number(row.random_count)
                })).sort((a, b) => a.paper_id - b.paper_id);
                const questionsByBank = new Map();
                for (const question of data.questions) {
                    const id = Number(question.paper_id);
                    if (!questionsByBank.has(id)) questionsByBank.set(id, []);
                    questionsByBank.get(id).push(question);
                }
                for (const source of data.papers) {
                    const id = Number(source.id);
                    const selection = original.find(row => row.paper_id === id);
                    const label = element('label', '', 'exam-question-option');
                    const toggle = element('input', '', 'form-check-input');
                    const questions = questionsByBank.get(id) || [];
                    toggle.type = 'checkbox';
                    toggle.checked = Boolean(selection);
                    toggle.disabled = locked || (!selection && !questions.length);
                    label.append(toggle, document.createTextNode(source.name + (source.is_enabled ? '' : '（保存后开启）')));
                    options.append(label);
                    banks.set(id, {id, name: source.name, questions, toggle,
                        mandatory: selection ? selection.mandatory_ids : [],
                        random: selection ? selection.random_count : 0});
                    toggle.addEventListener('change', sync);
                }
                if (!banks.size) options.textContent = '暂无可用题库。';
                if (locked) payload.value = hasPlan ? JSON.stringify(data.selected) : '';
                loaded = true;
                picker.disabled = false;
                sync();
            })
            .catch(() => {
                message.textContent = '题库加载失败，请刷新页面重试。';
                message.classList.add('text-danger');
            });
    }

    document.addEventListener('DOMContentLoaded', () => {
        document.querySelectorAll('form[data-question-planner]').forEach(initPlanner);
    });
})();
