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

Kênh báo (``ZALO_OA_ALERT_TO``, danh sách cách nhau dấu phẩy, thử lần lượt,
kênh đầu tiên báo được là xong): ``zalo-personal[:<chat_id>]``, ``oa:owner``,
``email:<addr>[;<addr2>...]`` (SMTP STARTTLS, cấu hình ``ZALO_OA_ALERT_SMTP_*``,
mật khẩu đọc từ file lúc gửi và không bao giờ vào log).

Module gần như thuần: chỉ chạm ``gateway.run`` (nạp muộn, trong try) để tìm
adapter zalo-personal đang chạy cùng gateway, và ``smtplib`` cho kênh email.
"""

from __future__ import annotations

import asyncio
import datetime
import email.utils
import logging
import os
import re
import smtplib
import ssl
import time
from collections import OrderedDict
from dataclasses import dataclass
from email.message import EmailMessage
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
EMAIL = "email"
_DEFAULT_PLAN = (ZALO_PERSONAL, OA_OWNER)
_OFF_VALUES = frozenset({"off", "none", "false", "0"})
_EMAIL_ADDR_RE = re.compile(r"^[^@\s<>,;:\"]+@[^@\s<>,;:\"]+\.[^@\s<>,;:\"]+$")
# Một lần gửi email (kết nối + STARTTLS + đăng nhập + gửi) tối đa ngần này;
# mỗi thao tác socket còn có trần riêng _SMTP_SOCKET_TIMEOUT_S.
EMAIL_TIMEOUT_S = 30.0
_SMTP_SOCKET_TIMEOUT_S = 20
_DEFAULT_SMTP_PORT = 587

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


def format_subject(*, oa_name: str, customer_name: str, chat_id: str) -> str:
    """Tiêu đề email cảnh báo — một dòng (clip gom mọi xuống dòng: tên hiển
    thị của khách không chèn được header)."""
    oa = clip(f"OA {oa_name}" if (oa_name or "").strip() else "Zalo OA", 80)
    who = clip(customer_name, 60) or f"mã {mask_uid(chat_id)}"
    return f"[Cảnh báo] {oa}: không gửi được trả lời cho khách {who}"


def _parse_target(item: str) -> Optional[str]:
    """Một mục của ``ZALO_OA_ALERT_TO`` → dạng chuẩn, hoặc None nếu không hiểu."""
    item = item.strip()
    low = item.lower()
    if low in (OA_OWNER, ZALO_PERSONAL):
        return low
    if low.startswith(ZALO_PERSONAL + ":"):
        chat = item.split(":", 1)[1].strip()
        return f"{ZALO_PERSONAL}:{chat}" if chat else None
    if low.startswith(EMAIL + ":"):
        addrs = [a.strip() for a in item.split(":", 1)[1].split(";") if a.strip()]
        if addrs and all(_EMAIL_ADDR_RE.match(a) for a in addrs):
            return f"{EMAIL}:" + ";".join(addrs)
    return None


def alert_plan(raw: Optional[str]) -> List[str]:
    """``ZALO_OA_ALERT_TO`` → các kênh thử lần lượt. ``[]`` = tắt báo.

    Danh sách cách nhau dấu phẩy, kênh đầu tiên báo được là xong, các kênh sau
    chỉ là đường lùi. Bỏ trống → zalo-personal rồi chủ OA. Mục không hiểu bị
    bỏ qua (kèm cảnh báo log); không còn mục nào hợp lệ thì dùng mặc định —
    gõ sai một chữ không được làm mất cảnh báo.
    """
    value = (raw or "").strip()
    if value.lower() in _OFF_VALUES:
        return []
    plan: List[str] = []
    for item in value.split(","):
        target = _parse_target(item)
        if target is None:
            if item.strip():
                logger.warning(f"[zalo-oa] ZALO_OA_ALERT_TO: bỏ mục không hiểu {item.strip()!r}")
            continue
        if target not in plan:
            plan.append(target)
    if not plan:
        if value:
            logger.warning(
                "[zalo-oa] ZALO_OA_ALERT_TO không có kênh hợp lệ — dùng mặc định "
                "zalo-personal rồi oa:owner"
            )
        return list(_DEFAULT_PLAN)
    return plan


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


def resolve_targets(raw: Optional[str], owner_uid: str) -> List[Tuple[str, Any, Any]]:
    """``[(loại, handle, đích)]`` theo thứ tự thử, chỉ gồm kênh dùng được:

    * ``(OA_OWNER, None, owner_uid)`` — gửi qua chính OA này cho chủ OA;
    * ``(ZALO_PERSONAL, adapter, chat_id)``;
    * ``(EMAIL, SmtpConfig, [địa chỉ…])``.
    """
    out: List[Tuple[str, Any, Any]] = []
    for target in alert_plan(raw):
        if target == OA_OWNER:
            if owner_uid:
                out.append((OA_OWNER, None, str(owner_uid)))
        elif target.startswith(EMAIL + ":"):
            cfg = smtp_config()
            if cfg is not None:
                out.append((EMAIL, cfg, target.split(":", 1)[1].split(";")))
        else:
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


# ── kênh email (SMTP qua STARTTLS) ───────────────────────────────────────


class SmtpSetupError(Exception):
    """Cấu hình SMTP dùng không được lúc gửi (vd file mật khẩu rỗng)."""


@dataclass(frozen=True)
class SmtpConfig:
    """KHÔNG chứa mật khẩu: mật khẩu đọc lúc gửi, xem ``_smtp_password``."""

    host: str
    port: int
    user: str
    sender: str
    password_file: str


def smtp_config() -> Optional[SmtpConfig]:
    """Đọc ``ZALO_OA_ALERT_SMTP_*``; thiếu thì bỏ kênh email (một dòng log)."""
    env = {k: (os.getenv(k) or "").strip() for k in (
        "ZALO_OA_ALERT_SMTP_HOST", "ZALO_OA_ALERT_SMTP_PORT", "ZALO_OA_ALERT_SMTP_USER",
        "ZALO_OA_ALERT_SMTP_PASSWORD_FILE", "ZALO_OA_ALERT_SMTP_FROM",
    )}
    has_password = bool(env["ZALO_OA_ALERT_SMTP_PASSWORD_FILE"]) or bool(
        os.getenv("ZALO_OA_ALERT_SMTP_PASSWORD")
    )
    missing = [k for k in ("ZALO_OA_ALERT_SMTP_HOST", "ZALO_OA_ALERT_SMTP_USER",
                           "ZALO_OA_ALERT_SMTP_FROM") if not env[k]]
    if not has_password:
        missing.append("ZALO_OA_ALERT_SMTP_PASSWORD_FILE")
    sender_addr = email.utils.parseaddr(env["ZALO_OA_ALERT_SMTP_FROM"])[1]
    if env["ZALO_OA_ALERT_SMTP_FROM"] and not _EMAIL_ADDR_RE.match(sender_addr):
        missing.append("ZALO_OA_ALERT_SMTP_FROM (địa chỉ hợp lệ)")
    try:
        port = int(env["ZALO_OA_ALERT_SMTP_PORT"] or _DEFAULT_SMTP_PORT)
        if not 0 < port < 65536:
            raise ValueError
    except ValueError:
        missing.append("ZALO_OA_ALERT_SMTP_PORT (số cổng)")
        port = 0
    if missing:
        logger.warning(f"[zalo-oa] bỏ kênh email cảnh báo: thiếu {', '.join(missing)}")
        return None
    return SmtpConfig(
        host=env["ZALO_OA_ALERT_SMTP_HOST"],
        port=port,
        user=env["ZALO_OA_ALERT_SMTP_USER"],
        sender=env["ZALO_OA_ALERT_SMTP_FROM"],
        password_file=env["ZALO_OA_ALERT_SMTP_PASSWORD_FILE"],
    )


def _smtp_password(cfg: SmtpConfig) -> str:
    """Đọc lúc gửi (đổi mật khẩu không cần khởi động lại). File thắng biến
    ``ZALO_OA_ALERT_SMTP_PASSWORD``; biến chỉ dùng khi không đặt file."""
    if cfg.password_file:
        with open(cfg.password_file, encoding="utf-8") as f:
            password = f.read().rstrip("\r\n")
    else:
        password = os.getenv("ZALO_OA_ALERT_SMTP_PASSWORD") or ""
    if not password:
        raise SmtpSetupError("mật khẩu SMTP rỗng")
    return password


def send_email_sync(cfg: SmtpConfig, recipients: List[str], subject: str, body: str) -> None:
    """Gửi một email text thuần UTF-8. Chạy trong thread (smtplib chặn)."""
    password = _smtp_password(cfg)
    msg = EmailMessage()
    msg["From"] = cfg.sender
    msg["To"] = ", ".join(recipients)
    msg["Subject"] = subject
    msg["Date"] = email.utils.format_datetime(datetime.datetime.now(_VN_TZ))
    domain = email.utils.parseaddr(cfg.sender)[1].rsplit("@", 1)[-1]
    msg["Message-ID"] = email.utils.make_msgid(domain=domain)
    # quoted-printable: thân 7-bit, máy chủ không có 8BITMIME vẫn nhận nguyên.
    msg.set_content(body, charset="utf-8", cte="quoted-printable")
    with smtplib.SMTP(cfg.host, cfg.port, timeout=_SMTP_SOCKET_TIMEOUT_S) as smtp:
        smtp.starttls(context=ssl.create_default_context())  # kiểm chứng chỉ + tên máy
        smtp.login(cfg.user, password)
        smtp.send_message(msg)


def smtp_error_summary(exc: BaseException) -> str:
    """Lớp lỗi + mã/thông điệp SMTP. Không bao giờ có mật khẩu hay thân thư."""
    name = type(exc).__name__
    if isinstance(exc, smtplib.SMTPResponseException):
        raw = exc.smtp_error
        text = raw.decode("utf-8", "replace") if isinstance(raw, bytes) else str(raw)
        return f"{name} {exc.smtp_code} {clip(text, 200)}"
    if isinstance(exc, smtplib.SMTPRecipientsRefused):
        codes = sorted({str(v[0]) for v in exc.recipients.values() if isinstance(v, tuple)})
        return f"{name} {','.join(codes)}"
    if isinstance(exc, SmtpSetupError):
        return f"{name} {exc}"
    return name


async def deliver_email(
    cfg: SmtpConfig, recipients: List[str], subject: str, body: str
) -> bool:
    """True khi máy chủ SMTP đã nhận thư. Lỗi gì cũng chỉ log rồi trả False."""
    try:
        await asyncio.wait_for(
            asyncio.to_thread(send_email_sync, cfg, recipients, subject, body),
            timeout=EMAIL_TIMEOUT_S,
        )
        return True
    except Exception as e:
        logger.warning(f"[zalo-oa] gửi email cảnh báo lỗi: {smtp_error_summary(e)}")
        return False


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
