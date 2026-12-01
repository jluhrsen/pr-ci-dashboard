# api/analysis.py
import json
import re
from flask import Blueprint, request, jsonify, current_app, Response
from ..utils.db import store_analysis, get_permafail_status, get_pr_permafail_status, set_override, delete_cached_analyses, normalize_permafail_result, record_audit
from ..utils.session_store import current_actor, session_id
from ..utils import validation
from ..utils import rate_limit
from ..utils.chai import ChaiAuthError, ChaiError, stream_analysis
from .chai_settings import chai_enabled, user_client

# Bound user-initiated Chai analysis requests.
ANALYZE_RATE = (4, 60)


def _analyze_rate_limited():
    return not rate_limit.allow(f'analyze:{session_id()}', *ANALYZE_RATE)


def _validate_analyze_request(data):
    """Validate an analyze request body. These values are embedded in the
    Chai analysis prompt and determine which artifacts get fetched, so
    they are strictly checked.

    Returns:
        (pr_number, None) on success, (None, (response, status)) on failure
    """
    if not isinstance(data, dict) or not data:
        return None, (jsonify({"error": "Invalid JSON"}), 400)

    for field in ["pr", "repo", "job_name", "job_urls"]:
        if field not in data:
            return None, (jsonify({"error": f"Missing field: {field}"}), 400)

    # Allow 2-10 URLs for permafail detection patterns:
    # - 3/3 (100% match in last 3)
    # - 4/5 (80% match in last 5)
    # - 7/10 (70% match in last 10)
    if not isinstance(data["job_urls"], list) or not (2 <= len(data["job_urls"]) <= 10):
        return None, (jsonify({"error": "2 to 10 job URLs required"}), 400)
    if not validation.valid_job_urls(data["job_urls"]):
        return None, (jsonify({"error": f"Job URLs must start with {validation.JOB_URL_PREFIX}"}), 400)

    if not validation.valid_repo_full(data["repo"]):
        return None, (jsonify({"error": "Invalid repo"}), 400)
    if not validation.valid_job_name(data["job_name"]):
        return None, (jsonify({"error": "Invalid job name"}), 400)

    # PR format: "owner/repo#123"
    pr_parts = data["pr"].split("#") if isinstance(data["pr"], str) else []
    if len(pr_parts) != 2 or pr_parts[0].lower() != data["repo"].lower():
        return None, (jsonify({"error": "Invalid PR format"}), 400)
    try:
        pr_number = int(pr_parts[1])
    except ValueError:
        return None, (jsonify({"error": "Invalid PR number: must be an integer"}), 400)
    if not validation.valid_pr_number(pr_number):
        return None, (jsonify({"error": "Invalid PR number"}), 400)

    if len(set(data["job_urls"])) != len(data["job_urls"]):
        return None, (jsonify({"error": "Job URLs must be distinct"}), 400)
    if "automatic" in data and type(data["automatic"]) is not bool:
        return None, (jsonify({"error": "automatic must be a bool"}), 400)
    if "head_sha" in data and (not isinstance(data["head_sha"], str)
                               or not re.fullmatch(r"[0-9a-f]{40}", data["head_sha"])):
        return None, (jsonify({"error": "Invalid head SHA"}), 400)

    if data.get("automatic"):
        return None, (jsonify(error="Automatic Chai analysis runs on the server"), 409)

    return pr_number, None

def cache_chai_analysis(data, pr_number, result, db_path):
    for url, signature in zip(data["job_urls"], result["signatures"], strict=True):
        store_analysis(url, pr_number, data["repo"], data["job_name"], signature, result, db_path=db_path)


def _chai_response(data, pr_number, *, streaming):
    db_path = current_app.config.get("DB_PATH")
    actor = current_actor()
    data = {**data, "pr": f"{data['repo']}#{pr_number}"}
    target = f"{data['pr']} {data['job_name']}"
    try:
        client = user_client(db_path)
    except ChaiAuthError as exc:
        record_audit(actor, "analyze", target, f"error: {exc}", db_path=db_path)
        return jsonify(error=str(exc), reason=str(exc)), 409
    except ChaiError as exc:
        return jsonify(error=str(exc), reason=str(exc)), 503

    def events():
        try:
            for event in stream_analysis(client, data):
                if event["type"] == "result":
                    result = event["data"]
                    cache_chai_analysis(data, pr_number, result, db_path)
                    record_audit(actor, 'analyze', target, f"permafail={result['permafail']}", db_path=db_path)
                yield event
        except ChaiAuthError as exc:
            record_audit(actor, 'analyze', target, f"error: {exc}", db_path=db_path)
            yield {"type": "result", "data": {"error": str(exc), "reason": str(exc), "reconnect": True}}
        except (ChaiError, RuntimeError) as exc:
            if not isinstance(exc, ChaiError):
                exc = ChaiError("Could not save the Chai result")
            record_audit(actor, 'analyze', target, f"error: {exc}", db_path=db_path)
            yield {"type": "result", "data": {"error": str(exc), "reason": str(exc)}}

    if streaming:
        return Response(
            (f"data: {json.dumps(event)}\n\n" for event in events()),
            mimetype="text/event-stream", headers={"Cache-Control": "no-store", "X-Accel-Buffering": "no"},
        )

    for event in events():
        if event["type"] == "result":
            result = event["data"]
            if "error" in result:
                return jsonify(result), 409 if result.get("reconnect") else 502
            return jsonify(permafail=result["permafail"], reason=result["reason"], test_names=result["common_tests"])
    return jsonify(error="Chai analysis returned no result"), 502


analysis_bp = Blueprint('analysis', __name__)

def _request_chai_analysis(*, streaming):
    data = request.get_json(silent=True)
    pr_number, error = _validate_analyze_request(data)
    if error:
        return error
    if not chai_enabled():
        return jsonify(error="Chai analysis is not configured"), 503
    if _analyze_rate_limited():
        return jsonify(error="Rate limit exceeded; try again shortly"), 429
    return _chai_response(data, pr_number, streaming=streaming)


@analysis_bp.route('/api/jobs/analyze', methods=['POST'])
def analyze_job():
    """Run a manual Chai analysis and return the final result."""
    return _request_chai_analysis(streaming=False)


@analysis_bp.route('/api/jobs/analyze-stream', methods=['POST'])
def analyze_job_stream():
    """Stream progress for a manual Chai analysis."""
    return _request_chai_analysis(streaming=True)


@analysis_bp.route('/api/jobs/override', methods=['POST'])
def override_permafail():
    """
    Clear permafail flag for a job

    Request: {"job_url": "https://..."}
    Response: {"success": bool}
    """
    try:
        data = request.get_json(force=True, silent=False)
    except Exception:
        return jsonify({"error": "Invalid JSON"}), 400

    if not data or 'job_url' not in data:
        return jsonify({"error": "Missing job_url"}), 400

    try:
        db_path = current_app.config.get('DB_PATH')
        set_override(data['job_url'], db_path=db_path)
        record_audit(current_actor(), 'override', data['job_url'], 'success',
                     db_path=db_path)

        return jsonify({"success": True})

    except Exception as e:
        return jsonify({"error": f"Internal server error: {str(e)}"}), 500


@analysis_bp.route('/api/jobs/delete-cache', methods=['POST'])
def delete_cache():
    """
    Delete cached analysis for job URLs and optionally re-analyze

    Request: {
        "job_urls": ["url1", "url2", ...],
        "reanalyze": bool (optional, default false)
    }
    Response: {"success": bool, "deleted_count": int}
    """
    try:
        data = request.get_json(force=True, silent=False)
    except Exception:
        return jsonify({"error": "Invalid JSON"}), 400

    if not data or 'job_urls' not in data:
        return jsonify({"error": "Missing job_urls"}), 400

    try:
        db_path = current_app.config.get('DB_PATH')
        deleted_count = delete_cached_analyses(data['job_urls'], db_path=db_path)
        record_audit(current_actor(), 'delete-cache',
                     f"{len(data['job_urls'])} URL(s)", f"deleted={deleted_count}",
                     db_path=db_path)

        return jsonify({
            "success": True,
            "deleted_count": deleted_count
        })

    except Exception as e:
        return jsonify({"error": f"Internal server error: {str(e)}"}), 500


@analysis_bp.route('/api/jobs/status', methods=['GET'])
def get_job_status():
    """
    Get permafail status for multiple jobs

    Query: ?job_urls=["url1", "url2", ...]
    Response: {
        "url1": {"permafail": bool, "reason": str, "override": bool},
        ...
    }
    """
    job_urls_param = request.args.get('job_urls')
    if not job_urls_param:
        return jsonify({"error": "Missing job_urls parameter"}), 400

    try:
        job_urls = json.loads(job_urls_param)
    except json.JSONDecodeError:
        return jsonify({"error": "Invalid JSON in job_urls"}), 400

    try:
        db_path = current_app.config.get('DB_PATH')
        print(f"[DEBUG] Cache check for {len(job_urls)} URLs")
        print(f"[DEBUG] Using DB path: {db_path}")
        status = get_permafail_status(job_urls, db_path=db_path)
        print(f"[DEBUG] Found {len(status)} cached results out of {len(job_urls)} requested")

        # Log which URLs are missing from cache
        missing_urls = [url for url in job_urls if url not in status]
        if missing_urls:
            print(f"[DEBUG] URLs not in cache:")
            for url in missing_urls:
                print(f"[DEBUG]   {url[:100]}...")

        return jsonify(status)

    except Exception as e:
        print(f"[DEBUG] Cache check failed: {str(e)}")
        return jsonify({"error": f"Internal server error: {str(e)}"}), 500


@analysis_bp.route('/api/pr/<owner>/<repo>/<int:number>/permafails', methods=['GET'])
def get_pr_permafails(owner, repo, number):
    """
    Get all permafail jobs for a PR

    Response: {
        "job_name1": {"permafail": true, "reason": str, "override": false, "job_urls": [...]},
        "job_name2": {...},
        ...
    }
    """
    try:
        db_path = current_app.config.get('DB_PATH')
        repo_full = f"{owner}/{repo}"

        print(f"[DEBUG] Fetching permafails for {repo_full}#{number}")
        jobs = get_pr_permafail_status(repo_full, number, db_path=db_path)
        print(f"[DEBUG] Found {len(jobs)} permafail job(s)")

        return jsonify(jobs)

    except Exception as e:
        print(f"[DEBUG] Get PR permafails failed: {str(e)}")
        return jsonify({"error": f"Internal server error: {str(e)}"}), 500
