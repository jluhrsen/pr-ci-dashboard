"""payload-retest.sh --json must always print parseable JSON on stdout.

pr-payload-tests prunes old runs, so every run link on a PR more than a few
days old returns 404. The script used to echo prose ("No payload jobs found in
any run") even under --json, and get_payload_jobs then failed json.loads, which
the dashboard rendered as "Failed to fetch Payload jobs" on healthy PRs.

These tests drive the real script with stub `gh` and `curl` on PATH, so they
need no network and no GitHub credentials.
"""
import json
import os
import shutil
import subprocess

import pytest

from pr_ci_dashboard.utils.script_fetcher import get_script_path

SCRIPT = get_script_path('payload-retest.sh')

RUN_BASE = "https://pr-payload-tests.ci.openshift.org/runs/ci"

# The job parsing uses gawk's 3-argument match(); mawk silently matches nothing.
# The empty-result branches are flavour-independent, so only the tests that
# assert on parsed jobs are skipped.
_HAS_GAWK = subprocess.run(
    ["awk", 'BEGIN { if (match("ab", /(a)/, m)) print m[1] }'],
    capture_output=True, text=True,
).stdout.strip() == "a"

needs_gawk = pytest.mark.skipif(not _HAS_GAWK, reason="requires gawk (3-arg match)")
needs_jq = pytest.mark.skipif(shutil.which("jq") is None, reason="requires jq")

GH_STUB = """#!/bin/bash
cat "$STUB_DIR/comments.json"
"""

# Mimics the two curl shapes the script uses: a page fetch with -o/-w that must
# print the HTTP code, and a plain finished.json body fetch.
CURL_STUB = """#!/bin/bash
out=""
url=""
expect_out=false
for arg in "$@"; do
  if [ "$expect_out" = true ]; then
    out="$arg"
    expect_out=false
    continue
  fi
  case "$arg" in
    -o) expect_out=true ;;
    http*) url="$arg" ;;
  esac
done

case "$url" in
  *finished.json) exit 0 ;;
esac

id="${url##*/}"
code=$(cat "$STUB_DIR/$id.code" 2>/dev/null || echo 404)
body="$STUB_DIR/$id.html"

if [ -n "$out" ]; then
  if [ -f "$body" ]; then
    cat "$body" > "$out"
  else
    echo "<html><body>404 page not found</body></html>" > "$out"
  fi
  printf '%s' "$code"
else
  [ -f "$body" ] && cat "$body"
fi
exit 0
"""


def _page(entries, created="2026-12-10 10:00:00 +0000 UTC"):
    """Build a run page in the shape payload-retest.sh parses: a status span,
    a blank line, then the job's Prow link."""
    lines = [f"<p>Created: {created}</p>"]
    for css, name, run_id in entries:
        lines += [
            f'<span class="{css}">{name}</span>:',
            "",
            f'<a href="https://prow.ci.openshift.org/view/gs/test-platform-results/logs/{name}/{run_id}">x</a>',
        ]
    return "\n".join(lines) + "\n"


@pytest.fixture
def payload_run(tmp_path):
    """Stub gh/curl on PATH and let a test declare each run page's fate."""
    stub_dir = tmp_path / "stub"
    bin_dir = tmp_path / "bin"
    stub_dir.mkdir()
    bin_dir.mkdir()

    for name, body in (("gh", GH_STUB), ("curl", CURL_STUB)):
        path = bin_dir / name
        path.write_text(body)
        path.chmod(0o755)

    runs = {}

    def declare(run_id, code, html=None):
        runs[run_id] = None
        (stub_dir / f"{run_id}.code").write_text(str(code))
        if html is not None:
            (stub_dir / f"{run_id}.html").write_text(html)

    def run():
        comment = " ".join(f"{RUN_BASE}/{run_id}" for run_id in runs)
        (stub_dir / "comments.json").write_text(
            json.dumps({"comments": [{"body": comment}]})
        )
        env = {
            **os.environ,
            "STUB_DIR": str(stub_dir),
            "PATH": f"{bin_dir}{os.pathsep}{os.environ['PATH']}",
        }
        return subprocess.run(
            ["bash", SCRIPT, "--json", "openshift/ovn-kubernetes", "3711"],
            capture_output=True, text=True, timeout=60, env=env,
        )

    declare.run = run
    return declare


@needs_jq
def test_pruned_runs_emit_valid_json_with_a_note(payload_run):
    """Every run page pruned upstream: a benign note, not a parse failure."""
    payload_run("run-a", 404)
    payload_run("run-b", 404)
    result = payload_run.run()

    assert result.returncode == 0, result.stderr
    data = json.loads(result.stdout)  # the regression: stdout was prose
    assert data["failed"] == []
    assert data["running"] == []
    assert "error" not in data
    assert "2 payload run(s) are no longer available" in data["note"]


@needs_jq
def test_reachable_run_without_jobs_is_reported_as_an_error(payload_run):
    """A page that loads but yields no jobs means the HTML likely changed;
    that must stay visible as an error rather than look like a healthy PR."""
    payload_run("run-a", 200, "<p>Created: 2026-12-10 10:00:00 +0000 UTC</p>\n")
    result = payload_run.run()

    assert result.returncode == 0, result.stderr
    data = json.loads(result.stdout)
    assert "error" in data
    assert "note" not in data
    assert data["failed"] == []


@needs_jq
@needs_gawk
def test_pruned_run_does_not_hide_jobs_from_a_live_run(payload_run):
    """Status and HTML are tracked per run index; a 404 alongside a live run
    must not shift or discard the live run's jobs."""
    payload_run("run-a", 404)
    payload_run("run-b", 200, _page([
        ("text-danger", "periodic-ci-openshift-release-master-nightly-4.20-e2e-aws", "111"),
    ]))
    result = payload_run.run()

    assert result.returncode == 0, result.stderr
    data = json.loads(result.stdout)
    assert [job["name"] for job in data["failed"]] == [
        "periodic-ci-openshift-release-master-nightly-4.20-e2e-aws"
    ]
    assert "note" not in data
    assert "error" not in data


@needs_jq
@needs_gawk
def test_pending_jobs_marked_text_warning_count_as_running(payload_run):
    """pr-payload-tests marks triggered-but-unfinished jobs with text-warning;
    those were being dropped silently."""
    payload_run("run-a", 200, _page([
        ("text-warning", "periodic-ci-openshift-release-master-nightly-4.20-e2e-gcp", "222"),
    ]))
    result = payload_run.run()

    assert result.returncode == 0, result.stderr
    data = json.loads(result.stdout)
    assert [job["name"] for job in data["running"]] == [
        "periodic-ci-openshift-release-master-nightly-4.20-e2e-gcp"
    ]
    assert data["failed"] == []
