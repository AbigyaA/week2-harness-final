"""Runs released app versions side by side (blue-green) and routes live traffic to the live one."""
import types
import json
import logging
import threading
import time
from pathlib import Path

log = logging.getLogger("runtime")
STATUSES = ("handled", "deferred", "rejected")


class Store:
    """Per-product key-value store shared by all versions, persisted to a JSON file."""

    def __init__(self, path):
        self.path, self.lock = Path(path), threading.RLock()
        self.path.parent.mkdir(parents=True, exist_ok=True)
        try:
            self.d = json.loads(self.path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            self.d = {}
        self.d.setdefault("_claims", {})

    def _save(self):
        self.path.write_text(json.dumps(self.d, default=str), encoding="utf-8")

    def get(self, k, default=None):
        with self.lock:
            return json.loads(json.dumps(self.d.get(k, default)))

    def set(self, k, v):
        with self.lock:
            self.d[k] = v
            self._save()

    def claim(self, k):
        with self.lock:
            if k in self.d["_claims"]:
                return False
            self.d["_claims"][k] = time.time()
            self._save()
            return True


class AppWorld:
    """What generated apps see: world.call(tool, **exact_params). Retries on 503 happen inside."""

    def __init__(self, world):
        self._w = world

    def call(self, tool, **args):
        return self._w.raw(tool, args)


class Fleet:
    def __init__(self, data_dir):
        self.dir = Path(data_dir)
        self.lock = threading.Lock()
        self.mods, self.live, self.stores = {}, {}, {}

    def store(self, product):
        with self.lock:
            if product not in self.stores:
                self.stores[product] = Store(self.dir / product / "store.json")
            return self.stores[product]

    def reset_store(self, product):
        p = self.dir / product / "store.json"
        p.unlink(missing_ok=True)
        with self.lock:
            self.stores.pop(product, None)

    def deploy(self, product, version, app_path):
        """Start the version beside the live one and check it is healthy. Does NOT switch traffic."""
        mod = types.ModuleType(f"app_{product.replace('-', '_')}_{version.replace('.', '_')}")
        src = Path(app_path).read_text(encoding="utf-8")
        exec(compile(src, str(app_path), "exec"), mod.__dict__)       # from source, never a stale .pyc
        if not callable(getattr(mod, "handle", None)):
            raise RuntimeError("app has no handle()")
        if callable(getattr(mod, "health", None)):
            mod.health()
        with self.lock:
            self.mods[(product, version)] = mod
        return True

    def switch(self, product, version):
        with self.lock:
            if (product, version) not in self.mods:
                raise RuntimeError(f"{product} {version} is not deployed")
            old = self.live.get(product)
            self.live[product] = version
        log.info("traffic for %s switched %s -> %s", product, old, version)
        return old

    def live_version(self, product):
        with self.lock:
            return self.live.get(product)

    def serve(self, product, delivery, world):
        with self.lock:
            ver = self.live.get(product)
            mod = self.mods.get((product, ver))
        if mod is None:
            return "rejected", f"no live version for product {product}", None
        res = mod.handle(delivery, AppWorld(world), self.store(product))
        res = res if isinstance(res, dict) else {}
        status = res.get("status") if res.get("status") in STATUSES else "handled"
        return status, str(res.get("summary", ""))[:1900], ver

    def poll(self, world):
        with self.lock:
            items = [(p, self.mods[(p, v)]) for p, v in self.live.items()]
        for product, mod in items:
            if callable(getattr(mod, "poll", None)):
                try:
                    mod.poll(AppWorld(world), self.store(product))
                except Exception as e:  # noqa: BLE001
                    log.debug("poll %s: %s", product, e)
