"""
GreenAI Backend Baseline & Load Test Suite + Excel Report Generator
Executes 380+ real HTTP test cases against greenai_app.py using an isolated
temporary SQLite database (never touching instance/greenai.db) and exports a
multi-sheet Excel workbook with live formulas, charts, and bug findings.
"""

import os
import sys
import time
import json
import uuid
import math
import socket
import shutil
import sqlite3
import tempfile
import threading
import statistics
from datetime import datetime, timedelta
from concurrent.futures import ThreadPoolExecutor, as_completed

import requests
from werkzeug.serving import make_server
import openpyxl
from openpyxl.styles import Font, PatternFill, Alignment, Border, Side
from openpyxl.utils import get_column_letter
from openpyxl.chart import BarChart, LineChart, Reference

# Ensure project root is importable
PROJECT_ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
sys.path.insert(0, PROJECT_ROOT)

# Create isolated temp SQLite DB before importing greenai_app
TEMP_DIR = tempfile.mkdtemp(prefix="greenai_loadtest_")
TEST_DB_PATH = os.path.join(TEMP_DIR, "test_greenai.db").replace("\\", "/")
os.environ["DATABASE_URL"] = f"sqlite:///{TEST_DB_PATH}"

import greenai_app as backend  # noqa: E402


# ---------------------------------------------------------------------
# Helper Utilities
# ---------------------------------------------------------------------

def find_free_port():
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def percentile(sorted_vals, pct):
    if not sorted_vals:
        return 0.0
    k = (len(sorted_vals) - 1) * (pct / 100.0)
    f = math.floor(k)
    c = math.ceil(k)
    if f == c:
        return round(sorted_vals[int(k)], 2)
    d0 = sorted_vals[int(f)] * (c - k)
    d1 = sorted_vals[int(c)] * (k - f)
    return round(d0 + d1, 2)


class ServerThread(threading.Thread):
    def __init__(self, app, port):
        super().__init__(daemon=True)
        self.server = make_server("127.0.0.1", port, app, threaded=True)
        self.ctx = app.app_context()
        self.ctx.push()

    def run(self):
        self.server.serve_forever()

    def shutdown(self):
        self.server.shutdown()


# ---------------------------------------------------------------------
# Test Case Recorder
# ---------------------------------------------------------------------

class TestRunner:
    def __init__(self, base_url):
        self.base_url = base_url
        self.results = []
        self.findings = []
        self.wave_stats = []
        self._lock = threading.Lock()
        self._counter = 0
        self._tls = threading.local()

    def _get_session(self):
        sess = getattr(self._tls, "session", None)
        if sess is None:
            sess = requests.Session()
            sess.trust_env = False
            self._tls.session = sess
        return sess

    def next_id(self):
        with self._lock:
            self._counter += 1
            return f"TC-{self._counter:03d}"

    def execute_http(
        self,
        phase,
        category,
        method,
        path,
        expected_statuses,
        concurrency=1,
        json_body=None,
        raw_data=None,
        headers=None,
        params=None,
        req_summary="",
        validator=None,
        timeout=15,
        session=None,
    ):
        tc_id = self.next_id()
        url = f"{self.base_url}{path}"
        if session is not None:
            session.trust_env = False
            client = session
        else:
            client = self._get_session()
        start = time.perf_counter()
        actual_status = 0
        resp_size = 0
        resp_text = ""
        resp_json = None
        err_msg = ""

        try:
            kwargs = {"timeout": timeout}
            if params:
                kwargs["params"] = params
            if headers:
                kwargs["headers"] = headers
            if json_body is not None:
                kwargs["json"] = json_body
            elif raw_data is not None:
                kwargs["data"] = raw_data

            resp = client.request(method, url, **kwargs)
            elapsed_ms = round((time.perf_counter() - start) * 1000.0, 2)
            actual_status = resp.status_code
            resp_size = len(resp.content or b"")
            resp_text = resp.text[:400]
            try:
                resp_json = resp.json()
            except Exception:
                resp_json = None
        except Exception as exc:
            elapsed_ms = round((time.perf_counter() - start) * 1000.0, 2)
            actual_status = -1
            err_msg = str(exc)[:250]

        if isinstance(expected_statuses, int):
            expected_list = [expected_statuses]
        else:
            expected_list = list(expected_statuses)

        passed = actual_status in expected_list
        note = ""

        if actual_status == -1:
            passed = False
            note = f"Request error: {err_msg}"
        elif not passed:
            note = f"Expected HTTP {expected_list}, got {actual_status}. Body: {resp_text[:180]}"
        else:
            if validator is not None:
                try:
                    ok, vnote = validator(actual_status, resp_json, resp_text)
                    passed = ok
                    note = vnote
                except Exception as exc:
                    passed = False
                    note = f"Validator exception: {exc}"
            else:
                note = f"HTTP {actual_status} OK"

        record = {
            "test_id": tc_id,
            "phase": phase,
            "category": category,
            "endpoint": path.split("?")[0],
            "method": method,
            "concurrency": concurrency,
            "req_summary": req_summary or f"{method} {path}",
            "expected_status": "/".join(str(x) for x in expected_list),
            "actual_status": actual_status,
            "latency_ms": elapsed_ms,
            "result": "PASS" if passed else "FAIL",
            "resp_size": resp_size,
            "notes": note,
            "resp_json": resp_json,
            "resp_text": resp_text,
        }
        with self._lock:
            self.results.append(record)
        return record

    def add_finding(self, fid, severity, category, endpoint, tc_ids, evidence, root_cause, recommendation):
        self.findings.append({
            "id": fid,
            "severity": severity,
            "category": category,
            "endpoint": endpoint,
            "tc_ids": tc_ids,
            "evidence": evidence,
            "root_cause": root_cause,
            "recommendation": recommendation,
        })


# ---------------------------------------------------------------------
# Test Suites
# ---------------------------------------------------------------------

def run_baseline_functional_and_security(runner: TestRunner):
    phase_fn = "Baseline-Functional"
    phase_sec = "Baseline-Security"

    # ---- 1. User Signup (/userdetails) ----
    u1_email = f"farmer_{uuid.uuid4().hex[:8]}@greenai.test"
    u1_payload = {
        "name": "Ramesh Kumar",
        "email": u1_email,
        "password": "StrongPassword!123",
        "mobile": "9876543210",
        "language": "Telugu",
        "location": "17.3850, 78.4867",
        "crops": "Rice, Cotton",
        "land_size": "5 acres",
    }
    r = runner.execute_http(
        phase_fn, "User Signup", "POST", "/userdetails", 201,
        json_body=u1_payload, req_summary="Valid complete farmer signup",
        validator=lambda st, j, t: (j is not None and "id" in j, f"Created user id={j.get('id') if j else None}")
    )

    # Signup without password (nullable password column)
    u2_email = f"nopass_{uuid.uuid4().hex[:8]}@greenai.test"
    u2_payload = {
        "name": "Sita Devi",
        "email": u2_email,
        "mobile": "9123456789",
        "language": "Hindi",
        "location": "28.6139, 77.2090",
        "crops": "Wheat",
        "land_size": "3 acres",
    }
    runner.execute_http(
        phase_fn, "User Signup", "POST", "/userdetails", 201,
        json_body=u2_payload, req_summary="Signup omitting optional password"
    )

    # Signup missing required fields (expect 400)
    for missing_field in ["name", "email", "mobile", "language", "location", "crops", "land_size"]:
        bad = dict(u1_payload)
        bad["email"] = f"bad_{missing_field}_{uuid.uuid4().hex[:5]}@greenai.test"
        bad.pop(missing_field, None)
        runner.execute_http(
            phase_fn, "Input Validation", "POST", "/userdetails", 400,
            json_body=bad, req_summary=f"Signup missing required field '{missing_field}'"
        )

    # Empty JSON body on signup
    runner.execute_http(
        phase_fn, "Input Validation", "POST", "/userdetails", 400,
        json_body={}, req_summary="Signup with empty JSON {}"
    )

    # Unicode / Regional script signup
    u_uni_email = f"unicode_{uuid.uuid4().hex[:8]}@greenai.test"
    runner.execute_http(
        phase_fn, "Localization / Unicode", "POST", "/userdetails", 201,
        json_body={
            "name": "రమేష్ నాయుడు",
            "email": u_uni_email,
            "password": "Pass@unicode1",
            "mobile": "9988776655",
            "language": "తెలుగు",
            "location": "Guntur, Andhra Pradesh",
            "crops": "మిరప, పత్తి",
            "land_size": "4.5 ఎకరాలు",
        },
        req_summary="Signup with Telugu Unicode characters"
    )

    # SECURITY TEST: Duplicate email registration should be rejected (409 or 400)
    dup_rec = runner.execute_http(
        phase_sec, "Data Integrity", "POST", "/userdetails", [400, 409],
        json_body=u1_payload, req_summary="Duplicate email signup rejection check"
    )
    if dup_rec["result"] == "FAIL":
        runner.add_finding(
            "F-01", "High", "Data Integrity", "/userdetails", dup_rec["test_id"],
            f"Duplicate registration with email '{u1_email}' returned HTTP {dup_rec['actual_status']} instead of 409/400.",
            "UserDetails.email has no unique=True constraint and add_userdetails() does not check for existing email.",
            "Add unique=True to UserDetails.email and explicitly return HTTP 409 if email already exists."
        )

    # ---- 2. Login (/check_email) ----
    runner.execute_http(
        phase_fn, "Authentication", "POST", "/check_email", 200,
        json_body={"email": u1_email, "password": "StrongPassword!123"},
        req_summary="Valid email + correct password login",
        validator=lambda st, j, t: (j and j.get("status") == "success" and j.get("name") == "Ramesh Kumar", "Login verified")
    )
    runner.execute_http(
        phase_fn, "Authentication", "POST", "/check_email", 401,
        json_body={"email": u1_email, "password": "WrongPassword999"},
        req_summary="Valid email + wrong password -> 401"
    )
    runner.execute_http(
        phase_fn, "Authentication", "POST", "/check_email", 401,
        json_body={"email": u1_email, "password": ""},
        req_summary="Valid email + empty password string -> 401"
    )
    runner.execute_http(
        phase_fn, "Authentication", "POST", "/check_email", 404,
        json_body={"email": "does_not_exist@greenai.test", "password": "abc"},
        req_summary="Unregistered email login -> 404"
    )
    runner.execute_http(
        phase_fn, "Input Validation", "POST", "/check_email", 400,
        json_body={"password": "abc"},
        req_summary="Missing email in login payload -> 400"
    )
    runner.execute_http(
        phase_fn, "Input Validation", "POST", "/check_email", 400,
        json_body={},
        req_summary="Empty JSON in /check_email -> 400"
    )

    # SECURITY TEST: Auth bypass by omitting 'password' field for password-protected account
    bypass_rec = runner.execute_http(
        phase_sec, "Authentication Bypass", "POST", "/check_email", [400, 401],
        json_body={"email": u1_email},
        req_summary="Login omitting password key for password-protected user"
    )
    if bypass_rec["result"] == "FAIL":
        runner.add_finding(
            "F-02", "Critical", "Security / Auth", "/check_email", bypass_rec["test_id"],
            f"POST /check_email with only {{'email': '{u1_email}'}} (omitting 'password') returned HTTP {bypass_rec['actual_status']} (Login successful).",
            "check_email() evaluates `if password is not None and user.password:`, skipping password validation when 'password' is omitted.",
            "Always require and verify password when user.password is set (return 400/401 if password is None or empty)."
        )

    # SECURITY TEST: Legacy user without password accepting any random password
    nopass_rec = runner.execute_http(
        phase_sec, "Authentication Bypass", "POST", "/check_email", [400, 401],
        json_body={"email": u2_email, "password": "arbitrary_wrong_password"},
        req_summary="Password check on account created without password"
    )
    if nopass_rec["result"] == "FAIL":
        runner.add_finding(
            "F-03", "Medium", "Security / Auth", "/check_email", nopass_rec["test_id"],
            f"Account without stored password accepted arbitrary password with HTTP {nopass_rec['actual_status']}.",
            "check_email() skips check_password_hash() whenever user.password is NULL/empty.",
            "Enforce mandatory password at signup (/userdetails) and reject passwordless login attempts."
        )

    # SQL injection attempt on login
    runner.execute_http(
        phase_sec, "SQL Injection", "POST", "/check_email", [400, 401, 404],
        json_body={"email": "' OR '1'='1", "password": "' OR '1'='1"},
        req_summary="SQL injection payload in email/password"
    )

    # ---- 3. OTP Endpoints (/send_otp, /verify_otp) ----
    otp_email = u1_email
    runner.execute_http(
        phase_fn, "OTP Flow", "POST", "/send_otp", 400,
        json_body={}, req_summary="POST /send_otp missing email -> 400"
    )
    runner.execute_http(
        phase_fn, "OTP Flow", "POST", "/send_otp", 200,
        json_body={"email": otp_email},
        req_summary="POST /send_otp valid email (dev mode when SMTP unset)"
    )
    # Grab generated OTP from in-memory otp_storage to test valid verification
    generated_otp = backend.otp_storage.get(otp_email, "000000")
    runner.execute_http(
        phase_fn, "OTP Flow", "POST", "/verify_otp", 401,
        json_body={"email": otp_email, "otp": "999999" if generated_otp != "999999" else "111111"},
        req_summary="POST /verify_otp with invalid OTP -> 401"
    )
    runner.execute_http(
        phase_fn, "OTP Flow", "POST", "/verify_otp", 400,
        json_body={"email": otp_email},
        req_summary="POST /verify_otp missing OTP -> 400"
    )
    runner.execute_http(
        phase_fn, "OTP Flow", "POST", "/verify_otp", 400,
        json_body={"otp": "123456"},
        req_summary="POST /verify_otp missing email -> 400"
    )
    runner.execute_http(
        phase_fn, "OTP Flow", "POST", "/verify_otp", 200,
        json_body={"email": otp_email, "otp": generated_otp},
        req_summary="POST /verify_otp with valid generated OTP -> 200"
    )
    # Reuse consumed OTP
    runner.execute_http(
        phase_sec, "OTP Replay", "POST", "/verify_otp", 401,
        json_body={"email": otp_email, "otp": generated_otp},
        req_summary="OTP replay attack (reuse already-verified OTP) -> 401"
    )

    # ---- 4. Active Session & User Details (/add_active, /get_active_user_details, /get_current_user) ----
    runner.execute_http(
        phase_fn, "Session Management", "POST", "/add_active", 400,
        json_body={}, req_summary="POST /add_active missing email -> 400"
    )
    # Duplicate active check (otp_email already activated by verify_otp)
    runner.execute_http(
        phase_fn, "Session Management", "POST", "/add_active", 409,
        json_body={"email": otp_email}, req_summary="POST /add_active already active email -> 409"
    )
    runner.execute_http(
        phase_fn, "Session Management", "POST", "/add_active", 201,
        json_body={"email": u2_email}, req_summary="POST /add_active valid registered user -> 201"
    )
    # Unregistered email added to Active
    ghost_email = "ghost_unregistered@greenai.test"
    ghost_rec = runner.execute_http(
        phase_sec, "Data Integrity", "POST", "/add_active", [400, 404],
        json_body={"email": ghost_email}, req_summary="POST /add_active with unregistered email"
    )
    if ghost_rec["result"] == "FAIL":
        runner.add_finding(
            "F-04", "Low", "Data Integrity", "/add_active", ghost_rec["test_id"],
            f"Unregistered email '{ghost_email}' was accepted into Active table (HTTP {ghost_rec['actual_status']}).",
            "add_active() does not verify whether email exists in UserDetails, leaving orphan Active rows.",
            "Validate UserDetails.query.filter_by(email=email).first() before inserting into Active."
        )

    # Fetch active user details
    runner.execute_http(
        phase_fn, "User Profile", "GET", "/get_active_user_details", 200,
        params={"email": u1_email},
        req_summary="GET /get_active_user_details?email=... valid user",
        validator=lambda st, j, t: (j and j.get("data", {}).get("email") == u1_email, "Matched queried email")
    )
    runner.execute_http(
        phase_fn, "User Profile", "GET", "/get_active_user_details", 404,
        params={"email": "unknown_user@greenai.test"},
        req_summary="GET /get_active_user_details?email=unknown -> 404"
    )
    # Note: latest Active row is ghost_email, so calling without ?email= fails with 404!
    active_orphan_rec = runner.execute_http(
        phase_fn, "User Profile", "GET", "/get_active_user_details", 200,
        req_summary="GET /get_active_user_details without email param (latest active)"
    )
    if active_orphan_rec["result"] == "FAIL":
        runner.add_finding(
            "F-04b", "Medium", "Cascading Failure", "/get_active_user_details", active_orphan_rec["test_id"],
            f"Calling /get_active_user_details without ?email= returned HTTP {active_orphan_rec['actual_status']} after orphan Active row '{ghost_email}' was inserted.",
            "get_active_user_details() blindly picks Active.query.order_by(Active.id.desc()).first() and fails 404 if that row has no matching UserDetails.",
            "Enforce foreign-key/existence check in /add_active and fall back or join with UserDetails in /get_active_user_details."
        )
        # Re-add u_uni_email so subsequent profile tests have a valid latest active user
        runner.execute_http(
            phase_fn, "Session Management", "POST", "/add_active", 201,
            json_body={"email": u_uni_email}, req_summary="Activate unicode user for profile tests"
        )

    runner.execute_http(
        phase_fn, "User Profile", "GET", "/get_current_user", 200,
        params={"email": u1_email},
        req_summary="GET /get_current_user?email=... alias check",
        validator=lambda st, j, t: (j and "user" in j and "data" in j, "Has both user and data keys")
    )

    # ---- 5. Profile Update (/update_user_profile) ----
    runner.execute_http(
        phase_fn, "User Profile", "PUT", "/update_user_profile", 200,
        json_body={"target_email": u1_email, "crops": "Rice, Maize, Turmeric", "land_size": "7.5 acres"},
        req_summary="PUT /update_user_profile valid update by target_email",
        validator=lambda st, j, t: (j and j.get("data", {}).get("crops") == "Rice, Maize, Turmeric", "Crops updated")
    )
    runner.execute_http(
        phase_fn, "User Profile", "PUT", "/update_user_profile", 200,
        json_body={"target_email": u1_email, "language": "English", "location": "17.40, 78.50"},
        req_summary="PUT /update_user_profile update language & location"
    )
    runner.execute_http(
        phase_fn, "User Profile", "PUT", "/update_user_profile", 404,
        json_body={"target_email": "nonexistent@greenai.test", "name": "Nobody"},
        req_summary="PUT /update_user_profile nonexistent target_email -> 404"
    )
    runner.execute_http(
        phase_fn, "User Profile", "PUT", "/update_user_profile", 200,
        json_body={"target_email": u1_email},
        req_summary="PUT /update_user_profile no-op update (only target_email)"
    )

    # ---- 6. Community Chat (/send_message, /get_messages) ----
    runner.execute_http(
        phase_fn, "Community Chat", "POST", "/send_message", 201,
        json_body={"name": "Ramesh Kumar", "message": "Anyone seeing paddy blast after yesterday's rain?"},
        req_summary="POST /send_message valid farmer message",
        validator=lambda st, j, t: (j and j.get("data", {}).get("name") == "Ramesh Kumar", "Message stored")
    )
    runner.execute_http(
        phase_fn, "Community Chat", "POST", "/send_message", 201,
        json_body={"name": "రమేష్", "message": "వరి పంటలో అగ్గి తెగులు నివారణకు ఏ మందు వాడాలి?"},
        req_summary="POST /send_message Telugu Unicode message"
    )
    runner.execute_http(
        phase_fn, "Community Chat", "POST", "/send_message", 201,
        json_body={"name": "StressTester", "message": "A" * 2500},
        req_summary="POST /send_message large 2500-char payload"
    )
    runner.execute_http(
        phase_fn, "Input Validation", "POST", "/send_message", 400,
        json_body={"name": "Farmer"},
        req_summary="POST /send_message missing message -> 400"
    )
    runner.execute_http(
        phase_fn, "Input Validation", "POST", "/send_message", 400,
        json_body={"message": "Hello"},
        req_summary="POST /send_message missing name -> 400"
    )
    runner.execute_http(
        phase_fn, "Input Validation", "POST", "/send_message", 400,
        json_body={"name": "", "message": ""},
        req_summary="POST /send_message empty strings -> 400"
    )
    runner.execute_http(
        phase_fn, "Community Chat", "GET", "/get_messages", 200,
        req_summary="GET /get_messages retrieves stored messages",
        validator=lambda st, j, t: (j and isinstance(j.get("messages"), list) and len(j["messages"]) >= 3, f"Returned {len(j.get('messages', []))} messages")
    )

    # ---- 7. Reminders CRUD (/api/reminders) ----
    rem_create = runner.execute_http(
        phase_fn, "Reminders CRUD", "POST", "/api/reminders", 201,
        json_body={
            "user_id": 101,
            "reminder_type": "Irrigation",
            "crop_type": "Paddy",
            "date": "25/12/2026",
            "time": "06:30",
            "interval_type": "Daily",
        },
        req_summary="POST /api/reminders valid reminder",
        validator=lambda st, j, t: (j and j.get("success") and j.get("reminder", {}).get("id") is not None, "Created reminder")
    )
    rem_id = rem_create["resp_json"]["reminder"]["id"] if (rem_create["resp_json"] and "reminder" in rem_create["resp_json"]) else 1

    # Invalid date/time/missing fields
    runner.execute_http(
        phase_fn, "Input Validation", "POST", "/api/reminders", 400,
        json_body={"user_id": 101, "reminder_type": "Fertilizer", "crop_type": "Wheat", "date": "2026-12-25", "time": "08:00", "interval_type": "Weekly"},
        req_summary="POST /api/reminders invalid ISO date format (expects DD/MM/YYYY) -> 400"
    )
    runner.execute_http(
        phase_fn, "Input Validation", "POST", "/api/reminders", 400,
        json_body={"user_id": 101, "reminder_type": "Fertilizer", "crop_type": "Wheat", "date": "25/12/2026", "time": "25:99", "interval_type": "Weekly"},
        req_summary="POST /api/reminders invalid time '25:99' -> 400"
    )
    runner.execute_http(
        phase_fn, "Input Validation", "POST", "/api/reminders", 400,
        json_body={"user_id": 101},
        req_summary="POST /api/reminders missing required fields -> 400"
    )

    # GET reminders
    runner.execute_http(
        phase_fn, "Reminders CRUD", "GET", "/api/reminders", 200,
        params={"user_id": 101},
        req_summary="GET /api/reminders?user_id=101",
        validator=lambda st, j, t: (j and any(r["id"] == rem_id for r in j.get("reminders", [])), "Created reminder present in list")
    )
    # Non-integer user_id query param
    bad_uid_rec = runner.execute_http(
        phase_fn, "Input Validation", "GET", "/api/reminders", 400,
        params={"user_id": "invalid_str"},
        req_summary="GET /api/reminders?user_id=invalid_str should validate int -> 400"
    )
    if bad_uid_rec["result"] == "FAIL":
        runner.add_finding(
            "F-05", "Low", "Input Validation", "/api/reminders", bad_uid_rec["test_id"],
            f"GET /api/reminders?user_id=invalid_str returned HTTP {bad_uid_rec['actual_status']} empty list instead of 400.",
            "get_reminders() reads user_id as raw string without int parsing or validation.",
            "Parse user_id = int(request.args.get('user_id', 1)) and return 400 on ValueError."
        )

    # PUT update reminder
    runner.execute_http(
        phase_fn, "Reminders CRUD", "PUT", f"/api/reminders/{rem_id}", 200,
        json_body={"reminder_type": "Pesticide Spray", "time": "07:15", "interval_type": "Weekly"},
        req_summary="PUT /api/reminders/<id> valid update"
    )
    runner.execute_http(
        phase_fn, "Input Validation", "PUT", f"/api/reminders/{rem_id}", 400,
        json_body={"date": "bad-date"},
        req_summary="PUT /api/reminders/<id> invalid date -> 400"
    )

    # Nonexistent reminder PUT/DELETE (Expect 404, catches 404-masked-as-400 bug!)
    put_404 = runner.execute_http(
        phase_fn, "Error Handling", "PUT", "/api/reminders/999999", 404,
        json_body={"reminder_type": "Water"},
        req_summary="PUT /api/reminders/999999 nonexistent ID -> expect 404"
    )
    del_404 = runner.execute_http(
        phase_fn, "Error Handling", "DELETE", "/api/reminders/999999", 404,
        req_summary="DELETE /api/reminders/999999 nonexistent ID -> expect 404"
    )
    if put_404["result"] == "FAIL" or del_404["result"] == "FAIL":
        runner.add_finding(
            "F-06", "Medium", "Error Handling", "/api/reminders/<id>", f"{put_404['test_id']}, {del_404['test_id']}",
            f"Nonexistent reminder ID returned HTTP {put_404['actual_status']}/{del_404['actual_status']} instead of 404.",
            "Reminder.query.get_or_404() raises werkzeug.exceptions.NotFound, which is caught by `except Exception` and converted to HTTP 400.",
            "Use Reminder.query.get(reminder_id) and explicitly return 404 if None (or let HTTPException re-raise)."
        )

    # DELETE existing reminder + verify removed from GET + double delete check
    runner.execute_http(
        phase_fn, "Reminders CRUD", "DELETE", f"/api/reminders/{rem_id}", 200,
        req_summary="DELETE /api/reminders/<id> soft-delete active reminder"
    )
    runner.execute_http(
        phase_fn, "Reminders CRUD", "GET", "/api/reminders", 200,
        params={"user_id": 101},
        req_summary="GET /api/reminders?user_id=101 confirms soft-deleted reminder hidden",
        validator=lambda st, j, t: (j and not any(r["id"] == rem_id for r in j.get("reminders", [])), "Deleted reminder excluded")
    )
    double_del = runner.execute_http(
        phase_fn, "Error Handling", "DELETE", f"/api/reminders/{rem_id}", [404, 410],
        req_summary="DELETE already soft-deleted reminder -> expect 404/410"
    )
    if double_del["result"] == "FAIL":
        runner.add_finding(
            "F-07", "Low", "API Contract", "/api/reminders/<id>", double_del["test_id"],
            f"Deleting an already soft-deleted reminder returned HTTP {double_del['actual_status']} instead of 404.",
            "delete_reminder() fetches by PK without checking is_active == True.",
            "Check `if not reminder or not reminder.is_active: return ..., 404`."
        )

    # ---- 8. AI & Weather Endpoints Validation + Live Probe ----
    # Test missing GEMINI_API_KEY behavior temporarily in-process
    saved_key = os.environ.pop("GEMINI_API_KEY", None)
    runner.execute_http(
        phase_fn, "AI Configuration", "POST", "/api/chat", 500,
        json_body={"message": "Check paddy leaf spot"},
        req_summary="POST /api/chat without GEMINI_API_KEY -> 500"
    )
    runner.execute_http(
        phase_fn, "AI Configuration", "POST", "/api/predict_price", 500,
        json_body={"crop": "Wheat", "location": "Punjab"},
        req_summary="POST /api/predict_price without GEMINI_API_KEY -> 500"
    )
    if saved_key:
        os.environ["GEMINI_API_KEY"] = saved_key

    # Live external API checks (small safe sample: 2 weather, 1 chat, 1 predict_price)
    w_ok = runner.execute_http(
        phase_fn, "External Weather API", "GET", "/api/weather", 200,
        params={"lat": "17.3850", "lng": "78.4867"},
        req_summary="GET /api/weather live Open-Meteo (Hyderabad)",
        validator=lambda st, j, t: (j and j.get("success") and "temperature" in j and "soil_moisture" in j, "Live weather JSON OK"),
        timeout=20
    )
    w_bad = runner.execute_http(
        phase_fn, "External Weather API", "GET", "/api/weather", [400, 502],
        params={"lat": "not_a_float", "lng": "invalid"},
        req_summary="GET /api/weather invalid non-numeric coordinates",
        timeout=20
    )
    c_ok = runner.execute_http(
        phase_fn, "External Gemini AI", "POST", "/api/chat", 200,
        json_body={"message": "Give 2 short organic tips for tomato early blight."},
        req_summary="POST /api/chat live Gemini crop diagnosis prompt",
        validator=lambda st, j, t: (j and j.get("success") and len(j.get("reply", "")) > 20, "Gemini reply received"),
        timeout=35
    )
    p_ok = runner.execute_http(
        phase_fn, "External Gemini AI", "POST", "/api/predict_price", 200,
        json_body={"crop": "Wheat", "location": "Ludhiana Mandi, Punjab", "quantity": "20", "date": "2026-12-15"},
        req_summary="POST /api/predict_price live Gemini JSON forecast",
        validator=lambda st, j, t: (j and j.get("success") and isinstance(j.get("prediction", {}).get("predicted_price"), (int, float)), "Structured prediction JSON OK"),
        timeout=35
    )
    # Check if external network was blocked (e.g. inside sandbox)
    ext_records = [w_ok, w_bad, c_ok, p_ok]
    if any(r["actual_status"] in (500, 502) and r["result"] == "FAIL" for r in [w_ok, c_ok, p_ok]):
        # Distinguish network failure vs code bug in notes
        pass

    # ---- 9. Routing, HTTP Verb & Malformed Payload Checks ----
    runner.execute_http(phase_fn, "HTTP Routing", "GET", "/nonexistent_route_xyz", 404, req_summary="GET unknown route -> 404")
    runner.execute_http(phase_fn, "HTTP Routing", "GET", "/check_email", 405, req_summary="GET /check_email wrong HTTP method -> 405")
    runner.execute_http(phase_fn, "HTTP Routing", "DELETE", "/userdetails", 405, req_summary="DELETE /userdetails wrong HTTP method -> 405")
    runner.execute_http(phase_fn, "HTTP Routing", "POST", "/get_messages", 405, req_summary="POST /get_messages wrong HTTP method -> 405")

    # Malformed JSON body with application/json header (Expect 400, check if Flask handler turns it into 500!)
    bad_json_routes = [
        ("POST", "/check_email"),
        ("POST", "/userdetails"),
        ("POST", "/send_otp"),
        ("POST", "/send_message"),
        ("POST", "/api/reminders"),
    ]
    bad_json_fails = []
    for m, p in bad_json_routes:
        rec = runner.execute_http(
            phase_fn, "Error Handling", m, p, 400,
            raw_data="{corrupted_json::",
            headers={"Content-Type": "application/json"},
            req_summary=f"{m} {p} malformed JSON -> expect 400"
        )
        if rec["result"] == "FAIL":
            bad_json_fails.append(f"{rec['test_id']} ({p} -> {rec['actual_status']})")
    if bad_json_fails:
        runner.add_finding(
            "F-08", "Medium", "Error Handling", "Multiple Endpoints", ", ".join(bad_json_fails),
            f"Malformed JSON payloads with Content-Type: application/json returned HTTP 500 instead of 400: {', '.join(bad_json_fails)}.",
            "request.get_json() inside `try...except Exception` catches werkzeug.exceptions.BadRequest and returns 500 Internal server error.",
            "Use `request.get_json(silent=True)` or re-raise HTTPException before `except Exception`."
        )

    # Extra baseline boundary/validation cases to broaden functional coverage (~30 more targeted cases)
    # 10 negative/boundary reminder dates & intervals
    boundary_dates = ["32/01/2026", "29/02/2026", "00/12/2026", "15/13/2026", "abc", "", "12-12-2026"]
    for bd in boundary_dates:
        runner.execute_http(
            phase_fn, "Boundary Validation", "POST", "/api/reminders", 400,
            json_body={"user_id": 101, "reminder_type": "Water", "crop_type": "Rice", "date": bd, "time": "09:00", "interval_type": "Once"},
            req_summary=f"POST /api/reminders invalid date '{bd}' -> 400"
        )

    # Various valid reminder types & intervals
    for rtype, ctype, itype in [
        ("Watering", "Rice", "Daily"),
        ("Fertilization", "Wheat", "Weekly"),
        ("Pest Control", "Cotton", "Biweekly"),
        ("Harvesting", "Sugarcane", "Monthly"),
        ("Soil Testing", "Soybean", "Once"),
        ("Weeding", "Maize", "Every 3 Days"),
        ("Pruning", "Tomato", "Custom"),
        ("Mulching", "Chilli", "Once"),
    ]:
        runner.execute_http(
            phase_fn, "Reminders CRUD", "POST", "/api/reminders", 201,
            json_body={"user_id": 202, "reminder_type": rtype, "crop_type": ctype, "date": "30/12/2026", "time": "08:00", "interval_type": itype},
            req_summary=f"POST /api/reminders {rtype} for {ctype} ({itype})"
        )

    # Additional profile / active / chat edge cases
    for lang in ["English", "Hindi", "Telugu", "Tamil", "Kannada", "Marathi"]:
        runner.execute_http(
            phase_fn, "User Profile", "PUT", "/update_user_profile", 200,
            json_body={"target_email": u1_email, "language": lang},
            req_summary=f"PUT /update_user_profile switch language to {lang}"
        )

    return u1_email


def run_sequential_baseline(runner: TestRunner, test_email: str):
    """70 sequential baseline requests (10 per core endpoint) for clean single-user latency baselines."""
    phase = "Baseline-Latency"
    sess = requests.Session()

    for i in range(10):
        email_i = f"seq_user_{i}_{uuid.uuid4().hex[:6]}@greenai.test"
        runner.execute_http(
            phase, "Seq-Signup", "POST", "/userdetails", 201,
            json_body={
                "name": f"Seq Farmer {i}", "email": email_i, "password": "Password123",
                "mobile": "9000000001", "language": "English", "location": "17.38,78.48",
                "crops": "Wheat", "land_size": "2 acres"
            },
            req_summary=f"Seq baseline signup #{i+1}", session=sess
        )
    for i in range(10):
        runner.execute_http(
            phase, "Seq-Login", "POST", "/check_email", 200,
            json_body={"email": test_email, "password": "StrongPassword!123"},
            req_summary=f"Seq baseline login #{i+1}", session=sess
        )
    for i in range(10):
        runner.execute_http(
            phase, "Seq-Profile", "GET", "/get_active_user_details", 200,
            params={"email": test_email},
            req_summary=f"Seq baseline profile read #{i+1}", session=sess
        )
    for i in range(10):
        runner.execute_http(
            phase, "Seq-ChatWrite", "POST", "/send_message", 201,
            json_body={"name": "SeqFarmer", "message": f"Baseline chat msg #{i+1}"},
            req_summary=f"Seq baseline chat post #{i+1}", session=sess
        )
    for i in range(10):
        runner.execute_http(
            phase, "Seq-ChatRead", "GET", "/get_messages", 200,
            req_summary=f"Seq baseline chat list #{i+1}", session=sess
        )
    for i in range(10):
        runner.execute_http(
            phase, "Seq-RemWrite", "POST", "/api/reminders", 201,
            json_body={"user_id": 303, "reminder_type": "Irrigation", "crop_type": "Wheat", "date": "28/12/2026", "time": "07:00", "interval_type": "Daily"},
            req_summary=f"Seq baseline reminder create #{i+1}", session=sess
        )
    for i in range(10):
        runner.execute_http(
            phase, "Seq-RemRead", "GET", "/api/reminders", 200,
            params={"user_id": 303},
            req_summary=f"Seq baseline reminder list #{i+1}", session=sess
        )


def run_concurrent_load_wave(runner: TestRunner, wave_name: str, concurrency: int, total_requests: int, test_email: str, heavy_writes: bool = False):
    """Execute a multi-threaded HTTP load wave and capture wave-level throughput and percentiles."""
    t_start = time.perf_counter()
    wave_records = []

    def worker(idx):
        mod = idx % 10
        if heavy_writes:
            # 80% write / 20% read stress
            if mod in (0, 1, 2):
                return runner.execute_http(
                    wave_name, "Load-Write-Chat", "POST", "/send_message", 201, concurrency=concurrency,
                    json_body={"name": f"LoadFarmer{idx}", "message": f"Burst stress message {idx}"},
                    req_summary=f"{wave_name} POST /send_message #{idx}"
                )
            elif mod in (3, 4, 5):
                return runner.execute_http(
                    wave_name, "Load-Write-Reminder", "POST", "/api/reminders", 201, concurrency=concurrency,
                    json_body={"user_id": 500 + (idx % 5), "reminder_type": "Spray", "crop_type": "Cotton", "date": "31/12/2026", "time": "06:00", "interval_type": "Weekly"},
                    req_summary=f"{wave_name} POST /api/reminders #{idx}"
                )
            elif mod in (6, 7):
                u_email = f"load_{wave_name}_{idx}_{uuid.uuid4().hex[:5]}@greenai.test"
                return runner.execute_http(
                    wave_name, "Load-Write-Signup", "POST", "/userdetails", 201, concurrency=concurrency,
                    json_body={"name": f"LoadUser {idx}", "email": u_email, "password": "Pass123!", "mobile": "9888877777", "language": "Hindi", "location": "Punjab", "crops": "Wheat", "land_size": "4 acres"},
                    req_summary=f"{wave_name} POST /userdetails #{idx}"
                )
            elif mod == 8:
                return runner.execute_http(
                    wave_name, "Load-Write-Profile", "PUT", "/update_user_profile", 200, concurrency=concurrency,
                    json_body={"target_email": test_email, "land_size": f"{5 + (idx % 10)} acres"},
                    req_summary=f"{wave_name} PUT /update_user_profile #{idx}"
                )
            else:
                return runner.execute_http(
                    wave_name, "Load-Read-Chat", "GET", "/get_messages", 200, concurrency=concurrency,
                    req_summary=f"{wave_name} GET /get_messages #{idx}"
                )
        else:
            # Realistic balanced traffic (~65% reads, ~35% writes/auth)
            if mod in (0, 1):
                return runner.execute_http(
                    wave_name, "Load-Read-Profile", "GET", "/get_active_user_details", 200, concurrency=concurrency,
                    params={"email": test_email}, req_summary=f"{wave_name} GET /get_active_user_details #{idx}"
                )
            elif mod in (2, 3):
                return runner.execute_http(
                    wave_name, "Load-Read-Chat", "GET", "/get_messages", 200, concurrency=concurrency,
                    req_summary=f"{wave_name} GET /get_messages #{idx}"
                )
            elif mod in (4, 5):
                return runner.execute_http(
                    wave_name, "Load-Read-Reminders", "GET", "/api/reminders", 200, concurrency=concurrency,
                    params={"user_id": 202}, req_summary=f"{wave_name} GET /api/reminders #{idx}"
                )
            elif mod == 6:
                return runner.execute_http(
                    wave_name, "Load-Auth-Login", "POST", "/check_email", 200, concurrency=concurrency,
                    json_body={"email": test_email, "password": "StrongPassword!123"},
                    req_summary=f"{wave_name} POST /check_email #{idx}"
                )
            elif mod == 7:
                return runner.execute_http(
                    wave_name, "Load-Write-Chat", "POST", "/send_message", 201, concurrency=concurrency,
                    json_body={"name": f"Farmer{idx}", "message": f"Concurrent wave message {idx}"},
                    req_summary=f"{wave_name} POST /send_message #{idx}"
                )
            elif mod == 8:
                return runner.execute_http(
                    wave_name, "Load-Write-Reminder", "POST", "/api/reminders", 201, concurrency=concurrency,
                    json_body={"user_id": 202, "reminder_type": "Irrigation", "crop_type": "Rice", "date": "29/12/2026", "time": "07:30", "interval_type": "Daily"},
                    req_summary=f"{wave_name} POST /api/reminders #{idx}"
                )
            else:
                return runner.execute_http(
                    wave_name, "Load-Read-CurrentUser", "GET", "/get_current_user", 200, concurrency=concurrency,
                    params={"email": test_email}, req_summary=f"{wave_name} GET /get_current_user #{idx}"
                )

    with ThreadPoolExecutor(max_workers=concurrency) as pool:
        futures = [pool.submit(worker, i) for i in range(total_requests)]
        for f in as_completed(futures):
            wave_records.append(f.result())

    duration_s = round(time.perf_counter() - t_start, 3)
    lats = sorted(r["latency_ms"] for r in wave_records)
    passes = sum(1 for r in wave_records if r["result"] == "PASS")
    fails = len(wave_records) - passes
    rps = round(len(wave_records) / duration_s, 2) if duration_s > 0 else 0.0

    sqlite_locks = sum(1 for r in wave_records if "locked" in r["notes"].lower())
    runner.wave_stats.append({
        "wave": wave_name,
        "concurrency": concurrency,
        "total": len(wave_records),
        "duration_s": duration_s,
        "rps": rps,
        "passed": passes,
        "failed": fails,
        "error_rate": round((fails / len(wave_records)) * 100.0, 2) if wave_records else 0.0,
        "min_ms": round(min(lats), 2) if lats else 0.0,
        "avg_ms": round(statistics.mean(lats), 2) if lats else 0.0,
        "p50_ms": percentile(lats, 50),
        "p95_ms": percentile(lats, 95),
        "p99_ms": percentile(lats, 99),
        "max_ms": round(max(lats), 2) if lats else 0.0,
        "notes": f"SQLite lock errors: {sqlite_locks}" if sqlite_locks else "No lock failures observed",
    })


def run_race_condition_probe(runner: TestRunner):
    """Fire 10 simultaneous POST /add_active calls with the same unregistered/new email to test TOCTOU race."""
    race_email = f"race_{uuid.uuid4().hex[:8]}@greenai.test"
    runner.execute_http(
        "Baseline-Security", "Race Setup", "POST", "/userdetails", 201,
        json_body={"name": "RaceUser", "email": race_email, "password": "Password1", "mobile": "9999999999", "language": "English", "location": "AP", "crops": "Rice", "land_size": "2 acres"},
        req_summary="Setup user for add_active concurrency race test"
    )

    def fire_active(i):
        return runner.execute_http(
            "Load-Wave-25T", "Race-Condition", "POST", "/add_active", [201, 409], concurrency=10,
            json_body={"email": race_email},
            req_summary=f"Concurrent /add_active same-email burst #{i+1}"
        )

    with ThreadPoolExecutor(max_workers=10) as pool:
        recs = list(pool.map(fire_active, range(10)))

    created_count = sum(1 for r in recs if r["actual_status"] == 201)
    if created_count > 1:
        tc_list = ", ".join(r["test_id"] for r in recs if r["actual_status"] == 201)
        runner.add_finding(
            "F-09", "Medium", "Concurrency / Race", "/add_active", tc_list,
            f"10 concurrent POST /add_active requests for the same email produced {created_count} HTTP 201 inserts instead of 1.",
            "TOCTOU race between Active.query.filter_by(email=email).first() and db.session.commit(); Active.email lacks unique=True.",
            "Add unique=True on Active.email and handle IntegrityError as HTTP 409."
        )


# ---------------------------------------------------------------------
# Excel Report Generator (OpenPyXL)
# ---------------------------------------------------------------------

def generate_excel_report(runner: TestRunner, output_path: str, total_duration_s: float):
    # Normalize Finding IDs cleanly in severity/discovery order
    for idx, fnd in enumerate(runner.findings, start=1):
        fnd["id"] = f"F-{idx:02d}"

    wb = openpyxl.Workbook()
    # Remove default sheet
    wb.remove(wb.active)

    # Shared styles
    header_fill = PatternFill("solid", fgColor="1B5E20")
    subhdr_fill = PatternFill("solid", fgColor="2E7D32")
    title_fill = PatternFill("solid", fgColor="0D3B1E")
    zebra_fill = PatternFill("solid", fgColor="F4F9F4")
    pass_fill = PatternFill("solid", fgColor="DCFCE7")
    fail_fill = PatternFill("solid", fgColor="FEE2E2")
    warn_fill = PatternFill("solid", fgColor="FEF3C7")

    crit_fill = PatternFill("solid", fgColor="FECACA")
    high_fill = PatternFill("solid", fgColor="FED7AA")
    med_fill = PatternFill("solid", fgColor="FEF08A")
    low_fill = PatternFill("solid", fgColor="DBEAFE")

    white_bold = Font(name="Calibri", size=11, bold=True, color="FFFFFF")
    title_font = Font(name="Calibri", size=16, bold=True, color="FFFFFF")
    sec_font = Font(name="Calibri", size=12, bold=True, color="1B5E20")
    body_font = Font(name="Calibri", size=10, color="1F2937")
    bold_font = Font(name="Calibri", size=10, bold=True, color="111827")
    pass_font = Font(name="Calibri", size=10, bold=True, color="166534")
    fail_font = Font(name="Calibri", size=10, bold=True, color="991B1B")

    thin_side = Side(border_style="thin", color="D1D5DB")
    border = Border(left=thin_side, right=thin_side, top=thin_side, bottom=thin_side)

    total_cases = len(runner.results)
    last_tc_row = total_cases + 1  # row 1 is header on 'All Test Cases'

    # =================================================================
    # Sheet 1: Executive Summary
    # =================================================================
    ws_sum = wb.create_sheet("Executive Summary")
    ws_sum.views.sheetView[0].showGridLines = True

    ws_sum.merge_cells("A1:H1")
    ws_sum["A1"] = "GREEN AI BACKEND — BASELINE & LOAD TEST REPORT"
    ws_sum["A1"].font = title_font
    ws_sum["A1"].fill = title_fill
    ws_sum["A1"].alignment = Alignment(horizontal="left", vertical="center", indent=1)
    ws_sum.row_dimensions[1].height = 34

    ws_sum.merge_cells("A2:H2")
    ws_sum["A2"] = f"Target: greenai_app.py (Flask + SQLAlchemy/SQLite) | Generated: {datetime.now().strftime('%Y-%m-%d %H:%M:%S')} | Total Duration: {round(total_duration_s, 2)}s"
    ws_sum["A2"].font = Font(name="Calibri", size=10, italic=True, color="374151")
    ws_sum["A2"].fill = zebra_fill
    ws_sum["A2"].alignment = Alignment(horizontal="left", vertical="center", indent=1)
    ws_sum.row_dimensions[2].height = 20

    # Overall KPI Table (Rows 4-7) using live formulas
    ws_sum["A4"] = "Overall Test Execution KPIs"
    ws_sum["A4"].font = sec_font

    kpi_headers = ["Total Test Cases", "Passed", "Failed / Defected", "Pass Rate", "Avg Latency (ms)", "Min Latency (ms)", "Max Latency (ms)", "Overall Throughput (Req/s)"]
    for col_idx, h in enumerate(kpi_headers, 1):
        c = ws_sum.cell(row=5, column=col_idx, value=h)
        c.font = white_bold
        c.fill = header_fill
        c.alignment = Alignment(horizontal="center", vertical="center", wrap_text=True)
        c.border = border
    ws_sum.row_dimensions[5].height = 26

    kpi_formulas = [
        f"=COUNTA('All Test Cases'!A2:A{last_tc_row})",
        f"=COUNTIF('All Test Cases'!K2:K{last_tc_row}, \"PASS\")",
        f"=COUNTIF('All Test Cases'!K2:K{last_tc_row}, \"FAIL\")",
        "=IF(A6>0, B6/A6, 0)",
        f"=AVERAGE('All Test Cases'!J2:J{last_tc_row})",
        f"=MIN('All Test Cases'!J2:J{last_tc_row})",
        f"=MAX('All Test Cases'!J2:J{last_tc_row})",
        f"=IF({round(total_duration_s, 3)}>0, A6/{round(total_duration_s, 3)}, 0)",
    ]
    for col_idx, val in enumerate(kpi_formulas, 1):
        c = ws_sum.cell(row=6, column=col_idx, value=val)
        c.font = Font(name="Calibri", size=13, bold=True, color="111827")
        c.alignment = Alignment(horizontal="center", vertical="center")
        c.border = border
        if col_idx == 2:
            c.fill = pass_fill
            c.font = Font(name="Calibri", size=13, bold=True, color="166534")
        elif col_idx == 3:
            c.fill = fail_fill
            c.font = Font(name="Calibri", size=13, bold=True, color="991B1B")
        elif col_idx == 4:
            c.number_format = "0.0%"
        elif col_idx in (5, 6, 7, 8):
            c.number_format = "0.00"
    ws_sum.row_dimensions[6].height = 28

    # Phase Breakdown Table (Rows 9-16) using COUNTIFS / AVERAGEIFS
    ws_sum["A8"] = "Results Breakdown by Test Phase"
    ws_sum["A8"].font = sec_font

    phase_headers = ["Test Phase", "Total Cases", "Passed", "Failed", "Pass Rate", "Avg Latency (ms)", "Min (ms)", "Max (ms)"]
    for col_idx, h in enumerate(phase_headers, 1):
        c = ws_sum.cell(row=9, column=col_idx, value=h)
        c.font = white_bold
        c.fill = subhdr_fill
        c.alignment = Alignment(horizontal="center", vertical="center")
        c.border = border
    ws_sum.row_dimensions[9].height = 24

    phases = [
        "Baseline-Functional",
        "Baseline-Security",
        "Baseline-Latency",
        "Load-Wave-10T",
        "Load-Wave-25T",
        "Load-Wave-40T",
    ]
    for idx, ph in enumerate(phases, start=10):
        vals = [
            ph,
            f"=COUNTIF('All Test Cases'!$B$2:$B${last_tc_row}, A{idx})",
            f"=COUNTIFS('All Test Cases'!$B$2:$B${last_tc_row}, A{idx}, 'All Test Cases'!$K$2:$K${last_tc_row}, \"PASS\")",
            f"=COUNTIFS('All Test Cases'!$B$2:$B${last_tc_row}, A{idx}, 'All Test Cases'!$K$2:$K${last_tc_row}, \"FAIL\")",
            f"=IF(B{idx}>0, C{idx}/B{idx}, 0)",
            f"=IF(B{idx}>0, AVERAGEIF('All Test Cases'!$B$2:$B${last_tc_row}, A{idx}, 'All Test Cases'!$J$2:$J${last_tc_row}), 0)",
            round(min((r["latency_ms"] for r in runner.results if r["phase"] == ph), default=0.0), 2),
            round(max((r["latency_ms"] for r in runner.results if r["phase"] == ph), default=0.0), 2),
        ]
        for col_idx, val in enumerate(vals, 1):
            c = ws_sum.cell(row=idx, column=col_idx, value=val)
            c.font = bold_font if col_idx == 1 else body_font
            c.border = border
            c.alignment = Alignment(horizontal="left" if col_idx == 1 else "center", vertical="center")
            if idx % 2 == 1:
                c.fill = zebra_fill
            if col_idx == 5:
                c.number_format = "0.0%"
            elif col_idx in (6, 7, 8):
                c.number_format = "0.00"

    # Findings Executive Summary Table on Sheet 1 (Row 18+)
    ws_sum["A17"] = "Executive Summary of Defects & Key Findings"
    ws_sum["A17"].font = sec_font

    f_sum_headers = ["Finding ID", "Severity", "Category", "Endpoint", "Triggering Cases", "Observed Issue Summary"]
    for col_idx, h in enumerate(f_sum_headers, 1):
        c = ws_sum.cell(row=18, column=col_idx, value=h)
        c.font = white_bold
        c.fill = header_fill
        c.alignment = Alignment(horizontal="center", vertical="center")
        c.border = border
    ws_sum.merge_cells("F18:H18")
    ws_sum.cell(row=18, column=7).border = border
    ws_sum.cell(row=18, column=8).border = border
    ws_sum.row_dimensions[18].height = 24

    for idx, fnd in enumerate(runner.findings, start=19):
        ws_sum.merge_cells(start_row=idx, start_column=6, end_row=idx, end_column=8)
        row_vals = [fnd["id"], fnd["severity"], fnd["category"], fnd["endpoint"], fnd["tc_ids"], fnd["evidence"]]
        for col_idx, val in enumerate(row_vals, 1):
            c = ws_sum.cell(row=idx, column=col_idx, value=val)
            c.font = bold_font if col_idx in (1, 2) else body_font
            c.border = border
            c.alignment = Alignment(horizontal="center" if col_idx in (1, 2) else "left", vertical="center", wrap_text=True)
            if col_idx == 2:
                sev = val.lower()
                c.fill = crit_fill if sev == "critical" else high_fill if sev == "high" else med_fill if sev == "medium" else low_fill
        ws_sum.cell(row=idx, column=7).border = border
        ws_sum.cell(row=idx, column=8).border = border
        ws_sum.row_dimensions[idx].height = 30

    sum_widths = [24, 15, 18, 22, 18, 22, 18, 24]
    for i, w in enumerate(sum_widths, 1):
        ws_sum.column_dimensions[get_column_letter(i)].width = w

    # =================================================================
    # Sheet 2: Endpoint Performance
    # =================================================================
    ws_ep = wb.create_sheet("Endpoint Performance")
    ep_headers = [
        "Endpoint", "Method", "Total Requests", "Passed", "Failed",
        "Pass Rate", "Min (ms)", "Avg (ms)", "P50 (ms)", "P95 (ms)",
        "P99 (ms)", "Max (ms)", "Avg Resp (B)", "Status Codes Observed"
    ]
    for col_idx, h in enumerate(ep_headers, 1):
        c = ws_ep.cell(row=1, column=col_idx, value=h)
        c.font = white_bold
        c.fill = header_fill
        c.alignment = Alignment(horizontal="center", vertical="center", wrap_text=True)
        c.border = border
    ws_ep.row_dimensions[1].height = 26
    ws_ep.freeze_panes = "A2"

    # Group by (endpoint, method)
    ep_groups = {}
    for r in runner.results:
        key = (r["endpoint"], r["method"])
        ep_groups.setdefault(key, []).append(r)

    sorted_keys = sorted(ep_groups.keys(), key=lambda k: (k[0], k[1]))
    for row_idx, (ep, meth) in enumerate(sorted_keys, start=2):
        recs = ep_groups[(ep, meth)]
        lats = sorted(r["latency_ms"] for r in recs)
        tot = len(recs)
        ps = sum(1 for r in recs if r["result"] == "PASS")
        fl = tot - ps
        avg_sz = round(statistics.mean(r["resp_size"] for r in recs), 1)
        codes = ", ".join(str(c) for c in sorted(set(r["actual_status"] for r in recs)))
        row_vals = [
            ep, meth, tot, ps, fl,
            f"=IF(C{row_idx}>0, D{row_idx}/C{row_idx}, 0)",
            round(min(lats), 2), round(statistics.mean(lats), 2),
            percentile(lats, 50), percentile(lats, 95), percentile(lats, 99),
            round(max(lats), 2), avg_sz, codes
        ]
        for col_idx, val in enumerate(row_vals, 1):
            c = ws_ep.cell(row=row_idx, column=col_idx, value=val)
            c.font = bold_font if col_idx in (1, 2) else body_font
            c.border = border
            c.alignment = Alignment(horizontal="left" if col_idx in (1, 14) else "center", vertical="center")
            if row_idx % 2 == 1:
                c.fill = zebra_fill
            if col_idx == 6:
                c.number_format = "0.0%"
            elif col_idx in (7, 8, 9, 10, 11, 12, 13):
                c.number_format = "0.00"

    last_ep_row = len(sorted_keys) + 1
    ep_widths = [28, 10, 14, 10, 10, 12, 11, 11, 11, 11, 11, 11, 13, 22]
    for i, w in enumerate(ep_widths, 1):
        ws_ep.column_dimensions[get_column_letter(i)].width = w

    # Latency Bar Chart on Endpoint Performance
    chart_ep = BarChart()
    chart_ep.type = "col"
    chart_ep.title = "Avg vs P95 Latency by Endpoint (ms)"
    chart_ep.y_axis.title = "Latency (ms)"
    chart_ep.x_axis.title = "Endpoint"
    data_ref = Reference(ws_ep, min_col=8, max_col=10, min_row=1, max_row=last_ep_row)
    cats_ref = Reference(ws_ep, min_col=1, min_row=2, max_row=last_ep_row)
    chart_ep.add_data(data_ref, titles_from_data=True)
    chart_ep.set_categories(cats_ref)
    chart_ep.width = 24
    chart_ep.height = 12
    ws_ep.add_chart(chart_ep, f"A{last_ep_row + 3}")

    # =================================================================
    # Sheet 3: Load Test Waves
    # =================================================================
    ws_wv = wb.create_sheet("Load Test Waves")
    wv_headers = [
        "Wave Name", "Concurrency (Threads)", "Total Requests", "Duration (s)",
        "Throughput (Req/s)", "Passed", "Failed", "Error Rate",
        "Min (ms)", "Avg (ms)", "P50 (ms)", "P95 (ms)", "P99 (ms)", "Max (ms)", "Notes"
    ]
    for col_idx, h in enumerate(wv_headers, 1):
        c = ws_wv.cell(row=1, column=col_idx, value=h)
        c.font = white_bold
        c.fill = header_fill
        c.alignment = Alignment(horizontal="center", vertical="center", wrap_text=True)
        c.border = border
    ws_wv.row_dimensions[1].height = 26

    # Add Sequential Baseline row for direct comparison
    seq_recs = [r for r in runner.results if r["phase"] == "Baseline-Latency"]
    seq_lats = sorted(r["latency_ms"] for r in seq_recs)
    seq_tot_ms = sum(seq_lats)
    seq_row = {
        "wave": "Baseline-Latency (Sequential)",
        "concurrency": 1,
        "total": len(seq_recs),
        "duration_s": round(seq_tot_ms / 1000.0, 3),
        "rps": round(len(seq_recs) / (seq_tot_ms / 1000.0), 2) if seq_tot_ms > 0 else 0.0,
        "passed": sum(1 for r in seq_recs if r["result"] == "PASS"),
        "failed": sum(1 for r in seq_recs if r["result"] == "FAIL"),
        "min_ms": round(min(seq_lats), 2) if seq_lats else 0.0,
        "avg_ms": round(statistics.mean(seq_lats), 2) if seq_lats else 0.0,
        "p50_ms": percentile(seq_lats, 50),
        "p95_ms": percentile(seq_lats, 95),
        "p99_ms": percentile(seq_lats, 99),
        "max_ms": round(max(seq_lats), 2) if seq_lats else 0.0,
        "notes": "Single-thread sequential baseline",
    }
    all_waves = [seq_row] + runner.wave_stats

    for row_idx, w in enumerate(all_waves, start=2):
        vals = [
            w["wave"], w["concurrency"], w["total"], w["duration_s"],
            w["rps"], w["passed"], w["failed"],
            f"=IF(C{row_idx}>0, G{row_idx}/C{row_idx}, 0)",
            w["min_ms"], w["avg_ms"], w["p50_ms"], w["p95_ms"], w["p99_ms"], w["max_ms"], w["notes"]
        ]
        for col_idx, val in enumerate(vals, 1):
            c = ws_wv.cell(row=row_idx, column=col_idx, value=val)
            c.font = bold_font if col_idx == 1 else body_font
            c.border = border
            c.alignment = Alignment(horizontal="left" if col_idx in (1, 15) else "center", vertical="center")
            if col_idx == 8:
                c.number_format = "0.0%"
            elif col_idx in (4, 5, 9, 10, 11, 12, 13, 14):
                c.number_format = "0.00"

    wv_widths = [28, 18, 14, 13, 17, 10, 10, 12, 11, 11, 11, 11, 11, 11, 32]
    for i, w in enumerate(wv_widths, 1):
        ws_wv.column_dimensions[get_column_letter(i)].width = w

    chart_wv = BarChart()
    chart_wv.title = "Throughput (Req/s) vs Concurrency Waves"
    chart_wv.y_axis.title = "Requests / sec"
    chart_wv.add_data(Reference(ws_wv, min_col=5, min_row=1, max_row=len(all_waves) + 1), titles_from_data=True)
    chart_wv.set_categories(Reference(ws_wv, min_col=1, min_row=2, max_row=len(all_waves) + 1))
    chart_wv.width = 18
    chart_wv.height = 10
    ws_wv.add_chart(chart_wv, "A9")

    # =================================================================
    # Sheet 4: Key Findings & Bugs
    # =================================================================
    ws_fnd = wb.create_sheet("Key Findings & Bugs")
    fnd_headers = [
        "Finding ID", "Severity", "Category", "Endpoint(s)",
        "Triggering Test Case(s)", "Observed Behaviour / Evidence",
        "Root Cause in greenai_app.py", "Recommended Fix"
    ]
    for col_idx, h in enumerate(fnd_headers, 1):
        c = ws_fnd.cell(row=1, column=col_idx, value=h)
        c.font = white_bold
        c.fill = header_fill
        c.alignment = Alignment(horizontal="center", vertical="center", wrap_text=True)
        c.border = border
    ws_fnd.row_dimensions[1].height = 26
    ws_fnd.freeze_panes = "A2"

    for row_idx, fnd in enumerate(runner.findings, start=2):
        vals = [
            fnd["id"], fnd["severity"], fnd["category"], fnd["endpoint"],
            fnd["tc_ids"], fnd["evidence"], fnd["root_cause"], fnd["recommendation"]
        ]
        for col_idx, val in enumerate(vals, 1):
            c = ws_fnd.cell(row=row_idx, column=col_idx, value=val)
            c.font = bold_font if col_idx in (1, 2) else body_font
            c.border = border
            c.alignment = Alignment(horizontal="center" if col_idx in (1, 2) else "left", vertical="top", wrap_text=True)
            if col_idx == 2:
                sev = val.lower()
                c.fill = crit_fill if sev == "critical" else high_fill if sev == "high" else med_fill if sev == "medium" else low_fill
        ws_fnd.row_dimensions[row_idx].height = 48

    fnd_widths = [12, 12, 18, 22, 22, 42, 42, 42]
    for i, w in enumerate(fnd_widths, 1):
        ws_fnd.column_dimensions[get_column_letter(i)].width = w

    # =================================================================
    # Sheet 5: All Test Cases (380+ rows)
    # =================================================================
    ws_tc = wb.create_sheet("All Test Cases")
    tc_headers = [
        "Test ID", "Phase", "Category", "Endpoint", "Method", "Concurrency",
        "Request Summary", "Expected Status", "Actual Status", "Latency (ms)",
        "Result", "Resp Size (B)", "Assertion / Finding Notes"
    ]
    for col_idx, h in enumerate(tc_headers, 1):
        c = ws_tc.cell(row=1, column=col_idx, value=h)
        c.font = white_bold
        c.fill = header_fill
        c.alignment = Alignment(horizontal="center", vertical="center", wrap_text=True)
        c.border = border
    ws_tc.row_dimensions[1].height = 26
    ws_tc.freeze_panes = "A2"
    ws_tc.auto_filter.ref = f"A1:M{last_tc_row}"

    for row_idx, r in enumerate(runner.results, start=2):
        vals = [
            r["test_id"], r["phase"], r["category"], r["endpoint"], r["method"],
            r["concurrency"], r["req_summary"], r["expected_status"],
            r["actual_status"], r["latency_ms"], r["result"], r["resp_size"], r["notes"]
        ]
        is_pass = r["result"] == "PASS"
        for col_idx, val in enumerate(vals, 1):
            c = ws_tc.cell(row=row_idx, column=col_idx, value=val)
            c.border = border
            c.alignment = Alignment(
                horizontal="left" if col_idx in (4, 7, 13) else "center",
                vertical="center",
                wrap_text=(col_idx in (7, 13))
            )
            if col_idx == 11:
                c.fill = pass_fill if is_pass else fail_fill
                c.font = pass_font if is_pass else fail_font
            else:
                c.font = body_font
                if row_idx % 2 == 1:
                    c.fill = zebra_fill
            if col_idx == 10:
                c.number_format = "0.00"

    tc_widths = [11, 20, 20, 26, 9, 12, 42, 15, 13, 13, 10, 13, 48]
    for i, w in enumerate(tc_widths, 1):
        ws_tc.column_dimensions[get_column_letter(i)].width = w

    wb.save(output_path)


# ---------------------------------------------------------------------
# Main Entrypoint
# ---------------------------------------------------------------------

def main():
    port = find_free_port()
    base_url = f"http://127.0.0.1:{port}"

    with backend.app.app_context():
        backend.db.create_all()

    srv = ServerThread(backend.app, port)
    srv.start()
    time.sleep(0.5)

    runner = TestRunner(base_url)
    suite_start = time.perf_counter()

    try:
        print(f"[1/5] Running Baseline Functional & Security tests against {base_url}...")
        test_email = run_baseline_functional_and_security(runner)

        print("[2/5] Running Sequential Latency Baseline (70 requests)...")
        run_sequential_baseline(runner, test_email)

        print("[3/5] Running Load Wave A (10 concurrent threads, 60 requests)...")
        run_concurrent_load_wave(runner, "Load-Wave-10T", concurrency=10, total_requests=60, test_email=test_email, heavy_writes=False)

        print("[4/5] Running Load Wave B (25 concurrent threads, 90 requests + race probe)...")
        run_concurrent_load_wave(runner, "Load-Wave-25T", concurrency=25, total_requests=90, test_email=test_email, heavy_writes=False)
        run_race_condition_probe(runner)

        print("[5/5] Running Load Wave C (40 concurrent threads, 80 heavy-write requests)...")
        run_concurrent_load_wave(runner, "Load-Wave-40T", concurrency=40, total_requests=80, test_email=test_email, heavy_writes=True)

        # Add performance observations from measured waves
        for w in runner.wave_stats:
            if w["failed"] > 0:
                runner.add_finding(
                    f"F-{len(runner.findings) + 1:02d}",
                    "High" if w["error_rate"] >= 5 else "Medium",
                    "Concurrency / Load",
                    "Write Endpoints",
                    w["wave"],
                    f"{w['wave']} ({w['concurrency']} threads) experienced {w['failed']}/{w['total']} failures ({w['error_rate']}% error rate). {w['notes']}",
                    "SQLite default journal mode without WAL/busy_timeout causes lock contention under concurrent writes.",
                    "Enable SQLite WAL mode (`PRAGMA journal_mode=WAL`) + `timeout=30` or migrate to PostgreSQL/MySQL with Gunicorn/Waitress."
                )
            elif w["p95_ms"] >= 500 or w["avg_ms"] >= 250:
                runner.add_finding(
                    f"F-{len(runner.findings) + 1:02d}",
                    "Medium",
                    "Performance / Latency",
                    "Write Endpoints",
                    w["wave"],
                    f"{w['wave']} ({w['concurrency']} threads) degraded sharply: Avg={w['avg_ms']}ms, P95={w['p95_ms']}ms, Max={w['max_ms']}ms, Throughput={w['rps']} req/s.",
                    "Concurrent writes serialize on SQLite database locks and Werkzeug single-process dev server + scrypt hashing CPU cost.",
                    "Enable SQLite WAL mode (`PRAGMA journal_mode=WAL`), serve via Waitress/Gunicorn, and consider connection pooling/PostgreSQL for multi-user scale."
                )

    finally:
        srv.shutdown()
        total_duration = time.perf_counter() - suite_start
        # Clean up isolated temporary DB directory
        try:
            shutil.rmtree(TEMP_DIR, ignore_errors=True)
        except Exception:
            pass

    output_xlsx = os.path.join(PROJECT_ROOT, "backend_test_report.xlsx")
    generate_excel_report(runner, output_xlsx, total_duration)

    total = len(runner.results)
    passed = sum(1 for r in runner.results if r["result"] == "PASS")
    failed = total - passed
    print("\n" + "=" * 60)
    print(f"TEST SUITE COMPLETE: {total} Test Cases | PASS={passed} | FAIL={failed}")
    print(f"Duration: {round(total_duration, 2)}s | Findings logged: {len(runner.findings)}")
    print(f"Excel Report saved to: {output_xlsx}")
    print("=" * 60)


if __name__ == "__main__":
    main()
