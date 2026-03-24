#!/usr/bin/env python3
"""
三省六部看板 Web 服务器
启动: python3 web.py
访问: http://127.0.0.1:7891
"""
import sqlite3
import json
import os
from datetime import datetime, timezone, timedelta
from flask import Flask, jsonify, request, send_from_directory

app = Flask(__name__, static_folder='../static')

DB_PATH = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), 'data', 'court.db')
CST = timezone(timedelta(hours=8))

def get_conn():
    os.makedirs(os.path.dirname(DB_PATH), exist_ok=True)
    if not os.path.exists(DB_PATH):
        from init_db import init
        init()
    conn = sqlite3.connect(DB_PATH)
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA busy_timeout=5000")
    conn.row_factory = sqlite3.Row
    return conn

def now_iso():
    return datetime.now(CST).isoformat()

def gen_task_id(conn):
    today = datetime.now(CST).strftime('%Y%m%d')
    c = conn.cursor()
    c.execute("SELECT id FROM tasks WHERE id LIKE ? ORDER BY id DESC LIMIT 1", (f'T-{today}-%',))
    row = c.fetchone()
    if row:
        last_num = int(row[0].split('-')[-1])
        n = last_num + 1
    else:
        n = 1
    return f'T-{today}-{n:03d}'

STATE_FLOW = {
    'Pending': 'Inbox', 'Inbox': 'Plan', 'Plan': 'Review',
    'Review': 'Dispatch', 'Dispatch': 'Doing', 'Doing': 'Done',
    'Blocked': 'Doing',
}
STATE_ORG = {
    'Pending': '', 'Inbox': '枢密院', 'Plan': '中书省',
    'Review': '门下省', 'Dispatch': '尚书省', 'Doing': '执行层',
    'Blocked': '等待用户', 'Done': '',
}

# ══════════════════════════════════════════════
# 🛡️ 监察院（Web 版）
# ══════════════════════════════════════════════

PERMISSION_MATRIX = {
    ('Pending', 'Inbox'): ['皇上', '枢密院', '系统'],
    ('Inbox', 'Plan'): ['枢密院', '系统'],
    ('Plan', 'Review'): ['中书省', '系统'],
    ('Review', 'Dispatch'): ['门下省', '系统'],
    ('Review', 'Plan'): ['门下省', '系统'],
    ('Dispatch', 'Doing'): ['尚书省', '系统'],
    ('Doing', 'Done'): ['执行层', '尚书省', '系统'],
    ('Doing', 'Review'): ['执行层', '尚书省', '系统'],
    ('Doing', 'Blocked'): ['执行层', '尚书省', '系统'],
    ('Blocked', 'Doing'): ['皇上', '枢密院', '执行层', '尚书省', '系统'],
    ('Blocked', 'Done'): ['皇上', '系统'],
}
ALLOWED_TRANSITIONS = set(PERMISSION_MATRIX.keys())
MAX_REJECT_ROUNDS = 2

def sup_log(conn, level, check_type, result, task_id=None,
            from_dept=None, to_dept=None, action=None, detail='', blocked=False):
    conn.execute("""INSERT INTO supervision_log
        (at, level, check_type, task_id, from_dept, to_dept, action, result, detail, blocked)
        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
        (now_iso(), level, check_type, task_id, from_dept, to_dept, action, result, detail, 1 if blocked else 0))
    conn.commit()

def sup_check_transition(conn, task_id, old_state, new_state, from_dept=''):
    key = (old_state, new_state)
    if key not in ALLOWED_TRANSITIONS:
        sup_log(conn, 'danger', '状态合法性', f'拒绝: {old_state}→{new_state} 非法转移',
                task_id=task_id, from_dept=from_dept, action=f'{old_state}→{new_state}',
                detail='不在允许列表', blocked=True)
        return False
    allowed = PERMISSION_MATRIX.get(key, [])
    if allowed and from_dept and from_dept not in allowed:
        sup_log(conn, 'danger', '权限校验', f'拒绝: {from_dept} 无权 {old_state}→{new_state}',
                task_id=task_id, from_dept=from_dept, action=f'{old_state}→{new_state}',
                detail=f'不在允许列表: {allowed}', blocked=True)
        return False
    sup_log(conn, 'info', '状态合法性', f'通过: {old_state}→{new_state}',
            task_id=task_id, from_dept=from_dept, action=f'{old_state}→{new_state}')
    return True

def sup_check_reject(conn, task_id):
    row = conn.execute("SELECT review_round FROM tasks WHERE id = ?", (task_id,)).fetchone()
    if row and row['review_round'] >= MAX_REJECT_ROUNDS:
        sup_log(conn, 'warning', '封驳超限', f'拦截: 已封驳{row["review_round"]}轮',
                task_id=task_id, detail='封驳已达上限，强制准奏', blocked=False)
        return False
    sup_log(conn, 'info', '封驳检查', f'通过: {row["review_round"] if row else 0}/{MAX_REJECT_ROUNDS}轮',
            task_id=task_id)
    return True

@app.route('/')
def index():
    return send_from_directory(app.static_folder, 'index.html')

@app.route('/api/tasks')
def api_tasks():
    conn = get_conn()
    tasks = [dict(r) for r in conn.execute(
        "SELECT * FROM tasks WHERE archived = 0 ORDER BY created_at DESC"
    ).fetchall()]
    
    # 附加子任务统计
    for t in tasks:
        subs = conn.execute(
            "SELECT status, COUNT(*) as cnt FROM subtasks WHERE task_id = ? GROUP BY status",
            (t['id'],)
        ).fetchall()
        t['subtask_stats'] = {r['status']: r['cnt'] for r in subs}
        
        # 最新进展
        last_prog = conn.execute(
            "SELECT text, at FROM progress_log WHERE task_id = ? ORDER BY id DESC LIMIT 1",
            (t['id'],)
        ).fetchone()
        t['last_progress'] = dict(last_prog) if last_prog else None
    
    conn.close()
    return jsonify({'ok': True, 'tasks': tasks})

@app.route('/api/tasks/<task_id>')
def api_task_detail(task_id):
    conn = get_conn()
    task = conn.execute("SELECT * FROM tasks WHERE id = ?", (task_id,)).fetchone()
    if not task:
        conn.close()
        return jsonify({'ok': False, 'error': '任务不存在'}), 404
    
    task = dict(task)
    
    task['flows'] = [dict(r) for r in conn.execute(
        "SELECT * FROM flow_log WHERE task_id = ? ORDER BY id", (task_id,)
    ).fetchall()]
    
    task['progress'] = [dict(r) for r in conn.execute(
        "SELECT * FROM progress_log WHERE task_id = ? ORDER BY id", (task_id,)
    ).fetchall()]
    for p in task['progress']:
        try:
            p['todos'] = json.loads(p['todos']) if p['todos'] else []
        except:
            p['todos'] = []
    
    task['subtasks'] = [dict(r) for r in conn.execute(
        "SELECT * FROM subtasks WHERE task_id = ? ORDER BY id", (task_id,)
    ).fetchall()]
    
    conn.close()
    return jsonify({'ok': True, 'task': task})

@app.route('/api/tasks', methods=['POST'])
def api_create_task():
    data = request.json
    title = data.get('title', '').strip()
    if not title:
        return jsonify({'ok': False, 'error': '标题不能为空'}), 400
    
    conn = get_conn()
    task_id = gen_task_id(conn)
    t = now_iso()
    conn.execute(
        "INSERT INTO tasks (id, title, state, org, priority, created_at, updated_at) VALUES (?, ?, 'Pending', '', 'normal', ?, ?)",
        (task_id, title, t, t)
    )
    conn.execute(
        "INSERT INTO flow_log (task_id, at, from_dept, to_dept, remark) VALUES (?, ?, '皇上', '枢密院', ?)",
        (task_id, t, f'下旨：{title}')
    )
    conn.commit()
    conn.close()
    
    # ⚡ 自动推进：Pending → Inbox，触发枢密院
    _auto_dispatch(task_id, title)
    
    return jsonify({'ok': True, 'taskId': task_id})


def _auto_dispatch(task_id, title):
    """创建任务后自动推进到 Inbox 并通知枢密院"""
    conn = get_conn()
    t = now_iso()
    conn.execute("UPDATE tasks SET state = 'Inbox', org = '枢密院', updated_at = ? WHERE id = ?", (t, task_id))
    conn.execute("INSERT INTO flow_log (task_id, at, from_dept, to_dept, remark) VALUES (?, ?, '系统', '枢密院', '自动推进: Pending → Inbox')",
                 (task_id, t))
    conn.commit()
    conn.close()
    
    # 写入派发队列（daemons.py 自动派发线程会处理）
    queue_file = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), 'data', 'dispatch_queue.jsonl')
    entry = {
        'task_id': task_id,
        'agent_id': 'inbox',
        'message': f'📥 新旨意到达，请分拣处理。\n任务ID: {task_id}\n标题: {title}',
        'at': t,
        'status': 'queued',
    }
    try:
        with open(queue_file, 'a') as f:
            f.write(json.dumps(entry, ensure_ascii=False) + '\n')
    except:
        pass

@app.route('/api/tasks/<task_id>/advance', methods=['POST'])
def api_advance(task_id):
    data = request.json or {}
    caller = data.get('caller', '')  # 调用者身份：inbox/plan/review/dispatch/皇上/系统

    conn = get_conn()
    row = conn.execute("SELECT state, title, org FROM tasks WHERE id = ?", (task_id,)).fetchone()
    if not row:
        conn.close()
        return jsonify({'ok': False, 'error': '任务不存在'}), 404

    old_state = row['state']
    new_state = STATE_FLOW.get(old_state)
    if not new_state:
        conn.close()
        return jsonify({'ok': False, 'error': f'无法从 {old_state} 推进'}), 400

    # 🛡️ 监察院检查 — 用调用者身份校验，不是任务当前部门
    from_dept = caller or row['org'] or '系统'

    # 🛡️ 主Agent不能直接推进流程，必须走三省六部
    if caller == 'main':
        sup_log(conn, 'danger', '主Agent越权',
                f'拦截: main 试图直接推进 {task_id} ({old_state}→{new_state})',
                task_id=task_id, from_dept='main', action=f'{old_state}→{new_state}',
                detail='主Agent必须通过三省六部流程，不能直接推进', blocked=True)
        conn.close()
        return jsonify({'ok': False, 'error': '❌ 监察院拦截：主Agent不能直接推进政务流程，请通过三省六部'}), 403

    # 🛡️ 封驳检查：Review→Dispatch前必须确认没有未解决的封驳
    if old_state == 'Review':
        recent_logs = conn.execute(
            "SELECT text FROM progress_log WHERE task_id = ? ORDER BY id DESC LIMIT 3",
            (task_id,)
        ).fetchall()
        has_rejection = any('封驳' in (log['text'] or '') for log in recent_logs)
        if has_rejection:
            # 检查是否有准奏覆盖
            has_approval = any('准奏' in (log['text'] or '') for log in recent_logs)
            if not has_approval:
                sup_log(conn, 'danger', '封驳拦截',
                        f'拒绝: 门下省已封驳，未见准奏，不能推进到Dispatch',
                        task_id=task_id, from_dept=from_dept, blocked=True)
                conn.close()
                return jsonify({'ok': False, 'error': '❌ 监察院拦截：门下省已封驳，必须先修改方案或取得准奏才能推进'}), 403

    if not sup_check_transition(conn, task_id, old_state, new_state, from_dept):
        conn.close()
        return jsonify({'ok': False, 'error': f'监察院拦截：{from_dept} 无权执行 {old_state}→{new_state}'}), 403

    t = now_iso()
    new_org = STATE_ORG.get(new_state, '')
    from_dept_display = STATE_ORG.get(old_state, '')

    conn.execute("UPDATE tasks SET state = ?, org = ?, updated_at = ? WHERE id = ?",
                 (new_state, new_org, t, task_id))
    conn.execute("INSERT INTO flow_log (task_id, at, from_dept, to_dept, remark) VALUES (?, ?, ?, ?, ?)",
                 (task_id, t, from_dept_display, new_org, f'状态推进: {old_state} → {new_state}'))
    conn.commit()
    conn.close()
    return jsonify({'ok': True, 'oldState': old_state, 'newState': new_state})

@app.route('/api/tasks/<task_id>/reject', methods=['POST'])
def api_reject(task_id):
    data = request.json or {}
    reason = data.get('reason', '方案需修改')
    caller = data.get('caller', '')

    # 🛡️ 主Agent不能直接封驳
    if caller == 'main':
        conn = get_conn()
        sup_log(conn, 'danger', '主Agent越权',
                f'拦截: main 试图封驳 {task_id}',
                task_id=task_id, from_dept='main',
                detail='主Agent不能直接封驳', blocked=True)
        conn.close()
        return jsonify({'ok': False, 'error': '❌ 监察院拦截：主Agent不能直接封驳，请通过门下省'}), 403

    conn = get_conn()
    row = conn.execute("SELECT state, review_round FROM tasks WHERE id = ?", (task_id,)).fetchone()
    if not row:
        conn.close()
        return jsonify({'ok': False, 'error': '任务不存在'}), 404
    
    if row['state'] != 'Review':
        conn.close()
        return jsonify({'ok': False, 'error': '只有 Review 状态才能封驳'}), 400
    
    # 🛡️ 监察院：封驳轮次检查
    if not sup_check_reject(conn, task_id):
        # 封驳超限：强制准奏，直接推进到 Dispatch 状态
        t = now_iso()
        conn.execute("UPDATE tasks SET state = 'Dispatch', org = '尚书省', updated_at = ? WHERE id = ?",
                     (t, task_id))
        conn.execute("INSERT INTO flow_log (task_id, at, from_dept, to_dept, remark) VALUES (?, ?, '门下省', '尚书省', ?)",
                     (task_id, t, '封驳超限，强制准奏'))
        conn.commit()
        conn.close()
        return jsonify({'ok': True, 'force_advance': True, 'new_state': 'Dispatch'})
    
    new_round = row['review_round'] + 1
    t = now_iso()
    conn.execute("UPDATE tasks SET state = 'Plan', org = '中书省', review_round = ?, updated_at = ? WHERE id = ?",
                 (new_round, t, task_id))
    conn.execute("INSERT INTO flow_log (task_id, at, from_dept, to_dept, remark) VALUES (?, ?, '门下省', '中书省', ?)",
                 (task_id, t, f'🚫 封驳（第{new_round}轮）: {reason}'))
    conn.commit()
    conn.close()
    return jsonify({'ok': True, 'round': new_round})

@app.route('/api/tasks/<task_id>/done', methods=['POST'])
def api_done(task_id):
    data = request.json or {}
    output = data.get('output', '')
    caller = data.get('caller', '')

    # 🛡️ 主Agent不能直接标记完成
    if caller == 'main':
        conn = get_conn()
        sup_log(conn, 'danger', '主Agent越权',
                f'拦截: main 试图完成 {task_id}',
                task_id=task_id, from_dept='main',
                detail='主Agent不能直接完成任务', blocked=True)
        conn.close()
        return jsonify({'ok': False, 'error': '❌ 监察院拦截：主Agent不能直接完成任务，请通过执行层'}), 403

    conn = get_conn()
    row = conn.execute("SELECT state FROM tasks WHERE id = ?", (task_id,)).fetchone()
    if not row:
        conn.close()
        return jsonify({'ok': False, 'error': '任务不存在'}), 404
    
    # 🛡️ 监察院：只能从 Doing/Review 完成
    if row['state'] not in ('Doing', 'Review'):
        sup_log(conn, 'danger', '完成校验', f'拒绝: 状态{row["state"]}不能直接完成',
                task_id=task_id, detail='必须从 Doing 或 Review 完成', blocked=True)
        conn.close()
        return jsonify({'ok': False, 'error': f'监察院拦截：状态为 {row["state"]}，不能直接完成'}), 403
    
    # 🛡️ 产出质量校验：不接受空话完成
    if len(output.strip()) < 30:
        sup_log(conn, 'danger', '完成校验', f'拒绝: 产出过短({len(output)}字符)',
                task_id=task_id, blocked=True)
        conn.close()
        return jsonify({'ok': False, 'error': f'❌ 监察院拦截：产出不足30字符（当前{len(output)}字符），不能标完成。产出必须包含实质证据（PR链接、文件路径、代码提交等）'}), 403
    
    # 🛡️ 必须有实质证据
    evidence_patterns = ['http', 'github.com', '.py', '.js', '.md', 'PR #', 'PR#', 'pull/', 'commit', '部署', '已提交', '已合并', '已发布', '文件:', '路径:']
    has_evidence = any(p.lower() in output.lower() for p in evidence_patterns)
    if not has_evidence:
        sup_log(conn, 'danger', '完成校验', '拒绝: 产出无实质证据',
                task_id=task_id, blocked=True)
        conn.close()
        return jsonify({'ok': False, 'error': '❌ 监察院拦截：产出必须包含实质证据（PR链接、文件路径、代码提交等），光写文字不算完成'}), 403
    
    sup_log(conn, 'info', '完成校验', f'通过: {row["state"]}→Done', task_id=task_id)
    
    t = now_iso()
    conn.execute("UPDATE tasks SET state = 'Done', output = ?, updated_at = ? WHERE id = ?",
                 (output, t, task_id))
    conn.execute("INSERT INTO flow_log (task_id, at, from_dept, to_dept, remark) VALUES (?, ?, '执行层', '皇上', ?)",
                 (task_id, t, f'✅ 完成: {output}'))
    conn.commit()
    conn.close()
    return jsonify({'ok': True})

@app.route('/api/tasks/<task_id>/block', methods=['POST'])
def api_block(task_id):
    """标记任务阻塞 — 需要用户介入"""
    data = request.json or {}
    reason = data.get('reason', '需要用户提供条件')
    caller = data.get('caller', '')

    conn = get_conn()
    row = conn.execute("SELECT state FROM tasks WHERE id = ?", (task_id,)).fetchone()
    if not row:
        conn.close()
        return jsonify({'ok': False, 'error': '任务不存在'}), 404

    old_state = row['state']
    if old_state not in ('Doing', 'Dispatch'):
        conn.close()
        return jsonify({'ok': False, 'error': f'状态 {old_state} 不能阻塞'}), 400

    t = now_iso()
    conn.execute("UPDATE tasks SET state = 'Blocked', block = ?, updated_at = ? WHERE id = ?",
                 (f'🛑 {reason}', t, task_id))
    conn.execute("INSERT INTO flow_log (task_id, at, from_dept, to_dept, remark) VALUES (?, ?, ?, '等待用户', ?)",
                 (task_id, t, STATE_ORG.get(old_state, ''), f'阻塞：{reason}'))
    conn.execute("INSERT INTO progress_log (task_id, at, agent, text) VALUES (?, ?, '执行层', ?)",
                 (task_id, t, f'🛑 任务阻塞：{reason}\n需要用户介入后才能继续。'))
    sup_log(conn, 'info', '阻塞标记', f'{old_state}→Blocked: {reason}', task_id=task_id)
    conn.commit()
    conn.close()
    return jsonify({'ok': True, 'state': 'Blocked'})

@app.route('/api/tasks/<task_id>/unblock', methods=['POST'])
def api_unblock(task_id):
    """解除阻塞 — 恢复执行"""
    conn = get_conn()
    row = conn.execute("SELECT state FROM tasks WHERE id = ?", (task_id,)).fetchone()
    if not row:
        conn.close()
        return jsonify({'ok': False, 'error': '任务不存在'}), 404

    if row['state'] != 'Blocked':
        conn.close()
        return jsonify({'ok': False, 'error': f'任务不在阻塞状态: {row["state"]}'}), 400

    t = now_iso()
    conn.execute("UPDATE tasks SET state = 'Doing', block = '', updated_at = ? WHERE id = ?", (t, task_id))
    conn.execute("INSERT INTO flow_log (task_id, at, from_dept, to_dept, remark) VALUES (?, ?, '等待用户', '执行层', '用户解除阻塞，恢复执行')",
                 (task_id, t))
    conn.execute("INSERT INTO progress_log (task_id, at, agent, text) VALUES (?, ?, '皇上', '✅ 用户已解除阻塞，恢复执行')",
                 (task_id, t))
    sup_log(conn, 'info', '解除阻塞', 'Blocked→Doing', task_id=task_id)
    conn.commit()
    conn.close()
    return jsonify({'ok': True, 'state': 'Doing'})

@app.route('/api/tasks/<task_id>/progress', methods=['POST'])
def api_progress(task_id):
    data = request.json or {}
    text = data.get('text', '')
    todos_str = data.get('todos', '')
    
    todos = []
    if todos_str:
        for item in todos_str.split('|'):
            item = item.strip()
            if not item:
                continue
            status = 'not-started'
            if '✅' in item:
                status = 'completed'
            elif '🔄' in item:
                status = 'in-progress'
            clean = item.replace('✅', '').replace('🔄', '').strip()
            todos.append({'title': clean, 'status': status})
    
    conn = get_conn()
    t = now_iso()
    conn.execute("INSERT INTO progress_log (task_id, at, agent, text, todos) VALUES (?, ?, ?, ?, ?)",
                 (task_id, t, '', text, json.dumps(todos, ensure_ascii=False)))
    conn.execute("UPDATE tasks SET updated_at = ? WHERE id = ?", (t, task_id))
    conn.commit()
    conn.close()
    return jsonify({'ok': True})

@app.route('/api/tasks/<task_id>/stop', methods=['POST'])
def api_stop(task_id):
    data = request.json or {}
    reason = data.get('reason', '')
    
    conn = get_conn()
    row = conn.execute("SELECT state FROM tasks WHERE id = ?", (task_id,)).fetchone()
    if not row:
        conn.close()
        return jsonify({'ok': False, 'error': '任务不存在'}), 404
    
    t = now_iso()
    conn.execute("UPDATE tasks SET block = ?, updated_at = ? WHERE id = ?",
                 (f'[STOPPED:{row["state"]}] {reason}', t, task_id))
    conn.commit()
    conn.close()
    return jsonify({'ok': True})

@app.route('/api/tasks/<task_id>/resume', methods=['POST'])
def api_resume(task_id):
    conn = get_conn()
    row = conn.execute("SELECT block FROM tasks WHERE id = ?", (task_id,)).fetchone()
    if not row:
        conn.close()
        return jsonify({'ok': False, 'error': '任务不存在'}), 404
    
    block = row['block'] or ''
    if block.startswith('[STOPPED:'):
        t = now_iso()
        conn.execute("UPDATE tasks SET block = '无', updated_at = ? WHERE id = ?", (t, task_id))
        conn.commit()
    conn.close()
    return jsonify({'ok': True})

@app.route('/api/selfheal')
def api_selfheal():
    """自愈系统状态 — 监察院三道防线"""
    import subprocess
    result = {'layers': {}, 'incidents': [], 'backups': []}

    selfheal_dir = os.path.join(os.path.expanduser('~/.openclaw'), 'selfheal')

    # L1 配置保险
    config_status = 'unknown'
    try:
        with open(os.path.join(os.path.expanduser('~/.openclaw'), 'openclaw.json')) as f:
            json.load(f)
        config_status = 'ok'
    except:
        config_status = 'corrupt'

    backup_count = 0
    backup_dir = os.path.join(selfheal_dir, 'config-backups')
    if os.path.isdir(backup_dir):
        backup_count = len([f for f in os.listdir(backup_dir) if f.startswith('openclaw_') and f.endswith('.json')])
        for f in sorted(os.listdir(backup_dir), reverse=True)[:5]:
            if f.startswith('openclaw_') and f.endswith('.json'):
                fp = os.path.join(backup_dir, f)
                valid = False
                try:
                    with open(fp) as fh:
                        json.load(fh)
                    valid = True
                except:
                    pass
                result['backups'].append({
                    'name': f,
                    'time': datetime.fromtimestamp(os.path.getmtime(fp)).strftime('%m-%d %H:%M'),
                    'size': os.path.getsize(fp),
                    'valid': valid,
                })

    lock_file = os.path.join(selfheal_dir, '.config-readonly')
    is_locked = os.path.exists(lock_file)

    result['layers']['L1'] = {
        'name': '配置保险',
        'emoji': '🔒',
        'status': config_status,
        'detail': f'备份{backup_count}个 | {"只读锁定" if is_locked else "可写"}',
        'color': '#22c55e' if config_status == 'ok' else '#ef4444',
    }

    # L2 Watchdog
    gw_alive = False
    gw_pid = None
    try:
        r = subprocess.run(['pgrep', '-f', 'openclaw-gateway'],
                         capture_output=True, text=True, timeout=3)
        gw_pid = r.stdout.strip().split('\n')[0] if r.stdout.strip() else None
        gw_alive = gw_pid is not None
    except:
        pass

    gw_http = False
    try:
        r = subprocess.run(
            ['curl', '-s', '-o', '/dev/null', '-w', '%{http_code}',
             '--connect-timeout', '3', '--max-time', '5', 'http://127.0.0.1:18789'],
            capture_output=True, text=True, timeout=10)
        gw_http = r.stdout.strip() in ('200', '301', '302', '404')
    except:
        pass

    watchdog_state = {}
    watchdog_file = os.path.join(selfheal_dir, 'watchdog-state.json')
    try:
        with open(watchdog_file) as f:
            watchdog_state = json.load(f)
    except:
        pass

    restarts = len(watchdog_state.get('restarts', []))
    consec = watchdog_state.get('consecutiveFailures', 0)

    result['layers']['L2'] = {
        'name': '进程守护',
        'emoji': '🐕',
        'status': 'ok' if gw_alive and gw_http else ('stalled' if gw_alive else 'down'),
        'detail': f'PID:{gw_pid or "N/A"} | HTTP:{"✅" if gw_http else "❌"} | 本小时重启{restarts}次',
        'color': '#22c55e' if gw_alive and gw_http else ('#f59e0b' if gw_alive else '#ef4444'),
    }

    # L3 SelfHealer
    selfheal_alive = False
    try:
        r = subprocess.run(['pgrep', '-f', 'selfheal.py'],
                         capture_output=True, text=True, timeout=3)
        selfheal_alive = bool(r.stdout.strip())
    except:
        pass

    backup_gw_alive = False
    try:
        r = subprocess.run(
            ['curl', '-s', '-o', '/dev/null', '-w', '%{http_code}',
             '--connect-timeout', '3', '--max-time', '5', 'http://127.0.0.1:18790'],
            capture_output=True, text=True, timeout=10)
        backup_gw_alive = r.stdout.strip() in ('200',)
    except:
        pass

    # 读取最近事件
    selfheal_state_file = os.path.join(selfheal_dir, 'selfheal-state.json')
    try:
        with open(selfheal_state_file) as f:
            sh_state = json.load(f)
        result['incidents'] = sh_state.get('incidents', [])[-10:]
        result['totalRestarts'] = sh_state.get('totalRestarts', 0)
        result['totalConfigRepairs'] = sh_state.get('totalConfigRepairs', 0)
    except:
        pass

    result['layers']['L3'] = {
        'name': '智能兜底',
        'emoji': '🏥',
        'status': 'ok' if selfheal_alive else 'down',
        'detail': f'SelfHealer:{"✅" if selfheal_alive else "❌"} | 备用网关:{"✅" if backup_gw_alive else "❌"} (18790)',
        'color': '#22c55e' if selfheal_alive else '#ef4444',
    }

    # 总体
    all_ok = (config_status == 'ok') and gw_alive and gw_http and selfheal_alive
    result['overall'] = 'healthy' if all_ok else ('warning' if gw_alive else 'critical')
    result['timestamp'] = now_iso()

    return jsonify({'ok': True, 'selfheal': result})


@app.route('/api/threads')
def api_threads():
    """守护线程健康检查"""
    import threading
    threads = {}
    for t in threading.enumerate():
        threads[t.name] = {
            'alive': t.is_alive(),
            'daemon': t.daemon,
        }
    
    expected = ['dispatch', 'timeout', 'hotreload', 'chain', 'queue', 'MainThread']
    missing = [name for name in expected if name not in threads]
    
    return jsonify({
        'ok': True,
        'threads': threads,
        'missing': missing,
        'healthy': len(missing) == 0,
        'total': len(threads)
    })


@app.route('/api/live-feed')
def api_live_feed():
    """实时通讯：获取最近所有Agent的回奏内容"""
    conn = get_conn()
    limit = request.args.get('limit', 40, type=int)
    
    # 联查 progress_log + tasks，拿到最近的Agent回复
    rows = conn.execute("""
        SELECT p.id, p.task_id, p.at, p.agent, p.text,
               t.title as task_title, t.state as task_state
        FROM progress_log p
        LEFT JOIN tasks t ON p.task_id = t.id
        WHERE p.text != ''
        ORDER BY p.id DESC LIMIT ?
    """, (limit,)).fetchall()
    
    feed = []
    for r in rows:
        feed.append({
            'id': r['id'],
            'taskId': r['task_id'],
            'taskTitle': r['task_title'] or '',
            'taskState': r['task_state'] or '',
            'at': r['at'],
            'agent': r['agent'] or '未知',
            'text': r['text'] or '',
        })
    
    # 最新一条ID（用于检测新消息）
    latest_id = feed[0]['id'] if feed else 0
    
    conn.close()
    return jsonify({'ok': True, 'feed': feed, 'latestId': latest_id})


@app.route('/api/stats')
def api_stats():
    conn = get_conn()
    rows = conn.execute("SELECT state, COUNT(*) as cnt FROM tasks WHERE archived = 0 GROUP BY state").fetchall()
    state_counts = {r['state']: r['cnt'] for r in rows}
    total = conn.execute("SELECT COUNT(*) as cnt FROM tasks WHERE archived = 0").fetchone()['cnt']
    done = conn.execute("SELECT COUNT(*) as cnt FROM tasks WHERE state = 'Done'").fetchone()['cnt']
    conn.close()
    return jsonify({'ok': True, 'total': total, 'done': done, 'byState': state_counts})


@app.route('/api/outcomes')
def api_outcomes():
    """最近的任务结果 — 通知用户完成/阻塞/失败"""
    conn = get_conn()
    since = request.args.get('since', '')  # ISO timestamp, e.g. 2026-03-23T03:00:00
    limit = request.args.get('limit', 10, type=int)

    if since:
        rows = conn.execute("""
            SELECT t.id, t.title, t.state, t.output, t.block, t.updated_at,
                   (SELECT text FROM progress_log WHERE task_id = t.id ORDER BY id DESC LIMIT 1) as last_msg
            FROM tasks t
            WHERE t.state IN ('Done', 'Blocked') AND t.updated_at > ? AND t.archived = 0
            ORDER BY t.updated_at DESC LIMIT ?
        """, (since, limit)).fetchall()
    else:
        rows = conn.execute("""
            SELECT t.id, t.title, t.state, t.output, t.block, t.updated_at,
                   (SELECT text FROM progress_log WHERE task_id = t.id ORDER BY id DESC LIMIT 1) as last_msg
            FROM tasks t
            WHERE t.state IN ('Done', 'Blocked') AND t.archived = 0
            ORDER BY t.updated_at DESC LIMIT ?
        """, (limit,)).fetchall()

    outcomes = []
    for r in rows:
        outcomes.append({
            'id': r['id'],
            'title': r['title'],
            'state': r['state'],
            'output': r['output'] or '',
            'block': r['block'] or '',
            'updatedAt': r['updated_at'],
            'lastMessage': r['last_msg'] or '',
        })

    conn.close()
    return jsonify({'ok': True, 'outcomes': outcomes})

# ══════════════════════════════════════════════
# 🛡️ 监察院 API
# ══════════════════════════════════════════════

@app.route('/api/supervision')
def api_supervision():
    """获取监察院审计日志"""
    conn = get_conn()
    limit = request.args.get('limit', 50, type=int)
    level = request.args.get('level', None)
    
    if level:
        logs = [dict(r) for r in conn.execute(
            "SELECT * FROM supervision_log WHERE level = ? ORDER BY id DESC LIMIT ?",
            (level, limit)
        ).fetchall()]
    else:
        logs = [dict(r) for r in conn.execute(
            "SELECT * FROM supervision_log ORDER BY id DESC LIMIT ?",
            (limit,)
        ).fetchall()]
    
    # 统计
    stats = {}
    for row in conn.execute("SELECT level, COUNT(*) as cnt FROM supervision_log GROUP BY level").fetchall():
        stats[row['level']] = row['cnt']
    total = conn.execute("SELECT COUNT(*) as cnt FROM supervision_log").fetchone()['cnt']
    blocked = conn.execute("SELECT COUNT(*) as cnt FROM supervision_log WHERE blocked = 1").fetchone()['cnt']
    
    conn.close()
    return jsonify({'ok': True, 'logs': logs, 'stats': stats, 'total': total, 'blocked': blocked})

# ══════════════════════════════════════════════
# 🧠 智囊阁 API
# ══════════════════════════════════════════════

@app.route('/api/health')
def api_health():
    """智能决策中心：系统健康检查"""
    import subprocess
    
    health = {}
    
    # 1. Gateway 状态
    try:
        r = subprocess.run(['pgrep', '-f', 'openclaw-gateway'], capture_output=True, text=True, timeout=3)
        health['gateway'] = {'status': 'up' if r.stdout.strip() else 'down', 'pid': r.stdout.strip() or 'N/A'}
    except:
        health['gateway'] = {'status': 'unknown', 'pid': 'N/A'}
    
    # 2. 看板服务（自身）
    health['dashboard'] = {'status': 'up', 'port': 7891}
    
    # 3. 监察院状态
    conn = get_conn()
    sup_recent = conn.execute("SELECT COUNT(*) as cnt FROM supervision_log WHERE at > datetime('now', '-1 hour')").fetchone()['cnt']
    sup_blocked = conn.execute("SELECT COUNT(*) as cnt FROM supervision_log WHERE blocked = 1 AND at > datetime('now', '-1 hour')").fetchone()['cnt']
    health['supervision'] = {'status': 'up' if sup_recent > 0 else 'idle', 'recent_checks': sup_recent, 'recent_blocks': sup_blocked}
    
    # 4. 任务健康度
    total_tasks = conn.execute("SELECT COUNT(*) as cnt FROM tasks WHERE archived = 0").fetchone()['cnt']
    stalled = conn.execute("SELECT COUNT(*) as cnt FROM tasks WHERE state NOT IN ('Done','Cancelled','Pending') AND updated_at < datetime('now', '-5 minutes') AND archived = 0").fetchone()['cnt']
    health['tasks'] = {'total': total_tasks, 'stalled': stalled, 'status': 'healthy' if stalled == 0 else 'warning'}
    
    # 5. Agent workspace 检查
    agents_status = []
    oc_home = os.path.expanduser('~/.openclaw')
    for item in sorted(os.listdir(oc_home)):
        if item.startswith('workspace-'):
            agent_id = item.replace('workspace-', '')
            ws = os.path.join(oc_home, item)
            soul = os.path.join(ws, 'SOUL.md')
            agents_status.append({
                'id': agent_id,
                'hasWorkspace': os.path.isdir(ws),
                'hasSoul': os.path.exists(soul),
                'status': 'ok' if os.path.isdir(ws) and os.path.exists(soul) else 'warning'
            })
    health['agents'] = agents_status
    
    # 6. systemd 服务
    try:
        r = subprocess.run(['systemctl', 'is-active', 'sansheng'], capture_output=True, text=True, timeout=3)
        health['sansheng'] = {'status': r.stdout.strip()}
    except:
        health['sansheng'] = {'status': 'unknown'}
    
    try:
        r = subprocess.run(['systemctl', 'is-active', 'gatekeeper'], capture_output=True, text=True, timeout=3)
        health['gatekeeper'] = {'status': r.stdout.strip()}
    except:
        health['gatekeeper'] = {'status': 'unknown'}
    
    # 读取门神状态文件
    try:
        gk_status_file = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), 'data', 'gatekeeper_status.json')
        if os.path.exists(gk_status_file):
            with open(gk_status_file) as f:
                health['gatekeeper_detail'] = json.load(f)
    except:
        pass
    
    # 7. 监察院拦截率
    total_sup = conn.execute("SELECT COUNT(*) as cnt FROM supervision_log").fetchone()['cnt']
    total_blocked = conn.execute("SELECT COUNT(*) as cnt FROM supervision_log WHERE blocked = 1").fetchone()['cnt']
    block_rate = round(total_blocked / total_sup * 100, 1) if total_sup > 0 else 0
    health['blockRate'] = block_rate
    
    conn.close()
    return jsonify({'ok': True, 'health': health})


# ══════════════════════════════════════════════
# 📊 部门活动统计 API
# ══════════════════════════════════════════════

@app.route('/api/departments')
def api_departments():
    """各部门活动统计 — 每个部门做了什么"""
    conn = get_conn()
    
    DEPTS = {
        '枢密院': {'emoji': '📥', 'role': '消息分拣', 'color': '#3b82f6'},
        '中书省': {'emoji': '📝', 'role': '方案规划', 'color': '#f59e0b'},
        '门下省': {'emoji': '🔍', 'role': '审议把关', 'color': '#ef4444'},
        '尚书省': {'emoji': '📮', 'role': '派发执行', 'color': '#8b5cf6'},
        '执行层': {'emoji': '🔨', 'role': '任务执行', 'color': '#10b981'},
        '系统':   {'emoji': '⚙️', 'role': '系统自动', 'color': '#64748b'},
        '皇上':   {'emoji': '👑', 'role': '下达旨意', 'color': '#fbbf24'},
    }
    
    departments = []
    for dept, info in DEPTS.items():
        # 从 flow_log 统计：该部门发起的流转次数
        from_count = conn.execute(
            "SELECT COUNT(*) as cnt FROM flow_log WHERE from_dept = ?", (dept,)
        ).fetchone()['cnt']
        
        # 该部门接收的流转次数
        to_count = conn.execute(
            "SELECT COUNT(*) as cnt FROM flow_log WHERE to_dept = ?", (dept,)
        ).fetchone()['cnt']
        
        # 最近活动
        recent = conn.execute(
            "SELECT at, from_dept, to_dept, remark FROM flow_log WHERE from_dept = ? OR to_dept = ? ORDER BY id DESC LIMIT 3",
            (dept, dept)
        ).fetchall()
        
        # 当前负责的任务数
        active_tasks = conn.execute(
            "SELECT COUNT(*) as cnt FROM tasks WHERE org = ? AND state NOT IN ('Done','Cancelled') AND archived = 0",
            (dept,)
        ).fetchone()['cnt']
        
        # 该部门相关的监察院日志
        sup_count = conn.execute(
            "SELECT COUNT(*) as cnt FROM supervision_log WHERE from_dept = ?", (dept,)
        ).fetchone()['cnt']
        sup_blocked = conn.execute(
            "SELECT COUNT(*) as cnt FROM supervision_log WHERE from_dept = ? AND blocked = 1", (dept,)
        ).fetchone()['cnt']
        
        recent_list = []
        for r in recent:
            recent_list.append({
                'at': r['at'][:16] if r['at'] else '',
                'from': r['from_dept'],
                'to': r['to_dept'],
                'remark': r['remark'] or '',
            })
        
        departments.append({
            'id': dept,
            'emoji': info['emoji'],
            'role': info['role'],
            'color': info['color'],
            'fromCount': from_count,
            'toCount': to_count,
            'activeTasks': active_tasks,
            'supChecks': sup_count,
            'supBlocked': sup_blocked,
            'recent': recent_list,
        })
    
    # 总体统计
    total_flows = conn.execute("SELECT COUNT(*) as cnt FROM flow_log").fetchone()['cnt']
    total_tasks = conn.execute("SELECT COUNT(*) as cnt FROM tasks WHERE archived = 0").fetchone()['cnt']
    done_tasks = conn.execute("SELECT COUNT(*) as cnt FROM tasks WHERE state = 'Done' AND archived = 0").fetchone()['cnt']
    rejected = conn.execute("SELECT COUNT(*) as cnt FROM flow_log WHERE remark LIKE '%封驳%'").fetchone()['cnt']
    
    conn.close()
    
    return jsonify({
        'ok': True,
        'departments': departments,
        'summary': {
            'totalFlows': total_flows,
            'totalTasks': total_tasks,
            'doneTasks': done_tasks,
            'rejected': rejected,
        }
    })


# ══════════════════════════════════════════════
# ⚙️ 配置中心 API
# ══════════════════════════════════════════════

@app.route('/api/config-center')
def api_config_center():
    """配置中心：技能、Agent配置、密钥、文件状态"""
    import subprocess
    
    result = {}
    oc_home = os.path.expanduser('~/.openclaw')
    cfg_path = os.path.join(oc_home, 'openclaw.json')
    
    # 1. 读取 openclaw.json
    try:
        with open(cfg_path) as f:
            cfg = json.load(f)
    except:
        cfg = {}
    
    # 2. Agent 配置总览
    agents_list = cfg.get('agents', {}).get('list', [])
    agents_info = []
    for ag in agents_list:
        aid = ag.get('id', '')
        ws = ag.get('workspace', '')
        ws_path = ws or os.path.join(oc_home, f'workspace-{aid}')
        
        # 检查文件完整性
        files = {}
        for fname in ['SOUL.md', 'AGENTS.md']:
            fpath = os.path.join(ws_path, fname)
            files[fname] = {
                'exists': os.path.exists(fpath),
                'size': os.path.getsize(fpath) if os.path.exists(fpath) else 0,
                'modified': datetime.fromtimestamp(os.path.getmtime(fpath)).isoformat() if os.path.exists(fpath) else None,
            }
        
        # 权限
        allow = ag.get('subagents', {}).get('allowAgents', [])
        
        agents_info.append({
            'id': aid,
            'workspace': ws_path,
            'permissions': allow,
            'files': files,
        })
    result['agents'] = agents_info
    
    # 3. 技能清单（扫描所有 workspace 的 skills 目录）
    skills = []
    for ag in agents_info:
        skills_dir = os.path.join(ag['workspace'], 'skills')
        if os.path.isdir(skills_dir):
            for skill in os.listdir(skills_dir):
                skill_path = os.path.join(skills_dir, skill)
                if os.path.isdir(skill_path):
                    skill_md = os.path.join(skill_path, 'SKILL.md')
                    skills.append({
                        'name': skill,
                        'agent': ag['id'],
                        'hasSkillMd': os.path.exists(skill_md),
                    })
    result['skills'] = skills
    
    # 4. Auth / 密钥状态（不显示内容，只显示是否存在）
    auth_info = []
    for ag in agents_info:
        auth_path = os.path.join(oc_home, 'agents', ag['id'], 'agent', 'auth-profiles.json')
        exists = os.path.exists(auth_path)
        size = os.path.getsize(auth_path) if exists else 0
        auth_info.append({
            'agent': ag['id'],
            'hasAuth': exists,
            'size': size,
        })
    result['auth'] = auth_info
    
    # 5. 模型配置
    models = cfg.get('agents', {}).get('defaults', {}).get('models', {})
    result['models'] = list(models.keys())
    
    # 6. 目录结构
    dirs = []
    for item in sorted(os.listdir(oc_home)):
        full = os.path.join(oc_home, item)
        if os.path.isdir(full) and not item.startswith('.'):
            size = sum(os.path.getsize(os.path.join(dp, f)) for dp, dn, fns in os.walk(full) for f in fns if os.path.exists(os.path.join(dp, f)))
            dirs.append({'name': item, 'sizeKB': round(size / 1024, 1)})
    result['directories'] = dirs
    
    # 7. 最近配置变更（从 openclaw.json 的修改时间）
    try:
        cfg_mtime = datetime.fromtimestamp(os.path.getmtime(cfg_path)).isoformat()
    except:
        cfg_mtime = 'unknown'
    result['lastConfigChange'] = cfg_mtime
    
    # 8. 配置备份
    backups = []
    bak_dir = oc_home
    if os.path.isdir(bak_dir):
        for f in os.listdir(bak_dir):
            if f.endswith('.bak') or '.bak.' in f:
                backups.append(f)
    result['backups'] = backups[-10:]  # 最近10个
    
    return jsonify({'ok': True, 'config': result})


@app.route('/api/agent-activity')
def api_agent_activity():
    """Agent运行日志 — 各部门做了什么"""
    conn = get_conn()
    hours = int(request.args.get('hours', 24))
    limit = int(request.args.get('limit', 50))
    
    rows = conn.execute("""SELECT * FROM agent_activity_log 
        WHERE at > datetime('now', ? || ' hours') 
        ORDER BY at DESC LIMIT ?""", (str(-hours), limit)).fetchall()
    
    logs = [dict(r) for r in rows]
    
    # 各Agent活跃度统计
    stats = conn.execute("""SELECT agent_id, COUNT(*) as cnt, 
        SUM(CASE WHEN status='ok' THEN 1 ELSE 0 END) as ok_cnt,
        SUM(CASE WHEN status='error' THEN 1 ELSE 0 END) as err_cnt
        FROM agent_activity_log 
        WHERE at > datetime('now', ? || ' hours')
        GROUP BY agent_id ORDER BY cnt DESC""", (str(-hours),)).fetchall()
    
    conn.close()
    return jsonify({
        'ok': True, 
        'logs': logs, 
        'stats': [dict(s) for s in stats],
        'hours': hours
    })


@app.route('/api/gateway/restart', methods=['POST'])
def api_gateway_restart():
    """太上皇特权：重启朝政（Gateway）"""
    import subprocess
    try:
        sup_log(conn, 'warning', '太上皇特权', '重启朝政（Gateway SIGUSR1）',
                from_dept='太上皇', action='gateway-restart', detail='手动触发重启')
    except:
        pass
    try:
        # 找到 gateway PID 发 SIGUSR1
        r = subprocess.run(['pgrep', '-f', 'openclaw-gateway'], capture_output=True, text=True, timeout=3)
        pids = r.stdout.strip().split('\n')
        for pid in pids:
            if pid.strip():
                subprocess.run(['kill', '-SIGUSR1', pid.strip()], timeout=3)
        return jsonify({'ok': True, 'message': '重启信号已发送'})
    except Exception as e:
        return jsonify({'ok': False, 'error': str(e)}), 500


# ══════════════════════════════════════════════
# ⚡ 军机处 API
# ══════════════════════════════════════════════

@app.route('/api/military/tasks')
def api_military_tasks():
    """军机处：获取所有紧急任务"""
    conn = get_conn()
    tasks = [dict(r) for r in conn.execute(
        "SELECT * FROM tasks WHERE priority = 'urgent' AND archived = 0 ORDER BY created_at DESC"
    ).fetchall()]
    for t in tasks:
        # 最新进展
        last_prog = conn.execute(
            "SELECT text, at FROM progress_log WHERE task_id = ? ORDER BY id DESC LIMIT 1",
            (t['id'],)
        ).fetchone()
        t['last_progress'] = dict(last_prog) if last_prog else None
    conn.close()
    return jsonify({'ok': True, 'tasks': tasks})


@app.route('/api/military/tasks', methods=['POST'])
def api_military_create():
    """军机处：创建紧急任务（跳过所有审批）"""
    data = request.json
    title = data.get('title', '').strip()
    if not title:
        return jsonify({'ok': False, 'error': '标题不能为空'}), 400

    conn = get_conn()
    task_id = gen_task_id(conn)
    t = now_iso()
    conn.execute(
        "INSERT INTO tasks (id, title, state, org, priority, created_at, updated_at) VALUES (?, ?, 'Doing', '军机处', 'urgent', ?, ?)",
        (task_id, title, t, t)
    )
    conn.execute(
        "INSERT INTO flow_log (task_id, at, from_dept, to_dept, remark) VALUES (?, ?, '太上皇', '军机处', ?)",
        (task_id, t, f'⚡加急：{title}')
    )
    sup_log(conn, 'info', '军机处直达',
            f'加急任务创建: {task_id} - {title}',
            task_id=task_id, from_dept='太上皇', to_dept='军机处',
            action='urgent-create', detail='跳过三省六部审批，直接执行')
    conn.commit()
    conn.close()

    # 写入派发队列（派发给军机处Agent）
    queue_file = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), 'data', 'dispatch_queue.jsonl')
    entry = {
        'task_id': task_id,
        'agent_id': 'military',
        'message': f'⚡ 军机处加急任务到达！\n任务ID: {task_id}\n标题: {title}\n立即执行，完成后回奏太上皇。',
        'at': t,
        'status': 'queued',
        'urgent': True,
    }
    try:
        with open(queue_file, 'a') as f:
            f.write(json.dumps(entry, ensure_ascii=False) + '\n')
    except:
        pass

    return jsonify({'ok': True, 'taskId': task_id})


@app.route('/api/military/tasks/<task_id>/done', methods=['POST'])
def api_military_done(task_id):
    """军机处：完成紧急任务"""
    data = request.json or {}
    output = data.get('output', '')

    conn = get_conn()
    row = conn.execute("SELECT state, priority FROM tasks WHERE id = ?", (task_id,)).fetchone()
    if not row:
        conn.close()
        return jsonify({'ok': False, 'error': '任务不存在'}), 404
    if row['state'] != 'Doing':
        conn.close()
        return jsonify({'ok': False, 'error': f'军机处任务必须在 Doing 状态才能完成，当前: {row["state"]}'}), 400

    # 🛡️ 产出质量校验
    if len(output.strip()) < 30:
        sup_log(conn, 'danger', '军机处完成校验', f'拒绝: 产出过短({len(output)}字符)',
                task_id=task_id, blocked=True)
        conn.close()
        return jsonify({'ok': False, 'error': f'❌ 监察院拦截：产出不足30字符（当前{len(output)}字符），不能标完成'}), 403
    evidence_patterns = ['http', 'github.com', '.py', '.js', '.md', 'PR #', 'PR#', 'pull/', 'commit', '部署', '已提交', '已合并', '已发布', '文件:', '路径:']
    has_evidence = any(p.lower() in output.lower() for p in evidence_patterns)
    if not has_evidence:
        sup_log(conn, 'danger', '军机处完成校验', '拒绝: 产出无实质证据',
                task_id=task_id, blocked=True)
        conn.close()
        return jsonify({'ok': False, 'error': '❌ 监察院拦截：产出必须包含实质证据（PR链接、文件路径、代码提交等）'}), 403

    t = now_iso()
    conn.execute("UPDATE tasks SET state = 'Done', org = '', output = ?, updated_at = ? WHERE id = ?",
                 (output, t, task_id))
    conn.execute("INSERT INTO flow_log (task_id, at, from_dept, to_dept, remark) VALUES (?, ?, '军机处', '太上皇', ?)",
                 (task_id, t, f'⚡完成：{output}'))
    sup_log(conn, 'info', '军机处完成',
            f'加急任务完成: {task_id}',
            task_id=task_id, from_dept='军机处', to_dept='太上皇',
            action='urgent-done')
    conn.commit()
    conn.close()
    return jsonify({'ok': True})


@app.route('/api/military/tasks/<task_id>/progress', methods=['POST'])
def api_military_progress(task_id):
    """军机处：更新紧急任务进展"""
    data = request.json or {}
    text = data.get('text', '')

    conn = get_conn()
    row = conn.execute("SELECT state FROM tasks WHERE id = ?", (task_id,)).fetchone()
    if not row:
        conn.close()
        return jsonify({'ok': False, 'error': '任务不存在'}), 404

    t = now_iso()
    conn.execute("INSERT INTO progress_log (task_id, at, agent, text) VALUES (?, ?, '军机处', ?)",
                 (task_id, t, text))
    conn.execute("UPDATE tasks SET updated_at = ? WHERE id = ?", (t, task_id))
    conn.commit()
    conn.close()
    return jsonify({'ok': True})


@app.route('/api/military/stats')
def api_military_stats():
    """军机处：统计"""
    conn = get_conn()
    total = conn.execute("SELECT COUNT(*) as cnt FROM tasks WHERE priority = 'urgent' AND archived = 0").fetchone()['cnt']
    doing = conn.execute("SELECT COUNT(*) as cnt FROM tasks WHERE priority = 'urgent' AND state = 'Doing' AND archived = 0").fetchone()['cnt']
    done = conn.execute("SELECT COUNT(*) as cnt FROM tasks WHERE priority = 'urgent' AND state = 'Done' AND archived = 0").fetchone()['cnt']
    # 最近的紧急任务
    recent = [dict(r) for r in conn.execute(
        "SELECT id, title, state, created_at, output FROM tasks WHERE priority = 'urgent' AND archived = 0 ORDER BY created_at DESC LIMIT 5"
    ).fetchall()]
    conn.close()
    return jsonify({'ok': True, 'total': total, 'doing': doing, 'done': done, 'recent': recent})


# ══════════════════════════════════════════════
# 📊 任务详情（含军机处任务）
# ══════════════════════════════════════════════


if __name__ == '__main__':
    print('🏛️ 三省六部看板启动中...')
    print('📡 http://127.0.0.1:7891')
    app.run(host='127.0.0.1', port=7891, debug=False)
