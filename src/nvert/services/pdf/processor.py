import logging
from pathlib import Path

import pikepdf

from nvert.services.errors import DocumentError
from nvert.services.modes import ImageMode
from nvert.services.pdf.content import patch_content_stream
from nvert.services.pdf.images import patch_image

logger = logging.getLogger(__name__)


class PdfProcessor:
    """Invert all colors in a PDF without rasterizing any content."""

    def invert(self, source: Path, dest: Path, *, images: ImageMode) -> None:
        """Invert all colors in *source* and write the result to *dest*."""
        try:
            with pikepdf.open(source) as pdf:
                visited: set[tuple[int, int]] = set()
                for page in pdf.pages:
                    self._process_page(page, pdf, images, visited)
                pdf.save(dest, compress_streams=True)
        except pikepdf.PdfError as error:
            raise DocumentError(f"cannot process {source}: {error}") from error
        logger.info("Saved inverted PDF to %s", dest)

    def _process_page(
        self,
        page: pikepdf.Page,
        pdf: pikepdf.Pdf,
        images: ImageMode,
        visited: set[tuple[int, int]],
    ) -> None:
        new_bytes = pikepdf.unparse_content_stream(
            patch_content_stream(pikepdf.parse_content_stream(page))
        )

        # The paper itself is not drawn, so paint it black first; otherwise inverted
        # black content would turn white on a white page. q/Q keeps the fill color local.
        x0, y0, x1, y1 = (float(v) for v in page.mediabox)
        background = f"q 0 g {x0} {y0} {x1 - x0} {y1 - y0} re f Q\n".encode()
        page.obj["/Contents"] = pikepdf.Stream(pdf, background + new_bytes)

        resources = page.obj.get("/Resources")
        if resources is not None:
            self._process_resources(resources, pdf, images, visited)

    def _process_resources(
        self,
        resources: pikepdf.Object,
        pdf: pikepdf.Pdf,
        images: ImageMode,
        visited: set[tuple[int, int]],
    ) -> None:
        xobjects = resources.get("/XObject")
        if xobjects is None:
            return

        for name in xobjects.keys():  # noqa: SIM118 - pikepdf Dictionary iteration is untyped
            xobj = xobjects[name]

            # Shared XObjects are reachable from several pages; invert them only once.
            if xobj.is_indirect:
                if xobj.objgen in visited:
                    continue
                visited.add(xobj.objgen)

            subtype = str(xobj.get("/Subtype", ""))
            if subtype == "/Image":
                patch_image(xobj, images)
            elif subtype == "/Form":
                self._process_form(xobj, pdf, images, visited)

    def _process_form(
        self,
        form: pikepdf.Object,
        pdf: pikepdf.Pdf,
        images: ImageMode,
        visited: set[tuple[int, int]],
    ) -> None:
        form.write(
            pikepdf.unparse_content_stream(patch_content_stream(pikepdf.parse_content_stream(form)))
        )
        nested = form.get("/Resources")
        if nested is not None:
            self._process_resources(nested, pdf, images, visited)
