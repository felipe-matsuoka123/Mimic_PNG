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

## Official PNG input

Use the existing Python 3.11 VM and its authorized Application Default Credentials.
The GCS CLI and Python can use different accounts. A CLI listing alone does
not confirm Python access. The following commands start in the repository root.

```bash
git switch feature/brax-gcs
git pull --ff-only origin feature/brax-gcs
test -x .venv-brax/bin/python || python3 -m venv .venv-brax
source .venv-brax/bin/activate
python -m pip install -r brax/requirements.txt
python -m unittest test_process test_padchest brax.test_convert brax.test_png
export PROJECT=mimiciii-381118
export SRC=gs://brax-1.1.0.physionet.org
export DEST=gs://minirad-brax512-381118/brax-png-512
export PILOT="${DEST}-pilot"
export DICOM=gs://minirad-brax512-381118/brax-512-pilot-indexed
```

Read-only check, including the full path audit and 12 evenly spaced decodes.
Requester Pays charges apply. No destination access is tested.

```bash
python -m brax.png "$SRC" "$DEST" --billing-project "$PROJECT" --workers 2 --check --limit 12
```

Run just the first 32 sorted indexed PNGs with two workers. Rerunning the
same command reuses completed shards. Time estimates include indexing once
and extrapolate the new TAR write phase only. A cached run is not a benchmark.

```bash
python -m brax.png "$SRC" "$PILOT" --billing-project "$PROJECT" --workers 2 --limit 32
```

Compare with the existing indexed DICOM pilot. Both TARs stay private.
This reads without extracting TAR members to disk.

```bash
umask 077
mkdir -p brax-review
gcloud storage cp "$PILOT/part-00000.tar" brax-review/png.tar
gcloud storage cp "$PILOT/master_spreadsheet_update.csv" brax-review/index.csv
gcloud storage cp "$DICOM/part-00000.tar" brax-review/dicom.tar
python -m brax.compare brax-review/png.tar brax-review/dicom.tar brax-review/index.csv brax-review/results
```

The comparison joins manifest sources via PngPath and DicomPath, reports
unmatched counts, and writes comparison.csv plus eight pairs per contact sheet
(PNG left, DICOM right). Inspect dimensions, min, p01, median, p99, max,
mean and population standard deviation. Different windowing and intermediate
resolutions can affect contrast and dimensions. Pixel equality is not expected.

The release CSV uses exact bucket-relative images/id_…/Study_…/Series_…/image-….png
keys. The adapter fails on missing or duplicate paths before writing and excludes
unindexed objects. The full cohort should contain 40,967 images in 81 shards.
A limited run still preserves the entire original master_spreadsheet_update.csv.
PNG runs use dedicated brax-png-* prefixes. Keep pilots separate from production.
Each manifest records source, generation, path, source_wh and output_wh.
Only single-frame opaque grayscale 8-bit PNGs are accepted. Constant images are
flagged and preserved. The adapter uses a 512-pixel long-edge cap, float bicubic
downsampling and rounded 8-bit PNG output without rewindowing or rescaling
intensity. Smaller images retain their pixel values. No DICOM tags are inferred.
