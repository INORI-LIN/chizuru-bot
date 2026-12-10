"""三个外移模块的边界断言（2026-12-10 重构后补）。

**为什么需要**：`extraction.py` / `memory_commands.py` / `group_commands.py` 在
`AGENTS.md` 与各自模块文档里声明「不导入框架（`astrbot.*`）」「命令面不调用模型」。
这些声明此前**没有任何机械保证**——现有 14 个模块都有纯度断言，这三个没有。
若将来有人把 `TYPE_CHECKING` 下的导入移到运行时，测试不会失败，声明就变成假的。

**本模块钉住三条**：
1. 运行时不得导入 `astrbot.*`（`TYPE_CHECKING` 下允许，因为那时不执行导入）
2. 运行时不得导入 `subprocess` / `socket` / `http` 等出站或进程能力
3. 模块不得出现 `event.send`（出站只经宿主的 `_deliver`）

**写法说明**：不用 `ast.walk` 全树扫描——那会把 `TYPE_CHECKING` 块里的导入也算进去，
导致「允许的类型标注导入」被误判。这里按 `if TYPE_CHECKING:` 精确切分运行时与类型期。
"""

from __future__ import annotations

import ast
import unittest
from pathlib import Path

PLUGIN_ROOT = Path(__file__).resolve().parents[1] / "astrbot_plugin_chizuru"

MODULES = ("extraction.py", "memory_commands.py", "group_commands.py")

# 出站或进程能力：命令面与抽取链都不该有。
FORBIDDEN_RUNTIME_IMPORTS = frozenset({"astrbot", "subprocess", "socket", "http", "urllib"})


def _runtime_imports(source: str) -> set[str]:
    """运行时真正执行的导入的顶层模块名（排除 `if TYPE_CHECKING:` 块）。"""
    tree = ast.parse(source)
    type_checking_nodes: set[int] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.If) and _is_type_checking_guard(node.test):
            for child in ast.walk(node):
                type_checking_nodes.add(id(child))

    names: set[str] = set()
    for node in ast.walk(tree):
        if id(node) in type_checking_nodes:
            continue
        if isinstance(node, ast.Import):
            for alias in node.names:
                names.add(alias.name.split(".")[0])
        elif isinstance(node, ast.ImportFrom):
            if node.level == 0 and node.module:  # 相对导入（level>0）不含框架
                names.add(node.module.split(".")[0])
    return names


def _is_type_checking_guard(test: ast.expr) -> bool:
    """识别 `if TYPE_CHECKING:`（含 `typing.TYPE_CHECKING` 形式）。"""
    if isinstance(test, ast.Name) and test.id == "TYPE_CHECKING":
        return True
    if isinstance(test, ast.Attribute) and test.attr == "TYPE_CHECKING":
        return True
    return False


class RuntimeImportPurityTests(unittest.TestCase):
    def test_modules_do_not_import_the_framework_at_runtime(self):
        for name in MODULES:
            with self.subTest(module=name):
                source = (PLUGIN_ROOT / name).read_text(encoding="utf-8")
                imports = _runtime_imports(source)
                self.assertNotIn(
                    "astrbot",
                    imports,
                    f"{name} 运行时导入了 astrbot——「不导入框架」的声明失效",
                )

    def test_modules_do_not_import_outbound_or_process_capabilities(self):
        for name in MODULES:
            with self.subTest(module=name):
                source = (PLUGIN_ROOT / name).read_text(encoding="utf-8")
                imports = _runtime_imports(source)
                self.assertEqual(
                    imports & FORBIDDEN_RUNTIME_IMPORTS,
                    set(),
                    f"{name} 运行时导入了出站/进程能力：{imports & FORBIDDEN_RUNTIME_IMPORTS}",
                )

    def test_type_checking_guard_is_actually_used_when_astrbot_is_needed(self):
        """需要 `AstrMessageEvent` 标注的模块，必须把它放在 `if TYPE_CHECKING:` 下。

        这条防的是「为了通过上面的断言，把导入藏进函数体」——那样运行时仍会执行。
        """
        for name in ("memory_commands.py", "group_commands.py"):
            with self.subTest(module=name):
                source = (PLUGIN_ROOT / name).read_text(encoding="utf-8")
                tree = ast.parse(source)
                guarded = any(
                    isinstance(node, ast.If) and _is_type_checking_guard(node.test)
                    for node in ast.walk(tree)
                )
                self.assertTrue(guarded, f"{name} 缺少 `if TYPE_CHECKING:` 守卫")


class OutboundPurityTests(unittest.TestCase):
    def test_modules_never_call_event_send(self):
        """出站只经宿主的 `_deliver`——外移模块不得直接 `event.send`。"""
        for name in MODULES:
            with self.subTest(module=name):
                source = (PLUGIN_ROOT / name).read_text(encoding="utf-8")
                tree = ast.parse(source)
                calls = [
                    node
                    for node in ast.walk(tree)
                    if isinstance(node, ast.Call)
                    and isinstance(node.func, ast.Attribute)
                    and node.func.attr == "send"
                ]
                self.assertEqual(calls, [], f"{name} 出现了直接的 .send() 调用")

    def test_modules_do_not_reference_the_chat_model_path(self):
        """命令面不得自己调模型：应经宿主接口（`host.ask*` / `host.deliver*`）。"""
        for name in ("memory_commands.py", "group_commands.py"):
            with self.subTest(module=name):
                source = (PLUGIN_ROOT / name).read_text(encoding="utf-8")
                tree = ast.parse(source)
                model_calls = [
                    node
                    for node in ast.walk(tree)
                    if isinstance(node, ast.Call)
                    and isinstance(node.func, ast.Attribute)
                    and node.func.attr in ("text_chat", "get_model", "request_llm")
                ]
                self.assertEqual(model_calls, [], f"{name} 出现了直接的模型调用")


class HostInterfaceShapeTests(unittest.TestCase):
    """宿主窄接口必须是 `Protocol`——这样 `main.py` 不必继承，结构化类型即可。"""

    def test_each_module_declares_a_host_protocol(self):
        expected = {
            "extraction.py": "ExtractionHost",
            "memory_commands.py": "MemoryCommandHost",
            "group_commands.py": "GroupCommandHost",
        }
        for name, protocol in expected.items():
            with self.subTest(module=name):
                source = (PLUGIN_ROOT / name).read_text(encoding="utf-8")
                tree = ast.parse(source)
                classes = {
                    node.name: node
                    for node in ast.walk(tree)
                    if isinstance(node, ast.ClassDef)
                }
                self.assertIn(protocol, classes, f"{name} 缺少 {protocol}")
                bases = {ast.unparse(base) for base in classes[protocol].bases}
                self.assertIn(
                    "Protocol",
                    bases,
                    f"{protocol} 应继承 Protocol（结构化类型，不要求 main.py 继承）",
                )

    def test_modules_do_not_import_main(self):
        """`main` 导入外移模块；反向依赖会形成循环导入。"""
        for name in MODULES:
            with self.subTest(module=name):
                source = (PLUGIN_ROOT / name).read_text(encoding="utf-8")
                self.assertNotIn("from .main import", source)
                self.assertNotIn("from . import main", source)
                self.assertNotIn("import main", source)
