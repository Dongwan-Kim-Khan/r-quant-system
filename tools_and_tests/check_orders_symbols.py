import os
import sys
sys.path.insert(0, os.path.abspath("."))
import requests
from al_sangmoo.infrastructure.brokers.kis_broker import default_kis_broker

broker = default_kis_broker
tr_id = 'VTTS3035R' if broker.is_paper else 'TTTS3035R'
url = f'{broker.base_url}/uapi/overseas-stock/v1/trading/inquire-ccnl'

for tk in ['AMD', 'DELL', 'CRWD']:
    params = {
        'CANO': broker.account_no,
        'ACNT_PRDT_CD': broker.account_code,
        'PDNO': tk,
        'ORD_STRT_DT': '20260801',
        'ORD_END_DT': '20261016',
        'SLL_BUY_DVSN': '00',
        'CCLD_NCCS_DVSN': '00',
        'OVRS_EXCG_CD': '',
        'SORT_SQN': 'DS',
        'ORD_DT': '',
        'ORD_GNO_BRNO': '',
        'ODNO': '',
        'CTX_AREA_FK200': '',
        'CTX_AREA_NK200': ''
    }
    headers = broker._get_headers(tr_id)
    r = requests.get(url, headers=headers, params=params, timeout=10)
    data = r.json()
    orders = data.get('output', [])
    print(f'=== TICKER: {tk} (count: {len(orders)}) ===')
    for o in orders:
        side = 'BUY' if o.get('sll_buy_dvsn_cd') == '02' else 'SELL'
        print(f"  {o.get('ord_dt')} {o.get('ord_tmd')} {o.get('pdno')} {side} qty:{o.get('ft_ccld_qty')} prc:{o.get('ft_ccld_unpr3')} amt:{o.get('ft_ccld_amt3')}")
