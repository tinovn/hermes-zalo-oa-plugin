"""Chặn MỌI câu hệ thống của Hermes trước khi tới khách Zalo OA.

Bộ regex gõ tay (``message_filtering`` / ``outbound_scrub``) luôn chậm hơn Hermes một nhịp: 23/12 khách
Palm City vẫn nhận "↪ Redirected current run. I'll adjust using your correction." (tin báo bận) và
"Your request was not processed. Send it again…" (viết cứng trong ``agent/turn_failure_copy.py``).

Module này sinh tập mẫu từ CHÍNH bản Hermes đang chạy, không gõ tay:
  * mọi câu trong ``locales/<ngôn ngữ>.yaml`` thuộc các nhóm có thể đi ra chat (``NAMESPACES``),
    với ngôn ngữ ``en`` và ngôn ngữ đang bật (``display.language``);
  * mọi hằng chuỗi của ``agent.turn_failure_copy`` (câu báo lỗi viết cứng).
Mỗi câu thành một regex: ``{placeholder}`` → khớp bất kỳ, khoảng trắng → khớp mọi khoảng trắng. Câu có
dưới ``MIN_LETTERS`` chữ cái Latin bị bỏ qua (dễ bắt nhầm câu thật); câu toàn placeholder
(``{head}{detail}{tail}``) được bắt qua từng mảnh của nó.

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
# Khoảng cho một placeholder: trong một dòng, tối đa 300 ký tự — chặn backtracking dài (event loop không bị treo).
_GAP = r"[^\n]{0,300}?"
_JOIN = r"[\s\S]{0,300}?"  # giữa hai mảnh: có thể qua dòng mới (câu nhiều dòng), vẫn giới hạn độ dài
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


def _regex(text: str) -> "re.Pattern[str]":
    """Mẫu xoá NGUYÊN DÒNG chứa câu hệ thống (cả giá trị placeholder ở đầu/cuối câu, vd "{error}" có tiếng
    Việt) — không để lại mảnh nào của câu hệ thống như thể đó là câu trả lời thật."""
    parts = [p.strip() for p in _PLACEHOLDER_RE.split(text)]
    body = _JOIN.join(re.sub(r"(?:\\\s|\\\n| )+", r"\\s+", re.escape(p)) for p in parts if p)
    return re.compile(r"^" + _GAP + body + r"[^\n]*$", re.IGNORECASE | re.MULTILINE)


def _fold(text: str) -> str:
    return re.sub(r"\s+", " ", text).lower()


def _anchor(text: str) -> str:
    """Mảnh chữ cố định dài nhất của câu: phải có trong tin thì mới chạy regex (lọc nhanh, tuyến tính)."""
    return max((_fold(p).strip() for p in _PLACEHOLDER_RE.split(text)), key=len)


@dataclass(frozen=True)
class Template:
    key: str
    resend: bool
    pattern: "re.Pattern[str]"
    anchor: str = ""


class NoticeMatcher:
    def __init__(self, templates: List[Template]):
        # Mẫu dài trước: xoá câu đầy đủ trước khi mảnh ngắn của nó kịp cắt dở.
        self.templates = sorted(templates, key=lambda t: -len(t.pattern.pattern))

    def filter(self, text: str) -> Tuple[Optional[str], bool]:
        """(văn bản còn gửi được hoặc None, có phải câu báo tin chưa xử lý không).

        Không khớp mẫu nào → (text, False) nguyên vẹn. Khớp → xoá phần khớp; phần còn lại là câu trả lời
        thật (có dấu tiếng Việt) thì giữ, còn lại tiếng Anh/rỗng (vd "Details: …") thì bỏ cả tin."""
        cleaned, hits, folded = text, [], _fold(text)
        for tpl in self.templates:
            if tpl.anchor not in folded:
                continue
            if tpl.pattern.search(cleaned):
                hits.append(tpl)
                cleaned = tpl.pattern.sub("", cleaned)
        if not hits:
            return text, False
        resend = any(t.resend for t in hits)
        cleaned = re.sub(r"\n{3,}", "\n\n", cleaned).strip()
        if cleaned and _VN_RE.search(cleaned):
            return cleaned, False
        return None, resend


def build(catalog: Dict[str, str], constants: Dict[str, str]) -> NoticeMatcher:
    templates = [Template(k, bool(_RESEND_RE.search(k)), _regex(v), _anchor(v))
                 for k, v in catalog.items() if eligible(k, v)]
    templates += [Template("turn_failure_copy." + k, True, _regex(v), _anchor(v))
                  for k, v in constants.items() if long_enough(v)]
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
    catalog, constants = dict(BASELINE), {}
    try:
        more, constants = hermes_sources()
        catalog.update(more)
        _complete = True
    except Exception as e:
        logger.error("[zalo-oa] không đọc được câu hệ thống của Hermes (%s) — tạm dùng bộ tối thiểu %d câu, "
                     "thử lại sau %ds", e, len(BASELINE), RETRY_SECONDS)
        _complete = False
    _matcher, _built_at = build(catalog, constants), time.monotonic()
    if _complete:
        logger.info("[zalo-oa] bộ chặn câu hệ thống Hermes: %d mẫu", len(_matcher.templates))
    return _matcher
