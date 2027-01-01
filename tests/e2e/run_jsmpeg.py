"""Compare stock and installed web assets in the same browser with a warm cache."""
import argparse
import hashlib
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
from pathlib import Path
import subprocess
import tempfile
import threading
from urllib.parse import urlsplit

from playwright.sync_api import sync_playwright

ROOT = Path(__file__).resolve().parents[2]
PLAYER = 'assets/BirdseyeLivePlayer-CDw_uBEW.js'
TEST = Path(__file__).with_name('jsmpeg_lifecycle.js').read_text()


class Web(BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass

    def do_GET(self):
        path = urlsplit(self.path).path.lstrip('/') or 'index.html'
        if '..' in path.split('/') or not (path == 'index.html' or path.startswith('assets/')):
            self.send_error(404)
            return
        file = self.server.web / path
        if not file.is_file():
            self.send_error(404)
            return
        data = file.read_bytes()
        if path == PLAYER:
            self.server.loads.append(self.path)
        # Mirror Frigate's Nginx base-path substitution and one-year asset cache.
        content_type = {'.html': 'text/html', '.js': 'application/javascript', '.css': 'text/css'}
        if file.suffix in content_type:
            data = data.replace(b'/BASE_PATH/', b'/')
        self.send_response(200)
        self.send_header('Content-Type', content_type.get(file.suffix, 'application/octet-stream'))
        self.send_header('Cache-Control', 'no-store' if path == 'index.html' else 'public, max-age=31536000')
        self.send_header('Content-Length', str(len(data)))
        self.end_headers()
        self.wfile.write(data)


def exercise(stock, fixed, engine='webkit', channel=None):
    def files(web):
        return {p.relative_to(web).as_posix(): hashlib.sha256(p.read_bytes()).hexdigest()
                for p in web.rglob('*') if p.is_file()}

    before, after = files(stock), files(fixed)
    assert before.keys() == after.keys()
    assert {p for p in before if before[p] != after[p]} == {'index.html', PLAYER}
    with ThreadingHTTPServer(('127.0.0.1', 0), Web) as server, sync_playwright() as pw:
        server.loads = []
        threading.Thread(target=server.serve_forever, daemon=True).start()
        browser = getattr(pw, engine).launch(channel=channel)
        page = browser.new_page()
        url = f'http://127.0.0.1:{server.server_port}/'
        result = {'engine': engine, 'version': browser.version, 'requests': server.loads}
        try:
            for name, web in [('stock', stock), ('fixed', fixed)]:
                server.web = web
                if name == 'stock':
                    page.goto(url, wait_until='domcontentloaded')
                    page.evaluate("localStorage.setItem('synthetic-preference', 'preserve')")
                else:
                    page.reload(wait_until='domcontentloaded')
                    assert page.evaluate("localStorage.getItem('synthetic-preference')") == 'preserve'
                sample = page.evaluate(TEST)
                sample['sha256'] = (before if name == 'stock' else after)[PLAYER]
                result[name] = sample
                print(name, sample, flush=True)
                expected = sample['cycles'] + 1 if name == 'stock' else 0
                assert sample['detached'] == expected
                assert sample['remaining'] == (expected if name == 'stock' else 1)
            assert '/' + PLAYER in server.loads
            assert '/' + PLAYER + '?v=' + after[PLAYER][:16] in server.loads
            return result
        finally:
            browser.close()
            server.shutdown()


def extract(image, dest):
    container = subprocess.check_output(
        ['docker', 'create', '--network=none', '--entrypoint', '/bin/true', image],
        text=True).strip()
    try:
        subprocess.run(['docker', 'cp', container + ':/opt/frigate/web', str(dest)], check=True)
    finally:
        subprocess.run(['docker', 'rm', '-v', container], check=True)


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument('variant', choices=['intel', 'nvidia'])
    variant = parser.parse_args().variant
    lock = json.loads((ROOT / 'upstream-lock.json').read_text())[variant]
    original = lock['image'] + '@' + lock['digest']
    image = json.loads((ROOT / variant / 'app.json').read_text())['image']
    out = ROOT / 'e2e-artifacts' / ('jsmpeg-' + variant)
    out.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory() as directory:
        stock, fixed = Path(directory) / 'stock', Path(directory) / 'fixed'
        extract(original, stock)
        extract(image, fixed)
        result = exercise(stock, fixed)
        candidate_id = subprocess.check_output(
            ['docker', 'image', 'inspect', '--format', '{{.Id}}', image], text=True).strip()
        result.update(original=original, candidate=image, candidate_id=candidate_id,
                      revision=subprocess.check_output(['git', 'rev-parse', 'HEAD'], text=True).strip())
        (out / 'lifecycle.json').write_text(json.dumps(result, indent=2) + '\n')


if __name__ == '__main__':
    main()
