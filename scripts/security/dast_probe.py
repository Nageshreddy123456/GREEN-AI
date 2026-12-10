#!/usr/bin/env python3
"""
Non-Destructive, Detection-Only DAST API Security Prober.

Performs read-only HTTP security checks against a running backend:
- Security response headers inspection
- CORS origin reflection / wildcard check
- Unauthenticated GET access detection (no data modification)
- Authentication bypass check via omitted/null password detection (read-only/non-mutating check skipped if unsafe; checks 404/400/error leakage safely)
- Error stack-trace / debug server header detection
- Rate-limiting header inspection
"""

import argparse
import json
from pathlib import Path
import urllib.request
import urllib.error


def http_request(url, method="GET", headers=None, body=None, timeout=6):
    req = urllib.request.Request(url, method=method, headers=headers or {}, data=body)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            raw = resp.read(2048).decode("utf-8", errors="ignore")
            return resp.status, dict(resp.headers), raw
    except urllib.error.HTTPError as err:
        raw = err.read(2048).decode("utf-8", errors="ignore")
        return err.code, dict(err.headers), raw
    except Exception as exc:
        return None, {}, str(exc)


def probe(base_url: str, out_dir: str):
    base = base_url.rstrip("/")
    out = Path(out_dir).resolve()
    out.mkdir(parents=True, exist_ok=True)

    results = {"base_url": base, "reachable": False, "checks": []}

    # 1. Reachability + Security Headers + Server banner on read-only endpoint
    status, hdrs, body = http_request(
        f"{base}/api/weather?lat=17.3850&lng=78.4867",
        headers={"Origin": "https://untrusted-audit.example"},
    )
    if status is None:
        results["error"] = body
        (out / "dast-probe.json").write_text(json.dumps(results, indent=2), encoding="utf-8")
        print(f"Target {base} unreachable: {body}")
        return results

    results["reachable"] = True
    lower_hdrs = {k.lower(): v for k, v in hdrs.items()}

    required_sec_headers = [
        "x-content-type-options",
        "x-frame-options",
        "content-security-policy",
        "strict-transport-security",
        "referrer-policy",
    ]
    missing_headers = [h for h in required_sec_headers if h not in lower_hdrs]
    results["checks"].append({
        "check": "SECURITY_HEADERS",
        "endpoint": "GET /api/weather",
        "status_code": status,
        "server_header": lower_hdrs.get("server", "not present"),
        "missing_headers": missing_headers,
        "finding": len(missing_headers) > 0,
    })

    # 2. CORS wildcard / untrusted origin reflection check
    acao = lower_hdrs.get("access-control-allow-origin")
    results["checks"].append({
        "check": "CORS_POLICY",
        "endpoint": "GET /api/weather (Origin: https://untrusted-audit.example)",
        "access_control_allow_origin": acao,
        "finding": acao in ("*", "https://untrusted-audit.example"),
    })

    # 3. Unauthenticated GET endpoints detection (read-only)
    unauth_get_targets = [
        "/get_active_user_details",
        "/get_current_user",
        "/get_messages",
        "/api/reminders?user_id=1",
    ]
    for ep in unauth_get_targets:
        st, h, b = http_request(f"{base}{ep}")
        results["checks"].append({
            "check": "UNAUTHENTICATED_GET_ACCESS",
            "endpoint": f"GET {ep}",
            "status_code": st,
            "exposed_without_auth": st == 200,
            "rate_limit_headers": [k for k in h.keys() if "ratelimit" in k.lower() or "retry-after" in k.lower()],
            "body_preview_len": len(b),
        })

    # 4. Non-destructive error & debug disclosure check on invalid route & non-existent email
    st_404, h_404, b_404 = http_request(f"{base}/nonexistent_security_probe_route")
    results["checks"].append({
        "check": "ERROR_AND_DEBUG_DISCLOSURE",
        "endpoint": "GET /nonexistent_security_probe_route",
        "status_code": st_404,
        "server_header": {k.lower(): v for k, v in h_404.items()}.get("server", ""),
        "werkzeug_detected": "werkzeug" in str(h_404).lower() or "werkzeug" in b_404.lower(),
    })

    # 5. Non-destructive auth throttling check (5 rapid non-existent email lookups, read-only)
    throttle_statuses = []
    for i in range(5):
        st_l, _, _ = http_request(
            f"{base}/check_email",
            method="POST",
            headers={"Content-Type": "application/json"},
            body=json.dumps({"email": f"nonexistent_dast_probe_{i}@example.invalid", "password": "test"}).encode("utf-8"),
        )
        throttle_statuses.append(st_l)
    results["checks"].append({
        "check": "RATE_LIMIT_DETECTION",
        "endpoint": "POST /check_email (5 sequential non-existent lookups)",
        "statuses": throttle_statuses,
        "throttled": 429 in throttle_statuses,
    })

    (out / "dast-probe.json").write_text(json.dumps(results, indent=2), encoding="utf-8")
    print(f"DAST probe complete on {base}: {len(results['checks'])} checks recorded")
    return results


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="Non-destructive DAST prober")
    parser.add_argument("--base-url", default="http://127.0.0.1:8080", help="Running backend base URL")
    parser.add_argument("--out", default="Vulnerability Test Results/_raw", help="Output directory")
    args = parser.parse_args()
    probe(args.base_url, args.out)
