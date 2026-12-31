#!/usr/bin/env python3
"""Statically link a release ELF emitted by the pinned Gyr Linux backend.

Gyr emits an executable with fixed addresses, including the GOT. It has no
relocatable object mode. Keep the resolved image in place and let Zig's ELF
linker place musl below it. Verify the pinned ABI before and after the link.
"""

import argparse
from pathlib import Path
import shutil
import struct
import subprocess
import tempfile
from typing import NamedTuple


MACHINES = {"linux-x86_64": 62, "linux-aarch64": 183}
GLOB_DAT = {"linux-x86_64": 6, "linux-aarch64": 1025}
REQUIRED = {"getaddrinfo", "freeaddrinfo", "pthread_create", "pthread_join"}
# Managed worlds check free space and restore verified files' metadata.
IMPORTS = REQUIRED | {"statvfs", "fchmod", "futimens"}
LOAD, DYNAMIC, INTERP, TLS, GNU_STACK = 1, 2, 3, 7, 0x6474E551


class Segment(NamedTuple):
    kind: int
    flags: int
    offset: int
    address: int
    physical: int
    size: int
    memory: int
    alignment: int


class Section(NamedTuple):
    address: int
    offset: int
    size: int


def require(ok, message):
    if not ok:
        raise ValueError(message)


class Elf:
    def __init__(self, path, host):
        self.raw = path.read_bytes()
        self.host = host
        ident, kind, machine, _, self.entry, ph, sh, _, _, ps, pn, ss, sn, names = (
            struct.unpack_from("<16sHHIQQQIHHHHHH", self.raw)
        )
        require(ident[:7] == b"\x7fELF\x02\x01\x01" and kind == 2, "expected ELF64 executable")
        require(machine == MACHINES[host], f"expected {host} executable")
        require(ps == 56 and pn > 0 and (sn == 0 or ss == 64), "unexpected ELF header size")
        self.segments = [
            Segment(*struct.unpack_from("<IIQQQQQQ", self.raw, ph + i * ps))
            for i in range(pn)
        ]
        for segment in self.segments:
            if segment.kind == LOAD:
                require(segment.size <= segment.memory and segment.offset + segment.size <= len(self.raw),
                        "truncated ELF load segment")
                require((segment.address - segment.offset) % 4096 == 0,
                        "incorrect ELF load alignment")
        require(self.executable(self.entry), "entry outside executable segments")
        require(all(p.flags & 3 != 3 for p in self.segments if p.kind in (LOAD, GNU_STACK)),
                "writable executable memory")
        self.sections = {}
        if sn:
            headers = [struct.unpack_from("<IIQQQQIIQQ", self.raw, sh + i * ss) for i in range(sn)]
            table = self.read(Section(*headers[names][3:6]))
            for header in headers:
                name = table[header[0]:table.index(b"\0", header[0])].decode("ascii")
                self.sections[name] = Section(*header[3:6])

    def read(self, section):
        data = self.raw[section.offset:section.offset + section.size]
        require(len(data) == section.size, "truncated ELF section")
        return data

    def executable(self, address):
        return any(p.kind == LOAD and p.flags & 1 and p.address <= address < p.address + p.size
                   for p in self.segments)

    def dynamic(self):
        return any(p.kind in (DYNAMIC, INTERP) for p in self.segments)

    def imports(self):
        got = self.sections[".got"]
        symbols = self.read(self.sections[".dynsym"])
        strings = self.read(self.sections[".dynstr"])
        relocations = self.read(self.sections[".rela.dyn"])
        by_address = {}
        for address, info, addend in struct.iter_unpack("<QQq", relocations):
            require(info & 0xFFFFFFFF == GLOB_DAT[self.host] and addend == 0,
                    "unsupported Gyr relocation")
            index = struct.unpack_from("<I", symbols, 24 * (info >> 32))[0]
            name = strings[index:strings.index(b"\0", index)].decode("ascii")
            require(name in IMPORTS and address not in by_address, "unexpected Gyr import")
            by_address[address] = name
        names = set(by_address.values())
        require(len(by_address) * 8 == got.size and len(names) == len(by_address) and REQUIRED <= names,
                "unexpected Gyr import table")
        return [by_address[got.address + i] for i in range(0, got.size, 8)]

    def check_static(self, program=None):
        require(not self.dynamic(), "executable depends on a runtime loader")
        if ".gyr_image" not in self.sections:
            # A build without resolver imports can be self-contained.
            require(program in (None, "rift-component") and not self.sections and
                    b"rift-component is the private worker" in self.raw and
                    all(p.kind in (LOAD, GNU_STACK) for p in self.segments),
                    "unexpected standalone Gyr executable")
            return
        tls, = [p for p in self.segments if p.kind == TLS]
        slot = self.sections[".gyr_tls"]
        offset = 0 if self.host == "linux-aarch64" else tls.memory - 8
        require(slot.size == 8 and tls.alignment == 8 and slot.address == tls.address + offset
                and slot.address % 8 == 0 and tls.size == 0, "unexpected Gyr TLS layout")
        table = self.read(self.sections[".gyr_table"])
        require(len(table) in (len(REQUIRED) * 8, len(IMPORTS) * 8), "invalid static import table")
        if program:
            expected = "rift"
            if len(table) == len(REQUIRED) * 8:
                # Both workers now import the resolver and thread support.
                # Their own startup diagnostics identify which image this is.
                image = self.read(self.sections[".gyr_image"])
                workers = [name for name in ("rift-component", "rift-database")
                           if f"{name} is the private worker".encode() in image]
                require(len(workers) == 1, "ambiguous Gyr worker image")
                expected = workers[0]
            require(program == expected, f"expected {program}, found {expected}")
        for address, in struct.iter_unpack("<Q", table):
            require(self.executable(address), "unresolved musl import")
        for name, flags in ((".gyr_image", 5), (".gyr_table", 6), (".gyr_data", 6), (".gyr_zero", 6)):
            part = self.sections[name]
            mapped = False
            for segment in self.segments:
                if segment.kind != LOAD or segment.flags != flags:
                    continue
                delta = part.address - segment.address
                if delta < 0:
                    continue
                if name == ".gyr_zero":
                    mapped = segment.size <= delta and delta + part.size <= segment.memory
                else:
                    mapped = delta + part.size <= segment.size and segment.offset + delta == part.offset
                if mapped:
                    break
            require(mapped, f"unmapped Gyr section {name}")


def layout(elf, work):
    text, const, got, data, bss = (elf.sections[k] for k in (".text", ".rodata", ".got", ".data", ".bss"))
    require(elf.entry == text.address and const.address - text.address == const.offset - text.offset
            and (got.address + got.size + 15) & ~15 == data.address
            and data.address + data.size <= bss.address,
            "unexpected Gyr image layout")
    tls, = [p for p in elf.segments if p.kind == TLS]
    require((tls.size, tls.memory, tls.alignment) == (0, 8, 8), "unexpected Gyr thread ABI")
    image_size = const.offset + const.size - text.offset
    imports = "\n".join(f".quad {name}" for name in elf.imports())
    # musl's CRT initializes TLS and libc. Restore the original Linux entry
    # stack, including argv, envp and auxv, before jumping to Gyr's _start.
    (work / "start.S").write_text(f"""
.text
.global main
main:
#if defined(__x86_64__)
    lea -8(%rsi), %rsp
    jmp gyr_entry
#elif defined(__aarch64__)
    sub x9, x1, #8
    mov sp, x9
    b gyr_entry
#endif
.section .gyr_tls,"awT",%nobits
.p2align 3
.zero 8
.section .gyr_image,"ax",%progbits
gyr_entry:
.incbin "input", {text.offset}, {image_size}
.section .gyr_table,"aw",%progbits
{imports}
.section .gyr_data,"aw",%progbits
.incbin "input", {data.offset}, {data.size}
.section .gyr_zero,"aw",%nobits
.zero {bss.size}
.section .note.GNU-stack,"",%progbits
""")
    # The pinned Gyr runtime uses TP+16 on ARM64 and FS:-8 on x86-64.
    # Zig's compiler runtime can add other TLS variables to the same image.
    slots = [".gyr_tls : { KEEP(*(.gyr_tls)) }", ".tbss : { *(.tbss .tbss.* .tcommon) }"]
    if elf.host == "linux-x86_64":
        slots.reverse()
    (work / "map.ld").write_text(f"""
SECTIONS {{ {' '.join(slots)} }} INSERT BEFORE .data;
SECTIONS {{
    .gyr_image {text.address:#x} : {{ KEEP(*(.gyr_image)) }}
    .gyr_table {got.address:#x} : {{ KEEP(*(.gyr_table)) }}
    .gyr_data {data.address:#x} : {{ KEEP(*(.gyr_data)) }}
    .gyr_zero {bss.address:#x} (NOLOAD) : {{ KEEP(*(.gyr_zero)) }}
}} INSERT AFTER .bss;
""")


def link(host, source, output, zig):
    original = Elf(source, host)
    if not original.dynamic():
        original.check_static()
        shutil.copyfile(source, output)
    else:
        compiler = shutil.which(zig)
        require(compiler, f"missing Zig compiler: {zig}")
        with tempfile.TemporaryDirectory(dir=output.parent) as temp:
            work = Path(temp)
            (work / "input").write_bytes(original.raw)
            layout(original, work)
            subprocess.run([
                str(Path(compiler).absolute()), "cc", "-target", host.removeprefix("linux-") + "-linux-musl",
                "-O2", "-static", "-fno-pie",
                "-Wl,--image-base=0x200000", "-Wl,-T,map.ld", "-Wl,-z,max-page-size=4096",
                "-Wl,--strip-all", "-o", "result", "start.S",
            ], cwd=work, check=True)
            result = Elf(work / "result", host)
            result.check_static()
            image = result.sections[".gyr_image"]
            table = result.sections[".gyr_table"]
            data = result.sections[".gyr_data"]
            zero = result.sections[".gyr_zero"]
            text = original.sections[".text"]
            const = original.sections[".rodata"]
            got = original.sections[".got"]
            bss = original.sections[".bss"]
            require(image.address == text.address and table.address == got.address and table.size == got.size
                    and zero.address == bss.address and zero.size == bss.size
                    and result.read(image) == original.raw[text.offset:const.offset + const.size]
                    and data.address == original.sections[".data"].address
                    and result.read(data) == original.read(original.sections[".data"]),
                    "linker changed the Gyr image")
            (work / "result").replace(output)
    output.chmod(0o755)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("host", choices=MACHINES)
    parser.add_argument("source", type=Path)
    parser.add_argument("output", nargs="?", type=Path)
    parser.add_argument("--zig", default="zig")
    parser.add_argument("--verify", action="store_true", help="verify an existing static executable")
    parser.add_argument("--program", choices=("rift", "rift-component", "rift-database"),
                        help="require the selected program's import layout during verification")
    args = parser.parse_args()
    try:
        if args.verify and not args.output:
            Elf(args.source, args.host).check_static(args.program)
        elif args.output and not args.verify and not args.program:
            link(args.host, args.source, args.output, args.zig)
        else:
            parser.error("provide a link output or use --verify")
    except (OSError, ValueError, KeyError, IndexError, struct.error, subprocess.CalledProcessError) as error:
        parser.exit(1, f"{args.source}: {error}\n")
