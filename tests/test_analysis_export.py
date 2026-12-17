import io
import unittest
from openpyxl import load_workbook
from services.exam_result_export_service import load_analysis,analysis_workbook_bytes,ExportNotReady,HEADERS
from services.choice_exam_service import ensure_schema
from test_exam_arrangement_routes import Cursor

class AnalysisExportTests(unittest.TestCase):
 def setUp(self):
  from test_exam_result_export import ExamResultExportTests as Fixture
  self.f=Fixture();self.f.setUp();self.addCleanup(self.f.tearDown)
  self.db=self.f.db
  self.db.executescript("""
   ALTER TABLE user_responses ADD COLUMN response_time TEXT;
   ALTER TABLE problem_templates ADD COLUMN template_name TEXT;
   ALTER TABLE problem_templates ADD COLUMN knowledge_point TEXT;
   UPDATE problem_templates SET template_name='example',knowledge_point='电场 / 电势';
   UPDATE problem_templates SET knowledge_point='旧粗类' WHERE id=201;
   CREATE TABLE exam_secure_sessions(exam_id INT,user_id INT,exit_confirmed_at TEXT);
   UPDATE user_responses SET response_time='2026-11-29 09:00:00';
  """)
  ensure_schema(Cursor(self.db));self.db.commit()
 def bundle(self,batch=None):return load_analysis(self.f.connect,self.f.fixture.exam(),batch)
 def test_four_sheets_consistent_first_scope_and_weights(self):
  b=self.bundle();byid={r['student']['id']:r for r in b['students']}
  self.assertEqual(byid[1]['numeric_first_correct'],0)
  self.assertEqual(byid[2]['numeric_first_correct'],1)
  questions={q['id']:q for q in b['questions']}
  self.assertEqual(questions[101]['known'],1)
  self.assertEqual(questions[101]['unknown_first'],1)
  self.assertEqual(questions[101]['allocated'],2)
  self.assertEqual(questions[101]['correct'],1)
  self.assertEqual(questions[201]['attempted'],1)
  self.assertEqual(questions[201]['unknown_first'],0)
  self.assertEqual(sum(q['allocated'] for q in b['questions']),6)
  self.assertEqual(sum(v['total'] for g in b['groups'] for v in g['chapters'].values()),6)
  wb=load_workbook(io.BytesIO(analysis_workbook_bytes(b)))
  self.assertEqual(len(wb.sheetnames),4)
  self.assertEqual([c.value for c in wb.worksheets[0][1]][:12],HEADERS)
  self.assertTrue(all(ws.auto_filter.ref for ws in wb))
 def test_removed_and_submitted_states_and_formula_safety(self):
  self.db.execute('UPDATE exam_batch_students SET is_active=0 WHERE user_id=3')
  self.db.execute("INSERT INTO exam_choice_sessions VALUES(9,1,1)")
  self.db.execute("UPDATE users SET name='=1+1' WHERE id=1")
  self.db.commit();b=self.bundle();byid={r['student']['id']:r for r in b['students']}
  self.assertEqual(byid[1]['exam_status'],'已交卷')
  self.assertEqual(byid[3]['exam_status'],'已移出名单')
  wb=load_workbook(io.BytesIO(analysis_workbook_bytes(b)))
  cells=[c for ws in wb for row in ws for c in row if c.value=='=1+1']
  self.assertTrue(cells);self.assertTrue(all(c.data_type=='s' for c in cells))
 def test_pending_and_wrong_batch_and_scope(self):
  self.assertEqual(len(self.bundle(7)['students']),2)
  with self.assertRaises(ValueError):self.bundle(77)
  self.db.execute('DELETE FROM exam_grading_done WHERE user_id=1')
  with self.assertRaises(ExportNotReady):self.bundle()
 def test_route_has_four_sheets_and_keeps_single_sheet(self):
  for suffix,count in [('&analysis=1',4),('',1)]:
   response=self.f.fixture.client.get('/admin/export/all-student-analytics?exam_id=9'+suffix)
   self.assertEqual(response.status_code,200)
   wb=load_workbook(io.BytesIO(response.data));self.assertEqual(len(wb.sheetnames),count)
 def test_4000_student_export_fixed_query_count_and_totals(self):
  import time
  import tracemalloc
  self.db.executescript('''CREATE INDEX analysis_q ON exam_user_questions(exam_id,user_id,template_id,batch_id);
   CREATE INDEX analysis_r ON user_responses(exam_id,user_id,template_id,attempt_count);
   CREATE INDEX analysis_roster ON exam_batch_students(exam_id,user_id,batch_id);''')
  self.db.executemany('INSERT INTO users VALUES(?,?,?,?,?,?)',[(i,str(i),'sample','class','major','C10') for i in range(100,4100)])
  self.db.executemany('INSERT INTO exam_batch_students VALUES(9,7,?,1)',[(i,) for i in range(100,4100)])
  self.db.executemany("INSERT INTO problem_templates(id,paper_id,answer_count,status,template_name,knowledge_point) VALUES(?,10,2,'active','synthetic','电场 / 电势')",[(t,) for t in range(300,310)])
  self.db.executemany('INSERT INTO exam_user_questions VALUES(9,7,?,?)',[(i,t) for i in range(100,4100) for t in range(300,310)])
  self.db.executemany('''INSERT INTO user_responses(exam_id,batch_id,user_id,template_id,attempt_count,answer_index,is_correct,time_taken,user_answer,problem_text)
    VALUES(9,7,?,?,?,?,?,5,1,'numeric')''',[(i,t,a,index,int(a==2)) for i in range(100,4100) for t in range(300,310) for a in (1,2) for index in (0,1)])
  exam=self.f.fixture.exam()
  queries=[];self.db.set_trace_callback(queries.append)
  tracemalloc.start();start=time.perf_counter()
  bundle=load_analysis(self.f.connect,exam);payload=analysis_workbook_bytes(bundle)
  elapsed=time.perf_counter()-start;_,peak=tracemalloc.get_traced_memory();tracemalloc.stop()
  self.db.set_trace_callback(None)
  self.assertEqual(len(bundle['students']),4003)
  self.assertEqual(sum(q['allocated'] for q in bundle['questions']),40006)
  self.assertEqual(len([q for q in queries if q.lstrip().upper().startswith('SELECT')]),4)
  self.assertGreater(len(payload),10000)
  native_start=time.perf_counter();analysis_workbook_bytes(load_analysis(self.f.connect,exam));native_elapsed=time.perf_counter()-native_start
  print('Native isolated export %.2fs' % native_elapsed)
  print('Isolated SQLite 4003 students / 160000 responses four-sheet export: %.2fs, Python traced peak %.1f MiB' % (elapsed,peak/1024/1024))
