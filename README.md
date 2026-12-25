# photo-bot

Gửi ảnh câu hỏi từ iPhone, Claude đọc và trả lời vào Telegram (đọc tốt trên Apple Watch).

```
iPhone Shortcut ── zip ảnh ──► server.py ──► claude -p ──► Telegram
File Browser ──► refs/ ──► index/ (Claude tra cứu bài giảng)
```

## Tính năng
- Nhận zip ảnh JPEG qua HTTP, chỉ nghe trên IP Tailscale, xác thực bằng `X-Key`.
- Mỗi lô là một phiên `claude -p` mới, không nhớ lô trước, không truy cập web.
- Thư viện bài giảng trong `refs/<môn>/` (PDF, txt, md). PDF được trích chữ vào `index/` kèm số trang; Claude tìm bằng Grep rồi chỉ đọc trang cần thiết.
- Zip cũng có thể kèm file `.pdf`, `.txt`, `.md` dùng một lần.
- Ảnh được xóa sau mỗi lô.

## Yêu cầu
- Linux, Python 3, [Tailscale](https://tailscale.com)
- [Claude Code](https://claude.com/claude-code) đã đăng nhập
- `sudo apt install poppler-utils`
- Một bot Telegram

## Cài đặt
1. Đặt thư mục tại `~/photo-bot`, rồi tạo khóa:
   ```
   cd ~/photo-bot
   (umask 077; python3 -c 'import secrets; print("KEY=" + secrets.token_urlsafe(32))' > .env)
   ```
2. Cấu hình Telegram trong `~/.claude/channels/telegram/`:
   - `.env`: `TELEGRAM_BOT_TOKEN=<token từ @BotFather>`
   - `access.json`: `{"allowFrom": ["<chat id của bạn>"]}`

   Nếu đã dùng plugin Telegram của Claude Code thì hai file này có sẵn.
3. Chạy như service:
   ```
   mkdir -p ~/.config/systemd/user
   cp systemd/photo-bot.service ~/.config/systemd/user/
   systemctl --user daemon-reload
   systemctl --user enable --now photo-bot
   sudo loginctl enable-linger "$USER"
   ```

## iPhone Shortcut
1. Chọn hoặc chụp ảnh, chuyển sang JPEG.
2. Nén thành zip.
3. "Get Contents of URL": `POST http://<IP-tailscale>:8765`, Request Body là file zip.
4. Header: `X-Key` (khóa trong `.env`) và `X-Prompt` (yêu cầu của bạn, bắt buộc; chữ có dấu cần URL-encode).

Thử bằng máy tính:
```
curl -X POST http://<IP-tailscale>:8765 -H "X-Key: <khóa>" \
  -H "X-Prompt: Answer the questions" --data-binary @photos.zip
```

## Quản lý bài giảng bằng File Browser (tùy chọn)
1. Tải [File Browser](https://github.com/filebrowser/filebrowser/releases), đặt vào `~/.local/bin/`.
2. Cấu hình:
   ```
   mkdir -p ~/photo-bot/refs ~/.config/filebrowser
   cd ~/.config/filebrowser
   filebrowser config init -d db
   filebrowser config set -d db -a "$(tailscale ip -4)" -p 8080 -r ~/photo-bot/refs
   filebrowser users add <tên> <mật-khẩu-dài> -d db --perm.admin=false --perm.execute=false --perm.share=false
   ```
3. Chạy:
   ```
   cp ~/photo-bot/systemd/filebrowser.service ~/.config/systemd/user/
   systemctl --user daemon-reload
   systemctl --user enable --now filebrowser
   ```
4. Mở `http://<IP-tailscale>:8080`.

## Giới hạn
- Mỗi ảnh tối đa 15 MB. Không giới hạn số ảnh, kích thước zip hay tổng dung lượng: zip rất lớn có thể làm server hết RAM hoặc đầy đĩa.
- Mỗi lô tối đa 300 giây (`CLAUDE_TIMEOUT`), hàng đợi 5 lô.
- PDF scan không có lớp chữ nên không tìm được bằng từ khóa.
- Không đưa server ra Internet công khai.
