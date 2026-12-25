import streamlit as st
import pandas as pd
import subprocess
import tempfile
import os
import zipfile
import io
import math
import shutil
import time
import re
import array
from pathlib import Path

# ----------------------------- Security limits -----------------------------
MAX_VIDEO_MB = 200
MAX_CHAT_MB = 10
MAX_VIDEO_SECONDS = 30 * 60
MAX_CHAT_ROWS = 100_000
MAX_CLIPS_PER_RUN = 10
PROCESS_TIMEOUT_SECONDS = 600
MIN_AUDIO_DB = -60.0

st.set_page_config(page_title="StreamClip AI • Free", page_icon="⚡", layout="wide")
st.markdown("""
<style>
.block-container {padding-top: 1.6rem; max-width: 1150px;}
.hero {padding: 1.3rem 1.5rem; border-radius: 20px; background: linear-gradient(120deg,#17152b,#24204a 55%,#111827); border:1px solid #39345d;}
.hero h1 {margin:0; color:#f8fafc; font-size:2.4rem;}
.hero p {margin:.45rem 0 0; color:#c4b5fd;}
.metric-card {padding:1rem; border:1px solid #34364a; border-radius:16px; background:#151823;}
.small-muted {color:#94a3b8; font-size:.88rem;}
</style>
""", unsafe_allow_html=True)

st.markdown('<div class="hero"><h1>⚡ StreamClip AI</h1><p>Free Edition · Highlight Finder · Auto Cutter · Vertical Shorts</p></div>', unsafe_allow_html=True)
st.write("")
with st.sidebar:
    st.header("🎛️ Clip Einstellungen")
    clip_len = st.slider("Clip-Länge", 15, 60, 30, 5)
    clip_count = st.slider("Anzahl Highlights", 1, MAX_CLIPS_PER_RUN, 5)
    mode = st.selectbox("Ausgabeformat", ["Vertical 9:16 (Shorts/Reels/TikTok)", "Original / Querformat"])
    add_lead = st.slider("Vorlauf vor Highlight (Sekunden)", 0, 20, 8)
    min_gap = st.slider("Mindestabstand zwischen Clips (Sekunden)", 10, 180, 45, 5)
    st.caption(f"Free Edition · Upload max. {MAX_VIDEO_MB} MB · Videolänge max. 30 Minuten.")

st.markdown("### 📥 1 · Stream-Aufnahme hinzufügen")
video = st.file_uploader("Video auswählen", type=["mp4", "mov", "mkv", "webm", "avi"])
chat = st.file_uploader("Optional: Chat-Log als CSV (timestamp, message)", type=["csv"])
st.markdown('<p class="small-muted">Nutze nur Inhalte, für die du Rechte oder die Erlaubnis zur Bearbeitung hast.</p>', unsafe_allow_html=True)

# Lightweight per-session cooldown; does not replace platform-wide rate limiting/authentication.
now = time.monotonic()
last_run = st.session_state.get("last_run_monotonic", 0.0)
cooldown_active = now - last_run < 15
st.markdown("### 🧠 2 · Highlight-Erkennung")
st.write("Die kostenlose Version kombiniert Chat-Reaktionen und Audio-Lautstärke-Spitzen. Ohne Chat-Datei nutzt sie Audio-Spitzen.")
run = st.button(
    "🚀 Highlights finden & Clips schneiden",
    type="primary",
    use_container_width=True,
    disabled=video is None or cooldown_active
)
if cooldown_active:
    st.caption("Bitte warte kurz, bevor du einen weiteren Verarbeitungslauf startest.")

def run_checked(command, *, timeout, text=True):
    """Run a fixed-argument subprocess without a shell; hide detailed stderr from visitors."""
    return subprocess.run(
        command, capture_output=True, text=text, check=True, timeout=timeout
    )

def duration_of(path):
    r = run_checked([
        "ffprobe", "-v", "error", "-show_entries", "format=duration",
        "-of", "default=noprint_wrappers=1:nokey=1", path
    ], timeout=30)
    raw = r.stdout.strip()
    try:
        duration = float(raw)
    except (ValueError, TypeError):
        raise ValueError("Die Videodauer konnte nicht gelesen werden.")
    if not math.isfinite(duration) or duration <= 0:
        raise ValueError("Die Videodatei hat eine ungültige Dauer.")
    return duration

def audio_bucket_scores(path, total, bucket_seconds=5):
    """Decode audio once to low-rate mono PCM and calculate RMS per bucket."""
    command = [
        "ffmpeg", "-v", "error", "-nostdin", "-i", path, "-vn",
        "-ac", "1", "-ar", "8000", "-f", "s16le", "pipe:1"
    ]
    try:
        proc = subprocess.run(
            command, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
            timeout=PROCESS_TIMEOUT_SECONDS, check=True
        )
    except subprocess.TimeoutExpired:
        raise ValueError("Die Audioanalyse hat das Zeitlimit überschritten.")
    except subprocess.CalledProcessError:
        raise ValueError("Die Audiospur konnte nicht analysiert werden.")

    samples = array.array("h")
    samples.frombytes(proc.stdout)
    samples_per_bucket = 8000 * bucket_seconds
    buckets = max(1, math.ceil(total / bucket_seconds))
    db_values = []
    for bucket in range(buckets):
        left = bucket * samples_per_bucket
        right = min(len(samples), left + samples_per_bucket)
        segment = samples[left:right]
        if not segment:
            db_values.append(MIN_AUDIO_DB)
            continue
        # RMS with numeric stability; normalized to signed 16-bit full scale.
        sum_sq = sum(int(value) * int(value) for value in segment)
        rms = math.sqrt(sum_sq / len(segment)) / 32768.0
        db = 20.0 * math.log10(max(rms, 1e-6))
        db_values.append(max(MIN_AUDIO_DB, min(0.0, db)))
    return db_values

def candidate_scores(total, path, chat_df=None):
    bucket_seconds = 5
    audio_values = audio_bucket_scores(path, total, bucket_seconds)
    chat_scores = {}
    if chat_df is not None and {"timestamp", "message"}.issubset(chat_df.columns):
        df = chat_df[["timestamp", "message"]].copy()
        df["timestamp"] = pd.to_numeric(df["timestamp"], errors="coerce")
        df = df.dropna(subset=["timestamp"])
        df = df[(df["timestamp"] >= 0) & (df["timestamp"] < total)]
        reactions = ["lol", "lmao", "haha", "😂", "💀", "wtf", "omg", "bruh", "🤣", "😭", "hahaha", "gg"]
        if not df.empty:
            # Limit text inspected per message to reduce processing overhead.
            df["message"] = df["message"].astype(str).str.slice(0, 1000)
            df["bucket"] = (df["timestamp"] // bucket_seconds).astype(int)
            df["reaction"] = df["message"].str.lower().apply(
                lambda m: sum(1 for word in reactions if word in m)
            )
            grouped = df.groupby("bucket").agg(messages=("message", "count"), reaction=("reaction", "sum"))
            for bucket, row in grouped.iterrows():
                chat_scores[int(bucket)] = float(row["messages"] + 2 * row["reaction"])

    rows = []
    for bucket, loud in enumerate(audio_values):
        start = bucket * bucket_seconds
        audio_score = max(0.0, min(1.0, (loud + 45) / 33))
        chat_value = chat_scores.get(bucket, 0.0)
        rows.append({
            "bucket": bucket, "start": start, "audio_db": loud,
            "chat_score": chat_value, "audio_score": audio_score
        })
    df = pd.DataFrame(rows)
    if df.empty:
        return df
    chat_max = float(df["chat_score"].max()) or 1.0
    df["chat_norm"] = df["chat_score"] / chat_max
    df["score"] = 0.62 * df["audio_score"] + 0.38 * df["chat_norm"]
    df["score"] += (
        df["audio_score"] - df["audio_score"].rolling(3, min_periods=1).mean()
    ).clip(lower=0) * 0.18
    return df.sort_values("score", ascending=False)

def select_starts(scores, total, length, count, lead, gap):
    chosen = []
    for _, row in scores.iterrows():
        center = float(row["start"]) + 2.5
        start = max(0, center - lead)
        start = min(start, max(0, total - length))
        if all(abs(start - existing) >= gap for existing in chosen):
            chosen.append(start)
        if len(chosen) >= count:
            break
    return sorted(chosen)

def cut(path, output_path, start, length, vertical):
    if vertical:
        video_filter = "scale=1080:1920:force_original_aspect_ratio=increase,crop=1080:1920"
    else:
        video_filter = "scale=1280:-2"
    command = [
        "ffmpeg", "-y", "-v", "error", "-nostdin", "-ss", str(start), "-i", path,
        "-t", str(length), "-vf", video_filter,
        "-c:v", "libx264", "-preset", "veryfast", "-crf", "23",
        "-c:a", "aac", "-b:a", "128k", "-movflags", "+faststart", output_path
    ]
    try:
        run_checked(command, timeout=PROCESS_TIMEOUT_SECONDS)
    except subprocess.TimeoutExpired:
        raise ValueError("Das Schneiden eines Clips hat das Zeitlimit überschritten.")
    except subprocess.CalledProcessError:
        raise ValueError("Ein Clip konnte nicht erstellt werden.")

if run:
    st.session_state["last_run_monotonic"] = time.monotonic()
    if video is None:
        st.error("Bitte wähle zuerst ein Video aus.")
        st.stop()
    if video.size > MAX_VIDEO_MB * 1024 * 1024:
        st.error(f"Das Video ist zu groß. Erlaubt sind höchstens {MAX_VIDEO_MB} MB.")
        st.stop()
    if chat is not None and chat.size > MAX_CHAT_MB * 1024 * 1024:
        st.error(f"Die CSV-Datei ist zu groß. Erlaubt sind höchstens {MAX_CHAT_MB} MB.")
        st.stop()

    # Fixed internal source filename: never use the client-supplied filename as a path.
    work = tempfile.mkdtemp(prefix="streamclip_free_")
    source = os.path.join(work, "source_video")
    try:
        with open(source, "wb") as target:
            target.write(video.getbuffer())

        total = duration_of(source)
        if total > MAX_VIDEO_SECONDS:
            st.error("Das Video ist länger als erlaubt (maximal 30 Minuten).")
            st.stop()

        chat_df = None
        if chat is not None:
            try:
                chat_df = pd.read_csv(chat, nrows=MAX_CHAT_ROWS + 1)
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

        st.markdown("### 🎞️ Deine Clips")
        col1, col2, col3 = st.columns(3)
        col1.metric("Clips erstellt", len(outputs))
        col2.metric("Stream-Länge", f"{int(total // 60)} min")
        col3.metric("Format", "9:16" if vertical else "Querformat")
        for index, (output_path, start, score) in enumerate(outputs, 1):
            with st.container(border=True):
                st.markdown(f"**Clip {index} · {int(start // 60):02d}:{int(start % 60):02d} · Highlight-Score {score:.2f}**")
                st.video(output_path)
                with open(output_path, "rb") as file_obj:
                    st.download_button(
                        f"⬇️ Clip {index} herunterladen", file_obj.read(),
                        Path(output_path).name, "video/mp4", key=f"download_{index}"
                    )
        zip_buffer = io.BytesIO()
        with zipfile.ZipFile(zip_buffer, "w", zipfile.ZIP_DEFLATED) as archive:
            for output_path, _, _ in outputs:
                archive.write(output_path, Path(output_path).name)
        st.download_button(
            "📦 ALLE CLIPS ALS ZIP", zip_buffer.getvalue(),
            "streamclip_ai_clips.zip", "application/zip",
            use_container_width=True
        )
        with st.expander("📊 Analyse-Score ansehen"):
            st.dataframe(scores[["start", "audio_db", "chat_score", "score"]].head(20), use_container_width=True)
        st.info("Diese kostenlose MVP erkennt Peaks heuristisch (Lautstärke + Chat), nicht durch ein voll trainiertes KI-Modell. Social-Media-Posting und KI-Untertitel sind noch nicht integriert.")
    except FileNotFoundError:
        st.error("FFmpeg/ffprobe ist nicht installiert. Bitte prüfe die Hosting-Konfiguration.")
    except ValueError as error:
        # Only display deliberately sanitized validation/processing messages.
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
