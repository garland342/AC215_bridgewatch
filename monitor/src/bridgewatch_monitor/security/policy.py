"""Version matching, vulnerability priority, and the release waiting gate."""

from datetime import datetime, timezone

from cvss import CVSS2, CVSS3, CVSS4
from cvss.exceptions import CVSSError
from packaging.version import Version as PythonVersion
from semantic_version import Version as NpmVersion

from bridgewatch_monitor.security.inventory import Dependency
from bridgewatch_monitor.security.store import digest


def timestamp(value: str) -> datetime:
    parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    if parsed.tzinfo is None:
        raise ValueError("timestamp must include a timezone")
    return parsed.astimezone(timezone.utc)


def version(ecosystem: str, value: str):
    if ecosystem == "PyPI":
        return PythonVersion(value)
    if ecosystem == "npm":
        return NpmVersion(value.lstrip("v"))
    raise ValueError(f"unsupported version ecosystem {ecosystem}")


def cve_affected(dependency: Dependency, affected: dict) -> bool | None:
    """True/False when ranges are understood; None requires investigation.

    Do not infer comparability of vendor-specific version schemes. CVE's
    changes array and unsupported/wildcard ranges require manual review.
    """
    unknown = False
    for item in affected.get("versions", []):
        low = item.get("version")
        if item.get("changes") or not low:
            unknown = True
            continue
        if low == dependency.version and not any(k in item for k in ("lessThan", "lessThanOrEqual")):
            status = item.get("status")
            return True if status == "affected" else False if status == "unaffected" else None
        kind = item.get("versionType")
        if kind not in ({"python", "pep440"} if dependency.ecosystem == "PyPI" else {"semver"} if dependency.ecosystem == "npm" else set()):
            unknown = True
            continue
        try:
            current = version(dependency.ecosystem, dependency.version)
            lower_ok = low in ("0", "*") or current >= version(dependency.ecosystem, low)
            upper = item.get("lessThan", item.get("lessThanOrEqual"))
            if upper is None:
                matches = current == version(dependency.ecosystem, low)
            else:
                upper_ok = upper == "*" or (current < version(dependency.ecosystem, upper) if "lessThan" in item else current <= version(dependency.ecosystem, upper))
                matches = lower_ok and upper_ok
            if matches:
                return {"affected": True, "unaffected": False}.get(item.get("status"))
        except ValueError:
            unknown = True
    if unknown:
        return None
    return {"affected": True, "unaffected": False}.get(affected.get("defaultStatus"))


def severity(record: dict) -> str:
    labels = [record.get("database_specific", {}).get("severity", ""), record.get("severity", "")]
    scores = []
    for item in record.get("severity", []) if isinstance(record.get("severity"), list) else []:
        try:
            score = item["score"]
            cls = CVSS4 if score.startswith("CVSS:4") else CVSS3 if score.startswith("CVSS:3") else CVSS2
            scores.append(float(cls(score).scores()[0]))
        except (ValueError, KeyError, TypeError, AttributeError, CVSSError):
            pass
    for container in [record.get("containers", {}).get("cna", {}), *record.get("containers", {}).get("adp", [])]:
        for metric in container.get("metrics", []):
            for key in ("cvssV4_0", "cvssV3_1", "cvssV3_0", "cvssV2_0"):
                score = metric.get(key, {}).get("baseScore")
                if isinstance(score, (float, int)) and 0 <= score <= 10:
                    scores.append(score)
    labels = [s.lower() for s in labels if isinstance(s, str)]
    if "critical" in labels or any(s >= 9 for s in scores):
        return "critical"
    if "high" in labels or any(s >= 7 for s in scores):
        return "high"
    if "moderate" in labels or "medium" in labels or any(s >= 4 for s in scores):
        return "medium"
    if "low" in labels or scores:
        return "low"
    return "unknown"


def decision(*, affected: bool | None, severity: str, exploited: bool, urgent: bool = False) -> str:
    if affected is False:
        return "unaffected"
    if affected is None:
        return "investigate"
    if exploited or urgent or severity == "critical":
        return "emergency"
    return "expedite" if severity in ("high", "unknown") else "review"


def upgrade_gate(installed: dict, candidate: dict, *, released_at: str, now: str,
                 validation: dict, hold_hours: float = 72, max_age_seconds: int = 900) -> dict:
    """A passing gate permits a rollout workflow, never performs a deployment.

    Validation must bind to the candidate inventory digest. No candidate with
    unresolved findings or incomplete/stale source coverage may pass.
    """
    if not all(isinstance(value, dict) for value in (installed, candidate, validation)):
        raise ValueError("installed, candidate and validation reports must be JSON objects")
    if hold_hours < 0 or max_age_seconds <= 0:
        raise ValueError("invalid waiting period or scan freshness limit")
    reasons = []
    for label, scan in (("installed", installed), ("candidate", candidate)):
        if (not isinstance(scan.get("inventory"), list) or not isinstance(scan.get("findings"), list)
                or not scan.get("inventory_digest") or scan["inventory_digest"] != digest(scan["inventory"])
                or not scan.get("repo_id") or scan.get("errors")):
            reasons.append(f"{label} security report is invalid")
        age = (timestamp(now) - timestamp(scan["checked_at"])).total_seconds()
        if scan.get("complete") is not True or not 0 <= age <= max_age_seconds:
            reasons.append(f"{label} security scan is incomplete or stale")
    if installed.get("repo_id") != candidate.get("repo_id"):
        reasons.append("candidate and installed repository IDs differ")
    if candidate.get("findings"):
        reasons.append("candidate has unresolved security findings")
    required = ("tests_passed", "dependency_resolution_passed", "artifact_verified", "rollback_reviewed")
    if validation.get("inventory_digest") != candidate.get("inventory_digest") or not all(validation.get(k) is True for k in required):
        reasons.append("candidate-bound validation is incomplete")
    emergency = any(f["priority"] == "emergency" for f in installed.get("findings", []))
    age = (timestamp(now) - timestamp(released_at)).total_seconds()
    if age < 0:
        reasons.append("release timestamp is in the future")
    elif not emergency and age < hold_hours * 3600:
        reasons.append("release stabilization period has not elapsed")
    return {"allowed": not reasons, "bypass_wait": emergency, "reasons": reasons,
            "action": "eligible_for_staged_rollout" if not reasons else "hold"}
