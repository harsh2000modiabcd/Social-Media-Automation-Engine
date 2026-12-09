# 24-Hour Viral Finance Documentary Studio

Double-click **`start_app.bat`** → the studio opens in your browser (http://localhost:8000, or the next free port if 8000 is taken).

## Daily use
| Button | What it does | TTS credits |
|---|---|---|
| ⚡ **1-Click Auto Generate & Render** | News → viral scoring → Hinglish script → voice → edit → cover → QC → Telegram | yes |
| ✎ **Draft Script First** | News → script, titles, caption, hashtags only. Edit in the browser. | **none** |
| ✓ **Approve & Render Video** | Voices + renders your edited draft | yes (cached if the script is unchanged) |
| 9:00 AM toggle (header) | Auto-runs daily at 9:00 IST while the studio is open; skips if today's video exists | — |
| ⚙ Settings | Saves API keys to `.env`; optional Windows task `FinanceDocDaily9AM` runs even when the studio is closed | — |

## Output — `output/YYYY-MM-DD/`
`final_short.mp4` · `cover.jpg` · `metadata.md` (3 titles, caption, 6 hashtags, script) · `caption.txt` · `script.json` ·
`voiceover.mp3` · `qc_frames/*.jpg` · `qc_report.json` · `run.log`

## Keys (all optional)
* `GEMINI_API_KEY`: AI viral scoring + scripts. Without it, an offline template writer is used.
* `ELEVENLABS_API_KEY` / `ELEVENLABS_VOICE_ID`: premium voice. Without them, or when quota runs out, free edge-tts is used.
* `TELEGRAM_BOT_TOKEN` + `TELEGRAM_CHAT_ID`: the finished video + caption are sent to Telegram.

## Pipeline (for reference)
`scripts/1_fetch_trends.py` → `scripts/engine_runner.py` → `scripts/2_generate_assets.py` → `scripts/3_edit_and_render.py`,
orchestrated by `scripts/pipeline.py`. Visual and writing rules: `style_bible.md`.
