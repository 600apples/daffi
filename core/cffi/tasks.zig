//! CFFI bindings — the task lanes that the workers of a service take their
//! calls from.  A service runs on a server or on a client of a router, so
//! every function takes `server_mode` along with the handle.

const std = @import("std");
const py = @import("python_c");
const PyObject = py.PyObject;
const Server = @import("../Server.zig");
const Client = @import("../Client.zig");
const TasksQueue = @import("../store.zig").TasksQueue;
const taskTuple = @import("client.zig").taskTuple;

/// openTaskLane(server_mode, conn_num, service_name, max_pending, max_bytes) -> int
pub fn openTaskLane(_: [*c]PyObject, args: [*c]PyObject) callconv(.c) [*c]PyObject {
    var server_mode: c_int = undefined;
    var conn_num: c_ulong = undefined;
    var name: [*:0]u8 = undefined;
    var max_pending: py.Py_ssize_t = undefined;
    var max_bytes: py.Py_ssize_t = undefined;
    if (py.PyArg_ParseTuple(args, "pksnn", &server_mode, &conn_num, &name, &max_pending, &max_bytes) == 0) return null;
    if (max_pending < 0 or max_bytes < 0) {
        py.PyErr_SetString(py.PyExc_ValueError, "limits must not be negative");
        return null;
    }
    const opened = if (server_mode != 0)
        Server.openTaskLane(conn_num, std.mem.span(name), @intCast(max_pending), @intCast(max_bytes))
    else
        Client.openTaskLane(conn_num, std.mem.span(name), @intCast(max_pending), @intCast(max_bytes));
    const lane = opened catch |err| {
        py.PyErr_SetString(py.PyExc_ValueError, @errorName(err));
        return null;
    };
    return py.Py_BuildValue("I", @as(c_uint, lane));
}

/// takeTask(server_mode, conn_num, lane, block) -> tuple | None | False
pub fn takeTask(_: [*c]PyObject, args: [*c]PyObject) callconv(.c) [*c]PyObject {
    var server_mode: c_int = undefined;
    var conn_num: c_ulong = undefined;
    var lane: c_uint = undefined;
    var block: c_int = undefined;
    if (py.PyArg_ParseTuple(args, "pkIp", &server_mode, &conn_num, &lane, &block) == 0) return null;
    // A busy lane has the next call ready: then the GIL is not given up only
    // to be queued for again.
    var taken = takeFrom(server_mode != 0, conn_num, lane, if (block != 0) .poll else .drain);
    if (taken == .empty and block != 0) {
        const py_state = py.PyEval_SaveThread();
        taken = takeFrom(server_mode != 0, conn_num, lane, .wait);
        py.PyEval_RestoreThread(py_state);
    }
    return switch (taken) {
        .message => |msg| taskTuple(msg),
        .empty => py.Py_BuildValue(""),
        .closed => py.PyBool_FromLong(0),
    };
}

fn takeFrom(server_mode: bool, conn_num: usize, lane: u32, mode: TasksQueue.TakeMode) TasksQueue.Taken {
    return if (server_mode) Server.takeTask(conn_num, lane, mode) else Client.takeTask(conn_num, lane, mode);
}

/// wakeTaskLane(server_mode, conn_num, lane) -> None
pub fn wakeTaskLane(_: [*c]PyObject, args: [*c]PyObject) callconv(.c) [*c]PyObject {
    var server_mode: c_int = undefined;
    var conn_num: c_ulong = undefined;
    var lane: c_uint = undefined;
    if (py.PyArg_ParseTuple(args, "pkI", &server_mode, &conn_num, &lane) == 0) return null;
    if (server_mode != 0) Server.wakeTaskLane(conn_num, lane) else Client.wakeTaskLane(conn_num, lane);
    return py.Py_BuildValue("");
}

/// closeTaskLane(server_mode, conn_num, lane) -> None
pub fn closeTaskLane(_: [*c]PyObject, args: [*c]PyObject) callconv(.c) [*c]PyObject {
    var server_mode: c_int = undefined;
    var conn_num: c_ulong = undefined;
    var lane: c_uint = undefined;
    if (py.PyArg_ParseTuple(args, "pkI", &server_mode, &conn_num, &lane) == 0) return null;
    if (server_mode != 0) Server.closeTaskLane(conn_num, lane) else Client.closeTaskLane(conn_num, lane);
    return py.Py_BuildValue("");
}
