"""后台任务队列与完成通知的测试。"""

import json
import sys
import time
import unittest
from types import SimpleNamespace
from unittest import mock

from agent import agent as agent_module
from hooks.task import task_notice_hook
from infra import hook, task_queue
from infra.hook import HookType, registerHook
from agent.agent import agent_loop
from agent.session import AgentState
from tools.Tool import Tool
from tools.local.usual.run_subagent import create_subagent_registry
from tools.local.usual.task_tools import (
    run_task_tool,
    task_kill_tool,
    task_output_tool,
)
from tools.setup import tools_setup
from tools.tool_registry import ToolRegistry


def _py(code):
    """用当前解释器执行一行 Python 的 shell 命令（跨平台）。"""
    return f'"{sys.executable}" -c "{code}"'


def _wait_for(predicate, timeout=15.0):
    deadline = time.monotonic() + timeout

    while time.monotonic() < deadline:
        if predicate():
            return True
        time.sleep(0.02)

    return False


def _status(task_id):
    return task_queue._tasks[task_id]["status"]


def _stub_tool(name):
    return Tool(
        name=name,
        description="测试工具",
        parameters={"type": "object", "properties": {}},
        function=lambda: None,
    )


def _assistant_message(content):
    message = mock.Mock()
    message.content = content
    message.tool_calls = None
    message.model_dump.return_value = {"role": "assistant", "content": content}
    return message


def _tool_call(call_id, name, arguments="{}"):
    return SimpleNamespace(
        id=call_id,
        function=SimpleNamespace(name=name, arguments=arguments),
    )


def _assistant_tool_message(tool_calls):
    message = mock.Mock()
    message.content = None
    message.tool_calls = tool_calls
    message.model_dump.return_value = {
        "role": "assistant",
        "content": None,
        "tool_calls": [
            {
                "id": tool_call.id,
                "type": "function",
                "function": {
                    "name": tool_call.function.name,
                    "arguments": tool_call.function.arguments,
                },
            }
            for tool_call in tool_calls
        ],
    }
    return message


class TaskQueueTestCase(unittest.TestCase):

    def setUp(self):
        self._cleanup()
        self.addCleanup(self._cleanup)

    def _cleanup(self):
        for task_id in list(task_queue._tasks):
            task_queue.kill(task_id)
        task_queue.clear()


class TestTaskQueue(TaskQueueTestCase):

    def test_submit_returns_task_id_and_completes(self):
        with mock.patch("builtins.print"):
            task_id = task_queue.submit(_py("print('hi')"))

            self.assertTrue(task_id.startswith("t"))
            self.assertTrue(_wait_for(lambda: _status(task_id) == "completed"))

            notices = task_queue.drain_notifications()

        self.assertEqual(len(notices), 1)
        self.assertIn(task_id, notices[0])
        self.assertIn("completed", notices[0])

    def test_output_is_incremental(self):
        with mock.patch("builtins.print"):
            task_id = task_queue.submit(_py("print('line-1')"))
            self.assertTrue(_wait_for(lambda: _status(task_id) == "completed"))

        first = task_queue.get_output(task_id)
        self.assertEqual(first["status"], "completed")
        self.assertEqual(first["returncode"], 0)
        self.assertEqual(first["output"], "line-1\n")

        second = task_queue.get_output(task_id)
        self.assertEqual(second["output"], "")

    def test_tasks_run_serially_in_submit_order(self):
        with mock.patch("builtins.print"):
            first = task_queue.submit(
                _py("import time; time.sleep(0.2); print('first')")
            )
            second = task_queue.submit(_py("print('second')"))

            self.assertTrue(
                _wait_for(
                    lambda: _status(first) == "completed"
                    and _status(second) == "completed"
                )
            )

            notices = task_queue.drain_notifications()

        self.assertIn(first, notices[0])
        self.assertIn(second, notices[1])

    def test_kill_stops_running_task(self):
        with mock.patch("builtins.print"):
            task_id = task_queue.submit(_py("import time; time.sleep(30)"))
            self.assertTrue(_wait_for(lambda: _status(task_id) == "running"))

            self.assertTrue(task_queue.kill(task_id))
            self.assertTrue(_wait_for(lambda: _status(task_id) == "killed"))

            notices = task_queue.drain_notifications()

        self.assertIn("killed", notices[0])

    def test_unknown_task_returns_error(self):
        self.assertIn("error", task_queue.get_output("nope"))
        self.assertFalse(task_queue.kill("nope"))

    def test_run_task_tool_submits_to_the_queue(self):
        with mock.patch("builtins.print"):
            result = run_task_tool.execute(command=_py("print('tool')"))

            self.assertIn("task_id", result)
            task_id = result["task_id"]
            self.assertTrue(_wait_for(lambda: _status(task_id) == "completed"))


class TestRunTaskEndsTurn(TaskQueueTestCase):

    def test_successful_submission_ends_the_turn_immediately(self):
        """不靠模型自觉：run_task 提交成功后直接结束本轮，杜绝同一轮内轮询。"""
        registry = ToolRegistry()
        registry.register(run_task_tool)

        call = _tool_call(
            "c1", "run_task", json.dumps({"command": _py("print('x')")})
        )
        state = AgentState(
            session_id="s1",
            messages=[{"role": "user", "content": "下载大文件"}],
            cwd=".",
        )

        with mock.patch.object(
            agent_module,
            "call_llm",
            side_effect=[
                mock.Mock(
                    choices=[mock.Mock(message=_assistant_tool_message([call]))]
                ),
                mock.Mock(
                    choices=[mock.Mock(message=_assistant_message("不该被调到"))]
                ),
            ],
        ) as fake_call_llm, mock.patch("builtins.print"):
            result = agent_loop(
                state, registry, mock.Mock(), verbose=False, permission_mode="auto"
            )

        self.assertEqual(fake_call_llm.call_count, 1)
        self.assertIn("已提交后台任务", result)

        tool_results = [
            item
            for item in state.messages
            if item.get("role") == "tool" and item.get("tool_call_id") == "c1"
        ]
        self.assertEqual(len(tool_results), 1)
        self.assertIn("task_id", json.loads(tool_results[0]["content"]))

    def test_ordinary_tool_round_continues_to_final_answer(self):
        registry = ToolRegistry()
        registry.register(_stub_tool("noop"))

        state = AgentState(
            session_id="s1",
            messages=[{"role": "user", "content": "开始"}],
            cwd=".",
        )

        with mock.patch.object(
            agent_module,
            "call_llm",
            side_effect=[
                mock.Mock(
                    choices=[
                        mock.Mock(
                            message=_assistant_tool_message([_tool_call("c1", "noop")])
                        )
                    ]
                ),
                mock.Mock(choices=[mock.Mock(message=_assistant_message("完成"))]),
            ],
        ) as fake_call_llm:
            result = agent_loop(state, registry, mock.Mock(), verbose=False)

        self.assertEqual(result, "完成")
        self.assertEqual(fake_call_llm.call_count, 2)


class TestWiring(unittest.TestCase):

    def test_tools_setup_registers_task_tools(self):
        registry = tools_setup()

        for name in ("run_task", "task_output", "task_kill"):
            self.assertIsNotNone(registry.get(name), name)

    def test_subagent_registry_excludes_task_tools(self):
        registry = ToolRegistry()
        registry.register(run_task_tool)
        registry.register(task_output_tool)
        registry.register(task_kill_tool)
        registry.register(_stub_tool("run_subagent"))
        registry.register(_stub_tool("read_file"))

        names = {tool.name for tool in create_subagent_registry(registry).all()}

        for name in ("run_task", "task_output", "task_kill"):
            self.assertNotIn(name, names)
        self.assertIn("read_file", names)


class TestNotificationDrain(TaskQueueTestCase):

    def setUp(self):
        super().setUp()

        hook._HOOKS.clear()
        self.addCleanup(hook._HOOKS.clear)
        registerHook(HookType.useBeforeLlmCall, task_notice_hook)

    def _run_agent_loop(self, registry):
        state = AgentState(
            session_id="s1",
            messages=[{"role": "user", "content": "开始"}],
            cwd=".",
        )

        with mock.patch.object(
            agent_module,
            "call_llm",
            return_value=mock.Mock(
                choices=[mock.Mock(message=_assistant_message("ok"))]
            ),
        ) as fake_call_llm:
            result = agent_loop(state, registry, mock.Mock(), verbose=False)

        return result, fake_call_llm

    def _completed_task(self):
        with mock.patch("builtins.print"):
            task_id = task_queue.submit(_py("print('done')"))
            self.assertTrue(_wait_for(lambda: _status(task_id) == "completed"))
        return task_id

    def test_agent_loop_injects_task_notice(self):
        task_id = self._completed_task()

        registry = ToolRegistry()
        registry.register(_stub_tool("run_task"))  # 有该工具即消费通知

        result, fake = self._run_agent_loop(registry)

        self.assertEqual(result, "ok")
        sent = json.dumps(fake.call_args.args[1], ensure_ascii=False)
        self.assertIn("<task_notice>", sent)
        self.assertIn(task_id, sent)
        self.assertEqual(task_queue.drain_notifications(), [])

    def test_subagent_loop_leaves_notifications_pending(self):
        self._completed_task()

        registry = ToolRegistry()
        registry.register(_stub_tool("noop"))

        result, fake = self._run_agent_loop(registry)

        self.assertEqual(result, "ok")
        sent = json.dumps(fake.call_args.args[1], ensure_ascii=False)
        self.assertNotIn("<task_notice>", sent)
        self.assertEqual(len(task_queue.drain_notifications()), 1)


if __name__ == "__main__":
    unittest.main()
