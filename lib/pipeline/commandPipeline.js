import { spawn } from 'child_process';
import fs from 'fs/promises';
import path from 'path';

export function createCommandPipeline({ generatedDir, publicBasePath }) {
  const command = process.env.SPRITE_PIPELINE_COMMAND;
  if (!command) {
    throw new Error('SPRITE_PIPELINE_COMMAND is required for command pipeline mode');
  }

  return {
    id: 'command-pipeline',
    async generate({ jobId, prompt, styleLock, sessionLock, currentSprite, history, onProgress }) {
      onProgress({ stage: 'dispatch', label: 'Dispatching to pipeline', progress: 0.1 });
      const payload = {
        job_id: jobId,
        prompt,
        style_lock: styleLock,
        session_lock: sessionLock,
        current_sprite: currentSprite,
        history: history.map((item) => ({
          id: item.id,
          title: item.title,
          prompt: item.prompt,
          assetUrl: item.assetUrl,
        })),
        output_dir: generatedDir,
      };

      const result = await runCommand(command, payload);
      onProgress({ stage: 'verifying', label: 'Checking pipeline response', progress: 0.8 });

      if (!result.asset_path || !result.thumbnail_path) {
        throw new Error('pipeline_missing_paths');
      }

      const assetExists = await fileExists(result.asset_path);
      const thumbExists = await fileExists(result.thumbnail_path);
      if (!assetExists || !thumbExists) {
        throw new Error('pipeline_output_missing');
      }

      return {
        title: result.title || prompt,
        chatText: result.chat_text || `Here's ${result.title || prompt}.`,
        assetUrl: toPublicUrl(result.asset_path, generatedDir, publicBasePath),
        thumbnailUrl: toPublicUrl(result.thumbnail_path, generatedDir, publicBasePath),
        checks: result.checks || [],
        metadata: {
          provider: result.metadata?.provider || 'external-command',
          model: result.metadata?.model || 'custom',
          ...(result.metadata || {}),
        },
      };
    },
  };
}

function runCommand(command, payload) {
  return new Promise((resolve, reject) => {
    const child = spawn(command, { shell: true, stdio: ['pipe', 'pipe', 'pipe'] });
    let stdout = '';
    let stderr = '';
    child.stdout.on('data', (chunk) => (stdout += chunk.toString()));
    child.stderr.on('data', (chunk) => (stderr += chunk.toString()));
    child.on('error', reject);
    child.on('close', (code) => {
      if (code !== 0) {
        return reject(new Error(`pipeline_exit_${code}:${stderr.trim()}`));
      }
      try {
        resolve(JSON.parse(stdout));
      } catch (error) {
        reject(new Error(`pipeline_invalid_json:${stdout.slice(0, 200)}`));
      }
    });
    child.stdin.write(JSON.stringify(payload));
    child.stdin.end();
  });
}

async function fileExists(target) {
  try {
    await fs.access(target);
    return true;
  } catch {
    return false;
  }
}

function toPublicUrl(absPath, generatedDir, publicBasePath) {
  const rel = path.relative(generatedDir, absPath).replace(/\\/g, '/');
  return `${publicBasePath}/${rel}`;
}
