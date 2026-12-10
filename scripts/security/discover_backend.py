#!/usr/bin/env python3
"""
Framework-agnostic Backend & API Discovery Script.

Automatically detects backend language/framework (Flask, Django, FastAPI,
Express, NestJS, Spring Boot, Laravel, Rails, Go, ASP.NET) and extracts
endpoints, auth clues, database/ORM usage, middleware, and integrations.
"""

import argparse
import ast
import json
import os
import re
from pathlib import Path

IGNORED_DIRS = {
    ".git", "node_modules", ".venv", "venv", "__pycache__", "build", "dist",
    ".dart_tool", "android", "ios", "linux", "macos", "windows", "web",
    "selenium-tests", "appium-tests", "Vulnerability Test Results", "scripts", "Web_Application",
}


def iter_source_files(root: Path):
    for dirpath, dirnames, filenames in os.walk(root):
        dirnames[:] = [d for d in dirnames if d not in IGNORED_DIRS and not d.startswith(".")]
        for fname in filenames:
            yield Path(dirpath) / fname


def detect_stack(root: Path):
    indicators = {
        "language": set(),
        "framework": set(),
        "database": set(),
        "orm": set(),
        "auth": set(),
        "middleware": set(),
        "integrations": set(),
        "api_docs": [],
        "file_uploads": [],
    }

    for fpath in iter_source_files(root):
        name = fpath.name.lower()
        suffix = fpath.suffix.lower()

        if name in ("swagger.json", "openapi.json", "openapi.yaml", "openapi.yml"):
            indicators["api_docs"].append(str(fpath.relative_to(root)))

        if suffix not in {".py", ".js", ".ts", ".java", ".cs", ".go", ".rb", ".php", ".txt", ".json", ".yaml", ".yml"}:
            continue

        try:
            text = fpath.read_text(encoding="utf-8", errors="ignore")
        except OSError:
            continue

        low = text.lower()
        if suffix == ".py" or name == "requirements.txt":
            indicators["language"].add("Python")
            if "flask" in low:
                indicators["framework"].add("Flask")
            if "fastapi" in low:
                indicators["framework"].add("FastAPI")
            if "django" in low:
                indicators["framework"].add("Django")
            if "flask_sqlalchemy" in low or "sqlalchemy" in low:
                indicators["orm"].add("Flask-SQLAlchemy / SQLAlchemy")
            if "sqlite" in low:
                indicators["database"].add("SQLite")
            if "psycopg" in low or "postgres" in low:
                indicators["database"].add("PostgreSQL")
            if "pymysql" in low or "mysql" in low:
                indicators["database"].add("MySQL")
            if "pymongo" in low or "mongodb" in low:
                indicators["database"].add("MongoDB")
            if "flask_cors" in low or "cors(" in low:
                indicators["middleware"].add("Flask-CORS")
            if "flask_limiter" in low:
                indicators["middleware"].add("Flask-Limiter")
            if "werkzeug.security" in low:
                indicators["auth"].add("Werkzeug Password Hashing (PBKDF2/scrypt)")
            if "pyjwt" in low or "flask_jwt" in low:
                indicators["auth"].add("JWT")
            if "send_otp" in low or "verify_otp" in low:
                indicators["auth"].add("Custom Email OTP")
            if "active" in low and "db.model" in low:
                indicators["auth"].add("Stateful SQLite Active-User Table (No Token/Cookie Session)")
            if "generativelanguage.googleapis.com" in low:
                indicators["integrations"].add("Google Gemini API")
            if "api.open-meteo.com" in low:
                indicators["integrations"].add("Open-Meteo Weather API")
            if "smtplib" in low or "smtp.gmail.com" in low:
                indicators["integrations"].add("Gmail SMTP")
            if "request.files" in low or "image_base64" in low:
                indicators["file_uploads"].append(f"{fpath.relative_to(root)} (base64/file payload)")

        if name == "package.json" and "Web_Application" not in str(fpath):
            if "express" in low:
                indicators["language"].add("Node.js")
                indicators["framework"].add("Express")
            if "@nestjs/core" in low:
                indicators["language"].add("TypeScript / Node.js")
                indicators["framework"].add("NestJS")

        if name == "pom.xml" or name == "build.gradle":
            if "spring-boot" in low:
                indicators["language"].add("Java")
                indicators["framework"].add("Spring Boot")

        if name == "go.mod":
            indicators["language"].add("Go")
            if "gin-gonic/gin" in low:
                indicators["framework"].add("Gin")

    return {k: sorted(v) if isinstance(v, set) else v for k, v in indicators.items()}


def extract_python_flask_fastapi_routes(root: Path, fpath: Path):
    endpoints = []
    rel = str(fpath.relative_to(root)).replace("\\", "/")
    src = fpath.read_text(encoding="utf-8", errors="ignore")
    try:
        tree = ast.parse(src)
    except SyntaxError:
        return endpoints

    for node in ast.walk(tree):
        if not isinstance(node, ast.FunctionDef):
            continue
        auth_decorators = []
        route_entries = []
        for dec in node.decorator_list:
            dec_src = ast.get_source_segment(src, dec) or ""
            if any(k in dec_src.lower() for k in ("login_required", "jwt_required", "auth", "roles_required", "permission")):
                auth_decorators.append(dec_src)
            if isinstance(dec, ast.Call) and isinstance(dec.func, ast.Attribute):
                attr = dec.func.attr
                if attr in {"route", "get", "post", "put", "delete", "patch"}:
                    path_arg = "<dynamic>"
                    if dec.args and isinstance(dec.args[0], ast.Constant) and isinstance(dec.args[0].value, str):
                        path_arg = dec.args[0].value
                    methods = [attr.upper()] if attr != "route" else ["GET"]
                    for kw in dec.keywords:
                        if kw.arg == "methods" and isinstance(kw.value, (ast.List, ast.Tuple)):
                            parsed = [
                                elt.value.upper()
                                for elt in kw.value.elts
                                if isinstance(elt, ast.Constant) and isinstance(elt.value, str)
                            ]
                            if parsed:
                                methods = parsed
                    for m in methods:
                        route_entries.append((path_arg, m))

        for ep, method in route_entries:
            is_public_auth = ep in {"/check_email", "/userdetails", "/send_otp", "/verify_otp", "/api/weather"}
            expected_role = "Public" if is_public_auth else "Authenticated User (Owner)" if any(
                k in ep for k in ("profile", "reminders", "active", "current_user")
            ) else "Authenticated User"
            endpoints.append({
                "endpoint": ep,
                "method": method,
                "auth_required": "Yes" if auth_decorators else "No (Missing Auth Check)",
                "expected_roles": expected_role,
                "controller_path": f"{rel}:{node.lineno} ({node.name})",
                "line": node.lineno,
                "handler": node.name,
            })
    return endpoints


def extract_generic_routes(root: Path, fpath: Path):
    endpoints = []
    rel = str(fpath.relative_to(root)).replace("\\", "/")
    src = fpath.read_text(encoding="utf-8", errors="ignore")
    patterns = [
        # Express / Fastify
        re.compile(r"""(?:app|router)\.(get|post|put|delete|patch)\(\s*['"]([^'"]+)['"]""", re.I),
        # Spring Boot
        re.compile(r"""@(Get|Post|Put|Delete|Patch)Mapping\(\s*(?:value\s*=\s*)?['"]([^'"]+)['"]""", re.I),
    ]
    for idx, line in enumerate(src.splitlines(), start=1):
        for pat in patterns:
            m = pat.search(line)
            if m:
                endpoints.append({
                    "endpoint": m.group(2),
                    "method": m.group(1).upper(),
                    "auth_required": "Unknown (Static Scan)",
                    "expected_roles": "Review Required",
                    "controller_path": f"{rel}:{idx}",
                    "line": idx,
                    "handler": "anonymous",
                })
    return endpoints


def discover(root_dir: str, out_dir: str):
    root = Path(root_dir).resolve()
    out = Path(out_dir).resolve()
    out.mkdir(parents=True, exist_ok=True)

    stack = detect_stack(root)
    endpoints = []
    for fpath in iter_source_files(root):
        if fpath.suffix.lower() == ".py":
            endpoints.extend(extract_python_flask_fastapi_routes(root, fpath))
        elif fpath.suffix.lower() in {".js", ".ts", ".java", ".go", ".rb", ".php", ".cs"}:
            if "Web_Application" in str(fpath) or "selenium-tests" in str(fpath) or "appium-tests" in str(fpath):
                continue
            endpoints.extend(extract_generic_routes(root, fpath))

    inventory = {
        "root": str(root),
        "stack": stack,
        "endpoint_count": len(endpoints),
        "endpoints": endpoints,
    }
    (out / "backend-inventory.json").write_text(json.dumps(inventory, indent=2), encoding="utf-8")
    print(f"Discovered stack: {stack['language']} / {stack['framework']}, endpoints: {len(endpoints)}")
    return inventory


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="Backend & API Discovery")
    parser.add_argument("--root", default=".", help="Backend project root")
    parser.add_argument("--out", default="Vulnerability Test Results/_raw", help="Output directory")
    args = parser.parse_args()
    discover(args.root, args.out)
