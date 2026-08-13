"""Tests for ink well keep-out checks on manual motion endpoints."""

import unittest

try:
    from server import ink_dip
except ImportError:
    import ink_dip


class SegmentIntersectsKeepoutTests(unittest.TestCase):
    """Test the segment_intersects_keepout helper directly."""

    def test_segment_through_centre_is_blocked(self):
        """A segment passing through the well centre must collide."""
        result = ink_dip.segment_intersects_keepout(
            (0.0, 50.0),
            (100.0, 50.0),
            centre_mm=(50.0, 50.0),
            radius_mm=10.0,
        )
        self.assertIsNotNone(result)
        self.assertEqual(result["motion"], "manual")
        self.assertLessEqual(result["distance_mm"], 10.0)

    def test_segment_ending_inside_circle_is_blocked(self):
        """A segment whose endpoint is inside the circle must collide."""
        result = ink_dip.segment_intersects_keepout(
            (0.0, 0.0),
            (50.0, 50.0),
            centre_mm=(50.0, 50.0),
            radius_mm=10.0,
        )
        self.assertIsNotNone(result)
        self.assertEqual(result["distance_mm"], 0.0)

    def test_segment_starting_inside_circle_is_blocked(self):
        """A segment whose start is inside the circle must collide."""
        result = ink_dip.segment_intersects_keepout(
            (50.0, 50.0),
            (200.0, 200.0),
            centre_mm=(50.0, 50.0),
            radius_mm=10.0,
        )
        self.assertIsNotNone(result)

    def test_segment_passing_near_is_blocked(self):
        """A segment that passes within radius must collide."""
        # Horizontal line at y=55, well at (50, 50) with radius 10 -> distance 5 < 10
        result = ink_dip.segment_intersects_keepout(
            (0.0, 55.0),
            (100.0, 55.0),
            centre_mm=(50.0, 50.0),
            radius_mm=10.0,
        )
        self.assertIsNotNone(result)
        self.assertAlmostEqual(result["distance_mm"], 5.0, places=2)

    def test_segment_clear_of_circle_is_allowed(self):
        """A segment far from the well must return None."""
        result = ink_dip.segment_intersects_keepout(
            (0.0, 0.0),
            (100.0, 0.0),
            centre_mm=(50.0, 50.0),
            radius_mm=10.0,
        )
        self.assertIsNone(result)

    def test_segment_just_outside_radius_is_allowed(self):
        """A segment whose nearest point is just beyond the radius is clear."""
        # Horizontal line at y=61, well at (50, 50) with radius 10 -> distance 11 > 10
        result = ink_dip.segment_intersects_keepout(
            (0.0, 61.0),
            (100.0, 61.0),
            centre_mm=(50.0, 50.0),
            radius_mm=10.0,
        )
        self.assertIsNone(result)

    def test_zero_radius_returns_none(self):
        """A well with zero radius should not trigger a collision."""
        result = ink_dip.segment_intersects_keepout(
            (50.0, 50.0),
            (50.0, 50.0),
            centre_mm=(50.0, 50.0),
            radius_mm=0.0,
        )
        self.assertIsNone(result)

    def test_negative_radius_returns_none(self):
        """A well with negative radius should not trigger a collision."""
        result = ink_dip.segment_intersects_keepout(
            (50.0, 50.0),
            (50.0, 50.0),
            centre_mm=(50.0, 50.0),
            radius_mm=-5.0,
        )
        self.assertIsNone(result)

    def test_zero_length_segment_inside_circle(self):
        """A stationary point inside the circle must collide."""
        result = ink_dip.segment_intersects_keepout(
            (50.0, 50.0),
            (50.0, 50.0),
            centre_mm=(50.0, 50.0),
            radius_mm=10.0,
        )
        self.assertIsNotNone(result)

    def test_zero_length_segment_outside_circle(self):
        """A stationary point outside the circle must be clear."""
        result = ink_dip.segment_intersects_keepout(
            (0.0, 0.0),
            (0.0, 0.0),
            centre_mm=(50.0, 50.0),
            radius_mm=10.0,
        )
        self.assertIsNone(result)


if __name__ == "__main__":
    unittest.main()
