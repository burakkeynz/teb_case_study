"""Uygulama kodunun bağımlılık sınırlarını kaynak kod üzerinden denetler.

Kural koda aittir. Uygulama eval/, tests/ ve private/ dizinlerini içe aktaramaz ve
bu dizinlere sabit yol yazamaz. Kullanıcının --db veya --batch ile verdiği yol bu
kuralın dışındadır ve onu tests/integration/test_cli.py dener.

Denetim yanlışlıkla kurulan bağımlılığı yakalar. Yolu parça parça kurarak bilerek
gizleyen kodu yakalamayı amaçlamaz.
"""

import ast
import re
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
FORBIDDEN_ROOTS = {"eval", "tests", "private"}
FORBIDDEN_FILES = {"gold.json", "behavior.json", "sample_questions.json"}
# Tek başına "private" gibi bir sözcük ancak bu çağrılarda yol veya modül adıdır.
PATH_CALLS = {"Path", "PurePath", "open", "join", "joinpath"}
IMPORT_CALLS = {"import_module", "__import__"}
# "private/x" ve "../eval/x" yoldur ama "eval/ ve tests/ kapalı" cümlesi değildir.
FORBIDDEN_PATH = re.compile(
    r"(?:^|[/\\])(?:eval|tests|private)[/\\](?!\s)|[/\\](?:eval|tests|private)$"
)


def imported_modules(source, package=""):
    """İçe aktarılan modüllerin tam adları. package, kaynağın bulunduğu pakettir."""
    names = set()
    for node in ast.walk(ast.parse(source)):
        if isinstance(node, ast.Import):
            names.update(alias.name for alias in node.names)
        elif isinstance(node, ast.ImportFrom):
            base = absolute_base(node, package)
            # "from . import models" biçiminde modül adı node.names içindedir.
            names.update(f"{base}.{alias.name}".lstrip(".") for alias in node.names)
    return names


def absolute_base(node, package):
    parts = []
    if node.level > 0:
        parts = package.split(".") if package else []
        # level=1 bulunulan paket, her fazlası bir üst pakettir.
        parts = parts[: max(0, len(parts) - (node.level - 1))]
    if node.module:
        parts.append(node.module)
    return ".".join(parts)


def hardcoded_paths(source):
    """Yasak dizinlere veya referans dosyalarına yazılmış sabit yollar."""
    tree = ast.parse(source)
    # Tek başına duran metin ifadesi docstring'dir ve çalışmayı etkilemez.
    docstrings = {id(node.value) for node in ast.walk(tree) if isinstance(node, ast.Expr)}
    found = set()
    for node in ast.walk(tree):
        found.update(text for text in named_locations(node) if text in FORBIDDEN_ROOTS)
        if is_text(node) and id(node) not in docstrings:
            file_name = re.split(r"[/\\]", node.value)[-1]
            if FORBIDDEN_PATH.search(node.value) or file_name in FORBIDDEN_FILES:
                found.add(node.value)
    return found


def named_locations(node):
    """Bir çağrıda veya / işleminde geçen dizin adları ve kök modül adları."""
    if isinstance(node, ast.BinOp) and isinstance(node.op, ast.Div):
        return [side.value for side in (node.left, node.right) if is_text(side)]
    if isinstance(node, ast.Call):
        name = getattr(node.func, "attr", getattr(node.func, "id", None))
        texts = [argument.value for argument in node.args if is_text(argument)]
        if name in PATH_CALLS:
            return texts
        if name in IMPORT_CALLS:
            return [text.split(".")[0] for text in texts]
    return []


def is_text(node):
    return isinstance(node, ast.Constant) and isinstance(node.value, str)


def violations(source, package=""):
    modules = imported_modules(source, package)
    forbidden_imports = {name for name in modules if name.split(".")[0] in FORBIDDEN_ROOTS}
    return forbidden_imports | hardcoded_paths(source)


def package_files():
    return sorted((ROOT / "kuzey").rglob("*.py"))


def package_of(path):
    return ".".join(path.relative_to(ROOT).parent.parts)


class CheckerTests(unittest.TestCase):
    """Denetimin kendisi yanılırsa aşağıdaki mimari testleri anlamsız kalır."""

    def test_imports_are_resolved_to_full_names(self):
        cases = [
            ("import kuzey.errors", "kuzey", {"kuzey.errors"}),
            ("from kuzey import models", "", {"kuzey.models"}),
            ("from . import models", "kuzey", {"kuzey.models"}),
            ("from .errors import KuzeyError", "kuzey", {"kuzey.errors.KuzeyError"}),
            ("from ..errors import KuzeyError", "kuzey.llm", {"kuzey.errors.KuzeyError"}),
            ("from .. import errors", "kuzey.llm", {"kuzey.errors"}),
            ("from .. import eval", "kuzey", {"eval"}),
            ("from ..eval import references", "kuzey", {"eval.references"}),
            ("from ...eval import references", "kuzey.llm", {"eval.references"}),
        ]
        for source, package, expected in cases:
            with self.subTest(source, package=package):
                self.assertEqual(imported_modules(source, package), expected)

    def test_forbidden_dependencies_are_caught(self):
        for source in (
            "import eval.references",
            "from tests import fixtures",
            "from .. import eval",
            "from ..private import audit",
            "path = 'private/CaseStudy/ecommerce_dev.db'",
            "path = '../eval/questions.json'",
            "path = '/home/user/private/x.db'",
            r"path = 'private\\audit'",
            "path = f'private/{name}'",
            "path = Path('private') / 'x'",
            "path = root / 'eval'",
            "path = os.path.join(root, 'tests')",
            "import_module('eval.references')",
            "open('gold.json')",
        ):
            with self.subTest(source):
                self.assertTrue(violations(source, "kuzey"))

    def test_harmless_code_and_text_are_accepted(self):
        for source in (
            "import json\npath = args.batch",
            "from .eval import score",  # kuzey.eval, depo kökündeki eval değil
            "from .private_key import load",
            '"""private/ ve eval/ dizinlerine erişmez."""',
            "message = 'eval/ ve tests/ dizinleri kapalı'",
            "message = 'gold.json uygulamada kullanılmaz'",
            "headers = {'Cache-Control': 'private'}",
            "path = 'private_data/x.db'",
            "path = 'latests/x.db'",
            "open('tests.json')",
        ):
            with self.subTest(source):
                self.assertEqual(violations(source, "kuzey"), set())


class ArchitectureTests(unittest.TestCase):
    def test_runtime_is_independent_of_evaluation_and_private_material(self):
        files = [ROOT / "ask.py", *package_files()]
        self.assertGreater(len(files), 1)
        for path in files:
            with self.subTest(path=path.name):
                source = path.read_text(encoding="utf-8")
                self.assertEqual(violations(source, package_of(path)), set())

    def test_shared_types_do_not_depend_on_other_modules(self):
        for name in ("models.py", "errors.py"):
            with self.subTest(name):
                source = (ROOT / "kuzey" / name).read_text(encoding="utf-8")
                modules = imported_modules(source, "kuzey")
                internal = {module for module in modules if module.split(".")[0] == "kuzey"}
                self.assertEqual(internal, set())

    def test_only_the_gemini_module_knows_the_provider(self):
        users = set()
        for path in [ROOT / "ask.py", *package_files()]:
            modules = imported_modules(path.read_text(encoding="utf-8"), package_of(path))
            if {module.split(".")[0] for module in modules} & {"google", "httpx2"}:
                users.add(path.name)
        self.assertEqual(users, {"gemini.py"})

    def test_only_the_workflow_knows_langgraph(self):
        users = set()
        for path in [ROOT / "ask.py", *package_files()]:
            modules = imported_modules(path.read_text(encoding="utf-8"), package_of(path))
            if {module.split(".")[0] for module in modules} & {
                "langgraph",
                "langsmith",
                "langchain_core",
            }:
                users.add(path.name)
        self.assertEqual(users, {"workflow.py"})

    def test_package_does_not_import_the_cli(self):
        for path in package_files():
            with self.subTest(path=path.name):
                modules = imported_modules(path.read_text(encoding="utf-8"), package_of(path))
                self.assertNotIn("ask", {module.split(".")[0] for module in modules})


if __name__ == "__main__":
    unittest.main()
