"""Idempotent VM bootstrap; credentials arrive on stdin, never command arguments."""
import hashlib
import json
import os
import re
import subprocess
import sys

CODE = '/opt/recap-code'
RENDERER = 'media/render/render.cjs'
IMPORTS = ('import media.worker,media.adapters,media.qa,media.public_package,media.reviewed_speech,'
    'app.services.recap_video.audio,app.services.recap_video.elevenlabs')


def drained():
    """Ask the worker to stop between two steps; true once it has.

    The same handshake cloud.mjs uses before it destroys the machine, so a
    render in progress is finished first.
    """
    result = subprocess.run(['docker', 'exec', 'recap-worker', 'python3', '-c',
        'from pathlib import Path; Path("/scratch/drain").touch(); print(Path("/scratch/drained").exists())'],
        capture_output=True, text=True)
    return result.returncode == 0 and result.stdout.strip() == 'True'


def lay_code(files):
    """Write the controller's copy of the worker code and return its read-only mounts."""
    for name, text in files.items():
        if not re.fullmatch(r'(?:media|api/app/services/recap_video)/(?:render/)?[a-z_]+\.(?:py|cjs|js|css|html)', name):
            raise ValueError('Unexpected worker file')
        path = os.path.join(CODE, name)
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, 'w', encoding='utf-8') as file:
            file.write(text)
    return {name: ['--mount', f'type=bind,src={CODE}/{name},dst=/opt/recap/{name},readonly'] for name in sorted(files)}


def choose_code(image, files):
    """Current code when the pinned image can load it, else only the renderer.

    The image holds the packages, so code that needs a newer one must not stop
    every video. No credentials and no network are given to this check.
    """
    mounts = lay_code(files)
    every = [arg for mount in mounts.values() for arg in mount]
    check = subprocess.run(['docker', 'run', '--rm', '--network', 'none', *every, image, 'python', '-c', IMPORTS],
        capture_output=True)
    return (every, 'current') if check.returncode == 0 else (mounts[RENDERER], 'renderer_only')


def main():
    value = json.load(sys.stdin)
    image = value['image']
    environment = value['env']
    if not re.fullmatch(r'sha256:[a-f0-9]{64}', image):
        raise ValueError('Immutable worker image required')
    if set(environment) != {'MEDIA_API_URL', 'MEDIA_WORKER_TOKEN', 'ELEVENLABS_API_KEY'}:
        raise ValueError('Unexpected worker credential')
    if any(not isinstance(v, str) or not v or '\n' in v or '\r' in v for v in environment.values()):
        raise ValueError('Invalid worker configuration')
    code = hashlib.sha256(json.dumps(value['files'], sort_keys=True).encode()).hexdigest()
    existing = subprocess.run(['docker', 'inspect', 'recap-worker'], capture_output=True)
    if existing.returncode == 0:
        container = json.loads(existing.stdout)[0]
        if container['Image'] != image:
            raise ValueError('Existing worker image differs; stop VM before replacing')
        current = (container['Config']['Labels'] or {}).get('recap.code') == code
        if not container['State']['Running']:
            if current:
                subprocess.run(['docker', 'start', 'recap-worker'], check=True, capture_output=True)
                return None
        elif current or not drained():
            return None
        # A deploy changed the code while this machine was up: replace the worker.
        subprocess.run(['docker', 'rm', '-f', 'recap-worker'], check=True, capture_output=True)
    mounts, used = choose_code(image, value['files'])
    path = '/opt/recap-worker.env'
    fd = os.open(path, os.O_CREAT | os.O_WRONLY | os.O_TRUNC, 0o600)
    with os.fdopen(fd, 'w') as file:
        file.write(''.join(k + '=' + v + '\n' for k, v in environment.items()))
    subprocess.run(['docker', 'run', '-d', '--name', 'recap-worker', '--label', 'recap.code=' + code, '--restart', 'unless-stopped',
        '--memory', '2g', '--memory-swap', '2g', '--cpus', '2', '--pids-limit', '512',
        '--mount', 'type=bind,src=/opt/recap-model,dst=/opt/model,readonly', *mounts,
        '--tmpfs', '/scratch:size=4g', '--cap-add', 'SYS_ADMIN',
        '--security-opt', 'seccomp=unconfined', '--security-opt', 'apparmor=unconfined',
        '--security-opt', 'systempaths=unconfined', '--env-file', path,
        '-e', 'TMPDIR=/scratch', image], check=True, capture_output=True)
    return used


if __name__ == '__main__':
    try:
        used = main()
        print('worker_running')
        if used:
            print('worker_code=' + used)
    except Exception:
        print('Worker startup failed; inspect image/runtime configuration', file=sys.stderr)
        sys.exit(1)
