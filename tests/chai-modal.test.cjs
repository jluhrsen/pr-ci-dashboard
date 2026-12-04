const assert = require('node:assert/strict');
const {readFileSync} = require('node:fs');
const {test} = require('node:test');
const {createContext, runInContext} = require('node:vm');

const app = readFileSync(require('node:path').join(__dirname, '../pr_ci_dashboard/static/app.js'), 'utf8');

function openAnalysis() {
    const body = {
        children: [],
        replaceChildren(...children) { this.children = children; },
    };
    const modal = {style: {}, querySelector: () => ({})};
    const document = {
        addEventListener() {},
        createElement: () => ({setAttribute() {}}),
        getElementById: id => id === 'terminalModal' ? modal : body,
    };
    let stream;
    let elapsed = 0;
    const window = {fetch: async () => new Response(new ReadableStream({
        start(controller) { stream = controller; },
    }))};
    const context = createContext({window, document, TextDecoder, performance: {now: () => elapsed},
        fetch: (...args) => window.fetch(...args)});
    runInContext(app, context);
    const result = context.analyzeWithStreaming('o/r#1', 'o/r', 'job', ['one', 'two']);

    return {
        body, result,
        async send(event, seconds) {
            elapsed = seconds * 1000;
            stream.enqueue(new TextEncoder().encode(`data: ${JSON.stringify(event)}\n\n`));
            await new Promise(setImmediate);
        },
        close() { stream.close(); },
    };
}

test('Chai progress replaces the previous status and the modal shows the final verdict', async () => {
    const {body, result, send, close} = openAnalysis();
    const checkedAt = 1796248000;
    const check = `Last successful check at ${new Date(checkedAt * 1000).toLocaleTimeString()}`;
    await send({type: 'output', status: 'working', checked_at: checkedAt, line: 'Chai is working'}, 468);
    assert.equal(body.children[0].textContent, `Chai is still working · 7m 48s elapsed · ${check}`);
    await send({type: 'output', status: 'retrying', line: 'Couldn’t reach Chai. Retrying…'}, 470);
    assert.equal(body.children.length, 1);
    assert.equal(body.children[0].textContent, `Couldn’t reach Chai. Retrying… · 7m 50s elapsed · ${check}`);
    await send({type: 'result', data: {permafail: false, reason: 'Distinct failures'}}, 476);
    close();
    assert.equal(JSON.stringify(await result), JSON.stringify({permafail: false, reason: 'Distinct failures'}));
    assert.equal(body.children.length, 1);
    assert.match(body.children[0].textContent, /complete in 7m 56s.*No permafail detected across 2 runs.*Distinct failures/is);
});

test('full analysis details render the verdict instead of legacy progress output', () => {
    const body = {replaceChildren(...children) { this.children = children; }};
    const node = () => ({style: {}, append(...children) { this.children = children; }});
    const modal = {style: {}, querySelector: selector => selector === '.permafail-modal-body' ? body : node()};
    const document = {addEventListener() {}, getElementById: () => modal, createElement: node};
    const context = createContext({document, window: {fetch() {}}});
    runInContext(app, context);

    const result = {permafail: true, reason: 'Matching infrastructure failures',
        signatures: [{url: 'one', type: 'infra_failure'}]};
    context.showPermafailModal(result.reason, true, {...result, _terminalOutput: 'Chai is working'});
    assert.deepEqual(JSON.parse(body.children[1].children[1].textContent), result);
});

test('an interrupted stream leaves a visible failure instead of stale progress', async () => {
    const {body, result, send, close} = openAnalysis();
    await send({type: 'output', status: 'working', line: 'Chai is working'}, 468);
    close();
    await assert.rejects(result, /ended before a result/);
    assert.match(body.children[0].textContent, /Analysis interrupted/);
});

test('Chai timeout replaces progress in the modal', async () => {
    const {body, result, send, close} = openAnalysis();
    await send({type: 'output', status: 'working', line: 'Chai is working'}, 468);
    await send({type: 'result', data: {error: 'Chai analysis timed out'}}, 1200);
    close();
    assert.equal((await result).error, 'Chai analysis timed out');
    assert.equal(body.children.length, 1);
    assert.match(body.children[0].textContent, /Chai analysis timed out/);
});
