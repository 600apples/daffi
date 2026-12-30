const std = @import("std");
const mem = std.mem;
const handlers = @import("../handlers.zig");
const serde = @import("../serde.zig");
const network = @import("../network.zig");
const fmtNetAddr = @import("../network/connection.zig").fmtNetAddr;
const store = @import("../store.zig");
const Allocator = mem.Allocator;
const ArenaAllocator = std.heap.ArenaAllocator;
const Message = serde.Message;
const RawMessage = serde.RawMessage;
const Handshake = serde.Handshake;
const Event = serde.Event;
const MessageFlag = serde.MessageFlag;
const ConnectionType = network.ConnectionType;
const Connection = network.Connection;
const MessagePool = serde.MessagePool;
const MessageHandler = handlers.MessageHandler;
const ClientMessageStore = store.ClientMessageStore;
const ChannelsMapper = store.ChannelsMapper;
const TasksQueue = store.TasksQueue;
const ReplyRoutes = store.ReplyRoutes;
const misc = @import("../misc.zig");
const runtime = @import("../runtime.zig");
const Mutex = misc.Mutex;

// Scoped loggers — each handler module gets a distinctive scope so log lines
// show e.g. "| native[router] |" or "| native[client] |".
const log_service = std.log.scoped(.service);
const log_router  = std.log.scoped(.router);
const log_client  = std.log.scoped(.client);

pub const HandlerMode = enum {
    Service,
    Router,
};

fn RoundRobinIterator(comptime T: type) type {
    return struct {
        position: usize = 0,
        counter: usize = 0,

        fn next(self: *@This(), data: []const T) ?T {
            const data_len = data.len;
            if (data_len == 0) return null;
            while (self.counter < data_len) {
                // round-robin task cycle. start from end position of previous call.
                self.counter += 1;
                self.position = @rem(self.position + 1, data_len);
                return data[self.position];
            }
            return null;
        }

        fn reset(self: *@This()) void {
            self.counter = 0;
        }
    };
}

/// Send an ERROR reply for `request` back over `conn`.  Best effort: if it
/// fails as well the requester times out.
fn replyError(comptime log: type, allocator: Allocator, conn: anytype, request: *Message, name: []const u8, text: []const u8) void {
    if (comptime misc.is_wasm) return;
    const reply = serde.createErrorReply(allocator, request, name, text) catch |err| {
        log.warn("cannot build error reply: {}", .{err});
        return;
    };
    defer allocator.free(reply.data);
    conn.write(reply.data) catch |err| log.debug("error reply not delivered: {}", .{err});
}

const overload_text_len = 256;

fn overloadText(buf: *[overload_text_len]u8, request: *Message) []const u8 {
    return std.fmt.bufPrint(buf, "the service '{s}' has too many pending requests", .{TasksQueue.serviceOf(request)}) catch
        "the service has too many pending requests";
}

/// A browser can open a WebSocket to any local server from any page, so a
/// PICKLE payload from a WebSocket peer is never passed on: unpickling it
/// would run code chosen by that page.
fn isPickleFromWeb(conn: anytype, message: *Message) bool {
    return conn.is_websocket and message.getDecoder() == .PICKLE;
}

const PICKLE_FROM_WEB = "PICKLE is not accepted from WebSocket peers";

const UNKNOWN_SENDER = "a request must come from the peer that handshook under its sender name";
const NO_RECEIVER = "no connected peer with that name exposes the requested callback";
const UNAUTHORIZED = "Unauthorized: wrong or missing auth_token";

/// uuid 0 is never issued, and a reply carries its request's uuid, so a
/// request with uuid 0 could not be answered.
fn hasNoUuid(comptime log: type, message: *Message) bool {
    if (message.getUuid() != 0) return false;
    log.warn("dropping {s} with uuid 0", .{@tagName(message.getFlag())});
    return true;
}

const CommonHandlers = struct {
    pub fn onEmpty(ctx: *anyopaque, message: *Message) !void {
        _ = ctx;
        // return error.NoHandler;
        std.log.scoped(.handler).warn("no handler for message uuid={}", .{message.getUuid()});
    }
};

pub fn ServerHandler(comptime HandlerConnectionT: ConnectionType) type {

    // Service/Router handlers
    return union(HandlerMode) {
        Service: ServiceHandler,
        Router: RouterHandler,

        const HandlerUnion = @This();
        pub const ConnectionT = Connection(HandlerConnectionT);
        const ChannelsMapperT = ChannelsMapper(ConnectionT);
        const ReplyRoutesT = ReplyRoutes(ConnectionT);

        /// `auth_token`, when given, is copied; a peer's handshake must carry
        /// it.
        pub fn init(mode: HandlerMode, allocator: Allocator, app_name: []const u8, auth_token: ?[]const u8) !*HandlerUnion {
            const self = try allocator.create(HandlerUnion);
            errdefer allocator.destroy(self);
            const token = if (auth_token) |t| try allocator.dupe(u8, t) else null;
            errdefer if (token) |t| allocator.free(t);
            return switch (mode) {
                .Service => blk: {
                    self.* = .{ .Service = .{ .allocator = allocator, .chan_mapper = try ChannelsMapperT.init(allocator), .tasks_queue = .{}, .routes = .init(allocator), .app_name = app_name, .auth_token = token } };
                    break :blk self;
                },
                .Router => blk: {
                    self.* = .{ .Router = .{ .allocator = allocator, .chan_mapper = try ChannelsMapperT.init(allocator), .routes = .init(allocator), .app_name = app_name, .auth_token = token } };
                    break :blk self;
                },
            };
        }

        pub fn deinit(self: *HandlerUnion) void {
            const allocator = switch (self.*) {
                .Service => |*s| blk: {
                    s.tasks_queue.deinit();
                    s.routes.deinit();
                    s.chan_mapper.deinit();
                    if (s.methods) |m| s.allocator.free(m);
                    if (s.auth_token) |t| s.allocator.free(t);
                    break :blk s.allocator;
                },
                .Router => |*r| blk: {
                    r.routes.deinit();
                    r.chan_mapper.deinit();
                    if (r.auth_token) |t| r.allocator.free(t);
                    break :blk r.allocator;
                },
            };
            allocator.destroy(self);
        }

        /// Answer a handshake that lacks the server's `auth_token` with a
        /// rejection and close the connection.  Call without the handler
        /// mutex: the write may stall.
        fn refuseUnauthorized(comptime log: anytype, allocator: Allocator, conn: *ConnectionT, message: *Message, comptime node_type: []const u8) !void {
            log.warn("refusing handshake from '{s}': wrong or missing auth_token", .{message.getTransmitter()});
            var rejection = try Handshake.createRejection(allocator, node_type, UNAUTHORIZED);
            try message.setData(try rejection.toJson(allocator));
            message.sendTo(conn) catch {};
            conn.close();
        }

        /// Whether `name` is registered to `conn`, i.e. `conn` handshook
        /// under it.
        fn sentBy(chan_mapper: *ChannelsMapperT, conn: *ConnectionT, name: []const u8) bool {
            const chan = chan_mapper.getChannel(name) catch return false;
            return chan.conn == conn;
        }

        const ServiceHandler = struct {
            chan_mapper: *ChannelsMapperT,
            tasks_queue: TasksQueue,
            /// Who gets the reply to each request still being served.
            routes: ReplyRoutesT,
            allocator: Allocator,
            app_name: []const u8,
            /// Owned.  When set, handshakes must carry it.
            auth_token: ?[]const u8 = null,
            methods: ?[]const u8 = null, // comma separated list of service methods
            task_cycle_position: usize = 0,
            mutex: Mutex = .{},
            chan_iterator: RoundRobinIterator(ChannelsMapperT.Channel) = .{},

            const Self = @This();
            pub const ParentConnT = ConnectionT;
            const MessageHandlerT = MessageHandler(Self);

            fn wakeupFn(self: *Self) void {
                self.tasks_queue.triggerWakeup();
            }

            pub fn handler(self: *const Self) MessageHandlerT {
                return .{
                    .ptr = @constCast(self),
                    .handlers_mapping = MessageHandlerT.createMapping(.{ .HANDSHAKE = onHandshake, .REQUEST = onRequest }),
                    .error_handler = errorHandler,
                    .disconnection_handler = diconnectionHandler,
                    .wakeup_fn = wakeupFn,
                };
            }

            /// `onHandshake` reads the list under `mutex`, so it is replaced
            /// under it too.
            pub fn setServiceMethods(self: *Self, methods: []const u8) !void {
                const copy = try self.allocator.dupe(u8, methods);
                self.mutex.lock();
                const old = self.methods;
                self.methods = copy;
                self.mutex.unlock();
                if (old) |m| self.allocator.free(m);
            }

            fn sendToConnection(_: *Self, comptime MessageT: type, conn: *ParentConnT, message: *MessageT) !void {
                message.sendTo(conn) catch |err| {
                    switch (err) {
                        error.NotOpenForWriting, error.BrokenPipe, error.WriteError => {},
                        else => {
                            if (conn.getAddr()) |addr| {
                                log_service.warn("failed to send message to {f}: {any}", .{ fmtNetAddr(addr), err });
                            } else {
                                log_service.warn("failed to send message (connection already closed): {any}", .{err});
                            }
                        },
                    }
                };
            }

            // ----------------------------- SERVICE HANDLERS -----------------------------
            fn onHandshake(self: *Self, conn: *ParentConnT, message: *Message, _: *bool) !void {
                // The mutex only protects channel-map bookkeeping.  Socket writes
                // (which can block on a slow peer) happen after it is released.
                self.mutex.lock();
                var locked = true;
                defer if (locked) self.mutex.unlock();
                var arena = ArenaAllocator.init(self.allocator);
                defer arena.deinit();
                var allocator = arena.allocator();
                var client_hs = Handshake.fromJson(allocator, message.getData()) catch |err| {
                    log_service.err("handshake parse error: {s}", .{@errorName(err)});
                    try message.writeErrorMessage("failed to parse handshake message: {s}", .{@errorName(err)});
                    try self.sendToConnection(Message, conn, message);
                    return;
                };
                defer client_hs.deinit();
                if (!Handshake.tokenMatches(self.auth_token, client_hs.value.meta.token)) {
                    self.mutex.unlock();
                    locked = false;
                    return refuseUnauthorized(log_service, allocator, conn, message, "service");
                }
                const connection_name = try allocator.dupe(u8, message.getTransmitter());

                // Last-connection-wins: if a slot for this name already exists
                // (stale zombie from an abrupt network cut or process kill that
                // never sent a TCP FIN), evict it and accept the new peer.
                // The evicted connection is closed AFTER we release the channel
                // map entry so that its reader thread's diconnectionHandler call
                // finds no channel and returns cleanly.
                //
                // An "evicted" EVENT is pushed to tasks_queue so the service's
                // Python handlers can react before the "connected" event fires.
                var stale_conn: ?*ParentConnT = null; // owned reference
                defer if (stale_conn) |sc| sc.release();
                var evict_event: ?*Message = null; // freed below unless handed to the queue
                defer if (evict_event) |ev| ev.deinit();
                if (self.chan_mapper.evictChannel(connection_name, conn)) |sc| {
                    stale_conn = sc;
                    log_service.warn("evicting stale slot for '{s}' — new connection takes over", .{connection_name});
                    evict_event = try serde.createEventMessage(self.allocator, 0, connection_name, "evicted");
                }
                // A handshake re-sent on the same connection is no new peer.
                const rejoined = self.chan_mapper.connOf(connection_name) == conn;
                _ = try self.chan_mapper.getOrCreateChannel(conn, connection_name);
                const methods = self.methods orelse serde.PLACEHOLDER;

                var service_hs = try Handshake.create(allocator, &[_]Handshake.MemberData{.{ .name = self.app_name, .methods = methods }}, "service");
                const data = try service_hs.toJson(allocator);
                try message.setData(data);

                // Event message for the service itself.
                const event_message: ?*Message = if (rejoined) null else try serde.createEventMessage(self.allocator, 0, connection_name, "connected");
                var event_pushed = false;
                defer if (!event_pushed) if (event_message) |ev| ev.deinit();

                self.mutex.unlock();
                locked = false;

                // Reply only to the client that just connected, and before the
                // stale peer is told: that write may stall on a dead socket.
                // Writing to every older client as well made connect number N
                // do N socket writes, so a few thousand clients never finished.
                try self.sendToConnection(Message, conn, message);
                if (stale_conn) |sc| {
                    // Use the event BEFORE handing it to the queue: once pushed,
                    // Python may dequeue and free it at any moment.
                    try self.sendToConnection(Message, sc, evict_event.?);
                    sc.close();
                    if (self.pushEvent(evict_event.?, connection_name)) evict_event = null;
                }
                if (event_message) |ev| event_pushed = self.pushEvent(ev, connection_name);
            }

            /// Queue a lifecycle event for Python; false (the caller keeps
            /// it) when too many are already waiting.
            fn pushEvent(self: *Self, event: *Message, member: []const u8) bool {
                if (self.tasks_queue.tryPushEvent(event)) return true;
                log_service.warn("event queue full ({d} pending), dropping an event for '{s}'", .{ TasksQueue.max_pending_events, member });
                return false;
            }

            fn onRequest(self: *Self, conn: *ParentConnT, message: *Message, consumed: *bool) !void {
                // No handler mutex: the queue has its own, and taking
                // ``self.mutex`` serialised every client reader thread.
                // Once pushed, Python may free the message at any moment.
                if (hasNoUuid(log_service, message)) return;
                if (isPickleFromWeb(conn, message)) {
                    log_service.warn("refusing PICKLE request uuid={d} from a WebSocket peer", .{message.getUuid()});
                    if (message.getReturnResult()) replyError(log_service, self.allocator, conn, message, "SerdeNotAllowed", PICKLE_FROM_WEB);
                    return;
                }
                const wants_reply = message.getReturnResult();
                const uuid = message.getUuid();
                // Callbacks run for peers that handshook, under the name
                // they handshook with.
                if (!sentBy(self.chan_mapper, conn, message.getTransmitter())) {
                    log_service.warn("refusing request uuid={d} from a peer not registered as '{s}'", .{ uuid, message.getTransmitter() });
                    if (wants_reply) replyError(log_service, self.allocator, conn, message, "UnknownSender", UNKNOWN_SENDER);
                    return;
                }
                var text: [overload_text_len]u8 = undefined;
                const id = if (wants_reply) self.routes.add(conn, uuid, null) catch {
                    replyError(log_service, self.allocator, conn, message, "ServiceOverloaded", overloadText(&text, message));
                    return;
                } else uuid;
                message.setUuid(id);
                if (self.tasks_queue.tryPushRequest(message)) {
                    consumed.* = true;
                    return;
                }
                log_service.warn("task queue full, refusing request uuid={d} for {s}", .{ uuid, message.getFuncName() });
                message.setUuid(uuid);
                if (wants_reply) {
                    self.routes.remove(null, id);
                    replyError(log_service, self.allocator, conn, message, "ServiceOverloaded", overloadText(&text, message));
                }
            }

            // ---------------------- SERVICE CONNECTION LIFECYCLE ------------------------
            fn diconnectionHandler(self: *Self, conn: *ParentConnT) !void {
                self.routes.dropConnection(conn);
                self.mutex.lock();
                defer self.mutex.unlock();
                // Destroy first so an OOM building the event cannot leave a
                // retain() on a connection that is about to be freed.
                while (self.chan_mapper.removeOneByConnection(conn, self.allocator)) |removed| {
                    const name = removed.name orelse continue;
                    defer self.allocator.free(name);
                    const event_message = serde.createEventMessage(self.allocator, 0, name, "disconnected") catch continue;
                    if (!self.pushEvent(event_message, name)) event_message.deinit();
                }
            }

            fn errorHandler(_: *Self, conn: *ParentConnT, err: anyerror) !void {
                switch (err) {
                    error.EOF => {},
                    error.IncompleteMessage => {
                        const addr = conn.getAddr();
                        log_service.debug("incomplete message from {?}", .{addr});
                    },
                    else => log_service.debug("failed to receive message: {}", .{err}),
                }
            }

            // error_handler / disconnection_handler keep their original signatures
            // (they are not part of handlers_mapping and don't receive *bool).
        };

        const RouterHandler = struct {
            chan_mapper: *ChannelsMapperT,
            /// Who asked, and who must answer, each forwarded request.
            routes: ReplyRoutesT,
            app_name: []const u8,
            /// Owned.  When set, handshakes must carry it.
            auth_token: ?[]const u8 = null,
            allocator: Allocator,
            mutex: Mutex = .{},
            /// Last generation handed out (see `ChannelsMapper.Channel`);
            /// guarded by `mutex`.
            generation: u16 = 0,

            const Self = @This();
            pub const ParentConnT = ConnectionT;
            const MessageHandlerT = MessageHandler(Self);
            fn wakeupFn(_: *Self) void {}

            fn nextGeneration(self: *Self) u16 {
                self.generation +%= 1;
                if (self.generation == 0) self.generation = 1;
                return self.generation;
            }

            pub fn handler(self: *const Self) MessageHandlerT {
                return .{
                    .ptr = @constCast(self),
                    .handlers_mapping = MessageHandlerT.createMapping(.{ .HANDSHAKE = onHandshake, .REQUEST = onRequest, .RESPONSE = onResponse, .ERROR = onResponse }),
                    .error_handler = errorHandler,
                    .disconnection_handler = diconnectionHandler,
                    .wakeup_fn = wakeupFn,
                };
            }

            const Route = struct {
                /// Retained; the caller releases it.
                target: ?*ParentConnT,
                /// The sender handshook under the name it sends as.
                sender_known: bool,
            };

            /// Where a request goes, in one pass under the mapper's lock
            /// only: channels and their method sets change under it too
            /// (`ChannelsMapper.upsert` swaps a set in whole), so routing does
            /// not wait for `self.mutex`.
            fn lookupRoute(self: *Self, conn: *ParentConnT, message: *Message) Route {
                self.chan_mapper.mutex.lock();
                defer self.chan_mapper.mutex.unlock();
                const channels = &self.chan_mapper.channels;
                const target: ?*ParentConnT = if (channels.getPtr(message.getReceiver())) |chan|
                    (if (chan.containsMethod(message.getFuncName())) chan.conn else null)
                else
                    null;
                if (target) |t| t.retain();
                const sender = channels.getPtr(message.getTransmitter());
                return .{ .target = target, .sender_known = sender != null and sender.?.conn == conn };
            }

            fn sendToConnection(_: *Self, comptime MessageT: type, conn: *ParentConnT, message: *MessageT) !void {
                message.sendTo(conn) catch |err| {
                    switch (err) {
                        error.NotOpenForWriting, error.BrokenPipe, error.WriteError => {},
                        else => {
                            if (conn.getAddr()) |addr| {
                                log_router.warn("failed to send message to {f}: {any}", .{ fmtNetAddr(addr), err });
                            } else {
                                log_router.warn("failed to send message (connection already closed): {any}", .{err});
                            }
                        },
                    }
                };
            }

            // ----------------------------- ROUTER HANDLERS -----------------------------
            fn onHandshake(self: *Self, conn: *ParentConnT, message: *Message, _: *bool) !void {
                self.mutex.lock();
                // Unlock on every exit while still holding the mutex. Cleared to
                // false after the intentional unlock before the broadcast section.
                var locked = true;
                defer if (locked) self.mutex.unlock();

                var arena = ArenaAllocator.init(self.allocator);
                defer arena.deinit();
                var alloc = arena.allocator();
                const connection_name = try alloc.dupe(u8, message.getTransmitter()); // for event
                const client_hs = Handshake.fromJson(alloc, message.getData()) catch |err| {
                    log_router.err("handshake parse error from {s}: {s}", .{ connection_name, @errorName(err) });
                    try message.writeErrorMessage("failed to parse handshake message: {s}", .{@errorName(err)});
                    try self.sendToConnection(Message, conn, message);
                    return;
                };
                // Before any eviction: a peer without the token must not
                // take over anyone's name.
                if (!Handshake.tokenMatches(self.auth_token, client_hs.value.meta.token)) {
                    self.mutex.unlock();
                    locked = false;
                    return refuseUnauthorized(log_router, alloc, conn, message, "router");
                }
                // Evict stale slots (last-connection-wins).  Only the bookkeeping
                // happens under the mutex; the "evicted" notifications and the
                // close are done after it is released (see below).
                const Evicted = struct { name: []const u8, conn: *ParentConnT };
                var evicted: std.ArrayList(Evicted) = .empty;
                defer {
                    for (evicted.items) |e| e.conn.release();
                    evicted.deinit(self.allocator);
                }
                for (client_hs.value.members) |mb| {
                    if (!std.mem.eql(u8, mb.name, connection_name)) {
                        log_router.warn("ignoring extra handshake name '{s}' (connection is '{s}')", .{ mb.name, connection_name });
                        continue;
                    }
                    if (self.chan_mapper.evictChannel(mb.name, conn)) |stale_conn| {
                        log_router.warn("evicting stale slot for '{s}' — new connection takes over", .{mb.name});
                        evicted.append(self.allocator, .{ .name = try alloc.dupe(u8, mb.name), .conn = stale_conn }) catch |err| {
                            stale_conn.release();
                            return err;
                        };
                    }
                }
                // A peer re-sending its handshake on the connection it
                // registered on (to advertise callbacks added since) keeps its
                // generation, and nobody is told it connected again.
                const rejoined = self.chan_mapper.connOf(connection_name) == conn;
                for (client_hs.value.members) |mb| {
                    if (!std.mem.eql(u8, mb.name, connection_name)) continue;
                    const generation: ?u16 = if (self.chan_mapper.connOf(mb.name) == conn) null else self.nextGeneration();
                    _ = try self.chan_mapper.upsert(conn, mb.name, mb.methods, generation);
                }
                const all_chans = self.chan_mapper.allChannels();
                var memberdata = try alloc.alloc(Handshake.MemberData, all_chans.len);
                for (all_chans, 0..) |*c, idx| {
                    memberdata[idx] = .{ .name = c.connection_name, .methods = try c.joinedMethods(alloc, serde.UNIT_SEPARATOR), .generation = c.generation };
                }
                var router_hs = try Handshake.create(alloc, memberdata, "router");
                const hs_data = try router_hs.toJson(alloc);
                try message.setData(hs_data);

                // Build broadcast messages while holding mutex so channel state
                // is consistent with what we captured above.
                var mini_broadcast: ?*Message = null;
                // `connection_name` is the transmitter from the message metadata, while
                // channels are registered under the names in the JSON body; a peer
                // is free to make those differ, so the lookup can legitimately miss.
                const new_chan = self.chan_mapper.channels.getPtr(connection_name);
                const new_generation: u16 = if (new_chan) |c| c.generation else 0;
                if (new_chan != null and new_chan.?.methods.hash_map.count() > 0) {
                    const new_member_methods = try new_chan.?.joinedMethods(alloc, serde.UNIT_SEPARATOR);
                    var mini_memberdata = try alloc.alloc(Handshake.MemberData, 1);
                    mini_memberdata[0] = .{ .name = connection_name, .methods = new_member_methods, .generation = new_generation };
                    mini_broadcast = try serde.createHandshakeMessage(self.allocator, mini_memberdata, 0, "router");
                }
                defer if (mini_broadcast) |mb| mb.deinit();

                // An event's uuid carries the generation of the registration
                // it is about (0: unknown); older clients ignore it.
                const connected_event: ?*Message = if (rejoined) null else try serde.createEventMessage(self.allocator, new_generation, connection_name, "connected");
                defer if (connected_event) |ev| ev.deinit();

                // Collect broadcast targets with retain() so their connections
                // stay alive after we release self.mutex.  Size grows with the
                // number of peers — no fixed cap / silent skip.
                var bcast_conns: std.ArrayList(*ParentConnT) = .empty;
                defer {
                    for (bcast_conns.items) |c| c.release();
                    bcast_conns.deinit(self.allocator);
                }
                for (self.chan_mapper.channels.values()) |c| {
                    if (std.mem.eql(u8, connection_name, c.connection_name)) continue;
                    c.conn.retain();
                    bcast_conns.append(self.allocator, c.conn) catch |err| {
                        c.conn.release();
                        return err;
                    };
                }

                // The member list goes out after the mutex is released, so a
                // slow new peer cannot stall the router.  Its write side is
                // taken first: a concurrent handshake that already sees this
                // peer queues its broadcast behind the list instead of
                // overtaking it (the list rebuilds the peer's routing table).
                // Never wait for it under the mutex, though: a peer that
                // handshakes again while a write to it is stalled would hold
                // up all routing.  Only in that case can a broadcast overtake
                // the list.  On an event loop writes never wait, so the
                // list is simply queued before the mutex is released.
                const list_sent = if (runtime.onLoopThread()) blk: {
                    const sent = conn.write(message.data);
                    self.mutex.unlock();
                    locked = false;
                    break :blk sent;
                } else blk: {
                    const held = conn.tryLockWrites();
                    self.mutex.unlock();
                    locked = false;
                    if (!held) conn.lockWrites();
                    defer conn.unlockWrites();
                    break :blk conn.writeHeld(message.data);
                };
                list_sent catch |err| log_router.debug("member list not delivered to {s}: {}", .{ connection_name, err });

                // 0. Tell everyone (and the evicted peer itself) that stale slots
                //    were taken over, then drop the stale sockets.
                for (evicted.items) |e| {
                    var evicted_event = serde.createEventMessage(self.allocator, 0, e.name, "evicted") catch continue;
                    defer evicted_event.deinit();
                    for (bcast_conns.items) |c| self.sendToConnection(Message, c, evicted_event) catch {};
                    self.sendToConnection(Message, e.conn, evicted_event) catch {};
                    e.conn.close();
                }

                // 1. Mini-HANDSHAKE so receiving clients update their routing tables.
                if (mini_broadcast) |mb| {
                    for (bcast_conns.items) |c|
                        self.sendToConnection(Message, c, mb) catch {};
                }
                // 2. "connected" EVENT drives @on_event("connected") handlers.
                if (connected_event) |ev| {
                    for (bcast_conns.items) |c|
                        self.sendToConnection(Message, c, ev) catch {};
                }
            }

            fn onRequest(self: *Self, conn: *ParentConnT, message: *Message, _: *bool) !void {
                log_router.debug("onRequest func={s} receiver={s}", .{ message.getFuncName(), message.getReceiver() });
                if (hasNoUuid(log_router, message)) return;
                if (isPickleFromWeb(conn, message)) {
                    log_router.warn("refusing PICKLE request uuid={d} from a WebSocket peer", .{message.getUuid()});
                    if (message.getReturnResult()) replyError(log_router, self.allocator, conn, message, "SerdeNotAllowed", PICKLE_FROM_WEB);
                    return;
                }
                const route = self.lookupRoute(conn, message);
                const target = route.target orelse {
                    log_router.debug("no route for request to: {s}", .{message.getReceiver()});
                    if (message.getReturnResult()) replyError(log_router, self.allocator, conn, message, "ReceiverNotFound", NO_RECEIVER);
                    return;
                };
                defer target.release();
                const wants_reply = message.getReturnResult();
                const uuid = message.getUuid();
                // The receiver sees the sender's name: it must be the one
                // the sender handshook with.
                if (!route.sender_known) {
                    log_router.warn("refusing request uuid={d} from a peer not registered as '{s}'", .{ uuid, message.getTransmitter() });
                    if (wants_reply) replyError(log_router, self.allocator, conn, message, "UnknownSender", UNKNOWN_SENDER);
                    return;
                }
                const id = if (wants_reply) self.routes.add(conn, uuid, target) catch |err| {
                    switch (err) {
                        // It disconnected after the lookup.
                        error.ResponderGone => replyError(log_router, self.allocator, conn, message, "ReceiverNotFound", NO_RECEIVER),
                        else => replyError(log_router, self.allocator, conn, message, "RouterOverloaded", "the router has too many requests in flight"),
                    }
                    return;
                } else uuid;
                message.setUuid(id);
                target.write(message.data) catch |err| {
                    log_router.debug("onRequest: send to {s} failed: {}", .{ message.getReceiver(), err });
                    message.setUuid(uuid);
                    if (wants_reply) {
                        self.routes.remove(target, id);
                        replyError(log_router, self.allocator, conn, message, "DeliveryFailed", "the router could not forward the request to its receiver");
                    }
                };
            }

            fn onResponse(self: *Self, conn: *ParentConnT, message: *Message, _: *bool) !void {
                log_router.debug("onResponse receiver={s} uuid={}", .{ message.getReceiver(), message.getUuid() });
                if (isPickleFromWeb(conn, message)) {
                    log_router.warn("dropping PICKLE response uuid={d} from a WebSocket peer", .{message.getUuid()});
                    return;
                }
                // Only the peer the request went to may answer it, and the
                // answer goes to the connection that asked.
                const reply = self.routes.take(conn, message.getUuid()) orelse {
                    log_router.debug("dropping response uuid={d} for '{s}': no such request in flight to this peer", .{ message.getUuid(), message.getReceiver() });
                    return;
                };
                defer reply.requester.release();
                message.setUuid(reply.uuid);
                self.sendToConnection(Message, reply.requester, message) catch |err|
                    log_router.debug("onResponse: send to {s} failed: {}", .{ message.getReceiver(), err });
            }

            // --------------------- ROUTER CONNECTION LIFECYCLE ----------------------
            fn diconnectionHandler(self: *Self, conn: *ParentConnT) !void {
                // From here on `routes.add` refuses `conn` as a responder, so
                // a request routed to it concurrently gets an error reply
                // instead of a route that outlives the drop below.
                conn.suspended.store(true, .release);
                self.routes.dropConnection(conn);
                self.mutex.lock();
                var locked = true;
                defer if (locked) self.mutex.unlock();
                var arena = ArenaAllocator.init(self.allocator);
                defer arena.deinit();
                const allocator = arena.allocator();

                // A client registers one channel per member it announced.
                const Departed = struct { name: []const u8, generation: u16 };
                var departed: std.ArrayList(Departed) = .empty;
                while (self.chan_mapper.removeOneByConnection(conn, allocator)) |removed| {
                    const name = removed.name orelse continue;
                    departed.append(allocator, .{ .name = name, .generation = removed.generation }) catch continue;
                }
                if (departed.items.len == 0) return;

                // Send a "disconnected" EVENT to every remaining client.
                //
                // The "disconnected" EVENT is the sole mechanism for removing a
                // departed peer: the client-side ``onEvent`` handler calls
                // ``destroyChannelByName`` in Zig (updating the chan_mapper
                // atomically) and then pushes the event to the Python task queue
                // so ``@on_event("disconnected")`` handlers are notified.  (A full
                // HANDSHAKE rebuild here would be O(N^2) traffic per disconnect and
                // would overwrite live chan_mapper state.)
                //
                // Targets are snapshotted with references and written to after the
                // mutex is released, so one slow peer cannot stall the router.
                // The departed name may meanwhile register again and its
                // "connected" overtake this event; the event's generation lets
                // clients tell it is about the older registration.
                var targets: std.ArrayList(*ParentConnT) = .empty;
                defer {
                    for (targets.items) |t| t.release();
                    targets.deinit(self.allocator);
                }
                for (self.chan_mapper.channels.values()) |c| {
                    try targets.ensureUnusedCapacity(self.allocator, 1);
                    c.conn.retain();
                    targets.appendAssumeCapacity(c.conn);
                }
                self.mutex.unlock();
                locked = false;
                for (departed.items) |d| {
                    var event_message = serde.createEventMessage(self.allocator, d.generation, d.name, "disconnected") catch continue;
                    defer event_message.deinit();
                    for (targets.items) |t| self.sendToConnection(Message, t, event_message) catch {};
                }
            }

            fn errorHandler(_: *Self, conn: *ParentConnT, err: anyerror) !void {
                switch (err) {
                    error.EOF => {},
                    error.IncompleteMessage => {
                        const addr = conn.getAddr();
                        log_router.debug("incomplete message from {?}", .{addr});
                    },
                    else => log_router.debug("failed to receive message: {}", .{err}),
                }
            }
        };
    };
}

// error_handler / disconnection_handler keep their original signatures — they
// are stored in separate function-pointer fields (not in handlers_mapping) and
// are called with their own wrappers (handleErr / handleDisconnect), so they
// do not need the consumed: *bool parameter.

// Client handlers

pub const ClientHandler = struct {
    msg_store: ClientMessageStore,
    tasks_queue: TasksQueue,
    chan_mapper: *ChannelsMapperT,
    app_name: []const u8,
    /// Owned.  Sent in every handshake.
    auth_token: ?[]const u8 = null,
    methods: ?[]const u8 = null, // comma separated list of service methods
    allocator: Allocator,
    mutex: Mutex = .{},
    chan_iterator: RoundRobinIterator(ChannelsMapperT.Channel) = .{},
    /// Set by the handlers for the message being dispatched; `wakeupFn`
    /// signals only the descriptor that has something new.  Only the one
    /// receiver of this client touches them.
    task_pushed: bool = false,
    response_parked: bool = false,
    /// The server announced that a newer connection took this client's name.
    evicted: std.atomic.Value(bool) = .init(false),
    /// Newest generation seen per member name, also for members without a
    /// channel (a peer without callbacks joins with no member broadcast).
    /// Guarded by `mutex`.
    member_generations: std.StringHashMapUnmanaged(u16) = .empty,

    const Self = @This();
    pub const ParentConnT = Connection(.ClientConnectionType);
    const MessageHandlerT = MessageHandler(Self);
    const ChannelsMapperT = ChannelsMapper(ParentConnT);

    pub fn init(allocator: Allocator, app_name: []const u8, auth_token: ?[]const u8) !*ClientHandler {
        const self = try allocator.create(ClientHandler);
        errdefer allocator.destroy(self);
        const chan_mapper = try ChannelsMapperT.init(allocator);
        errdefer chan_mapper.deinit();
        const name = try allocator.dupe(u8, app_name);
        errdefer allocator.free(name);
        const token = if (auth_token) |t| try allocator.dupe(u8, t) else null;
        self.* = .{ .chan_mapper = chan_mapper, .tasks_queue = .{}, .allocator = allocator, .msg_store = ClientMessageStore.init(allocator), .app_name = name, .auth_token = token };
        return self;
    }

    pub fn deinit(self: *ClientHandler) void {
        self.tasks_queue.deinit();
        self.chan_mapper.deinit();
        self.forgetMemberGenerations();
        self.member_generations.deinit(self.allocator);
        self.msg_store.deinit();
        if (self.methods) |m| self.allocator.free(m);
        if (self.auth_token) |t| self.allocator.free(t);
        self.allocator.free(self.app_name);
        self.allocator.destroy(self);
    }

    /// Runs after the dispatcher is done with the message: once Python
    /// wakes it may pop and free it.
    fn wakeupFn(self: *Self) void {
        if (self.task_pushed) {
            self.task_pushed = false;
            self.tasks_queue.triggerWakeup();
        }
        if (self.response_parked) {
            self.response_parked = false;
            self.msg_store.triggerWakeup();
        }
    }

    fn storeResponse(self: *Self, message: *Message, consumed: *bool) void {
        const placed = self.msg_store.insert(message) catch |err| {
            switch (err) {
                // The caller timed out and gave up on this uuid: expected.
                error.Expired => log_client.debug("dropping late response for uuid={}", .{message.getUuid()}),
                else => log_client.warn("dropping response for uuid={}: {}", .{ message.getUuid(), err }),
            }
            return;
        };
        consumed.* = true;
        if (placed == .parked) self.response_parked = true;
    }

    pub fn handler(self: *const Self) MessageHandlerT {
        return .{
            .ptr = @constCast(self),
            // EVENTS are routed to onEvent (not onRequest) so that:
            // * "disconnected" events update the Zig chan_mapper inline (via
            //   destroyChannelByName) before the message is pushed to the task
            //   queue for Python @on_event handlers.
            // * "connected" and all other events are pushed to the task queue so
            //   Python @on_event handlers are notified.
            .handlers_mapping = MessageHandlerT.createMapping(.{ .HANDSHAKE = onHandshake, .REQUEST = onRequest, .EVENTS = onEvent, .RESPONSE = onResponse, .ERROR = onResponse }),
            .error_handler = errorHandler,
            .disconnection_handler = diconnectionHandler,
            .wakeup_fn = wakeupFn,
        };
    }

    /// Resolve the target peer for *method* and return a newly-allocated,
    /// caller-owned copy of that peer's connection_name.
    ///
    /// Why a copy?  Callers propagate the returned slice through several
    /// layers (``msgpool.sendMessage``, the ``MessageIdentifier`` return
    /// chain, and finally ``Py_BuildValue("...s#...")`` at the CFFI boundary)
    /// *after* the resolution step releases its locks.  If we returned a
    /// borrowed view into ``chan_mapper``'s storage, a concurrent handshake
    /// or "disconnected" event on the reader thread could free the underlying
    /// Channel before the caller is done — a classic use-after-free.  When
    /// the freed bytes happened to be reused by another allocation the bug
    /// surfaced as a random ``UnicodeDecodeError`` out of ``s#`` (or a
    /// ``TransmissionFailure`` wrapping it) in ``test_concurrent_mixed_callbacks``.
    ///
    /// Both lookups hold the ``ChannelsMapper`` mutex across lookup + dupe
    /// (``findReceiverDupe`` / ``findRoundRobinDupe``); method sets are only
    /// swapped under that mutex, so reading them there is safe.
    ///
    /// Caller must free the returned slice with ``self.allocator`` — see the
    /// ``defer`` in ``core/cffi/client.zig:sendMessageFromClient``.
    pub fn findReceiverForMethod(self: *Self, method: []const u8, receiver: ?[]const u8) ![]const u8 {
        // ``self.mutex`` makes the own-handshake rebuild (clear + refill)
        // look atomic to callers, and guards the round-robin cursor.
        // Lock ordering:  client_handler.mutex  →  chan_mapper.mutex.
        self.mutex.lock();
        defer self.mutex.unlock();
        if (receiver) |rec| {
            if (mem.eql(u8, rec, self.app_name)) return error.ReceiverNotFound;
            return self.chan_mapper.findReceiverDupe(self.allocator, rec, method) catch |err| switch (err) {
                error.ChannelNotFound => {
                    log_client.debug("no channel for receiver: {s}", .{rec});
                    return error.ReceiverNotFound;
                },
                else => return err,
            };
        }
        return self.chan_mapper.findRoundRobinDupe(self.allocator, method, self.app_name, &self.chan_iterator.position) catch |err| switch (err) {
            error.ChannelNotFound => error.ReceiverNotFound,
            else => err,
        };
    }

    pub fn setClientMethods(self: *Self, methods: []const u8) !void {
        const copy = try self.allocator.dupe(u8, methods);
        self.mutex.lock();
        const old = self.methods;
        self.methods = copy;
        self.mutex.unlock();
        if (old) |m| self.allocator.free(m);
    }

    // ----------------------------- CLIENT HANDLERS -----------------------------

    /// Dispatch a HANDSHAKE message received from the server.
    ///
    /// Two cases are handled differently:
    ///
    /// **Own handshake response** (``transmitter == self.app_name``):
    ///   The router/service acknowledged *this* client's initial connection.
    ///   We do a full rebuild — ``clearAllChannels`` then reconstruct — to get
    ///   a clean, authoritative member list, and then insert the response into
    ///   the message store so the Python side unblocks from ``_process_client_handshake``.
    ///
    /// **Broadcast from another peer joining** (``transmitter != self.app_name``):
    ///   Another client connected and the router broadcast the updated member
    ///   list to every connected peer.  We use an *add-only* update — new
    ///   members are added, existing ones are updated in-place — without calling
    ///   ``clearAllChannels``.  Peers that left are handled separately by the
    ///   "disconnected" EVENT message (see ``onEvent``).
    ///
    ///   Skipping ``clearAllChannels`` is critical for performance: with N
    ///   clients connected, every new connection triggers N broadcast HANDSHAKE
    ///   messages arriving simultaneously at N existing clients.  If each
    ///   client calls ``clearAllChannels`` (freeing N entries) and then rebuilds
    ///   (allocating N new entries), the global C allocator is hit with O(N²)
    ///   concurrent alloc/free operations whose internal mutex serialises them,
    ///   causing each subsequent connection to take proportionally longer
    ///   (client 196 → 3.4 s).  The add-only path avoids all per-entry allocs
    ///   for already-known members, reducing pressure to O(N) total for the new
    ///   entry only.
    pub fn onHandshake(self: *Self, conn: *ParentConnT, message: *Message, consumed: *bool) !void {
        self.mutex.lock();
        defer self.mutex.unlock();
        const is_own = std.mem.eql(u8, message.getTransmitter(), self.app_name);
        if (is_own) {
            // Full rebuild: clear then reconstruct from the authoritative list.
            // The member list is the whole cluster: no per-peer caps.
            var client_hs = Handshake.fromJsonReply(self.allocator, message.getData()) catch |err| {
                log_client.warn("failed to parse own handshake: {s}", .{@errorName(err)});
                self.storeHandshakeFailure(message, err);
                return;
            };
            defer client_hs.deinit();
            self.chan_mapper.clearAllChannels();
            self.forgetMemberGenerations();
            for (client_hs.value.members) |mb| {
                self.noteMemberGeneration(mb.name, mb.generation);
                _ = try self.chan_mapper.upsert(conn, mb.name, mb.methods, knownGeneration(mb.generation));
            }
            self.msg_store.setDirect(std.mem.eql(u8, client_hs.value.meta.type, "service"));
            self.storeResponse(message, consumed);
        } else {
            try self.mergeMembers(conn, message);
        }
    }

    fn knownGeneration(generation: u16) ?u16 {
        return if (generation == 0) null else generation;
    }

    /// Caller holds `self.mutex`.
    fn noteMemberGeneration(self: *Self, name: []const u8, generation: u16) void {
        if (generation == 0) return;
        const gop = self.member_generations.getOrPut(self.allocator, name) catch return;
        if (gop.found_existing) {
            if (!store.generationOlder(gop.value_ptr.*, generation)) return;
        } else {
            gop.key_ptr.* = self.allocator.dupe(u8, name) catch {
                _ = self.member_generations.remove(name);
                return;
            };
        }
        gop.value_ptr.* = generation;
    }

    /// Whether `generation` of `name` was since replaced by a newer
    /// registration.  If not, `name` is forgotten.  Caller holds `self.mutex`.
    fn departedIsStale(self: *Self, name: []const u8, generation: u16) bool {
        const known = self.member_generations.get(name) orelse return false;
        if (store.generationOlder(generation, known)) return true;
        const kv = self.member_generations.fetchRemove(name).?;
        self.allocator.free(kv.key);
        return false;
    }

    fn forgetMemberGenerations(self: *Self) void {
        var it = self.member_generations.keyIterator();
        while (it.next()) |key| self.allocator.free(key.*);
        self.member_generations.clearRetainingCapacity();
    }

    /// Add-only update from a broadcast: listed members are added or have
    /// their methods replaced, unless the entry is older than what we know.
    /// Caller holds `self.mutex`.
    fn mergeMembers(self: *Self, conn: *ParentConnT, message: *Message) !void {
        // Parse with an arena to avoid permanent allocations for member
        // strings we will not keep.
        var arena = ArenaAllocator.init(self.allocator);
        defer arena.deinit();
        const client_hs = Handshake.fromJsonReply(arena.allocator(), message.getData()) catch |err| {
            log_client.err("failed to parse broadcast handshake: {s}", .{@errorName(err)});
            return;
        };
        for (client_hs.value.members) |mb| {
            const method_count = if (mb.methods) |m| m.len else 0;
            log_client.debug("[{s}] broadcast handshake: member={s} methods={d}", .{ self.app_name, mb.name, method_count });
            if (self.member_generations.get(mb.name)) |known| {
                if (store.generationOlder(mb.generation, known)) continue;
            }
            self.noteMemberGeneration(mb.name, mb.generation);
            _ = try self.chan_mapper.upsert(conn, mb.name, mb.methods, knownGeneration(mb.generation));
        }
    }

    /// An own handshake reply that cannot be used still answers the caller
    /// waiting on it, with an ERROR, instead of leaving it to time out.
    /// (wasm hands the raw reply to JS itself.)
    fn storeHandshakeFailure(self: *Self, reply: *Message, err: anyerror) void {
        if (comptime misc.is_wasm) return;
        var buf: [128]u8 = undefined;
        const text = std.fmt.bufPrint(&buf, "failed to parse handshake reply: {s}", .{@errorName(err)}) catch "failed to parse handshake reply";
        var raw = serde.createErrorReply(self.allocator, reply, "DaffiError", text) catch return;
        const failure = Message.fromRawMessage(self.allocator, &raw) catch {
            self.allocator.free(raw.data);
            return;
        };
        var stored = false;
        self.storeResponse(failure, &stored);
        if (!stored) failure.deinit();
    }

    /// Add-only update of the chan_mapper from a broadcast HANDSHAKE message.
    /// Used by WASM targets (see wasm.zig); the CFFI path now uses the
    /// broadcast branch inside ``onHandshake`` directly.
    pub fn addMembersFromHandshake(self: *Self, conn: *ParentConnT, message: *Message) !void {
        self.mutex.lock();
        defer self.mutex.unlock();
        try self.mergeMembers(conn, message);
    }

    /// Handle an EVENTS message received from the router.
    ///
    /// **"connected"**: pushed to the task queue so Python ``on_member_added``
    ///   handlers fire.  The mini-HANDSHAKE broadcast (sent just before this EVENT
    ///   over the same TCP connection) already updated chan_mapper via the add-only
    ///   branch in ``onHandshake``, so routing is ready by the time Python wakes up.
    ///
    /// **"disconnected"**: removes the departed member from the Zig chan_mapper
    ///   immediately (so routing stops hitting the dead peer) and then pushes
    ///   the event to the task queue so Python ``on_member_removed`` handlers
    ///   are notified.  An event about an older registration than the one we
    ///   know (the peer reconnected and its "connected" overtook this event)
    ///   is dropped.
    ///
    /// The event's uuid is the generation of the registration it is about;
    /// 0 from routers that predate generations.
    pub fn onEvent(self: *Self, _: *ParentConnT, message: *Message, consumed: *bool) !void {
        var arena = ArenaAllocator.init(self.allocator);
        defer arena.deinit();
        const event = Event.fromJson(arena.allocator(), message.getData()) catch return;
        const generation = message.getUuid();

        log_client.debug("[{s}] event: type={s} member={s} generation={d}", .{ self.app_name, event.value.type, event.value.member, generation });

        if (std.mem.eql(u8, event.value.type, "disconnected")) {
            // Must hold client_handler.mutex while mutating chan_mapper so we
            // don't race with findReceiverForMethod / getAvailableMembersClientEntry
            // which iterate allChannels() under the same lock.
            self.mutex.lock();
            const removal: ChannelsMapperT.Removal = if (self.departedIsStale(event.value.member, generation))
                .stale
            else
                self.chan_mapper.destroyChannelByName(event.value.member, generation);
            self.mutex.unlock();
            if (removal == .stale) {
                log_client.debug("[{s}] ignoring 'disconnected' for an older registration of {s}", .{ self.app_name, event.value.member });
                return;
            }
        } else if (std.mem.eql(u8, event.value.type, "connected")) {
            self.mutex.lock();
            self.noteMemberGeneration(event.value.member, generation);
            self.chan_mapper.noteGeneration(event.value.member, generation);
            self.mutex.unlock();
        } else if (std.mem.eql(u8, event.value.type, "evicted") and std.mem.eql(u8, event.value.member, self.app_name)) {
            self.evicted.store(true, .release);
            self.tasks_queue.triggerEviction();
        }

        if (!self.tasks_queue.tryPushEvent(message)) {
            log_client.warn("[{s}] event queue full ({d} pending), dropping '{s}' event for {s}", .{ self.app_name, TasksQueue.max_pending_events, event.value.type, event.value.member });
            return;
        }
        consumed.* = true;
        self.task_pushed = true;
    }

    pub fn onRequest(self: *Self, conn: *ParentConnT, message: *Message, consumed: *bool) !void {
        if (hasNoUuid(log_client, message)) return;
        if (self.tasks_queue.tryPushRequest(message)) {
            consumed.* = true;
            self.task_pushed = true;
            return;
        }
        log_client.warn("[{s}] task queue full, refusing request uuid={d} for {s}", .{ self.app_name, message.getUuid(), message.getFuncName() });
        var text: [overload_text_len]u8 = undefined;
        if (message.getReturnResult()) replyError(log_client, self.allocator, conn, message, "ServiceOverloaded", overloadText(&text, message));
    }

    pub fn onResponse(self: *Self, _: *ParentConnT, message: *Message, consumed: *bool) !void {
        self.storeResponse(message, consumed);
    }

    // ---------------------- CLIENT CONNECTION LIFECYCLE ------------------------
    fn diconnectionHandler(_: *Self, _: *ParentConnT) !void {}

    fn errorHandler(_: *Self, conn: *ParentConnT, err: anyerror) !void {
        conn.suspended.store(true, .release);
        switch (err) {
            error.EOF => {},
            error.IncompleteMessage => {
                const addr = conn.getAddr();
                log_client.debug("incomplete message from {?}", .{addr});
            },
            else => log_client.debug("failed to receive message: {}", .{err}),
        }
    }
};

test "a service's handshake reply never sees its method list half replaced" {
    const c = @import("posix_c");
    const alloc = std.testing.allocator;
    const Handlers = ServerHandler(.ClientConnectionType);
    const handler = try Handlers.init(.Service, alloc, "svc", null);
    defer handler.deinit();
    const service = &handler.Service;
    try service.setServiceMethods("a,b");

    var fds: [2]c_int = undefined;
    try std.testing.expectEqual(@as(c_int, 0), c.socketpair(c.AF_UNIX, c.SOCK_STREAM, 0, &fds));
    defer _ = c.close(fds[1]);
    const ClientConnection = network.ClientConnection;
    const conn = try alloc.create(Handlers.ConnectionT);
    conn.* = .{ .ctx = try ClientConnection.initFromAccepted(alloc, fds[0]), .op_table = ClientConnection.op_table, .allocator = alloc };
    // Stream.close() releases a descriptor this socketpair never counted.
    @import("../nofile.zig").acquire(1);
    defer conn.release();

    const Publisher = struct {
        fn run(s: @TypeOf(service), stop: *std.atomic.Value(bool)) void {
            var i: usize = 0;
            while (!stop.load(.acquire)) : (i += 1) {
                s.setServiceMethods(if (i % 2 == 0) "xx,yy,zz" else "a,b") catch return;
            }
        }
    };
    var stop = std.atomic.Value(bool).init(false);
    const publisher = try std.Thread.spawn(.{}, Publisher.run, .{ service, &stop });
    defer publisher.join();
    defer stop.store(true, .release);

    var arena = ArenaAllocator.init(alloc);
    defer arena.deinit();
    var peer_hs = try Handshake.create(arena.allocator(), &[_]Handshake.MemberData{.{ .name = "peer", .methods = "m" }}, "client");
    const peer_data = try peer_hs.toJson(arena.allocator());

    var reply: [4096]u8 = undefined;
    for (0..500) |_| {
        var raw = try RawMessage.create(alloc, peer_data, 1, .HANDSHAKE, .JSON, false, true, "peer", serde.PLACEHOLDER, serde.PLACEHOLDER);
        const message = try Message.fromRawMessage(alloc, &raw);
        defer message.deinit();
        var keep = true;
        try service.onHandshake(conn, message, &keep);

        const header_n = c.read(fds[1], &reply, serde.HEADER_SIZE);
        try std.testing.expectEqual(@as(isize, @intCast(serde.HEADER_SIZE)), header_n);
        const header = try serde.Header.parse(reply[0..serde.HEADER_SIZE]);
        var got: usize = 0;
        while (got < header.msg_len) {
            const n = c.read(fds[1], reply[got..].ptr, header.msg_len - got);
            try std.testing.expect(n > 0);
            got += @intCast(n);
        }
        const data = reply[header.metadata_len..header.msg_len];
        const whole = std.mem.indexOf(u8, data, "\"methods\":[\"a\",\"b\"]") != null or
            std.mem.indexOf(u8, data, "\"methods\":[\"xx\",\"yy\",\"zz\"]") != null;
        if (!whole) std.debug.print("handshake reply: {s}\n", .{data});
        try std.testing.expect(whole);
    }
}

test "ClientHandler frees its method list and token" {
    const handler = try ClientHandler.init(std.testing.allocator, "client", "s3cret");
    try handler.setClientMethods("a,b");
    try handler.setClientMethods("a,b,c");
    handler.deinit();
}

fn testConnection(comptime ConnT: type, alloc: Allocator, fd: c_int) !*ConnT {
    const ClientConnection = network.ClientConnection;
    const conn = try alloc.create(ConnT);
    conn.* = .{ .ctx = try ClientConnection.initFromAccepted(alloc, fd), .op_table = ClientConnection.op_table, .allocator = alloc };
    // Stream.close() releases a descriptor this socketpair never counted.
    @import("../nofile.zig").acquire(1);
    return conn;
}

fn testMessage(alloc: Allocator, data: []const u8, uuid: u16, flag: MessageFlag, transmitter: []const u8) !*Message {
    var raw = try RawMessage.create(alloc, data, uuid, flag, .JSON, false, true, transmitter, serde.PLACEHOLDER, serde.PLACEHOLDER);
    return Message.fromRawMessage(alloc, &raw);
}

const TestFrame = struct { flag: MessageFlag, uuid: u16, body: []const u8 };

fn readTestFrame(fd: c_int, buf: []u8) !TestFrame {
    const c = @import("posix_c");
    var got: usize = 0;
    while (got < serde.HEADER_SIZE) {
        const n = c.read(fd, buf[got..].ptr, serde.HEADER_SIZE - got);
        if (n <= 0) return error.EOF;
        got += @intCast(n);
    }
    const header = try serde.Header.parse(buf[0..serde.HEADER_SIZE]);
    got = 0;
    while (got < header.msg_len) {
        const n = c.read(fd, buf[got..].ptr, header.msg_len - got);
        if (n <= 0) return error.EOF;
        got += @intCast(n);
    }
    return .{ .flag = header.flag, .uuid = header.uuid, .body = buf[header.metadata_len..header.msg_len] };
}

test "a router re-handshake is no new 'connected', and events carry the generation" {
    const c = @import("posix_c");
    const alloc = std.testing.allocator;
    const Handlers = ServerHandler(.ClientConnectionType);
    const handler = try Handlers.init(.Router, alloc, "router", null);
    defer handler.deinit();
    const router = &handler.Router;

    var a_fds: [2]c_int = undefined;
    var b_fds: [2]c_int = undefined;
    try std.testing.expectEqual(@as(c_int, 0), c.socketpair(c.AF_UNIX, c.SOCK_STREAM, 0, &a_fds));
    defer _ = c.close(a_fds[1]);
    try std.testing.expectEqual(@as(c_int, 0), c.socketpair(c.AF_UNIX, c.SOCK_STREAM, 0, &b_fds));
    defer _ = c.close(b_fds[1]);
    const a = try testConnection(Handlers.ConnectionT, alloc, a_fds[0]);
    defer a.release();
    const b = try testConnection(Handlers.ConnectionT, alloc, b_fds[0]);
    defer b.release();

    var arena = ArenaAllocator.init(alloc);
    defer arena.deinit();
    const Peer = struct {
        fn handshake(r: *Handlers.RouterHandler, conn: *Handlers.ConnectionT, ar: Allocator, name: []const u8, methods: []const u8) !void {
            var hs = try Handshake.create(ar, &.{.{ .name = name, .methods = methods }}, "client");
            const message = try testMessage(std.testing.allocator, try hs.toJson(ar), 1, .HANDSHAKE, name);
            defer message.deinit();
            var keep = true;
            try r.onHandshake(conn, message, &keep);
        }
    };

    var buf: [4096]u8 = undefined;
    try Peer.handshake(router, a, arena.allocator(), "a", serde.PLACEHOLDER);
    try std.testing.expectEqual(MessageFlag.HANDSHAKE, (try readTestFrame(a_fds[1], &buf)).flag);

    try Peer.handshake(router, b, arena.allocator(), "b", "f");
    const generation = router.chan_mapper.channels.getPtr("b").?.generation;
    try std.testing.expect(generation != 0);
    const joined = try readTestFrame(a_fds[1], &buf);
    try std.testing.expectEqual(MessageFlag.HANDSHAKE, joined.flag);
    const members = try Handshake.fromJsonReply(alloc, joined.body);
    defer members.deinit();
    try std.testing.expectEqual(generation, members.value.members[0].generation);
    const connected = try readTestFrame(a_fds[1], &buf);
    try std.testing.expectEqual(MessageFlag.EVENTS, connected.flag);
    try std.testing.expectEqual(generation, connected.uuid);

    // New callbacks on the same connection: the member list again, no event.
    try Peer.handshake(router, b, arena.allocator(), "b", "f" ++ [_]u8{serde.UNIT_SEPARATOR} ++ "g");
    try std.testing.expectEqual(generation, router.chan_mapper.channels.getPtr("b").?.generation);
    try std.testing.expectEqual(MessageFlag.HANDSHAKE, (try readTestFrame(a_fds[1], &buf)).flag);

    try router.diconnectionHandler(b);
    const gone = try readTestFrame(a_fds[1], &buf);
    try std.testing.expectEqual(MessageFlag.EVENTS, gone.flag);
    try std.testing.expectEqual(generation, gone.uuid);
    const event = try Event.fromJson(alloc, gone.body);
    defer event.deinit();
    try std.testing.expectEqualStrings("disconnected", event.value.type);
    // A request that looked b up before it left gets no route to it.
    try std.testing.expectError(error.ResponderGone, router.routes.add(a, 1, b));
}

test "a client ignores a 'disconnected' about an older registration" {
    const c = @import("posix_c");
    const alloc = std.testing.allocator;
    const handler = try ClientHandler.init(alloc, "c", null);
    defer handler.deinit();
    var fds: [2]c_int = undefined;
    try std.testing.expectEqual(@as(c_int, 0), c.socketpair(c.AF_UNIX, c.SOCK_STREAM, 0, &fds));
    defer _ = c.close(fds[1]);
    const conn = try testConnection(ClientHandler.ParentConnT, alloc, fds[0]);
    defer conn.release();

    const Deliver = struct {
        fn run(h: *ClientHandler, cn: *ClientHandler.ParentConnT, data: []const u8, uuid: u16, flag: MessageFlag, transmitter: []const u8) !bool {
            const message = try testMessage(std.testing.allocator, data, uuid, flag, transmitter);
            var consumed = false;
            defer if (!consumed) message.deinit();
            switch (flag) {
                .HANDSHAKE => try h.onHandshake(cn, message, &consumed),
                else => try h.onEvent(cn, message, &consumed),
            }
            return consumed;
        }
    };
    const run = Deliver.run;

    // "w" reconnected (generation 2) before its old connection's event arrived.
    _ = try run(handler, conn, "{\"meta\":{\"type\":\"router\"},\"members\":[{\"name\":\"w\",\"methods\":[\"f\"],\"generation\":2}]}", 0, .HANDSHAKE, "router");
    try std.testing.expect(!try run(handler, conn, "{\"type\":\"disconnected\",\"member\":\"w\"}", 1, .EVENTS, "router"));
    try std.testing.expect(handler.chan_mapper.hasChannel("w"));

    // Same for a peer without callbacks, known only from its events.
    try std.testing.expect(try run(handler, conn, "{\"type\":\"connected\",\"member\":\"m\"}", 5, .EVENTS, "router"));
    try std.testing.expect(!try run(handler, conn, "{\"type\":\"disconnected\",\"member\":\"m\"}", 4, .EVENTS, "router"));
    try std.testing.expect(try run(handler, conn, "{\"type\":\"disconnected\",\"member\":\"m\"}", 5, .EVENTS, "router"));

    try std.testing.expect(try run(handler, conn, "{\"type\":\"disconnected\",\"member\":\"w\"}", 2, .EVENTS, "router"));
    try std.testing.expect(!handler.chan_mapper.hasChannel("w"));
    // Routers without generations: every event counts.
    _ = try run(handler, conn, "{\"meta\":{\"type\":\"router\"},\"members\":[{\"name\":\"v\",\"methods\":[\"f\"]}]}", 0, .HANDSHAKE, "router");
    try std.testing.expect(try run(handler, conn, "{\"type\":\"disconnected\",\"member\":\"v\"}", 0, .EVENTS, "router"));
    try std.testing.expect(!handler.chan_mapper.hasChannel("v"));
    try std.testing.expectEqual(@as(usize, 0), handler.member_generations.count());

    // An unusable own handshake reply answers the waiting caller at once.
    try std.testing.expect(try handler.msg_store.claim(9, false));
    try std.testing.expect(!try run(handler, conn, "not json", 9, .HANDSHAKE, "c"));
    const failure = handler.msg_store.fetch(9).?;
    defer failure.deinit();
    try std.testing.expectEqual(MessageFlag.ERROR, failure.getFlag());
}
