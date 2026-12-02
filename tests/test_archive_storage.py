"""Archive journal migration, race detection and recovery using disposable SQLite."""
import sqlite3
import unittest
from contextlib import closing
from pathlib import Path
from tempfile import TemporaryDirectory

from finance_storage import ArchiveScope, IdempotencyConflict, StaleVersion, TransactionStore


class ArchiveStorageTests(unittest.TestCase):
    def setUp(self):
        folder = self.enterContext(TemporaryDirectory())
        self.path = Path(folder) / 'archive-fixture.db'
        self.store = TransactionStore(self.path)
        self.reader = TransactionStore(self.path, read_only=True)
        self.day = '2026-12-02'
        self.first = self.add('archive-storage-first')
        self.bulk = ArchiveScope(start_date=self.day, end_date=self.day)

    def add(self, key):
        return self.store.add_transaction(transaction_type='expense', amount_rupiah=10000, category='Makan',
                                          occurred_at=self.day + 'T10:00:00+07:00', idempotency_key=key)

    def test_lazy_migration_accepts_legacy_and_replay_preserves_original(self):
        with closing(sqlite3.connect(self.path, autocommit=True)) as conn:
            conn.execute('DROP TABLE transaction_corrections')  # Pre-correction schema fixture.
        raw = self.path.read_bytes()
        frozen = self.reader.preview_archive(self.bulk)
        self.assertEqual(self.path.read_bytes(), raw)
        self.assertEqual(frozen.total_rupiah, 10000)
        self.store.commit_archive(frozen, idempotency_key='archive-first')
        self.store.commit_archive(frozen, idempotency_key='archive-first')
        self.assertTrue(self.reader.verify_archive(frozen, idempotency_key='archive-first'))
        self.assertEqual(self.reader.list_transactions(archived=True), [self.first])
        self.assertEqual(self.reader.transaction_history(self.first.id), (self.first, []))
        self.assertIsNone(self.reader.get_versioned_transaction(self.first.id))
        with self.assertRaises(StaleVersion):
            self.store.correct_transaction(self.first.id, expected_version=0, changes={'amount_rupiah': 1},
                                           reason='Tes arsip', idempotency_key='archive-correct')
        restore = self.reader.preview_archive(ArchiveScope(transaction_id=self.first.id, restore=True))
        with self.assertRaises(IdempotencyConflict):
            self.store.commit_archive(restore, idempotency_key='archive-first')
        self.store.commit_archive(restore, idempotency_key='restore-first')
        self.assertEqual(self.reader.list_transactions(), [self.first])
        with self.assertRaises(StaleVersion):
            self.store.commit_archive(frozen, idempotency_key='different-operation')
        self.assertTrue(self.reader.verify_archive(frozen, idempotency_key='archive-first'))

    def test_insert_after_preview_cancels_entire_batch(self):
        preview = self.reader.preview_archive(self.bulk)
        second = self.add('archive-storage-second')
        with self.assertRaises(StaleVersion):
            self.store.commit_archive(preview, idempotency_key='archive-phantom')
        self.assertFalse(self.reader.verify_archive(preview, idempotency_key='archive-phantom'))
        self.assertCountEqual(self.reader.list_transactions(), [self.first, second])
        self.assertEqual(self.reader.list_transactions(archived=True), [])

    def test_write_failure_in_second_event_rolls_back_first_and_audit(self):
        initial = self.reader.preview_archive(ArchiveScope(transaction_id=self.first.id))
        self.store.commit_archive(initial, idempotency_key='archive-setup')
        undo = self.reader.preview_archive(ArchiveScope(transaction_id=self.first.id, restore=True))
        self.store.commit_archive(undo, idempotency_key='archive-setup-restore')
        self.add('archive-storage-second')
        preview = self.reader.preview_archive(self.bulk)
        with closing(sqlite3.connect(self.path, autocommit=True)) as conn:
            conn.execute('''CREATE TRIGGER fail_archive_test AFTER INSERT ON transaction_archive_events
                         WHEN NEW.operation_key = 'archive-injected-failure' AND
                         (SELECT count(*) FROM transaction_archive_events WHERE operation_key = NEW.operation_key) = 2
                         BEGIN SELECT RAISE(FAIL, 'fixture failure'); END''')
        with self.assertRaises(sqlite3.IntegrityError):
            self.store.commit_archive(preview, idempotency_key='archive-injected-failure')
        self.assertEqual(self.reader.cash_flow().transaction_count, 2)
        self.assertFalse(self.reader.verify_archive(preview, idempotency_key='archive-injected-failure'))
        with closing(sqlite3.connect(self.path, autocommit=True)) as conn:
            self.assertEqual(conn.execute('SELECT count(*) FROM archive_batches').fetchone(), (2,))
            self.assertEqual(conn.execute('SELECT count(*) FROM transaction_archive_events').fetchone(), (2,))
