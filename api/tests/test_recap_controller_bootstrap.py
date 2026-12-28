import hashlib
import io
import json
from types import SimpleNamespace

import pytest

from media.controller import bootstrap


def digest(files):
    return hashlib.sha256(json.dumps(files, sort_keys=True).encode()).hexdigest()


def configure(monkeypatch, image='sha256:' + 'a' * 64):
    payload = {'image': image, 'env': {'MEDIA_API_URL': 'https://api.example.test',
        'MEDIA_WORKER_TOKEN': 'synthetic-worker-token', 'ELEVENLABS_API_KEY': 'synthetic-provider-key'},
        'files': {'media/worker.py': 'print(1)', 'media/render/render.cjs': '// new'}}
    monkeypatch.setattr(bootstrap.sys, 'stdin', io.StringIO(json.dumps(payload)))
    return payload


def test_bootstrap_reconnects_without_rewriting_credentials_or_duplicate_container(monkeypatch):
    payload = configure(monkeypatch)
    calls = []
    def run(args, **kwargs):
        calls.append(args)
        return SimpleNamespace(returncode=0, stdout=json.dumps([{'Image': payload['image'], 'State': {'Running': True},
            'Config': {'Labels': {'recap.code': digest(payload['files'])}}}]))
    monkeypatch.setattr(bootstrap.subprocess, 'run', run)
    monkeypatch.setattr(bootstrap.os, 'open', lambda *a: pytest.fail('rewrote existing credentials'))
    bootstrap.main()
    assert calls == [['docker', 'inspect', 'recap-worker']]


def test_bootstrap_rejects_mutable_image_before_any_process_or_credentials(monkeypatch):
    configure(monkeypatch, 'recap:latest')
    monkeypatch.setattr(bootstrap.subprocess, 'run', lambda *a, **kw: pytest.fail('unbound image executed'))
    with pytest.raises(ValueError, match='Immutable'):
        bootstrap.main()


def test_bootstrap_refuses_conflicting_existing_image(monkeypatch):
    configure(monkeypatch)
    calls = []
    def run(args, **kwargs):
        calls.append(args)
        return SimpleNamespace(returncode=0, stdout=json.dumps([{'Image': 'sha256:' + 'b' * 64, 'State': {'Running': False}}]))
    monkeypatch.setattr(bootstrap.subprocess, 'run', run)
    with pytest.raises(ValueError, match='differs'):
        bootstrap.main()
    assert len(calls) == 1


@pytest.mark.parametrize('loads,used,mounted', [
    (True, 'current', ['media/render/render.cjs', 'media/worker.py']), (False, 'renderer_only', ['media/render/render.cjs'])])
def test_new_worker_runs_the_current_code_and_keeps_secrets_out_of_argv(monkeypatch, tmp_path, loads, used, mounted):
    # Mutation: start code the pinned image cannot load, or hand its check the keys.
    configure(monkeypatch)
    monkeypatch.setattr(bootstrap, 'CODE', str(tmp_path/'code'))
    calls = []
    def run(args, **kwargs):
        calls.append(args)
        return SimpleNamespace(returncode=int(args[1]=='inspect' or '--rm' in args and not loads), stdout='')
    monkeypatch.setattr(bootstrap.subprocess, 'run', run)
    original_open = bootstrap.os.open
    monkeypatch.setattr(bootstrap.os, 'open', lambda path, flags, mode: original_open(tmp_path/'env', flags, mode))
    assert bootstrap.main() == used
    _, check, command = calls
    assert '--env-file' not in check and check[check.index('--network')+1] == 'none'
    mounts = [command[i+1] for i, arg in enumerate(command) if arg == '--mount']
    assert mounts == ['type=bind,src=/opt/recap-model,dst=/opt/model,readonly',
        *(f'type=bind,src={tmp_path}/code/{name},dst=/opt/recap/{name},readonly' for name in mounted)]
    assert (tmp_path/'code/media/render/render.cjs').read_text() == '// new'
    for args in (check, command):
        assert 'synthetic-worker-token' not in ' '.join(args) and 'synthetic-provider-key' not in ' '.join(args)
    assert (tmp_path/'env').stat().st_mode & 0o777 == 0o600


@pytest.mark.parametrize('name', ['../etc/passwd', 'media/../x.py', '/media/x.py', 'media/node_modules/x.js'])
def test_code_is_only_written_where_the_worker_keeps_it(monkeypatch, tmp_path, name):
    monkeypatch.setattr(bootstrap, 'CODE', str(tmp_path/'code'))
    with pytest.raises(ValueError, match='Unexpected worker file'):
        bootstrap.lay_code({name: 'x'})
    assert not (tmp_path/'code').exists()


def test_the_controller_carries_every_file_the_worker_image_copies():
    # Mutation: add worker code that a push to main silently leaves behind.
    from pathlib import Path
    root = Path(__file__).resolve().parents[2]
    controller = (root/'media/controller/Dockerfile').read_text()
    for line in (root/'media/Dockerfile').read_text().splitlines():
        if line.startswith('COPY api/app/'):
            assert line.split()[1] in controller
    for file in (root/'media/render').iterdir():
        if file.is_file():
            assert f'media/render/{file.name}' in controller
    assert 'COPY media/*.py worker/media/' in controller


@pytest.mark.parametrize('running,finished,replaced', [(True, 'False', False), (True, 'True', True), (False, '', True)])
def test_a_deploy_replaces_a_running_worker_only_between_two_steps(monkeypatch, tmp_path, running, finished, replaced):
    # Mutation: keep refusing videos with old code, or stop a render halfway.
    payload = configure(monkeypatch)
    monkeypatch.setattr(bootstrap, 'CODE', str(tmp_path/'code'))
    calls = []
    def run(args, **kwargs):
        calls.append(args[1])
        old = json.dumps([{'Image': payload['image'], 'State': {'Running': running}, 'Config': {'Labels': None}}])
        return SimpleNamespace(returncode=0, stdout=old if args[1] == 'inspect' else finished)
    monkeypatch.setattr(bootstrap.subprocess, 'run', run)
    original_open = bootstrap.os.open
    monkeypatch.setattr(bootstrap.os, 'open', lambda path, flags, mode: original_open(tmp_path/'env', flags, mode))
    assert bootstrap.main() == ('current' if replaced else None)
    assert calls == ['inspect', *(['exec'] if running else []), *(['rm', 'run', 'run'] if replaced else [])]
