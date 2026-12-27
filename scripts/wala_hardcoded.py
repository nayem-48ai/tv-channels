#!/usr/bin/env python3
"""Extract hardcoded WalaTV channel metadata from APK DEX files (stdlib only).

WalaTV 1.43+ keeps hardcoded channel/link metadata in
``com.walatv.app.data.ToffeeLinks.<clinit>``:
  * ``NewSpec(name, group, source, label)`` entries keyed by toffee URL slug
  * ``SlugTarget(channelName, label, primary)`` entries keyed by toffee URL slug
  * a small combined-playlist name alias map

This module performs a minimal linear Dalvik register/string trace of that
single static initializer. It never executes app code and fails soft.
"""
from __future__ import annotations

import re
import struct
import zipfile
from typing import Any

TOFFEE_CLASS = "Lcom/walatv/app/data/ToffeeLinks;"
PLAYLIST_REPO_CLASS = "Lcom/walatv/app/data/PlaylistRepository;"
NEW_SPEC_CLASS = "Lcom/walatv/app/data/ToffeeLinks$NewSpec;"
SLUG_TARGET_CLASS = "Lcom/walatv/app/data/ToffeeLinks$SlugTarget;"
SLUG_RE = re.compile(r"^[a-z0-9_]+$")

# Dalvik instruction widths (in 16-bit code units).
_WIDTH: dict[int, int] = {}
for _op in (
    list(range(0x00, 0x0E))
    + [0x0E, 0x0F, 0x10, 0x11, 0x12, 0x1D, 0x1E, 0x21, 0x27, 0x28]
    + list(range(0x7B, 0x90))
    + list(range(0xB0, 0xD0))
):
    _WIDTH[_op] = 1
for _op in (
    [0x02, 0x05, 0x08, 0x13, 0x15, 0x16, 0x19, 0x1A, 0x1C, 0x1F, 0x20, 0x22, 0x23, 0x29]
    + list(range(0x2D, 0x3E))
    + list(range(0x44, 0x6E))
    + list(range(0x90, 0xB0))
    + list(range(0xD0, 0xE3))
    + [0xFE, 0xFF]
):
    _WIDTH[_op] = 2
for _op in (
    list(range(0x6E, 0x73))
    + list(range(0x74, 0x79))
    + [0x03, 0x06, 0x09, 0x14, 0x17, 0x1B, 0x24, 0x25, 0x26, 0x2A, 0x2B, 0x2C, 0xFC, 0xFD]
):
    _WIDTH[_op] = 3
for _op in (0x18, 0xFA, 0xFB):
    _WIDTH[_op] = 4
for _op in range(0x2D, 0x32):
    _WIDTH[_op] = 2
for _op in range(0x32, 0x3E):
    _WIDTH[_op] = 2
_WIDTH[0x73] = 1
_WIDTH[0x79] = 1


def _uleb128(data: bytes, offset: int) -> tuple[int, int]:
    result = 0
    shift = 0
    while True:
        byte = data[offset]
        offset += 1
        result |= (byte & 0x7F) << shift
        if not (byte & 0x80):
            return result, offset
        shift += 7


class _Dex:
    def __init__(self, data: bytes):
        self.data = data
        sid_n, sid_off = struct.unpack_from("<II", data, 56)
        tid_n, tid_off = struct.unpack_from("<II", data, 64)
        pid_n, pid_off = struct.unpack_from("<II", data, 72)
        mid_n, mid_off = struct.unpack_from("<II", data, 88)
        cid_n, cid_off = struct.unpack_from("<II", data, 96)
        self.strings = []
        for i in range(sid_n):
            so = struct.unpack_from("<I", data, sid_off + i * 4)[0]
            _, p = _uleb128(data, so)
            e = data.find(b"\x00", p)
            self.strings.append(data[p:e].decode("utf-8", "replace"))
        self.types = [self.strings[struct.unpack_from("<I", data, tid_off + i * 4)[0]] for i in range(tid_n)]
        self.protos = []
        for i in range(pid_n):
            _shorty, ret, poff = struct.unpack_from("<III", data, pid_off + i * 12)
            args: list[str] = []
            if poff:
                size = struct.unpack_from("<I", data, poff)[0]
                args = [self.types[struct.unpack_from("<H", data, poff + 4 + j * 2)[0]] for j in range(size)]
            self.protos.append((self.types[ret], args))
        self.methods = []
        for i in range(mid_n):
            ci, pi, ni = struct.unpack_from("<HHI", data, mid_off + i * 8)
            ret, args = self.protos[pi]
            self.methods.append((self.types[ci], self.strings[ni], ret, args))
        self.classes: dict[str, int] = {}
        for i in range(cid_n):
            cidx, _acc, _sup, _iface, _src, _ann, cdata, _sv = struct.unpack_from(
                "<IIIIIIII", data, cid_off + i * 32
            )
            self.classes.setdefault(self.types[cidx], cdata)

    def method_code(self, descriptor: str, method_name: str) -> int:
        cdata = self.classes.get(descriptor)
        if not cdata:
            return 0
        d = self.data
        o = cdata
        sf, o = _uleb128(d, o)
        inf, o = _uleb128(d, o)
        dm, o = _uleb128(d, o)
        vm, o = _uleb128(d, o)
        for _ in range(sf + inf):
            _, o = _uleb128(d, o)
            _, o = _uleb128(d, o)
        for cnt in (dm, vm):
            midx = 0
            for _ in range(cnt):
                diff, o = _uleb128(d, o)
                midx += diff
                _acc, o = _uleb128(d, o)
                code_off, o = _uleb128(d, o)
                if self.methods[midx][1] == method_name and code_off:
                    return code_off
        return 0


def _invoke_regs(insns: tuple[int, ...], pc: int, op: int) -> list[int]:
    h = insns[pc]
    count = h >> 8
    if op in (0x6E, 0x6F, 0x70, 0x71, 0x72):
        third = insns[pc + 2] if pc + 2 < len(insns) else 0
        regs = [
            third & 0xF,
            (third >> 4) & 0xF,
            (third >> 8) & 0xF,
            (third >> 12) & 0xF,
            ((insns[pc + 1] >> 8) & 0xF) if pc + 1 < len(insns) else 0,
        ]
        return regs[:count]
    start = insns[pc + 2] if pc + 2 < len(insns) else 0
    return list(range(start, start + count))


def _parse_toffee_clinit(dex: _Dex) -> dict[str, Any]:
    code = dex.method_code(TOFFEE_CLASS, "<clinit>")
    if not code:
        return {"new_specs": [], "slug_targets": [], "combined_aliases": {}}
    _regs, _ins, _outs, _tries, _dbg, ins_size = struct.unpack_from("<HHHHII", dex.data, code)
    insns = struct.unpack_from(f"<{ins_size}H", dex.data, code + 16)
    str_regs: dict[int, str] = {}
    new_specs: list[dict[str, Any]] = []
    slug_targets: list[dict[str, Any]] = []
    combined_aliases: dict[str, str] = {}
    pending_spec: dict[str, Any] | None = None
    pending_target: dict[str, Any] | None = None
    awaiting_slug_for: dict[str, Any] | None = None
    pending_new_kind: str | None = None

    pc = 0
    while pc < ins_size:
        h = insns[pc]
        op = h & 0xFF
        ln = _WIDTH.get(op, 1)

        def nx(k: int) -> int:
            return insns[pc + k] if pc + k < ins_size else 0

        if op == 0x1A:
            value = dex.strings[nx(1)]
            v = (h >> 8) & 0xFF
            str_regs[v] = value
            if awaiting_slug_for is not None and SLUG_RE.match(value):
                awaiting_slug_for["slug"] = value
                if "channel" in awaiting_slug_for:
                    slug_targets.append(awaiting_slug_for)
                else:
                    new_specs.append(awaiting_slug_for)
                awaiting_slug_for = None
        elif op == 0x1B:
            si = nx(1) | (nx(2) << 16)
            value = dex.strings[si] if si < len(dex.strings) else ""
            str_regs[(h >> 8) & 0xFF] = value
        elif op == 0x22:  # new-instance
            type_idx = nx(1)
            cls = dex.types[type_idx] if type_idx < len(dex.types) else ""
            str_regs.pop((h >> 8) & 0xFF, None)
            pending_new_kind = (
                "new_spec" if cls == NEW_SPEC_CLASS
                else "slug_target" if cls == SLUG_TARGET_CLASS
                else None
            )
        elif op in (0x01, 0x07):  # move / move-object (12x)
            a = (h >> 8) & 0xF
            b = (h >> 12) & 0xF
            if b in str_regs:
                str_regs[a] = str_regs[b]
            else:
                str_regs.pop(a, None)
        elif op in (0x02, 0x08):  # move/from16, move-object/from16 (22x)
            a = (h >> 8) & 0xFF
            b = nx(1)
            if b in str_regs:
                str_regs[a] = str_regs[b]
            else:
                str_regs.pop(a, None)
        elif op in (0x12, 0x13, 0x14):  # const/4, const/16, const
            str_regs.pop((h >> 8) & 0xF if op == 0x12 else (h >> 8) & 0xFF, None)
        elif op in (0x6E, 0x6F, 0x70, 0x71, 0x72, 0x74, 0x75, 0x76, 0x77, 0x78):
            mi = nx(1)
            if mi < len(dex.methods):
                cls, name, _ret, args = dex.methods[mi]
                regs = _invoke_regs(insns, pc, op)
                vals = [str_regs.get(r) for r in regs]
                if cls == NEW_SPEC_CLASS and name == "<init>":
                    # regs[0] is the new instance ("this"); remaining slots are
                    # name, group, source, label (Kotlin default args included).
                    arg_vals = vals[1:]
                    if arg_vals and isinstance(arg_vals[0], str):
                        pending_spec = {
                            "name": arg_vals[0],
                            "group": arg_vals[1] if len(arg_vals) > 1 and isinstance(arg_vals[1], str) else "",
                            "source": arg_vals[2] if len(arg_vals) > 2 and isinstance(arg_vals[2], str) else "",
                            "label": arg_vals[3] if len(arg_vals) > 3 and isinstance(arg_vals[3], str) else "",
                            "slug": "",
                        }
                        awaiting_slug_for = pending_spec
                elif cls == SLUG_TARGET_CLASS and name == "<init>":
                    arg_vals = vals[1:]
                    if arg_vals and isinstance(arg_vals[0], str):
                        pending_target = {
                            "channel": arg_vals[0],
                            "label": arg_vals[1] if len(arg_vals) > 1 and isinstance(arg_vals[1], str) else "",
                            "slug": "",
                        }
                        awaiting_slug_for = pending_target
                elif cls == "Lkotlin/TuplesKt;" and name == "to":
                    if len(vals) >= 2 and isinstance(vals[0], str) and isinstance(vals[1], str):
                        if vals[0] and vals[1] and vals[0] != vals[1]:
                            combined_aliases.setdefault(vals[0], vals[1])
        elif op in (0x0A, 0x0B, 0x0C):  # move-result / wide / object
            str_regs.pop((h >> 8) & 0xFF, None)
        pc += ln

    combined_aliases = {k: v for k, v in combined_aliases.items() if k and v}
    return {"new_specs": new_specs, "slug_targets": slug_targets, "combined_aliases": combined_aliases}


def _parse_app_list_key(dex: _Dex) -> str:
    """Reconstruct PlaylistRepository.appListKey() from its static bytecode trace."""
    code = dex.method_code(PLAYLIST_REPO_CLASS, "appListKey")
    if not code:
        return ""
    _regs, _ins, _outs, _tries, _dbg, ins_size = struct.unpack_from("<HHHHII", dex.data, code)
    insns = struct.unpack_from(f"<{ins_size}H", dex.data, code + 16)
    str_regs: dict[int, str] = {}
    last_array: list[str] | None = None
    pc = 0
    while pc < ins_size:
        h = insns[pc]
        op = h & 0xFF
        ln = _WIDTH.get(op, 1)

        def nx(k: int) -> int:
            return insns[pc + k] if pc + k < ins_size else 0

        if op == 0x1A:
            str_regs[(h >> 8) & 0xFF] = dex.strings[nx(1)]
        elif op == 0x1B:
            si = nx(1) | (nx(2) << 16)
            str_regs[(h >> 8) & 0xFF] = dex.strings[si] if si < len(dex.strings) else ""
        elif op in (0x01, 0x07):
            a = (h >> 8) & 0xF
            b = (h >> 12) & 0xF
            if b in str_regs:
                str_regs[a] = str_regs[b]
            else:
                str_regs.pop(a, None)
        elif op in (0x02, 0x08):
            a = (h >> 8) & 0xFF
            b = nx(1)
            if b in str_regs:
                str_regs[a] = str_regs[b]
            else:
                str_regs.pop(a, None)
        elif op == 0x12:
            str_regs.pop((h >> 8) & 0xF, None)
        elif op in (0x13, 0x14):
            str_regs.pop((h >> 8) & 0xFF, None)
        elif op == 0x22:
            str_regs.pop((h >> 8) & 0xFF, None)
        elif op == 0x25:  # filled-new-array/range
            count = h >> 8
            start = nx(2)
            values = [str_regs.get(start + i) for i in range(count)]
            if values and all(isinstance(v, str) for v in values):
                last_array = [str(v) for v in values]  # type: ignore[arg-type]
        elif op == 0x24:  # filled-new-array (4 regs)
            third = nx(2)
            regs = [third & 0xF, (third >> 4) & 0xF, (third >> 8) & 0xF, (third >> 12) & 0xF]
            count = h >> 8
            values = [str_regs.get(r) for r in regs[:count]]
            if values and all(isinstance(v, str) for v in values):
                last_array = [str(v) for v in values]  # type: ignore[arg-type]
        elif op in (0x6E, 0x6F, 0x70, 0x71, 0x72, 0x74, 0x75, 0x76, 0x77, 0x78):
            mi = nx(1)
            if mi < len(dex.methods):
                cls, name, _ret, _args = dex.methods[mi]
                if "joinToString" in name and last_array:
                    regs = _invoke_regs(insns, pc, op)
                    vals = [str_regs.get(r) for r in regs]
                    if op in (0x71, 0x77):  # invoke-static: args start at 0
                        separator = vals[1] if len(vals) > 1 else None
                    else:
                        separator = vals[2] if len(vals) > 2 else None
                    if isinstance(separator, str):
                        return separator.join(last_array)
        elif op in (0x0A, 0x0B, 0x0C):
            str_regs.pop((h >> 8) & 0xFF, None)
        pc += ln
    return ""


def _iter_dex_files(apk_path: str):
    try:
        with zipfile.ZipFile(apk_path) as zf:
            for info in zf.infolist():
                if info.is_dir() or not info.filename.lower().endswith(".dex"):
                    continue
                if info.file_size > 16 * 1024 * 1024:
                    continue
                try:
                    yield info.filename, zf.read(info)
                except (zipfile.BadZipFile, RuntimeError, OSError):
                    continue
    except (zipfile.BadZipFile, OSError):
        return


def extract_toffee_hardcoded(apk_path: str) -> dict[str, Any]:
    """Return hardcoded ToffeeLinks specs/targets/aliases from an APK's DEX."""
    result: dict[str, Any] = {"new_specs": [], "slug_targets": [], "combined_aliases": {}}
    for entry_name, data in _iter_dex_files(apk_path):
        if b"ToffeeLinks" not in data:
            continue
        try:
            dex = _Dex(data)
        except (struct.error, IndexError):
            continue
        if TOFFEE_CLASS not in dex.classes:
            continue
        parsed = _parse_toffee_clinit(dex)
        if parsed["new_specs"] or parsed["slug_targets"] or parsed["combined_aliases"]:
            result = parsed
            result["dex_entry"] = entry_name
            break
    return result


def extract_app_list_key(apk_path: str) -> str:
    """Return WalaTV's current list-session HMAC key extracted from APK DEX."""
    for entry_name, data in _iter_dex_files(apk_path):
        if b"appListKey" not in data:
            continue
        try:
            dex = _Dex(data)
        except (struct.error, IndexError):
            continue
        if PLAYLIST_REPO_CLASS not in dex.classes:
            continue
        key = _parse_app_list_key(dex)
        if key:
            return key
    return ""
