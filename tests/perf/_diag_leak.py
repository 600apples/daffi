"""
Crash-diagnosis harness for the long-running router/service scenario.

Runs:  N_CALLERS callers  →  Router  →  Service(N_WORKERS threads)

Each subprocess writes its native (Zig) log to a separate file so we can
reconstruct the exact event sequence across processes when a crash occurs.

Usage:
    python tests/perf/_diag_leak.py [N_CALLERS] [N_WORKERS] [CALL_DELAY_S] [MAX_WAIT_S]

Log files:
    /tmp/dafi_router.log   — router process (Zig native log)
    /tmp/dafi_service.log  — service process(Zig native log + faulthandler)
    /tmp/dafi_callers.log  — callers process (Zig native log)
"""

import sys
from pathlib import Path

_REPO_ROOT = Path(__file__).resolve().parents[2]
if str(_REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(_REPO_ROOT))
from tests.conftest import active_runtime

import multiprocessing as mp

mp.set_start_method("spawn", force=True)

import sys, time, socket, os, logging

HOST = "127.0.0.1"
SERVICE = "diag"  # what clients call: conn.rpc(SERVICE)
PAYLOAD = {"x": 42, "msg": "hello"}

ROUTER_LOG = "/tmp/dafi_router.log"
SERVICE_LOG = "/tmp/dafi_service.log"
CALLERS_LOG = "/tmp/dafi_callers.log"


def _free_port():
    with socket.socket() as s:
        s.bind((HOST, 0))
        return s.getsockname()[1]


def _redirect_native_log(log_path: str, native_level: int = 0) -> None:
    """Redirect fd-2 (stderr) to *log_path* and enable native Zig logging."""
    with open(log_path, "w") as f:
        os.dup2(f.fileno(), 2)  # native write(2,...) goes here
    from daffi import dfcore, TCPTransport

    dfcore.setLogLevel(native_level)  # 0=DEBUG, 1=INFO, 2=WARN, 3=ERR, 4=off


# ─── subprocesses ─────────────────────────────────────────────────────────────


def proc_router(runtime: str, port):
    _redirect_native_log(ROUTER_LOG, native_level=0)

    # Python logging → same file so we see both Python and Zig events together
    logging.basicConfig(
        level=logging.DEBUG,
        filename=ROUTER_LOG,
        filemode="a",
        format="%(asctime)s [py-router] %(levelname)s %(message)s",
    )

    from daffi import Router, TCPTransport

    r = Router()
    r.start(TCPTransport(HOST, port), runtime=runtime)
    r.join()


def proc_service(runtime: str, port, n_workers):
    _redirect_native_log(SERVICE_LOG, native_level=0)

    # Enable faulthandler on fd-2 (now the log file) so SIGSEGV/SIGABRT dumps
    # a native Python stack trace into the log.
    import faulthandler

    faulthandler.enable()

    logging.basicConfig(
        level=logging.DEBUG,
        filename=SERVICE_LOG,
        filemode="a",
        format="%(asctime)s [py-service] %(levelname)s %(message)s",
    )

    from daffi import Service, TCPTransport

    service = Service(SERVICE)

    @service.callback
    def echo(p):
        return p

    logging.info(f"service starting  n_workers={n_workers}")
    service.connect_to_router(
        TCPTransport(HOST, port), workers=n_workers, runtime=runtime
    )
    logging.info("service connected and ready")

    try:
        while True:
            time.sleep(1)
    except (KeyboardInterrupt, SystemExit):
        logging.info("service received interrupt")
    except Exception as e:
        logging.exception(f"service exception: {e}")
    finally:
        logging.info("service stopping")
        service.stop()
    logging.info("service done")


def proc_callers(runtime: str, port, n_callers, delay_s):
    _redirect_native_log(CALLERS_LOG, native_level=1)  # INFO only — callers are noisy

    logging.basicConfig(
        level=logging.WARNING,
        filename=CALLERS_LOG,
        filemode="a",
        format="%(asctime)s [py-callers] %(levelname)s %(message)s",
    )

    import threading
    from daffi import Client, TCPTransport

    clients = []
    for i in range(n_callers):
        try:
            cl = Client()
            clients.append((cl, cl.connect(TCPTransport(HOST, port), runtime=runtime)))
        except Exception as e:
            if i < 5:
                logging.warning(f"caller {i} connect failed: {e}")

    logging.warning(f"connected {len(clients)}/{n_callers} callers")

    stop = threading.Event()
    calls = [0]
    errors = [0]
    lock = threading.Lock()

    def run(cl, conn):
        rpc = conn.rpc(SERVICE, timeout=10)
        while not stop.is_set():
            try:
                rpc.echo(PAYLOAD)
                with lock:
                    calls[0] += 1
                time.sleep(delay_s)
            except Exception:
                with lock:
                    errors[0] += 1
                time.sleep(0.1)

    threads = [
        threading.Thread(target=run, args=(cl, conn), daemon=True)
        for cl, conn in clients
    ]
    for t in threads:
        t.start()

    # Run until main process kills us
    try:
        while True:
            time.sleep(60)
            with lock:
                logging.warning(f"status: calls={calls[0]} errors={errors[0]}")
    except (KeyboardInterrupt, SystemExit):
        pass
    finally:
        stop.set()


# ─── main monitor loop ────────────────────────────────────────────────────────


def _tail(path: str, n: int = 60) -> str:
    """Return the last *n* lines of *path*, or an error message."""
    try:
        with open(path) as f:
            lines = f.readlines()
        return "".join(lines[-n:])
    except Exception as e:
        return f"<could not read {path}: {e}>"


if __name__ == "__main__":
    N_CALLERS = int(sys.argv[1]) if len(sys.argv) > 1 else 100
    N_WORKERS = int(sys.argv[2]) if len(sys.argv) > 2 else 100
    DELAY = float(sys.argv[3]) if len(sys.argv) > 3 else 0.01
    MAX_WAIT_S = int(sys.argv[4]) if len(sys.argv) > 4 else 120

    # Clear previous logs
    for p in (ROUTER_LOG, SERVICE_LOG, CALLERS_LOG):
        open(p, "w").close()

    print(
        f"callers={N_CALLERS}  worker_threads={N_WORKERS}  "
        f"delay={DELAY}s  max_wait={MAX_WAIT_S}s",
        flush=True,
    )
    print(
        f"logs: router={ROUTER_LOG}  service={SERVICE_LOG}  " f"callers={CALLERS_LOG}",
        flush=True,
    )

    port = _free_port()
    router = mp.Process(
        target=proc_router,
        args=(
            active_runtime(),
            port,
        ),
        daemon=True,
    )
    service = mp.Process(
        target=proc_service, args=(active_runtime(), port, N_WORKERS), daemon=True
    )

    router.start()
    time.sleep(0.5)
    service.start()
    time.sleep(2.5)  # wait for the service to connect + handshake

    callers = mp.Process(
        target=proc_callers,
        args=(active_runtime(), port, N_CALLERS, DELAY),
        daemon=True,
    )
    callers.start()

    # ── monitor ──────────────────────────────────────────────────────────────
    poll_interval = 3  # seconds between liveness checks
    elapsed = 0
    crash_at = None

    while elapsed < MAX_WAIT_S:
        time.sleep(poll_interval)
        elapsed += poll_interval

        r_ok = router.is_alive()
        w_ok = service.is_alive()
        c_ok = callers.is_alive()

        if not r_ok or not w_ok:
            who = []
            if not r_ok:
                who.append(f"ROUTER(exitcode={router.exitcode})")
            if not w_ok:
                who.append(f"SERVICE(exitcode={service.exitcode})")
            crash_at = elapsed
            print(f"\n!!! CRASH at t={elapsed}s: {', '.join(who)} !!!", flush=True)
            break

        if elapsed % 15 == 0:
            print(f"t={elapsed:4d}s  router=OK  service=OK  callers={c_ok}", flush=True)

    else:
        print(
            f"\nAll processes survived {MAX_WAIT_S}s — no crash detected.", flush=True
        )

    # ── kill everything ───────────────────────────────────────────────────────
    for p in (callers, service, router):
        try:
            p.terminate()
        except Exception:
            pass
    for p in (callers, service, router):
        p.join(timeout=5)

    # ── print logs ────────────────────────────────────────────────────────────
    SEP = "=" * 70

    if crash_at is not None:
        print(f"\n{SEP}")
        print(f"ROUTER log (last 60 lines from {ROUTER_LOG}):")
        print(SEP)
        print(_tail(ROUTER_LOG, 60))

        print(f"\n{SEP}")
        print(f"SERVICE log (last 80 lines from {SERVICE_LOG}):")
        print(SEP)
        print(_tail(SERVICE_LOG, 80))

        print(f"\n{SEP}")
        print(f"CALLERS log (last 20 lines from {CALLERS_LOG}):")
        print(SEP)
        print(_tail(CALLERS_LOG, 20))
    else:
        print("\nNo crash — logs omitted (use --tail to view them manually).")
