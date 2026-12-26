"""
CPU compatibility between a VM and a target node.

A live migration fails ("Host doesn't support requested features") when the
CPU type of the VM needs instructions the target node does not have, e.g. a
x86-64-v3 VM sent to a Xeon E5 v2 (no AVX2). Such nodes are never targets.
"""

import re
from typing import Any

from proxlb.utils.proxlb_data import ProxLbData

# CPU types (prefix) -> instructions required on the node.
_AVX2 = re.compile(
    r"^(x86-64-v[34]|Haswell|Broadwell|Skylake|Cascadelake|Cooperlake|Icelake|SapphireRapids|GraniteRapids|EPYC)", re.I)
_AVX512 = re.compile(
    r"^(x86-64-v4|Skylake-Server|Cascadelake|Cooperlake|Icelake|SapphireRapids|GraniteRapids|EPYC-(Genoa|Turin))", re.I)
_AVX = re.compile(r"^(SandyBridge|IvyBridge|Opteron_G[45])", re.I)
_AES = re.compile(r"^(x86-64-v2-AES|Westmere)", re.I)

# Instructions a guest in 'host' mode may use: the target must offer all the
# ones of the source. The other flags depend on the kernel or the firmware and
# would refuse migrations between identical CPUs.
_HOST_FLAGS = frozenset({
    "aes", "pclmulqdq", "sse4_1", "sse4_2", "avx", "avx2", "fma", "f16c", "bmi1", "bmi2", "movbe", "abm", "adx",
    "rdseed", "sha_ni", "vaes", "vpclmulqdq", "gfni", "sse4a", "clwb", "clflushopt", "rdpid", "fsrm", "avx_vnni",
    "avx512f", "avx512dq", "avx512cd", "avx512bw", "avx512vl", "avx512ifma", "avx512vbmi", "avx512_vbmi2",
    "avx512_vnni", "avx512_bitalg", "avx512_vpopcntdq", "avx512_bf16", "avx512_vp2intersect",
})


class CpuCompat:

    @staticmethod
    def parse_type(guest_config: dict[str, Any]) -> str:
        """CPU type of a VM config: 'host,flags=+aes' or 'cputype=host,...' -> 'host'."""
        first = str(guest_config.get("cpu") or "").split(",")[0].strip()
        if first.startswith("cputype="):
            return first[len("cputype="):]
        return "" if "=" in first else first

    @staticmethod
    def missing_flags(guest: ProxLbData.Guest, source: ProxLbData.Node, target: ProxLbData.Node) -> set[str]:
        """
        Instructions the guest needs and the target node lacks. Empty when the
        guest can run there, or when the flags of the node are not known.
        """
        if not guest.cpu_type or not target.cpu_flags:
            return set()
        required: set[str] = set()
        if guest.cpu_type in ("host", "max"):
            required = set(source.cpu_flags & _HOST_FLAGS)
        else:
            for pattern, flag in ((_AVX2, "avx2"), (_AVX512, "avx512f"), (_AVX, "avx"), (_AES, "aes")):
                if pattern.match(guest.cpu_type):
                    required.add(flag)
        return required - target.cpu_flags
