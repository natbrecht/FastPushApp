# Gallery Slimmer: encode-profile changes

Every job in `C:\SlimmerWork\slimmer.db` carries an `encode_profile` column saying which
settings produced its AV1 file. To find the switch-over point:

```sql
SELECT encode_profile, COUNT(*), MIN(id), MAX(id), MIN(updated_at) FROM jobs GROUP BY encode_profile;
```

## `cq40-gate75` (since 2026-11-18)

Same encode as `cq40-fixed` (one pass at CQ 40, 30 Mbps cap, whole-clip VMAF every 5th frame), but a
much looser triage gate, because CQ 40 clips that scored in the 80s looked indistinguishable from
the original in side-by-side checks:
- **Triage only if the whole-clip average VMAF < 75** (was 90) **or the weakest 1-second stretch
  < 65** (was 80). Everything above is swapped onto the phone.
- Jobs accepted under this gate are tagged `cq40-gate75`; `cq40-fixed` jobs passed the stricter 90 / 80.

## `cq40-fixed` (since 2026-11-16)

Disables the multi-pass CQ ladder (`cq_ladder = false` by default) to avoid burning 4-5+ re-encode passes
on borderline clips before hitting the 30 Mbps cap:
- **SDR encodes once at `cq_sdr` (`40`)**, with 30 Mbps cap and whole-clip VMAF (`vmaf_subsample = 5`,
  average >= 90 and weakest 1-second stretch >= 80).
- **Failures go straight to Triage** (`NEEDS_REVIEW` on VMAF/decode/metadata failure, or `KEEP_ORIGINAL` on
  `saving_below_min`), instead of automatically stepping down (`36, 32, ...`) or up (`44, 48, ...`).
- Manual triage retries (`retry_lower_cq` / `retry_higher_cq` setting `cq_override`) encode once at the
  chosen CQ. Set `"cq_ladder": true` in `slimmer_config.json` to re-enable stepping.

## `cq40-ladder` (since 2026-11-16)

Chosen after an onboarding test on three clips (144 Mbps HEVC daytime, 144 Mbps HEVC HDR10
night, 72 Mbps H.264 hard texture), production NVENC command, every frame scored:

| clip | CQ 36 | CQ 40 |
|---|---|---|
| hiking, HEVC 144 Mbps | 28% of source, VMAF 99.5 | identical (both hit the 40 Mbps cap) |
| night, HEVC HDR10 | 14%, 94.1 | 8%, 92.6 |
| hard H.264 | 20%, 90.3 | 11%, 88.3 |

Cap test at CQ 40 on the hiking clip: 40 Mbps 28% / 99.5, **30 Mbps 21% / 98.0**, 20 Mbps 14% / 93.4.

Rules now:
- **SDR starts at CQ 40.** Quality = VMAF over the whole clip (`vmaf_subsample = 5`, i.e. every 5th frame):
  average >= 90 **and** weakest 1-second stretch >= 80.
  - fails -> re-encode at 36, 32, ... (step 4, floor CQ 16) until it passes, stopping early if
    lowering CQ fails to grow the file by >= 3% (30 Mbps bitrate cap is binding -> `NEEDS_REVIEW`);
  - passes with headroom (average >= 97 and weakest second >= 90) -> try 44, 48, ... (max 52)
    for a smaller file, stopping when quality would drop below the floor or the file no longer
    shrinks by >= 3% (the bitrate cap is then what limits size).
- **Bitrate cap 30 Mbps** (was 40).
- **HDR stays at a fixed CQ 36** (VMAF isn't valid on HDR, so no ladder and VMAF is skipped).
- Whole-clip VMAF runs under a single-slot CPU lock so parallel NVENC workers don't thrash CPU cores,
  and full CUDA decode verification runs once on the winning SDR candidate instead of on every ladder try.
- Triage "retry lower/higher CQ" starts the ladder at that CQ (down only).
- Knobs live in `slimmer_config.json`: `cq_sdr`, `cq_step`, `cq_min`, `cq_max`, `maxrate_mbps`,
  `vmaf_gate_sdr`, `vmaf_gate_worst`, `vmaf_up_mean`, `vmaf_up_worst`, `vmaf_subsample`.

## `cq36-v1` (until 2026-11-16)

Fixed CQ 36 for 4K SDR (30 below 2560 px), 40 Mbps cap, VMAF spot-check on three 4-second
windows (every 5th frame, average >= 90), fixed retries at CQ -6 and -12. All jobs encoded
before the switch were backfilled with this tag when the column was added.
