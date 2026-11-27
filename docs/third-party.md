# 第三方组件与许可

项目的原创源码、测试、文档和自制样例采用 `AGPL-3.0-only`。仓库根目录和可安装插件目录均附有许可证正文。 [项目许可证](../LICENSE) · [插件内的许可证](../multi-thread-translation/LICENSE)

## 英文 OCR 模型

`eng.traineddata` 原样取自 Tesseract `tessdata_best` 4.1.0，按 `Apache-2.0` 随插件分发。模型旁保留上游许可证和来源说明，来源说明中记录了文件的 SHA-256。 [上游模型](https://github.com/tesseract-ocr/tessdata_best/blob/4.1.0/eng.traineddata) · [上游许可证](https://raw.githubusercontent.com/tesseract-ocr/tessdata_best/4.1.0/LICENSE) · [随包许可证](../multi-thread-translation/skills/multi-thread-translation/assets/tessdata/LICENSE) · [随包来源说明](../multi-thread-translation/skills/multi-thread-translation/assets/tessdata/NOTICE.md)

## 安装时获取的 Python 库

下表列出 v1.0.1 验收用的直接依赖版本和许可。安装按 `requirements.txt` 解析依赖，各库随自己的发行文件提供许可说明。本项目按 AGPL 路线使用 PyMuPDF。 [依赖清单](../multi-thread-translation/skills/multi-thread-translation/requirements.txt) · [Artifex 授权说明](https://artifex.com/licensing)

| 依赖 | 验收版本 | 许可 | 上游 |
| --- | --- | --- | --- |
| PyMuPDF | 2.2 | AGPL-3.0 或 Artifex 商业授权 | [PyMuPDF 文档](https://pymupdf.readthedocs.io/en/latest/about.html#license-and-copyright) |
| Pillow | 13.0.0 | MIT-CMU | [Pillow 许可](https://github.com/python-pillow/Pillow/blob/main/LICENSE) |
| Beautiful Soup 4 | 4.15.0 | MIT | [Beautiful Soup 发行页](https://pypi.org/project/beautifulsoup4/) |
| lxml | 6.1.3 | BSD-3-Clause | [lxml 许可](https://github.com/lxml/lxml/blob/master/LICENSE.txt) |
| python-docx | 1.2.0 | MIT | [python-docx 许可](https://github.com/python-openxml/python-docx/blob/master/LICENSE) |

复跑自动测试时还会安装 pytest 和 PyYAML。 [验收命令](verification.md#从仓库复现)
