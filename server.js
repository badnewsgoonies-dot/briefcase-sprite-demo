import express from 'express';
import path from 'path';
import { fileURLToPath } from 'url';
import { randomUUID, createHash } from 'crypto';
import {
  DATA_DIR,
  GENERATED_DIR,
  PUBLIC_DIR,
  createEmptyStore,
  createSession,
  createMessage,
  createSpriteRecord,
  buildSessionLock,
  serializeState,
  resolvePromptAgainstContext,
  nowIso,
} from './lib/defaults.js';
import { ensureDataDirectories, loadStore, saveStore } from './lib/persistence.js';
import { createJobManager } from './lib/jobs.js';
import { getPipeline } from './lib/pipeline/index.js';

const __filename = fileURLToPath(import.meta.url);
const __dirname = path.dirname(__filename);

await ensureDataDirectories();
let store = await loadStore();
if (!store) {
  store = createEmptyStore();
}

function ensureActiveSession() {
  if (store.activeSessionId && store.sessions[store.activeSessionId]) {
    return store.sessions[store.activeSessionId];
  }
  const session = createSession();
  store.sessions[session.id] = session;
  store.activeSessionId = session.id;
  saveStore(store);
  return session;
}

ensureActiveSession();

const pipeline = await getPipeline({ dataDir: DATA_DIR, generatedDir: GENERATED_DIR, publicBasePath: '/generated' });
const jobs = createJobManager({
  store,
  pipeline,
  save: async () => saveStore(store),
});

const app = express();
app.use(express.json({ limit: '1mb' }));
app.use('/generated', express.static(GENERATED_DIR));
app.use(express.static(PUBLIC_DIR));

function currentSession() {
  return ensureActiveSession();
}

function publicState() {
  return serializeState(store);
}

app.get('/api/health', (req, res) => {
  res.json({ ok: true, pipeline: pipeline.id, time: nowIso() });
});

app.get('/api/state', (req, res) => {
  res.json({ ok: true, state: publicState() });
});

app.post('/api/chat', async (req, res) => {
  const raw = `${req.body?.message || ''}`.trim();
  if (!raw) {
    return res.status(400).json({ ok: false, error: 'message_required' });
  }

  const session = currentSession();
  const focusSprite = store.focusedSpriteId ? store.sprites[store.focusedSpriteId] : null;
  const resolved = resolvePromptAgainstContext(raw, focusSprite);
  const userMessage = createMessage({ role: 'user', content: raw, meta: { resolvedPrompt: resolved.prompt } });
  session.messages.push(userMessage);
  session.updatedAt = nowIso();
  await saveStore(store);

  const job = jobs.start({
    sessionId: session.id,
    generationAtStart: session.generation,
    schemaHashAtStart: session.lock.schemaHash,
    userMessage,
    resolved,
  });

  res.json({
    ok: true,
    job: {
      id: job.id,
      status: job.status,
      stageLabel: job.stageLabel,
      progress: job.progress,
    },
    state: publicState(),
  });
});

app.get('/api/jobs/:id', (req, res) => {
  const job = jobs.get(req.params.id);
  if (!job) {
    return res.status(404).json({ ok: false, error: 'job_not_found' });
  }
  res.json({ ok: true, job: jobs.serialize(job), state: publicState() });
});

app.post('/api/focus', async (req, res) => {
  const spriteId = req.body?.spriteId;
  if (!spriteId || !store.sprites[spriteId]) {
    return res.status(404).json({ ok: false, error: 'sprite_not_found' });
  }
  store.focusedSpriteId = spriteId;
  await saveStore(store);
  res.json({ ok: true, state: publicState() });
});

app.post('/api/session/new', async (req, res) => {
  const session = createSession();
  store.sessions[session.id] = session;
  store.activeSessionId = session.id;
  store.focusedSpriteId = null;
  await saveStore(store);
  res.json({ ok: true, state: publicState() });
});

app.put('/api/style-lock', async (req, res) => {
  const session = currentSession();
  const incoming = req.body?.styleLock || {};
  session.styleLock = {
    ...session.styleLock,
    ...incoming,
  };
  session.lock = buildSessionLock(session.styleLock);
  session.generation += 1;
  session.messages.push(
    createMessage({
      role: 'system',
      content: 'Session lock updated.',
      meta: { schemaHash: session.lock.schemaHash },
    }),
  );
  session.updatedAt = nowIso();
  await saveStore(store);
  res.json({ ok: true, state: publicState() });
});

app.post('/api/reset-demo', async (req, res) => {
  store = createEmptyStore();
  const session = createSession();
  store.sessions[session.id] = session;
  store.activeSessionId = session.id;
  jobs.clear();
  await saveStore(store);
  res.json({ ok: true, state: publicState() });
});

app.get('*', (req, res) => {
  res.sendFile(path.join(PUBLIC_DIR, 'index.html'));
});

const port = Number(process.env.PORT || 3000);
app.listen(port, () => {
  console.log(`Briefcase sprite demo listening on http://localhost:${port}`);
});
