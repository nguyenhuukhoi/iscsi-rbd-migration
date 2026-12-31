# Hướng dẫn gửi thông báo email và Telegram

[Thiết kế và danh sách sự kiện](alerts-design.md) · [Thao tác trên web](../UI.md#6-xác-nhận) · [Cài đặt runner](../DEPLOY.md#email-và-telegram)

**Nếu runner đã được cấu hình**, đi thẳng đến [Chọn người nhận trên web](#chọn-người-nhận-trên-web). Nếu muốn dùng email trong file map ngay từ đầu, đặt `MIG_ALERT_OPENID_EMAIL=0`. Mặc định bằng `1` và khi tra OpenID thất bại, runner bỏ gửi email.

## Chọn người nhận trên web

1. Chọn VM. Số cạnh checkbox cập nhật theo thứ tự từ trên xuống trong bảng, kể cả khi bạn tick dòng cuối trước. Xóa bộ lọc để xem cả những dòng đang ẩn.
2. Chạy **Plan**. Mỗi dòng `PLAN-FAIL` báo riêng cho admin. Dòng thành công không gửi tin. Kiểm tra lại danh sách có thể chạy ở **Xác nhận**.
3. Trong **Nhận thông báo**, xem lại cả hai ô, đặc biệt khi vừa chạy cho project khác trong cùng phiên. Khi rollback, kiểm tra hai ô này trong lần xác nhận rollback.
4. Nhập một hoặc nhiều địa chỉ cho từng kênh, hoặc xóa nội dung để dùng cấu hình tự động. Dùng dấu phẩy, dấu chấm phẩy hoặc khoảng trắng. Mỗi kênh tối đa 50 mục. **Chat ID cá nhân dùng số dương** như `123456789`. **Chat ID nhóm dùng số âm** như `-1001234567890`. Giữ nguyên dấu của ID. Muốn dùng cấu hình tự động, để trống ô Chat ID. Dấu `-` đứng riêng chỉ dùng trong `alert-map.conf`.
5. Kiểm tra tác động, xác nhận cảnh báo và bấm **Chạy**. Sau khi runner nhận lệnh, web nhớ hai ô trong phiên hiện tại, kể cả khi tải lại trang. Đóng hộp thoại trước khi chạy sẽ không lưu chỉnh sửa. Đăng nhập phiên mới sẽ có hai ô trống.

| Email | Telegram Chat ID | Kết quả cho mỗi job |
|---|---|---|
| Trống | Trống | Email theo OpenID nếu bật, nếu tắt thì theo map. Telegram theo map |
| `ops@example.org,dev@example.org` | Trống | Cả hai email nhận tin mọi job. Chat ID theo từng project |
| Trống | `123456789,-1001234567890` | Email tự động theo từng project. Cả hai chat nhận tin mọi job |
| `ops@example.org` | `123456789` | Chỉ gửi đến email và chat đã nhập |

**Ví dụ chạy nhiều project.** Bạn chuyển một VM của `finance` và một VM của `web-legacy`. Nếu hai nhóm chỉ được xem tài nguyên của mình, hãy để trống cả hai ô và kiểm tra cấu hình tự động trước. Nếu nhập email của nhóm finance, nhóm đó sẽ nhận cả thông tin VM của web-legacy. Danh sách tự động không hiển thị trong hai ô này.

Mỗi job đã bắt đầu có tin bắt đầu và tin kết quả khi hoàn tất, lỗi hoặc bị hủy. Job bị bỏ qua không có tin. Ví dụ tiêu đề thư khi rollback thành công là `[migrate] Rollback complete`. Dùng ID tài nguyên và mã job trong tin để đối chiếu với lịch sử.

Tên sự kiện được in đậm ở đầu tin Telegram và trên nền màu trong email HTML. Bản email văn bản thuần vẫn có biểu tượng và tên sự kiện. Tiêu đề thư giữ tiền tố `[migrate]` để dùng với bộ lọc hiện có.

| Trạng thái | Ví dụ dòng đầu |
|---|---|
| Bắt đầu | 🔵 **[migrate] Migrate started** |
| Thành công | ✅ **[migrate] Rollback complete** |
| Lỗi | ❌ **[migrate] Dry run failed** |
| Đã hủy | 🟠 **[migrate] Migrate cancelled** |

## Cấu hình trên máy runner

### 1. Chọn kênh gửi và người nhận cố định

Sửa **`/opt/mig/migrate.conf`** hoặc đường dẫn do `MIG_CONF` chỉ định. Giữ các khóa migration hiện có. Mỗi khóa một dòng, không thêm `export`. Thay dữ liệu ví dụ trước khi áp dụng. Chỉ cấu hình các kênh cần dùng.

```ini
# SMTP
MIG_ALERT_SMTP_RELAY=smtp.example.org
MIG_ALERT_SMTP_PORT=587
MIG_ALERT_SMTP_SECURITY=starttls
MIG_ALERT_EMAIL_FROM=migration@example.org
MIG_ALERT_SMTP_USER=migration@example.org
MIG_ALERT_SMTP_PASSWORD='REPLACE_ME'

# Telegram
MIG_ALERT_TELEGRAM_TOKEN='123456789:REPLACE_ME'
#MIG_ALERT_TELEGRAM_PROXY=http://proxy.example.org:80

# Chỉ nhận lỗi Plan
MIG_ALERT_ADMIN_EMAILS=admin@example.org,oncall@example.org
MIG_ALERT_ADMIN_CHATS=123456789,-1001234567890

# Migrate và rollback
MIG_ALERT_OPENID_EMAIL=1
MIG_ALERT_OPENID_PROTOCOL=openid
#MIG_ALERT_OPENID_IDP=example-idp
ALERT_MAP_FILE=/opt/mig/alert-map.conf
MIG_ALERT_DEFAULT_EMAILS=ops@example.org
MIG_ALERT_DEFAULT_CHATS=-1002222222222
```

- **Email** — `SMTP_RELAY` trong tên khóa chỉ máy chuyển thư, `EMAIL_FROM` chỉ địa chỉ gửi. Chọn `starttls` (587), `ssl` (465) hoặc `plain` (25). Relay không cần xác thực thì bỏ cả user và password. Chỉ đăng nhập SMTP khi có TLS.
- **Telegram** — dùng token của bot có quyền gửi vào chat đích. Nếu cần proxy HTTP, bỏ dấu `#` ở dòng proxy. Runner mở đường hầm CONNECT tới `api.telegram.org:443`. Proxy này chỉ phục vụ Telegram.
- **Chỉ dùng một kênh** — bỏ toàn bộ khóa gửi và danh sách admin, mặc định của kênh còn lại. Đặt `-` ở cột tương ứng trong file map. Runner kiểm tra cả hai cột ngay cả khi bật OpenID.
- **Bảo mật** — giữ file thuộc root, quyền `0600`. Không đưa token, mật khẩu thật vào Git hoặc ảnh chụp màn hình.

#### Relay SMTP cổng 25

**Chỉ đặt `MIG_ALERT_SMTP_PORT=25` thì runner vẫn dùng STARTTLS.** Nếu relay hỗ trợ STARTTLS trên cổng 25, giữ `MIG_ALERT_SMTP_SECURITY=starttls` và đổi cổng ở mẫu trên thành 25. Bỏ cả `MIG_ALERT_SMTP_USER` và `MIG_ALERT_SMTP_PASSWORD` nếu relay không yêu cầu đăng nhập.

Nếu relay nội bộ cho phép gửi thư không mã hóa và chính sách mạng cho phép, **thay toàn bộ khối SMTP** ở trên bằng mẫu sau. Không giữ lại user hoặc password. Thay hostname và địa chỉ gửi bằng giá trị thực tế.

```ini
MIG_ALERT_SMTP_RELAY=relay.internal.example.org
MIG_ALERT_SMTP_PORT=25
MIG_ALERT_SMTP_SECURITY=plain
MIG_ALERT_EMAIL_FROM=migration@example.org
```

Giữ `MIG_ALERT_ADMIN_EMAILS` để nhận lỗi Plan. Sau khi sửa, [khởi động lại runner khi rảnh](#4-áp-dụng-thay-đổi).

Nếu audit báo `SSLCertVerificationError` trên cổng 25, kiểm tra chế độ TLS, tên relay trên chứng chỉ, thời hạn và chuỗi CA mà máy runner tin cậy. Nếu relay yêu cầu TLS, hãy sửa lỗi chứng chỉ và giữ `starttls`.

### 2. Chọn nguồn email

**Dùng OpenID** với `MIG_ALERT_OPENID_EMAIL=1` hoặc bỏ khóa này. Đặt protocol khớp Keystone nguồn. Chỉ đặt `MIG_ALERT_OPENID_IDP` khi cần giới hạn về một ID nhà cung cấp danh tính. Bỏ khóa này để xét mọi IdP dùng protocol đã chọn.

Khi để trống email ở Xác nhận, runner tra các group được gán role trên project nguồn. Với mỗi group, runner tìm đúng `local[].group` trong mapping của protocol đã chọn rồi lấy danh sách email trong `remote[].any_one_of` của cùng rule. Tên group cần đi kèm domain nếu không dùng ID. Khi Keystone trả domain có ID `default`, runner chấp nhận tên `Default` và `default` tương đương. Tên group và ID vẫn phải khớp chính xác.

Ví dụ một rule trong danh sách `rules` của Keystone nguồn.

```json
{
  "local": [{"user": {"name": "{0}", "email": "{1}"},
             "group": {"name": "ops", "domain": {"name": "Default"}}}],
  "remote": [{"type": "OIDC-preferred_username", "any_one_of": ["a@example.org", "b@example.org"]},
             {"type": "OIDC-preferred_username"}, {"type": "OIDC-email"}]
}
```

Nếu group `ops` của domain `Default` có quyền trên project, cả hai địa chỉ nhận thông báo. Danh sách này cũng có thể khai báo trên `OIDC-email`. Chỉ dùng username là địa chỉ nhận thư thực tế. Runner không kiểm tra từng user đã đăng nhập hay bị khóa. Khi nâng cấp từ bản dùng membership, kiểm tra lại danh sách để tránh gửi cho tài khoản cũ.

Tài khoản trong `SRC_RC` cần đọc được role assignment kèm tên, IdP, protocol và mapping. Xem trước danh sách OpenID theo ID project nguồn trên máy runner. Lệnh chỉ đọc, không gửi thư. Nếu service dùng file cấu hình riêng, đặt cùng biến `MIG_CONF` khi chạy lệnh.

```bash
sudo /opt/mig-venv/bin/python3 -I /opt/migui/lib/migui/oidc.py --preview PROJECT_ID
```

Lệnh hiển thị địa chỉ nhận từ mapping trước khi ghi đè tại Xác nhận. Bảo vệ đầu ra như thông tin người nhận. Xem [giới hạn của rule](alerts-design.md#cách-xác-định-user-openid).

**Dùng file map** với `MIG_ALERT_OPENID_EMAIL=0`. Khi email ở Xác nhận trống, runner tra cột email rồi mới dùng `MIG_ALERT_DEFAULT_EMAILS`. Tùy chọn này không thay đổi nơi nhận lỗi Plan hoặc Telegram.

### 3. Khai báo theo project nguồn

Tạo file `/opt/mig/alert-map.conf` nếu đã đặt `ALERT_MAP_FILE`. Nếu chỉ dùng OpenID và Chat ID mặc định, có thể bỏ khóa đường dẫn này.

```text
# source-project  emails                               chat-ids
finance           ops@example.org,finance@example.org  123456789,-1001234567890
web-legacy        web@example.org                      -
analytics         -                                    -1003333333333
```

Ba cột cách nhau bằng khoảng trắng. Trong từng cột, dùng dấu phẩy và không chèn khoảng trắng. Tên project nguồn phân biệt hoa thường, mỗi tên một dòng. Ký tự `#` bắt đầu chú thích. Dấu `-` dùng mặc định của kênh, vì vậy vẫn có thể gửi tin nếu đã đặt mặc định chung.

Ví dụ với OpenID tắt và cả hai ô trống, `web-legacy` đổi tên thành `web` ở đích vẫn gửi đến `web@example.org` và chat mặc định `-1002222222222`. Rollback cũng dùng `web-legacy`. Với OpenID bật, cột email và email mặc định đều bị bỏ qua khi chọn người nhận.

### 4. Áp dụng thay đổi

Sau khi sửa `migrate.conf`, chờ runner rảnh và các tin chờ đã gửi xong. Trên bản cài chuẩn, chạy các lệnh sau bằng root. Bỏ đường dẫn file map nếu không dùng.

```bash
chown root:root /opt/mig/migrate.conf /opt/mig/alert-map.conf
chmod 0600 /opt/mig/migrate.conf /opt/mig/alert-map.conf
systemctl restart migui-runner
systemctl is-active migui-runner
```

Nếu chỉ sửa nội dung file map, Plan lại hoặc mở lại xác nhận rollback. Không cần restart. Đợt đang chạy giữ nguyên danh sách đã nhận.

## Kiểm tra và xử lý lỗi

Chạy kiểm thử từ thư mục gốc repo trên Linux. Bài test dùng SMTP loopback, Telegram giả lập và dữ liệu Keystone giả lập.

```bash
python3 -I tests/ui/alerts_test.py .
```

Trên máy chạy dịch vụ, theo dõi audit và log khởi động bằng root.

```bash
journalctl -u migui-runner -n 50 --no-pager
tail -F /var/log/migui/audit.jsonl | grep --line-buffered 'alert-'
```

### Xem lúc runner gửi tin

Trên host convert, mở journal trước khi chạy Plan, migrate hoặc rollback.

```bash
sudo journalctl -fu migui-runner -o cat | grep --line-buffered '^migui-alert '
```

Mỗi người nhận có một dòng `sending` ngay trước khi worker gọi SMTP hoặc Telegram và một dòng `sent` hoặc `failed` sau khi kết thúc. Ví dụ rút gọn với hai kênh của cùng một sự kiện.

```text
migui-alert {"alert_id":"a1","channel":"telegram","state":"sending","subject":"[migrate] Dry run failed","to":"-1001234567890"}
migui-alert {"alert_id":"a1","channel":"telegram","state":"failed","http_status":400,"reason":"Bad Request: chat not found","to":"-1001234567890"}
migui-alert {"alert_id":"a1","channel":"email","state":"sending","subject":"[migrate] Dry run failed","to":"admin@example.org"}
migui-alert {"alert_id":"a1","channel":"email","state":"sent","smtp_code":250,"elapsed_ms":140,"to":"admin@example.org"}
```

Với email, các dòng `sending`, `sent` và `failed` đều có tên và ID project nguồn nếu runner lấy được. Ví dụ rút gọn cho một email OpenID trong đợt migrate.

```json
{"channel":"email","state":"sent","route":"openid","to":"ops@example.org","source_project":"finance","source_project_id":"p1","groups":[{"id":"g1","name":"Finance Ops"},{"id":"g2","name":"On-call"}],"smtp_code":250}
```

`groups` chỉ liệt kê các group cấp quyền trên project nguồn cho người nhận đó. Nếu nhiều group cùng cấp quyền, runner vẫn gửi một thư cho địa chỉ này. Khi không tra được tên group, log giữ ID và ghi `name: null`. Với admin, email nhập tay, file map hoặc mặc định, runner ghi `groups: []` vì các nguồn này không tra quyền OpenID.

`sent` nghĩa là dịch vụ đã chấp nhận yêu cầu. Telegram có thể trả thêm `message_id`. SMTP được relay chấp nhận vẫn có thể bị lọc ở bước phát thư. Khi không thấy `sending`, tra audit để kiểm tra có sự kiện, có người nhận và có bị bỏ qua hay không.

**Quyền riêng tư** — journal ghi đầy đủ email và Chat ID của từng người nhận. Giới hạn quyền xem journal và che các trường này trước khi chia sẻ. Runner không ghi token, mật khẩu, nội dung tin hay toàn bộ phản hồi API. Trường `reason` chỉ hiển thị một số thông báo Telegram đã biết.

### Theo dõi từng sự kiện

Nếu có `jq`, lệnh sau in các cột thời gian UTC, mã sự kiện, ID tài nguyên, tên sự kiện, kênh, nguồn người nhận, trạng thái, thứ tự người nhận, tổng số, lý do và mã lỗi. Chạy trước khi bấm Plan.

```bash
sudo tail -n 0 -F /var/log/migui/audit.jsonl | jq --unbuffered -r '
  select(.action | startswith("alert-")) |
  .detail as $d |
  [.ts, $d.alert_id, $d.ident, $d.event, $d.channel, $d.route, .action,
   $d.recipient_index, $d.count, ($d.reason // $d.error),
   ($d.http_status // $d.smtp_code // $d.verify_code // $d.errno)] | @tsv'
```

Ví dụ rút gọn cho một VM bị `PLAN-FAIL` khi cả hai kênh đều được cấu hình.

| alert_id | Kênh | Nguồn | Trạng thái | Chi tiết |
|---|---|---|---|---|
| a1 | chats | admin | alert-triggered | 1 chat |
| a1 | emails | admin | alert-triggered | 2 email |
| a1 | chats | admin | alert-failed | Telegram trả HTTP 400 |
| a1 | emails | admin | alert-sent | Người nhận 1/2 |
| a1 | emails | admin | alert-failed | Người nhận 2/2 bị từ chối, SMTP 550 |

- Dùng `detail.alert_id` để nối các dòng cùng sự kiện. Mỗi lần bắt đầu và kết thúc có mã riêng. Dùng `job` để theo dõi suốt job. Plan chưa có mã job nên đối chiếu `session` và `detail.ident`.
- `route` cho biết danh sách đến từ `admin` (Plan lỗi), `confirm` (nhập tay), `project_map` (file map), `default` (mặc định chung) hay `openid` (mapping Keystone). `emails` là SMTP, `chats` là Telegram.
- `alert-triggered` ghi nhận kênh được chọn trước khi xếp hàng. Với OpenID, `count` ban đầu là `null` vì worker chưa tra Keystone. Xem `alert-sent` hoặc `alert-failed` cho từng người nhận. Chỉ số `recipient_index` bắt đầu từ 1, sau khi loại trùng. Audit không chứa địa chỉ đích, Chat ID, token, nội dung thư hoặc phản hồi thô.
- `alert-skipped` ghi lý do bỏ qua. `transport_disabled` nghĩa là chưa bật kênh, `no_recipients` là danh sách trống, `openid_unavailable` là không lấy được email. `not_plan_fail` đi kèm kết quả như `SKIP(status)` khi cả hai kênh đều không được kích hoạt. Plan thành công vẫn không tạo sự kiện alert.
- `alert-failed` ghi loại lỗi và mã nếu có. Xem `http_status` cho Telegram, `smtp_code` cho SMTP, `verify_code` cho chứng chỉ và `errno` cho lỗi hệ thống. Ví dụ HTTP 400 cần kiểm tra Chat ID và quyền truy cập của bot. Không kết luận nguyên nhân chỉ từ mã HTTP.
- `alert-map-error` ghi lỗi đọc file map trước khi tạo đợt, ví dụ `FileNotFoundError` với `errno=2`. Kiểm tra đường dẫn hoặc bỏ `ALERT_MAP_FILE` nếu không dùng. Đây là lỗi cấu hình, không phải sự kiện gửi tin.

| Hiện tượng | Kiểm tra |
|---|---|
| Runner không khởi động | Kiểm tra quyền file, tên khóa, cặp user/password, kênh đã cấu hình cho từng danh sách admin và mặc định |
| Không xác nhận được | Kiểm tra dòng map trùng, sai số cột, địa chỉ sai hoặc kênh chưa bật. Nếu map đổi sau Plan, tạo lại đợt |
| Không có tin Plan | Chỉ dòng `PLAN-FAIL` gửi đến admin. Kiểm tra `MIG_ALERT_ADMIN_*` |
| `alert-warning` với `no eligible OpenID email` | Kiểm tra protocol, IdP đang bật, group, domain, role trên project và danh sách `any_one_of` |
| `alert-warning` với `Keystone lookup failed` | Kiểm tra ID project nguồn, kết nối, quyền đọc, thời gian tra, danh sách bị cắt, email sai hoặc quá 50 người. Thử lại ở đợt mới sau khi sửa |
| `alert-failed` | Xem kênh và loại lỗi. Kiểm tra relay, TLS, proxy, quyền bot và Chat ID |
| `alert-dropped` | Hàng đợi đầy. Kiểm tra độ trễ Keystone và dịch vụ gửi. Không có cơ chế tự gửi lại |
| `alert-sent` nhưng chưa nhận được | SMTP hoặc Telegram đã chấp nhận tin. Kiểm tra log relay, thư rác, chat đích và danh sách còn lưu trong phiên |

### Ghi chú cho bản lab cổng 8788

Bản lab dùng service `migui-alerts-runner`, audit `/var/log/migui-alerts/audit.jsonl` và SMTP giả lập `127.0.0.1:18025` với `plain`, không dùng tài khoản SMTP. Xem log nhận thư bằng `journalctl -u migui-alerts-smtp -n 20 --no-pager`. Thư không ra ngoài. **Telegram trên lab có thể gửi tin thật.** Dùng chat thử nghiệm được phép nhận thông tin tài nguyên.

Để thử luồng gửi mà chưa có user OpenID thật, nhập `lab-owner@example.org` ở Xác nhận trên VM thử nghiệm. Để kiểm tra trường hợp thiếu mapping, xóa email ở lần xác nhận tiếp theo và tìm `alert-warning` nếu không có rule phù hợp. Hai phép thử này chưa xác minh danh sách người nhận từ mapping thật.
