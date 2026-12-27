#!/usr/bin/env python3
"""Validate YeYing Developer evidence without contacting Project or GitHub."""

from __future__ import annotations

import argparse
import json
import re
import shutil
import sys
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

SHA_RE = re.compile(r"^[0-9a-f]{40}$", re.IGNORECASE)
VALID_TEST_KINDS = {"unit", "integration", "smoke", "e2e", "static", "security", "manual"}
VALID_RESULT_STATES = {"passed", "failed", "skipped", "blocked", "flaky"}


class QualityError(ValueError):
    """A submitted evidence document does not satisfy the quality contract."""


def read_object(path: Path) -> dict[str, Any]:
    try:
        value = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeError, json.JSONDecodeError) as exc:
        raise QualityError(f"invalid JSON object: {path}") from exc
    if not isinstance(value, dict):
        raise QualityError(f"JSON root must be an object: {path}")
    return value


def text(value: Any, field: str) -> str:
    if not isinstance(value, str) or not value.strip():
        raise QualityError(f"{field} must be a non-empty string")
    return value.strip()


def nonempty_list(value: Any, field: str) -> list[Any]:
    if not isinstance(value, list) or not value:
        raise QualityError(f"{field} must be a non-empty array")
    return value


def criterion_ids(criteria: list[Any]) -> set[str]:
    result: set[str] = set()
    for index, item in enumerate(criteria, 1):
        if isinstance(item, str):
            criterion_id = f"AC-{index:03d}"
            text(item, f"acceptance_criteria[{index - 1}]")
        elif isinstance(item, dict):
            criterion_id = text(item.get("id"), f"acceptance_criteria[{index - 1}].id")
            text(item.get("description"), f"acceptance_criteria[{index - 1}].description")
        else:
            raise QualityError(f"acceptance_criteria[{index - 1}] must be a string or object")
        if criterion_id in result:
            raise QualityError(f"duplicate acceptance criterion ID: {criterion_id}")
        result.add(criterion_id)
    return result


def validate_solution(value: dict[str, Any]) -> dict[str, Any]:
    for field in ("summary", "recommendation"):
        text(value.get(field), field)
    options = nonempty_list(value.get("options"), "options")
    comparison = nonempty_list(value.get("comparison"), "comparison")
    criteria = nonempty_list(value.get("acceptance_criteria"), "acceptance_criteria")
    plan = nonempty_list(value.get("test_plan"), "test_plan")
    if len(options) < 2:
        raise QualityError("options must compare at least two feasible choices")
    for index, option in enumerate(options):
        if isinstance(option, str):
            text(option, f"options[{index}]")
        elif isinstance(option, dict):
            text(option.get("name"), f"options[{index}].name")
            text(option.get("tradeoffs") or option.get("description"), f"options[{index}].tradeoffs")
        else:
            raise QualityError(f"options[{index}] must be a string or object")
    for index, item in enumerate(comparison):
        if isinstance(item, str):
            text(item, f"comparison[{index}]")
        elif isinstance(item, dict):
            text(item.get("option") or item.get("name"), f"comparison[{index}].option")
            text(item.get("reason") or item.get("tradeoffs"), f"comparison[{index}].reason")
        else:
            raise QualityError(f"comparison[{index}] must be a string or object")
    accepted = criterion_ids(criteria)
    covered: set[str] = set()
    for index, item in enumerate(plan):
        if not isinstance(item, dict):
            raise QualityError(f"test_plan[{index}] must be an object")
        text(item.get("id"), f"test_plan[{index}].id")
        kind = text(item.get("kind"), f"test_plan[{index}].kind").lower()
        if kind not in VALID_TEST_KINDS:
            raise QualityError(f"test_plan[{index}].kind is unsupported: {kind}")
        refs = item.get("acceptance_criteria")
        refs = [refs] if isinstance(refs, str) else nonempty_list(refs, f"test_plan[{index}].acceptance_criteria")
        for ref in refs:
            covered.add(text(ref, f"test_plan[{index}].acceptance_criteria"))
        if not (item.get("command") or item.get("case_id") or item.get("location")):
            raise QualityError(f"test_plan[{index}] needs command, case_id, or location")
        text(item.get("expected"), f"test_plan[{index}].expected")
    unknown = covered - accepted
    missing = accepted - covered
    if unknown:
        raise QualityError("test_plan references unknown acceptance criteria: " + ", ".join(sorted(unknown)))
    if missing:
        raise QualityError("acceptance criteria without a test plan: " + ", ".join(sorted(missing)))
    return {"acceptance_criteria": sorted(accepted), "test_count": len(plan)}


def validate_verification(value: dict[str, Any]) -> dict[str, Any]:
    if not isinstance(value.get("passed"), bool):
        raise QualityError("passed must be a boolean")
    text(value.get("fresh_at"), "fresh_at")
    text(value.get("environment"), "environment")
    commands = nonempty_list(value.get("commands"), "commands")
    results = nonempty_list(value.get("results"), "results")
    command_ids: set[str] = set()
    failures: list[str] = []
    for index, command in enumerate(commands):
        if not isinstance(command, dict):
            raise QualityError(f"commands[{index}] must be an object")
        command_id = text(command.get("id"), f"commands[{index}].id")
        argv = command.get("argv") or command.get("command")
        if not argv:
            raise QualityError(f"commands[{index}] needs argv or command")
        if isinstance(argv, list) and not all(isinstance(part, str) and part for part in argv):
            raise QualityError(f"commands[{index}].argv must contain non-empty strings")
        if command_id in command_ids:
            raise QualityError(f"duplicate verification command ID: {command_id}")
        command_ids.add(command_id)
    for index, result in enumerate(results):
        if not isinstance(result, dict):
            raise QualityError(f"results[{index}] must be an object")
        result_id = text(result.get("id"), f"results[{index}].id")
        state = text(result.get("status"), f"results[{index}].status").lower()
        if result_id not in command_ids:
            raise QualityError(f"results[{index}] references unknown command: {result_id}")
        if state not in VALID_RESULT_STATES:
            raise QualityError(f"results[{index}].status is unsupported: {state}")
        if not isinstance(result.get("exit_code"), int):
            raise QualityError(f"results[{index}].exit_code must be an integer")
        if state != "passed" or result["exit_code"] != 0:
            failures.append(f"{result_id}:{state}:{result['exit_code']}")
    if len(results) != len(commands):
        raise QualityError("every verification command needs exactly one result")
    covered = value.get("acceptance_criteria")
    covered_ids = set()
    if covered is not None:
        covered_ids = {text(item, "acceptance_criteria") for item in nonempty_list(covered, "acceptance_criteria")}
    if value["passed"] and failures:
        raise QualityError("passed=true requires every command to pass: " + ", ".join(failures))
    if value["passed"] and not covered_ids:
        raise QualityError("passed=true requires acceptance_criteria coverage")
    if value["passed"] and value.get("flaky") is True:
        raise QualityError("flaky evidence cannot be marked passed")
    return {"passed": value["passed"], "commands": len(commands), "failures": failures, "acceptance_criteria": sorted(covered_ids)}


def validate_pr(value: dict[str, Any]) -> dict[str, Any]:
    repository = text(value.get("repository"), "repository")
    branch = text(value.get("branch"), "branch")
    commit_sha = text(value.get("commit_sha"), "commit_sha")
    url = text(value.get("url"), "url")
    if not SHA_RE.fullmatch(commit_sha):
        raise QualityError("commit_sha must be a full 40-character hexadecimal SHA")
    if branch != "main":
        raise QualityError("YeYing GitHub delivery requires branch=main")
    parsed = urlparse(url)
    if parsed.scheme not in {"http", "https"} or not parsed.netloc or "/pull/" not in parsed.path:
        raise QualityError("url must be an HTTP(S) GitHub pull request URL")
    number = value.get("number")
    if number is not None and (type(number) is not int or number < 1):
        raise QualityError("number must be a positive integer when present")
    return {"repository": repository, "branch": branch, "commit_sha": commit_sha, "url": url}


def doctor(args: argparse.Namespace) -> dict[str, Any]:
    checks: dict[str, str] = {}
    project = Path(args.project_skill).expanduser()
    github = Path(args.github_skill).expanduser()
    checks["project_lifecycle"] = "ready" if (project / "scripts/project_lifecycle.py").is_file() else "missing"
    checks["project_api"] = "ready" if (project / "scripts/project_api.py").is_file() else "missing"
    checks["execution_archive"] = "ready" if (project / "scripts/project_execution_archive.py").is_file() else "missing"
    checks["github_delivery"] = "ready" if (github / "scripts/github_delivery.py").is_file() else "missing"
    if args.tester:
        tester = Path(args.tester).expanduser()
        checks["tester"] = "ready" if tester.is_dir() else "missing"
    checks["git"] = "ready" if shutil.which("git") else "missing"
    problems = [name for name, status in checks.items() if status == "missing"]
    return {"status": "blocked" if problems else "ready", "checks": checks, "problems": problems}


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest="command", required=True)
    for name in ("solution", "verification", "pr"):
        command = sub.add_parser(name)
        command.add_argument("--file", type=Path, required=True)
    check = sub.add_parser("doctor")
    check.add_argument("--project-skill", default=str(Path(__file__).resolve().parents[2] / "yeying-project"))
    check.add_argument("--github-skill", default=str(Path(__file__).resolve().parents[2] / "yeying-github"))
    check.add_argument("--tester")
    args = parser.parse_args(argv)
    try:
        if args.command == "solution":
            result = validate_solution(read_object(args.file))
        elif args.command == "verification":
            result = validate_verification(read_object(args.file))
        elif args.command == "pr":
            result = validate_pr(read_object(args.file))
        else:
            result = doctor(args)
        print(json.dumps({"status": "ready", **result}, ensure_ascii=False, indent=2))
        return 0
    except (OSError, QualityError) as exc:
        print(json.dumps({"status": "blocked", "error": str(exc)}, ensure_ascii=False), file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
