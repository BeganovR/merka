def normalize_gtin(value):
    if value is None or value == "":
        return ""
    digits = str(value)
    if len(digits) not in (8, 12, 13, 14) or not digits.isascii() or not digits.isdigit():
        return None
    check = sum(int(n) * (3 if i % 2 == 0 else 1) for i, n in enumerate(reversed(digits[:-1])))
    return digits.zfill(14) if (-check) % 10 == int(digits[-1]) else None
