/*
 * Issue #108 workaround: LD_PRELOAD shim that denies AMX to onnxruntime.
 *
 * On Intel AMX hosts, ORT's AMX int8 kernels decode the quantized ddddocr
 * model wrongly (CI: 0% accepted with AMX, 97.8% with this shim). MLAS asks
 * the Linux kernel for AMX tile state through
 * syscall(SYS_arch_prctl, ARCH_REQ_XCOMP_PERM, XFEATURE_XTILEDATA) via the
 * glibc syscall@plt import. Refusing that request makes MLAS fall back to its
 * non-AMX int8 kernels. The CI CAPTCHA gate preloads it on AMX hosts.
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
