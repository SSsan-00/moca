import json


def parse_unique_json(
    text: str | bytes, *, duplicate_error=ValueError, duplicate_message="Duplicate JSON key", parse_constant=None,
):
    def unique_object(pairs):
        result = dict(pairs)
        if len(result) != len(pairs):
            raise duplicate_error(duplicate_message)
        return result

    return json.loads(text, object_pairs_hook=unique_object, parse_constant=parse_constant)
