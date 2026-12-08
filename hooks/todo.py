"""任务清单提醒的钩子：useInputQuery 清零计数 → usePostLlmCall 逐轮计数 → useBeforeLlmCall 注入提醒。"""

REMINDER_MESSAGE = "<reminder>Update your todos.</reminder>"

# 距上次更新任务清单过去了多少轮，由 usePostLlmCall 钩子维护
_rounds_since_todo = 0


def todo_turn_reset(state, user_input):
    """useInputQuery 钩子：每个用户轮次重新计数。"""
    global _rounds_since_todo
    _rounds_since_todo = 0


def todo_round_tracker(message, ctx):
    """usePostLlmCall 钩子：按本轮是否更新了任务清单维护轮数计数。"""
    global _rounds_since_todo

    # 子 Agent 的注册表没有 todo_write，不参与计数
    if ctx["registry"].get("todo_write") is None:
        return

    if not message.tool_calls:
        return

    if any(tool_call.function.name == "todo_write" for tool_call in message.tool_calls):
        _rounds_since_todo = 0
    else:
        _rounds_since_todo += 1


def todo_reminder_hook(ctx):
    """useBeforeLlmCall 钩子：连续 3 轮没更新任务清单就提醒一次。"""
    global _rounds_since_todo

    if ctx["registry"].get("todo_write") is None:
        return

    if _rounds_since_todo >= 3:
        ctx["messages"].append({"role": "user", "content": REMINDER_MESSAGE})
        _rounds_since_todo = 0
