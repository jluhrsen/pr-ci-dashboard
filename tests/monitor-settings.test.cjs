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

test('disabling retest preserves the failure-limit badges', () => {
    const {shouldResetRetestLimits} = require('../pr_ci_dashboard/static/monitor-settings.js');
    const active = {enabled: true, ai_enabled: false, failure_threshold: 3};
    const parked = {...active, enabled: false};
    assert.equal(shouldResetRetestLimits(active, parked), false);
    assert.equal(shouldResetRetestLimits(parked, active), true);
    assert.equal(shouldResetRetestLimits(active, {...active, ai_enabled: true}), true);
    assert.equal(shouldResetRetestLimits(parked, {...parked, failure_threshold: 5}), true);
});
