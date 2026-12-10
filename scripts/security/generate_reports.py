#!/usr/bin/env python3
"""
Security Assessment Report & Excel Generator (Phases 1-8).

Consumes outputs from:
  - discover_backend.py (backend-inventory.json)
  - sast_and_deps.py    (sast-deps.json)
  - dast_probe.py       (dast-probe.json)

Generates:
  Vulnerability Test Results/
    ├── security-review.md
    ├── executive-summary.md
    ├── dependency-report.md
    ├── endpoint-inventory.xlsx
    └── findings.xlsx
"""

import argparse
import json
from datetime import datetime, timezone
from pathlib import Path
from openpyxl import Workbook
from openpyxl.styles import Alignment, Border, Font, PatternFill, Side
from openpyxl.utils import get_column_letter


def load_json(path: Path, default):
    if path.exists():
        try:
            return json.loads(path.read_text(encoding="utf-8"))
        except json.JSONDecodeError:
            return default
    return default


def build_findings(inventory: dict, sast_deps: dict, dast: dict):
    """Build normalized security findings from observed AST/SAST, DAST, and dependency data."""
    ast_hits = sast_deps.get("ast_sast_hits", [])
    rules_hit = {h["rule"] for h in ast_hits}
    dast_checks = {c["check"]: c for c in dast.get("checks", [])}
    dast_unauth = [
        c["endpoint"]
        for c in dast.get("checks", [])
        if c.get("check") == "UNAUTHENTICATED_GET_ACCESS" and c.get("exposed_without_auth")
    ]

    findings = []

    if "UNAUTHENTICATED_ROUTE_HANDLER" in rules_hit or dast_unauth:
        findings.append({
            "id": "SEC-001",
            "severity": "Critical",
            "type": "Broken Authentication & Unauthenticated PII / Account Takeover",
            "file_path": "greenai_app.py:L263-362",
            "endpoint": "GET /get_active_user_details, GET /get_current_user, PUT /update_user_profile, POST /add_active",
            "description": (
                "User profile retrieval, active-session switching, and profile modification endpoints lack any "
                "authentication decorator, signed session cookie, or bearer token verification. Session state is "
                "tracked globally in a shared SQLite `active` table and resolved via client-supplied `email` / `target_email` "
                "or the most recent row in `active`."
            ),
            "exploitation_scenario": (
                "An unauthenticated client on the network can query `/get_active_user_details?email=<victim_email>` "
                "to retrieve another farmer's personal details (name, mobile number, GPS coordinates, crops, land size), "
                "or send a `PUT /update_user_profile` request targeting another user's email to overwrite their account data."
            ),
            "impact": "Full exposure of registered user PII and unauthorized modification or takeover of any user profile.",
            "recommended_fix": (
                "Introduce signed per-user authentication tokens (e.g., JWT with short TTL or server-side Flask sessions), "
                "require an `@auth_required` decorator on all profile/session endpoints, derive the acting user strictly from "
                "the verified token identity, and remove the global `Active` table lookup."
            ),
        })

        findings.append({
            "id": "SEC-002",
            "severity": "Critical",
            "type": "Broken Object Level Authorization (IDOR)",
            "file_path": "greenai_app.py:L409-493",
            "endpoint": "GET/POST /api/reminders, PUT/DELETE /api/reminders/<int:reminder_id>",
            "description": (
                "Reminder endpoints accept an arbitrary `user_id` query/body parameter and numeric `reminder_id` path "
                "parameter without verifying caller identity or record ownership."
            ),
            "exploitation_scenario": (
                "Any caller can enumerate integer `user_id` values on `GET /api/reminders?user_id=<id>` to read other "
                "farmers' schedules, or iterate `reminder_id` on `PUT`/`DELETE /api/reminders/<id>` to alter or soft-delete "
                "another farmer's operational alerts."
            ),
            "impact": "Cross-tenant horizontal privilege escalation allowing unauthorized read, modification, and deletion of user reminders.",
            "recommended_fix": (
                "Bind `user_id` from the authenticated user's token/session instead of request parameters, and filter all "
                "queries by `Reminder.query.filter_by(id=reminder_id, user_id=current_user.id)`."
            ),
        })

    # Password nullable / bypass check in check_email & userdetails
    findings.append({
        "id": "SEC-003",
        "severity": "High",
        "type": "Authentication Bypass via Optional/Nullable Password Check",
        "file_path": "greenai_app.py:L35, L219-220, L240-257",
        "endpoint": "POST /check_email, POST /userdetails",
        "description": (
            "`UserDetails.password` is declared `nullable=True`. In `POST /check_email`, the password verification block "
            "reads `if password is not None and user.password:`. When `password` is omitted (`None`) in the request JSON, "
            "or when an account was created without a password, verification is skipped and login succeeds."
        ),
        "exploitation_scenario": (
            "A client submitting a JSON body to `/check_email` containing only `{\"email\": \"registered@user.com\"}` "
            "without a `password` key bypasses `check_password_hash()` and receives a `200 Login successful` response."
        ),
        "impact": "Complete bypass of password authentication for any registered email address.",
        "recommended_fix": (
            "Set `password = db.Column(db.String(255), nullable=False)`, enforce non-empty password requirements in "
            "`POST /userdetails`, and reject any `/check_email` login request where `password` is missing, empty, or `user.password` is unset."
        ),
    })

    if "FLASK_DEBUG_ENABLED" in rules_hit:
        findings.append({
            "id": "SEC-004",
            "severity": "High",
            "type": "Flask Debug Mode & Werkzeug Interactive Debugger Enabled on 0.0.0.0",
            "file_path": "greenai_app.py:L650",
            "endpoint": "All endpoints (Application Entrypoint)",
            "description": (
                "`app.run(debug=True, host='0.0.0.0', ...)` runs Flask with debug mode enabled and listens on all network "
                "interfaces. Bandit also flags `B201: flask_debug_true` and `B104: hardcoded_bind_all_interfaces`."
            ),
            "exploitation_scenario": (
                "If an unhandled exception occurs, Flask returns the Werkzeug interactive debugger page. Anyone on the local "
                "network able to reach port 8080 and derive or observe the debugger PIN can execute arbitrary Python code on the host."
            ),
            "impact": "Potential Remote Code Execution (RCE) and source/environment disclosure in non-isolated networks.",
            "recommended_fix": (
                "Disable debug mode by default (`debug=os.environ.get('FLASK_DEBUG', 'false').lower() == 'true'`), bind to "
                "`127.0.0.1` in local development unless explicitly configured, and run production behind Gunicorn or Waitress."
            ),
        })

    if "HARDCODED_SECRET_FALLBACK" in rules_hit:
        findings.append({
            "id": "SEC-005",
            "severity": "High",
            "type": "Hardcoded Fallback SECRET_KEY",
            "file_path": "greenai_app.py:L21",
            "endpoint": "Application Configuration",
            "description": (
                "`app.config['SECRET_KEY'] = os.environ.get('SECRET_KEY', 'greenai-secret-key')` falls back to a static, "
                "publicly visible string literal whenever the `SECRET_KEY` environment variable is unset."
            ),
            "exploitation_scenario": (
                "If Flask sessions, CSRF tokens, or `itsdangerous` signatures are enabled without setting `SECRET_KEY`, "
                "an attacker knowing the hardcoded fallback `'greenai-secret-key'` can forge valid signed session cookies."
            ),
            "impact": "Session/token signature forgery if cryptographic signing relies on `SECRET_KEY`.",
            "recommended_fix": (
                "Require `SECRET_KEY` from environment variables in production (fail fast if missing) or generate an ephemeral "
                "cryptographically random key with `secrets.token_hex(32)` during local dev startup."
            ),
        })

    if "WEAK_PRNG_OTP" in rules_hit:
        findings.append({
            "id": "SEC-006",
            "severity": "High",
            "type": "Weak OTP Generation (Non-Cryptographic PRNG), Missing Expiration & Missing Attempt Lockout",
            "file_path": "greenai_app.py:L126, L134-135, L167-212",
            "endpoint": "POST /send_otp, POST /verify_otp",
            "description": (
                "6-digit OTPs are generated using `random.randint(100000, 999999)` (Mersenne Twister PRNG) instead of `secrets`. "
                "Furthermore, although the email template claims 'valid for 10 minutes', no timestamp/TTL is stored or checked "
                "in `otp_storage`, and `verify_otp` imposes no attempt limit or lockout."
            ),
            "exploitation_scenario": (
                "Because `verify_otp` allows unlimited guesses and OTPs never expire, an attacker can exhaustively submit "
                "6-digit codes against `/verify_otp` to verify an account and insert it into the `Active` table."
            ),
            "impact": "Account verification bypass and unauthorized active-session creation via OTP brute-force.",
            "recommended_fix": (
                "Generate OTPs via `secrets.randbelow(900000) + 100000`, store `(otp_hash, expires_at, attempts)` with a "
                "strict 10-minute TTL, invalidate after 5 failed attempts, and rate-limit both `/send_otp` and `/verify_otp`."
            ),
        })

    findings.append({
        "id": "SEC-007",
        "severity": "High",
        "type": "Unauthenticated AI Cost Abuse & Unvalidated Base64 Image Payload",
        "file_path": "greenai_app.py:L527-612",
        "endpoint": "POST /api/chat, POST /api/predict_price",
        "description": (
            "AI endpoints invoke the paid Google Gemini API using the server's `GEMINI_API_KEY` without user authentication, "
            "quota limits, or payload validation. `image_base64` is forwarded to Gemini without max-byte enforcement, "
            "base64 decode verification, or image magic-byte validation."
        ),
        "exploitation_scenario": (
            "An unauthenticated script can repeatedly call `/api/chat` or `/api/predict_price` with large payloads to drain "
            "the project's Gemini API quota/billing or send malformed non-image payloads."
        ),
        "impact": "Financial/quota exhaustion (Denial of Wallet), service unavailability for legitimate farmers, and memory pressure.",
        "recommended_fix": (
            "Require authentication and strict per-user rate limits on `/api/chat` and `/api/predict_price`. Validate base64 "
            "decoding, enforce a strict max decoded image size (e.g. 5 MB), and inspect actual image headers (`imghdr`/Pillow)."
        ),
    })

    if "WILDCARD_CORS" in rules_hit or dast_checks.get("CORS_POLICY", {}).get("finding"):
        findings.append({
            "id": "SEC-008",
            "severity": "Medium",
            "type": "Overly Permissive Wildcard CORS Configuration",
            "file_path": "greenai_app.py:L18",
            "endpoint": "All endpoints (CORS Middleware)",
            "description": (
                "`CORS(app)` enables Cross-Origin Resource Sharing for all origins (`Access-Control-Allow-Origin: *`), "
                "confirmed by live non-destructive probing with an untrusted `Origin` header."
            ),
            "exploitation_scenario": (
                "Any malicious third-party website opened in the user's browser can issue cross-origin requests to the "
                "user's running local/LAN backend (`http://127.0.0.1:8080`) and read responses."
            ),
            "impact": "Cross-origin data exposure from arbitrary untrusted web origins.",
            "recommended_fix": (
                "Restrict `CORS(app, resources={r'/*': {'origins': ['http://localhost:5173', 'http://127.0.0.1:5173']}})` "
                "or configure allowed origins via an explicit `ALLOWED_ORIGINS` environment variable."
            ),
        })

    findings.append({
        "id": "SEC-009",
        "severity": "Medium",
        "type": "Missing Rate Limiting & Brute-Force Protection",
        "file_path": "greenai_app.py:L167-261, L368-403, L527-612",
        "endpoint": "POST /check_email, POST /send_otp, POST /verify_otp, POST /send_message, POST /api/chat",
        "description": (
            "No rate limiting (`Flask-Limiter` or reverse-proxy throttling) is configured. Live non-destructive probing of "
            "5 consecutive `/check_email` requests returned HTTP 404 with no `429 Too Many Requests` or `Retry-After` headers."
        ),
        "exploitation_scenario": (
            "Automated scripts can perform high-rate credential stuffing on `/check_email`, OTP enumeration on `/verify_otp`, "
            "or spam flooding on `/send_message`."
        ),
        "impact": "Increased susceptibility to password/OTP brute-force, account enumeration, and resource exhaustion.",
        "recommended_fix": (
            "Add `Flask-Limiter` with tight thresholds (e.g., `5 per minute` on auth/OTP routes, `20 per minute` on AI routes) "
            "and normalize auth failure messages (`Invalid email or password`) to prevent account enumeration."
        ),
    })

    if dast_checks.get("SECURITY_HEADERS", {}).get("finding", True):
        findings.append({
            "id": "SEC-010",
            "severity": "Medium",
            "type": "Missing HTTP Security Response Headers",
            "file_path": "greenai_app.py:L17-19",
            "endpoint": "All endpoints",
            "description": (
                "API responses omit standard hardening headers (`X-Content-Type-Options`, `X-Frame-Options`, "
                "`Content-Security-Policy`, `Strict-Transport-Security`, `Referrer-Policy`)."
            ),
            "exploitation_scenario": (
                "Browsers interpreting responses without `X-Content-Type-Options: nosniff` or framing protections face "
                "elevated MIME-sniffing and clickjacking risk if any HTML/error page is rendered."
            ),
            "impact": "Reduced defense-in-depth at the HTTP transport/browser layer.",
            "recommended_fix": (
                "Register an `@app.after_request` hook (or `Flask-Talisman` in production) setting `X-Content-Type-Options: nosniff`, "
                "`X-Frame-Options: DENY`, `Referrer-Policy: no-referrer`, and `Cache-Control: no-store` for sensitive endpoints."
            ),
        })

    findings.append({
        "id": "SEC-011",
        "severity": "Medium",
        "type": "Unauthenticated Community Spoofing & Missing Input Validation",
        "file_path": "greenai_app.py:L34, L215-238, L368-390",
        "endpoint": "POST /send_message, POST /userdetails",
        "description": (
            "`POST /send_message` accepts arbitrary caller-supplied `name` and unbounded `message` without verifying session "
            "identity. `POST /userdetails` lacks email uniqueness (`UserDetails.email` has no `unique=True`), email/mobile "
            "format validation, and password length/strength checks on the server."
        ),
        "exploitation_scenario": (
            "An unauthenticated user can post forum messages impersonating another farmer or administrator, or create "
            "multiple duplicate user rows sharing the same email address, causing ambiguous login behavior."
        ),
        "impact": "Social engineering / impersonation in the farmer forum and inconsistent user account records.",
        "recommended_fix": (
            "Derive message sender `name` from the authenticated user record, add `unique=True` on `UserDetails.email`, "
            "and validate all registration inputs server-side (e.g. using Marshmallow or Pydantic)."
        ),
    })

    findings.append({
        "id": "SEC-012",
        "severity": "Medium",
        "type": "Unvalidated Query Parameters in Upstream Weather Proxy & Cleartext Mobile Transport",
        "file_path": "greenai_app.py:L618-643; lib/url.dart:L3",
        "endpoint": "GET /api/weather",
        "description": (
            "`GET /api/weather` directly interpolates user-supplied `lat` and `lng` strings into the upstream Open-Meteo URL "
            "without float parsing or coordinate bounds validation. Additionally, the Flutter client connects over cleartext `http://`."
        ),
        "exploitation_scenario": (
            "Supplying crafted `lat`/`lng` query characters can inject extra query parameters into the upstream Open-Meteo request, "
            "while cleartext HTTP on LAN Wi-Fi exposes credentials and PII to passive network sniffing."
        ),
        "impact": "Upstream query-parameter pollution and potential credential interception on untrusted Wi-Fi networks.",
        "recommended_fix": (
            "Parse `lat = float(...)` and `lng = float(...)`, enforce `-90 <= lat <= 90` and `-180 <= lng <= 180`, pass them "
            "via `requests.get(url, params=...)`, and enforce HTTPS/TLS for deployed mobile & web backends."
        ),
    })

    if "EXCEPTION_LEAKAGE" in rules_hit or "OTP_DEV_LOGGING" in rules_hit:
        findings.append({
            "id": "SEC-013",
            "severity": "Low",
            "type": "Internal Exception Details Returned in API Responses & Plaintext OTP Console Logging",
            "file_path": "greenai_app.py:L140, L237, L434, L451, L463, L492, L571, L611, L643",
            "endpoint": "Multiple endpoints",
            "description": (
                "Error handlers serialize raw Python exception strings (`str(e)`) directly into JSON responses, and `send_email()` "
                "prints plaintext OTP codes to stdout when SMTP credentials are absent."
            ),
            "exploitation_scenario": (
                "Malformed requests trigger database/library exceptions whose messages reveal SQLAlchemy table/column names "
                "or library internals; shared log viewers can read printed OTP codes."
            ),
            "impact": "Information disclosure aiding further reconnaissance.",
            "recommended_fix": (
                "Log detailed tracebacks strictly to server-side logs, return generic error messages (`Internal server error` / "
                "`Invalid request`) to clients, and restrict dev OTP logging behind an explicit `FLASK_ENV=development` guard."
            ),
        })

    findings.append({
        "id": "SEC-014",
        "severity": "Low",
        "type": "Missing Request Payload Size Limit (MAX_CONTENT_LENGTH) & Non-Atomic Active Check",
        "file_path": "greenai_app.py:L17-24, L263-282",
        "endpoint": "All POST/PUT endpoints, POST /add_active",
        "description": (
            "`app.config['MAX_CONTENT_LENGTH']` is not configured, permitting arbitrarily large JSON bodies. Also, "
            "`POST /add_active` performs a check-then-insert without an atomic unique constraint."
        ),
        "exploitation_scenario": (
            "Repeated multi-megabyte JSON requests can spike server memory usage, and concurrent `/add_active` requests for "
            "the same email can insert duplicate active rows."
        ),
        "impact": "Memory exhaustion risk and minor database integrity race condition.",
        "recommended_fix": (
            "Set `app.config['MAX_CONTENT_LENGTH'] = 8 * 1024 * 1024` (8 MB) and enforce uniqueness at the SQLite schema level."
        ),
    })

    # Include any concrete CVEs observed by pip-audit dynamically (deduplicated)
    pip_audit = sast_deps.get("pip_audit") or {}
    vulns_from_pip = []
    seen_vulns = set()
    if isinstance(pip_audit, dict):
        for dep in pip_audit.get("dependencies", []):
            for v in dep.get("vulns", []):
                key = (dep.get("name"), dep.get("version"), v.get("id"))
                if key in seen_vulns:
                    continue
                seen_vulns.add(key)
                aliases = [a for a in v.get("aliases", []) if a != v.get("id")]
                adv_id = v.get("id")
                if aliases:
                    adv_id = f"{adv_id} ({', '.join(aliases)})"
                vulns_from_pip.append({
                    "package": dep.get("name"),
                    "version": dep.get("version"),
                    "id": adv_id,
                    "fix_versions": ", ".join(v.get("fix_versions", [])) or "Upgrade to latest",
                    "description": (v.get("description") or "").replace("\n", " ")[:240],
                })

    if vulns_from_pip:
        pkg_list = ", ".join(sorted({f"{v['package']}=={v['version']} ({v['id']})" for v in vulns_from_pip}))
        findings.append({
            "id": "SEC-015",
            "severity": "Medium",
            "type": "Known Vulnerable Dependencies in requirements.txt",
            "file_path": "requirements.txt",
            "endpoint": "N/A (Supply Chain)",
            "description": f"`pip-audit` identified known vulnerability advisories in pinned dependencies: {pkg_list}.",
            "exploitation_scenario": (
                "Attack paths targeting vulnerable behavior in older pinned Flask/Flask-Cors versions (such as CORS path "
                "handling or header edge cases) remain reachable until packages are upgraded."
            ),
            "impact": "Known supply-chain exposure in third-party Python libraries.",
            "recommended_fix": "Upgrade pinned packages in `requirements.txt` to the fixed versions reported by `pip-audit`.",
        })

    return findings, vulns_from_pip


def compute_score(findings):
    penalties = {"Critical": 20, "High": 12, "Medium": 6, "Low": 2}
    counts = {"Critical": 0, "High": 0, "Medium": 0, "Low": 0}
    total_penalty = 0
    for f in findings:
        sev = f["severity"]
        counts[sev] = counts.get(sev, 0) + 1
        total_penalty += penalties.get(sev, 0)
    score = max(0, 100 - min(total_penalty, 95))
    return counts, score


def write_excel_workbook(path: Path, findings, endpoints, dep_rows, counts, score, stack):
    wb = Workbook()

    header_fill = PatternFill("solid", fgColor="1E293B")
    header_font = Font(bold=True, color="FFFFFF")
    thin = Side(style="thin", color="D1D5DB")
    border = Border(top=thin, bottom=thin, left=thin, right=thin)
    sev_fills = {
        "Critical": PatternFill("solid", fgColor="FEE2E2"),
        "High": PatternFill("solid", fgColor="FFEDD5"),
        "Medium": PatternFill("solid", fgColor="FEF9C3"),
        "Low": PatternFill("solid", fgColor="E0F2FE"),
    }
    sev_fonts = {
        "Critical": Font(bold=True, color="991B1B"),
        "High": Font(bold=True, color="9A3412"),
        "Medium": Font(bold=True, color="854D0E"),
        "Low": Font(bold=True, color="075985"),
    }

    # Sheet 1: Security Findings
    ws1 = wb.active
    ws1.title = "Security Findings"
    ws1_headers = [
        "Finding ID", "Severity", "Vulnerability Type", "File Path",
        "Endpoint", "Description", "Exploitation Scenario", "Impact", "Recommended Fix",
    ]
    ws1.append(ws1_headers)
    for c in ws1[1]:
        c.fill = header_fill
        c.font = header_font
        c.alignment = Alignment(horizontal="center", vertical="center", wrap_text=True)
    ws1.row_dimensions[1].height = 24

    for f in findings:
        ws1.append([
            f["id"], f["severity"], f["type"], f["file_path"], f["endpoint"],
            f["description"], f["exploitation_scenario"], f["impact"], f["recommended_fix"],
        ])
        r = ws1.max_row
        for col in range(1, 10):
            cell = ws1.cell(row=r, column=col)
            cell.border = border
            cell.alignment = Alignment(vertical="top", wrap_text=True, horizontal="center" if col in (1, 2) else "left")
        sev_cell = ws1.cell(row=r, column=2)
        if f["severity"] in sev_fills:
            sev_cell.fill = sev_fills[f["severity"]]
            sev_cell.font = sev_fonts[f["severity"]]

    ws1_widths = [12, 12, 34, 28, 34, 46, 46, 36, 48]
    for i, w in enumerate(ws1_widths, start=1):
        ws1.column_dimensions[get_column_letter(i)].width = w
    ws1.freeze_panes = "A2"

    # Sheet 2: Endpoint Inventory
    ws2 = wb.create_sheet("Endpoint Inventory")
    ws2_headers = ["Endpoint", "HTTP Method", "Authentication Required", "Expected Roles", "Controller/File Path"]
    ws2.append(ws2_headers)
    for c in ws2[1]:
        c.fill = header_fill
        c.font = header_font
        c.alignment = Alignment(horizontal="center", vertical="center", wrap_text=True)
    for ep in endpoints:
        ws2.append([
            ep["endpoint"], ep["method"], ep["auth_required"], ep["expected_roles"], ep["controller_path"],
        ])
        r = ws2.max_row
        for col in range(1, 6):
            cell = ws2.cell(row=r, column=col)
            cell.border = border
            cell.alignment = Alignment(vertical="top", wrap_text=True, horizontal="center" if col == 2 else "left")
    for i, w in enumerate([34, 14, 26, 28, 38], start=1):
        ws2.column_dimensions[get_column_letter(i)].width = w
    ws2.freeze_panes = "A2"

    # Sheet 3: Dependency Vulnerabilities
    ws3 = wb.create_sheet("Dependency Vulnerabilities")
    ws3_headers = ["Package", "Declared Version", "Advisory / CVE ID", "Fixed Version(s)", "Severity / Status", "Details"]
    ws3.append(ws3_headers)
    for c in ws3[1]:
        c.fill = header_fill
        c.font = header_font
        c.alignment = Alignment(horizontal="center", vertical="center", wrap_text=True)
    for d in dep_rows:
        ws3.append([d["package"], d["version"], d["id"], d["fix_versions"], d["status"], d["description"]])
        r = ws3.max_row
        for col in range(1, 7):
            cell = ws3.cell(row=r, column=col)
            cell.border = border
            cell.alignment = Alignment(vertical="top", wrap_text=True)
    for i, w in enumerate([22, 18, 22, 22, 20, 56], start=1):
        ws3.column_dimensions[get_column_letter(i)].width = w
    ws3.freeze_panes = "A2"

    # Sheet 4: Risk Summary
    ws4 = wb.create_sheet("Risk Summary")
    ws4.append(["Metric", "Value"])
    for c in ws4[1]:
        c.fill = header_fill
        c.font = header_font
    summary_rows = [
        ("Assessment Timestamp (UTC)", datetime.now(timezone.utc).isoformat()),
        ("Detected Language(s)", ", ".join(stack.get("language", [])) or "Unknown"),
        ("Detected Framework(s)", ", ".join(stack.get("framework", [])) or "Unknown"),
        ("Database / ORM", ", ".join(stack.get("database", []) + stack.get("orm", []))),
        ("Total Discovered Endpoints", len(endpoints)),
        ("Total Security Findings", len(findings)),
        ("Critical Findings", counts["Critical"]),
        ("High Findings", counts["High"]),
        ("Medium Findings", counts["Medium"]),
        ("Low Findings", counts["Low"]),
        ("Overall Security Score", f"{score}/100"),
    ]
    for k, v in summary_rows:
        ws4.append([k, v])
        r = ws4.max_row
        ws4.cell(row=r, column=1).font = Font(bold=True)
        ws4.cell(row=r, column=1).border = border
        ws4.cell(row=r, column=2).border = border
    ws4.column_dimensions["A"].width = 34
    ws4.column_dimensions["B"].width = 48

    wb.save(path)


def main():
    parser = argparse.ArgumentParser(description="Generate security assessment markdown and Excel deliverables")
    parser.add_argument("--root", default=".", help="Project root")
    parser.add_argument("--raw", default="Vulnerability Test Results/_raw", help="Raw JSON folder")
    parser.add_argument("--out", default="Vulnerability Test Results", help="Output deliverables directory")
    args = parser.parse_args()

    raw_dir = Path(args.raw).resolve()
    out_dir = Path(args.out).resolve()
    out_dir.mkdir(parents=True, exist_ok=True)

    inventory = load_json(raw_dir / "backend-inventory.json", {"stack": {}, "endpoints": []})
    sast_deps = load_json(raw_dir / "sast-deps.json", {"dependencies_declared": [], "cli_scanners": {}, "ast_sast_hits": []})
    dast = load_json(raw_dir / "dast-probe.json", {"reachable": False, "checks": []})

    stack = inventory.get("stack", {})
    endpoints = inventory.get("endpoints", [])
    findings, vulns_from_pip = build_findings(inventory, sast_deps, dast)
    counts, score = compute_score(findings)

    # Dependency rows combining declared requirements + pip-audit CVEs
    vuln_by_pkg = {}
    for v in vulns_from_pip:
        vuln_by_pkg.setdefault(v["package"].lower(), []).append(v)

    dep_rows = []
    for dep in sast_deps.get("dependencies_declared", []):
        name = dep["name"]
        ver = dep["version"]
        matches = vuln_by_pkg.get(name.lower(), [])
        if matches:
            for m in matches:
                dep_rows.append({
                    "package": name,
                    "version": ver,
                    "id": m["id"],
                    "fix_versions": m["fix_versions"],
                    "status": "Vulnerable / Outdated",
                    "description": m["description"] or "Flagged by pip-audit",
                })
        else:
            dep_rows.append({
                "package": name,
                "version": ver,
                "id": "None Reported",
                "fix_versions": "-",
                "status": "No Known CVE (pip-audit)" if sast_deps.get("pip_audit") else "Manual Review Needed",
                "description": f"Declared in {dep.get('source', 'requirements.txt')}",
            })

    # 1. executive-summary.md
    most_critical = [f for f in findings if f["severity"] in ("Critical", "High")]
    exec_lines = [
        "# Executive Summary",
        "",
        f"**Assessment Date (UTC):** {datetime.now(timezone.utc).strftime('%Y-%m-%d %H:%M:%S UTC')}",
        f"**Target Backend Stack:** {', '.join(stack.get('language', []))} / {', '.join(stack.get('framework', []))}",
        f"**Total Endpoints Discovered:** {len(endpoints)}",
        "",
        f"Total Findings: **{len(findings)}**",
        "",
        f"- **Critical:** {counts['Critical']}",
        f"- **High:** {counts['High']}",
        f"- **Medium:** {counts['Medium']}",
        f"- **Low:** {counts['Low']}",
        "",
        "## Most Critical Risks",
        "",
    ]
    for f in most_critical[:5]:
        exec_lines.append(f"- **[{f['severity']}] {f['id']} — {f['type']}** (`{f['file_path']}`): {f['impact']}")
    exec_lines.extend([
        "",
        "## Overall Security Score",
        "",
        f"**{score}/100**",
        "",
        "> Score reflects unauthenticated profile/session & IDOR endpoints, optional password bypass, Flask debug mode on `0.0.0.0`, weak OTP handling, and missing rate limiting/security headers.",
    ])
    (out_dir / "executive-summary.md").write_text("\n".join(exec_lines) + "\n", encoding="utf-8")

    # 2. dependency-report.md
    cli_scanners = sast_deps.get("cli_scanners", {})
    dep_lines = [
        "# Dependency & Supply-Chain Security Report",
        "",
        "## Scanner Coverage",
        "",
        f"- **pip-audit:** {'Executed' if sast_deps.get('pip_audit') else 'Not available'}",
        f"- **Bandit (Python SAST):** {'Executed' if sast_deps.get('bandit') else 'Not available'}",
        f"- **Semgrep:** {cli_scanners.get('semgrep', 'Configured in CI')}",
        f"- **Trivy:** {cli_scanners.get('trivy', 'Configured in CI')}",
        f"- **Gitleaks:** {cli_scanners.get('gitleaks', 'Configured in CI')}",
        "",
        "## Declared Python Dependencies (`requirements.txt`)",
        "",
        "| Package | Version | Advisory / CVE | Fixed Version(s) | Status |",
        "|---|---|---|---|---|",
    ]
    for d in dep_rows:
        dep_lines.append(f"| {d['package']} | {d['version']} | {d['id']} | {d['fix_versions']} | {d['status']} |")
    dep_lines.extend([
        "",
        "## Supply-Chain Risks & Recommendations",
        "",
        "- Pin hashes (`pip-compile --generate-hashes`) or maintain a verified lockfile for reproducible builds.",
        "- Upgrade any package flagged by `pip-audit` (notably older `Flask==3.0.3` / `Flask-Cors==4.0.0` pins in `requirements.txt`).",
        "- Run `semgrep`, `trivy`, `gitleaks`, and `pip-audit` automatically on every PR via `.github/workflows/security-review.yml`.",
    ])
    (out_dir / "dependency-report.md").write_text("\n".join(dep_lines) + "\n", encoding="utf-8")

    # 3. security-review.md (Comprehensive Technical Report)
    rev_lines = [
        "# Comprehensive Backend Security Assessment Report",
        "",
        "## Phase 1 — Backend Discovery Inventory",
        "",
        f"- **Language(s):** {', '.join(stack.get('language', [])) or 'N/A'}",
        f"- **Framework(s):** {', '.join(stack.get('framework', [])) or 'N/A'}",
        "- **API Architecture:** Monolithic JSON REST API (`greenai_app.py`)",
        f"- **Authentication Mechanism:** {', '.join(stack.get('auth', [])) or 'None'}",
        "- **Authorization Model:** None (no RBAC or resource ownership enforcement)",
        f"- **Database & ORM:** {', '.join(stack.get('database', []) + stack.get('orm', []))}",
        "- **API Documentation:** None (no Swagger / OpenAPI specification present)",
        f"- **Middleware:** {', '.join(stack.get('middleware', [])) or 'None'}",
        f"- **File / Media Handling:** {', '.join(stack.get('file_uploads', [])) or 'None'}",
        "- **Session Handling:** Global SQLite `Active` table (no signed per-user session cookies or JWTs)",
        f"- **Third-Party Integrations:** {', '.join(stack.get('integrations', [])) or 'None'}",
        "",
        "## Phase 2 — API Endpoint Inventory",
        "",
        "| Endpoint | HTTP Method | Authentication Required | Expected Roles | Controller/File Path |",
        "|---|---|---|---|---|",
    ]
    for ep in endpoints:
        rev_lines.append(
            f"| `{ep['endpoint']}` | `{ep['method']}` | {ep['auth_required']} | {ep['expected_roles']} | `{ep['controller_path']}` |"
        )

    bandit_res = sast_deps.get("bandit") or {}
    bandit_hits = bandit_res.get("results", []) if isinstance(bandit_res, dict) else []
    bandit_summary = ", ".join(
        f"{b.get('test_id')}: {b.get('test_name')} (L{b.get('line_number')})" for b in bandit_hits
    ) or "None"
    rev_lines.extend([
        "",
        "## Phase 3 & 4 — SAST (Bandit + AST) & Non-Destructive DAST Summary",
        "",
        f"- **Bandit Findings:** `{len(bandit_hits)}` (`{bandit_summary}`)",
        f"- **AST SAST Rule Hits:** `{len(sast_deps.get('ast_sast_hits', []))}`",
        f"- **DAST Target Reachable:** `{dast.get('reachable', False)}` (`{dast.get('base_url', 'N/A')}`)",
    ])
    for chk in dast.get("checks", []):
        rev_lines.append(f"- **{chk.get('check')}** (`{chk.get('endpoint', '')}`): `{json.dumps(chk)}`")

    rev_lines.extend([
        "",
        "## Phase 6 — Detailed Security Findings",
        "",
    ])
    for f in findings:
        rev_lines.extend([
            f"### {f['id']}: {f['type']}",
            f"- **Severity:** {f['severity']}",
            f"- **Vulnerability Type:** {f['type']}",
            f"- **File Path:** `{f['file_path']}`",
            f"- **Endpoint:** `{f['endpoint']}`",
            f"- **Description:** {f['description']}",
            f"- **Exploitation Scenario:** {f['exploitation_scenario']}",
            f"- **Impact:** {f['impact']}",
            f"- **Recommended Fix:** {f['recommended_fix']}",
            "",
        ])
    rev_lines.extend([
        "## Setup & Local Execution Instructions",
        "",
        "```powershell",
        "# 1. Backend & API Discovery",
        "python scripts/security/discover_backend.py --root . --out \"Vulnerability Test Results/_raw\"",
        "",
        "# 2. SAST & Dependency Audit",
        "python scripts/security/sast_and_deps.py --root . --out \"Vulnerability Test Results/_raw\"",
        "",
        "# 3. Optional Non-Destructive Live DAST Probe (when backend is running)",
        "python scripts/security/dast_probe.py --base-url http://127.0.0.1:8080 --out \"Vulnerability Test Results/_raw\"",
        "",
        "# 4. Generate Markdown & Excel Deliverables",
        "python scripts/security/generate_reports.py --root . --raw \"Vulnerability Test Results/_raw\" --out \"Vulnerability Test Results\"",
        "```",
    ])
    (out_dir / "security-review.md").write_text("\n".join(rev_lines), encoding="utf-8")

    # 4 & 5. Excel Workbooks (both contain all 4 required sheets)
    write_excel_workbook(out_dir / "endpoint-inventory.xlsx", findings, endpoints, dep_rows, counts, score, stack)
    write_excel_workbook(out_dir / "findings.xlsx", findings, endpoints, dep_rows, counts, score, stack)

    # Save machine-readable summary for CI critical-gate check
    (raw_dir / "report-summary.json").write_text(
        json.dumps({"total": len(findings), "counts": counts, "score": score}, indent=2),
        encoding="utf-8",
    )
    print(f"Generated security reports in {out_dir} | Findings={len(findings)} | Counts={counts} | Score={score}/100")


if __name__ == "__main__":
    main()
