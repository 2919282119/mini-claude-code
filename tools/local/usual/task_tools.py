# tools/local/usual/task_tools.py

from infra.task_queue import get_output, kill, submit
from tools.Tool import Tool


def run_task(command):
    task_id = submit(command)

    return {
        "task_id": task_id,
        "message": f"任务已加入后台队列（{task_id}），完成后会通知；可用 task_output 查看进度。",
    }


run_task_tool = Tool(
    name="run_task",
    description=(
        "把耗时命令（大文件下载、构建、完整测试套件等）交给后台队列执行，立即返回 task_id，"
        "不阻塞当前对话。任务按提交顺序在后台串行执行，完成时会有通知。"
        "提交成功后本轮对话会立即结束，不要在同一轮里轮询等待；需要交互或秒级完成的命令"
        "不要用它，直接用 bash。"
    ),
    parameters={
        "type": "object",
        "properties": {
            "command": {
                "type": "string",
                "description": "要执行的 Shell 命令",
            }
        },
        "required": ["command"],
    },
    function=run_task,
    permission_level="EXECUTE",
)


def task_output(task_id):
    return get_output(task_id)


task_output_tool = Tool(
    name="task_output",
    description=(
        "查看后台任务的状态，以及自上次查看以来的新输出（增量）。"
        "在收到完成通知或用户询问进度时调用；任务运行期间不要反复轮询。"
    ),
    parameters={
        "type": "object",
        "properties": {
            "task_id": {
                "type": "string",
                "description": "run_task 返回的任务 id",
            }
        },
        "required": ["task_id"],
    },
    function=task_output,
    permission_level="READ",
)


def task_kill(task_id):
    if kill(task_id):
        return {"killed": True}

    return {"error": f"任务不存在或已经结束: {task_id}"}


task_kill_tool = Tool(
    name="task_kill",
    description="终止正在运行或排队中的后台任务（杀掉整棵进程树）。",
    parameters={
        "type": "object",
        "properties": {
            "task_id": {
                "type": "string",
                "description": "run_task 返回的任务 id",
            }
        },
        "required": ["task_id"],
    },
    function=task_kill,
    permission_level="READ",
)
