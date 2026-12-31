import importlib
import json
import re
import shlex
import unittest
from unittest import mock

import scholar
import store

from tests import ROOT

SKILLS = sorted(ROOT.glob("skills/*/SKILL.md"))
AGENTS = sorted(ROOT.glob("agents/*.md"))
PROMPTS = {path: path.read_text() for path in SKILLS + AGENTS}
UNQUOTED = re.compile(r"<(?:N|n|k|[a-z]+(?:\|[a-z]+)+)>")


class ManifestTest(unittest.TestCase):
    def test_the_manifests_and_the_user_agent_agree(self) -> None:
        plugin, market = (
            json.loads((ROOT / f".claude-plugin/{name}.json").read_text()) for name in ("plugin", "marketplace")
        )
        listed = {"name": "mina", "source": "./", "description": plugin["description"]}
        self.assertEqual(market["plugins"], [listed])
        self.assertEqual((plugin["name"], market["name"]), ("mina", "mina"))
        self.assertEqual(scholar.USER_AGENT, f"mina/{plugin['version']} (+{plugin['repository']})")


class PromptTest(unittest.TestCase):
    def test_every_plugin_path_exists_and_is_quoted(self) -> None:
        for prompt, text in PROMPTS.items():
            for before, path in re.findall(r"(.?)\$\{CLAUDE_PLUGIN_ROOT\}/([\w./-]*)", text):
                with self.subTest(prompt=prompt.name, path=path):
                    self.assertTrue((ROOT / path).is_file())
                    self.assertEqual(before, '"')

    def test_every_placeholder_in_a_command_is_quoted(self) -> None:
        for prompt, text in PROMPTS.items():
            for command in re.findall(r"python3 [^`\n]*", text.replace("\\\n", " ")):
                with self.subTest(prompt=prompt.name, command=command):
                    self.assertNotIn("<", UNQUOTED.sub("", re.sub(r'"[^"]*"', "", command)))

    def test_the_scripts_take_every_command_in_the_prompts_and_offer_no_other(self) -> None:
        used, offered = set(), set()
        for prompt, text in PROMPTS.items():
            letters = dict(re.findall(r'\b([A-Z])="\S+/(\w+)\.py"', text))
            for script, line in re.findall(r'python3 "\S*?(\w+)(?:\.py)?" ([^`\n]*)', text):
                name = letters.get(script, script)
                module = importlib.import_module(name)
                line = UNQUOTED.sub("1", line.replace("<true|false>", "true").replace("YEAR", "2024"))
                argv = shlex.split(re.split(r" +(?:2?>|\|)", line)[0])
                with self.subTest(prompt=prompt.name, argv=argv), mock.patch.object(store, "existing_file", str):
                    module.parser().parse_args(argv)
                commands = re.search(r"{(.+?)}", module.parser().format_usage())
                if commands:
                    used.add((name, argv[0]))
                    offered |= {(name, command) for command in commands[1].split(",")}
        self.assertEqual(used, offered)

    def test_the_hook_checks_each_record_that_an_agent_writes_or_edits(self) -> None:
        (group,) = json.loads((ROOT / "hooks/hooks.json").read_text())["hooks"]["PostToolUse"]
        self.assertEqual(group["matcher"], "Write|Edit")
        self.assertEqual(
            {hook["if"] for hook in group["hooks"]}, {f"{tool}(**/records/*.json)" for tool in ("Write", "Edit")}
        )
        for hook in group["hooks"]:
            path = re.fullmatch(r'python3 "\$\{CLAUDE_PLUGIN_ROOT\}/([\w./-]+)"', hook["command"])
            self.assertTrue((ROOT / path[1]).is_file())

    def test_no_skill_holds_a_dollar_amount_that_claude_code_would_replace(self) -> None:
        for path in SKILLS:
            self.assertNotRegex(PROMPTS[path], r"\$\d")

    def test_the_skill_names_every_agent_and_nothing_that_is_missing(self) -> None:
        shipped = {path.stem for path in AGENTS} | {path.parent.name for path in SKILLS}
        named = {name for path in SKILLS for name in re.findall(r"\bmina:([a-z-]+)", PROMPTS[path])}
        self.assertEqual(named | {"lit-review"}, shipped)

    def test_file_names_match_the_names_inside(self) -> None:
        for path, text in PROMPTS.items():
            with self.subTest(path=path):
                name = path.parent.name if path in SKILLS else path.stem
                self.assertIn(f"\nname: {name}\n", text)

    def test_nothing_looks_for_the_plugin_in_the_home_folder(self) -> None:
        for path in [*PROMPTS, *ROOT.glob("skills/*/scripts/*.py")]:
            with self.subTest(path=path):
                self.assertNotRegex(path.read_text(), r"\.claude/(skills|agents)")
