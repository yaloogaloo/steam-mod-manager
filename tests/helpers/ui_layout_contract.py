"""Reusable geometry checks for SMM UI contracts.

These helpers do not launch the product UI. They decide whether rectangles
would overflow, overlap, or grow without bound. Qt/WebEngine tests should
measure real DOM boxes, then call these predicates. Presence of a node is
not a visual pass.
"""
from __future__ import annotations

from dataclasses import dataclass

APPROVED_ARCHIVE_VIEWPORT = (1680, 980)
ARCHIVE_FAILURE_COUNTS = (0, 1, 17, 100)


@dataclass(frozen=True)
class Rect:
    x: float
    y: float
    w: float
    h: float

    @property
    def right(self) -> float:
        return self.x + self.w

    @property
    def bottom(self) -> float:
        return self.y + self.h


def contained_in(child: Rect, parent: Rect, *, tol: float = 1.0) -> bool:
    return (
        child.x + tol >= parent.x
        and child.y + tol >= parent.y
        and child.right <= parent.right + tol
        and child.bottom <= parent.bottom + tol
    )


def overlaps(a: Rect, b: Rect, *, tol: float = 0.5) -> bool:
    return not (
        a.right <= b.x + tol
        or b.right <= a.x + tol
        or a.bottom <= b.y + tol
        or b.bottom <= a.y + tol
    )


def horizontal_overflow(child: Rect, parent: Rect, *, tol: float = 1.0) -> bool:
    return child.x + tol < parent.x or child.right > parent.right + tol


def unbounded_stack_height(row_height: float, count: int, viewport_height: float) -> bool:
    """True when stacking ``count`` rows would exceed the viewport with no scrollport."""
    if count <= 0:
        return False
    return row_height * count > viewport_height


def archive_workspace_rects(
    viewport: tuple[int, int] = APPROVED_ARCHIVE_VIEWPORT,
    *,
    failure_rows: int = 0,
    row_height: float = 28.0,
    scroll_failures: bool = True,
) -> dict[str, Rect]:
    """Approved custom-archive geometry: settings | records, log below.

    When ``scroll_failures`` is True, the records table keeps a fixed body
    height. When False, failure rows stack and may overflow — that shape is
    the historical regression, not the product contract.
    """
    vw, vh = viewport
    settings = Rect(16, 72, 390, 520)
    records_body_h = min(420.0, row_height * max(failure_rows, 1)) if scroll_failures else row_height * max(failure_rows, 1)
    records = Rect(418, 72, vw - 434, 88 + records_body_h)
    # Idle/compact log is content-sized; active states expand up to ~160px.
    # Geometry helpers use the active upper bound so containment checks stay valid.
    log = Rect(16, 608, vw - 32, 160)
    page = Rect(0, 0, vw, vh)
    return {
        "page": page,
        "settings": settings,
        "records": records,
        "log": log,
    }
