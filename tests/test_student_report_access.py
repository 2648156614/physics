"""Student reports are hidden and direct/legacy URLs cannot expose answers."""
import importlib.util
from pathlib import Path
import unittest
from unittest.mock import Mock

from flask import Flask, render_template, redirect, session, url_for

ROOT = Path(__file__).parents[1]


class StudentReportAccessTests(unittest.TestCase):
    def test_history_and_old_statistics_urls_redirect_before_database_access(self):
        from test_seb_entry_routes import SebEntryRouteTests
        fixture = SebEntryRouteTests()
        fixture.setUp()
        fixture.login_student()
        query = Mock(side_effect=AssertionError('Student reports must not query data'))
        namespace = fixture.app.view_functions['exam.history'].__wrapped__.__globals__
        namespace['get_db_connection'] = query
        for path in ('/history', '/debug/history', '/stats'):
            response = fixture.client.get(path)
            self.assertEqual(response.status_code, 302, path)
            self.assertEqual(response.headers['Location'], '/dashboard')
        query.assert_not_called()

    def test_student_details_and_legacy_profile_are_blocked(self):
        app = Flask(__name__)
        app.secret_key = 'fixture'
        spec = importlib.util.spec_from_file_location('student_report_access_routes', ROOT / 'routes/student.py')
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        query = Mock(side_effect=AssertionError('Student reports must not query data'))
        app.register_blueprint(module.create_student_blueprint(dict(
            login_required=lambda view: view, session=session, redirect=redirect,
            url_for=url_for, get_db_connection=query)))
        app.add_url_rule('/dashboard', 'dashboard', lambda: 'dashboard')
        with app.test_client() as client:
            with client.session_transaction() as state:
                state.update(user_id=25, username='student')
            for path in ('/student/profile?user_id=999&exam_id=9',):
                response = client.get(path)
                self.assertEqual(response.status_code, 302)
                self.assertEqual(response.headers['Location'], '/dashboard')
        query.assert_not_called()

    def test_rendered_student_pages_do_not_link_to_reports_but_admin_navigation_does(self):
        app = Flask(__name__, template_folder=str(ROOT / 'templates'))
        app.secret_key = 'fixture'
        app.jinja_env.globals['url_for'] = lambda endpoint, **kwargs: '/' + endpoint
        for username in ('student', 'admin'):
            with app.test_request_context('/dashboard'):
                session.update(user_id=25, username=username)
                context = dict(is_admin=username == 'admin', display_name='User', avatar_filename='default.svg',
                    completed_all=True, completed_count=0, total_problems=0, problems=[],
                    selected_paper=None, exam_access=dict(allowed=True), has_available_papers=False,
                    total_attempts=0, total_time=0, correct_rate=0)
                for template in ('base.html', 'dashboard.html'):
                    html = render_template(template, **context)
                    if username == 'student':
                        self.assertNotIn('href="/history"', html)
                        if template == 'base.html':
                            self.assertIn('href="/student_answer_details"', html)
                    else:
                        self.assertIn('href="/history"', html)
                        self.assertIn('href="/student_answer_details"', html)


if __name__ == '__main__':
    unittest.main()
