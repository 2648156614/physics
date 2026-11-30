"""Cross-batch student search and marking, using only an isolated database."""
from pathlib import Path
import unittest
from unittest.mock import patch
from jinja2 import Environment, ChoiceLoader, DictLoader, FileSystemLoader, StrictUndefined
from services.choice_exam_service import ensure_schema
import test_exam_result_export as export_fixtures
import test_exam_arrangement_routes as fixtures


class ExamStudentSearchTests(unittest.TestCase):
    def setUp(self):
        self.data = export_fixtures.ExamResultExportTests()
        self.data.setUp()
        self.addCleanup(self.data.tearDown)
        self.db = self.data.db
        self.client = self.data.fixture.client
        self.db.executescript('''
            ALTER TABLE user_responses ADD COLUMN response_time TEXT;
            CREATE TABLE exam_secure_sessions(exam_id INT,user_id INT,exit_confirmed_at TEXT);
            UPDATE users SET major='Physics' WHERE id=2;
            INSERT INTO exam_batches VALUES(77,99,'other exam',NULL,NULL,'active',1);
            INSERT INTO exam_batch_students VALUES(99,77,99,1);
        ''')
        ensure_schema(fixtures.Cursor(self.db))
        self.db.commit()
        view = self.data.fixture.app.view_functions['admin.admin_exam_detail']
        self.globals = view.__wrapped__.__globals__

    def search(self, query):
        captured = {}
        def render(template, **context):
            captured.update(context)
            return 'rendered'
        with patch.dict(self.globals, render_template=render):
            response = self.client.get('/admin/exams/9?' + query)
        self.assertEqual(response.status_code, 200)
        return captured

    def test_all_batches_combined_filters_and_exam_isolation(self):
        context = self.search('batch_id=all')
        self.assertEqual({s['id'] for s in context['students']}, {1, 2, 3})
        self.assertEqual(context['total_students'], 3)
        self.assertEqual(context['batch_course_options'], ['A02', 'A10', 'B01'])
        context = self.search('batch_id=all&student_id=002&major=Physics&course=A10')
        self.assertEqual([s['id'] for s in context['students']], [2])
        self.assertEqual(context['students'][0]['batch_id'], 8)
        self.assertEqual(self.search('batch_id=all&student_id=1002&course=B01')['students'], [])
        self.assertEqual(self.search('batch_id=all&student_id=%27%20OR%201=1')['students'], [])

    def test_single_batch_compatibility_and_correct_batch_aggregates(self):
        self.assertEqual({s['id'] for s in self.search('batch_id=7')['students']}, {1, 3})
        self.assertEqual(self.search('batch_id=7&student_id=1002')['students'], [])
        single = self.search('batch_id=7&student_id=1001')['students'][0]
        across = self.search('batch_id=all&student_id=1001')['students'][0]
        self.assertEqual(single['answer_rows'], across['answer_rows'])
        self.assertEqual(single['completed_count'], across['completed_count'])
        self.assertNotEqual(single['batch_start_time'], self.search('batch_id=8')['students'][0]['batch_start_time'])

    def test_flag_keeps_all_scope_and_filters_and_validates_student_batch(self):
        values = dict(batch_id='8', return_scope='all', student_id='1002', major='Physics',
                      course='A10', csrf_token='test-csrf', flagged='1', note='现场拍题')
        response = self.client.post('/admin/exams/9/students/2/flag', data=values)
        self.assertIn('batch_id=all', response.location)
        self.assertIn('student_id=1002', response.location)
        self.assertIn('course=A10', response.location)
        self.assertEqual(self.db.execute('SELECT flagged FROM exam_student_flags WHERE exam_id=9 AND user_id=2').fetchone()[0], 1)
        values.update(batch_id='7', flagged='')
        self.client.post('/admin/exams/9/students/2/flag', data=values)
        self.assertEqual(self.db.execute('SELECT flagged FROM exam_student_flags WHERE exam_id=9 AND user_id=2').fetchone()[0], 1)

    def test_all_scope_template_has_real_batch_links_and_preserves_search(self):
        context = self.search('batch_id=all&student_id=1002&course=A10')
        context['exam'].update(paper_name='paper')
        env = Environment(loader=ChoiceLoader([
            DictLoader({'base.html': '{% block content %}{% endblock %}'}),
            FileSystemLoader(Path(__file__).parents[1] / 'templates')]),
            undefined=StrictUndefined, autoescape=True)
        env.globals['url_for'] = lambda endpoint, **kw: endpoint + '?' + '&'.join(f'{k}={v}' for k,v in kw.items())
        html = env.get_template('admin_exam_detail.html').render(**context)
        self.assertIn('全部批次学生', html)
        self.assertIn('data-batch-id="8"', html)
        self.assertIn('user_id=2&amp;exam_id=9&amp;batch_id=8', html)
        self.assertIn('name="return_scope" value="all"', html)
        self.assertIn('name="student_id" value="1002"', html)
        self.assertIn('事实说明或处理依据（选填）', html)
        self.assertNotIn('note.required', html)
        self.assertNotIn('调整时间与名单', html)
        self.assertNotIn('删除或归档批次', html)


if __name__ == '__main__':
    unittest.main()
