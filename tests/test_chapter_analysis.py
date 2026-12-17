import unittest
import ast
from pathlib import Path
from unittest.mock import Mock
from flask import Flask,session
from jinja2 import Environment,FileSystemLoader,StrictUndefined
from services.knowledge_analysis import build_knowledge_stats,build_chapter_analysis
ROOT=Path(__file__).parents[1]
class ChapterTests(unittest.TestCase):
 def fixture(self):
  ps=[dict(template_id=i,template_name='题目'+str(i),answer_count=1,paper_id=10,is_choice=False,
           knowledge_point=label) for i,label in enumerate(['磁场 / 磁通量','电场 / 电势','电场 / 电势','综合分析'],1)]
  rows=[dict(template_id=t,attempt_count=n,answer_rows=1,distinct_answers=1,min_index=0,max_index=0,correct_answers=c) for t,n,c in [(1,1,1),(2,1,0),(2,2,1),(3,1,0),(4,1,0)]]
  return build_chapter_analysis(build_knowledge_stats(ps,rows))
 def test_chapter_denominator_sorting_and_retry(self):
  data=self.fixture();c=data['chapters'][0]
  self.assertEqual(c['name'],'电场');self.assertEqual(c['rate'],50)
  self.assertEqual(c['total'],2);self.assertEqual(c['counts']['retry'],1)
  self.assertEqual(c['problems'][0]['template_id'],3)
  self.assertEqual(len(data['unclassified']),1)
  self.assertEqual(c['problems'][0]['cause_note'],'具体错因待核实')
 def test_teacher_and_student_rendering(self):
  env=Environment(loader=FileSystemLoader(ROOT/'templates'),undefined=StrictUndefined,autoescape=True)
  env.globals['url_for']=lambda endpoint,**kw: '/'+endpoint
  for student in (False,True):
   html=env.get_template('_chapter_analysis.html').render(chapter_analysis=self.fixture(),self_view=student,selected_paper_id=10)
   self.assertIn('data-chapter-back',html);self.assertIn('data-chapter-select',html)
   self.assertIn('数据依据',html);self.assertIn('行动建议',html)
   self.assertEqual('补充分类' in html,not student)
   self.assertNotIn('学生反馈',html)
 def test_self_route_ignores_foreign_user_and_scope(self):
  tree=ast.parse((ROOT/'routes/student.py').read_text(encoding='utf-8'))
  node=next(n for n in ast.walk(tree) if isinstance(n,ast.FunctionDef) and n.name=='student_answer_details')
  node.decorator_list=[]
  render=Mock(return_value='own')
  namespace=dict(session=session,render_student_details=render)
  exec(compile(ast.Module(body=[node],type_ignores=[]),'<route>','exec'),namespace)
  app=Flask(__name__);app.secret_key='test'
  with app.test_request_context('/student/answer-details?user_id=999&exam_id=99&batch_id=88'):
   session['user_id']=25
   self.assertEqual(namespace['student_answer_details'](),'own')
  render.assert_called_once_with(25,self_view=True)
 def test_empty_chapters(self):
  self.assertEqual(build_chapter_analysis([]),dict(chapters=[],unclassified=[]))

 def test_self_view_blocks_unfinished_batch_before_loading_answers(self):
  from datetime import datetime,timedelta
  from flask import request,redirect,flash,url_for
  tree=ast.parse((ROOT/'routes/student.py').read_text(encoding='utf-8'))
  node=next(n for n in ast.walk(tree) if isinstance(n,ast.FunctionDef) and n.name=='render_student_details')
  cursor=Mock();cursor.fetchone.side_effect=[dict(username='s'),dict(paper_id=10,report_end_time=datetime.now()+timedelta(days=1))]
  connection=Mock();connection.cursor.return_value=cursor
  namespace=dict(session=session,request=request,datetime=datetime,get_db_connection=lambda:connection,flash=flash,redirect=redirect,url_for=url_for)
  exec(compile(ast.Module(body=[node],type_ignores=[]),'<details>','exec'),namespace)
  app=Flask(__name__);app.secret_key='test';app.add_url_rule('/dashboard','dashboard',lambda:'home')
  with app.test_request_context('/student/answer-details?user_id=999&exam_id=99'):
   session.update(selected_exam_id=8,selected_exam_batch_id=7)
   response=namespace['render_student_details'](25,self_view=True)
   self.assertEqual(response.status_code,302)
   self.assertEqual(cursor.execute.call_count,2)
   self.assertEqual(cursor.execute.call_args.args[1],(25,8,7))
   cursor.close.assert_called_once();connection.close.assert_called_once()
