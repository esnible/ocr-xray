# /// script
# requires-python = ">=3.10"
# dependencies = ["pymupdf==1.27.2"]
# ///
# SPDX-License-Identifier: Apache-2.0
"""ocr_xray.py -- strip the picture off a scanned PDF and leave the OCR behind.

A scanned PDF is two layers pretending to be one: a raster photograph of the
paper, and a text layer some OCR engine laid over (or under) it. The eye reads
the photograph; every search engine, screen reader and language model reads the
text layer. This tool throws the photograph away and shows you the text layer
alone, in place, at the size and position the OCR engine chose -- so that
putting it beside the original page shows exactly what a machine gets when it
reads the scan.

It changes three things and nothing else:

  * every raster image is no longer drawn (the `Do` operator that paints it is
    removed from the content stream; the image object itself is left alone);
  * text that was marked invisible -- render mode 3, the usual way an OCR layer
    hides behind its scan -- is switched to mode 0 and given an ink colour,
    because invisible text's own colour is arbitrary and often white;
  * a white rectangle goes underneath everything, so the page is white rather
    than transparent when it lands in a slide.

Vector art -- rules, boxes, hand-drawn maps, anything the PDF draws rather than
photographs -- is left exactly as it is, and so is text that was already
visible. A PDF run through Adobe's "editable text and images" is the other
case: the OCR text there is already visible, drawn over the scan in a grey
sampled off the paper, so `--ink-all` is what forces it to a readable colour.

    uv run ocr_xray.py scan.pdf                  -> scan.ocr.pdf
    uv run ocr_xray.py scan.pdf out.pdf --pages 3-5
    uv run ocr_xray.py scan.pdf --ink '#b3261e'  force the OCR text red
    uv run ocr_xray.py scan.pdf --side-by-side   scan left, OCR right, one sheet
    uv run ocr_xray.py scan.pdf --png slides --dpi 200

Set $OCR_XRAY_DIR (or $ONS_ARCHIVE_DIR) to a directory of PDFs and a bare stem
works too, so `ocr_xray.py ONS_168` finds ONS_168.pdf there.
"""
from __future__ import annotations

import argparse
import os
import re
import sys
from pathlib import Path

try:
    import pymupdf
except ImportError as exc:                                    # pragma: no cover
    sys.exit(f"missing dependency: {exc}. Needs PyMuPDF (pip install pymupdf).")

# A directory of PDFs, so a bare stem can stand in for a path. ONS_ARCHIVE_DIR
# is honoured too: this started life inside a project that already set it.
_archive = os.environ.get("OCR_XRAY_DIR") or os.environ.get("ONS_ARCHIVE_DIR")
ARCHIVE = Path(_archive).expanduser() if _archive else None

# Text render modes that paint nothing: 3 is invisible, 7 is "add to clip only".
HIDDEN_MODES = {b"3", b"7"}

DELIMS = b"()<>[]{}/%"
WHITE = b"\x00\t\n\x0c\r "


# --------------------------------------------------------------------------
# A content-stream scanner.
#
# We only need to find three things -- BT, ET and operators with their operands
# -- but we have to find them without being fooled by a `(3 Tr)` inside a string
# or a `%` comment, so the scanner understands PDF's lexical syntax rather than
# pattern-matching the bytes.
# --------------------------------------------------------------------------
def _one_token(buf: bytes, i: int) -> int:
    """End offset of the token starting at `i` (which is not whitespace)."""
    n = len(buf)
    c = buf[i:i + 1]
    if c == b"%":                                       # comment to end of line
        while i < n and buf[i:i + 1] not in b"\r\n":
            i += 1
        return i
    if c == b"(":                                       # literal string
        depth, i = 1, i + 1
        while i < n and depth:
            ch = buf[i:i + 1]
            if ch == b"\\":
                i += 2
                continue
            depth += (ch == b"(") - (ch == b")")
            i += 1
        return i
    if buf[i:i + 2] in (b"<<", b">>"):
        return i + 2
    if c == b"<":                                       # hex string
        j = buf.find(b">", i)
        return n if j < 0 else j + 1
    if c == b"/":                                       # name
        i += 1
        while i < n and buf[i:i + 1] not in WHITE and buf[i:i + 1] not in DELIMS:
            i += 1
        return i
    if c in b"[]{}":
        return i + 1
    start = i                                           # number or operator
    while i < n and buf[i:i + 1] not in WHITE and buf[i:i + 1] not in DELIMS:
        i += 1
    return i + 1 if i == start else i


def _skip(buf: bytes, i: int) -> int:
    while i < len(buf) and buf[i:i + 1] in WHITE:
        i += 1
    return i


# How many colour components each inline-image colour space abbreviation has.
_COMPONENTS = {b"/G": 1, b"/DeviceGray": 1, b"/CalGray": 1,
               b"/RGB": 3, b"/DeviceRGB": 3, b"/CalRGB": 3, b"/Lab": 3,
               b"/CMYK": 4, b"/DeviceCMYK": 4,
               b"/I": 1, b"/Indexed": 1}


def _inline_image_end(buf: bytes, i: int) -> int:
    """End offset of the inline image whose `BI` token ended at `i`.

    An inline image is `BI <keys> ID <raw bytes> EI`, and the raw bytes are not
    PDF syntax: left to the ordinary scanner they tokenize into nonsense, and a
    `Do` or a `3 Tr` appearing by chance inside a JPEG would be rewritten, which
    corrupts the page. So the whole thing is consumed as one token. Where the
    data is unfiltered its length is arithmetic; where it is compressed, fall
    back to the first `EI` that stands as its own token.
    """
    n = len(buf)
    keys: dict[bytes, bytes] = {}
    pending = None
    while i < n:
        i = _skip(buf, i)
        end = _one_token(buf, i)
        tok = buf[i:end]
        if tok == b"ID":
            i = end + 1                                 # exactly one whitespace
            break
        if tok.startswith(b"/"):
            if pending is not None:
                keys[pending] = tok
            pending = tok
        elif pending is not None:
            keys[pending] = tok
            pending = None
        i = end
    else:
        return n

    data = i
    if not (keys.keys() & {b"/F", b"/Filter"}):
        try:
            width = int(keys.get(b"/W", keys.get(b"/Width", b"0")) or 0)
            height = int(keys.get(b"/H", keys.get(b"/Height", b"0")) or 0)
            bpc = int(keys.get(b"/BPC", keys.get(b"/BitsPerComponent", b"8")) or 8)
        except ValueError:
            width = height = 0
        mask = keys.get(b"/IM", keys.get(b"/ImageMask", b"false")) == b"true"
        comps = 1 if mask else _COMPONENTS.get(
            keys.get(b"/CS", keys.get(b"/ColorSpace", b"/G")), 1)
        if mask:
            bpc = 1
        if width and height:
            guess = data + ((width * comps * bpc + 7) // 8) * height
            # Trust the arithmetic only if `EI` really is waiting there. A
            # mis-parsed key would otherwise land us past the image and eat the
            # operators that follow it.
            i = guess if buf[_skip(buf, guess):][:2] == b"EI" else data

    while True:                                         # the closing EI
        j = buf.find(b"EI", i)
        if j < 0:
            return n
        before_ok = j == 0 or buf[j - 1:j] in WHITE
        after = buf[j + 2:j + 3]
        if before_ok and (after == b"" or after in WHITE or after in DELIMS):
            return j + 2
        i = j + 2


def tokenize(buf: bytes):
    """Yield (start, end, token) over a content stream.

    An inline image comes back as one token spelled `BI`, spanning `BI` through
    its closing `EI`, so its payload is never mistaken for operators.
    """
    i, n = 0, len(buf)
    while i < n:
        if buf[i:i + 1] in WHITE:
            i += 1
            continue
        start = i
        i = _one_token(buf, i)
        if buf[start:i] == b"BI":
            i = _inline_image_end(buf, i)
            yield start, i, b"BI"
            continue
        yield start, i, buf[start:i]


# --------------------------------------------------------------------------
# Resources: which names in this stream's /XObject dict are rasters
# --------------------------------------------------------------------------
def _resources_xobject(doc, xref):
    """The /Resources/XObject dict of `xref`, following page-tree inheritance."""
    seen = 0
    while xref and seen < 32:
        kind, value = doc.xref_get_key(xref, "Resources/XObject")
        if kind == "dict":
            return value
        if kind == "xref":
            return doc.xref_object(int(value.split()[0]), compressed=True)
        kind, value = doc.xref_get_key(xref, "Parent")
        if kind != "xref":
            return ""
        xref = int(value.split()[0])
        seen += 1
    return ""


def image_names(doc, xref, cache):
    """Names in this stream's resources that denote a raster image, e.g. {b'/Im3'}."""
    if xref in cache:
        return cache[xref]
    names = set()
    for name, target in re.findall(r"/([^\s/<>\[\]()]+)\s+(\d+)\s+\d+\s+R",
                                   _resources_xobject(doc, xref)):
        kind, value = doc.xref_get_key(int(target), "Subtype")
        if kind == "name" and value == "/Image":
            names.add(b"/" + name.encode())
    cache[xref] = names
    return names


# --------------------------------------------------------------------------
# The rewrite
# --------------------------------------------------------------------------
def _is_number(tok: bytes) -> bool:
    try:
        float(tok)
    except ValueError:
        return False
    return True


def rewrite(buf: bytes, images: set[bytes], ink: bytes | None,
            force_ink: bool, keep_images: bool = False):
    """Return (bytes, names_dropped, inline_images_dropped, Tr_fixed, inked).

    Two things make this more than a search-and-replace. The text render mode
    is *graphics state*: one `3 Tr` near the top of the stream hides every text
    object on the page, not just the one it sits in, and a `q`/`Q` pair saves
    and restores it along with everything else. So the mode is simulated with a
    q/Q stack to decide which text objects were invisible.

    The ink colour is then injected just after each `BT`, and emphatically not
    by wrapping the text object in `q`/`Q`: the font, character spacing and
    horizontal scale set inside one `BT`..`ET` are text state too, and these
    files rely on them persisting into later text objects. Restoring the state
    at `ET` leaves the rest of the page with no font set, and a viewer then
    drops every word of it.
    """
    toks = [t for t in tokenize(buf) if not t[2].startswith(b"%")]
    edits: list[tuple[int, int, bytes]] = []
    dropped: set[bytes] = set()
    fixed = inked = inline = 0

    # `mode` follows what the FILE says, not what we are rewriting it to, so a
    # text object is judged by whether it was invisible as shipped.
    mode, stack, open_bt = 0, [], None
    spans: list[list] = []                 # [token index of BT, was it invisible]
    for i, (start, end, tok) in enumerate(toks):
        if tok == b"q":
            stack.append(mode)
        elif tok == b"Q":
            mode = stack.pop() if stack else mode
        elif tok == b"BT":
            open_bt = len(spans)
            spans.append([i, mode in (3, 7)])
        elif tok == b"ET":
            open_bt = None
        elif tok == b"Tr" and i:
            operand = toks[i - 1][2]
            if operand in HIDDEN_MODES:
                edits.append((toks[i - 1][0], toks[i - 1][1], b"0"))
                fixed += 1
                if open_bt is not None:    # hidden from here to the end of this one
                    spans[open_bt][1] = True
            if operand.isdigit():
                mode = int(operand)
        elif (tok == b"Do" and i and toks[i - 1][2] in images
              and not keep_images):
            edits.append((toks[i - 1][0], end, b" "))
            dropped.add(toks[i - 1][2])
        elif tok == b"BI" and not keep_images:
            # An inline image is raster too, and on a plate-heavy page it is
            # where nearly all of the raster is: one journal issue this was
            # built for draws 4,120 of them into a single 9 MB content stream.
            edits.append((start, end, b" "))
            inline += 1

    if ink:
        for i, was_hidden in spans:
            if force_ink or was_hidden:
                edits.append((toks[i][1], toks[i][1], b" " + ink))
                inked += 1

    if ink and force_ink:
        # Setting the colour just after BT is not enough on a page Adobe
        # re-typeset: a word that was corrected by hand carries its own fill
        # colour, set further into the text object, sampled off the paper. Those
        # operators have to go too, or the correction stays the colour of a
        # coffee stain. Only the non-stroking (lower-case) operators are touched,
        # so rules and boxes keep their own ink.
        FILL_OPS = {b"g", b"rg", b"k", b"sc", b"scn"}
        depth = 0
        for i, (start, end, tok) in enumerate(toks):
            if tok == b"BT":
                depth = 1
            elif tok == b"ET":
                depth = 0
            elif depth and tok in FILL_OPS:
                j = i
                while j and (_is_number(toks[j - 1][2])
                             or toks[j - 1][2].startswith(b"/")):
                    j -= 1
                edits.append((toks[j][0], end, ink))

    out, cursor = [], 0
    for start, end, repl in sorted(edits, key=lambda e: (e[0], e[1])):
        if start < cursor:                               # overlapping edit, skip
            continue
        out.append(buf[cursor:start])
        out.append(repl)
        cursor = end
    out.append(buf[cursor:])
    return b"".join(out), dropped, inline, fixed, inked


def parse_colour(spec: str) -> bytes:
    """'black', 'red', '#b3261e' or '0.2,0.1,0.1' -> a PDF `r g b rg` operator."""
    named = {"black": (0, 0, 0), "red": (0.70, 0.15, 0.12), "blue": (0.15, 0.35, 0.75),
             "green": (0.05, 0.45, 0.15), "magenta": (0.70, 0.10, 0.50)}
    s = spec.strip().lower()
    if s in named:
        r, g, b = named[s]
    elif s.startswith("#") and len(s) == 7:
        r, g, b = (int(s[i:i + 2], 16) / 255 for i in (1, 3, 5))
    else:
        try:
            r, g, b = (float(v) for v in s.split(","))
        except ValueError:
            raise SystemExit(f"cannot read --ink {spec!r}: "
                             f"use a name, #rrggbb, or r,g,b in 0-1")
    return f"{r:.3f} {g:.3f} {b:.3f} rg".encode()


def parse_pages(spec: str, count: int) -> list[int]:
    """'1-5,8' -> zero-based page numbers, clamped to the document."""
    if not spec:
        return list(range(count))
    want: list[int] = []
    for part in spec.split(","):
        part = part.strip()
        if not part:
            continue
        if "-" in part[1:]:
            a, _, b = part.partition("-")
            want += list(range(int(a), int(b) + 1))
        else:
            want.append(int(part))
    out = sorted({p - 1 for p in want if 1 <= p <= count})
    if not out:
        raise SystemExit(f"--pages {spec!r} selects nothing in a {count}-page file")
    return out


def xray(src: Path, pages: list[int] | None, ink: bytes | None, force_ink: bool,
         keep_images: bool, white: bool, verbose: bool) -> pymupdf.Document:
    """A copy of `src` with the rasters not drawn and the OCR layer showing."""
    doc = pymupdf.open(src)
    chosen = pages if pages is not None else list(range(doc.page_count))
    if pages is not None:
        doc.select(chosen)
    cache: dict[int, set[bytes]] = {}
    done: set[int] = set()
    totals = [0, 0, 0]

    for number, page in enumerate(doc):
        # The page's own content streams, plus any form XObject it draws, since
        # a form can carry its own text and its own images.
        targets = [(page.xref, x) for x in page.get_contents()]
        for form in page.get_xobjects():
            if form[0] not in done:
                done.add(form[0])
                targets.append((form[0], form[0]))

        for owner, xref in targets:
            buf = doc.xref_stream(xref)
            if buf is None:
                continue
            names = image_names(doc, owner, cache)
            buf, dropped, inline, revealed, inked = rewrite(
                buf, names, ink, force_ink, keep_images)
            doc.update_stream(xref, buf, new=True)
            totals = [t + v for t, v in zip(
                totals, (len(dropped) + inline, revealed, inked))]

        if not keep_images:
            # Removing the `Do` operator covers every raster this code can see.
            # A raster drawn from inside a form XObject that declares its own
            # resources is not one of those, so each image object is also
            # replaced by a 1x1 transparent pixel: belt as well as braces, and
            # it is what takes the file from megabytes to kilobytes. Deleting
            # the resource entry instead would break any `Do` left pointing at
            # it, which is exactly what a plate-heavy page does.
            for image in page.get_images(full=True):
                if image[2] > 1 or image[3] > 1:
                    page.delete_image(image[0])

        if white:
            # Paint the sheet white *under* everything, so the page is white and
            # not transparent once the photograph of the paper is gone.
            r = page.rect
            doc.update_stream(
                page.get_contents()[0],
                b"q 1 1 1 rg 0 0 %f %f re f Q\n" % (r.width, r.height)
                + doc.xref_stream(page.get_contents()[0]), new=True)

        if verbose:
            print(f"  page {chosen[number] + 1}: "
                  f"{len(page.get_text().split())} words of OCR text", file=sys.stderr)

    if verbose:
        print(f"  {totals[0]} raster draws removed, {totals[1]} invisible text "
              f"objects revealed, {totals[2]} re-inked", file=sys.stderr)
    return doc


def side_by_side(src: Path, xrayed: pymupdf.Document,
                 pages: list[int] | None, gutter: float = 16.0) -> pymupdf.Document:
    """Original on the left, the OCR layer alone on the right, one sheet each."""
    original = pymupdf.open(src)
    chosen = pages if pages is not None else list(range(original.page_count))
    out = pymupdf.open()
    for i, number in enumerate(chosen):
        src_rect = original[number].rect
        w, h = src_rect.width, src_rect.height
        page = out.new_page(width=w * 2 + gutter, height=h)
        page.draw_rect(page.rect, color=None, fill=(1, 1, 1))
        page.show_pdf_page(pymupdf.Rect(0, 0, w, h), original, number)
        page.show_pdf_page(pymupdf.Rect(w + gutter, 0, w * 2 + gutter, h), xrayed, i)
        page.draw_line(pymupdf.Point(w + gutter / 2, 0),
                       pymupdf.Point(w + gutter / 2, h),
                       color=(0.76, 0.76, 0.76), width=0.75)
    original.close()
    return out


def main(argv=None):
    ap = argparse.ArgumentParser(
        description="Hide a scanned PDF's picture layer and show its OCR text instead.",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog=__doc__.split("It changes three things")[0])
    ap.add_argument("pdf", help="the PDF, or a bare stem if $OCR_XRAY_DIR is set")
    ap.add_argument("out", nargs="?", help="output PDF (default: INPUT.ocr.pdf)")
    ap.add_argument("--pages", default="", metavar="SPEC",
                    help="which pages, 1-based, e.g. 3 or 1-4,9 (default: all)")
    ap.add_argument("--ink", default="black", metavar="COLOUR",
                    help="colour for revealed text: a name, #rrggbb, or r,g,b "
                         "(default: black); 'keep' leaves the PDF's own colour")
    ap.add_argument("--ink-all", action="store_true",
                    help="also re-ink text that was already visible -- use when "
                         "the OCR text is drawn in a pale grey over the scan")
    ap.add_argument("--keep-images", action="store_true",
                    help="leave the rasters drawn (to check what the text sits on)")
    ap.add_argument("--no-white", action="store_true",
                    help="leave the page transparent instead of painting it white")
    ap.add_argument("--side-by-side", action="store_true",
                    help="emit scan-and-OCR pairs on one double-width sheet")
    ap.add_argument("--png", metavar="DIR",
                    help="also write a PNG per page into DIR")
    ap.add_argument("--dpi", type=int, default=150, help="PNG resolution (default 150)")
    ap.add_argument("-q", "--quiet", action="store_true")
    a = ap.parse_args(argv)

    src = Path(a.pdf).expanduser()
    if not src.exists() and ARCHIVE and not a.pdf.endswith(".pdf"):
        src = ARCHIVE / f"{a.pdf}.pdf"
    if not src.exists():
        raise SystemExit(f"no such PDF: {src}")

    probe = pymupdf.open(src)
    count = probe.page_count
    probe.close()
    pages = parse_pages(a.pages, count) if a.pages else None
    ink = None if a.ink.strip().lower() == "keep" else parse_colour(a.ink)

    if not a.quiet:
        print(f"{src.name}: {count} pages", file=sys.stderr)
    doc = xray(src, pages, ink, a.ink_all, a.keep_images, not a.no_white,
               not a.quiet)

    if a.side_by_side:
        paired = side_by_side(src, doc, pages)
        doc.close()
        doc = paired

    out = Path(a.out) if a.out else src.with_suffix(
        ".ocr-compare.pdf" if a.side_by_side else ".ocr.pdf")
    doc.save(out, garbage=4, deflate=True, clean=True)
    if not a.quiet:
        print(f"wrote {out}", file=sys.stderr)

    if a.png:
        d = Path(a.png)
        d.mkdir(parents=True, exist_ok=True)
        for i, page in enumerate(doc):
            shown = pages if pages is not None else range(count)
            label = list(shown)[i] + 1
            target = d / f"{src.stem}-p{label:03d}.png"
            page.get_pixmap(dpi=a.dpi).save(target)
            if not a.quiet:
                print(f"wrote {target}", file=sys.stderr)
    doc.close()
    return 0


if __name__ == "__main__":
    sys.exit(main())
