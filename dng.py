from pathlib import Path

import tifffile

def write_green_tiff(source: str | Path, destination: str | Path) -> Path:
    """Write the DNG's native green channel as a 16 bit grayscale TIFF"""
    destination = Path(destination)
    if destination.suffix.lower() not in {".tif", ".tiff"}:
        raise ValueError("Destination must end in .tif or .tiff")
    with tifffile.TiffFile(source) as dng:
        if not dng.is_dng:
            raise ValueError("Source is missing the DNGVersion tag")
        page = dng.pages[0]
        if not (page.photometric == tifffile.PHOTOMETRIC.LINEAR_RAW and
                page.axes == "YXS" and
                page.samplesperpixel == 3 and
                page.dtype == "uint16" and
                page.bitspersample == 12):
            raise ValueError("Page 0 must be a contiguous 12-bit RGB LinearRaw image")
        pixels = page.asarray()
        if pixels.max() > 4095:
            raise ValueError("Page 0 contains samples outside the 12-bit range")
        green = pixels[..., 1] * 16

    output = destination.open("xb")
    try:
        with output:
            tifffile.imwrite(output, green, photometric="minisblack", metadata=None)
    except BaseException:
        destination.unlink(missing_ok=True)
        raise
    return destination
