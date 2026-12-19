"""STOR-P2a (19 Dec 2026): a small thumbnail for each new photo on a task file, a project
document or a checklist answer.

Pages drew every photo from its full-size file in a tile at most ~114 CSS px wide (task
row 80x60, checklist row 80x56, Documents tile ~114x72). This module makes a 320 px
JPEG from the bytes the upload view already holds, stores it next to the original, and
says where — the view writes that path to the row's `thumb_path`, and the page signs and
draws it instead of the original. Click-to-open still opens the original through the
open view; the thumbnail is never served as the file.

THE ONE RULE: A THUMBNAIL NEVER COSTS AN UPLOAD. Any failure here — a file Pillow cannot
read, an image over the pixel limit, storage refusing the thumbnail — logs one warning
(this module's logger, not ActivityLog) and returns '': the original is already stored,
the row is written with no thumbnail, and the page draws the original as it always did.

Path rule (P5): 'thumbs/' + the original's path + '.jpg', always appended. No writer to
SUPABASE_BUCKET uses a path beginning 'thumbs/' (project-documents/, task-attachments/,
checklist-photos/, approvals/, vendor-orders/), and appending is one-to-one, so a
thumbnail can never land on an original or on another photo's thumbnail.
"""
import io
import logging

from PIL import Image, ImageOps

logger = logging.getLogger(__name__)

#: Where every thumbnail lives in the bucket; no original path starts with it.
THUMB_PREFIX = 'thumbs/'
#: Long edge in px: covers the largest tile (~114x72 CSS px) at 2x screen density.
THUMB_LONG_EDGE = 320
#: JPEG quality (P2-D2: 0.70).
THUMB_QUALITY = 70
#: The thumb_path / supabase_path column length. A longer path gets no thumbnail.
MAX_PATH_LENGTH = 500
#: Only the formats the photo allow-list (jpg / jpeg / png) can hold. Pillow is not
#: asked to identify anything else, so an odd file behind a photo extension fails here
#: (no thumbnail) rather than reaching a decoder nobody needs.
THUMB_SOURCE_FORMATS = ('JPEG', 'PNG')


def thumb_path_for(original_path):
    """The thumbnail's storage path for `original_path`, or '' when it would not fit the
    column (the photo then simply has no thumbnail). Pure string work, no I/O."""
    if not original_path:
        return ''
    path = f'{THUMB_PREFIX}{original_path}.jpg'
    return path if len(path) <= MAX_PATH_LENGTH else ''


def make_thumbnail(data):
    """JPEG bytes of a THUMB_LONG_EDGE px thumbnail of the image in `data`. Raises on any
    failure; store_thumbnail() is the caller that turns a failure into "no thumbnail".

    Turned upright from the EXIF orientation (exif_transpose), then saved with no EXIF
    at all — no GPS, no camera details, no orientation flag left to apply twice. A
    transparent PNG is flattened on white, since JPEG has no transparency and black
    (Pillow's default) would hide a dark logo.
    """
    image = Image.open(io.BytesIO(data), formats=THUMB_SOURCE_FORMATS)
    # Pillow only WARNS between MAX_IMAGE_PIXELS and twice that, then decodes; refused
    # here instead, before any pixel is decoded, so a huge PNG cannot take the memory of
    # an upload request. Checked by hand rather than by turning the warning into an
    # error, because warnings filters are process-wide and requests run in threads.
    if image.width * image.height > Image.MAX_IMAGE_PIXELS:
        raise ValueError(f'image is {image.width}x{image.height}, over the pixel limit')
    if image.format == 'JPEG':
        # Decode at the smallest 1/2, 1/4 or 1/8 scale still at least the box: a 12 MP
        # photo decodes as ~0.2 MP. Measured (pre-flight P2-D7): 24 MB in 0.26 s.
        image.draft('RGB', (THUMB_LONG_EDGE, THUMB_LONG_EDGE))
    image = ImageOps.exif_transpose(image)
    if image.mode in ('RGBA', 'LA', 'PA') or (image.mode == 'P' and 'transparency' in image.info):
        rgba = image.convert('RGBA')
        image = Image.new('RGB', rgba.size, (255, 255, 255))
        image.paste(rgba, mask=rgba.getchannel('A'))
    elif image.mode != 'RGB':
        image = image.convert('RGB')
    image.thumbnail((THUMB_LONG_EDGE, THUMB_LONG_EDGE), Image.LANCZOS)
    out = io.BytesIO()
    # No exif= argument: the thumbnail is written with no EXIF block.
    image.save(out, 'JPEG', quality=THUMB_QUALITY, optimize=True)
    return out.getvalue()


def store_thumbnail(client, bucket, upload, original_path):
    """Make and store the thumbnail of `upload` (the UploadedFile whose original is
    already at `original_path` in `bucket`). Returns its path, or '' when there is none.

    Called by the three upload views AFTER the original's upload succeeded, with the
    same storage client. The bytes are re-read from the upload itself, which Django
    holds in memory (FILE_UPLOAD_MAX_MEMORY_SIZE 100 MB > the 20 MB upload limit) — no
    download. NEVER RAISES: see the module docstring.
    """
    thumb_path = thumb_path_for(original_path)
    if not thumb_path:
        logger.warning('Thumbnail not made for %s: path would exceed %d characters',
                       original_path, MAX_PATH_LENGTH)
        return ''
    try:
        upload.seek(0)
        thumb = make_thumbnail(upload.read())
        client.storage.from_(bucket).upload(
            path=thumb_path, file=thumb, file_options={'content-type': 'image/jpeg'})
    except Exception as exc:   # any failure: the upload goes through with no thumbnail
        logger.warning('Thumbnail not made for %s: %s: %s',
                       original_path, type(exc).__name__, exc)
        return ''
    return thumb_path


def discard_thumbnail(client, bucket, thumb_path):
    """Best-effort removal of a thumbnail whose row was never written (Q3): one
    remove() call. Never raises — the caller is already handling the row's failure and
    re-raises that error unchanged; a thumbnail left behind here is logged, not fatal."""
    if not thumb_path:
        return
    try:
        client.storage.from_(bucket).remove([thumb_path])
    except Exception as exc:   # the row's own error matters more; this one is logged
        logger.warning('Orphan thumbnail %s not removed: %s: %s',
                       thumb_path, type(exc).__name__, exc)
