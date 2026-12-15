"""Local intake for the ten-person field pilot. No network or implicit writes."""

from __future__ import annotations

import hashlib
import json
import re
from typing import Any

_LIMITS = {
    "schema": 32,
    "participant": 3,
    "build": 80,
    "system": 80,
    "host": 100,
    "workflow": 32,
    "steps": 2500,
    "expected": 1000,
    "observed": 2000,
    "outcome": 7,
    "impact": 1000,
    "recovery": 1000,
    "improvement": 1000,
}
_REVIEW = {
    "report_sha256": 64,
    "github": 39,
    "signup": 150,
    "reviewer": 80,
    "disposition": 32,
    "evidence": 1500,
}


def _validate(row: dict[str, str], fields: dict[str, int]) -> None:
    if (
        not isinstance(row, dict)
        or row.keys() != fields.keys()
        or any(
            not isinstance(value, str)
            or not value.strip()
            or len(value) > fields[key]
            or "\x00" in value
            for key, value in row.items()
        )
    ):
        raise ValueError("invalid, blank, oversized or unexpected pilot field")


def review_pilot(
    reports: list[dict[str, str]], *, reviews: list[dict[str, str]] | None = None
) -> dict[str, Any]:
    """Join a maintainer's private attestations to exact, immutable feedback.

    A code is a slot. Only a reviewed signup and a disposition on that exact
    report count. The reviewer, not the parser, authenticates a human.
    """
    if not isinstance(reports, list) or (reviews is not None and not isinstance(reviews, list)):
        raise ValueError("pilot reports and reviews must be arrays")
    findings: dict[str, dict[str, str]] = {}
    for report in reports:
        _validate(report, _LIMITS)
        if (
            report["schema"] != "cairntir.pilot.v1"
            or not re.fullmatch(r"P(?:0[1-9]|10)", report["participant"])
            or report["workflow"]
            not in {"reversal", "prediction", "withdrawal", "code-mode", "other"}
            or report["outcome"] not in {"pass", "fail", "blocked"}
        ):
            raise ValueError("invalid pilot code, workflow, outcome or schema")
        raw = json.dumps(report, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
        key = hashlib.sha256(raw.encode()).hexdigest()
        findings[key] = {**report, "report_sha256": key, "disposition": "needs_review"}

    people: dict[str, tuple[str, str]] = {}
    for review in reviews or []:
        _validate(review, _REVIEW)
        finding = findings.get(review["report_sha256"])
        if not finding or finding["disposition"] != "needs_review":
            raise ValueError("review does not identify exactly one unreviewed report")
        code = finding["participant"]
        user, signup = review["github"].lower(), review["signup"]
        if (
            not re.fullmatch(r"[a-z0-9]+(?:-[a-z0-9]+)*", user)
            or user == review["reviewer"].strip().lower().lstrip("@")
            or not re.fullmatch(
                r"https://github\.com/pnmcguire480/cairntir/issues/198#issuecomment-[1-9][0-9]*",
                signup,
            )
            or (code in people and people[code] != (user, signup))
            or any(
                other != code and (login == user or ref == signup)
                for other, (login, ref) in people.items()
            )
        ):
            raise ValueError("each pilot code requires a separate reviewed participant and signup")
        disposition = review["disposition"]
        if disposition not in {
            "regression",
            "duplicate",
            "deferred",
            "by_design",
            "unreproduced",
            "pass",
        } or ((disposition == "pass") != (finding["outcome"] == "pass")):
            raise ValueError("disposition does not match the participant outcome")
        people[code] = (user, signup)
        finding.update(disposition=disposition, evidence=review["evidence"])
    pending = sum(item["disposition"] == "needs_review" for item in findings.values())
    return {
        "schema": "cairntir.pilot-review.v1",
        "status": "ready_for_audit" if len(people) == 10 and not pending else "pending",
        "verification": "reviewer_attested" if people else "unverified",
        "confirmed_participants": len(people),
        "distinct_codes": len({item["participant"] for item in findings.values()}),
        "pending": pending,
        "findings": list(findings.values()),
    }
