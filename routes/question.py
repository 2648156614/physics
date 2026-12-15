from services.choice_question_service import choice_definition, validate_choice_stem
import os
import re
from html import escape
from urllib.parse import quote

from flask import Blueprint, abort, send_from_directory

from services.exam_paper_service import paper_has_unfinished_exam


def build_problem_image_html(image_filename, template_name):
    url_filename = quote(image_filename or '')
    safe_title = escape(template_name or '题目图片', quote=True)
    cache_version = get_image_cache_version(image_filename)
    version_suffix = f'?v={cache_version}' if cache_version else ''
    return (
        f'<div class="text-center mb-3">'
        f'<img src="/problem_image/{url_filename}{version_suffix}" alt="{safe_title}" class="problem-image img-fluid">'
        f'<div class="image-caption text-muted">图：{safe_title}</div>'
        f'</div>'
    )


def get_image_cache_version(image_filename):
    if not image_filename:
        return ''
    image_path = os.path.join(get_upload_folder_path(), image_filename)
    try:
        return str(int(os.path.getmtime(image_path)))
    except OSError:
        return ''


def strip_problem_image_html(problem_text):
    if not problem_text:
        return problem_text

    image_block_pattern = re.compile(
        r'^\s*'
        r'(?:<div\s+class=["\']text-center\s+mb-3["\']>\s*'
        r'<img\b[^>]*\bclass=["\'][^"\']*problem-image[^"\']*["\'][^>]*>\s*'
        r'(?:<div\s+class=["\']image-caption\s+text-muted["\']>.*?</div>\s*)?'
        r'</div>\s*)+'
        r'(?:</div>\s*)*',
        re.IGNORECASE | re.DOTALL
    )
    return image_block_pattern.sub('', problem_text, count=1).lstrip()


def delete_image_file_if_unused(cursor, image_filename, current_template_id=None):
    if not image_filename:
        return False

    query = "SELECT COUNT(*) AS usage_count FROM problem_templates WHERE image_filename = %s"
    params = [image_filename]
    if current_template_id is not None:
        query += " AND id != %s"
        params.append(current_template_id)
    cursor.execute(query, params)
    usage = cursor.fetchone() or {}
    if int(usage.get('usage_count') or 0) > 0:
        return False

    image_path = os.path.join(get_upload_folder_path(), image_filename)
    if os.path.exists(image_path):
        os.remove(image_path)
        return True
    return False


def create_question_blueprint(deps):
    globals().update(deps)
    bp = Blueprint('question', __name__)

    def _paper_has_started_exam(paper_id):
        if not paper_id:
            return False
        conn = get_db_connection()
        cursor = conn.cursor(dictionary=True)
        try:
            cursor.execute(
                """
                SELECT EXISTS(
                    SELECT 1
                    FROM exams e
                    WHERE e.paper_id = %s AND e.status IN ('published', 'archived')
                      AND (
                          EXISTS(SELECT 1 FROM exam_user_questions q WHERE q.exam_id = e.id LIMIT 1)
                          OR EXISTS(SELECT 1 FROM user_responses r WHERE r.exam_id = e.id LIMIT 1)
                      )
                    LIMIT 1
                ) AS locked
                """,
                (paper_id,),
            )
            return bool((cursor.fetchone() or {}).get('locked'))
        finally:
            cursor.close()
            conn.close()


    def _reject_locked_paper_change(paper_ids):
        if any(_paper_has_started_exam(paper_id) for paper_id in set(paper_ids) if paper_id):
            flash('该题库已有学生进入考试，为保证所有学生题目范围一致，不能再增删、移动或修改题目。', 'danger')
            return True
        return False

    def _template_is_referenced(cursor, template_id):
        cursor.execute(
            """
            SELECT (
                EXISTS(SELECT 1 FROM exam_question_pool WHERE template_id = %s LIMIT 1)
                OR EXISTS(SELECT 1 FROM exam_user_questions WHERE template_id = %s LIMIT 1)
                OR EXISTS(SELECT 1 FROM user_responses WHERE template_id = %s LIMIT 1)
            ) AS referenced
            """,
            (template_id, template_id, template_id),
        )
        return bool((cursor.fetchone() or {}).get('referenced'))

    def _choice_form_strategy():
        kind = request.form.get('question_type', 'calculation')
        if kind == 'calculation':
            return None
        if kind not in ('single_choice', 'multiple_choice'):
            raise ValueError('题型无效')
        count = request.form.get('choice_count', type=int)
        if count is None or not 2 <= count <= 8:
            raise ValueError('选项数量须为 2～8')
        stem = request.form.get('problem_text', '').strip()
        image = request.files.get('problem_image')
        if not stem and not (image and image.filename) and not request.form.get('current_image'):
            raise ValueError('请填写题干文字或上传题干图片')
        if len(request.form.get('problem_text', '').encode('utf-8')) > 20000:
            raise ValueError('选择题题干过长，请缩短文字或使用图片')
        options = []
        for i in range(1, count + 1):
            filename = request.form.get(f'choice_image_existing_{i}', '')
            upload = request.files.get(f'choice_image_{i}')
            if upload and upload.filename:
                filename = save_uploaded_file(upload)
                if not filename:
                    raise ValueError('选项图片上传失败，请检查图片格式')
            options.append(dict(id=i, text=request.form.get(f'choice_text_{i}', '').strip(), image_filename=filename))
        try:
            answers = [int(value) for value in request.form.getlist('choice_correct')]
        except ValueError:
            raise ValueError('正确选项格式无效')
        definition = dict(mode='choice_v1', question_type=kind, options=options, correct_ids=answers)
        # A whole-question image already contains the option contents. Keep stable
        # option IDs for grading without requiring the teacher to transcribe it.
        if all(not o['text'] and not o['image_filename'] for o in options) and (
                stem or (image and image.filename) or request.form.get('current_image')):
            definition['options_in_stem'] = True
        choice_definition(definition)
        return json.dumps(definition, ensure_ascii=False)

    @bp.route('/problem_image/<path:filename>')
    def problem_image_file(filename):
        if not filename or filename != os.path.basename(filename) or not allowed_file(filename):
            abort(404)
        response = send_from_directory(get_upload_folder_path(), filename, max_age=0)
        response.headers['Cache-Control'] = 'no-cache, must-revalidate'
        return response

    @bp.route('/admin/exam_papers', methods=['POST'])
    @login_required(db_check=True)
    def admin_create_exam_paper():
        if session.get('username') != 'admin':
            flash('权限不足', 'danger')
            return redirect(url_for('dashboard'))
        name = (request.form.get('name') or '').strip()
        description = (request.form.get('description') or '').strip()
        is_enabled = request.form.get('is_enabled') == '1'
        if not name:
            flash('题库名称不能为空', 'danger')
            return redirect(url_for('admin_manage_problems', action='create'))
        new_paper_id = None
        conn = get_db_connection()
        cursor = conn.cursor()
        try:
            cursor.execute("INSERT INTO exam_papers (name, description, is_enabled) VALUES (%s, %s, %s)", (name, description or None, is_enabled))
            new_paper_id = cursor.lastrowid
            conn.commit()
            clear_exam_metadata_cache()
            if is_enabled:
                schedule_exam_paper_prewarm(new_paper_id)
            flash('题库创建成功', 'success')
        except mysql.connector.Error as err:
            conn.rollback()
            new_paper_id = None
            flash(f'题库创建失败：{err}', 'danger')
        finally:
            cursor.close()
            conn.close()
        if new_paper_id is not None:
            return redirect(url_for('admin_manage_problems', paper_id=new_paper_id))
        return redirect(url_for('admin_manage_problems'))
    
    
    @bp.route('/admin/exam_papers/<int:paper_id>/toggle', methods=['POST'])
    @login_required(db_check=True)
    def admin_toggle_exam_paper(paper_id):
        if session.get('username') != 'admin':
            flash('权限不足', 'danger')
            return redirect(url_for('dashboard'))
        conn = get_db_connection()
        cursor = conn.cursor(dictionary=True)
        try:
            cursor.execute("SELECT id, name, is_enabled FROM exam_papers WHERE id = %s FOR UPDATE", (paper_id,))
            paper = cursor.fetchone()
            if not paper:
                flash('题库不存在', 'danger')
                return redirect(url_for('admin_manage_problems'))
            new_status = not bool(paper['is_enabled'])
            if not new_status and paper_has_unfinished_exam(cursor, paper_id):
                flash('该题库仍有关联的未开考或正在考试批次，全部批次结束后才能关闭。', 'danger')
                return redirect(url_for('admin_manage_problems'))
            cursor.execute("UPDATE exam_papers SET is_enabled = %s WHERE id = %s", (new_status, paper_id))
            conn.commit()
            deleted_cache_count = invalidate_exam_paper_cache(paper_id)
            prewarm_started = False
            if new_status:
                prewarm_started = schedule_exam_paper_prewarm(paper_id)
            session.pop('current_problem', None)
            session.modified = True
            if prewarm_started:
                flash('已开始后台预热该题库题目池。', 'info')
            flash(f"题库《{paper['name']}》已{'开启' if new_status else '关闭'}，已清理 {deleted_cache_count} 条题目缓存。", 'success')
        finally:
            cursor.close()
            conn.close()
        return redirect(url_for('admin_manage_problems'))
    
    
    @bp.route('/admin/exam_papers/<int:paper_id>/export')
    @login_required(db_check=True)
    def admin_export_exam_paper(paper_id):
        if session.get('username') != 'admin':
            flash('权限不足', 'danger')
            return redirect(url_for('dashboard'))
    
        conn = get_db_connection()
        cursor = conn.cursor(dictionary=True)
        try:
            cursor.execute("SELECT id, name, description, is_enabled, created_at FROM exam_papers WHERE id = %s", (paper_id,))
            paper = cursor.fetchone()
            if not paper:
                flash('题库不存在，无法导出。', 'danger')
                return redirect(url_for('admin_manage_problems'))
    
            cursor.execute(
                """
                SELECT template_name, problem_text, variables, solution_formula,
                       answer_count, answer_units, difficulty, image_filename, generation_strategy
                FROM problem_templates
                WHERE paper_id = %s AND COALESCE(status, 'active') = 'active'
                ORDER BY id
                """,
                (paper_id,)
            )
            templates = cursor.fetchall()
        finally:
            cursor.close()
            conn.close()
    
        upload_folder = get_upload_folder_path()
        exported_templates = []
        for template in templates:
            image_payload = None
            image_filename = template.get('image_filename')
            if image_filename:
                image_path = os.path.join(upload_folder, image_filename)
                if os.path.exists(image_path):
                    with open(image_path, 'rb') as image_file:
                        image_payload = {
                            'filename': image_filename,
                            'content_base64': base64.b64encode(image_file.read()).decode('ascii')
                        }
    
            choice_images = {}
            definition = choice_definition(template.get('generation_strategy'))
            if definition:
                for option in definition['options']:
                    filename = option.get('image_filename')
                    if filename:
                        image_path = os.path.join(upload_folder, filename)
                        if not os.path.isfile(image_path):
                            raise ValueError('选项图片缺失，无法生成完整备份')
                        with open(image_path, 'rb') as image_file:
                            choice_images[str(option['id'])] = dict(filename=filename, content_base64=base64.b64encode(image_file.read()).decode('ascii'))
            exported_templates.append({
                'template_name': template.get('template_name'),
                'problem_text': template.get('problem_text'),
                'variables': template.get('variables'),
                'solution_formula': template.get('solution_formula'),
                'answer_count': template.get('answer_count'),
                'answer_units': template.get('answer_units'),
                'generation_strategy': template.get('generation_strategy'),
                'knowledge_point': template.get('knowledge_point'),
                'difficulty': template.get('difficulty'),
                'image_filename': image_filename,
                'choice_images': choice_images,
                'image': image_payload
            })
    
        export_payload = {
            'export_format': 'physics_exam_paper_backup',
            'version': 1,
            'exported_at': datetime.now().strftime('%Y-%m-%d %H:%M:%S'),
            'paper': {
                'name': paper.get('name'),
                'description': paper.get('description'),
                'is_enabled': bool(paper.get('is_enabled')),
                'created_at': paper['created_at'].strftime('%Y-%m-%d %H:%M:%S') if paper.get('created_at') else None
            },
            'templates': exported_templates
        }
    
        safe_name = secure_filename(paper.get('name') or f"paper_{paper_id}") or f"paper_{paper_id}"
        filename = f"{safe_name}_backup_{datetime.now().strftime('%Y%m%d_%H%M%S')}.json"
        content = json.dumps(export_payload, ensure_ascii=False, indent=2)
        response = Response(content, mimetype='application/json; charset=utf-8')
        response.headers['Content-Disposition'] = f'attachment; filename="{filename}"'
        return response
    
    
    @bp.route('/admin/exam_papers/import', methods=['POST'])
    @login_required(db_check=True)
    def admin_import_exam_paper():
        if session.get('username') != 'admin':
            flash('权限不足', 'danger')
            return redirect(url_for('dashboard'))
    
        upload_file = request.files.get('paper_file')
        replace_existing = request.form.get('replace_existing') == '1'
        if not upload_file or upload_file.filename == '':
            flash('请先选择题库备份 JSON 文件。', 'danger')
            return redirect(url_for('admin_manage_problems'))
    
        try:
            payload = json.loads(upload_file.read().decode('utf-8-sig'))
        except Exception as err:
            flash(f'读取题库备份失败：{err}', 'danger')
            return redirect(url_for('admin_manage_problems'))
    
        if payload.get('export_format') != 'physics_exam_paper_backup' or not isinstance(payload.get('paper'), dict):
            flash('文件格式不正确：请选择本系统导出的题库备份文件。', 'danger')
            return redirect(url_for('admin_manage_problems'))
    
        paper_payload = payload.get('paper') or {}
        templates_payload = payload.get('templates') or []
        paper_name = (paper_payload.get('name') or '').strip()
        if not paper_name:
            flash('导入失败：备份文件缺少题库名称。', 'danger')
            return redirect(url_for('admin_manage_problems'))
        if not isinstance(templates_payload, list):
            flash('导入失败：题目列表格式不正确。', 'danger')
            return redirect(url_for('admin_manage_problems'))
    
        try:
            for number, item in enumerate(templates_payload, 1):
                if not isinstance(item, dict) or not item.get('template_name') or not item.get('problem_text') or not str(item.get('solution_formula', '')).strip():
                    raise ValueError(f'第 {number} 道题缺少名称、题干或公式')
                try:
                    question_generation_service.validate_template_definition(
                        item.get('variables') or '', item['solution_formula'],
                        item.get('answer_count', 1), item.get('generation_strategy'))
                except ValueError as error:
                    raise ValueError(f'第 {number} 道题“{item["template_name"]}”：{error}') from error
        except ValueError as error:
            flash(f'题库导入失败：{error}', 'danger')
            return redirect(url_for('admin_manage_problems'))

        conn = get_db_connection()
        cursor = conn.cursor(dictionary=True)
        try:
            cursor.execute("SELECT id FROM exam_papers WHERE name = %s", (paper_name,))
            existing_paper = cursor.fetchone()
            if existing_paper and replace_existing:
                paper_id = existing_paper['id']
                cursor.execute(
                    "SELECT id FROM problem_templates WHERE paper_id = %s AND COALESCE(status, 'active') = 'active'",
                    (paper_id,),
                )
                old_template_ids = [row['id'] for row in cursor.fetchall()]
                deleted_cache_count = 0
                for template_id in old_template_ids:
                    if _template_is_referenced(cursor, template_id):
                        cursor.execute(
                            "UPDATE problem_templates SET status = 'retired', retired_at = NOW() WHERE id = %s",
                            (template_id,),
                        )
                    else:
                        cursor.execute("DELETE FROM problem_templates WHERE id = %s", (template_id,))
                        deleted_cache_count += invalidate_problem_cache(template_id)
                cursor.execute(
                    "UPDATE exam_papers SET description = %s, is_enabled = %s WHERE id = %s",
                    (paper_payload.get('description'), bool(paper_payload.get('is_enabled', True)), paper_id)
                )
            else:
                deleted_cache_count = 0
                import_name = paper_name
                if existing_paper:
                    suffix = datetime.now().strftime('%Y%m%d_%H%M%S')
                    import_name = f"{paper_name}（导入 {suffix}）"
                cursor.execute(
                    "INSERT INTO exam_papers (name, description, is_enabled) VALUES (%s, %s, %s)",
                    (import_name, paper_payload.get('description'), bool(paper_payload.get('is_enabled', True)))
                )
                paper_id = cursor.lastrowid
    
            imported_count = 0
            for item in templates_payload:
                if not isinstance(item, dict):
                    continue
                template_name = (item.get('template_name') or '').strip()
                problem_text = item.get('problem_text') or ''
                solution_formula = item.get('solution_formula') or ''
                if not template_name or not problem_text or not solution_formula:
                    continue
    
                definition = choice_definition(item.get('generation_strategy'))
                if definition:
                    for option in definition['options']:
                        image = (item.get('choice_images') or {}).get(str(option['id']))
                        if image:
                            filename = save_imported_image(image)
                            if not filename:
                                raise ValueError('选项图片导入失败')
                            option['image_filename'] = filename
                    item = dict(item, generation_strategy=definition)
                old_image_filename = item.get('image_filename')
                image_filename = save_imported_image(item.get('image'))
                final_image_filename = image_filename or old_image_filename
                if final_image_filename:
                    problem_text = build_problem_image_html(final_image_filename, template_name) + strip_problem_image_html(problem_text)
    
                validate_choice_stem(item.get('generation_strategy'), problem_text)
                cursor.execute(
                    """
                    INSERT INTO problem_templates
                    (template_name, problem_text, variables, solution_formula,
                     answer_count, answer_units, difficulty, image_filename, paper_id, knowledge_point, generation_strategy)
                    VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
                    """,
                    (
                        template_name,
                        problem_text,
                        question_generation_service.normalize_variable_specs(item.get('variables') or ''),
                        item.get('solution_formula'),
                        int(item.get('answer_count', 1)),
                        item.get('answer_units') or '',
                        item.get('difficulty') or 'medium',
                        final_image_filename,
                        paper_id,
                        str(item.get('knowledge_point') or '')[:50],
                        (json.dumps(item['generation_strategy'], ensure_ascii=False)
                         if isinstance(item.get('generation_strategy'), dict) else item.get('generation_strategy'))
                    )
                )
                imported_count += 1
    
            conn.commit()
            deleted_cache_count += invalidate_exam_paper_cache(paper_id)
            if bool(paper_payload.get('is_enabled', True)):
                schedule_exam_paper_prewarm(paper_id)
            session.pop('current_problem', None)
            session.modified = True
            flash(f'题库导入完成：已导入 {imported_count} 道题，已清理 {deleted_cache_count} 条题目缓存。', 'success')
        except Exception as err:
            conn.rollback()
            flash(f'题库导入失败：{err}', 'danger')
        finally:
            cursor.close()
            conn.close()
    
        return redirect(url_for('admin_manage_problems', paper_id=paper_id if 'paper_id' in locals() else None))
    
    
    @bp.route('/admin/add_problem', methods=['GET', 'POST'])
    @login_required
    def admin_add_problem():
        """添加新题目"""
        if session.get('username') != 'admin':
            flash('权限不足', 'danger')
            return redirect(url_for('dashboard'))
    
        if request.method == 'POST':
            try:
                template_name = request.form['template_name']
                problem_text = request.form['problem_text']
                choice_strategy = _choice_form_strategy()
                if choice_strategy and not template_name.strip():
                    template_name = re.sub(r'<[^>]+>', '', problem_text).strip()[:40] or '图片选择题'
                variables = '' if choice_strategy else question_generation_service.normalize_variable_specs(request.form['variables'])
                solution_formula = '0' if choice_strategy else request.form['solution_formula']
                problem_text = question_generation_service.normalize_problem_placeholders(problem_text)
                problem_text = question_generation_service.normalize_problem_image_urls(problem_text)
                answer_count = 1 if choice_strategy else int(request.form.get('answer_count', 1))
                difficulty = request.form.get('difficulty', 'medium')
                answer_units = '' if choice_strategy else request.form.get('answer_units', '')
                paper_id = request.form.get('paper_id', type=int)
                knowledge_point = request.form.get('knowledge_point', '').strip()
                if not knowledge_point:
                    knowledge_point = infer_knowledge_label(template_name)
                generation_strategy = choice_strategy or request.form.get('generation_strategy', '').strip()
                question_generation_service.validate_template_definition(
                    variables, solution_formula, answer_count, generation_strategy)
                if not generation_strategy:
                    generation_strategy = question_generation_service.infer_generation_strategy(
                        template_name,
                        problem_text,
                        variables,
                        solution_formula,
                        answer_count,
                    )

                # 处理图片上传
                image_filename = None
                if 'problem_image' in request.files:
                    file = request.files['problem_image']
                    if file and file.filename != '':
                        image_filename = save_uploaded_file(file)
                        if image_filename:
                            problem_text = build_problem_image_html(image_filename, template_name) + strip_problem_image_html(problem_text)
    
                validate_choice_stem(generation_strategy, problem_text)
                conn = get_db_connection()
                cursor = conn.cursor()
    
                # 插入新题目模板
                cursor.execute("""
                    INSERT INTO problem_templates 
                    (template_name, problem_text, variables, solution_formula, answer_count, answer_units, difficulty, image_filename, paper_id, knowledge_point, generation_strategy)
                    VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
                """, (template_name, problem_text, variables, solution_formula, answer_count, answer_units, difficulty, image_filename, paper_id, knowledge_point, generation_strategy))
                new_template_id = cursor.lastrowid
    
                conn.commit()
                deleted_cache_count = invalidate_exam_paper_cache(paper_id)
                session.pop('current_problem', None)
                session.modified = True
                cursor.close()
                conn.close()
    
                flash(f'题目添加成功！已清理 {deleted_cache_count} 条题目缓存。', 'success')
                return redirect(url_for('admin_manage_problems', paper_id=paper_id))
    
            except Exception as e:
                print(f"添加题目失败: {str(e)}")
                flash(f'添加题目失败: {str(e)}', 'danger')
    
        return render_template(
            'admin_add_problem.html',
            exam_papers=get_exam_papers(),
            selected_paper_id=request.args.get('paper_id', type=int),
        )
    
    
    @bp.route('/admin/knowledge-classification', methods=['GET', 'POST'])
    @login_required(db_check=True)
    def knowledge_classification():
        from secrets import token_urlsafe, compare_digest
        from services.knowledge_analysis import normalize_label
        if session.get('username') != 'admin':
            abort(403)
        paper_id = request.args.get('paper_id', type=int)
        if not paper_id:
            abort(400)
        session.setdefault('classification_token', token_urlsafe(32))
        conn = get_db_connection()
        cursor = conn.cursor(dictionary=True)
        try:
            if request.method == 'POST':
                if not compare_digest(request.form.get('token', ''), session['classification_token']):
                    abort(400)
                template_id = request.form.get('template_id', type=int)
                label = normalize_label(request.form.get('knowledge_point'))
                cursor.execute('SELECT knowledge_point FROM problem_templates WHERE id=%s AND paper_id=%s FOR UPDATE',
                               (template_id, paper_id))
                previous = cursor.fetchone()
                if previous is None:
                    abort(404)
                if (previous.get('knowledge_point') or '') != request.form.get('previous', ''):
                    raise ValueError('分类已被其他操作修改，请刷新页面后重试。')
                cursor.execute('UPDATE problem_templates SET knowledge_point=%s WHERE id=%s AND paper_id=%s',
                               (label, template_id, paper_id))
                conn.commit()
                flash('分类已保存，题目版本和学生答案未改变。历史分析按新分类展示。', 'success')
                return redirect(url_for('question.knowledge_classification', paper_id=paper_id))
            cursor.execute('SELECT id, template_name, knowledge_point, status, version_number FROM problem_templates WHERE paper_id=%s ORDER BY id', (paper_id,))
            templates = cursor.fetchall()
            cursor.execute("SELECT DISTINCT knowledge_point FROM problem_templates WHERE knowledge_point LIKE %s ORDER BY knowledge_point", ('% / %',))
            labels = [row['knowledge_point'] for row in cursor.fetchall()]
            return render_template('admin_knowledge_classification.html', templates=templates,
                                   labels=labels, paper_id=paper_id, token=session['classification_token'])
        except ValueError as err:
            conn.rollback()
            flash(str(err), 'warning')
            return redirect(url_for('question.knowledge_classification', paper_id=paper_id))
        except Exception:
            conn.rollback()
            raise
        finally:
            cursor.close()
            conn.close()

    @bp.route('/admin/manage_problems')
    @login_required
    def admin_manage_problems():
        """管理所有题目"""
        if session.get('username') != 'admin':
            flash('权限不足', 'danger')
            return redirect(url_for('dashboard'))
    
        selected_paper_id = request.args.get('paper_id', type=int)
        selected_status = (request.args.get('status') or 'active').strip().lower()
        if selected_status not in {'active', 'retired', 'all'}:
            selected_status = 'active'
        exam_papers = get_exam_papers()
    
        paper_by_id = {int(paper['id']): paper for paper in exam_papers}
        selected_paper = paper_by_id.get(selected_paper_id) if selected_paper_id else None
        if selected_paper_id and not selected_paper:
            flash('题库不存在或已被删除。', 'warning')
            return redirect(url_for('admin_manage_problems'))

        templates = []
        if selected_paper:
            conn = get_db_connection()
            cursor = conn.cursor(dictionary=True)
            try:
                conditions = ["pt.paper_id = %s"]
                params = [selected_paper_id]
                if selected_status != 'all':
                    conditions.append("COALESCE(pt.status, 'active') = %s")
                    params.append(selected_status)
                cursor.execute(
                    f"""
                    SELECT pt.*,
                           (
                               (SELECT COUNT(*) FROM exam_question_pool eqp WHERE eqp.template_id = pt.id)
                               + (SELECT COUNT(*) FROM exam_user_questions euq WHERE euq.template_id = pt.id)
                               + (SELECT COUNT(*) FROM user_responses ur WHERE ur.template_id = pt.id)
                           ) AS usage_count
                    FROM problem_templates pt
                    WHERE {' AND '.join(conditions)}
                    ORDER BY pt.id
                    """,
                    params,
                )
                templates = cursor.fetchall()
            finally:
                cursor.close()
                conn.close()

        display_mapping = (
            get_problem_display_info(selected_paper_id, enabled_only=False)
            if selected_paper else {}
        )
        display_number_by_id = {
            int(actual_id): info['display_number']
            for actual_id, info in display_mapping.items()
        }
        for template in templates:
            template['display_number'] = display_number_by_id.get(int(template['id']), template['id'])
            definition = choice_definition(template.get('generation_strategy'))
            template['question_type_label'] = ('单选题' if definition['question_type'] == 'single_choice' else '多选题') if definition else '计算题'
    
        return render_template('admin_manage_problems.html',
                               templates=templates,
                               display_mapping=display_mapping,
                               exam_papers=exam_papers,
                               selected_paper=selected_paper,
                               selected_paper_id=selected_paper_id,
                               selected_status=selected_status)
    
    
    @bp.route('/admin/edit_problem/<int:template_id>', methods=['GET', 'POST'])
    @login_required
    def admin_edit_problem(template_id):
        """编辑题目"""
        if session.get('username') != 'admin':
            flash('权限不足', 'danger')
            return redirect(url_for('dashboard'))
    
        conn = get_db_connection()
        cursor = conn.cursor(dictionary=True)
    
        if request.method == 'POST':
            try:
                template_name = request.form['template_name']
                problem_text = request.form['problem_text']
                choice_strategy = _choice_form_strategy()
                if choice_strategy and not template_name.strip():
                    template_name = re.sub(r'<[^>]+>', '', problem_text).strip()[:40] or '图片选择题'
                variables = '' if choice_strategy else question_generation_service.normalize_variable_specs(request.form['variables'])
                solution_formula = '0' if choice_strategy else request.form['solution_formula']
                problem_text = question_generation_service.normalize_problem_placeholders(problem_text)
                problem_text = question_generation_service.normalize_problem_image_urls(problem_text)
                answer_count = 1 if choice_strategy else int(request.form.get('answer_count', 1))
                difficulty = request.form.get('difficulty', 'medium')
                answer_units = '' if choice_strategy else request.form.get('answer_units', '')
                paper_id = request.form.get('paper_id', type=int)
                knowledge_point = request.form.get('knowledge_point', '').strip()
                if not knowledge_point:
                    knowledge_point = infer_knowledge_label(template_name)
                generation_strategy = choice_strategy or request.form.get('generation_strategy', '').strip()
                question_generation_service.validate_template_definition(
                    variables, solution_formula, answer_count, generation_strategy)
                if not generation_strategy:
                    generation_strategy = question_generation_service.infer_generation_strategy(
                        template_name,
                        problem_text,
                        variables,
                        solution_formula,
                        answer_count,
                    )
                remove_image = request.form.get('remove_image') == 'true'
                current_image = request.form.get('current_image', '')
                cursor.execute("SELECT * FROM problem_templates WHERE id = %s", (template_id,))
                existing_template = cursor.fetchone() or {}
                old_image_filename = existing_template.get('image_filename')
    
                # 处理图片更新
                image_filename = old_image_filename or current_image or None
    
                if remove_image:
                    # 删除图片
                    image_filename = None
                    # 从问题文本中移除图片
                    problem_text = strip_problem_image_html(problem_text)
                elif 'problem_image' in request.files:
                    file = request.files['problem_image']
                    if file and file.filename != '':
                        # 上传新图片
                        image_filename = save_uploaded_file(file)
                        if image_filename:
                            problem_text = build_problem_image_html(image_filename, template_name) + strip_problem_image_html(problem_text)

                if image_filename:
                    problem_text = build_problem_image_html(image_filename, template_name) + strip_problem_image_html(problem_text)
    
                validate_choice_stem(generation_strategy, problem_text)
                creates_new_version = _template_is_referenced(cursor, template_id)
                if creates_new_version:
                    version_parent_id = existing_template.get('version_parent_id') or template_id
                    cursor.execute(
                        """
                        SELECT COALESCE(MAX(version_number), 0) AS latest_version
                        FROM problem_templates
                        WHERE id = %s OR version_parent_id = %s
                        """,
                        (version_parent_id, version_parent_id),
                    )
                    version_number = int((cursor.fetchone() or {}).get('latest_version') or 0) + 1
                    cursor.execute(
                        "UPDATE problem_templates SET status = 'retired', retired_at = NOW() WHERE id = %s",
                        (template_id,),
                    )
                    cursor.execute("""
                        INSERT INTO problem_templates
                            (template_name, problem_text, variables, solution_formula,
                             answer_count, answer_units, difficulty, image_filename, paper_id,
                             knowledge_point, generation_strategy, status, version_parent_id, version_number)
                        VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, 'active', %s, %s)
                    """, (
                        template_name, problem_text, variables, solution_formula, answer_count,
                        answer_units, difficulty, image_filename, paper_id, knowledge_point,
                        generation_strategy, version_parent_id, version_number,
                    ))
                    current_template_id = cursor.lastrowid
                else:
                    cursor.execute("""
                        UPDATE problem_templates
                        SET template_name = %s, problem_text = %s, variables = %s,
                            solution_formula = %s, answer_count = %s, answer_units = %s,
                            difficulty = %s, image_filename = %s, paper_id = %s,
                            knowledge_point = %s, generation_strategy = %s,
                            status = 'active', retired_at = NULL
                        WHERE id = %s
                    """, (
                        template_name, problem_text, variables, solution_formula, answer_count,
                        answer_units, difficulty, image_filename, paper_id, knowledge_point,
                        generation_strategy, template_id,
                    ))
                    current_template_id = template_id
    
                conn.commit()
                deleted_old_image = False
                if not creates_new_version and old_image_filename and old_image_filename != image_filename:
                    deleted_old_image = delete_image_file_if_unused(cursor, old_image_filename, template_id)
                if creates_new_version:
                    clear_exam_metadata_cache()
                    deleted_cache_count = 0
                else:
                    deleted_cache_count = invalidate_problem_cache(template_id)
                session.pop('current_problem', None)
                session.modified = True
                cursor.close()
                conn.close()
                extra_message = '\uFF0C\u65E7\u56FE\u7247\u6587\u4EF6\u5DF2\u5220\u9664' if deleted_old_image else ''
                if creates_new_version:
                    flash(f'题目已创建为新版本（ID {current_template_id}）；历史考试继续使用旧版本，答题数据未改变。', 'success')
                else:
                    flash(f'题目更新成功！已清理 {deleted_cache_count} 条旧缓存{extra_message}。', 'success')
                return redirect(url_for('admin_manage_problems', paper_id=paper_id))
    
            except Exception as e:
                print(f"更新题目失败: {str(e)}")
                flash(f'更新题目失败: {str(e)}', 'danger')
    
        # 获取题目信息
        cursor.execute("SELECT * FROM problem_templates WHERE id = %s", (template_id,))
        template = cursor.fetchone()
        cursor.close()
        conn.close()
    
        if not template:
            flash('题目不存在', 'danger')
            return redirect(url_for('admin_manage_problems'))

        template['problem_text'] = question_generation_service.normalize_problem_image_urls(template.get('problem_text') or '')
    
        return render_template('admin_edit_problem.html', template=template, exam_papers=get_exam_papers())
    
    
    @bp.route('/admin/delete_problem/<int:template_id>', methods=['POST'])
    @login_required(db_check=True)
    def admin_delete_problem(template_id):
        """Remove a question from active banks without deleting historical exam data."""
        if session.get('username') != 'admin':
            flash('权限不足', 'danger')
            return redirect(url_for('dashboard'))
    
        conn = get_db_connection()
        cursor = conn.cursor(dictionary=True)
        template_paper_id = None
        referenced = False
    
        try:
            # 先获取题目的图片信息
            cursor.execute("SELECT image_filename, paper_id FROM problem_templates WHERE id = %s", (template_id,))
            template = cursor.fetchone()
            template_paper_id = template.get('paper_id') if template else None
            if not template:
                flash('题目不存在。', 'warning')
                return redirect(url_for('admin_manage_problems'))

            referenced = _template_is_referenced(cursor, template_id)
            if referenced:
                cursor.execute(
                    "UPDATE problem_templates SET status = 'retired', retired_at = NOW() WHERE id = %s",
                    (template_id,),
                )
            else:
                cursor.execute("DELETE FROM problem_templates WHERE id = %s", (template_id,))
    
            conn.commit()
            if referenced:
                clear_exam_metadata_cache()
                deleted_cache_count = 0
            else:
                deleted_cache_count = invalidate_problem_cache(template_id)
            session.pop('current_problem', None)
            session.modified = True
            print(f"ℹ️ 删除题目后已清理 {deleted_cache_count} 条旧缓存")
    
            # 删除题目后刷新所有用户的完成状态和统计
            try:
                updated_count = update_all_users_completion_status()
                print(f"ℹ️ 已刷新 {updated_count} 个用户的完成状态")
            except Exception as update_error:
                print(f"⚠️ 删除题目后刷新完成状态失败: {update_error}")
    
            # 如果题目有专属图片，检查并删除图片文件
            if template and template['image_filename']:
                try:
                    image_path = os.path.join(get_upload_folder_path(), template['image_filename'])
                    if os.path.exists(image_path):
                        # 检查是否还有其他题目使用这个图片
                        cursor.execute("SELECT COUNT(*) as usage_count FROM problem_templates WHERE image_filename = %s",
                                       (template['image_filename'],))
                        usage = cursor.fetchone()
                        if usage['usage_count'] == 0:
                            os.remove(image_path)
                            print(f"✅ 已删除未使用的图片: {template['image_filename']}")
                        else:
                            print(f"ℹ️ 图片 {template['image_filename']} 仍被其他题目使用，保留文件")
                except Exception as e:
                    print(f"⚠️ 删除图片文件失败: {e}")
    
            if referenced:
                flash('题目已退出当前题库；历史考试与答题数据已完整保留。', 'success')
            else:
                flash('未使用的题目已永久删除。', 'success')
        except Exception as e:
            print(f"❌ 删除题目失败: {str(e)}")
            flash(f'删除题目失败: {str(e)}', 'danger')
        finally:
            cursor.close()
            conn.close()
    
        return redirect(url_for('admin_manage_problems', paper_id=template_paper_id))


    @bp.route('/admin/restore_problem/<int:template_id>', methods=['POST'])
    @login_required(db_check=True)
    def admin_restore_problem(template_id):
        if session.get('username') != 'admin':
            flash('权限不足', 'danger')
            return redirect(url_for('dashboard'))

        conn = get_db_connection()
        cursor = conn.cursor(dictionary=True)
        paper_id = None
        try:
            cursor.execute(
                "SELECT paper_id, version_parent_id FROM problem_templates WHERE id = %s",
                (template_id,),
            )
            template = cursor.fetchone()
            if not template:
                flash('题目不存在。', 'warning')
                return redirect(url_for('admin_manage_problems'))
            paper_id = template.get('paper_id')
            version_parent_id = template.get('version_parent_id') or template_id
            cursor.execute(
                """
                UPDATE problem_templates
                SET status = 'retired', retired_at = NOW()
                WHERE id != %s
                  AND (id = %s OR version_parent_id = %s)
                  AND COALESCE(status, 'active') = 'active'
                """,
                (template_id, version_parent_id, version_parent_id),
            )
            cursor.execute(
                "UPDATE problem_templates SET status = 'active', retired_at = NULL WHERE id = %s",
                (template_id,),
            )
            conn.commit()
            clear_exam_metadata_cache()
            flash('题目已恢复到当前题库。', 'success')
        except Exception as err:
            conn.rollback()
            flash(f'恢复题目失败: {err}', 'danger')
        finally:
            cursor.close()
            conn.close()
        return redirect(url_for('admin_manage_problems', paper_id=paper_id, status='all'))
    
    
    @bp.route('/admin/update_all_status')
    @login_required(db_check=True)
    def update_all_status():
        """批量更新所有用户的完成状态"""
        if session.get('username') != 'admin':
            flash('权限不足', 'danger')
            return redirect(url_for('dashboard'))
    
        conn = get_db_connection()
        cursor = conn.cursor(dictionary=True)
    
        try:
            updated_count = update_all_users_completion_status()
            flash(f'成功更新 {updated_count} 个用户的完成状态', 'success')
    
        except Exception as e:
            print(f"批量更新状态失败: {e}")
            flash('更新状态失败', 'danger')
        finally:
            cursor.close()
            conn.close()
    
        return redirect(url_for('admin_dashboard'))
    
    
    # 用户完成状态API

    return bp
