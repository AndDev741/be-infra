"""Keeps OmniRoute on the phone and starts the server's copy when the phone is down.

  python failover.py           the loop, what the pod runs
  python failover.py status    where OmniRoute is served from right now
  python failover.py phone     move it to the phone
  python failover.py server    move it to the server

The EndpointSlice says who serves. While it exists the omniroute Service sends
traffic to the phone and the server's Deployment stays at zero. Without it the
Deployment runs and the Service finds its pod as usual.
"""
import hashlib, http.cookiejar, json, os, shutil, signal, socket, sqlite3, ssl, sys, time
import urllib.error, urllib.request

PHONE = os.environ.get("PHONE_URL", "").rstrip("/")
CHECK_EVERY = float(os.environ.get("CHECK_EVERY", "15"))
FAILURES = int(os.environ.get("FAILURES", "6"))
COPY_CHECK_EVERY = float(os.environ.get("COPY_CHECK_EVERY", "60"))
COPY_MAX_AGE = float(os.environ.get("COPY_MAX_AGE", "21600"))
DATA = os.environ.get("DATA_DIR", "/app/data")
TMP = os.environ.get("TMP_DIR", "/tmp")
KUBE = os.environ.get("KUBE_URL", "https://kubernetes.default.svc")
ACCOUNT = os.environ.get("ACCOUNT_DIR", "/var/run/secrets/kubernetes.io/serviceaccount")

LIVE = f"{DATA}/storage.sqlite"
STANDBY = f"{DATA}/standby/storage.sqlite"
PREVIOUS = f"{DATA}/standby/previous.sqlite"
ALIVE, REQUEST, RESULT = f"{TMP}/alive", f"{TMP}/request", f"{TMP}/result"

DEPLOYMENT = "/apis/apps/v1/namespaces/omniroute/deployments/omniroute"
PODS = "/api/v1/namespaces/omniroute/pods?labelSelector=app%3Domniroute"
SLICES = "/apis/discovery.k8s.io/v1/namespaces/omniroute/endpointslices"
SLICE = "omniroute-phone"

last = {}


def log(message, topic=None):
    """With a topic, says the same thing only once in a row."""
    if topic and last.get(topic) == message:
        return
    last[topic] = message
    print(message, flush=True)


def alive():
    with open(ALIVE, "w"):
        pass


def until(ready, seconds, what):
    end = time.monotonic() + seconds
    while not ready():
        if time.monotonic() > end:
            raise RuntimeError(f"{what} took more than {seconds:.0f}s")
        alive()
        time.sleep(1)


# --- the cluster

def kube(method, path, body=None, kind="application/json"):
    with open(f"{ACCOUNT}/token") as f:
        headers = {"Authorization": "Bearer " + f.read().strip(), "Content-Type": kind}
    request = urllib.request.Request(KUBE + path, method=method, headers=headers,
                                     data=None if body is None else json.dumps(body).encode())
    tls = ssl.create_default_context(cafile=f"{ACCOUNT}/ca.crt") if KUBE.startswith("https") else None
    try:
        with urllib.request.urlopen(request, timeout=10, context=tls) as answer:
            return json.load(answer)
    except urllib.error.HTTPError as error:
        if error.code == 404:
            return None
        raise RuntimeError(f"Kubernetes said {error.code} to {method} {path}: {error.read()[:300]!r}")


def on_phone():
    return kube("GET", f"{SLICES}/{SLICE}") is not None


def replicas():
    return kube("GET", DEPLOYMENT)["spec"]["replicas"]


def scale(count):
    # Flux takes back whatever a manager named kubectl* wrote, so this needs its own name.
    kube("PATCH", f"{DEPLOYMENT}/scale?fieldManager=omniroute-failover",
         {"spec": {"replicas": count}}, "application/merge-patch+json")


def start_server():
    scale(1)
    until(lambda: kube("GET", DEPLOYMENT)["status"].get("readyReplicas"), 240, "starting the server's OmniRoute")


def stop_server():
    """Returns once no pod is left, because the pod may write to its database until then."""
    scale(0)
    until(lambda: not kube("GET", PODS)["items"], 90, "stopping the server's OmniRoute")


def attach_phone():
    host, port = PHONE.removeprefix("http://").split(":")
    kube("POST", SLICES, {
        "apiVersion": "discovery.k8s.io/v1", "kind": "EndpointSlice", "addressType": "IPv4",
        "metadata": {"name": SLICE, "namespace": "omniroute", "labels": {
            "kubernetes.io/service-name": "omniroute",
            "endpointslice.kubernetes.io/managed-by": "omniroute-failover"}},
        "endpoints": [{"addresses": [host], "conditions": {"ready": True}}],
        "ports": [{"name": "http", "port": int(port), "protocol": "TCP"}]})


def online():
    """Whether this server has internet. Without it the phone looks down from here and isn't."""
    for host in os.environ.get("ONLINE_PROBES", "1.1.1.1:443 8.8.8.8:443").split():
        try:
            name, port = host.split(":")
            socket.create_connection((name, int(port)), 3).close()
            return True
        except OSError:
            pass
    return False


# --- the phone

# OmniRoute marks its session cookie Secure. The phone is plain HTTP inside the tailnet.
browser = urllib.request.build_opener(urllib.request.HTTPCookieProcessor(http.cookiejar.CookieJar(
    http.cookiejar.DefaultCookiePolicy(secure_protocols=("http", "https")))))


def phone_ok():
    try:
        with urllib.request.urlopen(f"{PHONE}/healthz", timeout=5) as answer:
            return answer.status == 200
    except (OSError, ValueError):
        return False


def login():
    body = json.dumps({"password": os.environ["INITIAL_PASSWORD"]}).encode()
    browser.open(urllib.request.Request(f"{PHONE}/api/auth/login", data=body,
                                        headers={"Content-Type": "application/json"}), timeout=30).close()


def phone(path, **options):
    """Opens a path of the phone's admin API, logging in when the session is missing or over."""
    request = urllib.request.Request(PHONE + path, **options)
    try:
        return browser.open(request, timeout=120 if options else 30)
    except urllib.error.HTTPError as error:
        if error.code != 401 or options:
            raise
    login()
    return browser.open(request, timeout=30)


def setup():
    """The phone's logins and settings, without the parts that change with every request."""
    def ask(path):
        with phone(path) as answer:
            return json.load(answer)
    logins = [{k: c.get(k) for k in ("id", "name", "isActive", "priority", "expiresAt", "tokenExpiresAt")}
              for c in ask("/api/providers")["connections"]]
    keys = [{k: v for k, v in key.items() if k != "lastUsedAt"} for key in ask("/api/keys")["keys"]]
    return {"logins": logins, "keys": keys, "combos": ask("/api/combos")["combos"], "settings": ask("/api/settings")}


def fingerprint(found):
    return hashlib.sha256(json.dumps(found, sort_keys=True).encode()).hexdigest()


# --- the database

def count(path):
    """Checks a database file and counts what makes it OmniRoute's."""
    db = sqlite3.connect(f"file:{path}?immutable=1", uri=True)
    try:
        result = db.execute("PRAGMA quick_check").fetchone()[0]
        if result != "ok":
            raise RuntimeError(f"{path} is damaged: {result}")
        found = {name: db.execute(f"SELECT count(*) FROM {table}").fetchone()[0] for name, table in
                 (("logins", "provider_connections"), ("combos", "combos"), ("keys", "api_keys"))}
    finally:
        db.close()
    if not found["logins"]:
        raise RuntimeError(f"{path} has no provider login in it")
    return found


def pull():
    """Copies the phone's database here. The old copy stays until the new one checks out."""
    new, end = STANDBY + ".new", time.monotonic() + 180
    with phone("/api/db-backups/export") as answer, open(new, "wb") as f:
        while block := answer.read(1 << 20):
            f.write(block)
            alive()
            if time.monotonic() > end:
                raise RuntimeError("copying the phone's database took more than 180s")
    count(new)
    os.replace(new, STANDBY)


def snapshot():
    """Makes the server's stopped database the standby copy, with its write-ahead log folded in."""
    new = STANDBY + ".new"
    if os.path.exists(new):
        os.remove(new)
    source, target = sqlite3.connect(LIVE), sqlite3.connect(new)
    try:
        source.backup(target)
        target.execute("PRAGMA journal_mode=DELETE")
    finally:
        source.close()
        target.close()
    found = count(new)
    os.replace(new, STANDBY)
    return found


def push(expected):
    login()
    with open(STANDBY, "rb") as f:
        phone("/api/db-backups/import?filename=storage.sqlite", data=f, headers={
            "Content-Type": "application/octet-stream", "Content-Length": str(os.path.getsize(STANDBY))}).close()
    until(phone_ok, 120, "the phone's OmniRoute coming back after the import")
    found = setup()
    got = {name: len(found[name]) for name in expected}
    if got != expected:
        raise RuntimeError(f"the phone has {got} after the import, expected {expected}")
    return found


def install_standby():
    if not os.path.exists(STANDBY):
        log("no standby copy, so the server starts with its own database")
        return
    count(STANDBY)
    shutil.copyfile(STANDBY, LIVE + ".new")
    if os.path.exists(LIVE):
        os.replace(LIVE, PREVIOUS)
    for leftover in (LIVE + "-wal", LIVE + "-shm"):
        if os.path.exists(leftover):
            os.remove(leftover)
    os.replace(LIVE + ".new", LIVE)


# --- moving

def to_server():
    began = time.monotonic()
    stop_server()
    try:
        install_standby()
    except Exception as error:
        log(f"standby copy not used: {error}")
    # From here the loop finishes the job even if this pod dies: no slice means the server runs.
    kube("DELETE", f"{SLICES}/{SLICE}")
    start_server()
    return f"OmniRoute is on the server, {time.monotonic() - began:.0f}s to move"


def to_phone():
    if not phone_ok():
        raise RuntimeError("the phone doesn't answer, OmniRoute stays on the server")
    login()
    began = time.monotonic()
    try:
        stop_server()
        found = push(snapshot())
        attach_phone()
    except Exception:
        start_server()
        raise
    return f"OmniRoute is on the phone, {time.monotonic() - began:.0f}s to move", fingerprint(found)


class Loop:
    def __init__(self):
        self.failures, self.seen, self.copied, self.looked = 0, None, 0, 0

    def copy(self):
        """Refreshes the standby copy when a login or a setting changed, or when it is old."""
        now = time.time()
        if now - self.looked < COPY_CHECK_EVERY:
            return
        self.looked = now
        try:
            seen = fingerprint(setup())
            if seen != self.seen or now - self.copied > COPY_MAX_AGE:
                pull()
                self.seen, self.copied = seen, now
                log(f"standby copy refreshed, {os.path.getsize(STANDBY) >> 20} MB")
            last.pop("copy", None)
        except Exception as error:
            log(f"standby copy not refreshed: {error}", "copy")

    def move(self, where):
        self.failures = 0
        if (where == "phone") == on_phone():
            return f"OmniRoute is already on the {where}"
        if where == "server":
            if phone_ok():
                self.looked = self.copied = 0
                self.copy()
            return to_server()
        message, self.seen = to_phone()
        self.copied = time.time()
        return message

    def watch(self):
        if not on_phone():
            if not replicas():
                log("nobody serves OmniRoute, starting the server's")
                start_server()
            return
        if replicas():
            log("the server's OmniRoute was running next to the phone's, stopping it")
            stop_server()
        if phone_ok():
            if self.failures:
                log(f"the phone answers again after {self.failures} failed checks")
            self.failures = 0
            self.copy()
        elif not online():
            log("this server has no internet, so the phone can't be judged")
            self.failures = 0
        else:
            self.failures += 1
            log(f"the phone doesn't answer ({self.failures} of {FAILURES})")
            if self.failures >= FAILURES:
                log(to_server())
                self.failures = 0

    def turn(self):
        if os.path.exists(REQUEST):
            with open(REQUEST) as f:
                where = f.read()
            os.remove(REQUEST)
            try:
                result = "ok " + self.move(where)
            except Exception as error:
                result = f"failed {error}"
            log(result)
            with open(RESULT + ".new", "w") as f:
                f.write(result)
            os.replace(RESULT + ".new", RESULT)
            return
        try:
            self.watch()
        except Exception as error:
            log(f"check failed: {error}")


def run():
    signal.signal(signal.SIGTERM, lambda *_: sys.exit(0))
    os.umask(0o077)
    os.makedirs(os.path.dirname(STANDBY), exist_ok=True)
    loop = Loop()
    log(f"watching {PHONE}, OmniRoute is on the {'phone' if on_phone() else 'server'}")
    while True:
        began = time.monotonic()
        alive()
        loop.turn()
        while time.monotonic() - began < CHECK_EVERY and not os.path.exists(REQUEST):
            time.sleep(0.5)


def ask(where):
    if os.path.exists(RESULT):
        os.remove(RESULT)
    with open(REQUEST + ".new", "w") as f:
        f.write(where)
    os.replace(REQUEST + ".new", REQUEST)
    print(f"moving OmniRoute to the {where}...", flush=True)
    end = time.monotonic() + 600
    while not os.path.exists(RESULT):
        if time.monotonic() > end:
            sys.exit("no answer after 10 minutes, look at this pod's log")
        time.sleep(0.5)
    with open(RESULT) as f:
        outcome, message = f.read().split(" ", 1)
    print(message)
    sys.exit(0 if outcome == "ok" else 1)


def status():
    deployment = kube("GET", DEPLOYMENT)
    print("served by:     ", "phone" if on_phone() else "server")
    print("phone answers: ", "yes" if phone_ok() else "no")
    print("server's copy: ", "running" if deployment["status"].get("readyReplicas") else
          "starting" if deployment["spec"]["replicas"] else "off")
    if os.path.exists(STANDBY):
        print("standby copy:  ", f"{(time.time() - os.path.getmtime(STANDBY)) / 60:.0f} min old")


if __name__ == "__main__":
    command = sys.argv[1] if len(sys.argv) > 1 else "run"
    {"run": run, "status": status, "phone": lambda: ask("phone"), "server": lambda: ask("server")}[command]()
