"""OpenAI Images API 到 ChatGPT 网页链路的转换层。"""

from __future__ import annotations

import base64
import hashlib
import json
import threading
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import dataclass, field
from email.parser import BytesParser
from email.policy import default
from io import BytesIO
from typing import Any

from PIL import Image

from helper.backend import WebImageBackend, extract_conversation_id, extract_references
from helper.control import RequestControl
from helper.errors import HelperError, UpstreamError
from helper.limits import (
    classify_assistant_no_image_text,
    extract_conversation_diagnostics,
    extract_sse_assistant_text,
    raise_for_no_image_text,
)
from helper.routing import order_credentials, reset_routing_state

_cursor_lock = threading.Lock()
_state_lock = threading.Lock()
_credential_cursor = 0
_credential_locks: dict[str, threading.Lock] = {}
_cooldowns: dict[str, float] = {}


@dataclass
class ImageRequest:
    """保存标准化后的 Images API 请求。"""

    prompt: str
    model: str = "gpt-image-2"
    n: int = 1
    size: str = "1024x1024"
    quality: str = "auto"
    response_format: str = "b64_json"
    stream: bool = False
    images: list[str] = field(default_factory=list)
    masks: list[str] = field(default_factory=list)


def handle_images(payload: dict[str, Any], control: RequestControl | None = None) -> dict[str, Any]:
    """处理一次来自 DLL 的生成或编辑请求。"""
    control = control or RequestControl(float(payload.get("timeout_seconds") or 30))
    request = parse_image_request(base64.b64decode(payload.get("body_base64") or ""),
                                  str(payload.get("content_type") or ""), bool(payload.get("stream")),
                                  str(payload.get("request_path") or ""), str(payload.get("model") or ""))
    credentials = list(payload.get("credentials") or [])
    if not credentials:
        raise HelperError("CPA 中没有可用凭证", 503, "no_credentials")
    results: list[dict[str, Any] | None] = [None] * request.n
    workers = min(request.n, len(credentials), 4)
    with ThreadPoolExecutor(max_workers=max(1, workers)) as executor:
        futures = {executor.submit(generate_one, request, credentials, payload, index, control): index
                   for index in range(request.n)}
        for future in as_completed(futures):
            index = futures[future]
            results[index] = future.result()
    data = [item for item in results if item is not None]
    created = int(time.time())
    if request.stream:
        chunk = {"object": "image.generation.result", "created": created, "model": request.model or "gpt-image-2",
                 "index": 1, "total": len(data), "data": data}
        body = "data: " + json.dumps(chunk, ensure_ascii=False, separators=(",", ":")) + "\n\ndata: [DONE]\n\n"
        content_type = "text/event-stream"
    else:
        body = json.dumps({"created": created, "data": data}, ensure_ascii=False, separators=(",", ":"))
        content_type = "application/json"
    return {"status_code": 200, "headers": {"Content-Type": [content_type]},
            "body_base64": base64.b64encode(body.encode()).decode()}


def parse_image_request(body: bytes, content_type: str, stream_override: bool, request_path: str = "",
                        model_override: str = "") -> ImageRequest:
    """解析 JSON 或 multipart Images API 请求。"""
    fallback_model = model_override.strip() or "gpt-image-2"
    if content_type.lower().startswith("multipart/form-data"):
        values, files = parse_multipart(body, content_type)
        prompt = first(values.get("prompt"))
        model = first(values.get("model")).strip() or fallback_model
        images = files.get("image[]", []) or files.get("image", [])
        masks = files.get("mask", [])
        request = ImageRequest(prompt=prompt, model=model, n=parse_int(first(values.get("n")), 1),
                               size=first(values.get("size")) or "1024x1024",
                               quality=first(values.get("quality")) or "auto",
                               response_format=first(values.get("response_format")) or "b64_json",
                               stream=parse_bool(first(values.get("stream"))) or stream_override,
                               images=images, masks=masks)
    else:
        try:
            value = json.loads(body or b"{}")
        except json.JSONDecodeError as exc:
            raise HelperError(f"请求 JSON 无效: {exc}", 400, "invalid_request") from exc
        model = str(value.get("model") or "").strip() or fallback_model
        images: list[str] = []
        for item in value.get("images") or []:
            if isinstance(item, dict) and item.get("image_url"):
                images.append(str(item["image_url"]))
            elif isinstance(item, str):
                images.append(item)
        if value.get("image_url"):
            images.append(str(value["image_url"]))
        masks: list[str] = []
        mask = value.get("mask")
        if isinstance(mask, dict) and mask.get("image_url"):
            masks.append(str(mask["image_url"]))
        request = ImageRequest(prompt=str(value.get("prompt") or ""), model=model, n=parse_int(value.get("n"), 1),
                               size=str(value.get("size") or "1024x1024"),
                               quality=str(value.get("quality") or "auto"),
                               response_format=str(value.get("response_format") or "b64_json"),
                               stream=bool(value.get("stream")) or stream_override,
                               images=images, masks=masks)
    if not request.prompt.strip():
        raise HelperError("prompt 不能为空", 400, "invalid_request")
    if request.n < 1 or request.n > 4:
        raise HelperError("n 必须在 1 到 4 之间", 400, "invalid_request")
    if request.images == [] and request_path == "/v1/images/edits":
        raise HelperError("图片编辑请求缺少 image", 400, "invalid_request")
    if request.response_format not in {"b64_json", "url"}:
        request.response_format = "b64_json"
    return request


def parse_multipart(body: bytes, content_type: str) -> tuple[dict[str, list[str]], dict[str, list[str]]]:
    """使用标准库 email 解析 multipart 表单与图片。"""
    message = BytesParser(policy=default).parsebytes(
        f"Content-Type: {content_type}\r\nMIME-Version: 1.0\r\n\r\n".encode() + body)
    values: dict[str, list[str]] = {}
    files: dict[str, list[str]] = {}
    for part in message.iter_parts():
        name = part.get_param("name", header="content-disposition") or ""
        data = part.get_payload(decode=True) or b""
        filename = part.get_filename()
        if filename is not None:
            mime = part.get_content_type() or "application/octet-stream"
            files.setdefault(name, []).append(f"data:{mime};base64," + base64.b64encode(data).decode())
        else:
            values.setdefault(name, []).append(data.decode(part.get_content_charset() or "utf-8", "replace"))
    return values, files


def generate_one(request: ImageRequest, credentials: list[dict[str, Any]], settings: dict[str, Any], index: int,
                 control: RequestControl | None = None) -> dict[str, Any]:
    """为单张图片非阻塞轮询 CPA 凭证，忙碌账号不会阻塞换号。"""
    control = control or RequestControl(float(settings.get("timeout_seconds") or 30))
    ordered = order_credentials(
        credentials,
        index,
        credential_key,
        credential_cooling,
        follow_cpa_routing=bool(settings.get("follow_cpa_routing", False)),
        strategy=str(settings.get("routing_strategy") or "round-robin"),
    )
    errors: list[str] = []
    failure_statuses: list[int] = []
    last_error: HelperError | None = None
    attempted: set[str] = set()
    while len(attempted) < len({credential_key(item) for item in ordered}) and not control.expired():
        busy = False
        progressed = False
        for credential in ordered:
            key = credential_key(credential)
            if key in attempted:
                continue
            if credential_cooling(key):
                attempted.add(key)
                continue
            lock = credential_lock(key)
            if not lock.acquire(blocking=False):
                busy = True
                continue
            if credential_cooling(key):
                attempted.add(key)
                lock.release()
                continue
            attempted.add(key)
            progressed = True
            try:
                return generate_with_credential(request, credential, settings, control)
            except UpstreamError as exc:
                errors.append(str(exc))
                failure_statuses.append(exc.status_code)
                last_error = exc
                if exc.status_code in (401, 403):
                    set_credential_cooldown(key, 300)
                elif exc.status_code == 429:
                    set_credential_cooldown(key, exc.cooldown_seconds or 120)
                elif exc.retryable:
                    set_credential_cooldown(key, exc.cooldown_seconds or 30)
            except HelperError as exc:
                if exc.status_code == 400:
                    raise
                errors.append(str(exc))
                failure_statuses.append(exc.status_code)
                last_error = exc
            except Exception as exc:
                errors.append(str(exc))
                set_credential_cooldown(key, 15)
            finally:
                lock.release()
        if busy and not progressed and not control.expired():
            control.sleep(0.02)
            continue
        if not busy or control.expired():
            break
    if control.expired():
        raise HelperError("等待可用 CPA 凭证或网页生图执行超时", 504, "image_timeout")
    if failure_statuses and all(status in (401, 403) for status in failure_statuses):
        raise HelperError(str(last_error), 401, "credential_expired")
    if failure_statuses and all(status == 429 for status in failure_statuses):
        raise HelperError(str(last_error), 429, last_error.code if last_error else "rate_limit_exceeded")
    raise HelperError(errors[-1] if errors else "全部 CPA 凭证均忙碌或不可用", 503, "all_credentials_failed")


def credential_key(credential: dict[str, Any]) -> str:
    """使用 Token 摘要生成不泄露凭证的进程内调度键。"""
    token = str(credential.get("access_token") or "")
    return hashlib.sha256(token.encode()).hexdigest()


def credential_lock(key: str) -> threading.Lock:
    """线程安全地获取单凭证互斥锁。"""
    with _state_lock:
        return _credential_locks.setdefault(key, threading.Lock())


def credential_cooling(key: str) -> bool:
    """检查凭证是否仍处于内存冷却期。"""
    with _state_lock:
        return _cooldowns.get(key, 0) > time.time()


def set_credential_cooldown(key: str, seconds: float) -> None:
    """线程安全地更新凭证冷却截止时间。"""
    with _state_lock:
        _cooldowns[key] = time.time() + seconds


def rotate_credentials(credentials: list[dict[str, Any]], offset: int) -> list[dict[str, Any]]:
    """兼容旧调用的全局扁平轮询入口。"""
    return order_credentials(
        credentials,
        offset,
        credential_key,
        credential_cooling,
        follow_cpa_routing=False,
        strategy="round-robin",
    )


def generate_with_credential(request: ImageRequest, credential: dict[str, Any], settings: dict[str, Any],
                             control: RequestControl) -> dict[str, Any]:
    """使用单个 CPA 凭证执行完整网页生图流程。"""
    proxy_url = str(credential.get("proxy_url") or settings.get("proxy_url") or "")
    backend = WebImageBackend(str(credential.get("access_token") or ""), str(settings.get("base_url") or ""),
                              control, proxy_url, str(settings.get("cf_cookies") or ""))
    conversation_id = ""
    try:
        normalized_images = [normalize_image_source(backend, value) for value in request.images]
        normalized_masks = [normalize_image_source(backend, value) for value in request.masks]
        if normalized_masks:
            normalized_images = composite_masks(normalized_images, normalized_masks)
        references = [backend.upload_image(value, f"image_{number}.png")
                      for number, value in enumerate(normalized_images, start=1)]
        # 上传后的输入图会随用户消息回显在 SSE 和会话历史中，必须排除以免被当成生成结果返回。
        input_file_ids = {str(item.get("file_id") or "") for item in references if item.get("file_id")}
        backend.bootstrap()
        requirements = backend.get_requirements()
        conduit = backend.prepare_conversation(request.prompt, requirements)
        files: list[str] = []
        sediments: list[str] = []
        direct_images: list[str] = []
        assistant_chunks: list[str] = []
        error_chunks: list[str] = []
        # 边收边读 SSE，确保中途报错或超时前也能立刻记录 conversation_id 以便 finally 清理。
        for event in backend.start_generation(request.prompt, requirements, conduit, references):
            conversation_id = conversation_id or extract_conversation_id(event)
            found_files, found_sediments, found_images = extract_references(event)
            append_unique(files, [value for value in found_files if value not in input_file_ids])
            append_unique(sediments, [value for value in found_sediments if value not in input_file_ids])
            append_unique(direct_images, found_images)
            text_piece, is_error = extract_sse_assistant_text(event)
            if text_piece:
                (error_chunks if is_error else assistant_chunks).append(text_piece)
        if direct_images:
            raw = base64.b64decode(direct_images[0])
        else:
            if not conversation_id:
                raise HelperError("上游 SSE 未返回 conversation_id")
            if not files and not sediments:
                sse_error = "".join(error_chunks).strip()
                sse_text = "".join(assistant_chunks).strip()
                if sse_error or classify_assistant_no_image_text(sse_text).kind != "unknown":
                    snapshot = backend.fetch_conversation(conversation_id, timeout=30)
                    snap_files, snap_sediments, _ = extract_references(snapshot)
                    append_unique(files, [value for value in snap_files if value not in input_file_ids])
                    append_unique(sediments, [value for value in snap_sediments if value not in input_file_ids])
                    if not files and not sediments:
                        conv_err, conv_text = extract_conversation_diagnostics(snapshot)
                        raise_for_no_image_text(sse_error or conv_err or sse_text or conv_text,
                                                force_error=bool(sse_error or conv_err))
            if not files and not sediments:
                files, sediments = backend.poll_image_references(
                    conversation_id, files, sediments, control.timeout(), excluded_ids=input_file_ids
                )
            images = backend.download_images(conversation_id, files, sediments)
            if not images:
                raise HelperError("上游完成但未取得图片结果")
            raw = images[0]
        encoded = base64.b64encode(raw).decode()
        item = {"revised_prompt": request.prompt}
        if request.response_format == "url":
            item["url"] = f"data:{image_mime_type(raw)};base64," + encoded
        else:
            item["b64_json"] = encoded
        return item
    except HelperError:
        raise
    except Exception as exc:
        if control.expired():
            raise HelperError("ChatGPT 网页生图请求总超时", 504, "image_timeout") from exc
        raise UpstreamError(f"ChatGPT 网页请求失败: {exc}", 502, True) from exc
    finally:
        if conversation_id and settings.get("cleanup_conversation", True):
            try:
                backend.delete_conversation(conversation_id)
            except Exception:
                pass
        backend.close()


def image_mime_type(raw: bytes) -> str:
    """按文件头识别上游返回的真实图片类型，避免 url 模式标错 MIME。"""
    if raw.startswith(b"\x89PNG\r\n\x1a\n"):
        return "image/png"
    if raw.startswith(b"\xff\xd8\xff"):
        return "image/jpeg"
    if raw[:4] == b"RIFF" and raw[8:12] == b"WEBP":
        return "image/webp"
    if raw[:6] in (b"GIF87a", b"GIF89a"):
        return "image/gif"
    return "image/png"


def normalize_image_source(backend: WebImageBackend, value: str) -> str:
    """把远程 URL、data URL 或纯 Base64 统一为 data URL。"""
    if value.startswith("data:image/"):
        return value
    if value.startswith("http://") or value.startswith("https://"):
        response = backend.session.get(value, timeout=backend.control.timeout(120))
        backend._check(response, "input_image_download")
        mime = str(response.headers.get("content-type") or "image/png").split(";", 1)[0]
        return f"data:{mime};base64," + base64.b64encode(response.content).decode()
    return "data:image/png;base64," + value


def composite_masks(images: list[str], masks: list[str]) -> list[str]:
    """按 chatgpt2api 语义把 mask alpha 通道写入输入图片。"""
    output: list[str] = []
    for index, image_value in enumerate(images):
        image = Image.open(BytesIO(decode_data_url(image_value))).convert("RGBA")
        mask_value = masks[index] if index < len(masks) else masks[-1]
        mask = Image.open(BytesIO(decode_data_url(mask_value)))
        alpha = mask.getchannel("A") if mask.mode == "RGBA" else mask.convert("L")
        image.putalpha(alpha.resize(image.size, Image.Resampling.LANCZOS))
        buffer = BytesIO()
        image.save(buffer, format="PNG")
        output.append("data:image/png;base64," + base64.b64encode(buffer.getvalue()).decode())
    return output


def decode_data_url(value: str) -> bytes:
    """解码图片 data URL。"""
    return base64.b64decode(value.split(",", 1)[1] if "," in value else value)


def parse_int(value: Any, fallback: int) -> int:
    """安全解析整数表单字段。"""
    try:
        return int(value)
    except (TypeError, ValueError):
        return fallback


def parse_bool(value: Any) -> bool:
    """安全解析布尔表单字段。"""
    return str(value or "").strip().lower() in {"1", "true", "yes", "on"}


def first(values: list[str] | None) -> str:
    """获取表单字段的第一个值。"""
    return values[0] if values else ""


def append_unique(target: list[str], values: list[str]) -> None:
    """追加未出现过的非空字符串。"""
    for value in values:
        if value and value not in target:
            target.append(value)
