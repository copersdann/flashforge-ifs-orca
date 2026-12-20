#!/usr/bin/env python3
"""Статическая проверка плагинов OrcaSlicer без запуска приложения.

Проверяется то, на чём чаще всего падает загрузка плагина:
  * PEP 723-блок с name/version;
  * ровно один класс с @orca.plugin, наследник orca.base;
  * register_capabilities() вызывает orca.register_capability(<класс>);
  * у каждой зарегистрированной capability есть get_name();
  * имя capability не содержит ';';
  * файл компилируется интерпретатором.

Использование:
    python tools/validate_plugins.py            # все плагины в plugins/
    python tools/validate_plugins.py plugins/hello_script
"""
from __future__ import annotations

import ast
import re
import sys
import py_compile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
PLUGINS = ROOT / "plugins"

PEP723_RE = re.compile(r"^# /// script\s*$(.*?)^# ///\s*$", re.S | re.M)
KEY_RE = re.compile(r"^#\s*([A-Za-z_][\w.-]*)\s*=\s*(.+?)\s*$", re.M)

TYPED_BASES = {
    "ScriptPluginCapabilityBase",
    "PagesPluginCapabilityBase",
    "SlicingPipelineCapabilityBase",
    "PrinterAgentBase",
    "ResourceTexturePluginCapabilityBase",
    "PythonPluginBase",
}


class Problems:
    def __init__(self) -> None:
        self.errors: list[str] = []
        self.warnings: list[str] = []

    def error(self, msg: str) -> None:
        self.errors.append(msg)

    def warn(self, msg: str) -> None:
        self.warnings.append(msg)


def attr_name(node: ast.AST) -> str:
    """Вернуть 'orca.base' / 'script.ScriptPluginCapabilityBase' и т.п."""
    if isinstance(node, ast.Attribute):
        return f"{attr_name(node.value)}.{node.attr}"
    if isinstance(node, ast.Name):
        return node.id
    return ""


def entry_files(folder: Path) -> list[Path]:
    return [
        p
        for p in folder.iterdir()
        if p.is_file()
        and not p.name.startswith(".")
        and p.suffix in (".py", ".whl")
    ]


def check_metadata(text: str, problems: Problems) -> None:
    match = PEP723_RE.search(text)
    if not match:
        problems.error("нет PEP 723-блока '# /// script' ... '# ///'")
        return
    block = match.group(1)
    values = {k: v.strip().strip('"').strip("'") for k, v in KEY_RE.findall(block)}
    if not values.get("name"):
        problems.error("в [tool.orcaslicer.plugin] не задан name")
    if not values.get("version"):
        problems.warn("не задан version — в диалоге плагинов будет пусто")
    if not values.get("description"):
        problems.warn("не задан description")
    if "dependencies" not in values:
        problems.warn("нет строки dependencies = [...] (допустимо, если пусто)")


def check_python(path: Path, problems: Problems) -> None:
    text = path.read_text(encoding="utf-8")
    check_metadata(text, problems)

    try:
        tree = ast.parse(text, filename=str(path))
    except SyntaxError as exc:
        problems.error(f"синтаксис: {exc}")
        return

    plugins: list[ast.ClassDef] = []
    for node in tree.body:
        if not isinstance(node, ast.ClassDef):
            continue
        for deco in node.decorator_list:
            if attr_name(deco) in ("orca.plugin", "plugin"):
                plugins.append(node)

    if len(plugins) != 1:
        problems.error(
            f"классов с @orca.plugin должно быть ровно один, найдено {len(plugins)}"
        )
        return

    package = plugins[0]
    bases = {attr_name(b) for b in package.bases}
    if not bases & {"orca.base", "base"}:
        problems.error(f"@orca.plugin класс {package.name} не наследует orca.base")

    register = next(
        (n for n in package.body if isinstance(n, ast.FunctionDef) and n.name == "register_capabilities"),
        None,
    )
    if register is None:
        problems.error("у пакетного класса нет register_capabilities()")
        return

    registered: list[str] = []
    for node in ast.walk(register):
        if isinstance(node, ast.Call) and attr_name(node.func) in (
            "orca.register_capability",
            "register_capability",
        ):
            if node.args and isinstance(node.args[0], ast.Name):
                registered.append(node.args[0].id)
            else:
                problems.error("register_capability() вызван не с именем класса")

    if not registered:
        problems.error("register_capabilities() не вызывает orca.register_capability")

    classes = {n.name: n for n in tree.body if isinstance(n, ast.ClassDef)}
    for name in registered:
        cap = classes.get(name)
        if cap is None:
            problems.error(f"register_capability({name}): класс не найден в файле")
            continue
        cap_bases = {attr_name(b) for b in cap.bases}
        short = {b.rsplit(".", 1)[-1] for b in cap_bases}
        if not short & TYPED_BASES:
            problems.warn(f"{name}: базовый класс не похож на typed capability base")

        get_name = next(
            (n for n in cap.body if isinstance(n, ast.FunctionDef) and n.name == "get_name"),
            None,
        )
        if get_name is None:
            problems.error(f"{name}: нет get_name()")
            continue
        literal = None
        for node in ast.walk(get_name):
            if isinstance(node, ast.Return) and isinstance(node.value, ast.Constant):
                if isinstance(node.value.value, str):
                    literal = node.value.value
        if literal is None:
            problems.warn(f"{name}.get_name(): имя не строковая константа — проверьте вручную")
        elif ";" in literal:
            problems.error(f"{name}.get_name(): имя содержит ';' ({literal!r})")
        elif not literal.strip():
            problems.error(f"{name}.get_name(): пустое имя")

    try:
        py_compile.compile(str(path), doraise=True, cfile=str(path) + ".pyc")
    except py_compile.PyCompileError as exc:
        problems.error(f"компиляция: {exc.msg}")
    finally:
        Path(str(path) + ".pyc").unlink(missing_ok=True)


def check_plugin(folder: Path) -> Problems:
    problems = Problems()
    entries = entry_files(folder)
    if len(entries) != 1:
        problems.error(
            f"в папке должен быть ровно один входной файл (.py или .whl), найдено {len(entries)}"
        )
        return problems
    entry = entries[0]
    if entry.suffix == ".whl":
        problems.warn("wheel-плагин: проверяется только наличие файла")
        return problems
    check_python(entry, problems)
    return problems


def main(argv: list[str]) -> int:
    targets = [Path(a).resolve() for a in argv[1:]] or sorted(
        p for p in PLUGINS.iterdir() if p.is_dir() and not p.name.startswith((".", "__"))
    )
    if not targets:
        print("Плагины не найдены в", PLUGINS)
        return 1

    failed = 0
    for folder in targets:
        problems = check_plugin(folder)
        status = "OK  " if not problems.errors else "FAIL"
        print(f"[{status}] {folder.name}")
        for msg in problems.errors:
            print(f"       ошибка: {msg}")
        for msg in problems.warnings:
            print(f"       внимание: {msg}")
        failed += bool(problems.errors)

    print(f"\nПроверено: {len(targets)}, с ошибками: {failed}")
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
