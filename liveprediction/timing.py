INTERVAL_MINUTES = 10
HORIZON_MINUTES = 10
INTERVAL_MS = INTERVAL_MINUTES * 60_000
HORIZON_MS = HORIZON_MINUTES * 60_000
RESEARCH_LEAD_MS = 3 * 60_000
DEADLINE_MARGIN_MS = 5_000


def next_window_start(timestamp_ms):
    """Choose a boundary with the full research lead still available."""
    return ((timestamp_ms + RESEARCH_LEAD_MS + INTERVAL_MS - 1) // INTERVAL_MS) * INTERVAL_MS
