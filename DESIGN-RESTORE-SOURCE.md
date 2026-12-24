# Thiết kế: dựng lại VM nguồn sau khi nguồn bị xóa (A, B) + sửa thứ tự NIC

Trạng thái: **đã code, có Web UI, test trên lab** (CLI + 14 case bấm nút trên UI thật), xem
[TEST-REPORT-RESTORE-SOURCE.md](TEST-REPORT-RESTORE-SOURCE.md). Nhánh `feature/restore-source`. Nền: 1.2.4.

Tài liệu này mô tả hai lệnh mới (`restore-source`, `failback`) và một sửa lỗi trong đường
`migrate` đang có (thứ tự NIC). Quy ước ký hiệu bất biến theo [DESIGN.md](DESIGN.md).

## 1. Vấn đề

`rollback` hôm nay **cố tình từ chối** khi VM nguồn đã biến mất.
[`require_source()`](migratetool/rollback.py) đọc nguồn trước khi xóa bất cứ thứ gì ở đích; nếu
nguồn `GONE` thì dừng với thông điệp "đích có thể là bản sao duy nhất còn lại". Guard này sinh ra
sau review P1 (split-brain, 23/11) và **không được nới**: nới nó là mở lại đúng cái hố cũ.

Cái còn thiếu là đường đi tiếp sau khi guard đó đã dừng đúng: operator muốn **dựng lại nguồn**,
chứ không phải muốn `rollback` xóa đích.

| Ca | VM nguồn | Volume nguồn | Việc phải làm | Có ghi vào nguồn? |
|---|---|---|---|---|
| **A** | đã xóa | **còn** | Dựng lại VM từ state, gắn volume cũ vào | Không |
| **B** | đã xóa | **mất** | Tạo volume mới ở nguồn + copy ngược đích→nguồn + dựng VM | Có, chỉ volume do lệnh tự tạo |
| ~~C~~ | ~~còn~~ | ~~còn~~ | ~~Ghi đè volume nguồn đang sống~~ | **LOẠI KHỎI PHẠM VI** |

Ca C bị loại: nó ghi đè dữ liệu đang sống trên LUN production, không hoàn tác được, và không có
bất biến nào chặn được một lỗi map volume. Nếu sau này cần, phải có thiết kế riêng.

## 2. Thứ tự NIC: lỗi đã đo được

[DESIGN.md mục 9](DESIGN.md) từ trước đã ghi thứ tự NIC ở đích "theo `port list --server`, Neutron
không bảo đảm trùng thứ tự ở nguồn". Đo thật trên lab nguồn (23/12) cho thấy **nặng hơn thế**:
`port list --server` trả về **sắp theo port ID tăng dần**, hoàn toàn không liên quan tới thứ tự NIC.

Cách đo: tạo port với thứ tự tạo và thứ tự ID có chủ đích, boot VM với `--port` theo thứ tự biết
trước, rồi đối chiếu ba nguồn. Sự thật lấy từ `virsh dumpxml` trên compute (slot PCI `0x03` là NIC
thứ nhất của guest).

| Phép đo | Thứ tự gắn | libvirt (sự thật) | `port list --server` | `server show -c addresses` |
|---|---|---|---|---|
| 1 — hai mạng | vlan121, vlan120 | vlan121, vlan120 | ĐÚNG | ĐÚNG |
| 2 — ID đảo | vlan121, vlan120 | vlan121, vlan120 | **SAI** | ĐÚNG |
| 3 — mạng đảo | vlan120, vlan121 | vlan120, vlan121 | **SAI** | ĐÚNG |
| 4 — hai NIC cùng mạng | .67, .71 | .67, .71 | **SAI** | ĐÚNG |

`port list --server` sai 3/4; lần đúng duy nhất là trùng hợp vì ID tình cờ đã đúng thứ tự.
`server show -c addresses` đúng 4/4, kể cả ca khó nhất là hai NIC trên cùng một mạng.

Lý do: Nova dựng `addresses` từ `instance_info_cache.network_info`, vốn là một **danh sách có thứ
tự** đúng theo thứ tự NIC gắn vào máy ảo. Neutron `port list` thì chỉ là truy vấn DB có lọc
`device_id`, không mang ngữ nghĩa thứ tự.

### 2.1 Cách sửa (áp dụng cho cả `migrate` lẫn hai lệnh mới)

Hàm mới `nic_order(r, sid, port_ids)` trong `vmdef.py`, trả về danh sách port ID theo thứ tự NIC thật:

1. Đọc `server show <sid> -f json -c addresses` → dict `network → [ip, ...]`, giữ nguyên thứ tự khóa.
2. Dựng bảng tra `ip → port_id` từ `fixed_ips` của từng port trong `port-ids.json`.
3. Duyệt `addresses` theo thứ tự: mỗi IP tra ra port, port nào chưa có thì nối vào kết quả.
   - IP **không tra được về port nào của VM này** → bỏ qua, không phải lỗi. Lý do thường gặp nhất ở môi trường
     có router là floating IP (Nova liệt kê chung vào `addresses`); lab VLAN thuần của ta không có FIP nào, nhưng
     quy tắc vẫn là "không map được thì không xếp", chứ không đoán.
   - Port đã có trong kết quả (IPv4 + IPv6 cùng một port) → bỏ qua.
4. Port nào trong `port-ids.json` mà không IP nào chạm tới (port không có fixed IP) → nối vào cuối
   kèm `WARN`.
5. Nếu bước 1 thất bại hoặc `addresses` rỗng → dùng nguyên thứ tự `port list --server` như hôm nay,
   kèm `WARN` nêu rõ thứ tự NIC có thể đảo.

`vmdef.export_definition()` sắp lại **cả `port-ids.json` lẫn `ports.json`** theo kết quả này, nhưng **sau khi**
đã đọc xong mọi thứ: vòng lặp `port show` / `network show` / `subnet show` giữ nguyên trình tự gọi API như cũ,
chỉ kết quả cuối mới được sắp lại. (Bản đầu pre-fetch `port show` lên trước và làm rớt 101 case parity vì đổi
thứ tự lệnh gọi — xem test report mục 7.)
Mọi chỗ khác không đổi vì giao ước "`ports.json[i]` khớp `port-ids.json[i]`" được giữ nguyên;
`create_destination()` vốn đã gắn NIC theo đúng thứ tự `ports.json`.

Ghi thêm một file state `nic-order` nêu nguồn thứ tự đã dùng (`addresses` hoặc `fallback`) để test
và điều tra sau này đọc được.

**T-NIC (bất biến mới):** thứ tự NIC ở đích bằng thứ tự NIC ở nguồn, trừ khi `nic-order` ghi
`fallback`. Canary kiểm `ip -o link` theo MAC, không theo tên interface.

## 3. Lệnh `restore-source` (ca A)

```
migrate restore-source <vm> [--dry-run]
```

Dựng lại VM nguồn từ state, dùng **chính những volume nguồn còn sót lại**. Không copy dữ liệu, không
ghi một byte nào vào volume. Không chạm tới đích.

### 3.1 Điều kiện vào (kiểm hết rồi mới làm gì)

| # | Kiểm | Không đạt thì |
|---|---|---|
| R1 | State tồn tại, có `server.json` + `volumes.json` + `port-ids.json` | Die |
| R2 | VM nguồn `GONE` theo `object_status()` | Die — nguồn còn thì đây không phải ca A, dùng `rollback` |
| R3 | **Mọi** volume trong `volumes.json` còn ở nguồn | Die, nêu volume nào mất → đó là ca B |
| R4 | Mọi volume đó ở trạng thái `available` | Die, nêu volume nào `in-use` và đang gắn vào đâu |
| R5 | Flavor trong `server.json` còn tồn tại ở nguồn | Die, gợi ý `--flavor` |
| R6 | Chưa có VM nào trùng tên trong project nguồn | Die — tránh dựng ra bản sao thứ hai |

R3/R4 cùng nhau là bất biến quan trọng nhất của lệnh này: **chỉ gắn volume đang rảnh**. Một volume
`in-use` nghĩa là có VM khác đang dùng nó; gắn tiếp là hỏng dữ liệu.

### 3.2 Các bước

1. Dựng lại port: với mỗi mục `port-ids.json` (đã theo thứ tự NIC đúng ở mục 2):
   - Port còn tồn tại và `device_id` rỗng → dùng lại.
   - Port còn tồn tại nhưng đang gắn vào VM khác → Die.
   - Port đã mất (Nova xóa port do chính nó tạo khi xóa VM) → tạo lại từ `ports.json[i]` bằng
     `--mac-address` + `--fixed-ip` + security group + port fidelity. Tái dùng
     [`_reserve_port()`](migratetool/server.py), chỉ đổi phần đặt tên.
2. `server create` một lượt: `--port` theo thứ tự trên, `--volume` cho volume boot
   (`/dev/vda`/`/dev/sda` trong `attachments.json`), `--block-device … boot_index=-1` cho volume dữ
   liệu, giữ nguyên `device_name`. Kèm flavor, AZ, key, server group, metadata, tags như
   `create_destination()` đang làm.
3. Chờ `ACTIVE` (hoặc giữ `SHUTOFF` nếu `server.json` ghi `SHUTOFF`, theo A14 của rollback).
4. Gắn lại floating IP đã ghi trong `ports.json` — tái dùng `reassociate_floating_ips()`.
5. Ghi `restored-source-id`, in tóm tắt, **không** `st.retire()`.

Không retire state là có chủ ý: đích vẫn còn nguyên, nên state vẫn là bản ghi sống của một cuộc
migration chưa kết thúc. Operator tự quyết sau đó giữ đích hay xóa đích.

### 3.3 Điều lệnh này KHÔNG làm

- Không xóa, không dừng, không chạm vào VM/volume ở đích. Muốn bỏ đích thì chạy `rollback` **sau**
  khi `restore-source` xong (lúc đó nguồn đã tồn tại lại nên guard A20 cho qua).
- Không đưa dữ liệu mới từ đích về. Volume nguồn đóng băng ở thời điểm `t-stop`: mọi thay đổi VM
  đích ghi sau cutover **không** có trong bản dựng lại. Lệnh in rõ `t-stop` và số ngày đã trôi qua
  trước khi hỏi xác nhận.

## 4. Lệnh `failback` (ca B)

```
migrate failback <vm> [--volume-type <type>] [--verify readback|full|none] [--dry-run]
```

Volume nguồn đã mất. Phải tạo volume mới ở nguồn rồi copy ngược từ đích về, sau đó dựng VM.

### 4.1 Bất biến an toàn

**T-WRITE:** `failback` chỉ ghi vào volume **do chính nó vừa tạo** trong lần chạy này, ID được ghi
vào state `failback-volumes` ngay sau khi tạo và trước khi mở thiết bị. Trước mỗi lần ghi, volume
đích của phép ghi phải có mặt trong danh sách đó, nếu không thì Die.

Bất biến này giữ nguyên lời hứa cũ "`migrate` không bao giờ ghi đè volume nguồn có sẵn", đồng thời
làm ca C **không thể xảy ra do nhầm lẫn**, chứ không chỉ là "chưa làm".

Chốt chặn ở tầng dưới: `brick.attach()` vốn gắn volume **read-only hai lớp** (`attachments.create(mode="ro")` và
`blockdev --setro`). `failback` phải dùng action riêng **`attach-rw`** mới ghi được. Không có đường nào từ
`migrate`, `plan`, `volume` hay `rollback` gọi tới action đó.

Thêm: volume mới tạo phải `available` và `attachments` rỗng ngay trước khi attach; kích thước phải
đúng bằng `volumes.json` ghi; sau attach, kích thước thiết bị block phải khớp kích thước volume
(brick đã kiểm sẵn), lệch thì bỏ và Die.

### 4.2 Các bước

1. Điều kiện vào như R1/R2/R5/R6, nhưng R3 đảo chiều: volume nguồn **phải mất**. Volume nào còn thì
   nêu ra và yêu cầu dùng `restore-source` cho phần đó (ca lai, xem 4.4).
2. Kiểm phía đích: mọi volume trong `volume-map` còn tồn tại và đọc được, VM đích **phải SHUTOFF**
   — copy từ một volume đang được ghi là chép ra ảnh rách.
3. Với mỗi volume nguồn đã mất:
   - Tạo volume mới ở nguồn, đúng `size`, `name`, `volume_type` (ghi đè bằng `--volume-type`), ghi ID
     vào `failback-volumes`.
   - Attach vào mig-host bằng os-brick (đường có sẵn trong `brick.py`).
   - `qemu-img convert -f raw -O raw -n rbd:<pool>/volume-<dst-id> <device>` — **chiều ngược** với
     `copyvol.py` hôm nay.
   - Verify theo `--verify` (mặc định `readback`), dùng lại logic so khớp của `copyvol.py`.
   - Detach.
   - Sau khi tạo volume, chép **metadata** sang: cờ `bootable` và image property. Chúng không nằm trong byte đĩa
     nên copy không mang theo, và thiếu `bootable` thì Nova từ chối volume gốc ("Block Device <id> is not
     bootable"). Dùng lại `copy_volume_props()` với tham số `cloud=r.src`.
4. Dựng VM: y hệt mục 3.2, nhưng dùng volume vừa tạo.
5. Ghi `restored-source-id`, không retire state.

### 4.3 Điểm phải làm rõ khi code

- `copyvol.py` hôm nay giả định nguồn là thiết bị block và đích là RBD. Chiều ngược cần tách phần
  "mở RBD" và "mở thiết bị" thành hai đầu đổi chỗ được, **không** sao chép hàm ra bản thứ hai.
- Pool RBD của volume đích tra bằng `RBD_POOL_MAP` như `copyvol.py` đang làm; sai map thì dừng ở
  bước kiểm `rbd du`, trước khi tạo volume nguồn.
- Thời gian: copy ngược chậm tương đương copy xuôi. 250 GiB ở 667 MB/s đo được trên lab là ~6 phút
  mỗi volume, cộng verify.

### 4.4 Ca lai (một phần volume còn, một phần mất)

`failback` xử lý được: volume còn thì gắn lại như `restore-source`, volume mất thì tạo mới + copy.
Điều kiện: volume còn phải `available` (R4). Phải nêu rõ trong log volume nào đi đường nào, vì kết
quả là một VM có đĩa ở hai mốc thời gian khác nhau — `restore-source` lấy mốc `t-stop`, phần copy
lấy mốc hiện tại của đích.

## 5. State

| File | Lệnh nào ghi | Nội dung |
|---|---|---|
| `nic-order` | `migrate`, cả hai lệnh mới | `addresses` hoặc `fallback` |
| `restored-source-id` | `restore-source`, `failback` | ID VM nguồn vừa dựng |
| `restored-ports` | cả hai | port ID theo thứ tự đã gắn |
| `failback-volumes` | `failback` | ID volume nguồn do lệnh tự tạo (T-WRITE) |
| `failback-map` | `failback` | `<volume nguồn cũ> <volume mới>`, ghi **sau khi** volume đó copy + verify xong; chạy lại dùng lại volume đã hoàn tất thay vì copy lần nữa |

Không đổi định dạng file state nào đang có. State cũ (ghi bởi ≤ 1.2.4) không có `nic-order`; hai
lệnh mới đọc thiếu file đó thì coi như `fallback` và cảnh báo.

## 6. Phạm vi không làm ở bản này

- Ca C (ghi đè nguồn còn sống).
- Không tự động xóa đích sau khi dựng lại nguồn.

## 6b. Web UI (làm trong bản này)

Ban đầu định để sang bản sau, nhưng user chốt làm luôn. Cách ghép vào migui:

| Lớp | Thay đổi |
|---|---|
| CLI | `--dry-run --json` cho cả hai lệnh, cùng khuôn với `rollback --dry-run --json`. Khi `--json`, stdout **chỉ** chứa đối tượng JSON: mọi dòng log của các bước kiểm tra bị chuyển sang stderr (`jsonout.stdout_to_stderr()` ôm cả thân hàm). |
| `migui/runner.py` | `RUN_VERBS` và `OPS` thêm hai tên; một hàm `op_restore(msg, send, verb)` dùng chung, hai op mỏng gọi vào. Hỏi engine bằng `--dry-run --json` và **chuyển nguyên câu từ chối của engine** lên UI, nên UI không bao giờ mời chạy thứ engine sẽ chặn. Dispatch `op_` + tên phải `replace("-", "_")`. |
| `migui/web.py` | `/api/restore-source` và `/api/failback` dùng chung nhánh với `/api/rollback`; thêm vào `MUTATING_FIXED` (mỗi lần gọi ghi một dòng audit) và `RUN_OPS`. Không cổng Doctor, giống rollback. |
| `migui/static/` | Hộp thoại `openRestoreDialog()` theo khuôn hộp thoại rollback: hai bước (tick chấp nhận + gõ đúng tên), hết hạn theo token. Nút ở hàng lịch sử của state chạy ngoài UI và ở màn hình job. |

Quy ước dữ liệu: `t_stop` trả về dạng ISO-8601 UTC **giống rollback**, không phải epoch — lần đầu trả epoch
thì UI vẽ ra ngày sai một tháng (xem test report, lỗi UI-1).

### 6c. Một nút, không phải hai (user chốt 24/12)

Hai lệnh vẫn là hai lệnh riêng ở CLI và ở API. Nhưng trên UI chỉ có **một nút `Dựng lại VM nguồn…`**, vì câu
hỏi "volume nguồn còn hay mất" là thứ operator **không nhìn thấy được từ màn hình** — bắt họ chọn giữa hai nút
là giao việc của máy cho người.

Cách chọn: UI gọi `/api/restore-source` trước. Khi volume đã mất, chính engine từ chối và câu từ chối **nêu tên
`failback`**; UI lấy đó làm câu trả lời (không phải lỗi để hiện ra) rồi gọi `/api/failback`. Nghĩa là engine
vẫn là nơi quyết định, UI không tự đoán bằng dữ liệu của mình.

Ca nào thì đọc ở **tiêu đề hộp thoại**:

- `Dựng lại VM nguồn <tên> — volume còn đủ`
- `Dựng lại VM nguồn <tên> — phải copy ngược từ đích`

Nút chạy trong hộp thoại giữ nhãn ngắn (`Dựng lại VM nguồn <tên>`): ca đã nằm ở tiêu đề và trong thân hộp thoại.

Rollback **không** gộp vào nút này. Nó ngược hẳn về điều kiện lẫn hậu quả — dùng khi nguồn **còn sống** và nó
**xóa bên đích** — nên giữ nút đỏ riêng; gộp "xóa đích" với "dựng lại nguồn" là mời tai nạn.

## 7. Kế hoạch test

1. **Unit**: `nic_order()` với bảng dữ liệu — hai mạng, mạng đảo, hai NIC cùng mạng, có floating IP,
   port không fixed IP, `addresses` rỗng (fallback). Dùng lại 4 phép đo ở mục 2 làm fixture thật.
2. **Harness** (`tests/unit/run.sh --parity`): phải giữ 1096/0 hiện có, cộng case mới.
3. **Lab A**: migrate `demo-vm` → xóa VM nguồn (giữ volume) → `restore-source` → VM nguồn lên lại,
   SSH được, IP + MAC + thứ tự NIC khớp bản ghi trước khi migrate.
4. **Lab B**: như trên nhưng xóa cả volume nguồn → `failback` → so checksum đĩa với đích.
5. **Lab NIC**: một VM 2 NIC khác mạng, một VM 2 NIC cùng mạng, migrate rồi đối chiếu
   `virsh dumpxml` hai đầu — đây là case hôm nay đang hỏng.
6. **Lab âm tính**: volume nguồn `in-use` → phải Die ở R4; VM nguồn còn sống → phải Die ở R2;
   `failback` khi VM đích đang ACTIVE → phải Die.

Mỗi mục ghi lệnh nguyên văn + kết quả vào `TEST-REPORT-RESTORE-SOURCE.md`.
