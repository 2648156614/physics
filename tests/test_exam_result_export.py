"""Exam/batch exports and manual flags against an isolated transactional database."""
import io
import json
import sqlite3
import unittest
from unittest.mock import Mock

from openpyxl import load_workbook

from services.exam_result_export_service import HEADERS, ExportNotReady, load_results, workbook_bytes
from services.exam_student_flag_service import set_flag
import test_exam_arrangement_routes as arrangements


class ExamResultExportTests(unittest.TestCase):
    def setUp(self):
        self.fixture = arrangements.ArrangementRouteTests()
        self.fixture.setUp()
        self.db = self.fixture.db
        self.connect = lambda: arrangements.Connection(self.db)
        self.db.executescript('''
            ALTER TABLE user_responses ADD COLUMN template_id INT;
            ALTER TABLE user_responses ADD COLUMN attempt_count INT;
            ALTER TABLE user_responses ADD COLUMN answer_index INT;
            ALTER TABLE user_responses ADD COLUMN is_correct INT;
            ALTER TABLE user_responses ADD COLUMN time_taken REAL;
            ALTER TABLE user_responses ADD COLUMN user_answer REAL;
            ALTER TABLE user_responses ADD COLUMN problem_text TEXT;
            CREATE TABLE problem_templates(id INT PRIMARY KEY,paper_id INT,answer_count INT,generation_strategy TEXT,status TEXT);
            CREATE TABLE exam_question_pool(exam_id INT,template_id INT);
            CREATE TABLE exam_grading_done(exam_id INT,user_id INT);
            CREATE TABLE exam_student_flags(exam_id INT,user_id INT,flagged INT,note TEXT,
                updated_by INT,updated_at TEXT DEFAULT CURRENT_TIMESTAMP,PRIMARY KEY(exam_id,user_id));
            DELETE FROM user_responses;
            DELETE FROM exam_user_questions;
            INSERT INTO exam_batch_students VALUES(9,8,2,1),(9,7,3,1);
            UPDATE users SET teacher_name='B01' WHERE id=1;
            UPDATE users SET teacher_name='A10' WHERE id=2;
            UPDATE users SET teacher_name='A02' WHERE id=3;
            UPDATE exam_batches SET start_time='2026-11-29 08:30',end_time='2026-11-29 09:10' WHERE id=7;
            UPDATE exam_batches SET start_time='2026-11-29 09:30',end_time='2026-11-29 10:10' WHERE id=8;
            UPDATE exams SET question_count=3 WHERE id=9;
            INSERT INTO problem_templates VALUES(101,10,2,NULL,'active'),(102,20,1,NULL,'active');
            INSERT INTO exam_grading_done VALUES(9,1),(9,2);
            INSERT INTO users VALUES(99,'admin','administrator','','','');
        ''')
        self.db.execute('INSERT INTO problem_templates VALUES(201,20,1,?,?)',
                        (json.dumps(dict(mode='choice_v1')), 'active'))
        for user, batch in ((1, 7), (2, 8)):
            for tid in (101, 102, 201):
                self.db.execute('INSERT INTO exam_user_questions VALUES(9,?,?,?)', (batch, user, tid))
        for tid in range(30):
            self.db.execute('INSERT INTO exam_question_pool VALUES(9,?)', (tid + 1000,))
        self.add(1, 101, 1, 0, True, 5)
        self.add(1, 101, 1, 1, False, 5)
        self.add(1, 101, 2, 0, True, 7)
        self.add(1, 101, 2, 1, True, 7)
        self.add(1, 102, 1, 0, False, 4)
        self.add(1, 201, 1, 0, True, 3)
        self.add(2, 101, 1, 0, True, 5)  # Incomplete multi-blank attempt must not count as correct.
        self.add(2, 102, 1, 0, True, 2)
        self.add(2, 102, 2, 0, True, 3)  # Same question counts only once.
        self.add(2, 201, 1, 0, False, 0, answer=0, text='<div data-choice-question="1"></div>')
        self.add(1, 102, 8, 0, True, 20, exam=99)  # Other exam excluded.
        self.add(1, 999, 1, 0, True, 20)  # Unassigned question excluded.
        self.add(1, 102, 9, 0, True, 20, batch=8)  # Other batch excluded.
        self.db.commit()
        with self.fixture.client.session_transaction() as state:
            state.update(user_id=99, exam_flag_csrf='test-csrf')

    def tearDown(self):
        self.fixture.tearDown()

    def add(self, user, tid, attempt, index, correct, seconds, exam=9, batch=None, answer=1, text='question'):
        batch = batch if batch is not None else (7 if user == 1 else 8)
        self.db.execute('''INSERT INTO user_responses
            (exam_id,batch_id,user_id,template_id,attempt_count,answer_index,is_correct,time_taken,user_answer,problem_text)
            VALUES(?,?,?,?,?,?,?,?,?,?)''', (exam,batch,user,tid,attempt,index,int(correct),seconds,answer,text))

    def results(self, batch=None):
        return load_results(self.connect, self.fixture.exam(), batch)

    def test_all_batches_sorted_by_course_actual_counts_and_batch_times(self):
        rows = self.results()
        self.assertEqual([r['student']['teacher_name'] for r in rows], ['A02', 'A10', 'B01'])
        by_user = {r['student']['id']: r for r in rows}
        self.assertEqual([r['total'] for r in rows], [3, 3, 3])  # Not the 30-template pool.
        self.assertEqual((by_user[1]['correct'],by_user[1]['choice_correct'],by_user[1]['numeric_correct']), (2,1,1))
        self.assertEqual((by_user[1]['answered'],by_user[1]['attempts'],by_user[1]['most_attempts']), (3,4,2))
        self.assertEqual(by_user[1]['seconds'], 19)
        self.assertEqual((by_user[2]['correct'],by_user[2]['answered']), (1,2))
        self.assertEqual(by_user[3]['correct'], 0)
        self.assertNotEqual(by_user[1]['student']['batch_start'],by_user[2]['student']['batch_start'])

    def test_batch_scope_and_invalid_cross_exam_batch(self):
        self.assertEqual({r['student']['id'] for r in self.results(7)}, {1,3})
        self.assertEqual({r['student']['id'] for r in self.results(8)}, {2})
        with self.assertRaisesRegex(ValueError, '批次不属于'):
            self.results(999)

    def test_accuracy_matches_admin_rows_and_numeric_attempts_count_submissions(self):
        results = self.results()
        by_user = {row['student']['id']: row for row in results}
        # Two submissions to a two-blank calculation count twice, plus one
        # submission to another calculation. Choice grading is excluded.
        self.assertEqual(by_user[1]['numeric_attempts'], 3)
        self.assertEqual(by_user[2]['numeric_attempts'], 3)
        self.assertEqual(by_user[3]['numeric_attempts'], 0)
        self.assertIsNone(by_user[3]['accuracy'])
        for user in (1, 2):
            count, correct = self.db.execute('''SELECT COUNT(*),SUM(is_correct)
                FROM user_responses WHERE exam_id=9 AND batch_id=? AND user_id=?''',
                (7 if user == 1 else 8, user)).fetchone()
            self.assertEqual(by_user[user]['accuracy'], round(correct / count * 100, 1))
        ws = load_workbook(io.BytesIO(workbook_bytes(results))).active
        rows = {row[2].value: row for row in ws.iter_rows(min_row=2)}
        self.assertAlmostEqual(rows['1001'][7].value, by_user[1]['accuracy'] / 100)
        self.assertEqual(rows['1001'][7].number_format, '0.0%')
        self.assertEqual(rows['1001'][8].value, 3)
        self.assertIsNone(rows['1003'][7].value)
        self.assertEqual(rows['1003'][8].value, 0)
        self.assertEqual(self.results(8)[0]['accuracy'], by_user[2]['accuracy'])

    def test_pending_grading_blocks_only_affected_export_scope(self):
        self.db.execute('DELETE FROM exam_grading_done WHERE user_id=2')
        self.db.commit()
        with self.assertRaises(ExportNotReady):
            self.results()
        with self.assertRaises(ExportNotReady):
            self.results(8)
        self.assertEqual(len(self.results(7)), 2)

    def test_unentered_students_use_plan_count_not_pool_size(self):
        exam = dict(self.fixture.exam(), question_count=None,
                    question_plan=json.dumps([dict(mandatory_ids=[101], random_count=9)]))
        rows = load_results(self.connect, exam, 7)
        self.assertEqual(next(r['total'] for r in rows if r['student']['id']==3), 10)
        # Already assigned students always keep their own real question count.
        self.assertEqual(next(r['total'] for r in rows if r['student']['id']==1), 3)

    def test_export_is_one_sheet_red_flagged_rows_and_literal_notes(self):
        set_flag(self.connect,9,1,True,'=1+1',99,7)
        self.db.execute("INSERT INTO exam_student_flags VALUES(99,2,1,'another exam',99,CURRENT_TIMESTAMP)")
        self.db.commit()
        wb = load_workbook(io.BytesIO(workbook_bytes(self.results())))
        self.assertEqual(wb.sheetnames, ['学生成绩汇总'])
        ws = wb.active
        self.assertEqual([c.value for c in ws[1]], HEADERS)
        self.assertNotIn('考试状态', HEADERS)
        rows = {row[2].value: row for row in ws.iter_rows(min_row=2)}
        flagged = rows['1001']
        self.assertEqual(flagged[6].value, '2/3')  # Flagging must not zero the score.
        self.assertEqual(flagged[6].data_type, 's')
        self.assertEqual(flagged[6].number_format, '@')
        self.assertEqual(flagged[10].value, '是')
        self.assertTrue(all(c.fill.fgColor.rgb.endswith('FCE4D6') for c in flagged))
        self.assertEqual(flagged[11].data_type, 's')
        self.assertEqual(rows['1002'][10].value, '否')
        self.assertEqual(ws.max_column, 12)
        for removed in ('批次名称', '批次开始时间', '批次截止时间', '应考题数', '已答题数',
                        '记录提交次数', '单题最多尝试次数'):
            self.assertNotIn(removed, HEADERS)
        self.assertEqual(rows['1003'][6].value, '0/3')
        self.assertNotEqual(rows['1002'][0].fill.fgColor.rgb, flagged[0].fill.fgColor.rgb)

    def test_cancel_flag_preserves_notes_answers_and_other_exam_flags(self):
        before = list(self.db.execute('SELECT * FROM user_responses'))
        set_flag(self.connect,9,1,True,'现场拍题',99,7)
        set_flag(self.connect,9,1,False,'',99,7)
        flag = dict(self.db.execute('SELECT * FROM exam_student_flags WHERE exam_id=9 AND user_id=1').fetchone())
        self.assertEqual((flag['flagged'],flag['note'],flag['updated_by']), (0,'现场拍题',99))
        self.assertEqual(list(self.db.execute('SELECT * FROM user_responses')),before)
        self.assertEqual(next(r['correct'] for r in self.results() if r['student']['id']==1), 2)

    def test_flags_require_member_current_batch_and_bounded_note(self):
        for user,batch,note in ((404,7,'test'), (1,8,'test'), (1,7,'a'*1001)):
            with self.assertRaises(ValueError):
                set_flag(self.connect,9,user,True,note,99,batch)
        self.assertEqual(self.db.execute('SELECT COUNT(*) FROM exam_student_flags').fetchone()[0],0)

    def test_blank_flag_note_is_optional_and_export_still_marks_red(self):
        before = list(self.db.execute('SELECT * FROM user_responses'))
        response = self.fixture.client.post('/admin/exams/9/students/1/flag', data=dict(
            flagged='1', note='  ', batch_id='7', csrf_token='test-csrf'))
        self.assertEqual(response.status_code, 302)
        flag = self.db.execute('SELECT flagged,note FROM exam_student_flags WHERE exam_id=9 AND user_id=1').fetchone()
        self.assertEqual(tuple(flag), (1, ''))
        self.assertEqual(list(self.db.execute('SELECT * FROM user_responses')), before)
        ws = load_workbook(io.BytesIO(workbook_bytes(self.results()))).active
        row = next(row for row in ws.iter_rows(min_row=2) if row[2].value == '1001')
        self.assertEqual(row[6].value, '2/3')
        self.assertEqual(row[10].value, '是')
        self.assertIn(row[11].value, (None, ''))
        self.assertTrue(all(cell.fill.fgColor.rgb.endswith('FCE4D6') for cell in row))
        set_flag(self.connect, 9, 1, True, 'old explanation', 99, 7)
        set_flag(self.connect, 9, 1, True, '', 99, 7)
        self.assertEqual(self.db.execute('SELECT note FROM exam_student_flags WHERE exam_id=9 AND user_id=1').fetchone()[0], '')

    def test_export_route_and_manual_flag_authorization(self):
        client = self.fixture.client
        response = client.get('/admin/export/all-student-analytics?exam_id=9&batch_id=8')
        self.assertEqual(response.status_code,200)
        self.assertEqual(load_workbook(io.BytesIO(response.data)).active.max_row,2)
        self.assertEqual(client.get('/admin/export/all-student-analytics?exam_id=9&batch_id=abc').status_code,302)
        path='/admin/exams/9/students/1/flag'
        self.assertEqual(client.post(path,data=dict(flagged='1',note='test',batch_id='7')).status_code,400)
        response=client.post(path,data=dict(flagged='1',note='现场拍题',batch_id='7',csrf_token='test-csrf'))
        self.assertEqual(response.status_code,302)
        self.assertEqual(self.db.execute('SELECT flagged FROM exam_student_flags WHERE exam_id=9 AND user_id=1').fetchone()[0],1)
        with client.session_transaction() as state:
            state['username']='student'
        self.assertEqual(client.post(path,data=dict(csrf_token='test-csrf')).status_code,403)
        self.assertEqual(client.get('/admin/export/all-student-analytics?exam_id=9').status_code,302)


if __name__ == '__main__':
    unittest.main()
