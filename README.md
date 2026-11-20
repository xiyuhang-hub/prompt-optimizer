# Prompt Optimizer

一个用于诊断、优化和评分提示词的 Agent Skill，支持通用写作、代码、文生图和视频场景。

默认先交付一版可复制的提示词，再集中说明需要确认的地方，并请你决定采用或继续修改。

## 安装

在 Codex 中，将仓库克隆到个人技能目录，让 `SKILL.md` 位于 `prompt-optimizer` 目录顶层。

```sh
git clone https://github.com/xiyuhang-hub/prompt-optimizer.git "$HOME/.codex/skills/prompt-optimizer"
```

如果已经安装过，先检查该目录的现有版本。对于其他支持 Agent Skills 的工具，把仓库放进该工具的技能目录。

## 使用

在对话里说“帮我优化这段提示词”，并附上原文。收到首稿后，可以回复“就用这版”，或提出具体修改，比如“只调整语气，保留格式”。也可以单独请求提示词诊断、评分或完整审计。

## 本地检查

自检和静态评分需要 Python 3.9 或更新版本。运行时无需网络或 API 密钥。

```sh
python -X utf8 scripts/selfcheck.py
python -X utf8 scripts/promptlint.py --before before.txt --after after.txt
```

[评分说明](references/review.md)介绍批量回归和离线评分。静态分数衡量提示词结构与规则覆盖，实际效果取决于目标模型及任务。

## 许可证

[MIT](LICENSE)
