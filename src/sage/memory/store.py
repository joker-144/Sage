"""
记忆层 — SQLite 统一存储

存储内容:
  - conversations: 对话会话
  - messages: 对话消息（含工具调用）
  - session_summaries: 跨会话摘要（长期记忆基础）
  - memory_embeddings: 记忆向量索引（语义检索）
  - file_index: 代码库文件索引（含 Embedding 向量）
  - lessons: 经验教训（已废弃，由 memory_embeddings 替代）

三层记忆架构:
  - 工作记忆 (Working Memory): 当前对话消息 + 实时上下文（内存）
  - 长期记忆 (Long-term Memory): 跨会话摘要 + 经验教训 + 用户偏好（SQLite）
  - 语义记忆 (Semantic Memory): 对话 + 代码向量的语义检索（SQLite + Embedding）
"""
from __future__ import annotations

import json
import sqlite3
import threading
from datetime import datetime
from pathlib import Path
from typing import Any, Optional

from sage.config import get_config


# ── Schema DDL ──

SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS conversations (
    id TEXT PRIMARY KEY,
    title TEXT,
    created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
    updated_at TIMESTAMP,
    compressed_rounds INTEGER DEFAULT 0,
    saved_tokens INTEGER DEFAULT 0
);

CREATE TABLE IF NOT EXISTS messages (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    conversation_id TEXT NOT NULL,
    role TEXT NOT NULL,
    content TEXT NOT NULL,
    tool_call_id TEXT,
    tool_name TEXT,
    tool_args TEXT,
    tokens INTEGER DEFAULT 0,
    reasoning TEXT,
    created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
    FOREIGN KEY (conversation_id) REFERENCES conversations(id)
);

-- 会话摘要 — 每条对话结束后自动生成，供长期记忆跨会话召回
CREATE TABLE IF NOT EXISTS session_summaries (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    conversation_id TEXT NOT NULL,
    summary TEXT NOT NULL,
    key_decisions TEXT,
    user_preferences TEXT,
    completed_tasks TEXT,
    unresolved_items TEXT,
    tech_stack TEXT,
    token_count INTEGER DEFAULT 0,
    created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
    FOREIGN KEY (conversation_id) REFERENCES conversations(id)
);

-- 记忆向量索引 — 统一存储经验和知识的 Embedding 向量
CREATE TABLE IF NOT EXISTS memory_embeddings (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    conversation_id TEXT,
    memory_type TEXT NOT NULL DEFAULT 'lesson',
    content TEXT NOT NULL,
    embedding BLOB,
    metadata TEXT,
    importance REAL DEFAULT 0.5,
    access_count INTEGER DEFAULT 0,
    created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
    last_accessed TIMESTAMP
);

CREATE TABLE IF NOT EXISTS file_index (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    file_path TEXT NOT NULL,
    start_line INTEGER,
    end_line INTEGER,
    content TEXT NOT NULL,
    embedding BLOB,
    file_hash TEXT,
    indexed_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
    -- 论文元数据（索引时提取，供检索结果标注来源）
    title TEXT,
    authors TEXT,
    year TEXT,
    doi TEXT,
    page_start INTEGER,
    page_end INTEGER
);

CREATE TABLE IF NOT EXISTS lessons (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    content TEXT NOT NULL,
    tags TEXT,
    embedding BLOB,
    created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
);

-- Token 用量记录 — 每次 LLM 调用持久化，供仪表盘统计
CREATE TABLE IF NOT EXISTS token_usage (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    conversation_id TEXT,
    session_id TEXT,
    prompt_tokens INTEGER DEFAULT 0,
    completion_tokens INTEGER DEFAULT 0,
    total_tokens INTEGER DEFAULT 0,
    model TEXT,
    created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
);

-- 意图纠正反馈 — P2-2：用户判定意图分析有误并给出正确意图，沉淀为用户画像数据
CREATE TABLE IF NOT EXISTS intent_feedback (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    conversation_id TEXT,
    original_input TEXT,
    orig_complexity TEXT,
    orig_role TEXT,
    corrected_complexity TEXT,
    corrected_role TEXT,
    supplement TEXT,
    created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
);

CREATE INDEX IF NOT EXISTS idx_messages_conv ON messages(conversation_id);
CREATE INDEX IF NOT EXISTS idx_file_index_path ON file_index(file_path);
CREATE INDEX IF NOT EXISTS idx_session_summaries_conv ON session_summaries(conversation_id);
CREATE INDEX IF NOT EXISTS idx_memory_embeddings_type ON memory_embeddings(memory_type);
CREATE INDEX IF NOT EXISTS idx_memory_embeddings_importance ON memory_embeddings(importance DESC);
CREATE INDEX IF NOT EXISTS idx_token_usage_created ON token_usage(created_at);
CREATE INDEX IF NOT EXISTS idx_intent_feedback_conv ON intent_feedback(conversation_id);
"""


class _ThreadSafeConnection:
    """线程安全 SQLite 连接代理 — 所有调用包裹实例级 RLock

    SQLite 默认单连接不支持并发操作（check_same_thread=False 只是跳过程序
    层面的线程检查，底层仍非线程安全）。本代理将 execute/commit 等全部
    串行化，避免多线程读写同一连接时的 "database is locked" 与数据竞争。
    """

    def __init__(self, conn: sqlite3.Connection, lock: threading.RLock):
        self._conn = conn
        self._lock = lock

    def execute(self, sql, parameters=()):
        with self._lock:
            return self._conn.execute(sql, parameters)

    def executemany(self, sql, seq_of_parameters):
        with self._lock:
            return self._conn.executemany(sql, seq_of_parameters)

    def executescript(self, sql_script):
        with self._lock:
            return self._conn.executescript(sql_script)

    def commit(self):
        with self._lock:
            return self._conn.commit()

    def rollback(self):
        with self._lock:
            return self._conn.rollback()

    def close(self):
        with self._lock:
            return self._conn.close()

    def cursor(self):
        with self._lock:
            return self._conn.cursor()

    # row_factory 需透传到底层连接（sqlite3.Row 必须设置在原生连接上）
    @property
    def row_factory(self):
        return self._conn.row_factory

    @row_factory.setter
    def row_factory(self, value):
        self._conn.row_factory = value

    # 属性透传（total_changes 等只读属性）
    def __getattr__(self, name):
        return getattr(self._conn, name)


class MemoryStore:
    """SQLite 统一存储 — 线程安全的单例

    注意：单例以第一次初始化的 db_path 为准。
    如需切换数据库（如测试），调用 reset_store() 重置单例。
    """

    _instance: Optional["MemoryStore"] = None
    _lock = threading.Lock()

    def __new__(cls, *args, **kwargs):
        with cls._lock:
            if cls._instance is None:
                cls._instance = super().__new__(cls)
                cls._instance._initialized = False
            return cls._instance

    def __init__(self, db_path: Optional[str] = None):
        if self._initialized:
            return
        config = get_config()
        self.db_path = db_path or config.memory_sqlite_path
        # 确保目录存在
        Path(self.db_path).parent.mkdir(parents=True, exist_ok=True)
        # 实例级写锁：包裹所有连接调用，保证跨线程并发安全
        self._conn_lock = threading.RLock()
        # WAL 模式提升并发读写（读不阻塞写）；busy_timeout 缓解写锁等待
        raw_conn = sqlite3.connect(self.db_path, check_same_thread=False, timeout=15)
        raw_conn.execute("PRAGMA journal_mode=WAL")
        raw_conn.execute("PRAGMA busy_timeout=15000")
        self._conn = _ThreadSafeConnection(raw_conn, self._conn_lock)
        self._conn.row_factory = sqlite3.Row
        self._conn.executescript(SCHEMA_SQL)
        self._conn.commit()
        self._initialized = True
        # 迁移：检测旧向量维度，不匹配时自动清空（智谱 1024维 → 本地 384维）
        self._migrate_embedding_dim()
        # 迁移：为旧数据库的 messages 表补充 reasoning 列（持久化模型思考内容）
        self._migrate_messages_reasoning()
        # 迁移：为旧数据库的 messages 表补充 attachments 列（多模态图片）
        self._migrate_messages_attachments()
        # 迁移：为旧数据库的 conversations 表补充上下文压缩统计列
        self._migrate_conversations_context_stats()

    def _migrate_embedding_dim(self):
        """检测并清理维度不匹配的旧向量数据

        更换 Embedding 模型（如 all-MiniLM-L6-v2 384 维 → bge-small-zh-v1.5 512 维）
        后，旧向量与新模型维度不兼容。首次启动时根据 EMBEDDING_MODEL_DIMS
        检测当前模型期望维度，不匹配时清空旧向量（下次索引自动重建），
        避免搜索时维度冲突。当前模型未收录在维度表时不清理（保守策略，
        检索阶段会自动跳过维度不匹配的行）。
        同时检测 file_index 表是否包含论文元数据字段，缺失时重建表（用户确认清空重建）。
        """
        try:
            from sage.config import EMBEDDING_MODEL_DIMS, get_config

            expected_dim = EMBEDDING_MODEL_DIMS.get(get_config().llm_embedding_model)

            # 检测 file_index 表是否含元数据字段（旧表升级时需重建）
            cols = {row["name"] for row in self._conn.execute("PRAGMA table_info(file_index)").fetchall()}
            required_new_cols = {"title", "authors", "year", "doi", "page_start", "page_end"}
            if not required_new_cols.issubset(cols):
                # 旧表缺失元数据字段 — 重建表（清空老索引数据，用户已确认）
                self._conn.execute("DROP TABLE IF EXISTS file_index")
                self._conn.execute(
                    """CREATE TABLE file_index (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    file_path TEXT NOT NULL,
                    start_line INTEGER,
                    end_line INTEGER,
                    content TEXT NOT NULL,
                    embedding BLOB,
                    file_hash TEXT,
                    indexed_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                    title TEXT,
                    authors TEXT,
                    year TEXT,
                    doi TEXT,
                    page_start INTEGER,
                    page_end INTEGER
                    )"""
                )
                self._conn.execute(
                    "CREATE INDEX IF NOT EXISTS idx_file_index_path ON file_index(file_path)"
                )
                self._conn.commit()

            if expected_dim is None:
                return

            # 检查 file_index 表
            row = self._conn.execute(
                "SELECT embedding FROM file_index WHERE embedding IS NOT NULL LIMIT 1"
            ).fetchone()
            if row and row["embedding"] is not None:
                dim = len(row["embedding"]) // 4  # float32 = 4 bytes
                if dim != expected_dim:
                    self._conn.execute("UPDATE file_index SET embedding = NULL")
                    self._conn.execute("UPDATE file_index SET file_hash = NULL")
                    self._conn.commit()

            # 检查 memory_embeddings 表
            row = self._conn.execute(
                "SELECT embedding FROM memory_embeddings WHERE embedding IS NOT NULL LIMIT 1"
            ).fetchone()
            if row and row["embedding"] is not None:
                dim = len(row["embedding"]) // 4
                if dim != expected_dim:
                    self._conn.execute("UPDATE memory_embeddings SET embedding = NULL")
                    self._conn.commit()
        except Exception:
            pass

    def _migrate_messages_reasoning(self):
        """为旧数据库的 messages 表补充 reasoning 列

        v0.6.1 新增：持久化模型思考内容（reasoning_content）。
        旧数据库 messages 表无 reasoning 列，此处通过 ALTER TABLE 自动补列，
        保证已有用户数据平滑升级，不丢失历史对话。
        """
        try:
            cols = {row["name"] for row in self._conn.execute("PRAGMA table_info(messages)").fetchall()}
            if "reasoning" not in cols:
                self._conn.execute("ALTER TABLE messages ADD COLUMN reasoning TEXT")
                self._conn.commit()
        except Exception:
            pass

    def _migrate_messages_attachments(self):
        """为旧数据库的 messages 表补充 attachments 列

        v1.3.4 新增：多模态输入的图片数据（base64 JSON）。
        历史对话恢复时据此把图片重新挂回上下文，
        否则用户发过的图在下一轮就"失明"了。
        旧数据库无此列，通过 ALTER TABLE 自动补列，保证平滑升级。
        """
        try:
            cols = {row["name"] for row in self._conn.execute("PRAGMA table_info(messages)").fetchall()}
            if "attachments" not in cols:
                self._conn.execute("ALTER TABLE messages ADD COLUMN attachments TEXT")
                self._conn.commit()
        except Exception:
            pass

    def _migrate_conversations_context_stats(self):
        """为旧数据库的 conversations 表补充上下文压缩统计列

        持久化每个对话的「已压缩轮数 / 累计节省 token」，删除对话时随行清空。
        旧数据库 conversations 表无这两列，此处通过 ALTER TABLE 自动补列，
        保证已有用户数据平滑升级，不丢失历史对话。
        """
        try:
            cols = {row["name"] for row in self._conn.execute("PRAGMA table_info(conversations)").fetchall()}
            new_cols = [
                ("compressed_rounds", "INTEGER DEFAULT 0"),
                ("saved_tokens", "INTEGER DEFAULT 0"),
            ]
            for name, ddl in new_cols:
                if name not in cols:
                    self._conn.execute(f"ALTER TABLE conversations ADD COLUMN {name} {ddl}")
            self._conn.commit()
        except Exception:
            pass

    @property
    def conn(self) -> sqlite3.Connection:
        return self._conn

    # ── 对话 ──

    def create_conversation(self, conv_id: str, title: str = "") -> None:
        """创建新对话"""
        # 防御：禁止空 ID 写入，避免产生 id='' 的脏数据导致后续删除/加载失败
        if not conv_id or not conv_id.strip():
            raise ValueError("conversation_id 不能为空")
        self._conn.execute(
            "INSERT OR IGNORE INTO conversations (id, title, updated_at) VALUES (?, ?, CURRENT_TIMESTAMP)",
            (conv_id, title),
        )
        self._conn.commit()

    def update_conversation_title(self, conv_id: str, title: str) -> None:
        """只在标题为空时设置标题（取用户首条消息的前30字符）"""
        title = title[:30].replace("\n", " ").strip()
        if len(title) > 15:
            title = title[:15] + "..."
        self._conn.execute(
            "UPDATE conversations SET title = ?, updated_at = CURRENT_TIMESTAMP "
            "WHERE id = ? AND (title IS NULL OR title = '')",
            (title, conv_id),
        )
        self._conn.commit()

    def add_message(
        self,
        conversation_id: str,
        role: str,
        content: str,
        tool_call_id: str = "",
        tool_name: str = "",
        tool_args: str = "",
        tokens: int = 0,
        reasoning: str = "",
        attachments: str = "",
    ) -> int:
        """添加消息，返回消息 id

        Args:
            reasoning: 模型思考内容（reasoning_content，推理模型才有），
                       仅 role='assistant' 时有意义，用于完整持久化 agent 回复。
            attachments: 多模态图片数据（base64 JSON 数组字符串），
                       仅 role='user' 且用户附带图片时有值，用于多轮恢复时重新挂载图片。
        """
        # 防御：禁止空 conversation_id，避免产生关联不到对话的孤儿消息
        if not conversation_id or not conversation_id.strip():
            raise ValueError("conversation_id 不能为空")
        cur = self._conn.execute(
            """INSERT INTO messages
               (conversation_id, role, content, tool_call_id, tool_name, tool_args, tokens, reasoning, attachments)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)""",
            (conversation_id, role, content, tool_call_id or None,
             tool_name or None, tool_args or None, tokens, reasoning or None,
             attachments or None),
        )
        # 同步更新对话的 updated_at，让侧栏按最近活跃度排序
        self._conn.execute(
            "UPDATE conversations SET updated_at = CURRENT_TIMESTAMP WHERE id = ?",
            (conversation_id,),
        )
        self._conn.commit()
        return cur.lastrowid

    def list_conversations(self, limit: int = 50) -> list[dict]:
        """获取对话列表（按更新时间倒序）"""
        rows = self._conn.execute(
            "SELECT id, title, created_at, updated_at FROM conversations ORDER BY updated_at DESC LIMIT ?",
            (limit,),
        ).fetchall()
        return [dict(r) for r in rows]

    def get_messages(self, conversation_id: str, limit: int = 100) -> list[dict]:
        """获取对话的消息列表"""
        rows = self._conn.execute(
            "SELECT * FROM messages WHERE conversation_id = ? ORDER BY id ASC LIMIT ?",
            (conversation_id, limit),
        ).fetchall()
        return [dict(r) for r in rows]

    def update_message_content(self, message_id: int, content: str) -> bool:
        """按消息 id 更新 content（用于历史消息修复，如竖排文本规整）"""
        cur = self._conn.execute(
            "UPDATE messages SET content = ? WHERE id = ?",
            (content, message_id),
        )
        self._conn.commit()
        return cur.rowcount > 0

    def delete_conversation(self, conversation_id: str) -> bool:
        """删除对话及其所有消息"""
        self._conn.execute(
            "DELETE FROM messages WHERE conversation_id = ?",
            (conversation_id,),
        )
        self._conn.execute(
            "DELETE FROM conversations WHERE id = ?",
            (conversation_id,),
        )
        self._conn.commit()
        return True

    def update_context_stats(self, conv_id: str, compressed_rounds: int, saved_tokens: int) -> None:
        """持久化对话的上下文压缩统计（已压缩轮数 / 累计节省 token）

        删除对话时 conversations 行被删除，统计随之清空，满足「只有删除
        历史对话才清空上下文使用情况」的需求。
        """
        self._conn.execute(
            "UPDATE conversations SET compressed_rounds = ?, saved_tokens = ? WHERE id = ?",
            (compressed_rounds or 0, saved_tokens or 0, conv_id),
        )
        self._conn.commit()

    def get_context_stats(self, conv_id: str) -> dict:
        """读取对话的上下文压缩统计，无记录（或尚未压缩过）时返回默认值"""
        row = self._conn.execute(
            "SELECT compressed_rounds, saved_tokens FROM conversations WHERE id = ?",
            (conv_id,),
        ).fetchone()
        if not row:
            return {"compressed_rounds": 0, "saved_tokens": 0}
        return {
            "compressed_rounds": row["compressed_rounds"] or 0,
            "saved_tokens": row["saved_tokens"] or 0,
        }

    # ── 会话摘要（长期记忆）──

    def save_session_summary(
        self,
        conversation_id: str,
        summary: str,
        key_decisions: str = "",
        user_preferences: str = "",
        completed_tasks: str = "",
        unresolved_items: str = "",
        tech_stack: str = "",
    ) -> int:
        """保存对话会话摘要"""
        cur = self._conn.execute(
            """INSERT INTO session_summaries
               (conversation_id, summary, key_decisions, user_preferences,
                completed_tasks, unresolved_items, tech_stack)
               VALUES (?, ?, ?, ?, ?, ?, ?)""",
            (conversation_id, summary, key_decisions or None,
             user_preferences or None, completed_tasks or None,
             unresolved_items or None, tech_stack or None),
        )
        self._conn.commit()
        return cur.lastrowid

    def get_session_summaries(self, limit: int = 20) -> list[dict]:
        """获取最近 N 条会话摘要"""
        rows = self._conn.execute(
            "SELECT * FROM session_summaries ORDER BY created_at DESC LIMIT ?",
            (limit,),
        ).fetchall()
        return [dict(r) for r in rows]

    # ── 意图纠正反馈（P2-2 用户画像数据）──

    def add_intent_feedback(
        self,
        conversation_id: str,
        original_input: str,
        orig_complexity: str = "",
        orig_role: str = "",
        corrected_complexity: str = "",
        corrected_role: str = "",
        supplement: str = "",
    ) -> int:
        """记录一次意图纠正（用户判定系统意图分析有误并给出正确意图）

        作为用户画像数据沉淀，供后续意图分析反哺（见 record_intent_correction）。
        """
        cur = self._conn.execute(
            """INSERT INTO intent_feedback
               (conversation_id, original_input, orig_complexity, orig_role,
                corrected_complexity, corrected_role, supplement)
               VALUES (?, ?, ?, ?, ?, ?, ?)""",
            (conversation_id, original_input, orig_complexity or None,
             orig_role or None, corrected_complexity or None,
             corrected_role or None, supplement or None),
        )
        self._conn.commit()
        return cur.lastrowid

    def get_intent_feedback(self, limit: int = 50) -> list[dict]:
        """获取最近 N 条意图纠正反馈"""
        rows = self._conn.execute(
            "SELECT * FROM intent_feedback ORDER BY created_at DESC LIMIT ?",
            (limit,),
        ).fetchall()
        return [dict(r) for r in rows]

    # ── 记忆向量索引（语义检索）──

    def store_memory_embedding(
        self,
        content: str,
        memory_type: str = "lesson",
        conversation_id: str = "",
        embedding: bytes = b"",
        metadata: str = "",
        importance: float = 0.5,
    ) -> int:
        """存储一条带 Embedding 的记忆"""
        cur = self._conn.execute(
            """INSERT INTO memory_embeddings
               (conversation_id, memory_type, content, embedding, metadata, importance)
               VALUES (?, ?, ?, ?, ?, ?)""",
            (conversation_id or None, memory_type, content,
             embedding or None, metadata or None, importance),
        )
        self._conn.commit()
        return cur.lastrowid

    def load_all_memory_embeddings(self, memory_type: str = "") -> list[dict]:
        """加载所有记忆向量"""
        if memory_type:
            rows = self._conn.execute(
                "SELECT * FROM memory_embeddings WHERE memory_type = ? AND embedding IS NOT NULL",
                (memory_type,),
            ).fetchall()
        else:
            rows = self._conn.execute(
                "SELECT * FROM memory_embeddings WHERE embedding IS NOT NULL"
            ).fetchall()
        return [dict(r) for r in rows]

    def query_memories_by_importance(self, limit: int = 10) -> list[dict]:
        """按重要性查询记忆（用于 prompt 注入）"""
        rows = self._conn.execute(
            "SELECT content, memory_type, importance FROM memory_embeddings "
            "ORDER BY importance DESC, access_count DESC LIMIT ?",
            (limit,),
        ).fetchall()
        return [dict(r) for r in rows]

    def increment_memory_access(self, mem_id: int):
        """增加记忆访问次数"""
        self._conn.execute(
            "UPDATE memory_embeddings SET access_count = access_count + 1, "
            "last_accessed = CURRENT_TIMESTAMP WHERE id = ?",
            (mem_id,),
        )
        self._conn.commit()

    # ── 文件索引 ──

    def store_chunk(
        self,
        file_path: str,
        start_line: int,
        end_line: int,
        content: str,
        embedding: bytes,
        file_hash: str,
        title: Optional[str] = None,
        authors: Optional[str] = None,
        year: Optional[str] = None,
        doi: Optional[str] = None,
        page_start: Optional[int] = None,
        page_end: Optional[int] = None,
    ) -> None:
        """存储代码块（含向量与论文元数据）"""
        self._conn.execute(
            """INSERT INTO file_index
               (file_path, start_line, end_line, content, embedding, file_hash,
                title, authors, year, doi, page_start, page_end)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
            (file_path, start_line, end_line, content, embedding, file_hash,
             title, authors, year, doi, page_start, page_end),
        )
        self._conn.commit()

    def delete_file_chunks(self, file_path: str) -> None:
        """删除指定文件的所有索引块（用于重新索引前清理）"""
        self._conn.execute(
            "DELETE FROM file_index WHERE file_path = ?",
            (file_path,),
        )
        self._conn.commit()

    def get_file_hash(self, file_path: str) -> Optional[str]:
        """获取文件已索引的 hash（用于增量更新判断）"""
        row = self._conn.execute(
            "SELECT file_hash FROM file_index WHERE file_path = ? LIMIT 1",
            (file_path,),
        ).fetchone()
        return row["file_hash"] if row else None

    def load_all_embeddings(self) -> list[dict]:
        """加载所有代码块向量（供向量搜索）

        Returns:
            list of {"id", "file_path", "start_line", "end_line", "content", "embedding",
                     "title", "authors", "year", "doi", "page_start", "page_end"}
        """
        rows = self._conn.execute(
            """SELECT id, file_path, start_line, end_line, content, embedding,
                      title, authors, year, doi, page_start, page_end
               FROM file_index"""
        ).fetchall()
        return [dict(r) for r in rows]

    # ── Token 用量 ──

    def record_token_usage(
        self,
        prompt_tokens: int,
        completion_tokens: int,
        conversation_id: str = "",
        session_id: str = "",
        model: str = "",
    ) -> int:
        """记录一次 LLM 调用的 token 用量

        created_at 显式写入**本地时间**（而非 SQLite 默认的 CURRENT_TIMESTAMP/UTC），
        否则"今日统计"在非 UTC 时区会错位——例如 UTC+8 的早上 8 点前，
        当天的消耗会被算到昨天。
        """
        total = (prompt_tokens or 0) + (completion_tokens or 0)
        cur = self._conn.execute(
            """INSERT INTO token_usage
               (conversation_id, session_id, prompt_tokens, completion_tokens,
                total_tokens, model, created_at)
               VALUES (?, ?, ?, ?, ?, ?, ?)""",
            (conversation_id or None, session_id or None,
             prompt_tokens or 0, completion_tokens or 0, total, model or None,
             datetime.now().strftime("%Y-%m-%d %H:%M:%S")),
        )
        self._conn.commit()
        return cur.lastrowid

    def get_token_stats(self) -> dict:
        """获取 Token 用量统计（总量 + 今日）

        "今日"按**本地日期**统计（写入时 created_at 已存本地时间），
        不用 SQLite 的 date('now')——后者是 UTC，非 UTC 时区会错位。
        """
        # 总量
        row = self._conn.execute(
            "SELECT COALESCE(SUM(prompt_tokens),0) AS p, "
            "COALESCE(SUM(completion_tokens),0) AS c, "
            "COALESCE(SUM(total_tokens),0) AS t, "
            "COUNT(*) AS n FROM token_usage"
        ).fetchone()
        # 今日（按本地日期）
        today_str = datetime.now().strftime("%Y-%m-%d")
        today = self._conn.execute(
            "SELECT COALESCE(SUM(prompt_tokens),0) AS p, "
            "COALESCE(SUM(completion_tokens),0) AS c, "
            "COALESCE(SUM(total_tokens),0) AS t, "
            "COUNT(*) AS n FROM token_usage "
            "WHERE date(created_at) = ?",
            (today_str,),
        ).fetchone()
        return {
            "total_prompt": row["p"],
            "total_completion": row["c"],
            "total_tokens": row["t"],
            "total_calls": row["n"],
            "today_prompt": today["p"],
            "today_completion": today["c"],
            "today_tokens": today["t"],
            "today_calls": today["n"],
        }

    # ── 统计 ──

    def stats(self) -> dict[str, Any]:
        """获取记忆系统统计"""
        conv_count = self._conn.execute("SELECT COUNT(*) FROM conversations").fetchone()[0]
        msg_count = self._conn.execute("SELECT COUNT(*) FROM messages").fetchone()[0]
        tool_count = self._conn.execute(
            "SELECT COUNT(*) FROM messages WHERE tool_name IS NOT NULL AND tool_name != ''"
        ).fetchone()[0]
        summary_count = self._conn.execute("SELECT COUNT(*) FROM session_summaries").fetchone()[0]
        mem_emb_count = self._conn.execute("SELECT COUNT(*) FROM memory_embeddings").fetchone()[0]
        chunk_count = self._conn.execute("SELECT COUNT(*) FROM file_index").fetchone()[0]
        # 经验教训：从 memory_embeddings 表统计（lesson 类型），原 lessons 表已废弃
        lesson_count = self._conn.execute(
            "SELECT COUNT(*) FROM memory_embeddings WHERE memory_type = 'lesson'"
        ).fetchone()[0]
        return {
            "conversations": conv_count,
            "messages": msg_count,
            "tool_calls": tool_count,
            "session_summaries": summary_count,
            "memory_embeddings": mem_emb_count,
            "file_chunks": chunk_count,
            "lessons": lesson_count,
            "db_path": self.db_path,
        }


def get_store() -> MemoryStore:
    """获取 MemoryStore 单例"""
    return MemoryStore()


def reset_store():
    """重置 MemoryStore 单例（用于测试或切换数据库）"""
    with MemoryStore._lock:
        if MemoryStore._instance is not None:
            try:
                MemoryStore._instance._conn.close()
            except Exception:
                pass
        MemoryStore._instance = None
