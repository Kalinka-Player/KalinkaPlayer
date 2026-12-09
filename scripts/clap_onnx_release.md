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
The tokenizer and V/A assets come from v2. Upgrading from the MN10
audio prototype reuses the existing generation-5 audio index.
Embedding generation 5 queues a background rebuild of the library with the
existing int8 format. Its distinct audio filename lets it coexist with v2
in the model cache. Preserve the pre-upgrade catalog for rollback.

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
and release tag. Update the matching entry in `_MODEL_URLS` and
`_MODEL_FILENAMES` in [the loader](../packages/kalinka-plugin-localfiles/src/kalinka_plugin_localfiles/embedder/clap_onnx.py).
Record its SHA-256 and include the upstream license with the release.

A change of audio encoder must increment `CLAP_MODEL_VERSION` in
[embedding_utils.py](../packages/kalinka-plugin-localfiles/src/kalinka_plugin_localfiles/embedding_utils.py).
The default cache can hold both generations. The worker downloads the new
weights on demand, replaces each stored audio vector as its job completes,
and refreshes its derived mood scores. The generation-5 upgrade preserves
the existing int8 vector format. Search remains available during the rebuild.
Explicit custom folders may use the original encoder filenames. Rebuild the
library's embeddings when changing custom weights within the same generation.

Use the library's Smart search progress to follow the rebuild. For an exact
rollback to an earlier index, restore a consistent pre-upgrade database
backup together with the matching localfiles package and model files.
