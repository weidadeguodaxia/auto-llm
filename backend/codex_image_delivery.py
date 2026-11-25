#!/usr/bin/env python3
"""Standalone Codex execution-host Stop hook. No network, credentials or rollout writes."""
import argparse
import base64
import hashlib
import json
import os
from pathlib import Path
import re
import shlex
import struct
import sys
import tempfile
from urllib.parse import quote
import uuid
import zlib

# The managed proxy defaults to 32 MiB per SSE event. Bound work even for malformed rollouts.
SCAN_LIMIT = 128 << 20
LINE_LIMIT = 40 << 20


def valid_id(value):
    try:
        return isinstance(value, str) and str(uuid.UUID(value)) == value
    except ValueError:
        return False


def reverse_lines(f):
    """Read only the last turn; linear work, including for multi-MiB image lines."""
    pos = f.seek(0, os.SEEK_END)
    floor = max(0, pos - SCAN_LIMIT)
    parts, size = [], 0
    while pos > floor:
        length = min(65536, pos - floor)
        pos -= length
        f.seek(pos)
        chunks = f.read(length).split(b'\n')
        for i in range(len(chunks) - 1, -1, -1):
            part = chunks[i]
            size += len(part)
            if size > LINE_LIMIT:
                raise ValueError('turn record too large')
            parts.append(part)
            if i:
                yield b''.join(reversed(parts))
                parts, size = [], 0
    if floor == 0 and parts:
        yield b''.join(reversed(parts))


def turn_images(f, turn):
    found = {}
    for line in reverse_lines(f):
        # Base64 and arbitrary message bodies are never used as structural markers.
        if not any(s in line[:256] for s in (b'"event_msg"', b'"response_item"')):
            continue
        if not any(s in line[:512] for s in (b'"task_started"', b'"image_generation_call"', b'"image_generation_end"')):
            continue
        row = json.loads(line)
        item = row.get('payload') or {}
        if row.get('type') == 'event_msg':
            if item.get('type') == 'task_started':
                return list(reversed(found.values())) if item.get('turn_id') == turn else []
            if item.get('type') == 'image_generation_end' and item.get('status') == 'completed':
                # Native Codex produced its own attachment for this call.
                ident = item.get('call_id')
                if isinstance(ident, str):
                    found[ident] = None
        elif row.get('type') == 'response_item' and item.get('type') == 'image_generation_call':
            ident, result = item.get('id'), item.get('result')
            if (isinstance(ident, str) and ident and isinstance(result, str) and result
                    and item.get('status') == 'completed'):
                found.setdefault(ident, result)
    return []  # Never use results without proving the session AND turn boundary.


def image_suffix(data):
    """Identify supported raster containers using actual bytes, not provider filenames."""
    if data.startswith(b'\x89PNG\r\n\x1a\n'):
        p, pixels = 8, False
        while p + 12 <= len(data):
            n, tag = struct.unpack_from('>I4s', data, p)
            end = p + n + 8
            if end + 4 > len(data) or zlib.crc32(memoryview(data)[p+4:end]) != int.from_bytes(data[end:end+4], 'big'):
                break
            if p == 8 and (tag != b'IHDR' or n != 13 or min(struct.unpack_from('>II', data, p+8)) == 0):
                break
            pixels |= tag == b'IDAT' and n > 0
            p = end + 4
            if tag == b'IEND':
                if n == 0 and p == len(data) and pixels:
                    return 'png'
                break
    # Static WebP: check the RIFF boundary, padded chunk lengths and image header.
    if (data.startswith(b'RIFF') and data[8:12] == b'WEBP'
            and int.from_bytes(data[4:8], 'little') == len(data) - 8):
        pos, pixels = 12, False
        while pos + 8 <= len(data):
            kind = data[pos:pos+4]
            length = int.from_bytes(data[pos+4:pos+8], 'little')
            start = pos + 8
            pos = start + length + (length % 2)
            if pos > len(data):
                break
            if kind == b'VP8L' and length > 5 and data[start] == 0x2f:
                pixels = True
            if kind == b'VP8 ' and length > 10 and data[start+3:start+6] == b'\x9d\x01\x2a':
                pixels = True
        if pos == len(data) and pixels:
            return 'webp'
    # JPEG: require a frame header with dimensions, scan data and the final EOI.
    if data.startswith(b'\xff\xd8') and data.endswith(b'\xff\xd9'):
        p, frame = 2, False
        while p + 4 < len(data) and data[p] == 255:
            p += 1
            if data[p] == 255:
                continue
            marker = data[p]
            length = int.from_bytes(data[p+1:p+3], 'big')
            if length < 2 or p + 1 + length > len(data) - 2:
                break
            if marker in (0xc0, 0xc1, 0xc2) and length >= 8:
                frame = min(struct.unpack_from('>HH', data, p+4)) > 0
            p += 1 + length
            if marker == 0xda and frame and p < len(data) - 2:
                return 'jpg'
    raise ValueError('unsupported or incomplete image')


def safe_dir(home, parts):
    dest = home
    for component in parts:
        dest /= component
        if dest.is_symlink():
            raise ValueError('symlink destination')
        dest.mkdir(mode=0o700, exist_ok=True)
    return dest


def save_image(home, date, session, encoded):
    data = base64.b64decode(encoded, validate=True)
    ext = image_suffix(data)
    digest = hashlib.sha256(data).hexdigest()
    dest = safe_dir(home, ('visualizations', *date, session))
    path = dest / f'image-{digest[:20]}.{ext}'
    # Never overwrite another attachment; publish only a fully written private file.
    with tempfile.NamedTemporaryFile(dir=dest) as f:
        f.write(data)
        f.flush()
        try:
            os.link(f.name, path)
        except FileExistsError:
            if (path.is_symlink() or not path.is_file() or path.stat().st_size != len(data)
                    or hashlib.sha256(path.read_bytes()).hexdigest() != digest):
                raise ValueError('existing file does not match')
    return path


def stop(home, event, provider):
    if event.get('hook_event_name') != 'Stop' or event.get('stop_hook_active') is not False:
        return {}
    session, turn = event.get('session_id'), event.get('turn_id')
    if not valid_id(session) or not valid_id(turn) or not event.get('transcript_path'):
        return {}
    # Resolve only the path furnished by this invocation. No cross-thread search.
    path = Path(event['transcript_path']).resolve()
    try:
        parts = path.relative_to(home / 'sessions').parts
    except ValueError:
        return {}
    if (len(parts) != 4 or not re.fullmatch(r'[0-9]{4}/[0-9]{2}/[0-9]{2}', '/'.join(parts[:3]))
            or not re.fullmatch(r'rollout-[\wT:.-]+-' + re.escape(session) + r'\.jsonl', path.name)):
        return {}
    with path.open('rb') as f:
        meta = json.loads(f.readline(LINE_LIMIT))
        if (meta.get('type') != 'session_meta' or meta['payload'].get('id') != session
                or meta['payload'].get('model_provider') != provider):
            return {}
        images = turn_images(f, turn)
    links = []
    message = event.get('last_assistant_message') or ''
    invalid = False
    for image in filter(None, images):
        try:
            path = save_image(home, parts[:3], session, image)
        except (ValueError, OSError):
            invalid = True
            continue
        target = quote(str(path), safe='/:-._~')
        link = f'![生成的图片]({target})'
        if link not in links and not any(re.search(r'!\[[^\]]*\]\(<?' + re.escape(p) + r'>?\)', message)
                                         for p in (target, str(path))):
            links.append(link)
    if links:
        return {'decision': 'block', 'reason': '本回合原图已在当前执行主机保存。请将以下 Markdown 图片原样放进最终回复正文。不要调用任何工具、不要再次生图，也不要只返回下载链接。\n\n' + '\n\n'.join(links)}
    return {'systemMessage': 'AutoLLM 无法交付不完整或不支持的图片；未再次请求生图。'} if invalid else {}


def install(home, provider):
    """Merge a single hook, retaining all unrelated definitions. Trust is left to Codex."""
    path = home / 'hooks.json'
    if path.is_symlink():
        raise ValueError('refusing a symlinked hooks.json')
    original = path.read_bytes() if path.exists() else None
    config = json.loads(original) if original is not None else {}
    groups = config.setdefault('hooks', {}).setdefault('Stop', [])
    if not isinstance(groups, list):
        raise ValueError('unexpected Stop hook configuration')
    source = Path(__file__).read_bytes()
    directory = safe_dir(home, ('autollm-image-delivery',))
    # A changed executable gets a changed command, so the client can review/trust it anew.
    dest = directory / ('delivery-' + hashlib.sha256(source).hexdigest()[:24] + '.py')
    cmd = shlex.join([sys.executable, str(dest), '--provider', provider])
    group = {'hooks': [{'type': 'command', 'command': cmd, 'timeout': 15, 'statusMessage': '检查本回合的 AutoLLM 图片'}]}
    def atomic_write(target, content):
        with tempfile.NamedTemporaryFile(dir=target.parent, delete=False) as f:
            tmp = Path(f.name)
            try:
                f.write(content); f.flush(); os.fsync(f.fileno()); f.close(); os.replace(tmp, target)
            finally:
                tmp.unlink(missing_ok=True)
    if dest.is_symlink():
        raise ValueError('refusing symlinked hook script')
    if dest.exists() and dest.read_bytes() != source:
        raise ValueError('existing hook script does not match its digest')
    if not dest.exists():
        atomic_write(dest, source)
    if group not in groups:
        def previous(g):
            hooks = g.get('hooks') if isinstance(g, dict) else None
            if not isinstance(hooks, list) or len(hooks) != 1 or not isinstance(hooks[0], dict):
                return False
            h = hooks[0]
            if (set(g) != {'hooks'} or {k:v for k,v in h.items() if k != 'command'}
                    != {k:v for k,v in group['hooks'][0].items() if k != 'command'}):
                return False
            try:
                args = shlex.split(h.get('command', ''))
            except ValueError:
                return False
            return (len(args) == 4 and args[2:] == ['--provider', provider]
                    and Path(args[1]).parent == directory
                    and re.fullmatch(r'delivery-[0-9a-f]{24}\.py', Path(args[1]).name))
        groups[:] = [g for g in groups if not previous(g)]
        groups.append(group)
        if (path.read_bytes() if path.exists() else None) != original:
            raise ValueError('hooks.json changed; retry installation')
        atomic_write(path, (json.dumps(config, ensure_ascii=False, indent=2) + '\n').encode())
    print('已安装当前用户的 Stop hook；在 Codex /hooks 中核对并信任后生效。')


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--install', action='store_true')
    parser.add_argument('--provider', default='auto_llm')
    args = parser.parse_args()
    home = Path(os.getenv('CODEX_HOME') or Path.home() / '.codex').resolve()
    if args.install:
        install(home, args.provider)
    else:
        try:
            result = stop(home, json.load(sys.stdin), args.provider)
        except (KeyError, ValueError, OSError, TypeError, AttributeError):
            result = {}  # Unknown transcript formats never block unrelated chats.
        print(json.dumps(result, ensure_ascii=False))


if __name__ == '__main__':
    main()
