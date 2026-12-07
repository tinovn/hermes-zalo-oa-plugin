"""Tool gửi file/ảnh cho kênh Zalo OA — đi bằng Open API của chính OA.

Vì sao phải có: agent chạy trên kênh OA nhìn thấy luôn cả 52 tool của plugin
Zalo cá nhân, và nó chọn ``zalo_send_file``. Tool đó đẩy qua sidecar của TÀI
KHOẢN CÁ NHÂN — không liên quan gì tới OA — nên luôn hỏng ("sidecar HTTP 500:
Tham số không hợp lệ"). Hai tool ở đây là đường đúng: upload qua
``/v2.0/oa/upload/*`` rồi gửi bằng chính token của OA.

Ba ràng buộc phải trả giá mới biết, đừng phá:

1. **Dùng lại ``OaClient`` đang sống của adapter**, tuyệt đối không tạo client
   mới từ file token. Refresh token của Zalo dùng MỘT LẦN: hai client cùng
   refresh thì cặp của bên kia thành rác, mất quyền, phải OAuth lại bằng tay.

2. **Bắc cầu sang event loop của gateway.** Hermes chạy tool trong thread pool
   (``DaemonThreadPoolExecutor``), còn ``OaClient`` và ``asyncio.Lock`` chống
   refresh song song thuộc loop của gateway. Gọi coroutine từ thread khác sẽ
   làm hỏng khoá đó, nên phải đi qua ``run_coroutine_threadsafe``.

3. **Nhận URL thì PHẢI chặn SSRF.** Kênh OA mở cho người lạ, nên một tool
   tải URL tuỳ ý là lỗ SSRF trỏ vào mạng nội bộ. Bản đầu chọn cách dễ là từ
   chối thẳng URL — sai lầm: agent có ảnh QR dạng URL, không còn tool nào tải
   về đĩa (52 tool cá nhân đã bị chặn khỏi kênh OA), nên nó thử lại vô hạn và
   spam khách. Ngõ cụt còn tệ hơn rủi ro. Giờ nhận URL nhưng qua
   ``_check_public_url``: chỉ http/https, phân giải DNS rồi từ chối mọi IP
   không phải public, KHÔNG theo redirect, có trần dung lượng.

4. **Tên tool KHÔNG được bắt đầu bằng ``zalo_``.** Plugin Zalo cá nhân cài
   cùng máy đăng ký một hook ``pre_tool_call`` gác mọi tool có tiền tố đó
   (``_is_zalo_tool = _base.startswith("zalo_")``) và TỪ CHỐI khi phiên không
   phải ``zalo-personal`` — tức mọi phiên của kênh OA. Đã dính thật: bản đầu
   đặt tên ``zalo_oa_send_image`` nên bị chặn, agent thử lại vô hạn và spam
   khách hàng chục tin. Danh sách miễn trừ ``_SAFE_SEND`` của họ chỉ có tool
   của chính họ, ta không thêm vào được.

Gửi tin văn bản KHÔNG thuộc phạm vi ở đây — adapter tự trả lời trong luồng
hội thoại. Hai tool này chỉ để đính kèm.
"""

from __future__ import annotations

import asyncio
import ipaddress
import json
import logging
import os
import socket
import tempfile
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path
from typing import Any, Dict, Optional, Tuple

logger = logging.getLogger(__name__)

try:  # pragma: no cover - production nạp plugin theo đường dẫn
    from . import oa_landing_bridge as _bridge  # type: ignore
except Exception:  # pragma: no cover
    import oa_landing_bridge as _bridge  # type: ignore

# Adapter đang sống, do chính adapter đặt vào trong connect(). Đây là đường
# DUY NHẤT để tool với tới token — xem ràng buộc 1 ở docstring.
_LIVE_ADAPTER: Any = None

# Zalo OA cho file tới ~20MB; chừa biên cho phần multipart bọc ngoài.
SEND_FILE_MAX_BYTES = 18 * 1024 * 1024
# Trần chờ một lượt gửi (upload + send). Quá thì trả lỗi cho agent thay vì
# treo cả lượt hội thoại.
SEND_TIMEOUT_S = 120.0


def set_live_adapter(adapter: Any) -> None:
    global _LIVE_ADAPTER
    _LIVE_ADAPTER = adapter


def clear_live_adapter(adapter: Any = None) -> None:
    """Gỡ tham chiếu. Truyền adapter để chỉ gỡ đúng instance của mình — tránh
    một adapter đang tắt xoá mất adapter mới vừa lên khi gateway reconnect."""
    global _LIVE_ADAPTER
    if adapter is None or _LIVE_ADAPTER is adapter:
        _LIVE_ADAPTER = None


# ── tham số ───────────────────────────────────────────────────────────────


def _params(args: Any, kwargs: Dict[str, Any]) -> Dict[str, Any]:
    """Gộp tham số. Model có khi nhét hết vào ``args`` dạng dict, có khi dạng
    chuỗi JSON, có khi rải thẳng ra kwargs — đỡ cả ba."""
    merged: Dict[str, Any] = {}
    if isinstance(args, dict):
        merged.update(args)
    elif isinstance(args, str) and args.strip():
        try:
            parsed = json.loads(args)
            if isinstance(parsed, dict):
                merged.update(parsed)
        except (ValueError, TypeError):
            pass
    for k, v in (kwargs or {}).items():
        merged.setdefault(k, v)
    return merged


def _str(v: Any) -> str:
    """Ép tham số về chuỗi sạch. Một số model gói chuỗi trong object
    (``{"value": "..."}``) — không đỡ thì handler vỡ ngay ở .strip()."""
    if v is None:
        return ""
    if isinstance(v, str):
        return v.strip()
    if isinstance(v, dict):
        for k in ("value", "text", "path", "file_path", "id"):
            inner = v.get(k)
            if isinstance(inner, str):
                return inner.strip()
    return str(v).strip()


# ── tìm người nhận ────────────────────────────────────────────────────────


def _safe_basename(name: str) -> str:
    """Chỉ giữ phần tên file. Chặn ../ và dấu phân cách để một filename do
    model đặt không ghi ra ngoài thư mục tạm."""
    base = os.path.basename((name or "").replace("\\", "/").strip()) or "tepdinhkem"
    return base[:120]


def _hermes_home() -> Path:
    return Path(os.getenv("HERMES_HOME") or (Path.home() / ".hermes"))


def resolve_chat_id_from_task(task_id: str) -> str:
    """Agent rất hay quên truyền user_id. Hermes truyền ``task_id`` vào mọi
    tool và task_id chính là session_id, nên tra ``sessions.json`` là ra người
    đang chat. Không thấy thì trả rỗng để caller báo lỗi rõ ràng."""
    if not task_id:
        return ""
    try:
        with open(_hermes_home() / "sessions" / "sessions.json", encoding="utf-8") as f:
            sessions = json.load(f)
    except (OSError, ValueError):
        return ""
    if not isinstance(sessions, dict):
        return ""
    for sess in sessions.values():
        # sessions.json có cả entry sentinel không phải session (vd "_README").
        if not isinstance(sess, dict):
            continue
        if sess.get("platform") == "zalo-oa" and sess.get("session_id") == task_id:
            chat_id = (sess.get("origin") or {}).get("chat_id")
            if chat_id:
                return str(chat_id)
    return ""


# ── tải file từ URL, có chặn SSRF ─────────────────────────────────────────

# Thời gian chờ khi tải. Ngắn để một URL treo không giữ luôn lượt hội thoại.
_FETCH_TIMEOUT_S = 20.0


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    """Chặn redirect. Cho phép redirect là mở lại đúng lỗ vừa bịt: URL công
    khai có thể 302 sang 127.0.0.1 hoặc 169.254.169.254."""

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def _check_public_url(url: str) -> Optional[str]:
    """Trả None nếu URL an toàn, hoặc câu lỗi nếu không.

    Phân giải DNS rồi soi TỪNG địa chỉ trả về: chỉ chấp nhận IP public. Chặn
    loopback, private, link-local (gồm 169.254.169.254 metadata của cloud),
    multicast và reserved.

    Còn một khe hẹp là DNS rebinding giữa lúc kiểm và lúc tải; đóng hẳn thì
    phải tự mở socket tới IP đã kiểm rồi ép SNI, phức tạp hơn nhiều. Với mức
    rủi ro ở đây (chỉ tải về rồi upload cho Zalo, không đọc nội dung ra) thì
    kiểm DNS + cấm redirect là đủ.
    """
    try:
        parts = urllib.parse.urlparse(url)
    except ValueError:
        return "URL không hợp lệ"
    if parts.scheme not in ("http", "https"):
        return f"chỉ nhận http/https, không nhận {parts.scheme!r}"
    host = parts.hostname
    if not host:
        return "URL thiếu tên miền"
    try:
        infos = socket.getaddrinfo(host, parts.port or (443 if parts.scheme == "https" else 80))
    except socket.gaierror as e:
        return f"không phân giải được tên miền {host}: {e}"
    for info in infos:
        ip = ipaddress.ip_address(info[4][0])
        if not ip.is_global or ip.is_multicast:
            return f"URL trỏ vào địa chỉ nội bộ ({ip}) — từ chối"
    return None


def _download(url: str, max_bytes: int) -> Tuple[Optional[bytes], Optional[str], Optional[str]]:
    """Trả (data, filename_goi_y, loi)."""
    guard = _check_public_url(url)
    if guard:
        return None, None, guard
    opener = urllib.request.build_opener(_NoRedirect)
    req = urllib.request.Request(url, headers={"User-Agent": "hermes-zalo-oa/1.0"})
    try:
        with opener.open(req, timeout=_FETCH_TIMEOUT_S) as r:
            # Đọc dư 1 byte để phân biệt "vừa đủ trần" với "vượt trần".
            data = r.read(max_bytes + 1)
            ctype = (r.headers.get("Content-Type") or "").split(";")[0].strip()
    except urllib.error.HTTPError as e:
        if e.code in (301, 302, 303, 307, 308):
            return None, None, "URL chuyển hướng — không theo redirect vì lý do an toàn"
        return None, None, f"tải URL lỗi HTTP {e.code}"
    except Exception as e:
        return None, None, f"tải URL thất bại: {e}"
    if not data:
        return None, None, "URL trả về nội dung rỗng"
    if len(data) > max_bytes:
        return None, None, f"file từ URL vượt trần {max_bytes} byte"
    name = os.path.basename(urllib.parse.urlparse(url).path) or ""
    if "." not in name:
        ext = {"image/png": ".png", "image/jpeg": ".jpg", "image/gif": ".gif",
               "image/webp": ".webp", "application/pdf": ".pdf"}.get(ctype, "")
        name = (name or "tepdinhkem") + ext
    return data, name, None


# ── bắc cầu sang loop của gateway ─────────────────────────────────────────


def _run_on_gateway_loop(coro) -> Tuple[Any, Optional[str]]:
    adapter = _LIVE_ADAPTER
    loop = getattr(adapter, "_loop", None) if adapter is not None else None
    if adapter is None or loop is None or loop.is_closed():
        coro.close()  # không await thì phải đóng, nếu không Python cảnh báo
        return None, "kênh zalo-oa chưa kết nối — không gửi được"
    try:
        return asyncio.run_coroutine_threadsafe(coro, loop).result(timeout=SEND_TIMEOUT_S), None
    except (asyncio.TimeoutError, TimeoutError):
        return None, f"quá {int(SEND_TIMEOUT_S)}s vẫn chưa gửi xong"
    except Exception as e:  # pragma: no cover - phòng thủ
        return None, str(e)


# ── thân chung của hai tool ───────────────────────────────────────────────


def _send(params: Dict[str, Any], *, force_file: bool) -> Dict[str, Any]:
    adapter = _LIVE_ADAPTER
    if adapter is None:
        return {"success": False, "error": "kênh zalo-oa chưa kết nối"}

    url = _str(params.get("url")) or _str(params.get("file_url")) or _str(params.get("image_url"))
    file_path = _str(params.get("file_path"))
    if not url and not file_path:
        return {
            "success": False,
            "error": "cần file_path (đường dẫn trên máy chủ) hoặc url (http/https công khai)",
        }

    tmp_path: Optional[Path] = None
    if not file_path:
        # Nguồn là URL: tải về thư mục tạm rồi gửi như file thường.
        data, name, err = _download(url, SEND_FILE_MAX_BYTES)
        if err:
            return {"success": False, "error": err, "url": url}
        try:
            tmp_dir = Path(tempfile.mkdtemp(prefix="zalo-oa-"))
            tmp_path = tmp_dir / _safe_basename(_str(params.get("filename")) or name)
            tmp_path.write_bytes(data)
        except OSError as e:
            return {"success": False, "error": f"không ghi được file tạm: {e}"}
        path, size = tmp_path, len(data)
    else:
        path = Path(file_path)
        try:
            if not path.is_file():
                return {"success": False, "error": f"file không tồn tại: {file_path}"}
            size = path.stat().st_size
        except OSError as e:
            return {"success": False, "error": f"không đọc được file: {e}"}
        if size <= 0:
            return {"success": False, "error": f"file rỗng: {file_path}"}
        if size > SEND_FILE_MAX_BYTES:
            return {
                "success": False,
                "error": f"file {size} byte, vượt trần {SEND_FILE_MAX_BYTES} byte của Zalo OA",
            }

    chat_id = _str(params.get("user_id")) or _str(params.get("chat_id"))
    if not chat_id:
        chat_id = resolve_chat_id_from_task(_str(params.get("task_id")))
    if not chat_id:
        return {
            "success": False,
            "error": "không xác định được người nhận — truyền user_id của khách",
        }

    caption = _str(params.get("caption"))
    filename = _str(params.get("filename")) or None

    try:
        result, err = _run_on_gateway_loop(
            adapter._send_attachment(
                chat_id, path, caption, force_file=force_file, override_name=filename
            )
        )
    finally:
        if tmp_path is not None:
            # Dọn file tạm dù gửi thành công hay không — không để rác tích lại.
            try:
                tmp_path.unlink(missing_ok=True)
                tmp_path.parent.rmdir()
            except OSError:
                pass
    if err:
        return {"success": False, "error": err, "chat_id": chat_id}
    if result is None or not getattr(result, "success", False):
        return {
            "success": False,
            "error": getattr(result, "error", None) or "gửi thất bại",
            "chat_id": chat_id,
        }
    return {
        "success": True,
        "chat_id": chat_id,
        "message_id": getattr(result, "message_id", "") or "",
        "size_bytes": size,
    }


def _as_tool_result(payload: Dict[str, Any]) -> str:
    """Trả CHUỖI JSON, không trả dict.

    Tin ``role="tool"`` gửi lên provider phải có ``content`` là chuỗi hoặc
    mảng. Trả dict thô thì DeepSeek đáp HTTP 400 "content should be a string
    or a list" — và vì tin hỏng nằm lại trong lịch sử, MỌI lượt sau của phiên
    đó đều fail, không riêng lượt gây lỗi. Hội thoại coi như chết hẳn.

    Đã dính thật trên production: một tin ``oa_send_file`` trả dict làm hỏng
    vĩnh viễn phiên chat của khách. Trong cùng payload đó, 100 tin tool khác
    đều là chuỗi — ta là ngoại lệ duy nhất.
    """
    return json.dumps(payload, ensure_ascii=False)


def handle_send_file(args: Any = None, **kwargs) -> str:
    return _as_tool_result(_send(_params(args, kwargs), force_file=True))


def handle_send_image(args: Any = None, **kwargs) -> str:
    return _as_tool_result(_send(_params(args, kwargs), force_file=False))


# ── đưa ảnh khách gửi lên landing ─────────────────────────────────────────

# Trần đọc phản hồi của MCP. Phản hồi chỉ là JSON metadata vài trăm byte;
# đặt trần để một upstream hỏng không kéo cả lượt hội thoại đi theo.
_BRIDGE_RESP_MAX_BYTES = 256 * 1024
_BRIDGE_TIMEOUT_S = 120.0


def _bridge_http_post(url: str, headers: Dict[str, str],
                      body: Dict[str, Any]) -> Dict[str, Any]:
    """POST JSON sang MCP, KHÔNG đi theo redirect. Trả dict đã parse."""
    data = json.dumps(body).encode()
    req = urllib.request.Request(url, data=data, method="POST")
    for k, v in headers.items():
        req.add_header(k, v)
    opener = urllib.request.build_opener(_NoRedirect)
    try:
        with opener.open(req, timeout=_BRIDGE_TIMEOUT_S) as resp:
            raw = resp.read(_BRIDGE_RESP_MAX_BYTES + 1)
    except urllib.error.HTTPError as e:
        # 4xx/5xx vẫn có thân JSON nói rõ lỗi — đọc để agent tự sửa.
        try:
            raw = e.read(_BRIDGE_RESP_MAX_BYTES + 1)
        except Exception:
            raise _bridge.BridgeError(f"HTTP {e.code}") from None
    except Exception as e:
        raise _bridge.BridgeError(f"transport error: {e.__class__.__name__}") from None
    if len(raw) > _BRIDGE_RESP_MAX_BYTES:
        raise _bridge.BridgeError("response too large")
    try:
        parsed = json.loads(raw) if raw else {}
    except ValueError:
        raise _bridge.BridgeError("invalid JSON response") from None
    if isinstance(parsed, dict) and isinstance(parsed.get("result"), str):
        # REST của MCP bọc kết quả trong chuỗi JSON: {"result": "{...}"}.
        try:
            inner = json.loads(parsed["result"])
        except ValueError:
            inner = None
        if isinstance(inner, dict):
            return inner
    return parsed if isinstance(parsed, dict) else {}


def _bridge_session_resolver(task_id: str) -> Optional[Dict[str, str]]:
    """chat_id (khoá sổ ảnh) + conv_id (X-Session) từ ``task_id`` tin cậy.

    conv_id PHẢI là ``zalo-oa:<chat_id>`` — đúng chuỗi mà Hermes chèn vào
    ``conversation_id`` cho các tool ``mcp_tino_*`` của kênh này
    (``_trusted_conversation_id``: ``<platform>:<chat_id>``). Lệch một chữ là
    sang hội thoại khác: mất phiên OTP của khách, và trang đã có chủ thì
    ``require_owner`` phía MCP từ chối thẳng.
    """
    chat_id = resolve_chat_id_from_task(task_id)
    if not chat_id:
        return None
    return {"chat_id": chat_id, "conv_id": f"zalo-oa:{chat_id}"}


# Gợi ý theo ĐÚNG lỗi. Bản cũ dồn mọi lỗi lạ về "nhờ khách gửi lại ảnh": model
# hay gọi tool với tham số RỖNG, cầu báo "slug required", và bot bảo khách gửi
# lại những tấm ảnh chẳng có gì sai. Ảnh còn trong sổ thì đừng bao giờ bắt khách
# gửi lại; lỗi phía máy chủ thì đừng đổ cho ảnh.
_HINT_SLUG = (
    "Thiếu slug. Gọi LẠI chính tool này với slug trang của khách — slug đã dùng với "
    "landing_build/landing_update trong hội thoại này; chưa biết thì gọi "
    "mcp_tino_landing_list. Đang thay ảnh một ô thì giữ nguyên vi_tri. Ảnh khách gửi "
    "VẪN còn trong chat: KHÔNG bảo khách gửi lại ảnh."
)
_HINT_ONE_IMAGE = (
    "vi_tri chỉ gắn MỘT ảnh: gọi lại với count=1 (ảnh mới nhất khách gửi), giữ nguyên "
    "slug và vi_tri. Ảnh vẫn còn trong chat: KHÔNG bảo khách gửi lại."
)
_HINT_VI_TRI = (
    "vi_tri sai dạng: lấy {page, index, path?} từ mcp_tino_landing_map(slug) rồi gọi "
    "lại. Ảnh vẫn còn trong chat: KHÔNG bảo khách gửi lại."
)
# Đúng với adapter: sổ ảnh chỉ ghi user_send_image/gif/sticker tải về được
# (user_send_file KHÔNG vào sổ), và sổ nằm trong RAM.
_HINT_NO_RECENT = (
    "Sổ ảnh của chat này đang trống. Sổ chỉ ghi ảnh khách gửi dạng ẢNH ngay trong chat "
    "OA này (gửi dạng File hoặc ảnh tải về lỗi thì không được ghi) và trống lại khi máy "
    "chủ khởi động lại. Nhờ khách gửi lại ảnh dạng ẢNH (không phải File) rồi gọi lại tool."
)
_HINT_BAD_IMAGE = (
    "Ảnh này không dùng được (error nói rõ: hỏng/bị cắt dữ liệu, không phải ảnh "
    "JPEG/PNG/GIF/WebP hợp lệ, hoặc quá lớn). Xin khách một ảnh KHÁC, gửi dạng ẢNH "
    "trong chat, rồi gọi lại."
)
_HINT_PHOTO_GONE = (
    "Ảnh khách gửi không còn trên máy chủ (đã bị dọn khỏi bộ nhớ tạm). Nhờ khách gửi "
    "lại ảnh vào chat (dạng ẢNH) rồi gọi lại tool này."
)
_HINT_OWNER = (
    "Trang thuộc tài khoản khác: làm đúng hướng dẫn xác thực chủ trang trong error. "
    "Máy chủ cần BẰNG CHỨNG đăng nhập: gọi lại tool này kèm tham số conv_token — đúng "
    "chuỗi conv_token con vẫn gửi cho các tool mcp_tino_*. Nếu chưa đăng nhập thì "
    "auth_start/auth_verify trước. KHÔNG đổi sang slug khác, KHÔNG bảo khách gửi lại ảnh."
)
_HINT_WRONG_SLUG = (
    "Slug có thể SAI hoặc trang không thuộc hội thoại này. Gọi mcp_tino_landing_list "
    "lấy đúng slug rồi gọi lại. Nếu trang đã có chủ, khách phải auth_start/auth_verify "
    "trước. KHÔNG tự bịa slug."
)
_HINT_INTERNAL = (
    "Lỗi phía máy chủ (cấu hình cầu ảnh hoặc không xác định được hội thoại), KHÔNG do "
    "ảnh của khách. Báo khách: ảnh chưa gắn được lên trang, bên kỹ thuật sẽ kiểm tra và "
    "báo lại. ĐỪNG bảo khách gửi lại ảnh."
)
_HINT_RETRY_ONCE = (
    "Gọi lại tool này MỘT lần với đúng tham số cũ. Vẫn lỗi thì nói thật với khách là ảnh "
    "CHƯA gắn được lên trang, bên em sẽ kiểm tra — KHÔNG đổ lỗi cho ảnh, KHÔNG bảo khách "
    "gửi lại ảnh."
)


# Mã ô ảnh của MCP: CHỈ những mã này mới là "chọn lại ô ảnh" (trả o_anh/next_step);
# mã khác (lỗi web-build, giới hạn lượt…) đi theo bảng gợi ý chung.
_MA_O_ANH = frozenset({"CHON_O_ANH", "KHONG_PHAI_O_ANH", "KHONG_CO_O_ANH"})
# Mọi lỗi MCP tới dưới dạng "upload rejected: <message>" — không được coi cả họ
# đó là slug sai. So khớp trên chữ thường.
_ANH_HONG = (
    "không phải ảnh hợp lệ", "bị cắt dữ liệu", "ảnh quá lớn", "base64 không hợp lệ",  # MCP
    "not a valid image", "image too large",  # cầu, đọc ảnh trong kho media
)
_SLUG_SAI = ("not_found", "không tìm thấy", "hội thoại khác")
_LOI_HE_THONG = (
    "not configured", "bridge url", "cannot resolve current chat",
    "path outside media root", "invalid basename", "not a regular file",
)


def _upload_error_hint(err: str) -> str:
    """Chỉ đường để agent tự sửa thay vì đổ tại ảnh của khách. Chuỗi lỗi lấy
    từ ``oa_landing_bridge`` (``BridgeError``) và lỗi MCP ("upload rejected: …");
    lỗi cục bộ khớp ĐẦU chuỗi để một thông điệp MCP không bị nhận nhầm."""
    low = err.lower()
    if err == "slug required":
        return _HINT_SLUG
    if err.startswith("vi_tri chỉ gắn MỘT ảnh"):
        return _HINT_ONE_IMAGE
    if "ô ảnh" in low:
        return ("vi_tri phải trỏ vào một Ô ẢNH của mục: mcp_tino_landing_map(slug, "
                "index=<mục>) xem các ô format:image rồi gọi lại với đúng path.")
    if err.startswith("vi_tri"):
        return _HINT_VI_TRI
    if any(n in low for n in _ANH_HONG):
        return _HINT_BAD_IMAGE
    if "tài khoản khác" in low or "thuộc tài khoản" in low:
        return _HINT_OWNER
    if any(n in low for n in _SLUG_SAI):
        return _HINT_WRONG_SLUG
    if err.startswith("no recent image"):
        return _HINT_NO_RECENT
    if err.startswith("open failed: FileNotFoundError"):
        return _HINT_PHOTO_GONE
    if err.startswith("open failed") or any(n in low for n in _LOI_HE_THONG):
        return _HINT_INTERNAL
    return _HINT_RETRY_ONCE


def _upload_recent_image(params: Dict[str, Any]) -> Dict[str, Any]:
    adapter = _LIVE_ADAPTER
    if adapter is None:
        return {"success": False, "error": "kênh zalo-oa chưa kết nối"}

    slug = _str(params.get("slug"))
    filename = _str(params.get("filename")) or None
    try:
        count = max(1, min(int(params.get("count") or 1), 5))
    except (TypeError, ValueError):
        count = 1

    try:
        cfg = _bridge.load_bridge_config(dict(os.environ), str(adapter.media_dir))
        bridge = _bridge.OaLandingBridge(
            cfg,
            recent_fn=lambda chat_id, n: adapter.recent_images(chat_id, count=n),
            session_resolver=_bridge_session_resolver,
            http_post=_bridge_http_post,
        )
        result = bridge.upload_recent(
            task_id=_str(params.get("task_id")),
            slug=slug, filename=filename, count=count,
            conv_token=_str(params.get("conv_token")) or None,
            vi_tri=params.get("vi_tri"),
        )
    except _bridge.BridgeError as e:
        err = str(e)
        details = getattr(e, "details", None) or {}
        if details.get("o_anh") or details.get("code") in _MA_O_ANH:
            # Ô ảnh chưa rõ/sai (CHON_O_ANH, KHONG_PHAI_O_ANH…): đưa danh sách ô để agent
            # hỏi khách thay ảnh nào; ảnh vẫn còn trong sổ ảnh nên gọi lại được.
            return {"success": False, "error": err, **details,
                    "hint": details.get("next_step") or
                    "Chọn path trong o_anh (hoặc mcp_tino_landing_map(index=…)) rồi gọi lại."}
        return {"success": False, "error": err, "hint": _upload_error_hint(err)}
    except Exception:
        logger.warning("[zalo-oa] cầu ảnh landing lỗi", exc_info=True)
        return {"success": False, "error": "upload lỗi nội bộ, thử lại sau.",
                "hint": _HINT_RETRY_ONCE}

    hint = _placement_hint(result)
    if result.get("skipped"):
        hint = (f"{result['skipped']} ảnh không đọc được nên đã bỏ qua — báo khách số ảnh "
                "đã lên và nhờ gửi lại riêng các ảnh còn thiếu. " + hint)
    return {"success": True, **result, "hint": hint}


def _placement_hint(result: Dict[str, Any]) -> str:
    """Dặn agent ĐẶT ảnh vào trang thế nào — thiếu câu này agent hay bỏ lửng
    ở bước upload rồi báo khách là xong. Có vi_tri thì MCP đã gắn (hoặc nói vì
    sao chưa gắn được)."""
    if result.get("gan_vao_trang"):
        return f"Ảnh đã gắn vào đúng chỗ trên trang. Báo khách xem lại: {result.get('url') or ''}"
    if result.get("loi_gan"):
        return ("Ảnh đã tải lên nhưng CHƯA gắn được vào trang: làm theo loi_gan (next_step), "
                "rồi gắn images[0].image_ref bằng mcp_tino_landing_update updateBlock.")
    images = result.get("images") or []
    refs = [i.get("image_ref") for i in images if i.get("image_ref")]
    if refs:
        return ("Ảnh CHƯA gắn vào trang. Thay ảnh một mục: mcp_tino_landing_map(slug) chọn "
                "mục rồi gọi lại tool này kèm vi_tri {page, index, path?}. Hoặc "
                "mcp_tino_landing_update updateBlock vào ô format:image (path lấy từ "
                f"mcp_tino_landing_map(slug, index=…)) với value \"{refs[0]}\". TUYỆT ĐỐI "
                "không dùng image_url cho trang mẫu TinoPage.")
    urls = [i.get("image_url") for i in images if i.get("image_url")]
    if urls:
        return (f"Dùng image_url ({urls[0]}) làm hero_image/gallery trong HTML của "
                "trang tự thiết kế.")
    return "Upload xong nhưng không nhận được địa chỉ ảnh — thử lại."


def handle_upload_recent_image_to_landing(args: Any = None, **kwargs) -> str:
    return _as_tool_result(_upload_recent_image(_params(args, kwargs)))


# ── schema ────────────────────────────────────────────────────────────────

_RECIPIENT_PROPS = {
    "user_id": {
        "type": "string",
        "description": "user_id Zalo của người nhận. Bỏ trống = người đang chat.",
    },
    "caption": {"type": "string", "description": "Chú thích kèm theo, có thể bỏ trống."},
    "filename": {
        "type": "string",
        "description": "Tên hiển thị cho khách. Bỏ trống thì lấy tên file trên đĩa.",
    },
}

SEND_FILE_SCHEMA = {
    "name": "oa_send_file",
    "description": (
        "Gửi một tệp từ máy chủ tới khách qua Zalo Official Account. "
        "QUAN TRỌNG: Zalo OA chỉ nhận PDF cho tệp tài liệu — .docx/.doc/.csv bị "
        "từ chối với lỗi -201, hãy xuất ra PDF trước khi gọi tool này. "
        "Dùng tool này chứ KHÔNG dùng zalo_send_file hay bất kỳ tool zalo_* nào "
        "khác: những tool đó thuộc kênh Zalo cá nhân và không gửi được qua OA."
    ),
    "parameters": {
        "type": "object",
        "properties": {
            "file_path": {
                "type": "string",
                "description": "Đường dẫn tệp trên máy chủ. Dùng cái này HOẶC url.",
            },
            "url": {
                "type": "string",
                "description": "URL http/https công khai của tệp. Tool tự tải về rồi gửi.",
            },
            **_RECIPIENT_PROPS,
        },
        "required": [],
    },
}

SEND_IMAGE_SCHEMA = {
    "name": "oa_send_image",
    "description": (
        "Gửi một ảnh từ máy chủ tới khách qua Zalo Official Account. Chỉ nhận "
        "png/jpeg/gif/webp; ảnh lớn được tự nén xuống dưới trần ~1MB của Zalo. "
        "Dùng tool này chứ KHÔNG dùng zalo_send_image của kênh Zalo cá nhân."
    ),
    "parameters": {
        "type": "object",
        "properties": {
            "file_path": {
                "type": "string",
                "description": "Đường dẫn ảnh trên máy chủ. Dùng cái này HOẶC url.",
            },
            "url": {
                "type": "string",
                "description": "URL http/https công khai của ảnh. Tool tự tải về rồi gửi.",
            },
            **_RECIPIENT_PROPS,
        },
        "required": [],
    },
}

UPLOAD_IMAGE_SCHEMA = {
    "name": "oa_upload_recent_image_to_landing",
    "description": (
        "CHỈ DÙNG TRONG HỘI THOẠI ZALO OA. Chat Zalo cá nhân phải dùng "
        "zalo_upload_recent_image_to_landing — gọi tool này ở đó luôn bị chặn "
        "và khách không nhận được ảnh. "
        "Đưa ảnh khách VỪA GỬI trong chat OA này lên website/landing của khách "
        "và trả về địa chỉ ảnh BỀN để đặt vào trang. "
        "TUYỆT ĐỐI KHÔNG lấy đường dẫn ảnh trên máy chủ (vd /opt/data/zalo-oa/"
        "media/....jpg — đường dẫn Hermes gợi ý cho vision_analyze) đưa vào "
        "landing_update: đường dẫn đó chỉ sống trong máy chủ, khách vào web sẽ "
        "thấy ảnh vỡ. Ảnh và hội thoại do máy chủ tự xác định. Thay ảnh một mục "
        "trên trang mẫu TinoPage: landing_map(slug) chọn mục rồi truyền vi_tri "
        "{page, index, path?} → ảnh TỰ GẮN đúng ô ảnh (count=1)."
    ),
    "parameters": {
        "type": "object",
        "properties": {
            "slug": {
                "type": "string",
                "description": (
                    "Slug landing của khách (lấy bằng mcp_tino_landing_list nếu chưa chắc)."
                ),
            },
            "count": {
                "type": "integer",
                "description": "Số ảnh gần nhất cần đưa lên, 1-5. Mặc định 1.",
            },
            "filename": {
                "type": "string",
                "description": "Tên gợi ý cho file trên máy chủ (tuỳ chọn).",
            },
            "conv_token": {
                "type": "string",
                "description": (
                    "Mã phiên hội thoại — ĐÚNG chuỗi conv_token vẫn gửi kèm cho các tool "
                    "mcp_tino_*. BẮT BUỘC gửi khi trang đã có chủ (khách đã đăng nhập), "
                    "nếu không máy chủ báo 'Trang này thuộc tài khoản khác'."
                ),
            },
            "vi_tri": {
                "type": "object",
                "description": (
                    "Ô ảnh cần thay, lấy từ landing_map: page (trang, mặc định 0), index "
                    "(mục), path (ô ảnh, vd 'items.1.image'; bỏ trống khi mục chỉ có 1 ô "
                    "ảnh). Có vi_tri thì chỉ gửi 1 ảnh."
                ),
                "properties": {
                    "page": {"type": "integer"},
                    "index": {"type": "integer"},
                    "path": {"type": "string"},
                },
                "required": ["index"],
            },
        },
        "required": ["slug"],
    },
}

# Toolset trùng tên toolset mặc định Hermes suy ra cho platform key "zalo-oa"
# (``f"hermes-{platform}"``), nên tool xuất hiện đúng ở kênh này.
TOOLSET = "hermes-zalo-oa"

_TOOLS = (
    ("oa_send_file", SEND_FILE_SCHEMA, handle_send_file, "📎"),
    ("oa_send_image", SEND_IMAGE_SCHEMA, handle_send_image, "🖼️"),
    ("oa_upload_recent_image_to_landing", UPLOAD_IMAGE_SCHEMA,
     handle_upload_recent_image_to_landing, "🖼️"),
)


def register_tools(ctx) -> None:
    """Đăng ký hai tool. Lỗi đăng ký không được làm chết cả plugin: mất tool
    thì chỉ mất khả năng đính kèm, còn nhắn tin vẫn phải chạy."""
    for name, schema, handler, emoji in _TOOLS:
        try:
            ctx.register_tool(
                name=name,
                toolset=TOOLSET,
                schema=schema,
                handler=handler,
                emoji=emoji,
            )
        except Exception as e:  # pragma: no cover - tuỳ phiên bản Hermes
            logger.warning(f"[zalo-oa] không đăng ký được tool {name}: {e}")
