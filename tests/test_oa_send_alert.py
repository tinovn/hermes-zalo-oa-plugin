"""Cảnh báo người trực khi trả lời khách OA gửi hỏng hẳn.

Ca thật (OA VNNIC Đà Nẵng, từ 22/11): Zalo trả ``-200 Send message failed``,
gửi lại không trích dẫn rồi gateway gửi lại bản text thuần vẫn hỏng — hai khách
mới không bao giờ nhận được câu trả lời và không ai biết. Test ở đây giữ ba
điều: hỏng thì báo đúng MỘT lần, báo tới đúng kênh, và báo hỏng cũng không bao
giờ làm vỡ đường gửi cho khách.

``gateway.run`` (chỉ có trong Hermes) được giả bằng ``sys.modules``.
"""

import asyncio
import datetime
import os
import smtplib
import ssl
import sys
import time
import types
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, _ROOT)

from tests import test_adapter_inbound as _inb  # noqa: E402  (dựng stub gateway + nạp adapter)
import oa_send_alert as S  # noqa: E402

A = _inb.A
SendResult = sys.modules["gateway.platforms.base"].SendResult
USER, OWNER = _inb.USER, _inb.OWNER
ERR_200 = A._oa.OaPermanentError(-200, "Send message failed")


class _ZpKey:
    """Khoá Platform của plugin trong runner.adapters: enum có ``.value``."""

    value = "zalo-personal"


class FakeZp:
    """Adapter zalo-personal giả: ghi lại tin, trả kết quả đặt sẵn."""

    def __init__(self, result=None, exc=None):
        self.sent = []
        self.result = result
        self.exc = exc

    async def send(self, chat_id, content, reply_to=None, metadata=None):
        self.sent.append((chat_id, content))
        if self.exc is not None:
            raise self.exc
        return self.result or SendResult(success=True, message_id="zp-1")


def _gateway_run(zp=None, home="home-zp", runner_ref=None):
    adapters = {"zalo-oa": object()}
    if zp is not None:
        adapters[_ZpKey()] = zp
    config = SimpleNamespace(
        get_home_channel=lambda key: SimpleNamespace(chat_id=home) if home else None
    )
    runner = SimpleNamespace(adapters=adapters, config=config)
    mod = types.ModuleType("gateway.run")
    mod._gateway_runner_ref = runner_ref or (lambda: runner)
    return mod


class FailingClient(_inb.FakeClient):
    """Zalo từ chối mọi tin văn bản tới các chat trong ``fail_for``."""

    def __init__(self, fail_for=(USER,), exc=ERR_200):
        super().__init__()
        self.fail_for = set(fail_for)
        self.exc = exc

    async def send_text(self, user_id, text, quote_message_id=None):
        if user_id in self.fail_for:
            raise self.exc
        return await super().send_text(user_id, text, quote_message_id)


class AlertTestBase(_inb.AdapterTestBase):
    def setUp(self):
        super().setUp()
        for k in ("ZALO_OA_ALERT_TO", "ZALO_PERSONAL_HOME_CHANNEL"):
            self._env[k] = os.environ.pop(k, None)  # tearDown của lớp cha trả lại
        self.client = FailingClient()
        self.bot.client = self.client
        self.zp = FakeZp()
        self.use_gateway(_gateway_run(self.zp))
        grace = mock.patch.object(A._alert, "ALERT_GRACE_S", 0)
        grace.start()
        self.addCleanup(grace.stop)
        self.bot.window.mark_inbound(USER)

    def use_gateway(self, module):
        if module is None:
            sys.modules.pop("gateway.run", None)
        else:
            sys.modules["gateway.run"] = module
        self.addCleanup(sys.modules.pop, "gateway.run", None)

    async def drain(self):
        while self.bot._tasks:
            await asyncio.gather(*list(self.bot._tasks), return_exceptions=True)

    def run_async(self, coro_fn):
        """Chạy kịch bản rồi chờ hết task nền (cảnh báo)."""
        async def main():
            out = await coro_fn()
            await self.drain()
            return out

        return asyncio.run(main())

    def fail_once(self, chat=USER, text="Dạ hồ sơ cần CCCD bản gốc ạ", **kw):
        return self.run_async(lambda: self.bot.send(chat, text, **kw))


class DedupeTest(AlertTestBase):
    def test_hai_lan_send_hong_chi_bao_mot_lan(self):
        async def go():
            first = await self.bot.send(USER, "Dạ hồ sơ cần CCCD ạ", reply_to="m1")
            # Gateway gửi lại bản text thuần cho CÙNG câu trả lời.
            second = await self.bot.send(USER, "Dạ hồ sơ cần CCCD ạ")
            await self.drain()
            third = await self.bot.send(USER, "Dạ anh cần hỏi thêm gì không ạ")
            return first, second, third

        results = self.run_async(go)
        self.assertTrue(all(not r.success for r in results))
        self.assertIn("-200", results[0].error)
        self.assertEqual(len(self.zp.sent), 1)
        chat, text = self.zp.sent[0]
        self.assertEqual(chat, "home-zp")
        self.assertIn("KHÔNG gửi được trả lời", text)

    def test_qua_10_phut_thi_bao_lai(self):
        self.fail_once()
        self.bot._alerts.mark_alerted(USER, now=time.time() - S.ALERT_DEDUPE_S - 1)
        self.fail_once()
        self.assertEqual(len(self.zp.sent), 2)

    def test_khong_bao_cho_chat_cua_chu_oa(self):
        self.client.fail_for = {OWNER}
        self.bot.window.mark_inbound(OWNER)
        r = self.fail_once(chat=OWNER, text="📊 trạng thái")
        self.assertFalse(r.success)
        self.assertEqual(self.zp.sent, [])
        self.assertEqual(self.bot._alerts.pending, {})

    def test_tat_bang_env_off(self):
        os.environ["ZALO_OA_ALERT_TO"] = "off"
        r = self.fail_once()
        self.assertFalse(r.success)
        self.assertEqual(self.zp.sent, [])
        self.assertEqual(self.client.texts, [])

    def test_ban_gui_lai_thanh_cong_thi_huy_canh_bao(self):
        async def go():
            with mock.patch.object(A._alert, "ALERT_GRACE_S", 0.05):
                await self.bot.send(USER, "Dạ hồ sơ cần CCCD ạ")
                self.client.fail_for.clear()  # bản text thuần của gateway lọt
                ok = await self.bot.send(USER, "Dạ hồ sơ cần CCCD ạ")
                await asyncio.sleep(0.1)
            return ok

        self.assertTrue(self.run_async(go).success)
        self.assertEqual(self.zp.sent, [])
        # Huỷ không phải "đã báo": lần hỏng thật sau đó vẫn được báo.
        self.client.fail_for.add(USER)
        self.fail_once()
        self.assertEqual(len(self.zp.sent), 1)


class TargetTest(AlertTestBase):
    def test_home_channel_lay_tu_env_khi_gateway_khong_co(self):
        self.use_gateway(_gateway_run(self.zp, home=None))
        os.environ["ZALO_PERSONAL_HOME_CHANNEL"] = "env-home"
        self.fail_once()
        self.assertEqual(self.zp.sent[0][0], "env-home")

    def test_chat_zalo_personal_chi_dinh_ro(self):
        os.environ["ZALO_OA_ALERT_TO"] = "zalo-personal:grp-42"
        self.fail_once()
        self.assertEqual(self.zp.sent[0][0], "grp-42")

    def test_oa_owner_gui_qua_chinh_oa(self):
        os.environ["ZALO_OA_ALERT_TO"] = "oa:owner"
        self.bot.window.mark_inbound(OWNER)
        self.fail_once()
        self.assertEqual(self.zp.sent, [])
        self.assertEqual(len(self.client.texts), 1)
        to, text, _ = self.client.texts[0]
        self.assertEqual(to, OWNER)
        self.assertIn("KHÔNG gửi được trả lời", text)

    def test_khong_co_zalo_personal_thi_lui_ve_chu_oa(self):
        self.use_gateway(None)
        self.bot.window.mark_inbound(OWNER)
        self.fail_once()
        self.assertEqual(self.client.texts[0][0], OWNER)

    def test_zalo_personal_loc_bo_tin_thi_thu_kenh_sau(self):
        # Bộ lọc kênh cá nhân trả success + dropped: tin chưa tới ai cả.
        self.zp.result = SendResult(success=True, raw_response={"dropped": "operational"})
        self.bot.window.mark_inbound(OWNER)
        self.fail_once()
        self.assertEqual(len(self.zp.sent), 1)
        self.assertEqual(self.client.texts[0][0], OWNER)

    def test_khong_co_kenh_nao_thi_chi_log(self):
        self.use_gateway(None)
        self.bot.owner_uid = ""
        with self.assertLogs(A.logger, level="WARNING") as logs:
            r = self.fail_once()
        self.assertFalse(r.success)
        self.assertTrue(any("kenh_bao=none" in line for line in logs.output))
        self.assertEqual(self.bot._alerts.pending, {})


class SafetyTest(AlertTestBase):
    def test_kenh_bao_nem_loi_khong_lam_vo_send(self):
        self.zp.exc = RuntimeError("sidecar chết")
        self.bot.window.mark_inbound(OWNER)
        r = self.fail_once()
        self.assertFalse(r.success)
        self.assertIn("-200", r.error)
        # Lỗi kênh đầu → thử chủ OA.
        self.assertEqual(self.client.texts[0][0], OWNER)

    def test_dung_canh_bao_loi_khong_lam_vo_send(self):
        with mock.patch.object(A._alert, "resolve_targets", side_effect=RuntimeError("hỏng")):
            r = self.fail_once()
        self.assertFalse(r.success)
        self.assertIn("-200", r.error)

    def test_runner_ref_nem_loi_thi_lui_ve_chu_oa(self):
        def boom():
            raise RuntimeError("runner đã tắt")

        self.use_gateway(_gateway_run(runner_ref=boom))
        self.bot.window.mark_inbound(OWNER)
        self.fail_once()
        self.assertEqual(self.client.texts[0][0], OWNER)

    def test_cau_bao_tri_hong_thi_khong_bao(self):
        A._set_maintenance(True, "Bên em bảo trì tới 15h30 ạ")
        self.feed(_inb._event(msg_id="bt-1"))
        self.assertEqual(self.bot.dispatched, [])
        self.assertEqual(self.bot._alerts.pending, {})
        self.assertEqual(self.zp.sent, [])

    def test_loi_chao_hong_thi_khong_bao(self):
        self.bot.welcome_message = "Cảm ơn anh chị đã quan tâm ạ"
        self.feed({"event_name": "follow", "follower": {"id": USER}, "timestamp": "1"})
        self.assertEqual(self.bot._alerts.pending, {})


class AlertContentTest(AlertTestBase):
    def test_noi_dung_co_tin_khach_va_cau_bot_dinh_tra_loi(self):
        hoi = "Cho em hỏi thủ tục đăng ký tên miền .vn cho hộ kinh doanh " + "x" * 300
        self.feed(_inb._event(text=hoi, msg_id="q1"))
        dap = "Dạ hồ sơ gồm CCCD và giấy phép kinh doanh. " + "y" * 600
        self.fail_once(text=dap)

        text = self.zp.sent[0][1]
        self.assertIn(f"«{S.clip(hoi, 200)}»", text)
        self.assertIn(f"«{S.clip(dap, 300)}»", text)
        self.assertNotIn("x" * 250, text)
        self.assertNotIn("y" * 350, text)
        self.assertIn("Khách A", text)  # tên từ profile đã cache lúc nhận tin
        self.assertIn("(mã ..user-1)", text)
        self.assertIn("Lỗi Zalo: -200 Send message failed", text)
        self.assertIn("OA Manager", text)
        # Kênh cá nhân bỏ tin MỞ ĐẦU bằng emoji ở chat không phải của chủ.
        self.assertTrue(text[0].isalpha())

    def test_anh_cua_khach_thanh_nhan_giu_cho(self):
        img = Path(self.dir) / "a.jpg"
        img.write_bytes(b"\xff\xd8\xff")
        ev = _inb._event(
            name="user_send_image",
            msg_id="i1",
            message={
                "msg_id": "i1",
                "attachments": [{"type": "image", "payload": {"url": "https://cdn/a.jpg"}}],
            },
        )
        with mock.patch.object(A._media, "download_to", return_value=img):
            self.feed(ev)
        self.fail_once()
        self.assertIn("Khách nhắn: «[ảnh]»", self.zp.sent[0][1])

    def test_ngoai_cua_so_cung_bao(self):
        self.fail_once(chat="khach-cu-123456")
        text = self.zp.sent[0][1]
        self.assertIn("Lý do: ngoài cửa sổ gửi tin", text)
        self.assertIn("(mã ..123456)", text)

    def test_dong_log_du_de_do_va_khong_chua_chu_cua_khach(self):
        with self.assertLogs(A.logger, level="WARNING") as logs:
            self.fail_once(text="Dạ bí mật của khách", reply_to="m9")
        line = next(x for x in logs.output if "gửi hỏng" in x)
        self.assertIn(
            "gửi hỏng chat=..user-1 code=-200 msg=Send message failed quote_thu=True "
            "kenh_bao=zalo-personal",
            line,
        )
        self.assertFalse(any("bí mật" in x for x in logs.output))

    def test_tep_gateway_gui_hong_thi_bao(self):
        r = self.run_async(lambda: self.bot.send_document(USER, "/khong/co/to-khai.pdf"))
        self.assertFalse(r.success)
        self.assertIn("[tệp to-khai.pdf]", self.zp.sent[0][1])

    def test_tool_gui_tep_hong_thi_khong_bao(self):
        # Tool oa_send_* trả lỗi về cho agent — agent tự trả lời khách bằng chữ.
        r = self.run_async(lambda: self.bot._send_attachment(USER, Path("/khong/co/a.pdf"), ""))
        self.assertFalse(r.success)
        self.assertEqual(self.zp.sent, [])

    def test_ten_oa_lay_tu_getoa(self):
        self.client.oa_name = "VNNIC Đà Nẵng"
        self.fail_once()
        self.assertTrue(self.zp.sent[0][1].startswith("Cảnh báo ⚠️ OA VNNIC Đà Nẵng: "))


class FakeSMTP:
    """Thay smtplib.SMTP: ghi lại từng bước, ném lỗi ở bước ``fail_at``."""

    instances: list = []
    fail_at = None  # "connect" | "starttls" | "login" | "send"
    exc: BaseException = RuntimeError("chưa đặt")
    delay = 0.0

    def __init__(self, host, port, timeout=None):
        self.calls = [("connect", host, port, timeout)]
        self.message = None
        self.raw = b""
        FakeSMTP.instances.append(self)
        self._maybe_fail("connect")

    def _maybe_fail(self, step):
        if FakeSMTP.fail_at == step:
            raise FakeSMTP.exc

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        self.calls.append(("quit",))
        return False

    def starttls(self, context=None):
        self.calls.append(("starttls", context))
        self._maybe_fail("starttls")

    def login(self, user, password):
        self.calls.append(("login", user, password))
        self._maybe_fail("login")

    def send_message(self, msg):
        if FakeSMTP.delay:
            time.sleep(FakeSMTP.delay)
        self.message, self.raw = msg, bytes(msg)
        self.calls.append(("send",))
        self._maybe_fail("send")


class EmailTargetTest(AlertTestBase):
    PASSWORD = "s3cret-pw"

    def setUp(self):
        super().setUp()
        FakeSMTP.instances, FakeSMTP.fail_at, FakeSMTP.delay = [], None, 0.0
        smtp = mock.patch.object(A._alert.smtplib, "SMTP", FakeSMTP)
        smtp.start()
        self.addCleanup(smtp.stop)
        self.pw_file = Path(self.dir) / "smtp-password"
        self.pw_file.write_text(self.PASSWORD + "\n", encoding="utf-8")
        os.chmod(self.pw_file, 0o600)
        for k, v in {
            "ZALO_OA_ALERT_TO": "email:truc@example.com; phong@example.com , oa:owner",
            "ZALO_OA_ALERT_SMTP_HOST": "smtp.example.net",
            "ZALO_OA_ALERT_SMTP_PORT": None,
            "ZALO_OA_ALERT_SMTP_USER": "canhbao@example.net",
            "ZALO_OA_ALERT_SMTP_PASSWORD_FILE": str(self.pw_file),
            "ZALO_OA_ALERT_SMTP_PASSWORD": None,
            "ZALO_OA_ALERT_SMTP_FROM": "Ông Bụt OA <no-reply@tinomail.com>",
        }.items():
            self.setenv(k, v)
        self.bot.window.mark_inbound(OWNER)  # đường lùi oa:owner gửi được
        self.client.oa_name = "VNNIC Đà Nẵng"

    def setenv(self, key, value):
        self._env.setdefault(key, os.environ.get(key))
        if value is None:
            os.environ.pop(key, None)
        else:
            os.environ[key] = value

    def test_gui_email_starttls_truoc_dang_nhap_va_dung_noi_dung(self):
        with self.assertLogs(A.logger, level="WARNING") as logs:
            self.fail_once()
        self.assertIn("kenh_bao=email", "\n".join(logs.output))
        self.assertEqual(len(FakeSMTP.instances), 1)
        smtp = FakeSMTP.instances[0]
        self.assertEqual([c[0] for c in smtp.calls],
                         ["connect", "starttls", "login", "send", "quit"])
        self.assertEqual(smtp.calls[0][1:], ("smtp.example.net", 587, 20))
        ctx = smtp.calls[1][1]
        self.assertIsInstance(ctx, ssl.SSLContext)
        self.assertEqual(ctx.verify_mode, ssl.CERT_REQUIRED)
        self.assertTrue(ctx.check_hostname)
        # Mật khẩu đọc từ file, bỏ dấu xuống dòng cuối.
        self.assertEqual(smtp.calls[2][1:], ("canhbao@example.net", self.PASSWORD))

        msg = smtp.message
        self.assertEqual(msg["To"], "truc@example.com, phong@example.com")
        self.assertEqual(str(msg["From"]), "Ông Bụt OA <no-reply@tinomail.com>")
        self.assertEqual(
            str(msg["Subject"]),
            "[Cảnh báo] OA VNNIC Đà Nẵng: không gửi được trả lời cho khách Khách A",
        )
        self.assertTrue(msg["Message-ID"].endswith("@tinomail.com>"))
        self.assertTrue(msg["Date"])
        self.assertEqual(msg.get_content_charset(), "utf-8")
        body = msg.get_content()
        self.assertIn("KHÔNG gửi được trả lời cho khách Khách A", body)
        self.assertIn("Lỗi Zalo: -200 Send message failed", body)
        self.assertNotIn(self.PASSWORD.encode(), smtp.raw)
        # Email tới là xong: không gửi thêm qua kênh khác.
        self.assertEqual(self.client.texts, [])
        self.assertEqual(self.zp.sent, [])

    def _assert_fell_back_to_owner(self, logs, expect):
        out = "\n".join(logs.output)
        self.assertIn(expect, out)
        self.assertNotIn(self.PASSWORD, out)
        self.assertEqual(self.client.texts[0][0], OWNER)
        self.assertIn("KHÔNG gửi được trả lời", self.client.texts[0][1])

    def test_sai_mat_khau_thi_lui_ve_kenh_sau(self):
        FakeSMTP.fail_at = "login"
        FakeSMTP.exc = smtplib.SMTPAuthenticationError(535, b"5.7.8 Authentication failed")
        with self.assertLogs(level="WARNING") as logs:
            self.fail_once()
        self._assert_fell_back_to_owner(logs, "SMTPAuthenticationError 535 5.7.8 Authentication failed")

    def test_ket_noi_qua_han_thi_lui_ve_kenh_sau(self):
        FakeSMTP.fail_at = "connect"
        FakeSMTP.exc = TimeoutError("timed out")
        with self.assertLogs(level="WARNING") as logs:
            self.fail_once()
        self._assert_fell_back_to_owner(logs, "gửi email cảnh báo lỗi: TimeoutError")

    def test_tong_thoi_gian_qua_han_thi_lui_ve_kenh_sau(self):
        FakeSMTP.delay = 0.3
        with mock.patch.object(A._alert, "EMAIL_TIMEOUT_S", 0.05), \
             self.assertLogs(level="WARNING") as logs:
            self.fail_once()
        self._assert_fell_back_to_owner(logs, "gửi email cảnh báo lỗi: TimeoutError")

    def test_file_mat_khau_rong_thi_lui_ve_kenh_sau(self):
        self.pw_file.write_text("\n", encoding="utf-8")
        with self.assertLogs(level="WARNING") as logs:
            self.fail_once()
        self._assert_fell_back_to_owner(logs, "SmtpSetupError mật khẩu SMTP rỗng")
        self.assertEqual(FakeSMTP.instances, [])

    def test_mat_khau_tu_bien_chi_khi_khong_dat_file(self):
        self.setenv("ZALO_OA_ALERT_SMTP_PASSWORD", "pw-tu-bien")
        self.fail_once()
        self.assertEqual(FakeSMTP.instances[0].calls[2][2], self.PASSWORD)  # file thắng
        self.bot._alerts.mark_alerted(USER, now=0)  # qua 10 phút
        self.setenv("ZALO_OA_ALERT_SMTP_PASSWORD_FILE", None)
        self.fail_once()
        self.assertEqual(FakeSMTP.instances[1].calls[2][2], "pw-tu-bien")

    def test_thieu_cau_hinh_thi_bo_qua_email(self):
        self.setenv("ZALO_OA_ALERT_SMTP_HOST", None)
        with self.assertLogs(level="WARNING") as logs:
            self.fail_once()
        out = "\n".join(logs.output)
        self.assertIn("bỏ kênh email cảnh báo: thiếu ZALO_OA_ALERT_SMTP_HOST", out)
        self.assertIn("kenh_bao=oa:owner", out)
        self.assertEqual(FakeSMTP.instances, [])
        self.assertEqual(self.client.texts[0][0], OWNER)

    def test_email_hong_ma_khong_con_kenh_nao_thi_log_cuoi(self):
        self.setenv("ZALO_OA_ALERT_TO", "email:truc@example.com")
        FakeSMTP.fail_at = "send"
        FakeSMTP.exc = smtplib.SMTPRecipientsRefused({"truc@example.com": (550, b"no such user")})
        with self.assertLogs(level="WARNING") as logs:
            self.fail_once()
        out = "\n".join(logs.output)
        self.assertIn("SMTPRecipientsRefused 550", out)
        self.assertIn("KHÔNG báo được người trực", out)
        self.assertEqual(self.client.texts, [])


class FileNotInRecentImagesTest(_inb.AdapterTestBase):
    """Gợi ý "gửi dạng ẢNH, không phải File" của tool landing chỉ đúng khi
    tệp thật sự không vào sổ ảnh — khoá hành vi đó lại."""

    def test_tep_khach_gui_khong_vao_so_anh(self):
        f = Path(self.dir) / "anh-gui-dang-file.jpg"
        f.write_bytes(b"\xff\xd8\xff")
        ev = _inb._event(
            name="user_send_file",
            msg_id="f1",
            message={
                "msg_id": "f1",
                "attachments": [{"type": "file", "payload": {"url": "https://cdn/f.jpg"}}],
            },
        )
        with mock.patch.object(A._media, "download_to", return_value=f):
            self.feed(ev)
        self.assertEqual(len(self.bot.dispatched), 1)
        self.assertEqual(self.bot.recent_images(USER), [])


class PureHelpersTest(unittest.TestCase):
    def test_alert_plan(self):
        default = [S.ZALO_PERSONAL, S.OA_OWNER]
        self.assertEqual(S.alert_plan(None), default)
        self.assertEqual(S.alert_plan("  "), default)
        for off in ("off", "OFF", "none"):
            self.assertEqual(S.alert_plan(off), [])
        self.assertEqual(S.alert_plan("oa:owner"), [S.OA_OWNER])
        # Giá trị đặt tay = đúng các kênh liệt kê, theo đúng thứ tự.
        self.assertEqual(S.alert_plan("zalo-personal"), [S.ZALO_PERSONAL])
        self.assertEqual(S.alert_plan("zalo-personal: 123 "), ["zalo-personal:123"])
        with self.assertLogs(S.logger, level="WARNING"):
            self.assertEqual(S.alert_plan("telegram"), default)

    def test_alert_plan_danh_sach_dau_phay(self):
        self.assertEqual(
            S.alert_plan(" email:a@x.com ; b@y.vn , OA:Owner ,zalo-personal:grp "),
            ["email:a@x.com;b@y.vn", S.OA_OWNER, "zalo-personal:grp"],
        )
        self.assertEqual(S.alert_plan("email:trungntk35@gmail.com,oa:owner"),
                         ["email:trungntk35@gmail.com", S.OA_OWNER])
        # Mục lạ/sai bị bỏ (có log), mục đúng giữ nguyên; trùng thì gộp.
        with self.assertLogs(S.logger, level="WARNING") as logs:
            plan = S.alert_plan("telegram, email:khong-phai-email, oa:owner,, oa:owner")
        self.assertEqual(plan, [S.OA_OWNER])
        self.assertEqual(len(logs.output), 2)
        with self.assertLogs(S.logger, level="WARNING"):
            self.assertEqual(S.alert_plan("email:, email:a@b"), [S.ZALO_PERSONAL, S.OA_OWNER])

    def test_tieu_de_email(self):
        self.assertEqual(
            S.format_subject(oa_name="VNNIC Đà Nẵng", customer_name="Lan\nAnh", chat_id="u123456"),
            "[Cảnh báo] OA VNNIC Đà Nẵng: không gửi được trả lời cho khách Lan Anh",
        )
        self.assertEqual(
            S.format_subject(oa_name="", customer_name="", chat_id="9876543210"),
            "[Cảnh báo] Zalo OA: không gửi được trả lời cho khách mã ..543210",
        )

    def test_parse_send_error(self):
        self.assertEqual(S.parse_send_error("[-200] Send message failed"),
                         (-200, "Send message failed"))
        self.assertEqual(S.parse_send_error("hết lượt thử: [-32] reached limit"),
                         (-32, "reached limit"))
        self.assertEqual(S.parse_send_error("ngoài cửa sổ gửi tin: x"),
                         (None, "ngoài cửa sổ gửi tin: x"))
        self.assertEqual(S.parse_send_error(None), (None, "không rõ lỗi"))

    def test_clip_gom_mot_dong_va_cat(self):
        self.assertEqual(S.clip("a\n\n  b", 10), "a b")
        out = S.clip("z" * 500, 200)
        self.assertEqual(len(out), 200)
        self.assertTrue(out.endswith("…"))

    def test_inbound_summary(self):
        self.assertEqual(S.inbound_summary("user_send_image", "image", ""), "[ảnh]")
        self.assertEqual(S.inbound_summary("user_send_image", "image", "ảnh hồ sơ"),
                         "[ảnh] ảnh hồ sơ")
        self.assertEqual(S.inbound_summary("user_send_sticker", "image", ""), "[sticker]")
        self.assertEqual(S.inbound_summary("user_send_text", "", " chào "), "chào")

    def test_gio_viet_nam_du_may_chu_chay_utc(self):
        ts = datetime.datetime(2026, 12, 8, 7, 5, tzinfo=datetime.timezone.utc).timestamp()
        text = S.format_alert(oa_name="", customer_name="", chat_id="1234567890",
                              failed_at=ts, error="[-200] Send message failed",
                              customer_text="", reply_text="Dạ")
        self.assertIn("lúc 14:05 08/12", text)
        self.assertIn("Zalo OA:", text)
        self.assertIn("chưa rõ tên", text)
        self.assertIn("(mã ..567890)", text)
        self.assertIn("Khách nhắn: (bot không còn lưu tin của khách)", text)

    def test_delivered(self):
        self.assertTrue(S.delivered(SendResult(success=True)))
        self.assertFalse(S.delivered(SendResult(success=False, error="x")))
        self.assertFalse(S.delivered(SendResult(success=True, raw_response={"dropped": "x"})))
        self.assertFalse(S.delivered(None))

    def test_find_zalo_personal_khong_co_gi_thi_rong(self):
        sys.modules.pop("gateway.run", None)
        self.assertEqual(S.find_zalo_personal(), (None, ""))
        cases = (
            _gateway_run(runner_ref=lambda: None),  # gateway chưa dựng runner
            _gateway_run(zp=None),  # không cài plugin zalo-personal
            _gateway_run(FakeZp(), home=None),  # không có home channel, không env
        )
        saved = os.environ.pop("ZALO_PERSONAL_HOME_CHANNEL", None)
        try:
            for mod in cases:
                sys.modules["gateway.run"] = mod
                self.assertEqual(S.find_zalo_personal(), (None, ""))
        finally:
            sys.modules.pop("gateway.run", None)
            if saved is not None:
                os.environ["ZALO_PERSONAL_HOME_CHANNEL"] = saved

    def test_ledger_chong_trung_va_co_tran(self):
        book = S.AlertLedger(max_chats=3, dedupe_s=600)
        self.assertTrue(book.can_alert("a", now=1000))
        book.mark_alerted("a", now=1000)
        self.assertFalse(book.can_alert("a", now=1599))
        self.assertTrue(book.can_alert("a", now=1600))
        book.pending["b"] = object()
        self.assertFalse(book.can_alert("b", now=1000))
        for i in range(5):
            book.note_inbound(f"c{i}", f"tin {i}")
        self.assertEqual(book.last_inbound("c0"), "")
        self.assertEqual(book.last_inbound("c4"), "tin 4")


if __name__ == "__main__":
    unittest.main()
