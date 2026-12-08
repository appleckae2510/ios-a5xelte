"""Exercise preservation and corruption gates using a synthetic A3 envelope."""
import importlib.util
from pathlib import Path
import struct
import sys
import tempfile
import unittest
import zlib

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT/'tools'))
import adt
import mkpayload

spec = importlib.util.spec_from_file_location('repack', ROOT/'tools/a3-j3-repack.py')
repack = importlib.util.module_from_spec(spec)
spec.loader.exec_module(repack)

BASE = 0xfffffff000000000


def node(name, props=(), children=()):
    n = adt.Node()
    n.props = [('name', 0, name.encode()+b'\0')] + list(props)
    n.children = list(children)
    return n


def kernel(vm=0x4000, marker=True):
    b = bytearray(512)
    struct.pack_into('<8I', b, 0, 0xfeedfacf, 0x100000c, 0, 2, 2, 360, 0, 0)
    struct.pack_into('<II16s4Q4I', b, 32, 0x19, 72, b'__TEXT', BASE+0x4000,
                     vm, 0, len(b), 7, 5, 0, 0)
    struct.pack_into('<4I', b, 104, 5, 288, 6, 68)
    struct.pack_into('<Q', b, 104+16+32*8, BASE+0x4000+400)
    if marker:
        b[400:400+len(repack.MARKER)] = repack.MARKER
    return bytes(b)


def flat_payload(k):
    rd, tc = b'diagnostic HFS root\0'*11, b'original trust cache\0'*7
    rd_pa, tc_pa = repack.RAM_BASE+0x8000, repack.RAM_BASE+0xc000
    mmap = node('memory-map', [('RAMDisk', 0, struct.pack('<2Q', rd_pa, 0x4000)),
                               ('TrustCache', 0, struct.pack('<2Q', tc_pa, len(tc)))])
    root = node('device-tree', [('compatible', 0, b'samsung,a3y17lte\0AppleARM\0'),
                                ('a3-cryptex-trustcache', 0, b'opaque ADT trustcache')], [
        node('chosen', [('dram-base', 0, struct.pack('<Q', repack.RAM_BASE)),
                        ('dram-size', 0, struct.pack('<Q', repack.RAM_SIZE)),
                        ('boot-manifest-hash', 0, bytes(range(48)))], [mmap]),
        node('product', [('model', 0, b'original product metadata\0')])])
    b = bytearray(mkpayload.SEG_TABLE+3*32)
    for i, (va, data) in enumerate(((BASE+0x4000, k), (BASE+0x8000, rd), (BASE+0xc000, tc))):
        at = len(b)
        b += data
        b += bytes(-len(b) % 16)
        struct.pack_into('<4Q', b, mkpayload.SEG_TABLE+32*i, va, 0x4000, at, len(data))
    tree_blob = adt.serialize(root)
    off = len(b)
    b += tree_blob
    b += bytes(-len(b) % 16)
    struct.pack_into('<8sII7Q', b, 0, b'SWEETXNU', 1, 3, BASE, BASE+0x4190,
                     off, len(tree_blob), BASE+0x10000, repack.RAM_BASE, repack.RAM_SIZE)
    command = b'debug=0xc cpus=1 rd=emmcroot0 emmcwrite=1 launchd_unsecure_cache=1'
    b[mkpayload.CMDLINE:mkpayload.CMDLINE+len(command)] = command
    return bytes(b)


def image(blob):
    loader = bytearray(repack.LOADER_SIZE)
    struct.pack_into('<Q', loader, 8, 0x80000)
    loader[56:60] = b'ARMd'
    loader[128:147] = b'A3 2017 XNU LOADER\0'
    loader[160:168] = b'A3XNPAY2'
    combined = bytes(loader)+b'A3XNPAY2'+struct.pack('<II', len(blob), zlib.crc32(blob))+blob
    linux_ramdisk = b'preserved Samsung Android ramdisk'
    # Minimal structurally valid Samsung DTBH with an A3 FDT signature.
    fdt = (b'\xd0\x0d\xfe\xed'+bytes(36)+b'Samsung A3Y17 LTE EUR').ljust(2048, b'\0')
    dtbh = struct.pack('<4sII8I', b'DTBH', 2, 1, 7870, 0, 0, 3, 255, 2048, len(fdt), 0)
    dtbh = dtbh.ljust(2048, b'\0')+fdt
    header = bytearray(2048)
    header[:8] = b'ANDROID!'
    struct.pack_into('<9I', header, 8, len(combined), 0x10008000, len(linux_ramdisk), 0x11000000,
                     0, 0x10f00000, 0x10000100, 2048, len(dtbh))
    header[576:596] = repack.boot.boot_digest(combined, linux_ramdisk, dtbh, True)
    pad = lambda b: b+bytes(-len(b) % 2048)
    return (bytes(header)+pad(combined)+pad(linux_ramdisk)+pad(dtbh)+b'SEANDROIDENFORCE').ljust(2**20, b'\0')


class J3Repack(unittest.TestCase):
    def setUp(self):
        self.old = flat_payload(kernel())
        self.template = image(self.old)

    def test_growth_relocates_auxiliary_data_and_preserves_every_other_component(self):
        result, report = repack.repack(self.template, kernel(vm=0x10000))
        old = repack.image_payload(self.template)
        new = repack.image_payload(result)
        self.assertEqual(old[2:4], new[2:4])  # Android ramdisk + DTBH
        self.assertEqual(old[1][:16]+old[1][24:], new[1][:16]+new[1][24:])
        self.assertEqual(new[5]['command'], old[5]['command'])
        self.assertEqual(report['cmdline'].count('emmcwrite=1'), 1)
        for original, replacement in zip(old[5]['segs'][1:], new[5]['segs'][1:]):
            self.assertEqual(old[4][original[2]:original[2]+original[3]],
                             new[4][replacement[2]:replacement[2]+replacement[3]])
            self.assertGreater(replacement[0], original[0])
        om = repack.child(repack.child(old[5]['root'], 'chosen'), 'memory-map')
        nm = repack.child(repack.child(new[5]['root'], 'chosen'), 'memory-map')
        self.assertNotEqual(om.prop('RAMDisk'), nm.prop('RAMDisk'))
        om.props = []; nm.props = []
        self.assertEqual(adt.serialize(old[5]['root']), adt.serialize(new[5]['root']))
        self.assertFalse(report['phone_boot_tested'])
        self.assertLess(struct.unpack_from('<Q', new[1], 16)[0], 32*1024*1024)

    def test_preserves_padded_samsung_slot_and_loader_allocation(self):
        _, combined, _, _ = repack.boot.unpack_boot(self.template)
        combined = bytearray(combined) + bytes(2688)
        struct.pack_into('<Q', combined, 16, repack.align(len(combined) + 0x10000))
        template = repack.boot.repack_boot(self.template, bytes(combined))
        result, report = repack.repack(template, kernel())
        self.assertEqual(len(result), len(template))
        self.assertTrue(report['samsung_kernel_slot_preserved'])
        self.assertTrue(report['loader_byte_identical'])
        old, new = repack.image_payload(template), repack.image_payload(result)
        self.assertEqual(old[1:4], new[1:4])
        self.assertEqual(struct.unpack_from('<I', old[0], 8),
                         struct.unpack_from('<I', new[0], 8))
        self.assertGreater(report['payload_zero_padding_bytes'], 0)
        damaged = bytearray(combined); damaged[-1] = 1
        invalid = repack.boot.repack_boot(self.template, bytes(damaged))
        with self.assertRaisesRegex(ValueError, 'padding'):
            repack.image_payload(invalid)
        struct.pack_into('<I', damaged, repack.LOADER_SIZE + 8, len(damaged))
        invalid = repack.boot.repack_boot(self.template, bytes(damaged))
        with self.assertRaisesRegex(ValueError, 'length/CRC'):
            repack.image_payload(invalid)

    def test_kernel_shrink_keeps_original_auxiliary_addresses(self):
        result, report = repack.repack(self.template, kernel())
        old, new = repack.image_payload(self.template), repack.image_payload(result)
        self.assertEqual(adt.serialize(old[5]['root']), adt.serialize(new[5]['root']))
        self.assertEqual(old[5]['end'], new[5]['end'])
        self.assertFalse(report['payload']['auxiliary_relocated'])

    def test_rejects_bad_crc_length_and_android_digest(self):
        damaged = bytearray(self.old); damaged[-1] ^= 1
        source = bytearray(self.template)
        source[2048+repack.LOADER_SIZE+16:2048+repack.LOADER_SIZE+16+len(damaged)] = damaged
        with self.assertRaisesRegex(ValueError, 'BOOT SHA1'):
            repack.repack(bytes(source), kernel())
        # Refresh the outer digest to prove the inner CRC is checked separately.
        _, combined, ramdisk, dtbh = repack.boot.unpack_boot(bytes(source))
        source[576:596] = repack.boot.boot_digest(combined, ramdisk, dtbh, True)
        with self.assertRaisesRegex(ValueError, 'length/CRC'):
            repack.repack(bytes(source), kernel())

    def test_rejects_wrong_kernel_arch_target_and_unbacked_entry(self):
        for offset, value, message in ((8, 2, 'ARM64'), (104+16+32*8, BASE+0x4400, 'file-backed')):
            replacement = bytearray(kernel())
            struct.pack_into('<I' if offset == 8 else '<Q', replacement, offset, value)
            with self.assertRaisesRegex(ValueError, message):
                repack.repack(self.template, bytes(replacement))
        with self.assertRaisesRegex(ValueError, 'machine marker'):
            repack.repack(self.template, kernel(marker=False))

    def test_rejects_overlap_unknown_aux_and_out_of_ram(self):
        altered = bytearray(self.old)
        struct.pack_into('<Q', altered, mkpayload.SEG_TABLE+32, BASE+0x4000)
        with self.assertRaisesRegex(ValueError, 'Overlapping'):
            repack.repack(image(bytes(altered)), kernel())
        altered = self.old.replace(b'RAMDisk\0', b'Unknown\0', 1)
        with self.assertRaisesRegex(ValueError, 'Unsupported memory-map'):
            repack.repack(image(altered), kernel())
        with self.assertRaisesRegex(ValueError, 'placement|range'):
            repack.repack(self.template, kernel(vm=repack.RAM_SIZE))

    def test_rejects_small_partition_and_unbounded_adt(self):
        with self.assertRaisesRegex(ValueError, 'partition ceiling'):
            repack.repack(self.template, kernel(), len(self.template)-1)
        with self.assertRaisesRegex(ValueError, 'count exceeds limit'):
            repack.tree(struct.pack('<II', 0xffffffff, 0))
        # A CRC-correct wrapper can still contain an invalid segment table.
        changed = bytearray(self.old)
        struct.pack_into('<Q', changed, mkpayload.SEG_TABLE+16, len(changed)+8)
        with self.assertRaisesRegex(ValueError, 'segment range'):
            repack.repack(image(bytes(changed)), kernel())

    def test_explicit_development_cache_normalizes_only_cache_arguments(self):
        command = (b'debug=0xc cpus=1 emmcwrite=0 launchd_unsecure_cache=0 '
                   b'rd=emmcroot0 launchd_unsecure_cache=/bogus/path '
                   b'launchd_unsecure_cache keepsyms=1')
        old = bytearray(self.old)
        old[mkpayload.CMDLINE:mkpayload.SEG_TABLE] = command.ljust(mkpayload.BOOT_LINE_LENGTH, b'\0')
        template = image(bytes(old))
        default, default_report = repack.repack(template, kernel())
        self.assertEqual(repack.image_payload(default)[5]['command'].split(b'\0', 1)[0], command)
        self.assertFalse(default_report['development_launchd_cache'])
        self.assertFalse(default_report['launchd_job_cache_signature_check_skipped'])
        result, report = repack.repack(template, kernel(), development_launchd_cache=True)
        actual = repack.image_payload(result)[5]['command'].split(b'\0', 1)[0].split()
        original_other = [token for token in command.split()
                          if token.split(b'=', 1)[0] != b'launchd_unsecure_cache']
        self.assertEqual(actual, original_other+[b'launchd_unsecure_cache=1'])
        self.assertEqual(actual.count(b'emmcwrite=0'), 1)
        self.assertNotIn(b'emmcwrite=1', actual)
        self.assertEqual(report['cmdline'].encode().split(), actual)
        self.assertTrue(report['development_launchd_cache'])
        self.assertTrue(report['launchd_job_cache_signature_check_skipped'])
        self.assertTrue(report['launchd_job_cache_amfi_validation_skipped'])

    def test_development_cache_rejects_argument_overflow(self):
        old = bytearray(self.old)
        old[mkpayload.CMDLINE:mkpayload.SEG_TABLE] = b'X'*607+b'\0'
        with self.assertRaisesRegex(ValueError, 'exceed 607 bytes'):
            repack.repack(image(bytes(old)), kernel(), development_launchd_cache=True)

    def test_real_v042_macho_when_downloaded(self):
        path = ROOT/'xnu/out-v042/kernel.a3-j3-rebase.NOT-FLASHABLE'
        if not path.exists():
            self.skipTest('optional actual CI artifact unavailable')
        actual = path.read_bytes()
        repack.macho(actual)
        # Test packing the real CI kernel with a synthetic envelope; this does
        # not test the actual loader, board ADT, or phone.
        result, report = repack.repack(self.template, actual, 32*1024*1024)
        self.assertGreater(len(result), 12*1024*1024)
        self.assertEqual(repack.image_payload(result)[5]['entry'], mkpayload.parse_macho(actual)['entry'])


if __name__ == '__main__':
    unittest.main()
