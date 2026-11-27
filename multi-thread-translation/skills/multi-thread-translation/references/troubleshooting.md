# 排错

- `env` 核对 interpreter、库版本以及可访问命令。
- `reports/pdf_analysis.json` 跟踪源页问题。扫描件需要语言数据。Word 验证报告会记录结构结果，PDF 出版需要本机渲染器。
- Agent 超时或限流时保留输出目录和租约。Codex Desktop 的原生 Agent 可继续读取任务。确认账号与传输可用后再从 CLI 恢复。
- `jobs/<ID>/provider.json` 保存结束事件类型、真实用量和经过清理的诊断日志。只有成功完成事件和可用分片用于吞吐判断。
- 路径来自实际 Skill 位置、项目配置和参数。更新插件走 Codex 本地市场重新安装。
