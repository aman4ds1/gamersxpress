---
title: Apex Compute releases version 0.2.0 of Apex Neural Rendering
description: Apex Compute has released version 0.2.0 of Apex Neural Rendering, adding Super Resolution and Ray Reconstruction to its software.
pubDate: 2027-01-02 21:08:00+00:00
category: pc
tags:
  - apex-compute
  - anr
  - nvidia
  - amd
  - intel
entities:
  - NVIDIA
  - AMD
  - Intel
  - Steam Deck
  - Apex Compute
  - Apex Neural Rendering
  - AI
sources:
  - name: Tom's Hardware
    url: https://tomshardware.com/pc-components/gpus/startups-free-dlss-rival-brings-ai-upscaling-and-ray-reconstruction-to-nvidia-amd-and-intel-gpus-claims-up-to-30-percent-speed-lead-over-nvidia-but-only-at-native-4k
  - name: KitGuru
    url: https://kitguru.net/gaming/joao-silva/apex-compute-releases-anr-0-2-0-with-upscaling-and-frame-generation-for-nvidia-amd-and-intel-gpus/
image: /covers/apex-compute-releases-version-0-2-0-of-apex-neural-rendering.webp
imageAlt: GamersXpress cover image for "Apex Compute releases version 0.2.0 of Apex Neural Rendering" with the PC label.
hero:
  src: /images/apex-compute-releases-version-0-2-0-of-apex-neural-rendering.webp
  alt: GamersXpress illustration for PC coverage
  credit: GamersXpress
  license: Own work
  width: 1200
  height: 675
---
Chip startup Apex Compute has put out version 0.2.0 of Apex Neural Rendering (ANR). The update adds Super Resolution and Ray Reconstruction to the Frame Generation technology ANR already offered. The software serves as a substitute for Nvidia DLSS and works on Nvidia, AMD and Intel graphics processors as well as Apple Silicon chips. Nvidia officially limits DLSS to its own RTX cards.

ANR launched in November 2026 with frame generation alone. By December 30, 2026, it had added the other two features, and by January 1, 2027, it had counterparts to all three features.

ANR can work this way because games that already use DLSS supply the inputs an upscaler requires: a low-resolution image, depth and motion data. ANR takes DLSS's place and uses that same data.

## Installation and hardware

Apex Compute offers three ways to install ANR 0.2.0. A standalone package covers games that already support DLSS. A preconfigured OptiScaler version serves AMD and Intel GPUs, bundling OptiScaler, a free tool that redirects DLSS calls. An add-on is available for existing OptiScaler installations. To install ANR, users run Apex's installer for the game's folder and enable DLSS in the game.

ANR supports Nvidia GeForce GTX 16 and RTX 20 series GPUs and later, Radeon RX 5000 series and later, Intel Arc and [Core Ultra](/news/intel-teases-core-ultra-series-4-processors-ahead-of-ces-2027) graphics, and AMD RDNA-based integrated graphics, which includes the Steam Deck. It runs on Windows 10 and 11, and on Linux and SteamOS via Proton.

## Performance figures

Apex Compute says its upscaler is up to 30% faster than Nvidia's DLSS Super Resolution, with better image quality. The 30% figure timed only the AI pass, not the whole frame, on an RTX 5090 at 4K. The gain comes from DLAA, an Nvidia mode in which the AI smooths edges but does not upscale.

Apex also says ANR Ray Reconstruction covers neural denoising and upscaling in ray-traced and path-traced scenes, and it claims a performance edge of up to 10% over DLSS Ray Reconstruction. These performance figures have yet to be independently verified.

Apex Compute has also released a native C and C++ SDK for developers, alongside nr-record, an open-source capture and comparison tool. ANR ReLight, another technology, is in development.
