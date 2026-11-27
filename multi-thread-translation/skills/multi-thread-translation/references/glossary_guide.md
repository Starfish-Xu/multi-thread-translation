# 术语表

使用 `glossary.toml`、JSON 或 `prepare --glossary` 指向的文件。

~~~toml
[[terms]]
source = "flow sensor"
target = "流量传感器"
domain = "instrumentation"
context = ""
forbidden = ["流动感应器"]
origin = "项目审定"
approved = true
~~~

空领域适用常规内容。专业词条与项目 `translation.domain` 匹配。context 填能识别语境的源词组。在该叶节点出现时优先采用，更具体且无冲突的批准译法参与硬检查。候选及语境冲突交独立审校。词库改动后重新 prepare，使用旧译文作为相关片段的复核输入。
