"""system prompt 组装的钩子。"""

from agent.system_prompt import load_cc_md


def prompt_context_hook(ctx):
    """useBeforeLlmCall 钩子：把 CC.md 与长期记忆追加到 system prompt。"""
    ctx["system_parts"].append(load_cc_md())

    memory_manager = ctx["memory_manager"]

    if memory_manager:
        memory_prompt = memory_manager.format_for_prompt()

        if memory_prompt:
            ctx["system_parts"].append("\n\n" + memory_prompt)
