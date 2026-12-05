from datetime import datetime


EXAM_TYPES = {'normal': '正式考试', 'mock': '模拟考试', 'quiz': '随堂测验', 'retake': '补考'}


EXAM_STUDENT_STATUS_LABELS = {
    'removed': '已移出名单',
    'not_open': '未到考试时间',
    'not_started': '未开始',
    'in_progress': '答题中',
    'completed': '已交卷',
    'grading_pending': '已交卷待判分',
    'absent': '缺考',
    'ended_incomplete': '已结束',
}


def schedule_restricts_access(batch, start_time, end_time):
    old_start, old_end = batch.get('start_time'), batch.get('end_time')
    return bool(
        (start_time and (not old_start or start_time > old_start))
        or (end_time and (not old_end or end_time < old_end))
    )


def classify_exam_student_status(
    *, entered, completed_count, total_problems, start_time, end_time, now=None,
    submitted=False, grading_pending=False
):
    """Classify one student's state within a specific exam batch."""
    now = now or datetime.now()
    if submitted:
        return 'grading_pending' if grading_pending else 'completed'
    if end_time and now >= end_time:
        return 'ended_incomplete' if entered else 'absent'
    if entered:
        return 'in_progress'
    if start_time and now < start_time:
        return 'not_open'
    return 'not_started'
