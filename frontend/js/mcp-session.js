// MCP management has its own view ownership: changing a workflow must not
// discard this editor, but changing credentials must erase all tenant data.
const mcp = { generation: 0, capabilities: null, connections: [], current: null,
  busy: false, dirty: false, action: null, historyAfter: 0, historySeen: 0,
  historyMore: false, historyRange: '' };
const mcpId = id => byId('mcp-' + id);
const mcpOwns = owner => owner.generation === mcp.generation &&
  owner.token === byId('token').value.trim();
const mcpCanManage = () => mcp.capabilities?.can_manage === true;
const mcpProfile = id => (mcp.capabilities?.profiles || []).find(profile => profile.id === id);
const mcpSubjects = value => [...new Set(value.split(/[,\n]/).map(item => item.trim()).filter(Boolean))];

function mcpText(tag, text, className) {
  const element = document.createElement(tag);
  element.textContent = text;
  if (className) element.className = className;
  return element;
}

function mcpMessage(text) { mcpId('notice').textContent = text; }

function mcpControls() {
  const manage = mcpCanManage() && !mcp.busy;
  const saved = !!mcp.current;
  mcpId('management').setAttribute('aria-busy', String(mcp.busy));
  mcpId('load').disabled = mcp.busy;
  mcpId('reload').disabled = mcp.busy;
  mcpId('selection').disabled = mcp.busy;
  mcpId('new').disabled = !manage;
  mcpId('definition').disabled = !manage;
  mcpId('actions').disabled = !manage || !saved;
  mcpId('save').disabled = !manage;
  mcpId('discover').disabled = !manage || !saved || mcp.dirty ||
    !mcpId('discovery-confirm').checked;
  mcpId('disable').disabled = !manage || !saved || mcp.current.definition.enabled !== true;
  mcpId('delete').disabled = !manage || !saved ||
    mcpId('delete-confirm').value.trim() !== mcp.current.id;
  mcpId('import').disabled = !manage;
  mcpId('export').disabled = !manage;
  mcpId('history').disabled = !manage;
  mcpId('history-next').disabled = !manage || !mcp.historyMore;
  mcpId('import-json').readOnly = !manage;
  mcpId('config').hidden = !mcpCanManage();
}

function mcpResetHistory() {
  mcp.historyAfter = 0;
  mcp.historySeen = 0;
  mcp.historyMore = false;
  mcp.historyRange = '';
  mcpId('audit').textContent = '';
  mcpId('history-status').textContent = 'History not loaded.';
}

function mcpResetIdentity() {
  mcp.generation += 1;
  mcp.capabilities = null;
  mcp.connections = [];
  mcp.current = null;
  mcp.action = null;
  mcp.busy = false;
  mcp.dirty = false;
  mcpId('content').hidden = true;
  mcpId('editor').hidden = true;
  mcpId('identity').textContent = "Enter a credential above, then load your tenant's connections.";
  for (const id of ['id', 'label', 'subjects', 'delete-confirm', 'import-json']) mcpId(id).value = '';
  for (const id of ['selection', 'target', 'tools', 'audit']) mcpId(id).replaceChildren();
  mcpId('enabled').checked = false;
  mcpId('discovery-confirm').checked = false;
  mcpResetHistory();
  mcpMessage('');
  mcpControls();
}

async function mcpAction(handler) {
  if (mcp.busy) return;
  const owner = { generation: mcp.generation, token: byId('token').value.trim() };
  mcp.action = owner;
  mcp.busy = true;
  mcpMessage('');
  mcpControls();
  try {
    await handler(owner);
  } catch (error) {
    if (mcpOwns(owner)) {
      const suffix = error.status === 409 ?
        ' The saved revision changed. Refresh the connection list and review the latest settings before saving again.' :
        error.status === 0 ? ' If you were saving a change, refresh the list to check whether it committed before retrying.' : '';
      mcpMessage(error.message + suffix);
    }
  } finally {
    if (mcp.action === owner) {
      mcp.busy = false;
      mcp.action = null;
      mcpControls();
    }
  }
}

function mcpTargets(selected) {
  const select = mcpId('target');
  select.replaceChildren(new Option('Select an approved service', ''));
  for (const profile of mcp.capabilities?.profiles || []) {
    select.add(new Option((profile.label || profile.id) + ' (' + profile.transport + ')', profile.id));
  }
  if (selected && !mcpProfile(selected)) {
    const unavailable = new Option(selected + ' — no longer available', selected);
    unavailable.disabled = true;
    select.add(unavailable);
  }
  select.value = selected || '';
  mcpTargetDescription();
}

function mcpTargetDescription() {
  const profile = mcpProfile(mcpId('target').value);
  mcpId('target-description').textContent = profile ?
    'Operator-approved ' + profile.transport + ' service. Endpoints, launch commands and credentials are configured on the server.' :
    'Choose an approved service. An operator must configure service targets before they appear here.';
}

function mcpGrantInput(container, field, label, type, value, disabled = false) {
  const input = document.createElement(type === 'textarea' ? 'textarea' : 'input');
  input.dataset.mcpField = field;
  if (type === 'checkbox') {
    input.type = type;
    input.checked = value === true;
  } else {
    input.value = value;
    input.rows = 2;
    input.maxLength = 8000;
  }
  input.disabled = disabled;
  const wrapper = document.createElement('label');
  if (type === 'checkbox') {
    wrapper.className = 'check';
    wrapper.append(input, document.createTextNode(label));
  } else wrapper.append(document.createTextNode(label), input);
  container.append(wrapper);
  return input;
}
