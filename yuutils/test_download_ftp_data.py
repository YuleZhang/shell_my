"""FTP download, credential handling and release regression checks."""

import contextlib
import ftplib
import importlib.util
import io
from pathlib import Path
import tempfile
import unittest
from unittest import mock

SCRIPT = Path(__file__).parent / 'utils' / 'download_ftp_data.py'
spec = importlib.util.spec_from_file_location('download_ftp_data', SCRIPT)
mod = importlib.util.module_from_spec(spec)
spec.loader.exec_module(mod)


class DownloadTest(unittest.TestCase):
    def config(self, *argv):
        return mod.build_config(mod.parse_args(list(argv)))

    def test_url_and_explicit_overrides(self):
        config = self.config('ftp://reader@ftp.example.com:2121/data/a%20b',
                             '--host', 'other.example.com', '--port', '2021',
                             '--user', 'user', '--password', 'test-only-secret')
        self.assertEqual((config['host'], config['port'], config['username']),
                         ('other.example.com', 2021, 'user'))
        self.assertEqual(config['password'], 'test-only-secret')
        self.assertEqual(config['remote_path'], '/data/a b')

    def test_anonymous_and_paths_decoded_once(self):
        config = self.config('ftp://ftp.example.com/data/a%2520b')
        self.assertEqual(config['username'], 'anonymous')
        self.assertEqual(config['password'], '')
        self.assertEqual(config['remote_path'], '/data/a%20b')
        config = self.config('--host', 'ftp.example.com', '/data/a%20b')
        self.assertEqual(config['remote_path'], '/data/a%20b')

    def test_invalid_inputs(self):
        for argv in [[], ['--host', 'ftp.example.com'],
                     ['ftp://ftp.example.com/'], ['ftp://ftp.example.com/a/..'],
                     ['ftp://ftp.example.com/a%0d%0ab'],
                     ['ftp://ftp.example.com/data', '--port', '0'],
                     ['ftp://ftp.example.com:0/data'],
                     ['ftp://ftp.example.com/data', '--timeout', '0'],
                     ['ftp://ftp.example.com/data', '--url', 'ftp://ftp.example.com/b'],
                     ['--host', 'ftp.example.com', '/data', '--remote-path', '/b']]:
            with self.subTest(argv=argv), self.assertRaises(ValueError):
                self.config(*argv)

    def test_url_password_and_bad_port_are_not_echoed(self):
        for url in ['ftp://user:test-only-secret@ftp.example.com/data',
                    'ftp://test-only-secret\uff1a@ftp.example.com/data',
                    'ftp://ftp.example.com:test-only-secret/data']:
            with self.assertRaises(ValueError) as caught:
                self.config(url)
            self.assertNotIn('test-only-secret', str(caught.exception))

    def test_dry_run_does_not_connect_write_or_print_password(self):
        with tempfile.TemporaryDirectory() as directory:
            output = Path(directory) / 'output'
            argv = ['tool', 'ftp://ftp.example.com/data', '--password',
                    'test-only-secret', '--output-root', str(output), '--dry-run']
            stream = io.StringIO()
            with mock.patch('sys.argv', argv), mock.patch.object(mod.ftplib, 'FTP') as ftp:
                with contextlib.redirect_stdout(stream):
                    mod.main()
            ftp.assert_not_called()
            self.assertFalse(output.exists())
            self.assertNotIn('test-only-secret', stream.getvalue())

    def test_login_uses_argument_and_server_error_is_private(self):
        argv = ['tool', 'ftp://ftp.example.com/data', '--password', 'test-only-secret']
        for error in (ftplib.error_perm, OSError):
            with mock.patch('sys.argv', argv), mock.patch.object(mod.ftplib, 'FTP') as factory:
                ftp = factory.return_value.__enter__.return_value
                ftp.login.side_effect = error('server echoed test-only-secret')
                stream = io.StringIO()
                with contextlib.redirect_stdout(stream), self.assertRaises(SystemExit) as caught:
                    mod.main()
                ftp.login.assert_called_once_with('anonymous', 'test-only-secret')
                self.assertNotIn('test-only-secret', stream.getvalue() + str(caught.exception))

    def test_recursive_download_and_working_directory_restoration(self):
        ftp = mock.Mock()
        current = ['/']
        directories = {'/', '/data', '/data/nested'}
        files = {'/data/a.txt': b'alpha', '/data/nested/b.txt': b'beta'}

        def cwd(path):
            if path not in directories:
                raise ftplib.error_perm('550 not a directory')
            current[0] = path

        ftp.pwd.side_effect = lambda: current[0]
        ftp.cwd.side_effect = cwd
        ftp.mlsd.side_effect = lambda: iter({
            '/data': [('parent', {'type': 'pdir'}), ('a.txt', {'type': 'file'}),
                      ('nested', {'type': 'dir'})],
            '/data/nested': [('b.txt', {'type': 'file'})],
        }[current[0]])
        ftp.retrbinary.side_effect = lambda command, write: write(files[command[5:]])
        with tempfile.TemporaryDirectory() as directory, contextlib.redirect_stdout(io.StringIO()):
            target = Path(directory) / 'data'
            mod.FTPMirror(ftp).mirror_path('/data', target)
            self.assertEqual((target / 'a.txt').read_bytes(), b'alpha')
            self.assertEqual((target / 'nested/b.txt').read_bytes(), b'beta')
        self.assertEqual(current[0], '/')

    def test_list_falls_back_to_nlst_without_writing(self):
        ftp = mock.Mock()
        ftp.pwd.return_value = '/'
        ftp.mlsd.side_effect = ftplib.error_perm('500 unsupported')
        ftp.nlst.return_value = ['/data/a.txt', '.', '..']
        mirror = mod.FTPMirror(ftp)
        stream = io.StringIO()
        with mock.patch.object(mirror, 'is_dir', side_effect=[True, False]):
            with contextlib.redirect_stdout(stream):
                mirror.list_directory('/data')
        self.assertIn('[FILE] a.txt', stream.getvalue())
        ftp.retrbinary.assert_not_called()
        self.assertEqual(ftp.cwd.call_args, mock.call('/'))

    def test_unsafe_listing_rejected(self):
        for name in ('../escape', '/absolute', 'a/b', 'a\\b', 'a\r\nb'):
            ftp = mock.Mock()
            ftp.mlsd.return_value = iter([(name, {'type': 'file'})])
            with self.subTest(name=name), self.assertRaises(ValueError):
                list(mod.FTPMirror(ftp).iter_entries('/data'))

    def test_failed_download_preserves_existing_file_and_cleans_partial(self):
        ftp = mock.Mock()

        def retrieve(command, write):
            write(b'partial')
            raise OSError('connection lost')

        ftp.retrbinary.side_effect = retrieve
        with tempfile.TemporaryDirectory() as directory, contextlib.redirect_stdout(io.StringIO()):
            target = Path(directory) / 'a.txt'
            target.write_bytes(b'original')
            with self.assertRaises(OSError):
                mod.FTPMirror(ftp).download_file('/data/a.txt', target)
            self.assertEqual(target.read_bytes(), b'original')
            self.assertEqual(list(Path(directory).iterdir()), [target])

    def test_does_not_follow_local_directory_symlink(self):
        with tempfile.TemporaryDirectory() as directory:
            target = Path(directory) / 'link'
            target.symlink_to(Path(directory), target_is_directory=True)
            with self.assertRaises(ValueError):
                mod.FTPMirror(mock.Mock()).mirror_path('/data', target)


if __name__ == '__main__':
    unittest.main()
