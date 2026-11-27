# 安装和使用

在 Codex 的 Skills 选择器选择多线程翻译。随插件安装时可显式使用 `$multi-thread-translation:multi-thread-translation`，独立放入 Skill 搜索目录时使用 `$multi-thread-translation`。本地插件通过来源市场安装。Skill 的物理位置以 Codex 返回的入口路径为准。

PowerShell 可将实际包目录和项目路径写入任务级变量后执行如下命令。项目配置保存在工作目录中。

~~~powershell
$translationSkillRoot = '<实际 Skill 目录>'
$translationWork = '<任务目录>'
$translationPdf = '<源 PDF>'
uv run --no-project --with-requirements "$translationSkillRoot/requirements.txt" python "$translationSkillRoot/scripts/mtt.py" env
uv run --no-project --with-requirements "$translationSkillRoot/requirements.txt" python "$translationSkillRoot/scripts/mtt.py" --work $translationWork prepare $translationPdf
~~~

Python 3.11+ 有依赖的虚拟环境也可直接运行脚本。`mtt.py --help` 查看命令，`mtt.py COMMAND --help` 查看参数。通用选项 `--work`、`--config` 放在子命令之前。`init-config` 将默认配置复制到项目。

插件安装验收以本机 `codex plugin list` 及 fresh App Server 的 `skills/list` 为准。团队可使用同名插件目录和自己的本地 marketplace。独立 Skill 可按宿主规范放到项目搜索根。

实际能力见 [环境与排错](troubleshooting.md)。
