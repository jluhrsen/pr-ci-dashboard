const test = require('node:test');
const assert = require('node:assert/strict');
const {monitorPatch, switchStatus} = require('../pr_ci_dashboard/static/monitor-settings.js');

test('an AI edit sends no retest or threshold value', () => {
    assert.deepEqual(monitorPatch('o/r/1', {ai_enabled: false}), {
        pr_key: 'o/r/1',
        ai_enabled: false,
    });
});

test('a retest disable includes the reason', () => {
    assert.deepEqual(monitorPatch('o/r/1', {enabled: false}, 'manual'), {
        pr_key: 'o/r/1',
        enabled: false,
        reason: 'manual',
    });
});

test('switch labels distinguish default, legacy, and explicit attribution', () => {
    assert.equal(switchStatus('AI permafail', false, null), 'AI permafail · Off · Default');
    assert.equal(switchStatus('AI permafail', true, null), 'AI permafail · On · Unknown');
    assert.equal(switchStatus('AI permafail', false, 'Alex'), 'AI permafail · Off · Alex');
});

test('monitor shows recovery status with existing attribution', () => {
    const {monitorSwitchStatus} = require('../pr_ci_dashboard/static/monitor-settings.js');
    assert.equal(monitorSwitchStatus('AI permafail', 'ai_enabled', {
        ai_enabled: true, ai_enabled_by: 'Alex', ai_needs_reconnect: true,
    }), 'AI permafail · On · Alex · Needs reconnect');
});
