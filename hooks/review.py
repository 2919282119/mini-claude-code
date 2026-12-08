"""后台反思的计数钩子。"""

from agent import background_review


def count_user_turn(state, user_input):
    """useInputQuery 钩子：累计用户交互轮数。"""
    background_review.count_user_turn()


def count_tool_round(message, ctx):
    """usePostLlmCall 钩子：累计主 Agent 的工具调用迭代轮数。

    只有主 Agent 的主注册表带 run_subagent；子 Agent 与 Review Agent 的
    注册表都没有，天然只统计主循环。
    """
    if ctx["registry"].get("run_subagent") is None:
        return

    if message.tool_calls:
        background_review.count_tool_round()
