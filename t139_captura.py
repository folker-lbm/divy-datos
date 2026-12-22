"""
T139, prueba del interruptor (rama t139-prueba, no se une a main): ejecuta pipeline.py igual que el flujo «Previsión»
pero sin escribir en ninguna API. Lo que se publicaría en cada una se guarda en $T139_CAPTURA/<host>/<clave>.json. Las
lecturas (lista de spots, partes anteriores, viento anterior) van a la API de verdad; con $T139_CAPTURA_PREVIA, las claves
que estén ahí capturadas se leen de ahí (la parte de Copernicus con las particiones, para probar el modo Open-Meteo).
"""
import json
import os
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import pipeline as P  # noqa: E402

OUT = Path(os.environ['T139_CAPTURA'])
PREVIA = os.environ.get('T139_CAPTURA_PREVIA')
host = lambda u: u.split('//')[1].split('/')[0]  # noqa: E731


def publish(urls, key, data):
    for base in urls:
        d = OUT / host(base)
        d.mkdir(parents=True, exist_ok=True)
        (d / f'{key}.json').write_text(json.dumps(data, ensure_ascii=False, separators=(',', ':')))
        print(f'  · (capturado, sin publicar) «{key}» para {base}')


_leer = P.api_request


def api_request(base, key, method='GET', body=None):
    if method != 'GET':
        raise RuntimeError('la prueba no escribe en ninguna API')
    if PREVIA and (Path(PREVIA) / host(base) / f'{key}.json').exists():
        return (Path(PREVIA) / host(base) / f'{key}.json').read_bytes()
    return _leer(base, key, method, body)


P.publish = publish
P.api_request = api_request
P.main()
