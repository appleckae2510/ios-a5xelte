#!/usr/bin/env python3
"""Run the staged A3 diagnostic C on a host, with mocked user-memory access.

This checks the injected syscall paths rather than a Python reimplementation.
It does not emulate XNU's locking, userland, storage, or hardware. Supply the
XNU tree after the pinned donor series and tools/a3-j3-rebase.py were applied.
"""
import argparse
import os
import platform
from pathlib import Path
import re
import subprocess
import tempfile


def block_end(source, start):
    """Find a C block's end while ignoring braces in literals and comments."""
    depth, quote, comment = 0, None, None
    i = start
    while i < len(source):
        c, nxt = source[i], source[i:i + 2]
        if comment == "line":
            if c == "\n":
                comment = None
        elif comment == "block":
            if nxt == "*/":
                comment = None
                i += 1
        elif quote:
            if c == "\\":
                i += 1
            elif c == quote:
                quote = None
        elif nxt == "//":
            comment = "line"
            i += 1
        elif nxt == "/*":
            comment = "block"
            i += 1
        elif c in "\"'":
            quote = c
        elif c == "{":
            depth += 1
        elif c == "}":
            depth -= 1
            if depth == 0:
                return i + 1
        i += 1
    raise ValueError("Unclosed C block")


def function(source, name):
    match = re.search(r"(?m)^(?:static )?int\n" + re.escape(name) + r"\(", source)
    if not match:
        raise ValueError(f"Missing C function {name}")
    brace = source.index("\n{", match.start()) + 1
    return source[match.start():block_end(source, brace)]


def mount_tail(source):
    marker = source.index("char a3_mount_path[")
    start = source.rfind("\n\tif (", 0, marker) + 1
    if start == 0:
        raise ValueError("Cannot locate A3 mount diagnostic block")
    brace = source.index("{", start)
    return source[start:block_end(source, brace)]


SHIMS = r'''
#include <assert.h>
#include <stdbool.h>
#include <stdint.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <sys/types.h>
#include <errno.h>

#define strlcpy a3_test_strlcpy
#define user_addr_t a3_test_user_addr_t
#define user_size_t a3_test_user_size_t
#define user_ssize_t a3_test_user_ssize_t
#define guardid_t a3_test_guardid_t
#define proc_t a3_test_proc_t
#ifndef __unused
#define __unused __attribute__((unused))
#endif
#ifndef MIN
#define MIN(a, b) ((a) < (b) ? (a) : (b))
#endif
#define MAXCOMLEN 16
typedef uintptr_t user_addr_t;
typedef size_t user_size_t;
typedef ssize_t user_ssize_t;
typedef unsigned long guardid_t;
struct proc { char p_name[33]; char p_comm[17]; int pid; int p_ppid; };
typedef struct proc *proc_t;
struct write_nocancel_args { int fd; user_addr_t cbuf; size_t nbyte; };
struct abort_with_payload_args {
    unsigned reason_namespace;
    uint64_t reason_code;
    user_addr_t payload;
    unsigned payload_size;
    user_addr_t reason_string;
    uint64_t reason_flags;
};
struct __mac_mount_args { user_addr_t path; user_addr_t data; int flags; };
static int proc_getpid(struct proc *p) { return p->pid; }
static int copyin_calls, copyinstr_calls, write_calls, abort_calls;
static int prepare_calls, drop_calls, prepare_errno, iov_calls;
static size_t max_copy;
static int write_errno;
static ssize_t write_count;
static unsigned stages[32], nmarks;
static char messages[32][256];
static void reset(void) {
    copyin_calls = copyinstr_calls = write_calls = abort_calls = 0;
    prepare_calls = drop_calls = iov_calls = 0;
    max_copy = nmarks = 0;
    memset(messages, 0, sizeof(messages));
}
void sweet_early_mark(unsigned stage, const char *text) {
    assert(nmarks < 32);
    stages[nmarks] = stage;
    snprintf(messages[nmarks], sizeof(messages[nmarks]), "%s", text);
    ++nmarks;
}
static const char *message(unsigned stage) {
    for (unsigned i = 0; i < nmarks; ++i)
        if (stages[i] == stage) return messages[i];
    return NULL;
}
static int copyin(user_addr_t from, void *to, size_t size) {
    ++copyin_calls;
    if (size > max_copy) max_copy = size;
    if (from <= 1) return EFAULT;
    memcpy(to, (const void *)from, size);
    return 0;
}
static int copyinstr(user_addr_t from, void *to, size_t size, size_t *done) {
    ++copyinstr_calls;
    if (size > max_copy) max_copy = size;
    if (from <= 1) return EFAULT;
    const char *src = (const char *)from;
    char *dst = to;
    for (size_t i = 0; i < size; ++i) {
        dst[i] = src[i];
        if (!src[i]) {
            if (done) *done = i + 1;
            return 0;
        }
    }
    if (done) *done = size;
    return ENAMETOOLONG;
}
static size_t strlcpy(char *dst, const char *src, size_t size) {
    size_t len = strlen(src);
    if (size) {
        size_t n = len < size - 1 ? len : size - 1;
        memcpy(dst, src, n);
        dst[n] = 0;
    }
    return len;
}
struct test_iov { user_addr_t base; user_size_t size; };
struct uio { struct test_iov vec[32]; int count; int userspace; ssize_t resid; };
typedef struct uio *uio_t;
static int uio_iovcnt(uio_t uio) { return uio->count; }
static int uio_isuserspace(uio_t uio) { return uio->userspace; }
static __attribute__((unused)) user_ssize_t uio_resid(uio_t uio) { return uio->resid; }
static int uio_getiov(uio_t uio, int i, user_addr_t *base, user_size_t *size) {
    ++iov_calls;
    if (i < 0 || i >= uio->count || i >= 32) return -1;
    *base = uio->vec[i].base;
    *size = uio->vec[i].size;
    return 0;
}
struct fileglob { void *fg_cred; };
struct fileproc { struct fileglob *fp_glob; };
struct vfs_context { void *vc_ucred; };
#define FOF_OFFSET 1
static int preparefilewrite(struct proc *p, struct fileproc **fp, int fd,
    int flags, guardid_t *guard) {
    (void)p; (void)fd; (void)flags; (void)guard;
    static struct fileglob glob;
    static struct fileproc file = { &glob };
    ++prepare_calls;
    *fp = &file;
    return prepare_errno;
}
static struct vfs_context *vfs_context_current(void) {
    static struct vfs_context ctx;
    return &ctx;
}
static int fp_writev(struct vfs_context *ctx, struct fileproc *fp, uio_t uio,
    int flags, user_ssize_t *retval) {
    (void)ctx; (void)fp; (void)uio; (void)flags;
    ++write_calls;
    *retval = write_count;
    return write_errno;
}
static void fp_drop(struct proc *p, int fd, struct fileproc *fp, int locked) {
    (void)p; (void)fd; (void)fp; (void)locked;
    ++drop_calls;
}
static int abort_with_payload_internal(struct proc *p, unsigned ns,
    uint64_t code, user_addr_t payload, unsigned payload_size,
    user_addr_t reason, uint64_t flags, unsigned internal_flags) {
    (void)p; (void)ns; (void)code; (void)payload; (void)payload_size;
    (void)reason; (void)flags; (void)internal_flags;
    ++abort_calls;
    return 0;
}
static struct proc process(const char *name, int pid) {
    struct proc p = {0};
    strlcpy(p.p_name, name, sizeof(p.p_name));
    strlcpy(p.p_comm, name, sizeof(p.p_comm));
    p.pid = pid;
    p.p_ppid = 1;
    return p;
}
'''


CASES = r'''
static void test_abort(void) {
    struct proc cache = process("launchd_cache_loader", 23);
    struct abort_with_payload_args a = {
        .reason_string = (uintptr_t)"job cache invalid: precise test reason"
    };
    reset();
    assert(abort_with_payload(&cache, &a, NULL) == 0);
    assert(abort_calls == 1);
    assert(message(406) && strstr(message(406), "precise test reason"));
    struct proc launchd = process("launchd", 1);
    reset();
    assert(abort_with_payload(&launchd, &a, NULL) == 0);
    assert(abort_calls == 1 && message(406));
    char long_reason[512];
    memset(long_reason, 'R', sizeof(long_reason));
    long_reason[sizeof(long_reason) - 1] = 0;
    a.reason_string = (uintptr_t)long_reason;
    reset();
    assert(abort_with_payload(&cache, &a, NULL) == 0);
    assert(abort_calls == 1);
    assert(message(406) && message(406)[0] == 'R');
    assert(strlen(message(406)) > 20 && strlen(message(406)) <= 83);
    assert(max_copy <= 84);
    a.reason_string = 1;
    reset();
    assert(abort_with_payload(&cache, &a, NULL) == 0 && abort_calls == 1);
    assert(!message(406) || strstr(message(406), "unavailable") ||
        strstr(message(406), "errno") || strstr(message(406), "copy"));
    struct proc other = process("unrelated", 23);
    a.reason_string = (uintptr_t)"must stay private";
    reset();
    abort_with_payload(&other, &a, NULL);
    assert(abort_calls == 1 && !message(406) && copyinstr_calls == 0);
}

static void test_stderr(void) {
    struct proc cache = process("launchd_cache_loader", 23);
    const char first[] = "cache\n";
    const char second[] = "loader\tfailed\001";
    struct uio uio = {
        .vec = {{(uintptr_t)first, sizeof(first) - 1},
                {(uintptr_t)second, sizeof(second) - 1}},
        .count = 2, .userspace = 1,
        .resid = sizeof(first) + sizeof(second) - 2
    };
    struct uio before = uio;
    user_ssize_t result;
    write_errno = EPIPE;
    write_count = 0;
    reset();
    assert(writev_internal(&cache, 2, &uio, 0, NULL, &result) == EPIPE);
    assert(write_calls == 1 && prepare_calls == 1 && drop_calls == 1 && result == 0);
    assert(message(407) && strstr(message(407), "cache loader failed"));
    assert(memcmp(&uio, &before, sizeof(uio)) == 0);
    for (const char *c = message(407); *c; ++c) assert(*c >= 32 && *c <= 126);
    char long_text[1024];
    memset(long_text, 'X', sizeof(long_text));
    uio.vec[0].base = (uintptr_t)long_text;
    uio.vec[0].size = sizeof(long_text);
    uio.count = 1;
    uio.resid = sizeof(long_text);
    before = uio;
    write_errno = 0;
    write_count = sizeof(long_text);
    reset();
    assert(writev_internal(&cache, 2, &uio, 0, NULL, &result) == 0);
    assert(write_calls == 1 && result == sizeof(long_text));
    assert(message(407) && strlen(message(407)) <= 83 && max_copy <= 84);
    assert(memcmp(&uio, &before, sizeof(uio)) == 0);
    uio.vec[0].base = 1;
    reset();
    assert(writev_internal(&cache, 2, &uio, 0, NULL, &result) == 0 && write_calls == 1);
    assert(!message(407));
    uio.vec[0].base = (uintptr_t)first;
    uio.vec[0].size = sizeof(first) - 1;
    reset();
    writev_internal(&cache, 1, &uio, 0, NULL, &result);
    assert(!message(407) && copyin_calls == 0 && write_calls == 1);
    struct proc other = process("unrelated", 23);
    reset();
    writev_internal(&other, 2, &uio, 0, NULL, &result);
    assert(!message(407) && copyin_calls == 0 && write_calls == 1);
    uio.userspace = 0;
    reset();
    writev_internal(&cache, 2, &uio, 0, NULL, &result);
    assert(!message(407) && copyin_calls == 0 && write_calls == 1);
    uio.userspace = 1;
    prepare_errno = EBADF;
    reset();
    assert(writev_internal(&cache, 2, &uio, 0, NULL, &result) == EBADF);
    assert(result == 0 && prepare_calls == 1 && write_calls == 0 && drop_calls == 0);
    prepare_errno = 0;
    uio.count = 32;
    uio.resid = 32;
    for (int i = 0; i < 32; ++i) {
        uio.vec[i].base = (uintptr_t)"x";
        uio.vec[i].size = 1;
    }
    before = uio;
    reset();
    writev_internal(&cache, 2, &uio, 0, NULL, &result);
    assert(iov_calls == 16 && message(407) && strlen(message(407)) == 16);
    assert(memcmp(&uio, &before, sizeof(uio)) == 0);
}

static void test_mount(void) {
    struct __mac_mount_args a = {
        .path = (uintptr_t)"/System/Library/Caches",
        .data = (uintptr_t)"/private/preboot/cache",
        .flags = 0x1234
    };
    const char *names[] = {"mount", "launchd", "launchd_cache_loader"};
    for (unsigned i = 0; i < sizeof(names) / sizeof(*names); ++i) {
        struct proc p = process(names[i], 23 + i);
        reset();
        assert(test_mount_tail(&p, &a, "bindfs", ESRCH, 1) == ESRCH);
        assert(message(402) && strstr(message(402), "errno=3"));
        assert(message(403) && strstr(message(403), "/private/preboot/cache"));
        assert(message(408) && strstr(message(408), names[i]));
        char pid[16];
        snprintf(pid, sizeof(pid), "%d", p.pid);
        assert(strstr(message(408), pid) && strstr(message(408), "phase=mount_common"));
    }
    struct proc p = process("mount", 48);
    a.data = 1;
    reset();
    assert(test_mount_tail(&p, &a, "bindfs", EACCES, 0) == EACCES);
    assert(message(402) && strstr(message(402), "errno=13"));
    assert(message(403) && strstr(message(403), "errno="));
    assert(max_copy <= 84);
    char long_path[512], long_source[512];
    memset(long_path, 'P', sizeof(long_path));
    memset(long_source, 'S', sizeof(long_source));
    long_path[0] = long_source[0] = '/';
    long_path[sizeof(long_path) - 1] = long_source[sizeof(long_source) - 1] = 0;
    a.path = (uintptr_t)long_path;
    a.data = (uintptr_t)long_source;
    reset();
    assert(test_mount_tail(&p, &a, "bindfs", EROFS, 1) == EROFS);
    assert(message(402) && strstr(message(402), "/PPPPPPPPPPPPPPPP"));
    assert(message(403) && strstr(message(403), "/SSSSSSSSSSSSSSSS"));
    assert(strlen(message(402)) <= 83 && strlen(message(403)) <= 83);
    assert(max_copy <= 84);
}

int main(void) {
    test_abort();
    test_stderr();
    test_mount();
    puts("PASS: native diagnostic C recognizes full boot-process names, retains bounded abort/stderr, and preserves syscall results");
    return 0;
}
'''


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("xnu_root", type=Path)
    parser.add_argument("--cc", default="cc")
    args = parser.parse_args()
    # The builder puts the direct Xcode compiler first in PATH. Select the
    # host SDK explicitly; this test needs host headers and the ASan runtime,
    # independently of any SDKROOT used by the kernel build.
    host_env = os.environ.copy()
    host_flags = []
    if platform.system() == "Darwin":
        host_env.pop("SDKROOT", None)
        host_env.pop("IPHONEOS_DEPLOYMENT_TARGET", None)
        host_sdk = subprocess.check_output(
            ["xcrun", "--sdk", "macosx", "--show-sdk-path"],
            env=host_env, text=True).strip()
        host_env["SDKROOT"] = host_sdk
        host_flags = ["-isysroot", host_sdk]
    exits = (args.xnu_root / "bsd/kern/kern_exit.c").read_text()
    generic = (args.xnu_root / "bsd/kern/sys_generic.c").read_text()
    vfs = (args.xnu_root / "bsd/vfs/vfs_syscalls.c").read_text()
    wrapper = '''
static int test_mount_tail(struct proc *p, struct __mac_mount_args *uap,
    const char *fstypename, int error, int need_nameidone) {
    int flags = uap->flags;
    const char *a3_mount_phase = need_nameidone ? "mount_common" : "target";
''' + mount_tail(vfs) + "\nreturn error;\n}\n"
    program = "\n".join((SHIMS, function(exits, "abort_with_payload"),
                          function(generic, "writev_internal"), wrapper, CASES))
    with tempfile.TemporaryDirectory(prefix="a3-diag-test-") as temp:
        source, binary = Path(temp) / "test.c", Path(temp) / "test"
        source.write_text(program)
        version = subprocess.run([args.cc, "--version"], check=True,
                                 capture_output=True, text=True, env=host_env).stdout.lower()
        # snprintf deliberately retains the visible prefix in an 84-byte row.
        # GCC warns about that bounded truncation; Clang has no such option.
        truncation_flag = [] if "clang" in version else ["-Wno-format-truncation"]
        subprocess.run([args.cc, "-std=c11", "-Wall", "-Wextra", "-Werror",
                        *host_flags, *truncation_flag, "-fsanitize=address,undefined",
                        "-fno-omit-frame-pointer",
                        str(source), "-o", str(binary)], check=True, env=host_env)
        subprocess.run([str(binary)], check=True, env=host_env)


if __name__ == "__main__":
    main()
