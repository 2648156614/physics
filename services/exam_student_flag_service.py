"""Exam-scoped administrator flags; never change answers or computed scores."""


def ensure_schema(cursor):
    cursor.execute('''CREATE TABLE IF NOT EXISTS exam_student_flags (
        exam_id INT NOT NULL,
        user_id INT NOT NULL,
        flagged BOOLEAN NOT NULL DEFAULT FALSE,
        note VARCHAR(1000) NOT NULL DEFAULT '',
        updated_by INT NOT NULL,
        updated_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP,
        PRIMARY KEY (exam_id, user_id),
        FOREIGN KEY (exam_id) REFERENCES exams(id) ON DELETE CASCADE,
        FOREIGN KEY (user_id) REFERENCES users(id) ON DELETE CASCADE
    )''')


def set_flag(connect, exam_id, user_id, flagged, note, admin_id, batch_id=None):
    note = str(note or '').strip()
    if len(note) > 1000:
        raise ValueError('作弊备注不能超过1000字')
    if flagged and not note:
        raise ValueError('标记作弊时请填写事实说明或处理依据')
    if not admin_id:
        raise ValueError('登录信息已失效，请重新登录')
    conn = connect()
    cur = conn.cursor(dictionary=True)
    try:
        cur.execute('''SELECT batch_id FROM exam_batch_students
                       WHERE exam_id=%s AND user_id=%s FOR UPDATE''', (exam_id, user_id))
        member = cur.fetchone()
        if not member:
            raise ValueError('该学生不在本场考试名单中')
        if batch_id is not None and int(member['batch_id']) != batch_id:
            raise ValueError('学生批次已变化，请刷新名单后操作')
        cur.execute('SELECT note FROM exam_student_flags WHERE exam_id=%s AND user_id=%s', (exam_id, user_id))
        old = cur.fetchone()
        # Cancellation retains the previous explanation unless a replacement is supplied.
        if not flagged and not note and old:
            note = old['note']
        if old:
            cur.execute('''UPDATE exam_student_flags SET flagged=%s,note=%s,
                           updated_by=%s,updated_at=CURRENT_TIMESTAMP WHERE exam_id=%s AND user_id=%s''',
                        (bool(flagged), note, admin_id, exam_id, user_id))
        else:
            cur.execute('''INSERT INTO exam_student_flags
                           (exam_id,user_id,flagged,note,updated_by) VALUES (%s,%s,%s,%s,%s)''',
                        (exam_id, user_id, bool(flagged), note, admin_id))
        conn.commit()
        return int(member['batch_id'])
    except Exception:
        conn.rollback()
        raise
    finally:
        cur.close()
        conn.close()
