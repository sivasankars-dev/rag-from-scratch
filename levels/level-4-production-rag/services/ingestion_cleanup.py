"""Conservative cleanup of explicitly selected, terminal failed-job manifests."""
from contextlib import contextmanager
from datetime import timedelta
import ipaddress
import re
from uuid import UUID

from botocore.exceptions import ClientError
from sqlalchemy import select, text, func, or_
from sqlalchemy.engine import make_url
from app.models import IngestionJob, Document, DocumentVersion, DocumentPublication

UUID_PATTERN = r'[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}'
KEY_PATTERN = re.compile(r'^tenants/('+UUID_PATTERN+r')/documents/('+UUID_PATTERN+
    r')/versions/('+UUID_PATTERN+r')/ingestion/('+UUID_PATTERN+
    r')/attempts/('+UUID_PATTERN+r')/manifest\.json$')


def validate_target(url, expected_database):
    url = make_url(url)
    try:
        local = url.host == 'localhost' or ipaddress.ip_address(url.host or '').is_loopback
    except ValueError:
        local = False
    if not local or url.query or not expected_database or url.database != expected_database:
        raise ValueError('cleanup_database_target_mismatch')
    return url


def parse_key(key):
    match = KEY_PATTERN.fullmatch(key)
    if not match:
        raise ValueError('not_an_attempt_manifest')
    return tuple(UUID(value) for value in match.groups())


class ReferenceGuard:
    def __init__(self, session_factory, expected_database):
        self.sessions = session_factory
        self.database = expected_database

    @contextmanager
    def check(self, key):
        tenant, document, version, job_id, attempt = parse_key(key)
        with self.sessions.begin() as s:
            if s.scalar(text('SELECT current_database()')) != self.database:
                raise ValueError('cleanup_database_target_mismatch')
            # Short operator-only maintenance lock. Blocks binding, publication,
            # reclaims and reference writes until conditional storage deletion ends.
            s.execute(text("SET LOCAL lock_timeout = '2s'"))
            s.execute(text('LOCK TABLE documents, document_versions, ingestion_jobs, '
                           'document_publications, upload_operations, upload_attempts IN SHARE MODE'))
            job = s.get(IngestionJob, job_id)
            doc = s.get(Document, document)
            ver = s.get(DocumentVersion, version)
            allowed = bool(job and doc and ver and job.tenant_id == tenant
                and job.document_id == document and job.version_id == version
                and doc.tenant_id == tenant and ver.document_id == document
                and job.status == 'FAILED' and job.lease_token is None
                and job.lease_expires_at is None and job.manifest_key is None
                and job.staging_receipt is None and doc.active_version_id is None)
            if allowed:
                allowed = not bool(s.scalar(select(IngestionJob.id).where(or_(
                    IngestionJob.manifest_key == key,
                    (IngestionJob.version_id == version) & (IngestionJob.status != 'FAILED')
                )).limit(1)))
            if allowed:
                allowed = not bool(s.scalar(select(DocumentPublication.document_id).where(or_(
                    DocumentPublication.document_id == document,
                    DocumentPublication.manifest_key == key)).limit(1)))
            if allowed:
                allowed = not bool(s.scalar(select(DocumentVersion.id).where(
                    DocumentVersion.storage_key == key).limit(1)))
            yield allowed, s.scalar(select(func.clock_timestamp()))


def cleanup_manifests(*, keys, guard, client, bucket, apply=False, limit=None):
    """No retries after errors. Every key requires a fresh guarded DB/storage check."""
    if apply:
        raise ValueError('cleanup_apply_disabled_conditional_delete_not_guaranteed')
    keys = list(dict.fromkeys(keys))
    if len(keys) > 100:
        raise ValueError('at_most_100_candidates')
    # Fail closed for versioning, including suspended buckets with historical versions.
    if client.get_bucket_versioning(Bucket=bucket).get('Status') is not None:
        raise ValueError('versioned_bucket_excluded')
    results = []
    for key in keys:
        parse_key(key)  # Source PDFs and arbitrary prefixes cannot enter deletion path.
        with guard.check(key) as (allowed, now):
            if not allowed:
                results.append({'key':key, 'outcome':'protected'})
                continue
            try:
                head = client.head_object(Bucket=bucket, Key=key)
            except ClientError as exc:
                if exc.response.get('Error', {}).get('Code') in ('NoSuchKey', '404'):
                    results.append({'key':key, 'outcome':'absent'})
                    continue
                raise
            if (head.get('ContentType') != 'application/json' or head.get('VersionId')
                    or not head.get('ETag') or not head.get('LastModified')
                    or head['LastModified'] > now - timedelta(hours=24)):
                results.append({'key':key, 'outcome':'retained'})
                continue
            results.append({'key':key, 'outcome':'would_delete'})
    return results
