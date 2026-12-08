from __future__ import annotations

import re

from .models import Condition

_CONDITION_MAP: dict[str, Condition] = {
    "near mint": Condition.NM,
    "nm": Condition.NM,
    "mint": Condition.NM,
    "m": Condition.NM,
    "mt": Condition.NM,
    "nn": Condition.NM,
    "excellent": Condition.EX,
    "ex": Condition.EX,
    "ex+": Condition.EX,
    "good": Condition.GD,
    "gd": Condition.GD,
    "lightly played": Condition.LP,
    "light played": Condition.LP,
    "lp": Condition.LP,
    "slightly played": Condition.LP,
    "sp": Condition.LP,
    "played": Condition.PL,
    "pl": Condition.PL,
    "moderately played": Condition.PL,
    "mp": Condition.PL,
    "heavily played": Condition.HP,
    "hp": Condition.HP,
    "poor": Condition.HP,
    "po": Condition.HP,
}

_PRICE_RE = re.compile(r"(\d[\d\s\u00a0\u202f.,]*?)(?:,-)?\s*(?:Kč|CZK)", re.IGNORECASE)
_DECIMAL_TAIL_RE = re.compile(r"[.,](\d{1,2})$")
_STOCK_RE = re.compile(r"(\d+)\s*ks", re.IGNORECASE)
_SUFFIX_RE = re.compile(r"\s*\(([^)]+)\)\s*$")


def _parse_decimal_number(raw: str) -> float | None:
    """Parse a number with thousands separators (space, NBSP, '.', ',') and an optional
    decimal part. A comma or dot followed by exactly 1-2 digits at the end of the number
    is the decimal separator; every other separator is a thousands separator."""
    cleaned = re.sub(r"[\s\u00a0\u202f]+", "", raw).strip(".,")
    if not cleaned:
        return None
    m = _DECIMAL_TAIL_RE.search(cleaned)
    if m:
        integer_part, fraction = cleaned[: m.start()], m.group(1)
    else:
        integer_part, fraction = cleaned, ""
    digits = re.sub(r"[^\d]", "", integer_part)
    if not digits:
        digits = "0" if fraction else ""
    if not digits:
        return None
    return float(f"{digits}.{fraction}") if fraction else float(digits)


def parse_price_czk(text: str | None) -> float | None:
    """Extract CZK (up to 2 decimals) from strings like '1 449 Kč', '12,50 Kč', '270,- Kč'."""
    if not text:
        return None
    m = _PRICE_RE.search(text)
    if not m:
        # Allow plain digits if no currency suffix (some shops)
        plain = re.search(r"\d[\d\s\u00a0\u202f.,]*", text)
        return _parse_decimal_number(plain.group(0)) if plain else None
    return _parse_decimal_number(m.group(1))


def is_stock_lower_bound(text: str | None) -> bool:
    """True for stock texts like 'Skladem (>4 ks)' where the number is only a lower bound."""
    if not text:
        return False
    folded = text.casefold()
    return ">" in folded or ">" in folded or "+" in folded or "více než" in folded


def parse_stock_qty(text: str) -> int:
    """Extract numeric stock count from strings like 'skladem 2 ks', 'Skladem (>4 ks)'."""
    if not text:
        return 0
    m = _STOCK_RE.search(text)
    return int(m.group(1)) if m else 0


def normalize_condition(text: str | None) -> Condition:
    if not text:
        return Condition.UNKNOWN
    key = text.strip().lower()
    return _CONDITION_MAP.get(key, Condition.UNKNOWN)


def strip_card_suffixes(name: str) -> tuple[str, bool, Condition]:
    """Pull '(foil)' / '(EX+)' style suffixes off a card name.

    Returns (clean_name, foil, condition). Suffixes may stack, e.g. 'Card (foil) (LP)'.
    """
    foil = False
    condition = Condition.UNKNOWN
    cleaned = name.strip()
    while True:
        m = _SUFFIX_RE.search(cleaned)
        if not m:
            break
        token = m.group(1).strip().lower()
        if token == "foil":
            foil = True
        else:
            cond = _CONDITION_MAP.get(token)
            if cond is not None:
                condition = cond
            else:
                # Unrecognized suffix — keep it on the name to preserve information.
                break
        cleaned = cleaned[: m.start()].rstrip()
    return cleaned, foil, condition


_LANGUAGE_MAP: dict[str, str] = {
    "english": "EN",
    "anglicky": "EN",
    "angličtina": "EN",
    "czech": "CS",
    "cz": "CS",
    "česky": "CS",
    "čeština": "CS",
    "german": "DE",
    "deutsch": "DE",
    "německy": "DE",
    "němčina": "DE",
    "ge": "DE",
    "french": "FR",
    "français": "FR",
    "francais": "FR",
    "francouzsky": "FR",
    "francouzština": "FR",
    "italian": "IT",
    "italiano": "IT",
    "italsky": "IT",
    "italština": "IT",
    "spanish": "ES",
    "español": "ES",
    "espanol": "ES",
    "španělsky": "ES",
    "španělština": "ES",
    "sp": "ES",
    "portuguese": "PT",
    "português": "PT",
    "portugalsky": "PT",
    "japanese": "JA",
    "japonsky": "JA",
    "japonština": "JA",
    "jp": "JA",
    "korean": "KO",
    "korejsky": "KO",
    "kr": "KO",
    "russian": "RU",
    "rusky": "RU",
    "ruština": "RU",
    "chinese": "ZH",
    "chinese simplified": "ZHS",
    "simplified chinese": "ZHS",
    "chinese traditional": "ZHT",
    "traditional chinese": "ZHT",
    "čínsky": "ZH",
    "cn": "ZH",
}
_LANGUAGE_CODE_RE = re.compile(r"^[A-Za-z]{2,3}$")


def normalize_language(value: str | None) -> str | None:
    """Map language words/codes to a 2-letter uppercase code (JA for Japanese, ZH/ZHS/ZHT for Chinese,
    JP and other legacy shop codes are folded in). Unknown strings are kept stripped."""
    if value is None:
        return None
    value = value.strip()
    if not value:
        return None
    mapped = _LANGUAGE_MAP.get(value.casefold())
    if mapped:
        return mapped
    if _LANGUAGE_CODE_RE.match(value):
        return value.upper()
    return value


def normalize_edition(value: str | None) -> str | None:
    """Collapse whitespace, drop whitespace before ':' ('Innistrad : Double Feature'),
    map ´ ’ ‘ ` to ' and write a trailing ' Extras' as ': Extras' (shops differ)."""
    if value is None:
        return None
    value = re.sub(r"[´’‘`]", "'", value)
    value = re.sub(r"\s+", " ", value).strip()
    value = re.sub(r"\s+:", ":", value)
    value = re.sub(r"(?<!:) Extras$", ": Extras", value)
    return value or None
