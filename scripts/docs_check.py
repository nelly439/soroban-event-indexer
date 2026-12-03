#!/usr/bin/env python3
"""Check that the documentation matches the code.

Four checks, each one fails the run (exit 1) on any mismatch:

1. **Environment variables**: ``docs/configuration.md`` and ``.env.example``
   list every variable in ``config.ENV_VARS``, with the same defaults, and no
   unknown ones.
2. **Make targets**: every ``make <target>`` written in a Markdown code span or
   code block names a target that exists in the ``Makefile``.
3. **API routes**: every route the FastAPI app serves (apart from its built-in
   ``/docs`` pages) has a ``METHOD /path`` heading in ``docs/api.md``, and every
   documented route exists. Path parameter names are ignored.
4. **Relative links**: every relative Markdown link points at a file or
   directory that exists.

Run from anywhere::

    backend/.venv/bin/python scripts/docs_check.py
"""

from __future__ import annotations

import re
import subprocess
import sys
from collections.abc import Iterable
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "backend"))

from soroban_indexer.config import ENV_VARS  # noqa: E402

UNSET = "*(unset)*"
ROW_RE = re.compile(r"^\|\s*`([A-Z0-9_]+)`\s*\|\s*([^|]+?)\s*\|")
ENV_RE = re.compile(r"^([A-Z0-9_]+)=(.*)$")
MAKE_TARGET_DEF_RE = re.compile(r"^([A-Za-z0-9][A-Za-z0-9_.-]*)\s*:(?!=)", re.MULTILINE)
#: ``make X`` as a command: at line start, after a ``$`` prompt, or after ``;``, ``&`` or ``|``.
MAKE_USE_RE = re.compile(
    r"(?:^|[;&|]|\$)[ \t]*make[ \t]+([A-Za-z0-9][A-Za-z0-9_.-]*)", re.MULTILINE
)
FENCE_RE = re.compile(r"^(```|~~~).*?^\1", re.MULTILINE | re.DOTALL)
INLINE_CODE_RE = re.compile(r"`([^`\n]+)`")
ROUTE_HEADING_RE = re.compile(r"^#+\s*`?(GET|POST|PUT|PATCH|DELETE)\s+(/\S*?)`?\s*$", re.MULTILINE)
LINK_RE = re.compile(r"(?<!\!)\[[^\]]*\]\(([^)\s]+)(?:\s+\"[^\"]*\")?\)|!\[[^\]]*\]\(([^)\s]+)\)")
PARAM_RE = re.compile(r"\{[^}]*\}")
#: Routes FastAPI adds on its own; documented by FastAPI, not by docs/api.md.
BUILTIN_ROUTES = {"/openapi.json", "/docs", "/docs/oauth2-redirect", "/redoc"}


# -- 1. environment variables -------------------------------------------------


def documented_defaults(text: str) -> dict[str, str]:
    """Variable -> default from the markdown table (unset rendered as empty)."""
    out = {}
    for line in text.splitlines():
        m = ROW_RE.match(line)
        if m:
            raw = m.group(2)
            out[m.group(1)] = "" if raw == UNSET else raw.strip("`")
    return out


def example_defaults(text: str) -> dict[str, str]:
    """Variable -> value from the uncommented lines of .env.example."""
    out = {}
    for line in text.splitlines():
        m = ENV_RE.match(line.strip())
        if m:
            out[m.group(1)] = m.group(2)
    return out


def compare(source: str, found: dict[str, str]) -> list[str]:
    """List mismatches between ``found`` and ENV_VARS."""
    errors = []
    for name, default in ENV_VARS.items():
        if name not in found:
            errors.append(f"{source}: {name} is missing")
        elif found[name] != default:
            errors.append(f"{source}: {name} default is {found[name]!r}, code says {default!r}")
    errors += [f"{source}: {name} is not a known variable" for name in found.keys() - ENV_VARS]
    return errors


def check_env_vars(root: Path) -> list[str]:
    """Check 1: env vars in docs/configuration.md and .env.example."""
    errors = compare(
        "docs/configuration.md",
        documented_defaults((root / "docs" / "configuration.md").read_text()),
    )
    return errors + compare(".env.example", example_defaults((root / ".env.example").read_text()))


# -- 2. make targets ---------------------------------------------------------


def makefile_targets(text: str) -> set[str]:
    """Target names defined in a Makefile (``name:`` at line start, not ``:=``)."""
    return set(MAKE_TARGET_DEF_RE.findall(text)) - {".PHONY"}


def code_snippets(markdown: str) -> list[str]:
    """Contents of fenced code blocks and inline code spans."""
    blocks = [m.group(0) for m in FENCE_RE.finditer(markdown)]
    rest = FENCE_RE.sub("", markdown)
    return blocks + INLINE_CODE_RE.findall(rest)


def make_targets_used(markdown: str) -> set[str]:
    """Targets named as ``make <target>`` inside code in a Markdown text."""
    return {t for snippet in code_snippets(markdown) for t in MAKE_USE_RE.findall(snippet)}


def check_make_targets(root: Path, md_files: Iterable[Path]) -> list[str]:
    """Check 2: every ``make X`` in the docs is a real Makefile target."""
    targets = makefile_targets((root / "Makefile").read_text())
    errors = []
    for path in md_files:
        for target in sorted(make_targets_used(path.read_text()) - targets):
            errors.append(
                f"{path.relative_to(root)}: 'make {target}' but the Makefile has no such target"
            )
    return errors


# -- 3. API routes -----------------------------------------------------------


def normalise_route(path: str) -> str:
    """``/events/{event_id}`` -> ``/events/{}`` so parameter names do not matter."""
    return PARAM_RE.sub("{}", path)


def app_routes() -> set[tuple[str, str]]:
    """Return ``(METHOD, path)`` for every route of the real FastAPI app."""
    from sqlalchemy import create_engine

    from soroban_indexer.api import create_app

    app = create_app(engine=create_engine("sqlite://"))
    out = set()
    for route in app.routes:
        path = getattr(route, "path", "")
        if path in BUILTIN_ROUTES:
            continue
        for method in getattr(route, "methods", None) or ():
            if method != "HEAD":
                out.add((method, normalise_route(path)))
    return out


def documented_routes(markdown: str) -> set[tuple[str, str]]:
    """Return ``(METHOD, path)`` from ``### `GET /path``` headings."""
    return {(m, normalise_route(p)) for m, p in ROUTE_HEADING_RE.findall(markdown)}


def check_routes(code: set[tuple[str, str]], docs: set[tuple[str, str]]) -> list[str]:
    """Check 3: code routes and docs/api.md headings match both ways."""
    errors = [f"docs/api.md: {m} {p} is served but not documented" for m, p in sorted(code - docs)]
    errors += [f"docs/api.md: {m} {p} is documented but not served" for m, p in sorted(docs - code)]
    return errors


# -- 4. relative links -------------------------------------------------------


def relative_links(markdown: str) -> list[str]:
    """Relative link targets outside code (no scheme, not a pure ``#anchor``)."""
    text = FENCE_RE.sub("", markdown)
    text = INLINE_CODE_RE.sub("", text)
    out = []
    for m in LINK_RE.finditer(text):
        target = m.group(1) or m.group(2)
        if re.match(r"^[a-z][a-z0-9+.-]*:", target, re.IGNORECASE) or target.startswith("#"):
            continue
        out.append(target)
    return out


def check_links(root: Path, md_files: Iterable[Path]) -> list[str]:
    """Check 4: every relative link resolves to an existing path."""
    errors = []
    for path in md_files:
        for target in relative_links(path.read_text()):
            file_part = target.split("#", 1)[0].split("?", 1)[0]
            if not file_part:
                continue
            base = root if file_part.startswith("/") else path.parent
            if not (base / file_part.lstrip("/")).exists():
                errors.append(f"{path.relative_to(root)}: broken link {target!r}")
    return errors


# -- driver ------------------------------------------------------------------


def markdown_files(root: Path) -> list[Path]:
    """Markdown files tracked by git (falls back to a directory walk)."""
    try:
        out = subprocess.run(
            ["git", "ls-files", "--cached", "--others", "--exclude-standard", "*.md"],
            cwd=root,
            capture_output=True,
            text=True,
            check=True,
        ).stdout
        files = [root / line for line in out.splitlines() if line]
    except (OSError, subprocess.CalledProcessError):
        skip = {"node_modules", ".venv", ".git", "dist"}
        files = [p for p in root.rglob("*.md") if not skip & set(p.parts)]
    return sorted(p for p in files if p.is_file())


def main() -> int:
    """Run every check and print a report."""
    md = markdown_files(ROOT)
    api_md = (ROOT / "docs" / "api.md").read_text()
    code_routes = app_routes()
    results = {
        "environment variables": check_env_vars(ROOT),
        "make targets": check_make_targets(ROOT, md),
        "API routes": check_routes(code_routes, documented_routes(api_md)),
        "relative links": check_links(ROOT, md),
    }
    failed = False
    for name, errors in results.items():
        for err in errors:
            print(f"ERROR [{name}] {err}")
        failed = failed or bool(errors)
    if not failed:
        print(
            f"docs OK: {len(ENV_VARS)} env vars, "
            f"{sum(len(make_targets_used(p.read_text())) for p in md)} make target references, "
            f"{len(code_routes)} API routes, "
            f"{sum(len(relative_links(p.read_text())) for p in md)} relative links "
            f"in {len(md)} Markdown files"
        )
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
