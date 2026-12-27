"""
KINODUB BOT - qism-qism ishlash rejimi
1. Film 8 daqiqalik qismlarga bo'linadi
2. Har bir qism dublaj bo'lishi BILAN darhol yuboriladi
3. Gemini API - tabiiy, aksentsiz o'zbekcha tarjima
4. Fon (muzika+shovqin) Demucs bilan saqlanadi, gap paytida asl ovoz chiqmasligi uchun fon avtomatik pasaytiriladi (ducking)
5. 20 MB limitini chetlab o'tish: Pyrogram MTProto (2 GB gacha) + yt-dlp (link orqali)
"""
import asyncio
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
import whisper
from aiogram import Bot, Dispatcher, F
from aiogram.exceptions import TelegramBadRequest
from aiogram.filters import Command
from aiogram.types import FSInputFile, Message
from dotenv import load_dotenv
from pydub import AudioSegment

load_dotenv(Path(__file__).resolve().parent / ".env")

# C: disk to'lib qolmasligi uchun D: disk mavjud bo'lsa temp va modellarni D: ga yo'naltirish
if os.path.exists("D:\\"):
    for _d in ("D:\\kinodub-tmp", "D:\\kinodub-cache", "D:\\kinodub-cache\\torch", "D:\\kinodub-cache\\hf"):
        os.makedirs(_d, exist_ok=True)
    os.environ.setdefault("TEMP", "D:\\kinodub-tmp")
    os.environ.setdefault("TMP", "D:\\kinodub-tmp")
    os.environ.setdefault("XDG_CACHE_HOME", "D:\\kinodub-cache")
    os.environ.setdefault("TORCH_HOME", "D:\\kinodub-cache\\torch")
    os.environ.setdefault("HF_HOME", "D:\\kinodub-cache\\hf")
    tempfile.tempdir = "D:\\kinodub-tmp"

try:
    from pyrogram import Client as PyroClient
except ImportError:
    PyroClient = None

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(message)s",
)
log = logging.getLogger("kinodub")

def _env(key: str, default: str = "") -> str:
    return (os.getenv(key, default) or default).strip().strip('"').strip("'")

# ============ SOZLAMALAR ============
BOT_TOKEN = _env("BOT_TOKEN")
ADMIN_ID = int(_env("ADMIN_ID", "0") or "0")

# 2 GB gacha video yuklash/yuborish uchun (my.telegram.org dan olinadi)
API_ID = int(_env("API_ID", "0") or "0")
API_HASH = _env("API_HASH")

GEMINI_KEY = _env("GEMINI_KEY")
GEMINI_MODEL = _env("GEMINI_MODEL", "gemini-4-hydrogen")
GEMINI_URL = "https://generativelanguage.googleapis.com/v1beta/interactions"

QISM_MINUT = int(os.getenv("QISM_MINUT", "8"))
WHISPER_MODEL = os.getenv("WHISPER_MODEL", "medium")
WORKERS = int(os.getenv("WORKERS", "1"))  # CPU da 1 ta ishchi barqarorroq

VOICE_FEMALE = "uz-UZ-MadinaNeural"
VOICE_MALE = "uz-UZ-SardorNeural"

# ============ FFMPEG VA MUHIT SOZLAMALARI ============
FFMPEG_EXE = shutil.which("ffmpeg") or imageio_ffmpeg.get_ffmpeg_exe()
ffmpeg_dir = str(Path(FFMPEG_EXE).parent)
if ffmpeg_dir not in os.environ.get("PATH", ""):
    os.environ["PATH"] = ffmpeg_dir + os.pathsep + os.environ.get("PATH", "")
AudioSegment.converter = FFMPEG_EXE

if os.environ.get("SSL_CERT_FILE") and os.path.exists(os.environ["SSL_CERT_FILE"]):
    try:
        import ssl
        import edge_tts.communicate as _et_comm
        import edge_tts.voices as _et_voices
        _custom_ctx = ssl.create_default_context(cafile=os.environ["SSL_CERT_FILE"])
        if hasattr(_et_comm, "_SSL_CTX"):
            _et_comm._SSL_CTX = _custom_ctx
        if hasattr(_et_voices, "_SSL_CTX"):
            _et_voices._SSL_CTX = _custom_ctx
    except Exception:
        pass

BOT_TOKEN = _env("BOT_TOKEN") or _env("TOKEN")
if not BOT_TOKEN:
    log.error("BOT_TOKEN bo'sh! Mavjud kalitlar: %s", [k for k in os.environ if "TOKEN" in k or "BOT" in k or "API" in k or "GEMINI" in k])
else:
    log.info("BOT_TOKEN yuklandi (uzunligi=%d, boshi=%s...)", len(BOT_TOKEN), BOT_TOKEN[:6])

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

log.info("Whisper modeli yuklanmoqda (%s)...", WHISPER_MODEL)
model = whisper.load_model(WHISPER_MODEL)
log.info("Whisper modeli tayyor.")


def load_users() -> dict:
    try:
        with open(USERS_FILE, "r", encoding="utf-8") as f:
            return json.load(f)
    except Exception:
        return {}


def save_users(users: dict) -> None:
    with open(USERS_FILE, "w", encoding="utf-8") as f:
        json.dump(users, f, ensure_ascii=False, indent=2)


def register_user(msg: Message) -> None:
    if not msg.from_user:
        return
    users = load_users()
    users[str(msg.from_user.id)] = {
        "name": msg.from_user.full_name,
        "date": time.time(),
    }
    save_users(users)


queue: asyncio.Queue = asyncio.Queue()


# ============ GEMINI TARJIMA ============
def _extract_interaction_text(data: dict) -> str:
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
    r = requests.post(
        GEMINI_URL,
        headers={
            "Content-Type": "application/json",
            "x-goog-api-key": GEMINI_KEY,
        },
        json={
            "model": GEMINI_MODEL,
            "input": prompt,
        },
        timeout=90,
    )
    r.raise_for_status()
    return _extract_interaction_text(r.json())


async def _translate_chunk(chunk: list[str]) -> list[str] | None:
    prompt = (
        "Sen professional o'zbek kino dublaji tarjimonisan. "
        "Quyidagi JSON ro'yxatidagi har bir replikani 100% tabiiy, jonli o'zbek tiliga tarjima qil.\n"
        "MUHIM QOIDALAR:\n"
        "1. Biron-bir inglizcha, ruscha yoki boshqa chet tili so'zini tarjimasiz qoldirma! "
        "Hamma so'zlar o'zbek tilida bo'lsin.\n"
        "2. Chet el ismlari va atamalarini o'zbek TTS ovozi aksentsiz, sof o'zbekcha talaffuz qiladigan "
        "shaklda yoz (masalan: Michael -> Maykl, John -> Jon, OK -> Xo'p, Boss -> Boshliq, Police -> Politsiya).\n"
        "3. Kino dialogiga mos qisqa, tushunarli va ravon gaplar tuz (tinish belgilari to'g'ri bo'lsin).\n"
        f"4. Ro'yxatda aynan {len(chunk)} ta element bor. Javob ham aynan {len(chunk)} ta elementdan iborat JSON massiv bo'lsin.\n"
        "5. FAQAT JSON massiv qaytar, boshqa hech qanday izoh yoki matn yozma:\n"
        + json.dumps(chunk, ensure_ascii=False)
    )
    for urinish in range(3):
        try:
            raw = await asyncio.to_thread(_call_gemini_sync, prompt)
            cleaned = raw.strip()
            cleaned = re.sub(r"^```(?:json)?\s*", "", cleaned)
            cleaned = re.sub(r"\s*```$", "", cleaned).strip()
            parsed = json.loads(cleaned)
            if isinstance(parsed, list) and len(parsed) == len(chunk):
                return [str(x).strip() for x in parsed]
            log.warning(
                "Gemini javob uzunligi mos kelmadi (%s != %s)",
                len(parsed) if isinstance(parsed, list) else type(parsed),
                len(chunk),
            )
        except Exception as e:
            log.warning("Gemini xato (urinish %d/3): %s", urinish + 1, e)
            await asyncio.sleep(2 * (urinish + 1))
    return None


async def tarjima_hammasini(matnlar: list[str], batch_size: int = 40) -> list[str]:
    if not matnlar:
        return []

    natija_all: list[str] = []
    for i in range(0, len(matnlar), batch_size):
        chunk = matnlar[i : i + batch_size]
        translated = await _translate_chunk(chunk)
        if translated is not None:
            natija_all.extend(translated)
            continue

        for j in range(0, len(chunk), 10):
            sub = chunk[j : j + 10]
            sub_tr = await _translate_chunk(sub)
            if sub_tr is not None:
                natija_all.extend(sub_tr)
            else:
                log.error("Sub-batch tarjima qilinmadi, %d ta replika o'tkazib yuborildi.", len(sub))
                natija_all.extend([""] * len(sub))

    return natija_all


async def tts_qil(matn: str, ovoz: str, out: str, rate: str = "+4%") -> bool:
    matn = (matn or "").strip()
    if not matn or not re.search(r"[A-Za-z0-9\u0400-\u04FF']", matn):
        return False
    for urinish in range(3):
        try:
            await edge_tts.Communicate(matn, ovoz, rate=rate).save(out)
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
        "-f", "bv*[ext=mp4]+ba[ext=m4a]/b[ext=mp4]/b",
        "--merge-output-format", "mp4",
        "-o", out_path,
        url,
    ])
    if res.returncode != 0 or not os.path.exists(out_path):
        raise RuntimeError(f"Linkdan yuklab bo'lmadi: {res.stderr[-400:]}")
    return out_path


def _extract_audio_and_separate(in_path: str, wav_16k: str, wav_44k: str, demucs_out: str) -> str:
    res1 = _run_cmd([FFMPEG_EXE, "-y", "-i", in_path, "-vn", "-ac", "1", "-ar", "16000", wav_16k])
    if res1.returncode != 0:
        raise RuntimeError(f"FFmpeg 16k audio xato: {res1.stderr[-400:]}")

    res2 = _run_cmd([FFMPEG_EXE, "-y", "-i", in_path, "-vn", "-ac", "2", "-ar", "44100", wav_44k])
    if res2.returncode != 0:
        raise RuntimeError(f"FFmpeg 44k audio xato: {res2.stderr[-400:]}")

    res3 = _run_cmd([
        sys.executable, "-m", "demucs.separate",
        "--two-stems=vocals", "-n", "htdemucs",
        wav_44k, "-o", demucs_out,
    ])
    stem_name = Path(wav_44k).stem
    no_vocals = Path(demucs_out) / "htdemucs" / stem_name / "no_vocals.wav"
    if res3.returncode != 0 or not no_vocals.exists():
        raise RuntimeError(f"Demucs xato: {res3.stderr[-400:]}")
    return str(no_vocals)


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
    if not dub_clips:
        return fon_qism

    total_ms = len(fon_qism)
    result_bg = fon_qism
    for pos_ms, seg in dub_clips:
        end_ms = min(total_ms, pos_ms + len(seg))
        if pos_ms >= end_ms:
            continue
        before = result_bg[:pos_ms]
        middle = (result_bg[pos_ms:end_ms] - 9).fade_in(50).fade_out(50)
        after = result_bg[end_ms:]
        result_bg = before + middle + after

    ovozli = result_bg
    for pos_ms, seg in dub_clips:
        ovozli = ovozli.overlay(seg + 2, position=pos_ms)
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


# ============ ASOSIY ISHCHI ============
async def ishchi(worker_id: int) -> None:
    while True:
        msg, source_type, source_val, file_name = await queue.get()
        job_dir = tempfile.mkdtemp(prefix=f"kinodub_w{worker_id}_")
        try:
            in_path = os.path.join(job_dir, "in.mp4")
            wav_16k = os.path.join(job_dir, "audio_16k.wav")
            wav_44k = os.path.join(job_dir, "audio_44k.wav")
            demucs_out = os.path.join(job_dir, "demucs_out")

            await msg.answer("⏳ Film yuklab olinmoqda...")
            if source_type == "url":
                await asyncio.to_thread(_download_url_ytdlp, source_val, in_path)
            elif pyro_client is not None:
                await pyro_client.download_media(source_val, file_name=in_path)
            else:
                try:
                    await bot.download(source_val, destination=in_path)
                except TelegramBadRequest as e:
                    if "file is too big" in str(e).lower():
                        await msg.answer(
                            "❌ Oddiy Bot API 20 MB dan katta faylni yuklay olmaydi.\n"
                            "2 GB gacha yuklash uchun `API_ID` va `API_HASH` ni sozlang "
                            "yoki videoning linkini (YouTube/Drive/MP4 URL) yuboring!"
                        )
                        continue
                    raise

            await msg.answer("🎵 Audio ajratilmoqda va fon (muzika/shovqin) saqlanmoqda...")
            no_vocals_path = await asyncio.to_thread(
                _extract_audio_and_separate, in_path, wav_16k, wav_44k, demucs_out
            )
            fon = await asyncio.to_thread(AudioSegment.from_file, no_vocals_path)

            await msg.answer("🎙 Nutq matnga aylantirilmoqda (Whisper)...")
            r = await asyncio.to_thread(model.transcribe, wav_16k)
            segments = r.get("segments") or []

            if segments:
                matnlar = [s["text"].strip() for s in segments]
                await msg.answer(f"🌐 {len(matnlar)} ta replika Gemini orqali tarjima qilinmoqda...")
                tarjimalar = await tarjima_hammasini(matnlar)
            else:
                await msg.answer("ℹ️ Videoda nutq topilmadi, asl fon saqlangan holda yuboriladi.")
                tarjimalar = []

            qism_s = QISM_MINUT * 60
            total_sec = len(fon) / 1000.0
            jami_qism = max(1, int(total_sec // qism_s) + (1 if total_sec % qism_s > 0.5 else 0))

            for qi in range(jami_qism):
                bosh = qi * qism_s
                tug = bosh + qism_s

                qism_seg = [
                    (s, uz)
                    for s, uz in zip(segments, tarjimalar)
                    if bosh <= s["start"] < tug and uz.strip()
                ]

                fon_qism = fon[bosh * 1000 : tug * 1000]
                dub_clips: list[tuple[int, AudioSegment]] = []

                for idx, (s, uz) in enumerate(qism_seg):
                    ovoz = VOICE_FEMALE if idx % 2 == 0 else VOICE_MALE
                    tts_path = os.path.join(job_dir, f"v_{qi}_{idx}.mp3")
                    ok = await tts_qil(uz, ovoz, tts_path)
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

        except Exception as e:
            log.exception("Ishchi xatosi:")
            await msg.answer(f"❌ Xato yuz berdi: {e}")
        finally:
            shutil.rmtree(job_dir, ignore_errors=True)
            queue.task_done()


# ============ HANDLERLAR ============
@dp.message(Command("start"))
async def start(msg: Message) -> None:
    register_user(msg)
    limit_info = "2 GB gacha video" if pyro_client else "video (20 MB gacha) yoki cheksiz hajmli video link"
    await msg.answer(
        "🎬 KINODUB BOT\n\n"
        f"Menga {limit_info} yuboring — men uni qism-qism o'zbek tiliga dublaj qilib, "
        "har bir qism tayyor bo'lishi bilanoq yuboraman.\n\n"
        f"⏱ Har {QISM_MINUT} daqiqalik qism navbat bilan tayyorlanadi."
    )


@dp.message(F.video)
async def qabul_video(msg: Message) -> None:
    register_user(msg)
    file_name = msg.video.file_name or "kino.mp4"
    await queue.put((msg, "tg", msg.video.file_id, file_name))
    await msg.answer(f"🎬 Navbatga qo'yildi. Sizdan oldin: {max(queue.qsize() - 1, 0)} ta")


@dp.message(F.document)
async def qabul_doc(msg: Message) -> None:
    if not msg.document or not (msg.document.mime_type or "").startswith("video/"):
        return
    register_user(msg)
    file_name = msg.document.file_name or "kino.mp4"
    await queue.put((msg, "tg", msg.document.file_id, file_name))
    await msg.answer(f"🎬 Navbatga qo'yildi. Sizdan oldin: {max(queue.qsize() - 1, 0)} ta")


@dp.message(F.text.regexp(r"https?://\S+"))
async def qabul_link(msg: Message) -> None:
    match = re.search(r"https?://\S+", msg.text or "")
    if not match:
        return
    register_user(msg)
    url = match.group(0)
    await queue.put((msg, "url", url, "kino.mp4"))
    await msg.answer(f"🔗 Link navbatga qo'yildi. Sizdan oldin: {max(queue.qsize() - 1, 0)} ta")


@dp.message(Command("stats"))
async def stats(msg: Message) -> None:
    if not msg.from_user or msg.from_user.id != ADMIN_ID:
        return
    await msg.answer(f"📊 Foydalanuvchilar: {len(load_users())} ta\n📦 Navbatda: {queue.qsize()} ta")


# ============ ISHGA TUSHIRISH ============
async def main() -> None:
    if pyro_client is not None:
        await pyro_client.start()
        log.info("Pyrogram MTProto ulandi (2 GB gacha fayl qo'llab-quvvatlanadi).")
    for i in range(WORKERS):
        asyncio.create_task(ishchi(i + 1))
    log.info("Bot polling boshlandi (WORKERS=%d)...", WORKERS)
    try:
        await dp.start_polling(bot)
    finally:
        if pyro_client is not None:
            await pyro_client.stop()


if __name__ == "__main__":
    asyncio.run(main())
