"""Báo người trực khi câu trả lời cho khách OA gửi hỏng hẳn.

Vì sao phải có (OA VNNIC Đà Nẵng, từ 22/11): 3/40 lượt trả lời bị Zalo từ chối
``-200 Send message failed`` — plugin gửi lại không trích dẫn, gateway gửi lại
bản text thuần, vẫn hỏng. Hai khách mới không bao giờ nhận được câu trả lời và
KHÔNG AI biết. Chưa rõ nguyên nhân -200, nên việc trước mắt là: hỏng hẳn thì
báo ngay người trực để trả lời tay trong OA Manager, và log đủ để dò sau.

Ba ràng buộc, đừng phá:

1. **Không bao giờ làm hỏng đường gửi cho khách.** Mọi bước nuốt lỗi, việc báo
   chạy nền (adapter tạo task), không đệ quy: tin báo đi qua chính OA thì gắn
   ``NO_ALERT`` và chỉ gửi cho chủ OA — chat của chủ không bao giờ sinh cảnh báo.
2. **Một chat tối đa một cảnh báo / ``ALERT_DEDUPE_S``.** Gateway gọi ``send()``
   hai lần cho một câu trả lời (bản thường + bản text thuần), tin dài hỏng theo
   từng đoạn. Chờ ``ALERT_GRACE_S`` rồi mới báo: bản gửi lại thành công thì
   adapter huỷ cảnh báo — chỉ báo khi hỏng HẲN.
3. **Câu cảnh báo không mở đầu bằng emoji.** Kênh zalo-personal coi tin mở đầu
   bằng ⚠/ℹ… là thông báo hệ thống và bỏ ở mọi chat không phải DM của chủ, mà
   vẫn trả ``success`` kèm ``raw_response.dropped`` — cảnh báo biến mất âm
   thầm. Vì thế ``delivered`` coi ``dropped`` là CHƯA báo được, thử kênh sau.

Module gần như thuần: chỉ chạm ``gateway.run`` (nạp muộn, trong try) để tìm
adapter zalo-personal đang chạy cùng gateway.
"""

from __future__ import annotations

import datetime
import logging
import os
import re
import time
from collections import OrderedDict
from typing import Any, Dict, List, Optional, Tuple

logger = logging.getLogger(__name__)

# Chờ gateway gửi lại bản text thuần (ngay sau lần hỏng đầu) trước khi báo.
ALERT_GRACE_S = 20.0
ALERT_DEDUPE_S = 600.0
# Trần số chat theo dõi — OA mở cho người lạ, không để sổ phình.
_MAX_CHATS = 500
_INBOUND_KEEP_CHARS = 1000
CUSTOMER_TEXT_MAX = 200
REPLY_TEXT_MAX = 300
# Người trực ở Việt Nam; máy chủ (Docker) thường chạy UTC.
_VN_TZ = datetime.timezone(datetime.timedelta(hours=7))

# Khoá trong ``metadata`` của ``send()``: tin KHÔNG phải câu trả lời cho khách
# (câu bảo trì, lời chào, chính tin cảnh báo) — hỏng thì không báo.
NO_ALERT = "zalo_oa_no_alert"

ZALO_PERSONAL = "zalo-personal"
OA_OWNER = "oa:owner"
_OFF_VALUES = frozenset({"off", "none", "false", "0"})

# Lỗi Zalo đã qua adapter có dạng "[<mã>] <thông điệp>" (OaError.__str__),
# có khi kèm tiền tố ("hết lượt thử: [-32] ...").
_ZALO_ERR_RE = re.compile(r"\[(-?\d+)\]\s*(.*)", re.S)
_MEDIA_LABEL = {"image": "[ảnh]", "audio": "[tin thoại]", "video": "[video]", "file": "[tệp]"}


def mask_uid(uid: Any) -> str:
    """Chỉ giữ 6 ký tự cuối — đủ để tìm khách trong OA Manager, không lộ cả id."""
    return ".." + str(uid or "")[-6:]


def parse_send_error(error: Any) -> Tuple[Optional[int], str]:
    """``(mã Zalo | None, thông điệp)`` từ ``SendResult.error``."""
    text = str(error or "").strip()
    m = _ZALO_ERR_RE.search(text)
    if m:
        return int(m.group(1)), m.group(2).strip()
    return None, text or "không rõ lỗi"


def clip(text: Any, limit: int) -> str:
    """Gom về một dòng rồi cắt còn tối đa ``limit`` ký tự (kể cả dấu …)."""
    one_line = " ".join(str(text or "").split())
    if len(one_line) <= limit:
        return one_line
    return one_line[: max(0, limit - 1)].rstrip() + "…"


def inbound_summary(event_name: str, media_kind: str, text: str) -> str:
    """Tin khách nhắn, dạng ngắn cho cảnh báo: ảnh/sticker thành nhãn giữ chỗ."""
    if event_name == "user_send_sticker":
        label = "[sticker]"
    else:
        label = _MEDIA_LABEL.get(media_kind or "", "")
    return " ".join(p for p in (label, (text or "").strip()) if p)


def format_alert(
    *,
    oa_name: str,
    customer_name: str,
    chat_id: str,
    failed_at: float,
    error: Any,
    customer_text: str,
    reply_text: str,
) -> str:
    """Câu báo người trực: text thuần (Zalo không render markdown), không mở
    đầu bằng emoji — xem ràng buộc 3."""
    code, msg = parse_send_error(error)
    when = datetime.datetime.fromtimestamp(failed_at, _VN_TZ).strftime("%H:%M %d/%m")
    oa = f"OA {oa_name.strip()}" if (oa_name or "").strip() else "Zalo OA"
    who = clip(customer_name, 60) or "chưa rõ tên"
    reason = (
        f"Lỗi Zalo: {code} {clip(msg, 200)}" if code is not None else f"Lý do: {clip(msg, 200)}"
    )
    asked = clip(customer_text, CUSTOMER_TEXT_MAX)
    return "\n".join(
        [
            f"Cảnh báo ⚠️ {oa}: KHÔNG gửi được trả lời cho khách {who} "
            f"(mã {mask_uid(chat_id)}) lúc {when}.",
            reason,
            f"Khách nhắn: «{asked}»" if asked else "Khách nhắn: (bot không còn lưu tin của khách)",
            f"Bot định trả lời: «{clip(reply_text, REPLY_TEXT_MAX)}»",
            "Vào OA Manager trả lời tay cho khách.",
        ]
    )


def alert_plan(raw: Optional[str]) -> List[str]:
    """``ZALO_OA_ALERT_TO`` → các kênh thử lần lượt. ``[]`` = tắt báo.

    Kênh zalo-personal không với tới được thì lùi về chủ OA: mất cảnh báo tệ
    hơn nhận nhầm kênh.
    """
    value = (raw or "").strip()
    low = value.lower()
    if low in _OFF_VALUES:
        return []
    if low == OA_OWNER:
        return [OA_OWNER]
    if low == ZALO_PERSONAL:
        return [ZALO_PERSONAL, OA_OWNER]
    if low.startswith(ZALO_PERSONAL + ":") and value.split(":", 1)[1].strip():
        return [f"{ZALO_PERSONAL}:{value.split(':', 1)[1].strip()}", OA_OWNER]
    if value:
        logger.warning(
            "[zalo-oa] ZALO_OA_ALERT_TO=%r không hiểu — dùng mặc định zalo-personal rồi oa:owner",
            value,
        )
    return [ZALO_PERSONAL, OA_OWNER]


def find_zalo_personal(target: str = ZALO_PERSONAL) -> Tuple[Any, str]:
    """``(adapter, chat_id)`` của kênh zalo-personal chạy cùng gateway, hoặc
    ``(None, "")``. ``target`` dạng ``zalo-personal:<chat_id>`` thì dùng chat
    đó; không thì home channel (cấu hình gateway, rồi env
    ``ZALO_PERSONAL_HOME_CHANNEL`` — biến cron của plugin cá nhân)."""
    try:
        from gateway.run import _gateway_runner_ref  # type: ignore

        runner = _gateway_runner_ref() if callable(_gateway_runner_ref) else None
        if runner is None:
            return None, ""
        key, adapter = next(
            (
                (k, a)
                for k, a in dict(getattr(runner, "adapters", None) or {}).items()
                if getattr(k, "value", str(k)) == ZALO_PERSONAL
            ),
            (None, None),
        )
        if adapter is None:
            return None, ""
        chat = target.split(":", 1)[1].strip() if ":" in target else ""
        if not chat:
            try:
                home = runner.config.get_home_channel(key)
            except Exception:
                home = None
            chat = str(getattr(home, "chat_id", "") or "").strip()
            chat = chat or (os.getenv("ZALO_PERSONAL_HOME_CHANNEL") or "").strip()
        return (adapter, chat) if chat else (None, "")
    except Exception as e:
        logger.debug(f"[zalo-oa] không tìm được kênh zalo-personal: {e}")
        return None, ""


def resolve_targets(raw: Optional[str], owner_uid: str) -> List[Tuple[str, Any, str]]:
    """``[(nhãn, adapter, chat_id)]`` theo thứ tự thử. ``adapter`` None = gửi
    qua chính OA này cho chủ OA."""
    out: List[Tuple[str, Any, str]] = []
    for target in alert_plan(raw):
        if target == OA_OWNER:
            if owner_uid:
                out.append((OA_OWNER, None, str(owner_uid)))
            continue
        adapter, chat = find_zalo_personal(target)
        if adapter is not None:
            out.append((ZALO_PERSONAL, adapter, chat))
    return out


def delivered(result: Any) -> bool:
    """Tới tay người đọc thật — ``success`` mà bị bộ lọc bỏ (``dropped``) thì chưa."""
    if result is None or not getattr(result, "success", False):
        return False
    raw = getattr(result, "raw_response", None)
    return not (isinstance(raw, dict) and raw.get("dropped"))


class AlertLedger:
    """Sổ trong RAM: tin cuối của khách + chống báo trùng. Có trần số chat."""

    def __init__(self, max_chats: int = _MAX_CHATS, dedupe_s: float = ALERT_DEDUPE_S):
        self._max = int(max_chats)
        self._dedupe_s = float(dedupe_s)
        self._inbound: "OrderedDict[str, str]" = OrderedDict()
        self._alerted: "OrderedDict[str, float]" = OrderedDict()
        # chat_id -> task đang chờ báo (adapter huỷ khi bản gửi lại thành công).
        self.pending: Dict[str, Any] = {}

    def _put(self, book: "OrderedDict[str, Any]", key: str, value: Any) -> None:
        book[key] = value
        book.move_to_end(key)
        while len(book) > self._max:
            book.popitem(last=False)

    def note_inbound(self, chat_id: str, summary: str) -> None:
        if summary:
            self._put(self._inbound, str(chat_id), summary[:_INBOUND_KEEP_CHARS])

    def last_inbound(self, chat_id: str) -> str:
        return self._inbound.get(str(chat_id), "")

    def can_alert(self, chat_id: str, now: Optional[float] = None) -> bool:
        cid = str(chat_id)
        if cid in self.pending:
            return False
        last = self._alerted.get(cid)
        now = time.time() if now is None else now
        return last is None or now - last >= self._dedupe_s

    def mark_alerted(self, chat_id: str, now: Optional[float] = None) -> None:
        self._put(self._alerted, str(chat_id), time.time() if now is None else now)

    def cancel_pending(self, chat_id: str) -> None:
        task = self.pending.pop(str(chat_id), None)
        if task is not None and not task.done():
            task.cancel()
