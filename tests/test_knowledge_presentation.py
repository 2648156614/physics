"""Check observed outcomes, sample size and teacher-only classification links separately."""
import unittest
from pathlib import Path
from jinja2 import Environment, FileSystemLoader, StrictUndefined
from services.knowledge_analysis import build_knowledge_stats, build_knowledge_overview

ROOT=Path(__file__).parents[1]

class KnowledgePresentationTests(unittest.TestCase):
    def problem(self, tid, label='静电场 / 电势与电势叠加'):
        return dict(template_id=tid,template_name='题目'+str(tid),knowledge_point=label,
                    answer_count=1,paper_id=10,display_number=tid)

    def attempt(self, tid, number=1, correct=True):
        return dict(template_id=tid,attempt_count=number,answer_rows=1,distinct_answers=1,
                    min_index=0,max_index=0,correct_answers=int(correct))

    def overview(self, problems, attempts):
        return build_knowledge_overview(build_knowledge_stats(problems,attempts))

    def render(self, overview, student=False):
        env=Environment(loader=FileSystemLoader(ROOT/'templates'),autoescape=True,undefined=StrictUndefined)
        env.globals['url_for']=lambda endpoint,**kw: '/classification?paper_id='+str(kw['paper_id'])
        return env.get_template('_knowledge_overview.html').render(
            knowledge_overview=overview,self_view=student,selected_paper_id=10)

    def test_single_retry_success_not_shown_as_zero_percent(self):
        overview=self.overview([self.problem(1)],[self.attempt(1,correct=False),self.attempt(1,2)])
        html=self.render(overview)
        self.assertIn('首次答错，第 2 次答对',html)
        self.assertIn('1/1 题已答对',html)
        self.assertIn('仅 1 道题',html)
        self.assertNotIn('0.0%',html)
        self.assertIn('重试后答对',html)
        self.assertNotIn('第三屏',html)

    def test_unknown_aggregates_have_no_percentage_and_unfinished_first(self):
        overview=self.overview([self.problem(i,'综合分析') for i in (1,2,3)],
            [self.attempt(1),self.attempt(2,correct=False)])
        self.assertEqual([p['template_id'] for p in overview['unclassified']],[2,1,3])
        self.assertEqual(overview['unknown_unfinished'],1)
        self.assertEqual(overview['unknown_unattempted'],1)
        html=self.render(overview)
        import re
        self.assertNotIn('%',re.sub(r'<style>.*?</style>', '', html, flags=re.S))
        self.assertIn('补充分类',html)
        self.assertIn('#template-2',html)
        self.assertIn('#problem-record-2',html)
        self.assertLess(html.index('#problem-record-2'),html.index('#problem-record-1'))
        html=self.render(overview,student=True)
        self.assertIn('其他未归类题目',html)
        self.assertNotIn('补充分类',html)
        self.assertNotIn('/classification?',html)
        self.assertNotIn('待分类题目',html)

    def test_multi_question_proportion_and_priority(self):
        problems=[self.problem(i) for i in (1,2,3)] + [self.problem(4,'恒定磁场 / 磁通量')]
        overview=self.overview(problems,[self.attempt(1),self.attempt(2),self.attempt(3,correct=False),self.attempt(4)])
        self.assertEqual(overview['classified'][0]['label'],'静电场 / 电势与电势叠加')
        html=self.render(overview)
        self.assertIn('首次答对 2/3 题（66.7%）',html)
        self.assertIn('尝试未通过 1 题',html)
        self.assertIn('优先复盘',html)
        self.assertEqual(html.count('data-label="完成情况"'),2)

    def test_missing_first_not_invented_and_unattempted_not_failed(self):
        overview=self.overview([self.problem(1),self.problem(2,'恒定磁场 / 磁通量')],[self.attempt(1,2)])
        html=self.render(overview)
        self.assertIn('首次记录不足，后续已答对',html)
        self.assertIn('未作答 1 题',html)
        self.assertNotIn('首次答错',html)
        self.assertNotIn('尝试未通过 1 题',html)

    def test_empty_state_and_escaping(self):
        self.assertIn('暂无可分析的题目',self.render(self.overview([],[])))
        p=self.problem(1,'综合分析');p['template_name']='<script>alert(1)</script>'
        html=self.render(self.overview([p],[]))
        self.assertNotIn('<script>',html)
        self.assertIn('&lt;script&gt;',html)
        self.assertIn('@media(max-width:767px)',html)
        self.assertIn('<summary>统计说明</summary>',html)
