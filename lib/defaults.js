import path from 'path';
import { fileURLToPath } from 'url';
import { randomUUID, createHash } from 'crypto';

const __filename = fileURLToPath(import.meta.url);
const __dirname = path.dirname(__filename);
export const ROOT_DIR = path.resolve(__dirname, '..');
export const DATA_DIR = path.join(ROOT_DIR, 'data');
export const GENERATED_DIR = path.join(DATA_DIR, 'generated');
export const PUBLIC_DIR = path.join(ROOT_DIR, 'public');

export const DEFAULT_STYLE_LOCK = {
  artStyle: 'muted pixel art',
  palette: 'autumn dusk',
  resolution: '96x96',
  animation: '2-4 frame idle sway',
  outputFormat: 'gif',
};

export function nowIso() {
  return new Date().toISOString();
}

export function sha256String(value) {
  return `sha256:${createHash('sha256').update(value).digest('hex')}`;
}

export function buildSessionLock(styleLock) {
  const payload = {
    version: 1,
    styleLock,
    allowedOps: ['generate_sprite', 'revise_sprite', 'focus_reel_item'],
    capabilities: {
      canvas: true,
      gallery: true,
      styleLockEditing: true,
    },
    invariants: ['output_must_be_gif', 'result_must_include_thumbnail'],
    evidencePolicy: {
      generation: 'observed',
      revisions: 'derived',
    },
  };
  return {
    ...payload,
    schemaHash: sha256String(JSON.stringify(payload)),
  };
}

export function createSession() {
  const styleLock = { ...DEFAULT_STYLE_LOCK };
  const session = {
    id: randomUUID(),
    createdAt: nowIso(),
    updatedAt: nowIso(),
    generation: 0,
    styleLock,
    lock: buildSessionLock(styleLock),
    messages: [
      createMessage({
        role: 'assistant',
        content: 'Describe a character idea and I will place one animated sprite on the canvas.',
      }),
    ],
    spriteIds: [],
  };
  return session;
}

export function createEmptyStore() {
  return {
    version: 1,
    activeSessionId: null,
    sessions: {},
    sprites: {},
    gallery: [],
    focusedSpriteId: null,
    createdAt: nowIso(),
    updatedAt: nowIso(),
  };
}

export function createMessage({ role, content, spriteId = null, meta = {} }) {
  return {
    id: randomUUID(),
    role,
    content,
    spriteId,
    meta,
    ts: nowIso(),
  };
}

export function createSpriteRecord({ sessionId, prompt, resolvedPrompt, result, generation, schemaHash }) {
  return {
    id: randomUUID(),
    sessionId,
    createdAt: nowIso(),
    prompt,
    resolvedPrompt,
    title: result.title,
    assetUrl: result.assetUrl,
    thumbnailUrl: result.thumbnailUrl,
    provider: result.metadata?.provider || 'unknown',
    model: result.metadata?.model || 'unknown',
    metadata: result.metadata || {},
    checks: result.checks || [],
    generation,
    schemaHash,
  };
}

const HEROES = ['spider-man', 'captain america', 'thor', 'iron man', 'batman', 'wonder woman', 'superman', 'hulk'];
const ANIMALS = ['fox', 'bear', 'goat', 'raccoon', 'cat', 'owl', 'shark', 'crow', 'wolf', 'rabbit'];

export function resolvePromptAgainstContext(rawPrompt, focusSprite) {
  const lower = rawPrompt.toLowerCase();
  const hasHero = HEROES.some((h) => lower.includes(h));
  const hasAnimal = ANIMALS.some((a) => lower.includes(a));
  const revisionLike = /^(make|now|more|less|try|adjust|give|add)\b/i.test(rawPrompt) || /\b(him|her|them|it)\b/i.test(rawPrompt);
  let prompt = rawPrompt;
  if ((!hasHero || !hasAnimal) && revisionLike && focusSprite) {
    prompt = `${focusSprite.resolvedPrompt || focusSprite.prompt}; revision: ${rawPrompt}`;
  }
  return {
    prompt,
    titleHint: titleCase(prompt.replace(/; revision:/i, ' — ')),
  };
}

export function titleCase(value) {
  return value
    .split(/\s+/)
    .map((part) => {
      if (part.toLowerCase() === 'as') return 'as';
      if (part.toLowerCase() === 'of') return 'of';
      if (!part) return part;
      return part[0].toUpperCase() + part.slice(1);
    })
    .join(' ')
    .replace(/Spider-man/g, 'Spider-Man')
    .replace(/Batman/g, 'Batman')
    .replace(/Iron man/g, 'Iron Man')
    .replace(/Captain america/g, 'Captain America');
}

function publicSprite(sprite) {
  if (!sprite) return null;
  return {
    id: sprite.id,
    title: sprite.title,
    assetUrl: sprite.assetUrl,
    thumbnailUrl: sprite.thumbnailUrl,
    prompt: sprite.prompt,
    resolvedPrompt: sprite.resolvedPrompt,
    sessionId: sprite.sessionId,
    checks: sprite.checks,
    generation: sprite.generation,
    metadata: sprite.metadata,
    provider: sprite.provider,
    model: sprite.model,
    createdAt: sprite.createdAt,
  };
}

function publicMessage(store, message) {
  return {
    ...message,
    sprite: message.spriteId ? publicSprite(store.sprites[message.spriteId]) : null,
  };
}

export function serializeState(store) {
  const activeSession = store.sessions[store.activeSessionId] || null;
  return {
    activeSessionId: store.activeSessionId,
    focusedSpriteId: store.focusedSpriteId,
    activeSession: activeSession
      ? {
          id: activeSession.id,
          generation: activeSession.generation,
          createdAt: activeSession.createdAt,
          updatedAt: activeSession.updatedAt,
          styleLock: activeSession.styleLock,
          lock: activeSession.lock,
          messages: activeSession.messages.map((msg) => publicMessage(store, msg)),
          spriteIds: [...activeSession.spriteIds],
        }
      : null,
    focusedSprite: store.focusedSpriteId ? publicSprite(store.sprites[store.focusedSpriteId]) : null,
    gallery: store.gallery
      .map((id) => publicSprite(store.sprites[id]))
      .filter(Boolean),
  };
}
