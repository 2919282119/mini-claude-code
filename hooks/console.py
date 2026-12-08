"""终端展示类钩子。"""


def print_tool_call(tool_name, arguments, verbose):
    """usePreToolCall 钩子：verbose 时打印工具调用。"""
    if verbose:
        print(f"🔧 调用工具: {tool_name}")
        print(f"📦 参数: {arguments}")
