import os
from openai import OpenAI
from dotenv import load_dotenv

from llm.model import MODELS, ModelConfig

load_dotenv()

def call_llm(
        config:ModelConfig,
        messages,
        tools=None,
        temperature: float = 0.1
):
    client = OpenAI(
        api_key=os.environ[config.api_key_env],
        base_url=config.resolved_base_url,
    )
    kwargs = {
        "model": config.name,
        "messages": messages,
        "temperature": temperature
    }

    # 不支持工具调用的模型（如 glm-z1-flash）不能带 tools 参数
    if tools and config.supports_tools:
        kwargs["tools"] = tools
    return client.chat.completions.create(**kwargs)