"""Check the deployed authenticated API, including validation and concurrency.

Stores observations without credentials. Intended for a selected, populated
serving collection after the managed ingestion/evaluation workflow succeeds.
"""

from __future__ import annotations

import argparse
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
import json
from pathlib import Path
import subprocess
import time
from urllib.error import HTTPError
from urllib.request import Request, urlopen


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--url", required=True)
    parser.add_argument("--corpus-sha256", required=True)
    parser.add_argument("--output", type=Path, default=Path("artifacts/milestone3/api-integration.json"))
    args = parser.parse_args(argv)
    if not args.url.startswith("https://"):
        parser.error("Use the deployed HTTPS service URL")
    token = subprocess.check_output(["gcloud", "auth", "print-identity-token"], text=True).strip()

    def request(path, payload=None, authenticated=True):
        headers = {"Content-Type": "application/json"}
        if authenticated:
            headers["Authorization"] = "Bearer " + token
        req = Request(args.url.rstrip("/") + path, headers=headers,
                      data=json.dumps(payload).encode() if payload is not None else None)
        started = time.perf_counter()
        try:
            response = urlopen(req, timeout=120)
        except HTTPError as error:
            response = error
        with response:
            body = response.read().decode()
            try:
                body = json.loads(body)
            except ValueError:
                body = body[:200]
            return {"status": response.code, "seconds": round(time.perf_counter() - started, 3),
                    "request_id": response.headers.get("X-Request-ID"), "body": body}

    records = []

    def check(name, path, payload, expected, validate=lambda r: True, authenticated=True):
        try:
            observed = request(path, payload, authenticated)
            passed = observed["status"] in expected and validate(observed)
            record = {"name": name, "passed": passed, **observed}
        except Exception as error:
            record = {"name": name, "passed": False, "error": f"{type(error).__name__}: {error}"}
        records.append(record)
        return record

    check("unauthenticated_access_denied", "/health", None, {401, 403}, authenticated=False)
    check("health", "/health", None, {200}, lambda r: r["body"].get("status") == "ok")
    check("selected_corpus", "/version", None, {200}, lambda r: r["body"].get("corpus_version") == args.corpus_sha256)
    for name, payload in (
        ("missing_query", {}), ("blank_query", {"query": "   "}),
        ("oversize_query", {"query": "x" * 2001}), ("invalid_limit", {"query": "test", "limit": 21}),
        ("invalid_source_type", {"query": "test", "source_type": "other"}),
    ):
        check(name, "/search", payload, {422})
    check("ephemeral_repository_storage_disabled", "/repos", None, {503})
    check("unknown_route", "/missing-route", None, {404})
    query = {"query": "What parameters can I provide when creating a Stripe customer?", "provider": "stripe", "limit": 3}

    def cited(r):
        results = r["body"].get("results", [])
        return bool(results) and bool(r["request_id"]) and all(row.get("source_uri") and row.get("content") for row in results)

    check("external_inference", "/search", query, {200}, cited)
    check("internal_inference", "/search", {"query": "Where are uploaded repositories stored?", "source_type": "internal"}, {200}, cited)
    check("provider_scope", "/search", {"query": "customer", "provider": "nonexistent-provider"}, {200},
          lambda r: r["body"].get("results") == [])
    with ThreadPoolExecutor(max_workers=4) as executor:
        futures = [executor.submit(request, "/search", query) for _ in range(4)]
        for index, future in enumerate(futures):
            try:
                result = future.result()
                records.append({"name": f"concurrent_inference_{index + 1}", "passed": result["status"] == 200 and cited(result), **result})
            except Exception as error:
                records.append({"name": f"concurrent_inference_{index + 1}", "passed": False, "error": type(error).__name__})
    report = {"checked_at": datetime.now(timezone.utc).isoformat(), "url": args.url,
              "success": all(item["passed"] for item in records), "checks": records}
    args.output.parent.mkdir(parents=True, exist_ok=True)
    args.output.write_text(json.dumps(report, indent=2) + "\n")
    print(json.dumps({"success": report["success"], "passed": sum(item["passed"] for item in records),
                      "total": len(records), "report": str(args.output)}))
    return 0 if report["success"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
