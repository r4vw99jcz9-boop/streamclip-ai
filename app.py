import array
import io
import json
import math
import os
import shutil
import subprocess
import sys
import tempfile
import time
import zipfile
from pathlib import Path

import pandas as pd
import streamlit as st

# Limits reduce accidental resource exhaustion. They are not a substitute for
# server-wide quotas, authentication, or reverse-proxy upload limits.
MAX_VIDEO_MB = 200
MAX_CHAT_MB = 10
MAX_VIDEO_SECONDS = 30 * 60
MAX_CHAT_ROWS = 100_000
MAX_CLIPS_PER_RUN = 10
PROCESS_TIMEOUT_SECONDS = 600
MIN_AUDIO_DB = -60.0
COOLDOWN_SECONDS = 15
AUDIO_SAMPLE_RATE = 8000
AUDIO_BUCKET_SECONDS = 5

st.set_page_config(page_title="StreamClip AI • Free", page_icon="⚡", layout="wide")
st.markdown("""
<style>
.block-container {padding-top:1.4rem; max-width:1150px;}
.hero {padding:1.35rem 1.5rem; border-radius:20px; background:linear-gradient(120deg,#17152b,#24204a 55%,#111827); border:1px solid #39345d;}
.hero h1 {margin:0;color:#f8fafc;font-size:2.4rem;}
.hero p {margin:.45rem 0 0;color:#c4b5fd;}
.small-muted {color:#94a3b8;font-size:.88rem;}
</style>
""", unsafe_allow_html=True)
st.markdown('<div class="hero"><h1>⚡ StreamClip AI</h1><p>Free Edition · Highlight Finder · Auto Cutter · Vertical Shorts</p></div>', unsafe_allow_html=True)

with st.sidebar:
    st.header("🎛️ Clip-Einstellungen")
    clip_len = st.slider("Clip-Länge", 15, 60, 30, 5)
    clip_count = st.slider("Anzahl Highlights", 1, MAX_CLIPS_PER_RUN, 5)
    mode = st.selectbox("Ausgabeformat", ["Vertical 9:16 (Shorts/Reels/TikTok)", "Original / Querformat"])
    add_lead = st.slider("Vorlauf vor Highlight (Sekunden)", 0, 20, 8)
    min_gap = st.slider("Mindestabstand zwischen Clips (Sekunden)", 10, 180, 45, 5)
    st.caption(f"Free Edition · Upload max. {MAX_VIDEO_MB} MB · Videolänge max. 30 Minuten.")

st.markdown("### 📥 1 · Stream-Aufnahme hinzufügen")
source_mode = st.radio("Quelle wählen", ["Video-Link (YouTube oder unterstützte Quelle)", "Video-Datei hochladen"], horizontal=False)
video_url = ""
video = None
if source_mode.startswith("Video-Link"):
    video_url = st.text_input("Video-Link einfügen", placeholder="https://www.youtube.com/watch?v=…")
    st.caption("Verarbeite nur Videos, die dir gehören oder für die du eine Erlaubnis hast. Links funktionieren abhängig von Quelle und Hosting.")
else:
    video = st.file_uploader("Video auswählen", type=["mp4", "mov", "mkv", "webm", "avi"])
chat = st.file_uploader("Optional: Chat-Log als CSV (timestamp, message)", type=["csv"])
st.markdown('<p class="small-muted">Dateien werden während der Verarbeitung temporär gespeichert und danach gelöscht.</p>', unsafe_allow_html=True)

now = time.monotonic()
last_run = st.session_state.get("last_run_monotonic", 0.0)
cooldown_active = now - last_run < COOLDOWN_SECONDS
st.markdown("### 🧠 2 · Highlight-Erkennung")
st.write("Die Free Edition kombiniert Audio-Lautstärke-Spitzen und optionale Chat-Reaktionen. Das ist eine heuristische Erkennung, kein trainiertes KI-Modell.")
run = st.button("🚀 Highlights finden & Clips schneiden", type="primary", use_container_width=True, disabled=(not video_url.strip() if source_mode.startswith("Video-Link") else video is None) or cooldown_active)
if cooldown_active:
    st.caption("Bitte warte kurz, bevor du einen weiteren Verarbeitungslauf startest.")

def run_checked(command, *, timeout, text=True):
    """Run fixed argument lists without a shell; sanitize errors for end users."""
    return subprocess.run(command, capture_output=True, text=text, check=True, timeout=timeout)

def probe_video(path):
    try:
        result = run_checked([
            "ffprobe", "-v", "error", "-show_entries",
            "format=duration:stream=codec_type,width,height", "-of", "json", path
        ], timeout=30)
        data = json.loads(result.stdout)
        duration = float(data.get("format", {}).get("duration", "nan"))
    except (subprocess.CalledProcessError, subprocess.TimeoutExpired, ValueError, TypeError, json.JSONDecodeError):
        raise ValueError("Die Videodatei ist beschädigt oder ihre Dauer konnte nicht gelesen werden.")
    if not math.isfinite(duration) or duration <= 0:
        raise ValueError("Die Videodatei hat eine ungültige Dauer.")
    streams = data.get("streams", [])
    if not any(s.get("codec_type") == "video" for s in streams):
        raise ValueError("Die Datei enthält keine erkannte Videospur.")
    return duration

def audio_bucket_scores(path, total, bucket_seconds=AUDIO_BUCKET_SECONDS):
    """Decode audio to low-rate mono PCM and calculate RMS per time bucket."""
    command = [
        "ffmpeg", "-v", "error", "-nostdin", "-i", path, "-vn",
        "-ac", "1", "-ar", str(AUDIO_SAMPLE_RATE), "-f", "s16le", "pipe:1"
    ]
    expected_bytes = int(total * AUDIO_SAMPLE_RATE * 2) + AUDIO_SAMPLE_RATE * 2
    try:
        proc = subprocess.run(command, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                              timeout=PROCESS_TIMEOUT_SECONDS, check=True)
    except subprocess.TimeoutExpired:
        raise ValueError("Die Audioanalyse hat das Zeitlimit überschritten.")
    except subprocess.CalledProcessError:
        raise ValueError("Die Audiospur konnte nicht analysiert werden.")
    if len(proc.stdout) > expected_bytes:
        raise ValueError("Die Audiospur lieferte unerwartet viele Daten.")
    samples = array.array("h")
    samples.frombytes(proc.stdout)
    if os.sys.byteorder != "little":
        samples.byteswap()
    samples_per_bucket = AUDIO_SAMPLE_RATE * bucket_seconds
    buckets = max(1, math.ceil(total / bucket_seconds))
    db_values = []
    for bucket in range(buckets):
        left = bucket * samples_per_bucket
        right = min(len(samples), left + samples_per_bucket)
        segment = samples[left:right]
        if not segment:
            db_values.append(MIN_AUDIO_DB)
            continue
        sum_sq = sum(int(value) * int(value) for value in segment)
        rms = math.sqrt(sum_sq / len(segment)) / 32768.0
        db = 20.0 * math.log10(max(rms, 1e-6))
        db_values.append(max(MIN_AUDIO_DB, min(0.0, db)))
    return db_values

def candidate_scores(total, path, chat_df=None):
    audio_values = audio_bucket_scores(path, total)
    chat_scores = {}
    if chat_df is not None and {"timestamp", "message"}.issubset(chat_df.columns):
        df = chat_df[["timestamp", "message"]].copy()
        df["timestamp"] = pd.to_numeric(df["timestamp"], errors="coerce")
        df = df.dropna(subset=["timestamp"])
        df = df[(df["timestamp"] >= 0) & (df["timestamp"] < total)]
        reactions = ["lol", "lmao", "haha", "😂", "💀", "wtf", "omg", "bruh", "🤣", "😭", "hahaha", "gg"]
        if not df.empty:
            df["message"] = df["message"].fillna("").astype(str).str.slice(0, 500)
            df["bucket"] = (df["timestamp"] // AUDIO_BUCKET_SECONDS).astype(int)
            df["reaction"] = df["message"].str.lower().apply(
                lambda m: sum(1 for word in reactions if word in m)
            )
            grouped = df.groupby("bucket").agg(messages=("message", "count"), reaction=("reaction", "sum"))
            for bucket, row in grouped.iterrows():
                chat_scores[int(bucket)] = float(row["messages"] + 2 * row["reaction"])

    rows = []
    for bucket, loud in enumerate(audio_values):
        start = bucket * AUDIO_BUCKET_SECONDS
        audio_score = max(0.0, min(1.0, (loud + 45) / 33))
        chat_value = chat_scores.get(bucket, 0.0)
        rows.append({"bucket": bucket, "start": start, "audio_db": loud,
                     "chat_score": chat_value, "audio_score": audio_score})
    scores = pd.DataFrame(rows)
    if scores.empty:
        return scores
    chat_max = float(scores["chat_score"].max()) or 1.0
    scores["chat_norm"] = scores["chat_score"] / chat_max
    scores["score"] = 0.62 * scores["audio_score"] + 0.38 * scores["chat_norm"]
    baseline = scores["audio_score"].rolling(3, min_periods=1).mean()
    scores["score"] += (scores["audio_score"] - baseline).clip(lower=0) * 0.18
    return scores.sort_values("score", ascending=False)

def select_starts(scores, total, length, count, lead, gap):
    if scores.empty:
        return []
    chosen = []
    effective_length = min(length, total)
    for _, row in scores.iterrows():
        center = float(row["start"]) + AUDIO_BUCKET_SECONDS / 2
        start = max(0.0, center - lead)
        start = min(start, max(0.0, total - effective_length))
        if all(abs(start - existing) >= gap for existing in chosen):
            chosen.append(start)
        if len(chosen) >= count:
            break
    return sorted(chosen)

def cut(path, output_path, start, length, vertical):
    # 720p output is a more conservative default for browser-based free hosting.
    video_filter = ("scale=720:1280:force_original_aspect_ratio=increase,crop=720:1280"
                    if vertical else "scale=1280:-2")
    command = [
        "ffmpeg", "-y", "-v", "error", "-nostdin", "-ss", str(start), "-i", path,
        "-t", str(length), "-vf", video_filter,
        "-c:v", "libx264", "-preset", "veryfast", "-crf", "26",
        "-c:a", "aac", "-b:a", "96k", "-movflags", "+faststart", output_path
    ]
    try:
        run_checked(command, timeout=PROCESS_TIMEOUT_SECONDS)
    except subprocess.TimeoutExpired:
        raise ValueError("Das Schneiden eines Clips hat das Zeitlimit überschritten.")
    except subprocess.CalledProcessError:
        raise ValueError("Ein Clip konnte nicht erstellt werden.")

if run:
    st.session_state["last_run_monotonic"] = time.monotonic()
    if source_mode.startswith("Video-Link") and not video_url.strip():
        st.error("Bitte füge einen Video-Link ein.")
        st.stop()
    if not source_mode.startswith("Video-Link") and video is None:
        st.error("Bitte wähle zuerst eine Video-Datei aus.")
        st.stop()
    if video is not None and video.size > MAX_VIDEO_MB * 1024 * 1024:
        st.error(f"Das Video ist zu groß. Erlaubt sind höchstens {MAX_VIDEO_MB} MB.")
        st.stop()
    if chat is not None and chat.size > MAX_CHAT_MB * 1024 * 1024:
        st.error(f"Die CSV-Datei ist zu groß. Erlaubt sind höchstens {MAX_CHAT_MB} MB.")
        st.stop()

    work = tempfile.mkdtemp(prefix="streamclip_free_")
    source = os.path.join(work, "source_video")
    try:
        if source_mode.startswith("Video-Link"):
            # yt-dlp handles extraction from supported providers. Never use a shell.
            if not video_url.lower().startswith(("https://", "http://")):
                st.error("Der Link muss mit http:// oder https:// beginnen.")
                st.stop()
            download_dir = os.path.join(work, "download")
            os.makedirs(download_dir, exist_ok=True)
            with st.status("🔗 Video-Link wird geladen…", expanded=True) as download_status:
                command = [
                    sys.executable, "-m", "yt_dlp",
                    "--no-playlist",
                    "--max-filesize", f"{MAX_VIDEO_MB}M",
                    "--match-filter", f"duration <= {MAX_VIDEO_SECONDS}",
                    "--extractor-retries", "3",
                    "--fragment-retries", "3",
                    "--retries", "3",
                    "--socket-timeout", "25",
                    "--merge-output-format", "mp4",
                    "-f", "bv*+ba/b",
                    "-o", os.path.join(download_dir, "source.%(ext)s"),
                    video_url
                ]
                try:
                    run_checked(command, timeout=PROCESS_TIMEOUT_SECONDS)
                except subprocess.TimeoutExpired:
                    st.error("Das Laden des Videos hat zu lange gedauert.")
                    st.stop()
                except subprocess.CalledProcessError:
                    st.error("YouTube konnte das Video nicht bereitstellen. Es kann privat, alters-/regionbeschränkt, zu groß oder von YouTube für automatisierte Abrufe blockiert sein. Versuche einen öffentlichen Link zu einem Video, für das du die Nutzungsrechte hast; alternativ lade die Videodatei direkt hoch.")
                    st.stop()
                downloaded = list(Path(download_dir).glob("source.*"))
                if not downloaded:
                    st.error("Es wurde keine Videodatei gefunden.")
                    st.stop()
                shutil.copyfile(str(downloaded[0]), source)
                download_status.update(label="✅ Video-Link geladen", state="complete")
        else:
            with open(source, "wb") as target:
                target.write(video.getbuffer())
        total = probe_video(source)
        if total > MAX_VIDEO_SECONDS:
            st.error("Das Video ist länger als erlaubt (maximal 30 Minuten).")
            st.stop()

        chat_df = None
        if chat is not None:
            try:
                chat_df = pd.read_csv(chat, nrows=MAX_CHAT_ROWS + 1, usecols=lambda c: c in {"timestamp", "message"})
            except Exception:
                st.error("Die CSV-Datei konnte nicht gelesen werden. Bitte prüfe das Format.")
                st.stop()
            if len(chat_df) > MAX_CHAT_ROWS:
                st.error(f"Die CSV-Datei enthält zu viele Zeilen (maximal {MAX_CHAT_ROWS:,}).")
                st.stop()
            if not {"timestamp", "message"}.issubset(chat_df.columns):
                st.error("Die CSV braucht die Spalten timestamp und message.")
                st.stop()

        with st.status("🎧 Audio & Chat werden analysiert…", expanded=True) as status:
            scores = candidate_scores(total, source, chat_df)
            status.update(label="✂️ Beste Momente werden ausgeschnitten…", state="running")
            starts = select_starts(scores, total, clip_len, clip_count, add_lead, min_gap)
            outputs = []
            vertical = mode.startswith("Vertical")
            for index, start in enumerate(starts, 1):
                length = min(clip_len, total - start)
                output_path = os.path.join(work, f"streamclip_{index:02d}.mp4")
                cut(source, output_path, start, length, vertical)
                nearest_index = (scores["start"] - start).abs().idxmin()
                score = float(scores.loc[nearest_index, "score"])
                outputs.append((output_path, start, score))
            status.update(label="✅ Clips fertig!", state="complete")

        if not outputs:
            st.warning("Es konnten keine Clips ausgewählt werden. Prüfe, ob das Video eine verwertbare Audiospur enthält.")
        else:
            st.markdown("### 🎞️ Deine Clips")
            c1, c2, c3 = st.columns(3)
            c1.metric("Clips erstellt", len(outputs))
            c2.metric("Stream-Länge", f"{int(total // 60)} min")
            c3.metric("Format", "9:16" if vertical else "Querformat")
            for index, (output_path, start, score) in enumerate(outputs, 1):
                with st.container(border=True):
                    st.markdown(f"**Clip {index} · {int(start // 60):02d}:{int(start % 60):02d} · Highlight-Score {score:.2f}**")
                    st.video(output_path)
                    with open(output_path, "rb") as file_obj:
                        st.download_button(f"⬇️ Clip {index} herunterladen", file_obj.read(),
                                          Path(output_path).name, "video/mp4", key=f"download_{index}")
            zip_buffer = io.BytesIO()
            with zipfile.ZipFile(zip_buffer, "w", zipfile.ZIP_DEFLATED) as archive:
                for output_path, _, _ in outputs:
                    archive.write(output_path, Path(output_path).name)
            st.download_button("📦 ALLE CLIPS ALS ZIP", zip_buffer.getvalue(),
                              "streamclip_ai_clips.zip", "application/zip", use_container_width=True)
            with st.expander("📊 Analyse-Score ansehen"):
                st.dataframe(scores[["start", "audio_db", "chat_score", "score"]].head(20), use_container_width=True)
            st.info("Die Free Edition erkennt Peaks heuristisch (Lautstärke + Chat), nicht durch ein trainiertes KI-Modell. Social-Media-Posting und KI-Untertitel sind noch nicht integriert.")
    except FileNotFoundError:
        st.error("FFmpeg/ffprobe ist nicht installiert. Bitte prüfe die Hosting-Konfiguration.")
    except ValueError as error:
        st.error(str(error))
    except Exception:
        st.error("Ein unerwarteter Fehler ist aufgetreten. Bitte versuche es erneut.")
    finally:
        shutil.rmtree(work, ignore_errors=True)

st.divider()
with st.expander("ℹ️ Was kann die Free Edition?"):
    st.markdown("""
    - Video-Upload und Highlight-Suche auf Basis von Audio-Lautstärke-Spitzen
    - Optional Chat-Log-Auswertung für Reaktionsaktivität
    - Automatischer Schnitt in 9:16 oder Querformat
    - Clip-Vorschau, einzelne Downloads und ZIP-Export
    - Keine API-Schlüssel, keine Zahlung
    - **Nicht enthalten:** Stream-URL-Abgriff, echte multimodale KI, automatische Untertitel, direkte TikTok/Instagram/YouTube-Veröffentlichung, Konten oder Abrechnung
    """)
