# A3 J3-rebase v0.43 — early userspace investigation

Device: Samsung Galaxy A3 2017 SM-A320FL, Exynos7870. Base source:
`31cc5033e43861d722af35eb93f73cd49c340400` on
`experiment/a3-j3-first-rebase-20261125`. User confirmed last tested image
was v0.42. No phone is attached to this workspace. The shared chat has no
accessible latest boot photographs or previous IMG bytes. A successful
kernel compile does not prove a successful device boot.

## Findings and changes

* Use an exact `launchd_cache_loader` name match and include PID1's abort
  output. The original 16-byte prefix comparison did match this process;
  the earlier claim that this comparison prevented all output was disproved
  by a native C negative control. Exact matching simply narrows the scope.
* `copyinstr` returning ENAMETOOLONG discarded long abort messages. Retain a
  bounded, explicitly terminated prefix, and preserve the original abort path.
* Move stderr observation to `writev_internal`, the common write/writev path.
  Inspect at most 83 bytes from at most 16 vectors, without advancing the UIO.
  Ignore kernel-space UIOs. User-memory failures do not replace syscall errors.
* Mount observations include all early PIDs and any later mount failure, with
  process name, PID, PPID and target-vs-mount_common phase. Preserve long
  source/target prefixes instead of treating truncation as an invalid pointer.
  Critical-exit output distinguishes signaled exits from normal exit status.
* Add a version marker in the kernel's platform startup message. CI requires
  that marker in the actual linked kernel and runs host C diagnostics first.
* Add `tools/a3-j3-repack.py`: reproducibly replace the kernel in a previous
  A3/J3-rebase IMG while checking Android SHA1, wrapper CRC/length, all payload
  ranges, the 448 MiB RAM window and 32 MiB Samsung staging/allocation limit.
  Retain the A3 loader, Samsung DTBH, Android ramdisk, product ADT and auxiliary
  bytes; relocate RAMDisk/TrustCache mappings when kernel size changes.

These kernel changes repair diagnosis, not an established launchd runtime
cause. In particular `errno=3` in the old chat is insufficient evidence for
an IPC/launchd-checkin defect. Native bindfs does not directly return ESRCH.
No syscall failure is converted to success, and no panic is suppressed.

## Known development cache path

`A3Y17LTE_PROGRESS.md` records an older real-device
`launchd_cache_loader[23]` abort: namespace 7/code 1, "Unable to find AMFI".
It also records "Using unsecure cache" / "Cache sent to launchd successfully"
after using `launchd_unsecure_cache=1`. This is a plausible repeated blocker,
not proof of the unseen v0.42 failure. Inspect the actual image arguments
and the new abort reason before assigning the current cause.

The repacker's explicit `--development-launchd-cache` option normalizes that
argument to `launchd_unsecure_cache=1`. **This skips launchd job-cache
signature and AMFI validation.** It does not implement AppleMobileFileIntegrity
or provide production security. It leaves inherited eMMC-write settings
unchanged. With no option, all input command-line bytes are preserved.

## Reproduction

Build the kernel through the A3 branch's `a3-j3-rebase.yml` workflow. On Linux,
with the donor-patched XNU tree and A3 overlay already staged:

```sh
python3 tools/a3-j3-diagnostics-test.py research/xnu-v043
python3 -m unittest discover -s tests -p test_a3_j3_repack.py -v
```

Once an actual previously used A3/J3-rebase IMG is available:

```sh
python3 tools/a3-j3-repack.py \
  --template /path/A3-v0.42.img \
  --kernel /path/kernel.a3-j3-rebase.NOT-FLASHABLE \
  --development-launchd-cache \
  --output /path/A3-v0.43-DEV.img
```

The default size ceiling is the template file length. If the new kernel is
larger, use `--boot-partition-size` only with the measured BOOT partition
size from the device backup, not a guessed value. The JSON report records
input/output hashes, inherited boot arguments, preserved components and
security-mode changes. The tool never flashes a phone.

Before a device trial, retain the previous BOOT image and existing external
USERDATA backup. Flash only the generated BOOT image, not recovery or any
bootloader. Any inherited writable USERDATA profile can modify the iOS root;
restoring BOOT does not roll back those filesystem writes.

Local validation covers native diagnostic C with ASan/UBSan and synthetic
image envelopes (including a real v0.42 Mach-O). It does not execute Apple
userland, model eMMC hardware, or establish a boot to SpringBoard. A real
previous IMG and the next complete boot log/photo remain required.

## Final build evidence (2026-12-08)

Native source: `530b1a2e63cd64aa7422b30676865f3d98e6792c`.
[CI 48009421657](https://github.com/appleckae2510/ios-a5xelte/actions/runs/48009421657)
passed host diagnostic C tests on macOS, the full XNU compile/link and the
v0.43 binary marker check (job 147283450023, 8m13s).

Kernel: 17,058,408 bytes, SHA256
`c80baf4597786aa9b1bb9f08eb23075338402fccfaf6e2e49164d70e2263f98c`.
Artifact 16144757546 ZIP SHA256
`c209066fda3eece9bb4ad1297fb04f8b275b94f8cfd1df05893511998db40aeb`.
Both downloaded ZIP and inner checksum were verified. The actual new kernel
also passed repacking into a **synthetic test envelope**; that envelope is
not a device image and was not delivered. The eight packer tests pass.

Initial run 48009100870 failed before XNU compilation because the host test
used direct Xcode cc without an explicit macOS SDK. The harness now selects
the host SDK with xcrun/-isysroot. The exact-name matching change narrows the
previous working prefix match; it is not evidence of a fixed launchd crash.

**Still pending:** the user's actual v0.42 IMG, a complete current boot
photo/log, generation/verification of a real v0.43 IMG, and a physical boot
test. No claim that all boot errors or launchd itself have been repaired.

## Real-template delivery (2026-12-08, supersedes missing-template status)

The user supplied the v0.42 IMG, SHA256
`c125c1c695b870cc173036596c746f1b15101f29dc427b7beec0591aad53505a`.
Its actual boot arguments **lack** `launchd_unsecure_cache=1`; it already opts
into USERDATA writes. The real v0.43 DEV IMG explicitly adds the documented
launchd development-cache path. This is a plausible repeated AMFI-service
blocker, not confirmation of the unseen crash reason.

The real Samsung kernel field includes a zero-only tail outside the wrapper
CRC. The packer now checks that tail, preserves the existing 24,905,984-byte
slot, retains the original loader allocation and auxiliary RAM addresses when
the replacement fits. The entire loader and Apple device tree are therefore
byte-identical in this output. All ten loaded kernel segments match the
linked v0.43 kernel; Android ramdisk/DTBH, RAMDisk/TrustCache bytes and all
other boot arguments are preserved. Ten packer regression tests pass.

Final image: `Galaxy-A3-A320FL-BOOT-v0.43-DEV.img`, 26,712,080 bytes, SHA256
`0305a909384eb0367943780bf7c070459393ceefb6a9478ea424eab1838d49a3`.
No physical boot has been performed. The next step is a BOOT-only trial and
the complete new boot error/photo, not reinstalling USERDATA.
