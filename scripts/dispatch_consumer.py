#!/usr/bin/env python3
"""
派发消费者 — 读取 dispatch_queue.jsonl，调用 OpenClaw Gateway API 派发 Agent
独立运行: python3 dispatch_consumer.py
或由 daemons.py 在线程中调用
"""
import json
import os
import sys
import time
import subprocess
import logging

BASE_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
QUEUE_FILE = os.path.join(BASE_DIR, 'data', 'dispatch_queue.jsonl')
PROCESSED_FILE = os.path.join(BASE_DIR, 'data', 'dispatch_processed.json')

logging.basicConfig(level=logging.INFO, format='%(asctime)s [%(name)s] %(message)s', datefmt='%H:%M:%S')
log = logging.getLogger('消费者')

def load_processed():
    if os.path.exists(PROCESSED_FILE):
        with open(PROCESSED_FILE) as f:
            return json.load(f)
    return {'last_offset': 0, 'dispatched': []}

def save_processed(data):
    with open(PROCESSED_FILE, 'w') as f:
        json.dump(data, f, ensure_ascii=False, indent=2)

def dispatch_via_cli(agent_id, message):
    """通过 OpenClaw CLI 派发消息给 Agent"""
    try:
        # 方式1：使用 openclaw 的 gateway API
        # 尝试通过 HTTP 调用 gateway 的 spawn 接口
        import urllib.request
        
        # Gateway 通常运行在 localhost:3000 或类似端口
        # 先检查环境变量或默认端口
        gateway_url = os.environ.get('OPENCLAW_GATEWAY_URL', 'http://localhost:3000')
        
        payload = json.dumps({
            'agentId': agent_id,
            'message': message,
        }).encode()
        
        req = urllib.request.Request(
            f'{gateway_url}/api/sessions/spawn',
            data=payload,
            headers={'Content-Type': 'application/json'},
            method='POST'
        )
        
        try:
            resp = urllib.request.urlopen(req, timeout=10)
            result = json.loads(resp.read())
            log.info(f'✅ Gateway API 派发成功: {agent_id}')
            return True
        except Exception as e:
            log.warning(f'Gateway API 不可用: {e}')
            
        # 方式2：写入指令文件，由主 Agent 轮询处理
        instruction_file = os.path.join(BASE_DIR, 'data', 'pending_dispatch.jsonl')
        entry = {
            'agent_id': agent_id,
            'message': message,
            'at': time.strftime('%Y-%m-%dT%H:%M:%S'),
        }
        with open(instruction_file, 'a') as f:
            f.write(json.dumps(entry, ensure_ascii=False) + '\n')
        log.info(f'✅ 已写入指令文件: {agent_id}')
        return True
        
    except Exception as e:
        log.error(f'❌ 派发失败: {e}')
        return False

def process_queue():
    """处理队列中的派发请求"""
    if not os.path.exists(QUEUE_FILE):
        return
    
    state = load_processed()
    last_offset = state.get('last_offset', 0)
    
    with open(QUEUE_FILE) as f:
        f.seek(last_offset)
        lines = f.readlines()
        new_offset = f.tell()
    
    if not lines:
        return
    
    dispatched = 0
    for line in lines:
        line = line.strip()
        if not line:
            continue
        try:
            entry = json.loads(line)
            task_id = entry.get('task_id', '')
            agent_id = entry.get('agent_id', '')
            message = entry.get('message', '')
            
            log.info(f'📥 处理派发: {task_id} → {agent_id}')
            
            if dispatch_via_cli(agent_id, message):
                state['dispatched'].append({
                    'task_id': task_id,
                    'agent_id': agent_id,
                    'at': entry.get('at', ''),
                })
                dispatched += 1
        except json.JSONDecodeError:
            continue
    
    state['last_offset'] = last_offset + len(''.join(lines))
    save_processed(state)
    
    if dispatched > 0:
        log.info(f'✅ 本次处理 {dispatched} 个派发请求')

def run_consumer(interval=10):
    """持续消费队列"""
    log.info('🚀 派发消费者已启动')
    while True:
        try:
            process_queue()
        except Exception as e:
            log.error(f'消费者异常: {e}')
        time.sleep(interval)

if __name__ == '__main__':
    run_consumer()
