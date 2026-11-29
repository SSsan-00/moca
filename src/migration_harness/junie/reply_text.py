import re

from ..json_input import parse_unique_json


class DuplicateJsonKey(ValueError):
    pass


def load_unique_json(text: str):
    return parse_unique_json(text, duplicate_error=DuplicateJsonKey, duplicate_message="duplicate JSON key")


def unwrap_json_fence(text: str) -> str:
    fence = re.fullmatch(r"```(?:json)?(?:\r\n?|\n)(.*?)(?:\r\n?|\n)```", text.strip(), re.DOTALL)
    return fence[1] if fence else text
