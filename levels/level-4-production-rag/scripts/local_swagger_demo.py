"""Explicit local-only Swagger identity setup; never an API authentication endpoint."""
import argparse
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
import hashlib
import stat
import ipaddress
import json
import os
from pathlib import Path
import shlex
import sys
import tempfile
from urllib.parse import urlsplit
from uuid import UUID, uuid4

import jwt
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import rsa
from sqlalchemy import select, text
from sqlalchemy.engine import make_url
from sqlalchemy.orm import Session

from app.config import ENV_FILE, load_database_url
from app.database import create_db_engine
from app.models import User, Tenant, Membership, Document, UploadOperation

LEVEL = ENV_FILE.parent
REPO = LEVEL.parents[1]


class DemoError(ValueError):
    """Only authored, non-secret diagnostics may be displayed."""


def loopback(host):
    if host == 'localhost':
        return True
    try:
        return ipaddress.ip_address(host or '').is_loopback
    except ValueError:
        return False


def database_url():
    url = make_url(load_database_url())
    # Reject libpq query overrides (host, service, database, etc.).
    if not loopback(url.host) or url.database != 'rag_level4' or url.query:
        raise DemoError('Only an explicit loopback rag_level4 URL without query overrides is allowed')
    return url


@contextmanager
def guarded_session():
    engine = create_db_engine(database_url())
    try:
        with Session(engine) as session, session.begin():
            if session.scalar(text('SELECT current_database()')) != 'rag_level4':
                raise DemoError('Connected database must be rag_level4')
            yield session
    finally:
        engine.dispose()


def local_services():
    for name, default in [('MINIO_ENDPOINT', ''), ('QDRANT_URL', 'http://127.0.0.1:6333')]:
        url = urlsplit(os.getenv(name, default))
        if url.scheme not in ('http', 'https') or not loopback(url.hostname) or url.username or url.password:
            raise DemoError(name + ' must be a loopback HTTP endpoint')


def save(path, value):
    with os.fdopen(os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600), 'w') as stream:
        stream.write(value)


def read_state(path):
    path = Path(path).absolute()
    secure_file(path)
    path = path.resolve()
    if path.is_relative_to(REPO.resolve()):
        raise DemoError('Demo state must be outside the repository')
    state = json.loads(path.read_text())
    for key in ('user_id', 'tenant_id'):
        UUID(state[key])
    if state['marker'] != 'swagger-demo-' + state['tenant_id']:
        raise DemoError('Invalid demo marker')
    if state.get('database_target') != target_id():
        raise DemoError('Database target differs from demo state (or legacy state is unbound); retain all files')
    return path, state


def target_id():
    url = database_url()
    # No password persisted. Strict endpoint/user binding; localhost aliases differ.
    return hashlib.sha256(json.dumps([url.drivername, url.host, url.port or 5432,
                                      url.database, url.username]).encode()).hexdigest()


def secure_file(path):
    path = Path(path)
    info, parent = path.lstat(), path.parent.lstat()
    if (not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid()
            or stat.S_IMODE(info.st_mode) != 0o600
            or not stat.S_ISDIR(parent.st_mode) or parent.st_uid != os.getuid()
            or stat.S_IMODE(parent.st_mode) != 0o700):
        raise DemoError('Demo files must be owned by this user with modes 0600 in a 0700 directory')


def signing_key(path, state):
    for name in ('private.pem', 'public.pem'):
        secure_file(path.parent/name)
    private = serialization.load_pem_private_key((path.parent/'private.pem').read_bytes(), password=None)
    public_bytes = (path.parent/'public.pem').read_bytes()
    public = serialization.load_pem_public_key(public_bytes)
    if (not isinstance(private, rsa.RSAPrivateKey)
            or not isinstance(public, rsa.RSAPublicKey)
            or private.public_key().public_numbers() != public.public_numbers()
            or hashlib.sha256(public_bytes).hexdigest() != state.get('public_key_sha256')):
        raise DemoError('Demo signing key does not match the pinned serve public key')
    return private


def issue_token(state, key):
    now = datetime.now(timezone.utc)
    return jwt.encode(dict(sub=state['user_id'], iss=state['issuer'], aud=state['audience'],
                           iat=now, exp=now+timedelta(minutes=15), jti=str(uuid4())), key, algorithm='RS256')


def verify_identity(session, state):
    user, tenant = UUID(state['user_id']), UUID(state['tenant_id'])
    u, t = session.get(User, user), session.get(Tenant, tenant)
    m = session.get(Membership, (tenant, user))
    if (not u or not t or not m or u.status != 'ACTIVE' or t.status != 'ACTIVE'
            or m.status != 'ACTIVE' or u.name != state['marker'] or t.name != state['marker']
            or u.email != str(user)+'@example.test'):
        raise DemoError('Demo identity is missing, changed or inactive; no token issued')


def reauthorize(path):
    path, state = read_state(path)
    key = signing_key(path, state)
    with guarded_session() as session:
        verify_identity(session, state)
    print('Bearer token (15 minutes; paste token only into Authorize):', issue_token(state, key))


def adopt(path):
    """Adopt legacy identity into a new key directory; never overwrite legacy files."""
    database_url()
    path = Path(path).absolute()
    secure_file(path)
    path = path.resolve()
    if path.is_relative_to(REPO.resolve()):
        raise DemoError('Demo state must be outside the repository')
    state = json.loads(path.read_text())
    for field in ('user_id', 'tenant_id'):
        UUID(state[field])
    if state['marker'] != 'swagger-demo-' + state['tenant_id']:
        raise DemoError('Invalid demo marker')
    if 'database_target' in state or 'public_key_sha256' in state:
        raise DemoError('State is not legacy; use reauthorize with the bound state')
    if not all(isinstance(state.get(k), str) and state[k].strip() for k in ('issuer', 'audience')):
        raise DemoError('Legacy issuer/audience missing')
    target = target_id()
    # Read-only identity checks on the guarded transaction connection, before files.
    with guarded_session() as session:
        verify_identity(session, state)
    if target_id() != target:
        raise DemoError('Database target changed during adoption; legacy state preserved')
    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    public = key.public_key().public_bytes(serialization.Encoding.PEM,
                                          serialization.PublicFormat.SubjectPublicKeyInfo)
    updated = {k: state[k] for k in ('user_id', 'tenant_id', 'marker', 'issuer', 'audience')}
    updated.update(database_target=target, public_key_sha256=hashlib.sha256(public).hexdigest())
    directory = Path(tempfile.mkdtemp(prefix='rag-swagger-', dir='/tmp')).resolve()
    os.chmod(directory, 0o700)
    # Fresh directory is the adoption receipt. Legacy files remain intact on failure.
    print('Adoption directory (retain if interrupted):', directory, flush=True)
    save(directory/'private.pem', key.private_bytes(serialization.Encoding.PEM,
        serialization.PrivateFormat.PKCS8, serialization.NoEncryption()).decode())
    save(directory/'public.pem', public.decode())
    save(directory/'state.json', json.dumps(updated))
    signing_key(directory/'state.json', updated)
    command = [sys.executable, str(Path(__file__).resolve())]
    for action in ('serve', 'reauthorize', 'cleanup'):
        print(action + ':', 'PYTHONPATH='+shlex.quote(str(LEVEL))+' '+shlex.join(
            command+[action, str(directory/'state.json')]))
    print('Tenant ID:', updated['tenant_id'])
    print('Bearer token (15 minutes; paste token only into Authorize):', issue_token(updated, key))


def setup():
    database_url()
    local_services()
    issuer = os.getenv('JWT_ISSUER', '').strip()
    audience = os.getenv('JWT_AUDIENCE', '').strip()
    if not issuer or not audience:
        raise DemoError('JWT_ISSUER and JWT_AUDIENCE must be configured')
    directory = Path(tempfile.mkdtemp(prefix='rag-swagger-', dir='/tmp')).resolve()
    os.chmod(directory, 0o700)
    if directory.is_relative_to(REPO.resolve()):
        raise DemoError('Temporary directory must be outside repository')
    user, tenant = str(uuid4()), str(uuid4())
    state = dict(user_id=user, tenant_id=tenant, marker='swagger-demo-'+tenant,
                 issuer=issuer, audience=audience, database_target=target_id())
    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    save(directory/'private.pem', key.private_bytes(serialization.Encoding.PEM,
        serialization.PrivateFormat.PKCS8, serialization.NoEncryption()).decode())
    save(directory/'public.pem', key.public_key().public_bytes(
        serialization.Encoding.PEM, serialization.PublicFormat.SubjectPublicKeyInfo).decode())
    state['public_key_sha256'] = hashlib.sha256((directory/'public.pem').read_bytes()).hexdigest()
    save(directory/'state.json', json.dumps(state))
    print('Cleanup state (retain even if setup fails):', directory/'state.json', flush=True)
    with guarded_session() as session:
        session.add_all([User(id=UUID(user), name=state['marker'], email=user+'@example.test', status='ACTIVE'),
                         Tenant(id=UUID(tenant), name=state['marker'], status='ACTIVE')])
        session.flush()
        session.add(Membership(user_id=UUID(user), tenant_id=UUID(tenant), status='ACTIVE'))
    token = issue_token(state, key)
    command = [sys.executable, str(Path(__file__).resolve()), 'serve', str(directory/'state.json')]
    print('Start API:', 'PYTHONPATH='+shlex.quote(str(LEVEL))+' '+shlex.join(command))
    print('Swagger: http://127.0.0.1:8000/docs')
    print('Tenant ID:', tenant)
    print('Bearer token (15 minutes; paste token only into Authorize):', token)
    print('Reauthorize:', 'PYTHONPATH='+shlex.quote(str(LEVEL))+' '+shlex.join(command[:-2]+['reauthorize', str(directory/'state.json')]))
    print('Cleanup:', 'PYTHONPATH='+shlex.quote(str(LEVEL))+' '+shlex.join(command[:-2]+['cleanup', str(directory/'state.json')]))


def cleanup(path):
    path, state = read_state(path)
    user, tenant = UUID(state['user_id']), UUID(state['tenant_id'])
    with guarded_session() as session:
        u = session.scalar(select(User).where(User.id == user).with_for_update())
        t = session.scalar(select(Tenant).where(Tenant.id == tenant).with_for_update())
        memberships = session.scalars(select(Membership).where(
            (Membership.user_id == user) | (Membership.tenant_id == tenant)).with_for_update()).all()
        if ((u and (u.name != state['marker'] or u.email != str(user)+'@example.test'))
                or (t and t.name != state['marker'])
                or any(m.user_id != user or m.tenant_id != tenant for m in memberships)):
            raise DemoError('Identity differs from demo state; nothing deleted')
        if (session.scalar(select(Document.id).where(Document.tenant_id == tenant).limit(1))
                or session.scalar(select(UploadOperation.id).where(UploadOperation.tenant_id == tenant).limit(1))):
            raise DemoError('Upload/document records exist: cleanup refused; retain state for exact artifact review')
        for membership in memberships:
            session.delete(membership)
        session.flush()
        if t: session.delete(t)
        if u: session.delete(u)
    # DB commit succeeded. Only remove the two exact files we created.
    (path.parent/'private.pem').unlink(missing_ok=True)
    (path.parent/'public.pem').unlink(missing_ok=True)
    path.unlink()
    try: path.parent.rmdir()
    except OSError: pass
    print('Demo identity removed. No MinIO or Qdrant artifacts were deleted.')


def serve(path):
    path, state = read_state(path)
    local_services()
    signing_key(path, state)
    with guarded_session() as session:
        verify_identity(session, state)
    os.environ.update(JWT_PUBLIC_KEY_PATH=str(path.parent/'public.pem'),
                      JWT_ISSUER=state['issuer'], JWT_AUDIENCE=state['audience'],
                      ANSWER_PROVIDER='disabled')
    import uvicorn
    uvicorn.run('app.main:app', host='127.0.0.1', port=8000)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('action', choices=['setup', 'serve', 'cleanup', 'reauthorize', 'adopt'])
    parser.add_argument('state', nargs='?')
    args = parser.parse_args()
    try:
        if args.action == 'setup':
            setup()
        else:
            if not args.state: parser.error('state.json path required')
            {'serve': serve, 'cleanup': cleanup, 'reauthorize': reauthorize, 'adopt': adopt}[args.action](args.state)
    except DemoError as exc:
        # Only authored guard messages are useful; other exception details may contain credentials.
        print(str(exc), file=sys.stderr)
        raise SystemExit(1) from None
    except Exception:
        print('Demo failed; retain state. Do not retry an uncertain setup commit blindly.', file=sys.stderr)
        raise SystemExit(1) from None


if __name__ == '__main__':
    main()
