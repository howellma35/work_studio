"""
跨会话记忆召回工具（v2.0 agentic RAG）

v1.0 的跨会话记忆是每轮预注入 system prompt；v2.0 改为按需召回：
由 Supervisor 判断需要个性化信息时自主调用 recall_memory 工具。
"""
from langchain_core.tools import tool
from loguru import logger

from app.config import settings


@tool
def recall_memory(query: str) -> str:
    """回忆用户的跨会话记忆（偏好、过往行程、曾提到的计划、个人情况）。

    只要用户问的是**关于他自己过去的事**，都应该先调用本工具，例如：
    - "我今天/昨天吃了什么"、"我上次去哪来着"、"我之前说过什么"
    - "我喜欢吃什么/听什么"、"我的偏好是什么"
    - 需要用户习惯/偏好来个性化回答时（常去的地点、口味偏好）
    操作性指令（导航/音乐/空调）一般不需要调用本工具。

    Args:
        query: 想要回忆的内容描述（如"用户常去的地点"、"上次导航的目的地"）

    Returns:
        召回的记忆摘要列表文本；无相关记忆时返回提示
    """
    from app.memory.base import get_memory_service

    memory_service = get_memory_service()
    if not memory_service.available:
        return "跨会话记忆服务暂不可用，请用当前对话信息回答。"

    memories = memory_service.recall(query, top_n=settings.MEMORY_RECALL_TOP_N)
    if not memories:
        return f"未召回与「{query}」相关的历史记忆。"

    logger.info(f"[记忆召回] query={query[:50]} 命中 {len(memories)} 条")
    lines = ["召回的用户历史记忆："]
    lines.extend(f"{i}. {m}" for i, m in enumerate(memories, 1))
    return "\n".join(lines)
