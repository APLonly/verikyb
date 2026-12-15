"""Tesseract OCR, the code-only fallback for scanned pages.

It runs the `tesseract` command, which must be installed separately and be on the PATH; without
it, or when it fails or takes too long, there is no text and the page is reported as unread.
"""

import shutil
import subprocess

TIMEOUT_SECONDS = 120


def tesseract_available() -> bool:
    return shutil.which("tesseract") is not None


def tesseract_text(image: bytes) -> str | None:
    """The text Tesseract reads in a PNG or JPEG image; None when it cannot."""
    executable = shutil.which("tesseract")
    if executable is None:
        return None
    try:
        result = subprocess.run(  # a fixed argument list, no shell; the image goes in on stdin
            [executable, "stdin", "stdout"],
            input=image,
            capture_output=True,
            timeout=TIMEOUT_SECONDS,
            check=False,
        )
    except OSError, subprocess.TimeoutExpired:
        return None
    return result.stdout.decode("utf-8", "replace") if result.returncode == 0 else None
