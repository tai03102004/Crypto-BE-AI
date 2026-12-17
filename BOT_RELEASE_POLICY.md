# BOT_RELEASE_POLICY v1

**Trạng thái:** DRAFT. Chủ repo cần duyệt; xem mục 8.
**Ngày:** 2026-12-17

**Mục đích:** Quy định mỗi loại thay đổi code phải kiểm chứng đến mức nào, khi nào một Stage được coi là xong, khi nào được merge, và khi nào được phép LIVE.

**Nguyên tắc:** Không kiểm chứng lại những gì không bị thay đổi. Kiểm chứng đầy đủ mọi thứ có thể thay đổi rủi ro hoặc kết quả giao dịch.

Tài liệu này **không thay thế** hai tài liệu nghiên cứu đã khóa:
- [RESEARCH_FREEZE_v1.md](RESEARCH_FREEZE_v1.md): baseline và cổng 5 câu hỏi.
- [AI_FILTER_RESEARCH_FREEZE_v1.md](AI_FILTER_RESEARCH_FREEZE_v1.md): model, threshold và giao thức 3 tầng A/B/C.

Nếu hai tài liệu đó mâu thuẫn với tài liệu này, hai tài liệu đó thắng.

---

## 1. Phân loại thay đổi

| Cấp | Loại thay đổi | Ví dụ | Kiểm chứng bắt buộc |
|---|---|---|---|
| **C0** | Không ảnh hưởng giao dịch | Log, Telegram, dashboard, `scripts/bot_status.py`, tài liệu | Unit test + toàn bộ regression |
| **C1** | Hạ tầng và vận hành | launchd, watchdog, heartbeat, retry tải nến, timeout API | C0 + chạy DRY_RUN soak ≥ 24h không lỗi mới |
| **C2** | Execution | Làm tròn quantity/price, đặt/hủy/kiểm tra SL, đóng lệnh, reconciliation, busy guard | C1 + integration test + testnet round-trip PASS + soak ≥ 72h |
| **C3** | Risk management | Sizing, rủi ro mỗi lệnh, kill switch, giới hạn danh mục | C2 + mở rộng testnet: ít nhất 1 vòng vào/thoát lệnh thật trên testnet với cấu hình mới |
| **C4** | Chiến lược và model | Donchian 55/20, điều kiện vào/thoát, model Ridge, threshold VETO, chiến lược mới | Stage 1 + Stage 2 đầy đủ, với manifest freeze mới |

**Quy tắc chung:**
- Một PR mang cấp cao nhất trong các thay đổi nó chứa.
- Mỗi bản sửa lỗi phải có test **fail trên code cũ và pass trên code mới**.
- Thay đổi C2/C3 trên code bot chính **không** reset Stage 1. Stage 1 chỉ ghi tín hiệu, không phụ thuộc execution.
- Không sửa code của một Stage **khi Stage đó đang chạy**. Ghi bản sửa vào backlog và áp dụng sau khi Stage kết thúc. Ngoại lệ duy nhất: lỗi có thể gây vị thế không được SL bảo vệ trên tài khoản đang chạy; khi đó dừng Stage, sửa, rồi ghi lại sự cố.

---

## 2. Stage 1: Shadow Validation

**Kiểm chứng gì:** tín hiệu, feature, quyết định VETO của AI trên dữ liệu thực, không giao dịch.

**Hoàn thành khi đủ CẢ HAI điều kiện:**
1. Đã đến ngày kết thúc theo kế hoạch (khoảng 2027-02-19).
2. Đủ cỡ mẫu theo Stage B của `AI_FILTER_RESEARCH_FREEZE_v1.md`: **50–100 tín hiệu đủ điều kiện**.

Nếu đến ngày mà chưa đủ mẫu thì **kéo dài thời gian, không hạ chuẩn**.

**Báo cáo đánh giá phải có:**
- Số tín hiệu, tỷ lệ VETO.
- Win rate, expectancy theo R, mức sụt giảm lớn nhất.
- Hiệu quả VETO: R trung bình của nhóm bị chặn, số lần chặn sai, số lệnh thắng lớn (≥ +2R, +5R, +10R) bị chặn, Net Economic Edge.
- Cổng 5 câu hỏi của `RESEARCH_FREEZE_v1.md`: PF > 1, expectancy > 0, MDD < 12%, không dựa vào một coin, không dựa vào 1–2 lệnh đột biến.
- Phân tích theo điều kiện thị trường (xu hướng tăng, giảm, đi ngang).

**Không đạt:** quay lại nghiên cứu. **Không** chỉnh tham số rồi tuyên bố đạt.

---

## 3. Stage 2: Testnet Validation

**Kiểm chứng gì:** khả năng thực thi đúng thiết kế. Lãi hay lỗ trên testnet **không** phải tiêu chí.

**Hoàn thành khi đủ tất cả các điều kiện sau** (đề xuất, chờ duyệt):
- [ ] Chạy liên tục ≥ 30 ngày.
- [ ] ≥ 3 lệnh đã đóng hoàn chỉnh (vào → SL hoặc thoát).
- [ ] Sổ của bot khớp với `/income` của sàn: chênh lệch $0 khi kết thúc.
- [ ] **Không lúc nào** có vị thế thiếu SL trên sàn quá 1 chu kỳ.
- [ ] Mọi SL đúng chiều đóng lệnh và dùng `closePosition`.
- [ ] Không có lệnh trùng trên cùng một coin.
- [ ] Reconciliation phát hiện và tự sửa mọi chỗ lệch, không cần can thiệp tay.
- [ ] Restart bot (kill, reboot máy) không gây vào lệnh hay đóng lệnh ngoài ý muốn.
- [ ] Mất mạng hoặc API timeout không làm bot mất kiểm soát vị thế.
- [ ] Kill switch đã được thử ít nhất 1 lần và chặn được lệnh mới.
- [ ] Không còn sự cố mức nghiêm trọng nào chưa xử lý trong incident log.

**Giới hạn đã biết:** Stage 2 hiện tại **chỉ chạy SHORT, khung 4h**. Nó chưa kiểm chứng:
- execution của lệnh LONG trên sàn;
- luồng AI VETO khi có giao dịch thật đi kèm (VETO chỉ ghi dạng bóng).

→ Trước khi LIVE với LONG, bắt buộc có **Stage 2b**: testnet với LONG + AI VETO, theo cùng checklist trên.

---

## 4. Điều kiện merge PR vào `main`

- [ ] Toàn bộ test pass: các file test chạy dạng script và chạy dạng `-m`.
- [ ] Testnet round-trip DRY_RUN PASS. Với C2 trở lên: round-trip trên testnet thật PASS.
- [ ] Đủ mức kiểm chứng theo cấp ở mục 1.
- [ ] Mô tả PR ghi rõ cấp thay đổi và các bản sửa còn chờ port (ví dụ sang `stage2_dev`).
- [ ] Không có secret trong diff.
- [ ] Chủ repo đã review.

---

## 5. Live Readiness Review: điều kiện được phép LIVE

Chỉ xem xét LIVE khi **tất cả** các điều kiện sau đều đạt:

**Kiểm chứng**
- [ ] Stage 1 đạt theo mục 2.
- [ ] Stage 2 đạt theo mục 3. Nếu LIVE có lệnh LONG thì Stage 2b cũng phải đạt.
- [ ] Các bản sửa execution đã được port sang đúng code sẽ chạy LIVE, và đã kiểm chứng ở mức C2.

**Bảo mật**
- [ ] API key cũ từng lộ trong git (commit `aa97302`) **đã bị thu hồi**.
- [ ] Key LIVE mới chỉ có quyền Futures trading, **tắt quyền Withdraw**, và giới hạn IP về máy chủ chạy bot.
- [ ] `.env` không nằm trong git; quyền file là 600.

**Pháp lý và vận hành**
- [ ] Đã xác minh điều khoản Binance đối với người cư trú tại Nhật.
- [ ] Bot chạy trên máy chủ 24/7 (VPS), không phụ thuộc laptop.
- [ ] Cảnh báo Telegram hoạt động, đã thử nhận cảnh báo kill switch.
- [ ] Có quy trình dừng khẩn cấp đã viết sẵn: tắt bot, đóng vị thế bằng tay trên Binance.

**Quy mô ban đầu**
- [ ] Bắt đầu với vốn nhỏ và rủi ro mỗi lệnh thấp hơn testnet.
- [ ] Đặt trước ngưỡng dừng LIVE (ví dụ: sụt giảm X% hoặc N sự cố execution) **trước khi** bắt đầu.
- [ ] Chỉ tăng quy mô khi số liệu LIVE (slippage, phí, expectancy) khớp với Stage 1 và Stage 2.

Quyết định có LIVE hay không, và quy mô bao nhiêu, là của chủ repo.

---

## 6. Bảng tra nhanh

| Thay đổi | Cấp | Chạy lại Stage 1 + 2? |
|---|---|---|
| Sửa log, giao diện, Telegram | C0 | Không |
| Sửa retry, timeout API, watchdog | C1 | Không; chỉ cần DRY_RUN soak |
| Sửa SL, quantity, đóng lệnh, reconciliation | C2 | Không; testnet round-trip + soak |
| Sửa sizing, kill switch | C3 | Không; mở rộng testnet |
| Đổi điều kiện vào/thoát lệnh | C4 | **Có** |
| Đổi model AI hoặc threshold | C4 | **Có** |
| Thêm chiến lược mới | C4 | **Có**, cho riêng chiến lược đó |

---

## 7. Backlog đã biết

Các mục chờ áp dụng sau khi Stage 2 kết thúc:
- Port sang `stage2_dev/binance_executor.py` (C2):
  - sửa làm tròn quantity/price;
  - fallback khi không đọc lại được SL (`verify_order_status`);
  - chỉ nhận orphan stop đúng chiều.
- Truy vấn `/income` của Stage 2 dùng `limit=1000`, có thể bị cắt khi chạy lâu: cần phân trang (C2).
- Ký lại manifest của Stage 1 nếu có thay đổi file được freeze.

---

## 8. Cần chủ repo quyết định

- Duyệt tiêu chí hoàn thành Stage 2 ở mục 3.
- Duyệt các con số trong bảng cấp thay đổi (soak 24h và 72h).
- Thu hồi API key cũ (`aa97302`). **Nên làm ngay**, không đợi đến lúc LIVE.
