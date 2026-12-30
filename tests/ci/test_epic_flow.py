"""Tests of the one-ticket-at-a-time rule in .github/scripts/epic_flow.py. No network."""
import importlib.util
import pathlib
import sys
import unittest

SCRIPT = pathlib.Path(__file__).resolve().parents[2] / ".github/scripts/epic_flow.py"
spec = importlib.util.spec_from_file_location("epic_flow", SCRIPT)
epic_flow = importlib.util.module_from_spec(spec)
sys.dont_write_bytecode, _old = True, sys.dont_write_bytecode  # test_ci_workflow reads every file in .github as text
spec.loader.exec_module(epic_flow)
sys.dont_write_bytecode = _old
moves = epic_flow.ticket_moves

READY, WORK, DEV, DONE = (True, "Ready"), (True, "In progress"), (True, "Dev complete"), (False, "Closed")


class TicketMoves(unittest.TestCase):
    def test_first_ready_ticket_in_queue_order_starts(self):
        self.assertEqual(moves({1: READY, 2: READY, 3: DONE}, [3, 2, 1]), {2: "In progress"})

    def test_nothing_moves_while_one_is_in_progress(self):
        self.assertEqual(moves({1: READY, 2: WORK}, [1, 2]), {})

    def test_next_starts_after_dev_complete(self):
        self.assertEqual(moves({1: DEV, 2: READY}, [1, 2]), {2: "In progress"})

    def test_closed_while_in_progress_starts_the_next(self):
        self.assertEqual(moves({1: (False, "In progress"), 2: READY}, [1, 2]), {1: "Closed", 2: "In progress"})

    def test_opened_pr_wins_and_the_other_goes_back(self):
        self.assertEqual(moves({1: WORK, 2: WORK}, [1, 2], started=2), {1: "Ready"})

    def test_two_in_progress_keeps_the_first_in_the_queue(self):
        self.assertEqual(moves({1: WORK, 2: WORK}, [2, 1]), {1: "Ready"})

    def test_all_waiting_for_review_or_closed_starts_nothing(self):
        self.assertEqual(moves({1: DEV, 2: DONE}, [1, 2]), {})

    def test_ready_ticket_of_another_epic_does_not_start(self):
        self.assertEqual(moves({1: DONE, 9: READY}, [1]), {})


class EpicOrderAndTicketType(unittest.TestCase):
    def test_order_ends_with_e9(self):
        self.assertEqual(len(epic_flow.ORDER), 10)
        self.assertEqual(epic_flow.ORDER[-1], 525)

    def test_ticket_type_from_label(self):
        kind = epic_flow.ticket_type
        for label, option in (("spike", "Spike"), ("bug", "Bug"), ("story", "Story"), ("ticket", "Story")):
            self.assertEqual(kind(999, {label}, None), option, label)
        self.assertIsNone(kind(999, {"spike"}, "Story"))  # a set value stays
        self.assertIsNone(kind(525, {"epic"}, None))  # an epic gets none


if __name__ == "__main__":
    unittest.main()
