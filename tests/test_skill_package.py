from pathlib import Path
import json
import re

import yaml

from conftest import ROOT, SKILL


def test_plugin_and_skill_bundle():
    plug = ROOT / "multi-thread-translation"
    portable = json.loads((plug / "plugin.json").read_text(encoding="utf-8"))
    compatible = json.loads((plug / ".codex-plugin" / "plugin.json").read_text(encoding="utf-8"))
    assert portable["name"] == compatible["name"] == SKILL.name
    assert portable["version"] == compatible["version"]
    text = (SKILL / "SKILL.md").read_text(encoding="utf-8")
    header = yaml.safe_load(text.split("---", 2)[1])
    assert header["name"] == SKILL.name and header["description"]
    for match in re.finditer(r"\]\((references/[^)]+)\)", text):
        assert (SKILL / match[1]).is_file()
    assert (SKILL / "scripts" / "mtt.py").is_file()
    assert (SKILL / "requirements.txt").is_file()
