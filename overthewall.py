#!/usr/bin/env python3
"""
overthewall - convert WGZSkins (.lolgezi) custom skins into .fantome mods.
"""
from __future__ import annotations

import argparse
import gzip
import io
import json
import logging
import os
import re
import struct
import sys
import zipfile
from collections import Counter
from dataclasses import dataclass
from typing import Optional, Tuple, List, Dict, Set

import zstandard as zstd
import xxhash

try:
    from PIL import Image
except ImportError:
    Image = None

# --- Constants ---
WGZ_MAGIC = b"WGZSkins"
ZSTD_MAGIC = b"\x28\xb5\x2f\xfd"
JPEG_MAGIC = b"\xff\xd8\xff"

WAD_HEADER_SIZE = 268
WAD_TOC_START = 272
WAD_CHUNK_ENTRY_SIZE = 32

KNOWN_LOCALES = {
    "en_US", "en_GB", "en_AU", "en_PH", "en_SG", "ja_JP", "ko_KR", "zh_CN",
    "zh_TW", "zh_MY", "es_ES", "es_MX", "es_AR", "fr_FR", "de_DE", "it_IT",
    "pl_PL", "ro_RO", "el_GR", "pt_BR", "hu_HU", "ru_RU", "tr_TR", "cs_CZ",
    "th_TH", "vi_VN", "id_ID",
}

_SKINS_RE = re.compile(rb"Characters/([A-Za-z0-9]+)/Skins")
_ROOTBIN_RE = re.compile(rb"Characters/([A-Za-z0-9]+)/\1\.bin")
_BANK_RE = re.compile(rb"ASSETS/Sounds/[ -~]+?\.(?:bnk|wpk)", re.IGNORECASE)
_VO_LOCALE_RE = re.compile(r"/VO/([A-Za-z]{2}_[A-Za-z]{2})/", re.IGNORECASE)
_ASSET_REF_RE = re.compile(rb"ASSETS/[ -~]+?\.(?:dds|tex|skn|skl|anm|bnk|wpk|scb|sco)", re.IGNORECASE)
_CROSS_REF_RE = re.compile(rb"ASSETS/Characters/([A-Za-z0-9]+)/[ -~]+?\.(?:tex|dds|scb|sco)", re.IGNORECASE)
_SKIN_SEG_RE = re.compile(r"/Skins/([^/]+)/", re.IGNORECASE)

logger = logging.getLogger("overthewall")


def xxh64(text: str) -> int:
    """League hashes WAD paths as xxh64 of the lowercased path (seed 0)."""
    return xxhash.xxh64(text.lower().encode("utf-8"), seed=0).intdigest()


@dataclass
class Chunk:
    """Represents a single entry in a League WAD file."""
    path_hash: int
    raw: bytes
    csize: int
    usize: int
    ctype: int
    checksum: int


# --- Container Parsing ---
def read_frames(data: bytes) -> List[bytes]:
    """Decompress every top-level zstd frame in a WGZSkins payload."""
    dctx = zstd.ZstdDecompressor()
    frames: List[bytes] = []
    pos = data.find(ZSTD_MAGIC, 64)
    
    if pos < 0:
        raise ValueError("No zstd frames found in container")
        
    while 0 <= pos < len(data):
        dobj = dctx.decompressobj(read_across_frames=False)
        out = dobj.decompress(data[pos:])
        consumed = (len(data) - pos) - len(dobj.unused_data)
        frames.append(out)
        pos += consumed
        if pos < len(data) and data[pos:pos + 4] != ZSTD_MAGIC:
            pos = data.find(ZSTD_MAGIC, pos)
            
    return frames


def looks_like_wad(buf: bytes) -> bool:
    """Detect a League WAD v3 by its table structure."""
    if len(buf) < WAD_TOC_START:
        return False
    count = struct.unpack_from("<I", buf, WAD_HEADER_SIZE)[0]
    if not (0 < count < 500_000) or WAD_TOC_START + count * WAD_CHUNK_ENTRY_SIZE > len(buf):
        return False
    data_start = WAD_TOC_START + count * WAD_CHUNK_ENTRY_SIZE
    return min(
        struct.unpack_from("<QIII", buf, WAD_TOC_START + i * WAD_CHUNK_ENTRY_SIZE)[1] 
        for i in range(count)
    ) >= data_start


def extract_wgz_payload(src_path: str) -> Tuple[bytes, Optional[bytes]]:
    """Extracts WAD and Preview bytes from a WGZSkins file."""
    with open(src_path, "rb") as f:
        data = f.read()

    if data[:8] != WGZ_MAGIC:
        raise ValueError(f"{src_path}: not a valid WGZSkins (.lolgezi) file")

    frames = read_frames(data)
    wad = next((f for f in frames if looks_like_wad(f)), None)
    
    if wad is None:
        raise ValueError("No WAD-structured frame found in container")
        
    preview = next((f for f in frames if f[:3] == JPEG_MAGIC), None)
    logger.debug(f"Container: {len(data)/1e6:.1f}MB, {len(frames)} frames. WAD: {len(wad)/1e6:.1f}MB.")
    
    return wad, preview


# --- WAD Chunk Management ---
def read_chunks(wad: bytes) -> List[Chunk]:
    """Parse chunks from a raw WAD byte sequence."""
    count = struct.unpack_from("<I", wad, WAD_HEADER_SIZE)[0]
    chunks = []
    for i in range(count):
        base = WAD_TOC_START + i * WAD_CHUNK_ENTRY_SIZE
        path_hash, off, csize, usize = struct.unpack_from("<QIII", wad, base)
        ctype = wad[base + 20] & 0x0F
        checksum = struct.unpack_from("<Q", wad, base + 24)[0]
        chunks.append(Chunk(path_hash, bytes(wad[off:off + csize]), csize, usize, ctype, checksum))
    return chunks


def decompress_chunk(chunk: Chunk, dctx: zstd.ZstdDecompressor) -> bytes:
    """Inflate one chunk based on its compression type."""
    if chunk.ctype == 0:
        return chunk.raw
    if chunk.ctype == 1:
        return gzip.decompress(chunk.raw)
    
    across = chunk.ctype == 4
    return dctx.decompressobj(read_across_frames=across).decompress(chunk.raw)


def validate_chunks(chunks: List[Chunk]) -> Tuple[int, int, List[int]]:
    """Validates chunks by verifying decompressed sizes."""
    dctx = zstd.ZstdDecompressor()
    valid = 0
    failed: List[int] = []
    for c in chunks:
        try:
            if len(decompress_chunk(c, dctx)) == c.usize:
                valid += 1
            else:
                failed.append(c.path_hash)
        except Exception:
            failed.append(c.path_hash)
    return valid, len(chunks), failed


def build_wad(chunks: List[Chunk]) -> bytes:
    """Reassemble a valid WAD v3.3 from a list of chunks."""
    n = len(chunks)
    data_start = WAD_TOC_START + n * WAD_CHUNK_ENTRY_SIZE
    head = bytearray(data_start)
    body = bytearray()
    
    head[0:2] = b"RW"
    head[2:4] = b"\x03\x03" # v3.3
    struct.pack_into("<I", head, WAD_HEADER_SIZE, n)
    
    for i, c in enumerate(chunks):
        base = WAD_TOC_START + i * WAD_CHUNK_ENTRY_SIZE
        struct.pack_into("<QIII", head, base, c.path_hash, len(body) + data_start, c.csize, c.usize)
        head[base + 20] = c.ctype
        head[base + 21] = 0
        struct.pack_into("<Q", head, base + 24, c.checksum)
        body += c.raw
        
    return bytes(head) + bytes(body)


# --- Analysis & Logic ---
def iter_decompressed(chunks: List[Chunk], dctx: zstd.ZstdDecompressor):
    for c in chunks:
        try:
            yield decompress_chunk(c, dctx)
        except Exception:
            continue


def detect_champion(chunks: List[Chunk]) -> Tuple[str, Counter]:
    """Majority vote over character references to determine champion."""
    dctx = zstd.ZstdDecompressor()
    votes: Counter[str] = Counter()
    case_for: Dict[str, str] = {}
    
    for d in iter_decompressed(chunks, dctx):
        if d[:4] != b"PROP":
            for m in _SKINS_RE.findall(d):
                name = m.decode()
                votes[name.lower()] += 1
                case_for.setdefault(name.lower(), name)
            continue
            
        for m in _ROOTBIN_RE.findall(d):
            name = m.decode()
            votes[name.lower()] += 2 
            case_for[name.lower()] = name
        for m in _SKINS_RE.findall(d):
            name = m.decode()
            votes[name.lower()] += 1
            case_for.setdefault(name.lower(), name)
            
    if not votes:
        raise ValueError("Could not detect champion from bins")
        
    champ = votes.most_common(1)[0][0]
    return case_for.get(champ, champ.capitalize()), votes


def detect_locale_banks(chunks: List[Chunk]) -> Tuple[Dict[str, Set[int]], List[Tuple[str, str]]]:
    """Group VO banks by their locale hashes."""
    dctx = zstd.ZstdDecompressor()
    present = {c.path_hash for c in chunks}
    by_locale: Dict[str, Set[int]] = {}
    banks: Set[Tuple[str, str]] = set()
    
    for d in iter_decompressed(chunks, dctx):
        if d[:4] != b"PROP":
            continue
        for raw_path in _BANK_RE.findall(d):
            path = raw_path.decode("latin1")
            m = _VO_LOCALE_RE.search(path)
            if not m:
                continue
            locale = m.group(1)
            canon = next((l for l in KNOWN_LOCALES if l.lower() == locale.lower()), locale)
            h = xxh64(path)
            if h in present:
                by_locale.setdefault(canon, set()).add(h)
                banks.add((canon, path))
                
    return by_locale, sorted(banks)


def get_cross_champion_refs(chunks: List[Chunk], host: str) -> Tuple[Set[str], Counter, int]:
    """Find texture/particle refs that point into ANOTHER champion's WAD."""
    dctx = zstd.ZstdDecompressor()
    present = {c.path_hash for c in chunks}
    refs: Set[str] = set()
    
    for d in iter_decompressed(chunks, dctx):
        if d[:4] != b"PROP":
            continue
        for m in _CROSS_REF_RE.finditer(d):
            champ = m.group(1).decode()
            if champ.lower() == host.lower():
                continue
            refs.add(m.group(0).decode("latin1"))
            
    by_source = Counter(r.split("/")[2] for r in refs)
    n_bundled = sum(1 for r in refs if xxh64(r) in present)
    return refs, by_source, n_bundled


def apply_cross_champion_fix(chunks: List[Chunk], host: str) -> Tuple[List[Chunk], Dict]:
    """Localize cross-champion textures to host-local paths."""
    try:
        import tempfile
        from pyritofile import BIN
    except ImportError:
        raise RuntimeError("The --fix-cross-champion flag requires pyRitoFile (pip install pyRitoFile)")

    refs, by_source, _ = get_cross_champion_refs(chunks, host)
    present = {c.path_hash for c in chunks}
    
    def localize_path(old: str) -> str:
        after = old[len("ASSETS/Characters/"):]
        return f"ASSETS/Characters/{host}/xport/" + after.replace("/", "_")

    mapping = {r: localize_path(r) for r in refs if xxh64(r) in present}
    stats = {"refs": len(refs), "mapped": len(mapping), "rewritten": 0, "aliased": 0, "by_source": by_source}
    
    if not mapping:
        return chunks, stats

    cctx = zstd.ZstdCompressor(level=19)
    dctx = zstd.ZstdDecompressor()
    encoded = {k.encode("latin1") for k in mapping}
    out: List[Chunk] = []

    def replace_strings(field, cnt):
        data = getattr(field, "data", None)
        if isinstance(data, str) and data in mapping:
            field.data = mapping[data]
            cnt[0] += 1
        elif isinstance(data, list):
            for i, it in enumerate(data):
                if isinstance(it, str) and it in mapping:
                    data[i] = mapping[it]
                    cnt[0] += 1
                else:
                    replace_strings(it, cnt)
        elif isinstance(data, dict):
            for k, v in list(data.items()):
                if isinstance(v, str) and v in mapping:
                    data[k] = mapping[v]
                    cnt[0] += 1
                else:
                    replace_strings(v, cnt)

    for c in chunks:
        try:
            d = decompress_chunk(c, dctx)
        except Exception:
            out.append(c)
            continue
            
        if d[:4] != b"PROP" or not any(k in d for k in encoded):
            out.append(c)
            continue
            
        with tempfile.NamedTemporaryFile(suffix=".bin", delete=False) as tf:
            tf.write(d)
            inp = tf.name
            
        b = BIN()
        b.read(inp)
        os.unlink(inp)
        
        cnt = [0]
        for e in b.entries:
            for f in e.data:
                replace_strings(f, cnt)
                
        if cnt[0] == 0:
            out.append(c)
            continue
            
        with tempfile.NamedTemporaryFile(suffix=".bin", delete=False) as tf:
            outp = tf.name
            
        b.write(outp)
        with open(outp, "rb") as nd_file:
            nd = nd_file.read()
        os.unlink(outp)
        
        comp = cctx.compress(nd)
        out.append(Chunk(c.path_hash, comp, len(comp), len(nd), 3, xxhash.xxh3_64(comp).intdigest()))
        stats["rewritten"] += cnt[0]

    by_hash = {c.path_hash: c for c in chunks}
    have = {c.path_hash for c in out}
    for old, new in mapping.items():
        oc = by_hash.get(xxh64(old))
        nh = xxh64(new)
        if oc and nh not in have:
            out.append(Chunk(nh, oc.raw, oc.csize, oc.usize, oc.ctype, oc.checksum))
            have.add(nh)
            stats["aliased"] += 1
            
    return out, stats


# --- Packaging ---
def sanitize_filename(stem: str, fallback: str) -> str:
    cleaned = re.sub(r"[^A-Za-z0-9._-]+", "_", stem).strip("._-")
    return re.sub(r"_+", "_", cleaned) or fallback


def package_fantome(out_path: str, wads: Dict[str, bytes], info: dict, preview: Optional[bytes]):
    with zipfile.ZipFile(out_path, "w") as z:
        z.writestr("META/info.json", json.dumps(info, ensure_ascii=False, indent=2))
        
        if preview is not None and Image is not None:
            buf = io.BytesIO()
            try:
                Image.open(io.BytesIO(preview)).convert("RGB").save(buf, "PNG")
                z.writestr("META/image.png", buf.getvalue())
            except Exception as e:
                logger.debug(f"Failed to encode preview image: {e}")

        for wad_name, wad_bytes in wads.items():
            z.writestr(f"WAD/{wad_name}", wad_bytes, zipfile.ZIP_STORED)


# --- Driver ---
def process_skin(src_path: str, out_dir: str, args: argparse.Namespace) -> str:
    wad_bytes, preview_bytes = extract_wgz_payload(src_path)
    if args.no_preview:
        preview_bytes = None

    chunks = read_chunks(wad_bytes)
    
    valid, total, _ = validate_chunks(chunks)
    champ, votes = detect_champion(chunks)
    logger.info(f"Champion: {champ} | Chunks: {valid}/{total} valid")

    xrefs, xsrc, xbundled = get_cross_champion_refs(chunks, champ)
    if xrefs:
        if args.fix_cross_champion:
            chunks, st = apply_cross_champion_fix(chunks, champ)
            logger.info(f"Fixed cross-champion: localized {st['mapped']} textures, rewrote {st['rewritten']} refs.")
        else:
            logger.warning(f"Detected {len(xrefs)} cross-champion VFX refs (White-box risk). Run with --fix-cross-champion to resolve.")

    locale_hashes: Dict[str, Set[int]] = {}
    if not args.no_split_vo:
        locale_hashes, banks = detect_locale_banks(chunks)

    all_locale_hashes = set().union(*locale_hashes.values()) if locale_hashes else set()
    wads: Dict[str, bytes] = {}
    
    main_chunks = [c for c in chunks if c.path_hash not in all_locale_hashes]
    wads[f"{champ}.wad.client"] = build_wad(main_chunks)
    
    for locale, hashes in locale_hashes.items():
        loc_chunks = [c for c in chunks if c.path_hash in hashes]
        wads[f"{champ}.{locale}.wad.client"] = build_wad(loc_chunks)
        logger.info(f"Generated locale WAD: {champ}.{locale}.wad.client ({len(loc_chunks)} banks)")

    stem = sanitize_filename(os.path.splitext(os.path.basename(src_path))[0], champ)
    out_name = f"{args.name or stem}.fantome"
    out_path = os.path.join(out_dir, out_name)

    info = {
        "Name": args.name or f"{champ} ({stem})",
        "Author": args.author or "lolgezi/WGZSkins import",
        "Version": "1.0.0",
        "Description": f"Converted from {os.path.basename(src_path)}. Champion={champ}.",
    }
    
    os.makedirs(out_dir, exist_ok=True)
    package_fantome(out_path, wads, info, preview_bytes)
    
    size_mb = os.path.getsize(out_path) / 1e6
    logger.info(f"Successfully created: {out_path} ({size_mb:.1f} MB)")
    
    return out_path


def setup_logger(quiet: bool, verbose: bool):
    level = logging.WARNING if quiet else (logging.DEBUG if verbose else logging.INFO)
    logging.basicConfig(level=level, format='%(levelname)s: %(message)s')


def gather_inputs(paths: List[str]) -> List[str]:
    files = []
    for p in paths:
        if os.path.isdir(p):
            files.extend(os.path.join(p, f) for f in sorted(os.listdir(p)) if f.lower().endswith(".lolgezi"))
        else:
            files.append(p)
    return files


def main(argv=None):
    ap = argparse.ArgumentParser(description="Convert WGZSkins (.lolgezi) custom skins to .fantome mods.")
    ap.add_argument("inputs", nargs="+", help=".lolgezi file(s), or a folder to batch-convert")
    ap.add_argument("-o", "--output-dir", default=".", help="Output directory")
    ap.add_argument("--name", help="Override mod name / output filename")
    ap.add_argument("--author", help="Set the mod author in info.json")
    ap.add_argument("--no-split-vo", action="store_true", help="Keep voice banks in the champion wad")
    ap.add_argument("--no-preview", action="store_true", help="Skip embedding the splash preview")
    ap.add_argument("--fix-cross-champion", action="store_true", help="Localize particle textures to fix white-box VFX")
    ap.add_argument("-v", "--verbose", action="store_true", help="Enable verbose diagnostics")
    ap.add_argument("-q", "--quiet", action="store_true", help="Suppress console output")
    
    args = ap.parse_args(argv)
    setup_logger(args.quiet, args.verbose)

    files = gather_inputs(args.inputs)
    if not files:
        ap.error("No .lolgezi inputs found")

    successful = 0
    for file_path in files:
        logger.info(f"Processing: {os.path.basename(file_path)}")
        try:
            process_skin(file_path, args.output_dir, args)
            successful += 1
        except Exception as e:
            logger.error(f"Failed to process {file_path}: {e}", exc_info=args.verbose)
            
    logger.info(f"Done: {successful}/{len(files)} converted.")
    return 0 if successful == len(files) else 1


if __name__ == "__main__":
    sys.exit(main())