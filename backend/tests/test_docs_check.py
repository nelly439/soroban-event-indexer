"""Tests for scripts/docs_check.py: each check must catch the breakage it exists for."""

from __future__ import annotations

import importlib.util
from pathlib import Path

import pytest

SCRIPT = Path(__file__).resolve().parents[2] / "scripts" / "docs_check.py"
spec = importlib.util.spec_from_file_location("docs_check", SCRIPT)
assert spec and spec.loader
dc = importlib.util.module_from_spec(spec)
spec.loader.exec_module(dc)


def test_real_repository_passes(capsys):
    assert dc.main() == 0
    assert "docs OK" in capsys.readouterr().out


# -- make targets ------------------------------------------------------------


def test_makefile_targets_ignores_variables_and_phony():
    text = "PY := x\n.PHONY: a b\nhelp:  ## h\ne2e: x\nup-demo:\n\techo hi\n"
    assert dc.makefile_targets(text) == {"help", "e2e", "up-demo"}


@pytest.mark.parametrize(
    "markdown, expected",
    [
        ("Run `make up-demo` now.", {"up-demo"}),
        ("```sh\nmake install\ncd x && make e2e\n$ make check\n```", {"install", "e2e", "check"}),
        ("Make sure to make things work.", set()),  # prose, not code
        ("`No rule to make target 'up-demo'`", set()),  # error text, not a command
    ],
)
def test_make_targets_used(markdown, expected):
    assert dc.make_targets_used(markdown) == expected


def test_missing_make_target_is_reported(tmp_path):
    (tmp_path / "Makefile").write_text("up:\n\ttrue\n")
    doc = tmp_path / "README.md"
    doc.write_text("Use `make up` or `make up-demo`.\n")
    errors = dc.check_make_targets(tmp_path, [doc])
    assert errors == ["README.md: 'make up-demo' but the Makefile has no such target"]


# -- API routes --------------------------------------------------------------


def test_documented_routes_normalises_params():
    md = "## Endpoints\n### `GET /health`\n### `GET /events/{id}`\nGET /notaheading\n"
    assert dc.documented_routes(md) == {("GET", "/health"), ("GET", "/events/{}")}


def test_app_routes_match_real_app():
    routes = dc.app_routes()
    assert ("GET", "/events/{}") in routes
    assert not any(path in dc.BUILTIN_ROUTES for _, path in routes)


def test_route_mismatch_reported_both_ways():
    code = {("GET", "/health"), ("GET", "/metrics")}
    docs = {("GET", "/health"), ("GET", "/old")}
    assert dc.check_routes(code, docs) == [
        "docs/api.md: GET /metrics is served but not documented",
        "docs/api.md: GET /old is documented but not served",
    ]


# -- relative links ----------------------------------------------------------


def test_relative_links_skips_urls_anchors_and_code():
    md = (
        "[a](docs/api.md) [b](https://x.org) [c](#top) [d](mailto:x@y.z)\n"
        "![img](img/shot.png) `[e](in-code.md)`\n```\n[f](in-block.md)\n```\n"
    )
    assert dc.relative_links(md) == ["docs/api.md", "img/shot.png"]


def test_broken_link_is_reported(tmp_path):
    (tmp_path / "docs").mkdir()
    (tmp_path / "docs" / "api.md").write_text("x")
    doc = tmp_path / "docs" / "guide.md"
    doc.write_text("[ok](api.md#errors) [root](/docs/api.md) [bad](missing.md)\n")
    assert dc.check_links(tmp_path, [doc]) == ["docs/guide.md: broken link 'missing.md'"]


# -- environment variables -----------------------------------------------------


def test_env_var_mismatches_reported():
    found = dict(dc.ENV_VARS)
    name = next(iter(found))
    del found[name]
    found["NOT_A_VAR"] = "1"
    errors = dc.compare("x.md", found)
    assert f"x.md: {name} is missing" in errors
    assert "x.md: NOT_A_VAR is not a known variable" in errors
