"""One bounded, text-only completion on Abacus.AI RouteLLM; not an agent client."""
import asyncio
import json
import re

_ENDPOINT = 'https://routellm.abacus.ai/v1/chat/completions'
_MODEL = 'glm-5.1'
_MAX_BODY = 65536
_MAX_TEXT = 1800  # Even at two UTF-16 code units per character, leave room for the simulation.
_INSTRUCTIONS = (
    'Anda menjelaskan keuangan pribadi dalam bahasa Indonesia, maksimal dua paragraf pendek. '
    'Bedakan simulasi fiktif, asumsi dan saran. Jangan mengklaim akses rekening, saldo asli, '
    'pencatatan, perubahan, atau ekspor data. Jangan beri instruksi teknis, tautan, atau rekomendasi investasi.'
)


def _completion_request(prompt: str, instructions: str = _INSTRUCTIONS) -> dict:
    return {
        'model': _MODEL,
        'messages': [{'role': 'system', 'content': instructions}, {'role': 'user', 'content': prompt}],
        'tool_choice': 'none', 'stream': False, 'max_tokens': 1600,
    }


def _completion_text(payload: object) -> str | None:
    if not isinstance(payload, dict):
        return None
    # RouteLLM can report a resolved model ID rather than the requested alias.
    model = payload.get('model')
    if type(model) is not str or not re.fullmatch(r'[A-Za-z0-9][A-Za-z0-9._:/@+-]{0,255}', model):
        return None
    choices = payload.get('choices')
    if not isinstance(choices, list) or len(choices) != 1:
        return None
    choice = choices[0]
    if not isinstance(choice, dict) or choice.get('finish_reason') != 'stop':
        return None
    message = choice.get('message')
    if (not isinstance(message, dict) or message.get('role') != 'assistant'
            or message.get('tool_calls') not in (None, []) or message.get('function_call') is not None
            or message.get('refusal') not in (None, '')):
        return None
    text = message.get('content')
    if type(text) is not str or len(text) > _MAX_TEXT or not text.strip():
        return None
    if any(not char.isprintable() and char != '\n' for char in text):
        return None
    return text.strip()


class AbacusFinanceText:
    """No tool definitions, sessions, URL overrides, redirects, or action dispatcher."""

    def __init__(self, api_key: str | None):
        self._api_key = api_key

    async def complete(self, prompt: str, *, instructions: str = _INSTRUCTIONS) -> str | None:
        key = self._api_key
        if type(key) is not str or not re.fullmatch(r'[\x21-\x7e]{1,1024}', key):
            return None
        try:
            import httpx  # pyright: ignore[reportMissingImports]  # Bundled in the Hermes runtime.
        except ImportError:
            return None
        try:
            async with asyncio.timeout(25), httpx.AsyncClient(
                follow_redirects=False, trust_env=False, timeout=httpx.Timeout(20.0, connect=5.0),
            ) as client:
                async with client.stream('POST', _ENDPOINT, headers={
                    'Authorization': f'Bearer {key}', 'Accept-Encoding': 'identity',
                }, json=_completion_request(prompt, instructions)) as response:
                    response.raise_for_status()
                    if response.headers.get('content-encoding', 'identity').lower() != 'identity':
                        return None
                    body = bytearray()
                    async for chunk in response.aiter_raw():
                        if len(body) + len(chunk) > _MAX_BODY:
                            return None
                        body.extend(chunk)
                    return _completion_text(json.loads(body))
        except (httpx.HTTPError, TimeoutError, ValueError, RecursionError):
            return None
