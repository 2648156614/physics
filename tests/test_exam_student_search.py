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
                      course='A10', page='2', csrf_token='test-csrf', flagged='1', note='现场拍题')
        response = self.client.post('/admin/exams/9/students/2/flag', data=values)
        self.assertIn('batch_id=all', response.location)
        self.assertIn('student_id=1002', response.location)
        self.assertIn('page=2', response.location)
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

    def test_incomplete_answers_wrong_batch_and_unassigned_not_counted(self):
        students={s['id']:s for s in self.search('batch_id=all')['students']}
        self.assertEqual(students[1]['completed_count'],2)
        self.assertEqual(students[2]['completed_count'],1)
        self.assertEqual(students[1]['answered_count'],3)
        self.assertEqual(students[2]['answered_count'],2)
        self.assertEqual(students[1]['answer_rows'],6)

    def test_live_times_roster_and_flags_do_not_go_stale(self):
        initial=self.search('batch_id=7')
        self.db.execute("UPDATE exam_batches SET end_time='2099-12-16 12:00' WHERE id=7")
        self.db.execute('UPDATE exam_batch_students SET is_active=0 WHERE user_id=3')
        self.db.execute("INSERT INTO exam_student_flags(exam_id,user_id,flagged,note) VALUES(9,3,1,'checked')")
        context=self.search('batch_id=7')
        student=next(s for s in context['students'] if s['id']==3)
        self.assertEqual(student['exam_status'],'removed')
        self.assertTrue(student['cheating_flag'])
        self.assertEqual(student['cheating_note'],'checked')
        self.assertEqual(context['status_counts']['removed'],1)
        self.assertEqual(context['selected_batch']['end_time'].year,2099)
        self.assertNotEqual(initial['selected_batch']['end_time'],context['selected_batch']['end_time'])

    def test_4000_students_paging_counts_filters_and_page_queries(self):
        import time
        self.db.executescript("""
            CREATE INDEX test_response_lookup ON user_responses(exam_id,user_id,template_id,attempt_count);
            CREATE INDEX test_question_lookup ON exam_user_questions(batch_id,user_id,template_id);
        """)
        self.db.executemany('INSERT INTO users VALUES(?,?,?,?,?,?)',
            [(i,str(10000+i),'student'+str(i),'Large class','Large major','Large course') for i in range(100,4100)])
        self.db.executemany('INSERT INTO exam_batch_students VALUES(9,7,?,1)',[(i,) for i in range(100,4100)])
        self.db.executemany("INSERT INTO problem_templates VALUES(?,10,2,NULL,'active')",[(t,) for t in range(300,310)])
        self.db.executemany('INSERT INTO exam_user_questions VALUES(9,7,?,?)',
                            [(i,t) for i in range(100,4100) for t in range(300,310)])
        self.db.executemany("""INSERT INTO user_responses
            (exam_id,batch_id,user_id,template_id,attempt_count,answer_index,is_correct,time_taken,user_answer,problem_text)
            VALUES(9,7,?,?,?,?,?,5,1,'synthetic')""",
            [(i,t,a,index,int(a==2)) for i in range(100,4100) for t in range(300,310)
             for a in (1,2) for index in (0,1)])
        queries=[]
        self.db.set_trace_callback(queries.append)
        start=time.perf_counter()
        context=self.search('batch_id=all&page=2')
        elapsed=time.perf_counter()-start
        self.db.set_trace_callback(None)
        self.assertEqual(context['total_students'],4003)
        self.assertEqual(context['filtered_total'],4003)
        self.assertEqual(len(context['students']),50)
        self.assertEqual(sum(context['status_counts'].values()),4003)
        self.assertIn('Large class',context['batch_class_options'])
        self.assertIn('batch_id=all',context['next_page_url'])
        context['exam']['paper_name']='paper'
        env=Environment(loader=ChoiceLoader([
            DictLoader({'base.html':'{% block content %}{% endblock %}'}),
            FileSystemLoader(Path(__file__).parents[1]/'templates')]),undefined=StrictUndefined,autoescape=True)
        env.globals['url_for']=lambda endpoint,**kw: endpoint+'?'+ '&'.join(f'{k}={v}' for k,v in kw.items())
        html=env.get_template('admin_exam_detail.html').render(**context)
        self.assertEqual(html.count('data-flag-url='),50)
        self.assertIn('共 4003 人',html)
        self.assertIn('第 2 / 81 页',html)
        page_query=next(q for q in queries if 'AS answered_count' in q)
        import re
        page_ids=re.search(r'aq.user_id IN \(([^)]+)\)',page_query).group(1).split(',')
        self.assertEqual(len(page_ids),50)
        self.assertEqual({int(i) for i in page_ids},{s['id'] for s in context['students']})
        last=self.search('batch_id=all&page=999999')
        self.assertEqual(last['page'],81)
        self.assertEqual(len(last['students']),3)
        filtered=self.search('batch_id=all&class_name=Large+class&page=2')
        self.assertEqual(filtered['filtered_total'],4000)
        self.assertEqual(len(filtered['students']),50)
        self.assertIn('class_name=Large+class',filtered['next_page_url'])
        self.assertEqual(self.search('page=-10')['page'],1)
        print('Synthetic SQLite 4003 students / 40000 assignments / 160000 responses: %.3fs, 50 rendered rows' % elapsed)


if __name__ == '__main__':
    unittest.main()
