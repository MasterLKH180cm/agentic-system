let myTools = [];
function selectedTool() {
  return byId('tool-choice').value === '' ? null : myTools[Number(byId('tool-choice').value)];
}
function resetTools() {
  myTools = [];
  byId('tool-choice').replaceChildren(new Option('Choose a tool', ''));
  byId('tool-args').value = '{}';
  byId('tool-schema').textContent = '';
  byId('tool-help').textContent = '';
}
action('tool-load', async owner => {
  const bindings = await request(owner, '/mcp/bindings');
  if (!isCurrent(owner)) return;
  const old = selectedTool();
  const draft = byId('tool-args').value;
  resetTools();
  myTools = bindings;
  for (const [index, item] of bindings.entries()) {
    byId('tool-choice').add(new Option(item.connection_id + ' / ' + item.tool, String(index)));
  }
  const same = old && bindings.findIndex(t => t.connection_id === old.connection_id && t.tool === old.tool);
  if (old && same >= 0) {
    byId('tool-choice').value = String(same);
    showSelectedTool(draft);
    return;
  }
  clearChangedSubmission();
  byId('tool-help').textContent = bindings.length ? 'Choose a tool and review its arguments.' :
    'No tools available. Ask your administrator for a connection and tool grant.';
});
function showSelectedTool(draft) {
  const item = selectedTool();
  byId('tool-args').value = draft ?? JSON.stringify(item?.input_schema?.examples?.[0] || {}, null, 2);
  byId('tool-schema').textContent = item ? JSON.stringify(item.input_schema, null, 2) : '';
  byId('tool-help').textContent = item ? item.description +
    (item.approval_required ? ' · Requires independent approval.' : '') : '';
  clearChangedSubmission();
}
byId('tool-choice').addEventListener('change', () => showSelectedTool());
byId('tool-args').addEventListener('input', clearChangedSubmission);
function showToolPanel() { byId('tool-panel').hidden = byId('mode').value !== 'mcp'; }
byId('mode').addEventListener('change', showToolPanel);
showToolPanel();
byId('token').addEventListener('input', resetTools);

window.addEventListener('hashchange', restoreRun);
if (location.hash.startsWith('#workflow=')) restoreRun();
byId('run').addEventListener('change', () => rememberRun(byId('run').value.trim()));
byId('run').addEventListener('input', () => {
  byId('step').value = '';
  resetView();
});
byId('goal').addEventListener('input', clearChangedSubmission);
byId('mode').addEventListener('change', clearChangedSubmission);
byId('token').addEventListener('input', () => {
  clearChangedSubmission();
  resetView();
});
