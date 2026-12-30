#!/usr/bin/env python3
"""Repackage official Encore Lite 0.6.5 .deb files with freshly built EncoreApps16.dylib and forced.txt.

Preserves all unchanged companion libraries, helpers, control app, maintainer scripts,
ownership (root/wheel), permissions, and ar/tar.xz structure matching tweak/build.py.
"""
from __future__ import annotations

import argparse
import hashlib
import io
import lzma
import re
import tarfile
from pathlib import Path

TIME = 1797984000

ARCH_PATHS = {
    'iphoneos-arm': {
        'ios16_dylib': './usr/lib/EncoreApps16.dylib',
        'ios16_forced': './usr/share/encore-lite/forced.txt',
        'ios15_dylib': './usr/lib/encore-lite/15/EncoreApps16.dylib',
        'ios15_forced': './usr/share/encore-lite/15/forced.txt',
    },
    'iphoneos-arm64': {
        'ios16_dylib': './var/jb/usr/lib/encore-lite/EncoreApps16.dylib',
        'ios16_forced': './var/jb/usr/share/encore-lite/forced.txt',
        'ios15_dylib': './var/jb/usr/lib/encore-lite/15/EncoreApps16.dylib',
        'ios15_forced': './var/jb/usr/share/encore-lite/15/forced.txt',
    },
    'iphoneos-arm64e': {
        'ios16_dylib': './usr/lib/encore-lite/EncoreApps16.dylib',
        'ios16_forced': './usr/share/encore-lite/forced.txt',
        'ios15_dylib': './usr/lib/encore-lite/15/EncoreApps16.dylib',
        'ios15_forced': './usr/share/encore-lite/15/forced.txt',
    },
}


def parse_ar(data: bytes) -> dict[str, bytes]:
    if not data.startswith(b'!<arch>\n'):
        raise ValueError('Not a valid ar archive')
    pos, members = 8, {}
    while pos < len(data):
        hdr = data[pos:pos + 60]
        if len(hdr) < 60 or hdr[58:60] != b'`\n':
            raise ValueError(f'Corrupt ar header at offset {pos}')
        name = hdr[:16].decode('ascii').strip().rstrip('/')
        try:
            size = int(hdr[48:58].decode('ascii').strip())
        except ValueError as exc:
            raise ValueError(f'Invalid ar member size for {name!r} at offset {pos}') from exc
        if size < 0:
            raise ValueError(f'Negative ar member size ({size}) for {name!r} at offset {pos}')
        pos += 60
        if pos + size > len(data):
            raise ValueError(
                f'Truncated ar member {name!r}: expected {size} bytes at offset {pos}, '
                f'only {len(data) - pos} available'
            )
        if name in members:
            raise ValueError(f'Duplicate ar member {name!r}')
        members[name] = data[pos:pos + size]
        pos += size
        if size % 2:
            if pos >= len(data) or data[pos:pos + 1] != b'\n':
                raise ValueError(f'Missing or invalid odd-size ar padding after {name!r} at offset {pos}')
            pos += 1
    return members


def build_ar(entries: list[tuple[str, bytes]]) -> bytes:
    out = bytearray(b'!<arch>\n')
    for name, payload in entries:
        if len(name.encode('ascii')) > 16:
            raise ValueError(f'ar member name exceeds 16 bytes: {name!r}')
        if len(payload) >= 10**10:
            raise ValueError(f'ar member payload too large for standard ar header: {name!r}')
        header = '%-16s%-12d%-6d%-6d%-8s%-10d`\n' % (name, TIME, 0, 0, '100644', len(payload))
        out.extend(header.encode('ascii'))
        out.extend(payload)
        if len(payload) % 2:
            out.extend(b'\n')
    return bytes(out)


def read_tar_xz(compressed: bytes) -> list[tuple[tarfile.TarInfo, bytes | None]]:
    entries = []
    with tarfile.open(fileobj=io.BytesIO(lzma.decompress(compressed)), mode='r:') as tf:
        for member in tf.getmembers():
            if member.isfile():
                f = tf.extractfile(member)
                assert f is not None
                payload = f.read()
            elif member.isdir():
                payload = None
            else:
                raise ValueError(f'Unsupported tar entry type {member.type!r} for {member.name}')
            entries.append((member, payload))
    return entries


def write_tar_xz(entries: list[tuple[tarfile.TarInfo, bytes | None]]) -> bytes:
    raw = io.BytesIO()
    with tarfile.open(fileobj=raw, mode='w', format=tarfile.GNU_FORMAT) as tf:
        for orig, payload in entries:
            info = tarfile.TarInfo(orig.name)
            info.mtime = orig.mtime
            info.uname = orig.uname or 'root'
            info.gname = orig.gname or 'wheel'
            info.uid = orig.uid
            info.gid = orig.gid
            info.mode = orig.mode
            if payload is None:
                info.type = tarfile.DIRTYPE
                info.size = 0
                tf.addfile(info)
            else:
                info.type = tarfile.REGTYPE
                info.size = len(payload)
                tf.addfile(info, io.BytesIO(payload))
    return lzma.compress(raw.getvalue(), preset=9)


def verify_deb(deb_path: Path, expected_replacements: dict[str, bytes], expected_version: str) -> None:
    ar = parse_ar(deb_path.read_bytes())
    assert list(ar.keys()) == ['debian-binary', 'control.tar.xz', 'data.tar.xz'], (
        f'Unexpected ar member order in {deb_path}: {list(ar.keys())}'
    )
    assert ar.get('debian-binary') == b'2.0\n', f'Bad debian-binary in {deb_path}'
    ctrl_raw = read_tar_xz(ar['control.tar.xz'])
    ctrl_entries = {m.name: p for m, p in ctrl_raw if p is not None}
    ctrl_modes = {m.name: m.mode for m, p in ctrl_raw if p is not None}
    data_entries = {m.name: p for m, p in read_tar_xz(ar['data.tar.xz']) if p is not None}

    control_text = ctrl_entries['./control'].decode('utf-8')
    assert control_text.endswith('\n'), f'Missing trailing newline in control of {deb_path}'
    ver_match = re.search(r'^Version:\s*(\S+)$', control_text, re.M)
    assert ver_match and ver_match.group(1) == expected_version, f'Version mismatch in {deb_path}'
    expected_installed_kb = sum(len(b) for b in data_entries.values()) // 1024
    sz_match = re.search(r'^Installed-Size:\s*(\d+)$', control_text, re.M)
    assert sz_match and int(sz_match.group(1)) == expected_installed_kb, (
        f'Installed-Size mismatch in {deb_path}: expected {expected_installed_kb}, got {sz_match.group(1) if sz_match else None}'
    )

    for script in ('./preinst', './postinst', './prerm', './postrm'):
        if script in ctrl_modes:
            assert ctrl_modes[script] == 0o755, f'Bad mode {oct(ctrl_modes[script])} for {script} in {deb_path}'

    md5_lines = ctrl_entries['./md5sums'].decode('utf-8').splitlines()
    md5_map = {}
    for line in md5_lines:
        digest, rel = line.split('  ', 1)
        md5_map['./' + rel] = digest

    assert set(md5_map.keys()) == set(data_entries.keys()), f'md5sums file set mismatch in {deb_path}'
    for name, payload in data_entries.items():
        actual = hashlib.md5(payload).hexdigest()
        assert md5_map[name] == actual, f'MD5 mismatch for {name} in {deb_path}'

    for name, expected_bytes in expected_replacements.items():
        assert name in data_entries, f'Missing expected replaced file {name} in {deb_path}'
        assert data_entries[name] == expected_bytes, f'Replaced file content mismatch for {name} in {deb_path}'


def repackage_one(
    official_deb: Path,
    arch: str,
    version: str,
    replacements: dict[str, bytes],
    out_dir: Path,
) -> Path:
    if not version or any(ch.isspace() for ch in version):
        raise ValueError(f'Invalid Debian version string: {version!r}')
    ar = parse_ar(official_deb.read_bytes())
    assert ar.get('debian-binary') == b'2.0\n'

    data_entries = read_tar_xz(ar['data.tar.xz'])
    replaced_seen = set()
    new_data_entries: list[tuple[tarfile.TarInfo, bytes | None]] = []
    regular_files: dict[str, bytes] = {}
    for info, payload in data_entries:
        if info.name in replacements:
            if payload is None:
                raise ValueError(f'Target path {info.name} is a directory in {official_deb}')
            payload = replacements[info.name]
            replaced_seen.add(info.name)
        new_data_entries.append((info, payload))
        if payload is not None:
            regular_files[info.name] = payload

    missing_targets = set(replacements.keys()) - replaced_seen
    if missing_targets:
        raise ValueError(f'Expected paths not found in {official_deb}: {sorted(missing_targets)}')

    installed_size_kb = sum(len(b) for b in regular_files.values()) // 1024
    md5sums_bytes = ''.join(
        f'{hashlib.md5(regular_files[name]).hexdigest()}  {name.removeprefix("./")}\n'
        for name in sorted(regular_files)
    ).encode('utf-8')

    ctrl_entries = read_tar_xz(ar['control.tar.xz'])
    new_ctrl_entries: list[tuple[tarfile.TarInfo, bytes | None]] = []
    seen_control = False
    seen_md5sums = False
    for info, payload in ctrl_entries:
        if info.name == './control':
            assert payload is not None
            text = payload.decode('utf-8')
            text, n_ver = re.subn(r'(?m)^Version:\s*\S+$', f'Version: {version}', text)
            if n_ver != 1:
                raise ValueError(f'Expected exactly 1 Version field in {official_deb}, found {n_ver}')
            text, n_sz = re.subn(r'(?m)^Installed-Size:\s*\d+$', f'Installed-Size: {installed_size_kb}', text)
            if n_sz != 1:
                raise ValueError(f'Expected exactly 1 Installed-Size field in {official_deb}, found {n_sz}')
            payload = text.encode('utf-8')
            seen_control = True
        elif info.name == './md5sums':
            payload = md5sums_bytes
            seen_md5sums = True
        new_ctrl_entries.append((info, payload))
    if not seen_control or not seen_md5sums:
        raise ValueError(f'Missing required control archive files in {official_deb} (control={seen_control}, md5sums={seen_md5sums})')

    deb_bytes = build_ar([
        ('debian-binary', b'2.0\n'),
        ('control.tar.xz', write_tar_xz(new_ctrl_entries)),
        ('data.tar.xz', write_tar_xz(new_data_entries)),
    ])
    out_dir.mkdir(parents=True, exist_ok=True)
    out_path = out_dir / f'dev.px86.encore-lite_{version}_{arch}.deb'
    out_path.write_bytes(deb_bytes)
    verify_deb(out_path, replacements, version)
    return out_path


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument('--official-dir', type=Path, required=True, help='Directory containing official 0.6.5 .deb files')
    ap.add_argument('--ios16-dylib', type=Path, required=True, help='Freshly built iOS 16 EncoreApps16.dylib')
    ap.add_argument('--ios15-dylib', type=Path, default=None, help='Optional freshly built iOS 15 EncoreApps16.dylib')
    ap.add_argument('--forced-txt', type=Path, required=True, help='Updated shims/mobile/forced.txt')
    ap.add_argument('--version', default='0.6.5+pr161.183', help='Debian package version')
    ap.add_argument('--base-version', default='0.6.5', help='Official base Debian package version')
    ap.add_argument('--out-dir', type=Path, required=True, help='Output directory for repackaged .deb files')
    args = ap.parse_args()

    ios16_bytes = args.ios16_dylib.read_bytes()
    forced_bytes = args.forced_txt.read_bytes()
    ios15_bytes = args.ios15_dylib.read_bytes() if args.ios15_dylib else None

    for arch, paths in ARCH_PATHS.items():
        official = args.official_dir / f'dev.px86.encore-lite_{args.base_version}_{arch}.deb'
        if not official.is_file():
            raise FileNotFoundError(f'Missing official base package: {official}')
        replacements = {
            paths['ios16_dylib']: ios16_bytes,
            paths['ios16_forced']: forced_bytes,
        }
        if ios15_bytes is not None:
            replacements[paths['ios15_dylib']] = ios15_bytes
            replacements[paths['ios15_forced']] = forced_bytes
        out = repackage_one(official, arch, args.version, replacements, args.out_dir)
        sha = hashlib.sha256(out.read_bytes()).hexdigest()
        print(f'{out.name}  size={out.stat().st_size}  sha256={sha}')


if __name__ == '__main__':
    main()
