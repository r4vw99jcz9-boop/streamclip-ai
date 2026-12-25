import streamlit as st
import pandas as pd
import subprocess, tempfile, os, zipfile, io, math, shutil
from pathlib import Path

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
    clip_len=st.slider("Clip-Länge", 15, 60, 30, 5)
    clip_count=st.slider("Anzahl Highlights", 1, 15, 5)
    mode=st.selectbox("Ausgabeformat", ["Vertical 9:16 (Shorts/Reels/TikTok)", "Original / Querformat"])
    add_lead=st.slider("Vorlauf vor Highlight (Sekunden)", 0, 20, 8)
    min_gap=st.slider("Mindestabstand zwischen Clips (Sekunden)", 10, 180, 45, 5)
    st.caption("Free Edition: keine API-Keys erforderlich. Verarbeitungsgrenzen hängen vom Hosting ab.")

st.markdown("### 📥 1 · Stream-Aufnahme hinzufügen")
video=st.file_uploader("Video auswählen", type=["mp4","mov","mkv","webm","avi"])
chat=st.file_uploader("Optional: Chat-Log als CSV (timestamp, message)", type=["csv"])
st.markdown('<p class="small-muted">Nutze nur Inhalte, für die du Rechte oder die Erlaubnis zur Bearbeitung hast.</p>', unsafe_allow_html=True)

st.markdown("### 🧠 2 · Highlight-Erkennung")
st.write("Die kostenlose Version kombiniert Chat-Reaktionen und Audio-Lautstärke-Spitzen. Ohne Chat-Datei nutzt sie Audio-Spitzen.")
run=st.button("🚀 Highlights finden & Clips schneiden", type="primary", use_container_width=True, disabled=video is None)

def duration_of(path):
    r=subprocess.run(["ffprobe","-v","error","-show_entries","format=duration","-of","default=noprint_wrappers=1:nokey=1",path],capture_output=True,text=True,check=True)
    return float(r.stdout.strip())

def audio_score(path, start, span=5):
    # Analyze RMS/volume for a short segment using FFmpeg volumedetect; return robust dB score.
    try:
        cmd=["ffmpeg","-ss",str(max(0,start)),"-t",str(span),"-i",path,"-vn","-af","volumedetect","-f","null","-"]
        p=subprocess.run(cmd,capture_output=True,text=True,timeout=45)
        text=p.stderr
        vals=[]
        for line in text.splitlines():
            if "mean_volume:" in line:
                vals.append(float(line.split("mean_volume:")[1].split("dB")[0].strip()))
        return vals[-1] if vals else -60.0
    except Exception:
        return -60.0

def candidate_scores(total, path, chat_df=None):
    # 5-sec windows. Audio loudness is sampled per window. Chat activity/reaction words are added.
    windows=max(1,math.ceil(total/5))
    chat_scores={}
    if chat_df is not None and {"timestamp","message"}.issubset(chat_df.columns):
        df=chat_df.copy()
        df["timestamp"]=pd.to_numeric(df["timestamp"],errors="coerce")
        df=df.dropna(subset=["timestamp"])
        reactions=["lol","lmao","haha","😂","💀","wtf","omg","bruh","🤣","😭","hahaha","gg"]
        if not df.empty:
            df["bucket"]=(df["timestamp"]//5).astype(int)
            df["reaction"]=df["message"].astype(str).str.lower().apply(lambda m: sum(1 for w in reactions if w in m))
            g=df.groupby("bucket").agg(messages=("message","count"),reaction=("reaction","sum"))
            for b,row in g.iterrows():
                chat_scores[int(b)]=float(row["messages"]+2*row["reaction"])
    rows=[]
    for b in range(windows):
        start=b*5
        loud=audio_score(path,start,5)
        # Map loudness to 0..1 relative-ish, audio score saturates above -12dB.
        aud=max(0.0,min(1.0,(loud+45)/33))
        chatv=chat_scores.get(b,0.0)
        rows.append({"bucket":b,"start":start,"audio_db":loud,"chat_score":chatv,"audio_score":aud})
    df=pd.DataFrame(rows)
    if df.empty: return df
    cmax=float(df.chat_score.max()) or 1.0
    df["chat_norm"]=df.chat_score/cmax
    df["score"]=0.62*df.audio_score+0.38*df.chat_norm
    # Add local peak bonus to favor sudden reactions rather than constant loudness.
    df["score"]=df["score"]+(df.audio_score-df.audio_score.rolling(3,min_periods=1).mean()).clip(lower=0)*0.18
    return df.sort_values("score",ascending=False)

def select_starts(scores, total, length, count, lead, gap):
    chosen=[]
    for _,row in scores.iterrows():
        center=float(row["start"])+2.5
        start=max(0,center-lead)
        start=min(start,max(0,total-length))
        if all(abs(start-x)>=gap for x in chosen):
            chosen.append(start)
        if len(chosen)>=count: break
    return sorted(chosen)

def cut(path,out,start,length,vertical):
    if vertical:
        # Fill 9:16 by center crop; avoids letterboxing, but may crop sides.
        vf="scale=1080:1920:force_original_aspect_ratio=increase,crop=1080:1920"
    else:
        vf="scale=1280:-2"
    cmd=["ffmpeg","-y","-ss",str(start),"-i",path,"-t",str(length),"-vf",vf,
         "-c:v","libx264","-preset","veryfast","-crf","23","-c:a","aac","-b:a","128k","-movflags","+faststart",out]
    subprocess.run(cmd,capture_output=True,check=True,timeout=240)

if run:
    work=tempfile.mkdtemp(prefix="streamclip_free_")
    source=os.path.join(work,video.name)
    with open(source,"wb") as f: f.write(video.getbuffer())
    try:
        total=duration_of(source)
        chat_df=None
        if chat:
            chat_df=pd.read_csv(chat)
            if not {"timestamp","message"}.issubset(chat_df.columns):
                st.error("CSV braucht genau mindestens die Spalten timestamp und message.")
                st.stop()
        with st.status("🎧 Audio & Chat werden analysiert…",expanded=True) as status:
            scores=candidate_scores(total,source,chat_df)
            status.update(label="✂️ Beste Momente werden ausgeschnitten…",state="running")
            starts=select_starts(scores,total,clip_len,clip_count,add_lead,min_gap)
            outputs=[]
            vertical=mode.startswith("Vertical")
            for i,start in enumerate(starts,1):
                length=min(clip_len,total-start)
                out=os.path.join(work,f"streamclip_{i:02d}_{int(start)}s.mp4")
                cut(source,out,start,length,vertical)
                outputs.append((out,start,float(scores.iloc[(scores.start-start).abs().argmin()].score)))
            status.update(label="✅ Clips fertig!",state="complete")
        st.markdown("### 🎞️ Deine Clips")
        c1,c2,c3=st.columns(3)
        c1.metric("Clips erstellt",len(outputs))
        c2.metric("Stream-Länge",f"{int(total//60)} min")
        c3.metric("Format","9:16" if vertical else "Querformat")
        for idx,(out,start,score) in enumerate(outputs,1):
            with st.container(border=True):
                st.markdown(f"**Clip {idx} · {int(start//60):02d}:{int(start%60):02d} · Highlight-Score {score:.2f}**")
                st.video(out)
                with open(out,"rb") as f:
                    st.download_button(f"⬇️ Clip {idx} herunterladen",f.read(),Path(out).name,"video/mp4",key=f"dl{idx}")
        zbuf=io.BytesIO()
        with zipfile.ZipFile(zbuf,"w",zipfile.ZIP_DEFLATED) as z:
            for out,_,_ in outputs: z.write(out,Path(out).name)
        st.download_button("📦 ALLE CLIPS ALS ZIP",zbuf.getvalue(),"streamclip_ai_clips.zip","application/zip",use_container_width=True)
        with st.expander("📊 Analyse-Score ansehen"):
            st.dataframe(scores[["start","audio_db","chat_score","score"]].head(20),use_container_width=True)
        st.info("Diese kostenlose MVP erkennt Peaks heuristisch (Lautstärke + Chat), nicht durch ein voll trainiertes KI-Modell. Social-Media-Posting und KI-Untertitel sind noch nicht integriert.")
    except FileNotFoundError:
        st.error("FFmpeg/ffprobe ist nicht installiert. Auf Streamlit Cloud sollte packages.txt FFmpeg bereitstellen.")
    except Exception as e:
        st.error(f"Fehler beim Verarbeiten: {e}")
    finally:
        shutil.rmtree(work,ignore_errors=True)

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
