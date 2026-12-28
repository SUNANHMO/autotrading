"""Keep live and mock trading records independent; never guess legacy ownership."""
from pathlib import Path
from a_config import IS_MOCK

BASE = Path(__file__).resolve().parent
MODE = 'mock' if IS_MOCK else 'real'
FILES = ('state.json', 'etf_state.json', 'etf_fill_notice.sqlite3')


def scoped_path(name, mode=None, base=None):
    mode = MODE if mode is None else mode
    if mode not in ('mock', 'real') or name not in FILES:
        raise ValueError('invalid state namespace')
    p = Path(name)
    return (BASE if base is None else Path(base)) / f'{p.stem}.{mode}{p.suffix}'


def require_migration(base=None, mode=None):
    base = BASE if base is None else Path(base)
    mode = MODE if mode is None else mode
    missing = [n for n in FILES[:2] if (base/n).exists() and not scoped_path(n, mode, base).exists()]
    if missing:
        raise SystemExit(f'[상태 이관 필요] {mode}: {", ".join(missing)}; '
                         '기존 파일은 자동 복사하지 않습니다. migrate_trade_state.py --help 확인')
