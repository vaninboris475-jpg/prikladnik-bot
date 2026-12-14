import unittest

from queue_order import arrange_queue
from queue_utils import parse_positions_list


class QueueOrderTests(unittest.TestCase):
    def test_pasted_inline_list(self):
        self.assertEqual(
            parse_positions_list("1. Анна Мария 2) Ира"),
            {"1": "Анна Мария", "2": "Ира"},
        )

    def test_admin_position_and_original_order(self):
        users = [10, 20, 30]
        for position, expected_index in [(0, 0), (2, 1), (12, 2)]:
            with self.subTest(position=position):
                result = arrange_queue(users, 10, position)
                self.assertEqual(result[expected_index], 10)
                self.assertCountEqual(result, users)
        self.assertEqual(users, [10, 20, 30])

    def test_absent_admin_is_not_added(self):
        self.assertCountEqual(arrange_queue([20, 30], 10, 1), [20, 30])
