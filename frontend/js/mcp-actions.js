function mcpDefinition() {
  const tools = Object.create(null);
  // A new target has a different trust boundary. Existing discoveries and
  // grants must never be copied into it, even before the server validates it.
  const sameTarget = mcp.current?.definition.target_id === mcpId('target').value;
  if (sameTarget) {
    for (const card of mcpId('tools').querySelectorAll('[data-tool-name]')) {
      if (card.dataset.usable !== 'true') continue;
      const value = field => card.querySelector('[data-mcp-field="' + field + '"]');
      tools[card.dataset.toolName] = {
        enabled: value('enabled').checked,
        allowed_subjects: mcpSubjects(value('subjects').value),
        require_approval: card.dataset.readOnly !== 'true' || value('approval').checked,
      };
    }
  }
  return { label: mcpId('label').value.trim(), target_id: mcpId('target').value,
    enabled: mcpId('enabled').checked, allowed_subjects: mcpSubjects(mcpId('subjects').value), tools };
}

async function mcpSaved(owner, row, message) {
  if (!mcpOwns(owner)) return;
  if (!row || typeof row.id !== 'string' || !Number.isInteger(row.revision)) throw Error('The saved connection response was incomplete.');
  const rows = mcp.connections.filter(item => item.id !== row.id);
  if (!row.deleted) rows.push(row);
  mcpList(rows.sort((a, b) => a.id.localeCompare(b.id)), row.id);
  mcpMessage(message);
}

mcpId('load').addEventListener('click', () => mcpAction(owner => mcpLoad(owner)));
mcpId('reload').addEventListener('click', () => mcpAction(owner => mcpLoad(owner)));
mcpId('selection').addEventListener('change', () => {
  mcpMessage('');
  const row = mcp.connections.find(item => item.id === mcpId('selection').value);
  if (row) mcpRender(row);
  else { mcp.current = null; mcpId('editor').hidden = true; mcpControls(); }
});
mcpId('new').addEventListener('click', () => {
  if (!mcpCanManage() || mcp.busy) return;
  mcpId('selection').value = '';
  mcpMessage('');
  mcpRender(null);
  mcpId('id').focus();
});
mcpId('definition').addEventListener('input', () => { mcp.dirty = true; mcpControls(); });
mcpId('target').addEventListener('change', () => {
  mcp.dirty = true;
  mcpTargetDescription();
  if (mcp.current && mcp.current.definition.target_id !== mcpId('target').value) {
    mcpId('tools').replaceChildren(mcpText('p', 'Changing the service clears the catalog and all tool grants. Save, then discover the new service.', 'muted'));
  } else mcpTools(mcp.current);
  mcpControls();
});
mcpId('reset').addEventListener('click', () => { mcpRender(mcp.current); mcpMessage('Form restored to the last loaded revision.'); });
for (const id of ['delete-confirm', 'discovery-confirm']) mcpId(id).addEventListener('input', mcpControls);
mcpId('save').addEventListener('click', () => mcpAction(async owner => {
  if (!mcpCanManage()) throw Error('This credential cannot manage MCP connections.');
  const id = mcpId('id').value.trim();
  if (!id || !mcpId('label').value.trim() || !mcpId('target').value) {
    throw Error('Enter a connection ID, display name and approved service.');
  }
  const definition = mcpDefinition();
  const row = mcp.current ? await request(owner, '/mcp/connections/' + encodeURIComponent(id), 'PUT',
    { expected_revision: mcp.current.revision, definition }) :
    await request(owner, '/mcp/connections', 'POST', { id, definition });
  await mcpSaved(owner, row, 'Saved. New and subsequent calls use the current revision; older queued calls must be submitted again.');
}));
mcpId('discover').addEventListener('click', () => mcpAction(async owner => {
  const row = mcp.current;
  if (!mcpCanManage() || !row || !mcpId('discovery-confirm').checked || mcp.dirty) return;
  const updated = await request(owner, '/mcp/connections/' + encodeURIComponent(row.id) + '/discover',
    'POST', { expected_revision: row.revision });
  await mcpSaved(owner, updated, 'Connection tested and catalog refreshed. All tool grants were removed. Review identities and permissions, then save before using any tool.');
}));
mcpId('disable').addEventListener('click', () => mcpAction(async owner => {
  const row = mcp.current;
  if (!mcpCanManage() || !row) return;
  const updated = await request(owner, '/mcp/connections/' + encodeURIComponent(row.id), 'PUT',
    { expected_revision: row.revision, definition: { ...row.definition, enabled: false } });
  await mcpSaved(owner, updated, 'Connection disabled. Queued and subsequent calls are denied. A call already dispatched may finish.');
}));
mcpId('delete').addEventListener('click', () => mcpAction(async owner => {
  const row = mcp.current;
  if (!mcpCanManage() || !row || mcpId('delete-confirm').value.trim() !== row.id) return;
  await request(owner, '/mcp/connections/' + encodeURIComponent(row.id) + '?expected_revision=' + row.revision, 'DELETE');
  if (!mcpOwns(owner)) return;
  mcpList(mcp.connections.filter(item => item.id !== row.id));
  mcpMessage('Connection deleted. Its ID is retained for audit and cannot be reused.');
}));
mcpId('export').addEventListener('click', () => mcpAction(async owner => {
  const payload = await request(owner, '/mcp/export');
  if (!mcpOwns(owner)) return;
  const encoded = JSON.stringify(payload, null, 2);
  mcpId('import-json').value = encoded;
  const url = URL.createObjectURL(new Blob([encoded + '\n'], { type: 'application/json' }));
  const link = document.createElement('a');
  link.href = url; link.download = 'agentic-mcp-connections.json';
  document.body.append(link); link.click(); link.remove();
  setTimeout(() => URL.revokeObjectURL(url), 1000);
  mcpMessage('Exported connection definitions and revision numbers. Endpoint credentials are not included.');
}));
mcpId('import').addEventListener('click', () => mcpAction(async owner => {
  if (!mcpCanManage()) return;
  let payload;
  try { payload = JSON.parse(mcpId('import-json').value); }
  catch { throw Error('Enter valid JSON containing a connections array.'); }
  if (!payload || !Array.isArray(payload.connections)) throw Error('The import must contain a connections array.');
  await request(owner, '/mcp/import', 'POST', payload);
  if (!mcpOwns(owner)) return;
  await mcpLoad(owner);
  if (mcpOwns(owner)) mcpMessage('Definitions imported atomically. Review the current revisions and discover any new or changed service before granting tools.');
}));
async function mcpHistory(owner, nextPage = false) {
  if (!mcpCanManage() || (nextPage && !mcp.historyMore)) return;
  const after = nextPage ? mcp.historyAfter : 0;
  const events = await request(owner, '/mcp/events?after=' + after + '&limit=100');
  if (!mcpOwns(owner)) return;
  if (!Array.isArray(events) || events.length > 100 || events.some((event, index) =>
    !Number.isSafeInteger(event?.id) || event.id <= (index ? events[index - 1].id : after))) {
    throw Error('The MCP history page has an invalid event cursor. Reload the history.');
  }
  if (!nextPage) mcpResetHistory();
  if (events.length) {
    const first = mcp.historySeen + 1;
    mcp.historySeen += events.length;
    mcp.historyAfter = events[events.length - 1].id;
    mcp.historyRange = 'Showing events ' + first + '–' + mcp.historySeen +
      ' (IDs ' + events[0].id + '–' + mcp.historyAfter + ').';
    // Render one bounded page; later history stays reachable without growing
    // the page's memory and DOM indefinitely.
    mcpId('audit').textContent = JSON.stringify(events, null, 2);
  }
  mcp.historyMore = events.length === 100;
  mcpId('history-status').textContent = (mcp.historyRange || 'No changes recorded.') + ' ' +
    (mcp.historyMore ? 'More events may be available. Load the next page to continue.' :
      'Reached the current end. Reload history to check for new changes.');
}
mcpId('history').addEventListener('click', () => mcpAction(owner => mcpHistory(owner)));
mcpId('history-next').addEventListener('click', () => mcpAction(owner => mcpHistory(owner, true)));
byId('token').addEventListener('input', mcpResetIdentity);
mcpControls();
