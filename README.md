# Ai-bot

Python (FastAPI) сервер для `index.html` с SSE-стримингом, OCR и веб-поиском.

## Запуск

```bash
python -m venv .venv
source .venv/bin/activate
pip install fastapi uvicorn pillow pytesseract
# системно нужен tesseract-ocr (и языки rus/eng)
python server.py
```

Откройте: `http://127.0.0.1:8000`

## API

- `POST /api/solve_start` -> `{ job_id }`
- `GET /api/solve_stream/{job_id}` -> SSE события `step`, `delta`, `final`, `error`

## OCR на сервере

- При отправке изображения сервер пытается распознать текст через `pytesseract`.
- Если распознанные строки похожи на математические выражения, сервер решает их (`+ - * / ()`, а также проверки вида `левая=правая`).
- Если OCR-зависимости не установлены, сервер корректно вернёт подсказку, как включить OCR.

## Поиск по интернет-источникам

Сервер для нематематических запросов агрегирует результаты из нескольких источников:

- DuckDuckGo Instant Answer API
- Wikipedia (ru) API
- arXiv API

Результат собирается в единый ответ со ссылками на найденные источники.
