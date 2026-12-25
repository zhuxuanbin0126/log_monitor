#!/usr/bin/env python3
"""log_monitor 只读 feed HTTP 服务（xuanbin 直接起，不需要 sudo）。

职责：把发布根以 HTTP 暴露给内网客户端；支持 X-Feed-Token 鉴权与 Range 续传。
为什么存在：客户端做在线/增量更新时按 manifest 只下载变化文件，下载 .part 需要
Range 续传；本服务只服务 ROOT 的白名单顶层目录，不提供目录列表，避免暴露内部结构。
边界与已知坑：只服务 ROOT 内 feed/ releases/ patches/ installers/ 下的文件，
拒绝其他目录与所有点路径；--token 会出现在 ps 里，生产请用 --token-file。
只用标准库，无第三方依赖。

启动：python3 feed_server.py --root /data/dept/testwork/log_monitor --port 8082 --bind 0.0.0.0
自检：curl -I http://127.0.0.1:8082/feed/manifest.json （应返回 200 + Accept-Ranges: bytes）
"""

from __future__ import annotations

import argparse
import hmac
import http.server
import io
import mimetypes
import os
import re
import subprocess
import sys
from pathlib import Path
from urllib.parse import unquote, urlsplit

DEFAULT_ROOT = "/data/dept/testwork/log_monitor"
DEFAULT_PORT = 8082
CHUNK_BYTES = 256 * 1024
TOKEN_HEADER = "X-Feed-Token"
#: 只读服务只发布这几类顶层目录（白名单，fail-closed）。
#: 发布物：清单与版本树、增量包、基线安装包。source/ 是 git 源码存档，绝不走 HTTP。
ALLOW_TOP_DIRS = frozenset({"feed", "releases", "patches", "installers"})
RANGE_PATTERN = re.compile(r"^bytes=(\d*)-(\d*)$")


def parse_range(header_value: str, size: int):
    """解析单段 Range；返回 (start, end)、'unsatisfiable' 或 None（忽略，回整文件）。"""
    if not header_value or size <= 0:
        return None
    match = RANGE_PATTERN.match(header_value.strip())
    if not match:
        return None  # 多段或语法不认识：按 HTTP 语义忽略 Range，回 200 全量
    start_text, end_text = match.groups()
    if not start_text and not end_text:
        return None
    if not start_text:
        length = int(end_text)
        if length <= 0:
            return "unsatisfiable"
        start, end = max(size - length, 0), size - 1
    else:
        start = int(start_text)
        end = int(end_text) if end_text else size - 1
    if start >= size or start > end:
        return "unsatisfiable"
    return start, min(end, size - 1)


class FeedHandler(http.server.BaseHTTPRequestHandler):
    """ROOT 的只读视图；类属性由 build_handler 注入。"""

    server_version = "LogMonitorFeed/1"
    protocol_version = "HTTP/1.1"  # 必须配合正确的 Content-Length，否则 keep-alive 会错位
    root: Path = Path(".")
    token: str = ""

    def do_GET(self) -> None:  # noqa: N802 （BaseHTTPRequestHandler 约定方法名）
        self._serve(send_body=True)

    def do_HEAD(self) -> None:  # noqa: N802
        self._serve(send_body=False)

    def _serve(self, *, send_body: bool) -> None:
        if not self._is_authorized():
            self._send_simple(401, "unauthorized\n", send_body=send_body)
            return
        target = self._resolve(self.path)
        if target is None:
            self._send_simple(404, "not found\n", send_body=send_body)
            return
        try:
            handle = target.open("rb")
        except OSError:
            self._send_simple(404, "not found\n", send_body=send_body)
            return
        with handle:
            size = os.fstat(handle.fileno()).st_size
            span = parse_range(self.headers.get("Range", ""), size)
            if span == "unsatisfiable":
                self.send_response(416)
                self.send_header("Content-Range", f"bytes */{size}")
                self.send_header("Content-Length", "0")
                self.end_headers()
                return
            if span is None:
                start, length = 0, size
                self.send_response(200)
            else:
                start, end = span
                length = end - start + 1
                self.send_response(206)
                self.send_header("Content-Range", f"bytes {start}-{end}/{size}")
            self.send_header("Content-Type", self._content_type(target))
            self.send_header("Content-Length", str(length))
            self.send_header("Accept-Ranges", "bytes")
            self.end_headers()
            if not send_body or length <= 0:
                return
            handle.seek(start)
            remaining = length
            while remaining > 0:
                chunk = handle.read(min(CHUNK_BYTES, remaining))
                if not chunk:
                    break
                try:
                    self.wfile.write(chunk)
                except (BrokenPipeError, ConnectionResetError):
                    # 客户端中途断开是断点续传的正常现象，不该把服务打挂。
                    return
                remaining -= len(chunk)

    def _is_authorized(self) -> bool:
        if not self.token:
            return True
        return hmac.compare_digest(self.headers.get(TOKEN_HEADER, ""), self.token)

    def _resolve(self, raw_path: str):
        """把请求路径映射到 ROOT 内文件；越界、点路径、目录、白名单外一律 None。"""
        rel_text = unquote(urlsplit(raw_path).path)
        if "\x00" in rel_text:
            return None
        parts = [part for part in rel_text.split("/") if part not in ("", ".")]
        if not parts or ".." in parts or any(part.startswith(".") for part in parts):
            return None
        if parts[0] not in ALLOW_TOP_DIRS:
            return None
        candidate = self.root.joinpath(*parts).resolve()
        if not candidate.is_relative_to(self.root):
            return None
        return candidate if candidate.is_file() else None

    @staticmethod
    def _content_type(path: Path) -> str:
        guessed, _ = mimetypes.guess_type(path.name)
        return guessed or "application/octet-stream"

    def _send_simple(self, code: int, body: str, *, send_body: bool = True) -> None:
        payload = body.encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", "text/plain; charset=utf-8")
        self.send_header("Content-Length", str(len(payload)))
        self.end_headers()
        if send_body:
            try:
                self.wfile.write(payload)
            except (BrokenPipeError, ConnectionResetError):
                pass  # 客户端已断开，无需补救

    def log_message(self, fmt: str, *args) -> None:  # pylint: disable=arguments-differ
        # 只记请求行与状态，不记请求头：Token 不能进日志。
        print(f"[feed] {self.address_string()} {fmt % args}", flush=True)


def build_handler(root: Path, token: str):
    class Handler(FeedHandler):
        pass

    Handler.root = root
    Handler.token = token
    return Handler


def load_token(args: argparse.Namespace) -> str:
    if args.token and args.token_file:
        print("[feed] --token 与 --token-file 同时给出，以 --token-file 为准", file=sys.stderr)
    if args.token_file:
        try:
            return Path(args.token_file).read_text(encoding="utf-8").strip()
        except OSError as exc:
            print(f"[feed] 读取 token 文件失败：{exc}", file=sys.stderr)
            raise SystemExit(2) from exc
    return args.token or ""


def describe_port_holder(port: int) -> str:
    """诊断端口占用者，给出「是不是自己的残留进程」这一决定性信息。"""
    try:
        out = subprocess.run(["ss", "-ltnp"], capture_output=True, text=True, timeout=5).stdout
    except (OSError, subprocess.SubprocessError):
        return f"端口 {port} 已被占用（无法读取占用者：ss 不可用或权限不足）"
    for line in out.splitlines():
        if f":{port} " not in line:
            continue
        match = re.search(r'users:\(\("([^"]+)",pid=(\d+)', line)
        if not match:
            return f"端口 {port} 已被占用（属主不可见：多为其他用户/root 进程）"
        name, pid_text = match.group(1), match.group(2)
        owner = "?"
        try:
            owner = subprocess.run(
                ["ps", "-o", "user=", "-p", pid_text], capture_output=True, text=True, timeout=5
            ).stdout.strip()
        except (OSError, subprocess.SubprocessError):
            pass
        mine = "（是本项目 feed_server 的残留进程，停掉后重启即可）" if name.startswith("python") else ""
        return f"端口 {port} 已被 PID {pid_text}（{name}，属主 {owner}）占用{mine}"
    return f"端口 {port} 绑定失败，但 ss 未列出占用者（可能是瞬时竞争，重试一次）"


def ensure_utf8_stdio() -> None:
    """非 UTF-8 控制台（如 Windows CI 的 cp1252）下也保证中文输出不抛异常。"""
    for name in ("stdout", "stderr"):
        stream = getattr(sys, name, None)
        if stream is None:
            continue
        reconfigure = getattr(stream, "reconfigure", None)
        if callable(reconfigure):
            try:
                reconfigure(encoding="utf-8", errors="replace")
                continue
            except (AttributeError, OSError, ValueError):
                pass
        buffer = getattr(stream, "buffer", None)
        if buffer is not None:
            setattr(sys, name, io.TextIOWrapper(
                buffer, encoding="utf-8", errors="replace", line_buffering=True))


def main(argv=None) -> int:
    ensure_utf8_stdio()
    parser = argparse.ArgumentParser(prog="feed_server.py", description="log_monitor 只读 feed 服务（支持 Range 与 Token）")
    parser.add_argument("--root", default=DEFAULT_ROOT, help="发布根（默认 %(default)s）")
    parser.add_argument("--port", type=int, default=DEFAULT_PORT)
    parser.add_argument("--bind", default="127.0.0.1")
    parser.add_argument("--token", default="", help="要求请求头 X-Feed-Token 匹配；默认关闭")
    parser.add_argument("--token-file", default="", help="从文件读 token（避免出现在 ps 里）")
    args = parser.parse_args(argv)

    root = Path(args.root).resolve()
    if not root.is_dir():
        print(f"[feed] 发布根不存在：{root}", file=sys.stderr)
        return 2
    token = load_token(args)
    handler = build_handler(root, token)

    try:
        httpd = http.server.ThreadingHTTPServer((args.bind, args.port), handler)
    except OSError as exc:
        print(f"[feed] 端口绑定失败 {args.bind}:{args.port} -> {exc}", file=sys.stderr)
        print(f"[feed] {describe_port_holder(args.port)}", file=sys.stderr)
        print(
            "[feed] 处置：若占用者属本项目的 feed_server，停掉它再启动；否则换端口（--port）或改用 nginx 站点。",
            file=sys.stderr,
        )
        return 3
    auth_state = "token 已启用" if token else "token 关闭"
    print(f"[feed] serving {root} at http://{args.bind}:{args.port}/ （{auth_state}，Ctrl+C 停止）", flush=True)
    try:
        httpd.serve_forever()
    except KeyboardInterrupt:
        print("[feed] 收到 Ctrl+C，停止服务", flush=True)
    finally:
        httpd.server_close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
