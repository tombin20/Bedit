# AI Video Editor

## Phát hành bản mới (app của người dùng tự cập nhật)
1. Sửa code, commit, push lên GitHub (repo phải để **Public**).
2. Tạo tag phiên bản và đẩy lên:
   ```
   git tag v1.1.0
   git push origin v1.1.0
   ```
   (hoặc vào GitHub → Releases → Draft a new release → tạo tag `v1.1.0` → Publish)
3. Tab **Actions** tự build và đăng `AIVideoEditor-windows.zip` vào Releases (~10-15 phút).
4. Lần mở app kế tiếp, người dùng thấy hộp thoại "Có bản cập nhật mới" → bấm **Cập nhật ngay**.

Số phiên bản và tên repo được workflow tự ghi vào `version.json` khi build, không cần sửa tay.
Muốn ghi chú hiện trong hộp thoại cập nhật thì viết vào phần mô tả của Release.

## Build thủ công trên Windows
Chạy `build.bat`. Muốn bản build thủ công vẫn tự cập nhật được, sửa `version.json`:
`{"version": "1.0.0", "repo": "ten-ban/ten-repo"}`.

## Cách timeline hoạt động (giống CapCut)
- Clip luôn dính liền từ 0:00. Xóa hoặc cắt ngắn một clip thì các clip sau tự dồn lại, thanh tổng thời gian là độ dài video sau khi cắt.
- Kéo clip để đổi thứ tự, kéo hai mép clip để cắt ngắn, S để cắt đôi tại đầu đọc, Delete để xóa, Ctrl+D để nhân đôi.
- Mỗi clip có tốc độ, âm lượng, độ sáng/tương phản/bão hòa, xoay, lật, phóng to riêng. Có thể nhập nhiều video và ghép chung.
- Chữ: thêm ở tab Chữ, kéo trên trình phát để đổi vị trí, kéo thanh tím trên timeline để đổi thời gian.
- Khung hình xuất lấy theo clip đầu tiên trên timeline.
- Video được đọc trực tiếp từ vị trí gốc trên máy (không copy). Sóng âm và ảnh thu nhỏ do FFmpeg tạo nên video dài vẫn nhanh.

## Tính năng tự động hiện có
- **Bỏ khoảng lặng**: nút trên thanh công cụ timeline (hiện kết quả ngay trên timeline, có thể chỉnh lại và hoàn tác), hoặc lệnh "cắt khoảng lặng".
- **Lệnh tiếng Việt** (tab Lệnh AI, chạy trên máy, không tốn token): cắt khoảng lặng, tăng/giảm tốc, thêm phụ đề, nhạc nền, màu điện ảnh/đen trắng, mờ vào/ra, khung dọc 9:16 (cắt giữa), xuất 720p đến 4K.

## Giao diện
Logo: `logo.png` (giao diện dùng bản nhúng sẵn trong `ui.html`), icon exe: `icon.ico`.
