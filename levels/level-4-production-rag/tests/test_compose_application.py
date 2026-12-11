"""Render-only checks: no Docker daemon, application data or network required."""
import json
import os
from pathlib import Path
import shutil
import subprocess
import pytest

LEVEL=Path(__file__).resolve().parents[1]


@pytest.fixture(scope='module')
def rendered():
    if not shutil.which('docker'):
        pytest.skip('Docker Compose CLI required for render-only checks')
    env={k:v for k,v in os.environ.items() if k in ('PATH','HOME','DOCKER_CONFIG')}
    env.update(MINIO_ACCESS_KEY='fixture-access',MINIO_SECRET_KEY='fixture-secret',
        MINIO_BUCKET='fixture-bucket',MODEL_DIRECTORY='/tmp/fixture-model',
        JWT_PUBLIC_KEY_FILE='/tmp/fixture-public.pem',JWT_ISSUER='fixture',JWT_AUDIENCE='fixture')
    base=['docker','compose','--env-file','/dev/null','-f',str(LEVEL/'compose.yaml')]
    def render(args):
        result=subprocess.run(base+args+['config','--format','json'],env=env,capture_output=True,text=True)
        assert result.returncode==0, 'Compose render failed (output withheld)'
        return json.loads(result.stdout)
    return render(['--profile','indexing']),render(['-f',str(LEVEL/'compose.app.yaml'),'--profile','application'])


def test_shared_image_separate_commands(rendered):
    _,config=rendered
    api,worker=(config['services'][name] for name in ('api','worker'))
    assert api['image']==worker['image'] and api['build']==worker['build']
    assert 'uvicorn' in api['command'] and worker['command']==['python','scripts/run_ingestion_worker.py']
    assert 'alembic' not in api['command']+worker['command']
    assert api['ports'][0]['host_ip']=='127.0.0.1'
    assert not worker.get('ports')


def test_network_secrets_and_readonly_mounts(rendered):
    _,config=rendered
    for name in ('api','worker'):
        service=config['services'][name]
        env=service['environment']
        assert '@postgres:5432/' in env['DATABASE_URL']
        assert env['MINIO_ENDPOINT']=='http://minio:9000'
        assert env['QDRANT_URL']=='http://qdrant:6333'
        assert env['ANSWER_PROVIDER']=='disabled' and 'OPENAI_API_KEY' not in env
        assert service['read_only'] and service['init']
        assert all(v['read_only'] and not v['bind'].get('create_host_path', False) for v in service['volumes'])
        assert any(v['target']=='/models/minilm' for v in service['volumes'])
    assert len(config['services']['worker']['volumes'])==1
    assert any(v['target']=='/run/keys/jwt-public.pem' for v in config['services']['api']['volumes'])


def test_existing_volumes_unchanged(rendered):
    base,config=rendered
    assert base['volumes']==config['volumes']
    for name in ('postgres','minio'):
        assert base['services'][name]==config['services'][name]


def test_build_inputs_locked_and_allowlisted():
    dockerfile=(LEVEL/'Dockerfile').read_text()
    assert dockerfile.count('@sha256:')==2
    assert 'uv sync --frozen --no-dev --no-install-project' in dockerfile
    assert 'USER 10001:10001' in dockerfile
    assert 'COPY . ' not in dockerfile and 'COPY .\n' not in dockerfile
    ignore=(LEVEL/'Dockerfile.dockerignore').read_text().splitlines()
    assert next(line for line in ignore if not line.startswith('#'))=='**'
    assert '**/.env*' in ignore and '**/*.pem' in ignore and '**/*.key' in ignore
    assert not any(line.startswith('!') and any(x in line for x in ('.env','cache','data/')) for line in ignore)
