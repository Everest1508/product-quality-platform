def only_web_api(endpoints, **kwargs):
    """The schema documents /api/web/v1/ only; the SDK, Serop and CardSnap APIs have their own docs."""
    return [e for e in endpoints if e[0].startswith("/api/web/v1/")]
