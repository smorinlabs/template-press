"""press check-tools — declared-tool availability report (P04 D4).

Resolves ``argv[0]`` of every declared ``[[edit]]`` and ``[[regenerate]]``
command plus ``git`` — the only tool press itself contributes after D1 —
exactly as execution would (D2): path-qualified names against the TARGET
root, bare names on the deny-by-default effective PATH. Reads config,
writes nothing, executes nothing. Exit 0 all found, 1 any missing, 2
config/usage error.
"""

from __future__ import annotations

import argparse
import sys
import tomllib
from pathlib import Path

from template_press.rebrand.regen import command_env, resolve_executable
from template_press.rebrand.rules import ValidationError, load_selected_rules


def check_tools_command(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="tpress check-tools", description=__doc__)
    parser.add_argument("--target", type=Path, required=True)
    args = parser.parse_args(argv)

    target = args.target.resolve()
    if not target.is_dir():
        print(f"error: target {target} is not a directory", file=sys.stderr)
        return 2
    try:
        selected = load_selected_rules(target)
        rules = selected.rules
    except (
        ValidationError,
        tomllib.TOMLDecodeError,
        UnicodeDecodeError,
        OSError,
    ) as exc:
        # The same configuration exception set the rebrand and verify entry
        # points normalize to exit 2 — never a traceback.
        print(f"error: {exc}", file=sys.stderr)
        return 2

    missing = 0
    reports: list[str] = [f"Platform: {selected.platform}"]
    git = resolve_executable(target, "git", command_env(()))
    if git is None:
        missing += 1
        reports.append("git — missing (press itself needs it)")
    else:
        reports.append(f"git — {git}")
    # Clean runs BEFORE a press, so its rows lead. Git is the only tool a
    # clean needs and is already reported above; these rows are informational.
    if git is not None:
        for clean in rules.clean:
            reports.append(f"git — {git} (cleans {', '.join(clean.paths)})")
    # Edits first: they are the phase that runs first, and the report reads
    # in the order a press would launch these tools.
    for edit in rules.edit:
        argv0 = edit.command[0]
        found = resolve_executable(target, argv0, command_env(edit.env))
        if found is None:
            missing += 1
            reports.append(f"{argv0} — missing (declared to edit {edit.file})")
        else:
            reports.append(f"{argv0} — {found} (edits {edit.file})")
    for rule in rules.regenerate:
        argv0 = rule.command[0]
        found = resolve_executable(target, argv0, command_env(rule.env))
        if found is None:
            missing += 1
            reports.append(f"{argv0} — missing (declared to regenerate {rule.file})")
        else:
            reports.append(f"{argv0} — {found} (regenerates {rule.file})")
    for dir_rule in rules.regenerate_dirs:
        argv0 = dir_rule.command[0]
        found = resolve_executable(target, argv0, command_env(dir_rule.env))
        if found is None:
            missing += 1
            reports.append(
                f"{argv0} — missing (declared to regenerate {dir_rule.dir}/)"
            )
        else:
            reports.append(f"{argv0} — {found} (regenerates {dir_rule.dir}/)")
    print("\n".join(reports))
    return 1 if missing else 0
