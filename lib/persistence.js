import fs from 'fs/promises';
import path from 'path';
import { DATA_DIR, GENERATED_DIR } from './defaults.js';

const STORE_PATH = path.join(DATA_DIR, 'store.json');

export async function ensureDataDirectories() {
  await fs.mkdir(DATA_DIR, { recursive: true });
  await fs.mkdir(GENERATED_DIR, { recursive: true });
}

export async function loadStore() {
  try {
    const raw = await fs.readFile(STORE_PATH, 'utf8');
    return JSON.parse(raw);
  } catch (error) {
    return null;
  }
}

export async function saveStore(store) {
  store.updatedAt = new Date().toISOString();
  await fs.writeFile(STORE_PATH, JSON.stringify(store, null, 2));
}
