import importlib.util
from pathlib import Path
import pytest

spec = importlib.util.spec_from_file_location('demo', Path(__file__).resolve().parents[1]/'scripts/local_swagger_demo.py')
demo = importlib.util.module_from_spec(spec)
spec.loader.exec_module(demo)


@pytest.mark.parametrize('url', [
    'postgresql://localhost/rag_level4', 'postgresql://127.0.0.1/rag_level4',
    'postgresql://[::1]/rag_level4'])
def test_local_target_allowed(monkeypatch, url):
    monkeypatch.setattr(demo, 'load_database_url', lambda:url)
    assert demo.database_url().database == 'rag_level4'


@pytest.mark.parametrize('url', [
    'postgresql://example.com/rag_level4', 'postgresql://localhost/other',
    'postgresql:///rag_level4', 'postgresql://localhost/rag_level4?host=remote'])
def test_nonlocal_or_ambiguous_target_rejected(monkeypatch, url):
    monkeypatch.setattr(demo, 'load_database_url', lambda:url)
    with pytest.raises(ValueError): demo.database_url()


def test_wrong_connected_database_never_yields(monkeypatch):
    class Engine:
        disposed = False
        def dispose(self): self.disposed = True
    engine = Engine()
    class FakeSession:
        def __init__(self, engine): pass
        def __enter__(self): return self
        def __exit__(self, *args): pass
        def begin(self): return self
        def scalar(self, statement): return 'wrong_database'
    monkeypatch.setattr(demo, 'database_url', lambda:None)
    monkeypatch.setattr(demo, 'create_db_engine', lambda url:engine)
    monkeypatch.setattr(demo, 'Session', FakeSession)
    with pytest.raises(ValueError):
        with demo.guarded_session(): pytest.fail('write scope entered')
    assert engine.disposed


@pytest.fixture
def state_bundle(tmp_path, monkeypatch):
    import json, hashlib, os
    from uuid import uuid4
    from cryptography.hazmat.primitives import serialization
    from cryptography.hazmat.primitives.asymmetric import rsa
    os.chmod(tmp_path, 0o700)
    monkeypatch.setattr(demo, 'target_id', lambda:'target-a')
    uid, tid = str(uuid4()), str(uuid4())
    state = dict(user_id=uid, tenant_id=tid, marker='swagger-demo-'+tid,
                 issuer='local-tests', audience='swagger', database_target='target-a')
    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    public = key.public_key().public_bytes(serialization.Encoding.PEM, serialization.PublicFormat.SubjectPublicKeyInfo)
    demo.save(tmp_path/'public.pem', public.decode())
    demo.save(tmp_path/'private.pem', key.private_bytes(serialization.Encoding.PEM,
        serialization.PrivateFormat.PKCS8, serialization.NoEncryption()).decode())
    state['public_key_sha256'] = hashlib.sha256(public).hexdigest()
    path = tmp_path/'state.json'
    demo.save(path, json.dumps(state))
    return path, state, key


def fake_session(monkeypatch, state, artifact=False):
    from types import SimpleNamespace
    from contextlib import contextmanager
    u = SimpleNamespace(name=state['marker'],email=state['user_id']+'@example.test',status='ACTIVE')
    t = SimpleNamespace(name=state['marker'],status='ACTIVE')
    m = SimpleNamespace(user_id=demo.UUID(state['user_id']),tenant_id=demo.UUID(state['tenant_id']),status='ACTIVE')
    class Session:
        deleted = []
        def get(self, model, identity): return {demo.User:u,demo.Tenant:t,demo.Membership:m}[model]
        def scalar(self, statement):
            model = statement.column_descriptions[0]['entity']
            return {demo.User:u,demo.Tenant:t,demo.Document:True if artifact else None,demo.UploadOperation:None}[model]
        def scalars(self, statement): return SimpleNamespace(all=lambda:[m])
        def delete(self, row): self.deleted.append(row)
        def flush(self): pass
    session=Session()
    @contextmanager
    def guarded(): yield session
    monkeypatch.setattr(demo, 'guarded_session', guarded)
    return session


def test_reauthorize_same_identity_and_serve_key(state_bundle, monkeypatch, capsys):
    import jwt
    path,state,key=state_bundle
    fake_session(monkeypatch,state)
    first=demo.issue_token(state,key)
    demo.reauthorize(path)
    renewed=capsys.readouterr().out.split(': ',1)[1].strip()
    from services.jwt_verifier import verify_access_token
    for token in (first,renewed):
        claims=verify_access_token(token=token, public_key=(path.parent/'public.pem').read_bytes(),issuer=state['issuer'],audience=state['audience'])
        assert claims['sub']==state['user_id']
        assert claims['exp']-claims['iat']==900
    assert first != renewed
    monkeypatch.setattr(demo,'local_services',lambda:None)
    import uvicorn
    monkeypatch.setattr(uvicorn,'run',lambda *a,**kw:None)
    for name in ('JWT_PUBLIC_KEY_PATH','JWT_ISSUER','JWT_AUDIENCE','ANSWER_PROVIDER'):
        monkeypatch.setenv(name,'before')
    demo.serve(path)
    assert demo.os.environ['JWT_PUBLIC_KEY_PATH']==str(path.parent/'public.pem')
    assert demo.os.environ['JWT_ISSUER']==state['issuer']


def test_mismatched_target_retains_files(state_bundle, monkeypatch):
    path,state,key=state_bundle
    monkeypatch.setattr(demo,'target_id',lambda:'other-target')
    for action in (demo.cleanup,demo.reauthorize,demo.serve):
        with pytest.raises(demo.DemoError,match='Database target differs'): action(path)
    assert path.exists() and (path.parent/'private.pem').exists()


@pytest.mark.parametrize('artifact',[False,True])
def test_cleanup_exact_or_refused(state_bundle,monkeypatch,artifact,capsys):
    path,state,key=state_bundle
    session=fake_session(monkeypatch,state,artifact)
    if artifact:
        with pytest.raises(demo.DemoError,match='cleanup refused'): demo.cleanup(path)
        assert not session.deleted and path.exists() and (path.parent/'private.pem').exists()
    else:
        demo.cleanup(path)
        assert len(session.deleted)==3
        assert not path.exists() and not (path.parent/'private.pem').exists()
    capsys.readouterr()


def test_wrong_key_or_permissions_refused(state_bundle):
    path,state,key=state_bundle
    assert demo.signing_key(path,state).public_key().public_numbers()==key.public_key().public_numbers()
    with pytest.raises(demo.DemoError,match='pinned'):
        demo.signing_key(path,{**state,'public_key_sha256':'wrong'})
    (path.parent/'private.pem').chmod(0o644)
    with pytest.raises(demo.DemoError,match='0600'): demo.signing_key(path,state)


@pytest.fixture
def legacy_bundle(state_bundle):
    import json
    path, state, key = state_bundle
    legacy = {k:v for k,v in state.items() if k not in ('database_target','public_key_sha256')}
    path.write_text(json.dumps(legacy))
    (path.parent/'private.pem').unlink()
    return path, legacy


def test_adoption_preserves_identity_and_legacy_files(legacy_bundle, monkeypatch, tmp_path, capsys):
    import json
    from services.jwt_verifier import verify_access_token
    path,state=legacy_bundle
    original=path.read_bytes()
    old_public=(path.parent/'public.pem').read_bytes()
    session=fake_session(monkeypatch,state)
    destination=tmp_path/'adopted'
    destination.mkdir(mode=0o700)
    monkeypatch.setattr(demo,'database_url',lambda:None)
    monkeypatch.setattr(demo.tempfile,'mkdtemp',lambda **kw:str(destination))
    demo.adopt(path)
    output=capsys.readouterr().out
    token=output.split('Bearer token (15 minutes; paste token only into Authorize): ',1)[1].strip()
    newpath,newstate=demo.read_state(destination/'state.json')
    claims=verify_access_token(token=token,public_key=(destination/'public.pem').read_bytes(),issuer=state['issuer'],audience=state['audience'])
    assert claims['sub']==state['user_id'] and newstate['tenant_id']==state['tenant_id']
    assert demo.signing_key(newpath,newstate)
    assert str(newpath) in output and 'serve:' in output
    assert path.read_bytes()==original and (path.parent/'public.pem').read_bytes()==old_public
    assert not session.deleted
    assert (destination/'private.pem').stat().st_mode & 0o777 == 0o600


@pytest.mark.parametrize('failure',['target','connected_database','missing','inactive'])
def test_adoption_refusal_keeps_legacy(legacy_bundle,monkeypatch,failure):
    from contextlib import contextmanager
    path,state=legacy_bundle
    original=path.read_bytes()
    monkeypatch.setattr(demo,'database_url',lambda:None)
    session=fake_session(monkeypatch,state)
    def forbidden(**kw): pytest.fail('Created directory before verification')
    monkeypatch.setattr(demo.tempfile,'mkdtemp',forbidden)
    if failure=='target':
        def wrong(): raise demo.DemoError('Wrong database target')
        monkeypatch.setattr(demo,'database_url',wrong)
    elif failure=='connected_database':
        @contextmanager
        def wrong_connection():
            raise demo.DemoError('Connected database must be rag_level4')
            yield
        monkeypatch.setattr(demo,'guarded_session',wrong_connection)
    elif failure=='missing': monkeypatch.setattr(session,'get',lambda *a:None)
    else: session.get(demo.User,None).status='DISABLED'
    with pytest.raises(demo.DemoError): demo.adopt(path)
    assert path.read_bytes()==original
    assert not (path.parent/'private.pem').exists()
