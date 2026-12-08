import os
from dataclasses import dataclass


@dataclass
class ModelConfig:
    name: str
    api_key_env: str
    base_url_env: str
    context_window: int
    provider: str = ""
    free: bool = False
    supports_tools: bool = True
    supports_vision: bool = False
    description: str = ""

    @property
    def resolved_base_url(self) -> str:
        return os.environ[self.base_url_env]


MODELS = {
    "kimi": ModelConfig(
        name="kimi-k2.6",
        api_key_env="KIMI_API_KEY",
        base_url_env="KIMI_BASE_URL",
        context_window=262144,
    ),
    "glm-4-flash-250414": ModelConfig(
        provider="zhipu",
        name="glm-4-flash-250414",
        api_key_env="GLM_API_KEY",
        base_url_env="GLM_BASE_URL",
        free=True,
        context_window=128000,
        supports_tools=True,
        supports_vision=False,
        description=(
            "免费基础文本模型，只能用于不需要工具的纯文本任务："
            "简单问答、信息提取、文本总结。"
            "不会自主规划工具调用，不用于需要读取或修改项目代码的 Agent 任务。"
        ),
    ),
    "glm-4.7-flash": ModelConfig(
        provider="zhipu",
        name="glm-4.7-flash",
        api_key_env="GLM_API_KEY",
        base_url_env="GLM_BASE_URL",
        free=True,
        context_window=200000,
        supports_tools=True,
        supports_vision=False,
        description=(
            "免费通用模型，具备较好的编码、推理、"
            "任务规划和多轮工具调用能力，"
            "适合常规Agent任务和代码修改。"
        ),
    ),
    "deepseek-flash": ModelConfig(
        provider="deepseek",
        name="deepseek-flash",
        api_key_env="DEEPSEEK_API_KEY",
        base_url_env="DEEPSEEK_BASE_URL",
        free=False,
        context_window=1000000,
        supports_tools=True,
        supports_vision=True,
        description=(
            "付费综合能力模型，适合复杂编程、架构设计、"
            "疑难Bug修复、长程Agent任务。"
            "优先在免费模型无法胜任或多次执行失败时使用。"
        ),
    ),
}

DEFAULT_MODEL = "deepseek-flash"
