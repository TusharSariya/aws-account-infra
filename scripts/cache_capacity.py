"""Fail closed before allocating cache storage; retained PVs remain commitments."""
import time
from kueue_capacity import quantity


def verify_cache_storage(guest, physical, volumes, config, pvs, now=None):
    now = time.time() if now is None else now
    def sample(values, name, identity):
        item = values[name]
        percent = item.get('used_percent')
        if (item.get('identity') != identity or item.get('healthy') is not True
                or not 0 <= now - item['measured_at'] <= 90
                or type(percent) not in (int, float)
                or not 0 <= percent <= 100):
            raise ValueError('Fresh healthy cache capacity sample required: ' + name)
        return item

    def capacity(values, name, identity):
        item = sample(values, name, identity)
        if item['used_percent'] >= 80:
            raise ValueError('Fresh healthy cache capacity below 80% required: ' + name)
        return item

    fs = capacity(guest, 'filesystem.bytes', config['filesystemUUID'])
    capacity(guest, 'filesystem.inodes', config['filesystemUUID'])
    data = capacity(physical, 'pool.data', config['physicalPool'])
    capacity(physical, 'pool.metadata', config['physicalPool'])
    if sum(quantity(v['size']) for v in volumes.values()) != 64 * 1024**3:
        raise ValueError('Cache must remain bounded to 64 GiB')
    for name, volume in volumes.items():
        item = sample(guest, 'cache.' + name, str(volume['project']))
        if item['hard_limit_bytes'] != quantity(volume['size']):
            raise ValueError('Actual XFS cache quota differs: ' + name)
    # Include Released/Retain PVs: deleting a claim never frees its data.
    # Rollback volumes on 01 are separate physical commitments. Only ignore
    # volumes pinned exclusively to 01, counting ambiguous placement in full.
    rollback = {"required": {"nodeSelectorTerms": [{"matchExpressions": [
        {"key": "kubernetes.io/hostname", "operator": "In", "values": ["talos-worker-01"]}
    ]}]}}
    existing = set()
    committed = 0
    for pv in pvs:
        spec = pv['spec']
        if spec.get('nodeAffinity') == rollback:
            continue
        path = (spec.get('local') or spec.get('hostPath') or {}).get('path', '')
        if path.startswith('/var/mnt/local-path-provisioner/'):
            existing.add(path)
            committed += quantity(spec['capacity']['storage'])
    additional = sum(quantity(v['size']) for v in volumes.values()
                     if '/var/mnt/local-path-provisioner/' + v['path'] not in existing)
    total = committed + additional
    # Conservatively reserve all commitments again against free physical space.
    # Do not infer available bytes from thin virtual-disk capacity.
    if total + 8 * 1024**3 > min(fs['available_bytes'], data['available_bytes']):
        raise ValueError('Retained volumes plus cache and physical headroom do not fit')
    return {'committed_bytes': str(total), 'cache_bytes': str(64 * 1024**3),
            'filesystem_available_bytes': fs['available_bytes'], 'thin_pool_available_bytes': data['available_bytes']}
