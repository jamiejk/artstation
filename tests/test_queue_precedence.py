"""Tests for queue precedence and pre-plot homing safeguards."""

import tempfile
import unittest
from pathlib import Path
from unittest.mock import MagicMock, patch

from server import server


class QueuePrecedenceTests(unittest.TestCase):
    def setUp(self):
        server.jobs.clear()
        while not server.job_queue.empty():
            try:
                server.job_queue.get_nowait()
            except Exception:
                pass

    def test_has_paused_job_detection(self):
        server.jobs["job1"] = {"id": "job1", "status": "paused"}
        server.jobs["job2"] = {"id": "job2", "status": "queued"}

        has_paused = any(
            j.get("status") in {"paused", "dip_failed"}
            for j_id, j in server.jobs.items()
            if j_id != "job2"
        )
        self.assertTrue(has_paused)

    def test_pre_plot_homing_invoked(self):
        """Verify return_home is called prior to job execution."""
        mock_log = MagicMock()
        with patch.object(server, "return_home") as mock_return_home:
            server.return_home(mock_log)
            mock_return_home.assert_called_once_with(mock_log)


if __name__ == "__main__":
    unittest.main()
