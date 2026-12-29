"""Browser-only geometry and decoded pixel comparisons, independent of host fonts."""
from base64 import b64encode


def visible_targets(controls):
    """Reject clipped or covered actions even when Playwright could auto-scroll to them."""
    bounds = controls.evaluate_all("""els => els.map(el => {
        const {left, top, width, height, right, bottom} = el.getBoundingClientRect();
        return {text: el.textContent, width, height, left, right, top, bottom,
            fits: left >= 0 && top >= 0 && right <= innerWidth && bottom <= innerHeight,
            hit: el.contains(document.elementFromPoint(left + width/2, top + height/2))};
    })""")
    for n, box in enumerate(bounds):
        assert box["fits"] and box["hit"], box
        assert box["width"] >= 44 and box["height"] >= 44, box
        for other in bounds[:n]:
            assert (other["right"] <= box["left"] or box["right"] <= other["left"]
                    or other["bottom"] <= box["top"] or box["bottom"] <= other["top"]), (box, other)


def pixel_difference(page, before, after):
    # Compare decoded pixels on the same engine, allowing fractional rendering noise.
    return page.evaluate("""async images => {
        const [a, b] = await Promise.all(images.map(async encoded => {
            const bytes = Uint8Array.from(atob(encoded), c => c.charCodeAt(0));
            const image = await createImageBitmap(new Blob([bytes], {type: 'image/png'}));
            const canvas = new OffscreenCanvas(image.width, image.height);
            const ctx = canvas.getContext('2d');
            ctx.drawImage(image, 0, 0);
            image.close();
            return ctx.getImageData(0, 0, canvas.width, canvas.height);
        }));
        if (a.width !== b.width || a.height !== b.height) return 1;
        let changed = 0;
        for (let i = 0; i < a.data.length; i += 4) {
            for (let c = i; c < i + 4; c++) {
                if (Math.abs(a.data[c] - b.data[c]) > 20) { changed++; break; }
            }
        }
        return changed / (a.width * a.height);
    }""", [b64encode(data).decode("ascii") for data in (before, after)])
