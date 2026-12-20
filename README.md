# Crypto-BE-AI

Bot giao dịch tự động trên Binance USDT-M Futures.

**Chiến lược:**
- Vào lệnh khi giá phá vỡ kênh Donchian 55/20.
- Một model Ridge đã freeze lọc lệnh LONG (cơ chế VETO).
- Lệnh SHORT dùng baseline, không qua lọc AI.

> **Trạng thái:** đang kiểm chứng. Chưa giao dịch tiền thật.
> Quy trình release và điều kiện LIVE: [BOT_RELEASE_POLICY.md](BOT_RELEASE_POLICY.md).

## Cấu trúc

| Thư mục | Nội dung |
|---|---|
| `deploy_stage_a/` | Bot chính, Stage 1 shadow observer, watchdog, kill switch, reconciliation, test |
| `stage2_dev/` | Stage 2: chạy trên testnet, chỉ SHORT, khung 4h |
| `backtest/` | Nghiên cứu, backtest, dataset, model AI đã freeze |
| `scripts/` | Tiện ích vận hành (`bot_status.py`, launchd, Telegram) |

Tài liệu nghiên cứu đã khóa:
- [RESEARCH_FREEZE_v1.md](RESEARCH_FREEZE_v1.md)
- [AI_FILTER_RESEARCH_FREEZE_v1.md](AI_FILTER_RESEARCH_FREEZE_v1.md)

## Chế độ chạy

Chế độ được đặt bằng biến `BINANCE_MODE` trong `.env` (mẫu ở `.env.example`).

| `BINANCE_MODE` | Ý nghĩa |
|---|---|
| `DRY_RUN` | Giả lập hoàn toàn, không gửi lệnh |
| `TESTNET` | Lệnh thật trên testnet, tiền ảo |
| `LIVE` | Tiền thật. Chỉ dùng khi đã qua Live Readiness Review |

## Cài đặt

```bash
python3 -m venv .venv
.venv/bin/pip install -r requirements.txt
cp .env.example .env   # rồi điền key; không commit .env
```

## Vận hành (macOS, launchd)

Cài các launchd agent:

```bash
scripts/launchd/install_agents.sh
```

Các agent sẽ:
- tự bật lại bot khi bot chết;
- tự chạy sau khi máy khởi động lại và bạn đăng nhập.

Xem nhanh tình trạng của mọi bot:

```bash
.venv/bin/python scripts/bot_status.py
```

Để chạy trên VPS, xem `deploy_stage_a/Dockerfile` và `deploy_stage_a/docker-compose.yml`.

## Test

Dùng `unittest`. Đặt `BINANCE_MODE=DRY_RUN` và để trống các biến key/secret.

Các file test dạng script, chạy từ thư mục của chúng:

```bash
cd deploy_stage_a && ../.venv/bin/python test_execution_hardening.py
```

Các file test dạng package, chạy từ thư mục gốc:

```bash
.venv/bin/python -m deploy_stage_a.test_portfolio_risk_governor
```

Round-trip DRY_RUN:

```bash
.venv/bin/python -I deploy_stage_a/testnet_roundtrip.py --dry-run --report-dir /tmp/rt
```
