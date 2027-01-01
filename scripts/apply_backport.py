"""Apply qualified patches only to their exact pinned source."""
import hashlib
import json
from pathlib import Path
import sys


BACKPORTS = (
    ('watchdog-reset.json', '24663-watchdog-reset.patch'),
    ('config-subscriber.json', '24002-config-subscriber.patch'),
    ('recordings-query.json', 'recordings-query.patch'),
    ('event-cleanup-query.json', 'event-cleanup-query.patch'),
    ('event-cleanup-indexes.json', 'event-cleanup-indexes.patch'),
    ('tracker-lifecycle.json', 'tracker-lifecycle.patch'),
    ('stationary-lifecycle.json', 'stationary-lifecycle.patch'),
    ('camera-disable-lifecycle.json', 'camera-disable-lifecycle.patch'),
    ('cpu-enrichment-arena.json', 'cpu-enrichment-arena.patch'),
    ('cpu-arena-provider-options.json', 'cpu-arena-provider-options.patch'),
    ('live-view-lifecycle.json', 'live-view-lifecycle.patch'),
    ('live-view-idle-check.json', 'live-view-idle-check.patch'),
    ('region-grid-statistics.json', 'region-grid-statistics.patch'),
    ('region-grid-overlay.json', 'region-grid-overlay.patch'),
    ('preview-path-reference.json', 'preview-path-reference.patch'),
    ('recording-metadata-retention.json', 'recording-metadata-retention.patch'),
    ('recording-success-cache.json', 'recording-success-cache.patch'),
    ('24884-capture-stop-race.json', '24884-capture-stop-race.patch'),
    ('24659-websocket-writers.json', '24659-websocket-writers.patch'),
    ('24715-ipc-handler-errors.json', '24715-ipc-handler-errors.patch'),
    ('24715-region-grid-fallback.json', '24715-region-grid-fallback.patch'),
    ('24715-dispatcher-isolation.json', '24715-dispatcher-isolation.patch'),
    ('bounded-ffmpeg-stdout.json', 'bounded-ffmpeg-stdout.patch'),
    ('24146-detector-restart.json', '24146-detector-restart.patch'),
    ('jsmpeg-listener.json', 'jsmpeg-listener.patch'),
    ('jsmpeg-import-map.json', 'jsmpeg-import-map.patch'),
)


def apply(root, source_root=Path('/')):
    staged = {}
    applied = []
    for metadata_name, patch_name in BACKPORTS:
        metadata = json.loads((root / 'patches' / metadata_name).read_text())
        patch = (root / 'patches' / patch_name).read_bytes()
        if hashlib.sha256(patch).hexdigest() != metadata['patch_sha256']:
            raise ValueError('Recorded upstream patch changed')
        target = source_root / metadata['source_path'].lstrip('/')
        original = staged.get(target)
        if original is None:
            original = target.read_bytes()
        if hashlib.sha256(original).hexdigest() != metadata['before_sha256']:
            raise ValueError('Unsupported upstream source; review the backport before rebuilding')
        changed = original.decode()
        for replacement in metadata['replacements']:
            if changed.count(replacement['before']) != 1:
                raise ValueError('Upstream patch context is not unique')
            changed = changed.replace(replacement['before'], replacement['after'])
        if hashlib.sha256(changed.encode()).hexdigest() != metadata['after_sha256']:
            raise ValueError('Patched source does not match qualified output')
        staged[target] = changed.encode()
        applied.append(metadata)
    # Validate the complete sequence before changing an upstream file.
    for target, changed in staged.items():
        target.write_bytes(changed)
    return {'backports': applied}


if __name__ == '__main__':
    print(json.dumps(apply(Path(sys.argv[1]))))
