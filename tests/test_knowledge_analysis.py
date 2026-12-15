import sqlite3
import unittest
from pathlib import Path
from flask import Flask, session, request, redirect, url_for, flash, render_template
from jinja2 import ChoiceLoader, DictLoader, FileSystemLoader
from services.knowledge_analysis import build_knowledge_stats, normalize_label
from routes.question import create_question_blueprint
from test_exam_arrangement_routes import Connection

ROOT=Path(__file__).parents[1]

class KnowledgeTests(unittest.TestCase):
    def problem(self, tid=1, count=2, label='电磁学 / 动生电动势'):
        return dict(template_id=tid, answer_count=count, knowledge_point=label)

    def attempt(self, tid=1, number=1, correct=2, count=2):
        return dict(template_id=tid, attempt_count=number, answer_rows=count,
                    distinct_answers=count, min_index=0, max_index=count-1, correct_answers=correct)

    def test_retry_does_not_erase_first_failure(self):
        result=build_knowledge_stats([self.problem(),self.problem(2)],
          [self.attempt(correct=0),self.attempt(number=2),self.attempt(2)])[0]
        self.assertEqual(result['correct_rate'],50)
        self.assertEqual(result['avg_attempts'],1.5)
        self.assertEqual(result['completed_templates'],2)
        self.assertEqual(result['status'],'优先巩固')

    def test_missing_answers_and_missing_first_not_guessed(self):
        for row in (self.attempt(count=1,correct=1),self.attempt(number=2)):
            result=build_knowledge_stats([self.problem()],[row])[0]
            self.assertEqual(result['first_known'],0)
            self.assertEqual(result['status'],'证据有限')

    def test_unmeasured_and_unclassified(self):
        self.assertEqual(build_knowledge_stats([self.problem()],[])[0]['status'],'未测')
        self.assertEqual(build_knowledge_stats([self.problem(label='力学')],[self.attempt()])[0]['status'],'待分类')

    def test_duplicate_answer_indices_not_complete(self):
        row=self.attempt();row['distinct_answers']=1
        result=build_knowledge_stats([self.problem()],[row])[0]
        self.assertEqual(result['first_known'],0)
        self.assertEqual(result['completed_templates'],0)

    def test_labels(self):
        self.assertEqual(normalize_label(' 电磁学/ 动生电动势 '),'电磁学 / 动生电动势')
        for value in ('力学','a/b/c','/','x'*50+'/y'):
            with self.assertRaises(ValueError): normalize_label(value)

class ClassificationRoutes(unittest.TestCase):
    def setUp(self):
        self.db=sqlite3.connect(':memory:');self.db.row_factory=sqlite3.Row
        self.db.executescript("CREATE TABLE problem_templates(id INTEGER PRIMARY KEY,paper_id INT,template_name TEXT,knowledge_point TEXT,status TEXT,version_number INT); INSERT INTO problem_templates VALUES(1,3,'旧题','力学','retired',1); INSERT INTO problem_templates VALUES(2,4,'另一题','力学','active',1);")
        self.app=Flask(__name__);self.app.secret_key='test'
        self.app.jinja_loader=ChoiceLoader([DictLoader({'base.html':'{% block content %}{% endblock %}'}),FileSystemLoader(str(ROOT/'templates'))])
        self.app.add_url_rule('/manage','admin_manage_problems',lambda:'manage')
        self.app.register_blueprint(create_question_blueprint(dict(
            login_required=lambda f=None, **kw: f if f else (lambda view:view), session=session, request=request,
            redirect=redirect,url_for=url_for,flash=flash,render_template=render_template,
            get_db_connection=lambda:Connection(self.db))))
        self.client=self.app.test_client()
        with self.client.session_transaction() as state:
            state.update(username='admin',classification_token='token')

    def tearDown(self): self.db.close()

    def test_only_selected_version_is_changed(self):
        self.assertEqual(self.client.get('/admin/knowledge-classification?paper_id=3').status_code,200)
        response=self.client.post('/admin/knowledge-classification?paper_id=3',data=dict(token='token',template_id=1,previous='力学',knowledge_point='力学 / 牛顿第二定律'))
        self.assertEqual(response.status_code,302)
        rows=self.db.execute('SELECT * FROM problem_templates ORDER BY id').fetchall()
        self.assertEqual(len(rows),2)
        self.assertEqual(rows[0]['knowledge_point'],'力学 / 牛顿第二定律')
        self.assertEqual(rows[0]['version_number'],1)
        self.assertEqual(rows[1]['knowledge_point'],'力学')

    def test_permission_token_scope_and_concurrency(self):
        for data,status in ((dict(token='wrong',template_id=1),400),
                            (dict(token='token',template_id=2,knowledge_point='力学 / 功'),404),
                            (dict(token='token',template_id=1,previous='changed',knowledge_point='力学 / 功'),302)):
            self.assertEqual(self.client.post('/admin/knowledge-classification?paper_id=3',data=data).status_code,status)
        self.assertEqual(self.db.execute('SELECT knowledge_point FROM problem_templates WHERE id=1').fetchone()[0],'力学')
        with self.client.session_transaction() as state: state['username']='student'
        self.assertEqual(self.client.get('/admin/knowledge-classification?paper_id=3').status_code,403)

if __name__=='__main__': unittest.main()


class EvidenceSQLTests(unittest.TestCase):
    def test_scope_excludes_other_exams_batches_and_users(self):
        import ast
        tree=ast.parse((ROOT/'routes/student.py').read_text(encoding='utf-8'))
        node=next(n for n in ast.walk(tree) if isinstance(n,ast.JoinedStr)
                  and any(isinstance(v,ast.Constant) and 'COUNT(DISTINCT ur.answer_index)' in str(v.value) for v in n.values))
        db=sqlite3.connect(':memory:');db.row_factory=sqlite3.Row
        self.addCleanup(db.close)
        db.executescript('CREATE TABLE user_responses(template_id INT,exam_id INT,batch_id INT,user_id INT,attempt_count INT,answer_index INT,is_correct INT); INSERT INTO user_responses VALUES(1,9,7,2,1,0,0),(1,10,7,2,1,0,1),(1,9,8,2,1,0,1),(1,9,7,3,1,0,1),(1,NULL,NULL,2,1,0,1);')
        code=compile(ast.Expression(node),'<evidence>','eval')
        sql=eval(code,dict(response_filter=' AND ur.exam_id = %s AND ur.batch_id = %s')).replace('%s','?')
        rows=[dict(r) for r in db.execute(sql,(2,9,7))]
        self.assertEqual(len(rows),1)
        self.assertEqual(rows[0]['correct_answers'],0)
        sql=eval(code,dict(response_filter=' AND ur.exam_id IS NULL')).replace('%s','?')
        rows=[dict(r) for r in db.execute(sql,(2,))]
        self.assertEqual(len(rows),1)
        self.assertEqual(rows[0]['correct_answers'],1)
