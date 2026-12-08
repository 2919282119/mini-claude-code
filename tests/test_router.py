"""模型路由：注册表、触发条件、统计更新、静态/动态路由与 agent_loop 接线的测试。"""

import json
import os
import unittest
from contextlib import contextmanager
from types import SimpleNamespace
from unittest import mock

from agent import agent as agent_module
from agent.agent import agent_loop
from agent.context import ContextManager
from agent.session import AgentState
from llm import router
from llm.call_llm import call_llm
from llm.model import DEFAULT_MODEL, MODELS
from tools.Tool import Tool
from tools.tool_registry import ToolRegistry


@contextmanager
def api_keys(**keys):
    """清掉真实 .env 里的模型 Key / BaseURL，只保留测试指定的，保证可控。"""
    env = {
        name: value
        for name, value in os.environ.items()
        if name not in (
            "GLM_API_KEY",
            "DEEPSEEK_API_KEY",
            "KIMI_API_KEY",
            "GLM_BASE_URL",
            "DEEPSEEK_BASE_URL",
            "KIMI_BASE_URL",
        )
    }
    env.update(keys)

    with mock.patch.dict(os.environ, env, clear=True):
        yield


def tool_call(call_id="c1", name="read_file", arguments='{"path": "a.py"}'):
    return SimpleNamespace(
        id=call_id,
        function=SimpleNamespace(name=name, arguments=arguments),
    )


def tool_message(call_id, result):
    return {
        "role": "tool",
        "tool_call_id": call_id,
        "content": json.dumps(result, ensure_ascii=False),
    }


def fake_context(used_tokens=100, context_window=128000):
    return SimpleNamespace(
        used_tokens=used_tokens,
        context_window=context_window,
    )


def assistant_tool_message(tool_calls):
    message = mock.Mock()
    message.content = None
    message.tool_calls = tool_calls
    message.model_dump.return_value = {
        "role": "assistant",
        "content": None,
        "tool_calls": [
            {
                "id": call.id,
                "type": "function",
                "function": {
                    "name": call.function.name,
                    "arguments": call.function.arguments,
                },
            }
            for call in tool_calls
        ],
    }
    return message


def assistant_message(content):
    message = mock.Mock()
    message.content = content
    message.tool_calls = None
    message.model_dump.return_value = {"role": "assistant", "content": content}
    return message


def response(message, prompt_tokens=100, completion_tokens=10):
    return mock.Mock(
        choices=[mock.Mock(message=message)],
        usage=mock.Mock(
            prompt_tokens=prompt_tokens, completion_tokens=completion_tokens
        ),
    )


class TestModelRegistry(unittest.TestCase):

    def test_default_model_registered(self):
        self.assertIn(DEFAULT_MODEL, MODELS)

    def test_route_targets_are_tool_capable(self):
        for model_key in router.ROUTE_MODELS.values():
            config = MODELS[model_key]

            self.assertTrue(config.supports_tools, model_key)
            self.assertTrue(config.api_key_env, model_key)
            self.assertTrue(config.base_url_env, model_key)
            # 判级标准直接来自 description，路由目标必须有描述
            self.assertTrue(config.description, model_key)

    def test_route_criteria_come_from_descriptions(self):
        for level, model_key in router.ROUTE_MODELS.items():
            self.assertEqual(
                router.ROUTE_CRITERIA[level], MODELS[model_key].description
            )

    def test_non_agent_model_not_routed(self):
        # glm-z1-flash 不支持工具调用，只能 /model 手动选择
        self.assertNotIn("glm-z1-flash", router.ROUTE_MODELS.values())
        self.assertFalse(MODELS["glm-z1-flash"].supports_tools)


class TestShouldRoute(unittest.TestCase):

    def test_default_state_does_not_route(self):
        self.assertFalse(router.should_route(AgentState("s1", [], ".")))

    def test_each_event_triggers(self):
        cases = (
            ("consecutive_failures", router.FAILURE_LIMIT),
            ("stagnation_count", router.STAGNATION_LIMIT),
            ("context_growth_ratio", router.CONTEXT_GROWTH_LIMIT),
            ("rounds_since_last_route", router.ROUTE_EVERY_ROUNDS),
        )

        for field, value in cases:
            with self.subTest(field=field):
                state = AgentState("s1", [], ".")
                setattr(state, field, value)
                self.assertTrue(router.should_route(state))


class TestRecordRound(unittest.TestCase):

    def setUp(self):
        self.state = AgentState("s1", [], ".")

    def test_consecutive_failures_count_and_reset(self):
        router.record_round(
            self.state, fake_context(), [tool_call("c1")],
            [tool_message("c1", {"error": "boom"})],
        )
        self.assertEqual(self.state.consecutive_failures, 1)

        router.record_round(
            self.state, fake_context(), [tool_call("c2")],
            [tool_message("c2", {"error": "boom"})],
        )
        self.assertEqual(self.state.consecutive_failures, 2)

        router.record_round(
            self.state, fake_context(), [tool_call("c3")],
            [tool_message("c3", {"ok": True})],
        )
        self.assertEqual(self.state.consecutive_failures, 0)

    def test_stagnation_on_identical_rounds(self):
        calls = [tool_call()]

        for _ in range(4):
            router.record_round(self.state, fake_context(), calls, [])

        self.assertEqual(self.state.stagnation_count, 3)
        self.assertTrue(router.should_route(self.state))

    def test_stagnation_resets_when_calls_change(self):
        router.record_round(
            self.state, fake_context(),
            [tool_call("c1", "read_file", '{"path": "a.py"}')], [],
        )
        router.record_round(
            self.state, fake_context(),
            [tool_call("c2", "read_file", '{"path": "a.py"}')], [],
        )
        self.assertEqual(self.state.stagnation_count, 1)

        router.record_round(
            self.state, fake_context(),
            [tool_call("c3", "read_file", '{"path": "b.py"}')], [],
        )
        self.assertEqual(self.state.stagnation_count, 0)

    def test_rounds_increment(self):
        router.record_round(self.state, fake_context(), [tool_call()], [])
        router.record_round(self.state, fake_context(), [tool_call()], [])

        self.assertEqual(self.state.rounds_since_last_route, 2)

    def test_growth_ratio_against_baseline(self):
        self.state.route_baseline_tokens = 100

        router.record_round(
            self.state, fake_context(used_tokens=160), [tool_call()], []
        )

        self.assertAlmostEqual(self.state.context_growth_ratio, 0.6)
        self.assertTrue(router.should_route(self.state))

    def test_baseline_initialized_on_first_round(self):
        router.record_round(
            self.state, fake_context(used_tokens=500), [tool_call()], []
        )

        self.assertEqual(self.state.route_baseline_tokens, 500)
        self.assertEqual(self.state.context_growth_ratio, 0.0)


class TestRouteStatic(unittest.TestCase):

    def setUp(self):
        self.state = AgentState("s1", [], ".", model="deepseek-flash")

    def test_switches_to_routed_model(self):
        self.state.consecutive_failures = 2
        self.state.rounds_since_last_route = 4

        with api_keys(GLM_API_KEY="test"), \
            mock.patch.object(router, "_ask_decision", return_value="standard"), \
            mock.patch("builtins.print") as fake_print:
            new_model = router.route_static(self.state, "帮我读一下 README")

        self.assertEqual(new_model, "glm-4.7-flash")
        self.assertEqual(self.state.model, "glm-4.7-flash")
        self.assertEqual(self.state.current_task, "帮我读一下 README")
        # 新 query 重置动态路由统计
        self.assertEqual(self.state.consecutive_failures, 0)
        self.assertEqual(self.state.rounds_since_last_route, 0)

        printed = " ".join(str(call) for call in fake_print.call_args_list)
        self.assertIn("模型路由", printed)

    def test_decision_failure_keeps_model(self):
        with mock.patch.object(
            router, "_ask_decision", side_effect=RuntimeError("no creds")
        ), mock.patch("builtins.print") as fake_print:
            self.assertIsNone(router.route_static(self.state, "任务"))

        self.assertEqual(self.state.model, "deepseek-flash")
        printed = " ".join(str(call) for call in fake_print.call_args_list)
        self.assertIn("失败", printed)

    def test_falls_back_when_preferred_key_missing(self):
        with api_keys(DEEPSEEK_API_KEY="test"), \
            mock.patch.object(router, "_ask_decision", return_value="standard"), \
            mock.patch("builtins.print") as fake_print:
            self.assertIsNone(router.route_static(self.state, "简单任务"))

        # standard 没配 Key → 回退 strong，与当前模型相同，不切换
        self.assertEqual(self.state.model, "deepseek-flash")
        printed = " ".join(str(call) for call in fake_print.call_args_list)
        self.assertIn("回退", printed)

    def test_fast_choice_switches_to_flash_model(self):
        with api_keys(GLM_API_KEY="test"), \
            mock.patch.object(router, "_ask_decision", return_value="fast"), \
            mock.patch("builtins.print"):
            new_model = router.route_static(self.state, "解释一下 Python 的 GIL")

        self.assertEqual(new_model, "glm-4-flash-250414")
        self.assertEqual(self.state.model, "glm-4-flash-250414")

    def test_invalid_choice_keeps_model(self):
        with mock.patch.object(router, "_ask_decision", return_value="bogus"), \
            mock.patch("builtins.print"):
            self.assertIsNone(router.route_static(self.state, "任务"))

        self.assertEqual(self.state.model, "deepseek-flash")


class TestMaybeRouteDynamic(unittest.TestCase):

    def setUp(self):
        self.state = AgentState(
            "s1", [], ".", model="glm-4.7-flash", current_task="修 bug"
        )
        self.state.consecutive_failures = router.FAILURE_LIMIT

    def test_below_threshold_does_not_ask(self):
        with mock.patch.object(router, "_ask_decision") as fake:
            self.assertFalse(
                router.maybe_route_dynamic(AgentState("s1", [], "."), fake_context())
            )

        fake.assert_not_called()

    def test_failures_trigger_upgrade(self):
        with api_keys(DEEPSEEK_API_KEY="test"), \
            mock.patch.object(
                router, "_ask_decision", return_value="strong"
            ) as fake, mock.patch("builtins.print"):
            changed = router.maybe_route_dynamic(self.state, fake_context())

        self.assertTrue(changed)
        self.assertEqual(self.state.model, "deepseek-flash")
        self.assertEqual(self.state.consecutive_failures, 0)
        self.assertEqual(self.state.rounds_since_last_route, 0)

        # 决策请求要带上触发原因与当前任务
        state_text = fake.call_args.args[0]
        self.assertIn("连续失败", state_text)
        self.assertIn("修 bug", state_text)

    def test_growth_triggers_with_context_reason(self):
        self.state.consecutive_failures = 0
        self.state.context_growth_ratio = router.CONTEXT_GROWTH_LIMIT

        with api_keys(DEEPSEEK_API_KEY="test"), \
            mock.patch.object(
                router, "_ask_decision", return_value="strong"
            ) as fake, mock.patch("builtins.print"):
            router.maybe_route_dynamic(self.state, fake_context())

        self.assertIn("上下文增长", fake.call_args.args[0])

    def test_same_model_choice_keeps_model_but_resets(self):
        with api_keys(GLM_API_KEY="test"), \
            mock.patch.object(router, "_ask_decision", return_value="standard"), \
            mock.patch("builtins.print"):
            changed = router.maybe_route_dynamic(self.state, fake_context())

        self.assertFalse(changed)
        self.assertEqual(self.state.model, "glm-4.7-flash")
        self.assertEqual(self.state.consecutive_failures, 0)

    def test_decision_error_keeps_model_and_backs_off(self):
        with mock.patch.object(
            router, "_ask_decision", side_effect=RuntimeError("boom")
        ), mock.patch("builtins.print") as fake_print:
            changed = router.maybe_route_dynamic(self.state, fake_context())

        self.assertFalse(changed)
        self.assertEqual(self.state.model, "glm-4.7-flash")
        # 失败也要清零，否则每一轮都会重试决策模型
        self.assertEqual(self.state.consecutive_failures, 0)
        self.assertEqual(self.state.rounds_since_last_route, 0)

        printed = " ".join(str(call) for call in fake_print.call_args_list)
        self.assertIn("失败", printed)


class TestAgentStateCompat(unittest.TestCase):

    def test_old_session_gets_routing_defaults(self):
        state = AgentState.from_dict({
            "session_id": "s1",
            "messages": [],
            "cwd": ".",
            "name": "旧会话",
            "model": "deepseek",
        })

        # 旧 key 已从注册表移除 → 回退到默认模型
        self.assertEqual(state.model, DEFAULT_MODEL)
        self.assertEqual(state.current_task, "")
        self.assertEqual(state.consecutive_failures, 0)
        self.assertEqual(state.stagnation_count, 0)
        self.assertEqual(state.context_growth_ratio, 0.0)
        self.assertEqual(state.rounds_since_last_route, 0)
        self.assertEqual(state.route_baseline_tokens, 0)


class TestCallLlm(unittest.TestCase):

    def test_non_tool_model_drops_tools(self):
        fake_client = mock.Mock()

        with api_keys(
            GLM_API_KEY="test", GLM_BASE_URL="https://glm.example/v1"
        ), mock.patch(
            "llm.call_llm.OpenAI", return_value=fake_client
        ) as fake_openai:
            call_llm(
                MODELS["glm-z1-flash"],
                [{"role": "user", "content": "1+1"}],
                tools=[{"type": "function"}],
            )

        fake_openai.assert_called_once_with(
            api_key="test",
            base_url="https://glm.example/v1",
        )
        kwargs = fake_client.chat.completions.create.call_args.kwargs
        self.assertNotIn("tools", kwargs)

    def test_tool_model_keeps_tools(self):
        fake_client = mock.Mock()

        with api_keys(
            DEEPSEEK_API_KEY="test",
            DEEPSEEK_BASE_URL="https://ds.example/v1",
        ), mock.patch("llm.call_llm.OpenAI", return_value=fake_client):
            call_llm(
                MODELS["deepseek-flash"],
                [{"role": "user", "content": "hi"}],
                tools=[{"type": "function"}],
            )

        kwargs = fake_client.chat.completions.create.call_args.kwargs
        self.assertEqual(kwargs["tools"], [{"type": "function"}])


class TestPickFallback(unittest.TestCase):

    def test_fast_falls_to_standard(self):
        with api_keys(GLM_API_KEY="test"):
            self.assertEqual(
                router.pick_fallback(
                    "glm-4-flash-250414", {"glm-4-flash-250414"}
                ),
                "glm-4.7-flash",
            )

    def test_standard_falls_to_paid(self):
        with api_keys(GLM_API_KEY="test", DEEPSEEK_API_KEY="test"):
            self.assertEqual(
                router.pick_fallback("glm-4.7-flash", {"glm-4.7-flash"}),
                "deepseek-flash",
            )

    def test_standard_never_falls_to_fast(self):
        # 工具任务不能降级到无法自主调用工具的 fast
        with api_keys(GLM_API_KEY="test"):
            self.assertIsNone(
                router.pick_fallback("glm-4.7-flash", {"glm-4.7-flash"})
            )

    def test_skips_unconfigured_models(self):
        with api_keys():
            self.assertIsNone(router.pick_fallback("glm-4.7-flash", set()))

    def test_manual_model_falls_back_to_strong_first(self):
        with api_keys(KIMI_API_KEY="k", DEEPSEEK_API_KEY="d"):
            self.assertEqual(
                router.pick_fallback("kimi", {"kimi"}), "deepseek-flash"
            )

    def test_kimi_used_as_last_resort(self):
        with api_keys(KIMI_API_KEY="k"):
            self.assertEqual(
                router.pick_fallback(
                    "glm-4.7-flash", {"glm-4.7-flash", "deepseek-flash"}
                ),
                "kimi",
            )


class TestAgentLoopFallback(unittest.TestCase):

    def _run(self, side_effect, model="glm-4.7-flash"):
        state = AgentState(
            "s1", [{"role": "user", "content": "hi"}], ".", model=model
        )
        context_manager = ContextManager(MODELS[model].context_window)

        with mock.patch.object(
            agent_module, "call_llm", side_effect=side_effect
        ) as fake, \
            api_keys(GLM_API_KEY="test", DEEPSEEK_API_KEY="test"), \
            mock.patch("builtins.print"):
            answer = agent_loop(
                state,
                ToolRegistry(),
                context_manager,
                verbose=False,
                permission_mode="auto",
            )

        return state, context_manager, fake, answer

    def test_switches_model_and_retries_when_call_fails(self):
        state, context_manager, fake, answer = self._run([
            RuntimeError("429 该模型当前访问量过大"),
            response(assistant_message("好的")),
        ])

        self.assertEqual(answer, "好的")
        self.assertEqual(fake.call_count, 2)
        self.assertEqual(state.model, "deepseek-flash")
        # 回退之后上下文窗口跟着新模型走
        self.assertEqual(
            context_manager.context_window,
            MODELS["deepseek-flash"].context_window,
        )

    def test_returns_error_message_when_all_models_fail(self):
        state, _context_manager, fake, answer = self._run(
            RuntimeError("429 该模型当前访问量过大")
        )

        # glm-4.7 → deepseek 各试一次（kimi 未配置 Key）
        self.assertEqual(fake.call_count, 2)
        self.assertIn("所有可用模型均调用失败", answer)
        self.assertIn("429", answer)
        self.assertEqual(state.model, "deepseek-flash")


class TestAgentLoopRouting(unittest.TestCase):

    def _run_loop(self, enable_routing):
        registry = ToolRegistry()
        registry.register(
            Tool(
                name="boom",
                description="测试工具",
                parameters={"type": "object", "properties": {}},
                function=lambda: {"error": "boom"},
            )
        )

        responses = [
            response(assistant_tool_message([tool_call("c1", "boom", "{}")])),
            response(assistant_tool_message([tool_call("c2", "boom", "{}")])),
            response(assistant_message("完成")),
        ]

        state = AgentState("s1", [{"role": "user", "content": "做个任务"}], ".")
        context_manager = ContextManager(MODELS[state.model].context_window)

        with mock.patch.object(agent_module, "call_llm", side_effect=responses), \
            mock.patch.object(
                router, "_ask_decision", return_value="standard"
            ) as fake, \
            api_keys(GLM_API_KEY="test"), \
            mock.patch("builtins.print"):
            answer = agent_loop(
                state,
                registry,
                context_manager,
                verbose=False,
                permission_mode="auto",
                enable_routing=enable_routing,
            )

        return state, context_manager, fake, answer

    def test_routing_disabled_never_asks_decision(self):
        state, _context_manager, fake, answer = self._run_loop(
            enable_routing=False
        )

        self.assertEqual(answer, "完成")
        fake.assert_not_called()
        self.assertEqual(state.model, DEFAULT_MODEL)

    def test_consecutive_failures_trigger_reroute(self):
        state, context_manager, fake, answer = self._run_loop(
            enable_routing=True
        )

        self.assertEqual(answer, "完成")
        # 两轮工具失败之后、结束之前只询问一次决策模型
        fake.assert_called_once()

        self.assertEqual(state.model, "glm-4.7-flash")
        # 切换后上下文窗口跟着新模型走
        self.assertEqual(
            context_manager.context_window,
            MODELS["glm-4.7-flash"].context_window,
        )
        # 触发后统计清零
        self.assertEqual(state.consecutive_failures, 0)
        self.assertEqual(state.rounds_since_last_route, 0)


if __name__ == "__main__":
    unittest.main()
