#!/usr/bin/env python3
"""Replace a J3-rebase A3 kernel in a previous A3 Android boot image.

Preserves the previous loader, Android ramdisk, Samsung DTBH, boot arguments,
and ADT properties. RAMDisk/TrustCache bytes and existing addresses are retained
when the new kernel fits; otherwise they move past it with updated ADT ranges.
Unknown auxiliary mappings are
refused. Requires an existing A3/J3-rebase image, not a stock Linux image.

This never flashes a phone and does not establish hardware bootability. It
retains the input's storage-write/security settings, including emmcwrite,
unless --development-launchd-cache explicitly enables launchd's development
job-cache path. That option skips job-cache signature/AMFI validation and
does not supply an AMFI service or change storage writes.
Default size ceiling is the template file length. A larger ceiling requires
--boot-partition-size from the actual BOOT partition backup/diagnostic.
"""
import argparse
import hashlib
import importlib.util
import json
from pathlib import Path
import struct
import tempfile
import zlib

import adt
import mkpayload

_spec = importlib.util.spec_from_file_location('a3_old_pack', Path(__file__).with_name('a3y17lte-pack-boot.py'))
boot = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(boot)

LOADER_SIZE = 0x4000
RAM_BASE, RAM_SIZE = 0x92000000, 0x1c000000
MARKER = b'A3_J3_REBASE_V1'


def require(condition, message):
    if not condition:
        raise ValueError(message)


def align(value, page=4096):
    return (value + page - 1) & ~(page - 1)


def overlaps(a, size, b, length):
    return size and length and a < b + length and b < a + size


def tree(blob):
    """Bound the permissive shared ADT parser before using its result."""
    require(8 <= len(blob) <= 2 * 1024 * 1024, 'Invalid ADT size')
    budget = [65536]

    def scan(at, depth):
        require(depth < 64 and at + 8 <= len(blob), 'Truncated/deep ADT')
        props, children = struct.unpack_from('<II', blob, at)
        at += 8
        budget[0] -= props + children + 1
        require(budget[0] >= 0, 'ADT node/property count exceeds limit')
        names = set()
        for _ in range(props):
            require(at + 36 <= len(blob), 'Truncated ADT property')
            name = blob[at:at+32].split(b'\0')[0]
            require(name and name not in names, 'Duplicate/empty ADT property')
            names.add(name)
            length = struct.unpack_from('<I', blob, at+32)[0] & 0x7fffffff
            at += 36 + align(length, 4)
            require(at <= len(blob), 'ADT property extends beyond tree')
        for _ in range(children):
            at = scan(at, depth + 1)
        return at

    require(scan(0, 0) == len(blob), 'Trailing ADT bytes')
    root, end = adt.parse(blob)
    require(end == len(blob), 'Invalid ADT extent')
    return root


def child(node, name):
    matches = [c for c in node.children if c.name == name]
    require(len(matches) == 1, 'Missing/duplicate ADT node ' + name)
    return matches[0]


def macho(blob, full_file=True):
    require(len(blob) >= 32, 'Truncated Mach-O header')
    magic, cpu, subtype, kind, count, size, _, _ = struct.unpack_from('<8I', blob)
    require((magic, cpu, subtype, kind) == (0xfeedfacf, 0x100000c, 0, 2),
            'Expected executable plain ARM64 Mach-O, not ARM64e or another target')
    require(0 < count <= 1024 and 32 + size <= len(blob), 'Invalid Mach-O commands')
    at, entries = 32, 0
    for _ in range(count):
        require(at + 8 <= 32 + size, 'Truncated Mach-O command')
        cmd, length = struct.unpack_from('<II', blob, at)
        require(length >= 8 and length % 8 == 0 and at + length <= 32 + size,
                'Invalid Mach-O command extent')
        if cmd == mkpayload.LC_SEGMENT_64:
            require(length >= 72, 'Short Mach-O segment command')
            va, vm, off, fs = struct.unpack_from('<4Q', blob, at+24)
            require((not vm or fs <= vm) and vm <= RAM_SIZE and va + vm < 1 << 64,
                    'Invalid Mach-O segment range')
            if full_file:
                require(off <= len(blob) and fs <= len(blob)-off, 'Truncated Mach-O segment')
        if cmd == mkpayload.LC_UNIXTHREAD:
            require(length >= 288, 'Short ARM64 thread command')
            require(struct.unpack_from('<II', blob, at+8) == (6, 68), 'Invalid ARM64 thread state')
            entries += 1
        if cmd == mkpayload.LC_DYLD_CHAINED_FIXUPS:
            require(length == 16, 'Invalid fixup command')
            off, length2 = struct.unpack_from('<II', blob, at+8)
            if full_file:
                require(length2 >= 28 and off <= len(blob) and length2 <= len(blob)-off,
                        'Truncated chained fixups')
        at += length
    require(at == 32+size and entries == 1, 'Missing/duplicate Mach-O entry')
    result = mkpayload.parse_macho(blob)
    segs = [s for s in result['segs'] if s['vmsize']]
    require(segs and segs[0]['name'] == '__TEXT' and segs[0]['fileoff'] == 0,
            'Expected kernel __TEXT at file offset zero')
    return result


def payload(blob):
    require(len(blob) >= mkpayload.SEG_TABLE, 'Truncated payload')
    magic, version, count = struct.unpack_from('<8sII', blob)
    require(magic == b'SWEETXNU' and version == 1 and 0 < count <= 32, 'Invalid payload header')
    base, entry, off, length, end, phys, memory = struct.unpack_from('<7Q', blob, 0x10)
    table_end = mkpayload.SEG_TABLE + count*32
    require(table_end <= off <= len(blob) and off % 8 == 0 and 0 < length <= len(blob)-off,
            'Invalid payload ADT extent')
    require((phys, memory) == (RAM_BASE, RAM_SIZE), 'Payload is outside the A3 448 MiB RAM window')
    require(base <= entry < end and entry % 4 == 0 and end % 4096 == 0 and
            end-base < memory and align(end-base+length)+4096 <= memory,
            'Invalid kernel/ADT/boot-args placement')
    command = blob[mkpayload.CMDLINE:mkpayload.SEG_TABLE]
    require(command[-1] == 0, 'Unterminated boot arguments')
    command.split(b'\0', 1)[0].decode('ascii')
    segs = []
    for i in range(count):
        va, vm, fo, fs = struct.unpack_from('<4Q', blob, mkpayload.SEG_TABLE+32*i)
        require(base <= va <= end and vm and (va | vm) % 4096 == 0 and
                vm <= end-va and fs <= vm and table_end <= fo <= off and
                fo % 8 == 0 and fs <= off-fo, 'Invalid payload segment range')
        for prev in segs:
            require(not overlaps(va, vm, prev[0], prev[1]) and
                    not overlaps(fo, fs, prev[2], prev[3]), 'Overlapping payload segments')
        segs.append((va, vm, fo, fs))
    require(any(va <= entry < va+fs for va, vm, fo, fs in segs), 'Entry is not file-backed')
    root = tree(blob[off:off+length])
    require(b'samsung,a3y17lte' in (root.prop('compatible') or b'').split(b'\0'), 'Not an A3 ADT')
    chosen = child(root, 'chosen')
    require(chosen.prop('dram-base') == struct.pack('<Q', phys) and
            chosen.prop('dram-size') == struct.pack('<Q', memory), 'ADT/payload RAM mismatch')
    return dict(base=base, entry=entry, end=end, command=command, root=root, segs=segs)


def image_payload(image):
    header, combined, android_ramdisk, dtbh = boot.unpack_boot(image)
    require(any(boot.boot_digest(combined, android_ramdisk, dtbh, v) == header[576:596]
                for v in (False, True)), 'Android BOOT SHA1 mismatch')
    require(len(combined) >= LOADER_SIZE+16 and combined[56:60] == b'ARMd' and
            struct.unpack_from('<Q', combined, 8)[0] == 0x80000 and
            b'A3 2017 XNU LOADER' in combined[:LOADER_SIZE] and
            b'A3XNPAY2' in combined[:LOADER_SIZE], 'Missing checked A3 loader')
    require(combined[LOADER_SIZE:LOADER_SIZE+8] == b'A3XNPAY2', 'Expected checked A3 payload wrapper')
    size, crc = struct.unpack_from('<II', combined, LOADER_SIZE+8)
    available = len(combined) - LOADER_SIZE - 16
    require(0 < size <= available and len(combined) < 32*1024*1024,
            'Payload length/CRC mismatch')
    blob = combined[LOADER_SIZE+16:LOADER_SIZE+16+size]
    # Previous A3 images retain a fixed Samsung kernel slot. Only the
    # wrapper-declared payload is CRC-covered; the remaining bytes must be zero.
    require(not any(combined[LOADER_SIZE+16+size:]) and zlib.crc32(blob) == crc,
            'Payload length/CRC mismatch (or nonzero Samsung slot padding)')
    parsed = payload(blob)
    require(MARKER in blob, 'Template does not contain an A3/J3-rebase kernel')
    return header, combined[:LOADER_SIZE], android_ramdisk, dtbh, blob, parsed


def repack(template, kernel, partition_size=None, *, development_launchd_cache=False):
    """Return (new Android image, report). Inputs are never modified."""
    limit = len(template) if partition_size is None else partition_size
    require(len(template) <= limit <= 64 * 1024 * 1024, 'Invalid BOOT partition ceiling')
    header, loader, android_ramdisk, dtbh, old, parsed = image_payload(template)
    template_kernel_slot = struct.unpack_from('<I', header, 8)[0]
    command = parsed['command']
    if development_launchd_cache:
        tokens = command.split(b'\0', 1)[0].decode('ascii').split()
        tokens = [token for token in tokens if token.split('=', 1)[0] != 'launchd_unsecure_cache']
        tokens.append('launchd_unsecure_cache=1')
        normalized = ' '.join(tokens).encode('ascii')
        require(len(normalized) < mkpayload.BOOT_LINE_LENGTH,
                'Development launchd cache boot arguments exceed 607 bytes')
        command = normalized.ljust(mkpayload.BOOT_LINE_LENGTH, b'\0')
    require(MARKER in kernel, 'Replacement lacks A3_J3_REBASE_V1 machine marker')
    macho(kernel)
    # Match the original embedded Mach-O to its flat kernel segments. Only the
    # two known appended handoffs may follow them; do not guess at other data.
    va, vm, fo, fs = parsed['segs'][0]
    original_macho = macho(old[fo:fo+fs], full_file=False)
    original_segs = [s for s in original_macho['segs'] if s['vmsize']]
    require(len(original_segs) <= len(parsed['segs']), 'Missing template kernel segments')
    for original, (va, vm, fo, fs) in zip(original_segs, parsed['segs']):
        require((original['vmaddr'], original['vmsize'], original['filesize']) == (va, vm, fs),
                'Template Mach-O/payload segment mismatch')
    mmap = child(child(parsed['root'], 'chosen'), 'memory-map')
    aux = []
    remaining = parsed['segs'][len(original_segs):]
    for name, flags, value in mmap.props:
        if name in ('name', 'AAPL,phandle'):
            continue
        require(name in ('RAMDisk', 'TrustCache') and len(value) == 16,
                'Unsupported memory-map property ' + name)
        address, size = struct.unpack('<2Q', value)
        matches = [s for s in remaining if RAM_BASE+s[0]-parsed['base'] == address and
                   size == (s[1] if name == 'RAMDisk' else s[3])]
        require(len(matches) == 1, 'Unbacked/ambiguous auxiliary handoff ' + name)
        seg = matches[0]
        aux.append((name, flags, size, old[seg[2]:seg[2]+seg[3]], seg[1], seg[0]))
        remaining.remove(seg)
    require(not remaining, 'Unidentified template payload segments')
    mmap.props = [p for p in mmap.props if p[0] not in ('RAMDisk', 'TrustCache')]
    # Shared mkpayload code resolves the replacement's chained rebases.
    with tempfile.TemporaryDirectory() as temporary:
        directory = Path(temporary)
        (directory/'kernel').write_bytes(kernel)
        (directory/'tree').write_bytes(adt.serialize(parsed['root']))
        initial, info = mkpayload.build(directory/'kernel', directory/'tree',
                                       command.split(b'\0', 1)[0].decode('ascii'))
    current = payload(initial)
    pieces = [(va, vm, initial[fo:fo+fs]) for va, vm, fo, fs in current['segs']]
    end = current['end']
    preserved = {}
    auxiliary_relocated = False
    for name, flags, size, data, vm, original_va in aux:
        # Real A3 templates reserve a gap before md0/trustcache. Keep their
        # existing physical handoff addresses whenever the new kernel fits.
        end = align(max(end, original_va), mkpayload.PAGE)
        auxiliary_relocated |= end != original_va
        address = RAM_BASE+end-current['base']
        pieces.append((end, vm, data))
        mmap.props.append((name, flags, struct.pack('<2Q', address, size)))
        preserved[name] = hashlib.sha256(data).hexdigest()
        end += vm
    require(len(pieces) <= 32, 'Too many payload segments')
    out = bytearray(mkpayload.SEG_TABLE+32*len(pieces))
    for i, (va, vm, data) in enumerate(pieces):
        offset = len(out)
        out += data
        out += bytes(-len(out) % 16)
        struct.pack_into('<4Q', out, mkpayload.SEG_TABLE+32*i, va, vm, offset, len(data))
    tree_blob = adt.serialize(parsed['root'])
    tree_offset = len(out)
    out += tree_blob
    out += bytes(-len(out) % 16)
    struct.pack_into('<8sII7Q', out, 0, b'SWEETXNU', 1, len(pieces), current['base'],
                     current['entry'], tree_offset, len(tree_blob), end, RAM_BASE, RAM_SIZE)
    out[mkpayload.CMDLINE:mkpayload.SEG_TABLE] = command
    payload(bytes(out))  # Apply the same range checks to the generated bytes.
    combined = bytearray(loader) + b'A3XNPAY2' + struct.pack('<II', len(out), zlib.crc32(out)) + out
    # Keep the existing Samsung kernel field/ramdisk offset when the new
    # payload fits. Its historical length need not be a multiple of 4 KiB.
    # Retain the loader allocation verbatim when it already covers that slot.
    if len(combined) <= template_kernel_slot:
        combined += bytes(template_kernel_slot - len(combined))
    image_allocation = max(struct.unpack_from('<Q', loader, 16)[0],
                           align(len(combined)+0x10000))
    struct.pack_into('<Q', combined, 16, image_allocation)
    require(len(combined) < 32*1024*1024 and struct.unpack_from('<Q', combined, 16)[0] <= 32*1024*1024,
            'Samsung kernel staging/allocation exceeds 32 MiB')
    result = boot.repack_boot(template + bytes(limit-len(template)), bytes(combined))
    image_payload(result)
    report = dict(template_sha256=hashlib.sha256(template).hexdigest(),
                  kernel_sha256=hashlib.sha256(kernel).hexdigest(), sha256=hashlib.sha256(result).hexdigest(),
                  size=len(result), boot_partition_ceiling=limit, phone_boot_tested=False,
                  cmdline=command.split(b'\0', 1)[0].decode('ascii'),
                  development_launchd_cache=development_launchd_cache,
                  launchd_job_cache_signature_check_skipped=(b'launchd_unsecure_cache=1' in command.split(b'\0', 1)[0].split()),
                  launchd_job_cache_amfi_validation_skipped=(b'launchd_unsecure_cache=1' in command.split(b'\0', 1)[0].split()),
                  preserved_auxiliary_sha256=preserved,
                  preserved_android_ramdisk_sha256=hashlib.sha256(android_ramdisk).hexdigest(),
                  preserved_dtbh_sha256=hashlib.sha256(dtbh).hexdigest(),
                  loader_preserved_except_image_size=True,
                  loader_byte_identical=bytes(combined[:LOADER_SIZE]) == loader,
                  template_android_kernel_bytes=template_kernel_slot,
                  android_kernel_bytes=len(combined),
                  samsung_kernel_slot_preserved=len(combined) == template_kernel_slot,
                  payload_zero_padding_bytes=len(combined)-LOADER_SIZE-16-len(out),
                  payload=dict(info, kernel_end=hex(end), size=len(out),
                               auxiliary_relocated=auxiliary_relocated))
    return result, report


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--template', type=Path, required=True)
    parser.add_argument('--kernel', type=Path, required=True)
    parser.add_argument('--output', type=Path, required=True)
    parser.add_argument('--boot-partition-size', type=lambda s: int(s, 0))
    parser.add_argument('--development-launchd-cache', action='store_true',
                        help='explicitly use launchd_unsecure_cache=1; skips job-cache signature/AMFI validation, retains storage-write settings')
    args = parser.parse_args()
    require(args.output.suffix.lower() == '.img', 'Output must end in .img (report uses .json)')
    require(args.output.resolve() not in (args.template.resolve(), args.kernel.resolve()), 'Output would overwrite an input')
    image, report = repack(args.template.read_bytes(), args.kernel.read_bytes(), args.boot_partition_size,
                           development_launchd_cache=args.development_launchd_cache)
    args.output.parent.mkdir(parents=True, exist_ok=True)
    args.output.write_bytes(image)
    args.output.with_suffix('.json').write_text(json.dumps(report, indent=2)+'\n')
    print(f'{args.output}: {len(image)} bytes; SHA256 {report["sha256"]}; hardware boot untested')


if __name__ == '__main__':
    main()
