"""
记忆提取对话后置钩子（v2.0）

AgentMiddleware.aafter_agent 在 supervisor 每轮对话结束后触发：
从消息历史提取最后一轮「用户输入 + 助手回复」，落入持久化提取队列
（extraction_queue），由后台 worker 异步消费（记忆保存 + 反思沉淀）。

设计要点：
- 钩子内只做毫秒级的 SQLite 落库，不做任何 LLM/网络调用，不阻塞回复
- 落库失败静默降级，绝不影响对话主流程
"""
from langchain.agents.middleware import AgentMiddleware
from langchain_core.messages import AIMessage, HumanMessage
from loguru import logger

from app.config import settings


def _message_text(msg) -> str:
    """取消息文本内容（兼容多段 content）"""
    content = getattr(msg, "content", "")
    if isinstance(content, list):
        content = "".join(
            seg.get("text", "") if isinstance(seg, dict) else str(seg) for seg in content
        )
    return (content or "").strip()


class MemoryExtractionMiddleware(AgentMiddleware):
    """对话结束后把本轮对话入队记忆提取（持久化队列，失败重试）"""

    async def aafter_agent(self, state, runtime):
        if not settings.MEMORY_ENABLED:
            return None

        messages = state.get("messages", [])
        # 从尾部找最后一条 AI 文本回复与最后一条用户消息
        agent_response = ""
        user_input = ""
        for msg in reversed(messages):
            if not agent_response and isinstance(msg, AIMessage):
                agent_response = _message_text(msg)
            elif not user_input and isinstance(msg, HumanMessage):
                user_input = _message_text(msg)
            if agent_response and user_input:
                break

        if not user_input:
            return None

        # 延迟导入避免循环依赖
        from app.services.extraction_queue import enqueue

        user_id = state.get("user_id", settings.DEFAULT_VEHICLE_USER_ID)
        session_id = state.get("session_id", "")
        task_id = enqueue(user_id, session_id, user_input, agent_response)
        if task_id:
            logger.debug(f"[记忆钩子] 本轮对话已入提取队列 task_id={task_id}")
        return None
