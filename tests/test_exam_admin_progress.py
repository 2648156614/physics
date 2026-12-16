"""Saved choices, numeric zero and blank auto-grading retain their answer semantics."""
import unittest

class AdminProgressTests(unittest.TestCase):
    def test_saved_choices_and_incorrect_numeric_answers_count_as_answered(self):
        from test_exam_student_search import ExamStudentSearchTests
        fixture=ExamStudentSearchTests();fixture.setUp();self.addCleanup(fixture.doCleanups)
        db=fixture.db
        db.execute('DELETE FROM user_responses WHERE exam_id=9 AND user_id=1')
        # A wrong numeric zero is an actual answer; an auto-filled blank choice is not.
        fixture.data.add(1,101,1,0,False,5,answer=0)
        fixture.data.add(1,201,1,0,False,0,answer=0,text='<span data-choice-question="single_choice"></span>')
        context=fixture.search('batch_id=7&student_id=1001')
        row=context['students'][0]
        self.assertEqual(row['answered_count'],1)
        self.assertEqual(row['completed_count'],0)
        db.execute("INSERT INTO exam_choice_drafts VALUES(9,1,201,'[1]',5)")
        row=fixture.search('batch_id=7&student_id=1001')['students'][0]
        self.assertEqual(row['answered_count'],2)
        self.assertTrue(row['has_choices'])
