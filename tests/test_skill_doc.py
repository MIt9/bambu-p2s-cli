"""Every command and --flag shown in code in the skill docs must be real."""
import inspect
import re
from pathlib import Path

from bambu_mcp import registry, server  # noqa: F401  (server registers the tools)

DOCS = sorted((Path(__file__).parents[1] / "skills" / "bambu-cli-usage").glob("*.md"))
COMMANDS = {n.replace("_", "-") for n in registry.TOOLS} | {"init", "doctor"}
FLAGS = {"--help", "--out-dir", "--project", "--live", "--json"} | {
    "--" + p.replace("_", "-") for f in registry.TOOLS.values() for p in inspect.signature(f).parameters}


def code(text):
    return "\n".join(re.findall(r"```.*?```|`[^`\n]+`", text, re.S))


def test_skill_docs_use_real_commands_and_flags():
    assert DOCS
    for doc in DOCS:
        spans = code(doc.read_text())
        for cmd in re.findall(r"\bbambu ([a-z][a-z-]*)", spans):
            assert cmd in COMMANDS, (doc.name, cmd)
        for flag in re.findall(r"(?<![\w-])--[a-z][a-z-]*", spans):
            assert flag in FLAGS, (doc.name, flag)
