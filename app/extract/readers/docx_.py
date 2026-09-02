"""Word documents (.docx): paragraphs, table cells, and hyperlink targets.

This reader exists because of defect 2 - ``.docx`` was missing from the original
script's supported extensions, so ``emails-emploi.docx`` was skipped in silence.

Hyperlink relationship targets matter here: in Word, an address is frequently
displayed as a person's name with the real ``mailto:`` address hidden in the
relationship, so paragraph text alone would miss it.
"""

from __future__ import annotations

from collections.abc import Iterator
from pathlib import Path


def read(path: Path) -> Iterator[str]:
    import docx

    document = docx.Document(str(path))

    for paragraph in document.paragraphs:
        if "@" in paragraph.text:
            yield paragraph.text

    for table in document.tables:
        for row in table.rows:
            for cell in row.cells:
                if "@" in cell.text:
                    yield cell.text

    # mailto: targets carried in the document's relationships.  In Word an
    # address is often displayed as a person's name with the real address only
    # in the hyperlink, so paragraph text alone misses it.
    yield from _hyperlink_targets(document)


def _hyperlink_targets(document: object) -> Iterator[str]:
    """Addresses hiding in hyperlink relationships.

    ``target_ref`` is the documented accessor; ``_target`` is a private
    attribute this used to reach for directly, with no test, so a python-docx
    change would have silently dropped every hyperlink-only address.
    """
    part = getattr(document, "part", None)
    package = getattr(part, "package", None)
    if package is None:
        return
    for package_part in package.parts:
        rels = getattr(package_part, "rels", None)
        if rels is None:
            continue
        for rel in rels.values():
            target = ""
            try:
                target = str(rel.target_ref or "")
            except (AttributeError, ValueError):
                target = str(getattr(rel, "_target", "") or "")
            if "@" in target:
                yield target
