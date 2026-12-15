"""Evidence-based analysis; no inference of cognitive causes from numeric answers."""

def normalize_label(value):
    parts = [p.strip() for p in (value or '').split('/')]
    if len(parts) != 2 or not all(parts) or len(' / '.join(parts)) > 50:
        raise ValueError('请填写“章节 / 知识点”，总长度不超过50字。')
    return ' / '.join(parts)


def build_knowledge_stats(problems, attempts):
    by_template = {}
    for row in attempts:
        by_template.setdefault(row['template_id'], []).append(row)
    buckets = {}
    for problem in problems:
        raw = (problem.get('knowledge_point') or '').strip()
        try:
            label = normalize_label(raw)
        except ValueError:
            label = '待分类' + ('（原分类：' + raw + '）' if raw else '')
        problem['knowledge_label'] = label
        bucket = buckets.setdefault(label, dict(label=label, total_templates=0,
            attempted_templates=0, completed_templates=0, first_known=0,
            first_correct=0, rounds=[], unclassified=not (' / ' in label)))
        bucket['total_templates'] += 1
        rows = sorted(by_template.get(problem['template_id'], []), key=lambda r: r['attempt_count'])
        if not rows:
            continue
        bucket['attempted_templates'] += 1
        expected = int(problem.get('answer_count') or 1)
        def complete(row):
            return (int(row['answer_rows']) == expected and int(row['distinct_answers']) == expected
                    and int(row['min_index']) == 0 and int(row['max_index']) == expected - 1)
        first = rows[0]
        if first['attempt_count'] == 1 and complete(first):
            bucket['first_known'] += 1
            bucket['first_correct'] += int(int(first['correct_answers']) == expected)
        solved = next((i for i,r in enumerate(rows, 1)
                       if complete(r) and int(r['correct_answers']) == expected), None)
        problem['is_completed'] = bool(solved)
        if solved:
            bucket['completed_templates'] += 1
            bucket['rounds'].append(solved)
    result = []
    for b in buckets.values():
        b['correct_rate'] = round(100*b['first_correct']/b['first_known'],1) if b['first_known'] else 0
        b['avg_attempts'] = round(sum(b['rounds'])/len(b['rounds']),1) if b['rounds'] else None
        b['unfinished'] = b['attempted_templates'] - b['completed_templates']
        if b['unclassified']:
            b['status'], b['advice'] = '待分类', '请先补充题目知识点，再判断具体薄弱点。'
        elif not b['attempted_templates']:
            b['status'], b['advice'] = '未测', '尚无提交记录，不能判断掌握情况。'
        elif b['first_known'] < 2:
            b['status'], b['advice'] = '证据有限', '先复盘已错题，再用不同题目核实；不直接判定薄弱。'
        elif b['correct_rate'] < 60 or b['unfinished']:
            b['status'], b['advice'] = '优先巩固', '复习该知识点的基本条件与例题，优先复盘首次答错和未完成题。'
        elif b['correct_rate'] < 85:
            b['status'], b['advice'] = '建议巩固', '复盘首次错误，再练不同情境的题目。'
        else:
            b['status'], b['advice'] = '首次表现较好', '保持练习，后续通过不同题目检验。'
        result.append(b)
    return sorted(result, key=lambda b:(b['unclassified'], b['correct_rate'], b['label']))
