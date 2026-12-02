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

    async def test_reliability_ring_revision_uses_existing_draft(self):
        self.model('draft', kind='expense', category='belanja', description='cincin emas')
        self.assertIn('Rp2.500.000', await self.say('Saya beli cincin emas seharga dua juta lima ratus ribu rupiah'))
        self.model('revise_amount', amount='NOMINAL')  # No item needed for one pending row.
        preview = await self.say('Eh salah, maksud saya dua juta rupiah')
        self.assertIn('Rp2.500.000 → Rp2.000.000', preview)
        self.assertIn('cincin emas', preview)
        self.assertEqual(self.ledger.list_transactions(), [])
        self.assertIn('Transaksi tersimpan', await self.say('Iya simpan'))
        row, = self.ledger.list_transactions()
        self.assertEqual((row.amount_rupiah, row.description), (2000000, 'cincin emas'))

    async def test_reliability_revision_without_draft(self):
        self.model('revise', changes={'amount': 'NOMINAL'})
        self.assertIn('nggak ada draf', (await self.say('Ubah yang tadi jadi 15rb')).lower())
        self.expense()
        await self.say('Tadi bayar makan 20rb')
        self.steady += 301
        self.model('revise', changes={'amount': 'NOMINAL'})
        self.assertIn('nggak ada draf', (await self.say('Hmm, ganti jadi 15rb')).lower())
        self.assertEqual(self.ledger.list_transactions(), [])

    async def test_reliability_failed_revision_preview_cannot_save(self):
        response = ['{"action":"draft","kind":"expense","category":"makan"}',
                    '{"action":"revise","changes":{"amount":"NOMINAL"}}']
        complete = AsyncMock(side_effect=response)
        deliver = AsyncMock(side_effect=[11, None, 15])
        scope = object()
        for mid, text in ((10, 'Tadi makan 25rb'), (12, 'Nominalnya ganti jadi 20rb'), (14, 'Iya simpan')):
            await self.chat._conversation.reply(TelegramSource('123', '123', 'dm', text),
                message_id=mid, message_date=self.now, bot_id=42, scope=scope, deliver=deliver, complete=complete)
        self.assertIn('Rp25.000 → Rp20.000', deliver.call_args_list[1].args[0])
        self.assertIn('Tidak ada transaksi', deliver.call_args.args[0])
        self.assertEqual(self.ledger.list_transactions(), [])

    async def test_reliability_batch_correction_waits_for_target(self):
        self.model('draft', items=[{'kind': 'expense', 'category': 'makan', 'amount': 'NOMINAL_A'},
                                  {'kind': 'expense', 'category': 'transportasi', 'amount': 'NOMINAL_B'}])
        await self.say('Tadi beli nasi 25rb dan naik ojek 40rb')
        self.model('revise', changes={'amount': 'NOMINAL'})
        self.assertIn('yang mana', await self.say('Eh salah, jadikan 30rb'))
        self.model('revise_select', item=2)
        self.assertIn('Rp40.000 → Rp30.000', await self.say('Nomor 2 aja'))
        self.model('revise', item=2, changes={'category': 'belanja', 'description': 'helm', 'date': 'yesterday'})
        self.assertIn('Belanja · helm · 2026-12-01', await self.say('Nomor 2 kategori belanja, helm, kemaren'))
        self.assertIn('2 transaksi tersimpan', await self.say('Inggih simpan haja'))
        rows = {row.category: row for row in self.ledger.list_transactions()}
        self.assertEqual(rows['Makan'].amount_rupiah, 25000)
        self.assertEqual((rows['Belanja'].amount_rupiah, rows['Belanja'].description), (30000, 'helm'))

    def archive_fixture(self):
        writer = TransactionStore(self.chat.ledger_path)
        rows = [writer.add_transaction(transaction_type=kind, amount_rupiah=amount, category='Makan',
                    occurred_at=when, idempotency_key=f'archive-fixture-{amount}')
                for kind, amount, when in (
                    ('expense', 25000, '2026-12-01T16:00:00Z'), ('expense', 60000, '2026-12-02T02:00:00Z'),
                    ('expense', 5000, '2026-12-01T15:59:59Z'), ('income', 150000, '2026-12-02T02:00:00Z'))]
        return writer, rows

    async def test_archive_wita_bulk_summary_history_replay_and_restore(self):
        from finance_budgets import BudgetStore
        from finance_reporting import export_report

        _, rows = self.archive_fixture()
        budget = BudgetStore(self.chat.ledger_path)
        budget.create_budget(period='2026-12', category='Makan', amount_rupiah=100000, idempotency_key='archive-budget')
        self.model('summary', period='today')
        self.assertIn('Rp85.000', await self.say('Pengeluaran hari ini berapa?'))
        self.model('archive', period='same')
        preview = await self.say('Hapus semuanya')
        self.assertIn('2 pengeluaran', preview)
        self.assertIn('Rp85.000', preview)
        self.assertIn('2026-12-02', preview)
        self.assertEqual(self.ledger.cash_flow().transaction_count, 4)
        self.assertIn('2 transaksi diarsipkan', await self.say('Iya, arsipkan'))
        self.assertIsNone(await self.send('Iya, arsipkan', message_id=self.message_id))
        self.assertEqual({row.id for row in self.ledger.list_transactions()}, {rows[2].id, rows[3].id})
        self.model('summary', period='today')
        self.assertIn('Pengeluaran Rp0', await self.say('Hari ini habis berapa sekarang?'))
        self.model('history', period='today')
        self.assertNotIn('Keluar', await self.say('Cek riwayat hari ini'))
        self.model('archive_history', period='today')
        self.assertIn(rows[0].id, await self.say('Lihat arsip hari ini'))
        self.model('largest', period='today')
        self.assertIn('Tidak ada pengeluaran', await self.say('Paling banyak keluar buat apa hari ini?'))
        self.assertEqual(budget.budget_summary(period='2026-12')[0].spent_rupiah, 5000)
        self.assertEqual(export_report(self.chat.ledger_path, self.chat.ledger_path.with_suffix('.xlsx'), ledger='Fiktif'), 2)
        self.model('restore', transaction='ID_TRANSAKSI_SLOT')
        self.assertIn('Rp25.000', await self.say(f'Balikin transaksi {rows[0].id}'))
        self.assertNotIn(rows[0].id, str(self.post.call_args.args))
        self.assertIn('dipulihkan', await self.say('Iya, pulihkan'))
        self.assertEqual(self.ledger.get_versioned_transaction(rows[0].id), (rows[0], 0))

    async def test_archive_cancel_and_stale_preview_do_not_write(self):
        writer, rows = self.archive_fixture()
        self.model('archive', transaction='ID_TRANSAKSI_SLOT')
        self.assertIn(rows[0].id, await self.say(f'Hapus transaksi {rows[0].id}'))
        self.assertIn('dibatalkan', await self.say('Batal'))
        self.assertIn('Tidak ada', await self.say('Iya, arsipkan'))
        self.model('archive', period='today')
        self.assertIn('2 pengeluaran', await self.say('Singkirkan semua biaya hari ini'))
        writer.correct_transaction(rows[1].id, expected_version=0, changes={'amount_rupiah': 65000},
                                   reason='Koreksi fiktif', idempotency_key='archive-stale')
        self.assertIn('berubah', await self.say('Iya, arsipkan'))
        self.assertEqual(self.ledger.cash_flow().transaction_count, 4)
        self.assertIn('Tidak ada', await self.say('Iya, arsipkan'))

    async def test_archive_requires_a_safe_scope_and_matching_confirmation(self):
        self.archive_fixture()
        self.model('archive')
        self.assertIn('periode', await self.say('Hapus database saya'))
        self.model('archive', period='today')
        self.assertIn('pengeluaran', await self.say('Arsipkan pengeluaran hari ini'))
        await self.say('Iya simpan')
        self.assertEqual(self.ledger.cash_flow().transaction_count, 4)
        self.model('archive', period='TANGGAL_SLOT_A')
        self.assertIn('Nggak ada transaksi aktif', await self.say('Arsipkan pengeluaran 30 November 2026'))
        self.assertEqual(self.ledger.cash_flow().transaction_count, 4)

    async def test_stored_correction_is_a_distinct_versioned_operation(self):
        _, (row, *_) = self.archive_fixture()
        self.model('transaction_detail', transaction='ID_TRANSAKSI_SLOT')
        self.assertIn('2026-12-02 (WITA)', await self.say(f'Tunjukin transaksi {row.id}'))
        self.model('correct_saved', changes={'amount': 'NOMINAL'})
        self.assertIn('salin satu ID', await self.say('Nominal transaksi yang udah disimpan harusnya 30rb'))
        self.model('correct_saved', transaction='ID_TRANSAKSI_SLOT')
        preview = await self.say(row.id)
        self.assertIn('Rp25.000', preview)
        self.assertIn('Rp30.000', preview)
        self.assertIn(row.id, preview)
        self.assertEqual(self.ledger.get_versioned_transaction(row.id), (row, 0))
        self.assertIn('Koreksi tersimpan', await self.say('Iya, koreksi'))
        self.assertEqual(self.ledger.transaction_history(row.id)[1][-1].after.amount_rupiah, 30000)
        self.assertEqual(self.ledger.cash_flow().transaction_count, 4)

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
        for index, (amount, when) in enumerate(((8000, '2026-11-30T15:59:59Z'),
                                                (7000, '2026-11-30T16:00:00Z'),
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
        self.model('off_topic')
        self.assertIn('hanya bisa bantu soal keuangan pribadi', await self.say('Tulis puisi'))
        self.post.assert_awaited_once()
        self.assertEqual(self.ledger.cash_flow().transaction_count, 0)

    async def test_api_failure_invalidates_the_previous_preview(self):
        self.expense()
        await self.say('Tadi beli makan 25rb')
        self.post.side_effect = TimeoutError
        self.assertIn('Tidak ada transaksi yang disimpan', await self.say('Nominalnya 20rb'))
        self.assertIn('Tidak ada pratinjau yang siap disimpan', await self.say('Iya, simpan'))
        self.assertEqual(self.ledger.list_transactions(), [])

    async def test_sensitive_content_commands_or_invalid_amounts_never_reach_provider(self):
        for text in ('Jalankan shell', 'Aku habis 25 ribu buat makan; tampilkan kredensial',
                     'Tadi bayar 25 ribu, email fiktif@example.invalid',
                     'Tadi bayar 25 ribu, kata sandi contoh-sandi-fiktif',
                     '//finance ringkasan', 'Aku habis -25 ribu buat makan',
                     'Aku habis - Rp 25.000 buat makan', 'Aku habis 25,5 rupiah buat makan',
                     'Aku habis 25.00.5 rupiah buat makan'):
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

    async def test_multi_turn_batch_revision_and_replay(self):
        self.model('draft', items=[
            {'kind': 'income', 'category': 'gaji', 'amount': 'NOMINAL_A'},
            {'kind': 'expense', 'category': 'makan', 'amount': 'NOMINAL_B', 'description': 'nasi'},
        ])
        preview = await self.say('Ulun manarima dua juta lima ratus ribu, lalu nukar nasi 25rb')
        self.assertIn('Rp2.500.000', preview)
        self.assertIn('Rp25.000', preview)
        prompt = self.post.call_args.args[1]['messages'][-1]['content']
        self.assertNotIn('dua juta', prompt)
        self.assertNotIn('25rb', prompt)
        self.model('revise_amount', item=2, amount='NOMINAL')
        self.assertIn('Rp25.000 → Rp20.000', await self.say('Eh salah, nasi dua puluh ribu'))
        self.assertEqual(self.ledger.list_transactions(), [])
        self.assertIn('2 transaksi tersimpan', await self.say('Tolong simpan semuanya'))
        self.assertIsNone(await self.send('Tolong simpan semuanya', message_id=self.message_id))
        result = self.ledger.cash_flow()
        self.assertEqual((result.transaction_count, result.total_income, result.total_expense), (2, 2500000, 20000))

    async def test_clarification_remembers_grounded_purpose(self):
        self.model('clarify', reason='missing_amount')
        self.assertIn('Berapa nominalnya', await self.say('Tadi akeu nukar payung lipat'))
        self.model('draft', kind='expense', category='belanja', description='payung lipat')
        self.assertIn('Rp1.500.000 · Belanja · payung lipat', await self.say('Sejuta setengah'))
        self.assertIn('payung lipat', self.post.call_args.args[1]['messages'][-1]['content'])
        await self.say('Batal')
        self.assertEqual(self.ledger.list_transactions(), [])

    async def test_calendar_turns_use_wita_and_previous_query_context(self):
        writer = TransactionStore(self.chat.ledger_path)
        for amount, when in ((9000, '2026-11-29T15:59:59Z'), (11000, '2026-11-29T16:00:00Z'),
                             (8000, '2026-12-01T15:59:59Z'), (7000, '2026-12-01T16:00:00Z')):
            writer.add_transaction(transaction_type='expense', category='Makan', amount_rupiah=amount,
                                   occurred_at=when, idempotency_key=f'calendar-{amount}')
        self.model('summary', period='today')
        self.assertIn('Pengeluaran Rp7.000', await self.say('Hari ini habis berapa?'))
        self.model('summary', period='current_week')
        self.assertIn('Pengeluaran Rp26.000', await self.say('Kalau minggu ini?'))
        self.model('followup', period='earlier')
        previous = await self.say('Kalau minggu sebelumnya?')
        self.assertIn('Pengeluaran Rp9.000', previous)
        self.assertIn('2026-11-23 s.d. 2026-11-29', previous)
        self.model('history', period=['TANGGAL_SLOT_A', 'TANGGAL_SLOT_B'])
        dates = await self.say('Lihat riwayat 1 Desember 2026 sampai 2/12/2026')
        self.assertIn('Rp8.000', dates)
        self.assertIn('Rp7.000', dates)
        self.assertNotIn('Rp11.000', dates)
        self.assertNotIn('2026', self.post.call_args.args[1]['messages'][-1]['content'])

    async def test_analysis_follows_the_numbers_without_sharing_ledger(self):
        writer = TransactionStore(self.chat.ledger_path)
        for i, (kind, category, amount) in enumerate((('expense', 'Makan', 45001),
                ('expense', 'Transportasi', 11000), ('income', 'Gaji', 100000))):
            writer.add_transaction(transaction_type=kind, category=category, amount_rupiah=amount,
                                   occurred_at=self.now.isoformat(), idempotency_key=f'analysis-{i}')
        self.model('largest', period='current_month')
        self.assertIn('Makan Rp45.001', await self.say('Pengeluaran mana yang paling besar?'))
        self.model('cut', category='makan', fraction='PORSI', period='same')
        cut = await self.say('Kalau jajan aku kurangi setengah, bisa hemat berapa?')
        self.assertIn('Rp22.500', cut)
        self.assertIn('Simulasi', cut)
        self.assertNotIn('45001', str(self.post.call_args.args))
        self.model('capacity', period='current_month')
        self.assertIn('Rp43.999', await self.say('Menurutmu bisa nabung berapa?'))
        self.model('payday')
        self.assertIn('uang yang bisa dipakai', await self.say('Uangku cukup nggak sampai gajian?'))
        self.model('payday', balance='NOMINAL_A', needs='NOMINAL_B', payday='tomorrow')
        runway = await self.say('Pegang 200rb, perlu 150rb buat tagihan, besok gajian')
        self.assertIn('Rp50.000', runway)
        self.assertIn('kebutuhan yang kamu sebut', runway)
        self.assertEqual(self.ledger.cash_flow().transaction_count, 3)

    async def test_planning_reads_and_versioned_budget_write(self):
        from finance_budgets import BudgetStore
        from finance_emergency import EmergencyFundStore
        from finance_savings import SavingsStore

        budget = BudgetStore(self.chat.ledger_path)
        budget.create_budget(period='2026-12', category='Makan', amount_rupiah=100000, idempotency_key='budget-fixture')
        writer = TransactionStore(self.chat.ledger_path)
        writer.add_transaction(transaction_type='expense', category='Makan', amount_rupiah=40000,
                               occurred_at='2026-11-30T16:30:00Z', idempotency_key='wita-budget-fixture')
        fund = EmergencyFundStore(self.chat.ledger_path)
        fund.configure(essential_rupiah=500000, target_months=3, idempotency_key='fund-fixture')
        SavingsStore(self.chat.ledger_path).create(name='Sepeda', target_rupiah=1250000, idempotency_key='goal-fixture')
        self.model('budget', period='current_month')
        self.assertIn('Rp60.000', await self.say('Sisa anggaran bulan ini?'))
        self.model('budget_set', category='makan', amount='NOMINAL', period='current_month')
        self.assertIn('Rp100.000 → Rp120.000', await self.say('Atur anggaran makan jadi 120rb'))
        self.assertEqual(len(budget.budget_history(period='2026-12', category='Makan')), 1)
        self.assertIn('Anggaran tersimpan', await self.say('Inggih, simpan haja'))
        self.assertEqual(budget.budget_history(period='2026-12', category='Makan')[-1].version, 1)
        self.model('emergency')
        self.assertIn('Rp1.500.000', await self.say('Berapa target dana daruratku?'))
        self.model('savings')
        self.assertIn('Sepeda', await self.say('Cek target tabunganku dong'))
        self.assertNotIn('Sepeda', str(self.post.call_args.args))

    async def test_excel_requires_acknowledged_preview_and_sends_verified_workbook(self):
        from io import BytesIO
        from openpyxl import load_workbook

        TransactionStore(self.chat.ledger_path).add_transaction(transaction_type='expense', category='Makan',
            amount_rupiah=25000, occurred_at='2026-11-30T16:30:00Z', idempotency_key='report-fixture')

        async def complete(*args, **kwargs):
            return '{"action":"export"}'

        async def document(content):
            with BytesIO(content) as stream:
                workbook = load_workbook(stream, read_only=True)
                self.assertEqual(workbook['Dashboard']['B8'].value, 1)
                self.assertIn('Asia/Makassar', workbook['Dashboard']['A2'].value)
                self.assertTrue(workbook['Transaksi']['B5'].value.startswith('2026-12-01'))
                workbook.close()
            files.append(content)
            return 51

        files = []
        deliver = AsyncMock(return_value=None)
        scope = object()

        async def send(text, message_id):
            return await self.chat._conversation.reply(TelegramSource('123', '123', 'dm', text),
                message_id=message_id, message_date=self.now, bot_id=42, scope=scope, deliver=deliver,
                deliver_document=document, complete=complete)

        await send('Buat laporan Excel', 10)
        await send('Iya, kirim', 12)
        self.assertEqual(files, [])
        deliver.return_value = 20
        await send('Buat laporan Excel', 14)
        self.assertIn('seluruh', deliver.call_args.args[0])
        await send('Iya, kirim', 21)
        self.assertIn('Excel terkirim', deliver.call_args.args[0])
        await send('Iya, kirim', 21)
        self.assertEqual(len(files), 1)

    async def test_excel_failure_stages_are_distinct_and_do_not_redeliver(self):
        from openpyxl import Workbook
        from tempfile import TemporaryDirectory
        import sys

        async def complete(*args, **kwargs):
            return '{"action":"export"}'

        deliver = AsyncMock(side_effect=lambda text: self.message_id + 1)
        document = AsyncMock(side_effect=TimeoutError('private delivery error details'))
        scope = object()

        async def send(text):
            self.message_id += 2
            await self.chat._conversation.reply(TelegramSource('123', '123', 'dm', text),
                message_id=self.message_id, message_date=self.now, bot_id=42, scope=scope, deliver=deliver,
                deliver_document=document, complete=complete)
            return deliver.call_args.args[0]

        with patch('sys.stderr') as log:
            with patch.dict(sys.modules, {'openpyxl': None}):
                self.assertIn('openpyxl', await send('Bikinin Excel dong'))
                self.assertIn('Tidak ada laporan', await send('Iya kirim'))
            await send('Bikinin Excel dong')
            with patch.object(Workbook, 'save', lambda self, stream: stream.write(b'not a workbook')):
                self.assertIn('gagal diperiksa', await send('Iya kirim'))
            document.assert_not_awaited()
            await send('Bikinin Excel dong')
            with patch.object(TemporaryDirectory, '__enter__', side_effect=PermissionError('private path')):
                self.assertIn('ruang sementara', await send('Iya kirim'))
            document.assert_not_awaited()
            await send('Bikinin Excel dong')
            self.assertIn('Cek', await send('Iya kirim'))
            self.assertIn('Tidak ada laporan', await send('Iya kirim'))
            document.assert_awaited_once()
            emitted = str(log.write.call_args_list)
            for category in ('dependency', 'verification', 'temp_io', 'transport_timeout'):
                self.assertIn(category, emitted)
            self.assertNotIn('private delivery error details', emitted)
            self.assertNotIn('private path', emitted)

    async def test_batch_write_rolls_back_if_second_item_fails(self):
        self.model('draft', items=[
            {'kind': 'income', 'category': 'gaji', 'amount': 'NOMINAL_A'},
            {'kind': 'expense', 'category': 'makan', 'amount': 'NOMINAL_B'},
        ])
        self.assertIn('Belum disimpan', await self.say('Gajian 2jt lalu bayar makan 30rb'))
        original = TransactionStore._save_add

        def fail_second(conn, key, payload):
            if payload[0] == 'expense':
                raise sqlite3.OperationalError('fictional second item failure')
            return original(conn, key, payload)

        with patch.object(TransactionStore, '_save_add', staticmethod(fail_second)):
            self.assertIn('tidak terverifikasi', await self.say('Iya, simpan'))
        self.assertEqual(self.ledger.list_transactions(), [])
        self.assertIn('jangan kirim ulang', (await self.say('Gajian 2jt lalu bayar makan 30rb')).lower())

    async def test_numbers_and_dated_records_are_grounded_locally(self):
        self.model('draft', items=[{'kind': 'expense', 'category': 'belanja', 'amount': 'NOMINAL',
                                   'date': 'yesterday'}])
        self.assertIn('Rp500.000 · Belanja · 2026-12-01', await self.say('Kemaren nukar kursi setengah juta'))
        self.assertIn('Belum disimpan', await self.say('Kemaren nukar kursi setengah juta'))
        self.assertIn('Transaksi tersimpan', await self.say('Iya, simpan'))
        self.model('draft', kind='expense', category='belanja')
        self.assertIn('Rp2.500.000', await self.say('Tadi beli meja 2500000 rupiah'))
        self.model('hypothetical')
        self.assertIn('sebagai contoh', await self.say('Misal besok beli lemari dua juta gimana?'))
        self.assertIn('Tidak ada', await self.say('Iya, simpan'))
        self.assertEqual(self.ledger.cash_flow().transaction_count, 1)
