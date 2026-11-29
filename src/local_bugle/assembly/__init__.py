"""Assembly: PaperAssembler renders chapters into a newspaper-styled PDF + EPUB."""

from local_bugle.assembly.assembler import MASTHEAD_TITLE, AssemblyError, PaperAssembler
from local_bugle.assembly.layout import IPAD_PORTRAIT, PHONE_PORTRAIT, LayoutProfile

__all__ = [
    "IPAD_PORTRAIT",
    "MASTHEAD_TITLE",
    "PHONE_PORTRAIT",
    "AssemblyError",
    "LayoutProfile",
    "PaperAssembler",
]
