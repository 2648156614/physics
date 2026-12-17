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
            unclassified = False
        except ValueError:
            unclassified = True
            label = '待分类' + ('（原分类：' + raw + '）' if raw else '')
        problem['knowledge_label'] = label
        bucket = buckets.setdefault(label, dict(label=label, total_templates=0,
            attempted_templates=0, completed_templates=0, first_known=0,
            first_correct=0, rounds=[], unclassified=unclassified, problems=[]))
        bucket['total_templates'] += 1
        bucket['problems'].append(problem)
        rows = sorted(by_template.get(problem['template_id'], []), key=lambda r: r['attempt_count'])
        problem.update(is_completed=False, first_known=False, first_correct=False,
                       saved_attempts=len(rows), solved_round=None, performance='未作答')
        if not rows:
            continue
        bucket['attempted_templates'] += 1
        expected = int(problem.get('answer_count') or 1)
        def complete(row):
            return (int(row['answer_rows']) == expected and int(row['distinct_answers']) == expected
                    and int(row['min_index']) == 0 and int(row['max_index']) == expected - 1)
        first = rows[0]
        if first['attempt_count'] == 1 and complete(first):
            problem['first_known'] = True
            problem['first_correct'] = int(first['correct_answers']) == expected
            bucket['first_known'] += 1
            bucket['first_correct'] += int(int(first['correct_answers']) == expected)
        solved = next((i for i,r in enumerate(rows, 1)
                       if complete(r) and int(r['correct_answers']) == expected), None)
        problem['is_completed'] = bool(solved)
        problem['solved_round'] = solved
        if not problem['first_known']:
            problem['performance'] = '首次记录不足，后续已答对' if solved else '首次记录不足，尚未答对'
        elif problem['first_correct']:
            problem['performance'] = '首次答对'
        elif solved:
            consecutive = [r['attempt_count'] for r in rows[:solved]] == list(range(1, solved+1))
            problem['performance'] = f'首次答错，第 {solved} 次答对' if consecutive else '首次答错，后续已答对'
        else:
            problem['performance'] = '已尝试，尚未答对'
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


def build_knowledge_overview(stats):
    """Presentation separates observed outcomes from strength of evidence."""
    classified = []
    unknown = []
    for bucket in stats:
        if bucket['unclassified']:
            unknown.extend(bucket['problems'])
            continue
        item = dict(bucket)
        item['unattempted'] = bucket['total_templates'] - bucket['attempted_templates']
        if bucket['total_templates'] == 1:
            item['first_display'] = bucket['problems'][0]['performance']
        elif bucket['first_known']:
            item['first_display'] = f"首次答对 {bucket['first_correct']}/{bucket['first_known']} 题（{bucket['correct_rate']:.1f}%）"
        else:
            item['first_display'] = '暂无可确认的首次记录'
        if bucket['total_templates'] == 1:
            item['evidence'] = '仅 1 道题，尚不足以判断整个知识点'
        else:
            item['evidence'] = f"共 {bucket['total_templates']} 道题，可确认首次表现 {bucket['first_known']} 道"
        if bucket['unfinished']:
            item['review_advice'] = '优先复盘尚未答对题，检查题目条件和解题过程。'
            item['priority'] = 0
        elif any(p['is_completed'] and p['solved_round'] > 1 and p['first_known'] and not p['first_correct'] for p in bucket['problems']):
            item['review_advice'] = '复盘首次错误，再用不同题目核实。'
            item['priority'] = 1
        elif bucket['attempted_templates'] and bucket['first_known'] < bucket['attempted_templates']:
            item['review_advice'] = '核实历史记录，再用不同题目检验。'
            item['priority'] = 2
        elif not bucket['attempted_templates']:
            item['review_advice'] = '尚无作答依据，先完成题目再判断。'
            item['priority'] = 3
        else:
            item['review_advice'] = '本次首次表现较好，后续用不同题目检验。'
            item['priority'] = 2
        item['problems'] = sorted(bucket['problems'], key=problem_priority)
        classified.append(item)
    classified.sort(key=lambda item: (item['priority'], item['label']))
    unknown.sort(key=problem_priority)
    unknown_unfinished = sum(p['saved_attempts'] > 0 and not p['is_completed'] for p in unknown)
    unknown_unattempted = sum(not p['saved_attempts'] for p in unknown)
    summary = []
    review = [b for b in classified if b['unfinished']]
    if review:
        summary.append('优先复盘：' + '、'.join(b['label'] for b in review[:3]) + '；这些知识点中存在已尝试但尚未答对的题目。')
    retries = sum(p['is_completed'] and p['solved_round'] > 1 and p['first_known'] and not p['first_correct'] for b in classified for p in b['problems'])
    if retries:
        summary.append(f'已分类题中有 {retries} 道在重试后答对，建议检查首次错误。')
    if unknown:
        summary.append(f'另有 {len(unknown)} 道题未分类，其中 {unknown_unfinished} 道已尝试但尚未答对；可先复盘题目，再补充分类。')
    if not summary:
        summary.append('暂无需要优先复盘的未通过题。请结合下方表现和题目数量判断。' if any(b['attempted_templates'] for b in classified) else '当前尚无作答依据，暂不能判断薄弱点。')
    return dict(classified=classified, unclassified=unknown, unknown_unfinished=unknown_unfinished,
                unknown_unattempted=unknown_unattempted, summary=summary)


def problem_priority(problem):
    if problem['saved_attempts'] and not problem['is_completed']:
        priority = 0
    elif problem['is_completed']:
        priority = 1
    else:
        priority = 2
    return priority, problem.get('display_number') or problem['template_id']


def build_chapter_analysis(stats):
    chapters={}
    unknown=[]
    def state(p):
        if not p['saved_attempts']: return 'unattempted'
        if not p['is_completed']: return 'unresolved'
        if not p['first_known']: return 'uncertain'
        return 'first' if p['first_correct'] else 'retry'
    for bucket in stats:
        for p in bucket['problems']:
            p['chapter_state']=state(p)
            p['cause_note']='具体错因待核实' if p['saved_attempts'] and not p['first_correct'] else '—'
        if bucket['unclassified']:
            unknown.extend(bucket['problems']); continue
        chapter,knowledge=bucket['label'].split(' / ',1)
        item=chapters.setdefault(chapter,dict(name=chapter,knowledge=[],problems=[]))
        item['knowledge'].append(dict(name=knowledge, total=bucket['total_templates'],
            completed=bucket['completed_templates'],unfinished=bucket['unfinished']))
        item['problems'].extend(bucket['problems'])
    for item in chapters.values():
        item['total']=len(item['problems'])
        item['counts']={key:sum(p['chapter_state']==key for p in item['problems'])
                        for key in ('first','retry','unresolved','unattempted','uncertain')}
        item['completed']=sum(p['is_completed'] for p in item['problems'])
        item['rate']=round(item['completed']/item['total']*100,1)
        item['problems'].sort(key=lambda p:({'unresolved':0,'retry':1,'uncertain':2,'first':3,'unattempted':4}[p['chapter_state']],p['template_id']))
        item['knowledge'].sort(key=lambda k:(not k['unfinished'],k['completed']/k['total'],k['name']))
        item['basis']=f"本章共 {item['total']} 道题，已答对 {item['completed']} 道，尝试未通过 {item['counts']['unresolved']} 道，未作答 {item['counts']['unattempted']} 道。"
        if item['counts']['unresolved']:
            item['advice']='优先复盘尚未答对的题目，核查题目条件和解题过程；再用相同知识点的不同题目检验。'
        elif item['counts']['retry']:
            item['advice']='检查首次错误与后续修正过程，再用不同情境的题目检验能否独立完成。'
        elif item['counts']['unattempted']:
            item['advice']='先完成未作答题目，再判断需要重点复习的知识点。'
        else:
            item['advice']='本次题目已答对，后续通过不同题目巩固；最终答对不等同于熟练掌握。'
    ordered=sorted(chapters.values(),key=lambda c:(not c['counts']['unresolved'],c['rate'],c['name']))
    unknown.sort(key=problem_priority)
    return dict(chapters=ordered,unclassified=unknown)


def mark_attempt_question_types(problems):
    """Identify fixed choices without exposing their answer definitions to templates."""
    import json
    total=0
    for problem in problems:
        strategy=problem.pop('generation_strategy', None)
        if isinstance(strategy,str):
            try: strategy=json.loads(strategy)
            except (ValueError,TypeError): strategy=None
        problem['is_choice']=isinstance(strategy,dict) and strategy.get('mode')=='choice_v1'
        if not problem['is_choice']:
            total += int(problem.get('total_attempts') or 0)
    return total


def build_numeric_attempt_share(problems):
    return [dict(name=f"第{p.get('display_number') or index+1}题 · {p.get('template_name') or '计算题'}",
                 value=int(p.get('total_attempts') or 0))
            for index,p in enumerate(problems)
            if not p.get('is_choice') and int(p.get('total_attempts') or 0)>0]
