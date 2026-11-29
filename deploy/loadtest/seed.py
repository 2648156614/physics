"""Synthetic fixtures only. Refuse any database outside the isolated stack."""
import argparse
import json
import os
import secrets
import time
import sys
from datetime import datetime, timedelta
from pathlib import Path
sys.path.insert(0,str(Path(__file__).resolve().parents[2]))


def guard():
    if (os.getenv('LT_ISOLATED')!='1' or os.getenv('MYSQL_HOST')!='lt-db'
            or os.getenv('MYSQL_DATABASE')!='physics_loadtest'
            or os.getenv('REDIS_URL')!='redis://lt-redis:6379/0'):
        raise RuntimeError('Refusing to touch a non-isolated database')


def seed(users, seconds, overlap=False):
    guard()
    from config import DB_CONFIG
    import mysql.connector
    from werkzeug.security import generate_password_hash
    from services.exam_question_plan_service import freeze_plan
    from services.exam_paper_service import ensure_exam_paper_enabled
    conn=mysql.connector.connect(**DB_CONFIG);cur=conn.cursor(dictionary=True)
    lead=max(180,users//10+240)
    now=datetime.now();first_end=now+timedelta(seconds=lead if overlap else seconds-60)
    prefix='lt_'+secrets.token_hex(5)+'_'
    password_hash=generate_password_hash(os.environ['LT_ACCOUNT_PASSWORD'])
    # Reproducible, moderately-sized image: exercises HTTP image transfer without
    # copying production uploads or student data.
    import zlib,struct
    def chunk(kind,data):
        return struct.pack('!I',len(data))+kind+data+struct.pack('!I',zlib.crc32(kind+data)&0xffffffff)
    pixels=secrets.token_bytes(320*180*3)
    raw=b''.join(b'\0'+pixels[y*960:(y+1)*960] for y in range(180))
    png=b'\x89PNG\r\n\x1a\n'+chunk(b'IHDR',struct.pack('!2I5B',320,180,8,2,0,0,0))+chunk(b'IDAT',zlib.compress(raw))+chunk(b'IEND',b'')
    Path('/app/static/images/lt-fixture.png').write_bytes(png)
    try:
        cur.execute('INSERT INTO exam_papers(name,description,is_enabled) VALUES(%s,%s,TRUE)',(prefix,'SYNTHETIC LOAD TEST ONLY'))
        paper=cur.lastrowid;ids=[]
        for i in range(10):
            Path('/app/static/images/lt-fixture-'+str(i)+'.png').write_bytes(png)
            strategy=None;variables='x[1,20]';formula='2*x';count=1
            if i<4:
                strategy=json.dumps(dict(mode='choice_v1',question_type='single_choice' if i<2 else 'multiple_choice',
                    options=[dict(id=j,text='Synthetic option '+str(j),image_filename='') for j in range(1,5)],correct_ids=[1]))
                variables='';formula='0'
            elif i==9:
                formula='(2*x,3*x)';count=2
            cur.execute('''INSERT INTO problem_templates(template_name,problem_text,variables,solution_formula,
                answer_count,answer_units,paper_id,generation_strategy,knowledge_point)
                VALUES(%s,%s,%s,%s,%s,%s,%s,%s,%s)''',
                (prefix+str(i),'<p>Synthetic exam: compute \\(2x\\), x={{x}}.</p><img src="/problem_image/lt-fixture-'+str(i)+'.png" alt="Synthetic image">',variables,formula,count,'m,m' if count==2 else 'm',paper,strategy,'测试'))
            ids.append(cur.lastrowid)
        exam_ids=[];deadlines=[]
        for cohort in range(2 if overlap else 1):
            start=now-timedelta(minutes=1) if cohort==0 else first_end
            end=first_end if cohort==0 else first_end+timedelta(seconds=seconds-60)
            cur.execute('''INSERT INTO exams(name,paper_id,question_count,start_time,end_time,status,seb_required)
                VALUES(%s,%s,10,%s,%s,'published',FALSE)''',(prefix+str(cohort),paper,start,end))
            exam=cur.lastrowid;exam_ids.append(exam);deadlines.append(int(end.timestamp()))
            cur.execute('''INSERT INTO exam_batches(exam_id,name,start_time,end_time,status,is_default)
                VALUES(%s,%s,%s,%s,'active',TRUE)''',(exam,'loadtest',start,end))
            batch=cur.lastrowid
            freeze_plan(cur,exam,[dict(paper_id=paper,mandatory_ids=ids[:1],random_count=9,pool_ids=ids)],ensure_exam_paper_enabled)
            usernames=[prefix+str(cohort*users+i) for i in range(users)]
            cur.executemany('''INSERT INTO users(username,name,class_name,teacher_name,password,password_changed)
                VALUES(%s,%s,%s,%s,%s,TRUE)''',[(u,'模拟学生',prefix+str(cohort),'LOADTEST',password_hash) for u in usernames])
            cur.execute('SELECT id FROM users WHERE class_name=%s',(prefix+str(cohort),))
            members=[row['id'] for row in cur.fetchall()]
            cur.executemany('INSERT INTO exam_batch_students(exam_id,batch_id,user_id) VALUES(%s,%s,%s)',[(exam,batch,u) for u in members])
            cur.execute('INSERT INTO exam_assignments(exam_id,assign_type,assign_value) VALUES(%s,%s,%s)',(exam,'class',prefix+str(cohort)))
            cur.execute('INSERT INTO exam_batch_assignments(batch_id,assign_type,assign_value) VALUES(%s,%s,%s)',(batch,'class',prefix+str(cohort)))
        conn.commit()
        from services.exam_auto_submit_service import notify_schedule_changed
        # Seeding runs in another process. The shell restarts only lt-web after
        # seeding so its deadline scheduler sees the fixtures.
        return dict(prefix=prefix,users=users,exams=exam_ids,deadlines=deadlines,lead_seconds=lead,created=int(time.time()))
    except Exception:
        conn.rollback();raise
    finally:
        cur.close();conn.close()


def report(exam_ids):
    guard()
    import mysql.connector
    from config import DB_CONFIG
    conn=mysql.connector.connect(**DB_CONFIG);cur=conn.cursor()
    result=[]
    try:
        for exam in exam_ids:
            row={'exam_id':exam}
            for label,sql in [
                ('assigned','SELECT COUNT(*) FROM exam_batch_students WHERE exam_id=%s'),
                ('entered','SELECT COUNT(DISTINCT user_id) FROM exam_user_questions WHERE exam_id=%s'),
                ('choice_drafts','SELECT COUNT(*) FROM exam_choice_drafts WHERE exam_id=%s'),
                ('submitted','SELECT COUNT(*) FROM exam_choice_sessions WHERE exam_id=%s AND submitted=TRUE'),
                ('graded','SELECT COUNT(*) FROM exam_grading_done WHERE exam_id=%s'),
                ('answer_records','SELECT COUNT(*) FROM user_responses WHERE exam_id=%s'),
                ('incorrect_records','SELECT COUNT(*) FROM user_responses WHERE exam_id=%s AND is_correct=FALSE')]:
                cur.execute(sql,(exam,));row[label]=cur.fetchone()[0]
            result.append(row)
        return result
    finally:cur.close();conn.close()


if __name__=='__main__':
    parser=argparse.ArgumentParser();parser.add_argument('--users',type=int,default=50)
    parser.add_argument('--seconds',type=int,default=600);parser.add_argument('--overlap',action='store_true')
    parser.add_argument('--report',nargs='+',type=int)
    args=parser.parse_args()
    if not 1<=args.users<=1000 or not 180<=args.seconds<=3600:parser.error('users 1..1000, seconds 180..3600')
    data=report(args.report) if args.report else seed(args.users,args.seconds,args.overlap)
    print('LT_RESULT='+json.dumps(data))
