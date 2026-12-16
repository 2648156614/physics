(() => {
    const clock = document.querySelector('[data-remaining]');
    if (clock) {
        const deadline = performance.now() + Number(clock.dataset.remaining) * 1000;
        const hours = clock.querySelector('[data-hours]');
        const minutes = clock.querySelector('[data-minutes]');
        const seconds = clock.querySelector('[data-seconds]');
        const display = (value) => String(value).padStart(2, '0');

        const tick = () => {
            const left = Math.max(0, Math.ceil((deadline - performance.now()) / 1000));
            hours.textContent = display(Math.floor(left / 3600));
            minutes.textContent = display(Math.floor(left / 60) % 60);
            seconds.textContent = display(left % 60);
            if (left > 0) return;

            window.clearInterval(timer);
            const entry = document.querySelector('[data-exam-entry]');
            if (entry) {
                entry.removeAttribute('href');
                entry.setAttribute('aria-disabled', 'true');
            }
            document.querySelector('[data-lobby-note]').textContent = '正在更新考试状态…';
            window.location.replace(clock.dataset.next);
        };

        const timer = window.setInterval(tick, 250);
        document.addEventListener('visibilitychange', () => {
            if (!document.hidden) tick();
        });
        tick();
    }

    const selector = document.getElementById('preview-state');
    if (selector) selector.addEventListener('change', () => selector.form.requestSubmit());

    const dialog = document.getElementById('lobby-demo-dialog');
    if (!dialog) return;
    const showDemo = (title, note, canSubmit = false) => {
        dialog.querySelector('#demo-title').textContent = title;
        dialog.querySelector('#demo-note').textContent = note;
        dialog.querySelector('#demo-submit').hidden = !canSubmit;
        dialog.showModal();
    };
    for (const button of document.querySelectorAll('[data-preview-action]')) {
        button.addEventListener('click', () => showDemo(button.dataset.previewAction, '预览中的账号操作仅作演示。'));
    }
    document.querySelector('[data-preview-resume]')?.addEventListener('click', () => {
        showDemo('继续答题', '正式考试中，这里会返回答题页。', true);
    });
})();
