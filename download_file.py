"""Narrow, opt-in HTTP(S) download capability; no shell or package execution."""
from __future__ import annotations

import base64
import hashlib
import json
import os
import re
import shutil
import ssl
import subprocess
import sys
import tempfile
import time
from contextlib import contextmanager
from pathlib import Path, PureWindowsPath
from urllib.parse import urlsplit
from urllib.error import HTTPError
from urllib.request import HTTPRedirectHandler, ProxyHandler, Request, build_opener

ENABLE_ENV = "CODING_TOOLS_MCP_DOWNLOAD_ONLY"
MAX_BYTES = 32 * 1024**3
LARGE_BYTES = 64 * 1024**2
# The launcher supplies the operator-selected engine; standalone use can use PATH.
ARIA2_PATH = Path(found) if (found := shutil.which("aria2c")) else None


def configure_engine(path: Path | None) -> None:
    global ARIA2_PATH
    found = shutil.which("aria2c") if path is None else None
    ARIA2_PATH = path or (Path(found) if found else None)


def aria2_available() -> bool:
    return ARIA2_PATH is not None and ARIA2_PATH.is_file()


def download_enabled() -> bool:
    return os.environ.get(ENABLE_ENV) == "1"


def validate_url(url: str) -> str:
    parts = urlsplit(url)
    if (parts.scheme not in {"http", "https"} or not parts.hostname
            or parts.username is not None or parts.password is not None
            or any(ord(c) < 32 or ord(c) == 127 for c in url)):
        raise ValueError("Only HTTP(S) file URLs without embedded credentials are accepted.")
    return url


def target_path(root: Path, workdir: str, destination: str) -> Path:
    root = root.resolve(strict=True)
    cwd = (root / workdir).resolve(strict=True)
    if not cwd.is_relative_to(root) or not cwd.is_dir():
        raise ValueError("Download working directory must be inside a writable workspace.")
    path = PureWindowsPath(destination)
    if (not destination or path.anchor or not path.parts
            or any(p in {".", ".."} or p.endswith((".", " "))
                   or re.search(r'[<>:"|?*\x00-\x1f]', p)
                   or re.fullmatch(r'(?i)(CON|PRN|AUX|NUL|COM[0-9¹²³]|LPT[0-9¹²³])(?:\..*)?', p)
                   for p in path.parts)):
        raise ValueError("Destination must be a safe relative file path, without traversal or device names.")
    parent = (cwd / Path(*path.parts[:-1])).resolve(strict=True)
    if not parent.is_relative_to(root) or not parent.is_dir():
        raise ValueError("Destination parent must already exist inside the writable workspace.")
    result = parent / path.name
    if result.exists() or result.is_symlink():
        raise ValueError("Download never overwrites an existing path.")
    return result


def build_download_command(cmd: str, args: dict, root: Path) -> str:
    try:
        values = json.loads(cmd.removeprefix("download-file").strip())
    except ValueError as exc:
        raise ValueError('Use download-file ["https://example.org/file", "relative/file"].') from exc
    if not isinstance(values, list) or len(values) != 2 or not all(isinstance(v, str) for v in values):
        raise ValueError("download-file requires exactly two strings: URL and destination.")
    url, destination = values
    workdir = str(args.get("workdir", args.get("cwd", ".")))
    if "cwd" in args and "workdir" in args and args["cwd"] != args["workdir"]:
        raise ValueError("Conflicting working directories.")
    validate_url(url)
    target_path(root, workdir, destination)
    engine = str(ARIA2_PATH) if ARIA2_PATH else None
    payload = base64.urlsafe_b64encode(json.dumps([str(root), workdir, url, destination, engine]).encode()).decode()
    executable, script = str(Path(sys.executable).resolve()), str(Path(__file__).resolve())
    if any(c in executable + script for c in '%!&|<>^\r\n"'):
        raise ValueError("Unsafe configured executable/script path.")
    return subprocess.list2cmdline([executable, "-I", script, payload])


class SafeRedirect(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        validate_url(newurl)
        return super().redirect_request(req, fp, code, msg, headers, newurl)


def direct_open(url: str, probe: bool = False):
    headers = {"User-Agent": "CodingToolsMCP-FileDownload/2.0", "Accept-Encoding": "identity"}
    if probe:
        headers["Range"] = "bytes=0-0"
    opener = build_opener(ProxyHandler({}), SafeRedirect())
    try:
        response = opener.open(Request(validate_url(url), headers=headers), timeout=30)
    except HTTPError as exc:
        if not probe or exc.code not in (400, 405, 416, 501):
            raise
        exc.close()
        return direct_open(url)
    try:
        validate_url(response.geturl())
        return response
    except Exception:
        response.close()
        raise


def check_size(length: int | None) -> None:
    if length is not None and not 0 <= length <= MAX_BYTES:
        raise ValueError("Download exceeds the 32 GiB limit or reports an invalid size.")


def publish(root: Path, workdir: str, destination: str, target: Path, partial: Path) -> None:
    if target_path(root, workdir, destination) != target:
        raise ValueError("Destination changed during download.")
    if os.name == "nt":
        os.rename(partial, target)
    else:
        os.link(partial, target)


def check_staging_path(path: Path) -> None:
    if path.is_symlink() or (hasattr(path, "is_junction") and path.is_junction()):
        raise ValueError("Download staging paths cannot be links or junctions.")
    if path.exists() and path.is_file() and path.stat().st_nlink != 1:
        raise ValueError("Download staging files cannot be hard links.")


@contextmanager
def staging_lock(path: Path):
    check_staging_path(path)
    with path.open("a+b") as lock:
        if os.name == "nt":
            import msvcrt
            lock.seek(0)
            try:
                msvcrt.locking(lock.fileno(), msvcrt.LK_NBLCK, 1)
            except OSError as exc:
                raise ValueError("A matching download is already running.") from exc
            try:
                yield
            finally:
                lock.seek(0)
                msvcrt.locking(lock.fileno(), msvcrt.LK_UNLCK, 1)
        else:
            import fcntl
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            yield


def transfer_large(root: Path, workdir: str, url: str, final_url: str, destination: str,
                   target: Path, length: int, etag: str | None) -> int:
    # Only resume across calls when a strong source validator is available.
    # Otherwise use a new private staging directory to avoid mixing revisions.
    stable = bool(etag and re.fullmatch(r'"[\x21\x23-\x7e]*"', etag))
    key = hashlib.sha256(json.dumps([target.name, url, length, etag]).encode()).hexdigest()[:32]
    stage = (target.parent / (".mcp-transfer-" + key) if stable else
             Path(tempfile.mkdtemp(dir=target.parent, prefix=".mcp-transfer-")))
    check_staging_path(stage)
    stage.mkdir(exist_ok=True)
    if stage.resolve(strict=True) != stage or not stage.is_dir():
        raise ValueError("Invalid download staging directory.")
    partial = stage / "payload.part"
    control = stage / "payload.part.aria2"
    lock = stage / "transfer.lock"
    for path in (partial, control, lock):
        check_staging_path(path)
        if path.exists() and not path.is_file():
            raise ValueError("Invalid download staging file.")
    completed = False
    try:
        with staging_lock(lock):
            if target_path(root, workdir, destination) != target:
                raise ValueError("Destination changed during download.")
            if partial.exists() and not control.exists():
                # Never treat an unverified orphan as a completed file.
                partial.unlink()
            env = {k: v for k, v in os.environ.items()
                   if k.lower() not in {"http_proxy", "https_proxy", "all_proxy", "ftp_proxy", "no_proxy"}}
            command = [str(ARIA2_PATH), "--no-conf=true", "--enable-rpc=false", "--no-netrc=true",
                       "--check-certificate=true", "--all-proxy=", "--no-proxy=*",
                       "--http-accept-gzip=false", "--user-agent=CodingToolsMCP-FileDownload/2.0",
                       "--follow-torrent=false", "--follow-metalink=false",
                       "--auto-file-renaming=false", "--allow-overwrite=false", "--continue=true",
                       "--file-allocation=none", "--max-connection-per-server=8", "--split=8",
                       "--min-split-size=16M", "--connect-timeout=15", "--timeout=30",
                       "--max-tries=2", "--retry-wait=2", "--summary-interval=5", "--auto-save-interval=5",
                       "--show-console-readout=true",
                       "--console-log-level=warn", "--lowest-speed-limit=1K", "--dir=" + str(stage),
                       "--out=payload.part"]
            if stable:
                command.append("--header=If-Match: " + etag)
            # The bundled Windows aria2 build does not necessarily consult
            # the Windows trust store. Match Python's verified HTTPS probe
            # by supplying its existing trusted CA roots, not by disabling TLS.
            with tempfile.TemporaryDirectory(prefix="aria2-ca-") as cert_dir:
                if os.name == "nt":
                    roots = ssl.create_default_context().get_ca_certs(binary_form=True)
                    if roots:
                        ca_bundle = Path(cert_dir) / "trusted-roots.pem"
                        ca_bundle.write_text("".join(ssl.DER_cert_to_PEM_cert(cert) for cert in roots), encoding="ascii")
                        command.append("--ca-certificate=" + str(ca_bundle))
                command.append(validate_url(final_url))
                print(f"aria2 direct: {length} bytes; up to 8 connections; resume={stable}", flush=True)
                with subprocess.Popen(command, env=env, stdin=subprocess.DEVNULL) as proc:
                    while proc.poll() is None:
                        time.sleep(0.5)
                        if partial.exists() and partial.stat().st_size > length:
                            proc.kill()
                            raise ValueError("Remote file exceeded the probed size.")
                    if proc.returncode:
                        raise RuntimeError(f"aria2 direct download failed (exit {proc.returncode}); no proxy fallback.")
            check_staging_path(partial)
            if control.exists() or not partial.is_file() or partial.stat().st_size != length:
                raise ValueError("Incomplete aria2 download or file size mismatch.")
            publish(root, workdir, destination, target, partial)
            completed = True
    finally:
        # Preserve verified-identity partial state for retries; no completed file is overwritten.
        if completed or not stable:
            try:
                for path in (partial, control, lock):
                    path.unlink(missing_ok=True)
                stage.rmdir()
            except OSError:
                pass  # Cleanup must not turn a completed publication into a reported failure.
    return length


def transfer(root: Path, workdir: str, url: str, destination: str) -> int:
    target = target_path(root, workdir, destination)
    with direct_open(url, probe=True) as probe:
        if probe.status == 206:
            match = re.fullmatch(r"bytes 0-0/(\d+)", probe.headers.get("Content-Range", ""))
            if not match:
                raise ValueError("Invalid range probe response.")
            total = int(match[1])
            check_size(total)
            final_url, etag = probe.geturl(), probe.headers.get("ETag")
        else:
            length = probe.headers.get("Content-Length")
            total = int(length) if length is not None else None
            check_size(total)
            final_url, etag = None, None
    print(f"Direct source size: {total if total is not None else 'unknown'} bytes", flush=True)
    if final_url and total is not None and total >= LARGE_BYTES and aria2_available():
        count = transfer_large(root, workdir, url, final_url, destination, target, total, etag)
        print(f"Downloaded {count} bytes to {target}", flush=True)
        return count
    if total is not None and total >= LARGE_BYTES:
        print("Using direct streaming: range support or configured aria2 engine unavailable.", flush=True)
    temp_path = None
    count = 0
    try:
        with direct_open(url) as response:
            length = response.headers.get("Content-Length")
            check_size(int(length) if length is not None else None)
            if response.status != 200:
                raise ValueError("Expected a complete HTTP file response.")
            with tempfile.NamedTemporaryFile(dir=target.parent, prefix=".mcp-download-", suffix=".part", delete=False) as output:
                temp_path = Path(output.name)
                next_report = time.monotonic() + 5
                while chunk := response.read(1024 * 1024):
                    count += len(chunk)
                    if count > MAX_BYTES:
                        raise ValueError("Download exceeds the 32 GiB limit.")
                    output.write(chunk)
                    if time.monotonic() >= next_report:
                        print(f"Received {count}/{length or '?'} bytes", flush=True)
                        next_report = time.monotonic() + 5
                if length is not None and count != int(length):
                    raise ValueError("Incomplete download.")
                if total is not None and count != total:
                    raise ValueError("File size changed since the probe.")
        publish(root, workdir, destination, target, temp_path)
        print(f"Downloaded {count} bytes from {urlsplit(url).hostname} to {target}", flush=True)
        return count
    finally:
        if temp_path is not None:
            temp_path.unlink(missing_ok=True)


if __name__ == "__main__":
    root, workdir, url, destination, *engine = json.loads(base64.urlsafe_b64decode(sys.argv[1]))
    if engine:
        ARIA2_PATH = Path(engine[0]) if engine[0] else None
    transfer(Path(root), workdir, url, destination)
