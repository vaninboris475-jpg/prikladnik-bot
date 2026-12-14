import re


def to_int_or_none(v):
    if v is None:
        return None
    try:
        return int(v)
    except (ValueError, TypeError):
        return None


def to_str(v):
    if v is None:
        return None
    return str(v)


def human_delta(seconds):
    if seconds < 0:
        return "просрочено"
    days = int(seconds // 86400)
    hours = int((seconds % 86400) // 3600)
    mins = int((seconds % 3600) // 60)
    if days > 0:
        return f"через {days}д {hours}ч"
    if hours > 0:
        return f"через {hours}ч {mins}м"
    return f"через {mins}м"


def parse_positions_list(text):
    if not text:
        return None

    positions = {}
    markers = list(re.finditer(r"(?:^|\s)([0-9]+)\s*[.)]\s*", text))
    for index, marker in enumerate(markers):
        end = markers[index + 1].start() if index + 1 < len(markers) else len(text)
        name = text[marker.end() : end].partition("\n")[0].strip(" ,;")
        name = " ".join(name.split())
        position = int(marker.group(1))
        if position > 0 and name:
            positions[str(position)] = name
    return positions or None


def get_days_phrase(n):
    n = abs(int(n))
    if n % 10 == 1 and n % 100 != 11:
        return f"остался {n} день"
    elif 2 <= n % 10 <= 4 and (n % 100 < 10 or n % 100 >= 20):
        return f"осталось {n} дня"
    return f"осталось {n} дней"
