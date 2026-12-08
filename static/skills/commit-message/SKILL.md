---
name: commit-message
description: "当用户要写或整理 Git commit message、询问本次改动该怎么提交、或要求总结改动并生成提交信息时使用。先读取真实 diff 判定 type 与 scope，按 type(scope) 加中文简述的固定格式产出简洁清晰的 message；若一次改动包含多个互不相关的内容，给出拆分建议。"
---

# Commit Message

根据**真实改动**生成规范、简洁、可读的 Git commit message，并在改动混杂时给出拆分建议。

## 第一步：读取真实改动（禁止臆测）

必须先用 bash 工具取得真实信息，不允许凭对话记忆或文件名猜测改了什么：

```bash
git status --short        # 已暂存(A/M)与未暂存(M/??)的全貌
git diff --stat           # 未暂存改动规模
git diff                  # 未暂存具体改动
git diff --cached --stat  # 已暂存改动规模
git diff --cached         # 已暂存具体改动
git log --oneline -10     # 对齐本仓库既有语感与措辞习惯
```

规则：

- `git log` 是**风格参考**，不是格式来源。本仓库历史风格不统一时，以本 Skill 的格式为准。
- 若 `git status` 显示工作区与暂存区都无改动，直接回答“当前没有可提交的改动”，不要编造 message。
- diff 过大时分模块读（如 `git diff -- agent/`），不要跳过不看。
- 用户只提到某一部分改动时，以 `git diff` 实际内容为准，并指出与用户描述不一致的地方。

## 第二步：判定 type

| type | 使用条件 |
| --- | --- |
| `feat` | 新增对外可见的能力、接口、工具、命令、配置项 |
| `fix` | 修正错误行为（崩溃、结果错误、边界异常、时序问题） |
| `refactor` | 改结构、拆分文件、提取函数，**行为不变** |
| `perf` | 以性能为目标的改动（算法、缓存、批量、并发） |
| `docs` | 只改文档、注释、README、SKILL.md 等纯文本说明 |
| `test` | 只改或新增测试，不动业务代码 |
| `chore` | 依赖、版本号、gitignore、脚本、无关业务配置 |
| `build` | 打包、构建配置、产物相关 |
| `ci` | CI/CD 流水线配置 |

裁决规则（易混场景按此优先）：

1. **行为是否变化**是 `refactor` 与 `feat`/`fix` 的分界。行为变了就不是 refactor。
2. 新增代码顺带重构：以**新增能力为主**，message 写 `feat`；重构量很大且能独立成立时，拆成两条。
3. 业务代码 + 测试：测试是同一功能的必要配套，合并为一条，不提 `test` type。
4. 业务代码 + 文档：文档若是该功能的必要说明，可合并；若文档是独立修订（README、规范、错别字），拆开。
5. 多个 type 都沾边且无法合并成一句话 → 进入第四步拆分，不要硬凑。

## 第三步：写 message

格式：

```text
<type>(<scope>): <中文简述>

<可选正文：为什么改、有什么取舍，每行 ≤ 72 字>
```

硬性规则：

- `type` 英文小写，必须来自第二步的表格。
- `scope` 可选，取本次改动最贴切的**单一模块名**，从真实目录/模块中取（如 `agent` `tools` `rag` `cli` `commands` `infra` `hooks` `tests` `docs`）；跨多个模块时**省略** scope，不要写 `feat(多个模块)` 这种。
- 冒号后**一个空格**，中文简述 ≤ 50 字，结尾不加句号。
- 动词或动宾开头：`新增` `修复` `改为` `拆分` `移除` `统一`，不要以“本次”“我”“commit”开头。
- 正文只在“为什么这么做”无法从标题看出时才写；简单改动省略正文，不要复述标题。
- 不写空话：禁止 `update` `修改代码` `优化一下` `fix bug` `若干改动` 这类不含信息的表述。

示例：

```text
feat(tools): 新增 create_or_edit_skill 工具

refactor(commands): 将 slash 命令从大锅炖代码中拆分

fix(agent): Ctrl+C 停止循环时子线程阻塞导致不响应
```

反例（不要这样写）：

```text
更新一下代码            # 无 type、无信息
fix: 修复了一些 bug     # 没说明修了什么
feat:新增xxx            # 冒号后缺空格
feat(rag,agent): xxx    # scope 只能一个
```

## 第四步：判断是否需要拆分

出现以下任一信号，就给出拆分建议：

- diff 触及多个互不相关的模块或子系统
- 同时包含 `feat` 与 `refactor`，或同时包含业务代码与独立文档
- 一句话必须用“并且”“以及”“顺便”才能串起来
- 单个 message 篇幅超过 50 字仍说不清

拆分建议的输出形式（逐组给出，可直接复制执行）：

```text
建议拆分为 2 次提交：

1) feat(hooks): 新增 prompt/todo/task 三类 hook
   git add hooks/console.py hooks/prompt.py hooks/todo.py hooks/task.py infra/hook.py

2) refactor(agent): agent 主循环接入 hook 分发
   git add agent/agent.py agent/system_prompt.py tools/setup.py
```

同时给出**不拆分时的合并写法**作为备选（一句话概括主线），让用户自己决定。拆分粒度以“每组改动可以独立通过 review”为准，不要为了拆而拆。

## 第五步：输出格式

固定三段，顺序不可打乱：

1. **改动概览**：按文件或模块列 1 行要点（`path` — 改了什么），不超过 10 行，只讲事实。
2. **Commit message**：放在代码块里，可整块复制。需要拆分时给出每组对应的 message。
3. **拆分建议**：仅在第四步命中信号时出现。

## 边界

- **只生成 message，不代替用户提交。** 不要执行 `git commit`、`git add`、`git push`，除非用户明确要求。
- 用户明确说“直接提交”时，才执行 `git add` + `git commit`，并在提交后回显 `git log --oneline -1` 确认。
- 任何情况下都不执行 `git commit --amend`、`git reset`、`git checkout --` 这类会丢失改动的操作。
- 有未跟踪文件（`??`）时，在改动概览里单独标注，提醒用户是否要纳入本次提交。
