import { createHash } from 'crypto';
import { spawn } from 'child_process';
import path from 'path';
import { titleCase } from '../defaults.js';

function sleep(ms) {
  return new Promise((resolve) => setTimeout(resolve, ms));
}

function hashInt(input) {
  const hex = createHash('sha256').update(input).digest('hex').slice(0, 8);
  return parseInt(hex, 16);
}

export function createMockPipeline({ generatedDir, publicBasePath }) {
  return {
    id: 'mock-pipeline',
    async generate({ jobId, prompt, styleLock, currentSprite, history, onProgress }) {
      const slugBase = prompt.toLowerCase().replace(/[^a-z0-9]+/g, '-').replace(/(^-|-$)/g, '').slice(0, 48) || 'sprite';
      const seed = hashInt(`${prompt}:${styleLock.artStyle}:${styleLock.palette}`);
      const needsRetry = seed % 5 === 0;
      const gifName = `${Date.now()}-${jobId}-${slugBase}.gif`;
      const thumbName = `${Date.now()}-${jobId}-${slugBase}-thumb.png`;
      const gifPath = path.join(generatedDir, gifName);
      const thumbPath = path.join(generatedDir, thumbName);

      onProgress({ stage: 'generating', label: 'Generating sprite', progress: 0.15 });
      await sleep(450);
      if (needsRetry) {
        onProgress({ stage: 'adjusting', label: 'Adjusting silhouette', progress: 0.35 });
        await runGenerator({ prompt, styleLock, gifPath, thumbPath, variant: 0 });
        await sleep(350);
        onProgress({ stage: 'retry', label: 'Retrying with tighter lock', progress: 0.52 });
        await runGenerator({ prompt, styleLock, gifPath, thumbPath, variant: 1 });
      } else {
        await runGenerator({ prompt, styleLock, gifPath, thumbPath, variant: 1 });
      }

      onProgress({ stage: 'verifying', label: 'Running consistency checks', progress: 0.84 });
      await sleep(250);
      onProgress({ stage: 'assembling', label: 'Committing result', progress: 0.93 });
      await sleep(150);

      const title = titleCase(prompt.split(';')[0].trim().replace(/\s+/g, ' '));
      return {
        title,
        chatText: `Here's ${title}.`,
        assetUrl: `${publicBasePath}/${gifName}`,
        thumbnailUrl: `${publicBasePath}/${thumbName}`,
        checks: [
          {
            name: 'palette',
            pass: true,
            detail: `Locked to ${styleLock.palette}`,
          },
          {
            name: 'idle_loop',
            pass: true,
            detail: styleLock.animation,
          },
          {
            name: 'consistency',
            pass: true,
            detail: needsRetry ? 'Recovered after one retry' : 'Passed first pass',
          },
        ],
        metadata: {
          provider: 'mock-generator',
          model: 'placeholder-gif-v1',
          retryCount: needsRetry ? 1 : 0,
        },
      };
    },
  };
}

function runGenerator({ prompt, styleLock, gifPath, thumbPath, variant }) {
  return new Promise((resolve, reject) => {
    const scriptPath = path.resolve('scripts/mock_sprite_generator.py');
    const payload = JSON.stringify({
      prompt,
      styleLock,
      gifPath,
      thumbPath,
      variant,
    });
    const child = spawn('python3', [scriptPath], { stdio: ['pipe', 'pipe', 'pipe'] });
    let stderr = '';
    child.stderr.on('data', (chunk) => (stderr += chunk.toString()));
    child.on('error', reject);
    child.on('close', (code) => {
      if (code !== 0) {
        return reject(new Error(`mock_generator_failed:${stderr}`));
      }
      resolve();
    });
    child.stdin.write(payload);
    child.stdin.end();
  });
}
