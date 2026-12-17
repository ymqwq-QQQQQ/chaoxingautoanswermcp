"""Decoder for Chaoxing's font-cxsecret obfuscation.

Chaoxing work/exam pages embed a subset font (Source Han Sans / Noto Sans SC
glyph outlines) whose cmap maps commonplace-looking "garbled" code points to
the real glyphs.  The HTML text therefore looks like 《梦砽笔谈》 while the
browser renders 《梦溪笔谈》.  We rebuild the mapping offline by rasterising each
glyph of the embedded font and matching it against a reference Noto Sans SC
font that ships with Windows.  Results are cached on disk.
"""

from __future__ import annotations

import base64
import hashlib
import io
import logging
import re
import time
from pathlib import Path

log = logging.getLogger("chaoxing-mcp.font")

_EMBED_RE = re.compile(
    r"font-cxsecret';src:url\('data:application/font-ttf;charset=utf-8;base64,([^']+)'\)"
)
_SIZE = 120
_REF_CACHE_VERSION = 3


def _crop_resize(arr, out: int):
    import numpy as np
    from PIL import Image

    ys, xs = np.nonzero(arr > 40)
    if len(xs) == 0:
        return None
    crop = arr[ys.min():ys.max() + 1, xs.min():xs.max() + 1]
    return np.asarray(Image.fromarray(crop).resize((out, out), Image.BILINEAR), dtype=np.float32) / 255.0


def _render(font, ch: str, out: int):
    import numpy as np
    from PIL import Image, ImageDraw

    cell = _SIZE + 60
    im = Image.new("L", (cell, cell), 0)
    ImageDraw.Draw(im).text((cell // 2, cell // 2), ch, font=font, fill=255, anchor="mm")
    return _crop_resize(np.asarray(im), out)


def _valid_candidate(cp: int) -> bool:
    if cp < 0x20 or cp == 0x7F:
        return False
    # Only real, printable characters: ASCII, CJK punctuation, CJK ideographs,
    # full-width forms.  Excluding radicals/compatibility/combining marks stops
    # "一" from matching as a combining macron and "生" as the Kangxi radical.
    if 0x20 <= cp <= 0x7E:
        return True
    if 0x4E00 <= cp <= 0x9FFF:
        return True
    if 0x3000 <= cp <= 0x303F:
        return True
    if 0xFF00 <= cp <= 0xFFEF:
        return True
    return False


class FontDecoder:
    def __init__(self, ref_candidates: tuple[str, ...], cache_dir: Path, enabled: bool = True):
        self.ref_candidates = list(ref_candidates)
        self.cache_dir = Path(cache_dir)
        self.enabled = enabled
        self._ref_path: str | None = None
        self._chars: list[str] | None = None
        self._R32 = None
        self._mapping_cache: dict[str, dict[str, str]] = {}

    # -- reference font -------------------------------------------------
    def _find_ref(self) -> str | None:
        if self._ref_path:
            return self._ref_path
        for cand in self.ref_candidates:
            if Path(cand).is_file():
                self._ref_path = cand
                return cand
        log.warning("no reference CJK font found; font decoding disabled")
        return None

    def _load_ref(self):
        import numpy as np
        from PIL import ImageFont

        if self._chars is not None and self._R32 is not None:
            return self._chars, self._R32
        ref = self._find_ref()
        if not ref:
            return None, None
        stat = Path(ref).stat()
        key = hashlib.sha256(f"{ref}|{stat.st_size}|{int(stat.st_mtime)}|{_SIZE}|v{_REF_CACHE_VERSION}".encode()).hexdigest()[:16]
        self.cache_dir.mkdir(parents=True, exist_ok=True)
        cache = self.cache_dir / f"font_ref_{key}.npz"
        if cache.is_file():
            try:
                data = np.load(cache, allow_pickle=False)
                self._chars = [str(c) for c in data["chars"].tolist()]
                self._R32 = data["R32"].astype(np.float32)
                return self._chars, self._R32
            except Exception as exc:  # corrupt cache -> rebuild
                log.warning("font reference cache unreadable (%s), rebuilding", exc)
        from fontTools.ttLib import TTFont

        t0 = time.time()
        cmap = TTFont(ref, fontNumber=0).getBestCmap()
        font = ImageFont.truetype(ref, _SIZE, index=0)
        arrs, chars = [], []
        for cp in cmap:
            if not _valid_candidate(cp):
                continue
            ch = chr(cp)
            g = _render(font, ch, 32)
            if g is not None:
                arrs.append(g.reshape(-1))
                chars.append(ch)
        self._chars = chars
        self._R32 = np.stack(arrs).astype(np.float32)
        try:
            np.savez_compressed(cache, chars=np.array(chars), R32=self._R32)
        except OSError:
            pass
        log.info("font reference built: %d glyphs in %.1fs", len(chars), time.time() - t0)
        return self._chars, self._R32

    # -- decoding -------------------------------------------------------
    def _map_font(self, font_bytes: bytes) -> dict[str, str]:
        import numpy as np
        from PIL import ImageFont
        from fontTools.ttLib import TTFont

        font_raw = hashlib.sha256(font_bytes).hexdigest()[:20]
        font_key = hashlib.sha256(f"{font_raw}|v{_REF_CACHE_VERSION}".encode()).hexdigest()[:20]
        if font_key in self._mapping_cache:
            return self._mapping_cache[font_key]
        disk = self.cache_dir / f"glyph_map_{font_key}.json"
        if disk.is_file():
            try:
                import json
                mapping = json.loads(disk.read_text(encoding="utf-8"))
                self._mapping_cache[font_key] = mapping
                return mapping
            except Exception:
                pass
        chars, R32 = self._load_ref()
        if chars is None:
            return {}
        t0 = time.time()
        tt = TTFont(io.BytesIO(font_bytes))
        cmap = tt.getBestCmap()
        sf = ImageFont.truetype(io.BytesIO(font_bytes), _SIZE)
        ref_font = ImageFont.truetype(self._ref_path, _SIZE)
        Rb = (R32 > 0.4).astype(np.float32)
        Rsum = Rb.sum(1)
        hi: dict[str, object] = {}
        mapping: dict[str, str] = {}
        for cp in cmap:
            oc = chr(cp)
            g32 = _render(sf, oc, 32)
            if g32 is None:
                continue
            gb = (g32.reshape(-1) > 0.4).astype(np.float32)
            inter = Rb @ gb
            iou = inter / np.maximum(Rsum + gb.sum() - inter, 1)
            top = np.argsort(iou)[-12:][::-1]
            g64 = _render(sf, oc, 64)
            best, best_s = oc, -1.0
            for idx in top:
                ch = chars[idx]
                if ch not in hi:
                    hi[ch] = _render(ref_font, ch, 64)
                h = hi[ch]
                if h is None:
                    continue
                A = g64 > 0.35
                B = h > 0.35
                s = float((A & B).sum() / max(1, (A | B).sum()))
                s += 0.05 * float((g64.ravel() @ h.ravel()) / max(1e-6, np.linalg.norm(g64) * np.linalg.norm(h)))
                if s > best_s:
                    best_s, best = s, ch
            mapping[oc] = best
        try:
            import json
            disk.write_text(json.dumps(mapping, ensure_ascii=False), encoding="utf-8")
        except OSError:
            pass
        self._mapping_cache[font_key] = mapping
        log.info("font decoded: %d glyphs in %.1fs", len(mapping), time.time() - t0)
        return mapping

    def decode_html(self, html: str) -> tuple[str, bool]:
        """Return (decoded_html, was_decoded)."""
        if not self.enabled or "font-cxsecret" not in html:
            return html, False
        m = _EMBED_RE.search(html)
        if not m:
            return html, False
        try:
            mapping = self._map_font(base64.b64decode(m.group(1)))
        except Exception as exc:
            log.warning("font decode failed: %s", exc)
            return html, False
        if not mapping:
            return html, False
        table = str.maketrans(mapping)
        return html.translate(table), True

    def decode_text(self, text: str, html: str) -> str:
        """Decode a short text fragment using the font embedded in ``html``."""
        if "font-cxsecret" not in html:
            return text
        m = _EMBED_RE.search(html)
        if not m:
            return text
        try:
            mapping = self._map_font(base64.b64decode(m.group(1)))
        except Exception:
            return text
        return text.translate(str.maketrans(mapping))
