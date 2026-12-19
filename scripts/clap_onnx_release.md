# CLAP ONNX release process

This is the recipe for cutting a new `clap-onnx-vN` release of the audio
encoder, text encoder, and tokenizer that the embedder downloads on first
boot.

Update this file when the recipe changes — it's the authoritative source.

## Original CLAP exports

| Tag | Backbone | Checkpoint | Audio .onnx | Text .onnx | Tokenizer | Notes |
|---|---|---|---|---|---|---|
| `clap-onnx-v1` | HTSAT-tiny | `630k-audioset-best.pt` (general audio) | ~85 MB + ~225 MB `.onnx.data` | ~500 MB | ~3.5 MB | Original. Used the `.onnx.data` external-weights file for the audio encoder. |
| `clap-onnx-v2` | HTSAT-base | `music_audioset_epoch_15_esc_90.14.pt` (music) | **285 MB single file** | 501 MB | 3.5 MB | Teacher for distillation. Self-contained audio encoder — no `.onnx.data`. |

## Default smart-search encoders

The `clap-onnx-v3-pi4` prerelease supplies `clap_audio_encoder_mn10_v3.onnx`
(SHA-256 `aa29e7b83e020e07682bb37b72a0e611eed662ff9c9e8d71ccc01fbe647419cc`).
The embedder fetches `clap_text_encoder_int8.onnx` from the
`clap-onnx-v4-pi4` prerelease (SHA-256
`5da683fe3a6359f7c783fb2777f0f63241c45a0e535fc248a7a3db104dbbe51c`).
The tokenizer and V/A assets come from v2. Embedding generation 5 requeues
the library for a background rebuild in the existing int8 format, and the
embedder deletes the v2 encoders from the default model cache when it
starts. Upgrading from the MN10 audio prototype keeps its generation-5 audio
index and embeds only the text side again. Preserve the pre-upgrade catalog
for rollback.

## Reproduce the original teacher

### Export on a dev machine

Needs the kalinka-server `.venv` (which has `laion-clap`, `torch`,
`onnx`, `huggingface_hub`). Don't run this on the Pi.

```bash
# Default = HTSAT-base music checkpoint, auto-downloaded from HF
python scripts/export_clap_onnx.py --output-dir /tmp/clap_onnx_vN
```

The script validates the ONNX output against the PyTorch reference path
(cosine similarity must be ≥ 0.999 — currently observed at 1.000000 on
both audio and text). It will exit non-zero if validation fails.

Other recipes:

```bash
# Explicit checkpoint
python scripts/export_clap_onnx.py --output-dir /tmp/clap_onnx_vN \
    --ckpt /path/to/checkpoint.pt

# Reproduce v1 (HTSAT-tiny general audio)
python scripts/export_clap_onnx.py --output-dir /tmp/clap_onnx_v1 \
    --amodel HTSAT-tiny
```

## Publish and upgrade

Publish each changed encoder as a self-contained ONNX file with a new filename
and release tag, and include the upstream license with the release. In
[the loader](../packages/kalinka-plugin-localfiles/src/kalinka_plugin_localfiles/embedder/clap_onnx.py),
update the matching entries in `_MODEL_URLS`, `_MODEL_FILENAMES` and
`_MODEL_SHA256`, and add the filename it replaces to `_SUPERSEDED_FILENAMES`.
A download whose SHA-256 differs is discarded, and the embedder deletes
superseded files from the default cache when it starts.

The embedder records the SHA-256 of each encoder it embeds with. When the
weights change, it requeues every job of that stage, so a new encoder needs
no other change: only its own side is embedded again. The same applies to
weights swapped in an explicit custom folder, which may still use the
original encoder filenames. The worker downloads the new weights on demand,
replaces each stored vector as its job completes, and refreshes the derived
mood scores. Search keeps answering from the previous vectors during the
rebuild.

Before publishing an incompatible model, review the
[upgrade tests and proposed search safeguards](../docs/upgrade-safety.md#clap-without-a-second-library).
During a partial rebuild, search and album averages can combine old and new
vectors. Equal dimensions alone do not establish compatibility.

Increment `CLAP_MODEL_VERSION` in
[embedding_utils.py](../packages/kalinka-plugin-localfiles/src/kalinka_plugin_localfiles/embedding_utils.py)
for what the digests cannot see: a change to how audio or text is prepared
for the encoders, or to the stored vector format. It rebuilds both sides.

Use the library's Smart search progress to follow the rebuild. For an exact
rollback to an earlier index, restore a consistent pre-upgrade database
backup together with the matching localfiles package and model files.
