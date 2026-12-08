"""todo_write 工具与 nag reminder 的测试。"""

import json
import unittest
from types import SimpleNamespace
from unittest import mock

from agent import agent as agent_module
from agent.agent import agent_loop
from agent.session import AgentState
from hooks import todo as todo_hooks
from infra import hook
from infra.hook import HookType, registerHook
from tools.Tool import Tool
from tools.local.usual import todo_write as todo_module
from tools.local.usual.run_subagent import create_subagent_registry
from tools.setup import tools_setup
from tools.tool_registry import ToolRegistry

REMINDER = "<reminder>Update your todos.</reminder>"


def _tool_call(call_id, name, arguments="{}"):
    return SimpleNamespace(
        id=call_id,
        function=SimpleNamespace(name=name, arguments=arguments),
    )


def _assistant_message(tool_calls=None, content=None):
    message = mock.Mock()
    message.content = content
    message.tool_calls = tool_calls
    message.model_dump.return_value = {
        "role": "assistant",
        "content": content,
        "tool_calls": [
            {
                "id": tool_call.id,
                "type": "function",
                "function": {
                    "name": tool_call.function.name,
                    "arguments": tool_call.function.arguments,
                },
            }
            for tool_call in (tool_calls or [])
        ],
    }
    return message


def _stub_tool(name):
    return Tool(
        name=name,
        description="测试工具",
        parameters={"type": "object", "properties": {}},
        function=lambda: None,
    )


class TodoWriteToolTestCase(unittest.TestCase):

    def setUp(self):
        todo_module.CURRENT_TODOS = []
        self.addCleanup(lambda: setattr(todo_module, "CURRENT_TODOS", []))

    def test_replaces_list_and_returns_count(self):
        todos = [
            {"content": "写测试", "status": "pending"},
            {"content": "改循环", "status": "in_progress"},
        ]

        with mock.patch("builtins.print"):
            result = todo_module.todo_write(todos)

        self.assertEqual(result, "Updated 2 tasks")
        self.assertEqual(todo_module.CURRENT_TODOS, todos)

    def test_prints_checklist_with_icons(self):
        with mock.patch("builtins.print") as fake_print:
            todo_module.todo_write(
                [
                    {"content": "读代码", "status": "completed"},
                    {"content": "改循环", "status": "in_progress"},
                    {"content": "写测试", "status": "pending"},
                ]
            )

        printed = fake_print.call_args.args[0]
        self.assertIn("## Current Tasks", printed)
        self.assertIn("[✓] 读代码", printed)
        self.assertIn("[▸] 改循环", printed)
        self.assertIn("[ ] 写测试", printed)


class TestWiring(unittest.TestCase):

    def test_tools_setup_registers_todo_write(self):
        registry = tools_setup()
        self.assertIsNotNone(registry.get("todo_write"))

    def test_subagent_registry_excludes_todo_write(self):
        registry = ToolRegistry()
        registry.register(todo_module.todo_write_tool)
        registry.register(_stub_tool("run_subagent"))
        registry.register(_stub_tool("read_file"))

        names = {tool.name for tool in create_subagent_registry(registry).all()}

        self.assertNotIn("todo_write", names)
        self.assertIn("read_file", names)


class TestTodoReminder(unittest.TestCase):

    def setUp(self):
        todo_module.CURRENT_TODOS = []
        self.addCleanup(lambda: setattr(todo_module, "CURRENT_TODOS", []))

        todo_hooks._rounds_since_todo = 0
        self.addCleanup(lambda: setattr(todo_hooks, "_rounds_since_todo", 0))

        hook._HOOKS.clear()
        self.addCleanup(hook._HOOKS.clear)
        registerHook(HookType.useBeforeLlmCall, todo_hooks.todo_reminder_hook)
        registerHook(HookType.usePostLlmCall, todo_hooks.todo_round_tracker)

    def make_registry(self, with_todo_tool):
        registry = ToolRegistry()
        registry.register(_stub_tool("noop"))

        if with_todo_tool:
            registry.register(todo_module.todo_write_tool)

        return registry

    def run_loop(self, responses, registry):
        state = AgentState(
            session_id="s1",
            messages=[{"role": "user", "content": "开始"}],
            cwd=".",
        )

        with mock.patch.object(
            agent_module,
            "call_llm",
            side_effect=[
                mock.Mock(choices=[mock.Mock(message=m)]) for m in responses
            ],
        ) as fake_call_llm, mock.patch("builtins.print"):
            result = agent_loop(state, registry, mock.Mock(), verbose=False)

        return state, result, fake_call_llm

    def test_reminder_injected_after_three_rounds_without_todo_write(self):
        responses = [
            _assistant_message(tool_calls=[_tool_call(f"c{i}", "noop")])
            for i in range(3)
        ] + [_assistant_message(content="完成")]

        state, result, fake = self.run_loop(responses, self.make_registry(True))

        self.assertEqual(result, "完成")
        self.assertEqual(fake.call_count, 4)

        for call in fake.call_args_list[:3]:
            self.assertNotIn(REMINDER, json.dumps(call.args[1], ensure_ascii=False))
        self.assertIn(
            REMINDER,
            json.dumps(fake.call_args_list[3].args[1], ensure_ascii=False),
        )

    def test_todo_write_call_resets_the_counter(self):
        todo_arguments = json.dumps(
            {"todos": [{"content": "步骤", "status": "pending"}]}
        )
        responses = [
            _assistant_message(tool_calls=[_tool_call("a", "noop")]),
            _assistant_message(tool_calls=[_tool_call("b", "noop")]),
            _assistant_message(
                tool_calls=[_tool_call("c", "todo_write", todo_arguments)]
            ),
            _assistant_message(tool_calls=[_tool_call("d", "noop")]),
            _assistant_message(tool_calls=[_tool_call("e", "noop")]),
            _assistant_message(tool_calls=[_tool_call("f", "noop")]),
            _assistant_message(content="完成"),
        ]

        state, result, fake = self.run_loop(responses, self.make_registry(True))

        self.assertEqual(result, "完成")
        self.assertEqual(fake.call_count, 7)

        # 第 3 轮的 todo_write 把计数清零，前 6 次调用都不该有 reminder
        for call in fake.call_args_list[:6]:
            self.assertNotIn(REMINDER, json.dumps(call.args[1], ensure_ascii=False))

        # 之后又连续 3 轮 noop，第 7 次调用前才出现
        self.assertIn(
            REMINDER,
            json.dumps(fake.call_args_list[6].args[1], ensure_ascii=False),
        )

    def test_no_reminder_when_registry_lacks_todo_tool(self):
        responses = [
            _assistant_message(tool_calls=[_tool_call(f"c{i}", "noop")])
            for i in range(4)
        ] + [_assistant_message(content="完成")]

        state, result, fake = self.run_loop(responses, self.make_registry(False))

        for call in fake.call_args_list:
            self.assertNotIn(REMINDER, json.dumps(call.args[1], ensure_ascii=False))

    def test_counter_ignores_loops_without_todo_tool(self):
        """子 Agent 的循环也走全局钩子，但没有 todo_write 时不能污染计数。"""
        responses = [
            _assistant_message(tool_calls=[_tool_call(f"c{i}", "noop")])
            for i in range(4)
        ] + [_assistant_message(content="完成")]

        self.run_loop(responses, self.make_registry(False))

        self.assertEqual(todo_hooks._rounds_since_todo, 0)


if __name__ == "__main__":
    unittest.main()
