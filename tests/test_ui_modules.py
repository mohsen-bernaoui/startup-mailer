"""The console's module graph, checked without a browser.

``test_ui_inventory.py`` reads the frontend as one long string and asserts that
every control and endpoint is still named somewhere in it. That is worth having,
but it is blind to the thing a modular frontend can get wrong: every assertion in
it passes against a module graph that throws on load and renders a blank page.

So this file checks the graph itself - that every import resolves, that every
imported name is really exported, that nothing uses a name it forgot to import,
that ``core/`` never reaches into a view, and that there are no cycles. None of
it needs a DOM, a browser or Node, so it runs wherever the suite runs.

The fourth check is the one that found a real bug: ``$`` is a legal JavaScript
identifier and this codebase's DOM helper is named exactly that, so a symbol
table built with ``\\w+`` missed it, and a module that called ``$('c-sources')``
without importing it linked perfectly and failed only when the user clicked.
"""

from __future__ import annotations

import re
import shutil
import subprocess
from pathlib import Path

import pytest

STATIC = Path(__file__).resolve().parent.parent / "app" / "web" / "static"
ENTRY = STATIC / "app.js"
JS_DIR = STATIC / "js"

#: Declarations, at the start of a line. ``$`` is a valid identifier character.
DECL = re.compile(
    r"^(?:export\s+)?(?:async\s+)?function\s+([A-Za-z_$][\w$]*)"
    r"|^(?:export\s+)?(?:const|let|var)\s+([A-Za-z_$][\w$]*)\s*=",
    re.M,
)
EXPORT = re.compile(
    r"^export\s+(?:async\s+)?(?:function|const|let|var)\s+([A-Za-z_$][\w$]*)", re.M
)
IMPORT = re.compile(r"""import\s*\{([^}]*)\}\s*from\s*['"]([^'"]+)['"]""")
BARE_IMPORT = re.compile(r"""^import\s*['"]([^'"]+)['"]""", re.M)
ANY_DECL = re.compile(r"(?:const|let|var|function|class)\s+([A-Za-z_$][\w$]*)")
IDENT = re.compile(r"(?<![.\w$])([A-Za-z_$][\w$]*)")


def strip_code(s: str) -> str:
    """Blank comments and string bodies, keeping ``${...}`` holes.

    A single left-to-right scan rather than one regex per quote style: with
    separate passes an apostrophe inside a double-quoted string pairs with the
    next unrelated quote, and whole spans of real code come back out as if they
    were prose.
    """
    out = list(s)
    i, n = 0, len(s)
    while i < n:
        c = s[i]
        if c == "/" and i + 1 < n and s[i + 1] == "/":
            while i < n and s[i] != "\n":
                out[i] = " "
                i += 1
        elif c == "/" and i + 1 < n and s[i + 1] == "*":
            while i < n and not (s[i] == "*" and i + 1 < n and s[i + 1] == "/"):
                if s[i] != "\n":
                    out[i] = " "
                i += 1
            for j in range(i, min(i + 2, n)):
                out[j] = " "
            i += 2
        elif c in "'\"":
            out[i] = " "
            i += 1
            while i < n and s[i] != c:
                if s[i] == "\\":
                    out[i] = " "
                    i += 1
                if i < n:
                    if s[i] != "\n":
                        out[i] = " "
                    i += 1
            if i < n:
                out[i] = " "
            i += 1
        elif c == "`":
            out[i] = " "
            i += 1
            depth = 0
            while i < n:
                if s[i] == "\\":
                    out[i] = " "
                    i += 1
                    if i < n:
                        out[i] = " "
                        i += 1
                    continue
                if depth == 0 and s[i] == "`":
                    out[i] = " "
                    i += 1
                    break
                if depth == 0 and s[i] == "$" and i + 1 < n and s[i + 1] == "{":
                    depth, i = 1, i + 2
                    continue
                if depth:
                    if s[i] == "{":
                        depth += 1
                    elif s[i] == "}":
                        depth -= 1
                elif s[i] != "\n":
                    out[i] = " "
                i += 1
        else:
            i += 1
    return "".join(out)


def references(code: str) -> set[str]:
    """Free identifiers: not after a dot, not an object key."""
    found = set()
    for m in IDENT.finditer(code):
        if re.match(r"\s*:(?!:)", code[m.end():m.end() + 2]):
            continue
        found.add(m.group(1))
    return found


def modules() -> dict[Path, str]:
    files = [ENTRY, *sorted(JS_DIR.rglob("*.js"))]
    return {f: f.read_text(encoding="utf-8") for f in files}


SOURCES = modules()
OWNER: dict[str, Path] = {}
for _f, _src in SOURCES.items():
    for _a, _b in DECL.findall(_src):
        OWNER.setdefault(_a or _b, _f)


def imports_of(path: Path, src: str) -> dict[Path, set[str]]:
    out: dict[Path, set[str]] = {}
    for names, target in IMPORT.findall(src):
        resolved = (path.parent / target).resolve()
        out.setdefault(resolved, set()).update(
            n.strip().split(" as ")[-1].strip() for n in names.split(",") if n.strip()
        )
    for target in BARE_IMPORT.findall(src):
        out.setdefault((path.parent / target).resolve(), set())
    return out


def rel(p: Path) -> str:
    return p.relative_to(STATIC).as_posix()


class TestTheGraphLinks:
    def test_there_is_more_than_one_module(self) -> None:
        """Guards the rest of this file: if the split were reverted these checks
        would all pass vacuously."""
        assert len(SOURCES) > 15

    def test_every_import_path_resolves(self) -> None:
        missing = [
            f"{rel(f)} -> {t}"
            for f, src in SOURCES.items()
            for t in imports_of(f, src)
            if not t.is_file()
        ]
        assert not missing, f"imports pointing at nothing: {missing}"

    def test_every_imported_name_is_exported(self) -> None:
        broken = []
        for f, src in SOURCES.items():
            for target, names in imports_of(f, src).items():
                if not target.is_file():
                    continue
                available = set(EXPORT.findall(target.read_text(encoding="utf-8")))
                for n in sorted(names - available):
                    broken.append(f"{rel(f)} imports '{n}' which {rel(target)} does not export")
        assert not broken, "\n".join(broken)

    def test_nothing_uses_a_name_it_forgot_to_import(self) -> None:
        """The failure the linker cannot see.

        A missing import is not a link error - the name is simply free, and the
        module loads happily and throws ReferenceError when the user clicks the
        control that needs it.
        """
        problems = []
        for f, src in SOURCES.items():
            code = strip_code(src)
            imported = set()
            for names in imports_of(f, src).values():
                imported |= names
            local = {a or b for a, b in DECL.findall(src)} | set(ANY_DECL.findall(code))
            for n in sorted(references(code) - imported - local):
                if OWNER.get(n) not in (None, f):
                    problems.append(
                        f"{rel(f)} uses '{n}' from {rel(OWNER[n])} without importing it"
                    )
        assert not problems, "\n".join(problems)


class TestTheLayeringHolds:
    def test_core_never_imports_a_view(self) -> None:
        """The invariant the three registries exist to hold. Views need `guard`,
        `onClick` and `show`; if core also named the loaders it would import the
        modules that import it, and the graph would be a knot."""
        leaks = [
            f"{rel(f)} imports {rel(t)}"
            for f, src in SOURCES.items()
            if f.parent.name in ("core", "lib") or "/core/" in rel(f) or "/lib/" in rel(f)
            for t in imports_of(f, src)
            if t.is_file() and "/views/" in rel(t)
        ]
        assert not leaks, "\n".join(leaks)

    def test_there_are_no_cycles(self) -> None:
        graph = {f: {t for t in imports_of(f, src) if t in SOURCES}
                 for f, src in SOURCES.items()}
        seen: set[Path] = set()
        stack: list[Path] = []
        found: list[str] = []

        def walk(node: Path) -> None:
            if node in stack:
                loop = [*stack[stack.index(node):], node]
                found.append(" -> ".join(rel(p) for p in loop))
                return
            if node in seen:
                return
            seen.add(node)
            stack.append(node)
            for nxt in sorted(graph.get(node, ()), key=rel):
                walk(nxt)
            stack.pop()

        for f in sorted(SOURCES, key=rel):
            walk(f)
        assert not found, "import cycles:\n" + "\n".join(found)

    def test_every_module_is_reachable_from_the_entry(self) -> None:
        """A module nothing imports is dead code that still passes every
        substring assertion in the inventory."""
        reached: set[Path] = set()

        def walk(node: Path) -> None:
            if node in reached or node not in SOURCES:
                return
            reached.add(node)
            for nxt in imports_of(node, SOURCES[node]):
                walk(nxt)

        walk(ENTRY)
        orphans = sorted(rel(f) for f in set(SOURCES) - reached)
        assert not orphans, f"modules nothing imports: {orphans}"


class TestTheEntryStaysTheEntry:
    def test_the_page_loads_it_as_a_module(self) -> None:
        markup = (STATIC.parent / "templates" / "index.html").read_text(encoding="utf-8")
        assert 'type="module"' in markup and "/static/app.js" in markup

    def test_the_entry_exports_nothing(self) -> None:
        """It is the top of the graph. Anything importing from it would make the
        boot code a dependency of the thing it boots."""
        assert not EXPORT.findall(ENTRY.read_text(encoding="utf-8"))

    def test_the_first_view_is_opened_after_its_loader_is_known(self) -> None:
        """Opened before, a refresh or a link straight to a screen drew it empty."""
        source = ENTRY.read_text(encoding="utf-8")
        assert source.index("registerLoaders({") < source.index("show(VIEWS[initial]")


@pytest.mark.parametrize("name", ["core/router.js", "core/stream.js", "views/campaign/refresh.js"])
def test_the_registries_exist(name: str) -> None:
    """Each replaced a place where lower-level code called into a view."""
    assert (JS_DIR / name).is_file()


class TestEveryModuleParses:
    """The gap both of the other checks leave open.

    `test_ui_inventory.py` reads the frontend as text and `TestTheGraphLinks`
    above reads the imports and exports as text. Neither parses anything, so a
    plain syntax error passes both: every control it greps for is still named,
    every import still resolves to a file that still exports the name, and the
    page is blank because the module never compiled.

    That is not hypothetical. `dashboard.js` shipped with

        const { today, progress, replies, bounces, health, followups } = data;
        ...
        const followups = data.followups_sending || {};

    - two declarations of one name in one scope. `app.js` imports that module, so
    the whole graph failed to load. The browser fetched every asset, called no
    endpoint at all, and the only symptom was an absence in the log.
    """

    @staticmethod
    def _parse(source: str) -> str:
        """Node's complaint about ``source``, or an empty string.

        Piped through stdin as a module, which parses the file completely before
        resolving a single import - so a syntax error surfaces first and
        everything downstream of it does not matter. `ERR_MODULE_NOT_FOUND` is
        the normal outcome for a module with imports (a relative specifier has
        no base path when the source arrives on stdin) and a `ReferenceError`
        for `document` is the normal outcome for one without, because then there
        is nothing to stop the top level running. Both mean it parsed.

        Only `SyntaxError` is a failure here, and that narrowness is deliberate:
        a check that also failed on those two would be red on a healthy tree and
        would last about a week.
        """
        # `encoding` explicitly, not bare `text=True`. That takes the locale
        # encoding, which is cp1252 on Windows, and these modules contain `✓` and
        # `…` - so the first version of this failed on three healthy files with a
        # UnicodeEncodeError from its own pipe rather than anything about them.
        result = subprocess.run(
            [shutil.which("node") or "node", "--input-type=module"],
            input=source, capture_output=True, text=True, encoding="utf-8", timeout=30,
        )
        output = result.stdout + result.stderr
        return output if "SyntaxError" in output else ""

    @pytest.mark.skipif(shutil.which("node") is None, reason="node is not installed")
    @pytest.mark.parametrize("path", list(SOURCES), ids=rel)
    def test_it_compiles(self, path: Path) -> None:
        complaint = self._parse(SOURCES[path])
        assert not complaint, f"{rel(path)} does not parse:\n{complaint}"

    @pytest.mark.skipif(shutil.which("node") is None, reason="node is not installed")
    def test_the_check_can_actually_fail(self) -> None:
        """A test that has never failed has not been tested. This one only earns
        its place if it would have caught the bug that prompted it, so it is
        handed that exact bug."""
        broken = "const a = 1;\nconst a = 2;\n"
        assert "SyntaxError" in self._parse(broken)
        assert not self._parse("export const a = 1;\n")
