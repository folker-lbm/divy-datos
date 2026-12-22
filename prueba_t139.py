"""
T139, prueba del interruptor DIVY_T139 (rama t139-prueba, no se une a main), en el flujo «Experimento». Para cada grupo de
regiones lanza A LA VEZ dos pipeline.py completos (vía t139_captura.py, sin publicar nada): uno con la variable vacía y
otro con «pruebas». Después, los dos en modo Open-Meteo (el de «pruebas», leyendo las particiones de lo capturado).
Comprueba que lo que iría a producción (joindivy.com) es idéntico, que lo de divy-staging solo cambia en las columnas
fE, k, minReg y tD, «t139» y las particiones, y mide cuánto tarda cada uno. Resultado: salida/t139-prueba.json.
Grupos: T139_GRUPOS («es;caribe sudamerica») o, por defecto, solo «es».
"""
import json
import os
import shutil
import subprocess
import sys
import time
from pathlib import Path

RAIZ = Path(__file__).resolve().parent
OUT = RAIZ / 'salida'
URLS = ['https://joindivy.com', 'https://divy-staging.divy-api.workers.dev']
GRUPOS = [g.split() for g in os.environ.get('T139_GRUPOS', 'es').split(';')]
COLS = {'fE', 'k', 'minReg', 'tD'}


def copia(nombre):
    d = Path('/tmp/t139') / nombre
    if d.exists():
        shutil.rmtree(d)
    shutil.copytree(RAIZ, d, ignore=shutil.ignore_patterns('.git', 'salida', '.venv', '__pycache__'))
    return d


def lanzar(d, modo, grupo, t139, previa=None):
    # Las variables que producción tiene encendidas (gh variable list, 22 dic), como las pasa prevision.yml.
    prod = {'DIVY_MAREA': '1', 'DIVY_SUMAR_MAREA': '1', 'DIVY_MAREA_FUENTE': 'stofs', 'DIVY_ECMWF01': '1',
            'DIVY_CORRIENTE_LEJOS': '1', 'DIVY_RESPALDO_LEJOS': '1'}
    env = {**os.environ, **prod, 'DIVY_T139': t139, 'T139_CAPTURA': str(d / f'captura-{modo}')}
    if previa:
        env['T139_CAPTURA_PREVIA'] = str(previa)
    log = open(OUT / f'log-{d.name}-{modo}.txt', 'w')
    cmd = [sys.executable, '-I', 't139_captura.py', '--modo', modo, '--regiones', *grupo, '--cupo-om', '200', '--forzar', '--publicar', *URLS]
    return subprocess.Popen(cmd, cwd=d, env=env, stdout=log, stderr=subprocess.STDOUT), time.time()


def esperar(procs):
    out = {}
    for k, (p, t) in procs.items():
        p.wait()
        out[k] = {'rc': p.returncode, 'segundos': round(time.time() - t)}
    return out


def diferencias(a, b, ruta='', out=None, ignorar=()):
    out = [] if out is None else out
    if len(out) >= 30:
        return out
    if isinstance(a, dict) and isinstance(b, dict):
        for k in sorted(set(a) | set(b)):
            if k in ignorar:
                continue
            if k not in a or k not in b:
                out.append(f'{ruta}/{k}: solo en {"b" if k not in a else "a"}')
            else:
                diferencias(a[k], b[k], f'{ruta}/{k}', out, ignorar)
    elif isinstance(a, list) and isinstance(b, list) and len(a) == len(b):
        for i, (x, y) in enumerate(zip(a, b)):
            diferencias(x, y, f'{ruta}[{i}]', out, ignorar)
    elif a != b:
        out.append(f'{ruta}: {str(a)[:60]} != {str(b)[:60]}')
    return out


def comparar(off, pru):
    res = {}
    for host in ('joindivy.com', 'divy-staging.divy-api.workers.dev'):
        a_dir, b_dir = off / host, pru / host
        for f in sorted(a_dir.glob('*.json')) if a_dir.exists() else []:
            g = b_dir / f.name
            r = res.setdefault(f'{host}/{f.name}', {'KB': f.stat().st_size // 1024})
            if not g.exists():
                r['falta'] = True
                continue
            r['KBpruebas'] = g.stat().st_size // 1024
            r['bytesIguales'] = f.read_bytes() == g.read_bytes()
            if not r['bytesIguales']:
                a, b = json.loads(f.read_text()), json.loads(g.read_text())
                r['diferencias'] = diferencias(a, b)
                if host != 'joindivy.com':
                    r['diferenciasSinT139'] = diferencias(a, b, ignorar=COLS | {'t139', 'trenes'})
                    sp = b.get('spots', {})
                    r['spotsConColumnas'] = sum(1 for v in sp.values() if isinstance(v, dict) and 'fE' in v)
                    r['spotsConParticiones'] = sum(1 for v in sp.values() if isinstance(v, dict) and 'trenes' in v)
                    r['horasConFE'] = sum(sum(x is not None for x in v['fE']) for v in sp.values() if isinstance(v, dict) and 'fE' in v)
                    if 't139' in b:
                        r['t139'] = b['t139']
    return res


def main():
    OUT.mkdir(exist_ok=True)
    resumen = {'grupos': {}}
    for grupo in GRUPOS:
        nombre = '-'.join(grupo)
        off, pru = copia(f'off-{nombre}'), copia(f'pruebas-{nombre}')
        print(f'== {nombre}: completo, apagado y «pruebas» a la vez', flush=True)
        t_c = esperar({'apagado': lanzar(off, 'completo', grupo, ''), 'pruebas': lanzar(pru, 'completo', grupo, 'pruebas')})
        c = comparar(off / 'captura-completo', pru / 'captura-completo')
        print(json.dumps(t_c), flush=True)
        print(f'== {nombre}: Open-Meteo, apagado y «pruebas» a la vez', flush=True)
        # Las dos leen la parte de Copernicus de su propia ejecución completa (la de producción no está publicada).
        t_o = esperar({'apagado': lanzar(off, 'open-meteo', grupo, '', previa=off / 'captura-completo'),
                       'pruebas': lanzar(pru, 'open-meteo', grupo, 'pruebas', previa=pru / 'captura-completo')})
        o = comparar(off / 'captura-open-meteo', pru / 'captura-open-meteo')
        print(json.dumps(t_o), flush=True)
        resumen['grupos'][nombre] = {'completo': {'tiempos': t_c, 'claves': c}, 'openMeteo': {'tiempos': t_o, 'claves': o}}
        # Lo capturado de staging con «pruebas», para revisarlo a mano.
        for modo in ('completo', 'open-meteo'):
            src = pru / f'captura-{modo}' / 'divy-staging.divy-api.workers.dev'
            if src.exists():
                shutil.copytree(src, OUT / f'staging-{nombre}-{modo}', dirs_exist_ok=True)
    (OUT / 't139-prueba.json').write_text(json.dumps(resumen, ensure_ascii=False, indent=1))
    print(json.dumps(resumen, ensure_ascii=False, indent=1)[:6000])


if __name__ == '__main__':
    main()
