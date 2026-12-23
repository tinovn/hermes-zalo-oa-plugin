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
from dataclasses import dataclass
from pathlib import Path
from typing import Dict, Iterable, List, Optional, Tuple

logger = logging.getLogger(__name__)

# Nhóm câu Hermes có thể gửi vào một chat. Bỏ cli/tips/explainer (chỉ ở terminal).
NAMESPACES = ("gateway", "platform", "approval", "slash", "shared", "commands", "plan_usage", "display")
MIN_LETTERS = 12
# Câu báo "tin của khách chưa được xử lý" → thay bằng câu tiếng Việt mời nhắn lại; câu khác → bỏ.
_RESEND_RE = re.compile(r"drain|another_turn|setup_timeout|rejected|errors\.|fail|not_processed|interrupted|unavailable|NOTICE",
                        re.IGNORECASE)
_PLACEHOLDER_RE = re.compile(r"\{[^{}]*\}")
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
    parts = [p.strip() for p in _PLACEHOLDER_RE.split(text)]
    body = r"[\s\S]*?".join(re.escape(p).replace(r"\ ", " ") for p in parts if p)
    body = re.sub(r"(?:\\\n| )+", r"\\s+", body)
    return re.compile(body, re.IGNORECASE)


@dataclass(frozen=True)
class Template:
    key: str
    resend: bool
    pattern: "re.Pattern[str]"


class NoticeMatcher:
    def __init__(self, templates: List[Template]):
        # Mẫu dài trước: xoá câu đầy đủ trước khi mảnh ngắn của nó kịp cắt dở.
        self.templates = sorted(templates, key=lambda t: -len(t.pattern.pattern))

    def filter(self, text: str) -> Tuple[Optional[str], bool]:
        """(văn bản còn gửi được hoặc None, có phải câu báo tin chưa xử lý không).

        Không khớp mẫu nào → (text, False) nguyên vẹn. Khớp → xoá phần khớp; phần còn lại là câu trả lời
        thật (có dấu tiếng Việt) thì giữ, còn lại tiếng Anh/rỗng (vd "Details: …") thì bỏ cả tin."""
        cleaned, hits = text, []
        for tpl in self.templates:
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
    templates = [Template(k, bool(_RESEND_RE.search(k)), _regex(v)) for k, v in catalog.items() if eligible(k, v)]
    templates += [Template("turn_failure_copy." + k, True, _regex(v))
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


def matcher() -> NoticeMatcher:
    """Bộ chặn dựng một lần cho mỗi tiến trình. Không đọc được Hermes → bộ rỗng + log lỗi (bộ lọc cũ vẫn chạy)."""
    global _matcher
    if _matcher is None:
        try:
            catalog, constants = hermes_sources()
            _matcher = build(catalog, constants)
            logger.info("[zalo-oa] bộ chặn câu hệ thống Hermes: %d mẫu", len(_matcher.templates))
        except Exception as e:  # pragma: no cover - chỉ xảy ra khi Hermes đổi cấu trúc
            logger.error("[zalo-oa] không dựng được bộ chặn câu hệ thống Hermes: %s", e)
            _matcher = NoticeMatcher([])
    return _matcher
