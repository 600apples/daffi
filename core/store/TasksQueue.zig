const std = @import("std");
const serde = @import("../serde.zig");
const misc = @import("../misc.zig");
const Mutex = misc.Mutex;
const Message = serde.Message;
const Allocator = std.mem.Allocator;

const TasksQueue = @This();

/// Requests waiting for Python beyond this many are refused with an ERROR
/// reply.  Blocking the reader instead could deadlock two peers that call
/// each other.
pub const max_pending: usize = 65_536;
/// The same for the bytes the waiting requests hold: a few peers sending
/// large messages faster than Python takes them must not exhaust memory.
pub const max_pending_bytes: usize = 256 * 1024 * 1024;
/// Lifecycle events waiting beyond this many are dropped: a peer looping
/// handshake/disconnect must not grow the queue while Python is not taking
/// from it.
pub const max_pending_events: usize = 65_536;

/// The requests for one service.  Its workers take them from here themselves
/// (see `take`): no thread stands in between, so a call wakes only the thread
/// that runs it, and a busy service holds up no other.
const Lane = struct {
    id: u32,
    /// Owned.  Gets the methods named `<name>.<method>`.
    name: []const u8,
    max_pending: usize,
    byte_limit: usize,
    queue: std.DoublyLinkedList = .{},
    len: usize = 0,
    bytes: usize = 0,
    /// Cleared by `closeLane`: gets nothing any more, and nobody waits on it.
    open: bool = true,
    cond: misc.Condition = .{},
    /// Threads in `cond`.  The lane is not freed before they are out.
    waiting: usize = 0,
    /// Waits to end without a message (see `wakeLane`).
    wakeups: usize = 0,

    fn push(self: *Lane, message: *Message) void {
        self.queue.append(&message.queue_node);
        self.len += 1;
        self.bytes += message.data.len;
        if (self.waiting > 0) self.cond.signal();
    }

    fn pop(self: *Lane) ?*Message {
        const node = self.queue.popFirst() orelse return null;
        const msg: *Message = @alignCast(@fieldParentPtr("queue_node", node));
        self.len -= 1;
        self.bytes -= msg.data.len;
        return msg;
    }
};

pub const Taken = union(enum) {
    message: *Message,
    /// Nothing there, or `wakeLane` was called.
    empty,
    /// The lane, or the whole connection, is closed.
    closed,
};

pub const TakeMode = enum {
    /// Wait for a request until the lane closes or `wakeLane` is called.
    wait,
    /// Only what is there already.
    poll,
    /// Like `poll`, but also from a lane that is closed.
    drain,
};

/// Lifecycle events, and requests no lane is for.  The Python poller takes
/// these.
queue: std.DoublyLinkedList = .{},
/// Guarded by `mutex`, like the lanes in it.
lanes: std.ArrayList(*Lane) = .empty,
/// What `lanes` was allocated with; set by the first `openLane`.
lanes_allocator: ?Allocator = null,
next_lane: u32 = 1,
/// The connection ends: every `take` returns.
closed: bool = false,
/// Something was put in `queue` since the last `triggerWakeup`.  Requests in
/// a lane do not concern the poller.
unannounced: std.atomic.Value(bool) = .init(false),
len: usize = 0,
bytes: usize = 0,
/// How many of `len` are EVENTS messages.
events: usize = 0,
event_limit: usize = max_pending_events,
byte_limit: usize = max_pending_bytes,
mutex: Mutex = .{},
/// Guards both descriptors.  Python sets one to -1 before closing it, so a
/// write never lands on a reused descriptor number.
fd_mutex: Mutex = .{},
/// Eventfd or pipe write end signalled when the queue becomes non-empty.
request_fd: i32 = -1,
/// Pipe write end that gets one byte per lifecycle change:
///   'd' — the connection ended
///   'e' — this client was evicted by a newer connection with its name
lifecycle_fd: i32 = -1,
/// A wakeup is in flight and Python has not yet drained the queue.  Further
/// pushes skip the write; `pop` clears it when it finds the queue empty.
armed: std.atomic.Value(bool) = .init(false),

extern fn write(fd: c_int, buf: [*]const u8, count: usize) isize;

const no_fds = @import("builtin").target.os.tag == .freestanding;

pub fn deinit(self: *TasksQueue) void {
    self.mutex.lock();
    defer self.mutex.unlock();
    while (self.queue.popFirst()) |node| {
        const msg: *Message = @alignCast(@fieldParentPtr("queue_node", node));
        msg.deinit();
    }
    self.len = 0;
    self.bytes = 0;
    self.events = 0;
    const allocator = self.lanes_allocator orelse return;
    for (self.lanes.items) |lane| {
        while (lane.pop()) |msg| msg.deinit();
        allocator.free(lane.name);
        allocator.destroy(lane);
    }
    self.lanes.deinit(allocator);
}

/// Open a lane for the methods of the service `name` and return its id, which
/// is never used again.  Requests for them that already wait move there.
pub fn openLane(self: *TasksQueue, allocator: Allocator, name: []const u8, max_lane_pending: usize, max_lane_bytes: usize) !u32 {
    const lane = try allocator.create(Lane);
    errdefer allocator.destroy(lane);
    const owned = try allocator.dupe(u8, name);
    errdefer allocator.free(owned);
    self.mutex.lock();
    defer self.mutex.unlock();
    if (self.closed) return error.ConnectionClosed;
    self.lanes_allocator = allocator;
    try self.lanes.append(allocator, lane);
    lane.* = .{ .id = self.next_lane, .name = owned, .max_pending = max_lane_pending, .byte_limit = max_lane_bytes };
    self.next_lane += 1;

    var next = self.queue.first;
    while (next) |node| {
        next = node.next;
        const msg: *Message = @alignCast(@fieldParentPtr("queue_node", node));
        if (msg.getFlag() != .REQUEST or !std.mem.eql(u8, serviceOf(msg), name)) continue;
        self.queue.remove(node);
        self.len -= 1;
        self.bytes -= msg.data.len;
        lane.push(msg);
    }
    return lane.id;
}

/// The next request in lane `id`.
pub fn take(self: *TasksQueue, id: u32, mode: TakeMode) Taken {
    self.mutex.lock();
    defer self.mutex.unlock();
    while (true) {
        // It cannot be freed while this thread is counted in `waiting`.
        const lane = self.findLane(id) orelse return .closed;
        const open = lane.open and !self.closed;
        if (open or mode == .drain) {
            if (lane.pop()) |msg| return .{ .message = msg };
        }
        if (!open) {
            self.freeIfUnused(lane);
            return .closed;
        }
        if (mode != .wait) return .empty;
        if (lane.wakeups > 0) {
            lane.wakeups -= 1;
            return .empty;
        }
        lane.waiting += 1;
        lane.cond.wait(&self.mutex);
        lane.waiting -= 1;
    }
}

/// End one `take`: the one that waits now, or the next that would.
pub fn wakeLane(self: *TasksQueue, id: u32) void {
    self.mutex.lock();
    defer self.mutex.unlock();
    const lane = self.findLane(id) orelse return;
    lane.wakeups += 1;
    lane.cond.signal();
}

/// Send everyone waiting on lane `id` away.  What is left in it can be taken
/// with `take(id, .drain)`; new requests for the service go to `queue`.
pub fn closeLane(self: *TasksQueue, id: u32) void {
    self.mutex.lock();
    defer self.mutex.unlock();
    const lane = self.findLane(id) orelse return;
    lane.open = false;
    lane.cond.broadcast();
}

/// The connection ends: no `take` waits any more.
pub fn close(self: *TasksQueue) void {
    self.mutex.lock();
    defer self.mutex.unlock();
    self.closed = true;
    for (self.lanes.items) |lane| lane.cond.broadcast();
}

fn findLane(self: *TasksQueue, id: u32) ?*Lane {
    for (self.lanes.items) |lane| if (lane.id == id) return lane;
    return null;
}

fn freeIfUnused(self: *TasksQueue, lane: *Lane) void {
    if (lane.open or lane.waiting > 0 or lane.len > 0) return;
    const i = std.mem.indexOfScalar(*Lane, self.lanes.items, lane) orelse return;
    _ = self.lanes.swapRemove(i);
    const allocator = self.lanes_allocator.?;
    allocator.free(lane.name);
    allocator.destroy(lane);
}

/// The service a request is for.  A service name may contain dots, a method
/// name does not.
pub fn serviceOf(message: *Message) []const u8 {
    const name = message.getFuncName();
    return name[0 .. std.mem.lastIndexOfScalar(u8, name, '.') orelse 0];
}

fn laneFor(self: *TasksQueue, message: *Message) ?*Lane {
    if (self.lanes.items.len == 0) return null;
    const service = serviceOf(message);
    for (self.lanes.items) |lane| if (lane.open and std.mem.eql(u8, lane.name, service)) return lane;
    return null;
}

/// Tell Python the queue has work, unless an earlier wakeup is still
/// unanswered.  Called after the pushing thread is done with the message:
/// once Python wakes it may pop and free it.
pub fn triggerWakeup(self: *TasksQueue) void {
    if (no_fds) return;
    if (!self.unannounced.load(.acquire)) return;
    self.unannounced.store(false, .release);
    if (self.armed.swap(true, .acq_rel)) return;
    self.fd_mutex.lock();
    defer self.fd_mutex.unlock();
    if (self.request_fd < 0) {
        self.armed.store(false, .release);
        return;
    }
    const val: u64 = 1;
    const n = write(@intCast(self.request_fd), @as([*]const u8, @ptrCast(&val)), @sizeOf(u64));
    if (n <= 0) self.armed.store(false, .release);
}

pub fn triggerDisconnect(self: *TasksQueue) void {
    self.writeLifecycle('d');
}

pub fn triggerEviction(self: *TasksQueue) void {
    self.writeLifecycle('e');
}

fn writeLifecycle(self: *TasksQueue, reason: u8) void {
    if (no_fds) return;
    self.fd_mutex.lock();
    defer self.fd_mutex.unlock();
    if (self.lifecycle_fd < 0) return;
    _ = write(@intCast(self.lifecycle_fd), @as([*]const u8, @ptrCast(&reason)), 1);
}

/// Install (or with -1, withdraw) the request descriptor.  Work queued
/// while none was installed is announced on the new one.
pub fn setRequestFd(self: *TasksQueue, fd: i32) void {
    self.fd_mutex.lock();
    self.request_fd = fd;
    self.fd_mutex.unlock();
    self.armed.store(false, .release);
    if (fd >= 0 and self.pending() > 0) {
        self.unannounced.store(true, .release);
        self.triggerWakeup();
    }
}

pub fn setLifecycleFd(self: *TasksQueue, fd: i32) void {
    self.fd_mutex.lock();
    defer self.fd_mutex.unlock();
    self.lifecycle_fd = fd;
}

pub fn getMessageFromQueue(self: *TasksQueue) ?*Message {
    self.mutex.lock();
    defer self.mutex.unlock();
    const node = self.queue.popFirst() orelse {
        self.armed.store(false, .release);
        return null;
    };
    self.len -= 1;
    const msg: *Message = @alignCast(@fieldParentPtr("queue_node", node));
    self.bytes -= msg.data.len;
    if (msg.getFlag() == .EVENTS) self.events -= 1;
    return msg;
}

/// Queue an event whatever the request backlog, unless `event_limit` events
/// are already waiting.  The caller keeps a refused message.
pub fn tryPushEvent(self: *TasksQueue, message: *Message) bool {
    self.mutex.lock();
    defer self.mutex.unlock();
    if (self.events >= self.event_limit) return false;
    self.append(message);
    return true;
}

/// Queue a request unless `max_pending` requests or `byte_limit` bytes are
/// already waiting.  One request is always taken into an empty queue, so a
/// single message larger than the limit is not refused forever.  A lane has
/// limits of its own.
pub fn tryPushRequest(self: *TasksQueue, message: *Message) bool {
    self.mutex.lock();
    defer self.mutex.unlock();
    if (self.laneFor(message)) |lane| {
        if (lane.len >= lane.max_pending) return false;
        if (lane.len > 0 and lane.bytes + message.data.len > lane.byte_limit) return false;
        lane.push(message);
        return true;
    }
    if (self.len >= max_pending) return false;
    if (self.len > 0 and self.bytes + message.data.len > self.byte_limit) return false;
    self.append(message);
    return true;
}

fn append(self: *TasksQueue, message: *Message) void {
    self.queue.append(&message.queue_node);
    self.len += 1;
    self.bytes += message.data.len;
    if (message.getFlag() == .EVENTS) self.events += 1;
    self.unannounced.store(true, .release);
}

pub fn pending(self: *TasksQueue) usize {
    self.mutex.lock();
    defer self.mutex.unlock();
    return self.len;
}

fn testRequest(body: []const u8) !*Message {
    var raw = try serde.RawMessage.create(std.testing.allocator, body, 1, .REQUEST, .JSON, false, true, "caller", "svc", "f");
    return Message.fromRawMessage(std.testing.allocator, &raw);
}

test "TasksQueue refuses requests past its byte limit" {
    var q = TasksQueue{ .byte_limit = 1000 };
    defer q.deinit();

    const body: [1500]u8 = @splat('1');
    const big = try testRequest(&body);
    try std.testing.expect(q.tryPushRequest(big));

    const small = try testRequest("1");
    try std.testing.expect(!q.tryPushRequest(small));
    try std.testing.expectEqual(@as(usize, 1), q.pending());

    q.getMessageFromQueue().?.deinit();
    try std.testing.expectEqual(@as(usize, 0), q.bytes);
    try std.testing.expect(q.tryPushRequest(small));
    try std.testing.expect(q.bytes > 0);
}

test "TasksQueue drops events past its event limit" {
    var q = TasksQueue{ .event_limit = 2 };
    defer q.deinit();

    for (0..2) |_| try std.testing.expect(q.tryPushEvent(try serde.createEventMessage(std.testing.allocator, 0, "peer", "connected")));
    const extra = try serde.createEventMessage(std.testing.allocator, 0, "peer", "disconnected");
    defer extra.deinit();
    try std.testing.expect(!q.tryPushEvent(extra));
    // Requests are counted apart.
    try std.testing.expect(q.tryPushRequest(try testRequest("1")));
    try std.testing.expectEqual(@as(usize, 3), q.pending());

    q.getMessageFromQueue().?.deinit();
    try std.testing.expectEqual(@as(usize, 1), q.events);
    const again = try serde.createEventMessage(std.testing.allocator, 0, "peer", "connected");
    try std.testing.expect(q.tryPushEvent(again));
}

fn testCall(uuid: u16, func_name: []const u8) !*Message {
    var raw = try serde.RawMessage.create(std.testing.allocator, "1", uuid, .REQUEST, .JSON, false, true, "caller", "svc", func_name);
    return Message.fromRawMessage(std.testing.allocator, &raw);
}

fn expectTaken(q: *TasksQueue, lane: u32, uuid: u16) !void {
    const msg = q.take(lane, .drain).message;
    defer msg.deinit();
    try std.testing.expectEqual(uuid, msg.getUuid());
}

test "TasksQueue sorts requests into the lanes of their services" {
    var q = TasksQueue{};
    defer q.deinit();
    const alloc = std.testing.allocator;

    // Queued before the lane opened: these move into it, in order.
    try std.testing.expect(q.tryPushRequest(try testCall(1, "a.b.f")));
    try std.testing.expect(q.tryPushRequest(try testCall(2, "a.f")));
    try std.testing.expect(q.tryPushRequest(try testCall(3, "a.b.f")));
    const dotted = try q.openLane(alloc, "a.b", 10, 1000);
    const plain = try q.openLane(alloc, "a", 10, 1000);
    try std.testing.expectEqual(@as(usize, 0), q.pending());
    try std.testing.expectEqual(@as(usize, 0), q.bytes);

    q.unannounced.store(false, .release);
    try std.testing.expect(q.tryPushRequest(try testCall(4, "a.b.g")));
    // The poller is not told about a request in a lane.
    try std.testing.expect(!q.unannounced.load(.acquire));
    try std.testing.expect(q.tryPushRequest(try testCall(5, "c.f")));
    try std.testing.expect(q.tryPushRequest(try testCall(6, "nodot")));
    try std.testing.expect(q.unannounced.load(.acquire));
    try std.testing.expectEqual(@as(usize, 2), q.pending());

    for ([_]u16{ 1, 3, 4 }) |uuid| try expectTaken(&q, dotted, uuid);
    try std.testing.expect(q.take(dotted, .drain) == .empty);
    try expectTaken(&q, plain, 2);
}

test "TasksQueue lanes have limits of their own" {
    var q = TasksQueue{};
    defer q.deinit();
    const full = try q.openLane(std.testing.allocator, "a", 1, 1000);
    const other = try q.openLane(std.testing.allocator, "b", 1, 1000);
    try std.testing.expect(q.tryPushRequest(try testCall(1, "a.f")));
    const refused = try testCall(2, "a.f");
    defer refused.deinit();
    try std.testing.expect(!q.tryPushRequest(refused));
    try std.testing.expect(q.tryPushRequest(try testCall(3, "b.f")));
    try expectTaken(&q, full, 1);
    try expectTaken(&q, other, 3);
}

test "TasksQueue: a closed lane can be emptied, then is gone" {
    var q = TasksQueue{};
    defer q.deinit();
    const lane = try q.openLane(std.testing.allocator, "a", 10, 1000);
    try std.testing.expect(q.tryPushRequest(try testCall(1, "a.f")));
    q.closeLane(lane);
    try std.testing.expect(q.take(lane, .wait) == .closed);
    // No longer for the lane.
    try std.testing.expect(q.tryPushRequest(try testCall(2, "a.f")));
    try expectTaken(&q, lane, 1);
    try std.testing.expect(q.take(lane, .drain) == .closed);
    try std.testing.expectEqual(@as(usize, 0), q.lanes.items.len);
    try std.testing.expect(q.take(lane, .wait) == .closed);
    try std.testing.expectEqual(@as(usize, 1), q.pending());
    // Opened again, it is another lane.
    try std.testing.expect(try q.openLane(std.testing.allocator, "a", 10, 1000) != lane);
}

test "TasksQueue.take waits for a request, a wakeup or the end" {
    const Waiter = struct {
        queue: *TasksQueue,
        lane: u32,
        taken: Taken = .empty,

        fn run(self: *@This()) void {
            self.taken = self.queue.take(self.lane, .wait);
        }
        fn untilWaiting(self: *@This()) void {
            while (true) {
                self.queue.mutex.lock();
                const waiting = self.queue.findLane(self.lane).?.waiting;
                self.queue.mutex.unlock();
                if (waiting == 1) return;
                std.Thread.yield() catch {};
            }
        }
    };
    var q = TasksQueue{};
    defer q.deinit();
    const lane = try q.openLane(std.testing.allocator, "a", 10, 1000);
    var waiter = Waiter{ .queue = &q, .lane = lane };

    var thread = try std.Thread.spawn(.{}, Waiter.run, .{&waiter});
    waiter.untilWaiting();
    try std.testing.expect(q.tryPushRequest(try testCall(7, "a.f")));
    thread.join();
    try std.testing.expectEqual(@as(u16, 7), waiter.taken.message.getUuid());
    waiter.taken.message.deinit();

    thread = try std.Thread.spawn(.{}, Waiter.run, .{&waiter});
    waiter.untilWaiting();
    q.wakeLane(lane);
    thread.join();
    try std.testing.expect(waiter.taken == .empty);
    // Nobody waits now: the next one does not start to.
    q.wakeLane(lane);
    try std.testing.expect(q.take(lane, .wait) == .empty);

    inline for (.{ TasksQueue.close, TasksQueue.closeLane }, .{ .{&q}, .{ &q, lane } }) |end, args| {
        q.closed = false;
        thread = try std.Thread.spawn(.{}, Waiter.run, .{&waiter});
        waiter.untilWaiting();
        @call(.auto, end, args);
        thread.join();
        try std.testing.expect(waiter.taken == .closed);
    }
}
