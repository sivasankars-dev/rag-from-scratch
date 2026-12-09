"""Opt-in OpenAI Chat Completions adapter with bounded HTTP response reading."""
import asyncio
import json
import logging
import os
from dataclasses import dataclass, field

import httpx

from services.answer_service import MAX_PROMPT_BYTES, MAX_RESPONSE_BYTES, ProviderAnswer


@dataclass(frozen=True)
class AnswerSettings:
    model: str
    api_key: str = field(repr=False)


def load_answer_settings():
    provider = os.getenv('ANSWER_PROVIDER', 'disabled').strip()
    if provider == 'disabled':
        return None
    if provider != 'openai':
        raise ValueError('ANSWER_PROVIDER must be disabled or openai')
    model = os.getenv('ANSWER_MODEL', '').strip()
    key = os.getenv('OPENAI_API_KEY', '').strip()
    if not model or len(model) > 200:
        raise ValueError('ANSWER_MODEL is required and must be at most 200 characters')
    if not key:
        raise ValueError('OPENAI_API_KEY is required for ANSWER_PROVIDER=openai')
    return AnswerSettings(model, key)


class OpenAIAnswerProvider:
    def __init__(self, settings, *, transport=None):
        self._settings = settings
        self._transport = transport

    async def generate(self, *, system, evidence_json, max_output_tokens):
        if len(system.encode()) + len(evidence_json.encode()) > MAX_PROMPT_BYTES:
            raise ValueError('answer_input_limit')
        if not 1 <= max_output_tokens <= 512:
            raise ValueError('answer_output_limit')
        payload = {
            'model': self._settings.model,
            'messages': [{'role': 'system', 'content': system},
                         {'role': 'user', 'content': evidence_json}],
            'response_format': {'type': 'json_object'},
            'max_completion_tokens': max_output_tokens,
            'store': False, 'stream': False,
        }
        # Direct HTTP allows bounding error bodies too; SDK errors may buffer them.
        # Fixed origin, no redirects, no environment proxy and no automatic retry.
        diagnostics = dict(finish_reason='unknown', refusal_present=False,
                           tool_call_present=False, output_parsing_succeeded=False)
        try:
            async with asyncio.timeout(15):
                async with httpx.AsyncClient(
                    transport=self._transport, trust_env=False, follow_redirects=False,
                    timeout=httpx.Timeout(15, connect=3),
                ) as client:
                    async with client.stream(
                        'POST', 'https://api.openai.com/v1/chat/completions',
                        headers={'Authorization': 'Bearer ' + self._settings.api_key,
                                 'Accept-Encoding': 'identity'}, json=payload,
                    ) as response:
                        if response.status_code != 200:
                            raise ValueError('answer_provider_http_failure')
                        if response.headers.get('content-encoding', 'identity') != 'identity':
                            raise ValueError('answer_provider_encoding')
                        data = bytearray()
                        async for chunk in response.aiter_raw():
                            if len(data) + len(chunk) > 65_536:
                                raise ValueError('answer_provider_envelope_limit')
                            data.extend(chunk)
            result = json.loads(data)
            choice = result['choices'][0]
            message = choice['message']
            finish = choice.get('finish_reason')
            if isinstance(finish, str) and finish in ('stop', 'length', 'content_filter', 'tool_calls', 'function_call'):
                diagnostics['finish_reason'] = finish
            diagnostics['refusal_present'] = bool(message.get('refusal'))
            diagnostics['tool_call_present'] = bool(message.get('tool_calls'))
            # Observe schema parsing only; citation authorization stays in answer_service.
            candidate = message.get('content')
            try:
                if isinstance(candidate, str) and len(candidate.encode()) <= MAX_RESPONSE_BYTES:
                    ProviderAnswer.model_validate_json(candidate)
                    diagnostics['output_parsing_succeeded'] = True
            except Exception:
                pass
            if choice['finish_reason'] != 'stop' or message.get('refusal') or message.get('tool_calls'):
                return ''  # Existing validator abstains, including truncated JSON.
            content = message['content']
            if not isinstance(content, str) or len(content.encode()) > MAX_RESPONSE_BYTES:
                return ''
            return content
        except (httpx.TimeoutException, TimeoutError):
            raise TimeoutError('answer_provider_timeout') from None
        except Exception:
            raise RuntimeError('answer_provider_unavailable') from None
        finally:
            try:
                logging.getLogger(__name__).info(
                    json.dumps(diagnostics, sort_keys=True), extra={'answer_provider_metadata': diagnostics})
            except Exception:
                pass  # Diagnostic handlers must never change the response or primary error.


def create_answer_provider():
    settings = load_answer_settings()
    return None if settings is None else OpenAIAnswerProvider(settings)
