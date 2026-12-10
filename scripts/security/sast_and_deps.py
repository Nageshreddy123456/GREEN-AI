#!/usr/bin/env python3
"""
Static Application Security Testing (SAST) & Dependency Audit Helper.

Runs:
1. Python AST & multi-language static security checks across backend source files.
2. External scanners (bandit, semgrep, pip-audit, trivy, gitleaks) when installed.
3. Normalizes findings and dependency CVEs into JSON for report & Excel generation.
"""

import argparse
import ast
import json
import os
import re
import shutil
import subprocess
import sys
from pathlib import Path


def resolve_tool(name: str):
    found = shutil.which(name)
    if found:
        return found
    venv_dir = Path(sys.executable).parent
    for suffix in ("", ".exe"):
        candidate = venv_dir / f"{name}{suffix}"
        if candidate.exists():
            return str(candidate)
    return None

IGNORED_DIRS = {
    ".git", "node_modules", ".venv", "venv", "__pycache__", "build", "dist",
    ".dart_tool", "android", "ios", "linux", "macos", "windows", "web",
    "selenium-tests", "appium-tests", "Vulnerability Test Results", "Web_Application",
    "scripts",
}


def run_cmd(cmd, cwd):
    try:
        proc = subprocess.run(cmd, cwd=cwd, capture_output=True, text=True, timeout=180)
        return proc.returncode, proc.stdout, proc.stderr
    except Exception as exc:
        return -1, "", str(exc)


def parse_requirements(req_path: Path):
    deps = []
    if not req_path.exists():
        return deps
    for line in req_path.read_text(encoding="utf-8", errors="ignore").splitlines():
        line = line.strip()
        if not line or line.startswith("#"):
            continue
        m = re.match(r"^([A-Za-z0-9_.-]+)==([A-Za-z0-9_.-]+)", line)
        if m:
            deps.append({"name": m.group(1), "version": m.group(2), "source": str(req_path.name)})
        else:
            deps.append({"name": line, "version": "unpinned", "source": str(req_path.name)})
    return deps


def run_pip_audit(req_path: Path):
    exe = resolve_tool("pip-audit")
    if not req_path.exists() or not exe:
        return None
    code, out, err = run_cmd([exe, "-r", str(req_path), "--format", "json"], cwd=req_path.parent)
    if out.strip().startswith("{") or out.strip().startswith("["):
        try:
            return json.loads(out)
        except json.JSONDecodeError:
            return {"raw": out, "err": err, "code": code}
    return {"raw": out, "err": err, "code": code}


def run_bandit(root: Path):
    exe = resolve_tool("bandit")
    if not exe:
        return None
    targets = [str(p) for p in root.glob("*.py")]
    if not targets:
        return None
    code, out, err = run_cmd([exe, "-f", "json", *targets], cwd=root)
    if out.strip().startswith("{"):
        try:
            return json.loads(out)
        except json.JSONDecodeError:
            return {"raw": out, "err": err, "code": code}
    return {"raw": out, "err": err, "code": code}


def run_optional_cli_tools(root: Path, out: Path):
    status = {}
    if shutil.which("semgrep"):
        code, stdout, stderr = run_cmd(["semgrep", "--config", "auto", "--json", "--quiet", str(root)], cwd=root)
        (out / "semgrep.json").write_text(stdout or "{}", encoding="utf-8")
        status["semgrep"] = f"executed (exit={code})"
    else:
        status["semgrep"] = "not installed locally (configured in GitHub Actions workflow)"

    if shutil.which("trivy"):
        code, stdout, stderr = run_cmd(["trivy", "fs", "--format", "json", str(root)], cwd=root)
        (out / "trivy.json").write_text(stdout or "{}", encoding="utf-8")
        status["trivy"] = f"executed (exit={code})"
    else:
        status["trivy"] = "not installed locally (configured in GitHub Actions workflow)"

    if shutil.which("gitleaks"):
        code, stdout, stderr = run_cmd(["gitleaks", "detect", "--source", str(root), "--no-git", "--report-format", "json", "--report-path", str(out / "gitleaks.json")], cwd=root)
        status["gitleaks"] = f"executed (exit={code})"
    else:
        status["gitleaks"] = "not installed locally (configured in GitHub Actions workflow)"

    return status


def custom_python_sast(root: Path):
    """AST-based verification of concrete security flaws in Python backend files."""
    checks = []
    for dirpath, dirnames, filenames in os.walk(root):
        dirnames[:] = [d for d in dirnames if d not in IGNORED_DIRS and not d.startswith(".")]
        for fname in filenames:
            if not fname.endswith(".py"):
                continue
            fpath = Path(dirpath) / fname
            rel = str(fpath.relative_to(root)).replace("\\", "/")
            src = fpath.read_text(encoding="utf-8", errors="ignore")
            lines = src.splitlines()
            for idx, line in enumerate(lines, start=1):
                if "debug=True" in line:
                    checks.append({"rule": "FLASK_DEBUG_ENABLED", "file": f"{rel}:{idx}", "snippet": line.strip()})
                if "CORS(app)" in line:
                    checks.append({"rule": "WILDCARD_CORS", "file": f"{rel}:{idx}", "snippet": line.strip()})
                if "SECRET_KEY" in line and "greenai-secret-key" in line:
                    checks.append({"rule": "HARDCODED_SECRET_FALLBACK", "file": f"{rel}:{idx}", "snippet": line.strip()})
                if "random.randint" in line:
                    checks.append({"rule": "WEAK_PRNG_OTP", "file": f"{rel}:{idx}", "snippet": line.strip()})
                if "str(e)" in line and "jsonify" in line:
                    checks.append({"rule": "EXCEPTION_LEAKAGE", "file": f"{rel}:{idx}", "snippet": line.strip()})
                if "print(" in line and "otp" in line.lower():
                    checks.append({"rule": "OTP_DEV_LOGGING", "file": f"{rel}:{idx}", "snippet": line.strip()})
            try:
                tree = ast.parse(src)
                for node in ast.walk(tree):
                    if isinstance(node, ast.FunctionDef):
                        has_route = any("route" in (ast.get_source_segment(src, d) or "") for d in node.decorator_list)
                        has_auth = any(
                            k in (ast.get_source_segment(src, d) or "").lower()
                            for d in node.decorator_list
                            for k in ("login_required", "jwt_required", "auth", "role")
                        )
                        if has_route and not has_auth:
                            checks.append({
                                "rule": "UNAUTHENTICATED_ROUTE_HANDLER",
                                "file": f"{rel}:{node.lineno}",
                                "snippet": f"def {node.name}()",
                            })
            except SyntaxError:
                pass
    return checks


def main():
    parser = argparse.ArgumentParser(description="Run SAST and dependency checks")
    parser.add_argument("--root", default=".", help="Project root")
    parser.add_argument("--out", default="Vulnerability Test Results/_raw", help="Output directory")
    args = parser.parse_args()

    root = Path(args.root).resolve()
    out = Path(args.out).resolve()
    out.mkdir(parents=True, exist_ok=True)

    req_path = root / "requirements.txt"
    deps = parse_requirements(req_path)
    pip_audit_res = run_pip_audit(req_path)
    bandit_res = run_bandit(root)
    cli_status = run_optional_cli_tools(root, out)
    ast_checks = custom_python_sast(root)

    summary = {
        "dependencies_declared": deps,
        "pip_audit": pip_audit_res,
        "bandit": bandit_res,
        "cli_scanners": cli_status,
        "ast_sast_hits": ast_checks,
    }
    (out / "sast-deps.json").write_text(json.dumps(summary, indent=2), encoding="utf-8")
    print(f"SAST AST hits: {len(ast_checks)}, declared deps: {len(deps)}, scanners: {cli_status}")


if __name__ == "__main__":
    main()
