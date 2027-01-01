import re, sys
from pathlib import Path

p = Path("src/freedreno/vulkan/tu_knl_kgsl.cc")
src = p.read_text()

HELPER = """
#include <atomic>
#include <sys/ioctl.h>
#ifndef KGSL_CONTEXT_PWR_CONSTRAINT
#define KGSL_CONTEXT_PWR_CONSTRAINT 0x00010000
#endif
#ifndef KGSL_CMDBATCH_PWR_CONSTRAINT
#define KGSL_CMDBATCH_PWR_CONSTRAINT 0x00000400
#endif
#ifndef KGSL_PROP_PWR_CONSTRAINT
#define KGSL_PROP_PWR_CONSTRAINT 0x00000012
#endif
#ifndef IOCTL_KGSL_SETPROPERTY
#define IOCTL_KGSL_SETPROPERTY _IOW(KGSL_IOC_TYPE, 0x32, struct kgsl_device_getproperty)
#endif

struct tu_kgsl_pwrlevel { unsigned int level; };
struct tu_kgsl_constraint {
   unsigned int type;
   unsigned int context_id;
   void *data;
   size_t size;
};

static void tu_kgsl_set_pwr_max(int fd, uint32_t ctx_id) {
   struct tu_kgsl_pwrlevel pwr = { 1 /* KGSL_CONSTRAINT_PWR_MAX */ };
   struct tu_kgsl_constraint c = { 1 /* PWRLEVEL */, ctx_id, &pwr, sizeof(pwr) };
   struct kgsl_device_getproperty prop = {
      .type = KGSL_PROP_PWR_CONSTRAINT,
      .value = &c,
      .sizebytes = sizeof(c),
   };
   ioctl(fd, IOCTL_KGSL_SETPROPERTY, &prop);
}
static std::atomic<uint32_t> tu_kgsl_submit_cnt{0};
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
      src = src[:pos] + f"{m_id.group(1)}tu_kgsl_set_pwr_max({fd_ctx}, {req_ctx}.drawctxt_id);\n" + src[pos:]
      id_hits += 1
   ls = src.rfind("\n", 0, m_ctx.start()) + 1
   ind = re.match(r'[ \t]*', src[ls:]).group(0)
   src = src[:ls] + f"{ind}{req_ctx}.flags |= KGSL_CONTEXT_PWR_CONSTRAINT;\n" + src[ls:]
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
      f"{ind}{req_cmd}.flags |= KGSL_CMDBATCH_PWR_CONSTRAINT;\n"
      f"{ind}if ((tu_kgsl_submit_cnt.fetch_add(1, std::memory_order_relaxed) % 1000) == 0)\n"
      f"{ind}   tu_kgsl_set_pwr_max({fd_cmd}, {req_cmd}.context_id);\n"
   )
   src = src[:ls] + patch + src[ls:]

p.write_text(src)
print(f"[PWR_MAX] tu_knl_kgsl.cc patched cleanly ({len(ctxs)} ctx, {len(cmds)} submit site(s))")
