"""Compile dictionary text and field queries once per request."""
import shlex


_TEXT_FIELDS = {'name', 'id', 'description', 'addon'}
_EXACT_FIELDS = {'flag', 'type', 'category', 'tm'}


def _matches(row, field, value):
    if field == 'flag':
        return any(str(flag['id']).casefold() == value for flag in row.get('flags', []))
    if field == 'tm':
        if value not in {'true', 'yes', '1', 'false', 'no', '0'} or 'tm' not in row:
            return False
        return bool(row['tm']) == (value in {'true', 'yes', '1'})
    if field == 'addon':
        return any(value in name.casefold() for name in row.get('addons', []))
    if field in {'type', 'category'}:
        return str(row.get(field, '')).casefold() == value
    return value in str(row.get(field or 'search', '')).casefold()


def compile_query(query):
    """AND terms; quotes make phrases, '-' excludes a term or field."""
    try:
        words = shlex.split(query)
    except ValueError:
        words = query.split()
    terms = []
    for word in words:
        exclude = word.startswith('-') and len(word) > 1
        word = word[1:] if exclude else word
        field, separator, value = word.partition(':')
        field = field.casefold()
        if not separator or field not in _TEXT_FIELDS | _EXACT_FIELDS:
            field, value = '', word
        terms.append((field, value.casefold(), exclude))
    return lambda row: all(bool(value) and _matches(row, field, value) != exclude
                           for field, value, exclude in terms)
