from datetime import datetime, timedelta
from pathlib import Path
import unittest
from unittest.mock import Mock

from flask import Flask, redirect, render_template, request, session, url_for

from routes import exam


def make_lobby_app(exams=(), started=False, submitted=False):
    root = Path(__file__).resolve().parents[1]
    app = Flask(__name__, template_folder=str(root / 'templates'), static_folder=str(root / 'static'))
    app.secret_key = 'lobby-preview-test'
    db = Mock()
    db.cursor.return_value.fetchone.return_value = dict(started=started, submitted=submitted)

    def resolve(preferred=None, *, available_exams):
        return next((e['id'] for e in available_exams if e['id'] == preferred), None)

    def access(user_id, exam_id, *, available_exams):
        item = next(e for e in available_exams if e['id'] == exam_id)
        return dict(status=item['access_status'], allowed=item['access_allowed'], server_time=datetime.now(),
                    exam_start_time=item['start_time'], exam_end_time=item['end_time'], paper_id=1, batch_id=2)

    app.register_blueprint(exam.create_exam_blueprint(dict(
        session=session, request=request, url_for=url_for, render_template=render_template,
        redirect=redirect, login_required=lambda view=None, **kwargs: view or (lambda func: func),
        datetime=datetime, get_user_available_exams=lambda user_id: exams,
        resolve_selected_exam_id=resolve, get_user_exam_access=access, get_db_connection=lambda: db,
        is_seb_exam_required=lambda item: bool(item and item.get('seb_required')),
        get_user_exam_problem_display_info=lambda *args, **kwargs: {
            11: dict(actual_id=11, display_number=1), 12: dict(actual_id=12, display_number=2),
        }, get_completion_status_map=lambda *args: {11: True},
    )))
    for endpoint in ('dashboard', 'problem_ajax', 'auth.logout', 'auth.update_password',
                     'auth.update_name', 'auth.update_avatar'):
        path = '/problem_ajax/<int:problem_id>' if endpoint == 'problem_ajax' else '/' + endpoint.replace('.', '/')
        app.add_url_rule(path, endpoint, lambda **kwargs: '')
    app.context_processor(lambda: dict(avatar_filename='default.svg'))
    return app


def assigned_exam(status='open', exam_id=9, offset=0, seb=False):
    now = datetime.now()
    start = now + timedelta(minutes=offset)
    return dict(id=exam_id, name=f'大学物理考试 {exam_id}', exam_type='normal', seb_required=seb,
                access_status=status, access_allowed=status == 'open', start_time=start,
                end_time=start + timedelta(minutes=90))


class ExamLobbyTests(unittest.TestCase):
    def get(self, app, path='/dashboard', username='20260001'):
        client = app.test_client()
        with client.session_transaction() as state:
            state.update(user_id=7, username=username, display_name='林同学')
        return client.get(path)

    def test_waits_for_earliest_assigned_exam_and_omits_question_bank(self):
        response = self.get(make_lobby_app((assigned_exam('not_started', 10, 60),
                                           assigned_exam('not_started', 9, 15))))
        text = response.get_data(as_text=True)
        self.assertIn('data-lobby-state="waiting"', text)
        self.assertIn('大学物理考试 9', text)
        self.assertIn('disabled>开始考试', text)
        self.assertNotIn('切换题库', text)
        self.assertEqual(response.headers['Cache-Control'], 'no-store')

    def test_open_seb_exam_uses_existing_guarded_entry(self):
        text = self.get(make_lobby_app((assigned_exam(seb=True),))).get_data(as_text=True)
        self.assertIn('href="/seb/continue/9"', text)

    def test_in_progress_resumes_first_unfinished_question(self):
        text = self.get(make_lobby_app((assigned_exam(),), started=True)).get_data(as_text=True)
        self.assertIn('href="/problem_ajax/2?exam_id=9"', text)
        self.assertIn('继续答题', text)

    def test_submitted_exam_remains_submitted_after_end(self):
        text = self.get(make_lobby_app((assigned_exam('ended', offset=-100),), submitted=True)).get_data(as_text=True)
        self.assertIn('data-lobby-state="submitted"', text)
        self.assertNotIn('data-exam-entry', text)

    def test_only_admin_can_open_interactive_preview(self):
        app = make_lobby_app()
        preview = '/admin/previews/exam-lobby'
        self.assertEqual(self.get(app, preview).status_code, 404)
        self.assertIn('当前没有考试安排', self.get(app).get_data(as_text=True))
        for state in ('waiting', 'open', 'in_progress', 'submitted', 'ended', 'empty'):
            with self.subTest(state=state):
                response = self.get(app, preview + '?state=' + state, username='admin')
                self.assertEqual(response.status_code, 200)
                self.assertIn('状态预览', response.get_data(as_text=True))
