import unittest

from app.statuses import STATUSES


class StatusesTest(unittest.TestCase):
    def test_statuses(self):
        self.assertEqual(STATUSES, ("NEW", "IN_PROGRESS", "DONE"))


if __name__ == "__main__":
    unittest.main()
