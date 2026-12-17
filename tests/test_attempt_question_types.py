import unittest
from services.knowledge_analysis import mark_attempt_question_types
class AttemptTypeTests(unittest.TestCase):
 def test_excludes_choices_keeps_numeric_and_does_not_expose_definitions(self):
  rows=[dict(total_attempts=3,generation_strategy=None),dict(total_attempts=1,generation_strategy='{"mode":"choice_v1"}'),dict(total_attempts=2,generation_strategy={'mode':'inverse_v1'}),dict(total_attempts=1,generation_strategy={'mode':'choice_v1'})]
  self.assertEqual(mark_attempt_question_types(rows),5)
  self.assertEqual([r['is_choice'] for r in rows],[False,True,False,True])
  self.assertTrue(all('generation_strategy' not in r for r in rows))
 def test_empty_and_choice_only(self):
  self.assertEqual(mark_attempt_question_types([]),0)
  self.assertEqual(mark_attempt_question_types([dict(total_attempts=1,generation_strategy={'mode':'choice_v1'})]),0)

 def test_personal_share_preserves_numeric_counts_and_numbering(self):
  from services.knowledge_analysis import build_numeric_attempt_share
  rows=[dict(template_name='选择题',is_choice=True,total_attempts=1),dict(template_name='计算题A',is_choice=False,total_attempts=3),dict(template_name='计算题B',is_choice=False,total_attempts=1),dict(is_choice=False,total_attempts=0)]
  result=build_numeric_attempt_share(rows)
  self.assertEqual([r['value'] for r in result],[3,1])
  self.assertTrue(result[0]['name'].startswith('第2题'))
  self.assertEqual(sum(r['value'] for r in result),4)
  self.assertEqual(build_numeric_attempt_share(rows[:1]),[])
