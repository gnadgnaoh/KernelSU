#!/usr/bin/env bash
# Builds this KernelSU into a non-GKI kernel to check that it still compiles.
#
#   compile-test.sh [kernel source] [output dir]
#
# The kernel source defaults to $RUNNER_TEMP/kernel and the output dir to
# $RUNNER_TEMP/kernel-out. KernelSU is wired in the way kernel/setup.sh does
# it. The compiler comes from CLANG_DIR (default $RUNNER_TEMP/clang, when it
# is there), else from PATH.
set -euo pipefail

ksu=$(cd "$(dirname "$0")/../.." && pwd)
kernel=$(realpath "${1:-${RUNNER_TEMP:?}/kernel}")
out=$(realpath -m "${2:-${RUNNER_TEMP:?}/kernel-out}")
defconfig=${KERNEL_DEFCONFIG:-sweet_defconfig}
if [[ -z "${CLANG_DIR:-}" && -x "${RUNNER_TEMP:-/nonexistent}/clang/bin/clang" ]]; then
  CLANG_DIR=$RUNNER_TEMP/clang
fi
[[ -z "${CLANG_DIR:-}" ]] || PATH="$CLANG_DIR/bin:$PATH"

cd "$kernel"
if [[ -e drivers/kernelsu && ! -L drivers/kernelsu ]]; then
  echo "$kernel/drivers/kernelsu is already there and is not a symlink" >&2
  exit 1
fi
ln -sfn "$ksu/kernel" drivers/kernelsu
grep -q 'kernelsu/' drivers/Makefile ||
  printf '\nobj-$(CONFIG_KSU) += kernelsu/\n' >> drivers/Makefile
grep -q 'drivers/kernelsu/Kconfig' drivers/Kconfig ||
  sed -i '/endmenu/i\source "drivers/kernelsu/Kconfig"' drivers/Kconfig

args=(O="$out" ARCH=arm64 LLVM=1 LLVM_IAS=1 CC=clang LD=ld.lld
  AR=llvm-ar NM=llvm-nm OBJCOPY=llvm-objcopy OBJDUMP=llvm-objdump
  STRIP=llvm-strip CLANG_TRIPLE=aarch64-linux-gnu-
  CROSS_COMPILE=aarch64-linux-gnu- CROSS_COMPILE_ARM32=arm-linux-gnueabi-)

make "${args[@]}" "$defconfig" > /dev/null
if ! grep -qx 'CONFIG_KSU=y' "$out/.config"; then
  echo "CONFIG_KSU=y is not in $out/.config" >&2
  exit 1
fi
# KernelSU includes generated/compile.h, which comes with init/, and the
# SELinux headers generated in security/selinux/.
make "${args[@]}" -j"$(nproc)" init/ security/selinux/
make "${args[@]}" -j"$(nproc)" drivers/kernelsu/
if ! compgen -G "$out/drivers/kernelsu/*.o" > /dev/null; then
  echo "No objects were built in $out/drivers/kernelsu" >&2
  exit 1
fi
echo "KernelSU compiles in $kernel ($defconfig)."
