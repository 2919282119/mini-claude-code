import uuid
from pathlib import Path

from agent.agent import agent_loop
from agent.background_review import maybe_trigger
from agent.context import ContextManager
from agent.memory import MemoryManager
from agent.session import AgentState, SessionManager
from agent.system_prompt import SYSTEM_PROMPT
from cli.banner import print_banner
from commands.handle_command import handle_command
from hooks.console import print_tool_call
from hooks.prompt import prompt_context_hook
from hooks.review import count_tool_round, count_user_turn
from hooks.task import task_notice_hook
from hooks.todo import todo_reminder_hook, todo_round_tracker, todo_turn_reset
from infra.hook import HookType, registerHook, triggerHook
from infra.interrupt import clear_interrupt, is_interrupted
from llm.model import MODELS, ModelConfig
from llm.router import route_static
from tools.setup import tools_setup


def main():

    # 新建一个session（AgentState）
    session_id=str(uuid.uuid4())
    cwd=str(Path.cwd())
    state=AgentState(session_id,[],cwd)

    session_manager = SessionManager()

    memory_manager = MemoryManager()

    model_config:ModelConfig=MODELS[state.model]
    context_manager = ContextManager(model_config.context_window)

    # 工具的注册和初始化不应该放在agent里面，而是放在app层
    registry = tools_setup(state.model,cwd,memory_manager)

    # 特性钩子：顺序即执行顺序（静态路由 → todo 提醒 → 任务通知 → 提示词组装）
    registerHook(HookType.useInputQuery, route_static)
    registerHook(HookType.useInputQuery, todo_turn_reset)
    registerHook(HookType.useInputQuery, count_user_turn)
    registerHook(HookType.useBeforeLlmCall, todo_reminder_hook)
    registerHook(HookType.usePostLlmCall, todo_round_tracker)
    registerHook(HookType.usePostLlmCall, count_tool_round)
    registerHook(HookType.useBeforeLlmCall, task_notice_hook)
    registerHook(HookType.useBeforeLlmCall, prompt_context_hook)
    registerHook(HookType.usePreToolCall, print_tool_call)

    print_banner(model_config.name)

    run_repl(state, session_manager, context_manager, memory_manager, registry)


def run_repl(state, session_manager, context_manager, memory_manager, registry):
    while True:
        try:
            user_input = input("\n> ")
        except EOFError:
            # stdin 读完就退出：管道喂完、输入被重定向（miniCC < 文件）、
            # Windows 下 Ctrl-Z+回车 都会走到这里。不处理的话会抛裸 traceback。
            print()
            break
        except KeyboardInterrupt:
            # 提示符处按 Ctrl+C 只回到干净提示符，不退出（否则会抛裸 traceback 退出）
            print("^C")
            continue

        if user_input.lower() in ["exit", "quit"]:
            break
        # 检查是不是特殊命令:比如/ ! @等
        if handle_command(user_input, state,session_manager,context_manager,memory_manager):
            continue

        # 这里应该判断state.name是不是None，如果是，就state.name=user_input
        if state.name==None:
            state.name=user_input[:50] # 前50个字符

        # 上一轮的中断标志不能漏进这一轮，否则新提问会在循环开头直接被掐掉
        clear_interrupt()

        try:
            triggerHook(HookType.useInputQuery, state, user_input)
        except KeyboardInterrupt:
            # 静态路由等钩子会发起网络请求，Ctrl+C 时跳过本次提问
            print("^C")
            continue

        state.messages.append({
            "role": "user",
            "content": user_input
        })

        answer = agent_loop(
            state, registry, context_manager, memory_manager, enable_routing=True
        )

        # 中断时 agent_loop 返回 None，打印出来会是「🤖 None」
        if is_interrupted():
            print("\n⏹ 已中断")
        else:
            print("\n🤖", answer)

        # 这里保存state到文件。中断也照常保存——已执行完的工具结果和中断标记
        # 都在 messages 里，/resume 之后能接着往下问
        session_manager.save(state)

        # 轮末检查后台反思阈值；被中断的轮次不触发
        if not is_interrupted():
            maybe_trigger(state, registry, memory_manager)

if __name__ == "__main__":
    main()