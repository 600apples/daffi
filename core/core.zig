//! Defines the `dfcore` Python extension module and its method table.
//!
//! The table is assembled from two const sub-arrays — one per side of the
//! protocol — and a single null sentinel at the very end.  Using separate
//! named arrays makes it easy to see which CFFI functions belong to which
//! role without scrolling through one giant flat list.

const std = @import("std");

/// Keep all log levels compiled in; the runtime gate in log.logFn filters
/// by the Python-controlled g_level atomic.  Users call dfcore.setLogLevel()
/// to enable native debug output at runtime without a recompile.
pub const std_options: std.Options = .{
    .log_level = .debug,
    .logFn    = @import("log.zig").logFn,
};

const py = @import("python_c");
const PyObject = py.PyObject;
const PyMethodDef = py.PyMethodDef;
const PyModule_Create = py.PyModule_Create;
const cffi = @import("cffi.zig");

// Server-side methods (Router / Service)
// Imported from cffi/server.zig.  A Service or Router calls these to bind a
// port, dispatch inbound tasks, and advertise its callback set.

const server_methods = [_]PyMethodDef{
    .{
        .ml_name  = "addListeners",
        .ml_meth  = cffi.addListeners,
        .ml_flags = 1,
        .ml_doc   =
            \\addListeners(listeners, mode, app_name) -> int
            \\
            \\Bind every listener at once and return one conn_num for the
            \\whole server.  Sockets accept only after startServer().
            \\
            \\  listeners - non-empty list of address tuples.  Each entry is
            \\              (host, port) for plaintext,
            \\              (host, port, tls, cert, key), or
            \\              (host, port, tls, cert, key, ca) for per-bind TLS.
            \\              A non-empty ca enables mutual TLS (require client
            \\              cert).  cert/key/ca are a path or PEM material.
            \\
            \\All or nothing: if a listener cannot be bound, none stays bound and
            \\ValueError.args is (reason, index of the failing listener).
        ,
    },
    .{
        .ml_name  = "startServer",
        .ml_meth  = cffi.startServer,
        .ml_flags = 1,
        .ml_doc   =
            \\startServer(conn_num)
            \\
            \\Start accepting on every listener.  Call once after addListeners,
            \\and for a Service after its request fd and callback list are set,
            \\so the first client handshake already carries those callbacks.
        ,
    },
    .{
        .ml_name  = "stopServer",
        .ml_meth  = cffi.stopServer,
        .ml_flags = 1,
        .ml_doc   =
            \\stopServer(conn_num)
            \\
            \\Stop the server and release all native resources (every
            \\listening socket, connections, threads).  All listeners stop
            \\accepting at the same moment.  Blocks until shutdown completes,
            \\so every port can be rebound as soon as this returns.
        ,
    },
    .{
        .ml_name  = "sendMessageFromServer",
        .ml_meth  = cffi.sendMessageFromServer,
        .ml_flags = 1,
        .ml_doc   =
            \\sendMessageFromServer(data, uuid, flag, serde, is_bytes, receiver, func_name, return_result, conn_num)
            \\    -> (uuid, timestamp, found_receiver)
            \\
            \\Enqueue an outbound message on the server connection.
        ,
    },
    .{
        .ml_name  = "getMessageForServerWorker",
        .ml_meth  = cffi.getMessageForServerWorker,
        .ml_flags = 1,
        .ml_doc   =
            \\getMessageForServerWorker(conn_num) -> tuple | None
            \\
            \\Dequeue one inbound task from the server message queue.
        ,
    },
    .{
        .ml_name  = "setServiceMethods",
        .ml_meth  = cffi.setServiceMethods,
        .ml_flags = 1,
        .ml_doc   =
            \\setServiceMethods(methods, conn_num)
            \\
            \\Update the comma-separated set of callback names this service advertises.
        ,
    },
    .{
        .ml_name  = "setServiceRequestFd",
        .ml_meth  = cffi.setServiceRequestFd,
        .ml_flags = 1,
        .ml_doc   =
            \\setServiceRequestFd(conn_num, fd)
            \\
            \\Register an eventfd or pipe write-end that the native layer will signal
            \\whenever a message is pushed onto the Service task queue.
            \\Call once after addListeners() returns and before startServer().
        ,
    },
};

// The calls of a service, taken by its own workers.  Imported from
// cffi/tasks.zig.  server_mode says which kind of handle conn_num is.

const task_methods = [_]PyMethodDef{
    .{
        .ml_name  = "openTaskLane",
        .ml_meth  = cffi.openTaskLane,
        .ml_flags = 1,
        .ml_doc   =
            \\openTaskLane(server_mode, conn_num, service_name, max_pending, max_bytes) -> int
            \\
            \\Queue the calls to <service_name>.<method> apart from all others, for
            \\takeTask().  Beyond the limits they are refused.
        ,
    },
    .{
        .ml_name  = "takeTask",
        .ml_meth  = cffi.takeTask,
        .ml_flags = 1,
        .ml_doc   =
            \\takeTask(server_mode, conn_num, lane, block) -> tuple | None | False
            \\
            \\The next call in the lane.  With block, wait for it without the GIL.
            \\None: there is none, or wakeTaskLane() was called.  False: the lane or
            \\the connection is closed.  Without block, a closed lane still gives
            \\what is left in it.
        ,
    },
    .{
        .ml_name  = "wakeTaskLane",
        .ml_meth  = cffi.wakeTaskLane,
        .ml_flags = 1,
        .ml_doc   =
            \\wakeTaskLane(server_mode, conn_num, lane)
            \\
            \\End one waiting takeTask(), or the next one.
        ,
    },
    .{
        .ml_name  = "closeTaskLane",
        .ml_meth  = cffi.closeTaskLane,
        .ml_flags = 1,
        .ml_doc   =
            \\closeTaskLane(server_mode, conn_num, lane)
            \\
            \\End every waiting takeTask() of the lane; it gets no more calls.
        ,
    },
};

// Client-side methods
// Imported from cffi/client.zig.  A Client (or a Service that connects
// through a Router) uses these to open connections, send calls, and poll for
// responses or inbound callback tasks.

const client_methods = [_]PyMethodDef{
    .{
        .ml_name  = "startClient",
        .ml_meth  = cffi.startClient,
        .ml_flags = 1,
        .ml_doc   =
            \\startClient(host, port, app_name, tls, ca, cert, key) -> int
            \\
            \\Open a TCP connection and return a conn_num handle.
            \\Raises OSError with the native error name and OS errno on failure.
            \\
            \\  tls  - True to enable TLS
            \\  ca   - path or PEM for the CA used to verify the server; empty
            \\         disables verification
            \\  cert - optional client certificate (path or PEM) for mTLS
            \\  key  - optional client private key (path or PEM) for mTLS
        ,
    },
    .{
        .ml_name  = "stopClient",
        .ml_meth  = cffi.stopClient,
        .ml_flags = 1,
        .ml_doc   =
            \\stopClient(conn_num)
            \\
            \\Close the client connection and free all associated resources.
        ,
    },
    .{
        .ml_name  = "sendMessageFromClient",
        .ml_meth  = cffi.sendMessageFromClient,
        .ml_flags = 1,
        .ml_doc   =
            \\sendMessageFromClient(data, uuid, flag, serde, is_bytes, receiver, func_name, return_result, conn_num)
            \\    -> (uuid, timestamp, found_receiver)
            \\
            \\Enqueue an outbound message on the client connection.
        ,
    },
    .{
        .ml_name  = "sendHandshakeFromClient",
        .ml_meth  = cffi.sendHandshakeFromClient,
        .ml_flags = 1,
        .ml_doc   =
            \\sendHandshakeFromClient(methods, conn_num)
            \\    -> (uuid, timestamp, found_receiver)
            \\
            \\Send the initial client handshake.
        ,
    },
    .{
        .ml_name  = "getAvailableMembers",
        .ml_meth  = cffi.getAvailableMembers,
        .ml_flags = 1,
        .ml_doc   =
            \\getAvailableMembers(conn_num) -> str | None
            \\
            \\Return a JSON-encoded list of currently connected nodes.
        ,
    },
    .{
        .ml_name  = "missingMembers",
        .ml_meth  = cffi.missingMembers,
        .ml_flags = 1,
        .ml_doc   =
            \\missingMembers(conn_num, names) -> list[str]
            \\
            \\The names in *names* that are not connected peers.
        ,
    },
    .{
        .ml_name  = "getMessageFromClientStore",
        .ml_meth  = cffi.getMessageFromClientStore,
        .ml_flags = 1,
        .ml_doc   =
            \\getMessageFromClientStore(uuid, conn_num) -> (data, flag, serde) | None | "disconnected"
            \\
            \\Take the response to uuid if it already arrived.
        ,
    },
    .{
        .ml_name  = "drainParkedResponses",
        .ml_meth  = cffi.drainParkedResponses,
        .ml_flags = 1,
        .ml_doc   =
            \\drainParkedResponses(conn_num) -> list[int] | "disconnected"
            \\
            \\uuids of responses parked since the last drain.
        ,
    },
    .{
        .ml_name  = "waitMessageFromClientStore",
        .ml_meth  = cffi.waitMessageFromClientStore,
        .ml_flags = 1,
        .ml_doc   =
            \\waitMessageFromClientStore(uuid, timeout_ms, conn_num) -> (data, flag, serde) | None | "disconnected" | "evicted"
            \\
            \\Wait without the GIL for the response to uuid.  None means timeout.
        ,
    },
    .{
        .ml_name  = "callFromClient",
        .ml_meth  = cffi.callFromClient,
        .ml_flags = 1,
        .ml_doc   =
            \\callFromClient(data, serde, is_bytes, receiver, func_name, timeout_ms, conn_num)
            \\    -> (uuid, found_receiver, (data, flag, serde) | None | "disconnected" | "evicted")
            \\
            \\Send a request and wait for its response, releasing the GIL once for both.
            \\None means timeout; the response can still be waited for by uuid.
        ,
    },
    .{
        .ml_name  = "expireMessage",
        .ml_meth  = cffi.expireMessage,
        .ml_flags = 1,
        .ml_doc   =
            \\expireMessage(uuid, conn_num)
            \\
            \\Stop waiting for uuid; a response that arrives later is dropped.
        ,
    },
    .{
        .ml_name  = "getMessageForClientWorker",
        .ml_meth  = cffi.getMessageForClientWorker,
        .ml_flags = 1,
        .ml_doc   =
            \\getMessageForClientWorker(conn_num) -> tuple | None
            \\
            \\Dequeue one inbound task from the client message queue.
        ,
    },
    .{
        .ml_name  = "setClientRequestFd",
        .ml_meth  = cffi.setClientRequestFd,
        .ml_flags = 1,
        .ml_doc   =
            \\setClientRequestFd(conn_num, fd)
            \\
            \\Register an eventfd or pipe write-end for a Client connection used
            \\as a service in a router topology.
            \\Called once after startClient() returns so the Python task dispatcher is
            \\notified immediately instead of relying on the 1 ms fallback poll.
        ,
    },
    .{
        .ml_name  = "setLifecycleFd",
        .ml_meth  = cffi.setLifecycleFd,
        .ml_flags = 1,
        .ml_doc   =
            \\setLifecycleFd(conn_num, fd)
            \\
            \\Register the single pipe write-end for the non-autoreconnect disconnect
            \\watcher.  One byte is written to it when the connection ends:
            \\  'd' -> normal disconnect  (Python raises ConnectionError)
            \\  'e' -> client evicted     (Python raises EvictedError)
            \\Using one fd avoids a select() on multiple pipes in the watcher thread.
        ,
    },
    .{
        .ml_name  = "setResponseFd",
        .ml_meth  = cffi.setResponseFd,
        .ml_flags = 1,
        .ml_doc   =
            \\setResponseFd(conn_num, fd)
            \\
            \\Register an eventfd or pipe write-end that the native layer signals
            \\whenever a new response is inserted into the client message store.
            \\Python's RpcResult waiters block on the corresponding read end with
            \\a select-based deadline instead of polling the store.
        ,
    },
};

// ── Logging / utility methods ─────────────────────────────────────────────────
const util_methods = [_]PyMethodDef{
    .{
        .ml_name  = "acquireDescriptors",
        .ml_meth  = cffi.acquireDescriptors,
        .ml_flags = 1,
        .ml_doc   =
            \\acquireDescriptors(n: int) -> None
            \\
            \\Count n more open descriptors. When the stored count passes the
            \\stored soft limit, that limit doubles.
        ,
    },
    .{
        .ml_name  = "releaseDescriptors",
        .ml_meth  = cffi.releaseDescriptors,
        .ml_flags = 1,
        .ml_doc   =
            \\releaseDescriptors(n: int) -> None
            \\
            \\Count n fewer open descriptors.
        ,
    },
    .{
        .ml_name  = "bumpFileLimit",
        .ml_meth  = cffi.bumpFileLimit,
        .ml_flags = 4,
        .ml_doc   =
            \\bumpFileLimit() -> int
            \\
            \\Double the stored soft open-file limit once. 1 if it moved.
        ,
    },
    .{
        .ml_name  = "setLogLevel",
        .ml_meth  = cffi.setLogLevel,
        .ml_flags = 1,
        .ml_doc   =
            \\setLogLevel(level: int) -> None
            \\
            \\Set the native Zig log level at runtime:
            \\  0 → DEBUG    (most verbose)
            \\  1 → INFO
            \\  2 → WARNING
            \\  3 → ERROR
            \\  4 → OFF      (default — silent)
            \\
            \\Typically called with the numeric equivalent of the Python
            \\root-logger level so that native log messages appear iff the
            \\Python logger would also emit them.
        ,
    },
    .{
        .ml_name  = "getRuntime",
        .ml_meth  = cffi.getRuntime,
        .ml_flags = 4,
        .ml_doc   =
            \\getRuntime() -> str
            \\
            \\Runtime of the native core: "threads" (an OS thread per
            \\connection) or "evented" (connections multiplexed over a few
            \\event-loop threads).  Chosen once per process by setRuntime.
            \\The default, when setRuntime was not called, is "threads".
            \\DAFFI_EVENT_LOOPS sets the number of loop threads.
        ,
    },
    .{
        .ml_name  = "setRuntime",
        .ml_meth  = cffi.setRuntime,
        .ml_flags = 1,
        .ml_doc   =
            \\setRuntime(name: str) -> None
            \\
            \\Lock the process to "threads" or "evented".  Must match a
            \\runtime already locked in this process.
        ,
    },
};

test {
    _ = @import("serde.zig");
    _ = @import("runtime.zig");
    _ = @import("misc.zig");
    _ = @import("network.zig");
    _ = @import("store.zig");
    _ = @import("handlers/handlers.zig");
    _ = @import("Server.zig");
    _ = @import("nofile.zig");
}

// ── Combined method table ─────────────────────────────────────────────────────
var methods = server_methods ++ task_methods ++ client_methods ++ util_methods ++ [_]PyMethodDef{
    .{ .ml_name = null, .ml_meth = null, .ml_flags = 0, .ml_doc = null },
};

var module = py.PyModuleDef{
    .m_base     = std.mem.zeroes(py.PyModuleDef_Base),
    .m_name     = "dfcore",
    .m_doc      = "Native Zig extension providing the dfcore messaging transport.",
    .m_size     = -1,
    .m_methods  = &methods,
    .m_slots    = null,
    .m_traverse = null,
    .m_clear    = null,
    .m_free     = null,
};

// Nullable: on failure PyModule_Create returns NULL with a Python exception set,
// which the interpreter turns into an ImportError.  A non-optional return type
// would make that a safety-checked null-to-pointer cast (an abort in ReleaseSafe).
pub export fn PyInit_dfcore() ?[*]PyObject {
    return PyModule_Create(&module);
}
