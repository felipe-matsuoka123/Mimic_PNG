"""Allow only the byte-equivalent writer extraction to resume older DICOM runs."""
import json

BEFORE = '874e5f9ce9a7c54a916c14c7b717c54ea07caaab624c2e6b10f7461fe3e35948'
AFTER = 'dcb17685786e84c805392bd17e0f3dc536dd2f1f05e812ac5603c1c564fef57a'


def resume_dicom(bucket, out, config):
    header = bucket.blob(out+'run.json')
    if config['code']['brax/convert.py'] == AFTER and header.exists():
        previous = json.loads(header.download_as_bytes())
        if previous['code'].get('brax/convert.py') == BEFORE:
            # write_shards still checks the entire config and the per-TAR run hash.
            config['code']['brax/convert.py'] = BEFORE
