#!/usr/bin/env python3
"""First-run setup, engine side (engine/setup/), against a local HTTPS test server. No real internet, never the real home folder.

  derived/app-build/mac-venv/bin/python -B app/tests/test_setup.py [-v] [Class.test_name]
  LASTBOOK_FULL_DISK=1 ...   also runs the full-disk case on a small disk image (hdiutil, macOS only)

The test server lives only in this file: it serves a small fake pack and model over HTTPS on 127.0.0.1 with a certificate made
for the run, and can cut the connection mid-file, send wrong bytes, change the file's ETag, ignore Range, or redirect anywhere.
The product's allowlist is not touched: tests pass their own `allowed` and TLS context to the downloader. Never packaged.
"""
import hashlib, http.server, importlib.util, io, json, os, shutil, signal, socketserver, sqlite3, ssl, subprocess, sys, threading, time, unittest, zipfile
from pathlib import Path
from unittest import mock

sys.dont_write_bytecode = True
HERE = Path(__file__).resolve().parent
ROOT = HERE.parents[1]
sys.path[:0] = [str(HERE.parent), str(ROOT)]
# Lastbook ES: the job tests must not put this checkout's own Spanish add-on (derived/spain-library) into their fake libraries.
os.environ['LASTBOOK_SPAIN_LIBRARY'] = str(HERE / 'no-spain-library')
from engine.setup import api, download, hardware, install, manifest  # noqa: E402
from app.tests import shorttemp  # noqa: E402

ALLOWED = {'127.0.0.1'}     # an address, not 'localhost': Windows tries ::1 first, which the test server does not listen on
MiB = 1024 * 1024


# ------------------------------------------------------------------------------------------------------------ test data --
def make_pack(path, files=None, extra=None):
    """A zip shaped like a real pack: everything under LastbookData/, stored."""
    files = files or {'library-data/catalog.json': b'{"records": []}', 'pack.json': b'{"name": "small"}',
                      'library-data/big.bin': os.urandom(3 * MiB), 'derived/geo/map.sqlite': os.urandom(MiB)}
    with zipfile.ZipFile(path, 'w', zipfile.ZIP_STORED) as z:
        z.writestr('LastbookData/', b'')
        for name, data in files.items():
            z.writestr('LastbookData/' + name, data)
        for info, data in (extra or []):
            z.writestr(info, data)
    return sum(len(v) for v in files.values()) + sum(len(d) for _, d in (extra or []))


def sha(b):
    return hashlib.sha256(b).hexdigest()


class Files:
    """What the test server serves, and how it misbehaves. name -> bytes."""

    def __init__(self):
        self.data, self.etag, self.log = {}, {}, []
        self.cut_after = {}       # name -> bytes after which the next answer is cut (once per entry in the list)
        self.corrupt = {}         # name -> how many more answers carry a flipped byte
        self.ignore_range = set()
        self.ignore_once = {}     # name -> how many more Range requests get a 200 with the whole file
        self.redirect = {}        # name -> Location
        self.pace = 0             # seconds to sleep per 64 KiB
        self.lock = threading.Lock()


class Handler(http.server.BaseHTTPRequestHandler):
    protocol_version = 'HTTP/1.1'

    def log_message(self, *a):
        pass

    def do_GET(self):
        F = self.server.files
        name = self.path.split('?')[0].lstrip('/')
        with F.lock:
            F.log.append((name, self.headers.get('Range'), self.headers.get('If-Range')))
        if name in F.redirect:
            self.send_response(302)
            self.send_header('Location', F.redirect[name])
            self.send_header('Content-Length', '0')
            self.end_headers()
            return
        if name not in F.data:
            self.send_response(404)
            self.send_header('Content-Length', '0')
            self.end_headers()
            return
        body = F.data[name]
        with F.lock:
            if F.corrupt.get(name):
                F.corrupt[name] -= 1
                body = bytes([body[0] ^ 0xff]) + body[1:]
        start, rng = 0, self.headers.get('Range')
        once = False
        with F.lock:
            if rng and F.ignore_once.get(name):
                F.ignore_once[name] -= 1
                once = True
        if rng and name not in F.ignore_range and not once:     # like R2: If-Range is ignored
            start = int(rng.split('=')[1].split('-')[0])
            self.send_response(206)
            self.send_header('Content-Range', f'bytes {start}-{len(body) - 1}/{len(body)}')
        else:
            self.send_response(200)
        self.send_header('Content-Length', str(len(body) - start))
        self.send_header('ETag', F.etag.get(name, '"e1"'))
        self.send_header('Accept-Ranges', 'bytes')
        self.end_headers()
        cut = None
        with F.lock:
            if F.cut_after.get(name):
                cut = F.cut_after[name].pop(0)
        sent = start
        try:
            while sent < len(body):
                n = min(64 * 1024, len(body) - sent)
                if cut is not None and sent + n > cut:
                    self.wfile.write(body[sent:cut])
                    self.wfile.flush()
                    self.close_connection = True
                    self.connection.shutdown(2)
                    return
                self.wfile.write(body[sent:sent + n])
                sent += n
                if F.pace:
                    time.sleep(F.pace)
        except (BrokenPipeError, ConnectionResetError, OSError):
            return


class TLSServer(socketserver.ThreadingMixIn, http.server.HTTPServer):
    daemon_threads = True
    allow_reuse_address = True

    def handle_error(self, request, client_address):
        """A client that pauses, cancels or is killed drops its connection, which is what these tests ask for. On Windows the
        server's next read then raises ConnectionResetError, and the default handler prints a traceback into a passing run.
        Anything else is still printed."""
        if not isinstance(sys.exception(), ConnectionError):
            super().handle_error(request, client_address)


def certificate(folder):
    key, crt = folder / 'key.pem', folder / 'cert.pem'
    subprocess.run(['openssl', 'req', '-x509', '-newkey', 'rsa:2048', '-nodes', '-days', '1', '-subj', '/CN=localhost',
                    '-addext', 'subjectAltName=DNS:localhost,IP:127.0.0.1', '-keyout', str(key), '-out', str(crt)],
                   check=True, capture_output=True)
    return key, crt


def start_server(folder, files):
    key, crt = certificate(folder)
    srv = TLSServer(('127.0.0.1', 0), Handler)
    sctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    sctx.load_cert_chain(crt, key)
    srv.socket = sctx.wrap_socket(srv.socket, server_side=True)
    srv.files = files
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    cctx = ssl.create_default_context(cafile=str(crt))
    return srv, cctx, f'https://127.0.0.1:{srv.server_address[1]}'


class Control:
    def __init__(self):
        self.ev = threading.Event()

    def check(self):
        pass


# ------------------------------------------------------------------------------------------------------------- base --
class Base(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmp_class = shorttemp.mkdtemp('lastbook-setup-srv-')
        cls.files = Files()
        cls.srv, cls.ctx, cls.base = start_server(cls.tmp_class, cls.files)

    @classmethod
    def tearDownClass(cls):
        cls.srv.shutdown()
        shutil.rmtree(cls.tmp_class, ignore_errors=True)

    def setUp(self):
        F = self.files
        F.data.clear(); F.etag.clear(); F.log.clear(); F.cut_after.clear(); F.corrupt.clear(); F.ignore_range.clear(); F.ignore_once.clear(); F.redirect.clear()
        F.pace = 0
        self.tmp = shorttemp.mkdtemp('lastbook-setup-')
        self.home = self.tmp / 'home'
        for d in ('Downloads', 'Documents', 'Desktop'):
            (self.home / d).mkdir(parents=True)
        self.settings = self.tmp / 'settings'
        self.parent = self.tmp / 'place'
        zpath = self.tmp / 'Lastbook-Small.zip'
        self.installed = make_pack(zpath)
        self.zip = zpath.read_bytes()
        self.model = os.urandom(2 * MiB + 123)
        F.data['Lastbook-Small.zip'] = self.zip
        F.data['model.gguf'] = self.model
        self.marked = []
        self.llm = mock.Mock()
        self.llm.mark_checked = lambda p, sha256: self.marked.append((str(p), sha256))
        self.llm.LOCAL = None

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def manifest(self, zip_sha=None, model_sha=None):
        m = {'version': 1, 'published': '2026-11-12',
             'packs': [{'id': 'small', 'title': 'Small', 'summary': 's', 'records': 3, 'installed_bytes': self.installed, 'available': True,
                        'files': [{'name': 'Lastbook-Small.zip', 'url': f'{self.base}/Lastbook-Small.zip', 'size': len(self.zip),
                                   'sha256': zip_sha or sha(self.zip), 'kind': 'zip'}]},
                       {'id': 'all', 'title': 'All', 'available': False, 'files': []}],
             'models': [{'id': 'gemma', 'title': 'Gemma', 'file': 'model.gguf', 'url': f'{self.base}/model.gguf', 'size': len(self.model),
                         'sha256': model_sha or sha(self.model), 'memory_bytes': 19_027_384_256, 'available': True}]}
        v = manifest.validate(m, ALLOWED)
        self.assertIsNotNone(v)
        return manifest.Manifest(bundled=v, remote=None, allowed=ALLOWED, context=self.ctx)

    def setup(self, mode='first-run', current=None, **kw):
        kw.setdefault('manifest', self.manifest())
        return api.Setup(mode, self.settings, self.parent, current=current, allowed=ALLOWED, context=self.ctx, home=self.home,
                         llm_local=self.llm, **kw)

    def wait(self, s, states=('done', 'failed', 'paused'), timeout=60):
        t0 = time.time()
        while time.time() - t0 < timeout:
            j = s.public_job()
            if j and j['state'] in states:
                if s.thread:
                    s.thread.join(10)
                return s.public_job()
            time.sleep(0.02)
        self.fail(f'job never reached {states}: {s.public_job()}')


def fast_backoff():
    return mock.patch.object(download, 'BACKOFF', (0.05,) * 6)


# ----------------------------------------------------------------------------------------------------------- tests --
class Allowlist(unittest.TestCase):
    def test_product_hosts(self):
        ok = ['https://downloads.lastbook.org/1.0.0/Lastbook-Small.zip',
              'https://huggingface.co/unsloth/x/resolve/abc/f.gguf?download=true', 'https://cas-bridge.xethub.hf.co/xet-bridge-us/abc?X-Amz=1',
              'https://us.gcp.cdn.hf.co/x']
        bad = ['http://downloads.lastbook.org/x', 'https://downloads.lastbook.org:8443/x', 'https://evil.com/x', 'https://hf.co.evil.com/x',
               'https://user:pw@downloads.lastbook.org/x', 'https://lastbook.org/x', 'https://other.r2.dev/x', 'https://pub-28c3cc06eb774c5cac057e6c9343efbd.r2.dev/x.zip', 'ftp://huggingface.co/x',
               'https://.hf.co/x', 'https://localhost/x', 'https://127.0.0.1/x', 'file:///etc/passwd', 'https://downloads.lastbook.org.evil.com/x']
        for u in ok:
            self.assertTrue(download.url_allowed(u), u)
        for u in bad:
            self.assertFalse(download.url_allowed(u), u)

    def test_github_release_hosts(self):
        """Lastbook ES: the community maps are assets of this fork's GitHub releases. github.com redirects to release-assets
        (objects before 2025); nothing else under github.com or githubusercontent.com is reachable."""
        for h in ('github.com', 'release-assets.githubusercontent.com', 'objects.githubusercontent.com'):
            self.assertTrue(download.host_allowed(h), h)
        for h in ('raw.githubusercontent.com', 'gist.github.com', 'api.github.com', 'githubusercontent.com', 'evilgithub.com', 'github.com.evil.com'):
            self.assertFalse(download.host_allowed(h), h)
        self.assertTrue(download.url_allowed('https://github.com/ignFT37/Lastbook-ES-PT/releases/download/v1.0.0/Lastbook-Map-ES-RI.zip'))
        self.assertFalse(download.url_allowed('http://github.com/ignFT37/Lastbook-ES-PT/releases/download/v1.0.0/Lastbook-Map-ES-RI.zip'))
        self.assertFalse(download.url_allowed('https://github.com:8443/x'))

    def test_map_hosts_in_the_product(self):
        """A map may come from Lastbook's download site or this fork's GitHub releases, a model only from Hugging Face."""
        def entry(url):
            return {'version': 1, 'maps': [{'id': 'ES-RI', 'available': True, 'installed_bytes': 5,
                                            'files': [{'name': 'Lastbook-Map-ES-RI.zip', 'url': url, 'size': 1, 'sha256': '0' * 64}]}], 'packs': [], 'models': []}
        self.assertIsNotNone(manifest.validate(entry('https://github.com/ignFT37/Lastbook-ES-PT/releases/download/v1.0.0/Lastbook-Map-ES-RI.zip')))
        self.assertIsNotNone(manifest.validate(entry('https://downloads.lastbook.org/maps/Lastbook-Map-ES-RI.zip')))
        self.assertIsNone(manifest.validate(entry('https://release-assets.githubusercontent.com/x')))     # reached by redirect, never named
        self.assertIsNone(manifest.validate(entry('https://evil.com/Lastbook-Map-ES-RI.zip')))
        model = {'version': 1, 'maps': [], 'packs': [], 'models': [{'id': 'm', 'file': 'm.gguf', 'url': 'https://github.com/x/y/m.gguf', 'size': 1,
                                                                     'sha256': '1' * 64, 'memory_bytes': 1}]}
        self.assertIsNone(manifest.validate(model))

    def test_no_proxy(self):
        """http.client takes no proxy from the environment: a request with HTTPS_PROXY set still goes to the host named."""
        import inspect
        src = inspect.getsource(download)
        self.assertNotIn('urllib.request', src)
        self.assertNotIn('ProxyHandler', src)
        self.assertNotIn('set_tunnel', src)

    def test_only_module_with_connections(self):
        """In engine/setup/, only download.py touches http.client, socket connections or urllib.request."""
        for p in (ROOT / 'engine' / 'setup').glob('*.py'):
            if p.name == 'download.py':
                continue
            t = p.read_text(encoding='utf-8')
            for word in ('http.client', 'urllib.request', 'socket.create_connection', 'HTTPSConnection', 'import socket'):
                self.assertNotIn(word, t, f'{p.name}: {word}')

    def test_bundled_manifest_urls(self):
        p = ROOT / 'derived' / 'release' / 'setup' / 'manifest-v1.json'
        if not p.is_file():
            self.skipTest('no bundled manifest built yet (packaging/release_manifest.py)')
        m = manifest.validate(json.loads(p.read_text()))
        self.assertIsNotNone(m)
        self.assertTrue(m['models'] and m['packs'])

    def test_fetched_manifest_keeps_bundled_entries(self):
        bundled = manifest.validate({'version': 1, 'published': '2026-11-12', 'packs': [
            {'id': 'small', 'available': True, 'installed_bytes': 5, 'files': [{'name': 'a.zip', 'url': 'https://downloads.lastbook.org/a.zip', 'size': 1, 'sha256': '0' * 64}]}],
            'models': [{'id': 'gemma', 'file': 'm.gguf', 'url': 'https://huggingface.co/m', 'size': 1, 'sha256': '1' * 64, 'memory_bytes': 1}]})
        fetched = manifest.validate({'version': 1, 'published': '2026-11-13', 'packs': [
            {'id': 'medium', 'available': True, 'installed_bytes': 9, 'files': [{'name': 'b.zip', 'url': 'https://downloads.lastbook.org/b.zip', 'size': 2, 'sha256': '2' * 64}]},
            {'id': 'small', 'title': 'Small v2', 'available': True, 'installed_bytes': 6, 'files': [{'name': 'a.zip', 'url': 'https://downloads.lastbook.org/a.zip', 'size': 3, 'sha256': '3' * 64}]}],
            'models': []})
        m = manifest.Manifest(bundled=bundled, remote='https://downloads.lastbook.org/manifest-v1.json')
        with mock.patch.object(download, 'fetch_small', lambda *a, **k: json.dumps(fetched).encode()):
            m._fetch()
        self.assertEqual(m.source, 'fetched')
        self.assertEqual([p['id'] for p in m.current['packs']], ['medium', 'small'])
        self.assertEqual(m.pack('small')['title'], 'small')             # in both: the bundled entry is pinned (audit E1)
        self.assertEqual(m.pack('small')['files'][0]['sha256'], '0' * 64)
        self.assertEqual(m.model()['id'], 'gemma')                        # fetched had none: the bundled one stays

    def test_fetched_manifest_rules(self):
        m = {'version': 1, 'packs': [{'id': 'small', 'available': True, 'installed_bytes': 5,
                                      'files': [{'name': 'a.zip', 'url': 'https://evil.com/a.zip', 'size': 1, 'sha256': '0' * 64}]}], 'models': []}
        self.assertIsNone(manifest.validate(m))
        m['packs'][0]['files'][0]['url'] = 'https://downloads.lastbook.org/a.zip'
        self.assertIsNotNone(manifest.validate(m))
        self.assertIsNone(manifest.validate({**m, 'version': 2}))
        m['packs'][0]['files'][0]['name'] = '../a.zip'
        self.assertIsNone(manifest.validate(m))


class Downloads(Base):
    def dl(self, name, sha256=None, size=None, control=None):
        data = self.files.data[name]
        return download.Download(f'{self.base}/{name}', self.tmp / 'dl' / name, size or len(data), sha256 or sha(data),
                                 control or download.Control(), allowed=ALLOWED, context=self.ctx)

    def test_plain(self):
        p = self.dl('model.gguf').run()
        self.assertEqual(Path(p).read_bytes(), self.model)
        self.assertFalse(Path(p + '.part').exists())

    def test_cut_mid_file_resumes_with_range(self):
        self.files.cut_after['model.gguf'] = [700_000, 1_500_000]
        with fast_backoff():
            p = self.dl('model.gguf').run()
        self.assertEqual(sha(Path(p).read_bytes()), sha(self.model))
        ranges = [r for n, r, _ in self.files.log if n == 'model.gguf']
        self.assertEqual(ranges[0], None)
        self.assertTrue(all(r and r.startswith('bytes=') for r in ranges[1:]), ranges)
        self.assertEqual(len(ranges), 3)

    def test_etag_changed_starts_over(self):
        """R2 answers 206 whatever If-Range says, so the ETag is compared here."""
        d = self.dl('model.gguf')
        os.makedirs(os.path.dirname(d.part), exist_ok=True)
        Path(d.part).write_bytes(b'x' * 600_000)          # bytes of an older copy of the file
        Path(d.meta).write_text(json.dumps({'url': d.url, 'size': d.size, 'sha256': d.sha256, 'etag': '"old"', 'bytes_done': 600_000}))
        self.files.etag['model.gguf'] = '"new"'
        d.run()
        self.assertEqual(Path(d.dest).read_bytes(), self.model)
        self.assertEqual([r for _, r, _ in self.files.log], ['bytes=600000-', None])   # tried to resume, then started over

    def test_server_ignores_range(self):
        """A 200 with the whole file to a resume (seen on downloads.lastbook.org for minutes after an upload): after one more ask,
        the .part is emptied, the hash and the progress start from 0, and nothing is appended."""
        self.files.cut_after['model.gguf'] = [500_000]
        self.files.ignore_range.add('model.gguf')
        seen, sizes = [], []
        d = self.dl('model.gguf')
        d.progress = lambda done, total, phase: (seen.append(done), sizes.append(os.path.getsize(d.part)))
        real = download.Download._fetch

        def watched(self_, start, etag, h, ctx):
            sizes.append(('fetch from', start, os.path.getsize(self_.part)))
            return real(self_, start, etag, h, ctx)
        with fast_backoff(), mock.patch.object(download.Download, '_fetch', watched):
            p = d.run()
        self.assertEqual(Path(p).read_bytes(), self.model)
        self.assertEqual([r for _, r, _ in self.files.log], [None, 'bytes=500000-', 'bytes=500000-', None])   # asked again once, then from 0
        fetches = [x for x in sizes if isinstance(x, tuple)]
        self.assertEqual(fetches[-1], ('fetch from', 0, 0))              # the .part emptied before the fresh start
        restart = max(i for i, x in enumerate(seen) if x < 500_000)
        self.assertLess(seen[restart], 500_000)                          # progress counted again from 0
        self.assertTrue(all(isinstance(x, tuple) or x <= len(self.model) for x in sizes))   # never longer than the file: no append

    def test_wrong_checksum(self):
        d = self.dl('model.gguf', sha256='0' * 64)
        with self.assertRaises(download.BadChecksum):
            d.run()
        self.assertFalse(Path(d.part).exists())

    def test_redirects(self):
        self.files.redirect['a'] = f'{self.base}/model.gguf'
        d = download.Download(f'{self.base}/a', self.tmp / 'x', len(self.model), sha(self.model), download.Control(), allowed=ALLOWED, context=self.ctx)
        self.assertEqual(Path(d.run()).read_bytes(), self.model)
        for where in ('https://evil.example/model.gguf', f'http://127.0.0.1:{self.srv.server_address[1]}/model.gguf'):
            self.files.redirect['b'] = where
            d = download.Download(f'{self.base}/b', self.tmp / 'y', 10, '0' * 64, download.Control(), allowed=ALLOWED, context=self.ctx)
            with self.assertRaises(download.Failed) as e:
                d.run()
            self.assertEqual(e.exception.code, 'network')
        self.files.redirect['c'] = f'{self.base}/c'
        d = download.Download(f'{self.base}/c', self.tmp / 'z', 10, '0' * 64, download.Control(), allowed=ALLOWED, context=self.ctx)
        with self.assertRaises(download.Failed):
            d.run()

    def test_refuses_unknown_host_before_connecting(self):
        d = download.Download('https://example.com/x', self.tmp / 'x', 10, '0' * 64, download.Control())
        with self.assertRaises(download.Failed):
            d.run()

    def test_untrusted_certificate(self):
        """A server whose chain ends outside roots.pem (this test's own CA) is refused at once, with the product's own context."""
        d = download.Download(f'{self.base}/model.gguf', self.tmp / 'x', len(self.model), sha(self.model), download.Control(), allowed=ALLOWED)
        t0 = time.time()
        with self.assertRaises(download.Failed) as e:
            d.run()
        self.assertEqual(e.exception.code, 'network')
        self.assertIn('could not confirm it is talking to the download server', e.exception.message)
        self.assertLess(time.time() - t0, 5)          # no retries

    def test_roots_only(self):
        ctx = download.tls_context()
        self.assertEqual(ctx.cert_store_stats()['x509_ca'], 15)      # roots.pem and nothing from the system (Lastbook ES: 11 + 4 for GitHub)
        self.assertEqual(ctx.minimum_version, ssl.TLSVersion.TLSv1_2)
        self.assertTrue(ctx.check_hostname)
        text = download.roots_path().read_text()
        self.assertNotRegex(text.lower(), 'emudhra|emsign')
        with mock.patch.object(download, 'roots_path', lambda: Path('/nonexistent/roots.pem')), self.assertRaises(download.Failed):
            download.tls_context()

    def test_one_stray_200_does_not_restart(self):
        self.files.cut_after['model.gguf'] = [700_000]
        self.files.ignore_once['model.gguf'] = 1
        with fast_backoff():
            p = self.dl('model.gguf').run()
        self.assertEqual(Path(p).read_bytes(), self.model)
        self.assertEqual([r for _, r, _ in self.files.log], [None, 'bytes=700000-', 'bytes=700000-'])   # asked again, not from 0

    def test_pause_mid_file(self):
        self.files.pace = 0.01
        c = download.Control()
        d = self.dl('model.gguf', control=c)
        threading.Timer(0.1, c.stop, ['paused']).start()
        with self.assertRaises(download.Stopped):
            d.run()
        self.assertGreater(d.done_bytes(), 0)
        self.assertLess(d.done_bytes(), len(self.model))
        self.files.pace = 0
        d.control = download.Control()
        self.assertEqual(Path(d.run()).read_bytes(), self.model)


class Unpacking(Base):
    def bad_zip(self, info, data=b'x'):
        p = self.tmp / 'bad.zip'
        make_pack(p, {'library-data/catalog.json': b'{}'}, [(info, data)])
        return p

    def test_guards(self):
        cases = ['LastbookData/../../escape.txt', '/etc/evil', 'Other/x', 'LastbookData\\..\\x', 'C:/x']
        link = zipfile.ZipInfo('LastbookData/link')
        link.external_attr = (0o120777 << 16)
        for case in cases + [link]:
            p = self.bad_zip(case)
            with self.assertRaises(install.Refused, msg=str(case)):
                install.unpack(p, self.tmp / 'out', 10 * MiB, Control(), lambda d, t: None)
        self.assertFalse((self.tmp / 'escape.txt').exists())
        self.assertFalse((self.tmp / 'out' / 'LastbookData' / 'library-data').exists())   # nothing written: every member is checked first

    def test_compression_and_overlap(self):
        p = self.tmp / 'bz.zip'
        with zipfile.ZipFile(p, 'w') as z:
            z.writestr('LastbookData/library-data/catalog.json', b'{}', compress_type=zipfile.ZIP_BZIP2)
        with self.assertRaises(install.Refused):
            install.check_zip(p)
        ok = self.tmp / 'ok.zip'
        with zipfile.ZipFile(ok, 'w') as z:
            z.writestr('LastbookData/library-data/catalog.json', b'{}' * 1000)
            z.writestr('LastbookData/library-data/b.bin', b'x' * 5000)
        install.check_zip(ok)                       # a normal zip passes
        data = bytearray(ok.read_bytes())           # point the second entry's central record at the first one's bytes
        cd = data.rfind(b'PK\x01\x02')
        data[cd + 42:cd + 46] = (0).to_bytes(4, 'little')
        bad = self.tmp / 'overlap.zip'
        bad.write_bytes(bytes(data))
        with self.assertRaises(install.Refused):
            install.check_zip(bad)

    def test_member_stops_at_its_size(self):
        p = self.tmp / 'Lastbook-Small.zip'
        real = zipfile.ZipFile.open

        def longer(self_, info, *a, **k):          # a member that yields more bytes than it declares
            f = real(self_, info, *a, **k)
            extra = [b'more than it says']
            r = f.read
            f.read = lambda n=-1: r(n) or (extra.pop() if extra else b'')
            return f
        with mock.patch.object(zipfile.ZipFile, 'open', longer), self.assertRaises(install.Refused):
            install.unpack(p, self.tmp / 'out', self.installed, Control(), lambda d, t: None)

    def test_size_check(self):
        p = self.tmp / 'Lastbook-Small.zip'
        with self.assertRaises(install.Refused):
            install.unpack(p, self.tmp / 'out', self.installed // 2, Control(), lambda d, t: None)

    def test_resume_skips_whole_files(self):
        p = self.tmp / 'Lastbook-Small.zip'
        out = self.tmp / 'out'
        lib = install.unpack(p, out, self.installed, Control(), lambda d, t: None)
        big = lib / 'library-data' / 'big.bin'
        t = big.stat().st_mtime_ns
        (lib / 'derived' / 'geo' / 'map.sqlite').unlink()
        (lib / 'derived' / 'geo' / 'map.sqlite.partial').write_bytes(b'half')
        install.unpack(p, out, self.installed, Control(), lambda d, t: None)
        self.assertEqual(big.stat().st_mtime_ns, t)
        self.assertEqual((lib / 'derived' / 'geo' / 'map.sqlite').stat().st_size, MiB)


class Jobs(Base):
    def test_first_run_end_to_end(self):
        s = self.setup()
        st = s.state()
        self.assertEqual(st['mode'], 'first-run')
        self.assertEqual(st['recommend']['pack'], 'small')
        self.assertNotIn('url', json.dumps(st['manifest']))
        j = s.start('small', True)
        self.assertIsNone(j.get('error'), j)
        j = self.wait(s)
        self.assertEqual(j['state'], 'done', j)
        self.assertEqual([i['state'] for i in j['items']], ['done', 'done'])
        work = self.parent / 'LastbookData.setup'
        self.assertTrue(api._pending_file(self.settings).is_file())         # in the app's settings, not the work folder
        self.assertFalse((work / install.PENDING).exists())
        self.assertFalse((work / 'downloads' / 'Lastbook-Small.zip').exists())   # deleted once unpacked
        self.assertFalse((self.parent / 'LastbookData').exists())               # nothing in place until the switch
        finished = []
        s.on_finish = finished.append
        self.assertEqual(s.finish()['folder'], str(self.parent / 'LastbookData'))
        time.sleep(0.6)
        self.assertEqual(finished, [str(self.parent / 'LastbookData')])
        lib, note = api.startup(self.settings)                     # what main.py does on the next start
        self.assertEqual(lib, self.parent / 'LastbookData')
        self.assertTrue((lib / 'library-data' / 'catalog.json').is_file())
        self.assertEqual((lib / 'models' / 'model.gguf').read_bytes(), self.model)
        self.assertEqual(note['model_file'], str(lib / 'models' / 'model.gguf'))
        with mock.patch.dict(sys.modules, {'llm_local': self.llm}):
            api.opened(self.settings, lib, note)
        self.assertEqual(self.marked, [(str(lib / 'models' / 'model.gguf'), sha(self.model))])   # the digest setup matched, carried through the switch
        self.assertFalse(work.exists())
        self.assertEqual(json.loads((lib / 'setup-pack.json').read_text())['pack'], 'small')

    def test_corrupt_once_then_good(self):
        self.files.corrupt['Lastbook-Small.zip'] = 1
        s = self.setup()
        s.start('small', False)
        j = self.wait(s)
        self.assertEqual(j['state'], 'done', j)
        self.assertEqual(len([1 for n, _, _ in self.files.log if n == 'Lastbook-Small.zip']), 2)

    def test_corrupt_twice_fails_checksum(self):
        s = self.setup(manifest=self.manifest(zip_sha='1' * 64))
        s.start('small', False)
        j = self.wait(s)
        self.assertEqual(j['state'], 'failed')
        self.assertEqual(j['error']['code'], 'checksum')
        self.assertEqual(len([1 for n, _, _ in self.files.log if n == 'Lastbook-Small.zip']), 2)
        self.assertFalse((self.parent / 'LastbookData').exists())

    def test_network_failure_then_retry(self):
        self.files.data.pop('model.gguf')
        s = self.setup()
        s.start('small', True)
        j = self.wait(s)
        self.assertEqual(j['state'], 'failed')
        self.assertEqual(j['error']['code'], 'network')
        self.assertEqual([i['state'] for i in j['items']], ['done', 'failed'])
        self.files.data['model.gguf'] = self.model
        s.retry()
        self.assertEqual(self.wait(s)['state'], 'done')

    def test_pause_resume_cancel(self):
        self.files.pace = 0.01
        s = self.setup()
        s.start('small', False)
        time.sleep(0.3)
        j = s.pause()
        self.assertEqual(j['state'], 'paused')
        done = j['items'][0]['bytes_done']
        self.assertGreater(done, 0)
        s.resume()
        time.sleep(0.3)
        j = s.public_job()
        self.assertEqual(j['state'], 'downloading')
        self.assertGreater(j['items'][0]['bytes_done'], done)
        self.assertIn(self.files.log[-1][1].split('-')[0], [f'bytes={n}' for n in range(done - 10 ** 6, done + 10 ** 7)])
        j = s.cancel()
        self.assertEqual(j['error']['code'], 'cancelled')
        self.assertFalse((self.parent / 'LastbookData.setup' / 'downloads').exists())
        self.assertFalse((self.parent / 'LastbookData').exists())

    def test_rate_and_eta(self):
        self.files.pace = 0.06
        s = self.setup()
        s.start('small', False)
        time.sleep(1.8)
        it = s.public_job()['items'][0]
        s.cancel()
        self.assertGreater(it['rate_bps'], 0)
        self.assertIsNotNone(it['eta_s'])

    def test_windows_folder_too_deep(self):
        self.assertFalse(api.path_too_deep(r'C:\Users\you\Documents\LastbookData', windows=True))
        self.assertTrue(api.path_too_deep('C:\\' + 'x' * 60 + '\\LastbookData', windows=True))
        self.assertFalse(api.path_too_deep('/' + 'x' * 200 + '/LastbookData', windows=False))
        s = self.setup()
        with mock.patch.object(api, 'path_too_deep', lambda t: True):
            r = s.start('small', False)
        self.assertEqual(r['code'], 'folder')
        self.assertIn('characters', r['error'])
        self.assertIsNone(s.public_job())

    def test_no_space_refusal(self):
        s = self.setup()
        with mock.patch.object(hardware, 'disk_of', lambda p: (10 ** 9, 10 ** 12)):
            r = s.start('small', True)
        self.assertEqual(r['code'], 'no_space')
        self.assertGreater(r['need_bytes'], r['free_bytes'])
        self.assertIn('GB', r['error'])
        self.assertIsNone(s.public_job())

    def test_discovery_only_reads_owned_or_selected_library(self):
        lib = self.home / 'Downloads' / 'LastbookData'
        (lib / 'models').mkdir(parents=True)
        (lib / 'library-data').mkdir()
        (lib / 'library-data' / 'catalog.json').write_text('{}')
        (lib / 'models' / 'model.gguf').write_bytes(self.model)
        for name in ('Downloads', 'Documents', 'Desktop'):
            (self.home / name / 'Lastbook-Small.zip').write_bytes(self.zip)
        original_stat, original_iterdir, original_open = Path.stat, Path.iterdir, Path.open
        protected = [self.home / name for name in ('Downloads', 'Documents', 'Desktop')]

        def guard(path):
            if path == lib or lib in path.parents:
                return
            self.assertFalse(any(path == root or root in path.parents for root in protected), str(path))

        def stat(path, *args, **kwargs):
            guard(path)
            return original_stat(path, *args, **kwargs)

        def iterdir(path):
            guard(path)
            return original_iterdir(path)

        fresh, selected = self.setup(), self.setup(mode='manage', current=lib)
        def read(path, *args, **kwargs):
            guard(path)
            return original_open(path, *args, **kwargs)

        with mock.patch.object(Path, 'stat', stat), mock.patch.object(Path, 'iterdir', iterdir), mock.patch.object(Path, 'open', read):
            self.assertEqual(fresh.found(), [])
            self.assertEqual([f['path'] for f in selected.found()], [str(lib / 'models' / 'model.gguf')])

    def test_explicit_model_file_is_used(self):
        model = self.home / 'Downloads' / 'model.gguf'
        model.write_bytes(self.model)
        s = self.setup()
        self.assertTrue(s.use(str(model))['noted'])
        self.assertEqual([f['path'] for f in s.found()], [str(model)])
        s.start('small', True)
        self.assertEqual(self.wait(s)['state'], 'done')
        self.assertNotIn('model.gguf', [name for name, _, _ in self.files.log])
        self.assertEqual((self.parent / 'LastbookData.setup' / 'unpack' / 'LastbookData' / 'models' / 'model.gguf').read_bytes(), self.model)

    def test_found_zip_is_used_without_network(self):
        self.parent.mkdir()
        (self.parent / 'Lastbook-Small.zip').write_bytes(self.zip)
        s = self.setup()
        f = [x for x in s.found() if x['kind'] == 'pack']
        self.assertEqual(len(f), 1)
        self.assertTrue(f[0]['size_ok'])
        self.assertEqual(s.use(f[0]['path']), {'job': None, 'noted': True, 'kind': 'pack', 'id': 'small'})
        j = s.start('small', False)
        self.assertIsNone(j.get('error'), j)
        self.assertEqual(j['items'][0]['source'], 'found')
        self.assertEqual(self.wait(s)['state'], 'done')
        self.assertEqual(self.files.log, [])
        self.assertTrue((self.parent / 'Lastbook-Small.zip').exists())   # the person's own file stays

    def test_found_zip_wrong_contents_downloads_instead(self):
        bad = bytearray(self.zip)
        bad[100] ^= 0xff
        (self.home / 'Downloads' / 'Lastbook-Small.zip').write_bytes(bad)
        s = self.setup()
        s.start('small', False)
        self.assertEqual(self.wait(s)['state'], 'done')
        self.assertEqual(len(self.files.log), 1)
        bad_explicit = self.setup()
        (self.parent / 'LastbookData.setup').exists() and shutil.rmtree(self.parent / 'LastbookData.setup')
        mine = self.home / 'Downloads' / 'Lastbook-Small.zip'
        before = (mine.stat().st_size, mine.stat().st_mtime_ns, sha(mine.read_bytes()))
        bad_explicit.use(str(mine))
        bad_explicit.start('small', False)
        j = self.wait(bad_explicit)
        self.assertEqual(j['error']['code'], 'found_mismatch')      # not 'checksum': nothing was downloaded
        self.assertEqual(j['error']['file'], str(mine))
        self.assertIn('Lastbook-Small.zip in Downloads doesn’t match the published file', j['error']['message'])
        self.assertEqual((mine.stat().st_size, mine.stat().st_mtime_ns, sha(mine.read_bytes())), before)   # the person's file, untouched
        f = next(x for x in bad_explicit.found() if x['path'] == str(mine))
        self.assertTrue(f['rejected'])
        self.assertFalse(f['size_ok'])                                # no longer offered as usable
        self.files.log.clear()
        bad_explicit.retry()                                          # "Download it"
        self.assertEqual(self.wait(bad_explicit)['state'], 'done')
        self.assertEqual([n for n, _, _ in self.files.log], ['Lastbook-Small.zip'])
        self.assertEqual((mine.stat().st_size, mine.stat().st_mtime_ns), before[:2])

    def test_a_chosen_file_that_does_not_match_is_asked_about_once(self):
        """Then it is left out: starting again downloads the file. Chosen by hand again, it is checked and asked about again."""
        mine = self.home / 'Downloads' / 'Lastbook-Small.zip'
        mine.write_bytes(self.zip[:-1] + bytes([self.zip[-1] ^ 0xff]))
        s = self.setup()
        for again in range(2):
            self.assertTrue(s.use(str(mine))['noted'])
            s.start('small', False)
            self.assertEqual(self.wait(s)['error']['code'], 'found_mismatch')
        self.assertEqual(self.files.log, [])
        self.assertEqual(s.start('small', False)['items'][0]['source'], 'download')
        self.assertEqual(self.wait(s)['state'], 'done')
        self.assertEqual([n for n, _, _ in self.files.log], ['Lastbook-Small.zip'])

    def test_use_existing_library(self):
        lib = self.tmp / 'elsewhere' / 'LastbookData'
        (lib / 'library-data').mkdir(parents=True)
        (lib / 'library-data' / 'catalog.json').write_text('{}')
        s = self.setup(look_for_libraries=lambda: [lib])
        self.assertIn(str(lib), [f['path'] for f in s.found() if f['kind'] == 'library'])
        self.assertEqual(s.use(str(lib.parent))['state'], 'done')
        self.assertEqual(s.finish()['folder'], str(lib))
        (self.tmp / 'empty').mkdir()
        self.assertEqual(s.use(str(self.tmp / 'empty'))['code'], 'not_library')
        s.job = None
        self.assertEqual(s.use(str(self.tmp))['kind'], 'pack')     # a folder holding a pack zip: that zip is used

    def test_restart_mid_download(self):
        """A child process downloads and is killed; a new Setup finds the job paused and resumes with Range."""
        self.files.pace = 0.01
        work = self.parent / 'LastbookData.setup' / 'downloads'
        child = subprocess.Popen([sys.executable, '-B', __file__, '--child', json.dumps(self.child_config())], stdout=subprocess.DEVNULL, stderr=subprocess.PIPE)
        try:
            t0 = time.time()
            while time.time() - t0 < 30:
                p = work / 'Lastbook-Small.zip.part'
                if p.exists() and p.stat().st_size > 512 * 1024:
                    break
                time.sleep(0.05)
            else:
                self.fail('the child never started downloading: ' + child.stderr.read1(4000).decode())
        finally:
            child.kill()                      # SIGKILL on a Mac, TerminateProcess on Windows
            child.wait()
            child.stderr.close()              # the pipe is ours to close: left open, it is a ResourceWarning in the output
        had = (work / 'Lastbook-Small.zip.part').stat().st_size
        self.files.pace = 0
        self.files.log.clear()
        s = self.setup()
        j = s.public_job()
        self.assertEqual(j['state'], 'paused')
        self.assertGreaterEqual(j['items'][0]['bytes_done'], had)
        s.resume()
        self.assertEqual(self.wait(s)['state'], 'done')
        self.assertTrue(self.files.log[0][1].startswith('bytes='), self.files.log)

    def test_restart_mid_unpack(self):
        """Killed while unpacking: the new run carries on and the result is whole."""
        big = {f'library-data/f{i}.bin': os.urandom(4 * MiB) for i in range(12)}
        big['library-data/catalog.json'] = b'{}'
        zpath = self.tmp / 'Lastbook-Small.zip'
        self.installed = make_pack(zpath, big)
        self.zip = zpath.read_bytes()
        self.files.data['Lastbook-Small.zip'] = self.zip
        cfg = self.child_config()
        cfg['slow_unpack'] = True
        child = subprocess.Popen([sys.executable, '-B', __file__, '--child', json.dumps(cfg)], stdout=subprocess.DEVNULL, stderr=subprocess.PIPE)
        unpacked = self.parent / 'LastbookData.setup' / 'unpack' / 'LastbookData' / 'library-data'
        try:
            t0 = time.time()
            while time.time() - t0 < 60:
                if unpacked.exists() and len(list(unpacked.glob('f*.bin'))) >= 3:
                    break
                time.sleep(0.02)
            else:
                self.fail('the child never unpacked: ' + child.stderr.read1(4000).decode())
        finally:
            child.kill()                      # SIGKILL on a Mac, TerminateProcess on Windows
            child.wait()
            child.stderr.close()              # the pipe is ours to close: left open, it is a ResourceWarning in the output
        s = self.setup(manifest=self.manifest())
        it = s.public_job()['items'][0]
        self.assertEqual((s.public_job()['state'], it['paused_from'], it['source']), ('paused', 'unpacking', 'download'))
        self.assertEqual(it['bytes_total'], self.installed)
        self.assertGreater(it['bytes_done'], 0)                     # what is unpacked already, not what is downloaded
        s.resume()
        self.assertNotIn('paused_from', s.public_job()['items'][0])
        self.assertEqual(self.wait(s)['state'], 'done')
        lib, _ = api.startup(self.settings)
        for name, data in big.items():
            self.assertEqual(sha((lib / name).read_bytes()), sha(data), name)
        self.assertEqual(list(lib.rglob('*.partial')), [])

    def child_config(self):
        return {'settings': str(self.settings), 'parent': str(self.parent), 'home': str(self.home), 'manifest': self.manifest().current,
                'cert': str(self.tmp_class / 'cert.pem')}


class Switching(Base):
    def setUp(self):
        super().setUp()
        p = mock.patch.object(install, 'RENAME_WAITS', (0,))       # a rename refused for good is not waited on here
        p.start()
        self.addCleanup(p.stop)

    def lib(self, where, marker):
        (where / 'library-data').mkdir(parents=True)
        (where / 'library-data' / 'catalog.json').write_text(marker)
        return where

    def test_upgrade_keeps_old_and_carries_the_model(self):
        cur = self.lib(self.parent / 'LastbookData', 'old')
        (cur / 'models').mkdir()
        (cur / 'models' / 'model.gguf').write_bytes(self.model)
        s = self.setup('manage', current=cur)
        self.assertEqual(s.current_info()['model'], 'gemma')
        s.start('small', True)          # the model is here already: only the pack is fetched
        j = self.wait(s)
        self.assertEqual(j['state'], 'done', j)
        self.assertEqual([i['kind'] for i in j['items']], ['pack'])
        self.assertEqual((cur / 'library-data' / 'catalog.json').read_text(), 'old')   # untouched until the restart
        lib, note = api.startup(self.settings)
        self.assertEqual((lib / 'library-data' / 'catalog.json').read_text(), '{"records": []}')
        self.assertTrue((lib / 'models' / 'model.gguf').is_file())
        old = Path(note['old'])
        self.assertTrue(old.name.startswith('LastbookData.old-'))
        self.assertEqual((old / 'library-data' / 'catalog.json').read_text(), 'old')
        api.opened(self.settings, lib, note)
        s2 = self.setup('manage', current=lib)
        self.assertEqual(s2.current_info()['old'], [str(old)])
        self.assertEqual(s2.delete_old('/etc')['code'], 'unknown')
        s2.delete_old(str(old))
        time.sleep(0.5)
        self.assertFalse(old.exists())

    def test_new_library_that_does_not_open_is_rolled_back(self):
        cur = self.lib(self.parent / 'LastbookData', 'old')
        new = self.lib(self.parent / 'LastbookData.setup' / 'unpack' / 'LastbookData', 'new')
        install.stage_switch(api._pending_file(self.settings), new, cur)
        (self.settings / 'setup.json').write_text(json.dumps({'work': str(self.parent / 'LastbookData.setup')}))
        real = install.is_library
        calls = []

        def flaky(folder):      # the new one goes missing after the rename: it "does not open"
            calls.append(folder)
            if Path(folder) == cur and len(calls) > 2:
                return False
            return real(folder)
        with mock.patch.object(install, 'is_library', flaky):
            lib, note = api.startup(self.settings)
        self.assertEqual((cur / 'library-data' / 'catalog.json').read_text(), 'old')
        self.assertIn('error', note)

    def test_failed_switch_leaves_library(self):
        cur = self.lib(self.parent / 'LastbookData', 'old')
        incomplete = self.parent / 'LastbookData.setup' / 'unpack' / 'LastbookData'
        incomplete.mkdir(parents=True)
        with self.assertRaises(install.Refused):
            install.switch(incomplete, cur)
        self.assertEqual((cur / 'library-data' / 'catalog.json').read_text(), 'old')
        self.assertEqual(sorted(p.name for p in self.parent.iterdir()), ['LastbookData', 'LastbookData.setup'])

    def test_ai_only_in_manage_mode(self):
        cur = self.lib(self.parent / 'LastbookData', '{}')
        (cur / 'pack.json').write_text('{"name": "small"}')
        s = self.setup('manage', current=cur)
        j = s.start('small', True)      # the same library: only the AI
        self.assertEqual([i['kind'] for i in j['items']], ['model'])
        self.assertEqual(self.wait(s)['state'], 'done')
        self.assertEqual(self.marked, [(str(cur / 'models' / 'model.gguf'), sha(self.model))])
        self.assertEqual(s.start('small', True)['code'], 'nothing')

    def in_use(self, src, times):
        """os.replace refusing to move `src` the first `times` tries, as Windows does while the old app still has files open."""
        real, left = os.replace, [times]

        def replace(a, b):
            if Path(a) == src and left[0]:
                left[0] -= 1
                raise PermissionError(13, 'The process cannot access the file because it is being used by another process')
            return real(a, b)
        return mock.patch.object(install.os, 'replace', replace)

    def test_rename_refused_for_a_moment_is_retried(self):
        """#311: the old app may still be closing; a rename it holds up goes through a moment later."""
        cur = self.lib(self.parent / 'LastbookData', 'old')
        new = self.lib(self.parent / 'LastbookData.setup' / 'unpack' / 'LastbookData', 'new')
        with mock.patch.object(install, 'RENAME_WAITS', (0, 0, 0)), self.in_use(cur, 2):
            old = install.switch(new, cur)
        self.assertEqual((cur / 'library-data' / 'catalog.json').read_text(), 'new')
        self.assertEqual((old / 'library-data' / 'catalog.json').read_text(), 'old')

    def staged(self):
        cur = self.lib(self.parent / 'LastbookData', 'old')
        work = self.parent / 'LastbookData.setup'
        new = self.lib(work / 'unpack' / 'LastbookData', 'new')
        install.stage_switch(api._pending_file(self.settings), new, cur)
        (self.settings / 'setup.json').write_text(json.dumps({'work': str(work)}))
        api._job_file(self.settings).write_text(json.dumps({'state': 'done'}))
        return cur, new

    def test_refused_switch_is_kept_for_the_next_start(self):
        """#311: a switch refused at the restart is tried again at the next start, and its unpack is kept for it."""
        cur, new = self.staged()
        with self.in_use(cur, 99):
            lib, note = api.startup(self.settings)
        self.assertEqual((lib / 'library-data' / 'catalog.json').read_text(), 'old')
        self.assertIn('error', note)
        self.assertEqual(json.loads(api._pending_file(self.settings).read_text())['attempts'], 1)
        api.opened(self.settings, lib, note)
        self.assertTrue(install.is_library(new))
        self.assertTrue(api._pending_file(self.settings).is_file())
        lib, note = api.startup(self.settings)         # the next start: nothing holds the library now
        self.assertEqual((lib / 'library-data' / 'catalog.json').read_text(), 'new')
        self.assertNotIn('error', note)
        api.opened(self.settings, lib, note)
        self.assertFalse(api._pending_file(self.settings).exists())
        self.assertFalse(new.exists())

    def test_refused_switch_leaves_setup_to_manage_the_old_library(self):
        """A switch kept for the next start does not leave the finished job behind: setup opens on the library in use, not on
        'Installed', while the unpack and the pending switch stay for the retry."""
        cur, new = self.staged()
        with self.in_use(cur, 99):
            lib, note = api.startup(self.settings)
        api.opened(self.settings, lib, note)
        self.assertFalse(api._job_file(self.settings).exists())
        self.assertTrue(install.is_library(new))
        self.assertTrue(api._pending_file(self.settings).is_file())

    def job_after(self, deferred, installed='small', ai=True):
        cur, new = self.staged()
        (cur / 'pack.json').write_text(json.dumps({'name': installed}))
        if deferred:
            with self.in_use(cur, 99):
                lib, note = api.startup(self.settings)
            api.opened(self.settings, lib, note)
        s = self.setup('manage', current=cur)
        s.start('small', ai)            # with 'small' installed: only the AI; otherwise the Small library is downloaded
        self.assertEqual(self.wait(s)['state'], 'done')
        return cur, new, s

    def test_an_ai_job_keeps_a_deferred_switch_through_the_next_start(self):
        """Adding the AI while a refused switch waits leaves the switch and its unpack: the next start makes it, AI and all."""
        cur, new, s = self.job_after(deferred=True)
        self.assertTrue(api._pending_file(self.settings).is_file())
        self.assertTrue(install.is_library(new))
        lib, note = api.startup(self.settings)
        self.assertNotIn('error', note)
        self.assertEqual((lib / 'library-data' / 'catalog.json').read_text(), 'new')
        self.assertTrue((lib / 'models' / 'model.gguf').is_file())
        api.opened(self.settings, lib, note)
        self.assertFalse(api._pending_file(self.settings).exists())

    def test_a_library_download_drops_a_deferred_switch(self):
        """A library download rewrites the unpack the refused switch would use: that switch goes, and the new one is staged."""
        cur, new, s = self.job_after(deferred=True, installed='old', ai=False)
        self.assertNotIn('attempts', json.loads(api._pending_file(self.settings).read_text()))

    def test_a_new_job_leaves_a_switch_staged_as_usual(self):
        """A switch staged as usual (not yet tried) is left to the restart."""
        self.job_after(deferred=False)
        self.assertTrue(api._pending_file(self.settings).exists())

    def test_cancelling_an_ai_job_keeps_a_deferred_switch_through_the_next_start(self):
        """wonderdawg on #313: cancelling a job that adds only the AI leaves the refused switch and its unpack for the next start."""
        cur, new = self.staged()
        (cur / 'pack.json').write_text('{"name": "small"}')
        with self.in_use(cur, 99):
            lib, note = api.startup(self.settings)
        api.opened(self.settings, lib, note)
        self.files.pace = 0.06      # Lastbook ES: slow enough to cancel half way (upstream's later Hold is not in this tree)
        s = self.setup('manage', current=cur)
        s.start('small', True)
        time.sleep(0.1)
        self.assertEqual(s.cancel()['error']['code'], 'cancelled')
        self.files.pace = 0
        self.assertTrue(api._pending_file(self.settings).is_file())
        self.assertTrue(install.is_library(new))
        lib, note = api.startup(self.settings)
        self.assertNotIn('error', note)
        self.assertEqual((lib / 'library-data' / 'catalog.json').read_text(), 'new')

    def deferred(self):
        cur, new = self.staged()
        with self.in_use(cur, 99):
            lib, note = api.startup(self.settings)
        api.opened(self.settings, lib, note)
        return cur, new

    def test_choosing_another_library_drops_a_deferred_switch(self):
        """Codex on #313: choosing another installed library is not undone at the restart by the refused switch, and the
        staged unpack nothing will use any more goes."""
        cur, new = self.deferred()
        other = self.lib(self.parent / 'Other' / 'LastbookData', 'other')
        s = self.setup('manage', current=cur)
        self.assertEqual(s.use(str(other))['state'], 'done')
        self.assertFalse(api._pending_file(self.settings).exists())
        self.assertFalse((self.parent / 'LastbookData.setup' / 'unpack').exists())
        self.assertEqual(api.startup(self.settings), (None, None))

    def test_choosing_the_switch_target_keeps_a_deferred_switch(self):
        """With another library open, choosing the one the refused switch upgrades keeps the switch and its unpack."""
        cur, new = self.deferred()
        other = self.lib(self.parent / 'Other' / 'LastbookData', 'other')
        s = self.setup('manage', current=other)
        self.assertEqual(s.use(str(cur))['state'], 'done')
        self.assertTrue(api._pending_file(self.settings).is_file())
        self.assertTrue(install.is_library(new))

    def test_retried_switch_carries_the_latest_ai_setting(self):
        """The AI's on/off setting copied at a refused switch is copied again at the retry: what the person set since wins."""
        cur, new = self.staged()
        state = cur / 'derived' / 'llm' / 'state.json'
        state.parent.mkdir(parents=True)
        state.write_text('{"enabled": true}')
        with self.in_use(cur, 99):
            lib, note = api.startup(self.settings)
        api.opened(self.settings, lib, note)
        state.write_text('{"enabled": false}')         # changed in the old library, still the one in use
        lib, note = api.startup(self.settings)
        self.assertNotIn('error', note)
        self.assertEqual((lib / 'derived' / 'llm' / 'state.json').read_text(), '{"enabled": false}')

    def test_refused_switch_is_dropped_after_three_starts(self):
        cur, new = self.staged()
        for attempt in (1, 2, 3):
            with self.in_use(cur, 99):
                lib, note = api.startup(self.settings)
            self.assertIn('error', note)
            self.assertEqual(api._pending_file(self.settings).exists(), attempt < 3)
            api.opened(self.settings, lib, note)
        self.assertEqual((cur / 'library-data' / 'catalog.json').read_text(), 'old')
        self.assertFalse(new.exists())          # given up: cleared as before


class Manage(Base):
    """Repair, removing the AI, and the folder picker's answer."""

    def installed_library(self):
        """A library as setup installs it: the test pack unpacked, with a pack-manifest.tsv of its files, and the model."""
        files = {'library-data/catalog.json': b'{"records": []}', 'pack.json': b'{"name": "small"}', 'library-data/big.bin': os.urandom(MiB)}
        rows = ['path\tbytes\tsha256\thow\tchanges'] + [f'{k}\t{len(v)}\t{sha(v)}\tclone\t' for k, v in files.items()]
        files['pack-manifest.tsv'] = ('\n'.join(rows) + '\n').encode()
        zpath = self.tmp / 'Lastbook-Small.zip'
        self.installed = make_pack(zpath, files)
        self.zip = zpath.read_bytes()
        self.files.data['Lastbook-Small.zip'] = self.zip
        lib = install.unpack(zpath, self.parent, self.installed, Control(), lambda d, t: None)
        (lib / 'models').mkdir()
        (lib / 'models' / 'model.gguf').write_bytes(self.model)
        zpath.unlink()
        return lib

    def test_repair_all_well_fetches_nothing(self):
        lib = self.installed_library()
        s = self.setup('manage', current=lib)
        j = s.start(repair=True)
        self.assertEqual([i['kind'] for i in j['items']], ['pack', 'model'])
        j = self.wait(s)
        self.assertEqual(j['state'], 'done', j)
        self.assertEqual(self.files.log, [])
        self.assertFalse(api._pending_file(self.settings).exists())
        self.assertTrue((lib / 'models' / 'model.gguf').is_file())

    def test_repair_damaged_file_and_model(self):
        lib = self.installed_library()
        for path in (lib / 'library-data' / 'big.bin', lib / 'models' / 'model.gguf'):
            data = bytearray(path.read_bytes())
            data[0] ^= 1
            path.write_bytes(data)
        s = self.setup('manage', current=lib)
        s.start(repair=True)
        j = self.wait(s)
        self.assertEqual(j['state'], 'done', j)
        self.assertEqual(sorted(n for n, _, _ in self.files.log), ['Lastbook-Small.zip', 'model.gguf'])
        new, note = api.startup(self.settings)
        self.assertEqual(sha((new / 'models' / 'model.gguf').read_bytes()), sha(self.model))
        self.assertEqual(s._check_library({'state': '', 'bytes_done': 0}, new, Control()), [])
        self.assertTrue(Path(note['old']).exists())        # the damaged copy is kept aside until deleted

    def test_repair_needs_a_known_pack(self):
        lib = self.parent / 'LastbookData'
        (lib / 'library-data').mkdir(parents=True)
        (lib / 'library-data' / 'catalog.json').write_text('{}')
        self.assertEqual(self.setup('manage', current=lib).start(repair=True)['code'], 'unavailable')
        self.assertEqual(self.setup().start(repair=True)['code'], 'nothing')

    def test_remove_ai(self):
        lib = self.installed_library()
        s = self.setup('manage', current=lib)
        self.assertEqual(s.remove_ai()['freed_bytes'], len(self.model))
        self.assertFalse((lib / 'models' / 'model.gguf').exists())
        self.assertTrue((lib / 'library-data' / 'catalog.json').exists())
        self.assertEqual(s.remove_ai()['code'], 'nothing')
        self.assertEqual(self.setup().remove_ai()['code'], 'nothing')

    def test_file_picker_is_explicit(self):
        picker = mock.Mock(return_value=str(self.tmp / 'model.gguf'))
        s = self.setup(pick_folder=picker)
        self.assertEqual(s.pick(files=True)['path'], str(self.tmp / 'model.gguf'))
        picker.assert_called_once_with(files=True)

    def test_pick_answer(self):
        s = self.setup(pick_folder=lambda: str(self.tmp))
        r = s.pick()
        self.assertEqual(r['path'], str(self.tmp))
        self.assertGreater(r['free_bytes'], 0)
        if sys.platform == 'darwin' and importlib.util.find_spec('Foundation'):   # the disk name needs PyObjC (packaging/requirements_macos.txt)
            self.assertTrue(r['disk'])
        self.assertEqual(self.setup(pick_folder=lambda: None).pick(), {'path': None, 'cancelled': True})
        self.assertTrue(all('name' in d for d in hardware.detect([self.parent])['disks']))


def make_map(path, state='CA', extra=None):
    """A state map zip: only map-set files, under LastbookData/, with map-set.json listing them."""
    files = {'derived/geo/map.sqlite': os.urandom(300_000), 'derived/geo/terrain.sqlite': os.urandom(500_000),
             'derived/geo/national-status.json': b'{"state":"complete"}', 'derived/geo/socal-cells.json': b'[]',
             'library-data/geography/resources/atlas.sqlite': os.urandom(100_000)}
    files['map-set.json'] = json.dumps({'name': state, 'files': {k: len(v) for k, v in files.items()}}).encode()
    files.update(extra or {})
    with zipfile.ZipFile(path, 'w', zipfile.ZIP_STORED) as z:
        for k, v in files.items():
            z.writestr('LastbookData/' + k, v)
    return files


class Maps(Base):
    def map_manifest(self, extra=None):
        files = make_map(self.tmp / 'Lastbook-Map-CA.zip', extra=extra)
        data = (self.tmp / 'Lastbook-Map-CA.zip').read_bytes()
        self.files.data['Lastbook-Map-CA.zip'] = data
        m = self.manifest().current
        m['maps'] = [{'id': 'CA', 'title': 'California', 'kind': 'state', 'includes': 'x', 'installed_bytes': sum(map(len, files.values())),
                      'download_bytes': len(data), 'available': True,
                      'files': [{'name': 'Lastbook-Map-CA.zip', 'url': f'{self.base}/Lastbook-Map-CA.zip', 'size': len(data), 'sha256': sha(data), 'kind': 'zip'}]}]
        return manifest.Manifest(bundled=m, remote=None, allowed=ALLOWED, context=self.ctx), files

    def test_pack_with_map(self):
        mf, files = self.map_manifest()
        s = self.setup(manifest=mf)
        j = s.start('small', False, map_id='CA')
        self.assertEqual([i['kind'] for i in j['items']], ['pack', 'map'])
        self.assertEqual(self.wait(s)['state'], 'done')
        lib, _ = api.startup(self.settings)
        self.assertEqual(install.map_name(lib), 'CA')
        self.assertEqual((lib / 'derived/geo/map.sqlite').read_bytes(), files['derived/geo/map.sqlite'])   # the state's, not the pack's
        self.assertTrue((lib / 'library-data/catalog.json').is_file())
        self.assertEqual(self.setup('manage', current=lib, manifest=mf).current_info()['map'], 'CA')

    def test_community_map_with_its_addresses(self):
        """Lastbook ES: a community's zip holds its address index (derived/geo/addresses/ES.sqlite) and the aerial photos besides the
        usual map files. They are part of the map set: installed with it, listed by it, replaced with it."""
        names = {'derived/geo/map.sqlite': os.urandom(30_000), 'derived/geo/places.sqlite': os.urandom(9_000),
                 'derived/geo/aerial.sqlite': os.urandom(40_000), 'derived/geo/national-status.json': b'{"state":"complete"}',
                 'derived/geo/socal-cells.json': b'[]', 'derived/geo/addresses/ES.sqlite': os.urandom(50_000)}
        names['map-set.json'] = json.dumps({'name': 'ES-RI', 'files': {k: len(v) for k, v in names.items()}}).encode()
        zpath = self.tmp / 'Lastbook-Map-ES-RI.zip'
        with zipfile.ZipFile(zpath, 'w', zipfile.ZIP_STORED) as z:
            for k, v in names.items():
                z.writestr('LastbookData/' + k, v)
        data = zpath.read_bytes()
        self.files.data['Lastbook-Map-ES-RI.zip'] = data
        m = self.manifest().current
        m['maps'] = [{'id': 'ES-RI', 'title': 'La Rioja', 'kind': 'community', 'includes': 'x', 'installed_bytes': sum(map(len, names.values())),
                      'download_bytes': len(data), 'available': True,
                      'files': [{'name': 'Lastbook-Map-ES-RI.zip', 'url': f'{self.base}/Lastbook-Map-ES-RI.zip', 'size': len(data), 'sha256': sha(data), 'kind': 'zip'}]}]
        s = self.setup(manifest=manifest.Manifest(bundled=m, remote=None, allowed=ALLOWED, context=self.ctx))
        self.assertEqual([i['kind'] for i in s.start('small', False, map_id='ES-RI')['items']], ['pack', 'map'])
        self.assertEqual(self.wait(s)['state'], 'done')
        lib, _ = api.startup(self.settings)
        self.assertEqual(install.map_name(lib), 'ES-RI')
        for k, v in names.items():
            self.assertEqual((lib / k).read_bytes(), v, k)
        self.assertEqual(set(install.map_files(lib)), set(names))
        self.assertTrue(install.map_member('derived/geo/addresses/ES.sqlite'))
        self.assertFalse(install.map_member('derived/geo/addresses/AR.sqlite'))      # a US state's index is not part of a Spanish map
        self.assertFalse(install.map_member('derived/geo/addresses/ES.sqlite-journal.exe'))

    def test_map_only_in_manage_mode(self):
        mf, files = self.map_manifest()
        cur = self.parent / 'LastbookData'
        (cur / 'library-data').mkdir(parents=True)
        (cur / 'library-data/catalog.json').write_text('{}')
        (cur / 'pack.json').write_text('{"name": "small", "map": "base"}')
        (cur / 'derived/geo').mkdir(parents=True)
        for n in ('map.sqlite', 'water.sqlite', 'water.sqlite-wal', 'national.sqlite'):
            (cur / 'derived/geo' / n).write_bytes(b'old ' + n.encode())
        s = self.setup('manage', current=cur, manifest=mf)
        self.assertEqual(s.current_info()['map'], 'base')
        j = s.start(None, False, map_id='CA')
        self.assertEqual([i['kind'] for i in j['items']], ['map'])
        self.assertEqual(self.wait(s)['state'], 'done')
        self.assertEqual((cur / 'derived/geo/water.sqlite').read_bytes(), b'old water.sqlite')    # untouched until the restart
        lib, note = api.startup(self.settings)
        self.assertIsNone(note.get('error'))
        self.assertEqual(install.map_name(lib), 'CA')
        geo = sorted(p.name for p in (lib / 'derived/geo').iterdir())
        self.assertEqual(geo, ['map.sqlite', 'national-status.json', 'socal-cells.json', 'terrain.sqlite'])   # the old set, -wal too, went
        self.assertEqual((Path(note['map_old']) / 'derived/geo/water.sqlite-wal').read_bytes(), b'old water.sqlite-wal')
        api.opened(self.settings, lib, note)
        self.assertFalse((self.parent / 'LastbookData.setup').exists())
        self.assertEqual(self.setup('manage', current=lib, manifest=mf).start(None, False, map_id='CA')['code'], 'nothing')

    def test_map_into_a_library_with_another_name(self):
        """Windows 1.1.4 test: a library opened with --data from a folder not called LastbookData got the map in a nested
        LastbookData. The job must target the open library as it is."""
        mf, files = self.map_manifest()
        cur = self.parent / 'data'
        (cur / 'library-data').mkdir(parents=True)
        (cur / 'library-data/catalog.json').write_text('{}')
        (cur / 'pack.json').write_text('{"name": "small", "map": "base"}')
        s = self.setup('manage', current=cur, manifest=mf)
        j = s.start(None, False, folder=str(cur), map_id='CA')     # as the window sends it: the shown folder, the library itself
        self.assertEqual(j['folder'], str(cur))
        self.assertEqual(self.wait(s)['state'], 'done')
        self.assertTrue((self.parent / 'data.setup').is_dir())
        self.assertEqual(api.startup(self.settings, only=self.parent / 'other'), (None, None))   # --data naming another library: not now
        self.assertEqual(install.map_name(cur), 'base')
        lib, note = api.startup(self.settings, only=cur)                                       # --data naming this one: switched
        self.assertEqual((lib, install.map_name(cur)), (cur, 'CA'))
        self.assertFalse((cur / 'LastbookData').exists())
        api.opened(self.settings, lib, note)
        self.assertFalse((self.parent / 'data.setup').exists())

    def test_map_zip_with_other_files_refused(self):
        mf, _ = self.map_manifest(extra={'library-data/catalog.json': b'{}'})
        cur = self.parent / 'LastbookData'
        (cur / 'library-data').mkdir(parents=True)
        (cur / 'library-data/catalog.json').write_text('{"mine": 1}')
        s = self.setup('manage', current=cur, manifest=mf)
        s.start(None, False, map_id='CA')
        j = self.wait(s)
        self.assertEqual(j['error']['code'], 'unpack')
        self.assertEqual((cur / 'library-data/catalog.json').read_text(), '{"mine": 1}')

    def test_bad_new_map_leaves_library(self):
        cur = self.parent / 'LastbookData'
        (cur / 'library-data').mkdir(parents=True)
        (cur / 'library-data/catalog.json').write_text('{}')
        (cur / 'derived/geo').mkdir(parents=True)
        (cur / 'derived/geo/map.sqlite').write_bytes(b'old')
        work = self.parent / 'LastbookData.setup'
        new = work / 'unpack-map' / 'LastbookData'
        (new / 'derived/geo').mkdir(parents=True)
        (new / 'map-set.json').write_text(json.dumps({'name': 'CA', 'files': {'derived/geo/map.sqlite': 999}}))
        (new / 'derived/geo/map.sqlite').write_bytes(b'short')
        self.settings.mkdir(parents=True)
        install.stage_switch(api._pending_file(self.settings), new, cur, kind='map')
        (self.settings / 'setup.json').write_text(json.dumps({'work': str(work)}))
        lib, note = api.startup(self.settings)
        self.assertIn('error', note)
        self.assertEqual((cur / 'derived/geo/map.sqlite').read_bytes(), b'old')

    def map_staged(self):
        """An open library with a map, and another map unpacked and waiting for the restart."""
        cur = self.parent / 'LastbookData'
        (cur / 'library-data').mkdir(parents=True)
        (cur / 'library-data/catalog.json').write_text('{}')
        work = self.parent / 'LastbookData.setup'
        new = work / 'unpack-map' / 'LastbookData'
        for lib, name in ((cur, 'ES-MD'), (new, 'ES-GA')):
            (lib / 'derived/geo').mkdir(parents=True)
            (lib / 'derived/geo/map.sqlite').write_bytes(name.encode())
            (lib / 'map-set.json').write_text(json.dumps({'name': name, 'files': {'derived/geo/map.sqlite': 5}}))
        self.settings.mkdir(parents=True)
        install.stage_switch(api._pending_file(self.settings), new, cur, kind='map')
        (self.settings / 'setup.json').write_text(json.dumps({'work': str(work)}))
        return cur

    @unittest.skipUnless(sys.platform == 'win32', 'only Windows refuses to rename a file in use')
    def test_map_switch_waits_for_a_map_still_open(self):
        """Lastbook ES: the app that is closing still has map.sqlite open when the new copy starts. The switch waits for it: it used to
        give up at once and put the old map back without a word."""
        cur = self.map_staged()
        held = open(cur / 'derived/geo/map.sqlite', 'rb')
        threading.Timer(1, held.close).start()
        lib, note = api.startup(self.settings)
        self.assertNotIn('error', note)
        self.assertEqual(install.map_name(lib), 'ES-GA')
        self.assertEqual((cur / 'derived/geo/map.sqlite').read_bytes(), b'ES-GA')

    @unittest.skipUnless(sys.platform == 'win32', 'only Windows refuses to rename a file in use')
    def test_map_that_stays_open_is_kept_and_said(self):
        cur = self.map_staged()
        with mock.patch.object(install, 'RENAME_WAITS', (0.01,)), open(cur / 'derived/geo/map.sqlite', 'rb'):
            lib, note = api.startup(self.settings)
        self.assertEqual(install.map_name(lib), 'ES-MD')
        self.assertIn('the one you had is still here', note['error'])

    def test_space_counts_the_map(self):
        mf, _ = self.map_manifest()
        s = self.setup(manifest=mf)
        with mock.patch.object(hardware, 'disk_of', lambda p: (10 ** 9, 10 ** 12)):
            a = s.start('small', False)['need_bytes']
            b = s.start('small', False, map_id='CA')['need_bytes']
        self.assertEqual(b - a, mf.map('CA')['download_bytes'] + mf.map('CA')['installed_bytes'])
        self.assertIn('CA', s.state()['recommend']['map_need_bytes'])
        self.assertIn('maps', s.state()['manifest'])
        self.assertEqual(s.start(None, False, map_id='CA')['code'], 'nothing')    # first run: a library first

    def test_map_zip_without_top_folder(self):
        """The real state zips hold derived/geo/... at the top, with no LastbookData/ folder."""
        flat = self.tmp / 'flat.zip'
        make_map(self.tmp / 'm.zip')
        with zipfile.ZipFile(self.tmp / 'm.zip') as a, zipfile.ZipFile(flat, 'w') as b:
            for i in a.infolist():
                b.writestr(i.filename[len('LastbookData/'):], a.read(i))
        lib = install.unpack(flat, self.tmp / 'out', 10 * MiB, Control(), lambda d, t: None, allowed=install.map_member)
        self.assertEqual(install.map_name(lib), 'CA')
        with zipfile.ZipFile(self.tmp / 'evil.zip', 'w') as z:
            z.writestr('../x.sqlite', b'x')
        with self.assertRaises(install.Refused):
            install.unpack(self.tmp / 'evil.zip', self.tmp / 'out2', 10 * MiB, Control(), lambda d, t: None, allowed=install.map_member)
        flatpack = self.tmp / 'flatpack.zip'
        with zipfile.ZipFile(flatpack, 'w') as z:
            z.writestr('library-data/catalog.json', b'{}')
        with self.assertRaises(install.Refused):     # a pack still needs its LastbookData folder
            install.unpack(flatpack, self.tmp / 'out3', 10 * MiB, Control(), lambda d, t: None)

    def test_pack_map_field(self):
        m = self.manifest().current
        raw = {**m, 'packs': [{**m['packs'][0], 'map': 'CA'}, {**m['packs'][0], 'id': 'x', 'map': 'base'}]}
        v = manifest.validate(raw, ALLOWED)
        self.assertEqual([p['map'] for p in v['packs']], ['CA', None])

    def test_merge_keeps_bundled_maps(self):
        mf, _ = self.map_manifest()
        merged = manifest.merge(mf.current, {**mf.current, 'maps': []})
        self.assertEqual([x['id'] for x in merged['maps']], ['CA'])


class MapInParts(Base):
    """Lastbook ES: the maps of all of Spain and of Spain and Portugal are zips over GitHub's 2 GiB a file, so they are published cut into parts."""

    def in_parts(self, n=3, code='ES', title='Toda España', kind='country', extra=None):
        """(manifest offering the map in n parts, its files, the parts' names). The same bytes as one zip, cut anywhere."""
        zpath = self.tmp / f'Lastbook-Map-{code}.zip'
        files = make_map(zpath, code, extra=extra)
        data = zpath.read_bytes()
        zpath.unlink()
        each = -(-len(data) // n)
        parts = []
        for i in range(n):
            name, piece = f'Lastbook-Map-{code}.zip.{i + 1:03d}', data[i * each:(i + 1) * each]
            self.files.data[name] = piece
            parts.append({'name': name, 'url': f'{self.base}/{name}', 'size': len(piece), 'sha256': sha(piece), 'kind': 'part'})
        m = self.manifest().current
        raw = {**m, 'maps': [{'id': code, 'title': title, 'kind': kind, 'includes': 'x', 'available': True,
                              'installed_bytes': sum(map(len, files.values())), 'files': parts}]}
        v = manifest.validate(raw, ALLOWED)
        self.assertEqual([(x['id'], x['kind']) for x in v['maps']], [(code, kind)])
        return manifest.Manifest(bundled=v, remote=None, allowed=ALLOWED, context=self.ctx), files, [x['name'] for x in parts]

    def library(self):
        cur = self.parent / 'LastbookData'
        (cur / 'library-data').mkdir(parents=True)
        (cur / 'library-data/catalog.json').write_text('{}')
        (cur / 'derived/geo').mkdir(parents=True)
        (cur / 'derived/geo/map.sqlite').write_bytes(b'old')
        return cur

    def asked(self, name):
        return [rng for n, rng, _ in self.files.log if n == name]

    def test_first_run_downloads_the_parts_and_installs_the_map(self):
        mf, files, names = self.in_parts()
        s = self.setup(manifest=mf)
        j = s.start('small', False, map_id='ES')
        self.assertEqual([(i['kind'], i['id']) for i in j['items']], [('pack', 'small'), ('map', 'ES')])
        self.assertEqual(j['items'][1]['bytes_total'], sum(len(self.files.data[n]) for n in names))
        self.assertEqual(self.wait(s)['state'], 'done')
        self.assertEqual([len(self.asked(n)) for n in names], [1, 1, 1])
        self.assertEqual(list((self.parent / 'LastbookData.setup' / 'downloads').iterdir()), [])      # the parts went once unpacked
        lib, _ = api.startup(self.settings)
        self.assertEqual(install.map_name(lib), 'ES')
        for k, v in files.items():
            self.assertEqual((lib / k).read_bytes(), v, k)

    def test_the_map_of_spain_and_portugal_brings_both_countries_addresses_and_takes_them_away(self):
        """ES-PT over an installed map, with its two address indexes; then a map of one region, which leaves neither behind."""
        both = {'derived/geo/addresses/ES.sqlite': b'spain', 'derived/geo/addresses/PT.sqlite': b'portugal'}
        mf, files, _ = self.in_parts(4, 'ES-PT', 'España y Portugal', 'countries', both)
        self.assertLessEqual(set(both), set(files))
        s = self.setup('manage', current=self.library(), manifest=mf)
        s.start(None, False, map_id='ES-PT')
        self.assertEqual(self.wait(s)['state'], 'done')
        lib, note = api.startup(self.settings)
        self.assertNotIn('error', note)
        self.assertEqual(install.map_name(lib), 'ES-PT')
        self.assertEqual({k: (lib / k).read_bytes() for k in both}, both)
        zpath, new = self.tmp / 'Lastbook-Map-ES-RI.zip', self.tmp / 'unpacked'
        make_map(zpath, 'ES-RI')
        with zipfile.ZipFile(zpath) as z:
            z.extractall(new)
        install.swap_map(lib, new / 'LastbookData', self.tmp / 'map-old')
        self.assertEqual(install.map_name(lib), 'ES-RI')
        self.assertEqual(list((lib / 'derived/geo/addresses').iterdir()), [])

    def test_parts_already_here_are_used_and_the_rest_resumes(self):
        """A part in the app's own folder is not downloaded, nor deleted afterwards; one cut mid-file carries on from there."""
        mf, files, names = self.in_parts()
        cur = self.library()
        (self.parent / names[1]).write_bytes(self.files.data[names[1]])
        self.files.cut_after[names[2]] = [100_000]
        s = self.setup('manage', current=cur, manifest=mf)
        with fast_backoff():
            s.start(None, False, map_id='ES')
            self.assertEqual(self.wait(s)['state'], 'done')
        self.assertEqual((self.asked(names[0]), self.asked(names[1])), ([None], []))
        self.assertEqual((self.asked(names[2])[0], len(self.asked(names[2]))), (None, 2))
        self.assertRegex(self.asked(names[2])[1], r'^bytes=[1-9]\d*-$')
        self.assertTrue((self.parent / names[1]).is_file())
        lib, note = api.startup(self.settings)
        self.assertNotIn('error', note)
        self.assertEqual((install.map_name(lib), (lib / 'derived/geo/map.sqlite').read_bytes()), ('ES', files['derived/geo/map.sqlite']))

    def test_with_every_part_here_nothing_is_downloaded(self):
        mf, _, names = self.in_parts()
        cur = self.library()
        for n in names:
            (self.parent / n).write_bytes(self.files.data[n])
        s = self.setup('manage', current=cur, manifest=mf)
        with mock.patch.object(hardware, 'disk_of', lambda p: (0, 10 ** 12)):
            self.assertEqual(s.start(None, False, map_id='ES')['need_bytes'], install.SPACE_MARGIN + mf.map('ES')['installed_bytes'])
        self.assertEqual(s.start(None, False, map_id='ES')['items'][0]['source'], 'found')
        self.assertEqual(self.wait(s)['state'], 'done')
        self.assertEqual(self.files.log, [])

    def test_a_library_file_chosen_in_the_first_run_keeps_the_rest_of_the_choice(self):
        """1.1.0 and before: choosing the Small zip started at once, so the library went in without the map, the AI or the folder chosen."""
        mf, files, names = self.in_parts()
        mine = self.home / 'Downloads' / 'Lastbook-Small.zip'
        mine.write_bytes(self.zip)
        s = self.setup(manifest=mf)
        self.assertEqual(s.use(str(mine)), {'job': None, 'noted': True, 'kind': 'pack', 'id': 'small'})
        self.assertIsNone(s.public_job())
        self.assertEqual(s.use(str(self.home / 'Downloads'))['kind'], 'pack')      # the folder that holds it: the same
        place = self.tmp / 'elsewhere'
        j = s.start('small', True, str(place), map_id='ES')
        self.assertEqual([(i['kind'], i['source']) for i in j['items']], [('pack', 'found'), ('map', 'download'), ('model', 'download')])
        self.assertEqual(self.wait(s)['state'], 'done')
        self.assertEqual(self.asked('Lastbook-Small.zip'), [])
        lib, _ = api.startup(self.settings)
        self.assertEqual((lib, install.map_name(lib)), (place / 'LastbookData', 'ES'))
        self.assertTrue((lib / 'models' / 'model.gguf').is_file())
        self.assertTrue(mine.is_file())

    def test_a_file_chosen_after_a_cancel_is_noted(self):
        """A cancelled job stays as the last one: it is not the answer to choosing a file."""
        mf, _, names = self.in_parts()
        (self.tmp / names[0]).write_bytes(self.files.data[names[0]])
        s = self.setup(manifest=mf)
        self.files.pace = 0.01
        s.start('small', False)
        self.assertEqual(s.cancel()['error']['code'], 'cancelled')
        self.assertEqual(s.use(str(self.tmp / names[0])), {'job': None, 'noted': True, 'kind': 'map', 'id': 'ES'})

    def test_a_damaged_part_is_fetched_again_alone(self):
        mf, _, names = self.in_parts()
        self.files.corrupt[names[1]] = 1
        s = self.setup('manage', current=self.library(), manifest=mf)
        s.start(None, False, map_id='ES')
        self.assertEqual(self.wait(s)['state'], 'done')
        self.assertEqual([len(self.asked(n)) for n in names], [1, 2, 1])

    def test_a_part_that_stays_damaged_leaves_the_library(self):
        mf, _, names = self.in_parts()
        self.files.corrupt[names[2]] = 2
        cur = self.library()
        s = self.setup('manage', current=cur, manifest=mf)
        s.start(None, False, map_id='ES')
        self.assertEqual(self.wait(s)['error']['code'], 'checksum')
        self.assertEqual((cur / 'derived/geo/map.sqlite').read_bytes(), b'old')
        self.assertFalse(api._pending_file(self.settings).exists())

    def test_an_unpack_that_fails_lets_go_of_the_parts(self):
        """Windows does not delete an open file: Cancel after a failed unpack must still clear the downloads."""
        mf, _, names = self.in_parts()
        s = self.setup('manage', current=self.library(), manifest=mf)
        with mock.patch.object(install, 'unpack', side_effect=install.Refused('unpack', 'no')):
            s.start(None, False, map_id='ES')
            self.assertEqual(self.wait(s)['error']['code'], 'unpack')
        downloads = self.parent / 'LastbookData.setup' / 'downloads'
        self.assertEqual(sorted(p.name for p in downloads.iterdir()), names)      # kept for a retry
        s.retry()
        self.assertEqual(self.wait(s)['state'], 'done')
        self.assertEqual([len(self.asked(n)) for n in names], [1, 1, 1])
        self.assertEqual(list(downloads.iterdir()), [])

    def test_parts_of_another_order_are_no_zip(self):
        _, _, names = self.in_parts()
        for n in names:
            (self.tmp / n).write_bytes(self.files.data[n])
        with install.archives([self.tmp / n for n in names], ['part'] * 3) as zips:
            self.assertEqual(len(install.check_zip(zips[0], 10 * MiB, install.map_member)[0]), 6)
        with self.assertRaises(install.Refused), install.archives([self.tmp / n for n in names[::-1]], ['part'] * 3) as zips:
            install.check_zip(zips[0], 10 * MiB, install.map_member)

    def test_a_map_packed_some_other_way_is_not_offered(self):
        """What a later version might publish: the rest of its list still counts (1.0.1 and 1.0.2 would offer it and fail)."""
        def entry(mid, *kinds, names=None):
            return {'id': mid, 'available': True, 'installed_bytes': 5, 'files': [
                {'name': (names or 'abcdef')[i] + '.bin', 'url': f'{self.base}/x', 'size': 1, 'sha256': '0' * 64, 'kind': k} for i, k in enumerate(kinds)]}
        v = manifest.validate({'version': 1, 'maps': [entry('A', 'zip'), entry('B', 'part', 'part'), entry('C', 'part'), entry('D', 'zip', 'part'),
                                                      entry('E', 'zst'), entry('F', 'part', 'part', names='xx'), entry('G', 'zip', 'zip')]}, ALLOWED)
        self.assertEqual([x['id'] for x in v['maps']], ['A', 'B', 'G'])

    def test_the_ai_is_suggested_only_with_room_for_spain_and_portugal(self):
        """The first run has the map of Spain and Portugal chosen already, so what it takes counts before the AI is suggested."""
        mf, _, _ = self.in_parts(4, 'ES-PT', 'España y Portugal', 'countries')
        big = {**mf.current, 'maps': [{**mf.current['maps'][0], 'installed_bytes': 50 * 10 ** 9}]}
        hw = {'ram_bytes': 64 * 2 ** 30, 'gpus': [], 'unified_memory': True, 'ai': {'fits': True, 'why': ''},
              'disks': [{'path': str(self.parent), 'free_bytes': 40 * 10 ** 9, 'total_bytes': 10 ** 12}]}
        with mock.patch.object(hardware, 'disk_of', lambda p: (40 * 10 ** 9, 10 ** 12)):
            r = self.setup(manifest=manifest.Manifest(bundled=big, remote=None)).recommend(hw)
            self.assertEqual((r['pack'], r['ai']), ('small', False))
            for maps in ([], [{**big['maps'][0], 'id': 'ES', 'kind': 'country'}]):      # all of Spain is an option, not the one chosen
                r = self.setup(manifest=manifest.Manifest(bundled={**big, 'maps': maps}, remote=None)).recommend(hw)
                self.assertEqual((r['pack'], r['ai']), ('small', True))


class ReleaseManifest(unittest.TestCase):
    """Lastbook ES: packaging/release_manifest.py, which writes what the app carries and what the release publishes."""

    def test_maps_from_two_releases_and_the_published_copy(self):
        tmp = shorttemp.mkdtemp('lastbook-manifest-')
        self.addCleanup(shutil.rmtree, tmp, ignore_errors=True)
        rel = 'https://github.com/ignFT37/Lastbook-ES-PT/releases/download'

        def folder(name, mid, kind, *files):
            (tmp / name).mkdir()
            (tmp / name / 'regions.json').write_text(json.dumps({'regions': [{'id': mid, 'title': mid, 'kind': kind, 'installed_bytes': 9, 'includes': 'x', 'files': [
                {'name': n, 'size': 5, 'sha256': '0' * 64, 'kind': k} for n, k in files]}]}), encoding='utf-8')
            return str(tmp / name)
        (tmp / 'packs.json').write_text(json.dumps({'packs': [{'id': 'small', 'available': True, 'installed_bytes': 5, 'map': 'base', 'files': [
            {'name': 'a.zip', 'url': 'https://downloads.lastbook.org/a.zip', 'size': 1, 'sha256': '0' * 64}]}]}), encoding='utf-8')
        regions = folder('old', 'ES-RI', 'community', ('ri.zip', 'zip'))
        spain = folder('new', 'ES', 'country', ('es.zip.001', 'part'), ('es.zip.002', 'part'))
        iberia = folder('newer', 'ES-PT', 'countries', ('es-pt.zip.001', 'part'), ('es-pt.zip.002', 'part'))

        def build(*maps):
            return subprocess.run([sys.executable, '-B', str(ROOT / 'packaging' / 'release_manifest.py'), '--packs', str(tmp / 'packs.json'), '--out', str(tmp / 'app.json'),
                                   '--publish-out', str(tmp / 'public.json'), *maps], capture_output=True, text=True, encoding='utf-8', errors='replace', timeout=60)
        r = build('--maps-from', spain, '--maps-base', f'{rel}/v1.1.0', '--maps-from', regions, '--maps-base', f'{rel}/v1.0.1/', '--maps-from', iberia, '--maps-base', f'{rel}/v1.2.0')
        self.assertEqual(r.returncode, 0, r.stderr)
        carried, public = (json.loads((tmp / n).read_text(encoding='utf-8')) for n in ('app.json', 'public.json'))
        self.assertEqual({x['id']: [f['url'] for f in x['files']] for x in carried['maps']},
                         {'ES': [f'{rel}/v1.1.0/es.zip.001', f'{rel}/v1.1.0/es.zip.002'], 'ES-RI': [f'{rel}/v1.0.1/ri.zip'],
                          'ES-PT': [f'{rel}/v1.2.0/es-pt.zip.001', f'{rel}/v1.2.0/es-pt.zip.002']})
        self.assertEqual([x['id'] for x in public['maps']], ['ES-RI'])      # 1.0.1 and 1.0.2 read it: a map in parts would fail there
        self.assertEqual({k: v for k, v in public.items() if k != 'maps'}, {k: v for k, v in carried.items() if k != 'maps'})
        self.assertEqual([x['id'] for x in manifest.merge(manifest.validate(carried), manifest.validate(public))['maps']], ['ES-RI', 'ES', 'ES-PT'])
        for maps in (('--maps-from', spain), ('--maps-from', spain, '--maps-base', rel, '--maps-from', spain, '--maps-base', rel),
                     ('--maps-from', folder('bad', 'ES', 'country', ('es.zip.001', 'part')), '--maps-base', rel)):
            self.assertNotEqual(build(*maps).returncode, 0, maps)


class SpainLibrary(unittest.TestCase):
    """Lastbook ES: engine/setup/spain.py puts the Spanish documents into a library setup has just unpacked."""

    def setUp(self):
        from engine.setup import spain
        self.spain = spain
        self.tmp = shorttemp.mkdtemp('lastbook-spain-')
        self.lib = self.tmp / 'LastbookData'
        data = self.lib / 'library-data'
        data.mkdir(parents=True)
        (data / 'catalog.json').write_text(json.dumps([{'id': 'doc-1', 'title': 'Old'}]))
        (data / 'summary.json').write_text(json.dumps({'resources': 5, 'pdfs': 2}))
        (self.lib / 'pack.json').write_text(json.dumps({'name': 'small', 'add_ons': [], 'counts': {'pdf': 2, 'html': 1}}))
        db = sqlite3.connect(data / 'search.sqlite')
        db.execute('CREATE VIRTUAL TABLE pages USING fts5(doc_id, title, collection, category, path, page, body)')
        db.execute("INSERT INTO pages VALUES ('doc-1', 'Old', 'c', 'x', 'p', 1, 'water filter')")
        db.commit()
        db.close()
        rows = ['path\tbytes\tsha256\thow\tchanges']
        for rel in ('library-data/catalog.json', 'library-data/search.sqlite', 'library-data/summary.json', 'pack.json'):
            f = self.lib / rel
            rows.append(f'{rel}\t{f.stat().st_size}\t{sha(f.read_bytes())}\tgenerated\t')
        (self.lib / 'pack-manifest.tsv').write_text('\n'.join(rows) + '\n')
        self.add = self.tmp / 'spain-library'
        (self.add / 'documents/spain').mkdir(parents=True)
        (self.add / 'text').mkdir()
        self.pdf = b'%PDF-1.4 not really'
        (self.add / 'documents/spain/guia.pdf').write_bytes(self.pdf)
        (self.add / 'text/es-guia.txt').write_text('inundaciones en la casa\fpagina dos\f   \fpagina cuatro', encoding='utf-8')   # page 3 is blank
        self.rec = {'id': 'es-guia', 'title': 'Guia', 'kind': 'pdf', 'collection': 'Spain', 'category': 'spain-flood', 'path': 'documents/spain/guia.pdf',
                    'bytes': len(self.pdf), 'sha256': sha(self.pdf), 'pages': 4, 'text_path': 'text/es-guia.txt'}
        self.write_spec()

    def write_spec(self, rec=None):
        (self.add / 'spain-library.json').write_text(json.dumps({'version': 1, 'records': [rec or self.rec], 'added': {
            'resources': 1, 'pdfs': 1, 'pdf_pages': 4, 'document_bytes': len(self.pdf), 'counts.pdf': 1}}))

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def load(self, rel):
        return json.loads((self.lib / rel).read_text(encoding='utf-8'))

    def test_adds_the_documents(self):
        self.assertEqual(self.spain.add_library(self.lib, self.add), 1)
        data = self.lib / 'library-data'
        self.assertEqual([r['id'] for r in self.load('library-data/catalog.json')], ['doc-1', 'es-guia'])
        self.assertEqual((data / 'documents/spain/guia.pdf').read_bytes(), self.pdf)
        self.assertTrue((data / 'text/es-guia.txt').is_file())
        db = sqlite3.connect(data / 'search.sqlite')
        self.assertEqual(db.execute("SELECT page FROM pages WHERE pages MATCH 'inundaciones'").fetchall(), [(1,)])
        self.assertEqual(db.execute("SELECT page FROM pages WHERE doc_id='es-guia' ORDER BY page").fetchall(), [(1,), (2,), (4,)])   # the blank page is not indexed
        self.assertEqual(db.execute("SELECT count(*) FROM pages WHERE doc_id='doc-1'").fetchone()[0], 1)       # what was there stays
        db.close()
        self.assertEqual(self.load('library-data/summary.json'), {'resources': 6, 'pdfs': 3, 'pdf_pages': 4, 'document_bytes': len(self.pdf)})
        pack = self.load('pack.json')
        self.assertEqual((pack['add_ons'], pack['counts']['pdf'], pack['counts']['html']), (['spain'], 3, 1))
        self.assertEqual(self.load('library-data/spain-addon.json')['ids'], ['es-guia'])

    def test_pack_manifest_stays_true(self):
        """Repair compares every library file with pack-manifest.tsv: the rows of what changed, and of what was added, are right."""
        self.spain.add_library(self.lib, self.add)
        rows = [l.split('\t') for l in (self.lib / 'pack-manifest.tsv').read_text().splitlines()[1:]]
        by = {r[0]: r for r in rows}
        for rel in ('library-data/catalog.json', 'library-data/search.sqlite', 'library-data/summary.json', 'pack.json',
                    'library-data/documents/spain/guia.pdf', 'library-data/text/es-guia.txt', 'library-data/spain-addon.json'):
            f = self.lib / rel
            self.assertIn(rel, by)
            self.assertEqual((int(by[rel][1]), by[rel][2]), (f.stat().st_size, sha(f.read_bytes())), rel)

    def test_twice_is_harmless(self):
        self.assertEqual(self.spain.add_library(self.lib, self.add), 1)
        self.assertEqual(self.spain.add_library(self.lib, self.add), 1)
        self.assertEqual(len(self.load('library-data/catalog.json')), 2)
        self.assertEqual(self.load('library-data/summary.json')['resources'], 6)

    def test_a_damaged_file_adds_nothing(self):
        (self.add / 'documents/spain/guia.pdf').write_bytes(b'%PDF-1.4 tampered!!')
        with self.assertRaises(ValueError):
            self.spain.add_library(self.lib, self.add)
        self.assertEqual(len(self.load('library-data/catalog.json')), 1)
        self.assertFalse((self.lib / 'library-data/documents/spain').exists())

    def test_paths_stay_inside_the_library(self):
        for bad in ('../../outside.pdf', '/etc/passwd', 'C:/x.pdf', 'documents\\..\\x.pdf'):
            with self.assertRaises(ValueError, msg=bad):
                self.write_spec({**self.rec, 'path': bad})
                self.spain.add_library(self.lib, self.add)

    def test_no_add_on_adds_nothing(self):
        self.assertEqual(self.spain.add_library(self.lib, self.tmp / 'nothing-here'), 0)
        self.assertEqual(len(self.load('library-data/catalog.json')), 1)

    def next_version(self, keep=True):
        """The add-on of a later version of the app: the guide with another text (or without it) and a new sheet for Portugal."""
        page = b'<p>ficha</p>'
        (self.add / 'documents/spain/ficha.html').write_bytes(page)
        (self.add / 'text/pt-ficha.txt').write_text('cheias en Portugal', encoding='utf-8')
        sheet = {'id': 'pt-ficha', 'title': 'Ficha', 'kind': 'html', 'collection': 'Portugal', 'category': 'portugal-alerts', 'path': 'documents/spain/ficha.html',
                 'bytes': len(page), 'sha256': sha(page), 'text_path': 'text/pt-ficha.txt'}
        pdf = b'%PDF-1.4 another edition'
        (self.add / 'documents/spain/guia.pdf').write_bytes(pdf)
        (self.add / 'text/es-guia.txt').write_text('riadas en la casa', encoding='utf-8')
        guide = {**self.rec, 'bytes': len(pdf), 'sha256': sha(pdf), 'pages': 1}
        added = {'resources': 2, 'pdfs': 1, 'pdf_pages': 1, 'web_pages': 1, 'document_bytes': len(pdf) + len(page), 'counts.pdf': 1, 'counts.html': 1}
        if not keep:
            added = {'resources': 1, 'web_pages': 1, 'document_bytes': len(page), 'counts.html': 1}
        (self.add / 'spain-library.json').write_text(json.dumps({'version': 1, 'records': ([guide] if keep else []) + [sheet], 'added': added}))

    def found(self, word):
        db = sqlite3.connect(self.lib / 'library-data/search.sqlite')
        try:
            return db.execute('SELECT doc_id FROM pages WHERE pages MATCH ?', (word,)).fetchall()
        finally:
            db.close()

    def manifest_is_true(self):
        for l in (self.lib / 'pack-manifest.tsv').read_text(encoding='utf-8').splitlines()[1:]:
            rel, size, digest = l.split('\t')[:3]
            f = self.lib / rel
            self.assertEqual((int(size), digest), (f.stat().st_size, sha(f.read_bytes())), rel)

    def test_an_installed_library_gets_the_documents_of_a_later_version(self):
        self.spain.add_library(self.lib, self.add)
        self.assertEqual(self.spain.refresh(self.lib, self.add), 0)            # the same version: nothing to do
        self.next_version()
        self.assertEqual(self.spain.refresh(self.lib, self.add), 2)
        self.assertEqual([r['id'] for r in self.load('library-data/catalog.json')], ['doc-1', 'es-guia', 'pt-ficha'])
        self.assertEqual((self.found('inundaciones'), self.found('riadas'), self.found('cheias'), self.found('water')),
                         ([], [('es-guia',)], [('pt-ficha',)], [('doc-1',)]))
        self.assertEqual((self.lib / 'library-data/documents/spain/guia.pdf').read_bytes(), b'%PDF-1.4 another edition')
        summary, pack = self.load('library-data/summary.json'), self.load('pack.json')
        self.assertEqual((summary['resources'], summary['pdfs'], summary['pdf_pages'], summary['web_pages']), (7, 3, 1, 1))
        self.assertEqual((pack['add_ons'], pack['counts']), (['spain'], {'pdf': 3, 'html': 2}))
        self.manifest_is_true()
        self.assertEqual(self.spain.refresh(self.lib, self.add), 0)            # and only once

    def test_a_document_no_longer_carried_comes_out(self):
        self.spain.add_library(self.lib, self.add)
        self.next_version(keep=False)
        self.assertEqual(self.spain.refresh(self.lib, self.add), 2)
        self.assertEqual([r['id'] for r in self.load('library-data/catalog.json')], ['doc-1', 'pt-ficha'])
        self.assertFalse((self.lib / 'library-data/documents/spain/guia.pdf').exists())
        self.assertEqual((self.found('inundaciones'), self.found('riadas')), ([], []))
        self.assertEqual(self.load('library-data/summary.json')['resources'], 6)
        self.manifest_is_true()

    def test_a_refresh_cut_short_is_done_again(self):
        self.spain.add_library(self.lib, self.add)
        self.next_version()
        save, self.spain._save = self.spain._save, None                          # stops after the search index, before the catalog
        try:
            with self.assertRaises(TypeError):
                self.spain.refresh(self.lib, self.add)
        finally:
            self.spain._save = save
        self.assertEqual(self.spain.refresh(self.lib, self.add), 2)
        self.assertEqual((self.found('riadas'), self.found('cheias')), ([('es-guia',)], [('pt-ficha',)]))      # once each
        self.manifest_is_true()

    def test_a_library_without_the_add_on_is_not_touched(self):
        before = (self.lib / 'library-data/catalog.json').read_bytes()
        self.assertEqual(self.spain.refresh(self.lib, self.add), 0)
        self.assertEqual((self.lib / 'library-data/catalog.json').read_bytes(), before)
        self.assertFalse((self.lib / 'library-data/documents').exists())

    def test_a_damaged_later_version_changes_nothing(self):
        self.spain.add_library(self.lib, self.add)
        self.next_version()
        (self.add / 'documents/spain/ficha.html').write_bytes(b'<p>otra</p>')
        with self.assertRaises(ValueError):
            self.spain.refresh(self.lib, self.add)
        self.assertEqual([r['id'] for r in self.load('library-data/catalog.json')], ['doc-1', 'es-guia'])
        self.assertEqual(self.found('inundaciones'), [('es-guia',)])
        self.manifest_is_true()


class AddressIndexes(Maps):
    def address_manifest(self, wrong_path=False):
        mf, maps = self.map_manifest()
        name = 'Lastbook-Addresses-CA.zip'
        payload = b'address index fixture' * 1000
        buf = io.BytesIO()
        with zipfile.ZipFile(buf, 'w') as archive:
            path = 'derived/geo/map.sqlite' if wrong_path else 'derived/geo/addresses/CA.sqlite'
            archive.writestr(path, payload)
        data = buf.getvalue()
        self.files.data[name] = data
        mf.current['address_indexes'] = [{'id': 'CA', 'title': 'California', 'available': True,
            'installed_bytes': len(payload), 'download_bytes': len(data),
            'files': [{'name': name, 'url': f'{self.base}/{name}', 'size': len(data), 'sha256': sha(data), 'kind': 'zip'}]}]
        return mf, payload

    def test_fresh_map_download_includes_addresses(self):
        mf, payload = self.address_manifest()
        setup = self.setup(manifest=mf)
        job = setup.start('small', map_id='CA')
        self.assertEqual([item['kind'] for item in job['items']], ['pack', 'map', 'addresses'])
        self.assertEqual(self.wait(setup)['state'], 'done')
        library, _ = api.startup(self.settings)
        self.assertEqual((library / 'derived/geo/addresses/CA.sqlite').read_bytes(), payload)
        self.assertEqual(self.setup('manage', current=library, manifest=mf).current_info()['address_indexes'], ['CA'])

    def test_existing_map_downloads_only_missing_index(self):
        mf, payload = self.address_manifest()
        library = self.parent / 'LastbookData'
        (library / 'library-data').mkdir(parents=True)
        (library / 'library-data/catalog.json').write_text('{}')
        (library / 'pack.json').write_text('{"name":"small","map":"CA"}')
        (library / 'derived/geo').mkdir(parents=True)
        (library / 'derived/geo/map.sqlite').write_bytes(b'existing map')
        setup = self.setup('manage', current=library, manifest=mf)
        job = setup.start(map_id='CA')
        self.assertEqual([item['kind'] for item in job['items']], ['addresses'])
        self.assertIsNotNone(setup._checked_job(json.loads(json.dumps(setup.job))))
        self.assertEqual(self.wait(setup)['state'], 'done')
        self.assertEqual((library / 'derived/geo/map.sqlite').read_bytes(), b'existing map')
        self.assertEqual((library / 'derived/geo/addresses/CA.sqlite').read_bytes(), payload)
        self.assertEqual(setup.start(address_id='CA')['code'], 'nothing')

    def test_all_library_can_add_one_state_addresses(self):
        mf, payload = self.address_manifest()
        library = self.parent / 'LastbookData'
        (library / 'library-data').mkdir(parents=True)
        (library / 'library-data/catalog.json').write_text('{}')
        (library / 'pack.json').write_text('{"name":"all","map":"us"}')
        setup = self.setup('manage', current=library, manifest=mf)
        job = setup.start(address_id='CA')
        self.assertEqual([item['kind'] for item in job['items']], ['addresses'])
        self.assertEqual(self.wait(setup)['state'], 'done')
        self.assertEqual(install.map_name(library), 'us')
        self.assertEqual((library / 'derived/geo/addresses/CA.sqlite').read_bytes(), payload)

    def test_index_cannot_replace_map_files(self):
        mf, _ = self.address_manifest(wrong_path=True)
        setup = self.setup(manifest=mf)
        setup.start('small', address_id='CA')
        self.assertEqual(self.wait(setup)['error']['code'], 'unpack')

    def test_addresses_survive_pack_upgrade(self):
        old = self.tmp / 'old'
        new = self.tmp / 'new'
        (old / 'derived/geo/addresses').mkdir(parents=True)
        source = old / 'derived/geo/addresses/CA.sqlite'
        source.write_bytes(b'address index')
        new.mkdir()
        install.carry_over(old, new)
        self.assertEqual((new / 'derived/geo/addresses/CA.sqlite').read_bytes(), b'address index')
        self.assertFalse(source.exists())

    def test_addresses_of_a_map_stay_with_it(self):
        """Lastbook ES: Portugal's addresses came with the map of Spain and Portugal. A library with Spain's map alone does not take them,
        and one that lists them gets them back (a switch undone)."""
        old, new = self.tmp / 'old', self.tmp / 'new'
        for lib, name, countries in ((old, 'ES-PT', ('ES', 'PT')), (new, 'ES', ('ES',))):
            (lib / 'derived/geo/addresses').mkdir(parents=True)
            for c in countries:
                (lib / f'derived/geo/addresses/{c}.sqlite').write_bytes(name.encode())
            (lib / 'map-set.json').write_text(json.dumps({'name': name, 'files': {f'derived/geo/addresses/{c}.sqlite': len(name) for c in countries}}), encoding='utf-8')
        install.carry_over(old, new)
        self.assertEqual([p.name for p in (new / 'derived/geo/addresses').iterdir()], ['ES.sqlite'])
        self.assertTrue((old / 'derived/geo/addresses/PT.sqlite').is_file())
        os.replace(old / 'derived/geo/addresses/PT.sqlite', new / 'derived/geo/addresses/PT.sqlite')
        install.carry_over(new, old)
        self.assertEqual((old / 'derived/geo/addresses/PT.sqlite').read_bytes(), b'ES-PT')

    def test_unavailable_address_index_does_not_block_map(self):
        mf, _ = self.address_manifest()
        mf.current['address_indexes'][0]['available'] = False
        setup = self.setup(manifest=mf)
        job = setup.start('small', map_id='CA')
        self.assertEqual([item['kind'] for item in job['items']], ['pack', 'map'])
        self.assertEqual(self.wait(setup)['state'], 'done')
        library, _ = api.startup(self.settings)
        self.assertEqual(install.map_name(library), 'CA')

    def test_missing_address_index_does_not_block_map(self):
        mf, _ = self.address_manifest()
        mf.current['address_indexes'][0]['id'] = 'RI'
        setup = self.setup(manifest=mf)
        job = setup.start('small', map_id='CA')
        self.assertEqual([item['kind'] for item in job['items']], ['pack', 'map'])
        self.assertEqual(self.wait(setup)['state'], 'done')

    def test_explicit_unavailable_address_index_is_rejected(self):
        mf, _ = self.address_manifest()
        mf.current['address_indexes'][0]['available'] = False
        setup = self.setup(manifest=mf)
        self.assertEqual(setup.start('small', address_id='CA')['code'], 'unavailable')
        self.assertEqual(setup.start('small', address_id='HI')['code'], 'unavailable')

    def test_address_manifest_validation_and_pinning(self):
        mf, _ = self.address_manifest()
        validated = manifest.validate(mf.current, ALLOWED)
        self.assertIsNotNone(validated)
        bad = json.loads(json.dumps(mf.current))
        bad['address_indexes'][0]['id'] = '../CA'
        self.assertIsNone(manifest.validate(bad, ALLOWED))
        fetched = json.loads(json.dumps(validated))
        fetched['address_indexes'][0]['files'][0]['sha256'] = '0' * 64
        merged = manifest.merge(validated, fetched)
        self.assertEqual(merged['address_indexes'][0]['files'], validated['address_indexes'][0]['files'])


class ContentRevisions(Base):
    def revised_manifest(self, revision='2026-11-13-small-v2', actual_revision=None):
        metadata = {'name': 'small', 'map': 'base', 'content_revision': actual_revision or revision}
        path = self.tmp / 'new-small.zip'
        installed = make_pack(path, {'library-data/catalog.json': b'{}',
                                    'pack.json': json.dumps(metadata).encode(),
                                    'derived/geo/map.sqlite': b'base map',
                                    'library-data/new.txt': b'new content'})
        data = path.read_bytes()
        self.files.data['Lastbook-Small.zip'] = data
        mf = self.manifest()
        pack = mf.current['packs'][0]
        pack.update(revision=revision, installed_bytes=installed, download_bytes=len(data))
        pack['files'][0].update(size=len(data), sha256=sha(data))
        return mf

    def old_library(self, revision=''):
        lib = self.parent / 'LastbookData'
        (lib / 'library-data').mkdir(parents=True)
        (lib / 'library-data/catalog.json').write_text('{}')
        (lib / 'pack.json').write_text(json.dumps({'name': 'small', 'content_revision': revision, 'map': 'MI'}))
        geo = lib / 'derived/geo'
        geo.mkdir(parents=True)
        (geo / 'map.sqlite').write_bytes(b'my detailed state map')
        (lib / 'map-set.json').write_text(json.dumps({'name': 'MI', 'files': {'derived/geo/map.sqlite': 21}}))
        (lib / 'models').mkdir()
        (lib / 'models/model.gguf').write_bytes(self.model)
        (geo / 'addresses').mkdir()
        (geo / 'addresses/MI.sqlite').write_bytes(b'my address index')
        (geo / 'addresses/MI.json').write_text('{"files": {}}')
        return lib

    def test_same_pack_refresh_preserves_map_model_and_addresses(self):
        mf = self.revised_manifest()
        library = self.old_library()
        setup = self.setup('manage', current=library, manifest=mf)
        job = setup.start('small', folder=str(library))
        self.assertEqual([item['kind'] for item in job['items']], ['pack'])
        self.assertEqual(setup.job['plan']['pack']['revision'], '2026-11-13-small-v2')
        self.assertEqual(self.wait(setup)['state'], 'done')
        opened, _ = api.startup(self.settings)
        self.assertEqual(opened, library)
        self.assertEqual((library / 'derived/geo/map.sqlite').read_bytes(), b'my detailed state map')
        self.assertEqual(install.map_name(library), 'MI')
        self.assertEqual((library / 'models/model.gguf').read_bytes(), self.model)
        self.assertEqual((library / 'derived/geo/addresses/MI.sqlite').read_bytes(), b'my address index')
        self.assertTrue((library / 'derived/geo/addresses/MI.json').exists())
        refreshed = self.setup('manage', current=library, manifest=mf)
        self.assertEqual(refreshed.current_info()['content_revision'], '2026-11-13-small-v2')
        self.assertEqual(refreshed.start('small', folder=str(library))['code'], 'nothing')

    def test_manifest_revision_validation(self):
        mf = self.revised_manifest()
        self.assertEqual(manifest.validate(mf.current, ALLOWED)['packs'][0]['revision'], '2026-11-13-small-v2')
        mf.current['packs'][0]['revision'] = {'unsafe': 'shape'}
        self.assertIsNone(manifest.validate(mf.current, ALLOWED))

    def test_revised_download_rejects_wrong_content_version(self):
        mf = self.revised_manifest(actual_revision='old')
        library = self.old_library()
        setup = self.setup('manage', current=library, manifest=mf)
        setup.start('small')
        self.assertEqual(self.wait(setup)['error']['code'], 'unpack')
        self.assertEqual((library / 'derived/geo/map.sqlite').read_bytes(), b'my detailed state map')

    def test_legacy_manifest_does_not_refresh_same_pack(self):
        library = self.old_library()
        setup = self.setup('manage', current=library)
        self.assertEqual(setup.start('small', folder=str(library))['code'], 'nothing')


class Recommend(Base):
    def hw(self, ram, free, gpus=(), unified=True):
        return {'ram_bytes': ram, 'gpus': list(gpus), 'unified_memory': unified, 'disks': [{'path': str(self.parent), 'free_bytes': free, 'total_bytes': 10 ** 12}],
                'ai': hardware.estimate_ai(ram, list(gpus), unified, 19_027_384_256)}

    def test_estimates(self):
        self.assertFalse(hardware.estimate_ai(16 * 2 ** 30, [], True, 19_027_384_256)['fits'])
        self.assertTrue(hardware.estimate_ai(24 * 2 ** 30, [], True, 19_027_384_256)['fits'])        # no blanket 32 GB floor
        self.assertFalse(hardware.estimate_ai(16 * 2 ** 30, [], False, 19_027_384_256)['fits'])
        self.assertTrue(hardware.estimate_ai(16 * 2 ** 30, [{'name': 'RTX', 'vram_bytes': 12 * 2 ** 30}], False, 19_027_384_256)['fits'])
        self.assertTrue(hardware.estimate_ai(32 * 2 ** 30, [], True, 19_027_384_256)['estimate'])

    def test_apple_silicon_on_linux(self):
        tree = Path(self.parent) / 'device-tree'
        tree.mkdir(parents=True)
        self.assertIsNone(hardware._apple_silicon_linux(tree))
        (tree / 'compatible').write_bytes(b'apple,j293\0apple,t8103\0apple,arm-platform\0')
        (tree / 'model').write_bytes(b'Apple MacBook Pro (13-inch, M1, 2020)\0')
        self.assertEqual(hardware._apple_silicon_linux(tree), 'Apple MacBook Pro (13-inch, M1, 2020)')
        (tree / 'compatible').write_bytes(b'raspberrypi,5-model-b\0brcm,bcm2712\0')
        self.assertIsNone(hardware._apple_silicon_linux(tree))

    def test_pack_and_ai_by_space(self):
        s = self.setup()
        with mock.patch.object(hardware, 'disk_of', lambda p: (10 ** 12, 2 * 10 ** 12)):
            r = s.recommend(self.hw(64 * 2 ** 30, 10 ** 12))
        self.assertEqual((r['pack'], r['ai']), ('small', True))
        with mock.patch.object(hardware, 'disk_of', lambda p: (10 ** 8, 10 ** 11)):
            r = s.recommend(self.hw(64 * 2 ** 30, 10 ** 8))
        self.assertIsNone(r['pack'])
        self.assertIn('free', r['why'])
        with mock.patch.object(hardware, 'disk_of', lambda p: (10 ** 12, 2 * 10 ** 12)):
            r = s.recommend(self.hw(8 * 2 ** 30, 10 ** 12))
        self.assertEqual((r['pack'], r['ai']), ('small', False))

    def test_home_disk_first(self):
        """Fresh-user test, 12 Nov: an 8 TB home disk with 137 GB free and an external drive with 605 GB. The library stays on the home disk."""
        m = self.manifest().current
        medium = {**m['packs'][0], 'id': 'medium', 'title': 'Medium', 'installed_bytes': 67 * 10 ** 9, 'download_bytes': 67 * 10 ** 9,
                  'files': [{**m['packs'][0]['files'][0], 'name': 'Lastbook-Medium.zip', 'size': 67 * 10 ** 9}]}
        small = {**m['packs'][0], 'installed_bytes': 8 * 10 ** 9, 'download_bytes': 8 * 10 ** 9,
                 'files': [{**m['packs'][0]['files'][0], 'size': 8 * 10 ** 9}]}
        all_pack = {**medium, 'id': 'all', 'title': 'All', 'installed_bytes': 400 * 10 ** 9}
        s = self.setup(manifest=manifest.Manifest(bundled={**m, 'packs': [small, medium, all_pack]}, remote=None))
        with mock.patch.object(hardware, 'disk_of', return_value=(10 ** 12, 2 * 10 ** 12)):
            self.assertEqual(s.recommend(self.hw(512 * 2 ** 30, 10 ** 12))['pack'], 'small')
            low_ram = s.recommend(self.hw(8 * 2 ** 30, 10 ** 12))
            self.assertEqual((low_ram['pack'], low_ram['ai']), ('small', False))
        ext = {'path': '/Volumes/Ext', 'name': 'Ext', 'free_bytes': 605 * 10 ** 9, 'total_bytes': 10 ** 12}
        hw = {**self.hw(512 * 2 ** 30, 137 * 10 ** 9), 'disks': [{'path': str(self.home), 'free_bytes': 137 * 10 ** 9, 'total_bytes': 8 * 10 ** 12}, ext]}
        same = lambda a, b: not str(a).startswith('/Volumes/')
        with mock.patch.object(hardware, 'disk_of', lambda p: (137 * 10 ** 9, 8 * 10 ** 12)), mock.patch.object(api, '_same_disk', same):
            r = s.recommend(hw)
            self.assertEqual((r['pack'], r['folder']), ('small', str(self.parent)))
            self.assertTrue(r['ai'])
            self.assertIn('Small is selected', r['why'])
        with mock.patch.object(hardware, 'disk_of', lambda p: (10 * 10 ** 9, 8 * 10 ** 12)), mock.patch.object(api, '_same_disk', same):
            r = s.recommend({**hw, 'disks': [{'path': str(self.home), 'free_bytes': 10 ** 10, 'total_bytes': 8 * 10 ** 12}, ext]})
            self.assertEqual((r['pack'], r['folder']), ('small', str(Path('/Volumes/Ext'))))
            self.assertIn('Keep that disk connected', r['why'])

    def test_disk_detection_never_scans_unselected_drives(self):
        original_stat = Path.stat

        def stat(path, *args, **kwargs):
            self.assertFalse(str(path).startswith('/Volumes'), str(path))
            return original_stat(path, *args, **kwargs)

        for platform in ('darwin', 'win32'):
            with self.subTest(platform=platform), \
                    mock.patch.object(sys, 'platform', platform), \
                    mock.patch.object(Path, 'stat', stat), \
                    mock.patch.object(Path, 'iterdir', side_effect=AssertionError('Automatic directory scan')), \
                    mock.patch.object(Path, 'home', side_effect=AssertionError('Automatic home probe')), \
                    mock.patch.object(hardware, 'disk_name', return_value='Selected disk'):
                disks = hardware.candidate_disks([self.parent])
                self.assertEqual([d['path'] for d in disks], [str(self.parent)])
                self.assertGreater(disks[0]['free_bytes'], 0)
                self.assertEqual(hardware.candidate_disks(), [])

    def test_hardware_here(self):
        hw = hardware.detect([self.parent])
        self.assertIn(hw['os'], ('macos', 'windows', 'linux'))
        self.assertGreater(hw['ram_bytes'], 2 ** 30)
        self.assertTrue(hw['disks'] and hw['disks'][0]['free_bytes'] > 0)


class Through(Base):
    """/api/setup/* over the app's bridge, as the window asks: no socket."""

    def test_bridge(self):
        import bridge as B
        s = self.setup()
        with mock.patch.object(api, 'SETUP', s):
            b = B.Bridge(api.SetupServer, 'buffer', B.ORIGIN_WINDOWS, tmpdir=str(self.tmp))
            got = []
            done = threading.Event()

            def ask(method, path, headers=None, body=None):
                got.clear(); done.clear()
                b.fetch(method, B.ORIGIN_WINDOWS + path, headers or {}, body, lambda r: (got.append(r), done.set()))
                done.wait(20)
                return got[0]
            r = ask('GET', '/api/setup/state')
            self.assertEqual(r.status, 200)
            self.assertEqual(json.loads(r.body)['mode'], 'first-run')
            r = ask('POST', '/api/setup/start', {'Content-Type': 'application/json'}, b'{"pack":"small"}')
            self.assertEqual(r.status, 403)       # no launch key
            r = ask('POST', '/api/setup/pause', {'Content-Type': 'application/json', 'X-Lastbook-Key': b.key}, b'{}')
            self.assertEqual(r.status, 200)
            r = ask('GET', '/')
            self.assertEqual(r.status, 200)
            self.assertTrue(b.top_url_ok(B.ORIGIN_WINDOWS + '/ui/setup.html'))
            r = ask('GET', '/documents/x.pdf')
            self.assertEqual(r.status, 404)


@unittest.skipUnless(os.environ.get('LASTBOOK_FULL_DISK') == '1' and sys.platform == 'darwin', 'LASTBOOK_FULL_DISK=1 on a Mac')
class FullDisk(Base):
    def test_disk_fills_during_download(self):
        img = self.tmp / 'small.dmg'
        subprocess.run(['hdiutil', 'create', '-size', '3m', '-fs', 'HFS+', '-volname', 'LBFULL', str(img)], check=True, capture_output=True)
        out = subprocess.run(['hdiutil', 'attach', '-nobrowse', '-mountrandom', str(self.tmp), str(img)], check=True, capture_output=True, text=True).stdout
        mount = Path(out.strip().split('\t')[-1])
        try:
            s = self.setup()
            r = s.start('small', True, str(mount))
            self.assertEqual(r['code'], 'no_space')            # refused before starting, with the numbers
            self.assertLess(r['free_bytes'], r['need_bytes'])
            d = download.Download(f'{self.base}/Lastbook-Small.zip', mount / 'x.zip', len(self.zip), sha(self.zip), download.Control(),
                                  allowed=ALLOWED, context=self.ctx)
            with self.assertRaises(download.Failed) as e:
                d.run()                                       # the space check skipped: the disk really fills
            self.assertEqual(e.exception.code, 'no_space')
        finally:
            subprocess.run(['hdiutil', 'detach', str(mount), '-force'], capture_output=True)


def child(cfg):
    """For the restart tests: run a job until killed."""
    cfg = json.loads(cfg)
    ctx = ssl.create_default_context(cafile=cfg['cert'])
    m = manifest.Manifest(bundled=cfg['manifest'], remote=None, allowed=ALLOWED, context=ctx)
    if cfg.get('slow_unpack'):
        real = install.unpack

        def slow(*a, **k):
            prog = a[4]
            return real(*a[:4], lambda d, t: (time.sleep(0.002), prog(d, t)))
        install.unpack = slow
    s = api.Setup('first-run', cfg['settings'], cfg['parent'], manifest=m, allowed=ALLOWED, context=ctx, home=cfg['home'], llm_local=False)
    print(s.start('small', False), flush=True)
    time.sleep(600)


if __name__ == '__main__':
    if len(sys.argv) > 2 and sys.argv[1] == '--child':
        child(sys.argv[2])
    else:
        unittest.main()
