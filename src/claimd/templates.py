"""GitHub collaboration templates for open-source repositories.

`claimd init --with-templates` writes these files under ``.github/`` so that
community contributions arrive in a machine-parseable shape:

* Bug/feature issue forms triage first (``status:triage``), never directly
  ``status:claim-ready`` -- a human decides when work is ready for automation.
* A PR template that forces the reporter to state root cause, validation and
  an explicit human merge checklist (claimd never merges).
* CODEOWNERS so review routing is explicit.

Everything here is pure standard library; rendering is plain f-string
interpolation to keep the zero-dependency guarantee.
"""

from __future__ import annotations

from pathlib import Path

ISSUE_TEMPLATE_CONFIG_YML = """# yaml-language-server: $schema=https://json.schemastore.org/github-issue-config.json
blank_issues_enabled: false
contact_links:
  - name: Questions & Discussions
    url: {discussions_url}
    about: Ask usage questions or discuss ideas before opening an issue.
"""

ISSUE_TEMPLATE_BUG_YML = """name: Bug report
description: Report a reproducible defect. Triage happens before automation.
title: "[Bug]: "
labels: ["bug", "status:triage"]
body:
  - type: markdown
    attributes:
      value: |
        Thanks for reporting. Do **not** add the claim-ready label yourself --
        a maintainer triages the report and decides when automation may pick it up.
  - type: textarea
    id: reproduction
    attributes:
      label: Reproduction steps
      description: Exact commands or UI steps that reproduce the problem.
      placeholder: |
        1. Run `claimd doctor`
        2. ...
    validations:
      required: true
  - type: textarea
    id: expected
    attributes:
      label: Expected behavior
    validations:
      required: true
  - type: textarea
    id: actual
    attributes:
      label: Actual behavior
      description: Include the full error output or traceback.
    validations:
      required: true
  - type: textarea
    id: environment
    attributes:
      label: Environment
      description: OS, Python version, claimd version, and the agent runner used.
      value: |
        - OS:
        - Python:
        - claimd:
        - Agent runner:
    validations:
      required: true
  - type: checkboxes
    id: confirmation
    attributes:
      label: Confirmation
      options:
        - label: I searched existing issues and this is not a duplicate.
          required: true
"""

ISSUE_TEMPLATE_FEATURE_YML = """name: Feature request
description: Propose a capability or design change.
title: "[Feature]: "
labels: ["enhancement", "status:triage"]
body:
  - type: textarea
    id: problem
    attributes:
      label: Problem / motivation
      description: What problem are you trying to solve?
    validations:
      required: true
  - type: textarea
    id: proposal
    attributes:
      label: Proposed solution
    validations:
      required: true
  - type: textarea
    id: non_goals
    attributes:
      label: Non-goals and boundaries
      description: What should explicitly NOT change?
    validations:
      required: true
  - type: checkboxes
    id: confirmation
    attributes:
      label: Confirmation
      options:
        - label: I searched existing issues and this is not a duplicate.
          required: true
"""

PULL_REQUEST_TEMPLATE_MD = """## Linked issue

Closes #

## Root cause / change summary

<!-- Why did this bug happen, and what is the minimal fix? -->

## Local validation

- [ ] `python -m unittest discover -s tests -v`
- [ ] `python -m py_compile src/claimd/*.py`
- [ ] Agent gate run (`claimd run` or repository test command)
- [ ] Manual CLI smoke check

## Human review & merge checklist

- [ ] I read the diff and it only touches the intended scope.
- [ ] No secrets, tokens or internal hostnames were added.
- [ ] CI is green on the exact head commit.
- [ ] A human will perform the merge (claimd never merges automatically).

## Notes

<!-- Anything reviewers should know: follow-ups, risks, screenshots. -->
"""


def render_codeowners(maintainers: list[str] | None) -> str:
    clean = [item.strip().lstrip("@") for item in (maintainers or []) if item and item.strip()]
    if not clean:
        return (
            "# CODEOWNERS -- add maintainer handles so reviews route automatically.\n"
            "# Example:\n"
            "# * @maintainer1 @maintainer2\n"
            "# /.github/ @maintainer1\n"
        )
    handles = " ".join(f"@{login}" for login in clean)
    return f"* {handles}\n/.github/ {handles}\n"


def write_github_templates(
    repo_root: Path,
    owner_repo: str = "",
    maintainers: list[str] | None = None,
    force: bool = False,
) -> list[tuple[str, Path]]:
    """Idempotently write ``.github/`` collaboration templates.

    Returns ``(status, path)`` pairs where status is ``"OK"`` for a newly
    written file and ``"SKIP"`` for an existing one (unless ``force``).
    """
    discussions_url = (
        f"https://github.com/{owner_repo}/discussions"
        if owner_repo.strip()
        else "https://github.com/<owner>/<repo>/discussions"
    )
    templates: list[tuple[str, str]] = [
        (".github/ISSUE_TEMPLATE/config.yml", ISSUE_TEMPLATE_CONFIG_YML.format(
            discussions_url=discussions_url
        )),
        (".github/ISSUE_TEMPLATE/01-bug-report.yml", ISSUE_TEMPLATE_BUG_YML),
        (".github/ISSUE_TEMPLATE/02-feature-request.yml", ISSUE_TEMPLATE_FEATURE_YML),
        (".github/PULL_REQUEST_TEMPLATE.md", PULL_REQUEST_TEMPLATE_MD),
        (".github/CODEOWNERS", render_codeowners(maintainers)),
    ]

    results: list[tuple[str, Path]] = []
    for relative, content in templates:
        path = repo_root / relative
        if path.exists() and not force:
            results.append(("SKIP", path))
            continue
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(content, encoding="utf-8")
        results.append(("OK", path))
    return results
