"""Transmisión en vivo, sola: cada 5 minutos mira si el canal de YouTube de la Carpa está transmitiendo.

- Escribe envivo.json, que es lo que lee la app para prender o apagar el cartel rojo de EN VIVO. El link es siempre
  https://www.youtube.com/watch?v=<id del video>.
- La primera vez que ve una transmisión nueva, le pide a la función aviso-envivo de Supabase que avise a todos los
  celulares, cada uno en el idioma de su app. La función no necesita ninguna clave de aquí: comprueba sola con
  YouTube que el video es del canal y está en vivo, y no avisa dos veces la misma transmisión. Si no contesta bien
  (por ejemplo, porque todavía no está publicada), queda anotado en el log y se prueba de nuevo en la próxima vuelta.

Gratis: la lista de videos sale del feed público del canal y el estado de cada uno de la API de YouTube
(2 o 3 unidades por vuelta, menos de 900 por día; Google da 10.000 gratis por día).

Único secreto del repositorio (Settings > Secrets and variables > Actions):
  YT_API_KEY   clave de la API de YouTube Data v3 (Google Cloud, gratis). Sin ella no hace nada.
El repositorio es público: no le cargues ningún otro secreto (los avisos los manda Supabase con los suyos).
Nunca se escribe ninguna clave en los logs, que también son públicos.

.github/workflows/envivo.yml comprueba la huella sha256 de este archivo antes de correrlo. Si lo cambias, pon la
huella nueva en ese workflow; si no, la acción se frena."""
import datetime as dt
import json
import os
import re
import sys
import time
import urllib.error
import urllib.parse
import urllib.request

CANAL = 'UCX-Mo-2GjNhr1QBFimSlykw'
ARCHIVO = 'envivo.json'
CLAVE = os.environ.get('YT_API_KEY', '').strip()
SUPABASE = 'https://iqmfcreqirwhlxgldvig.supabase.co'
# La función que manda el aviso de EN VIVO a todos. Se llama sin clave.
AVISO = SUPABASE + '/functions/v1/aviso-envivo'
ESPERA_AVISO = 45  # segundos
# El id de un video de YouTube: 11 letras, números, - o _.
ID = r'[A-Za-z0-9_-]{11}'
# Los campos de envivo.json: cualquier otra cosa que aparezca en el archivo se descarta.
CAMPOS = ('en_vivo', 'link', 'video', 'titulo', 'desde', 'revisado', 'avisado')
# Una transmisión que empezó hace más de esto ya no se avisa (por ejemplo, si GitHub estuvo frenado mucho rato).
AVISAR_HASTA = dt.timedelta(hours=2)
MESES = ['enero', 'febrero', 'marzo', 'abril', 'mayo', 'junio', 'julio', 'agosto', 'septiembre', 'octubre',
         'noviembre', 'diciembre']


def ahora():
    return dt.datetime.now(dt.timezone.utc).replace(microsecond=0)


def para_log(x, largo=200):
    """Un texto para el log (que es público): en una sola línea y corto."""
    return ''.join(c for c in str(x) if c.isprintable())[:largo]


def pedir(url, datos=None, headers=None, metodo=None):
    req = urllib.request.Request(url, data=datos, headers=headers or {}, method=metodo)
    for intento in range(3):
        try:
            with urllib.request.urlopen(req, timeout=30) as r:
                return r.read()
        except urllib.error.HTTPError as e:
            if e.code < 500:
                raise
        except (urllib.error.URLError, TimeoutError):
            pass
        time.sleep(4 * (intento + 1))
    raise RuntimeError('sin respuesta de ' + urllib.parse.urlsplit(url).netloc)


def ultimos_videos():
    """Los ids de los últimos videos del canal (incluye las transmisiones): del feed público o, si no contesta, de la
    API (el feed falla a cada rato)."""
    try:
        xml = pedir(f'https://www.youtube.com/feeds/videos.xml?channel_id={CANAL}').decode('utf-8', 'replace')
        ids = re.findall(f'<yt:videoId>({ID})</yt:videoId>', xml)[:15]
        if ids:
            return ids
    except (RuntimeError, urllib.error.HTTPError):
        pass
    print('El feed del canal no contestó: se usa la API.')
    q = urllib.parse.urlencode({'part': 'contentDetails', 'playlistId': 'UU' + CANAL[2:], 'maxResults': 15, 'key': CLAVE,
                                'fields': 'items(contentDetails(videoId))'})
    j = json.loads(pedir('https://www.googleapis.com/youtube/v3/playlistItems?' + q))
    ids = [str((x.get('contentDetails') or {}).get('videoId', '')) for x in j.get('items', [])]
    return [x for x in ids if re.fullmatch(ID, x)]


def en_vivo(ids):
    """El video que está transmitiendo ahora (id, título, cuándo empezó), o None."""
    if not ids:
        return None
    q = urllib.parse.urlencode({'part': 'snippet,liveStreamingDetails', 'id': ','.join(ids), 'key': CLAVE,
                                'fields': 'items(id,snippet(title,liveBroadcastContent),liveStreamingDetails(actualStartTime,actualEndTime))'})
    j = json.loads(pedir('https://www.googleapis.com/youtube/v3/videos?' + q))
    for v in j.get('items', []):
        d = v.get('liveStreamingDetails') or {}
        # Solo uno de los ids que se pidieron, así el link siempre es de un video de YouTube del canal.
        if (v.get('id') in ids and v.get('snippet', {}).get('liveBroadcastContent') == 'live'
                and d.get('actualStartTime') and not d.get('actualEndTime')):
            return v['id'], str(v['snippet'].get('title', '')), str(d['actualStartTime'])
    return None


def empezo(desde):
    """Cuándo empezó la transmisión (si YouTube manda una fecha rara, se toma como recién empezada)."""
    try:
        t = dt.datetime.fromisoformat(desde.replace('Z', '+00:00'))
    except ValueError:
        return ahora()
    return t if t.tzinfo else t.replace(tzinfo=dt.timezone.utc)


def avisar(video):
    """Le pide a aviso-envivo que avise a todos. True si la transmisión quedó avisada (ahora o antes)."""
    pedido = urllib.request.Request(AVISO, data=json.dumps({'video': video}).encode(),
                                    headers={'Content-Type': 'application/json'}, method='POST')
    # Un solo intento por vuelta: si no contesta bien, se prueba en la próxima (la función no avisa dos veces).
    try:
        try:
            with urllib.request.urlopen(pedido, timeout=ESPERA_AVISO) as r:
                codigo, cuerpo = r.status, r.read(20000)
        except urllib.error.HTTPError as e:
            codigo, cuerpo = e.code, e.read(20000)
    except Exception as e:  # noqa: BLE001 — sin red o sin respuesta a tiempo
        print(f'No se pudo llamar a aviso-envivo ({type(e).__name__}): se prueba de nuevo en la próxima vuelta.')
        return False
    try:
        j = json.loads(cuerpo)
    except ValueError:
        j = None
    j = j if isinstance(j, dict) else {}
    if 200 <= codigo < 300 and j.get('ok') is True and (j.get('enviado') is True or j.get('ya') is True):
        print('Aviso de EN VIVO enviado a todos.' if j.get('enviado') is True else 'Esta transmisión ya estaba avisada.')
        return True
    porque = para_log(j.get('error') or j.get('message') or '')
    print(f'aviso-envivo no avisó (respondió {codigo}{": " + porque if porque else ""}): '
          'se prueba de nuevo en la próxima vuelta.')
    if codigo == 404:
        print('Si todavía no se publicó la función aviso-envivo en Supabase, es normal: el cartel se prende igual.')
    return False


def contenido():
    """Lo que hay publicado en la app (es público). {} si no se pudo leer."""
    try:
        with open('admin/index.html', encoding='utf-8') as f:
            clave = max(re.findall(r'sb_publishable_[A-Za-z0-9_-]+', f.read()), key=len)
        r = pedir(f'{SUPABASE}/rest/v1/contenido?select=json&id=eq.1', headers={'apikey': clave})
        j = (json.loads(r) or [{}])[0].get('json')
        return j if isinstance(j, dict) else {}
    except Exception:  # noqa: BLE001
        return {}


def link_del_panel():
    """El link que puso a mano el administrador (si ya avisó él, no se avisa de nuevo)."""
    c = contenido().get('config')
    return str(c.get('envivo_url', '')) if isinstance(c, dict) else ''


def dia_de_carpa(eventos, hoy):
    """True si hoy cae en las fechas de algún encuentro («1 al 28 de febrero», «28 de enero al 3 de febrero»)."""
    for e in eventos if isinstance(eventos, list) else []:
        if not isinstance(e, dict):
            continue
        texto = f"{e.get('fechas', '')}".lower()
        for d1, m1, d2, m2 in re.findall(r'(\d{1,2})(?: de ([a-z]+))? al? (\d{1,2}) de ([a-z]+)', texto):
            if m2 not in MESES or (m1 and m1 not in MESES):
                continue
            a = (MESES.index(m1 or m2), int(d1))
            b = (MESES.index(m2), int(d2))
            x = (hoy.month - 1, hoy.day)
            if (a <= x <= b) if a <= b else (x >= a or x <= b):
                return True
    return False


def seguir():
    """¿Hay que seguir mirando? Sí si hay una transmisión, o si es un día de Carpa entre las 12 y las 24 de Uruguay.
    GitHub atrasa horas las acciones programadas: por eso, esos días, la que arranca se queda mirando."""
    j = leer()
    if j and j.get('en_vivo') is True:
        return True
    uy = ahora() - dt.timedelta(hours=3)
    return uy.hour >= 12 and dia_de_carpa(contenido().get('eventos_extra'), uy.date())


def leer():
    """Lo que dejó la vuelta anterior. None si envivo.json no es el archivo de siempre (entonces se reescribe)."""
    if not os.path.lexists(ARCHIVO):
        return {}
    if os.path.islink(ARCHIVO):
        return None
    try:
        with open(ARCHIVO, encoding='utf-8') as f:
            j = json.load(f)
    except (OSError, ValueError):
        return None
    return j if isinstance(j, dict) else None


def guardar(datos):
    # Si en lugar del archivo hay un enlace (symlink), se reemplaza por un archivo común.
    if os.path.islink(ARCHIVO):
        os.remove(ARCHIVO)
    with open(ARCHIVO, 'w', encoding='utf-8', newline='\n') as f:
        json.dump(datos, f, ensure_ascii=False, indent=1)
        f.write('\n')


def main():
    if not CLAVE:
        print('Falta el secreto YT_API_KEY: no se revisa la transmisión.')
        return
    j = leer()
    antes = {k: j[k] for k in CAMPOS if isinstance(j.get(k), (str, bool))} if j is not None else {}
    avisado = antes.get('avisado', '')
    if not (isinstance(avisado, str) and re.fullmatch(ID, avisado)):
        avisado = ''
    vivo = en_vivo(ultimos_videos())
    if not vivo:
        if j is not None and j.get('en_vivo') in (None, False) and not j.get('link'):
            print('No hay transmisión.')
        else:
            guardar({**antes, 'en_vivo': False, 'link': '', 'revisado': ahora().isoformat(), 'avisado': avisado})
            print('Terminó la transmisión.' if j and j.get('en_vivo') is True
                  else 'envivo.json no estaba bien: quedó sin transmisión.')
        return
    video, titulo, desde = vivo
    nuevo = {'en_vivo': True, 'link': f'https://www.youtube.com/watch?v={video}', 'video': video, 'titulo': titulo,
             'desde': desde, 'revisado': ahora().isoformat(), 'avisado': avisado}
    if avisado != video:
        if video in link_del_panel():
            print('El administrador ya puso esta transmisión y avisó desde la app o el panel.')
            nuevo['avisado'] = video
        elif ahora() - empezo(desde) > AVISAR_HASTA:
            print('La transmisión empezó hace mucho: no se avisa.')
            nuevo['avisado'] = video
        elif avisar(video):
            nuevo['avisado'] = video
        # Si no quedó avisada, «avisado» queda como estaba y se prueba de nuevo en la próxima vuelta.
    guardar(nuevo)
    print(f'En vivo: {para_log(titulo)}')


if __name__ == '__main__':
    if sys.argv[1:] == ['--seguir']:
        sys.exit(0 if seguir() else 1)
    try:
        main()
    except Exception as e:  # noqa: BLE001
        sys.exit(para_log(f'Falló la revisión: {type(e).__name__}: {e}', 400))
