"""P17: no receipt when `press verify` would fail on the pressed target."""

from __future__ import annotations

from pathlib import Path

import pytest

from template_press.rebrand.config import SOURCE_CONFIG_REL
from template_press.rebrand.receipt import RECEIPT_REL
from template_press.rebrand.safety import SafetyError

from .conftest import _git
from .test_hyphen_package_name import DEST, _press, _settle, _target, _verify, _with


@pytest.mark.parametrize(
    ("changes", "text"),
    [
        ({"app_name": "zapp"}, "_zapp_"),
        ({"app_name": "zapp"}, "--zapp"),
        ({"app_name": "zapp"}, "zapp-cli"),
        ({"app_name": "zapp"}, "Zapp"),
        ({"package_name": "zapp_core"}, "ZAPP_CORE"),
        ({"package_name": "zapp_core"}, "zappCore"),
        ({"package_name": "zapp_core"}, "zapp.core"),
    ],
)
def test_press_refuses_receipt_when_verify_would_fail(
    tmp_path: Path, changes: dict[str, str], text: str
) -> None:
    target = _target(tmp_path, files={"NOTES.md": f"{text}\n"})
    source_config = (target / SOURCE_CONFIG_REL).read_text(encoding="utf-8")

    assert _press(tmp_path, target, _with(DEST, **changes)) == 1

    assert not (target / RECEIPT_REL).exists()
    assert (target / SOURCE_CONFIG_REL).read_text(encoding="utf-8") == source_config


def test_clean_press_still_writes_receipt_and_verifies(tmp_path: Path) -> None:
    target = _target(tmp_path, files={"NOTES.md": "acme_widget\n"})

    assert _press(tmp_path, target) == 0

    assert (target / RECEIPT_REL).is_file()
    _settle(target)
    assert _verify(target) == 0


def test_declared_keep_name_allows_the_press(tmp_path: Path) -> None:
    dest = _with(DEST, app_name="zapp")
    target = _target(
        tmp_path,
        files={"NOTES.md": "zapp-cli\n"},
        rules='[rules]\nkeep_names = ["zapp-cli"]\n',
    )

    assert _press(tmp_path, target, dest) == 0

    assert (target / RECEIPT_REL).is_file()
    _settle(target, dest)
    assert _verify(target) == 0


def test_verify_exit_two_keeps_the_press(tmp_path: Path) -> None:
    # The new app_name never appears in the target, so verify stops at its
    # presence preflight (exit 2) and the press keeps today's outcome.
    target = _target(tmp_path)
    pyproject = target / "pyproject.toml"
    text = pyproject.read_text(encoding="utf-8")
    pyproject.write_text(text.split("[project.scripts]")[0], encoding="utf-8")
    _git(target, "commit", "-qam", "drop scripts")

    assert _press(tmp_path, target, _with(DEST, app_name="zapp")) == 0

    assert (target / RECEIPT_REL).is_file()


def test_private_copy_setup_failure_keeps_the_press(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import template_press.rebrand.cli as cli_module

    def refuse_copy(*args: object, **kwargs: object) -> None:
        raise SafetyError("cannot materialize worktree node: legacy/fifo")

    monkeypatch.setattr(cli_module, "make_sandbox", refuse_copy)
    target = _target(tmp_path)

    assert _press(tmp_path, target) == 0

    assert (target / RECEIPT_REL).is_file()


def test_cleanup_error_keeps_a_failing_verify_result(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import contextlib

    import template_press.rebrand.cli as cli_module

    original = cli_module.owned_sandbox

    @contextlib.contextmanager
    def teardown_fails(target: Path):  # type: ignore[no-untyped-def]
        with original(target) as root:
            yield root
        raise OSError("sandbox removal failed")

    monkeypatch.setattr(cli_module, "owned_sandbox", teardown_fails)
    target = _target(tmp_path, files={"NOTES.md": "_zapp_\n"})

    assert _press(tmp_path, target, _with(DEST, app_name="zapp")) == 1

    assert not (target / RECEIPT_REL).exists()


def test_equal_single_word_identity_rewrites_after_escaped_newline(
    tmp_path: Path,
) -> None:
    """TP-01: substring_rewrite_fields must not lose substring matching when
    package_name == repo_name == app_name shares (from_value, to_value) with
    a non-substring owner."""
    from template_press.rebrand.identity import Identity

    source = Identity(
        package_name="rs_launch_blueprint",
        repo_name="rs-launch-blueprint",
        app_name="rslbp",
        author="Ann Example",
        email="ann@example.test",
        owner="acme-org",
        display_name="RS Launch Blueprint",
    )
    dest = Identity(
        package_name="coldwire",
        repo_name="coldwire",
        app_name="coldwire",
        author="Zed Example",
        email="zed@example.test",
        owner="zeta-org",
        display_name="Coldwire",
    )
    target = _target(
        tmp_path,
        manifest="rs-launch-blueprint",
        source=source,
        files={
            "tests/fixture.rs": (
                'const S: &str = "[dependencies]\\nrs-launch-blueprint-core = '
                '\\"0.1.0\\"\\n";\n'
            ),
        },
        rules=(
            "[rules]\n"
            'substring_rewrite_fields = ["app_name", "app_name_upper", "repo_name"]\n'
        ),
    )

    assert _press(tmp_path, target, dest) == 0

    rewritten = (target / "tests/fixture.rs").read_text(encoding="utf-8")
    assert "\\ncoldwire-core" in rewritten
    assert "rs-launch-blueprint" not in rewritten
    assert (target / RECEIPT_REL).is_file()
    _settle(target, dest)
    assert _verify(target) == 0


def test_verify_failure_prints_skipped_entries_on_stderr(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """TP-08: post-apply verify failure still lists skipped items on stderr."""
    import template_press.rebrand.cli as cli_module
    from template_press.rebrand.engine import ApplyReport

    original_apply = cli_module.apply

    def apply_with_skipped(*args: object, **kwargs: object) -> ApplyReport:
        report = original_apply(*args, **kwargs)  # type: ignore[arg-type]
        return ApplyReport(
            replaced=report.replaced,
            renamed=report.renamed,
            reset=report.reset,
            removed=report.removed,
            edited=report.edited,
            regenerated=report.regenerated,
            skipped=(
                *report.skipped,
                "notes/skipped.bin: binary content",
                "notes/\x1b[31mforge.bin: binary content",
            ),
        )

    monkeypatch.setattr(cli_module, "apply", apply_with_skipped)
    target = _target(tmp_path, files={"NOTES.md": "_zapp_\n"})

    assert _press(tmp_path, target, _with(DEST, app_name="zapp")) == 1

    err = capsys.readouterr().err
    assert "skipped (review):" in err
    assert "  notes/skipped.bin: binary content" in err
    assert "\x1b[31m" not in err
    assert f"  {'notes/' + chr(0x1B) + '[31mforge.bin: binary content'!r}" in err
    assert not (target / RECEIPT_REL).exists()
