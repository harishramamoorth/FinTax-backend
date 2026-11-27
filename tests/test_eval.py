import unittest

from eval.run import load_gold_cases, score_predictions


class EvaluationHarnessTests(unittest.TestCase):
    def test_gold_set_uses_supplied_postings_and_quiz_cases(self):
        cases = load_gold_cases()
        self.assertEqual(len(cases), 20)
        self.assertEqual(cases[0]["expected_debit_accounts"], ["10000"])
        self.assertEqual(cases[-1]["expected_account"], "8611")

    def test_scorer_checks_exact_posting_sides_and_quiz_account(self):
        cases = load_gold_cases()
        predictions = {
            "posting-01": {"debit_account": "10000", "credit_account": "8400"},
            "quiz-01": {"debit_account": "1360", "credit_account": "1000"},
        }
        report = score_predictions(cases, predictions)
        self.assertEqual(report["standard_postings"]["correct"], 1)
        self.assertEqual(report["standard_postings"]["total"], 14)
        self.assertEqual(report["compass_quiz"]["correct"], 1)
        self.assertEqual(report["compass_quiz"]["total"], 6)


if __name__ == "__main__":
    unittest.main()
