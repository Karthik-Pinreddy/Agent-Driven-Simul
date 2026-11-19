const assert = require('node:assert/strict');
const {readFileSync} = require('node:fs');
const path = require('node:path');
const test = require('node:test');
const vm = require('node:vm');

const source = readFileSync(path.join(__dirname, '../platform/web/portal.js'), 'utf8');
const boundary = source.indexOf('function message(');
assert.ok(boundary > 0);
const context = {};
vm.runInNewContext(source.slice(0, boundary), context);

test('provisioning does not mark an environment as created', () => {
  assert.equal(context.environmentWasCreated('provisioning', false), false);
});

test('failed setup unlocks input correction and retry', () => {
  assert.equal(context.environmentWasCreated('setup_failed', false), false);
  assert.equal(context.environmentWasCreated('setup_failed', true), false);
});

test('prepared environment remains locked until fresh intake', () => {
  assert.equal(context.environmentWasCreated('environment_prepared', false), true);
  assert.equal(context.environmentWasCreated('plan_ready', true), true);
});

test('analysis failure replaces the busy banner with the actual error', () => {
  const status = context.projectStatus({state: 'analysis_failed', error: 'The model requested too many tools in one step.'});
  assert.equal(status.text, 'The model requested too many tools in one step.');
  assert.equal(status.error, true);
});

test('analysis completion clears the busy status and error styling', () => {
  const status = context.projectStatus({state: 'analyzed'});
  assert.equal(status.text, 'Source analysis complete.');
  assert.equal(status.error, false);
});

test('required team inputs are a completed analysis, not a busy state', () => {
  const status = context.projectStatus({state: 'needs_inputs'});
  assert.equal(status.text, 'Source analysis complete. Waiting for required inputs.');
  assert.equal(status.error, false);
});

test('blocked setup can collect exact team fields without allowing provisioning', () => {
  const project = {state: 'blocked', analysis: {blockers: ['Unresolved topology']},
    inputs: {components: [{values: {RemoteProvider_Key: null}}]}};
  assert.equal(context.requiredInputsAvailable(project), true);
  assert.equal(context.setupIsBlocked(project), true);
  assert.ok(context.projectStatus(project).text.includes('Required team inputs are available'));
  assert.equal(context.projectStatus(project).error, true);
  project.state = 'inputs_saved';
  assert.equal(context.setupIsBlocked(project), true);
});

test('empty simulator-only input sets do not enable the editor', () => {
  for (const inputs of [null, {components: []}, {components: [{values: {}}]}]) {
    assert.equal(context.requiredInputsAvailable({inputs}), false);
  }
});

test('saved inputs allow model setup resolution without clearing blockers', () => {
  const project = {state: 'blocked', analysis: {blockers: ['Select runtime and prepare library data']},
    inputs: {components: [{values: {RemoteProvider_Key: null}}]}};
  assert.equal(context.canRequestSetup(project), false);
  project.inputs.components[0].values.RemoteProvider_Key = {$secret: 'configured'};
  assert.equal(context.canRequestSetup(project), true);
  assert.equal(context.setupIsBlocked(project), true);
  assert.equal(context.projectStatus(project).text, 'Inputs are saved. The model still reports setup blockers.');
  project.state = 'planning';
  assert.equal(context.canRequestSetup(project), false);
});

test('model setup resolution handles all-local and non-string required values', () => {
  assert.equal(context.canRequestSetup({state: 'blocked', analysis: {}, inputs: null}), true);
  assert.equal(context.canRequestSetup({state: 'blocked', analysis: null, inputs: null}), false);
  assert.equal(context.canRequestSetup({state: 'inputs_saved', analysis: {},
    inputs: {components: [{values: {Enabled: false, Count: 0}}]}}), true);
});

test('retry returns to the analyzing status', () => {
  const status = context.projectStatus({state: 'analyzing', error: null});
  assert.equal(status.text, 'Analyzing sources...');
  assert.equal(status.error, false);
});

test('terminal failures without an error still show a failed status', () => {
  for (const state of ['analysis_failed', 'plan_failed', 'setup_failed']) {
    const status = context.projectStatus({state});
    assert.ok(status.text.includes('failed'));
    assert.equal(status.error, true);
  }
});

test('unrelated project states do not replace action feedback', () => {
  assert.equal(context.projectStatus({state: 'inputs_saved'}), null);
});

test('blocker list exposes exact findings and planning errors without duplicates', () => {
  const project = {state: 'blocked', analysis: {blockers: ['External service requirement', 'External service requirement', ' ']},
    plan: {blockers: ['Missing setup action']}, error: 'Missing setup action'};
  assert.deepEqual(Array.from(context.projectBlockers(project)), ['External service requirement', 'Missing setup action']);
  assert.equal(project.analysis.blockers.length, 3);
});

test('blocker list clears for resolved and fresh projects', () => {
  assert.deepEqual(Array.from(context.projectBlockers({state: 'plan_ready', analysis: {blockers: []}})), []);
  assert.deepEqual(Array.from(context.projectBlockers({})), []);
});

test('blocked projects without details show an explicit missing-detail message', () => {
  const blockers = context.projectBlockers({state: 'blocked'});
  assert.equal(blockers.length, 1);
  assert.ok(blockers[0].includes('No specific blocker was reported'));
});

test('blocker text is not interpreted or discarded as markup', () => {
  const text = '<img src=x onerror=alert(1)> is a reported problem';
  assert.deepEqual(Array.from(context.projectBlockers({analysis: {blockers: [text]}})), [text]);
});