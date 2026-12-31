# BRAX v1.1.0 on GCS

Use the [PhysioNet release](https://physionet.org/content/brax/1.1.0/)
with approved access. Use a private destination restricted to authorized users.
Set SRC to the release root containing the BRAX master spreadsheet (`master_spreadsheet_update.csv` or
`master_spreadsheet.csv`) and the DICOM tree. Copy the authorized GCS URI from PhysioNet. Use Application Default
Credentials for an identity with source list/read, requester-pays billing
and destination read/create permissions. Confirm the identity on the VM.
Use a separate bucket for output. No raw images are staged on disk.

From the repository root on a Python 3.11 VM, replace the three placeholders.

```bash
export PROJECT=YOUR_BILLING_PROJECT
export SRC=gs://AUTHORIZED_BUCKET/RELEASE_ROOT
export DEST=gs://PRIVATE_BUCKET/FoundationModel/BRAX
python3 -m venv .venv-brax
.venv-brax/bin/python -m pip install -r brax/requirements.txt
.venv-brax/bin/python -m unittest brax.test_convert
gcloud storage ls --billing-project="$PROJECT" "$SRC/"
.venv-brax/bin/python -m brax.convert "$SRC" "$DEST" --billing-project "$PROJECT" --check --limit 12
```

Check lists the source, reads the spreadsheet and verifies every unique
`DicomPath` resolves to an available DICOM. Unindexed DICOMs are counted and
excluded, and missing or duplicate indexed paths fail before any writes.
It then converts evenly spaced indexed images in memory. It does not test writes. Source reads may incur charges.
Run a pilot in a different prefix and inspect the outputs on the private VM.

```bash
.venv-brax/bin/python -m brax.convert "$SRC" "${DEST}-pilot" --billing-project "$PROJECT" --limit 32
mkdir -p brax-preview
gcloud storage cp "${DEST}-pilot/part-00000.tar" brax-preview/
tar -xf brax-preview/part-00000.tar -C brax-preview
```

Compare PNGs with a DICOM viewer, including polarity, contrast and padding.
Check that source paths and identifiers in manifest.json match the spreadsheet.
Keep the pilot outside the final training collection. For the full run use
one writer and repeat the same command after interruption.

```bash
.venv-brax/bin/python -m brax.convert "$SRC" "$DEST" --billing-project "$PROJECT" --workers 2
```

The full run expects 40,967 indexed images (81 shards). In the inspected GCS
release, 41,261 DICOM objects were present, of which 294 were absent from the
master spreadsheet. The spreadsheet defines the cohort; run.json records the
source, indexed and excluded counts. Decrease workers for memory
pressure. Each worker decodes a full radiograph. The converter accepts
single-frame monochrome images, masks stored padding, applies the modality
transform then first VOI LUT or first window, falling back to the full
modality range when neither is available. It scales the nonpadding display
range, inverts MONOCHROME1 once, sets padding black, and uses bicubic resizing
to at most 512 pixels on the long edge without upscaling. It produces 8-bit
grayscale PNGs. This is a training representation, not a full presentation
state renderer. No cropping, augmentation, inferred labels or splits.
Unsupported or constant images stop the run with their source path.

Each TAR has up to 512 PNGs and manifest.json. Each row contains the source
path and generation, PNG path, dimensions in width-height order, transfer
syntax, display range, inversion, VOI choice and selected DICOM tags as strings
when available. No full headers are exported. Retain the unchanged spreadsheet
for native labels, demographics and study linkage. No label join is performed.
Run metadata fingerprints the selected source paths and generations, code,
requirements and CSV.
Existing shards are reused via their stored run and SHA-256 metadata. A changed
snapshot requires a new prefix. SHA256SUMS is published last. Verify downloaded
files with `sha256sum -c SHA256SUMS` from the output directory.
