"""模型路由：静态路由 + 动态路由。

静态路由：每收到一个用户 query 触发一次（main 里注册为 useInputQuery 钩子），
由决策模型（dashscope System One decision-model）判断任务级别并切换模型。

动态路由：不做每轮决策，而是事件驱动——agent_loop 每完成一轮工具执行，
record_round 更新统计（连续失败 / 重复操作 / 上下文增长 / 轮数），
should_route 命中后才重新询问决策模型；无事发生保持当前模型。

决策失败（无凭据、网络异常）不影响主流程：告警后保持当前模型继续执行。
"""

import json
import os

from dotenv import load_dotenv

from llm.model import MODELS

load_dotenv()

DECISION_MODEL = "decision-model"
DECISION_TIMEOUT = 10

# 决策级别 -> 具体模型。glm-4-flash-250414 只有被明确要求时才会发结构化
# tool_calls，无法自主规划工具调用，因此 fast 只允许用于不需要任何工具的任务；
# glm-z1-flash 不支持工具调用，不参与路由
ROUTE_MODELS = {
    "fast": "glm-4-flash-250414",
    "standard": "glm-4.7-flash",
    "strong": "deepseek-flash",
}

# 首选级别没配 API Key 时的降级顺序。standard/strong 承担工具任务，
# 不回退到无法自主调用工具的 fast
_FALLBACK_ORDER = {
    "fast": ("fast", "standard", "strong"),
    "standard": ("standard", "strong"),
    "strong": ("strong", "standard"),
}

_MODEL_LEVELS = {model_key: level for level, model_key in ROUTE_MODELS.items()}

# 判级标准直接复用模型注册表的能力描述：模型增减或定位调整只改 model.py
ROUTE_CRITERIA = {
    level: MODELS[model_key].description
    for level, model_key in ROUTE_MODELS.items()
}

STATIC_INSTRUCTIONS = (
    "判断 Coding Agent 完成用户当前请求需要哪一级别的模型。"
    "关键规则：只要完成任务需要调用工具（读取项目文件、搜索代码、执行命令等），"
    "就不能选 fast；fast 只能用于完全不需要工具的纯问答。\n"
    "示例：\n"
    "- 「解释一下 Python 的 GIL」不需要任何工具 → fast\n"
    "- 「阅读项目中的 router 模块并说明实现」需要读文件 → standard\n"
    "- 「重构整个路由模块并修复并发问题」复杂且长程 → strong"
)

DYNAMIC_INSTRUCTIONS = (
    "Coding Agent 正在调用工具执行任务，根据触发事件判断继续任务所需的模型级别。"
    "该任务已经涉及工具调用，不要选 fast；"
    "工具执行失败、任务停滞或上下文过大时倾向选择更强的模型。"
)

# should_route 的触发阈值
FAILURE_LIMIT = 2
STAGNATION_LIMIT = 3
CONTEXT_GROWTH_LIMIT = 0.5
ROUTE_EVERY_ROUNDS = 5

_client = None


def _get_client():
    global _client

    if _client is None:
        import dashscope

        api_key = os.environ.get("DASHSCOPE_API_KEY")

        if not api_key:
            raise RuntimeError("缺少 DASHSCOPE_API_KEY，无法调用决策模型")

        _client = dashscope.Client(
            api_key=api_key,
            workspace=os.environ.get("DASHSCOPE_WORKSPACE_ID"),
            region=os.environ.get("DASHSCOPE_REGION"),
        )

    return _client


def _ask_decision(state_text, instructions):
    """询问决策模型，返回 fast/standard/strong；无法给出有效级别返回 None。"""
    result = _get_client().decision.create(
        model=DECISION_MODEL,
        state=state_text,
        questions={
            "route": {
                "type": "choice",
                "instructions": instructions,
                "criteria": ROUTE_CRITERIA,
            }
        },
        timeout=DECISION_TIMEOUT,
    )

    answer = (result.answers or {}).get("route")
    choice = (answer.choice or "").strip().lower() if answer else ""

    return choice if choice in ROUTE_MODELS else None


def _pick_model(choice):
    """按降级顺序挑第一个配了 API Key 的模型；都不可用返回 None。"""
    if choice not in ROUTE_MODELS:
        return None

    preferred = ROUTE_MODELS[choice]

    for level in _FALLBACK_ORDER[choice]:
        model_key = ROUTE_MODELS[level]

        if os.environ.get(MODELS[model_key].api_key_env):
            if model_key != preferred:
                print(
                    f"⚠️ {choice} 级别模型 {preferred} 缺少 "
                    f"{MODELS[preferred].api_key_env}，回退到 {model_key}"
                )

            return model_key

    return None


def pick_fallback(current_model, tried_models):
    """当前模型调用失败时的备用模型：按级别顺序挑第一个可用且未试过的。

    与决策路由无关，只看配置了 API Key 的模型；kimi 排在最后兜底。
    """
    level = _MODEL_LEVELS.get(current_model)
    levels = _FALLBACK_ORDER.get(level, ("strong", "standard"))

    candidates = [ROUTE_MODELS[name] for name in levels] + ["kimi"]

    for model_key in candidates:
        if model_key in tried_models or model_key == current_model:
            continue

        if os.environ.get(MODELS[model_key].api_key_env):
            return model_key

    return None


def route_static(state, query):
    """收到用户 query 后做一次静态路由；返回切换后的模型（未切换返回 None）。"""
    _reset_stats(state)
    state.current_task = _truncate(query, 2000)

    try:
        choice = _ask_decision(
            f"用户请求：{state.current_task}",
            STATIC_INSTRUCTIONS,
        )

    except Exception as error:
        print(f"⚠️ 模型路由失败，保持 {state.model}: {error}")
        return None

    model_key = _pick_model(choice)

    if model_key is None:
        return None

    if model_key == state.model:
        print(f"🧭 模型路由: 保持 {state.model}（{choice}）")
        return None

    old_model = state.model
    state.model = model_key
    print(f"🧭 模型路由: {old_model} → {model_key}（{choice}）")

    return model_key


def should_route(state):
    """是否应该重新询问决策模型（事件驱动，无事发生返回 False）。"""
    return (
        state.consecutive_failures >= FAILURE_LIMIT
        or state.stagnation_count >= STAGNATION_LIMIT
        or state.context_growth_ratio >= CONTEXT_GROWTH_LIMIT
        or state.rounds_since_last_route >= ROUTE_EVERY_ROUNDS
    )


def record_round(state, context_manager, tool_calls, messages):
    """一轮工具执行结束后更新路由统计，供 should_route 判断。"""
    state.rounds_since_last_route += 1

    signature = json.dumps(
        [[call.function.name, call.function.arguments] for call in tool_calls],
        ensure_ascii=False,
    )

    if signature == state.last_round_signature:
        state.stagnation_count += 1
    else:
        state.stagnation_count = 0
        state.last_round_signature = signature

    if _round_has_error(tool_calls, messages):
        state.consecutive_failures += 1
    else:
        state.consecutive_failures = 0

    if state.route_baseline_tokens > 0:
        state.context_growth_ratio = (
            context_manager.used_tokens / state.route_baseline_tokens - 1
        )
    else:
        state.route_baseline_tokens = context_manager.used_tokens
        state.context_growth_ratio = 0.0


def maybe_route_dynamic(state, context_manager, verbose=True):
    """should_route 命中才重新选择模型；返回是否发生了切换。"""
    if not should_route(state):
        return False

    reason = _route_reason(state)

    try:
        choice = _ask_decision(
            _dynamic_state_text(state, context_manager, reason),
            DYNAMIC_INSTRUCTIONS,
        )

    except Exception as error:
        if verbose:
            print(f"⚠️ 动态路由失败，保持 {state.model}: {error}")

        _reset_stats(state, context_manager)
        return False

    model_key = _pick_model(choice)
    _reset_stats(state, context_manager)

    if model_key is None or model_key == state.model:
        if verbose:
            print(f"🔄 动态路由: 保持 {state.model}（{reason}）")

        return False

    old_model = state.model
    state.model = model_key

    if verbose:
        print(f"🔄 动态路由: {old_model} → {model_key}（{reason}）")

    return True


def _route_reason(state):
    if state.consecutive_failures >= FAILURE_LIMIT:
        return f"工具连续失败 {state.consecutive_failures} 次"

    if state.stagnation_count >= STAGNATION_LIMIT:
        return f"连续 {state.stagnation_count} 轮重复相同操作"

    if state.context_growth_ratio >= CONTEXT_GROWTH_LIMIT:
        return f"上下文增长 {state.context_growth_ratio:.0%}"

    return f"已执行 {state.rounds_since_last_route} 轮，定期检查"


def _dynamic_state_text(state, context_manager, reason):
    config = MODELS[state.model]
    description = f"（{config.description}）" if config.description else ""

    return (
        f"任务：{state.current_task or '（未知任务）'}\n"
        f"当前模型：{state.model}{description}\n"
        f"触发事件：{reason}\n"
        f"上下文占用：约 {context_manager.used_tokens} / "
        f"{context_manager.context_window} tokens\n"
        "请判断继续该任务所需的模型级别。"
    )


def _reset_stats(state, context_manager=None):
    state.consecutive_failures = 0
    state.stagnation_count = 0
    state.context_growth_ratio = 0.0
    state.rounds_since_last_route = 0
    state.last_round_signature = ""
    state.route_baseline_tokens = (
        context_manager.used_tokens if context_manager else 0
    )


def _round_has_error(tool_calls, messages):
    """本轮工具结果里是否出现 error（失败、参数解析失败、权限拒绝都算）。"""
    call_ids = {call.id for call in tool_calls}

    for item in messages:
        if item.get("role") != "tool" or item.get("tool_call_id") not in call_ids:
            continue

        try:
            content = json.loads(item.get("content") or "")
        except (json.JSONDecodeError, TypeError):
            continue

        if isinstance(content, dict) and content.get("error"):
            return True

    return False


def _truncate(text, limit):
    if len(text) <= limit:
        return text

    return text[:limit] + "…（已截断）"
