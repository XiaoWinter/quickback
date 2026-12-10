import tempfile
import unittest
from pathlib import Path

from app.listen_retells import ListenRetellStore
from app.storage import NotFound, StorageError


class ListenRetellStoreTests(unittest.TestCase):
    def test_save_list_and_drop(self):
        with tempfile.TemporaryDirectory() as tmp:
            store = ListenRetellStore(Path(tmp))
            saved = store.save("demo-question", 0, 1, b"x" * 500, "audio/webm", 1200)
            self.assertTrue(saved["has_retell"])
            listed = store.list_for("demo-question")
            self.assertTrue(listed["0:1"]["has_retell"])
            path, mime = store.path("demo-question", 0, 1)
            self.assertTrue(path.is_file())
            self.assertEqual(mime, "audio/webm")
            store.drop("demo-question", 0, 1)
            self.assertEqual(store.list_for("demo-question"), {})
            with self.assertRaises(NotFound):
                store.path("demo-question", 0, 1)

    def test_rejects_bad_ids(self):
        with tempfile.TemporaryDirectory() as tmp:
            store = ListenRetellStore(Path(tmp))
            with self.assertRaises(StorageError):
                store.save("Bad Id", 0, 0, b"x" * 500, "audio/webm", 1000)

    def test_set_and_clear_cut(self):
        with tempfile.TemporaryDirectory() as tmp:
            store = ListenRetellStore(Path(tmp))
            saved = store.set_cut("demo-question", 0, 2, start_ms=1500, has_start=True)
            self.assertEqual(saved["start_ms"], 1500)
            self.assertIsNone(saved["end_ms"])
            updated = store.set_cut("demo-question", 0, 2, end_ms=4200, has_end=True)
            self.assertEqual(updated["start_ms"], 1500)
            self.assertEqual(updated["end_ms"], 4200)
            listed = store.cuts_for("demo-question")["0:2"]
            self.assertEqual(listed["start_ms"], 1500)
            self.assertEqual(listed["end_ms"], 4200)
            cleared = store.set_cut("demo-question", 0, 2, clear=True)
            self.assertIsNone(cleared["start_ms"])
            self.assertIsNone(cleared["end_ms"])
            self.assertEqual(store.cuts_for("demo-question"), {})


if __name__ == "__main__":
    unittest.main()
