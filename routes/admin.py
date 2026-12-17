from services.exam_auto_submit_service import notify_schedule_changed
from flask import Blueprint, g, Response
from services import exam_student_flag_service, exam_result_export_service
from services.exam_question_plan_service import describe_plan, normalize_plan, plan_count, public_plan
from services.choice_question_service import selection_labels


import io
from flask import current_app
from itsdangerous import URLSafeTimedSerializer, BadSignature
import hashlib
import json
import uuid
import secrets
import hmac
from datetime import datetime

from openpyxl import Workbook
from openpyxl import load_workbook
import re
from openpyxl.styles import Alignment, Font, PatternFill
from openpyxl.utils import get_column_letter

from services.exam_batch_service import (
    EXAM_TYPES,
    EXAM_STUDENT_STATUS_LABELS,
    classify_exam_student_status,
    schedule_restricts_access,
)
from services.exam_paper_service import ensure_exam_paper_enabled
from services.seb_exam_service import normalize_config_key, parse_checkbox, rotate_config_keys, previous_config_keys


EXAM_SCHEDULE_LABELS = {'unscheduled': '待安排', 'upcoming': '未开始', 'open': '进行中',
                        'ended': '已结束', 'archived': '已归档'}


def exam_schedule_status(exam, batches, now):
    if exam['status'] == 'archived':
        return 'archived'
    active = [batch for batch in batches if batch['status'] == 'active']
    if not active:
        return 'unscheduled'
    if any((not batch['start_time'] or batch['start_time'] <= now)
           and (not batch['end_time'] or now < batch['end_time']) for batch in active):
        return 'open'
    if any(batch['start_time'] and now < batch['start_time'] for batch in active):
        return 'upcoming'
    return 'ended'


def create_admin_blueprint(deps):
    globals().update(deps)
    bp = Blueprint('admin', __name__)

    @bp.route('/admin/exams/question-options')
    @login_required
    def exam_question_options():
        if session.get('username') != 'admin':
            return jsonify(success=False, message='权限不足'), 403
        exam_id = request.args.get('exam_id', type=int)
        conn = get_db_connection()
        cursor = conn.cursor(dictionary=True)
        try:
            cursor.execute("SELECT id, name, is_enabled FROM exam_papers ORDER BY id")
            papers = cursor.fetchall()
            cursor.execute("SELECT id, paper_id, template_name FROM problem_templates WHERE COALESCE(status, 'active') = 'active' ORDER BY paper_id, id")
            questions = cursor.fetchall()
            selected, locked, has_plan = None, False, False
            if exam_id:
                cursor.execute('SELECT * FROM exams WHERE id = %s', (exam_id,))
                exam = cursor.fetchone()
                if not exam:
                    return jsonify(success=False, message='考试不存在'), 404
                cursor.execute('SELECT (EXISTS(SELECT 1 FROM exam_user_questions WHERE exam_id = %s) OR EXISTS(SELECT 1 FROM user_responses WHERE exam_id = %s)) AS started', (exam_id, exam_id))
                locked = bool((cursor.fetchone() or {}).get('started'))
                has_plan = bool(exam.get('question_plan'))
                selected = public_plan(exam.get('question_plan')) if exam.get('question_plan') else [dict(paper_id=exam['paper_id'], mandatory_ids=[], random_count=(exam['question_count'] if exam.get('question_count') is not None else get_exam_question_pool_count(exam_id,exam['paper_id'])))]
                if locked or has_plan:
                    cursor.execute('''
                        SELECT pt.id, pt.paper_id, pt.template_name
                        FROM exam_question_pool qp
                        JOIN problem_templates pt ON pt.id = qp.template_id
                        WHERE qp.exam_id = %s ORDER BY pt.paper_id, pt.id
                    ''', (exam_id,))
                    known = {row['id'] for row in questions}
                    questions.extend(row for row in cursor.fetchall() if row['id'] not in known)
            return jsonify(success=True, papers=papers, questions=questions, selected=selected, locked=locked, has_plan=has_plan)
        finally:
            cursor.close()
            conn.close()

    @bp.route('/admin/seb/settings', methods=['POST'])
    @login_required
    def update_shared_seb():
        wants_json = request.accept_mimetypes.best == 'application/json'
        if session.get('username') != 'admin':
            if wants_json:
                return jsonify(success=False, message='权限不足'), 403
            return '权限不足', 403
        from services.seb_settings_service import save_settings
        message = '统一 SEB 配置已保存。使用统一配置的考试自动生效。'
        status = 200
        try:
            save_settings(get_db_connection, request.form.get('config_key'),
                          parse_checkbox(request.form.get('retire_previous')))
        except ValueError as err:
            message, status = str(err), 400
        except RuntimeError as err:
            message, status = str(err), 503

        if wants_json:
            return jsonify(success=status == 200, message=message), status
        flash(message, 'success' if status == 200 else 'danger')
        return redirect(url_for('admin.admin_exams'))

    @bp.route('/admin')
    @login_required
    def admin_dashboard():
        """Administrator operations overview."""
        if session.get('username') != 'admin':
            flash('权限不足', 'danger')
            return redirect(url_for('dashboard'))

        now = datetime.now()
        dashboard_stats = {
            'total_students': 0,
            'enabled_papers': 0,
            'total_papers': 0,
            'locked_students': 0,
            'total_questions': 0,
            'active_exams': 0,
            'upcoming_exams': 0,
            'ended_exams': 0,
            'unscheduled_exams': 0,
        }
        active_batches = []
        upcoming_batches = []
        recent_batches = []
        attention_items = []
        schedule_rows = []
        recent_created = []
        dashboard_loaded = False

        conn = get_db_connection()
        if conn:
            cursor = conn.cursor(dictionary=True)
            try:
                cursor.execute(
                    """
                    SELECT
                        (SELECT COUNT(*) FROM users WHERE username != 'admin') AS total_students,
                        (SELECT COUNT(*) FROM exam_papers WHERE is_enabled = TRUE) AS enabled_papers,
                        (SELECT COUNT(*) FROM exam_papers) AS total_papers,
                        (
                            SELECT COUNT(*) FROM users
                            WHERE username != 'admin'
                              AND login_locked_until IS NOT NULL
                              AND login_locked_until > NOW()
                        ) AS locked_students,
                        (SELECT COUNT(*) FROM problem_templates
                         WHERE COALESCE(status, 'active') = 'active') AS total_questions,
                        COUNT(CASE WHEN phases.phase = 'active' THEN 1 END) AS active_exams,
                        COUNT(CASE WHEN phases.phase = 'upcoming' THEN 1 END) AS upcoming_exams,
                        COUNT(CASE WHEN phases.phase = 'ended' THEN 1 END) AS ended_exams,
                        COUNT(CASE WHEN phases.phase = 'unscheduled' THEN 1 END) AS unscheduled_exams
                    FROM (
                        SELECT e.id, CASE
                            WHEN COUNT(b.id) = 0 THEN 'unscheduled'
                            WHEN MAX((b.start_time IS NULL OR b.start_time <= NOW())
                                 AND (b.end_time IS NULL OR b.end_time > NOW())) = 1 THEN 'active'
                            WHEN MAX(b.start_time > NOW()) = 1 THEN 'upcoming'
                            ELSE 'ended' END AS phase
                        FROM exams e
                        LEFT JOIN exam_batches b ON b.exam_id = e.id AND b.status = 'active'
                        WHERE e.status = 'published'
                        GROUP BY e.id
                    ) phases
                    """
                )
                summary = cursor.fetchone() or {}
                for key in dashboard_stats:
                    dashboard_stats[key] = int(summary.get(key) or 0)

                cursor.execute(
                    """
                    SELECT
                        b.id AS batch_id, b.exam_id, b.name AS batch_name,
                        b.start_time, b.end_time,
                        e.name AS exam_name, e.question_count, e.seb_required, e.question_plan,
                        ep.name AS paper_name, ep.is_enabled AS paper_enabled,
                        (SELECT GROUP_CONCAT(DISTINCT a.assign_value ORDER BY a.assign_value SEPARATOR '、')
                         FROM exam_batch_assignments a WHERE a.batch_id = b.id AND a.assign_type = 'class') AS classes,
                        (
                            SELECT COUNT(*)
                            FROM exam_batch_students s
                            WHERE s.batch_id = b.id AND s.is_active = TRUE
                        ) AS student_count,
                        (
                            SELECT COUNT(DISTINCT q.user_id)
                            FROM exam_user_questions q
                            WHERE q.batch_id = b.id
                        ) AS entered_count,
                        COALESCE(
                            NULLIF((SELECT COUNT(*) FROM exam_question_pool eqp WHERE eqp.exam_id = e.id), 0),
                            (
                                SELECT COUNT(*)
                                FROM problem_templates pt
                                WHERE pt.paper_id = e.paper_id
                                  AND COALESCE(pt.status, 'active') = 'active'
                            )
                        ) AS available_question_count
                    FROM exam_batches b
                    JOIN exams e ON e.id = b.exam_id
                    JOIN exam_papers ep ON ep.id = e.paper_id
                    WHERE e.status = 'published'
                      AND b.status = 'active'
                      AND b.start_time IS NOT NULL
                      AND b.end_time IS NOT NULL
                      AND b.end_time >= DATE_SUB(NOW(), INTERVAL 1 DAY)
                      AND b.start_time <= DATE_ADD(NOW(), INTERVAL 7 DAY)
                    ORDER BY CASE
                        WHEN b.start_time <= NOW() AND b.end_time > NOW() THEN 0
                        WHEN b.start_time > NOW() THEN 1 ELSE 2 END,
                        b.start_time, b.id
                    LIMIT 24
                    """
                )
                schedule_rows = cursor.fetchall()
                cursor.execute("""
                    SELECT id, name, created_at
                    FROM exams WHERE created_at IS NOT NULL AND status = 'published'
                    ORDER BY created_at DESC, id DESC LIMIT 5
                """)
                recent_created = cursor.fetchall()
                dashboard_loaded = True
            except mysql.connector.Error as err:
                print(f'加载管理员工作台失败: {err}')
                attention_items.append({
                    'level': 'danger',
                    'title': '首页数据加载失败',
                    'detail': '数据库可以连接，但暂时无法读取考试运行数据。',
                    'url': url_for('admin_dashboard'),
                    'action': '重新检查',
                })
            finally:
                cursor.close()
                conn.close()

            for batch in schedule_rows:
                if batch.get('question_plan'):
                    batch['paper_name'] = describe_plan(batch['question_plan'])
                batch['student_count'] = int(batch.get('student_count') or 0)
                batch['entered_count'] = int(batch.get('entered_count') or 0)
                batch['available_question_count'] = int(batch.get('available_question_count') or 0)
                if batch['start_time'] <= now < batch['end_time']:
                    batch['schedule_status'] = 'active'
                    active_batches.append(batch)
                elif batch['start_time'] > now:
                    batch['schedule_status'] = 'upcoming'
                    upcoming_batches.append(batch)
                else:
                    batch['schedule_status'] = 'ended'
                    recent_batches.append(batch)

            if dashboard_loaded and dashboard_stats['total_papers'] == 0:
                attention_items.append({
                    'level': 'danger',
                    'title': '尚未创建题库',
                    'detail': '创建考试前需要先准备题库和题目。',
                    'url': url_for('admin_manage_problems'),
                    'action': '前往题库管理',
                })
            elif dashboard_loaded and dashboard_stats['enabled_papers'] == 0:
                attention_items.append({
                    'level': 'warning',
                    'title': '当前没有开启的题库',
                    'detail': '使用已关闭题库的考试暂时无法进入。',
                    'url': url_for('admin_manage_problems'),
                    'action': '检查题库',
                })

            if dashboard_stats['locked_students']:
                attention_items.append({
                    'level': 'warning',
                    'title': f"{dashboard_stats['locked_students']} 个学生账号处于临时锁定状态",
                    'detail': '可能由连续输错密码造成，请在考试前确认。',
                    'url': url_for('admin_user_management'),
                    'action': '查看用户',
                })

            checked_exams = set()
            for batch in [*active_batches, *upcoming_batches]:
                if batch['student_count'] == 0:
                    attention_items.append({
                        'level': 'warning',
                        'title': f"《{batch['exam_name']}》的“{batch['batch_name']}”没有学生",
                        'detail': '该批次已经排期，但尚未分配参考学生。',
                        'url': url_for('admin.admin_exam_detail', exam_id=batch['exam_id']),
                        'action': '检查批次',
                    })
                if batch['exam_id'] in checked_exams:
                    continue
                checked_exams.add(batch['exam_id'])
                requested = int(batch.get('question_count') or 0)
                available = batch['available_question_count']
                if requested and available < requested:
                    attention_items.append({
                        'level': 'danger',
                        'title': f"《{batch['exam_name']}》可用题目不足",
                        'detail': f'计划抽取 {requested} 题，题库当前只有 {available} 道可用题目。',
                        'url': url_for('admin.admin_exam_detail', exam_id=batch['exam_id']),
                        'action': '处理考试',
                    })
                if not batch.get('paper_enabled'):
                    attention_items.append({
                        'level': 'danger',
                        'title': f"《{batch['exam_name']}》使用的题库已关闭",
                        'detail': '未开始或正在进行的考试题库应保持开启。',
                        'url': url_for('admin_manage_problems'),
                        'action': '检查题库',
                    })
        else:
            attention_items.append({
                'level': 'danger',
                'title': '数据库连接失败',
                'detail': '暂时无法加载考试运行数据，请检查数据库服务。',
                'url': url_for('admin_dashboard'),
                'action': '重新检查',
            })

        return render_template(
            'admin_dashboard.html',
            dashboard_now=now,
            dashboard_stats=dashboard_stats,
            dashboard_loaded=dashboard_loaded,
            attention_items=attention_items,
            schedule_batches=[*active_batches, *upcoming_batches, *reversed(recent_batches)][:6],
            recent_created=recent_created,
        )



    def _get_exam_setup_options():
        conn = get_db_connection()
        cursor = conn.cursor(dictionary=True)
        try:
            cursor.execute("""
                SELECT DISTINCT TRIM(class_name) AS value
                FROM users
                WHERE username != 'admin' AND class_name IS NOT NULL AND TRIM(class_name) != ''
                ORDER BY value
            """)
            class_options = [row['value'] for row in cursor.fetchall()]
            cursor.execute("""
                SELECT DISTINCT TRIM(major) AS value
                FROM users
                WHERE username != 'admin' AND major IS NOT NULL AND TRIM(major) != ''
                ORDER BY value
            """)
            major_options = [row['value'] for row in cursor.fetchall()]
            cursor.execute("""
                SELECT DISTINCT TRIM(teacher_name) AS value
                FROM users
                WHERE username != 'admin' AND teacher_name IS NOT NULL AND TRIM(teacher_name) != ''
                ORDER BY value
            """)
            course_options = [row['value'] for row in cursor.fetchall()]
            return class_options, major_options, course_options
        finally:
            cursor.close()
            conn.close()


    def _finish_auto_enabled_paper(paper_id, auto_enabled):
        for selected in (getattr(g, 'exam_question_plan', None) or []):
            if selected['paper_id'] != paper_id:
                invalidate_exam_paper_cache(selected['paper_id'])
                schedule_exam_paper_prewarm(selected['paper_id'])
        if not auto_enabled:
            return
        invalidate_exam_paper_cache(paper_id)
        schedule_exam_paper_prewarm(paper_id)
        flash('所选题库原本处于关闭状态，已随考试设置自动开启并开始预热题目池。', 'info')


    def _normalize_text(value):
        return str(value).strip() if value is not None else ''


    def _clean_student_id(value):
        text = _normalize_text(value)
        if not text:
            return ''
        text = re.sub(r'\s+', '', text)
        if re.fullmatch(r'\d+\.0', text):
            text = text[:-2]
        if 'e' in text.lower():
            try:
                text = str(int(float(text)))
            except Exception:
                return ''
        text = re.sub(r'\D', '', text)
        return text


    def _match_header_index(header_row, candidates):
        normalized = {_normalize_text(item).lower() for item in candidates}
        for index, value in enumerate(header_row):
            if _normalize_text(value).lower() in normalized:
                return index
        return None


    def _build_missing_accounts_workbook(rows, exam_name):
        wb = Workbook()
        ws = wb.active
        ws.title = '未找到名单'
        ws.append(['行号', '学号/姓名', '姓名', '原因'])
        for item in rows:
            ws.append([
                item.get('row_no'),
                item.get('identifier') or '',
                item.get('name') or '',
                item.get('reason') or '',
            ])

        if rows:
            for col in ws.columns:
                column_letter = get_column_letter(col[0].column)
                max_length = max(len(str(cell.value)) if cell.value is not None else 0 for cell in col[:200])
                ws.column_dimensions[column_letter].width = min(max(max_length + 2, 12), 32)
        for cell in ws[1]:
            cell.fill = PatternFill('solid', fgColor='1F4E78')
            cell.font = Font(color='FFFFFF', bold=True)
            cell.alignment = Alignment(horizontal='center', vertical='center')
        ws.freeze_panes = 'A2'

        meta = wb.create_sheet('说明')
        meta['A1'] = '考试名称'
        meta['B1'] = exam_name
        meta['A2'] = '说明'
        meta['B2'] = '仅列出未匹配到系统账户的 Excel 行。'
        meta.column_dimensions['A'].width = 16
        meta.column_dimensions['B'].width = 60
        return wb


    def _build_missing_accounts_response(rows, exam_name):
        workbook = _build_missing_accounts_workbook(rows, exam_name)
        output = io.BytesIO()
        workbook.save(output)
        output.seek(0)

        safe_name = re.sub(r'[^A-Za-z0-9_-]+', '_', exam_name or 'retake_missing_accounts').strip('_') or 'retake_missing_accounts'
        filename = f"{safe_name}_missing_accounts_{datetime.now().strftime('%Y%m%d_%H%M%S')}.xlsx"
        response = Response(
            output.getvalue(),
            mimetype='application/vnd.openxmlformats-officedocument.spreadsheetml.sheet'
        )
        response.headers['Content-Disposition'] = f'attachment; filename={filename}'
        return response


    def _parse_exam_import_rows(upload_file):
        workbook = load_workbook(upload_file, read_only=True, data_only=True)
        sheet = workbook.active
        rows = list(sheet.iter_rows(values_only=True))
        if not rows:
            return []

        header = rows[0]
        id_idx = _match_header_index(header, {'学号', '学生学号', 'student_id', 'studentid', 'id', '账号', '用户名', 'username'})
        name_idx = _match_header_index(header, {'姓名', '名字', 'name', 'student_name'})

        has_header = id_idx is not None or name_idx is not None
        start_row = 2 if has_header else 1
        if id_idx is None and name_idx is None:
            id_idx = 0
            name_idx = 1 if len(header) > 1 else None

        parsed_rows = []
        for excel_index, row in enumerate(rows[start_row - 1:], start=start_row):
            student_id = _clean_student_id(row[id_idx] if id_idx is not None and id_idx < len(row) else None)
            student_name = _normalize_text(row[name_idx]) if name_idx is not None and name_idx < len(row) else ''
            if not student_id and not student_name:
                continue
            parsed_rows.append({
                'row_no': excel_index,
                'student_id': student_id,
                'student_name': student_name,
                'identifier': student_id or student_name,
            })
        return parsed_rows


    def _resolve_assignment_user_ids(cursor, assignments):
        user_ids = set()
        field_map = {
            'class': 'class_name',
            'major': 'major',
            'course': 'teacher_name',
        }
        for assign_type, assign_value in assignments:
            if assign_type == 'student':
                try:
                    user_ids.add(int(assign_value))
                except (TypeError, ValueError):
                    continue
                continue
            field_name = field_map.get(assign_type)
            if not field_name:
                continue
            cursor.execute(
                f"SELECT id FROM users WHERE username != 'admin' AND BINARY COALESCE({field_name}, '') = BINARY %s",
                (assign_value,),
            )
            user_ids.update(int(row['id']) for row in cursor.fetchall())
        return sorted(user_ids)


    def _resolve_uploaded_student_assignments(cursor, upload_file):
        parsed_rows = _parse_exam_import_rows(upload_file)
        matched_ids = set()
        missing_count = 0
        for row in parsed_rows:
            matched_user = None
            if row['student_id']:
                cursor.execute(
                    "SELECT id FROM users WHERE username != 'admin' AND username = %s LIMIT 1",
                    (row['student_id'],),
                )
                matched_user = cursor.fetchone()
            if not matched_user and row['student_name']:
                cursor.execute(
                    "SELECT id FROM users WHERE username != 'admin' AND TRIM(name) = %s LIMIT 2",
                    (row['student_name'],),
                )
                matches = cursor.fetchall()
                matched_user = matches[0] if len(matches) == 1 else None
            if matched_user:
                matched_ids.add(int(matched_user['id']))
            else:
                missing_count += 1
        return [('student', str(user_id)) for user_id in sorted(matched_ids)], missing_count


    def _build_roster_preview(cursor, upload_file, target, exam_id=None, batch_id=None, mode='replace'):
        if mode not in {'append', 'replace'}:
            raise ValueError('无效的名单导入方式。')
        if not upload_file or not upload_file.filename or not allowed_excel_file(upload_file.filename):
            raise ValueError('请上传包含学号或姓名的 .xlsx 文件。')
        upload_file.stream.seek(0)
        file_hash = hashlib.sha256(upload_file.stream.read()).hexdigest()
        upload_file.stream.seek(0)
        try:
            parsed_rows = _parse_exam_import_rows(upload_file)
        except Exception:
            raise ValueError('无法读取 Excel，请确认文件是有效的 .xlsx 工作簿。') from None
        upload_file.stream.seek(0)
        if not parsed_rows:
            raise ValueError('Excel 中没有读取到可用的学号或姓名。')
        matched_ids, missing_rows = set(), []
        for row in parsed_rows:
            matched = None
            reason = '未找到对应的系统账户'
            if row['student_id']:
                cursor.execute("SELECT id FROM users WHERE username != 'admin' AND username = %s LIMIT 2", (row['student_id'],))
                rows = cursor.fetchall()
                matched = rows[0] if len(rows) == 1 else None
            if not matched and row['student_name']:
                cursor.execute("SELECT id FROM users WHERE username != 'admin' AND TRIM(name) = %s LIMIT 2", (row['student_name'],))
                rows = cursor.fetchall()
                matched = rows[0] if len(rows) == 1 else None
                if len(rows) > 1:
                    reason = '存在同名账户，请填写准确学号'
            if matched:
                matched_ids.add(int(matched['id']))
            else:
                missing_rows.append(dict(row_no=row['row_no'], username=row['identifier'], name=row['student_name'], reason=reason))
        current = []
        if batch_id:
            cursor.execute('''SELECT u.id, u.username, u.name FROM exam_batch_students s
                              JOIN users u ON u.id = s.user_id
                              WHERE s.batch_id = %s AND s.is_active = TRUE ORDER BY u.id''', (batch_id,))
            current = cursor.fetchall()
        current_ids = {int(row['id']) for row in current}
        incoming = []
        if matched_ids:
            slots = ', '.join(['%s'] * len(matched_ids))
            cursor.execute(f'SELECT id, username, name FROM users WHERE id IN ({slots}) ORDER BY id', sorted(matched_ids))
            incoming = cursor.fetchall()
        conflicts = []
        if exam_id and matched_ids:
            slots = ', '.join(['%s'] * len(matched_ids))
            cursor.execute(f'''SELECT u.id, u.username, u.name FROM exam_batch_students s
                               JOIN users u ON u.id = s.user_id
                               WHERE s.exam_id = %s AND s.batch_id != %s AND s.user_id IN ({slots})
                               ORDER BY u.id''', [exam_id, batch_id or 0, *sorted(matched_ids)])
            conflicts = cursor.fetchall()
        result = {
            'added': [row for row in incoming if int(row['id']) not in current_ids],
            'retained': current if mode == 'append' else [row for row in current if int(row['id']) in matched_ids],
            'removed': [] if mode == 'append' else [row for row in current if int(row['id']) not in matched_ids],
            'missing': missing_rows, 'conflicts': conflicts,
            'mode': mode, 'can_confirm': bool(matched_ids) and not conflicts,
            'duplicate_count': len(parsed_rows) - len(missing_rows) - len(matched_ids),
        }
        digest = hashlib.sha256(json.dumps(
            [target, exam_id, batch_id, file_hash, result, session.get('user_id', session.get('username'))],
            sort_keys=True, ensure_ascii=False, default=str,
        ).encode('utf-8')).hexdigest()
        return result, digest


    def _require_roster_preview(cursor, upload_file, target, exam_id=None, batch_id=None, mode='replace'):
        result, digest = _build_roster_preview(cursor, upload_file, target, exam_id, batch_id, mode)
        try:
            reviewed = URLSafeTimedSerializer(current_app.secret_key, salt='exam-roster-preview').loads(
                request.form.get('roster_preview_token', ''), max_age=900)
        except BadSignature:
            raise ValueError('请先预览 Excel 名单，并确认增减情况后再保存。') from None
        if not result['can_confirm'] or reviewed != digest:
            raise ValueError('文件、导入方式或学生名单已变化，请重新预览后确认。')


    @bp.route('/admin/exams/roster-preview', methods=['POST'])
    @login_required
    def admin_roster_preview():
        if session.get('username') != 'admin':
            return jsonify(success=False, message='权限不足。'), 403
        target = request.form.get('preview_target')
        if target not in {'create_exam', 'update_exam', 'create_batch', 'update_batch'}:
            return jsonify(success=False, message='无效的预览入口。'), 400
        exam_id = request.form.get('exam_id', type=int) if target != 'create_exam' else None
        batch_id = None
        conn = get_db_connection()
        cursor = conn.cursor(dictionary=True)
        try:
            if target != 'create_exam':
                cursor.execute('SELECT status FROM exams WHERE id = %s', (exam_id,))
                exam = cursor.fetchone()
                if not exam or exam.get('status') == 'archived':
                    raise ValueError('考试不存在或已归档。')
            if target == 'update_exam':
                cursor.execute('SELECT id FROM exam_batches WHERE exam_id = %s AND is_default = TRUE LIMIT 1', (exam_id,))
                batch_id = (cursor.fetchone() or {}).get('id')
                if not batch_id:
                    raise ValueError('默认批次不存在。')
            if target == 'update_batch':
                batch_id = request.form.get('batch_id', type=int)
                cursor.execute('SELECT status FROM exam_batches WHERE id = %s AND exam_id = %s', (batch_id, exam_id))
                if (cursor.fetchone() or {}).get('status') != 'active':
                    raise ValueError('批次不存在或已归档。')
            mode = (request.form.get('student_import_mode', 'append') if target == 'update_exam'
                    else request.form.get('roster_mode', 'append') if target == 'update_batch' else 'replace')
            result, digest = _build_roster_preview(cursor, request.files.get('student_file'), target, exam_id, batch_id, mode)
            result['success'] = True
            result['token'] = URLSafeTimedSerializer(current_app.secret_key, salt='exam-roster-preview').dumps(digest) if result['can_confirm'] else ''
            response = jsonify(result)
            response.headers['Cache-Control'] = 'no-store'
            return response
        except (ValueError, mysql.connector.Error) as err:
            return jsonify(success=False, message=str(err)), 400
        finally:
            cursor.close()
            conn.close()


    def _create_exam_batch(cursor, exam_id, name, start_time, end_time, assignments, is_default=False):
        batch_name = (name or '').strip() or ('默认批次' if is_default else '考试批次')
        user_ids = _resolve_assignment_user_ids(cursor, assignments)
        if not user_ids:
            raise ValueError('当前分配范围内没有可用学生。')

        placeholders = ', '.join(['%s'] * len(user_ids))
        cursor.execute(
            f"""
            SELECT u.username, u.name, b.name AS batch_name
            FROM exam_batch_students s
            JOIN users u ON u.id = s.user_id
            JOIN exam_batches b ON b.id = s.batch_id
            WHERE s.exam_id = %s AND s.user_id IN ({placeholders})
            LIMIT 5
            """,
            [exam_id, *user_ids],
        )
        conflicts = cursor.fetchall()
        if conflicts:
            names = '、'.join((row.get('name') or row.get('username') or '') for row in conflicts)
            raise ValueError(f'以下学生已属于本考试的其他批次：{names}')

        cursor.execute(
            """
            INSERT INTO exam_batches (exam_id, name, start_time, end_time, status, is_default)
            VALUES (%s, %s, %s, %s, 'active', %s)
            """,
            (exam_id, batch_name, start_time, end_time, bool(is_default)),
        )
        batch_id = cursor.lastrowid
        cursor.executemany(
            """
            INSERT INTO exam_batch_assignments (batch_id, assign_type, assign_value)
            VALUES (%s, %s, %s)
            """,
            [(batch_id, assign_type, assign_value) for assign_type, assign_value in assignments],
        )
        cursor.executemany(
            """
            INSERT INTO exam_batch_students (exam_id, batch_id, user_id)
            VALUES (%s, %s, %s)
            """,
            [(exam_id, batch_id, user_id) for user_id in user_ids],
        )
        return batch_id, len(user_ids)


    def _replace_exam_batch_assignments(cursor, exam_id, batch_id, assignments):
        user_ids = _resolve_assignment_user_ids(cursor, assignments)
        if not user_ids:
            raise ValueError('当前分配范围内没有可用学生。')
        placeholders = ', '.join(['%s'] * len(user_ids))
        cursor.execute(
            f"""
            SELECT u.username, u.name, b.name AS batch_name
            FROM exam_batch_students s
            JOIN users u ON u.id = s.user_id
            JOIN exam_batches b ON b.id = s.batch_id
            WHERE s.exam_id = %s AND s.batch_id != %s
              AND s.user_id IN ({placeholders})
            LIMIT 5
            """,
            [exam_id, batch_id, *user_ids],
        )
        conflicts = cursor.fetchall()
        if conflicts:
            names = '、'.join((row.get('name') or row.get('username') or '') for row in conflicts)
            raise ValueError(f'以下学生已属于本考试的其他批次：{names}')
        # Keep membership rows for historical statistics and the student's original batch.
        cursor.execute('UPDATE exam_batch_students SET is_active = FALSE WHERE batch_id = %s', (batch_id,))
        cursor.execute('DELETE FROM exam_batch_assignments WHERE batch_id = %s', (batch_id,))
        cursor.executemany(
            "INSERT INTO exam_batch_assignments (batch_id, assign_type, assign_value) VALUES (%s, %s, %s)",
            [(batch_id, assign_type, assign_value) for assign_type, assign_value in assignments],
        )
        cursor.executemany(
            """INSERT INTO exam_batch_students (exam_id, batch_id, user_id) VALUES (%s, %s, %s)
               ON DUPLICATE KEY UPDATE is_active = TRUE""",
            [(exam_id, batch_id, user_id) for user_id in user_ids],
        )
        return len(user_ids)


    @bp.route('/admin/exams')
    @login_required
    def admin_exams():
        if session.get('username') != 'admin':
            flash('权限不足', 'danger')
            return redirect(url_for('dashboard'))

        edit_exam_id = request.args.get('edit_exam_id', type=int)
        editing_exam = get_exam_by_id(edit_exam_id) if edit_exam_id else None
        if editing_exam and editing_exam.get('status') == 'archived':
            flash('归档考试只允许查看历史数据，不能再编辑。', 'warning')
            return redirect(url_for('admin.admin_exam_detail', exam_id=edit_exam_id))
        if editing_exam:
            editing_exam['editable_question_count'] = (
                editing_exam.get('question_count')
                if editing_exam.get('question_count') is not None
                else get_exam_question_pool_count(edit_exam_id, editing_exam['paper_id'])
            )
        exams = get_all_exams(include_batches=True)
        now = datetime.now()
        for exam in exams:
            exam['schedule_status'] = exam_schedule_status(exam, exam['batches'], now)
        return render_template(
            'admin_exams.html',
            exams=exams,
            exam_types=EXAM_TYPES,
            schedule_labels=EXAM_SCHEDULE_LABELS,
            exam_papers=get_exam_papers(include_disabled=True),
            editing_exam=editing_exam,
            previous_seb_key_count=len(previous_config_keys(editing_exam.get('seb_previous_config_keys'))) if editing_exam else 0,
            shared_seb=get_shared_seb_settings(),
        )


    @bp.route('/admin/exams/<int:exam_id>')
    @login_required
    def admin_exam_detail(exam_id):
        if session.get('username') != 'admin':
            flash('权限不足', 'danger')
            return redirect(url_for('dashboard'))

        exam = get_exam_by_id(exam_id)
        if not exam:
            flash('考试不存在或已被删除。', 'danger')
            return redirect(url_for('admin.admin_exams'))

        if not session.get('exam_flag_csrf'):
            session['exam_flag_csrf'] = secrets.token_urlsafe(32)
        conn = get_db_connection()
        cursor = conn.cursor(dictionary=True)
        try:
            cursor.execute(
                """
                SELECT b.*, COALESCE(s.student_count, 0) AS student_count,
                       COALESCE(q.entered_count, 0) AS entered_count
                FROM exam_batches b
                LEFT JOIN (
                    SELECT exam_id, batch_id, COUNT(DISTINCT user_id) AS student_count
                    FROM exam_batch_students WHERE exam_id = %s GROUP BY exam_id, batch_id
                ) s ON s.exam_id = b.exam_id AND s.batch_id = b.id
                LEFT JOIN (
                    SELECT exam_id, batch_id, COUNT(DISTINCT user_id) AS entered_count
                    FROM exam_user_questions WHERE exam_id = %s GROUP BY exam_id, batch_id
                ) q ON q.exam_id = b.exam_id AND q.batch_id = b.id
                WHERE b.exam_id = %s
                ORDER BY b.start_time, b.id
                """,
                (exam_id, exam_id, exam_id),
            )
            batches = cursor.fetchall()
            all_batches = request.args.get('batch_id') == 'all'
            selected_batch_id = request.args.get('batch_id', type=int)
            valid_batch_ids = {int(batch['id']) for batch in batches}
            if not all_batches and selected_batch_id not in valid_batch_ids:
                selected_batch_id = int(batches[0]['id']) if batches else None

            students = []
            if selected_batch_id or all_batches:
                cursor.execute(
                    """
                    WITH attempts AS (
                        SELECT ur.user_id, ur.batch_id, ur.template_id, ur.attempt_count,
                               COUNT(*) AS answer_rows,
                               SUM(CASE WHEN ur.is_correct THEN 1 ELSE 0 END) AS correct_rows,
                               MIN(ur.response_time) AS first_response_time,
                               MAX(ur.response_time) AS last_response_time,
                               CASE WHEN COUNT(*) = MAX(t.answer_count)
                                    AND COUNT(DISTINCT ur.answer_index) = MAX(t.answer_count)
                                    AND MIN(ur.answer_index) = 0
                                    AND MAX(ur.answer_index) = MAX(t.answer_count) - 1
                                    AND SUM(CASE WHEN ur.is_correct THEN 1 ELSE 0 END) = COUNT(*)
                                    THEN 1 ELSE 0 END AS fully_correct
                        FROM user_responses ur
                        JOIN problem_templates t ON t.id = ur.template_id
                        WHERE ur.exam_id = %s AND (%s IS NULL OR ur.batch_id = %s)
                          AND EXISTS (SELECT 1 FROM exam_user_questions assigned
                              WHERE assigned.exam_id=ur.exam_id AND assigned.batch_id=ur.batch_id
                                AND assigned.user_id=ur.user_id AND assigned.template_id=ur.template_id)
                        GROUP BY ur.user_id, ur.batch_id, ur.template_id, ur.attempt_count
                    ), template_stats AS (
                        SELECT user_id, batch_id, template_id,
                               SUM(answer_rows) AS answer_rows, SUM(correct_rows) AS correct_rows,
                               MIN(first_response_time) AS first_response_time,
                               MAX(last_response_time) AS last_response_time,
                               MAX(fully_correct) AS completed
                        FROM attempts GROUP BY user_id, batch_id, template_id
                    ), response_stats AS (
                        SELECT user_id, batch_id, SUM(answer_rows) AS answer_rows,
                               SUM(correct_rows) AS correct_rows, SUM(completed) AS completed_count,
                               MIN(first_response_time) AS first_response_time,
                               MAX(last_response_time) AS last_response_time
                        FROM template_stats GROUP BY user_id, batch_id
                    ), question_stats AS (
                        SELECT q.user_id, q.batch_id, COUNT(*) AS entered_count,
                               MAX(CASE WHEN t.generation_strategy LIKE '%choice_v1%' THEN 1 ELSE 0 END) AS has_choices
                        FROM exam_user_questions q JOIN problem_templates t ON t.id=q.template_id
                        WHERE q.exam_id=%s AND (%s IS NULL OR q.batch_id=%s)
                        GROUP BY q.user_id, q.batch_id
                    )
                    SELECT u.id, u.username, u.name, u.class_name, u.major, u.teacher_name, s.is_active,
                           s.batch_id, b.name AS batch_name,
                           b.start_time AS batch_start_time, b.end_time AS batch_end_time,
                           COALESCE(f.flagged,FALSE) AS cheating_flag, COALESCE(f.note,'') AS cheating_note,
                           COALESCE(q.entered_count,0) AS entered_count,
                           COALESCE(q.has_choices,0) AS has_choices,
                           COALESCE(r.completed_count,0) AS completed_count,
                           COALESCE(r.answer_rows,0) AS answer_rows, COALESCE(r.correct_rows,0) AS correct_rows,
                           r.first_response_time, r.last_response_time,
                           (COALESCE(cs.submitted,FALSE) OR sec.exit_confirmed_at IS NOT NULL) AS submitted,
                           (gd.exam_id IS NOT NULL) AS grading_done
                    FROM exam_batch_students s
                    JOIN users u ON u.id=s.user_id
                    JOIN exam_batches b ON b.id=s.batch_id AND b.exam_id=s.exam_id
                    LEFT JOIN exam_student_flags f ON f.exam_id=s.exam_id AND f.user_id=s.user_id
                    LEFT JOIN exam_choice_sessions cs ON cs.exam_id=s.exam_id AND cs.user_id=s.user_id
                    LEFT JOIN exam_grading_done gd ON gd.exam_id=s.exam_id AND gd.user_id=s.user_id
                    LEFT JOIN exam_secure_sessions sec ON sec.exam_id=s.exam_id AND sec.user_id=s.user_id
                    LEFT JOIN question_stats q ON q.user_id=s.user_id AND q.batch_id=s.batch_id
                    LEFT JOIN response_stats r ON r.user_id=s.user_id AND r.batch_id=s.batch_id
                    WHERE s.exam_id=%s AND (%s IS NULL OR s.batch_id=%s)
                    ORDER BY u.class_name, u.username, u.id
                    """,
                    (exam_id, selected_batch_id, selected_batch_id,
                     exam_id, selected_batch_id, selected_batch_id,
                     exam_id, selected_batch_id, selected_batch_id),
                )
                students = cursor.fetchall()
        finally:
            cursor.close()
            conn.close()

        selected_batch = next(
            (batch for batch in batches if int(batch['id']) == selected_batch_id),
            None,
        )
        total_problems = int(
            exam['question_count']
            if exam.get('question_count') is not None
            else get_exam_question_pool_count(exam_id, exam['paper_id'])
        )
        now = datetime.now()
        status_labels = EXAM_STUDENT_STATUS_LABELS
        status_counts = {key: 0 for key in status_labels}
        for student in students:
            entered = int(student.get('entered_count') or 0) > 0
            status = classify_exam_student_status(
                entered=entered,
                completed_count=int(student.get('completed_count') or 0),
                total_problems=total_problems,
                start_time=student.get('batch_start_time'),
                end_time=student.get('batch_end_time'),
                now=now,
                submitted=bool(student.get('submitted')),
                grading_pending=bool(student.get('has_choices')) and not bool(student.get('grading_done')),
            )
            if not student.get('is_active', True):
                status = 'removed'
            student['exam_status'] = status
            student['exam_status_label'] = status_labels[status]
            student['accuracy'] = round(
                int(student.get('correct_rows') or 0) / int(student.get('answer_rows') or 1) * 100,
                1,
            ) if student.get('answer_rows') else None
            status_counts[status] += 1

        batch_class_options = sorted({
            str(student.get('class_name') or '').strip()
            for student in students
            if str(student.get('class_name') or '').strip()
        })
        batch_major_options = sorted({
            str(student.get('major') or '').strip()
            for student in students
            if str(student.get('major') or '').strip()
        })
        batch_course_options = sorted({
            str(student.get('teacher_name') or '').strip()
            for student in students
            if str(student.get('teacher_name') or '').strip()
        })

        selected_student_id = (request.args.get('student_id') or '').strip()
        selected_status = (request.args.get('status') or '').strip()
        selected_class_name = (request.args.get('class_name') or '').strip()
        selected_major = (request.args.get('major') or '').strip()
        selected_course = (request.args.get('course') or '').strip()
        visible_students = [
            student for student in students
            if (not selected_student_id or selected_student_id.casefold() in str(student.get('username') or '').casefold()
                or selected_student_id.casefold() in str(student.get('name') or '').casefold())
            and (not selected_status or student['exam_status'] == selected_status)
            and (not selected_class_name or (student.get('class_name') or '').strip() == selected_class_name)
            and (not selected_major or (student.get('major') or '').strip() == selected_major)
            and (not selected_course or (student.get('teacher_name') or '').strip() == selected_course)
        ]
        # Only this page performs per-student answer/draft existence checks.
        filtered_total = len(visible_students)
        page_size = 50
        page_count = max(1, (filtered_total + page_size - 1) // page_size)
        page = min(max(1, request.args.get('page', 1, type=int)), page_count)
        visible_students = visible_students[(page - 1) * page_size:page * page_size]
        if visible_students:
            page_ids = [student['id'] for student in visible_students]
            placeholders = ','.join(['%s'] * len(page_ids))
            page_conn = get_db_connection()
            page_cursor = page_conn.cursor(dictionary=True)
            try:
                page_cursor.execute(f"""
                    SELECT aq.user_id, aq.batch_id, COUNT(*) AS answered_count
                    FROM exam_user_questions aq
                    WHERE aq.exam_id=%s AND (%s IS NULL OR aq.batch_id=%s)
                      AND aq.user_id IN ({placeholders})
                      AND (EXISTS(SELECT 1 FROM user_responses ar
                          WHERE ar.exam_id=aq.exam_id AND ar.batch_id=aq.batch_id
                            AND ar.user_id=aq.user_id AND ar.template_id=aq.template_id
                            AND NOT(ar.user_answer=0 AND COALESCE(ar.problem_text,'') LIKE '%data-choice-question=%'))
                        OR EXISTS(SELECT 1 FROM exam_choice_drafts ad
                          WHERE ad.exam_id=aq.exam_id AND ad.user_id=aq.user_id AND ad.template_id=aq.template_id))
                    GROUP BY aq.user_id, aq.batch_id
                """, [exam_id, selected_batch_id, selected_batch_id] + page_ids)
                answered = {(row['user_id'], row['batch_id']): row['answered_count'] for row in page_cursor.fetchall()}
            finally:
                page_cursor.close()
                page_conn.close()
            for student in visible_students:
                student['answered_count'] = answered.get((student['id'], student['batch_id']), 0)
        page_parameters = dict(exam_id=exam_id, batch_id='all' if all_batches else selected_batch_id,
                               student_id=selected_student_id, status=selected_status,
                               class_name=selected_class_name, major=selected_major, course=selected_course)
        previous_page_url = url_for('admin.admin_exam_detail', page=page-1, **page_parameters) if page > 1 else None
        next_page_url = url_for('admin.admin_exam_detail', page=page+1, **page_parameters) if page < page_count else None
        class_options, major_options, course_options = _get_exam_setup_options()
        return render_template(
            'admin_exam_detail.html',
            exam=exam,
            exam_types=EXAM_TYPES,
            schedule_labels=EXAM_SCHEDULE_LABELS,
            schedule_status=exam_schedule_status(exam, batches, now),
            question_plan=public_plan(exam.get('question_plan')),
            batches=batches,
            selected_batch=selected_batch,
            selected_batch_id=selected_batch_id,
            all_batches=all_batches,
            selected_student_id=selected_student_id,
            students=visible_students,
            total_students=len(students),
            filtered_total=filtered_total, page=page, page_count=page_count,
            previous_page_url=previous_page_url, next_page_url=next_page_url,
            total_problems=total_problems,
            status_counts=status_counts,
            status_labels=status_labels,
            selected_status=selected_status,
            selected_class_name=selected_class_name,
            selected_major=selected_major,
            selected_course=selected_course,
            batch_class_options=batch_class_options,
            batch_major_options=batch_major_options,
            batch_course_options=batch_course_options,
            class_options=class_options,
            major_options=major_options,
            course_options=course_options,
            exam_flag_csrf=session['exam_flag_csrf'],
        )


    @bp.route('/admin/exams/<int:exam_id>/students/<int:user_id>/flag', methods=['POST'])
    @login_required(db_check=True)
    def admin_flag_exam_student(exam_id, user_id):
        if session.get('username') != 'admin':
            return '权限不足', 403
        token = session.get('exam_flag_csrf', '')
        if not token or not hmac.compare_digest(token.encode('utf-8'), request.form.get('csrf_token', '').encode('utf-8')):
            return '页面已失效，请刷新后重试', 400
        batch_id = request.form.get('batch_id', type=int)
        try:
            flagged = request.form.get('flagged') == '1'
            batch_id = exam_student_flag_service.set_flag(
                get_db_connection, exam_id, user_id, flagged,
                request.form.get('note', ''), session.get('user_id'), batch_id)
            flash('已标记作弊，原始成绩保持不变。' if flagged else '已取消作弊标记，原始成绩保持不变。', 'success')
        except ValueError as error:
            flash(str(error), 'danger')
        except mysql.connector.Error:
            current_app.logger.exception('保存考试作弊标记失败: exam_id=%s user_id=%s', exam_id, user_id)
            flash('标记保存失败，请稍后重试。', 'danger')
        return_filters = {key: request.form.get(key, '').strip()
                          for key in ('student_id', 'major', 'course', 'class_name', 'status', 'page')}
        return redirect(url_for('admin.admin_exam_detail', exam_id=exam_id,
                                batch_id='all' if request.form.get('return_scope') == 'all' else batch_id,
                                **{key: value for key, value in return_filters.items() if value}))


    @bp.route('/admin/exams/<int:exam_id>/batches/create', methods=['POST'])
    @login_required(db_check=True)
    def admin_create_exam_batch(exam_id):
        if session.get('username') != 'admin':
            flash('权限不足', 'danger')
            return redirect(url_for('dashboard'))
        exam = get_exam_by_id(exam_id)
        if not exam:
            flash('考试不存在或已被删除。', 'danger')
            return redirect(url_for('admin.admin_exams'))
        if exam.get('status') == 'archived':
            flash('归档考试只允许查看历史数据，不能再添加批次。', 'warning')
            return redirect(url_for('admin.admin_exam_detail', exam_id=exam_id))

        batch_name = (request.form.get('batch_name') or '').strip()
        assign_type = (request.form.get('assign_type') or '').strip()
        assign_values = [value.strip() for value in request.form.getlist('assign_value') if value.strip()]
        upload_file = request.files.get('student_file')
        try:
            start_time = parse_exam_time((request.form.get('start_time') or '').strip())
            end_time = parse_exam_time((request.form.get('end_time') or '').strip())
        except ValueError as err:
            flash(str(err), 'danger')
            return redirect(url_for('admin.admin_exam_detail', exam_id=exam_id))
        if not batch_name:
            flash('请填写批次名称。', 'danger')
            return redirect(url_for('admin.admin_exam_detail', exam_id=exam_id))
        if start_time and end_time and end_time <= start_time:
            flash('结束时间必须晚于开始时间。', 'danger')
            return redirect(url_for('admin.admin_exam_detail', exam_id=exam_id))

        conn = get_db_connection()
        cursor = conn.cursor(dictionary=True)
        paper_auto_enabled = False
        try:
            paper_auto_enabled = ensure_exam_paper_enabled(cursor, exam['paper_id'])
            missing_count = 0
            if assign_type == 'student':
                if not upload_file or not upload_file.filename or not allowed_excel_file(upload_file.filename):
                    raise ValueError('请上传包含学号或姓名的 .xlsx 文件。')
                _require_roster_preview(cursor, upload_file, 'create_batch', exam_id=exam_id)
                assignments, missing_count = _resolve_uploaded_student_assignments(cursor, upload_file)
            else:
                if not assign_values:
                    raise ValueError('请选择批次的学生范围。')
                assignments = [(assign_type, value) for value in assign_values]
            batch_id, student_count = _create_exam_batch(
                cursor, exam_id, batch_name, start_time, end_time, assignments
            )
            conn.commit()
            clear_exam_metadata_cache()
            notify_schedule_changed()
            _finish_auto_enabled_paper(exam['paper_id'], paper_auto_enabled)
            message = f'批次创建成功，已分配 {student_count} 名学生。'
            if missing_count:
                message += f' 另有 {missing_count} 行未匹配到账户。'
            flash(message, 'success')
            return redirect(url_for('admin.admin_exam_detail', exam_id=exam_id, batch_id=batch_id))
        except (ValueError, mysql.connector.Error) as err:
            conn.rollback()
            flash(f'创建批次失败：{err}', 'danger')
            return redirect(url_for('admin.admin_exam_detail', exam_id=exam_id))
        finally:
            cursor.close()
            conn.close()


    @bp.route('/admin/exams/<int:exam_id>/batches/<int:batch_id>/update', methods=['POST'])
    @login_required(db_check=True)
    def admin_update_exam_batch(exam_id, batch_id):
        if session.get('username') != 'admin':
            flash('权限不足', 'danger')
            return redirect(url_for('dashboard'))
        conn = get_db_connection()
        cursor = conn.cursor(dictionary=True)
        try:
            cursor.execute('SELECT * FROM exams WHERE id = %s FOR UPDATE', (exam_id,))
            exam = cursor.fetchone()
            if not exam or exam.get('status') == 'archived':
                raise ValueError('考试不存在或已归档。')
            cursor.execute('SELECT * FROM exam_batches WHERE id = %s AND exam_id = %s FOR UPDATE', (batch_id, exam_id))
            batch = cursor.fetchone()
            if not batch or batch.get('status') != 'active':
                raise ValueError('批次不存在或已归档。')
            start_time = parse_exam_time((request.form.get('start_time') or '').strip())
            end_time = parse_exam_time((request.form.get('end_time') or '').strip())
            if start_time and end_time and end_time <= start_time:
                raise ValueError('结束时间必须晚于开始时间。')
            if schedule_restricts_access(batch, start_time, end_time) and not parse_checkbox(request.form.get('confirm_time_change')):
                raise ValueError('推迟开始或提前结束可能中断正在作答的学生，请勾选时间调整确认后保存。')
            assign_type = (request.form.get('assign_type') or '').strip()
            if assign_type:
                if assign_type == 'student':
                    upload_file = request.files.get('student_file')
                    if not upload_file or not upload_file.filename or not allowed_excel_file(upload_file.filename):
                        raise ValueError('请上传包含学号或姓名的 .xlsx 文件。')
                    _require_roster_preview(cursor, upload_file, 'update_batch', exam_id, batch_id, request.form.get('roster_mode', 'append'))
                    assignments, missing_count = _resolve_uploaded_student_assignments(cursor, upload_file)
                    if missing_count:
                        flash(f'名单中有 {missing_count} 行未匹配到账户。', 'warning')
                else:
                    if assign_type not in {'class', 'major', 'course'}:
                        raise ValueError('无效的分配方式。')
                    assignments = [(assign_type, value.strip()) for value in request.form.getlist('assign_value') if value.strip()]
                if not assignments:
                    raise ValueError('请选择可用的学生范围。')
                if request.form.get('roster_mode', 'append') == 'append':
                    user_ids = set(_resolve_assignment_user_ids(cursor, assignments))
                    cursor.execute('SELECT user_id FROM exam_batch_students WHERE batch_id = %s AND is_active = TRUE', (batch_id,))
                    user_ids.update(int(row['user_id']) for row in cursor.fetchall())
                    assignments = [('student', str(user_id)) for user_id in sorted(user_ids)]
                _replace_exam_batch_assignments(cursor, exam_id, batch_id, assignments)
                if batch.get('is_default'):
                    cursor.execute('DELETE FROM exam_assignments WHERE exam_id = %s', (exam_id,))
                    cursor.executemany('INSERT INTO exam_assignments (exam_id, assign_type, assign_value) VALUES (%s, %s, %s)',
                                       [(exam_id, kind, value) for kind, value in assignments])
            paper_auto_enabled = ensure_exam_paper_enabled(cursor, exam['paper_id'])
            cursor.execute('UPDATE exam_batches SET start_time = %s, end_time = %s WHERE id = %s', (start_time, end_time, batch_id))
            if batch.get('is_default'):
                cursor.execute('UPDATE exams SET start_time = %s, end_time = %s WHERE id = %s', (start_time, end_time, exam_id))
            conn.commit()
            clear_exam_metadata_cache()
            notify_schedule_changed()
            _finish_auto_enabled_paper(exam['paper_id'], paper_auto_enabled)
            flash('批次安排已更新，原有题单与答题记录已保留。', 'success')
        except (ValueError, mysql.connector.Error) as err:
            conn.rollback()
            flash(f'更新批次失败：{err}', 'danger')
        finally:
            cursor.close()
            conn.close()
        return redirect(url_for('admin.admin_exam_detail', exam_id=exam_id, batch_id=batch_id))


    @bp.route('/admin/exams/<int:exam_id>/batches/<int:batch_id>/delete', methods=['POST'])
    @login_required(db_check=True)
    def admin_delete_exam_batch(exam_id, batch_id):
        if session.get('username') != 'admin':
            flash('权限不足', 'danger')
            return redirect(url_for('dashboard'))
        conn = get_db_connection()
        cursor = conn.cursor(dictionary=True)
        try:
            cursor.execute(
                'SELECT * FROM exam_batches WHERE id = %s AND exam_id = %s FOR UPDATE',
                (batch_id, exam_id),
            )
            batch = cursor.fetchone()
            if not batch:
                raise ValueError('批次不存在。')
            if batch.get('status') == 'archived':
                raise ValueError('该批次已经归档。')
            cursor.execute('SELECT status FROM exams WHERE id = %s', (exam_id,))
            exam = cursor.fetchone()
            if not exam or exam.get('status') == 'archived':
                raise ValueError('归档考试不能再删除批次。')
            cursor.execute(
                """
                SELECT (
                    EXISTS(SELECT 1 FROM exam_user_questions WHERE batch_id = %s LIMIT 1)
                    OR EXISTS(SELECT 1 FROM user_responses WHERE batch_id = %s LIMIT 1)
                ) AS started
                """,
                (batch_id, batch_id),
            )
            if (cursor.fetchone() or {}).get('started'):
                cursor.execute("UPDATE exam_batches SET status = 'archived' WHERE id = %s", (batch_id,))
                message = f"批次《{batch['name']}》已有考试数据，已归档而不是删除。"
            else:
                cursor.execute('DELETE FROM exam_batches WHERE id = %s', (batch_id,))
                message = f"批次《{batch['name']}》已删除。"
            conn.commit()
            clear_exam_metadata_cache()
            notify_schedule_changed()
            flash(message, 'success')
        except (ValueError, mysql.connector.Error) as err:
            conn.rollback()
            flash(f'处理批次失败：{err}', 'danger')
        finally:
            cursor.close()
            conn.close()
        return redirect(url_for('admin.admin_exam_detail', exam_id=exam_id))


    @bp.route('/admin/exams/<int:exam_id>/batches/<int:batch_id>/extend', methods=['POST'])
    @login_required(db_check=True)
    def admin_extend_exam_batch(exam_id, batch_id):
        if session.get('username') != 'admin':
            flash('权限不足', 'danger')
            return redirect(url_for('dashboard'))
        try:
            new_end_time = parse_exam_time((request.form.get('end_time') or '').strip())
        except ValueError as err:
            flash(str(err), 'danger')
            return redirect(url_for('admin.admin_exam_detail', exam_id=exam_id, batch_id=batch_id))
        if not new_end_time:
            flash('请选择新的结束时间。', 'danger')
            return redirect(url_for('admin.admin_exam_detail', exam_id=exam_id, batch_id=batch_id))

        conn = get_db_connection()
        cursor = conn.cursor(dictionary=True)
        try:
            cursor.execute(
                'SELECT * FROM exam_batches WHERE id = %s AND exam_id = %s FOR UPDATE',
                (batch_id, exam_id),
            )
            batch = cursor.fetchone()
            if not batch:
                raise ValueError('批次不存在。')
            if batch.get('status') == 'archived':
                raise ValueError('归档批次不能再修改结束时间。')
            cursor.execute('SELECT status, paper_id FROM exams WHERE id = %s', (exam_id,))
            exam = cursor.fetchone()
            if not exam or exam.get('status') == 'archived':
                raise ValueError('归档考试不能再修改结束时间。')
            if batch.get('start_time') and new_end_time <= batch['start_time']:
                raise ValueError('结束时间必须晚于开始时间。')
            if batch.get('end_time') and new_end_time <= batch['end_time']:
                raise ValueError('只能延长结束时间，不能缩短。')
            paper_auto_enabled = ensure_exam_paper_enabled(cursor, exam['paper_id'])
            cursor.execute('UPDATE exam_batches SET end_time = %s WHERE id = %s', (new_end_time, batch_id))
            if batch.get('is_default'):
                cursor.execute('UPDATE exams SET end_time = %s WHERE id = %s', (new_end_time, exam_id))
            conn.commit()
            clear_exam_metadata_cache()
            notify_schedule_changed()
            _finish_auto_enabled_paper(exam['paper_id'], paper_auto_enabled)
            flash(f"批次《{batch['name']}》结束时间已延长。", 'success')
        except (ValueError, mysql.connector.Error) as err:
            conn.rollback()
            flash(f'延长考试时间失败：{err}', 'danger')
        finally:
            cursor.close()
            conn.close()
        return redirect(url_for('admin.admin_exam_detail', exam_id=exam_id, batch_id=batch_id))


    @bp.route('/admin/exams/create', methods=['POST'])
    @login_required(db_check=True)
    def admin_create_exam():
        if session.get('username') != 'admin':
            flash('权限不足', 'danger')
            return redirect(url_for('dashboard'))

        name = (request.form.get('name') or '').strip()
        paper_id = request.form.get('paper_id', type=int)
        question_count = request.form.get('question_count', type=int)
        try:
            raw_plan = request.form.get('question_plan')
            plan = normalize_plan(raw_plan, lambda pid:get_problem_templates_by_paper(pid, enabled_only=False)) if raw_plan else None
            g.exam_question_plan = plan
            if plan:
                paper_id, question_count = plan[0]['paper_id'], plan_count(plan)
        except ValueError as error:
            flash(str(error), 'danger')
            return redirect(url_for('admin.admin_exams'))
        exam_type = (request.form.get('exam_type') or 'normal').strip()
        schedule_later = parse_checkbox(request.form.get('schedule_later'))
        assign_type = (request.form.get('assign_type') or '').strip()
        assign_values = [
            value.strip()
            for value in request.form.getlist('assign_value')
            if value and value.strip()
        ]
        upload_file = request.files.get('student_file')
        batch_name = (request.form.get('batch_name') or '默认批次').strip()
        start_time_raw = (request.form.get('start_time') or '').strip()
        end_time_raw = (request.form.get('end_time') or '').strip()
        seb_required = parse_checkbox(request.form.get('seb_required'))
        seb_config_key_raw = (request.form.get('seb_config_key') or '').strip()
        seb_config_key = normalize_config_key(seb_config_key_raw) if seb_config_key_raw else None

        if seb_config_key_raw and not seb_config_key:
            flash('SEB Config Key 必须是 64 位十六进制字符。', 'danger')
            return redirect(url_for('admin.admin_exams'))

        available_question_count = len(
            get_problem_templates_by_paper(paper_id, enabled_only=False)
        ) if paper_id else 0
        if plan:
            available_question_count = sum(len(row['pool_ids']) for row in plan)
        if not name or not paper_id or not question_count:
            flash('请填写考试名称、选择题库并设置抽题数量。', 'danger')
            return redirect(url_for('admin.admin_exams'))
        if question_count < 1 or question_count > available_question_count:
            flash(f'抽题数量必须在 1 到 {available_question_count} 之间。', 'danger')
            return redirect(url_for('admin.admin_exams'))
        if not schedule_later and assign_type != 'student' and not assign_values:
            flash('请选择分配范围。', 'danger')
            return redirect(url_for('admin.admin_exams'))
        if not schedule_later and assign_type == 'student':
            if not upload_file or upload_file.filename == '':
                flash('请上传包含学号或姓名的 Excel 文件。', 'danger')
                return redirect(url_for('admin.admin_exams'))
            if not allowed_excel_file(upload_file.filename):
                flash('文件格式错误，仅支持 .xlsx。', 'danger')
                return redirect(url_for('admin.admin_exams'))

        try:
            start_time = parse_exam_time(start_time_raw)
            end_time = parse_exam_time(end_time_raw)
        except ValueError as err:
            flash(str(err), 'danger')
            return redirect(url_for('admin.admin_exams'))
        if start_time and end_time and end_time <= start_time:
            flash('结束时间必须晚于开始时间。', 'danger')
            return redirect(url_for('admin.admin_exams'))

        conn = get_db_connection()
        cursor = conn.cursor(dictionary=True)
        paper_auto_enabled = False
        try:
            if not schedule_later and assign_type == 'student':
                _require_roster_preview(cursor, upload_file, 'create_exam')
            paper_auto_enabled = ensure_exam_paper_enabled(cursor, paper_id)
            cursor.execute(
                """
                INSERT INTO exams (
                    name, paper_id, question_count, exam_type, start_time, end_time, status,
                    seb_required, seb_config_key, seb_quit_token, seb_config_mode
                )
                VALUES (%s, %s, %s, %s, %s, %s, 'published', %s, %s, %s, %s)
                """,
                (
                    name,
                    paper_id,
                    question_count,
                    exam_type if exam_type in EXAM_TYPES and (exam_type != 'retake' or not schedule_later) else 'normal',
                    None if schedule_later else start_time,
                    None if schedule_later else end_time,
                    seb_required,
                    seb_config_key,
                    uuid.uuid4().hex,
                    'shared' if request.form.get('seb_config_mode') == 'shared' else 'exam',
                )
            )
            exam_id = cursor.lastrowid
            frozen_question_count = replace_exam_question_pool(cursor, exam_id, paper_id)
            if frozen_question_count < question_count:
                raise ValueError('当前题库可用题目不足，无法创建考试。')

            if schedule_later:
                conn.commit()
                clear_exam_metadata_cache()
                _finish_auto_enabled_paper(paper_id, paper_auto_enabled)
                flash('考试创建成功，请添加批次并设置学生名单。', 'success')
                return redirect(url_for('admin.admin_exam_detail', exam_id=exam_id))

            assignments = []
            missing_rows = []
            matched_ids = set()

            if assign_type == 'student':
                parsed_rows = _parse_exam_import_rows(upload_file)
                if not parsed_rows:
                    conn.rollback()
                    flash('Excel 中没有读取到可用的学号或姓名。', 'danger')
                    return redirect(url_for('admin.admin_exams'))

                seen_identifiers = set()
                for row in parsed_rows:
                    identifier = row['identifier']
                    student_id = row['student_id']
                    student_name = row['student_name']
                    lookup_key = f"{student_id}|{student_name}"
                    if lookup_key in seen_identifiers:
                        continue
                    seen_identifiers.add(lookup_key)

                    matched_user = None
                    match_reason = ''

                    if student_id:
                        cursor.execute(
                            "SELECT id, username, name FROM users WHERE username != 'admin' AND username = %s LIMIT 2",
                            (student_id,)
                        )
                        id_matches = cursor.fetchall()
                        if len(id_matches) == 1:
                            matched_user = id_matches[0]

                    if not matched_user and student_name:
                        cursor.execute(
                            "SELECT id, username, name FROM users WHERE username != 'admin' AND TRIM(name) = %s LIMIT 2",
                            (student_name,)
                        )
                        name_matches = cursor.fetchall()
                        if len(name_matches) == 1:
                            matched_user = name_matches[0]
                        elif len(name_matches) > 1:
                            match_reason = '姓名匹配到多个系统账户'

                    if matched_user:
                        matched_ids.add(int(matched_user['id']))
                    else:
                        if not match_reason:
                            if student_id and student_name:
                                match_reason = '学号和姓名均未找到匹配账户'
                            elif student_id:
                                match_reason = '学号未找到匹配账户'
                            else:
                                match_reason = '姓名未找到匹配账户'
                        missing_rows.append({
                            'row_no': row['row_no'],
                            'identifier': identifier,
                            'name': student_name,
                            'reason': match_reason,
                        })
            else:
                assignments = [(assign_type, assign_value) for assign_value in assign_values]

            if assign_type == 'student':
                if not matched_ids:
                    conn.rollback()
                    return _build_missing_accounts_response(missing_rows, name)
                assignments = [('student', str(user_id)) for user_id in sorted(matched_ids)]

            cursor.executemany(
                """
                INSERT IGNORE INTO exam_assignments (exam_id, assign_type, assign_value)
                VALUES (%s, %s, %s)
                """,
                [(exam_id, item_type, item_value) for item_type, item_value in assignments]
            )
            batch_id, batch_student_count = _create_exam_batch(
                cursor,
                exam_id,
                batch_name,
                start_time,
                end_time,
                assignments,
                is_default=True,
            )
            conn.commit()
            clear_exam_metadata_cache()
            notify_schedule_changed()
            _finish_auto_enabled_paper(paper_id, paper_auto_enabled)
            if assign_type == 'student' and missing_rows:
                flash(f'有 {len(missing_rows)} 行未匹配账户，已按预览结果跳过。', 'warning')
            flash(f'考试创建成功，首个批次已分配 {batch_student_count} 名学生。', 'success')
        except ValueError as err:
            conn.rollback()
            flash(f'创建考试失败：{err}', 'danger')
        except mysql.connector.Error as err:
            conn.rollback()
            flash(f'创建考试失败：{err}', 'danger')
        finally:
            cursor.close()
            conn.close()

        return redirect(url_for('admin.admin_exams'))


    @bp.route('/admin/exams/<int:exam_id>/update', methods=['POST'])
    @login_required(db_check=True)
    def admin_update_exam(exam_id):
        if session.get('username') != 'admin':
            flash('权限不足', 'danger')
            return redirect(url_for('dashboard'))

        existing_exam = get_exam_by_id(exam_id)
        if not existing_exam:
            flash('考试不存在或已被删除。', 'danger')
            return redirect(url_for('admin.admin_exams'))
        if existing_exam.get('status') == 'archived':
            flash('归档考试只允许查看历史数据，不能再编辑。', 'warning')
            return redirect(url_for('admin.admin_exam_detail', exam_id=exam_id))

        name = (request.form.get('name') or '').strip()
        paper_id = request.form.get('paper_id', type=int)
        question_count = request.form.get('question_count', type=int)
        try:
            raw_plan = request.form.get('question_plan')
            prior_plan = existing_exam.get('question_plan')
            if prior_plan and not raw_plan:
                raise ValueError('请刷新页面，加载当前多题库选题方案后保存')
            plan = normalize_plan(raw_plan, lambda pid:get_problem_templates_by_paper(pid, enabled_only=False), prior_plan) if raw_plan else None
            g.exam_question_plan = plan
            if plan:
                paper_id, question_count = plan[0]['paper_id'], plan_count(plan)
        except ValueError as error:
            flash(str(error), 'danger')
            return redirect(url_for('admin.admin_exams'))
        exam_type = (request.form.get('exam_type') or 'normal').strip()
        settings_only = parse_checkbox(request.form.get('settings_only'))
        assign_type = (request.form.get('assign_type') or '').strip()
        assign_values = [
            value.strip()
            for value in request.form.getlist('assign_value')
            if value and value.strip()
        ]
        upload_file = request.files.get('student_file')
        start_time_raw = (request.form.get('start_time') or '').strip()
        end_time_raw = (request.form.get('end_time') or '').strip()
        seb_required = parse_checkbox(request.form.get('seb_required'))
        seb_config_key_raw = (request.form.get('seb_config_key') or '').strip()
        if seb_config_key_raw:
            seb_config_key = normalize_config_key(seb_config_key_raw)
            if not seb_config_key:
                flash('SEB Config Key 必须是 64 位十六进制字符。', 'danger')
                return redirect(url_for('admin.admin_exams', edit_exam_id=exam_id))
        else:
            seb_config_key = existing_exam.get('seb_config_key')
        retire_previous_keys = parse_checkbox(request.form.get('retire_previous_seb_keys'))
        replace_student_assignments = False

        available_question_count = len(
            get_problem_templates_by_paper(paper_id, enabled_only=False)
        ) if paper_id else 0
        if plan:
            available_question_count = sum(len(row['pool_ids']) for row in plan)
        if not name or not paper_id or not question_count:
            flash('请填写考试名称、选择题库并设置抽题数量。', 'danger')
            return redirect(url_for('admin.admin_exams', edit_exam_id=exam_id))
        existing_count = existing_exam.get('question_count')
        if existing_count is None:
            existing_count = get_exam_question_pool_count(exam_id, existing_exam['paper_id'])
        question_fields_unchanged = paper_id == int(existing_exam['paper_id']) and question_count == existing_count
        if question_count < 1 or (question_count > available_question_count and not question_fields_unchanged):
            flash(f'抽题数量必须在 1 到 {available_question_count} 之间。', 'danger')
            return redirect(url_for('admin.admin_exams', edit_exam_id=exam_id))
        if not settings_only and assign_type != 'student' and not assign_values:
            flash('请选择分配范围。', 'danger')
            return redirect(url_for('admin.admin_exams', edit_exam_id=exam_id))
        if not settings_only and assign_type == 'student':
            if upload_file and upload_file.filename:
                if not allowed_excel_file(upload_file.filename):
                    flash('文件格式错误，仅支持 .xlsx。', 'danger')
                    return redirect(url_for('admin.admin_exams', edit_exam_id=exam_id))
                replace_student_assignments = True
            else:
                cursor = None
                conn = get_db_connection()
                cursor = conn.cursor(dictionary=True)
                try:
                    cursor.execute(
                        "SELECT COUNT(*) AS total FROM exam_assignments WHERE exam_id = %s AND assign_type = 'student'",
                        (exam_id,)
                    )
                    has_existing_assignments = (cursor.fetchone() or {}).get('total', 0) > 0
                finally:
                    cursor.close()
                    conn.close()
                if not has_existing_assignments:
                    flash('当前考试没有可保留的学生名单，请上传 Excel 后再保存。', 'danger')
                    return redirect(url_for('admin.admin_exams', edit_exam_id=exam_id))
        elif upload_file and upload_file.filename:
            if not allowed_excel_file(upload_file.filename):
                flash('文件格式错误，仅支持 .xlsx。', 'danger')
                return redirect(url_for('admin.admin_exams', edit_exam_id=exam_id))

        try:
            start_time = parse_exam_time(start_time_raw)
            end_time = parse_exam_time(end_time_raw)
        except ValueError as err:
            flash(str(err), 'danger')
            return redirect(url_for('admin.admin_exams', edit_exam_id=exam_id))
        if start_time and end_time and end_time <= start_time:
            flash('结束时间必须晚于开始时间。', 'danger')
            return redirect(url_for('admin.admin_exams', edit_exam_id=exam_id))

        conn = get_db_connection()
        cursor = conn.cursor(dictionary=True)
        paper_auto_enabled = False
        try:
            cursor.execute('SELECT * FROM exams WHERE id = %s FOR UPDATE', (exam_id,))
            existing_exam = cursor.fetchone()
            if not existing_exam or existing_exam.get('status') == 'archived':
                raise ValueError('考试不存在或已归档。')
            if not seb_config_key_raw:
                seb_config_key = existing_exam.get('seb_config_key')
            retained_keys = rotate_config_keys(existing_exam, seb_config_key, retire_previous_keys)
            paper_auto_enabled = ensure_exam_paper_enabled(cursor, paper_id)
            cursor.execute(
                "SELECT * FROM exam_batches WHERE exam_id = %s AND is_default = TRUE LIMIT 1 FOR UPDATE",
                (exam_id,),
            )
            default_batch = cursor.fetchone()
            if not settings_only and not default_batch:
                raise ValueError('默认批次不存在，请先重新部署以完成数据迁移。')
            if replace_student_assignments:
                _require_roster_preview(cursor, upload_file, 'update_exam', exam_id, default_batch['id'], request.form.get('student_import_mode', 'append'))
            if not settings_only and schedule_restricts_access(default_batch, start_time, end_time) and not parse_checkbox(request.form.get('confirm_time_change')):
                raise ValueError('推迟开始或提前结束可能中断正在作答的学生，请勾选时间调整确认后保存。')
            if assign_type == 'student' and not replace_student_assignments:
                assignment_changed = False
            else:
                # Re-resolve group rules as well: a class can have newly added accounts.
                assignment_changed = True

            old_question_count = existing_exam.get('question_count')
            if old_question_count is None and int(existing_exam['paper_id']) == paper_id:
                old_paper_count = get_exam_question_pool_count(exam_id, paper_id)
                stored_question_count = None if question_count == old_paper_count else question_count
            else:
                stored_question_count = question_count
            question_config_changed = (
                int(existing_exam['paper_id']) != paper_id or
                old_question_count != stored_question_count or
                public_plan(existing_exam.get('question_plan')) != public_plan(plan)
            )
            if question_config_changed:
                cursor.execute(
                    """
                    SELECT (
                        EXISTS(SELECT 1 FROM exam_user_questions WHERE exam_id = %s LIMIT 1)
                        OR EXISTS(SELECT 1 FROM user_responses WHERE exam_id = %s LIMIT 1)
                    ) AS started
                    """,
                    (exam_id, exam_id),
                )
                if (cursor.fetchone() or {}).get('started'):
                    conn.rollback()
                    flash('已有学生进入过答题页面，不能再修改题库或抽题数量；名单、时间和 SEB 配置仍可调整。', 'danger')
                    return redirect(url_for('admin.admin_exams', edit_exam_id=exam_id))

            if question_config_changed:
                cursor.execute('DELETE FROM exam_user_questions WHERE exam_id = %s', (exam_id,))
                frozen_question_count = replace_exam_question_pool(cursor, exam_id, paper_id)
                if frozen_question_count < question_count:
                    raise ValueError('当前题库可用题目不足，无法保存考试。')

            cursor.execute(
                """
                UPDATE exams
                SET name = %s,
                    paper_id = %s,
                    question_count = %s,
                    exam_type = %s,
                    start_time = %s,
                    end_time = %s,
                    status = 'published',
                    seb_required = %s,
                    seb_config_key = %s,
                    seb_previous_config_keys = %s,
                    seb_quit_token = COALESCE(seb_quit_token, %s),
                    seb_config_mode = %s
                WHERE id = %s
                """,
                (
                    name,
                    paper_id,
                    stored_question_count,
                    exam_type if exam_type in EXAM_TYPES else existing_exam['exam_type'],
                    existing_exam.get('start_time') if settings_only else start_time,
                    existing_exam.get('end_time') if settings_only else end_time,
                    seb_required,
                    seb_config_key,
                    retained_keys,
                    uuid.uuid4().hex,
                    (request.form.get('seb_config_mode') if request.form.get('seb_config_mode') in {'shared', 'exam'}
                     else existing_exam.get('seb_config_mode', 'exam')),
                    exam_id,
                )
            )

            if settings_only:
                conn.commit()
                clear_exam_metadata_cache()
                _finish_auto_enabled_paper(paper_id, paper_auto_enabled)
                flash('考试设置已保存。', 'success')
                return redirect(url_for('admin.admin_exam_detail', exam_id=exam_id))

            assignments = []
            missing_rows = []
            matched_ids = set()

            if assign_type == 'student':
                if replace_student_assignments:
                    parsed_rows = _parse_exam_import_rows(upload_file)
                    if not parsed_rows:
                        conn.rollback()
                        flash('Excel 中没有读取到可用的学号或姓名。', 'danger')
                        return redirect(url_for('admin.admin_exams', edit_exam_id=exam_id))

                    seen_identifiers = set()
                    for row in parsed_rows:
                        identifier = row['identifier']
                        student_id = row['student_id']
                        student_name = row['student_name']
                        lookup_key = f"{student_id}|{student_name}"
                        if lookup_key in seen_identifiers:
                            continue
                        seen_identifiers.add(lookup_key)

                        matched_user = None
                        match_reason = ''

                        if student_id:
                            cursor.execute(
                                "SELECT id, username, name FROM users WHERE username != 'admin' AND username = %s LIMIT 2",
                                (student_id,)
                            )
                            id_matches = cursor.fetchall()
                            if len(id_matches) == 1:
                                matched_user = id_matches[0]

                        if not matched_user and student_name:
                            cursor.execute(
                                "SELECT id, username, name FROM users WHERE username != 'admin' AND TRIM(name) = %s LIMIT 2",
                                (student_name,)
                            )
                            name_matches = cursor.fetchall()
                            if len(name_matches) == 1:
                                matched_user = name_matches[0]
                            elif len(name_matches) > 1:
                                match_reason = '姓名匹配到多个系统账户'

                        if matched_user:
                            matched_ids.add(int(matched_user['id']))
                        else:
                            if not match_reason:
                                if student_id and student_name:
                                    match_reason = '学号和姓名均未找到匹配账户'
                                elif student_id:
                                    match_reason = '学号未找到匹配账户'
                                else:
                                    match_reason = '姓名未找到匹配账户'
                            missing_rows.append({
                                'row_no': row['row_no'],
                                'identifier': identifier,
                                'name': student_name,
                                'reason': match_reason,
                            })
                    if request.form.get('student_import_mode', 'append') == 'append':
                        cursor.execute('SELECT user_id FROM exam_batch_students WHERE batch_id = %s AND is_active = TRUE', (default_batch['id'],))
                        matched_ids.update(int(row['user_id']) for row in cursor.fetchall())
                    cursor.execute('DELETE FROM exam_assignments WHERE exam_id = %s', (exam_id,))
                else:
                    cursor.execute(
                        'UPDATE exam_batches SET start_time = %s, end_time = %s WHERE id = %s',
                        (start_time, end_time, default_batch['id']),
                    )
                    conn.commit()
                    clear_exam_metadata_cache()
                    notify_schedule_changed()
                    _finish_auto_enabled_paper(paper_id, paper_auto_enabled)
                    flash('考试更新成功，已保留原有学生名单。', 'success')
                    return redirect(url_for('admin.admin_exams', edit_exam_id=exam_id))
            else:
                cursor.execute('DELETE FROM exam_assignments WHERE exam_id = %s', (exam_id,))
                assignments = [(assign_type, assign_value) for assign_value in assign_values]

            if assign_type == 'student':
                if not matched_ids:
                    conn.rollback()
                    return _build_missing_accounts_response(missing_rows, name)
                assignments = [('student', str(user_id)) for user_id in sorted(matched_ids)]

            cursor.executemany(
                """
                INSERT IGNORE INTO exam_assignments (exam_id, assign_type, assign_value)
                VALUES (%s, %s, %s)
                """,
                [(exam_id, item_type, item_value) for item_type, item_value in assignments]
            )
            cursor.execute(
                'UPDATE exam_batches SET start_time = %s, end_time = %s WHERE id = %s',
                (start_time, end_time, default_batch['id']),
            )
            if assignment_changed:
                _replace_exam_batch_assignments(
                    cursor, exam_id, default_batch['id'], assignments
                )
            conn.commit()
            clear_exam_metadata_cache()
            notify_schedule_changed()
            _finish_auto_enabled_paper(paper_id, paper_auto_enabled)
            if assign_type == 'student' and missing_rows:
                flash(f'有 {len(missing_rows)} 行未匹配账户，已按预览结果跳过。', 'warning')
            flash(f'考试更新成功，已设置 {len(assignments)} 条分配规则。', 'success')
        except (ValueError, mysql.connector.Error) as err:
            conn.rollback()
            flash(f'更新考试失败：{err}', 'danger')
        finally:
            cursor.close()
            conn.close()

        return redirect(url_for('admin.admin_exams', edit_exam_id=exam_id))


    @bp.route('/admin/exams/retake_candidates')
    @login_required
    def admin_retake_candidates():
        if session.get('username') != 'admin':
            flash('权限不足', 'danger')
            return redirect(url_for('dashboard'))

        source_exam_id = request.args.get('source_exam_id', type=int)
        status_filter = (request.args.get('status') or 'incomplete').strip()
        candidates = []
        source_exam = get_exam_by_id(source_exam_id) if source_exam_id else None
        if source_exam:
            conn = get_db_connection()
            cursor = conn.cursor(dictionary=True)
            try:
                total_problems = (
                    source_exam['question_count']
                    if source_exam.get('question_count') is not None
                    else get_exam_question_pool_count(source_exam['id'], source_exam['paper_id'])
                )
                cursor.execute(
                    """
                    SELECT u.id, u.username, u.name, u.class_name, u.major, u.teacher_name,
                           COALESCE(c.completed_count, 0) AS completed_count
                    FROM users u
                    LEFT JOIN (
                        SELECT user_id, COUNT(DISTINCT template_id) AS completed_count
                        FROM (
                            SELECT user_id, template_id, attempt_count
                            FROM user_responses
                            WHERE exam_id = %s
                            GROUP BY user_id, template_id, attempt_count
                            HAVING SUM(CASE WHEN is_correct THEN 1 ELSE 0 END) = COUNT(*)
                        ) good
                        GROUP BY user_id
                    ) c ON c.user_id = u.id
                    WHERE u.username != 'admin'
                      AND EXISTS (
                        SELECT 1
                        FROM exam_batch_students s
                        WHERE s.exam_id = %s AND s.user_id = u.id
                      )
                    HAVING completed_count < %s
                    ORDER BY u.class_name, u.username
                    LIMIT 1000
                    """,
                    (source_exam_id, source_exam_id, total_problems)
                )
                candidates = cursor.fetchall()
            finally:
                cursor.close()
                conn.close()
        elif source_exam_id:
            flash('原考试不存在。', 'danger')

        class_options, major_options, course_options = _get_exam_setup_options()
        return render_template(
            'admin_exams.html',
            exams=get_all_exams(),
            exam_papers=get_exam_papers(include_disabled=True),
            class_options=class_options,
            major_options=major_options,
            course_options=course_options,
            retake_candidates=candidates,
            source_exam=source_exam,
            selected_source_exam_id=source_exam_id,
            status_filter=status_filter,
            format_datetime_local=format_datetime_local
        )
    
    
    @bp.route('/admin/import/students', methods=['POST'])
    @login_required(db_check=True)
    def admin_import_students():
        """管理员批量导入学生（xlsx：学号、姓名、专业、班级、课程号）。"""
        return_to = (request.form.get('return_to') or '').strip()

        def import_redirect():
            if return_to.startswith('/admin/users') and not return_to.startswith('//'):
                return redirect(return_to)
            return redirect(url_for('admin_dashboard'))

        if session.get('username') != 'admin':
            flash('权限不足', 'danger')
            return redirect(url_for('dashboard'))
    
        upload_file = request.files.get('students_file')
        if not upload_file or upload_file.filename == '':
            flash('请先选择要导入的 xlsx 文件', 'danger')
            return import_redirect()
    
        if not allowed_excel_file(upload_file.filename):
            flash('文件格式错误，仅支持 .xlsx', 'danger')
            return import_redirect()
    
        default_teacher_name = (request.form.get('teacher_name') or '').strip()
    
        try:
            workbook = load_workbook(upload_file, read_only=True, data_only=True)
            sheet = workbook.active
    
            raw_rows = []
            for row in sheet.iter_rows(values_only=True):
                student_id = str(row[0]).strip() if len(row) > 0 and row[0] is not None else ''
                student_name = str(row[1]).strip() if len(row) > 1 and row[1] is not None else ''
                major = str(row[2]).strip() if len(row) > 2 and row[2] is not None else ''
                class_name = str(row[3]).strip() if len(row) > 3 and row[3] is not None else ''
                teacher_name = str(row[4]).strip() if len(row) > 4 and row[4] is not None else ''
                if not student_id and not student_name and not major and not class_name and not teacher_name:
                    continue
                raw_rows.append((student_id, student_name, major, class_name, teacher_name))
        except Exception as e:
            flash(f'读取 xlsx 失败：{e}', 'danger')
            return import_redirect()
    
        if not raw_rows:
            flash('未读取到有效数据，请检查文件内容', 'warning')
            return import_redirect()
    
        normalized_rows = raw_rows
        first_id, first_name, first_major, first_class, first_teacher = raw_rows[0]
        if first_id.lower() in {'学号', 'student_id', 'studentid', 'id', '账号', '用户名'}:
            if (first_name.lower() in {'姓名', 'name', '学生姓名'} or not first_name) and \
                    (first_major.lower() in {'专业', 'major', 'major_name'} or not first_major) and \
                    (first_class.lower() in {'班级', 'class', 'class_name'} or not first_class) and \
                    (first_teacher.lower() in {'老师', '教师', '任课老师', '课程号', 'course_number', 'teacher', 'teacher_name'} or not first_teacher):
                normalized_rows = raw_rows[1:]
    
        valid_rows = []
        skipped_rows = 0
        for student_id, student_name, major, class_name, teacher_name in normalized_rows:
            if not student_id:
                skipped_rows += 1
                continue
            teacher_name = teacher_name or default_teacher_name
            valid_rows.append((student_id, student_name or None, major or None, class_name or None, teacher_name or None))
    
        if not valid_rows:
            flash('未找到可导入的学号数据', 'warning')
            return import_redirect()
    
        conn = get_db_connection()
        if not conn:
            flash('数据库连接失败', 'danger')
            return import_redirect()
    
        inserted_count = 0
        updated_count = 0
        cursor = None
        try:
            cursor = conn.cursor()
            for student_id, student_name, major, class_name, teacher_name in valid_rows:
                initial_password = build_initial_password(student_id)
                initial_password_hash = generate_password_hash(initial_password)
                cursor.execute("SELECT id FROM users WHERE username = %s", (student_id,))
                existing = cursor.fetchone()
                if existing:
                    cursor.execute(
                        """
                        UPDATE users
                        SET name = %s,
                            major = %s,
                            class_name = %s,
                            teacher_name = %s,
                            password = %s,
                            password_changed = FALSE
                        WHERE username = %s
                        """,
                        (student_name, major, class_name, teacher_name, initial_password_hash, student_id)
                    )
                    updated_count += 1
                else:
                    cursor.execute(
                        """
                        INSERT INTO users (username, name, major, class_name, teacher_name, password, password_changed, avatar_filename)
                        VALUES (%s, %s, %s, %s, %s, %s, FALSE, %s)
                        """,
                        (student_id, student_name, major, class_name, teacher_name, initial_password_hash, DEFAULT_AVATAR)
                    )
                    inserted_count += 1
    
            conn.commit()
            flash(
                f'导入完成：新增 {inserted_count} 人，更新 {updated_count} 人，跳过 {skipped_rows} 行。'
                f'初始密码已按“@ncst+学号后四位”自动设置。',
                'success'
            )
        except Exception as e:
            conn.rollback()
            flash(f'导入失败：{e}', 'danger')
        finally:
            if cursor:
                cursor.close()
            conn.close()
    
        return import_redirect()
    
    
    @bp.route('/admin/export/all-student-analytics')
    @login_required
    def admin_export_all_student_analytics():
        """导出所有学生完整答题分析 Excel。"""
        if session.get('username') != 'admin':
            flash('权限不足', 'danger')
            return redirect(url_for('dashboard'))

        selected_exam_id = request.args.get('exam_id', type=int)
        selected_exam = get_exam_by_id(selected_exam_id) if selected_exam_id else None
        if selected_exam_id and not selected_exam:
            flash('考试不存在，无法导出答题数据。', 'danger')
            return redirect(url_for('admin.admin_exams'))

        if selected_exam:
            # The exam export is a single grading sheet. Keep the legacy
            # paper/practice export below for callers without an exam scope.
            batch_id = None
            try:
                if request.args.get('batch_id'):
                    batch_id = int(request.args['batch_id'])
                    if batch_id <= 0:
                        raise ValueError('批次编号无效')
                analysis = request.args.get('analysis') == '1'
                if analysis:
                    bundle = exam_result_export_service.load_analysis(get_db_connection, selected_exam, batch_id)
                    payload = exam_result_export_service.analysis_workbook_bytes(bundle)
                else:
                    results = exam_result_export_service.load_results(get_db_connection, selected_exam, batch_id)
                    payload = exam_result_export_service.workbook_bytes(results)
            except ValueError as error:
                flash(str(error), 'warning')
                return redirect(url_for('admin.admin_exam_detail', exam_id=selected_exam_id, batch_id=batch_id))
            scope_name = f'batch_{batch_id}' if batch_id is not None else 'all_batches'
            export_kind = 'analysis' if analysis else 'scores'
            filename = f"exam_{selected_exam_id}_{scope_name}_{export_kind}_{datetime.now().strftime('%Y%m%d_%H%M%S')}.xlsx"
            response = Response(payload, mimetype='application/vnd.openxmlformats-officedocument.spreadsheetml.sheet')
            response.headers['Content-Disposition'] = f'attachment; filename={filename}'
            response.headers['Cache-Control'] = 'no-store'
            return response

        if selected_exam:
            selected_paper_id = selected_exam['paper_id']
            display_mapping = get_problem_display_info(selected_paper_id, enabled_only=False)
            response_filter = " AND ur.exam_id = %s"
            response_params = [selected_exam_id]
        else:
            selected_paper_id = resolve_selected_exam_paper_id(
                request.args.get('paper_id', type=int),
                include_disabled_for_admin=True
            )
            display_mapping = get_problem_display_info(selected_paper_id, enabled_only=True)
            response_filter, response_params = build_enabled_paper_filter('ur', selected_paper_id)

        problem_items = sorted(display_mapping.values(), key=lambda item: item['display_number'])
        total_problems = len(problem_items)
        status = (request.args.get('status') or '').strip()
        keyword = (request.args.get('keyword') or '').strip()
        class_name = (request.args.get('class_name') or '').strip()
        major = (request.args.get('major') or '').strip()
        teacher_name = (request.args.get('teacher_name') or '').strip()
        status_filter_requested = not selected_exam and status in {'completed', 'incomplete'}
        has_student_filter = bool(keyword or class_name or major or teacher_name)
        if status_filter_requested and not has_student_filter:
            flash('请先筛选学生后再导出。', 'warning')
            return redirect(url_for('admin_students_by_status', status=status, paper_id=selected_paper_id))

        filtered_export = status_filter_requested
        selected_students = None
        selected_user_ids = []

        if filtered_export:
            selected_students = get_students_by_completion(
                completed=(status == 'completed'),
                paper_id=selected_paper_id,
                filters={
                    'keyword': keyword,
                    'class_name': class_name,
                    'major': major,
                    'teacher_name': teacher_name,
                }
            )
            selected_user_ids = [student['id'] for student in selected_students]

        conn = get_db_connection()
        cursor = conn.cursor(dictionary=True)
        try:
            if selected_students is not None:
                students = selected_students
            elif selected_exam:
                cursor.execute("""
                    SELECT DISTINCT u.id, u.username, u.name, u.major, u.class_name, u.teacher_name,
                           u.exam_start_time, u.exam_end_time, u.completed_at, u.created_at
                    FROM users u
                    WHERE u.username != 'admin'
                      AND EXISTS (
                        SELECT 1
                        FROM exam_batch_students s
                        WHERE s.exam_id = %s AND s.user_id = u.id
                      )
                    ORDER BY COALESCE(NULLIF(TRIM(u.teacher_name), ''), '未分配') ASC,
                             COALESCE(NULLIF(TRIM(u.class_name), ''), '未分班') ASC,
                             u.username ASC
                """, (selected_exam_id,))
                students = cursor.fetchall()
            else:
                cursor.execute("""
                    SELECT id, username, name, major, class_name, teacher_name, exam_start_time, exam_end_time,
                           completed_at, created_at
                    FROM users
                    WHERE username != 'admin'
                    ORDER BY COALESCE(NULLIF(TRIM(teacher_name), ''), '未分配') ASC,
                             COALESCE(NULLIF(TRIM(class_name), ''), '未分班') ASC,
                             username ASC
                """)
                students = cursor.fetchall()

            user_filter_sql = ""
            user_filter_params = []
            if selected_exam:
                selected_user_ids = [student['id'] for student in students]

            if selected_exam or filtered_export:
                if selected_user_ids:
                    user_placeholders = ', '.join(['%s'] * len(selected_user_ids))
                    user_filter_sql = f" AND ur.user_id IN ({user_placeholders})"
                    user_filter_params = selected_user_ids
                else:
                    user_filter_sql = " AND 1 = 0"

            cursor.execute(f"""
                WITH attempt_summary AS (
                    SELECT
                        ur.user_id,
                        ur.template_id,
                        ur.attempt_count,
                        COUNT(*) AS answer_rows,
                        SUM(CASE WHEN ur.is_correct THEN 1 ELSE 0 END) AS correct_rows,
                        CASE WHEN SUM(CASE WHEN ur.is_correct THEN 1 ELSE 0 END) = COUNT(*) THEN 1 ELSE 0 END AS is_fully_correct,
                        MAX(ur.time_taken) AS time_taken,
                        MAX(COALESCE(ur.switch_count, 0)) AS switch_count,
                        MAX(ur.response_time) AS last_response_time
                    FROM user_responses ur
                    WHERE 1 = 1 {response_filter} {user_filter_sql}
                    GROUP BY ur.user_id, ur.template_id, ur.attempt_count
                )
                SELECT
                    user_id,
                    template_id,
                    COUNT(*) AS total_attempts,
                    SUM(is_fully_correct) AS correct_attempts,
                    MAX(is_fully_correct) AS is_completed,
                    MIN(CASE WHEN is_fully_correct = 1 THEN attempt_count ELSE NULL END) AS attempts_to_correct,
                    SUM(time_taken) AS total_time_spent,
                    SUM(switch_count) AS total_switch_count,
                    MAX(last_response_time) AS last_response_time,
                    SUM(CASE WHEN is_fully_correct = 0 THEN 1 ELSE 0 END) AS wrong_attempts
                FROM attempt_summary
                GROUP BY user_id, template_id
            """, response_params + user_filter_params)
            per_problem_rows = cursor.fetchall()

            per_student_problem = {
                (row['user_id'], row['template_id']): row
                for row in per_problem_rows
            }

            cursor.execute(f"""
                WITH attempt_summary AS (
                    SELECT
                        ur.user_id,
                        ur.template_id,
                        ur.attempt_count,
                        COUNT(*) AS answer_rows,
                        SUM(CASE WHEN ur.is_correct THEN 1 ELSE 0 END) AS correct_rows,
                        CASE WHEN SUM(CASE WHEN ur.is_correct THEN 1 ELSE 0 END) = COUNT(*) THEN 1 ELSE 0 END AS is_fully_correct,
                        MAX(ur.time_taken) AS time_taken,
                        MAX(COALESCE(ur.switch_count, 0)) AS switch_count,
                        MAX(ur.response_time) AS last_response_time
                    FROM user_responses ur
                    WHERE 1 = 1 {response_filter} {user_filter_sql}
                    GROUP BY ur.user_id, ur.template_id, ur.attempt_count
                )
                SELECT
                    user_id,
                    COUNT(*) AS total_attempts,
                    SUM(is_fully_correct) AS correct_attempts,
                    COUNT(DISTINCT CASE WHEN is_fully_correct = 1 THEN template_id ELSE NULL END) AS completed_problem_count,
                    SUM(time_taken) AS total_time_spent,
                    SUM(switch_count) AS total_switch_count,
                    MAX(last_response_time) AS last_response_time
                FROM attempt_summary
                GROUP BY user_id
            """, response_params + user_filter_params)
            summary_rows = {row['user_id']: row for row in cursor.fetchall()}

            cursor.execute(f"""
                SELECT
                    ur.user_id,
                    ur.template_id,
                    ur.attempt_count,
                    ur.answer_index,
                    ur.user_answer,
                    ur.correct_answer,
                    ur.problem_text,
                    ur.is_correct,
                    ur.error_type,
                    ur.time_taken,
                    COALESCE(ur.switch_count, 0) AS switch_count,
                    ur.response_time
                FROM user_responses ur
                JOIN users u ON u.id = ur.user_id
                WHERE u.username != 'admin' {response_filter} {user_filter_sql}
                ORDER BY COALESCE(NULLIF(TRIM(u.teacher_name), ''), '未分配') ASC,
                         COALESCE(NULLIF(TRIM(u.class_name), ''), '未分班') ASC,
                         u.username ASC,
                         ur.template_id ASC,
                         ur.attempt_count ASC,
                         ur.answer_index ASC
            """, response_params + user_filter_params)
            raw_rows = cursor.fetchall()
        finally:
            cursor.close()
            conn.close()

        def as_float(value):
            if value is None:
                return 0
            return float(value)

        def fmt_dt(value):
            return value.strftime('%Y-%m-%d %H:%M:%S') if value else ''

        wb = Workbook()
        summary_ws = wb.active
        summary_ws.title = '学生汇总宽表'
        detail_ws = wb.create_sheet('逐题明细长表')
        raw_ws = wb.create_sheet('原始答题记录')

        header_fill = PatternFill('solid', fgColor='1F4E78')
        header_font = Font(color='FFFFFF', bold=True)
        center = Alignment(horizontal='center', vertical='center', wrap_text=True)

        base_headers = [
            '课程号', '班级', '专业', '学号', '姓名',
            '开考时间', '结束时间', '完成时间',
            '答对题数', '总题数', '完成率(%)',
            '答题次数', '答对次数', '总体正确率(%)',
            '累计用时(秒)', '切屏次数'
        ]
        problem_headers = []
        for item in problem_items:
            prefix = f"第{item['display_number']}题"
            problem_headers.extend([
                f'{prefix}-答题次数',
                f'{prefix}-是否完成',
                f'{prefix}-答对次数',
                f'{prefix}-错误次数',
                f'{prefix}-首次答对第几次',
                f'{prefix}-累计时长(秒)',
                f'{prefix}-切屏次数',
                f'{prefix}-最后答题时间',
            ])
        summary_ws.append(base_headers + problem_headers)

        for student in students:
            summary = summary_rows.get(student['id'], {})
            completed_count = int(summary.get('completed_problem_count') or 0)
            total_attempts = int(summary.get('total_attempts') or 0)
            correct_attempts = int(summary.get('correct_attempts') or 0)
            completion_rate = round(completed_count / total_problems * 100, 1) if total_problems else 0
            overall_rate = round(correct_attempts / total_attempts * 100, 1) if total_attempts else 0
            start_time_value = selected_exam.get('start_time') if selected_exam else student.get('exam_start_time')
            end_time_value = selected_exam.get('end_time') if selected_exam else student.get('exam_end_time')
            completed_at_value = (
                summary.get('last_response_time')
                if selected_exam and total_problems and completed_count >= total_problems
                else student.get('completed_at')
            )
            row = [
                student.get('teacher_name') or '未分配',
                student.get('class_name') or '未分班',
                student.get('major') or '未设置专业',
                student.get('username') or '',
                student.get('name') or '',
                fmt_dt(start_time_value),
                fmt_dt(end_time_value),
                fmt_dt(completed_at_value),
                completed_count,
                total_problems,
                completion_rate,
                total_attempts,
                correct_attempts,
                overall_rate,
                round(as_float(summary.get('total_time_spent')), 1),
                int(summary.get('total_switch_count') or 0),
            ]
            for item in problem_items:
                stat = per_student_problem.get((student['id'], item['actual_id']), {})
                attempts = int(stat.get('total_attempts') or 0)
                completed_flag = bool(stat.get('is_completed'))
                row.extend([
                    attempts,
                    '是' if completed_flag else '否',
                    int(stat.get('correct_attempts') or 0),
                    int(stat.get('wrong_attempts') or 0),
                    stat.get('attempts_to_correct') or '',
                    round(as_float(stat.get('total_time_spent')), 1),
                    int(stat.get('total_switch_count') or 0),
                    fmt_dt(stat.get('last_response_time')),
                ])
            summary_ws.append(row)

        detail_ws.append([
            '课程号', '班级', '专业', '学号', '姓名',
            '题号', '题目名称', '答题次数', '是否完成', '答对次数', '错误次数',
            '首次答对第几次', '累计时长(秒)', '切屏次数', '最后答题时间'
        ])
        problem_name_by_id = {item['actual_id']: item['template_name'] for item in problem_items}
        problem_no_by_id = {item['actual_id']: item['display_number'] for item in problem_items}
        student_username_by_id = {student['id']: student.get('username') or '' for student in students}
        for student in students:
            for item in problem_items:
                stat = per_student_problem.get((student['id'], item['actual_id']), {})
                detail_ws.append([
                    student.get('teacher_name') or '未分配',
                    student.get('class_name') or '未分班',
                    student.get('major') or '未设置专业',
                    student.get('username') or '',
                    student.get('name') or '',
                    item['display_number'],
                    item['template_name'],
                    int(stat.get('total_attempts') or 0),
                    '是' if stat.get('is_completed') else '否',
                    int(stat.get('correct_attempts') or 0),
                    int(stat.get('wrong_attempts') or 0),
                    stat.get('attempts_to_correct') or '',
                    round(as_float(stat.get('total_time_spent')), 1),
                    int(stat.get('total_switch_count') or 0),
                    fmt_dt(stat.get('last_response_time')),
                ])

        raw_ws.append([
            '学号', '题号', '题目名称', '尝试次数', '答案序号', '学生答案', '正确答案',
            '是否正确', '错误类型', '本次用时(秒)', '本次切屏次数', '提交时间'
        ])
        for row in raw_rows:
            raw_ws.append([
                student_username_by_id.get(row['user_id'], ''),
                problem_no_by_id.get(row['template_id'], row['template_id']),
                problem_name_by_id.get(row['template_id'], ''),
                row.get('attempt_count') or 0,
                (row.get('answer_index') or 0) + 1,
                selection_labels(row['user_answer']) if 'data-choice-question=' in (row.get('problem_text') or '') else row.get('user_answer'),
                selection_labels(row['correct_answer']) if 'data-choice-question=' in (row.get('problem_text') or '') else row.get('correct_answer'),
                '是' if row.get('is_correct') else '否',
                row.get('error_type') or '',
                round(as_float(row.get('time_taken')), 1),
                int(row.get('switch_count') or 0),
                fmt_dt(row.get('response_time')),
            ])

        for ws in wb.worksheets:
            ws.freeze_panes = 'A2'
            for cell in ws[1]:
                cell.fill = header_fill
                cell.font = header_font
                cell.alignment = center
            for column_cells in ws.columns:
                column_letter = get_column_letter(column_cells[0].column)
                max_length = max(len(str(cell.value)) if cell.value is not None else 0 for cell in column_cells[:200])
                ws.column_dimensions[column_letter].width = min(max(max_length + 2, 10), 24)

        output = io.BytesIO()
        wb.save(output)
        output.seek(0)

        if selected_exam:
            safe_exam_name = re.sub(r'[^A-Za-z0-9_-]+', '_', selected_exam.get('name') or '').strip('_')
            filename_prefix = f"exam_{selected_exam_id}_{safe_exam_name or 'student_answer_analytics'}"
        else:
            filename_prefix = f"{status}_filtered_student_answer_analytics" if filtered_export else "all_student_answer_analytics"
        filename = f"{filename_prefix}_{datetime.now().strftime('%Y%m%d_%H%M%S')}.xlsx"
        response = Response(
            output.getvalue(),
            mimetype='application/vnd.openxmlformats-officedocument.spreadsheetml.sheet'
        )
        response.headers['Content-Disposition'] = f'attachment; filename={filename}'
        return response


    @bp.route('/admin/exams/<int:exam_id>/delete', methods=['POST'])
    @login_required(db_check=True)
    def admin_delete_exam(exam_id):
        if session.get('username') != 'admin':
            flash('权限不足', 'danger')
            return redirect(url_for('dashboard'))

        conn = get_db_connection()
        cursor = conn.cursor(dictionary=True)
        try:
            cursor.execute('SELECT name FROM exams WHERE id = %s FOR UPDATE', (exam_id,))
            exam = cursor.fetchone()
            if not exam:
                flash('考试不存在或已被删除。', 'warning')
                return redirect(url_for('admin.admin_exams'))

            cursor.execute(
                """
                SELECT (
                    EXISTS(SELECT 1 FROM exam_user_questions WHERE exam_id = %s LIMIT 1)
                    OR EXISTS(SELECT 1 FROM user_responses WHERE exam_id = %s LIMIT 1)
                ) AS started
                """,
                (exam_id, exam_id),
            )
            if (cursor.fetchone() or {}).get('started'):
                cursor.execute("UPDATE exams SET status = 'archived' WHERE id = %s", (exam_id,))
                cursor.execute("UPDATE exam_batches SET status = 'archived' WHERE exam_id = %s", (exam_id,))
                message = f"考试《{exam['name']}》已有考试数据，已归档并保留全部成绩。"
            else:
                cursor.execute('DELETE FROM exam_assignments WHERE exam_id = %s', (exam_id,))
                cursor.execute('DELETE FROM exam_question_pool WHERE exam_id = %s', (exam_id,))
                cursor.execute('DELETE FROM exams WHERE id = %s', (exam_id,))
                message = f"考试《{exam['name']}》已删除。"
            conn.commit()
            clear_exam_metadata_cache()
            notify_schedule_changed()
            flash(message, 'success')
        except mysql.connector.Error as err:
            conn.rollback()
            flash(f'删除考试失败：{err}', 'danger')
        finally:
            cursor.close()
            conn.close()

        return redirect(url_for('admin.admin_exams'))
    

    @bp.route('/admin/export/best-exam-scores')
    @login_required
    def admin_export_best_exam_scores():
        """导出当前开启题库中的学生最高答对题数。"""
        if session.get('username') != 'admin':
            flash('权限不足', 'danger')
            return redirect(url_for('dashboard'))

        enabled_papers = get_enabled_exam_papers()
        if not enabled_papers:
            flash('当前没有开启的题库，无法导出最高成绩。', 'warning')
            return redirect(url_for('admin_dashboard'))

        paper_ids = [paper['id'] for paper in enabled_papers]
        paper_by_id = {paper['id']: paper for paper in enabled_papers}
        placeholders = ', '.join(['%s'] * len(paper_ids))

        conn = get_db_connection()
        cursor = conn.cursor(dictionary=True)
        try:
            cursor.execute("""
                SELECT id, username, name, major, class_name, teacher_name
                FROM users
                WHERE username != 'admin'
                ORDER BY COALESCE(NULLIF(TRIM(teacher_name), ''), '未分配') ASC,
                         COALESCE(NULLIF(TRIM(class_name), ''), '未分班') ASC,
                         username ASC
            """)
            students = cursor.fetchall()

            cursor.execute(f"""
                SELECT paper_id, COUNT(*) AS total_problems
                FROM problem_templates
                WHERE paper_id IN ({placeholders})
                  AND COALESCE(status, 'active') = 'active'
                GROUP BY paper_id
            """, paper_ids)
            total_problem_by_paper = {
                row['paper_id']: int(row.get('total_problems') or 0)
                for row in cursor.fetchall()
            }

            cursor.execute(f"""
                WITH attempt_summary AS (
                    SELECT
                        ur.user_id,
                        COALESCE(ur.paper_id, pt.paper_id) AS response_paper_id,
                        ur.template_id,
                        ur.attempt_count,
                        CASE WHEN SUM(CASE WHEN ur.is_correct THEN 1 ELSE 0 END) = COUNT(*) THEN 1 ELSE 0 END AS is_fully_correct
                    FROM user_responses ur
                    JOIN problem_templates pt ON pt.id = ur.template_id
                    WHERE COALESCE(ur.paper_id, pt.paper_id) IN ({placeholders})
                    GROUP BY ur.user_id, response_paper_id, ur.template_id, ur.attempt_count
                ),
                template_summary AS (
                    SELECT
                        user_id,
                        response_paper_id,
                        template_id,
                        MAX(is_fully_correct) AS template_correct
                    FROM attempt_summary
                    GROUP BY user_id, response_paper_id, template_id
                )
                SELECT
                    user_id,
                    response_paper_id AS paper_id,
                    SUM(template_correct) AS correct_count
                FROM template_summary
                GROUP BY user_id, response_paper_id
            """, paper_ids)
            score_rows = cursor.fetchall()
        finally:
            cursor.close()
            conn.close()

        score_by_user_paper = {
            (row['user_id'], row['paper_id']): int(row.get('correct_count') or 0)
            for row in score_rows
        }

        wb = Workbook()
        summary_ws = wb.active
        summary_ws.title = '最高成绩汇总'

        header_fill = PatternFill('solid', fgColor='1F4E78')
        header_font = Font(color='FFFFFF', bold=True)
        center = Alignment(horizontal='center', vertical='center', wrap_text=True)

        paper_headers = [paper['name'] for paper in enabled_papers]
        summary_ws.append(
            ['课程号', '班级', '专业', '学号', '姓名']
            + paper_headers
            + ['最高得分', '最高得分题库']
        )

        for student in students:
            paper_scores = []
            best_score = 0
            best_paper_name = ''
            for paper in enabled_papers:
                score = score_by_user_paper.get((student['id'], paper['id']), 0)
                paper_scores.append(score)
                if score > best_score:
                    best_score = score
                    best_paper_name = paper['name']

            summary_ws.append([
                student.get('teacher_name') or '未分配',
                student.get('class_name') or '未分班',
                student.get('major') or '未设置专业',
                student.get('username') or '',
                student.get('name') or '',
            ] + paper_scores + [best_score, best_paper_name])

        info_ws = wb.create_sheet('题库信息')
        info_ws.append(['题库名称', '题目总数'])
        for paper_id in paper_ids:
            info_ws.append([
                paper_by_id[paper_id]['name'],
                total_problem_by_paper.get(paper_id, 0)
            ])

        for ws in wb.worksheets:
            ws.freeze_panes = 'A2'
            for cell in ws[1]:
                cell.fill = header_fill
                cell.font = header_font
                cell.alignment = center
            for column_cells in ws.columns:
                column_letter = get_column_letter(column_cells[0].column)
                max_length = max(len(str(cell.value)) if cell.value is not None else 0 for cell in column_cells[:200])
                ws.column_dimensions[column_letter].width = min(max(max_length + 2, 10), 24)

        output = io.BytesIO()
        wb.save(output)
        output.seek(0)

        filename_prefix = "best_scores_enabled_papers"
        filename = f"{filename_prefix}_{datetime.now().strftime('%Y%m%d_%H%M%S')}.xlsx"
        response = Response(
            output.getvalue(),
            mimetype='application/vnd.openxmlformats-officedocument.spreadsheetml.sheet'
        )
        response.headers['Content-Disposition'] = f'attachment; filename={filename}'
        return response
    
    

    @bp.route('/admin/image_manager')
    @login_required
    def admin_image_manager():
        """图片管理页面"""
        if session.get('username') != 'admin':
            flash('权限不足', 'danger')
            return redirect(url_for('dashboard'))
    
        import os
        from datetime import datetime
    
        images = []
        images_path = os.path.join(app.root_path, 'static', 'images')
    
        if os.path.exists(images_path):
            for filename in os.listdir(images_path):
                if allowed_file(filename):
                    file_path = os.path.join(images_path, filename)
                    file_stat = os.stat(file_path)
                    images.append({
                        'filename': filename,
                        'size': round(file_stat.st_size / 1024, 1),  # KB
                        'modified': datetime.fromtimestamp(file_stat.st_mtime).strftime('%Y-%m-%d %H:%M')
                    })
    
        return render_template('admin_image_manager.html', images=images)
    
    
    @bp.route('/admin/delete_image/<filename>')
    @login_required(db_check=True)
    def admin_delete_image(filename):
        """删除图片"""
        if session.get('username') != 'admin':
            flash('权限不足', 'danger')
            return redirect(url_for('dashboard'))
    
        import os
        from werkzeug.utils import secure_filename
    
        # 安全检查
        filename = secure_filename(filename)
        image_path = os.path.join(app.root_path, 'static', 'images', filename)
    
        if os.path.exists(image_path):
            try:
                # 检查是否有题目在使用这个图片
                conn = get_db_connection()
                cursor = conn.cursor(dictionary=True)
                cursor.execute("SELECT id, template_name FROM problem_templates WHERE image_filename = %s", (filename,))
                using_templates = cursor.fetchall()
                cursor.close()
                conn.close()
    
                if using_templates:
                    template_names = [t['template_name'] for t in using_templates]
                    flash(f'无法删除图片，以下题目正在使用：{", ".join(template_names)}', 'danger')
                else:
                    os.remove(image_path)
                    flash('图片删除成功！', 'success')
            except Exception as e:
                print(f"删除图片失败: {str(e)}")
                flash(f'删除图片失败: {str(e)}', 'danger')
        else:
            flash('图片不存在', 'danger')
    
        return redirect(url_for('admin_image_manager'))

    return bp




