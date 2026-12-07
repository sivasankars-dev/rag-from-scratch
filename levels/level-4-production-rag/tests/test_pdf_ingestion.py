from io import BytesIO
from uuid import uuid4

import pytest
from huggingface_hub import hf_hub_download
from pypdf import PdfWriter
from pypdf.generic import DecodedStreamObject, DictionaryObject, NameObject

from services import pdf_ingestion as ingestion


@pytest.fixture
def extractor():
    path = hf_hub_download('sentence-transformers/all-MiniLM-L6-v2', 'tokenizer.json',
                          revision=ingestion.TOKENIZER_REVISION, local_files_only=True)
    return ingestion.PDFExtractor(path)


def pdf(pages=('Hello world',), encrypted=False):
    writer = PdfWriter()
    font = DictionaryObject({NameObject('/Type'): NameObject('/Font'),
                             NameObject('/Subtype'): NameObject('/Type1'),
                             NameObject('/BaseFont'): NameObject('/Helvetica')})
    for text in pages:
        page = writer.add_blank_page(width=612, height=792)
        page[NameObject('/Resources')] = DictionaryObject({NameObject('/Font'): DictionaryObject({NameObject('/F1'): font})})
        stream = DecodedStreamObject()
        stream.set_data(f'BT /F1 12 Tf 72 720 Td ({text}) Tj ET'.encode())
        page[NameObject('/Contents')] = writer._add_object(stream)
    if encrypted:
        writer.encrypt('test-only')
    result = BytesIO()
    writer.write(result)
    result.seek(0)
    return result


def test_pdf_deterministic_manifest_and_page_provenance(extractor):
    version = uuid4()
    first = extractor.extract(pdf(('Hello page one', 'Hello page two')), version_id=version)
    assert first == extractor.extract(pdf(('Hello page one', 'Hello page two')), version_id=version)
    assert [c['page'] for c in first['chunks']] == [1, 2]
    assert first['chunks'][0]['text'] == 'Hello page one'
    assert first['manifest_sha256'] != extractor.extract(pdf(('Changed',)), version_id=version)['manifest_sha256']
    for chunk in first['chunks']:
        assert chunk['content_sha256'] == ingestion.digest(chunk['text'].encode())


def test_windows_overlap_and_no_cross_page_chunk(extractor):
    manifest = extractor.manifest(['word ' * 401, 'second page'], version_id=uuid4(), source_sha256='a' * 64)
    chunks = manifest['chunks']
    assert [(c['token_start'], c['token_end']) for c in chunks[:3]] == [(0, 200), (170, 370), (340, 401)]
    assert chunks[-1]['page'] == 2
    assert len({c['id'] for c in chunks}) == len(chunks)
    for c in chunks:
        assert len(extractor.tokenizer.encode(c['text']).ids) <= 256


@pytest.mark.parametrize('source,code', [
    (lambda: BytesIO(b'not pdf'), 'invalid_pdf'),
    (lambda: pdf(encrypted=True), 'encrypted_pdf'),
    (lambda: pdf(('',)), 'no_extractable_text_ocr_required'),
    (lambda: pdf(tuple('x' for _ in range(101))), 'page_limit_exceeded'),
    (lambda: BytesIO(b'%PDF-' + b'x' * ingestion.MAX_FILE_SIZE), 'source_too_large'),
])
def test_source_rejections(extractor, source, code):
    with pytest.raises(ingestion.ExtractionRejected, match=code):
        extractor.extract(source(), version_id=uuid4())


def test_text_and_chunk_limits(extractor, monkeypatch):
    monkeypatch.setattr(ingestion, 'MAX_TEXT_CHARACTERS', 4)
    with pytest.raises(ingestion.ExtractionRejected, match='text_limit_exceeded'):
        extractor.extract(pdf(), version_id=uuid4())
    monkeypatch.setattr(ingestion, 'MAX_TEXT_CHARACTERS', 2_000_000)
    monkeypatch.setattr(ingestion, 'MAX_CHUNKS', 1)
    with pytest.raises(ingestion.ExtractionRejected, match='chunk_limit_exceeded'):
        extractor.manifest(['word ' * 400], version_id=uuid4(), source_sha256='a'*64)


def test_wrong_tokenizer_rejected(tmp_path):
    path = tmp_path / 'tokenizer.json'
    path.write_text('{}')
    with pytest.raises(ValueError, match='unsupported_tokenizer_artifact'):
        ingestion.PDFExtractor(path)
