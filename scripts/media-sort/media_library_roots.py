"""Fixed library routing invariants shared by qB-aware workflows."""
from pathlib import Path
import re

WESTERN_SERIES_ROOT = Path('/media/kyz/sshhlashtor/_ws')
WESTERN_STAGING_ROOT = WESTERN_SERIES_ROOT.parent / '_ws2sort'
WESTERN_MOVIE_ROOT = Path('/media/kyz/sshglashtor')
WESTERN_SEQUELS_ROOT = WESTERN_MOVIE_ROOT / '_wSequels'
EASTERN_SERIES_ROOT = Path('/media/kyz/sshglashtor/_es')
EASTERN_STAGING_ROOT = Path('/media/kyz/sshglashtor/_es2sort')
EASTERN_MOVIE_ROOT = Path('/media/kyz/sshglashtor/_em')
INDONESIAN_ROOT = Path('/media/kyz/sshglashtor/_iu')

def validate_destination(value):
    path = Path(value)
    for index, part in enumerate(path.parts):
        current = Path(*path.parts[:index + 1])
        western = {'_ws': WESTERN_SERIES_ROOT, '_ws2sort': WESTERN_STAGING_ROOT}.get(part.lower())
        if western and current != western:
            raise ValueError('Western series must use ' + str(western) + '; refused destination ' + str(path))
        expected={'_es':EASTERN_SERIES_ROOT,'_es2sort':EASTERN_STAGING_ROOT,'_em':EASTERN_MOVIE_ROOT}.get(part.lower())
        if expected and Path(*path.parts[:index + 1])!=expected:
            kind = 'Eastern movie' if part.lower() == '_em' else 'Eastern series'
            raise ValueError(kind+' root must use '+str(expected)+'; refused destination '+str(path))
        if part.lower() == '_iu' and current != INDONESIAN_ROOT:
            raise ValueError('Indonesian root must use ' + str(INDONESIAN_ROOT) + '; refused destination ' + str(path))
        if part.lower() == '_wsequels' and current != WESTERN_SEQUELS_ROOT:
            raise ValueError('Western movie root must use ' + str(WESTERN_SEQUELS_ROOT) + '; refused destination ' + str(path))
        if re.fullmatch(r'_w\d{4}', part, re.IGNORECASE) and current != WESTERN_MOVIE_ROOT / part:
            raise ValueError('Western movie root must use ' + str(WESTERN_MOVIE_ROOT / part) + '; refused destination ' + str(path))

def validate_qbt_destination(endpoint, data):
    if not data: return
    endpoint = endpoint.split('?', 1)[0]
    if endpoint in ('/api/v2/torrents/setLocation', '/api/v2/torrents/add', '/api/v2/torrents/createCategory', '/api/v2/torrents/editCategory'):
        for key in ('location', 'savepath', 'savePath', 'downloadPath', 'download_path'):
            if data.get(key): validate_destination(data[key])
