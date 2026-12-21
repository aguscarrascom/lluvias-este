"""Junta la lluvia de INUMET, INIA y NASA (IMERG) y la guarda en datos/*.json.

Cada fuente se consulta por separado: si una falla o no permite el acceso, se
conserva lo que ya había y queda anotado en "estado". No intenta esquivar
bloqueos ni verificaciones de los sitios.
"""
import csv, html, io, json, os, re, sys, urllib.request
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone, date

RAIZ = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "datos")
UY = timezone(timedelta(hours=-3))
AGENTE = "LluviasDelEste/1.0 (recolector diario sin fines de lucro; https://github.com/%s)" % os.environ.get("GITHUB_REPOSITORY", "local")
URL_INUMET = "https://www.inumet.gub.uy/reportes/estadoActual/datos_inumet_ui_publica.mch"
URL_PP = "https://gras.inia.uy/agroclima/INIA_WN/datos/TyT/INIA_TyT_PP_dia.csv"
URL_PL = "https://gras.inia.uy/gras/es/ConsultasWebDBC/ver_datos_consulta/?est=4&f_ini=%s&f_fin=%s&vars=51"
# nombre en la app -> códigos de INUMET, en orden de preferencia
INUMET = {"INUMET Treinta y Tres": [272, 1342], "INUMET Illescas": [1768], "INUMET Lavalleja": [1334]}
PP, PL, ID_PP = "INIA Palo a Pique", "INIA Paso de la Laguna", 585


def bajar(url, seg=60):
    with urllib.request.urlopen(urllib.request.Request(url, headers={"User-Agent": AGENTE}), timeout=seg) as r:
        return r.read()


def numero(x):
    if x is None:
        return None
    s = str(x).strip().replace(",", ".")
    if s.upper().startswith("TRAZA"):
        return 0.0
    try:
        v = float(s)
    except ValueError:
        return None
    return v if 0 <= v <= 600 else None


def leer_inumet(j):
    """Lluvia de 7 a 7, fechada el día en que cierra (así la muestra el panel de INUMET)."""
    fechas = [datetime.fromisoformat(f.replace(".000", "").replace("Z", "+00:00")) for f in j["fechas"]]
    fila = {e["id"]: k for k, e in enumerate(j["estaciones"])}
    var = {v["idStr"]: k for k, v in enumerate(j["variables"])}
    diaria, horaria = j["observaciones"][var["R3"]], j["observaciones"][var["precipHoraria"]]

    def horas(est):  # el valor de la hora t es lo caído entre t-1 y t
        if est not in fila:
            return {}
        d = horaria["datos"][fila[est]]
        return {fechas[i].astimezone(UY): numero(v) for i, v in zip(horaria["iFechas"], d) if numero(v) is not None}

    def suma(h, desde):  # 24 horas desde `desde`; acepta que falte una sola
        v = [h[t] for t in (desde + timedelta(hours=n) for n in range(1, 25)) if t in h]
        return round(sum(v), 1) if len(v) >= 23 else None

    dias = sorted({fechas[i].astimezone(timezone.utc).date() for i in diaria["iFechas"]})
    out = {}
    for nombre, ids in INUMET.items():
        r = {}
        for est in ids:
            if est not in fila:
                continue
            for i, v in zip(diaria["iFechas"], diaria["datos"][fila[est]]):
                d = fechas[i].astimezone(timezone.utc).date().isoformat()
                if numero(v) is not None:
                    r.setdefault(d, numero(v))
        for est in ids:
            h = horas(est)
            for d in dias:
                if d.isoformat() not in r:
                    s = suma(h, datetime(d.year, d.month, d.day, 7, tzinfo=UY) - timedelta(days=1))
                    if s is not None:
                        r[d.isoformat()] = s
        out[nombre] = r
    h, r = horas(ID_PP), {}  # Palo a Pique llega también por esta vía, por hora: día 0 a 24
    for d in {t.date() for t in h}:
        s = suma(h, datetime(d.year, d.month, d.day, tzinfo=UY))
        if s is not None:
            r[d.isoformat()] = s
    return out, r


def leer_toa5(txt):
    """Archivo diario Campbell: el registro de las 00:00 corresponde al día que termina."""
    out, ix = {}, None
    for c in csv.reader(io.StringIO(txt)):
        if ix is None:
            if "Rain_mm_Tot" in c:
                ix = c.index("Rain_mm_Tot")
            continue
        if c and re.match(r"\d{4}-\d\d-\d\d", c[0]) and len(c) > ix and numero(c[ix]) is not None:
            out[(date.fromisoformat(c[0][:10]) - timedelta(days=1)).isoformat()] = numero(c[ix])
    if not out:
        raise ValueError("el archivo no trae lluvia (puede ser una página de verificación)")
    return out


def leer_tabla_inia(txt):
    t = html.unescape(re.sub(r"<[^>]+>", " ", txt))
    out = {d: numero(v) for d, v in re.findall(r"(\d{4}-\d\d-\d\d)\s+(\d+(?:[.,]\d+)?)(?!\S)", t)}
    out = {d: v for d, v in out.items() if v is not None}
    if not out:
        raise ValueError("la consulta no devolvió la tabla (puede ser una página de verificación)")
    return out


# ---------- satélite ----------
CAPA = ("https://gibs.earthdata.nasa.gov/wms/epsg4326/best/wms.cgi?SERVICE=WMS&REQUEST=GetMap&VERSION=1.1.1"
        "&LAYERS=IMERG_Precipitation_Rate_30min&STYLES=&SRS=EPSG:4326&BBOX=-55.7,-34.7,-53.3,-32.3"
        "&WIDTH=24&HEIGHT=24&FORMAT=image/png&TRANSPARENT=true&TIME=")


def leer_escala(xml):
    esc = {}
    for m in re.findall(r"<ColorMapEntry\b[^>]*>", xml):
        c, v = re.search(r'\brgb="([^"]+)"', m), re.search(r'\bvalue="([^"]+)"', m)
        if not c or not v or 'transparent="true"' in m:
            continue
        n = [float(x) for x in re.findall(r"[\d.]+", v.group(1))]
        if n:
            esc[tuple(int(x) for x in c.group(1).split(","))] = sum(n[:2]) / len(n[:2])
    if len(esc) < 50:
        raise ValueError("no se pudo leer la escala de colores")
    return esc


def dia_satelite(d, esc):
    from PIL import Image
    ini = datetime(d.year, d.month, d.day, 3, tzinfo=timezone.utc)

    def cuadro(k):
        for _ in range(2):
            try:
                b = bajar(CAPA + (ini + timedelta(minutes=30 * k)).strftime("%Y-%m-%dT%H:%M:%SZ"), 30)
                return list(Image.open(io.BytesIO(b)).convert("RGBA").getdata())
            except Exception:
                continue
        return None

    with ThreadPoolExecutor(6) as ex:
        ims = list(ex.map(cuadro, range(48)))
    if sum(i is None for i in ims) > 2:
        return None
    s = [0.0] * 576
    for im in ims:
        for i, p in enumerate(im or []):
            if p[3]:
                s[i] += esc.get(p[:3], 0) / 2
    return [round(s[j * 24 + i] * 10) for j in range(23, -1, -1) for i in range(24)]  # sur a norte, décimas de mm


# ---------- programa ----------
def abrir(n, vacio):
    try:
        with open(os.path.join(RAIZ, n), encoding="utf-8") as f:
            return json.load(f)
    except FileNotFoundError:
        return vacio


def guardar(n, x):
    os.makedirs(RAIZ, exist_ok=True)
    tmp = os.path.join(RAIZ, n + ".tmp")
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(x, f, ensure_ascii=False, separators=(",", ":"), sort_keys=True)
    os.replace(tmp, os.path.join(RAIZ, n))


def main():
    ahora = datetime.now(UY)
    base = abrir("estaciones.json", {"estaciones": {}, "estado": {}})
    est, estado = base["estaciones"], base["estado"]

    def anotar(fuente, fn):
        try:
            fn()
            estado[fuente] = {"ok": True, "fecha": ahora.isoformat(timespec="minutes")}
        except Exception as e:
            previo = estado.get(fuente, {})
            estado[fuente] = {"ok": False, "fecha": previo.get("fecha") if previo.get("ok") else previo.get("ultima"), "error": f"{type(e).__name__}: {e}"[:200]}
            estado[fuente]["ultima"] = estado[fuente].pop("fecha")
        print(fuente, estado[fuente])

    def sumar(nombre, r):
        est.setdefault(nombre, {}).update(r)

    def inumet():
        datos, pp = leer_inumet(json.loads(bajar(URL_INUMET)))
        if not any(datos.values()):
            raise ValueError("el archivo no trae lluvia de las estaciones elegidas")
        for n, r in datos.items():
            sumar(n, r)
        for d, v in pp.items():
            est.setdefault(PP, {}).setdefault(d, v)

    def laguna():
        previo = est.get(PL, {})
        desde = "1971-01-01" if len(previo) < 5000 else (ahora.date() - timedelta(days=60)).isoformat()
        sumar(PL, leer_tabla_inia(bajar(URL_PL % (desde, ahora.date().isoformat()), 180).decode("utf-8", "replace")))

    anotar("INUMET", inumet)
    anotar(PP, lambda: sumar(PP, leer_toa5(bajar(URL_PP).decode("utf-8", "replace"))))
    anotar(PL, laguna)

    sat = abrir("satelite.json", {})

    def satelite():
        esc = leer_escala(bajar("https://gibs.earthdata.nasa.gov/colormaps/v1.0/GPM_Precipitation_Rate.xml").decode())
        fin = ahora.date() - timedelta(days=1 if ahora.hour >= 9 else 2)
        falta = [d for d in (fin - timedelta(days=n) for n in range(30)) if d.isoformat() not in sat]
        mal = 0
        for d in falta:
            v = dia_satelite(d, esc)
            if v is None:
                mal += 1
            else:
                sat[d.isoformat()] = v
        if falta and mal == len(falta):
            raise ValueError("NASA no entregó días completos")

    anotar("Satélite", satelite)
    guardar("satelite.json", {k: sat[k] for k in sorted(sat)[-60:]})
    base["actualizado"] = ahora.isoformat(timespec="minutes")
    guardar("estaciones.json", base)
    if not any(e["ok"] for e in estado.values()):
        sys.exit("Ninguna fuente respondió")


if __name__ == "__main__":
    main()
