import asyncio
import json
import httpx
import pytest
from services.openai_answer_provider import AnswerSettings, OpenAIAnswerProvider, load_answer_settings


class Body(httpx.AsyncByteStream):
    def __init__(self, data):
        self.data = data
        self.closed = False
    async def __aiter__(self):
        yield self.data
    async def aclose(self):
        self.closed = True


def test_settings_opt_in_and_secret_repr(monkeypatch):
    monkeypatch.delenv('ANSWER_PROVIDER', raising=False)
    assert load_answer_settings() is None
    monkeypatch.setenv('ANSWER_PROVIDER', 'openai')
    monkeypatch.setenv('ANSWER_MODEL', 'test-model')
    monkeypatch.delenv('OPENAI_API_KEY', raising=False)
    with pytest.raises(ValueError, match='OPENAI_API_KEY'): load_answer_settings()
    monkeypatch.setenv('OPENAI_API_KEY', 'test-secret')
    assert 'test-secret' not in repr(load_answer_settings())
    monkeypatch.setenv('ANSWER_PROVIDER', 'unknown')
    with pytest.raises(ValueError): load_answer_settings()


@pytest.mark.parametrize('mode', ['success', 'truncated', 'refused', 'oversize', 'error', 'timeout'])
def test_mock_transport_bounds_and_no_retry(mode):
    calls = []
    content = '{"status":"abstained","answer":"","citations":[]}'
    envelope = {'choices':[{'finish_reason':'length' if mode == 'truncated' else 'stop',
                           'message':{'content':content, 'refusal':'no' if mode == 'refused' else None}}]}
    body = Body(b'x'*65537 if mode == 'oversize' else json.dumps(envelope).encode())
    async def handler(request):
        calls.append(request)
        assert request.url.host == 'api.openai.com'
        payload = json.loads(request.content)
        assert payload['max_completion_tokens'] == 512
        assert payload['store'] is False and payload['stream'] is False
        assert 'tools' not in payload
        assert payload['messages'] == [{'role':'system','content':'JSON instructions'}, {'role':'user','content':'evidence'}]
        if mode == 'timeout': raise httpx.ReadTimeout('private exception')
        return httpx.Response(503 if mode == 'error' else 200, stream=body)
    provider = OpenAIAnswerProvider(AnswerSettings('test-model','test-key'), transport=httpx.MockTransport(handler))
    async def run():
        return await provider.generate(system='JSON instructions', evidence_json='evidence', max_output_tokens=512)
    if mode in ('oversize','error','timeout'):
        with pytest.raises((RuntimeError, TimeoutError)) as exc: asyncio.run(run())
        assert 'private' not in str(exc.value)
    else:
        assert asyncio.run(run()) == (content if mode == 'success' else '')
    assert len(calls) == 1
    if mode != 'timeout': assert body.closed


def test_input_rejected_before_network():
    provider = OpenAIAnswerProvider(AnswerSettings('test-model','test-key'))
    with pytest.raises(ValueError):
        asyncio.run(provider.generate(system='x'*12001,evidence_json='',max_output_tokens=512))


@pytest.mark.parametrize('mode,reason,parsed', [
    ('explicit', 'insufficient_evidence', True),
    ('refusal', 'invalid_provider_response', True),
    ('truncation', 'invalid_provider_response', False),
    ('tools', 'invalid_provider_response', True),
    ('malformed', 'invalid_provider_response', False),
    ('citations', 'invalid_provider_citations', True),
    ('unknown_finish', 'invalid_provider_response', True),
])
def test_abstention_metadata_is_allowlisted(mode, reason, parsed, caplog):
    import logging
    from services.answer_service import answer_from_passages
    from test_answer_service import passage
    hit = passage()
    content = json.dumps({'status':'abstained','answer':'','citations':[]})
    if mode in ('truncation', 'malformed'):
        content = 'PRIVATE_OUTPUT_NOT_JSON'
    if mode == 'citations':
        content = json.dumps({'status':'answered','answer':'PRIVATE_OUTPUT', 'citations':[
            {**{k:hit[k] for k in ('chunk_id','document_id','version_id','page')}, 'chunk_id':'unknown'}]})
    finish = {'truncation':'length', 'tools':'tool_calls', 'unknown_finish':'PRIVATE_FINISH'}.get(mode, 'stop')
    body = Body(json.dumps({'choices':[{'finish_reason':finish, 'message':{
        'content':content, 'refusal':'PRIVATE_REFUSAL' if mode == 'refusal' else None,
        'tool_calls':[{'private':'PRIVATE_TOOL'}] if mode == 'tools' else None}}]}).encode())
    calls = []
    async def handler(request):
        calls.append(request)
        assert json.loads(request.content)['max_completion_tokens'] == 512
        return httpx.Response(200, stream=body)
    provider = OpenAIAnswerProvider(AnswerSettings('test-model','PRIVATE_KEY'), transport=httpx.MockTransport(handler))
    with caplog.at_level(logging.INFO, logger='services.openai_answer_provider'):
        result = asyncio.run(answer_from_passages(query='PRIVATE_QUESTION',
            passages=[{**hit, 'text':'PRIVATE_DOCUMENT'}], provider=provider))
    assert result == {'status':'abstained','answer':'','citations':[], 'reason':reason}
    records = [r for r in caplog.records if hasattr(r, 'answer_provider_metadata')]
    assert len(records) == 1 and len(calls) == 1 and body.closed
    assert records[0].answer_provider_metadata == {
        'finish_reason':'unknown' if mode == 'unknown_finish' else finish,
        'refusal_present':mode == 'refusal', 'tool_call_present':mode == 'tools',
        'output_parsing_succeeded':parsed}
    assert 'PRIVATE_' not in caplog.text
    assert 'PRIVATE_' not in str(records[0].__dict__)


def test_diagnostic_handler_failure_preserves_output():
    import logging
    class Broken(logging.Handler):
        def emit(self, record): raise RuntimeError('handler failed')
    logger = logging.getLogger('services.openai_answer_provider')
    old_level = logger.level
    handler = Broken()
    logger.addHandler(handler)
    logger.setLevel(logging.INFO)
    content = '{"status":"abstained","answer":"","citations":[]}'
    async def response(request):
        return httpx.Response(200, stream=Body(json.dumps({'choices':[
            {'finish_reason':'stop','message':{'content':content}}]}).encode()))
    try:
        provider = OpenAIAnswerProvider(AnswerSettings('test','test'), transport=httpx.MockTransport(response))
        assert asyncio.run(provider.generate(system='JSON', evidence_json='{}', max_output_tokens=512)) == content
    finally:
        logger.removeHandler(handler)
        logger.setLevel(old_level)
