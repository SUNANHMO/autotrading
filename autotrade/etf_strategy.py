"""삼성전자 당일 최초 비영 순매수 방향만 결정한다."""
from etf_state import load_state, save_state


def first_direction(net):
    return "KODEX200" if net > 0 else "INVERSE" if net < 0 else "NONE"


def replay_first_history(rows, *, trading_date, cutoff_time):
    from c2_program import parse_amount
    selected = sorted((r for r in rows if str(r.get("tm", "")) <= cutoff_time),
                      key=lambda r: str(r["tm"]))
    if not selected:
        raise ValueError("재생할 당일 프로그램 수급 기록 없음")
    position = "NONE"
    for row in selected:
        net = parse_amount(str(row["prm_netprps_amt"]))
        if net != parse_amount(str(row["prm_buy_amt"])) - parse_amount(str(row["prm_sell_amt"])):
            raise ValueError(f"{row['tm']} 순매수 금액 불일치")
        if position == "NONE":
            position = first_direction(net)
    state = load_state()
    state.update(date=trading_date, first_position=position,
                 last_flow_time=str(selected[-1]["tm"]), current_net_amount=net)
    save_state(state)
    return position, len(selected), str(selected[-1]["tm"]), net
