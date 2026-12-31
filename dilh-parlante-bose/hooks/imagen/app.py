#!/usr/bin/env python3
"""Pantalla y servicio para conectar parlantes Bluetooth y conservar sus emparejamientos."""
import json, math, os, re, shutil, signal, struct, subprocess, sys, threading, time, wave
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import gi
gi.require_version("Gio", "2.0")
from gi.repository import Gio, GLib

DATOS = Path(os.environ.get("DATOS", "/data"))
HOST = Path(os.environ.get("HOST_BT", "/host-bluetooth"))
CONF = Path(os.environ.get("CONF", "/etc/parlante"))
RUN = Path(os.environ.get("XDG_RUNTIME_DIR", "/run/parlante"))
PUERTO = int(os.environ.get("PUERTO", "8080"))
PULSE = f"unix:{RUN}/pulse.sock"
COPIA, AJUSTES = DATOS / "bluetooth", DATOS / "ajustes.json"
MAC = re.compile(r"([0-9A-F]{2}:){5}[0-9A-F]{2}")
A2DP = "0000110b-0000-1000-8000-00805f9b34fb"
AGENTE = "/parlante/agente"
DEV, ADP = "org.bluez.Device1", "org.bluez.Adapter1"
AGENTE_XML = """<node><interface name="org.bluez.Agent1">
<method name="Release"/><method name="Cancel"/>
<method name="RequestPinCode"><arg type="o" direction="in"/><arg type="s" direction="out"/></method>
<method name="RequestPasskey"><arg type="o" direction="in"/><arg type="u" direction="out"/></method>
<method name="DisplayPinCode"><arg type="o" direction="in"/><arg type="s" direction="in"/></method>
<method name="DisplayPasskey"><arg type="o" direction="in"/><arg type="u" direction="in"/><arg type="q" direction="in"/></method>
<method name="RequestConfirmation"><arg type="o" direction="in"/><arg type="u" direction="in"/></method>
<method name="RequestAuthorization"><arg type="o" direction="in"/></method>
<method name="AuthorizeService"><arg type="o" direction="in"/><arg type="s" direction="in"/></method>
</interface></node>"""


def log(*a):
    print("[parlante]", *a, flush=True)


class Fallo(Exception):
    """Error que se muestra tal cual en la pantalla."""


def explicar(e):
    t = str(e)
    for clave, texto in (
        ("page-timeout", "El parlante no respondió. Enciéndelo, acércalo y ponlo en modo emparejamiento."),
        ("ConnectionAttemptFailed", "El parlante no respondió. Enciéndelo, acércalo y ponlo en modo emparejamiento."),
        ("AuthenticationTimeout", "El parlante tardó demasiado en aceptar. Ponlo en modo emparejamiento e intenta de nuevo."),
        ("AuthenticationCanceled", "El parlante canceló el emparejamiento. Ponlo en modo emparejamiento e intenta de nuevo."),
        ("AuthenticationRejected", "El parlante rechazó la conexión. Ponlo en modo emparejamiento e intenta de nuevo."),
        ("AuthenticationFailed", "El parlante no aceptó el emparejamiento. Ponlo en modo emparejamiento e intenta de nuevo."),
        ("key-missing", "El parlante ya no recuerda este servidor. Pulsa Olvidar y vuelve a emparejarlo."),
        ("profile-unavailable", "El parlante no ofrece audio en este momento. Apágalo, enciéndelo e intenta de nuevo."),
        ("InProgress", "El Bluetooth está ocupado. Espera unos segundos e intenta de nuevo."),
        ("UnknownObject", "El parlante ya no está a la vista. Vuelve a buscarlo."),
        ("Timeout", "El parlante tardó demasiado en responder. Intenta de nuevo."),
        ("NotReady", "El Bluetooth del servidor está apagado."),
    ):
        if clave.lower() in t.lower():
            return texto
    return "No se pudo completar: " + t.rsplit(":", 1)[-1].strip()[:140]


class Bluez:
    def __init__(self):
        self.bus = Gio.bus_get_sync(Gio.BusType.SYSTEM)
        nodo = Gio.DBusNodeInfo.new_for_xml(AGENTE_XML)
        self.permitido = None
        self.bus.register_object(AGENTE, nodo.interfaces[0], self._agente, None, None)

    def _agente(self, con, emisor, ruta, interfaz, metodo, args, inv):
        # Solo se acepta el parlante que se está emparejando desde la pantalla.
        disp = args.unpack()[0] if args.n_children() else None
        if metodo in ("Release", "Cancel"):
            return inv.return_value(None)
        if metodo != "AuthorizeService" and disp != self.permitido:
            return inv.return_dbus_error("org.bluez.Error.Rejected", "no solicitado")
        if metodo == "RequestPinCode":
            return inv.return_value(GLib.Variant("(s)", ("0000",)))
        if metodo == "RequestPasskey":
            return inv.return_value(GLib.Variant("(u)", (0,)))
        inv.return_value(None)

    def llamar(self, ruta, interfaz, metodo, args=None, espera=10, destino="org.bluez"):
        r = self.bus.call_sync(destino, ruta, interfaz, metodo, args, None,
                               Gio.DBusCallFlags.NONE, espera * 1000, None)
        return r.unpack() if r else None

    def poner(self, ruta, interfaz, prop, valor):
        self.llamar(ruta, "org.freedesktop.DBus.Properties", "Set",
                    GLib.Variant("(ssv)", (interfaz, prop, valor)))

    def objetos(self):
        return self.llamar("/", "org.freedesktop.DBus.ObjectManager", "GetManagedObjects")[0]

    def adaptador(self, obj=None):
        for ruta, i in sorted((obj or self.objetos()).items()):
            if ADP in i:
                return ruta, i[ADP]
        return None, None

    def registrar_agente(self):
        try:
            self.llamar("/org/bluez", "org.bluez.AgentManager1", "RegisterAgent",
                        GLib.Variant("(os)", (AGENTE, "NoInputNoOutput")))
        except GLib.Error as e:
            if "AlreadyExists" not in str(e):
                raise


class App:
    def __init__(self):
        self.bt = Bluez()
        self.candado = threading.Lock()   # una operación Bluetooth a la vez
        self.op = None                    # {"tipo","mac"} en curso
        self.error = None
        self.fin_busqueda = 0
        self.ajustes = {"preferido": None, "auto": True, "nombres": {}}
        try:
            self.ajustes.update(json.loads(AJUSTES.read_text()))
        except (OSError, ValueError):
            pass

    def guardar(self):
        tmp = AJUSTES.with_suffix(".tmp")
        tmp.write_text(json.dumps(self.ajustes, ensure_ascii=False))
        tmp.replace(AJUSTES)

    # ---- copia de los emparejamientos ----
    def respaldar(self, ad, mac):
        origen, destino = HOST / ad / mac / "info", COPIA / ad / mac / "info"
        try:
            datos = origen.read_bytes()
            if b"[LinkKey]" not in datos or (destino.exists() and destino.read_bytes() == datos):
                return
            destino.parent.mkdir(parents=True, exist_ok=True)
            tmp = destino.with_suffix(".tmp")
            tmp.touch(mode=0o600)
            tmp.write_bytes(datos)
            tmp.replace(destino)
            log("Emparejamiento respaldado:", mac)
        except OSError as e:
            log("No se pudo respaldar:", e)

    def restaurar(self):
        ad = self.bt.adaptador()[1]["Address"]
        faltan = []
        for info in (COPIA / ad).glob("*/info"):
            mac = info.parent.name
            destino = HOST / ad / mac / "info"
            if MAC.fullmatch(mac) and not (destino.exists() and b"[LinkKey]" in destino.read_bytes()):
                destino.parent.mkdir(parents=True, exist_ok=True)
                shutil.copyfile(info, destino)
                destino.chmod(0o600)
                faltan.append(mac)
        if faltan:
            log("Emparejamientos restaurados:", *faltan)
            # bluetoothd solo lee las claves al arrancar
            self.bt.llamar("/org/freedesktop/systemd1", "org.freedesktop.systemd1.Manager", "RestartUnit",
                           GLib.Variant("(ss)", ("bluetooth.service", "replace")), destino="org.freedesktop.systemd1")
            time.sleep(4)
            esperar_adaptador(self.bt)

    # ---- estado ----
    def dispositivos(self, obj=None):
        obj = obj or self.bt.objetos()
        lista = {}
        for ruta, i in obj.items():
            d = i.get(DEV)
            if not d or d.get("AddressType", "public") == "random":
                continue
            icono, listo = d.get("Icon", ""), d.get("Paired", False)
            audio = A2DP in [u.lower() for u in d.get("UUIDs", [])] or icono.startswith("audio-")
            if not audio or not (listo or "Class" in d):
                continue
            mac = d["Address"]
            lista[mac] = {"mac": mac, "ruta": ruta, "nombre": d.get("Alias") or mac,
                          "emparejado": listo, "conectado": d.get("Connected", False),
                          "senal": d.get("RSSI"),
                          "preferido": mac == self.ajustes["preferido"]}
        return lista

    def estado(self):
        r = {"adaptador": False, "buscando": time.time() < self.fin_busqueda, "op": self.op,
             "error": self.error, "auto": self.ajustes["auto"], "parlantes": [], "volumen": None}
        try:
            obj = self.bt.objetos()
        except GLib.Error:
            return r
        ruta, ad = self.bt.adaptador(obj)
        r["adaptador"] = bool(ruta and ad.get("Powered"))
        r["parlantes"] = [{k: v for k, v in d.items() if k != "ruta"} for d in sorted(
            self.dispositivos(obj).values(),
            key=lambda d: (not d["conectado"], not d["emparejado"], -(d["senal"] or -200), d["nombre"]))]
        con = next((d["mac"] for d in r["parlantes"] if d["conectado"]), None)
        if con:
            r["volumen"] = self.volumen(con)
        return r

    # ---- audio ----
    def pactl(self, *a):
        return subprocess.run(["pactl", "-s", PULSE, *a], capture_output=True, text=True, timeout=8)

    def salida(self, mac):
        for l in self.pactl("list", "short", "sinks").stdout.splitlines():
            c = l.split("\t")
            if len(c) > 1 and c[1].startswith("bluez_sink." + mac.replace(":", "_")):
                return c[1]

    def volumen(self, mac):
        try:
            s = self.salida(mac)
            m = s and re.search(r"(\d+)%", self.pactl("get-sink-volume", s).stdout)
            return int(m[1]) if m else None
        except subprocess.TimeoutExpired:
            return None

    def dirigir(self, mac, espera=12):
        """Envía el audio al parlante; en audífonos fuerza el modo de música."""
        fin = time.time() + espera
        while time.time() < fin:
            s = self.salida(mac)
            if s and "a2dp" in s:
                self.pactl("set-default-sink", s)
                for l in self.pactl("list", "short", "sink-inputs").stdout.splitlines():
                    self.pactl("move-sink-input", l.split("\t")[0], s)
                return s
            self.pactl("set-card-profile", "bluez_card." + mac.replace(":", "_"), "a2dp_sink")
            time.sleep(1)
        return None

    # ---- operaciones ----
    def lanzar(self, tipo, mac, fn):
        if not self.candado.acquire(blocking=False):
            raise Fallo("Hay otra operación en curso. Espera a que termine.")
        self.op, self.error = {"tipo": tipo, "mac": mac}, None

        def correr():
            try:
                fn()
            except Fallo as e:
                self.error = str(e)
            except Exception as e:
                log(f"{tipo} {mac}:", e)
                self.error = explicar(e)
            finally:
                self.op = None
                self.candado.release()
        threading.Thread(target=correr, daemon=True).start()

    def ubicar(self, mac):
        d = self.dispositivos().get(mac)
        if not d:
            raise Fallo("El parlante ya no está a la vista. Vuelve a buscarlo.")
        return d

    def buscar(self, segundos=30):
        ruta, ad = self.bt.adaptador()
        if not ruta:
            raise Fallo("El servidor no tiene un adaptador Bluetooth disponible.")
        if not ad.get("Powered"):
            self.bt.poner(ruta, ADP, "Powered", GLib.Variant("b", True))
        self.error = None
        try:
            self.bt.llamar(ruta, ADP, "SetDiscoveryFilter", GLib.Variant("(a{sv})", ({"Transport": GLib.Variant("s", "bredr")},)))
            self.bt.llamar(ruta, ADP, "StartDiscovery")
        except GLib.Error as e:
            if "InProgress" not in str(e):
                raise
        self.fin_busqueda = time.time() + segundos

    def parar_busqueda(self):
        self.fin_busqueda = 0
        try:
            self.bt.llamar(self.bt.adaptador()[0], ADP, "StopDiscovery")
        except (GLib.Error, TypeError):
            pass

    def conectar(self, mac):
        d = self.ubicar(mac)
        self.parar_busqueda()
        if not d["emparejado"]:
            self.bt.permitido = d["ruta"]
            try:
                self.bt.registrar_agente()
                for intento in (1, 2):
                    try:
                        self.bt.llamar(d["ruta"], DEV, "Pair", espera=45)
                        break
                    except GLib.Error as e:
                        log(f"Emparejar {mac}, intento {intento}:", e)
                        if "AlreadyExists" in str(e):
                            break
                        if intento == 2 or not re.search("Failed|InProgress", str(e)):
                            raise
                        time.sleep(3)
            finally:
                self.bt.permitido = None
            log("Emparejado:", mac)
        self.bt.poner(d["ruta"], DEV, "Trusted", GLib.Variant("b", True))
        # Queda como preferido aunque la conexión tarde: el vigilante seguirá intentando.
        self.ajustes.update(preferido=mac, auto=True)
        self.ajustes["nombres"][mac] = d["nombre"]
        self.guardar()
        self.respaldar(self.bt.adaptador()[1]["Address"], mac)
        for otro in self.dispositivos().values():
            if otro["conectado"] and otro["mac"] != mac and otro["mac"] in self.ajustes["nombres"]:
                self.bt.llamar(otro["ruta"], DEV, "Disconnect")
        self.enlazar(mac)

    def enlazar(self, mac):
        d = self.ubicar(mac)
        for intento in (1, 2):
            try:
                self.bt.llamar(d["ruta"], DEV, "Connect", espera=30)
                break
            except GLib.Error as e:
                if "AlreadyConnected" in str(e):
                    break
                if intento == 2:
                    raise
                time.sleep(2)
        if not self.dirigir(mac):
            raise Fallo("El parlante se conectó, pero no abrió el canal de música. Apágalo, enciéndelo e intenta de nuevo.")
        log("Conectado:", mac)

    def desconectar(self, mac):
        d = self.ubicar(mac)
        self.ajustes["auto"] = False
        self.guardar()
        if d["conectado"]:
            self.bt.llamar(d["ruta"], DEV, "Disconnect")

    def olvidar(self, mac):
        d = self.ubicar(mac)
        if self.ajustes["preferido"] == mac:
            self.ajustes["preferido"] = None
        self.ajustes["nombres"].pop(mac, None)
        self.guardar()
        ruta, ad = self.bt.adaptador()
        shutil.rmtree(COPIA / ad["Address"] / mac, ignore_errors=True)
        self.bt.llamar(ruta, ADP, "RemoveDevice", GLib.Variant("(o)", (d["ruta"],)))

    def probar(self, mac):
        s = self.dirigir(mac, 6)
        if not s:
            raise Fallo("El parlante no está listo para sonar. Conéctalo primero.")
        r = subprocess.run(["paplay", "-s", PULSE, "-d", s, str(RUN / "prueba.wav")], capture_output=True, text=True, timeout=20)
        if r.returncode:
            raise Fallo("No se pudo reproducir el sonido de prueba.")

    def fijar_volumen(self, mac, v):
        s = self.salida(mac)
        if not s:
            raise Fallo("El parlante no está conectado.")
        self.pactl("set-sink-volume", s, f"{v}%")

    def vigilar(self):
        """Reconecta el parlante preferido y mantiene al día la copia."""
        avisado = False
        while True:
            time.sleep(15)
            try:
                if self.fin_busqueda and time.time() > self.fin_busqueda:
                    self.parar_busqueda()
                mac = self.ajustes["preferido"]
                if not mac or time.time() < self.fin_busqueda:
                    continue
                d = self.dispositivos().get(mac)
                if not d:
                    continue
                if d["conectado"]:
                    avisado = False
                    self.respaldar(self.bt.adaptador()[1]["Address"], mac)
                elif self.ajustes["auto"] and self.candado.acquire(blocking=False):
                    try:
                        if not avisado:
                            log("Reconectando", mac)
                            avisado = True
                        self.bt.llamar(d["ruta"], DEV, "Connect", espera=20)
                        self.dirigir(mac)
                        self.error = None
                    finally:
                        self.candado.release()
            except Exception as e:
                if not avisado:
                    log("Vigilante:", e)


def esperar_adaptador(bt):
    avisado = False
    while True:
        try:
            if bt.adaptador()[0]:
                return
        except GLib.Error:
            pass
        if not avisado:
            log("Esperando el adaptador Bluetooth")
            avisado = True
        time.sleep(3)


def crear_prueba(ruta):
    tasa, m = 44100, []
    for f in (523.25, 659.25, 783.99):
        n = int(tasa * 0.35)
        m += [int(9000 * math.sin(2 * math.pi * f * i / tasa) * min(1, i / 800) * (1 - i / n)) for i in range(n)]
    with wave.open(str(ruta), "wb") as w:
        w.setparams((1, 2, tasa, 0, "NONE", ""))
        # medio segundo de silencio: muchos parlantes recortan el inicio
        w.writeframes(b"\0\0" * (tasa // 2) + struct.pack(f"<{len(m)}h", *m) + b"\0\0" * (tasa // 4))


def manejador(app):
    pagina = Path(__file__).with_name("index.html").read_bytes()

    class H(BaseHTTPRequestHandler):
        def log_message(self, *a):
            pass

        def enviar(self, codigo, datos, tipo="application/json"):
            if tipo == "application/json":
                datos = json.dumps(datos, ensure_ascii=False).encode()
            self.send_response(codigo)
            self.send_header("Content-Type", tipo + "; charset=utf-8")
            self.send_header("Content-Length", str(len(datos)))
            self.send_header("Cache-Control", "no-store")
            self.send_header("X-Content-Type-Options", "nosniff")
            self.end_headers()
            self.wfile.write(datos)

        def do_GET(self):
            ruta = self.path.split("?")[0]
            if ruta == "/":
                self.enviar(200, pagina, "text/html")
            elif ruta == "/api/estado":
                self.enviar(200, app.estado())
            else:
                self.enviar(404, {"error": "No existe"})

        def do_POST(self):
            # La cabecera propia impide que otra página web envíe órdenes a la app.
            if self.headers.get("X-Parlante") != "1":
                return self.enviar(403, {"error": "Solicitud no permitida"})
            try:
                n = int(self.headers.get("Content-Length") or 0)
                if n > 2000:
                    raise ValueError
                d = json.loads(self.rfile.read(n) or b"{}")
                accion, mac = self.path.removeprefix("/api/"), str(d.get("mac", ""))
                if accion == "buscar":
                    app.buscar()
                elif accion == "parar":
                    app.parar_busqueda()
                elif accion not in ("conectar", "desconectar", "olvidar", "probar", "volumen"):
                    return self.enviar(404, {"error": "No existe"})
                elif not MAC.fullmatch(mac):
                    raise ValueError
                elif accion == "volumen":
                    app.fijar_volumen(mac, max(0, min(100, int(d["valor"]))))
                else:
                    app.lanzar(accion, mac, lambda: getattr(app, accion)(mac))
                self.enviar(200, {"ok": True})
            except Fallo as e:
                self.enviar(409, {"error": str(e)})
            except (ValueError, KeyError, TypeError, AttributeError):
                self.enviar(400, {"error": "Solicitud no válida"})
            except Exception as e:
                log("Error:", e)
                self.enviar(500, {"error": explicar(e)})
    return H


def main():
    for d in (COPIA, DATOS / "mpd" / "listas", RUN):
        d.mkdir(parents=True, exist_ok=True)
    COPIA.chmod(0o700)
    RUN.chmod(0o700)
    crear_prueba(RUN / "prueba.wav")
    app = App()
    threading.Thread(target=GLib.MainLoop().run, daemon=True).start()
    servidor = ThreadingHTTPServer(("0.0.0.0", PUERTO), manejador(app))
    threading.Thread(target=servidor.serve_forever, daemon=True).start()
    esperar_adaptador(app.bt)
    try:
        app.restaurar()
    except Exception as e:
        log("No se pudo restaurar el emparejamiento:", e)
    (RUN / "pulse.sock").unlink(missing_ok=True)
    procesos = [subprocess.Popen(["pulseaudio", "-n", "-F", str(CONF / "pulse.pa"), "--daemonize=no",
                                  "--exit-idle-time=-1", "--disallow-exit", "--log-target=stderr"])]
    for _ in range(40):
        if (RUN / "pulse.sock").exists():
            break
        time.sleep(0.25)
    procesos.append(subprocess.Popen(["mpd", "--no-daemon", "--stderr", str(CONF / "mpd.conf")]))

    def salir(codigo):
        for p in procesos:
            p.terminate()
        os._exit(codigo)
    for s in (signal.SIGTERM, signal.SIGINT):
        signal.signal(s, lambda *_: salir(0))
    threading.Thread(target=app.vigilar, daemon=True).start()
    log("Listo")
    while all(p.poll() is None for p in procesos):
        time.sleep(2)
    log("PulseAudio o MPD se detuvo; reiniciando")
    salir(1)


if __name__ == "__main__":
    main()
