from enum import Enum


class HookType(Enum):
    useInputQuery = "useInputQuery"
    useBeforeLlmCall = "usePreLlmCall"
    usePostLlmCall = "usePostLlmCall"
    usePreToolCall = "usePreToolCall"
    usePostToolCall = "usePostToolCall"


_HOOKS = {}


def registerHook(action, callback):
    _HOOKS.setdefault(action, []).append(callback)


def triggerHook(action, *args, **kwargs):
    """依次触发钩子；回调返回 False 视为否决（不再触发后续回调），异常只告警不外抛。"""
    for callback in _HOOKS.get(action, []):
        try:
            if callback(*args, **kwargs) is False:
                return False
        except Exception as error:
            print(f"⚠️ 钩子执行失败 {getattr(callback, '__name__', callback)}: {error}")
