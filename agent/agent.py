import json

from dotenv import load_dotenv
from agent.system_prompt import SYSTEM_PROMPT
from infra.hook import HookType, triggerHook
from infra.interrupt import is_interrupted, request_interrupt, run_interruptibly
from llm.call_llm import call_llm
from llm.model import MODELS
from llm.router import maybe_route_dynamic, pick_fallback, record_round
from tools.permission import check_permission
from tools.tool_registry import ToolRegistry

load_dotenv()

# ========================
# Agent Loop
# ========================

def agent_loop(
    state,
    registry,
    context_manager,
    memory_manager=None,
    system_prompt: str = SYSTEM_PROMPT,
    verbose: bool = True, # 默认是打印调用信息的
    permission_mode: str = "interactive",
    MAX_LOOP_CNT: int = 30,
    enable_routing: bool = False,
):
    messages = state.messages
    tools = registry.schemas()

    loop_cnt = 0

    while True:

        # 子 Agent 只能靠轮询停下（收不到 KeyboardInterrupt）；主 Agent 的这个
        # 标志由 main 在每轮提问前清掉，所以正常情况下不会误触发
        if is_interrupted():
            return None

        loop_cnt += 1

        if loop_cnt > MAX_LOOP_CNT:
            if verbose:
                print("Max loop count reached")
            break


        # 轮边界钩子：todo 提醒、后台任务通知、CC.md/长期记忆注入等特性都在回调里，
        # 回调可往 messages 追加消息、往 system_parts 追加提示词片段
        llm_context = {
            "state": state,
            "messages": messages,
            "registry": registry,
            "memory_manager": memory_manager,
            "system_parts": [system_prompt],
        }
        triggerHook(HookType.useBeforeLlmCall, llm_context)


        # 请求体只构造一次：重试/回退时钩子注入的消息不能重复
        llm_messages = [
            {
                "role": "system",
                "content": "".join(llm_context["system_parts"]),
            },
            *messages,
        ]

        tried_models = set()

        while True:
            # 模型可能被路由、回退或会话恢复改过，上下文窗口要跟着模型走
            config = MODELS[state.model]

            if context_manager.context_window != config.context_window:
                context_manager.context_window = config.context_window

            try:
                response = run_interruptibly(
                    call_llm,
                    config,
                    llm_messages,
                    tools=tools,
                )
                break

            except KeyboardInterrupt:
                # LLM 还没返回，messages 里没有半截消息要收拾，直接结束本轮
                request_interrupt()
                return None

            except Exception as error:
                # 模型不可用（限流、鉴权、网络等）：换一个可用模型重发本轮
                tried_models.add(state.model)
                fallback = pick_fallback(state.model, tried_models)

                if fallback is None:
                    detail = _error_detail(error)

                    if verbose:
                        print(f"⚠️ 所有可用模型均调用失败，最后一次错误：{detail}")

                    return f"所有可用模型均调用失败，最后一次错误：{detail}"

                if verbose:
                    print(
                        f"⚠️ 模型 {state.model} 调用失败"
                        f"（{type(error).__name__}），切换到 {fallback}"
                    )

                state.model = fallback


        context_manager.update(response)

        message = response.choices[0].message

        messages.append(message.model_dump())

        context_manager.auto_compact(state)

        # LLM 返回后的钩子：轮次统计等（message 是原始 assistant message）
        triggerHook(HookType.usePostLlmCall, message, llm_context)


        # 无工具调用，直接返回
        if not message.tool_calls:
            return message.content


        # 处理工具调用
        try:
            _execute_tool_calls(messages, message, registry, verbose, permission_mode)

        except KeyboardInterrupt:
            # 工具跑到一半被 Ctrl+C：已经拿到的结果原样保留，剩下的补成「已中断」。
            # 这一步不能省——assistant 消息里的每个 tool_call 都必须有配对的 tool
            # 回复，缺一个下一次请求就会被 API 直接拒绝，那才是真的丢状态。
            request_interrupt()
            _fill_interrupted_results(messages, message.tool_calls)
            return None

        # run_task 提交成功即结束本轮：不靠模型自觉（实测它会在同一轮里反复
        # 轮询进度，耗满 30 轮），直接交还前台交互权。完成时走轮边界通知。
        submitted = _submitted_task_ids(messages, message.tool_calls)
        if submitted:
            return (
                f"已提交后台任务 {', '.join(submitted)}，"
                "完成后会自动通知；可以继续提问。"
            )

        # 动态路由：事件驱动，条件命中才询问决策模型；子 Agent / 后台反思不启用
        if enable_routing:
            try:
                record_round(state, context_manager, message.tool_calls, messages)
                maybe_route_dynamic(state, context_manager, verbose=verbose)

            except KeyboardInterrupt:
                request_interrupt()
                return None


def _submitted_task_ids(messages, tool_calls):
    """本轮 run_task 调用中成功提交的任务 id（结果里有 task_id 才算成功）。"""
    run_task_call_ids = {
        tool_call.id
        for tool_call in tool_calls
        if tool_call.function.name == "run_task"
    }

    if not run_task_call_ids:
        return []

    task_ids = []

    for item in messages:
        if item.get("role") != "tool" or item.get("tool_call_id") not in run_task_call_ids:
            continue

        try:
            content = json.loads(item["content"])
        except (json.JSONDecodeError, TypeError):
            continue

        if isinstance(content, dict) and content.get("task_id"):
            task_ids.append(content["task_id"])

    return task_ids


def _execute_tool_calls(messages, message, registry, verbose, permission_mode):
    """执行本轮请求的所有工具，把结果按 tool_call_id 回填进 messages。

    被 Ctrl+C 打断时让 KeyboardInterrupt 继续往外抛，由调用方负责补齐剩余结果。
    """
    for tool_call in message.tool_calls:

        tool_name = tool_call.function.name

        try:
            arguments = json.loads(tool_call.function.arguments)

        except json.JSONDecodeError as e:

            messages.append(
                {
                    "role": "tool",
                    "tool_call_id": tool_call.id,
                    "content": json.dumps(
                        {
                            "error": f"工具参数 JSON 解析失败: {e}"
                        },
                        ensure_ascii=False,
                    ),
                }
            )

            continue


        # PreToolUse 钩子在权限检查之前：日志/打印、策略否决都在回调里，
        # 返回 False 即否决（auto 模式也拦得住）
        vetoed = triggerHook(
            HookType.usePreToolCall, tool_name, arguments, verbose
        ) is False

        tool = registry.get(tool_name)

        if vetoed:

            result = {
                "error": f"钩子否决了工具调用: {tool_name}"
            }

        elif tool is None:

            result = {
                "error": f"未知工具: {tool_name}"
            }

        elif permission_mode == "auto" or check_permission(tool, arguments):

            try:
                result = tool.execute(**arguments)

            except Exception as e:
                result = {
                    "error": f"工具执行失败: {e}"
                }

            # PostToolUse 钩子拿到的 result 是同一个 dict，可原地改写回填内容
            triggerHook(HookType.usePostToolCall, tool_name, arguments, result)

        else:

            result = {
                "error": f"用户拒绝了工具调用: {tool_name}"
            }


        messages.append(
            {
                "role": "tool",
                "tool_call_id": tool_call.id,
                "content": json.dumps(
                    result,
                    ensure_ascii=False,
                ),
            }
        )


def _fill_interrupted_results(messages, tool_calls):
    """给中断时还没有结果的 tool_call 补一条「未执行」回复。

    靠扫 messages 里已有的 tool_call_id 判断缺哪些，而不是另外维护一份记账——
    转录本身就是唯一事实来源，也不会漏掉参数解析失败等提前 continue 的分支。
    """
    answered = {
        item.get("tool_call_id")
        for item in messages
        if item.get("role") == "tool"
    }

    for tool_call in tool_calls:
        if tool_call.id in answered:
            continue

        messages.append(
            {
                "role": "tool",
                "tool_call_id": tool_call.id,
                "content": json.dumps(
                    {"error": "用户中断了执行，该工具未运行"},
                    ensure_ascii=False,
                ),
            }
        )


def _error_detail(error, limit=200):
    """把异常压成单行并截断，避免限流响应体等大段文本刷屏。"""
    text = " ".join(str(error).split())
    return text if len(text) <= limit else text[:limit] + "…"