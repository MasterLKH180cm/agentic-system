const byId = id => document.getElementById(id);
const state = { generation: 0, cursor: '', stream: null, submission: null };
const actions = new Map();

function context() {
  return {
    generation: state.generation,
    runId: byId('run').value.trim(),
    token: byId('token').value.trim(),
  };
}

function isCurrent(owner) {
  return owner.generation === state.generation &&
    owner.runId === byId('run').value.trim() &&
    owner.token === byId('token').value.trim();
}

function releaseAction(id, owner) {
  if (actions.get(id) === owner) {
    actions.delete(id);
    byId(id).disabled = byId(id).dataset.featureDisabled === 'true' ||
      (id === 'cancel' && byId('cancel').dataset.allowed === 'false');
  }
}

function stopFollowing() {
  const previous = state.stream;
  // Revoke ownership before abort: a resolved read may still resume later.
  state.stream = null;
  stopWaitTicker();
  byId('connection-status').textContent = '';
  if (previous) {
    previous.controller.abort();
    releaseAction('stream', previous);
  }
}

const workflowId = /^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$/;
function rememberRun(runId, push = false) {
  const url = new URL(location.href);
  url.hash = workflowId.test(runId) ? 'workflow=' + runId : '';
  if (url.href !== location.href) history[push ? 'pushState' : 'replaceState'](null, '', url);
}

function restoreRun() {
  const candidate = location.hash.slice('#workflow='.length);
  byId('run').value = location.hash.startsWith('#workflow=') && workflowId.test(candidate) ? candidate : '';
  byId('step').value = '';
  resetView();
}

let waitTicker = null;
let queueRevision = null;
let queueTerminal = false;
function stopWaitTicker() {
  clearInterval(waitTicker);
  waitTicker = null;
}

function paintQueue(queue, live = false) {
  const terminal = ['completed', 'failed', 'cancelled'].includes(queue.stage);
  if ((queueTerminal && !terminal) || (queueRevision && queue.updated_at < queueRevision)) return;
  queueTerminal = terminal;
  queueRevision = queue.updated_at;
  stopWaitTicker();
  const labels = { queued: 'Queued', running: 'Running', waiting_approval: 'Awaiting approval',
    waiting_for_step: 'Waiting for next step', completed: 'Completed', failed: 'Failed', cancelled: 'Cancelled' };
  const active = queue.active_steps.length ? ' · ' + queue.active_steps.join(', ') : '';
  byId('cancel').dataset.allowed = String(queue.can_cancel);
  byId('cancel').disabled = !queue.can_cancel || actions.has('cancel');
  byId('queue-stage').textContent = (labels[queue.stage] || queue.stage) + ' · ' + queue.class + active;
  const began = performance.now();
  const tick = () => {
    const duration = queue.wait_seconds + (live && queue.stage === 'queued' ? (performance.now() - began) / 1000 : 0);
    byId('queue-wait').textContent = queue.wait_seconds == null ? 'Initial queue wait unavailable.' :
      'Initial queue wait: ' + Math.floor(duration) + 's' + (queue.stage === 'queued' && !live ? ' at last update.' : '.');
  };
  tick();
  if (live && queue.stage === 'queued' && queue.wait_seconds != null) waitTicker = setInterval(tick, 1000);
}

function resetView() {
  state.generation += 1;
  stopFollowing();
  for (const [id, owner] of actions) releaseAction(id, owner);
  state.cursor = '';
  queueRevision = null;
  queueTerminal = false;
  delete byId('cancel').dataset.allowed;
  byId('cancel').disabled = false;
  byId('queue-stage').textContent = '';
  byId('queue-wait').textContent = '';
  byId('pending-steps').replaceChildren();
  byId('approval-help').textContent = 'Refresh status to see the steps awaiting approval.';
  byId('events').textContent = '';
  byId('result').textContent = 'No workflow loaded.';
  byId('notice').textContent = '';
}
