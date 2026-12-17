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
    return _load_results(connect, exam, batch_id)


def _load_results(connect, exam, batch_id=None, analysis=False):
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
        extra_student = ",s.is_active,s.batch_id,(COALESCE(cs.submitted,FALSE) OR sec.exit_confirmed_at IS NOT NULL) AS submitted" if analysis else ""
        extra_joins = "LEFT JOIN exam_choice_sessions cs ON cs.exam_id=s.exam_id AND cs.user_id=s.user_id LEFT JOIN exam_secure_sessions sec ON sec.exam_id=s.exam_id AND sec.user_id=s.user_id" if analysis else ""
        extra_question = ",pt.template_name,pt.knowledge_point" if analysis else ""
        extra_time = ",MIN(ur.response_time) AS first_time,MAX(ur.response_time) AS last_time" if analysis else ""
        cur.execute(f'''SELECT u.id,u.username,u.name,u.class_name,u.teacher_name,
                    b.name AS batch_name,b.start_time AS batch_start,b.end_time AS batch_end,
                    COALESCE(f.flagged,FALSE) AS flagged,COALESCE(f.note,'') AS flag_note,
                    (gd.exam_id IS NOT NULL) AS graded {extra_student}
                FROM exam_batch_students s
                JOIN users u ON u.id=s.user_id
                JOIN exam_batches b ON b.id=s.batch_id AND b.exam_id=s.exam_id
                LEFT JOIN exam_student_flags f ON f.exam_id=s.exam_id AND f.user_id=s.user_id
                LEFT JOIN exam_grading_done gd ON gd.exam_id=s.exam_id AND gd.user_id=s.user_id
                {extra_joins}
                WHERE {scope} AND u.username<>'admin' ''', params)
        students = sorted(cur.fetchall(), key=course_sort_key)
        cur.execute(f'''SELECT q.user_id,q.template_id,pt.answer_count,pt.generation_strategy {extra_question}
                FROM exam_user_questions q
                JOIN exam_batch_students s ON s.exam_id=q.exam_id AND s.user_id=q.user_id
                JOIN problem_templates pt ON pt.id=q.template_id
                WHERE {scope} AND (q.batch_id=s.batch_id OR q.batch_id IS NULL)''', params)
        assignments = defaultdict(dict)
        for item in cur.fetchall():
            assignments[item['user_id']][item['template_id']] = dict(
                expected=int(item.get('answer_count') or 1), choice=is_choice(item.get('generation_strategy')),
                name=item.get('template_name') or str(item['template_id']), label=item.get('knowledge_point') or '',
                attempts=[], first_time=None, last_time=None)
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
                        LIKE '%data-choice-question=%' THEN 0 ELSE 1 END) AS answered {extra_time}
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
            if analysis:
                question['attempts'].append(dict(attempt))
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
        if analysis:
            return assemble_analysis(rows, assignments)
        return rows
    finally:
        cur.close()
        conn.close()


def workbook_bytes(rows):
    wb = Workbook()
    ws = wb.active
    ws.title = '学生成绩汇总'
    ws.append(HEADERS)
    for row_index, result in enumerate(rows, 2):
        student = result['student']
        ws.append([student.get('teacher_name') or '', student.get('class_name') or '',
            student['username'], student.get('name') or '',
            result['choice_correct'], result['numeric_correct'], f"{result['correct']}/{result['total']}",
            result['accuracy'] / 100 if result['accuracy'] is not None else None, result['numeric_attempts'],
            result['seconds'], '是' if student['flagged'] else '否', student['flag_note']])
        for cell in next(ws.iter_rows(min_row=row_index, max_row=row_index, min_col=1, max_col=len(HEADERS))):
            # Store identifiers and admin notes as literal text, never formulas.
            if isinstance(cell.value, str):
                cell.data_type = 's'
            cell.alignment = Alignment(vertical='center')
            if student['flagged']:
                cell.fill = PatternFill('solid', fgColor='FCE4D6')
                cell.font = Font(color='9C0006')
        ws.cell(row_index, 7).number_format = '@'
        ws.cell(row_index, 8).number_format = '0.0%'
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


def load_analysis(connect, exam, batch_id=None):
    """Four-sheet analytics; old single-sheet callers keep their existing API."""
    return _load_results(connect, exam, batch_id, analysis=True)


def assemble_analysis(rows, assignments):
    from datetime import datetime
    from services.knowledge_analysis import normalize_label
    from services.exam_batch_service import classify_exam_student_status, EXAM_STUDENT_STATUS_LABELS
    questions = {}
    groups = {}
    alerts = []
    now = datetime.now()
    def full(a, expected):
        return (a['rows_n']==expected and a['indices_n']==expected and a['first_index']==0
                and a['last_index']==expected-1)
    for row in rows:
        student=row['student'];user=student['id'];personal=assignments[user]
        row.update(numeric_first_correct=0,numeric_seconds=0,numeric_most_attempts=0,first_time=None,last_time=None,chapters={})
        unresolved=[]
        for tid,q in personal.items():
            try: chapter,point=normalize_label(q['label']).split(' / ',1)
            except ValueError: chapter,point='待分类','待分类'
            attempts=sorted(q['attempts'],key=lambda a:a['attempt_count'])
            first=next((a for a in attempts if a['attempt_count']==1),None)
            known=first is not None and full(first,q['expected'])
            first_ok=bool(known and first['correct_n']==q['expected'])
            solved=next((i for i,a in enumerate(attempts,1) if full(a,q['expected']) and a['correct_n']==q['expected']),None)
            seconds=sum(max(0,float(a['time_taken'] or 0)) for a in attempts)
            if not q['choice']:
                row['numeric_first_correct']+=int(first_ok)
                row['numeric_seconds']+=seconds
                row['numeric_most_attempts']=max(row['numeric_most_attempts'],len(attempts))
            for a in attempts:
                t=a.get('first_time')
                if t is not None and (row['first_time'] is None or t<row['first_time']): row['first_time']=t
                t=a.get('last_time')
                if t is not None and (row['last_time'] is None or t>row['last_time']): row['last_time']=t
            # Preserve the old first 12 columns; new analytics use strict completeness.
            ps=row['chapters'].setdefault(chapter,dict(total=0,correct=0,unresolved=0))
            ps['total']+=1;ps['correct']+=int(bool(solved));ps['unresolved']+=int(bool(attempts) and not solved)
            if attempts and not solved: unresolved.append(chapter+' / '+point)
            item=questions.setdefault(tid,dict(id=tid,name=q['name'],chapter=chapter,point=point,
                choice=q['choice'],allocated=0,attempted=0,known=0,first=0,correct=0,unresolved=0,
                unknown_first=0,attempts=0,seconds=0,rounds=[]))
            item['allocated']+=1;item['attempted']+=int(bool(attempts));item['known']+=int(known)
            item['first']+=int(first_ok);item['correct']+=int(bool(solved))
            item['unresolved']+=int(bool(attempts) and not solved)
            item['unknown_first']+=int(bool(attempts) and not known)
            item['attempts']+=len(attempts);item['seconds']+=seconds
            if solved: item['rounds'].append(solved)
        for field in ('batch_start','batch_end'):
            if isinstance(student.get(field),str): student[field]=datetime.fromisoformat(student[field])
        status=classify_exam_student_status(entered=bool(personal),completed_count=row['correct'],
            total_problems=row['total'],start_time=student['batch_start'],end_time=student['batch_end'],
            now=now,submitted=bool(student.get('submitted')),grading_pending=not bool(student['graded']) and any(q['choice'] for q in personal.values()))
        row['exam_status']=EXAM_STUDENT_STATUS_LABELS[status] if student.get('is_active',True) else EXAM_STUDENT_STATUS_LABELS['removed']
        row['unresolved_points']='；'.join(sorted(set(unresolved)))
        key=(student['batch_name'],student.get('teacher_name') or '',student.get('class_name') or '',student['batch_id'])
        group=groups.setdefault(key,dict(key=key,students=0,removed=0,chapters={}))
        group['students']+=1;group['removed']+=int(not student.get('is_active',True))
        for chapter,counts in row['chapters'].items():
            dest=group['chapters'].setdefault(chapter,dict(total=0,correct=0))
            dest['total']+=counts['total'];dest['correct']+=counts['correct']
        if student['flagged']:
            alerts.append(dict(row=row,kind='教师作弊标记',reason=student['flag_note']))
        if unresolved and student.get('is_active',True):
            reason='存在已尝试但尚未完整答对的题目'
            if row['numeric_attempts'] and not row['numeric_correct']: reason+='；计算题有提交但答对数为0'
            alerts.append(dict(row=row,kind='重点复盘',reason=reason))
    def natural(value):
        return tuple((1,int(p)) if p.isdigit() else (0,p.casefold()) for p in re.split(r'(\d+)',str(value)))
    return dict(students=rows,questions=sorted(questions.values(),key=lambda q:(q['choice'], q['first']/q['known'] if q['known'] else -1,q['id'])),
        groups=sorted(groups.values(),key=lambda g:tuple(natural(v) for v in (g['key'][1],g['key'][2],g['key'][0]))),alerts=alerts)


def analysis_workbook_bytes(bundle):
    from openpyxl import load_workbook
    from openpyxl.utils import get_column_letter
    wb=load_workbook(io.BytesIO(workbook_bytes(bundle['students'])))
    ws=wb.active
    extra=['所属批次','考试状态','计算题首次答对数','计算题记录用时(秒)','首条有效答题记录时间','末条有效答题记录时间','未通过知识点']
    for col,title in enumerate(extra,13): ws.cell(1,col,title)
    for index,row in enumerate(bundle['students'],2):
        values=[row['student']['batch_name'],row['exam_status'],row['numeric_first_correct'],round(row['numeric_seconds'],1),row['first_time'],row['last_time'],row['unresolved_points']]
        for col,value in enumerate(values,13): ws.cell(index,col,value)
    ws=wb.create_sheet('题目与知识点统计')
    ws.append(['题目ID/版本','题目名称','题型','章节','知识点','分配人数','已作答人数','未作答人数','首答可确认人数','首答记录不足人数(已作答)','首次答对人数','首次答对率(可确认)','最终答对人数','最终答对比例(分配)','尝试未通过人数','计算题平均提交次数(已作答)','计算题答对前平均次数(已答对)','记录用时总和(秒)','平均累计记录用时(已作答/秒)'])
    for q in bundle['questions']:
        ws.append([q['id'],q['name'],'选择题' if q['choice'] else '计算题',q['chapter'],q['point'],q['allocated'],q['attempted'],q['allocated']-q['attempted'],q['known'],q['unknown_first'],q['first'],q['first']/q['known'] if q['known'] else None,q['correct'],q['correct']/q['allocated'],q['unresolved'],q['attempts']/q['attempted'] if not q['choice'] and q['attempted'] else None,sum(q['rounds'])/len(q['rounds']) if not q['choice'] and q['rounds'] else None,round(q['seconds'],1),round(q['seconds']/q['attempted'],1) if q['attempted'] else None])
        ws.cell(ws.max_row,12).number_format='0.0%';ws.cell(ws.max_row,14).number_format='0.0%'
    ws=wb.create_sheet('课程与班级章节表现')
    chapters=sorted({c for g in bundle['groups'] for c in g['chapters']})
    ws.append(['课程号','班级','所属批次','名单人数(含历史)','已移出人数']+[f'{c}·{suffix}' for c in chapters for suffix in ['分配题数','答对题数','答对比例']])
    for g in bundle['groups']:
        values=[g['key'][1],g['key'][2],g['key'][0],g['students'],g['removed']]
        for c in chapters:
            v=g['chapters'].get(c,dict(total=0,correct=0));values.extend([v['total'],v['correct'],v['correct']/v['total'] if v['total'] else None])
        ws.append(values)
        for col in range(8,len(values)+1,3): ws.cell(ws.max_row,col).number_format='0.0%'
    ws=wb.create_sheet('标记与重点复盘名单')
    ws.append(['类别','课程号','班级','学号','姓名','所属批次','数据依据/教师备注','未通过知识点','计算题提交次数','单题最多计算题提交次数'])
    for a in bundle['alerts']:
        r=a['row'];s=r['student']
        # Frequency is displayed as data only, never used to infer misconduct.
        ws.append([a['kind'],s.get('teacher_name'),s.get('class_name'),s['username'],s.get('name'),s['batch_name'],a['reason'],r['unresolved_points'],r['numeric_attempts'],r.get('numeric_most_attempts',0)])
    for ws in wb:
        ws.freeze_panes='E2' if ws==wb.worksheets[0] else 'A2'
        ws.auto_filter.ref=ws.dimensions
        for cell in ws[1]:
            cell.fill=PatternFill('solid',fgColor='1F4E78');cell.font=Font(color='FFFFFF',bold=True)
        for column in ws.columns:
            ws.column_dimensions[get_column_letter(column[0].column)].width=min(48,max(16,len(str(column[0].value))*2+2))
            for cell in column:
                if isinstance(cell.value,str): cell.data_type='s'
                from datetime import datetime
                if isinstance(cell.value,datetime): cell.number_format='yyyy-mm-dd hh:mm:ss'
    output=io.BytesIO();wb.save(output);return output.getvalue()
