import os
import dashscope
from dotenv import load_dotenv

load_dotenv()

client = dashscope.Client(
    api_key=os.environ["DASHSCOPE_API_KEY"],
    workspace=os.environ["DASHSCOPE_WORKSPACE_ID"],
    region=os.environ["DASHSCOPE_REGION"]
)
result = client.decision.create(
    model="decision-model",
    state="帮我分析项目中的循环依赖问题并修复",
    questions={
        "route": {
            "type": "choice",
            "instructions": "判断完成当前任务需要哪种级别的模型",
            "criteria": {
                "fast": "简单问答、文件读取、基础操作",
                "standard": "常规代码编写、代码修改",
                "strong": "复杂推理、架构设计、疑难Bug修复"
            }
        }
    }
)

print(result.answers["route"].choice)
print(result.answers["route"].probabilities)
print(result.answers["route"].confidence)
print(result.latency_ms)