#!/usr/bin/env python3
"""Checks that the kernel's copy of the UAPI headers matches uapi/.

tiann's tree has kernel/include/uapi as a symlink to uapi/. This branch keeps
a real copy there (the non-GKI kernel spells constants as #define), so a sync
that changes uapi/ does not reach the kernel by itself. The manager and ksud
are built against uapi/ and talk to the kernel through it, so this checks:

  - every constant in uapi/*.h has the same value in kernel/include/uapi/,
    KERNEL_SU_UAPI_VERSION included;
  - every struct in uapi/*.h has the same fields in kernel/include/uapi/;
  - every KSU_IOCTL_* command has a handler row in kernel/supercall/dispatch.c.

Run it from the repository root: python3 -I .github/scripts/check-uapi.py
It prints what differs and exits 1, or exits 0 when everything matches.
"""
import re
import sys
from pathlib import Path

ROOT = Path.cwd()
TIANN = ROOT / "uapi"
KERNEL = ROOT / "kernel" / "include" / "uapi"
DISPATCH = ROOT / "kernel" / "supercall" / "dispatch.c"


def strip_comments(text):
    text = re.sub(r"/\*.*?\*/", " ", text, flags=re.S)
    return re.sub(r"//[^\n]*", " ", text)


def norm(expr):
    expr = re.sub(r"\s+", "", expr)
    # 1U, 0x10UL and 1 are the same value here
    return re.sub(r"\b(0x[0-9a-fA-F]+|\d+)[uUlL]+\b", r"\1", expr)


def constants(text):
    out = {}
    for m in re.finditer(r"^\s*static\s+const\s+[\w ]+?\s+(\w+)\s*=\s*(.+?);", text, re.M):
        out[m.group(1)] = norm(m.group(2))
    for m in re.finditer(r"^\s*#\s*define\s+(\w+)[ \t]+(.+?)\s*$", text, re.M):
        if m.group(1).startswith("__") or m.group(1).endswith("_H"):
            continue
        out[m.group(1)] = norm(m.group(2))
    for body in re.findall(r"\benum\b[^{;]*\{(.*?)\}", text, re.S):
        value = -1
        for item in body.split(","):
            item = item.strip()
            if not item:
                continue
            name, _, expr = item.partition("=")
            name = name.strip()
            if expr.strip():
                expr = norm(expr)
                try:
                    value = int(expr, 0)
                    expr = str(value)
                except ValueError:
                    value = None
                out[name] = expr
            else:
                value = None if value is None else value + 1
                out[name] = str(value) if value is not None else "?"
    return out


def structs(text):
    out = {}
    for m in re.finditer(r"\bstruct\s+(\w+)\s*\{(.*?)\}\s*(?:__attribute__\s*\(\(.*?\)\)\s*)?;", text, re.S):
        fields = [re.sub(r"\s+", " ", f).strip() for f in m.group(2).split(";")]
        out[m.group(1)] = [f.replace("__aligned_u64", "__u64") for f in fields if f]
    return out


def main():
    problems = []
    if not KERNEL.is_dir() or KERNEL.is_symlink():
        print(f"{KERNEL.relative_to(ROOT)} is not a directory of its own; nothing to compare.")
        return 0
    tiann_ioctls = []
    for src in sorted(TIANN.glob("*.h")):
        dst = KERNEL / src.name
        t_text = strip_comments(src.read_text(encoding="utf-8", errors="replace"))
        t_consts, t_structs = constants(t_text), structs(t_text)
        if not t_consts and not t_structs:
            continue
        if not dst.is_file():
            problems.append(f"uapi/{src.name} has no copy in kernel/include/uapi/")
            continue
        k_text = strip_comments(dst.read_text(encoding="utf-8", errors="replace"))
        k_consts, k_structs = constants(k_text), structs(k_text)
        for name, value in t_consts.items():
            if name.startswith("KSU_IOCTL_"):
                tiann_ioctls.append(name)
            if name not in k_consts:
                problems.append(f"{name} is in uapi/{src.name} but not in kernel/include/uapi/{src.name}")
            elif k_consts[name] != value:
                problems.append(f"{name} is {value} in uapi/{src.name} but {k_consts[name]} in kernel/include/uapi/{src.name}")
        for name, fields in t_structs.items():
            if name not in k_structs:
                problems.append(f"struct {name} is in uapi/{src.name} but not in kernel/include/uapi/{src.name}")
            elif k_structs[name] != fields:
                problems.append(f"struct {name} differs between uapi/{src.name} and kernel/include/uapi/{src.name}:"
                                f"\n    uapi:   {'; '.join(fields)}\n    kernel: {'; '.join(k_structs[name])}")
    dispatch = DISPATCH.read_text(encoding="utf-8", errors="replace") if DISPATCH.is_file() else ""
    for name in tiann_ioctls:
        if not re.search(r"\.cmd\s*=\s*" + re.escape(name) + r"\b", dispatch):
            problems.append(f"{name} has no handler row (.cmd = {name}) in kernel/supercall/dispatch.c")
    if problems:
        print("The kernel's UAPI does not match uapi/:")
        for p in problems:
            print(f"  - {p}")
        return 1
    print(f"kernel/include/uapi/ matches uapi/ ({len(tiann_ioctls)} ioctl commands, all dispatched).")
    return 0


if __name__ == "__main__":
    sys.exit(main())
