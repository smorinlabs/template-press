"""Every job picks its runner through a repository variable (ADR 0019)."""

import re
from pathlib import Path

import pytest

WORKFLOWS = Path(__file__).resolve().parents[1] / ".github" / "workflows"
# Copied unchanged from smorinlabs/difftree-action, whose header asks for this.
FIXED_LABEL = {"difftree-pr-comment.yml"}
# Publishes with a temporary identity token instead of a configured secret.
PUBLISHES_WITHOUT_SECRET = {"publish.yml"}

RUNS_ON = re.compile(r"^\s+runs-on:\s*(.+?)\s*$", re.MULTILINE)
CONFIGURED_SECRET = re.compile(
    r"\bsecrets\s*(?:\.\s*(?!GITHUB_TOKEN\b)\w|\[|:\s*inherit\b)"
)


def _allowed(prefix: str) -> re.Pattern[str]:
    def choice(name: str, default: str) -> str:
        return rf"vars\.{prefix}{name} \|\| '{default}'"

    ubuntu = choice("UBUNTU", "ubuntu-(?:24\\.04|latest)")
    macos = choice("MACOS", "macos-latest")
    windows = choice("WINDOWS", "windows-(?:2025|latest)")
    matrix = (
        rf"matrix\.os == 'macos' && \({macos}\)"
        rf" \|\| matrix\.os == 'windows' && \({windows}\) \|\| {ubuntu}"
    )
    return re.compile(rf"\$\{{\{{ (?:{ubuntu}|{windows}|{matrix}) \}}\}}")


ORDINARY = _allowed("RUNNER_")
PROTECTED = _allowed("RUNNER_PROTECTED_")


def _problems(name: str, text: str) -> list[str]:
    code = "\n".join(
        line for line in text.splitlines() if not line.lstrip().startswith("#")
    )
    protected_only = name in PUBLISHES_WITHOUT_SECRET or CONFIGURED_SECRET.search(code)
    runners = RUNS_ON.findall(code)
    assert runners, f"{name} has no jobs"
    return [
        value
        for value in runners
        if not PROTECTED.fullmatch(value)
        and (protected_only or not ORDINARY.fullmatch(value))
    ]


@pytest.mark.parametrize("path", sorted(WORKFLOWS.glob("*.yml")), ids=lambda p: p.name)
def test_runner_labels_come_from_repository_variables(path: Path) -> None:
    if path.name in FIXED_LABEL:
        pytest.skip("shared file keeps its fixed label")
    assert _problems(path.name, path.read_text(encoding="utf-8")) == []


@pytest.mark.parametrize(
    ("runs_on", "secret", "ok"),
    [
        ("${{ vars.RUNNER_UBUNTU || 'ubuntu-24.04' }}", "GITHUB_TOKEN", True),
        ("${{ vars.RUNNER_PROTECTED_UBUNTU || 'ubuntu-24.04' }}", "SOME_KEY", True),
        ("${{ vars.RUNNER_UBUNTU || 'ubuntu-24.04' }}", "SOME_KEY", False),
        ("${{ vars.RUNNER_UBUNTU }}", "GITHUB_TOKEN", False),
        ("${{ vars.RUNNER_UBUNT || 'ubuntu-24.04' }}", "GITHUB_TOKEN", False),
        ("${{ matrix.os }}", "GITHUB_TOKEN", False),
        ("ubuntu-24.04", "GITHUB_TOKEN", False),
    ],
)
def test_runner_label_rule_rejects_unsafe_values(
    runs_on: str, secret: str, ok: bool
) -> None:
    text = (
        f"jobs:\n  j:\n    runs-on: {runs_on}\n    env: ${{{{ secrets.{secret} }}}}\n"
    )
    assert (_problems("case.yml", text) == []) is ok


def test_matrix_values_are_platform_names() -> None:
    """A full label such as `macos-latest` would silently select Linux."""
    for name in ("ci.yml", "rebrand-matrix.yml"):
        text = (WORKFLOWS / name).read_text(encoding="utf-8")
        assert not re.search(r"^\s+(?:- )?os: \w+-", text, re.MULTILINE)
        assert not re.search(
            r"^\s+(?:ubuntu|macos|windows)-[\w.]+,$", text, re.MULTILINE
        )
