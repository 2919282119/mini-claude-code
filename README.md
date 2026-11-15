# miniCC — 仿 Claude Code 的终端 Coding Agent

一个纯 Python 从零实现的 AI 编程助手（CLI）：用户以自然语言下达编程任务，Agent 通过 **ReAct 循环**（Reason → Act → Observe）自主读代码、改代码、跑命令、查资料，并在写文件、执行命令等敏感操作前请求授权。

- 纯 Python 实现，无 Web 框架，核心代码约 3700 行（61 个源文件，不含测试）
- LLM 走 OpenAI 兼容接口，内置多模型映射（`llm/model.py`），`/model` 运行时切换
- 可安装 CLI：`pip install -e .` 后任意目录执行 `miniCC`
- 分层解耦：`agent/`（智能体）、`tools/`（工具）、`infra/`（横切设施）、`commands/`、`llm/`、`rag/`、`cli/`

## 核心功能

| 能力 | 说明 |
| --- | --- |
| ReAct Agent 循环 | 「组装上下文 → 调用 LLM → 执行工具并回填 → 再调用」，直到给出最终答复；单轮最多 30 轮；工具参数/执行错误不中断进程，作为工具结果回填给模型自纠 |
| 工具系统 | 16 个工具：`read_file` `write_file` `edit_file` `grep` `glob` `bash` `list_dir` `search_web` `load_skill` `run_subagent` `rag_search` `save_memory` `todo_write` `run_task` `task_output` `task_kill`；声明式定义（`Tool`），OpenAI function-calling schema 自动生成 |
| 中断（Ctrl+C） | 已拿到的工具结果保留，未执行的 `tool_call` 补「未运行」回复，**保证转录合法**（缺配对回复会被 API 拒绝）；阻塞请求放 worker 线程发，中断 0.2 秒内生效；回到提示符、照常落盘，`/resume` 可继续 |
| 后台任务队列 | 耗时命令（下载/构建/测试）交给 `run_task`，单 worker 串行执行、立即返回 task_id；**提交成功后强制结束本轮**，把交互权还给用户；完成时终端提示 + 轮边界注入 `<task_notice>`；`task_output` 增量读输出，`task_kill` 杀进程树 |
| 子 Agent 并行 | `run_subagent` 并行执行自包含任务（上限 4），各自独立上下文、看不到主对话；子注册表剔除嵌套/记忆/任务清单/后台任务等工具；权限在派生时确认一次 |
| MCP 工具接入 | 官方 mcp SDK（2.x），支持 Streamable HTTP 与 stdio；配置在 `~/.miniCC/mcp.json`，`/mcp` 增删查；远端工具包装成普通 `Tool`，对 agent 透明 |
| 权限检查 | READ / WRITE / EXECUTE 分级；写/执行交互确认（y / n / a，支持全角输入，可「记住并允许」） |
| 会话与上下文 | `AgentState` 每轮落盘 `~/.miniCC/sessions/`，`/resume` 跨进程恢复；从 `usage.prompt_tokens` 读真实用量，`/context` 查看，`/compact` 用 LLM 摘要压缩（保留最近 10 条），用量 ≥80% 自动压缩 |
| 多模型映射 | `llm/model.py` 声明「模型名 + Key/BaseURL 环境变量 + 上下文窗口」，`/model` 切换（随会话持久化）；新增模型 = 加一条配置 + `.env` 补变量 |
| 斜杠命令 | `/help` `/clear` `/rename` `/resume` `/context` `/compact` `/btw` `/memory` `/model` `/skills` `/mcp`；另有 `!` 前缀直通 Shell |
| 长期记忆 | `~/.miniCC/memory.json`，每轮动态拼进 system prompt；LLM 可调 `save_memory` 自动记录（静默写入、内容去重、对子 Agent 不可见） |
| 任务清单 | `todo_write` 维护可见计划（pending / in_progress / completed），终端渲染进度；连续 3 轮未更新时注入提醒 |
| 项目指令 CC.md | 全局 `~/.miniCC/CC.md` + 项目 `./CC.md`，每次请求动态追加到系统提示（相当于 Claude Code 的 CLAUDE.md） |
| Skills | 遵循 Claude Code 的 `SKILL.md` 规范；**渐进式披露**——只有技能名 + 一句话描述随 `load_skill` 工具暴露，正文按需加载 |
| RAG 知识库（可选） | `rag_search(kb, query)`：FAISS 稠密 + BM25 稀疏混合召回（≤40 条）→ cross-encoder 精排取 8 条；一个 PDF 一个库；全链路懒加载，依赖未安装不影响启动 |

## 系统设计

### 消息与调用流程

```
main.py (REPL)
   │  用户输入
   ▼
handle_command ── /命令 或 !命令 命中? ──yes──> 直接处理（不进入对话）
   │ no
   ▼
追加 user 消息到 state.messages
   ▼
agent_loop(state, registry, context_manager, memory_manager)
   │ 循环（上限 30 轮）：
   │   请求 = system_prompt(+CC.md + 长期记忆) + 历史消息
   │   call_llm(model_config, messages, tools=registry.schemas())
   │   context_manager.update(response) → 用量 ≥80% 自动 compact
   │   ↓ message.tool_calls?
   │   是 → 权限检查 → 执行 → 结果以 role="tool" 回填，进入下一轮
   │        （run_task 提交成功则立即结束本轮）
   │   否 → 返回最终答复
   ▼
打印答复 → SessionManager.save(state) 落盘
```

### 模块划分

| 模块 | 职责 |
| --- | --- |
| `tools/` | `Tool` 声明式定义 + `tool_registry` 注册表 + `permission` 权限检查；`local/`（builtin / usual）与 `mcp/` 都包装成 `Tool` 注册进同一注册表——新增工具 = 一个声明，无需改主循环 |
| `agent/` | `agent.py` 主循环（上限 30 轮，`verbose` / `permission_mode` 供子 Agent 复用）；`session.py` 会话状态与持久化；`context.py` 用量跟踪与压缩；`memory.py` 长期记忆；`skill.py` 技能发现；`system_prompt.py` 行为准则 + CC.md 加载 |
| `infra/` | 横切技术设施（不依赖业务模块）：`interrupt.py` 中断标志 + `run_interruptibly`；`task_queue.py` 后台任务队列与完成通知 |
| `commands/` | `handle_command.py` 只做分流；`slash/` 一个命令一个模块，统一 `run(parts, state, session_manager, context_manager, memory_manager)` 签名，if-chain 分发 |
| `llm/` | 模型映射表 + OpenAI 兼容调用封装 |
| `rag/` | 库清单/索引构建/embedding 单例（本地优先加载）/两段式检索器（可选依赖） |
| `cli/` | 启动 Banner |

### 设计要点

- **system prompt 不入 `messages`**，请求时动态拼接——压缩只操作 `state.messages`，不会把系统提示一起压掉
- **压缩 = LLM 摘要 + 保留窗口**：旧消息按固定要点提炼为摘要，与最近 10 条重组
- **`state.messages` 引用保持稳定**（`clear + extend` 原地更新）：该列表被 REPL、循环、命令层共享，重绑定会导致「输入加不进去」的分叉 bug
- **声明式工具**：描述 + JSON 参数约束 + 权限级一份定义，schema 自动生成
- **代码检索用 grep，向量检索只服务文档知识库**：RAG 的 description 与领域无关，具体主题由每个库的 manifest 描述承担
- **`edit_file` 定点替换**：匹配串出现多次时拒绝执行，找不到时回填错误让模型自纠
- **子 Agent 复用同一 `agent_loop` + 两个开关**（`verbose=False` / `permission_mode="auto"`），隔离靠各自新建 `AgentState`；禁嵌套由 `create_subagent_registry` 过滤保证；并发上限 4（受账号侧并发额度限制）
- **RAG 两段式**：稠密 + BM25 各取 20 条 → RRF 融合（权重相等，没有评测集时调权重就是猜）→ `bge-reranker-v2-m3` 精排取 8 条；截断放最后一步，给模型的上下文量恒定、变量可控；reranker 用 fp16（36 条候选 1.0s vs fp32 3.7s）；模型加载本地缓存优先，避免 HuggingFace 每个文件发 HEAD 造成的重试白等
- **Ctrl+C**：Windows 上 socket 阻塞读不会被中断打断，所以 LLM / Tavily / 压缩等主线程阻塞调用统一下沉 worker 线程（`run_interruptibly`）；且 Ctrl+C 只在有控制台的终端里才是信号（PyCharm Run 窗口、mintty 无效）
- **后台任务**：实测模型拿到 task_id 后会在同一轮里反复轮询进度（耗满 30 轮、用户无法交互），因此 `run_task` 提交成功即强制结束本轮；完成通知由主线程在轮边界注入，只有主 Agent 消费

## 目录结构

```
miniCC/
├── main.py                  # 应用入口：REPL、组件装配
├── pyproject.toml           # 打包配置（entry point: miniCC = main:main）
├── agent/
│   ├── agent.py             # ReAct 主循环（MAX_LOOP_CNT=30）
│   ├── session.py           # AgentState + SessionManager（~/.miniCC/sessions/）
│   ├── context.py           # ContextManager：用量统计 / compact / auto_compact(≥80%)
│   ├── memory.py            # MemoryManager（~/.miniCC/memory.json）
│   ├── skill.py             # SkillManager：技能发现 + 内置技能安装
│   └── system_prompt.py     # 行为准则 + CC.md 加载
├── infra/
│   ├── interrupt.py         # Ctrl+C 中断标志 + run_interruptibly
│   └── task_queue.py        # 后台任务队列（单 worker 串行 + 完成通知）
├── commands/
│   ├── handle_command.py    # 分流：! → Shell，/ → 斜杠命令，其余走对话
│   ├── shell_command.py     # ! 前缀 Shell 直通
│   └── slash/               # 一命令一模块（help/clear/rename/resume/compact/btw/memory/model/context/skills/mcp）
├── llm/
│   ├── model.py             # 模型映射表（Key/BaseURL 环境变量 + 上下文窗口）
│   └── call_llm.py          # OpenAI 兼容调用
├── cli/banner.py            # 启动 Banner
├── rag/                     # 知识库检索（可选，见 pyproject 的 [rag] extra）
│   ├── knowledge_base.py    #   库清单 + 路径解析 + 库名归一化
│   ├── embeddings.py        #   共享 embedding 单例 + 本地优先加载
│   ├── build_index.py       #   PDF → 切分 → embedding → FAISS
│   └── retriever.py         #   混合召回（≤40）→ cross-encoder 精排 → 8 条
├── static/
│   ├── rag_files/           # knowledge_bases.json（入库）+ PDF（gitignore）
│   └── skills/              # 内置技能（首次启动复制到 ~/.miniCC/skills/）
├── tools/
│   ├── Tool.py              # 声明式工具基类（自动生成 schema）
│   ├── tool_registry.py     # 注册表
│   ├── permission.py        # READ/WRITE/EXECUTE 分级 + 记住授权
│   ├── setup.py             # 工具装配（本地 + MCP + 子 Agent）
│   ├── local/
│   │   ├── builtin/         #   bash / grep / glob / ls / read / write / edit
│   │   └── usual/           #   search_web / load_skill / run_subagent / search_rag / save_memory / todo_write / task_tools
│   └── mcp/                 #   config / client（async SDK 桥接） / manager
└── tests/                   # unittest 套件 125 个用例：中断、权限、子 Agent、RAG、MCP、工具、记忆、任务队列
```

## 快速开始

```bash
# 1. 安装依赖（mcp 必须是 2.x，代码使用其顶层 Client API）
pip install openai python-dotenv tavily-python pyyaml "mcp>=2,<3"

# 2. 复制 .env.example 为 .env，填入所用模型的 Key/BaseURL（DEEPSEEK_* 或 KIMI_*）与 TAVILY_API_KEY

# 3. 运行：项目内直接跑，或安装为全局命令
python main.py
pip install -e . && miniCC
```

- **RAG（可选）**：`pip install -e ".[rag]"`。PDF 放 `static/rag_files/` 并在 `knowledge_bases.json` 登记（一个 PDF 一个库，键名是给模型的库名，建议短、ASCII）；库列表启动时读取，新增库需重启。索引按库懒建（约 2~3 分钟/库），也可 `python -m rag.build_index` 预建；首次检索会下载精排模型（2.14 GB，约 140 秒）。未装 RAG 依赖时 miniCC 照常启动
- **存储位置**：会话 `~/.miniCC/sessions/`、记忆 `~/.miniCC/memory.json`、技能 `~/.miniCC/skills/<name>/SKILL.md`、MCP 配置 `~/.miniCC/mcp.json`、MCP 日志 `~/.miniCC/logs/`、RAG 索引 `rag/rag_index/`（gitignore）
- **MCP 工具**：`/mcp add <name> <url>`（远程 HTTP）、`/mcp add <name> -- <命令>`（本地 stdio）、`/mcp` 列出、`/mcp remove <name>` 移除；重启生效。也可直接编辑 `~/.miniCC/mcp.json`（格式同 Claude Code 的 `.mcp.json`）
- **项目指令**：全局 `~/.miniCC/CC.md` 与项目 `./CC.md` 会实时追加到系统提示，写完即生效
- **常用命令**：`/resume` 恢复会话、`/context` 查看占用、`/compact` 手动压缩、`/skills` 列出技能、`/memory <内容>` 记约定、`! pytest tests/` 直通运行

## 技术栈

Python 3.10+、OpenAI Python SDK（function calling）、官方 mcp SDK（2.x）、Tavily Search API、PyYAML、unittest；可选 RAG 栈：LangChain（community / huggingface / pymupdf4llm / text-splitters）、FAISS、sentence-transformers（`BAAI/bge-small-zh-v1.5` = embedding，`BAAI/bge-reranker-v2-m3` = cross-encoder 精排）、rank-bm25 + jieba。setuptools 打包（`pyproject.toml`，RAG 依赖在 `[rag]` extra），配置全部经 `.env` 注入。
