"""create_or_edit_skill 写入后，load_skill 的缓存与描述必须刷新。

背景反思会在后台创建/修改 Skill；不刷新的话主 Agent 要到重启才能看到。
"""

import tempfile
import unittest
from pathlib import Path
from unittest import mock

from agent.skill import SkillManager
from tools.local.usual import load_skill as load_skill_module
from tools.local.usual.create_or_edit_skill import create_or_edit_skill_tool

SKILL_CONTENT = """---
name: demo-skill
description: 演示技能
---

# Demo

步骤一。"""


class TestSkillRefresh(unittest.TestCase):

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.skills_dir = Path(tmp.name)

        # 单例与工具描述在用例之间共享，先捕获原值，用完还原
        self.addCleanup(
            setattr,
            load_skill_module.load_skill_tool,
            "description",
            load_skill_module.load_skill_tool.description,
        )
        self.addCleanup(
            setattr,
            load_skill_module.skill_manager,
            "skills",
            load_skill_module.skill_manager.skills,
        )

        for patch in (
            mock.patch.object(SkillManager, "SKILLS_DIR", self.skills_dir),
            mock.patch.object(
                load_skill_module.skill_manager, "skills_dir", self.skills_dir
            ),
        ):
            patch.start()
            self.addCleanup(patch.stop)

    def test_create_skill_updates_load_skill_description(self):
        result = create_or_edit_skill_tool.execute(
            name="demo-skill", content=SKILL_CONTENT
        )

        self.assertIn("创建成功", result)
        self.assertIn(
            "demo-skill", load_skill_module.load_skill_tool.description
        )
        self.assertEqual(
            load_skill_module.load_skill("demo-skill"), SKILL_CONTENT
        )

    def test_edit_skill_refreshes_description(self):
        create_or_edit_skill_tool.execute(name="demo-skill", content=SKILL_CONTENT)

        updated = SKILL_CONTENT.replace("演示技能", "更新后的技能")
        result = create_or_edit_skill_tool.execute(
            name="demo-skill", content=updated
        )

        self.assertIn("修改成功", result)
        self.assertIn(
            "更新后的技能", load_skill_module.load_skill_tool.description
        )


if __name__ == "__main__":
    unittest.main()
