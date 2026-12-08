"""Run separately: PYTHONPATH=levels/level-4-production-rag python .../scripts/run_ingestion_worker.py"""
import logging
import os
from pathlib import Path
import signal
from threading import Event

from app.database import create_database_resources, create_claim_session_factory
from services.storage_factory import create_document_storage, load_storage_settings
from services.pdf_ingestion import PDFExtractor
from services.ingestion_embedding import IngestionEmbedder
from services.qdrant_staging import QdrantStaging
from services.ingestion_worker import WorkerSettings, run_worker


def main():
    logging.basicConfig(level=logging.INFO)
    stop = Event()
    for sig in (signal.SIGTERM, signal.SIGINT):
        signal.signal(sig, lambda *_: stop.set())
    settings = WorkerSettings.from_env()
    snapshot = Path(os.environ['INGESTION_MODEL_PATH'])
    extractor = PDFExtractor(snapshot / 'tokenizer.json')
    embedder = IngestionEmbedder(snapshot)
    index = QdrantStaging()
    index.setup()
    storage = create_document_storage(load_storage_settings())
    try:
        with create_database_resources() as (engine, _):
            run_worker(session_factory=create_claim_session_factory(engine), storage=storage,
                       extractor=extractor, embedder=embedder, index=index, settings=settings, stop=stop)
    finally:
        storage.client.close()


if __name__ == '__main__':
    main()
