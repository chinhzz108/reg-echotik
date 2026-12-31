"""Lossless identifier conversion: never accept an already-rounded float."""


def exact_id(value, field='identifier'):
    if value is None:
        return ''
    if isinstance(value, bool) or not isinstance(value, (str, int)):
        raise ValueError(f'{field} must arrive as text or an integer; floating-point identifiers are not accepted.')
    return str(value)
