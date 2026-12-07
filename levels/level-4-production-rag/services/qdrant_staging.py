"""Local-development REST adapter. Only explicit staging namespaces are queried."""
import json
import os
import re
from urllib.error import HTTPError
from urllib.request import Request, build_opener, ProxyHandler

QDRANT_VERSION = '1.14.1'
COLLECTION = 'rag_pdf_ingestion_v2_staging'
READER_PARAMS = {'exact': False, 'hnsw_ef': 128, 'indexed_only': False}
FIELDS = ('tenant_id', 'document_id', 'version_id', 'job_id', 'attempt', 'manifest', 'visibility')


def scope_filter(scope):
    if set(scope) != set(FIELDS) or scope['visibility'] != 'staging' or not all(scope.values()):
        raise ValueError('explicit_staging_scope_required')
    return {'must': [{'key': key, 'match': {'value': value}} for key, value in scope.items()]}


class QdrantStaging:
    def __init__(self, url=None, collection=COLLECTION):
        self.url = (url or os.getenv('QDRANT_URL', 'http://127.0.0.1:6333')).rstrip('/')
        if not re.fullmatch(r'[a-zA-Z0-9_-]+', collection):
            raise ValueError('invalid_collection')
        self.collection = collection
        self.path = '/collections/' + collection
        self.opener = build_opener(ProxyHandler({}))

    def request(self, method, path, body=None):
        data = None if body is None else json.dumps(body, allow_nan=False).encode()
        req = Request(self.url + path, data=data, method=method, headers={'Content-Type': 'application/json'})
        with self.opener.open(req, timeout=10) as response:
            return json.load(response)

    def setup(self):
        """Explicit provisioning/validation, never run from API startup."""
        if self.request('GET', '/')['version'] != QDRANT_VERSION:
            raise ValueError('unsupported_qdrant_version')
        try:
            self.request('GET', self.path)
        except HTTPError as exc:
            if exc.code != 404:
                raise
            self.request('PUT', self.path, {'vectors': {'size': 384, 'distance': 'Cosine'},
                'shard_number': 1, 'replication_factor': 1, 'write_consistency_factor': 1,
                'hnsw_config': {'m': 16, 'ef_construct': 100},
                'optimizers_config': {'indexing_threshold': 20000}})
        self.validate()
        for field in FIELDS:
            result = self.request('PUT', self.path + '/index?wait=true',
                                 {'field_name': field, 'field_schema': 'keyword'})
            if result['result']['status'] != 'completed':
                raise RuntimeError('payload_index_not_acknowledged')

    def validate(self):
        if self.request('GET', '/')['version'] != QDRANT_VERSION:
            raise ValueError('unsupported_qdrant_version')
        config = self.request('GET', self.path)['result']['config']
        params = config['params']
        if (params['vectors'] != {'size': 384, 'distance': 'Cosine'}
                or params['shard_number'] != 1 or params['replication_factor'] != 1
                or params['write_consistency_factor'] != 1
                or config['hnsw_config']['m'] != 16
                or config['hnsw_config']['ef_construct'] != 100
                or config['optimizer_config']['indexing_threshold'] != 20000
                or config.get('quantization_config') is not None):
            raise ValueError('qdrant_collection_settings_mismatch')

    def upsert(self, points):
        result = self.request('PUT', self.path + '/points?wait=true&ordering=strong', {'points': points})
        if result['result']['status'] != 'completed':
            raise RuntimeError('vector_write_not_acknowledged')

    def verify(self, scope, points):
        """Count is only an extra-point guard; every identity is also queried."""
        filters = scope_filter(scope)
        count = self.request('POST', self.path + '/points/count', {'filter': filters, 'exact': True})['result']['count']
        if count != len(points):
            return False
        for start in range(0, len(points), 32):
            batch = points[start:start + 32]
            searches = [{'query': p['vector'], 'filter': {'must': filters['must'] + [{'has_id': [p['id']]}]},
                         'params': READER_PARAMS, 'limit': 1, 'with_payload': True, 'with_vector': False}
                        for p in batch]
            results = self.request('POST', self.path + '/points/query/batch', {'searches': searches})['result']
            if len(results) != len(batch):
                return False
            for expected, result in zip(batch, results):
                found = result['points']
                if (len(found) != 1 or found[0]['id'] != expected['id']
                        or found[0]['payload'] != expected['payload']
                        or found[0]['score'] < 0.999):
                    return False
        return True

    def search_publication(self, scope, vector, limit):
        """Scope must come from an authorized DB publication, never request JSON."""
        return self.request('POST', self.path + '/points/query', {
            'query': vector, 'filter': scope_filter(scope), 'params': READER_PARAMS,
            'limit': limit, 'with_payload': True, 'with_vector': False,
        })['result']['points']
