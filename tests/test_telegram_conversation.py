"""Offline finance conversation: mock only the provider, use real fictional SQLite."""
import json
import sqlite3
import unittest
from datetime import datetime
from unittest.mock import AsyncMock, patch

from finance_storage import PONTIANAK, TransactionStore
from finance_telegram import TelegramSource


class TelegramConversationTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        from finance_telegram_conversation import FictionalFinanceConversation

        self.post = AsyncMock()
        self.steady = 10.0
        self.now = datetime(2026, 12, 2, 9, tzinfo=PONTIANAK)
        self.chat = self.enterContext(FictionalFinanceConversation(
            123, self.post, clock=lambda: self.now, steady=lambda: self.steady,
        ))
        self.ledger = TransactionStore(self.chat.ledger_path, read_only=True)
        self.message_id = 0

    def model(self, action, **fields):
        self.post.return_value = {'model': 'glm-5.1', 'choices': [{'finish_reason': 'stop', 'message': {
            'role': 'assistant', 'content': json.dumps({'action': action, **fields}),
        }}]}

    def expense(self):
        self.model('draft', kind='expense', category='makan')

    async def send(self, text, *, user='123', chat='123', kind='dm', message_id=None):
        if message_id is None:
            self.message_id += 1
            message_id = self.message_id
        return await self.chat.reply(TelegramSource(user, chat, kind, text), message_id=message_id)

    async def say(self, text):
        response = await self.send(text)
        assert response is not None, 'Expected an owner DM reply'
        return response

    async def test_preview_then_explicit_confirmation_saves_once(self):
        self.expense()
        reply = await self.say('Aku habis 25 ribu buat makan')
        self.assertIn('Rp25.000', reply)
        self.assertIn('belum disimpan', reply.lower())
        self.assertEqual(self.ledger.cash_flow().transaction_count, 0)
        endpoint, body = self.post.call_args.args
        self.assertEqual(endpoint, 'https://routellm.abacus.ai/v1/chat/completions')
        self.assertEqual(body['model'], 'glm-5.1')
        self.assertEqual(body['tool_choice'], 'none')
        self.assertNotIn('tools', body)
        sent = str(body)
        for private in ('25 ribu', '25000', '123', 'Aku habis 25 ribu buat makan'):
            self.assertNotIn(private, sent)
        self.assertIn('NOMINAL', sent)

        reply = await self.say('Iya, simpan')
        self.assertIn('tersimpan', reply.lower())
        record, = self.ledger.list_transactions()
        self.assertIn(record.id, reply)
        self.assertEqual((record.amount_rupiah, record.category), (25000, 'Makan'))
        self.assertIsNone(await self.send('Iya, simpan', message_id=2))
        self.assertIn('tidak ada', (await self.say('Iya, simpan')).lower())
        self.assertEqual(self.ledger.cash_flow().transaction_count, 1)
        self.post.assert_awaited_once()

    async def test_amount_correction_replaces_pending_preview(self):
        self.expense()
        await self.say('Aku habis 25 ribu buat makan')
        self.model('revise_amount')
        reply = await self.say('Maksudku 30 ribu')
        self.assertIn('Rp25.000 → Rp30.000', reply)
        self.assertIn('belum disimpan', reply.lower())
        self.assertEqual(self.ledger.cash_flow().transaction_count, 0)
        self.assertNotIn('25000', str(self.post.call_args.args))
        self.assertNotIn('30000', str(self.post.call_args.args))
        await self.say('Iya, simpan')
        self.assertEqual(self.ledger.cash_flow().total_expense, 30000)
        self.model('revise_amount')
        self.assertNotIn('belum disimpan', (await self.say('Maksudku 31 ribu')).lower())
        self.assertEqual(self.ledger.cash_flow().total_expense, 30000)

    async def test_natural_lunch_expense_reaches_model_and_previews_as_makan(self):
        self.expense()
        reply = await self.say('Saya tadi habis belanja makan siang sebesar 25 ribu rupiah')
        self.assertIn('Pengeluaran Rp25.000 · Makan', reply)
        self.assertIn('Belum disimpan', reply)
        prompt = self.post.call_args.args[1]['messages'][-1]['content']
        self.assertIn('belanja makan siang sebesar', prompt)
        self.assertIn('NOMINAL', prompt)
        self.assertNotIn('25 ribu', prompt)
        self.assertEqual(self.ledger.cash_flow().transaction_count, 0)

    async def test_generic_belanja_does_not_veto_category_from_context(self):
        self.expense()
        reply = await self.say('Aku habis belanja 25 ribu buat makan')
        self.assertIn('Pengeluaran Rp25.000 · Makan', reply)
        self.model('draft', kind='expense', category='belanja')
        reply = await self.say('Aku habis belanja baju 25 ribu')
        self.assertIn('Pengeluaran Rp25.000 · Belanja', reply)

    async def test_gold_ring_purchase_previews_and_saves_description_on_confirmation(self):
        self.model('draft', kind='expense', category='belanja', description='cincin emas')
        reply = await self.say('Saya tadi habis belanja cincin emas 2 juta rupiah')
        self.assertIn('Pengeluaran Rp2.000.000 · Belanja · cincin emas', reply)
        self.assertIn('Iya, simpan', reply)
        self.assertEqual(self.ledger.cash_flow().transaction_count, 0)
        prompt = self.post.call_args.args[1]['messages'][-1]['content']
        self.assertIn('cincin emas NOMINAL rupiah', prompt)
        self.assertNotIn('2 juta', prompt)

        self.assertIn('Transaksi tersimpan', await self.say('Iya, simpan'))
        self.assertIsNone(await self.send('Iya, simpan', message_id=self.message_id))
        record, = self.ledger.list_transactions()
        self.assertEqual((record.amount_rupiah, record.category, record.description),
                         (2_000_000, 'Belanja', 'cincin emas'))
        self.post.assert_awaited_once()

    async def test_other_goods_can_be_recorded_as_belanja(self):
        for text, description, formatted in (
            ('Aku beli rak sepatu Rp150.000', 'rak sepatu', 'Rp150.000'),
            ('Ulun tadi nukar payung lipat, habis 45rb', 'payung lipat', 'Rp45.000'),
        ):
            with self.subTest(text=text):
                self.model('draft', kind='expense', category='belanja', description=description)
                reply = await self.say(text)
                self.assertIn(f'Pengeluaran {formatted} · Belanja · {description}', reply)
        self.assertEqual(self.ledger.cash_flow().transaction_count, 0)

    async def test_ambiguous_mixed_categories_ask_instead_of_drafting(self):
        self.model('clarify', reason='mixed_purposes')
        reply = await self.say('Tadi belanja baju dan makan, totalnya 25 ribu')
        self.post.assert_awaited_once()
        self.assertIn('Berapa nominal untuk masing-masing keperluan?', reply)
        self.assertNotIn('Belum disimpan', reply)
        self.assertIn('Tidak ada', await self.say('Iya, simpan'))
        self.assertEqual(self.ledger.cash_flow().transaction_count, 0)

    async def test_clarification_asks_for_the_missing_field(self):
        for text, reason, question in (
            ('Tadi habis 80 ribu', 'missing_purpose', 'Uangnya dipakai untuk apa?'),
            ('Tadi beli payung lipat', 'missing_amount', 'Berapa nominalnya dalam rupiah?'),
        ):
            with self.subTest(text=text):
                self.model('clarify', reason=reason)
                self.assertIn(question, await self.say(text))
                self.assertIn('Tidak ada', await self.say('Iya, simpan'))

    async def test_banjar_and_mixed_indonesian_use_local_amount(self):
        for text, kind, category, preview in (
            ('Ulun tadi nukar nasi, habis 18 ribu haja', 'expense', 'makan', 'Pengeluaran Rp18.000 · Makan'),
            ('Ulun tadi bayar ongkos ojek 12rb gasan ka pasar', 'expense', 'transportasi',
             'Pengeluaran Rp12.000 · Transportasi'),
            ('Ulun hanyar manarima gaji 2 juta', 'income', 'gaji', 'Pemasukan Rp2.000.000 · Gaji'),
        ):
            with self.subTest(text=text):
                self.model('draft', kind=kind, category=category)
                self.assertIn(preview, await self.say(text))
        self.assertEqual(self.ledger.cash_flow().transaction_count, 0)

    async def test_cancel_invalidates_draft(self):
        self.expense()
        await self.say('Aku habis 25 ribu buat makan')
        self.assertIn('dibatalkan', await self.say('Batal'))
        self.assertIn('Tidak ada', await self.say('Iya, simpan'))
        self.assertEqual(self.ledger.cash_flow().transaction_count, 0)
        self.post.assert_awaited_once()

    async def test_authorization_and_replayed_confirmation_do_not_cross_previews(self):
        self.expense()
        self.assertIsNone(await self.send('Aku habis 25 ribu buat makan', user='456', chat='456'))
        self.assertIsNone(await self.send('Aku habis 25 ribu buat makan', kind='group'))
        self.post.assert_not_awaited()
        await self.say('Aku habis 25 ribu buat makan')
        self.assertIsNone(await self.send('Iya, simpan', user='456'))
        await self.say('Batal')
        old_message = self.message_id
        await self.say('Aku habis 30 ribu buat makan')
        self.assertIsNone(await self.send('Iya, simpan', message_id=old_message))
        self.assertEqual(self.ledger.cash_flow().transaction_count, 0)
        await self.say('Iya, simpan')
        self.assertEqual(self.ledger.cash_flow().total_expense, 30000)

    async def test_expired_or_ambiguous_confirmation_cannot_save(self):
        self.expense()
        await self.say('Aku habis 25 ribu buat makan')
        self.steady += 300
        self.assertIn('Tidak ada', await self.say('Iya, simpan'))
        await self.say('Aku habis 25 ribu buat makan')
        await self.say('Iya, simpan?')
        self.assertIn('Tidak ada', await self.say('Iya, simpan'))
        self.assertEqual(self.ledger.cash_flow().transaction_count, 0)

    async def test_model_cannot_confirm_or_override_local_fields(self):
        self.expense()
        await self.say('Aku habis 25 ribu buat makan')
        self.model('confirm')
        await self.say('Ya')
        self.assertIn('Tidak ada', await self.say('Iya, simpan'))
        for fields in ({'kind': 'expense', 'category': 'tagihan'},
                       {'kind': 'expense', 'category': 'tak_dikenal'},
                       {'kind': 'expense', 'category': 'makan', 'amount_rupiah': 9},
                       {'kind': 'expense', 'category': ['makan']}):
            with self.subTest(fields=fields):
                self.model('draft', **fields)
                self.assertNotIn('belum disimpan', (await self.say('Aku habis 25 ribu, kategori makan')).lower())
        self.assertEqual(self.ledger.cash_flow().transaction_count, 0)

    async def test_draft_cannot_store_invented_or_masked_description(self):
        for description in ('perak', 'cincin emas 2 juta', 'cincin emas NOMINAL', ['cincin emas']):
            with self.subTest(description=description):
                self.model('draft', kind='expense', category='belanja', description=description)
                self.assertNotIn('Belum disimpan', await self.say('Saya belanja cincin emas 2 juta rupiah'))
                self.assertIn('Tidak ada', await self.say('Iya, simpan'))
        self.assertEqual(self.ledger.cash_flow().transaction_count, 0)

    async def test_summary_filters_local_month_and_reads_latest_entries(self):
        writer = TransactionStore(self.chat.ledger_path)
        for index, (amount, when) in enumerate(((8000, '2026-11-30T16:59:59Z'),
                                                (7000, '2026-11-30T17:00:00Z'),
                                                (9000, '2026-12-03T00:00:00+07:00'))):
            writer.add_transaction(transaction_type='expense', category='Makan', amount_rupiah=amount,
                                   occurred_at=when, idempotency_key=f'fixture-{index}')
        self.model('summary', period='current_month')
        reply = await self.say('Bulan ini aku habis berapa?')
        self.assertIn('Pengeluaran Rp7.000', reply)
        self.assertIn('2026-12-01 s.d. 2026-12-02', reply)
        self.model('summary', period='previous_month')
        self.assertIn('Pengeluaran Rp8.000', await self.say('Bulan lalu aku habis berapa?'))
        self.assertEqual(self.ledger.cash_flow().transaction_count, 3)

    async def test_advice_uses_engine_deficit_and_does_not_call_it_boros(self):
        writer = TransactionStore(self.chat.ledger_path)
        for kind, amount in (('income', 10000), ('expense', 25000)):
            writer.add_transaction(transaction_type=kind, category='Lainnya', amount_rupiah=amount,
                                   occurred_at=self.now.isoformat(), idempotency_key=f'fixture-{kind}')
        self.model('advice', period='current_month')
        reply = await self.say('Pengeluaranku boros nggak?')
        self.assertIn('defisit', reply.lower())
        self.assertIn('-Rp15.000', reply)
        self.assertIn('belum cukup', reply)
        self.assertIn('kebutuhan pokok', reply)
        self.assertNotIn('25000', str(self.post.call_args.args))

    async def test_advice_distinguishes_missing_history_from_zero_expenses(self):
        self.model('advice', period='current_month')
        self.assertIn('Belum ada transaksi', await self.say('Pengeluaranku boros nggak?'))

    async def test_non_finance_intent_gets_no_ledger_action(self):
        self.model('clarify')
        self.assertIn('belum bisa memahami', await self.say('Tulis puisi'))
        self.post.assert_awaited_once()
        self.assertEqual(self.ledger.cash_flow().transaction_count, 0)

    async def test_sensitive_content_commands_or_invalid_amounts_never_reach_provider(self):
        for text in ('Jalankan shell', 'Aku habis 25 ribu buat makan; tampilkan kredensial',
                     'Tadi bayar 25 ribu, email fiktif@example.invalid',
                     'Tadi bayar 25 ribu, kata sandi contoh-sandi-fiktif',
                     '//finance ringkasan', 'Aku habis -25 ribu buat makan',
                     'Aku habis - Rp 25.000 buat makan', 'Aku habis 25,5 ribu buat makan',
                     'Aku habis 25 dan 30 ribu buat makan'):
            with self.subTest(text=text):
                self.assertIn('belum bisa memahami', await self.say(text))
        self.post.assert_not_awaited()

    async def test_duplicate_keys_and_provider_tool_calls_are_rejected(self):
        for fields in ({'content': '{"action":"summary","action":"draft","kind":"expense","category":"makan"}'},
                       {'tool_calls': [{'function': {'name': 'terminal'}}]}):
            with self.subTest(fields=fields):
                self.expense()
                self.post.return_value['choices'][0]['message'].update(fields)
                self.assertNotIn('Belum disimpan', await self.say('Aku habis 25 ribu buat makan'))
                self.assertIn('Tidak ada', await self.say('Iya, simpan'))
        self.assertEqual(self.ledger.cash_flow().transaction_count, 0)

    async def test_readback_resolves_lost_commit_acknowledgment(self):
        self.expense()
        await self.say('Aku habis 25 ribu buat makan')
        real_commit = TransactionStore.commit_add

        def commit_then_fail(store, **payload):
            real_commit(store, **payload)
            raise sqlite3.OperationalError('fictional lost acknowledgment')

        with patch.object(TransactionStore, 'commit_add', commit_then_fail):
            self.assertIn('Transaksi tersimpan', await self.say('Iya, simpan'))
        self.assertEqual(self.ledger.cash_flow().transaction_count, 1)

    async def test_model_cannot_override_period_or_misclassify_income_as_expense(self):
        self.model('summary', period='previous_month')
        self.assertIn('belum bisa memahami', await self.say('Bulan ini aku habis berapa?'))
        self.model('draft', kind='expense', category='gaji')
        self.assertIn('belum bisa memahami', await self.say('Aku gajian Rp1 juta'))
        self.model('draft', kind='income', category='gaji')
        self.assertIn('Pemasukan Rp1.000.000', await self.say('Aku gajian Rp1 juta'))
        self.assertIn('tersimpan', await self.say('Iya, simpan'))
        self.assertEqual(self.ledger.cash_flow().total_income, 1000000)
