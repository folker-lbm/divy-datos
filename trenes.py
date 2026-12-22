"""
T139: oleaje por trenes con la exposición de T126. En la previsión, solo con DIVY_T139 (pipeline.py): «pruebas» publica las
columnas fE, k, minReg y tD solo en divy-staging; «1», en todas partes (OK de Luka del 22 dic: solo pruebas). Sin la
variable, la previsión no cambia. En sombra lo usa experimento_t139.py (rama t139-trenes).

Hoy el motor toma el oleaje TOTAL (altura, dirección media y periodo de pico) y lo multiplica por 1, 0,6 o 0,25 según la
dirección media caiga dentro del sector abierto del spot, a menos de 30° o fuera (y 0,6 con lo que solo abriga el
arrecife). Con mar de viento de un lado y mar de fondo de otro, la dirección media no es la de ninguno. Aquí:

1. Cada tren por separado: mar de viento (`VHM0_WW`, `VMDR_WW`, `VTM01_WW`) y los dos mares de fondo (`_SW1`, `_SW2`),
   cada uno con su altura, su dirección (de dónde viene) y su periodo medio, en la misma celda de mar de Copernicus que
   usa la previsión. La energía que las particiones no recogen se reparte entre ellas en proporción a la suya.
2. La exposición de T126, rayo a rayo (72 rayos de 30 km cada 5°; `s`, camino de mar de fondo con difracción por
   Fresnel 8; `f`, km de agua; docs/T126-METODO.md). Un tren llega al spot con la fracción de su energía que viene por
   rayos con camino abierto, repartida con la dispersión direccional de su tipo de mar (el abanico):
   D(θ) ∝ cos^(2s)((θ − θ0)/2). Los s_max de Goda (2000) son 10 (mar de viento), 25 (mar de fondo corto) y 75 (largo),
   pero valen en la frecuencia de pico; el tren entero (una partición) está más abierto porque s cae lejos del pico
   (Mitsuyasu et al. 1975). Integrado en frecuencia, la misma energía fuera de ±30° la da un s de 5, 12 y 28
   (revisión independiente del 27 nov), y eso es lo que se usa. Con T139_ABANICO=pico, los s_max tal cual.
   Altura en el spot = altura del tren × √(fracción) × arrecife, nunca menos de SUELO.
3. El mar de viento es el mayor de dos: el del modelo que entra por los rayos y el que el viento de la previsión forma
   sobre el agua que hay delante (fetch de su dirección, media de ±15°; SPM 1984, como T126), sin pasar del del modelo.
4. El mar en la entrada es la suma de energías de los tres: √(Hw² + H1² + H2²). Se publica como factor sobre el total.
5. Entradas desde costa: el periodo largo baja el umbral (no cambia la altura que se enseña). La altura de rotura crece
   como H0^0,8 · T^0,4 (Komar y Gaughan 1972), así que a igual altura en mar abierto un mar de periodo T rompe como uno
   de T_REF con la altura multiplicada por (T/T_REF)^0,4 ≈ √(T/T_REF); el umbral se divide por √(T/T_REF), solo hacia
   abajo y con tope K_MAX. T es el periodo medio (Tm01) del tren que más energía mete; T_REF = 8 s de Tm01 son unos
   10 s de periodo de pico. En barco, sin cambio.
6. Viento y rachas cuentan si el viento sopla desde una dirección con agua suficiente para formar mar de 0,25 m con
   40 km/h (el criterio con el que T126 da una dirección por abrigada del viento), en lugar de «dentro del sector».
7. Barco (decisión del 1 dic): con el oleaje total por encima del umbral difícil de barco, el punto de barco no sale
   bueno, porque la travesía hasta el punto abrigado también cuenta (Berlengas con 3 m). Fija un color mínimo
   (regular, columna `minReg`), no la altura en la entrada.
9. Validación con satélite del 1 dic (100 spots, 4 revisores):
   - el mar de viento que se forma delante también pasa por el factor del arrecife (antes no: lagoons en rojo falso);
   - un mar de viento cuya dirección media llega tapada (los 7 rayos de ±15° sin camino) no se reabre con el abanico:
     llega por su suelo, que es SUELO_VIENTO (0,10), porque el mar corto apenas se refracta;
   - el periodo solo baja el umbral si el tren que manda llega de verdad (no por el suelo) y con al menos 0,4 m;
   - margen: si el factor de la entrada queda a menos de 0,1 del de hoy, se usa el de hoy (sin cambios por centímetros).
8. Spots curados a mano (decisión del 1 dic): siguen con el sector curado y sin trenes hasta revisarlos
   (`datos/t139-curados.json`, 180: los que T126 dejó como estaban y el sector de Canarias de las fuentes).
"""
import gzip
import json
import math
import os
from pathlib import Path

G = 9.81
PASO = 5  # grados entre rayos (T126)
N_RAYOS = 72
if os.environ.get('T139_ABANICO') == 'pico':
    S_VIENTO, S_FONDO_CORTO, S_FONDO_LARGO = 10, 25, 75  # Goda 2000: s_max en la frecuencia de pico
else:
    S_VIENTO, S_FONDO_CORTO, S_FONDO_LARGO = 5, 12, 28  # el mismo abanico integrado en frecuencia
T_FONDO_LARGO = 10.0  # s (periodo medio): desde aquí, mar de fondo largo (aproximación; Goda usa el peralte)
T_REF = 8.0  # s (periodo medio, unos 10 s de pico): referencia del umbral de mar de la entrada desde costa
K_MAX = 1.5  # tope del factor del periodo (el umbral de 0,5 m nunca baja de 0,33 m)
VIENTO_REF, MAR_REF = 40.0, 0.25  # km/h y m: criterio de T126 para que el viento cuente
# Suelo de la altura de cada tren en la entrada: el «abrigado» del motor de hoy (0,25). El rayo recto no ve la
# refracción ni las reflexiones, que meten mar de fondo detrás de las puntas (Honolua Bay con el mar del norte, prueba del
# 27 nov); con el suelo, ningún tren llega más flojo de lo que hoy llega el oleaje a un spot abrigado.
SUELO = float(os.environ.get('T139_SUELO', 0.25))
SUELO_VIENTO = float(os.environ.get('T139_SUELO_VIENTO', 0.10))  # validación del 1 dic: el mar corto no dobla la tierra
K_ALTURA_MIN = 0.4  # m en la entrada del tren que manda para que el periodo baje el umbral
BANDA = float(os.environ.get('T139_BANDA', 0.1))  # margen frente al factor de hoy
# Validación del 22 dic: si el total pasa de 1,5 veces la suma de las particiones, no cuentan el mismo mar (Cueva del
# Zorro: 0,75 m del noreste en el total y 0,3 m del noroeste en las particiones). Esa hora sigue como hoy.
ESCALA_MAX = float(os.environ.get('T139_ESCALA_MAX', 1.5))
ARRECIFE = 0.6  # el «algo expuesto» del motor de hoy para lo que solo abriga el arrecife (T126, opción D)
BARCO_DIFICIL, BARCO_BUENO = 1.5, 0.8  # umbrales de mar de barco del motor (thresholdsFor)
TOPE_BARCO = os.environ.get('T139_TOPE_BARCO', '1') != '0'
RAYOS = Path(__file__).resolve().parent / 'datos' / 't139-rayos.json.gz'
# Spots que no usan los trenes (siguen con el sector): en tierra de OSM, con la posición aproximada o movida más de
# 0,5 km, o con la coordenada redondeada (prueba y revisión del 27 nov).
EXCLUIDOS = Path(__file__).resolve().parent / 'datos' / 't139-excluidos.json'
CURADOS = Path(__file__).resolve().parent / 'datos' / 't139-curados.json'
CON_CURADOS = os.environ.get('T139_CURADOS') == '1'  # para comparar: los curados también con trenes
SIN_ARRECIFE = object()


def ua(u):
    """SPM 1984, ec. 3-28: viento ajustado (m/s)."""
    return 0.71 * u ** 1.23


def hm0_viento(u_kmh, f_km):
    """Mar de viento limitado por el fetch (SPM 1984, ec. 3-33 y 3-34), en m."""
    if u_kmh is None or f_km is None or u_kmh <= 0 or f_km <= 0:
        return 0.0
    u = ua(u_kmh / 3.6)
    return min(1.6e-3 * u * math.sqrt(f_km * 1000 / G), 0.2433 * u * u / G)


def cargar_rayos(path=RAYOS, excluidos=EXCLUIDOS):
    """{id: {"f": [72 km], "s": "0/1 x 72", "c": [lat, lng]}} de T126 (mundo, 19 nov) y de España (mismo método, 27 nov),
    sin los excluidos ni los curados. `c`, la coordenada con la que se calcularon (catálogo de T186, 22 dic; ulong-channel,
    laje-do-cavalo-marinho-joao-fernandinho y ventanas-del-canelo, rehechos con su coordenada nueva)."""
    with gzip.open(path, 'rt') as fh:
        rayos = json.load(fh)
    fuera = dict(json.loads(Path(excluidos).read_text())['spots']) if excluidos and Path(excluidos).exists() else {}
    if not CON_CURADOS and CURADOS.exists():
        fuera.update(json.loads(CURADOS.read_text()))
    return {k: v for k, v in rayos.items() if k not in fuera}


def _idx(deg):
    return int(round((deg % 360) / PASO)) % N_RAYOS


def fetch_dir(rayo, deg):
    """Fetch de una dirección: media de los 7 rayos en ±15° (T126)."""
    i = _idx(deg)
    return sum(rayo['f'][(i + k) % N_RAYOS] for k in range(-3, 4)) / 7


def s_de(tipo, tm):
    """Dispersión del tren según el tipo de mar."""
    if tipo == 'ww':
        return S_VIENTO
    return S_FONDO_LARGO if tm is not None and tm >= T_FONDO_LARGO else S_FONDO_CORTO


_PESOS = {}


def _pesos(s):
    """Pesos de la dispersión direccional en los rayos a ±90° (cos^(2s) de la mitad del ángulo), normalizados."""
    if s not in _PESOS:
        w = [math.cos(math.radians(k * PASO) / 2) ** (2 * s) for k in range(-18, 19)]
        tot = sum(w)
        _PESOS[s] = [x / tot for x in w]
    return _PESOS[s]


def fraccion(rayo, deg, s):
    """Fracción de la energía de un tren que viene de `deg` y llega por rayos con camino abierto."""
    i, w = _idx(deg), _pesos(s)
    return sum(w[k + 18] for k in range(-18, 19) if rayo['s'][(i + k) % N_RAYOS] == '1')


def distancia_sector(d, sector):
    """Distancia angular (°) de una dirección al sector [desde, hasta]; 0 si está dentro (synthesis.ts)."""
    desde, hasta = sector
    if hasta - desde >= 360:
        return 0
    n = lambda a: a % 360  # noqa: E731
    ancho = n(hasta - desde)
    if n(d - desde) <= ancho:
        return 0
    return min(n(desde - d), n(d - n(desde + ancho)))


def factor_arrecife(d, sector, arrecife):
    """Como el motor de hoy (T126, opción D): una dirección dentro del sector que solo abriga el arrecife (fuera de
    `reefOpen`, o todo el sector con `reefOpen: null`) llega al 60 %. Los rayos solo ven la tierra, no los arrecifes."""
    if arrecife is SIN_ARRECIFE or sector is None or distancia_sector(d, sector) > 0:
        return 1.0
    return ARRECIFE if arrecife is None or distancia_sector(d, arrecife) > 0 else 1.0


def viento_cuenta(rayo, wdir):
    """¿Cuenta el viento? Sí si sobre el agua de su dirección se forma mar de 0,25 m con 40 km/h (T126)."""
    return hm0_viento(VIENTO_REF, fetch_dir(rayo, wdir)) >= MAR_REF


def entrada(rayo, trenes, viento=None, total=None, sector=None, arrecife=SIN_ARRECIFE, barco=False):
    """Mar en la entrada. `trenes`: {'ww': (hs, dir, tm), 'sw1': ..., 'sw2': ...} (cualquiera puede faltar o ser None).
    `viento`: (km/h, dirección) de la previsión. `total`: altura del oleaje total (VHM0) en la celda. `sector` y
    `arrecife`: `open` y `reefOpen` del catálogo (sin `reefOpen`, SIN_ARRECIFE). `barco`: entrada en barco.
    Devuelve (altura en m, periodo medio del tren dominante o None, detalle {tren: [altura en la entrada, periodo,
    limitado por el suelo, dirección de donde viene]}; el mar de viento formado delante sale como 'local', con la
    dirección del viento).

    Correcciones de la prueba y de la revisión del 27 nov:
    - Las particiones no siempre suman toda la energía del total (en el global, la mediana es el 96 % de la altura y el
      10 % peor, el 86 %). La que falta se reparte entre los trenes en proporción a la suya, para que un spot abierto a
      todo reciba el total, como hoy, y no salga más verde solo por eso.
    - El mar de viento que se forma delante no puede ser mayor que el del modelo en la celda de mar abierto (el SPM no
      limita por duración; con fetch de 30 km daba más que el modelo).
    - El suelo va después del arrecife: ningún tren llega por debajo del 25 %, como hoy un spot abrigado.
    - Si el total pasa de ESCALA_MAX veces la suma de las particiones, devuelve (None, None, {}): esa hora, como hoy."""
    crudos = {k: t for k in ('ww', 'sw1', 'sw2') if (t := trenes.get(k)) and t[0] is not None and t[1] is not None and t[0] > 0}
    suma = math.sqrt(sum(t[0] ** 2 for t in crudos.values()))
    if total and suma == 0:
        return None, None, {}  # hay oleaje pero ninguna partición: esa hora, como hoy (revisión del 22 dic)
    escala = total / suma if total and suma > 0 else 1.0
    if escala > ESCALA_MAX:
        return None, None, {}  # el total y las particiones no cuadran: esa hora, como hoy
    det = {}
    for k, (hs, d, tm) in crudos.items():
        suelo = SUELO_VIENTO if k == 'ww' else SUELO
        tapado = k == 'ww' and not any(rayo['s'][(_idx(d) + j) % N_RAYOS] == '1' for j in range(-3, 4))
        f = 0.0 if tapado else math.sqrt(fraccion(rayo, d, s_de(k, tm))) * factor_arrecife(d, sector, arrecife)
        det[k] = [hs * escala * max(suelo, f), tm, f <= suelo, d]
    if viento and viento[0] is not None and viento[1] is not None:
        tope = crudos['ww'][0] * escala if 'ww' in crudos else 0.0
        local = min(hm0_viento(viento[0], fetch_dir(rayo, viento[1])), tope) * factor_arrecife(viento[1], sector, arrecife)
        if local > det.get('ww', [0])[0]:
            det.pop('ww', None)
            det['local'] = [local, None, False, viento[1]]  # sin periodo: el mar corto que se forma delante no baja el umbral
    h = math.sqrt(sum(v[0] ** 2 for v in det.values()))
    dom = max(det.values(), key=lambda v: v[0]) if det else None
    tm_dom = dom[1] if dom and not dom[2] and dom[0] >= K_ALTURA_MIN else None
    return h, tm_dom, det


def factor_hoy(d, sector, arrecife=SIN_ARRECIFE):
    """Factor del motor de hoy para el oleaje total que viene de `d`: 1 dentro del sector (0,6 si solo abriga el
    arrecife), 0,6 a menos de 30° y 0,25 fuera."""
    dist = distancia_sector(d, sector)
    if dist == 0:
        return factor_arrecife(d, sector, arrecife)
    return 0.6 if dist < 30 else 0.25


def factor_entrada(h, total, sector, arrecife=SIN_ARRECIFE):
    """fE: factor del mar en la entrada sobre el total, con el margen frente al de hoy. `total`: (altura, dirección)."""
    if not total or not total[0]:
        return None
    fe = h / total[0]
    if total[1] is not None and sector is not None:
        hoy = factor_hoy(total[1], sector, arrecife)
        if abs(fe - hoy) < BANDA:
            return hoy
    return round(fe, 3)


def minimo_barco(total, barco):
    """1 si el punto de barco no puede salir bueno por el mar de fuera (fija regular como mínimo); si no, 0."""
    return int(bool(barco and TOPE_BARCO and total is not None and total > BARCO_DIFICIL))


def factor_periodo(tm, barco):
    """Factor por el que se divide el umbral de mar de la entrada desde costa (1 si no cambia)."""
    if barco or tm is None or tm <= T_REF:
        return 1.0
    return min(K_MAX, math.sqrt(tm / T_REF))


def misma_fuente(sombra_tag, sombra_km, celdas_publicadas):
    """¿Viene el oleaje publicado de la misma celda de Copernicus que la sombra? `celdas_publicadas`: `seaCellKm` de la
    previsión. La previsión usa el primero de MEDSEA, IBI, regional (también CARICOOS) y global que tenga celda a 10 km
    o menos; si es otro modelo, u otra celda, los trenes no se aplican (CARICOOS en Puerto Rico y las Islas Vírgenes)."""
    for tag in ('med', 'ibi', 'reg', 'glo'):
        km = (celdas_publicadas or {}).get('wav' + tag.capitalize())
        if km is not None and km <= 10:
            return tag == sombra_tag and abs(km - sombra_km) <= 0.15
    return False


# --- En la previsión (pipeline.py, solo con DIVY_T139) -------------------------------------------------------------------
# Las particiones se piden aparte del oleaje de siempre, en peticiones propias y en paralelo: si fallan, el oleaje y la
# previsión salen exactamente igual que sin la variable, solo que sin columnas de trenes.
VARS_PARTICIONES = ['VHM0', 'VHM0_WW', 'VMDR_WW', 'VTM01_WW', 'VHM0_SW1', 'VMDR_SW1', 'VTM01_SW1', 'VHM0_SW2', 'VMDR_SW2', 'VTM01_SW2']
_TRENES = (('ww', 'VHM0_WW', 'VMDR_WW', 'VTM01_WW'), ('sw1', 'VHM0_SW1', 'VMDR_SW1', 'VTM01_SW1'), ('sw2', 'VHM0_SW2', 'VMDR_SW2', 'VTM01_SW2'))
# Los mismos modelos y la misma prioridad que el oleaje de pipeline.py (copernicus() y merge()).
MODELOS = [
    ('med', 'cmems_mod_med_wav_anfc_4.2km_PT1H-i', lambda z: z['kind'] == 'med'),
    ('ibi', 'cmems_mod_ibi_wav_anfc_0.027deg_PT1H-i', lambda z: z['inIbi']),
    ('reg', 'cmems_mod_nws_wav_anfc_1.5km_PT1H-i', lambda z: z['kind'] == 'nws'),
    ('reg', 'cmems_mod_bal_wav_anfc_PT1H-i', lambda z: z['kind'] == 'bal'),
    ('reg', 'cmems_mod_blk_wav_anfc_2.5km_PT1H-i', lambda z: z['kind'] == 'blk'),
]
GLOBAL = 'cmems_mod_glo_wav_anfc_0.083deg_PT3H-i'
ORDEN = ('med', 'ibi', 'reg', 'glo')
COLUMNAS = ('fE', 'k', 'minReg', 'tD')
COORD_MAX_KM = 0.1  # los rayos valen para su coordenada (`c`); si el catálogo la mueve más, ese spot va sin trenes


def _km(a, b):
    la = math.radians((a[0] + b[0]) / 2)
    return math.hypot((a[0] - b[0]) * 111.2, (a[1] - b[1]) * 111.2 * math.cos(la))


def _entero(v, escala):
    v = float(v)
    return None if not math.isfinite(v) else int(round(v * escala))


def descargar_particiones(spots, zonas, t0, t1, abrir, abrir_directo, celda, max_km, avisos):
    """Particiones del oleaje por spot, del modelo de más prioridad que llega (MEDSEA > IBI > regional > global, celda a
    `max_km` o menos, la misma que el oleaje: `celda` es nearest_sea_cell de pipeline.py sobre VHM0).
    Devuelve {sid: {'tag', 'km', 't0': 'AAAA-MM-DDTHH:00', 'v': [hora: [hs·100, ww hs·100, dir, tm·10, sw1 ..., sw2 ...]]}}
    (enteros; None si falta). `avisos`: lista propia (no la de la previsión, que debe salir igual)."""
    import numpy as np
    from concurrent.futures import ThreadPoolExecutor

    res = {sid: {} for sid in spots}

    def una(tag, ds_id, z):
        try:
            try:
                ds = abrir(dataset_id=ds_id, variables=VARS_PARTICIONES, start_datetime=t0, end_datetime=t1, **z['bounds'])
            except Exception as e:  # noqa: BLE001
                # Solo con el servidor de acceso caído, como pipeline.py (no doblar peticiones por otros fallos).
                if abrir is abrir_directo or 'CouldNotConnectToAuthenticationSystem' not in f'{type(e).__name__} {e}':
                    raise
                avisos.append(f'T139 {tag}: el acceso normal falla ({type(e).__name__}); lectura directa')
                ds = abrir_directo(dataset_id=ds_id, variables=VARS_PARTICIONES, start_datetime=t0, end_datetime=t1, **z['bounds'])
            arr = {v: ds[v].load() for v in VARS_PARTICIONES}
            tiempos = arr['VHM0'].time.values
            vals = {v: arr[v].values for v in VARS_PARTICIONES}
            if tag == 'glo':
                # Cada 3 h: a horas, como el oleaje de pipeline.py (altura y periodo lineales; dirección por componentes).
                t_in = tiempos.astype('datetime64[s]').astype(np.int64)
                horas = np.arange(tiempos[0], tiempos[-1] + np.timedelta64(1, 'h'), np.timedelta64(1, 'h'))
                t_out = horas.astype('datetime64[s]').astype(np.int64)
                lerp = lambda a: np.apply_along_axis(lambda col: np.interp(t_out, t_in, col), 0, a)  # noqa: E731
                for v in VARS_PARTICIONES:
                    if v.startswith('VMDR'):
                        rad = np.radians(vals[v])
                        vals[v] = (np.degrees(np.arctan2(lerp(np.sin(rad)), lerp(np.cos(rad)))) + 360) % 360
                    else:
                        vals[v] = lerp(vals[v])
                tiempos = horas
            for sid in z['ids']:
                c = celda(arr['VHM0'].isel(time=0), spots[sid])
                if c is None or c[2] > max_km:
                    continue
                i, j, d = c
                filas = []
                for n in range(len(tiempos)):
                    fila = [_entero(vals['VHM0'][n, i, j], 100)]
                    for _, a, b, cc in _TRENES:
                        fila += [_entero(vals[a][n, i, j], 100), _entero(vals[b][n, i, j], 1), _entero(vals[cc][n, i, j], 10)]
                    filas.append(fila)
                res[sid][tag] = {'tag': tag, 'km': round(d, 1), 't0': str(tiempos[0])[:13] + ':00', 'v': filas}
        except Exception as e:  # noqa: BLE001
            avisos.append(f'T139 {tag} {ds_id} (zona {", ".join(z["ids"][:2])}…): {type(e).__name__} {str(e)[:160]}')

    # 3 a la vez (el oleaje de siempre ya usa 6): menos carga sobre Copernicus mientras corre la previsión.
    with ThreadPoolExecutor(max_workers=3) as pool:
        list(pool.map(lambda a: una(*a), [(tag, ds_id, z) for tag, ds_id, ok in MODELOS for z in zonas if ok(z)]))
    # El global, en las zonas con algún spot sin particiones regionales.
    falta = [z for z in zonas if any(not res[sid] for sid in z['ids'])]
    with ThreadPoolExecutor(max_workers=3) as pool:
        list(pool.map(lambda z: una('glo', GLOBAL, z), falta))
    out = {}
    for sid, por_tag in res.items():
        tag = next((t for t in ORDEN if t in por_tag), None)
        if tag:
            out[sid] = por_tag[tag]
    return out


def _fila(x, hora):
    """Fila de `descargar_particiones` para la hora 'AAAA-MM-DDTHH:00', o None."""
    from datetime import datetime

    n = int((datetime.fromisoformat(hora) - datetime.fromisoformat(x['t0'])).total_seconds() // 3600)
    return x['v'][n] if 0 <= n < len(x['v']) else None


def columnas(snap, particiones, catalogo, rayos):
    """Añade fE, k, minReg y tD a los spots con trenes de una previsión v4 (`snap`, que se modifica; dárselo copiado).
    Solo en las horas cuyo oleaje publicado sale del mismo modelo y la misma celda que las particiones (misma altura y
    misma distancia a la celda); en las demás (Open-Meteo, ECMWF, la previsión anterior, otro modelo), None, y la app
    valora como siempre. `catalogo`: {id: spot del catálogo}. `rayos`: cargar_rayos(). Devuelve cuántos spots las llevan."""
    from datetime import datetime, timedelta

    t0 = datetime.fromisoformat(snap['window']['from'].replace('Z', '+00:00')).replace(tzinfo=None)
    con = 0
    for sid, sp in snap['spots'].items():
        x, ray, s = particiones.get(sid), rayos.get(sid), catalogo.get(sid)
        if not x or not ray or not s or not s.get('open'):
            continue
        if ray.get('c') and _km(ray['c'], (s['coord']['lat'], s['coord']['lng'])) > COORD_MAX_KM:
            continue  # el catálogo ha movido el spot: sus rayos son de otra coordenada
        # El oleaje publicado sale del primer modelo con celda a 10 km o menos: tiene que ser el de las particiones.
        if not misma_fuente(x['tag'], x['km'], sp.get('seaCellKm')):
            continue
        sector, arrecife = s['open'], s.get('reefOpen', SIN_ARRECIFE)
        barco = (s.get('entry') or {}).get('label') == 'Barco'
        n = len(sp['hs'])
        cols = {k: [None] * n for k in COLUMNAS}
        for i in range(n):
            hs, d = sp['hs'][i], sp['dir'][i]
            # Tope de barco en todas las horas con oleaje (solo depende del total): también en las que quedan como hoy.
            if hs is not None and minimo_barco(hs, barco):
                cols['minReg'][i] = 1
            fila = _fila(x, (t0 + timedelta(hours=i)).strftime('%Y-%m-%dT%H:00'))
            if hs is None or d is None or not fila or fila[0] is None or abs(fila[0] / 100 - hs) > 0.005:
                continue  # el oleaje de esa hora no sale de estas particiones
            trenes = {}
            for j, k in enumerate(('ww', 'sw1', 'sw2')):
                a, b, c = fila[1 + 3 * j: 4 + 3 * j]
                trenes[k] = None if a is None or b is None else (a / 100, b, None if c is None else c / 10)
            h, tm, det = entrada(ray, trenes, (sp['wind'][i], sp['wdir'][i]), hs, sector, arrecife, barco)
            fe = None if h is None else factor_entrada(h, (hs, d), sector, arrecife)
            if fe is None:
                continue
            dom = max(det.values(), key=lambda v: v[0]) if det else None
            cols['fE'][i] = fe
            cols['k'][i] = round(factor_periodo(tm, barco), 3)
            cols['minReg'][i] = minimo_barco(hs, barco)
            cols['tD'][i] = None if dom is None or dom[3] is None else int(round(dom[3])) % 360
        if any(v is not None for v in cols['fE']) or any(cols['minReg']):
            sp.update(cols)
            con += 1
    return con
