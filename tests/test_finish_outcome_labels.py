import unittest

from alysis_code.run_outcome import task_outcome_fields, task_outcome_record


class FinishOutcomeLabelsTest(unittest.TestCase):
    def assert_stop_outcome(self, reason: str, expected: str) -> None:
        record = task_outcome_record(exit_code=0, reason=reason)
        projected = task_outcome_fields(record)
        self.assertEqual(projected["task_outcome"]["outcome"], expected)
        self.assertEqual(projected["task_outcome"]["reason"], reason)
        self.assertEqual(projected["task_outcome"]["exit_code"], 0)
        self.assertIs(projected["verified_success"], False)

    def test_site_permission_pauses_task(self) -> None:
        self.assert_stop_outcome("computer_use_site_permission_required", "blocked")

    def test_exhausted_empty_response_retries_leave_task_incomplete(self) -> None:
        self.assert_stop_outcome("empty_response_anomaly_retry_exhausted", "incomplete")
