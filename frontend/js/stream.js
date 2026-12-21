function retryDelay(milliseconds, signal) {
  return new Promise(resolve => {
    function finish() {
      clearTimeout(timer);
      signal.removeEventListener('abort', finish);
      resolve();
    }
    const timer = setTimeout(finish, milliseconds);
    signal.addEventListener('abort', finish, { once: true });
    if (signal.aborted) finish();
  });
}

action('stream', async owner => {
  stopFollowing();
  const path = runPath(owner) + '/events/stream';
  if (!owner.token) throw Error('Enter a credential first.');
  owner.controller = new AbortController();
  state.stream = owner;
  const ownsStream = () => state.stream === owner && isCurrent(owner);
  let backoff = 1000;
  try {
    while (ownsStream()) {
      const headers = { Authorization: 'Bearer ' + owner.token };
      if (state.cursor) headers['Last-Event-ID'] = state.cursor;
      let reader;
      try {
        const response = await fetch(path, { headers, signal: owner.controller.signal, cache: 'no-store' });
        if (!ownsStream()) {
          await response.body?.cancel();
          return;
        }
        if (!response.ok) {
          const error = requestError('Event stream refused (' + response.status + ').', response.status);
          const retry = response.headers.get('Retry-After');
          if (/^\d{1,5}$/.test(retry || '')) error.retryAfter = Number(retry) * 1000;
          throw error;
        }
        reader = response.body.getReader();
        byId('connection-status').textContent = 'Following live events.';
        const decoder = new TextDecoder();
        let buffer = '';
        while (ownsStream()) {
          const { done, value } = await reader.read();
          if (!ownsStream() || done) break;
          buffer += decoder.decode(value, { stream: true });
          let index;
          while ((index = buffer.indexOf('\n\n')) >= 0) {
            const block = buffer.slice(0, index);
            buffer = buffer.slice(index + 2);
            const lines = block.split('\n');
            const type = lines.find(line => line.startsWith('event: '))?.slice(7);
            const id = lines.find(line => line.startsWith('id: '))?.slice(4);
            if (id) state.cursor = id;
            if (type === 'queue') {
              paintQueue(JSON.parse(lines.find(line => line.startsWith('data: ')).slice(6)), true);
            } else if (type) {
              byId('events').textContent = (byId('events').textContent + '\n' + block).slice(-64000);
            }
            if (type === 'done' || type === 'auth_expired') {
              byId('connection-status').textContent = type === 'done' ? 'Event stream complete.' :
                'Authorization expired. Enter a valid credential to reconnect.';
              return;
            }
            if (id) backoff = 1000;
          }
        }
      } catch (error) {
        if (!ownsStream() || error.name === 'AbortError') return;
        if (error.status >= 400 && error.status < 500 && ![408, 429].includes(error.status)) throw error;
        backoff = Math.max(backoff, error.retryAfter || 0);
      } finally {
        reader?.releaseLock();
        if (ownsStream()) stopWaitTicker();
      }
      if (ownsStream()) {
        byId('connection-status').textContent = 'Reconnecting from the last received event…';
        await retryDelay(backoff + Math.random() * 250, owner.controller.signal);
        backoff = Math.min(15000, backoff * 2);
      }
    }
  } finally {
    if (state.stream === owner) state.stream = null;
  }
});
