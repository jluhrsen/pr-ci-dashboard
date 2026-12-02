"""Test configuration for pytest"""
import sys
from pathlib import Path
import pytest
from unittest.mock import patch

# Add project root to Python path
project_root = Path(__file__).parent.parent
sys.path.insert(0, str(project_root))


@pytest.fixture
def mock_pr_state_open():
    """Mock get_pr_state to OPEN for tests that hit /api/retest past
    validation. Tests that need a different state patch it themselves."""
    from pr_ci_dashboard.utils import rate_limit
    rate_limit.reset()
    with patch('pr_ci_dashboard.server.get_pr_state',
               return_value={"state": "OPEN"}):
        yield
    rate_limit.reset()


@pytest.fixture
def mock_chai_analysis(monkeypatch):
    """Supply a Chai stream without a live endpoint or credential."""
    from contextlib import contextmanager
    from unittest.mock import patch

    monkeypatch.setenv("CHAI_MCP_ENDPOINT", "https://chai.example.test/mcp")
    monkeypatch.setattr("pr_ci_dashboard.api.analysis.user_client", lambda _: object())

    @contextmanager
    def result(payload):
        def stream(_client, data):
            response = {
                "common_tests": [], "signatures": [{} for _ in data["job_urls"]], **payload,
            }
            yield {"type": "result", "data": response}

        with patch("pr_ci_dashboard.api.analysis.stream_analysis", side_effect=stream) as mock:
            yield mock

    return result
