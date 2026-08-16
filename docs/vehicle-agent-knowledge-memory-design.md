# AutoMind 知识库与跨会话记忆设计文档

> 版本: v2.0 | 日期: 2026-08-16 | 状态: Phase 1/2 已实施（见 §6），Phase 3 评估集待建

## 1. v1.0 现状与演进动机

### 1.1 v1.0 已实现

- **知识库**：RAGFlow 混合检索；关键词门控 `should_search_kb()` 决定是否预注入 Supervisor 提示词；同时提供 `knowledge_agent` 工具
- **跨会话记忆**：RAGFlow Memory API（`add_message` / `recall`）
- **本地记忆**：SQLite 档案/提醒 + ChromaDB 偏好

### 1.2 暴露的问题（演进动机）

| 问题 | 影响 |
|------|------|
| 关键词硬门控（`RAGFLOW_KB_KEYWORDS` 手工维护） | 漏检与误检并存，不可扩展 |
| 预注入 + 工具双路径 | 职责不清、重复检索、延迟翻倍 |
| `_build_prompt` 每轮同步检索 | 延迟税，车机语音场景敏感 |
| 知识 chunks 进 system prompt | prompt 膨胀，噪声诱发幻觉 |
| `asyncio.create_task` fire-and-forget | 进程重启丢任务，无重试 |
| 权重/阈值/半衰期等魔法数字 | 无评估集支撑调参 |

### 1.3 业界主流共识（2025–2026）

1. **Agentic RAG**：知识检索作为 agent 工具，由 LLM 自主决定何时检索，取代关键词/管道硬编码
2. **记忆分层注入**：always-on 只注入低成本结构化信息（画像/偏好/提醒），非结构化记忆按需召回
3. **记忆服务化**：用成熟记忆框架（Mem0 / LangMem / Zep·Graphiti / Letta）或平台自带记忆（RAGFlow Memory），不自研双存储
4. **评估驱动**：用小评估集调优检索与提取质量

---

## 2. 目标架构

```
用户消息
   │
   ▼
Supervisor (create_agent)
   │  always-on 注入（低成本、结构化、≤500 tokens）：
   │    • 用户画像（SQLite）  • 核心偏好（top 几条）  • 待办提醒（SQLite）
   │
   │  按需调用（LLM 自主决策，agentic RAG）：
   ├── knowledge_agent 工具 ──→ RAGFlow retrieve（知识库）
   ├── recall_memory 工具   ──→ MemoryService.recall（跨会话记忆）
   └── 其他子Agent（nav / media / veh / weather / reminder）
   │
   ▼
对话后置钩子（持久队列）
   └── MemoryService.remember() 异步提取写入，失败重试
```

### 2.1 核心原则

1. **去掉关键词门控**：搜不搜知识库、召不召回记忆，由 Supervisor 自主决策；工具描述写清覆盖范围与触发示例
2. **always-on 注入预算化**：结构化上下文总量 ≤ 500 tokens；非结构化 chunks 默认不进 system prompt
3. **记忆接口化**：`MemoryService` 抽象接口，RAGFlow / Mem0（或 LangMem）双实现，配置切换
4. **持久化提取**：提取任务先落表/入队再消费，失败重试，进程重启不丢
5. **结构化来源标注**：检索结果以结构化 citation（source/score）返回，前端按字段渲染，逐步淘汰 `[来源: xxx]` 字符串契约（过渡期兼容）

### 2.2 工具描述（agentic RAG 效果关键）

```
knowledge_agent: 查询车辆知识库（车主手册、保养记录、保险、胎压标准、
  故障处理等文档化知识）。当问题涉及事实性/文档性内容时调用。
recall_memory: 回忆用户的跨会话记忆（偏好、过往行程、曾提到的计划等）。
  当需要个性化信息时调用。
```

---

## 3. 记忆方案选型

### 3.1 主流选项对比

| 方案 | 定位 | 部署成本 | LangGraph 亲和 | 时间感知 | 生态 |
|------|------|---------|---------------|---------|------|
| **Mem0** | 专用记忆层，流行度最高 | 低（pip 即用，复用现有 Qdrant/Chroma） | 中（中性库） | 弱 | 很活跃 |
| **LangMem** | LangChain 官方记忆库 | 低（库，配 LangGraph Store） | **最原生** | 中 | 活跃 |
| **Zep / Graphiti** | 时序知识图谱记忆 | 中（Graphiti 需图数据库） | 中 | **最强** | 活跃 |
| **Letta (MemGPT)** | 分层记忆 agent 框架 | 高（需接管 agent 运行时） | 低 | 中 | 活跃但不适合作纯记忆层 |
| **RAGFlow Memory** | 平台附带记忆 | **零增量（已部署）** | 中（REST/SDK） | 强（valid_at/invalid_at） | 小于前三者 |

### 3.2 选型结论

- **本项目首选继续用 RAGFlow Memory**：RAGFlow 已部署且承担知识库，记忆能力零增量成本；数据全部本地；中文混合检索开箱即用；四类型记忆 + 时间有效性已覆盖设计需求
- **Mem0 作备选**：API 最简单、依赖最少，适合"只要记忆层"的场景
- **LangMem 作 LangGraph 原生选项**：未来若需与 LangGraph Store 深度整合（memory 作为图状态一部分）再切换
- **关键保障**：`MemoryService` 接口隔离 + 配置切换，业务代码不绑定任一实现

### 3.3 现成记忆服务怎么用

**Mem0（自托管库模式，复用现有 Qdrant）**：

```python
# pip install mem0ai
from mem0 import Memory

memory = Memory.from_config({
    "llm": {"provider": "openai", "config": {
        "api_key": LLM_API_KEY, "openai_base_url": LLM_API_BASE, "model": LLM_MODEL}},
    "embedder": {"provider": "openai", "config": {
        "api_key": EMBEDDING_API_KEY, "openai_base_url": EMBEDDING_API_URL, "model": EMBEDDING_MODEL}},
    "vector_store": {"provider": "qdrant", "config": {
        "host": "192.168.31.101", "port": 6333}},
})

memory.add("我喜欢听周杰伦", user_id="demo_user_001")      # 自动提取/去重/更新
hits = memory.search("我喜欢什么音乐", user_id="demo_user_001")
```

**LangMem（LangGraph 原生）**：

```python
# pip install langmem
from langgraph.store.memory import InMemoryStore   # 生产可换 Postgres Store
from langmem import create_memory_store_manager, create_search_memory_tool

store = InMemoryStore(index={"embed": embed_fn, "dims": 1024})
manager = create_memory_store_manager(
    "openai:deepseek-v4-flash", store=store, namespace=("users", "{user_id}"))
# 对话后置节点调用 manager 自动整理记忆；
# 或把 create_search_memory_tool(store) 注册为 agent 工具按需召回
```

### 3.4 RAGFlow 怎么用（现状保留并演进）

```python
# 知识库检索（agentic RAG：由 knowledge_agent 工具调用，不再预注入）
result = knowledge_service.search(query)                      # 内部走 RAGFlow retrieve 混合检索

# 跨会话记忆
memory_service.add_message(user_input, assistant_response)    # 对话后置异步提取写入
hits = memory_service.recall(query, top_n=3)                  # 由 recall_memory 工具调用
```

环境变量：`RAGFLOW_BASE_URL=http://<服务器IP>:9380`、`RAGFLOW_API_KEY`、`RAGFLOW_LLM_ID` / `RAGFLOW_EMBD_ID`（在 RAGFlow 控制台 System Model Settings 配置）。无 Key 时自动降级本地 ChromaDB（保留 v1.0 降级路径）。

---

## 4. 工程加固

1. **持久化提取队列**：启用 `memory_extraction_tasks` 表——先落任务再消费，失败重试，定时扫 pending
2. **评估集**：30–50 条真实 query，标注"应搜知识库/应召回记忆/期望来源"，每次改 prompt 或权重跑离线评估
3. **多用户加固**：生产环境移除 `DEFAULT_VEHICLE_USER_ID` 兜底，强制从请求头/认证取 user_id
4. **用户纠正闭环**：用户否定某记忆（"不是这个"）时触发 MemoryService 更新/删除
5. **上下文预算**：always-on ≤ 500 tokens；工具召回 top_k ≤ 3 并附相似度阈值

---

## 5. 本地 Windows 开发调试（依赖在 Linux 服务器上）

### 5.1 结论

**可以，且这就是标准做法**：代码在本地跑，远程依赖地址指向 Linux 服务器局域网 IP。

先破除"依赖很多"的错觉——**vehicle-backend 真正的外部依赖只有三个**：

| 依赖 | 位置 | 说明 |
|------|------|------|
| LLM API | 云端 | 不变 |
| RAGFlow | 服务器 :9380 | 改地址即可 |
| Langfuse | 服务器 :3000 | 可选，改地址即可 |

SQLite / Chroma 是**本地文件**；**Redis / Qdrant / ClickHouse / MinIO 都不被 vehicle-backend 使用**（它们服务 ai-server 和 Langfuse）。ai-server 本地开发则只需把 `QDRANT_HOST` 指向服务器。

### 5.2 本地 .env 关键项（vehicle-agent/backend/.env）

```ini
LLM_API_BASE=https://...                              # 云端，不变
RAGFLOW_BASE_URL=http://192.168.31.101:9380           # 指向服务器
RAGFLOW_API_KEY=...
LANGFUSE_BASE_URL=http://192.168.31.101:3000          # 可选
# SQLite/Chroma 用本地 data/ 目录，无需改动
```

### 5.3 注意事项

- 本地与服务器各用各的 `data/`（memory.db / chroma），**不要共享文件级存储**，避免互相覆盖
- RAGFlow 知识库默认与服务器实例共享同一批 datasets；建议本地调试建 `dev_` 前缀数据集，避免污染生产数据
- Docker 映射端口默认绑 0.0.0.0，同局域网可直连；若服务器开了 ufw，需放行局域网段
- 不在同一局域网时走 SSH 隧道：`ssh -L 9380:127.0.0.1:9380 -L 3000:127.0.0.1:3000 user@服务器`，.env 改填 `127.0.0.1`
- **数据迁移**：服务器容器挂 `vehicle-data:/app/data` 卷，首次启动自动创建空库，**无需迁移**；仅当要把本地积累的记忆（memory.db/chroma）带到服务器时，停容器后将本地 `data/` 解压进卷再启动

---

## 6. 实施阶段

| 阶段 | 内容 | 工时 | 状态 |
|------|------|------|------|
| Phase 1 | 去关键词门控；知识/记忆改纯工具调用；always-on 只留结构化信息 | 0.5d | ✅ 已实施 |
| Phase 2 | MemoryService 接口化 + 持久化提取队列 + 结构化来源标注 | 1d | ✅ 已实施 |
| Phase 3 | 评估集 + 参数调优 | 0.5d | 待建 |
| Phase 4（可选） | Mem0 / LangMem 备选实现切换验证 | 1d | 待建（工厂已预留 mem0 分支） |

### 6.1 Phase 1/2 落地文件清单

| 变更 | 文件 |
|------|------|
| 去关键词门控（删 `should_search_kb` / `RAGFLOW_KB_KEYWORDS`），新增 `search_structured` | `ragflow/knowledge_service.py`、`config.py` |
| 去预注入：prompt 删 knowledge_context/shared_memory 段，只留结构化档案/偏好/提醒 | `graph/supervisor.py` |
| 新增 `recall_memory` 直接工具（按需召回） | `agents/memory_tools.py`、`graph/routing.py` |
| MemoryService 抽象接口 + `MEMORY_PROVIDER` 工厂切换 | `memory/base.py`、`ragflow/memory_service.py`、`memory/manager.py` |
| 持久化提取队列（SQLite `memory_extraction_tasks` 表 + 后台 worker，失败重试 3 次） | `services/extraction_queue.py` |
| 对话后置钩子 `aafter_agent` 落库入队 | `graph/memory_middleware.py` |
| `/search` 接口返回结构化 citations；修 `/status` 缺导入 | `routers/knowledge.py` |
| worker 启停接入 lifespan；agent-info 增加 direct_tools | `main.py` |

---

## 7. 附录：v1.0 文件清单（留存参考）

新增：`backend/app/ragflow/{client,knowledge_service,memory_service,init_datasets}.py`、`agents/knowledge_agent.py`、`routers/{session,knowledge}.py`、前端 `CitationBadge/SessionPanel/KnowledgeImport` 组件。
修改：`config.py`、`main.py`、`graph/{state,supervisor,routing,subagent_tools}.py`、`memory/manager.py`、`frontend/src/App.tsx`、`deploy/.env*`、`deploy/nginx/nginx.conf`。
