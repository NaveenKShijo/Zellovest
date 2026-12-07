"""Helpers for deterministic purchase-order reference matching."""


def normalize_purchase_order_number(value: str | None) -> str:
    """Normalize a PO reference for matching across punctuation and spacing.

    Purchase-order identifiers are alphanumeric references. Formatting varies
    between invoice and PO documents, so matching ignores case, whitespace,
    and punctuation while preserving every letter and digit.
    """
    return "".join(
        character
        for character in (value or "").casefold()
        if character.isalnum()
    )
