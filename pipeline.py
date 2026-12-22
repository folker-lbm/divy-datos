"""
Proceso de datos de Divy: genera la previsión real por spot para la app.

Fuentes (ver INVESTIGACION-DATOS.md):
  · Oleaje y viento hora a hora: Open-Meteo (Marine DWD/MFWAM y Forecast), por spot.
  · Perfil de temperatura por profundidad (diario): Copernicus MEDSEA 3D en el Mediterráneo, IBI 3D en el Atlántico
    ibérico y el GLOBAL (1/12°) en el resto del mundo.
  · Corriente a ~10 m (horaria): Copernicus IBI en toda España y MEDSEA en el Mediterráneo; fuera, el GLOBAL (cada 6 h,
    interpolado a horas). En la celda de mar más cercana.
  · Viento: ICON-EU en Europa; fuera, ICON global y, de respaldo, ECMWF Open Data (viento.py).
Catálogo mundial (14 oct): cada spot tiene una región de previsión y la salida se publica por regiones («actual-<región>»;
España sigue en «actual»). Con --muestra se prueba con la muestra mundial de la API sin publicar nada.
  · Avisos oficiales: AEMET (CAP con contornos), en cada ejecución (avisos.py).
  · Boyas: Copernicus In Situ global, la más cercana a cada spot (boyas.py), en cada ejecución.
  · Turbidez Kd490 por satélite (diaria, días nublados = sin dato), alrededor de cada spot: Copernicus OLCI 300 m en el
    Mediterráneo y multisensor 1 km en el Atlántico (NRT).

Los spots salen del catálogo de la app: los 6 de Cabo de Palos de mock.ts y el catálogo de toda España (spots.json,
generado por herramientas/spots/catalogo.py). Copernicus se descarga por ZONAS (grupos de spots cercanos).

Dos modos (PLAN-MVP.md, fase 2; se ejecutan en GitHub Actions, .github/workflows/prevision.yml):
  · completo (una vez al día): Copernicus + Open-Meteo. Guarda aparte la parte de Copernicus («copernicus»,
    con 24 h más de horizonte) para poder recombinarla después.
  · open-meteo (cada 6 h): solo oleaje y viento, recombinados con la última parte de Copernicus publicada.
Salida: la previsión completa («actual», 72 h hacia atrás y 72 h hacia delante, en UTC) en salida/prevision.json y,
con --publicar, en la API de Divy (PUT /api/interno/prevision/<clave>, con el token DIVY_FORECAST_TOKEN).
Uso:    .venv/bin/python -I pipeline.py [--modo completo|open-meteo] [--publicar https://joindivy.com ...]
Credenciales de Copernicus: las guardadas con `copernicusmarine login` o las variables
COPERNICUSMARINE_SERVICE_USERNAME y COPERNICUSMARINE_SERVICE_PASSWORD (en GitHub, como secretos).
Si una fuente falla, la previsión se genera igualmente con esos datos a null y un aviso en «warnings».
"""
import argparse
import json
import math
import os
import sys
import urllib.request
from datetime import datetime, timedelta, timezone
from pathlib import Path

import numpy as np

ROOT = Path(__file__).resolve().parents[2]
CATALOG = ROOT / 'app/src/data/cabo-de-palos.json'  # los 6 de Cabo de Palos revisados a mano (antes en mock.ts)
CATALOG_ES = ROOT / 'app/src/data/spots.json'
CATALOG_WORLD = ROOT / 'herramientas/spots/mundo'  # <región>.json, generados con herramientas/spots/mundo.py
OUT_DIR = Path(__file__).resolve().parent / 'salida'
# Horas extra de Copernicus en el modo completo: la previsión de las 6 h siguientes reutiliza esta parte.
COP_EXTRA_H = 24
PAD = 0.15  # margen (°) alrededor de cada zona para encontrar la celda de mar
SAT_BOX = (0.09, 0.11)
HR_BOX = (0.009, 0.011)
# Días de satélite hacia atrás (3 nov): los mismos que acepta la app para la visibilidad (VIS_MAX_DIAS, synthesis.ts).
# Antes eran 4: cuando Copernicus dejó de publicar el global el 30 oct (OC-1116), su último día salió de la ventana el
# 3 nov y fuera del Mediterráneo el satélite de Copernicus se quedó vacío, aunque la app aún podía usar ese día.
SAT_DIAS = 7
# Un producto de satélite cuyo último día publicado tiene más de estos días se considera parado (vigilancia, 3 nov). Lo
# normal es 1–2 días; mira la fecha del producto, no las nubes.
SAT_PARADO_DIAS = 3
WAVE_MAX_KM = 10  # celda de mar del modelo de oleaje como mucho a 10 km; si no, Open-Meteo para ese spot  # ~1 km alrededor del spot para la turbidez de 100 m  # medio lado (lat, lon) de la zona de satélite alrededor de cada spot (~20 km, como en el backtest)
warnings: list[str] = []
# Región de previsión de cada spot (catálogo mundial, 14 oct): la app descarga solo la región que mira. Los spots sin
# región (todo el catálogo de España de hoy) son «es», que también se publica como «actual» para la app anterior.
REGION: dict[str, str] = {}
GLOBAL_ZONE = 3.0  # lado (°) de las zonas de los modelos globales (rejilla de 9 km): menos peticiones que con 1°


def spain_catalog():
    """Catálogo de España completo (Cabo de Palos y el resto), como lo tiene la app."""
    return json.loads(CATALOG.read_text()) + json.loads(CATALOG_ES.read_text())


def world_catalog():
    """Catálogo mundial (fuera de España) por regiones: {región: [spots]}."""
    return {f.stem: json.loads(f.read_text()) for f in sorted(CATALOG_WORLD.glob('*.json'))} if CATALOG_WORLD.exists() else {}


def spots_from_catalog(api=None, world=False):
    """Spots y coordenadas desde el catálogo de la app (una sola fuente de verdad). El proceso se ejecuta en un repositorio
    público aparte, sin la app (14 oct): ahí la lista se pide a la API de Divy, donde la sube el repositorio de la app."""
    if not CATALOG.exists():
        if not api:
            sys.exit('Sin el catálogo de la app: indica --publicar para leer los spots de la API de Divy')
        return from_list(json.loads(api_request(api, 'spots'))['spots'])
    spots = {}
    for s in spain_catalog():
        spots[s['id']] = (s['coord']['lat'], s['coord']['lng'])
    if world:
        for region, items in world_catalog().items():
            for s in items:
                spots[s['id']] = (s['coord']['lat'], s['coord']['lng'])
                REGION[s['id']] = region
    return spots


def from_list(items):
    """Spots de una lista de la API ({id, lat, lng, region?}); guarda su región en REGION."""
    for s in items:
        REGION[s['id']] = s.get('region') or 'es'
    return {s['id']: (s['lat'], s['lng']) for s in items}


def region_of(sid):
    return REGION.get(sid, 'es')


IBI_BOX = (26.0, 56.0, -19.0, 5.0)  # lat mín, lat máx, lon mín, lon máx del modelo IBI (incluye Canarias)
# Modelos regionales del resto de mares europeos (15 oct, homogeneizar el mundo): noroeste europeo (~1,5 km), Báltico
# (~2 km) y mar Negro (2,5 km). Su corriente va en la columna «reg» (regional), como MEDSEA e IBI para la app.
NWS_BOX = (46.0, 62.7, -16.0, 13.0)
BAL_BOX = (53.0, 65.9, 10.0, 30.2)  # al este de 10° E: el Kattegat y el Skagerrak quedan en el del noroeste
BLK_BOX = (40.5, 47.3, 27.3, 42.0)
inside = lambda box, pos: box[0] <= pos[0] <= box[1] and box[2] <= pos[1] <= box[3]  # noqa: E731


def kind(pos):
    """Modelo físico de la zona: MEDSEA (Mediterráneo), IBI (Atlántico ibérico y Canarias), los del noroeste europeo,
    Báltico y mar Negro, o el global (resto del mundo)."""
    if is_med(pos):
        return 'med'
    if inside(IBI_BOX, pos):
        return 'ibi'
    if inside(BAL_BOX, pos):
        return 'bal'
    if inside(NWS_BOX, pos):
        return 'nws'
    if inside(BLK_BOX, pos):
        return 'blk'
    return 'glo'


def is_med(pos):
    """Mediterráneo (MEDSEA y satélite MED): al este del Estrecho y al oeste de Oriente Próximo (36,3° E), sin Canarias,
    el Cantábrico ni el mar Negro. Antes del catálogo mundial bastaba con la latitud: Japón caía «en el Mediterráneo»."""
    la, lo = pos
    if not (-5.4 < lo < 36.3 and 30.2 < la < 45.9):
        return False
    return not (la > 40.9 and lo > 26.9)  # mar Negro y mar de Mármara


def zones(spots, size=1.0):
    """Agrupa spots cercanos para descargar Copernicus por zonas: cajas de `size` grados con los modelos regionales y de
    GLOBAL_ZONE con el global (sus celdas son más grandes). Cada zona es de un solo modelo (`kind`)."""
    out = []
    for sid, (la, lo) in sorted(spots.items(), key=lambda kv: (kv[1][1], kv[1][0])):
        k = kind((la, lo))
        lim = GLOBAL_ZONE if k == 'glo' else size
        for z in out:
            b = z['box']
            nb = (min(b[0], la), max(b[1], la), min(b[2], lo), max(b[3], lo))
            if nb[1] - nb[0] <= lim and nb[3] - nb[2] <= lim and z['kind'] == k:
                z['box'], z['ids'] = nb, z['ids'] + [sid]
                break
        else:
            out.append({'box': (la, la, lo, lo), 'ids': [sid], 'kind': k})
    for z in out:
        b = z['box']
        z['bounds'] = dict(minimum_latitude=b[0] - PAD, maximum_latitude=b[1] + PAD, minimum_longitude=b[2] - PAD, maximum_longitude=b[3] + PAD)
        z['med'] = z['kind'] == 'med'
        # ¿Toda la zona dentro de IBI? (en el Mediterráneo, IBI solo llega a Baleares; antes se pedía en todas)
        z['inIbi'] = all(IBI_BOX[0] <= spots[s][0] <= IBI_BOX[1] and IBI_BOX[2] <= spots[s][1] <= IBI_BOX[3] for s in z['ids'])
    return out


def km(a, b):
    la1, lo1, la2, lo2 = map(math.radians, (*a, *b))
    d = math.sin((la2 - la1) / 2) ** 2 + math.cos(la1) * math.cos(la2) * math.sin((lo2 - lo1) / 2) ** 2
    return 2 * 6371 * math.asin(math.sqrt(d))


def get_json(url, tries=4):
    """GET JSON con reintentos: ante «demasiadas peticiones» (429) o un fallo de red, espera y vuelve a probar."""
    import time
    for n in range(tries):
        try:
            with urllib.request.urlopen(url, timeout=60) as r:
                return json.load(r)
        except Exception as e:  # noqa: BLE001
            if n == tries - 1:
                raise
            wait = 65 if '429' in str(e) else 10 * (n + 1)
            print(f'    reintento en {wait} s ({str(e)[:60]})')
            time.sleep(wait)


def clean(v, nd=2):
    # Los modelos de Copernicus vienen en float32, que no es `float`: su NaN pasaba tal cual al JSON y la API rechazaba
    # la parte entera (400 al publicar «copernicus-es» y «copernicus-med» en staging, 3 nov).
    if v is None:
        return None
    v = float(v)
    return round(v, nd) if math.isfinite(v) else None


OM_BATCH = 100  # spots por petición a Open-Meteo (una URL con 500 coordenadas es demasiado larga)
# Plan gratuito de Open-Meteo: 600 llamadas/min, 5.000/h y 10.000/día, y cada coordenada cuenta como una llamada. Un lote
# de 100 spots en dos APIs son ~200: se espera entre lotes para quedar por debajo de 600/min.
OM_PAUSE_S = 25
# Spots que se pueden pedir a Open-Meteo en cada ejecución (10.000 llamadas/día entre 8 ejecuciones, con margen).
OM_MAX_PER_RUN = 1100
OM_LIMITE_DIA = 10_000  # plan gratuito y no comercial de Open-Meteo (T38)


def open_meteo(spots, start, end, marine_for=None, wind_for=None):
    """Viento (y oleaje y corriente de respaldo) hora a hora por spot (UTC), por lotes. `marine_for`: spots que necesitan
    la API marina (los que no tienen oleaje o corriente de Copernicus); `wind_for`: los que necesitan viento (fuera de
    ICON-EU, viento.py); None = todos."""
    out = {sid: {} for sid in spots}
    ids = list(spots)
    import time
    for k in range(0, len(ids), OM_BATCH):
        batch = ids[k:k + OM_BATCH]
        if not any((marine_for is None or sid in marine_for) or (wind_for is None or sid in wind_for) for sid in batch):
            continue
        if k:
            time.sleep(OM_PAUSE_S)
        mbatch = [sid for sid in batch if marine_for is None or sid in marine_for]
        mlats = ','.join(str(spots[sid][0]) for sid in mbatch)
        mlons = ','.join(str(spots[sid][1]) for sid in mbatch)
        mcommon = f'latitude={mlats}&longitude={mlons}&timezone=GMT&start_hour={start:%Y-%m-%dT%H:00}&end_hour={end:%Y-%m-%dT%H:00}'
        try:
            if not mbatch:
                raise StopIteration
            # Además del oleaje, la corriente superficial (tercera vía de corriente, sin cuenta: si Copernicus faltara del
            # todo) y la temperatura del agua en superficie (14 oct).
            marine = get_json(f'https://marine-api.open-meteo.com/v1/marine?{mcommon}&hourly=wave_height,wave_direction,wave_period,ocean_current_velocity,ocean_current_direction,sea_surface_temperature&cell_selection=sea')
            for sid, m in zip(mbatch, marine if isinstance(marine, list) else [marine]):
                h = m['hourly']
                for t, hs, d, tp, cv, cd, sst in zip(h['time'], h['wave_height'], h['wave_direction'], h['wave_period'],
                                                      h['ocean_current_velocity'], h['ocean_current_direction'], h['sea_surface_temperature']):
                    out[sid].setdefault(t, {}).update(hs=clean(hs), dir=clean(d, 0), tp=clean(tp, 1), cOm=clean(cv, 2), cOmDir=clean(cd, 0), sst=clean(sst, 1))
        except StopIteration:
            pass
        except Exception as e:  # noqa: BLE001
            warnings.append(f'Open-Meteo Marine (lote {k // OM_BATCH + 1}): {e}')
        wbatch = [sid for sid in batch if wind_for is None or sid in wind_for]
        common = f'latitude={",".join(str(spots[sid][0]) for sid in wbatch)}&longitude={",".join(str(spots[sid][1]) for sid in wbatch)}&timezone=GMT&start_hour={start:%Y-%m-%dT%H:00}&end_hour={end:%Y-%m-%dT%H:00}'
        if not wbatch:
            continue
        try:
            weather = get_json(f'https://api.open-meteo.com/v1/forecast?{common}&hourly=wind_speed_10m,wind_gusts_10m,wind_direction_10m&wind_speed_unit=kmh')
            for sid, w in zip(wbatch, weather if isinstance(weather, list) else [weather]):
                h = w['hourly']
                for t, sp_, g, d in zip(h['time'], h['wind_speed_10m'], h['wind_gusts_10m'], h['wind_direction_10m']):
                    out[sid].setdefault(t, {}).update(wind=clean(sp_, 0), gust=clean(g, 0), wdir=clean(d, 0))
        except Exception as e:  # noqa: BLE001
            warnings.append(f'Open-Meteo Forecast (lote {k // OM_BATCH + 1}): {e}')
    return out


def nearest_sea_cell(da, pos):
    """(índice lat, índice lon, distancia km) de la celda con dato más cercana a `pos`."""
    sea = np.isfinite(da.values)
    best = None
    for i, la in enumerate(da.latitude.values):
        for j, lo in enumerate(da.longitude.values):
            if sea[i, j]:
                d = km(pos, (float(la), float(lo)))
                if best is None or d < best[2]:
                    best = (i, j, d)
    return best


COP_AUTH = 'https://auth.marine.copernicus.eu/realms/MIS/.well-known/openid-configuration'


def copernicus_up():
    """¿Responde el servidor de acceso de Copernicus? Si no, no tiene sentido intentar cada zona (13 oct: caída)."""
    try:
        with urllib.request.urlopen(COP_AUTH, timeout=20) as r:
            return r.status == 200
    except Exception as e:  # noqa: BLE001
        warnings.append(f'Copernicus: el servidor de acceso no responde ({str(e)[:80]})')
        return False


# Último día publicado de cada producto de satélite en esta ejecución (None: no se pudo leer o no llega a la ventana).
SAT_LATEST: dict = {}


def copernicus(spots, start, end, direct=False, sat_start=None):
    """Corriente, perfiles y satélite por zonas. `direct`: leer de la nube de Copernicus sin su servidor de acceso (arco.py).
    `sat_start`: desde cuándo se piden los días de satélite (por defecto, el día antes de `start`)."""
    import copernicusmarine as cm

    import xarray as xr

    sys.path.insert(0, str(Path(__file__).resolve().parent))
    from arco import open_arco

    opener = open_arco if direct else cm.open_dataset
    if direct:
        print('Copernicus: lectura directa (servidor de acceso caído)')

    res = {sid: {'currents': {}, 'waves': {}, 'profiles': [], 'seaCell': {}, 'satellite': [], 'hr': []} for sid in spots}
    t0, t1 = start.strftime('%Y-%m-%dT%H:00:00'), end.strftime('%Y-%m-%dT%H:00:00')
    s0 = (start - timedelta(days=1)).strftime('%Y-%m-%dT00:00:00')
    sat0 = (sat_start or start - timedelta(days=1)).strftime('%Y-%m-%dT00:00:00')
    zs = zones(spots)
    print(f'{len(spots)} spots en {len(zs)} zonas')

    def each_zone(label, ds_id, kinds, fn, zonas=None, **kw):
        """Descarga `ds_id` en las zonas cuyo modelo está en `kinds` ({'med', 'ibi', 'glo'}; None = todas; o una
        función que recibe la zona). `zonas`: otras zonas en lugar de las de todos los spots (el puente de la corriente)."""
        # Las zonas se leen en paralelo (son descargas): la lectura directa tardaba 75 min de una en una (14 oct).
        from concurrent.futures import ThreadPoolExecutor

        def one(n, z):
            # Si el servidor de acceso falla a mitad (15 oct: con los seis grupos en paralelo, uno recibió un rechazo y
            # se quedó sin temperatura ni satélite), el resto se lee directamente de su nube, sin servidor de acceso.
            auth_down = not direct and any('CouldNotConnectToAuthenticationSystem' in w for w in warnings)
            try:
                try:
                    ds = (open_arco if auth_down else opener)(dataset_id=ds_id, **kw, **z['bounds'])
                except Exception as e:  # noqa: BLE001
                    if direct or auth_down or 'CouldNotConnectToAuthenticationSystem' not in f'{type(e).__name__} {e}':
                        raise
                    warnings.append(f'Copernicus: el servidor de acceso falla ({label}); se sigue con la lectura directa')
                    ds = open_arco(dataset_id=ds_id, **kw, **z['bounds'])
                fn(ds, z)
            except Exception as e:  # noqa: BLE001
                warnings.append(f'Copernicus {label} (zona {n + 1}: {", ".join(z["ids"][:2])}…): {type(e).__name__} {str(e)[:160]}')

        ok = kinds if callable(kinds) else (lambda z: kinds is None or z['kind'] in kinds)
        todo = [(n, z) for n, z in enumerate(zs if zonas is None else zonas) if ok(z)]
        if not todo:
            return
        with ThreadPoolExecutor(max_workers=6) as pool:
            list(pool.map(lambda a: one(*a), todo))
        print('  ·', label)

    # Corriente horaria a ~10 m: IBI en todas partes, MEDSEA en el Mediterráneo. Fuera, el global (cada 6 h, que se
    # reparte hora a hora interpolando u y v).
    def currents(tag):
        def fn(ds, z):
            u, v = ds.uo.isel(depth=0).load(), ds.vo.isel(depth=0).load()
            if tag == 'glo':
                # Interpolación lineal a horas con numpy (xarray.interp necesita scipy, que no está en el entorno).
                t_in = u.time.values.astype('datetime64[s]').astype(np.int64)
                hourly = np.arange(u.time.values[0], u.time.values[-1] + np.timedelta64(1, 'h'), np.timedelta64(1, 'h'))
                t_out = hourly.astype('datetime64[s]').astype(np.int64)
                lerp = lambda a: np.apply_along_axis(lambda col: np.interp(t_out, t_in, col), 0, a)  # noqa: E731
                u = xr.DataArray(lerp(u.values), coords={'time': hourly, 'latitude': u.latitude, 'longitude': u.longitude}, dims=('time', 'latitude', 'longitude'))
                v = xr.DataArray(lerp(v.values), coords={'time': hourly, 'latitude': v.latitude, 'longitude': v.longitude}, dims=('time', 'latitude', 'longitude'))
            sp = np.hypot(u, v) * 3.6  # km/h
            # Dirección hacia la que va la corriente (grados desde el norte, como en la brújula de la app).
            dr = (np.degrees(np.arctan2(u, v)) + 360) % 360
            for sid in z['ids']:
                cell = nearest_sea_cell(sp.isel(time=0), spots[sid])
                if cell is None:
                    continue
                i, j, d = cell
                res[sid]['seaCell'][tag] = round(d, 1)
                for t, val, ang in zip(sp.time.values, sp.isel(latitude=i, longitude=j).values, dr.isel(latitude=i, longitude=j).values):
                    h = res[sid]['currents'].setdefault(str(t)[:13] + ':00', {})
                    h[tag] = clean(val)
                    h[tag + 'Dir'] = clean(ang, 0)
        return fn

    cur = dict(variables=['uo', 'vo'], start_datetime=t0, end_datetime=t1, minimum_depth=8, maximum_depth=12)
    each_zone('corrientes med', 'cmems_mod_med_phy-cur_anfc_4.2km-3D_PT1H-m', {'med'}, currents('med'), **cur)
    each_zone('corrientes ibi', 'cmems_mod_ibi_phy_anfc_0.027deg-3D_PT1H-m', lambda z: z['inIbi'], currents('ibi'), **cur)
    each_zone('corrientes noroeste', 'cmems_mod_nws_phy-cur_anfc_1.5km-3D_PT1H-i', {'nws'}, currents('reg'), **cur)
    each_zone('corrientes báltico', 'cmems_mod_bal_phy_anfc_PT1H-i', {'bal'}, currents('reg'), **cur)
    each_zone('corrientes mar Negro', 'cmems_mod_blk_phy-cur_anfc_2.5km_PT1H-m', {'blk'}, currents('reg'), **cur)
    each_zone('corrientes global', 'cmems_mod_glo_phy-cur_anfc_0.083deg_PT6H-i', {'glo'}, currents('glo'), **cur)
    # Puente de la corriente (23 nov, sin aprobar): en Europa, los spots cuya celda de mar regional (MEDSEA, IBI o los del
    # norte) queda a más de 3 km se quedaban sin corriente: la app la descarta (MAX_CELL_KM de forecast-data.ts) y, como
    # el proceso sí la tiene, tampoco piden el respaldo de Open-Meteo. Eran unos 350 spots el 23 nov (80 en España, 53 de
    # ellos en Canarias). Con DIVY_CORRIENTE_LEJOS=1 reciben la corriente global con la marea sumada (cMar), como el resto
    # del mundo; la 1.2 la acepta con la celda global a 10 km o menos. Solo «mar»: «glo» se quita después de sumar la
    # marea, para que la 1.1, el resumen y las páginas web (que leen cGlo) no cambien (arreglo 9 de T144). Quedan fuera
    # los spots con lo habitual de un modelo regional en corriente-spots.json (los que no llevan «marea»): si su descarga
    # regional falla en una ejecución, no deben compararse con la global. Los que tienen lo habitual de la cadena global
    # (con «marea»; p. ej., los de mar abierto del puente, que en Europa también llevan «rojo») sí entran. La corriente
    # regional sigue en su columna. Sin la variable, nada cambia.
    puente = set()
    if CORRIENTE_LEJOS:
        try:
            con_hab = {sid for sid, c in json.loads(CORRIENTE_SPOTS.read_text()).items() if c.get('hab') and 'marea' not in c}
        except Exception as e:  # noqa: BLE001 — sin el fichero no se sabe quién tiene lo habitual: no se aplica
            warnings.append(f'Puente de la corriente: sin {CORRIENTE_SPOTS.name} ({type(e).__name__}); no se aplica')
            con_hab = None
        if con_hab is not None:
            lejos = {sid: spots[sid] for sid in spots if kind(spots[sid]) != 'glo' and sid not in con_hab and not any(
                res[sid]['seaCell'].get(k) is not None and res[sid]['seaCell'][k] <= LEJOS_KM for k in ('med', 'ibi', 'reg'))}
            if lejos:
                each_zone('corrientes global (puente)', 'cmems_mod_glo_phy-cur_anfc_0.083deg_PT6H-i', None, currents('glo'),
                          zonas=zones(lejos, size=GLOBAL_ZONE), **cur)
                puente = set(lejos)
                con = sum(1 for sid in lejos if res[sid]['seaCell'].get('glo') is not None and res[sid]['seaCell']['glo'] <= 10)
                print(f'  · puente de la corriente: {len(lejos)} spots de Europa sin celda regional a 3 km; {con} con la global a 10 km o menos')

    # Marea de Copernicus (T124, fase 2): corriente de marea hora a hora y su ritmo (pleamar, bajamar, repuntes, vivas o
    # muertas) en todos los spots. El global de arriba no la lleva; los regionales europeos, sí.
    # Se guarda poco (staging, 7 nov: con la marea hora a hora la parte de Copernicus de España pasaba de 11,5 a 14,9 MB,
    # y el límite de una clave es 25 MB): el ritmo, compacto, y la suma ya hecha en la corriente global.
    # La descarga va en paralelo con el oleaje, la temperatura y el satélite (staging, 7 nov: en serie, el grupo de Europa,
    # África y el mar Rojo pasaba de unos 22 a 37 minutos); se aplica al final, cuando ya está la corriente global.
    # T139: las particiones del oleaje, en un hilo aparte con sus propias peticiones (si fallan, nada más cambia).
    # Hilo «daemon»: si Copernicus se cuelga en él, se espera como mucho T139_ESPERA al final y la previsión sigue sin trenes.
    trenes_hilo, trenes_res = None, {}
    if T139:
        import threading

        from trenes import descargar_particiones

        def _trenes():
            # Siempre por lectura directa de la nube (arco.py), sin pasar por el servidor de acceso de Copernicus: en la prueba
            # del 22 dic, con las particiones por el servidor, dos de cuatro pasadas tuvieron un rechazo en una descarga normal.
            trenes_res.update(descargar_particiones(spots, zs, t0, t1, open_arco, open_arco, nearest_sea_cell, WAVE_MAX_KM, T139_AVISOS))
        trenes_hilo = threading.Thread(target=_trenes, daemon=True)
        trenes_hilo.start()

    marea_futura = None
    if MAREA:
        from concurrent.futures import ThreadPoolExecutor

        from marea import descargar as marea_descargar
        marea_pool = ThreadPoolExecutor(max_workers=1)
        marea_futura = marea_pool.submit(marea_descargar, spots, start, end, warnings)

    # Oleaje horario (14 oct, Luka: sin límite de llamadas y de la misma fuente oficial): MEDSEA (4,2 km) en el
    # Mediterráneo, IBI (2,8 km, también Canarias) y el global (9 km, cada 3 h) para lo que quede fuera.
    def waves(tag):
        def fn(ds, z):
            hs, dr, tp = ds.VHM0.load(), ds.VMDR.load(), ds.VTPK.load()
            if tag == 'glo':
                # El global es cada 3 h: se reparte hora a hora (15 oct: sin esto, 2 de cada 3 horas quedaban sin oleaje y
                # la app daba «sin datos»). Altura y periodo, lineales; la dirección, por sus componentes.
                t_in = hs.time.values.astype('datetime64[s]').astype(np.int64)
                hourly = np.arange(hs.time.values[0], hs.time.values[-1] + np.timedelta64(1, 'h'), np.timedelta64(1, 'h'))
                t_out = hourly.astype('datetime64[s]').astype(np.int64)
                lerp = lambda a: np.apply_along_axis(lambda col: np.interp(t_out, t_in, col), 0, a)  # noqa: E731
                like = lambda a: xr.DataArray(a, coords={'time': hourly, 'latitude': hs.latitude, 'longitude': hs.longitude}, dims=('time', 'latitude', 'longitude'))  # noqa: E731
                rad = np.radians(dr.values)
                dr = like((np.degrees(np.arctan2(lerp(np.sin(rad)), lerp(np.cos(rad)))) + 360) % 360)
                hs, tp = like(lerp(hs.values)), like(lerp(tp.values))
            for sid in z['ids']:
                cell = nearest_sea_cell(hs.isel(time=0), spots[sid])
                if cell is None or cell[2] > WAVE_MAX_KM:
                    continue
                i, j, d = cell
                res[sid]['seaCell']['wav' + tag.capitalize()] = round(d, 1)
                for t, a, b, c in zip(hs.time.values, hs.isel(latitude=i, longitude=j).values, dr.isel(latitude=i, longitude=j).values, tp.isel(latitude=i, longitude=j).values):
                    res[sid]['waves'].setdefault(str(t)[:13] + ':00', {})[tag] = [clean(a), clean(b, 0), clean(c, 1)]
        return fn

    wav = dict(variables=['VHM0', 'VMDR', 'VTPK'], start_datetime=t0, end_datetime=t1)
    each_zone('oleaje med', 'cmems_mod_med_wav_anfc_4.2km_PT1H-i', {'med'}, waves('med'), **wav)
    each_zone('oleaje ibi', 'cmems_mod_ibi_wav_anfc_0.027deg_PT1H-i', lambda z: z['inIbi'], waves('ibi'), **wav)
    each_zone('oleaje noroeste', 'cmems_mod_nws_wav_anfc_1.5km_PT1H-i', {'nws'}, waves('reg'), **wav)
    each_zone('oleaje báltico', 'cmems_mod_bal_wav_anfc_PT1H-i', {'bal'}, waves('reg'), **wav)
    each_zone('oleaje mar Negro', 'cmems_mod_blk_wav_anfc_2.5km_PT1H-i', {'blk'}, waves('reg'), **wav)
    # El global, solo en las zonas con algún spot aún sin oleaje (fuera de los regionales, o lejos de su costa).
    each_zone('oleaje global', 'cmems_mod_glo_wav_anfc_0.083deg_PT3H-i', lambda z: any(not res[sid]['waves'] for sid in z['ids']), waves('glo'), **wav)

    # Perfil diario de temperatura hasta 60 m: MEDSEA en el Mediterráneo, IBI en el Atlántico.
    def profiles(ds, z):
        th = ds.thetao.load()
        for sid in z['ids']:
            cell = nearest_sea_cell(th.isel(time=0, depth=0), spots[sid])
            if cell is None:
                continue
            i, j, d = cell
            res[sid]['seaCell']['temp'] = round(d, 1)
            for k, t in enumerate(th.time.values):
                col = th.isel(time=k, latitude=i, longitude=j).values
                levels = [[round(float(zz), 1), round(float(v), 1)] for zz, v in zip(th.depth.values, col) if np.isfinite(v)]
                res[sid]['profiles'].append({'date': str(t)[:10], 'levels': levels})

    tem = dict(variables=['thetao'], start_datetime=t0, end_datetime=t1, minimum_depth=0, maximum_depth=60)
    # T40: desde la release del 24 nov 2026 (NEMO 5) el dataset se llama «-temp_» (antes «-tem_», que se retira el 12 ene 2027).
    each_zone('temperatura med', 'cmems_mod_med_phy-temp_anfc_4.2km_P1D-m', {'med'}, profiles, **tem)
    each_zone('temperatura ibi', 'cmems_mod_ibi_phy_anfc_0.027deg-3D_P1D-m', {'ibi'}, profiles, **tem)
    each_zone('temperatura noroeste', 'cmems_mod_nws_phy-tem_anfc_1.5km-3D_P1D-m', {'nws'}, profiles, **tem)
    each_zone('temperatura báltico', 'cmems_mod_bal_phy_anfc_P1D-m', {'bal'}, profiles, **tem)
    each_zone('temperatura mar Negro', 'cmems_mod_blk_phy-temp_anfc_2.5km_P1D-m', {'blk'}, profiles, **tem)
    each_zone('temperatura global', 'cmems_mod_glo_phy-thetao_anfc_0.083deg_P1D-m', {'glo'}, profiles, **tem)

    # Satélite: mediana de Kd490 alrededor de cada spot por día (al menos el 20 % de la zona sin nubes).
    def satellite(ds, z, label=None):
        kd = ds.KD490.load()
        if label and kd.time.size:
            SAT_LATEST[label] = max(SAT_LATEST.get(label) or '', str(kd.time.values.max())[:10])
        for sid in z['ids']:
            la, lo = spots[sid]
            box = kd.sel(latitude=slice(la - SAT_BOX[0], la + SAT_BOX[0]), longitude=slice(lo - SAT_BOX[1], lo + SAT_BOX[1]))
            if box.latitude.size == 0:  # latitudes en orden descendente
                box = kd.sel(latitude=slice(la + SAT_BOX[0], la - SAT_BOX[0]), longitude=slice(lo - SAT_BOX[1], lo + SAT_BOX[1]))
            for k, t in enumerate(box.time.values):
                vals = box.isel(time=k).values
                valid = float(np.isfinite(vals).mean()) if vals.size else 0.0
                res[sid]['satellite'].append({'date': str(t)[:10], 'kd': clean(np.nanmedian(vals), 3) if valid >= 0.2 else None, 'validFraction': round(valid, 2)})

    # Turbidez de alta resolución (Sentinel-2, 100 m, franja de 20 km de costa europea): mediana en ~1 km alrededor del
    # spot, más fina que el satélite regional (FUENTES-DATOS.md, paso 1).
    def turbidity_hr(ds, z):
        tur = ds.TUR
        for sid in z['ids']:
            la, lo = spots[sid]
            box = tur.sel(latitude=slice(la - HR_BOX[0], la + HR_BOX[0]), longitude=slice(lo - HR_BOX[1], lo + HR_BOX[1]))
            if box.latitude.size == 0:
                box = tur.sel(latitude=slice(la + HR_BOX[0], la - HR_BOX[0]), longitude=slice(lo - HR_BOX[1], lo + HR_BOX[1]))
            box = box.load()
            for k, t in enumerate(box.time.values):
                vals = box.isel(time=k).values
                valid = float(np.isfinite(vals).mean()) if vals.size else 0.0
                if valid >= 0.1:
                    res[sid]['hr'].append({'date': str(t)[:10], 'tur': clean(np.nanmedian(vals), 2), 'validFraction': round(valid, 2)})

    hr_kw = dict(variables=['TUR'], start_datetime=s0, end_datetime=t1)
    each_zone('turbidez HR med', 'cmems_obs_oc_med_bgc_tur-spm-chl_nrt_l3-hr-mosaic_P1D-m', {'med'}, turbidity_hr, **hr_kw)
    # La alta resolución de IBI no llega al norte de Europa (la prueba mundial del 14 oct falló por encima de ~49° N).
    each_zone('turbidez HR ibi', 'cmems_obs_oc_ibi_bgc_tur-spm-chl_nrt_l3-hr-mosaic_P1D-m', lambda z: z['kind'] == 'ibi' and z['box'][1] <= 49, turbidity_hr, **hr_kw)

    # Modelos locales de PacIOOS (Hawái, Guam, Samoa): más finos que el global donde existen (15 oct).
    from pacioos import pacioos
    pacioos(spots, res, start, end, nearest_sea_cell, clean, warnings)
    # Oleaje costero de CariCOOS (Puerto Rico e Islas Vírgenes, 100–180 m).
    from caricoos import caricoos_waves
    caricoos_waves(spots, res, start, end, nearest_sea_cell, clean, warnings)

    sat = dict(variables=['KD490'], start_datetime=sat0, end_datetime=t1)
    for label, ds_id, kinds in (('satélite med', 'cmems_obs-oc_med_bgc-transp_nrt_l3-olci-300m_P1D', {'med'}),
                                ('satélite atl', 'cmems_obs-oc_atl_bgc-transp_nrt_l3-multi-1km_P1D', {'ibi', 'nws'}),
                                ('satélite global', 'cmems_obs-oc_glo_bgc-transp_nrt_l3-multi-4km_P1D', {'glo', 'bal', 'blk'})):
        if any(zone_kind in kinds for zone_kind in {z['kind'] for z in zs}):
            SAT_LATEST.setdefault(f'Copernicus {label}', None)
        each_zone(label, ds_id, kinds, lambda ds, z, label=label: satellite(ds, z, f'Copernicus {label}'), **sat)
    # Visibilidad fuera de Europa con OLCI de 300 m (15 oct, FUENTES-GLOBALES.md): clorofila → Kd490 (Morel 2007). En el
    # Mediterráneo, frente al Kd490 oficial de 300 m, el error medio de visibilidad bajó de 2,0 m (4 km) a 1,4 m. El
    # producto se abre una vez y se lee una ventana pequeña por spot; los de 4 km quedan de respaldo (va después: gana).
    olci300(spots, res, sat0, t1, warnings)
    if marea_futura is not None:
        try:
            mareas = marea_futura.result()
        except Exception as e:  # noqa: BLE001 — sin marea, la previsión sale igual que antes
            warnings.append(f'Marea: {type(e).__name__} {str(e)[:160]}')
            mareas = {}
        marea_pool.shutdown()
        # T149 (capa 3): la marea de cada spot ajustada con sus reportes (desfase y fuerza; ajuste_reportes.py). Solo con
        # DIVY_AJUSTE_REPORTES (el fichero de ajustes). En sombra, por defecto: guarda qué cambiaría y no toca la marea;
        # con DIVY_AJUSTE_MODO=aplicar (OK de Luka), la cambia antes de sumarla. Si falla, la marea sale como siempre.
        if AJUSTE_REPORTES and mareas:
            try:
                from ajuste_reportes import aplicar_a_mareas
                ajustes = json.loads(Path(AJUSTE_REPORTES).read_text())
                cambios = aplicar_a_mareas(mareas, ajustes, aplicar_de_verdad=AJUSTE_MODO == 'aplicar')
                (Path(__file__).resolve().parent / 'salida').mkdir(exist_ok=True)
                (Path(__file__).resolve().parent / 'salida' / 'ajuste-sombra.json').write_text(json.dumps(
                    {'modo': AJUSTE_MODO, 'spots': cambios}, ensure_ascii=False, indent=1))
                print(f'  · ajuste por reportes ({AJUSTE_MODO}): {len(cambios)} spots')
            except Exception as e:  # noqa: BLE001
                warnings.append(f'Ajuste por reportes: {type(e).__name__} {str(e)[:160]}')
        for sid, m in mareas.items():
            if SUMAR_MAREA:
                for t, (kmh, rumbo, _, _) in m['horas'].items():
                    h = res[sid]['currents'].get(t)
                    if h and h.get('glo') is not None:
                        v, r = suma_corrientes(h['glo'], h.get('gloDir'), kmh, rumbo)
                        # Un decimal y el rumbo cada 5°: con la marea la corriente cambia cada hora y comprime peor; así
                        # la previsión compacta de sudeste pasa de 565 a unos 500 KB (staging, 7 nov). La app redondea igual.
                        # Aparte de «glo» (arreglo 9 de T144, 12 nov): la app 1.1 lee «cGlo» con su regla fija y, con la
                        # marea dentro, su ficha cambiaría sola. Solo el motor de la 1.2 lee «cMar» y «cMarDir».
                        h['mar'] = None if v is None else round(v, 1)
                        h['marDir'] = None if r is None else (round(r / 5) * 5) % 360
                        # T189: con el sentido de la marea dudoso (marea.py, SENTIDO_MIN), sin rumbo: solo la velocidad.
                        if m['marea'].get('sinRumbo'):
                            h['marDir'] = None
            if SUMAR_MAREA and m['marea'].get('sinRumbo'):
                res[sid]['sinRumbo'] = m['marea']['sinRumbo']
        print(f'  · marea ({len(mareas)} spots)')
    # Puente de la corriente: en sus spots solo queda la global con la marea («mar»); sin marea, nada (como hasta ahora).
    for sid in puente:
        for h in res[sid]['currents'].values():
            h.pop('glo', None)
            h.pop('gloDir', None)
    if trenes_hilo is not None:
        trenes_hilo.join(T139_ESPERA)
        if trenes_hilo.is_alive():
            T139_AVISOS.append(f'T139: las particiones no han llegado en {T139_ESPERA} s más; sin trenes en esta pasada')
        else:
            try:
                for sid, x in dict(trenes_res).items():
                    res[sid]['trenes'] = x
            except Exception as e:  # noqa: BLE001
                T139_AVISOS.append(f'T139: {type(e).__name__} {str(e)[:160]}')
        print(f'  · T139: particiones de {sum(1 for v in res.values() if v.get("trenes"))} spots')
    return res


def olci300(spots, res, start, end, warnings):
    """Kd490 diario alrededor de cada spot de los modelos globales a partir de la clorofila OLCI de 300 m."""
    from concurrent.futures import ThreadPoolExecutor

    import copernicusmarine as cm

    ids = [sid for sid, pos in spots.items() if kind(pos) in ('glo', 'bal', 'blk')]
    if not ids:
        return
    SAT_LATEST.setdefault('Copernicus OLCI 300 m', None)
    try:
        chl = cm.open_dataset(dataset_id='cmems_obs-oc_glo_bgc-plankton_nrt_l3-olci-300m_P1D', variables=['CHL'],
                              start_datetime=start, end_datetime=end).CHL
    except Exception as e:  # noqa: BLE001
        warnings.append(f'OLCI 300 m: {type(e).__name__} {str(e)[:120]}')
        return
    if chl.time.size:
        SAT_LATEST['Copernicus OLCI 300 m'] = str(chl.time.values.max())[:10]

    def one(sid):
        la, lo = spots[sid]
        try:
            box = chl.sel(latitude=slice(la + SAT_BOX[0], la - SAT_BOX[0]), longitude=slice(lo - SAT_BOX[1], lo + SAT_BOX[1]))
            if box.latitude.size == 0:
                box = chl.sel(latitude=slice(la - SAT_BOX[0], la + SAT_BOX[0]), longitude=slice(lo - SAT_BOX[1], lo + SAT_BOX[1]))
            vals = box.load().values
        except Exception:  # noqa: BLE001
            return 0
        n = 0
        for k, t in enumerate(box.time.values):
            v = vals[k]
            valid = float(np.isfinite(v).mean()) if v.size else 0.0
            if valid >= 0.2:
                kd = 0.0166 + 0.0773 * float(np.nanmedian(v)) ** 0.6715
                res[sid]['satellite'].append({'date': str(t)[:10], 'kd': clean(kd, 3), 'validFraction': round(valid, 2)})
                n += 1
        return n

    with ThreadPoolExecutor(max_workers=8) as pool:
        days = list(pool.map(one, ids))
    print(f'  · satélite OLCI 300 m: {sum(1 for d in days if d)} de {len(ids)} spots con algún día')


def satellite_stalled(now):
    """Avisos por producto de satélite cuyo último día publicado tiene más de SAT_PARADO_DIAS (o que no llega)."""
    out = []
    for label, last in sorted(SAT_LATEST.items()):
        if last is None:
            out.append(f'{label}: sin días en los últimos {SAT_DIAS}')
        elif (now.date() - datetime.fromisoformat(last).date()).days > SAT_PARADO_DIAS:
            out.append(f'{label}: último día {last}')
    print(f'  · satélite, último día por producto: {SAT_LATEST or "ninguno"}')
    return out


def iso(t):
    return t.isoformat().replace('+00:00', 'Z')


SOURCES = {
    'oleaje': 'Copernicus Marine MEDSEA_ANALYSISFORECAST_WAV_006_017, IBI_ANALYSISFORECAST_WAV_005_005 y GLOBAL_ANALYSISFORECAST_WAV_001_027; respaldo: Open-Meteo Marine',
    'viento': 'DWD ICON-EU (Europa, ~7 km); fuera de Europa: DWD ICON global (~13 km) y, de respaldo, ECMWF Open Data (IFS 0,25°); Canarias y huecos: Open-Meteo Forecast',
    'temperatura': 'Copernicus Marine MEDSEA_ANALYSISFORECAST_PHY_006_013 (Mediterráneo), IBI_ANALYSISFORECAST_PHY_005_001 (Atlántico ibérico) y GLOBAL_ANALYSISFORECAST_PHY_001_024 (resto del mundo, 1/12°)',
    'corriente': 'Copernicus Marine MEDSEA, IBI_ANALYSISFORECAST_PHY_005_001 y GLOBAL_ANALYSISFORECAST_PHY_001_024 (~10 m; el global, cada 6 h interpolado); respaldo: Open-Meteo Marine (superficie)',
    'satélite': 'Copernicus Marine OCEANCOLOUR_MED_BGC_L3_NRT_009_141 (OLCI 300 m), OCEANCOLOUR_ATL_BGC_L3_NRT_009_111 (multisensor 1 km) y OCEANCOLOUR_GLO_BGC_L3_NRT_009_101 (multisensor 4 km, resto del mundo)',
    'satéliteHR': 'Copernicus Marine OCEANCOLOUR_MED/IBI_BGC_HR_L3_NRT_009_205/204 (Sentinel-2, 100 m)',
    'satéliteGlobal': 'NASA PACE OCI PACE_OCI_L3M_KD_NRT (4 km); respaldo: NASA/NOAA VIIRS SNPP, NOAA-20 y NOAA-21 VIIRS*_L3m_KD_NRT (4 km)',
    'avisos': 'AEMET (CAP, Plan Meteoalerta) en España; NOAA National Weather Service en EE. UU. y sus territorios',
    'boyas': 'Copernicus Marine In Situ INSITU_GLO_PHYBGCWAV_DISCRETE_MYNRT_013_030',
}


# Columnas por spot, alineadas al eje horario común (window.from + i horas). Formato v4: unas 7 veces más pequeño que
# un objeto por hora, que con 500 spots no se podía descargar al abrir la app.
COLUMNS = ('hs', 'dir', 'tp', 'wind', 'gust', 'wdir', 'cMed', 'cIbi', 'cReg', 'cGlo', 'cDir', 'cMar', 'cMarDir', 'cOm', 'sst')
# Marea (T124, fase 2; en prueba: sin el OK de Luka no se publica). Con DIVY_MAREA=1, el modo completo descarga la marea
# de Copernicus (marea.py). Con DIVY_SUMAR_MAREA=1,
# además, «cMar» es la corriente global más la de marea (suma de vectores) y «cMarDir» su rumbo, en columnas aparte de
# «cGlo» para que la app 1.1 no cambie (arreglo 9 de T144, 12 nov), solo donde manda el global: los
# regionales europeos ya llevan la marea dentro. Comparado con IBI, que sí la lleva, sumarla baja el error de 0,70 a
# 0,40 km/h (mediana de 29 spots). No hay columnas nuevas: con ellas la previsión crecía un 45 % comprimida; así, un 15 %.
# La confianza calculada y la corriente habitual de cada spot (datos/corriente-spots.json, calculado una vez, ver
# docs/T124 del repositorio de la app) van en el catálogo, no en la previsión: las publica publicar_corriente.py (8 nov).
# Las horas de pleamar, bajamar y repunte no se publican (Luka, 9 nov: la marea mejora el color y el texto que ya hay;
# la ficha no gana datos nuevos). Con eso, la compacta pesa un 2–9 % más que sin marea, solo por la corriente sumada.
MAREA = os.environ.get('DIVY_MAREA') == '1'
SUMAR_MAREA = os.environ.get('DIVY_SUMAR_MAREA') == '1'
# T149: ajuste de la marea por spot con los reportes (ajuste_reportes.py). Sin la variable, nada cambia.
AJUSTE_REPORTES = os.environ.get('DIVY_AJUSTE_REPORTES')
AJUSTE_MODO = 'aplicar' if os.environ.get('DIVY_AJUSTE_MODO') == 'aplicar' else 'sombra'
CORRIENTE_SPOTS = Path(__file__).resolve().parent / 'datos' / 'corriente-spots.json'
# T127 (21 nov): viento y oleaje de ECMWF Open Data a 0,1° (ecmwf01.py), con dos interruptores separados (Luka, 21 nov).
#   · DIVY_ECMWF01=1: el viento de todo el mundo sale de ECMWF 0,1° (ICON-EU, ICON global, Open-Meteo y ECMWF 0,25° quedan
#     de respaldo; los modelos locales de viento_local.py siguen por encima), salvo los spots de costa abrigada de
#     datos/ecmwf01-abrigados.json, que siguen con ICON (ahí ECMWF toma una celda de mar abierto y exagera el viento).
#   · DIVY_ECMWF01_OLAS (solo con el anterior; no aprobado, Luka 21 nov: el oleaje de ECMWF no entra por ahora): «respaldo»,
#     su oleaje sustituye a Open-Meteo Marine donde Copernicus no da oleaje; «todo», además va antes del global de
#     Copernicus si su celda de mar está a WAVE_MAX_KM o menos (no se recomienda: frente a las boyas sobreestima la altura
#     más que el global, +0,15 m frente a +0,06 en Norteamérica).
# Sin las variables, como siempre.
# Puente de la corriente (23 nov, sin aprobar): la corriente global para los spots de Europa sin celda regional a 3 km o
# menos (copernicus()). LEJOS_KM es el MAX_CELL_KM de la app (app/src/data/forecast-data.ts, repositorio de la app): si
# cambia allí, cambia aquí y en t124_europa/habitual_europa.py.
CORRIENTE_LEJOS = os.environ.get('DIVY_CORRIENTE_LEJOS') == '1'
# Respaldo de la corriente (23 nov, sin aprobar): Open-Meteo para los spots sin corriente usable por la app (main()).
RESPALDO_LEJOS = os.environ.get('DIVY_RESPALDO_LEJOS') == '1'
LEJOS_KM = 3.0
# T189: las otras distancias de la app (forecast-data.ts, MAX_CELL_KM_IBI_CANARIAS y MAX_CELL_KM_GLO) para dar el rumbo del
# mismo modelo que la velocidad.
IBI_CANARIAS_KM = 5.5
GLO_MAX_KM = 10.0


def en_canarias(pos):
    """Como enCanarias de la app (app/src/data/canarias.ts): caja de las islas."""
    return 27.55 <= pos[0] <= 29.5 and -18.4 <= pos[1] <= -13.3
# T139, oleaje por trenes (docs/T139-SOMBRA.md en el repositorio de la app; OK de Luka del 22 dic, solo para pruebas). Con
# DIVY_T139=pruebas, el modo completo descarga además las particiones del oleaje (trenes.py) y la previsión que se publica
# en divy-staging lleva las columnas fE, k, minReg y tD en los spots con trenes; la de producción sale exactamente igual
# que sin la variable. Con DIVY_T139=1, las columnas van a todas partes (no aprobado). Las particiones viajan con la parte
# de Copernicus que se publica donde van las columnas, para las ejecuciones de Open-Meteo. Sin la variable, nada cambia.
T139 = os.environ.get('DIVY_T139', '') if os.environ.get('DIVY_T139', '') in ('pruebas', '1') else ''
T139_AVISOS: list[str] = []  # aparte: los avisos de la previsión de producción no cambian
T139_ESPERA = 300  # s que se esperan las particiones cuando el resto de Copernicus ya ha terminado


def t139_destinos(urls):
    """De las API donde se publica, las que reciben las columnas de T139."""
    return [u for u in urls if T139 == '1' or (T139 == 'pruebas' and 'staging' in u)]


ECMWF01 = os.environ.get('DIVY_ECMWF01') == '1'
ECMWF01_OLAS = ECMWF01 and os.environ.get('DIVY_ECMWF01_OLAS') in ('respaldo', 'todo')
ECMWF01_ANTES_DEL_GLOBAL = ECMWF01_OLAS and os.environ.get('DIVY_ECMWF01_OLAS') == 'todo'
ABRIGADOS = Path(__file__).resolve().parent / 'datos' / 'ecmwf01-abrigados.json'
if ECMWF01:
    SOURCES['viento'] = ('ECMWF Open Data (IFS 0,1°, CC BY 4.0); Puerto Rico, Hawái, Guam y Samoa: CariCOOS y PacIOOS WRF; respaldo: DWD ICON-EU, '
                         'DWD ICON global, Open-Meteo Forecast y ECMWF Open Data (IFS 0,25°)')
if ECMWF01_OLAS:
    SOURCES['oleaje'] = ('Copernicus Marine MEDSEA_ANALYSISFORECAST_WAV_006_017, IBI_ANALYSISFORECAST_WAV_005_005 y '
                         'GLOBAL_ANALYSISFORECAST_WAV_001_027; respaldo: ECMWF Open Data (WAM 0,1°, CC BY 4.0) y Open-Meteo Marine')


# Visibilidad estimada (m) a partir de cada medida. Provisional: se calibra con los reportes (backtest, REGLAS v0.5).
#   · Kd490 (m⁻¹): visibilidad horizontal ≈ 0,6 / Kd (0,03 → 20 m; 0,045 → 13 m; 0,064 → 9 m), coherente con los
#     umbrales de REGLAS-CONDICIONES (clara < 0,045 ≤ normal < 0,064 ≤ turbia).
#   · Turbidez (FNU): ≈ 7 / TUR^0,7 (0,3 → 16 m; 1 → 7 m; 2 → 4 m; 5 → 2 m).
def vis_from_kd(kd):
    return None if kd is None or kd <= 0 else round(min(30.0, 0.6 / kd), 1)


def vis_from_tur(tur):
    return None if tur is None or tur <= 0 else round(min(30.0, 7.0 / tur ** 0.7), 1)


# Prioridad de fuentes de visibilidad (Luka, 13 oct: «que cada spot tenga la información más fiable»): por día, la de
# mayor resolución cerca de la costa. Los reportes de buceadores van por encima de todas, pero se combinan en la app.
# VIIRS (3 nov) va al final: solo rellena los días sin otra medida. La app lo muestra como «satélite» (fuente genérica).
CLARITY_PRIORITY = ('hr', 'olci', 'pace', 'viirs')


def clarity(c):
    """Por día, la mejor medida de transparencia disponible con su fuente y su visibilidad estimada."""
    by_day = {}
    for row in c.get('hr', []):
        by_day.setdefault(row['date'], {})['hr'] = {'source': 'hr', 'tur': row['tur'], 'vis': vis_from_tur(row['tur'])}
    for row in c.get('satellite', []):
        if row.get('kd') is not None:
            by_day.setdefault(row['date'], {})['olci'] = {'source': 'olci', 'kd': row['kd'], 'vis': vis_from_kd(row['kd'])}
    for key in ('pace', 'viirs'):
        for row in c.get(key, []):
            if row.get('kd') is not None:
                by_day.setdefault(row['date'], {})[key] = {'source': key, 'kd': row['kd'], 'vis': vis_from_kd(row['kd'])}
    out = []
    for day in sorted(by_day):
        best = next((by_day[day][k] for k in CLARITY_PRIORITY if k in by_day[day] and by_day[day][k]['vis'] is not None), None)
        if best:
            out.append({'date': day, **best})
    return out


def suma_corrientes(a, a_dir, b, b_dir):
    """Suma de dos corrientes dadas como velocidad (km/h) y rumbo (grados hacia donde van): (velocidad, rumbo)."""
    if a_dir is None:
        return a, a_dir
    u = a * math.sin(math.radians(a_dir)) + b * math.sin(math.radians(b_dir))
    v = a * math.cos(math.radians(a_dir)) + b * math.cos(math.radians(b_dir))
    return clean(math.hypot(u, v)), clean((math.degrees(math.atan2(u, v)) + 360) % 360, 0)


def merge(spots, om, cop, now, start, end, alerts=None, buoy=None, wind=None, prev_wind=None, ec_waves=None, ec_km=None, prev_waves=None):
    """Previsión que usa la app: columnas horarias (Open-Meteo + corriente de Copernicus), perfiles y satélite."""
    n = int((end - start).total_seconds() // 3600) + 1
    keys = [(start + timedelta(hours=i)).strftime('%Y-%m-%dT%H:00') for i in range(n)]
    out_spots = {}
    for sid in spots:
        c = cop.get('spots', {}).get(sid, {})
        cols = {k: [] for k in COLUMNS}
        for t in keys:
            row = dict(om[sid].get(t, {}))
            # Viento: ICON-EU o ECMWF (viento.py) > Open-Meteo > el de la previsión anterior (horas pasadas, que los
            # modelos ya no publican).
            w = (wind or {}).get(sid, {}).get(t)
            if w:
                row.update(w)
            elif row.get('wind') is None and (prev_wind or {}).get(sid, {}).get(t):
                row.update(prev_wind[sid][t])
            # Oleaje: Copernicus (MEDSEA > IBI > global) si llega al spot; si no, Open-Meteo.
            wv = c.get('waves', {}).get(t, {})
            best = next((wv[k] for k in ('med', 'ibi', 'reg', 'glo') if k in wv and wv[k][0] is not None), None)
            if ec_waves is not None:
                # T127: Copernicus (MEDSEA > IBI > regional > global) > ECMWF 0,1° > Open-Meteo > la previsión anterior. Con
                # DIVY_ECMWF01=todo, ECMWF va antes del global si su celda de mar está a WAVE_MAX_KM o menos.
                ec = ec_waves.get(sid, {}).get(t)
                reg = next((wv[k] for k in ('med', 'ibi', 'reg') if k in wv and wv[k][0] is not None), None)
                glo = wv['glo'] if 'glo' in wv and wv['glo'][0] is not None else None
                cerca = ECMWF01_ANTES_DEL_GLOBAL and (ec_km or {}).get(sid, 99) <= WAVE_MAX_KM
                best = reg or (ec if ec and (cerca or not glo) else None) or glo or ec
            if best:
                row.update(hs=best[0], dir=best[1], tp=best[2])
            elif row.get('hs') is None and (prev_waves or {}).get(sid, {}).get(t):
                row.update(prev_waves[sid][t])
            cur = c.get('currents', {}).get(t, {})
            # Dirección: la del modelo más fino disponible (MEDSEA en el Mediterráneo, si no IBI, si no el global).
            # Con DIVY_SUMAR_MAREA, «mar» trae la global con la marea sumada (copernicus()); «glo» y su rumbo, como siempre.
            # T189: el rumbo, del mismo modelo que la velocidad que usa la app (forecast-data.ts): el regional con su celda a
            # 3 km o menos (IBI a 5,5 km en Canarias), si no la global a 10 km o menos, si no Open-Meteo. Antes era el primero
            # con dato aunque la app no usara su velocidad: en 13 spots de Filipinas con la global a más de 10 km, velocidad
            # de Open-Meteo y rumbo de Copernicus con la marea. Por lo mismo, sin la global no va la suma con la marea.
            sc = c.get('seaCell', {})
            usa = [k for k in ('med', 'ibi', 'reg') if cur.get(k) is not None and sc.get(k) is not None and sc[k] <= LEJOS_KM]
            if not usa and cur.get('ibi') is not None and sc.get('ibi') is not None and sc['ibi'] <= IBI_CANARIAS_KM and en_canarias(spots[sid]):
                usa = ['ibi']
            glo_ok = sc.get('glo') is not None and sc['glo'] <= GLO_MAX_KM
            if not usa and glo_ok and cur.get('glo') is not None:
                usa = ['glo']
            if usa:
                c_dir = cur.get(usa[0] + 'Dir')
            elif glo_ok and cur.get('mar') is not None:
                c_dir = None  # solo la global con la marea (puente): su rumbo va en cMarDir
            else:
                c_dir = row.get('cOmDir')
            # La app toma el rumbo de cMarDir siempre que haya cMar: con un regional (su velocidad) o sin la global a 10 km
            # (velocidad de Open-Meteo), cMar no va. Antes, en 64 spots de PacIOOS y CariCOOS y 50 de Canarias con IBI lejos,
            # velocidad del regional y rumbo de la global con la marea (revisión de T189).
            mar, mar_dir = (cur.get('mar'), cur.get('marDir')) if glo_ok and usa in ([], ['glo']) else (None, None)
            # T189: sentido de la marea dudoso: sin rumbo en las horas que lo daría la global con la marea (la velocidad no cambia).
            if c.get('sinRumbo') and usa == ['glo'] and mar is not None:
                c_dir = None
            vals = {**row, 'cMed': cur.get('med'), 'cIbi': cur.get('ibi'), 'cReg': cur.get('reg'), 'cGlo': cur.get('glo'), 'cDir': c_dir,
                    'cMar': mar, 'cMarDir': mar_dir}
            for k in COLUMNS:
                cols[k].append(vals.get(k))
        sea_km = dict(c.get('seaCell', {}))
        if ec_km and sid in ec_km:
            sea_km['wavEc'] = ec_km[sid]
        out_spots[sid] = {'seaCellKm': sea_km, **cols, 'profiles': c.get('profiles', []), 'satellite': c.get('satellite', []), 'clarity': clarity(c)}
        if alerts and alerts.get(sid):
            out_spots[sid]['alerts'] = alerts[sid]
        if buoy and buoy.get(sid):
            out_spots[sid]['buoy'] = buoy[sid]
    return {
        'version': 4,
        'alertsSource': 'AEMET (CAP, Plan Meteoalerta); NOAA National Weather Service (api.weather.gov)',
        'generatedAt': iso(now),
        'copernicusAt': cop.get('generatedAt'),
        'window': {'from': iso(start), 'to': iso(end), 'hours': n},
        'sources': SOURCES,
        'warnings': warnings + [w for w in cop.get('warnings', []) if w not in warnings],
        'spots': out_spots,
    }


def out_name(region):
    """Archivo de salida de una región (España conserva el nombre de siempre)."""
    return 'prevision.json' if region == 'es' else f'prevision-{region}.json'


def summary(snapshots, seconds):
    """Cobertura por región de la prueba con la muestra: porcentaje de spots con cada dato y tamaño de la salida."""
    out = {'minutos': round(seconds / 60, 1), 'regiones': {}}
    for r, snap in snapshots.items():
        ss = list(snap['spots'].values())
        n = len(ss) or 1
        has = lambda f: round(100 * sum(1 for s in ss if f(s)) / n)  # noqa: E731
        size = len(json.dumps(snap, ensure_ascii=False, separators=(',', ':')).encode())
        out['regiones'][r] = {
            'spots': len(ss),
            'oleaje %': has(lambda s: any(v is not None for v in s['hs'])),
            'viento %': has(lambda s: any(v is not None for v in s['wind'])),
            'corriente %': has(lambda s: any(v is not None for k in ('cMed', 'cIbi', 'cReg', 'cGlo') for v in s[k])),
            'temperatura %': has(lambda s: bool(s['profiles'])),
            'visibilidad %': has(lambda s: bool(s['clarity'])),
            'KB': size // 1024,
        }
    out['avisos'] = warnings[:40]
    return out


def api_request(base, key, method='GET', body=None):
    token = os.environ.get('DIVY_FORECAST_TOKEN')
    if not token:
        sys.exit('Falta DIVY_FORECAST_TOKEN para hablar con la API de Divy')
    req = urllib.request.Request(f'{base.rstrip("/")}/api/interno/prevision/{key}', method=method, data=body,
                                 headers={'Authorization': f'Bearer {token}', 'Content-Type': 'application/json', 'User-Agent': 'divy-pipeline'})
    with urllib.request.urlopen(req, timeout=120) as r:
        return r.read()


def publish(urls, key, data):
    body = json.dumps(data, ensure_ascii=False, separators=(',', ':')).encode()
    for base in urls:
        try:
            api_request(base, key, 'PUT', body)
            print(f'  · publicado «{key}» en {base} ({len(body) // 1024} KB)')
        except Exception as e:  # noqa: BLE001
            sys.exit(f'No se pudo publicar «{key}» en {base}: {e}')


def t139_catalogo(regions, base):
    """T139: {id: spot} con el sector, el arrecife y la entrada. En local, del catálogo de la app; en GitHub, el público de
    la API que recibe las columnas."""
    if CATALOG.exists():
        items = spain_catalog() + [s for v in world_catalog().values() for s in v]
    else:
        items = []
        for r in regions:
            try:
                req = urllib.request.Request(f'{base.rstrip("/")}/api/catalogo/{r}', headers={'User-Agent': 'divy-pipeline'})
                items += json.loads(urllib.request.urlopen(req, timeout=60).read())['spots']
            except Exception as e:  # noqa: BLE001
                T139_AVISOS.append(f'T139: sin el catálogo de {r} ({str(e)[:80]}); esa región sin trenes')
    return {s['id']: s for s in items}


def t139_particiones_anteriores(base, regions):
    """T139, modo Open-Meteo: las particiones de la última parte de Copernicus publicada donde van las columnas."""
    out = {}
    for r in regions:
        try:
            part = json.loads(api_request(base, f'copernicus-{r}'))
            out.update({sid: v['trenes'] for sid, v in part.get('spots', {}).items() if v.get('trenes')})
        except Exception as e:  # noqa: BLE001
            T139_AVISOS.append(f'T139: sin particiones anteriores de {r} ({str(e)[:80]})')
    return out


def t139_previsiones(snapshots, particiones, regions, base):
    """T139: copia de cada previsión con las columnas de los trenes (la original, la de producción, no se toca)."""
    import copy

    from trenes import cargar_rayos, columnas
    rayos = cargar_rayos()
    catalogo = t139_catalogo(regions, base)
    out = {}
    for r in regions:
        snap = copy.deepcopy(snapshots[r])
        n = columnas(snap, particiones, catalogo, rayos)
        snap['t139'] = {'spots': n, 'avisos': T139_AVISOS[:40]}
        out[r] = snap
        print(f'  · T139 {r}: columnas de trenes en {n} spots')
    return out


def main():
    ap = argparse.ArgumentParser(description='Previsión marina de Divy')
    ap.add_argument('--modo', choices=['completo', 'open-meteo'], default='completo')
    ap.add_argument('--publicar', nargs='*', default=[], metavar='URL', help='API de Divy donde publicar (p. ej. https://joindivy.com)')
    ap.add_argument('--forzar', action='store_true', help='generar aunque la previsión publicada sea reciente')
    ap.add_argument('--subir-spots', nargs='+', metavar='URL', help='solo subir la lista de spots del catálogo a la API (repositorio de la app)')
    ap.add_argument('--con-mundo', action='store_true', help='con --subir-spots: incluir el catálogo mundial y subir sus spots por región')
    ap.add_argument('--regiones', nargs='+', metavar='REGION', help='solo estas regiones (trabajos en paralelo de GitHub, 15 oct)')
    ap.add_argument('--cupo-om', type=int, default=OM_MAX_PER_RUN, help='llamadas de Open-Meteo para spots fuera de España en esta ejecución')
    ap.add_argument('--muestra', metavar='URL', help='probar con la muestra mundial de la API («spots-muestra»): genera y mide, sin publicar nada')
    args = ap.parse_args()
    import time
    t_start = time.time()

    if args.subir_spots:
        # Con --con-mundo, el proceso también genera la previsión del resto del mundo y la app recibe sus spots por región.
        cat = [{'id': k, 'lat': v[0], 'lng': v[1], 'region': region_of(k)} for k, v in spots_from_catalog(world=args.con_mundo).items()]
        stamp = iso(datetime.now(timezone.utc))
        body = json.dumps({'generatedAt': stamp, 'spots': cat}).encode()
        for base in args.subir_spots:
            api_request(base, 'spots', 'PUT', body)
            print(f'  · {len(body) // 1024} KB de spots subidos a {base}')
            if args.con_mundo:
                # Catálogo único (15 oct): también España, para corregirla o ampliarla sin publicar la app.
                for region, items in [('es', spain_catalog()), *world_catalog().items()]:
                    api_request(base, f'catalogo-{region}', 'PUT', json.dumps({'generatedAt': stamp, 'region': region, 'spots': items}, ensure_ascii=False).encode())
                    print(f'  · catálogo «{region}» ({len(items)} spots) subido a {base}')
        return
    if args.muestra:
        spots = from_list(json.loads(api_request(args.muestra, 'spots-muestra'))['spots'])
        args.publicar, args.modo = [], 'completo'
    else:
        spots = spots_from_catalog(args.publicar[0] if args.publicar else None)
    if args.regiones:
        # Previsión más fresca (15 oct): cada trabajo de GitHub prepara y publica solo su grupo de regiones, a la vez.
        spots = {sid: pos for sid, pos in spots.items() if region_of(sid) in args.regiones}
    regions = sorted({region_of(sid) for sid in spots})
    print(f'{len(spots)} spots en {len(regions)} regiones: {", ".join(regions)}')
    now = datetime.now(timezone.utc).replace(minute=0, second=0, microsecond=0)
    # Sin duplicados: lo pueden lanzar el temporizador del Worker y el de GitHub. Si la previsión publicada ya es de esta
    # misma franja, no se repite (ahorra llamadas a Open-Meteo y a Copernicus).
    if args.publicar and not args.forzar:
        try:
            path = '/api/prevision' if 'es' in regions else f'/api/prevision/{regions[0]}'
            pub = json.loads(urllib.request.urlopen(urllib.request.Request(f'{args.publicar[0].rstrip("/")}{path}', headers={'User-Agent': 'divy-pipeline'}), timeout=60).read())
            gen = datetime.fromisoformat(pub['generatedAt'].replace('Z', '+00:00'))
            cop_at = pub.get('copernicusAt')
            fresh_om = now - gen < timedelta(minutes=100)
            fresh_cop = cop_at and now - datetime.fromisoformat(cop_at.replace('Z', '+00:00')) < timedelta(hours=3)
            if fresh_om and (args.modo == 'open-meteo' or fresh_cop):
                print(f'La previsión publicada ya es reciente ({pub["generatedAt"]}, Copernicus {cop_at}): no se repite')
                return
        except Exception as e:  # noqa: BLE001
            print(f'No se pudo comprobar la previsión publicada ({e}); se genera igualmente')
    start, end = now - timedelta(hours=72), now + timedelta(hours=72)
    OUT_DIR.mkdir(exist_ok=True)
    cop_file = OUT_DIR / 'copernicus.json'

    def previous_cop():
        """Última parte de Copernicus publicada, juntando la de cada región (API en GitHub Actions; en local, la del
        último modo completo). España también puede estar aún en la clave antigua «copernicus»."""
        try:
            if not args.publicar:
                return json.loads(cop_file.read_text()) if cop_file.exists() else None
            out = None
            for r in regions:
                part = None
                for key in (f'copernicus-{r}', 'copernicus') if r == 'es' else (f'copernicus-{r}',):
                    try:
                        part = json.loads(api_request(args.publicar[0], key))
                        break
                    except Exception:  # noqa: BLE001
                        continue
                if part is None:
                    warnings.append(f'Sin parte de Copernicus anterior de la región {r}')
                    continue
                if out is None:
                    out = {'generatedAt': part.get('generatedAt'), 'warnings': [], 'spots': {}}
                out['spots'].update(part.get('spots', {}))
            return out
        except Exception as e:  # noqa: BLE001
            warnings.append(f'Sin parte de Copernicus anterior ({e})')
        return None

    def previous_wind():
        """Viento de las horas pasadas de la última previsión publicada (ICON-EU y ECMWF solo dan horas futuras)."""
        try:
            pubs = []
            for r in regions:
                try:
                    if args.publicar:
                        path = '/api/prevision' if r == 'es' else f'/api/prevision/{r}'
                        req = urllib.request.Request(f'{args.publicar[0].rstrip("/")}{path}', headers={'User-Agent': 'divy-pipeline'})
                        pubs.append(json.loads(urllib.request.urlopen(req, timeout=60).read()))
                    elif (OUT_DIR / out_name(r)).exists():
                        pubs.append(json.loads((OUT_DIR / out_name(r)).read_text()))
                except Exception:  # noqa: BLE001
                    continue  # región nueva: aún sin previsión anterior
            out = {}
            for pub in pubs:
                t0 = datetime.fromisoformat(pub['window']['from'].replace('Z', '+00:00'))
                for sid, s in pub.get('spots', {}).items():
                    rows = {}
                    for i, v in enumerate(s.get('wind', [])):
                        t = t0 + timedelta(hours=i)
                        if v is not None and t < now:
                            rows[t.strftime('%Y-%m-%dT%H:00')] = {'wind': v, 'gust': s['gust'][i], 'wdir': s['wdir'][i]}
                    out[sid] = rows
                    if ECMWF01_OLAS:
                        # T127: el oleaje de las horas pasadas que ya no da ningún modelo (los spots que dejan Open-Meteo
                        # Marine, que sí las daba). Aparte: si falla, el viento anterior sigue.
                        try:
                            olas = {}
                            for i, v in enumerate(s.get('hs', [])):
                                t = t0 + timedelta(hours=i)
                                if v is not None and t < now:
                                    olas[t.strftime('%Y-%m-%dT%H:00')] = {'hs': v, 'dir': s['dir'][i], 'tp': s['tp'][i]}
                            prev_waves[sid] = olas
                        except Exception:  # noqa: BLE001
                            pass
            return out
        except Exception as e:  # noqa: BLE001
            warnings.append(f'Sin viento anterior para las horas pasadas ({str(e)[:80]})')
            return {}

    prev_waves = {}

    fresh_cop = False
    if args.modo == 'completo':
        # Si su servidor de acceso no responde, se leen los mismos datos directamente de su nube (arco.py, 14 oct).
        cop_spots = copernicus(spots, start, end + timedelta(hours=COP_EXTRA_H), direct=not copernicus_up(), sat_start=now - timedelta(days=SAT_DIAS))
        with_data = sum(1 for v in cop_spots.values() if v['currents'] or v['profiles'])  # 0 si no se pudo ni empezar
        if with_data >= 0.5 * len(spots):
            cop = {'generatedAt': iso(now), 'warnings': list(warnings), 'spots': {sid: {
                'seaCell': v['seaCell'], 'currents': v['currents'], 'waves': v['waves'], 'profiles': v['profiles'], 'satellite': v['satellite'], 'hr': v['hr'],
                **({'sinRumbo': v['sinRumbo']} if v.get('sinRumbo') else {})} for sid, v in cop_spots.items()}}
            fresh_cop = True
        else:
            # Fiabilidad (Luka, 13 oct): si Copernicus falla (p. ej. caída de su servidor de acceso), no se publica una
            # previsión vacía: se mantiene la última parte buena y se avisa.
            cop = previous_cop() or {'generatedAt': None, 'warnings': [], 'spots': {}}
            warnings.append(f'Copernicus no disponible ({with_data} de {len(spots)} spots con datos): se mantiene la parte de {cop.get("generatedAt")}')
            print(warnings[-1])
        # NASA PACE (global, 4 km): relleno de los días sin satélite de Copernicus. Va aparte: se descarga aunque Copernicus
        # esté caído y se guarda con su parte para las ejecuciones de Open-Meteo.
        sys.path.insert(0, str(Path(__file__).resolve().parent))
        from pace import PACE, VIIRS, pace_kd
        for key, product in (('pace', PACE), ('viirs', VIIRS)):
            rows_by_spot = pace_kd(spots, now, SAT_DIAS, SAT_BOX, warnings, product)
            if os.environ.get('EARTHDATA_USERNAME'):  # sin cuenta de la NASA no se vigila (se omite con su aviso)
                SAT_LATEST[product[0]] = max((r['date'] for rows in rows_by_spot.values() for r in rows), default=None)
            for sid, rows in rows_by_spot.items():
                cop['spots'].setdefault(sid, {})[key] = rows
            if rows_by_spot:
                fresh_cop = True  # hay algo nuevo que guardar, aunque la parte de Copernicus sea la anterior
        stalled = satellite_stalled(now)
        for msg in stalled:
            warnings.append(msg)
            print(f'::warning title=Satélite parado::{msg}')
        if fresh_cop:
            cop_file.write_text(json.dumps(cop, ensure_ascii=False, separators=(',', ':')))
    else:
        # Última parte de Copernicus: de la API (en GitHub Actions) o, en local, del último modo completo.
        cop = previous_cop()
        if cop is None:
            # Sin modo completo previo: se publica oleaje y viento; temperatura, corriente y satélite quedan «sin datos».
            cop = {'generatedAt': None, 'warnings': [], 'spots': {}}
            if not warnings:
                warnings.append('Sin parte de Copernicus: solo oleaje y viento')
        print(f'Copernicus de {cop.get("generatedAt")}')

    # T139: las particiones de esta ejecución (modo completo con Copernicus nuevo) o las de la última parte publicada donde
    # van las columnas (modo Open-Meteo o Copernicus caído). Nada de esto toca «cop» ni la previsión de producción.
    particiones = {}
    if T139:
        try:
            dest = t139_destinos(args.publicar)
            if args.modo == 'completo' and fresh_cop and any(v.get('trenes') for v in cop_spots.values()):
                from trenes import cargar_rayos
                con_rayos = cargar_rayos()  # solo los spots que pueden llevar trenes (la parte de staging, más pequeña)
                particiones = {sid: v['trenes'] for sid, v in cop_spots.items() if v.get('trenes') and sid in con_rayos}
                if not args.publicar:
                    (OUT_DIR / 't139-particiones.json').write_text(json.dumps(particiones, separators=(',', ':')))
            elif dest:
                particiones = t139_particiones_anteriores(dest[0], regions)
            elif not args.publicar and (OUT_DIR / 't139-particiones.json').exists():
                particiones = json.loads((OUT_DIR / 't139-particiones.json').read_text())
        except Exception as e:  # noqa: BLE001
            T139_AVISOS.append(f'T139: {type(e).__name__} {str(e)[:160]}')
        print(f'T139 ({T139}): particiones de {len(particiones)} spots')

    # La API marina de Open-Meteo solo para los spots sin oleaje o sin corriente regional de Copernicus (14 oct).
    cs = cop.get('spots', {})
    marine_for = {sid for sid in spots if not cs.get(sid, {}).get('waves') or not cs.get(sid, {}).get('currents')}
    sys.path.insert(0, str(Path(__file__).resolve().parent))  # con -I, la carpeta del script no está en el path
    ec_wind, ec_waves, ec_km = {}, None, None
    if ECMWF01:
        from ecmwf01 import ecmwf01
        try:
            abrigados = set(json.loads(ABRIGADOS.read_text())['spots'])
        except Exception as e:  # noqa: BLE001
            # Sin la lista no se enciende a medias: todo el viento sigue con ICON.
            abrigados = set(spots)
            warnings.append(f'ECMWF 0,1°: sin la lista de spots abrigados ({str(e)[:60]}); el viento sigue con ICON')
        pedir = spots if ECMWF01_OLAS else {sid: pos for sid, pos in spots.items() if sid not in abrigados}
        ec_wind, ec_waves, ec_km = ecmwf01(pedir, now, end, warnings, olas=ECMWF01_OLAS)
        ec_wind = {sid: v for sid, v in ec_wind.items() if sid not in abrigados}
        print(f'  · viento de ECMWF 0,1° para {len(ec_wind)} spots; {len(abrigados & set(spots))} de costa abrigada siguen con ICON')
    if ECMWF01_OLAS:
        # T127: con oleaje de ECMWF 0,1°, Open-Meteo Marine solo para los spots sin corriente o sin perfil de temperatura
        # de Copernicus (su corriente y su temperatura de superficie) y para los que se queden sin ningún oleaje.
        # Oleaje de ECMWF solo con su celda de mar a WAVE_MAX_KM o menos, como Copernicus (2.ª revisión: más lejos, en
        # canales y lagunas, tomaba el mar abierto; Gold Coast Seaway, 0,82 → 1,35 m). Los demás siguen con Open-Meteo.
        ec_waves = {sid: v for sid, v in ec_waves.items() if ec_km.get(sid, 99) <= WAVE_MAX_KM}
        if ec_waves:  # si ECMWF falla del todo, el criterio de siempre (sin gastar más cupo de Open-Meteo que antes)
            marine_for = {sid for sid in spots if not cs.get(sid, {}).get('currents') or not cs.get(sid, {}).get('profiles')
                          or not (cs.get(sid, {}).get('waves') or ec_waves.get(sid))}
    # Respaldo de la corriente (23 nov, sin aprobar): con DIVY_RESPALDO_LEJOS=1, Open-Meteo Marine también para los spots
    # que tienen corriente de Copernicus pero ninguna que la app use: regional a más de 3 km (LEJOS_KM) y global a más de
    # 10 km o sin ella. Hasta ahora no la pedían (el proceso creía que tenían corriente) y salían sin corriente. Fuera de
    # España cuentan en el cupo de siempre. Sin la variable, nada cambia.
    if RESPALDO_LEJOS:
        def sin_usable(sid):
            sc = cs.get(sid, {}).get('seaCell', {})
            regional = any(sc.get(k) is not None and sc[k] <= LEJOS_KM for k in ('med', 'ibi', 'reg'))
            return not regional and not (sc.get('glo') is not None and sc['glo'] <= 10)
        extra = {sid for sid in spots if cs.get(sid, {}).get('currents') and sin_usable(sid)} - marine_for
        marine_for |= extra
        print(f'  · respaldo de la corriente: Open-Meteo Marine también para {len(extra)} spots sin corriente usable')
    # Viento por modelos descargados enteros (viento.py): ICON-EU en Europa y, fuera, ECMWF (global, sin límite de
    # llamadas; catálogo mundial, 14 oct). Open-Meteo, más fino que ECMWF, solo para España fuera de ICON-EU (Canarias)
    # y los huecos.
    from viento import ecmwf, icon_eu, icon_global, in_icon_eu
    # T127: con ECMWF 0,1°, el resto de la cadena solo para los spots que se queden sin él.
    wind = dict(ec_wind)
    falta = {sid: pos for sid, pos in spots.items() if not wind.get(sid)}
    wind.update(icon_eu(falta, now, end, warnings))
    world = {sid: spots[sid] for sid in falta if not wind.get(sid) and region_of(sid) != 'es'}
    if ECMWF01:
        # Los modelos locales mejoran también el viento de ECMWF 0,1° (los mismos spots que sin el interruptor).
        local = {sid: pos for sid, pos in spots.items() if region_of(sid) != 'es' and not in_icon_eu(pos) and wind.get(sid)}
        if local:
            from viento_local import local_wind
            local_wind(local, wind, now, end, warnings)
    if world:
        # ICON global (~13 km; 15 oct) y, para lo que falte, ECMWF (~25 km).
        wind.update({k: v for k, v in icon_global(world, now, end, warnings).items() if v})
        rest = {sid: pos for sid, pos in world.items() if not wind.get(sid)}
        if rest:
            wind.update(ecmwf(rest, now, end, warnings))
        print(f'Viento fuera de Europa: {sum(1 for sid in world if wind.get(sid))} de {len(world)} spots (ICON global; ECMWF para {len(rest)})')
        # Viento de modelos locales donde existen: Puerto Rico e Islas Vírgenes, Hawái, Guam y Samoa (15 oct).
        from viento_local import local_wind
        local_wind(world, wind, now, end, warnings)
    wind_for = {sid for sid in spots if not wind.get(sid)}
    # Plan gratuito de Open-Meteo: 10.000 llamadas al día y 8 ejecuciones diarias. Si Copernicus o ECMWF fallan en todo
    # el mundo, no se puede pedir todo a Open-Meteo: primero España y, del resto, hasta completar el cupo.
    sin_respaldo = 0
    cupo = args.cupo_om - len(marine_for & {s for s in spots if region_of(s) == 'es'}) - len(wind_for & {s for s in spots if region_of(s) == 'es'})
    for name, group in (('Marine', marine_for), ('Forecast', wind_for)):
        rest = sorted(sid for sid in group if region_of(sid) != 'es')
        if len(rest) > max(0, cupo):
            group.difference_update(rest[max(0, cupo):])
            warnings.append(f'Open-Meteo {name}: {len(rest) - max(0, cupo)} spots fuera de España sin respaldo (cupo diario)')
            sin_respaldo += len(rest) - max(0, cupo)
        cupo -= min(len(rest), max(0, cupo))
    print(f'Open-Meteo Marine para {len(marine_for)} y Forecast para {len(wind_for)} de {len(spots)} spots')
    om = open_meteo(spots, start, end, marine_for, wind_for)
    no_wind = {sid: spots[sid] for sid in wind_for if not any(r.get('wind') is not None for r in om[sid].values())}
    wind.update(ecmwf(no_wind, now, end, warnings))
    from avisos import aemet, noaa  # avisos oficiales (FUENTES-DATOS.md, paso 2; NOAA: FUENTES-GLOBALES.md, 15 oct)
    alerts = aemet(spots, now, warnings)
    for sid, items in noaa(spots, now, warnings).items():
        alerts.setdefault(sid, []).extend(items)
    from boyas import buoys  # medidas reales de boyas (FUENTES-DATOS.md, paso 3)
    buoy = buoys(spots, now, warnings) if copernicus_up() else {}
    prev_wind = previous_wind()
    snapshots = {}
    for r in regions:
        ids = [sid for sid in spots if region_of(sid) == r]
        snapshots[r] = merge({sid: spots[sid] for sid in ids}, om, cop, now, start, end, alerts, buoy, wind, prev_wind,
                             ec_waves if ECMWF01_OLAS else None, ec_km if ECMWF01_OLAS else None, prev_waves)
        snapshots[r]['region'] = r
        # Consumo de Open-Meteo de esta ejecución (T103/T66, 7 nov): el vigilante de la API suma el del día por grupo de
        # regiones y avisa al 80 % del plan gratuito. Cada spot pedido cuenta como una llamada (Marine y Forecast aparte).
        snapshots[r]['consumo'] = {'openMeteo': {'llamadas': len(marine_for) + len(wind_for), 'marine': len(marine_for), 'forecast': len(wind_for),
                                                 'sinRespaldo': sin_respaldo, 'grupo': ' '.join(sorted(args.regiones)) if args.regiones else 'todas',
                                                 'limiteDia': OM_LIMITE_DIA}}
        (OUT_DIR / out_name(r)).write_text(json.dumps(snapshots[r], ensure_ascii=False, separators=(',', ':')))
    snapshots_t139 = {}
    if T139 and particiones and (t139_destinos(args.publicar) or not args.publicar):
        try:
            snapshots_t139 = t139_previsiones(snapshots, particiones, regions, (t139_destinos(args.publicar) or ['https://joindivy.com'])[0])
            if not args.publicar:
                for r, snap in snapshots_t139.items():
                    (OUT_DIR / f't139-{out_name(r)}').write_text(json.dumps(snap, ensure_ascii=False, separators=(',', ':')))
        except Exception as e:  # noqa: BLE001
            T139_AVISOS.append(f'T139: {type(e).__name__} {str(e)[:160]}')
            snapshots_t139 = {}
    n_hours = sum(sum(v is not None for v in s['hs']) for snap in snapshots.values() for s in snap['spots'].values())
    print(f'OK salida/ · {len(spots)} spots · {n_hours} horas · avisos: {warnings or "ninguno"}')
    if args.muestra:
        resumen = summary(snapshots, time.time() - t_start)
        (OUT_DIR / 'resumen.json').write_text(json.dumps(resumen, ensure_ascii=False, indent=1))
        print(json.dumps(resumen, ensure_ascii=False, indent=1))
        return
    # Sin oleaje ni viento la previsión no sirve: no se publica para no tapar la anterior.
    if n_hours == 0:
        sys.exit('Open-Meteo no devolvió horas: no se publica')
    if args.publicar:
        # T139: donde van las columnas, la previsión con ellas y la parte de Copernicus con las particiones; en el resto
        # (producción con «pruebas»), exactamente lo de siempre.
        # Primero todo lo de siempre, en el mismo orden; después, aparte y sin poder cortar lo anterior, lo de T139.
        dest = t139_destinos(args.publicar) if snapshots_t139 else []
        normal = [u for u in args.publicar if u not in dest]
        partes = {}
        if args.modo == 'completo' and fresh_cop:
            # La parte de Copernicus, por regiones (con el mundo entero no cabría en una sola clave de KV).
            for r in regions:
                ids = {sid for sid in spots if region_of(sid) == r}
                partes[r] = {**cop, 'spots': {k: v for k, v in cop['spots'].items() if k in ids}}
                if normal:
                    publish(normal, f'copernicus-{r}', partes[r])
        for r in regions:
            # España sigue en «actual» (la app anterior la lee de /api/prevision).
            if normal:
                publish(normal, 'actual' if r == 'es' else f'actual-{r}', snapshots[r])
        for r in regions:
            con_trenes = {}
            if r in partes:
                con_trenes[f'copernicus-{r}'] = ({**partes[r], 'spots': {k: {**v, **({'trenes': particiones[k]} if k in particiones else {})}
                                                                         for k, v in partes[r]['spots'].items()}}, partes[r])
            con_trenes['actual' if r == 'es' else f'actual-{r}'] = (snapshots_t139[r] if dest else None, snapshots[r])
            for key, (t139, normal_data) in con_trenes.items():
                if not dest:
                    continue
                try:
                    publish(dest, key, t139)
                except BaseException as e:  # noqa: BLE001 — publish() sale con sys.exit; aquí no puede parar nada
                    print(f'::warning title=T139::no se pudo publicar «{key}» con trenes ({e}); va la de siempre')
                    try:
                        publish(dest, key, normal_data)
                    except BaseException as e2:  # noqa: BLE001
                        print(f'::warning title=T139::tampoco la de siempre en «{key}» ({e2})')
    print(f'Tiempo total: {(time.time() - t_start) / 60:.1f} min')
    # Un satélite parado ya no pone el trabajo en rojo (9 nov): sale como advertencia («::warning::» más arriba) y lo
    # sigue el vigilante del Worker («Satélite», un solo correo si pasa de 4 días). Así el rojo y el correo de GitHub
    # quedan solo para fallos de verdad.


if __name__ == '__main__':
    main()
