"""One foreground job plus a heartbeat thread. Never imported by API startup."""
from contextlib import contextmanager
from dataclasses import dataclass
import logging
import math
import os
from threading import Event, Thread
from sqlalchemy import select
from sqlalchemy.exc import SQLAlchemyError
from app.models import IngestionJob
from services.ingestion_job_service import claim_ingestion_job
from services.ingestion_manifest_service import extract_and_persist_manifest, ManifestConflict, _fence
from services.ingestion_indexing import stage_claimed_index
from services.document_publication_service import publish_verified_index, PublicationRejected
from services.pdf_ingestion import ExtractionRejected
from services.ingestion_retry_service import renew_ingestion_lease, record_ingestion_failure

logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class WorkerSettings:
    poll_seconds: float = 2
    lease_seconds: float = 120
    heartbeat_seconds: float = 20

    def __post_init__(self):
        if (not all(math.isfinite(x) for x in (self.poll_seconds, self.lease_seconds, self.heartbeat_seconds))
                or not 0.1 <= self.poll_seconds <= 60 or not 1 <= self.lease_seconds <= 3600
                or not 0.1 <= self.heartbeat_seconds < self.lease_seconds / 3):
            raise ValueError('invalid_worker_settings')

    @classmethod
    def from_env(cls):
        return cls(*(float(os.getenv(name, default)) for name, default in (
            ('INGESTION_POLL_SECONDS', '2'), ('INGESTION_LEASE_SECONDS', '120'),
            ('INGESTION_HEARTBEAT_SECONDS', '20'))))


def report(event):
    try:
        logger.info('ingestion_worker event=%s', event, extra={'worker_event': event})
    except Exception:
        pass


@contextmanager
def heartbeat(factory, claim, settings):
    done, lost = Event(), Event()
    def run():
        while not done.wait(settings.heartbeat_seconds):
            try:
                if renew_ingestion_lease(factory, claim, settings.lease_seconds):
                    continue
            except Exception:
                pass  # Ambiguous renewal never grants further authority locally.
            lost.set()
            return
    thread = Thread(target=run, name='ingestion-heartbeat', daemon=True)
    thread.start()
    try:
        yield lost
    finally:
        done.set()
        thread.join()


def process_claim(*, session_factory, storage, extractor, embedder, index, claim, settings, stop):
    """No blind stage replay on errors. Publication alone completes the job."""
    try:
        with heartbeat(session_factory, claim, settings) as lost:
            def guard():
                if stop.is_set() or lost.is_set():
                    raise InterruptedError('worker_stopped_or_lease_uncertain')
            guard()
            with session_factory() as s:
                job = s.scalar(select(IngestionJob).where(*_fence(claim)))
                if job is None:
                    return
                has_manifest = job.manifest_key is not None
            if not has_manifest:
                if not extract_and_persist_manifest(session_factory=session_factory, storage=storage,
                    claim=claim, extractor=extractor):
                    return
            guard()
            args = dict(session_factory=session_factory, storage=storage, claim=claim, embedder=embedder, index=index)
            stage_claimed_index(**args)
            guard()
            publish_verified_index(**args)
            report('published')
    except (SQLAlchemyError, InterruptedError):
        # Claim/manifest/receipt/publication commit may be unknown. Stop heartbeats
        # and let authoritative state + expiry determine eligibility, never replay
        # a transaction or mark a potentially committed publication failed here.
        report('state_requires_reconciliation')
    except Exception as exc:
        terminal = isinstance(exc, (ExtractionRejected, ManifestConflict)) or (
            isinstance(exc, PublicationRejected) and str(exc) in {
                'owner_not_eligible', 'document_unavailable', 'version_superseded_or_not_ready'})
        try:
            record_ingestion_failure(session_factory, claim, terminal=terminal)
        except Exception:
            report('failure_transition_uncertain')
        else:
            report('terminal_or_retry_recorded')


def run_worker(*, session_factory, storage, extractor, embedder, index, settings=None, stop=None):
    settings = settings or WorkerSettings.from_env()
    stop = stop or Event()
    while not stop.is_set():
        try:
            claim = claim_ingestion_job(session_factory, lease_seconds=settings.lease_seconds)
        except Exception:
            # No acknowledged claim means no processing. A lost claim commit is
            # reclaimed only after its durable lease expires (or not at all).
            report('claim_unavailable')
        else:
            if claim is not None:
                process_claim(session_factory=session_factory, storage=storage, extractor=extractor,
                    embedder=embedder, index=index, claim=claim, settings=settings, stop=stop)
        stop.wait(settings.poll_seconds)
