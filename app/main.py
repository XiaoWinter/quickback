import logging
import threading
from pathlib import Path

from fastapi import FastAPI, File, Form, HTTPException, Request, UploadFile
from fastapi.responses import FileResponse
from fastapi.staticfiles import StaticFiles

from app.playback import for_client

from app.config import ROOT, settings
from app.memos import (
    MemoError,
    add_files,
    cover_path,
    create_memo,
    delete_file,
    delete_memo,
    file_path,
    list_memos,
    update_memo,
)
from app.gemini_client import GeminiClient, ModelError, core_was_used
from app.practice import PracticeStore
from app.progress import ProgressStore
from app.providers import CHOICES, providers
from app.qwen_client import QwenClient
from app.prompts import build_ielts_part_prompt, build_ielts_speaking_prompt
from app.listen_retells import ListenRetellStore
from app.speech_packs import pack_speech
from app.tasks import TaskError, TaskStore
from app.questions import (
    IELTS_PART_CATEGORY,
    QuestionError,
    backfill_timestamps,
    create_question,
    create_questions,
    delete_question,
    get_question,
    load_questions,
    next_question,
    parse_ielts_part,
    parse_ielts_speaking,
    update_question,
)
from app.segments import split_transcript
from app.storage import NotFound, SessionStore, StorageError, normalize_mime

logging.basicConfig(level=logging.INFO, format="%(levelname)s %(message)s")
log = logging.getLogger("quickback")

MAX_AUDIO_BYTES = 12 * 1024 * 1024
MIN_AUDIO_BYTES = 400
_speech_locks: dict[tuple[str, int], object] = {}
_speech_lock_guard = threading.Lock()


def _playable(path: Path, mime: str, request: Request) -> FileResponse:
    served, media_type = for_client(
        path,
        mime,
        request.headers.get("user-agent", ""),
        request.query_params.get("compat", ""),
    )
    return FileResponse(served, media_type=media_type, headers={"Cache-Control": "no-cache"})


def _turn_speech_lock(session_id: str, index: int, level: str = ""):
    import asyncio

    key = (session_id, index, level)
    with _speech_lock_guard:
        lock = _speech_locks.get(key)
        if lock is None:
            lock = asyncio.Lock()
            _speech_locks[key] = lock
        return lock

app = FastAPI(title="Quickback")
store = SessionStore(settings.data_dir)
practice = PracticeStore()
progress = ProgressStore(settings.data_dir.parent / "progress")
tasks = TaskStore(settings.data_dir.parent / "tasks.json")
listen_retells = ListenRetellStore(settings.data_dir.parent / "listen")
app.mount("/static", StaticFiles(directory=ROOT / "static"), name="static")


@app.on_event("startup")
def prepare_questions() -> None:
    try:
        backfill_timestamps()
    except QuestionError as exc:
        log.warning("%s", exc)


def _has_key(name: str) -> bool:
    if name == "qwen":
        return bool(settings.qwen_api_key)
    return bool(settings.gemini_api_key)


def _provider_view() -> dict:
    current = providers.read()
    return {
        "provider": current,
        "has_key": _has_key(current),
        "providers": [
            {"id": "gemini", "label": "Gemini", "has_key": bool(settings.gemini_api_key)},
            {"id": "qwen", "label": "千问", "has_key": bool(settings.qwen_api_key)},
        ],
    }


def _client(name: str | None = None) -> GeminiClient | QwenClient:
    chosen = str(name or "").strip().lower() or providers.read()
    if chosen not in CHOICES:
        raise ModelError("不支持这个模型。")
    if chosen == "qwen":
        if not settings.qwen_api_key:
            raise ModelError("还没有填写千问 Key。写进 .env 的 DASHSCOPE_API_KEY，保存后重启。")
        return QwenClient(
            api_key=settings.qwen_api_key,
            feedback_model=settings.qwen_feedback_model,
            asr_model=settings.qwen_asr_model,
            tts_model=settings.qwen_tts_model,
            tts_voice=settings.qwen_tts_voice,
            base_url=settings.qwen_base_url,
        )
    if not settings.gemini_api_key:
        raise ModelError("还没有填写 Gemini Key。写进 .env 后重启，再点重试。")
    return GeminiClient(
        api_key=settings.gemini_api_key,
        transcribe_model=settings.transcribe_model,
        feedback_model=settings.feedback_model,
        speech_model=settings.speech_model,
        speech_voice=settings.speech_voice,
    )


def _speech_options(payload: dict | None) -> tuple[bool, str]:
    data = payload if isinstance(payload, dict) else {}
    force = bool(data.get("force"))
    name = str(data.get("provider") or "").strip().lower()
    if name and name not in CHOICES:
        raise HTTPException(status_code=400, detail="不支持这个模型。")
    return force, name or providers.read()


def _blank(value: str | None) -> str | None:
    if value is None:
        return None
    value = value.strip()
    return value or None


_PAGES = {"practice", "history", "questions", "progress", "progresses", "tasks", "memos"}


def _page():
    return FileResponse(ROOT / "static" / "index.html", headers={"Cache-Control": "no-cache"})


@app.get("/")
def index():
    return _page()


@app.get("/progress/stats")
def progress_stats_page():
    return _page()


@app.get("/progress/run")
def progress_run_page():
    return _page()


@app.get("/tasks/listen")
def tasks_listen_shell():
    return _page()


@app.get("/file-view")
def file_view_page():
    return FileResponse(
        ROOT / "static" / "file-view.html",
        headers={"Cache-Control": "no-cache"},
    )


@app.get("/{page}")
def app_page(page: str):
    if page not in _PAGES:
        raise HTTPException(status_code=404)
    return _page()


@app.get("/api/cert")
def download_ca_cert():
    path = ROOT / "certs" / "quickback-ca.cer"
    if not path.is_file():
        raise HTTPException(status_code=404, detail="还没有证书。在电脑上运行 issue-cert.ps1。")
    return FileResponse(
        path,
        media_type="application/x-x509-ca-cert",
        filename="quickback-ca.cer",
        headers={"Cache-Control": "no-cache"},
    )


@app.get("/api/health")
def health():
    current = _provider_view()
    return {
        "ok": True,
        "provider": current["provider"],
        "has_key": current["has_key"],
        "providers": current["providers"],
    }


@app.get("/api/provider")
def provider_get():
    return _provider_view()


@app.put("/api/provider")
def provider_put(payload: dict):
    name = str(payload.get("provider") or "").strip().lower()
    if name not in CHOICES:
        raise HTTPException(status_code=400, detail="只能选 Gemini 或千问。")
    providers.write(name)
    return _provider_view()


_MEMO_PART = 16 * 1024 * 1024 * 1024


async def _memo_form(request: Request):
    return await request.form(max_part_size=_MEMO_PART)


async def _memo_uploads(form) -> list[tuple[str, str, bytes]]:
    uploads = []
    for key, value in form.multi_items():
        if key != "files" or not hasattr(value, "read"):
            continue
        data = await value.read()
        name = getattr(value, "filename", None) or "file"
        mime = getattr(value, "content_type", None) or "application/octet-stream"
        uploads.append((name, mime, data))
    return uploads


@app.get("/api/memos")
def memos_list():
    try:
        return list_memos()
    except MemoError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@app.post("/api/memos")
async def memos_create(request: Request):
    content_type = (request.headers.get("content-type") or "").lower()
    try:
        if "multipart/form-data" in content_type:
            form = await _memo_form(request)
            return create_memo(
                form.get("text"),
                title=form.get("title"),
                uploads=await _memo_uploads(form),
            )
        payload = await request.json()
        if not isinstance(payload, dict):
            raise MemoError("请求不对。")
        return create_memo(payload.get("text"), title=payload.get("title"))
    except MemoError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@app.put("/api/memos/{memo_id}")
def memos_update(memo_id: str, payload: dict):
    try:
        return update_memo(memo_id, payload.get("text"), title=payload.get("title"))
    except MemoError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@app.post("/api/memos/{memo_id}/files")
async def memos_add_files(memo_id: str, request: Request):
    try:
        form = await _memo_form(request)
        return add_files(memo_id, await _memo_uploads(form))
    except MemoError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@app.get("/api/memos/{memo_id}/files/{file_id}")
def memos_download(memo_id: str, file_id: str):
    try:
        path, entry = file_path(memo_id, file_id)
    except MemoError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    mime = entry["mime"]
    headers = {
        # 允许浏览器短时缓存，避免大文件每次从零拉；仍可用 ETag / Range
        "Cache-Control": "private, max-age=86400",
        "Accept-Ranges": "bytes",
    }
    # 音视频靠 Range 边播边拉；带 filename 时部分手机浏览器会整文件下载
    if mime.startswith("video/") or mime.startswith("audio/"):
        return FileResponse(path, media_type=mime, headers=headers)
    return FileResponse(
        path,
        media_type=mime,
        filename=entry["name"],
        content_disposition_type="inline",
        headers=headers,
    )


@app.get("/api/memos/{memo_id}/files/{file_id}/cover")
def memos_cover(memo_id: str, file_id: str):
    try:
        path, mime = cover_path(memo_id, file_id)
    except MemoError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    return FileResponse(path, media_type=mime, headers={"Cache-Control": "no-cache"})


@app.delete("/api/memos/{memo_id}/files/{file_id}")
def memos_remove_file(memo_id: str, file_id: str):
    try:
        return delete_file(memo_id, file_id)
    except MemoError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@app.delete("/api/memos/{memo_id}")
def memos_remove(memo_id: str):
    try:
        delete_memo(memo_id)
    except MemoError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    return {"ok": True}


@app.get("/api/questions")
def questions_list():
    try:
        questions = backfill_timestamps()
    except QuestionError as exc:
        raise HTTPException(status_code=500, detail=str(exc)) from exc
    states = store.latest_states()
    charts = progress.charts()
    for item in questions:
        state = states.get(item["id"]) or {}
        item["closed"] = bool(state.get("closed"))
        item["session_id"] = state.get("session_id") or ""
        item["progress"] = charts.get(item["id"]) or []
    return questions


@app.post("/api/questions")
def questions_create(payload: dict):
    try:
        return create_question(
            payload.get("en"),
            payload.get("zh"),
            category=payload.get("category") or "",
        )
    except QuestionError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


def _purge_question(question_id: str) -> None:
    delete_question(question_id)
    store.delete_for_question(question_id)
    practice.forget_question(question_id)
    progress.delete_question(question_id)


@app.post("/api/questions/ielts-speaking")
def questions_ielts_speaking(payload: dict | None = None):
    body = payload or {}
    part = str(body.get("part") or "").strip()
    replace_ids = []
    for item in body.get("replace_ids") or []:
        qid = str(item or "").strip()
        if qid and qid not in replace_ids:
            replace_ids.append(qid)
    replace_id = str(body.get("replace_id") or "").strip()
    if replace_id and replace_id not in replace_ids:
        replace_ids.append(replace_id)
    try:
        existing = [item["en"] for item in load_questions()]
        if part:
            if part not in IELTS_PART_CATEGORY:
                raise QuestionError("只能刷新口语1、口语2或口语3。")
            raw = _client().json_object(build_ielts_part_prompt(part, existing), temperature=0.8)
            made = create_questions([parse_ielts_part(raw, part)])
        else:
            raw = _client().json_object(build_ielts_speaking_prompt(existing), temperature=0.8)
            made = create_questions(parse_ielts_speaking(raw))
        kept = {item["id"] for item in made}
        for qid in replace_ids:
            if qid in kept:
                continue
            try:
                _purge_question(qid)
            except QuestionError:
                continue
    except QuestionError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    except ModelError as exc:
        raise HTTPException(status_code=502, detail=str(exc)) from exc
    return made


@app.put("/api/questions/{question_id}")
def questions_update(question_id: str, payload: dict):
    try:
        category = payload["category"] if "category" in payload else None
        return update_question(
            question_id,
            payload.get("en"),
            payload.get("zh"),
            category=category,
        )
    except QuestionError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@app.delete("/api/questions/{question_id}")
def questions_remove(question_id: str):
    try:
        _purge_question(question_id)
    except QuestionError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    return {"ok": True}


def _practice_prompts(question: dict) -> list[dict]:
    topic = {"en": str(question.get("en") or "").strip(), "zh": str(question.get("zh") or "").strip()}
    session = store.latest_for_question(str(question.get("id") or ""))
    found = []
    if session:
        for turn in session.get("turns") or []:
            if not isinstance(turn, dict):
                continue
            prompt = turn.get("prompt") if isinstance(turn.get("prompt"), dict) else {}
            en = str(prompt.get("en") or "").strip()
            if en:
                found.append({"en": en, "zh": str(prompt.get("zh") or "").strip()})
    return found or ([topic] if topic["en"] else [])


def _progress_page(question_id: str) -> dict:
    try:
        question = get_question(question_id)
    except QuestionError as exc:
        raise HTTPException(status_code=404, detail="没有这道题。") from exc
    progress.align_prompts(question_id, _practice_prompts(question))
    return _attach_corrected_speech(progress.page(question), question_id)


def _attach_corrected_speech(page: dict, question_id: str) -> dict:
    runs = []
    open_run = page.get("open")
    if isinstance(open_run, dict):
        runs.append(open_run)
    runs.extend(item for item in (page.get("runs") or []) if isinstance(item, dict))
    for run in runs:
        for answer in run.get("answers") or []:
            if not isinstance(answer, dict):
                continue
            number = int(answer.get("number") or 0)
            run_id = str(run.get("id") or "")
            native = str(answer.get("native") or "").strip()
            native_zh = str(answer.get("native_zh") or "").strip()
            if native or native_zh:
                has_native = bool(answer.get("has_native"))
                answer["native_speech"] = {
                    "natural": native,
                    "natural_zh": native_zh,
                    "has_speech": has_native,
                    "run_id": run_id,
                    "number": number,
                    "speech_provider": str(answer.get("native_provider") or ""),
                    "audio_url": f"/api/progress/{run_id}/native/{number}" if has_native and run_id else "",
                }
            own = str(answer.get("natural") or "").strip()
            if own:
                has_speech = bool(answer.get("has_corrected"))
                answer["corrected_speech"] = {
                    "natural": own,
                    "natural_zh": str(answer.get("natural_zh") or ""),
                    "has_speech": has_speech,
                    "run_id": run_id,
                    "number": number,
                    "speech_provider": str(answer.get("corrected_provider") or ""),
                    "audio_url": f"/api/progress/{run_id}/speech/{number}" if has_speech and run_id else "",
                }
                continue
            prompt = answer.get("prompt") if isinstance(answer.get("prompt"), dict) else {}
            ref = store.corrected_speech(question_id, str(prompt.get("en") or ""), load=False)
            if not ref:
                continue
            has_speech = bool(ref.get("has_speech"))
            answer["corrected_speech"] = {
                "session_id": ref["session_id"],
                "index": ref["index"],
                "has_speech": has_speech,
                "natural": str(ref.get("natural") or ""),
                "speech_provider": str(ref.get("speech_provider") or ""),
                "audio_url": f"/api/sessions/{ref['session_id']}/speech/{ref['index']}" if has_speech else "",
            }
    return page


def _closed_questions() -> list[dict]:
    states = store.latest_states()
    found = []
    for item in load_questions():
        state = states.get(item["id"]) or {}
        if not state.get("closed"):
            continue
        found.append(item)
    return found


_LISTEN_LABELS = {
    "main": "修正版",
    "simple": "简单版",
    "native": "地道版",
    "professional": "专业版",
}
_LISTEN_PASSAGE_LIMIT = 8


def _practice_listen_passages(question_id: str) -> list[dict]:
    found: list[dict] = []
    for line in store.echoes_for_question(question_id):
        session_id = str(line.get("session_id") or "")
        index = line.get("index")
        if not session_id or not isinstance(index, int):
            continue
        sources = line.get("sources") if isinstance(line.get("sources"), dict) else {}
        for key in ("main", "native", "simple", "professional"):
            item = sources.get(key) if isinstance(sources.get(key), dict) else None
            if not item:
                continue
            en = str(item.get("en") or "").strip()
            if not en:
                continue
            if key == "main":
                create_url = f"/api/sessions/{session_id}/turns/{index}/speech"
                audio_url = f"/api/sessions/{session_id}/speech/{index}"
            else:
                create_url = f"/api/sessions/{session_id}/turns/{index}/speech/{key}"
                audio_url = f"/api/sessions/{session_id}/speech/{index}/{key}"
            found.append(
                {
                    "id": f"practice:{session_id}:{index}:{key}",
                    "label": _LISTEN_LABELS.get(key, key),
                    "en": en,
                    "zh": str(line.get("natural_zh") or "").strip() if key == "main" else "",
                    "prompt_en": str(line.get("prompt_en") or "").strip(),
                    "prompt_zh": str(line.get("prompt_zh") or "").strip(),
                    "audio": {
                        "kind": f"session_{key}",
                        "session_id": session_id,
                        "index": index,
                        "level": "" if key == "main" else key,
                        "has_speech": bool(item.get("has_speech")),
                        "create_url": create_url,
                        "audio_url": audio_url,
                    },
                }
            )
            if len(found) >= _LISTEN_PASSAGE_LIMIT:
                return found
    return found


def _listen_passages(question_id: str) -> list[dict]:
    passages = progress.listen_passages(question_id)
    seen = {str(item.get("en") or "").strip().lower() for item in passages}
    for item in _practice_listen_passages(question_id):
        en = str(item.get("en") or "").strip()
        key = en.lower()
        if not en or key in seen:
            continue
        seen.add(key)
        passages.append(item)
        if len(passages) >= _LISTEN_PASSAGE_LIMIT:
            break
    out = []
    for item in passages[:_LISTEN_PASSAGE_LIMIT]:
        en = str(item.get("en") or "").strip()
        packs = pack_speech(en)
        if not packs:
            continue
        out.append({**item, "packs": packs, "word_count": len(en.split())})
    return out


def _listen_ready_questions() -> list[dict]:
    found = []
    for item in _closed_questions():
        qid = item["id"]
        if progress.has_listen_material(qid) or store.echoes_for_question(qid):
            found.append(item)
    return found


def _listen_page(question_id: str) -> dict:
    question = get_question(question_id)
    passages = _listen_passages(question_id)
    if not passages:
        raise HTTPException(status_code=404, detail="这道题还没有可听的修正版或地道版。")
    saved = listen_retells.list_for(question_id)
    cuts = listen_retells.cuts_for(question_id)
    for pi, passage in enumerate(passages):
        packs = []
        for qi, text in enumerate(passage.get("packs") or []):
            en = text if isinstance(text, str) else str((text or {}).get("en") or "")
            tip = saved.get(f"{pi}:{qi}") or {}
            cut = cuts.get(f"{pi}:{qi}") or {}
            packs.append(
                {
                    "en": en,
                    "has_retell": bool(tip.get("has_retell")),
                    "duration_ms": tip.get("duration_ms"),
                    "start_ms": cut.get("start_ms"),
                    "end_ms": cut.get("end_ms"),
                    "retell_url": (
                        f"/api/tasks/listen/{question_id}/retell/{pi}/{qi}"
                        if tip.get("has_retell")
                        else ""
                    ),
                }
            )
        passage["packs"] = packs
    return {
        "question": {
            "id": question_id,
            "en": question.get("en") or "",
            "zh": question.get("zh") or "",
            "category": question.get("category") or "",
        },
        "passages": passages,
        "pack_hint": "盲跟：默认不显示英文和中文意思；听完点「跟读」录音，用已有整段 TTS 按比例切片，可手动调起始时间，不另生成。",
    }


@app.get("/api/tasks/today")
def tasks_today():
    return tasks.today(_closed_questions(), listen_questions=_listen_ready_questions())


@app.get("/api/tasks/listen/{question_id}")
def tasks_listen_page(question_id: str):
    try:
        get_question(question_id)
    except QuestionError as exc:
        raise HTTPException(status_code=404, detail="没有这道题。") from exc
    states = store.latest_states()
    if not (states.get(question_id) or {}).get("closed"):
        raise HTTPException(status_code=400, detail="只有归档题目才有听力任务。")
    return _listen_page(question_id)


@app.post("/api/tasks/listen/{question_id}/complete")
def tasks_listen_complete(question_id: str):
    try:
        get_question(question_id)
    except QuestionError as exc:
        raise HTTPException(status_code=404, detail="没有这道题。") from exc
    states = store.latest_states()
    if not (states.get(question_id) or {}).get("closed"):
        raise HTTPException(status_code=400, detail="只有归档题目才能记入听力任务。")
    try:
        return tasks.complete_listen(question_id)
    except TaskError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@app.post("/api/tasks/listen/{question_id}/retell/{passage_index}/{pack_index}")
async def tasks_listen_save_retell(
    question_id: str,
    passage_index: int,
    pack_index: int,
    audio: UploadFile = File(...),
    mime_type: str | None = Form(None),
    duration_ms: int | None = Form(None),
):
    try:
        get_question(question_id)
    except QuestionError as exc:
        raise HTTPException(status_code=404, detail="没有这道题。") from exc
    data = await audio.read()
    mime = _read_retell_upload(data, normalize_mime(mime_type or audio.content_type))
    try:
        saved = listen_retells.save(question_id, passage_index, pack_index, data, mime, duration_ms)
    except (NotFound, StorageError) as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    return saved


@app.get("/api/tasks/listen/{question_id}/retell/{passage_index}/{pack_index}")
def tasks_listen_get_retell(question_id: str, passage_index: int, pack_index: int, request: Request):
    try:
        path, mime = listen_retells.path(question_id, passage_index, pack_index)
    except NotFound as exc:
        raise HTTPException(status_code=404, detail="还没有这段跟读。") from exc
    except StorageError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    return _playable(path, mime, request)


@app.delete("/api/tasks/listen/{question_id}/retell/{passage_index}/{pack_index}")
def tasks_listen_delete_retell(question_id: str, passage_index: int, pack_index: int):
    try:
        return listen_retells.drop(question_id, passage_index, pack_index)
    except NotFound as exc:
        raise HTTPException(status_code=404, detail="还没有这段跟读。") from exc
    except StorageError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@app.put("/api/tasks/listen/{question_id}/cut/{passage_index}/{pack_index}")
async def tasks_listen_set_cut(
    question_id: str,
    passage_index: int,
    pack_index: int,
    request: Request,
):
    try:
        get_question(question_id)
    except QuestionError as exc:
        raise HTTPException(status_code=404, detail="没有这道题。") from exc
    try:
        payload = await request.json()
    except Exception as exc:
        raise HTTPException(status_code=400, detail="请求格式不对。") from exc
    if not isinstance(payload, dict):
        raise HTTPException(status_code=400, detail="请求格式不对。")
    clear = bool(payload.get("clear") or payload.get("reset"))
    has_start = "start_ms" in payload
    has_end = "end_ms" in payload
    if not clear and not has_start and not has_end:
        raise HTTPException(status_code=400, detail="缺少 start_ms 或 end_ms。")
    try:
        return listen_retells.set_cut(
            question_id,
            passage_index,
            pack_index,
            start_ms=payload.get("start_ms"),
            end_ms=payload.get("end_ms"),
            clear=clear,
            has_start=has_start,
            has_end=has_end,
        )
    except StorageError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@app.post("/api/tasks/{question_id}/complete")
def tasks_complete(question_id: str, payload: dict | None = None):
    body = payload or {}
    try:
        get_question(question_id)
    except QuestionError as exc:
        raise HTTPException(status_code=404, detail="没有这道题。") from exc
    states = store.latest_states()
    if not (states.get(question_id) or {}).get("closed"):
        raise HTTPException(status_code=400, detail="只有归档题目才能记入任务。")
    average = body.get("average")
    grade = body.get("grade")
    try:
        tasks.ensure_card(question_id)
        return tasks.complete(question_id, average=average, grade=grade)
    except TaskError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@app.get("/api/questions/{question_id}/progress")
def progress_page(question_id: str):
    return _progress_page(question_id)


@app.post("/api/questions/{question_id}/progress")
def progress_start(question_id: str):
    try:
        question = get_question(question_id)
        progress.open_run(question)
    except QuestionError as exc:
        raise HTTPException(status_code=404, detail="没有这道题。") from exc
    except StorageError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    return _progress_page(question_id)


def _progress_question_page(question_id: str) -> dict:
    return _progress_page(question_id)


@app.post("/api/progress/{run_id}/drafts")
def progress_draft_add(run_id: str, payload: dict):
    try:
        question_id = progress.add_draft(run_id, (payload or {}).get("text"))
    except NotFound as exc:
        raise HTTPException(status_code=404, detail="找不到这次进展。") from exc
    except StorageError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    return _progress_question_page(question_id)


@app.delete("/api/progress/{run_id}/drafts/{index}")
def progress_draft_remove(run_id: str, index: int):
    try:
        question_id = progress.remove_draft(run_id, index)
    except NotFound as exc:
        raise HTTPException(status_code=404, detail="找不到这次进展。") from exc
    except StorageError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    return _progress_question_page(question_id)


@app.post("/api/progress/{run_id}/answers")
async def progress_answer(
    run_id: str,
    audio: UploadFile = File(...),
    mime_type: str | None = Form(None),
    duration_ms: int | None = Form(None),
):
    import asyncio

    data = await audio.read()
    if len(data) < MIN_AUDIO_BYTES:
        raise HTTPException(status_code=400, detail="录音太短了，再说长一点。")
    if len(data) > MAX_AUDIO_BYTES:
        raise HTTPException(status_code=400, detail="这段录音太长了，控制在 3 分钟内。")
    mime = normalize_mime(mime_type or audio.content_type)
    try:
        question_id = progress.save_pending(run_id, data, mime, duration_ms)
    except NotFound as exc:
        raise HTTPException(status_code=404, detail="找不到这次进展。") from exc
    except StorageError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    return await _score_progress(run_id, question_id)


@app.post("/api/progress/{run_id}/answers/{number}/retake")
async def progress_retake(
    run_id: str,
    number: int,
    audio: UploadFile = File(...),
    mime_type: str | None = Form(None),
    duration_ms: int | None = Form(None),
):
    data = await audio.read()
    if len(data) < MIN_AUDIO_BYTES:
        raise HTTPException(status_code=400, detail="录音太短了，再说长一点。")
    if len(data) > MAX_AUDIO_BYTES:
        raise HTTPException(status_code=400, detail="这段录音太长了，控制在 3 分钟内。")
    mime = normalize_mime(mime_type or audio.content_type)
    try:
        question_id = progress.save_pending(run_id, data, mime, duration_ms, number)
    except NotFound as exc:
        raise HTTPException(status_code=404, detail="找不到这次进展。") from exc
    except StorageError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    return await _score_progress(run_id, question_id)


@app.post("/api/progress/{run_id}/retry")
async def progress_retry(run_id: str):
    try:
        question_id = progress.scoring_context(run_id)["question_id"]
    except NotFound as exc:
        raise HTTPException(status_code=404, detail="找不到这次进展。") from exc
    except StorageError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    return await _score_progress(run_id, question_id)


@app.post("/api/progress/{run_id}/answers/{number}/rescore")
async def progress_rescore_answer(run_id: str, number: int):
    return await _rescore_progress(run_id, number)


@app.post("/api/progress/{run_id}/rescore")
async def progress_rescore_run(run_id: str):
    try:
        numbers = progress.answer_numbers(run_id)
    except NotFound as exc:
        raise HTTPException(status_code=404, detail="找不到这次进展。") from exc
    if not numbers:
        raise HTTPException(status_code=400, detail="这次还没有可重评的题。")
    page = None
    for number in numbers:
        page = await _rescore_progress(run_id, number)
    return page


@app.post("/api/progress/{run_id}/redo")
def progress_redo(run_id: str):
    try:
        question_id = progress.clear_pending(run_id)
    except NotFound as exc:
        raise HTTPException(status_code=404, detail="找不到这次进展。") from exc
    except StorageError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    return _progress_question_page(question_id)


@app.post("/api/progress/{run_id}/finish")
def progress_finish(run_id: str):
    try:
        question_id = progress.finish(run_id)
    except NotFound as exc:
        raise HTTPException(status_code=404, detail="找不到这次进展。") from exc
    except StorageError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    _complete_today_task(question_id)
    return _progress_question_page(question_id)


def _complete_today_task(question_id: str) -> None:
    """If this question is in today's task plan, mark it done using the latest run average."""
    try:
        question = get_question(question_id)
    except QuestionError:
        return
    states = store.latest_states()
    if not (states.get(question_id) or {}).get("closed"):
        return
    try:
        page = progress.page(question)
        runs = page.get("runs") or []
        latest = runs[-1] if runs else None
        stats = (latest or {}).get("stats") if isinstance(latest, dict) else None
        average = (stats or {}).get("average") if isinstance(stats, dict) else None
        tasks.ensure_card(question_id)
        tasks.complete_if_today(question_id, average=average)
    except (TaskError, StorageError, NotFound) as exc:
        log.info("task complete after progress finish skipped: %s", exc)
    except Exception:
        log.exception("task complete after progress finish failed")


@app.delete("/api/progress/{run_id}")
def progress_discard(run_id: str):
    try:
        question_id = progress.discard(run_id)
    except NotFound as exc:
        raise HTTPException(status_code=404, detail="找不到这次进展。") from exc
    except StorageError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    return _progress_question_page(question_id)


@app.get("/api/progress/{run_id}/speech/{number}")
def progress_corrected(run_id: str, number: int):
    try:
        path = progress.corrected_path(run_id, number)
    except NotFound as exc:
        raise HTTPException(status_code=404, detail="找不到这段修正版。") from exc
    return FileResponse(path, media_type="audio/wav", headers={"Cache-Control": "no-cache"})


@app.post("/api/progress/{run_id}/speech/{number}")
async def progress_create_speech(run_id: str, number: int, payload: dict | None = None):
    import asyncio

    force, provider = _speech_options(payload)
    async with _turn_speech_lock(run_id, number, "progress"):
        try:
            question_id = progress.question_id_for(run_id)
            natural = progress.corrected_text(run_id, number)
        except NotFound as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        except StorageError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        if not force:
            try:
                progress.corrected_path(run_id, number)
                return _progress_question_page(question_id)
            except NotFound:
                pass
        if not natural:
            raise HTTPException(status_code=400, detail="这题还没有修正版文字。")
        try:
            spoken = await asyncio.to_thread(_client(provider).speak, natural)
            progress.save_corrected(run_id, number, spoken, provider=provider)
        except ModelError as exc:
            log.info("progress speech %s/%s failed: %s", run_id, number, exc)
            raise HTTPException(status_code=502, detail=str(exc)) from exc
        except (NotFound, StorageError) as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        log.info("progress speech %s/%s saved %s bytes via %s", run_id, number, len(spoken), provider)
        return _progress_question_page(question_id)


@app.get("/api/progress/{run_id}/native/{number}")
def progress_native(run_id: str, number: int):
    try:
        path = progress.native_path(run_id, number)
    except NotFound as exc:
        raise HTTPException(status_code=404, detail="找不到这段地道版。") from exc
    return FileResponse(path, media_type="audio/wav", headers={"Cache-Control": "no-cache"})


@app.post("/api/progress/{run_id}/native/{number}")
async def progress_create_native(run_id: str, number: int, payload: dict | None = None):
    import asyncio

    force, provider = _speech_options(payload)
    async with _turn_speech_lock(run_id, number, "native"):
        try:
            question_id = progress.question_id_for(run_id)
            text = progress.native_text(run_id, number)
        except NotFound as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        except StorageError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        if not force:
            try:
                progress.native_path(run_id, number)
                return _progress_question_page(question_id)
            except NotFound:
                pass
        if not text:
            raise HTTPException(status_code=400, detail="这题还没有地道版文字。")
        try:
            spoken = await asyncio.to_thread(_client(provider).speak, text)
            progress.save_native(run_id, number, spoken, provider=provider)
        except ModelError as exc:
            log.info("progress native %s/%s failed: %s", run_id, number, exc)
            raise HTTPException(status_code=502, detail=str(exc)) from exc
        except (NotFound, StorageError) as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        log.info("progress native %s/%s saved %s bytes via %s", run_id, number, len(spoken), provider)
        return _progress_question_page(question_id)


@app.get("/api/progress/{run_id}/audio/{number}")
def progress_audio(run_id: str, number: int, request: Request):
    try:
        path, mime = progress.audio_path(run_id, number)
    except NotFound as exc:
        raise HTTPException(status_code=404, detail="找不到这段录音。") from exc
    return _playable(path, mime, request)


async def _score_progress(run_id: str, question_id: str) -> dict:
    import asyncio

    try:
        client = _client()
        ctx = progress.scoring_context(run_id)
    except ModelError as exc:
        try:
            progress.fail_pending(run_id, str(exc))
        except (NotFound, StorageError):
            pass
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    except NotFound as exc:
        raise HTTPException(status_code=404, detail="找不到这次进展。") from exc
    except StorageError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc

    transcript = ctx["transcript"]
    try:
        if not transcript:
            transcript = await asyncio.to_thread(client.transcribe, ctx["audio"], ctx["mime"])
        if not str(transcript or "").strip():
            progress.fail_pending(run_id, "没听清，再说一次。")
            return _progress_question_page(question_id)
        parsed = await asyncio.to_thread(
            _call_progress_score,
            client,
            ctx,
            transcript,
        )
        progress.commit_answer(run_id, transcript, parsed)
    except ModelError as exc:
        log.info("progress %s failed: %s", run_id, exc)
        try:
            progress.fail_pending(run_id, str(exc), transcript or "")
        except (NotFound, StorageError):
            raise HTTPException(status_code=502, detail=str(exc)) from exc
        return _progress_question_page(question_id)
    except (NotFound, StorageError) as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    except Exception as exc:
        log.exception("progress %s failed", run_id)
        try:
            progress.fail_pending(run_id, "评分中断了，可以点重试。", transcript or "")
        except (NotFound, StorageError):
            raise HTTPException(status_code=502, detail="评分中断了，可以点重试。") from exc
        return _progress_question_page(question_id)
    return _progress_question_page(question_id)


def _call_progress_score(client, ctx: dict, transcript: str) -> dict:
    ref = store.corrected_speech(ctx["question_id"], ctx["prompt_en"])
    reference = ref["audio"] if ref and ref.get("has_speech") else None
    return client.progress_score(
        topic_en=ctx["topic_en"],
        topic_zh=ctx["topic_zh"],
        prompt_en=ctx["prompt_en"],
        prompt_zh=ctx["prompt_zh"],
        transcript=transcript,
        duration_ms=ctx["duration_ms"],
        earlier=ctx["earlier"],
        audio=ctx["audio"],
        audio_mime=ctx["mime"] or "application/octet-stream",
        reference=reference,
        reference_mime=(ref or {}).get("mime") or "audio/wav",
    )


async def _rescore_progress(run_id: str, number: int) -> dict:
    import asyncio

    try:
        client = _client()
        ctx = progress.rescore_context(run_id, number)
    except ModelError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    except NotFound as exc:
        raise HTTPException(status_code=404, detail="找不到这次进展。") from exc
    except StorageError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc

    transcript = ctx["transcript"]
    try:
        parsed = await asyncio.to_thread(_call_progress_score, client, ctx, transcript)
        question_id = progress.apply_rescore(run_id, number, transcript, parsed)
    except ModelError as exc:
        log.info("progress rescore %s/%s failed: %s", run_id, number, exc)
        raise HTTPException(status_code=502, detail=str(exc)) from exc
    except (NotFound, StorageError) as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    except Exception as exc:
        log.exception("progress rescore %s/%s failed", run_id, number)
        raise HTTPException(status_code=502, detail="重评中断了，可以再试一次。") from exc
    return _progress_question_page(question_id)


def _practice_view() -> dict:
    current = practice.read()
    if current["session_id"]:
        try:
            return {"question": None, "session": store.get(current["session_id"])}
        except NotFound:
            practice.write(question_id=current["question_id"], session_id="")
            current["session_id"] = ""
    if current["question_id"]:
        try:
            return {"question": get_question(current["question_id"]), "session": None}
        except QuestionError:
            practice.write()
    latest = store.list_summaries()
    if latest:
        session_id = latest[0]["id"]
        session = store.get(session_id)
        practice.write(question_id=session["question"]["id"], session_id=session_id)
        return {"question": None, "session": session}
    try:
        question = next_question()
    except QuestionError as exc:
        raise HTTPException(status_code=500, detail=str(exc)) from exc
    practice.write(question_id=question["id"])
    return {"question": question, "session": None}


@app.get("/api/practice")
def practice_get():
    return _practice_view()


@app.put("/api/practice")
def practice_put(payload: dict):
    session_id = _blank(str(payload.get("session_id") or ""))
    question_id = _blank(str(payload.get("question_id") or ""))
    if session_id:
        try:
            session = store.get(session_id)
        except NotFound as exc:
            raise HTTPException(status_code=404, detail="找不到这条记录。") from exc
        practice.write(question_id=session["question"]["id"], session_id=session_id)
        return {"question": None, "session": session}
    if question_id:
        try:
            question = get_question(question_id)
        except QuestionError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        existing = store.latest_for_question(question["id"])
        if existing:
            practice.write(question_id=question["id"], session_id=existing["id"])
            return {"question": None, "session": existing}
        practice.write(question_id=question["id"], session_id="")
        return {"question": question, "session": None}
    raise HTTPException(status_code=400, detail="要指定题目或记录。")


@app.get("/api/questions/next")
def question_next(exclude: str | None = None):
    try:
        return next_question(_blank(exclude))
    except QuestionError as exc:
        raise HTTPException(status_code=500, detail=str(exc)) from exc


@app.get("/api/sessions")
def list_sessions():
    return store.list_summaries()


@app.get("/api/sessions/{session_id}")
def get_session(session_id: str):
    try:
        return store.get(session_id)
    except NotFound as exc:
        raise HTTPException(status_code=404, detail="找不到这条记录。") from exc


@app.put("/api/sessions/{session_id}/question")
def session_question(session_id: str, payload: dict):
    try:
        session = store.update_question_text(session_id, payload.get("en"), payload.get("zh"))
    except NotFound as exc:
        raise HTTPException(status_code=404, detail="找不到这条记录。") from exc
    except StorageError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    question = session["question"]
    try:
        update_question(question["id"], question["en"], question["zh"])
    except QuestionError:
        pass
    return session


@app.put("/api/sessions/{session_id}/follow-up")
def session_follow_up(session_id: str, payload: dict):
    try:
        return store.update_follow_up(session_id, payload.get("en"), payload.get("zh"))
    except NotFound as exc:
        raise HTTPException(status_code=404, detail="找不到这条记录。") from exc
    except StorageError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@app.put("/api/sessions/{session_id}/turns/{index}")
def session_turn_update(session_id: str, index: int, payload: dict):
    try:
        natural = payload.get("natural") if "natural" in payload else None
        return store.update_answered_turn(
            session_id,
            index,
            payload.get("en"),
            payload.get("zh"),
            natural,
            payload.get("natural_zh"),
        )
    except NotFound as exc:
        raise HTTPException(status_code=404, detail="找不到这段录音。") from exc
    except StorageError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@app.delete("/api/sessions/{session_id}/turns/{index}")
def session_turn_delete(session_id: str, index: int):
    try:
        return store.delete_turn(session_id, index)
    except NotFound as exc:
        raise HTTPException(status_code=404, detail="找不到这段录音。") from exc
    except StorageError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@app.post("/api/sessions/{session_id}/reopen")
def session_reopen(session_id: str):
    try:
        return store.reopen_practice(session_id)
    except NotFound as exc:
        raise HTTPException(status_code=404, detail="找不到这条记录。") from exc


@app.post("/api/sessions/{session_id}/finish")
def session_finish(session_id: str):
    try:
        return store.finish_practice(session_id)
    except NotFound as exc:
        raise HTTPException(status_code=404, detail="找不到这条记录。") from exc
    except StorageError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@app.delete("/api/sessions/{session_id}/follow-up")
def session_clear_follow_up(session_id: str):
    try:
        return store.clear_follow_up(session_id)
    except NotFound as exc:
        raise HTTPException(status_code=404, detail="找不到这条记录。") from exc
    except StorageError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@app.post("/api/sessions/{session_id}/turns/{index}/speech")
async def create_speech(session_id: str, index: int, payload: dict | None = None):
    import asyncio

    force, provider = _speech_options(payload)
    async with _turn_speech_lock(session_id, index):
        if not force:
            try:
                saved = store.keep_existing_speech(session_id, index)
            except NotFound as exc:
                raise HTTPException(status_code=404, detail="找不到这段录音。") from exc
            if saved is not None:
                return saved
        try:
            session = store.get(session_id)
            turn = next(item for item in session["turns"] if item["index"] == index)
        except (NotFound, StopIteration) as exc:
            raise HTTPException(status_code=404, detail="找不到这段录音。") from exc
        natural = str((turn.get("feedback") or {}).get("natural") or "").strip()
        if not natural:
            raise HTTPException(status_code=400, detail="还没有修正版，不能生成发音。")
        try:
            client = _client(provider)
        except ModelError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        try:
            audio = await asyncio.to_thread(client.speak, natural)
        except ModelError as exc:
            log.info("speech %s/%s failed: %s", session_id, index, exc)
            detail = str(exc).replace("录音已留下，可以点重试。", "稍后再打开这条记录。")
            detail = detail.replace("录音已留下，过一会儿点重试。", "稍后再打开这条记录。")
            raise HTTPException(status_code=502, detail=detail) from exc
        log.info("speech %s/%s saved %s bytes via %s", session_id, index, len(audio), provider)
        return store.save_speech(session_id, index, audio, natural, provider=provider)


@app.post("/api/sessions/{session_id}/turns/{index}/speech/{level}")
async def create_variant_speech(session_id: str, index: int, level: str, payload: dict | None = None):
    import asyncio

    force, provider = _speech_options(payload)
    async with _turn_speech_lock(session_id, index, level):
        if not force:
            try:
                saved = store.keep_existing_variant_speech(session_id, index, level)
            except NotFound as exc:
                raise HTTPException(status_code=404, detail="找不到这段录音。") from exc
            except StorageError as exc:
                raise HTTPException(status_code=400, detail=str(exc)) from exc
            if saved is not None:
                return saved
        try:
            session = store.get(session_id)
            turn = next(item for item in session["turns"] if item["index"] == index)
        except (NotFound, StopIteration) as exc:
            raise HTTPException(status_code=404, detail="找不到这段录音。") from exc
        item = next(
            (
                variant
                for variant in ((turn.get("feedback") or {}).get("variants") or [])
                if isinstance(variant, dict) and variant.get("key") == level
            ),
            None,
        )
        text = str((item or {}).get("en") or "").strip()
        if not text:
            raise HTTPException(status_code=400, detail="还没有这句表达，不能生成发音。")
        try:
            client = _client(provider)
        except ModelError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        try:
            audio = await asyncio.to_thread(client.speak, text)
        except ModelError as exc:
            log.info("speech %s/%s/%s failed: %s", session_id, index, level, exc)
            detail = str(exc).replace("录音已留下，可以点重试。", "稍后再打开这条记录。")
            detail = detail.replace("录音已留下，过一会儿点重试。", "稍后再打开这条记录。")
            raise HTTPException(status_code=502, detail=detail) from exc
        log.info("speech %s/%s/%s saved %s bytes via %s", session_id, index, level, len(audio), provider)
        return store.save_variant_speech(session_id, index, level, audio, text, provider=provider)


@app.get("/api/sessions/{session_id}/speech/{index}/{level}")
def get_variant_speech(session_id: str, index: int, level: str):
    try:
        path, mime = store.variant_speech_path(session_id, index, level)
    except NotFound as exc:
        raise HTTPException(status_code=404, detail="还没有这段发音。") from exc
    except StorageError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    return FileResponse(path, media_type=mime, headers={"Cache-Control": "no-cache"})


@app.get("/api/sessions/{session_id}/speech/{index}")
def get_speech(session_id: str, index: int):
    try:
        path, mime = store.speech_path(session_id, index)
    except NotFound as exc:
        raise HTTPException(status_code=404, detail="还没有这段发音。") from exc
    return FileResponse(path, media_type=mime, headers={"Cache-Control": "no-cache"})


@app.post("/api/sessions/{session_id}/turns/{index}/cores/{level}")
async def add_core(session_id: str, index: int, level: str, payload: dict):
    import asyncio

    try:
        en, line = store.prepare_core(session_id, index, level, str(payload.get("en") or ""))
        client = _client()
    except NotFound as exc:
        raise HTTPException(status_code=404, detail="找不到这段录音。") from exc
    except (StorageError, ModelError) as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    try:
        usage, cue = await asyncio.to_thread(client.core_gloss, en, line)
    except ModelError as exc:
        raise HTTPException(status_code=502, detail=str(exc)) from exc
    if not usage or not cue:
        raise HTTPException(status_code=502, detail="用法没写好，再试一次。")
    try:
        return store.add_core(session_id, index, level, en, usage, cue)
    except NotFound as exc:
        raise HTTPException(status_code=404, detail="找不到这段录音。") from exc
    except StorageError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@app.delete("/api/sessions/{session_id}/turns/{index}/cores/{level}/{number}")
def remove_core(session_id: str, index: int, level: str, number: int):
    try:
        return store.delete_core(session_id, index, level, number)
    except NotFound as exc:
        raise HTTPException(status_code=404, detail="找不到这段录音。") from exc
    except StorageError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@app.post("/api/sessions/{session_id}/turns/{index}/cores/{level}/{number}/{slot}")
async def practice_core(
    session_id: str,
    index: int,
    level: str,
    number: int,
    slot: int,
    audio: UploadFile = File(...),
    mime_type: str | None = Form(None),
):
    import asyncio

    data = await audio.read()
    if len(data) < MIN_AUDIO_BYTES:
        raise HTTPException(status_code=400, detail="录音太短了，再说长一点。")
    if len(data) > MAX_AUDIO_BYTES:
        raise HTTPException(status_code=400, detail="这段录音太长了，控制在 3 分钟内。")
    mime = normalize_mime(mime_type or audio.content_type)
    try:
        phrase = store.core_phrase(session_id, index, level, number)
        client = _client()
    except NotFound as exc:
        raise HTTPException(status_code=404, detail="找不到这段录音。") from exc
    except (StorageError, ModelError) as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    try:
        transcript = await asyncio.to_thread(client.transcribe, data, mime)
    except ModelError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    if core_was_used(phrase["en"], transcript):
        try:
            note = await asyncio.to_thread(client.core_note, phrase["en"], phrase["usage"], transcript)
        except ModelError:
            note = "用上了。"
        if not note:
            note = "用上了。"
    else:
        note = f"这句里没有用上「{phrase['en']}」。按用法再说一句。"
    try:
        return store.save_core_attempt(session_id, index, level, number, slot, transcript, note)
    except NotFound as exc:
        raise HTTPException(status_code=404, detail="找不到这段录音。") from exc
    except StorageError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@app.post("/api/sessions/{session_id}/turns/{index}/retell")
async def save_retell(
    session_id: str,
    index: int,
    audio: UploadFile = File(...),
    mime_type: str | None = Form(None),
    duration_ms: int | None = Form(None),
):
    data = await audio.read()
    if len(data) < MIN_AUDIO_BYTES:
        raise HTTPException(status_code=400, detail="录音太短了，再说长一点。")
    if len(data) > MAX_AUDIO_BYTES:
        raise HTTPException(status_code=400, detail="这段录音太长了，控制在 3 分钟内。")
    mime = normalize_mime(mime_type or audio.content_type)
    try:
        return store.save_retell(session_id, index, data, mime, duration_ms)
    except NotFound as exc:
        raise HTTPException(status_code=404, detail="找不到这段录音。") from exc
    except StorageError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


def _read_retell_upload(data: bytes, mime: str):
    if len(data) < MIN_AUDIO_BYTES:
        raise HTTPException(status_code=400, detail="录音太短了，再说长一点。")
    if len(data) > MAX_AUDIO_BYTES:
        raise HTTPException(status_code=400, detail="这段录音太长了，控制在 3 分钟内。")
    return mime


@app.post("/api/sessions/{session_id}/turns/{index}/retell/{scope}/chunks/{number}")
async def save_chunk_retell(
    session_id: str,
    index: int,
    scope: str,
    number: int,
    audio: UploadFile = File(...),
    mime_type: str | None = Form(None),
):
    data = await audio.read()
    mime = _read_retell_upload(data, normalize_mime(mime_type or audio.content_type))
    try:
        return store.save_chunk_retell(session_id, index, scope, number, data, mime)
    except NotFound as exc:
        raise HTTPException(status_code=404, detail="找不到这段录音。") from exc
    except StorageError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@app.delete("/api/sessions/{session_id}/turns/{index}/retell/{scope}/chunks/{number}")
def delete_chunk_retell(session_id: str, index: int, scope: str, number: int):
    try:
        return store.drop_chunk_retell(session_id, index, scope, number)
    except NotFound as exc:
        raise HTTPException(status_code=404, detail="还没有这段跟读。") from exc
    except StorageError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@app.get("/api/sessions/{session_id}/retell/{index}/{scope}/chunks/{number}")
def get_chunk_retell(session_id: str, index: int, scope: str, number: int, request: Request):
    try:
        path, mime = store.chunk_retell_path(session_id, index, scope, number)
    except NotFound as exc:
        raise HTTPException(status_code=404, detail="还没有这段跟读。") from exc
    except StorageError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    return _playable(path, mime, request)


@app.post("/api/sessions/{session_id}/turns/{index}/retell/{level}")
async def save_variant_retell(
    session_id: str,
    index: int,
    level: str,
    audio: UploadFile = File(...),
    mime_type: str | None = Form(None),
    duration_ms: int | None = Form(None),
):
    data = await audio.read()
    if len(data) < MIN_AUDIO_BYTES:
        raise HTTPException(status_code=400, detail="录音太短了，再说长一点。")
    if len(data) > MAX_AUDIO_BYTES:
        raise HTTPException(status_code=400, detail="这段录音太长了，控制在 3 分钟内。")
    mime = normalize_mime(mime_type or audio.content_type)
    try:
        return store.save_variant_retell(session_id, index, level, data, mime, duration_ms)
    except NotFound as exc:
        raise HTTPException(status_code=404, detail="找不到这段录音。") from exc
    except StorageError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@app.delete("/api/sessions/{session_id}/turns/{index}/retell/{level}")
def delete_variant_retell(session_id: str, index: int, level: str):
    try:
        return store.drop_variant_retell(session_id, index, level)
    except NotFound as exc:
        raise HTTPException(status_code=404, detail="还没有这段跟读。") from exc
    except StorageError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@app.get("/api/sessions/{session_id}/retell/{index}/{level}")
def get_variant_retell(session_id: str, index: int, level: str, request: Request):
    try:
        path, mime = store.variant_retell_path(session_id, index, level)
    except NotFound as exc:
        raise HTTPException(status_code=404, detail="还没有这段跟读。") from exc
    except StorageError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    return _playable(path, mime, request)


@app.delete("/api/sessions/{session_id}/turns/{index}/retell")
def delete_retell(session_id: str, index: int):
    try:
        return store.drop_retell(session_id, index)
    except NotFound as exc:
        raise HTTPException(status_code=404, detail="还没有这段跟读。") from exc


@app.get("/api/sessions/{session_id}/retell/{index}")
def get_retell(session_id: str, index: int, request: Request):
    try:
        path, mime = store.retell_path(session_id, index)
    except NotFound as exc:
        raise HTTPException(status_code=404, detail="还没有这段复述。") from exc
    return _playable(path, mime, request)


@app.get("/api/questions/{question_id}/echoes")
def question_echoes(question_id: str):
    try:
        get_question(question_id)
    except QuestionError as exc:
        raise HTTPException(status_code=404, detail="找不到这道题。") from exc
    return store.echoes_for_question(question_id)


@app.get("/api/sessions/{session_id}/audio/{index}")
def get_audio(session_id: str, index: int, request: Request):
    try:
        path, mime = store.audio_path(session_id, index)
    except NotFound as exc:
        raise HTTPException(status_code=404, detail="找不到这段录音。") from exc
    return _playable(path, mime, request)


@app.post("/api/turns")
async def create_turn(
    audio: UploadFile = File(...),
    session_id: str | None = Form(None),
    question_id: str | None = Form(None),
    mime_type: str | None = Form(None),
    duration_ms: int | None = Form(None),
):
    data = await audio.read()
    if len(data) < MIN_AUDIO_BYTES:
        raise HTTPException(status_code=400, detail="录音太短了，再说长一点。")
    if len(data) > MAX_AUDIO_BYTES:
        raise HTTPException(status_code=400, detail="这段录音太长了，控制在 3 分钟内。")

    session_id = _blank(session_id)
    question_id = _blank(question_id)
    try:
        if session_id:
            session = store.get(session_id)
        else:
            if not question_id:
                raise HTTPException(status_code=400, detail="还没有题目。")
            session = store.create(get_question(question_id))
            session_id = session["id"]
    except NotFound as exc:
        raise HTTPException(status_code=404, detail="找不到这条记录。") from exc
    except QuestionError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc

    mime = normalize_mime(mime_type or audio.content_type)
    saved, index = store.append_audio(session_id, data, mime, duration_ms)
    practice.write(question_id=saved["question"]["id"], session_id=session_id)
    return await _process(session_id, index)


@app.post("/api/sessions/{session_id}/turns/{index}/retake")
async def retake_turn(
    session_id: str,
    index: int,
    audio: UploadFile = File(...),
    mime_type: str | None = Form(None),
    duration_ms: int | None = Form(None),
):
    data = await audio.read()
    if len(data) < MIN_AUDIO_BYTES:
        raise HTTPException(status_code=400, detail="录音太短了，再说长一点。")
    if len(data) > MAX_AUDIO_BYTES:
        raise HTTPException(status_code=400, detail="这段录音太长了，控制在 3 分钟内。")
    mime = normalize_mime(mime_type or audio.content_type)
    try:
        store.replace_audio(session_id, index, data, mime, duration_ms)
    except NotFound as exc:
        raise HTTPException(status_code=404, detail="找不到这段录音。") from exc
    except StorageError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    return await _process(session_id, index)


@app.post("/api/sessions/{session_id}/turns/{index}/retry")
async def retry_turn(session_id: str, index: int):
    try:
        store.get(session_id)
    except NotFound as exc:
        raise HTTPException(status_code=404, detail="找不到这条记录。") from exc
    return await _process(session_id, index)


async def _process(session_id: str, index: int) -> dict:
    import asyncio

    try:
        session = store.get(session_id)
        turn = next(item for item in session["turns"] if item["index"] == index)
    except (NotFound, StopIteration) as exc:
        raise HTTPException(status_code=404, detail="找不到这段录音。") from exc

    try:
        client = _client()
    except ModelError as exc:
        return store.update_turn(session_id, index, status="error", error=str(exc))

    audio_path = Path(store.audio_path(session_id, index)[0])
    mime = turn["mime_type"]
    transcript = ""
    try:
        transcript = await asyncio.to_thread(client.transcribe, audio_path.read_bytes(), mime)
        previous_natural = ""
        previous_natural_zh = ""
        for earlier in session["turns"]:
            if earlier["index"] >= index:
                continue
            earlier_feedback = earlier.get("feedback") or {}
            earlier_natural = str(earlier_feedback.get("natural") or "").strip()
            if earlier_natural:
                previous_natural = earlier_natural
                previous_natural_zh = str(earlier_feedback.get("natural_zh") or "").strip()
        feedback = await asyncio.to_thread(
            client.feedback,
            topic_en=session["question"]["en"],
            topic_zh=session["question"]["zh"],
            prompt_en=turn["prompt"]["en"],
            prompt_zh=turn["prompt"]["zh"],
            transcript=transcript,
            previous_natural=previous_natural,
            previous_natural_zh=previous_natural_zh,
        )
    except ModelError as exc:
        log.info("turn %s/%s failed: %s", session_id, index, exc)
        fields = {"status": "error", "error": str(exc)}
        if transcript:
            fields["transcript"] = transcript
            fields["segments"] = split_transcript(transcript)
            fields["error"] = "转写已经出来了，反馈这会儿没生成。可以点重试。"
        return store.update_turn(session_id, index, **fields)
    except Exception:
        log.exception("turn %s/%s failed", session_id, index)
        fields = {"status": "error", "error": "处理中断了。录音已留下，可以点重试。"}
        if transcript:
            fields["transcript"] = transcript
            fields["segments"] = split_transcript(transcript)
        return store.update_turn(session_id, index, **fields)

    return store.update_turn(
        session_id,
        index,
        status="ready",
        error=None,
        transcript=transcript,
        segments=split_transcript(transcript),
        feedback=feedback,
    )
