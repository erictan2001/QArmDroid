#!/usr/bin/env python3
"""Verify transitive PE DLL imports for staged Windows binaries.

Fails if any inspected binary (or its bundled transitive DLL dependencies):
  1. Imports a non-redistributable Visual Studio Debug CRT DLL
     (e.g. ucrtbased.dll, VCRUNTIME140D.dll, MSVCP140D.dll), or
  2. Imports a non-OS DLL (including VCRUNTIME140.dll / MSVCP140.dll or
     MSYS2 runtime libraries) that is not bundled in the same directory.
"""

from __future__ import annotations

import argparse
from collections import deque
import os
import shutil
import struct
import sys

DEBUG_CRT_DLLS = {
    "ucrtbased.dll",
    "vcruntime140d.dll",
    "vcruntime140_1d.dll",
    "msvcp140d.dll",
    "msvcp140_1d.dll",
    "msvcp140_2d.dll",
    "concrt140d.dll",
    "vccorlib140d.dll",
    "mfc140d.dll",
    "mfc140ud.dll",
    "msvcr120d.dll",
    "msvcp120d.dll",
}

# Standard Windows 10/11 OS system DLLs present on clean installations.
# Intentionally excludes VCRUNTIME140*.dll and MSVCP140*.dll because those
# require either static CRT linking or explicit bundling/redistribution.
WINDOWS_OS_DLLS = {
    "advapi32.dll",
    "avrt.dll",
    "bcrypt.dll",
    "bcryptprimitives.dll",
    "cabinet.dll",
    "cfgmgr32.dll",
    "comctl32.dll",
    "comdlg32.dll",
    "credui.dll",
    "crypt32.dll",
    "cryptbase.dll",
    "cryptsp.dll",
    "d2d1.dll",
    "d3d9.dll",
    "d3d11.dll",
    "dbghelp.dll",
    "dcomp.dll",
    "dinput8.dll",
    "dnsapi.dll",
    "dwmapi.dll",
    "dwrite.dll",
    "dxgi.dll",
    "gdi32.dll",
    "gdiplus.dll",
    "glu32.dll",
    "hid.dll",
    "imagehlp.dll",
    "imm32.dll",
    "iphlpapi.dll",
    "kernel32.dll",
    "kernelbase.dll",
    "ksuser.dll",
    "mfplat.dll",
    "mfreadwrite.dll",
    "mmdevapi.dll",
    "mpr.dll",
    "msi.dll",
    "msimg32.dll",
    "msvcrt.dll",
    "mswsock.dll",
    "ncrypt.dll",
    "netapi32.dll",
    "normaliz.dll",
    "ntdll.dll",
    "ntmarta.dll",
    "ole32.dll",
    "oleaut32.dll",
    "opengl32.dll",
    "pathcch.dll",
    "pdh.dll",
    "powrprof.dll",
    "profapi.dll",
    "propsys.dll",
    "psapi.dll",
    "rpcrt4.dll",
    "rtworkq.dll",
    "secur32.dll",
    "setupapi.dll",
    "shcore.dll",
    "shell32.dll",
    "shlwapi.dll",
    "sspicli.dll",
    "ucrtbase.dll",
    "uiautomationcore.dll",
    "urlmon.dll",
    "user32.dll",
    "userenv.dll",
    "usp10.dll",
    "uxtheme.dll",
    "version.dll",
    "vulkan-1.dll",
    "wevtapi.dll",
    "winbrand.dll",
    "winhttp.dll",
    "winhvemulation.dll",
    "winhvplatform.dll",
    "wininet.dll",
    "winmm.dll",
    "winspool.drv",
    "wintrust.dll",
    "winusb.dll",
    "wldap32.dll",
    "ws2_32.dll",
    "wsock32.dll",
    "wtsapi32.dll",
    "xinput1_4.dll",
    "xinput9_1_0.dll",
}


def is_windows_os_dll(name: str) -> bool:
    low = name.lower()
    return (
        low in WINDOWS_OS_DLLS
        or low.startswith("api-ms-win-")
        or low.startswith("ext-ms-win-")
    )


def get_pe_imports(path: str) -> list[str]:
    with open(path, "rb") as f:
        data = f.read()
    if len(data) < 0x40 or data[:2] != b"MZ":
        raise ValueError(f"Not a valid PE file: {path}")
    pe_off = struct.unpack_from("<I", data, 0x3C)[0]
    if data[pe_off : pe_off + 4] != b"PE\0\0":
        raise ValueError(f"Missing PE signature: {path}")

    coff_off = pe_off + 4
    _, num_sections, _, _, _, opt_size, _ = struct.unpack_from("<HHIIIHH", data, coff_off)
    opt_off = coff_off + 20
    magic = struct.unpack_from("<H", data, opt_off)[0]
    if magic == 0x20B:  # PE32+
        dd_off = opt_off + 112
    elif magic == 0x10B:  # PE32
        dd_off = opt_off + 96
    else:
        raise ValueError(f"Unknown PE optional header magic 0x{magic:x}: {path}")

    imp_rva, _ = struct.unpack_from("<II", data, dd_off + 8)
    if imp_rva == 0:
        return []

    sec_off = opt_off + opt_size
    sections: list[tuple[int, int, int]] = []
    for i in range(num_sections):
        s = sec_off + i * 40
        vsize, vrva, rsize, roff = struct.unpack_from("<IIII", data, s + 8)
        sections.append((vrva, max(vsize, rsize), roff))

    def rva_to_off(rva: int) -> int | None:
        for vrva, sz, roff in sections:
            if vrva <= rva < vrva + sz:
                return roff + (rva - vrva)
        return None

    off = rva_to_off(imp_rva)
    if off is None:
        return []

    dlls: list[str] = []
    while off + 20 <= len(data):
        _, _, _, name_rva, first_thunk = struct.unpack_from("<IIIII", data, off)
        if name_rva == 0 and first_thunk == 0:
            break
        noff = rva_to_off(name_rva)
        if noff is not None:
            end = data.index(b"\0", noff)
            dlls.append(data[noff:end].decode("ascii", errors="replace"))
        off += 20
    return dlls


def verify_directory(
    directory: str,
    roots: list[str],
    copy_from: list[str] | None = None,
) -> list[str]:
    if not os.path.isdir(directory):
        return [f"Directory does not exist: {directory}"]

    present = {
        fn.lower(): os.path.join(directory, fn)
        for fn in os.listdir(directory)
        if os.path.isfile(os.path.join(directory, fn))
    }

    search_maps: list[dict[str, str]] = []
    for src_dir in copy_from or []:
        if src_dir and os.path.isdir(src_dir):
            search_maps.append(
                {
                    fn.lower(): os.path.join(src_dir, fn)
                    for fn in os.listdir(src_dir)
                    if os.path.isfile(os.path.join(src_dir, fn))
                }
            )

    errors: list[str] = []
    queue: deque[str] = deque()
    visited: set[str] = set()

    for root in roots:
        low = root.lower()
        if low not in present:
            errors.append(f"Root binary missing in {directory}: {root}")
            continue
        if low not in visited:
            visited.add(low)
            queue.append(present[low])

    while queue:
        bin_path = queue.popleft()
        bin_name = os.path.basename(bin_path)
        try:
            imports = get_pe_imports(bin_path)
        except Exception as exc:
            errors.append(f"Failed to parse PE imports of {bin_name}: {exc}")
            continue

        for dll in imports:
            low = dll.lower()
            if low in DEBUG_CRT_DLLS:
                errors.append(
                    f"{bin_name} imports non-redistributable Debug CRT DLL: {dll}"
                )
            elif low in present:
                if low not in visited:
                    visited.add(low)
                    queue.append(present[low])
            elif not is_windows_os_dll(dll):
                copied = False
                for smap in search_maps:
                    if low in smap:
                        src_path = smap[low]
                        dst_path = os.path.join(directory, os.path.basename(src_path))
                        shutil.copy2(src_path, dst_path)
                        print(f"  [verify_pe_deps] bundled transitive DLL: {os.path.basename(src_path)} (from {os.path.dirname(src_path)})")
                        present[low] = dst_path
                        visited.add(low)
                        queue.append(dst_path)
                        copied = True
                        break
                if not copied:
                    errors.append(
                        f"{bin_name} imports unbundled non-OS DLL: {dll}"
                    )

    return errors


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("directory", help="Directory containing staged binaries/DLLs")
    parser.add_argument(
        "roots",
        nargs="+",
        help="Root executable/DLL filenames inside directory to verify transitively",
    )
    parser.add_argument(
        "--copy-from",
        action="append",
        default=[],
        help="Optional directory (e.g. MSYS2 clangarm64/bin) to copy missing transitive non-OS DLLs from before verifying",
    )
    args = parser.parse_args()

    errors = verify_directory(args.directory, args.roots, copy_from=args.copy_from)
    if errors:
        print("PE dependency verification FAILED:", file=sys.stderr)
        for err in errors:
            print(f"  - {err}", file=sys.stderr)
        return 1

    print(
        f"PE dependency verification OK ({args.directory}: {', '.join(args.roots)})"
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
