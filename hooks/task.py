"""后台任务完成通知的钩子（轮边界注入）。"""

from infra.task_queue import drain_notifications


def task_notice_hook(ctx):
    """useBeforeLlmCall 钩子：把后台任务完成通知注入对话（子 Agent 的注册表没有 run_task）。"""
    if ctx["registry"].get("run_task") is None:
        return

    for notice in drain_notifications():
        ctx["messages"].append({"role": "user", "content": notice})
