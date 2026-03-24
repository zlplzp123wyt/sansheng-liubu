#!/usr/bin/env python3
"""
三省六部后台守护进程
- 自动派发：检测状态变化，spawn对应Agent
- 超时检测：180秒无进展→重试→升级→回滚
- 看板服务：Flask Web看板

启动: python3 daemons.py
"""
import sqlite3
import json
import os
import sys
import time
import subprocess
import threading
import logging
from datetime import datetime, timezone, timedelta

# ── 配置 ──
BASE_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
DB_PATH = os.path.join(BASE_DIR, 'data', 'court.db')
CST = timezone(timedelta(hours=8))
WEB_PORT = 7891

# 超时配置
STALL_THRESHOLD_SEC = 600   # 停滞多久触发处理（10分钟，给Agent足够时间走完链条）
CHECK_INTERVAL = 30         # 检查间隔
MAX_RETRY = 1               # 最大重试次数
ESCALATION_LEVELS = 2       # 最大升级级别

# 状态 → Agent ID
STATE_AGENT = {
    'Inbox':    'inbox',
    'Plan':     'plan',
    'Review':   'review',
    'Dispatch': 'dispatch',
}

# 状态 → 部门名
STATE_ORG = {
    'Inbox': '枢密院', 'Plan': '中书省',
    'Review': '门下省', 'Dispatch': '尚书省', 'Doing': '执行层',
}

# Agent 派发消息模板
DISPATCH_MESSAGES = {
    'Inbox':    '📜 有新旨意需要分拣，请处理。',
    'Plan':     '📜 旨意已到中书省，请起草执行方案。',
    'Review':    '📋 中书省方案提交审议，请审核。',
    'Dispatch': '📮 门下省已准奏，请派发执行。',
}

logging.basicConfig(
    level=logging.INFO,
    format='%(asctime)s [%(name)s] %(message)s',
    datefmt='%H:%M:%S'
)
log_dispatch = logging.getLogger('派发')
log_timeout = logging.getLogger('超时')
log_web = logging.getLogger('看板')

def get_conn():
    os.makedirs(os.path.dirname(DB_PATH), exist_ok=True)
    if not os.path.exists(DB_PATH):
        sys.path.insert(0, os.path.join(BASE_DIR, 'data'))
        from init_db import init
        init()
    conn = sqlite3.connect(DB_PATH)
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA busy_timeout=5000")
    conn.row_factory = sqlite3.Row
    return conn

def now_iso():
    return datetime.now(CST).isoformat()

# ══════════════════════════════════════════════
# 自动派发
# ══════════════════════════════════════════════

# 跟踪上次已知的状态（用于检测变化）
known_states = {}

OPENCLAW_BIN = '/usr/local/bin/openclaw'

def dispatch_agent(task_id, agent_id, message):
    """通过 OpenClaw CLI 真正派发 Agent"""
    log_dispatch.info(f'📤 派发 {agent_id} 处理 {task_id}')
    try:
        # 写入派发队列文件（日志/备份）
        queue_file = os.path.join(BASE_DIR, 'data', 'dispatch_queue.jsonl')
        entry = {
            'task_id': task_id,
            'agent_id': agent_id,
            'message': message,
            'at': now_iso(),
            'status': 'queued',
        }
        with open(queue_file, 'a') as f:
            f.write(json.dumps(entry, ensure_ascii=False) + '\n')
        
        # ⚡ 通过 openclaw CLI 真正唤醒 Agent
        env_override = {
            **os.environ,
            'HOME': os.path.expanduser('~'),
            'GH_TOKEN': os.environ.get('GH_TOKEN', ''),
            'GITHUB_TOKEN': os.environ.get('GITHUB_TOKEN', ''),
        }
        result = subprocess.run(
            [OPENCLAW_BIN, 'agent', '-m', message, '--agent', agent_id, '--json', '--timeout', '120'],
            capture_output=True, text=True, timeout=180,
            env=env_override
        )
        
        # 提取 Agent 回复内容
        agent_reply = ''
        if result.returncode == 0:
            log_dispatch.info(f'✅ Agent {agent_id} 已唤醒并响应')
            try:
                if result.stdout.strip():
                    stdout = result.stdout.strip()
                    # 🔧 修复：openclaw agent --json 输出是多行JSON，插件加载信息在前面
                    # 策略：先找JSON块（从第一个{到最后一个}），跳过前面的插件信息
                    first_brace = stdout.find('{')
                    last_brace = stdout.rfind('}')
                    if first_brace >= 0 and last_brace > first_brace:
                        try:
                            obj = json.loads(stdout[first_brace:last_brace+1])
                            if isinstance(obj, dict):
                                if 'result' in obj and isinstance(obj['result'], dict):
                                    payloads = obj['result'].get('payloads', [])
                                    for p in payloads:
                                        if isinstance(p, dict) and p.get('text'):
                                            agent_reply = p['text']
                                            break
                                if not agent_reply:
                                    if 'content' in obj and isinstance(obj['content'], str):
                                        agent_reply = obj['content']
                                    elif 'text' in obj:
                                        agent_reply = obj['text']
                                if not agent_reply and 'messages' in obj:
                                    for msg in obj.get('messages', []):
                                        if msg.get('role') == 'assistant' and msg.get('content'):
                                            agent_reply = msg['content']
                        except json.JSONDecodeError:
                            pass
            except Exception as e:
                log_dispatch.warning(f'解析Agent回复失败: {e}')

            # 如果没解析到，直接用 stdout 最后几行（排除插件加载信息）
            if not agent_reply and result.stdout.strip():
                lines = [l for l in result.stdout.strip().split('\n') if l.strip() and not l.strip().startswith('{') and not l.strip().startswith('[') and not l.strip().startswith('"')]
                if lines:
                    agent_reply = '\n'.join(lines[-5:])
        else:
            log_dispatch.warning(f'⚠️ Agent {agent_id} 唤醒返回码 {result.returncode}: {result.stderr[:200]}')
            agent_reply = f'❌ 执行失败: {result.stderr[:200]}'
        
        # 💾 存储 Agent 回复到数据库
        if agent_reply:
            try:
                conn = get_conn()
                t = now_iso()
                conn.execute(
                    "INSERT INTO progress_log (task_id, at, agent, text) VALUES (?, ?, ?, ?)",
                    (task_id, t, agent_id, agent_reply[:2000])
                )
                conn.execute("UPDATE tasks SET updated_at = ? WHERE id = ?", (t, task_id))
                conn.commit()
                conn.close()
                log_dispatch.info(f'💬 Agent {agent_id} 回复已存储 ({len(agent_reply)}字)')
            except Exception as e:
                log_dispatch.error(f'存储回复失败: {e}')
        
        # 更新队列状态
        entry['status'] = 'dispatched' if result.returncode == 0 else 'failed'
        entry['dispatched_at'] = now_iso()
        entry['reply_preview'] = agent_reply[:200] if agent_reply else ''
        with open(queue_file, 'a') as f:
            f.write(json.dumps(entry, ensure_ascii=False) + '\n')

        # 📝 写入Agent运行日志
        try:
            conn = get_conn()
            conn.execute("""INSERT INTO agent_activity_log
                (at, agent_id, action, detail, duration_ms, result, task_id, status)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?)""",
                (now_iso(), agent_id, 'dispatch', message[:200],
                 int((time.time() - start_time) * 1000) if 'start_time' in dir() else 0,
                 agent_reply[:500] if agent_reply else 'no reply',
                 task_id,
                 'ok' if result.returncode == 0 else 'error'))
            conn.commit()
            conn.close()
        except Exception as e:
            log_dispatch.warning(f'写入activity log失败: {e}')

        return True
    except subprocess.TimeoutExpired:
        log_dispatch.error(f'❌ Agent {agent_id} 响应超时')
        try:
            conn = get_conn()
            conn.execute("""INSERT INTO agent_activity_log
                (at, agent_id, action, detail, task_id, status)
                VALUES (?, ?, ?, ?, ?, ?)""",
                (now_iso(), agent_id, 'timeout', message[:200], task_id, 'error'))
            conn.commit()
            conn.close()
        except: pass
        return False
    except Exception as e:
        log_dispatch.error(f'❌ 派发失败: {e}')
        try:
            conn = get_conn()
            conn.execute("""INSERT INTO agent_activity_log
                (at, agent_id, action, detail, task_id, status)
                VALUES (?, ?, ?, ?, ?, ?)""",
                (now_iso(), agent_id, 'error', str(e)[:200], task_id, 'error'))
            conn.commit()
            conn.close()
        except: pass
        return False

def auto_dispatch():
    """检测状态变化并自动派发"""
    conn = get_conn()
    tasks = conn.execute(
        "SELECT id, state, org, title FROM tasks WHERE state NOT IN ('Done', 'Cancelled', 'Pending') AND archived = 0"
    ).fetchall()
    conn.close()
    
    dispatched = []
    for t in tasks:
        tid = t['id']
        state = t['state']
        prev = known_states.get(tid)
        
        # 状态变化 或 新任务
        if prev != state:
            known_states[tid] = state
            if state in STATE_AGENT:
                agent_id = STATE_AGENT[state]
                msg = DISPATCH_MESSAGES.get(state, f'请处理任务 {tid}: {t["title"]}')
                full_msg = f'{msg}\n任务ID: {tid}\n标题: {t["title"]}'
                
                if dispatch_agent(tid, agent_id, full_msg):
                    dispatched.append(f'{tid} → {agent_id}')
    
    return dispatched

# ══════════════════════════════════════════════
# 超时检测
# ══════════════════════════════════════════════

def check_stalled_tasks():
    """检测停滞任务并处理"""
    conn = get_conn()
    tasks = conn.execute(
        "SELECT id, state, org, title, updated_at, block FROM tasks "
        "WHERE state NOT IN ('Done', 'Cancelled', 'Pending') AND archived = 0"
    ).fetchall()
    
    now = datetime.now(CST)
    handled = []
    
    for t in tasks:
        tid = t['id']
        state = t['state']
        block = t['block'] or ''
        
        # 跳过已叫停的任务
        if block.startswith('[STOPPED:'):
            continue
        
        # 计算停滞时间
        try:
            last_update = datetime.fromisoformat(t['updated_at'])
            if last_update.tzinfo is None:
                last_update = last_update.replace(tzinfo=CST)
        except:
            continue
        
        elapsed = (now - last_update).total_seconds()
        
        if elapsed < STALL_THRESHOLD_SEC:
            continue
        
        log_timeout.warning(f'⏰ {tid} 停滞 {int(elapsed)}秒 (状态: {state})')
        
        # 查看重试和升级状态
        c = conn.cursor()
        c.execute("SELECT remark FROM flow_log WHERE task_id = ? AND remark LIKE '%自动重试%' ORDER BY id DESC LIMIT 1", (tid,))
        retry_row = c.fetchone()
        retry_count = 0
        if retry_row:
            import re
            m = re.search(r'第(\d+)次', retry_row['remark'] or '')
            if m:
                retry_count = int(m.group(1))
        
        c.execute("SELECT remark FROM flow_log WHERE task_id = ? AND remark LIKE '%升级%' ORDER BY id DESC LIMIT 1", (tid,))
        esc_row = c.fetchone()
        esc_level = 0
        if esc_row:
            if '尚书省' in (esc_row['remark'] or ''):
                esc_level = 2
            elif '门下省' in (esc_row['remark'] or ''):
                esc_level = 1
        
        t_now = now_iso()
        
        if retry_count < MAX_RETRY:
            # 阶段1：重试
            new_retry = retry_count + 1
            c.execute("INSERT INTO flow_log (task_id, at, from_dept, to_dept, remark) VALUES (?, ?, '系统', ?, ?)",
                      (tid, t_now, STATE_ORG.get(state, ''), f'⏰ 停滞{int(elapsed)}秒，自动重试第{new_retry}次'))
            c.execute("UPDATE tasks SET updated_at = ? WHERE id = ?", (t_now, tid))
            conn.commit()
            
            # 重新派发
            if state in STATE_AGENT:
                msg = DISPATCH_MESSAGES.get(state, f'请处理任务 {tid}')
                dispatch_agent(tid, STATE_AGENT[state], f'{msg}（重试第{new_retry}次）\n任务ID: {tid}\n标题: {t["title"]}')
            handled.append(f'{tid}: 重试#{new_retry}')
            
        elif esc_level < ESCALATION_LEVELS:
            # 阶段2：升级
            new_level = esc_level + 1
            if new_level == 1:
                target = '门下省'
                target_agent = 'review'
            else:
                target = '尚书省'
                target_agent = 'dispatch'
            
            c.execute("INSERT INTO flow_log (task_id, at, from_dept, to_dept, remark) VALUES (?, ?, '系统', ?, ?)",
                      (tid, t_now, target, f'⏰ 任务长期停滞，升级至{target}协调'))
            c.execute("UPDATE tasks SET updated_at = ? WHERE id = ?", (t_now, tid))
            conn.commit()
            
            dispatch_agent(tid, target_agent, f'💬 任务 {tid} 在{STATE_ORG.get(state, state)}停滞，已重试{retry_count}次，请介入协调。\n标题: {t["title"]}')
            handled.append(f'{tid}: 升级至{target}')
            
        else:
            # 阶段3：自动回滚到上一个稳定状态
            STATE_ROLLBACK = {
                'Inbox': 'Pending', 'Plan': 'Inbox', 'Review': 'Plan',
                'Dispatch': 'Review', 'Doing': 'Dispatch',
            }
            rollback_state = STATE_ROLLBACK.get(state, 'Pending')
            rollback_org = STATE_ORG.get(rollback_state, '')
            
            c.execute("UPDATE tasks SET state = ?, org = ?, updated_at = ? WHERE id = ?",
                      (rollback_state, rollback_org, t_now, tid))
            c.execute("INSERT INTO flow_log (task_id, at, from_dept, to_dept, remark) VALUES (?, ?, '系统', ?, ?)",
                      (tid, t_now, rollback_org, f'🔄 连续停滞，自动回滚到 {rollback_state}'))
            conn.commit()
            
            known_states[tid] = rollback_state
            handled.append(f'{tid}: 回滚到{rollback_state}')
            log_timeout.info(f'🔄 {tid} 回滚到 {rollback_state}')
    
    conn.close()
    return handled

# ══════════════════════════════════════════════
# 派发队列消费（军机处等直接写队列的任务）
# ══════════════════════════════════════════════

PROCESSED_OFFSET_FILE = os.path.join(BASE_DIR, 'data', 'dispatch_consumer_offset.json')

def load_queue_offset():
    try:
        if os.path.exists(PROCESSED_OFFSET_FILE):
            with open(PROCESSED_OFFSET_FILE) as f:
                return json.load(f).get('offset', 0)
    except:
        pass
    return 0

def save_queue_offset(offset):
    try:
        with open(PROCESSED_OFFSET_FILE, 'w') as f:
            json.dump({'offset': offset}, f)
    except:
        pass

def consume_dispatch_queue():
    """消费 dispatch_queue.jsonl 中的未处理条目（主要是军机处任务）"""
    queue_file = os.path.join(BASE_DIR, 'data', 'dispatch_queue.jsonl')
    if not os.path.exists(queue_file):
        return []

    offset = load_queue_offset()
    try:
        with open(queue_file) as f:
            f.seek(offset)
            lines = f.readlines()
            new_offset = f.tell()
    except:
        return []

    if not lines:
        return []

    # 预加载活跃任务ID集合（避免重复派发已完成的任务）
    active_task_ids = set()
    try:
        conn_q = get_conn()
        for row in conn_q.execute("SELECT id FROM tasks WHERE state NOT IN ('Done','Cancelled','Pending') AND archived = 0").fetchall():
            active_task_ids.add(row['id'])
        conn_q.close()
    except:
        pass

    dispatched = []
    for line in lines:
        line = line.strip()
        if not line:
            continue
        try:
            entry = json.loads(line)
        except json.JSONDecodeError:
            continue

        # 只处理 queued 状态的条目
        if entry.get('status') != 'queued':
            continue

        task_id = entry.get('task_id', '')
        agent_id = entry.get('agent_id', '')
        message = entry.get('message', '')

        if not task_id or not agent_id:
            continue

        # 跳过已完成任务的派发
        if task_id not in active_task_ids:
            continue

        # 检查是否已经派发过（防重复）
        if task_id in known_states and agent_id == STATE_AGENT.get(known_states.get(task_id, '')):
            continue

        # 军机处等特殊 Agent 直接派发
        log_dispatch.info(f'📥 队列消费: {task_id} → {agent_id}')
        if dispatch_agent(task_id, agent_id, message):
            dispatched.append(f'{task_id} → {agent_id}')

    save_queue_offset(new_offset)
    return dispatched

def queue_consumer_loop():
    """派发队列消费循环"""
    log_q = logging.getLogger('队列')
    # 启动时跳到文件末尾，只处理新写入的条目
    queue_file = os.path.join(BASE_DIR, 'data', 'dispatch_queue.jsonl')
    if os.path.exists(queue_file):
        with open(queue_file, 'rb') as f:
            f.seek(0, 2)  # seek to end
            save_queue_offset(f.tell())
    log_q.info('📬 派发队列消费者已启动（从尾部开始）')
    while True:
        try:
            dispatched = consume_dispatch_queue()
            for d in dispatched:
                log_q.info(f'  → {d}')
        except Exception as e:
            log_q.error(f'队列消费异常: {e}')
        time.sleep(CHECK_INTERVAL)


# ══════════════════════════════════════════════
# 主循环
# ══════════════════════════════════════════════

def dispatch_loop():
    """自动派发循环"""
    log_dispatch.info('🚀 自动派发守护进程已启动')
    # 初始化已知状态
    conn = get_conn()
    for t in conn.execute("SELECT id, state FROM tasks WHERE archived = 0").fetchall():
        known_states[t['id']] = t['state']
    conn.close()
    
    while True:
        try:
            dispatched = auto_dispatch()
            for d in dispatched:
                log_dispatch.info(f'  → {d}')
        except Exception as e:
            log_dispatch.error(f'派发循环异常: {e}')
        time.sleep(CHECK_INTERVAL)

def timeout_loop():
    """超时检测循环"""
    log_timeout.info('⏰ 超时检测守护进程已启动')
    while True:
        try:
            handled = check_stalled_tasks()
            for h in handled:
                log_timeout.info(f'  → {h}')
        except Exception as e:
            log_timeout.error(f'超时检测异常: {e}')
        time.sleep(CHECK_INTERVAL)

def hotreload_loop():
    """热加载守护"""
    import hotreload
    hotreload.watch()

def start_web():
    """启动看板Web服务"""
    log_web.info(f'🌐 启动看板服务 http://127.0.0.1:{WEB_PORT}')
    sys.path.insert(0, os.path.join(BASE_DIR, 'scripts'))
    from web import app
    app.run(host='127.0.0.1', port=WEB_PORT, debug=False, use_reloader=False)

# ══════════════════════════════════════════════
# 链条健康监控
# ══════════════════════════════════════════════

def chain_health_check():
    """监控链条健康：任务长时间无流转 = 链条可能断裂"""
    conn = get_conn()
    tasks = conn.execute(
        "SELECT id, state, org, title, updated_at FROM tasks "
        "WHERE state NOT IN ('Done', 'Cancelled', 'Pending') AND archived = 0"
    ).fetchall()
    
    now = datetime.now(CST)
    alerts = []
    
    for t in tasks:
        tid = t['id']
        state = t['state']
        try:
            last_update = datetime.fromisoformat(t['updated_at'])
            if last_update.tzinfo is None:
                last_update = last_update.replace(tzinfo=CST)
        except:
            continue
        
        elapsed = (now - last_update).total_seconds()
        
        # Doing 状态超过600秒 = 执行层可能卡死，需上报
        if state == 'Doing' and elapsed > 600:
            alerts.append(f'🚨 {tid} 在 [执行层] 停留 {int(elapsed)}秒 — 子任务可能卡死，需尚书省巡检并上报皇上')
        # 其他状态超过300秒 = 可能链条断裂
        elif elapsed > 300:
            agent = STATE_AGENT.get(state, 'unknown')
            alerts.append(f'⚠️ {tid} 在 [{state}] 停留 {int(elapsed)}秒 — {agent} 可能未响应')

    # 🔍 假完成检测（三重检查）
    fake_done_tasks = conn.execute(
        "SELECT t.id, t.title, t.updated_at FROM tasks t "
        "WHERE t.state = 'Done' AND t.archived = 0 "
        "AND t.updated_at > datetime('now', '-10 minutes', '+8 hours')"
    ).fetchall()

    for t in fake_done_tasks:
        tid = t['id']
        should_rollback = False
        rollback_reason = ''

        # 检查1: 最后一条progress是否包含失败关键词
        row = conn.execute(
            "SELECT text FROM progress_log WHERE task_id = ? ORDER BY id DESC LIMIT 1", (tid,)
        ).fetchone()
        last_text = (row['text'] or '') if row else ''
        fail_keywords = ['无法', '失败', '需要', '缺少', '不存在', '拒绝', '❌', '错误', '认证失败', 'Bad credentials', 'permission denied', '不足', '未找到']
        if any(kw in last_text for kw in fail_keywords):
            should_rollback = True
            rollback_reason = f'最后进展含失败信息: {last_text[:100]}'

        # 检查2: Doing→Done 时间差 < 30秒 = 极速假完成
        if not should_rollback:
            doing_log = conn.execute(
                "SELECT at FROM flow_log WHERE task_id = ? AND remark LIKE '%Doing%' ORDER BY id DESC LIMIT 1", (tid,)
            ).fetchone()
            if doing_log:
                try:
                    doing_time = datetime.fromisoformat(doing_log['at'])
                    done_time = datetime.fromisoformat(t['updated_at'])
                    if (done_time - doing_time).total_seconds() < 30:
                        should_rollback = True
                        rollback_reason = f'极速完成: Doing→Done仅{(done_time - doing_time).total_seconds():.0f}秒，不可能产出有效代码'
                except: pass

        # 检查3: 最后进展太短（<30字符）= 可能是空话
        if not should_rollback and last_text and len(last_text.strip()) < 30:
            should_rollback = True
            rollback_reason = f'产出太短({len(last_text.strip())}字符): {last_text[:80]}'

        # 执行回滚
        if should_rollback:
            conn.execute("UPDATE tasks SET state = 'Doing', org = '执行层', updated_at = ? WHERE id = ?",
                         (now_iso(), tid))
            conn.execute("INSERT INTO flow_log (task_id, at, from_dept, to_dept, remark) VALUES (?, ?, '监察院', '执行层', ?)",
                         (tid, now_iso(), f'🛡️ 监察院拦截假完成：{rollback_reason}。回滚到Doing。'))
            conn.execute("INSERT INTO supervision_log (at, level, detail, from_dept, action) VALUES (?, 'danger', ?, '监察院', 'fake-done-detect')",
                         (now_iso(), f'🚨 任务 {tid} 假完成拦截：{rollback_reason}'))
            conn.commit()
            alerts.append(f'🛡️ 监察院拦截：{tid} 假完成回滚 — {rollback_reason}')

    conn.close()
    return alerts

def chain_monitor_loop():
    """链条监控循环"""
    log_chain = logging.getLogger('链条')
    log_chain.info('🔗 链条健康监控已启动')
    while True:
        try:
            alerts = chain_health_check()
            for a in alerts:
                log_chain.warning(a)
        except Exception as e:
            log_chain.error(f'链条监控异常: {e}')
        time.sleep(CHECK_INTERVAL)

# ══════════════════════════════════════════════
# 入口
# ══════════════════════════════════════════════

if __name__ == '__main__':
    print('═' * 50)
    print('🏛️  三省六部 · 守护进程')
    print('═' * 50)
    print(f'📡 看板: http://127.0.0.1:{WEB_PORT}')
    print(f'⏱️  超时阈值: {STALL_THRESHOLD_SEC}秒')
    print(f'🔄 检查间隔: {CHECK_INTERVAL}秒')
    print(f'🔥 热加载: agents.list + SOUL.md')
    print('═' * 50)
    
    # 确保数据库存在
    get_conn()
    
    # 启动守护线程
    t1 = threading.Thread(target=dispatch_loop, daemon=True, name='dispatch')
    t2 = threading.Thread(target=timeout_loop, daemon=True, name='timeout')
    t3 = threading.Thread(target=hotreload_loop, daemon=True, name='hotreload')
    t4 = threading.Thread(target=chain_monitor_loop, daemon=True, name='chain')
    t5 = threading.Thread(target=queue_consumer_loop, daemon=True, name='queue')
    t1.start()
    t2.start()
    t3.start()
    t4.start()
    t5.start()
    
    # 主线程跑 Web 服务（阻塞）
    start_web()
