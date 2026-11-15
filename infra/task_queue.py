"""后台任务队列：长耗时命令交给单个 worker 线程串行执行，完成时发出通知。

- submit() 立即返回 task_id，不阻塞 agent 循环
- 完成事件进 pending 通知队列，由主 Agent 的 agent_loop 在轮边界 drain 成消息
- 串行执行（单个 worker）；输出边跑边收集，只保留最后 MAX_OUTPUT_CHARS 字符
- get_output 只返回自上次读取以来的新输出（增量语义）
- 进程退出时 atexit 杀掉仍在运行的任务树，不留孤儿进程
"""

import atexit
import queue
import subprocess
import threading
from uuid import uuid4

from tools.local.builtin.bash import _kill_process_tree

MAX_OUTPUT_CHARS = 100_000

_STATUS_MARKS = {"completed": "✅", "failed": "❌", "killed": "⏹"}

_tasks = {}
_running = {}
_notifications = []
_lock = threading.Lock()
_queue = queue.Queue()
_worker = None


def submit(command):
    """登记并排队一个命令，立即返回 task_id。"""
    task_id = f"t{uuid4().hex[:6]}"

    with _lock:
        _tasks[task_id] = {
            "id": task_id,
            "command": command,
            "status": "queued",
            "returncode": None,
            "output": "",
            "read_offset": 0,
            "killed": False,
        }

    _ensure_worker()
    _queue.put(task_id)

    return task_id


def get_output(task_id):
    """返回任务状态 + 自上次读取以来的新输出。"""
    with _lock:
        task = _tasks.get(task_id)

        if task is None:
            return {"error": f"未知任务: {task_id}"}

        new_output = task["output"][task["read_offset"]:]
        task["read_offset"] = len(task["output"])

        return {
            "task_id": task_id,
            "status": task["status"],
            "returncode": task["returncode"],
            "output": new_output,
        }


def kill(task_id):
    """终止任务：排队中的直接取消，运行中的杀整棵进程树。"""
    with _lock:
        task = _tasks.get(task_id)

        if task is None or task["status"] in ("completed", "failed", "killed"):
            return False

        task["killed"] = True
        process = _running.get(task_id)

    if process is not None:
        _kill_process_tree(process)

    return True


def drain_notifications():
    """取出所有待投递的完成通知（由主 Agent 在轮边界调用）。"""
    with _lock:
        notices = list(_notifications)
        _notifications.clear()

    return notices


def clear():
    """清空任务记录与通知（测试用）。"""
    with _lock:
        _tasks.clear()
        _notifications.clear()


def _ensure_worker():
    global _worker

    if _worker is None:
        _worker = threading.Thread(target=_worker_loop, daemon=True)
        _worker.start()


def _worker_loop():
    while True:
        task_id = _queue.get()

        task = _tasks.get(task_id)
        if task is None:  # 已被 clear()
            continue

        if task["killed"]:  # 排队阶段就被取消
            _finish(task_id, "killed", None)
            continue

        with _lock:
            task["status"] = "running"

        try:
            process = subprocess.Popen(
                task["command"],
                shell=True,
                stdin=subprocess.DEVNULL,
                stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT,
                text=True,
                encoding="utf-8",
                errors="replace",
            )
        except Exception as error:
            _finish(task_id, "failed", None, "启动失败: {}".format(error))
            continue

        with _lock:
            _running[task_id] = process

        # 逐行读：任务运行期间 task_output 也能看到进度
        for line in process.stdout:
            with _lock:
                task["output"] = _cap(task["output"] + line)

        process.stdout.close()
        returncode = process.wait()

        with _lock:
            _running.pop(task_id, None)

        if task["killed"]:
            _finish(task_id, "killed", returncode)
        elif returncode == 0:
            _finish(task_id, "completed", returncode)
        else:
            _finish(task_id, "failed", returncode)


def _finish(task_id, status, returncode, note=None):
    with _lock:
        task = _tasks.get(task_id)

        if task is None:
            return

        task["status"] = status
        task["returncode"] = returncode

        message = (
            f"<task_notice>后台任务 {task_id}（{_short(task['command'])}）已结束，"
            f"状态: {status}，退出码: {returncode if returncode is not None else '-'}。"
            f"用 task_output('{task_id}') 查看输出。"
        )
        if note:
            message += f"（{note}）"
        message += "</task_notice>"

        _notifications.append(message)

    mark = _STATUS_MARKS.get(status, "-")
    print(f"\n{mark} 后台任务 {task_id} {status}（退出码: {returncode if returncode is not None else '-'}）")


def _cap(text):
    if len(text) <= MAX_OUTPUT_CHARS:
        return text

    return "…（较早输出已截断）\n" + text[-MAX_OUTPUT_CHARS:]


def _short(text, limit=60):
    text = " ".join(str(text).split())
    return text if len(text) <= limit else text[:limit] + "…"


def _kill_running_on_exit():
    with _lock:
        processes = list(_running.values())

    for process in processes:
        try:
            _kill_process_tree(process)
        except Exception:
            pass


atexit.register(_kill_running_on_exit)
