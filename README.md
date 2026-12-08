# ocr-xray

Strip the picture off a scanned PDF and leave the OCR text behind.

A scanned PDF is two layers pretending to be one: a raster photograph of the
paper, and a text layer some OCR engine laid over (or under) it. The eye reads
the photograph. Every search engine, screen reader and language model reads the
text layer. `ocr_xray.py` throws the photograph away and shows you the text
layer alone — in place, at the size and position the OCR engine chose — so that
putting it beside the original page shows exactly what a machine gets when it
reads your scan.

It is a diagnostic tool. The output is not a better PDF; it is a picture of
what your OCR actually says.

## What it does

Three changes, and nothing else:

- **Rasters stop being drawn.** The `Do` operator that paints each image
  XObject is removed, and every image object is replaced by a 1×1 transparent
  pixel. Inline images (`BI … ID … EI`) are removed too.
- **Invisible text becomes visible.** Text in render mode 3 — the usual way an
  OCR layer hides behind its scan — is switched to mode 0 and given an ink
  colour, because invisible text's own colour is arbitrary and often white.
- **The page is painted white underneath**, so it is white rather than
  transparent when it lands in a slide.

Vector art — rules, boxes, hand-drawn maps, anything the PDF draws rather than
photographs — is left exactly as it is, and so is text that was already visible.

Because the rasters go, the output is usually a great deal smaller than the
input: two journal issues this was built on went from 15 MB to 7 kB and from
18 MB to 1.2 MB, with every word of the text layer preserved.

## Use

The script carries its own dependency ([PyMuPDF][]) in a [PEP 723][] header, so
with [uv][] installed there is nothing to set up:

```sh
uv run ocr_xray.py scan.pdf                  # -> scan.ocr.pdf
uv run ocr_xray.py scan.pdf out.pdf --pages 3-5
uv run ocr_xray.py scan.pdf --side-by-side   # scan left, OCR right, one sheet
uv run ocr_xray.py scan.pdf --png slides --dpi 200
```

Or run it against any interpreter that has PyMuPDF: `python3 ocr_xray.py scan.pdf`.

| Option | |
|---|---|
| `--pages SPEC` | which pages, 1-based: `3`, or `1-4,9` |
| `--ink COLOUR` | colour for revealed text — a name, `#rrggbb`, or `r,g,b`; `keep` leaves the PDF's own |
| `--ink-all` | also re-ink text that was already visible (see below) |
| `--keep-images` | leave the rasters drawn, to check what the text sits on |
| `--no-white` | leave the page transparent |
| `--side-by-side` | original and OCR paired on one double-width sheet |
| `--png DIR --dpi N` | also write a PNG per page |

Set `$OCR_XRAY_DIR` to a directory of PDFs and a bare stem works as an
argument, so `ocr_xray.py ONS_168` finds `ONS_168.pdf` there.

### When to reach for `--ink-all`

There is more than one way to build a searchable scan, and they want different
treatment:

- **Invisible text behind the scan** (render mode 3) is the common case. The
  default handles it: the text is revealed and inked black.
- **Adobe's "editable text and images"** puts *visible* OCR text over the scan,
  drawn in a grey sampled off the paper, often one text object per word. The
  default leaves that text alone, because it was never hidden — so the page
  comes out faint. `--ink-all` forces all of it to one readable colour,
  including words that were corrected by hand and carry their own fill colour.
- **No text layer at all.** The output is a blank page, which is the honest
  answer.

## What makes this more than a search-and-replace

Three things, each of which broke a simpler version first:

**The text render mode is graphics state.** One `3 Tr` near the top of a
content stream hides every text object on the page, not just the one it sits
in, and a `q`/`Q` pair saves and restores it along with everything else. So the
mode has to be simulated with a `q`/`Q` stack to know which text was hidden.

**The ink cannot be scoped with `q`/`Q`.** Wrapping a text object to contain
the colour change also restores the font, character spacing and horizontal
scale — and real files set those once and rely on them persisting into later
text objects. An early version did this and left the rest of the page with no
font set; a page of 547 words rendered as 81. The colour is injected after `BT`
instead, with no save/restore.

**Inline images are not PDF syntax.** A page can draw its raster with
`BI … ID <raw bytes> EI` rather than an image XObject — one issue this was
built on draws 4,120 of them into a single 9 MB content stream, where
`get_images()` sees nothing. Left to an ordinary scanner the payload tokenizes
into nonsense, and a `Do` or a `3 Tr` falling out of a JPEG by chance would be
rewritten, corrupting the page. The tokenizer consumes an inline image as a
single token, computing the data length arithmetically where the image is
unfiltered and checking that `EI` really is waiting there before trusting it.

## Tests

```sh
uv run test_ocr_xray.py
uv run test_ocr_xray.py --corpus ~/some/directory/of/scanned/pdfs
```

Everything that decides what the output looks like is a pure function of bytes,
so the interesting cases are checked without a PDF in sight. The `--corpus`
sweep is the test that cannot ship with the code: it x-rays the first pages of
every PDF in a directory and asserts that no word of the text layer changed and
that nothing raster is still drawn.

## Origin

Written to show the state of the OCR in the [Oriental Numismatic Society][ons]
journal archive — 276 scanned PDFs going back to 1971 — where the text layer
turns *Empire* into "Eitipire", *kings of Magadha* into "IcLncs of Ilagadha",
and *544 B.C.* into "SUU B.C.". Nothing in it is specific to that archive.

[PyMuPDF]: https://pymupdf.readthedocs.io/
[PEP 723]: https://peps.python.org/pep-0723/
[uv]: https://docs.astral.sh/uv/
[ons]: https://www.orientalnumismaticsociety.org/
