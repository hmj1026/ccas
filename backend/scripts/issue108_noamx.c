/*
 * Issue #108 diagnostic: LD_PRELOAD shim that denies AMX to onnxruntime.
 *
 * ORT's MLAS asks the Linux kernel for AMX tile state through
 * syscall(SYS_arch_prctl, ARCH_REQ_XCOMP_PERM, XFEATURE_XTILEDATA) via the
 * glibc syscall@plt import. Refusing that request makes MLAS fall back to its
 * non-AMX int8 kernels, which isolates AMX as the cause of the bad decodes.
 *
 * Build: cc -shared -fPIC -O2 -o issue108_noamx.so issue108_noamx.c -ldl
 */
#define _GNU_SOURCE
#include <dlfcn.h>
#include <errno.h>

#define SYS_ARCH_PRCTL_X86_64 158
#define ARCH_REQ_XCOMP_PERM 0x1023

long syscall(long n, long a, long b, long c, long d, long e, long f) {
  static long (*real)(long, ...);
  if (n == SYS_ARCH_PRCTL_X86_64 && a == ARCH_REQ_XCOMP_PERM) {
    errno = EINVAL;
    return -1;
  }
  if (!real) real = (long (*)(long, ...))dlsym(RTLD_NEXT, "syscall");
  return real(n, a, b, c, d, e, f);
}
