const std = @import("std");
const serde = @import("../serde.zig");
const misc = @import("../misc.zig");
const Mutex = misc.Mutex;
const Condition = misc.Condition;
const Message = serde.Message;
const Allocator = std.mem.Allocator;

const ClientMessageStore = @This();

/// Responses that arrived before anyone waited for them, by uuid.
map: std.AutoHashMap(u16, *Message),
/// uuids whose caller already gave up before the response arrived.  A late
/// response is dropped instead of being parked in `map` forever, and
/// `claim` forgets a uuid when it is handed out again.
expired: std.AutoHashMap(u16, void),
/// uuids issued to requests whose response was not taken yet.  Only those
/// are accepted, and none is issued again while in here.  Not used by the
/// wasm client, whose responses are kept by JavaScript.
pending: std.AutoHashMap(u16, void),
track_pending: bool = !is_wasm,
/// Callers blocked in `wait`, by uuid.  `insert` hands a response straight to
/// its waiter, so it is never parked in `map`.
waiters: std.AutoHashMap(u16, *Waiter),
/// Set once the connection is gone: every waiter wakes, and `wait` no longer
/// blocks.
closed: bool = false,
mutex: Mutex = .{},
allocator: Allocator,
/// Eventfd or pipe write end signalled when a response is parked in `map`.
/// Only the asyncio client sets it; blocking callers use `wait`.  Guarded by
/// `mutex`, so Python can set it to -1 and then close the descriptor.
response_fd: i32 = -1,
    /// uuids parked since the last `drainParked`.  The asyncio waiter asks for
    /// this list instead of probing every pending future.
    ready: std.ArrayList(u16) = .empty,
    /// A wakeup is in flight; further parked responses wait for `drainParked`
    /// to clear it, so each burst is one write to `response_fd`.
    armed: bool = false,

// Who reads the socket.  Exactly one thread at a time holds `reading`: the
// client's receiver thread, or a caller in `wait` that reads its own response
// (`direct`), which saves waking one thread from another on every call.
// All guarded by `mutex`.

/// This connection may be read by callers (set once, before it is used).
direct_allowed: bool = false,
/// Callers read for themselves.  Only when the peer is a Service: it sends
/// nothing unasked but lifecycle notices, so nobody has to watch the socket
/// between two calls.
direct: bool = false,
reading: bool = false,
/// Callers in `wait` whose response has not arrived.
blocked: usize = 0,
/// Why a caller's read ended the connection; the receiver thread takes it
/// from here and does the teardown.
read_failure: ?anyerror = null,
/// Last time a call was waited for.  The receiver thread takes the socket
/// back once this is `receiver_idle_ms` old.
last_call_ms: i64 = 0,
receiver_cond: Condition = .{},
/// The receiver thread sleeps until a caller stops reading.
receiver_parked: bool = false,

/// How long the socket may go unwatched after a call.  A disconnect in that
/// time is noticed this much later.
pub const receiver_idle_ms: i64 = 5;

/// Reads the socket once, for at most `timeout_ms`, and dispatches what came.
/// Returns the reason when the connection is over.
pub const Reader = struct {
    ctx: *anyopaque,
    read: *const fn (ctx: *anyopaque, timeout_ms: u32) ?anyerror,
};

const Waiter = struct {
    cond: Condition = .{},
    msg: ?*Message = null,
    expired: bool = false,
};

pub const WaitResult = union(enum) {
    message: *Message,
    timeout,
    closed,
};

pub const InsertResult = enum {
    /// Handed to a caller blocked in `wait`.
    delivered,
    /// Parked in `map` until fetched.
    parked,
};

const is_wasm = @import("builtin").target.os.tag == .freestanding;

extern fn write(fd: c_int, buf: [*]const u8, count: usize) isize;

pub fn init(allocator: Allocator) ClientMessageStore {
    return .{
        .allocator = allocator,
        .map = .init(allocator),
        .expired = .init(allocator),
        .pending = .init(allocator),
        .waiters = .init(allocator),
    };
}

pub fn deinit(self: *ClientMessageStore) void {
    var it = self.map.valueIterator();
    while (it.next()) |msg_ptr| msg_ptr.*.deinit();
    self.map.deinit();
    self.expired.deinit();
    self.pending.deinit();
    self.waiters.deinit();
    self.ready.deinit(self.allocator);
}

/// Store a response, or hand it to the caller waiting for it.
/// `error.Expired`: that caller already gave up.  `error.NotPending`: no
/// request with this uuid is waiting (forged, or a duplicate).
/// `error.StoreFull`: a response for this uuid is already pending.  On
/// error the caller still owns `msg`.
pub fn insert(self: *ClientMessageStore, msg: *Message) !InsertResult {
    const uuid = msg.getUuid();
    self.mutex.lock();
    defer self.mutex.unlock();
    if (self.expired.remove(uuid)) return error.Expired;
    if (self.track_pending and !self.pending.contains(uuid)) return error.NotPending;
    if (self.waiters.get(uuid)) |waiter| {
        if (waiter.msg != null) return error.StoreFull;
        waiter.msg = msg;
        self.blocked -= 1;
        waiter.cond.signal();
        _ = self.pending.remove(uuid);
        return .delivered;
    }
    const result = try self.map.getOrPut(uuid);
    if (result.found_existing) return error.StoreFull;
    result.value_ptr.* = msg;
    self.ready.append(self.allocator, uuid) catch {
        _ = self.map.fetchRemove(uuid);
        return error.OutOfMemory;
    };
    return .parked;
}

/// Wake asyncio waiters after a response was parked, unless a wakeup is
/// already waiting to be drained.
pub fn triggerWakeup(self: *ClientMessageStore) void {
    if (comptime @import("builtin").target.os.tag == .freestanding) return;
    self.mutex.lock();
    defer self.mutex.unlock();
    self.triggerWakeupLocked();
}

fn triggerWakeupLocked(self: *ClientMessageStore) void {
    if (self.armed) return;
    if (self.response_fd < 0) return;
    self.armed = true;
    const val: u64 = 1;
    const n = write(@intCast(self.response_fd), @as([*]const u8, @ptrCast(&val)), @sizeOf(u64));
    if (n <= 0) self.armed = false;
}

pub fn setResponseFd(self: *ClientMessageStore, fd: i32) void {
    self.mutex.lock();
    self.response_fd = fd;
    const pending = self.ready.items.len > 0;
    self.armed = false;
    self.mutex.unlock();
    if (fd >= 0 and pending) self.triggerWakeup();
}

/// Take the uuids of every response parked since the last drain.  The
/// messages stay in `map` until `fetch`.  Call after a wakeup; further
/// parkings will write the fd again.
pub fn drainParked(self: *ClientMessageStore, out: *std.ArrayList(u16), out_alloc: Allocator) !void {
    self.mutex.lock();
    defer self.mutex.unlock();
    try out.appendSlice(out_alloc, self.ready.items);
    self.ready.clearRetainingCapacity();
    self.armed = false;
}

fn dropReady(self: *ClientMessageStore, uuid: u16) void {
    var i: usize = 0;
    while (i < self.ready.items.len) {
        if (self.ready.items[i] == uuid) {
            _ = self.ready.swapRemove(i);
        } else {
            i += 1;
        }
    }
}

/// Retrieve and remove the response for uuid, if it arrived.
pub fn fetch(self: *ClientMessageStore, uuid: u16) ?*Message {
    self.mutex.lock();
    defer self.mutex.unlock();
    const kv = self.map.fetchRemove(uuid) orelse return null;
    self.dropReady(uuid);
    _ = self.pending.remove(uuid);
    return kv.value;
}

/// Block until the response for `uuid` arrives, `timeout_ms` passes, or the
/// connection closes.  A response that arrived earlier is returned at once.
/// With `reader` the only waiting caller of a `direct` connection reads the
/// socket itself; with several, the receiver thread serves them all.
pub fn wait(self: *ClientMessageStore, uuid: u16, timeout_ms: u32, reader: ?Reader) !WaitResult {
    self.mutex.lock();
    defer self.mutex.unlock();
    if (self.map.fetchRemove(uuid)) |kv| {
        self.dropReady(uuid);
        _ = self.pending.remove(uuid);
        return .{ .message = kv.value };
    }
    if (self.closed) return .closed;
    var waiter = Waiter{};
    const deadline = misc.monotonicMs() + timeout_ms;
    self.waiters.put(uuid, &waiter) catch {
        // Hash map OOM: poll the store instead of registering a waiter.
        while (true) {
            if (self.map.fetchRemove(uuid)) |kv| {
                self.dropReady(uuid);
                _ = self.pending.remove(uuid);
                return .{ .message = kv.value };
            }
            if (self.closed) return .closed;
            const now = misc.monotonicMs();
            if (now >= deadline) return .timeout;
            self.mutex.unlock();
            if (comptime !is_wasm) {
                const ts = std.c.timespec{ .sec = 0, .nsec = std.time.ns_per_ms };
                _ = std.c.nanosleep(&ts, null);
            }
            self.mutex.lock();
        }
    };
    self.blocked += 1;
    self.last_call_ms = deadline - timeout_ms;
    defer {
        _ = self.waiters.remove(uuid);
        if (waiter.msg == null) self.blocked -= 1;
        // Whoever still waits needs a reader, and a parked receiver thread
        // has to start watching for the end of the calls.
        if (!self.reading and (self.blocked > 0 or self.receiver_parked)) self.receiver_cond.signal();
    }
    while (waiter.msg == null and !self.closed and !waiter.expired) {
        const now = misc.monotonicMs();
        if (now >= deadline) break;
        const left: u32 = @intCast(deadline - now);
        if (reader != null and self.mayReadDirectly() and !self.reading and self.blocked == 1 and self.read_failure == null) {
            self.reading = true;
            self.mutex.unlock();
            const failure = reader.?.read(reader.?.ctx, left);
            self.mutex.lock();
            self.reading = false;
            self.last_call_ms = misc.monotonicMs();
            if (failure) |err| self.read_failure = err;
            // Several callers wait now: from here the receiver reads for them.
            if (failure != null or self.blocked > 1) self.receiver_cond.signal();
            continue;
        }
        _ = waiter.cond.timedWait(&self.mutex, left);
    }
    if (waiter.msg) |msg| return .{ .message = msg };
    return if (self.closed) .closed else .timeout;
}

/// An asyncio client parks its responses, so nobody would be in `wait`.
fn mayReadDirectly(self: *const ClientMessageStore) bool {
    return self.direct and self.response_fd < 0;
}

/// The peer turned out to be a Service (or not).
pub fn setDirect(self: *ClientMessageStore, peer_is_service: bool) void {
    self.mutex.lock();
    defer self.mutex.unlock();
    self.direct = self.direct_allowed and peer_is_service;
}

/// Receiver thread: wait until it is this thread's turn to read, and take it.
/// Fails when the connection is over.
pub fn takeReceiverTurn(self: *ClientMessageStore) !void {
    self.mutex.lock();
    defer self.mutex.unlock();
    while (true) {
        if (self.read_failure) |err| return err;
        if (self.closed) return error.EOF;
        if (self.reading) {
            self.receiver_parked = true;
            self.receiver_cond.wait(&self.mutex);
            self.receiver_parked = false;
            continue;
        }
        if (!self.mayReadDirectly() or self.blocked > 0) break;
        const quiet = misc.monotonicMs() - self.last_call_ms;
        if (quiet >= receiver_idle_ms) break;
        _ = self.receiver_cond.timedWait(&self.mutex, @intCast(receiver_idle_ms - quiet));
    }
    self.reading = true;
}

/// `failure` ends the connection: no caller may read what is left of it.
pub fn giveReceiverTurn(self: *ClientMessageStore, failure: ?anyerror) void {
    self.mutex.lock();
    defer self.mutex.unlock();
    self.reading = false;
    if (failure) |err| self.read_failure = err;
}

/// Wake every waiter: no further response can arrive.
pub fn close(self: *ClientMessageStore) void {
    self.mutex.lock();
    defer self.mutex.unlock();
    self.closed = true;
    self.receiver_cond.signal();
    var it = self.waiters.valueIterator();
    while (it.next()) |waiter| waiter.*.cond.signal();
}

/// The caller gave up on `uuid`.  Frees a response that already arrived, or
/// remembers the uuid so one that arrives later is discarded.
pub fn expire(self: *ClientMessageStore, uuid: u16) !void {
    self.mutex.lock();
    if (self.waiters.get(uuid)) |waiter| {
        defer self.mutex.unlock();
        waiter.*.expired = true;
        waiter.*.cond.signal();
        if (self.track_pending) _ = self.pending.remove(uuid);
        if (!self.closed) try self.expired.put(uuid, {});
        return;
    }
    const kv = self.map.fetchRemove(uuid);
    if (kv == null) {
        defer self.mutex.unlock();
        // Already taken: there is nothing left to drop.
        if (self.track_pending and !self.pending.remove(uuid)) return;
        self.dropReady(uuid);
        if (!self.closed) try self.expired.put(uuid, {});
        return;
    }
    self.dropReady(uuid);
    _ = self.pending.remove(uuid);
    self.mutex.unlock();
    kv.?.value.deinit();
}

/// Issue `uuid` to a new request, unless one still waiting has it.  An
/// expired uuid is only reused with `reuse_expired`: its response may still
/// be on the way, and is then dropped as the new request's.
pub fn claim(self: *ClientMessageStore, uuid: u16, reuse_expired: bool) !bool {
    self.mutex.lock();
    if (self.pending.contains(uuid) or self.waiters.contains(uuid) or (!reuse_expired and self.expired.contains(uuid))) {
        self.mutex.unlock();
        return false;
    }
    errdefer self.mutex.unlock();
    if (self.track_pending) try self.pending.put(uuid, {});
    _ = self.expired.remove(uuid);
    const stale = self.map.fetchRemove(uuid);
    if (stale != null) self.dropReady(uuid);
    self.mutex.unlock();
    if (stale) |kv| kv.value.deinit();
    return true;
}

/// Next free uuid after `counter`, never 0.  `reuse_expired` allows ids whose
/// caller already gave up.  Null when every id is still waiting.
pub fn claimNext(self: *ClientMessageStore, counter: *std.atomic.Value(u16), reuse_expired: bool) !?u16 {
    var tries: u32 = 0;
    while (tries < std.math.maxInt(u16)) : (tries += 1) {
        const next = counter.fetchAdd(1, .monotonic) +% 1;
        if (next == 0) continue;
        if (try self.claim(next, reuse_expired)) return next;
    }
    return null;
}

/// Undo `claim` for a request that was never sent.
pub fn unclaim(self: *ClientMessageStore, uuid: u16) void {
    self.mutex.lock();
    defer self.mutex.unlock();
    _ = self.pending.remove(uuid);
}

fn testResponse(uuid: u16, body: []const u8) !*Message {
    var raw = try serde.RawMessage.create(std.testing.allocator, body, uuid, .RESPONSE, .JSON, false, false, "svc", "me", "f");
    return Message.fromRawMessage(std.testing.allocator, &raw);
}

test "ClientMessageStore never issues a uuid that is still waiting" {
    var s = ClientMessageStore.init(std.testing.allocator);
    s.track_pending = true;
    defer s.deinit();

    try std.testing.expect(try s.claim(5, false));
    try std.testing.expect(!try s.claim(5, false));
    try std.testing.expect(!try s.claim(5, true));

    const msg = try testResponse(5, "1");
    try std.testing.expectEqual(InsertResult.parked, try s.insert(msg));
    // Parked but not fetched: still taken.
    try std.testing.expect(!try s.claim(5, true));
    s.fetch(5).?.deinit();
    try std.testing.expect(try s.claim(5, false));
}

test "ClientMessageStore drops responses nobody asked for" {
    var s = ClientMessageStore.init(std.testing.allocator);
    s.track_pending = true;
    defer s.deinit();

    const forged = try testResponse(9, "1");
    defer forged.deinit();
    try std.testing.expectError(error.NotPending, s.insert(forged));

    try std.testing.expect(try s.claim(9, false));
    const real = try testResponse(9, "2");
    try std.testing.expectEqual(InsertResult.parked, try s.insert(real));
    s.fetch(9).?.deinit();
    // A second response for the same request is not accepted either.
    try std.testing.expectError(error.NotPending, s.insert(forged));
}

test "ClientMessageStore reuses an expired uuid only when nothing else is free" {
    var s = ClientMessageStore.init(std.testing.allocator);
    s.track_pending = true;
    defer s.deinit();

    try std.testing.expect(try s.claim(3, false));
    try s.expire(3);
    try std.testing.expect(!try s.claim(3, false));
    try std.testing.expect(try s.claim(3, true));
    s.unclaim(3);

    try std.testing.expect(try s.claim(4, false));
    try s.expire(4);
    // Its late response is dropped, after which the uuid is free.
    const late = try testResponse(4, "old");
    defer late.deinit();
    try std.testing.expectError(error.Expired, s.insert(late));
    try std.testing.expect(try s.claim(4, false));

    // Expiring a request that was already answered changes nothing.
    const answer = try testResponse(4, "new");
    try std.testing.expectEqual(InsertResult.parked, try s.insert(answer));
    s.fetch(4).?.deinit();
    try s.expire(4);
    try std.testing.expect(try s.claim(4, false));
}

test "drainParked names every parked uuid once and coalesces wakeups" {
    if (comptime is_wasm) return;
    const c = @import("posix_c");
    var s = ClientMessageStore.init(std.testing.allocator);
    s.track_pending = true;
    defer s.deinit();

    var fds: [2]c_int = undefined;
    try std.testing.expectEqual(@as(c_int, 0), c.socketpair(c.AF_UNIX, c.SOCK_STREAM, 0, &fds));
    defer {
        _ = c.close(fds[0]);
        _ = c.close(fds[1]);
    }
    s.setResponseFd(fds[1]);

    try std.testing.expect(try s.claim(11, false));
    try std.testing.expect(try s.claim(12, false));
    const m1 = try testResponse(11, "a");
    const m2 = try testResponse(12, "b");
    try std.testing.expectEqual(InsertResult.parked, try s.insert(m1));
    s.triggerWakeup();
    try std.testing.expectEqual(InsertResult.parked, try s.insert(m2));
    s.triggerWakeup();

    var buf: [16]u8 = undefined;
    const n = c.read(fds[0], &buf, buf.len);
    try std.testing.expectEqual(@as(isize, 8), n);

    var uuids: std.ArrayList(u16) = .empty;
    defer uuids.deinit(std.testing.allocator);
    try s.drainParked(&uuids, std.testing.allocator);
    try std.testing.expectEqual(@as(usize, 2), uuids.items.len);
    try std.testing.expect(std.mem.indexOfScalar(u16, uuids.items, 11) != null);
    try std.testing.expect(std.mem.indexOfScalar(u16, uuids.items, 12) != null);

    // Messages stay until fetch, and a fetch is not listed again.
    s.fetch(11).?.deinit();
    uuids.clearRetainingCapacity();
    try s.drainParked(&uuids, std.testing.allocator);
    try std.testing.expectEqual(@as(usize, 0), uuids.items.len);
    s.fetch(12).?.deinit();
}

/// Stands in for the socket: `read` delivers the queued responses, or fails.
const TestSocket = struct {
    store: *ClientMessageStore,
    replies: []const u16 = &.{},
    failure: ?anyerror = null,
    reads: std.atomic.Value(u32) = .init(0),
    /// `read` does not return before this is set.
    gate: ?*misc.Event = null,

    fn read(ptr: *anyopaque, _: u32) ?anyerror {
        const self: *TestSocket = @ptrCast(@alignCast(ptr));
        _ = self.reads.fetchAdd(1, .acq_rel);
        if (self.gate) |g| g.wait();
        if (self.failure) |err| return err;
        for (self.replies) |uuid| {
            const msg = testResponse(uuid, "1") catch unreachable;
            _ = self.store.insert(msg) catch msg.deinit();
        }
        return null;
    }

    fn reader(self: *TestSocket) Reader {
        return .{ .ctx = self, .read = read };
    }
};

fn testDirectStore() ClientMessageStore {
    var s = ClientMessageStore.init(std.testing.allocator);
    s.direct_allowed = true;
    s.setDirect(true);
    return s;
}

test "a lone caller reads its own response, and only from a Service" {
    if (comptime is_wasm) return;
    var s = testDirectStore();
    defer s.deinit();
    var sock = TestSocket{ .store = &s, .replies = &.{1} };

    try std.testing.expect(try s.claim(1, false));
    (try s.wait(1, 1000, sock.reader())).message.deinit();
    try std.testing.expectEqual(@as(u32, 1), sock.reads.load(.acquire));
    try std.testing.expect(!s.reading);
    try std.testing.expectEqual(@as(usize, 0), s.blocked);

    // A router may send at any time: its socket stays with the receiver.
    s.setDirect(false);
    try std.testing.expect(try s.claim(1, false));
    try std.testing.expect(try s.wait(1, 5, sock.reader()) == .timeout);
    try std.testing.expectEqual(@as(u32, 1), sock.reads.load(.acquire));
}

test "the receiver serves callers left without a reader" {
    if (comptime is_wasm) return;
    var s = testDirectStore();
    defer s.deinit();
    try std.testing.expect(try s.claim(1, false));
    try std.testing.expect(try s.claim(2, false));

    var gate = misc.Event{};
    var sock = TestSocket{ .store = &s, .replies = &.{1}, .gate = &gate };
    const Caller = struct {
        fn run(store: *ClientMessageStore, uuid: u16, r: Reader, ok: *bool) void {
            const got = store.wait(uuid, 10_000, r) catch return;
            if (got == .message) {
                got.message.deinit();
                ok.* = true;
            }
        }
    };
    var ok = [_]bool{ false, false };
    const first = try std.Thread.spawn(.{}, Caller.run, .{ &s, 1, sock.reader(), &ok[0] });
    while (sock.reads.load(.acquire) == 0) std.Thread.yield() catch {};
    const second = try std.Thread.spawn(.{}, Caller.run, .{ &s, 2, sock.reader(), &ok[1] });
    while (true) {
        s.mutex.lock();
        const n = s.blocked;
        s.mutex.unlock();
        if (n == 2) break;
        std.Thread.yield() catch {};
    }
    // The first caller gets its response and leaves; the second still waits.
    gate.set();
    first.join();
    try s.takeReceiverTurn();
    const msg = try testResponse(2, "1");
    try std.testing.expectEqual(InsertResult.delivered, try s.insert(msg));
    s.giveReceiverTurn(null);
    second.join();
    try std.testing.expect(ok[0] and ok[1]);
    try std.testing.expectEqual(@as(u32, 1), sock.reads.load(.acquire));
}

test "a caller that finds the connection dead hands it to the receiver" {
    if (comptime is_wasm) return;
    var s = testDirectStore();
    defer s.deinit();
    try std.testing.expect(try s.claim(1, false));
    var sock = TestSocket{ .store = &s, .failure = error.EOF };
    const Receiver = struct {
        fn run(store: *ClientMessageStore, got: *?anyerror) void {
            store.takeReceiverTurn() catch |err| {
                got.* = err;
                store.close(); // what `finishReceiving` does
                return;
            };
            store.giveReceiverTurn(null);
        }
    };
    // Recent call: the receiver leaves the socket alone until told otherwise.
    s.last_call_ms = misc.monotonicMs() + 60_000;
    var got: ?anyerror = null;
    const receiver = try std.Thread.spawn(.{}, Receiver.run, .{ &s, &got });
    try std.testing.expect(try s.wait(1, 10_000, sock.reader()) == .closed);
    receiver.join();
    try std.testing.expectEqual(@as(?anyerror, error.EOF), got);
}

test "a parked receiver takes over when a caller's read leaves several waiting" {
    if (comptime is_wasm) return;
    var s = testDirectStore();
    defer s.deinit();
    var gate = misc.Event{};
    // The read brings nothing for either caller.
    var sock = TestSocket{ .store = &s, .gate = &gate };
    const Caller = struct {
        fn run(store: *ClientMessageStore, uuid: u16, r: Reader, ok: *bool) void {
            const got = store.wait(uuid, 10_000, r) catch return;
            if (got == .message) {
                got.message.deinit();
                ok.* = true;
            }
        }
    };
    const Receiver = struct {
        fn run(store: *ClientMessageStore) void {
            store.takeReceiverTurn() catch return;
            for ([_]u16{ 1, 2 }) |uuid| {
                const msg = testResponse(uuid, "1") catch unreachable;
                _ = store.insert(msg) catch msg.deinit();
            }
            store.giveReceiverTurn(null);
        }
    };
    const until = struct {
        fn until(store: *ClientMessageStore, blocked: usize, parked: bool) void {
            while (true) {
                store.mutex.lock();
                const done = store.blocked == blocked and store.receiver_parked == parked;
                store.mutex.unlock();
                if (done) return;
                std.Thread.yield() catch {};
            }
        }
    }.until;
    try std.testing.expect(try s.claim(1, false));
    try std.testing.expect(try s.claim(2, false));
    var ok = [_]bool{ false, false };
    const started = misc.monotonicMs();
    const first = try std.Thread.spawn(.{}, Caller.run, .{ &s, 1, sock.reader(), &ok[0] });
    while (sock.reads.load(.acquire) == 0) std.Thread.yield() catch {};
    const receiver = try std.Thread.spawn(.{}, Receiver.run, .{&s});
    until(&s, 1, true);
    const second = try std.Thread.spawn(.{}, Caller.run, .{ &s, 2, sock.reader(), &ok[1] });
    until(&s, 2, true);
    gate.set();
    first.join();
    second.join();
    receiver.join();
    try std.testing.expect(ok[0] and ok[1]);
    try std.testing.expect(misc.monotonicMs() - started < 5_000);
}

test "no caller reads after the receiver's read failed" {
    if (comptime is_wasm) return;
    var s = testDirectStore();
    defer s.deinit();
    var sock = TestSocket{ .store = &s, .replies = &.{1} };
    try std.testing.expect(try s.claim(1, false));
    try s.takeReceiverTurn();
    s.giveReceiverTurn(error.EOF);
    try std.testing.expect(try s.wait(1, 5, sock.reader()) == .timeout);
    try std.testing.expectEqual(@as(u32, 0), sock.reads.load(.acquire));
}
