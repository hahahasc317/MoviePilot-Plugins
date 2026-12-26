"""市场清单、插件声明及文档须描述同一组版本。"""
import ast
import json
from pathlib import Path
import unittest


ROOT = Path(__file__).resolve().parents[1]


def unique_keys(pairs):
    result = dict(pairs)
    if len(result) != len(pairs):
        raise ValueError("市场清单存在重复字段")
    return result


class ReleaseTest(unittest.TestCase):
    def test_manifest_matches_plugins_and_readme(self):
        listing = json.loads((ROOT / "package.v3.json").read_text(encoding="utf-8"),
                             object_pairs_hook=unique_keys)
        readme = (ROOT / "README.md").read_text(encoding="utf-8").splitlines()
        packages = {p.parent.name: p for p in (ROOT / "plugins.v3").glob("*/__init__.py")}
        self.assertTrue(listing)
        self.assertCountEqual(packages.keys(), [name.lower() for name in listing])
        for name, item in listing.items():
            with self.subTest(plugin=name):
                tree = ast.parse(packages[name.lower()].read_bytes())
                plugin, = [n for n in tree.body if isinstance(n, ast.ClassDef) and n.name == name]
                fields = {t.id: ast.literal_eval(n.value) for n in plugin.body if isinstance(n, ast.Assign)
                          for t in n.targets if isinstance(t, ast.Name) and t.id in {"plugin_name", "plugin_version"}}
                self.assertEqual(fields, {"plugin_name": item["name"], "plugin_version": item["version"]})
                version = "v" + item["version"]
                self.assertEqual(next(iter(item["history"])), version)
                self.assertTrue(item["history"][version].strip())
                self.assertIn(f"### {item['name']}（{name}）{version}", readme)
