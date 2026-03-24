#!/usr/bin/env python3
"""初始化三省六部 SQLite 数据库"""
import sqlite3
import os

DB_PATH = os.path.join(os.path.dirname(__file__), 'court.db')

def init():
    conn = sqlite3.connect(DB_PATH)
    conn.execute('PRAGMA journal_mode=WAL')
    conn.execute('PRAGMA busy_timeout=5000')
    c = conn.cursor()
    
    # 任务表
    c.execute('''CREATE TABLE IF NOT EXISTS tasks (
        id TEXT PRIMARY KEY,
        title TEXT NOT NULL,
        state TEXT NOT NULL DEFAULT 'Pending',
        org TEXT,
        priority TEXT DEFAULT 'normal',
        created_at TEXT NOT NULL,
        updated_at TEXT NOT NULL,
        output TEXT DEFAULT '',
        block TEXT DEFAULT '无',
        review_round INTEGER DEFAULT 0,
        archived INTEGER DEFAULT 0
    )''')
    
    # 流转记录
    c.execute('''CREATE TABLE IF NOT EXISTS flow_log (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        task_id TEXT NOT NULL,
        at TEXT NOT NULL,
        from_dept TEXT,
        to_dept TEXT,
        remark TEXT,
        FOREIGN KEY (task_id) REFERENCES tasks(id)
    )''')
    
    # 进展记录
    c.execute('''CREATE TABLE IF NOT EXISTS progress_log (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        task_id TEXT NOT NULL,
        at TEXT NOT NULL,
        agent TEXT,
        text TEXT,
        todos TEXT DEFAULT '[]',
        tokens INTEGER DEFAULT 0,
        cost REAL DEFAULT 0.0,
        FOREIGN KEY (task_id) REFERENCES tasks(id)
    )''')
    
    # 子任务
    c.execute('''CREATE TABLE IF NOT EXISTS subtasks (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        task_id TEXT NOT NULL,
        title TEXT NOT NULL,
        dept TEXT,
        status TEXT DEFAULT 'pending',
        detail TEXT DEFAULT '',
        created_at TEXT NOT NULL,
        updated_at TEXT NOT NULL,
        FOREIGN KEY (task_id) REFERENCES tasks(id)
    )''')
    
    # 索引
    c.execute('CREATE INDEX IF NOT EXISTS idx_tasks_state ON tasks(state)')
    c.execute('CREATE INDEX IF NOT EXISTS idx_flow_task ON flow_log(task_id)')
    c.execute('CREATE INDEX IF NOT EXISTS idx_progress_task ON progress_log(task_id)')
    c.execute('CREATE INDEX IF NOT EXISTS idx_subtasks_task ON subtasks(task_id)')

    # 监察院审计日志
    c.execute('''CREATE TABLE IF NOT EXISTS supervision_log (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        at TEXT NOT NULL,
        level TEXT NOT NULL DEFAULT 'info',
        check_type TEXT NOT NULL,
        task_id TEXT,
        from_dept TEXT,
        to_dept TEXT,
        action TEXT,
        result TEXT NOT NULL,
        detail TEXT DEFAULT '',
        blocked INTEGER DEFAULT 0
    )''')
    c.execute('CREATE INDEX IF NOT EXISTS idx_supervision_at ON supervision_log(at)')
    c.execute('CREATE INDEX IF NOT EXISTS idx_supervision_level ON supervision_log(level)')
    
    # Agent 运行日志（各部门操作记录）
    c.execute('''CREATE TABLE IF NOT EXISTS agent_activity_log (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        at TEXT NOT NULL,
        agent_id TEXT NOT NULL,
        action TEXT NOT NULL,
        detail TEXT DEFAULT '',
        duration_ms INTEGER DEFAULT 0,
        result TEXT DEFAULT '',
        task_id TEXT,
        status TEXT DEFAULT 'ok'
    )''')
    c.execute('CREATE INDEX IF NOT EXISTS idx_activity_agent ON agent_activity_log(agent_id)')
    c.execute('CREATE INDEX IF NOT EXISTS idx_activity_at ON agent_activity_log(at)')
    c.execute('CREATE INDEX IF NOT EXISTS idx_activity_status ON agent_activity_log(status)')

    conn.commit()
    conn.close()
    print(f'✅ 数据库初始化完成: {DB_PATH}')

if __name__ == '__main__':
    init()
