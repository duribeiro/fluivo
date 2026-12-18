"""Matching vocabulary shared by reply-option validation and execution."""


def normalize_reply_alias(text: str) -> str:
    """Match a typed alias, ignoring edge whitespace, quotes and letter case."""
    return text.strip().strip("“”‘’\"'").strip().casefold()
