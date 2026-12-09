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


if __name__ == "__main__":
    unittest.main()
