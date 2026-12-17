# BOT_RELEASE_POLICY v1.1

**Trạng thái:** DRAFT. Chủ repo cần chốt các mục ở phần 10.
**Cập nhật:** 2026-12-17 (v1.1 bổ sung góp ý review)

**Mục đích:** Tài liệu này quy định:
- mỗi loại thay đổi code phải kiểm chứng đến mức nào;
- khi nào một Stage được coi là xong;
- khi nào được merge;
- khi nào được phép LIVE.

**Nguyên tắc 1:** Không kiểm chứng lại những gì không bị thay đổi. Kiểm chứng đầy đủ mọi thứ có thể thay đổi rủi ro hoặc kết quả giao dịch.

**Nguyên tắc 2:** Không chuyển sang LIVE chỉ vì bot đã chạy đủ lâu. Chỉ LIVE khi có đủ ba bằng chứng:
- chiến lược có lợi thế;
- khâu đặt và quản lý lệnh (execution) đáng tin cậy;
- hệ thống kiểm soát được rủi ro khi xảy ra sự cố.

Tài liệu này **không thay thế** hai tài liệu nghiên cứu đã khóa:
- [RESEARCH_FREEZE_v1.md](RESEARCH_FREEZE_v1.md): baseline, cổng 5 câu hỏi;
- [AI_FILTER_RESEARCH_FREEZE_v1.md](AI_FILTER_RESEARCH_FREEZE_v1.md): model, threshold, giao thức 3 tầng A/B/C.

Nếu có mâu thuẫn, hai tài liệu đó thắng.

---

## 1. Phân cấp thay đổi

| Cấp | Phạm vi | Ví dụ | Kiểm chứng bắt buộc |
|---|---|---|---|
| **C0** | Không ảnh hưởng giao dịch | Log, giao diện, nội dung thông báo Telegram, `scripts/bot_status.py`, tài liệu | Unit test + toàn bộ regression |
| **C1** | Hạ tầng, vận hành | Retry, timeout API, watchdog, heartbeat, launchd | C0 + DRY_RUN soak ≥ 24h |
| **C2** | Execution | Quantity/price, đặt, hủy hoặc kiểm tra SL, đóng lệnh, reconciliation | C1 + integration test + testnet round-trip PASS + soak ≥ 24h |
| **C3** | Risk management | Position sizing, kill switch, risk limits, giới hạn danh mục | C2 + testnet mở rộng (≥ 1 vòng vào/thoát thật với cấu hình mới) + soak ≥ 72h |
| **C4** | Chiến lược và model | Donchian 55/20, điều kiện vào/thoát, model Ridge, threshold VETO, chiến lược mới | Stage 1 + Stage 2 đầy đủ, với manifest freeze mới |

**Quy tắc:**
- Một PR mang **cấp cao nhất** trong các thay đổi nó chứa. **Không được chia nhỏ PR để né mức kiểm chứng.** Nhiều PR liên quan đến cùng một tính năng thì tính chung một cấp.
- Mỗi bản sửa lỗi phải có test **fail trên code cũ và pass trên code mới**.
- Các mốc soak 24h và 72h là **ngưỡng vận hành tối thiểu**, không phải bằng chứng thống kê rằng hệ thống an toàn. Soak chỉ đạt khi trong suốt thời gian chạy không phát sinh sự cố mới mức P0 hoặc P1 (xem mục 7).
- Thay đổi C0–C3 trên bot chính **không** reset Stage 1, vì Stage 1 chỉ ghi tín hiệu và không dùng code execution.
- Không sửa code của một Stage **khi Stage đó đang chạy**. Bản sửa được ghi vào backlog (mục 9) và áp dụng sau khi Stage kết thúc. Ngoại lệ duy nhất là lỗi P0 trên tài khoản đang chạy: dừng Stage, sửa, ghi sự cố, rồi ghi phiên bản mới theo mục 2.

---

## 2. Quản lý phiên bản Stage

Mỗi Stage phải ghi lại các thông tin sau, khi bắt đầu và mỗi khi code thay đổi:

| Thông tin | Ví dụ / nơi lưu |
|---|---|
| Git commit hash đang chạy | `git rev-parse HEAD` |
| Hash cấu hình | SHA256 của các file cấu hình dùng cho Stage (không gồm secret) |
| Phiên bản chiến lược | Ví dụ `donchian_55_20_v1` |
| Phiên bản model AI | SHA256 trong `deploy_stage_a/models/model_manifest.json` |
| Thời điểm bắt đầu và kết thúc (UTC) | Manifest của Stage |
| Danh sách gián đoạn và sự cố | Incident log, `previous_daemon_pids` |

- Stage 1 đã có cơ chế này: [deploy_stage_a/T0_INITIALIZATION_MANIFEST.json](deploy_stage_a/T0_INITIALIZATION_MANIFEST.json), kiểm tra bằng `verify_manifest_hashes.py`. Nếu một file nằm trong manifest thay đổi, **phải ký lại manifest** và ghi rõ dữ liệu từ thời điểm nào thuộc phiên bản nào.
- Stage 2 chưa có manifest tương đương. Cần tạo khi bắt đầu Stage 2b (backlog).
- Log và dữ liệu của Stage là **bất biến**: chỉ ghi thêm, không sửa, không xóa. Khi Stage kết thúc, lưu trữ toàn bộ log kèm SHA256.

---

## 3. Stage 1: Shadow Validation

**Kiểm chứng gì:** tín hiệu, feature và quyết định VETO của AI trên dữ liệu thực, không giao dịch.

**Hoàn thành khi đạt CẢ HAI điều kiện:**
1. Đã đến ngày kết thúc theo kế hoạch: khoảng 2027-02-19.
2. Đủ mẫu theo bảng dưới.

Nếu đến ngày mà chưa đủ mẫu thì **kéo dài Stage, không hạ chuẩn, không kết luận vội**.

| Mẫu | Tối thiểu | Nguồn |
|---|---|---|
| Tín hiệu đủ điều kiện (đã đóng, có R thực tế) | **≥ 50** (mục tiêu 100) | Stage B, `AI_FILTER_RESEARCH_FREEZE_v1.md` |
| Tín hiệu LONG có quyết định AI (PASS + VETO) | ≥ 30 | Đề xuất, chờ chốt |
| Tín hiệu bị VETO đã đóng | ≥ 10 | Đề xuất, chờ chốt |

**Cách tính (định nghĩa trước, không đổi sau khi xem kết quả):**
- **R** = (giá thoát − giá vào) / (giá vào − SL ban đầu), lấy dấu theo chiều lệnh, **sau phí ước tính**.
- **Expectancy** = R trung bình trên mọi tín hiệu đủ điều kiện. Báo kèm **khoảng tin cậy 95% bằng bootstrap** (10.000 lần lấy mẫu).
- **Max drawdown**: tính trên đường vốn mô phỏng, với rủi ro cố định mỗi lệnh như cấu hình của bot.
- **Hiệu quả AI** dùng các chỉ số của Stage B: R trung bình của nhóm bị VETO, số lần VETO sai, số lệnh thắng lớn bị chặn (≥ +2R, +5R, +10R), Net Economic Edge. Báo kèm khoảng tin cậy.
  - Nếu khoảng tin cậy của Net Economic Edge chứa 0, kết luận là **"chưa đủ bằng chứng AI có ích"**, không phải "AI có ích".
  - Lệnh thắng lớn bị chặn chỉ được **theo dõi**, không dùng làm cổng cứng (theo `AI_FILTER_RESEARCH_FREEZE_v1.md`).
- **Cổng 5 câu hỏi** của `RESEARCH_FREEZE_v1.md`: PF > 1, expectancy > 0, MDD < 12%, không dựa vào một coin, không dựa vào 1–2 lệnh đột biến.
- Báo cáo kết quả theo **điều kiện thị trường**: xu hướng tăng, xu hướng giảm, đi ngang.

**Không đạt:** quay lại nghiên cứu. **Không** chỉnh tham số rồi tuyên bố đạt.

---

## 4. Stage 2: Testnet Validation

**Kiểm chứng gì:** bot thực thi đúng thiết kế. Lãi hay lỗ trên testnet **không** phải tiêu chí.

**Checklist hoàn thành** (đề xuất, chờ chốt):
- [ ] Chạy liên tục ≥ 30 ngày.
- [ ] ≥ 3 lệnh đã đóng hoàn chỉnh (vào lệnh → chạm SL hoặc thoát lệnh).
- [ ] Sổ của bot khớp với `/income` của sàn: chênh lệch $0 khi kết thúc. Không có chỗ lệch nào chưa giải thích được.
- [ ] **Không lúc nào** có vị thế thiếu SL trên sàn quá 1 chu kỳ.
- [ ] Mọi SL đúng chiều đóng lệnh và dùng `closePosition`.
- [ ] Không có lệnh trùng trên cùng một coin.
- [ ] Reconciliation tự phát hiện và sửa chỗ lệch, không cần can thiệp tay.
- [ ] Restart bot (kill, reboot máy) không gây vào lệnh hay đóng lệnh ngoài ý muốn.
- [ ] Mất mạng hoặc API timeout không làm bot mất kiểm soát vị thế.
- [ ] Không còn sự cố P0 hoặc P1 nào chưa xử lý.

**Giới hạn đã biết:** Stage 2 hiện chỉ chạy **SHORT, khung 4h**. Nó chưa kiểm chứng:
- execution của lệnh LONG;
- luồng AI VETO khi đi kèm giao dịch thật.

→ Trước khi LIVE với LONG, bắt buộc chạy **Stage 2b**: testnet cho LONG + AI VETO, dùng cùng checklist.

---

## 5. Kiểm chứng khi có sự cố (fault injection)

Không chỉ kiểm tra lúc bot chạy bình thường mà phải **chủ động gây sự cố**. Mỗi kịch bản phải có test tự động hoặc biên bản thử tay trên testnet.

| Kịch bản | Kỳ vọng | Hiện trạng |
|---|---|---|
| Binance API timeout | Bot thử lại, không hành động sai, không đóng khẩn cấp nhầm | Unit test có (`f315cee`, retry tải nến) |
| Mất Internet | Vị thế vẫn có SL trên sàn; có mạng lại thì đối soát và tiếp tục | Đã gặp thật trên Stage 2, bot tự hồi phục; **chưa có biên bản** |
| Bot bị kill đột ngột | launchd bật lại; không lệnh trùng, không bỏ sót vị thế | Đã thử `kill -9` với bot DRY_RUN |
| Máy chủ restart | Bot tự chạy; reconciliation khớp vị thế | Đã gặp thật ngày 17/12; **cần thử lại có chủ đích** |
| Đặt SL thất bại | Đóng vị thế ngay | Unit test có |
| Đóng vị thế thất bại | Giữ SL, cảnh báo, thử lại | Unit test có |
| Telegram không gửi được | Bot vẫn giao dịch đúng; lỗi được ghi log | **Chưa kiểm chứng** |
| Kill switch kích hoạt | Chặn lệnh mới; vị thế cũ vẫn có SL | Unit test có; **chưa thử trên testnet** |

Trước Live Readiness Review, mọi dòng phải có bằng chứng: test hoặc biên bản.

---

## 6. Điều kiện merge PR vào `main`

- [ ] Toàn bộ test pass: các file test chạy dạng script và chạy dạng `-m`.
- [ ] **Không có test bị skip hoặc xfail** mà chưa có lý do được chủ repo duyệt và ghi trong PR. (Hiện tại repo không có test nào bị skip.)
- [ ] Round-trip DRY_RUN PASS. Với C2 trở lên: round-trip trên testnet PASS.
- [ ] Đủ mức kiểm chứng theo cấp ở mục 1.
- [ ] **Tương thích state:** code mới đọc đúng state, vị thế và log do code cũ tạo ra. Cụ thể:
  - khởi động code mới trên file state của phiên bản trước;
  - reconciliation báo khớp;
  - không mở hoặc đóng lệnh ngoài ý muốn.

  Nếu đổi định dạng state thì phải có migration và test cho migration đó.
- [ ] Mô tả PR ghi rõ cấp thay đổi và các bản sửa còn chờ port (ví dụ sang `stage2_dev`).
- [ ] Không có secret trong diff.
- [ ] Chủ repo đã review.

---

## 7. Mức độ sự cố

| Mức | Định nghĩa | Ví dụ |
|---|---|---|
| **P0** | Có thể mất tiền ngoài thiết kế | Vị thế không có SL; SL sai chiều; lệnh trùng; đóng hoặc mở lệnh ngoài ý muốn |
| **P1** | Sai trạng thái hoặc mất khả năng kiểm soát | Sổ lệch sàn mà không giải thích được; reconciliation không sửa được; kill switch không chặn |
| **P2** | Ảnh hưởng vận hành, không ảnh hưởng vị thế | Bot chết nhưng launchd bật lại; cảnh báo Telegram bị trễ |
| **P3** | Hiển thị, log | Log sai định dạng |

---

## 8. Live Readiness Review

Chỉ xem xét LIVE khi **tất cả** đạt.

**Bằng chứng chiến lược và execution**
- [ ] Stage 1 đạt (mục 3).
- [ ] Stage 2 đạt (mục 4). Nếu LIVE có LONG thì cần thêm Stage 2b.
- [ ] Mọi kịch bản sự cố ở mục 5 đều có bằng chứng.
- [ ] Không còn P0 hoặc P1 nào mở. Không có chỗ lệch nào chưa giải thích giữa bot và Binance.
- [ ] Restart bot không tạo lệnh trùng và không bỏ sót vị thế (đã kiểm chứng ở mục 5).
- [ ] Các bản sửa execution đã được port sang đúng code sẽ chạy LIVE và đã kiểm chứng ở mức C2.

**Bảo mật**
- [ ] API key cũ từng lộ trong git (commit `aa97302`) **đã bị thu hồi**. Việc này nên làm ngay, không đợi đến lúc LIVE.
- [ ] Key LIVE mới chỉ có quyền Futures trading, **tắt quyền Withdraw**, giới hạn IP về máy chủ chạy bot.
- [ ] `.env` không nằm trong git và có quyền file 600.

**Pháp lý và vận hành**
- [ ] Đã xác minh điều khoản Binance đối với người cư trú tại Nhật.
- [ ] Bot chạy trên máy chủ 24/7 (VPS), không phụ thuộc laptop.
- [ ] Cảnh báo Telegram hoạt động, đã thử nhận cảnh báo kill switch.
- [ ] Có quy trình dừng khẩn cấp viết sẵn: tắt bot, rồi đóng vị thế bằng tay trên Binance.

**Quy mô ban đầu**
- [ ] Vốn nhỏ, rủi ro mỗi lệnh thấp hơn testnet.
- [ ] Đặt ngưỡng dừng LIVE **trước khi** bắt đầu (sụt giảm X%, hoặc N sự cố P0/P1).
- [ ] Chỉ tăng quy mô khi số liệu LIVE (slippage, phí, expectancy) khớp với kết quả Stage 1 và Stage 2.

Quyết định có LIVE hay không, và quy mô bao nhiêu, là của chủ repo. Tài liệu này chỉ đánh giá kỹ thuật và quy trình, không phải tư vấn tài chính.

---

## 9. Backlog đã biết

Áp dụng sau khi Stage 2 kết thúc:
- Port sang `stage2_dev/binance_executor.py` (C2):
  - sửa làm tròn quantity và price;
  - fallback `verify_order_status`;
  - chỉ nhận orphan stop đúng chiều.
- Phân trang truy vấn `/income` của Stage 2, hiện đang dùng `limit=1000` (C2).
- Tạo manifest phiên bản cho Stage 2 và Stage 2b (mục 2).
- Viết biên bản thử có chủ đích cho các kịch bản "Chưa kiểm chứng" ở mục 5.
- Viết script đánh giá Stage 1 theo đúng định nghĩa ở mục 3, **trước khi** xem kết quả.
- Ký lại manifest Stage 1 nếu có file thuộc freeze thay đổi.

---

## 10. Cần chủ repo chốt

- [ ] Ngưỡng mẫu Stage 1: ≥ 30 tín hiệu LONG có quyết định AI, ≥ 10 tín hiệu bị VETO.
- [ ] Checklist Stage 2 (mục 4).
- [ ] Mốc soak: C1 và C2 là 24h, C3 là 72h.
- [ ] Thu hồi API key cũ (`aa97302`). **Làm ngay.**
