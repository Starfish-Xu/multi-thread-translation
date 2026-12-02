# v1.0.1 验收记录

## Codex 原生 Agent

Windows 11 上用项目自制的三页流量传感器 PDF 做了端到端验收。样例包含双栏、脚注、表格、公式、位图和矢量图。3 个原生 Agent 完成 3 个工作包的翻译，由与该段译者不同的 Agent 交叉审校。

审校发现其中一幅矢量图的描边被裁切。调整外边距后，重做并复核了受影响的工作包，其余两段复用已通过的结果。

最终的 DOCX 核对了 28 个源编号，包含 24 个文字编号、1 个公式、1 个表格和 2 幅图，缺失 0 个。Microsoft Word 打开后导出 2 页 PDF，疑似空白页 0 页。图内文字的译文列在原图下方。 [英文原件](../examples/sensor-reference.en.pdf) · [实际 DOCX](../examples/sensor-reference.zh-CN.docx)

样例原文和图形由测试夹具脚本生成，随包的中文 DOCX 来自该样例的实际翻译运行。 [样例生成脚本](../tests/fixtures/generate.py)

## 解析与 OCR

- 单页英文扫描件识别出 `Sensor reading: 12.5 mL.`，该页顺利通过解析。
- 自制的 1003 页文字 PDF 完成解析和拆包，得到 21 个工作包和 1003 个唯一源编号，阻塞页 0 页。
- 本机无界面 Codex CLI 的真实单任务调用超时。4、8、10、12、16 路的性能比较、千页全文翻译耗时和大规模带图 Word 打包待实测。Claude CLI 和 WorkBuddy 的真实运行待验证。

## 从仓库复现

以下命令从仓库根目录执行。`prepare` 把三页样例建成 3 个待翻译工作包。`status` 可以查看任务状态，`pytest` 运行 19 项自动测试。

```powershell
$mttSkill = './multi-thread-translation/skills/multi-thread-translation'
uv run --python 3.12 --with-requirements "$mttSkill/requirements.txt" python "$mttSkill/scripts/mtt.py" --work './mtt-demo' prepare './examples/sensor-reference.en.pdf'
uv run --python 3.12 --with-requirements "$mttSkill/requirements.txt" python "$mttSkill/scripts/mtt.py" --work './mtt-demo' status
uv run --python 3.12 --with-requirements "$mttSkill/requirements.txt" --with pytest --with PyYAML python -m pytest -q
```

自动测试覆盖双栏与表格读取、源编号、数值与公式检查、并发领取、独立审校、租约到期恢复和 DOCX 核验。要复现样例翻译，从 Codex 运行技能。 [运行方式](../README.md#在-codex-里试一次)

## v1.1 排版回归

- 原书《数据科学原理》PDF 物理第 6、272、279 页用实际 PDF 取样。Word 2024 导出的三页样稿验证了 15 个原文编号、5 个原生公式、3 张复杂公式裁图和 2 个有效链接。两处问题标题的中文均以 Microsoft YaHei Bold 渲染。
- 同书 30 页的只读抽样中，两种解析模式都识别 7 张表。结构化模式识别 48 个原生公式候选，并让 26 个复杂公式进入保留原图的处理路径。两次计时的中位数为结构化约 23.1 秒、旧路径约 25.2 秒。计时覆盖本地解析。
- 仓库测试含 1003 页合成 PDF 的导入和拆包，以及队列续跑、独立审校、旧解析开关、图像哈希和 Word 样式等回归案例。全书翻译与语义质量须随实际译文另行核对。
- 段内对象引用参考 BabelDOC，Word 字体槽参考 python-docx 和 Microsoft 的格式规则，性能验证参考 Fast Anything 的同输入对照方法。 [BabelDOC](https://github.com/funstory-ai/BabelDOC/blob/main/babeldoc/translator/translator.py) · [python-docx](https://github.com/python-openxml/python-docx/blob/master/docs/dev/analysis/features/text/font.rst) · [Fast Anything](https://github.com/EL4CTEO/fast-anything)
