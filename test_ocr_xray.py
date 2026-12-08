# /// script
# requires-python = ">=3.10"
# dependencies = ["pymupdf==1.27.2"]
# ///
# SPDX-License-Identifier: Apache-2.0
"""Checks for ocr_xray.py, which hides a scan's picture and shows its OCR text.

Everything that decides what the output looks like is a pure function of bytes --
`tokenize` over a content stream, `rewrite` over that plus a set of image names --
so the interesting cases are checked here without a PDF in sight.

    uv run test_ocr_xray.py
    uv run test_ocr_xray.py --corpus ~/some/directory/of/scanned/pdfs

The sweep is the test that cannot ship with the code, because it needs real
scans: it x-rays the first pages of every PDF in a directory and asserts that
no word of the text layer changed and that nothing raster is still drawn.

Three of the checks below are regressions against bugs that shipped briefly and
were caught by eye, each noted at its case: the q/Q wrap that silently dropped
most of a page, the inline-image payload parsed as operators, and the render mode
treated as local to one text object when it is really graphics state.
"""
import argparse
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from ocr_xray import (  # noqa: E402
    parse_colour, parse_pages, rewrite, tokenize, xray)

FAILED = []
BLACK = b"0 0 0 rg"


def ck(name, got, want):
    if got != want:
        FAILED.append(name)
        print(f"  FAIL  {name}: got {got!r}, want {want!r}")
    else:
        print(f"  PASS  {name}")


def toks(buf):
    return [t[2] for t in tokenize(buf)]


def out(buf, images=(b"/Im0",), ink=BLACK, force=False, keep=False):
    return rewrite(buf, set(images), ink, force, keep)[0]


def main():
    ap = argparse.ArgumentParser(description=__doc__,
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--corpus", help="a directory of source PDFs, to sweep")
    ap.add_argument("--pages", type=int, default=3, help="pages per file in the sweep")
    args = ap.parse_args()

    print("== tokenize: PDF syntax, not a pattern match ==")
    ck("a string is one token", toks(b"BT (a 3 Tr b) Tj ET"),
       [b"BT", b"(a 3 Tr b)", b"Tj", b"ET"])
    ck("an escaped paren does not end the string", toks(rb"(a\) 3 Tr) Tj"),
       [rb"(a\) 3 Tr)", b"Tj"])
    ck("a comment is one token", toks(b"q % /Im0 Do\nQ"), [b"q", b"% /Im0 Do", b"Q"])
    ck("a dict is not a hex string", toks(b"<</A 1>> BDC"), [b"<<", b"/A", b"1", b">>", b"BDC"])
    ck("a hex string is one token", toks(b"<00FF> Tj"), [b"<00FF>", b"Tj"])

    print("== tokenize: an inline image is opaque ==")
    # The bug: 4,120 inline images on one ONS 212 page, whose JPEG payload was
    # tokenized as operators. A `Do` or a `3 Tr` falling out of the binary by
    # chance was then rewritten, which corrupts the page.
    raw = b"q BI /W 2 /H 2 /CS /G /BPC 8 ID \x00\xff Do\x03 EI Q"
    ck("payload is swallowed whole", toks(raw), [b"q", b"BI", b"Q"])
    ck("a Do inside the payload is not an operator", out(raw).count(b"BI"), 0)
    # A mis-parsed length must not eat what follows the image.
    bogus = b"q BI /W 9 /H 9 /CS /G /BPC 8 ID \x00\xff\x01\x02 EI Q 5 5 cm"
    ck("a wrong length falls back to scanning for EI",
       toks(bogus), [b"q", b"BI", b"Q", b"5", b"5", b"cm"])
    ck("a filtered image is found by its EI",
       toks(b"BI /W 2 /H 2 /F /AHx ID 00ff EI Q"), [b"BI", b"Q"])

    print("== rewrite: the render mode is graphics state ==")
    # The mode set inside one BT..ET governs every later text object on the page,
    # so a text object after it counts as hidden and gets the ink.
    buf = b"BT 3 Tr (a) Tj ET BT (b) Tj ET"
    ck("hidden mode becomes visible", b"3 Tr" in out(buf), False)
    ck("and it is mode 0 now", out(buf).count(b"0 Tr"), 1)
    ck("the later text object is inked too", out(buf).count(BLACK), 2)
    ck("mode 7 counts as hidden", b"7 Tr" in out(b"BT 7 Tr (a) Tj ET"), False)
    ck("a visible mode is left alone", out(b"BT 0 Tr (a) Tj ET"), b"BT 0 Tr (a) Tj ET")
    ck("q/Q restores the mode", out(b"q BT 3 Tr (a) Tj ET Q BT (b) Tj ET").count(BLACK), 1)

    print("== rewrite: the ink must not be wrapped in q/Q ==")
    # The bug: wrapping the text object restored the font and horizontal scale
    # too, and these files set those once and rely on them for the rest of the
    # page. A page of 547 words rendered as 81.
    wrapped = out(b"BT 99 Tz /F8 11 Tf 3 Tr (a) Tj ET BT (b) Tj ET")
    ck("no q inserted", wrapped.count(b"q"), 0)
    ck("no Q inserted", wrapped.count(b"Q"), 0)
    ck("the font setting survives", b"/F8 11 Tf" in wrapped, True)
    ck("the horizontal scale survives", b"99 Tz" in wrapped, True)

    print("== rewrite: rasters stop being drawn ==")
    ck("an image Do goes", b"Do" in out(b"q /Im0 Do Q BT (a) Tj ET"), False)
    ck("a form Do stays", b"/Fm0 Do" in out(b"q /Fm0 Do Q"), True)
    ck("--keep-images keeps the Do",
       b"/Im0 Do" in out(b"q /Im0 Do Q", keep=True), True)
    ck("--keep-images keeps an inline image",
       toks(out(b"q BI /W 1 /H 1 /CS /G /BPC 8 ID \x00 EI Q", keep=True)).count(b"BI"), 1)
    ck("vector art is untouched",
       out(b"0.2 0.3 0.4 RG 1 w 0 0 m 10 10 l S"),
       b"0.2 0.3 0.4 RG 1 w 0 0 m 10 10 l S")

    print("== rewrite: --ink-all reaches a colour set inside the text object ==")
    # Adobe's re-typeset issues draw each hand-corrected word in a colour sampled
    # off the paper, set after BT; inking at BT alone leaves it the colour of a stain.
    tinted = b"BT /F1 9 Tf 0.8 0.7 0.5 rg (a) Tj ET"
    ck("left alone by default", b"0.8 0.7 0.5 rg" in out(tinted), True)
    ck("flattened by --ink-all", b"0.8 0.7 0.5 rg" in out(tinted, force=True), False)
    ck("the stroking colour is not touched",
       b"0.8 0.7 0.5 RG" in out(b"BT 0.8 0.7 0.5 RG (a) Tj ET", force=True), True)
    ck("--ink keep writes no colour",
       out(b"BT 3 Tr (a) Tj ET", ink=None), b"BT 0 Tr (a) Tj ET")

    print("== the command line ==")
    ck("a range", parse_pages("1-4", 10), [0, 1, 2, 3])
    ck("a list", parse_pages("3,1", 10), [0, 2])
    ck("clamped to the file", parse_pages("8-99", 10), [7, 8, 9])
    ck("hex colour", parse_colour("#000000"), b"0.000 0.000 0.000 rg")
    ck("named colour", parse_colour("black"), b"0.000 0.000 0.000 rg")
    ck("triple", parse_colour("0.5,0.25,0"), b"0.500 0.250 0.000 rg")

    if args.corpus:
        import pymupdf
        from pathlib import Path
        root = Path(args.corpus).expanduser()
        pdfs = sorted(root.glob("*.pdf"))
        print(f"== sweep of {root}: {len(pdfs)} files, first {args.pages} pages each ==")
        changed, drawn, broke = [], [], []
        for src in pdfs:
            doc = pymupdf.open(src)
            n = min(doc.page_count, args.pages)
            want = ["".join(doc[i].get_text().split()) for i in range(n)]
            doc.close()
            try:
                d = xray(src, list(range(n)), BLACK, True, False, True, False)
                got = ["".join(p.get_text().split()) for p in d]
                raster = sum(1 for p in d for i in p.get_images(full=True)
                             if i[2] > 1 or i[3] > 1)
                inline = sum(1 for p in d for t in tokenize(p.read_contents())
                             if t[2] == b"BI")
                d.close()
            except Exception as exc:
                broke.append(f"{src.stem}: {type(exc).__name__}: {exc}")
                continue
            if want != got:
                changed.append(f"{src.stem}: {sum(map(len, want))} -> {sum(map(len, got))} chars")
            if raster or inline:
                drawn.append(f"{src.stem}: {raster} raster, {inline} inline")
        for line in changed[:10] + drawn[:10] + broke[:10]:
            print(f"    {line}")
        ck("no file raised", broke, [])
        ck("no text layer changed", changed, [])
        ck("nothing raster is still drawn", drawn, [])

    print(("\nFAILED: " + ", ".join(FAILED)) if FAILED else "\nall checks passed")
    return 1 if FAILED else 0


if __name__ == "__main__":
    sys.exit(main())
