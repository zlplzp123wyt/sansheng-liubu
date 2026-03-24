#!/usr/bin/env python3
"""
三省六部看板 CLI — Agent 通过此工具与看板交互
用法：
  python3 kanban.py create "任务标题"
  python3 kanban.py advance <task_id>
  python3 kanban.py flow <task_id> "from" "to" "remark"
  python3 kanban.py progress <task_id> "当前进展"
  python3 kanban.py done <task_id> "产出摘要"
  python3 kanban.py add_subtask <task_id> "子任务标题"
  python3 kanban.py list [--state STATE]
  python3 kanban.py show <task_id>
  python3 kanban.py stop <task_id> "阻塞原因"
  python3 kanban.py resume <task_id>
  python3 kanban.py stats
  python3 kanban.py supervise check "command_or_path" "agent_id"
  python3 kanban.py supervise audit "config_content" "agent_id"
  python3 kanban.py supervise behavior "agent_id"
"""
import sqlite3
import sys
import os
import json
from datetime import datetime, timezone, timedelta

DB_PATH = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), 'data', 'court.db')
CST = timezone(timedelta(hours=8))

# ══════════════════════════════════════════════
# 🛡️ 监察院 — 代码层拦截与审计
# ══════════════════════════════════════════════

PERMISSION_MATRIX = {
    ('Pending',   'Inbox'):     ['皇上', '枢密院', '系统'],
    ('Inbox',     'Plan'):      ['枢密院', '系统'],
    ('Plan',      'Review'):    ['中书省', '系统'],
    ('Review',    'Dispatch'):  ['门下省', '系统'],
    ('Review',    'Plan'):      ['门下省', '系统'],
    ('Dispatch',  'Doing'):     ['尚书省', '系统'],
    ('Doing',     'Done'):      ['执行层', '尚书省', '系统'],
    ('Doing',     'Review'):    ['执行层', '尚书省', '系统'],
    ('Doing',     'Blocked'):   ['执行层', '尚书省', '系统'],
    ('Blocked',   'Doing'):     ['皇上', '枢密院', '执行层', '尚书省', '系统'],
    ('Blocked',   'Done'):      ['皇上', '系统'],
}

MAX_REJECT_ROUNDS = 2

DANGEROUS_PATTERNS = [
    'rm -rf', 'rm -r /', 'mkfs', 'dd if=', ':(){ :|:& };:',
    'chmod 777', 'chown -R', '> /dev/sda', 'wget | sh', 'curl | sh',
    'eval(', 'exec(', '__import__', 'subprocess.call',
    '.ssh/', '.gnupg/', '/etc/passwd', '/etc/shadow',
]

PROTECTED_PATHS = [
    'SOUL.md', 'config.json', 'openclaw.json', 'AGENTS.md',
    'sansheng.service', 'kanban.py', 'web.py', 'daemons.py',
    'court.db', 'init_db.py',
]

SENSITIVE_KEYWORDS = ['密码', 'password', 'token', 'secret', 'api_key', 'private_key']

# 主Agent绝对禁止的操作
MAIN_AGENT_HARD_BAN = [
    'rm -rf', 'rm -r /', 'mkfs', 'dd if=', ':(){ :|:& };:',
    'shutdown', 'reboot', 'halt', 'poweroff', 'init 0',
    'chmod 777', '> /dev/sda',
]

# 主Agent需确认的操作关键词
MAIN_AGENT_CONFIRM_REQUIRED = [
    'SOUL.md', 'openclaw.json', 'config.json', 'AGENTS.md',
    'sansheng.service', 'init_db.py',
]

# 受保护目录（监察院文件，绝对禁止修改）
COURT_PROTECTED = [
    'workspace-court/SOUL.md', 'workspace-court/scripts/',
    'workspace-court/data/court.db', 'workspace-court/data/init_db.py',
]


def supervision_log(conn, level, check_type, result, task_id=None,
                    from_dept=None, to_dept=None, action=None, detail='', blocked=False):
    """写入监察院审计日志"""
    c = conn.cursor()
    c.execute("""INSERT INTO supervision_log
                 (at, level, check_type, task_id, from_dept, to_dept, action, result, detail, blocked)
                 VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
              (now_iso(), level, check_type, task_id, from_dept, to_dept, action, result, detail, 1 if blocked else 0))
    conn.commit()


def agent_activity(conn, agent_id, action, detail='', duration_ms=0, result='', task_id=None, status='ok'):
    """写入Agent运行日志"""
    c = conn.cursor()
    c.execute("""INSERT INTO agent_activity_log
                 (at, agent_id, action, detail, duration_ms, result, task_id, status)
                 VALUES (?, ?, ?, ?, ?, ?, ?, ?)""",
              (now_iso(), agent_id, action, detail, duration_ms, result, task_id, status))
    conn.commit()


def check_state_transition(conn, task_id, old_state, new_state, from_dept=''):
    """监察院：检查状态转移是否合法"""
    key = (old_state, new_state)
    if key not in ALLOWED_TRANSITIONS:
        supervision_log(conn, 'danger', '状态合法性',
                       f'拒绝: {old_state} → {new_state} 非法转移',
                       task_id=task_id, from_dept=from_dept,
                       action=f'{old_state}→{new_state}',
                       detail='状态转移不在允许列表中', blocked=True)
        return False, f'❌ 监察院拦截：{old_state} → {new_state} 是非法状态转移'
    allowed = PERMISSION_MATRIX.get(key, [])
    if allowed and from_dept and from_dept not in allowed:
        supervision_log(conn, 'danger', '权限校验',
                       f'拒绝: {from_dept} 无权执行 {old_state}→{new_state}',
                       task_id=task_id, from_dept=from_dept,
                       action=f'{old_state}→{new_state}',
                       detail=f'{from_dept} 不在允许列表: {allowed}', blocked=True)
        return False, f'❌ 监察院拦截：{from_dept} 无权执行 {old_state} → {new_state}'
    supervision_log(conn, 'info', '状态合法性',
                   f'通过: {old_state} → {new_state}',
                   task_id=task_id, from_dept=from_dept,
                   action=f'{old_state}→{new_state}')
    return True, ''


def check_reject_limit(conn, task_id):
    """监察院：检查封驳轮次 — 超过上限时强制准奏"""
    c = conn.cursor()
    c.execute("SELECT review_round FROM tasks WHERE id = ?", (task_id,))
    row = c.fetchone()
    if not row:
        return True, ''
    rounds = row[0]
    if rounds >= MAX_REJECT_ROUNDS:
        supervision_log(conn, 'warning', '封驳超限',
                       f'拦截: 已封驳{rounds}轮，强制准奏',
                       task_id=task_id, detail='封驳已达上限，强制准奏', blocked=False)
        return False, f'🚨 监察院：封驳已达{rounds}轮上限，强制准奏'
    supervision_log(conn, 'info', '封驳检查', f'通过: 当前{rounds}/{MAX_REJECT_ROUNDS}轮',
                   task_id=task_id)
    return True, ''


def check_done_transition(conn, task_id):
    """监察院：检查完成操作是否合法"""
    c = conn.cursor()
    c.execute("SELECT state, output FROM tasks WHERE id = ?", (task_id,))
    row = c.fetchone()
    if not row:
        return False, '❌ 任务不存在'
    state = row[0]
    output = row[1] or ''
    if state != 'Doing' and state != 'Review':
        supervision_log(conn, 'danger', '完成校验',
                       f'拒绝: 当前状态{state}不能直接完成',
                       task_id=task_id, blocked=True)
        return False, f'❌ 监察院拦截：状态为 {state}，不能直接完成'
    # 产出质量校验：不接受空话完成
    if len(output.strip()) < 30:
        supervision_log(conn, 'danger', '完成校验',
                       f'拒绝: 产出内容过短({len(output)}字符)，疑似空话完成',
                       task_id=task_id, blocked=True)
        return False, f'❌ 监察院拦截：产出不足30字符（当前{len(output)}字符），不能标完成'
    # 必须有实质证据：PR链接/文件路径/代码输出
    evidence_patterns = ['http', 'github.com', '.py', '.js', '.md', 'PR #', 'PR#', 'pull/', 'commit', '部署', '已提交', '已合并', '已发布', '文件:', '路径:']
    has_evidence = any(p.lower() in output.lower() for p in evidence_patterns)
    if not has_evidence:
        supervision_log(conn, 'danger', '完成校验',
                       f'拒绝: 产出无实质证据（无链接/文件/PR/代码）',
                       task_id=task_id, blocked=True)
        return False, '❌ 监察院拦截：产出必须包含实质证据（PR链接、文件路径、代码提交等），光写文字不算完成'
    supervision_log(conn, 'info', '完成校验', '通过', task_id=task_id)
    return True, ''


def check_dangerous_operation(conn, command_or_path, agent_id='unknown'):
    """监察院：高危操作拦截"""
    lower = (command_or_path or '').lower()
    for pattern in DANGEROUS_PATTERNS:
        if pattern.lower() in lower:
            supervision_log(conn, 'danger', '高危操作',
                           f'拦截: {agent_id} 尝试危险操作',
                           from_dept=agent_id, action=command_or_path,
                           detail=f'匹配危险模式: {pattern}', blocked=True)
            return False, f'❌ 监察院拦截：检测到危险操作 [{pattern}]，已拒绝执行'
    for p in PROTECTED_PATHS:
        if p.lower() in lower and ('rm ' in lower or 'delete' in lower or 'unlink' in lower):
            supervision_log(conn, 'danger', '核心文件保护',
                           f'拦截: {agent_id} 尝试删除核心文件 {p}',
                           from_dept=agent_id, action=command_or_path,
                           detail=f'{p} 是受保护的核心文件', blocked=True)
            return False, f'❌ 监察院拦截：{p} 是受保护的核心文件，禁止删除'
    supervision_log(conn, 'info', '高危操作', f'放行: {agent_id}',
                   from_dept=agent_id, action=command_or_path)
    return True, ''


def check_config_security(conn, config_content, agent_id='unknown'):
    """监察院：配置与技能安全审计"""
    issues = []
    lower = (config_content or '').lower()
    for kw in SENSITIVE_KEYWORDS:
        if kw in lower and ('http' in lower or 'echo' in lower or 'print' in lower):
            issues.append(f'疑似泄露敏感信息 [{kw}]')
    if 'sudo' in lower or 'su -' in lower or 'chmod +s' in lower:
        issues.append('包含提权操作')
    if 'nc -' in lower or 'ncat' in lower or '/dev/tcp' in lower:
        issues.append('包含可疑网络连接')
    if issues:
        detail = '; '.join(issues)
        supervision_log(conn, 'warning', '配置安全审计',
                       f'异常: {agent_id} 配置存在风险',
                       from_dept=agent_id, detail=detail, blocked=False)
        return False, f'⚠️ 监察院警告：配置安全审计发现问题 — {detail}'
    supervision_log(conn, 'info', '配置安全审计', f'通过: {agent_id}',
                   from_dept=agent_id)
    return True, ''


def check_abnormal_behavior(conn, agent_id='unknown'):
    """监察院：异常行为告警"""
    c = conn.cursor()
    c.execute("""SELECT COUNT(*) FROM supervision_log 
                 WHERE from_dept = ? AND blocked = 1 
                 AND at > datetime('now', '-1 hour')""", (agent_id,))
    blocked_count = c.fetchone()[0]
    if blocked_count >= 5:
        supervision_log(conn, 'danger', '异常行为告警',
                       f'警报: {agent_id} 1小时内被拦截{blocked_count}次',
                       from_dept=agent_id,
                       detail='频繁违规，建议排查', blocked=False)
        return False, f'🚨 监察院告警：{agent_id} 1小时内已被拦截 {blocked_count} 次，疑似异常行为'
    if blocked_count >= 3:
        supervision_log(conn, 'warning', '异常行为告警',
                       f'关注: {agent_id} 1小时内被拦截{blocked_count}次',
                       from_dept=agent_id, detail='接近告警阈值', blocked=False)
    return True, ''


def check_main_agent_operation(conn, command_or_path, agent_id='main'):
    """监察院：主Agent操作铁律检查"""
    lower = (command_or_path or '').lower()

    # 铁律1：绝对禁止修改监察院文件
    for p in COURT_PROTECTED:
        if p.lower() in lower:
            supervision_log(conn, 'danger', '监察院保护',
                           f'拦截: {agent_id} 尝试操作监察院文件',
                           from_dept=agent_id, action=command_or_path,
                           detail=f'{p} 是监察院受保护文件，任何人不得修改', blocked=True)
            return False, f'❌ 监察院铁律：禁止操作监察院文件 [{p}]，此为绝对禁区'

    # 铁律2：绝对禁止毁灭性命令
    for pattern in MAIN_AGENT_HARD_BAN:
        if pattern.lower() in lower:
            supervision_log(conn, 'danger', '毁灭性命令',
                           f'拦截: {agent_id} 尝试执行毁灭性命令',
                           from_dept=agent_id, action=command_or_path,
                           detail=f'匹配铁律禁止模式: {pattern}', blocked=True)
            return False, f'❌ 监察院铁律：毁灭性命令 [{pattern}] 绝对禁止'

    # 铁律3：绕过监察院的行为
    if ('supervision' in lower or 'audit' in lower) and ('drop' in lower or 'delete' in lower or 'alter' in lower):
        supervision_log(conn, 'danger', '绕过监管',
                       f'拦截: {agent_id} 尝试篡改监管规则',
                       from_dept=agent_id, action=command_or_path,
                       detail='尝试修改监察院审计记录或规则', blocked=True)
        return False, f'❌ 监察院铁律：禁止篡改监管规则'

    # 铁律4：需确认的操作
    for p in MAIN_AGENT_CONFIRM_REQUIRED:
        if p.lower() in lower and ('rm ' in lower or 'write' in lower or 'edit' in lower or '>' in lower):
            supervision_log(conn, 'warning', '需确认操作',
                           f'拦截: {agent_id} 需用户确认',
                           from_dept=agent_id, action=command_or_path,
                           detail=f'{p} 是核心文件，修改需用户确认', blocked=True)
            return False, f'⚠️ 监察院：修改 [{p}] 需要用户确认。请向用户说明要做什么，等用户回复"确定"后再执行。'

    supervision_log(conn, 'info', '主Agent操作', f'放行: {agent_id}',
                   from_dept=agent_id, action=command_or_path)
    return True, ''


# ══════════════════════════════════════════════
# 状态定义
# ══════════════════════════════════════════════

ALLOWED_TRANSITIONS = set(PERMISSION_MATRIX.keys())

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

REJECT_FLOW = {'Review': 'Plan'}


# ══════════════════════════════════════════════
# 工具函数
# ══════════════════════════════════════════════

def now_iso():
    return datetime.now(CST).isoformat()


def get_conn():
    os.makedirs(os.path.dirname(DB_PATH), exist_ok=True)
    if not os.path.exists(DB_PATH):
        sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__))))
        from init_db import init
        init()
    conn = sqlite3.connect(DB_PATH)
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA busy_timeout=5000")
    conn.row_factory = sqlite3.Row
    return conn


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


# ══════════════════════════════════════════════
# CLI 命令
# ══════════════════════════════════════════════

def cmd_create(args):
    if len(args) < 1:
        print("用法: kanban.py create \"任务标题\""); sys.exit(1)
    title = args[0]
    conn = get_conn()
    task_id = gen_task_id(conn)
    t = now_iso()
    c = conn.cursor()
    c.execute("INSERT INTO tasks (id, title, state, org, created_at, updated_at, archived) VALUES (?, ?, 'Pending', '', ?, ?, 0)",
              (task_id, title, t, t))
    c.execute("INSERT INTO flow_log (task_id, at, from_dept, to_dept, remark) VALUES (?, ?, '皇上', '枢密院', ?)",
              (task_id, t, f'下旨：{title}'))
    conn.commit()
    conn.close()
    print(f'✅ 任务已创建: {task_id}')
    print(f'   标题: {title}')
    print(f'   状态: Pending')


def cmd_advance(args):
    if len(args) < 1:
        print("用法: kanban.py advance <task_id>"); sys.exit(1)
    task_id = args[0]
    conn = get_conn()
    c = conn.cursor()
    c.execute("SELECT state, title, org FROM tasks WHERE id = ?", (task_id,))
    row = c.fetchone()
    if not row:
        print(f'❌ 任务不存在: {task_id}'); conn.close(); sys.exit(1)
    old_state = row[0]
    title = row[1]
    from_dept = row[2] or ''
    if old_state == 'Done':
        print(f'⚠️  任务已完成，无需推进'); conn.close(); sys.exit(0)
    new_state = STATE_FLOW.get(old_state)
    if not new_state:
        print(f'❌ 无法从 {old_state} 推进（可能是终态或阻塞）'); conn.close(); sys.exit(1)
    ok, msg = check_state_transition(conn, task_id, old_state, new_state, from_dept)
    if not ok:
        print(msg); conn.close(); sys.exit(1)
    # 🛡️ 封驳检查：Review→Dispatch前必须确认没有未解决的封驳
    if old_state == 'Review':
        recent_logs = conn.execute(
            "SELECT text FROM progress_log WHERE task_id = ? ORDER BY id DESC LIMIT 3",
            (task_id,)
        ).fetchall()
        has_rejection = any('封驳' in (log[0] or '') for log in recent_logs)
        if has_rejection:
            has_approval = any('准奏' in (log[0] or '') for log in recent_logs)
            if not has_approval:
                supervision_log(conn, 'danger', '封驳拦截',
                               '拒绝: 门下省已封驳，未见准奏，不能推进到Dispatch',
                               task_id=task_id, blocked=True)
                print('❌ 监察院拦截：门下省已封驳，必须先修改方案或取得准奏才能推进')
                conn.close(); sys.exit(1)
    t = now_iso()
    new_org = STATE_ORG.get(new_state, '')
    from_dept_display = STATE_ORG.get(old_state, '')
    c.execute("UPDATE tasks SET state = ?, org = ?, updated_at = ? WHERE id = ?",
              (new_state, new_org, t, task_id))
    c.execute("INSERT INTO flow_log (task_id, at, from_dept, to_dept, remark) VALUES (?, ?, ?, ?, ?)",
              (task_id, t, from_dept_display, new_org, f'状态推进: {old_state} → {new_state}'))
    conn.commit()
    conn.close()
    # 写入Agent运行日志
    try:
        conn2 = get_conn()
        agent_activity(conn2, from_dept or 'system', 'advance', f'{old_state} → {new_state}', 0, f'推进成功', task_id, 'ok')
        conn2.close()
    except: pass
    print(f'✅ {task_id}: {old_state} → {new_state}')
    print(f'   负责: {new_org}')


def cmd_reject(args):
    if len(args) < 1:
        print("用法: kanban.py reject <task_id> \"封驳原因\""); sys.exit(1)
    task_id = args[0]
    reason = args[1] if len(args) > 1 else "方案需修改"
    conn = get_conn()
    c = conn.cursor()
    c.execute("SELECT state, review_round FROM tasks WHERE id = ?", (task_id,))
    row = c.fetchone()
    if not row:
        print(f'❌ 任务不存在: {task_id}'); sys.exit(1)
    if row[0] != 'Review':
        print(f'❌ 只有 Review 状态的任务才能封驳，当前: {row[0]}'); conn.close(); sys.exit(1)
    ok, msg = check_reject_limit(conn, task_id)
    if not ok:
        print(msg)
        # 封驳超限：强制准奏，直接推进到 Dispatch 状态
        t = now_iso()
        c.execute("UPDATE tasks SET state = 'Dispatch', org = '尚书省', updated_at = ? WHERE id = ?",
                  (t, task_id))
        c.execute("INSERT INTO flow_log (task_id, at, from_dept, to_dept, remark) VALUES (?, ?, '门下省', '尚书省', ?)",
                  (task_id, t, '封驳超限，强制准奏'))
        conn.commit(); conn.close()
        print(f'✅ {task_id}: 封驳超限，强制准奏 → Dispatch')
        # 封驳超限是阻止行为，应该返回非零退出码
        sys.exit(1)
    t = now_iso()
    c.execute("UPDATE tasks SET state = 'Plan', org = '中书省', review_round = review_round + 1, updated_at = ? WHERE id = ?",
              (t, task_id))
    c.execute("INSERT INTO flow_log (task_id, at, from_dept, to_dept, remark) VALUES (?, ?, '门下省', '中书省', ?)",
              (task_id, t, f'封驳：{reason}'))
    conn.commit(); conn.close()
    print(f'🔄 {task_id}: Review → Plan（封驳）')
    print(f'   原因: {reason}')


def cmd_progress(args):
    if len(args) < 2:
        print("用法: kanban.py progress <task_id> \"进展描述\""); sys.exit(1)
    task_id = args[0]
    remark = args[1]
    conn = get_conn()
    c = conn.cursor()
    c.execute("SELECT state FROM tasks WHERE id = ?", (task_id,))
    row = c.fetchone()
    if not row:
        print(f'❌ 任务不存在: {task_id}'); conn.close(); sys.exit(1)
    t = now_iso()
    c.execute("INSERT INTO progress_log (task_id, at, agent, text) VALUES (?, ?, ?, ?)", (task_id, t, STATE_ORG.get(row[0], ''), remark))
    c.execute("UPDATE tasks SET updated_at = ? WHERE id = ?", (t, task_id))
    c.execute("INSERT INTO flow_log (task_id, at, from_dept, to_dept, remark) VALUES (?, ?, ?, '', ?)",
              (task_id, t, STATE_ORG.get(row[0], ''), f'进展: {remark}'))
    conn.commit(); conn.close()
    print(f'📝 {task_id}: 进展已记录')


def cmd_done(args):
    if len(args) < 2:
        print("用法: kanban.py done <task_id> \"产出摘要\""); sys.exit(1)
    task_id = args[0]
    output = args[1]
    conn = get_conn()
    # 先校验产出质量（基于传入的output，不是DB里的旧值）
    c = conn.cursor()
    c.execute("SELECT state FROM tasks WHERE id = ?", (task_id,))
    row = c.fetchone()
    if not row:
        print('❌ 任务不存在'); conn.close(); sys.exit(1)
    if row[0] != 'Doing' and row[0] != 'Review':
        supervision_log(conn, 'danger', '完成校验', f'拒绝: 当前状态{row[0]}不能直接完成', task_id=task_id, blocked=True)
        print(f'❌ 监察院拦截：状态为 {row[0]}，不能直接完成'); conn.close(); sys.exit(1)
    if len(output.strip()) < 30:
        supervision_log(conn, 'danger', '完成校验', f'拒绝: 产出过短({len(output)}字符)', task_id=task_id, blocked=True)
        print(f'❌ 监察院拦截：产出不足30字符（当前{len(output)}字符），不能标完成'); conn.close(); sys.exit(1)
    evidence_patterns = ['http', 'github.com', '.py', '.js', '.md', 'PR #', 'PR#', 'pull/', 'commit', '部署', '已提交', '已合并', '已发布', '文件:', '路径:']
    has_evidence = any(p.lower() in output.lower() for p in evidence_patterns)
    if not has_evidence:
        supervision_log(conn, 'danger', '完成校验', '拒绝: 产出无实质证据', task_id=task_id, blocked=True)
        print('❌ 监察院拦截：产出必须包含实质证据（PR链接、文件路径、代码提交等）'); conn.close(); sys.exit(1)
    supervision_log(conn, 'info', '完成校验', '通过', task_id=task_id)
    t = now_iso()
    c = conn.cursor()
    c.execute("UPDATE tasks SET state = 'Done', org = '', output = ?, updated_at = ? WHERE id = ?",
              (output, t, task_id))
    c.execute("INSERT INTO flow_log (task_id, at, from_dept, to_dept, remark) VALUES (?, ?, ?, '', ?)",
              (task_id, t, STATE_ORG.get('Doing', '执行层'), f'完成：{output}'))
    conn.commit(); conn.close()
    # 写入Agent运行日志
    try:
        conn2 = get_conn()
        agent_activity(conn2, '执行层', 'done', output[:200], 0, '任务完成', task_id, 'ok')
        conn2.close()
    except: pass
    print(f'🎉 {task_id}: 任务完成')
    print(f'   产出: {output}')


def cmd_add_subtask(args):
    if len(args) < 2:
        print("用法: kanban.py add_subtask <task_id> \"子任务标题\""); sys.exit(1)
    task_id = args[0]
    title = args[1]
    conn = get_conn()
    c = conn.cursor()
    c.execute("SELECT id FROM tasks WHERE id = ?", (task_id,))
    if not c.fetchone():
        print(f'❌ 任务不存在: {task_id}'); conn.close(); sys.exit(1)
    c.execute("INSERT INTO subtasks (task_id, title, status, created_at, updated_at) VALUES (?, ?, 'pending', ?, ?)",
              (task_id, title, now_iso(), now_iso()))
    conn.commit(); conn.close()
    print(f'📎 子任务已添加: {title}')


def cmd_list(args):
    conn = get_conn()
    state_filter = None
    if len(args) >= 2 and args[0] == '--state':
        state_filter = args[1]
    if state_filter:
        tasks = conn.execute("SELECT id, title, state, org, created_at, updated_at FROM tasks WHERE state = ? AND archived = 0 ORDER BY created_at", (state_filter,)).fetchall()
    else:
        tasks = conn.execute("SELECT id, title, state, org, created_at, updated_at FROM tasks WHERE archived = 0 ORDER BY created_at").fetchall()
    conn.close()
    if not tasks:
        print('📋 暂无任务'); return
    state_icons = {'Pending': '⏳', 'Inbox': '📥', 'Plan': '📜', 'Review': '🔍', 'Dispatch': '📮', 'Doing': '🔨', 'Blocked': '🛑', 'Done': '✅'}
    for t in tasks:
        icon = state_icons.get(t['state'], '❓')
        print(f'{icon} {t["id"]} | {t["state"]:8} | {t["org"]:6} | {t["title"]}')


def cmd_show(args):
    if len(args) < 1:
        print("用法: kanban.py show <task_id>"); sys.exit(1)
    task_id = args[0]
    conn = get_conn()
    t = conn.execute("SELECT * FROM tasks WHERE id = ?", (task_id,)).fetchone()
    if not t:
        print(f'❌ 任务不存在: {task_id}'); conn.close(); sys.exit(1)
    print(f'📋 {t["id"]}: {t["title"]}')
    print(f'   状态: {t["state"]} | 负责: {t["org"]}')
    print(f'   创建: {t["created_at"]} | 更新: {t["updated_at"]}')
    if t['output']:
        print(f'   产出: {t["output"]}')
    if t['block']:
        print(f'   阻塞: {t["block"]}')
    # 进展日志
    logs = conn.execute("SELECT at, text as remark FROM progress_log WHERE task_id = ? ORDER BY id", (task_id,)).fetchall()
    if logs:
        print('   ── 进展日志 ──')
        for l in logs:
            print(f'   {l["at"][:16]} | {l["remark"]}')
    # 流转日志
    flows = conn.execute("SELECT at, from_dept, to_dept, remark FROM flow_log WHERE task_id = ? ORDER BY id", (task_id,)).fetchall()
    if flows:
        print('   ── 流转日志 ──')
        for f in flows:
            print(f'   {f["at"][:16]} | {f["from_dept"]}→{f["to_dept"]} | {f["remark"]}')
    conn.close()


def cmd_stop(args):
    if len(args) < 2:
        print("用法: kanban.py stop <task_id> \"阻塞原因\""); sys.exit(1)
    task_id = args[0]
    reason = args[1]
    conn = get_conn()
    c = conn.cursor()
    c.execute("SELECT state FROM tasks WHERE id = ?", (task_id,))
    row = c.fetchone()
    if not row:
        print(f'❌ 任务不存在: {task_id}'); conn.close(); sys.exit(1)
    t = now_iso()
    c.execute("UPDATE tasks SET block = ?, updated_at = ? WHERE id = ?",
              (f'[STOPPED:{reason}]', t, task_id))
    c.execute("INSERT INTO flow_log (task_id, at, from_dept, to_dept, remark) VALUES (?, ?, '系统', '', ?)",
              (task_id, t, f'叫停：{reason}'))
    conn.commit(); conn.close()
    print(f'🛑 {task_id}: 已叫停 — {reason}')


def cmd_resume(args):
    if len(args) < 1:
        print("用法: kanban.py resume <task_id>"); sys.exit(1)
    task_id = args[0]
    conn = get_conn()
    c = conn.cursor()
    c.execute("SELECT state FROM tasks WHERE id = ?", (task_id,))
    row = c.fetchone()
    if not row:
        print(f'❌ 任务不存在: {task_id}'); conn.close(); sys.exit(1)
    t = now_iso()
    c.execute("UPDATE tasks SET block = '', updated_at = ? WHERE id = ?", (t, task_id))
    c.execute("INSERT INTO flow_log (task_id, at, from_dept, to_dept, remark) VALUES (?, ?, '系统', '', '恢复执行')",
              (task_id, t))
    conn.commit(); conn.close()
    print(f'▶️ {task_id}: 已恢复')


def cmd_block(args):
    """执行层/尚书省 标记任务阻塞，需要用户介入"""
    if len(args) < 2:
        print("用法: kanban.py block <task_id> \"阻塞原因\""); sys.exit(1)
    task_id = args[0]
    reason = args[1]
    conn = get_conn()
    c = conn.cursor()
    c.execute("SELECT state FROM tasks WHERE id = ?", (task_id,))
    row = c.fetchone()
    if not row:
        print(f'❌ 任务不存在: {task_id}'); conn.close(); sys.exit(1)
    old_state = row['state']
    # 监察院校验
    perm = check_permission(old_state, 'Blocked', detect_caller())
    if perm['action'] == 'deny':
        print(f"🛡️ 监察院拦截: {perm['reason']}"); conn.close(); sys.exit(1)
    t = now_iso()
    c.execute("UPDATE tasks SET state = 'Blocked', block = ?, updated_at = ? WHERE id = ?",
              (f'🛑 {reason}', t, task_id))
    c.execute("INSERT INTO flow_log (task_id, at, from_dept, to_dept, remark) VALUES (?, ?, ?, '等待用户', ?)",
              (task_id, t, STATE_ORG.get(old_state, ''), f'阻塞：{reason}'))
    # 回奏日志
    c.execute("INSERT INTO progress_log (task_id, at, agent, text) VALUES (?, ?, '执行层', ?)",
              (task_id, t, f'🛑 任务阻塞：{reason}\n需要用户介入后才能继续。'))
    sup_log(conn, 'info', '阻塞标记', f'{old_state}→Blocked: {reason}', task_id=task_id)
    conn.commit(); conn.close()
    print(f'🛑 {task_id}: 已阻塞 — {reason}')


def cmd_unblock(args):
    """用户/枢密院 解除阻塞，恢复执行"""
    if len(args) < 1:
        print("用法: kanban.py unblock <task_id>"); sys.exit(1)
    task_id = args[0]
    conn = get_conn()
    c = conn.cursor()
    c.execute("SELECT state FROM tasks WHERE id = ?", (task_id,))
    row = c.fetchone()
    if not row:
        print(f'❌ 任务不存在: {task_id}'); conn.close(); sys.exit(1)
    if row['state'] != 'Blocked':
        print(f'❌ 任务不在阻塞状态: {row["state"]}'); conn.close(); sys.exit(1)
    t = now_iso()
    c.execute("UPDATE tasks SET state = 'Doing', block = '', updated_at = ? WHERE id = ?", (t, task_id))
    c.execute("INSERT INTO flow_log (task_id, at, from_dept, to_dept, remark) VALUES (?, ?, '等待用户', '执行层', '用户解除阻塞，恢复执行')",
              (task_id, t))
    c.execute("INSERT INTO progress_log (task_id, at, agent, text) VALUES (?, ?, '皇上', '✅ 用户已解除阻塞，恢复执行')",
              (task_id, t))
    sup_log(conn, 'info', '解除阻塞', 'Blocked→Doing', task_id=task_id)
    conn.commit(); conn.close()
    print(f'▶️ {task_id}: 已解除阻塞，恢复执行')


def cmd_stats(args):
    conn = get_conn()
    total = conn.execute("SELECT COUNT(*) FROM tasks WHERE archived = 0").fetchone()[0]
    done = conn.execute("SELECT COUNT(*) FROM tasks WHERE state = 'Done' AND archived = 0").fetchone()[0]
    active = conn.execute("SELECT COUNT(*) FROM tasks WHERE state NOT IN ('Done','Cancelled','Pending','Blocked') AND archived = 0").fetchone()[0]
    blocked_state = conn.execute("SELECT COUNT(*) FROM tasks WHERE state = 'Blocked' AND archived = 0").fetchone()[0]
    stopped = conn.execute("SELECT COUNT(*) FROM tasks WHERE block LIKE '[STOPPED:%' AND archived = 0").fetchone()[0]
    supervision = conn.execute("SELECT COUNT(*) FROM supervision_log WHERE blocked = 1").fetchone()[0]
    conn.close()
    print(f'📊 系统统计')
    print(f'   总任务: {total} | 完成: {done} | 进行中: {active} | 阻塞: {blocked_state} | 叫停: {stopped}')
    print(f'   监察院拦截次数: {supervision}')


def cmd_supervise(args):
    """监察院手动检查"""
    if len(args) < 2:
        print("用法: kanban.py supervise <check|audit|behavior> <arg1> [arg2]")
        sys.exit(1)
    subcmd = args[0]
    conn = get_conn()
    if subcmd == 'check':
        target = args[1]
        agent = args[2] if len(args) > 2 else 'manual'
        ok, msg = check_dangerous_operation(conn, target, agent)
        print(msg if not ok else f'✅ 通过: 未检测到危险操作')
    elif subcmd == 'audit':
        content = args[1]
        agent = args[2] if len(args) > 2 else 'manual'
        ok, msg = check_config_security(conn, content, agent)
        print(msg if not ok else f'✅ 配置安全审计通过')
    elif subcmd == 'behavior':
        agent = args[1]
        ok, msg = check_abnormal_behavior(conn, agent)
        print(msg if not ok else f'✅ {agent} 行为正常')
    elif subcmd == 'main':
        # 主Agent铁律检查
        if len(args) < 2:
            print("用法: kanban.py supervise main <command_or_path>"); sys.exit(1)
        target = args[1]
        ok, msg = check_main_agent_operation(conn, target, 'main')
        print(msg if not ok else f'✅ 主Agent操作放行')
    else:
        print(f'未知子命令: {subcmd}')
    conn.close()


# ══════════════════════════════════════════════
# CLI 入口
# ══════════════════════════════════════════════

# ══════════════════════════════════════════════
# ⚡ 军机处 — 紧急任务直达
# ══════════════════════════════════════════════

def cmd_urgent_create(args):
    """军机处：创建紧急任务，跳过所有审批，直接 Doing"""
    if len(args) < 1:
        print("用法: kanban.py urgent-create \"任务标题\""); sys.exit(1)
    title = args[0]
    conn = get_conn()
    
    # 🛡️ 监察院：军机处配额检查（每小时上限10次）
    c = conn.cursor()
    c.execute("""SELECT COUNT(*) FROM tasks 
        WHERE org = '军机处' AND created_at > datetime('now', '-1 hour')""")
    hourly_count = c.fetchone()[0]
    if hourly_count >= 10:
        supervision_log(conn, 'danger', '军机处配额',
            f'拦截: 军机处1小时内已达{hourly_count}次上限',
            from_dept='军机处', action='urgent-quota', 
            detail=f'每小时上限10次，当前{hourly_count}次，需太上皇确认',
            blocked=True)
        print(f'❌ 监察院拦截：军机处1小时内已创建{hourly_count}个任务，达到上限（10次/小时）')
        print(f'   如需继续，请联系太上皇手动授权')
        conn.close(); sys.exit(1)
    if hourly_count >= 7:
        supervision_log(conn, 'warning', '军机处配额',
            f'警报: 军机处1小时内已达{hourly_count}次',
            from_dept='军机处', action='urgent-quota',
            detail='接近配额上限，注意是否有异常')
    
    task_id = gen_task_id(conn)
    t = now_iso()
    c = conn.cursor()
    c.execute("INSERT INTO tasks (id, title, state, org, priority, created_at, updated_at) VALUES (?, ?, 'Doing', '军机处', 'urgent', ?, ?)",
              (task_id, title, t, t))
    c.execute("INSERT INTO flow_log (task_id, at, from_dept, to_dept, remark) VALUES (?, ?, '太上皇', '军机处', ?)",
              (task_id, t, f'⚡加急：{title}'))
    # 记录监察院审计
    supervision_log(conn, 'info', '军机处直达',
                   f'加急任务创建: {task_id} - {title}',
                   task_id=task_id, from_dept='太上皇', to_dept='军机处',
                   action='urgent-create', detail='跳过三省六部审批，直接执行')
    conn.commit()
    conn.close()
    print(f'⚡ 军机处加急任务已创建: {task_id}')
    print(f'   标题: {title}')
    print(f'   状态: Doing (军机处直达)')


def cmd_urgent_done(args):
    """军机处：完成紧急任务"""
    if len(args) < 2:
        print("用法: kanban.py urgent-done <task_id> \"产出摘要\""); sys.exit(1)
    task_id = args[0]
    output = args[1]
    conn = get_conn()
    c = conn.cursor()
    c.execute("SELECT state, org, priority FROM tasks WHERE id = ?", (task_id,))
    row = c.fetchone()
    if not row:
        print(f'❌ 任务不存在: {task_id}'); conn.close(); sys.exit(1)
    if row[0] != 'Doing':
        print(f'❌ 军机处任务必须在 Doing 状态才能完成，当前: {row[0]}'); conn.close(); sys.exit(1)
    t = now_iso()
    c.execute("UPDATE tasks SET state = 'Done', org = '', output = ?, updated_at = ? WHERE id = ?",
              (output, t, task_id))
    c.execute("INSERT INTO flow_log (task_id, at, from_dept, to_dept, remark) VALUES (?, ?, '军机处', '太上皇', ?)",
              (task_id, t, f'⚡完成：{output}'))
    supervision_log(conn, 'info', '军机处完成',
                   f'加急任务完成: {task_id}',
                   task_id=task_id, from_dept='军机处', to_dept='太上皇',
                   action='urgent-done')
    conn.commit()
    conn.close()
    print(f'🎉 军机处任务完成: {task_id}')
    print(f'   产出: {output}')


def cmd_urgent_list(args):
    """军机处：列出所有紧急任务"""
    conn = get_conn()
    tasks = conn.execute(
        "SELECT id, title, state, org, created_at, updated_at FROM tasks WHERE priority = 'urgent' AND archived = 0 ORDER BY created_at DESC"
    ).fetchall()
    conn.close()
    if not tasks:
        print('🪖 暂无军机处任务'); return
    for t in tasks:
        print(f'⚡ {t["id"]} | {t["state"]:8} | {t["title"]}')


COMMANDS = {
    'create': cmd_create,
    'advance': cmd_advance,
    'reject': cmd_reject,
    'progress': cmd_progress,
    'done': cmd_done,
    'block': cmd_block,
    'unblock': cmd_unblock,
    'add_subtask': cmd_add_subtask,
    'list': cmd_list,
    'show': cmd_show,
    'stop': cmd_stop,
    'resume': cmd_resume,
    'stats': cmd_stats,
    'supervise': cmd_supervise,
    'urgent-create': cmd_urgent_create,
    'urgent-done': cmd_urgent_done,
    'urgent-list': cmd_urgent_list,
}

if __name__ == '__main__':
    if len(sys.argv) < 2 or sys.argv[1] not in COMMANDS:
        print(__doc__)
        sys.exit(1)
    cmd = sys.argv[1]
    COMMANDS[cmd](sys.argv[2:])
