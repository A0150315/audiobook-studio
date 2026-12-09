# Studio Mandarin voice bank (16 roles)

## What this is

Sixteen 24 kHz mono PCM16 Mandarin reference seeds for *Murder on the Orient
Express*, all synthesized with the same model and the same studio spec, so no
seed carries a third-party room, microphone or denoiser signature. Every seed
is a frozen reference take for the Qwen3-TTS Base clone renderer
(`studio/clone_bridge.py`); re-synthesis variance does not leak
into the book, because the reference WAV itself is fixed.

- Model: `Qwen/Qwen3-TTS-12Hz-1.7B-VoiceDesign`, loaded offline from
  `/root/.cache/huggingface/hub/models--Qwen--Qwen3-TTS-12Hz-1.7B-VoiceDesign`
  (4.3 GB, 13 files) inside `alexandria-alexandria-1`.
- Studio spec present in **every** instruction:
  **标准普通话，无方言，专业录音棚近讲干声，无混响无底噪。**
- Generation: one model load for all 16 seeds, `language="Chinese"`,
  `non_streaming_mode=True`, `do_sample=True` with `top_k=50`, `top_p=1.0`,
  `temperature=0.9`, `repetition_penalty=1.05`, `max_new_tokens=2048`,
  deterministic `torch.manual_seed(<seed>)` per seed, bfloat16 on `cuda:0`.
- Post-processing: 10 ms RMS edge trim (-45 dB re peak, 30 ms pad), DC removal,
  exact active-speech RMS **-18.0 dBFS** (frames within 35 dB of peak), peak
  guard at **-1.5 dBFS**, 24 kHz mono PCM16.
- Noise floor is the RMS of the quietest 1% of 10 ms frames of the final WAV
  (at least 3 frames); `-120.0` means digital silence. The one higher pause
  level (`ratchett`, -54 dB) is tonal breath rather than broadband hiss
  (quiet-frame spectral flatness 0.006); raw generation silence sits at
  -93 to -98 dBFS.

## Per-seed measurements

| slug | role | gender | age | dur s | RMS dBFS | peak dBFS | floor dB | F0 Hz | F0 IQR | centroid Hz | char CER | pinyin CER | len ratio |
|---|---|---|---|---|---|---|---|---|---|---|---|---|---|
| `bouc` | 布克先生 | male | 55 | 6.60 | -18.00 | -2.14 | -87.9 | 145.9 | 28.1 | 2754 | 0.0357 | 0.0357 | 1.00 |
| `attendant` | 卧铺列车员 | male | 40 | 6.27 | -18.00 | -4.76 | -95.1 | 127.0 | 38.1 | 2929 | 0.0645 | 0.0000 | 1.00 |
| `italian` | 意大利人 | male | 35 | 7.47 | -18.00 | -3.27 | -90.5 | 202.8 | 58.8 | 2260 | 0.0833 | 0.0278 | 1.00 |
| `goat_faced_lady` | 山羊脸太太 | female | 48 | 8.10 | -18.00 | -2.40 | -80.8 | 170.5 | 36.6 | 2677 | 0.0000 | 0.0000 | 1.00 |
| `dubosc` | 迪博斯克中尉 | male | 24 | 7.16 | -18.00 | -3.19 | -88.1 | 251.1 | 46.1 | 2703 | 0.0263 | 0.0263 | 1.00 |
| `macqueen` | 麦奎因 | male | 26 | 6.68 | -18.00 | -3.02 | -88.6 | 222.5 | 29.3 | 2543 | 0.0000 | 0.0000 | 1.00 |
| `porter` | 门房 | male | 35 | 6.13 | -18.00 | -3.82 | -88.3 | 118.5 | 20.9 | 2249 | 0.0000 | 0.0000 | 1.00 |
| `american_passenger` | 美国乘客 | male | 45 | 6.97 | -18.00 | -2.31 | -84.4 | 143.4 | 52.0 | 3237 | 0.0000 | 0.0000 | 1.00 |
| `narrator` | 旁白 | female | 35 | 6.48 | -18.00 | -4.96 | -81.7 | 192.5 | 65.2 | 2537 | 0.0741 | 0.0370 | 1.00 |
| `poirot` | 赫尔克里·波洛 | male | 55 | 6.62 | -18.00 | -3.10 | -78.5 | 110.9 | 29.5 | 2827 | 0.0000 | 0.0000 | 1.00 |
| `ratchett` | 雷切特先生 | male | 55 | 9.58 | -18.00 | -2.96 | -54.0 | 88.8 | 22.2 | 1920 | 0.0400 | 0.0000 | 1.00 |
| `mary_debenham` | 玛丽·德贝纳姆 | female | 27 | 5.92 | -18.00 | -5.52 | -85.9 | 226.3 | 81.9 | 3212 | 0.0000 | 0.0000 | 1.00 |
| `arbuthnot` | 阿巴思诺特上校 | male | 42 | 5.79 | -18.00 | -2.37 | -85.0 | 122.4 | 33.4 | 2608 | 0.1200 | 0.0000 | 1.00 |
| `mrs_hubbard` | 美国老太太 | female | 60 | 6.16 | -18.00 | -2.03 | -87.6 | 331.4 | 95.4 | 3212 | 0.0667 | 0.0333 | 1.00 |
| `general` | 将军 | male | 65 | 9.20 | -18.00 | -2.89 | -75.9 | 90.3 | 24.6 | 3208 | 0.0333 | 0.0000 | 1.00 |
| `princess_dragomiroff` | 德拉戈米罗夫公主 | female | 70 | 6.91 | -18.00 | -3.18 | -90.4 | 161.0 | 45.6 | 4775 | 0.0385 | 0.0000 | 1.00 |

## ASR acceptance (CPU Whisper-small, local checkpoint)

`CUDA_VISIBLE_DEVICES=-1`, `HF_HUB_OFFLINE=1`, `--threads 6`, a local
CPU whisper-small checkpoint; references are the exact
spoken texts above. Thresholds: character CER <= 0.12, pinyin
CER <= 0.05, length ratio in (0.92, 1.08), duration in
(5.5, 11.5) s.

- 16/16 seeds pass.
- Character CER: min 0.0000 / median 0.0345 / max 0.1200
  (aggregate 0.0356).
- Pinyin CER: min 0.0000 / median 0.0000 / max 0.0370
  (aggregate 0.0105).
- Duration range 5.79-9.58 s;
  active RMS -18.00 dBFS for every seed; peak
  -5.52 to -2.03 dBFS;
  noise floor -95.1 to
  -54.0 dB.

## Vocal separation

All 16 roles are distinct speakers; identity collisions (same-act voice reuse)
are **0**. Pairwise check uses median F0 ratio and spectral-centroid ratio; a
collision requires both >= 0.94.

- Male F0: 11 roles, 88.8-251.1 Hz
  (median 127.0, spread 162.3 Hz).
- Female F0: 5 roles, 161.0-331.4 Hz
  (median 192.5, spread 170.4 Hz).
- Closest median-F0 ratio across any pair: 0.983 (timbre still separated by
  centroid); acoustic collisions under the 0.94/0.94 rule: 0.

Closest pairs:

| pair | F0 ratio | centroid ratio |
|---|---|---|
| `ratchett` vs `general` | 0.983 | 0.599 |
| `macqueen` vs `mary_debenham` | 0.983 | 0.792 |
| `bouc` vs `american_passenger` | 0.983 | 0.851 |
| `porter` vs `arbuthnot` | 0.968 | 0.862 |
| `attendant` vs `arbuthnot` | 0.964 | 0.890 |

## Casting contract

`casting.json` keeps the `audiobook-casting/1` schema used by the existing bank,
plus `archetype`, `personality`, `age_band`, `age`, `voice_design_instruct` and
the acoustic/ASR metrics. Each speaker entry carries `ref_audio`, `ref_text` and
`seed`, so the clone renderer consumes it unchanged; `load_casting` resolves
16/16 entries with recorded SHA-256.

## Reproduction

The one-off synthesis and QC scripts behind these seeds were pilot tooling and
are not part of this repository. The WAVs are the contract: treat them as
immutable assets rather than re-synthesizing them.

## Limits

- VoiceDesign has no persistent speaker identity: the WAV is the identity. Do
  not regenerate a seed after a book is rendered with it, or the character's
  timbre will change.
- The seeds are synthetic; they contain no source-dataset audio and no book
  text beyond the neutral reference sentences above.
- Check the Qwen3-TTS model card for the current license before redistributing
  the WAVs.
