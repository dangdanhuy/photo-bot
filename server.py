#!/usr/bin/env python3
"""photo-bot: nhận zip ảnh qua HTTP, cho Claude đọc, gửi trả lời vào Telegram."""
import hmac
import io
import json
import os
import queue
import re
import shutil
import subprocess
import tempfile
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
import zipfile
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

BASE = Path(__file__).resolve().parent
JOBS = BASE / "jobs"
REFS = BASE / "refs"  # bài giảng để sẵn, chia thư mục theo môn
INDEX = BASE / "index"  # bản chữ của PDF, tự tạo từ REFS
TELEGRAM_DIR = Path.home() / ".claude/channels/telegram"
PORT = 8765
MAX_IMAGE = 15 * 1024 * 1024
CLAUDE_TIMEOUT = 300
CHUNK = 4000
REF_SUFFIXES = (".pdf", ".txt", ".md")
SYSTEM_PROMPT = (
    "The reader views your answer as a plain text Telegram message on an "
    "Apple Watch, a very small screen. Questions are mostly computer science "
    "and other technical topics. Be correct first, then brief.\n"
    "- Put the final answer on the first line, then only the key steps as "
    "short lines or numbered items.\n"
    "- No introduction, no restating the question, no closing remarks.\n"
    "- Plain text only: no Markdown, no code fences, no backticks, no "
    "headings, no bold, no tables.\n"
    "- Math: no LaTeX and no $ delimiters. Use Unicode such as "
    "x², √n, Σ, ≤, →, log₂n, O(n log n), a/b. One equation per line.\n"
    "- Code: on its own lines with a blank line before and after, only the "
    "essential lines, 2-space indentation, lines under about 30 characters "
    "where the language allows, minimal comments.\n"
    "- For several questions, start each with a label such as Q1.\n"
    "If the user's prompt asks for more detail, follow it."
)


def read_env(path):
    values = {}
    for line in path.read_text().splitlines():
        line = line.strip()
        if line and not line.startswith("#") and "=" in line:
            name, value = line.split("=", 1)
            values[name.strip()] = value.strip().strip("\"'")
    return values


KEY = read_env(BASE / ".env")["KEY"].encode()
TOKEN = read_env(TELEGRAM_DIR / ".env")["TELEGRAM_BOT_TOKEN"]
CHAT_ID = str(json.loads((TELEGRAM_DIR / "access.json").read_text())["allowFrom"][0])

jobs = queue.Queue(maxsize=5)


def log(message):
    print(time.strftime("%H:%M:%S"), message, flush=True)


def split_message(text):
    """Chia theo đơn vị UTF-16 (cách Telegram đếm), ưu tiên cắt ở xuống dòng."""
    parts = []
    while text:
        used = end = 0
        for char in text:
            used += 2 if ord(char) > 0xFFFF else 1
            if used > CHUNK:
                break
            end += 1
        if end < len(text):
            cut = max(text.rfind("\n", 0, end), text.rfind(" ", 0, end))
            if cut > end // 2:
                end = cut + 1
        parts.append(text[:end])
        text = text[end:]
    return [p for p in parts if p.strip()]


def call_telegram(method, payload):
    """Gọi Bot API, thử lại khi lỗi mạng. Trả về True nếu gửi được."""
    url = f"https://api.telegram.org/bot{TOKEN}/{method}"
    request = urllib.request.Request(
        url, json.dumps(payload).encode(), {"Content-Type": "application/json"})
    for attempt in range(3):
        try:
            urllib.request.urlopen(request, timeout=30).close()
            return True
        except urllib.error.HTTPError as error:
            # Không log URL vì có chứa token.
            detail = error.read().decode("utf-8", "replace")[:300]
            log(f"{method} lỗi {error.code}: {detail}")
            if error.code != 429 and error.code < 500:
                return False  # nội dung bị từ chối, thử lại cũng vậy
        except Exception as error:
            log(f"{method} lỗi: {type(error).__name__}")
        time.sleep(3 * (attempt + 1))
    return False


def send_telegram(text):
    """Gửi chữ thuần."""
    for part in split_message(text):
        payload = {"chat_id": CHAT_ID, "text": part,
                   "link_preview_options": {"is_disabled": True}}
        if not call_telegram("sendMessage", payload):
            return


def to_plain(text):
    """Bỏ ký hiệu Markdown còn sót; giữ nguyên nội dung bên trong khối code."""
    lines, fence = [], None
    for line in text.split("\n"):
        stripped = line.strip()
        if fence:
            if stripped.startswith(fence) and not stripped.strip(fence[0]):
                fence = None
            else:
                lines.append(line)
            continue
        opening = re.match(r"`{3,}|~{3,}", stripped)
        if opening:
            fence = opening.group()
            continue
        line = re.sub(r"^\s*#{1,6}\s+", "", line)
        line = re.sub(r"(?<![\w)])\*\*(\S(?:.*?\S)?)\*\*(?![\w(])", r"\1", line)
        lines.append(re.sub(r"`([^`]+)`", r"\1", line))
    return "\n".join(lines).strip()


def extract(body):
    """Giải nén ảnh và file reference vào thư mục mới, tự đặt tên file."""
    folder = Path(tempfile.mkdtemp(prefix="job-", dir=JOBS))
    images = refs = 0
    try:
        with zipfile.ZipFile(io.BytesIO(body)) as archive:
            for info in archive.infolist():
                parts = info.filename.split("/")
                suffix = Path(parts[-1]).suffix.lower()
                if (info.is_dir() or "__MACOSX" in parts
                        or parts[-1].startswith("._")):
                    continue
                if suffix in (".jpg", ".jpeg"):
                    images += 1
                    target = folder / f"{images:04d}.jpg"
                elif suffix in REF_SUFFIXES:
                    refs += 1
                    target = folder / f"ref-{refs:04d}{suffix}"
                else:
                    continue
                # Ghi thẳng xuống đĩa để không giữ cả file trong RAM.
                with archive.open(info) as source, target.open("wb") as output:
                    shutil.copyfileobj(source, output)
                with target.open("rb") as saved:
                    head = saved.read(5)
                if target.suffix == ".jpg":
                    if target.stat().st_size > MAX_IMAGE:
                        raise ValueError("ảnh giải nén quá lớn")
                    if not head.startswith(b"\xff\xd8\xff"):
                        raise ValueError("có file không phải JPEG thật")
                elif suffix == ".pdf" and head != b"%PDF-":
                    raise ValueError("có file không phải PDF thật")
        if not images:
            raise ValueError("zip không có ảnh .jpg/.jpeg")
    except BaseException:
        shutil.rmtree(folder, ignore_errors=True)
        raise
    return folder


def pdf_to_lines(source):
    """Trích chữ từ PDF, mỗi dòng mang số trang để tìm ra là biết trang."""
    text = subprocess.run(
        ["pdftotext", "-layout", "-enc", "UTF-8", str(source), "-"],
        capture_output=True, check=True, timeout=120,
    ).stdout.decode("utf-8", "replace")
    return "".join(
        f"p{number}: {line.strip()}\n"
        for number, page in enumerate(text.split("\f"), 1)
        for line in page.splitlines() if line.strip())


def sync_index():
    """Tạo bản chữ cho PDF mới hoặc vừa đổi, xóa bản của PDF không còn."""
    if not shutil.which("pdftotext"):
        log("Thiếu pdftotext (cài poppler-utils), chưa lập được chỉ mục")
        return
    wanted = set()
    for source in REFS.rglob("*"):
        if source.suffix.lower() != ".pdf" or not source.is_file():
            continue
        relative = source.relative_to(REFS)
        target = INDEX / relative.parent / (relative.name + ".txt")
        wanted.add(target)
        stamp = source.stat().st_mtime_ns
        # Bản chữ mang mtime của PDF gốc: khác nhau nghĩa là PDF đã đổi.
        if target.exists() and target.stat().st_mtime_ns == stamp:
            continue
        try:
            text = pdf_to_lines(source)
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_text(text, encoding="utf-8")
            os.utime(target, ns=(stamp, stamp))
            log(f"Đã lập chỉ mục {relative}"
                + ("" if text else " (không có chữ, có thể là bản scan)"))
        except Exception as error:
            target.unlink(missing_ok=True)
            log(f"Không đọc được {relative}: {type(error).__name__}")
    for old in INDEX.rglob("*.txt"):
        if old not in wanted:
            old.unlink()


def library_note():
    """Danh sách tài liệu trong REFS và cách tra, để đưa vào prompt."""
    books = []
    for path in sorted(REFS.rglob("*")):
        if not path.is_file() or path.suffix.lower() not in REF_SUFFIXES:
            continue
        line = f"./{path.relative_to(BASE)}"
        if path.suffix.lower() == ".pdf":
            index = INDEX / path.relative_to(REFS).parent / (path.name + ".txt")
            if index.exists() and index.stat().st_size:
                line += f"  (text: ./{index.relative_to(BASE)})"
            else:
                line += "  (no searchable text)"
        books.append(line)
    if not books:
        return ""
    return "\n".join([
        "Lecture library. Use it when the question depends on course material; "
        "prefer its definitions and notation.",
        "1. Grep ./index and ./refs for key terms. In ./index every line "
        "starts with its PDF page number, such as p23:.",
        "2. Read only the matching PDF pages (use the pages parameter), "
        "because formulas and diagrams are lost in the text version.",
        "3. Do not read a whole lecture. If nothing matches, answer from your "
        "own knowledge.",
        *books])


def ask_claude(folder, prompt):
    images, refs = [], []
    for path in sorted(folder.iterdir()):
        group = refs if path.name.startswith("ref-") else images
        group.append(f"./{path.relative_to(BASE)}")
    files = "\n".join(["Photos (read all of them):", *images])
    if refs:
        files += "\n\n" + "\n".join([
            "Reference files, mostly lecture notes. Use them to answer what is "
            "in the photos; prefer their definitions and notation. Read long "
            "PDFs in page ranges.", *refs])
    library = library_note()
    if library:
        files += "\n\n" + library
    result = subprocess.run(
        ["claude", "-p",
         "--append-system-prompt", SYSTEM_PROMPT,
         "--tools", "Read,Grep",
         "--allowedTools", "Read(./**)",
         "--disallowedTools", "Read(./.env)",
         "--safe-mode", "--strict-mcp-config", "--no-session-persistence"],
        cwd=BASE, input=f"{prompt}\n\n{files}", capture_output=True,
        text=True, encoding="utf-8", errors="replace", timeout=CLAUDE_TIMEOUT,
    )
    if result.returncode != 0:
        detail = (result.stderr or result.stdout).strip()[-1000:]
        raise RuntimeError(f"claude thoát mã {result.returncode}: {detail}")
    if not result.stdout.strip():
        raise RuntimeError("claude không trả lời gì")
    return result.stdout.strip()


def worker():
    while True:
        folder, prompt = jobs.get()
        try:
            log(f"Xử lý {folder.name}")
            try:
                sync_index()
            except Exception as error:  # thiếu chỉ mục vẫn trả lời được
                log(f"Lỗi chỉ mục: {type(error).__name__}: {error}")
            send_telegram(to_plain(ask_claude(folder, prompt)))
            log(f"Xong {folder.name}")
        except subprocess.TimeoutExpired:
            log("Timeout")
            send_telegram(f"photo-bot: quá {CLAUDE_TIMEOUT} giây, đã dừng lô này.")
        except Exception as error:
            log(f"Lỗi: {type(error).__name__}: {error}")
            send_telegram(f"photo-bot lỗi: {error}")
        finally:
            shutil.rmtree(folder, ignore_errors=True)


class Handler(BaseHTTPRequestHandler):
    timeout = 60  # ngắt kết nối gửi quá chậm

    def reply(self, code, text):
        body = (text + "\n").encode()
        self.send_response(code)
        self.send_header("Content-Type", "text/plain; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_POST(self):
        given = self.headers.get("X-Key", "").encode("utf-8", "replace")
        if not hmac.compare_digest(given, KEY):
            return self.reply(401, "Sai hoặc thiếu X-Key")
        try:
            length = int(self.headers.get("Content-Length", ""))
        except ValueError:
            return self.reply(411, "Thiếu Content-Length")
        if length <= 0:
            return self.reply(400, "File rỗng")
        body = self.rfile.read(length)
        if len(body) != length:
            return self.reply(400, "Nhận thiếu dữ liệu")
        # Kiểm tra sau khi đọc hết body để client nhận được lỗi 400.
        prompt = urllib.parse.unquote(self.headers.get("X-Prompt", ""))
        if not prompt.strip():
            return self.reply(400, "Thiếu X-Prompt hoặc X-Prompt trống")
        if jobs.full():
            return self.reply(503, "Đang bận, thử lại sau")
        try:
            folder = extract(body)
        except ValueError as error:
            return self.reply(400, str(error))
        except Exception as error:
            log(f"Zip lỗi: {type(error).__name__}")
            return self.reply(400, "Không đọc được file zip")
        try:
            jobs.put_nowait((folder, prompt))
        except queue.Full:
            shutil.rmtree(folder, ignore_errors=True)
            return self.reply(503, "Đang bận, thử lại sau")
        self.reply(200, "Đã nhận, kết quả sẽ gửi qua Telegram")


def main():
    host = subprocess.run(["tailscale", "ip", "-4"], capture_output=True,
                          text=True, check=True).stdout.split()[0]
    server = ThreadingHTTPServer((host, PORT), Handler)
    # Xóa ảnh còn sót nếu lần trước bị tắt giữa chừng.
    shutil.rmtree(JOBS, ignore_errors=True)
    JOBS.mkdir(mode=0o700)
    REFS.mkdir(mode=0o700, exist_ok=True)
    INDEX.mkdir(mode=0o700, exist_ok=True)
    sync_index()
    threading.Thread(target=worker, daemon=True).start()
    log(f"Đang nghe tại http://{host}:{PORT}")
    server.serve_forever()


if __name__ == "__main__":
    main()
