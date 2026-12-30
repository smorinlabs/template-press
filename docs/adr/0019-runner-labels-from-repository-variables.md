# 0019. Runner labels from repository variables

- **Status:** Accepted
- **Date:** 2026-12-29
- **Deciders:** Steve Morin
- **Related:** `AGENTS.md` ("CI runners"), `tests/test_workflow_runners.py`

## Context

This repository has already run its CI on another runner provider and moved
back. With fixed labels, each move edits nearly every workflow. The owner now
uses such a provider in some private repositories and wants a change of
provider to be a setting.

## Decision

We will pick every job's runner through a repository variable whose default is
the GitHub-hosted label the job already used:

| Variable | Used by |
|---|---|
| `RUNNER_UBUNTU`, `RUNNER_MACOS`, `RUNNER_WINDOWS` | ordinary jobs |
| `RUNNER_PROTECTED_UBUNTU` | jobs that can receive keys, or that publish |

- No variable is set here, so no job changes machine. This repository is
  public, and code in pull requests from forks must run only on GitHub-hosted
  runners.
- `RUNNER_PROTECTED_*` stays unset in every repository.
- Variables are set on one repository, never on the organization, which would
  move every repository at once.
- `difftree-pr-comment.yml` keeps its fixed label, because it is an unmodified
  copy of a shared file whose header asks for that.

`tests/test_workflow_runners.py` accepts only these expressions and rejects an
ordinary runner variable in any workflow that uses a configured secret.
`.github/actionlint.yaml` lists the variable names, so a misspelled name fails
the linter.

## Consequences

- A change of provider takes effect on the next run and is undone by deleting
  the variable.
- `luxor runners migrate` rewrites fixed labels and leaves expressions alone,
  so it can no longer move the key-holding jobs.
- A mistyped value is not caught by the linter: the job waits for a runner that
  does not exist. After changing a value, check which runner the next run used.
- Nothing in CI prevents someone from setting a `RUNNER_PROTECTED_*` variable to
  a third-party runner.
