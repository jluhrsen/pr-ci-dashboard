function monitorPatch(prKey, fields, reason) {
    const patch = {pr_key: prKey, ...fields};
    if (fields.enabled === false && reason) {
        patch.reason = reason;
    }
    return patch;
}

function switchStatus(label, enabled, actor) {
    return `${label} · ${enabled ? 'On' : 'Off'} · ${actor || (enabled ? 'Unknown' : 'Default')}`;
}

function shouldResetRetestLimits(previous, next) {
    return (!previous.enabled && next.enabled)
        || Boolean(previous.ai_enabled) !== Boolean(next.ai_enabled)
        || previous.failure_threshold !== next.failure_threshold;
}

if (typeof module !== 'undefined') {
    module.exports = {monitorPatch, switchStatus, shouldResetRetestLimits};
}
