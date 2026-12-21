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
        target = 'INVERSE' if gap >= 2 else 'KODEX200' if gap <= -2 else None
        return {'opening': str(opening), 'previous': str(previous),
                'gap_pct': str(gap), 'override': target}
    except (KeyError, ValueError, TypeError, InvalidOperation, ArithmeticError):
        return None


def regime_gap(gap, slope):
    """None means wait for valid MA60 data; flat uses FIRST."""
    pct = Decimal(gap['gap_pct'])
    result = dict(gap, override=None, ma60_slope=None)
    if abs(pct) < 2:
        return result
    if slope is None or slope.get('slope') not in ('UP', 'DOWN', 'FLAT'):
        return None
    # REST and websocket may use different index scales.
    previous = Decimal(gap['previous'])
    close = Decimal(slope['last_close'])
    if previous not in (close, close / 100):
        return None
    direction = slope['slope']
    result.update(ma60_slope=direction, ma60=slope['ma60'],
                  previous_ma60=slope['previous_ma60'], ma60_last_date=slope['last_date'])
    if direction != 'FLAT':
        up = (pct > 0) == (direction == 'UP')
        result['override'] = 'KODEX200' if up else 'INVERSE'
    return result
