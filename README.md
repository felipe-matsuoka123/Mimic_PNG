# MIMIC small

CPU-only conversion from a private Google Cloud Storage JPEG or PNG prefix
to a private GCS prefix of tar shards. Default output is 8-bit grayscale PNG
with a 512 px long-edge cap. No crop, stretching, upsampling or square padding.
Keep the original archive. Conversion cannot recover detail lost to JPEG.

## 1. Check access on the VM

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
