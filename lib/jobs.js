import { randomUUID } from 'crypto';
import { createMessage, createSpriteRecord, nowIso } from './defaults.js';

function sleep(ms) {
  return new Promise((resolve) => setTimeout(resolve, ms));
}

export function createJobManager({ store, pipeline, save }) {
  const jobs = new Map();

  function updateJob(job, patch = {}) {
    Object.assign(job, patch, { updatedAt: nowIso() });
    return job;
  }

  async function runJob(job) {
    const session = store.sessions[job.sessionId];
    if (!session) {
      updateJob(job, { status: 'failed', stage: 'aborted', stageLabel: 'Session missing', error: 'session_missing' });
      return;
    }

    try {
      updateJob(job, { status: 'running', stage: 'starting', stageLabel: 'Starting', progress: 0.05 });
      const currentSprite = store.focusedSpriteId ? store.sprites[store.focusedSpriteId] : null;
      const history = store.gallery.slice(0, 8).map((id) => store.sprites[id]).filter(Boolean);

      const result = await pipeline.generate({
        jobId: job.id,
        prompt: job.resolved.prompt,
        styleLock: session.styleLock,
        sessionLock: session.lock,
        currentSprite,
        history,
        onProgress: ({ stage, label, progress }) => {
          updateJob(job, {
            status: 'running',
            stage: stage || job.stage,
            stageLabel: label || job.stageLabel,
            progress: progress ?? job.progress,
          });
        },
      });

      if (session.lock.schemaHash !== job.schemaHashAtStart) {
        throw new Error('schema_lock_changed');
      }
      if (session.generation !== job.generationAtStart) {
        throw new Error('generation_moved');
      }

      const nextGeneration = session.generation + 1;
      const sprite = createSpriteRecord({
        sessionId: session.id,
        prompt: job.userMessage.content,
        resolvedPrompt: job.resolved.prompt,
        result,
        generation: nextGeneration,
        schemaHash: session.lock.schemaHash,
      });

      store.sprites[sprite.id] = sprite;
      session.spriteIds.unshift(sprite.id);
      store.gallery = [sprite.id, ...store.gallery.filter((id) => id !== sprite.id)].slice(0, 24);
      store.focusedSpriteId = sprite.id;
      session.generation = nextGeneration;
      session.updatedAt = nowIso();
      session.messages.push(
        createMessage({
          role: 'assistant',
          content: result.chatText || `Here's ${result.title}.`,
          spriteId: sprite.id,
          meta: {
            provider: result.metadata?.provider || pipeline.id,
            model: result.metadata?.model || 'unknown',
            observed: true,
          },
        }),
      );
      await save();

      updateJob(job, {
        status: 'completed',
        stage: 'committed',
        stageLabel: 'Committed',
        progress: 1,
        result: { spriteId: sprite.id },
      });
    } catch (error) {
      updateJob(job, {
        status: 'failed',
        stage: 'failed',
        stageLabel: 'Failed',
        progress: 1,
        error: error.message,
      });
      session.messages.push(
        createMessage({
          role: 'assistant',
          content: `I couldn't complete that request because ${error.message.replace(/_/g, ' ')}.`,
          meta: { error: error.message },
        }),
      );
      await save();
    }
  }

  return {
    start(payload) {
      const job = {
        id: randomUUID(),
        sessionId: payload.sessionId,
        generationAtStart: payload.generationAtStart,
        schemaHashAtStart: payload.schemaHashAtStart,
        userMessage: payload.userMessage,
        resolved: payload.resolved,
        createdAt: nowIso(),
        updatedAt: nowIso(),
        status: 'queued',
        stage: 'queued',
        stageLabel: 'Queued',
        progress: 0,
        result: null,
        error: null,
      };
      jobs.set(job.id, job);
      setTimeout(() => runJob(job), 25);
      return job;
    },
    get(id) {
      return jobs.get(id) || null;
    },
    serialize(job) {
      return {
        id: job.id,
        status: job.status,
        stage: job.stage,
        stageLabel: job.stageLabel,
        progress: job.progress,
        createdAt: job.createdAt,
        updatedAt: job.updatedAt,
        result: job.result,
        error: job.error,
      };
    },
    clear() {
      jobs.clear();
    },
  };
}
