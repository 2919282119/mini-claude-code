# tools/local/usual/todo_write.py

from tools.Tool import Tool

# 任务清单只存在于当前进程内存，不落盘、不跨会话（同 CC 的 TodoWrite V1）
CURRENT_TODOS = []

_ICONS = {"pending": " ", "in_progress": "▸", "completed": "✓"}


def todo_write(todos):
    global CURRENT_TODOS
    CURRENT_TODOS = todos

    lines = ["\n## Current Tasks"]

    for item in CURRENT_TODOS:
        lines.append(f"  [{_ICONS[item['status']]}] {item['content']}")

    print("\n".join(lines))

    return f"Updated {len(CURRENT_TODOS)} tasks"


todo_write_tool = Tool(
    name="todo_write",
    description=(
        "创建/更新当前任务清单，让多步骤工作有可见的计划。"
        "处理需要 3 步以上、或跨多个文件/工具的复杂任务时，先调用它列出全部步骤"
        "（都标 pending），再开始执行。执行过程中维护状态：开始做某一步时标为 "
        "in_progress（同一时间只留一个），做完立即标为 completed，并补上后续发现的步骤。"
        "它是纯规划工具，不读写文件、不执行命令；清单只存在于当前会话内存中。"
    ),
    parameters={
        "type": "object",
        "properties": {
            "todos": {
                "type": "array",
                "description": "完整的任务清单（整体替换旧清单）",
                "items": {
                    "type": "object",
                    "properties": {
                        "content": {
                            "type": "string",
                            "description": "任务描述",
                        },
                        "status": {
                            "type": "string",
                            "enum": ["pending", "in_progress", "completed"],
                        },
                    },
                    "required": ["content", "status"],
                },
            }
        },
        "required": ["todos"],
    },
    function=todo_write,
    permission_level="READ",
)
