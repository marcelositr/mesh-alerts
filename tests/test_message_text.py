import unittest

from mesh_alerts.message_text import MAX_MESSAGE_BYTES, truncate_message


class TruncateMessageTests(unittest.TestCase):
    def test_short_text_is_unchanged(self):
        self.assertEqual(truncate_message("Atenção: chuva forte"), "Atenção: chuva forte")

    def test_accented_text_is_limited_by_bytes_not_characters(self):
        truncated = truncate_message("á" * 200)
        self.assertEqual(len(truncated.encode("utf-8")), MAX_MESSAGE_BYTES)
        self.assertEqual(len(truncated), MAX_MESSAGE_BYTES // 2)

    def test_never_splits_a_multibyte_character(self):
        truncated = truncate_message("ç" * 50, max_bytes=51)
        self.assertLessEqual(len(truncated.encode("utf-8")), 51)
        truncated.encode("utf-8").decode("utf-8")

    def test_prefers_word_boundary_over_cutting_a_word(self):
        text = " ".join(["inundação"] * 40)
        truncated = truncate_message(text)
        self.assertLessEqual(len(truncated.encode("utf-8")), MAX_MESSAGE_BYTES)
        self.assertTrue(truncated.endswith("inundação"))

    def test_invalid_budget_is_rejected(self):
        with self.assertRaises(ValueError):
            truncate_message("texto", max_bytes=0)


if __name__ == "__main__":
    unittest.main()
