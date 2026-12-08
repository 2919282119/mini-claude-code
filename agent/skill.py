import re
import shutil

import yaml
from pathlib import Path


class SkillManager:
    SKILLS_DIR = Path.home() / ".miniCC" / "skills"
    def __init__(self):
        self.skills_dir = Path.home() / ".miniCC" / "skills"
        self.skills_dir.mkdir(parents=True, exist_ok=True)

        self.skills = {}
        self.init_builtin_skills()
        self.discover()

    def discover(self):
        """发现所有可用的 Skill（新表建好后整体替换，后台刷新不打断并发读）"""
        skills = {}

        for skill_dir in self.skills_dir.iterdir():
            if not skill_dir.is_dir():
                continue

            skill_file = skill_dir / "SKILL.md"

            if not skill_file.exists():
                continue

            name = skill_dir.name
            description = self._read_description(skill_file)

            skills[name] = {
                "name": name,
                "description": description,
                "path": skill_file
            }

        self.skills = skills

    def _read_description(self, skill_file):
        """读取 Skill frontmatter 中的 description"""
        try:
            with skill_file.open("r", encoding="utf-8") as f:
                content = f.read()

            if not content.startswith("---"):
                return ""

            parts = content.split("---", 2)

            if len(parts) < 3:
                return ""

            frontmatter = yaml.safe_load(parts[1])

            return frontmatter.get("description", "")

        except (OSError, yaml.YAMLError):
            return ""

    def load_skill(self, name):
        """加载 Skill 的完整内容"""
        skill = self.skills.get(name)

        if skill is None:
            raise ValueError(f"Skill 不存在: {name}")

        try:
            with skill["path"].open("r", encoding="utf-8") as f:
                return f.read()

        except OSError as e:
            raise RuntimeError(f"读取 Skill 失败: {e}")

    def get_skill_description(self):
        """生成给 LLM 看的 Skill 列表"""
        if not self.skills:
            return "当前没有可用的 Skill。"

        lines = []

        for skill in self.skills.values():
            lines.append(
                f"- {skill['name']}: {skill['description']}"
            )

        return "\n".join(lines)

    # 在用户安装miniCC时将内置skills安装到全局
    def init_builtin_skills(self):
        """初始化内置 Skill"""

        builtin_skills_dir = Path(__file__).parent.parent / "static" / "skills"

        if not builtin_skills_dir.exists():
            return

        for skill_dir in builtin_skills_dir.iterdir():
            if not skill_dir.is_dir():
                continue

            target = self.skills_dir / skill_dir.name

            # 用户已经安装过/修改过，就不要覆盖
            if target.exists():
                continue

            shutil.copytree(skill_dir, target)

    @staticmethod
    def create_or_edit_skill(name: str, content: str):
        """创建新的 Skill 或修改已有的 Skill"""

        # 校验名称，防止路径越界
        if not re.fullmatch(
                r"[a-z0-9]+(?:-[a-z0-9]+)*", name
        ):
            raise ValueError(f"非法 Skill 名称: {name}")

        skill_dir = SkillManager.SKILLS_DIR / name
        skill_file = skill_dir / "SKILL.md"

        # 校验 YAML frontmatter
        parts = content.split("---", 2)

        if not content.startswith("---") or len(parts) < 3:
            raise ValueError("Skill 必须包含 YAML frontmatter")

        try:
            frontmatter = yaml.safe_load(parts[1])
        except yaml.YAMLError as e:
            raise ValueError(f"无效的 YAML frontmatter: {e}")

        if not isinstance(frontmatter, dict):
            raise ValueError("无效的 frontmatter")

        if frontmatter.get("name") != name:
            raise ValueError("frontmatter 中的 name 与 Skill 名称不一致")

        description = frontmatter.get("description")

        if not isinstance(description, str) or not description.strip():
            raise ValueError("Skill 必须包含有效的 description")

        if not parts[2].strip():
            raise ValueError("Skill 正文不能为空")

        # 防止通过符号链接写入其他目录
        if skill_dir.is_symlink() or skill_file.is_symlink():
            raise ValueError("不允许通过符号链接修改 Skill")

        if not skill_file.resolve().is_relative_to(
                SkillManager.SKILLS_DIR.resolve()
        ):
            raise ValueError("非法 Skill 路径")

        exists = skill_file.exists()

        skill_dir.mkdir(parents=True, exist_ok=True)
        skill_file.write_text(content, encoding="utf-8")

        action = "修改" if exists else "创建"

        return f"Skill {action}成功: {name}"
