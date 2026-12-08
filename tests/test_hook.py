"""Hook 注册/触发机制与三处挂载点的测试。"""

import json
import unittest
from types import SimpleNamespace
from unittest import mock

import main as main_module
from agent import agent as agent_module
from agent.agent import agent_loop
from agent.session import AgentState
from hooks import console as console_hooks
from hooks import prompt as prompt_hooks
from infra import hook
from infra.hook import HookType, registerHook, triggerHook
from tools.Tool import Tool
from tools.tool_registry import ToolRegistry


class HookClearingTestCase(unittest.TestCase):

    def setUp(self):
        hook._HOOKS.clear()
        self.addCleanup(hook._HOOKS.clear)


class TestTriggerHook(HookClearingTestCase):

    def test_callbacks_receive_args_in_registration_order(self):
        calls = []

        registerHook(HookType.useInputQuery, lambda *a: calls.append(("first", a)))
        registerHook(HookType.useInputQuery, lambda *a: calls.append(("second", a)))

        triggerHook(HookType.useInputQuery, "state", "hello")

        self.assertEqual(
            calls,
            [("first", ("state", "hello")), ("second", ("state", "hello"))],
        )

    def test_returning_false_vetoes_and_stops_later_callbacks(self):
        calls = []

        registerHook(HookType.usePreToolCall, lambda *a: False)
        registerHook(HookType.usePreToolCall, lambda *a: calls.append("late"))

        self.assertIs(triggerHook(HookType.usePreToolCall, "bash", {}), False)
        self.assertEqual(calls, [])

    def test_falsy_values_other_than_false_do_not_veto(self):
        registerHook(HookType.usePreToolCall, lambda *a: None)
        registerHook(HookType.usePreToolCall, lambda *a: 0)

        self.assertIsNot(triggerHook(HookType.usePreToolCall, "bash", {}), False)

    def test_callback_exception_is_swallowed_and_later_hooks_still_run(self):
        calls = []

        def boom(*_):
            raise RuntimeError("bad hook")

        registerHook(HookType.usePreToolCall, boom)
        registerHook(HookType.usePreToolCall, lambda *a: calls.append("ok"))

        with mock.patch("builtins.print") as fake_print:
            result = triggerHook(HookType.usePreToolCall, "bash", {})

        self.assertIsNot(result, False)
        self.assertEqual(calls, ["ok"])
        self.assertIn("bad hook", fake_print.call_args.args[0])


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


def _responses(tool_name):
    return [
        mock.Mock(
            choices=[
                mock.Mock(message=_assistant_tool_message([_tool_call("c1", tool_name)]))
            ]
        ),
        mock.Mock(choices=[mock.Mock(message=_assistant_message("完成"))]),
    ]


def _run_loop(registry, responses):
    state = AgentState(
        session_id="s1",
        messages=[{"role": "user", "content": "开始"}],
        cwd=".",
    )

    with mock.patch.object(
        agent_module, "call_llm", side_effect=responses
    ) as fake_call_llm:
        result = agent_loop(
            state, registry, mock.Mock(), verbose=False, permission_mode="auto"
        )

    return state, result, fake_call_llm


def _tool_content(state, call_id):
    for item in state.messages:
        if item.get("role") == "tool" and item.get("tool_call_id") == call_id:
            return json.loads(item["content"])

    return None


def _registry_with_tool(function):
    registry = ToolRegistry()
    registry.register(
        Tool(
            name="danger",
            description="测试工具",
            parameters={"type": "object", "properties": {}},
            function=function,
        )
    )
    return registry


class TestPreToolCall(HookClearingTestCase):

    def test_veto_skips_execution_even_in_auto_mode(self):
        executed = []
        seen = []
        registry = _registry_with_tool(lambda: executed.append(1))

        def veto(tool_name, arguments, verbose):
            seen.append((tool_name, arguments))
            return False

        registerHook(HookType.usePreToolCall, veto)

        state, result, fake = _run_loop(registry, _responses("danger"))

        self.assertEqual(seen, [("danger", {})])
        self.assertEqual(executed, [])
        self.assertEqual(
            _tool_content(state, "c1"),
            {"error": "钩子否决了工具调用: danger"},
        )
        self.assertEqual(result, "完成")
        self.assertEqual(fake.call_count, 2)


class TestPostToolCall(HookClearingTestCase):

    def test_pre_and_post_hooks_wrap_the_execution(self):
        events = []

        def tool_function():
            events.append("exec")
            return {}

        registry = _registry_with_tool(tool_function)

        registerHook(HookType.usePreToolCall, lambda *a: events.append("pre"))
        registerHook(HookType.usePostToolCall, lambda *a: events.append("post"))

        _run_loop(registry, _responses("danger"))

        self.assertEqual(events, ["pre", "exec", "post"])

    def test_post_hook_can_rewrite_the_result(self):
        registry = _registry_with_tool(lambda: {"value": 1})

        def double(tool_name, arguments, result):
            result["value"] *= 2

        registerHook(HookType.usePostToolCall, double)

        state, result, fake = _run_loop(registry, _responses("danger"))

        self.assertEqual(_tool_content(state, "c1"), {"value": 2})


class TestUserPromptSubmit(HookClearingTestCase):

    def _run_repl(self, inputs):
        state = AgentState(session_id="s1", messages=[], cwd=".")
        session_manager = mock.Mock()
        pending = iter(inputs)

        def fake_input(prompt=""):
            item = next(pending)

            if isinstance(item, BaseException):
                raise item

            return item

        with mock.patch("builtins.input", side_effect=fake_input), \
            mock.patch.object(
                main_module, "agent_loop", return_value="答复"
            ) as fake_loop, \
            mock.patch("builtins.print"):
            main_module.run_repl(
                state, session_manager, mock.Mock(), mock.Mock(), mock.Mock()
            )

        return state, fake_loop

    def test_fires_with_state_and_user_input(self):
        seen = []
        registerHook(HookType.useInputQuery, lambda state, text: seen.append((state, text)))

        state, fake_loop = self._run_repl(["帮我看看代码", EOFError()])

        self.assertEqual(seen, [(state, "帮我看看代码")])
        self.assertEqual(state.messages[0], {"role": "user", "content": "帮我看看代码"})
        self.assertEqual(fake_loop.call_count, 1)

    def test_not_fired_for_slash_commands(self):
        calls = []
        registerHook(HookType.useInputQuery, lambda *a: calls.append(a))

        _state, fake_loop = self._run_repl(["/help", EOFError()])

        self.assertEqual(calls, [])
        self.assertEqual(fake_loop.call_count, 0)


class TestPromptContextHook(HookClearingTestCase):

    def test_appends_cc_md_and_memory_to_system_parts(self):
        memory_manager = mock.Mock()
        memory_manager.format_for_prompt.return_value = "记忆内容"
        ctx = {"system_parts": ["base"], "memory_manager": memory_manager}

        with mock.patch.object(
            prompt_hooks, "load_cc_md", return_value="CC 内容"
        ):
            prompt_hooks.prompt_context_hook(ctx)

        self.assertEqual(ctx["system_parts"], ["base", "CC 内容", "\n\n记忆内容"])

    def test_skips_memory_without_manager_or_empty_memory(self):
        empty_memory = mock.Mock()
        empty_memory.format_for_prompt.return_value = ""

        for memory_manager in (None, empty_memory):
            ctx = {"system_parts": ["base"], "memory_manager": memory_manager}

            with mock.patch.object(
                prompt_hooks, "load_cc_md", return_value=""
            ):
                prompt_hooks.prompt_context_hook(ctx)

            self.assertEqual(ctx["system_parts"], ["base", ""])

    def test_agent_loop_sends_hook_assembled_system_prompt(self):
        def add_context(ctx):
            ctx["system_parts"].append(" | extra")

        registerHook(HookType.useBeforeLlmCall, add_context)

        _state, _result, fake = _run_loop(
            _registry_with_tool(lambda: {}),
            [mock.Mock(choices=[mock.Mock(message=_assistant_message("ok"))])],
        )

        system_message = fake.call_args.args[1][0]
        self.assertEqual(system_message["role"], "system")
        self.assertTrue(system_message["content"].endswith(" | extra"))


class TestPrintToolCallHook(HookClearingTestCase):

    def test_prints_only_when_verbose(self):
        with mock.patch("builtins.print") as fake_print:
            console_hooks.print_tool_call("bash", {"command": "ls"}, True)

        self.assertEqual(fake_print.call_count, 2)

        with mock.patch("builtins.print") as quiet_print:
            console_hooks.print_tool_call("bash", {"command": "ls"}, False)

        quiet_print.assert_not_called()


if __name__ == "__main__":
    unittest.main()
