import { createMockPipeline } from './mockPipeline.js';
import { createCommandPipeline } from './commandPipeline.js';

export async function getPipeline(ctx) {
  const mode = (process.env.PIPELINE_MODE || 'mock').toLowerCase();
  if (mode === 'command') {
    return createCommandPipeline(ctx);
  }
  return createMockPipeline(ctx);
}
