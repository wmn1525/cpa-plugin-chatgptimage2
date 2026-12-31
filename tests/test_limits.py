"""无图助手回复、额度耗尽、限流与内容政策拒图检测测试。"""

from __future__ import annotations

import base64
import json
import threading
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from unittest.mock import patch

import helper.protocol as protocol
from helper.errors import HelperError
from helper.limits import classify_assistant_no_image_text, parse_wait_seconds
from helper.protocol import ImageRequest, generate_one, handle_images
from helper.routing import reset_routing_state

PNG_1X1 = base64.b64decode(
    "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mNk+A8AAQUBAScY42YAAAAASUVORK5CYII="
)
OUTPUT_FILE_ID = "file_00000000cccccccccccccccccccccccc"
QUOTA_SCREENSHOT_TEXT = (
    "目前图片生成服务已达到每日使用上限，暂时无法直接生成修改后的图片，需要等待约 9 小时 57 分钟。\n\n"
    "翻译已确定，建议保留原图的三行大标题布局、黑色字体、左侧对齐和副标题两行排版，其他产品、人物及浴室场景全部保持不变。\n"
    "图像生成失败"
)


class _ScenarioHandler(BaseHTTPRequestHandler):
    """按账号/场景模拟无图拒答、限流、tasks 报错与正常轮询出图。"""

    def log_message(self, format: str, *args: object) -> None:
        """关闭测试服务器访问日志。"""

    def _json(self, value: object, status: int = 200) -> None:
        """发送 JSON 响应。"""
        raw = json.dumps(value, ensure_ascii=False).encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(raw)))
        self.end_headers()
        self.wfile.write(raw)

    def _sse(self, frames: list[dict]) -> None:
        """发送 SSE 事件序列。"""
        raw = ("".join("data: " + json.dumps(f, ensure_ascii=False) + "\n\n" for f in frames) + "data: [DONE]\n\n").encode()
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream")
        self.send_header("Content-Length", str(len(raw)))
        self.end_headers()
        self.wfile.write(raw)

    def do_GET(self) -> None:
        """处理首页、会话、tasks 和图片下载。"""
        if self.path == "/":
            raw = b'<html data-build="mock"><script src="/c/mock/_script.js"></script></html>'
            self.send_response(200)
            self.send_header("Content-Type", "text/html")
            self.send_header("Content-Length", str(len(raw)))
            self.end_headers()
            self.wfile.write(raw)
        elif self.path == f"/backend-api/files/{OUTPUT_FILE_ID}/download":
            self._json({"download_url": self.server.base_url + "/out.png"})
        elif self.path == "/out.png":
            self.send_response(200)
            self.send_header("Content-Type", "image/png")
            self.send_header("Content-Length", str(len(PNG_1X1)))
            self.end_headers()
            self.wfile.write(PNG_1X1)
        elif self.path == "/backend-api/tasks":
            self._json(self.server.tasks_payload)
        elif self.path.startswith("/backend-api/conversation/"):
            cid = self.path.rsplit("/", 1)[-1]
            self._json(self.server.conversations.get(cid, {"conversation_id": cid, "mapping": {}}))
        else:
            self._json({}, 404)

    def do_POST(self) -> None:
        """按 Bearer Token 分发不同上游响应场景。"""
        self.rfile.read(int(self.headers.get("Content-Length") or 0))
        auth = (self.headers.get("Authorization") or "").removeprefix("Bearer ").strip()
        if self.path.endswith("/chat-requirements/prepare"):
            self._json({"prepare_token": "prepare", "proofofwork": {"required": False}, "turnstile": {"required": False}})
        elif self.path.endswith("/chat-requirements/finalize"):
            self._json({"token": "requirements"})
        elif self.path == "/backend-api/f/conversation/prepare":
            self._json({"conduit_token": "conduit"})
        elif self.path == "/backend-api/f/conversation":
            scenario = self.server.scenarios.get(auth, "ok")
            cid = f"conv_{auth}"
            if scenario == "quota":
                self.server.conversations[cid] = {"conversation_id": cid, "mapping": {
                    "a": {"message": {"author": {"role": "assistant"}, "metadata": {},
                                      "content": {"parts": [QUOTA_SCREENSHOT_TEXT]}}}}}
                self._sse([{"conversation_id": cid, "message": {
                    "author": {"role": "assistant"}, "metadata": {},
                    "content": {"parts": [QUOTA_SCREENSHOT_TEXT]}}}])
            elif scenario == "policy":
                msg = "This request violates our content policy and cannot be generated."
                self.server.conversations[cid] = {"conversation_id": cid, "mapping": {
                    "a": {"message": {"author": {"role": "assistant"}, "metadata": {}, "content": {"parts": [msg]}}}}}
                self._sse([{"conversation_id": cid, "message": {
                    "author": {"role": "assistant"}, "metadata": {}, "content": {"parts": [msg]}}}])
            elif scenario == "conv_is_error":
                self.server.conversations[cid] = {"conversation_id": cid, "mapping": {
                    "e": {"message": {"author": {"role": "assistant"}, "metadata": {"is_error": True},
                                      "content": {"parts": ["当前生成请求暂时失败，请稍后重试。"]}}}}}
                self._sse([{"conversation_id": cid, "message": {
                    "author": {"role": "assistant"}, "metadata": {}, "content": {"parts": ["正在处理"]}}}])
            elif scenario == "tasks_is_error":
                self.server.conversations[cid] = {"conversation_id": cid, "mapping": {}}
                self.server.tasks_payload = {"tasks": [{"conversation_id": cid, "image_gen_message": {
                    "author": {"role": "assistant"}, "metadata": {"is_error": True},
                    "content": {"content_type": "text", "parts": ["每日使用上限已到，请等待约 2 小时。"]}}}]}
                self._sse([{"conversation_id": cid, "message": {
                    "author": {"role": "assistant"}, "metadata": {}, "content": {"parts": ["正在处理"]}}}])
            elif scenario == "neutral_then_image":
                self.server.conversations[cid] = {"conversation_id": cid, "mapping": {
                    "x": {"message": {"author": {"role": "tool"}, "metadata": {"async_task_type": "image_gen"},
                                      "content": {"parts": [f"file-service://{OUTPUT_FILE_ID}"]}}}}}
                self._sse([{"conversation_id": cid, "message": {
                    "author": {"role": "assistant"}, "metadata": {}, "content": {"parts": ["好的，我来为您绘制。"]}}}])
            else:
                self._sse([{"conversation_id": cid, "message": {
                    "author": {"role": "tool"}, "metadata": {"async_task_type": "image_gen"},
                    "content": {"parts": [f"file-service://{OUTPUT_FILE_ID}"]}}}])
        else:
            self._json({}, 404)

    def do_PATCH(self) -> None:
        """记录被清理的官网会话路径。"""
        self.rfile.read(int(self.headers.get("Content-Length") or 0))
        with self.server.lock:
            self.server.deleted.append(self.path)
        self._json({"ok": True})


class _ScenarioServer:
    """管理场景测试模拟服务生命周期。"""

    def __enter__(self) -> "_ScenarioServer":
        """启动本地随机端口模拟服务。"""
        self.server = ThreadingHTTPServer(("127.0.0.1", 0), _ScenarioHandler)
        self.server.base_url = f"http://127.0.0.1:{self.server.server_port}"
        self.server.scenarios = {}
        self.server.conversations = {}
        self.server.tasks_payload = {"tasks": []}
        self.server.deleted = []
        self.server.lock = threading.Lock()
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()
        return self

    def __exit__(self, *_: object) -> None:
        """关闭模拟服务。"""
        self.server.shutdown()
        self.server.server_close()


class LimitTests(unittest.TestCase):
    """验证额度耗尽、限流、政策拒图与 tasks 错误快速失败及冷却换号。"""

    def setUp(self) -> None:
        """隔离跨测试的凭证冷却状态与轮询游标。"""
        with protocol._cursor_lock:
            protocol._credential_cursor = 0
        with protocol._state_lock:
            protocol._credential_locks.clear()
            protocol._cooldowns.clear()
        reset_routing_state()

    def _payload(self, base_url: str, tokens: list[str]) -> dict:
        """构造通用文生图请求载荷。"""
        return {
            "credentials": [{"access_token": t} for t in tokens],
            "base_url": base_url, "timeout_seconds": 30, "cleanup_conversation": True,
            "content_type": "application/json", "stream": False, "request_path": "/v1/images/generations",
            "body_base64": base64.b64encode(b'{"prompt":"translate"}').decode(),
        }

    def test_classify_screenshot_quota_and_durations(self) -> None:
        """截图中的每日使用上限文案应识别为 429 并解析约 9 小时 57 分钟冷却。"""
        decision = classify_assistant_no_image_text(QUOTA_SCREENSHOT_TEXT)
        self.assertEqual(decision.kind, "image_quota")
        self.assertEqual(decision.status_code, 429)
        self.assertTrue(decision.retryable)
        self.assertEqual(decision.cooldown_seconds, 9 * 3600 + 57 * 60 + 60)
        self.assertEqual(parse_wait_seconds("Please wait 2 hours and 15 minutes."), 2 * 3600 + 15 * 60 + 60)
        self.assertEqual(classify_assistant_no_image_text("违反内容政策，无法生成").status_code, 400)
        self.assertEqual(classify_assistant_no_image_text("好的，正在为您绘制图片。").kind, "unknown")

    def test_quota_cools_account_and_fails_over_immediately(self) -> None:
        """首个账号触发每日上限后应立即冷却并切换到第二个账号成功出图。"""
        with _ScenarioServer() as mock:
            mock.server.scenarios = {"tok-quota": "quota", "tok-ok": "ok"}
            result = handle_images(self._payload(mock.server.base_url, ["tok-quota", "tok-ok"]))
            self.assertEqual(result["status_code"], 200)
            self.assertEqual(base64.b64decode(json.loads(base64.b64decode(result["body_base64"]))["data"][0]["b64_json"]), PNG_1X1)
            self.assertTrue(protocol.credential_cooling(protocol.credential_key({"access_token": "tok-quota"})))
            self.assertIn("/backend-api/conversation/conv_tok-quota", mock.server.deleted)

    def test_content_policy_fails_fast_without_rotation_or_cooldown(self) -> None:
        """内容政策拒图应直接返回 400，不换号也不冷却凭证。"""
        with _ScenarioServer() as mock:
            mock.server.scenarios = {"tok-policy": "policy", "tok-ok": "ok"}
            with self.assertRaises(HelperError) as caught:
                handle_images(self._payload(mock.server.base_url, ["tok-policy", "tok-ok"]))
            self.assertEqual(caught.exception.status_code, 400)
            self.assertEqual(caught.exception.code, "content_policy_violation")
            self.assertFalse(protocol.credential_cooling(protocol.credential_key({"access_token": "tok-policy"})))

    def test_all_429_preserves_http_429(self) -> None:
        """全部账号触发额度限制时应返回 429 而不是 503。"""
        with _ScenarioServer() as mock:
            mock.server.scenarios = {"tok-a": "quota", "tok-b": "quota"}
            with self.assertRaises(HelperError) as caught:
                handle_images(self._payload(mock.server.base_url, ["tok-a", "tok-b"]))
            self.assertEqual(caught.exception.status_code, 429)

    def test_poll_detects_conv_and_tasks_is_error_and_cleans_up(self) -> None:
        """轮询阶段命中会话节点 is_error 或 /backend-api/tasks is_error 均应快速失败并清理会话。"""
        with _ScenarioServer() as mock:
            mock.server.scenarios = {"tok-conv": "conv_is_error", "tok-task": "tasks_is_error"}
            with patch("helper.control.RequestControl.sleep"):
                with self.assertRaises(HelperError):
                    handle_images(self._payload(mock.server.base_url, ["tok-conv"]))
                self.assertIn("/backend-api/conversation/conv_tok-conv", mock.server.deleted)
                with self.assertRaises(HelperError) as caught:
                    handle_images(self._payload(mock.server.base_url, ["tok-task"]))
                self.assertEqual(caught.exception.status_code, 429)
                self.assertIn("/backend-api/conversation/conv_tok-task", mock.server.deleted)

    def test_neutral_text_falls_through_to_polling(self) -> None:
        """中性助手文案应继续轮询直到取回生成图片。"""
        with _ScenarioServer() as mock:
            mock.server.scenarios = {"tok-neutral": "neutral_then_image"}
            with patch("helper.control.RequestControl.sleep"):
                result = handle_images(self._payload(mock.server.base_url, ["tok-neutral"]))
            self.assertEqual(base64.b64decode(json.loads(base64.b64decode(result["body_base64"]))["data"][0]["b64_json"]), PNG_1X1)

    def test_follow_cpa_routing_priority_tiers_and_failover(self) -> None:
        """开启跟随路由时应先用高优先级层，高优先级冷却后自动回退低优先级层。"""
        creds = [{"access_token": "tok-low", "priority": 0}, {"access_token": "tok-high", "priority": 10}]
        picked: list[str] = []
        with patch("helper.protocol.generate_with_credential",
                   side_effect=lambda _r, c, _s, _c: (picked.append(c["access_token"]), {"token": c["access_token"]})[1]):
            generate_one(ImageRequest("a"), creds, {"timeout_seconds": 1, "follow_cpa_routing": True, "routing_strategy": "round-robin"}, 0)
            generate_one(ImageRequest("b"), creds, {"timeout_seconds": 1, "follow_cpa_routing": True, "routing_strategy": "round-robin"}, 0)
            protocol.set_credential_cooldown(protocol.credential_key(creds[1]), 60)
            generate_one(ImageRequest("c"), creds, {"timeout_seconds": 1, "follow_cpa_routing": True, "routing_strategy": "round-robin"}, 0)
        self.assertEqual(picked, ["tok-high", "tok-high", "tok-low"])

    def test_follow_cpa_routing_fill_first(self) -> None:
        """fill-first 应固定消耗首个账号，冷却后再切换同层第二个账号。"""
        creds = [{"access_token": "tok-1", "priority": 5}, {"access_token": "tok-2", "priority": 5}]
        picked: list[str] = []
        with patch("helper.protocol.generate_with_credential",
                   side_effect=lambda _r, c, _s, _c: (picked.append(c["access_token"]), {"token": c["access_token"]})[1]):
            for _ in range(3):
                generate_one(ImageRequest("a"), creds, {"timeout_seconds": 1, "follow_cpa_routing": True, "routing_strategy": "fill-first"}, 0)
            protocol.set_credential_cooldown(protocol.credential_key(creds[0]), 60)
            generate_one(ImageRequest("b"), creds, {"timeout_seconds": 1, "follow_cpa_routing": True, "routing_strategy": "fill-first"}, 0)
        self.assertEqual(picked, ["tok-1", "tok-1", "tok-1", "tok-2"])

    def test_follow_cpa_routing_weighted_round_robin(self) -> None:
        """weighted-round-robin 应按 3:1 权重在 8 次请求中分配为 6 次和 2 次。"""
        creds = [{"access_token": "tok-heavy", "priority": 0, "weight": 3}, {"access_token": "tok-light", "priority": 0, "weight": 1}]
        counts = {"tok-heavy": 0, "tok-light": 0}
        with patch("helper.protocol.generate_with_credential",
                   side_effect=lambda _r, c, _s, _c: (counts.__setitem__(c["access_token"], counts[c["access_token"]] + 1), {"ok": True})[1]):
            for _ in range(8):
                generate_one(ImageRequest("a"), creds, {"timeout_seconds": 1, "follow_cpa_routing": True, "routing_strategy": "weighted-round-robin"}, 0)
        self.assertEqual(counts, {"tok-heavy": 6, "tok-light": 2})

    def test_follow_cpa_routing_disabled_uses_flat_round_robin(self) -> None:
        """关闭跟随路由后应忽略优先级执行全量扁平轮询。"""
        creds = [{"access_token": "tok-high", "priority": 10}, {"access_token": "tok-low", "priority": 0}]
        picked: list[str] = []
        with patch("helper.protocol.generate_with_credential",
                   side_effect=lambda _r, c, _s, _c: (picked.append(c["access_token"]), {"ok": True})[1]):
            for _ in range(2):
                generate_one(ImageRequest("a"), creds, {"timeout_seconds": 1, "follow_cpa_routing": False, "routing_strategy": "fill-first"}, 0)
        self.assertEqual(picked, ["tok-high", "tok-low"])
