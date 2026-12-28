import { readFile, readdir } from 'node:fs/promises';
import path from 'node:path';
import { fileURLToPath } from 'node:url';

/** The worker code packaged beside this controller, as { 'media/qa.py': text }. */
export async function workerFiles(root = fileURLToPath(new URL('./worker/', import.meta.url))) {
  /** @type {Record<string, string>} */
  const files = {};
  for (const entry of await readdir(root, { recursive: true, withFileTypes: true })) {
    if (!entry.isFile()) continue;
    const file = path.join(entry.parentPath, entry.name);
    files[path.relative(root, file)] = await readFile(file, 'utf8');
  }
  if (!files['media/worker.py'] || !files['media/render/render.cjs']) throw new Error('Worker code missing from controller');
  return files;
}
