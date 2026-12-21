"""KOSPI200 opening gap, using 0J index fields (same price scale)."""
from decimal import Decimal, InvalidOperation


def opening_gap(values):
    try:
        def number(fid):
            v = Decimal(str(values[fid]).strip().replace(',', ''))
            if not v.is_finite():
                raise ValueError('nonfinite')
            return v
        current, opening = abs(number('10')), abs(number('16'))
        diff = abs(number('11'))
        sign = str(values.get('25', '')).strip()
        if sign in ('4', '5'):
            diff = -diff
        elif sign == '3':
            if diff != 0:
                return None
        elif sign not in ('1', '2'):
            return None
        previous = current - diff
        if min(current, opening, previous) <= 0:
            return None
        gap = (opening - previous) * 100 / previous
        return {'opening': str(opening), 'previous': str(previous),
                'gap_pct': str(gap)}
    except (KeyError, ValueError, TypeError, InvalidOperation, ArithmeticError):
        return None


def atr_gap(gap, record):
    if not record:
        return None
    previous = Decimal(gap['previous'])
    close = Decimal(record['last_close'])
    if previous == close:
        scale = Decimal(1)
    elif previous == close / 100:
        scale = Decimal(100)
    else:
        return None
    atr = Decimal(record['atr']) / scale
    if atr <= 0:
        return None
    ratio = (Decimal(gap['opening']) - previous) / atr
    magnitude = abs(ratio)
    reverse = Decimal('0.32') <= magnitude < Decimal('0.68')
    target = 'NONE' if ratio == 0 else ('KODEX200' if (ratio > 0) != reverse else 'INVERSE')
    return dict(gap, ratio=str(ratio), override=target, atr=str(atr))


def entry_notice(state, target, price, now):
    ratio = Decimal(state['gap_decision']['ratio'])
    return f"{now:%H:%M:%S} / {ratio:+.2f} / {'U' if target == 'KODEX200' else 'D'}_{price:,}"
