"""Explicit local manifest cleanup; defaults to dry-run. No prefix/bucket deletes."""
from dataclasses import replace
import argparse
import json
from urllib.parse import urlsplit
import ipaddress
from app.config import load_database_url
from app.database import create_db_engine, create_claim_session_factory
from services.storage_factory import load_storage_settings, create_document_storage
from services.ingestion_cleanup import validate_target, ReferenceGuard, cleanup_manifests


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--expected-database', required=True)
    parser.add_argument('--key', action='append', required=True)
    parser.add_argument('--apply', action='store_true')
    parser.add_argument('--limit', type=int)
    args = parser.parse_args()
    if args.apply:
        parser.error('--apply disabled: local MinIO did not enforce conditional DELETE; dry-run only')
    engine = storage = None
    try:
        url = validate_target(load_database_url(), args.expected_database)
        settings = replace(load_storage_settings(), total_max_attempts=1,
                           connect_timeout_seconds=3, read_timeout_seconds=5)
        endpoint = urlsplit(settings.endpoint)
        if endpoint.scheme not in ('http','https') or not (endpoint.hostname == 'localhost' or ipaddress.ip_address(endpoint.hostname or '').is_loopback):
            raise ValueError('nonlocal_storage')
        engine = create_db_engine(url)
        storage = create_document_storage(settings)
        # Installed SDK must expose conditional DELETE; never fall back to blind deletion.
        if 'IfMatch' not in storage.client.meta.service_model.operation_model('DeleteObject').input_shape.members:
            raise ValueError('conditional_delete_unavailable')
        result = cleanup_manifests(keys=args.key, guard=ReferenceGuard(create_claim_session_factory(engine),args.expected_database),
            client=storage.client, bucket=settings.bucket, apply=args.apply, limit=args.limit)
        print(json.dumps(result, indent=2))
    except Exception:
        print('Cleanup stopped; state uncertain or checks failed. No automatic retry. Re-run dry-run for reconciliation.')
        raise SystemExit(1) from None
    finally:
        if storage: storage.client.close()
        if engine: engine.dispose()


if __name__ == '__main__':
    main()
