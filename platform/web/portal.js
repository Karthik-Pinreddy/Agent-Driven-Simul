'use strict';
const element = id => document.getElementById(id);
let project = null;
let inputsDirty = false;
let agent = {configured: false};
let importing = false;
let environmentCreated = false;
let sourceImports = new WeakMap();
let projectRefreshing = false;
let selectedSession = null;
let signedIn = false;
let refreshing = false;
let sessionRevision = '';
let timingHistory = {active: {}, samples: {}};
let savedWorkspaces = [];

function displayedFindings(data) {
  const ready = data.findings;
  const populated = ready && [ready.applications, ready.connections, ready.containers, ready.ask_team, ready.blockers]
    .some(items => Array.isArray(items) && items.length);
  if (populated) return ready;
  const analysis = data.analysis;
  if (!analysis?.components) return ready || null;
  const applications = [];
  const ask = [];
  for (const component of analysis.components) {
    for (const [runtime, version] of Object.entries(component.runtimes || {})) {
      applications.push({name: component.component_id, runtime, version});
    }
    for (const [name, requirement] of Object.entries(component.input_requirements || {})) {
      if (requirement.provided_by === 'team' && requirement.required) {
        ask.push({component: component.component_id, name, reason: requirement.reason || ''});
      }
    }
  }
  return {
    applications,
    connections: (analysis.connections || []).map(item => ({from: item.source, to: item.target, how: item.description || ''})),
    containers: (analysis.emulator_containers || []).map(item => ({service: item.service, image: item.image, port: item.port, limitation: item.limitation || ''})),
    ask_team: ask,
    blockers: analysis.blockers || []
  };
}

function environmentWasCreated(state, previous) {
  if (state === 'setup_failed') return false;
  return previous || state === 'environment_prepared' || state === 'environment_stopped';
}

function requiredInputsAvailable(data) {
  return Boolean(data.inputs?.components?.some(component => Object.keys(component.values || {}).length) ||
    data.inputs?.setup?.runtime_versions?.some(component => Object.keys(component.versions || {}).length));
}

function runtimeInputsComplete(data) {
  return !data.needs_runtime_inputs && (data.inputs?.setup?.runtime_versions || []).every(component =>
    Object.values(component.versions || {}).every(value => typeof value === 'string' && value.trim()));
}

function setupIsBlocked(data) {
  return data.state === 'blocked' || Boolean(data.analysis?.blockers?.length);
}

function canRequestSetup(data) {
  return Boolean(data.analysis) && ['blocked', 'inputs_saved', 'analyzed', 'plan_ready', 'setup_failed', 'plan_failed'].includes(data.state) &&
    (data.needs_source_review || (runtimeInputsComplete(data) && (data.inputs?.components || []).every(component => Object.values(component.values || {}).every(value =>
      value !== null && value !== undefined && !(typeof value === 'string' && !value.trim())))));
}

function projectBlockers(data) {
  const found = [];
  const seen = new Set();
  const add = text => {
    const value = typeof text === 'string' ? text.trim() : '';
    if (value && !seen.has(value)) { seen.add(value); found.push(value); }
  };
  for (const item of data?.analysis?.blockers || []) add(item);
  for (const item of data?.plan?.blockers || []) add(item);
  if (['blocked', 'plan_failed'].includes(data?.state)) add(data.error);
  if (data?.state === 'blocked' && !found.length) add('No specific blocker was reported. Analyze the sources again or use Resolve simulator setup.');
  return found;
}

function projectStatus(data) {
  const statuses = {
    analyzing: 'Analyzing sources...',
    analyzed: 'Source analysis complete.',
    needs_inputs: 'Source analysis complete. Waiting for required inputs.',
    analysis_failed: 'Analysis failed.',
    blocked: requiredInputsAvailable(data) ? 'Required team inputs are available; environment setup still has blockers.' : 'Setup is blocked. Review JSON 1.',
    planning: 'Generating the setup plan.',
    plan_ready: 'Setup plan is ready for review.',
    plan_failed: 'Setup plan failed.',
    provisioning: 'Creating the environment.',
    setup_failed: 'Environment creation failed.',
    environment_prepared: 'Environment is ready.',
    environment_stopped: 'Environment stopped.'
  };
  if (data.state === 'blocked' && (data.inputs?.components || []).some(component =>
      Object.values(component.values || {}).length && Object.values(component.values || {}).every(value => value !== null && value !== undefined))) {
    statuses.blocked = 'Inputs are saved. The model still reports setup blockers.';
  }
  let text = statuses[data.state];
  const failed = ['analysis_failed', 'plan_failed', 'setup_failed'].includes(data.state);
  if (failed && data.error) text = String(data.error);
  const detail = data.state === 'blocked' ? projectBlockers(data).join('\n') : '';
  return text ? {text, detail, error: failed || data.state === 'blocked'} : null;
}

function operationProgress(data, now, samples) {
  if (!['analyzing', 'planning', 'provisioning'].includes(data.state)) return null;
  const started = Number(data.operation_started_at);
  if (!Number.isFinite(started) || started <= 0) return {elapsed: null, percent: null, remaining: null, estimate: null};
  const elapsed = Math.max(0, Math.floor(now / 1000 - started));
  const durations = (Array.isArray(samples) ? samples : []).filter(value => Number.isFinite(value) && value > 0 && value <= 86400).sort((a, b) => a - b);
  if (!durations.length) return {elapsed, percent: null, remaining: null, estimate: null};
  const middle = Math.floor(durations.length / 2);
  const estimate = durations.length % 2 ? durations[middle] : (durations[middle - 1] + durations[middle]) / 2;
  return {elapsed, estimate, percent: elapsed < estimate ? Math.min(99, Math.floor(elapsed * 100 / estimate)) : null,
    remaining: elapsed < estimate ? Math.ceil(estimate - elapsed) : null};
}

function updateTimingHistory(history, data) {
  const active = {...(history.active || {})};
  const samples = {...(history.samples || {})};
  const id = data.project_id;
  if (!id) return {active, samples};
  const busy = ['analyzing', 'planning', 'provisioning'].includes(data.state);
  const started = Number(data.operation_started_at);
  if (busy && Number.isFinite(started) && started > 0) {
    active[id] = {state: data.state, started};
  } else if (!busy && active[id]) {
    const operation = active[id];
    const success = {analyzing: ['analyzed', 'needs_inputs', 'blocked'], planning: ['plan_ready'],
      provisioning: ['environment_prepared']};
    const duration = Number(data.updated_at) - operation.started;
    if (!data.error && (success[operation.state] || []).includes(data.state) &&
      Number.isFinite(duration) && duration > 0 && duration <= 86400) {
      samples[operation.state] = [...(Array.isArray(samples[operation.state]) ? samples[operation.state] : []), duration].slice(-10);
    }
    delete active[id];
  }
  return {active, samples};
}

function formatDuration(seconds) {
  const value = Math.max(0, Math.round(seconds));
  const hours = Math.floor(value / 3600);
  const minutes = Math.floor(value % 3600 / 60);
  const remainder = value % 60;
  return hours ? `${hours}h ${minutes}m` : minutes ? `${minutes}m ${remainder}s` : `${remainder}s`;
}

function timingStorageKey() {
  return `sandbox-operation-timing-v1:${element('identity').textContent}`;
}

function restoreTimingHistory() {
  try {
    const stored = JSON.parse(localStorage.getItem(timingStorageKey()) || '{}');
    timingHistory = {active: stored.active && typeof stored.active === 'object' ? stored.active : {},
      samples: stored.samples && typeof stored.samples === 'object' ? stored.samples : {}};
  } catch { timingHistory = {active: {}, samples: {}}; }
}

function rememberTiming(data) {
  timingHistory = updateTimingHistory(timingHistory, data);
  try { localStorage.setItem(timingStorageKey(), JSON.stringify(timingHistory)); } catch {}
}

function renderOperationProgress(data) {
  const timing = operationProgress(data, Date.now(), timingHistory.samples[data.state]);
  const target = data.state === 'analyzing' ? 'analysis' : 'setup';
  for (const name of ['analysis', 'setup']) element(`${name}-progress`).hidden = !timing || name !== target;
  if (!timing) return;
  const bar = element(`${target}-progress-bar`);
  bar.setAttribute('aria-label', data.state === 'analyzing' ? 'Estimated analysis progress' :
    data.state === 'planning' ? 'Estimated setup plan progress' : 'Estimated environment creation progress');
  if (timing.percent === null) bar.removeAttribute('value');
  else bar.value = timing.percent;
  const elapsed = timing.elapsed === null ? 'Elapsed time unavailable' : `Elapsed: ${formatDuration(timing.elapsed)}`;
  const estimate = timing.estimate === null ? 'Estimate unavailable until a previous run completes' :
    timing.remaining === null ? `Typical duration: ${formatDuration(timing.estimate)} | Taking longer than previous runs | Time left unavailable` :
      `Estimated ${timing.percent}% | Estimated total: ${formatDuration(timing.estimate)} | About ${formatDuration(timing.remaining)} left`;
  element(`${target}-progress-meta`).textContent = `${elapsed} | ${estimate}`;
  element(`${target}-progress-detail`).textContent = data.progress || '';
}

function message(text, error = false, detail = '') {
  const status = element('status');
  status.replaceChildren();
  if (text) status.append(document.createTextNode(text));
  if (text && detail) {
    const reason = document.createElement('span');
    reason.className = 'failure-reason';
    reason.textContent = detail;
    status.append(reason);
  }
  status.hidden = !text;
  status.classList.toggle('error', Boolean(text) && error);
}
function workspaceLabel(project) {
  const state = String(project.state || 'saved').replaceAll('_', ' ');
  const created = Number(project.created_at);
  const stamp = Number.isFinite(created) && created > 0 ? new Date(created * 1000).toLocaleString() : 'unknown time';
  return `${project.name || 'Workspace'} (${state}, ${stamp})`;
}
function renderWorkspacePicker() {
  const picker = element('workspace-picker');
  const label = element('workspace-picker-label');
  picker.replaceChildren();
  const blank = document.createElement('option');
  blank.value = '';
  blank.textContent = 'New environment (empty workspace)';
  picker.appendChild(blank);
  for (const workspace of savedWorkspaces) {
    const option = document.createElement('option');
    option.value = workspace.project_id;
    option.textContent = workspaceLabel(workspace);
    picker.appendChild(option);
  }
  picker.value = project?.project_id || '';
  const visible = signedIn;
  picker.hidden = !visible;
  label.hidden = !visible;
  const remove = element('delete-workspace');
  remove.hidden = !visible;
  remove.disabled = !project?.project_id;
}
async function loadWorkspaces() {
  savedWorkspaces = await request('/api/projects');
  renderWorkspacePicker();
}
async function request(path, options = {}) {
  const response = await fetch(path, {credentials: 'same-origin', ...options});
  const data = await response.json();
  if (!response.ok) {
    const error = new Error(data.error || `Request failed (${response.status})`);
    error.fields = data.fields || [];
    throw error;
  }
  return data;
}
const post = (path, data) => request(path, {method: 'POST', headers: {'Content-Type': 'application/json'}, body: JSON.stringify(data)});
async function action(work) {
  try { await work(); } catch (error) {
    message(error.message, true);
    const errors = element('input-errors');
    errors.replaceChildren();
    errors.hidden = !error.fields?.length;
    for (const field of error.fields || []) paragraph(errors, `${field.component_id} / ${field.section === 'runtime_versions' ? 'Runtime ' : ''}${field.variable}: ${field.message}`);
  }
}
function addSourceRow(kind) {
  const container = element(`${kind}-rows`);
  const row = document.createElement('div');
  row.className = 'source-row';
  const label = document.createElement('label');
  const title = document.createElement('span');
  const input = document.createElement('input');
  input.type = kind === 'zip' ? 'file' : 'url';
  input.className = 'source-input';
  if (kind === 'zip') input.accept = '.zip';
  else {
    input.placeholder = 'https://github.com/team/project/tree/branch';
    input.autocomplete = 'off';
  }
  const remove = document.createElement('button');
  remove.type = 'button';
  remove.className = 'remove-source';
  remove.textContent = 'Remove';
  remove.addEventListener('click', () => {
    row.remove();
    if (!container.children.length) addSourceRow(kind);
    renumberSources(kind);
  });
  label.append(title, input);
  row.append(label, remove);
  container.appendChild(row);
  renumberSources(kind);
  return input;
}
function renumberSources(kind) {
  for (const [index, row] of Array.from(element(`${kind}-rows`).children).entries()) {
    const name = `${kind === 'zip' ? 'ZIP file' : 'Repository link'} ${index + 1}`;
    row.querySelector('span').textContent = name;
    row.querySelector('input').setAttribute('aria-label', name);
    row.querySelector('button').setAttribute('aria-label', `Remove ${name}`);
  }
}
function updateSourceControls() {
  const busy = importing || ['analyzing', 'planning', 'provisioning'].includes(project?.state);
  for (const control of document.querySelectorAll('.source-section input, .source-section button')) control.disabled = busy || Boolean(project);
  element('analyze-project').disabled = busy || inputsDirty || environmentCreated;
  element('new-environment').disabled = busy;
}
function resetIntake() {
  project = null;
  inputsDirty = false;
  environmentCreated = false;
  sourceImports = new WeakMap();
  for (const kind of ['zip', 'repo']) {
    element(`${kind}-rows`).replaceChildren();
    addSourceRow(kind);
  }
  for (const identity of ['findings-json', 'inputs-json']) element(identity).value = '';
  for (const identity of ['inputs-json', 'save-inputs', 'generate-plan', 'approve-plan', 'provision-project']) element(identity).disabled = true;
  element('revise-plan').hidden = true;
  element('delete-environment').hidden = true;
  element('approve-plan').checked = false;
  element('analysis-progress').hidden = true;
  element('setup-progress').hidden = true;
  element('plan-summary').replaceChildren();
  element('input-errors').replaceChildren();
  element('input-errors').hidden = true;
  updateSourceControls();
  renderWorkspacePicker();
}
async function importSources() {
  const selected = [];
  for (const input of document.querySelectorAll('.source-input')) {
    const value = input.type === 'file' ? input.files[0] : input.value.trim();
    if (value) selected.push({input, value});
  }
  if (!selected.length) throw new Error('Add at least one ZIP file or repository link.');
  const sources = [];
  for (const {input, value} of selected) {
    const cached = sourceImports.get(input);
    if (cached?.value === value) {
      sources.push(cached.source);
      continue;
    }
    let source;
    if (input.type === 'file') {
      message(`Importing ${value.name}...`);
      source = await request('/api/sources/zip', {method: 'POST', headers: {'Content-Type': 'application/zip', 'X-Filename': encodeURIComponent(value.name)}, body: value});
    } else {
      message(`Importing repository ${sources.length + 1}...`);
      source = await post('/api/sources/git', {url: value});
    }
    sourceImports.set(input, {value, source});
    sources.push(source);
  }
  return sources;
}
function showProject(data, replaceInputs = true) {
  project = data;
  rememberTiming(data);
  const projectUrl = new URL(location.href);
  projectUrl.searchParams.set('project', data.project_id);
  history.replaceState(null, '', projectUrl.pathname + projectUrl.search);
  environmentCreated = environmentWasCreated(data.state, environmentCreated);
  agent = data.agent || agent;
  const busy = ['analyzing', 'planning', 'provisioning'].includes(data.state);
  const blocked = setupIsBlocked(data);
  const status = projectStatus(data);
  if (status) message(status.text, status.error, status.detail);
  else message('');
  renderOperationProgress(data);
  const findings = displayedFindings(data);
  element('findings-json').value = findings ? JSON.stringify(findings, null, 2) : '';
  if (replaceInputs) {
    element('inputs-json').value = data.inputs ? JSON.stringify(data.inputs, null, 2) : '';
    inputsDirty = false;
    element('input-errors').hidden = true;
    element('input-errors').replaceChildren();
  }
  element('inputs-json').disabled = !requiredInputsAvailable(data) || busy || environmentCreated;
  element('save-inputs').disabled = !requiredInputsAvailable(data) || busy || environmentCreated;
  updateSourceControls();
  renderWorkspacePicker();
  element('generate-plan').textContent = blocked ? 'Resolve simulator setup' : 'Generate setup plan';
  element('generate-plan').disabled = busy || inputsDirty || environmentCreated || !canRequestSetup(data);
  element('approve-plan').checked = false;
  element('approve-plan').disabled = blocked || !runtimeInputsComplete(data) || !data.plan || busy || inputsDirty || environmentCreated;
  element('provision-project').disabled = true;
  element('delete-environment').hidden = !['environment_stopped', 'setup_failed'].includes(data.state);
  element('revise-plan').hidden = data.state !== 'setup_failed';
  element('revise-plan').disabled = busy || inputsDirty || data.state !== 'setup_failed';
  const summary = element('plan-summary');
  summary.replaceChildren();
  if (data.plan) {
    paragraph(summary, data.plan.summary || 'Generated environment plan');
    paragraph(summary, `Reserved memory: ${data.plan.resources?.memory_mb} MiB | CPUs: ${data.plan.resources?.cpus}`);
    for (const item of data.plan.components || []) {
      const details = document.createElement('details');
      const title = document.createElement('summary');
      title.textContent = `${item.name}: ${item.image}${item.fidelity ? ' (' + item.fidelity + ')' : ''}`;
      const content = document.createElement('pre');
      content.textContent = JSON.stringify(item, null, 2);
      details.append(title, content);
      summary.appendChild(details);
    }
    for (const [path, text] of Object.entries(data.plan.generated_files || {})) {
      const details = document.createElement('details');
      const title = document.createElement('summary');
      title.textContent = path;
      const content = document.createElement('pre');
      content.textContent = text;
      details.append(title, content);
      summary.appendChild(details);
    }
    for (const binding of data.plan.input_bindings || []) paragraph(summary, `${binding.component_id}.${binding.variable} -> ${binding.target}.${binding.environment_variable}`);
    for (const item of data.plan.blocker_resolutions || []) paragraph(summary, `Setup decision ${item.blocker_index + 1}: ${item.resolution}`);
    for (const limitation of data.plan.limitations || []) paragraph(summary, limitation, 'warning');
  }
}
async function loadIdentity() {
  const data = await request('/api/me');
  signedIn = true;
  element('identity').textContent = data.user;
  restoreTimingHistory();
  agent = data.agent || {configured: false};
  element('login-panel').hidden = true;
  element('workspace').hidden = false;
  element('logout').hidden = false;
  element('workspace-picker').hidden = false;
  element('workspace-picker-label').hidden = false;
  if (data.janitor_error) message(`Cleanup monitor needs attention: ${data.janitor_error}`, true);
  await loadWorkspaces();
  await refresh();
  const projectId = new URLSearchParams(location.search).get('project');
  if (projectId && !project) await action(async () => showProject(await request(`/api/projects/${encodeURIComponent(projectId)}`)));
}
element('login-form').addEventListener('submit', event => {
  event.preventDefault();
  action(async () => {
    try { await post('/api/login', {token: element('login-token').value}); }
    finally { element('login-token').value = ''; }
    await loadIdentity();
    if (!project) message('Signed in.');
  });
});
element('logout').addEventListener('click', () => action(async () => {
  await post('/api/logout', {});
  signedIn = false;
  project = null;
  savedWorkspaces = [];
  element('inputs-json').value = '';
  location.reload();
}));
element('workspace-picker').addEventListener('change', event => action(async () => {
  const choice = event.target.value;
  if (inputsDirty && !window.confirm('You have unsaved JSON 2 edits. Switch workspace anyway?')) {
    event.target.value = project?.project_id || '';
    return;
  }
  if (!choice) {
    const freshUrl = new URL(location.href);
    freshUrl.searchParams.delete('project');
    history.replaceState(null, '', freshUrl.pathname + freshUrl.search);
    resetIntake();
    message('Ready for a new environment.');
    return;
  }
  showProject(await request(`/api/projects/${encodeURIComponent(choice)}`));
}));
element('delete-workspace').addEventListener('click', () => action(async () => {
  if (!project?.project_id) throw new Error('Select a saved workspace to delete.');
  const name = project.name || 'this workspace';
  if (!window.confirm(`Delete workspace "${name}"? Its analysis, setup plan and saved inputs are removed from the list. This cannot be undone.`)) return;
  await post(`/api/projects/${encodeURIComponent(project.project_id)}/delete`, {});
  const freshUrl = new URL(location.href);
  freshUrl.searchParams.delete('project');
  history.replaceState(null, '', freshUrl.pathname + freshUrl.search);
  resetIntake();
  await loadWorkspaces();
  message(`Workspace "${name}" deleted.`);
  await refresh();
}));
element('add-zip').addEventListener('click', () => addSourceRow('zip').focus());
element('add-repo').addEventListener('click', () => addSourceRow('repo').focus());
element('new-environment').addEventListener('click', () => {
  if (project && !window.confirm('Start a fresh import? Any running environments will stay active.')) return;
  const freshUrl = new URL(location.href);
  freshUrl.searchParams.delete('project');
  history.replaceState(null, '', freshUrl.pathname + freshUrl.search);
  resetIntake();
  message('');
});
element('source-form').addEventListener('submit', event => {
  event.preventDefault();
  action(async () => {
    if (importing || environmentCreated) return;
    if (project?.analysis && !window.confirm('Replace the current analysis?')) return;
    importing = true;
    updateSourceControls();
    try {
      agent = (await request('/api/me')).agent || {configured: false};
      if (!agent.configured) throw new Error('Analysis is currently unavailable. Please contact your administrator.');
      if (!project) {
        const sources = await importSources();
        const name = (sources[0].provenance.name || 'Repository environment').replace(/\s+/g, ' ').slice(0, 100);
        showProject(await post('/api/projects', {name, source_ids: sources.map(source => source.source_id)}));
        await loadWorkspaces();
      }
      showProject(await post(`/api/projects/${project.project_id}/analyze`, {revision: project.revision}));
    } finally {
      importing = false;
      updateSourceControls();
    }
  });
});
resetIntake();
element('inputs-json').addEventListener('input', () => {
  inputsDirty = true;
  element('analyze-project').disabled = true;
  element('generate-plan').disabled = true;
  element('approve-plan').checked = false;
  element('approve-plan').disabled = true;
  element('provision-project').disabled = true;
});
element('save-inputs').addEventListener('click', () => action(async () => {
  if (!project) throw new Error('Import and analyze your sources first.');
  const saved = await post(`/api/projects/${project.project_id}/inputs`, {revision: project.revision, inputs_json: element('inputs-json').value});
  showProject(saved);
  message(setupIsBlocked(saved) ? 'Required inputs saved. Environment setup still has blockers.' :
    'Inputs saved. Credentials are masked; their external permissions are not yet verified.');
}));
element('generate-plan').addEventListener('click', () => action(async () => {
  if (!project || inputsDirty) throw new Error('Submit your current inputs first.');
  showProject(await post(`/api/projects/${project.project_id}/plan`, {revision: project.revision}));
}));
element('revise-plan').addEventListener('click', () => action(async () => {
  if (!project || project.state !== 'setup_failed') throw new Error('Only a failed environment creation can be revised from its log.');
  showProject(await post(`/api/projects/${project.project_id}/plan`, {revision: project.revision, revise_from_failure: true}));
  message('The setup agent is revising the plan from the retained failure log. Review and approve the new plan before creating the environment again.');
}));
element('approve-plan').addEventListener('change', () => {
  element('provision-project').disabled = !project?.plan || !runtimeInputsComplete(project) || setupIsBlocked(project) || inputsDirty || environmentCreated || !element('approve-plan').checked;
});
element('provision-project').addEventListener('click', () => action(async () => {
  if (!project?.plan || !runtimeInputsComplete(project) || setupIsBlocked(project) || !element('approve-plan').checked || inputsDirty || environmentCreated) throw new Error('Supply required runtime versions and resolve blockers, then approve the current setup.');
  element('provision-project').disabled = true;
  const result = await post(`/api/projects/${project.project_id}/provision`, {revision: project.revision,
    approval: project.plan.approval});
  showProject(result);
  await refresh();
}));
element('delete-environment').addEventListener('click', () => action(async () => {
  if (!project || !['environment_stopped', 'setup_failed'].includes(project.state)) throw new Error('Stop the environment before deleting it.');
  if (!window.confirm('Delete this stopped environment? Temporary containers are already removed. The environment record will be deleted.')) return;
  await post(`/api/projects/${project.project_id}/delete`, {});
  const freshUrl = new URL(location.href);
  freshUrl.searchParams.delete('project');
  history.replaceState(null, '', freshUrl.pathname + freshUrl.search);
  resetIntake();
  await loadWorkspaces();
  message('Stopped environment deleted.');
  await refresh();
}));
async function refreshProject() {
  if (!project || projectRefreshing || inputsDirty || !['analyzing', 'planning', 'provisioning'].includes(project.state)) return;
  projectRefreshing = true;
  const identity = project.project_id;
  try {
    const updated = await request(`/api/projects/${identity}`);
    if (project?.project_id === identity && !inputsDirty) {
      showProject(updated);
    }
  } finally { projectRefreshing = false; }
}
function paragraph(parent, text, className = '') {
  const node = document.createElement('p');
  node.textContent = text;
  node.className = className;
  parent.appendChild(node);
}
function button(parent, text, handler) {
  const node = document.createElement('button');
  node.textContent = text;
  node.addEventListener('click', () => action(handler));
  parent.appendChild(node);
}
let rca = {session: null, containers: [], inspectors: [], since: '', timer: null};

function rcaSelected() {
  const alias = element('rca-container').value;
  return rca.containers.find(item => item.alias === alias) || null;
}

function rcaRenderControls() {
  const selected = rcaSelected();
  const inspector = selected ? rca.inspectors.find(item => item.alias === selected.alias) : null;
  element('rca-query-form').hidden = !inspector;
  element('rca-journal').hidden = !(selected && selected.kind === 'mock');
  if (inspector) {
    element('rca-query-label').textContent = inspector.label;
    element('rca-snapshot').hidden = !inspector.snapshot;
  }
}

async function rcaPollLogs() {
  const selected = rcaSelected();
  if (!rca.session || !selected || !element('rca-follow').checked) return;
  try {
    const data = await post(`/api/sessions/${rca.session}/live-logs`, {container: selected.alias, since: rca.since || null, tail: rca.since ? 2000 : 400});
    const pane = element('rca-logs');
    if (!rca.since) pane.textContent = '';
    if (data.text) {
      pane.textContent += data.text.endsWith('\n') ? data.text : data.text + '\n';
      pane.scrollTop = pane.scrollHeight;
    }
    if (data.next_since) rca.since = data.next_since;
  } catch (error) {
    element('rca-logs').textContent += `\n[log follow stopped: ${error.message}]\n`;
    element('rca-follow').checked = false;
  }
}

function rcaStopFollowing() {
  if (rca.timer) clearInterval(rca.timer);
  rca.timer = null;
}

async function showRca(id) {
  rcaStopFollowing();
  rca = {session: id, containers: [], inspectors: [], since: '', timer: null};
  element('rca-panel').hidden = false;
  element('rca-session').textContent = `Session ${id}`;
  element('rca-output').textContent = '';
  element('rca-logs').textContent = 'Loading…';
  const data = await request(`/api/sessions/${id}/containers`);
  rca.containers = data.containers;
  rca.inspectors = data.inspectors;
  const select = element('rca-container');
  select.replaceChildren();
  for (const container of data.containers) {
    const option = document.createElement('option');
    option.value = container.alias;
    option.textContent = `${container.alias} (${container.kind}) — ${container.image}`;
    select.appendChild(option);
  }
  rcaRenderControls();
  await rcaPollLogs();
  rca.timer = setInterval(() => { rcaPollLogs(); }, 2500);
  element('rca-panel').scrollIntoView({behavior: 'smooth'});
}

function parseCommand(text) {
  const trimmed = text.trim();
  if (!trimmed) throw new Error('Enter a command.');
  if (trimmed.startsWith('[')) {
    const parsed = JSON.parse(trimmed);
    if (!Array.isArray(parsed) || !parsed.every(item => typeof item === 'string')) throw new Error('Use a JSON array of strings.');
    return parsed;
  }
  return trimmed.split(/\s+/);
}

function showRcaOutput(result) {
  const lines = [];
  if (result.argv) lines.push(`$ ${result.argv.join(' ')}  (exit ${result.exit_code}, ${result.seconds}s)`);
  if (result.inspector) lines.unshift(`${result.inspector} on ${result.container}`);
  if (result.output !== undefined) lines.push(result.output || '(no output)');
  if (result.requests) {
    lines.push(`${result.count} request(s) recorded by ${result.container} (newest first):`);
    for (const item of result.requests) {
      lines.push(`${item.at ? new Date(item.at).toISOString() : ''} ${item.method} ${item.url} -> ${item.status}${item.matched ? '' : ' (UNMATCHED)'}${item.stub ? ' [' + item.stub + ']' : ''}`);
      if (item.body) lines.push('  ' + item.body.replace(/\n/g, '\n  '));
    }
  }
  if (result.file) lines.push(`Snapshot written to ${result.file} (${result.bytes} bytes). ${result.note}`);
  element('rca-output').textContent = lines.join('\n');
}

element('rca-container').addEventListener('change', () => { rca.since = ''; element('rca-logs').textContent = ''; rcaRenderControls(); action(rcaPollLogs); });
element('rca-follow').addEventListener('change', () => { if (element('rca-follow').checked) action(rcaPollLogs); });
element('rca-exec-form').addEventListener('submit', event => {
  event.preventDefault();
  action(async () => {
    const selected = rcaSelected();
    if (!selected) throw new Error('Select a container.');
    showRcaOutput(await post(`/api/sessions/${rca.session}/exec`, {container: selected.alias, argv: parseCommand(element('rca-command').value)}));
  });
});
element('rca-query-form').addEventListener('submit', event => {
  event.preventDefault();
  action(async () => {
    const selected = rcaSelected();
    if (!selected) throw new Error('Select a container.');
    showRcaOutput(await post(`/api/sessions/${rca.session}/exec`, {container: selected.alias, query: element('rca-query').value}));
  });
});
element('rca-snapshot').addEventListener('click', () => {
  action(async () => {
    const selected = rcaSelected();
    if (!selected) throw new Error('Select a container.');
    showRcaOutput(await post(`/api/sessions/${rca.session}/snapshot`, {container: selected.alias}));
    message('Snapshot saved into the session report.');
  });
});
element('rca-journal').addEventListener('click', () => {
  action(async () => {
    const selected = rcaSelected();
    if (!selected) throw new Error('Select a container.');
    showRcaOutput(await post(`/api/sessions/${rca.session}/mock-requests`, {container: selected.alias, limit: 200}));
  });
});

async function showEvidence(id) {
  selectedSession = id;
  element('evidence-panel').hidden = false;
  element('evidence-session').textContent = `Session ${id}`;
  const [evidence, logs] = await Promise.all([request(`/api/sessions/${id}/evidence`), request(`/api/sessions/${id}/logs`)]);
  element('evidence-list').textContent = JSON.stringify(evidence, null, 2);
  element('logs').textContent = logs.map(log => `${log.name}${log.excerpt ? ' (tail excerpt)' : ''}\n${log.text}`).join('\n\n') || 'No logs collected yet.';
}
async function refresh() {
  if (!signedIn || refreshing) return;
  refreshing = true;
  try {
    const sessions = await request('/api/sessions');
    if (rca.session && !sessions.some(item => item.session_id === rca.session && item.state === 'ready')) {
      rcaStopFollowing();
      element('rca-follow').checked = false;
    }
    sessions.sort((left, right) => (left.created_at || 0) - (right.created_at || 0) || left.session_id.localeCompare(right.session_id));
    const revision = JSON.stringify(sessions.map(({heartbeat_at, ...session}) => session));
    if (revision === sessionRevision) return;
    sessionRevision = revision;
    const container = element('sessions');
    container.replaceChildren();
    if (!sessions.length) paragraph(container, 'No sessions yet. Import and review a project to begin.');
    for (const session of sessions.reverse()) {
      const card = document.createElement('article');
      card.className = 'session';
      const title = document.createElement('h3');
      title.textContent = session.name;
      const badge = document.createElement('span');
      badge.className = 'badge';
      badge.textContent = session.state;
      title.appendChild(document.createTextNode(' '));
      title.appendChild(badge);
      card.appendChild(title);
      paragraph(card, session.session_id);
      paragraph(card, session.detail);
      if (session.expires_at) paragraph(card, `Expires: ${new Date(session.expires_at * 1000).toLocaleString()}`);
      for (const limitation of session.limitations || []) paragraph(card, `Limitation: ${limitation}`, 'warning');
      for (const service of session.services || []) paragraph(card, `${service.name}: ${service.fidelity}`);
      if (session.state === 'ready') {
        button(card, 'Root-cause tools', async () => { await showRca(session.session_id); });
        session.endpoints.forEach((endpoint, index) => {
          button(card, `Open ${endpoint.application} / ${endpoint.name}`, async () => {
            const tab = window.open('about:blank', '_blank');
            if (tab) tab.opener = null;
            try {
              const opened = await post(`/api/sessions/${session.session_id}/open`, {endpoint: index});
              if (!tab) throw new Error('Allow popups for this portal to open the application.');
              tab.location.href = opened.url;
              message('Application opened on its separate authenticated origin. Perform your tests there.');
            } catch (error) {
              if (tab) tab.close();
              throw error;
            }
          });
        });
      }
      if (['preparing', 'starting', 'ready', 'stopping'].includes(session.state)) {
        button(card, 'Stop environment', async () => {
          await post(`/api/sessions/${session.session_id}/stop`, {});
          message('Stop requested. Diagnostics and evidence are retained while temporary resources are removed.');
          await refresh();
        });
      } else if (!['recovering'].includes(session.state)) {
        button(card, 'Delete environment', async () => {
          if (!window.confirm('Delete this stopped environment? This removes its record.')) return;
          const removed = await post(`/api/sessions/${session.session_id}/delete`, {});
          if (project && removed.project_id === project.project_id) {
            const freshUrl = new URL(location.href);
            freshUrl.searchParams.delete('project');
            history.replaceState(null, '', freshUrl.pathname + freshUrl.search);
            resetIntake();
          }
          message('Stopped environment deleted.');
          await refresh();
        });
      }
      if (session.supervisor_stale || session.state === 'cleanup_failure') {
        button(card, 'Recover and clean up', async () => {
          await post(`/api/sessions/${session.session_id}/recover`, {});
          await refresh();
        });
      }
      button(card, 'Evidence and logs', async () => { await showEvidence(session.session_id); });
      const download = document.createElement('a');
      download.className = 'download';
      download.href = `/api/sessions/${session.session_id}/report`;
      download.textContent = 'Download report';
      card.appendChild(download);
      container.appendChild(card);
    }
  } finally { refreshing = false; }
  await loadWorkspaces();
}
element('refresh').addEventListener('click', () => action(refresh));
element('evidence-form').addEventListener('submit', event => {
  event.preventDefault();
  action(async () => {
    if (!selectedSession) throw new Error('Select a session first.');
    const data = {title: element('evidence-title').value, steps: element('evidence-steps').value,
      expected: element('evidence-expected').value, actual: element('evidence-actual').value, outcome: element('evidence-outcome').value};
    const file = element('evidence-file').files[0];
    if (file) {
      const uploaded = await request(`/api/sessions/${selectedSession}/attachment`, {method: 'POST',
        headers: {'Content-Type': 'application/octet-stream', 'X-Filename': encodeURIComponent(file.name)}, body: file});
      data.attachment = uploaded.attachment;
    }
    await post(`/api/sessions/${selectedSession}/evidence`, data);
    element('evidence-form').reset();
    await showEvidence(selectedSession);
    message('Your test evidence was saved.');
  });
});
loadIdentity().catch(error => { message(error.message); });
setInterval(() => { if (signedIn) { action(refresh); action(refreshProject); } }, 5000);
setInterval(() => { if (signedIn && project) renderOperationProgress(project); }, 1000);
