# Style Bible — 24-Hour Viral Finance Documentary

The single source of truth for how every daily Short looks, sounds and reads.
The renderer (`scripts/3_edit_and_render.py`) and writer (`scripts/engine_runner.py`) implement these rules.

## 1. Format
| Spec | Value |
|---|---|
| Canvas | 1080 × 1920, 9:16, 30 fps, H.264 High, yuv420p, AAC 192k |
| Length | 45–58 s (voice ≤ 57.5 s + 0.8 s tail hold) |
| Script | 120–135 words, **hard cap 850 characters** (checked before any TTS call) |
| Language | Conversational Hinglish in Roman script, addressed to "aap" |

## 2. Palette — "Dark Evidence Board"
| Role | Hex | Use |
|---|---|---|
| Board | `#0B0D10` | Background, with a subtle 54 px grid (major line every 4th cell) + vignette |
| Type | `#F5F5F7` | All neutral text |
| Gold | `#F5B041` | Money, numbers, ₹, %, gains, "EXHIBIT" labels, progress bar |
| Crimson Pink | `#FF3B6B` | Scams, frauds, losses, crashes, "BREAKING" / "THE TWIST" |
| Muted | `#8A919E` | Labels, sources, metadata |
| Panel | `#14181E` | Chart / contrast panels |

Colour is meaning: a gold word is always money; a pink word is always danger. Never decorate with them.

## 3. Typography
* Display / hook / captions: **Segoe UI Black** (fallback Segoe UI Bold → Arial Bold → DejaVu Sans Bold)
* Labels / case-file header: **Consolas Bold** (monospace = "evidence log" feel)
* Newspaper clippings: **Georgia Bold** on off-white paper `#ECE9E0`

## 4. Retention structure (4 beats)
| Time | Beat | Rule | Visual |
|---|---|---|---|
| 0–3 s | **Shock / paradox hook** | 6–12 words, no greeting | 3-word hook, **1.15× punch-in** (1.12× in 0.35 s, creep to 1.15×), BREAKING stamp, bass drop |
| 3–12 s | **Curiosity open loop** | Ask the burning question, promise the answer at the END | Question cards, "JAWAB → END MEIN" tag |
| 12–48 s | **3-step escalating evidence** | Each step anchored in a real headline; step 3 most shocking | New card every **2.5 s** (visual reset), each with a **1.07× Ken Burns** push-in + whoosh |
| 48–58 s | **Payoff twist** | Close the loop + one practical action. **No like/subscribe/follow** | "THE TWIST" tag, checklist, bass drop |

## 5. Evidence cards
`stat` (giant gold/pink figure with glow) · `chart` (matplotlib bars, real numbers only) · `headline` (pinned newspaper clipping) ·
`contrast` (gold vs pink panels with VS) · `question` · `checklist` · `quote`.
Every card carries a beat tag pill and the header `● CASE FILE · DATE` / `EXHIBIT nn/NN`.

**Fact rule:** figures only from the day's headlines or long-established public data. Never invent statistics. No numbers → use headline / question / quote cards instead.

## 6. Captions (burned in)
* Bold uppercase, 2–3 words per chunk (≤ 16 chars), 76 px (auto-shrinks to fit 860 px).
* Dark pill backing `rgba(6,7,10,.78)`, 28 px radius.
* **Safe zone:** pill bottom edge sits at **y = H − 440 = 1480 px** — the bottom 440 px is reserved for Reels/Shorts UI.
* Content is centred at x = 520 (20 px left of centre) to clear the right-side action-button column.
* Gold/pink keyword colours always on; the active word gets an underline bar; 4-frame pop-in per chunk.
* Never two identical consecutive captions; no duplicate consecutive frames (progress bar + continuous zoom guarantee motion).

## 7. Sound
* Voice normalised to −16 dBFS RMS (ElevenLabs `eleven_flash_v2_5` → fallback edge-tts `en-IN-PrabhatNeural`).
* Ambient tension bed at **−24 dBFS RMS** (55 Hz drone + fifth, filtered noise, heartbeat tick).
* Whoosh (−13 dB) on every card cut; bass drop on the hook and on the payoff.
* Soft-knee limiter at −1.4 dBFS.

## 8. Packaging
* **3 YouTube Shorts titles**, each < 55 characters, curiosity-driven, no false claims.
* **Instagram/FB caption:** 1-line scroll-stopper → 3 bullet takeaways → polarizing 1-word comment trigger.
* **Exactly 6 hashtags.**
* **Cover:** 1080×1920 JPG, 3-word shock hook stacked huge with black stroke, gold/pink glow, EXPOSED stamp, all text above the 440 px bottom zone.

## 9. Self-QC (automatic)
Frames at 00:01, 00:15, 00:35, 00:52 → `qc_frames/`. Checks: 1080×1920 H.264, audio present, |video − audio| ≤ 0.15 s,
duration matches timeline, zero duplicate consecutive frames, every QC frame non-blank and distinct.
On failure: re-mux audio (sync issues) or re-render (frame issues), up to 3 attempts.
