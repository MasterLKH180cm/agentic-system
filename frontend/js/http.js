function requestError(message, status = 0) {
  const error = Error(message);
  error.status = status;
  // A timeout or server error can occur after the server committed a POST.
  error.definitive = status >= 400 && status < 500 && status !== 408;
  return error;
}

function errorMessage(result, status) {
  const fallback = 'Request failed (HTTP ' + status + '). Check the request and try again.';
  if (typeof result?.detail === 'string' && result.detail.trim()) return result.detail.trim().slice(0, 600);
  if (result?.detail?.code === 'feature_disabled') return 'This capability is disabled by the operator.';
  if (['mcp_transport_error', 'mcp_contract_error', 'mcp_configuration_error', 'optional_dependency_missing']
    .includes(result?.detail?.code) && typeof result.detail.message === 'string') {
    return result.detail.message.trim().slice(0, 600);
  }
  if (!Array.isArray(result?.detail)) return fallback;
  const messages = result.detail.slice(0, 3).flatMap(item => {
    if (typeof item?.msg !== 'string' || !item.msg.trim()) return [];
    const parts = Array.isArray(item.loc) ? item.loc : [];
    const field = parts.filter(part => typeof part === 'string' || Number.isInteger(part))
      .filter(part => part !== 'body').slice(0, 5).join('.').slice(0, 100);
    return [(field ? field + ': ' : '') + item.msg.trim().slice(0, 180)];
  });
  return messages.length ? messages.join('; ').slice(0, 600) : fallback;
}

async function request(owner, path, method = 'GET', body, expectedStatus) {
  if (!owner.token) throw Error('Enter a credential first.');
  let response;
  try {
    response = await fetch(path, {
      method,
      headers: { Authorization: 'Bearer ' + owner.token, 'Content-Type': 'application/json' },
      body: body === undefined ? undefined : JSON.stringify(body),
      cache: 'no-store',
    });
  } catch {
    throw requestError('Could not receive a response. Check the connection and try again.');
  }
  let result;
  try {
    result = await response.json();
  } catch {
    const message = response.ok ? 'Unreadable response (HTTP ' + response.status + ').' :
      errorMessage(null, response.status);
    throw requestError(message, response.status);
  }
  if (!response.ok) {
    const retry = response.headers.get('Retry-After');
    const hint = /^\d{1,5}$/.test(retry || '') ? ' Retry in ' + retry + 's or later.' : '';
    throw requestError(errorMessage(result, response.status) + hint, response.status);
  }
  if (expectedStatus !== undefined && response.status !== expectedStatus) {
    throw requestError('Unexpected response (HTTP ' + response.status + ').');
  }
  return result;
}
