import re


def parse_decimal(text: str):
    """'182,5' or '182.5' -> 182.5. Returns None if not parseable."""
    if text is None:
        return None
    text = text.strip().replace(",", ".")
    try:
        return float(text)
    except ValueError:
        return None


def classify_shortname(shortname: str):
    """
    Classifies a market selection's shortname label.
    Returns:
      ("handicap", signed_value, abs_line)   e.g. ("handicap", -1.5, 1.5)
      ("totals", "over"|"under", line)       e.g. ("totals", "over", 182.5)
      None if it doesn't match either pattern (or is blank -> winner market)
    """
    if not shortname:
        return None

    s = shortname.strip().replace(",", ".")

    over_under = re.match(r"^([OU])\s*([\d.]+)$", s, re.IGNORECASE)
    if over_under:
        side = "over" if over_under.group(1).upper() == "O" else "under"
        return ("totals", side, float(over_under.group(2)))

    handicap = re.match(r"^([+-]?[\d.]+)$", s)
    if handicap:
        value = float(handicap.group(1))
        return ("handicap", value, abs(value))

    return None