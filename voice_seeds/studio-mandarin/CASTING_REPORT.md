# Studio Mandarin voice bank (32 voices)

## What this is

Thirty-two 24 kHz mono PCM16 Mandarin reference seeds, all synthesized with the
same model and the same studio spec, so no seed carries a third-party room,
microphone or denoiser signature. Every seed is a frozen reference take for the
Qwen3-TTS Base clone renderer (`studio/clone_bridge.py`); re-synthesis variance
does not leak into the book, because the reference WAV itself is fixed.

- The original 16 seeds are unchanged. The 16 new seeds (11 female / 5 male) were rendered with
  the VoiceDesign variant of the same Qwen3-TTS-12Hz-1.7B family; the bank is
  now 16 female / 16 male.
- Model: `Qwen/Qwen3-TTS-12Hz-1.7B-VoiceDesign`, loaded offline from
  `/root/.cache/huggingface/hub/models--Qwen--Qwen3-TTS-12Hz-1.7B-VoiceDesign`
  (4.3 GB, 13 files) inside `alexandria-alexandria-1`.
- Studio spec present in **every** instruction:
  **标准普通话，无方言，专业录音棚近讲干声，无混响无底噪。**
- Generation: the cached model was loaded offline for each synthesis batch;
  all 16 new seeds share these settings: `language="Chinese"`,
  `non_streaming_mode=True`, `do_sample=True` with `top_k=50`, `top_p=1.0`,
  `temperature=0.9`, `repetition_penalty=1.05`, `max_new_tokens=2048`,
  deterministic `torch.manual_seed(<seed>)` per seed, bfloat16 on `cuda:0`.
  The per-seed seed is recorded in `casting.json`.
- Post-processing: 10 ms RMS edge trim (-45 dB re peak, 100 ms pad), DC
  removal, active-speech RMS target **-18.0 dBFS** with the engine's canonical
  leveler (measured within +/-0.3 dB of target after 16-bit rounding), peak guard at
  **-1.5 dBFS**, 24 kHz mono PCM16. A transparent soft-knee limiter is used only
  when a take's peak factor would otherwise force active RMS below the target, so
  the RMS target and the peak ceiling both hold.
- Noise floor is the RMS of the quietest 1% of 10 ms frames of the final WAV
  (at least 3 frames); `-120.0` means digital silence.

## Per-seed measurements

`*` marks the 16 seeds added in the 32-voice expansion.

| slug | role | gender | age | dur s | RMS dBFS | peak dBFS | floor dB | F0 Hz | F0 IQR | centroid Hz | chars/s |
|---|---|---|---|---|---|---|---|---|---|---|---|
| `male_young_steady`* | 稳重青年 | male | 25 | 6.02 | -18.13 | -2.25 | -91.2 | 153.8 | 50.6 | 1816 | 4.82 |
| `dubosc` | 迪博斯克中尉 | male | 24 | 7.16 | -18.00 | -3.19 | -88.1 | 251.1 | 46.1 | 2703 | 5.31 |
| `macqueen` | 麦奎因 | male | 26 | 6.68 | -18.00 | -3.02 | -88.6 | 222.5 | 29.3 | 2543 | 5.69 |
| `male_young_bright`* | 阳光青年 | male | 24 | 5.16 | -18.00 | -2.88 | -85.0 | 152.9 | 39.5 | 2066 | 5.62 |
| `male_young_stern`* | 冷峻青年 | male | 27 | 8.19 | -18.00 | -2.05 | -90.8 | 122.8 | 64.3 | 1862 | 4.03 |
| `male_narrator_deep`* | 深沉男旁白 | male | 40 | 10.32 | -18.13 | -1.50 | -73.7 | 95.8 | 29.3 | 2000 | 3.10 |
| `porter` | 门房 | male | 35 | 6.13 | -18.00 | -3.82 | -88.3 | 118.5 | 20.9 | 2249 | 6.04 |
| `attendant` | 卧铺列车员 | male | 40 | 6.27 | -18.00 | -4.76 | -95.1 | 127.0 | 38.1 | 2929 | 4.94 |
| `italian` | 意大利人 | male | 35 | 7.47 | -18.00 | -3.27 | -90.5 | 202.8 | 58.8 | 2260 | 4.82 |
| `arbuthnot` | 阿巴思诺特上校 | male | 42 | 5.79 | -18.00 | -2.37 | -85.0 | 122.4 | 33.4 | 2608 | 4.32 |
| `poirot` | 赫尔克里·波洛 | male | 55 | 6.62 | -18.00 | -3.10 | -78.5 | 110.9 | 29.5 | 2827 | 4.23 |
| `american_passenger` | 美国乘客 | male | 45 | 6.97 | -18.00 | -2.31 | -84.4 | 143.4 | 52.0 | 3237 | 3.59 |
| `bouc` | 布克先生 | male | 55 | 6.60 | -18.00 | -2.14 | -87.9 | 145.9 | 28.1 | 2754 | 4.24 |
| `ratchett` | 雷切特先生 | male | 55 | 9.58 | -18.00 | -2.96 | -54.0 | 88.8 | 22.2 | 1920 | 2.61 |
| `male_older_gentle`* | 老学者 | male | 68 | 8.80 | -18.01 | -1.97 | -81.2 | 94.2 | 28.7 | 1486 | 3.75 |
| `general` | 将军 | male | 65 | 9.20 | -18.00 | -2.89 | -75.9 | 90.3 | 24.6 | 3208 | 3.26 |
| `female_young_gentle`* | 温柔少女 | female | 23 | 5.60 | -18.06 | -6.25 | -90.8 | 234.5 | 55.6 | 2363 | 4.82 |
| `mary_debenham` | 玛丽·德贝纳姆 | female | 27 | 5.92 | -18.00 | -5.52 | -85.9 | 226.3 | 81.9 | 3212 | 4.73 |
| `female_young_lively`* | 活泼少女 | female | 20 | 6.67 | -18.02 | -4.08 | -89.8 | 242.8 | 62.2 | 1993 | 4.20 |
| `female_young_sharp`* | 干练女声 | female | 25 | 5.94 | -18.00 | -1.91 | -85.8 | 220.1 | 48.1 | 1975 | 5.56 |
| `female_adult_warm`* | 知性女声 | female | 32 | 6.76 | -17.98 | -2.99 | -85.1 | 191.6 | 57.0 | 1850 | 4.29 |
| `female_narrator_warm`* | 文学女旁白 | female | 36 | 8.00 | -18.00 | -6.70 | -78.5 | 180.8 | 46.6 | 1956 | 4.50 |
| `narrator` | 旁白 | female | 35 | 6.48 | -18.00 | -4.96 | -81.7 | 192.5 | 65.2 | 2537 | 4.17 |
| `female_adult_lively`* | 爽朗女声 | female | 30 | 8.78 | -17.99 | -4.65 | -86.5 | 234.5 | 98.2 | 2057 | 4.10 |
| `female_adult_stern`* | 冷艳女声 | female | 34 | 8.10 | -18.00 | -2.65 | -91.2 | 186.1 | 87.9 | 1762 | 4.57 |
| `female_middle_warm`* | 慈和女声 | female | 45 | 8.54 | -18.04 | -3.25 | -83.7 | 180.8 | 51.7 | 2145 | 3.28 |
| `goat_faced_lady` | 山羊脸太太 | female | 48 | 8.10 | -18.00 | -2.40 | -80.8 | 170.5 | 36.6 | 2677 | 3.21 |
| `female_middle_lively`* | 健谈阿姨 | female | 46 | 7.35 | -18.06 | -2.90 | -84.2 | 238.6 | 57.0 | 2333 | 4.63 |
| `female_middle_stern`* | 威严女声 | female | 50 | 8.25 | -18.00 | -1.56 | -82.3 | 173.7 | 41.6 | 2353 | 4.00 |
| `female_older_kind`* | 慈祥老奶奶 | female | 66 | 8.70 | -18.05 | -3.57 | -83.0 | 185.1 | 62.8 | 2676 | 3.68 |
| `mrs_hubbard` | 美国老太太 | female | 60 | 6.16 | -18.00 | -2.03 | -87.6 | 331.4 | 95.4 | 3212 | 4.87 |
| `princess_dragomiroff` | 德拉戈米罗夫公主 | female | 70 | 6.91 | -18.00 | -3.18 | -90.4 | 161.0 | 45.6 | 4775 | 3.76 |

## Distribution

Gender: **16 female / 16 male**.

| age band | male | female | total |
|---|---|---|---|
| 青年 | 5 | 4 | 9 |
| 成年 | 5 | 5 | 10 |
| 中年 | 4 | 4 | 8 |
| 年长 | 2 | 3 | 5 |

| energy | male | female | total |
|---|---|---|---|
| 沉稳 | 5 | 8 | 13 |
| 中性 | 0 | 0 | 0 |
| 活泼 | 7 | 4 | 11 |
| 严厉 | 4 | 4 | 8 |

All 32 entries are unique speakers: no two entries share a slug, WAV or speaker
key. `VoiceBank(Path("voice_seeds"))` loads 32/32 entries.

## Acoustic quality gate (new seeds)

Every new seed was synthesized with the same instruction template and checked
before it was accepted; a candidate was re-rendered with a new deterministic
seed until all checks passed (at most 8 attempts per voice). The accepted
seeds sit in these ranges:

- Duration: 5.16-10.32 s (gate 4.5-10.5 s).
- Speech rate: 3.10-5.62 chars/s (gate 2.5-6.5; Han characters only).
- Active RMS: -18.13 to -17.98 dBFS (target -18.0).
- Peak: -6.70 to -1.50 dBFS (ceiling -1.5).
- Noise floor: -91.2 to -73.7 dBFS (gate <= -55).
- Median F0: 94.2-242.8 Hz; every voice sits
  inside its archetype's target band (recorded per seed in `casting.json`).

## ASR acceptance (original 16 seeds)

`CUDA_VISIBLE_DEVICES=-1`, `HF_HUB_OFFLINE=1`, `--threads 6`, a local
CPU whisper-small checkpoint; references are the exact spoken texts in
`casting.json`. Thresholds: character CER <= 0.12, pinyin
CER <= 0.05, length ratio in (0.92, 1.08), duration in
(5.5, 11.5) s.

- 16/16 original seeds pass.
- Character CER: min 0.0000 / median 0.0345 / max 0.1200.
- Pinyin CER: min 0.0000 / median 0.0000 / max 0.0370.

The 16 new seeds were not re-scored with ASR (the pilot checkpoint was
not part of the repository); they were accepted on the acoustic gate above and
on the recorded reference text.

## Vocal separation

All 32 voices are distinct bank entries: no slug, WAV or speaker key is
reused, and auto-cast assigns a different voice to every co-occurring role.
The pairwise acoustic check uses median F0 ratio and spectral-centroid ratio;
a near-collision requires both >= 0.94.

- Male F0: 16 voices, 88.8-251.1 Hz
  (median 124.9, spread 162.3 Hz).
- Female F0: 16 voices, 161.0-331.4 Hz
  (median 192.1, spread 170.4 Hz).
- Closest median-F0 ratio across any pair: 1.000.
- Acoustic near-collisions among alternative bank voices under the 0.94/0.94
  rule: **5** (all female/female). These are different WAVs and
  auto-cast still keeps co-occurring roles on distinct voices; a director may
  prefer to spread them across different chapters.

Closest pairs:

| pair | F0 ratio | centroid ratio |
|---|---|---|
| `female_middle_warm` vs `female_narrator_warm` | 1.000 | 0.912 |
| `female_young_gentle` vs `female_adult_lively` | 1.000 | 0.870 |
| `arbuthnot` vs `male_young_stern` | 0.997 | 0.714 |
| `narrator` vs `female_adult_warm` | 0.995 | 0.729 |
| `female_adult_stern` vs `female_older_kind` | 0.995 | 0.659 |

Near-collision pairs:

| pair | F0 ratio | centroid ratio |
|---|---|---|
| `narrator` vs `female_older_kind` | 0.962 | 0.948 |
| `female_young_lively` vs `female_adult_lively` | 0.966 | 0.969 |
| `female_young_gentle` vs `female_middle_lively` | 0.983 | 0.987 |
| `female_adult_warm` vs `female_adult_stern` | 0.971 | 0.953 |
| `female_adult_warm` vs `female_narrator_warm` | 0.944 | 0.945 |

## Casting contract

`casting.json` keeps the `audiobook-casting/1` schema used by the existing bank,
plus `archetype`, `personality`, `age_band`, `age`, `voice_design_instruct` and
the acoustic metrics. The 16 original speaker keys are unchanged; the 16 new
entries use deterministic `voice-<slug>` keys. Each speaker entry carries
`ref_audio`, `ref_text` and `seed`, so the clone renderer consumes it unchanged;
`VoiceBank` resolves 32/32 entries.

## Reproduction

The one-off synthesis and QC scripts behind these seeds were pilot tooling and
are not part of this repository. The WAVs are the contract: treat them as
immutable assets rather than re-synthesizing them.

## Limits

- VoiceDesign has no persistent speaker identity: the WAV is the identity. Do
  not regenerate a seed after a book is rendered with it, or the character's
  timbre will change.
- The seeds are synthetic; they contain no source-dataset audio and no book
  text beyond the neutral reference sentences in `casting.json`.
- Check the Qwen3-TTS model card for the current license before redistributing
  the WAVs.
