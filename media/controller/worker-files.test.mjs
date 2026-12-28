import assert from 'node:assert/strict';
import { mkdir, mkdtemp, writeFile } from 'node:fs/promises';
import { tmpdir } from 'node:os';
import path from 'node:path';
import test from 'node:test';
import { workerFiles } from './worker-files.mjs';

test('packaged worker code is read by its path inside the worker', async () => {
  const root = await mkdtemp(path.join(tmpdir(), 'worker-'));
  await mkdir(path.join(root, 'media/render'), { recursive: true });
  await writeFile(path.join(root, 'media/worker.py'), 'a');
  await assert.rejects(workerFiles(root), /missing/);
  await writeFile(path.join(root, 'media/render/render.cjs'), 'b');
  assert.deepEqual(await workerFiles(root), { 'media/worker.py': 'a', 'media/render/render.cjs': 'b' });
});
