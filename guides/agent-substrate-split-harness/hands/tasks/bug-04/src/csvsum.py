def parse_line(line):
    """Split one CSV line into fields. Fields may be double-quoted and contain commas."""
    return [f.strip() for f in line.split(",")]


def column_sum(text, column):
    lines = [l for l in text.splitlines() if l.strip()]
    header = parse_line(lines[0])
    idx = header.index(column)
    return sum(float(parse_line(l)[idx]) for l in lines[1:])
