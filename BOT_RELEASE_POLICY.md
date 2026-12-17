# BOT_RELEASE_POLICY v1.5

**Trạng thái:** ĐÃ CHỐT (2026-12-17). Quyết định ở mục 10.
**Lịch sử:** v1.0 bản nháp → v1.1 bổ sung góp ý review → v1.2 chốt ngưỡng mục 10 → v1.3 ghi nhận Stage 1 chỉ có SHORT → v1.4 mở Stage 1b (LONG + AI, 4h) → v1.5 chốt ngưỡng Stage 1b theo hướng (b), cách đọc kết quả A/B/C, block bootstrap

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
- **Quy tắc soak:**
  1. Đồng hồ soak chỉ bắt đầu khi phiên bản mới **đã triển khai và đã qua các test bắt buộc**.
  2. Phát hiện P0 hoặc P1 (mục 7) trong lúc soak: sửa lỗi rồi **chạy lại soak từ đầu**.
  3. Máy chủ mất kết nối hoặc bot ngừng ngoài dự kiến trong lúc soak: phải đánh giá lại khoảng soak đó còn hợp lệ không, và ghi lý do.
  4. Soak **không thay thế** số lượng giao dịch tối thiểu hay kiểm thử tình huống lỗi. Các mốc 24h/72h là ngưỡng vận hành, không phải bằng chứng thống kê.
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

**Kiểm chứng gì:** tín hiệu breakdown SHORT 4h của chiến lược baseline trên dữ liệu thực, không giao dịch.

> **Giới hạn phát hiện ngày 2026-12-17:** Stage 1 observer (`stage1_shadow_observer.py`) **chỉ phát hiện SHORT** (`close < lower_55`) và **không gọi model AI**. Vì vậy hai ngưỡng "LONG có quyết định AI" và "VETO" ở bảng dưới được đo ở **Stage 1b** (xem mục 10), không phải ở Stage 1.

**Hoàn thành khi đạt CẢ HAI điều kiện:**
1. Đã đến ngày kết thúc theo kế hoạch: khoảng 2027-02-19.
2. Đủ mẫu theo bảng dưới.

Nếu đến ngày mà chưa đủ mẫu thì **kéo dài Stage, không hạ chuẩn, không kết luận vội**.

| Mẫu | Tối thiểu | Nguồn |
|---|---|---|
| Tín hiệu đủ điều kiện (đã đóng, có R thực tế) | **≥ 50** (mục tiêu 100) | Stage B, `AI_FILTER_RESEARCH_FREEZE_v1.md` |
| Kết quả đánh giá | Đầy đủ cho **từng** tín hiệu | Chốt v1.2 |

- **50** là ngưỡng tối thiểu để **bắt đầu** đánh giá; con số này **không** đủ để khẳng định lợi thế thống kê.
- Ngưỡng cho LONG và AI VETO **không** đo ở Stage 1. Chúng thuộc Stage 1b (mục 10). *(v1.2 từng ghi "≥ 30 LONG / ≥ 20 VETO" ở đây; v1.3 phát hiện Stage 1 chỉ có SHORT; v1.5 đã thay bằng ngưỡng của Stage 1b.)*

**Cách tính (định nghĩa trước, không đổi sau khi xem kết quả):**
- **R** = (giá thoát − giá vào) / (giá vào − SL ban đầu), lấy dấu theo chiều lệnh, **sau phí và slippage ước tính**.
- **Lệnh bị VETO và lệnh được duyệt dùng chung một quy tắc** vào/ra giả định, phí và slippage. Không so sánh kết quả thực tế của lệnh được duyệt với kết quả lý tưởng của lệnh bị chặn.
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

**Checklist hoàn thành** (chốt v1.2). Stage 2 chỉ được đánh dấu **hoàn thành** khi **mọi** mục dưới đây đạt:

**A. Order execution**
- [ ] Mở vị thế thành công.
- [ ] Quantity và price làm tròn đúng theo Binance filters (step size, tick size).
- [ ] SL được đặt ngay sau khi mở vị thế, và đúng chiều LONG/SHORT.
- [ ] Không lúc nào có vị thế thiếu SL trên sàn quá 1 chu kỳ.
- [ ] Không mở trùng vị thế trên cùng một coin.

**B. Position management**
- [ ] Đóng vị thế thành công.
- [ ] Chỉ hủy SL sau khi sàn xác nhận vị thế đã đóng.
- [ ] Không nhận nhầm orphan stop.
- [ ] Không để lại SL mồ côi sau khi đóng vị thế.
- [ ] Partial fill: xử lý đúng nếu execution path có hỗ trợ; nếu không hỗ trợ thì ghi rõ là ngoài phạm vi.

**C. Fault tolerance**
- [ ] API timeout không tạo lệnh trùng.
- [ ] Mất mạng không làm bot mất kiểm soát vị thế.
- [ ] Restart bot không tạo giao dịch ngoài ý muốn.
- [ ] Reconciliation phát hiện và xử lý chỗ lệch.
- [ ] Kill switch chặn lệnh mới khi được kích hoạt.

**D. Data integrity**
- [ ] Bỏ qua tín hiệu quá cũ.
- [ ] Sổ của bot khớp `/income` của sàn: chênh lệch $0 khi kết thúc.
- [ ] `/income` lấy đủ dữ liệu qua phân trang.
- [ ] State phục hồi đúng sau restart.
- [ ] Stage 2 có manifest và commit hash (mục 2).

**E. Operational stability**
- [ ] Heartbeat hoạt động.
- [ ] Watchdog hoạt động.
- [ ] Cảnh báo Telegram hoạt động.
- [ ] Không còn sự cố P0 hoặc P1 chưa giải quyết.
- [ ] Log không có chỗ lệch nào chưa giải thích.

**Tối thiểu về thời gian và số lệnh:** chạy liên tục ≥ 30 ngày và ≥ 3 lệnh đã đóng hoàn chỉnh.

**Cách hoàn thành checklist mà không phá Stage 2 đang chạy:**
- **Vòng hiện tại** (SHORT 4h, đến khoảng 2027-01-06) chứng minh các mục có thể quan sát thụ động.
- Một số mục cần **sửa code** (`/income` phân trang, manifest, các bản sửa C2) hoặc cần **cố ý gây sự cố** (kill switch, Telegram lỗi, mất Internet). Các mục này làm trong **vòng TESTNET bổ sung** sau khi vòng hiện tại kết thúc. Không chèn code mới vào giữa vòng đang chạy.
- Stage 2 chỉ **hoàn thành** khi cả hai vòng cùng phủ đủ checklist.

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
- [ ] Mọi secret từng lộ trong git (commit `aa97302`, xem mục 10) **đã bị thu hồi**. Không dùng lại secret nào từng bị lộ.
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
- ~~Ký lại manifest Stage 1~~: đã làm, manifest v1.0.3 (2026-12-17).
- Stage 1 log có các dòng "STATE AMNESIA" vào giờ chạy test. **Đã xác định nguyên nhân:** `stage1_shadow_observer.py` gọi `logging.basicConfig(FileHandler(...))` ngay khi được import, nên test nào import nó cũng ghi vào log thật. Lỗi này chỉ làm bẩn log, dữ liệu không bị ảnh hưởng. Sửa sau khi Stage 1 kết thúc (C0). Stage 1b không mắc lỗi này.

---

## 10. Quyết định và ngưỡng kiểm chứng (chốt 2026-12-17)

**Stage 1**
- Tổng tín hiệu SHORT hợp lệ ≥ 50.
- LONG và AI: xem **Stage 1b** bên dưới.
- Chưa đủ mẫu thì tiếp tục thu thập, không hạ ngưỡng để kết thúc đúng lịch.
- Đây là ngưỡng tối thiểu để đánh giá sơ bộ, không phải bằng chứng thống kê đầy đủ.

**Stage 2**
- Hoàn thành khi **toàn bộ** checklist A–E ở mục 4 đạt.
- Các kịch bản có thể làm gián đoạn vòng đang chạy được chuyển sang vòng TESTNET bổ sung sau khi vòng hiện tại kết thúc.

**Soak**
- C1: DRY_RUN ≥ 24h.
- C2: TESTNET round-trip + soak ≥ 24h.
- C3: TESTNET mở rộng + soak ≥ 72h.
- C4: quy trình Stage 1 + Stage 2 đầy đủ.
- Soak là ngưỡng vận hành, không thay thế kiểm thử chức năng hay bằng chứng thống kê. Gặp P0 hoặc P1 thì sửa và đánh giá lại soak (mục 1).

**Stage 1b: LONG + AI VETO** (chốt 2026-12-17)

Stage 1 chỉ có SHORT và không có AI (xem mục 3). Chủ repo đã chọn mở **Stage 1b** riêng.

- **Phạm vi:** Donchian 55/20, khung 4h, **chỉ LONG**, dùng model Ridge đã freeze, chỉ chạy shadow.
- **Độc lập với Stage 1:** process, state và log riêng (`deploy_stage_a/logs/stage1b/`).
  - Chỉ dùng dữ liệu public, không có key, không có code đặt lệnh.
  - Không đụng vào code, state hay manifest của Stage 1.
- **Code:** `deploy_stage_a/stage1b_long_ai_observer.py`. **Manifest:** `deploy_stage_a/STAGE1B_MANIFEST.json`, ghi commit, hash model và scaler, hash code, cấu hình.
  - Observer **từ chối chạy** nếu file trên đĩa lệch khỏi manifest.
- **Ghi mọi tín hiệu LONG của baseline trước khi AI quyết định.** Bản ghi SIGNAL (PASS hoặc VETO) được viết trước, bản ghi OUTCOME viết sau.
  - Lệnh PASS và lệnh VETO dùng **cùng một quy tắc** vào lệnh, thoát lệnh, phí và slippage, chính là quy tắc của bộ tạo dữ liệu huấn luyện (`backtest/ai/dataset_builder.py`). Đã có test so khớp, và test này đã được kiểm chứng bằng cách cố ý sửa sai code.
- **Không** huấn luyện lại model, đổi threshold hay đổi feature trong suốt Stage 1b. Bất kỳ thay đổi nào cũng tạo ra một phiên bản Stage mới, và dữ liệu của hai phiên bản **không bao giờ gộp chung**.

**Ngưỡng mẫu của Stage 1b** (chốt hướng (b), 2026-12-17):

| Tiêu chí | Quyết định |
|---|---|
| Tín hiệu LONG hợp lệ của baseline | **≥ 50**: cổng thu thập chính |
| Quyết định AI | Bắt buộc có cho **mọi** tín hiệu (PASS hoặc VETO) |
| Kết quả giả định | Đầy đủ cho mọi tín hiệu, cùng giả định execution, phí, slippage và thoát lệnh |
| Số lệnh VETO | **Không có ngưỡng tối thiểu.** Báo số thực tế và tỷ lệ VETO kèm khoảng tin cậy 95% |
| Hiệu quả AI | Đánh giá riêng; **không** mặc định là AI có ích |

**Lý do bỏ ngưỡng ≥ 20 VETO:** với tỷ lệ VETO lịch sử khoảng 5,7%, 50 tín hiệu chỉ kỳ vọng có khoảng 2,85 lệnh VETO. Đòi 20 VETO trong 50 tín hiệu tương đương tỷ lệ 40%, hoàn toàn không khớp với dữ liệu lịch sử. **Không kéo dài Stage chỉ để đủ một số VETO tùy ý.**

**Lịch sử quyết định:** v1.4 nêu 3 hướng: (a) giữ ≥ 20 VETO, (b) lấy ≥ 50 tín hiệu làm cổng chính, (c) gộp với OOS lịch sử. Chủ repo chọn **(b)** ngày 2026-12-17, **trước** khi Stage 1b có tín hiệu nào (lúc đó có 0 bản ghi SIGNAL kể từ T0).

**Cách đọc kết quả** (đã định nghĩa trước, không đổi sau khi xem số liệu):

| Trường hợp | Điều kiện | Kết luận |
|---|---|---|
| **A: AI có ích** | Có đủ VETO để phân tích; nhóm VETO có kết quả giả định kém hơn nhóm PASS; khoảng tin cậy 95% của Net Economic Edge **nằm hẳn trên 0** | Có thể xem xét AI đạt yêu cầu |
| **B: chưa kết luận được** | Đủ 50 LONG nhưng rất ít hoặc không có VETO, **hoặc** khoảng tin cậy của Net Economic Edge chứa 0 | Stage 1b đạt ngưỡng thu thập, nhưng **hiệu quả AI chưa được chứng minh** |
| **C: AI có hại** | Nhóm VETO có kết quả tốt (AI đang chặn lệnh thắng); Net Economic Edge âm | **Không đạt**, cần nghiên cứu lại |

- **0 VETO thì không được tuyên bố AI có ích**, kể cả khi không có lệnh xấu nào lọt qua.
- Đủ 50 tín hiệu chỉ là đủ dữ liệu, **không phải** bằng chứng AI hiệu quả.
- **Không** đổi threshold, model hay feature sau khi đã xem kết quả.
- Nếu là trường hợp B, đó vẫn là một phát hiện có giá trị: hoặc Donchian đã đủ tốt, hoặc model Ridge hiện tại chưa tạo thêm lợi thế kinh tế.

**Các chỉ số báo cáo:**

| Chỉ số | Mục đích |
|---|---|
| Baseline expectancy (R) | Hiệu quả chiến lược khi chưa có AI |
| PASS expectancy | Hiệu quả của các lệnh AI cho qua |
| VETO counterfactual expectancy | Hiệu quả giả định của các lệnh bị chặn |
| Net Economic Edge | Giá trị kinh tế AI tạo thêm: `Σ PnL(PASS) − Σ PnL(baseline)` = avoided loss − opportunity cost |
| Tỷ lệ VETO | Tần suất AI chặn lệnh, kèm khoảng tin cậy Wilson 95% |
| Các chỉ số ở mục 6 của `AI_FILTER_RESEARCH_FREEZE_v1.md` | Filter precision, tail preservation, counterfactual efficiency, veto value ratio, phân tích theo regime |

**Khoảng tin cậy:** tín hiệu liên tiếp trên cùng một coin có thể phụ thuộc nhau, nên **không** giả định các lệnh độc lập. Dùng **block bootstrap theo tháng dương lịch** (mỗi block gồm mọi tín hiệu có `signal_time` trong cùng tháng, của cả 4 coin), 10.000 lần lấy mẫu, khoảng phân vị 95%. Báo kèm bootstrap thường (theo từng lệnh) để so sánh; khi hai cách khác nhau, lấy kết quả của block bootstrap.

Kiểm tra trước khi kích hoạt: chạy lại quy trình trên dữ liệu 4h thật từ 2026-06-10 đến 2026-12-17, trong thư mục tạm, không tính vào mẫu. Kết quả: **31 tín hiệu LONG, 31 PASS / 0 VETO**. Thực tế còn hiếm VETO hơn con số 5,7% trong tài liệu.

**Kích hoạt:** 2026-12-17 14:35 UTC, T0 là cây nến 2026-12-17 12:00 UTC, launchd label `com.cryptobeai.stage1b`.

**Bảo mật: secret bị lộ trong commit `aa97302`**

Kiểm tra lịch sử git ngày 2026-12-17 (chỉ so tên biến, không in giá trị):
- File `.env` bị commit trong `aa97302` chứa `OPENAI_API_KEY`, `MONGO_URL`, `COINGECKO_API_KEY`, `TAAPI_API_KEY`, `IOINTELLIGENCE_API_KEY`, `SESSION_SECRET`.
- **Không có Binance API key nào.** Các dòng `BINANCE_API_KEY` / `BINANCE_API_SECRET` từng xuất hiện trong lịch sử đều để trống (`.env.example`, commit `ccdedc8`).
- Không secret nào trong số đó còn được dùng trong `.env` hiện tại, nên thu hồi chúng không làm gián đoạn bot.

**Việc cần làm ngay:** thu hồi hoặc đổi các secret trên ở từng nhà cung cấp: OpenAI, MongoDB (đổi mật khẩu user DB), CoinGecko, TAAPI, IO Intelligence. Không dùng lại các secret này ở bất kỳ môi trường nào. Lịch sử git công khai vẫn giữ bản lộ, nên thu hồi là bắt buộc, không thể chỉ xóa khỏi repo.
