"""后台反思：主 Agent 完成一轮任务后，后台提取长期记忆与可复用 Skill。

触发由两个计数器决定：用户交互轮数（钩子 useInputQuery 累计）与主 Agent
工具调用迭代轮数（钩子 usePostLlmCall 累计）。满足阈值后取 messages 快照，
在独立线程里复用 agent_loop 完成反思；不阻塞、不改动主会话。

线程安全：单飞（同时只跑一个反思），MemoryManager 自带锁，Skill 刷新是
整体替换；反思线程的异常只进日志，不影响主流程。
"""

import atexit
import copy
import json
import threading
import time
from datetime import datetime
from pathlib import Path
from uuid import uuid4

from agent.agent import agent_loop
from agent.context import ContextManager
from agent.session import AgentState
from llm.model import MODELS
from tools.tool_registry import ToolRegistry

MEMORY_REVIEW_EVERY_TURNS = 10
SKILL_REVIEW_EVERY_ROUNDS = 15
MAX_REVIEW_LOOPS = 16

MAX_SNAPSHOT_CHARS = 60_000
MAX_CONTENT_CHARS = 4_000
MAX_ARGUMENTS_CHARS = 500

LOG_PATH = Path.home() / ".miniCC" / "logs" / "background_review.log"

MEMORY_REVIEW_PROMPT = """
你是一个后台反思 Agent。主 Agent 刚完成一段任务，你的职责是从对话记录中
提炼值得长期保留的信息，写入长期记忆（save_memory）。

值得提取的内容：
- 用户偏好与习惯（语言、风格、工具偏好）
- 环境与项目事实（目录、配置、约束、项目约定）
- 用户对 Agent 的纠正与反馈

规则：
1. 只保存经过验证、跨会话有复用价值的事实；临时状态、一次性任务细节、
   敏感信息不保存。
2. 每条记忆是一句完整、自包含的话。
3. 调用 save_memory 前对照 system prompt 中已有的记忆，语义重复的不要重复添加。
4. 没有值得保存的内容就直接结束，不要强行调用工具。
"""

SKILL_REVIEW_PROMPT = """
你是一个后台反思 Agent。主 Agent 刚完成一段任务，你的职责是判断其中是否有
值得沉淀为 Skill 的可复用经验。

值得提取的内容：
- 可复用的工作流程与操作规范
- 经过试错验证的问题解决方法

规则：
1. 创建新 Skill 前先检查 system prompt 中的 Skill 列表；存在相近 Skill 时
   优先改进它，避免重复创建。
2. 修改已有 Skill 前必须先用 load_skill 读取原文，在其基础上改进，保留仍然
   有效的经验。
3. create_or_edit_skill 的 content 必须是完整的 SKILL.md：YAML frontmatter
   （name 与 Skill 名一致、description 一句话）加正文。
4. 只沉淀经过验证且有长期复用价值的方法；没有就直接结束，不要强行调用工具。
"""

COMBINED_REVIEW_PROMPT = """
你是一个后台反思 Agent。主 Agent 刚完成一段任务，你要同时完成两项工作：
1. 提炼值得长期保留的信息，写入长期记忆（save_memory）。
2. 判断是否有值得沉淀为 Skill 的可复用经验（load_skill / create_or_edit_skill）。

值得提取的记忆：用户偏好与习惯、环境与项目事实、用户的纠正与反馈。
值得提取的 Skill：可复用的工作流程与操作规范、经过试错验证的问题解决方法。

规则：
1. 只保存经过验证、有长期复用价值的信息；临时内容、敏感信息不保存。
2. 记忆每条一句完整、自包含的话；对照 system prompt 中已有记忆去重。
3. 创建新 Skill 前先查已有列表，优先改进已有 Skill；修改前先用 load_skill
   读取原文，保留仍然有效的经验。
4. Skill 必须是完整 SKILL.md（YAML frontmatter + 正文）。
5. 两类都没有值得沉淀的内容就直接结束，不要强行调用工具。
"""

_REVIEW_PROMPTS = {
    "memory": MEMORY_REVIEW_PROMPT,
    "skill": SKILL_REVIEW_PROMPT,
    "combined": COMBINED_REVIEW_PROMPT,
}

# 白名单是安全边界：todo_write/run_task/run_subagent 等绝不能进评审注册表，
# 否则会污染计数器（count_tool_round 靠 run_subagent 判断主循环）甚至递归触发
_REVIEW_TOOL_NAMES = {
    "memory": ("save_memory",),
    "skill": ("load_skill", "create_or_edit_skill"),
    "combined": ("save_memory", "load_skill", "create_or_edit_skill"),
}

# RLock：maybe_trigger 持锁期间会调 _take_snapshot()（内部也拿这把锁）
_lock = threading.RLock()
_log_lock = threading.Lock()

_running = False
_turn_counter = 0
_round_counter = 0
_reviewed_count = 0


def count_user_turn():
    """useInputQuery 钩子回调：累计用户交互轮数。"""
    global _turn_counter
    with _lock:
        _turn_counter += 1


def count_tool_round():
    """usePostLlmCall 钩子回调：累计主 Agent 的工具调用迭代轮数。"""
    global _round_counter
    with _lock:
        _round_counter += 1


def maybe_trigger(state, registry, memory_manager=None):
    """轮结束调用：满足阈值就启动后台反思，返回是否触发。

    单飞：已有反思在跑时跳过，且不重置计数器——留到下一轮末重试。
    """
    global _running, _turn_counter, _round_counter

    with _lock:
        if _running:
            return False

        memory_due = _turn_counter >= MEMORY_REVIEW_EVERY_TURNS
        skill_due = _round_counter >= SKILL_REVIEW_EVERY_ROUNDS

        if not (memory_due or skill_due):
            return False

        if memory_due and skill_due:
            review_type = "combined"
        elif memory_due:
            review_type = "memory"
        else:
            review_type = "skill"

        if memory_due:
            _turn_counter = 0

        if skill_due:
            _round_counter = 0

        snapshot = _take_snapshot(state.messages)
        _running = True

    try:
        threading.Thread(
            target=_run_review,
            args=(
                review_type,
                snapshot,
                state.model,
                state.cwd,
                registry,
                memory_manager,
            ),
            name="background-review",
            daemon=True,
        ).start()

    except Exception as error:
        with _lock:
            _running = False
        _log(f"[{review_type}] 启动反思线程失败: {error}")
        return False

    return True


def _take_snapshot(messages):
    """取上次反思之后的新消息快照：单条限长、总量限预算（保留最近的）。

    快照是深拷贝，反思线程拿到后主会话再变也不受影响。水位线靠消息条数，
    compact//clear 会把 messages 整体重写变短，此时退化为从头开始。
    """
    global _reviewed_count

    with _lock:
        start = _reviewed_count

        if start > len(messages):
            start = 0

        _reviewed_count = len(messages)

    delta = copy.deepcopy(messages[start:])

    for item in delta:
        if isinstance(item.get("content"), str):
            item["content"] = _truncate(item["content"], MAX_CONTENT_CHARS)

        for call in item.get("tool_calls") or []:
            function = call.get("function") or {}

            if isinstance(function.get("arguments"), str):
                function["arguments"] = _truncate(
                    function["arguments"], MAX_ARGUMENTS_CHARS
                )

    kept = []
    budget = MAX_SNAPSHOT_CHARS

    for item in reversed(delta):
        size = len(json.dumps(item, ensure_ascii=False))

        if size > budget and kept:
            break

        budget -= size
        kept.append(item)

    kept.reverse()
    return kept


def _run_review(review_type, snapshot, model, cwd, registry, memory_manager):
    """反思线程主体：复用 agent_loop，独立的上下文与受限工具集。"""
    global _running

    started = time.monotonic()
    _log(f"[{review_type}] 开始，新消息 {len(snapshot)} 条")

    try:
        review_state = AgentState(
            session_id=f"review-{uuid4().hex}",
            messages=[{"role": "user", "content": _review_input(snapshot)}],
            cwd=cwd,
            name="review",
            model=model,
        )

        config = MODELS[model]
        context_manager = ContextManager(config.context_window)

        answer = agent_loop(
            state=review_state,
            registry=_build_review_registry(registry, review_type),
            context_manager=context_manager,
            memory_manager=memory_manager,
            system_prompt=_REVIEW_PROMPTS[review_type],
            verbose=False,
            permission_mode="auto",  # 后台线程不能弹权限确认（会与 CLI 抢 stdin）
            MAX_LOOP_CNT=MAX_REVIEW_LOOPS,
        )

        tool_names = [
            call["function"]["name"]
            for item in review_state.messages
            if item.get("role") == "assistant"
            for call in (item.get("tool_calls") or [])
        ]
        changes = _summarize_changes(review_state.messages)

        elapsed = time.monotonic() - started
        _log(
            f"[{review_type}] 完成 {elapsed:.1f}s "
            f"工具调用={tool_names or '无'} "
            f"tokens=输入{context_manager.total_prompt_tokens}"
            f"/输出{context_manager.total_completion_tokens} "
            f"变更={changes or '无'} "
            f"结论={_one_line(answer or '无返回值（被中断或达到轮数上限）', 200)}"
        )

        # 真有写入才提示一行；与后台任务完成提示一样从后台线程直接打印
        if changes:
            print(f"\n🧠 后台反思：{changes}")

    except BaseException as error:  # 后台线程的异常只进日志，绝不能吵到主流程
        _log(f"[{review_type}] 异常: {type(error).__name__}: {error}")

    finally:
        with _lock:
            _running = False


def _summarize_changes(messages):
    """从评审转录里统计实际写入，生成一行提示；没有写入返回空串。

    只看工具结果：save_memory 的结果是 {"saved": bool}，
    create_or_edit_skill 的结果是 "Skill 创建成功/修改成功: name" 文本。
    """
    calls = {}

    for item in messages:
        if item.get("role") == "assistant":
            for call in item.get("tool_calls") or []:
                calls[call.get("id")] = call.get("function") or {}

    saved_memories = 0
    created_skills = []
    updated_skills = []

    for item in messages:
        if item.get("role") != "tool":
            continue

        function = calls.get(item.get("tool_call_id"))

        if function is None:
            continue

        try:
            result = json.loads(item.get("content") or "")
        except (json.JSONDecodeError, TypeError):
            continue

        name = function.get("name")

        if name == "save_memory" and isinstance(result, dict) and result.get("saved"):
            saved_memories += 1

        elif name == "create_or_edit_skill" and isinstance(result, str):
            try:
                arguments = json.loads(function.get("arguments") or "{}")
            except json.JSONDecodeError:
                continue

            skill_name = arguments.get("name", "?")

            if result.startswith("Skill 创建成功"):
                created_skills.append(skill_name)
            elif result.startswith("Skill 修改成功"):
                updated_skills.append(skill_name)

    parts = []

    if saved_memories:
        parts.append(f"保存了 {saved_memories} 条记忆")

    if created_skills:
        parts.append(f"创建技能 {', '.join(created_skills)}")

    if updated_skills:
        parts.append(f"更新技能 {', '.join(updated_skills)}")

    return "；".join(parts)


def _build_review_registry(registry, review_type):
    review_registry = ToolRegistry()

    for name in _REVIEW_TOOL_NAMES[review_type]:
        tool = registry.get(name)

        if tool is not None:
            review_registry.register(tool)

    return review_registry


def _review_input(snapshot):
    return "\n".join([
        "以下是要反思的对话记录（主 Agent 刚完成的任务；过长的工具结果已截断）：",
        "",
        "<conversation>",
        _format_transcript(snapshot),
        "</conversation>",
    ])


def _format_transcript(messages):
    parts = []

    for item in messages:
        role = item.get("role")

        if role == "user":
            parts.append(f"[用户]\n{item.get('content')}")

        elif role == "assistant":
            content = item.get("content")

            if isinstance(content, str) and content.strip():
                parts.append(f"[助手]\n{content}")

            for call in item.get("tool_calls") or []:
                function = call.get("function") or {}
                parts.append(
                    f"[工具调用] {function.get('name')}({function.get('arguments')})"
                )

        elif role == "tool":
            parts.append(f"[工具结果]\n{item.get('content')}")

    return "\n\n".join(parts)


def _truncate(text, limit):
    if len(text) <= limit:
        return text

    return text[:limit] + "…（已截断）"


def _one_line(text, limit):
    text = " ".join(str(text).split())
    return text if len(text) <= limit else text[:limit] + "…"


def _log(text):
    try:
        LOG_PATH.parent.mkdir(parents=True, exist_ok=True)

        with _log_lock:
            with LOG_PATH.open("a", encoding="utf-8") as log_file:
                log_file.write(f"{datetime.now():%Y-%m-%d %H:%M:%S} {text}\n")

    except OSError:
        pass


def clear():
    """重置计数器与运行标志（测试用）。"""
    global _running, _turn_counter, _round_counter, _reviewed_count

    with _lock:
        _running = False
        _turn_counter = 0
        _round_counter = 0
        _reviewed_count = 0


def _log_exit():
    with _lock:
        running = _running

    if running:
        _log("进程退出时后台反思仍在运行，结果可能丢失")


atexit.register(_log_exit)
