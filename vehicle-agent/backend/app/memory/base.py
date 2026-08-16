"""
跨会话记忆服务抽象接口（v2.0 接口化）

MemoryService 接口隔离具体实现，业务代码不绑定任一记忆后端：
- ragflow（默认）：RAGFlow Memory API，零增量部署成本
- mem0（预留）：Phase 4 备选实现，pip 即用、可复用现有 Qdrant

通过 settings.MEMORY_PROVIDER 配置切换，get_memory_service() 返回全局单例。
"""
from abc import ABC, abstractmethod

from loguru import logger

from app.config import settings


class BaseMemoryService(ABC):
    """跨会话记忆服务接口"""

    @abstractmethod
    def init(self) -> None:
        """初始化记忆服务（应用启动时调用）"""

    @abstractmethod
    def save_conversation(
        self,
        session_id: str,
        user_input: str,
        agent_response: str,
        user_id: str = "",
    ) -> None:
        """保存一轮对话到记忆后端（由提取队列异步调用，不阻塞对话）"""

    @abstractmethod
    def recall(self, query: str, top_n: int = 3) -> list[str]:
        """按查询召回相关记忆，返回记忆摘要文本列表"""

    @abstractmethod
    def get_recent(self, limit: int = 10) -> list[str]:
        """获取最近的记忆消息"""

    @property
    @abstractmethod
    def available(self) -> bool:
        """记忆服务是否可用"""


_memory_service_instance: BaseMemoryService | None = None


def get_memory_service() -> BaseMemoryService:
    """按 MEMORY_PROVIDER 返回记忆服务全局单例

    Returns:
        BaseMemoryService 实现实例

    Raises:
        ValueError: 未知或未实现的 provider
    """
    global _memory_service_instance
    if _memory_service_instance is not None:
        return _memory_service_instance

    provider = settings.MEMORY_PROVIDER.strip().lower()
    if provider == "ragflow":
        from app.ragflow.memory_service import memory_service

        _memory_service_instance = memory_service
    elif provider == "mem0":
        raise ValueError(
            "MEMORY_PROVIDER=mem0 尚未实现（Phase 4 备选），"
            "当前请使用 ragflow 或实现 Mem0MemoryService 后在此注册"
        )
    else:
        raise ValueError(f"未知的 MEMORY_PROVIDER: {provider!r}（可选: ragflow）")

    logger.info(f"记忆服务已选择 provider={provider}")
    return _memory_service_instance
