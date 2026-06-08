from __future__ import annotations

import html
import io
import re
import shutil
import struct
import subprocess
import tempfile
import tkinter as tk
import customtkinter as ctk
from dataclasses import dataclass
from pathlib import Path
from tkinter import filedialog, messagebox, ttk

from PIL import Image, ImageTk


DEFAULT_FNT = Path(__file__).with_name("FONT_PC.FNT")
DDS_MAGIC = b"DDS "
CHAR_MAP_OFFSET = 0x08D0
PRE_DDS_META_SIZE = 0x80
CONFIRMED_GAME_SAFE_TEXTURE_SIZE = 1024


def u32(data: bytes | bytearray, off: int) -> int:
    return struct.unpack_from("<I", data, off)[0]


def w32(data: bytearray, off: int, value: int) -> None:
    struct.pack_into("<I", data, off, value)


def i32(data: bytes | bytearray, off: int) -> int:
    return struct.unpack_from("<i", data, off)[0]


def wi32(data: bytearray, off: int, value: int) -> None:
    struct.pack_into("<i", data, off, value)


def f32(data: bytes | bytearray, off: int) -> float:
    return struct.unpack_from("<f", data, off)[0]


def parse_codepoint(value: str, fallback_char: str = "") -> int:
    value = value.strip()
    if value.upper().startswith("U+"):
        return int(value[2:], 16)
    if value.lower().startswith("0x"):
        return int(value, 16)
    if value.isdecimal():
        return int(value)
    if value:
        return ord(value[0])
    if fallback_char:
        return ord(fallback_char[0])
    raise ValueError("Enter a character or codepoint.")


def is_power_of_two(value: int) -> bool:
    return value > 0 and (value & (value - 1)) == 0


def next_power_of_two(value: int) -> int:
    if value <= 1:
        return 1
    return 1 << (value - 1).bit_length()


def full_mip_count(width: int, height: int) -> int:
    levels = 1
    while width > 1 or height > 1:
        width = max(1, width // 2)
        height = max(1, height // 2)
        levels += 1
    return levels


def fmt_num(value: float) -> str:
    return str(int(value)) if float(value).is_integer() else f"{value:g}"


@dataclass
class CharMapEntry:
    codepoint: int
    glyph_id: int
    offset: int

    @property
    def label(self) -> str:
        ch = chr(self.codepoint)
        return f"U+{self.codepoint:04X}  {ch!r}  -> glyph {self.glyph_id}"


@dataclass
class GlyphRect:
    glyph_id: int
    x: float
    y: float
    width: float
    height: float
    offset: int

    @property
    def box(self) -> tuple[int, int, int, int]:
        x = max(0, round(self.x))
        y = max(0, round(self.y))
        w = max(1, round(self.width))
        h = max(1, round(self.height))
        return x, y, x + w, y + h


@dataclass
class FntInfo:
    file_size: int
    main_end: int
    dds_prefix_end: int
    dds_offset: int
    dds_end: int
    footer_size: int
    glyph_count: int
    map_count_hint: int
    height: float
    base: float
    line_gap: float
    texture_size: tuple[int, int]
    texture_format: str
    mipmaps: int


class FntFile:
    """Parser/writer for the observed FONT_PC.FNT container."""

    GLYPH_RECT_OFFSET = 0x6C
    GLYPH_RECT_SIZE = 12

    def __init__(self, path: Path):
        self.path = path
        self.data = bytearray(path.read_bytes())
        self._parse()

    def _parse(self) -> None:
        self.main_end = u32(self.data, 0x00)
        self.dds_prefix_end = u32(self.data, 0x08)
        self.glyph_count = u32(self.data, 0x1C)
        self.map_count_hint = u32(self.data, 0x20)
        self.height = f32(self.data, 0x24)
        self.base = f32(self.data, 0x28)
        self.line_gap = f32(self.data, 0x2C)
        self.map_end_hint = u32(self.data, 0x18)
        self.char_map_offset = self._detect_char_map_offset()

        self.dds_offset = bytes(self.data).find(DDS_MAGIC)
        if self.dds_offset < 0:
            raise ValueError("DDS texture was not found in this FNT file.")
        self.dds_end = self.main_end
        if not (self.dds_offset < self.dds_end <= len(self.data)):
            raise ValueError("Invalid FNT DDS offsets.")

        dds = self.dds_bytes()
        width = u32(dds, 16)
        height = u32(dds, 12)
        mipmaps = u32(dds, 28)
        fmt = dds[84:88].decode("ascii", errors="replace").strip("\x00") or "RGBA"
        self.info = FntInfo(
            file_size=len(self.data),
            main_end=self.main_end,
            dds_prefix_end=self.dds_prefix_end,
            dds_offset=self.dds_offset,
            dds_end=self.dds_end,
            footer_size=len(self.data) - self.main_end,
            glyph_count=self.glyph_count,
            map_count_hint=self.map_count_hint,
            height=self.height,
            base=self.base,
            line_gap=self.line_gap,
            texture_size=(width, height),
            texture_format=fmt,
            mipmaps=mipmaps,
        )

    def dds_bytes(self) -> bytes:
        return bytes(self.data[self.dds_offset:self.dds_end])

    def texture_image(self) -> Image.Image:
        return Image.open(io.BytesIO(self.dds_bytes())).convert("RGBA")

    def export_png(self, path: Path) -> None:
        self.texture_image().save(path)

    def export_dds(self, path: Path) -> None:
        path.write_bytes(self.dds_bytes())

    def export_txt_character_table(self, path: Path) -> int:
        entries = sorted(self.char_map(), key=lambda entry: (entry.glyph_id, entry.codepoint))
        lines = []
        for entry in entries:
            rect = self.glyph_rect(entry.glyph_id)
            char_text = html.escape(chr(entry.codepoint), quote=True)
            lines.append(
                f'<Char="{char_text}" X="{fmt_num(rect.x)}" Y="{fmt_num(rect.y)}" Width="{fmt_num(rect.width)}">'
            )
        path.write_text("\n".join(lines) + "\n", encoding="utf-8")
        return len(lines)

    def import_txt_character_table(self, path: Path) -> tuple[int, int]:
        text = path.read_text(encoding="utf-8-sig")
        pattern = re.compile(
            r'<\s*Char\s*=\s*"(?P<char>(?:&quot;|&amp;|&lt;|&gt;|[^"])*)"\s+'
            r'X\s*=\s*"(?P<x>[^"]+)"\s+'
            r'Y\s*=\s*"(?P<y>[^"]+)"\s+'
            r'Width\s*=\s*"(?P<width>[^"]+)"\s*>',
            re.IGNORECASE,
        )
        records = list(pattern.finditer(text))
        if not records:
            raise ValueError('No character records found. Expected: <Char="A" X="2" Y="0" Width="35">')

        parsed_records: list[tuple[int, float, float, float]] = []
        for record in records:
            char_text = html.unescape(record.group("char"))
            if not char_text:
                raise ValueError("A Char attribute is empty.")
            cp = ord(char_text[0])
            if cp > 0xFFFF:
                raise ValueError(f"U+{cp:04X} is outside this file's 16-bit character table.")
            parsed_records.append(
                (
                    cp,
                    float(record.group("x")),
                    float(record.group("y")),
                    float(record.group("width")),
                )
            )

        imported = 0
        added = 0

        entries = self.char_map()
        codepoint_to_glyph = {entry.codepoint: entry.glyph_id for entry in entries}
        existing_pairs = [(entry.codepoint, entry.glyph_id) for entry in entries]
        next_glyph_id = max((entry.glyph_id for entry in entries), default=0) + 1
        added_pairs: list[tuple[int, int]] = []

        for cp, _, _, _ in parsed_records:
            if cp not in codepoint_to_glyph:
                codepoint_to_glyph[cp] = next_glyph_id
                added_pairs.append((cp, next_glyph_id))
                added += 1
                next_glyph_id += 1

        if added_pairs:
            self._ensure_glyph_metric_for_id(next_glyph_id - 1)
            self._rewrite_char_map(sorted(existing_pairs + added_pairs))

        for cp, x, y, width in parsed_records:
            glyph_id = codepoint_to_glyph[cp]
            self._write_glyph_rect_no_parse(glyph_id, x, y, width)
            imported += 1

        self._parse()
        return imported, added

    def char_map(self) -> list[CharMapEntry]:
        entries: list[CharMapEntry] = []
        # Observed table: sorted uint16 codepoint + uint16 glyph id.
        for off in range(self.char_map_offset, self.map_end_hint + 4, 4):
            cp, gid = struct.unpack_from("<HH", self.data, off)
            if cp == 0xFFFF:
                break
            entries.append(CharMapEntry(cp, gid, off))
        return entries

    def _entry_for_codepoint(self, codepoint: int) -> CharMapEntry | None:
        for entry in self.char_map():
            if entry.codepoint == codepoint:
                return entry
        return None

    def _detect_char_map_offset(self) -> int:
        table_hint = u32(self.data, 0x48) + 0x48
        if self._looks_like_char_map(table_hint):
            return table_hint
        hinted = self.map_end_hint - max(0, self.map_count_hint - 2) * 4
        if self._looks_like_char_map(hinted):
            return hinted
        fallback = min(CHAR_MAP_OFFSET, max(0, self.map_end_hint))
        if self._looks_like_char_map(fallback):
            return fallback
        best = fallback
        best_score = -1
        start = max(0x80, self.GLYPH_RECT_OFFSET)
        for off in range(start, self.map_end_hint + 1, 4):
            if not self._looks_like_char_map(off):
                continue
            entries = []
            prev = -1
            for pos in range(off, self.map_end_hint + 4, 4):
                cp, gid = struct.unpack_from("<HH", self.data, pos)
                entries.append((cp, gid))
                prev = cp
            cps = {cp for cp, _ in entries}
            score = len(entries)
            for required in (0x20, 0x21, 0x41, 0x61):
                if required in cps:
                    score += 1000
            if score > best_score:
                best = off
                best_score = score
        return best

    def _looks_like_char_map(self, off: int) -> bool:
        if off < 0 or off > self.map_end_hint or (off % 4) != 0:
            return False
        prev = -1
        count = 0
        has_common = False
        for pos in range(off, self.map_end_hint + 4, 4):
            cp, gid = struct.unpack_from("<HH", self.data, pos)
            if cp == 0xFFFF:
                break
            if cp < prev:
                return False
            if cp in (0x20, 0x21, 0x41, 0x61):
                has_common = True
            prev = cp
            count += 1
        return count >= 32 and has_common

    def glyph_slot(self, glyph_id: int) -> int:
        if glyph_id < 0 or glyph_id >= self.glyph_count:
            raise ValueError(f"Glyph id {glyph_id} is outside 0..{self.glyph_count - 1}.")
        return max(0, glyph_id - 1)

    def glyph_rect(self, glyph_id: int) -> GlyphRect:
        slot = self.glyph_slot(glyph_id)
        off = self.GLYPH_RECT_OFFSET + slot * self.GLYPH_RECT_SIZE
        x, y, width = struct.unpack_from("<fff", self.data, off)
        return GlyphRect(slot, x, y, width, self.height, off)

    def update_char_entry(self, entry_offset: int, codepoint: int, glyph_id: int) -> None:
        if not (0 <= codepoint <= 0xFFFF):
            raise ValueError("This FNT table stores 16-bit codepoints only.")
        if not (0 <= glyph_id < self.glyph_count):
            raise ValueError(f"Glyph id must be between 0 and {self.glyph_count - 1}.")
        struct.pack_into("<HH", self.data, entry_offset, codepoint, glyph_id)
        self._sort_char_map_in_place()
        self._parse()

    def update_glyph_rect(self, glyph_id: int, x: float, y: float, width: float) -> None:
        if not (0 <= glyph_id < self.glyph_count):
            raise ValueError(f"Glyph id must be between 0 and {self.glyph_count - 1}.")
        if width < 0:
            raise ValueError("Width cannot be negative.")
        self._write_glyph_rect_no_parse(glyph_id, x, y, width)
        self._parse()

    def _write_glyph_rect_no_parse(self, glyph_id: int, x: float, y: float, width: float) -> None:
        if not (0 <= glyph_id < self.glyph_count):
            raise ValueError(f"Glyph id must be between 0 and {self.glyph_count - 1}.")
        if width < 0:
            raise ValueError("Width cannot be negative.")
        off = self.GLYPH_RECT_OFFSET + self.glyph_slot(glyph_id) * self.GLYPH_RECT_SIZE
        struct.pack_into("<fff", self.data, off, x, y, width)

    def _sort_char_map_in_place(self) -> None:
        entries = self.char_map()
        raw = sorted((e.codepoint, e.glyph_id) for e in entries)
        for i, (cp, gid) in enumerate(raw):
            struct.pack_into("<HH", self.data, self.char_map_offset + i * 4, cp, gid)

    def glyph_image(self, glyph_id: int) -> tuple[Image.Image, GlyphRect]:
        image = self.texture_image()
        rect = self.glyph_rect(glyph_id)
        left, top, right, bottom = rect.box
        right = min(right, image.width)
        bottom = min(bottom, image.height)
        if right <= left or bottom <= top:
            blank = Image.new("RGBA", (max(1, round(rect.width)), max(1, round(rect.height))), (0, 0, 0, 0))
            return blank, rect
        return image.crop((left, top, right, bottom)), rect

    def add_char_mapping(self, text: str, glyph_id: int | None = None) -> int:
        chars = [c for c in text if c.strip() or c == " "]
        if not chars:
            raise ValueError("Type at least one UTF-8 character.")

        added_pairs: list[tuple[int, int]] = []
        entries = self.char_map()
        existing = {e.codepoint for e in entries}
        next_glyph_id = max((e.glyph_id for e in entries), default=0) + 1

        for ch in chars:
            cp = ord(ch)
            if cp > 0xFFFF:
                raise ValueError(f"U+{cp:04X} is outside this file's 16-bit character table.")
            if cp in existing:
                continue
            existing.add(cp)
            new_glyph_id = glyph_id if glyph_id is not None else next_glyph_id
            self._ensure_glyph_metric_for_id(new_glyph_id)
            added_pairs.append((cp, new_glyph_id))
            if glyph_id is None:
                next_glyph_id += 1

        if added_pairs:
            raw = sorted([(e.codepoint, e.glyph_id) for e in entries] + added_pairs)
            self._rewrite_char_map(raw)
        self._parse()
        return len(added_pairs)

    def _ensure_glyph_metric_for_id(self, glyph_id: int) -> None:
        if glyph_id < self.glyph_count:
            return
        needed_count = glyph_id + 1
        add_count = needed_count - self.glyph_count
        old_main_end = self.main_end
        insert_at = self.char_map_offset
        metric_data = b"".join(struct.pack("<fff", 0.0, 0.0, 0.0) for _ in range(add_count))
        self.data = self.data[:insert_at] + bytearray(metric_data) + self.data[insert_at:]
        delta = len(metric_data)
        self.glyph_count = needed_count
        self.map_end_hint += delta
        self.dds_prefix_end += delta
        self.main_end += delta
        self.char_map_offset += delta
        w32(self.data, 0x1C, self.glyph_count)
        w32(self.data, 0x18, self.map_end_hint)
        w32(self.data, 0x08, self.dds_prefix_end)
        w32(self.data, 0x00, self.main_end)
        w32(self.data, 0x48, self.char_map_offset - 0x48)
        self._adjust_footer_fixups(old_main_end, delta, insert_at)

    def _rewrite_char_map(self, raw: list[tuple[int, int]]) -> None:
        old_end = self.map_end_hint
        old_suffix_start = old_end + 4
        old_main_end = self.main_end
        new_map = bytearray()
        for cp, gid in raw:
            new_map.extend(struct.pack("<HH", cp, gid))
        new_end = self.char_map_offset + len(new_map) - 4
        delta = (new_end + 4) - old_suffix_start
        self.data = self.data[: self.char_map_offset] + new_map + self.data[old_suffix_start:]
        w32(self.data, 0x18, new_end)
        w32(self.data, 0x20, len(raw) + 1)
        w32(self.data, 0x08, self.dds_prefix_end + delta)
        w32(self.data, 0x00, self.main_end + delta)
        self._adjust_footer_fixups(old_main_end, delta, old_suffix_start)

    def replace_texture_from_png(
        self,
        png_path: Path,
        size: tuple[int, int] | None = None,
        mip_count: int | None = None,
        standard_caps: bool = False,
    ) -> tuple[int, int, str]:
        image = Image.open(png_path).convert("RGBA")
        if size is not None:
            width, height = size
            if not is_power_of_two(width):
                width = next_power_of_two(width)
            if not is_power_of_two(height):
                height = next_power_of_two(height)
            size = (width, height)
            image = image.resize(size, Image.Resampling.LANCZOS)
        target_mipmaps = max(1, mip_count) if mip_count is not None else full_mip_count(image.width, image.height)
        caps = 0x00401008 if standard_caps else 0x00001000
        dds, encoder_name = encode_dxt5_dds(image, target_mipmaps, caps)
        old_main_end = self.main_end
        old_dds_end = self.dds_end
        delta = len(dds) - (self.dds_end - self.dds_offset)
        self.data = self.data[: self.dds_offset] + bytearray(dds) + self.data[self.dds_end :]
        new_main_end = self.dds_offset + len(dds)
        w32(self.data, 0x00, new_main_end)
        self._update_texture_meta(image.width, image.height, target_mipmaps, len(dds))
        self._adjust_footer_fixups(old_main_end, delta, old_dds_end)
        self._parse()
        return image.size[0], image.size[1], encoder_name

    def replace_texture_from_dds(self, dds_path: Path) -> tuple[int, int, int]:
        dds = bytearray(dds_path.read_bytes())
        if dds[:4] != DDS_MAGIC:
            raise ValueError("Selected file is not a DDS texture.")
        width = u32(dds, 16)
        height = u32(dds, 12)
        mipmaps = max(1, u32(dds, 28))
        fourcc = bytes(dds[84:88])
        if fourcc != b"DXT5":
            raise ValueError(f"Expected DXT5 DDS, got {fourcc!r}.")

        expected_min = 128 + sum(
            ((max(1, width >> level) + 3) // 4) * ((max(1, height >> level) + 3) // 4) * 16
            for level in range(mipmaps)
        )
        if len(dds) < expected_min:
            raise ValueError(f"DDS file is truncated. Expected at least {expected_min} bytes.")

        old_main_end = self.main_end
        old_dds_end = self.dds_end
        delta = len(dds) - (self.dds_end - self.dds_offset)
        self.data = self.data[: self.dds_offset] + dds + self.data[self.dds_end :]
        new_main_end = self.dds_offset + len(dds)
        w32(self.data, 0x00, new_main_end)
        self._update_texture_meta(width, height, mipmaps, len(dds))
        self._adjust_footer_fixups(old_main_end, delta, old_dds_end)
        self._parse()
        return width, height, mipmaps

    def _update_texture_meta(self, width: int, height: int, mipmaps: int, dds_size: int) -> None:
        meta = self.dds_offset - PRE_DDS_META_SIZE
        if meta >= 0:
            w32(self.data, meta + 0x00, width)
            w32(self.data, meta + 0x04, height)
            w32(self.data, meta + 0x40, mipmaps)
            w32(self.data, meta + 0x44, dds_size)

    def _adjust_footer_fixups(self, old_footer_start: int, delta: int, insertion_start: int) -> None:
        if delta == 0:
            return
        new_footer_start = old_footer_start + delta
        if not (0 <= new_footer_start < len(self.data)):
            return
        # The first dword is a footer header/count. The rest are signed offsets
        # from their own address to fields elsewhere in the file.
        for off in range(new_footer_start + 4, len(self.data), 4):
            rel = i32(self.data, off)
            old_entry_off = off - delta
            old_target = old_entry_off + rel
            new_target = old_target + delta if old_target >= insertion_start else old_target
            wi32(self.data, off, new_target - off)

    def save_as(self, path: Path) -> None:
        path.write_bytes(self.data)


def make_mips(image: Image.Image, max_levels: int | None = None) -> list[Image.Image]:
    w, h = image.size
    levels = [image]
    while (max_levels is None or len(levels) < max_levels) and (w > 1 or h > 1):
        w = max(1, w // 2)
        h = max(1, h // 2)
        levels.append(levels[-1].resize((w, h), Image.Resampling.LANCZOS))
    return levels


def rgb565(color: tuple[int, int, int]) -> int:
    r, g, b = color
    return ((r & 0xF8) << 8) | ((g & 0xF8) << 3) | (b >> 3)


def unpack_rgb565(v: int) -> tuple[int, int, int]:
    r = ((v >> 11) & 31) * 255 // 31
    g = ((v >> 5) & 63) * 255 // 63
    b = (v & 31) * 255 // 31
    return r, g, b


def nearest_index(pixel: tuple[int, int, int], palette: list[tuple[int, int, int]]) -> int:
    best_i = 0
    best_d = 1 << 60
    for i, p in enumerate(palette):
        d = sum((pixel[j] - p[j]) ** 2 for j in range(3))
        if d < best_d:
            best_i, best_d = i, d
    return best_i


def encode_bc3_block(pixels: list[tuple[int, int, int, int]]) -> bytes:
    alphas = [p[3] for p in pixels]
    a0, a1 = max(alphas), min(alphas)
    if a0 == a1:
        alpha_palette = [a0, a1, a0, a0, a0, a0, a0, a0]
    else:
        alpha_palette = [a0, a1] + [((7 - i) * a0 + i * a1) // 7 for i in range(1, 7)]
    alpha_bits = 0
    for i, a in enumerate(alphas):
        idx = min(range(8), key=lambda n: abs(a - alpha_palette[n]))
        alpha_bits |= idx << (3 * i)

    rgbs = [p[:3] for p in pixels]
    c_min = min(rgbs, key=lambda c: c[0] + c[1] + c[2])
    c_max = max(rgbs, key=lambda c: c[0] + c[1] + c[2])
    c0, c1 = rgb565(c_max), rgb565(c_min)
    if c0 < c1:
        c0, c1 = c1, c0
    p0, p1 = unpack_rgb565(c0), unpack_rgb565(c1)
    palette = [
        p0,
        p1,
        tuple((2 * p0[i] + p1[i]) // 3 for i in range(3)),
        tuple((p0[i] + 2 * p1[i]) // 3 for i in range(3)),
    ]
    color_bits = 0
    for i, p in enumerate(rgbs):
        color_bits |= nearest_index(p, palette) << (2 * i)
    return bytes([a0, a1]) + alpha_bits.to_bytes(6, "little") + struct.pack("<HHI", c0, c1, color_bits)


def encode_dxt5_level(image: Image.Image) -> bytes:
    image = image.convert("RGBA")
    w, h = image.size
    extrema = image.getextrema()
    if all(channel[0] == channel[1] for channel in extrema):
        solid = image.getpixel((0, 0))
        block = encode_bc3_block([solid] * 16)
        return block * (((w + 3) // 4) * ((h + 3) // 4))
    px = image.load()
    out = bytearray()
    for y in range(0, h, 4):
        for x in range(0, w, 4):
            block = []
            for by in range(4):
                for bx in range(4):
                    block.append(px[min(x + bx, w - 1), min(y + by, h - 1)])
            out.extend(encode_bc3_block(block))
    return bytes(out)


def find_texconv() -> str | None:
    candidates = [
        Path(__file__).with_name("texconv.exe"),
        Path(__file__).with_name("tools") / "texconv.exe",
    ]
    for candidate in candidates:
        if candidate.exists():
            return str(candidate)
    return shutil.which("texconv") or shutil.which("texconv.exe")


def encode_dxt5_dds(image: Image.Image, mip_count: int | None = None, caps: int = 0x00001000) -> tuple[bytes, str]:
    texconv = find_texconv()
    if texconv is not None:
        try:
            return encode_dxt5_dds_texconv(image, texconv, mip_count, caps), "texconv"
        except Exception:
            pass
    return encode_dxt5_dds_with_mips(image, mip_count, caps), "built-in"


def encode_dxt5_dds_texconv(image: Image.Image, texconv: str, mip_count: int | None, caps: int) -> bytes:
    with tempfile.TemporaryDirectory(prefix="fnt_texconv_") as tmp:
        tmp_path = Path(tmp)
        png_path = tmp_path / "atlas.png"
        image.save(png_path)
        args = [
            texconv,
            "-nologo",
            "-y",
            "-f",
            "DXT5",
            "-m",
            str(max(1, mip_count or 1)),
            "-o",
            str(tmp_path),
            str(png_path),
        ]
        result = subprocess.run(args, cwd=tmp_path, capture_output=True, text=True, timeout=300)
        if result.returncode != 0:
            raise RuntimeError(result.stderr.strip() or result.stdout.strip() or "texconv failed")
        dds_path = tmp_path / "atlas.dds"
        dds = bytearray(dds_path.read_bytes())
        if dds[:4] != DDS_MAGIC:
            raise RuntimeError("texconv did not produce a DDS file.")
        w32(dds, 108, caps)
        return bytes(dds)


def encode_dxt5_dds_with_mips(image: Image.Image, mip_count: int | None = None, caps: int = 0x00001000) -> bytes:
    image = image.convert("RGBA")
    levels = make_mips(image, mip_count)
    w, h = image.size
    top_size = ((w + 3) // 4) * ((h + 3) // 4) * 16

    header = bytearray(128)
    header[:4] = DDS_MAGIC
    struct.pack_into("<I", header, 4, 124)
    struct.pack_into("<I", header, 8, 0x000A1007)
    struct.pack_into("<I", header, 12, h)
    struct.pack_into("<I", header, 16, w)
    struct.pack_into("<I", header, 20, top_size)
    struct.pack_into("<I", header, 24, 0)
    struct.pack_into("<I", header, 28, len(levels))
    struct.pack_into("<I", header, 76, 32)
    struct.pack_into("<I", header, 80, 0x00000004)
    header[84:88] = b"DXT5"
    struct.pack_into("<I", header, 108, caps)
    return bytes(header) + b"".join(encode_dxt5_level(level) for level in levels)


class FntEditor(ctk.CTk):
    def __init__(self) -> None:
        super().__init__()
        ctk.set_appearance_mode("dark")
        ctk.set_default_color_theme("blue")
        self.title("FNT Tool V5 - FONT_PC.FNT Editor")
        self.geometry("1280x780")
        self.minsize(1080, 680)
        self.fnt: FntFile | None = None
        self.preview: ImageTk.PhotoImage | None = None
        self.current_map_entries: list[CharMapEntry] = []
        self._build_ui()
        if DEFAULT_FNT.exists():
            self.load_fnt(DEFAULT_FNT)

    def _build_ui(self) -> None:
        self.grid_columnconfigure(0, weight=0)
        self.grid_columnconfigure(1, weight=1)
        self.grid_rowconfigure(0, weight=1)

        left = ctk.CTkScrollableFrame(self, width=360, corner_radius=0)
        left.grid(row=0, column=0, sticky="nsew", padx=(0, 1), pady=0)
        right = ctk.CTkFrame(self, corner_radius=0)
        right.grid(row=0, column=1, sticky="nsew", padx=0, pady=0)
        right.grid_rowconfigure(3, weight=1)
        right.grid_columnconfigure(0, weight=1)

        ctk.CTkLabel(left, text="FONT_PC.FNT", font=ctk.CTkFont(size=22, weight="bold")).pack(anchor="w", padx=14, pady=(16, 8))
        buttons = ctk.CTkFrame(left, fg_color="transparent")
        buttons.pack(fill="x", padx=14, pady=(0, 12))
        for i, (text, cmd) in enumerate([
            ("Open FNT", self.open_fnt),
            ("Save As", self.save_as),
            ("Export PNG", self.export_png),
            ("Import PNG as DXT5 DDS", self.import_png),
            ("Export DDS", self.export_dds),
            ("Import DDS", self.import_dds),
            ("Export TXT Table", self.export_txt_table),
            ("Import TXT Table", self.import_txt_table),
        ]):
            ctk.CTkButton(buttons, text=text, command=cmd, height=34).grid(row=i // 2, column=i % 2, sticky="ew", padx=4, pady=4)
        buttons.grid_columnconfigure((0, 1), weight=1)

        resize_box = self.make_card(left, "Import / Resize")
        self.width_var = tk.StringVar()
        self.height_var = tk.StringVar()
        self.mip_count_var = tk.StringVar()
        self.caps_mode_var = tk.StringVar(value="Original")
        self.add_field(resize_box, "Width", self.width_var, 0)
        self.add_field(resize_box, "Height", self.height_var, 1)
        self.add_field(resize_box, "Mip Count", self.mip_count_var, 2)
        ctk.CTkLabel(resize_box.inner, text="DDS Caps", text_color="#d1d5db").grid(row=3, column=0, sticky="w", pady=4)
        ctk.CTkOptionMenu(
            resize_box.inner,
            variable=self.caps_mode_var,
            values=["Original", "Standard Mipmap"],
            height=30,
        ).grid(row=3, column=1, sticky="ew", padx=(10, 0), pady=4)

        char_box = self.make_card(left, "Add Character Mapping")
        self.char_var = tk.StringVar()
        self.add_field(char_box, "UTF-8 text", self.char_var, 0)
        ctk.CTkLabel(
            char_box.inner,
            text="Each new character gets the next glyph ID automatically. The new glyph rectangle starts blank, then you can edit X/Y/Width after drawing it into the atlas.",
            wraplength=290,
            justify="left",
            text_color="#9ca3af",
        ).grid(row=1, column=0, columnspan=2, sticky="ew", pady=(8, 8))
        ctk.CTkButton(char_box.inner, text="Add Characters", command=self.add_mapping).grid(row=2, column=0, columnspan=2, sticky="ew")

        edit_box = self.make_card(left, "Selected Character")
        self.sel_codepoint_var = tk.StringVar()
        self.sel_char_var = tk.StringVar()
        self.sel_glyph_var = tk.StringVar()
        self.sel_x_var = tk.StringVar()
        self.sel_y_var = tk.StringVar()
        self.sel_width_var = tk.StringVar()
        fields = [
            ("Character", self.sel_char_var),
            ("Codepoint", self.sel_codepoint_var),
            ("Glyph id", self.sel_glyph_var),
            ("Atlas X", self.sel_x_var),
            ("Atlas Y", self.sel_y_var),
            ("Width", self.sel_width_var),
        ]
        for row, (label, var) in enumerate(fields):
            self.add_field(edit_box, label, var, row)
        ctk.CTkButton(edit_box.inner, text="Apply Selected Values", command=self.apply_selected_values).grid(row=len(fields), column=0, columnspan=2, sticky="ew", pady=(10, 0))

        info_box = self.make_card(left, "File Info")
        self.info_text = ctk.CTkTextbox(info_box.inner, height=150, wrap="word")
        self.info_text.grid(row=0, column=0, sticky="ew")

        preview_right = ctk.CTkFrame(right, fg_color="#1f2937", corner_radius=12)
        preview_right.grid(row=0, column=0, sticky="ew", padx=18, pady=(16, 12))
        preview_right.grid_columnconfigure(0, weight=1)
        ctk.CTkLabel(preview_right, text="Preview", font=ctk.CTkFont(size=16, weight="bold")).grid(row=0, column=0, sticky="w", padx=12, pady=(10, 4))
        self.canvas = tk.Canvas(preview_right, height=220, bg="#0f172a", highlightthickness=0)
        self.canvas.grid(row=1, column=0, sticky="ew", padx=12, pady=(0, 8))
        self.preview_label = ctk.CTkLabel(preview_right, text="Full atlas", text_color="#d1d5db", justify="left")
        self.preview_label.grid(row=2, column=0, sticky="w", padx=12, pady=(0, 8))
        ctk.CTkButton(preview_right, text="Show Full Atlas", command=self.draw_preview, width=140, height=30).grid(row=2, column=0, sticky="e", padx=12, pady=(0, 8))

        ctk.CTkLabel(right, text="Character Table", font=ctk.CTkFont(size=22, weight="bold")).grid(row=1, column=0, sticky="w", padx=18, pady=(0, 4))
        self.table_status = ctk.CTkLabel(right, text="", text_color="#9ca3af")
        self.table_status.grid(row=2, column=0, sticky="w", padx=18, pady=(0, 8))

        table_wrap = ctk.CTkFrame(right, fg_color="#0f172a", corner_radius=10)
        table_wrap.grid(row=3, column=0, sticky="nsew", padx=18, pady=(0, 12))
        table_wrap.grid_rowconfigure(0, weight=1)
        table_wrap.grid_columnconfigure(0, weight=1)

        tree_style = ttk.Style(self)
        tree_style.theme_use("clam")
        tree_style.configure("Treeview", background="#0f172a", fieldbackground="#0f172a", foreground="#e5e7eb", rowheight=28, borderwidth=0)
        tree_style.configure("Treeview.Heading", background="#1f2937", foreground="#f9fafb", relief="flat", font=("Segoe UI", 10, "bold"))
        tree_style.map("Treeview", background=[("selected", "#2563eb")], foreground=[("selected", "#ffffff")])
        self.char_table = ttk.Treeview(
            table_wrap,
            columns=("char", "codepoint", "glyph", "slot", "x", "y", "width", "height"),
            show="headings",
            selectmode="browse",
        )
        for col, text, width, anchor in [
            ("char", "Char", 70, "center"),
            ("codepoint", "Codepoint", 110, "w"),
            ("glyph", "Glyph", 70, "e"),
            ("slot", "Slot", 70, "e"),
            ("x", "X", 80, "e"),
            ("y", "Y", 80, "e"),
            ("width", "Width", 80, "e"),
            ("height", "Height", 80, "e"),
        ]:
            self.char_table.heading(col, text=text)
            self.char_table.column(col, width=width, anchor=anchor, stretch=col == "codepoint")
        scrollbar = ctk.CTkScrollbar(table_wrap, command=self.char_table.yview)
        self.char_table.configure(yscrollcommand=scrollbar.set)
        self.char_table.grid(row=0, column=0, sticky="nsew", padx=(10, 0), pady=10)
        scrollbar.grid(row=0, column=1, sticky="ns", padx=(4, 10), pady=10)
        self.char_table.bind("<<TreeviewSelect>>", self.on_table_select)

        self.status = tk.StringVar(value="Ready")
        ctk.CTkLabel(self, textvariable=self.status, anchor="w", height=28, fg_color="#0b1120", text_color="#d1d5db").grid(row=1, column=0, columnspan=2, sticky="ew")

    def make_card(self, parent: ctk.CTkBaseClass, title: str) -> ctk.CTkFrame:
        card = ctk.CTkFrame(parent, corner_radius=12, fg_color="#1f2937")
        card.pack(fill="x", padx=14, pady=(0, 12))
        ctk.CTkLabel(card, text=title, font=ctk.CTkFont(size=14, weight="bold")).pack(anchor="w", padx=12, pady=(10, 4))
        inner = ctk.CTkFrame(card, fg_color="transparent")
        inner.pack(fill="x", padx=12, pady=(0, 12))
        inner.grid_columnconfigure(1, weight=1)
        card.inner = inner  # type: ignore[attr-defined]
        return card

    def add_field(self, card: ctk.CTkFrame, label: str, var: tk.StringVar, row: int) -> None:
        ctk.CTkLabel(card.inner, text=label, text_color="#d1d5db").grid(row=row, column=0, sticky="w", pady=4)
        ctk.CTkEntry(card.inner, textvariable=var, height=30).grid(row=row, column=1, sticky="ew", padx=(10, 0), pady=4)

    def require_fnt(self) -> FntFile:
        if self.fnt is None:
            raise RuntimeError("Open a FNT file first.")
        return self.fnt

    def load_fnt(self, path: Path) -> None:
        self.fnt = FntFile(path)
        self.status.set(f"Loaded {path}")
        self.refresh()

    def refresh(self, redraw_preview: bool = True) -> None:
        fnt = self.require_fnt()
        info = fnt.info
        self.width_var.set(str(info.texture_size[0]))
        self.height_var.set(str(info.texture_size[1]))
        self.mip_count_var.set("Auto")
        lines = [
            f"Path: {fnt.path}",
            f"File size: {info.file_size}",
            f"Main end: 0x{info.main_end:X}",
            f"DDS offset: 0x{info.dds_offset:X}",
            f"DDS end: 0x{info.dds_end:X}",
            f"Footer size: {info.footer_size}",
            f"Glyph count: {info.glyph_count}",
            f"Map count hint: {info.map_count_hint}",
            f"Height/Base/Gap: {info.height:g} / {info.base:g} / {info.line_gap:g}",
            f"Texture: {info.texture_size[0]}x{info.texture_size[1]} {info.texture_format}",
            f"Mipmaps: {info.mipmaps}",
        ]
        self.info_text.delete("1.0", tk.END)
        self.info_text.insert(tk.END, "\n".join(lines))

        for item in self.char_table.get_children():
            self.char_table.delete(item)
        self.current_map_entries = fnt.char_map()
        for index, entry in enumerate(self.current_map_entries):
            rect = fnt.glyph_rect(entry.glyph_id)
            self.char_table.insert(
                "",
                "end",
                iid=str(index),
                values=(
                    chr(entry.codepoint),
                    f"U+{entry.codepoint:04X}",
                    entry.glyph_id,
                    rect.glyph_id,
                    f"{rect.x:g}",
                    f"{rect.y:g}",
                    f"{rect.width:g}",
                    f"{rect.height:g}",
                ),
            )
        self.table_status.configure(text=f"{len(self.current_map_entries)} mappings | {fnt.glyph_count} glyph records")
        if redraw_preview:
            self.draw_preview()

    def draw_preview(self) -> None:
        fnt = self.require_fnt()
        img = fnt.texture_image()
        self.update_idletasks()
        max_w = max(200, self.canvas.winfo_width() - 24)
        max_h = max(200, self.canvas.winfo_height() - 24)
        img.thumbnail((max_w, max_h), Image.Resampling.LANCZOS)
        self.preview = ImageTk.PhotoImage(img)
        self.canvas.delete("all")
        self.canvas.create_image(max_w // 2 + 12, max_h // 2 + 12, image=self.preview, anchor="center")
        self.preview_label.configure(text="Full atlas")

    def draw_glyph_preview(self, entry: CharMapEntry) -> None:
        fnt = self.require_fnt()
        img, rect = fnt.glyph_image(entry.glyph_id)
        scale = max(1, min(12, 420 // max(1, img.width), 260 // max(1, img.height)))
        if scale > 1:
            img = img.resize((img.width * scale, img.height * scale), Image.Resampling.NEAREST)
        self.preview = ImageTk.PhotoImage(img)
        self.canvas.delete("all")
        self.update_idletasks()
        x = max(12, self.canvas.winfo_width() // 2)
        y = max(12, self.canvas.winfo_height() // 2)
        self.canvas.create_image(x, y, image=self.preview, anchor="center")
        ch = chr(entry.codepoint)
        self.preview_label.configure(
            text=(
                f"{ch!r} U+{entry.codepoint:04X} -> glyph {entry.glyph_id}, slot {rect.glyph_id} | "
                f"x={rect.x:g}, y={rect.y:g}, w={rect.width:g}, h={rect.height:g}"
            )
        )

    def on_table_select(self, event: tk.Event) -> None:
        selection = self.char_table.selection()
        if not selection:
            return
        index = int(selection[0])
        if index >= len(self.current_map_entries):
            return
        try:
            entry = self.current_map_entries[index]
            self.populate_selected_editor(entry)
            self.draw_glyph_preview(entry)
        except Exception as exc:
            self.status.set(str(exc))

    def populate_selected_editor(self, entry: CharMapEntry) -> None:
        fnt = self.require_fnt()
        rect = fnt.glyph_rect(entry.glyph_id)
        self.sel_char_var.set(chr(entry.codepoint))
        self.sel_codepoint_var.set(f"U+{entry.codepoint:04X}")
        self.sel_glyph_var.set(str(entry.glyph_id))
        self.sel_x_var.set(f"{rect.x:g}")
        self.sel_y_var.set(f"{rect.y:g}")
        self.sel_width_var.set(f"{rect.width:g}")

    def selected_entry(self) -> CharMapEntry:
        selection = self.char_table.selection()
        if not selection:
            raise ValueError("Select a character first.")
        index = int(selection[0])
        if index >= len(self.current_map_entries):
            raise ValueError("Selected character is no longer valid.")
        return self.current_map_entries[index]

    def apply_selected_values(self) -> None:
        try:
            fnt = self.require_fnt()
            entry = self.selected_entry()
            codepoint = parse_codepoint(self.sel_codepoint_var.get(), self.sel_char_var.get())
            glyph_id = int(self.sel_glyph_var.get())
            x = float(self.sel_x_var.get())
            y = float(self.sel_y_var.get())
            width = float(self.sel_width_var.get())
            fnt.update_char_entry(entry.offset, codepoint, glyph_id)
            fnt.update_glyph_rect(glyph_id, x, y, width)
            self.refresh()
            for i, item in enumerate(self.current_map_entries):
                if item.codepoint == codepoint and item.glyph_id == glyph_id:
                    iid = str(i)
                    self.char_table.selection_set(iid)
                    self.char_table.focus(iid)
                    self.char_table.see(iid)
                    self.populate_selected_editor(item)
                    self.draw_glyph_preview(item)
                    break
            self.status.set("Updated selected character values.")
        except Exception as exc:
            messagebox.showerror("Apply failed", str(exc))

    def open_fnt(self) -> None:
        path = filedialog.askopenfilename(filetypes=[("FNT files", "*.fnt"), ("All files", "*.*")])
        if path:
            try:
                self.load_fnt(Path(path))
            except Exception as exc:
                messagebox.showerror("Open failed", str(exc))

    def save_as(self) -> None:
        try:
            fnt = self.require_fnt()
            path = filedialog.asksaveasfilename(defaultextension=".FNT", filetypes=[("FNT files", "*.FNT")])
            if path:
                fnt.save_as(Path(path))
                self.status.set(f"Saved {path}")
        except Exception as exc:
            messagebox.showerror("Save failed", str(exc))

    def export_png(self) -> None:
        try:
            fnt = self.require_fnt()
            path = filedialog.asksaveasfilename(defaultextension=".png", filetypes=[("PNG files", "*.png")])
            if path:
                fnt.export_png(Path(path))
                self.status.set(f"Exported PNG: {path}")
        except Exception as exc:
            messagebox.showerror("Export failed", str(exc))

    def export_dds(self) -> None:
        try:
            fnt = self.require_fnt()
            path = filedialog.asksaveasfilename(defaultextension=".dds", filetypes=[("DDS files", "*.dds")])
            if path:
                fnt.export_dds(Path(path))
                self.status.set(f"Exported DDS: {path}")
        except Exception as exc:
            messagebox.showerror("DDS export failed", str(exc))

    def import_dds(self) -> None:
        try:
            fnt = self.require_fnt()
            path = filedialog.askopenfilename(filetypes=[("DDS files", "*.dds"), ("All files", "*.*")])
            if path:
                dds_data = Path(path).read_bytes()
                if dds_data[:4] == DDS_MAGIC:
                    dds_width = u32(dds_data, 16)
                    dds_height = u32(dds_data, 12)
                    if not self.confirm_large_texture(dds_width, dds_height):
                        return
                width, height, mipmaps = fnt.replace_texture_from_dds(Path(path))
                self.refresh()
                self.status.set(f"Imported DDS directly: {width}x{height}, {mipmaps} mip(s).")
        except Exception as exc:
            messagebox.showerror("DDS import failed", str(exc))

    def export_txt_table(self) -> None:
        try:
            fnt = self.require_fnt()
            path = filedialog.asksaveasfilename(
                defaultextension=".txt",
                filetypes=[("TXT files", "*.txt"), ("All files", "*.*")],
            )
            if path:
                count = fnt.export_txt_character_table(Path(path))
                self.status.set(f"Exported {count} TXT character table record(s).")
        except Exception as exc:
            messagebox.showerror("TXT export failed", str(exc))

    def import_txt_table(self) -> None:
        try:
            fnt = self.require_fnt()
            path = filedialog.askopenfilename(filetypes=[("TXT files", "*.txt"), ("All files", "*.*")])
            if path:
                self.status.set("Importing TXT character table...")
                self.update_idletasks()
                imported, added = fnt.import_txt_character_table(Path(path))
                self.refresh(redraw_preview=False)
                self.status.set(f"Imported {imported} TXT record(s), added {added} new character(s).")
        except Exception as exc:
            messagebox.showerror("TXT import failed", str(exc))

    def import_png(self) -> None:
        try:
            fnt = self.require_fnt()
            path = filedialog.askopenfilename(filetypes=[("PNG files", "*.png"), ("All files", "*.*")])
            if not path:
                return
            width = int(self.width_var.get())
            height = int(self.height_var.get())
            mip_text = self.mip_count_var.get().strip()
            mip_count = None if not mip_text or mip_text.lower() == "auto" else int(mip_text)
            if width <= 0 or height <= 0:
                raise ValueError("Width and height must be positive.")
            if mip_count is not None and mip_count <= 0:
                raise ValueError("Mip count must be positive.")
            if not self.confirm_large_texture(width, height):
                return
            standard_caps = self.caps_mode_var.get() == "Standard Mipmap"
            self.status.set("Encoding PNG to DXT5 DDS with mipmaps...")
            self.update_idletasks()
            final_width, final_height, encoder_name = fnt.replace_texture_from_png(
                Path(path),
                (width, height),
                mip_count=mip_count,
                standard_caps=standard_caps,
            )
            self.refresh()
            if (final_width, final_height) != (width, height):
                self.status.set(
                    f"Imported via {encoder_name}; rebuilt as {final_width}x{final_height} for power-of-two sizing."
                )
            else:
                self.status.set(f"Imported PNG via {encoder_name}; mip count is {fnt.info.mipmaps}.")
        except Exception as exc:
            messagebox.showerror("Import failed", str(exc))

    def confirm_large_texture(self, width: int, height: int) -> bool:
        if width <= CONFIRMED_GAME_SAFE_TEXTURE_SIZE and height <= CONFIRMED_GAME_SAFE_TEXTURE_SIZE:
            return True
        return messagebox.askyesno(
            "Texture size warning",
            (
                f"{width}x{height} is above the confirmed game-safe limit of "
                f"{CONFIRMED_GAME_SAFE_TEXTURE_SIZE}x{CONFIRMED_GAME_SAFE_TEXTURE_SIZE}.\n\n"
                "Diagnostics showed 1024 works but 2048 crashes in-game. "
                "Create this file anyway for testing?"
            ),
        )

    def add_mapping(self) -> None:
        try:
            fnt = self.require_fnt()
            added = fnt.add_char_mapping(self.char_var.get())
            self.refresh()
            self.status.set(f"Added {added} character(s) with automatic next-sequence glyph IDs.")
        except Exception as exc:
            messagebox.showerror("Add mapping failed", str(exc))


if __name__ == "__main__":
    FntEditor().mainloop()
