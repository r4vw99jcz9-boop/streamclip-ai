# StreamClip AI — Free Edition

A Streamlit MVP that finds candidate highlights using audio loudness peaks and optional chat activity, then cuts clips with FFmpeg.

## Run locally

1. Install Python 3.10+ and FFmpeg (including `ffprobe`).
2. Install Python dependencies:
   ```bash
   pip install -r requirements.txt
   ```
3. Start:
   ```bash
   streamlit run app.py
   ```

## Input formats

- Video: MP4, MOV, MKV, WEBM, AVI; max 200 MB and 30 minutes.
- Optional CSV chat file with columns `timestamp` (seconds) and `message`; max 10 MB / 100,000 rows.

## Security / deployment checklist

- This application is an MVP. The in-session cooldown is **not** platform-wide rate limiting.
- Before public deployment, add authentication or a usage gate, server-wide concurrency limits, CPU/RAM quotas, and reverse-proxy upload/body-size limits.
- Configure Streamlit's `server.maxUploadSize` to 200 MB (or less) in deployment; enforce limits at the proxy too.
- Run the app as a non-root user in an isolated container. Keep FFmpeg and OS packages patched.
- Use HTTPS, do not expose internal logs or exception traces, and configure temporary storage with a quota.
- Uploaded videos and chat logs can contain personal data. Publish a privacy notice, specify retention/deletion practices, and ensure the uploader has permission to process them.
- No API keys or credentials are required by this MVP. Do not commit secrets if future features add them.
- Public GitHub source does not itself make the app publicly runnable; deploy it to a hosting service separately.

## Scope

The highlight detector is heuristic (audio loudness + chat reaction counts), not a trained multimodal AI. There is no stream URL extraction, caption generation, social publishing, accounts, or billing.


## Video-Link support (limited)
The app accepts links through yt-dlp for sources it can process. Use only videos you own or have permission to edit. Provider access may fail; direct upload remains available. Maximum source size is 200 MB and duration is 30 minutes.
