
from tools.Tool import Tool
from agent.skill import SkillManager
from tools.local.usual.load_skill import refresh_skills


def create_or_edit_skill(name, content):
    result = SkillManager.create_or_edit_skill(name, content)
    # 写盘后刷新 load_skill 的缓存与描述，否则新 Skill 要到重启才可见
    refresh_skills()
    return result


create_or_edit_skill_tool = Tool(
    name="create_or_edit_skill",
    description=(
        "创建新的 Skill 或修改已有 Skill，将可复用的经验沉淀为长期技能。\n"
        "使用场景：\n"
        "1. 用户明确要求创建或修改 Skill。\n"
        "2. 用户提供了适用于未来同类任务的操作规范或纠正。\n"
        "3. 使用过程中发现已有 Skill 存在错误或可改进之处。\n"
        "修改前使用 load_skill 读取原有内容；优先改进已有 Skill，避免重复创建。\n"
        "不保存敏感信息、临时信息和未经验证的经验。"
    ),
    parameters={
        "type": "object",
        "properties": {
            "name": {
                "type": "string",
                "description": (
                    "Skill 名称，使用小写字母、数字和连字符。"
                    "如果已存在则修改，否则创建。"
                )
            },
            "content": {
                "type": "string",
                "description": (
                    "完整的 SKILL.md 文件内容，"
                    "必须包含 YAML frontmatter，"
                    "其中包含 name 和 description 字段。"
                    "修改时传入修改后的完整内容。"
                )
            }
        },
        "required": ["name", "content"],
        "additionalProperties": False
    },
    function=create_or_edit_skill,
    permission_level="WRITE"
)
