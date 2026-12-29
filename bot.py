"""
KINODUB BOT - Professional qism-qism o'zbekcha dublaj boti
1. Film tanlangan daqiqalik qismlarga bo'linadi (standart 8 daqiqa, /settings orqali o'zgartirish mumkin)
2. Har bir qism dublaj bo'lishi BILAN darhol yuboriladi, jarayon bitta xabarda jonli yangilanadi
3. Nutqni aniqlash: Groq Whisper (whisper-large-v3) - bir nechta API kalit almashib ishlaydi
4. Tarjima: Gemini + Groq openai/gpt-oss-120b zaxira — sof o'zbekcha (aksentsiz) va [M]/[F] jins aniqlash bilan
5. Fon va SFX: Mashina, musiqa va kino shovqinlari saqlanadi; asl nutq pasaytiriladi (-16 dB ducking + markaziy vokal bostirish)
6. 20 MB limitini chetlab o'tish: Pyrogram MTProto (2 GB gacha) + yt-dlp (link orqali)
"""
import asyncio
import importlib.util
import json
import logging
import os
import re
import shutil
import subprocess
import sys
import tempfile
import time
from pathlib import Path

import edge_tts
import imageio_ffmpeg
import requests
from aiogram import Bot, Dispatcher, F
from aiogram.exceptions import TelegramBadRequest
from aiogram.filters import Command
from aiogram.types import (
    CallbackQuery,
    FSInputFile,
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    Message,
)
from dotenv import load_dotenv
from groq import Groq
from pydub import AudioSegment

try:
    from pyrogram import Client as PyroClient
except ImportError:
    PyroClient = None

load_dotenv(Path(__file__).resolve().parent / ".env")

# C: disk to'lib qolmasligi uchun D: disk mavjud bo'lsa temp ni D: ga yo'naltirish
if os.path.exists("D:\\"):
    for _d in ("D:\\kinodub-tmp", "D:\\kinodub-cache"):
        os.makedirs(_d, exist_ok=True)
    os.environ.setdefault("TEMP", "D:\\kinodub-tmp")
    os.environ.setdefault("TMP", "D:\\kinodub-tmp")
    tempfile.tempdir = "D:\\kinodub-tmp"

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(message)s",
)
log = logging.getLogger("kinodub")


def _env(key: str, default: str = "") -> str:
    return (os.getenv(key, default) or default).strip().strip('"').strip("'")


# ============ SOZLAMALAR ============
BOT_TOKEN = _env("BOT_TOKEN") or _env("TOKEN")
ADMIN_ID = int(_env("ADMIN_ID", "0") or "0")

API_ID = int(_env("API_ID", "0") or "0")
API_HASH = _env("API_HASH")

GEMINI_KEYS = [k.strip() for k in (_env("GEMINI_KEYS") or _env("GEMINI_KEY")).split(",") if k.strip()]
_gemini_idx = 0
GEMINI_MODEL = _env("GEMINI_MODEL", "gemini-4-hydrogen")
GEMINI_URL = "https://generativelanguage.googleapis.com/v1beta/interactions"

GROQ_KEYS = [k.strip() for k in _env("GROQ_KEYS").split(",") if k.strip()]
_groq_idx = 0

DEFAULT_QISM_MINUT = int(_env("QISM_MINUT", "8") or "8")

VOICE_FEMALE = "uz-UZ-MadinaNeural"
VOICE_MALE = "uz-UZ-SardorNeural"

HAS_DEMUCS = importlib.util.find_spec("demucs") is not None

# ============ FFMPEG VA MUHIT SOZLAMALARI ============
FFMPEG_EXE = shutil.which("ffmpeg") or imageio_ffmpeg.get_ffmpeg_exe()
ffmpeg_dir = str(Path(FFMPEG_EXE).parent)
if ffmpeg_dir not in os.environ.get("PATH", ""):
    os.environ["PATH"] = ffmpeg_dir + os.pathsep + os.environ.get("PATH", "")
AudioSegment.converter = FFMPEG_EXE

if os.environ.get("SSL_CERT_FILE") and os.path.exists(os.environ["SSL_CERT_FILE"]):
    try:
        import certifi
        _proxy_ca = os.environ["SSL_CERT_FILE"]
        certifi.where = lambda: _proxy_ca  # edge-tts 7.x uchun SSL_CERT_FILE ni ulash
    except Exception:
        pass

if not BOT_TOKEN:
    log.error("BOT_TOKEN bo'sh!")
else:
    log.info("BOT_TOKEN yuklandi, GROQ_KEYS=%d ta, DEMUCS=%s", len(GROQ_KEYS), HAS_DEMUCS)

bot = Bot(token=BOT_TOKEN)
dp = Dispatcher()

BASE_DIR = Path(__file__).resolve().parent
USERS_FILE = BASE_DIR / "users.json"

pyro_client: "PyroClient | None" = None
if PyroClient and API_ID > 0 and API_HASH:
    pyro_client = PyroClient(
        name=str(BASE_DIR / "kinodub_pyro"),
        api_id=API_ID,
        api_hash=API_HASH,
        bot_token=BOT_TOKEN,
        no_updates=True,
    )


def load_users() -> dict:
    try:
        with open(USERS_FILE, "r", encoding="utf-8") as f:
            return json.load(f)
    except Exception:
        return {}


def save_users(users: dict) -> None:
    with open(USERS_FILE, "w", encoding="utf-8") as f:
        json.dump(users, f, ensure_ascii=False, indent=2)


def get_user_settings(user_id: int) -> dict:
    users = load_users()
    u = users.get(str(user_id), {})
    return {
        "qism_min": int(u.get("qism_min", DEFAULT_QISM_MINUT)),
        "voice_mode": u.get("voice_mode", "auto"),  # auto | male | female
        "srt": bool(u.get("srt", False)),
    }


def update_user_settings(user_id: int, **kwargs) -> dict:
    users = load_users()
    key = str(user_id)
    if key not in users:
        users[key] = {"name": "", "date": time.time()}
    users[key].update(kwargs)
    save_users(users)
    return get_user_settings(user_id)


def register_user(msg: Message) -> None:
    if not msg.from_user:
        return
    users = load_users()
    key = str(msg.from_user.id)
    entry = users.get(key, {})
    entry["name"] = msg.from_user.full_name
    entry.setdefault("date", time.time())
    users[key] = entry
    save_users(users)


_active_jobs = 0


def _start_job(msg: Message, source_type: str, source_val: str, file_name: str) -> None:
    """Har bir mijozning videosini navbatsiz, darhol alohida parallel vazifa qilib ishga tushiradi."""
    asyncio.create_task(process_job(msg, source_type, source_val, file_name))


# ============ GROQ KALITLARINI ALMASHLAB ISHLATISH ============
def _next_groq_client() -> tuple[int, Groq]:
    global _groq_idx
    if not GROQ_KEYS:
        raise RuntimeError("GROQ_KEYS sozlanmagan!")
    idx = _groq_idx % len(GROQ_KEYS)
    _groq_idx = (idx + 1) % len(GROQ_KEYS)
    return idx, Groq(api_key=GROQ_KEYS[idx])


def _transcribe_chunk_groq(mp3_path: str) -> list[dict]:
    last_err = None
    for attempt in range(max(len(GROQ_KEYS) * 2, 2)):
        idx, client = _next_groq_client()
        try:
            with open(mp3_path, "rb") as f:
                resp = client.audio.transcriptions.create(
                    file=(Path(mp3_path).name, f.read()),
                    model="whisper-large-v3",
                    response_format="verbose_json",
                    temperature=0.0,
                )
            segs = getattr(resp, "segments", None)
            if segs is None and isinstance(resp, dict):
                segs = resp.get("segments", [])
            result = []
            for s in segs or []:
                st = s["start"] if isinstance(s, dict) else getattr(s, "start", 0.0)
                en = s["end"] if isinstance(s, dict) else getattr(s, "end", 0.0)
                tx = s["text"] if isinstance(s, dict) else getattr(s, "text", "")
                if str(tx).strip():
                    result.append({"start": float(st), "end": float(en), "text": str(tx).strip()})
            return result
        except Exception as e:
            last_err = e
            log.warning("Groq Whisper xato (kalit #%d, urinish %d): %s", idx + 1, attempt + 1, e)
            time.sleep(1.5)
    raise RuntimeError(f"Groq Whisper barcha kalitlarda xato berdi: {last_err}")


def _transcribe_audio_groq(in_path: str, job_dir: str, total_sec: float) -> list[dict]:
    chunk_sec = 15 * 60
    all_segments: list[dict] = []
    num_chunks = max(1, int(total_sec // chunk_sec) + (1 if total_sec % chunk_sec > 0.5 else 0))

    for ci in range(num_chunks):
        start_s = ci * chunk_sec
        mp3_path = os.path.join(job_dir, f"stt_{ci}.mp3")
        res = _run_cmd([
            FFMPEG_EXE, "-y",
            "-ss", str(start_s), "-t", str(chunk_sec),
            "-i", in_path, "-vn", "-ac", "1", "-ar", "16000", "-b:a", "48k",
            mp3_path,
        ])
        if res.returncode != 0 or not os.path.exists(mp3_path):
            raise RuntimeError(f"STT MP3 kesish xato: {res.stderr[-300:]}")
        segs = _transcribe_chunk_groq(mp3_path)
        for s in segs:
            all_segments.append({
                "start": s["start"] + start_s,
                "end": s["end"] + start_s,
                "text": s["text"],
            })
        try:
            os.remove(mp3_path)
        except OSError:
            pass
    return all_segments


# ============ GEMINI + GROQ TARJIMA (AKSENTSIZ + JINS ANIQLASH) ============
def _extract_interaction_text(data: dict) -> str:
    if isinstance(data.get("steps"), list):
        parts = [
            c["text"]
            for step in data["steps"]
            if step.get("type") == "model_output"
            for c in step.get("content") or []
            if c.get("text")
        ]
        if parts:
            return "".join(parts)
    if isinstance(data.get("outputs"), list):
        parts = []
        for out in data["outputs"]:
            if isinstance(out, dict):
                if out.get("text"):
                    parts.append(out["text"])
                elif isinstance(out.get("content"), list):
                    for c in out["content"]:
                        if isinstance(c, dict) and c.get("text"):
                            parts.append(c["text"])
        if parts:
            return "\n".join(parts)
    if isinstance(data.get("text"), str):
        return data["text"]
    if isinstance(data.get("candidates"), list) and data["candidates"]:
        parts = data["candidates"][0].get("content", {}).get("parts", [])
        return "\n".join(p.get("text", "") for p in parts if isinstance(p, dict))
    return ""


def _call_gemini_sync(prompt: str) -> str:
    global _gemini_idx
    if not GEMINI_KEYS:
        raise RuntimeError("GEMINI_KEYS bo'sh")
    last_err = None
    for attempt in range(len(GEMINI_KEYS)):
        idx = _gemini_idx % len(GEMINI_KEYS)
        _gemini_idx = (idx + 1) % len(GEMINI_KEYS)
        try:
            r = requests.post(
                GEMINI_URL,
                headers={
                    "Content-Type": "application/json",
                    "x-goog-api-key": GEMINI_KEYS[idx],
                },
                json={
                    "model": GEMINI_MODEL,
                    "input": prompt,
                },
                timeout=60,
            )
            r.raise_for_status()
            return _extract_interaction_text(r.json())
        except Exception as e:
            last_err = e
            log.warning("Gemini xato (kalit #%d): %s", idx + 1, e)
    raise RuntimeError(f"Gemini barcha kalitlarda xato berdi: {last_err}")


def _call_groq_llm_sync(prompt: str) -> str:
    last_err = None
    for attempt in range(max(len(GROQ_KEYS) * 2, 2)):
        idx, client = _next_groq_client()
        try:
            resp = client.chat.completions.create(
                model="openai/gpt-oss-120b",
                messages=[{"role": "user", "content": prompt}],
                temperature=0.2,
                max_completion_tokens=4096,
            )
            return resp.choices[0].message.content or ""
        except Exception as e:
            last_err = e
            log.warning("Groq LLM xato (kalit #%d, urinish %d): %s", idx + 1, attempt + 1, e)
            time.sleep(1.5)
    raise RuntimeError(f"Groq LLM xato: {last_err}")


def _parse_json_list(raw: str, expected_len: int) -> list[str] | None:
    cleaned = raw.strip()
    cleaned = re.sub(r"^```(?:json)?\s*", "", cleaned)
    cleaned = re.sub(r"\s*```$", "", cleaned).strip()
    m = re.search(r"\[.*\]", cleaned, re.DOTALL)
    if m:
        cleaned = m.group(0)
    parsed = json.loads(cleaned)
    if isinstance(parsed, list) and len(parsed) == expected_len:
        return [str(x).strip() for x in parsed]
    return None


def _split_gender_tag(text: str, idx: int) -> tuple[str, str, str]:
    """[M:H] yoki [F:Q] kabi jins va his-tuyg'u tegini ajratadi."""
    m = re.match(r"^\[(M|F)(?::([NHQX]))?\]\s*(.+)$", text.strip(), re.IGNORECASE | re.DOTALL)
    if m:
        g = m.group(1).upper()
        emo = (m.group(2) or "N").upper()
        return g, emo, m.group(3).strip()
    m2 = re.match(r"^\[(M|F)\]\s*(.+)$", text.strip(), re.IGNORECASE | re.DOTALL)
    if m2:
        return m2.group(1).upper(), "N", m2.group(2).strip()
    return ("M" if idx % 2 == 0 else "F"), "N", text.strip()


_EMOTION_VOICE_PARAMS = {
    "N": ("+4%", "+0Hz", "+0%"),     # Oddiy
    "H": ("+14%", "+6Hz", "+10%"),   # Hayajonli / shoshilinch
    "Q": ("-6%", "-8Hz", "-5%"),     # Qo'rqinchli / tarang
    "X": ("-8%", "-4Hz", "+0%"),     # Xafa / g'amgin
}


async def _translate_chunk(chunk: list[str]) -> list[str] | None:
    prompt = (
        "Sen professional o'zbek kino dublaji tarjimonisan. "
        "Quyidagi JSON ro'yxatidagi har bir replikani 100% tabiiy, jonli, aksentsiz o'zbek tiliga tarjima qil.\n"
        "MUHIM QOIDALAR:\n"
        "1. Har bir tarjima boshiga gapiruvchi jinsi va ohangini qo'y:\n"
        "   - Jins: M (erkak) yoki F (ayol)\n"
        "   - Ohang: N (oddiy), H (hayajonli/shoshilinch/baqirgan), Q (qo'rqinchli/tarang/pichir), X (xafa/g'amgin)\n"
        "   Misollar: \"[M:H] Tezroq yugur, ortimizdan kelishyapti!\", \"[F:Q] Jim... kimdir bor...\", \"[M:N] Xo'p, ketdik.\"\n"
        "2. Odamdek jonli chiqishi uchun tinish belgilarini (!, ?, ...) to'g'ri ishlat.\n"
        "3. Biron-bir inglizcha, ruscha yoki boshqa chet tili so'zini tarjimasiz qoldirma!\n"
        "4. Chet el ismlari va atamalarini o'zbek TTS ovozi AKSENTSIZ, sof o'zbekcha talaffuz qiladigan "
        "fonetik shaklda yoz (Michael -> Maykl, John -> Jon, Sarah -> Sara, OK -> Xo'p, Boss -> Boshliq, Police -> Politsiya).\n"
        f"5. Ro'yxatda aynan {len(chunk)} ta element bor. Javob ham aynan {len(chunk)} ta elementdan iborat JSON massiv bo'lsin.\n"
        "6. FAQAT JSON massiv qaytar, boshqa hech qanday izoh yozma:\n"
        + json.dumps(chunk, ensure_ascii=False)
    )
    if GROQ_KEYS:
        for urinish in range(2):
            try:
                raw = await asyncio.to_thread(_call_groq_llm_sync, prompt)
                parsed = _parse_json_list(raw, len(chunk))
                if parsed is not None:
                    return parsed
            except Exception as e:
                log.warning("Groq tarjima xato (urinish %d/2): %s", urinish + 1, e)
                await asyncio.sleep(1.0)

    if GEMINI_KEYS:
        for urinish in range(2):
            try:
                raw = await asyncio.to_thread(_call_gemini_sync, prompt)
                parsed = _parse_json_list(raw, len(chunk))
                if parsed is not None:
                    return parsed
            except Exception as e:
                log.warning("Gemini zaxira xato (urinish %d/2): %s", urinish + 1, e)
                await asyncio.sleep(1.0)

    return None


async def tarjima_hammasini(matnlar: list[str], batch_size: int = 50, on_progress=None) -> list[str]:
    if not matnlar:
        return []

    chunks = [matnlar[i : i + batch_size] for i in range(0, len(matnlar), batch_size)]
    results: list[list[str] | None] = [None] * len(chunks)
    done_count = 0
    total = len(matnlar)
    sem = asyncio.Semaphore(max(len(GROQ_KEYS), 2))
    lock = asyncio.Lock()

    async def _worker(idx: int, chunk: list[str]) -> None:
        nonlocal done_count
        async with sem:
            translated = await _translate_chunk(chunk)
            if translated is None:
                sub_res: list[str] = []
                for j in range(0, len(chunk), 10):
                    sub = chunk[j : j + 10]
                    sub_tr = await _translate_chunk(sub)
                    if sub_tr is not None:
                        sub_res.extend(sub_tr)
                    else:
                        log.error("Sub-batch tarjima qilinmadi, %d ta replika o'tkazib yuborildi.", len(sub))
                        sub_res.extend([""] * len(sub))
                translated = sub_res
            results[idx] = translated
            async with lock:
                done_count += len(chunk)
                if on_progress:
                    pct = min(100, int(done_count * 100 / total))
                    await on_progress(pct, done_count, total)

    await asyncio.gather(*(_worker(idx, ch) for idx, ch in enumerate(chunks)))
    natija_all: list[str] = []
    for r in results:
        if r:
            natija_all.extend(r)
    return natija_all


async def tts_qil(matn: str, ovoz: str, out: str, emo: str = "N") -> bool:
    matn = (matn or "").strip()
    if not matn or not re.search(r"[A-Za-z0-9\u0400-\u04FF']", matn):
        return False
    rate, pitch, volume = _EMOTION_VOICE_PARAMS.get(emo, _EMOTION_VOICE_PARAMS["N"])
    for urinish in range(3):
        try:
            await edge_tts.Communicate(matn, ovoz, rate=rate, pitch=pitch, volume=volume).save(out)
            if os.path.exists(out) and os.path.getsize(out) > 0:
                return True
        except Exception as e:
            log.warning("TTS xato (%s, urinish %d): %s", ovoz, urinish + 1, e)
            await asyncio.sleep(1)
    return False


# ============ BLOKLAMAYDIGAN AUDIO/VIDEO YORDAMCHILAR ============
def _run_cmd(cmd: list[str]) -> subprocess.CompletedProcess:
    return subprocess.run(cmd, capture_output=True, text=True)


def _download_url_ytdlp(url: str, out_path: str) -> str:
    res = _run_cmd([
        sys.executable, "-m", "yt_dlp",
        "--ffmpeg-location", FFMPEG_EXE,
        "--no-playlist",
        "--socket-timeout", "30",
        "--retries", "5",
        "-f", "bv*[height<=720]+ba/b[height<=720]/b",
        "--merge-output-format", "mp4",
        "-o", out_path,
        url,
    ])
    if res.returncode != 0 or not os.path.exists(out_path):
        raise RuntimeError(f"Linkdan yuklab bo'lmadi: {res.stderr[-400:]}")
    return out_path


def _extract_background_audio(in_path: str, wav_44k: str, bg_wav: str, demucs_out: str) -> str:
    """
    Mashina, portlash, musiqa va kino shovqinlarini saqlab qolgan holda
    asl nutqni bostiradi (Demucs yoki FFmpeg markaziy kanal + nutq diapazoni pasaytirish).
    """
    res = _run_cmd([FFMPEG_EXE, "-y", "-i", in_path, "-vn", "-ac", "2", "-ar", "44100", wav_44k])
    if res.returncode != 0:
        raise RuntimeError(f"FFmpeg audio ajratish xato: {res.stderr[-400:]}")

    if HAS_DEMUCS:
        res_d = _run_cmd([
            sys.executable, "-m", "demucs.separate",
            "--two-stems=vocals", "-n", "htdemucs",
            wav_44k, "-o", demucs_out,
        ])
        no_vocals = Path(demucs_out) / "htdemucs" / Path(wav_44k).stem / "no_vocals.wav"
        if res_d.returncode == 0 and no_vocals.exists():
            return str(no_vocals)
        log.warning("Demucs ishlamadi, FFmpeg filtriga o'tilmoqda.")

    # Markaziy vokalni pasaytirish (mlev=0.18) + stereo effektlar/mashina/musiqani (slev=1.15) saqlash
    res_bg = _run_cmd([
        FFMPEG_EXE, "-y", "-i", wav_44k,
        "-af", "stereotools=mlev=0.18:slev=1.15",
        bg_wav,
    ])
    if res_bg.returncode == 0 and os.path.exists(bg_wav):
        return bg_wav
    return wav_44k


def _speed_up_audio(in_audio: str, out_audio: str, tempo: float) -> str:
    tempo = max(1.0, min(tempo, 1.45))
    res = _run_cmd([
        FFMPEG_EXE, "-y", "-i", in_audio,
        "-filter:a", f"atempo={tempo:.3f}",
        out_audio,
    ])
    if res.returncode == 0 and os.path.exists(out_audio) and os.path.getsize(out_audio) > 0:
        return out_audio
    return in_audio


def _duck_and_mix(fon_qism: AudioSegment, dub_clips: list[tuple[int, AudioSegment]]) -> AudioSegment:
    """
    Replikalar yangrayotgan aniq vaqtda fonni -16 dB ga silliq tushiradi (shunda asl ovoz
    aralashmaydi, lekin mashina/shovqinlar yo'qolib ketmaydi; gap yo'q joyda esa to'liq chiqadi).
    """
    if not dub_clips:
        return fon_qism

    total_ms = len(fon_qism)
    result_bg = fon_qism
    for pos_ms, seg in dub_clips:
        end_ms = min(total_ms, pos_ms + len(seg))
        if pos_ms >= end_ms:
            continue
        before = result_bg[:pos_ms]
        middle = (result_bg[pos_ms:end_ms] - 16).fade_in(90).fade_out(90)
        after = result_bg[end_ms:]
        result_bg = before + middle + after

    ovozli = result_bg
    for pos_ms, seg in dub_clips:
        ovozli = ovozli.overlay(seg + 3, position=pos_ms)
    return ovozli


def _mux_part(in_path: str, audio_path: str, out_video: str, bosh: int, qism_s: int) -> None:
    res = _run_cmd([
        FFMPEG_EXE, "-y",
        "-ss", str(bosh), "-t", str(qism_s), "-i", in_path,
        "-i", audio_path,
        "-map", "0:v:0", "-map", "1:a:0",
        "-c:v", "libx264", "-crf", "24", "-preset", "veryfast",
        "-c:a", "aac", "-b:a", "160k",
        "-movflags", "+faststart",
        "-shortest", out_video,
    ])
    if res.returncode != 0 or not os.path.exists(out_video):
        raise RuntimeError(f"FFmpeg video kesish xato: {res.stderr[-400:]}")


def _fmt_srt_time(sec: float) -> str:
    sec = max(0.0, sec)
    h = int(sec // 3600)
    m = int((sec % 3600) // 60)
    s = int(sec % 60)
    ms = int((sec - int(sec)) * 1000)
    return f"{h:02d}:{m:02d}:{s:02d},{ms:03d}"


def _build_srt(segments: list[dict], tarjimalar: list[str], out_srt: str) -> bool:
    lines = []
    n = 1
    for i, (s, uz) in enumerate(zip(segments, tarjimalar)):
        _, _, clean_uz = _split_gender_tag(uz, i)
        if not clean_uz:
            continue
        lines.append(f"{n}\n{_fmt_srt_time(s['start'])} --> {_fmt_srt_time(s['end'])}\n{clean_uz}\n")
        n += 1
    if not lines:
        return False
    with open(out_srt, "w", encoding="utf-8") as f:
        f.write("\n".join(lines))
    return True


async def _edit_status(status_msg: Message, text: str) -> None:
    try:
        await status_msg.edit_text(text)
    except Exception:
        pass


async def _send_video_part(msg: Message, out_video: str, send_name: str, caption: str) -> None:
    size_mb = os.path.getsize(out_video) / (1024 * 1024)
    if size_mb > 49 and pyro_client is not None:
        await pyro_client.send_video(
            chat_id=msg.chat.id,
            video=out_video,
            file_name=send_name,
            caption=caption,
            supports_streaming=True,
        )
    else:
        await msg.answer_video(
            FSInputFile(out_video, filename=send_name),
            caption=caption,
        )


# ============ ASOSIY ISHCHI (HAR BIR MIJOZ UCHUN ALOHIDA PARALLEL) ============
async def process_job(msg: Message, source_type: str, source_val: str, file_name: str) -> None:
    global _active_jobs
    _active_jobs += 1
    job_dir = tempfile.mkdtemp(prefix="kinodub_")
    status_msg = await msg.answer("⏳ Video qabul qilindi, tayyorlanmoqda...")
    try:
            cfg = get_user_settings(msg.from_user.id) if msg.from_user else {"qism_min": DEFAULT_QISM_MINUT, "voice_mode": "auto", "srt": False}
            in_path = os.path.join(job_dir, "in.mp4")
            wav_44k = os.path.join(job_dir, "audio_44k.wav")
            bg_wav = os.path.join(job_dir, "bg_44k.wav")
            demucs_out = os.path.join(job_dir, "demucs_out")

            await _edit_status(status_msg, "📥 Video yuklab olinmoqda...")
            if source_type == "url":
                await asyncio.to_thread(_download_url_ytdlp, source_val, in_path)
            elif pyro_client is not None:
                await pyro_client.download_media(source_val, file_name=in_path)
            else:
                try:
                    await bot.download(source_val, destination=in_path)
                except TelegramBadRequest as e:
                    if "file is too big" in str(e).lower():
                        await _edit_status(
                            status_msg,
                            "❌ Video hajmi juda katta. Kichikroq video yuboring."
                        )
                        continue
                    raise

            await _edit_status(status_msg, "🎵 Ovoz va fon tayyorlanmoqda...")
            bg_path = await asyncio.to_thread(
                _extract_background_audio, in_path, wav_44k, bg_wav, demucs_out
            )
            fon = await asyncio.to_thread(AudioSegment.from_file, bg_path)
            total_sec = len(fon) / 1000.0

            await _edit_status(status_msg, "🎙 Nutq aniqlanmoqda...")
            segments = await asyncio.to_thread(_transcribe_audio_groq, in_path, job_dir, total_sec)

            if segments:
                matnlar = [s["text"] for s in segments]
                await _edit_status(status_msg, "🌐 Tarjima qilinmoqda: 0%")

                async def _tr_progress(pct: int, done_n: int, total_n: int) -> None:
                    await _edit_status(status_msg, f"🌐 Tarjima qilinmoqda: {pct}% ({done_n}/{total_n})")

                tarjimalar = await tarjima_hammasini(matnlar, on_progress=_tr_progress)
            else:
                await _edit_status(status_msg, "ℹ️ Videoda nutq topilmadi, asl ovoz bilan yuboriladi.")
                tarjimalar = []

            qism_min = cfg["qism_min"]
            qism_s = int(total_sec) + 1 if qism_min <= 0 else qism_min * 60
            jami_qism = max(1, int(total_sec // qism_s) + (1 if total_sec % qism_s > 0.5 else 0))

            for qi in range(jami_qism):
                await _edit_status(status_msg, f"🎬 Qism {qi+1}/{jami_qism} dublaj qilinmoqda...")
                bosh = qi * qism_s
                tug = bosh + qism_s

                qism_seg = [
                    (s, uz)
                    for s, uz in zip(segments, tarjimalar)
                    if bosh <= s["start"] < tug and uz.strip()
                ]

                fon_qism = fon[bosh * 1000 : tug * 1000]
                dub_clips: list[tuple[int, AudioSegment]] = []

                for idx, (s, raw_uz) in enumerate(qism_seg):
                    gender, emo, clean_uz = _split_gender_tag(raw_uz, idx)
                    if not clean_uz:
                        continue
                    if cfg["voice_mode"] == "male":
                        ovoz = VOICE_MALE
                    elif cfg["voice_mode"] == "female":
                        ovoz = VOICE_FEMALE
                    else:
                        ovoz = VOICE_MALE if gender == "M" else VOICE_FEMALE

                    tts_path = os.path.join(job_dir, f"v_{qi}_{idx}.mp3")
                    ok = await tts_qil(clean_uz, ovoz, tts_path, emo=emo)
                    if not ok:
                        continue

                    seg = await asyncio.to_thread(AudioSegment.from_file, tts_path)
                    pos_ms = max(0, int((s["start"] - bosh) * 1000))

                    if idx + 1 < len(qism_seg):
                        next_pos_ms = max(0, int((qism_seg[idx + 1][0]["start"] - bosh) * 1000))
                        available_ms = max(400, next_pos_ms - pos_ms - 80)
                    else:
                        available_ms = max(400, len(fon_qism) - pos_ms)

                    if len(seg) > available_ms and available_ms > 500:
                        needed_tempo = len(seg) / available_ms
                        if needed_tempo > 1.05:
                            fast_path = os.path.join(job_dir, f"v_{qi}_{idx}_fast.mp3")
                            final_tts = await asyncio.to_thread(_speed_up_audio, tts_path, fast_path, needed_tempo)
                            seg = await asyncio.to_thread(AudioSegment.from_file, final_tts)

                    dub_clips.append((pos_ms, seg))

                ovozli = await asyncio.to_thread(_duck_and_mix, fon_qism, dub_clips)
                ov_path = os.path.join(job_dir, f"ov_{qi}.m4a")
                out_video = os.path.join(job_dir, f"qism_{qi}.mp4")
                await asyncio.to_thread(ovozli.export, ov_path, format="mp4")
                await asyncio.to_thread(_mux_part, in_path, ov_path, out_video, bosh, qism_s)

                send_name = f"{Path(file_name).stem}_qism_{qi+1}.mp4"
                await _send_video_part(msg, out_video, send_name, f"🎬 Qism {qi+1}/{jami_qism} tayyor!")

                for p in (out_video, ov_path):
                    if os.path.exists(p):
                        os.remove(p)

            if cfg["srt"] and segments and tarjimalar:
                srt_path = os.path.join(job_dir, f"{Path(file_name).stem}_uz.srt")
                if _build_srt(segments, tarjimalar, srt_path):
                    await msg.answer_document(FSInputFile(srt_path), caption="📝 O'zbekcha subtitr (.srt)")

            await _edit_status(status_msg, f"✅ Barcha {jami_qism} ta qism tayyor va yuborildi!")

        except Exception:
            log.exception("Ishchi xatosi:")
            await _edit_status(status_msg, "❌ Kechirasiz, videoni qayta ishlashda xatolik yuz berdi. Qaytadan urinib ko'ring.")
        finally:
            shutil.rmtree(job_dir, ignore_errors=True)
            _active_jobs = max(0, _active_jobs - 1)


# ============ SOZLAMALAR MENYUSI ============
def _settings_kb(cfg: dict) -> InlineKeyboardMarkup:
    q = cfg["qism_min"]
    v = cfg["voice_mode"]
    s = cfg["srt"]
    return InlineKeyboardMarkup(inline_keyboard=[
        [
            InlineKeyboardButton(text=("✅ 3 daq" if q == 3 else "3 daq"), callback_data="set_q:3"),
            InlineKeyboardButton(text=("✅ 5 daq" if q == 5 else "5 daq"), callback_data="set_q:5"),
            InlineKeyboardButton(text=("✅ 8 daq" if q == 8 else "8 daq"), callback_data="set_q:8"),
            InlineKeyboardButton(text=("✅ To'liq" if q == 0 else "To'liq"), callback_data="set_q:0"),
        ],
        [
            InlineKeyboardButton(text=("✅ AI (Erkak+Ayol)" if v == "auto" else "AI (Erkak+Ayol)"), callback_data="set_v:auto"),
            InlineKeyboardButton(text=("✅ Erkak" if v == "male" else "Erkak"), callback_data="set_v:male"),
            InlineKeyboardButton(text=("✅ Ayol" if v == "female" else "Ayol"), callback_data="set_v:female"),
        ],
        [
            InlineKeyboardButton(text=f"📝 Subtitr (.srt): {'Yoqilgan ✅' if s else 'O`chiq ❌'}", callback_data="toggle_srt"),
        ],
    ])


# ============ HANDLERLAR ============
@dp.message(Command("start"))
async def start(msg: Message) -> None:
    register_user(msg)
    await msg.answer(
        "🎬 KINODUB BOT\n\n"
        "Film yoki video yuboring — men uni qism-qism o'zbek tiliga dublaj qilib, "
        "kino musiqasi va shovqinlarini saqlagan holda yuboraman.\n\n"
        "⚙️ Sozlamalar: /settings"
    )


@dp.message(Command("settings"))
async def settings_cmd(msg: Message) -> None:
    if not msg.from_user:
        return
    register_user(msg)
    cfg = get_user_settings(msg.from_user.id)
    await msg.answer("⚙️ Dublaj sozlamalari:", reply_markup=_settings_kb(cfg))


@dp.callback_query(F.data.startswith("set_q:"))
async def cb_qism(cb: CallbackQuery) -> None:
    val = int(cb.data.split(":")[1])
    cfg = update_user_settings(cb.from_user.id, qism_min=val)
    await cb.message.edit_reply_markup(reply_markup=_settings_kb(cfg))
    await cb.answer("Saqlandi ✅")


@dp.callback_query(F.data.startswith("set_v:"))
async def cb_voice(cb: CallbackQuery) -> None:
    val = cb.data.split(":")[1]
    cfg = update_user_settings(cb.from_user.id, voice_mode=val)
    await cb.message.edit_reply_markup(reply_markup=_settings_kb(cfg))
    await cb.answer("Saqlandi ✅")


@dp.callback_query(F.data == "toggle_srt")
async def cb_srt(cb: CallbackQuery) -> None:
    cur = get_user_settings(cb.from_user.id)["srt"]
    cfg = update_user_settings(cb.from_user.id, srt=not cur)
    await cb.message.edit_reply_markup(reply_markup=_settings_kb(cfg))
    await cb.answer("Saqlandi ✅")


@dp.message(F.video)
async def qabul_video(msg: Message) -> None:
    register_user(msg)
    file_name = msg.video.file_name or "kino.mp4"
    _start_job(msg, "tg", msg.video.file_id, file_name)


@dp.message(F.document)
async def qabul_doc(msg: Message) -> None:
    if not msg.document or not (msg.document.mime_type or "").startswith("video/"):
        return
    register_user(msg)
    file_name = msg.document.file_name or "kino.mp4"
    _start_job(msg, "tg", msg.document.file_id, file_name)


@dp.message(F.text.regexp(r"https?://\S+"))
async def qabul_link(msg: Message) -> None:
    match = re.search(r"https?://\S+", msg.text or "")
    if not match:
        return
    register_user(msg)
    url = match.group(0)
    _start_job(msg, "url", url, "kino.mp4")


@dp.message(Command("stats"))
async def stats(msg: Message) -> None:
    if not msg.from_user or msg.from_user.id != ADMIN_ID:
        return
    await msg.answer(f"📊 Foydalanuvchilar: {len(load_users())} ta\n⚙️ Hozir ishlayotganlar: {_active_jobs} ta")


# ============ ISHGA TUSHIRISH ============
async def main() -> None:
    if pyro_client is not None:
        await pyro_client.start()
        log.info("Pyrogram MTProto ulandi (2 GB gacha fayl qo'llab-quvvatlanadi).")
    log.info("Bot polling boshlandi (parallel rejim)...")
    try:
        while True:
            try:
                await dp.start_polling(bot)
                break
            except Exception as e:
                log.warning("Polling uzildi (%s), 5 soniyadan keyin qayta ulaniladi...", e)
                await asyncio.sleep(5)
    finally:
        if pyro_client is not None:
            await pyro_client.stop()


if __name__ == "__main__":
    asyncio.run(main())
