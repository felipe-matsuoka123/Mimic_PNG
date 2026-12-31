# MIMIC and CheXpert small

CPU-only conversion from a private Google Cloud Storage JPEG or PNG prefix
to a private GCS prefix of tar shards. Default output is 8-bit grayscale PNG
with a 512 px long-edge cap. No crop, stretching, upsampling or square padding.
Keep the original archive. Conversion cannot recover detail lost to JPEG.

## PadChest from local numbered ZIPs

Download each chunk to your VM yourself, keeping its numeric filename.
No extraction or Nextcloud credentials are needed. From the repo directory:

```bash
./run.sh padchest "$HOME/0.zip" --check --limit 8
export DEST=gs://YOUR-PRIVATE-BUCKET/padchest-512
./run.sh padchest "$HOME/0.zip" --destination "$DEST"
./run.sh padchest "$HOME/1.zip" "$HOME/2.zip" --destination "$DEST"
```

The check processes images in memory without GCS. Omit --limit to check the
whole archive. Conversion uses the same 512 px long-edge cap, 8-bit grayscale
PNG encoder, 512-image TAR shards and GCS checksums as MIMIC and CheXpert.
Defaults are --workers 4 and --edge 512. Source ZIPs remain untouched.

PadChest skips only confirmed constant unsigned grayscale PNGs. Other errors
stop processing. Each shard still covers the original 512 source positions,
so a rejected image leaves a smaller shard. The final rejected_images.csv
lists the archive, image ID, native dtype, extrema and reason. Console counts
include previously processed shards. SHA256SUMS continues to cover the TARs.

For an interrupted run, keep run.json, the original ZIP and all uploaded
shards. Repeat the original command with the same prefix and edge. The
processor accepts the previous PadChest version if the other fingerprints
match. It downloads completed TARs for checksum and manifest verification
and rechecks omitted source images to reconstruct the CSV before completion.

Each ZIP has independent resume state. For 0.zip, look for run.json,
part-*.tar and finally SHA256SUMS under $DEST/0/. Rerun the same command
after an interruption. Use a fresh prefix if the inputs or settings change.
Keep the separately distributed labels CSV and license privately alongside
the output. TAR paths are ImageDir/ImageID, for example 0/example.png.
No split is inferred. Group by PatientID when creating train and validation sets.

## CheXpert from local ZIP archives

Test a validation ZIP locally from the repository root. This also works with
a combined ZIP containing both splits. No extraction, GCS credentials or
uploads are needed for this check. The wrapper installs dependencies on setup.

```bash
./run.sh chexpert /path/to/valid.zip --split valid --check
```

This reads every selected image, verifies its ZIP CRC and builds the PNG TAR
shards in memory, printing their SHA-256 digests. To write to a private bucket
with Application Default Credentials use the following commands.

```bash
export DEST=gs://YOUR-PRIVATE-BUCKET/chexpert-512
./run.sh chexpert /path/to/valid.zip --split valid --destination "$DEST"
./run.sh chexpert /path/to/train-*.zip --split train --destination "$DEST"
```

Use the same combined ZIP in both commands if needed. Each input must be a
complete ZIP with a unique, stable filename. Keep split-specific archives
separate when there is no explicit train or valid directory inside the ZIP.
In that case --split supplies the split. Prefix directories are stripped.
For example, CheXpert-v1.0/valid/patient001/study2/view1_frontal.jpg becomes
valid/patient001/study2/view1_frontal.png in the TAR. Use the manifest
source field to match the original filename after removing the CSV path prefix.

Matching train.csv, valid.csv or validation.csv files are copied byte-for-byte.
For archives without embedded annotations, add --csv /path/to/train.csv or
--csv /path/to/valid.csv. A shared CSV is preserved with each archive.
Check the printed CSV list before a large run. No annotations are inferred.

Output lives under DEST/<split>/<archive-stem>/ with independent run.json,
part-*.tar, SHA256SUMS and CSVs. Verify SHA256SUMS within each archive
directory. CSV digests are in run.json. Rerun any subset in any order.
Existing shards are reused. Changed image membership, member CRC/size,
annotations or processing options require a fresh destination. Keep archive
names stable between runs. Repeated output paths in one invocation are rejected.

## MIMIC · 1. Check access on the VM

Use a dedicated Linux VM with Python 3.11 or 3.12 and the Google Cloud CLI.
Start with 4 vCPUs and 16 GB RAM. No GPU or full local dataset copy is needed.
Use the Google identity approved for [MIMIC-CXR-JPG](https://physionet.org/content/mimic-cxr-jpg/2.1.0/)
and [PhysioNet GCS access](https://mimic.mit.edu/docs/gettingstarted/cloud/gcs.html).
Keep the destination private and restrict it to authorized users. Avoid a shared
VM for personal credentials. Never commit credentials, data or manifests.

```bash
export PROJECT=mimiciii-381118
export SRC=gs://mimic-cxr-jpg-2.1.0.physionet.org/files
export DEST=gs://YOUR-PRIVATE-BUCKET/mimic-cxr-jpg-v2.1.0-512

gcloud auth list
# On a dedicated VM, if the attached identity lacks access, sign in with
# your PhysioNet-linked Google account. This replaces the local ADC login.
gcloud auth login --no-launch-browser --update-adc
gcloud storage ls --billing-project="$PROJECT" "$SRC/"
```

If the listing fails, verify the bucket URI shown on your PhysioNet project
page and the linked Google account's GCS access. The billing project must
allow that account to use services. It does not grant bucket read access.
The same identity needs object read and create permissions at the destination.
The script never changes IAM, creates buckets or deletes objects.

## 2. Run from the cloned directory

```bash
# Debian/Ubuntu, if needed
sudo apt-get update && sudo apt-get install -y python3-venv
./run.sh "$SRC" "$DEST" --billing-project "$PROJECT" --check
./run.sh "$SRC" "${DEST}-smoke" --billing-project "$PROJECT" --limit 8
./run.sh "$SRC" "$DEST" --billing-project "$PROJECT" --workers 4
```

The wrapper creates a virtual environment and installs pinned direct
dependencies. Run the full command in tmux for long SSH sessions. Rerun
it after interruptions. Set --edge 384 or --edge 512 and use a new
destination per configuration. The smoke test writes actual derived images.
Cloud reads, writes, compute, storage and downloads can incur charges.

For your own PNG source set SRC to its folder URI. The input must consist of
individual display-ready objects. The official JPG release contains JPEGs.
Only images are copied. Keep official split, label and report files separately.
For higher-bit grayscale PNGs the pipeline scales by each image's peak.
8-bit values use the full 0–255 scale. Resampling uses float bicubic
interpolation and rounds once. Constant or unreadable images stop the run.

## 3. Download on the workstation

Use the authorized workstation account. Set DEST to the same private output
prefix and select a fresh local directory. Wait for the completion message.

```bash
mkdir -p mimic-small && cd mimic-small
gcloud storage rsync "$DEST" .
sha256sum -c SHA256SUMS
# Optional extraction of images only after verification
mkdir -p images
for file in part-*.tar; do tar -xf "$file" -C images --exclude=manifest.json; done
```

Each tar contains up to 512 PNGs preserving relative paths and image IDs,
plus manifest.json with source name, generation, original and output width
and height. The manifest is retained in the tar. run.json identifies the
input snapshot, code and dependency specification. SHA256SUMS is written
only after all shards are present. The ordered source listing is kept in
memory and pixel processing is bounded to one shard. Reruns skip completed
uploads. Changed input generations or code require a new prefix. Use one
writer per destination.

## Offline tests

```bash
./run.sh --help
.venv/bin/python -m unittest
```

Tests use synthetic images and mocked GCS. No patient data is included.

## BRAX on GCS

See the [BRAX DICOM adapter](brax/README.md) for setup, a read-only check,
a small pilot and resumable production conversion. Run it as a Python module.

For the official 1024-wide BRAX PNG release, use the [PNG adapter and matched
pilot comparison](brax/README.md#official-png-input) on feature/brax-gcs.
