# Voice Similarity, Rich Editor & Telegram Premium Userbot Handoff

## 1. Voice Similarity Improvements (`F5-TTS` & `Seed-VC`)
### Why 8s vs 82s happens
- **`F5-TTS`** (spoken TTS) uses zero-shot in-context cloning and works best on **7–12s** single-speaker clips; feeding 80s+ directly degrades attention alignment.
- **`Seed-VC`** (singing/rap covers) extracts a speaker embedding (`CAMPPlus`) and acoustic prompt from `--target`; using a **20–25s** clean multi-intonation reference (`voices/<profile>_singing.wav`) + `diffusion_steps >= 40` preserves vocal timbre and register significantly better than an 8s clip.

### Next-Level True Fine-Tuning (LoRA / Full FT)
For near-100% likeness on Ruslan (or any character with >=2–5 minutes of clean speech):
1. Collect 2–5 minutes of clean 24 kHz mono speech segments (4–12s each) with Whisper transcripts.
2. Fine-tune `Andreevai/f5-tts-russian-emotional` on the RTX 4060 8 GB (gradient checkpointing, batch size 2–4, fp16, ~30–60 min).
3. Point `voices/profiles.json` `"checkpoint"` for that profile to the fine-tuned weights.

## 2. Rich Editor (`[[rich-text]]`) & Telegram Premium Userbot Mode
### Implemented
- **`[[rich-text]]` directive** in `media_tools.py` + `trigger.py`: lets the model send rich-formatted Telegram HTML (`<b>`, `<i>`, `<u>`, `<s>`, `<code>`, `<pre>`, `<blockquote>`, `<blockquote expandable>`, `<tg-spoiler>`, `<a href="...">`, `<tg-emoji emoji-id="...">`) when text formatting, code, or structured posts are requested instead of voice-only.
- **`premium_transport.py`** extended to support:
  - `--html-file` for sending Rich HTML messages from the authorized Telegram Premium account (`~/.local/share/rixed-joke-userbot/premium`),
  - `--video-note` / `--voice` for sending circular video notes and voice messages from the Premium account,
  - `--file` up to 4 GiB (Telegram Premium limit).

### Current production truth (audited 2026-11-28)
- The session named `premium` is currently authorized as the bot account
  `@w_tau_swag_bot`, not as Ruslan's personal Premium account, and Telegram
  reports `premium=False` for it.
- Therefore the `/commands` label must not promise “мой аккаунт” until a real
  user session is authorized and verified. Bot commands/widgets and personal
  account delivery must remain separate transports.
- Implemented guard: `use_userbot` is ignored unless `userbot_verified=1`; the
  menu shows “личный аккаунт не подключён” and refuses activation before that.
- Rich HTML currently needs safe splitting instead of raw `[:4096]` truncation.

### Bot-only mixed mode (selected 2026-11-28)
- All visible replies are sent by the bot. The personal account never impersonates
  the bot and never appears as the sender.
- Bot API 9.4 allows the bot to use custom emoji in its own messages when the bot
  owner has Telegram Premium; no Telethon user session is required for this.
- Long Rich HTML is split into balanced <=3900-visible-character chunks rather
  than truncated at 4096; formatting tags are closed/reopened per chunk.
- The official local Bot API Server 10.1 is active on the VPS; the gateway uses
  loopback and the local worker reaches it through a persistent SSH tunnel.
  The configured safety cap is 1 GB because the current VPS has limited free
  disk, while Telegram's local-server protocol supports up to 2 GB.
- Incoming/outgoing large files are streamed instead of loaded fully into RAM.
- On worker startup, interrupted `processing` tasks are immediately returned to
  the queue instead of hanging for 30 minutes. A personal Premium transport is
  not used.

### Full Account Mode (Sending All Replies as User Account)
To switch the bot completely to the user's Telegram Premium account:
1. Authorize and verify a real user Telethon session using the already configured
   API ID/hash plus phone, OTP, and optional 2FA. Do not send those secrets in chat.
2. Only then enable `"use_userbot": "1"` in settings.
3. Route `send_message`, `send_voice`, and `send_video_note` through `premium_transport.py` (or a persistent Telethon sidecar daemon) so every reply carries Telegram Premium capabilities (custom animated emoji `<tg-emoji>`, 4096+ char captions, 4 GB uploads, and native profile appearance).
