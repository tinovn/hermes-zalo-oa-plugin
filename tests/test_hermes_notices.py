"""Chặn MỌI câu hệ thống tiếng Anh của Hermes trước khi tới khách Zalo OA (Palm City báo 23/12).

Hai câu đã lọt tới khách: "↪ Redirected current run. I'll adjust using your correction." (tin báo bận)
và "Your request was not processed. Send it again if you still want me to carry it out." (viết cứng
trong agent/turn_failure_copy.py). Bộ regex gõ tay không có hai câu này → nay sinh mẫu từ chính Hermes.
"""
import os
import re
import sys
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import hermes_notices as hn  # noqa: E402

try:  # chạy được khi có Hermes (VPS / testenv); máy dev không có thì bỏ qua phần quét toàn bộ
    import agent  # noqa: F401
    _HAS_HERMES = True
except Exception:  # pragma: no cover
    _HAS_HERMES = False

CATALOG = {
    "gateway.busy.redirected_head": "↪ Redirected current run",
    "gateway.busy.redirected_tail": ". I'll adjust using your correction.",
    "gateway.busy.ack": "{head}{detail}{tail}",
    "gateway.busy.drain_rejected": "⏳ Gateway is {action} and is not accepting another turn right now.",
    "gateway.errors.provider_down": "The model provider is unavailable right now ({error}). Try again later.",
    "approval.prompt_short": "      Choice [o/s/D]: ",
    "cli.banner": "Welcome to the Hermes command line interface, have fun",
}
CONSTANTS = {"FAILED_TURN_NOTICE": "Your request was not processed. Send it again if you still want me to carry it out."}

# Câu trả lời thật của bot (lấy từ tin đã giao 22/12) + một câu tiếng Anh cho khách nước ngoài: không được chặn.
REAL = [
    "Dạ căn T3-06-03 hiện còn hàng ạ.\n\nLoại căn: 2PN góc\nGiá niêm yết khách Việt: 14.918.371.934đ, đã gồm VAT.",
    "Dạ em đã nhận được sticker “Hi!” rất dễ thương ạ 😊",
    "Dạ với các căn 2PN đang còn hàng, bảng hàng hiện ghi nhận 5 mã phương án thanh toán: VBTT, Standard, Loan, Special và Fast.",
    "Unit T4-17-03 is available: 2 bedrooms, river view, 120.2 m², foreign buyer price 23.14 billion VND incl. VAT.",
]


class Templates(unittest.TestCase):
    def setUp(self):
        self.m = hn.build(CATALOG, CONSTANTS)

    def test_both_leaked_sentences_are_caught(self):
        busy = "↪ Redirected current run. I'll adjust using your correction."
        self.assertEqual(self.m.filter(busy), (None, False))
        text, resend = self.m.filter(CONSTANTS["FAILED_TURN_NOTICE"])
        self.assertIsNone(text)
        self.assertTrue(resend)

    def test_placeholders_and_whitespace_are_wildcards(self):
        self.assertEqual(self.m.filter("⏳ Gateway is restarting and is not accepting\nanother turn right now."), (None, True))
        self.assertEqual(self.m.filter("The model provider is unavailable right now (HTTP 502). Try again later."),
                         (None, True))

    def test_only_chat_namespaces_and_enough_letters(self):
        keys = {t.key for t in self.m.templates}
        self.assertNotIn("cli.banner", keys)            # CLI không gửi ra chat
        self.assertNotIn("gateway.busy.ack", keys)      # toàn placeholder: bắt qua head/tail
        self.assertNotIn("approval.prompt_short", keys)  # < 12 chữ cái: dễ bắt nhầm

    def test_real_answer_next_to_a_notice_survives(self):
        text, _ = self.m.filter("↪ Redirected current run\nDạ căn T3-06-03 còn hàng ạ.")
        self.assertEqual(text, "Dạ căn T3-06-03 còn hàng ạ.")

    def test_english_remnant_of_a_notice_is_dropped(self):
        msg = CONSTANTS["FAILED_TURN_NOTICE"] + "\n\nDetails: launch_credentials_unavailable"
        self.assertEqual(self.m.filter(msg), (None, True))

    def test_real_replies_pass_untouched(self):
        for reply in REAL:
            self.assertEqual(self.m.filter(reply), (reply, False), reply)

    # ── review bảo mật 23/12 ──
    def test_placeholder_value_on_the_notice_line_is_removed_with_it(self):
        # "{error}" ở cuối câu có thể chứa tiếng Việt: không được giữ lại phần đó như câu trả lời thật.
        m = hn.build({"gateway.errors.provider": "⚠️ Provider error: {error}"}, {})
        self.assertEqual(m.filter("⚠️ Provider error: không kết nối được máy chủ"), (None, True))
        self.assertEqual(self.m.filter("↪ Redirected current run. Dạ em đây ạ"), (None, False))

    def test_long_text_is_filtered_quickly(self):
        import time
        m = hn.build({"gateway.x.many": "Alpha {a} bravo {b} charlie {c} delta {d} echo {e} foxtrot"}, {})
        text = ("Alpha " + "x " * 2000 + "\n") * 25
        t0 = time.time()
        m.filter(text)
        self.assertLess(time.time() - t0, 1.0)

    # ── review bảo mật lần 2: không giới hạn độ dài kiểu "không khớp thì cho qua" ──
    def test_long_placeholder_value_is_still_removed(self):
        m = hn.build({"gateway.errors.provider": "⚠️ Provider error: {error}"}, {})
        self.assertEqual(m.filter("⚠️ Provider error: " + "lỗi máy chủ " * 60), (None, True))

    def test_notice_after_long_text_on_the_same_line_is_removed(self):
        self.assertEqual(self.m.filter("x" * 400 + " ↪ Redirected current run"), (None, False))

    def test_trailing_placeholder_removes_to_the_end_of_the_message(self):
        # Review lần 3: giá trị có thể chứa cả dòng trống → không có ranh giới tin cậy, bỏ tới hết tin.
        m = hn.build({"gateway.errors.provider": "⚠️ Provider error: {error}"}, {})
        msg = "⚠️ Provider error: không kết nối được\n\nmáy chủ đang bận, đoạn hai có dấu tiếng Việt"
        self.assertEqual(m.filter(msg), (None, True))
        msg = "Dạ căn T3-06-03 còn hàng ạ.\n⚠️ Provider error: lỗi"
        self.assertEqual(m.filter(msg), ("Dạ căn T3-06-03 còn hàng ạ.", False))

    def test_too_many_notices_drops_the_whole_message(self):
        msg = "\n".join(["↪ Redirected current run"] * (hn.NoticeMatcher.MAX_HITS + 5) + ["Dạ em đây ạ"])
        self.assertEqual(self.m.filter(msg), (None, False))

    def test_repeated_fragments_stay_linear(self):
        import time
        m = hn.build({"gateway.x.many": "Alpha {a} bravo {b} charlie {c} delta {d} echo {e} foxtrot"}, {})
        text = "alpha bravo charlie delta echo " * 20000 + "foxtrot"
        t0 = time.time()
        self.assertEqual(m.filter(text), (None, False))
        self.assertLess(time.time() - t0, 0.5)

    def test_non_string_catalog_value_does_not_disable_the_catalog(self):
        m = hn.build(dict(CATALOG, **{"gateway.bad": None, "gateway.list": ["x"]}), CONSTANTS)
        self.assertEqual(m.filter("↪ Redirected current run. I'll adjust using your correction."), (None, False))


class FailClosed(unittest.TestCase):
    def setUp(self):
        hn._matcher, hn._built_at = None, 0.0

    def tearDown(self):
        hn._matcher, hn._built_at = None, 0.0

    def test_broken_hermes_source_keeps_baseline_and_retries(self):
        from unittest import mock
        with mock.patch.object(hn, "hermes_sources", side_effect=RuntimeError("locales moved")):
            m = hn.matcher()
        self.assertIsNone(m.filter("↪ Redirected current run. I'll adjust using your correction.")[0])
        self.assertIsNone(m.filter(CONSTANTS["FAILED_TURN_NOTICE"])[0])
        with mock.patch.object(hn, "hermes_sources", return_value=(CATALOG, CONSTANTS)) as ok, \
                mock.patch.object(hn.time, "monotonic", return_value=hn._built_at + hn.RETRY_SECONDS + 1):
            hn.matcher()
        ok.assert_called_once()  # thử dựng lại, không kẹt ở bộ tối thiểu


@unittest.skipUnless(_HAS_HERMES, "cần Hermes (chạy trên VPS / testenv)")
class WholeHermesSpace(unittest.TestCase):
    """Quét TOÀN BỘ tập câu của bản Hermes đang cài, không phải vài câu mẫu."""

    @classmethod
    def setUpClass(cls):
        cls.catalog, cls.constants = hn.hermes_sources()
        cls.m = hn.build(cls.catalog, cls.constants)

    def render(self, text):
        return re.sub(r"\{[^{}]*\}", "X9", text)

    def test_every_chat_catalog_sentence_is_blocked(self):
        eligible = {k: v for k, v in self.catalog.items() if hn.eligible(k, v)}
        missed = [k for k, v in eligible.items() if self.m.filter(self.render(v))[0] is not None]
        print("\n[hermes_notices] catalog: %d câu thuộc nhóm chat, %d đủ dài để chặn, bỏ sót %d"
              % (sum(k.split(".")[0] in hn.NAMESPACES for k in self.catalog), len(eligible), len(missed)))
        self.assertGreater(len(eligible), 500)
        self.assertEqual(missed, [])

    def test_every_failure_copy_constant_is_blocked(self):
        self.assertIn("FAILED_TURN_NOTICE", self.constants)
        copy = {k: v for k, v in self.constants.items() if hn.long_enough(v)}
        short = sorted(set(self.constants) - set(copy))  # mã định danh ("failed_turn"…), không phải câu gửi người dùng
        missed = [k for k, v in copy.items() if self.m.filter(self.render(v))[0] is not None]
        print("[hermes_notices] turn_failure_copy: %d hằng chuỗi, %d là câu cho người dùng, bỏ sót %d; bỏ qua (ngắn): %s"
              % (len(self.constants), len(copy), len(missed), short))
        self.assertIn("FAILED_TURN_NOTICE", copy)
        self.assertEqual(missed, [])

    def test_composed_busy_ack_from_hermes_is_blocked(self):
        from agent.i18n import t
        for mode in ("redirected", "steered", "queued", "interrupting"):
            msg = t("gateway.busy.ack", head=t("gateway.busy.%s_head" % mode), detail="",
                    tail=t("gateway.busy.%s_tail" % mode))
            self.assertEqual(self.m.filter(msg)[0], None, msg)

    def test_real_replies_pass_untouched(self):
        for reply in REAL:
            self.assertEqual(self.m.filter(reply), (reply, False), reply)


if __name__ == "__main__":
    unittest.main()
