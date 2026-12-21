import re
from typing import Any, Dict, List, Optional, Tuple


def _is_indian_toll_free(digits: str) -> bool:
    """Match Indian toll-free / shared-cost numbers: 1800/1860 + 6 or 7 digits (10 or 11 total)."""
    return bool(re.fullmatch(r"18[06]0\d{6,7}", digits))


def _is_indian_landline_10(digits: str) -> bool:
    """
    Match a 10-digit Indian STD + subscriber number (without trunk prefix '0').

    Covers:
      - STD codes starting with 2, 3, 4, 5 (e.g. 22 Mumbai, 33 Kolkata, 44 Chennai, 522 Lucknow,
        3473 Nadia, 353 Siliguri, 484 Kochi, 281 Rajkot, 4933 Malappuram, etc.)
      - North India STD codes starting with 11 (New Delhi) or 12 (NCR/UPW/Haryana: 120 Noida,
        124 Gurugram, 129 Faridabad, etc.) — unambiguous vs Bangladesh mobile (013-019).
    Note: 10-digit numbers starting with 6, 7, 8, 9 are handled as Indian mobiles/10-digit
    national numbers; 13-19 without +91/91 remain Bangladesh mobile numbers.
    """
    if len(digits) != 10 or not digits.isdigit():
        return False
    if digits[0] in "2345":
        return True
    if digits.startswith(("11", "12")):
        return True
    return False


def _is_indian_landline_10_with_cc(digits: str) -> bool:
    """
    Match any 10-digit Indian STD + subscriber number when an explicit +91 / 91
    Indian country code was provided (so 13x-19x Indian STD codes like 141 Jaipur,
    172 Chandigarh, 181 Jalandhar are also unambiguously recognized as Indian landlines).
    Excludes invalid '10...' and '0...' prefixes.
    """
    if len(digits) != 10 or not digits.isdigit():
        return False
    if digits[0] in "2345":
        return True
    if digits[0] == "1" and digits[1] != "0":
        return True
    return False


def _is_bangladesh_mobile_10(digits: str) -> bool:
    """
    Match a 10-digit Bangladesh national mobile number without leading 0.
    Active Bangladesh mobile prefixes are 13, 14, 15, 16, 17, 18, 19 (excluding Indian 1800/1860).
    """
    if len(digits) != 10 or not digits.isdigit():
        return False
    if _is_indian_toll_free(digits):
        return False
    return bool(re.fullmatch(r"1[3-9]\d{8}", digits))


def classify_phone_type(normalized: Optional[str]) -> str:
    """Return a concise classification label for a normalized phone number."""
    if not normalized:
        return ""
    s = str(normalized).strip()
    if s.startswith("+8801") and len(s) == 14:
        return "bangladesh_mobile"
    if _is_indian_toll_free(s):
        return "indian_toll_free"
    if len(s) == 11 and s.startswith("0") and _is_indian_landline_10_with_cc(s[1:]):
        return "indian_landline"
    if len(s) == 10 and s[0] in "6789" and s.isdigit():
        return "indian_mobile"
    return "other"


def normalize_phone_number(raw_value: Optional[str]) -> Tuple[Optional[str], Optional[str]]:
    """
    Validate and normalize an Indian mobile, Indian landline, Indian toll-free,
    or Bangladesh mobile phone number.

    Indian mobile numbers:
        - 10-digit mobile number starting with 6, 7, 8, or 9 (e.g. 9876543210, 8806856384).
        - Optional +91, 0091, 91, 910, or leading 0 prefix.
        - Normalized to canonical 10-digit string: '9876543210'.

    Indian landline numbers (STD code + subscriber number):
        - 10-digit STD + subscriber number without leading 0 (e.g. 3324809914, 2262946200,
          4424612898, 1147141414, 3473272296, 4842633358) — common when Excel strips leading 0.
        - 11-digit domestic format with trunk prefix 0 (e.g. 03324809914, 033-2480-9914,
          022-62946200, 011-47141414, 0484-2633358).
        - International format with +91, 0091, 91, or 910 prefix (e.g. +91 33 2480 9914,
          +91 141 234 5678, 913324809914).
        - Normalized to canonical 11-digit dialable domestic string with leading '0':
          '03324809914', '02262946200', '01147141414' (directly dialable on Indian mobile carriers).

    Indian toll-free / shared-cost numbers:
        - 1800 / 1860 followed by 6 or 7 digits (10 or 11 digits total).
        - Normalized to digits only: '18001234567'.

    Bangladesh mobile numbers:
        - 10-digit national number starting with 13-19 (e.g. 1712345678).
        - 11-digit local format starting with 013-019 (e.g. 01712345678).
        - 12/13/14-digit formats starting with 881, 8801, 88001, or international +880 / +88 / 00880.
        - Normalized to canonical E.164 string with '+': '+8801XXXXXXXXX'.

    Returns:
        (normalized_str, None) -> Valid entry.
        (None, None) -> Ignored entry (blank line, wrapper braces).
        (None, error_reason) -> Invalid entry with clear explanation.
    """
    if raw_value is None:
        return None, None

    raw = str(raw_value).strip()
    if not raw or raw in ("{", "}", "{,", "},"):
        return None, None

    # Strip optional surrounding curly braces, brackets, quotes, commas, and semicolons
    raw = raw.strip("{}[];,\"\'").strip()
    if not raw:
        return None, None

    # Handle Excel/CSV float formatting such as "3324809914.0" without harming dot-separated numbers like "033.2480.9914"
    if re.fullmatch(r"\+?\d+\.0+", raw):
        raw = raw.split(".", 1)[0]

    # Remove formatting spaces, hyphens, dots, parentheses, and slashes used as visual separators
    cleaned = re.sub(r"[\s\-\(\)\.]", "", raw)

    # Check for disallowed characters
    if re.search(r"[^\d+]", cleaned):
        return None, "Contains invalid characters (only digits, spaces, hyphens, parentheses, dots and + are permitted)"

    if "+" in cleaned[1:]:
        return None, "Invalid '+' placement in phone number"

    # Normalize international '00' dialing prefix for India (0091) and Bangladesh (00880 / 0088)
    if cleaned.startswith("0091") and len(cleaned) >= 14:
        cleaned = "+" + cleaned[2:]
    elif cleaned.startswith("00880") and len(cleaned) >= 14:
        cleaned = "+" + cleaned[2:]
    elif cleaned.startswith("0088") and len(cleaned) >= 13:
        cleaned = "+" + cleaned[2:]

    # ==========================================================
    # Format with leading '+' prefix
    # ==========================================================
    if cleaned.startswith("+"):
        # India: +91
        if cleaned.startswith("+91"):
            rest = cleaned[3:]
            if not rest.isdigit():
                return None, "Invalid format after +91 country code"
            # Optional domestic trunk '0' after +91 (e.g. +91 09876543210 or +91 03324809914)
            if rest.startswith("0") and len(rest) == 11 and rest[1] in "123456789":
                rest = rest[1:]
            # Indian toll-free with +91 (10 or 11 digits)
            if _is_indian_toll_free(rest):
                return rest, None
            if len(rest) < 10:
                return None, f"Indian phone number is too short ({len(rest)} digits after +91; expected 10-digit mobile or STD landline number)"
            if len(rest) > 10:
                return None, f"Indian phone number is too long ({len(rest)} digits after +91; expected 10-digit mobile or STD landline number)"
            if re.match(r"^[6-9]\d{9}$", rest):
                return rest, None
            if _is_indian_landline_10_with_cc(rest):
                return f"0{rest}", None
            return None, f"Invalid Indian phone number after +91 (got '{rest[:2]}...')"

        # Bangladesh: +880
        if cleaned.startswith("+880"):
            rest = cleaned[4:]
            if rest.startswith("0"):
                rest = rest[1:]
            if len(rest) == 10 and rest.startswith("1"):
                return f"+880{rest}", None
            if len(rest) < 10:
                return None, f"Bangladesh phone number is too short ({len(rest)} digits after +880; expected 10 digits starting with 1, e.g. +8801XXXXXXXXX)"
            if len(rest) > 10:
                return None, f"Bangladesh phone number is too long ({len(rest)} digits after +880; expected 10 digits starting with 1, e.g. +8801XXXXXXXXX)"
            return None, f"Invalid Bangladesh mobile number (must start with 1 after country code; got '{rest[0] if rest else 'empty'}')"

        # Bangladesh: +88
        if cleaned.startswith("+88"):
            rest = cleaned[3:]
            if rest.startswith("0"):
                rest = rest[1:]
            if len(rest) == 10 and rest.startswith("1"):
                return f"+880{rest}", None
            if len(rest) < 10:
                return None, f"Bangladesh phone number is too short ({len(rest)} digits after +88; expected 10 digits starting with 1, e.g. +8801XXXXXXXXX)"
            if len(rest) > 10:
                return None, f"Bangladesh phone number is too long ({len(rest)} digits after +88; expected 10 digits starting with 1, e.g. +8801XXXXXXXXX)"
            return None, f"Invalid Bangladesh mobile number (must start with 1 after country code; got '{rest[0] if rest else 'empty'}')"

        return None, "Unsupported country code (only Indian +91 and Bangladesh +880 / +88 numbers are accepted)"

    # ==========================================================
    # Format without '+' prefix (digits only)
    # ==========================================================
    digits = cleaned
    n_digits = len(digits)

    # 1. Too short (< 10 digits)
    if n_digits < 10:
        if digits.startswith("880"):
            rest_len = n_digits - 3
            return None, f"Bangladesh phone number is too short ({rest_len} digits after 880; expected 10 digits starting with 1, e.g. 8801XXXXXXXXX)"
        if digits.startswith("88"):
            rest_len = n_digits - 2
            return None, f"Bangladesh phone number is too short ({rest_len} digits after 88; expected 10 digits starting with 1, e.g. 881XXXXXXXXX)"
        if digits.startswith("91"):
            rest_len = n_digits - 2
            return None, f"Indian phone number is too short ({rest_len} digits after 91; expected 10-digit mobile or STD landline number)"
        return None, f"Phone number is too short ({n_digits} digits; expected 10-digit Indian mobile/landline or Bangladesh mobile number)"

    # 2. Exactly 10 digits
    if n_digits == 10:
        # Indian mobile: 10 digits starting with 6, 7, 8, or 9 (e.g. 9876543210, 8806856384)
        if re.match(r"^[6-9]\d{9}$", digits):
            return digits, None
        # Indian toll-free: 1800XXXXXX / 1860XXXXXX
        if _is_indian_toll_free(digits):
            return digits, None
        # Indian landline without leading 0 (e.g. 3324809914 Kolkata, 2262946200 Mumbai,
        # 4424612898 Chennai, 1147141414 Delhi, 1204567890 Noida) -> normalize to dialable 0XXXXXXXXXX
        if _is_indian_landline_10(digits):
            return f"0{digits}", None
        # Bangladesh mobile without leading 0 (13-19, e.g. 1712345678)
        if _is_bangladesh_mobile_10(digits):
            return f"+880{digits}", None
        # Invalid 10-digit number (starts with '0' -> missing digit, or '10...')
        if digits.startswith("0"):
            return None, (
                "Invalid 10-digit number starting with '0' (numbers with a leading 0 must have 11 digits, "
                "e.g. 09876543210, 03324809914, or 01712345678)"
            )
        return None, (
            f"Invalid 10-digit phone number (expected Indian mobile [6-9], Indian STD landline [11/12/2-5], "
            f"or Bangladesh mobile [13-19]; got '{digits[:2]}...')"
        )

    # 3. Exactly 11 digits
    if n_digits == 11:
        # Indian toll-free: 1800XXXXXXX / 1860XXXXXXX
        if _is_indian_toll_free(digits):
            return digits, None
        if digits.startswith("0"):
            rest = digits[1:]
            # India mobile with domestic trunk prefix 0: 0[6-9]...
            if re.match(r"^[6-9]\d{9}$", rest):
                return rest, None
            # Indian toll-free with leading 0: 01800XXXXXX / 01860XXXXXX
            if _is_indian_toll_free(rest):
                return rest, None
            # Indian landline with domestic trunk prefix 0: 033..., 022..., 044..., 0522..., 011..., 012...
            if _is_indian_landline_10(rest):
                return f"0{rest}", None
            # Bangladesh local format: 01[3-9]XXXXXXXX
            if _is_bangladesh_mobile_10(rest):
                return f"+880{rest}", None
            return None, (
                f"Invalid 11-digit number with leading 0 (expected Indian mobile 0[6-9]..., "
                f"Indian STD landline 0[11/12/2-5]..., or Bangladesh mobile 01[3-9]...; got '0{rest[:2]}...')"
            )
        # 11 digits starting with 880 (e.g. 88012345678 -> only 8 digits after 880)
        if digits.startswith("880"):
            return None, "Bangladesh phone number is too short (8 digits after 880; expected 10 digits starting with 1, e.g. 8801XXXXXXXXX)"
        if digits.startswith("88"):
            return None, "Bangladesh phone number is too short (9 digits after 88; expected 10 digits starting with 1, e.g. 881XXXXXXXXX)"
        if digits.startswith("91"):
            return None, "Indian phone number is too short (9 digits after 91; expected 10-digit mobile or STD landline number)"
        return None, f"Invalid 11-digit number (expected 11 digits starting with 0 for Indian/Bangladesh number or 1800/1860 toll-free; got '{digits}')"

    # 4. Exactly 12 digits
    if n_digits == 12:
        # Indian toll-free with leading 0: 01800XXXXXXX / 01860XXXXXXX
        if digits.startswith("0") and _is_indian_toll_free(digits[1:]):
            return digits[1:], None
        if digits.startswith("91"):
            rest = digits[2:]
            if re.match(r"^[6-9]\d{9}$", rest):
                return rest, None
            if _is_indian_toll_free(rest):
                return rest, None
            if _is_indian_landline_10_with_cc(rest):
                return f"0{rest}", None
            return None, f"Invalid 12-digit Indian number after 91 (got '{rest[:2]}...')"
        if digits.startswith("88"):
            rest = digits[2:]
            if rest.startswith("1"):
                return f"+880{rest}", None
            if rest.startswith("0"):
                return None, "Bangladesh phone number is too short (9 digits after 880; expected 10 digits starting with 1, e.g. 8801XXXXXXXXX)"
            return None, f"Invalid 12-digit Bangladesh number (digits after 88 must start with 1; got '{rest[0]}')"
        if digits.startswith("880"):
            return None, "Bangladesh phone number is too short (9 digits after 880; expected 10 digits starting with 1, e.g. 8801XXXXXXXXX)"
        return None, f"Phone number is too long ({n_digits} digits; expected 10-digit Indian mobile/landline or Bangladesh mobile number)"

    # 5. Exactly 13 digits
    if n_digits == 13:
        if digits.startswith("880"):
            rest = digits[3:]
            if rest.startswith("1"):
                return f"+880{rest}", None
            if rest.startswith("0"):
                return None, "Bangladesh phone number is too short (9 digits after 8800; expected 10 digits starting with 1, e.g. 8801XXXXXXXXX)"
            return None, f"Invalid Bangladesh mobile number (digits after 880 must start with 1; got '{rest[0]}')"
        if digits.startswith("910"):
            rest = digits[3:]
            if re.match(r"^[6-9]\d{9}$", rest):
                return rest, None
            if _is_indian_landline_10_with_cc(rest):
                return f"0{rest}", None
        if digits.startswith("91") and _is_indian_toll_free(digits[2:]):
            return digits[2:], None
        return None, f"Phone number is too long ({n_digits} digits; expected 10-digit Indian mobile/landline or Bangladesh mobile number)"

    # 6. Exactly 14 digits
    if n_digits == 14:
        if digits.startswith("8800"):
            rest = digits[4:]
            if rest.startswith("1"):
                return f"+880{rest}", None
            return None, f"Invalid Bangladesh mobile number (expected 88001XXXXXXXXX; got '{digits[:5]}...')"
        if digits.startswith("880") and digits[3:].startswith("01"):
            rest = digits[4:]
            if rest.startswith("1"):
                return f"+880{rest}", None
        return None, f"Phone number is too long ({n_digits} digits; expected 10-digit Indian mobile/landline or Bangladesh mobile number)"

    # 7. Too long (> 14 digits)
    return None, f"Phone number is too long ({n_digits} digits; expected 10-digit Indian mobile/landline or Bangladesh mobile number)"


# Aliases for shared access and backward compatibility
normalize_pasted_phone_number = normalize_phone_number
normalize_indian_mobile = normalize_phone_number


def parse_pasted_phone_numbers(text: str) -> Dict[str, Any]:
    """
    Parse a multiline block of pasted phone numbers (supporting India mobile/landline/toll-free and Bangladesh mobile).

    Returns:
        {
            "valid_numbers": [str, ...],
            "invalid_entries": [{"entry": str, "original": str, "reason": str}, ...],
            "ignored_count": int,
            "total_submitted": int,
        }
    """
    if not text:
        return {
            "valid_numbers": [],
            "invalid_entries": [],
            "ignored_count": 0,
            "total_submitted": 0,
        }

    valid_numbers: List[str] = []
    invalid_entries: List[Dict[str, str]] = []
    ignored_count = 0

    for line in text.splitlines():
        orig = line.strip()
        normalized, reason = normalize_phone_number(line)
        if normalized is not None:
            valid_numbers.append(normalized)
        elif reason is not None:
            invalid_entries.append({"entry": orig, "original": orig, "reason": reason})
        else:
            ignored_count += 1

    return {
        "valid_numbers": valid_numbers,
        "invalid_entries": invalid_entries,
        "ignored_count": ignored_count,
        "total_submitted": len(valid_numbers) + len(invalid_entries),
    }


def get_phone_lookup_variants(phone: str) -> List[str]:
    """
    Return all equivalent representations of a phone number (both with and without '+',
    country codes, trunk prefixes) for duplicate lookup in database / memory maps.
    """
    if not phone:
        return []

    raw = str(phone).strip()
    norm, _ = normalize_phone_number(raw)
    cleaned = re.sub(r"[^\d+]", "", raw)
    digits = re.sub(r"\D", "", raw)

    variants = set()
    if raw:
        variants.add(raw)
    if cleaned:
        variants.add(cleaned)
    if digits:
        variants.add(digits)
    if norm:
        variants.add(norm)
        norm_digits = re.sub(r"\D", "", norm)
        if norm_digits:
            variants.add(norm_digits)

    # Bangladesh variants
    is_bd = (
        (norm and norm.startswith("+8801"))
        or (digits.startswith("8801") and len(digits) == 13)
        or (digits.startswith("88001") and len(digits) == 14)
        or (digits.startswith("881") and len(digits) == 12)
        or (len(digits) == 11 and digits.startswith("0") and _is_bangladesh_mobile_10(digits[1:]))
        or (len(digits) == 10 and _is_bangladesh_mobile_10(digits) and not raw.startswith("+91") and not raw.startswith("91"))
    )

    if is_bd:
        nat10 = None
        if norm and norm.startswith("+880"):
            nat10 = norm[4:]
        elif digits.startswith("88001") and len(digits) == 14:
            nat10 = digits[4:]
        elif digits.startswith("8801") and len(digits) == 13:
            nat10 = digits[3:]
        elif digits.startswith("881") and len(digits) == 12:
            nat10 = digits[2:]
        elif digits.startswith("01") and len(digits) == 11:
            nat10 = digits[1:]
        elif digits.startswith("1") and len(digits) == 10:
            nat10 = digits

        if nat10 and len(nat10) == 10 and nat10.startswith("1"):
            variants.add(f"+880{nat10}")
            variants.add(f"880{nat10}")
            variants.add(f"+88{nat10}")
            variants.add(f"88{nat10}")
            variants.add(f"0{nat10}")
            variants.add(nat10)
            variants.add(f"+8800{nat10}")
            variants.add(f"8800{nat10}")

    # Indian toll-free variants (1800 / 1860)
    if norm and _is_indian_toll_free(norm):
        variants.add(norm)
        variants.add(f"0{norm}")
        variants.add(f"+91{norm}")
        variants.add(f"91{norm}")

    # India mobile & Indian landline (STD + subscriber) 10-digit national variants
    in_nat10 = None
    if norm and len(norm) == 10 and norm[0] in "6789" and norm.isdigit():
        in_nat10 = norm
    elif norm and len(norm) == 11 and norm.startswith("0") and _is_indian_landline_10_with_cc(norm[1:]):
        in_nat10 = norm[1:]
    elif not is_bd:
        if len(digits) == 10 and (digits[0] in "6789" or _is_indian_landline_10(digits)):
            in_nat10 = digits
        elif len(digits) == 11 and digits.startswith("0") and (digits[1] in "6789" or _is_indian_landline_10(digits[1:])):
            in_nat10 = digits[1:]
        elif len(digits) == 12 and digits.startswith("91") and (digits[2] in "6789" or _is_indian_landline_10_with_cc(digits[2:])):
            in_nat10 = digits[2:]
        elif len(digits) == 13 and digits.startswith("910") and (digits[3] in "6789" or _is_indian_landline_10_with_cc(digits[3:])):
            in_nat10 = digits[3:]

    if in_nat10 and len(in_nat10) == 10:
        variants.add(in_nat10)
        variants.add(f"0{in_nat10}")
        variants.add(f"+91{in_nat10}")
        variants.add(f"91{in_nat10}")
        variants.add(f"910{in_nat10}")
        variants.add(f"+910{in_nat10}")
        variants.add(f"0091{in_nat10}")

    return sorted(list(variants))
