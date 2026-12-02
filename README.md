# 多线程翻译

把英文教材、手册或论文的 PDF 分段交给多个 Codex Agent 翻译，逐段审校后合成可编辑的 Word 文档。默认译成简体中文，也可以指定目标语言。工作中断时，可以从上次的进度继续。

先看一份三页的传感器手册样例。译文里有可编辑的表格、Word 公式和两张图。 [英文 PDF](examples/sensor-reference.en.pdf) · [实际中文 DOCX](examples/sensor-reference.zh-CN.docx)

## 为什么借鉴显卡分块渲染

一些显卡会把一帧画面分成小块来处理，最后把结果写回同一帧。这个插件借鉴了分块处理的思路。它按章节和内容长度把长 PDF 拆成工作包，在 Codex 允许的并发数内交给多个 Agent，最后按原文顺序合成。翻译由 Codex Agent 完成，普通电脑即可运行。 [Arm 的分块渲染说明](https://developer.arm.com/community/arm-community-blogs/b/mobile-graphics-and-gaming-blog/posts/console-quality-game-rendering-on-mobile)

```mermaid
flowchart LR
    A[PDF 拆成工作包] --> B[多个 Agent 并行翻译]
    B --> C[程序检查结构与数字，独立 Agent 审校译文]
    C -->|通过| D[按原文顺序合成 Word]
    C -->|发现问题| E[返修对应片段]
    E --> C
```

术语表让各段对同一个词采用一致的译法。每段都带有对应原文位置的编号，方便核对漏译和错位。已通过的片段会保存下来，恢复任务时可继续使用。

## 在 Codex 里试一次

用支持 `codex plugin` 的 Codex CLI 安装插件。下面用 Windows PowerShell 和 `uv`，实测 Python 版本为 3.12。下载并解压仓库或发行 ZIP，在含有 `.agents/plugins/marketplace.json` 的目录打开 PowerShell。 [Codex 插件文档](https://developers.openai.com/plugins/build/plugins) · [安装 uv](https://docs.astral.sh/uv/getting-started/installation/)

```powershell
codex plugin marketplace add (Get-Location).Path
codex plugin add 'multi-thread-translation@mtt-local'
codex plugin list --marketplace mtt-local
```

首次运行时检查 Python 环境。`uv` 会准备解释器和插件所需的库。

```powershell
$mttSkill = './multi-thread-translation/skills/multi-thread-translation'
uv run --python 3.12 --with-requirements "$mttSkill/requirements.txt" python "$mttSkill/scripts/mtt.py" env
```

重启 Codex，打开这个项目，在技能选择器里选「多线程翻译」，附上样例 PDF 或你自己的 PDF。也可以输入完整技能名 `$multi-thread-translation:multi-thread-translation`。 [英文 PDF 样例](examples/sensor-reference.en.pdf)

> 请用多线程翻译把这个 PDF 完整译成简体中文。保留章节、数字、图表和公式，工作目录用 `mtt-demo`，交付可编辑 DOCX、HTML 和核验报告。

中途中断时，告诉 Codex 用原来的工作目录续跑。需要 PDF 输出时，可以要求用本机 Word 或 LibreOffice 导出。 [详细用法和配置](multi-thread-translation/skills/multi-thread-translation/references/usage.md)

PDF 解析、拆包和 Word 组装在本机完成。翻译和审校会把任务需要的原文及图片交给所用的 Agent 和模型服务。原文件副本、任务和译文保存在工作目录。

## v1.1 的排版改进

PDF 段落优先保留列表编号、粗斜体、来源链接与行内公式。能从源 PDF 标签核准的常见公式生成可编辑 Word 公式，其他可定位的公式保留原图。分析报告给出需要核对的源页和坐标。已有项目可以直接重新编译 Word。新建或重新解析项目时可在配置中用 `[pdf]` 的 `layout = "legacy"` 切换到原来的版面抽取。 [本版验收记录](docs/verification.md)

## v1.0.1 实测到哪一步

| 验证项目 | 结果 |
| --- | --- |
| 三页样例全文翻译 | 3 个 Codex 原生 Agent 完成翻译和交叉审校。DOCX 核对 28 个源编号，缺失 0 个。 |
| 扫描页与 PDF 导出 | 跑通单页英文扫描 OCR 和 Microsoft Word 导出。 |
| 1003 页样本 | 完成解析，生成 21 个工作包。 |
| 自动测试 | 19 项通过，覆盖解析、队列恢复、审校与 DOCX 核验。 |

本机无界面 Codex CLI 的单任务翻译超时。10 路以上并发和千页全文翻译耗时待实测。复杂跨页表格、低清扫描和嵌套公式仍需复核，Word 页码会随内容重新排版。 [验收记录与复现方法](docs/verification.md)

[查看技能入口](multi-thread-translation/skills/multi-thread-translation/SKILL.md)

## 开源许可证

项目的原创源码、测试、文档和自制样例按 GNU Affero 通用公共许可证第 3 版（`AGPL-3.0-only`）提供。你可以使用、商用、修改和分发本项目。对外分发时，按许可证向接收者提供对应源码。随包英文 OCR 模型沿用 `Apache-2.0`。 [项目许可证](LICENSE) · [第三方组件与许可](docs/third-party.md)
