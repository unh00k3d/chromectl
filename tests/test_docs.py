"""The documentation: generated parts are current, examples parse, links lead somewhere. No browser."""
import importlib.util
import pathlib
import re
import shlex

import pytest

from chromectl import cli

ROOT = pathlib.Path(__file__).resolve().parent.parent
GUIDES = sorted((ROOT / "docs").glob("*.md"))
TOP = [ROOT / n for n in ("README.md", "AGENTS.md", "CONTRIBUTING.md", "RELEASING.md", "CHANGELOG.md")]
SKILL = ROOT / "chromectl" / "SKILL.md"


def by_name(path):
    return str(path.relative_to(ROOT))


@pytest.fixture(scope="module")
def docs():
    spec = importlib.util.spec_from_file_location("docs", ROOT / "scripts" / "docs.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def test_the_generated_parts_match_the_parser(docs):
    stale = [by_name(f) for f, text in docs.wanted().items() if f.read_text(encoding="utf-8") != text]
    assert not stale, f"run: python scripts/docs.py ({', '.join(stale)})"


def test_every_command_is_in_one_group_of_the_reference(docs):
    listed = [n for names in docs.GROUPS.values() for n in names.split()]
    assert sorted(listed) == sorted(r["command"] for r in cli._surface())


def examples(path):
    """(line number, argv) of every chromectl call in the shell blocks of a file."""
    text = path.read_text(encoding="utf-8")
    for block in re.finditer(r"^( *)```(?:bash|console)\n(.*?)^\1```", text, re.M | re.S):
        first = text.count("\n", 0, block.start(2)) + 1
        body = block.group(2).replace("\\\n", "  ")
        for n, line in enumerate(body.splitlines()):
            line = re.sub(r"^\s*\$ ", "", line)
            lexer = shlex.shlex(line, posix=True, punctuation_chars=";|&>")
            lexer.whitespace_split = True
            try:
                words = list(lexer)
            except ValueError as e:
                if "chromectl" in line:
                    raise AssertionError(f"{by_name(path)}:~{first + n}: {e}: {line}") from None
                continue
            call = None
            for w in [*words, ";"]:
                if re.fullmatch(r"[;|&>]+", w):
                    if call:
                        yield first + n, call
                    call = None
                elif call is not None:
                    call.append(w)
                elif w in ("chromectl", "chromectl-py"):
                    call = []


@pytest.mark.parametrize("path", [*GUIDES, *TOP, SKILL], ids=by_name)
def test_every_example_is_a_valid_command_line(path):
    wrong = []
    for line, argv in examples(path):
        try:
            cli.build_parser().parse_args(cli._normalize_at(argv))
        except cli.UsageError as e:
            wrong.append(f"{by_name(path)}:~{line}: chromectl {shlex.join(argv)}\n    {e}")
        except SystemExit:                         # --version, --help
            pass
    assert not wrong, "\n".join(wrong)


def anchors(path):
    heads = re.findall(r"^#+ (.+)$", re.sub(r"^```.*?^```", "", path.read_text(encoding="utf-8"),
                                            flags=re.M | re.S), re.M)
    return {re.sub(r"[^\w\- ]", "", h.lower()).strip().replace(" ", "-") for h in heads}


@pytest.mark.parametrize("path", [*GUIDES, *TOP], ids=by_name)
def test_every_link_inside_the_repository_leads_somewhere(path):
    dead = []
    for link in re.findall(r"\]\(([^)\s]+)\)", path.read_text(encoding="utf-8")):
        if re.match(r"[a-z]+:", link):
            continue
        name, _, anchor = link.partition("#")
        target = (path.parent / name).resolve() if name else path
        if not target.exists() or (anchor and anchor not in anchors(target)):
            dead.append(link)
    assert not dead


def test_every_guide_is_in_the_index():
    index = (ROOT / "docs" / "README.md").read_text(encoding="utf-8")
    assert [g.name for g in GUIDES if g.name != "README.md" and f"({g.name})" not in index] == []


def test_nobody_is_told_to_install_from_pypi():
    """`chromectl` on PyPI is version 0.3.0 and is not updated."""
    for path in [*GUIDES, *TOP, SKILL]:
        found = re.findall(r"(?:pip|pipx|uv tool) install (?:-\S+ )*chromectl\b.*", path.read_text(encoding="utf-8"))
        assert not found, f"{by_name(path)}: {found}"
