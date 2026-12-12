"""Single-frame candidates from the live347 Body OCR (absolute x, y, w, h)."""
from dataclasses import dataclass

from monthly_shop_ocr import _text, read_limit, read_number


@dataclass(frozen=True)
class OcrBlock:
    text: str
    score: float
    box: tuple[float, float, float, float]

    @property
    def x(self):
        return self.box[0]

    @property
    def cy(self):
        return self.box[1] + self.box[3] / 2


@dataclass(frozen=True)
class Issue:
    field: str
    code: str
    blocks: tuple[OcrBlock, ...] = ()


@dataclass(frozen=True)
class CatalogRow:
    title_text: str | None
    name_blocks: tuple[OcrBlock, ...]
    unit_price: int | None
    limit_kind: str
    limit_value: int | None
    price_verified: bool
    title_verified: bool
    anchor_block: OcrBlock
    price_blocks: tuple[OcrBlock, ...]
    limit_blocks: tuple[OcrBlock, ...]
    issues: tuple[Issue, ...]


@dataclass(frozen=True)
class CatalogRead:
    rows: tuple[CatalogRow, ...]
    issues: tuple[Issue, ...]
    ungrouped_blocks: tuple[OcrBlock, ...]


def _body_blocks(blocks):
    if not isinstance(blocks, (list, tuple)):
        raise ValueError('Body OCR must be a list or tuple of block dictionaries')
    result = []
    for index, raw in enumerate(blocks):
        if not isinstance(raw, dict):
            raise ValueError(f'blocks[{index}] must be a dictionary')
        text, score, box = raw.get('text'), raw.get('score'), raw.get('box')
        if not isinstance(text, str):
            raise ValueError(f'blocks[{index}].text must be a string, got {text!r}')
        if type(score) not in (int, float) or not 0 <= score <= 1:
            raise ValueError(f'blocks[{index}].score must be in [0, 1], got {score!r}')
        if (not isinstance(box, (list, tuple)) or len(box) != 4
                or any(type(v) not in (int, float) for v in box)):
            raise ValueError(f'blocks[{index}].box must be numeric (x, y, w, h), got {box!r}')
        x, y, w, h = box
        if not (130 <= x < 680 and 465 <= y < 1000 and 0 < w <= 680 - x and 0 < h <= 1000 - y):
            raise ValueError(f'blocks[{index}].box must fit Body (130, 465, 550, 535), got {box!r}')
        if text.strip():
            result.append(OcrBlock(text, score, tuple(box)))
    return tuple(sorted(result, key=lambda b: (b.cy, b.x)))


def _title(names, anchor):
    primary = tuple(b for b in names if anchor.cy - b.cy <= 57)
    if not primary:
        return None, 'title_missing_or_above_body' if anchor.cy < 525 else 'title_missing'
    if any(b.box[1] <= 467 for b in names):
        return None, 'title_clipped_at_body_top'
    if len(primary) != 1 or len(names) > 2:
        return None, 'ambiguous_title_blocks'
    last = primary[0]
    if _text(last.text).startswith('['):
        return None, 'title_second_line_missing'
    if len(names) == 2:
        first = names[0]
        first_text = _text(first.text)
        if not (17 <= last.cy - first.cy <= 34 and first_text.startswith('[') and first_text.endswith(']')):
            return None, 'unsupported_title_group'
    text = '\n'.join(b.text for b in names)
    return text, 'low_confidence_title' if any(b.score < .9 for b in names) else None


def read_catalog_rows(blocks):
    """Read one Body OCR block list. None means unknown except sold_out.limit_value.

    The decoded limit describes the displayed limit kind only. The report carries
    uncoupled blocks and page-level issues separately from field-level row issues.
    """
    body = _body_blocks(blocks)
    anchors = tuple(b for b in body if 155 <= b.x <= 175 and _text(b.text) == '所需')
    if not anchors:
        return CatalogRead((), (Issue('row', 'no_price_anchor'),), body)

    rows = []
    used = set(anchors)
    for anchor in anchors:
        conflicts = tuple(b for b in anchors if b is not anchor and abs(b.cy - anchor.cy) <= 90)
        if conflicts:
            issues = tuple(Issue(field, 'overlapping_price_anchors', (anchor, *conflicts))
                           for field in ('title_text', 'unit_price', 'limit'))
            rows.append(CatalogRow(None, (), None, 'unknown', None, False, False,
                                   anchor, (), (), issues))
            continue

        names = tuple(b for b in body if 140 <= b.x <= 172 and b.box[2] >= 20
                      and 27 <= anchor.cy - b.cy <= 84)
        continuations = tuple(b for b in body if 200 <= b.x < 530
                              and any(abs(b.cy-n.cy)<=4 and -16<=b.x-(n.x+n.box[2])<=20 for n in names))
        names = tuple(sorted((*names,*continuations),key=lambda b:(b.cy,b.x)))
        # Price and limit share a baseline column; text in the button and cap
        # columns cannot be an amount, even when the OCR reads it as digits.
        prices = tuple(b for b in body if 245 <= b.x <= 385 and abs(b.cy - anchor.cy) <= 8)
        limits = tuple(b for b in body if 245 <= b.x <= 385 and 24 <= b.cy - anchor.cy <= 43)
        used.update((*names, *prices, *limits))
        issues = []
        title, title_issue = _title(names, anchor)
        if title_issue:
            issues.append(Issue('title_text', title_issue, names or (anchor,)))

        price = None
        if anchor.score < .9:
            issues.append(Issue('unit_price', 'low_confidence_price_anchor', (anchor,)))
        if len(prices) != 1:
            code = 'multiple_price_candidates' if prices else 'same_line_price_missing'
            issues.append(Issue('unit_price', code, prices or (anchor,)))
        elif prices[0].score < .9:
            issues.append(Issue('unit_price', 'low_confidence_price', prices))
        else:
            amount = prices[0]
            try:
                value = read_number([{'text': amount.text, 'score': amount.score}])
            except ValueError:
                issues.append(Issue('unit_price', 'price_not_pure_number', prices))
            else:
                if anchor.score >= .9:
                    price = value

        kind, limit = 'unknown', None
        if len(limits) != 1:
            if limits:
                code = 'multiple_limit_candidates'
            else:
                code = 'limit_below_body' if anchor.cy + 43 + 13 > 1000 else 'limit_missing'
            issues.append(Issue('limit', code, limits or (anchor,)))
        elif limits[0].score < .9:
            issues.append(Issue('limit', 'low_confidence_limit', limits))
        else:
            try:
                kind, limit = read_limit([{'text': limits[0].text, 'score': limits[0].score}])
            except ValueError:
                issues.append(Issue('limit', 'unrecognized_limit', limits))

        rows.append(CatalogRow(title, names, price, kind, limit, price is not None, title_issue is None,
                               anchor, prices, limits, tuple(issues)))

    ungrouped = tuple(b for b in body if b not in used)
    trailing = tuple(b for b in ungrouped if 140 <= b.x <= 172 and b.box[2] >= 20 and b.cy >= 934)
    issues = (Issue('row', 'bottom_title_without_price_anchor', trailing),) if trailing else ()
    return CatalogRead(tuple(rows), issues, ungrouped)
