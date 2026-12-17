import unittest
from pathlib import Path
from jinja2 import Environment,FileSystemLoader,DictLoader,ChoiceLoader,StrictUndefined
from services.knowledge_analysis import build_knowledge_stats,build_knowledge_overview,build_student_report

ROOT=Path(__file__).parents[1]

class StudentReportTests(unittest.TestCase):
    def fixture(self):
        problems=[dict(template_id=i,template_name='sample'+str(i),answer_count=1,
            knowledge_point='电磁学 / 磁通量' if i<4 else '',display_number=i,paper_id=10,
            total_attempts=0,total_time_spent=0,correct_attempts=0,cumulative_time_to_correct=0,
            last_attempt_time=None) for i in range(1,6)]
        def attempt(tid,n,correct):
            return dict(template_id=tid,attempt_count=n,answer_rows=1,distinct_answers=1,
                        min_index=0,max_index=0,correct_answers=correct)
        overview=build_knowledge_overview(build_knowledge_stats(problems,[
            attempt(1,1,1),attempt(2,1,0),attempt(2,2,1),attempt(3,1,0),attempt(4,2,1)]))
        return problems,overview,build_student_report(problems,overview)

    def test_metrics_partition_and_first_attempt_scope(self):
        _,_,report=self.fixture()
        self.assertEqual(report['completed'],3)
        self.assertEqual(report['first_known'],3)
        self.assertEqual(report['first_correct'],1)
        self.assertEqual(report['outcomes'],dict(first=1,retry=1,unresolved=1,unattempted=1,uncertain=1))
        self.assertEqual(report['attempts'],5)
        self.assertEqual(sum(report['outcomes'].values()),report['total'])
        self.assertEqual(build_student_report([],dict(unclassified=[]))['first_rate'],None)

    def test_entire_report_renders_with_no_js_or_external_chart(self):
        problems,overview,report=self.fixture()
        env=Environment(loader=ChoiceLoader([DictLoader({'base.html':'{% block content %}{% endblock %}'}),
            FileSystemLoader(ROOT/'templates')]),undefined=StrictUndefined,autoescape=True)
        env.globals['url_for']=lambda endpoint,**kw: '/'+endpoint
        html=env.get_template('admin_student_details.html').render(student=dict(name='Test',username='1001',class_name='A',total_time=120),
            exam_scope=dict(exam_name='Exam',batch_name='Batch',exam_id=1,batch_id=1),
            selected_paper=None,selected_paper_id=10,self_view=False,student_report=report,
            knowledge_overview=overview,problem_stats=problems,error_type_stats=[],get_display_number=lambda *a:1)
        self.assertIn('首次答对率',html)
        self.assertIn('33.3%',html)
        self.assertIn('题目完成率',html)
        self.assertIn('逐题提交情况',html)
        self.assertIn('problem-record-5',html)
        self.assertNotIn('gsap',html)
        self.assertNotIn('data-animate',html)
        self.assertIn('统计说明',html)
        self.assertNotIn('综合等级',html)
