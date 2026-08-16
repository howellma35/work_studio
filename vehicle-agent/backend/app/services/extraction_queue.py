"""
记忆提取持久化队列（v2.0 工程加固）

取代 asyncio.create_task fire-and-forget 模式：
- 对话后置钩子（MemoryExtractionMiddleware）先把提取任务落表（pending）
- 后台 worker 轮询消费：保存对话到记忆后端 + 反思沉淀结构化记忆
- 失败自动重试（最多 MAX_RETRIES 次），超限标记 failed
- 进程重启不丢任务：启动时继续消费遗留 pending 任务
"""
import asyncio
import sqlite3
import time
from pathlib import Path

from loguru import logger

from app.config import settings

MAX_RETRIES = 3
POLL_INTERVAL = 5.0  # 秒

_db_path: str = str(settings.SQLITE_DB_PATH).replace("memory.db", "extraction_tasks.db")


def _connect() -> sqlite3.Connection:
    Path(_db_path).parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(_db_path)
    conn.row_factory = sqlite3.Row
    return conn


def _init_table() -> None:
    with _connect() as conn:
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS memory_extraction_tasks (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                user_id TEXT NOT NULL,
                session_id TEXT NOT NULL DEFAULT '',
                user_input TEXT NOT NULL,
                agent_response TEXT NOT NULL DEFAULT '',
                status TEXT NOT NULL DEFAULT 'pending',
                retries INTEGER NOT NULL DEFAULT 0,
                error TEXT,
                created_at REAL NOT NULL,
                updated_at REAL NOT NULL
            )
            """
        )
        conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_extraction_status ON memory_extraction_tasks(status)"
        )


def enqueue(user_id: str, session_id: str, user_input: str, agent_response: str = "") -> int | None:
    """落库一条提取任务（同步，毫秒级，可在对话后置钩子中直接调用）

    Returns:
        任务 ID；落库失败返回 None（不影响对话）
    """
    if not user_input or not user_input.strip():
        return None
    try:
        now = time.time()
        with _connect() as conn:
            cur = conn.execute(
                """
                INSERT INTO memory_extraction_tasks
                    (user_id, session_id, user_input, agent_response, created_at, updated_at)
                VALUES (?, ?, ?, ?, ?, ?)
                """,
                (user_id, session_id, user_input[:2000], agent_response[:2000], now, now),
            )
            task_id = cur.lastrowid
        logger.debug(f"[提取队列] 任务已入队 id={task_id} user={user_id}")
        return task_id
    except Exception as e:
        logger.warning(f"[提取队列] 任务落库失败（不影响对话）: {e}")
        return None


async def _process_task(task: sqlite3.Row) -> None:
    """消费单条任务：记忆后端保存 + 反思沉淀（均为可降级操作）"""
    from app.memory.base import get_memory_service
    from app.memory.long_term import long_term_memory
    from app.services.memory_reflection import memory_reflection

    # 1. 原始对话写入跨会话记忆后端（RAGFlow Memory）
    memory_service = get_memory_service()
    if memory_service.available:
        # ragflow_client 为同步 SDK，放到线程避免阻塞事件循环
        await asyncio.to_thread(
            memory_service.save_conversation,
            task["session_id"],
            task["user_input"],
            task["agent_response"],
            task["user_id"],
        )

    # 2. 反思沉淀：提取偏好/档案/提醒到本地结构化记忆
    # 反思是增强型操作，失败只记日志、不触发任务重试——
    # 否则重试会重跑步骤 1 导致同一条对话被重复写入记忆后端
    summary = f"[human] {task['user_input']}\n[ai] {task['agent_response']}"
    try:
        profile = long_term_memory.get_profile(task["user_id"])
        await memory_reflection.reflect_and_settle(task["user_id"], summary, profile)
    except Exception as e:
        logger.warning(f"[提取队列] 反思沉淀失败（不影响记忆保存）: {e}")


def _mark(task_id: int, status: str, retries: int | None = None, error: str = "") -> None:
    with _connect() as conn:
        if retries is None:
            conn.execute(
                "UPDATE memory_extraction_tasks SET status=?, updated_at=? WHERE id=?",
                (status, time.time(), task_id),
            )
        else:
            conn.execute(
                "UPDATE memory_extraction_tasks SET status=?, retries=?, error=?, updated_at=? WHERE id=?",
                (status, retries, error, time.time(), task_id),
            )


class ExtractionQueueWorker:
    """后台提取任务消费 worker（应用 lifespan 中 start/stop）"""

    def __init__(self) -> None:
        self._task: asyncio.Task | None = None
        self._stopping = False

    async def start(self) -> None:
        _init_table()
        self._stopping = False
        self._task = asyncio.create_task(self._run(), name="memory-extraction-worker")
        logger.info(f"[提取队列] worker 已启动 db={_db_path} poll={POLL_INTERVAL}s")

    async def stop(self) -> None:
        self._stopping = True
        if self._task:
            self._task.cancel()
            try:
                await self._task
            except asyncio.CancelledError:
                pass
        logger.info("[提取队列] worker 已停止")

    async def _run(self) -> None:
        while not self._stopping:
            try:
                await self._consume_batch()
            except asyncio.CancelledError:
                raise
            except Exception as e:
                logger.warning(f"[提取队列] 消费循环异常（继续运行）: {e}")
            await asyncio.sleep(POLL_INTERVAL)

    async def _consume_batch(self) -> None:
        # 取一批 pending 任务（含重启前遗留的）
        rows = await asyncio.to_thread(self._fetch_pending)
        for row in rows:
            if self._stopping:
                return
            try:
                await _process_task(row)
                await asyncio.to_thread(_mark, row["id"], "done")
                logger.debug(f"[提取队列] 任务完成 id={row['id']}")
            except asyncio.CancelledError:
                raise
            except Exception as e:
                retries = row["retries"] + 1
                if retries >= MAX_RETRIES:
                    await asyncio.to_thread(_mark, row["id"], "failed", retries, str(e))
                    logger.warning(f"[提取队列] 任务放弃 id={row['id']} retries={retries}: {e}")
                else:
                    await asyncio.to_thread(_mark, row["id"], "pending", retries, str(e))
                    logger.warning(f"[提取队列] 任务失败待重试 id={row['id']} retries={retries}: {e}")

    @staticmethod
    def _fetch_pending(limit: int = 10) -> list[sqlite3.Row]:
        with _connect() as conn:
            cur = conn.execute(
                "SELECT * FROM memory_extraction_tasks WHERE status='pending' "
                "ORDER BY id ASC LIMIT ?",
                (limit,),
            )
            return cur.fetchall()


# 全局单例
extraction_worker = ExtractionQueueWorker()
