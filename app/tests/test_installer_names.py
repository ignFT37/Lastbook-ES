#!/usr/bin/env python3
"""Lastbook ES-PT: the app was called Lastbook ES up to 1.2.2. An update leaves one set of shortcuts, with the new name, and the library where it was.

  python -B -m unittest app.tests.test_installer_names [-v]

Runs packaging/lastbook_setup.py on folders of its own: no shortcut, registry key or program of this computer is touched. Never packaged."""
import importlib.util, io, sys, tempfile, unittest, zipfile
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[2]


@unittest.skipUnless(sys.platform == 'win32', 'the Windows installer')
class Names(unittest.TestCase):
    def setUp(self):
        spec = importlib.util.spec_from_file_location('lastbook_setup_test', ROOT / 'packaging' / 'lastbook_setup.py')
        self.s = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(self.s)
        self.tmp = tempfile.TemporaryDirectory()
        t = Path(self.tmp.name)
        self.menu, self.desk, self.dir = t / 'menu', t / 'desk', t / 'Programs' / 'LastbookES'
        for d in (self.menu, self.desk, self.dir):
            d.mkdir(parents=True)
        zipped = io.BytesIO()
        with zipfile.ZipFile(zipped, 'w') as z:
            z.writestr(self.s.APP_EXE, 'new')
            z.writestr(self.s.UNINSTALLER, 'new')
        (t / 'app.zip').write_bytes(zipped.getvalue())
        s = self.s
        for name, value in (('known_folder', lambda first, *a: self.menu if first == 0xA77F5D77 else self.desk), ('install_dir', lambda: self.dir),
                            ('payload', lambda: t / 'app.zip'), ('lastbook_running', lambda: False), ('register', lambda *a: None),
                            ('unregister', lambda: None), ('make_link', lambda link, d: link.write_text('link'))):
            p = patch.object(s, name, value)
            p.start()
            self.addCleanup(p.stop)

    def tearDown(self):
        self.tmp.cleanup()

    def old_install(self, desktop):
        links = [self.menu / 'Lastbook ES.lnk'] + ([self.desk / 'Lastbook ES.lnk'] if desktop else [])
        for l in links:
            l.write_text('old')
        for f in (self.s.APP_EXE, 'Uninstall Lastbook ES.exe'):
            (self.dir / f).write_text('old')
        (self.dir / self.s.MANIFEST).write_text(f'{self.s.APP_EXE}\nUninstall Lastbook ES.exe\n' + ''.join(f'link\t{l}\n' for l in links), encoding='utf-8')

    def names(self, d):
        return sorted(p.name for p in d.iterdir())

    def test_an_update_leaves_only_the_new_name(self):
        self.old_install(desktop=True)
        (self.menu / 'Lastbook.lnk').write_text('the official app')
        self.s.install(True)
        self.assertEqual(self.names(self.menu), ['Lastbook ES-PT.lnk', 'Lastbook.lnk'])
        self.assertEqual(self.names(self.desk), ['Lastbook ES-PT.lnk'])
        self.assertEqual(self.names(self.dir), sorted([self.s.APP_EXE, self.s.UNINSTALLER, self.s.MANIFEST]))
        self.assertEqual((self.dir / self.s.APP_EXE).read_text(), 'new')

    def test_what_an_update_must_find_keeps_its_name(self):
        """The install folder, the program, the key in Apps & features and the folder of the settings and the library."""
        from engine.setup import APP_DIR
        self.assertEqual((self.s.NAME, self.s.APP_EXE, self.s.KEY.rsplit('\\', 1)[1], APP_DIR), ('LastbookES', 'LastbookES.exe', 'LastbookES', 'LastbookES'))


if __name__ == '__main__':
    unittest.main()
