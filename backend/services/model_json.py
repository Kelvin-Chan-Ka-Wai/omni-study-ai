"""Decode a complete structured model reply without losing Markdown or TeX."""
import json
import re

from services.study_math import _dollar_close, prose_price


class ModelFormatError(ValueError):
    """The model returned a reply that cannot be used safely."""


_FENCE = re.compile(r"\A```(?:json)?[ \t]*\r?\n(.*)\r?\n```[ \t]*\Z", re.I | re.S)
_JSON_FENCE = re.compile(r"```json[ \t]*\r?\n(.*?)\r?\n```", re.I | re.S)
_TEX_CONTROL = re.compile(
    r"\\(?:begin|b(?:ar|inom|oldsymbol|eta|ig[g]?|mod)|frac|forall|nabla|n?eq|ne|not(?:in)?|nu|"
    r"rho|right(?:arrow)?|rangle|mathrm|rm|tau|theta|times|text(?:bf|rm|dollar)?|tfrac|to|top)\b"
)
_NEXT_KEY = re.compile(r'"(?:[^"\\]|\\.)+"\s*:')


def _repair_strings(text: str, *, valid_json: bool = False) -> str:
    out = []
    in_string = key = False
    math = ''
    stack = []
    i = 0
    while i < len(text):
        char = text[i]
        if not in_string:
            if not valid_json and char in '}]':
                j = len(out) - 1
                while j >= 0 and out[j] in ' \t\r\n':
                    j -= 1
                if j >= 0 and out[j] == ',':
                    del out[j]
            out.append(char)
            if char == '"':
                in_string = True
                key = bool(stack and stack[-1] == ['{', True])
                math = ''
            elif char in '{[':
                stack.append([char, char == '{'])
            elif char in ':,' and stack and stack[-1][0] == '{':
                stack[-1][1] = char == ','
            elif char in '}]' and stack:
                stack.pop()
        elif char == '\\':
            nxt = text[i + 1:i + 2]
            literal = text[i + 2:i + 3] if nxt == '\\' else nxt
            if literal in ('(', '[') and not math:
                math = ')' if literal == '(' else ']'
            elif literal in (')', ']') and math == literal:
                math = ''
            escape = bool(nxt) and (nxt in '"\\/bfnrt' or nxt == 'u' and bool(re.fullmatch('[0-9a-fA-F]{4}', text[i + 2:i + 6])))
            # A single \nabla is legal JSON but otherwise becomes a newline plus 'abla'.
            if (math and _TEX_CONTROL.match(text, i)) or (not valid_json and not escape):
                out.append('\\\\')
            else:
                length = 6 if escape and nxt == 'u' else 2
                out.append(text[i:i + length])
                i += length
                continue
        elif char == '"':
            tail = text[i + 1:].lstrip()
            closes = valid_json or not tail or tail[0] in '}]' or key and tail[0] == ':'
            if not closes and tail.startswith(','):
                rest = tail[1:].lstrip()
                closes = not rest or rest[0] in '}]' or bool(_NEXT_KEY.match(rest)) or (
                    bool(stack) and stack[-1][0] == '[' and rest[0] in '"{[0123456789-ntf]'
                )
            out.append(char if closes else '\\"')
            in_string = not closes
        elif char == '$' and not key:
            width = 2 if text[i:i + 2] == '$$' else 1
            marker = '$' * width
            if math == marker:
                math = ''
            elif not math and (width == 2 or not prose_price(text, i, _dollar_close(text, i + 1, '$'))):
                math = marker
            out.append(marker)
            i += width
            continue
        elif ord(char) < 32 and not valid_json:
            out.append(json.dumps(char)[1:-1])
        else:
            out.append(char)
        i += 1
    return ''.join(out)


def parse_model_json(raw: str) -> dict | list:
    if not isinstance(raw, str):
        raise ModelFormatError('The model returned an empty structured reply.')
    text = raw.strip().lstrip('\ufeff').strip()
    match = _FENCE.fullmatch(text)
    if match:
        text = match.group(1).strip()
    else:
        fences = _JSON_FENCE.findall(text)
        if len(fences) == 1:
            text = fences[0].strip()
    try:
        parsed = json.loads(text)
    except json.JSONDecodeError:
        try:
            parsed = json.loads(_repair_strings(text))
        except json.JSONDecodeError as error:
            raise ModelFormatError('The model returned malformed structured data.') from error
    else:
        if _TEX_CONTROL.search(text):
            try:
                parsed = json.loads(_repair_strings(text, valid_json=True))
            except json.JSONDecodeError:
                pass
    if not isinstance(parsed, (dict, list)):
        raise ModelFormatError('The model did not return a structured object or list.')
    return parsed
