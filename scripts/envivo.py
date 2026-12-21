"""Transmisión en vivo, sola: cada 5 minutos mira si el canal de YouTube de la Carpa está transmitiendo.

- Escribe envivo.json, que es lo que lee la app para prender o apagar el cartel rojo de EN VIVO.
- La primera vez que ve una transmisión nueva, manda un aviso push a todos los celulares, cada uno en el idioma
  de su app (topics todos_es, todos_en y todos_de), con el link de la transmisión.

Gratis: la lista de videos sale del feed público del canal y el estado de cada uno de la API de YouTube
(2 unidades por vuelta, unas 600 por día; Google da 10.000 gratis por día).

Secretos del repositorio (Settings > Secrets and variables > Actions):
  YT_API_KEY                 clave de la API de YouTube Data v3 (Google Cloud, gratis).
  FIREBASE_SERVICE_ACCOUNT   todo el .json de la cuenta de servicio de Firebase (para los avisos).
Sin YT_API_KEY no hace nada. Sin FIREBASE_SERVICE_ACCOUNT prende el cartel pero no manda avisos.
Nunca se escribe ninguna clave en los logs."""
import base64
import datetime as dt
import json
import os
import re
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.parse
import urllib.request

CANAL = 'UCX-Mo-2GjNhr1QBFimSlykw'
ARCHIVO = 'envivo.json'
CLAVE = os.environ.get('YT_API_KEY', '').strip()
CUENTA = os.environ.get('FIREBASE_SERVICE_ACCOUNT', '').strip()
SUPABASE = 'https://iqmfcreqirwhlxgldvig.supabase.co'
# Los textos del aviso, iguales a los de la app, el panel y la función enviar-aviso.
TEXTOS = {
    'todos_es': ('🔴 Estamos en vivo', 'La Carpa del Encuentro está transmitiendo en vivo. Toca para verla.'),
    'todos_en': ("🔴 We're live", 'Carpa del Encuentro is streaming live. Tap to watch.'),
    'todos_de': ('🔴 Wir sind live', 'Carpa del Encuentro überträgt gerade live. Tippe zum Ansehen.'),
}
# Una transmisión que empezó hace más de esto ya no se avisa (por ejemplo, si GitHub estuvo frenado mucho rato).
AVISAR_HASTA = dt.timedelta(hours=2)


def ahora():
    return dt.datetime.now(dt.timezone.utc).replace(microsecond=0)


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
    """Los ids de los últimos videos del canal (el feed público incluye las transmisiones)."""
    xml = pedir(f'https://www.youtube.com/feeds/videos.xml?channel_id={CANAL}').decode('utf-8', 'replace')
    return re.findall(r'<yt:videoId>([\w-]{11})</yt:videoId>', xml)[:15]


def en_vivo(ids):
    """El video que está transmitiendo ahora (id, título, cuándo empezó), o None."""
    if not ids:
        return None
    q = urllib.parse.urlencode({'part': 'snippet,liveStreamingDetails', 'id': ','.join(ids), 'key': CLAVE,
                                'fields': 'items(id,snippet(title,liveBroadcastContent),liveStreamingDetails(actualStartTime,actualEndTime))'})
    j = json.loads(pedir('https://www.googleapis.com/youtube/v3/videos?' + q))
    for v in j.get('items', []):
        d = v.get('liveStreamingDetails') or {}
        if v.get('snippet', {}).get('liveBroadcastContent') == 'live' and d.get('actualStartTime') and not d.get('actualEndTime'):
            return v['id'], v['snippet'].get('title', ''), d['actualStartTime']
    return None


def b64(b):
    return base64.urlsafe_b64encode(b).rstrip(b'=').decode()


def acceso_firebase(cuenta):
    """Token de Google para mandar avisos (firmado con openssl, que viene en GitHub Actions)."""
    t = int(time.time())
    cabeza = b64(json.dumps({'alg': 'RS256', 'typ': 'JWT'}).encode())
    cuerpo = b64(json.dumps({'iss': cuenta['client_email'], 'scope': 'https://www.googleapis.com/auth/firebase.messaging',
                             'aud': 'https://oauth2.googleapis.com/token', 'iat': t, 'exp': t + 3600}).encode())
    with tempfile.NamedTemporaryFile('w', suffix='.pem', delete=False) as f:
        f.write(cuenta['private_key'])
        pem = f.name
    try:
        firma = subprocess.run(['openssl', 'dgst', '-sha256', '-sign', pem], input=f'{cabeza}.{cuerpo}'.encode(),
                               capture_output=True, check=True).stdout
    finally:
        os.remove(pem)
    jwt = f'{cabeza}.{cuerpo}.{b64(firma)}'
    r = pedir('https://oauth2.googleapis.com/token', urllib.parse.urlencode(
        {'grant_type': 'urn:ietf:params:oauth:grant-type:jwt-bearer', 'assertion': jwt}).encode(),
        {'Content-Type': 'application/x-www-form-urlencoded'})
    return json.loads(r)['access_token']


def avisar(link):
    """El push a todos, cada uno en su idioma. Devuelve los topics a los que salió."""
    if not CUENTA:
        print('Sin FIREBASE_SERVICE_ACCOUNT: el cartel se prende, pero no se manda aviso.')
        return []
    cuenta = json.loads(CUENTA)
    acceso = acceso_firebase(cuenta)
    azar = os.urandom(6).hex()
    data = {'accion': 'link', 'link': link, 'id': f'{int(time.time() * 1000):x}-{azar}'}
    salieron = []
    for topic, (titulo, texto) in TEXTOS.items():
        msg = {'message': {'topic': topic, 'notification': {'title': titulo, 'body': texto}, 'data': data,
                           'android': {'priority': 'high', 'notification': {'channel_id': 'avisos'}},
                           'apns': {'payload': {'aps': {'sound': 'default'}}}}}
        try:
            pedir(f'https://fcm.googleapis.com/v1/projects/{cuenta["project_id"]}/messages:send', json.dumps(msg).encode(),
                  {'Authorization': 'Bearer ' + acceso, 'Content-Type': 'application/json'})
            salieron.append(topic)
        except Exception as e:  # noqa: BLE001 — un idioma que falla no frena los otros
            print(f'No salió el aviso a {topic}: {type(e).__name__} {getattr(e, "code", "")}')
    return salieron


def link_del_panel():
    """El link que puso a mano el administrador (si ya avisó él, no se avisa de nuevo)."""
    try:
        clave = re.search(r'sb_publishable_[\w-]+', open('admin/index.html', encoding='utf-8').read())
        if not clave:
            return ''
        r = pedir(f'{SUPABASE}/rest/v1/contenido?select=json&id=eq.1', headers={'apikey': clave.group(0)})
        return str(((json.loads(r) or [{}])[0].get('json') or {}).get('config', {}).get('envivo_url', ''))
    except Exception:  # noqa: BLE001
        return ''


def main():
    if not CLAVE:
        print('Falta el secreto YT_API_KEY: no se revisa la transmisión.')
        return
    antes = {}
    if os.path.exists(ARCHIVO):
        antes = json.load(open(ARCHIVO, encoding='utf-8'))
    vivo = en_vivo(ultimos_videos())
    if not vivo:
        if antes.get('en_vivo'):
            nuevo = {**antes, 'en_vivo': False, 'link': '', 'revisado': ahora().isoformat()}
            json.dump(nuevo, open(ARCHIVO, 'w', encoding='utf-8'), ensure_ascii=False, indent=1)
            print('Terminó la transmisión.')
        else:
            print('No hay transmisión.')
        return
    video, titulo, desde = vivo
    link = f'https://www.youtube.com/watch?v={video}'
    nuevo = {'en_vivo': True, 'link': link, 'video': video, 'titulo': titulo, 'desde': desde,
             'revisado': ahora().isoformat(), 'avisado': antes.get('avisado', '')}
    empezo = dt.datetime.fromisoformat(desde.replace('Z', '+00:00'))
    if antes.get('avisado') != video:
        if video in link_del_panel():
            print('El administrador ya puso esta transmisión y avisó desde la app o el panel.')
        elif ahora() - empezo > AVISAR_HASTA:
            print('La transmisión empezó hace mucho: no se avisa.')
        else:
            salieron = avisar(link)
            print('Aviso enviado a: ' + (', '.join(salieron) or 'ninguno'))
            if not salieron and CUENTA:
                # No salió a nadie: se reintenta en la próxima vuelta.
                nuevo['avisado'] = antes.get('avisado', '')
                json.dump(nuevo, open(ARCHIVO, 'w', encoding='utf-8'), ensure_ascii=False, indent=1)
                return
        nuevo['avisado'] = video
    json.dump(nuevo, open(ARCHIVO, 'w', encoding='utf-8'), ensure_ascii=False, indent=1)
    print(f'En vivo: {titulo}')


if __name__ == '__main__':
    try:
        main()
    except Exception as e:  # noqa: BLE001
        sys.exit(f'Falló la revisión: {type(e).__name__}: {e}'[:400])
