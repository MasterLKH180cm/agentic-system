function mcpTools(row) {
  const container = mcpId('tools');
  container.replaceChildren();
  const tools = row?.catalog?.tools || [];
  if (!tools.length) {
    container.append(mcpText('p', 'No discovered tools. Save the connection, then test it and discover its tools.', 'muted'));
    return;
  }
  const ceilings = mcpProfile(row.definition.target_id)?.tools || {};
  for (const tool of tools) {
    const card = document.createElement('div');
    card.className = 'mcp-tool';
    card.dataset.toolName = tool.name;
    const ceiling = Object.prototype.hasOwnProperty.call(ceilings, tool.name) ? ceilings[tool.name] : null;
    const usable = !!ceiling && ceiling.idempotent === true;
    card.dataset.usable = String(usable);
    card.dataset.readOnly = String(ceiling?.read_only === true);
    const grants = row.definition.tools || {};
    const grant = Object.prototype.hasOwnProperty.call(grants, tool.name) ? grants[tool.name] : null;
    card.append(mcpText('h4', tool.name));
    card.append(mcpText('p', String(tool.description || 'No description supplied.').slice(0, 4000), 'muted mcp-help'));
    const badges = document.createElement('div');
    for (const badge of ceiling ? [ceiling.read_only ? 'Read-only policy' : 'Effect: approval required',
      ceiling.idempotent ? 'Idempotent contract' : 'Not eligible: non-idempotent'] : ['Not allowed by the operator']) {
      badges.append(mcpText('span', badge, 'mcp-badge'));
    }
    card.append(badges);
    mcpGrantInput(card, 'enabled', 'Allow this tool', 'checkbox', usable && grant?.enabled === true, !usable);
    mcpGrantInput(card, 'subjects', 'Allowed identities for this tool', 'textarea',
      (grant?.allowed_subjects || []).join('\n'), !usable);
    mcpGrantInput(card, 'approval', 'Require approval for each workflow step', 'checkbox',
      ceiling?.read_only !== true || grant?.require_approval !== false, !usable || ceiling?.read_only !== true);
    const schema = document.createElement('details');
    schema.append(mcpText('summary', 'Argument schema'), mcpText('pre', JSON.stringify(tool.input_schema || {}, null, 2)));
    card.append(schema);
    if (tool.output_schema) {
      const output = document.createElement('details');
      output.append(mcpText('summary', 'Result schema'), mcpText('pre', JSON.stringify(tool.output_schema, null, 2)));
      card.append(output);
    }
    if (tool.annotations && Object.keys(tool.annotations).length) {
      const metadata = document.createElement('details');
      metadata.append(mcpText('summary', 'Remote annotations — informational only'),
        mcpText('p', 'These remote hints do not grant authority or change the operator policy.', 'muted mcp-help'),
        mcpText('pre', JSON.stringify(tool.annotations, null, 2)));
      card.append(metadata);
    }
    if (usable) {
      const example = document.createElement('details');
      example.append(mcpText('summary', 'Workflow step template'), mcpText('pre', JSON.stringify({
        id: 'external', tool: 'mcp.call', args: { connection_id: row.id, tool: tool.name, arguments: {} },
      }, null, 2)));
      card.append(example);
    }
    container.append(card);
  }
}

function mcpRender(row) {
  mcp.current = row;
  mcp.dirty = false;
  mcpId('editor').hidden = false;
  mcpId('id').value = row?.id || '';
  mcpId('id').readOnly = !!row;
  mcpId('label').value = row?.definition.label || '';
  mcpId('enabled').checked = row?.definition.enabled === true;
  mcpId('subjects').value = (row?.definition.allowed_subjects || []).join('\n');
  mcpId('revision').textContent = row ? 'Saved revision ' + row.revision + ' · ' +
    (row.definition.enabled ? 'Enabled' : 'Disabled') : 'New connection · disabled until you enable it';
  mcpId('delete-confirm').value = '';
  mcpId('discovery-confirm').checked = false;
  mcpTargets(row?.definition.target_id);
  mcpTools(row);
  mcpControls();
}

function mcpList(rows, selected) {
  mcp.connections = rows.filter(row => !row.deleted);
  const select = mcpId('selection');
  select.replaceChildren(new Option(mcp.connections.length ? 'Select a connection' : 'No connections yet', ''));
  for (const row of mcp.connections) {
    select.add(new Option((row.definition.label || row.id) + ' · ' + row.id +
      ' · revision ' + row.revision + (row.definition.enabled ? '' : ' · disabled'), row.id));
  }
  const row = mcp.connections.find(item => item.id === selected);
  select.value = row?.id || '';
  if (row) mcpRender(row);
  else {
    mcp.current = null;
    mcpId('editor').hidden = true;
  }
  mcpControls();
}

async function mcpLoad(owner, selected = mcp.current?.id) {
  const capabilities = await request(owner, '/mcp/capabilities');
  if (!mcpOwns(owner)) return;
  if (!capabilities || !Array.isArray(capabilities.profiles) || typeof capabilities.can_manage !== 'boolean') {
    throw Error('The MCP capability response was incomplete.');
  }
  if (mcp.capabilities && (mcp.capabilities.tenant !== capabilities.tenant ||
      mcp.capabilities.subject !== capabilities.subject)) {
    mcpList([]);
    mcpId('import-json').value = '';
    mcpResetHistory();
    selected = undefined;
  }
  mcp.capabilities = capabilities;
  mcpId('identity').textContent = 'Tenant: ' + capabilities.tenant + ' · Subject: ' + capabilities.subject +
    ' · ' + (capabilities.can_manage ? 'Connection administrator' : 'Read access') +
    (capabilities.can_use ? ' · Can request tool execution' : ' · No tool-execution permission');
  mcpId('content').hidden = false;
  if (capabilities.enabled === false) {
    mcpList([]);
    mcpMessage('MCP client management is disabled by the operator.');
    return;
  }
  const rows = await request(owner, '/mcp/connections');
  if (!mcpOwns(owner)) return;
  if (!Array.isArray(rows)) throw Error('The MCP connection response was incomplete.');
  mcpList(rows, selected);
  if (!capabilities.profiles.length) mcpMessage('No approved services are configured. Ask the operator to configure MCP targets and restart the API and worker.');
}
