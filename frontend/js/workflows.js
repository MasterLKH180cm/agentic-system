function clearSubmission() {
  state.submission = null;
  const owner = actions.get('submit');
  if (owner) releaseAction('submit', owner);
}

function submissionPayload() {
  if (byId('mode').value !== 'mcp') return { goal: byId('goal').value, runtime_mode: byId('mode').value };
  const tool = selectedTool();
  if (!tool) throw Error('Load your authorized tools and choose one.');
  let args;
  try { args = JSON.parse(byId('tool-args').value); }
  catch { throw Error('Enter valid JSON in Arguments.'); }
  if (!args || typeof args !== 'object' || Array.isArray(args)) throw Error('Arguments must be a JSON object.');
  return { goal: byId('goal').value.trim() || 'Call ' + tool.tool, runtime_mode: 'dag',
    steps: [{id: 'execute', tool: 'mcp.call', args: {connection_id: tool.connection_id, tool: tool.tool, arguments: args}}] };
}

function clearChangedSubmission() {
  if (!state.submission) return;
  try {
    if (state.submission.token !== byId('token').value.trim() ||
        state.submission.signature !== JSON.stringify(submissionPayload())) clearSubmission();
  } catch { clearSubmission(); }
}

function submissionFor(owner, payload) {
  const signature = JSON.stringify(payload);
  if (!state.submission || state.submission.signature !== signature || state.submission.token !== owner.token) {
    const bytes = crypto.getRandomValues(new Uint8Array(16));
    const key = 'ui.' + Array.from(bytes, byte => byte.toString(16).padStart(2, '0')).join('');
    state.submission = { signature, token: owner.token, key, uncertain: false };
  }
  state.submission.owner = owner;
  return state.submission;
}

function runPath(owner) {
  if (!owner.runId) throw Error('Enter a workflow ID.');
  return '/workflows/' + encodeURIComponent(owner.runId);
}

function showResult(owner, result) {
  if (!isCurrent(owner)) return;
  byId('result').textContent = JSON.stringify(result, null, 2);
  if (result.queue) paintQueue(result.queue);
  if (Array.isArray(result.steps)) {
    const pending = result.steps.filter(row => row.status === 'waiting_approval').map(row => row.id);
    byId('pending-steps').replaceChildren(...pending.map(id => new Option(id, id)));
    byId('approval-help').textContent = pending.length ?
      'Awaiting approval: ' + pending.join(', ') : 'No steps currently await approval.';
  }
}

function action(id, handler) {
  if (byId(id).dataset.featureDisabled === 'true') return;
  byId(id).addEventListener('click', async () => {
    const owner = context();
    actions.set(id, owner);
    byId(id).disabled = true;
    byId('notice').textContent = '';
    try {
      await handler(owner);
    } catch (error) {
      if (isCurrent(owner) && error.name !== 'AbortError') byId('notice').textContent = error.message;
    } finally {
      releaseAction(id, owner);
    }
  });
}

async function loadAcceptedQueue(owner) {
  try {
    const detail = await request(owner, runPath(owner));
    if (isCurrent(owner) && detail.id === owner.runId) paintQueue(detail.queue);
  } catch {
    if (isCurrent(owner) && !queueRevision && !queueTerminal) {
      byId('queue-stage').textContent = 'Workflow accepted. Status unavailable. Refresh status to try again.';
    }
  }
}

action('submit', async owner => {
  resetView();
  byId('run').value = '';
  byId('step').value = '';
  Object.assign(owner, context());
  actions.set('submit', owner);
  byId('submit').disabled = true;
  if (!owner.token) throw Error('Enter a credential first.');
  const payload = submissionPayload();
  const submission = submissionFor(owner, payload);
  const previouslyUncertain = submission.uncertain;
  // An in-flight request is unresolved, including when its view is abandoned.
  submission.uncertain = true;
  const ownsSubmission = () => state.submission === submission && submission.owner === owner && isCurrent(owner);
  try {
    const result = await request(owner, '/workflows', 'POST', { ...payload, idempotency_key: submission.key }, 202);
    if (!result || typeof result.id !== 'string' ||
        !workflowId.test(result.id) ||
        typeof result.duplicate !== 'boolean') {
      throw requestError('The submission response was incomplete.');
    }
    if (!ownsSubmission()) return;
    state.submission = null;
    byId('run').value = result.id;
    owner.runId = result.id;
    rememberRun(result.id, true);
    showResult(owner, result);
    byId('queue-stage').textContent = 'Workflow accepted. Loading current status…';
    // The confirmed submission stays available even if this read fails.
    void loadAcceptedQueue({ ...owner });
  } catch (error) {
    if (!ownsSubmission()) return;
    if (error.definitive && !previouslyUncertain) state.submission = null;
    const retry = state.submission === submission ?
      ' Submission is unconfirmed. Retry without changing the goal, execution mode or credential to avoid duplicate work.' : '';
    throw Error(error.message + retry);
  }
});

action('refresh', async owner => {
  showResult(owner, await request(owner, runPath(owner)));
});

action('cancel', async owner => {
  const result = await request(owner, runPath(owner) + '/cancel', 'POST');
  if (!isCurrent(owner)) return;
  stopWaitTicker();
  queueTerminal = true;
  byId('cancel').dataset.allowed = 'false';
  byId('queue-stage').textContent = 'Cancelled';
  byId('queue-wait').textContent = '';
  showResult(owner, result);
});

for (const [id, approved] of [['approve', true], ['reject', false]]) {
  action(id, async owner => {
    const step = byId('step').value.trim();
    if (!step) throw Error('Enter a step ID.');
    const result = await request(owner, runPath(owner) + '/approve/' + encodeURIComponent(step), 'POST', {
      approved,
      reason: 'Reviewed in workflow dashboard',
    });
    showResult(owner, result);
  });
}

action('stop', async () => stopFollowing());
