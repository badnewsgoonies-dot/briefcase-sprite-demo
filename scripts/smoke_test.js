const base = process.env.SMOKE_BASE_URL || 'http://localhost:3000';

async function main() {
  const state = await fetchJson(`${base}/api/state`);
  console.log('state ok', !!state.state.activeSession);
  const chat = await fetchJson(`${base}/api/chat`, {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify({ message: 'Spider-Man as a fox' }),
  });
  console.log('job queued', chat.job.id);
  let done = false;
  let loops = 0;
  while (!done && loops < 60) {
    const status = await fetchJson(`${base}/api/jobs/${chat.job.id}`);
    if (status.job.status === 'completed') {
      console.log('job completed');
      done = true;
      break;
    }
    if (status.job.status === 'failed') {
      throw new Error(`job failed: ${status.job.error}`);
    }
    await new Promise((r) => setTimeout(r, 500));
    loops += 1;
  }
  if (!done) throw new Error('job did not complete in time');
}

async function fetchJson(url, options) {
  const res = await fetch(url, options);
  const json = await res.json();
  if (!res.ok || json.ok === false) {
    throw new Error(`request failed ${url}: ${JSON.stringify(json)}`);
  }
  return json;
}

main().catch((error) => {
  console.error(error);
  process.exit(1);
});
