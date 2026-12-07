"""Turn a user's rough request + screenshots into a clear written requirement
BEFORE it goes to dev_agent.

Why this exists: dev_agent's coder model is text-only and only ever saw the
attachment as a file path, so a screenshot (e.g. a Windows settings checkbox)
was invisible and it guessed the wrong thing to build (2026-12-07 hdr_toggle:
user wanted the "turn HDR off on battery" checkbox, got a plain HDR switch).
A vision-capable model reads the images and writes the requirement; the user
reviews/edits it in the form; only then is it submitted.

Local (qwen3-vl via the model router) by default — screenshots stay on the
machine. Cloud (headless `claude -p` reading the image files) only when the
caller opts in.

Deliberately does NOT invent implementation details (registry keys, APIs):
the requirement says WHAT the user wants, not HOW — that is dev_agent's job.
"""
from __future__ import annotations

import asyncio
import re
from pathlib import Path

from loguru import logger

from backend.model_router import AllProvidersFailedError, ModelRouter

IMAGE_SUFFIXES = {".png", ".jpg", ".jpeg", ".bmp", ".gif", ".webp"}

_THINK_BLOCK = re.compile(r"<think>.*?</think>", re.DOTALL)
_router: ModelRouter | None = None

_FORMAT_RULES = (
    "前提：要開發的工具一律是在 Windows 上執行的命令列工具（.exe／.bat），畫面也都是 Windows 的，不要假設其他作業系統。\n"
    "規則：\n"
    "1. 只能根據使用者的文字與畫面內容，不要編造畫面上沒有的東西。\n"
    "2. 畫面上的介面文字要逐字引用（用「」框起來），並說明它在哪個程式／設定頁、目前是勾選或開啟還是關閉。\n"
    "3. 使用者說「這個選項／這個按鈕」時，要明確指出就是畫面中的哪一個控制項。\n"
    "4. 如果畫面中有容易跟它混淆的相近項目（例如總開關 vs. 底下的子選項），要在【明確不是】寫清楚。\n"
    "5. 只描述「要達成什麼」，不要指定實作方式（不要寫登錄檔路徑、API、指令、程式碼）。\n"
    "6. 看不清楚或沒把握的地方，不要猜，列在【待確認】。\n"
    "7. 一律用繁體中文（介面原文除外），不要用簡體中文。\n"
    "輸出格式（照這幾個標題，沒有內容的寫「無」）：\n"
    "【目標】一兩句話\n"
    "【操作對象】介面原文、所在位置、目前狀態\n"
    "【明確不是】\n"
    "【預期行為與輸出】工具要能做哪些動作，每個動作完成後預期顯示什麼\n"
    "【待確認】"
)


def _get_router() -> ModelRouter:
    global _router
    if _router is None:
        _router = ModelRouter()
    return _router


def _strip_think(text: str) -> str:
    return _THINK_BLOCK.sub("", text).strip()


def _encode_image(path: Path) -> str:
    import base64
    import io

    from PIL import Image

    with Image.open(path) as img:
        if img.mode not in ("RGB", "L"):
            img = img.convert("RGB")
        buf = io.BytesIO()
        img.save(buf, format="JPEG", quality=85)
        return base64.b64encode(buf.getvalue()).decode()


def _user_block(description: str, base_description: str | None) -> str:
    parts = []
    if base_description and base_description.strip():
        parts.append(f"【這個工具目前已有的需求】\n{base_description.strip()}")
    parts.append(f"【使用者這次的描述】\n{description.strip() or '（沒有文字描述，請只依畫面）'}")
    return "\n\n".join(parts)


async def _clarify_local(description: str, base_description: str | None, images: list[Path]) -> dict:
    router = _get_router()

    # Step 1 (one call per image): read accurately, no interpretation — mixing
    # "transcribe" and "interpret" in one VLM pass made it invent content before.
    readings: list[str] = []
    for i, img in enumerate(images, 1):
        b64 = await asyncio.to_thread(_encode_image, img)
        text = await router.chat_with_image(
            "vision",
            [
                {
                    "role": "user",
                    "content": (
                        "請只描述這張畫面實際看到的內容，不要推測使用者的意圖：\n"
                        "1. 逐字抄錄所有可見的文字（保留原文語言），包含每個勾選框／開關旁的文字，"
                        "並標明它是已勾選／未勾選、開啟／關閉。\n"
                        "2. 用一兩句話說明這是哪個程式或設定頁面。\n"
                        "說明部分用繁體中文。"
                    ),
                }
            ],
            image_base64=b64,
        )
        readings.append(f"圖片{i}（{img.name}）：\n{_strip_think(text)}")

    prompt = (
        "你是需求分析師，要把使用者的需求整理成一份清楚的需求，交給另一位負責寫程式的人。\n\n"
        f"{_user_block(description, base_description)}\n\n"
        + ("【畫面內容（由讀圖模型逐張讀出）】\n" + "\n\n".join(readings) + "\n\n" if readings else "")
        + _FORMAT_RULES
    )
    text, model = await router.chat_with_meta("fast_text", [{"role": "user", "content": prompt}])
    return {"requirement": _strip_think(text), "model": f"本機（讀圖 qwen3-vl → 整理 {model}）"}


async def _clarify_cloud(description: str, base_description: str | None, images: list[Path]) -> dict:
    from backend.tasks.claude_chat import ask_claude_reading_files

    if images:
        listing = "\n".join(f"- {p}" for p in images)
        look = f"請先用 Read 工具逐一查看這些截圖：\n{listing}\n\n"
    else:
        look = ""
    prompt = (
        "你是需求分析師，要把使用者的需求整理成一份清楚的需求，交給另一位負責寫程式的人。\n\n"
        f"{look}{_user_block(description, base_description)}\n\n" + _FORMAT_RULES
    )
    result = await ask_claude_reading_files(prompt, [p.parent for p in images])
    if not result.get("ok"):
        raise RuntimeError(result.get("error") or "Claude 沒有回應")
    return {"requirement": result["answer"].strip(), "model": "雲端 Claude"}


async def clarify_requirement(
    description: str,
    base_description: str | None,
    image_paths: list[Path],
    use_cloud: bool = False,
) -> dict:
    """Return ``{"requirement": str, "model": str}``; raises RuntimeError with a
    user-readable message on failure."""
    images = [p for p in image_paths if p.suffix.lower() in IMAGE_SUFFIXES and p.is_file()]
    if not description.strip() and not (base_description or "").strip() and not images:
        raise RuntimeError("請先填需求描述或上傳截圖")
    try:
        if use_cloud:
            return await _clarify_cloud(description, base_description, images)
        return await _clarify_local(description, base_description, images)
    except AllProvidersFailedError as exc:
        logger.warning("requirement clarify failed (local models): {}", exc)
        raise RuntimeError("本機模型沒有回應，請確認 llama-swap 有在跑（或改勾雲端）。") from exc
