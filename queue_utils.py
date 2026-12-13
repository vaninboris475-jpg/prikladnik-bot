import re

def to_int_or_none(v):
    if v is None: return None
    try: return int(v)
    except (ValueError, TypeError): return None

def to_str(v):
    if v is None: return None
    return str(v)

def human_delta(seconds):
    if seconds < 0: return "просрочено"
    days = int(seconds // 86400); hours = int((seconds % 86400) // 3600); mins = int((seconds % 3600) // 60)
    if days > 0: return f"через {days}д {hours}ч"
    if hours > 0: return f"через {hours}ч {mins}м"
    return f"через {mins}м"

def parse_positions_list(text):
    if not text: return None
    result = {}
    raw = text.strip()
    line_pattern = re.compile(r'^(\d+)\s*[\.\)]\s*(.+)$')
    line_matched = 0
    for line in raw.split('\n'):
        line = line.strip()
        if not line: continue
        m = line_pattern.match(line)
        if m:
            try: num = int(m.group(1))
            except ValueError: continue
            name = ' '.join(m.group(2).strip().split())
            if num >= 1 and name:
                result[str(num)] = name
                line_matched += 1
    if line_matched == 0:
        pattern = r'(\d+)\s*[\.\)]\s*(.+?)(?=\s*\d+\s*[\.\)]|\Z)'
        for m in re.finditer(pattern, raw, re.DOTALL):
            try: num = int(m.group(1))
            except ValueError: continue
            name = ' '.join(m.group(2).strip().split()).rstrip(' ,;')
            if num >= 1 and name:
                result[str(num)] = name
    return result if result else None

def get_days_phrase(n):
    n = abs(int(n))
    if n % 10 == 1 and n % 100 != 11: return f"остался {n} день"
    elif 2 <= n % 10 <= 4 and (n % 100 < 10 or n % 100 >= 20): return f"осталось {n} дня"
    return f"осталось {n} дней"
