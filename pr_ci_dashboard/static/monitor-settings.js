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

function monitorSwitchStatus(label, field, record) {
    const status = switchStatus(label, record[field], record[`${field}_by`]);
    const issue = field === 'enabled' ? record.retest_issue
        : (record.ai_needs_reconnect ? 'Needs reconnect' : record.ai_task_issue);
    return issue ? `${status} · ${issue}` : status;
}

if (typeof module !== 'undefined') {
    module.exports = {monitorPatch, switchStatus, monitorSwitchStatus};
}
