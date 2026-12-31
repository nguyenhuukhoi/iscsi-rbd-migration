# Thiết kế thông báo khi chuyển đổi và rollback

[Tài liệu sử dụng](alerts.md) · [Kiến trúc hệ thống](../DESIGN.md) · [Cấu hình triển khai](../DEPLOY.md#email-và-telegram)

Web UI phát thông báo theo **từng tài nguyên**. Một đợt chạy có thể chứa nhiều project nguồn. Admin nhận lỗi Plan ngay cả khi không còn tài nguyên nào để xác nhận. Người nhận của migrate và rollback được xác định riêng cho từng job. Chạy CLI trực tiếp không đi qua luồng này.

## Luồng xử lý

```mermaid
flowchart TD
    A[Chọn theo thứ tự bảng] --> B[Plan từng tài nguyên]
    B -->|PLAN-FAIL| C[Danh sách admin cố định]
    B -->|PLAN-OK hoặc READY| D[Xác nhận]
    R[Chọn rollback từ state] --> D
    D --> E[Runner kiểm tra và nhận đợt chạy]
    E --> F[Job bắt đầu hoặc kết thúc]
    F --> G[Chọn người nhận theo từng kênh và project nguồn]
    C --> H[Hàng đợi trong RAM]
    G --> H
    H --> I[Gửi Telegram nếu có]
    I --> J{Cần tra OpenID?}
    J -->|Có| K[Keystone nguồn hoặc kết quả đã lưu trong đợt]
    J -->|Không| L[Email nhập tay hoặc cấu hình]
    K -->|Có email| M[SMTP]
    K -->|Rỗng hoặc lỗi| N[Ghi cảnh báo]
    L -->|Có email| M
```

Số cạnh checkbox thể hiện vị trí trong các dòng đã chọn theo thứ tự bảng. Bộ lọc có thể ẩn dòng đã chọn. Plan loại dòng không đạt, vì vậy danh sách ở Xác nhận là thứ tự chạy cuối cùng. Runner xử lý lần lượt. Thời điểm tin đến hộp thư phụ thuộc dịch vụ gửi.

## Sự kiện và người nhận

Mọi tiêu đề đều có tiền tố `[migrate]`. Bảng dưới ghi phần còn lại của tiêu đề.

| Điều kiện | Migrate VM hoặc volume | Rollback | Người nhận |
|---|---|---|---|
| Từng dòng `PLAN-FAIL` | `Dry run failed` | Không áp dụng | Admin |
| Bắt đầu | `Migrate started` | `Rollback started` | Theo job |
| `OK` | `Migrate complete` | `Rollback complete` | Theo job |
| `FAIL` | `Migrate failed` | `Rollback failed` | Theo job |
| `CANCELLED` | `Migrate cancelled` | `Rollback cancelled` | Theo job |

Plan thành công, đóng hộp thoại và job `SKIPPED` không phát tin. Lỗi khiến Plan dừng trước khi trả về dòng `PLAN-FAIL` cũng không kích hoạt thông báo này. Hook `MIG_EVENT` hoạt động độc lập. Nếu cấu hình cả hai đường gửi đến cùng địa chỉ, người nhận có thể nhận tin trùng.

Nội dung gồm sự kiện, loại, tên, ID tài nguyên, người thao tác và thời gian UTC. Runner bổ sung project nguồn, mã job và mã thoát khi có. Mỗi địa chỉ nhận một thư riêng.

## Quy tắc chọn người nhận

1. Với Plan lỗi, lấy hai danh sách `MIG_ALERT_ADMIN_*` và kết thúc việc chọn người nhận.
2. Với mỗi kênh của migrate hoặc rollback, danh sách nhập ở Xác nhận có ưu tiên cao nhất và áp dụng cho toàn bộ đợt. Không cộng thêm người nhận mặc định.
3. Nếu email trống và OpenID bật, chỉ dùng kết quả Keystone nguồn. Khi thiếu kết quả, bỏ gửi email và ghi cảnh báo nếu đã cấu hình SMTP.
4. Với Chat ID trống hoặc email trống khi OpenID tắt, tra tên project nguồn trong `ALERT_MAP_FILE`. Khi thiếu dòng hoặc cột là `-`, dùng `MIG_ALERT_DEFAULT_*` tương ứng. Không có người nhận thì bỏ qua kênh đó.

**Tên và ID phục vụ hai mục đích khác nhau.** File map dùng tên nguồn trước khi đổi tên qua `PROJECT_MAP_FILE`. Hai project trùng tên ở hai domain sẽ dùng chung dòng map. Keystone dùng ID project nguồn từ danh sách tài nguyên. Lúc rollback, runner đọc ID từ `server.json` hoặc `volume.json` của state gốc. Thiếu ID thì tra OpenID thất bại, không đoán theo tên hoặc project đích.

## Cách xác định user OpenID

Runner chạy [oidc.py](../migui/oidc.py) bằng Python của venv migrate với thông tin xác thực nguồn `SRC_RC`. Phần tra cứu chỉ đọc Keystone. Đăng nhập web UI và đăng nhập liên kết của người nhận là hai việc riêng.

1. Đọc `/role_assignments` với `scope.project.id` và `include_names=true`. Chỉ lấy group khi `role.name` bằng `member` và role được gán trực tiếp trên project nguồn. Không suy ra `member` từ `admin`, `reader` hay role thiếu tên. Bỏ qua quyền riêng của user, quyền gán cho project khác và quyền chỉ áp dụng cho project con.
2. Đọc IdP đang bật, protocol đã chọn và mapping tương ứng qua `/OS-FEDERATION`. Mỗi mapping chỉ đọc một lần cho mỗi lần tra. Không duyệt mapping rời chưa gắn với protocol.
3. Đối chiếu `local[].group` bằng ID hoặc tên group kèm domain (ID hoặc tên). Trong cùng rule, lấy địa chỉ từ điều kiện `any_one_of` của `OIDC-preferred_username` hoặc `OIDC-email`. Các dòng chỉ khai báo claim để gán vào `{0}`, `{1}` không bổ sung địa chỉ.
4. Gộp các group theo địa chỉ và loại trùng trước khi gửi. Chỉ hỗ trợ danh sách tường minh. Bỏ qua rule dùng regex, phủ định, nhiều điều kiện lọc hoặc group không xác định được. Không suy ra email từ username thiếu tên miền. Nếu danh sách email không hợp lệ hoặc vượt 50 địa chỉ, runner cảnh báo và bỏ gửi kênh email cho job.

Ví dụ, group `ops` trong domain `Default` có role `member` trên project A. Rule gán group này có 13 username dạng email. Cả 13 địa chỉ nhận thông báo của A dù chỉ 6 người từng đăng nhập. Group cùng tên ở domain khác và các group chỉ có role trên B không được tính.

**Phạm vi** — đây là danh sách gửi thư theo cấu hình. Runner không tra trạng thái enabled của từng tài khoản, email lưu trên user hoặc thời hạn membership. Khi thu hồi quyền của một người, cần cập nhật danh sách trong mapping nếu muốn ngừng gửi tin cho họ.

## Thời điểm lưu và đọc dữ liệu

| Dữ liệu | Phạm vi và thời điểm |
|---|---|
| SMTP, token, admin, mặc định và chế độ OpenID | Runner đọc khi khởi động. Web chỉ chuyển danh sách người nhận qua socket |
| Email và Chat ID nhập tay | Web lưu sau khi runner chấp nhận chạy. Nạp lại trang vẫn giữ trong phiên. Phiên mới bắt đầu trống |
| File map | Đọc khi tạo đợt. Runner kiểm tra thay đổi khi xác nhận. Cần Plan lại hoặc mở lại xác nhận rollback nếu file đổi |
| Kết quả Keystone | Tra lần đầu khi worker xử lý email của project. Lưu cả kết quả rỗng hoặc lỗi theo ID project đến hết đợt. Mỗi job có tối đa một cảnh báo tra cứu |

Danh sách tự động không được chép vào ô nhập tay. Vì vậy khi đổi project giữa hai đợt, runner vẫn tra đúng project nếu ô trống. Ngược lại, danh sách nhập tay còn trong phiên sẽ tiếp tục ghi đè cho đến khi người dùng sửa hoặc xóa.

## Khi có lỗi

Cấu hình hoặc danh sách không hợp lệ có thể chặn khởi động runner, tạo đợt hoặc xác nhận. Sau khi chạy, lỗi chuyển tin không đổi kết quả migration. [alerts.py](../migui/alerts.py) dùng một luồng gửi tuần tự và hàng đợi RAM tối đa 1.024 sự kiện. Với mỗi sự kiện, worker xử lý Telegram trước email. Một truy vấn chậm có thể làm chậm các tin kế tiếp.

Thời gian chờ kết nối SMTP và Telegram là 8 giây. Tiến trình tra Keystone có giới hạn 45 giây. Số truy vấn phụ thuộc số IdP và mapping, không phụ thuộc số người trong danh sách. Danh sách bị cắt hoặc còn trang tiếp theo sẽ bị từ chối để tránh gửi theo kết quả thiếu. Runner không tự thử lại và không khôi phục hàng đợi khi khởi động lại.

Worker ghi vào stderr để systemd thu vào [journal của runner](alerts.md#xem-lúc-runner-gửi-tin). Mỗi lần thử gửi có đích nhận, tiêu đề, trạng thái và thời gian thực hiện khi kết thúc. Dùng `alert_id` để đối chiếu với audit. Chỉ journal ghi rõ địa chỉ người nhận.

Các điểm kiểm tra trong mã gồm [web.py](../migui/web.py) cho phiên, [common.py](../migui/common.py) cho định dạng, [runner.py](../migui/runner.py) cho sự kiện và [alerts_test.py](../tests/ui/alerts_test.py) cho kiểm thử. Xem [cách đọc audit](alerts.md#kiểm-tra-và-xử-lý-lỗi) khi điều tra một job.
