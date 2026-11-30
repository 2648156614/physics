"""One grading sheet per exam/batch, based on each student's saved assignment."""
from collections import defaultdict
import io
import json
import re

from openpyxl import Workbook
from openpyxl.styles import Alignment, Font, PatternFill
from services.exam_question_plan_service import plan_count

HEADERS = ['课程号', '班级', '学号', '姓名',
           '选择题答对数', '计算题答对数', '答对题数/应考题数',
           '正确率（已判分）', '计算题作答次数',
           '记录累计用时(秒)', '作弊标记', '作弊备注']


class ExportNotReady(ValueError):
    pass


def course_sort_key(row):
    def natural(value):
        return tuple((1, int(part)) if part.isdigit() else (0, part.casefold())
                     for part in re.split(r'(\d+)', str(value or '').strip()))
    return (natural(row.get('teacher_name')), natural(row.get('class_name')),
            natural(row.get('username')), int(row['id']))


def is_choice(strategy):
    try:
        value = json.loads(strategy) if isinstance(strategy, str) else strategy
    except (TypeError, ValueError):
        return False
    return isinstance(value, dict) and value.get('mode') == 'choice_v1'


def load_results(connect, exam, batch_id=None):
    conn = connect()
    cur = conn.cursor(dictionary=True)
    try:
        if batch_id is not None:
            cur.execute('SELECT id FROM exam_batches WHERE id=%s AND exam_id=%s', (batch_id, exam['id']))
            if not cur.fetchone():
                raise ValueError('批次不属于本场考试')
        scope = 's.exam_id=%s' + (' AND s.batch_id=%s' if batch_id is not None else '')
        params = [exam['id']] + ([batch_id] if batch_id is not None else [])
        # Include historical/inactive roster members so a removed student is not
        # silently omitted from the examination record.
        cur.execute(f'''SELECT u.id,u.username,u.name,u.class_name,u.teacher_name,
                    b.name AS batch_name,b.start_time AS batch_start,b.end_time AS batch_end,
                    COALESCE(f.flagged,FALSE) AS flagged,COALESCE(f.note,'') AS flag_note,
                    (gd.exam_id IS NOT NULL) AS graded
                FROM exam_batch_students s
                JOIN users u ON u.id=s.user_id
                JOIN exam_batches b ON b.id=s.batch_id AND b.exam_id=s.exam_id
                LEFT JOIN exam_student_flags f ON f.exam_id=s.exam_id AND f.user_id=s.user_id
                LEFT JOIN exam_grading_done gd ON gd.exam_id=s.exam_id AND gd.user_id=s.user_id
                WHERE {scope} AND u.username<>'admin' ''', params)
        students = sorted(cur.fetchall(), key=course_sort_key)
        cur.execute(f'''SELECT q.user_id,q.template_id,pt.answer_count,pt.generation_strategy
                FROM exam_user_questions q
                JOIN exam_batch_students s ON s.exam_id=q.exam_id AND s.user_id=q.user_id
                JOIN problem_templates pt ON pt.id=q.template_id
                WHERE {scope} AND (q.batch_id=s.batch_id OR q.batch_id IS NULL)''', params)
        assignments = defaultdict(dict)
        for item in cur.fetchall():
            assignments[item['user_id']][item['template_id']] = dict(
                expected=int(item.get('answer_count') or 1), choice=is_choice(item.get('generation_strategy')))
        pending = sum(1 for student in students if not student['graded'] and
                      any(q['choice'] for q in assignments[student['id']].values()))
        if pending:
            raise ExportNotReady(f'所选范围内还有{pending}名学生的选择题未完成判分，请完成判分后再导出')
        # Match the exam-detail page: accuracy counts graded answer rows,
        # including separate blanks, rather than distinct questions or attempts.
        cur.execute(f'''SELECT ur.user_id,COUNT(*) AS answer_rows,
                    SUM(CASE WHEN ur.is_correct THEN 1 ELSE 0 END) AS correct_rows
                FROM user_responses ur
                JOIN exam_batch_students s ON s.exam_id=ur.exam_id AND s.user_id=ur.user_id
                    AND s.batch_id=ur.batch_id
                WHERE {scope}
                GROUP BY ur.user_id''', params)
        accuracies = {row['user_id']: round(int(row['correct_rows'] or 0) / row['answer_rows'] * 100, 1)
                      for row in cur.fetchall()}
        configured_count = exam.get('question_count')
        if configured_count is None and exam.get('question_plan'):
            plan = json.loads(exam['question_plan']) if isinstance(exam['question_plan'], str) else exam['question_plan']
            configured_count = plan_count(plan)
        if configured_count is None:
            cur.execute('SELECT COUNT(*) AS n FROM exam_question_pool WHERE exam_id=%s', (exam['id'],))
            configured_count = int(cur.fetchone()['n'])
            if not configured_count:
                cur.execute("SELECT COUNT(*) AS n FROM problem_templates WHERE paper_id=%s AND COALESCE(status,'active')='active'", (exam['paper_id'],))
                configured_count = int(cur.fetchone()['n'])
        cur.execute(f'''SELECT ur.user_id,ur.template_id,ur.attempt_count,
                    COUNT(*) AS rows_n,COUNT(DISTINCT ur.answer_index) AS indices_n,
                    MIN(ur.answer_index) AS first_index,MAX(ur.answer_index) AS last_index,
                    SUM(CASE WHEN ur.is_correct THEN 1 ELSE 0 END) AS correct_n,
                    MAX(COALESCE(ur.time_taken,0)) AS time_taken,
                    MAX(CASE WHEN ur.user_answer=0 AND COALESCE(ur.problem_text,'')
                        LIKE '%data-choice-question=%' THEN 0 ELSE 1 END) AS answered
                FROM user_responses ur
                JOIN exam_batch_students s ON s.exam_id=ur.exam_id AND s.user_id=ur.user_id
                JOIN exam_user_questions q ON q.exam_id=ur.exam_id AND q.user_id=ur.user_id AND q.template_id=ur.template_id
                WHERE {scope} AND (ur.batch_id=s.batch_id OR ur.batch_id IS NULL)
                    AND (q.batch_id=s.batch_id OR q.batch_id IS NULL)
                GROUP BY ur.user_id,ur.template_id,ur.attempt_count''', params)
        stats = defaultdict(lambda: dict(answered=set(), correct=set(), attempts=defaultdict(int), seconds=0.0))
        for attempt in cur.fetchall():
            user, tid = attempt['user_id'], attempt['template_id']
            question = assignments[user].get(tid)
            if not question or not attempt['answered']:
                continue
            result = stats[user]
            result['answered'].add(tid)
            result['attempts'][tid] += 1
            result['seconds'] += max(0.0, float(attempt['time_taken'] or 0))
            if (attempt['correct_n'] == attempt['rows_n'] and
                    attempt['indices_n'] == question['expected'] and
                    attempt['first_index'] == 0 and attempt['last_index'] == question['expected'] - 1):
                result['correct'].add(tid)
        rows = []
        for student in students:
            user = student['id']
            questions, result = assignments[user], stats[user]
            choice_correct = sum(1 for tid in result['correct'] if questions[tid]['choice'])
            rows.append(dict(student=student,
                total=len(questions) if questions else int(configured_count),
                answered=len(result['answered']), choice_correct=choice_correct,
                numeric_correct=len(result['correct'])-choice_correct, correct=len(result['correct']),
                accuracy=accuracies.get(user),
                numeric_attempts=sum(n for tid, n in result['attempts'].items() if not questions[tid]['choice']),
                attempts=sum(result['attempts'].values()), most_attempts=max(result['attempts'].values(), default=0),
                seconds=round(result['seconds'], 1)))
        return rows
    finally:
        cur.close()
        conn.close()


def workbook_bytes(rows):
    wb = Workbook()
    ws = wb.active
    ws.title = '学生成绩汇总'
    ws.append(HEADERS)
    for result in rows:
        student = result['student']
        ws.append([student.get('teacher_name') or '', student.get('class_name') or '',
            student['username'], student.get('name') or '',
            result['choice_correct'], result['numeric_correct'], f"{result['correct']}/{result['total']}",
            result['accuracy'] / 100 if result['accuracy'] is not None else None, result['numeric_attempts'],
            result['seconds'], '是' if student['flagged'] else '否', student['flag_note']])
        for cell in ws[ws.max_row]:
            # Store identifiers and admin notes as literal text, never formulas.
            if isinstance(cell.value, str):
                cell.data_type = 's'
            cell.alignment = Alignment(vertical='center')
            if student['flagged']:
                cell.fill = PatternFill('solid', fgColor='FCE4D6')
                cell.font = Font(color='9C0006')
        ws.cell(ws.max_row, 7).number_format = '@'
        ws.cell(ws.max_row, 8).number_format = '0.0%'
    for cell in ws[1]:
        cell.fill = PatternFill('solid', fgColor='1F4E78')
        cell.font = Font(color='FFFFFF', bold=True)
        cell.alignment = Alignment(horizontal='center', vertical='center')
    widths = {'A': 12, 'B': 18, 'C': 20, 'D': 14, 'E': 17, 'F': 17,
              'G': 22, 'H': 22, 'I': 20, 'J': 23, 'K': 12, 'L': 48}
    for col, width in widths.items():
        ws.column_dimensions[col].width = width
    ws.freeze_panes = 'D2'
    ws.auto_filter.ref = ws.dimensions
    output = io.BytesIO()
    wb.save(output)
    return output.getvalue()
