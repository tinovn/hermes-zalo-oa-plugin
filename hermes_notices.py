"""Chặn MỌI câu hệ thống của Hermes trước khi tới khách Zalo OA.

Bộ regex gõ tay (``message_filtering`` / ``outbound_scrub``) luôn chậm hơn Hermes một nhịp: 23/12 khách
Palm City vẫn nhận "↪ Redirected current run. I'll adjust using your correction." (tin báo bận) và
"Your request was not processed. Send it again…" (viết cứng trong ``agent/turn_failure_copy.py``).

Module này sinh tập mẫu từ CHÍNH bản Hermes đang chạy, không gõ tay:
  * mọi câu trong ``locales/<ngôn ngữ>.yaml`` thuộc các nhóm có thể đi ra chat (``NAMESPACES``),
    với ngôn ngữ ``en`` và ngôn ngữ đang bật (``display.language``);
  * mọi hằng chuỗi của ``agent.turn_failure_copy`` (câu báo lỗi viết cứng).
Mỗi câu thành các mảnh chữ cố định theo thứ tự (``{placeholder}`` là khoảng trống không giới hạn); khớp bằng
``str.find`` lần lượt trên bản chữ thường/gộp khoảng trắng — tuyến tính, không có kiểu "dài quá thì cho qua".
Khớp thì xoá các dòng chứa câu; câu mở đầu/kết thúc bằng placeholder thì xoá từ đầu tin / tới hết tin. Câu có dưới
``MIN_LETTERS`` chữ cái Latin bị bỏ qua (dễ bắt nhầm câu thật); câu toàn placeholder (``{head}{detail}{tail}``)
được bắt qua từng mảnh của nó.

``build`` và ``NoticeMatcher`` thuần (test không cần Hermes); ``hermes_sources`` đọc Hermes.
"""

from __future__ import annotations

import logging
import re
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Dict, Iterable, List, Optional, Tuple

logger = logging.getLogger(__name__)

# Nhóm câu Hermes có thể gửi vào một chat. Bỏ cli/tips/explainer (chỉ ở terminal).
NAMESPACES = ("gateway", "platform", "approval", "slash", "shared", "commands", "plan_usage", "display", "baseline")
MIN_LETTERS = 12
# Câu báo "tin của khách chưa được xử lý" → thay bằng câu tiếng Việt mời nhắn lại; câu khác → bỏ.
_RESEND_RE = re.compile(r"drain|another_turn|setup_timeout|rejected|errors\.|fail|not_processed|interrupted|unavailable|NOTICE",
                        re.IGNORECASE)
_PLACEHOLDER_RE = re.compile(r"\{[^{}]*\}")
RETRY_SECONDS = 300
# Bộ tối thiểu LUÔN bật, kể cả khi không đọc được Hermes: các câu đã từng lọt tới khách (23/12) và họ tin báo bận.
BASELINE = {
    "baseline.busy.redirected": "↪ Redirected current run. I'll adjust using your correction.",
    "baseline.busy.steered": "⏩ Steered into current run. Your message arrives after the next tool call.",
    "baseline.busy.queued": "⏳ Queued for the next turn. I'll respond once the current task finishes.",
    "baseline.busy.interrupting": "⚡ Interrupting current task. I'll respond to your message shortly.",
    "baseline.FAILED_TURN_NOTICE": "Your request was not processed. Send it again if you still want me to carry it out.",
    "baseline.PARTIAL_FAILED_TURN_NOTICE": "This turn did not complete. Some actions may already have run; verify their effects before resending.",
}
_VN_RE = re.compile(r"[àáảãạăằắẳẵặâầấẩẫậèéẻẽẹêềếểễệìíỉĩịòóỏõọôồốổỗộơờớởỡợùúủũụưừứửữựỳýỷỹỵđ]", re.IGNORECASE)


def _letters(text: str) -> int:
    return len(re.sub(r"[^A-Za-z]", "", _PLACEHOLDER_RE.sub("", text)))


def long_enough(text: str) -> bool:
    """Đủ chữ cái Latin (không tính placeholder) để chặn mà không bắt nhầm câu trả lời thật."""
    return _letters(text) >= MIN_LETTERS


def eligible(key: str, text: str) -> bool:
    """Câu catalog có được đưa vào bộ chặn không (đúng nhóm chat và đủ dài để không bắt nhầm)."""
    return key.split(".")[0] in NAMESPACES and long_enough(text)


def _fold(text: str) -> str:
    return re.sub(r"\s+", " ", text).lower()


def _normalize(text: str) -> Tuple[str, List[int]]:
    """Chữ thường + gộp khoảng trắng, kèm vị trí gốc của từng ký tự (để xoá đúng đoạn trong tin gốc)."""
    out: List[str] = []
    where: List[int] = []
    space = False
    for i, ch in enumerate(text):
        if ch.isspace():
            if space:
                continue
            out.append(" ")
            space = True
        else:
            low = ch.lower()
            out.append(low if len(low) == 1 else ch)
            space = False
        where.append(i)
    return "".join(out), where


@dataclass(frozen=True)
class Template:
    """Một câu hệ thống: các mảnh chữ cố định theo thứ tự (placeholder là khoảng trống không giới hạn)."""
    key: str
    resend: bool
    fragments: Tuple[str, ...]
    lead: bool   # câu mở đầu bằng placeholder → xoá từ ĐẦU TIN (giá trị không có ranh giới tin cậy)
    trail: bool  # câu kết thúc bằng placeholder → xoá tới HẾT TIN (giá trị có thể nhiều dòng, cả dòng trống)

    @property
    def anchor(self) -> str:
        return max(self.fragments, key=len)


def _template(key: str, text: str, resend: bool) -> Template:
    parts = _PLACEHOLDER_RE.split(text)
    has_ph = len(parts) > 1
    frags = tuple(f for f in (_fold(p).strip() for p in parts) if f)
    letters = lambda p: len(re.sub(r"[^A-Za-z]", "", p))  # noqa: E731
    return Template(key, resend, frags, has_ph and letters(parts[0]) == 0, has_ph and letters(parts[-1]) == 0)


def _span(tpl: Template, norm: str) -> Optional[Tuple[int, int]]:
    """Tìm lần lượt từng mảnh bằng str.find — tuyến tính, không giới hạn khoảng cách (không có kiểu
    "giá trị dài quá thì không khớp, cho qua")."""
    pos, first = 0, None
    for frag in tpl.fragments:
        i = norm.find(frag, pos)
        if i < 0:
            return None
        first = i if first is None else first
        pos = i + len(frag)
    return first, pos


def _region(text: str, tpl: Template, start: int, end: int) -> Tuple[int, int]:
    """Đoạn cần xoá trong tin gốc: các dòng chứa câu; placeholder đầu/cuối câu → từ đầu tin / tới hết tin."""
    start = 0 if tpl.lead else text.rfind("\n", 0, start) + 1
    if tpl.trail:
        end = len(text)
    else:
        cut = text.find("\n", end)
        end = len(text) if cut < 0 else cut
    return start, end


class NoticeMatcher:
    MAX_HITS = 50  # một tin không thể chứa quá nhiều câu hệ thống; chặn vòng lặp bất thường

    def __init__(self, templates: List[Template]):
        # Câu dài trước: xoá câu đầy đủ trước khi mảnh ngắn của nó kịp cắt dở.
        self.templates = sorted(templates, key=lambda t: -sum(len(f) for f in t.fragments))

    def filter(self, text: str) -> Tuple[Optional[str], bool]:
        """(văn bản còn gửi được hoặc None, có phải câu báo tin chưa xử lý không).

        Không khớp câu nào → (text, False) nguyên vẹn. Khớp → xoá các dòng/đoạn chứa câu; phần còn lại có dấu
        tiếng Việt (câu trả lời thật) thì giữ, còn lại tiếng Anh/rỗng (vd "Details: …") thì bỏ cả tin."""
        cleaned, hits = text, []
        norm, where = _normalize(cleaned)
        for tpl in self.templates:
            while len(hits) < self.MAX_HITS and tpl.anchor in norm:
                found = _span(tpl, norm)
                if found is None:
                    break
                s, e = _region(cleaned, tpl, where[found[0]], where[found[1] - 1] + 1)
                cleaned = cleaned[:s] + cleaned[e:]
                hits.append(tpl)
                norm, where = _normalize(cleaned)
        if not hits:
            return text, False
        resend = any(t.resend for t in hits)
        if len(hits) >= self.MAX_HITS:  # chạm trần: không gửi phần đã xoá dở
            return None, resend
        cleaned = re.sub(r"\n{3,}", "\n\n", cleaned).strip()
        if cleaned and _VN_RE.search(cleaned):
            return cleaned, False
        return None, resend


def build(catalog: Dict[str, str], constants: Dict[str, str]) -> NoticeMatcher:
    templates = [_template(k, v, bool(_RESEND_RE.search(k)))
                 for k, v in catalog.items() if isinstance(v, str) and eligible(k, v)]
    templates += [_template("turn_failure_copy." + k, v, True)
                  for k, v in constants.items() if isinstance(v, str) and long_enough(v)]
    return NoticeMatcher(templates)


def _flatten(node, prefix: str = "") -> Iterable[Tuple[str, str]]:
    if isinstance(node, dict):
        for k, v in node.items():
            yield from _flatten(v, "%s.%s" % (prefix, k) if prefix else str(k))
    elif isinstance(node, str):
        yield prefix, node


def hermes_sources() -> Tuple[Dict[str, str], Dict[str, str]]:
    """Đọc từ bản Hermes đang chạy: catalog (en + ngôn ngữ đang bật, gộp) và hằng chuỗi báo lỗi viết cứng."""
    import agent
    import agent.turn_failure_copy as copy

    locales = Path(agent.__file__).resolve().parent.parent / "locales"
    try:
        from agent.i18n import get_language
        langs = ["en"] + [l for l in [get_language()] if l and l != "en"]
    except Exception:
        langs = ["en"]
    catalog: Dict[str, str] = {}
    for lang in langs:
        try:
            from agent.i18n_layers import parse_locale_file
            flat = parse_locale_file(locales / ("%s.yaml" % lang))
        except Exception:
            import yaml
            with open(locales / ("%s.yaml" % lang), encoding="utf-8") as f:
                flat = dict(_flatten(yaml.safe_load(f) or {}))
        for k, v in flat.items():
            catalog.setdefault(k if lang == "en" else "%s@%s" % (k, lang), v)
    constants = {k: v for k, v in vars(copy).items() if isinstance(v, str) and not k.startswith("__")}
    return catalog, constants


_matcher: Optional[NoticeMatcher] = None
_built_at = 0.0
_complete = False


def matcher() -> NoticeMatcher:
    """Bộ chặn của tiến trình. Đọc Hermes lỗi → vẫn chặn bằng BASELINE, log lỗi, thử dựng lại sau
    RETRY_SECONDS (không kẹt vĩnh viễn ở bộ tối thiểu)."""
    global _matcher, _built_at, _complete
    if _matcher is not None and (_complete or time.monotonic() - _built_at < RETRY_SECONDS):
        return _matcher
    try:
        more, constants = hermes_sources()
        built = build(dict(BASELINE, **more), constants)
        _matcher, _complete = built, True  # chỉ coi là đủ SAU khi dựng xong
    except Exception as e:
        logger.error("[zalo-oa] không đọc được câu hệ thống của Hermes (%s) — tạm dùng bộ tối thiểu %d câu, "
                     "thử lại sau %ds", e, len(BASELINE), RETRY_SECONDS)
        _matcher, _complete = build(dict(BASELINE), {}), False
    _built_at = time.monotonic()
    if _complete:
        logger.info("[zalo-oa] bộ chặn câu hệ thống Hermes: %d mẫu", len(_matcher.templates))
    return _matcher
