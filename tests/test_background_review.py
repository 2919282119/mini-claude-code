"""后台反思：计数、触发、快照、白名单、执行与异常隔离的测试。"""

import json
import tempfile
import time
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

import main as main_module
from agent import agent as agent_module
from agent import background_review
from agent.agent import agent_loop
from agent.context import ContextManager
from agent.session import AgentState
from hooks import review as review_hooks
from infra import hook
from infra.hook import HookType, registerHook
from tools.Tool import Tool
from tools.tool_registry import ToolRegistry


def _wait_for(predicate, timeout=15.0):
    deadline = time.monotonic() + timeout

    while time.monotonic() < deadline:
        if predicate():
            return True
        time.sleep(0.02)

    return False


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


def _response(message, prompt_tokens=100, completion_tokens=10):
    return mock.Mock(
        choices=[mock.Mock(message=message)],
        usage=mock.Mock(
            prompt_tokens=prompt_tokens, completion_tokens=completion_tokens
        ),
    )


class BackgroundReviewTestCase(unittest.TestCase):

    def setUp(self):
        background_review.clear()
        self.addCleanup(background_review.clear)

        hook._HOOKS.clear()
        self.addCleanup(hook._HOOKS.clear)

        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.log_path = Path(tmp.name) / "review.log"

    def make_registry(self):
        registry = ToolRegistry()

        for name in (
            "run_subagent",
            "save_memory",
            "load_skill",
            "create_or_edit_skill",
            "todo_write",
            "run_task",
            "bash",
        ):
            registry.register(_stub_tool(name))

        return registry


class TestCountHooks(BackgroundReviewTestCase):

    def test_tool_round_counter_only_counts_main_loop(self):
        message = mock.Mock(tool_calls=[mock.Mock()])

        review_hooks.count_tool_round(message, {"registry": self.make_registry()})
        self.assertEqual(background_review._round_counter, 1)

        # 子 Agent / Review 的注册表没有 run_subagent，不计数
        review_hooks.count_tool_round(message, {"registry": ToolRegistry()})
        self.assertEqual(background_review._round_counter, 1)

    def test_final_answer_round_does_not_count(self):
        message = mock.Mock(tool_calls=None)

        review_hooks.count_tool_round(message, {"registry": self.make_registry()})

        self.assertEqual(background_review._round_counter, 0)

    def test_user_turn_counter(self):
        state = AgentState("s1", [], ".")

        review_hooks.count_user_turn(state, "你好")
        review_hooks.count_user_turn(state, "继续")

        self.assertEqual(background_review._turn_counter, 2)


class TestTrigger(BackgroundReviewTestCase):

    def test_below_threshold_does_not_trigger(self):
        background_review._turn_counter = (
            background_review.MEMORY_REVIEW_EVERY_TURNS - 1
        )
        background_review._round_counter = (
            background_review.SKILL_REVIEW_EVERY_ROUNDS - 1
        )

        with mock.patch.object(background_review, "_run_review") as fake:
            triggered = background_review.maybe_trigger(
                AgentState("s1", [], "."), self.make_registry()
            )

        self.assertFalse(triggered)
        fake.assert_not_called()

    def test_memory_trigger_resets_turn_counter_only(self):
        background_review._turn_counter = background_review.MEMORY_REVIEW_EVERY_TURNS
        background_review._round_counter = (
            background_review.SKILL_REVIEW_EVERY_ROUNDS - 1
        )

        with mock.patch.object(background_review, "_run_review") as fake:
            self.assertTrue(
                background_review.maybe_trigger(
                    AgentState("s1", [], "."), self.make_registry()
                )
            )
            self.assertTrue(_wait_for(lambda: fake.called))

        self.assertEqual(fake.call_args.args[0], "memory")
        self.assertEqual(background_review._turn_counter, 0)
        self.assertEqual(
            background_review._round_counter,
            background_review.SKILL_REVIEW_EVERY_ROUNDS - 1,
        )

    def test_skill_trigger_resets_round_counter_only(self):
        background_review._turn_counter = (
            background_review.MEMORY_REVIEW_EVERY_TURNS - 1
        )
        background_review._round_counter = background_review.SKILL_REVIEW_EVERY_ROUNDS

        with mock.patch.object(background_review, "_run_review") as fake:
            self.assertTrue(
                background_review.maybe_trigger(
                    AgentState("s1", [], "."), self.make_registry()
                )
            )
            self.assertTrue(_wait_for(lambda: fake.called))

        self.assertEqual(fake.call_args.args[0], "skill")
        self.assertEqual(
            background_review._turn_counter,
            background_review.MEMORY_REVIEW_EVERY_TURNS - 1,
        )
        self.assertEqual(background_review._round_counter, 0)

    def test_combined_trigger_when_both_due(self):
        background_review._turn_counter = background_review.MEMORY_REVIEW_EVERY_TURNS
        background_review._round_counter = background_review.SKILL_REVIEW_EVERY_ROUNDS

        with mock.patch.object(background_review, "_run_review") as fake:
            self.assertTrue(
                background_review.maybe_trigger(
                    AgentState("s1", [], "."), self.make_registry()
                )
            )
            self.assertTrue(_wait_for(lambda: fake.called))

        self.assertEqual(fake.call_args.args[0], "combined")
        self.assertEqual(background_review._turn_counter, 0)
        self.assertEqual(background_review._round_counter, 0)

    def test_trigger_skipped_while_review_running(self):
        background_review._running = True
        background_review._turn_counter = background_review.MEMORY_REVIEW_EVERY_TURNS

        with mock.patch.object(background_review, "_run_review") as fake:
            triggered = background_review.maybe_trigger(
                AgentState("s1", [], "."), self.make_registry()
            )

        self.assertFalse(triggered)
        fake.assert_not_called()
        # 不重置，下一轮末重试
        self.assertEqual(
            background_review._turn_counter,
            background_review.MEMORY_REVIEW_EVERY_TURNS,
        )

    def test_review_receives_model_cwd_and_registry(self):
        state = AgentState(
            "s1", [{"role": "user", "content": "任务"}], ".", model="deepseek-flash"
        )
        registry = self.make_registry()
        background_review._turn_counter = background_review.MEMORY_REVIEW_EVERY_TURNS

        with mock.patch.object(background_review, "_run_review") as fake:
            self.assertTrue(background_review.maybe_trigger(state, registry, "mem"))
            self.assertTrue(_wait_for(lambda: fake.called))

        args = fake.call_args.args
        self.assertEqual(args[1], [{"role": "user", "content": "任务"}])
        self.assertEqual(args[2], "deepseek-flash")
        self.assertEqual(args[3], ".")
        self.assertIs(args[4], registry)
        self.assertEqual(args[5], "mem")


class TestSnapshot(BackgroundReviewTestCase):

    def test_snapshot_is_delta_and_isolated(self):
        state = AgentState(
            "s1",
            [
                {"role": "user", "content": "第一轮"},
                {"role": "assistant", "content": "第一答"},
            ],
            ".",
        )
        registry = self.make_registry()

        with mock.patch.object(background_review, "_run_review") as fake:
            background_review._turn_counter = background_review.MEMORY_REVIEW_EVERY_TURNS
            self.assertTrue(background_review.maybe_trigger(state, registry))
            self.assertTrue(_wait_for(lambda: fake.call_count == 1))
            self.assertEqual(len(fake.call_args.args[1]), 2)

            # 模拟上一轮反思已结束，主会话继续
            background_review._running = False
            state.messages.extend([
                {"role": "user", "content": "第二轮"},
                {"role": "assistant", "content": "第二答"},
            ])
            background_review._turn_counter = background_review.MEMORY_REVIEW_EVERY_TURNS
            self.assertTrue(background_review.maybe_trigger(state, registry))
            self.assertTrue(_wait_for(lambda: fake.call_count == 2))

            second_snapshot = fake.call_args.args[1]

        self.assertEqual(
            [m["content"] for m in second_snapshot], ["第二轮", "第二答"]
        )

        # 深拷贝隔离：触发后主会话再变也不影响快照
        state.messages[2]["content"] = "被主会话修改"
        self.assertEqual(second_snapshot[0]["content"], "第二轮")

    def test_snapshot_resets_when_messages_shrink(self):
        state = AgentState(
            "s1",
            [{"role": "user", "content": f"m{i}"} for i in range(5)],
            ".",
        )
        background_review._reviewed_count = 5

        # compact//clear 会把 messages 重写变短，水位线失效
        state.messages[:] = [
            {"role": "user", "content": "摘要"},
            {"role": "user", "content": "最近"},
        ]

        snapshot = background_review._take_snapshot(state.messages)

        self.assertEqual(
            [m["content"] for m in snapshot], ["摘要", "最近"]
        )

    def test_snapshot_truncates_long_content(self):
        messages = [
            {"role": "tool", "tool_call_id": "c1", "content": "x" * 10_000}
        ]

        snapshot = background_review._take_snapshot(messages)

        self.assertLess(
            len(snapshot[0]["content"]),
            background_review.MAX_CONTENT_CHARS + 10,
        )
        self.assertIn("截断", snapshot[0]["content"])

    def test_snapshot_keeps_recent_messages_within_budget(self):
        messages = [{"role": "user", "content": "y" * 4000} for _ in range(50)]

        snapshot = background_review._take_snapshot(messages)

        self.assertLess(len(snapshot), 50)
        self.assertEqual(snapshot[-1]["content"], messages[-1]["content"])


class TestReviewRegistry(BackgroundReviewTestCase):

    def test_whitelist_by_review_type(self):
        registry = self.make_registry()

        def names(review_type):
            return {
                tool.name
                for tool in background_review._build_review_registry(
                    registry, review_type
                ).all()
            }

        self.assertEqual(names("memory"), {"save_memory"})
        self.assertEqual(names("skill"), {"load_skill", "create_or_edit_skill"})
        self.assertEqual(
            names("combined"),
            {"save_memory", "load_skill", "create_or_edit_skill"},
        )

        # 关键不变量：主循环专属工具绝不能进评审注册表
        for review_type in ("memory", "skill", "combined"):
            for forbidden in ("run_subagent", "todo_write", "run_task", "bash"):
                self.assertNotIn(forbidden, names(review_type))


class TestSummarizeChanges(BackgroundReviewTestCase):

    def _messages(self, call_id, tool_name, arguments, result):
        return [
            {
                "role": "assistant",
                "content": None,
                "tool_calls": [
                    {
                        "id": call_id,
                        "type": "function",
                        "function": {
                            "name": tool_name,
                            "arguments": json.dumps(arguments),
                        },
                    }
                ],
            },
            {
                "role": "tool",
                "tool_call_id": call_id,
                "content": json.dumps(result, ensure_ascii=False),
            },
        ]

    def test_reports_saved_memory(self):
        messages = self._messages(
            "c1", "save_memory", {"content": "x"}, {"saved": True}
        )

        self.assertEqual(
            background_review._summarize_changes(messages), "保存了 1 条记忆"
        )

    def test_ignores_duplicate_memory(self):
        messages = self._messages(
            "c1", "save_memory", {"content": "x"}, {"saved": False}
        )

        self.assertEqual(background_review._summarize_changes(messages), "")

    def test_reports_created_and_updated_skills(self):
        messages = self._messages(
            "c1",
            "create_or_edit_skill",
            {"name": "demo", "content": "..."},
            "Skill 创建成功: demo",
        ) + self._messages(
            "c2",
            "create_or_edit_skill",
            {"name": "other", "content": "..."},
            "Skill 修改成功: other",
        )

        self.assertEqual(
            background_review._summarize_changes(messages),
            "创建技能 demo；更新技能 other",
        )

    def test_ignores_failed_results(self):
        messages = self._messages(
            "c1",
            "create_or_edit_skill",
            {"name": "demo", "content": "..."},
            {"error": "未知工具: create_or_edit_skill"},
        )

        self.assertEqual(background_review._summarize_changes(messages), "")


class TestReviewExecution(BackgroundReviewTestCase):

    def test_memory_review_runs_and_saves_memory(self):
        saved = []
        registry = ToolRegistry()
        registry.register(
            Tool(
                name="save_memory",
                description="测试工具",
                parameters={"type": "object", "properties": {}},
                function=lambda content: saved.append(content) or {"saved": True},
            )
        )
        registry.register(_stub_tool("run_subagent"))

        # 评审循环里也会触发全局计数钩子，必须被注册表 gate 挡住（防递归/污染）
        registerHook(HookType.usePostLlmCall, review_hooks.count_tool_round)

        responses = [
            _response(_assistant_tool_message([
                _tool_call(
                    "c1",
                    "save_memory",
                    json.dumps({"content": "项目使用 unittest"}),
                )
            ])),
            _response(_assistant_message("已保存 1 条记忆")),
        ]

        state = AgentState("s1", [{"role": "user", "content": "帮我配置项目"}], ".")
        background_review._turn_counter = background_review.MEMORY_REVIEW_EVERY_TURNS

        with mock.patch.object(agent_module, "call_llm", side_effect=responses), \
            mock.patch.object(background_review, "LOG_PATH", self.log_path), \
            mock.patch("builtins.print") as fake_print:
            self.assertTrue(background_review.maybe_trigger(state, registry))
            self.assertTrue(
                _wait_for(lambda: background_review._running is False)
            )

        self.assertEqual(saved, ["项目使用 unittest"])
        self.assertEqual(background_review._round_counter, 0)

        # 有实际写入时必须给终端提示
        printed = " ".join(str(call) for call in fake_print.call_args_list)
        self.assertIn("后台反思", printed)
        self.assertIn("保存了 1 条记忆", printed)

        log_text = self.log_path.read_text(encoding="utf-8")
        self.assertIn("[memory] 完成", log_text)
        self.assertIn("save_memory", log_text)
        self.assertIn("变更=保存了 1 条记忆", log_text)

    def test_review_error_is_logged_not_raised(self):
        state = AgentState("s1", [{"role": "user", "content": "x"}], ".")
        background_review._turn_counter = background_review.MEMORY_REVIEW_EVERY_TURNS

        # 用 agent_loop 直接抛异常验证反思线程的隔离与日志
        # （call_llm 的异常现在会被 agent_loop 的模型回退接住，见 test_router）
        with mock.patch.object(
            background_review, "agent_loop", side_effect=RuntimeError("boom")
        ), mock.patch.object(background_review, "LOG_PATH", self.log_path):
            self.assertTrue(
                background_review.maybe_trigger(state, self.make_registry())
            )
            self.assertTrue(
                _wait_for(lambda: background_review._running is False)
            )

        log_text = self.log_path.read_text(encoding="utf-8")
        self.assertIn("异常", log_text)
        self.assertIn("RuntimeError", log_text)


class TestAgentLoopMaxLoop(BackgroundReviewTestCase):

    def test_agent_loop_honors_max_loop_cnt(self):
        registry = ToolRegistry()
        registry.register(_stub_tool("noop"))

        responses = [
            _response(_assistant_tool_message([_tool_call("c1", "noop")]))
            for _ in range(3)
        ]
        state = AgentState("s1", [{"role": "user", "content": "开始"}], ".")

        with mock.patch.object(
            agent_module, "call_llm", side_effect=responses
        ) as fake:
            agent_loop(
                state,
                registry,
                mock.Mock(),
                verbose=False,
                permission_mode="auto",
                MAX_LOOP_CNT=2,
            )

        self.assertEqual(fake.call_count, 2)


class TestContextUsage(unittest.TestCase):

    def test_update_accumulates_totals(self):
        manager = ContextManager(1000)

        manager.update(
            mock.Mock(usage=mock.Mock(prompt_tokens=100, completion_tokens=10))
        )
        manager.update(
            mock.Mock(usage=mock.Mock(prompt_tokens=200, completion_tokens=20))
        )

        self.assertEqual(manager.used_tokens, 200)
        self.assertEqual(manager.total_prompt_tokens, 300)
        self.assertEqual(manager.total_completion_tokens, 30)


class TestRunReplWiring(BackgroundReviewTestCase):

    def _run_repl(self, inputs):
        state = AgentState("s1", [], ".")
        pending = iter(inputs)

        def fake_input(prompt=""):
            item = next(pending)

            if isinstance(item, BaseException):
                raise item

            return item

        with mock.patch("builtins.input", side_effect=fake_input), \
            mock.patch.object(
                main_module, "agent_loop", return_value="答复"
            ), \
            mock.patch("builtins.print"):
            main_module.run_repl(
                state, mock.Mock(), mock.Mock(), mock.Mock(), ToolRegistry()
            )

    def test_maybe_trigger_called_after_turn(self):
        with mock.patch.object(main_module, "maybe_trigger") as fake:
            self._run_repl(["你好", EOFError()])

        self.assertEqual(fake.call_count, 1)

    def test_interrupted_turn_skips_trigger(self):
        with mock.patch.object(main_module, "maybe_trigger") as fake, \
            mock.patch.object(
                main_module, "is_interrupted", return_value=True
            ):
            self._run_repl(["你好", EOFError()])

        fake.assert_not_called()


if __name__ == "__main__":
    unittest.main()
