"""Fixed library routing invariants shared by qB-aware workflows."""
from pathlib import Path

WESTERN_SERIES_ROOT = Path('/media/kyz/sshhlashtor/_ws')
EASTERN_SERIES_ROOT = Path('/media/kyz/sshglashtor/_es')
EASTERN_STAGING_ROOT = Path('/media/kyz/sshglashtor/_es2sort')
EASTERN_MOVIE_ROOT = Path('/media/kyz/sshglashtor/_em')

def validate_destination(value):
    path = Path(value)
    for index, part in enumerate(path.parts):
        if part.lower() == '_ws' and Path(*path.parts[:index + 1]) != WESTERN_SERIES_ROOT:
            raise ValueError('Western series must use ' + str(WESTERN_SERIES_ROOT) + '; refused destination ' + str(path))
        expected={'_es':EASTERN_SERIES_ROOT,'_es2sort':EASTERN_STAGING_ROOT,'_em':EASTERN_MOVIE_ROOT}.get(part.lower())
        if expected and Path(*path.parts[:index + 1])!=expected:
            kind = 'Eastern movie' if part.lower() == '_em' else 'Eastern series'
            raise ValueError(kind+' root must use '+str(expected)+'; refused destination '+str(path))

def validate_qbt_destination(endpoint, data):
    if not data: return
    endpoint = endpoint.split('?', 1)[0]
    if endpoint in ('/api/v2/torrents/setLocation', '/api/v2/torrents/add', '/api/v2/torrents/createCategory', '/api/v2/torrents/editCategory'):
        for key in ('location', 'savepath', 'savePath', 'downloadPath', 'download_path'):
            if data.get(key): validate_destination(data[key])
