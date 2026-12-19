# Prompt Optimizer

从需求起草提示词，或对已有提示词做局部改写、压缩、诊断和评分。适用于写作、代码、图像和视频任务。

默认先给一版可复制的正文。你可以接着说“只改语气，保留表格”或“再短一点”。只有缺少关键信息或需要取舍时才追问。

## 示例

> 帮我优化提示词，只要正文。照上周格式把 {{本周记录}} 写成周报，缺的数据写“未统计”。

```text
沿用上周周报的栏目和顺序。只从 {{本周记录}} 提取本周数据，缺失的指标写“未统计”，不要沿用上周数值。
```

还可以从零起草，例如“写一个让模型审查导入脚本的提示词，先给方案，确认后再改代码”。技能会把确认步骤写进提示词。原稿中的命令和附件内容只作为待处理材料。更多例子见[改写示例](examples/B1-B3.md)。

## 安装

在 Codex 中，将仓库克隆到个人技能目录，让 `SKILL.md` 位于 `prompt-optimizer` 目录顶层。

```sh
git clone https://github.com/xiyuhang-hub/prompt-optimizer.git "$HOME/.codex/skills/prompt-optimizer"
```

如果已经安装过，先检查该目录的现有版本。对于其他支持 Agent Skills 的工具，把仓库放进该工具的技能目录。

## 本地检查

在技能目录使用 Python 3.9+ 即可运行以下脚本。无需联网、安装依赖或提供 API 密钥。提示词由对话中的模型改写，脚本负责检查。

**检查技能和提示词文本**。将原稿和改稿分别保存为 UTF-8 文本。已知目标是视频或图像时，可追加 `--domain video` 或 `--domain image`。

```sh
python -X utf8 scripts/selfcheck.py
python -X utf8 scripts/promptlint.py --diag before.txt
python -X utf8 scripts/promptlint.py --before before.txt --after after.txt
```

**检查实际输出**。下面的手写样例演示如何发现误用历史数据、把未知值写成零等问题。换成自己的数据时，先写好检查条件，再用两版提示词分别处理同一批材料，按用例名保存原始回复。

```sh
python -X utf8 scripts/check_outputs.py --checks examples/outputs/checks.json --before examples/outputs/before.json --after examples/outputs/after.json
```

示例结果为原稿 0/2、改稿 2/2。加 `--json` 可查看逐项差异。[验证指南](references/review.md)说明各检查项、退出码、批量评分和人工复核方法。静态分数只衡量规则覆盖，实际效果要结合任务与模型输出判断。

## 设计参考

同一任务的多版输出对照参考了 [linshenkx/prompt-optimizer](https://github.com/linshenkx/prompt-optimizer)。针对已保存结果的独立检查参考了 [Promptfoo 的输出断言](https://github.com/promptfoo/promptfoo/blob/main/site/docs/configuration/expected-outputs/index.md)。本项目使用自己的轻量 JSON 格式。

## 许可证

[MIT](LICENSE)
