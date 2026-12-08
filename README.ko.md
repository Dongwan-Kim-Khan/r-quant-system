<p align="center">
  <img src="./assets/readme/hero.svg" width="100%" alt="R-Quant System: 미국 주식 스윙 매매 규칙을 코드로 돌리는 개인 연구 프로젝트예요. 일목균형표 예시 차트에 진입, -7%·-10% 손절, +18%에서 켜지는 트레일링 스톱을 표시했어요.">
</p>

<p align="center">
  <a href="README.md">English</a> · <a href="README.ko.md"><b>한국어</b></a>
</p>

R-Quant System은 한 트레이더의 미국 주식 스윙 매매 규칙을 코드로 옮긴 **개인 연구 프로젝트**예요. 파이썬/FastAPI로 만들었어요. 매일 시장 국면을 확인하고, 3개월 상대강도와 일목균형표 신호로 종목 순위를 매기고, 정수 주식 수로 포지션 크기를 정하고, 정해 둔 손절·트레일링 스톱 규칙을 적용해요. 결과는 로컬 웹 터미널에서 볼 수 있어요. 설정을 바꾸지 않으면 주문은 증권사 모의투자(가상) 서버로만 나가요.

규칙은 유튜브 라이브에서 매매 원칙을 설명한 트레이더 **알상무(Alex Oh)** 의 방식에서 가져왔어요. 이 프로젝트는 알상무 본인과 관련이 없어요.

> **투자 권유가 아니에요.** 개인 연구와 학습을 위한 프로젝트예요. 미래 수익을 약속하지 않아요. 실제 돈으로 돌릴지는 사용자 본인이 판단하고 책임져야 해요.

![Python 3.11+](https://img.shields.io/badge/python-3.11+-blue.svg)
![FastAPI](https://img.shields.io/badge/FastAPI-backend-green.svg)
![SQLite WAL](https://img.shields.io/badge/SQLite-WAL-orange.svg)
![KIS OpenAPI](https://img.shields.io/badge/broker-KIS%20OpenAPI%20(paper%20default)-darkblue.svg)

## 이런 화면이 나와요

<p align="center">
  <img src="./assets/readme/terminal.png" width="100%" alt="로컬 웹 터미널 화면: 섹터별 종목 분포 표, SPY가 200일 이동평균선 위에 있는 S&P 500 강세장 패널, 일목균형표가 그려진 TER 일봉 차트, 기준선·전환선·구름대·복합 상대강도 판정 카드 네 개">
</p>

`frontend/`의 웹 터미널을 실제로 찍은 화면이에요(2026-10-03 빌드). 포트폴리오·주문·계좌 패널은 잘라 냈어요. 원본은 [`tools_and_tests/dashboard_ter_clicked.png`](tools_and_tests/dashboard_ter_clicked.png)예요.

## 어떻게 판단하나요

<p align="center">
  <img src="./assets/readme/pipeline.svg" width="100%" alt="네 단계 순서. 1 국면: SPY가 200일 이동평균선 이상이면 강세, 최대 3슬롯(34/33/33), 아니면 2슬롯(25/25). 2 진입 조건: QQQ가 20일선 이상, 종가가 기준선(Kijun-26) 이상, 복합 상대강도가 QQQ보다 높음. 3 크기: 슬롯당 정수 주식 수, 남는 현금은 QQQ에 보관. 4 청산: 장중 -10%, 종가 -7%, +18%에서 트레일링 바닥선 시작.">
</p>

위 값은 현재 규칙(C-2)이에요. 기준값은 [`al_sangmoo/core/constants.py`](al_sangmoo/core/constants.py) 한 곳에 있고, 전체 규칙은 [`PROJECT.md`](PROJECT.md)에 정리돼 있어요.

- **국면과 크기.** SPY가 200일선 이상이면 강세로 보고 계좌의 34/33/33%씩 최대 3슬롯, 아래면 25/25%씩 2슬롯이에요. 주식 수는 정수만 써요. 남는 현금은 QQQ에 두고, SPY가 200일선 위이고 VIX가 20 아래일 때만 QLD를 섞어 최대 1.5배까지 써요.
- **진입**에는 확신도(또는 강세 점수) 60 이상과 재진입 대기 아님도 필요해요. 신호는 직전 거래일 종가로 확정한 것만 쓰고, 주문은 장 시작 뒤 30분(미국 동부 09:30~10:00) 안에 넣어요.
- **청산**은 시계가 둘이에요. -10% 손절은 장중에, -7% 손절은 종가에 확인해요. 청산한 종목은 24시간 동안 다시 사지 않고, 회수한 돈은 QQQ로 돌려요.
- **안전장치.** 전역 비동기 락(`ORDER_MUTEX`) 하나가 가디언·오토파일럿·수동 주문을 모두 감싸요. 상태는 SQLite(WAL 모드)에 저장해요. API는 키를 요구하도록 설정할 수 있고, 웹소켓은 접속 출처를 검사해요.

## 내 컴퓨터에서 실행하기

파이썬 3.11 이상과 브라우저가 필요해요. 증권사 설정은 기본값이 한국투자증권(KIS) 모의투자 서버예요.

```bash
git clone https://github.com/Dongwan-Kim-Khan/r-quant-system.git
cd r-quant-system
python -m venv venv
source venv/bin/activate        # Windows: .\venv\Scripts\activate
pip install -r requirements.txt

cp .env.example .env            # 본인의 KIS OpenAPI 키를 채워요
python server.py                # http://localhost:8000
```

Windows에서는 `run_terminal.bat`을 실행하면 마지막 단계와 브라우저 열기까지 해 줘요. 모의투자로 쓰려면 `.env`에서 `KIS_MODE=vps`, `KIS_PAPER_TRADING=true`를 그대로 두세요. `.env`는 git에서 제외돼 있으니 커밋하지 마세요. `.env.example`에는 예시 값만 있어요. 키·시크릿·계좌번호는 스크린샷이나 이슈에도 올리지 마세요.

테스트는 `tests/`와 `tools_and_tests/`에 파일 55개가 있어요.

```bash
pytest tools_and_tests/test_risk_constants_ssot.py -v   # 손절·트레일링 상수
pytest tools_and_tests/test_domain_quant.py -v          # 점수 계산과 거시 지표
pytest tools_and_tests/test_idempotent_kis_order.py -v  # 재시도 때 주문 중복 방지
```

## 저장소 구성

| 경로 | 내용 |
| --- | --- |
| `al_sangmoo/domain/quant/` | 일목균형표 계산, 상대강도 점수, 거시 지표(MSI 2.0), 확신도 순위 |
| `al_sangmoo/domain/risk/` | 포지션 크기 계산, 포트폴리오 가디언(손절), 오토파일럿 진입, 주문 락, QQQ 현금 보관 |
| `al_sangmoo/infrastructure/` | SQLite 저장, KIS·모의 증권사 연결 |
| `server.py`, `frontend/` | 웹소켓 허브가 있는 FastAPI 앱과 브라우저 터미널 |
| `research_and_backtests/` | 백테스트·점검 스크립트와 보고서, SEC Form N-PORT 보유 내역 파서 |
| `daily_reports/` | `al_sangmoo_daily_bot.py`가 만든 HTML 일일 브리핑 |
| `archive/` | 프로젝트의 출발점: 라이브 50회 이상의 자막과 거기서 정리한 노트 |
| `docs/` | 설계 문서와 인수인계 문서 |

## 결과와 한계

- **수익률을 주장하지 않아요.** `research_and_backtests/`의 보고서는 시기마다 규칙 버전이 달라요(예전 손절 기준을 쓴 것도 있어요). 숫자를 보기 전에 각 보고서에 적힌 규칙과 기간을 먼저 확인하세요. 백테스트는 실제 매매 결과가 아니고, 여기에는 숫자를 싣지 않았어요.
- **포워드 트래커.** 미국 장이 끝나면 서버가 추천 종목을 기록하고, 이후 가격을 청산 규칙대로 다시 계산해요. SQLite에 쌓이는 작은 표본 밖 기록일 뿐, 우위가 있다는 증거는 아니에요.
- **범위.** 미국 주식만, 종목 약 60개, 개인 계좌 규모 하나(코드 기준 $7,500)를 가정해요.
- **데이터와 증권사.** 주문과 시세는 한국투자증권(KIS) OpenAPI를 쓰고, Yahoo Finance(`yfinance`)가 보조예요. 둘 다 예고 없이 바뀌거나 멈출 수 있어요.
- **정리할 것.** 저장소에 아직 `LICENSE` 파일이 없어요. MIT로 공개할 계획이에요.

<details>
<summary>프로젝트가 자라 온 다섯 단계</summary>

1. **지식 정리.** 라이브 50회 이상을 받아 적고 규칙을 수식으로 옮겼어요(일목균형표, 3개월 상대강도, 거시 위험). 원자료는 `archive/`에 있어요.
2. **포워드 트래커.** 매일 스캔해서 추천을 기록하고 청산 규칙대로 사후 가격을 계산해요. 처음에는 GitHub Actions 예약 작업이었고, 지금은 서버 안에서 돌아요.
3. **퀀트·리스크 모듈.** 점수, 거시 지표, 포지션 크기를 모듈로 나누고 주문 락과 SQLite WAL을 넣었어요.
4. **웹 터미널.** FastAPI, 웹소켓 갱신, KIS OpenAPI 연결, `frontend/` 대시보드를 만들었어요.
5. **검증.** SEC Form N-PORT 파서, 미래 데이터를 쓰지 않도록 만든 시점 기준 백테스터, 보안·동시성·멱등성 테스트를 추가했어요.

</details>

<details>
<summary>구조도</summary>

```mermaid
flowchart TD
    UI["웹 터미널 (frontend/)"] <-->|HTTP / WebSocket| API["FastAPI (server.py)"]
    Bot["일일 브리핑 봇"] --> Quant
    API --> Quant["퀀트 도메인: 일목균형표, RS, MSI, 확신도"]
    Quant --> Risk["리스크: 크기 계산, 가디언, 오토파일럿, 현금 보관"]
    Risk --> Lock["ORDER_MUTEX"]
    Lock --> Broker["KIS OpenAPI / 모의 증권사"]
    Lock --> DB[("SQLite WAL")]
    Cache["유니버스·차트 캐시 (data/)"] -.-> Quant
```

</details>
