import unittest

from queue_utils import human_delta, parse_positions_list


class QueueTests(unittest.TestCase):
    def test_positions_from_chat(self):
        self.assertEqual(
            parse_positions_list("2) Ира\n1. Анна Мария"),
            {"2": "Ира", "1": "Анна Мария"},
        )

    def test_invalid_positions(self):
        self.assertIsNone(parse_positions_list("0. Ира\nпервый"))

    def test_overdue_queue(self):
        self.assertEqual(human_delta(-1), "просрочено")

    def test_countdown_rounds_to_minutes(self):
        self.assertEqual(human_delta(3661), "через 1ч 1м")
