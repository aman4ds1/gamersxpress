---
title: Fortnite arrives on linux via proton beta
description: Epic Games brings Fortnite to Linux through a Proton beta using Easy Anti-Cheat for Linux v2, while the Steam Deck is left out.
pubDate: 2026-12-03 06:11:00+00:00
category: gaming-news
tags:
  - fortnite
  - linux
  - proton
  - anti-cheat
  - steam-deck
entities:
  - Epic Games
  - Valve
  - Steam Deck
  - Epic
sources:
  - name: TalkEsport
    url: https://talkesport.com/news/fortnite/fortnite-linux-proton-beta-easy-anti-cheat-v2/
  - name: The Verge
    url: https://theverge.com/tech/1048679/epic-games-fortnite-linux-proton-anti-cheat
image: /covers/fortnite-arrives-on-linux-via-proton-beta.webp
imageAlt: GamersXpress cover image for "Fortnite arrives on linux via proton beta" with the Gaming News label.
hero:
  src: /images/fortnite-arrives-on-linux-via-proton-beta.webp
  alt: Official Fortnite key art from Epic Games, with the Fortnite logo surrounded by the season's characters
  credit: Epic Games (One Piece characters © Eiichiro Oda/Shueisha, Toei Animation)
  license: Official promotional image
  width: 1600
  height: 900
---
## What happened

Epic Games announced on December 2, 2026 that the Windows version of Fortnite runs on Linux through [Valve](/news/valve-cancels-february-2027-steam-next-fest)'s Proton compatibility layer, as a beta. As of that date, Linux players can officially play Fortnite on their PCs.

Installation and startup happen through the Epic Games Launcher, provided the [PC](/news/nier-automata-update-inflates-pc-file-size-to-366gb) satisfies Epic's security conditions. Epic has successfully tested the game on Bazzite, CachyOS, Fedora, Omarchy and Ubuntu with Easy Anti-Cheat for Linux v2, its rebuilt anti-cheat software. Epic thanked the teams behind Bazzite, CachyOS, Fedora, Nobara, Omarchy and Ubuntu for their input on the new anti-cheat. Epic says any Linux distribution that meets the conditions it laid out earlier will be compatible with Fortnite.

## How the anti-cheat works

Epic says Easy Anti-Cheat for Linux v2 does not install or load a kernel module. It depends on protections that the mainline Linux kernel already includes, combined with Epic's eBPF logic and an anti-cheat system service that is active only while Fortnite is open.

Epic set out requirements in its October 2026 post introducing EAC Linux v2. Those conditions cover a kernel and its modules signed with a widely known key, TPM 2.0, Secure Boot, measured boot, IOMMU, lockdown of the kernel in integrity mode, kexec turned off and the BPF Linux Security Module switched on. Those conditions are verified only at the moment a protected game launches, which lets players maintain a distinct boot option for Fortnite while running their own configuration for other tasks.

## Why gamers should care

Playing in Fortnite tournaments is not yet supported on Linux. Epic has not yet implemented the special integrity requirements involved.

Fortnite still cannot be played on the Steam Deck or Steam Machine. Valve's gaming devices do not support the Secure Boot features that EAC Linux v2 relies on. Epic says it is up to Valve to add Secure Boot support in its hardware's BIOS settings, or to help deliver an alternate solution to Linux anti-cheat, or to support Epic's anti-cheating tools or add its own to those devices.

## Context and comparison

Easy Anti-Cheat has covered native Linux titles starting in 2014 and Windows titles run via Wine or Proton starting in 2021. Many developers, Epic said in October 2026, never enabled anti-cheat support on Linux since the Linux build could not match the protection available on Windows. On Windows, Epic relies heavily on a kernel driver that starts when a game launches.

The plan, Epic said, is to open EAC Linux v2 to other studios once it has been thoroughly battletested, so they can bring their games to Linux players too.
