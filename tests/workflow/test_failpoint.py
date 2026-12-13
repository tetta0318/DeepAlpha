"""Check the public stop-point interface without terminating the test runner."""

import os
import unittest
from unittest.mock import patch

from deepalpha.failpoint import POINTS, failpoint, validate


class FailpointTests(unittest.TestCase):
    def test_unknown_call_is_an_error_even_when_disabled(self):
        with patch.dict(os.environ, {"DEEPALPHA_STOP_AT": ""}):
            with self.assertRaises(ValueError):
                failpoint("unknown")
            for point in POINTS:
                failpoint(point)

    def test_reserved_digest_point_is_a_valid_selection(self):
        with patch.dict(os.environ, {"DEEPALPHA_STOP_AT": "advance.digests_planned#2"}):
            validate()
            failpoint("advance.submitted")
