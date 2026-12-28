"""Explicit offline migration. Stop scheduler before running. No API calls."""
import argparse
import json
import os
import tempfile
import sqlite3
from datetime import datetime
from pathlib import Path
from trade_state_paths import BASE, FILES, scoped_path


def migrate(mode, *, fresh=False, order_no=None, base=BASE):
    from e_state import default_state as lead_default
    from etf_state import default_state as etf_default
    base = Path(base).resolve()
    destinations = [scoped_path(n, mode, base) for n in FILES]
    if any(p.exists() for p in destinations):
        raise ValueError('대상 상태 파일이 이미 존재합니다. 덮어쓰지 않습니다.')
    def read(name, default):
        p = base / name
        return json.loads(p.read_text(encoding='utf-8')) if p.exists() else default()
    lead, etf = lead_default(), etf_default()
    with tempfile.TemporaryDirectory(prefix=".trade-migration-", dir=base) as tmp:
        staged = [Path(tmp) / p.name for p in destinations]
        if not fresh:
            legacy_lead = read(FILES[0], lead_default)
            if legacy_lead.get('holding') or any(legacy_lead.get(k) for k in ('buy_order_no','take_profit_order_no','sell_order_no')):
                raise ValueError('기존 주도주 보유/주문 기록 존재: 계좌 대조 후 수동 이관 필요')
            etf = read(FILES[1], etf_default)
            if not order_no or etf.get('date') != datetime.now().strftime('%Y%m%d') or not etf.get('entry_attempted'):
                raise ValueError('당일 ETF 진입 기록과 확인된 주문번호가 필요합니다.')
            if etf.get('closing_started') or etf.get('closing_order_no') or etf.get('cancel_requested'):
                raise ValueError('청산/취소 진행 중: 수동 이관 필요')
            if str(etf.get('active_buy_order_no') or '').lstrip('0') not in ('', str(order_no).lstrip('0')):
                raise ValueError('ETF 주문번호 불일치')
            # A completed buy clears active_buy_order_no. Verify it in the durable journal instead.
            src = base / FILES[2]
            if not src.exists():
                raise ValueError('ETF 체결 기록 없음: 기존 상태와 계좌를 수동 확인해야 합니다.')
            with sqlite3.connect(f'{src.as_uri()}?mode=ro', uri=True) as db:
                row = db.execute('SELECT day,code,no FROM tracked WHERE day=? AND no=?',
                                 (etf['date'], str(order_no).lstrip('0'))).fetchall()
                if len(row) != 1 or row[0][1] != {'KODEX200':'069500','INVERSE':'114800'}.get(etf.get('gap_target')):
                    raise ValueError('당일 ETF 체결 저널과 전략 방향이 일치하지 않습니다.')
                with sqlite3.connect(staged[2]) as dst:
                    db.backup(dst)
                    for table in ('tracked','fills'):
                        dst.execute(f'DELETE FROM {table} WHERE NOT (day=? AND code=? AND no=?)', row[0])
                    dst.commit()
        # Leave original files unchanged; new lead is clean only after confirming inactive.
        for path, state in zip(staged[:2], (lead, etf)):
            with path.open('x', encoding='utf-8') as out:
                json.dump(state,out,ensure_ascii=False,indent=4)
        created = []
        try:
            for source, destination in zip(staged, destinations):
                if source.exists():
                    os.link(source, destination)  # exclusive; never overwrite existing state
                    created.append(destination)
        except BaseException:
            for p in created:
                p.unlink(missing_ok=True)
            raise
    print(f'[상태 이관 완료] {mode}; 기존 파일 유지')


if __name__ == '__main__':
    parser=argparse.ArgumentParser(description='스케줄러 종료 후 실행. 기존 상태를 덮어쓰지 않습니다.')
    parser.add_argument('--mode', required=True, choices=('mock','real'))
    group=parser.add_mutually_exclusive_group(required=True)
    group.add_argument('--etf-order', help='현재 계좌에서 확인한 당일 ETF 매수 주문번호')
    group.add_argument('--fresh', action='store_true', help='해당 계좌에 보유/미체결이 없음을 직접 확인한 경우에만')
    args=parser.parse_args()
    try:
        migrate(args.mode, fresh=args.fresh, order_no=args.etf_order)
    except (ValueError,OSError,sqlite3.Error) as exc:
        raise SystemExit(f'[상태 이관 중단] {exc}')
