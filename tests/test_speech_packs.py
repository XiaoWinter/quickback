import unittest

from app.speech_packs import MAX_WORDS, MIN_WORDS, pack_speech, word_count


class SpeechPackTests(unittest.TestCase):
    def test_short_passage_stays_one_pack(self):
        text = "I like living in the countryside because it is quiet and peaceful."
        packs = pack_speech(text)
        self.assertEqual(packs, [text])

    def test_long_passage_splits_near_target(self):
        text = (
            "I grew up in a small village near the mountains, and life there was simple. "
            "Every morning I walked to school with my friends along a quiet road. "
            "In the afternoon we helped our parents on the farm and fed the animals. "
            "At night the sky was full of stars, so we often sat outside and talked. "
            "Those years still shape the way I think about home and family today."
        )
        packs = pack_speech(text)
        self.assertGreaterEqual(len(packs), 2)
        for pack in packs:
            size = word_count(pack)
            self.assertLessEqual(size, MAX_WORDS + 8)
        self.assertEqual(" ".join(packs).split(), text.split())
        for pack in packs[:-1]:
            self.assertGreaterEqual(word_count(pack), MIN_WORDS)

    def test_empty_text(self):
        self.assertEqual(pack_speech(""), [])
        self.assertEqual(pack_speech("   "), [])


if __name__ == "__main__":
    unittest.main()
