"""读取 Orbit 测试截图，校验 Orbit UI 的 My Devices 卡片是否显示了 9 位连接码。"""

import argparse
import base64
import json
import mimetypes
import os
import re
import sys
import time
import uuid

import requests

DEFAULT_API_BASE = "http://100.113.111.18:3000/v1"
DEFAULT_MODELS = ("subq-savant-1.4-free", "mimo-v2.6-flash")
DEFAULT_TIMEOUT = 60
DEFAULT_MAX_ATTEMPTS = 3

PROMPT = (
    'Look at this screenshot of the Orbit remote desktop app.\n'
    'Read the 9-digit DEVICE ID ONLY if it is visibly displayed in the "My Devices" card of the Orbit app UI.\n'
    'An OS permission dialog may overlap part of the app window; if the 9 DEVICE ID digits are still visibly readable, report them.\n'
    'Ignore ALL text and numbers in terminals, logs, browsers, notifications, filenames or background windows.\n'
    'If the My Devices card shows a placeholder like "--- --- ---", loading text, blank area, or the Orbit UI is not visible, return {"code":null}.\n'
    'Return ONLY JSON, no markdown: {"code":"NNN NNN NNN"} or {"code":null}.'
)
CODE_PATTERN = re.compile(r"^\d{3} \d{3} \d{3}$")


def _env_int(name, default):
    raw = os.environ.get(name, "").strip()
    if not raw:
        return default
    try:
        value = int(raw)
    except ValueError:
        return default
    return value if value > 0 else default


def _session_id():
    """同一次 CI run / 同一 runner 复用同一 session，避免 prompt cache 抖动。"""
    explicit = os.environ.get("VISION_SESSION_ID", "").strip()
    if explicit:
        return explicit
    run_id = os.environ.get("GITHUB_RUN_ID", "").strip()
    if run_id:
        runner = f"{os.environ.get('RUNNER_OS', '')}:{os.environ.get('RUNNER_ARCH', '')}"
        return str(uuid.uuid5(uuid.NAMESPACE_URL, f"orbit-ci-vision:{run_id}:{runner}"))
    return str(uuid.uuid4())


def _extract_content(body):
    try:
        message = body["choices"][0]["message"]
    except (KeyError, IndexError, TypeError) as exc:
        raise ValueError(f"unexpected response format: {str(body)[:300]}") from exc
    content = message.get("content")
    if isinstance(content, list):
        content = "".join(
            part.get("text", "") if isinstance(part, dict) else str(part)
            for part in content
        )
    if not isinstance(content, str) or not content.strip():
        raise ValueError(f"empty assistant content: {str(message)[:300]}")
    return content.strip()


def _parse_model_json(text):
    cleaned = text.strip()
    if cleaned.startswith("```"):
        lines = cleaned.splitlines()
        if lines and lines[0].strip().startswith("```"):
            lines = lines[1:]
        if lines and lines[-1].strip() == "```":
            lines = lines[:-1]
        cleaned = "\n".join(lines).strip()
    try:
        data = json.loads(cleaned)
    except json.JSONDecodeError:
        match = re.search(r"\{.*?\}", cleaned, re.S)
        if not match:
            raise ValueError(f"response is not JSON: {cleaned[:300]}")
        data = json.loads(match.group(0))
    if not isinstance(data, dict) or "code" not in data:
        raise ValueError(f"JSON missing 'code': {cleaned[:300]}")
    return data


def _call_once(api_base, api_key, model, image_data_uri, session_id, timeout):
    url = f"{api_base.rstrip('/')}/chat/completions"
    payload = {
        "model": model,
        "messages": [
            {
                "role": "user",
                "content": [
                    {"type": "text", "text": PROMPT},
                    {"type": "image_url", "image_url": {"url": image_data_uri}},
                ],
            }
        ],
        "temperature": 0,
        "max_tokens": 2048,
    }
    headers = {
        "Authorization": f"Bearer {api_key}",
        "Content-Type": "application/json",
        "x-opencode-session": session_id,
    }
    started = time.time()
    response = requests.post(url, headers=headers, json=payload, timeout=timeout)
    elapsed = round(time.time() - started, 2)
    if response.status_code != 200:
        raise RuntimeError(
            f"HTTP {response.status_code}: {response.text[:300]}"
        )
    content = _extract_content(response.json())
    parsed = _parse_model_json(content)
    code = parsed.get("code")
    if code is None:
        return {
            "ok": False,
            "status": "no_code_in_ui",
            "code": None,
            "model": model,
            "elapsed_sec": elapsed,
            "raw_content": content[:500],
        }
    if not isinstance(code, str) or not CODE_PATTERN.fullmatch(code.strip()):
        raise ValueError(f"invalid code format: {code!r}; raw={content[:300]}")
    return {
        "ok": True,
        "status": "verified",
        "code": code.strip(),
        "model": model,
        "elapsed_sec": elapsed,
        "raw_content": content[:500],
    }


def _call_with_retries(api_base, api_key, model, image_data_uri, session_id, timeout, max_attempts):
    last_error = None
    for attempt in range(1, max_attempts + 1):
        try:
            result = _call_once(
                api_base, api_key, model, image_data_uri, session_id, timeout
            )
            result["attempt"] = attempt
            if result.get("status") != "no_code_in_ui" or attempt >= max_attempts:
                return result
            print(
                f"↪️ 视觉模型未读到连接码 model={model} attempt={attempt}/{max_attempts}，重试",
                file=sys.stderr,
            )
            time.sleep(min(2 * attempt, 5))
        except Exception as exc:  # noqa: BLE001 - 视觉模型异常需要兜底/重试
            last_error = str(exc)
            print(
                f"⚠️ 视觉校验失败 model={model} attempt={attempt}/{max_attempts}: {last_error}",
                file=sys.stderr,
            )
            if attempt < max_attempts:
                time.sleep(min(2 * attempt, 5))
    return {
        "ok": False,
        "status": "model_error",
        "code": None,
        "model": model,
        "error": last_error,
        "attempt": max_attempts,
    }


def verify_connection_code(image_path):
    """校验截图中是否在 Orbit UI 的 My Devices 卡片显示了 9 位连接码。"""
    api_base = os.environ.get("VISION_API_BASE", "").strip() or DEFAULT_API_BASE
    api_key = os.environ.get("VISION_API_KEY", "").strip()
    if not api_key:
        raise RuntimeError("VISION_API_KEY is not configured")

    models_raw = os.environ.get("VISION_MODELS", "").strip()
    if models_raw:
        if models_raw.startswith("["):
            try:
                raw_models = json.loads(models_raw)
            except json.JSONDecodeError as exc:
                raise RuntimeError(f"invalid VISION_MODELS JSON list: {exc}") from exc
            if not isinstance(raw_models, list):
                raise RuntimeError("VISION_MODELS JSON value must be a list")
            models = [str(model).strip() for model in raw_models if str(model).strip()]
        else:
            models = [model.strip() for model in models_raw.split(",") if model.strip()]
    else:
        models = list(DEFAULT_MODELS)

    # 去重并保持顺序
    seen = set()
    models = [model for model in models if not (model in seen or seen.add(model))]
    if not models:
        raise RuntimeError("VISION_MODELS is empty")

    timeout = _env_int("VISION_TIMEOUT", DEFAULT_TIMEOUT)
    max_attempts = _env_int("VISION_MAX_ATTEMPTS", DEFAULT_MAX_ATTEMPTS)
    session_id = _session_id()

    with open(image_path, "rb") as fp:
        image_bytes = fp.read()
    mime = mimetypes.guess_type(image_path)[0] or "image/png"
    image_data_uri = f"data:{mime};base64,{base64.b64encode(image_bytes).decode()}"

    attempts = []
    for model in models:
        result = _call_with_retries(
            api_base, api_key, model, image_data_uri, session_id, timeout, max_attempts
        )
        attempts.append(result)
        if result.get("ok"):
            # 不要原地写 result["attempts"]，否则 attempts 中含 result 自身会形成循环引用
            return {**result, "attempts": attempts}
        print(
            f"↪️ 模型 {model} 未通过校验 (status={result.get('status')})，尝试列表中的下一个模型",
            file=sys.stderr,
        )

    last = attempts[-1] if attempts else {}
    final_status = (
        "no_code_in_ui"
        if any(a.get("status") == "no_code_in_ui" for a in attempts)
        else last.get("status", "model_error")
    )
    return {
        "ok": False,
        "status": final_status,
        "code": None,
        "error": last.get("error") or "all vision models failed",
        "attempts": attempts,
        "models": list(models),
    }


def main():
    parser = argparse.ArgumentParser(description="校验 Orbit UI 截图中的连接码")
    parser.add_argument("image", help="截图文件路径")
    args = parser.parse_args()
    result = verify_connection_code(args.image)
    print(json.dumps(result, ensure_ascii=False, indent=2))
    return 0 if result.get("ok") else 1


if __name__ == "__main__":
    sys.exit(main())
