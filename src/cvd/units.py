"""Common media display units."""


def volume(value: int | float) -> str:
    for label in ("B", "KB", "MB", "GB", "TB"):
        if round(value, 0 if label == "B" else 1) < 1000 or label == "TB":
            return f"{value:.0f} B" if label == "B" else f"{value:.1f} {label}"
        value /= 1000
    raise ValueError


def elapsed(seconds: float) -> str:
    minutes, sec = divmod(int(seconds), 60)
    if minutes >= 60:
        return f"{minutes // 60:02}:{minutes % 60:02}:{sec:02}"
    return f"{minutes:02}:{sec:02}"
