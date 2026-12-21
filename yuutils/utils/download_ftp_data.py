#!/usr/bin/env python3

import argparse
import ftplib
import posixpath
import tempfile
from pathlib import Path
from textwrap import dedent
from urllib.parse import unquote, urlparse


DEFAULT_OUTPUT_ROOT = Path("data")


def parse_args(argv=None):
    parser = argparse.ArgumentParser(
        description="Download a file or mirror a directory from an FTP server.",
        epilog=dedent(
            """\
            Examples:
              download_ftp_data.py ftp://ftp.example.com/datasets/sample --user USER --password "$FTP_PASSWORD"
              download_ftp_data.py --host ftp.example.com --user USER --password "$FTP_PASSWORD" --remote-path /datasets/sample
            """
        ),
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    parser.add_argument(
        "source",
        nargs="?",
        help="FTP URL, or remote path when --host is also provided.",
    )
    parser.add_argument(
        "--url",
        help="FTP URL to download, for example ftp://ftp.example.com/datasets/sample.",
    )
    parser.add_argument("--host", help="FTP host or IP address.")
    parser.add_argument(
        "--port",
        type=int,
        default=None,
        help="FTP port. Default: 21, unless the URL specifies another port.",
    )
    parser.add_argument(
        "--user",
        help="FTP username. Defaults to the URL username or anonymous.",
    )
    parser.add_argument(
        "--password",
        help="FTP password supplied at runtime. Defaults to an empty password.",
        default=None,
    )
    parser.add_argument(
        "--remote-path",
        help="Remote file or directory path when using --host.",
    )
    parser.add_argument(
        "-o",
        "--output-root",
        default=str(DEFAULT_OUTPUT_ROOT),
        help=(
            "Local root directory used to store downloaded data. "
            "Downloads are saved under output-root/<basename-of-remote-path>. "
            f"Default: {DEFAULT_OUTPUT_ROOT}"
        ),
    )
    parser.add_argument(
        "--timeout",
        type=int,
        default=30,
        help="FTP connect timeout in seconds. Default: 30",
    )
    parser.add_argument(
        "--encoding",
        default="utf-8",
        help="FTP control connection encoding. Default: utf-8",
    )
    parser.add_argument(
        "--list",
        action="store_true",
        help="List immediate entries in the remote directory without downloading or writing local files.",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Only print parsed connection and target paths without downloading.",
    )
    return parser.parse_args(argv)


def looks_like_ftp_url(value: str) -> bool:
    return bool(value) and value.lower().startswith("ftp://")


def normalize_remote_path(remote_path: str) -> str:
    remote_path = remote_path or ""
    if not remote_path or remote_path == "/":
        raise ValueError("A remote file or directory path is required.")
    normalized = "/" + posixpath.normpath("/" + remote_path.lstrip("/")).lstrip("/")
    if normalized == "/" or any(c in normalized for c in "\r\n\0"):
        raise ValueError("A non-root remote path without control characters is required.")
    return normalized


def parse_ftp_url(url: str):
    try:
        parsed = urlparse(url)
    except ValueError:
        raise ValueError("Invalid FTP URL.") from None
    if parsed.scheme.lower() != "ftp":
        raise ValueError("Expected an FTP URL.")
    if not parsed.hostname:
        raise ValueError("FTP URL must include a host.")

    if parsed.password is not None:
        raise ValueError("Pass the password with --password, not in the URL.")
    try:
        port = parsed.port
    except ValueError:
        raise ValueError("Invalid FTP port.") from None

    return {
        "host": parsed.hostname,
        "port": port if port is not None else 21,
        "username": unquote(parsed.username) if parsed.username else None,
        "remote_path": normalize_remote_path(unquote(parsed.path)),
    }


def build_config(args):
    url = args.url
    if looks_like_ftp_url(args.source):
        if url:
            raise ValueError("Provide the FTP URL only once, either as source or --url.")
        url = args.source

    remote_path = args.remote_path
    if args.source and not looks_like_ftp_url(args.source):
        if remote_path:
            raise ValueError(
                "Provide the remote path only once, either as source or --remote-path."
            )
        remote_path = args.source

    url_config = parse_ftp_url(url) if url else {}
    host = args.host or url_config.get("host")
    if not host:
        raise ValueError("Please provide an FTP host via URL or --host.")

    port = args.port if args.port is not None else url_config.get("port", 21)
    if not 1 <= port <= 65535:
        raise ValueError("FTP port must be between 1 and 65535.")
    if args.timeout <= 0:
        raise ValueError("Timeout must be positive.")

    return {
        "host": host,
        "port": port,
        "username": args.user or url_config.get("username") or "anonymous",
        "password": args.password if args.password is not None else "",
        "remote_path": normalize_remote_path(
            remote_path or url_config.get("remote_path")
        ),
        "encoding": args.encoding,
    }


def resolve_local_target(output_root: Path, remote_path: str) -> Path:
    return output_root / safe_name(remote_path)


def safe_name(name: str) -> str:
    return posixpath.basename(name.rstrip("/"))


class FTPMirror:
    def __init__(self, ftp: ftplib.FTP):
        self.ftp = ftp

    def is_dir(self, remote_path: str) -> bool:
        current = self.ftp.pwd()
        try:
            self.ftp.cwd(remote_path)
            return True
        except ftplib.error_perm:
            return False
        finally:
            self.ftp.cwd(current)

    def iter_entries(self, remote_dir: str):
        current = self.ftp.pwd()
        self.ftp.cwd(remote_dir)
        try:
            try:
                for name, facts in self.ftp.mlsd():
                    entry_type = facts.get("type", "unknown")
                    if name in (".", "..") or entry_type in ("cdir", "pdir"):
                        continue
                    if not name or safe_name(name) != name or "\\" in name or any(c in name for c in "\r\n\0"):
                        raise ValueError("Unsafe FTP directory entry.")
                    yield name, entry_type
            except (ftplib.error_perm, AttributeError):
                for raw_name in self.ftp.nlst():
                    name = safe_name(raw_name)
                    if name in ("", ".", ".."):
                        continue
                    if "\\" in name or any(c in name for c in "\r\n\0"):
                        raise ValueError("Unsafe FTP directory entry.")
                    yield name, "unknown"
        finally:
            self.ftp.cwd(current)

    def list_directory(self, remote_dir: str):
        if not self.is_dir(remote_dir):
            raise SystemExit("Error: --list requires an accessible remote directory.")
        print(f"Directory listing: {remote_dir}")
        for name, entry_type in self.iter_entries(remote_dir):
            if entry_type in ("cdir", "pdir"):
                continue
            if entry_type not in ("dir", "file"):
                child_remote = posixpath.join(remote_dir, name)
                entry_type = "dir" if self.is_dir(child_remote) else "file"
            label = "DIR" if entry_type == "dir" else "FILE"
            print(f"[{label}] {name}")

    def download_file(self, remote_file: str, local_file: Path):
        local_file.parent.mkdir(parents=True, exist_ok=True)
        print(f"Downloading file: {remote_file} -> {local_file}")
        temporary = None
        try:
            with tempfile.NamedTemporaryFile(dir=local_file.parent, delete=False) as handle:
                temporary = Path(handle.name)
                self.ftp.retrbinary(f"RETR {remote_file}", handle.write)
            temporary.replace(local_file)
        finally:
            if temporary is not None and temporary.exists():
                temporary.unlink()

    def mirror_path(self, remote_path: str, local_path: Path):
        if local_path.is_symlink():
            raise ValueError("Refusing to mirror into a symbolic link.")
        if self.is_dir(remote_path):
            print(f"Mirroring directory: {remote_path} -> {local_path}")
            local_path.mkdir(parents=True, exist_ok=True)
            for name, entry_type in self.iter_entries(remote_path):
                child_remote = posixpath.join(remote_path, name)
                child_local = local_path / name
                if entry_type == "dir":
                    self.mirror_path(child_remote, child_local)
                elif entry_type == "file":
                    self.download_file(child_remote, child_local)
                else:
                    if self.is_dir(child_remote):
                        self.mirror_path(child_remote, child_local)
                    else:
                        self.download_file(child_remote, child_local)
        else:
            self.download_file(remote_path, local_path)


def main():
    args = parse_args()
    try:
        config = build_config(args)
    except ValueError as exc:
        raise SystemExit(f"Error: {exc}")

    output_root = Path(args.output_root).expanduser().resolve()
    local_target = resolve_local_target(output_root, config["remote_path"])

    print(f"FTP host: {config['host']}:{config['port']}")
    print(f"FTP user: {config['username']}")
    print(f"Remote path: {config['remote_path']}")
    if not args.list:
        print(f"Local target: {local_target}")

    if args.dry_run:
        return

    try:
        with ftplib.FTP() as ftp:
            ftp.encoding = config["encoding"]
            ftp.connect(config["host"], config["port"], timeout=args.timeout)
            ftp.login(config["username"], config["password"])
            ftp.set_pasv(True)
            mirror = FTPMirror(ftp)
            if args.list:
                mirror.list_directory(config["remote_path"])
            else:
                mirror.mirror_path(config["remote_path"], local_target)
    except ftplib.all_errors + (ValueError,):
        # Server replies can echo credentials; do not include raw exceptions.
        raise SystemExit("FTP operation failed. Check connection, credentials, paths and permissions.") from None

    print("Listing finished." if args.list else "Download finished.")


if __name__ == "__main__":
    main()
