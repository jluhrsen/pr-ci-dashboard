// ========================================
// Global State
// ========================================
let currentPRs = [];
let currentPage = 1;
let totalResults = 0;

// Track retested jobs: Map<"owner/repo/pr/jobName", {startTime, pollInterval}>
const retestedJobs = new Map();
const POLL_INTERVAL = 5000; // 5 seconds
const MAX_POLL_TIME = 5 * 60 * 1000; // 5 minutes

// Failure limit: auto-retest stops once a job reaches this many consecutive
// failures. Configurable per PR; these are the defaults and allowed range.
const DEFAULT_FAILURE_THRESHOLD = 3;
const MIN_FAILURE_THRESHOLD = 1;
const MAX_FAILURE_THRESHOLD = 10;

// Permafail tracking
const permafailJobs = new Map(); // jobKey -> {permafail: bool, reason: str, override: bool}

// Auto-retest state tracking
const autoRetestEnabled = new Map(); // "owner/repo/number" -> boolean
const aiAnalysisEnabled = new Map(); // "owner/repo/number" -> boolean (AI permafail analysis at the limit)
const monitorAttribution = new Map();
let monitorRequest = Promise.resolve();
let monitorRefresh = null;
let monitorPollTimer;
const serverMonitors = document.body.dataset.serverMonitors === 'on';
const failureThresholds = new Map(); // "owner/repo/number" -> int
const retestLimitJobs = new Map(); // "owner/repo/number/jobName" -> count (stopped at the limit, AI off)
const jobFailureCounters = new Map(); // "owner/repo/number/jobName" -> count
const jobStateCache = new Map(); // "owner/repo/number/jobName" -> 'success'|'failure'|'pending'
const retestPolls = new Set();
const pendingMonitorWrites = new Map();
const MONITOR_REQUEST_TIMEOUT = 10000;
const autoRetestCooldown = new Map(); // "owner/repo/number/jobName" -> timestamp of last retest

// Context menu tracking
let contextMenuTarget = null;

// ========================================
// CSRF protection
// ========================================
// All state-changing /api/ requests must carry the session's CSRF token.
// Installed as a fetch interceptor so every current and future call site is
// covered (including the SSE analyze-stream POST).
let csrfToken = null;

const _originalFetch = window.fetch.bind(window);
window.fetch = async (url, options = {}) => {
    const method = (options.method || 'GET').toUpperCase();
    if (csrfToken && method !== 'GET' && typeof url === 'string' && url.startsWith('/api/')) {
        options = {...options, headers: {...(options.headers || {}), 'X-CSRF-Token': csrfToken}};
    }
    const response = await _originalFetch(url, options);
    // Mandatory-login mode: any API 401 (including mid-session expiry)
    // drops the user at the sign-in gate for the provider that rejected
    if (response.status === 401 && typeof url === 'string' && url.startsWith('/api/')) {
        try {
            const body = await response.clone().json();
            if (body.error === 'github_login_required') {
                document.getElementById('gate-github-btn').addEventListener('click', gateGithubConnect, {once: true});
                showLoginGate('github');
            } else {
                showLoginGate('google');
            }
        } catch (e) {
            showLoginGate('google');
        }
    }
    return response;
};

function showLoginGate(mode = 'google') {
    document.getElementById('login-gate').classList.remove('hidden');
    if (mode === 'github') {
        document.getElementById('login-gate-github').classList.remove('hidden');
    } else {
        document.getElementById('login-gate-google').classList.remove('hidden');
    }
}

// GitHub device flow from the login gate: same endpoints as the sidebar
// connect, but renders the code inside the gate and reloads on success so
// init() re-runs with the connected session
async function gateGithubConnect() {
    const btn = document.getElementById('gate-github-btn');
    if (btn.disabled) return;
    btn.disabled = true;
    stopGithubPolling();

    try {
        const response = await fetch('/api/github/oauth/start', {method: 'POST'});
        const flow = await response.json();
        if (!response.ok || flow.error) {
            throw new Error(flow.error || `HTTP ${response.status}`);
        }

        document.getElementById('gate-github-user-code').textContent = flow.user_code;
        document.getElementById('gate-github-link').href = flow.verification_uri;
        document.getElementById('gate-github-code').classList.remove('hidden');

        let intervalMs = (flow.interval || 5) * 1000;
        const expiresAt = Date.now() + (flow.expires_in || 900) * 1000;

        const poll = async () => {
            githubPollTimer = null;
            if (Date.now() > expiresAt) {
                fetch('/api/github/oauth/disconnect', {method: 'POST'}).catch(() => {});
                btn.disabled = false;
                document.getElementById('gate-github-code').classList.add('hidden');
                showToast('GitHub connect timed out; try again', 'error');
                return;
            }
            try {
                const result = await fetch('/api/github/oauth/poll', {method: 'POST'}).then(r => r.json());
                if (result.status === 'success') {
                    window.location.reload();
                    return;
                }
                if (result.status === 'error' || result.error) {
                    btn.disabled = false;
                    document.getElementById('gate-github-code').classList.add('hidden');
                    showToast(`GitHub connect failed: ${result.error}`, 'error');
                    return;
                }
                if (result.status === 'slow_down') {
                    intervalMs = (result.interval || 10) * 1000;
                }
            } catch (error) {
                console.error('GitHub poll failed:', error);
            }
            githubPollTimer = setTimeout(poll, intervalMs);
        };
        githubPollTimer = setTimeout(poll, intervalMs);
    } catch (error) {
        btn.disabled = false;
        showToast(`Failed to start GitHub connect: ${error.message}`, 'error');
    }
}

async function initCsrf() {
    try {
        const response = await _originalFetch('/api/csrf-token');
        csrfToken = (await response.json()).token;
    } catch (error) {
        console.error('Failed to fetch CSRF token:', error);
    }
}

// DOM element cache
const DOM = {
    searchInput: null,
    searchBtn: null,
    refreshBtn: null,
    loadMoreBtn: null,
    loadMoreText: null,
    authBanner: null,
    prContainer: null,
    toastContainer: null,
    monitoredPrsList: null
};

// ========================================
// Initialization
// ========================================
document.addEventListener('DOMContentLoaded', async () => {
    await init();
});

async function init() {
    // Cache DOM elements
    DOM.searchInput = document.getElementById('search-input');
    DOM.searchBtn = document.getElementById('search-btn');
    DOM.refreshBtn = document.getElementById('refresh-btn');
    DOM.loadMoreBtn = document.getElementById('load-more-btn');
    DOM.loadMoreText = document.getElementById('load-more-text');
    DOM.authBanner = document.getElementById('auth-banner');
    DOM.prContainer = document.getElementById('pr-cards-container');
    DOM.toastContainer = document.getElementById('toast-container');
    DOM.monitoredPrsList = document.getElementById('monitored-prs-list');

    // CSRF token must exist before any state-changing request (including the
    // auto-retest localStorage migration below)
    await initCsrf();

    // Mandatory-login mode: stop here and show the gate; nothing else loads
    // until the user signs in (the OAuth callback reloads the page)
    try {
        const googleStatus = await fetch('/api/google/oauth/status').then(r => r.json());
        if (googleStatus.login_required && !googleStatus.connected) {
            showLoginGate('google');
            return;
        }
    } catch (error) {
        console.error('Failed to check login requirement:', error);
    }

    // GitHub-required mode: search/job-status/retest run with the user's own
    // token, so a connected GitHub session is needed before loading anything
    try {
        const githubStatus = await fetch('/api/github/oauth/status').then(r => r.json());
        if (githubStatus.login_required && !githubStatus.connected) {
            document.getElementById('gate-github-btn').addEventListener('click', gateGithubConnect);
            showLoginGate('github');
            return;
        }
    } catch (error) {
        console.error('Failed to check GitHub login requirement:', error);
    }

    // Load auto-retest state from the server before the first search renders
    // PR cards, so toggles reflect saved state instead of racing the fetch
    await loadAutoRetestState();
    monitorPollTimer ??= setInterval(pollSharedMonitors, 30000);
    if (!serverMonitors) pollEnabledMonitors();

    // Show GitHub / Google connect UI if per-user OAuth is configured server-side
    initGithubConnect();
    initGoogleConnect();
    initChaiSettings();

    // Update auto-retest monitor panel
    updateAutoRetestMonitor();

    // Check auth status
    const authStatus = await checkAuth();
    if (!authStatus.authenticated) {
        showAuthBanner(authStatus.error);
    }

    // Load default query
    const defaultQuery = await fetch('/api/default-query').then(r => r.json());
    DOM.searchInput.value = defaultQuery.query;

    // Auto-execute search
    await executeSearch(defaultQuery.query);

    // Set up event listeners
    DOM.searchBtn.addEventListener('click', () => {
        currentPage = 1;
        DOM.prContainer.innerHTML = '';
        executeSearch(DOM.searchInput.value);
    });
    DOM.searchInput.addEventListener('keypress', (e) => {
        if (e.key === 'Enter') {
            currentPage = 1;
            DOM.prContainer.innerHTML = '';
            executeSearch(DOM.searchInput.value);
        }
    });
    DOM.refreshBtn.addEventListener('click', () => {
        currentPage = 1;
        DOM.prContainer.innerHTML = '';
        executeSearch(DOM.searchInput.value);
    });
    DOM.loadMoreBtn.addEventListener('click', () => {
        currentPage++;
        executeSearch(DOM.searchInput.value, true);
    });

    // Context menu event listeners
    document.getElementById('clearPermafailItem').addEventListener('click', handleClearPermafail);
    document.getElementById('forceReanalyzeItem').addEventListener('click', handleForceReanalyze);
    document.addEventListener('click', hideContextMenu);

    // Terminal modal event listener
    document.getElementById('terminalClose').addEventListener('click', hideTerminalModal);

    // Check for Permafail button event delegation
    document.addEventListener('click', async (e) => {
        if (e.target.classList.contains('check-permafail-btn')) {
            const jobElement = e.target.closest('.job-item');
            await manualPermafailCheck(jobElement, e.target);
        }
    });

    // Send only the setting the teammate actually changed.
    document.addEventListener('change', async (e) => {
        const input = e.target;
        const prKey = input.dataset?.prKey;
        if (!prKey) return;
        if (input.classList.contains('auto-retest-toggle')) {
            await changeMonitorSetting(prKey, 'enabled', input.checked, 'manual (toggle)');
        } else if (input.classList.contains('ai-analysis-toggle')) {
            await changeMonitorSetting(prKey, 'ai_enabled', input.checked);
        } else if (input.classList.contains('failure-threshold-input')) {
            const threshold = normalizeFailureThreshold(input.value);
            input.value = threshold;
            await changeMonitorSetting(prKey, 'failure_threshold', threshold);
        }
    });
}

// ========================================
// Per-user GitHub OAuth (device flow)
// ========================================
let githubPollTimer = null;

function stopGithubPolling() {
    if (githubPollTimer) {
        clearTimeout(githubPollTimer);
        githubPollTimer = null;
    }
}

async function initGithubConnect() {
    try {
        const status = await fetch('/api/github/oauth/status').then(r => r.json());
        if (!status.enabled) {
            return; // feature not configured server-side; keep UI hidden
        }
        if (status.bot_active && !status.connected) {
            // Bot mode handles gh operations; personal connect is hidden
            // because org policy blocks unapproved OAuth app writes - a
            // connected user token would make retests WORSE, not better
            return;
        }
        document.getElementById('github-connect').classList.remove('hidden');
        renderGithubState(status.connected ? status.login : null);

        document.getElementById('github-connect-btn').addEventListener('click', startGithubConnect);
        document.getElementById('github-disconnect-link').addEventListener('click', async (e) => {
            e.preventDefault();
            stopGithubPolling();
            await fetch('/api/github/oauth/disconnect', {method: 'POST'});
            renderGithubState(null);
            showToast('GitHub disconnected; retests use the shared token again', 'info');
        });
    } catch (error) {
        console.error('Failed to init GitHub connect:', error);
    }
}

function renderGithubState(login) {
    const connectBtn = document.getElementById('github-connect-btn');
    const deviceCode = document.getElementById('github-device-code');
    const connected = document.getElementById('github-connected');

    connectBtn.disabled = false;
    deviceCode.classList.add('hidden');
    if (login) {
        connectBtn.classList.add('hidden');
        connected.classList.remove('hidden');
        document.getElementById('github-login').textContent = login;
    } else {
        connectBtn.classList.remove('hidden');
        connected.classList.add('hidden');
    }
}

async function startGithubConnect() {
    const connectBtn = document.getElementById('github-connect-btn');
    if (connectBtn.disabled) {
        return; // start already in flight
    }
    connectBtn.disabled = true;
    stopGithubPolling(); // never run two poll loops

    try {
        const response = await fetch('/api/github/oauth/start', {method: 'POST'});
        const flow = await response.json();
        if (!response.ok || flow.error) {
            throw new Error(flow.error || `HTTP ${response.status}`);
        }

        // Show the code the user must enter on GitHub
        document.getElementById('github-user-code').textContent = flow.user_code;
        const link = document.getElementById('github-verification-link');
        link.href = flow.verification_uri;
        document.getElementById('github-device-code').classList.remove('hidden');
        connectBtn.classList.add('hidden');

        // Poll until authorized, denied, or expired
        let intervalMs = (flow.interval || 5) * 1000;
        const expiresAt = Date.now() + (flow.expires_in || 900) * 1000;

        const poll = async () => {
            githubPollTimer = null;
            if (Date.now() > expiresAt) {
                // Clear the server-side pending flow too
                fetch('/api/github/oauth/disconnect', {method: 'POST'}).catch(() => {});
                renderGithubState(null);
                showToast('GitHub connect timed out; try again', 'error');
                return;
            }
            try {
                const result = await fetch('/api/github/oauth/poll', {method: 'POST'}).then(r => r.json());
                if (result.status === 'success') {
                    renderGithubState(result.login);
                    showToast(`GitHub connected as ${result.login}; retests post as you`, 'success');
                    return;
                }
                if (result.status === 'error' || result.error) {
                    renderGithubState(null);
                    showToast(`GitHub connect failed: ${result.error}`, 'error');
                    return;
                }
                if (result.status === 'slow_down') {
                    intervalMs = (result.interval || 10) * 1000;
                }
            } catch (error) {
                console.error('GitHub poll failed:', error);
            }
            githubPollTimer = setTimeout(poll, intervalMs);
        };
        githubPollTimer = setTimeout(poll, intervalMs);
    } catch (error) {
        renderGithubState(null);
        showToast(`Failed to start GitHub connect: ${error.message}`, 'error');
    }
}

// ========================================
// Per-user Google sign-in (web flow)
// ========================================
async function initGoogleConnect() {
    try {
        const status = await fetch('/api/google/oauth/status').then(r => r.json());
        if (!status.enabled) {
            return; // feature not configured server-side; keep UI hidden
        }
        document.getElementById('google-connect').classList.remove('hidden');
        renderGoogleState(status.connected ? status.email : null);

        document.getElementById('google-disconnect-link').addEventListener('click', async (e) => {
            e.preventDefault();
            await fetch('/api/google/oauth/disconnect', {method: 'POST'});
            renderGoogleState(null);
            showToast('Google signed out', 'info');
        });

        // Surface login redirect outcomes (set by the OAuth callback)
        const params = new URLSearchParams(window.location.search);
        const outcome = params.get('google_auth');
        if (outcome) {
            showToast(outcome === 'denied'
                ? 'Google sign-in was cancelled'
                : 'Google sign-in failed; try again', 'error');
            params.delete('google_auth');
            const query = params.toString();
            window.history.replaceState({}, '', query ? `?${query}` : window.location.pathname);
        } else if (status.connected) {
            console.log(`Google connected as ${status.email}`);
        }
    } catch (error) {
        console.error('Failed to init Google connect:', error);
    }
}

function renderGoogleState(email) {
    const signinBtn = document.getElementById('google-signin-btn');
    const connected = document.getElementById('google-connected');

    if (email) {
        signinBtn.classList.add('hidden');
        connected.classList.remove('hidden');
        document.getElementById('google-email').textContent = email;
    } else {
        signinBtn.classList.remove('hidden');
        connected.classList.add('hidden');
    }
}

async function checkAuth() {
    try {
        const response = await fetch('/api/auth/status');
        return await response.json();
    } catch (error) {
        console.error('Auth check failed:', error);
        return { authenticated: false, error: 'Failed to check authentication status' };
    }
}

// ========================================
// Auto-Retest State Management
// ========================================
function normalizeFailureThreshold(value) {
    const parsed = parseInt(value, 10);
    if (Number.isNaN(parsed)) {
        return DEFAULT_FAILURE_THRESHOLD;
    }
    return Math.min(MAX_FAILURE_THRESHOLD, Math.max(MIN_FAILURE_THRESHOLD, parsed));
}

function getFailureThreshold(prKey) {
    const stored = failureThresholds.get(prKey);
    return stored === undefined ? DEFAULT_FAILURE_THRESHOLD : stored;
}

function isAiAnalysisEnabled(prKey) {
    return aiAnalysisEnabled.get(prKey) === true;
}

function isJobBlockedFromRetest(jobKey) {
    /**
     * A job stops being auto-retested when AI marked it a permafail or when it
     * hit the PR's failure limit with AI analysis off.
     */
    const permafailStatus = permafailJobs.get(jobKey);
    if (permafailStatus && permafailStatus.permafail && !permafailStatus.override) {
        return true;
    }
    return retestLimitJobs.has(jobKey);
}

function clearRetestLimitState(prKey) {
    const prefix = `${prKey}/`;
    for (const key of [...retestLimitJobs.keys()]) {
        if (key.startsWith(prefix)) {
            retestLimitJobs.delete(key);
        }
    }
    const [owner, repo, number] = prKey.split('/');
    const card = document.getElementById(`pr-${owner}-${repo}-${number}`);
    if (card) {
        card.querySelectorAll('.retest-limit-badge').forEach(badge => badge.remove());
    }
}

function resetJobEvaluationState(prKey) {
    /**
     * Forget cached job states so the next poll re-evaluates every failing job
     * from scratch against the PR's current settings. Cooldowns are left alone,
     * so this cannot cause a burst of retests.
     */
    const prefix = `${prKey}/`;
    for (const key of [...jobStateCache.keys()]) {
        if (key.startsWith(prefix)) {
            jobStateCache.delete(key);
        }
    }
}

function monitorSwitchStatus(label, field, record) {
    const status = switchStatus(label, record[field], record[`${field}_by`]);
    const issue = field === 'enabled' ? record.retest_issue
        : (record.ai_needs_reconnect ? 'Needs reconnect' : record.ai_task_issue);
    return issue ? `${status} · ${issue}` : status;
}

function syncMonitorInputs(prKey, {commitThreshold = false} = {}) {
    const record = monitorAttribution.get(prKey) || {};
    const inputs = document.querySelectorAll('.auto-retest-control input[data-pr-key]');
    for (const input of inputs) {
        if (input.dataset.prKey !== prKey) continue;
        if (input.classList.contains('auto-retest-toggle')) {
            input.checked = record.enabled === true;
            input.parentElement.querySelector("span").textContent = monitorSwitchStatus('Auto-retest', 'enabled', record);
        } else if (input.classList.contains('ai-analysis-toggle')) {
            input.checked = record.ai_enabled === true;
            input.parentElement.querySelector("span").textContent = monitorSwitchStatus('AI permafail', 'ai_enabled', record);
        } else if (commitThreshold || input !== document.activeElement) {
            input.value = getFailureThreshold(prKey);
        }
    }
}

function applyMonitorRecord(prKey, record) {
    const previous = monitorAttribution.get(prKey) || {failure_threshold: DEFAULT_FAILURE_THRESHOLD};
    const changed = Object.keys(record).some(key => previous[key] !== record[key]);
    if (shouldResetRetestLimits(previous, record)) {
        clearRetestLimitState(prKey);
        resetJobEvaluationState(prKey);
    }
    const enabled = record.enabled === true;
    const aiEnabled = record.ai_enabled === true;
    const threshold = normalizeFailureThreshold(record.failure_threshold);
    autoRetestEnabled.set(prKey, enabled);
    aiAnalysisEnabled.set(prKey, aiEnabled);
    failureThresholds.set(prKey, threshold);
    monitorAttribution.set(prKey, record);
    if (changed) syncMonitorInputs(prKey);
    return changed;
}

function recoverMonitorQueue(error) {
    console.error("Monitor settings update failed:", error);
    return false;
}

function loadAutoRetestState() {
    // Serialize settings reads and writes so an older GET cannot undo a POST response.
    if (monitorRefresh) return monitorRefresh;
    monitorRefresh = monitorRequest = monitorRequest.then(async () => {
        try {
            const response = await fetch('/api/auto-retest', {
                cache: 'no-store', signal: AbortSignal.timeout(MONITOR_REQUEST_TIMEOUT),
            });
            const state = await response.json();
            if (!response.ok) throw new Error(state.error || `HTTP ${response.status}`);
            let changed = false;
            for (const [prKey, record] of Object.entries(state)) {
                if (!pendingMonitorWrites.has(prKey)) {
                    changed = applyMonitorRecord(prKey, record) || changed;
                }
            }
            if (changed) updateAutoRetestMonitor();
        } catch (error) {
            console.error('Failed to load auto-retest state:', error);
            return false;
        } finally {
            monitorRefresh = null;
        }
        return true;
    }).catch(recoverMonitorQueue);
    return monitorRefresh;
}

function saveAutoRetestState(prKey, fields, reason) {
    const syncOptions = {commitThreshold: Object.hasOwn(fields, 'failure_threshold')};
    pendingMonitorWrites.set(prKey, (pendingMonitorWrites.get(prKey) || 0) + 1);
    monitorRequest = monitorRequest.then(async () => {
        try {
            const response = await fetch('/api/auto-retest', {
                method: 'POST',
                headers: {'Content-Type': 'application/json'},
                body: JSON.stringify(monitorPatch(prKey, fields, reason)),
                signal: AbortSignal.timeout(MONITOR_REQUEST_TIMEOUT),
            });
            const result = await response.json();
            if (!response.ok) throw new Error(result.error || `HTTP ${response.status}`);
            applyMonitorRecord(prKey, result.state);
            syncMonitorInputs(prKey, syncOptions);
            updateAutoRetestMonitor();
            return true;
        } catch (error) {
            syncMonitorInputs(prKey, syncOptions);
            updateAutoRetestMonitor();
            showToast(`Failed to save monitor settings: ${error.message}`, 'error');
            return false;
        } finally {
            const remaining = pendingMonitorWrites.get(prKey) - 1;
            if (remaining) {
                pendingMonitorWrites.set(prKey, remaining);
            } else {
                pendingMonitorWrites.delete(prKey);
            }
        }
    }).catch(recoverMonitorQueue);
    return monitorRequest;
}

async function changeMonitorSetting(prKey, field, value, reason) {
    if (!await saveAutoRetestState(prKey, {[field]: value}, reason)) return;
    if (field === 'failure_threshold') {
        showToast(`Retest limit set to ${value} consecutive failures`, 'success');
        return;
    }
    const label = field === 'enabled' ? 'Auto-retest' : 'AI permafail analysis';
    showToast(`${label} ${value ? 'enabled' : 'disabled'} for PR #${prKey.split('/').pop()}`, 'success');
    if (!serverMonitors && field === 'enabled' && value) pollMonitor(prKey);
}

function setPermafailJobState(jobKey, status, jobUrls = []) {
    /**
     * Helper to safely set permafail job state while preserving job_urls metadata
     * Merges with existing entry and deduplicates URLs
     */
    const existing = permafailJobs.get(jobKey);
    const existingUrls = existing?.job_urls || [];
    const newUrls = Array.isArray(jobUrls) ? jobUrls : [];

    // Merge and deduplicate URLs
    const allUrls = [...new Set([...existingUrls, ...newUrls])];

    permafailJobs.set(jobKey, {
        permafail: status.permafail,
        reason: status.reason,
        override: status.override !== undefined ? status.override : false,
        job_urls: allUrls
    });
}

async function loadPRPermafails(owner, repo, number) {
    /**
     * Load permafail status for a PR from the database
     * Populates the permafailJobs Map with job_name-based entries
     */
    try {
        const response = await fetch(`/api/pr/${owner}/${repo}/${number}/permafails`);
        if (!response.ok) {
            console.error(`Failed to load permafails for ${owner}/${repo}#${number}:`, response.status);
            return;
        }

        const permafails = await response.json();
        const prKey = `${owner}/${repo}/${number}`;

        // Populate permafailJobs Map
        for (const [jobName, data] of Object.entries(permafails)) {
            const jobKey = `${prKey}/${jobName}`;
            setPermafailJobState(jobKey, data, data.job_urls || []);
        }

        console.log(`Loaded ${Object.keys(permafails).length} permafail job(s) for ${owner}/${repo}#${number}`);
    } catch (error) {
        console.error(`Error loading permafails for ${owner}/${repo}#${number}:`, error);
    }
}

function updateAutoRetestMonitor() {
    if (!DOM.monitoredPrsList) return;

    const monitoredPRs = Array.from(monitorAttribution.entries())
        .filter(([, record]) => record.enabled || record.ai_enabled);

    if (monitoredPRs.length === 0) {
        DOM.monitoredPrsList.innerHTML = '<div class="no-monitored-prs">No PRs monitored</div>';
        return;
    }

    DOM.monitoredPrsList.innerHTML = '';
    monitoredPRs.forEach(([prKey, record]) => {
        const [owner, repo, number] = prKey.split('/');
        const item = createElement('div', 'monitored-pr-item');

        const info = createElement('div', 'monitored-pr-info', `${owner}/${repo}#${number}`);

        const actions = createElement('div', 'monitored-pr-actions');

        const jumpBtn = createElement('button', 'monitored-pr-jump', 'Jump to PR');
        jumpBtn.onclick = (e) => {
            e.stopPropagation();
            jumpToMonitoredPR(owner, repo, number);
        };

        const settings = createElement('div', 'monitored-pr-settings');
        for (const [field, label] of [['enabled', 'Auto-retest'], ['ai_enabled', 'AI permafail']]) {
            const toggleLabel = createElement('label', 'monitored-pr-setting');
            const toggle = createElement('input');
            toggle.type = 'checkbox';
            toggle.checked = record[field];
            toggle.onchange = () => changeMonitorSetting(prKey, field, toggle.checked, 'manual (monitor panel)');
            toggleLabel.append(
                toggle,
                document.createTextNode(monitorSwitchStatus(label, field, record)),
            );
            settings.appendChild(toggleLabel);
        }

        actions.appendChild(jumpBtn);
        item.appendChild(info);
        item.appendChild(settings);
        item.appendChild(actions);

        DOM.monitoredPrsList.appendChild(item);
    });
}

function jumpToMonitoredPR(owner, repo, number) {
    // Update search to show this specific PR
    const query = `repo:${owner}/${repo} is:pr ${number}`;
    DOM.searchInput.value = query;
    currentPage = 1;
    DOM.prContainer.innerHTML = '';
    executeSearch(query);
}

async function pollSharedMonitors() {
    if (await loadAutoRetestState() && !serverMonitors) pollEnabledMonitors();
}

function pollEnabledMonitors() {
    for (const [prKey, enabled] of autoRetestEnabled) {
        if (enabled) pollMonitor(prKey);
    }
}

async function pollMonitor(prKey) {
    if (retestPolls.has(prKey) || pendingMonitorWrites.has(prKey) || !autoRetestEnabled.get(prKey)) return;
    retestPolls.add(prKey);
    try {
        await checkJobStatesForAutoRetest(prKey);
    } finally {
        retestPolls.delete(prKey);
    }
}

function clearPRJobCaches(prKey) {
    const prefix = `${prKey}/`;
    for (const map of [jobStateCache, jobFailureCounters, autoRetestCooldown, permafailJobs,
                       retestLimitJobs]) {
        for (const key of [...map.keys()]) {
            if (key.startsWith(prefix)) {
                map.delete(key);
            }
        }
    }
}

async function checkJobStatesForAutoRetest(prKey) {
    const [owner, repo, number] = prKey.split('/');

    try {
        const response = await fetch(`/api/pr/${owner}/${repo}/${number}`);
        if (!response.ok) {
            console.error(`Failed to fetch jobs for ${prKey}`);
            return;
        }

        const data = await response.json();
        if (!autoRetestEnabled.get(prKey) || pendingMonitorWrites.has(prKey)) return;

        const prState = data.pr?.state;
        if (prState === 'CLOSED' || prState === 'MERGED') {
            if (!await saveAutoRetestState(prKey, {enabled: false}, `PR is ${prState.toLowerCase()}`)) return;

            const toggleElement = document.querySelector(`.auto-retest-toggle[data-pr-key="${prKey}"]`);
            if (toggleElement) {
                toggleElement.checked = false;
            }

            clearPRJobCaches(prKey);

            showToast(`Auto-retest disabled for PR #${number} — PR is ${prState.toLowerCase()}`, 'info');
            console.log(`Disabled auto-retest for ${prKey} - PR is ${prState.toLowerCase()}`);
            return;
        }
        if (prState !== 'OPEN') {
            console.warn(
                `Skipping auto-retest poll for ${prKey} - PR state is ${prState || 'missing'} (will retry)`
            );
            return;
        }

        // Extract jobs from both e2e and payload, combining failed and running arrays
        // Add state and type fields that the scripts don't provide
        const e2eJobs = [
            ...(data.e2e?.failed || []).map(j => ({ ...j, state: 'failure', type: 'e2e' })),
            ...(data.e2e?.running || []).map(j => ({ ...j, state: 'pending', type: 'e2e' }))
        ];
        const payloadJobs = [
            ...(data.payload?.failed || []).map(j => ({ ...j, state: 'failure', type: 'payload' })),
            ...(data.payload?.running || []).map(j => ({ ...j, state: 'pending', type: 'payload' }))
        ];
        const allJobs = [...e2eJobs, ...payloadJobs];

        // Track which jobs are in current response
        const currentJobNames = new Set(allJobs.map(j => j.name));

        // Build set of currently running job names for quick lookup
        const runningJobNames = new Set(
            [...(data.e2e?.running || []), ...(data.payload?.running || [])]
                .map(j => j.name)
        );

        // Check for jobs that disappeared (were running/pending, now gone = succeeded)
        for (const [cachedKey, cachedState] of jobStateCache.entries()) {
            // Only check jobs for this PR
            if (!cachedKey.startsWith(`${prKey}/`)) continue;

            const jobName = cachedKey.split('/').slice(3).join('/'); // Everything after owner/repo/number

            // If job was pending/failure and now disappeared AND not running, mark as success
            // BUT: Don't mark as success if it was recently retested (within 15 minutes) -
            // it might temporarily disappear while Prow processes the retest command
            if ((cachedState === 'pending' || cachedState === 'failure') &&
                !currentJobNames.has(jobName) &&
                !runningJobNames.has(jobName)) {

                // Check if this job was recently retested
                const lastRetestTime = autoRetestCooldown.get(cachedKey);
                const fifteenMinutes = 15 * 60 * 1000;
                if (lastRetestTime && (Date.now() - lastRetestTime) < fifteenMinutes) {
                    console.log(`Job ${jobName} disappeared but was recently retested - keeping in cache as ${cachedState}`);
                    continue;
                }

                jobStateCache.set(cachedKey, 'success');
                // Reset failure counter when job succeeds
                jobFailureCounters.delete(cachedKey);
                console.log(`Job ${jobName} disappeared from response, marking as success`);
            }
        }

        // Separate jobs into categories for processing
        const failureThreshold = getFailureThreshold(prKey);
        const aiEnabled = isAiAnalysisEnabled(prKey);
        const jobsToRetestImmediately = [];
        const jobsAtFailureLimit = [];

        for (const job of allJobs) {
            const jobKey = `${prKey}/${job.name}`;
            const currentState = job.state;
            const previousState = jobStateCache.get(jobKey);

            // First poll (previousState undefined): seed failure counter from
            // the script's authoritative count and queue for processing.
            // The hard guard in the retest loop will route jobs at the failure
            // limit to the limit handler instead of retesting immediately.
            if (previousState === undefined && currentState === 'failure') {
                const consecutiveFailures = job.consecutive || job.urls?.length || 1;
                jobFailureCounters.set(jobKey, consecutiveFailures);

                if (consecutiveFailures < failureThreshold) {
                    jobsToRetestImmediately.push({ job, count: consecutiveFailures });
                } else {
                    jobsAtFailureLimit.push({ job, count: consecutiveFailures });
                }
            }
            // Still failed: re-queue for the limit handler only if never handled
            // (handles retry after a previous analysis error)
            else if (previousState === 'failure' && currentState === 'failure') {
                const count = jobFailureCounters.get(jobKey) || 0;
                const permafailStatus = permafailJobs.get(jobKey);
                if (count >= failureThreshold && !permafailStatus && !retestLimitJobs.has(jobKey)) {
                    jobsAtFailureLimit.push({ job, count });
                }
            }
            // Detect state transitions that result in failure
            else if ((previousState === 'pending' || previousState === 'success') && currentState === 'failure') {
                const scriptCount = job.consecutive || job.urls?.length || 0;
                const count = Math.max((jobFailureCounters.get(jobKey) || 0) + 1, scriptCount);
                jobFailureCounters.set(jobKey, count);

                if (count < failureThreshold) {
                    jobsToRetestImmediately.push({ job, count });
                } else {
                    jobsAtFailureLimit.push({ job, count });
                }
            }

            // Update cache and clear failure/permafail state if job is no longer failing
            if (currentState === 'success' || currentState === 'pending') {
                jobFailureCounters.delete(jobKey);
                retestLimitJobs.delete(jobKey);
                const pf = permafailJobs.get(jobKey);
                if (pf && !pf.permafail) {
                    permafailJobs.delete(jobKey);
                }
            }
            jobStateCache.set(jobKey, currentState);
        }

        // Clean up old cooldown entries (older than 10 minutes)
        const now = Date.now();
        for (const [key, timestamp] of autoRetestCooldown.entries()) {
            if (now - timestamp > 10 * 60 * 1000) {
                autoRetestCooldown.delete(key);
            }
        }

        // Process immediate retests (no permafail check needed)
        // Collect eligible jobs first, then batch by type
        const immediateRetestBatch = [];
        for (const { job, count } of jobsToRetestImmediately) {
            const jobKey = `${prKey}/${job.name}`;

            // Hard guard: if the script reports the job already at the failure
            // limit, route it to the limit handler instead of retesting
            const scriptConsecutive = job.consecutive || job.urls?.length || 0;
            if (scriptConsecutive >= failureThreshold) {
                console.log(`Routing ${job.name} to failure-limit handling - script reports ${scriptConsecutive} consecutive failures`);
                jobsAtFailureLimit.push({ job, count: scriptConsecutive });
                jobFailureCounters.set(jobKey, scriptConsecutive);
                continue;
            }

            // Skip jobs marked as permafail or already stopped at the limit
            if (isJobBlockedFromRetest(jobKey)) {
                console.log(`Skipping auto-retest for ${job.name} - permafail or retest limit reached`);
                continue;
            }

            // Skip if job is currently running
            if (runningJobNames.has(job.name)) {
                console.log(`Skipping auto-retest for ${job.name} - job is currently running`);
                continue;
            }

            // Skip if job was recently retested (within 3 minutes)
            const lastRetestTime = autoRetestCooldown.get(jobKey);
            const cooldownPeriod = 3 * 60 * 1000; // 3 minutes
            if (lastRetestTime && (now - lastRetestTime) < cooldownPeriod) {
                const remainingSeconds = Math.ceil((cooldownPeriod - (now - lastRetestTime)) / 1000);
                console.log(`Skipping auto-retest for ${job.name} - in cooldown (${remainingSeconds}s remaining)`);
                continue;
            }

            immediateRetestBatch.push({ job, count, jobKey });
        }

        // Batch retest by type (one API call per type instead of per job)
        if (immediateRetestBatch.length > 0) {
            const byType = {};
            for (const entry of immediateRetestBatch) {
                const type = entry.job.type || 'e2e';
                if (!byType[type]) byType[type] = [];
                byType[type].push(entry);
            }

            for (const [type, entries] of Object.entries(byType)) {
                const jobNames = entries.map(e => e.job.name);
                console.log(`Auto-retesting ${jobNames.length} ${type} job(s): ${jobNames.join(', ')}`);
                const retestResult = await retestJob(owner, repo, number, jobNames, type, true, true);

                if (retestResult === true) {
                    for (const { jobKey } of entries) {
                        autoRetestCooldown.set(jobKey, now);
                    }
                    showToast(`🔄 Auto-retesting ${jobNames.length} ${type} job(s)`, 'info');
                }
            }
        }

        // Jobs that reached the failure limit: analyze with AI when the PR has
        // it switched on, otherwise just stop retesting them
        if (jobsAtFailureLimit.length > 0) {
            if (aiEnabled) {
                // Filter out jobs already marked as permafail (avoid re-checking)
                const jobsToCheck = jobsAtFailureLimit.filter(({ job }) => {
                    const jobKey = `${prKey}/${job.name}`;
                    const permafailStatus = permafailJobs.get(jobKey);
                    const isAlreadyPermafail = permafailStatus && permafailStatus.permafail && !permafailStatus.override;

                    if (isAlreadyPermafail) {
                        console.log(`Skipping permafail check for ${job.name} - already marked as permafail`);
                    }

                    return !isAlreadyPermafail;
                });

                if (jobsToCheck.length > 0) {
                    await processPermafailChecks(owner, repo, number, prKey, jobsToCheck, runningJobNames);
                }
            } else {
                await stopRetestingAtFailureLimit(prKey, jobsAtFailureLimit, failureThreshold);
            }
        }

        // Update UI to reflect any state changes (e.g., failed -> running after retest)
        const card = document.getElementById(`pr-${owner}-${repo}-${number}`);
        if (card) {
            updateCardWithJobs(card, data, owner, repo, number);
        }
    } catch (error) {
        console.error(`Error checking job states for ${prKey}:`, error);
    }
}

async function checkIfAllFailingJobsBlocked(prKey) {
    const [owner, repo, number] = prKey.split('/');

    try {
        // Fetch current PR jobs
        const response = await fetch(`/api/pr/${owner}/${repo}/${number}`);
        if (!response.ok) {
            console.error(`Failed to fetch jobs for ${prKey}`);
            return false;
        }

        const data = await response.json();

        // Get all failed AND running jobs (running jobs might fail and need retest)
        const failedJobs = [
            ...(data.e2e?.failed || []),
            ...(data.payload?.failed || [])
        ];
        const runningJobs = [
            ...(data.e2e?.running || []),
            ...(data.payload?.running || [])
        ];

        // If there are running jobs, don't disable - they might fail and need retest
        if (runningJobs.length > 0) {
            console.log(`${runningJobs.length} jobs still running, keeping auto-retest enabled`);
            return false;
        }

        // If no failed jobs at all, return false (nothing to disable)
        if (failedJobs.length === 0) {
            return false;
        }

        // Check if every failed job is blocked (permafail or at the retest limit)
        for (const job of failedJobs) {
            if (!isJobBlockedFromRetest(`${prKey}/${job.name}`)) {
                return false;
            }
        }

        // Every failed job is blocked AND no running jobs
        return true;
    } catch (error) {
        console.error(`Error checking if all jobs are blocked for ${prKey}:`, error);
        return false;
    }
}

async function disableAutoRetestForPR(prKey, reason, toastMessage, lockToggle = false) {
    /**
     * Turn auto-retest off for a PR after every failing job stopped being
     * retestable, and reflect that in the card's toggle. `lockToggle` also
     * disables the checkbox (permafails cannot be retested away; a raised
     * failure limit can, so the limit path leaves the toggle usable).
     */
    if (!await saveAutoRetestState(prKey, {enabled: false}, reason)) return;

    const toggleElement = document.querySelector(`.auto-retest-toggle[data-pr-key="${prKey}"]`);
    if (toggleElement) {
        toggleElement.checked = false;
        if (lockToggle) {
            toggleElement.disabled = true;
        }
    }

    showToast(toastMessage, 'error');
    console.log(`Disabled auto-retest for ${prKey} - ${reason}`);
}

async function stopRetestingAtFailureLimit(prKey, jobsAtLimit, failureThreshold) {
    /**
     * AI analysis is off for this PR: jobs that reached the failure limit stop
     * being retested, no analysis is triggered.
     */
    const [owner, repo, number] = prKey.split('/');
    const card = document.getElementById(`pr-${owner}-${repo}-${number}`);
    const newlyStopped = [];

    for (const { job, count } of jobsAtLimit) {
        const jobKey = `${prKey}/${job.name}`;
        if (retestLimitJobs.has(jobKey)) continue;

        retestLimitJobs.set(jobKey, count);
        newlyStopped.push(job.name);

        const jobElement = card?.querySelector(`[data-job-name="${job.name}"]`);
        if (jobElement) {
            renderRetestLimitBadge(jobElement, count, failureThreshold);
        }
    }

    if (newlyStopped.length > 0) {
        showToast(
            `🛑 Retest limit (${failureThreshold}) reached for ${newlyStopped.join(', ')} on PR #${number} — AI analysis is off`,
            'info'
        );
    }

    if (await checkIfAllFailingJobsBlocked(prKey)) {
        await disableAutoRetestForPR(
            prKey,
            `retest limit (${failureThreshold} consecutive failures) reached, AI analysis off`,
            `⚠️ Retest limit reached on all failing jobs - auto-retest disabled for PR #${number}`
        );
    }
}

function renderRetestLimitBadge(jobElement, count, failureThreshold) {
    const jobHeader = jobElement.querySelector('.job-name') || jobElement;

    const existing = jobElement.querySelector('.retest-limit-badge');
    if (existing) existing.remove();

    const badge = createElement('span', 'retest-limit-badge', '🛑 retest limit');
    badge.title = `${count} consecutive failures (limit ${failureThreshold}). `
        + 'Auto-retest stopped; AI permafail analysis is off for this PR.';
    jobHeader.appendChild(badge);
}

async function processPermafailChecks(owner, repo, number, prKey, jobsToCheck, runningJobNames) {
    const totalJobs = jobsToCheck.length;
    let completed = 0;

    // Show initial progress toast (persistent)
    const message = `🔍 Analyzing permafails for PR #${number}: ${completed}/${totalJobs} jobs`;
    const progressToastId = showToast(message, 'info', 0);

    // Process in batches of 2
    for (let i = 0; i < jobsToCheck.length; i += 2) {
        const batch = jobsToCheck.slice(i, i + 2);

        // Run up to 2 checks in parallel
        await Promise.all(batch.map(async ({ job, count }) => {
            console.log(`Checking permafail for ${job.name} (${count} consecutive failures)`);
            await checkPermafailBeforeRetest(owner, repo, number, job, prKey, runningJobNames);
            completed++;
            // Update progress toast
            updateToast(progressToastId, `🔍 Analyzing permafails for PR #${number}: ${completed}/${totalJobs} jobs`);
        }));
    }

    // Remove progress toast
    removeToast(progressToastId);

    // Check if ALL failing jobs are now blocked from retesting
    const allFailingJobsBlocked = await checkIfAllFailingJobsBlocked(prKey);

    if (allFailingJobsBlocked) {
        await disableAutoRetestForPR(
            prKey,
            'all failing jobs are permafails',
            `⚠️ All failing jobs are permafails - auto-retest disabled for PR #${number}`,
            true
        );
    } else {
        showToast(`✅ Completed permafail analysis for ${totalJobs} jobs`, 'success');
    }
}

async function checkPermafailBeforeRetest(owner, repo, number, job, prKey, runningJobNames) {
    const jobKey = `${prKey}/${job.name}`;

    try {
        // Skip if job is currently running
        if (runningJobNames.has(job.name)) {
            console.log(`Skipping permafail check for ${job.name} - job is currently running`);
            return;
        }

        // Skip if job was recently retested (cooldown check)
        const now = Date.now();
        const lastRetestTime = autoRetestCooldown.get(jobKey);
        const cooldownPeriod = 3 * 60 * 1000; // 3 minutes
        if (lastRetestTime && (now - lastRetestTime) < cooldownPeriod) {
            const remainingSeconds = Math.ceil((cooldownPeriod - (now - lastRetestTime)) / 1000);
            console.log(`Skipping permafail check for ${job.name} - in cooldown (${remainingSeconds}s remaining)`);
            return;
        }

        // Get job URLs from the job object (API accepts 2-10)
        const jobUrls = (job.urls || []).slice(0, 10);

        if (jobUrls.length < 2) {
            console.warn(`Not enough job URLs for permafail check on ${job.name}`);
            // Retest anyway if we can't check (skip tracking since this is auto-retest)
            const retestResult = await retestJob(owner, repo, number, [job.name], job.type || 'e2e', true, true);
            if (retestResult !== false) {
                autoRetestCooldown.set(jobKey, now);
            }
            return;
        }

        // First, check if we have a cached permafail result
        showToast(`Checking permafail cache for ${job.name}...`, 'info');
        const statusResponse = await fetch(`/api/jobs/status?job_urls=${encodeURIComponent(JSON.stringify(jobUrls))}`);
        const cachedStatus = await statusResponse.json();

        // Check if all URLs have cached results
        const allCached = jobUrls.every(url => cachedStatus[url] !== undefined);

        let result;
        if (allCached) {
            // Use cached result - check if any URL is marked permafail
            const anyPermafail = Object.values(cachedStatus).some(status => status.permafail && !status.override);
            const permafailEntry = Object.values(cachedStatus).find(status => status.permafail && !status.override);

            result = {
                permafail: anyPermafail,
                reason: anyPermafail ? permafailEntry.reason : 'Previously analyzed - no permafail pattern detected'
            };

            console.log(`Using cached permafail result for ${job.name}: ${result.permafail ? 'PERMAFAIL' : 'OK'}`);
            showToast(`Using cached analysis for ${job.name}`, 'info');
        } else {
            if (monitorAttribution.get(prKey)?.ai_can_run_here === false) return;
            // No cache, run fresh analysis
            console.log(`No cached result for ${job.name}, running fresh analysis...`);
            showToast(`Analyzing ${job.name} with AI (first time)...`, 'info');

            const response = await fetch('/api/jobs/analyze', {
                method: 'POST',
                headers: { 'Content-Type': 'application/json' },
                body: JSON.stringify({
                    pr: `${owner}/${repo}#${number}`,
                    repo: `${owner}/${repo}`,
                    job_name: job.name,
                    automatic: true,
                    job_urls: jobUrls
                })
            });

            result = await response.json();
            if (response.status === 409) await loadAutoRetestState();
        }

        if (result.error) {
            // Analysis failed (e.g. JSON parse error) — don't retest on inconclusive results
            console.log(`Analysis error for ${job.name}: ${result.error} — skipping retest`);
            showToast(`⚠️ Analysis inconclusive for ${job.name}: ${result.reason}`, 'error');
        } else if (result.permafail) {
            // Mark job as permafail (don't disable auto-retest for entire PR yet)
            result.override = false;
            setPermafailJobState(jobKey, result, jobUrls);

            // Render the dumpster fire icon on the job element if visible
            const jobElement = document.querySelector(`[data-job-name="${job.name}"]`);
            if (jobElement) {
                renderPermafailIcon(jobElement, result.reason, result);
            }

            // Clear failure counter when job is marked permafail
            jobFailureCounters.delete(jobKey);

            showToast(`⚠️ Permafail detected on ${job.name}: ${result.reason}`, 'error');
            console.log(`Marked ${job.name} as permafail (auto-retest will continue for other jobs)`);

            // Skip retesting this job
        } else {
            // Not a permafail - proceed with retest (skip tracking since this is auto-retest)
            console.log(`No permafail detected on ${job.name}, retesting...`);
            const retestResult = await retestJob(owner, repo, number, [job.name], job.type || 'e2e', true, true);

            // Mark cooldown and show toast only after successful retest
            if (retestResult === true) {
                autoRetestCooldown.set(jobKey, now);
                showToast(`🔄 Retesting ${job.name} (permafail check passed)`, 'info');
            }
        }
    } catch (error) {
        console.error('Error checking permafail:', error);
        const failureCount = jobFailureCounters.get(jobKey) || 0;
        if (failureCount <= getFailureThreshold(prKey)) {
            const retestResult = await retestJob(owner, repo, number, [job.name], job.type || 'e2e', true, true);
            if (retestResult === true) {
                autoRetestCooldown.set(jobKey, now);
            }
        } else {
            console.log(`Skipping fail-open retest for ${job.name} - ${failureCount} consecutive failures`);
        }
    }
}

// ========================================
// Utility Helpers
// ========================================
function createElement(tag, className, textContent, attributes = {}) {
    const el = document.createElement(tag);
    if (className) el.className = className;
    if (textContent) el.textContent = textContent;
    Object.entries(attributes).forEach(([key, value]) => el[key] = value);
    return el;
}

function extractJobNames(section) {
    return Array.from(section.querySelectorAll('.job-item'))
        .map(item => item.querySelector('.job-name').textContent.match(/❌ (.+?) \(/)?.[1])
        .filter(Boolean);
}

function getAge(createdAt) {
    const created = new Date(createdAt);
    const now = new Date();
    const diffDays = Math.floor((now - created) / (1000 * 60 * 60 * 24));
    if (diffDays === 0) return 'today';
    if (diffDays === 1) return '1 day old';
    return `${diffDays} days old`;
}

function isJobRetesting(owner, repo, number, jobName) {
    const jobKey = `${owner}/${repo}/${number}/${jobName}`;
    return retestedJobs.has(jobKey);
}

function renderPermafailIcon(jobElement, reason, fullResult = null) {
    const jobHeader = jobElement.querySelector('.job-name') || jobElement;

    // Remove existing icon if present
    const existing = jobElement.querySelector('.permafail-icon');
    if (existing) existing.remove();

    // Add dumpster fire icon
    const icon = document.createElement('img');
    icon.src = '/static/dumpster-fire.svg';
    icon.className = 'permafail-icon';
    icon.alt = 'Permafail detected';
    icon.title = 'Click to view permafail details';
    icon.onclick = () => showPermafailModal(reason, true, fullResult);
    jobHeader.appendChild(icon);

    // Disable retest button
    const retestBtn = jobElement.querySelector('.job-actions button.btn:not(.btn-secondary)');
    if (retestBtn) {
        retestBtn.disabled = true;
    }
}

function renderNonPermafailInfo(jobElement, reason, fullResult = null) {
    const jobHeader = jobElement.querySelector('.job-name') || jobElement;

    // Remove existing info icon if present
    const existing = jobElement.querySelector('.analysis-info-icon');
    if (existing) existing.remove();

    // Add info icon with badge - more prominent than just emoji
    const iconContainer = document.createElement('span');
    iconContainer.className = 'analysis-info-icon';
    iconContainer.tabIndex = 0;
    iconContainer.setAttribute('role', 'button');
    iconContainer.setAttribute('aria-label', 'View analysis reasoning');

    const checkmark = document.createElement('span');
    checkmark.className = 'analysis-checkmark';
    checkmark.textContent = '✓';

    const label = document.createElement('span');
    label.className = 'analysis-label';
    label.textContent = 'Analyzed';

    iconContainer.appendChild(checkmark);
    iconContainer.appendChild(label);

    // Click handler
    iconContainer.onclick = () => showPermafailModal(reason, false, fullResult);

    // Keyboard accessibility
    iconContainer.addEventListener('keydown', (event) => {
        if (event.key === 'Enter' || event.key === ' ') {
            event.preventDefault();
            showPermafailModal(reason, false, fullResult);
        }
    });

    jobHeader.appendChild(iconContainer);
}

function showPermafailModal(reason, isPermafail = true, fullResult = null) {
    // Create modal if it doesn't exist
    let modal = document.getElementById('permafail-modal');
    if (!modal) {
        modal = document.createElement('div');
        modal.id = 'permafail-modal';
        modal.className = 'permafail-modal';
        modal.innerHTML = `
            <div class="permafail-modal-content">
                <div class="permafail-modal-header">
                    <h3 id="permafail-modal-title">
                        <img src="/static/dumpster-fire.svg" width="24" height="24" alt="" id="permafail-modal-icon">
                        <span id="permafail-modal-title-text">Permafail Detected</span>
                    </h3>
                    <button class="permafail-modal-close">&times;</button>
                </div>
                <div class="permafail-modal-body"></div>
            </div>
        `;
        document.body.appendChild(modal);

        // Close when clicking X or outside modal
        const closeModal = () => {
            modal.style.display = 'none';
            document.removeEventListener('keydown', handleEscape);
        };

        const handleEscape = (e) => {
            if (e.key === 'Escape') {
                closeModal();
            }
        };

        modal.querySelector('.permafail-modal-close').onclick = closeModal;
        modal.onclick = (e) => {
            if (e.target === modal) {
                closeModal();
            }
        };
    }

    // Update modal title and icon based on type
    const titleText = modal.querySelector('#permafail-modal-title-text');
    const icon = modal.querySelector('#permafail-modal-icon');
    const header = modal.querySelector('.permafail-modal-header h3');

    if (isPermafail) {
        titleText.textContent = 'Permafail Detected';
        icon.style.display = 'inline';
        header.style.color = '#dc3545';
    } else {
        titleText.textContent = 'Analysis Result';
        icon.style.display = 'none';
        header.style.color = '#28a745';
    }

    // Update modal content and show
    const bodyElement = modal.querySelector('.permafail-modal-body');

    if (fullResult) {
        const displayReason = reason || "No analysis details available";

        // Extract terminal output if available, otherwise use the result object
        let jsonDisplay;
        if (fullResult._terminalOutput) {
            // Use raw terminal output which contains the original analyzer JSON
            jsonDisplay = fullResult._terminalOutput;
        } else {
            // Fallback to formatted result object
            jsonDisplay = JSON.stringify(fullResult, null, 2);
        }

        bodyElement.innerHTML = `
            <div style="margin-bottom: 16px;">
                <strong>Summary:</strong><br>
                ${displayReason}
            </div>
            <div>
                <strong>Full Analysis Result:</strong>
                <pre style="background: #f5f5f5; padding: 12px; border-radius: 4px; overflow-x: auto; max-height: 400px; white-space: pre-wrap;">${jsonDisplay}</pre>
            </div>
        `;
    } else {
        // Fallback to reason only (defensive fallback for blank reason)
        const displayReason = reason || "No analysis details available";
        bodyElement.textContent = displayReason;
    }

    modal.style.display = 'block';

    // Add escape key listener
    const handleEscape = (e) => {
        if (e.key === 'Escape' && modal.style.display === 'block') {
            modal.style.display = 'none';
            document.removeEventListener('keydown', handleEscape);
        }
    };
    document.addEventListener('keydown', handleEscape);
}

function clearPermafailUI(jobElement, jobKey) {
    // Remove icon
    const icon = jobElement.querySelector('.permafail-icon');
    if (icon) icon.remove();

    // Remove warning
    const warning = jobElement.querySelector('.permafail-warning');
    if (warning) warning.remove();

    // Remove analysis info badge (for non-permafail cached results)
    const analysisIcon = jobElement.querySelector('.analysis-info-icon');
    if (analysisIcon) analysisIcon.remove();

    // Re-enable retest button
    const retestBtn = jobElement.querySelector('.job-actions button.btn:not(.btn-secondary)');
    if (retestBtn) {
        retestBtn.disabled = false;
    }

    // Re-enable and restore "Check for Permafail" button
    const checkBtn = jobElement.querySelector('.check-permafail-btn');
    if (checkBtn) {
        checkBtn.style.display = '';
        checkBtn.disabled = false;
        checkBtn.textContent = 'Check for Permafail';
    }

    // Update state
    permafailJobs.delete(jobKey);
}

async function loadCachedPermafailResults(list, failedJobs) {
    if (failedJobs.length === 0) return;

    // Build mapping from job name to job data and URLs
    const jobsByKey = new Map();
    const urlToJobKey = new Map();
    const allUrls = [];

    // Find all job elements and build mappings
    const jobElements = Array.from(list.querySelectorAll('.job-item'));

    failedJobs.forEach(job => {
        // Find the corresponding DOM element for this job
        const jobElement = jobElements.find(el => el.dataset.jobName === job.name);
        if (!jobElement) return;

        const { owner, repo, pr, jobName } = jobElement.dataset;
        const jobKey = `${owner}/${repo}/${pr}/${jobName}`;
        const urls = job.urls || [];

        jobsByKey.set(jobKey, {
            jobElement,
            urls,
            resultsByUrl: new Map()
        });

        urls.forEach(url => {
            urlToJobKey.set(url, jobKey);
            allUrls.push(url);
        });
    });

    if (allUrls.length === 0) return;

    try {
        // Fetch cached results from database
        const response = await fetch(`/api/jobs/status?job_urls=${encodeURIComponent(JSON.stringify(allUrls))}`);
        if (!response.ok) {
            console.error('Failed to load cached permafail results:', response.status);
            return;
        }

        const status = await response.json();

        // Map results back to jobs
        for (const [url, result] of Object.entries(status)) {
            const jobKey = urlToJobKey.get(url);
            if (!jobKey) continue;

            const jobData = jobsByKey.get(jobKey);
            if (!jobData) continue;

            jobData.resultsByUrl.set(url, result);
        }

        // Apply results to UI for each job
        for (const [jobKey, jobData] of jobsByKey.entries()) {
            const { jobElement, urls, resultsByUrl } = jobData;

            // Categorize results
            const permafailUrls = [];
            const nonPermafailUrls = [];

            for (const url of urls) {
                const result = resultsByUrl.get(url);
                if (!result) continue;

                // Override means cleared - don't show as permafail or non-permafail cached
                if (result.override) continue;

                if (result.permafail) {
                    permafailUrls.push({ url, result });
                } else {
                    nonPermafailUrls.push({ url, result });
                }
            }

            // Permafail takes precedence - if ANY URL is permafail (not overridden), show permafail
            if (permafailUrls.length > 0) {
                const first = permafailUrls[0];
                renderPermafailIcon(jobElement, first.result.reason, first.result);
                setPermafailJobState(jobKey, first.result, permafailUrls.map(p => p.url));

                const checkBtn = jobElement.querySelector('.check-permafail-btn');
                if (checkBtn) {
                    checkBtn.style.display = 'none';
                }
            }
            // All URLs must have non-overridden non-permafail cached results - show analyzed badge
            else {
                const allNonOverriddenNonPermafail = urls.every(url => {
                    const result = resultsByUrl.get(url);
                    return result && !result.override && !result.permafail;
                });

                if (urls.length > 0 && allNonOverriddenNonPermafail) {
                    const first = nonPermafailUrls[0];
                    if (first) {
                        renderNonPermafailInfo(jobElement, first.result.reason, first.result);
                        setPermafailJobState(jobKey, first.result, urls);

                        const checkBtn = jobElement.querySelector('.check-permafail-btn');
                        if (checkBtn) {
                            checkBtn.style.display = 'none';
                        }
                    }
                }
            }
        }
    } catch (error) {
        console.error('Error loading cached permafail results:', error);
    }
}

// ========================================
// Context Menu
// ========================================
function showContextMenu(event, jobElement, jobKey) {
    event.preventDefault();

    const menu = document.getElementById('contextMenu');
    const jobUrls = JSON.parse(jobElement.dataset.jobUrls || '[]');

    // Only show menu if job has 2+ consecutive failures (analyzable)
    if (jobUrls.length < 2) {
        return;
    }

    contextMenuTarget = { jobElement, jobKey };

    // Show/hide menu items based on permafail status
    const clearItem = document.getElementById('clearPermafailItem');
    const reanalyzeItem = document.getElementById('forceReanalyzeItem');

    if (permafailJobs.has(jobKey)) {
        clearItem.style.display = 'block';
        reanalyzeItem.style.display = 'block';
    } else {
        clearItem.style.display = 'none';
        reanalyzeItem.style.display = 'block';
    }

    // Position menu at click location
    menu.style.left = event.pageX + 'px';
    menu.style.top = event.pageY + 'px';
    menu.style.display = 'block';
}

function hideContextMenu() {
    const menu = document.getElementById('contextMenu');
    menu.style.display = 'none';
    contextMenuTarget = null;
}

async function handleClearPermafail() {
    if (!contextMenuTarget) return;

    const { jobElement, jobKey } = contextMenuTarget;

    // Collect ALL URLs for this job from multiple sources
    const urlsFromElement = JSON.parse(jobElement.dataset.jobUrls || '[]');
    const permafailData = permafailJobs.get(jobKey);
    const urlsFromMap = permafailData?.job_urls || [];

    // Combine and deduplicate
    const allUrls = [...new Set([...urlsFromElement, ...urlsFromMap])];

    if (allUrls.length === 0) {
        console.error('No job URLs found for clearing permafail');
        hideContextMenu();
        return;
    }

    try {
        // Clear override for all URLs
        const clearPromises = allUrls.map(url =>
            fetch('/api/jobs/override', {
                method: 'POST',
                headers: { 'Content-Type': 'application/json' },
                body: JSON.stringify({ job_url: url })
            })
        );

        const results = await Promise.allSettled(clearPromises);
        const succeeded = results.filter(r => r.status === 'fulfilled' && r.value.ok);
        const failed = results.filter(r => r.status === 'rejected' || (r.status === 'fulfilled' && !r.value.ok));

        if (succeeded.length > 0) {
            clearPermafailUI(jobElement, jobKey);
        }

        if (failed.length === 0) {
            showToast(`Permafail cleared for ${allUrls.length} URL(s)`, 'success');
        } else if (succeeded.length > 0) {
            showToast(`Cleared ${succeeded.length}/${allUrls.length} URL(s)`, 'warning');
        } else {
            showToast(`Failed to clear all ${allUrls.length} URL(s)`, 'error');
        }
    } catch (error) {
        console.error('Failed to clear permafail:', error);
        showToast('Failed to clear permafail: ' + error.message, 'error');
    }

    hideContextMenu();
}

async function handleForceReanalyze() {
    if (!contextMenuTarget) return;

    const { jobElement, jobKey } = contextMenuTarget;
    const jobUrls = JSON.parse(jobElement.dataset.jobUrls || '[]');

    if (!jobUrls || jobUrls.length === 0) {
        console.error('No job URLs found on element');
        hideContextMenu();
        return;
    }

    hideContextMenu();

    // Declare button reference outside try block for access in catch
    let checkPermafailBtn = null;

    try {
        // Delete cached analysis for all URLs
        showToast('Deleting cached analysis...', 'info');

        const deleteResponse = await fetch('/api/jobs/delete-cache', {
            method: 'POST',
            headers: { 'Content-Type': 'application/json' },
            body: JSON.stringify({ job_urls: jobUrls })
        });

        if (!deleteResponse.ok) {
            const error = await deleteResponse.json();
            showToast('Failed to delete cache: ' + (error.error || 'Unknown error'), 'error');
            return;
        }

        const deleteResult = await deleteResponse.json();
        console.log(`Deleted ${deleteResult.deleted_count} cached record(s)`);

        // Clear permafail UI
        clearPermafailUI(jobElement, jobKey);

        // Find and update button to show analyzing state (after clearing UI)
        checkPermafailBtn = jobElement.querySelector('.check-permafail-btn');
        if (checkPermafailBtn) {
            checkPermafailBtn.disabled = true;
            checkPermafailBtn.textContent = 'Analyzing...';
            checkPermafailBtn.style.display = 'inline-block';
        } else {
            console.warn('Check permafail button not found for job:', jobKey);
        }

        // Trigger fresh streaming analysis
        showToast('Starting fresh analysis...', 'info');

        const owner = jobElement.dataset.owner;
        const repo = jobElement.dataset.repo;
        const pr = jobElement.dataset.pr;
        const jobName = jobElement.dataset.jobName;

        const result = await analyzeWithStreaming(
            `${owner}/${repo}#${pr}`,
            `${owner}/${repo}`,
            jobName,
            jobUrls.slice(0, 10)
        );

        // Check for analysis error
        if (result.error) {
            showToast(`Fresh analysis failed: ${result.reason}`, 'error');
            if (checkPermafailBtn) {
                checkPermafailBtn.textContent = 'Analysis failed';
                setTimeout(() => {
                    checkPermafailBtn.textContent = 'Check for Permafail';
                    checkPermafailBtn.disabled = false;
                }, 2000);
            }
            return;
        }

        if (result.permafail) {
            // Mark as permafail with fresh analysis
            renderPermafailIcon(jobElement, result.reason, result);
            setPermafailJobState(jobKey, result, jobUrls.slice(0, 10));
            if (checkPermafailBtn) {
                checkPermafailBtn.disabled = true;
                checkPermafailBtn.textContent = 'Permafail (confirmed)';
            }
            showToast('Fresh analysis: Permafail detected - ' + result.reason, 'error');
        } else {
            // No permafail detected - store result and show info icon
            setPermafailJobState(jobKey, result, jobUrls.slice(0, 10));
            renderNonPermafailInfo(jobElement, result.reason, result);
            if (checkPermafailBtn) {
                checkPermafailBtn.textContent = 'No permafail detected';
                checkPermafailBtn.disabled = false;
                setTimeout(() => {
                    checkPermafailBtn.textContent = 'Check for Permafail';
                }, 2000);
            }
            showToast('Fresh analysis: No permafail detected - safe to retest', 'success');
        }
    } catch (error) {
        console.error('Force re-analyze failed:', error);
        if (checkPermafailBtn) {
            checkPermafailBtn.textContent = 'Check Failed';
            setTimeout(() => {
                checkPermafailBtn.textContent = 'Check for Permafail';
                checkPermafailBtn.disabled = false;
            }, 2000);
        }
        showToast('Force re-analyze failed: ' + error.message, 'error');
    }
}

function attachJobCardEvents(jobElement, jobKey) {
    // Add right-click handler
    jobElement.addEventListener('contextmenu', (e) => {
        showContextMenu(e, jobElement, jobKey);
    });
}

// ========================================
// Search & PR Rendering
// ========================================
async function executeSearch(query, append = false) {
    if (!append) {
        showLoading('Searching PRs...');
    }

    try {
        const response = await fetch('/api/search', {
            method: 'POST',
            headers: { 'Content-Type': 'application/json' },
            body: JSON.stringify({ query, page: currentPage, per_page: 30 })
        });

        const data = await response.json();

        if (data.error) {
            showToast(data.error, 'error');
            hideLoading();
            return;
        }

        if (append) {
            currentPRs = [...currentPRs, ...data.prs];
        } else {
            currentPRs = data.prs;
        }
        totalResults = data.total;

        hideLoading();
        renderPRCards(data.prs, append);
        updateLoadMoreButton();
    } catch (error) {
        console.error('Search failed:', error);
        showToast('Search failed: ' + error.message, 'error');
        hideLoading();
    }
}

function renderPRCards(prs, append = false) {
    if (!append && prs.length === 0) {
        DOM.prContainer.innerHTML = '<div class="loading">No PRs found</div>';
        return;
    }

    prs.forEach(pr => {
        const card = createPRCard(pr);
        DOM.prContainer.appendChild(card);
        loadPRJobs(pr.owner, pr.repo, pr.number, card);
    });
}

function updateLoadMoreButton() {
    const currentCount = currentPRs.length;
    const hasMore = currentCount < totalResults;
    const remaining = totalResults - currentCount;

    DOM.loadMoreText.textContent = `showing ${currentCount} of ${totalResults} (${remaining} more)`;

    if (hasMore) {
        DOM.loadMoreBtn.classList.remove('hidden');
    } else {
        DOM.loadMoreBtn.classList.add('hidden');
    }
}

// ========================================
// DOM Helpers - PR Card Creation
// ========================================
function createPRCard(pr) {
    const card = createElement('div', 'pr-card');
    card.id = `pr-${pr.owner}-${pr.repo}-${pr.number}`;

    // PR Header
    const prHeader = createElement('div', 'pr-header');
    const prTitle = createElement('div', 'pr-title');

    const prLink = createElement('a', '', `#${pr.number}`, {
        href: `https://github.com/${pr.owner}/${pr.repo}/pull/${pr.number}`,
        target: '_blank'
    });
    prLink.style.color = 'var(--primary)';
    prLink.style.textDecoration = 'none';
    prLink.style.fontWeight = 'bold';

    prTitle.appendChild(prLink);
    prTitle.appendChild(document.createTextNode(` - ${pr.title}`));

    const prMeta = createElement('div', 'pr-meta', `${pr.owner}/${pr.repo} • ${pr.author} • ${getAge(pr.created_at)}`);

    prHeader.appendChild(prTitle);
    prHeader.appendChild(prMeta);

    // Auto-retest toggle
    const prKey = `${pr.owner}/${pr.repo}/${pr.number}`;
    const autoRetestControl = createElement('div', 'auto-retest-control');
    const toggleLabel = createElement('label');
    const toggleCheckbox = createElement('input', 'auto-retest-toggle');
    toggleCheckbox.type = 'checkbox';
    toggleCheckbox.dataset.prKey = prKey;
    toggleCheckbox.checked = autoRetestEnabled.get(prKey) || false;

    toggleLabel.appendChild(toggleCheckbox);
    const monitor = monitorAttribution.get(prKey) || {};
    toggleLabel.appendChild(createElement('span', '', monitorSwitchStatus('Auto-retest', 'enabled', monitor)));
    autoRetestControl.appendChild(toggleLabel);

    // Failure limit: retesting stops once a job hits this many failures in a row
    const thresholdLabel = createElement('label', 'failure-threshold-label');
    thresholdLabel.appendChild(document.createTextNode('Stop after '));
    const thresholdInput = createElement('input', 'failure-threshold-input');
    thresholdInput.type = 'number';
    thresholdInput.min = MIN_FAILURE_THRESHOLD;
    thresholdInput.max = MAX_FAILURE_THRESHOLD;
    thresholdInput.step = 1;
    thresholdInput.value = getFailureThreshold(prKey);
    thresholdInput.dataset.prKey = prKey;
    thresholdInput.title = 'Consecutive failures that stop auto-retest for a job';
    thresholdLabel.appendChild(thresholdInput);
    thresholdLabel.appendChild(document.createTextNode(' consecutive failures'));
    autoRetestControl.appendChild(thresholdLabel);

    // AI switch: at the limit, either analyze for permafail or just stop
    const aiLabel = createElement('label');
    const aiCheckbox = createElement('input', 'ai-analysis-toggle');
    aiCheckbox.type = 'checkbox';
    aiCheckbox.dataset.prKey = prKey;
    aiCheckbox.checked = isAiAnalysisEnabled(prKey);
    aiLabel.title = 'At the limit, run permafail analysis: retesting continues '
        + 'when the failure is not a permafail, and stops when it is. '
        + 'Off means retesting just stops at the limit.';
    aiLabel.appendChild(aiCheckbox);
    aiLabel.appendChild(createElement('span', '', monitorSwitchStatus('AI permafail', 'ai_enabled', monitor)));
    autoRetestControl.appendChild(aiLabel);

    // Job sections container
    const jobSectionsContainer = createElement('div', 'job-sections-container');
    jobSectionsContainer.appendChild(createJobSectionPlaceholder('e2e', pr.owner, pr.repo, pr.number));
    jobSectionsContainer.appendChild(createJobSectionPlaceholder('payload', pr.owner, pr.repo, pr.number));

    card.appendChild(prHeader);
    card.appendChild(autoRetestControl);
    card.appendChild(jobSectionsContainer);

    return card;
}

function createJobSectionPlaceholder(type, owner, repo, number) {
    const section = createElement('div', 'job-section');
    section.id = `${type}-${owner}-${repo}-${number}`;

    const header = createElement('div', 'job-section-header', `▶ ${type.toUpperCase()} Jobs (loading...)`);
    const list = createElement('div', 'job-list');

    section.appendChild(header);
    section.appendChild(list);

    return section;
}

// ========================================
// Job Loading & Rendering
// ========================================
async function loadPRJobs(owner, repo, number, cardElement) {
    try {
        // Load permafails first to populate the Map before rendering
        await loadPRPermafails(owner, repo, number);

        const response = await fetch(`/api/pr/${owner}/${repo}/${number}`);
        const data = await response.json();
        updateCardWithJobs(cardElement, data, owner, repo, number);
    } catch (error) {
        showCardError(cardElement, error.message);
    }
}

function updateCardWithJobs(cardElement, data, owner, repo, number) {
    renderJobSection(cardElement, `e2e-${owner}-${repo}-${number}`, data.e2e, owner, repo, number, 'E2E', 'e2e');
    renderJobSection(cardElement, `payload-${owner}-${repo}-${number}`, data.payload, owner, repo, number, 'Payload', 'payload');
}

async function renderJobSection(cardElement, sectionId, jobData, owner, repo, number, displayType, jobType) {
    const section = cardElement.querySelector(`#${sectionId}`);
    const header = section.querySelector('.job-section-header');
    const list = section.querySelector('.job-list');

    // Backend script failures must be visible, not rendered as a healthy
    // "0 failed | 0 running" (a missing tool in the container once looked
    // like all-green PRs this way)
    if (jobData.error) {
        header.textContent = `▶ ${displayType} Jobs (⚠️ fetch failed)`;
        header.classList.add('job-section-error');
        const newHeader = header.cloneNode(true);
        header.parentNode.replaceChild(newHeader, header);
        newHeader.addEventListener('click', () => list.classList.toggle('expanded'));

        list.innerHTML = '';
        const details = jobData.stderr ? `${jobData.error}: ${jobData.stderr}` : String(jobData.error);
        list.appendChild(createElement('div', 'job-fetch-error',
            `⚠️ Failed to fetch ${displayType} jobs: ${details}`));
        list.classList.add('expanded');
        return;
    }

    // Filter jobs (remove ones that are now running after retest)
    let failed = (jobData.failed || []).filter(job => {
        const jobKey = `${owner}/${repo}/${number}/${job.name}`;

        // Check if this job is now running (from either manual or auto-retest)
        const isRunning = (jobData.running || []).some(r => r.name === job.name);
        if (isRunning) {
            // Clean up tracking if this was a manually retested job
            const retestInfo = retestedJobs.get(jobKey);
            if (retestInfo) {
                clearInterval(retestInfo.pollInterval);
                retestedJobs.delete(jobKey);
            }
            // Don't show in failed list if it's running
            return false;
        }

        return true;
    });

    const running = jobData.running || [];

    // Update header (clear any error styling left by a previous failed fetch
    // that has since recovered; the class survives the clone below otherwise)
    header.classList.remove('job-section-error');
    header.textContent = `▶ ${displayType} Jobs (${failed.length} failed | ${running.length} running)`;

    // Add toggle listener
    const newHeader = header.cloneNode(true);
    header.parentNode.replaceChild(newHeader, header);
    newHeader.addEventListener('click', () => list.classList.toggle('expanded'));

    // Render jobs
    list.innerHTML = '';

    if (failed.length > 0) {
        const activeRetestCount = renderJobItems(list, failed, owner, repo, number, jobType);
        list.appendChild(createRetestAllButton(owner, repo, number, displayType, jobType, activeRetestCount));

        // Load cached permafail results after rendering
        await loadCachedPermafailResults(list, failed);
    } else {
        list.appendChild(createElement('div', '', '✅ No failed jobs', { style: 'padding: 0.5rem;' }));
    }
}

function renderJobItems(list, failedJobs, owner, repo, number, jobType) {
    let activeRetestCount = 0;

    failedJobs.forEach(job => {
        const jobItem = createElement('div', 'job-item');
        const jobName = createJobNameWithLinks(job);
        const jobActions = createElement('div', 'job-actions');

        const retestBtn = createRetestButton(job, owner, repo, number, jobType);
        const analyzeBtn = createAnalyzeButton();
        const checkPermafailBtn = createCheckPermafailButton(job, owner, repo, number);

        if (!retestBtn.disabled) activeRetestCount++;

        jobActions.appendChild(retestBtn);
        jobActions.appendChild(analyzeBtn);
        jobActions.appendChild(checkPermafailBtn);
        jobItem.appendChild(jobActions);
        jobItem.appendChild(jobName);

        // Store job URL and job data for permafail checking
        if (job.urls && job.urls.length > 0) {
            jobItem.dataset.jobUrl = job.urls[0];
        }
        jobItem.dataset.jobName = job.name;
        jobItem.dataset.jobUrls = JSON.stringify(job.urls || []);
        jobItem.dataset.owner = owner;
        jobItem.dataset.repo = repo;
        jobItem.dataset.pr = number;

        const jobKey = `${owner}/${repo}/${number}/${job.name}`;
        attachJobCardEvents(jobItem, jobKey);

        // Apply cached permafail state from Map if present
        const permafailStatus = permafailJobs.get(jobKey);
        if (permafailStatus && permafailStatus.permafail && !permafailStatus.override) {
            renderPermafailIcon(jobItem, permafailStatus.reason, permafailStatus);
            // Disable "Check for Permafail" button since we already know it's permafail
            const checkBtn = jobItem.querySelector('.check-permafail-btn');
            if (checkBtn) {
                checkBtn.disabled = true;
                checkBtn.textContent = 'Permafail (cached)';
            }
        }

        // Re-apply the stop marker for jobs parked at the failure limit
        const limitCount = retestLimitJobs.get(jobKey);
        if (limitCount !== undefined) {
            renderRetestLimitBadge(jobItem, limitCount, getFailureThreshold(`${owner}/${repo}/${number}`));
        }

        list.appendChild(jobItem);
    });

    return activeRetestCount;
}

function createJobNameWithLinks(job) {
    const jobName = createElement('div', 'job-name');

    // Add job name prefix
    jobName.appendChild(document.createTextNode(`❌ ${job.name} (`));

    // Create clickable links for each consecutive failure
    if (job.urls && job.urls.length > 0) {
        job.urls.forEach((url, index) => {
            if (index > 0) {
                jobName.appendChild(document.createTextNode(','));
            }

            const link = createElement('a', 'failure-link', (index + 1).toString(), {
                href: url,
                target: '_blank'
            });
            link.style.color = 'var(--primary)';
            link.style.textDecoration = 'underline';
            link.style.marginLeft = index === 0 ? '0' : '2px';
            link.style.marginRight = '2px';

            jobName.appendChild(link);
        });

        jobName.appendChild(document.createTextNode(' consecutive)'));
    } else {
        // Fallback if no URLs (shouldn't happen with new scripts)
        jobName.appendChild(document.createTextNode(`${job.consecutive} consecutive)`));
    }

    return jobName;
}

function createRetestButton(job, owner, repo, number, jobType) {
    const btn = createElement('button', 'btn');

    if (isJobRetesting(owner, repo, number, job.name)) {
        btn.textContent = '⏳ Retesting...';
        btn.disabled = true;
    } else {
        btn.textContent = 'Retest';
        btn.addEventListener('click', (e) => {
            e.target.textContent = '⏳ Retesting...';
            e.target.disabled = true;
            retestJob(owner, repo, number, [job.name], jobType);
        });
    }

    return btn;
}

function createAnalyzeButton() {
    const btn = createElement('button', 'btn btn-secondary', 'Analyze');
    btn.disabled = true;
    return btn;
}

function createCheckPermafailButton(job, owner, repo, number) {
    const btn = createElement('button', 'btn btn-secondary check-permafail-btn', 'Check for Permafail');

    // Show button only once the job reached this PR's failure limit
    const consecutiveFailures = job.urls?.length || job.consecutive || 0;
    if (consecutiveFailures < getFailureThreshold(`${owner}/${repo}/${number}`)) {
        btn.style.display = 'none';
    }

    // Check if job already has permafail status (will be updated by loadCachedPermafailResults)
    // Don't disable here - let the cache loading handle it

    return btn;
}

function createRetestAllButton(owner, repo, number, displayType, jobType, activeRetestCount) {
    const btn = createElement('button', 'btn');

    if (activeRetestCount === 0) {
        btn.textContent = `Retest All ${displayType} (all retesting...)`;
        btn.disabled = true;
    } else {
        btn.textContent = `Retest All ${displayType}`;
        btn.addEventListener('click', (e) => retestAllJobs(owner, repo, number, jobType, e));
    }

    return btn;
}

// ========================================
// Permafail Detection
// ========================================
async function handleFailedJob(job, consecutiveFailures, owner, repo, pr) {
    if (serverMonitors) return;
    const prKey = `${owner}/${repo}/${pr}`;
    const jobKey = `${prKey}/${job.name}`;
    const failureThreshold = getFailureThreshold(prKey);

    if (consecutiveFailures < failureThreshold) {
        // Below the limit: would auto-retest immediately (future enhancement)
        return;
    }

    if (!isAiAnalysisEnabled(prKey)) {
        // AI analysis is off for this PR: never spend an analysis run
        return;
    }

    if (consecutiveFailures === failureThreshold) {
        if (monitorAttribution.get(prKey)?.ai_can_run_here === false) return;
        // Limit reached: check for permafail
        const jobUrls = job.urls || [];

        if (jobUrls.length < failureThreshold) {
            // Not enough data, would allow retest (future enhancement)
            return;
        }

        // Trigger analysis
        try {
            const response = await fetch('/api/jobs/analyze', {
                method: 'POST',
                headers: { 'Content-Type': 'application/json' },
                body: JSON.stringify({
                    pr: `${owner}/${repo}#${pr}`,
                    repo: `${owner}/${repo}`,
                    job_name: job.name,
                    automatic: true,
                    job_urls: jobUrls.slice(0, 10)  // Send up to 10 URLs for pattern detection
                })
            });

            if (!response.ok) {
                console.error('Permafail analysis request failed:', response.status, response.statusText);
                return; // Fail open: allow retest
            }

            const result = await response.json();

            // Check for analysis error
            if (result.error) {
                showToast(`Analysis failed: ${result.reason}`, 'error');
                return; // Fail open - don't set permafail, leave retest enabled
            }

            if (result.permafail) {
                // Mark as permafail, disable retest
                const jobElement = document.querySelector(`[data-job-url="${jobUrls[0]}"]`);
                if (jobElement) {
                    renderPermafailIcon(jobElement, result.reason, result);
                    setPermafailJobState(jobKey, result, jobUrls.slice(0, 10));
                }
                return; // Don't retest
            }
        } catch (error) {
            console.error('Permafail analysis failed:', error);
            // Fail open: allow retest
        }

        // Not a permafail, continue retesting (future enhancement)
    }
}

async function manualPermafailCheck(jobElement, buttonElement) {
    // Disable button and show loading state
    buttonElement.disabled = true;
    buttonElement.textContent = 'Checking...';

    // Extract job data from element
    const jobName = jobElement.dataset.jobName;
    const jobUrls = JSON.parse(jobElement.dataset.jobUrls || '[]');
    const owner = jobElement.dataset.owner;
    const repo = jobElement.dataset.repo;
    const pr = jobElement.dataset.pr;

    if (!jobName || !owner || !repo || !pr) {
        console.error('Missing job data on element:', jobElement);
        buttonElement.textContent = 'Error: Missing data';
        setTimeout(() => {
            buttonElement.textContent = 'Check for Permafail';
            buttonElement.disabled = false;
        }, 2000);
        return;
    }

    if (jobUrls.length < 2) {
        buttonElement.textContent = 'Not enough failures';
        setTimeout(() => {
            buttonElement.textContent = 'Check for Permafail';
            buttonElement.disabled = false;
        }, 2000);
        return;
    }

    const jobKey = `${owner}/${repo}/${pr}/${jobName}`;

    try {
        // First check if we already have cached results for ANY of the URLs
        const statusResponse = await fetch(`/api/jobs/status?job_urls=${encodeURIComponent(JSON.stringify(jobUrls))}`);
        if (statusResponse.ok) {
            const statusData = await statusResponse.json();

            // Check if ANY URL has a cached permafail result
            const permafailUrl = jobUrls.find(url => {
                const result = statusData[url];
                return result && result.permafail && !result.override;
            });

            if (permafailUrl) {
                // We have a cached permafail result - use it
                const cachedResult = statusData[permafailUrl];
                renderPermafailIcon(jobElement, cachedResult.reason, cachedResult);
                // Collect all URLs that have cached permafail results
                const permafailUrls = jobUrls.filter(url => {
                    const result = statusData[url];
                    return result && result.permafail && !result.override;
                });
                setPermafailJobState(jobKey, cachedResult, permafailUrls);
                buttonElement.style.display = 'none';
                showToast('Using cached permafail result', 'info');
                return;
            }

            // Check if ALL URLs have cached results and ALL are non-permafail
            const allCached = jobUrls.every(url => statusData[url]);
            const allNonPermafail = jobUrls.every(url => {
                const result = statusData[url];
                return result && !result.permafail;
            });

            if (allCached && allNonPermafail) {
                // All URLs cached and all non-permafail - show it with info icon
                const cachedResult = statusData[jobUrls[0]];
                setPermafailJobState(jobKey, cachedResult, jobUrls);
                renderNonPermafailInfo(jobElement, cachedResult.reason, cachedResult);
                buttonElement.style.display = 'none';
                showToast('No permafail detected (cached result)', 'success');
                return;
            }
        }

        // No cached result, run streaming analysis
        buttonElement.textContent = 'Analyzing...';
        const result = await analyzeWithStreaming(
            `${owner}/${repo}#${pr}`,
            `${owner}/${repo}`,
            jobName,
            jobUrls.slice(0, 10)  // Send up to 10 URLs for pattern detection
        );

        // Check for analysis error
        if (result.error) {
            const errorMsg = result.error || result.reason || 'Unknown error';
            showToast(`Analysis failed for ${jobName}: ${errorMsg}`, 'error', 10000);
            buttonElement.textContent = 'Analysis failed';
            setTimeout(() => {
                buttonElement.textContent = 'Check for Permafail';
                buttonElement.disabled = false;
            }, 3000);
            return; // Fail open - don't set permafail
        }

        if (result.permafail) {
            // Mark as permafail
            renderPermafailIcon(jobElement, result.reason, result);
            setPermafailJobState(jobKey, result, jobUrls.slice(0, 10));
            buttonElement.style.display = 'none';
            showToast('Permafail detected: ' + result.reason, 'error');
        } else {
            // No permafail detected - store result and show info icon
            setPermafailJobState(jobKey, result, jobUrls.slice(0, 10));
            renderNonPermafailInfo(jobElement, result.reason, result);
            buttonElement.style.display = 'none';
            showToast('No permafail detected - safe to retest', 'success');
        }
    } catch (error) {
        console.error('Manual permafail check failed:', error);
        buttonElement.textContent = 'Check Failed';
        setTimeout(() => {
            buttonElement.textContent = 'Check for Permafail';
            buttonElement.disabled = false;
        }, 2000);
        showToast('Permafail check failed: ' + error.message, 'error');
    }
}

// ========================================
// Retest Logic
// ========================================
async function retestJob(owner, repo, pr, jobs, type, skipTracking = false, auto = false) {
    try {
        const response = await fetch('/api/retest', {
            method: 'POST',
            headers: { 'Content-Type': 'application/json' },
            // pr arrives as a string from prKey.split('/') at most call sites
            body: JSON.stringify({ owner, repo, pr: Number(pr), jobs, type, auto })
        });

        const result = await response.json();

        if (result.error === 'auth_failed') {
            showAuthBanner('GitHub CLI not authenticated. Run: gh auth login');
            disableAllRetestButtons();
            return false;
        } else if (result.success) {
            showToast(`✅ Retest triggered for ${jobs.length} job(s)`, 'success');
            // Skip tracking for auto-retest (it has its own 30s polling)
            if (!skipTracking) {
                trackRetestedJobs(owner, repo, pr, jobs);
            }
            return true;
        } else {
            showToast(`❌ Error: ${result.error}`, 'error');
            return false;
        }
    } catch (error) {
        console.error('Retest failed:', error);
        showToast('Retest failed: ' + error.message, 'error');
        return false;
    }
}

async function retestAllJobs(owner, repo, pr, type, event) {
    const retestAllBtn = event?.target;
    if (retestAllBtn) {
        retestAllBtn.disabled = true;
        retestAllBtn.textContent = '⏳ Retesting all...';
    }

    const card = document.getElementById(`pr-${owner}-${repo}-${pr}`);
    const section = card.querySelector(`#${type}-${owner}-${repo}-${pr}`);
    const jobs = extractJobNames(section);

    // Disable all individual retest buttons
    const individualBtns = section.querySelectorAll('.job-item button.btn:not(.btn-secondary)');
    individualBtns.forEach(btn => {
        if (!btn.disabled) {
            btn.textContent = '⏳ Retesting...';
            btn.disabled = true;
        }
    });

    const result = await retestJob(owner, repo, pr, jobs, type);

    if (result === false) {
        // Re-enable buttons on failure
        if (retestAllBtn) {
            retestAllBtn.disabled = false;
            retestAllBtn.textContent = `Retest All ${type === 'e2e' ? 'E2E' : 'Payload'}`;
        }
        individualBtns.forEach(btn => {
            btn.disabled = false;
            btn.textContent = 'Retest';
        });
    }
}

function trackRetestedJobs(owner, repo, pr, jobs) {
    jobs.forEach(jobName => {
        const jobKey = `${owner}/${repo}/${pr}/${jobName}`;
        const startTime = Date.now();

        const pollInterval = setInterval(async () => {
            const elapsed = Date.now() - startTime;

            if (elapsed > MAX_POLL_TIME) {
                clearInterval(pollInterval);
                retestedJobs.delete(jobKey);
                return;
            }

            const card = document.getElementById(`pr-${owner}-${repo}-${pr}`);
            if (card) {
                // Load updated job data
                await loadPRJobs(owner, repo, pr, card);

                // Check if job is still failed with 3+ consecutive failures
                await checkForPermafail(owner, repo, pr, jobName);
            }
        }, POLL_INTERVAL);

        retestedJobs.set(jobKey, { startTime, pollInterval });
    });
}

async function checkForPermafail(owner, repo, pr, jobName) {
    try {
        // Fetch current job data
        const response = await fetch(`/api/pr/${owner}/${repo}/${pr}`);

        if (!response.ok) {
            console.error('Failed to fetch PR job data:', response.status, response.statusText);
            return;
        }

        const data = await response.json();

        // Check both e2e and payload jobs
        const allFailedJobs = [...(data.e2e?.failed || []), ...(data.payload?.failed || [])];
        const job = allFailedJobs.find(j => j.name === jobName);

        if (job && job.consecutive >= getFailureThreshold(`${owner}/${repo}/${pr}`)) {
            // Job is still failed at or past the limit - check for permafail
            await handleFailedJob(job, job.consecutive, owner, repo, pr);
        }
    } catch (error) {
        console.error('Failed to check for permafail:', error);
    }
}

function disableAllRetestButtons() {
    document.querySelectorAll('button').forEach(btn => {
        if (btn.textContent.includes('Retest')) {
            btn.disabled = true;
        }
    });
}

// ========================================
// UI Feedback
// ========================================
// Track active toasts by ID for updates
const activeToasts = new Map();
let nextToastId = 1;

function showToast(message, type = 'success', duration = 5000) {
    // If duration is 0, make it persistent (no auto-remove)
    // Returns toast ID for updating

    // Deduplicate: skip if an identical toast is already visible
    for (const toast of activeToasts.values()) {
        if (toast.textContent === message) return;
    }

    const toastId = nextToastId++;
    const toast = createElement('div', `toast ${type}`, message);
    toast.dataset.toastId = toastId;
    DOM.toastContainer.appendChild(toast);

    activeToasts.set(toastId, toast);

    if (duration > 0) {
        setTimeout(() => {
            toast.remove();
            activeToasts.delete(toastId);
        }, duration);
    }

    return toastId;
}

function updateToast(toastId, message) {
    const toast = activeToasts.get(toastId);
    if (toast) {
        toast.textContent = message;
    }
    return toastId;
}

function removeToast(toastId) {
    const toast = activeToasts.get(toastId);
    if (toast) {
        toast.remove();
        activeToasts.delete(toastId);
    }
}

function showLoading(message) {
    DOM.prContainer.innerHTML = `<div class="loading">${message}</div>`;
}

function hideLoading() {
    const loading = DOM.prContainer.querySelector('.loading');
    if (loading?.textContent.includes('Searching')) {
        loading.remove();
    }
}

function showAuthBanner(message) {
    DOM.authBanner.textContent = '⚠️ ' + message;
    DOM.authBanner.classList.remove('hidden');
}

function showCardError(cardElement, message) {
    cardElement.innerHTML += `<div style="color: var(--primary); padding: 1rem;">⚠️ Error: ${message}</div>`;
}

// Terminal Modal Functions
function showTerminalModal(jobName = '') {
    const modal = document.getElementById('terminalModal');
    const body = document.getElementById('terminalBody');
    const header = modal.querySelector('.terminal-header span');

    body.innerHTML = ''; // Clear previous content

    // Update header with job name if provided
    if (header) {
        if (jobName) {
            header.textContent = `Analysis: ${jobName}`;
        } else {
            header.textContent = 'Permafail analysis';
        }
    }

    modal.style.display = 'flex';
}

function hideTerminalModal() {
    const modal = document.getElementById('terminalModal');
    modal.style.display = 'none';
}

function appendTerminalLine(text) {
    const body = document.getElementById('terminalBody');
    const line = document.createElement('div');
    line.className = 'terminal-line';
    line.textContent = text;
    body.appendChild(line);
    // Auto-scroll to bottom
    body.scrollTop = body.scrollHeight;
}

// SSE Streaming Analysis
async function analyzeWithStreaming(pr, repo, jobName, jobUrls) {
    return new Promise((resolve, reject) => {
        // Show terminal modal with job context
        showTerminalModal(jobName);

        let terminalOutput = ''; // Capture all terminal output

        // Send analysis request via fetch
        fetch('/api/jobs/analyze-stream', {
            method: 'POST',
            headers: { 'Content-Type': 'application/json' },
            body: JSON.stringify({
                pr: pr,
                repo: repo,
                job_name: jobName,
                job_urls: jobUrls
            })
        }).then(async response => {
            if (!response.ok) {
                const error = await response.json().catch(() => ({}));
                throw new Error(error.error || `HTTP ${response.status}`);
            }

            const reader = response.body.getReader();
            const decoder = new TextDecoder();
            let buffer = '';

            while (true) {
                const { done, value } = await reader.read();
                if (done) break;

                buffer += decoder.decode(value, { stream: true });
                const lines = buffer.split('\n');
                buffer = lines.pop(); // Keep incomplete line in buffer

                for (const line of lines) {
                    if (line.startsWith('data: ')) {
                        const data = JSON.parse(line.substring(6));

                        if (data.type === 'output') {
                            appendTerminalLine(data.line);
                            terminalOutput += data.line + '\n';
                        } else if (data.type === 'result') {
                            // Attach terminal output to result for JSON display
                            const resultWithTerminal = {
                                ...data.data,
                                _terminalOutput: terminalOutput
                            };
                            resolve(resultWithTerminal);
                            return;
                        } else if (data.type === 'error') {
                            appendTerminalLine('ERROR: ' + data.message);
                            reject(new Error(data.message));
                            return;
                        }
                    }
                }
            }
            throw new Error("Analysis ended before a result was available");
        }).catch(error => {
            appendTerminalLine('Connection error: ' + error.message);
            reject(error);
        });
    });
}


async function initChaiSettings() {
    const panel = document.getElementById('chai-settings');
    const form = document.getElementById('chai-token-form');
    const input = document.getElementById('chai-token');
    const remove = document.getElementById('chai-token-remove');
    const status = document.getElementById('chai-token-status');

    async function update(method = 'GET', body) {
        try {
            const response = await fetch('/api/chai/token', {
                method,
                headers: {'Content-Type': 'application/json'},
                body: body ? JSON.stringify(body) : undefined,
                cache: 'no-store',
            });
            const state = await response.json();
            if (!response.ok) throw new Error(state.error || 'Chai settings are unavailable');
            panel.classList.toggle('hidden', !state.enabled);
            status.textContent = state.connected ? 'Token saved' : 'No token saved';
            remove.disabled = !state.connected;
            if (method !== 'GET') await loadAutoRetestState();
        } catch (error) {
            if (method !== 'GET') showToast(error.message, 'error');
        }
    }

    form.onsubmit = async event => {
        event.preventDefault();
        const token = input.value;
        input.value = '';
        await update('POST', {token});
    };
    remove.onclick = () => update('DELETE');
    await update();
}
