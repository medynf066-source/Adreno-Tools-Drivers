import re, sys
from pathlib import Path

p = Path("src/freedreno/vulkan/tu_knl_kgsl.cc")
src = p.read_text()

HELPER = """
#include <atomic>
#include <stdlib.h>
#include <stdint.h>
#include <time.h>
#include <sys/ioctl.h>
#ifndef KGSL_CONTEXT_PWR_CONSTRAINT
#define KGSL_CONTEXT_PWR_CONSTRAINT 0x00000800
#endif
#ifndef KGSL_CMDBATCH_PWR_CONSTRAINT
#define KGSL_CMDBATCH_PWR_CONSTRAINT 0x00000800
#endif
#ifndef KGSL_PROP_PWR_CONSTRAINT
#define KGSL_PROP_PWR_CONSTRAINT 0x00000012
#endif
#ifndef IOCTL_KGSL_SETPROPERTY
#define IOCTL_KGSL_SETPROPERTY _IOW(KGSL_IOC_TYPE, 0x32, struct kgsl_device_getproperty)
#endif

static inline bool tu_kgsl_pwr_max_enabled(void) {
   static std::atomic<int> cached{-1};
   int c = cached.load(std::memory_order_relaxed);
   if (c == -1) {
      const char *v = getenv("TU_PWR_MAX");
      const char *no = getenv("TU_NO_PWR_MAX");
      c = ((v && v[0] == '0') || (no && no[0] == '1')) ? 0 : 1;
      cached.store(c, std::memory_order_relaxed);
   }
   return c == 1;
}

struct tu_kgsl_pwrlevel { unsigned int level; };
struct tu_kgsl_constraint {
   unsigned int type;
   unsigned int context_id;
   void *data;
   size_t size;
};

static void tu_kgsl_set_pwr_max(int fd, uint32_t ctx_id) {
   struct tu_kgsl_pwrlevel pwr = { 1 /* KGSL_CONSTRAINT_PWR_MAX */ };
   struct tu_kgsl_constraint c = { 1 /* KGSL_CONSTRAINT_PWRLEVEL */, ctx_id, &pwr, sizeof(pwr) };
   struct kgsl_device_getproperty prop = {
      .type = KGSL_PROP_PWR_CONSTRAINT,
      .value = &c,
      .sizebytes = sizeof(c),
   };
   ioctl(fd, IOCTL_KGSL_SETPROPERTY, &prop);
}

static std::atomic<int64_t> tu_kgsl_last_pwr_ns{0};

static inline void tu_kgsl_refresh_pwr_max(int fd, uint32_t ctx_id) {
   struct timespec ts;
   clock_gettime(CLOCK_MONOTONIC, &ts);
   int64_t now_ns = (int64_t)ts.tv_sec * 1000000000LL + (int64_t)ts.tv_nsec;
   int64_t prev_ns = tu_kgsl_last_pwr_ns.load(std::memory_order_relaxed);
   if (now_ns - prev_ns >= 40000000LL) {
      if (tu_kgsl_last_pwr_ns.compare_exchange_strong(prev_ns, now_ns, std::memory_order_relaxed))
         tu_kgsl_set_pwr_max(fd, ctx_id);
   }
}
"""

m_first = re.search(r'(?:safe_)?ioctl\s*\(\s*([^,]+?)\s*,\s*IOCTL_KGSL_DRAWCTXT_CREATE\s*,\s*&(\w+)\s*\)', src, re.S)
if not m_first:
   sys.exit("[PWR_MAX] FATAL: missed IOCTL_KGSL_DRAWCTXT_CREATE")

depth = 0
inc_end = 0
for m in re.finditer(r'^[^\n]*\n', src[:m_first.start()], re.M):
   line = m.group(0).lstrip()
   if re.match(r'#\s*if', line):
      depth += 1
   elif re.match(r'#\s*endif', line):
      depth = max(0, depth - 1)
   elif depth == 0 and re.match(r'#\s*include\b', line):
      inc_end = m.end()
if not inc_end:
   sys.exit("[PWR_MAX] FATAL: missed top-level #include")
src = src[:inc_end] + HELPER + "\n" + src[inc_end:]

ctxs = list(re.finditer(r'(?:safe_)?ioctl\s*\(\s*([^,]+?)\s*,\s*IOCTL_KGSL_DRAWCTXT_CREATE\s*,\s*&(\w+)\s*\)', src, re.S))
id_hits = 0
for m_ctx in reversed(ctxs):
   fd_ctx, req_ctx = m_ctx.group(1).strip(), m_ctx.group(2)
   window = src[m_ctx.end():m_ctx.end() + 800]
   m_id = re.search(rf'^([ \t]*)([^\n]*=\s*{req_ctx}\.drawctxt_id\s*;)', window, re.M)
   if m_id:
      pos = m_ctx.end() + m_id.start()
      src = src[:pos] + f"{m_id.group(1)}if (tu_kgsl_pwr_max_enabled()) tu_kgsl_set_pwr_max({fd_ctx}, {req_ctx}.drawctxt_id);\n" + src[pos:]
      id_hits += 1
   ls = src.rfind("\n", 0, m_ctx.start()) + 1
   ind = re.match(r'[ \t]*', src[ls:]).group(0)
   src = src[:ls] + f"{ind}if (tu_kgsl_pwr_max_enabled()) {req_ctx}.flags |= KGSL_CONTEXT_PWR_CONSTRAINT;\n" + src[ls:]
if not id_hits:
   sys.exit("[PWR_MAX] FATAL: missed drawctxt_id assignment")

cmds = list(re.finditer(r'(?:safe_)?ioctl\s*\(\s*([^,]+?)\s*,\s*IOCTL_KGSL_GPU_COMMAND\s*,\s*&(\w+)\s*\)', src, re.S))
if not cmds:
   sys.exit("[PWR_MAX] FATAL: missed IOCTL_KGSL_GPU_COMMAND")
for m in reversed(cmds):
   fd_cmd, req_cmd = m.group(1).strip(), m.group(2)
   ls = src.rfind("\n", 0, m.start()) + 1
   ind = re.match(r'[ \t]*', src[ls:]).group(0)
   patch = (
      f"{ind}if (tu_kgsl_pwr_max_enabled() && !({req_cmd}.flags & 0x00000400)) {{\n"
      f"{ind}   {req_cmd}.flags |= KGSL_CMDBATCH_PWR_CONSTRAINT;\n"
      f"{ind}   tu_kgsl_refresh_pwr_max({fd_cmd}, {req_cmd}.context_id);\n"
      f"{ind}}}\n"
   )
   src = src[:ls] + patch + src[ls:]

p.write_text(src)
print(f"[PWR_MAX] tu_knl_kgsl.cc patched cleanly ({len(ctxs)} ctx, {len(cmds)} submit site(s))")
