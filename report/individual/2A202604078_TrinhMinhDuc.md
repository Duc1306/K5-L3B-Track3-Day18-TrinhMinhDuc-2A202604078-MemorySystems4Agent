# Báo cáo cá nhân — Day18 Track3: Memory Systems for AI Agent

## Thông tin và cách tái hiện

- Họ và tên: Trịnh Minh Đức
- MSSV: 2A202604078
- Link repo: https://github.com/Duc1306/K5-L3B-Track3-Day18-TrinhMinhDuc-2A202604078-MemorySystems4Agent
- Commit code đã chạy: `77f6904fb63f8ddfe98c809866d38edf90e57b14` (code + log trong `lab/results/`; commit sau đó chỉ điền hash này vào báo cáo)
- Môi trường: Python 3.12.10, Windows 11, chạy offline (`LAB_FORCE_OFFLINE` do `test_lab.py` đặt, benchmark dùng `force_offline=True`).
- Lệnh (từ root repo):

```bash
python -m pip install -r lab/config/requirements.txt
python lab/tools/check_frozen.py
python lab/tools/test_lab.py lab/tests/autograder -q   # log: lab/results/pytest-core.txt
python lab/tools/test_lab.py lab/tests/student -q      # log: lab/results/pytest-student.txt
python lab/src/benchmark.py                            # log: lab/results/benchmark.txt
```

## Thiết kế CP1–CP3

**Ba lớp memory tách riêng.**

| Lớp | Nơi lưu | Phạm vi | Code |
|---|---|---|---|
| Short-term (recent) | `CompactMemoryManager.state[key]["messages"]` trên RAM | một thread | `CompactMemoryManager.append` |
| Summary | `state[key]["summary"]` (fact + từ khoá/số liệu + ghi chú ngắn) | một thread | `_SummaryState.fold`, `_SummaryState.render` |
| Persistent | `<state_dir>/profiles/<user_id>/User.md` | một user, qua mọi thread/instance | `UserProfileStore` |

Baseline chỉ có lớp đầu (lịch sử đầy đủ của thread, không compact). Advanced có cả ba.

**Estimator** (`estimate_tokens`): chuẩn hoá NFC + gộp khoảng trắng, rỗng → 0, còn lại `ceil(len/4)` (tối thiểu 1). Hai agent, compact manager và benchmark đều gọi đúng hàm này.

**Hồ sơ `User.md`.** Mỗi fact là một dòng `- key: value` dưới tiêu đề `# User Profile`, key theo `PROFILE_FIELDS`. `upsert_facts` chỉ sửa dòng fact tương ứng và giữ nguyên nội dung tự do khác trong file. Field đơn (`name`, `location`, `profession`, `favorite_*`, `pet`) bị ghi đè khi có giá trị mới (correction); `response_style` và `interests` được gộp dạng danh sách có giới hạn (6/8 mục). File được ghi bằng bytes UTF-8 để trên Windows `\n` không thành `\r\n` và `file_size` khớp nội dung.

**Bảo vệ đường dẫn.** `path_for` chỉ chấp nhận ID khớp `[\w-][\w.-]{0,127}` và không chứa `..`, sau đó kiểm tra `resolve()` nằm trong `root_dir`. Mình chọn *từ chối* (`ValueError`) thay vì slugify vì slugify có thể ánh xạ hai user khác nhau (`a/b`, `a_b`) về cùng một file.

**Trích fact và xử lý correction/nhiễu** (`extract_profile_updates`):

1. Tách câu bằng `split_sentences`; bỏ câu hỏi (`?` hoặc từ nghi vấn cuối câu như *gì, đâu, không*). Câu điều kiện ("Nếu…") không được cập nhật tên/nơi ở/nghề.
2. Với nơi ở và nghề, tìm mọi ứng viên trong câu (địa danh qua `find_known_locations` + tên riêng viết hoa sau "ở"; chức danh như *… engineer*, *data analyst*, *kỹ sư…*). Mỗi ứng viên xét đoạn văn ngay trước nó trong cùng mệnh đề:
   - phải có từ gợi ý ngay trước (*ở, sống, sang, chuyển, nơi ở… là* / *làm, là, nghề, sang, qua*); câu có động từ dời chỗ (*dọn, chuyển*) nhận thêm *vào, ra, qua, đến, tới* ("dọn từ Hà Nội vào Sài Gòn" → Sài Gòn);
   - bị loại nếu có dấu hiệu cũ hoặc nhiễu (*không còn, không làm, không ở, chứ không, lúc đầu, trước đó, nhắc, đùa, họp, công tác, du lịch…*, hoặc kết thúc bằng *từ*), hoặc theo sau là *chỉ là, nữa, cũ, đi họp*.
   - Giá trị hợp lệ cuối cùng trong câu thắng → "từ Huế sang Đà Nẵng" cho Đà Nẵng.
3. Tên lấy từ "mình tên là / tên tôi là" và "tôi là X" (chỉ khi X là cụm viết hoa đứng cuối mệnh đề, không phải địa danh, nên "mình là backend engineer" là nghề chứ không phải tên). Đồ uống/món ăn nhận "… yêu thích là", "… mình thích nhất là", "mê nhất món …"; thú cưng từ "nuôi…". Interests giữ các mục kỹ thuật trong câu "thích/quan tâm…".
4. Style lấy theo đặc trưng (*ngắn gọn, N bullet, ví dụ thực tế/thực chiến, trade-off, dạng đoạn văn…*). Đặc trưng nằm trong mệnh đề có *không cần, đừng, bỏ, thôi…* thành yêu cầu bỏ (`-bullet`); `merge_profile_facts` xoá mục đó (và "3 bullet") khỏi hồ sơ thay vì cộng thêm.

**Compact** (`CompactMemoryManager.append`): sau khi thêm message, nếu `token(summary) + token(messages) > threshold_tokens` và còn nhiều hơn `keep_messages` message, toàn bộ phần cũ được gộp vào summary, giữ nguyên chính xác `keep_messages` message cuối và tăng `compactions` đúng một lần. Summary gồm ba phần, phần nào cũng có giới hạn: *Facts* kế thừa fact của summary trước (`merge_profile_facts`) nên fact ở lượt đầu không mất sau nhiều lần compact; *Keywords* giữ tối đa 20 thực thể/số liệu gần nhất (vd. "Artemis III", "X-59", "Mach 1.1", "năm 2026", "80 phần trăm") để chi tiết không mất theo câu bị cắt; *Earlier* giữ câu đầu (≤ 60 ký tự) của 6 message user gần nhất.

**Advanced** (`AdvancedAgent._reply_offline`): trích fact → `upsert_facts` → append user → đo prompt = `User.md` + summary + recent (message hiện tại nằm trong recent nên chỉ đếm một lần) → response từ fact trong `User.md` → append assistant → cộng counter. Compact memory dùng khoá `user_id::thread_id` để hai user có cùng tên thread không thấy lịch sử của nhau; counter vẫn theo `thread_id` như interface.

**Response offline** (`compose_offline_reply`, dùng chung hai agent): nếu là câu hỏi/yêu cầu nhắc lại, xác định field được hỏi bằng từ khoá và chỉ trả giá trị *hiện tại* của field đó; field chưa biết thì nói "chưa có thông tin". Dùng chung hàm để hai agent chỉ khác nhau ở phạm vi nhớ.

## Hai bảng benchmark CP4

Nguồn: [`lab/results/benchmark.txt`](../../lab/results/benchmark.txt) (offline, threshold 600 token, keep 4 message).

**Standard** (10 conversation, 101 lượt, 14 câu recall)

| Agent | Agent tokens only | Prompt tokens processed | Cross-session recall | Response quality | Memory growth (bytes) | Compactions |
|---|---:|---:|---:|---:|---:|---:|
| Baseline | 2517 | 11016 | 0.000 | 1.000 | 0 | 0 |
| Advanced | 2674 | 18972 | 1.000 | 5.000 | 362 | 0 |

**Long-Context Stress** (1 conversation, 16 lượt, 3 câu recall)

| Agent | Agent tokens only | Prompt tokens processed | Cross-session recall | Response quality | Memory growth (bytes) | Compactions |
|---|---:|---:|---:|---:|---:|---:|
| Baseline | 2709 | 22369 | 0.000 | 1.000 | 0 | 0 |
| Advanced | 2770 | 8458 | 1.000 | 5.000 | 255 | 12 |

**Định nghĩa phép đo.**

- *Recall*: chuẩn hoá NFC + `casefold()` cả response và chuỗi kỳ vọng; đủ mọi chuỗi = 1, một phần = 0.5, không có hoặc expected rỗng = 0; lấy trung bình theo câu recall.
- *Response quality* (0–5): `3 × tỉ lệ chuỗi kỳ vọng xuất hiện + 1 (response khác rỗng và ≤ 80 token) + 1 (response không phải câu "chưa có thông tin/không biết")`; response rỗng = 0. Đây là heuristic chuỗi, không phải đánh giá ngữ nghĩa của LLM thật.
- *Agent tokens only*: tổng `estimate(user) + estimate(response)` của mọi lượt, gồm lượt recall.
- *Prompt tokens processed*: tổng context mỗi lượt (Baseline: toàn bộ lịch sử thread; Advanced: `User.md` + summary + recent).
- *Memory growth*: tổng `file_size` hồ sơ các user của suite sau trừ trước. *Compactions*: tổng trên mọi training + recall thread.

**Giao thức và state sạch.** Mỗi conversation nạp vào một training thread riêng, ngay sau đó mỗi câu recall dùng một thread mới. Hồ sơ được giữ giữa các conversation trong cùng suite. Mỗi (suite, agent) chạy trong `tempfile.TemporaryDirectory` riêng qua `dataclasses.replace(config, state_dir=...)`, nên không dùng lại `state/` của lần trước. `expected_contains` chỉ đi vào hàm chấm. Chạy `benchmark.py` lần hai rồi `diff` với log: giống hệt từng byte.

## Phân tích và test CP5

**Recall qua instance mới.** Baseline có recall 0 vì mỗi câu recall nằm ở thread mới, không có lịch sử. Advanced đạt 1.0 vì fact nằm trong `User.md` trên đĩa; test tạo `AdvancedAgent` mới rồi hỏi ở thread mới vẫn trả đúng. Mình đối chiếu thêm từng response chứ không chỉ nhìn điểm: sau correction, Advanced trả "MLOps engineer" (không kèm "backend engineer") và ở Stress trả "Đà Nẵng" mà không có Huế/Hà Nội/product manager.

**Vì sao Advanced tốn prompt hơn ở Standard (18972 vs 11016).** Các thread Standard ngắn (10 lượt), chưa lần nào vượt 600 token nên không compact. Trong khi đó mỗi lượt Advanced đều mang `User.md` (~90 token khi đầy) — chi phí cố định cho persistent memory. Ở hội thoại ngắn, lịch sử Baseline còn nhỏ hơn chi phí này.

**Compact ở thread dài.** Ở Stress mỗi lượt rất dài: Baseline cộng dồn cả lịch sử nên prompt tăng gần bậc hai theo số lượt (22369). Advanced compact 12 lần, summary bị chặn kích thước (fact + ≤ 20 từ khoá + ≤ 6 ghi chú), nên prompt mỗi lượt gần như hằng số và tổng chỉ còn khoảng 38% Baseline (8458). Agent tokens only gần bằng nhau vì hai agent nhận cùng input và response đều ngắn.

Đối chứng trước/sau đợt cải thiện thêm *Keywords* và mẫu trích fact (cùng dataset, cùng ngưỡng): compaction 9 → 12 và prompt 8645 → 8458. Summary dài hơn (cuối stress ~195 token) nên context chạm ngưỡng sớm hơn, compact thường hơn và giữ ít message cũ hơn; tổng prompt vì thế không tăng mà còn giảm nhẹ, đổi lại summary giữ được các mốc tin tức.

**Memory growth.** 362 byte cho 10 phiên Standard, 255 byte cho Stress: hồ sơ có cấu trúc tăng theo số fact, không theo số lượt. Rủi ro còn lại: danh sách `interests/response_style` có thể chứa mục kém giá trị (vd. "benchmark memory", "markdown"); mình chặn bằng giới hạn số mục nhưng chưa có cơ chế decay.

**Giới hạn.**

- Trích fact bằng luật: cách nói nằm ngoài mẫu (vd. "quê mình ở…", nghề tiếng Việt không có trong danh sách, địa danh không có trong `KNOWN_LOCATIONS` và không đứng sau "ở") có thể bị bỏ sót; một fact sai được ghi sẽ tồn tại cho tới khi có correction.
- Style chỉ bỏ được các đặc trưng đã biết; yêu cầu style tự do ("viết như kể chuyện") không được hiểu.
- Summary giữ từ khoá và số liệu nhưng không giữ quan hệ giữa chúng ("80 phần trăm" của tin nào); với 20 từ khoá, mốc cũ nhất vẫn có thể bị đẩy ra.
- Recall so khớp chuỗi: response liệt kê cả giá trị cũ lẫn mới vẫn được điểm; heuristic quality không đo tính đúng nghĩa và chấm câu trả lời trung thực "chưa có thông tin" thấp (Baseline = 1.0).
- Token là ước lượng `len/4`, không phải số token tokenizer hay hoá đơn API.
- Trên Windows, ID chỉ khác hoa/thường (`An`, `an`) trỏ cùng thư mục.

**Bốn test cá nhân** ([`lab/tests/student/test_agents.py`](../../lab/tests/student/test_agents.py); log [`pytest-student.txt`](../../lab/results/pytest-student.txt): 18 passed gồm cả file bổ sung bên dưới). Tất cả dùng tên/địa danh/nghề ngoài dataset (Bảo Châu, Cần Thơ → Đà Lạt, data analyst, Quy Nhơn…):

1. `test_user_markdown_read_write_edit`: edit chỉ thay lần đầu, chuỗi không có trả `False` và không đổi file, `file_size` theo byte UTF-8, `upsert_facts` thay dòng fact khi correction mà giữ nội dung tự do, hai user không lẫn, ID `../`, `..\`, `C:/`, `a/b` bị từ chối.
2. `test_compact_trigger`: thread ngắn không compact; thread dài compact ≥ 2 lần, giữ đúng 2 message cuối, summary vẫn có tên + nơi ở từ message đầu và ngắn hơn phần bị thay; thread khác không bị ảnh hưởng.
3. `test_cross_session_recall`: correction + chuyến công tác + câu hỏi chứa địa danh cũ; instance mới ở thread mới trả "Đà Lạt", "data analyst" và không có "Cần Thơ", "Hà Nội" hay fact của user khác; Baseline nhớ trong thread cũ, quên ở thread mới.
4. `test_compact_reduces_prompt_load_on_long_thread`: prompt Advanced < 1/2 Baseline, prompt mỗi lượt của Advanced không phình, và fact ở lượt đầu vẫn trả lời được sau nhiều lần compact.

**Ca ngoài dataset** ([`lab/tests/student/test_extraction_variants.py`](../../lab/tests/student/test_extraction_variants.py), 14 test): các cách nói khác ("Tôi là Hoàng Nam", "dọn từ Hà Nội vào Sài Gòn", "không làm data analyst nữa mà chuyển qua product designer", "thích nhất là trà đào", "mê nhất món phở bò"); các câu không được tạo fact danh tính ("Mình không ở Hà Nội", "bay ra Đà Nẵng dự hội thảo", "du lịch ở Đà Lạt", câu hỏi); "không cần bullet nữa" xoá bullet khỏi hồ sơ qua agent mới; summary giữ "Orion II", "Mach 2.3", "năm 2031", "35 phần trăm" mà vẫn ngắn hơn 1/4 phần lịch sử bị thay.

Để kiểm chứng test bắt được lỗi, mình cố ý cài lỗi vào code rồi chạy lại test cá nhân (sau đó khôi phục file). Đợt 1 (6 lỗi): edit thay mọi lần xuất hiện, summary không kế thừa fact, tắt xử lý correction, Advanced không ghi `User.md`, không bao giờ compact, bỏ chặn đường dẫn. Đợt 2 (5 lỗi): bỏ mẫu "tôi là X", bỏ gợi ý dọn/chuyển, bỏ phủ định style, summary bỏ từ khoá, bỏ phủ định "không làm/không ở". Cả 11 lỗi đều làm ít nhất một test fail.

**Lỗi tìm được và cách sửa.** Khi chạy trích fact qua toàn bộ dataset, conv-01 "Mình ở Đà Nẵng và đang làm backend engineer cho startup AI." không tạo fact nào. Nguyên nhân: regex nhận diện câu hỏi dùng `IGNORECASE`, nên "AI." cuối câu khớp với từ nghi vấn "ai" và cả câu bị bỏ. Sửa: bỏ `IGNORECASE` ở `_QUESTION_END` (từ nghi vấn thật viết thường). Cùng lần chạy đó, "là phần sinh viên học được…" bị lấy thành nghề "sinh viên"; sửa bằng cách yêu cầu từ gợi ý (*làm/là/nghề/sang*) đứng *ngay trước* chức danh. Kiểm lại: chạy lại dump, hồ sơ sau conv-01 có `location: Đà Nẵng`, `profession: backend engineer`; sau conv-10 nghề là "MLOps engineer".

Lỗi thứ hai tìm được khi thử 17 câu diễn đạt khác dataset: "Không cần bullet nữa, cứ trả lời dạng đoạn văn." lại *thêm* "bullet" vào style, tức ghi ngược ý người dùng; ngoài ra 4 câu khác không ra fact. Sửa bằng đánh dấu yêu cầu bỏ (`-bullet`) và các mẫu câu ở mục thiết kế. Khi chạy lại trên dataset, hồ sơ stress bất ngờ có "dạng đoạn văn" vì câu "…kéo nguyên si tất cả đoạn văn cũ"; mình siết mẫu thành "dạng/thành/bằng/kiểu đoạn văn". Bằng chứng: hồ sơ cuối của cả hai suite giống trước khi sửa (trừ "không lan man" nhờ nhận thêm "đừng lan man"), recall vẫn 1.0, và các ca trên nằm trong `test_extraction_variants.py`.

Log core: [`pytest-core.txt`](../../lab/results/pytest-core.txt) — 27 passed. `python lab/tools/test_lab.py -q` — 65 passed. `check_frozen.py` — 39/39 OK.

## Bonus và tự đánh giá

Không thực hiện bonus (B1 confidence threshold, B2 memory decay, B3 live mode); `_maybe_build_langchain_agent` giữ nguyên `NotImplementedError`.

Tự đánh giá (tham khảo, TA chấm cuối cùng):

| Mã | Điểm tối đa | Tự chấm | Ghi chú |
|---|---:|---:|---|
| C1 | 5 | 5 | estimator chung cho mọi nơi |
| C2 | 10 | 10 | CRUD, từ chối ID không an toàn |
| C3 | 15 | 15 | summary bị chặn, kế thừa fact, giữ từ khoá/số liệu |
| C4 | 10 | 10 | |
| C5 | 15 | 15 | |
| C6 | 10 | 9 | correction/nhiễu theo luật, đã thử thêm cách diễn đạt ngoài dataset; vẫn còn giới hạn |
| C7 | 10 | 9 | quality là heuristic chuỗi |
| C8 | 10 | 10 | |
| C9 | 5 | 5 | 4 test cốt lõi + 14 ca ngoài dataset, đã kiểm bằng mutation |
| C10 | 10 | 9 | |
| **Tổng** | **100** | **97** | Bonus: 0/10 |

## AI, tài liệu tham khảo và khó khăn

- **Công cụ AI:** Claude Code (model Claude Opus 5.5), chạy trong VS Code trên repo này.
- **Phần AI làm:** đọc đề và hợp đồng; viết toàn bộ code trong `memory_store.py`, `agent_baseline.py`, `agent_advanced.py`, `benchmark.py`; viết `test_agents.py` và `test_extraction_variants.py`; chạy autograder, test cá nhân, benchmark, mutation test và lưu log trong `lab/results/`; viết bản nháp báo cáo này và thực hiện commit theo yêu cầu của mình.
- **Phần mình làm:** giao việc theo từng checkpoint (CP1 → CP5) và quyết định thứ tự; yêu cầu AI kiểm tra lại CP1 trước khi sang CP2; sau khi có bản 96/100, hỏi tiếp còn cải thiện được gì và chọn làm hai hướng (trích fact với cách diễn đạt khác dataset, summary giữ từ khoá/số liệu) thay vì làm bonus; sửa họ tên trong báo cáo; yêu cầu điền commit và khai báo AI.
- Mình chịu trách nhiệm giải thích code nộp; các quyết định thiết kế chính được ghi ở mục "Thiết kế CP1–CP3" và lỗi đã sửa ở mục CP5.
- **Cách kiểm chứng:** autograder, test cá nhân, chạy benchmark hai lần và so sánh byte, dump fact theo từng conversation, mutation test (mục CP5).
- **Tài liệu:** đề bài trong `docs/` (`contracts.md`, `CHECKPOINTS.md`, `student_guide.md`, `RUBRIC.md`), helper `vi_text.py`.
- **Khó khăn:** tiếng Việt khiến regex dễ nhầm (từ viết tắt "AI" và đại từ "ai"; "giải thích" chứa "thích"); phân biệt nơi ở với nơi đi họp và nghề thật với câu đùa cần xét vị trí từ phủ định trong mệnh đề chứ không chỉ cả câu; cân bằng giữa summary đủ ngắn để giảm prompt và đủ thông tin để không mất fact.
