"""Tests for per-user Google sign-in (web flow and endpoints)."""
import base64
import json
import os
import pytest
from unittest.mock import patch, MagicMock
from pr_ci_dashboard.server import app
from pr_ci_dashboard.utils.session_store import GOOGLE_SESSIONS
from pr_ci_dashboard.utils import google_oauth
from pr_ci_dashboard.utils.db import init_db


@pytest.fixture
def client(tmp_path):
    """Test client with temp DB and clean session state."""
    db_path = tmp_path / "test.db"
    init_db(str(db_path))

    app.config['TESTING'] = True
    app.config['CSRF_ENABLED'] = False
    app.config['DB_PATH'] = str(db_path)
    GOOGLE_SESSIONS.clear()

    with app.test_client() as client:
        yield client

    GOOGLE_SESSIONS.clear()


@pytest.fixture
def oauth_env(monkeypatch):
    monkeypatch.setenv('GOOGLE_OAUTH_CLIENT_ID', 'cid.apps.googleusercontent.com')
    monkeypatch.setenv('GOOGLE_OAUTH_CLIENT_SECRET', 'shhh')


def _fake_id_token(email, iss='https://accounts.google.com', aud='cid.apps.googleusercontent.com', exp_offset=3600):
    import time
    claims = {'email': email, 'sub': 'test-subject', 'iss': iss, 'aud': aud, 'exp': time.time() + exp_offset}
    payload = base64.urlsafe_b64encode(json.dumps(claims).encode()).decode().rstrip('=')
    return f'header.{payload}.signature'


# ========== google_oauth module ==========

def test_get_client_config(monkeypatch):
    monkeypatch.delenv('GOOGLE_OAUTH_CLIENT_ID', raising=False)
    monkeypatch.delenv('GOOGLE_OAUTH_CLIENT_SECRET', raising=False)
    assert google_oauth.get_client_config() is None

    monkeypatch.setenv('GOOGLE_OAUTH_CLIENT_ID', 'cid')
    assert google_oauth.get_client_config() is None  # secret still missing

    monkeypatch.setenv('GOOGLE_OAUTH_CLIENT_SECRET', 'sec')
    assert google_oauth.get_client_config() == ('cid', 'sec')


def test_build_auth_url_params():
    url = google_oauth.build_auth_url('cid', 'http://localhost:5000/cb', 'st4te', 'ch4llenge')
    assert url.startswith(google_oauth.AUTH_URL + '?')
    for fragment in ('client_id=cid', 'state=st4te', 'code_challenge=ch4llenge',
                     'code_challenge_method=S256',
                     'prompt=select_account', 'response_type=code'):
        assert fragment in url
    assert 'scope=openid+email' in url
    assert 'cloud-platform' not in url and 'access_type=offline' not in url


def test_make_pkce_pair():
    verifier, challenge = google_oauth.make_pkce_pair()
    import hashlib
    expected = base64.urlsafe_b64encode(
        hashlib.sha256(verifier.encode()).digest()).decode().rstrip('=')
    assert challenge == expected


def test_exchange_code_requires_id_token():
    with patch.object(google_oauth, '_post_form', return_value={'access_token': 'at'}):
        with pytest.raises(RuntimeError):
            google_oauth.exchange_code('cid', 'sec', 'code', 'uri', 'ver')

    with patch.object(google_oauth, '_post_form', return_value={
        'access_token': 'at', 'id_token': 'idt'
    }):
        tokens = google_oauth.exchange_code('cid', 'sec', 'code', 'uri', 'ver')
    assert tokens['id_token'] == 'idt'


def test_email_from_id_token():
    assert google_oauth.email_from_id_token(_fake_id_token('a@redhat.com')) == 'a@redhat.com'
    assert google_oauth.email_from_id_token('garbage') is None


def test_email_from_id_token_claim_checks():
    """Defense-in-depth claim validation: iss, aud (when given), exp."""
    good = _fake_id_token('a@redhat.com')
    assert google_oauth.email_from_id_token(good, client_id='cid.apps.googleusercontent.com') == 'a@redhat.com'

    # Wrong audience rejected when client_id given
    assert google_oauth.email_from_id_token(good, client_id='other-client') is None
    # Wrong issuer rejected
    assert google_oauth.email_from_id_token(_fake_id_token('a@redhat.com', iss='https://evil.example')) is None
    # Expired token rejected
    assert google_oauth.email_from_id_token(_fake_id_token('a@redhat.com', exp_offset=-60)) is None


def test_status_disabled(client, monkeypatch):
    monkeypatch.delenv('GOOGLE_OAUTH_CLIENT_ID', raising=False)
    monkeypatch.delenv('GOOGLE_OAUTH_CLIENT_SECRET', raising=False)
    status = client.get('/api/google/oauth/status').get_json()
    assert status == {"enabled": False, "connected": False, "email": None, "login_required": False}


def test_login_requires_config(client, monkeypatch):
    monkeypatch.delenv('GOOGLE_OAUTH_CLIENT_ID', raising=False)
    monkeypatch.delenv('GOOGLE_OAUTH_CLIENT_SECRET', raising=False)
    assert client.get('/api/google/oauth/login').status_code == 400


def test_login_redirects_to_google(client, oauth_env):
    response = client.get('/api/google/oauth/login')
    assert response.status_code == 302
    assert response.location.startswith(google_oauth.AUTH_URL)
    assert 'code_challenge=' in response.location
    # State stored in the session for callback verification
    with client.session_transaction() as sess:
        assert sess['google_oauth_state']
        assert sess['google_oauth_verifier']


def test_callback_rejects_bad_state(client, oauth_env):
    client.get('/api/google/oauth/login')
    response = client.get('/api/google/oauth/callback?code=abc&state=WRONG')
    assert response.status_code == 400


def test_callback_without_login_rejected(client, oauth_env):
    assert client.get('/api/google/oauth/callback?code=abc&state=x').status_code == 400


def test_callback_success_stores_session(client, oauth_env):
    client.get('/api/google/oauth/login')
    with client.session_transaction() as sess:
        state = sess['google_oauth_state']

    with patch.object(google_oauth, 'exchange_code', return_value={
        'access_token': 'at',
        'id_token': _fake_id_token('jluhrsen@redhat.com')
    }):
        response = client.get(f'/api/google/oauth/callback?code=abc&state={state}')
    assert response.status_code == 302
    assert response.location.endswith('/')

    status = client.get('/api/google/oauth/status').get_json()
    assert status == {"enabled": True, "connected": True, "email": "jluhrsen@redhat.com", "login_required": False}

    # State/verifier are single-use: replaying the callback fails
    assert client.get(f'/api/google/oauth/callback?code=abc&state={state}').status_code == 400

    # Disconnect drops the session
    client.post('/api/google/oauth/disconnect')
    assert client.get('/api/google/oauth/status').get_json()['connected'] is False


def test_callback_denied_redirects(client, oauth_env):
    client.get('/api/google/oauth/login')
    response = client.get('/api/google/oauth/callback?error=access_denied')
    assert response.status_code == 302
    assert 'google_auth=denied' in response.location


def test_auth_url_forces_account_picker():
    """select_account must be in the prompt so Google can't silently reuse
    the browser's default (often personal) session."""
    url = google_oauth.build_auth_url('cid', 'http://localhost:5000/cb', 's', 'c')
    assert 'prompt=select_account' in url


def test_auth_url_hd_param(monkeypatch):
    monkeypatch.setenv('GOOGLE_OAUTH_HOSTED_DOMAIN', 'redhat.com')
    url = google_oauth.build_auth_url('cid', 'http://localhost:5000/cb', 's', 'c')
    assert 'hd=redhat.com' in url

    monkeypatch.delenv('GOOGLE_OAUTH_HOSTED_DOMAIN')
    url = google_oauth.build_auth_url('cid', 'http://localhost:5000/cb', 's', 'c')
    assert 'hd=' not in url


def _fake_id_token_hd(email, hd=None):
    import time
    claims = {'email': email, 'iss': 'https://accounts.google.com',
              'aud': 'cid.apps.googleusercontent.com', 'exp': time.time() + 3600}
    if hd:
        claims['hd'] = hd
    payload = base64.urlsafe_b64encode(json.dumps(claims).encode()).decode().rstrip('=')
    return f'h.{payload}.s'


def test_hosted_domain_enforced(monkeypatch):
    """With a hosted domain configured, only tokens carrying that hd claim
    pass - a personal gmail (no hd claim) is rejected even if allowlisted."""
    monkeypatch.setenv('GOOGLE_OAUTH_HOSTED_DOMAIN', 'redhat.com')
    good = _fake_id_token_hd('a@redhat.com', hd='redhat.com')
    gmail = _fake_id_token_hd('a@gmail.com')          # no hd claim
    other = _fake_id_token_hd('a@evil.com', hd='evil.com')

    assert google_oauth.email_from_id_token(good) == 'a@redhat.com'
    assert google_oauth.email_from_id_token(gmail) is None
    assert google_oauth.email_from_id_token(other) is None


def test_callback_rejects_wrong_domain(client, oauth_env, monkeypatch):
    """A wrong-domain sign-in fails the callback: no session created."""
    monkeypatch.setenv('GOOGLE_OAUTH_HOSTED_DOMAIN', 'redhat.com')
    client.get('/api/google/oauth/login')
    with client.session_transaction() as sess:
        state = sess['google_oauth_state']

    with patch.object(google_oauth, 'exchange_code', return_value={
        'access_token': 'at',
        'id_token': _fake_id_token_hd('a@gmail.com')}):
        response = client.get(f'/api/google/oauth/callback?code=abc&state={state}')

    assert response.status_code == 302
    assert 'google_auth=failed' in response.location
    assert client.get('/api/google/oauth/status').get_json()['connected'] is False


def test_oauth_redirect_uses_the_configured_route(client, oauth_env, monkeypatch):
    from urllib.parse import parse_qs, urlsplit

    redirect_uri = "https://dashboard.apps.example.test/api/google/oauth/callback"
    monkeypatch.setenv("GOOGLE_OAUTH_REDIRECT_URI", redirect_uri)
    login = client.get("/api/google/oauth/login")
    query = parse_qs(urlsplit(login.location).query)
    assert query["redirect_uri"] == [redirect_uri]
    with patch.object(google_oauth, "exchange_code", return_value={
        "id_token": _fake_id_token("user@redhat.com"),
    }) as exchange:
        assert client.get(f"/api/google/oauth/callback?code=abc&state={query['state'][0]}").status_code == 302
    assert exchange.call_args.args[3] == redirect_uri
