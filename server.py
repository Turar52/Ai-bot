from __future__ import annotations

import asyncio
import base64
import html
import io
import json
import re
import time
import urllib.parse
import urllib.request
import uuid
import xml.etree.ElementTree as ET
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from fastapi import FastAPI, HTTPException
from fastapi.responses import FileResponse, StreamingResponse
from pydantic import BaseModel

try:
    from PIL import Image, ImageOps
except Exception:  # noqa: BLE001
    Image = None
    ImageOps = None

try:
    import pytesseract
except Exception:  # noqa: BLE001
    pytesseract = None

BASE_DIR = Path(__file__).resolve().parent
INDEX_PATH = BASE_DIR / "index.html"

app = FastAPI(title="AI Chat Python Server")


class SolveStartRequest(BaseModel):
    text: str = ""
    image: str | None = None


@dataclass
class JobState:
    queue: asyncio.Queue[dict[str, Any]] = field(default_factory=asyncio.Queue)
    done: bool = False
    created_at: float = field(default_factory=time.time)


JOBS: dict[str, JobState] = {}
JOB_TTL_SECONDS = 15 * 60
HTTP_TIMEOUT_SECONDS = 8
HTTP_USER_AGENT = "Ai-bot/1.1 (+https://local.ai-bot)"


def cleanup_old_jobs() -> None:
    cutoff = time.time() - JOB_TTL_SECONDS
    for job_id in [j for j, st in JOBS.items() if st.created_at < cutoff]:
        JOBS.pop(job_id, None)


@app.get("/")
async def root() -> FileResponse:
    if not INDEX_PATH.exists():
        raise HTTPException(status_code=404, detail="index.html not found")
    return FileResponse(INDEX_PATH)


@app.post("/api/solve_start")
async def solve_start(payload: SolveStartRequest) -> dict[str, str]:
    cleanup_old_jobs()
    job_id = f"job_{uuid.uuid4().hex}"
    JOBS[job_id] = JobState()
    asyncio.create_task(run_job(job_id, payload.text.strip(), payload.image))
    return {"job_id": job_id}


@app.get("/api/solve_stream/{job_id}")
async def solve_stream(job_id: str) -> StreamingResponse:
    state = JOBS.get(job_id)
    if not state:
        raise HTTPException(status_code=404, detail="job not found")

    async def event_generator() -> Any:
        while True:
            event = await state.queue.get()
            yield f"data: {json.dumps(event, ensure_ascii=False)}\n\n"
            if event.get("type") in {"final", "error"}:
                break

    return StreamingResponse(event_generator(), media_type="text/event-stream")


async def run_job(job_id: str, text: str, image_data_url: str | None) -> None:
    state = JOBS[job_id]

    async def push(event: dict[str, Any]) -> None:
        await state.queue.put(event)

    try:
        ocr_text = ""

        if image_data_url:
            await push(
                {
                    "type": "step",
                    "title": "Получено изображение",
                    "subtitle": "Изображение принято и готово к OCR",
                    "code": "decode(base64) -> preprocess(image) -> OCR",
                }
            )
            await asyncio.sleep(0.15)

            await push(
                {
                    "type": "step",
                    "title": "OCR / распознавание текста",
                    "subtitle": "Пробую распознать условие задачи с изображения",
                }
            )
            ocr_text = await asyncio.to_thread(extract_text_from_image_data_url, image_data_url)
            await asyncio.sleep(0.15)

            if ocr_text:
                await push(
                    {
                        "type": "step",
                        "title": "Текст с изображения",
                        "subtitle": clamp_text(ocr_text, 180),
                    }
                )

        answer = make_answer(text, bool(image_data_url), ocr_text)

        if should_search_web(text):
            await push(
                {
                    "type": "step",
                    "title": "Поиск в интернете",
                    "subtitle": "Ищу в DuckDuckGo, Wikipedia и arXiv",
                    "code": "search_web(query) -> aggregate_sources() -> compose_answer()",
                }
            )
            await asyncio.sleep(0.15)
            web_answer = await asyncio.to_thread(build_web_answer, text)
            if web_answer:
                answer = web_answer

        for chunk in chunk_text(answer, 20):
            await push({"type": "delta", "delta": chunk})
            await asyncio.sleep(0.02)

        await push({"type": "final", "title": "Ответ", "text": answer})
    except Exception as exc:  # noqa: BLE001
        await push({"type": "error", "title": "Сбой", "text": f"Ошибка обработки: {exc}"})
    finally:
        state.done = True


def chunk_text(text: str, chunk_size: int) -> list[str]:
    return [text[i : i + chunk_size] for i in range(0, len(text), chunk_size)]


def is_simple_math(expr: str) -> bool:
    return bool(re.fullmatch(r"[\d+\-*/().\s=]+", expr))


def safe_eval(expr: str) -> float | int:
    value = eval(expr, {"__builtins__": {}}, {})  # noqa: S307
    if isinstance(value, float) and value.is_integer():
        return int(value)
    return value


def solve_math_text(raw_text: str) -> str | None:
    lines = [ln.strip() for ln in (raw_text or "").splitlines() if ln.strip()]
    expressions: list[str] = []

    for line in lines:
        cleaned = line.replace("×", "*").replace("÷", "/").replace(":", "/")
        cleaned = re.sub(r"[^\d+\-*/().=\s]", "", cleaned)
        cleaned = re.sub(r"\s+", " ", cleaned).strip()
        if not cleaned:
            continue
        if "=" in cleaned:
            left, right = cleaned.split("=", 1)
            if is_simple_math(left) and is_simple_math(right):
                expressions.append(f"{left.strip()} = {right.strip()}")
        elif is_simple_math(cleaned):
            expressions.append(cleaned)

    if not expressions:
        return None

    solved: list[str] = []
    for expr in expressions[:8]:
        try:
            if "=" in expr:
                left, right = expr.split("=", 1)
                lv = safe_eval(left.strip())
                rv = safe_eval(right.strip())
                solved.append(f"{expr} -> {'верно' if lv == rv else f'неверно ({lv} != {rv})'}")
            else:
                solved.append(f"{expr} = {safe_eval(expr)}")
        except Exception:  # noqa: BLE001
            continue

    return "\n".join(solved) if solved else None


def should_search_web(text: str) -> bool:
    query = (text or "").strip()
    if not query:
        return False
    if is_simple_math(query):
        return False
    return len(query) >= 3


def decode_image_data_url(data_url: str | None) -> bytes | None:
    if not data_url or not data_url.startswith("data:image"):
        return None
    match = re.match(r"^data:image/[a-zA-Z0-9.+-]+;base64,(.*)$", data_url, flags=re.DOTALL)
    if not match:
        return None
    try:
        return base64.b64decode(match.group(1), validate=True)
    except Exception:  # noqa: BLE001
        return None


def extract_text_from_image_data_url(data_url: str | None) -> str:
    if not data_url:
        return ""
    if Image is None or pytesseract is None:
        return ""

    payload = decode_image_data_url(data_url)
    if not payload:
        return ""

    try:
        image = Image.open(io.BytesIO(payload)).convert("L")
        if ImageOps is not None:
            image = ImageOps.autocontrast(image)
        text = pytesseract.image_to_string(image, lang="rus+eng")
    except Exception:  # noqa: BLE001
        return ""

    text = re.sub(r"\s+", " ", text or "").strip()
    return text


def fetch_json(url: str) -> dict[str, Any] | list[Any] | None:
    req = urllib.request.Request(url, headers={"User-Agent": HTTP_USER_AGENT})
    with urllib.request.urlopen(req, timeout=HTTP_TIMEOUT_SECONDS) as resp:  # noqa: S310
        if resp.status != 200:
            return None
        raw = resp.read().decode("utf-8", errors="ignore")
    try:
        return json.loads(raw)
    except json.JSONDecodeError:
        return None


def fetch_text(url: str) -> str | None:
    req = urllib.request.Request(url, headers={"User-Agent": HTTP_USER_AGENT})
    with urllib.request.urlopen(req, timeout=HTTP_TIMEOUT_SECONDS) as resp:  # noqa: S310
        if resp.status != 200:
            return None
        return resp.read().decode("utf-8", errors="ignore")


def search_duckduckgo(query: str) -> list[dict[str, str]]:
    encoded = urllib.parse.urlencode({"q": query, "format": "json", "no_html": 1, "skip_disambig": 1})
    data = fetch_json(f"https://api.duckduckgo.com/?{encoded}")
    if not isinstance(data, dict):
        return []

    results: list[dict[str, str]] = []
    if data.get("AbstractText"):
        results.append(
            {
                "source": "DuckDuckGo",
                "title": str(data.get("Heading") or "DuckDuckGo"),
                "text": str(data.get("AbstractText") or ""),
                "url": str(data.get("AbstractURL") or ""),
            }
        )

    for item in data.get("RelatedTopics") or []:
        if not isinstance(item, dict):
            continue
        topics = item.get("Topics") if isinstance(item.get("Topics"), list) else [item]
        for sub in topics:
            if isinstance(sub, dict) and sub.get("Text"):
                results.append(
                    {
                        "source": "DuckDuckGo",
                        "title": "Related",
                        "text": str(sub.get("Text") or ""),
                        "url": str(sub.get("FirstURL") or ""),
                    }
                )
            if len(results) >= 3:
                break
        if len(results) >= 3:
            break

    return results[:3]


def search_wikipedia(query: str) -> list[dict[str, str]]:
    encoded = urllib.parse.urlencode(
        {
            "action": "query",
            "format": "json",
            "prop": "extracts",
            "exintro": 1,
            "explaintext": 1,
            "generator": "search",
            "gsrsearch": query,
            "gsrlimit": 2,
        }
    )
    data = fetch_json(f"https://ru.wikipedia.org/w/api.php?{encoded}")
    if not isinstance(data, dict):
        return []

    pages = ((data.get("query") or {}).get("pages") or {}) if isinstance(data.get("query"), dict) else {}
    if not isinstance(pages, dict):
        return []

    out: list[dict[str, str]] = []
    for page in pages.values():
        if not isinstance(page, dict) or not page.get("extract"):
            continue
        title = str(page.get("title") or "Wikipedia")
        out.append(
            {
                "source": "Wikipedia",
                "title": title,
                "text": str(page.get("extract") or ""),
                "url": f"https://ru.wikipedia.org/wiki/{urllib.parse.quote(title.replace(' ', '_'))}",
            }
        )
    return out[:2]


def search_arxiv(query: str) -> list[dict[str, str]]:
    encoded = urllib.parse.urlencode({"search_query": f"all:{query}", "start": 0, "max_results": 2})
    xml_text = fetch_text(f"http://export.arxiv.org/api/query?{encoded}")
    if not xml_text:
        return []

    try:
        root = ET.fromstring(xml_text)
    except ET.ParseError:
        return []

    ns = {"atom": "http://www.w3.org/2005/Atom"}
    out: list[dict[str, str]] = []
    for entry in root.findall("atom:entry", ns):
        title = (entry.findtext("atom:title", default="", namespaces=ns) or "").strip()
        summary = (entry.findtext("atom:summary", default="", namespaces=ns) or "").strip()
        if not title or not summary:
            continue
        out.append(
            {
                "source": "arXiv",
                "title": title,
                "text": re.sub(r"\s+", " ", summary),
                "url": (entry.findtext("atom:id", default="", namespaces=ns) or "").strip(),
            }
        )
    return out[:2]


def clamp_text(value: str, limit: int = 280) -> str:
    clean = re.sub(r"\s+", " ", html.unescape(value or "")).strip()
    return clean if len(clean) <= limit else clean[: limit - 1].rstrip() + "…"


def build_web_answer(query: str) -> str | None:
    query = (query or "").strip()
    if not query:
        return None

    collected: list[dict[str, str]] = []
    for searcher in (search_duckduckgo, search_wikipedia, search_arxiv):
        try:
            collected.extend(searcher(query))
        except Exception:  # noqa: BLE001
            continue

    unique: list[dict[str, str]] = []
    seen: set[str] = set()
    for item in collected:
        key = (item.get("url") or item.get("title") or "").strip().lower()
        if not key or key in seen:
            continue
        seen.add(key)
        unique.append(item)

    if not unique:
        return None

    lines = [f"Вот что удалось найти по запросу: «{query}».", ""]
    for idx, item in enumerate(unique[:6], start=1):
        lines.append(f"{idx}. [{item.get('source') or 'Источник'}] {item.get('title') or 'Без названия'}")
        lines.append(f"   {clamp_text(item.get('text') or '')}")
        if item.get("url"):
            lines.append(f"   {item['url']}")
        lines.append("")
    lines.append("Если нужно, могу продолжить поиск по другим источникам.")
    return "\n".join(lines).strip()


def make_answer(text: str, has_image: bool, ocr_text: str = "") -> str:
    user_text = (text or "").strip()
    ocr_text = (ocr_text or "").strip()

    if has_image and not user_text and ocr_text:
        solved = solve_math_text(ocr_text)
        if solved:
            return f"Распознал с фото и решил:\n\n{solved}"
        return f"Распознанный текст:\n{ocr_text}\n\nДобавьте уточнение, и я решу задачу точнее."

    if has_image and not user_text and not ocr_text:
        return (
            "Фото получено, но OCR не смог распознать текст. "
            "Убедитесь, что изображение чёткое, или установите OCR зависимости: pillow + pytesseract + tesseract-ocr."
        )

    if not user_text and not has_image:
        return "Пожалуйста, отправьте вопрос или изображение."

    normalized = user_text.lower()
    if normalized in {"привет", "здравствуй", "салам", "сәлем"}:
        return "Привет! Напиши вопрос или отправь фото, я попробую распознать и решить задачу."

    if "кто ты" in normalized:
        return "Я сервер на FastAPI с SSE-стримингом, OCR и веб-поиском по разным источникам."

    if is_simple_math(user_text):
        try:
            if "=" in user_text:
                left, right = user_text.split("=", 1)
                lv, rv = safe_eval(left), safe_eval(right)
                return f"{user_text} -> {'верно' if lv == rv else f'неверно ({lv} != {rv})'}"
            return f"{user_text} = {safe_eval(user_text)}"
        except Exception:  # noqa: BLE001
            return "Не получилось вычислить выражение. Проверьте формат."

    if has_image and ocr_text:
        solved = solve_math_text(ocr_text)
        if solved:
            return f"По изображению найдено и решено:\n\n{solved}\n\nТакже учтён ваш вопрос: {user_text}"

    return f"Вы написали: {user_text}\n\nЭто Python-бэкенд с OCR и веб-поиском."


if __name__ == "__main__":
    import uvicorn

    uvicorn.run("server:app", host="0.0.0.0", port=8000, reload=True)
