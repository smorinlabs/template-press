"""press rebrand — point the press at a target repo (ARCH-01).

Pipeline: preconditions → answers → source identity (config-first,
discovery validates) → plan → [--dry-run stops here] → apply → regenerate
lockfiles → VERIFY (no-leak doctor, then `press verify` on a private copy of
the pressed tree) → receipt. Exit codes: 0 ok, 1 leaks found after apply (no
receipt), 2 precondition/config error (no writes).
"""

from __future__ import annotations

import argparse
import contextlib
import io
import json
import shlex
import subprocess  # nosec B404 — invokes git/uv on user-supplied targets
import sys
import tomllib
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import TextIO

from template_press.rebrand.config import (
    SOURCE_CONFIG_REL,
    load_answers,
    load_source_config,
    render_source_config,
)
from template_press.rebrand.discovery import (
    Discovered,
    cargo_problems,
    cargo_proposal,
    cargo_role_table,
    cargo_warnings,
    discover,
    manifest_warnings,
    mismatches,
    node_proposal,
    undeclared_baml_client_problems,
)
from template_press.rebrand.doctor import find_leaks, render_leak_report
from template_press.rebrand.engine import (
    RenamePreflight,
    _printable_or_repr,
    apply,
    build_plan,
    preflight_rename_noreplace,
    translate_path,
)
from template_press.rebrand.identity import (
    Identity,
    ValidationError,
    cargo_ident,
    cargo_identity_problem,
    cargo_split_problems,
    cargo_split_roles,
)
from template_press.rebrand.inventory import (
    SurfaceSnapshot,
    capture_surface_snapshot,
)
from template_press.rebrand.keep_names import (
    render_stale,
    render_undeclared,
    validate_keep_names,
)
from template_press.rebrand.languages import (
    LanguageDecision,
    check_target_languages,
    render_ignored_languages,
)
from template_press.rebrand.node_manifest import NodeManifest
from template_press.rebrand.pathing import resolve_regenerate_dir
from template_press.rebrand.receipt import (
    RECEIPT_REL,
    OriginDecision,
    invalidate_receipt,
    preflight_receipt,
    receipt_present,
    removed_files_from_receipt,
    write_receipt,
)
from template_press.rebrand.regen import (
    EditPlan,
    RegenerationDirPlan,
    RegenerationPlan,
    execute_dir_regenerations,
    execute_edits,
    execute_regenerations,
    final_validation_pass,
    plan_edits,
    plan_regenerate_commands,
    plan_regenerate_dirs,
    preflight_edit_targets,
    preflight_excluded_files,
    preflight_regenerate_dirs,
    preflight_regenerate_outputs,
    render_edit_plan,
    render_regenerate_plan,
    restore_control_files,
    snapshot_control_files,
    snapshot_visibility_state,
    validate_control_files,
    validate_visibility_state,
)
from template_press.rebrand.removal_types import DirectoryRemoval, RemovalPlan
from template_press.rebrand.remove import (
    apply_removal_plan,
    apply_removals,
    frozen_remove_command_conflicts,
    plan_removals,
    preflight_remove_targets,
    removal_receipt_metadata,
    removal_receipt_text,
    removal_rules_view,
    render_frozen_remove_plan,
    translate_removal_plan,
    validate_removal_conflicts,
    validate_removal_plan,
)
from template_press.rebrand.reset import (
    apply_resets,
    preflight_reset_targets,
    render_reset_plan,
)
from template_press.rebrand.rules import (
    DEFAULT_RULES,
    ReplaceRule,
    ResetRule,
    Rules,
    SelectedRules,
    load_selected_rules,
    render_package_paths,
)
from template_press.rebrand.safety import (
    RenameClosureUnauthorized,
    SafetyError,
    git_hardening_args,
    owned_sandbox,
    scrubbed_git_env,
    write_control,
)
from template_press.rebrand.sandbox import make_sandbox
from template_press.rebrand.substitutions import (
    SubstitutionTable,
    cargo_split_target_problems,
    check_target_keep_names,
    declared_rule_triples,
    revalidate_substitution_table,
    validate_reset_visibility,
)
from template_press.rebrand.verify_cli import verify_owned_sandbox
from template_press.rebrand.verify_config import load_verify_config

_EXISTING_RECEIPT_PROBLEM = (
    "target already has a press receipt (press/press-receipt.toml); "
    "re-press with --force"
)


def _fail(msg: str) -> int:
    print(f"error: {msg}", file=sys.stderr)
    return 2


def _partial_rewrite_restore_hint(target: Path) -> str:
    """Shared restoration guidance for a mid-mutation `_press()` failure.

    Used by both the generic catch-all message and the
    `RenameClosureUnauthorized` branch, which prints its own aggregated
    findings + remedy first and then appends this same hint.
    """
    checkout = ["git", "-C", str(target), "checkout", "--", "."]
    clean = ["git", "-C", str(target), "clean", "-fd"]
    if sys.platform == "win32":
        return (
            "target may be PARTIALLY rewritten; recovery arguments "
            "(JSON arrays, not shell commands): "
            f"checkout argv: {json.dumps(checkout, ensure_ascii=True)}; "
            "then, only if checkout succeeds, "
            f"cleanup argv: {json.dumps(clean, ensure_ascii=True)}"
        )
    return (
        "target may be PARTIALLY rewritten; restore with "
        f"`{shlex.join(checkout)} && {shlex.join(clean)}`"
    )


def _report_control_restore_problems(problems: list[str]) -> None:
    """Report best-effort recovery failures without masking the root failure."""
    if not problems:
        return
    print(
        "error: press-owned control-file restoration incomplete:",
        file=sys.stderr,
    )
    for problem in problems:
        print(f"  {problem}", file=sys.stderr)


def _empty_dir_paths(exc: RenameClosureUnauthorized) -> list[str]:
    """Sorted ``empty-dir`` finding paths from `exc` (E2).

    ``git clean -fdX`` (the remedy `remedy_argv` prints) cannot remove these:
    ``-X`` only removes IGNORED paths, and an uninventoried empty directory
    is by definition unignored (nothing in it for `.gitignore` to match) —
    so each needs its own `rmdir`.

    Stays repo-relative here: the `--diagnostics-json` payload's
    ``rmdir_paths`` renders this return value as-is (a machine consumer
    joins it with its own known target root), while the prose remedy
    (`_print_closure_refusal_prose`) renders each path through `target /
    path` so the printed `rmdir` arguments work from any caller cwd.
    """
    return sorted(path for kind, path in exc.findings if kind == "empty-dir")


def _print_closure_refusal_prose(
    exc: RenameClosureUnauthorized, target: Path, rules: Rules
) -> None:
    """Print the E2 aggregated findings + remedy argv as prose (stdout).

    Shared by both catch sites: the plan-time refusal (exit 2, "nothing
    written") and the apply-time revalidation refusal (exit 1, "partially
    rewritten") — the message and remedy are identical; only the exit code
    and surrounding context differ by call site.
    """
    preview, remove = exc.remedy_argv(target)
    print(str(exc))
    if sys.platform == "win32":
        print("recovery arguments (JSON arrays, not shell commands):")
        print(f"preview argv: {json.dumps(preview, ensure_ascii=True)}")
        print(f"remove argv: {json.dumps(remove, ensure_ascii=True)}")
    else:
        print(f"preview: {shlex.join(preview)}")
        print(f"remove:  {shlex.join(remove)}")
    print(
        "(destructive, and broader than the paths listed — run only if "
        "the preview shows nothing you keep)"
    )
    empty_dirs = _empty_dir_paths(exc)
    if empty_dirs:
        cap = 20
        prefix_abs = target / exc.source_prefix
        for path in empty_dirs[:cap]:
            leaf = target / path
            if sys.platform == "win32":
                argv = ["rmdir", str(leaf)]
                print(f"rmdir argv: {json.dumps(argv, ensure_ascii=True)}")
                print(
                    "  # then rmdir each newly-empty parent up to "
                    f"{json.dumps(str(prefix_abs), ensure_ascii=True)}"
                )
            else:
                argv = ["rmdir", "--", str(leaf)]
                print(shlex.join(argv))
                print(f"  # then rmdir each newly-empty parent up to {prefix_abs}")
        if len(empty_dirs) > cap:
            print(f"  … ({len(empty_dirs) - cap} more)")
    if rules.clean:
        argv = ["tpress", "clean", "--target", str(target)]
        if sys.platform == "win32":
            print(
                "declared clean rules exist — use first, argv: "
                f"{json.dumps(argv, ensure_ascii=True)}"
            )
        else:
            print(f"declared clean rules exist — run: {shlex.join(argv)}")


def _report_closure_refusal(
    exc: RenameClosureUnauthorized, target: Path, rules: Rules, diagnostics_json: bool
) -> int:
    """Print the E2 remedy (or `--diagnostics-json` payload) and return 2.

    Plan-time only (see docstring on `_print_closure_refusal_prose` for the
    apply-time counterpart, which never emits JSON and returns 1).
    """
    if diagnostics_json:
        preview, remove = exc.remedy_argv(target)
        payload = {
            "schema": 1,
            "code": exc.code,
            "source_prefix": exc.source_prefix,
            "findings": [{"kind": kind, "path": path} for kind, path in exc.findings],
            "total": exc.total,
            "truncated": exc.truncated,
            "phase": exc.phase,
            "preview_argv": preview,
            "remove_argv": remove,
            "rmdir_paths": _empty_dir_paths(exc),
        }
        print(json.dumps(payload, ensure_ascii=True))
        return 2
    _print_closure_refusal_prose(exc, target, rules)
    return 2


def check_preconditions(target: Path, force: bool, allow_dirty: bool) -> str | None:
    """Return an error message, or None when the target is pressable."""
    if not target.is_dir():
        return f"target does not exist or is not a directory: {target}"
    if not (target / ".git").exists():
        return f"target is not a git repository: {target}"
    if receipt_present(target) and not force:
        return _EXISTING_RECEIPT_PROBLEM
    if not allow_dirty:
        # A working-tree read on an untrusted target: hardening args
        # neutralize fsmonitor/hooksPath/ext-transport, but a repo-local
        # clean/smudge FILTER definition is a documented residual
        # (git_hardening_args' docstring) that `-c` cannot disable by name —
        # accepted here, not solved.
        status = subprocess.run(  # noqa: S603 # nosec B603 B607
            [  # noqa: S607
                "git",
                "-C",
                str(target),
                *git_hardening_args(),
                "status",
                "--porcelain",
            ],
            check=True,
            capture_output=True,
            text=True,
            env=scrubbed_git_env(),
        )
        if status.stdout.strip():
            return "target working tree is dirty; commit/stash or --allow-dirty"
    return None


def _relax_origin_guard(
    source: Identity,
    found: Discovered,
    dest: Identity | None,
    problems: list[str],
    accept_origin_mismatch: bool,
) -> tuple[list[str], OriginDecision]:
    """Relax the source-identity guard for the `origin` remote (E1).

    Two passes, in this order, over `owner` and `repo_name` only — never
    over the pyproject-derived fields, which still exit 2 whatever the
    operator asked for:

    1. **Origin already names the DESTINATION.** A discovered value that
       disagrees with the source-config is accepted iff it equals the
       destination's value for that SAME field — the gh-created clone whose
       origin was repointed before the press ran. Comparison is exact, so a
       case-different origin falls through to pass 2.
    2. **`--accept-origin-mismatch`.** Whatever still disagrees (origin
       names neither identity) is accepted only when the operator passed
       the flag.

    Destination-equality is tried first, so a field lands in at most one of
    the decision's two lists. Without the flag, an origin naming neither
    identity still exits 2.

    The decision is only RECORDED here; `_render_origin_notices` and
    `_render_origin_mismatch_warnings` announce it once the run is past
    every plan-time gate. Announcing it here would put a `notice:`/
    `warning:` line on stdout ahead of a later refusal — including the
    `--diagnostics-json` payload, whose contract is that the JSON object is
    the whole of stdout.
    """
    if dest is None or not problems:
        return problems, OriginDecision()
    declared = source.as_dict()
    relaxed: list[str] = []
    accepted: list[tuple[str, str]] = []
    for field_name in ("owner", "repo_name"):
        discovered_value = getattr(found, field_name)
        if discovered_value is None or discovered_value == declared[field_name]:
            continue
        if discovered_value == getattr(dest, field_name):
            relaxed.append(field_name)
        elif accept_origin_mismatch:
            # The EXACT value, not just the field name: it is what the
            # receipt records and what lets `press verify` waive this one
            # acceptance without waiving whatever `origin` says next.
            accepted.append((field_name, discovered_value))
        else:
            continue
        problems = [p for p in problems if not p.startswith(f"{field_name}: ")]
    return problems, OriginDecision(
        named_destination=tuple(sorted(relaxed)),
        mismatch_accepted=tuple(sorted(accepted)),
    )


def _render_origin_notices(
    origin: OriginDecision, source: Identity, dest: Identity
) -> list[str]:
    """One notice line per field the origin guard relaxed (E1).

    The origin value is the destination's value for that field — equality
    with it is what the relaxation tested — so the line is reconstructible
    from the two identities alone.
    """
    return [
        f"notice: {field_name}: origin already names the destination "
        f"({getattr(dest, field_name)!r}); source-config says "
        f"{getattr(source, field_name)!r} — accepted"
        for field_name in origin.named_destination
    ]


def _render_origin_mismatch_warnings(
    origin: OriginDecision, source: Identity, dest: Identity, found: Discovered
) -> list[str]:
    """One warning line per field accepted under `--accept-origin-mismatch`.

    The repository's value is a third value — equal to neither identity —
    so it is read from the discovery result rather than reconstructed. It is
    also the one value here that was never validated (it comes straight from
    `.git/config`), so it is rendered with `repr`, which escapes control
    characters and leaves an ordinary value quoted exactly as before.
    """
    return [
        f"warning: {field_name}: source-config "
        f"{getattr(source, field_name)!r}, repository "
        f"{getattr(found, field_name)!r}, destination "
        f"{getattr(dest, field_name)!r} — proceeding on --accept-origin-mismatch"
        for field_name, _ in origin.mismatch_accepted
    ]


# Required proposal field -> the package.json key (or origin) that supplies it.
_NODE_PROPOSAL_KEYS: dict[str, str] = {
    "package_name": "name",
    "app_name": "bin",
    "author": "author",
    "email": "author (with an <email>)",
    "owner": "repository (or a git origin)",
    "repo_name": "repository (or a git origin)",
}


def _distinct_bins(found: Discovered, *claimed: str | None) -> tuple[str, ...]:
    """Object-form bin keys that no other proposed identity value covers."""
    return tuple(
        name
        for name in found.named_cli_names
        if name not in claimed and name != found.npm_name
    )


def _several_bins_refusal(bins: Sequence[str]) -> int:
    return _fail(
        f"no source-config at {SOURCE_CONFIG_REL} and package.json bin declares "
        f"several distinct commands ({', '.join(bins)}); identity holds one "
        f"cli_name, so the press will not guess. Write the source-config by "
        f"hand, and list each independent CLI in [rules] keep_names."
    )


def _resolve_source(
    target: Path,
    override: Path | None,
    accept_discovery: bool,
    dest: Identity | None,
    accept_origin_mismatch: bool,
    languages: LanguageDecision,
    rules: Rules,
) -> tuple[Identity, bool, OriginDecision, Discovered] | int:
    """Resolve the FROM identity; second element = write source-config later.

    The write is DEFERRED to main() so it happens only after every exit-2
    gate has passed — keeping "exit 2 means no writes" true by construction.
    The discovery result is returned so the origin warnings can name the
    repository's own value.
    """
    write_pending = False
    source = load_source_config(target, override)
    found = discover(target, languages.checked, {d.language for d in languages.ignored})
    if source is None:
        proposal: dict[str, str | None]
        if found.source_kind == "node":
            manifest = NodeManifest(
                name=found.npm_name,
                author=found.manifest_author,
                email=found.manifest_email,
                bins=found.cli_names,
                owner=found.manifest_owner,
                repo_name=found.manifest_repo_name,
                named_bins=found.named_cli_names,
            )
            if found.owner is not None:  # git origin wins over the manifest
                proposal = node_proposal(manifest, found.owner, found.repo_name)
            else:
                proposal = node_proposal(manifest, manifest.owner, manifest.repo_name)
            # The first bin becomes app_name (and cli_name when hyphenated). Any
            # bin no proposed value covers would survive the press unchanged.
            covered = {
                found.npm_name,
                *(
                    proposal[key]
                    for key in ("app_name", "cli_name", "repo_name", "package_name")
                ),
            }
            if any(name not in covered for name in found.named_cli_names):
                return _several_bins_refusal(found.named_cli_names)
            unresolved = list(
                dict.fromkeys(
                    _NODE_PROPOSAL_KEYS[k]
                    for k in _NODE_PROPOSAL_KEYS
                    if proposal[k] is None
                )
            )
            if unresolved:
                return _fail(
                    f"no source-config at {SOURCE_CONFIG_REL} and package.json "
                    f"could not resolve: {', '.join(unresolved)}. Add the "
                    f"missing keys to package.json or write the source-config "
                    f"by hand."
                )
        elif found.source_kind == "cargo" and found.cargo is not None:
            if found.cargo.primary is None:
                return _fail(
                    f"no source-config at {SOURCE_CONFIG_REL} and the root "
                    "Cargo.toml is a virtual workspace with no primary crate. "
                    "Write the source-config by hand, naming one member as "
                    "package_name and every crate in [identity.cargo_names]."
                )
            proposal = cargo_proposal(found.cargo, found.owner, found.repo_name)
            unresolved = [k for k, v in proposal.items() if v is None]
            if unresolved:
                return _fail(
                    f"no source-config at {SOURCE_CONFIG_REL} and Cargo.toml "
                    f"could not resolve: {', '.join(unresolved)}. Add the "
                    "missing keys to Cargo.toml or write the source-config by "
                    "hand."
                )
        else:
            proposal = {
                "package_name": found.package_name,
                "repo_name": found.repo_name,
                "app_name": found.app_name,
                "author": found.author,
                "email": found.email,
                "owner": found.owner,
            }
            unresolved = [k for k, v in proposal.items() if v is None]
            if unresolved:
                return _fail(
                    f"no source-config at {SOURCE_CONFIG_REL} and discovery "
                    f"could not resolve: {', '.join(unresolved)}. Write the "
                    f"source-config by hand."
                )
            if found.node_checked and found.npm_name not in (
                None,
                found.repo_name,
                found.package_name,
            ):
                proposal["npm_name"] = found.npm_name
            if found.node_checked:
                # Without a declared cli_name, a distinct bin would survive
                # the press unchanged and still earn a clean exit.
                bins = _distinct_bins(
                    found, found.app_name, found.repo_name, found.package_name
                )
                if len(bins) > 1:
                    return _several_bins_refusal(bins)
                proposal["cli_name"] = bins[0] if bins else None
        try:
            candidate = Identity.from_mapping(
                {k: v for k, v in proposal.items() if v is not None},
                cargo_role_table(found.cargo) if found.cargo is not None else None,
            )
            candidate.validate()
        except ValidationError as exc:
            return _fail(f"discovered identity is invalid: {exc}")
        source = candidate
        write_pending = True
    problems, origin = _relax_origin_guard(
        source, found, dest, mismatches(source, found), accept_origin_mismatch
    )
    if found.cargo is not None:
        problems = [*problems, *cargo_problems(target, source, dest, rules)]
    if problems:
        print(
            "error: source-config does not match the target "
            "(refusing to press — this is the silent-half-rebrand guard):",
        )
        for p in problems:
            print(f"  {p}")
        return 2
    if found.cargo is not None:
        for warning in cargo_warnings(target, source, rules, dest):
            print(warning, file=sys.stderr)
    return source, write_pending, origin, found


def display_name_problem(source: Identity, dest: Identity) -> str | None:
    """Half-specified optional identity is refused (codesign sec-06).

    The press knows what to erase but not what to write — proceeding would
    ship a half-rebrand where every prose mention keeps the old product
    name. The same holds for ``npm_name`` and ``cli_name``, and for them the
    opposite direction is refused too: a value only the answers declare
    cannot be matched in the target. A source ``npm_name``/``cli_name`` equal
    to another source identity value must stay equal in the answers.
    """
    if source.display_name is not None and dest.display_name is None:
        return (
            f"source-config declares display_name "
            f"({source.display_name!r}) but the answers file does not — "
            f"add display_name to [answers]; press cannot know the new "
            f"display name"
        )
    source_values = source.as_dict()
    dest_values = dest.as_dict()
    for field_name in ("npm_name", "cli_name"):
        in_source = field_name in source_values
        in_dest = field_name in dest_values
        if in_source and not in_dest:
            return (
                f"source-config declares {field_name} "
                f"({source_values[field_name]!r}) but the answers file does "
                f"not — add {field_name} to [answers]; press cannot know the "
                f"new value"
            )
        if in_dest and not in_source:
            return (
                f"the answers file declares {field_name} "
                f"({dest_values[field_name]!r}) but the source-config does "
                f"not — add {field_name} to [identity] in the source-config; "
                f"press cannot know the value to replace"
            )
    for field_name in ("npm_name", "cli_name"):
        if field_name not in source_values:
            continue
        for other, value in source_values.items():
            if (
                other in (field_name, "app_name_upper")
                or value != (source_values[field_name])
            ):
                continue
            if dest_values[field_name] != dest_values[other]:
                return (
                    f"source {field_name} equals source {other} "
                    f"({value!r}) but the answers give them different values "
                    f"({dest_values[field_name]!r} vs {dest_values[other]!r}) "
                    f"— keep them equal in [answers]"
                )
    dest_cargo = dict(dest.cargo_names)
    for role, name in source.cargo_names:
        new = dest_cargo.get(role)
        if new is None:
            continue
        for other, value in source_values.items():
            if other == "app_name_upper":
                continue
            if value not in (name, cargo_ident(name)):
                continue
            # An exact match keeps its spelling; an identifier match keeps its form.
            expected = new if value == name else cargo_ident(new)
            # A hyphen-free source text is both forms, so either may follow. It
            # takes a hyphenated destination only through [[cargo_split]],
            # which cargo_identity_problem checks next.
            allowed = (
                {new, cargo_ident(new)} if name == cargo_ident(name) else {expected}
            )
            if dest_values.get(other) not in allowed:
                return (
                    f"source cargo_names role {role!r} ({name!r}) matches source "
                    f"{other} ({value!r}), but the answers give "
                    f"{dest_values.get(other)!r} where {expected!r} is required "
                    f"— keep them equal in [answers]"
                )
    return None


def _load_rules_and_removal_receipt(target: Path) -> tuple[SelectedRules, str | None]:
    """Capture one platform selection and read its correctly bounded receipt."""
    selected = load_selected_rules(target)
    return selected, removal_receipt_text(target, selected.rules)


@dataclass(frozen=True)
class _ReceiptPhases:
    edits: tuple[tuple[str, Sequence[str], str], ...]
    regenerations: tuple[tuple[str, Sequence[str]], ...]
    regenerate_dirs: tuple[tuple[str, str, Sequence[str], str], ...]
    resets: tuple[str, ...]
    exempt: tuple[tuple[str, str], ...]
    exempt_dirs: tuple[tuple[str, str], ...]


def _receipt_phases(
    edit_plans: Sequence[EditPlan],
    regen_plans: Sequence[RegenerationPlan],
    resets: Sequence[str],
    regenerated: Sequence[str],
    *,
    regen_dir_plans: Sequence[RegenerationDirPlan] = (),
    renames: Mapping[str, str] | None = None,
    dest: Identity | None = None,
) -> _ReceiptPhases:
    """Build identical planned/final rows from source-coordinate phase records."""
    file_regen_names = {plan.rule.file for plan in regen_plans}
    rename_map = renames or {}
    regen_dir_rows: list[tuple[str, str, Sequence[str], str]] = []
    exempt_dir_rows: list[tuple[str, str]] = []
    for plan in regen_dir_plans:
        if plan.rule.dir not in regenerated:
            continue
        dest_dir = resolve_regenerate_dir(plan.rule, rename_map, dest)
        reason = plan.rule.reason if plan.rule.verify_exempt else ""
        regen_dir_rows.append(
            (dest_dir, plan.rule.dir, (plan.executable, *plan.rule.command[1:]), reason)
        )
        if plan.rule.verify_exempt:
            exempt_dir_rows.append((dest_dir, plan.rule.reason))
    return _ReceiptPhases(
        # A failed edit withholds the receipt, so every planned edit is included.
        edits=tuple(
            (
                plan.rule.file,
                (plan.executable, *plan.rule.command[1:]),
                plan.rule.expect,
            )
            for plan in edit_plans
        ),
        regenerations=tuple(
            (plan.rule.file, (plan.executable, *plan.rule.command[1:]))
            for plan in regen_plans
            if plan.rule.file in regenerated
        ),
        regenerate_dirs=tuple(regen_dir_rows),
        resets=tuple(resets),
        exempt=(
            # Keep declared verify_exempt reasons verbatim (issue #81).
            *(
                (
                    rel,
                    next(
                        (
                            plan.rule.reason
                            for plan in regen_plans
                            if plan.rule.file == rel and plan.rule.verify_exempt
                        ),
                        "regenerated by declared command; validated by the "
                        "press's post-command scan (hermetic verify skips it)",
                    ),
                )
                for rel in regenerated
                if rel in file_regen_names
            ),
            *(
                (rel, "reset to the declared stub (scanned at plan time)")
                for rel in resets
            ),
        ),
        exempt_dirs=tuple(exempt_dir_rows),
    )


def _preflight_directory_receipt(
    source: Identity,
    dest: Identity,
    rules: Rules,
    removal_plan: RemovalPlan,
    previously_removed: Mapping[str, str],
    renames: Mapping[str, str],
    edit_plans: Sequence[EditPlan],
    regen_plans: Sequence[RegenerationPlan],
    resets: Sequence[str],
    platform: str | None,
    origin: OriginDecision | None,
    regen_dir_plans: Sequence[RegenerationDirPlan] = (),
) -> None:
    """Budget every potential successful row before the first target write."""
    if not (removal_plan.directories or removal_plan.retained_history):
        return
    removals, directories = removal_receipt_metadata(removal_plan, previously_removed)
    phases = _receipt_phases(
        edit_plans,
        regen_plans,
        resets,
        [plan.rule.file for plan in regen_plans]
        + [plan.rule.dir for plan in regen_dir_plans],
        regen_dir_plans=regen_dir_plans,
        renames=renames,
        dest=dest,
    )
    preflight_receipt(
        source,
        dest,
        regenerations=phases.regenerations,
        resets=phases.resets,
        removals=removals,
        exempt=phases.exempt,
        edits=phases.edits,
        platform=platform,
        origin=origin,
        clean=[rule.paths for rule in rules.clean],
        remove_dirs=directories,
        renames=renames,
        keep_names=rules.keep_names,
        regenerate_dirs=phases.regenerate_dirs,
        exempt_dirs=phases.exempt_dirs,
    )


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="tpress rebrand", description=__doc__)
    parser.add_argument("--target", type=Path, required=True)
    parser.add_argument("--config", type=Path, help="answers TOML (TO identity)")
    parser.add_argument("--source-config", type=Path, dest="source_config")
    parser.add_argument("--accept-discovery", action="store_true")
    parser.add_argument(
        "--accept-origin-mismatch",
        action="store_true",
        dest="accept_origin_mismatch",
        help=(
            "proceed when origin's owner/repo_name match neither the "
            "source-config nor the destination; prints each mismatch and "
            "records it in the receipt. Never covers pyproject-derived fields."
        ),
    )
    parser.add_argument("--dry-run", action="store_true")
    parser.add_argument(
        "--force",
        action="store_true",
        help=(
            "override safety guards, including an existing receipt or "
            "unavailable atomic rename support"
        ),
    )
    parser.add_argument("--allow-dirty", action="store_true")
    parser.add_argument(
        "--diagnostics-json",
        action="store_true",
        help=(
            "on a structured refusal, print a JSON diagnostic instead of "
            "prose; exit code unchanged"
        ),
    )
    parser.add_argument(
        "--verbose",
        action="store_true",
        help="show the bounded reset content excerpts in the plan",
    )
    args = parser.parse_args(argv)

    target = args.target.resolve()
    try:
        problem = check_preconditions(target, args.force, args.allow_dirty)
        if problem is not None:
            if problem == _EXISTING_RECEIPT_PROBLEM:
                # Preserve legacy decoding diagnostics on this refusal only.
                # Selected directory rules still require the bounded reader.
                _load_rules_and_removal_receipt(target)
            return _fail(problem)

        # Language guard: a multi-language target must declare which
        # languages the press checks. Runs before any source or answers work.
        # This is the run's one platform selection and receipt read.
        selected, receipt_text = _load_rules_and_removal_receipt(target)
        rules = selected.rules
        languages = check_target_languages(
            target,
            rules.languages,
            [rule.file for rule in rules.remove],
        )

        # The answers file is read BEFORE the guard so the guard can ask
        # whether origin already names the destination (E1). It is a pure
        # read: the only write in this function stays deferred behind every
        # exit-2 gate, so "exit 2 means no writes" is unaffected. A malformed
        # answers file now reports before the guard does.
        dest = load_answers(args.config) if args.config is not None else None

        resolved = _resolve_source(
            target,
            args.source_config,
            args.accept_discovery,
            dest,
            args.accept_origin_mismatch,
            languages,
            rules,
        )
        if isinstance(resolved, int):
            return resolved
        source, write_pending, origin, found = resolved
        for warning in manifest_warnings(source, found):
            print(warning, file=sys.stderr)
        if write_pending and not args.accept_discovery:
            print(
                f"no source-config found at {SOURCE_CONFIG_REL}.\n"
                f"Discovery proposes:\n\n{render_source_config(source)}\n"
                f"Save it there (and commit), or re-run with "
                f"--accept-discovery to write + use it.",
            )
            return 2

        if dest is None:
            return _fail("--config ANSWERS.toml is required")
        rules = render_package_paths(rules, source)

        split_declared = [split.role for split in rules.cargo_split]
        split_roles = cargo_split_roles(source, dest, split_declared)
        display_problem = display_name_problem(source, dest)
        if display_problem is not None:
            return _fail(display_problem)
        split_problems, split_warnings = cargo_split_problems(
            source, dest, split_declared, pressed=receipt_present(target)
        )
        other_languages = sorted({"python", "node"} & set(languages.checked))
        if split_declared and other_languages:
            split_problems.append(
                f"[[cargo_split]] supports Rust-only targets, but this press also "
                f"checks {other_languages!r}, whose names would take the package "
                "spelling"
            )
        if split_problems:
            return _fail("\n  ".join(split_problems))
        cargo_problem = cargo_identity_problem(source, dest, split_roles=split_roles)
        if cargo_problem is not None:
            return _fail(cargo_problem)

        if source == dest:
            message = (
                "source and destination identities are identical — nothing to press"
            )
            if not receipt_present(target):
                # A press that rewrote press-source.toml but died before its
                # receipt landed leaves exactly this state: the target already
                # declares the DESTINATION while nothing records a completed
                # press, so a plain retry stops here with nothing to do. Name
                # the restore path rather than leaving the operator to infer
                # it from a message about identical identities.
                message += (
                    f"\nno receipt either: an interrupted press may have left "
                    f"this state — {_partial_rewrite_restore_hint(target)}, "
                    f"then press again"
                )
            return _fail(message)
        # Pipeline stability, ambiguity, and termination are validated together
        # by build_plan before any write.  Keeping the target rules here ensures
        # the adapter preserves each field's effective substring posture.
        validate_keep_names(rules.keep_names, source, dest)
        split_target = cargo_split_target_problems(target, source, dest, rules)
        if split_target:
            print(
                "error: [[cargo_split]] cannot choose every spelling — nothing "
                "written:",
                file=sys.stderr,
            )
            for problem in split_target:
                print(f"  {problem}", file=sys.stderr)
            return 2
        prior_removed = removed_files_from_receipt(receipt_text)
        preflight_snapshot = capture_surface_snapshot(target)
        removal_plan = plan_removals(
            target,
            rules,
            source=source,
            receipt_text=receipt_text,
            legacy_removed=prior_removed,
            snapshot=preflight_snapshot,
        )
        removal_receipt_metadata(removal_plan, prior_removed)
        effective_rules = removal_rules_view(rules, removal_plan)
        baml_problems = undeclared_baml_client_problems(
            target, source, rules, snapshot=preflight_snapshot
        )
        if baml_problems:
            for problem in baml_problems:
                print(f"error: {problem}", file=sys.stderr)
            return 2
        plan = build_plan(
            target, source, dest, effective_rules, snapshot=preflight_snapshot
        )
        validate_removal_conflicts(rules, removal_plan, plan.renames)
        removal_receipt_metadata(
            translate_removal_plan(removal_plan, plan.renames), prior_removed
        )
        rename_preflight = preflight_rename_noreplace(
            target,
            plan.table.rename_plan if plan.table is not None else plan.renames,
            allow_unsafe=True,
            operational=not args.dry_run,
        )
        if not rename_preflight.atomic:
            print(
                "warning: planned path renames cannot use atomic "
                "no-replacement protection",
                file=sys.stderr,
            )
            for problem in rename_preflight.problems:
                print(f"  {problem}", file=sys.stderr)
            if args.dry_run:
                print(
                    "warning: dry-run remains read-only; a real apply requires "
                    "--force to accept the overwrite risk",
                    file=sys.stderr,
                )
            elif args.force:
                print(
                    "warning: proceeding because --force permits a guarded "
                    "non-atomic fallback; a destination created during the "
                    "final race window may be overwritten",
                    file=sys.stderr,
                )
            else:
                return _fail(
                    "refusing a non-atomic rename; re-run with --force only "
                    "if you accept the risk that a concurrently created "
                    "destination may be overwritten"
                )
        # Plan-time gates for both declared mechanisms (P04 D1/D2/D5, P05
        # D5): output/target state, stale path-bearing argv against THIS
        # plan's rename set, executable resolution under the deny-by-default
        # env, stub scans, and the translated reset-path identity scan — all
        # before any write, under the exit-2-nothing-written contract
        # (dry-run included).
        gate_problems = preflight_excluded_files(
            target, effective_rules, snapshot=preflight_snapshot
        )
        # Edit problems are collected BEFORE regeneration problems so a
        # refusal listing both reads in the order the phases actually run
        # (E4): every edit precedes every regeneration. Edits are planned
        # with the SAME machinery and feed the SAME gate — a missing edit
        # tool or an unpressable edit target refuses at exit 2 with nothing
        # written, before the rewrite pass the edit would have amended.
        gate_problems += preflight_edit_targets(
            target, rules, snapshot=preflight_snapshot
        )
        edit_plans, edit_problems = plan_edits(
            target, rules.edit, renamed=frozenset(plan.renames)
        )
        gate_problems += edit_problems
        gate_problems += preflight_regenerate_outputs(
            target, rules, snapshot=preflight_snapshot
        )
        regen_plans, plan_problems = plan_regenerate_commands(
            target, rules.regenerate, renamed=frozenset(plan.renames)
        )
        gate_problems += plan_problems
        gate_problems += preflight_regenerate_dirs(
            target,
            rules,
            renames=plan.renames,
            dest=dest,
            snapshot=preflight_snapshot,
        )
        regen_dir_plans, dir_plan_problems = plan_regenerate_dirs(
            target, rules.regenerate_dirs, renamed=frozenset(plan.renames)
        )
        gate_problems += dir_plan_problems
        reset_previews, reset_problems = preflight_reset_targets(
            target,
            rules,
            source=source,
            dest=dest,
            renames=plan.renames,
            rendered_rules=plan.rendered_rules,
            table=plan.table,
        )
        gate_problems += reset_problems
        gate_problems += preflight_remove_targets(
            target, rules, previously_removed=frozenset(prior_removed)
        )
        gate_problems += frozen_remove_command_conflicts(
            rules, removal_plan, plan.renames
        )
        if plan.table is not None:
            try:
                validate_reset_visibility(
                    target,
                    plan.table.rename_plan,
                    tuple(
                        (preview.rule.file, preview.stub_text)
                        for preview in reset_previews
                    ),
                )
            except SafetyError as exc:
                gate_problems.append(str(exc))
        if gate_problems:
            print(
                "error: declared edit/regeneration/reset/removal cannot run — "
                "nothing written:",
                file=sys.stderr,
            )
            for problem in gate_problems:
                print(f"  {problem}", file=sys.stderr)
            return 2
        verify_cfg = load_verify_config(target)
        keep_check = check_target_keep_names(
            target,
            source,
            dest,
            rules,
            frozenset(member.current_file for member in removal_plan.members),
            languages.checked,
            verify_config=verify_cfg,
            snapshot=preflight_snapshot,
        )
        if keep_check.undeclared:
            print(render_undeclared(keep_check.undeclared, source), file=sys.stderr)
            return 1
        _preflight_directory_receipt(
            source,
            dest,
            rules,
            removal_plan,
            prior_removed,
            plan.renames,
            edit_plans,
            regen_plans,
            [preview.rule.file for preview in reset_previews],
            selected.platform,
            origin,
            regen_dir_plans=regen_dir_plans,
        )
        # Announced only now: every plan-time gate (including the closure
        # refusal that owns stdout under --diagnostics-json) is behind us,
        # so a notice or warning can no longer precede a refusal on the same
        # stream.
        for line in render_ignored_languages(languages):
            print(line, file=sys.stderr)
        for warning in split_warnings:
            print(warning, file=sys.stderr)
        for line in render_stale(keep_check.stale):
            print(line, file=sys.stderr)
        for notice in _render_origin_notices(origin, source, dest):
            print(notice)
        for warning in _render_origin_mismatch_warnings(origin, source, dest, found):
            print(warning)
        print(f"Platform: {selected.platform}")
        print(plan.render())
        if rules.keep_names:
            print(f"Kept names (keep_names): {', '.join(rules.keep_names)}")
        # Phase order (E4): every edit runs before every regeneration, so the
        # plan the operator approves reads in the order execution will take.
        if edit_plans:
            print(render_edit_plan(edit_plans))
        if regen_plans or regen_dir_plans:
            print(render_regenerate_plan(regen_plans, regen_dir_plans))
        if reset_previews:
            print(render_reset_plan(reset_previews, verbose=args.verbose))
        if removal_plan.members or removal_plan.directories:
            print(render_frozen_remove_plan(removal_plan))
        for warning in plan.removal_warnings:
            print(warning)
        for warning in plan.prefix_warnings:
            print(warning)
        if "press" in plan.stray_press_dirs:
            action = "would" if args.dry_run else "will"
            print(
                f"warning: existing press/ {action} also hold Template Press "
                "configuration and receipts. Other files follow the normal "
                "rewrite and leak-scan rules. Git-ignored untracked files "
                "are excluded.",
                file=sys.stderr,
            )
        strays = [
            directory for directory in plan.stray_press_dirs if directory != "press"
        ]
        if strays:
            print(
                "warning: these press/ director(ies) are NOT this tool's "
                "control dir (no press-*.toml marker); their contents are "
                "rewritten and leak-scanned as ordinary content — review:",
                file=sys.stderr,
            )
            for stray in strays:
                print(f"  {stray}", file=sys.stderr)
        if args.dry_run:
            if write_pending:
                print(f"(dry run) would write {SOURCE_CONFIG_REL} from discovery")
            print("(dry run — nothing applied)")
            return 0
        # LAST gate before apply: every exit-2 path (rules/plan included) is
        # behind us, so the deferred source-config write can no longer be
        # followed by a "no writes" exit code.
        if args.force and invalidate_receipt(target):
            # Before the first mutation (P04-T16): a failed forced re-press
            # must not leave the old receipt advertising a verified press.
            print(f"prior receipt invalidated ({RECEIPT_REL})")
        if write_pending:
            write_control(target, SOURCE_CONFIG_REL, render_source_config(source))
            print(f"wrote {SOURCE_CONFIG_REL} from discovery")
    except (
        ValidationError,
        tomllib.TOMLDecodeError,
        OSError,
        subprocess.CalledProcessError,
        SafetyError,
    ) as exc:
        if isinstance(exc, RenameClosureUnauthorized):
            return _report_closure_refusal(exc, target, rules, args.diagnostics_json)
        return _fail(str(exc))
    outcome = _press(
        target,
        source,
        dest,
        rules,
        regen_plans,
        [(preview.rule, preview.stub_text) for preview in reset_previews],
        edit_plans=edit_plans,
        regen_dir_plans=regen_dir_plans,
        previously_removed=prior_removed,
        removal_plan=removal_plan,
        platform=selected.platform,
        rename_preflight=rename_preflight,
        allow_unsafe_rename=args.force,
        rendered_rules=plan.rendered_rules,
        table=plan.table,
        origin=origin,
    )
    return 1 if (outcome.env_error is not None or outcome.leaked) else 0


@dataclass
class PressOutcome:
    """Structurally distinguishes an env/tool failure from a doctor leak.

    `renamed`/`regenerated` carry `ApplyReport` provenance through to callers
    even on failure (empty when `apply` itself never completed).
    """

    leaked: bool
    renamed: list[tuple[str, str]]
    regenerated: list[str]
    env_error: str | None


def _print_skipped_review(
    skipped: Sequence[str], *, file: TextIO | None = None
) -> None:
    if not skipped:
        return
    print("skipped (review):", file=file)
    for entry in skipped:
        print(f"  {_printable_or_repr(entry)}", file=file)


def _pressed_tree_fails_verify(
    target: Path,
    dest: Identity,
    write_press_receipt: Callable[[Path], Path],
    *,
    snapshot: SurfaceSnapshot | None = None,
) -> bool:
    """True when `press verify` would exit 1 once this press completes.

    Verify hunts the identity in the source-config, which a press replaces
    with ``dest``, so the check runs on a private copy holding the same
    source-config, receipt, and settled origin the real target will have.
    Exit 2 means verify could not reach its leak scan and keeps today's outcome.
    A failure building the copy is treated the same way, as standalone verify
    reports its own copy failures as exit 2. A verify exit 1 still blocks when
    removing the copy fails afterward.
    """
    output = io.StringIO()
    code: int | None = None
    try:
        with owned_sandbox(target) as root:
            sandbox = make_sandbox(target, root, snapshot=snapshot)
            write_control(sandbox.path, SOURCE_CONFIG_REL, render_source_config(dest))
            write_press_receipt(sandbox.path)
            subprocess.run(  # noqa: S603 # nosec B603 B607
                [  # noqa: S607
                    "git",
                    "-C",
                    str(sandbox.path),
                    *git_hardening_args(),
                    "remote",
                    "add",
                    "origin",
                    f"https://github.com/{dest.owner}/{dest.repo_name}.git",
                ],
                check=True,
                capture_output=True,
                env=scrubbed_git_env(),
            )
            with (
                contextlib.redirect_stdout(output),
                contextlib.redirect_stderr(output),
            ):
                code = verify_owned_sandbox(sandbox, target)
    except (SafetyError, ValidationError, OSError, subprocess.CalledProcessError):
        if code != 1:
            return False
    if code != 1:
        return False
    print(output.getvalue(), end="", file=sys.stderr)
    print("error: press verify would fail — no receipt written", file=sys.stderr)
    print(_partial_rewrite_restore_hint(target), file=sys.stderr)
    return True


def _press(
    target: Path,
    source: Identity,
    dest: Identity,
    rules: Rules,
    regen_plans: list[RegenerationPlan],
    resets: list[tuple[ResetRule, str]],
    *,
    edit_plans: list[EditPlan] | None = None,
    regen_dir_plans: list[RegenerationDirPlan] | None = None,
    previously_removed: dict[str, str] | None = None,
    removal_plan: RemovalPlan | None = None,
    platform: str | None = None,
    rename_preflight: RenamePreflight | None = None,
    allow_unsafe_rename: bool = False,
    rendered_rules: list[tuple[ReplaceRule, str, str]] | None = None,
    table: SubstitutionTable | None = None,
    origin: OriginDecision | None = None,
) -> PressOutcome:
    legacy_removed_was_supplied = previously_removed is not None
    if previously_removed is None:
        previously_removed = {}
    if edit_plans is None:
        edit_plans = []
    if regen_dir_plans is None:
        regen_dir_plans = []
    try:
        if removal_plan is None and rules.remove_dirs:
            receipt_text = removal_receipt_text(target, rules)
            removal_plan = plan_removals(
                target,
                rules,
                source=source,
                receipt_text=receipt_text,
                legacy_removed=(
                    previously_removed if legacy_removed_was_supplied else {}
                ),
            )
        if removal_plan is not None:
            removal_receipt_metadata(removal_plan, previously_removed)
        effective_rules = (
            removal_rules_view(rules, removal_plan)
            if removal_plan is not None
            else rules
        )
        if table is None:
            fallback_plan = build_plan(target, source, dest, effective_rules)
            rendered_rules = fallback_plan.rendered_rules
            table = fallback_plan.table
        elif rendered_rules is None:
            rendered_rules = declared_rule_triples(table)
        if removal_plan is not None:
            validate_removal_plan(removal_plan)
            if table is None:
                raise SafetyError(
                    "substitution table is unavailable at removal preflight"
                )
            projected = table.rename_plan.as_mapping()
            validate_removal_conflicts(rules, removal_plan, projected)
            removal_receipt_metadata(
                translate_removal_plan(removal_plan, projected), previously_removed
            )
            conflicts = frozen_remove_command_conflicts(rules, removal_plan, projected)
            if conflicts:
                raise SafetyError("; ".join(conflicts))
            _preflight_directory_receipt(
                source,
                dest,
                rules,
                removal_plan,
                previously_removed,
                projected,
                edit_plans,
                regen_plans,
                [rule.file for rule, _stub in resets],
                platform,
                origin,
                regen_dir_plans=regen_dir_plans,
            )
    except (
        ValidationError,
        OSError,
        subprocess.CalledProcessError,
        SafetyError,
    ) as exc:
        print(f"error: {exc} — nothing applied", file=sys.stderr)
        return PressOutcome(False, [], [], env_error=str(exc))
    report = None
    control_snapshot: dict[str, bytes | None] = {}
    restore_controls_on_exception = False
    mutation_incomplete = False
    try:
        if table is None:
            raise SafetyError("substitution table is unavailable at mutation boundary")
        revalidate_substitution_table(target, table)
        validate_reset_visibility(
            target,
            table.rename_plan,
            tuple((rule.file, stub) for rule, stub in resets),
        )
        # Reset takes position ZERO (P05 D5): declared paths are consumed in
        # SOURCE coordinates before the rename pass moves anything. A raise
        # here aborts the press (no receipt) — git is the undo button.
        mutation_incomplete = True
        reset_done = apply_resets(target, resets)
        report = apply(
            target,
            source,
            dest,
            rules,
            allow_unsafe_rename=allow_unsafe_rename,
            rename_preflight=rename_preflight,
            table=table,
            _skip_revalidation=not reset_done,
        )
        report.reset.extend(reset_done)
        # Declared removals run right after the rewrite/rename passes, at
        # their post-rename locations (P08 T2) — before any declared command
        # so a regeneration never observes a doomed file.
        removed_rels = (
            apply_removal_plan(target, removal_plan, dict(report.renamed))
            if removal_plan is not None
            else apply_removals(
                target,
                rules,
                dict(report.renamed),
                previously_removed=frozenset(previously_removed),
            )
        )
        report.removed.extend(removed_rels)
        # Declared commands run against the FINAL tree: declared paths are
        # translated through the apply-time rename report (P04 D1). The
        # Press-owned control files and Git visibility inputs are snapshotted
        # before the first command and revalidated after the last. Reservation
        # alone is not protection because a command can mutate arbitrary files.
        # E11: gated on ANY declared command, not on regenerations alone. An
        # edits-only target runs commands too, and a command is a command —
        # one that rewrites press-rules.toml or changes Git's ignore policy
        # mid-press is exactly as unsafe whether or not a [[regenerate]]
        # happens to be declared beside it.
        any_command = bool(edit_plans) or bool(regen_plans) or bool(regen_dir_plans)
        control_snapshot = snapshot_control_files(target) if any_command else {}
        visibility_snapshot = snapshot_visibility_state(target) if any_command else None
        # A pinned executable can disappear between planning and launch (for
        # example, an earlier declared command can delete a later
        # target-relative executable). subprocess.run then raises instead of
        # returning a nonzero status, so the explicit failed_edits/failed_locks
        # branches below never run. From this point onward, every exceptional
        # exit must restore the same control snapshot those branches restore.
        restore_controls_on_exception = any_command
        # Phase order (E4): EVERY edit runs after the renames and before EVERY
        # regeneration, in declaration order — so a regeneration observes the
        # edited tree, which is the composition targets actually need
        # (bump the version, then rebuild the lockfile from it).
        failed_edits = execute_edits(
            target,
            edit_plans,
            dict(report.renamed),
            report,
            source=source,
            dest=dest,
            rules=rules,
            rendered_rules=rendered_rules,
            table=table,
        )
        if failed_edits:
            # Regeneration-equivalent failure handling: restore what a failed
            # command may have tampered with, withhold the receipt, exit 1.
            # The wording differs because an edit receives no command-based
            # exemption: the incompleteness is in its own declared postcondition,
            # regardless of whether target-wide verify_ignore later omits it from
            # doctor and hermetic-verify inventories.
            restore_problems = restore_control_files(target, control_snapshot)
            print(
                f"error: declared edit failed for {', '.join(failed_edits)} — the "
                f"file did not reach the state its [[edit]] declaration promised, "
                f"so this rebrand is INCOMPLETE; no receipt written. "
                f"{_partial_rewrite_restore_hint(target)}. Fix the command or "
                f"the declaration, then re-run with --force.",
                file=sys.stderr,
            )
            _report_control_restore_problems(restore_problems)
            if report.skipped:
                print("skipped (review):", file=sys.stderr)
                for entry in report.skipped:
                    print(f"  {entry}", file=sys.stderr)
            print(report.render(), file=sys.stderr)
            return PressOutcome(
                False,
                report.renamed,
                report.regenerated,
                env_error=f"declared edit failed for {', '.join(failed_edits)}",
            )
        failed_locks = execute_regenerations(
            target,
            regen_plans,
            dict(report.renamed),
            report,
            source=source,
            dest=dest,
            rules=rules,
            rendered_rules=rendered_rules,
            table=table,
        )
        failed_locks += execute_dir_regenerations(
            target,
            regen_dir_plans,
            dict(report.renamed),
            report,
            source=source,
            dest=dest,
            rules=rules,
            rendered_rules=rendered_rules,
            table=table,
        )
        if failed_locks:
            # A failed command must not leave a tampered/planted control
            # file behind (codex 3654736777) — restore the snapshot before
            # reporting; {} when no commands ran.
            restore_problems = restore_control_files(target, control_snapshot)
            print(
                f"error: regeneration of {', '.join(failed_locks)} failed — the "
                f"regenerated output still carries the old identity or failed its "
                f"postcondition and is exempt from the doctor scan, so this rebrand "
                f"is INCOMPLETE; no receipt written. "
                f"{_partial_rewrite_restore_hint(target)}. Fix the command or the "
                f"declaration, then re-run with --force.",
                file=sys.stderr,
            )
            _report_control_restore_problems(restore_problems)
            # The per-file reason lives in report.skipped; without it the
            # failure is undiagnosable from the output (dogfood run 4
            # PROBLEM-23 — the reason was only printed on the success path).
            if report.skipped:
                print("skipped (review):", file=sys.stderr)
                for entry in report.skipped:
                    print(f"  {entry}", file=sys.stderr)
            print(report.render(), file=sys.stderr)
            return PressOutcome(
                False,
                report.renamed,
                report.regenerated,
                env_error=f"regeneration of {', '.join(failed_locks)} failed",
            )
        if any_command:
            # Final validation pass (D3): edits, outputs, reset stubs, and the
            # control-file snapshot — a later command corrupting an earlier
            # result is invisible to every downstream inventory. Edits are
            # rechecked here (expect included) because they run FIRST: a
            # regeneration is the one thing positioned to undo one.
            post_problems = final_validation_pass(
                target,
                regen_plans,
                resets,
                dict(report.renamed),
                source=source,
                dest=dest,
                rules=rules,
                rendered_rules=rendered_rules,
                table=table,
                edits=edit_plans,
                dir_plans=regen_dir_plans,
            )
            post_problems += validate_control_files(target, control_snapshot)
            if visibility_snapshot is not None:
                post_problems += validate_visibility_state(target, visibility_snapshot)
            if post_problems:
                restore_problems = restore_control_files(target, control_snapshot)
                print(
                    "error: post-regeneration validation failed — no receipt written:",
                    file=sys.stderr,
                )
                for problem in post_problems:
                    print(f"  {problem}", file=sys.stderr)
                _report_control_restore_problems(restore_problems)
                print(_partial_rewrite_restore_hint(target), file=sys.stderr)
                print(report.render(), file=sys.stderr)
                return PressOutcome(
                    False,
                    report.renamed,
                    report.regenerated,
                    env_error="post-regeneration validation failed",
                )
            # Every command-owned effect on ROOT_CONTROL has now been
            # revalidated. Past this boundary, source-config and receipt
            # writes are the press's own successful output; a later reporting
            # error must not roll them back to the pre-command snapshot.
            restore_controls_on_exception = False
        # Verification never honors target-side REWRITE exclusions (EMP-01):
        # neither extra_exclude_files nor extra_exclude_dirs can hide content
        # from the doctor. The only sanctioned exemption is the explicit,
        # committed verify_ignore list — the deliberate ignore set.
        doctor_rules = Rules(
            exclude_dirs=DEFAULT_RULES.exclude_dirs | rules.verify_ignore,
            exclude_files=DEFAULT_RULES.exclude_files,
            regenerate=rules.regenerate,
            verify_ignore=rules.verify_ignore,
            keep_names=rules.keep_names,
            regenerate_dirs=rules.regenerate_dirs,
        )
        post_snapshot = capture_surface_snapshot(target)
        leaks = find_leaks(
            target,
            source,
            doctor_rules,
            dest=dest,
            display_form_names=rules.display_forms,
            substring_fields=rules.substring_rewrite_fields,
            rendered_rules=rendered_rules,
            renamed=report.renamed,
            table=table,
            snapshot=post_snapshot,
        )
        if leaks:
            print(render_leak_report(leaks), file=sys.stderr)
            print(report.render(), file=sys.stderr)
            return PressOutcome(
                True, report.renamed, report.regenerated, env_error=None
            )
        # A reset, edit, regeneration, or rename can change a root manifest,
        # so the pressed tree must still pass the guard `press verify` applies.
        check_target_languages(target, rules.languages, ())
        all_directories: tuple[DirectoryRemoval, ...] = ()
        if removal_plan is None:
            removals = [
                # Recorded in DECLARED (source) coordinates, matching
                # [[press.regenerate]] — that is the coordinate every later
                # consumer (re-press preflight, verify tri-state) compares
                # against, and press-rules.toml is never rewritten. A target
                # satisfied by a PRIOR press carries forward, so the
                # satisfied-chain survives any number of re-presses.
                (rule.file, rule.reason)
                for rule in rules.remove
                if translate_path(rule.file, dict(report.renamed)) in report.removed
                or rule.file in previously_removed
            ] + [
                # Prior records with no active declaration on THIS platform
                # (or whose declaration was retired) carry forward with
                # their recorded reasons: a cross-platform re-press must
                # not drop another platform's satisfied removals.
                (file, reason)
                for file, reason in previously_removed.items()
                if file not in {rule.file for rule in rules.remove}
            ]
        else:
            translated = translate_removal_plan(removal_plan, dict(report.renamed))
            removals, all_directories = removal_receipt_metadata(
                translated, previously_removed, removed=report.removed
            )
        phases = _receipt_phases(
            edit_plans,
            regen_plans,
            report.reset,
            report.regenerated,
            regen_dir_plans=regen_dir_plans,
            renames=dict(report.renamed),
            dest=dest,
        )

        def write_press_receipt(root: Path) -> Path:
            return write_receipt(
                root,
                source,
                dest,
                report,
                platform=platform,
                origin=origin,
                clean=[rule.paths for rule in rules.clean],
                edits=phases.edits,
                regenerations=phases.regenerations,
                resets=phases.resets,
                removals=removals,
                remove_dirs=all_directories,
                exempt=phases.exempt,
                keep_names=rules.keep_names,
                regenerate_dirs=phases.regenerate_dirs,
                exempt_dirs=phases.exempt_dirs,
            )

        if _pressed_tree_fails_verify(
            target, dest, write_press_receipt, snapshot=post_snapshot
        ):
            print(report.render(), file=sys.stderr)
            _print_skipped_review(report.skipped, file=sys.stderr)
            return PressOutcome(
                True, report.renamed, report.regenerated, env_error=None
            )
        write_control(target, SOURCE_CONFIG_REL, render_source_config(dest))
        # The receipt is the LAST write of a successful press (P12 fix
        # round 1): it means "this rebrand completed and was verified" and it
        # guards re-runs, so it must not survive a failure of the
        # source-config write ABOVE. Ordered this way, an OSError there leaves
        # no receipt and the press can be re-run without --force. Nothing
        # between the two writes reads the receipt.
        receipt_path = write_press_receipt(target)
        # The receipt is the durable completion boundary. Interruptions during
        # the success-reporting prints below must not advise rolling back a
        # completed, verified press.
        mutation_incomplete = False
        print(report.render())
        _print_skipped_review(report.skipped)
        print(f"verified: no identity leftovers. receipt: {receipt_path}")
        print(f"updated {SOURCE_CONFIG_REL} to the new identity")
        return PressOutcome(False, report.renamed, report.regenerated, env_error=None)
    except (
        FileNotFoundError,
        OSError,
        subprocess.CalledProcessError,
        SafetyError,
        ValidationError,
    ) as exc:
        restore_problems: list[str] = []
        if restore_controls_on_exception:
            restore_problems = restore_control_files(target, control_snapshot)
        # Exit 2 (main's pre-_press gate) means "nothing applied"; a
        # mid-mutation failure here is not that — target may be PARTIALLY
        # rewritten.
        if isinstance(exc, RenameClosureUnauthorized):
            # The tree changed between planning and apply (e.g. a new
            # ignored file appeared under a renamed prefix): print the same
            # aggregated findings + remedy argv as the plan-time refusal,
            # never JSON here (the plan already printed to stdout), THEN the
            # same restoration guidance the generic branch below prints —
            # without changing this site's exit-1 partial-rewrite contract.
            _print_closure_refusal_prose(exc, target, rules)
            print(_partial_rewrite_restore_hint(target), file=sys.stderr)
        else:
            message = f"error: {exc}"
            if mutation_incomplete:
                message += f" — {_partial_rewrite_restore_hint(target)}"
            print(message, file=sys.stderr)
        _report_control_restore_problems(restore_problems)
        return PressOutcome(
            False,
            report.renamed if report else [],
            report.regenerated if report else [],
            env_error=str(exc),
        )
    except BaseException:
        # KeyboardInterrupt and SystemExit are deliberately re-raised, but an
        # interruption during the armed command phase must not leave a forged
        # receipt or altered rules behind. An interruption can also land while
        # apply() is mutating the tree before command recovery is armed, so the
        # broader partial-rewrite guidance spans the incomplete-mutation window.
        restore_problems = []
        if restore_controls_on_exception:
            restore_problems = restore_control_files(target, control_snapshot)
        if mutation_incomplete:
            print(_partial_rewrite_restore_hint(target), file=sys.stderr)
        _report_control_restore_problems(restore_problems)
        raise


if __name__ == "__main__":
    raise SystemExit(main())
