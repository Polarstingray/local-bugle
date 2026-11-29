"""Page geometry and typography for an assembled paper (Req. §3.4).

:class:`PaperAssembler` takes a :class:`LayoutProfile` instead of a hard-coded
size. The default, :data:`IPAD_PORTRAIT`, suits an iPad-class screen: 768 x 1024
points, the same 3:4 portrait shape as the logical iPad display. Sizing pages
per export target is a later, additive change (design §8): build another
profile and hand it to a second assembler.
"""

from __future__ import annotations

from dataclasses import dataclass, replace

__all__ = ["IPAD_PORTRAIT", "PHONE_PORTRAIT", "LayoutProfile"]


@dataclass(frozen=True, slots=True)
class LayoutProfile:
    """Page size, margins, column grid and fonts (all lengths in PostScript points).

    Fonts must be names reportlab knows. The 14 standard PDF fonts are always
    available (Times-Roman, Times-Bold, Times-Italic, Helvetica, ...).
    """

    name: str = "ipad-portrait"
    page_width: float = 768.0
    page_height: float = 1024.0
    margin_top: float = 48.0
    margin_bottom: float = 48.0
    margin_left: float = 44.0
    margin_right: float = 44.0
    columns: int = 2
    column_gap: float = 20.0
    masthead_height: float = 132.0
    masthead_font: str = "Times-Bold"
    masthead_size: float = 52.0
    headline_font: str = "Times-Bold"
    headline_size: float = 21.0
    body_font: str = "Times-Roman"
    body_size: float = 12.5
    body_leading: float = 16.5
    italic_font: str = "Times-Italic"
    meta_font: str = "Helvetica"
    meta_size: float = 9.0

    def __post_init__(self) -> None:
        if self.page_width <= 0 or self.page_height <= 0:
            raise ValueError("page dimensions must be positive")
        if self.columns < 1:
            raise ValueError("columns must be >= 1")
        if min(self.margin_top, self.margin_bottom, self.margin_left, self.margin_right) < 0:
            raise ValueError("margins must be >= 0")
        if self.column_gap < 0:
            raise ValueError("column_gap must be >= 0")
        if self.column_width <= 36:
            raise ValueError("margins/columns leave no usable column width")
        if self.body_height - self.masthead_height <= 72:
            raise ValueError("margins/masthead leave no usable body height")

    @property
    def page_size(self) -> tuple[float, float]:
        return (self.page_width, self.page_height)

    @property
    def body_width(self) -> float:
        return self.page_width - self.margin_left - self.margin_right

    @property
    def body_height(self) -> float:
        return self.page_height - self.margin_top - self.margin_bottom

    @property
    def column_width(self) -> float:
        gaps = self.column_gap * (self.columns - 1)
        return (self.body_width - gaps) / self.columns

    def column_x(self, index: int) -> float:
        """Left edge of column ``index`` (0-based)."""
        return self.margin_left + index * (self.column_width + self.column_gap)

    def with_overrides(self, **changes: object) -> LayoutProfile:
        """Return a copy with some fields changed (validated again)."""
        return replace(self, **changes)  # type: ignore[arg-type]


#: Default profile: iPad-class portrait page, two newspaper columns.
IPAD_PORTRAIT = LayoutProfile()

#: Narrow single-column profile for phones (not wired to any destination yet).
PHONE_PORTRAIT = LayoutProfile(
    name="phone-portrait",
    page_width=390.0,
    page_height=844.0,
    margin_top=28.0,
    margin_bottom=28.0,
    margin_left=22.0,
    margin_right=22.0,
    columns=1,
    masthead_height=96.0,
    masthead_size=32.0,
    headline_size=18.0,
    body_size=12.0,
    body_leading=16.0,
)
