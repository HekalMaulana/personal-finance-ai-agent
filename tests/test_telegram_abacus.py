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

    def test_accepts_valid_reported_model_ids_that_differ_from_request(self):
        content = '{"action":"draft","kind":"expense","category":"belanja"}'
        for model in ('route-llm', 'zai-org/GLM-5.1:stable'):
            with self.subTest(model=model):
                self.assertEqual(_completion_text(response(content, model=model)), content)

    def test_rejects_invalid_or_missing_reported_model_ids(self):
        for model in (None, 123, [], {}, '', ' ', ' glm-5.1', 'glm 5.1', 'glm-5.1\n', '<model>', 'x' * 257):
            with self.subTest(model=model):
                self.assertIsNone(_completion_text(response(model=model)))
        payload = response()
        del payload['model']
        self.assertIsNone(_completion_text(payload))

    def test_rejects_unsafe_or_malformed_completions(self):
        for payload in (
            response(finish='tool_calls'), response(model='route-llm', tool_calls=[{'function': {'name': 'terminal'}}]),
            response(function_call={'name': 'read_file'}), response(role='tool', model='route-llm'),
            response(refusal='Tidak.', model='route-llm'), response(finish='length', model='route-llm'),
            response(content=['not plain text'], model='route-llm'),
            response(content='x' * 2000), response(content='\x00'), response(content='  '),
            response(content='\ud800'), {'model': 'glm-5.1', 'choices': 'not a list'}, {'choices': []}, None,
        ):
            with self.subTest(payload_type=type(payload)):
                self.assertIsNone(_completion_text(payload))


class TelegramAbacusConfigTests(unittest.IsolatedAsyncioTestCase):
    async def test_missing_or_malformed_key_is_unavailable(self):
        for key in (None, '', 'bad header\nvalue'):
            self.assertIsNone(await AbacusFinanceText(key).complete('Jelaskan anggaran.'))
