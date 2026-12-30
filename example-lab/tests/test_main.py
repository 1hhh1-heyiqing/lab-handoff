import unittest
from main import average_score


class TestAverage(unittest.TestCase):
    def test_average(self):
        self.assertEqual(average_score(), 87.5)


if __name__ == "__main__":
    unittest.main()
