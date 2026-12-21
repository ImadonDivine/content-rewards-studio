---
title: Content Rewards Clipping Studio
emoji: 🎬
colorFrom: green
colorTo: gray
sdk: docker
app_port: 7860
pinned: false
---

# Content Rewards Clipping Studio

Mobile-first installable Progressive Web App (PWA) for discovering high-acceptance Content Rewards TikTok clipping campaigns, extracting campaign rules and winning tags, and rendering compliant `1080×1920` captioned clips in a single tap.

## Features
- **Acceptance-Weighted ROI Finder**: Scores active TikTok campaigns on acceptance likelihood, payout rate, budget runway, and competition — optimized for new TikTok accounts.
- **Campaign Rules & Brief Extractor**: Displays allowed formats (`Clipping`, `UGC`, etc.), creator roles, extracted creative talking points, private brief gate status, and proven `@mentions` / `#hashtags` mined from top-performing clips.
- **1-Click 9:16 Auto-Clipper**: Discovers verified cloud-importable MP4 footage (filtering out audio-only TikTok photo slideshows), transcribes speech with `faster-whisper` (`tiny.en`), selects the highest-retention moment, auto-frames vertical/landscape video, burns safe-zone dynamic word captions + 2-second hook banner, renders `1080×1920` H.264/AAC MP4 via FFmpeg, and runs a 9-point compliance audit.
- **Phone-First PWA & Share-to-TikTok**: Responsive `390px` mobile cards, sticky Studio tabs (`⚡ 1-Click Clip` · `Rules & Brief` · `Export & Share`), fixed bottom navigation, and native Web Share Sheet export that copies the compliant caption and shares the rendered MP4 straight to TikTok.

## Install on Your Phone (Android & iPhone)
Open the Space's direct `https://<your-space>.hf.space` URL on your phone:
- **Android (Chrome)**: Tap **Install App** (or Chrome menu → *Install app / Add to Home screen*).
- **iPhone (Safari)**: Tap the **Share** icon → **Add to Home Screen**.

## Run Locally with Docker
```bash
docker build -t cr-clipping-studio:hfspace .
docker run --rm --user 1000:1000 -p 7860:7860 cr-clipping-studio:hfspace
```
Open `http://127.0.0.1:7860`.
