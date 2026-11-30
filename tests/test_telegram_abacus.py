"""Offline tests for the text-only completion contract."""
import unittest

from finance_telegram_abacus import AbacusFinanceText, _completion_text


def response(content: object = 'Penjelasan fiktif.', *, model='glm-5.1', finish='stop', **fields):
    return {'model': model, 'choices': [{'finish_reason': finish, 'message': {
        'role': 'assistant', 'content': content, **fields,
    }}]}


class TelegramAbacusTests(unittest.TestCase):
    def test_returns_only_assistant_content_not_reasoning(self):
        self.assertEqual(_completion_text(response(reasoning_content='internal', tool_calls=[])),
                         'Penjelasan fiktif.')

    def test_ignores_all_non_text_or_non_glm_completions(self):
        for payload in (
            response(finish='tool_calls'), response(tool_calls=[{'function': {'name': 'terminal'}}]),
            response(function_call={'name': 'read_file'}), response(role='tool'), response(refusal='Tidak.'),
            response(model='route-llm'), response(finish='length'), response(content=['not plain text']),
            response(content='x' * 2000), response(content='\x00'), response(content='  '),
            response(content='\ud800'), {'model': 'glm-5.1', 'choices': 'not a list'}, {'choices': []}, None,
        ):
            with self.subTest(payload_type=type(payload)):
                self.assertIsNone(_completion_text(payload))


class TelegramAbacusConfigTests(unittest.IsolatedAsyncioTestCase):
    async def test_missing_or_malformed_key_is_unavailable(self):
        for key in (None, '', 'bad header\nvalue'):
            self.assertIsNone(await AbacusFinanceText(key).complete('Jelaskan anggaran.'))
