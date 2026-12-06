"""Workload limits for a local notebook capture."""
MAX_NOTE_FILE_BYTES = 12 * 1024**2
MAX_INFLATED_BYTES = 24 * 1024**2
MAX_CAPTURE_BYTES = 160 * 1024**2
MAX_JSON_MARKERS = 2_000_000
MAX_CAPTURE_JSON_MARKERS = 6_000_000
MAX_PAGES = 256
MAX_SIDECARS = 1536
MAX_ASSETS = 1024
MAX_DEVICES_PER_PAGE = 12
MAX_STROKES_PER_PAGE = 12_000
MAX_POINTS_PER_PAGE = 300_000
MAX_PIXELS_PER_PAGE = 6_000_000


class BudgetExceeded(ValueError):
    """A document exceeds the supported workload."""


def limit(amount, maximum, label):
    if amount > maximum:
        raise BudgetExceeded(f"{label} exceeds the limit of {maximum:,}")


class CaptureBudget:
    def __init__(self):
        self.remaining = MAX_CAPTURE_BYTES
        self.markers = 0

    def charge(self, amount):
        self.remaining -= amount
        if self.remaining < 0:
            raise BudgetExceeded(f"Notebook capture exceeds {MAX_CAPTURE_BYTES:,} bytes")

    def charge_json(self, payload):
        markers = sum(payload.count(char) for char in (b",", b":", b"[", b"{"))
        limit(markers, MAX_JSON_MARKERS, "JSON structural markers per FineNotes payload")
        self.markers += markers
        limit(self.markers, MAX_CAPTURE_JSON_MARKERS, "JSON structural markers per notebook")
