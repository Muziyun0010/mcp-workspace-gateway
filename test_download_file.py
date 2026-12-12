"""Local end-to-end smoke test; no external network or model downloads."""
import hashlib
import http.server
import re
import tempfile
import threading
import unittest
from pathlib import Path

import download_file
from executor_config import load_config

download_file.configure_engine(load_config().aria2_path)


class DownloadSmokeTest(unittest.TestCase):
    @unittest.skipUnless(download_file.aria2_available(), "Bundled engine not installed")
    def test_direct_range_and_stream(self):
        data = bytes(range(256)) * (65 * 1024 * 1024 // 256)
        requests = []

        class Handler(http.server.BaseHTTPRequestHandler):
            def do_GET(self):
                payload = data if self.path == '/large' else b'small file'
                first, last = 0, len(payload) - 1
                match = re.fullmatch(r'bytes=(\d+)-(\d*)', self.headers.get('Range', ''))
                if match and self.path == '/large':
                    first = int(match[1])
                    last = min(last, int(match[2])) if match[2] else last
                    self.send_response(206)
                    self.send_header('Content-Range', f'bytes {first}-{last}/{len(payload)}')
                    requests.append((first, last))
                else:
                    self.send_response(200)
                self.send_header('Content-Length', str(last - first + 1))
                self.send_header('ETag', '"local-smoke-test"')
                self.send_header('Accept-Ranges', 'bytes')
                self.end_headers()
                try:
                    self.wfile.write(memoryview(payload)[first:last + 1])
                except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError):
                    pass

            def log_message(self, *args):
                pass

        with http.server.ThreadingHTTPServer(('127.0.0.1', 0), Handler) as server:
            thread = threading.Thread(target=server.serve_forever, daemon=True)
            thread.start()
            try:
                with tempfile.TemporaryDirectory(dir=Path(__file__).resolve().parent, prefix='下载验证-') as directory:
                    root = Path(directory)
                    url = f'http://127.0.0.1:{server.server_port}'
                    self.assertEqual(download_file.transfer(root, '.', url + '/large', '权重.bin'), len(data))
                    self.assertEqual(hashlib.sha256((root / '权重.bin').read_bytes()).digest(), hashlib.sha256(data).digest())
                    self.assertGreater(len(requests), 2, requests)
                    self.assertEqual(download_file.transfer(root, '.', url + '/small', 'small.txt'), 10)
                    self.assertEqual((root / 'small.txt').read_bytes(), b'small file')
                    with self.assertRaises(ValueError):
                        download_file.transfer(root, '.', url + '/small', 'small.txt')
                    print(f'Range requests: {requests}', flush=True)
            finally:
                server.shutdown()
                thread.join()


if __name__ == '__main__':
    unittest.main()
