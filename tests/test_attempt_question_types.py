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
