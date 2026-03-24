#!/usr/bin/env python3
"""
OpenClaw Gateway 健康守护进程
- HTTP 健康检查（不是只看进程活没活）
- 检测卡死（进程在但不响应）
- 记录宕机时长 + 自动恢复
- 每 30 秒向日志汇报一次状态

启动: python3 scripts/gatekeeper.py
systemd: 见 gatekeeper.service
"""
import subprocess
import time
import json
import os
import sys
import logging
from datetime import datetime, timezone, timedelta
from urllib.request import urlopen, Request
from urllib.error import URLError

# ── 配置 ──
GATEWAY_PORT = 18789
GATEWAY_URL = f'http://127.0.0.1:{GATEWAY_PORT}/'
HEALTH_CHECK_TIMEOUT = 5        # HTTP 超时秒数
CHECK_INTERVAL = 10             # 检查间隔秒数
STUCK_THRESHOLD = 3             # 连续无响应多少次判定为卡死
FORCE_RESTART_COOLDOWN = 60     # 强制重启冷却时间（秒）
STATUS_LOG_INTERVAL = 30        # 状态日志间隔（秒）
LOG_DIR = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), 'data')
LOG_FILE = os.path.join(LOG_DIR, 'gatekeeper.log')
STATUS_FILE = os.path.join(LOG_DIR, 'gatekeeper_status.json')

CST = timezone(timedelta(hours=8))

# ── 日志 ──
os.makedirs(LOG_DIR, exist_ok=True)
logging.basicConfig(
    level=logging.INFO,
    format='%(asctime)s [%(name)s] %(message)s',
    datefmt='%H:%M:%S',
    handlers=[
        logging.StreamHandler(),
        logging.FileHandler(LOG_FILE, encoding='utf-8'),
    ]
)
log = logging.getLogger('门神')


def now_str():
    return datetime.now(CST).strftime('%Y-%m-%d %H:%M:%S')


def now_ts():
    return time.time()


def get_gateway_pid():
    """获取 Gateway 进程 PID"""
    try:
        out = subprocess.check_output(
            ['pgrep', '-f', 'openclaw-gateway'],
            stderr=subprocess.DEVNULL, timeout=3
        ).decode().strip()
        pids = [int(p) for p in out.split('\n') if p]
        return pids[0] if pids else None
    except (subprocess.CalledProcessError, subprocess.TimeoutExpired, ValueError):
        return None


def http_health_check():
    """HTTP 健康检查 — 不是只看端口，而是看能否正常响应"""
    try:
        req = Request(GATEWAY_URL, method='GET')
        with urlopen(req, timeout=HEALTH_CHECK_TIMEOUT) as resp:
            code = resp.getcode()
            return code == 200, code
    except URLError as e:
        return False, str(e)
    except Exception as e:
        return False, str(e)


def force_restart_gateway():
    """强制重启 Gateway（当卡死时用）"""
    pid = get_gateway_pid()
    if pid:
        log.warning(f'🔪 杀死卡死进程 PID={pid}')
        try:
            os.kill(pid, 15)  # SIGTERM 先温柔
            time.sleep(3)
            if get_gateway_pid() == pid:
                os.kill(pid, 9)  # SIGKILL 再暴力
                time.sleep(2)
        except ProcessLookupError:
            pass

    # systemd 用户服务会自动拉起来（Restart=always）
    # 但如果 systemd 也没拉起来，手动启动
    time.sleep(5)
    if not get_gateway_pid():
        log.warning('🚀 systemd 未自动拉起，手动启动...')
        try:
            subprocess.run(
                ['systemctl', '--user', 'start', 'openclaw-gateway.service'],
                timeout=10, env={**os.environ, 'XDG_RUNTIME_DIR': f'/run/user/{os.getuid()}'}
            )
        except Exception as e:
            log.error(f'手动启动失败: {e}')


def save_status(data):
    """保存当前状态到文件"""
    with open(STATUS_FILE, 'w', encoding='utf-8') as f:
        json.dump(data, f, ensure_ascii=False, indent=2)


def main():
    log.info('=' * 50)
    log.info('🛡️  门神 · Gateway 健康守护进程')
    log.info(f'📡 目标: {GATEWAY_URL}')
    log.info(f'⏱️  检查间隔: {CHECK_INTERVAL}秒')
    log.info(f'💀 卡死阈值: {STUCK_THRESHOLD}次无响应')
    log.info('=' * 50)

    consecutive_failures = 0
    last_restart_ts = 0
    last_status_log_ts = 0
    total_downtime_sec = 0
    downtime_start = None
    restart_count = 0
    start_time = now_ts()

    while True:
        try:
            pid = get_gateway_pid()
            ok, detail = http_health_check()
            current_ts = now_ts()

            if ok:
                # ✅ 正常
                if consecutive_failures > 0:
                    # 从故障恢复
                    down_sec = int(current_ts - downtime_start) if downtime_start else 0
                    total_downtime_sec += down_sec
                    log.info(f'✅ Gateway 已恢复！宕机 {down_sec} 秒 (PID={pid})')
                    downtime_start = None

                consecutive_failures = 0

                # 定期状态日志
                if current_ts - last_status_log_ts >= STATUS_LOG_INTERVAL:
                    uptime = int(current_ts - start_time)
                    log.info(f'💓 正常 | PID={pid} | 运行 {uptime}秒 | 累计重启 {restart_count}次 | 累计宕机 {total_downtime_sec}秒')
                    last_status_log_ts = current_ts

            else:
                # ❌ 异常
                consecutive_failures += 1
                if downtime_start is None:
                    downtime_start = current_ts

                if pid:
                    log.warning(f'⚠️ 进程在 (PID={pid}) 但 HTTP 无响应: {detail} | 连续 {consecutive_failures}/{STUCK_THRESHOLD}')
                else:
                    log.warning(f'💀 进程不存在，HTTP 失败: {detail} | 连续 {consecutive_failures}/{STUCK_THRESHOLD}')

                # 达到阈值 → 强制重启
                if consecutive_failures >= STUCK_THRESHOLD:
                    if current_ts - last_restart_ts >= FORCE_RESTART_COOLDOWN:
                        log.error(f'🚨 连续 {STUCK_THRESHOLD} 次无响应，强制重启！')
                        force_restart_gateway()
                        last_restart_ts = current_ts
                        restart_count += 1
                        consecutive_failures = 0
                    else:
                        remaining = int(FORCE_RESTART_COOLDOWN - (current_ts - last_restart_ts))
                        log.info(f'⏳ 冷却中，{remaining}秒后可再次重启')

            # 保存状态
            save_status({
                'timestamp': now_str(),
                'pid': pid,
                'http_ok': ok,
                'http_detail': str(detail),
                'consecutive_failures': consecutive_failures,
                'restart_count': restart_count,
                'total_downtime_sec': total_downtime_sec,
                'uptime_sec': int(current_ts - start_time),
            })

        except Exception as e:
            log.error(f'守护异常: {e}')

        time.sleep(CHECK_INTERVAL)


if __name__ == '__main__':
    main()
