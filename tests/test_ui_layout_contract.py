"""Layout-contract helper: overflow is a fail, node presence is not the criterion."""
from __future__ import annotations

from tests.helpers.ui_layout_contract import (
    ARCHIVE_FAILURE_COUNTS,
    Rect,
    archive_workspace_rects,
    contained_in,
    horizontal_overflow,
    overlaps,
    unbounded_stack_height,
)


def test_approved_archive_layout_keeps_panels_in_viewport_for_failure_counts():
    page = Rect(0, 0, 1680, 980)
    for count in ARCHIVE_FAILURE_COUNTS:
        rects = archive_workspace_rects(failure_rows=count, scroll_failures=True)
        assert contained_in(rects["settings"], page)
        assert contained_in(rects["records"], page)
        assert contained_in(rects["log"], page)
        assert not overlaps(rects["settings"], rects["records"])
        assert not overlaps(rects["settings"], rects["log"])
        assert not horizontal_overflow(rects["records"], page)
        assert rects["records"].bottom <= rects["log"].y + 1


def test_unbounded_failure_stack_is_detected_as_contract_violation():
    page = Rect(0, 0, 1680, 980)
    assert unbounded_stack_height(36.0, 100, page.h) is True
    assert unbounded_stack_height(36.0, 0, page.h) is False
    broken = archive_workspace_rects(failure_rows=100, row_height=36.0, scroll_failures=False)
    assert contained_in(broken["records"], page) is False
    long_line = Rect(16, 80, 2200, 20)
    assert horizontal_overflow(long_line, page) is True
